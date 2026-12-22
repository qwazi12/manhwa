"""Automatic checks before each upload (owner, 2026-12-15).

Replaces the Posting Review sheet as the gate ("let's get rid of the review sheet,
it's a bottleneck"). Every scheduled upload must pass, besides the existing channel
registry guard (blocked series, right channel):

  1. AI label    every upload already sends YouTube's "altered or synthetic content" flag
                 (upload_post.upload_video_post: containsSyntheticMedia=true, whatever the
                 video's own setting); test_sheet_replacement.py keeps it that way.
  2. Script read one Claude call reads the narration with the title and description
                 and refuses the upload for
                   - copied text: long stretches of the comic's own dialogue or captions
                     read out word for word instead of retold;
                   - spoilers: the script tells events from chapters AFTER the ones the
                     video covers, or the title / description gives away the ending.
                 A recap retelling its own chapters is not a spoiler.

The Claude answer is kept per video (keyed by the model, script and text), so a retry
or a later slot never pays twice for the same video. If the check cannot run (no key,
cap reached, network), the upload is refused with the reason: nothing posts unchecked.

Pure file reads + one metered call (validator._call_claude -> usage.gate).
"""
import hashlib
import json
import os
import re
import threading
import time

MODEL = os.environ.get("POST_CHECK_MODEL", "claude-haiku-5-5")
# 2026-12-22: on a very long merge (Fated Villain 361-377: ~245k chars of narration + panel
# text) the small model called chapter 377's own events "beyond chapters 361-377"; the larger
# one read it right ($0.37). Only inputs past LONG_CHARS use it.
MODEL_LONG = os.environ.get("POST_CHECK_MODEL_LONG", "claude-sonnet-5-5")
LONG_CHARS = int(os.environ.get("POST_CHECK_LONG_CHARS", "150000"))
NAME = "_post_checks.json"
MAX_SCRIPT_CHARS = 150_000
MAX_SOURCE_CHARS = 120_000
_lock = threading.Lock()


class PostCheckError(Exception):
    """The script check could not run; the upload must not go ahead."""


# A check that failed for a passing reason (API down, cap reached, bad answer) starts with
# this: the scheduler leaves the video queued and tries again later instead of failing it.
TRANSIENT = "script check can't run right now:"


def is_transient(why):
    return (why or "").startswith(TRANSIENT)


# ------------------------------------------------------------------ script text
def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _beats_text(pdir):
    segs = _read_json(os.path.join(pdir, "segments.json"))
    if isinstance(segs, dict):
        segs = segs.get("segments")
    out = []
    for s in segs or []:
        for b in (s.get("beats") or []) if isinstance(s, dict) else []:
            t = (b.get("text") or "").strip() if isinstance(b, dict) else ""
            if t:
                out.append(t)
    return " ".join(out)


def script_text(pdir, _depth=0):
    """The narration of the video in pdir: its own segments, or for a merged video the
    segments of each chapter that went into it, in order. A piece that is itself a merged
    video (a cumulative merge extends the posted one: ch1-14 + ch15) is read the same way.
    -> (text, [missing piece ids])."""
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    if meta.get("kind") == "range" and meta.get("merged_from") and _depth < 8:
        parts, missing = [], []
        root = os.path.dirname(pdir.rstrip("/"))
        for pc in meta["merged_from"]:
            pid = (pc or {}).get("project") or ""
            if not pid or "/" in pid or ".." in pid:
                continue
            t, sub_missing = script_text(os.path.join(root, pid), _depth + 1)
            if sub_missing and _posted(os.path.join(root, pid)):
                # 2026-12-21: a merged video already on YouTube whose older pieces the
                # storage clean-up removed (DK 88-91, FV 369). It was posted as it is;
                # the check reads the chapters this video adds.
                sub_missing = []
            missing.extend(sub_missing)
            if t:
                parts.append(t)
            elif not sub_missing:
                missing.append(pid)
        return "\n\n".join(parts), missing
    return _beats_text(pdir), []


def _ocr_text(pdir):
    descs = _read_json(os.path.join(pdir, "descriptions.json"))
    out = []
    for d in descs if isinstance(descs, list) else []:
        t = (d.get("ocr_text") or "").strip() if isinstance(d, dict) else ""
        if t and d.get("role") != "credits":
            out.append(t)
    return " ".join(out)


def source_text(pdir, _depth=0):
    """The comic's own words (panel text) in the chapters this video covers, read the same
    way as script_text. 2026-12-22: without it the check called a hero's foreknowledge or a
    "later..." caption a spoiler (Blinker 98-106, Simulated Path 99-104, Fated Villain
    361-377 were refused for lines their own panels say). Missing pieces are skipped."""
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    if meta.get("kind") == "range" and meta.get("merged_from") and _depth < 8:
        root = os.path.dirname(pdir.rstrip("/"))
        parts = [source_text(os.path.join(root, pc.get("project") or ""), _depth + 1)
                 for pc in meta["merged_from"]
                 if isinstance(pc, dict) and pc.get("project") and "/" not in pc["project"] and ".." not in pc["project"]]
        return "\n\n".join(t for t in parts if t)
    return _ocr_text(pdir)


def _posted(pdir):
    """True when this video is on YouTube (publishes.json has a published result)."""
    d = _read_json(os.path.join(pdir, "publishes.json"))
    if not isinstance(d, dict):
        return False
    return any(isinstance(v, dict) and any((r or {}).get("status") == "published" for r in v.get("results") or [])
               for v in d.values())


def chapters_label(pdir):
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    if meta.get("kind") == "range":
        return f"chapters {meta.get('chapters_start')}-{meta.get('chapters_end')}"
    m = re.search(r"_(?:ch)?(\d+(?:\.\d+)?)$", os.path.basename(pdir.rstrip("/")))
    return f"chapter {m.group(1)}" if m else "one chapter"


# ------------------------------------------------------------------ cache
def _path(pdir):
    return os.path.join(pdir, NAME)


def load(pdir):
    d = _read_json(_path(pdir))
    return d if isinstance(d, dict) else {}


def _save(pdir, name, rec):
    with _lock:
        d = load(pdir)
        d[name] = rec
        tmp = _path(pdir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, _path(pdir))


def _key(model, script, title, description, source=""):
    h = hashlib.sha256()
    for part in (model, script, title, description) + ((source,) if source else ()):
        h.update((part or "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


# ------------------------------------------------------------------ Claude read
SYSTEM = (
    "You check a YouTube manhwa recap before it is uploaded. You get the narration script "
    "(spoken by a narrator over the comic's panels), which chapters it covers, and the video's "
    "title and description. Retelling the covered chapters, including their twists, is the "
    "point of a recap and is NOT a problem.\n"
    "Report only these problems:\n"
    "- copied_text: the script reads out long stretches of the comic's own dialogue or "
    "captions word for word (as if transcribed) instead of retelling them in the narrator's "
    "own words. A few short quoted lines are fine; flag it only when quoting dominates a "
    "passage or long speeches are reproduced.\n"
    "- spoiler: the script tells events that happen AFTER the chapters it covers (later arcs, "
    "how the series ends, 'later he will...'), or the title or description gives away the "
    "covered chapters' ending or biggest twist outright. Anything the covered chapters' own "
    "text already says is part of those chapters and NOT a spoiler: a regressor's or game "
    "player's knowledge of the future, a memory, a caption such as 'which later sparked...', "
    "or an epilogue those chapters show. When chapter text is given, check a suspected "
    "spoiler against it first.\n"
    "Answer with JSON only: {\"ok\": true|false, \"problems\": [{\"kind\": \"copied_text\"|"
    "\"spoiler\", \"detail\": \"one sentence\", \"quote\": \"the words, under 20\"}]}. "
    "ok is true exactly when problems is empty.")


def _ask_claude(script, chapters, title, description, model, source=""):
    import validator as _v
    try:
        client = _v._client()
    except Exception as e:
        raise PostCheckError(f"{TRANSIENT} {e}") from e
    user = (f"Covers: {chapters}\nTitle: {title}\nDescription:\n{description}\n\n"
            f"Narration script:\n{script}")
    if source:
        user += f"\n\nChapter text (the comic's own words, panel by panel):\n{source}"
    try:
        resp, _meter, cost = _v._call_claude(client, model=model, max_tokens=1500, system=SYSTEM,
                                             messages=[{"role": "user", "content": user}])
    except Exception as e:
        raise PostCheckError(f"{TRANSIENT} {type(e).__name__}: {str(e)[:200]}") from e
    text = "".join(getattr(b, "text", "") for b in getattr(resp, "content", []) or [])
    return parse_reply(text), cost


def parse_reply(text):
    """Claude's JSON -> {"ok", "problems"}. Anything unreadable is a failed check, never a pass."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        d = json.loads(m.group(0)) if m else None
    except ValueError:
        d = None
    if not isinstance(d, dict) or not isinstance(d.get("problems", []), list):
        raise PostCheckError(f"{TRANSIENT} Claude's answer was not the expected JSON")
    probs = [p for p in d.get("problems") or [] if isinstance(p, dict)
             and p.get("kind") in ("copied_text", "spoiler")]
    return {"ok": not probs, "problems": probs}


def script_review(pdir, name, md, model=None, _ask=None):
    """-> {"ok", "problems", "cached", "cost_usd"}. Raises PostCheckError when it can't run."""
    script, missing = script_text(pdir)
    if missing:
        raise PostCheckError("script check can't run: the narration of " + ", ".join(missing)
                             + " is not on the server")
    if not script.strip():
        raise PostCheckError("script check can't run: no narration found for this video")
    script = script[:MAX_SCRIPT_CHARS]
    title, desc = md.get("title") or "", md.get("description") or ""
    source = source_text(pdir)[:MAX_SOURCE_CHARS]
    model = model or (MODEL_LONG if len(script) + len(source) > LONG_CHARS else MODEL)
    key = _key(model, script, title, desc, source)
    rec = load(pdir).get(name) or {}
    if rec.get("key") == key:
        return {**{k: rec[k] for k in ("ok", "problems")}, "cached": True, "cost_usd": 0.0}
    res, cost = (_ask or _ask_claude)(script, chapters_label(pdir), title, desc, model, source)
    _save(pdir, name, {"key": key, "model": model, "at": time.time(), "ok": res["ok"],
                       "problems": res["problems"], "cost_usd": cost})
    return {**res, "cached": False, "cost_usd": cost}


def problems_text(res):
    return "; ".join(f"{p['kind'].replace('_', ' ')}: {p.get('detail', '')}"
                     + (f" (\"{p['quote']}\")" if p.get("quote") else "") for p in res["problems"])
