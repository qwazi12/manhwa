"""
Review UI backend (MVP-1: read-only review + approve).

A thin FastAPI layer over the existing segment pipeline. It does NOT reimplement
any logic — it serves the `segments.json` manifest, the per-segment rendered
clips, and panel thumbnails, tracks an approve/reject decision per segment in a
side file (review.json, never mutating segments.json), and exports a final MP4
by concatenating ONLY the approved clips (optionally through the 1.5x pass).

Run:
    cd manhwa-recap-v1
    ./venv/bin/python -m uvicorn review_ui.server:app --reload --port 8000
    # open http://localhost:8000

Everything is deploy-agnostic: put this behind any reverse proxy / subdomain
(e.g. manhwa.kymediamgmt.com) later without code changes.
"""

import hmac
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)   # so same-dir modules (usage, ingest) resolve
                               # regardless of launch cwd/app-dir
import usage  # cost/abuse guardrails — same dir (path set just above)
import media_qa as _mqa

RECAP = os.path.abspath(os.path.join(HERE, ".."))
HF = os.path.join(RECAP, "hyperframes")
WORK = os.path.join(HF, "segments-workspace")
CLIPS = os.path.join(WORK, "clips")
SEGMENTS_JSON = os.path.join(WORK, "segments.json")
REVIEW_JSON = os.path.join(HERE, "review.json")
THUMBS = os.path.join(HERE, "thumbnails")
EXPORTS = os.path.join(WORK, "exports")

os.makedirs(THUMBS, exist_ok=True)
os.makedirs(EXPORTS, exist_ok=True)

app = FastAPI(title="Manhwa Recap — Review UI")


# Fail-fast check for SHARED_SECRET in production environment
if os.environ.get("RAILWAY_ENVIRONMENT") and not os.environ.get("SHARED_SECRET"):
    raise RuntimeError("Missing SHARED_SECRET environment variable in production")


# Deny by default (2026-10-27): the old allow-list only covered /api, /clip,
# /thumb, /audio, /panelimg and /export, so the public Railway URL served
# chapter art (/segimg), the legacy board (/storyboard), /review and the full
# endpoint map (/docs, /openapi.json) without the secret. The site's proxy
# adds the secret to every path it forwards; only health probes stay open.
_OPEN_PATHS = frozenset({"/health", "/ready"})


@app.middleware("http")
async def verify_shared_secret(request: Request, call_next):
    expected_secret = os.environ.get("SHARED_SECRET")
    if expected_secret and request.url.path not in _OPEN_PATHS:
        got = request.headers.get("x-shared-secret") or ""
        if not hmac.compare_digest(got.encode(), expected_secret.encode()):
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized: Invalid or missing shared secret"}
            )
    return await call_next(request)


# Measured: the board's HTML is ~430 KB and /api/project ~87 KB, both shipped
# uncompressed — they gzip to ~57 KB and ~13 KB (87% / 85% smaller).
#
# Starlette's own GZipMiddleware is deliberately NOT used: it does not look at
# content-type, so it would also gzip the MP4 clips and PNG panels this server
# streams. That burns CPU on a CPU-limited container for ~0 bytes saved, and
# clips are fetched constantly during review. This compresses text only, and
# returns file/stream responses untouched so large media is never buffered.
_COMPRESSIBLE = ("text/", "application/json", "application/javascript",
                 "image/svg+xml")
_GZIP_MIN = 1024


@app.middleware("http")
async def gzip_text(request: Request, call_next):
    response = await call_next(request)
    if "gzip" not in request.headers.get("accept-encoding", "").lower():
        return response
    ctype = (response.headers.get("content-type") or "").lower()
    if not any(ctype.startswith(c) or c in ctype for c in _COMPRESSIBLE):
        return response
    if response.headers.get("content-encoding"):
        return response
    body = b""
    async for chunk in response.body_iterator:
        body += chunk if isinstance(chunk, bytes) else chunk.encode()
    if len(body) < _GZIP_MIN:
        # Below this, the gzip header costs more than it saves.
        return Response(content=body, status_code=response.status_code,
                        headers=dict(response.headers), media_type=ctype or None)
    import gzip as _gz
    packed = _gz.compress(body, 6)
    headers = dict(response.headers)
    headers["content-encoding"] = "gzip"
    headers["content-length"] = str(len(packed))
    headers["vary"] = "Accept-Encoding"
    return Response(content=packed, status_code=response.status_code,
                    headers=headers, media_type=ctype or None)


# ----------------------------------------------------------------- project-scoped workspace
# The active-project pointer is read on almost every code path, and
# /api/project used to re-read it once PER SEGMENT — 206 opens of the same
# ~40-byte file in a single request on a 103-segment project (measured).
# Cache it against the file's mtime+size: a stat is far cheaper than an
# open+read, and an ingest switching the active project still invalidates
# immediately because writing the file changes both.
_ACTIVE_CACHE = {"key": None, "value": ""}


# 2026-10-13 (owner: "when rendering why cant i make adjustments to another
# chapter"): a render is BOUND to its own chapter. The render thread and its
# clip workers see that chapter as "active" no matter which chapter the owner
# opens meanwhile, so opening/editing another chapter is safe mid-render.
_BOUND = threading.local()


class _bind_project:
    def __init__(self, pdir):
        self.pdir = pdir

    def __enter__(self):
        self.prev = getattr(_BOUND, "pdir", None)
        _BOUND.pdir = self.pdir
        return self.pdir

    def __exit__(self, *exc):
        _BOUND.pdir = self.prev
        return False


def _bound_call(pdir, fn, *a, **k):
    with _bind_project(pdir):
        return fn(*a, **k)


# 2026-11-17 (owner: Fog Land ch.46's board was replaced by A Regressor's Tale
# ch.37's): a board edit loaded the open chapter, spent seconds re-voicing a
# line, then saved to whichever chapter was open BY THEN. A board edit is now
# pinned to one chapter for the whole request (see _pin_board_edit below).
import contextvars
_REQ_PDIR = contextvars.ContextVar("board_edit_chapter", default=None)


def get_active_project_id():
    b = getattr(_BOUND, "pdir", None) or _REQ_PDIR.get()
    if b:
        return os.path.basename(b.rstrip("/"))
    path = os.path.join(WORK, "active_project.txt")
    try:
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        _ACTIVE_CACHE["key"] = None
        return ""
    if _ACTIVE_CACHE["key"] == key:
        return _ACTIVE_CACHE["value"]
    try:
        with open(path, "r", encoding="utf-8") as f:
            val = f.read().strip()
    except Exception:
        return ""
    _ACTIVE_CACHE["key"] = key
    _ACTIVE_CACHE["value"] = val
    return val


def active_project_dir():
    b = getattr(_BOUND, "pdir", None) or _REQ_PDIR.get()
    if b:
        return b
    pid = get_active_project_id()
    if pid:
        import ingest
        return os.path.join(ingest.PROJECTS, pid)
    return WORK


_BOARD_EDIT_PATHS = ("/api/segments/", "/api/storyboard/", "/api/validate", "/api/validation", "/api/undo")
_BOARD_LOCKS = {}


def _board_lock(pdir):
    """One lock per chapter: its board edits run one at a time."""
    lock = _BOARD_LOCKS.get(pdir)
    if lock is None:
        if len(_BOARD_LOCKS) > 500:
            for k in [k for k, v in _BOARD_LOCKS.items() if not v.locked()]:
                _BOARD_LOCKS.pop(k, None)
        lock = _BOARD_LOCKS.setdefault(pdir, threading.Lock())
    return lock


def _revoicing(pid):
    """True while this chapter's render is re-recording every line: that step
    reads the board, records for minutes, then writes its copy back."""
    return any(x.get("project") == pid and x.get("type") == "finalize" and x.get("stage") == "revoice"
               and x.get("status") in ("running", "queued", "paused", "pausing") for x in list(JOBS.values()))


@app.middleware("http")
async def _pin_board_edit(request: Request, call_next):
    """Every board edit acts on ONE chapter from start to finish: the chapter
    the page names (x-chapter, sent by the Chapter page), else the chapter
    that is open when the request arrives. Opening another chapter while an
    edit is still saving can no longer send that edit into the other chapter.

    Owner review 2026-11-17 (issues waiting to happen):
    - the Issues tab (/api/validate, /api/validation) applied its fixes to
      whichever chapter was open, not the one on the page: now pinned too;
    - a read is pinned as well when the page names its chapter (never refused);
    - two edits to one chapter overlapped (a line edit re-records for seconds,
      then wrote back its older copy over a tick made meanwhile): edits to one
      chapter now run one at a time;
    - edits made while a render re-records the voice were overwritten when it
      finished: they are refused until it has."""
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith(_BOARD_EDIT_PATHS):
        return await call_next(request)
    import asyncio
    import urllib.parse as _up
    import ingest
    reading = request.method in ("GET", "HEAD")
    want = _up.unquote(request.headers.get("x-chapter") or "")
    if want:
        pdir = os.path.join(ingest.PROJECTS, want)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", want) or want.strip(".") == "" \
                or not os.path.exists(os.path.join(pdir, "segments.json")):
            if reading:
                return await call_next(request)
            return JSONResponse(status_code=409, content={
                "detail": "This chapter is no longer available for editing. Reload the page."})
    elif reading:
        return await call_next(request)
    else:
        pid = get_active_project_id()
        pdir = os.path.join(ingest.PROJECTS, pid) if pid else None
    if not pdir:
        return await call_next(request)
    tok = _REQ_PDIR.set(pdir)
    try:
        if reading:
            return await call_next(request)
        if _revoicing(os.path.basename(pdir)):
            return JSONResponse(status_code=409, content={
                "detail": "This chapter's voice is being re-recorded for its render. "
                          "Edit it when that has finished (or stop the render first)."})
        if _wo.offloaded(pdir):            # its pages/crops/voice wait in Drive: fetch them first
            try:
                await asyncio.get_running_loop().run_in_executor(None, _ensure_work_local, pdir)
            except Exception as e:  # noqa
                return JSONResponse(status_code=409, content={
                    "detail": f"This chapter's files are in Drive and could not be fetched back: {str(e)[:200]}"})
        lock = _board_lock(pdir)
        # waited for off the event loop, so other requests keep being served
        if not await asyncio.get_running_loop().run_in_executor(None, lock.acquire, True, 90):
            return JSONResponse(status_code=409, content={
                "detail": "Another edit to this chapter is still saving. Try again in a moment."})
        try:
            return await call_next(request)
        finally:
            lock.release()
    finally:
        _REQ_PDIR.reset(tok)


def active_exports_dir():
    path = os.path.join(active_project_dir(), "exports")
    os.makedirs(path, exist_ok=True)
    return path


# Exports are kept this long, then removed to reclaim disk. Nothing used to
# delete them at all — they only LOOKED like they vanished because the drawer
# listed the ACTIVE project's folder only, so switching project (an ingest
# does that automatically) hid every earlier export.
EXPORT_RETENTION_DAYS = int(os.environ.get("EXPORT_RETENTION_DAYS", "7"))


def _all_export_dirs():
    """(project_id, exports_dir) for every project that has one."""
    import ingest as _ing
    out = []
    try:
        for pid in sorted(os.listdir(_ing.PROJECTS)):
            if pid.startswith("_"):
                continue
            d = os.path.join(_ing.PROJECTS, pid, "exports")
            if os.path.isdir(d):
                out.append((pid, d))
    except OSError:
        pass
    return out


def prune_exports():
    """Delete exports past the retention window. Returns what it removed."""
    cutoff = time.time() - EXPORT_RETENTION_DAYS * 86400
    removed = []
    # Publishing Studio: a video waiting in the posting queue is kept until it
    # is posted or taken off the queue.
    try:
        import ingest as _ing
        import publish_queue as _pq
        keep = _pq.protected(_ing.PROJECTS)
    except Exception:
        keep = set()
    for pid, d in _all_export_dirs():
        for f in os.listdir(d):
            if not f.endswith(".mp4") or (pid, f) in keep:
                continue
            fp = os.path.join(d, f)
            try:
                if os.stat(fp).st_mtime < cutoff:
                    os.remove(fp)
                    removed.append({"project": pid, "name": f})
            except OSError:
                pass
    return removed


# ----------------------------------------------------------------- state
def _media_pdir(project=""):
    """The chapter a media URL belongs to. Owner, 2026-10-06: the Chapter page
    showed ch.31's pictures on ch.32 while ch.31 rendered, because every media
    route read the ACTIVE chapter and panel ids repeat across chapters. A page
    now names its chapter (?project=); without it, the active one as before."""
    return project_dir_for(project) if project else active_project_dir()


def _segments_of(pdir):
    try:
        with open(os.path.join(pdir, "segments.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def load_segments():
    path = os.path.join(active_project_dir(), "segments.json")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_segments(segs):
    path = os.path.join(active_project_dir(), "segments.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(segs, f, indent=2)
    os.replace(tmp, path)


def load_review():
    path = os.path.join(active_project_dir(), "review.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_review(state):
    path = os.path.join(active_project_dir(), "review.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------------- thumbnails
def _crop_api():
    """shot_planner's crop contract — the SAME functions the exporter uses."""
    if RECAP not in sys.path:
        sys.path.insert(0, RECAP)
    import shot_planner
    return shot_planner


def _panel_px_size(path):
    """True (w, h) of the panel PNG — the crop rect must be in real pixels,
    not in whatever width/height segments.json happens to carry."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            import struct
            return struct.unpack(">II", head[16:24])
    except OSError:
        pass
    return None, None


def seg_crop_rect(seg):
    """(x, y, w, h) this segment is cropped to for the video, or None.

    P2 (Session 25): the board used to show the raw panel while the exporter
    applied crop_bbox_norm, so an approved frame was not the delivered frame.
    Both sides now resolve the box through shot_planner, so preview == export.
    """
    sp = _crop_api()
    src = seg.get("panel_file")
    if not src or not os.path.exists(src):
        return None
    if not sp.is_sub_crop(seg.get("crop_bbox_norm")):
        return None                       # full-frame box == no crop (P4)
    import panel_framing
    geom = panel_framing.geometry(src, panel_framing.rotation(seg))
    w, h = (geom["width"], geom["height"]) if geom else (None, None)
    if not (w and h):                     # unreadable header -> trust the manifest
        w, h = seg.get("width"), seg.get("height")
    return sp.crop_rect_px(seg.get("crop_bbox_norm"), w, h)


def _thumb_key(seg):
    """Cache key: changes whenever the RENDERED framing changes, so a panel
    swap or a re-planned crop can never keep serving the old thumbnail."""
    import hashlib
    rect = seg_crop_rect(seg)
    import panel_framing
    src = seg.get("panel_file")
    try:
        st = os.stat(src)
        revision = (st.st_size, st.st_mtime_ns)
    except (OSError, TypeError):
        revision = None
    sig = f"{seg.get('panel_id')}|{rect or 'full'}|{panel_framing.rotation(seg)}|{revision}"
    return hashlib.md5(sig.encode()).hexdigest()[:8]


_THUMBDIR_MADE = set()


def thumb_path(seg_index, seg=None, pdir=None):
    t_dir = os.path.join(pdir or active_project_dir(), "thumbnails")
    # os.makedirs ran once per segment on every /api/project. The directory
    # only has to be created once per process per project.
    if t_dir not in _THUMBDIR_MADE:
        os.makedirs(t_dir, exist_ok=True)
        _THUMBDIR_MADE.add(t_dir)
    if seg is None:
        return os.path.join(t_dir, f"seg_{seg_index:03d}.jpg")
    return os.path.join(t_dir, f"seg_{seg_index:03d}_{_thumb_key(seg)}.jpg")


def ensure_thumb(seg, pdir=None):
    """Small JPEG of the frame the VIDEO will show for this segment (cached).

    Cropped to crop_bbox_norm when the segment actually sub-crops; the whole
    panel otherwise. Any failure falls back to the uncropped panel rather than
    showing nothing.
    """
    out = thumb_path(seg["seg_index"], seg, pdir)
    if os.path.exists(out):
        return out
    src = seg.get("panel_file")
    if not src or not os.path.exists(src):
        return None
    try:
        from PIL import Image
        im = _framed_panel(seg).convert("RGBA")
        bg = Image.new("RGB", im.size, "white")
        bg.paste(im, mask=im.getchannel("A"))
        bg.resize((200, max(1, round(200 * bg.height / bg.width))), Image.Resampling.LANCZOS).save(out)
        return out
    except Exception:
        return None


def _framed_panel(seg):
    """Same EXIF → reviewer rotation → crop order as both renderers."""
    import panel_framing
    im = panel_framing.load_image(seg["panel_file"], panel_framing.rotation(seg))
    rect = seg_crop_rect(seg)
    if rect:
        x, y, w, h = rect
        im = im.crop((x, y, x + w, y + h))
    return im


# ---------------------------------------------------------------- routes
@app.get("/api/project")
def project():
    segs = load_segments()
    review = load_review()
    total = segs[-1]["end"] if segs else 0
    out = []
    approved_dur = 0.0
    pdir = active_project_dir()          # once, not once per segment
    for s in segs:
        st = review.get(str(s["seg_index"]), {}).get("status", "pending")
        note = review.get(str(s["seg_index"]), {}).get("note", "")
        clip_ok = os.path.exists(os.path.join(pdir, s.get("clip", "")))
        if st == "approved":
            approved_dur += s.get("dur", 0)
        # ensure_thumb() used to run HERE, once per segment. On a cold cache
        # that is an ffmpeg spawn per segment (~40ms each, 103 segments = ~4s
        # measured) serialized inside a single GET, and the cache key includes
        # the crop, so ANY re-crop re-paid it. /thumb/{seg_index} already
        # builds the thumbnail on demand, the <img> tags are loading="lazy",
        # and the browser fetches several at once — so the work now happens
        # per-image, only for thumbnails actually scrolled into view, instead
        # of all of them up front while the page waits.
        out.append({
            "seg_index": s["seg_index"],
            "panel_id": s["panel_id"],
            "user_included": bool(s.get("user_included")),
            "clip_exists": clip_ok,
            "start": s["start"], "end": s["end"], "dur": s.get("dur"),
            "text": " ".join(b["text"] for b in s.get("beats", [])),
            "n_beats": len(s.get("beats", [])),
            "beats": [{"index": b["index"], "text": b["text"],
                       "start": b.get("start"), "end": b.get("end"),
                       "dur": round(b.get("end", 0) - b.get("start", 0), 3)}
                      for b in s.get("beats", [])],
            "status": st, "note": note,
            "has_clip": clip_ok,
            "clip_url": f"/clip/{s['seg_index']}" if clip_ok else None,
            "thumb_url": f"/thumb/{s['seg_index']}",
            "crop_bbox_norm": s.get("crop_bbox_norm"),
            "focus_source": s.get("focus_source"),
            "focus_reason": s.get("focus_reason"),
            "focus_confidence": s.get("focus_confidence"),
            "width": s.get("width"),
            "height": s.get("height"),
        })
    counts = {"approved": 0, "rejected": 0, "pending": 0}
    for s in out:
        counts[s["status"]] += 1
    return {
        "segments": out,
        "total_duration": round(total, 2),
        "approved_duration": round(approved_dur, 2),
        "counts": counts,
        "n_segments": len(out),
    }


@app.get("/clip/{seg_index}")
def clip(seg_index: int, project: str = ""):
    pdir = _media_pdir(project)
    segs = _segments_of(pdir)
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    if not seg:
        raise HTTPException(404, "segment not found")
    path = os.path.join(pdir, seg.get("clip", ""))
    if not os.path.exists(path):
        raise HTTPException(404, "clip not rendered yet")
    # FileResponse handles HTTP Range requests -> <video> seeking works
    return FileResponse(path, media_type="video/mp4")


@app.get("/thumb/{seg_index}")
def thumb(seg_index: int, project: str = ""):
    pdir = _media_pdir(project)
    segs = _segments_of(pdir)
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    if not seg:
        raise HTTPException(404, "segment not found")
    p = ensure_thumb(seg, pdir)
    if not p:
        raise HTTPException(404, "no thumbnail")
    return FileResponse(p, media_type="image/jpeg")


class StatusIn(BaseModel):
    status: str            # "approved" | "rejected" | "pending"
    note: str = ""


@app.post("/api/segments/{seg_index}/status")
def set_status(seg_index: int, body: StatusIn):
    if body.status not in ("approved", "rejected", "pending"):
        raise HTTPException(400, "invalid status")
    review = load_review()
    review[str(seg_index)] = {"status": body.status, "note": body.note}
    save_review(review)
    # M9: 🗑/✅ are DECISIONS about the video, not annotations. Before this,
    # both render and export gated purely on user_included, so a segment
    # marked "rejected" still played in the final MP4 — two controls that
    # looked like decisions, one of which did nothing. Reject now unticks
    # (out of the video); approve ticks. Nothing is deleted: the row, its
    # panel, its narration and its audio all stay, so it is one click back.
    # A row can hold SEVERAL narrations (one panel, many beats). Rejecting one
    # segment must not disturb its neighbours, so the tick is left alone and
    # video_segments() enforces the exclusion instead. Approving clears the
    # rejection; ticking the row again cannot resurrect a rejected segment.
    included = None
    if body.status == "approved":
        included = True
        segs = load_segments()
        _snapshot("approve row")
        for s in segs:
            if s["seg_index"] == seg_index and not s.get("user_included"):
                s["user_included"] = True
        _write_segments(segs)
    return {"ok": True, "seg_index": seg_index, "status": body.status,
            "user_included": included}


def video_segments(segs=None):
    """The single answer to "what is in the final video": ticked AND not
    rejected, in timeline order.

    Inclusion used to be the checkbox alone, so a 🗑 rejection clicked before
    the M9 fix (when reject was annotation-only) still shipped in the export.
    Reading review.json here makes the rejection authoritative whenever it was
    made, and keeps one rule for render, export and the counters.
    """
    segs = load_segments() if segs is None else segs
    review = load_review()
    return [s for s in segs
            if s.get("user_included")
            and (review.get(str(s["seg_index"])) or {}).get("status") != "rejected"]


class ExportIn(BaseModel):
    speed: float | None = None  # omitted: use the saved studio default


@app.post("/api/export")
def export(body: ExportIn):
    return _do_export(speed=_studio.export_speed() if body.speed is None else body.speed)


# Owner, 2026-10-18: finished videos default to 1.15x — the approve-and-render
# export uses this speed and keeps only the sped-up file. Set EXPORT_SPEED=1.0
# to go back to normal speed.
EXPORT_SPEED = float(os.environ.get("EXPORT_SPEED", "1.15"))


def _card_series_name(series):
    """The series name on a chapter's title card. Some sources end the slug
    with the site's number ("doom-breaker-3197"); the card showed it as
    "Doom Breaker 3197" (owner, 2026-11-20). Only the card drops it; project
    ids still come from ingest.clean_series_slug unchanged."""
    import ingest as _ing
    slug = re.sub(r"-\d{4}$", "", _ing.clean_series_slug(series or ""))
    return _ing.to_title_case(slug)


def _do_export(speed=1.0):
    """Concat ONLY user-included (checkbox, T3) clips, in timeline order."""
    segs = load_segments()
    approved = video_segments(segs)
    if not approved:
        raise HTTPException(400, "nothing is ticked for the final video — "
                                 "tick segments on /storyboard first")
    missing = [s["seg_index"] for s in approved
               if not os.path.exists(os.path.join(active_project_dir(), s.get("clip", "")))]
    if missing:
        raise HTTPException(400, f"ticked segments not rendered yet: {missing} "
                                 "— run render-missing first")
    # P0 (Session 25): never concatenate a timeline whose audio does not fit
    # its windows — that is how narration was being lost silently.
    _gate_timeline([s["seg_index"] for s in approved], "export")
    # E5: intro/outro title cards from project metadata (best-effort — the
    # export must never fail because a card couldn't render).
    pdir = active_project_dir()
    cards = []
    try:
        import ingest as _ing
        card_meta = _read_json(os.path.join(pdir, "project.json")) or {}
        series, chapter = (_ing.parse_series_chapter(card_meta["url"])
                           if card_meta.get("url") else (card_meta.get("series", ""), card_meta.get("chapter", "")))
        # V4 (Session 23 review): title cards showed the aggregator's hash
        # suffix ("Swordmasters Youngest Son F886A8Af") because this path
        # title-cased the raw slug. Reuse ingest's cleaner — the same one the
        # project id already uses — so the card shows just the series name.
        title = _card_series_name(series)
        if title:
            env = os.environ.copy()
            env.update({"HF_WORKSPACE": pdir,
                        "HF_TITLE": title,
                        "HF_SUBTITLE": f"Chapter {chapter} — RECAP",
                        "HF_OUTRO": "To be continued…"})
            subprocess.run(
                [sys.executable, os.path.join(HF, "render_segments.py"),
                 "--cards-only"], capture_output=True, text=True, env=env,
                timeout=180)
            intro = os.path.join(pdir, "clips", "intro.mp4")
            outro = os.path.join(pdir, "clips", "outro.mp4")
            cards = [os.path.exists(intro) and intro,
                     os.path.exists(outro) and outro]
    except Exception:
        cards = []
    listfile = os.path.join(active_exports_dir(), "concat.txt")
    with open(listfile, "w") as f:
        if cards and cards[0]:
            f.write(f"file '{cards[0]}'\n")
        for s in approved:
            f.write(f"file '{os.path.join(active_project_dir(), s['clip'])}'\n")
        if cards and cards[1]:
            f.write(f"file '{cards[1]}'\n")
    # timestamped name (ET): exports accumulate as history instead of
    # silently overwriting — the drawer shows every version.
    from datetime import datetime
    from zoneinfo import ZoneInfo
    _stamp = datetime.now(ZoneInfo("America/New_York")).strftime("%b%d_%I.%M%p")
    # LongForm lesson (step 7): build the video in a hidden side folder and
    # move only the FINISHED file into exports/, so a stopped or failed export
    # never leaves a half-written video in Exports / the Publishing Studio.
    part_dir = os.path.join(active_exports_dir(), ".partial")
    os.makedirs(part_dir, exist_ok=True)
    for _old in os.listdir(part_dir):            # leftovers of a killed export
        try:
            os.remove(os.path.join(part_dir, _old))
        except OSError:
            pass
    out = os.path.join(part_dir, f"final_{_stamp}.mp4")
    # Copy pictures, but decode each AAC shot independently and encode the
    # joined soundtrack once. Copying AAC packets repeats encoder padding.
    from media_concat import concatenate
    entries = ([cards[0]] if cards and cards[0] else [])
    entries += [os.path.join(pdir, s["clip"]) for s in approved]
    entries += [cards[1]] if cards and cards[1] else []
    concatenate(entries, out)
    # E4: optional BGM bed — drop a licensed bgm.mp3 into the project dir
    bgm = os.path.join(pdir, "bgm.mp3")
    if os.path.exists(bgm):
        tmp = out + ".bgm.mp4"
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", out, "-stream_loop", "-1", "-i", bgm,
             "-filter_complex",
             "[1:a]volume=0.12[q];[0:a][q]amix=inputs=2:duration=first:dropout_transition=0",
             "-c:v", "copy", "-shortest", tmp], capture_output=True)
        if r.returncode == 0:
            os.replace(tmp, out)
    # LongForm lesson (step 7): YouTube plays at about -14 LUFS, so the export
    # is normalised to it (EXPORT_LUFS, 'off' to skip). Best-effort: never
    # costs the video.
    import audio_level as _al
    loud = _al.normalise(out)
    final = out
    if abs(speed - 1.0) > 1e-3:
        sped = out.replace(".mp4", f"_{speed}x.mp4")
        subprocess.run(
            [sys.executable, os.path.join(RECAP, "speed_up.py"),
             out, sped, str(speed)], check=True, capture_output=True)
        final = sped
        if os.path.exists(sped) and os.path.getsize(sped) > 0:
            try:
                os.remove(out)        # keep only the version that will be posted
            except OSError:
                pass
    done = os.path.join(active_exports_dir(), os.path.basename(final))
    os.replace(final, done)                      # appears in Exports only now
    final = done
    _record_export_media(pdir, os.path.basename(final), speed=speed,
                         cards=[(role, path) for role, path in
                                zip(("intro", "outro"), cards or ()) if path])
    return {"ok": True, "clips": len(approved), "output": os.path.basename(final),
            "url": f"/export/{os.path.basename(final)}", "loudness": loud}


@app.get("/export/{name}")
def get_export(name: str, project: str = ""):
    """`project` lets the drawer serve exports from any project, not just the
    active one — the reason older exports appeared to vanish."""
    import ingest as _ing
    safe = os.path.basename(name)
    if project:
        if "/" in project or ".." in project:
            raise HTTPException(400, "bad project id")
        path = os.path.join(_ing.PROJECTS, project, "exports", safe)
    else:
        path = os.path.join(active_exports_dir(), safe)
    if not os.path.exists(path):
        raise HTTPException(404, "export not found")
    return FileResponse(path, media_type="video/mp4")


# ====================================================================
#  PHASE A — review a rendered export inside the tool
#  Deliberately separate from storyboard.json's `approved` flag, which is a
#  RENDER gate ("edits are final, clips may build"). A verdict on a finished
#  video is a different decision with a different lifetime; conflating them
#  would mean approving a video silently re-armed the render gate.
# ====================================================================
REVIEWS_NAME = "reviews.json"


def project_dir_for(project=""):
    """A project's directory by id, or the active one when blank.

    Review POSTs always carry an explicit project: an ingest can switch the
    active project underneath a reviewer mid-session.
    """
    import ingest as _ing
    if not project:
        return active_project_dir()
    if "/" in project or ".." in project or project[:1] in (".", "_"):
        raise HTTPException(400, "bad project id")      # never the projects root or _trash, _covers...
    d = os.path.join(_ing.PROJECTS, project)
    if not os.path.isdir(d):
        raise HTTPException(404, "unknown project")
    return d


def cut_signature(segs=None, pdir=None):
    """Stable fingerprint of the cut an export was made from.

    Covers only what actually reaches the video — the segments video_segments()
    concatenates — and the things that change what you SEE and HEAR: order,
    duration, panel, crop, and which audio each beat plays. An mtime cannot
    tell an edited timeline from an untouched one; this can.
    """
    import hashlib
    if segs is None:
        segs = _load_segments_from(pdir) if pdir else load_segments()
    review = _load_reviews_side(pdir) if pdir else load_review()
    parts = []
    for s in segs:
        if not s.get("user_included"):
            continue
        if (review.get(str(s["seg_index"])) or {}).get("status") == "rejected":
            continue
        beats = ",".join(f"{b.get('index')}:{b.get('file') or ''}"
                         for b in s.get("beats", []))
        parts.append("|".join([
            str(s.get("seg_index")), f"{float(s.get('dur', 0)):.3f}",
            str(s.get("panel_id")), str(s.get("crop_bbox_norm")), beats]))
        if s.get("rotation_deg", 0):
            parts[-1] += f"|rotation:{s['rotation_deg']}"
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def text_signature(pdir):
    """Fingerprint of what the video SAYS: every spoken line of the segments
    that reach the video. cut_signature leaves the words out, so a corrected
    line whose new recording fits the old slot left an approved video
    "current" and it posted with the old line (owner review, 2026-11-17)."""
    import hashlib
    review = _load_reviews_side(pdir)
    parts = []
    for s_ in _load_segments_from(pdir):
        if not s_.get("user_included") or (review.get(str(s_["seg_index"])) or {}).get("status") == "rejected":
            continue
        parts += [f"{b.get('index')}:{(b.get('text') or '').strip()}" for b in s_.get("beats", [])]
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def _changed_pieces(pdir):
    """For a merged video that is not posted: the chapters whose board changed
    after the chapter video that went into it, or that were rendered again
    since it was built. Regressor's Tale 30-38 (2026-11-17) still read "Watch
    the video ... Approve" after chapter 37's lines were corrected."""
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    if meta.get("kind") != "range" or not meta.get("merged_from"):
        return []
    if _read_json(os.path.join(pdir, UPLOADS_NAME)) or _read_json(os.path.join(pdir, "publishes.json")):
        return []
    try:
        built = max(os.path.getmtime(os.path.join(pdir, "exports", f))
                    for f in os.listdir(os.path.join(pdir, "exports")) if f.endswith(".mp4"))
    except (OSError, ValueError):
        return []
    out = []
    for pc in meta["merged_from"]:
        pid = pc.get("project") or ""
        if not pid or "/" in pid or ".." in pid:
            continue
        cp = os.path.join(os.path.dirname(pdir.rstrip("/")), pid)
        try:
            used = os.path.getmtime(os.path.join(cp, "exports", pc.get("name") or ""))
        except OSError:
            continue                              # its video was put away: nothing to compare
        try:
            changed = os.path.getmtime(os.path.join(cp, "segments.json")) > used + 60
        except OSError:
            changed = False
        if not changed:
            try:
                changed = any(f.endswith(".mp4") and not f.endswith(".part.mp4") and f != pc.get("name")
                              and os.path.getmtime(os.path.join(cp, "exports", f)) > built
                              for f in os.listdir(os.path.join(cp, "exports")))
            except OSError:
                changed = False
        if changed:
            out.append(pid)
    return out


def _load_segments_from(pdir):
    try:
        with open(os.path.join(pdir, "segments.json"), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _load_reviews_side(pdir):
    """The per-SEGMENT review.json (approve/reject), for a given project."""
    try:
        with open(os.path.join(pdir, "review.json"), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_reviews(pdir):
    """The per-EXPORT review records (Phase A)."""
    try:
        with open(os.path.join(pdir, REVIEWS_NAME), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_reviews(pdir, data):
    tmp = os.path.join(pdir, REVIEWS_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, os.path.join(pdir, REVIEWS_NAME))


def review_state(pdir, name, rec=None, current_sig=None):
    """Stored status plus the DERIVED superseded flag.

    superseded is never stored — it is a comparison against the cut as it
    stands right now, so it stays true after later edits without anyone having
    to remember to update the record.
    """
    recs = load_reviews(pdir)
    rec = rec if rec is not None else (recs.get(name) or {})
    sig = current_sig if current_sig is not None else cut_signature(pdir=pdir)
    status = rec.get("status") or "review_pending"
    superseded = bool(rec.get("cut_signature") and rec["cut_signature"] != sig)
    if rec.get("text_signature") and rec["text_signature"] != text_signature(pdir):
        superseded = True                         # a spoken line changed after the verdict
    pieces = _changed_pieces(pdir)
    if pieces:
        superseded = True                         # a chapter in this merged video changed
    media_changed = bool(rec.get("media_identity") and
                         rec["media_identity"] != _mqa.identity(pdir, name))
    if _mqa.enforcement_enabled():
        superseded = superseded or media_changed
    return {"status": status, "notes": rec.get("notes", ""),
            "reviewed_at": rec.get("reviewed_at"),
            "reviewed_by": rec.get("reviewed_by"),
            "cut_signature": rec.get("cut_signature"),
            "current_signature": sig, "superseded": superseded,
            "changed_pieces": pieces,
            "media_superseded": media_changed,
            "history": rec.get("history", [])}


def latest_export(project=""):
    """Newest export for a project: (name, project_id) or (None, project_id)."""
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    d = os.path.join(pdir, "exports")
    best, best_m = None, -1
    try:
        for f in os.listdir(d):
            if not f.endswith(".mp4"):
                continue
            m = os.stat(os.path.join(d, f)).st_mtime
            if m > best_m:
                best, best_m = f, m
    except OSError:
        pass
    return best, pid


_QC_CACHE = {}


def _qc_bundle(pdir, name):
    """Cached until the timeline, the segment review or the video changes
    (owner, 2026-10-05: "Watch the video loads very slowly" — /api/review
    took 4.7 s, almost all of it re-validating the timeline on every open)."""
    def _m(*p):
        try:
            return os.stat(os.path.join(pdir, *p)).st_mtime_ns
        except OSError:
            return 0
    key = (os.path.abspath(pdir), name, _m("segments.json"), _m("review.json"),
           _m("project.json"), _m("exports", os.path.basename(name or "")))
    hit = _QC_CACHE.get(key)
    if hit is not None:
        return hit
    out = _qc_bundle_build(pdir, name)
    if len(_QC_CACHE) > 200:
        _QC_CACHE.clear()
    _QC_CACHE[key] = out
    return out


def _qc_bundle_build(pdir, name):
    """Existing signals only — surfaced, not recomputed."""
    import storyboard_edit as _sbe
    meta = {}
    try:
        meta = json.load(open(os.path.join(pdir, "project.json")))
    except Exception:
        pass
    segs = _load_segments_from(pdir)
    side = _load_reviews_side(pdir)
    inc = [s for s in segs if s.get("user_included")
           and (side.get(str(s["seg_index"])) or {}).get("status") != "rejected"]
    holds, i = [], 0
    while i < len(inc):
        j = i
        while j + 1 < len(inc) and inc[j + 1]["panel_id"] == inc[i]["panel_id"]:
            j += 1
        if j > i:
            dur = sum(x.get("dur", 0) for x in inc[i:j + 1])
            if dur > 12.0:
                holds.append({"panel": inc[i]["panel_id"], "seconds": round(dur, 1)})
        i = j + 1
    silent = [s["seg_index"] for s in inc if not s.get("beats")]
    try:
        v = _sbe.validate_timeline(pdir)
    except Exception as e:
        v = {"ok": None, "errors": [], "warnings": [], "note": str(e)}
    mm = meta.get("match_method") or "unknown"
    job = None
    for f in os.listdir(_jobs_dir()):
        if not f.startswith("render_"):
            continue
        try:
            rec = json.load(open(os.path.join(_jobs_dir(), f)))
        except Exception:
            continue
        if rec.get("export") == name:
            job = rec
            break
    return {
        "match_method": mm,
        "semantic": ("gemini-embeddings" in mm or mm.startswith("embeddings")),
        "embed_fallback_reason": meta.get("embed_fallback_reason") or "",
        "unsplit_long_holds": meta.get("unsplit_long_holds") or [],
        "split_coverage": meta.get("split_coverage"),
        "n_pages": meta.get("n_pages"),
        "scrape_warning": meta.get("scrape_warning") or "",
        "segments_total": len(segs), "segments_in_video": len(inc),
        "runtime_s": round(sum(s.get("dur", 0) for s in inc), 1),
        "long_holds": holds, "silent_segments": silent,
        "validation": {"ok": v.get("ok"), "errors": v.get("errors", []),
                       "warnings": v.get("warnings", [])},
        "render_job": ({"ended": job.get("ended"), "clips": job.get("total"),
                        "status": job.get("status")} if job else None),
    }


def _record_export_media(pdir, name, **context):
    try:
        _mqa.capture_export(pdir, name, **context)
    except Exception as exc:
        _mqa.record_incomplete(pdir, name, exc)
        _ev("render", f"Final-media manifest incomplete: {str(exc)[:200]}", "warn")


def _release_gate_blockers(pdir, name):
    """Critical defects found by the script editor and final-media QA
    (release_gate.py). Returns nothing unless RELEASE_GATE is switched on."""
    try:
        import release_gate
        return release_gate.blocking(pdir, name)
    except Exception as e:  # noqa — an unreadable report must not post a video the gate was asked to hold
        import release_gate as _rg
        return [f"Release check could not run ({type(e).__name__}); nothing is released while "
                f"RELEASE_GATE is on."] if _rg.mode() != "off" else []


def _media_readiness_blockers(pdir, name):
    import qa_project_policy as policy
    if policy.restricted(pdir):
        return [policy.REASON]
    gate = _release_gate_blockers(pdir, name)
    if not _mqa.enforcement_enabled():
        return gate
    if not name:
        return gate + ["No export is available for final-media QA."]
    try:
        return gate + _mqa.blockers(pdir, name, load_reviews(pdir).get(name))
    except Exception:
        return gate + ["Final-media QA is unavailable; publication cannot proceed while enforcement is enabled."]


class MediaQaIn(BaseModel):
    project: str
    name: str


@app.get("/api/media-qa")
def api_media_qa(project: str, name: str = ""):
    pdir = project_dir_for(project)
    if not name:
        name, _pid = latest_export(project)
    if not name:
        return {"status": "not_checked", "findings": [], "note": "No export yet.",
                "enforced": _mqa.enforcement_enabled()}
    try:
        return {"name": os.path.basename(name), **_mqa.status(pdir, os.path.basename(name))}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/media-qa")
def api_media_qa_start(body: MediaQaIn):
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name)
    if not name.endswith(".mp4") or not _export_stat(pdir, name):
        raise HTTPException(404, "The MP4 export no longer exists.")
    return {"started": _mqa.start(pdir, name), **_mqa.status(pdir, name)}


def _export_stat(pdir, name):
    p = os.path.join(pdir, "exports", os.path.basename(name))
    if not os.path.exists(p):
        return None
    st = os.stat(p)
    return {"size_mb": round(st.st_size / 1e6, 1), "mtime": st.st_mtime}


@app.get("/api/review")
def api_review(project: str = "", name: str = ""):
    """Everything the review page needs, in one call."""
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    if not name:
        name, pid = latest_export(project or pid)
    if not name and not project:
        # Opened directly while the board's chapter has no video: answer with
        # the newest video from ANY chapter here, instead of "missing" and a
        # second round trip from the page to go and find one.
        newest = None
        for _pid, _d in _all_export_dirs():
            try:
                for f in os.listdir(_d):
                    if f.endswith(".mp4"):
                        m = os.stat(os.path.join(_d, f)).st_mtime
                        if newest is None or m > newest[0]:
                            newest = (m, _pid, f)
            except OSError:
                pass
        if newest:
            pid, name = newest[1], newest[2]
            pdir = project_dir_for(pid)
    exports = []
    d = os.path.join(pdir, "exports")
    recs = load_reviews(pdir)
    sig = cut_signature(pdir=pdir)
    try:
        for f in sorted(os.listdir(d)):
            if not f.endswith(".mp4"):
                continue
            st = os.stat(os.path.join(d, f))
            rs = review_state(pdir, f, recs.get(f), sig)
            exports.append({"name": f, "mtime": st.st_mtime,
                            "size_mb": round(st.st_size / 1e6, 1),
                            "status": rs["status"], "superseded": rs["superseded"]})
    except OSError:
        pass
    exports.sort(key=lambda e: e["mtime"], reverse=True)
    if not name:
        return {"project": pid, "name": None, "exports": [], "missing": True,
                "reason": "no export has been rendered for this project yet"}
    stat = _export_stat(pdir, name)
    return {"project": pid, "name": name, "exports": exports,
            "file_present": stat is not None, "stat": stat,
            "url": f"/export/{name}?project={pid}",
            "review": review_state(pdir, name, recs.get(name), sig),
            "qc": _qc_bundle(pdir, name), "media_qa": _mqa.status(pdir, name)}


def singles_may_post():
    """Owner, 2026-12-21: "All videos have to be merged before it ever goes to ready to
    post." SINGLES_TO_POST=1 on Railway is the undo (single chapters may be approved again)."""
    return os.environ.get("SINGLES_TO_POST", "").strip().lower() in ("1", "true", "yes", "on")


def _single_never_posts(pdir):
    """Why a single chapter may not be approved or queued, or None for a merged video."""
    if singles_may_post():
        return None
    try:
        meta = _read_json(os.path.join(pdir, "project.json")) or {}
    except Exception:  # noqa
        meta = {}
    if meta.get("kind") == "range":
        return None
    return (f"{_pretty(os.path.basename(pdir.rstrip('/')))} is a single chapter: only merged videos go to "
            "Ready to post — it joins the series' next merged video")


def _single_should_merge(pdir):
    """Why this single chapter should not be approved to post on its own, or None.
    Owner, 2026-11-08: Stellar 136 was approved as a single right after the
    not-yet-posted 129-135 merge instead of joining it. A chapter of a series that
    is posted as merges joins the unposted merge it follows, or waits for the next
    merge; ReviewIn.allow_single (or an AUTO_APPEND_HOLD test) posts it alone."""
    import ingest as _i
    try:
        sid, _s, n, meta = _series_ident(pdir)
    except Exception:  # noqa
        return None
    if not sid or n is None or meta.get("kind") == "range":
        return None
    n = int(n)
    hold = _auto_append_holds().get(sid)
    if hold is not None and n >= hold:
        return None
    posted = _posted_spans().get(sid, [])
    if any(a_ <= n <= e_ for a_, e_, _p in posted):
        return None                                   # the render guard's case, not this one
    unposted = []
    for pid in os.listdir(_i.PROJECTS):
        rd = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(rd):
            continue
        try:
            rsid, _x, _y, rm = _series_ident(rd)
            if rsid != sid or rm.get("kind") != "range" or _posted_names(rd):
                continue
            b_ = rm.get("build") or {}
            if b_.get("status") != "done":
                continue
            ex = b_.get("export") or ""
            if ex and review_state(rd, ex)["status"] in ("sent_back", "merged"):
                continue
            unposted.append((int(rm["chapters_start"]), int(rm["chapters_end"])))
        except Exception:  # noqa — an unreadable folder is not a merge
            continue
    if not unposted and not any(a_ != e_ for a_, e_, _p in posted):
        return None                                   # this series isn't posted as merges
    name = _pretty(os.path.basename(pdir.rstrip("/")))
    adj = next(((a_, e_) for a_, e_ in sorted(unposted) if a_ <= n - 1 <= e_), None)
    if adj:
        return (f"{name} belongs in the merge {adj[0]}-{adj[1]}, which hasn't posted yet — rebuild it as "
                f"{adj[0]}-{n} instead of posting this chapter on its own (allow_single posts it alone)")
    end = max((e_ for _a, e_, _p in posted), default=None)
    if end is not None and n > end:
        if _auto_append_mode() == "cumulative":
            return (f"{name} is added to the posted video ending at {end} once "
                    f"{_auto_append_min()} new chapter(s) are ready (allow_single posts it alone)")
        return (f"{name} waits for the next merge, which starts at {end + 1} once "
                f"{_auto_append_min()} chapters are ready (allow_single posts it alone)")
    return None


class ReviewIn(BaseModel):
    project: str = ""
    name: str
    status: str = ""       # approved | sent_back | review_pending ("" = notes only)
    notes: str = ""
    allow_single: bool = False   # approve a chapter on its own though its series merges


@app.post("/api/review")
def api_review_save(body: ReviewIn):
    """Record a verdict and/or notes against ONE export.

    Notes save independently of a verdict, so a half-finished review is not
    lost. The record stamps the cut signature at decision time, which is what
    makes a later edit show up as superseded.
    """
    status = (body.status or "").strip()
    if status and status not in ("approved", "sent_back", "review_pending"):
        raise HTTPException(400, "status must be approved, sent_back or review_pending")
    pdir = project_dir_for(body.project)
    import qa_project_policy as policy
    if status == "approved" and policy.restricted(pdir):
        raise HTTPException(403, policy.REASON)
    if status == "approved":
        why = _single_never_posts(pdir)
        if why:
            raise HTTPException(409, why)
    if status == "approved" and not body.allow_single:
        why = _single_should_merge(pdir)
        if why:
            raise HTTPException(409, why)
    pid = os.path.basename(pdir.rstrip("/"))
    name = os.path.basename(body.name)
    if not name.endswith(".mp4"):
        raise HTTPException(400, "name must be an export filename")
    if status == "approved":
        pieces = _changed_pieces(pdir)
        if pieces:
            raise HTTPException(409, "This video was built before "
                                + ", ".join(_pretty(p) for p in pieces)
                                + " changed. Render the changed chapter again and rebuild this video, then approve.")
    recs = load_reviews(pdir)
    rec = recs.get(name) or {"history": []}
    if status and rec.get("status") and rec["status"] != status:
        rec.setdefault("history", []).append(
            {"status": rec["status"], "notes": rec.get("notes", ""),
             "at": rec.get("reviewed_at")})
    if status:
        rec["status"] = status
    rec["notes"] = body.notes
    rec["reviewed_at"] = time.time()
    rec.setdefault("reviewed_by", None)      # placeholder for multi-user later
    stat = _export_stat(pdir, name)
    rec["export_mtime"] = stat["mtime"] if stat else rec.get("export_mtime")
    if status:                                # a verdict pins the cut it judged
        rec["cut_signature"] = cut_signature(pdir=pdir)
        rec["text_signature"] = text_signature(pdir)
        rec["media_identity"] = _mqa.identity(pdir, name)
        if status == "approved":
            _pin_packaging(pdir, name, rec)
    recs[name] = rec
    save_reviews(pdir, recs)
    scheduled = _schedule_on_verdict(pid, name, status)
    return {"ok": True, "project": pid, "name": name,
            "review": review_state(pdir, name, rec), "scheduled": scheduled}


def _schedule_on_verdict(pid, name, status):
    """Owner, 2026-10-04: approving a video after reviewing it puts it in the
    next free posting slot; sending it back takes it off the queue."""
    import ingest as _i
    import publish_queue as _pq1
    try:
        if status == "approved":
            added, _skip = _pq1.add(_i.PROJECTS, [{"project": pid, "name": name}])
            if added:
                _ev("publish", f"{_pretty(pid)} approved → scheduled for the next free slot")
                _take_place_of_extended(pid, name)
            return True
        if status in ("sent_back", "review_pending"):
            for x in _pq1.load(_i.PROJECTS)["items"]:
                if (x["project"], x["name"]) == (pid, name) and x["status"] == "queued":
                    _pq1.remove(_i.PROJECTS, x["id"])
                    _ev("publish", f"{_pretty(pid)} sent back → taken off the queue")
    except Exception as e:  # noqa — the verdict itself is saved
        print(f"[review] queue not updated: {e}", flush=True)
    return False


def _take_place_of_extended(pid, name):
    """A longer video built over a waiting, approved one (auto_append
    ._extend_waiting, owner 2026-11-23) takes that one's place on the posting
    schedule once it is approved; the shorter one leaves the queue and goes to
    the Deleted bin (restorable). One that is already posting is left alone."""
    import ingest as _i
    import publish_queue as _pq1
    meta = _read_json(os.path.join(project_dir_for(pid), "project.json")) or {}
    olds = [o for o in ((meta.get("append") or {}).get("extends") or []) if o and o != pid]
    if not olds:
        return
    items = _pq1.load(_i.PROJECTS)["items"]
    queued = [x for x in items if x["status"] == "queued"]
    mine = next((x for x in queued if (x["project"], x["name"]) == (pid, name)), None)
    if not mine:
        return
    for old in olds:
        ox = next((x for x in queued if x["project"] == old), None)
        if any(x["project"] == old and x["status"] == "posting" for x in items):
            _ev("publish", f"{_pretty(old)} is posting right now — {_pretty(pid)} stays in the next free slot", "warn")
            continue
        if ox:
            order = [x["id"] for x in queued if x["id"] != mine["id"]]
            order.insert(order.index(ox["id"]), mine["id"])
            _pq1.reorder(_i.PROJECTS, order)
            queued = [x for x in _pq1.load(_i.PROJECTS)["items"] if x["status"] == "queued"]
        try:
            kept = api_range_unmerge(UnmergeIn(project=old)).get("kept_as")
            if kept:
                binned = f"{old}__{int(time.time())}"
                os.replace(os.path.join(_i.PROJECTS, kept), os.path.join(_trash_root(), binned))
                os.utime(os.path.join(_trash_root(), binned))
            _ev("publish", f"{_pretty(pid)} approved → takes {_pretty(old)}'s place on the schedule; "
                           f"{_pretty(old)} is in Deleted (restorable)", "ok")
        except Exception as e:  # noqa — the new video is queued either way
            _ev("publish", f"{_pretty(old)}: couldn't move aside after {_pretty(pid)} was approved — "
                           f"{getattr(e, 'detail', e)}", "warn")


# ====================================================================
#  PHASE B — publish PREPARATION. Metadata + a manual upload package.
#  No OAuth, no upload, no posting. The package exists so a human can upload
#  by hand, which keeps the rights decision with a person rather than a button.
# ====================================================================
PUBLISH_NAME = "publish.json"

# YouTube's own limits, enforced here so a package is never assembled from
# metadata the platform would reject.
YT_TITLE_MAX = 100
YT_DESC_MAX = 5000
YT_TAGS_CHARS_MAX = 500
YT_PRIVACY = ("private", "unlisted", "public")
# 1 = Film & Animation, 24 = Entertainment, 31 = Anime/Animation
YT_CATEGORIES = {"1": "Film & Animation", "24": "Entertainment", "31": "Anime/Animation"}


def _trim_tags_to_limit(tags, limit=YT_TAGS_CHARS_MAX):
    """Trim tags (in order) to fit YouTube's count — a tag with a space counts
    2 extra for its quotes (chapter_seo.tag_cost; 2026-10-14)."""
    if not tags or not isinstance(tags, list):
        return tags or []
    import chapter_seo as _cs
    return _cs.fit_tags(tags, limit)


def load_publish(pdir):
    try:
        with open(os.path.join(pdir, PUBLISH_NAME), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


PACKAGING_LOG = "packaging_revisions.jsonl"
_SEO_ACTOR = threading.local()     # "auto" while automatic preparation applies SEO; otherwise a person


def _packaging_note(pdir, **entry):
    """Append one line to the chapter's packaging history (who changed what,
    or what an automatic step was stopped from changing)."""
    try:
        with open(os.path.join(pdir, PACKAGING_LOG), "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _short_hash(v):
    return hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:16]


def save_publish(pdir, data, actor="auto", why=""):
    """Store publish details (title, description, tags, channels, privacy …).

    Packaging lock (2026-11-14): the details of an export that is approved, in
    the posting queue, being posted, scheduled or posted are changed ONLY by a
    person acting on that video (actor="owner"). Every other writer — series
    defaults, automatic SEO, title repair at start-up, tag trimming — passes
    through here as actor="auto": its change to a locked export is dropped,
    the stored details stay, and the attempt is written to the packaging
    history. Changes that are applied are recorded there too."""
    if isinstance(data, dict):
        for k, item in data.items():
            if isinstance(item, dict) and "tags" in item and isinstance(item["tags"], list):
                item["tags"] = _trim_tags_to_limit(item["tags"], YT_TAGS_CHARS_MAX)
        old = load_publish(pdir)
        try:
            locked = _metadata_locked(pdir)
        except Exception:  # noqa — cannot tell what is locked: change nothing automatic
            locked = {k: "lock state unreadable" for k in data} if actor != "owner" else {}
        for k in list(data):
            before, after = old.get(k), data[k]
            if before == after:
                continue
            fields = sorted(f for f in set(before or {}) | set(after or {})
                            if (before or {}).get(f) != (after or {}).get(f) and not f.startswith("_")) \
                if isinstance(after, dict) and isinstance(before or {}, dict) else ["*"]
            if k in locked and actor != "owner":
                # Nothing a person saw is changed. A field that is still EMPTY
                # in the stored details may be filled in (late SEO after the
                # spend day resets); that is recorded too.
                filled = []
                if isinstance(before, dict) and isinstance(after, dict):
                    kept = dict(before)
                    for f in fields:
                        if before.get(f) in (None, "", [], {}) and after.get(f) not in (None, "", [], {}):
                            kept[f] = after[f]
                            filled.append(f)
                    data[k] = kept
                elif before is None:
                    data.pop(k)       # no details of its own: it reads the draft / defaults it was approved with
                else:
                    data[k] = before
                stopped = [f for f in fields if f not in filled]
                if stopped:
                    _packaging_note(pdir, export=k, actor=actor, why=why, blocked=locked[k], fields=stopped)
                if filled:
                    _packaging_note(pdir, export=k, actor=actor, why=why or "filled in a field that was empty",
                                    fields=filled, filled_empty=True, locked=locked[k])
                continue
            if fields:
                _packaging_note(pdir, export=k, actor=actor, why=why, fields=fields,
                                before=_short_hash(before), after=_short_hash(after),
                                **({"title": [(before or {}).get("title"), (after or {}).get("title")]}
                                   if "title" in fields else {}))
        if actor != "owner" and DRAFT in data and data.get(DRAFT) != old.get(DRAFT) \
                and any(k not in old for k in locked if k != DRAFT):
            data[DRAFT] = old.get(DRAFT) if old.get(DRAFT) is not None else data.pop(DRAFT) and None
            if data.get(DRAFT) is None:
                data.pop(DRAFT, None)
            _packaging_note(pdir, export=DRAFT, actor=actor, why=why,
                            blocked="a locked video reads these draft details", fields=["*"])
    tmp = os.path.join(pdir, PUBLISH_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, os.path.join(pdir, PUBLISH_NAME))


import studio_settings as _studio


def _make_title_template(title: str, chapter: str) -> str:
    ch = str(chapter).strip()
    if not ch or not title:
        return title or ""
    m = re.search(r"\b(Chapters?|Ch\.?|Episode|Ep\.?|Part|Pt\.?|#)\s*" + re.escape(ch) + r"\b", title, re.IGNORECASE)
    if m:
        prefix = "Chapter" if m.group(1).lower() == "chapters" else m.group(1)
        return title[:m.start()] + prefix + " {chapter}" + title[m.end():]
    m = re.search(r"\b" + re.escape(ch) + r"\b", title)
    if m:
        return title[:m.start()] + "{chapter}" + title[m.end():]
    return title.rstrip() + " Ch. {chapter}"


def _apply_title_template(template: str, chapter: str) -> str:
    if not template:
        return ""
    return template.replace("{chapter}", str(chapter).strip())


def _make_desc_template(desc: str, chapter: str) -> str:
    ch = str(chapter).strip()
    if not ch or not desc:
        return desc or ""
    out = re.sub(r"\bChapters\s*" + re.escape(ch) + r"\b", "Chapter {chapter}", desc, flags=re.IGNORECASE)
    return re.sub(r"\b(Chapter|Ch\.?|Episode|Ep\.?|Part|Pt\.?|#)\s*" + re.escape(ch) + r"\b", r"\1 {chapter}", out, flags=re.IGNORECASE)


def _apply_desc_template(template: str, chapter: str) -> str:
    if not template:
        return ""
    return template.replace("{chapter}", str(chapter).strip())


def _adapt_tags_for_chapter(tags, series_name, ch_n):
    if not tags:
        return []
    if ch_n is None:
        return list(tags)
    try:
        f = float(ch_n)
        c = str(int(f)) if f.is_integer() else str(f)
    except Exception:
        c = str(ch_n).strip()
    adapted = []
    # was written with literal backspace characters, so it never matched (2026-10-12)
    ch_pattern = re.compile(r'\b(chapters?|ch)\s*\d+(?:\s*-\s*\d+)?\b', re.IGNORECASE)
    for t in tags:
        if ch_pattern.search(t):
            adapted.append(ch_pattern.sub(f"chapter {c}", t))
        else:
            adapted.append(t)
    if series_name:
        s_low = series_name.lower().strip()
        prim = f"{s_low} chapter {c}"
        if prim not in [x.lower() for x in adapted]:
            adapted.insert(0, prim)
    seen = set()
    adapted = [t for t in adapted if not (t.lower() in seen or seen.add(t.lower()))]
    return _trim_tags_to_limit(adapted, YT_TAGS_CHARS_MAX)


def _thumb_sha(pdir, name):
    import thumbnail as _tb
    try:
        path = _tb.path_for(pdir, name)
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except Exception:  # noqa — no thumbnail yet
        return None


def _thumbnail_changed(pdir, name, before, actor, why):
    """History line for a thumbnail change; a person changing the thumbnail of
    an approved video un-pins the upload thumbnail fixed at approval."""
    after = _thumb_sha(pdir, name)
    if after == before:
        return
    _packaging_note(pdir, export=name, actor=actor, why=why, fields=["thumbnail"],
                    before=(before or "")[:16], after=(after or "")[:16])
    recs = load_reviews(pdir)
    pk = (recs.get(name) or {}).get("packaging")
    if pk and pk.get("upload_thumb"):
        pk.pop("upload_thumb", None)
        pk.pop("upload_thumb_sha256", None)
        pk["thumb_sha256"] = after
        save_reviews(pdir, recs)


def _pin_packaging(pdir, name, rec):
    """At approval: fix what this video will be uploaded with. Records the
    details' fingerprint and the thumbnail, and works out NOW the thumbnail
    the upload will carry (the series master + chapter badge when the series
    has one — owner rule 2026-11-07) so that what is approved is what is
    uploaded: nothing is substituted later behind the approval."""
    import shutil as _sh
    import thumbnail as _tb
    md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
    pin = {"at": time.time(),
           "details": _short_hash({k: md.get(k) for k in ("title", "description", "tags", "targets", "privacy",
                                                           "playlist", "youtube_playlist_id", "category_id",
                                                           "made_for_kids", "first_comment")}),
           "thumb_sha256": _thumb_sha(pdir, name)}
    try:
        stored = _tb.path_for(pdir, name) or None
        final = _series_master_thumb(pdir, stored)
        if final and os.path.isfile(final):
            keep = os.path.join(pdir, "exports", "_thumbs", "approved_" + os.path.splitext(name)[0]
                                + os.path.splitext(final)[1])
            if os.path.abspath(final) != os.path.abspath(keep):
                os.makedirs(os.path.dirname(keep), exist_ok=True)
                _sh.copyfile(final, keep)
            with open(keep, "rb") as f:
                pin.update(upload_thumb=os.path.basename(keep), upload_thumb_sha256=hashlib.sha256(f.read()).hexdigest(),
                           series_master=bool(stored is None or os.path.abspath(final) != os.path.abspath(stored)))
    except Exception as e:  # noqa — approval is never refused over the thumbnail
        pin["upload_thumb_error"] = str(e)[:160]
    rec["packaging"] = pin
    _packaging_note(pdir, export=name, actor="owner", why="approved — packaging pinned", fields=["approval"],
                    after=pin["details"])
    return pin


def _pinned_upload_thumb(pdir, name):
    """The thumbnail fixed at approval, if it is still exactly that file."""
    pk = (load_reviews(pdir).get(name) or {}).get("packaging") or {}
    fn = pk.get("upload_thumb")
    if not fn:
        return None
    path = os.path.join(pdir, "exports", "_thumbs", os.path.basename(fn))
    try:
        with open(path, "rb") as f:
            ok = hashlib.sha256(f.read()).hexdigest() == pk.get("upload_thumb_sha256")
    except OSError:
        return None
    return path if ok else None


def _metadata_locked(pdir, queued=None):
    """{export name: why} for the videos of this chapter whose title,
    description, tags and channels a person has already signed off or that
    have gone out: approved in Video review, in the posting queue, being
    posted, or posted. Series defaults must not rewrite these (review,
    2026-11-13: "Save as series defaults → apply to all" rewrote every stored
    video of the series, approved and posted ones included)."""
    pid = os.path.basename(pdir.rstrip("/"))
    out = {}
    for name, rec in (load_reviews(pdir) or {}).items():
        if (rec or {}).get("status") == "approved":
            out[name] = "approved"
    for name, rec in (load_publishes(pdir) or {}).items():
        rec = rec or {}
        results = rec.get("results") or []
        if rec.get("status") in ("in_progress", "published", "partial") or any(
                r.get("status") in ("submitted", "published", "unconfirmed") for r in results):
            out[name] = ("being posted" if rec.get("status") == "in_progress" else
                         "scheduled" if any(r.get("visibility") == "scheduled" for r in results) else "posted")
    if queued is None:
        import ingest as _i
        queued = {(it.get("project"), it.get("name")) for it in _pq.load(_i.PROJECTS).get("items", [])
                  if it.get("status") in _pq.ACTIVE}
    for qp, qn in queued:
        if qp == pid:
            out.setdefault(qn, "in the posting queue")
    return out


_PROPAGATE_LAST = {"protected": 0}


def _propagate_series_defaults(sid, series, pack, only=None, dry=False):
    """Apply the series' saved defaults to its videos' details.

    Default: every video that is NOT locked (new drafts, videos still in
    review). Locked videos — approved, queued, being posted, scheduled, posted
    — are left alone and counted in _PROPAGATE_LAST["protected"].

    only={(project, export)}: a retroactive update of exactly those videos,
    locked or not — an explicit, targeted owner action. dry=True changes
    nothing and returns the list of what would change (the preview)."""
    import ingest as _i
    root = _i.PROJECTS
    applied = 0
    preview = []
    _PROPAGATE_LAST["protected"] = 0
    try:
        queued = {(it.get("project"), it.get("name")) for it in _pq.load(root).get("items", [])
                  if it.get("status") in _pq.ACTIVE}
    except Exception:  # noqa — without the queue, approvals and posts still protect
        queued = set()
    t_tmpl = pack.get("title_template")
    d_tmpl = pack.get("description_template")
    tags = pack.get("default_tags")
    playlist = pack.get("playlist_id")
    privacy = pack.get("default_privacy")
    targets = pack.get("default_targets")
    extra = {k: pack[pk] for k, pk in (("category_id", "default_category"), ("made_for_kids", "default_made_for_kids"),
                                       ("synthetic_disclosure", "default_synthetic_disclosure")) if pk in pack}

    for f in os.listdir(root):
        pdir = os.path.join(root, f)
        if not os.path.isdir(pdir) or f.startswith("_"):
            continue
        try:
            csid, cseries, ch_n, cmeta = _series_ident(pdir)
            if csid != sid:
                continue
            ch_label = str(cmeta.get("chapter") or (ch_n if ch_n is not None else "")).strip()
            store = load_publish(pdir)
            locked = _metadata_locked(pdir, queued)
            target_keys = list(store.keys())
            if DRAFT not in target_keys:
                target_keys.append(DRAFT)
            # a signed-off video with no details of its own reads the draft
            draft_feeds_locked = any(k not in store for k in locked)
            touched = False
            for k in target_keys:
                if only is not None:
                    if (f, k) not in only:
                        continue
                elif k in locked or (k == DRAFT and draft_feeds_locked):
                    _PROPAGATE_LAST["protected"] += 1
                    if not dry:
                        continue
                before_item = dict(store.get(k) or {})
                touched = True
                item = dict(store.get(k) or {})
                if t_tmpl:
                    item["title"] = _apply_title_template(t_tmpl, ch_label)
                if d_tmpl:
                    item["description"] = _apply_desc_template(d_tmpl, ch_label)
                    if cmeta.get("kind") == "range":
                        marks = (cmeta.get("build") or {}).get("marks")
                        if marks:
                            ts_lines = []
                            for c_num, sec_mark in marks:
                                mins = int(sec_mark // 60)
                                s = int(sec_mark % 60)
                                hrs = mins // 60
                                m = mins % 60
                                time_str = f"{hrs}:{m:02d}:{s:02d}" if hrs > 0 else f"{m:02d}:{s:02d}"
                                ts_lines.append(f"{time_str} Chapter {c_num}")
                            if ts_lines and "Timestamps:" not in item["description"]:
                                item["description"] = item["description"].rstrip() + "\n\nTimestamps:\n" + "\n".join(ts_lines)
                if tags:
                    item["tags"] = _adapt_tags_for_chapter(tags, cseries, ch_label)
                if playlist:
                    item["playlist"] = playlist
                if privacy:
                    item["privacy"] = privacy
                if targets:
                    item["targets"] = list(targets)
                item.update(extra)
                if dry:
                    diff = {x: [before_item.get(x), item.get(x)] for x in sorted(set(before_item) | set(item))
                            if before_item.get(x) != item.get(x)}
                    if diff:
                        preview.append({"project": f, "name": k, "locked": locked.get(k), "changes": diff})
                    continue
                store[k] = item
            if touched and not dry:
                save_publish(pdir, store, actor="owner" if only is not None else "auto",
                             why="series defaults applied to chosen videos" if only is not None else "series defaults")
                applied += 1
        except Exception as e:
            print(f"[propagate_series_defaults] error on {f}: {e}", flush=True)

    if dry:
        return preview
    if only is None:
        try:
            # skips every locked video (_thumb_keep_reason)
            _rerender_chosen_thumbnails(force_cover_default=True)
        except Exception as e:
            print(f"[propagate_series_defaults] thumbnail rerender error: {e}", flush=True)

    return applied


class SeriesRetroIn(BaseModel):
    series_id: str = ""
    exports: list[list[str]] | None = None      # [[project, export name], …] — exactly these
    apply: bool = False


@app.post("/api/series/defaults/retroactive")
def api_series_defaults_retroactive(body: SeriesRetroIn):
    """Retroactive series defaults, in two steps (2026-11-14). Series defaults
    reach new drafts and unreviewed videos by themselves; an approved, queued,
    scheduled or posted video changes only here.
      apply=false  the preview: every video of the series whose details would
                   change, each marked with why it is locked
      apply=true   changes exactly the videos listed in `exports`
    Details only — thumbnails are never changed by this."""
    import series_pack as _sp
    sid = (body.series_id or "").strip()
    pack = _sp.load(_yt_root(), sid) if sid else None
    if not pack:
        raise HTTPException(404, "no saved defaults for this series")
    if not body.apply:
        return {"ok": True, "series_id": sid, "applied": 0,
                "preview": _propagate_series_defaults(sid, sid, pack, dry=True)}
    chosen = {(str(x[0]), str(x[1])) for x in (body.exports or []) if isinstance(x, list) and len(x) == 2}
    if not chosen:
        raise HTTPException(400, "list the videos to change in `exports` — see the preview (apply=false)")
    n = _propagate_series_defaults(sid, sid, pack, only=chosen)
    _ev("publish", f"{sid}: series defaults applied to {len(chosen)} chosen video(s) by the owner", "ok")
    return {"ok": True, "series_id": sid, "applied": n, "exports": sorted(chosen)}


def _channel_registry():
    """The channel registry (channels.py). Raises channels.RegistryError when
    the saved file is invalid — never a silent fallback to another channel."""
    import channels as _ch
    import ingest as _i
    return _ch.load(_i.PROJECTS, _studio.publish_defaults().get("targets") or [])


_LIB_IDS = {"at": 0.0, "map": {}}


def _series_ids_of(pdir):
    """Every id a registry entry may use for this chapter's series: the
    project form (fog-land-9299) and the Library form (fog-land, found by
    the chapter's link; a merged video without a link borrows one from a
    chapter of the same series)."""
    import ingest as _i
    import watchlist as _wl
    try:
        sid, _s, _n, meta = _series_ident(pdir)
    except Exception:  # noqa
        return set()
    ids = {sid} if sid else set()
    if not sid:
        return ids
    if time.time() - _LIB_IDS["at"] > 300:
        _LIB_IDS.update(at=time.time(), map={})
    if sid not in _LIB_IDS["map"]:
        url = meta.get("url") or ""
        if not url and os.path.isdir(_i.PROJECTS):
            for p in sorted(os.listdir(_i.PROJECTS)):
                if p.startswith("_") or not p.startswith(sid.split("_")[0]):
                    continue
                try:
                    s2, _x, _y, m2 = _series_ident(os.path.join(_i.PROJECTS, p))
                except Exception:  # noqa
                    continue
                if s2 == sid and m2.get("url"):
                    url = m2["url"]
                    break
        lib = None
        if url:
            try:
                ws = _wl.find_by_mirror(_wl.load(_wl_root()), url)[0]
                lib = (ws or {}).get("id")
            except Exception:  # noqa
                lib = None
        _LIB_IDS["map"][sid] = lib
    if _LIB_IDS["map"].get(sid):
        ids.add(_LIB_IDS["map"][sid])
    return ids


def _assigned_channel_targets(pdir):
    """Targets of the channel this series is EXPLICITLY assigned to in the
    registry ([] = not assigned). An explicit assignment beats the series'
    saved default targets (owner 2026-12-14: Naver series go to Heron only)."""
    import channels as _ch
    reg = _channel_registry()
    if reg.get("implicit"):
        return []
    c = _ch.assigned(reg, _series_ids_of(pdir))
    return list((c or {}).get("targets") or [])


def _channel_guard(pdir, targets):
    """'' when these targets may be used for this chapter's series, else why not."""
    import channels as _ch
    reg = _channel_registry()
    if reg.get("implicit"):
        return ""
    return _ch.check_targets(reg, _series_ids_of(pdir), targets)


def _posting_checks(pdir, name, md):
    """Owner, 2026-12-15: the check that replaces the Posting Review sheet, run before
    every upload (posting_checks.py): one Claude read of the script for copied text and
    spoilers. '' when the video may post, else why not. (The AI label is sent on every
    upload by upload_post; the channel rules are _channel_guard.) POST_SCRIPT_CHECK_OFF=1
    skips the Claude read."""
    import posting_checks as _pc
    if os.environ.get("POST_SCRIPT_CHECK_OFF", "").strip().lower() in ("1", "true", "yes", "on"):
        return ""
    try:
        res = _pc.script_review(pdir, name, md)
    except _pc.PostCheckError as e:
        return str(e)
    if not res["ok"]:
        return "script check: " + _pc.problems_text(res)
    return ""


def _channel_brand(pdir):
    """(title suffix, brand hashtag) for the channel this series posts to
    (owner 2026-12-26: Heron videos went out as "... | Flamingo Recap" with
    #FlamingoRecap). A channel's branding.title_suffix wins; the default
    channel (Flamingo) keeps its old brand; any other channel without one
    gets none — never another channel's name. Unknown/broken registry: the
    old Flamingo brand, as before."""
    import channels as _ch
    legacy = (" | Flamingo Recap", "#FlamingoRecap")
    try:
        reg = _channel_registry()
        if reg.get("implicit"):
            return legacy
        tg = set(_channel_targets(pdir) or [])
        c = next((c for c in reg.get("channels") or [] if tg & set(c.get("targets") or [])), None)
    except Exception:  # noqa — keep the old behaviour when the channel is unknown
        return legacy
    if not c:
        return legacy
    suf = ((c.get("branding") or {}).get("title_suffix") or "").strip()
    if suf:
        suf = " " + suf if suf.startswith("|") else " | " + suf
        return suf, "#" + re.sub(r"[^A-Za-z0-9]", "", suf.lstrip(" |"))
    if c.get("id") == reg.get("default_channel"):
        return legacy
    return "", ""


def _channel_targets(pdir):
    """Upload targets of the channel this chapter's series belongs to; [] when
    there is no saved registry (the studio default then applies, as before).
    An invalid registry is an error for the caller: a video must not go to a
    default channel because its channel's entry is broken."""
    import channels as _ch
    reg = _channel_registry()
    if reg.get("implicit"):
        return []
    explicit = _assigned_channel_targets(pdir)
    if explicit:
        return explicit
    try:
        sid = _series_ident(pdir)[0]
        genres = (_series_pack(pdir, refresh=False) or {}).get("genre") or []
    except Exception:  # noqa — unknown series: the default channel
        sid, genres = None, []
    return _ch.targets_for(reg, sid, genres if isinstance(genres, list) else [genres])


def _publish_defaults_base(pdir):
    """Sensible starting metadata from what the project already knows."""
    meta = {}
    try:
        meta = json.load(open(os.path.join(pdir, "project.json")))
    except Exception:
        pass
    series = (meta.get("series") or "").strip()
    chapter = str(meta.get("chapter") or "").strip()
    if meta.get("kind") == "range":
        import range_compile as _rc
        import series_pack as _sp
        sid, _, _, _ = _series_ident(pdir)
        sp = _sp.load(_yt_root(), sid) if sid else None
        start = meta.get("chapters_start", 0)
        end = meta.get("chapters_end", 0)
        ch_label = f"{start}-{end}" if start and end else chapter

        # Title: apply user's saved series title template or B3 standard
        if sp and sp.get("title_template"):
            rtitle = _apply_title_template(sp["title_template"], ch_label)
        else:
            try:
                genre = (sp.get("genre") if sp else [""])[0] if sp else ""
                rtitle = _rc.title(series, start, end, 0, genre, suffix=_channel_brand(pdir)[0])[0]
            except Exception:
                rtitle = f"{series} Chapter {ch_label}"

        # Description: apply user's saved series description template
        if sp and sp.get("description_template"):
            rdesc = _apply_desc_template(sp["description_template"], ch_label)
        else:
            rdesc = f"Full recap of {series} chapters {ch_label}."

        # Tags: apply user's saved series default tags + compilation keywords
        base_tags = [t for t in [series, "manhwa recap", "recap"] if t]
        if sp and sp.get("default_tags"):
            base_tags = list(dict.fromkeys(base_tags + _adapt_tags_for_chapter(sp["default_tags"], series, ch_label)))

        return {
            "title": rtitle[:YT_TITLE_MAX],
            "description": rdesc,
            "tags": base_tags,
            "category_id": (sp.get("default_category") if sp else None) or "24",
            "privacy": (sp.get("default_privacy") if sp else None) or _studio.publish_defaults().get("privacy", "private"),
            "targets": list(_assigned_channel_targets(pdir) or (sp.get("default_targets") if sp else None) or _channel_targets(pdir)
                            or _studio.publish_defaults().get("targets") or []),
            "publish_at": "",
            "playlist": (sp.get("playlist_id") if sp else None) or series,
            "made_for_kids": bool((sp or {}).get("default_made_for_kids", False)),
            "synthetic_disclosure": bool((sp or {}).get("default_synthetic_disclosure", True)),
            "thumbnail": None
        }
    # Spec 06 B1: hook first, from the chapter's own narration until the SEO
    # writer's hook replaces it. No narration -> no hook, and the validator says so.
    import chapter_title as _ct
    hook = ""
    try:
        with open(os.path.join(pdir, "script.txt"), encoding="utf-8") as f:
            hook = _ct.hook_from_content(f.read(2000))
    except OSError:
        pass
    title = _ct.build(hook, series, chapter, YT_TITLE_MAX, _studio.title_template()) if series else "Chapter Recap"
    import series_pack as _sp
    sid, _, _, _ = _series_ident(pdir)
    sp = _sp.load(_yt_root(), sid) if sid else None
    base_tags = [t for t in [series, "recap", "manhwa"] if t]
    if sp and sp.get("default_tags"):
        base_tags = list(dict.fromkeys(base_tags + sp["default_tags"]))

    if sp and sp.get("title_template"):
        title = _apply_title_template(sp["title_template"], chapter)

    if sp and sp.get("description_template"):
        description = _apply_desc_template(sp["description_template"], chapter)
    else:
        description = (f"A recap of {series} chapter {chapter}."
                        if series else "A chapter recap.")

    return {
        "title": title[:YT_TITLE_MAX],
        "description": description,
        "tags": base_tags,
        "category_id": (sp.get("default_category") if sp else None) or "1",
        # Owner, 2026-10-04: default channel 🦩 Flamingo Remix (mk:youtube).
        # Privacy is private unless the owner saved "public" in ⚙️ Settings &
        # Channels (studio_settings.py) — never public by omission.
        "privacy": (sp.get("default_privacy") if sp else None) or _studio.publish_defaults().get("privacy", "private"),
        "targets": list(_assigned_channel_targets(pdir) or (sp.get("default_targets") if sp else None) or _channel_targets(pdir)
                            or _studio.publish_defaults().get("targets") or []),
        "publish_at": "",
        "playlist": (sp.get("playlist_id") if sp else None) or series,
        "made_for_kids": bool((sp or {}).get("default_made_for_kids", False)),
        # The narration is synthetic speech, so this starts TRUE — YouTube
        # requires disclosure of realistic altered or synthetic content.
        "synthetic_disclosure": bool((sp or {}).get("default_synthetic_disclosure", True)),
        "thumbnail": None,
    }


DRAFT = "_draft"     # per-chapter publish details prepared BEFORE a render (owner, 2026-10-04)
_DRAFT_FIELDS = ("title", "description", "tags", "category_id", "playlist", "made_for_kids", "synthetic_disclosure")


def publish_defaults(pdir):
    """Starting metadata for a video: what the project knows, then anything the
    owner prepared for the chapter before it was rendered (the draft)."""
    md = _publish_defaults_base(pdir)
    try:
        draft = load_publish(pdir).get(DRAFT) or {}
    except Exception:
        draft = {}
    for k in _DRAFT_FIELDS:
        if draft.get(k) not in (None, "", []):
            md[k] = draft[k]
    return md


def validate_publish(md, pdir=None, name=None):
    """Platform-limit problems, as a list of human sentences ([] == fine).

    With the export's project, the chapter-title rules of spec 06 B1 apply too
    (chapter_title.problems): hook first, no old "P{n} | … | #manhwa"
    pattern, no title identical to another export's."""
    out = []
    title = (md.get("title") or "").strip()
    if not title:
        out.append("A title is required.")
    elif len(title) > YT_TITLE_MAX:
        out.append(f"Title is {len(title)} characters; the limit is {YT_TITLE_MAX}.")
    meta = (_read_json(os.path.join(pdir, "project.json")) or {}) if pdir else {}
    if pdir and md.get("seo_v2"):
        # Spec 10 §9 Stage 3/4: failures block approval and posting
        import chapter_seo as _cseo
        try:
            _pk = _series_pack(pdir, refresh=False) or {}
            _sid, _sr, _n, _m = _series_ident(pdir)
            if _n is not None:
                out += _cseo.validate(md, _pk.get("series_name_en") or _sr, _n)
        except Exception:
            pass
    if title and pdir and meta.get("kind") == "range":
        import range_compile as _rc
        out += [p for p in _rc.problems(title, meta) if not p.startswith("Title is ")]
    elif title and pdir:
        import chapter_title as _ct
        import ingest as _ing
        pid = os.path.basename(pdir.rstrip("/"))
        others = _ct.existing_titles(_ing.PROJECTS, skip_project=pid)
        # Within this chapter, re-renders share one title by design; only an
        # export that actually went out (uploads.json / publishes.json) counts.
        went = set(_read_json(os.path.join(pdir, UPLOADS_NAME)) or {}) | \
            set(_read_json(os.path.join(pdir, "publishes.json")) or {})
        mine = load_publish(pdir)
        others += [m.get("title") for n, m in mine.items()
                   if n != name and n in went and isinstance(m, dict)]
        out += [p for p in _ct.problems(title, (meta.get("series") or "").strip(),
                                        str(meta.get("chapter") or ""), others)
                if not p.startswith("Title is ")]
    if pdir and md.get("summary_block"):
        # Spec 06 B2: block 2 must be written for THIS chapter — >80% word
        # 3-gram overlap with the previous chapter's is the templating signal.
        import description_blocks as _db
        prev = _prev_summary_block(pdir, name)
        ov = _db.block2_overlap(md["summary_block"], prev) if prev else 0.0
        if ov > _db.OVERLAP_MAX:
            out.append(f"The chapter summary (description block 2) repeats {int(round(ov * 100))}% of the "
                       "previous chapter's — rewrite it for this chapter (YouTube reads repeats as templated).")
    if len(md.get("description") or "") > YT_DESC_MAX:
        out.append(f"Description is over the {YT_DESC_MAX}-character limit.")
    tags = md.get("tags") or []
    if not isinstance(tags, list):
        out.append("Tags must be a list.")
    else:
        trimmed = _trim_tags_to_limit(tags, YT_TAGS_CHARS_MAX)
        if len(trimmed) != len(tags):
            md["tags"] = trimmed
            tags = trimmed
            if pdir and name:
                try:
                    store = load_publish(pdir)
                    if name in store and isinstance(store[name], dict):
                        store[name]["tags"] = trimmed
                        save_publish(pdir, store)
                except Exception:
                    pass
        import chapter_seo as _cs_t
        total = _cs_t.tag_chars(tags)              # YouTube's count (quotes included)
        if total > YT_TAGS_CHARS_MAX:
            out.append(f"Tags total {total} characters; the limit is {YT_TAGS_CHARS_MAX}.")
    if md.get("privacy") not in YT_PRIVACY:
        out.append(f"Privacy must be one of {', '.join(YT_PRIVACY)}.")
    if str(md.get("category_id")) not in YT_CATEGORIES:
        out.append("Pick a category.")
    if md.get("publish_at") and md.get("privacy") != "private":
        out.append("A scheduled publish time requires privacy to be private.")
    return out


def publish_readiness(pdir, name):
    """Whether a package may be assembled at all, and why not.

    Preparation is gated on the REVIEW verdict: a package is a step towards
    publishing, and publishing an unreviewed or stale cut is the mistake this
    whole phase exists to prevent.
    """
    rv = review_state(pdir, name)
    blockers = []
    if rv["status"] != "approved":
        blockers.append("This export has not been approved in Review yet.")
    if rv["superseded"]:
        blockers.append("The cut changed after this export was approved — "
                        "re-render and re-review before preparing it.")
    blockers += _media_readiness_blockers(pdir, name)
    return {"review_status": rv["status"], "superseded": rv["superseded"],
            "blockers": blockers, "ready": not blockers}


def _publish_payload(pdir, pid, name, md):
    """The one response shape the publish form is built from."""
    import thumbnail as _tb
    thumb = _tb.get(pdir, name)
    return {"project": pid, "name": name, "metadata": md,
            "problems": validate_publish(md, pdir, name),
            "readiness": publish_readiness(pdir, name),
            "seo": (__import__("seo").get(pdir, name, current_signature=cut_signature(pdir=pdir))
                    or __import__("seo").get(pdir, DRAFT) or None),
            "youtube_configured": __import__("yt_api").configured(),
            "thumbnail": thumb,
            "thumbcopilot": _thumb_state(pdir, name),
            "thumbnail_note": _tb.publish_note(bool(thumb)),
            "thumbnail_limits": {"max_bytes": _tb.MAX_BYTES,
                                 "formats": list(_tb.ALLOWED),
                                 "min_width": _tb.MIN_WIDTH,
                                 "ideal": list(_tb.IDEAL)},
            "preparing": (pid, name) in _PREPARING,
            "prepare_note": _PREP_NOTE.get((pid, name)),
            "categories": YT_CATEGORIES, "privacy_options": list(YT_PRIVACY),
            "limits": {"title": YT_TITLE_MAX, "description": YT_DESC_MAX,
                       "tags_chars": YT_TAGS_CHARS_MAX}}


@app.get("/api/publish")
def api_publish(project: str = "", name: str = ""):
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    if not name:
        name, pid = latest_export(project or pid)
    if not name:
        return {"project": pid, "name": None, "missing": True,
                "reason": "no export has been rendered for this project yet"}
    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    return _publish_payload(pdir, pid, name, md)


class ThumbIn(BaseModel):
    project: str = ""
    name: str


class PublishIn(BaseModel):
    project: str = ""
    name: str
    metadata: dict


class SeriesDefaultsIn(BaseModel):
    project: str
    name: str = ""
    metadata: dict = {}
    apply_all: bool = True


@app.post("/api/publish/series_defaults")
def api_publish_series_defaults(body: SeriesDefaultsIn):
    """Save title format, description template, tags, playlist, privacy,
    targets and thumbnail look as series defaults, and apply across all chapters."""
    pdir = project_dir_for(body.project)
    sid, series, chapter_n, meta = _series_ident(pdir)
    if not sid:
        raise HTTPException(400, "project has no series")
    # 2026-10-12 leak: on a merged video chapter_n is None, the template kept
    # "[32-33]" literally and every chapter got it. Use the real label.
    if meta.get("kind") == "range":
        chapter_n = f"{meta.get('chapters_start')}-{meta.get('chapters_end')}"
    elif chapter_n is None:
        chapter_n = str(meta.get("chapter") or "").strip()
    import series_pack as _sp
    import thumbnail_studio as tstudio
    root = _yt_root()
    pack = _series_pack(pdir) or {}
    md = body.metadata or {}

    title = (md.get("title") or "").strip()
    if title:
        pack["title_template"] = _make_title_template(title, chapter_n)

    desc = (md.get("description") or "").strip()
    if desc:
        pack["description_template"] = _make_desc_template(desc, chapter_n)

    if md.get("tags"):
        tags = md["tags"] if isinstance(md["tags"], list) else [t.strip() for t in str(md["tags"]).split(",") if t.strip()]
        pack["default_tags"] = list(dict.fromkeys(tags))
    if md.get("playlist") and re.fullmatch(r"(PL|UU|OL|FL)[\w-]{10,}", str(md["playlist"]).strip()):
        pack["playlist_id"] = str(md["playlist"]).strip()           # only a real ID, never the series name
    if md.get("privacy"):
        pack["default_privacy"] = str(md["privacy"])
    if md.get("targets"):
        pack["default_targets"] = list(md["targets"])
    # "for most things if not all" (owner, 2026-10-07)
    if md.get("category_id"):
        pack["default_category"] = str(md["category_id"])
    if "made_for_kids" in md:
        pack["default_made_for_kids"] = bool(md["made_for_kids"])
    if "synthetic_disclosure" in md:
        pack["default_synthetic_disclosure"] = bool(md["synthetic_disclosure"])

    # Lock thumbnail style for the series
    key = tstudio.series_key(meta)
    style = tstudio.load_style(_yt_root(), key)
    chosen_comp = None
    all_recs = tstudio.load_concepts(pdir)
    rec = all_recs.get(body.name or DRAFT) or {}
    if rec.get("chosen"):
        chosen_comp = rec["chosen"].get("composition")
    if chosen_comp:
        tstudio.approve_style(_yt_root(), key, style, composition=chosen_comp)
    else:
        tstudio.approve_style(_yt_root(), key, style)

    style = tstudio.load_style(_yt_root(), key)
    pack["thumbnail_dna"] = {"composition": style.get("composition"), "palette": style.get("palette"),
                             "badge": style.get("badge"), "approved": True}

    _sp.save(root, pack)

    applied = 0
    protected = 0
    if body.apply_all:
        applied = _propagate_series_defaults(sid, series, pack)
        protected = _PROPAGATE_LAST["protected"]

    _ev("publish", f"{series}: saved series defaults & applied to {applied} chapters"
        + (f"; {protected} approved, queued or posted video(s) kept their details" if protected else ""), "ok")
    return {"ok": True, "series": series, "pack": pack, "applied": applied, "protected": protected}


@app.post("/api/publish")
def api_publish_save(body: PublishIn):
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name)
    if not name.endswith(".mp4") and name != DRAFT:
        raise HTTPException(400, "name must be an export filename")
    md = {**publish_defaults(pdir), **(body.metadata or {})}
    if isinstance(md.get("tags"), str):
        md["tags"] = [t.strip() for t in md["tags"].split(",") if t.strip()]
    md["privacy"] = md.get("privacy") or "private"
    store = load_publish(pdir)
    store[name] = md
    if name == DRAFT:
        # The chapter page can show the pre-render form while a video exists;
        # what the owner typed there must reach the video that posts
        # (Mount Hua 181-184 posted the template title, 2026-10-27).
        latest = _cs._latest_export(pdir)
        if latest:
            rec = {**publish_defaults(pdir), **(store.get(latest) or {})}
            for k in _DRAFT_FIELDS:
                if k in (body.metadata or {}):
                    rec[k] = md[k]
            store[latest] = rec
    save_publish(pdir, store, actor="owner", why="details edited on the video's page")
    pid = os.path.basename(pdir.rstrip("/"))
    # Same shape as the GET. Returning a thinner object here emptied the
    # category and privacy dropdowns the moment anything was saved, because the
    # page assigns this response straight over its state.
    return {"ok": True, **_publish_payload(pdir, pid, name, md)}


@app.get("/api/publish/package")
def api_publish_package(project: str = "", name: str = ""):
    """A zip a human can upload by hand: metadata, a checklist, the thumbnail.

    The VIDEO is not bundled — exports run to hundreds of MB and are already
    downloadable from /export. The package carries everything you would
    otherwise retype into the upload form.
    """
    import io
    import zipfile
    from fastapi.responses import Response
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    if not name:
        name, pid = latest_export(project or pid)
    if not name:
        raise HTTPException(404, "no export to package")
    ready = publish_readiness(pdir, name)
    if not ready["ready"]:
        raise HTTPException(409, "not ready to package — " + " ".join(ready["blockers"]))
    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    problems = validate_publish(md, pdir, name)
    if problems:
        raise HTTPException(400, "fix the metadata first: " + " ".join(problems))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("metadata.json", json.dumps(md, indent=2))
        lines = [
            f"UPLOAD PACKAGE — {name}",
            f"project: {pid}",
            "",
            "Paste these into the YouTube upload form:",
            "",
            f"TITLE:\n{md['title']}",
            "",
            f"DESCRIPTION:\n{md['description']}",
            "",
            f"TAGS: {', '.join(md.get('tags') or [])}",
            f"CATEGORY: {YT_CATEGORIES.get(str(md.get('category_id')), '?')}",
            f"PRIVACY: {md.get('privacy')}",
            f"SCHEDULED: {md.get('publish_at') or '(none)'}",
            f"PLAYLIST: {md.get('playlist') or '(none)'}",
            f"MADE FOR KIDS: {'yes' if md.get('made_for_kids') else 'no'}",
            f"SYNTHETIC/ALTERED CONTENT DISCLOSURE: "
            f"{'yes' if md.get('synthetic_disclosure') else 'no'}",
            "",
            "The video file itself is not in this zip — download it from the",
            "Exports tab. Thumbnail (if chosen) is included as thumbnail.png.",
            "",
            "BEFORE YOU UPLOAD: confirm you have the rights to publish this",
            "artwork. The pipeline sources pages from aggregators, which are",
            "not the rights holder.",
        ]
        z.writestr("upload-checklist.txt", "\n".join(lines))
        thumb = md.get("thumbnail") or {}
        tp = None
        if thumb.get("type") == "panel" and thumb.get("panel_id"):
            tp = os.path.join(pdir, "crops", f"{thumb['panel_id']}.png")
        elif thumb.get("type") == "segment" and thumb.get("seg_index") is not None:
            segs = _load_segments_from(pdir)
            sg = next((x for x in segs
                       if x["seg_index"] == thumb["seg_index"]), None)
            tp = (sg or {}).get("panel_file")
        if tp and os.path.exists(tp):
            z.write(tp, "thumbnail.png")
    buf.seek(0)
    fn = name.replace(".mp4", "") + "_upload_package.zip"
    return Response(content=buf.read(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


# ====================================================================
#  Series Thumbnail Copilot
#  Two lifetimes: a STYLE PACK per series (inherited by every later chapter
#  once approved) and CONCEPTS per export. Applying a concept renders a real
#  1280x720 file and hands it to the EXISTING thumbnail store, so the publish
#  workflow and the manual upload path are untouched.
# ====================================================================
class ThumbGenIn(BaseModel):
    project: str = ""
    name: str
    new_style: bool = False           # deliberately re-derive the series look
    composition: str = ""             # override the composition family


class ThumbApplyIn(BaseModel):
    project: str = ""
    name: str
    concept_id: str
    overlay_text: str = None          # operator can rewrite the hook
    set_series_default: bool = False  # approve this look for the whole series


def _thumb_state(pdir, name):
    """One shape for every thumbnail endpoint, so the panel cannot disagree
    with itself."""
    import thumbnail_studio as tstudio
    import thumbnail as _tb
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    key = tstudio.series_key(meta)
    style = tstudio.load_style(_yt_root(), key)
    sig = cut_signature(pdir=pdir)
    rec = tstudio.get_concepts(pdir, name, current_signature=sig)
    return {
        "project": os.path.basename(pdir.rstrip("/")), "name": name,
        "series_key": key, "series": meta.get("series") or "",
        "chapter": str(meta.get("chapter") or ""),
        "style": style or None,
        "style_approved": bool((style or {}).get("approved")),
        "concepts": rec or None,
        "current_signature": sig,
        "current_thumbnail": _tb.get(pdir, name) or None,
        "fonts_ok": tstudio.font_available(),
    }


def _write_meta_atomic(pdir, meta):
    """Replace project.json in one step: readers (the studio, other threads)
    never see a half-written or empty file while a build records its status."""
    path = os.path.join(pdir, "project.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


@app.get("/api/thumbcopilot")
def api_thumbcopilot(project: str = "", name: str = ""):
    pdir = project_dir_for(project)
    if not name:
        name, _pid = latest_export(project or os.path.basename(pdir.rstrip("/")))
    if not name:
        return {"missing": True, "reason": "no export has been rendered yet"}
    return _thumb_state(pdir, name)


def _is_share_card_image(path):
    """A landscape 'cover' is a site's generated share card (title + rating drawn
    on it), never a series cover, which is portrait (owner, 2026-11-07)."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.width > im.height * 1.3
    except Exception:
        return False


def _ensure_project_cover(pdir):
    """Put the series' real cover (the one Library shows) into this chapter as
    pages/_cover.<ext>, so "Cover art + chapter number" is the actual cover
    (owner, 2026-10-06: Extra's Academy ch.114's "cover" was a story panel —
    the chapter had no cover file and the design silently drew a panel).
    Returns the path, or "" when the series has no cover."""
    import glob as _g
    import shutil as _sh
    import thumbnail_studio as tstudio
    have = _g.glob(os.path.join(pdir, "pages", tstudio.COVER_NAME + ".*"))
    if have and not _is_share_card_image(have[0]):
        return have[0]
    for old in have:          # Asura's 1200x630 share card, cached before 2026-11-07: fetch the real cover
        try:
            os.remove(old)
        except OSError:
            pass
    try:
        import watchlist as _wl
        meta = _read_json(os.path.join(pdir, "project.json")) or {}
        wl = _wl.load(_wl_root())
        sx, _m = _wl.find_by_mirror(wl, meta.get("url") or "")
        sid = meta.get("series_id") or _series_ident(pdir)[0]
        if not sx and sid:
            sx = _wl.find(wl, sid)
        if not sx and meta.get("series"):
            s_name = meta.get("series").lower().strip()
            sx = next((s for s in wl.get("series", [])
                       if s.get("title", "").lower().strip() == s_name or s.get("id") == sid), None)
        if sx:
            try:
                api_watchlist_cover(sx["id"])               # fetches and caches it if needed
            except Exception:
                pass
            for ext in ("jpg", "png", "webp"):
                src = os.path.join(_wl_root(), "_covers", f"{sx['id']}.{ext}")
                if os.path.exists(src):
                    os.makedirs(os.path.join(pdir, "pages"), exist_ok=True)
                    dst = os.path.join(pdir, "pages", f"{tstudio.COVER_NAME}.{ext}")
                    _sh.copyfile(src, dst)
                    return dst
        # Check sibling chapters of the same series in PROJECTS
        if sid:
            p_root = os.path.dirname(pdir)
            if os.path.isdir(p_root):
                for sib in os.listdir(p_root):
                    if sib != os.path.basename(pdir) and (sib.startswith(sid) or sid in sib):
                        sib_cov = [c for c in _g.glob(os.path.join(p_root, sib, "pages", tstudio.COVER_NAME + ".*"))
                                   if not _is_share_card_image(c)]     # never spread a share card
                        if sib_cov:
                            os.makedirs(os.path.join(pdir, "pages"), exist_ok=True)
                            dst = os.path.join(pdir, "pages", f"{tstudio.COVER_NAME}{os.path.splitext(sib_cov[0])[1]}")
                            _sh.copyfile(sib_cov[0], dst)
                            return dst
    except Exception:
        return ""
    return ""


class ThumbPreviewIn(BaseModel):
    project: str
    name: str = ""
    composition: str = ""


@app.post("/api/thumbcopilot/preview")
def api_thumbcopilot_preview(body: ThumbPreviewIn):
    """Render the spec-07 DEFAULT thumbnail (round 0) for a chapter into
    thumbnails/_preview/ WITHOUT touching its saved options or its chosen
    thumbnail — for side-by-side comparison. Runs the (cached, metered)
    face pass; nothing else costs anything. Returns the selection report."""
    import thumbnail_studio as tstudio
    pdir = project_dir_for(body.project)
    _ensure_project_cover(pdir)
    meta = _read_json(os.path.join(pdir, "project.json"))
    name = os.path.basename(body.name or "") or (latest_export(body.project)[0] or "")
    store = load_publish(pdir)
    title = ({**publish_defaults(pdir), **(store.get(name) or {})}).get("title") or ""
    key = tstudio.series_key(meta)
    style = tstudio.load_style(_yt_root(), key) or tstudio.build_style_pack(pdir, meta)
    bible = None
    try:
        import series_bible as _sbib
        import ingest as _ing
        slug, _c = _ing.parse_series_chapter(meta.get("url") or "")
        bible = _sbib.load_series_bible(slug, pdir) if slug else None
    except Exception:
        bible = None
    face_note = ""
    try:
        import gemini_tts as _gt
        tstudio.ensure_face_boxes(pdir, bible=bible, api_key=_gt.env_any_case("GEMINI_API_KEY"))
    except usage.UsageCapExceeded as e:
        face_note = "face check waits for budget: " + str(e)[:120]
    except Exception as e:  # noqa
        face_note = "face check failed: " + str(e)[:160]
    _panels, report = tstudio.rank_panels_report(pdir, 8, bible=bible)
    cs = tstudio.rank_concepts(tstudio.build_concepts(pdir, meta, style, title, bible=bible), style, title)
    if not cs:
        raise HTTPException(422, "no usable panels for a thumbnail")
    c = next((x for x in cs if x["composition"] == body.composition), None) if body.composition else None
    c = c or cs[0]
    out = os.path.join(pdir, "thumbnails", "_preview", f"spec07_{c['composition']}.png")
    r = tstudio.render_concept(pdir, c, style, out)
    return {"ok": True, "file": os.path.relpath(out, pdir), "composition": c["composition"], "title_used": title,
            "focal_panel": c.get("focal_panel"), "face_box": c.get("face_box"), "mirrored": r.get("mirrored"),
            "arrow": c.get("_arrow"), "hook": c.get("_hook_layout"), "cover_trim": c.get("_cover_trim"),
            "font": tstudio.font_path(), "selection": report, "face_note": face_note,
            "lookalike": {"bits": tstudio.LOOKALIKE_BITS, "rgb": tstudio.LOOKALIKE_RGB},
            "options": [x["composition"] for x in cs]}


@app.get("/api/thumbcopilot/preview.png")
def api_thumbcopilot_preview_png(project: str, composition: str = "panel-hero"):
    pdir = project_dir_for(project)
    p = os.path.join(pdir, "thumbnails", "_preview", f"spec07_{os.path.basename(composition)}.png")
    if not os.path.exists(p):
        raise HTTPException(404, "no preview rendered")
    return FileResponse(p, media_type="image/png")


@app.post("/api/thumbcopilot/generate")
def api_thumbcopilot_generate(body: ThumbGenIn):
    """Concepts for this chapter, built on the series' approved style.

    Deterministic and local: no model call, no network. The concepts are
    assembled from panels this project already produced, so generating is free
    and always matches the chapter.
    """
    import thumbnail_studio as tstudio
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "")
    if not name:
        raise HTTPException(400, "which export are these concepts for?")
    _ensure_project_cover(pdir)
    meta = _read_json(os.path.join(pdir, "project.json"))
    key, style = tstudio.ensure_style(_yt_root(), pdir, meta, force=body.new_style)
    if body.composition and body.composition in tstudio.COMPOSITIONS:
        style = dict(style, composition=body.composition)
        tstudio.save_style(_yt_root(), key, style)

    # The chosen publish title is the verbal hook; the thumbnail echoes it.
    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    title = md.get("title") or ""

    # The series lead's close-up comes from the Series Bible's names; a
    # Regenerate offers the next-best panels rather than the same picks.
    bible = None
    try:
        import series_bible as _sbib
        import ingest as _ing
        slug, _c = _ing.parse_series_chapter(meta.get("url") or "")
        bible = _sbib.load_series_bible(slug, pdir) if slug else None
    except Exception:
        bible = None
    # Spec 07 §5: one metered vision pass per chapter for face/bubble/logo boxes
    # (owner-approved 2026-10-06, analysis only — nothing is generated).
    # Cached per panel; over the spend limit the panels rank without faces.
    face_note = ""
    try:
        import gemini_tts as _gt
        tstudio.ensure_face_boxes(pdir, bible=bible, api_key=_gt.env_any_case("GEMINI_API_KEY"))
    except usage.UsageCapExceeded as e:
        face_note = "face check waits for budget: " + str(e)[:120]
    except Exception as e:  # noqa
        face_note = "face check failed: " + str(e)[:160]
    if face_note:
        _ev("publish", f"{os.path.basename(pdir)}: thumbnail {face_note}", "warn")
    prev = tstudio.get_concepts(pdir, name) or {}
    used = [c.get("focal_panel") for c in prev.get("concepts") or []] if not body.new_style else []
    rnd = 0 if body.new_style or not prev else int(prev.get("round", 0)) + 1
    concepts = tstudio.rank_concepts(
        tstudio.build_concepts(pdir, meta, style, title, exclude=used, bible=bible, round_=rnd), style, title)
    if not concepts and used:          # every panel used up: start again from the best
        rnd = 0
        concepts = tstudio.rank_concepts(
            tstudio.build_concepts(pdir, meta, style, title, bible=bible, round_=0), style, title)
    if not concepts:
        raise HTTPException(422, "no usable panels found for this project — "
                                 "the thumbnail copilot needs extracted panels")
    rec = {
        "concepts": concepts,
        "series_key": key,
        "style_version": style.get("version"),
        "inherited_series_style": bool(style.get("approved")),
        "title_used": title,
        "round": rnd,
        "chapter": str(meta.get("chapter") or ""),
        "confidence": _thumb_confidence(concepts, style, title),
        "cut_signature": cut_signature(pdir=pdir),
        "generated_at": time.time(),
        "chosen": prev.get("chosen"),          # an applied choice survives
        "face_note": face_note,
    }
    tstudio.put_concepts(pdir, name, rec)
    return _thumb_state(pdir, name)


def _thumb_confidence(concepts, style, title):
    pts, why = 0, []
    top = concepts[0]["score"]["total"] if concepts else 0
    if top >= 70:
        pts += 35; why.append("a strong focal panel was found")
    elif top >= 45:
        pts += 22; why.append("a usable focal panel was found")
    else:
        why.append("no panel scores well as a thumbnail (-35)")
    if (style or {}).get("approved"):
        pts += 30; why.append("inherits the approved series style")
    else:
        pts += 12; why.append("series style is still a draft")
    if title:
        pts += 20; why.append("aligned to the chosen title")
    else:
        why.append("no publish title chosen yet (-20)")
    if (style or {}).get("anchor_images"):
        pts += 15; why.append("series anchor artwork available")
    else:
        why.append("no cover/anchor art found (-15)")
    pts = max(0, min(100, pts))
    return {"score": pts, "reasons": why,
            "band": "high" if pts >= 75 else ("medium" if pts >= 50 else "low")}


@app.get("/thumbconcept")
def thumbconcept(project: str = "", name: str = "", concept_id: str = ""):
    """Render a concept for PREVIEW only — never touches the publish state."""
    import thumbnail_studio as tstudio
    pdir = project_dir_for(project)
    rec = tstudio.get_concepts(pdir, name)
    c = next((x for x in (rec.get("concepts") or [])
              if x.get("id") == concept_id), None)
    if not c:
        raise HTTPException(404, "no such concept")
    key = tstudio.series_key(_read_json(os.path.join(pdir, "project.json")))
    style = tstudio.load_style(_yt_root(), key)
    out = os.path.join(pdir, "exports", "_thumbs", "preview_%s_%s.jpg"
                       % (os.path.basename(name), concept_id))
    tstudio.render_concept(pdir, c, style, out)
    return FileResponse(out, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})


def _thumb_keep_reason(pdir, name, masters):
    """Why a bulk redraw must leave this video's thumbnail alone, or None.
    Owner, 2026-11-07 (Murim 251-252 lost its approved cover master to "Save as
    series defaults"): a redraw only replaces thumbnails the studio made itself.
      - the series has a master in Drive (style D): the master is the thumbnail
      - a person uploaded it, or picked it from the concepts
    Thumbnails saved before the source was recorded count as the studio's own
    only when they were saved together with a concept the copilot applied."""
    import thumbnail as _tb
    import thumbnail_studio as tstudio
    try:
        sid = _series_ident(pdir)[0] or ""
    except Exception:
        sid = ""
    try:
        lock = _metadata_locked(pdir).get(name)
    except Exception:  # noqa — cannot tell: leave it alone
        lock = "lock state unreadable"
    if lock:
        return lock                       # approved / queued / being posted / scheduled / posted
    if sid and masters(sid):
        return "series master"
    rec = _tb.get(pdir, name)
    if not rec:
        return None
    src = rec.get("source")
    if src:
        return None if src == "auto" else ("uploaded by hand" if src == "upload" else "picked by hand")
    chosen = ((tstudio.load_concepts(pdir).get(name) or {}).get("chosen") or {})
    if chosen.get("at") and abs((rec.get("uploaded_at") or 0) - chosen["at"]) < 30:
        return None
    return "uploaded by hand"


def _master_lookup():
    """series_id -> bool (MASTER_<sid>.png in Drive), one Drive lookup per series per run.
    If Drive can't be asked, every series counts as having one: nothing is overwritten."""
    cache = {}

    def has(sid):
        if sid not in cache:
            try:
                import drive_store as _ds
                import series_master as _sm
                cache[sid] = bool(_sm.enabled() and _ds.configured() and _sm.lookup(sid, _ds))
            except Exception:
                cache[sid] = True
        return cache[sid]
    return has


def _rerender_chosen_thumbnails(force_cover_default=True):
    """Redraw every video's thumbnail with the approved series style (or latest layout).
    When force_cover_default=True, it applies the series approved cover composition
    (cover-badge / cover-center) to every chapter that has an export."""
    import ingest as _i
    import thumbnail_studio as tstudio
    n, skipped, kept = 0, 0, 0
    masters = _master_lookup()
    for pid in sorted(os.listdir(_i.PROJECTS)):
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(os.path.join(pdir, "exports")):
            continue
        _ensure_project_cover(pdir)
        meta = _read_json(os.path.join(pdir, "project.json"))
        key = tstudio.series_key(meta)
        style = tstudio.load_style(_yt_root(), key)
        target_comp = (style or {}).get("composition") if (style or {}).get("approved") else "cover-badge"
        for name in sorted(os.listdir(os.path.join(pdir, "exports"))):
            if not name.endswith(".mp4"):
                continue
            if _thumb_keep_reason(pdir, name, masters):
                kept += 1
                continue
            try:
                # Regenerate concepts with fresh cover and new options
                api_thumbcopilot_generate(ThumbGenIn(project=pid, name=name))
                cs = (tstudio.get_concepts(pdir, name) or {}).get("concepts") or []
                cid = None
                if target_comp:
                    cid = next((c["id"] for c in cs if c.get("composition") == target_comp), None)
                if not cid:
                    rec_c = next((c for c in cs if c.get("recommended")), cs[0] if cs else None)
                    cid = rec_c["id"] if rec_c else None
                if cid:
                    _thumbcopilot_apply(ThumbApplyIn(project=pid, name=name, concept_id=cid))
                    n += 1
                else:
                    skipped += 1
            except Exception as e:
                print(f"[rerender] error on {pid}/{name}: {e}", flush=True)
                skipped += 1
    _ev("publish", f"thumbnails updated retroactively with series style: {n}" + (f" ({skipped} skipped)" if skipped else "")
        + (f"; {kept} kept (series master or picked by hand)" if kept else ""), "ok")
    return n


@app.post("/api/thumbcopilot/rerender_all")
def api_thumbcopilot_rerender_all():
    threading.Thread(target=_rerender_chosen_thumbnails, daemon=True).start()
    return {"ok": True, "note": "redrawing in the background — Activity shows when it's done"}


@app.post("/api/thumbcopilot/apply_retroactive")
def api_thumbcopilot_apply_retroactive():
    threading.Thread(target=_rerender_chosen_thumbnails, daemon=True).start()
    return {"ok": True, "note": "applying cover thumbnail style retroactively to all chapters in background"}


@app.post("/api/thumbcopilot/apply")
def api_thumbcopilot_apply(body: ThumbApplyIn):
    """A person chose this concept (the page's Apply)."""
    return _thumbcopilot_apply(body, source="picked")


def _thumbcopilot_apply(body: ThumbApplyIn, source="auto"):
    """Render the chosen concept and hand it to the EXISTING thumbnail store.

    This is the only bridge between the copilot and the publish workflow: the
    file goes through thumbnail.save(), the same path a manual upload takes, so
    everything downstream — validation, preview, delete, the publish note —
    keeps working unchanged.
    """
    import thumbnail_studio as tstudio
    import thumbnail as _tb
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "")
    lock = _metadata_locked(pdir).get(name)
    if lock and source == "auto" and _thumb_sha(pdir, name):
        # an automatic redraw never replaces the thumbnail of a video that is
        # approved, queued, being posted, scheduled or posted (a video with
        # no thumbnail at all may still get its first one)
        _packaging_note(pdir, export=name, actor="auto", why="automatic thumbnail redraw", blocked=lock,
                        fields=["thumbnail"])
        return {"ok": False, "skipped": lock, "project": os.path.basename(pdir.rstrip("/")), "name": name}
    rec = tstudio.get_concepts(pdir, name)
    c = next((x for x in (rec.get("concepts") or [])
              if x.get("id") == body.concept_id), None)
    if not c:
        raise HTTPException(404, "no such concept — generate first")
    c = dict(c)
    if body.overlay_text is not None:
        v = tstudio.validate_hook(body.overlay_text)
        c["overlay_text"] = v["text"]

    key = tstudio.series_key(_read_json(os.path.join(pdir, "project.json")))
    style = tstudio.load_style(_yt_root(), key)
    tmp = os.path.join(pdir, "exports", "_thumbs", "apply_%s.jpg" % body.concept_id)
    try:
        tstudio.render_concept(pdir, c, style, tmp)
    except ValueError as e:                    # QA refused it (e.g. no real cover)
        raise HTTPException(409, str(e))
    with open(tmp, "rb") as f:
        data = f.read()
    before = _thumb_sha(pdir, name)
    try:
        saved = _tb.save(pdir, name, data, source=source)   # the existing store
    except _tb.ThumbnailError as e:
        raise HTTPException(422, str(e))
    _thumbnail_changed(pdir, name, before, "owner" if source != "auto" else "auto",
                       "thumbnail picked from the concepts" if source != "auto" else "automatic thumbnail")

    if body.set_series_default:
        tstudio.approve_style(_yt_root(), key, style,
                              composition=c.get("composition"))
        # "Use for series" means every unposted video of the series, merged ones too
        threading.Thread(target=_apply_look_to_series,
                         args=(key, c.get("composition"), (os.path.basename(pdir.rstrip("/")), name)),
                         daemon=True).start()

    all_recs = tstudio.load_concepts(pdir)
    if name in all_recs:
        all_recs[name]["chosen"] = {
            "concept_id": c.get("id"), "name": c.get("name"),
            "overlay_text": c.get("overlay_text"),
            "composition": c.get("composition"),
            "focal_panel": c.get("focal_panel"),
            "used_series_style": bool(c.get("follows_series_style")),
            "at": time.time()}
        tstudio.save_concepts(pdir, all_recs)
    out = _thumb_state(pdir, name)
    out["applied"] = saved
    return out


def _series_exports(key):
    """[(pid, pdir, export, posted)] for every video of the series with this look key."""
    import ingest as _i
    import thumbnail_studio as tstudio
    out = []
    for pid in sorted(os.listdir(_i.PROJECTS)):
        d = os.path.join(_i.PROJECTS, pid)
        m = _read_json(os.path.join(d, "project.json")) if not pid.startswith("_") else None
        if not m or tstudio.series_key(m) != key:
            continue
        went = set(_read_json(os.path.join(d, UPLOADS_NAME)) or {}) | set(_read_json(os.path.join(d, "publishes.json")) or {})
        try:
            names = [n for n in os.listdir(os.path.join(d, "exports")) if n.endswith(".mp4") and not n.endswith(".part.mp4")]
        except OSError:
            names = []
        out += [(pid, d, n, n in went) for n in names]
    return out


def _apply_look_to_series(key, composition, skip=None):
    """Redraw every UNPOSTED video of the series in this composition."""
    import thumbnail_studio as tstudio
    done = failed = kept = 0
    masters = _master_lookup()
    for pid, d, name, posted in _series_exports(key):
        if posted or (pid, name) == skip:
            continue
        if _thumb_keep_reason(d, name, masters):
            kept += 1
            continue
        try:
            cs = (tstudio.get_concepts(d, name) or {}).get("concepts") or []
            if not any(c.get("composition") == composition for c in cs):
                api_thumbcopilot_generate(ThumbGenIn(project=pid, name=name))
                cs = (tstudio.get_concepts(d, name) or {}).get("concepts") or []
            c = next((c for c in cs if c.get("composition") == composition), None)
            if c:
                _thumbcopilot_apply(ThumbApplyIn(project=pid, name=name, concept_id=c["id"]))
                done += 1
        except Exception as e:  # noqa — one video failing must not stop the rest
            failed += 1
            print(f"[series look] {pid}/{name}: {e}", flush=True)
    _ev("publish", f"{key}: series look ({composition}) applied to {done} unposted video(s)"
                   + (f", {kept} kept (series master or picked by hand)" if kept else "")
                   + (f", {failed} failed" if failed else ""), "ok" if not failed else "warn")


@app.get("/api/thumbcopilot/consistency")
def api_thumbcopilot_consistency():
    """Per series: its look and the unposted videos whose thumbnail differs."""
    import ingest as _i
    import thumbnail_studio as tstudio
    keys = set()
    for pid in os.listdir(_i.PROJECTS):
        m = _read_json(os.path.join(_i.PROJECTS, pid, "project.json")) if not pid.startswith("_") else None
        if m:
            keys.add(tstudio.series_key(m))
    out = []
    for key in sorted(keys):
        st = tstudio.load_style(_yt_root(), key) or {}
        look = st.get("composition") if st.get("approved") else None
        off = []
        for pid, d, name, posted in _series_exports(key):
            if posted:
                continue
            ch = ((tstudio.load_concepts(d) or {}).get(name) or {}).get("chosen") or {}
            if not ch:
                off.append({"project": pid, "name": name, "has": None})
            elif look and ch.get("composition") != look:
                off.append({"project": pid, "name": name, "has": ch.get("composition")})
        out.append({"series": key, "look": look, "approved": bool(st.get("approved")), "off": off})
    return {"series": out}


@app.post("/api/thumbcopilot/style/approve")
def api_thumbcopilot_approve(body: ThumbGenIn):
    """Lock this look in as the series default for every later chapter."""
    import thumbnail_studio as tstudio
    pdir = project_dir_for(body.project)
    meta = _read_json(os.path.join(pdir, "project.json"))
    key, style = tstudio.ensure_style(_yt_root(), pdir, meta)
    if body.composition and body.composition in tstudio.COMPOSITIONS:
        style["composition"] = body.composition
    tstudio.approve_style(_yt_root(), key, style)
    return _thumb_state(pdir, os.path.basename(body.name or ""))


# ====================================================================
#  SEO Copilot — YouTube metadata suggestions for one export
#  Project truth first (seo.truth_card, local + deterministic), then the
#  channel's MEASURED style, then bounded competitor research, then one gated
#  model call. Suggestions are stored per export and never written into the
#  publish metadata unless the operator applies them.
# ====================================================================
class SeoGenIn(BaseModel):
    project: str = ""
    name: str
    refresh_style: bool = False       # force a channel re-fetch


class SeoApplyIn(BaseModel):
    project: str = ""
    name: str
    field: str                        # title | description | tags | hashtags
    value: object = None              # explicit value (a chosen title)
    variant: str = ""                 # "short" for the shorter description


def _seo_state(pdir, name):
    """One shape for GET and POST, so the panel cannot disagree with itself —
    the same mistake that once left the publish dropdowns empty."""
    import seo as _seo
    sig = cut_signature(pdir=pdir)
    rec = _seo.get(pdir, name, current_signature=sig)
    return {"project": os.path.basename(pdir.rstrip("/")), "name": name,
            "seo": rec or None, "current_signature": sig,
            "youtube_configured": __import__("yt_api").configured()}


@app.get("/api/series_bible")
def api_get_series_bible(project: str = "", series: str = ""):
    import sys
    _RECAP = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if _RECAP not in sys.path:
        sys.path.insert(0, _RECAP)
    import series_bible
    pdir = project_dir_for(project) if project else active_project_dir()
    series_id = series
    if not series_id and pdir and os.path.isdir(pdir):
        meta = _read_json(os.path.join(pdir, "project.json")) or {}      # load_meta didn't exist
        series_id = _series_ident(pdir)[0] or meta.get("series") or os.path.basename(pdir).split("_")[0]
    bible = series_bible.load_series_bible(series_id, pdir=pdir)
    return {"ok": bool(bible), "series_id": series_id, "bible": bible}


@app.post("/api/series_bible")
def api_save_series_bible(body: dict):
    import sys
    _RECAP = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if _RECAP not in sys.path:
        sys.path.insert(0, _RECAP)
    import series_bible
    project = body.get("project", "")
    pdir = project_dir_for(project) if project else active_project_dir()
    bible = body.get("bible") or body
    series_id = body.get("series_id") or bible.get("series_id")
    if not series_id:
        raise HTTPException(400, "series_id is required")
    saved_path = series_bible.save_series_bible(series_id, bible, pdir=pdir)
    return {"ok": True, "path": saved_path, "bible": bible}


@app.get("/api/seo")
def api_seo(project: str = "", name: str = ""):
    pdir = project_dir_for(project)
    if not name:
        name, _pid = latest_export(project or os.path.basename(pdir.rstrip("/")))
    if not name:
        return {"missing": True, "reason": "no export has been rendered yet"}
    return _seo_state(pdir, name)


@app.post("/api/seo/generate")
def api_seo_generate(body: SeoGenIn):
    """Generate suggestions for one export.

    Runs even when YouTube is unconfigured or failing: the truth card is local,
    so the copilot degrades to lower confidence rather than refusing. That is
    the documented behaviour — never invent identity, but never stall either.
    """
    import seo as _seo
    import yt_api
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "")
    if not name:
        raise HTTPException(400, "which export are these suggestions for?")

    _seo_stage(pdir, name, "reading the chapter")
    card = _seo.truth_card(pdir)                     # 1. project truth FIRST
    _seo_stage(pdir, name, "web research (Google)")
    # 2. web research about the series (Google-grounded, sourced, cached a week)
    web, web_err = None, None
    try:
        import seo_research as _sw
        import gemini_tts as _gt
        _meta = _read_json(os.path.join(pdir, "project.json"))
        web = _sw.get(_yt_root(), card.get("series"), card.get("aliases") or [], _meta.get("url") or "",
                      _gt.env_any_case("GEMINI_API_KEY"), force=body.refresh_style)
        if web:
            card["web_facts"] = web.get("facts") or {}
    except usage.UsageCapExceeded as e:
        web_err = f"skipped — {str(e)[:120]}"
    except Exception as e:  # noqa — SEO carries on without it
        web_err = str(e)[:200]
    # One title format for every chapter (owner, 2026-10-05): the model writes
    # the hook, the code builds the title with a stable series name.
    try:
        card["title_template"] = _studio.title_template()
        card["title_series"] = ((card.get("web_facts") or {}).get("english_title")
                                or _cs.clean_title(card.get("series") or "", card.get("source_url") or "")
                                or card.get("series") or "")
    except Exception:
        pass
    _seo_stage(pdir, name, "your channel's uploads + YouTube searches")
    style, res = {"titles": {"samples": 0}, "descriptions": {"samples": 0,
                                                             "top_hashtags": []}}, {}
    quota = 0
    if yt_api.configured():
        client = yt_api.Client()
        style = _seo.channel_style(client, _yt_root(), force=body.refresh_style)
        res = _seo.research(client, card)             # 3. bounded research
        quota = client.spent
    else:
        res = {"ok": False, "error": "no YouTube API key configured",
               "n": 0, "patterns": {}, "top": []}

    _seo_stage(pdir, name, "writing the title, description and tags")
    try:
        # a chapter written by hand brings its own answer: no model call (hand_made.py)
        import hand_made as _hm
        _hand_ans = _hm.seo_answer(pdir)
        out = _seo.generate(pdir, name, card, style, res, usage=usage,
                            _call=(lambda _prompt, _model: _hand_ans) if _hand_ans else None)
    except usage.UsageCapExceeded:
        raise
    except Exception as e:
        raise HTTPException(502, "SEO generation failed: %s" % str(e)[:300])

    try:
        import seo_research as _sw2
        credit = _sw2.credit_line((web or {}).get("facts"))
        if credit and credit not in (out.get("description") or ""):
            out["description"] = ((out.get("description") or "").rstrip() + "\n\n" + credit)[:YT_DESC_MAX]
    except Exception:
        pass
    conf = _seo.confidence(card, style, res)
    prev = _seo.get(pdir, name) or {}
    rec = {
        **out,
        "confidence": conf,
        "detected_from": {
            "source_url": card.get("source_url"),
            "series": card.get("series"), "chapter": card.get("chapter"),
            "aliases": card.get("aliases"), "genre": card.get("genre"),
            "characters": card.get("characters"),
            "n_segments": card.get("n_segments"), "n_panels": card.get("n_panels"),
            "narration_chars": card.get("narration_chars"),
            "gaps": card.get("gaps"),
        },
        "sources": {
            "project": {"label": "Ingested chapter", "url": card.get("source_url"),
                        "detail": "project.json + narration + %d panel descriptions"
                                  % card.get("n_panels", 0)},
            "channel": {"label": (style.get("channel_title") or "channel style"),
                        "url": "https://www.youtube.com/" + _seo.CHANNEL_HANDLE,
                        "detail": "%d uploads measured" % (style.get("titles", {})
                                                           .get("samples", 0)),
                        "error": style.get("error")},
            "research": {"label": "YouTube search", "query": res.get("query"),
                         "detail": "%d comparable videos" % res.get("n", 0),
                         "top": res.get("top", []), "error": res.get("error")},
            "series_youtube": {"label": "YouTube search for this series",
                               "query": (res.get("series") or {}).get("query"),
                               "detail": "%d videos" % (res.get("series") or {}).get("n", 0),
                               "top": (res.get("series") or {}).get("top", []),
                               "error": (res.get("series") or {}).get("error")},
            "web": {"label": "Web research (Google)",
                    "detail": ("%d sources%s" % (len((web or {}).get("sources") or []),
                                                  " · saved research" if (web or {}).get("from_cache") else ""))
                              if web else "none",
                    "facts": (web or {}).get("facts") or {},
                    "queries": (web or {}).get("queries") or [],
                    "sources": [{"domain": x.get("domain"), "url": x.get("url"), "tier": x.get("tier")}
                                for x in ((web or {}).get("sources") or [])[:10]],
                    "error": web_err or (web or {}).get("refresh_error")},
        },
        "style_signal": style.get("titles", {}),
        "cut_signature": cut_signature(pdir=pdir),
        "generated_at": time.time(),
        "quota_units": quota,
        # Applying is the operator's action; regenerating must not forget what
        # they already accepted.
        "applied": prev.get("applied", {}),
    }
    _seo.put(pdir, name, rec)
    return _seo_state(pdir, name)


_SEO_RUNS = {}          # (project dir, export) -> live progress of a 🔎 SEO run


def _seo_stage(pdir, name, stage):
    r = _SEO_RUNS.get((pdir, name))
    if r is not None and r.get("status") == "running":
        if r.get("stage"):
            r["steps"].append({"step": r["stage"], "secs": round(time.time() - r["stage_at"], 1)})
        r["stage"], r["stage_at"] = stage, time.time()


@app.post("/api/seo/run/start")
def api_seo_run_start(body: SeoGenIn):
    """Start a 🔎 SEO run in the background and return at once; the page polls
    /api/seo/run/status, which shows each step and how long it took (owner,
    2026-10-06: "how long does it take and how do I know it's working")."""
    import threading
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "")
    if not name:
        raise HTTPException(400, "which video is this for?")
    key = (pdir, name)
    if (_SEO_RUNS.get(key) or {}).get("status") == "running":
        return {"ok": True, "already": True, **_seo_run_view(key)}
    _SEO_RUNS[key] = {"status": "running", "started": time.time(), "stage": None, "stage_at": time.time(),
                      "steps": [], "result": None, "error": None}

    def go():
        r = _SEO_RUNS[key]
        try:
            res = api_seo_run(body)
            _seo_stage(pdir, name, None)
            r.update(status="done", result={k: res.get(k) for k in ("filled", "failed", "ran", "problems", "metadata")})
        except usage.UsageCapExceeded as e:
            r.update(status="error", error="today's spend limit is used up — " + str(e)[:160])
        except HTTPException as e:
            r.update(status="error", error=str(e.detail)[:300])
        except Exception as e:  # noqa
            r.update(status="error", error=str(e)[:300])
        r["ended"] = time.time()
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True, **_seo_run_view(key)}


def _seo_run_view(key):
    r = _SEO_RUNS.get(key)
    if not r:
        return {"status": "none"}
    end = r.get("ended") or time.time()
    return {"status": r["status"], "stage": r.get("stage"), "elapsed": round(end - r["started"], 1),
            "stage_secs": round(time.time() - r["stage_at"], 1) if r["status"] == "running" else None,
            "steps": r["steps"], "result": r.get("result"), "error": r.get("error")}


@app.get("/api/seo/run/status")
def api_seo_run_status(project: str, name: str):
    return _seo_run_view((project_dir_for(project), os.path.basename(name)))


# ====================================================================
#  Spec 10 — per-chapter SEO system (docs/audit/10_SEO_SYSTEM_SPEC.md)
#  The title is series-locked ("[N] hook — series | Manhwa Recap"); the
#  description and tags do the literal matching. chapter_seo.py builds it,
#  series_hooks.py is the one creative decision per series (Phase D).
# ====================================================================
SEO_CHAPTER_NAME = "seo_chapter.json"


def _went_out(pdir, name):
    """True when this export was already posted (Upload-Post or direct upload)."""
    rec = (load_publishes(pdir) or {}).get(name) or {}
    if any(r.get("status") == "published" for r in rec.get("results") or []):
        return True
    return ((_read_json(os.path.join(pdir, UPLOADS_NAME)) or {}).get(name) or {}).get("status") == "uploaded"


def _seo_chapter_rec(pdir):
    return _read_json(os.path.join(pdir, SEO_CHAPTER_NAME)) or {}


def _seo_chapter_save(pdir, rec):
    tmp = os.path.join(pdir, SEO_CHAPTER_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=1, ensure_ascii=False)
    os.replace(tmp, os.path.join(pdir, SEO_CHAPTER_NAME))


def _chapter_page_title(url, timeout=15):
    """Stage 1 (best effort): the chapter's own title from its release page
    ("Chapter 45 - Intensifying by the Minute"). '' when the page has none."""
    import urllib.request
    if not url:
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            html = r.read(400000).decode("utf-8", "ignore")
    except Exception:
        return ""
    for pat in (r'property="og:title"\s+content="([^"]+)"', r"<title>([^<]+)</title>", r"<h1[^>]*>([^<]+)</h1>"):
        m = re.search(pat, html, re.I)
        if not m:
            continue
        t = __import__("html").unescape(m.group(1))
        mm = re.search(r"(?i)chapter\s*[\d.]+\s*[-–—:|]\s*(.+?)(\s*[-–—|]\s*(asura|read|manhwa|webtoon).*)?$", t)
        if mm:
            cand = mm.group(1).strip(" -–—:|")
            if cand and not re.search(r"(?i)asura|scans|read online|^chapter", cand) and len(cand) <= 80:
                return cand
    return ""


def _chapter_tease(pdir, api_key):
    """Stage 2: from the approved script — the dramatic beat, a NON-SPOILER
    tease (≤ 180 chars) and 1-2 new names. One metered call, cached by the
    script's hash, so an unchanged script is never paid for twice."""
    import hashlib
    import series_research as sr
    try:
        with open(os.path.join(pdir, "script.txt"), encoding="utf-8") as f:
            script = f.read()
    except OSError:
        return {}
    h = hashlib.sha1(script.encode()).hexdigest()[:16]
    rec = _seo_chapter_rec(pdir)
    hb = rec.get("hook_beat") or {}
    if hb.get("script_hash") == h and hb.get("tease") and hb.get("thumbnail_text"):
        return hb
    if not api_key:
        return {}
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    resp = sr._post({"contents": [{"parts": [{"text": (
        "This is the narration script of one manhwa chapter recap. Return ONLY JSON "
        '{"dramatic_beat": "the chapter\'s biggest moment in one short sentence", '
        '"tease": "ONE or TWO sentences, max 180 characters, that make a viewer want to watch WITHOUT revealing how '
        'the chapter ends; no chapter numbers, no counts of chapters", '
        '"new_entities": ["1-2 character or place names that matter in this chapter"], '
        '"thumbnail_text": "AT MOST 4 words for the thumbnail, from the dramatic beat, punchy, no spoiler of the ending"}\n'
        f"Series: {meta.get('series')}, chapter {meta.get('chapter')}.\n\nSCRIPT:\n{script[:9000]}")}]}],
        # 8192: a thinking model spends budget before writing — at 1024 the
        # reply came back cut off and empty (live, Regressed Mercenary ch.96)
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 8192, "responseMimeType": "application/json"}},
        api_key)
    try:
        import series_hooks as _shk
        out = _shk._loads(sr._text(resp))
        out = out if isinstance(out, dict) else {}
    except Exception:
        out = {}
    if not (out.get("tease") or out.get("thumbnail_text")):
        # never replace a good beat with an empty one
        return rec.get("hook_beat") or {}
    beat = {"dramatic_beat": str(out.get("dramatic_beat") or "")[:200],
            "tease": " ".join(str(out.get("tease") or "").split())[:200],
            "new_entities": [str(x)[:40] for x in (out.get("new_entities") or [])][:2],
            # spec 10 §4.5: <= 4 words from the beat, for the chapter-card thumbnail
            "thumbnail_text": " ".join(str(out.get("thumbnail_text") or "").split()[:4]).upper()[:28],
            "source": "approved script", "script_hash": h, "at": time.time()}
    rec = _seo_chapter_rec(pdir)
    rec["hook_beat"] = beat
    _seo_chapter_save(pdir, rec)
    return beat


def _competitor_check(series, n):
    """Stage 3: a fresh YouTube search for '<series> Chapter N' (100 quota
    units). Records whether the exact phrase is already taken; informational."""
    import yt_api
    if not yt_api.configured():
        return {"checked_at": time.time(), "error": "no YouTube API key"}
    q = f"{series} Chapter {n}"
    try:
        hits = yt_api.Client().search_recaps(q, limit=10)
    except Exception as e:
        return {"checked_at": time.time(), "error": str(e)[:200]}
    taken = [h for h in hits if q.lower() in (h.get("title") or "").lower()]
    return {"checked_at": time.time(), "query": q, "exact_phrase_taken": bool(taken),
            "competitors": [{"title": h["title"], "channel": h["channel"]} for h in hits[:5]]}


def _music_credit_for(pdir):
    """C2: one line, only when this chapter's render used background music."""
    credit = (_studio.load().get("music_credit") or "").strip()
    used = os.path.exists(os.path.join(pdir, "bgm.mp3")) or bool(os.environ.get("HF_BGM"))
    return credit if (credit and used) else ""


def _series_locked(pdir):
    """(pack, title_lock) when this chapter's series has an approved hook."""
    # rebuilt each time (local cached sources only — free), so a fix to how the
    # series fields are derived reaches every package; owner keys survive
    pack = _series_pack(pdir) or {}
    lock = pack.get("title_lock") or {}
    return pack, (lock if lock.get("approved_by_user") and lock.get("series_hook") else None)


def _build_chapter_package(pdir, name, api_key=None, competitor=True, lock_override=None, save=True):
    """Stages 1-3 for one chapter export -> {title, description, tags, hashtags,
    problems, ...}, saved to seo_chapter.json. Raises ValueError when the
    series has no locked hook yet (Phase D comes first)."""
    import chapter_seo as _cseo
    pack, lock = _series_locked(pdir)
    if lock_override:
        lock = lock_override
    if not lock:
        raise ValueError("this series has no title hook yet — pick one in Library → the series → 🏷 Title hook")
    sid, series_raw, n, meta = _series_ident(pdir)
    timecodes = []
    if meta.get("kind") == "range":
        # a merged video gets the same package (owner, 2026-10-12): its number
        # is "a-b", timestamps come from the merge, the tease from chapter a
        a_, b_ = int(meta["chapters_start"]), int(meta["chapters_end"])
        n, first = f"{a_}-{b_}", a_
        def _tc(sec):
            sec = int(sec)
            return (f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600
                    else f"{sec // 60}:{sec % 60:02d}")
        timecodes = _cseo.valid_timecodes([{"t": _tc(t_), "label": f"Chapter {int(k)}"}
                                           for k, t_ in (meta.get("build") or {}).get("marks") or []])
    elif n is None:
        raise ValueError("this video has no chapter number")
    else:
        first = n
    series = pack.get("series_name_en") or series_raw
    rec = _seo_chapter_rec(pdir)
    if "chapter_title" not in rec:                                   # Stage 1 (once)
        rec["chapter_title"] = "" if meta.get("kind") == "range" else _chapter_page_title(meta.get("url") or "")
        rec["chapter_title_provenance"] = meta.get("url") or ""
        _seo_chapter_save(pdir, rec)
    if meta.get("kind") == "range":
        first_dir = _chapter_project(sid, first)
        beat = (_seo_chapter_rec(first_dir).get("hook_beat") or {}) if first_dir else {}
    else:
        beat = _chapter_tease(pdir, api_key) if api_key else (rec.get("hook_beat") or {})   # Stage 2
    prev_dir = _chapter_project(sid, first - 1)
    pl = pack.get("playlist_id") or ""
    # only a real playlist id (live 2026-10-08: series defaults had stored the
    # playlist NAME there, which made "list=The Regressed Mercenary …")
    if not re.fullmatch(r"(PL|UU|OL|FL)[\w-]{10,}", pl):
        pl = ""
    pl_link = f"https://www.youtube.com/playlist?list={pl}" if pl else ""
    prev_link = _published_video_url(prev_dir)
    desc = _cseo.build_description(series, n, pack, chapter_title=rec.get("chapter_title") or "",
                                   tease=beat.get("tease") or "", prev_n=first - 1, prev_link=prev_link,
                                   playlist_link=pl_link, timecodes=timecodes, music_credit=_music_credit_for(pdir))
    pkg = {"title": _cseo.build_title(n, lock, series), "description": desc,
           "tags": _cseo.build_tags(series, n, pack), "hashtags": _cseo.hashtags(series, pack),
           "first_comment": " | ".join(x for x in ([f"Start from Chapter 1: {pl_link}"] if pl_link else [])
                                       + ([f"Chapter {first - 1}: {prev_link}"] if prev_link else [])),
           "playlist_id": pl}
    pkg["problems"] = _cseo.validate(pkg, series, n)
    if competitor:
        pkg["competitor_check"] = _competitor_check(series, n)              # Stage 3
    if save:
        rec = _seo_chapter_rec(pdir)
        rec.setdefault("exports", {})[name] = {**pkg, "built_at": time.time(), "status": "awaiting_approval"}
        _seo_chapter_save(pdir, rec)
    return pkg


_AUTO_FIELDS = ("title", "description", "tags")


def _owner_edited(saved, field, base):
    """True when the saved value is the owner's, not something the system wrote:
    non-empty, different from what automation last wrote (saved["_auto"]) and
    from the plain default. Mount Hua 181-184 and Too Many Heroes 32-33
    (2026-10-27/28): the every-10-minute prep pass re-applied the series
    package and replaced titles the owner had typed."""
    cur = (saved or {}).get(field)
    if cur in (None, "", []):
        return False
    return cur != ((saved or {}).get("_auto") or {}).get(field) and cur != (base or {}).get(field)


def _apply_chapter_package(pdir, name, pkg, keep_owner_edits=False):
    """Write a series package onto a video. keep_owner_edits (automatic
    callers): fields the owner changed are left alone. Explicit owner actions
    (the AI button, applying a hook to the series) still replace them.
    Returns the metadata; md["_applied"] lists the fields actually written."""
    store = load_publish(pdir)
    saved = store.get(name) or {}
    md = {**publish_defaults(pdir), **saved}
    base = _publish_defaults_base(pdir) if keep_owner_edits else {}
    new = {"title": pkg["title"], "description": pkg["description"], "tags": list(pkg["tags"])}
    auto = dict(saved.get("_auto") or {})
    applied = []
    for field in _AUTO_FIELDS:
        if keep_owner_edits and _owner_edited(saved, field, base):
            continue
        md[field] = new[field]
        auto[field] = new[field]
        applied.append(field)
    md["_auto"] = auto
    md.update(seo_v2=True, youtube_playlist_id=pkg.get("playlist_id") or "",
              first_comment=pkg.get("first_comment") or "",
              summary_block=(_seo_chapter_rec(pdir).get("hook_beat") or {}).get("tease") or md.get("summary_block"),
              summary_at=time.time())
    store[name] = md
    save_publish(pdir, store)
    return {**md, "_applied": applied}


class HookGenIn(BaseModel):
    project: str


class SeoPreviewIn(BaseModel):
    project: str
    name: str = ""
    hooks: list[str] = []              # empty: the locked hook, else the series' candidates


@app.post("/api/series/seo/preview")
def api_series_seo_preview(body: SeoPreviewIn):
    """What spec 10 WOULD publish for this video, per hook — nothing is
    locked, applied or changed on the video (owner, 2026-10-08: 'run it on
    Regressed Mercenary ch.96 — it's queued, I want to see the results').
    Costs: the teaser call (cached by script) + one YouTube search."""
    import gemini_tts as _gt
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "") or (latest_export(body.project)[0] or "")
    pack, lock = _series_locked(pdir)
    hooks = [h for h in body.hooks if h.strip()] or ([lock["series_hook"]] if lock else
                                                      [c["hook"] for c in (pack.get("hook_candidates") or {}).get("candidates") or []
                                                       if not c.get("problems")])
    if not hooks:
        raise HTTPException(409, "no hook to preview — suggest hooks for the series first")
    key = _gt.env_any_case("GEMINI_API_KEY")
    import series_hooks as _sh
    sid, series_raw, n, _m = _series_ident(pdir)
    series = pack.get("series_name_en") or series_raw
    out = []
    for i, h in enumerate(hooks[:3]):
        try:
            lk = _sh.lock(series, h)
        except ValueError as e:
            out.append({"hook": h, "error": str(e)})
            continue
        pkg = _build_chapter_package(pdir, name, key, competitor=(i == 0), lock_override=lk, save=False)
        out.append({"hook": h, **pkg})
    cur = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
    return {"project": os.path.basename(pdir.rstrip("/")), "name": name, "previews": out,
            "current": {k: cur.get(k) for k in ("title", "description", "tags")},
            "chapter_title": _seo_chapter_rec(pdir).get("chapter_title"),
            "hook_beat": _seo_chapter_rec(pdir).get("hook_beat")}


class HookLockIn(BaseModel):
    project: str
    hook: str
    mechanic: int | None = None
    provenance: list[str] = []
    apply: bool = True                 # rebuild this series' unposted chapters with it


class PlaylistIn(BaseModel):
    project: str
    playlist: str                      # a playlist URL or its id


@app.get("/api/series/seo")
def api_series_seo(project: str):
    """The series' spec-10 record: locked hook, candidates, playlist, the
    fields the description/tags use, and an example title."""
    import chapter_seo as _cseo
    pdir = project_dir_for(project)
    pack = _series_pack(pdir) or {}
    series = pack.get("series_name_en") or ""
    lock = pack.get("title_lock")
    return {"series": series, "title_lock": lock, "hook_candidates": pack.get("hook_candidates"),
            "playlist_id": pack.get("playlist_id") or "", "hook_budget": _cseo.hook_budget(series, 99),
            "example_title": _cseo.build_title(45, lock, series) if lock else None,
            "fields": {k: pack.get(k) for k in ("series_name_alt", "series_name_ko", "series_hashtag",
                                                "authors", "publisher", "genres", "characters_main")},
            "tags_series_block": _cseo.series_block(pack)}


@app.post("/api/series/hooks")
def api_series_hooks(body: HookGenIn):
    """Phase D: three hook candidates from the series' cached sources (one
    metered model call). Nothing is locked until the owner picks."""
    import series_hooks as _sh
    import gemini_tts as _gt
    pdir = project_dir_for(body.project)
    sid, series_raw, _n, meta = _series_ident(pdir)
    pack = _series_pack(pdir) or {}
    series = pack.get("series_name_en") or series_raw
    bible = None
    try:
        import series_bible as _sbib
        bible = _sbib.load_series_bible(sid, pdir)
    except Exception:
        pass
    try:
        import seo_research as _sw
        # Phase B: the web research (official/Korean titles, authors, publisher,
        # genres) runs first when this series has none yet — cached a week.
        web = _sw.get(_yt_root(), series, list(pack.get("aliases") or []), meta.get("url") or "",
                      _gt.env_any_case("GEMINI_API_KEY"))
        if web and (web.get("facts") or {}):
            pack = _series_pack(pdir) or pack
    except usage.UsageCapExceeded as e:
        raise HTTPException(409, "today's spend limit is used up — " + str(e)[:120])
    except Exception:
        web = None
    # the owner's own locked hooks on other series are the style to match (2026-10-12)
    examples = []
    try:
        import glob as _glob
        for f in sorted(_glob.glob(os.path.join(_yt_root(), "_series_packs", "*.json"))):
            lk = (_read_json(f) or {}).get("title_lock") or {}
            if lk.get("approved_by_user") and lk.get("series_hook") and os.path.basename(f)[:-5] != sid:
                examples.append(lk["series_hook"])
    except Exception:
        pass
    try:
        res = _sh.generate(series, pack, bible, web, _gt.env_any_case("GEMINI_API_KEY"), examples=examples[:12])
    except ValueError as e:
        raise HTTPException(409, str(e))
    import series_pack as _sp
    # only this field, on the record as it is NOW (a hook may have been locked
    # while the model was writing)
    _sp.update_fields(_yt_root(), pack.get("series_id") or sid, hook_candidates=res)
    _ev("publish", f"{series}: 3 title-hook ideas ready — pick one in Library", "ok")
    return res


@app.post("/api/series/hooks/lock")
def api_series_hooks_lock(body: HookLockIn):
    """The owner's choice becomes the series' title_lock (T1/T3/T4). With
    apply, every chapter of the series that hasn't posted gets its package."""
    import series_hooks as _sh
    import series_pack as _sp
    pdir = project_dir_for(body.project)
    sid, series_raw, _n, _m = _series_ident(pdir)
    pack = _series_pack(pdir) or {}
    series = pack.get("series_name_en") or series_raw
    try:
        lock = _sh.lock(series, body.hook, body.mechanic, body.provenance)
    except ValueError as e:
        raise HTTPException(400, f"that hook can't be used: {e}")
    pack["title_lock"] = lock
    _sp.save(_yt_root(), pack)
    applied = []
    if body.apply:
        applied = _apply_series_packages(sid)
    _ev("publish", f"{series}: title hook locked — \"{lock['series_hook']}\" ({len(applied)} chapter(s) updated)", "ok")
    return {"ok": True, "title_lock": lock, "applied": applied}


def _apply_series_packages(sid, api_key=None):
    """Rebuild + apply the package on every export of the series that hasn't
    posted (local only unless a key is passed; no competitor search)."""
    import ingest as _i
    out = []
    for pid in sorted(os.listdir(_i.PROJECTS)):
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(os.path.join(pdir, "exports")):
            continue
        if _series_ident(pdir)[0] != sid:
            continue
        for name in sorted(os.listdir(os.path.join(pdir, "exports"))):
            if not name.endswith(".mp4") or _went_out(pdir, name):
                continue
            try:
                _apply_chapter_package(pdir, name, _build_chapter_package(pdir, name, api_key, competitor=False))
                out.append(pid)
            except Exception as e:  # noqa
                print(f"[seo-v2] {pid}/{name}: {str(e)[:160]}", flush=True)
    return out


@app.post("/api/series/playlist")
def api_series_playlist(body: PlaylistIn):
    """Phase E/P2: the series playlist (created on YouTube by the owner —
    the deployment has no YouTube write access); videos are added to it by
    Upload-Post's youtube_playlist_id when they post."""
    import series_pack as _sp
    m = re.search(r"(?:list=)?(PL[\w-]{10,}|UU[\w-]{10,}|OL[\w-]{10,})", body.playlist or "")
    if not m:
        raise HTTPException(400, "paste the playlist's link (it contains list=PL…)")
    pdir = project_dir_for(body.project)
    pack = _series_pack(pdir) or {}
    pack["playlist_id"] = m.group(1)
    _sp.save(_yt_root(), pack)
    applied = _apply_series_packages(_series_ident(pdir)[0]) if (pack.get("title_lock") or {}).get("approved_by_user") else []
    return {"ok": True, "playlist_id": m.group(1), "applied": applied}


@app.post("/api/seo/run")
def api_seo_run(body: SeoGenIn):
    """The one-click SEO (owner, 2026-10-06: "a button called SEO … to get real
    and live seo"). Fresh research — the web (Google) research and the
    channel's latest uploads are re-fetched, the YouTube searches run live —
    then the title, description and tags are FILLED IN from it in the current
    formats (B1 title, B2 description blocks, B4 aliases in the tags).
    Replaces those three fields; everything is metered by usage.gate."""
    import seo as _seo
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "")
    if not name:
        raise HTTPException(400, "which video is this for?")
    if _series_locked(pdir)[1]:
        # Spec 10: the series' locked title + the chapter's package (tease from
        # the script, fresh competitor check), not a free-form SEO title.
        import gemini_tts as _gt
        _seo_stage(pdir, name, "chapter title, tease from the script, YouTube check")
        pkg = _build_chapter_package(pdir, name, _gt.env_any_case("GEMINI_API_KEY"))
        _seo_stage(pdir, name, "filling in what gets published")
        md = _apply_chapter_package(pdir, name, pkg)
        pid = os.path.basename(pdir.rstrip("/"))
        cc = pkg.get("competitor_check") or {}
        return {"ok": True, "filled": ["title", "description", "tags"], "failed": {},
                "ran": {"series_lock": {"label": "Series title hook", "detail": "locked", "error": None},
                        "competitor": {"label": "YouTube check for this chapter",
                                       "detail": ("exact phrase already used by another channel"
                                                  if cc.get("exact_phrase_taken") else "exact phrase free"),
                                       "error": cc.get("error")}},
                **_publish_payload(pdir, pid, name, md)}
    api_seo_generate(SeoGenIn(project=body.project, name=name, refresh_style=True))
    _seo_stage(pdir, name, "filling in what gets published")
    filled, failed = [], {}
    for field in ("title", "description", "tags"):
        try:
            api_seo_apply(SeoApplyIn(project=body.project, name=name, field=field))
            filled.append(field)
        except HTTPException as e:
            failed[field] = str(e.detail)[:160]
    rec = _seo.get(pdir, name) or {}
    src = rec.get("sources") or {}

    def line(k):
        x = src.get(k) or {}
        return {"label": x.get("label"), "detail": x.get("detail"), "error": x.get("error")}
    pid = os.path.basename(pdir.rstrip("/"))
    md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
    _ev("publish", f"{(_project_label(pdir) or {}).get('title') or pid}: SEO researched and filled in "
                   f"({', '.join(filled) or 'nothing'})", "ok" if filled else "warn")
    return {"ok": bool(filled), "filled": filled, "failed": failed,
            "ran": {k: line(k) for k in ("web", "channel", "research", "series_youtube")},
            "confidence": rec.get("confidence"), **_publish_payload(pdir, pid, name, md)}


def _all_series_with_chapters():
    """Returns sorted list of (series_id, pdir) for all distinct series with projects."""
    import ingest as _i
    seen = {}
    if not os.path.isdir(_i.PROJECTS):
        return []
    for pid in sorted(os.listdir(_i.PROJECTS)):
        if pid.startswith("_"):
            continue
        pdir = os.path.join(_i.PROJECTS, pid)
        if not os.path.isdir(pdir):
            continue
        try:
            sid, sname, ch_n, meta = _series_ident(pdir)
            if sid and sid not in seen:
                seen[sid] = pdir
        except Exception:
            continue
    return sorted(seen.items())


def _bible(series_id, pdir=None):
    try:
        import series_bible as _sbib
        return _sbib.load_series_bible(series_id, pdir=pdir)
    except Exception:
        return None


import threading
_seo_batch_lock = threading.Lock()
_seo_batch_state = {"running": False, "results": [], "at": 0}


def _run_seo_batch():
    if not _seo_batch_lock.acquire(blocking=False):
        return
    _seo_batch_state["running"] = True
    _seo_batch_state["results"] = []
    _seo_batch_state["at"] = time.time()
    try:
        import series_research as sr
        import series_hooks as sh
        import series_pack as sp
        import gemini_tts as _gt
        import ingest as _i
        key = _gt.env_any_case("GEMINI_API_KEY")
        results = []
        _ev("seo_batch", "Starting batch SEO setup for all series", "info")
        for series_id, pdir in _all_series_with_chapters():          # existing project dirs
            if not series_id or series_id in ("series", "unknown", "test", "tmp"):
                continue
            pack = sp.load(_i.PROJECTS, series_id) or _series_pack(pdir) or {}
            lock = (pack or {}).get("title_lock") or {}
            # --- SKIP RULES (idempotency) ---
            if lock.get("approved_by_user"):
                results.append({"series": series_id, "action": "skipped: hook already locked"})
                continue
            has_cands = (
                len((lock.get("hook_candidates") or {}).get("candidates", [])) >= 3
                or len(((pack or {}).get("hook_candidates") or {}).get("candidates", [])) >= 3
            )
            if (pack or {}).get("playlist_id") and has_cands:
                results.append({"series": series_id, "action": "skipped: already set up, awaiting owner pick"})
                continue
            # --- RESEARCH (cached: only if none / older than 7 days) ---
            r = (pack or {}).get("seo_research") or {}
            if not r or (time.time() - r.get("at", 0)) > 7 * 86400:
                try:
                    r = sr.research_series_seo(series_id, pack, api_key=key)      # the two prompts from §1
                    pack["seo_research"] = r
                except Exception as e:
                    results.append({"series": series_id, "action": "error: research", "error": str(e)[:200]})
                    _ev("seo_batch", f"{series_id}: research failed — {e}", "warn")
                    continue
            # --- HOOK CANDIDATES (generate; NEVER lock) ---
            try:
                series_name = pack.get("series_name_en") or pack.get("title_en") or series_id
                cands = sh.generate(series_name, pack, _bible(series_id, pdir), r, key)
                pack["hook_candidates"] = cands
                sp.save(_i.PROJECTS, pack)   # OWNER_KEYS survive — 43c1439 fix
                cand_titles = [c["example_title"] for c in cands.get("candidates", [])]
                if cand_titles:
                    results.append({"series": series_id, "action": "hooks ready — awaiting owner pick",
                                    "candidates": cand_titles})
                    _ev("seo_batch", f"{series_id}: 3 hook candidates ready", "ok")
                else:
                    results.append({"series": series_id, "action": "error: hooks",
                                    "error": cands.get("error", "no candidates returned")})
                    _ev("seo_batch", f"{series_id}: hook generation returned 0 candidates", "warn")
            except Exception as e:
                results.append({"series": series_id, "action": "error: hooks", "error": str(e)[:200]})
                _ev("seo_batch", f"{series_id}: hook generation failed — {e}", "warn")
        _seo_batch_state["results"] = results
        _ev("seo_batch", f"Batch SEO setup finished: {len(results)} series processed", "ok")
    finally:
        _seo_batch_state["running"] = False
        _seo_batch_lock.release()


@app.post("/api/seo/batch_setup")
def api_seo_batch_setup(background: bool = True):
    """Spec-10 Phase B+D for EVERY series that has chapters, with skip rules."""
    if background:
        if _seo_batch_state.get("running"):
            return {"ok": True, "status": "already running", "results": _seo_batch_state.get("results", [])}
        threading.Thread(target=_run_seo_batch, daemon=True).start()
        return {"ok": True, "status": "started in background"}
    _run_seo_batch()
    return {"ok": True, "results": _seo_batch_state.get("results", [])}


@app.get("/api/seo/batch_setup/status")
def api_seo_batch_setup_status():
    """Check the status and results of the background batch SEO run."""
    return {"ok": True, **_seo_batch_state}


# ====================================================================
#  Spec 06 B2/B4 — series asset pack + fixed description blocks
# ====================================================================
def _series_ident(pdir):
    """(series_id, series name, chapter number as int or None, meta)."""
    import ingest as _ing
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    slug = ""
    if meta.get("url"):
        try:
            slug, _c = _ing.parse_series_chapter(meta.get("url"))
            slug = _ing.clean_series_slug(slug)
        except Exception:
            slug = ""
    series = (meta.get("series") or "").strip()
    sid = meta.get("series_id") or slug or re.sub(r"[^a-z0-9]+", "-", series.lower()).strip("-")
    try:
        n = int(float(str(meta.get("chapter") or "").strip()))
    except ValueError:
        n = None
    return sid, series, n, meta


def _series_pack(pdir, refresh=True):
    """The B4 pack for this chapter's series, refreshed from every local
    source (no network, no model: web research is read from its cache)."""
    import series_pack as _sp
    sid, series, n, meta = _series_ident(pdir)
    if not sid:
        return None
    root = _yt_root()
    prev = _sp.load(root, sid)
    if prev and not refresh:
        return prev
    wf, bible, watch, style, total = {}, None, None, None, None
    try:
        import seo_research as _sw
        web = _sw.get(root, series, [], meta.get("url") or "", None)
        wf = (web or {}).get("facts") or {}
    except Exception:
        wf = {}
    try:
        import series_bible as _sbib
        bible = _sbib.load_series_bible(sid, pdir)
    except Exception:
        bible = None
    try:
        import watchlist as _wl
        watch, m = _wl.find_by_mirror(_wl.load(_wl_root()), meta.get("url") or "")
        lat = [float(x.get("latest")) for x in (watch or {}).get("mirrors") or [] if x.get("latest") is not None]
        total = int(max(lat)) if lat else None
    except Exception:
        watch = None
    try:
        import thumbnail_studio as _ts
        style = _ts.load_style(root, _ts.series_key(meta))
    except Exception:
        style = None
    try:
        import seo as _seo
        slug_al = _seo._aliases(series, meta.get("url") or "", None)
    except Exception:
        slug_al = []
    pack = _sp.build(sid, series=series, web_facts=wf, bible=bible, watch=watch, slug_aliases=slug_al,
                     source_url=meta.get("url") or "", total_chapters=total, style=style, prev=prev)
    return _sp.save(root, pack)


def _chapter_project(sid, n):
    import ingest as _ing
    if not sid or n is None:
        return None
    d = os.path.join(_ing.PROJECTS, f"{sid}_{n}")
    return d if os.path.isdir(d) else None


def _published_video_url(pdir):
    """The chapter's published YouTube link, if it has one."""
    if not pdir:
        return ""
    try:
        pubs = load_publishes(pdir)
    except Exception:
        pubs = {}
    for rec in pubs.values():
        for r in (rec or {}).get("results") or []:
            if r.get("status") == "published" and (r.get("network") or "youtube") == "youtube":
                u = _post_url({"post_url": r.get("url") or r.get("post_url"),
                               "platform_post_id": r.get("platform_post_id")}, "youtube")
                if u:
                    return u
    for rec in (_read_json(os.path.join(pdir, UPLOADS_NAME)) or {}).values():
        vid = (rec or {}).get("video_id") if isinstance(rec, dict) else None
        if vid:
            return f"https://youtu.be/{vid}"
    return ""


def _prev_summary_block(pdir, name=None):
    """The previous chapter's block 2 (its saved summary_block), or ''."""
    sid, _s, n, _m = _series_ident(pdir)
    prev = _chapter_project(sid, n - 1) if n else None
    if not prev:
        return ""
    store = load_publish(prev)
    for k, md in sorted(store.items(), key=lambda kv: -(kv[1] or {}).get("summary_at", 0)
                        if isinstance(kv[1], dict) else 0):
        if k != DRAFT and isinstance(md, dict) and md.get("summary_block"):
            return md["summary_block"]
    return ""


def _description_from_blocks(pdir, md, rec, variant=""):
    """B2: the description in the fixed block order, built on the SEO record.
    Returns (text, summary_block)."""
    import chapter_title as _ct
    import chapter_seo as _cseo
    import description_blocks as _db
    import series_pack as _sp
    sid, series, n, meta = _series_ident(pdir)
    pack = _series_pack(pdir) or {}
    hook = _ct.hook_part(md.get("title") or "", series, n) or next(
        (t.get("hook") for t in rec.get("titles") or [] if t.get("recommended") and t.get("hook")), "")
    summ = (rec.get("summary") or "") if variant != "short" else ""
    if not summ:
        summ = _db.summary_from(rec.get("description_short" if variant == "short" else "description") or "")
    pl = pack.get("playlist_id") or ""
    if not re.fullmatch(r"(PL|UU|OL|FL)[\w-]{10,}", pl):      # a series NAME made "list=Fog Land" (2026-11-06)
        pl = ""
    text = _db.build(hook=hook, series=pack.get("title_en") or series, chapter=n if n is not None else "",
                     summary=summ, pack=pack,
                     playlist_url=f"https://www.youtube.com/playlist?list={pl}" if pl else "",
                     prev_url=_published_video_url(_chapter_project(sid, n - 1) if n else None),
                     next_url=_published_video_url(_chapter_project(sid, n + 1) if n is not None else None),
                     footer=_studio.load().get("description_footer") or "",
                     hashtags=_cseo.hashtags(pack.get("title_en") or series, pack, extra=rec.get("hashtags") or [],
                                             brand=_channel_brand(pdir)[1]),
                     limit=YT_DESC_MAX)
    return text, _db.summary_from(summ)


# ====================================================================
#  Spec 06 B3 — range compilations (Track B). range_compile.py has the rules.
# ====================================================================
def _approved_export(pdir):
    """A chapter's latest export that is approved and current, or None."""
    d = os.path.join(pdir, "exports")
    try:
        names = sorted((n for n in os.listdir(d) if n.endswith(".mp4") and not n.endswith(".part.mp4")),
                       key=lambda n: -os.path.getmtime(os.path.join(d, n)))
    except OSError:
        return None
    for n in names:
        rv = review_state(pdir, n)
        if rv["status"] == "approved" and not rv["superseded"]:
            return n
    return None


def _latest_rendered_export(pdir):
    """Latest valid export (approved preferred, or newest mp4 in exports)."""
    appr = _approved_export(pdir)
    if appr:
        return appr
    d = os.path.join(pdir, "exports")
    try:
        names = sorted((n for n in os.listdir(d) if n.endswith(".mp4") and not n.endswith(".part.mp4")),
                       key=lambda n: -os.path.getmtime(os.path.join(d, n)))
        return names[0] if names else None
    except OSError:
        return None


def _export_or_drive(pdir):
    """The video a merge uses for this piece: its export here, else the copy
    recorded in Drive (owner, 2026-11-01: Drive is the archive; the build
    fetches it back first)."""
    name = _latest_rendered_export(pdir)
    if name:
        return name
    rec = _drive.record(pdir) or {}
    if rec.get("video") and ((rec.get("files") or {}).get("video") or {}).get("id"):
        return rec["video"]
    return None


def _restore_from_drive(pdir, name):
    """Make exports/<name> exist again, from its verified Drive copy."""
    dest = os.path.join(pdir, "exports", name)
    if os.path.isfile(dest):
        return dest
    rec = _drive.record(pdir) or {}
    vid = (rec.get("files") or {}).get("video") or {}
    if rec.get("video") != name or not vid.get("id"):
        raise RuntimeError(f"{os.path.basename(pdir.rstrip('/'))}/{name} is gone and has no Drive copy")
    _drive.download(vid["id"], dest)
    _ev("drive", f"{_pretty(os.path.basename(pdir.rstrip('/')))}: fetched {name} back from Drive for a merge", "ok")
    return dest


_RANGE_BUILD_LOCK = threading.Lock()
_RANGE_BUILDING = set()          # range project ids with a build in progress (this process)


class RangeIn(BaseModel):
    project: str = ""          # any chapter of the series
    chapters_start: int = 0
    chapters_end: int = 0
    projects: list[str] | None = None
    chapters: list[int] | None = None
    # set by the auto-append pass only: {"base_project", "base_name",
    # "video_id", "retire": [...]} — prior SEO + thumbnail come from the base
    append: dict | None = None


def _range_ctx(body):
    import ingest as _ing
    import range_compile as _rc
    projects = body.projects or []
    if projects:
        ch_list = []
        series_ids = set()
        primary_pdir = None
        spans = {}                     # a merged video joining a new merge (2026-10-12)
        for p in projects:
            pd = project_dir_for(p)
            sid, sname, ch, meta = _series_ident(pd)
            if meta.get("kind") == "range":
                try:
                    a_, b_ = int(meta["chapters_start"]), int(meta["chapters_end"])
                except (KeyError, TypeError, ValueError):
                    raise HTTPException(400, f"{p} is a merged video without a chapter range")
                if (meta.get("build") or {}).get("status") != "done":
                    raise HTTPException(409, f"{p} is still being built — wait for it to finish")
                sid = meta.get("series_id") or sid
                series_ids.add(sid)
                spans[a_] = b_
                ch_list.append((a_, pd, p))
                continue
            if not sid:
                s_slug, s_ch = _pq.series_chapter(p)
                sid = s_slug
                ch = s_ch
            if ch is None and meta.get("variant"):
                # a saved version beside the chapter ("111 (recut)") is that
                # chapter; it was dropped silently and Dark Mage [111-recut,
                # 112] came out as "112-112" (2026-11-21)
                m_ = re.match(r"\s*(\d+)", str(meta.get("chapter") or ""))
                ch = int(m_.group(1)) if m_ else None
            if sid:
                series_ids.add(sid)
            if ch is None:
                raise HTTPException(400, f"couldn't tell which chapter {p} is")
            ch_list.append((int(ch), pd, p))
            if not primary_pdir or _read_json(os.path.join(primary_pdir, "project.json")).get("kind") == "range":
                primary_pdir = pd
        if not primary_pdir and ch_list:
            primary_pdir = ch_list[0][1]
        if len(series_ids) > 1:
            raise HTTPException(400, "All selected chapters must belong to the same series")
        if not ch_list:
            raise HTTPException(400, "Could not identify chapters for selected projects")
        ch_list.sort(key=lambda x: x[0])
        covered = []
        for n_, _pd, _p in ch_list:
            covered += list(range(n_, spans.get(n_, n_) + 1))
        if len(covered) != len(set(covered)):
            raise HTTPException(400, "those overlap — a chapter is already inside the merged video you picked")
        start = ch_list[0][0]
        end = max(covered)
        gaps = sorted(set(range(start, end + 1)) - set(covered))
        if gaps:      # a chapter marked as having no source is not a gap (POST /api/hand/skip)
            gaps = [g for g in gaps if g not in _autopilot.skipped_chapters(
                _ingest_mod.PROJECTS, _series_ident(primary_pdir)[0])]
        if gaps:
            raise HTTPException(400, "a merged video must be one unbroken run of chapters — missing ch." +
                                ", ".join(str(g) for g in gaps[:10]))
        sid, series, _n, _m = _series_ident(primary_pdir)
        pack = _series_pack(primary_pdir) or {}
        got, missing = [], []
        for n, pd, _p in ch_list:
            name = _export_or_drive(pd)
            if name:
                got.append((n, pd, name))
            else:
                missing.append(n)
        pl = {"chapters": got, "missing": missing, "spans": spans}
        return primary_pdir, sid, (pack.get("title_en") or series), pack, pl, start, end
    else:
        pdir = project_dir_for(body.project)
        sid, series, _n, meta = _series_ident(pdir)
        if not sid:
            raise HTTPException(400, "that project has no series")
        pack = _series_pack(pdir) or {}
        start = int(body.chapters_start)
        end = int(body.chapters_end)
        pl = _rc.plan(_ing.PROJECTS, sid, start, end, _export_or_drive)
        return pdir, sid, (pack.get("title_en") or series), pack, pl, start, end


@app.post("/api/ranges/plan")
def api_range_plan(body: RangeIn):
    """What a range would contain and be called — nothing is built."""
    import range_compile as _rc
    try:
        _p, sid, series, pack, pl, start, end = _range_ctx(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    secs = 0.0
    for n, cp, name in pl["chapters"]:
        try:
            secs += _rc._probe(os.path.join(cp, "exports", name))
        except Exception:
            pass
    genre = (pack.get("genre") or [""])[0]
    t, dropped = _rc.title(series, start, end, secs, genre, suffix=_channel_brand(_p)[0])
    return {"series_id": sid, "chapters_start": start, "chapters_end": end,
            "chapters": [n for n, _c, _x in pl["chapters"]], "missing": pl["missing"],
            "title": t, "title_chars": len(t), "dropped": dropped, "seconds": round(secs, 1),
            "ready": not pl["missing"]}


@app.post("/api/ranges/build")
def api_range_build(body: RangeIn):
    """Stitch chapters start..end into a NEW range project with complete SEO,
    thumbnails, tags, and chapter markers. Automatically removes constituent
    chapters from the posting schedule and marks them as merged."""
    import range_compile as _rc
    import ingest as _ing
    import threading
    try:
        src, sid, series, pack, pl, a, b = _range_ctx(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if pl["missing"]:
        raise HTTPException(409, "no rendered video yet for chapter(s) " +
                            ", ".join(str(n) for n in pl["missing"][:30]))

    # One build per release at a time, and never over a release a person has
    # signed off (2026-11-14). Two requests for the same range used to write
    # the same folder at once; a rebuild replaced an approved or queued
    # compilation's file under its approval.
    range_pid = _rc.project_id(sid, a, b)
    name = f"final_range_{a}-{b}.mp4"
    existing = os.path.join(_ing.PROJECTS, range_pid)
    with _RANGE_BUILD_LOCK:
        if range_pid in _RANGE_BUILDING:
            raise HTTPException(409, f"{_pretty(range_pid)} is already being built")
        if os.path.isdir(existing):
            lock = _metadata_locked(existing).get(name)
            if lock:
                raise HTTPException(409, f"{_pretty(range_pid)} is {lock} — it is not rebuilt over; "
                                         "send it back or unmerge it first")
        _RANGE_BUILDING.add(range_pid)
    try:
        rdir, meta = _rc.write_project(_ing.PROJECTS, sid, series, a, b,
                                       url=_read_json(os.path.join(src, "project.json")).get("url") or "")
    except Exception:
        _RANGE_BUILDING.discard(range_pid)
        raise

    # What each piece looked like before the merge, so Unmerge can put it
    # back exactly (owner, 2026-10-12: "can i merge and unmerge chapters?")
    before = []
    for n, cp, cname in pl["chapters"]:
        before.append({"project": os.path.basename(cp.rstrip("/")), "name": cname,
                       "review": (_read_json(os.path.join(cp, "reviews.json")) or {}).get(cname),
                       "queue_ids": []})

    # 1. Take constituent chapters off the posting schedule (queue)
    target_exports = {(os.path.basename(cp.rstrip("/")), cname) for n, cp, cname in pl["chapters"]}
    try:
        q = _pq.load(_ing.PROJECTS)
        for it in q.get("items", []):
            if (it.get("project"), it.get("name")) in target_exports and it.get("status") in _pq.ACTIVE:
                try:
                    _pq.remove(_ing.PROJECTS, it["id"])
                    for b_ in before:
                        if (b_["project"], b_["name"]) == (it.get("project"), it.get("name")):
                            b_["queue_ids"].append(it["id"])
                except Exception:
                    pass
    except Exception:
        pass
    m0 = _read_json(os.path.join(rdir, "project.json")) or {}
    m0["merged_from"] = before
    if body.append:
        m0["append"] = body.append
    with open(os.path.join(rdir, "project.json"), "w", encoding="utf-8") as mf:
        json.dump(m0, mf, indent=2)
    # 2. Mark constituent chapters in reviews.json as "merged"
    for n, cp, cname in pl["chapters"]:
        try:
            r_path = os.path.join(cp, "reviews.json")
            revs = _read_json(r_path) or {}
            revs[cname] = {
                **(revs.get(cname) or {}),
                "status": "merged",
                "merged_into": range_pid,
                "merged_at": time.time()
            }
            with open(r_path, "w", encoding="utf-8") as rf:
                json.dump(revs, rf, indent=2)
        except Exception:
            pass

    def run():
        try:
            _range_build_body()
        finally:
            _RANGE_BUILDING.discard(range_pid)

    def _range_build_body():
        try:
            for _n, cp, cn in pl["chapters"]:
                _restore_from_drive(cp, cn)
            # Evidence for THIS export: each piece's file hash and its check
            # results as they are now, while the files are here. It stays with
            # the compilation after the pieces are cleaned up or edited
            # (release_gate.py).
            try:
                import release_gate as _rg
                _rg.store_evidence(rdir, name, [(cp, cn) for _n, cp, cn in pl["chapters"]])
            except Exception as e:  # noqa — the merge still builds; the gate reports its pieces as unknown
                _ev("publish", f"{_pretty(range_pid)}: could not store the pieces' check results with the merge "
                               f"({type(e).__name__}: {str(e)[:120]})", "warn")
            marks = _rc.stitch(pl["chapters"], os.path.join(rdir, "exports", name))
            secs = _rc._probe(os.path.join(rdir, "exports", name))
            kept = _rc.kept_seconds(marks, secs)
            # a merged video inside this one: its own chapter markers, shifted
            spans_ = pl.get("spans") or {}
            if spans_:
                full = []
                for (n_, t_), (_n2, cp_, _c) in zip(marks, pl["chapters"]):
                    inner = ((_read_json(os.path.join(cp_, "project.json")) or {}).get("build") or {}).get("marks") \
                        if n_ in spans_ else None
                    full += [(int(k), t_ + float(v)) for k, v in inner] if inner else [(n_, t_)]
                marks = full

            # Load the user's saved series defaults (Save as series defaults)
            import series_pack as _sp
            sp = _sp.load(_yt_root(), sid) or {}

            # 1. Title: Apply series title template if owner saved one, or B3 title
            if sp.get("title_template"):
                t = _apply_title_template(sp["title_template"], f"{a}-{b}")
            else:
                genre = (sp.get("genre") or pack.get("genre") or [""])[0]
                t, _d = _rc.title(series, a, b, secs, genre, suffix=_channel_brand(rdir)[0])

            # 2. Description: Series template with chapter timestamps embedded
            ts_lines = []
            for ch_num, sec_mark in marks:
                mins = int(sec_mark // 60)
                s = int(sec_mark % 60)
                hrs = mins // 60
                m = mins % 60
                time_str = f"{hrs}:{m:02d}:{s:02d}" if hrs > 0 else f"{m:02d}:{s:02d}"
                ts_lines.append(f"{time_str} Chapter {ch_num}")
            timestamps_block = "\n".join(ts_lines)

            if sp.get("description_template"):
                base_desc = _apply_desc_template(sp["description_template"], f"{a}-{b}")
                desc = f"{base_desc}\n\nTimestamps:\n{timestamps_block}"
            else:
                import chapter_seo as _cseo
                import description_blocks as _db
                desc = _db.build(hook=f"Full recap of {series} chapters {a} to {b}", series=series,
                                 chapter=f"{a}-{b}", summary="", pack={**pack, **sp},
                                 # one timestamp per chapter (2026-11-19: grouped by 5, a merge of
                                 # 5 or fewer chapters got none — ORV 309-311 had no timestamps)
                                 arcs=_rc.arcs(marks, every=1),
                                 footer=sp.get("description_footer") or _studio.load().get("description_footer") or "",
                                 hashtags=_cseo.hashtags(series, {**pack, **sp}, brand=_channel_brand(rdir)[1]),
                                 limit=YT_DESC_MAX)

            # 3. Tags: Apply user's saved series default tags
            base_tags = [series, "manhwa recap", f"{series} full recap", f"{series} chapter {a}-{b}"]
            if sp.get("default_tags"):
                base_tags = list(dict.fromkeys(sp["default_tags"] + base_tags))
            tags = _adapt_tags_for_chapter(base_tags, series, f"{a}-{b}")

            # 4. Playlist, Targets, Privacy, Category from Series Defaults
            playlist_id = sp.get("playlist_id") or ""   # never the series NAME (live 2026-10-12)
            targets = list(_assigned_channel_targets(rdir) or sp.get("default_targets")
                           or _channel_targets(rdir) or _studio.publish_defaults().get("targets") or [])
            privacy = sp.get("default_privacy") or _studio.publish_defaults().get("privacy", "private")
            cat_id = sp.get("default_category") or "24"
            kids = bool(sp.get("default_made_for_kids", False))
            synth = bool(sp.get("default_synthetic_disclosure", True))

            # 5. Thumbnail: Inherit series cover, populate local crops, and generate Thumbnail Studio concepts
            import thumbnail as _tb
            import thumbnail_studio as _tstudio
            import shutil as _sh
            import glob as _glob
            os.makedirs(os.path.join(rdir, "crops"), exist_ok=True)
            _copied = 0
            for n, cp, _ in pl["chapters"]:
                for cr in _glob.glob(os.path.join(cp, "crops", "*.png")):
                    dst_cr = os.path.join(rdir, "crops", f"ch{n}_{os.path.basename(cr)}")
                    if not os.path.exists(dst_cr):
                        try:
                            _sh.copyfile(cr, dst_cr)
                            _copied += 1
                        except Exception:
                            pass
                    if _copied >= 30:
                        break
                if _copied >= 30:
                    break

            _ensure_project_cover(rdir)
            copied_thumb = False
            try:
                api_thumbcopilot_generate(ThumbGenIn(project=range_pid, name=name))
                cs = (_tstudio.get_concepts(rdir, name) or {}).get("concepts") or []
                style = _tstudio.load_style(_yt_root(), _tstudio.series_key(meta))
                target_comp = style.get("composition") if style.get("approved") else None
                chosen_c = None
                if target_comp:
                    chosen_c = next((c for c in cs if c.get("composition") == target_comp), None)
                if not chosen_c:
                    chosen_c = next((c for c in cs if c.get("recommended")), cs[0] if cs else None)
                if chosen_c:
                    _thumbcopilot_apply(ThumbApplyIn(project=range_pid, name=name, concept_id=chosen_c["id"]))
                    copied_thumb = True
            except Exception as e:
                print(f"[range_build] thumbnail copilot note: {e}", flush=True)

            if not copied_thumb:
                # 2026-10-11: never copy one chapter's thumbnail — it carries
                # that chapter's number ("CH 32" on a 32-33 video). Say so instead.
                _ev("publish", f"{series} chapters {a}-{b}: no thumbnail could be made automatically — "
                               "open it in 🖼 Thumbnails and pick one", "warn")

            # Save complete publish record with all Series Defaults applied!
            store = load_publish(rdir)
            store[name] = {
                **publish_defaults(rdir),
                "title": t[:YT_TITLE_MAX],
                "description": desc[:YT_DESC_MAX],
                "tags": tags[:35],
                "playlist": playlist_id,
                "targets": targets,
                "privacy": privacy,
                "category_id": cat_id,
                "made_for_kids": kids,
                "synthetic_disclosure": synth,
            }
            # System-written: the series package may still replace these.
            store[name]["_auto"] = {"title": store[name]["title"], "description": store[name]["description"],
                                    "tags": store[name]["tags"]}
            save_publish(rdir, store)

            # Run full publish preparation (Thumbnails options & SEO recommendations)
            try:
                _prepare_publish(rdir, name, do_seo=True)
            except Exception:
                pass

            if body.append:
                try:
                    _apply_prior_seo(rdir, name, body.append, marks, a, b)
                except Exception as e:  # noqa — the video is still fine; say so
                    _ev("publish", f"{series} chapters {a}-{b}: couldn't copy the posted video's "
                                   f"title/tags/thumbnail — {str(e)[:160]}", "warn")
            try:
                _series_ab_apply(rdir, name)       # over the carried-over thumbnail (2026-11-19)
            except Exception as e:  # noqa — the carried-over thumbnail stays
                _ev("publish", f"{series} chapters {a}-{b}: the series' A/B thumbnail was not used — "
                               f"{str(e)[:160]}", "warn")
            try:
                # the series' search name, locked hook, other names and three hashtags (owner, 2026-11-14)
                sp = _apply_search_pack(rdir, name, why="series search pack (new merged video)")
                for why in (sp or {}).get("problems") or []:
                    _ev("publish", f"{series} chapters {a}-{b}: search-pack title not used — {why}", "warn")
                for why in (sp or {}).get("ab_problems") or []:
                    _ev("publish", f"{series} chapters {a}-{b}: title A/B test can't be set up — {why}", "warn")
            except Exception as e:  # noqa — the video is still fine; say so
                _ev("publish", f"{series} chapters {a}-{b}: the series search pack could not be applied — "
                               f"{str(e)[:160]}", "warn")

            m = _read_json(os.path.join(rdir, "project.json"))
            m["build"] = {"status": "done", "at": time.time(), "export": name, "marks": marks}
            _write_meta_atomic(rdir, m)
            _record_export_media(rdir, name, components=[(cp, cn, k) for (_n, cp, cn), k in zip(pl["chapters"], kept)])
            _mqa.start(rdir, name)
            _drive_copy_later(rdir, name)      # compilations are archived too
            _ev("publish", f"{series} chapters {a}-{b}: long-form compilation video built with series defaults applied — ready in studio", "ok")
            for old in (body.append or {}).get("retire") or []:
                # the waiting merge this one replaces (owner, 2026-11-04): moved aside, not deleted.
                # Owner, 2026-11-05: aside = the Deleted bin, so it empties itself (14 days, or
                # sooner when the disk is low) instead of filling the volume.
                try:
                    kept = api_range_unmerge(UnmergeIn(project=old)).get("kept_as")
                    if kept:
                        binned = f"{old}__{int(time.time())}"
                        os.replace(os.path.join(_ing.PROJECTS, kept), os.path.join(_trash_root(), binned))
                        os.utime(os.path.join(_trash_root(), binned))
                        _purge_trash()
                    _ev("publish", f"{_pretty(old)}: replaced by chapters {a}-{b} (in Deleted for 14 days)", "ok")
                except Exception as e:  # noqa
                    _ev("publish", f"{_pretty(old)}: couldn't move aside after {a}-{b} was built — "
                                   f"{getattr(e, 'detail', e)}", "warn")
        except Exception as e:
            m = _read_json(os.path.join(rdir, "project.json"))
            m["build"] = {"status": "error", "at": time.time(), "error": str(e)[:300]}
            _write_meta_atomic(rdir, m)
            _ev("publish", f"{series} chapters {a}-{b}: range build failed — {str(e)[:160]}", "warn")

    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        _RANGE_BUILDING.discard(range_pid)
        raise
    return {"ok": True, "project": range_pid, "export": name,
            "chapters_start": a, "chapters_end": b}


@app.get("/api/ranges")
def api_ranges(project: str = ""):
    """Range videos of this chapter's series (or all series)."""
    import ingest as _ing
    sid = _series_ident(project_dir_for(project))[0] if project else ""
    out = []
    for m in _ing.list_projects(include_ranges=True):
        if m.get("kind") == "range" and (not sid or m.get("series_id") == sid):
            out.append({k: m.get(k) for k in ("id", "series", "series_id", "chapters_start",
                                              "chapters_end", "build", "created_at")})
    return {"ranges": sorted(out, key=lambda r: (r["series_id"] or "", r["chapters_start"] or 0))}


class RepairTitlesIn(BaseModel):
    apply: bool = False


_RANGE_BRACKET = re.compile(r"\[\s*\d+\s*-\s*\d+\s*\]")
_RANGE_WORDS = re.compile(r"\bchapters?\s+\d+\s*-\s*\d+\b", re.I)


def _fix_range_template(t):
    """A series template saved from a merged video kept "[32-33]" literally."""
    if not t or not (_RANGE_BRACKET.search(t) or _RANGE_WORDS.search(t)):
        return t
    t2 = _RANGE_BRACKET.sub("[{chapter}]", t, count=1)
    t2 = _RANGE_WORDS.sub("Chapter {chapter}", t2)
    if t2.count("{chapter}") > 1:
        t2 = re.sub(r"\s*Ch\.\s*\{chapter\}\s*$", "", t2)
    return t2


@app.post("/api/publish/repair_titles")
def api_publish_repair_titles(body: RepairTitlesIn):
    """2026-10-12 repair, dry run unless apply=true. Unposted videos only.
      * a chapter carrying a merged video's numbers ("[32-33] … Ch. 31",
        "Chapter 32-33", tags "chapter 104-108") gets its own number back,
        and the series templates that caused it are fixed;
      * chapter titles drop the old " | Manhwa Recap" ending (owner's choice)."""
    import ingest as _i
    import series_pack as _sp
    yt = _yt_root()
    changes, packs = [], {}
    for pid in sorted(os.listdir(_i.PROJECTS)):
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        sid, series, n, meta = _series_ident(pdir)
        if meta.get("kind") == "range" or not sid:
            continue
        if sid not in packs:
            pk = _sp.load(yt, sid) or {}
            fixed = {k: _fix_range_template(pk.get(k)) for k in ("title_template", "description_template")}
            fixed = {k: v for k, v in fixed.items() if v and v != pk.get(k)}
            for k, v in fixed.items():
                changes.append({"series": sid, "field": k, "before": pk.get(k), "after": v})
            if fixed and body.apply:
                _sp.update_fields(yt, sid, **fixed)
            packs[sid] = True
        label = str(meta.get("chapter") or (n if n is not None else "")).strip()
        if not label:
            continue
        went = set(_read_json(os.path.join(pdir, UPLOADS_NAME)) or {}) | \
            set(_read_json(os.path.join(pdir, "publishes.json")) or {})
        store = load_publish(pdir)
        dirty = False
        for name, md in list(store.items()):
            if not isinstance(md, dict) or name in went:
                continue
            new = dict(md)
            t = new.get("title") or ""
            if _RANGE_BRACKET.search(t) or _RANGE_WORDS.search(t):
                t = _RANGE_BRACKET.sub(f"[{label}]", t, count=1)
                t = _RANGE_WORDS.sub(f"Chapter {label}", t)
                if f"[{label}]" in t:
                    t = re.sub(r"\s*Ch\.\s*" + re.escape(label) + r"\s*$", "", t)
            if new.get("seo_v2") and t.endswith(" | Manhwa Recap"):
                t = t[: -len(" | Manhwa Recap")]
            if md.get("title") is not None or t:
                new["title"] = t                  # never invent an empty title on a draft
            d = new.get("description") or ""
            if _RANGE_WORDS.search(d):
                new["description"] = _RANGE_WORDS.sub(f"Chapter {label}", d)
            tags = new.get("tags") or []
            if isinstance(tags, list) and any(re.search(r"\d+\s*-\s*\d+", str(x)) for x in tags):
                new["tags"] = _adapt_tags_for_chapter(tags, series, label)
            for k in ("title", "description", "tags"):
                if new.get(k) != md.get(k):
                    changes.append({"project": pid, "name": name, "field": k,
                                    "before": md.get(k) if k != "description" else (md.get(k) or "")[:160],
                                    "after": new.get(k) if k != "description" else (new.get(k) or "")[:160]})
                    dirty = True
            store[name] = new
        if dirty and body.apply:
            # an explicit repair the owner previewed (apply=false lists the changes)
            save_publish(pdir, store, actor="owner", why="title repair applied after preview")
    if body.apply and changes:
        _ev("publish", f"repaired {len(changes)} title/description/tag field(s) (merged-video numbers, old suffix)", "ok")
    return {"applied": body.apply, "changes": changes}


class UnmergeIn(BaseModel):
    project: str


class RestitchIn(BaseModel):
    project: str


@app.post("/api/ranges/restitch")
def api_range_restitch(body: RestitchIn):
    """Rebuild a merged video's file from the same chapter videos with the
    current joining rules (owner, 2026-10-28: no "To be continued..." between
    chapters). Title, description, tags, thumbnail and its posting-queue place
    are kept: only the MP4 under the same name is replaced. Refused once posted
    or while uploading."""
    import ingest as _ing
    import range_compile as _rc
    import threading
    rdir = project_dir_for(body.project)
    pid = os.path.basename(rdir.rstrip("/"))
    meta = _read_json(os.path.join(rdir, "project.json")) or {}
    b = meta.get("build") or {}
    if meta.get("kind") != "range":
        raise HTTPException(400, "that isn't a merged video")
    if b.get("status") != "done" or not b.get("export"):
        raise HTTPException(409, "it isn't built yet — wait for it to finish")
    if (_read_json(os.path.join(rdir, UPLOADS_NAME)) or {}) or (_read_json(os.path.join(rdir, "publishes.json")) or {}):
        raise HTTPException(409, "already posted — rebuilding would not change the posted video")
    if any(it.get("project") == pid and it.get("status") == "posting" for it in _pq.load(_ing.PROJECTS).get("items", [])):
        raise HTTPException(409, "it's being posted right now")
    pieces = meta.get("merged_from") or []
    chapters = []
    for n, pc in zip(range(int(meta["chapters_start"]), int(meta["chapters_end"]) + 1), pieces):
        cp = os.path.join(_ing.PROJECTS, pc["project"])
        if not os.path.isfile(os.path.join(cp, "exports", pc["name"])):
            raise HTTPException(409, f"chapter video {pc['project']}/{pc['name']} is gone — re-render it, then rebuild")
        chapters.append((n, cp, pc["name"]))
    if len(chapters) != len(pieces) or not chapters:
        raise HTTPException(409, "can't line the chapter videos up with this merge")
    name = b["export"]

    def run():
        try:
            # built in a sub-folder: an .mp4 directly in exports/ would be
            # taken for the newest video while it is still being written
            tmp = os.path.join(rdir, "exports", "_restitch", name)
            marks = _rc.stitch(chapters, tmp)
            os.replace(tmp, os.path.join(rdir, "exports", name))
            shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)
            # QA must check the file as stitched (outros cut), not as before
            try:
                kept = _rc.kept_seconds(marks, _rc._probe(os.path.join(rdir, "exports", name)))
                _record_export_media(rdir, name, components=[(cp, cn, k) for (_n, cp, cn), k in zip(chapters, kept)])
            except Exception as e:  # noqa — QA then reports the manifest as incomplete
                _mqa.record_incomplete(rdir, name, e)
            m = _read_json(os.path.join(rdir, "project.json")) or {}
            m["build"] = {**(m.get("build") or {}), "status": "done", "marks": marks, "restitched_at": time.time()}
            _write_meta_atomic(rdir, m)
            try:
                _mqa.start(rdir, name)
            except Exception:
                pass
            _ev("publish", f"{meta.get('series')} {meta.get('chapters_start')}-{meta.get('chapters_end')}: "
                           "merged video rebuilt without 'To be continued' between chapters (details kept)", "ok")
        except Exception as e:  # noqa
            _ev("publish", f"{pid}: rebuild failed — {str(e)[:160]}", "error")

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "project": pid, "export": name, "chapters": [c[0] for c in chapters]}


@app.post("/api/ranges/unmerge")
def api_range_unmerge(body: UnmergeIn):
    """Undo a merge (owner, 2026-10-12): every piece goes back to how it was —
    its review status and its place on the posting schedule — and the merged
    video is moved aside (kept, never deleted). A merged video that was
    already posted is refused: the chapters would go out a second time."""
    import ingest as _ing
    rdir = project_dir_for(body.project)
    pid = os.path.basename(rdir.rstrip("/"))
    meta = _read_json(os.path.join(rdir, "project.json")) or {}
    if meta.get("kind") != "range":
        raise HTTPException(400, "that isn't a merged video")
    if (meta.get("build") or {}).get("status") not in ("done", "error"):
        raise HTTPException(409, "it's still being built — wait for it to finish")
    if (_read_json(os.path.join(rdir, UPLOADS_NAME)) or {}) or (_read_json(os.path.join(rdir, "publishes.json")) or {}):
        raise HTTPException(409, "this merged video was already posted — unmerging would post its chapters again")
    q = _pq.load(_ing.PROJECTS)
    mine = [it for it in q.get("items", []) if it.get("project") == pid]
    if any(it.get("status") == "posting" for it in mine):
        raise HTTPException(409, "it's being posted right now — stop that first")
    for it in mine:
        if it.get("status") in ("queued", "failed"):
            _pq.remove(_ing.PROJECTS, it["id"])
    _pieces, restored = _release_merge_pieces(rdir, meta)
    aside = os.path.join(_ing.PROJECTS, f"_unmerged_{pid}_{int(time.time())}")
    os.replace(rdir, aside)
    _ev("publish", f"unmerged {meta.get('series')} {meta.get('chapters_start')}-{meta.get('chapters_end')}: "
                   f"{len(restored)} piece(s) back as they were; the merged video was kept aside", "ok")
    return {"ok": True, "restored": restored, "kept_as": os.path.basename(aside)}


# --- Auto-append new chapters onto the last posted video (owner, 2026-11-04) ---
# See auto_append.py for the rules. AUTO_APPEND=0 on Railway turns it off.
_AUTO_APPEND = {"last_run": None, "seen": {}, "lock": threading.Lock()}


def _auto_append_enabled():
    return os.environ.get("AUTO_APPEND", "1").strip().lower() not in ("0", "false", "off", "no")


def _auto_append_mode():
    """How the next merge is cut (auto_append.py). AUTO_APPEND_MODE on Railway:
    "cumulative" (default; owner brief 2026-11-13: each new chapter extends the
    previous compilation) or "fresh" (owner 2026-11-08: start after the last
    posted video, no overlapping ranges). An unknown value is refused loudly."""
    import auto_append as _aa
    m = (os.environ.get("AUTO_APPEND_MODE") or "cumulative").strip().lower()
    if m not in _aa.MODES:
        raise RuntimeError(f"AUTO_APPEND_MODE={m!r} is not one of {', '.join(_aa.MODES)}")
    return m


def _auto_append_min():
    """New chapters needed before the next merge is built. AUTO_APPEND_MIN on
    Railway; default 1 when cumulative (every new chapter extends the
    compilation), 7 when fresh (owner, 2026-11-08: "when there are enough new
    chapters")."""
    default = 1 if _auto_append_mode() == "cumulative" else 7
    try:
        return max(1, int(os.environ.get("AUTO_APPEND_MIN", str(default))))
    except ValueError:
        return default


def _auto_first_merge_min():
    """Owner, 2026-12-16 ("fully automatic"): chapters in a row needed before a
    series with nothing posted gets its first merged video. AUTO_FIRST_MERGE_MIN
    on Railway, default 6; 0 = never (first merges by hand, as before)."""
    try:
        return max(0, int(os.environ.get("AUTO_FIRST_MERGE_MIN", "6")))
    except ValueError:
        return 6


def _auto_release_enabled():
    """Owner, 2026-12-16: "Fully automatic" — a finished merged video is approved
    and queued by itself; the checks before upload (_channel_guard,
    _posting_checks) and the hold window with Stop are the gates. AUTO_RELEASE=0
    on Railway puts merges back in Needs review for a person."""
    return os.environ.get("AUTO_RELEASE", "1").strip().lower() not in ("0", "false", "off", "no")


_AUTO_RELEASE = {"last_run": None, "seen": {}}


def _auto_release_candidates():
    """Built, unposted merged videos still waiting for a verdict, oldest first:
    [(pid, pdir, export name)]."""
    import ingest as _i
    q = _pq.load(_i.PROJECTS).get("items", [])
    out = []
    for pid in sorted(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else []:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        meta = _read_json(os.path.join(pdir, "project.json")) or {}
        b = meta.get("build") or {}
        name = b.get("export") or ""
        if meta.get("kind") != "range" or b.get("status") != "done" or not name:
            continue
        if _posted_names(pdir) or any(it.get("project") == pid for it in q):
            continue                      # posted, or the queue already knows it (queued, posting, failed)
        rv = review_state(pdir, name)
        if rv["status"] != "review_pending" or rv["superseded"]:
            continue                      # a person's verdict, or it must be rebuilt first
        out.append((float(b.get("at") or 0), pid, pdir, name))
    return [(pid, pdir, name) for _at, pid, pdir, name in sorted(out)]


def _auto_release_pass(apply=True, restore_limit=1):
    """Scheduler step after auto-append: a finished merged video whose file was
    cleared from the server (prune_exports) is fetched back from its Drive copy
    (at most `restore_limit` per pass, for disk). Approving it is left to the
    "auto approve" step (auto_approve.py, 5e509fc) on its next pass, so one set
    of rules (longer merge wins, paused series) decides what is queued. Videos
    still on disk are that step's alone. Paused and blocked series are left
    alone. Each outcome is logged once."""
    if not _auto_release_enabled():
        return []
    import channels as _ch
    _AUTO_RELEASE["last_run"] = time.time()
    reg = _channel_registry()
    paused = _paused_series_ids()
    out, restored = [], 0
    for pid, pdir, name in _auto_release_candidates():
        sid = _series_ident(pdir)[0]
        why = ""
        if sid in paused:
            why = "series paused by you"
        elif not reg.get("implicit") and _ch.blocked(reg, _series_ids_of(pdir)):
            why = "series is blocked from posting"
        if not why and os.path.isfile(os.path.join(pdir, "exports", name)):
            continue                      # on disk: the auto approve step decides it
        row = {"project": pid, "name": name, "action": "skip" if why else "restore", "why": why}
        out.append(row)
        if why or not apply:
            continue
        try:
            if restored >= restore_limit:
                row.update(action="wait", why="another video is being fetched back from Drive first")
                continue
            if _merge_room([pid]):
                row.update(action="wait", why=_merge_room([pid]))
                continue
            _restore_from_drive(pdir, name)
            restored += 1
            row["action"] = "restored"
            _ev("publish", f"{_pretty(pid)}: merged video fetched back from Drive; "
                           "the auto approve step queues it on its next pass", "ok")
        except Exception as e:  # noqa — logged once; the next pass tries again
            row.update(action="error", why=str(getattr(e, "detail", e))[:200])
            if _AUTO_RELEASE["seen"].get(pid) != row["why"]:
                _ev("publish", f"{_pretty(pid)}: couldn't fetch the merged video back from Drive — {row['why']}", "warn")
            _AUTO_RELEASE["seen"][pid] = row["why"]
    return out


@app.get("/api/auto-release")
def api_auto_release():
    """What the automatic approval would do now (dry run), and when it last ran."""
    return {"enabled": _auto_release_enabled(), "last_run": _AUTO_RELEASE["last_run"],
            "first_merge_min": _auto_first_merge_min(),
            "undo": "set AUTO_RELEASE=0 on Railway: pruned merged videos stay on Drive only; "
                    "AUTO_APPROVE_OFF=1 stops the approval itself",
            "videos": _auto_release_pass(apply=False) if _auto_release_enabled() else []}


def _auto_append_holds():
    """FL-1 test (owner, 2026-11-06): {series_id: N}. Chapters N and later of
    these series post as singles instead of joining the posted video.
    AUTO_APPEND_HOLD="series-id:N,series-id:N"; unset it to end the test."""
    out = {}
    for part in os.environ.get("AUTO_APPEND_HOLD", "").split(","):
        sid, _sep, n = part.strip().partition(":")
        try:
            out[sid.strip()] = int(n)
        except ValueError:
            continue
    return out


def _posted_names(pdir):
    out = {}
    for name, rec in (load_publishes(pdir) or {}).items():
        ok = [r for r in (rec or {}).get("results") or [] if r.get("status") == "published"]
        if ok:
            yt = next((r for r in ok if (r.get("network") or "youtube") == "youtube"), ok[0])
            out[name] = {"at": max((r.get("published_at") or 0) for r in ok) or rec.get("ended_at") or 0,
                         "video_id": _yt_id(yt.get("url")) or yt.get("platform_post_id")}
    return out


def _posted_spans():
    """{series_id: [(start, end, project)]} of every posted video, chapter or merge."""
    import ingest as _i
    out = {}
    try:
        pids = os.listdir(_i.PROJECTS)
    except OSError:
        return out
    for pid in pids:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        try:
            if not _posted_names(pdir):
                continue
            sid, _s, n, meta = _series_ident(pdir)
            if meta.get("kind") == "range":
                a_, e_ = int(meta["chapters_start"]), int(meta["chapters_end"])
            elif n is not None:
                a_ = e_ = int(n)
            else:
                continue
        except Exception:  # noqa — an unreadable folder is not a posted video
            continue
        if sid:
            out.setdefault(sid, []).append((a_, e_, pid))
    return out


def _posted_cover(pdir, spans=None):
    """The posted video that already holds this single chapter -> {project, start, end, why}
    or None. Owner, 2026-11-08: Fog Land 45 was rendered again after the 38-45 merge had
    posted; such a chapter is not rendered or shown for review unless asked (allow_posted)."""
    try:
        sid, _s, n, meta = _series_ident(pdir)
    except Exception:  # noqa
        return None
    if not sid or n is None or meta.get("kind") == "range":
        return None
    for a_, e_, pid in (spans if spans is not None else _posted_spans()).get(sid, []):
        if a_ <= int(n) <= e_:
            rng = f"{a_}" if a_ == e_ else f"{a_}-{e_}"
            return {"project": pid, "start": a_, "end": e_,
                    "why": f"{_pretty(os.path.basename(pdir.rstrip('/')))} is already in the posted video {rng}"}
    return None


def _auto_append_inputs():
    """{series_id: (posted, singles, pending)} for auto_append.decide."""
    import ingest as _i
    series = {}
    chapters = {}
    for pid in sorted(os.listdir(_i.PROJECTS)):
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        try:
            sid, _s, n, meta = _series_ident(pdir)
        except Exception:
            continue
        if not sid:
            continue
        posted, _singles, pending = series.setdefault(sid, ([], {}, []))
        pubs = _posted_names(pdir)
        if meta.get("kind") == "range":
            b = meta.get("build") or {}
            try:
                a_, e_ = int(meta["chapters_start"]), int(meta["chapters_end"])
            except (KeyError, TypeError, ValueError):
                continue
            if pubs:
                name, p = max(pubs.items(), key=lambda kv: kv[1]["at"])
                posted.append({"project": pid, "name": name, "start": a_, "end": e_, **p})
            elif b.get("status") == "done":
                ex = b.get("export") or ""
                q_active = any(it.get("project") == pid and it.get("status") in _pq.ACTIVE
                               for it in _pq.load(_i.PROJECTS).get("items", []))
                pending.append({"project": pid, "name": ex, "start": a_, "end": e_, "building": False,
                                "approved": q_active or (bool(ex) and review_state(pdir, ex)["status"] == "approved"),
                                "pieces": meta.get("merged_from") or []})
            elif b.get("status") != "error":
                pending.append({"project": pid, "start": a_, "end": e_, "building": True,
                                "approved": False, "pieces": []})
        elif n is not None:
            if pubs:
                name, p = max(pubs.items(), key=lambda kv: kv[1]["at"])
                posted.append({"project": pid, "name": name, "start": int(n), "end": int(n), **p})
            else:
                chapters[(sid, int(n))] = pdir
    # chapter details only where they can matter: after the series' last posted chapter
    for (sid, n), pdir in chapters.items():
        posted, singles, _p = series[sid]
        if posted and n <= max(int(p["end"]) for p in posted):
            continue
        name = _export_or_drive(pdir)
        rv = review_state(pdir, name) if name else {"status": None, "superseded": False}
        rec = (load_reviews(pdir).get(name) or {}) if name else {}
        singles[n] = {"project": os.path.basename(pdir), "name": name, "has_video": bool(name),
                      "status": rv["status"], "superseded": rv["superseded"],
                      "merged_into": rec.get("merged_into")}
    return series


def _expand_gone_merges(projects):
    """A posted merge whose file is gone (cleared before Drive archiving, no
    Drive copy) is replaced by the chapters it was built from, which have
    their own Drive copies (2026-11-05: Fated Villain 364-365 and Sword Hound
    185-186 couldn't be extended)."""
    def _has_video(pid):
        try:
            return bool(_export_or_drive(project_dir_for(pid)))
        except Exception:  # noqa — a piece whose folder is gone
            return False
    out = []
    for pid in projects:
        pdir = project_dir_for(pid)
        meta = _read_json(os.path.join(pdir, "project.json")) or {}
        pieces = [p.get("project") for p in meta.get("merged_from") or [] if p.get("project")]
        if meta.get("kind") == "range" and not _export_or_drive(pdir) and pieces \
                and all(_has_video(p) for p in pieces):
            out.extend(pieces)
        else:
            out.append(pid)
    return out


def _series_label(sid, pid):
    """The series' readable name for Logs (was 'ch.i (am-the-fated-villain)')."""
    if not pid:
        return sid
    try:
        m = _read_json(os.path.join(project_dir_for(pid), "project.json")) or {}
    except Exception:  # noqa
        m = {}
    return m.get("series") or sid


MERGE_HEADROOM_GB = float(os.environ.get("MERGE_HEADROOM_GB", "1.5"))


def _merge_room(projects):
    """Why an automatic merge can't start now, or "". 2026-11-23: two merges
    stitching at once took the disk from 9.4 to 0.9 GB free. One at a time,
    and only with room for the pieces fetched back from Drive, the stitched
    file and its working copy (seen: about 1.7x the pieces)."""
    if _RANGE_BUILDING:
        return "another merged video is being built"
    local = remote = 0
    for pid in projects:
        try:
            pdir = project_dir_for(pid)
            n = _export_or_drive(pdir)
            f = os.path.join(pdir, "exports", n) if n else ""
            if f and os.path.isfile(f):
                local += os.path.getsize(f)
            else:
                remote += int((((_drive.record(pdir) or {}).get("files") or {}).get("video") or {}).get("size") or 0)
        except Exception:  # noqa — an unreadable piece is the build's to report
            pass
    need = (1.7 * (local + remote) + remote) / 1e9 + MERGE_HEADROOM_GB
    free = shutil.disk_usage(_ingest_mod.PROJECTS).free / 1e9
    if free < need:
        return f"not enough free disk yet ({free:.1f} GB free, about {need:.1f} GB needed)"
    return ""


def _auto_append_pass(apply=True, limit=1):
    """Scheduler step + after every chapter export. Builds at most `limit`
    merges per pass; logs each series' decision once, when it changes."""
    import auto_append as _aa
    if not _auto_append_enabled():
        return []
    if not _AUTO_APPEND["lock"].acquire(blocking=False):
        return []
    try:
        _AUTO_APPEND["last_run"] = time.time()
        out, started = [], 0
        holds = _auto_append_holds()
        paused = _paused_series_ids()
        for sid, (posted, singles, pending) in sorted(_auto_append_inputs().items()):
            if sid in paused:                         # owner paused it: no new merges
                out.append({"action": "none", "why": "series paused by you", "series": sid})
                continue
            if sid in holds:                          # FL-1: these chapters post as singles
                singles = {n: x for n, x in singles.items() if n < holds[sid]}
            d = _aa.decide(posted, singles, pending, min_new=_auto_append_min(), mode=_auto_append_mode(),
                           skip=_autopilot.skipped_chapters(_ingest_mod.PROJECTS, sid),
                           first_min=_auto_first_merge_min())
            d["series"] = sid
            out.append(d)
            if not apply:
                continue
            key = (d["action"], d.get("why") or (d.get("start"), d.get("end")))
            if d["action"] == "wait" and _AUTO_APPEND["seen"].get(sid) != key:
                _ev("publish", f"{_series_label(sid, posted[-1]['project'] if posted else '')}: new chapters waiting for the next merge — {d['why']}", "info")
            if d["action"] == "build" and d.get("first") and started < limit:
                room = _merge_room(d["projects"])
                label = _series_label(sid, d["projects"][0])
                if room:
                    d = {**d, "action": "wait", "why": room}
                    out[-1] = d
                    key = ("wait", room)
                    if _AUTO_APPEND["seen"].get(sid) != key:
                        _ev("publish", f"{label}: first video {d['start']}-{d['end']} waits to be merged — {room}", "info")
                    _AUTO_APPEND["seen"][sid] = key
                    continue
                try:
                    r = api_range_build(RangeIn(projects=d["projects"]))
                    started += 1
                    d["started"] = r.get("project")
                    _ev("publish", f"{label}: nothing posted yet → building the first video "
                                   f"{d['start']}-{d['end']}", "ok")
                except Exception as e:  # noqa
                    d["error"] = str(getattr(e, "detail", e))[:200]
                    key = ("error", d["error"])
                    if _AUTO_APPEND["seen"].get(sid) != key:
                        _ev("publish", f"{label}: couldn't build the first video — {d['error']}", "warn")
                _AUTO_APPEND["seen"][sid] = key
                continue
            if d["action"] == "build" and not d.get("first") and started < limit:
                base = d["base"]
                room = _merge_room(d["projects"])
                if room:
                    d = {**d, "action": "wait", "why": room}
                    out[-1] = d
                    key = ("wait", room)
                    if _AUTO_APPEND["seen"].get(sid) != key:
                        _ev("publish", f"{_series_label(sid, base['project'])}: chapters {d['start']}-{d['end']} "
                                       f"wait to be merged — {room}", "info")
                    _AUTO_APPEND["seen"][sid] = key
                    continue
                try:
                    r = api_range_build(RangeIn(projects=_expand_gone_merges(d["projects"]), append={
                        "base_project": base["project"], "base_name": base["name"],
                        "video_id": base.get("video_id") or "", "retire": d["retire"],
                        "extends": d.get("extends") or []}))
                    started += 1
                    d["started"] = r.get("project")
                    how = "adding the new chapter(s) to" if d["start"] <= base["start"] else "next merge after"
                    what = "the waiting video" if "extends" in d else "the posted video"
                    _ev("publish", f"{_series_label(sid, base['project'])}: {how} {what} {base['start']}-"
                                   f"{base['end']} → building {d['start']}-{d['end']} for Needs review", "ok")
                except Exception as e:  # noqa — e.g. the posted video has no copy here or in Drive
                    d["error"] = str(getattr(e, "detail", e))[:200]
                    key = ("error", d["error"])
                    if _AUTO_APPEND["seen"].get(sid) != key:
                        _ev("publish", f"{_series_label(sid, d['base']['project'])}: couldn't add the new chapter(s) to the posted video — "
                                       f"{d['error']}", "warn")
            _AUTO_APPEND["seen"][sid] = key
        return out
    finally:
        _AUTO_APPEND["lock"].release()


@app.get("/api/auto-append")
def api_auto_append():
    """What auto-append would do right now, per series (dry run), and when it last ran."""
    plans = _auto_append_pass(apply=False) if _auto_append_enabled() else []
    for d in plans:
        if d.get("base"):
            d["base"] = {k: d["base"].get(k) for k in ("project", "name", "start", "end")}
    return {"enabled": _auto_append_enabled(), "last_run": _AUTO_APPEND["last_run"],
            "mode": _auto_append_mode(), "min_new": _auto_append_min(),
            "holds": _auto_append_holds(),
            "undo": "set AUTO_APPEND=0 on Railway to stop; Unmerge on a merged video puts its chapters back",
            "series": plans}


@app.get("/api/growth/analytics/status")
def api_growth_analytics_status():
    """F3: is the read-only YouTube Analytics grant set? No network, no writes."""
    import yt_analytics as _yta
    return _yta.status()


@app.get("/api/growth/analytics/video")
def api_growth_analytics_video(video_id: str, start: str, end: str, by_day: int = 0):
    """F3: one video's YouTube Analytics for start..end (Pacific dates, inclusive).
    Read-only: nothing is saved on the server."""
    import yt_analytics as _yta
    try:
        return _yta.video_report(video_id, start, end, by_day=bool(by_day))
    except _yta.InputError as e:
        raise HTTPException(400, str(e))
    except _yta.NotConfigured as e:
        raise HTTPException(503, str(e))
    except _yta.AnalyticsError as e:
        raise HTTPException(502, str(e))


_SCORECARD = {"at": 0.0, "value": None}


def _published_videos():
    """Every YouTube post on record: project, its link, newest chapter, and
    when it went (or is set to go) live. Reads files only."""
    import ingest as _i
    out = []
    for pid in sorted(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else []:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        try:
            _sid, series, n, meta = _series_ident(pdir)
        except Exception:  # noqa — one bad folder must not stop the report
            continue
        end = meta.get("chapters_end") if meta.get("kind") == "range" else n
        for name, rec in (load_publishes(pdir) or {}).items():
            for res in (rec or {}).get("results") or []:
                if res.get("status") != "published" or res.get("network") != "youtube":
                    continue
                at = (rec or {}).get("publish_at") or res.get("published_at") or 0
                if at and end is not None:
                    out.append({"project": pid, "label": f"{series} {meta.get('chapters_start')}-{end}"
                                if meta.get("kind") == "range" else f"{series} {end}",
                                "url": meta.get("url") or "", "chapter_end": _autopilot.norm_chapter(str(end)),
                                "live_at": float(at), "video_url": res.get("url")})
    return out


# ---------------------------------------------------------------- channels

@app.get("/api/channels")
def api_channels():
    """The channel registry with each channel's series, plus what stops it
    from working (invalid file, an API-key variable that is not set). Names of
    variables only — no secret is read or returned."""
    import channels as _ch
    import ingest as _i
    import watchlist as _wl
    try:
        reg = _channel_registry()
    except _ch.RegistryError as e:
        return {"ok": False, "problems": e.problems,
                "undo": f"fix {_ch.NAME} or restore {_ch.NAME}.prev in the projects folder"}
    ids = [x.get("id") for x in (_wl.load(_wl_root()).get("series") or [])]
    return {"ok": True, **_ch.summary(reg, ids), "missing_credentials": _ch.missing_credentials(reg),
            "applies_to": "default upload targets per series and the release calendar; voice and branding "
                          "are recorded but not applied yet"}


class ChannelsIn(BaseModel):
    registry: dict
    dry_run: bool = True


@app.put("/api/channels")
def api_channels_save(body: ChannelsIn):
    """Validate (dry_run, the default) or save the registry. Saving keeps the
    previous file as _channels.json.prev. Videos already approved, queued or
    posted keep their channels (packaging lock)."""
    import channels as _ch
    import ingest as _i
    bad = _ch.problems(body.registry)
    if bad:
        raise HTTPException(422, {"code": "invalid_registry", "message": "; ".join(bad)})
    if body.dry_run:
        return {"ok": True, "saved": False, **_ch.summary(body.registry)}
    out = _ch.save(_i.PROJECTS, body.registry)
    _ev("publish", f"channel registry saved: {len(out['channels'])} channel(s)", "ok")
    return {"ok": True, "saved": True, **_ch.summary(out),
            "undo": f"restore {_ch.NAME}.prev in the projects folder"}


# ------------------------------------------------------- release calendar

def _calendar_chapter_states():
    """{(watchlist series id, chapter): {produced, reviewed, scheduled,
    published}} from the files on disk. Reads only."""
    import ingest as _i
    import watchlist as _wl
    data = _wl.load(_wl_root())
    queue = {(it.get("project"), it.get("name")): it for it in _pq.load(_i.PROJECTS).get("items", [])
             if it.get("status") in _pq.ACTIVE}
    ledger_by_project = {e.get("project"): e for e in _autopilot.load(_i.PROJECTS)["ledger"].values() if e.get("project")}
    out, comps = {}, []
    for pid in sorted(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else []:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        try:
            _sid, _series, n, meta = _series_ident(pdir)
            ws = _wl.find_by_mirror(data, meta.get("url") or "")[0] if meta.get("url") else None
        except Exception:  # noqa — one unreadable folder must not empty the calendar
            continue
        if not ws:
            continue
        name = _latest_rendered_export(pdir)
        st = {"produced": {}, "reviewed": {}, "scheduled": {}, "published": {}}
        led = ledger_by_project.get(pid) or {}
        if name:
            stat = _export_stat(pdir, name)
            st["produced"] = {"at": stat["mtime"] if stat else None, "project": pid, "status": "done"}
            rv = (load_reviews(pdir).get(name) or {})
            if rv.get("status"):
                st["reviewed"] = {"status": rv["status"], "at": rv.get("reviewed_at")}
            q = queue.get((pid, name))
            if q:
                st["scheduled"] = {"at": q.get("publish_at") or q.get("slot_at"), "queued": True}
        elif led:
            st["produced"] = {"status": led.get("status"), "project": pid}
        for pname, rec in (load_publishes(pdir) or {}).items():
            for r in (rec or {}).get("results") or []:
                if r.get("status") == "published" and (r.get("network") or "youtube") == "youtube":
                    # live = when it is public: the scheduled time for a scheduled upload
                    at = r.get("public_at") or (rec or {}).get("publish_at") or r.get("published_at")
                    st["published"] = {"at": float(at) if at else None, "video": r.get("url"),
                                       "verified": bool(r.get("url")), "project": pid,
                                       "visibility": r.get("visibility") or "live"}
        if meta.get("kind") == "range":
            try:
                comps.append((ws["id"], int(meta["chapters_start"]), int(meta["chapters_end"]), pid, st))
            except (KeyError, TypeError, ValueError):
                pass
        elif n is not None:
            out[(ws["id"], _autopilot.norm_chapter(str(n)))] = st
    # a chapter inside a compilation takes the compilation's review / schedule / publication
    for wsid, a, b, pid, cst in comps:
        for ch in range(a, b + 1):
            st = out.setdefault((wsid, str(ch)), {"produced": {}, "reviewed": {}, "scheduled": {}, "published": {}})
            st["produced"] = {**st["produced"], "included_in": pid} if st["produced"] else {"included_in": pid, "at": cst["produced"].get("at")}
            for step in ("reviewed", "scheduled", "published"):
                cur, new = st.get(step) or {}, cst.get(step) or {}
                if new and (not cur.get("at") or (new.get("at") and new["at"] < cur["at"])):
                    st[step] = {**new, "via": pid}
    return data, out


@app.get("/api/release-calendar")
def api_release_calendar(days: int = 30):
    """Per chapter: source available -> detected -> made -> reviewed ->
    scheduled -> published, and whether the 24-48 h target was met. Rows whose
    source time is unknown are listed and not scored (release_calendar.py)."""
    import channels as _ch
    import release_calendar as _rcal
    data, states = _calendar_chapter_states()
    try:
        reg = _channel_registry()
        channel_of = lambda sid: (_ch.channel_for(reg, sid) or {}).get("id")
    except _ch.RegistryError:
        channel_of = None
    cal = _rcal.build(data.get("series") or [], lambda sid, ch: states.get((sid, _autopilot.norm_chapter(str(ch)))),
                      time.time(), channel_of=channel_of, since_days=max(1, min(int(days), 365)))
    cal["targets"] = {"releases_per_day": "3-4 across all channels", "hours_from_source": "24-48"}
    return cal


# ------------------------------------------------------- storage retention

class RetentionIn(BaseModel):
    categories: list[str] = []
    confirm: str = ""
    max_gb: float = 5.0


def _retention_queued():
    import ingest as _i
    return [(it.get("project"), it.get("name")) for it in _pq.load(_i.PROJECTS).get("items", [])
            if it.get("status") in _pq.ACTIVE]


@app.get("/api/storage/retention")
def api_storage_retention(detail: int = 0):
    """Dry run: what could be removed and, for everything kept, why
    (retention.py). Changes nothing."""
    import ingest as _i
    import retention as _ret
    p = _ret.plan(_i.PROJECTS, queued=_retention_queued())
    if not detail:
        p["kept"] = len(p["kept"])
        p["candidates"] = sorted(p["candidates"], key=lambda c: -c["bytes"])[:50]
    p["guard"] = {"enabled": os.environ.get("STORAGE_GUARD", "1") != "0", "low_disk_free_gb": LOW_DISK_FREE_GB,
                  "low_disk_work_days": LOW_DISK_WORK_DAYS,
                  "every_seconds": STORAGE_GUARD_SECONDS, "categories": list(GUARD_CATEGORIES),
                  "last": _STORAGE_GUARD["last"],
                  "undo": "set STORAGE_GUARD=0 on Railway; a binned item is restored from the Deleted tab until it is emptied"}
    return p


@app.post("/api/storage/retention/apply")
def api_storage_retention_apply(body: RetentionIn):
    """Clean the named categories. Everything is moved to the trash (undo:
    move it back); only category "trash" deletes, and needs confirm="purge".
    Refused while any job is running."""
    import ingest as _i
    import retention as _ret
    busy = [j for j in list(INGEST.values()) + list(JOBS.values()) if (j or {}).get("status") in ("running", "queued")]
    if busy:
        raise HTTPException(409, "work is in progress — clean up when nothing is being made, rendered or posted")
    try:
        out = _ret.apply(_i.PROJECTS, body.categories, confirm=body.confirm,
                         max_bytes=int(max(0.0, body.max_gb) * 1024 ** 3), queued=_retention_queued())
    except ValueError as e:
        raise HTTPException(400, str(e))
    _ev("storage", f"retention: {len(out['items'])} item(s), {out['freed_bytes'] / 1e9:.2f} GB "
                   f"({', '.join(out['categories'])}); {len(out['skipped'])} skipped", "ok")
    return out


@app.get("/api/scorecard")
def api_scorecard(fresh: int = 0):
    """Measured quality, corrections, cost and release timeliness, from stored
    records (scorecard.py). Read-only; kept for 5 minutes (fresh=1 recomputes)."""
    import ingest as _i
    import scorecard as _sc
    import watchlist as _wl
    if not fresh and _SCORECARD["value"] and time.time() - _SCORECARD["at"] < 300:
        return _SCORECARD["value"]
    data = _wl.load(_wl_root())
    find = lambda url: _wl.find_by_mirror(data, url)[0]
    st = _autopilot.load(_i.PROJECTS)
    val = _sc.build(_i.PROJECTS, _published_videos(), find, list(st["ledger"].values()),
                    _usage_index(), _autopilot.et_day()[:7])
    _SCORECARD.update(at=time.time(), value=val)
    return val


@app.get("/api/growth/snapshot")
def api_growth_snapshot(days: int = 14):
    """F-02 daily exports, read-only (no sync, no prune, no saves): series,
    the posting queue in order with planned slots, and YouTube posts in the
    last `days` days. Several other GETs write; this one only reads files."""
    import ingest as _i
    import series_pack as _spk
    now = time.time()
    rows, posted = {}, []
    for pid in sorted(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else []:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        try:
            sid, series, n, meta = _series_ident(pdir)
        except Exception:  # noqa — one bad folder must not stop the export
            continue
        rng = (f"{meta.get('chapters_start')}-{meta.get('chapters_end')}" if meta.get("kind") == "range"
               else (str(n) if n is not None else ""))
        end = meta.get("chapters_end") if meta.get("kind") == "range" else n
        r = rows.setdefault(sid, {"made_through": None, "posted_through": None})
        if (meta.get("build") or {}).get("status") == "done" or (meta.get("kind") != "range" and end is not None):
            r["made_through"] = max(x for x in (r["made_through"], end) if x is not None) if end is not None else r["made_through"]
        md_store = load_publish(pdir)
        for name, rec in (load_publishes(pdir) or {}).items():
            for res in (rec or {}).get("results") or []:
                if res.get("status") != "published" or res.get("network") != "youtube":
                    continue
                if end is not None:
                    r["posted_through"] = max(x for x in (r["posted_through"], end) if x is not None)
                at = (rec or {}).get("publish_at") or res.get("published_at") or 0
                if now - at > days * 86400:
                    continue
                m = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", res.get("url") or "")
                b = meta.get("build") or {}
                posted.append({"video_id": m.group(1) if m else "", "url": res.get("url"), "series_id": sid,
                               "series": series, "range": rng,
                               "kind": "merge" if meta.get("kind") == "range" and (meta.get("chapters_start") != meta.get("chapters_end")) else "single",
                               "published_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) if at else "",
                               "title": (md_store.get(name) or {}).get("title") or "", "project": pid, "name": name,
                               "duration_s": b.get("duration") or meta.get("duration")})
    import watchlist as _wlm
    view = (_wlm.load(_wl_root()) or {}).get("series") or []    # raw file: _wl_view backfills project.json
    series_out = []
    for sx in view:
        ms = sx.get("mirrors") or []
        key = sx.get("preferred_mirror") or next((x.get("series_key") for x in ms if x.get("status") == "ok"), None)
        m = next((x for x in ms if x.get("series_key") == key), None) or {}
        chs = [c for c in m.get("chapters") or []]
        latest = max((float(c) for c in chs if re.fullmatch(r"\d+(\.\d+)?", str(c))), default=None)
        # A project's series id is not always the watchlist's ("…-s-…" vs "…s-…",
        # WEBTOON's "-5988"): seven series exported no hook and no made/posted
        # chapter for that reason (found 2026-11-14).
        same = [k for k in rows if _ssp.norm(k) == _ssp.norm(sx["id"])]
        packs = [pk for pk in (_spk.load(_yt_root(), k) for k in dict.fromkeys([sx["id"]] + same)) if pk]
        pack = next((pk for pk in packs if (pk.get("title_lock") or {}).get("approved_by_user")), None) or \
            (packs[0] if packs else {})
        lock = pack.get("title_lock") or {}
        mine = {"made_through": max((rows[k]["made_through"] for k in same if rows[k]["made_through"] is not None), default=None),
                "posted_through": max((rows[k]["posted_through"] for k in same if rows[k]["posted_through"] is not None), default=None)}
        sp = _ssp.get(_i.PROJECTS, sx["id"]) or {}
        series_out.append({"search_title": sp.get("search_title") or "", "aka_names": sp.get("aka_names") or [],
                           "hook": sp.get("hook") or "", "hook_status": sp.get("hook_status") or "",
                           "evidence": sp.get("evidence") or "", "characters": sp.get("characters") or [],
                           "pack_hashtags": sp.get("hashtags") or [], "hook_b": sp.get("hook_b") or "",
                           "hook_c": sp.get("hook_c") or "",
                           "series_id": sx["id"], "title": sx.get("title"), "tier": sx.get("tier"),
                           "production_source": key, "latest_source_chapter": latest,
                           "latest_source_date": ((m.get("release_dates") or {}).get(str(int(latest)) if latest is not None else "") or [None])[0],
                           "made_through": mine.get("made_through"), "posted_through": mine.get("posted_through"),
                           "hook_locked": bool(lock.get("approved_by_user")), "hook_text": lock.get("series_hook") or "",
                           "hook_mechanic": lock.get("hook_mechanic") or "", "playlist_id": pack.get("playlist_id") or ""})
    q = _pq.load(_i.PROJECTS)
    sched = _studio.load().get("schedule") or {}
    try:
        plan = _pq.planned(sched, q, now, _targets_of, pins=_gate_display()[0])
    except Exception:  # noqa
        plan = {}
    queue, pos = [], 0
    for x in q["items"]:
        if x["status"] not in _pq.ACTIVE:
            continue
        pos += 1
        try:
            pdir = project_dir_for(x["project"])
            md = {**publish_defaults(pdir), **(load_publish(pdir).get(x["name"]) or {})}
            sid, series, n, meta = _series_ident(pdir)
        except Exception:  # noqa
            md, sid, series, n, meta = {}, "", "", None, {}
        desc = (md.get("description") or "").strip().splitlines()
        queue.append({"position": pos, "status": x["status"], "project": x["project"], "name": x["name"],
                      "series": series, "range": (f"{meta.get('chapters_start')}-{meta.get('chapters_end')}" if meta.get("kind") == "range" else str(n or "")),
                      "title": md.get("title") or "", "description_first_2_lines": "\n".join(desc[:2]),
                      "tags": md.get("tags") or [], "hashtags": md.get("hashtags") or re.findall(r"#\w+", md.get("description") or ""),
                      "thumbnail_text": md.get("thumbnail_text") or "",
                      "planned_slot": (plan.get(x["id"]) or {}).get("label") or "",
                      "planned_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(plan[x["id"]]["at"])) if x["id"] in plan else ""})
    # Owner, 2026-11-07: Video-review videos go in the exports (FLAMINGO_PENDING) so they reach the sheet
    pending = []
    for pid, p in sorted(_pending_exports().items()):
        try:
            pdir = project_dir_for(pid)
            md = {**publish_defaults(pdir), **(load_publish(pdir).get(p["name"]) or {})}
            sid, series, n, meta = _series_ident(pdir)
        except Exception:  # noqa
            md, sid, series, n, meta = {}, "", "", None, {}
        desc = (md.get("description") or "").strip().splitlines()
        b = meta.get("build") or {}
        pending.append({"project": pid, "name": p["name"], "series_id": sid, "series": series,
                        "range": (f"{meta.get('chapters_start')}-{meta.get('chapters_end')}" if meta.get("kind") == "range" else str(n or "")),
                        "review_status": p["review_status"], "title": md.get("title") or "",
                        "description_first_2_lines": "\n".join(desc[:2]),
                        "hashtags": md.get("hashtags") or re.findall(r"#\w+", md.get("description") or ""),
                        "duration_s": b.get("duration") or meta.get("duration") or "",
                        "exported_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p["mtime"]))})
    return {"generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "read_only": True,
            "series": series_out, "queue": queue, "pending": pending,
            "posted": sorted(posted, key=lambda r: r["published_at_utc"], reverse=True)}


# ---------------------------------------------- series search pack (series_search.py)
# Owner, 2026-11-14: the title uses the name people search, the other names go
# in "Also known as", one locked hook per series, exactly three hashtags.
import series_search as _ssp


def _search_label(pdir):
    sid, _series, n, meta = _series_ident(pdir)
    if meta.get("kind") == "range":
        return sid, f"{meta.get('chapters_start')}-{meta.get('chapters_end')}"
    return sid, str(n if n is not None else (meta.get("chapter") or "")).strip()


def _apply_search_pack(pdir, name, actor="auto", why="series search pack"):
    """Apply the series' search pack to one video's details. -> {changed,
    problems} or None when the series has no pack. A posted video is never
    touched; an approved or queued one changes only for actor="owner"."""
    import ingest as _i
    sid, label = _search_label(pdir)
    rec = _ssp.get(_i.PROJECTS, sid)
    if not rec or not label or _went_out(pdir, name):
        return None
    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    new, changed, probs = _ssp.apply(md, rec, label)
    new["description"] = (new.get("description") or "")[:YT_DESC_MAX]
    if changed:
        store[name] = new
        save_publish(pdir, store, actor=actor, why=why)
    ab, ab_probs = _ssp.ab_titles(rec, label)
    return {"changed": changed, "problems": probs, "title": new.get("title"), "ab_titles": ab, "ab_problems": ab_probs}


def _ab_test_note(pdir, name):
    """Title A/B test (owner, HOOKS_FINAL_20261115_v2): the studio uploads with
    title A; YouTube runs the test, set in YouTube Studio > the video > Test &
    compare (no API or Upload-Post option). -> the note, or None."""
    import ingest as _i
    sid, label = _search_label(pdir)
    rec = _ssp.get(_i.PROJECTS, sid)
    ab, probs = _ssp.ab_titles(rec, label) if rec else (None, [])
    if ab:
        return (f"title A/B test: in YouTube Studio open the video > Test & compare > Title, "
                f"A = \"{ab['a']}\", B = \"{ab['b']}\"")
    if probs:
        return "title A/B test can't be set up — " + "; ".join(probs)
    try:
        p = _abtest_plan(pdir, name)
        if p.get("type") == "thumbnail":
            return (f"thumbnail A/B test: {len(p['thumbnails'])} more thumbnail(s) ready for YouTube Studio > "
                    f"Test & compare (GET /api/abtest/queue)")
    except Exception:  # noqa — a reminder must never stop a post
        pass
    return None


# ---- YouTube A/B tests (owner, 2026-11-15: every video going out gets one; see abtest.py)
import abtest as _abt


def _abtest_plan(pdir, name, title=""):
    """The Test & compare set-up for one video: title test when the series has
    title B, else thumbnail test with the video's two most different concepts."""
    import ingest as _i
    import thumbnail_studio as tstudio
    from urllib.parse import urlencode
    sid, label = _search_label(pdir)
    rec = _ssp.get(_i.PROJECTS, sid) if sid else None
    cur = title or (load_publish(pdir).get(name) or {}).get("title") or ""
    b, c_title, probs = None, None, []
    if rec and rec.get("hook_b") and label:
        b, why = _ssp.title_for(rec, label, hook=rec["hook_b"])
        if why:
            probs.append("title B: " + why)
        if rec.get("hook_c"):
            c_title, why = _ssp.title_for(rec, label, hook=rec["hook_c"])
            if why:
                probs.append("title C: " + why)
    cs = _abt.thumb_variants(tstudio.get_concepts(pdir, name))
    p = _abt.plan(cur, b, [c["id"] for c in cs], probs, title_c=c_title)
    proj = os.path.basename(pdir.rstrip("/"))
    p["thumbnail_urls"] = {"A": "/thumbnail?" + urlencode({"project": proj, "name": name})}
    p["thumbnail_designs"] = {"A": "the thumbnail it went out with"}
    for i, c in enumerate(c for c in cs if c["id"] in p["thumbnails"]):
        k = "BC"[i]
        p["thumbnail_urls"][k] = "/thumbconcept?" + urlencode({"project": proj, "name": name, "concept_id": c["id"]})
        p["thumbnail_designs"][k] = c.get("name") or c.get("composition") or ""
    # The series' own A/B set (owner, 2026-11-19) replaces the concepts: its
    # pictures with this video's chapter badge, paired with titles A/B/C.
    import series_master as _sm
    st = _sm.ab_set(_i.PROJECTS, _series_ab_sid(pdir)) if _sm.enabled() else None
    if st and label and len(st["variants"]) >= 2:
        vs = [v for v in _sm.AB_VARIANTS if v in st["variants"]]
        p["thumbnails"] = vs
        p["thumbnail_urls"] = {v: "/seriesab?" + urlencode({"project": proj, "name": name, "variant": v}) for v in vs}
        p["thumbnail_designs"] = {v: "the series' A/B picture " + v + (f" (option {st['options'].get(v)})"
                                                                       if st["options"].get(v) else "") + f" + CH {label}"
                                  for v in vs}
        p["type"] = "both" if len(p["titles"]) >= 2 else "thumbnail"
        p["why"] = ("title and thumbnail pairs: the series' A/B pictures with titles A/B/C" if p["type"] == "both"
                    else "the series' A/B pictures (no title B on the series record)")
    return p


class SeriesAbWinnerIn(BaseModel):
    variant: str = ""


class SeriesAbApplyIn(BaseModel):
    apply: bool = False
    replace_hand: bool = False        # also replace thumbnails uploaded by hand


@app.get("/api/series/ab_thumbs")
def api_series_ab_thumbs():
    """Every series' A/B thumbnail set: which pictures it has, the recorded
    winner, what a new video of the series will carry, how to undo."""
    import ingest as _i
    import series_master as _sm
    root, out = os.path.join(_i.PROJECTS, _sm.AB_DIR), []
    for sid in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        st = _sm.ab_set(_i.PROJECTS, sid)
        if st:
            out.append({"series_id": sid, "variants": sorted(st["variants"]), "options": st["options"],
                        "winner": st["winner"], "carries": st["winner"] or "A", "source": st["source"],
                        "updated_at": st["updated_at"],
                        "pictures": {v: f"/seriesab?series={sid}&variant={v}" for v in sorted(st["variants"])}})
    return {"enabled": _sm.enabled(), "series": out,
            "what_happens": "a video of a series with a set carries its winner (else A) with the chapter badge; "
                            "Test & compare gets A, B and C with the same badge",
            "undo": "SERIES_MASTER_OFF=1 turns it off; a thumbnail uploaded by hand for a video is not replaced"}


@app.post("/api/series/ab_thumbs/apply")
def api_series_ab_apply(body: SeriesAbApplyIn):
    """Give every video that has not gone out the A/B picture of its series
    (dry run unless apply). A thumbnail uploaded by hand is kept unless replace_hand."""
    import ingest as _i
    import series_master as _sm
    import thumbnail as _tb
    rows = []
    for pid in sorted(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else []:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(os.path.join(pdir, "exports")):
            continue
        try:
            name = latest_export(pid)[0]
            if not name or _went_out(pdir, name) or review_state(pdir, name)["status"] == "merged":
                continue
            sid = _series_ab_sid(pdir)
            if not sid or not _sm.ab_set(_i.PROJECTS, sid):
                continue
            row = {"project": pid, "name": name, "series_id": sid,
                   "kept": (_tb.get(pdir, name) or {}).get("source") == "upload" and not body.replace_hand}
            if body.apply and not row["kept"]:
                row["variant"] = _series_ab_apply(pdir, name, actor="owner" if body.replace_hand else "auto")
            rows.append(row)
        except Exception as e:  # noqa — one video must not stop the rest
            rows.append({"project": pid, "error": str(e)[:160]})
    return {"applied": bool(body.apply), "videos": rows}


@app.post("/api/series/ab_thumbs/{series_id}/winner")
def api_series_ab_winner(series_id: str, body: SeriesAbWinnerIn):
    import ingest as _i
    import series_master as _sm
    try:
        st = _sm.ab_winner(_i.PROJECTS, series_id, body.variant.strip().upper())
    except ValueError as e:
        raise HTTPException(400, str(e))
    _ev("publish", f"A/B thumbnails {series_id}: winner " + (st["winner"] or "cleared (new videos carry A)"), "ok")
    return {"ok": True, "series_id": st["series_id"], "winner": st["winner"]}


@app.post("/api/series/ab_thumbs/{series_id}/{variant}")
async def api_series_ab_upload(series_id: str, variant: str, request: Request, option: str = "", source: str = ""):
    """One picture of a series' A/B set: raw image bytes, 16:9, no text on it."""
    import ingest as _i
    import series_master as _sm
    data = await request.body()
    try:
        st = _sm.ab_save(_i.PROJECTS, series_id, variant.strip().upper(), data, option=option[:40], source=source[:120])
    except ValueError as e:
        raise HTTPException(422, str(e))
    _ev("publish", f"A/B thumbnails {st['series_id']}: picture {variant.upper()} stored"
                   + (f" (option {option})" if option else ""), "ok")
    return {"ok": True, "series_id": st["series_id"], "variants": sorted(st["variants"]), "options": st["options"]}


@app.get("/seriesab")
def seriesab(series: str = "", variant: str = "A", label: str = "", project: str = "", name: str = ""):
    """A picture of a series' A/B set: bare (series=), or with a video's chapter
    badge (project= and name=, or series= and label=). Preview only."""
    import ingest as _i
    import series_master as _sm
    import tempfile as _tf
    if project:
        pdir = project_dir_for(project)
        series, label = _series_ab_sid(pdir), _search_label(pdir)[1]
    st = _sm.ab_set(_i.PROJECTS, series)
    v = (variant or "A").strip().upper()
    if not st or v not in st["variants"]:
        raise HTTPException(404, "no such A/B picture")
    if not label:
        return FileResponse(st["variants"][v], headers={"Cache-Control": "no-store"})
    out = os.path.join(_tf.gettempdir(), f"seriesab_{st['series_id']}_{v}_{re.sub(r'[^0-9A-Za-z-]', '_', str(label))}.jpg")
    try:
        _sm.ab_thumbnail(_i.PROJECTS, series, label, out, variant=v)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return FileResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/abtest/queue")
def api_abtest_queue(days: int = 14):
    """Posted YouTube videos (last `days` days, scheduled ones included) and
    their A/B test: `todo` = no test recorded yet, with the plan to set up;
    `have` = the ledger entry. The agent or a person sets the test up in
    YouTube Studio, then records it with POST /api/abtest/mark."""
    import ingest as _i
    now, todo, have = time.time(), [], []
    ledger = _abt.load(_i.PROJECTS)
    for pid in sorted(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else []:
        pdir = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(pdir):
            continue
        md_store = load_publish(pdir)
        for name, rec in (load_publishes(pdir) or {}).items():
            for res in (rec or {}).get("results") or []:
                if res.get("status") != "published" or res.get("network") != "youtube":
                    continue
                at = (rec or {}).get("publish_at") or res.get("published_at") or 0
                if at and now - at > days * 86400:
                    continue
                vid = _yt_id(res.get("url")) or ""
                if not vid:
                    continue
                row = {"video_id": vid, "url": res.get("url"), "project": pid, "name": name,
                       "title": (md_store.get(name) or {}).get("title") or "",
                       "publish_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) if at else ""}
                if vid in ledger:
                    have.append({**row, "test": ledger[vid]})
                    continue
                try:
                    row["plan"] = _abtest_plan(pdir, name, row["title"])
                except Exception as e:  # noqa — one video must not hide the rest
                    row["plan"] = {"type": None, "why": f"plan failed: {str(e)[:160]}"}
                todo.append(row)
    todo.sort(key=lambda r: r["publish_at_utc"])
    return {"days": days, "todo": todo, "have": have}


class AbMarkIn(BaseModel):
    video_id: str
    status: str                       # running | done | not_available | failed | skipped
    project: str = ""
    name: str = ""
    test_type: str = ""               # title | thumbnail | both
    variants: list = []               # what was entered in Test & compare
    note: str = ""
    by: str = "agent"


@app.post("/api/abtest/mark")
def api_abtest_mark(body: AbMarkIn):
    """Record a video's YouTube A/B test (set up, finished, not possible)."""
    import ingest as _i
    try:
        e = _abt.mark(_i.PROJECTS, body.video_id, body.status, actor=body.by[:40],
                      project=body.project or None, name=body.name or None, test_type=body.test_type or None,
                      variants=body.variants or None, note=body.note[:500] or None)
    except ValueError as err:
        raise HTTPException(400, str(err))
    _ev("publish", f"A/B test {body.video_id}: {body.status}"
                   + (f" ({body.test_type})" if body.test_type else "") + (f" — {body.note[:160]}" if body.note else ""),
        "ok" if body.status in ("running", "done") else "warn")
    return {"ok": True, "video_id": body.video_id, "test": e}


class SearchPackIn(BaseModel):
    records: list[dict]
    source: str = ""


class SearchPackApplyIn(BaseModel):
    exports: list[list[str]]            # [[project, export name], …] — exactly these
    apply: bool = False


@app.get("/api/series/search_pack")
def api_series_search_pack():
    """Read-only: every series' search name, locked hook, other names, characters and hashtags."""
    import ingest as _i
    d = _ssp.load(_i.PROJECTS)
    return {"series": sorted(d.get("series", {}).values(), key=lambda r: r.get("series_id") or ""),
            "how": "new merged videos get it when they are built; a video already waiting changes only "
                   "through POST /api/series/search_pack/apply; posted videos are never changed"}


@app.post("/api/series/search_pack")
def api_series_search_pack_save(body: SearchPackIn):
    """Save search-pack records (all or none). Changes no video by itself.
    Undo: save the earlier record again (the previous file is kept as .bak)."""
    import ingest as _i
    try:
        ids = _ssp.upsert(_i.PROJECTS, body.records, source=body.source)
    except _ssp.PackError as e:
        raise HTTPException(400, str(e))
    _ev("settings", f"series search pack saved for {len(ids)} series" + (f" ({body.source})" if body.source else ""), "ok")
    return {"ok": True, "saved": ids}


@app.post("/api/series/search_pack/apply")
def api_series_search_pack_apply(body: SearchPackApplyIn):
    """The pack on videos that have not posted — exactly the ones listed.
    apply=false: what would change. apply=true: saved as the owner's edit
    (the only way an approved or queued video's details change). A posted
    video is refused. Undo: the video's packaging history has the old text."""
    import ingest as _i
    out = []
    for pair in body.exports or []:
        if not (isinstance(pair, list) and len(pair) == 2):
            raise HTTPException(400, "each entry is [project, export name]")
        pid, name = str(pair[0]), os.path.basename(str(pair[1]))
        pdir = project_dir_for(pid)
        row = {"project": pid, "name": name}
        if _went_out(pdir, name):
            out.append({**row, "refused": "already posted — posted videos are never changed"})
            continue
        sid, label = _search_label(pdir)
        rec = _ssp.get(_i.PROJECTS, sid)
        if not rec:
            out.append({**row, "refused": f"no search pack saved for series '{sid}'"})
            continue
        md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
        new, changed, probs = _ssp.apply(md, rec, label)
        ab, ab_probs = _ssp.ab_titles(rec, label)
        row.update(changed=changed, problems=probs,
                   before={k: md.get(k) for k in changed}, after={k: new.get(k) for k in changed})
        if ab or ab_probs:
            row.update(ab_titles=ab, ab_problems=ab_probs)
        if body.apply and changed:
            _apply_search_pack(pdir, name, actor="owner", why="series search pack applied to this video")
            row["applied"] = True
        out.append(row)
    if body.apply:
        _ev("publish", f"series search pack applied to {sum(1 for r in out if r.get('applied'))} chosen video(s)", "ok")
    return {"ok": True, "applied": bool(body.apply), "videos": out}


def _apply_prior_seo(rdir, name, ap, marks, a, b):
    """Title, tags and thumbnail from the posted video this merge extends —
    as they are on YouTube now (the owner edits there), else as saved here —
    plus chapter timestamps in the posted style. Saved like an owner edit
    (the build's `_auto` record is left alone) so the 10-minute prep pass
    keeps it."""
    import auto_append as _aa
    import yt_api
    bdir = project_dir_for(ap["base_project"])
    bname = ap["base_name"]
    saved = load_publish(bdir).get(bname) or {}
    live = {}
    if ap.get("video_id") and yt_api.configured():
        try:
            live = yt_api.Client().video_snippet(ap["video_id"])
        except Exception as e:  # noqa
            _ev("publish", f"{_pretty(ap['base_project'])}: YouTube lookup failed, using the saved title — {e}", "warn")
    bmeta = _read_json(os.path.join(bdir, "project.json")) or {}
    if bmeta.get("kind") == "range":
        plabel = f"{bmeta.get('chapters_start')}-{bmeta.get('chapters_end')}"
    else:
        plabel = str(_series_ident(bdir)[2] or "")
    store = load_publish(rdir)
    md = {**publish_defaults(rdir), **(store.get(name) or {})}
    title = live.get("title") or saved.get("title") or ""
    if title:
        md["title"] = _aa.relabel_title(title, a, b, YT_TITLE_MAX)
    md["tags"] = _aa.merge_tags(md.get("tags"), live.get("tags") or saved.get("tags") or [], a, b, plabel)
    md["description"] = _aa.with_timestamps(md.get("description"), marks)[:YT_DESC_MAX]
    md["prior_seo_from"] = {"project": ap["base_project"], "name": bname,
                            "source": "youtube" if live.get("title") else "studio", "at": time.time()}
    store[name] = md
    save_publish(rdir, store)
    _prior_thumbnail(rdir, name, bdir, bname, live.get("thumbnail") or "", a, b)


def _posted_badge(im):
    """The badge a posted thumbnail carries at the badge origin, read along its
    flat top and left padding (no text there): (colour, right, bottom), or None
    when no flat badge-sized patch sits there."""
    import thumbnail_studio as _ts
    rgb = im.convert("RGB")
    x0, y0 = _ts.BADGE["origin"]
    px, py = x0 + 6, y0 + 6
    c = rgb.getpixel((px, py))

    def near(p):
        return max(abs(int(u) - int(v)) for u, v in zip(p, c)) <= 40
    x = px
    while x + 1 < rgb.width and near(rgb.getpixel((x + 1, py))):
        x += 1
    y = py
    while y + 1 < rgb.height and near(rgb.getpixel((px, y + 1))):
        y += 1
    w, h = x - x0, y - y0
    if not (60 <= w <= rgb.width * 0.5 and 30 <= h <= rgb.height * 0.3):
        return None
    return tuple(int(v) for v in c), x, y


def _covering_cap(label, right, bottom):
    """The smallest badge cap height whose box reaches (right, bottom)."""
    import thumbnail_studio as _ts
    bd = _ts.BADGE
    x0, y0 = bd["origin"]
    for cap in range(bd["cap"], 161):
        pad = max(1.0, cap / float(bd["cap"]))
        bw = int(_ts.font_for_cap(cap).getlength(label)) + int(2 * bd["pad_x"] * pad)
        bh = cap + int(2 * bd["pad_y"] * pad)
        if x0 + bw >= right + 1 and y0 + bh >= bottom + 1:
            return cap
    return 160


def _prior_thumbnail(rdir, name, bdir, bname, url, a, b):
    """The posted video's thumbnail art with a new 'CH a-b' badge drawn over
    its old one, in the same colour."""
    import io
    import urllib.request
    import certifi
    import ssl
    from PIL import Image, ImageStat
    import thumbnail as _tb
    import thumbnail_studio as _ts
    data = None
    src = _tb.path_for(bdir, bname)
    if src and os.path.exists(src):
        with open(src, "rb") as f:
            data = f.read()
    elif url.startswith("https://i.ytimg.com/"):
        ctx = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(url, timeout=30, context=ctx) as r:
            data = r.read()
    if not data:
        _ev("publish", f"{_pretty(os.path.basename(rdir))}: the posted video's thumbnail wasn't found — "
                       "the generated one is kept; check it in 🖼 Thumbnails", "warn")
        return False
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    if im.size != (_ts.W, _ts.H):
        im = im.resize((_ts.W, _ts.H))
    label = f"CH {a}-{b}"
    found = _posted_badge(im)
    if found:
        # 2026-11-19: the new badge was always drawn at the standard size, so a
        # posted thumbnail with a bigger badge kept its old numbers showing
        # around the new one (FV 361-369 showed "367", Bountiful 85-92 "91"),
        # and the colour sample sat on the old "CH" text, so every re-badge
        # changed colour. Now: the old badge's own colour, at a size that covers it.
        colour, right, bottom = found
        _ts.draw_badge(im, label, colour, cap=_covering_cap(label, right, bottom), keep_colour=True)
    else:
        st = ImageStat.Stat(im.convert("RGB").crop((36, 36, 60, 60)))
        _ts.draw_badge(im, label, tuple(int(v) for v in st.mean), keep_colour=False)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=92)
    _tb.save(rdir, name, buf.getvalue(), source="auto")
    return True


@app.post("/api/seo/apply")
def api_seo_apply(body: SeoApplyIn):
    """Copy ONE suggestion into the real publish metadata.

    The publish record stays the source of truth: this is the only path by
    which a suggestion reaches it. It runs on a click, or from
    _prepare_publish for fields still at their automatic default (2026-10-05).
    """
    import seo as _seo
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name or "")
    rec = _seo.get(pdir, name) or _seo.get(pdir, DRAFT)
    if not rec:
        raise HTTPException(404, "no SEO suggestions for that export yet")

    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    field = (body.field or "").strip()

    if field == "title":
        md.pop("seo_v2", None)          # a free-form title is no longer the spec-10 package
        val = body.value or ""
        if not val:
            rec_titles = [t["text"] for t in rec.get("titles", []) if t.get("recommended")]
            val = rec_titles[0] if rec_titles else ""
        if not val:
            raise HTTPException(400, "no title to apply")
        md["title"] = str(val)[:YT_TITLE_MAX]
    elif field == "description":
        # Spec 06 B2: the fixed block order (hook line, this chapter's summary,
        # arcs, links, series info with every alias, footer, hashtags).
        text, summ = _description_from_blocks(pdir, md, rec, body.variant or "")
        md["description"] = text[:YT_DESC_MAX]
        md["summary_block"] = summ
        md["summary_at"] = time.time()
    elif field == "tags":
        # Spec 06 B4: every alias of the series rides in the tags (500-char cap).
        import series_pack as _sp
        md["tags"] = _sp.tags_with_aliases(list(rec.get("tags") or []),
                                           (_series_pack(pdir) or {}).get("aliases") or [])
    elif field == "hashtags":
        # Hashtags live in the description on YouTube; keep them out of tags.
        text = md.get("description") or ""
        tags = rec.get("hashtags") or []
        keep = "\n".join(l for l in text.splitlines()
                          if not l.strip().startswith("#"))
        md["description"] = (keep.rstrip() + "\n\n" + " ".join(tags)).strip()[:YT_DESC_MAX]
    else:
        raise HTTPException(400, "unknown field %r" % field)

    store[name] = md
    save_publish(pdir, store, actor=getattr(_SEO_ACTOR, "who", "owner"),
                 why="SEO suggestions applied to this video" if getattr(_SEO_ACTOR, "who", "owner") == "owner"
                 else "automatic SEO fill-in")
    applied = dict(rec.get("applied") or {})
    applied[field] = {"at": time.time(),
                      "value": md.get("title") if field == "title" else True}
    all_recs = _seo.load_all(pdir)
    if name in all_recs:
        all_recs[name]["applied"] = applied
        _seo.save_all(pdir, all_recs)
    return {"ok": True, "field": field,
            "metadata": md, "problems": validate_publish(md, pdir, name)}


# ====================================================================
#  Custom thumbnails for an export
#  Stored and served here, and sent with the Upload-Post publish as the
#  "thumbnail" file field. See thumbnail.py.
# ====================================================================
@app.post("/api/thumbnail")
async def thumbnail_upload(request: Request, project: str = "", name: str = ""):
    """Raw image bytes in the body.

    Raw rather than multipart on purpose: multipart would pull in
    python-multipart for one endpoint, and the browser can post the file's
    bytes directly just as easily.
    """
    import thumbnail as _tb
    if not name:
        raise HTTPException(400, "which export is this thumbnail for?")
    pdir = project_dir_for(project)
    data = await request.body()
    try:
        _before = _thumb_sha(pdir, name)
        rec = _tb.save(pdir, name, data)
        _thumbnail_changed(pdir, name, _before, "owner", "thumbnail uploaded by hand")
    except _tb.ThumbnailError as e:
        # 422, not 500: the upload was understood and refused for a stated
        # reason the operator can act on.
        raise HTTPException(422, str(e))
    return {"ok": True, "thumbnail": rec, "note": _tb.publish_note(True)}


@app.post("/api/export/restore")
async def export_restore(request: Request, project: str = "", name: str = "",
                         series_id: str = "", chapter: int = 0, video_id: str = ""):
    """Put a POSTED video's file back (owner, 2026-11-04: old merged videos had
    been cleared from Railway before Drive archiving existed; they're pulled
    back from YouTube via Scrapper and re-encoded to the studio's settings so a
    new merge can extend them). Raw mp4 bytes in the body, streamed to disk.
    Refused for an unposted project, an existing file or a non-video.

    A posted single chapter whose folder was purged from Deleted (e.g. Murim
    45, Mount Hua 180) has no project to restore into: with series_id +
    chapter + video_id (its YouTube id) and no project, a one-chapter posted
    project <series>_ch<N>-<N> is created for it first."""
    import subprocess
    import ingest as _ing
    import range_compile as _rc
    name = os.path.basename(name or "")
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+\.mp4", name):
        raise HTTPException(400, "name must be a plain .mp4 file name")
    created = None
    if not project and series_id:
        if not re.fullmatch(r"[A-Za-z0-9_\-]{11}", video_id or "") or chapter <= 0:
            raise HTTPException(400, "a new posted chapter needs chapter and its 11-character YouTube video_id")
        known = None
        for pid in os.listdir(_ing.PROJECTS):
            m = _read_json(os.path.join(_ing.PROJECTS, pid, "project.json")) or {}
            if m.get("series_id") == series_id and m.get("series"):
                known = m["series"]
                break
        if not known:
            raise HTTPException(404, f"no series {series_id} in the studio")
        project = _rc.project_id(series_id, chapter, chapter)
        if os.path.exists(os.path.join(_ing.PROJECTS, project)):
            raise HTTPException(409, f"{project} already exists")
        created = (series_id, known, chapter, video_id)
    pdir = project_dir_for(project) if not created else os.path.join(_ing.PROJECTS, project)
    if not created and not _posted_names(pdir):
        raise HTTPException(409, "only a posted video's file can be put back this way")
    dest = os.path.join(pdir, "exports", name)
    if os.path.exists(dest):
        raise HTTPException(409, f"{name} already exists")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part.mp4"
    size, cap = 0, 6 * 1024 ** 3
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > cap:
                    raise HTTPException(413, "file is larger than 6 GB")
                f.write(chunk)
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name,width,height", "-of", "json", tmp],
                           capture_output=True, text=True, timeout=120)
        st = ((json.loads(p.stdout or "{}").get("streams")) or [{}])[0]
        if st.get("codec_name") != "h264":
            raise HTTPException(422, f"not an H.264 video ({st.get('codec_name') or 'unreadable'})")
        if created:
            sid, series, n, vid = created
            _rc.write_project(_ing.PROJECTS, sid, series, n, n, url=f"https://www.youtube.com/watch?v={vid}")
            meta = _read_json(os.path.join(pdir, "project.json")) or {}
            meta["build"] = {"status": "done", "export": name, "marks": [[n, 0.0]], "imported": "youtube"}
            with open(os.path.join(pdir, "project.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
            save_publishes(pdir, {name: {"results": [{"status": "published", "network": "youtube",
                                                      "url": f"https://www.youtube.com/watch?v={vid}",
                                                      "published_at": time.time(), "imported": True}]}})
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
        if created and not os.path.exists(dest):
            shutil.rmtree(pdir, ignore_errors=True)       # nothing half-made is left behind
    _ev("drive", f"{_pretty(os.path.basename(pdir.rstrip('/')))}: posted video {name} put back "
                 f"({round(size / 1e6)} MB, {st.get('width')}x{st.get('height')}) so it can be merged", "ok")
    _drive_copy_later(pdir, name)            # and archived, so it's never lost again
    return {"ok": True, "project": os.path.basename(pdir.rstrip("/")), "name": name, "bytes": size}


@app.get("/thumbnail")
def thumbnail_get(project: str = "", name: str = ""):
    import thumbnail as _tb
    path = _tb.path_for(project_dir_for(project), name)
    if not path or not os.path.exists(path):
        raise HTTPException(404, "no thumbnail for that export")
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@app.post("/api/thumbnail/delete")
def thumbnail_delete(body: ThumbIn):
    import thumbnail as _tb
    pdir = project_dir_for(body.project)
    removed = _tb.delete(pdir, body.name)
    return {"ok": True, "removed": removed, "note": _tb.publish_note(False)}


# ====================================================================
#  PHASE C — YouTube account connection (SCAFFOLDING)
#  No Google OAuth credentials are configured on this deployment, so the live
#  handshake has never run. Everything here refuses cleanly when unconfigured
#  rather than failing halfway through a connect.
# ====================================================================
def _yt_root():
    import ingest as _ing
    return _ing.PROJECTS


@app.get("/api/youtube/status")
def yt_status():
    """Connection state for the UI. Never returns token material."""
    import youtube as _yt
    return _yt.account_status(_yt_root())


@app.get("/api/youtube/connect")
def yt_connect():
    """Send the operator to Google's consent screen."""
    import youtube as _yt
    from fastapi.responses import RedirectResponse
    cfg = _yt.oauth_config()
    if not cfg["configured"]:
        raise HTTPException(503, "YouTube connection is not available: missing "
                                 + ", ".join(cfg["missing"]) +
                                 ". Create an OAuth client in Google Cloud and "
                                 "set these on Railway.")
    state = _yt.new_state(_yt_root())
    return RedirectResponse(_yt.authorize_url(state, cfg))


@app.get("/api/youtube/callback")
def yt_callback(code: str = "", state: str = "", error: str = ""):
    """Google redirects back here with a one-time code."""
    import youtube as _yt
    from fastapi.responses import RedirectResponse
    if error:
        raise HTTPException(400, f"Google refused the connection: {error}")
    cfg = _yt.oauth_config()
    if not cfg["configured"]:
        raise HTTPException(503, "YouTube connection is not configured")
    if not _yt.check_state(_yt_root(), state):
        # A mismatched state means this callback did not originate from our
        # connect flow — treat it as hostile rather than retrying.
        raise HTTPException(400, "connection state did not match — start again "
                                 "from the Connect button")
    if not code:
        raise HTTPException(400, "no authorization code returned")
    tokens = _yt.exchange_code(code, cfg)
    channel = {}
    try:
        channel = _yt.fetch_channel(tokens.get("access_token"))
    except Exception:
        pass                    # identity is a nicety; the connection still works
    _yt.store_tokens(_yt_root(), tokens, channel)
    return RedirectResponse("/review?connected=1")


@app.post("/api/youtube/disconnect")
def yt_disconnect():
    import youtube as _yt
    removed = _yt.clear_account(_yt_root())
    return {"ok": True, "removed": removed,
            "status": _yt.account_status(_yt_root())}


def upload_eligibility(pdir, name):
    """Every condition that must hold before an upload may start (Phase D).

    Implemented and tested NOW so Phase D inherits a gate that has been
    exercised, rather than one written in the same breath as the upload it is
    supposed to restrain.
    """
    import youtube as _yt
    blockers = []
    stat = _export_stat(pdir, name) if name else None
    if not name or not stat:
        blockers.append("The export file no longer exists.")
    rv = review_state(pdir, name) if name else {"status": "review_pending",
                                                "superseded": False}
    if rv["status"] != "approved":
        blockers.append("This export has not been approved in Review.")
    if rv["superseded"]:
        blockers.append("The cut changed after approval — re-render and "
                        "re-review before uploading.")
    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    problems = validate_publish(md, pdir, name)
    if problems:
        blockers.append("Publish metadata is incomplete: " + " ".join(problems))
    blockers += _media_readiness_blockers(pdir, name)
    acct = _yt.account_status(_yt_root())
    if not acct.get("can_upload"):
        blockers.append(acct.get("detail") or "No usable YouTube connection.")
    # Visibility is the operator's choice; private remains the default so it
    # is never raised silently.
    uploads = load_uploads(pdir)
    prior = uploads.get(name) or {}
    if prior.get("status") == "uploaded":
        blockers.append(f"This export was already uploaded "
                        f"({prior.get('video_url') or prior.get('video_id')}).")
    return {"ready": not blockers, "blockers": blockers,
            "review_status": rv["status"], "superseded": rv["superseded"],
            "account": acct, "metadata_problems": problems,
            "already_uploaded": prior or None}


UPLOADS_NAME = "uploads.json"


def load_uploads(pdir):
    try:
        with open(os.path.join(pdir, UPLOADS_NAME), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_uploads(pdir, data):
    tmp = os.path.join(pdir, UPLOADS_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, os.path.join(pdir, UPLOADS_NAME))


@app.get("/api/youtube/eligibility")
def yt_eligibility(project: str = "", name: str = ""):
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    if not name:
        name, pid = latest_export(project or pid)
    return {"project": pid, "name": name, **upload_eligibility(pdir, name)}


# ====================================================================
#  PHASE C — publishing accounts via Upload-Post
# ====================================================================
def _os_root():
    import ingest as _ing
    return _ing.PROJECTS


def _get_publish_backend():
    # Upload-Post is the only publisher. When it is not configured,
    # accounts_status() says so and eligibility blocks publishing.
    import upload_post as _up
    return "upload_post", _up


@app.get("/api/publishing/status")
def os_status():
    backend_name, mod = _get_publish_backend()
    return {**mod.accounts_status(_os_root()), "backend": backend_name}


@app.get("/api/publishing/connect")
def os_connect(network: str = "youtube"):
    backend_name, mod = _get_publish_backend()
    from fastapi.responses import RedirectResponse
    cfg = mod.config()
    if not cfg["configured"]:
        raise HTTPException(503, f"{backend_name} is not configured: missing "
                                 + ", ".join(cfg["missing"]))
    try:
        url = mod.get_connect_jwt_url("", cfg=cfg)
    except Exception:
        url = ""
    # Hosted connect not enabled on the account -> the Upload-Post dashboard.
    return RedirectResponse(url or "https://app.upload-post.com/manage-users")


@app.post("/api/publishing/refresh")
def os_refresh():
    """Reconcile local records with provider account list."""
    backend_name, mod = _get_publish_backend()
    cfg = mod.config()
    if not cfg["configured"]:
        raise HTTPException(503, f"{backend_name} is not configured: missing "
                                 + ", ".join(cfg["missing"]))
    try:
        mod.sync_accounts(_os_root(), cfg)
    except Exception as e:
        raise HTTPException(502, str(e))
    return mod.accounts_status(_os_root(), cfg)


class AccountDelIn(BaseModel):
    account_id: str


@app.post("/api/publishing/disconnect")
def os_disconnect(body: AccountDelIn):
    """Forget an account locally."""
    backend_name, mod = _get_publish_backend()
    removed = mod.remove_account(_os_root(), body.account_id)
    if not removed:
        raise HTTPException(404, "account not found")
    return {"ok": True, "removed": body.account_id}


def publish_eligibility(pdir, name):
    """Every condition that must hold before an export may be published."""
    backend_name, mod = _get_publish_backend()
    blockers = []
    stat = _export_stat(pdir, name) if name else None
    if not name or not stat:
        blockers.append("The export file no longer exists.")
    rv = review_state(pdir, name) if name else {"status": "review_pending",
                                                "superseded": False}
    if rv["status"] != "approved":
        blockers.append("This export has not been approved in Review.")
    if rv["superseded"]:
        blockers.append("The cut changed after approval — re-render and re-review before publishing.")
    store = load_publish(pdir)
    md = {**publish_defaults(pdir), **(store.get(name) or {})}
    problems = validate_publish(md, pdir, name)
    if problems:
        blockers.append("Publish metadata is incomplete: " + " ".join(problems))

    blockers += _media_readiness_blockers(pdir, name)
    acct = mod.accounts_status(_os_root())
    if not acct.get("configured"):
        blockers.append(acct.get("detail") or f"{backend_name} is not configured.")
    elif not acct.get("can_publish"):
        blockers.append("No publishing account is connected.")

    active_ids = {a["account_id"] for a in acct.get("accounts", [])
                  if a.get("active")}
    targets = [t for t in (md.get("targets") or []) if t]
    if not targets:
        blockers.append("Pick at least one connected account to publish to.")
    else:
        gone = [t for t in targets if t not in active_ids]
        if gone:
            blockers.append("These selected accounts are no longer connected: "
                            + ", ".join(gone))

    privacy = md.get("privacy") or "private"
    if privacy not in ("private", "unlisted", "public"):
        blockers.append("Privacy must be one of private, unlisted, public.")

    pubs = load_publishes(pdir)
    prior = pubs.get(name) or {}
    done = [r for r in (prior.get("results") or [])
            if r.get("status") == "published"]
    if done:
        blockers.append("This export was already published to "
                        + ", ".join(r.get("account_id", "?") for r in done))

    return {"ready": not blockers, "blockers": blockers,
            "review_status": rv["status"], "superseded": rv["superseded"],
            "accounts": acct, "targets": targets,
            "metadata_problems": problems,
            "effective_privacy": (md.get("privacy") or "private"),
            "allow_public": True,
            "backend": backend_name,
            "already_published": prior or None}


def _write_private(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


PUBLISHES_NAME = "publishes.json"


def load_publishes(pdir):
    try:
        with open(os.path.join(pdir, PUBLISHES_NAME), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_publishes(pdir, data):
    _write_private(os.path.join(pdir, PUBLISHES_NAME), data)


def _publish_record(pdir, name, **fields):
    pubs = load_publishes(pdir)
    rec = pubs.get(name) or {}
    rec.update(fields)
    rec["updated_at"] = time.time()
    pubs[name] = rec
    save_publishes(pdir, pubs)


def _settle_upload_attempts(attempts, results):
    """Write each channel's final result back onto the attempt that carried
    it, so a later Post never sends a channel the video it already has."""
    by = {}
    for r in results:
        by.setdefault(r.get("request_id"), []).append(r)
    for hist in attempts.values():
        for att in hist:
            if att.get("outcome") in ("rejected", "replaced"):
                continue
            rows = (by.get(att["id"]) or []) + (by.get(att["track"]) or [] if att.get("track") else [])
            for r in rows:
                if r.get("status") == "published":
                    att.setdefault("published", {})[r["account_id"]] = {
                        "url": r.get("url"), "at": r.get("published_at"), "platform_post_id": r.get("platform_post_id")}
            if rows and att.get("outcome") is None and all(r.get("status") in ("published", "failed") for r in rows) \
                    and {r["account_id"] for r in rows} >= set(att.get("targets") or []) - set(att.get("published") or {}):
                att["outcome"] = "finished"
    return attempts


def _publish_overall(results):
    # "unconfirmed" (outcome unknown) is not a success and not in progress: the
    # record ends "failed"/"partial" with the reason, the upload id is kept,
    # and the next attempt reconciles with Upload-Post before sending.
    if any(r.get("status") == "submitted" for r in results):
        return "in_progress"
    ok = [r for r in results if r.get("status") == "published"]
    return ("published" if results and len(ok) == len(results)
            else ("partial" if ok else "failed"))


def _post_url(hit, network):
    """The post's link. For a private YouTube upload Upload-Post sends a sentence
    ("Post uploaded as Private. No public URL available.") where the URL goes;
    the video id is still there, and the owner can open youtu.be/<id>."""
    u = hit.get("post_url") or ""
    if u.startswith("http"):
        return u
    pid = hit.get("platform_post_id")
    if pid and network == "youtube":
        return f"https://youtu.be/{pid}"
    return u or None


def _resolve_upload_results(mod, results, public_at=None):
    """Ask Upload-Post what each platform did with every submitted target.

    Kept apart (review, 2026-11-14): "submitted" = Upload-Post has the upload;
    "published" = the platform took it (with its link); `visibility:
    "scheduled"` + `public_at` = on YouTube but private until that time;
    "failed" = that platform refused; "unconfirmed" = Upload-Post no longer
    knows the id it accepted. Each platform is settled from its own entry —
    one channel failing does not fail or hide another."""
    by_req = {}
    for r in results:
        if r.get("status") != "submitted":
            continue
        rid = r.get("request_id")
        if rid not in by_req:
            try:
                by_req[rid] = mod.upload_detail(rid) if hasattr(mod, "upload_detail") else None
            except Exception:
                by_req[rid] = None
        d = by_req[rid]
        if not d or d["state"] == "unknown":
            continue                                   # cannot be asked now: still submitted
        if d["state"] == "absent":
            r.update(status="unconfirmed",
                     error="Upload-Post accepted this upload and now has no record of it")
            continue
        prof, _, net = r["account_id"].partition(":")
        if not net:
            prof, net = "", prof
        p = d["platforms"].get(net)
        if p and prof and p.get("profile") not in (None, prof):
            p = None
        if p and p["state"] == "published":
            r.update(status="published", url=_post_url({"post_url": p.get("url"),
                                                        "platform_post_id": p.get("platform_post_id")}, net),
                     platform_post_id=p.get("platform_post_id"), published_at=time.time(), error=None)
            if net == "youtube" and public_at and float(public_at) > time.time():
                r.update(visibility="scheduled", public_at=float(public_at))
        elif p and p["state"] == "failed":
            r.update(status="failed", error=p.get("error") or "the platform rejected the upload")
        elif d["state"] == "failed":
            r.update(status="failed", error="Upload-Post reports the upload failed (every channel failed, "
                                            "or it saw no activity for over an hour)")
        elif d.get("status") == "completed" and p is None:
            r.update(status="failed",
                     error="Upload-Post finished but reported no result for this channel")
    return results


def _series_master_thumb(pdir, fallback):
    """series_master.upload_thumbnail for this video: its series id and its
    chapter label ("251" or "251-252" for a merged video)."""
    import series_master as _sm
    sid, _series, n, meta = _series_ident(pdir)
    if meta.get("kind") == "range" and meta.get("chapters_start") is not None:
        a_, b_ = meta.get("chapters_start"), meta.get("chapters_end")
        label = f"{a_}-{b_}" if b_ not in (None, a_) else f"{a_}"
    else:
        label = n
    pid = os.path.basename(pdir.rstrip("/"))
    import ingest as _i
    import thumbnail as _tb
    # a thumbnail a person uploaded by hand for this video is not replaced by the series' A/B picture
    by_hand = any(r.get("file") == os.path.basename(fallback or "") and r.get("source") == "upload"
                  for r in (_tb._load_index(pdir) or {}).values())
    return _sm.upload_thumbnail(sid, label, fallback, os.path.join(pdir, "exports", "_thumbs"),
                                log=lambda msg, level="ok": _ev("publish", f"{_pretty(pid)}: {msg}", level),
                                ab_root=None if by_hand else _i.PROJECTS, ab_series=_series_ab_sid(pdir))


def _series_ab_sid(pdir):
    """The id the series' A/B thumbnail set is kept under: its search-pack id
    (one per series, whatever id the chapter's source gives), else its own."""
    import ingest as _i
    sid = _series_ident(pdir)[0]
    rec = _ssp.get(_i.PROJECTS, sid) if sid else None
    return (rec or {}).get("series_id") or sid


def _series_ab_apply(pdir, name, actor="auto", variant=None):
    """Make this video's thumbnail the series' A/B picture with its chapter
    badge (owner, 2026-11-19: "thumbnails in the studio to adhere to ab tests").
    Not for a posted video, and not over a thumbnail a person uploaded by
    hand unless a person asks (actor="owner"). -> the variant used, or None."""
    import ingest as _i
    import series_master as _sm
    import thumbnail as _tb
    if not name or name == DRAFT or not _sm.enabled() or _went_out(pdir, name):
        return None
    sid, label = _series_ab_sid(pdir), _search_label(pdir)[1]
    if not sid or not label or not _sm.ab_set(_i.PROJECTS, sid):
        return None
    if actor != "owner" and (_tb.get(pdir, name) or {}).get("source") == "upload":
        return None
    out = os.path.join(pdir, "exports", "_thumbs", "series_ab_apply.jpg")
    got = _sm.ab_thumbnail(_i.PROJECTS, sid, label, out, variant=variant)
    if not got:
        return None
    before = _thumb_sha(pdir, name)
    with open(got[0], "rb") as f:
        _tb.save(pdir, name, f.read(), source="auto")
    _thumbnail_changed(pdir, name, before, actor, f"the series' A/B picture {got[1]} + CH {label} badge")
    return got[1]


def _run_publish_job(job_id, pdir, name, publish_at=None):
    backend_name, mod = _get_publish_backend()
    try:
        def step(msg, n):
            _control_gate(JOBS, job_id, _persist_job)
            _publish_record(pdir, name, status="in_progress", stage=msg,
                            stage_num=n)
            JOBS[job_id].update(status="running", stage=msg, done=n)
            _persist_job(job_id)

        elig = publish_eligibility(pdir, name)
        if not elig["ready"]:
            raise RuntimeError("no longer eligible: " + " ".join(elig["blockers"]))

        store = load_publish(pdir)
        md = {**publish_defaults(pdir), **(store.get(name) or {})}
        if publish_at:     # private now, public on YouTube at exactly HH:00:00 (owner, 2026-11-07)
            md["youtube_publish_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(publish_at))
        targets = list(md.get("targets") or [])
        refused = _channel_guard(pdir, targets)
        if refused:                      # owner 2026-12-14: never post a blocked series / off its channel
            raise RuntimeError("not posted: " + refused)
        refused = _posting_checks(pdir, name, md)
        if refused:                      # owner 2026-12-15: Claude script read, before every upload
            raise RuntimeError("not posted: " + refused)
        video = os.path.join(pdir, "exports", os.path.basename(name))

        # The custom thumbnail saved for this export (exports/_thumbs/), if any.
        import thumbnail as _tb
        thumb_file = _tb.path_for(pdir, name) or None
        # The thumbnail fixed when the video was approved is uploaded as it
        # is. Only approvals from before thumbnails were pinned (2026-11-14)
        # still get the series master + CH badge worked out here (owner,
        # 2026-11-07), and that substitution is written to the history.
        pinned = _pinned_upload_thumb(pdir, name)
        if pinned:
            thumb_file = pinned
        else:
            stored = thumb_file
            thumb_file = _series_master_thumb(pdir, thumb_file)
            if thumb_file != stored:
                _packaging_note(pdir, export=name, actor="auto", fields=["thumbnail"],
                                why="series master + chapter badge used at upload (approved before "
                                    "thumbnails were pinned at approval)")

        # One Upload-Post request carries ONE profile ("user"). Targets on
        # different profiles (mk:youtube + default:youtube) must be separate
        # uploads, or only the last profile receives the video.
        groups = {}
        for t in targets:
            groups.setdefault(t.split(":", 1)[0] if ":" in t else "", []).append(t)
        names = {x.get("account_id"): x for x in
                 (elig.get("accounts") or {}).get("accounts") or []}
        results = []
        # Upload identity that survives anything short of a proven refusal.
        # Every attempt is written to publishes.json BEFORE its bytes go out:
        #   uploads = {profile: [{"id", "targets", "at", "outcome"}]}
        # outcome: None = not settled, "rejected" = Upload-Post provably said
        # no, "finished" = it reported every channel's result, "replaced" = it
        # never had it and a different set of channels is being sent.
        # Before anything is sent, every unsettled attempt is reconciled with
        # Upload-Post: channels that already have the video are never sent it
        # again, channels still processing are waited for, and only channels
        # that provably failed (or never arrived) are uploaded — if Upload-Post
        # cannot be asked, nothing is sent.
        attempts = {k: [dict(a) for a in v if isinstance(a, dict) and a.get("id")]
                    for k, v in ((load_publishes(pdir).get(name) or {}).get("uploads") or {}).items()
                    if isinstance(v, list)}

        def _save_attempts():
            _publish_record(pdir, name, uploads=attempts)

        def _row(t, **kw):
            a = names.get(t) or {}
            return {"account_id": t, "request_id": None, "error": None,
                    "network": a.get("network") or t.partition(":")[2] or t,
                    "username": a.get("username") or t, **kw}

        def _published(t, rid_, p):
            net = t.partition(":")[2] or t
            return _row(t, request_id=rid_, status="published", published_at=time.time(),
                        url=_post_url({"post_url": p.get("url"), "platform_post_id": p.get("platform_post_id")}, net),
                        platform_post_id=p.get("platform_post_id"))

        for prof, group in groups.items():
            step("checking earlier upload attempts (%s)" % ", ".join(group), 1)
            hist = attempts.setdefault(prof, [])
            rows, resend = {}, None
            for att in hist:
                if att.get("outcome") == "finished":
                    # settled earlier: what it posted stays posted
                    for t, p in (att.get("published") or {}).items():
                        if t in group:
                            rows[t] = _published(t, att["id"], p)
                            rows[t]["published_at"] = p.get("at") or rows[t]["published_at"]
                    continue
                if att.get("outcome"):
                    continue                           # rejected / replaced: provably nothing posted
                # ask about the id Upload-Post answered with (it returns the
                # client's own; kept separately in case it ever differs)
                d = mod.upload_detail(att.get("track") or att["id"])
                if d["state"] == "unknown":
                    raise RuntimeError(
                        "an earlier attempt may already have reached Upload-Post and it could not be "
                        "asked just now — nothing was sent, so there can be no second copy; try again shortly"
                        + (f" ({d.get('why')})" if d.get("why") else ""))
                if d["state"] == "absent":
                    resend = att                       # it never arrived
                    continue
                open_left = False
                for t in att.get("targets") or []:
                    if t not in group or rows.get(t, {}).get("status") == "published":
                        continue
                    p = d["platforms"].get(t.partition(":")[2] or t)
                    if p and p["state"] == "published":
                        rows[t] = _published(t, att["id"], p)
                        att.setdefault("published", {})[t] = {"url": rows[t].get("url"), "at": rows[t]["published_at"],
                                                              "platform_post_id": p.get("platform_post_id")}
                    elif (p and p["state"] == "failed") or d["state"] == "failed":
                        rows.pop(t, None)              # provably not posted there: may be sent again
                    else:
                        rows[t] = _row(t, request_id=att.get("track") or att["id"], status="submitted")
                        open_left = True
                if not open_left:
                    att["outcome"] = "finished"
            todo = [t for t in group if t not in rows]
            if rows:
                step("Upload-Post already has this video for %s — not sent again" % ", ".join(sorted(rows)), 1)
            if todo:
                if resend is not None and sorted(resend.get("targets") or []) == sorted(todo):
                    att = resend                       # same id == same Idempotency-Key
                else:
                    if resend is not None:
                        resend["outcome"] = "replaced"
                    att = {"id": uuid.uuid4().hex, "targets": list(todo), "at": time.time(), "outcome": None}
                    hist.append(att)
                _save_attempts()                       # on record before a byte is sent
                step("uploading video to Upload-Post (%s)" % ", ".join(todo), 1)
                try:
                    resp = mod.upload_video_post(video, md, todo, thumbnail_path=thumb_file,
                                                 on_step=lambda m: step(m, 1), request_id=att["id"])
                    kind, info = mod.classify_response(resp)
                except JobCancelled:
                    raise
                except Exception as e:
                    kind, info = ("rejected", str(e)) if mod.rejected(e) else ("unknown", str(e))
                if kind == "rejected":
                    att["outcome"] = "rejected"        # proven: the next attempt is a new upload
                    for t in todo:
                        rows[t] = _row(t, request_id=att["id"], status="failed",
                                       error=str(info)[:400] or "Upload-Post rejected the upload")
                elif kind == "finished":
                    att["outcome"] = "finished"
                    for t in todo:
                        p = info.get(t.partition(":")[2] or t)
                        if p and p["state"] == "published":
                            rows[t] = _published(t, att["id"], p)
                            att.setdefault("published", {})[t] = {"url": rows[t].get("url"), "at": rows[t]["published_at"],
                                                                  "platform_post_id": p.get("platform_post_id")}
                        elif p and p["state"] == "failed":
                            rows[t] = _row(t, request_id=att["id"], status="failed", error=p.get("error"))
                        else:                          # not reported: ask the status endpoint
                            rows[t] = _row(t, request_id=att["id"], status="submitted")
                            att["outcome"] = None
                elif kind == "accepted":
                    # Accepted only. Whether it is processed, scheduled or
                    # live comes from the status check — never assumed here.
                    if info.get("request_id") and info["request_id"] != att["id"]:
                        att["track"] = info["request_id"]
                    for t in todo:
                        rows[t] = _row(t, request_id=att.get("track") or att["id"], status="submitted",
                                       **({"job_id": info["job_id"]} if info.get("job_id") else {}))
                else:
                    for t in todo:
                        rows[t] = _row(t, request_id=att["id"], status="unconfirmed", error=(
                            str(info)[:300] + " — it is not known whether Upload-Post received the video; "
                            "the upload id is kept and the next attempt asks Upload-Post before sending"))
                _save_attempts()
            else:
                _save_attempts()
            results += [rows[t] for t in group if t in rows]
        _publish_record(pdir, name, status=_publish_overall(results),
                        results=results, stage="waiting for the platform")

        # Wait for the platform's real result (bounded: ~15 min).
        step("waiting for YouTube to confirm", 3)
        for _ in range(90):
            if not any(r["status"] == "submitted" for r in results):
                break
            _control_gate(JOBS, job_id, _persist_job)
            time.sleep(10)
            results = _resolve_upload_results(mod, results, public_at=publish_at)
        overall = _publish_overall(results)
        _settle_upload_attempts(attempts, results)
        _save_attempts()
        _publish_record(pdir, name, status=overall, results=results,
                        post_id=next((r.get("request_id") for r in results
                                      if r.get("request_id")), None),
                        stage=("done" if overall != "in_progress" else
                               "still processing on the platform — this page re-checks"),
                        checked_at=time.time(),
                        **({"ended_at": time.time()} if overall != "in_progress" else {}))
        JOBS[job_id].update(status="done", stage=overall, done=4)
        _persist_job(job_id)

    except JobCancelled as e:
        _publish_record(pdir, name, status="cancelled", stage=str(e), ended_at=time.time())
        JOBS[job_id].update(status="cancelled", error=str(e))
        _persist_job(job_id)
    except Exception as e:
        _publish_record(pdir, name, status="failed", error=str(e)[:500], ended_at=time.time(), stage="failed")
        JOBS[job_id].update(status="error", error=str(e)[:500])
        _persist_job(job_id)

PUBLISH_ORPHAN_SECONDS = 600


def _publish_orphaned(rec, now=None):
    """A publish record still "in progress" whose worker is gone (the server
    restarted mid-upload): no live job, nothing submitted, no update for
    PUBLISH_ORPHAN_SECONDS. It may be started again — the new attempt asks
    Upload-Post about the stored upload id before sending anything."""
    if rec.get("status") != "in_progress":
        return False
    job = JOBS.get(rec.get("job") or "") or {}
    if job.get("status") in ("queued", "running"):
        return False
    if any(r.get("status") == "submitted" for r in rec.get("results") or []):
        return False                     # accepted: the status check settles it
    return (now or time.time()) - (rec.get("updated_at") or rec.get("started_at") or 0) > PUBLISH_ORPHAN_SECONDS


class PublishNowIn(BaseModel):
    project: str = ""
    name: str = ""
    publish_at: float | None = None     # epoch: YouTube's scheduled publish time (HH:00:00)


@app.post("/api/publishing/publish")
def os_publish(body: PublishNowIn):
    """Start a publish. Refuses unless every eligibility condition holds."""
    pdir = project_dir_for(body.project)
    pid = os.path.basename(pdir.rstrip("/"))
    name = body.name or latest_export(body.project or pid)[0]
    if not name:
        raise HTTPException(404, "no export to publish")
    elig = publish_eligibility(pdir, name)
    if not elig["ready"]:
        raise HTTPException(409, "not ready to publish — " + " ".join(elig["blockers"]))
    pubs = load_publishes(pdir)
    if (pubs.get(name) or {}).get("status") == "in_progress" and not _publish_orphaned(pubs.get(name) or {}):
        raise HTTPException(409, "a publish for this export is already running")
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"status": "queued", "done": 0, "total": 4, "error": None,
                    "type": "publish", "stage": "queued", "project": pid,
                    "export": name, "ts": time.time(), "control": "run"}
    _persist_job(job_id)
    if body.publish_at is not None and body.publish_at < time.time() + 15 * 60:
        raise HTTPException(409, "the scheduled publish time is less than 15 minutes away")
    _publish_record(pdir, name, status="in_progress", job=job_id,
                    stage="queued", started_at=time.time(), results=[], publish_at=body.publish_at)
    threading.Thread(target=_run_publish_job, args=(job_id, pdir, name, body.publish_at),
                     daemon=True).start()
    try:                     # every publish is a queue row, wherever it was pressed
        import ingest as _ing
        import publish_queue as _pq0
        _sch = _studio.load().get("schedule") or {}
        _pq0.ensure_posting(_ing.PROJECTS, pid, name, job_id,
                            day=_pq0._local(time.time(), _sch.get("tz")).strftime("%Y-%m-%d"))
    except Exception as e:  # noqa — the publish itself is already running
        print(f"[publish] queue row not updated: {e}", flush=True)
    return {"ok": True, "job": job_id, "project": pid, "name": name,
            # report the visibility this publish will actually use
            "privacy": (load_publish(pdir).get(name) or {}).get("privacy", "private")}


@app.get("/api/publishing/publish/status")
def os_publish_status(project: str = "", name: str = ""):
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    if not name:
        name, pid = latest_export(project or pid)
    rec = (load_publishes(pdir) or {}).get(name) or {}
    job = JOBS.get(rec.get("job") or "") or {}
    if (rec.get("status") == "in_progress" and job.get("status") not in ("queued", "running")
            and any(r.get("status") == "submitted" for r in rec.get("results") or [])
            and time.time() - (rec.get("checked_at") or 0) > 15):
        _b, mod = _get_publish_backend()
        results = _resolve_upload_results(mod, rec["results"], public_at=rec.get("publish_at"))
        overall = _publish_overall(results)
        _publish_record(pdir, name, status=overall, results=results,
                        checked_at=time.time(),
                        **({"stage": "done", "ended_at": time.time()}
                           if overall != "in_progress" else {}))
        rec = (load_publishes(pdir) or {}).get(name) or {}
    return {"project": pid, "name": name, "publish": rec or None}


@app.get("/api/publishing/eligibility")
def os_eligibility(project: str = "", name: str = ""):
    pdir = project_dir_for(project)
    pid = os.path.basename(pdir.rstrip("/"))
    if not name:
        name, pid = latest_export(project or pid)
    return {"project": pid, "name": name, **publish_eligibility(pdir, name)}


# ---- installable on a phone home screen --------------------------------
# A manifest + icon let the studio be "Added to Home Screen" and open
# full-screen without browser bars. Not secret: no project data, and the site
# gate (Vercel Basic Auth) still sits in front of every path.
_APP_ICON_CACHE = {}


def _app_icon_png(size):
    if size not in _APP_ICON_CACHE:
        import io
        from PIL import Image, ImageDraw
        k = size / 512.0
        im = Image.new("RGB", (size, size), "#0b0e14")
        d = ImageDraw.Draw(im)
        # three manhwa panels stacked like a webtoon strip
        for x0, y0, x1, y1 in ((96, 84, 416, 196), (96, 216, 250, 428), (270, 216, 416, 428)):
            d.rounded_rectangle([x0 * k, y0 * k, x1 * k, y1 * k], radius=18 * k,
                                fill="#1b2130", outline="#2e3648", width=max(1, int(6 * k)))
        # play mark over the strip: it becomes a video
        d.polygon([(214 * k, 236 * k), (214 * k, 400 * k), (352 * k, 318 * k)], fill="#00d5ff")
        buf = io.BytesIO()
        im.save(buf, "PNG")
        _APP_ICON_CACHE[size] = buf.getvalue()
    return _APP_ICON_CACHE[size]


@app.get("/app-icon/{size}.png")
def app_icon(size: int):
    from fastapi.responses import Response
    if size not in (180, 192, 512):
        raise HTTPException(404, "no such icon size")
    return Response(_app_icon_png(size), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.webmanifest")
def web_manifest():
    from fastapi.responses import JSONResponse as _J
    return _J({
        "name": "Manhwa Recap Studio",
        "short_name": "Recap Studio",
        "start_url": "/storyboard",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0e14",
        "theme_color": "#141824",
        "icons": [
            {"src": "/app-icon/192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/app-icon/512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "any maskable"},
        ],
    }, media_type="application/manifest+json")


# ---- narrator voice: options, studio default, previews -----------------
_PREVIEW_LINE = ("Yu Shin kept his head down, already feeling the cold pressure "
                 "of a hostile gaze. Then he smiled.")


@app.get("/api/voices")
def api_voices():
    import gemini_tts as _gt
    import ingest as _ing
    cur = _gt.get_tts_engine_config(_ing.PROJECTS)
    return {"voices": _gt.voice_options(),
            "styles": [{"style": st, "label": lb} for st, lb in _gt.STYLE_PRESETS],
            "default": {"id": _gt.choice_id(cur), "style": cur.get("style", ""),
                        "saved": bool(_gt.load_default(_ing.PROJECTS))}}


class VoiceIn(BaseModel):
    voice: str
    style: str | None = None


@app.post("/api/voices/default")
def api_voices_default(body: VoiceIn):
    import gemini_tts as _gt
    import ingest as _ing
    try:
        rec = _gt.save_default(_ing.PROJECTS, body.voice, body.style)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _ev("settings", f"Studio voice set to {_voice_label(rec)}. Chapters voiced differently are "
                    f"re-recorded (paid) when rendered, unless rendered with their own voice.")
    return {"ok": True, "default": {"id": _gt.choice_id(rec), "style": rec.get("style", "")}}


@app.post("/api/voices/preview")
def api_voices_preview(body: VoiceIn):
    """Record the sample line in one voice + style (cached, so replaying a
    preview is free) and return where to play it from."""
    import hashlib as _h
    import gemini_tts as _gt
    import ingest as _ing
    try:
        rec = _gt.parse_choice(body.voice, body.style)
    except ValueError as e:
        raise HTTPException(400, str(e))
    key = _gt.env_any_case("TTS_API_KEY" if rec["provider"] == "chirp" else "GEMINI_API_KEY")
    if not key:
        raise HTTPException(503, "that voice's API key is not configured")
    eng = (_gt._chirp_cfg(key) if rec["provider"] == "chirp" else
           {"provider": "gemini", "api_key": key, "model": rec["model"],
            "voice": rec["voice"], "style": rec["style"]})
    d = os.path.join(_ing.PROJECTS, "_voice_previews")
    os.makedirs(d, exist_ok=True)
    name = _h.sha1(("%s|%s|%s" % (body.voice, rec["style"], _PREVIEW_LINE)).encode()).hexdigest()[:20] + ".mp3"
    out = os.path.join(d, name)
    if not os.path.exists(out):
        try:
            _synth_rest(_PREVIEW_LINE, out, style=rec["style"], engine=eng)
        except usage.UsageCapExceeded as e:
            raise HTTPException(429, str(e))
        except Exception as e:
            raise HTTPException(502, f"could not record the preview: {type(e).__name__}")
    return {"url": f"/api/voices/preview/{name}", "text": _PREVIEW_LINE}


@app.get("/api/voices/preview/{name}")
def api_voices_preview_file(name: str):
    import re as _re
    import ingest as _ing
    if not _re.fullmatch(r"[0-9a-f]{20}\.mp3", name):
        raise HTTPException(404, "not found")
    p = os.path.join(_ing.PROJECTS, "_voice_previews", name)
    if not os.path.exists(p):
        raise HTTPException(404, "not found")
    return FileResponse(p, media_type="audio/mpeg")


@app.get("/review")
def review_page():
    import review_page as _rp
    project = ""
    return HTMLResponse(_rp.build_review_html(active_project_dir()))


class ExportDelIn(BaseModel):
    name: str
    project: str = ""


# ---- ready to publish by itself (owner, 2026-10-05: "Isn't there supposed to
# be SEO? And thumbnails? Take a look at the scrapper") ----------------------
# Like Scrapper's LongForm: once a video exists, its title / description /
# tags are filled from the SEO suggestions and its thumbnail options are made
# with the best one picked — without a click. Only fields still at their
# automatic default are filled; anything the owner typed is never replaced.
_PREPARING = set()


class _SkipSeo(Exception):
    pass


def _budget_left():
    try:
        return float(usage.headroom())      # counts uncertain and held money too
    except Exception:
        return 0.0


def _publish_prep_pass(limit=5):
    """Scheduler step: chapters waiting for you that still lack SEO or a
    thumbnail get them (e.g. after the spend day resets). Bounded per pass;
    with no budget left it only makes thumbnails (free) and stays quiet."""
    import seo as _seo
    import thumbnail as _tb
    have_budget = _budget_left() > 0.10
    n = 0
    for r in _chapter_rows():
        if n >= limit:
            break
        if r["status"]["key"] not in ("to_review", "video_ready", "scheduled"):
            continue
        pdir = project_dir_for(r["id"])
        name = _cs._latest_export(pdir) or DRAFT
        # A locked series writes its package, not an seo.json record, so the
        # seo check alone said "needs SEO" forever and re-prepared these videos
        # every pass (every ~10 min), re-applying titles (2026-10-28).
        has_title = bool((load_publish(pdir).get(name) or {}).get("title"))
        need_seo = not (_seo.get(pdir, name) or _seo.get(pdir, DRAFT)) and not (
            name != DRAFT and has_title and _series_locked(pdir)[1])
        need_thumb = name != DRAFT and not _tb.path_for(pdir, name)
        key = (r["id"], name)
        if time.time() - _PREP_TRIED.get(key, 0) < PREP_RETRY_SECONDS:
            continue
        if (need_seo and have_budget) or need_thumb:
            _PREP_TRIED[key] = time.time()
            _prepare_publish(pdir, name, do_seo=need_seo and have_budget)
            n += 1
_PREP_NOTE = {}        # (pid, name) -> why SEO isn't filled yet, shown on the page
_PREP_TRIED = {}       # (pid, name) -> last automatic prep attempt (bounds repeats)
PREP_RETRY_SECONDS = 6 * 3600


def _prepare_publish(pdir, name, do_seo=True):
    """Packaging for one video, with its spend labelled: it runs outside the
    chapter's job, so its calls used to be logged under the job "unknown"."""
    pid = os.path.basename(pdir.rstrip("/"))
    with usage.scope(job_id="pkg:" + pid, stage="packaging", project=pid):
        return _prepare_publish_labelled(pdir, name, do_seo)


def _prepare_publish_labelled(pdir, name, do_seo=True):
    """SEO (one small model call, budget-gated) then thumbnail options (free,
    local). Never raises: a failure is logged and the video is unaffected.
    name == DRAFT: the chapter has no video yet — SEO only (as Scrapper writes
    the title/description/tags while making, before the render)."""
    import seo as _seo
    import thumbnail as _tb
    import thumbnail_studio as tstudio
    pid = os.path.basename(pdir.rstrip("/"))
    key = (pid, name)
    if key in _PREPARING:
        return
    _PREPARING.add(key)
    label = _pretty(pid)
    filled = []
    try:
        try:
            if not do_seo:
                raise _SkipSeo()
            if name != DRAFT and _series_locked(pdir)[1]:
                # Spec 10 Stage 1-3: the series-locked package (no free-form SEO)
                import gemini_tts as _gt
                done = _apply_chapter_package(pdir, name, _build_chapter_package(
                    pdir, name, _gt.env_any_case("GEMINI_API_KEY")), keep_owner_edits=True)
                filled += done.get("_applied") or []
                raise _SkipSeo()
            if not (_seo.get(pdir, name) or _seo.get(pdir, DRAFT)):
                api_seo_generate(SeoGenIn(project=pid, name=name))
            base = _publish_defaults_base(pdir)
            md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
            # Owner, 2026-10-07: "Use for series" decides these for every chapter;
            # the automatic SEO fill-in never replaces what the series defaults set.
            import series_pack as _spk
            _sp_pack = _spk.load(_yt_root(), _series_ident(pdir)[0]) or {}
            locked = {"title": bool(_sp_pack.get("title_template")),
                      "description": bool(_sp_pack.get("description_template")),
                      "tags": bool(_sp_pack.get("default_tags"))}
            for field in ("title", "description", "tags"):
                if locked[field]:
                    continue
                if not md.get(field) or md.get(field) == base.get(field):
                    try:
                        _SEO_ACTOR.who = "auto"       # not a person's click: the packaging lock applies
                        try:
                            api_seo_apply(SeoApplyIn(project=pid, name=name, field=field))
                        finally:
                            _SEO_ACTOR.who = "owner"
                        filled.append(field)
                    except HTTPException:
                        pass
            if name != DRAFT and "title" in filled:
                # Owner, 2026-11-22: no hook to pick — a series without a locked
                # hook takes its saved search-pack hook ("[N] hook | name"), as
                # merged videos already do. Only over the title just filled in
                # automatically; free (no model call).
                try:
                    sp = _apply_search_pack(pdir, name, why="series search pack (no hook picked)")
                    for why in (sp or {}).get("problems") or []:
                        _ev("publish", f"{label}: search-pack title not used — {why}", "warn")
                except Exception as e:  # noqa — the filled-in title stays
                    _ev("publish", f"{label}: the series search pack could not be applied — {str(e)[:160]}", "warn")
            _PREP_NOTE.pop(key, None)
        except _SkipSeo:
            pass
        except usage.UsageCapExceeded as e:
            _PREP_NOTE[key] = ("Title, description and tags will fill in after midnight ET — today's spend "
                               "limit is used up (the suggestions cost a few cents; the web research is reused for a week). The thumbnail is ready.")
            _ev("publish", f"{label}: SEO suggestions wait for budget — {str(e)[:120]}", "warn")
        except Exception as e:  # noqa
            _PREP_NOTE[key] = f"Title suggestions couldn't be made: {str(e)[:160]}"
            _ev("publish", f"{label}: SEO suggestions failed — {str(e)[:160]}", "warn")
        try:
            if name == DRAFT:
                raise _SkipSeo()                  # thumbnails are made from the video
            try:
                # spec 10 §4.5: the chapter card's <= 4 words come from the script
                # (cached by script hash; ~1 cent once per chapter)
                import gemini_tts as _gt
                _chapter_tease(pdir, _gt.env_any_case("GEMINI_API_KEY"))
            except Exception:
                pass
            if not (tstudio.get_concepts(pdir, name) or {}).get("concepts"):
                api_thumbcopilot_generate(ThumbGenIn(project=pid, name=name))
            if not _tb.path_for(pdir, name):
                cs = (tstudio.get_concepts(pdir, name) or {}).get("concepts") or []
                # the series' look first (2026-10-12: Murim 45 cover-badge, 46 panel-hero)
                look = _series_look(pdir)
                best = (next((c for c in cs if look and c.get("composition") == look), None)
                        or next((c for c in cs if c.get("recommended")), cs[0] if cs else None))
                if best:
                    _thumbcopilot_apply(ThumbApplyIn(project=pid, name=name, concept_id=best["id"]))
                    filled.append("thumbnail")
        except _SkipSeo:
            pass
        except Exception as e:  # noqa
            _ev("publish", f"{label}: thumbnail options failed — {str(e)[:160]}", "warn")
        try:
            if _series_ab_apply(pdir, name) and "thumbnail" not in filled:
                filled.append("thumbnail")
        except Exception as e:  # noqa — the studio's own thumbnail stays
            _ev("publish", f"{label}: the series' A/B thumbnail was not used — {str(e)[:160]}", "warn")
        if filled:
            _ev("publish", f"{label}: ready to review — filled in {', '.join(filled)} (change anything on Watch the video)", "ok")
    finally:
        _PREPARING.discard(key)


def _after_export(pdir, name):
    """Background, after an export: prepare it for publishing, then copy it
    (with its thumbnail) to Drive."""
    if name:
        _mqa.start(pdir, name)
    _prepare_publish(pdir, name)
    try:
        _qc_bundle(pdir, name)        # warm the Watch tab's checks so it opens at once
    except Exception:
        pass
    import qa_project_policy as policy
    if name and not policy.restricted(pdir) and _drive.configured():
        _drive_copy(pdir, name)
    try:
        _auto_append_pass()          # a finished chapter joins the series' last posted video
    except Exception as e:  # noqa
        _ev("publish", f"auto-append after export failed — {str(e)[:160]}", "warn")


class PrepareIn(BaseModel):
    project: str
    name: str


@app.post("/api/publish/prepare")
def api_publish_prepare(body: PrepareIn):
    """Run the automatic SEO + thumbnail step for a video made before it existed."""
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name)
    if not os.path.exists(os.path.join(pdir, "exports", name)):
        raise HTTPException(404, "video not found")
    threading.Thread(target=_prepare_publish, args=(pdir, name), daemon=True).start()
    return {"ok": True}


# ---- phone playback (owner, 2026-10-05) ----------------------------------
# Exports sped up before ddf0e15 are 37.5 fps tagged H.264 level 6.2, which
# iPhones refuse to play. "Fix for phones" re-encodes the same file in place
# (30 fps, level 4.1, index first), free, then re-copies it to Drive.
_PHONE_OK = {}


def _phone_ok(path):
    """True/False from ffprobe (cached by size+mtime); None if it can't tell."""
    try:
        st_ = os.stat(path)
    except OSError:
        return None
    key = (path, st_.st_size, st_.st_mtime_ns)
    if key not in _PHONE_OK:
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=level,r_frame_rate", "-of", "json", path],
                               capture_output=True, text=True, timeout=20)
            v = json.loads(r.stdout)["streams"][0]
            num, den = (v.get("r_frame_rate") or "0/1").split("/")
            fps = float(num) / float(den or 1)
            _PHONE_OK[key] = int(v.get("level") or 0) <= 42 and fps <= 30.5
        except Exception:
            _PHONE_OK[key] = None
    return _PHONE_OK[key]


def _phonefix_job(pid, name):
    for jid, x in list(JOBS.items()):
        if x.get("type") == "phonefix" and x.get("project") == pid and x.get("name") == name \
                and x.get("status") in ("queued", "running"):
            return {"job": jid, "status": x["status"], "pct": x.get("pct")}
    return None


def _run_phonefix(job_id, pdir, name):
    j = JOBS[job_id]
    j["status"] = "running"
    _persist_job(job_id)
    src = os.path.join(pdir, "exports", name)
    tmp = src + ".phone.partial"       # not *.mp4, so it never lists as a video
    label = _pretty(j["project"])
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                    "csv=p=0", src], capture_output=True, text=True, timeout=30).stdout or 0)
        cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-progress", "pipe:1", "-i", src,
               "-map", "0:v:0", "-map", "0:a?", "-vf", "fps=30", "-c:v", "libx264", "-preset", "medium",
               "-crf", "18", "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.1",
               "-c:a", "copy", "-movflags", "+faststart", "-f", "mp4", tmp]
        pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for line in pr.stdout:
            if line.startswith("out_time_us=") and dur:
                try:
                    j["pct"] = min(99, round(100 * int(line.split("=")[1]) / 1e6 / dur))
                    j["done"], j["total"] = j["pct"], 100
                except ValueError:
                    pass
            if j.get("control") == "stop":
                pr.kill()
                raise RuntimeError("stopped by you")
        if pr.wait() != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 1000:
            raise RuntimeError("ffmpeg failed: " + (pr.stderr.read() or "")[-200:])
        st_ = os.stat(src)
        os.replace(tmp, src)                 # same name: review, SEO and queue rows stay attached
        os.utime(src, (st_.st_atime, st_.st_mtime))   # keep its date (retention, "newest")
        j.update(status="done", pct=100, ended=time.time())
        _ev("render", f"{label}: {name} re-encoded so it plays on phones", "ok")
        rec = _drive.record(pdir) or {}
        if rec.get("video") == name:
            _drive_copy_later(pdir, name)     # replace the Drive copy too
    except Exception as e:  # noqa
        j.update(status="error", error=str(e)[:300], ended=time.time())
        _ev("render", f"{label}: phone fix failed — {str(e)[:160]}", "error")
        try:
            os.remove(tmp)
        except OSError:
            pass
    _persist_job(job_id)


class PhoneFixIn(BaseModel):
    project: str
    name: str


@app.post("/api/exports/phonefix")
def exports_phonefix(body: PhoneFixIn):
    pdir = project_dir_for(body.project)
    pid = os.path.basename(pdir.rstrip("/"))
    name = os.path.basename(body.name)
    path = os.path.join(pdir, "exports", name)
    if not name.endswith(".mp4") or not os.path.exists(path):
        raise HTTPException(404, "video not found")
    running = _phonefix_job(pid, name)
    if running:
        return {"ok": True, "job": running["job"], "already": True}
    if _phone_ok(path):
        return {"ok": True, "job": None, "note": "it already plays on phones"}
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"type": "phonefix", "status": "queued", "project": pid, "name": name,
                    "stage": "re-encoding for phones", "pct": 0, "done": 0, "total": 100, "ts": time.time()}
    _persist_job(job_id)
    threading.Thread(target=_run_phonefix, args=(job_id, pdir, name), daemon=True).start()
    return {"ok": True, "job": job_id}


@app.post("/api/exports/delete")
def delete_export(body: ExportDelIn):
    """Remove one export now, rather than waiting out the retention window."""
    import ingest as _ing
    safe = os.path.basename(body.name)
    if body.project and ("/" in body.project or ".." in body.project):
        raise HTTPException(400, "bad project id")
    d = (os.path.join(_ing.PROJECTS, body.project, "exports")
         if body.project else active_exports_dir())
    path = os.path.join(d, safe)
    if not os.path.exists(path):
        raise HTTPException(404, "export not found")
    os.remove(path)
    return {"ok": True, "deleted": safe, "project": body.project}


class ProjectDelIn(BaseModel):
    id: str = ""
    ids: list[str] = []          # bulk select-and-delete from the Projects tab


GONE_NAME = "_gone.json"


def _note_gone(pdir, why):
    """Remember a chapter whose folder is removed, so the Library can still
    say it was made and why it's gone (owner, 2026-10-07: chapters made then
    cleaned up showed as 'Not made' with a Make button)."""
    import ingest as _ing
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    posted = None
    try:
        for rec in (load_publishes(pdir) or {}).values():
            for r in rec.get("results") or []:
                if r.get("status") == "published":
                    posted = _post_url({"post_url": r.get("url"), "platform_post_id": r.get("platform_post_id")},
                                       r.get("network") or "youtube") or True
    except Exception:
        pass
    path = os.path.join(_ing.PROJECTS, GONE_NAME)
    data = _read_json(path) or {}
    data[os.path.basename(pdir.rstrip("/"))] = {"at": time.time(), "why": why, "url": meta.get("url") or "",
                                                "series": meta.get("series"), "chapter": str(meta.get("chapter") or ""),
                                                "posted": posted}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


TRASH_DIR = "_trash"            # owner, 2026-10-14: a Deleted tab to restore from
TRASH_DAYS = 14
TRASH_MIN_FREE_GB = 1.5


def _paused_series_ids(pdirs=None):
    """Series ids (as _series_ident names them, e.g. fog-land-9299) of the
    series the owner paused in the Library. A paused series stays off: no
    auto-append merge, and deleting/unmerging one of its merged videos does not
    put its chapters back on the posting queue or fetch them from Drive
    (WEBTOON takedown 2026-12-13: deleted chapters kept coming back).
    pdirs: the project folders to look at (default: all)."""
    import ingest as _i
    import watchlist as _wl
    try:
        paused = set(_autopilot.load(_i.PROJECTS)["settings"].get("paused_series") or [])
    except Exception:  # noqa — no autopilot state = nothing paused
        return set()
    if not paused:
        return set()
    try:
        data = _wl.load(_wl_root())
    except Exception:  # noqa
        data = None
    if pdirs is None:
        pdirs = [os.path.join(_i.PROJECTS, p) for p in os.listdir(_i.PROJECTS)
                 if not p.startswith("_")] if os.path.isdir(_i.PROJECTS) else []
    out, checked = set(), set()
    for pdir in pdirs:
        try:
            sid, _s, _n, meta = _series_ident(pdir)
        except Exception:  # noqa
            continue
        if not sid or sid in out or sid in checked:
            continue
        if sid in paused:
            out.add(sid)
            continue
        if data is not None and meta.get("url"):
            checked.add(sid)             # one chapter's link names the whole series
            try:
                ws = _wl.find_by_mirror(data, meta["url"])[0]
            except Exception:  # noqa
                ws = None
            if ws and ws.get("id") in paused:
                out.add(sid)
    return out


def _release_merge_pieces(rdir, meta):
    """Put a merged video's chapters back as they were before the merge
    (review status + schedule slot). Used by Unmerge and when a merged video
    is deleted — deleting one left its chapters stuck as "merged" into a video
    that no longer existed (Fated Villain 361-362, Mount Hua 181-183)."""
    import ingest as _ing
    pid = os.path.basename(rdir.rstrip("/"))
    q = _pq.load(_ing.PROJECTS)
    pieces = meta.get("merged_from")
    if pieces is None:
        pieces = []
        at = float(meta.get("created_at") or 0)
        for n in range(int(meta.get("chapters_start") or 0), int(meta.get("chapters_end") or -1) + 1):
            cp = os.path.join(_ing.PROJECTS, f"{meta.get('series_id')}_{n}")
            for cname, rv in ((_read_json(os.path.join(cp, "reviews.json")) or {}).items()):
                if isinstance(rv, dict) and rv.get("merged_into") == pid:
                    prev = {k: v for k, v in rv.items() if k not in ("status", "merged_into", "merged_at")}
                    ids = [it["id"] for it in q.get("items", [])
                           if (it.get("project"), it.get("name")) == (os.path.basename(cp), cname)
                           and it.get("status") == "removed" and abs(float(it.get("updated_at") or 0) - at) < 600]
                    pieces.append({"project": os.path.basename(cp), "name": cname,
                                   "review": prev or None, "queue_ids": ids})
    restored = []
    paused = _paused_series_ids([rdir] + [os.path.join(_ing.PROJECTS, pc["project"]) for pc in pieces])
    for pc in pieces:
        cp = os.path.join(_ing.PROJECTS, pc["project"])
        if not os.path.isdir(cp):
            continue
        try:
            held = _series_ident(cp)[0] in paused
        except Exception:  # noqa
            held = False
        r_path = os.path.join(cp, "reviews.json")
        revs = _read_json(r_path) or {}
        cur = revs.get(pc["name"]) or {}
        if cur.get("status") == "merged" and cur.get("merged_into") not in (None, pid):
            continue                     # it belongs to a different merge now
        if pc.get("review"):
            revs[pc["name"]] = pc["review"]
        else:
            revs.pop(pc["name"], None)
        with open(r_path, "w", encoding="utf-8") as rf:
            json.dump(revs, rf, indent=2)
        if held:                         # paused series: chapters stay off the queue and in Drive
            restored.append(pc["project"])
            continue
        for qid in pc.get("queue_ids") or []:
            _pq.requeue(_ing.PROJECTS, qid)
        if not os.path.isfile(os.path.join(cp, "exports", pc["name"])):
            # its video went to Drive while it was inside the merge: bring it back
            threading.Thread(target=_restore_piece_quietly, args=(cp, pc["name"]), daemon=True).start()
        restored.append(pc["project"])
    return pieces, restored


def _restore_piece_quietly(cp, name):
    """Fetch an unmerged chapter's video back from Drive. A chapter deleted
    meanwhile stays deleted: the download would otherwise recreate its folder
    (exports/ only), and the chapter reappeared in Video review."""
    if not os.path.isdir(cp):
        return                           # deleted (moved to the bin) before the fetch began
    marks = [f for f in ("project.json", "reviews.json") if os.path.isfile(os.path.join(cp, f))]
    try:
        _restore_from_drive(cp, name)
        if marks and not any(os.path.isfile(os.path.join(cp, f)) for f in marks):
            import shutil as _sh         # deleted while downloading: drop the stray copy
            _sh.rmtree(cp, ignore_errors=True)
            return
        _ev("drive", f"{_pretty(os.path.basename(cp))}: video {name} fetched back from Drive after unmerge", "ok")
    except Exception as e:  # noqa
        _ev("drive", f"{_pretty(os.path.basename(cp))}: couldn't fetch {name} back from Drive — {str(e)[:160]}", "warn")


def _remerge_pieces(rdir, meta):
    """A restored merged video takes its chapters back (merged + off the schedule)."""
    import ingest as _ing
    pid = os.path.basename(rdir.rstrip("/"))
    pieces = meta.get("merged_from") or []
    q = _pq.load(_ing.PROJECTS)
    for pc in pieces:
        cp = os.path.join(_ing.PROJECTS, pc["project"])
        if not os.path.isdir(cp):
            continue
        pc["queue_ids"] = []
        for it in q.get("items", []):
            if (it.get("project"), it.get("name")) == (pc["project"], pc["name"]) and it.get("status") in _pq.ACTIVE:
                try:
                    _pq.remove(_ing.PROJECTS, it["id"])
                    pc["queue_ids"].append(it["id"])
                except Exception:
                    pass
        r_path = os.path.join(cp, "reviews.json")
        revs = _read_json(r_path) or {}
        pc["review"] = revs.get(pc["name"])
        revs[pc["name"]] = {**(revs.get(pc["name"]) or {}), "status": "merged", "merged_into": pid,
                            "merged_at": time.time()}
        with open(r_path, "w", encoding="utf-8") as rf:
            json.dump(revs, rf, indent=2)
    meta["merged_from"] = pieces
    with open(os.path.join(rdir, "project.json"), "w", encoding="utf-8") as mf:
        json.dump(meta, mf, indent=2)


def _trash_root():
    import ingest as _ing
    d = os.path.join(_ing.PROJECTS, TRASH_DIR)
    os.makedirs(d, exist_ok=True)
    return d


def _dir_mb(d):
    size = 0
    for root, _dirs, files in os.walk(d):
        for fn in files:
            try:
                size += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return round(size / 1e6, 1)


def _purge_trash(now=None, min_free_gb=None):
    """Empty the bin: anything older than TRASH_DAYS, and the oldest first
    while free space is under min_free_gb (default TRASH_MIN_FREE_GB).
    Returns purged names."""
    import shutil as _sh
    now = now or time.time()
    floor = TRASH_MIN_FREE_GB if min_free_gb is None else min_free_gb
    d = _trash_root()
    items = sorted((n for n in os.listdir(d) if os.path.isdir(os.path.join(d, n))),
                   key=lambda n: os.path.getmtime(os.path.join(d, n)))
    gone = []
    for n in items:
        p = os.path.join(d, n)
        old = now - os.path.getmtime(p) > TRASH_DAYS * 86400
        low = _sh.disk_usage(d).free < floor * 1e9
        if old or low:
            _sh.rmtree(p, ignore_errors=True)
            gone.append(n)
    if gone:
        print(f"[trash] emptied {len(gone)} item(s): {gone}", flush=True)
    return gone


# Owner, 2026-11-19: "Why is the disk filling up? It should free up the space."
# The volume reached 0 bytes free (renders and voice failed: No space left on
# device) while 5.4 GB sat in the Deleted bin — it only emptied when something
# new was deleted — and 4 GB in merged videos set aside by unmerge
# (_unmerged_*: never cleaned, not in the Deleted tab). Retention never ran.
LOW_DISK_FREE_GB = float(os.environ.get("LOW_DISK_FREE_GB", "6"))
UNMERGED_BIN_HOURS = 6
STORAGE_GUARD_SECONDS = 120
GUARD_CATEGORIES = ("split_lab", "revisions", "work_files",   # never read again (retention.py)
                    "merged_copies")   # a chapter's own copy once its merge is posted or queued (owner, 2026-11-23)
# While the disk is low, render inputs (crops/pages/clips) of a chapter count as
# done this many days after it was posted (itself or inside a posted merge),
# not retention's 14 (owner, 2026-11-19: "It should be free up the space").
LOW_DISK_WORK_DAYS = int(os.environ.get("LOW_DISK_WORK_DAYS", "3"))
_STORAGE_GUARD = {"last": None, "last_warn": 0.0}


def _storage_guard(now=None):
    """Keep the volume from filling. 1) A merged video set aside by unmerge
    goes to the Deleted bin after UNMERGED_BIN_HOURS (restorable there, as the
    auto-append path does since 2026-11-05). 2) While free space is under
    LOW_DISK_FREE_GB: the bin empties oldest-first, then GUARD_CATEGORIES go to
    the bin and are emptied the same way. Unposted, queued and posting videos
    are never touched (retention.plan's rules). Returns what it did."""
    import ingest as _i
    import retention as _ret
    import shutil as _sh
    now = now or time.time()
    root = _i.PROJECTS
    free = lambda: _sh.disk_usage(root).free / 1e9      # noqa: E731
    out = {"at": now, "free_gb_before": round(free(), 2), "binned": [], "purged": [], "retention": None}
    for n in sorted(os.listdir(root)):
        m = re.fullmatch(r"_unmerged_(.+)_(\d{9,11})", n)
        p = os.path.join(root, n)
        if not m or not os.path.isdir(p) or now - int(m.group(2)) < UNMERGED_BIN_HOURS * 3600:
            continue
        name = f"{m.group(1)}__{m.group(2)}"
        try:
            os.replace(p, os.path.join(_trash_root(), name))
            os.utime(os.path.join(_trash_root(), name))      # its days in the bin start now
            out["binned"].append(name)
        except OSError as e:
            print(f"[storage] could not bin {n}: {e}", flush=True)
    if free() < LOW_DISK_FREE_GB:
        out["purged"] += _purge_trash(now, min_free_gb=LOW_DISK_FREE_GB)
    if free() < LOW_DISK_FREE_GB:
        r = _ret.apply(root, list(GUARD_CATEGORIES), max_bytes=50 * 1024 ** 3, now=now,
                       queued=_retention_queued(),
                       environ={**os.environ, "RETENTION_WORK_DAYS": str(LOW_DISK_WORK_DAYS)})
        out["retention"] = {"items": len(r["items"]), "freed_bytes": r["freed_bytes"]}
        if r["items"]:
            out["purged"] += _purge_trash(now, min_free_gb=LOW_DISK_FREE_GB)
    out["free_gb_after"] = round(free(), 2)
    _STORAGE_GUARD["last"] = out
    if out["binned"] or out["purged"] or (out["retention"] or {}).get("items"):
        _ev("storage", f"disk guard: {len(out['binned'])} set-aside merged video(s) to the Deleted bin, "
                       f"{len(out['purged'])} bin item(s) emptied, "
                       f"{(out['retention'] or {}).get('items', 0)} old work folder(s) cleared — "
                       f"free {out['free_gb_before']} → {out['free_gb_after']} GB", "ok")
    if out["free_gb_after"] < LOW_DISK_FREE_GB and now - _STORAGE_GUARD["last_warn"] > 3600:
        _STORAGE_GUARD["last_warn"] = now
        _ev("storage", f"disk still low after clean-up: {out['free_gb_after']} GB free (wanted {LOW_DISK_FREE_GB}); "
                       "everything left is unposted or queued work — post, delete or grow the volume", "warn")
    return out


def _storage_guard_loop():
    while True:
        try:
            _storage_guard()
        except Exception as e:  # noqa
            print(f"[storage] guard failed: {e}", flush=True)
        time.sleep(STORAGE_GUARD_SECONDS)


def _delete_one_project(pid, why="deleted by you", to_bin=True):
    """Remove one project dir. Returns (ok, detail_or_reason, freed_mb).
    to_bin (default): moved to the Deleted bin (restorable for TRASH_DAYS);
    False: erased for good (automatic clean-up of posted chapters)."""
    import ingest as _ing
    import shutil as _sh
    if not pid or "/" in pid or ".." in pid or pid.startswith("_"):
        return False, "bad project id", 0.0
    pdir = os.path.join(_ing.PROJECTS, pid)
    if not os.path.isdir(pdir):
        return False, "unknown project", 0.0
    busy = _chapter_busy(pdir)
    if busy:
        return False, busy + " — stop it first", 0.0
    try:
        import publish_queue as _pqd
        if any(x["project"] == pid and x["status"] in ("queued", "posting") for x in _pqd.load(_ing.PROJECTS)["items"]):
            return False, "scheduled to post — take it off the queue first", 0.0
    except Exception:
        pass
    if os.path.abspath(pdir) == os.path.abspath(active_project_dir()):
        # the new studio opens whatever chapter you look at; move the studio
        # to another chapter instead of refusing (2026-10-04)
        others = sorted((p for p in os.listdir(_ing.PROJECTS) if p != pid and not p.startswith("_")
                         and os.path.exists(os.path.join(_ing.PROJECTS, p, "segments.json"))),
                        key=lambda p: -os.path.getmtime(os.path.join(_ing.PROJECTS, p, "segments.json")))
        if not others:
            return False, "this is the only chapter — it can't be deleted while open", 0.0
        activate_project(ActivateIn(id=others[0]))
    size = 0
    for root, _dirs, files in os.walk(pdir):
        for fn in files:
            try:
                size += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    meta0 = _read_json(os.path.join(pdir, "project.json")) or {}
    if meta0.get("kind") == "range":
        try:
            _release_merge_pieces(pdir, meta0)    # its chapters come back, not stranded
        except Exception as e:  # noqa
            print(f"[delete] releasing {pid}'s chapters failed: {e}", flush=True)
    try:
        _note_gone(pdir, why)
    except Exception as e:  # noqa — the record is a courtesy; never block a delete
        print(f"[gone] {pid}: {str(e)[:160]}", flush=True)
    if to_bin:
        name = f"{pid}__{int(time.time())}"
        os.replace(pdir, os.path.join(_trash_root(), name))
        try:
            os.utime(os.path.join(_trash_root(), name))   # its 14 days start now
            _purge_trash()
        except Exception:
            pass
        return True, "moved to Deleted (restorable for 14 days)", 0.0
    _sh.rmtree(pdir)
    return True, "deleted", round(size / 1e6, 1)


@app.post("/api/projects/delete")
def delete_project(body: ProjectDelIn):
    """Delete one project, or several at once from the Projects tab.

    Bulk is partial-success by design: one undeletable project (the open one)
    must not abort the rest, so every id gets its own result. The ACTIVE
    project is always refused — deleting the data the studio is serving would
    leave every route pointing at a missing directory.
    """
    ids = [i for i in (list(body.ids) + ([body.id] if body.id else [])) if i]
    seen, ordered = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            ordered.append(i)
    if not ordered:
        raise HTTPException(400, "no project id given")
    deleted, skipped, freed = [], [], 0.0
    for pid in ordered:
        ok, why, mb = _delete_one_project(pid)
        if ok:
            deleted.append(pid)
            freed += mb
        else:
            skipped.append({"id": pid, "reason": why})
    # a single-id call that failed should still surface as an error
    if len(ordered) == 1 and not deleted:
        code = 409 if "currently open" in skipped[0]["reason"] else (
            404 if skipped[0]["reason"] == "unknown project" else 400)
        raise HTTPException(code, skipped[0]["reason"])
    return {"ok": True, "deleted": deleted, "skipped": skipped,
            "freed_mb": round(freed, 1)}


class TrashIn(BaseModel):
    name: str


def _trash_item(name):
    if not name or "/" in name or ".." in name:
        raise HTTPException(400, "bad name")
    p = os.path.join(_trash_root(), name)
    if not os.path.isdir(p):
        raise HTTPException(404, "not in Deleted (it may have been emptied)")
    return p


@app.get("/api/trash")
def api_trash():
    """The Deleted tab: everything you deleted in the last 14 days."""
    import shutil as _sh
    _purge_trash()
    d = _trash_root()
    out = []
    for n in sorted(os.listdir(d), key=lambda n: -os.path.getmtime(os.path.join(d, n))):
        p = os.path.join(d, n)
        if not os.path.isdir(p):
            continue
        meta = _read_json(os.path.join(p, "project.json")) or {}
        pid = n.rsplit("__", 1)[0]
        at = os.path.getmtime(p)
        exports = []
        try:
            exports = [f for f in os.listdir(os.path.join(p, "exports")) if f.endswith(".mp4")]
        except OSError:
            pass
        out.append({"name": n, "project": pid, "title": _pretty(pid), "series": meta.get("series"),
                    "chapter": meta.get("chapter"), "kind": meta.get("kind") or "chapter",
                    "deleted_at": at, "days_left": max(0, -int(-(TRASH_DAYS - (time.time() - at) / 86400) // 1)),
                    "videos": len(exports), "mb": _dir_mb(p),
                    "posted": bool(_read_json(os.path.join(p, "publishes.json"))),
                    "can_restore": not os.path.exists(os.path.join(os.path.dirname(d), pid))})
    du = _sh.disk_usage(d)
    return {"items": out, "days": TRASH_DAYS, "free_gb": round(du.free / 1e9, 1),
            "note": f"Deleted items stay here {TRASH_DAYS} days (sooner if the disk runs low), then they're gone."}


@app.post("/api/trash/restore")
def api_trash_restore(body: TrashIn):
    """Bring a deleted chapter or merged video back exactly as it was."""
    import ingest as _ing
    p = _trash_item(body.name)
    pid = body.name.rsplit("__", 1)[0]
    dest = os.path.join(_ing.PROJECTS, pid)
    if os.path.exists(dest):
        raise HTTPException(409, f"{_pretty(pid)} exists again (made since) — delete or rename that one first")
    os.replace(p, dest)
    gone = _read_json(os.path.join(_ing.PROJECTS, GONE_NAME)) or {}
    if gone.pop(pid, None) is not None:
        with open(os.path.join(_ing.PROJECTS, GONE_NAME), "w", encoding="utf-8") as f:
            json.dump(gone, f, indent=1)
    meta = _read_json(os.path.join(dest, "project.json")) or {}
    if meta.get("kind") == "range":
        _remerge_pieces(dest, meta)          # its chapters go back inside it
    _ev("library", f"{_pretty(pid)}: restored from Deleted", "ok")
    return {"ok": True, "project": pid}


@app.post("/api/trash/purge")
def api_trash_purge(body: TrashIn):
    """Delete forever — this one can't be undone."""
    import shutil as _sh
    p = _trash_item(body.name)
    mb = _dir_mb(p)
    _sh.rmtree(p)
    _ev("library", f"{_pretty(body.name.rsplit('__', 1)[0])}: deleted forever ({mb} MB freed)", "warn")
    return {"ok": True, "freed_mb": mb}


class OrphanIn(BaseModel):
    apply: bool = False


@app.post("/api/ranges/release_orphans")
def api_release_orphans(body: OrphanIn):
    """Chapters still marked "merged" into a merged video that no longer
    exists (deleted before 2026-10-14) — dry run unless apply=true."""
    import ingest as _ing
    found = []
    for pid in sorted(os.listdir(_ing.PROJECTS)):
        cp = os.path.join(_ing.PROJECTS, pid)
        if pid.startswith("_") or not os.path.isdir(cp):
            continue
        revs = _read_json(os.path.join(cp, "reviews.json")) or {}
        for name, rv in revs.items():
            into = (rv or {}).get("merged_into") if isinstance(rv, dict) else None
            if (rv or {}).get("status") == "merged" and into and not os.path.isdir(os.path.join(_ing.PROJECTS, into)):
                found.append({"project": pid, "name": name, "merged_into": into})
                if body.apply:
                    revs[name] = {k: v for k, v in rv.items() if k not in ("status", "merged_into", "merged_at")}
                    if not revs[name]:
                        revs.pop(name)
        if body.apply and any(f["project"] == pid for f in found):
            with open(os.path.join(cp, "reviews.json"), "w", encoding="utf-8") as f:
                json.dump(revs, f, indent=2)
    if body.apply and found:
        _ev("library", f"released {len(found)} chapter video(s) from merged videos that were deleted", "ok")
    return {"applied": body.apply, "chapters": found}


@app.post("/api/render-missing")
def render_missing(force: bool = False):
    """Render any segment that lacks a clip, via render_segments.py --only.

    Gated by storyboard approval (D1): bulk render spend happens only after
    the storyboard has been reviewed — pass ?force=true to override."""
    if not force and not storyboard_approved():
        raise HTTPException(409, "storyboard not approved — review /storyboard "
                                 "first, or call with ?force=true")
    segs = load_segments()
    pdir = active_project_dir()
    missing = [s["seg_index"] for s in segs
               if s.get("user_included")
               and not os.path.exists(os.path.join(pdir, s.get("clip", "")))]
    if not any(s.get("user_included") for s in segs):
        raise HTTPException(400, "nothing is ticked for the final video — "
                                 "tick segments on /storyboard first")
    # P0 (Session 25): pre-render gate. The renderer now refuses a segment
    # whose audio does not fit its window, so catch it here with a useful
    # message instead of a mid-batch RuntimeError.
    _gate_timeline(missing, "render")
    done = []
    for i in missing:
        env = os.environ.copy()
        env["HF_WORKSPACE"] = pdir
        env["HF_AUDIO_DIR"] = _audio_dir()
        env["HF_PANELS_DIR"] = os.path.join(pdir, "crops")
        r = subprocess.run(
            [sys.executable, os.path.join(HF, "render_segments.py"),
             "--only", str(i)],
            capture_output=True, text=True, env=env)
        if r.returncode == 0:
            done.append(i)
    return {"ok": True, "rendered": done, "still_missing": len(missing) - len(done)}


# ================================================================ MVP-2
# Direct edits. The review UI's segments.json IS the editable state. Each edit
# snapshots segments.json (undo), mutates it, then re-renders ONLY the affected
# clip — segments are the isolation boundary (a clip contains its own beats'
# audio and plays sequentially in the concat), so no downstream clip is touched.

# Project wiring — derived from the loaded segments + env overrides. The panel
# dir comes from the segments' own panel_file paths; audio + descriptions match
# the chapter this workspace was built from.
def _panel_dir(pdir=None):
    segs = _segments_of(pdir) if pdir else load_segments()
    if segs and segs[0].get("panel_file"):
        return os.path.dirname(segs[0]["panel_file"])
    return os.path.join(RECAP, "..", "panel-split", "review_crops")

AUDIO_DIR = os.environ.get(
    "REVIEW_AUDIO_DIR", os.path.join(RECAP, "build_test", "tts_ch2"))
DESCRIPTIONS = os.environ.get(
    "REVIEW_DESCRIPTIONS",
    os.path.join(RECAP, "..", "panel-describe", "descriptions_ch2.json"))


def _audio_dir():
    """The chapter in use's audio folder (bound render, else the open chapter)."""
    d = os.path.join(active_project_dir(), "audio")
    return d if os.path.isdir(d) else AUDIO_DIR


def _descriptions_path():
    d = os.path.join(active_project_dir(), "descriptions.json")
    return d if os.path.exists(d) else DESCRIPTIONS


def init_active_project():
    global AUDIO_DIR, DESCRIPTIONS
    pid = get_active_project_id()
    if pid:
        import ingest
        proj = os.path.join(ingest.PROJECTS, pid)
        if os.path.exists(proj):
            AUDIO_DIR = os.path.join(proj, "audio")
            pdesc = os.path.join(proj, "descriptions.json")
            if os.path.exists(pdesc):
                DESCRIPTIONS = pdesc
            print(f"--- Restored persistent active project: {pid} ---", file=sys.stderr)


init_active_project()

VERSIONS = os.path.join(HERE, "versions")
os.makedirs(VERSIONS, exist_ok=True)

sys.path.insert(0, RECAP)
sys.path.insert(0, HF)


def _load_descriptions():
    try:
        with open(_descriptions_path(), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _snapshot(op="edit"):
    """Keep the board as it stands in the CHAPTER's own undo stack, so Undo
    walks back this edit. It used to go to one folder shared by every chapter
    that only the old page's /api/undo read: Undo on the Chapter page skipped
    picture swaps, line edits and ticks and rolled back an older edit instead
    (owner review, 2026-11-17)."""
    import storyboard_edit
    pdir = active_project_dir()
    if storyboard_edit._snapshot(pdir):
        storyboard_edit._name_snapshot(pdir, op)


def _epochs_path():
    return os.path.join(active_project_dir(), "clips", ".render_epochs.json")


def _load_epochs():
    try:
        with open(_epochs_path(), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _stamp_epoch(si):
    """Record which renderer version produced this clip."""
    import render_segments as rs
    d = _load_epochs()
    d[str(si)] = getattr(rs, "RENDER_EPOCH", 1)
    os.makedirs(os.path.dirname(_epochs_path()), exist_ok=True)
    tmp = _epochs_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, _epochs_path())


def needs_render(segs, pdir=None):
    """Segments whose clip is missing OR was made by an older renderer."""
    import render_segments as rs
    cur = getattr(rs, "RENDER_EPOCH", 1)
    pdir = pdir or active_project_dir()
    ep = _load_epochs()
    out = []
    for s in segs:
        clip = os.path.join(pdir, s.get("clip", ""))
        if not os.path.exists(clip) or ep.get(str(s["seg_index"]), 1) != cur:
            out.append(s["seg_index"])
    return out


import threading  # also imported further down; needed here first
_EPOCH_LOCK = threading.Lock()


def _rerender(seg, workdir=None):
    """Re-render one segment's clip from the (edited) seg dict.
    workdir: an isolated dir for the hyperframes page when clips render in
    parallel (they would otherwise share one index.html)."""
    import render_segments as rs
    rs.PANEL_DIR = _panel_dir()
    rs.WORK = active_project_dir()
    rs.CLIPS = os.path.join(rs.WORK, "clips")
    rs.ASSETS = os.path.join(rs.WORK, "assets")
    rs.ensure_project()
    rs.render_segment(seg, _audio_dir(), workdir=workdir)
    with _EPOCH_LOCK:          # read-modify-write of one shared json
        _stamp_epoch(seg["seg_index"])
    # thumbnail may be stale after a panel swap / re-crop — the filename is
    # keyed by framing, so clear EVERY thumb for this segment, not one name
    import glob
    for tp in glob.glob(os.path.join(active_project_dir(), "thumbnails",
                                     f"seg_{seg['seg_index']:03d}*.jpg")):
        try:
            os.remove(tp)
        except OSError:
            pass


@app.get("/api/segments/{seg_index}/candidates")
def candidates(seg_index: int, k: int = 8):
    """Top-K alternative panels for this segment, ranked by text similarity to
    its narration — the matcher's shortlist, so a swap is a click not a guess."""
    import matcher
    segs = load_segments()
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    if not seg:
        raise HTTPException(404, "segment not found")
    text = " ".join(b["text"] for b in seg.get("beats", []))
    panels = [p for p in _load_descriptions()
              if p.get("ok", True) and not matcher.is_junk_panel(p)]
    scored = []
    for p in panels:
        ptext = f"{p.get('visual_description','')} {p.get('ocr_text','')}"
        scored.append((matcher._lexical_sim(text, ptext), p))
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, p in scored[:k]:
        out.append({
            "panel_id": p["panel_id"],
            "score": round(score, 3),
            "current": p["panel_id"] == seg["panel_id"],
            "ocr": (p.get("ocr_text") or "")[:60],
            "desc": (p.get("visual_description") or "")[:80],
            "thumb_url": f"/panelimg/{p['panel_id']}?thumb=1",
        })
    return {"seg_index": seg_index, "current": seg["panel_id"], "candidates": out}


@app.get("/panelimg/{panel_id}")
def panelimg(panel_id: str, thumb: int = 0, project: str = ""):
    pdir = _media_pdir(project)
    path = os.path.join(_panel_dir(pdir if project else None), f"{os.path.basename(panel_id)}.png")
    if not os.path.exists(path):
        raise HTTPException(404, "panel not found")
    if not thumb:
        return FileResponse(path, media_type="image/png")
    t_dir = os.path.join(pdir, "thumbnails")
    os.makedirs(t_dir, exist_ok=True)
    tp = os.path.join(t_dir, f"panel_{panel_id}.jpg")
    if not os.path.exists(tp):
        try:
            subprocess.run(["ffmpeg", "-y", "-i", path, "-vf", "scale=160:-1",
                            "-frames:v", "1", tp], check=True, capture_output=True)
        except Exception:
            raise HTTPException(404, "thumb failed")
    return FileResponse(tp, media_type="image/jpeg")


@app.get("/segimg/{seg_index}")
def segimg(seg_index: int, full: int = 0, project: str = ""):
    """The frame the VIDEO shows for this segment, at full resolution.

    P2 (Session 25): /panelimg is keyed by PANEL and knows nothing about the
    crop, but crop_bbox_norm is a property of the SEGMENT — one panel can feed
    several segments with different crops. This route is the segment-accurate
    view the storyboard links to. `?full=1` returns the uncropped panel so the
    original art stays one click away.
    """
    pdir = _media_pdir(project)
    segs = _segments_of(pdir)
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    if not seg:
        raise HTTPException(404, "segment not found")
    src = seg.get("panel_file")
    if not src or not os.path.exists(src):
        raise HTTPException(404, "panel image not found")
    import panel_framing
    geom = panel_framing.geometry(src)
    rect = None if full else seg_crop_rect(seg)
    if full or (not rect and not panel_framing.rotation(seg) and (not geom or geom["exif_orientation"] == 1)):
        return FileResponse(src, media_type="image/png")
    c_dir = os.path.join(pdir, "thumbnails")
    os.makedirs(c_dir, exist_ok=True)
    out = os.path.join(c_dir, f"crop_{seg_index:03d}_{_thumb_key(seg)}.png")
    if not os.path.exists(out):
        try:
            _framed_panel(seg).save(out, format="PNG")
        except Exception as exc:
            raise HTTPException(422, "picture framing could not be prepared") from exc
    return FileResponse(out, media_type="image/png")


class SwapIn(BaseModel):
    panel_id: str


@app.post("/api/segments/{seg_index}/panel")
def swap_panel(seg_index: int, body: SwapIn):
    segs = load_segments()
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    if not seg:
        raise HTTPException(404, "segment not found")
    new_path = os.path.join(_panel_dir(), f"{body.panel_id}.png")
    if not os.path.exists(new_path):
        raise HTTPException(400, f"panel {body.panel_id} not found")
    _snapshot("swap picture")
    if seg["panel_id"] != body.panel_id:
        import panel_framing
        panel_framing.clear_picture_edits(seg)
    seg["panel_id"] = body.panel_id
    seg["panel_file"] = new_path
    _write_segments(segs)
    # The clip on disk still shows the OLD picture. Remove it before asking
    # for the re-render: when a render was already running the request used to
    # stop here with a 409, the swap saved and the old clip kept, so the final
    # video could ship the old picture (finalize only renders missing clips).
    import storyboard_edit
    storyboard_edit._stale(active_project_dir(), [seg_index])
    try:
        job = _start_render([seg_index])   # clip re-renders in background; preview is instant
    except HTTPException as e:
        if e.status_code != 409:
            raise
        job = None                         # the running render, or the next one, makes the missing clip
    return {"ok": True, "seg_index": seg_index, "panel_id": body.panel_id, "job": job}


# --- narration edit → re-TTS (REST; the google-cloud SDK import hangs) -----
GAP_SEC = 0.35  # inter-beat gap, matches tts.GAP_SEC


def _tts_key():
    # Production (Railway etc.) sets TTS_API_KEY as a real env var — no .env
    # file exists in the container, so check the environment FIRST. Only fall
    # back to reading a local .env (for bare local dev) if one is present, and
    # never crash with a raw FileNotFoundError if neither source has the key.
    env_key = os.environ.get("TTS_API_KEY")
    if env_key:
        return env_key
    dotenv_path = os.path.join(RECAP, "..", ".env")
    if os.path.exists(dotenv_path):
        for line in open(dotenv_path):
            if line.startswith("TTS_API_KEY"):
                return line.split("=", 1)[1].strip()
    return None


_TTS_VOICE = "Charon"
_TTS_CACHE_DIR = os.path.join(HERE, "projects", "_ttscache")


def _synth_rest(text, out_path, style=None, engine=None):
    """Synthesize one beat to MP3 in the voice its PROJECT is pinned to:
    Gemini 3.8 Flash TTS for projects voiced from 2026-10-02 on, the legacy
    Chirp voice for older ones (gemini_tts.engine_for_project). `engine` is
    that resolved config; when omitted, the active project's is used.

    E2: results are cached by content hash in projects/_ttscache, so a script
    edit re-synthesizes ONLY the sentences that actually changed and identical
    text across re-ingests costs nothing. Chirp keeps its original key
    (voice|text) so the lines already recorded stay reusable."""
    import base64, hashlib, shutil, ssl, urllib.request
    import speech_text
    import gemini_tts

    # What the narrator SAYS: no quotation marks, harsher profanity softened
    # (docs/craft_reconciliation.md §7g, owner decision Q4). Done before the
    # cache key, so a quote-only change to the script costs no new TTS.
    text = speech_text.speakable(text)
    os.makedirs(_TTS_CACHE_DIR, exist_ok=True)

    engine_cfg = engine or gemini_tts.engine_for_project(active_project_dir())
    provider = engine_cfg["provider"]
    voice, model = engine_cfg["voice"], engine_cfg["model"]
    chosen_style = style if style is not None else engine_cfg.get("style", "")

    if provider == "chirp":
        ck = hashlib.sha1(f"{gemini_tts.CHIRP_VOICE}|{text}".encode()).hexdigest()
    else:
        ck = hashlib.sha1(f"{provider}|{model}|{voice}|{chosen_style}|{text}".encode()).hexdigest()
    cached = os.path.join(_TTS_CACHE_DIR, f"{ck}.mp3")
    if os.path.exists(cached) and os.path.getsize(cached) > 0:
        shutil.copyfile(cached, out_path)
        return

    def _cache_put(src_bytes):
        # Atomic: lines are recorded in parallel, and another thread may be
        # copying this same cache file at this moment.
        try:
            tmp = "%s.%d.%d.tmp" % (cached, os.getpid(), threading.get_ident())
            with open(tmp, "wb") as f:
                f.write(src_bytes)
            os.replace(tmp, cached)
        except OSError:
            pass

    if not text or not text.strip():
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.5",
             "-acodec", "libmp3lame", "-b:a", "192k", out_path],
            check=True, capture_output=True
        )
        try:
            with open(out_path, "rb") as f:
                _cache_put(f.read())
        except Exception:
            pass
        return

    if provider == "gemini":
        try:
            with usage.gate("tts", len(text), model=model) as _m:
                info = gemini_tts.synth_gemini_tts(
                    text=text, out_path=out_path, cfg=engine_cfg,
                    style=chosen_style, voice=voice)
                _m.tokens(info["prompt_tokens"], info["audio_tokens"])
            with open(out_path, "rb") as f:
                _cache_put(f.read())
            return
        except Exception as e:
            # 2026-10-11 audit: this used to write 0.5 s of silence AND cache it
            # under the line's text — a spend-limit pause or an outage left that
            # line silent in every later render. Fail loudly; nothing is cached.
            print(f"[_synth_rest Gemini error on {repr(text[:60])}: {str(e)[:300]}]", flush=True)
            raise

    # Legacy Chirp voice (projects voiced before the switch)
    key = engine_cfg.get("api_key") or _tts_key()
    if not key:
        raise RuntimeError("TTS_API_KEY not set (checked env var and local .env)")
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    body = {"input": {"text": text},
            "voice": {"languageCode": "en-US", "name": gemini_tts.CHIRP_VOICE},
            "audioConfig": {"audioEncoding": "MP3"}}
    req = urllib.request.Request(
        f"https://texttospeech.googleapis.com/v1/text:synthesize?key={key}",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})

    def _call():
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            return base64.b64decode(json.load(r)["audioContent"])

    try:
        with usage.gate("tts", len(text), model=gemini_tts.CHIRP_MODEL):
            audio = _call()
        with open(out_path, "wb") as f:
            f.write(audio)
        _cache_put(audio)
    except Exception as e:
        print(f"[_synth_rest Chirp error on {repr(text[:60])}: {str(e)[:300]}]", flush=True)
        raise


def _recompute_timeline(segs):
    """Editor-aware timeline rebuild (storyboard v2). The VISUAL track is
    authoritative: each segment keeps its (possibly user-set) duration —
    including silent holds with no beats at all — and only grows when its
    narration audio genuinely overflows it. Per-beat durations are re-read
    from the actual audio files (which may be slice parts carrying an
    explicit "file"), so a re-TTS resizes exactly the segment it lives in,
    and everything downstream shifts by the difference."""
    import render_segments as rs
    t = 0.0
    for seg in segs:
        delta = round(t - seg.get("start", 0), 3)
        seg["start"] = round(t, 3)
        prev_end = None
        for b in seg["beats"]:
            gap = GAP_SEC if prev_end is None else max(0.0, round(b["start"] + delta, 3) - prev_end)
            # keep each beat's offset inside the segment, shifted with it;
            # first-beat lead-in is preserved via its original offset
            b["start"] = round(b["start"] + delta, 3) if prev_end is None else round(prev_end + gap, 3)
            a = os.path.join(_audio_dir(), b.get("file") or f"beat_{b['index']:03d}.mp3")
            dur = rs.ffprobe_dur(a) if os.path.exists(a) else round(b["end"] + delta - b["start"], 3)
            b["end"] = round(b["start"] + dur, 3)
            prev_end = b["end"]
        occupied = round((prev_end - seg["start"]), 3) if prev_end is not None else 0.0
        if not seg.get("dur") or seg["dur"] < occupied:
            seg["dur"] = round(occupied + (GAP_SEC if occupied else 2.5), 3)
        seg["end"] = round(seg["start"] + seg["dur"], 3)
        t = seg["end"]


class NarrationIn(BaseModel):
    beats: list   # [{"index": int, "text": str}, ...]


@app.post("/api/segments/{seg_index}/narration")
def edit_narration(seg_index: int, body: NarrationIn):
    import storyboard_edit
    segs = load_segments()
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    if not seg:
        raise HTTPException(404, "segment not found")
    _snapshot("edit line")
    edited = {e["index"]: e["text"].strip() for e in body.beats}
    # If any edited beat was SLICED across segments by a storyboard boundary
    # move, merge it back into one whole beat first — an edit always re-TTSes
    # the full sentence, and the re-slice (if wanted) is a new boundary move.
    for bi in list(edited):
        parts = [b for s in segs for b in s["beats"]
                 if b["index"] == bi and b.get("file")]
        if parts:
            storyboard_edit.coalesce_beat(active_project_dir(), bi)
    segs = load_segments()
    seg = next((s for s in segs if s["seg_index"] == seg_index), None)
    owner = seg if seg and any(b["index"] in edited for b in seg["beats"]) else \
        next((s for s in segs if any(b["index"] in edited for b in s["beats"])), None)
    if owner is None:
        raise HTTPException(404, "edited beat not found")
    # Record every changed line to a side file first and swap them in together:
    # a failure on the second line used to leave the first line's new recording
    # playing under its old text and timing.
    recorded = []
    try:
        for b in owner["beats"]:
            if b["index"] in edited and edited[b["index"]] and edited[b["index"]] != b["text"]:  # noqa: E501
                b["text"] = edited[b["index"]]
                b.pop("file", None)
                dest = os.path.join(_audio_dir(), f"beat_{b['index']:03d}.mp3")
                _synth_rest(b["text"], dest + ".new.mp3")
                recorded.append(dest)
    except Exception as e:
        for dest in recorded:
            try:
                os.remove(dest + ".new.mp3")
            except OSError:
                pass
        raise HTTPException(500, f"TTS failed: {e}")
    for dest in recorded:
        os.replace(dest + ".new.mp3", dest)
    _recompute_timeline(segs)          # new audio length ripples downstream
    _write_segments(segs)
    # the clip on disk still carries the OLD narration; finalize only renders
    # clips that are MISSING, so an edited-but-existing clip would ship stale.
    import storyboard_edit
    storyboard_edit._stale(active_project_dir(), [owner["seg_index"]])
    job = _start_render([owner["seg_index"]])
    return {"ok": True, "seg_index": owner["seg_index"], "dur": owner["dur"], "job": job}


# --- structural edits: reorder / split / merge --------------------------
# seg_index is a STABLE id (clips are named seg_<id>.mp4), so reordering never
# invalidates a clip — only the LIST ORDER (= play/concat order) changes.

def _clip_rel(seg):
    return f"clips/seg_{seg['seg_index']:03d}.mp4"


def _new_id(segs):
    return max((s["seg_index"] for s in segs), default=-1) + 1


class ReorderIn(BaseModel):
    order: list   # list of seg_index in the desired play order


@app.post("/api/segments/reorder")
def reorder(body: ReorderIn):
    segs = load_segments()
    by_id = {s["seg_index"]: s for s in segs}
    if sorted(body.order) != sorted(by_id):
        raise HTTPException(400, "order must be a permutation of all seg_index")
    _snapshot()
    segs = [by_id[i] for i in body.order]
    _recompute_timeline(segs)          # play order changed -> retime
    _write_segments(segs)              # clips unchanged; export re-concats in new order
    return {"ok": True, "order": body.order}


class SplitIn(BaseModel):
    after: int    # split this segment after its Nth beat (0-based, within segment)


@app.post("/api/segments/{seg_index}/split")
def split_segment(seg_index: int, body: SplitIn):
    segs = load_segments()
    pos = next((i for i, s in enumerate(segs) if s["seg_index"] == seg_index), None)
    if pos is None:
        raise HTTPException(404, "segment not found")
    seg = segs[pos]
    if not (0 <= body.after < len(seg["beats"]) - 1):
        raise HTTPException(400, "split point must leave a beat on each side")
    _snapshot()
    head_beats = seg["beats"][:body.after + 1]
    tail_beats = seg["beats"][body.after + 1:]
    seg["beats"] = head_beats
    tail = {
        "seg_index": _new_id(segs),
        "panel_id": seg["panel_id"], "panel_file": seg.get("panel_file"),
        "beats": tail_beats, "start": 0.0, "end": 0.0, "dur": 0.0,
    }
    tail["clip"] = _clip_rel(tail)
    segs.insert(pos + 1, tail)
    _recompute_timeline(segs)
    _write_segments(segs)
    job = _start_render([seg["seg_index"], tail["seg_index"]])  # both halves, background
    return {"ok": True, "new_seg_index": tail["seg_index"], "job": job}


class MergeIn(BaseModel):
    a: int        # keep this segment (its panel), absorb b's beats
    b: int        # must be the segment immediately after a in play order


@app.post("/api/segments/merge")
def merge_segments(body: MergeIn):
    segs = load_segments()
    ia = next((i for i, s in enumerate(segs) if s["seg_index"] == body.a), None)
    ib = next((i for i, s in enumerate(segs) if s["seg_index"] == body.b), None)
    if ia is None or ib is None:
        raise HTTPException(404, "segment not found")
    if ib != ia + 1:
        raise HTTPException(400, "can only merge two adjacent segments (b right after a)")
    _snapshot()
    a, b = segs[ia], segs[ib]
    a["beats"] = a["beats"] + b["beats"]   # a's panel spans all beats now
    segs.pop(ib)
    _recompute_timeline(segs)
    _write_segments(segs)
    job = _start_render([a["seg_index"]])   # merged clip re-renders in background
    return {"ok": True, "seg_index": a["seg_index"], "job": job}


@app.post("/api/undo")
def undo():
    """The old page's Undo. It restored the newest snapshot of ANY chapter into
    the open one; it is now the same per-chapter undo the Chapter page uses."""
    res = storyboard_undo()
    return {"ok": True, "restored": res.get("undid"), "n_segments": res.get("segments")}


# static SPA last so /api and /clip take precedence
# ======================================================================
#  LIVE IN-BROWSER PREVIEW  — play the composition HTML directly, so edits
#  preview INSTANTLY (no render). Same card-over-blurred-blowup + Ken Burns
#  look as the MP4, driven by one JS clock that switches the active segment
#  and syncs each beat's audio. MP4 render becomes export-only.
# ======================================================================

@app.get("/audio/{beat_index}")
def audio(beat_index: int):
    path = os.path.join(_audio_dir(), f"beat_{beat_index:03d}.mp3")
    if not os.path.exists(path):
        raise HTTPException(404, "audio not found")
    return FileResponse(path, media_type="audio/mpeg")


def build_preview_html(segs):
    """Self-contained full-timeline composition that PLAYS in the browser."""
    import html as _html
    total = round(sum(s["dur"] for s in segs), 3)
    layers, meta, audios = [], [], []
    tcur = 0.0
    for i, s in enumerate(segs):
        pid = s["panel_id"]
        img = f"/panelimg/{_html.escape(pid)}"
        dur = s["dur"]
        has_crop = s.get("crop_bbox_norm") is not None
        if has_crop:
            import sys
            if RECAP not in sys.path:
                sys.path.insert(0, RECAP)
            from shot_planner import get_crop_layout
            layout = get_crop_layout(s["crop_bbox_norm"], s.get("width"), s.get("height"))
            layers.append(
                f'<div class="seg" id="seg{i}" style="opacity:0">'
                f'<img class="bg" src="{img}" alt="">'
                f'<div class="veil"></div>'
                f'<div class="card">'
                f'<div class="crop-container" id="ci{i}" style="position:relative; overflow:hidden; width:{layout["w"]:.1f}px; height:{layout["h"]:.1f}px; border-radius:6px; background:#fff; box-shadow:0 30px 70px rgba(0,0,0,.38), 0 8px 20px rgba(0,0,0,.22);">'
                f'<img class="cardimg" src="{img}" style="position:absolute; width:{layout["scale_w"]}%; height:{layout["scale_h"]}%; left:{layout["left"]}%; top:{layout["top"]}%; max-width:none; max-height:none;" alt="">'
                f'</div>'
                f'</div>'
                f'</div>')
        else:
            layers.append(
                f'<div class="seg" id="seg{i}" style="opacity:0">'
                f'<img class="bg" src="{img}" alt="">'
                f'<div class="veil"></div>'
                f'<div class="card"><img class="cardimg" id="ci{i}" src="{img}" alt=""></div>'
                f'</div>')
        meta.append({"start": round(tcur, 3), "dur": dur,
                     "even": i % 2 == 0, "text": s["beats"][0]["text"] if s["beats"] else ""})
        for b in s["beats"]:
            a = os.path.join(_audio_dir(), f"beat_{b['index']:03d}.mp3")
            if os.path.exists(a):
                import render_segments as rs
                audios.append({"id": f"a{b['index']}", "idx": b["index"],
                               "start": round(b["start"], 3),
                               "dur": rs.ffprobe_dur(a)})
        tcur += dur
    audio_els = "\n".join(
        f'<audio id="{a["id"]}" src="/audio/{a["idx"]}" preload="auto"></audio>'
        for a in audios)
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:100%;height:100%;background:#0b0c10;overflow:hidden;font-family:system-ui}}
#stage{{position:absolute;inset:0;bottom:44px;background:#e8e6e3;overflow:hidden}}
.seg{{position:absolute;inset:0;transition:opacity .18s}}
.bg{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;
  filter:blur(42px) saturate(.5) brightness(1.08);transform:scale(1.18)}}
.veil{{position:absolute;inset:0;background:radial-gradient(ellipse at center,
  rgba(232,230,227,.25) 0%,rgba(232,230,227,.72) 100%)}}
.card{{position:absolute;inset:0;display:flex;align-items:center;justify-content:center}}
.cardimg{{max-width:46%;max-height:90%;object-fit:contain;border-radius:6px;background:#fff;
  box-shadow:0 30px 70px rgba(0,0,0,.38),0 8px 20px rgba(0,0,0,.22)}}
#bar{{position:absolute;left:0;right:0;bottom:0;height:44px;background:#15161c;
  display:flex;align-items:center;gap:10px;padding:0 12px;color:#cfd2dc;font-size:13px}}
#play{{cursor:pointer;background:#5b8cff;border:0;color:#fff;border-radius:6px;padding:6px 12px}}
#seek{{flex:1}} #tlabel{{font-variant-numeric:tabular-nums;min-width:96px}}
#cap{{position:absolute;left:0;right:0;bottom:52px;text-align:center;color:#111;
  font-size:14px;padding:0 20px;pointer-events:none}}
</style></head><body>
<div id="stage">{''.join(layers)}</div>
<div id="cap"></div>
<div id="bar"><button id="play">▶</button>
  <input id="seek" type="range" min="0" max="1000" value="0">
  <span id="tlabel">0.0 / {total:.1f}s</span></div>
{audio_els}
<script>
const SEGS={json.dumps(meta)}, AUD={json.dumps(audios)}, TOTAL={total};
let t=0, playing=false, t0=0, raf=null;
const $=id=>document.getElementById(id);
function fmt(x){{return x.toFixed(1)}}
function render(t){{
  let cap="";
  SEGS.forEach((s,i)=>{{
    const on = t>=s.start && t<s.start+s.dur;
    const el=$("seg"+i); el.style.opacity=on?1:0;
    if(on){{ const p=(t-s.start)/s.dur; const z=s.even?1+0.035*p:1.035-0.035*p;
      $("ci"+i).style.transform="scale("+z.toFixed(4)+")"; cap=s.text; }}
  }});
  $("cap").textContent=cap;
  // Audio plays ONLY while actually playing — never on open (render(0)),
  // never on scrub/seek, never on a timeline jump unless already playing.
  // (Previously render() started the first clip at t=0 on load = "autoplay".)
  AUD.forEach(a=>{{ const el=$(a.id); const on = playing && t>=a.start && t<a.start+a.dur;
    if(on){{ if(el.paused){{ try{{el.currentTime=Math.max(0,t-a.start)}}catch(e){{}} el.play().catch(()=>{{}}); }} }}
    else if(!el.paused) el.pause(); }});
  $("seek").value=Math.round(t/TOTAL*1000);
  $("tlabel").textContent=fmt(t)+" / "+fmt(TOTAL)+"s";
  try{{ parent.postMessage({{type:"pv-time", t:t, total:TOTAL, playing:playing}}, "*"); }}catch(e){{}}
}}
// let the parent (CapCut timeline) drive seek/playpause
window.addEventListener("message", e=>{{
  const m=e.data||{{}};
  if(m.type==="pv-seek"){{ pause(); t=Math.max(0,Math.min(TOTAL,m.t)); t0=performance.now()-t*1000; render(t); }}
  else if(m.type==="pv-playpause"){{ playing?pause():play(); }}
}});
function loop(now){{ t=(now-t0)/1000; if(t>=TOTAL){{t=TOTAL;pause();}} render(t); if(playing) raf=requestAnimationFrame(loop); }}
function play(){{ if(t>=TOTAL) t=0; playing=true; $("play").textContent="⏸"; t0=performance.now()-t*1000; raf=requestAnimationFrame(loop); }}
function pause(){{ playing=false; $("play").textContent="▶"; cancelAnimationFrame(raf); AUD.forEach(a=>{{const el=$(a.id); if(!el.paused)el.pause();}}); }}
$("play").onclick=()=>playing?pause():play();
$("seek").oninput=e=>{{ pause(); t=e.target.value/1000*TOTAL; t0=performance.now()-t*1000; render(t); }};
render(0);
</script></body></html>"""


@app.get("/api/preview")
def preview():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(build_preview_html(load_segments()))


# ======================================================================
#  NON-BLOCKING RE-RENDER  — edits return a job id immediately; the clip
#  re-renders in a background thread; the UI polls /api/jobs/{id}. The live
#  preview already reflects the edit instantly, so nothing blocks on render.
# ======================================================================
import threading
import uuid

JOBS = {}   # job_id -> {status: queued|running|done|error, done, total, error}


def _jobs_dir():
    import ingest as _ing
    d = os.path.join(_ing.PROJECTS, "_jobs")
    os.makedirs(d, exist_ok=True)
    return d


def _persist_job(job_id):
    """Mirror a render/export job record to disk so the Logs drawer and
    status polling survive container restarts (same guarantee ingest has)."""
    try:
        rec = dict(JOBS.get(job_id) or {})
        rec["job"] = job_id
        # A heartbeat on every write is what makes "is this job alive?"
        # answerable. Without it a worker killed mid-run leaves a record that
        # says "running" forever and nothing can tell it from real progress.
        rec["heartbeat"] = time.time()
        rec.setdefault("ts", rec["heartbeat"])
        JOBS.get(job_id, {}).update(
            {"heartbeat": rec["heartbeat"], "ts": rec["ts"]})
        tmp = os.path.join(_jobs_dir(), f"render_{job_id}.json.tmp")
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, os.path.join(_jobs_dir(), f"render_{job_id}.json"))
    except Exception:
        pass


# Clips rendered at once by the finalize and render jobs. Each clip is an
# independent mp4, so they parallelise cleanly; the box is 32 vCPU / 32 GB and
# a single clip peaked at ~5 vCPU (render_segments.py profile notes). Rollback
# without a deploy: RENDER_CLIP_PARALLEL=1 restores one-at-a-time.
def _clip_parallel():
    try:
        return max(1, min(8, int(os.environ.get("RENDER_CLIP_PARALLEL", 3))))
    except ValueError:
        return 3


def _render_clips(seg_indices, on_start, on_done, control=None):
    """Render clips up to _clip_parallel() at a time, in order.

    Everything that used to happen between clips still happens before EACH
    clip is handed out: the pause/stop gate, a fresh read of segments.json,
    and the per-clip timeline gate. The first failure stops new work; clips
    already rendering finish (their mp4s are valid), then the failure is
    raised — so a stop or a broken timeline never strands a half clip.
    """
    import concurrent.futures as cf
    n = _clip_parallel()
    pending, running, error = list(seg_indices), {}, None
    bound = active_project_dir()                 # pool threads render THIS chapter
    work = os.path.join(bound, ".render_work")
    with cf.ThreadPoolExecutor(max_workers=n) as ex:
        while pending or running:
            while pending and len(running) < n and error is None:
                try:
                    if control:
                        control()
                    si = pending[0]
                    seg = next((x for x in load_segments() if x["seg_index"] == si), None)
                    if seg is not None:
                        _gate_timeline([si], "render")
                except BaseException as e:   # stop / pause-then-stop / gate
                    error = e
                    break
                pending.pop(0)
                if seg is None:
                    on_done(si)
                    continue
                on_start(si)
                wd = os.path.join(work, f"seg_{si:03d}") if n > 1 else None
                running[ex.submit(_bound_call, bound, _rerender, seg, wd)] = si
            if not running:
                break
            done, _ = cf.wait(running, return_when=cf.FIRST_COMPLETED)
            for f in done:
                si = running.pop(f)
                if f.exception() is not None:
                    error = error or f.exception()
                else:
                    on_done(si)
    if error is not None:
        raise error


_FINALIZE_LOCK = threading.Lock()


def _run_finalize_job(job_id):
    """The APPROVE chain (user contract): render every ticked-but-missing
    clip, then export the final narrated MP4 — one job, visible progress.
    Bound to its own chapter, so the owner can open and edit others meanwhile."""
    import ingest as _ing
    pid = JOBS[job_id].get("project")
    pdir = os.path.join(_ing.PROJECTS, pid) if pid else active_project_dir()
    try:
        _ensure_work_local(pdir, why=" for its render")
    except Exception as e:  # noqa — no files, no render: say why instead of a half render
        JOBS[job_id].update(status="error", error=str(e)[:300])
        return
    with _FINALIZE_LOCK, _bind_project(pdir):
        _do_run_finalize_job(job_id)


def _do_run_finalize_job(job_id):
    import time
    usage.set_job(job_id)          # a re-voice counts under this render, not "unknown"
    j = JOBS[job_id]
    j["status"] = "running"
    j["stage"] = "render"
    _persist_job(job_id)
    _fname = _pretty(j.get("project") or "")
    _ev("render", f"{_fname} approved → render + export")
    try:
        pdir = active_project_dir()
        segs = load_segments()
        ticked = video_segments(segs)
        missing = needs_render(ticked, pdir)
        # Same pre-render gate as /api/render-missing, over every ticked seg
        # (the export gates all of them anyway). Without it the job died on
        # the renderer's own check at the first bad clip, after spending
        # render time on the ones before it, and named only that one fault.
        _gate_timeline([s["seg_index"] for s in ticked], "render")
        j["total"] = len(missing)
        j["done"] = 0

        def started(si):
            j["current_seg"] = si
            _persist_job(job_id)

        def finished(si):
            j["done"] += 1
            _persist_job(job_id)

        # Owner, 2026-10-04: approving applies the CURRENT studio voice. A
        # chapter voiced before the voice/style was changed is re-voiced first
        # (cached lines cost nothing), re-timed, and its clips re-rendered.
        nv = 0 if j.get("keep_voice") else _revoice_if_outdated(pdir, j, job_id)
        if nv:
            _ev("render", f"{_fname}: re-voiced {nv} lines in the studio voice")
            segs = load_segments()
            ticked = video_segments(segs)
            missing = needs_render(ticked, pdir)
            j["stage"] = "render"
            j["total"] = len(missing)
            j["done"] = 0
            _persist_job(job_id)
        # N clips at a time; each is gated against the timeline as it is
        # when its turn comes, and nothing is written back (358-lab-claude
        # seg 66: the old loop re-saved a stale copy after every clip).
        # 2026-10-13: this job never passed its pause/stop gate, so ⏸ / ■ / ▶ on
        # an Approve → render did nothing and it kept going ("pausing" forever)
        gate = lambda: _control_gate(JOBS, job_id, _persist_job)
        _render_clips(missing, started, finished, control=gate)
        gate()                                  # last chance before the export
        j["stage"] = "export"
        j["current_seg"] = None
        _persist_job(job_id)
        speed = _studio.export_speed()
        res = _do_export(speed)
        j["export"] = res.get("output")
        j["url"] = res.get("url")
        j["status"] = "done"
        j["ended"] = time.time()
        _ld = res.get("loudness") or {}
        j["loudness"] = _ld
        _ev("render", f"{_fname} exported → {res.get('output')} ({speed}x"
                      + (f", loudness {_ld['before']} → {_ld['target']:g} LUFS" if _ld.get("applied") else
                         f", loudness unchanged: {_ld.get('why')}" if _ld else "") + ")", "ok")
        threading.Thread(target=_after_export, args=(pdir, res.get("output")), daemon=True).start()
    except JobCancelled as e:
        j["status"] = "cancelled"
        j["error"] = str(e)
        j["ended"] = time.time()
        _ev("render", f"{_fname}: render stopped by you — the clips already made are kept", "warn")
    except HTTPException as e:
        j["status"] = "error"
        j["error"] = str(e.detail)
    except Exception as e:  # noqa
        j["status"] = "error"
        j["error"] = str(e)
    if j.get("status") == "error":
        j["ended"] = time.time()
        _ev("render", f"{_fname} render failed: {str(j.get('error'))[:160]}", "error")
    _persist_job(job_id)


def _voice_outdated(pdir):
    """The studio default voice record, if this chapter was voiced in a
    different voice or style; else None."""
    import gemini_tts
    import ingest as _ing
    want = gemini_tts.load_default(_ing.PROJECTS)
    if not want:
        return None
    try:
        have = gemini_tts.engine_for_project(pdir)
    except Exception:
        return None
    key = lambda r: (r.get("provider"), r.get("voice"), (r.get("style") or "").strip())
    return want if key(want) != key(have) else None


def _voice_label(rec):
    if not rec:
        return "unknown voice"
    if rec.get("provider") == "chirp":
        return "legacy Chirp voice"
    st = (rec.get("style") or "").strip()
    return f"{rec.get('voice')}, " + (f"style “{st[:40]}{'…' if len(st) > 40 else ''}”" if st else "no style")


def _revoice_plan(pdir):
    """What approving would re-record, and what it would cost, before any
    file is touched. None when the chapter is already in the studio voice."""
    import gemini_tts
    want = _voice_outdated(pdir)
    if not want:
        return None
    try:
        have = gemini_tts.engine_for_project(pdir)
    except Exception:
        have = None
    try:
        with open(os.path.join(pdir, "segments.json"), encoding="utf-8") as f:
            segs = json.load(f)
    except (OSError, ValueError):
        segs = []
    texts = [b.get("text") or "" for s in segs for b in s.get("beats", []) if (b.get("text") or "").strip()]
    model = want.get("model") or ""
    est = sum(usage._est_cost("tts", len(t), model) for t in texts)
    spent = float(usage.daily_summary().get("est_cost_usd") or 0.0)
    cap = float(usage.daily_cap())
    return {"from": _voice_label(have), "to": _voice_label(want), "lines": len(texts),
            "est_usd": round(est, 3), "spent_today": round(spent, 3), "cap": cap,
            "fits": spent + est <= cap}


def _revoice_engine(want):
    import gemini_tts
    if want.get("provider") == "chirp":
        key = gemini_tts.env_any_case("TTS_API_KEY")
        if not key:
            raise RuntimeError("TTS_API_KEY is not set")
        return gemini_tts._chirp_cfg(key)
    key = gemini_tts.env_any_case("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    return {"provider": "gemini", "api_key": key, "model": want.get("model") or gemini_tts.DEFAULT_MODEL,
            "voice": want.get("voice") or gemini_tts.DEFAULT_VOICE, "style": want.get("style", "")}


def _revoice_if_outdated(pdir, j, job_id):
    """Re-record every line in the studio voice, re-time, mark clips stale.
    Returns the number of lines re-voiced (0 = already current).

    All-or-nothing (owner, 2026-10-05: ch.30 failed on the daily cap after the
    pin and timeline had already been rewritten): the budget is checked first,
    new lines are recorded to a side folder, and only when every line is in
    are the pin, the audio and the timeline swapped in. A failure leaves the
    chapter exactly as it was, still in its own voice."""
    import shutil
    import gemini_tts
    import storyboard_edit
    want = _voice_outdated(pdir)
    if not want:
        return 0
    plan = _revoice_plan(pdir) or {}
    if not plan.get("fits", True):
        left = max(0.0, plan["cap"] - plan["spent_today"])
        raise RuntimeError(
            f"the studio voice changed ({plan['from']} → {plan['to']}), so all {plan['lines']} lines "
            f"need re-recording, about ${plan['est_usd']:.2f} — but only ${left:.2f} of today's "
            f"${plan['cap']:.0f} budget is left. Nothing was changed. Render with the chapter's own "
            f"voice (free), or try again after midnight ET.")
    eng = _revoice_engine(want)
    seg_path = os.path.join(pdir, "segments.json")
    with open(seg_path, "rb") as f:
        seg_backup = f.read()
    try:
        segs = load_segments()
        for bi in sorted({b["index"] for s in segs for b in s["beats"] if b.get("file")}):
            storyboard_edit.coalesce_beat(pdir, bi)       # sliced lines are re-recorded whole
        segs = load_segments()
        # Which segment lengths were automatic (old narration + the standard gap)?
        # Those re-fit the new audio; a length set by hand is kept. Without this a
        # faster voice would leave dead air in every segment (the visual track is
        # authoritative in _recompute_timeline and only ever grows).
        auto_fit = set()
        for sg in segs:
            if sg["beats"]:
                occ = max(b["end"] for b in sg["beats"]) - sg.get("start", 0)
                if abs(sg.get("dur", 0) - (occ + GAP_SEC)) <= 0.6:
                    auto_fit.add(sg["seg_index"])
        beats = [b for s in segs for b in s["beats"] if (b.get("text") or "").strip()]
        j.update(stage="revoice", total=len(beats), done=0,
                 note=f"re-recording in the studio voice ({_voice_label(want)})")
        _persist_job(job_id)
        adir = os.path.join(pdir, "audio")
        side = os.path.join(adir, ".revoice")
        shutil.rmtree(side, ignore_errors=True)
        os.makedirs(side, exist_ok=True)

        def one(b):
            if j.get("control") == "stop":
                raise JobCancelled("stopped by you while re-voicing")
            _synth_rest(b["text"], os.path.join(side, f"beat_{b['index']:03d}.mp3"), engine=eng)
            j["done"] = j.get("done", 0) + 1

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(usage.carry(one), beats))
    except Exception:
        with open(seg_path, "wb") as f:                 # back to how it was
            f.write(seg_backup)
        shutil.rmtree(os.path.join(pdir, "audio", ".revoice"), ignore_errors=True)
        raise
    # Every line is in: swap it all at once.
    for b in beats:
        b.pop("file", None)
        os.replace(os.path.join(side, f"beat_{b['index']:03d}.mp3"),
                   os.path.join(adir, f"beat_{b['index']:03d}.mp3"))
    shutil.rmtree(side, ignore_errors=True)
    vid = "chirp:Charon" if want.get("provider") == "chirp" else "gemini:" + str(want.get("voice"))
    gemini_tts._write_json(os.path.join(pdir, gemini_tts.PIN_FILE),
                           gemini_tts.parse_choice(vid, want.get("style")))
    for sg in segs:
        if sg["seg_index"] in auto_fit:
            sg["dur"] = 0              # re-fit to the new narration
    _recompute_timeline(segs)
    _write_segments(segs)
    storyboard_edit._stale(pdir, [s["seg_index"] for s in segs])
    _persist_job(job_id)
    return len(beats)


def _run_render_job(job_id, seg_indices):
    import ingest as _ing
    j = JOBS[job_id]
    pdir = os.path.join(_ing.PROJECTS, j["project"]) if j.get("project") else active_project_dir()
    try:
        _ensure_work_local(pdir, why=" for its render")
    except Exception as e:  # noqa
        j.update(status="error", error=str(e)[:300])
        return
    # one render at a time: an edit's clip re-render waits for another
    # chapter's render, alive (heartbeat) and stoppable while it waits
    while not _FINALIZE_LOCK.acquire(timeout=15):
        j["heartbeat"] = time.time()
        j["note"] = "waits for the other chapter's render to finish"
        if j.get("control") == "stop" or j.get("status") == "cancelled":
            j.update(status="cancelled", error=j.get("error") or "stopped before it started")
            return
    try:
        if j.get("control") == "stop" or j.get("status") == "cancelled":
            j.update(status="cancelled", error=j.get("error") or "stopped before it started")
            return
        j["note"] = ""
        seg_indices = list(j.get("seg_indices") or seg_indices)
        j["total"] = len(seg_indices)
        with _bind_project(pdir):
            _run_render_job_bound(job_id, seg_indices)
    finally:
        _FINALIZE_LOCK.release()


def _run_render_job_bound(job_id, seg_indices):
    JOBS[job_id]["status"] = "running"
    try:
        # Refuse up front with every timing fault, not mid-batch with one.
        _gate_timeline(seg_indices, "render")
        def finished(si):
            JOBS[job_id]["done"] += 1
        # pause/stop + a fresh per-clip timeline gate before each clip;
        # N at a time; no stale write-back.
        _render_clips(seg_indices, lambda si: None, finished,
                      control=lambda: _control_gate(JOBS, job_id, _persist_job))
        JOBS[job_id]["status"] = "done"
    except JobCancelled as e:
        JOBS[job_id]["status"] = "cancelled"
        JOBS[job_id]["error"] = str(e)
        _persist_job(job_id)
    except HTTPException as e:
        JOBS[job_id]["status"] = "error"
        JOBS[job_id]["error"] = str(e.detail)
    except Exception as e:  # noqa
        JOBS[job_id]["status"] = "error"
        JOBS[job_id]["error"] = str(e)


def _active_render_for_project(project):
    """A render already in flight for this project, if any.

    Ingest has had this guard since the folder-race bug; render never did, so
    a second render could be started on top of a first and both would write
    the same clips directory. That is how one project ended up with a 9-hour
    zombie and a second job stuck at 0 of 59.
    """
    _sweep_stalled_jobs()
    for jid, j in JOBS.items():
        if (j.get("project") == project
                and j.get("status") in ("queued", "running")):
            return jid
    return None


def _start_render(seg_indices):
    project = os.path.basename(active_project_dir().rstrip("/"))
    existing = _active_render_for_project(project)
    if existing and JOBS[existing].get("status") == "queued" and "seg_indices" in JOBS[existing]:
        ex = JOBS[existing]                      # still waiting: add these clips to it
        ex["seg_indices"] = sorted(set(ex["seg_indices"]) | set(seg_indices))
        ex["total"] = len(ex["seg_indices"])
        return existing
    if existing:
        raise HTTPException(
            409, f"a render is already running for {project} (job {existing}). "
                 f"Wait for it, or stop it first — starting a second render "
                 f"writes the same clips and neither finishes cleanly.")
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"status": "queued", "done": 0, "total": len(seg_indices),
                    "seg_indices": seg_indices, "error": None,
                    "project": project, "ts": time.time(),
                    "heartbeat": time.time()}
    threading.Thread(target=_run_render_job, args=(job_id, seg_indices),
                     daemon=True).start()
    return job_id


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    j = JOBS.get(job_id)
    if not j:  # restart-proof: fall back to the persisted record
        p = os.path.join(_jobs_dir(), f"render_{job_id}.json")
        if os.path.exists(p):
            return json.load(open(p))
        raise HTTPException(404, "job not found")
    return j


STALL_SECONDS = float(os.environ.get("JOB_STALL_SECONDS", 1800))
STOP_GRACE_SECONDS = float(os.environ.get("JOB_STOP_GRACE_SECONDS", 120))


def _sweep_stalled_jobs():
    """Retire jobs whose worker is gone, WITHOUT waiting for a restart.

    Observed 2026-09-22: two renders on the-extras-academy-survival-guide were
    still marked "running" — one for 9.2 hours after the operator pressed STOP
    (control="stop", never acknowledged), and a second at 0 of 59 clips for
    1.9 hours. Nothing could retire them, because the only sweep ran at boot
    and no deploy had happened since.

    Two rules:
      - control="stop" is honoured cooperatively by a LIVE worker. If the
        worker has not checked in within STOP_GRACE_SECONDS, it is not alive,
        so the stop is applied here instead of hanging forever.
      - any running job silent for STALL_SECONDS is declared dead.

    Runs on every job listing, so the system heals itself while the operator
    is looking at it rather than at the next deploy.
    """
    now = time.time()
    swept = []
    d = _jobs_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return swept
    for fn in names:
        # Render records only. Chapter (ingest) records share this folder but
        # carry no heartbeat and their "ts" is the creation time, so any chapter
        # still being made 30 minutes after it was queued was rewritten "error"
        # here on every job listing; a restart in that window then dropped it
        # as "worker is gone" (found 2026-11-13). Chapters are settled by the
        # ingest worker and the boot sweep.
        if not fn.endswith(".json") or not fn.startswith("render_"):
            continue
        fp = os.path.join(d, fn)
        try:
            rec = json.load(open(fp))
        except Exception:
            continue
        if rec.get("status") not in ("running", "queued"):
            continue
        last = rec.get("heartbeat") or rec.get("ts") or 0
        age = now - last
        stopping = rec.get("control") == "stop"
        if stopping and age > STOP_GRACE_SECONDS:
            rec["status"] = "cancelled"
            rec["error"] = ("stopped by the operator; the worker did not "
                            "acknowledge, so the job was retired here")
        elif age > STALL_SECONDS:
            rec["status"] = "error"
            rec["error"] = (f"no progress for {age/60:.0f} minutes — the worker "
                            f"is gone (restart, crash, or killed mid-run). "
                            f"Cached work is kept; re-submit to resume.")
        else:
            continue
        jid = rec.get("job") or fn[:-5].replace("render_", "")
        try:
            json.dump(rec, open(fp, "w"))
        except Exception:
            continue
        if jid in JOBS:
            JOBS[jid].update({"status": rec["status"], "error": rec["error"]})
        swept.append(jid)
    if swept:
        print(f"[sweep] retired {len(swept)} dead job(s): {swept}", flush=True)
    return swept


@app.get("/api/jobs")
def jobs_recent(limit: int = 20):
    """Recent render/export job records (persisted; restart-proof) for the
    Logs drawer — newest first."""
    _sweep_stalled_jobs()
    recs = []
    d = _jobs_dir()
    for f in os.listdir(d):
        if f.startswith("render_") and f.endswith(".json"):
            fp = os.path.join(d, f)
            try:
                rec = json.load(open(fp))
            except Exception:
                continue
            # Fall back to the file's own mtime when the record carries no ts.
            # Sorting a missing timestamp as 0 buried every lab run at the
            # bottom of the list, where `limit` then cut it off entirely.
            if not rec.get("ts"):
                try:
                    rec["ts"] = os.path.getmtime(fp)
                    rec["ts_inferred"] = True
                except OSError:
                    rec["ts"] = 0
            recs.append(rec)
    recs.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    return {"jobs": recs[:limit]}


def _project_label(project_dir):
    """Series + chapter for a project, read from its own project.json.

    An export is identified by WHAT IT IS — "Overgeared Ch.339" — not by the
    slug its folder happens to have or the timestamp it happened to be written
    at. The drawer used to lead with the filename, which is the one string that
    tells you least about which manhwa you are looking at.
    """
    try:
        with open(os.path.join(project_dir, "project.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"series": "", "chapter": "", "title": "", "part": ""}
    series = (meta.get("series") or "").strip()
    chapter = str(meta.get("chapter") or "").strip()
    title = series + (f" Ch.{chapter}" if chapter else "")
    return {"series": series, "chapter": chapter,
            "title": title or os.path.basename(project_dir.rstrip("/")),
            "part": str(meta.get("part") or "").strip()}


@app.get("/api/exports")
def list_exports():
    """Every exported MP4 for the ACTIVE project: series/chapter, name, size,
    created (ET), duration — the Exports drawer's data source."""
    import subprocess as sp
    from datetime import datetime
    from zoneinfo import ZoneInfo
    prune_exports()
    active_pid = os.path.basename(active_project_dir().rstrip("/"))
    out = []
    for pid, d in _all_export_dirs():
        label = _project_label(os.path.dirname(d))
        cache_p = os.path.join(d, ".durations.json")
        try:
            cache = json.load(open(cache_p))
        except Exception:
            cache = {}
        for f in sorted(os.listdir(d)):
            if not f.endswith(".mp4"):
                continue
            p = os.path.join(d, f)
            st = os.stat(p)
            key = f + str(int(st.st_mtime))
            if key not in cache:
                try:
                    cache[key] = round(float(sp.check_output(
                        ["ffprobe", "-v", "error", "-show_entries",
                         "format=duration", "-of", "csv=p=0", p],
                        text=True).strip()), 1)
                except Exception:
                    cache[key] = None
            age_d = (time.time() - st.st_mtime) / 86400.0
            try:                       # Phase A: review verdict per export
                _rs = review_state(os.path.dirname(d), f)
            except Exception:
                _rs = {"status": "review_pending", "superseded": False}
            out.append({
                "name": f, "project": pid, "size_mb": round(st.st_size / 1e6, 1),
                "series": label["series"], "chapter": label["chapter"],
                "title": label["title"], "part": label["part"],
                "review_status": _rs.get("status"),
                "superseded": _rs.get("superseded"),
                "review_url": f"/review?project={pid}&name={f}",
                "duration": cache[key],
                "created": datetime.fromtimestamp(
                    st.st_mtime, ZoneInfo("America/New_York")
                ).strftime("%b %d %I:%M %p ET"),
                "mtime": st.st_mtime,
                "age_days": round(age_d, 2),
                "expires_in_days": max(0, round(EXPORT_RETENTION_DAYS - age_d, 2)),
                "active_project": pid == active_pid,
                "url": f"/export/{f}?project={pid}"})
        try:
            json.dump(cache, open(cache_p, "w"))
        except Exception:
            pass
    out.sort(key=lambda e: e["mtime"], reverse=True)
    return {"exports": out, "retention_days": EXPORT_RETENTION_DAYS}


# ======================================================================
#  CHAPTER-URL INGESTION  — drop a chapter link, run the whole pipeline
#  (scrape→split→describe→narrate→voice→match→segment) as a background job
#  with live stage progress, then activate it in the studio.
# ======================================================================
INGEST = {}   # job_id -> {stage, pct, msg, status, error, project, url, ts}
# Ingest job status is ALSO persisted to a small JSON file per job on the
# volume, so the Logs tab and status polling survive a container restart
# (in-memory INGEST is lost on restart; the files are not).
import ingest as _ingest_mod
_JOBS_DIR = os.path.join(_ingest_mod.PROJECTS, "_jobs")
os.makedirs(_JOBS_DIR, exist_ok=True)


def _persist_ingest(job_id):
    try:
        INGEST[job_id]["updated"] = time.time()
        with open(os.path.join(_JOBS_DIR, f"{job_id}.json"), "w") as f:
            json.dump(INGEST[job_id], f)
    except Exception:
        pass


class JobCancelled(Exception):
    """Raised inside a worker when the operator pressed stop."""


# Jobs are cooperative, not preemptive: a worker only notices pause/stop when
# it next reports progress. For an ingest that is between pipeline steps; for a
# render it is between clips. So a stop lands within seconds, not instantly —
# an in-flight Gemini call or ffmpeg render finishes first. Anything stronger
# would mean killing the process, which is exactly the restart that has cost
# this project two paid ingests.
_PAUSE_POLL = 0.5
_PAUSE_MAX = 3600.0


def _control_gate(store, job_id, persist=None):
    """Honour pause/stop for a running job. Raises JobCancelled on stop."""
    rec = store.get(job_id)
    if not rec:
        return
    if rec.get("control") == "stop":
        raise JobCancelled("stopped by user")
    waited = 0.0
    while rec.get("control") == "pause" and waited < _PAUSE_MAX:
        if rec.get("status") != "paused":
            rec["status"] = "paused"
            if persist:
                persist(job_id)
        time.sleep(_PAUSE_POLL)
        waited += _PAUSE_POLL
        if rec.get("control") == "stop":
            raise JobCancelled("stopped by user")
    if rec.get("status") == "paused":
        rec["status"] = "running"
        if persist:
            persist(job_id)


def _load_ingest(job_id):
    """In-memory first, else the durable file (survives restart)."""
    if job_id in INGEST:
        return INGEST[job_id]
    p = os.path.join(_JOBS_DIR, f"{job_id}.json")
    if os.path.exists(p):
        try:
            return json.load(open(p))
        except Exception:
            return None
    return None


def _all_ingest_jobs():
    """Every ingest job (in-memory + persisted), newest first."""
    jobs = {}
    if os.path.isdir(_JOBS_DIR):
        for f in os.listdir(_JOBS_DIR):
            if f.endswith(".json"):
                try:
                    j = json.load(open(os.path.join(_JOBS_DIR, f)))
                    jobs[f[:-5]] = j
                except Exception:
                    pass
    jobs.update(INGEST)  # in-memory is freshest
    out = [{"job": k, **v} for k, v in jobs.items()]
    out.sort(key=lambda j: j.get("ts", 0), reverse=True)
    return out


RESUME_MAX = 2              # restarts a single ingest may survive
RESUME_WINDOW = 6 * 3600    # older orphans are written off as before


def _settle_written_off(job_id, error):
    """A chapter written off at startup must also fail in autopilot's ledger.
    It used to stay "queued" there, which counts as made: the chapter was never
    tried again and showed as "in line" for good (found 2026-11-13)."""
    try:
        import autopilot as _apm
        import ingest as _ing
        _apm.on_job_end(_ing.PROJECTS, job_id, "error", error)
    except Exception as e:  # noqa — the sweep itself must not fail
        print(f"[boot] {job_id}: could not settle the autopilot ledger: {e}", flush=True)


def _sweep_orphaned_ingest_jobs():
    """E1: a server restart (deploy, env-var change, crash) kills the ingest
    thread but leaves its persisted status 'running' forever — a mystery-dead
    job (observed: da7cfaaddceb, killed mid-narrate by a redeploy, polled as
    'running' for 40+ minutes). On boot, mark every persisted running/queued
    job as aborted with an explicit reason. Cached stage artifacts survive in
    the project dir, so re-submitting the same URL resumes cheaply."""
    n = 0
    try:
        for fn in os.listdir(_JOBS_DIR):
            if not fn.endswith(".json"):
                continue
            p = os.path.join(_JOBS_DIR, fn)
            try:
                j = json.load(open(p))
            except Exception:
                continue
            if j.get("status") in ("queued", "paused", "pausing") and j.get("control") != "stop":
                # Not running when the server stopped, so nothing was lost
                # (owner, 2026-10-06: a paused 182 and a waiting 183 were written
                # off by a deploy). Queued ones wait their turn ("held"); paused
                # ones come back paused (re-queued with control=pause).
                if j.get("status") == "queued":
                    j["status"] = "held"
                    j["msg"] = "waiting its turn after a server restart; it starts by itself"
                else:
                    j["status"] = "interrupted"
                    j["control"] = "pause"
                    j["msg"] = "paused (kept across a server restart) — press Resume to continue"
                json.dump(j, open(p, "w"))
                n += 1
                continue
            if j.get("status") == "running":
                # 2026-10-03 (owner: resume after restarts, manual ingests
                # too): a job cut off recently is marked 'interrupted' and
                # re-queued at startup with its cached stages, at most
                # RESUME_MAX times. Older or owner-stopped ones are written
                # off exactly as before.
                age = time.time() - (j.get("updated") or j.get("ts") or 0)
                if (age < RESUME_WINDOW and j.get("control") != "stop"
                        and j.get("resumes", 0) < RESUME_MAX):
                    j["status"] = "interrupted"
                    j["msg"] = "cut off by a server restart — resuming from cached stages"
                else:
                    j["status"] = "error"
                    j["error"] = ("aborted by server restart (deploy/env change) — "
                                  "re-submit the chapter URL to resume from cached stages"
                                  + (" (already resumed %d times)" % j.get("resumes", 0)
                                     if j.get("resumes", 0) >= RESUME_MAX else ""))
                    _settle_written_off(j.get("job") or fn[:-5], j["error"])
                json.dump(j, open(p, "w"))
                n += 1
    except FileNotFoundError:
        pass
    if n:
        print(f"[boot] marked {n} orphaned ingest job(s) as aborted", flush=True)


_sweep_orphaned_ingest_jobs()


def _active_ingest_for_url(url, variant=""):
    """Return the job_id of a running/queued job for this URL's project, if any
    — so submitting the same chapter twice reuses the one job (no double spend,
    no folder race). A saved version is a different project folder, so it is
    matched on (chapter, version), not the chapter alone."""
    pid = _ingest_mod.project_id(url, variant)
    for jid, j in INGEST.items():
        if j.get("status") in ("queued", "running") and \
                _ingest_mod.project_id(j.get("url", ""), j.get("variant", "")) == pid:
            return jid
    return None


def _ev(kind, msg, level="info", **f):
    try:
        import events
        events.emit(kind, msg, level, **f)
    except Exception:
        pass


def _pretty(url_or_pid, variant=""):
    """'murim-psychopath_44-img' / a chapter URL -> 'Murim Psychopath ch.44 (img)'."""
    import ingest as _i
    try:
        if "://" in (url_or_pid or ""):
            series, ch = _i.parse_series_chapter(url_or_pid)
        else:
            series, _, ch = (url_or_pid or "").rpartition("_")
            ch, _, variant = ch.partition("-") if not variant else (ch, "", variant)
        name = _i.to_title_case(_i.clean_series_slug(series))
        return f"{name} ch.{ch}" + (f" ({variant})" if variant else "")
    except Exception:
        return url_or_pid or "(unknown)"


def _run_ingest_job(job_id, url, fresh=False, engine="gemini", variant="",
                    direct=None):
    import ingest
    INGEST[job_id]["status"] = "running"
    INGEST[job_id].pop("fresh", None)        # used once it starts: a later resume continues, it does not start over
    _persist_ingest(job_id)
    who = "autopilot" if INGEST[job_id].get("source") == "autopilot" else "ingest"
    name = _pretty(url, variant)
    _ev(who, f"{name} → started")
    last = {"stage": None}
    try:                     # an idle chapter's pages/crops/voice may wait in Drive: the run reuses them
        import ingest as _ing_wo
        _wdir = os.path.join(_ing_wo.PROJECTS, _ing_wo.project_id(url, variant))
        if os.path.isdir(_wdir):
            _ensure_work_local(_wdir, why=" for its run")
    except Exception as e:  # noqa — the run re-downloads what it lacks; say so
        _ev(who, f"{name}: work files could not be fetched back from Drive — {str(e)[:160]}", "warn")

    def progress(stage, msg, pct):
        # the one place an ingest can be paused or stopped
        _control_gate(INGEST, job_id, _persist_ingest)
        INGEST[job_id].update(stage=stage, msg=msg, pct=pct)
        _persist_ingest(job_id)
        if stage != last["stage"]:
            last["stage"] = stage
            _ev(who, f"{name} → {stage}")
        if str(msg).startswith(("Image check", "Researching", "Series research")):
            _ev(who, f"{name}: {msg}")

    try:
        # Autopilot chapters run on Gemini's Flex tier (half price, may queue);
        # a manual ingest stays on Standard so it is not slowed down.
        tier = (os.environ.get("AUTOPILOT_TIER", "flex")
                if INGEST[job_id].get("source") == "autopilot" else "")
        meta = ingest.run_ingest(url, progress, job_id=job_id, fresh=fresh,
                                 engine=engine, variant=variant, direct=direct, tier=tier,
                                 lean=bool(INGEST[job_id].get("lean")),
                                 # a re-run of one step, or a job being continued, keeps the
                                 # panels its descriptions were made from
                                 keep_source=(INGEST[job_id].get("source") == "rerun"
                                              or bool(INGEST[job_id].get("resumed"))))
        INGEST[job_id].update(status="done", project=meta, pct=100)
        if isinstance(meta, dict) and meta.get("id"):     # title/description/tags while making
            threading.Thread(target=_prepare_publish, args=(project_dir_for(meta["id"]), DRAFT),
                             daemon=True).start()
    except JobCancelled as e:
        INGEST[job_id].update(status="cancelled", error=str(e))
    except subprocess.CalledProcessError as e:
        INGEST[job_id].update(status="error",
                              error=(e.stderr or str(e))[-400:])
    except usage.UsageCapExceeded as e:
        # Owner rule (2026-10-03): a cap hit PAUSES the chapter until the
        # spend day resets (midnight ET); the scheduler resumes it first.
        INGEST[job_id].update(status="budget_paused", paused_day=usage._today(),
                              error=f"paused: a usage limit was reached ({e}) — resumes after "
                                    f"midnight ET, or raise the limit in Settings → Spending and press Resume")
    except Exception as e:  # noqa
        INGEST[job_id].update(status="error", error=str(e))
    INGEST[job_id]["ended"] = time.time()
    _persist_ingest(job_id)
    _after_ingest(job_id)
    st = INGEST[job_id].get("status")
    cost = _job_cost(job_id)
    if st == "done":
        _ev(who, f"{name} done → Projects: Ready for review · ${cost:.2f}", "ok")
    elif st == "budget_paused":
        _ev(who, f"{name} paused by the spend cap — resumes after midnight ET", "warn")
    elif st == "cancelled":
        _ev(who, f"{name} stopped by you", "warn")
    else:
        _ev(who, f"{name} failed: {(INGEST[job_id].get('error') or '')[:160]}", "error")


def _job_cost(job_id):
    """Tracked AI spend of one job, from the usage call log."""
    total = 0.0
    try:
        with open(usage.LOG_PATH, encoding="utf-8") as f:
            for line in f:
                if job_id not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("job_id") == job_id:
                    total += e.get("est_cost_usd") or 0.0
    except FileNotFoundError:
        pass
    return round(total, 4)


def _after_ingest(job_id):
    """Every ingest end: keep the autopilot ledger in step, remember finished
    chapters (never re-made), and run the free story check on a new chapter.
    Never raises — bookkeeping must not turn a finished ingest into an error."""
    rec = INGEST.get(job_id) or {}
    status = rec.get("status")
    threading.Timer(2.0, lambda: (_trim_line(), _fill_line())).start()   # next chapter's turn
    try:
        import autopilot as _ap
        root = _ingest_mod.PROJECTS
        entry = _ap.on_job_end(root, job_id, status, rec.get("error"),
                               _job_cost(job_id) if status == "done" else None)
        if status == "done" and entry is None and not rec.get("variant"):
            import providers as _prov
            url = rec.get("url") or ""
            key = _prov.canonical_key(_prov.describe(url)["series_key"])
            ch = _ingest_mod.parse_series_chapter(url)[1]
            _ap.remember_done(root, _ap.ledger_key(key, ch), series_id=None,
                              chapter=ch, project=(rec.get("project") or {}).get("id"),
                              job=job_id)
    except Exception as e:  # noqa
        print(f"[autopilot] ledger update failed for {job_id}: {e}", flush=True)
    if status == "done" and rec.get("source") == "hand":
        _hand_auto_render(job_id, rec)
    if status == "done" and rec.get("project"):
        def _check(pid=rec["project"].get("id")):
            try:
                rep = _validator.validate(os.path.join(_ingest_mod.PROJECTS, pid),
                                          review={}, mode="rules")
                INGEST[job_id]["check"] = {"findings": len(rep.get("findings") or []),
                                           "status": rep.get("status")}
                _persist_ingest(job_id)
            except Exception as e:  # noqa
                print(f"[autopilot] story check failed for {pid}: {e}", flush=True)
        threading.Thread(target=_check, daemon=True).start()


def _hand_auto_render(job_id, rec):
    """A hand-over's voice + board job finished: queue the chapter's render in
    its own voice, as POST /api/render-queue/add {keep_voice: true} would (same
    checks: board finished, not inside a posted video, not busy). Found
    2026-11-21: the hand job stops at the board and the render had to be
    queued by hand (Dark Mage 111-recut waited ~70 min). Never raises."""
    try:
        pid = _job_pid(rec)
        if not pid:
            return
        r = render_queue_add(RenderQueueIn(projects=[pid], keep_voice=True))
        if r.get("added"):
            _ev("render", f"{_pretty(pid)}: written by hand and voiced → render queued by itself", "ok")
        else:
            why = "; ".join(s.get("reason") or "" for s in r.get("skipped") or []) or "not added"
            _ev("render", f"{_pretty(pid)}: written by hand and voiced, render NOT queued: {why}", "warn")
    except Exception as e:  # noqa
        print(f"[hand] {job_id}: render not queued: {e}", flush=True)


# ---------------------------------------------------------- ingest queue
# Bulk-ingesting from the Tracker must run ONE chapter at a time. Firing five
# concurrent ingests would multiply API pressure on a pipeline that already
# broke once by hitting a rate limit (Session 27 embeddings), and would race
# on the shared active-project state.
_QUEUE = []
_QUEUE_LOCK = threading.Lock()
_QUEUE_RUNNING = False
# 2026-11-14: several chapters at once, when asked for. INGEST_WORKERS (default
# 1 = exactly the behaviour above). What makes more than one safe now:
#   * money: every paid call holds its cost before it runs (usage.gate), so
#     chapters running together cannot pass the daily cap between them;
#   * the two stages that return results through module variables run one
#     chapter at a time (ingest._STAGE_LOCKS);
#   * one chapter is never made by two workers at once (_QUEUE_BUSY).
# Renders have their own queue and are not affected.
_QUEUE_ACTIVE = 0
_QUEUE_BUSY = set()


def _ingest_workers():
    try:
        return max(1, min(8, int(os.environ.get("INGEST_WORKERS", "1"))))
    except ValueError:
        return 1


def _queue_key(url, variant=""):
    """What must not be made twice at once: the project the link (and
    variant) builds."""
    try:
        return _ingest_mod.project_id(url, variant or "")
    except Exception:  # noqa — fall back to the link itself
        return (url or "").strip().rstrip("/").lower() + "|" + (variant or "")


def _queue_take():
    """Under _QUEUE_LOCK: the first queued job whose chapter is not already
    being made, or None."""
    for i, q in enumerate(_QUEUE):
        if _queue_key(q[1], q[4]) not in _QUEUE_BUSY:
            return _QUEUE.pop(i)
    return None


def _queue_wake():
    """Start workers for queued chapters, up to INGEST_WORKERS."""
    global _QUEUE_ACTIVE, _QUEUE_RUNNING
    start = 0
    with _QUEUE_LOCK:
        runnable = sum(1 for q in _QUEUE if _queue_key(q[1], q[4]) not in _QUEUE_BUSY)
        while _QUEUE_ACTIVE < _ingest_workers() and start < runnable:
            _QUEUE_ACTIVE += 1
            start += 1
        _QUEUE_RUNNING = _QUEUE_ACTIVE > 0
    for _ in range(start):
        threading.Thread(target=_queue_worker, daemon=True).start()


def _queue_worker():
    global _QUEUE_RUNNING, _QUEUE_ACTIVE
    while True:
        with _QUEUE_LOCK:
            job = _queue_take()
            if job is None:
                _QUEUE_ACTIVE -= 1
                _QUEUE_RUNNING = _QUEUE_ACTIVE > 0
                return
            job_id, url, fresh, engine, variant, direct = job
            key = _queue_key(url, variant)
            _QUEUE_BUSY.add(key)
        try:
            rec = INGEST.get(job_id) or {}
            if rec.get("control") == "stop" or rec.get("status") in ("cancelled", "held"):
                continue                       # dequeued before it ever started
            try:
                _run_ingest_job(job_id, url, fresh, engine=engine,
                                variant=variant, direct=direct)
            except Exception as e:             # a worker crash must not kill the queue
                import traceback
                print(f"[queue] {job_id}: worker crashed: {type(e).__name__}: {e}\n{traceback.format_exc()}",
                      flush=True)
                try:
                    _ev("ingest", f"{job_id}: the queue worker crashed ({type(e).__name__}: {str(e)[:160]})", "error")
                except Exception:
                    pass
        finally:
            with _QUEUE_LOCK:
                _QUEUE_BUSY.discard(key)
            _queue_wake()                      # a chapter that waited for this one may start


def _enqueue_ingest(url, fresh=False, engine="gemini", variant="", direct=None,
                    source="manual", job_id=None, control="run", why="", lean=False):
    """Queue an ingest. With job_id, RE-queue that existing job (resume after a
    stop, a restart or a budget pause) so its history stays one record."""
    global _QUEUE_RUNNING
    old = _load_ingest(job_id) if job_id else None
    if old:
        rec = dict(old)
        rec.update(stage="queued", msg=why or "waiting for its turn (resumed)",
                   status="queued", error=None, control=control)
        rec.pop("ended", None)
        # "Make again from scratch" rides with the job until it starts: a job
        # held for its turn, or waiting when the server restarted, used to be
        # re-queued as a plain run and reported "done" on the old script.
        fresh = fresh or bool(rec.get("fresh"))
        # a job that is being continued keeps the panels it already described
        rec["resumed"] = True
        INGEST[job_id] = rec
    else:
        job_id = uuid.uuid4().hex[:12]
        INGEST[job_id] = {"stage": "queued", "pct": 0, "msg": "waiting for its turn",
                          "status": "queued", "error": None, "project": None,
                          "url": url, "ts": time.time(), "control": "run",
                          "engine": engine, "variant": variant, "direct_speech": direct,
                          "source": source}
        if lean:                         # experiment switch, rides with the job
            INGEST[job_id]["lean"] = True
        if fresh:
            INGEST[job_id]["fresh"] = True
    _persist_ingest(job_id)
    with _QUEUE_LOCK:
        # the engine rides with the job — it used to be dropped here, so any
        # QUEUED ingest (every Tracker ingest) silently ran Gemini.
        # One entry per job: a second Resume (or a resume racing the line
        # filler) used to queue the same chapter twice, and the worker then
        # ran it again after it had finished (found 2026-11-13).
        if not any(q[0] == job_id for q in _QUEUE):
            _QUEUE.append((job_id, url, fresh, engine, variant, direct))
    _queue_wake()
    return job_id


# ---- chapters written by hand: only the voice is paid (hand_made.py) --------
# Owner, 2026-11-18: "can't you handle everything so the only thing we need to
# pay for is voice?" The studio downloads and cuts the chapter; the writer (a
# person, or an agent looking at the panels) sends what each panel shows and
# the spoken lines; the studio records the voice and builds the board.
class HandPrepareIn(BaseModel):
    url: str
    variant: str = ""
    allow_duplicate: bool = False   # remake a chapter that was made and removed, on purpose (as /api/ingest)


_HAND_PREPARING = set()


def _hand_dir(pid, must_exist=True):
    import ingest as _ing
    if not pid or "/" in pid or ".." in pid or pid[:1] in (".", "_"):
        raise HTTPException(400, "bad chapter id")
    d = os.path.join(_ing.PROJECTS, pid)
    if must_exist and not os.path.isdir(d):
        raise HTTPException(404, "unknown chapter: prepare it first (POST /api/hand/prepare)")
    return d


def _hand_live_job(pid):
    for jid, j in list(INGEST.items()):
        if j.get("status") in ("queued", "running", "paused", "pausing") and _job_pid(j) == pid:
            return jid
    return None


def _hand_prepare_run(url, pid, pdir, variant):
    import hand_made as _hm
    base = {"url": url, "variant": variant, "at": time.time()}

    def say(msg):
        try:
            _hm.prep_save(pdir, {**base, "state": "preparing", "msg": str(msg)[:200]})
        except OSError:
            pass
    try:
        with usage.scope(job_id="hand:" + pid, stage="split", project=pid):
            res = _hm.prepare(url, pdir, slug=pid, say=say)
        _hm.prep_save(pdir, {**base, **res, "state": "ready", "ready_at": time.time(),
                             "msg": f"{res['n_panels']} panels from {res['n_pages']} pages"})
        _ev("ingest", f"{_pretty(pid)}: prepared to be written by hand ({res['n_panels']} panels from "
                      f"{res['n_pages']} pages, nothing paid)", "ok")
    except Exception as e:  # noqa
        _hm.prep_save(pdir, {**base, "state": "failed", "error": str(e)[:300]})
        _ev("ingest", f"{_pretty(pid)}: could not be prepared to be written by hand: {str(e)[:200]}", "warn")
        try:                                  # an autopilot pick for the writer: one strike, as a failed ingest
            _autopilot.writer_prepare_failed(_ingest_mod.PROJECTS, pid, str(e))
        except Exception as e2:  # noqa
            print(f"[hand] {pid}: autopilot ledger not updated: {e2}", flush=True)
    finally:
        _HAND_PREPARING.discard(pid)


@app.post("/api/hand/prepare")
def api_hand_prepare(body: HandPrepareIn):
    """Download a chapter and cut it into panels so it can be written by hand.
    Free: the paid check of the cuts is not made."""
    import hand_made as _hm
    import ingest as _ing
    url = (body.url or "").strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "please give a full chapter URL (http/https)")
    variant = (body.variant or "").strip().lower()
    if variant and not _ing.VARIANT_RE.match(variant):
        raise HTTPException(400, "version must be 1-16 lowercase letters, digits or dashes (e.g. hand)")
    pid = _ing.project_id(url, variant)
    pdir = _hand_dir(pid, must_exist=False)
    if _hand_live_job(pid):
        raise HTTPException(409, "this chapter is being made right now")
    if pid in _HAND_PREPARING:
        return {"ok": True, "chapter": pid, "state": "preparing", "existing": True}
    if os.path.exists(os.path.join(pdir, "segments.json")):
        raise HTTPException(409, "this chapter already has a board. Send a new script for it (POST /api/hand/"
                                 f"{pid}) or save a version beside it (\"variant\").")
    if not variant and not body.allow_duplicate and not os.path.isdir(pdir):
        made = _already_made(url)
        if made:
            raise HTTPException(409, f"ch.{made[1]} of this series is already made — {made[2]}. "
                                     "Save a version beside it (\"variant\") to write it by hand.")
    _HAND_PREPARING.add(pid)
    _hm.prep_save(pdir, {"url": url, "variant": variant, "at": time.time(), "state": "preparing",
                         "msg": "waiting to start"})
    threading.Thread(target=_hand_prepare_run, args=(url, pid, pdir, variant), daemon=True).start()
    return {"ok": True, "chapter": pid, "state": "preparing"}


# ---- the writer's queue (owner, 2026-11-21: autopilot engine "agent") --------
# Declared before /api/hand/{pid} so "queue" is not taken for a chapter id.
def _hand_live_projects():
    return {_job_pid(j) for j in list(INGEST.values())
            if j.get("status") in ("queued", "running", "paused", "pausing")}


def _hand_writer_busy():
    """Chapters a writer holds: claimed, or handed over (hand.json written)."""
    import hand_made as _hm
    root = _ingest_mod.PROJECTS
    busy = set(_hm.claims(root))
    for e in _autopilot.load(root)["ledger"].values():
        if e.get("status") == _autopilot.WRITER and e.get("project") and \
                _hm.is_hand(os.path.join(root, e["project"])):
            busy.add(e["project"])
    return busy


def _ap_hand_prepare(url):
    """Autopilot engine "agent": prepare its pick for the writer (free). A
    chapter already cut and waiting is not downloaded again."""
    import hand_made as _hm
    pid = _ingest_mod.project_id(url, "")
    pdir = os.path.join(_ingest_mod.PROJECTS, pid)
    if pid in _HAND_PREPARING or (os.path.isdir(pdir) and
                                  (_hm.prep_load(pdir) or {}).get("state") in ("ready", "preparing")):
        return pid
    try:
        return api_hand_prepare(HandPrepareIn(url=url, variant=""))["chapter"]
    except HTTPException as e:
        raise ValueError(str(e.detail))


@app.get("/api/hand/queue")
def api_hand_queue():
    """For the writer to poll: chapters cut and waiting for a hand-over (oldest
    first), ones whose hand-over built no board, ones being prepared and ones
    whose prepare failed recently. "next" is the oldest unclaimed one."""
    import hand_made as _hm
    root = _ingest_mod.PROJECTS
    picked = {e.get("project") for e in _autopilot.load(root)["ledger"].values()
              if e.get("status") == _autopilot.WRITER}
    q = _hm.queue(root, live=_hand_live_projects(), picked=picked, skipped=_autopilot.skipped_projects(root))
    for rows in q.values():
        for r in rows:
            r["name"] = _pretty(r["chapter_id"])
    nxt = next((r["chapter_id"] for r in q["waiting"] if not r["claim"]), None)
    st = _autopilot.settings(root)
    return {**q, "next": nxt, "counts": {k: len(v) for k, v in q.items()},
            "engine": st.get("engine"), "claim_hours": _hm.CLAIM_S / 3600,
            "how": ("GET /api/hand/<chapter> for the panels and the brief; POST /api/hand/queue/claim "
                    "{\"chapter\": id, \"by\": your name} first so no other writer takes it (runs out after "
                    f"{_hm.CLAIM_S // 3600} h; {{\"release\": true}} gives it back); POST /api/hand/<chapter> "
                    "hands it over: the voice is recorded and the chapter renders by itself.")}


class HandClaimIn(BaseModel):
    chapter: str = ""
    pid: str = ""                 # same as chapter
    by: str = ""
    release: bool = False


@app.post("/api/hand/queue/claim")
def api_hand_claim(body: HandClaimIn):
    """Claim a waiting chapter for one writer (409 when another writer holds
    it), or give it back with release=true."""
    import hand_made as _hm
    pid = (body.chapter or body.pid or "").strip()
    pdir = _hand_dir(pid)
    root = _ingest_mod.PROJECTS
    if body.release:
        return {"ok": True, "chapter": pid, "released": _hm.claim_release(root, pid)}
    if (_hm.prep_load(pdir) or {}).get("state") != "ready":
        raise HTTPException(409, "this chapter is not prepared (GET /api/hand/queue lists the ones waiting)")
    if os.path.exists(os.path.join(pdir, "segments.json")) or _hand_live_job(pid):
        raise HTTPException(409, "this chapter is already made or being made")
    try:
        c = _hm.claim(root, pid, body.by)
    except _hm.HandError as e:
        raise HTTPException(409, str(e))
    return {"ok": True, **c, "undo": "POST /api/hand/queue/claim {\"chapter\": id, \"release\": true}"}


class HandSkipIn(BaseModel):
    chapter: str = ""
    why: str = ""
    undo: bool = False


@app.post("/api/hand/skip")
def api_hand_skip(body: HandSkipIn):
    """Mark a chapter as having no source of its own (owner, 2026-11-23: Damn
    Reincarnation 85 and 91 repeat the chapter before). It leaves the writer's
    queue, autopilot never picks it again, and merges step over it, so
    81-90 is one video without 85. undo=true clears the mark."""
    try:
        out = _autopilot.skip_chapter(_ingest_mod.PROJECTS, body.chapter, body.why, undo=body.undo)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, **out, "undo": "POST /api/hand/skip {\"chapter\": id, \"undo\": true}"}


@app.get("/api/hand/{pid}")
def api_hand_status(pid: str):
    """Where a hand-written chapter stands, its panels, and how to write it."""
    import hand_made as _hm
    import ingest as _ing
    pdir = _hand_dir(pid)
    prep = _hm.prep_load(pdir) or {}
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    try:
        hand = _hm.load(pdir)
        hand_err = None
    except _hm.HandError as e:
        hand, hand_err = None, str(e)
    state = prep.get("state") or ("ready" if os.path.isdir(os.path.join(pdir, "crops")) else "unknown")
    if hand and state == "ready":
        state = "written"
    url = prep.get("url") or meta.get("url") or ""
    out = {"chapter": pid, "state": state, "url": url, "msg": prep.get("msg"),
           "error": prep.get("error") or hand_err, "job": _hand_live_job(pid),
           "prepared": {k: prep.get(k) for k in ("n_pages", "n_panels", "scrape_warning", "ready_at") if k in prep},
           "written": ({"at": hand.get("at"), "by": hand.get("by"), "lines": len(hand["lines"]),
                        "panels_shown": len({ln["panel"] for ln in hand["lines"]}),
                        "packaging": bool(hand.get("packaging"))} if hand else None),
           "voice_only": usage.voice_only(pid), "made": bool(meta.get("n_segments")),
           "guide": _hm.GUIDE}
    if state in ("ready", "written"):
        _ensure_work_quiet(pdir, ("pages", "crops"), " for writing by hand")   # an idle chapter's panels wait in Drive
        out["panels"] = [{**p, "picture": f"/api/hand/{pid}/panel/{p['panel_id']}"} for p in _hm.panel_listing(pdir)]
        series = {}
        try:
            import series_bible as _sb
            import series_pack as _sp
            s_raw, ch = _ing.parse_series_chapter(url)
            pack = _sp.load(_ing.PROJECTS, _ing.clean_series_slug(s_raw)) or {}
            bible = _sb.load_series_bible(s_raw, pdir=pdir) or {}
            series = {"title": pack.get("title_en") or _ing.to_title_case(_ing.clean_series_slug(s_raw)),
                      "spoken_alias": _sp.spoken_alias(pack, ch), "chapter": ch,
                      "cast": [{k: c.get(k) for k in ("name", "aliases", "pronouns", "role", "looks") if c.get(k)}
                               for c in (bible.get("characters") or []) if isinstance(c, dict)][:40]}
            out["writing"] = _hm.writing_brief(
                bible, series["title"], series["spoken_alias"],
                _hm.previous_script(_ing.PROJECTS, _ing.clean_series_slug(s_raw), ch))
        except Exception as e:  # noqa — the panels are what matters
            series = {"error": str(e)[:160]}
        out["series"] = series
    return out


@app.get("/api/hand/{pid}/panel/{panel_id}")
def api_hand_panel(pid: str, panel_id: str):
    path = os.path.join(_hand_dir(pid), "crops", os.path.basename(panel_id) + ".png")
    if not os.path.exists(path):
        _ensure_work_quiet(_hand_dir(pid), ("crops",), " for writing by hand")
    if not os.path.exists(path):
        raise HTTPException(404, "panel not found")
    return FileResponse(path, media_type="image/png")


@app.post("/api/hand/{pid}")
def api_hand_write(pid: str, body: dict):
    """Hand over a chapter's descriptions and spoken lines. The studio then
    records the voice (the only paid step) and builds the board."""
    import hand_made as _hm
    pdir = _hand_dir(pid)
    prep = _hm.prep_load(pdir) or {}
    if prep.get("state") == "preparing" or pid in _HAND_PREPARING:
        raise HTTPException(409, "this chapter is still being prepared")
    if _hand_live_job(pid):
        raise HTTPException(409, "this chapter is being made right now; send the script again when it has finished")
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    url = prep.get("url") or meta.get("url") or ""
    if not re.match(r"^https?://", url):
        raise HTTPException(409, "this chapter has no source link on record: prepare it first (POST /api/hand/prepare)")
    try:                     # its panels are checked and then made from: bring them back from Drive first
        _ensure_work_local(pdir, why=" for its hand-over")
    except Exception as e:  # noqa
        raise HTTPException(409, f"this chapter's panels are in Drive and could not be fetched back: {str(e)[:200]}")
    rec, problems = _hm.validate(pdir, body)
    if problems:
        return JSONResponse({"ok": False, "problems": problems[:60], "n_problems": len(problems)}, status_code=422)
    variant = prep.get("variant") if "variant" in prep else (meta.get("variant") or "")
    again = os.path.exists(os.path.join(pdir, "script.txt"))
    _hm.save(pdir, rec)
    # a script that replaces one: the old script, voice and board are put away
    # first; lines that did not change are not recorded again (voice cache)
    job = _enqueue_ingest(url, fresh=again, variant=variant or "", source="hand")
    try:                     # an autopilot pick: the job now carries its ledger entry; the claim is done
        _autopilot.writer_handed(_ingest_mod.PROJECTS, pid, job)
        _hm.claim_release(_ingest_mod.PROJECTS, pid)
    except Exception as e:  # noqa — bookkeeping must not refuse a hand-over
        print(f"[hand] {pid}: autopilot ledger / claim not updated: {e}", flush=True)
    _ev("ingest", f"{_pretty(pid)}: script written by hand received ({len(rec['lines'])} lines on "
                  f"{len({ln['panel'] for ln in rec['lines']})} panels) — only the voice is paid", "ok")
    return {"ok": True, "job": job, "chapter": pid, "lines": len(rec["lines"]), "replaced": again}


@app.delete("/api/hand/{pid}")
def api_hand_remove(pid: str):
    """Give the chapter back to the paid pipeline (its next run describes and
    writes it with the models). The hand-over is kept in the chapter's _revisions."""
    import hand_made as _hm
    pdir = _hand_dir(pid)
    if _hand_live_job(pid):
        raise HTTPException(409, "this chapter is being made right now")
    gone = _hm.remove(pdir)
    if gone:
        _ev("ingest", f"{_pretty(pid)}: no longer voice only — its next run uses the paid steps", "warn")
    return {"ok": True, "removed": gone}


class JobControlIn(BaseModel):
    job_id: str
    action: str            # pause | resume | stop


@app.post("/api/jobs/control")
def job_control(body: JobControlIn):
    """Pause, resume or stop a running ingest or render.

    Cooperative: the worker acts on it the next time it reports progress —
    between pipeline steps for an ingest, between clips for a render. A stop
    therefore lands within seconds rather than instantly, which is the honest
    trade for not killing the process.
    """
    action = (body.action or "").lower()
    if action not in ("pause", "resume", "stop"):
        raise HTTPException(400, "action must be pause, resume or stop")
    ctl = {"pause": "pause", "resume": "run", "stop": "stop"}[action]
    hit = False
    if body.job_id not in INGEST and body.job_id not in JOBS:
        rec0 = _load_ingest(body.job_id)       # a waiting job from before a restart
        if rec0 and rec0.get("status") in ("budget_paused", "interrupted", "held"):
            INGEST[body.job_id] = dict(rec0)
    for store, persist in ((INGEST, _persist_ingest), (JOBS, _persist_job)):
        rec = store.get(body.job_id)
        if rec is None:
            continue
        hit = True
        if rec.get("status") in ("done", "error", "cancelled"):
            raise HTTPException(409, f"job already {rec['status']} — nothing to "
                                     f"{action}")
        if rec.get("status") in ("budget_paused", "interrupted", "held"):
            # nothing is running for these: stop retires them, resume re-queues
            if ctl != "stop":
                raise HTTPException(409, "this job is waiting — use ▶ Resume to restart it")
            rec.update(status="cancelled", error="stopped by you", control="stop")
            persist(body.job_id)
            _after_ingest(body.job_id)
            continue
        rec["control"] = ctl
        if ctl == "stop":
            # a job still waiting in the queue never starts at all
            with _QUEUE_LOCK:
                before = len(_QUEUE)
                _QUEUE[:] = [q for q in _QUEUE if q[0] != body.job_id]
            if rec.get("status") == "queued" or len(_QUEUE) != before:
                rec.update(status="cancelled", error="stopped before it started")
                if store is INGEST:
                    persist(body.job_id)
                    _after_ingest(body.job_id)
        elif ctl == "pause" and rec.get("status") == "running":
            rec["status"] = "pausing"
        try:
            persist(body.job_id)
        except Exception:
            pass
    if not hit:
        raise HTTPException(404, "unknown job (it may predate this restart)")
    return {"ok": True, "job": body.job_id, "action": action}


class JobDelIn(BaseModel):
    job_ids: list[str] = []
    job_id: str = ""


@app.post("/api/jobs/delete")
def jobs_delete(body: JobDelIn):
    """Remove finished job records. A running job must be stopped first."""
    ids = [i for i in (list(body.job_ids) + ([body.job_id] if body.job_id else [])) if i]
    if not ids:
        raise HTTPException(400, "no job id given")
    deleted, skipped = [], []
    for jid in ids:
        rec = INGEST.get(jid) or JOBS.get(jid)
        if rec and rec.get("status") in ("running", "queued", "paused", "pausing"):
            skipped.append({"id": jid, "reason": f"still {rec['status']} — stop it first"})
            continue
        INGEST.pop(jid, None)
        JOBS.pop(jid, None)
        for name in (f"{jid}.json", f"render_{jid}.json"):
            try:
                os.remove(os.path.join(_JOBS_DIR, name))
            except OSError:
                pass
        deleted.append(jid)
    return {"ok": True, "deleted": deleted, "skipped": skipped}


class IngestIn(BaseModel):
    url: str
    fresh: bool = False    # S4: clear derived artifacts, regenerate all stages
    queue: bool = False    # run after any in-flight ingest instead of alongside
    # GEMINI IS THE DEFAULT and stays the default. Claude is the newer path;
    # a new path earns default status with data, it does not get it by being
    # newer. The choice is recorded per project so the two can be compared
    # like-for-like later.
    engine: str = "gemini"
    # Save as a VERSION beside the original ("v2" -> <chapter>-v2), leaving the
    # original project untouched. Empty = the chapter's own project, as before.
    variant: str = ""
    # Direct speech for this ingest: True/False, or None = the DIRECT_SPEECH
    # env default (off). docs/craft_reconciliation.md P2.
    direct_speech: bool | None = None
    # Experiment (2026-11-17), this chapter only: less thinking for the script
    # calls and several panels per describe request (usage.set_lean). Gemini only.
    lean: bool = False
    allow_duplicate: bool = False   # make a chapter that was already made (on purpose)
    # Narrator voice for this chapter ("gemini:Puck", "chirp:Charon"); empty =
    # the studio default. Applies when the chapter is first voiced or on a
    # fresh re-ingest — a voiced chapter keeps its voice.
    voice: str = ""
    voice_style: str | None = None


@app.post("/api/ingest")
def start_ingest(body: IngestIn):
    url = body.url.strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "please paste a full chapter URL (http/https)")
    # DEDUPE: if this chapter is already ingesting, return that job — do not
    # start a second one (avoids a folder race + doubled Gemini/TTS spend).
    variant = (body.variant or "").strip().lower()
    import ingest as _ing_v
    if variant and not _ing_v.VARIANT_RE.match(variant):
        raise HTTPException(400, "version must be 1-16 lowercase letters, "
                                 "digits or dashes (e.g. v2)")
    if body.engine == "claude" and (variant or body.direct_speech is not None):
        raise HTTPException(400, "saving a version / choosing direct speech is "
                                 "Gemini-only for now")
    existing = _active_ingest_for_url(url, variant)
    if existing:
        return {"job": existing, "stages": ingest_stages(), "existing": True}
    # never make the same chapter twice by accident (2026-10-16). A version
    # (variant), a fresh redo of the SAME folder, or an explicit "make it
    # again" are deliberate and allowed.
    if not variant and not body.allow_duplicate:
        made = _already_made(url)
        if made:
            same = os.path.isdir(os.path.join(_ing_v.PROJECTS, _ing_v.project_id(url, "")))
            if not (body.fresh and same):
                raise HTTPException(409, f"ch.{made[1]} of this series is already made — {made[2]}. "
                                         "Open it, restore it from Deleted, or use Make again on purpose.")
    # Validate the engine BEFORE the queue branch: a queued ingest used to skip
    # this check entirely (and then drop the engine), so it could neither be
    # refused up front nor actually run on Claude.
    import ingest as _ing
    if body.engine not in _ing.ENGINES:
        raise HTTPException(400, f"engine must be one of {_ing.ENGINES}")
    if body.voice:
        import gemini_tts as _gt
        try:
            _gt.save_choice(os.path.join(_ing.PROJECTS, _ing.project_id(url, variant)),
                            body.voice, body.voice_style)
        except ValueError as e:
            raise HTTPException(400, str(e))
    if body.engine == "claude" and not _validator.api_key():
        raise HTTPException(400, "no Claude API key on this server — "
                                 "set CLAUDE_API_KEY or ANTHROPIC_API_KEY")
    if body.queue:
        job_id = _enqueue_ingest(url, body.fresh, body.engine, variant,
                                 body.direct_speech, lean=body.lean)
        return {"job": job_id, "stages": ingest_stages(), "existing": False,
                "fresh": body.fresh, "queued": True, "engine": body.engine}
    job_id = uuid.uuid4().hex[:12]
    INGEST[job_id] = {"stage": "queued", "pct": 0, "msg": "queued",
                      "status": "queued", "error": None, "project": None,
                      "url": url, "ts": time.time(), "control": "run",
                      "engine": body.engine, "variant": variant,
                      "direct_speech": body.direct_speech}
    if body.lean:
        INGEST[job_id]["lean"] = True
    _persist_ingest(job_id)
    threading.Thread(target=_run_ingest_job,
                     args=(job_id, url, body.fresh, body.engine, variant,
                           body.direct_speech),
                     daemon=True).start()
    return {"job": job_id, "stages": ingest_stages(), "existing": False,
            "fresh": body.fresh, "engine": body.engine}


def ingest_stages():
    import ingest
    return ingest.STAGES


@app.get("/api/ingest/status/{job_id}")
def ingest_status(job_id: str):
    j = _load_ingest(job_id)
    if not j:
        raise HTTPException(404, "job not found")
    return j


@app.get("/api/logs/usage")
def logs_usage(n: int = 100):
    """Tail the structured API-call log + today's running cost totals."""
    import spend_index
    lines = spend_index.tail(usage.LOG_PATH, max(1, min(int(n), 200000)))   # reads the end of the file only
    lines.reverse()  # newest first
    return {"calls": lines, "summary": usage.daily_summary()}


# ------------------------------------------------------------ Work log
# The owner must SEE the work without asking (2026-09-30). worklog.py reads
# memory.md (deployed with the code, so never stale) and serves evidence
# from the persistent volume — never from git (the repo is public).
@app.get("/api/worklog")
def api_worklog(limit: int = 60):
    import worklog as _wl
    es = _wl.entries(max(1, min(limit, 200)))
    for e in es:
        e["evidence_files"] = {s: _wl.evidence_files(s) for s in e["evidence"]}
    return {"deployed_commit": _wl.deployed_commit(), "entries": es}


@app.get("/api/evidence/{slug}/{name}")
def api_evidence_get(slug: str, name: str):
    import worklog as _wl
    p = _wl.evidence_path(slug, name)
    if not p or not os.path.isfile(p):
        raise HTTPException(404, "no such evidence file")
    return FileResponse(p, media_type=_wl.media_type(name))


@app.post("/api/evidence/{slug}/{name}")
async def api_evidence_put(slug: str, name: str, request: Request):
    """Store one evidence file (raw request body). Allowlisted names and
    types, 20 MB cap, overwrite-in-place — an agent or the owner can attach
    proof to a Work log entry through the API, like any other capability."""
    import worklog as _wl
    p = _wl.evidence_path(slug, name)
    if not p:
        raise HTTPException(400, "evidence names: letters, digits, . _ - ; "
                                 "png/jpg/webp/mp3/wav/txt/md/json only")
    body = await request.body()
    if not body or len(body) > _wl.MAX_BYTES:
        raise HTTPException(400, f"file must be 1 byte to {_wl.MAX_BYTES // 2**20} MB")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".part"
    with open(tmp, "wb") as f:
        f.write(body)
    os.replace(tmp, p)
    return {"ok": True, "slug": slug, "name": name, "bytes": len(body)}


@app.get("/api/logs/ingest")
def logs_ingest():
    """Every ingest job (durable across restarts), newest first."""
    return {"jobs": _all_ingest_jobs()}


@app.get("/api/projects")
def projects_list():
    import ingest
    # The OPEN chapter is the one in active_project.txt. This list used to
    # put a legacy "chapter-2 (current)" placeholder first, always marked
    # active, and every real chapter as inactive — so Projects could never
    # show which chapter was actually open. The placeholder now appears only
    # when no chapter has been opened (the board then shows that workspace).
    active_id = get_active_project_id()
    projects = ingest.list_projects()
    known = {m.get("id") for m in projects}
    items = []
    if not active_id or active_id not in known:
        items.append({"id": "chapter-2 (current)", "url": "loaded", "active": True,
                      "n_segments": len(load_segments())})
    finished_slugs = set()
    for m in projects:
        items.append({**m, "active": m.get("id") == active_id})
        finished_slugs.add(m.get("id"))
    # IN-PROGRESS ingests (running/queued) — clickable to watch live status.
    in_progress = []
    for jid, j in INGEST.items():
        if j.get("status") in ("queued", "running"):
            in_progress.append({
                "job": jid, "url": j.get("url"),
                "slug": ingest._slug(j.get("url", "")),
                "stage": j.get("stage"), "pct": j.get("pct", 0),
                "status": j.get("status"), "source": j.get("source", "manual"),
            })
    _add_review_status(items)
    return {"projects": items, "in_progress": in_progress}


def _add_review_status(items):
    """The Projects inbox: where each chapter is in review → approve →
    render → publish → archive, read from files the studio already writes
    (no new state). Also marks autopilot-made chapters."""
    import ingest
    import autopilot as _ap
    import project_archive as _arch
    try:
        auto = {e.get("project") for e in _ap.load(ingest.PROJECTS)["ledger"].values()
                if e.get("source") == "autopilot"}
    except Exception:
        auto = set()
    rendering = {j.get("project") for j in JOBS.values()
                 if j.get("type") == "finalize" and j.get("status") in ("queued", "running", "paused", "pausing")}
    try:
        one = {r["id"]: r["status"] for r in _chapter_rows()}     # the single status (rebuild step 2)
    except Exception:
        one = {}
    for it in items:
        pid = it.get("id")
        if pid in one:
            it["status"] = one[pid]
        pdir = os.path.join(ingest.PROJECTS, pid or "")
        if not pid or not os.path.isdir(pdir):
            continue
        it["auto"] = pid in auto
        arch = _arch.view(pdir)
        it["archive"] = arch
        try:
            approved = bool(json.load(open(os.path.join(pdir, "storyboard.json"))).get("approved"))
        except (OSError, ValueError):
            approved = False
        try:
            n_exports = len([f for f in os.listdir(os.path.join(pdir, "exports"))
                             if f.endswith(".mp4")])
        except OSError:
            n_exports = 0
        try:
            rep = json.load(open(os.path.join(pdir, "validation.json")))
            it["checks"] = len(rep.get("findings") or [])
        except (OSError, ValueError):
            it["checks"] = None
        published = _arch.is_published(load_publishes(pdir))
        if arch:
            st = "archived"
        elif published:
            st = "published"
        elif pid in rendering:
            st = "rendering"
        elif n_exports:
            st = "rendered"
        elif approved:
            st = "approved"
        else:
            st = "ready"
        it["review_status"] = st
        # approved, nothing rendering, no video on disk (deleted by hand or by
        # retention) — say so instead of a plain "Approved"
        it["video_missing"] = st == "approved" and not n_exports


class ActivateIn(BaseModel):
    id: str


@app.get("/api/tracker")
def api_tracker(refresh: int = 0):
    """New-chapter tracker: what we have vs what the source has published.

    Cached for tracker.TTL_SECONDS; pass refresh=1 to re-check now. A series
    whose check FAILED reports an error rather than looking up to date — the
    scraper bug taught us that silence reads as success.
    """
    import ingest as _ing
    import tracker as _trk
    return _trk.build(_ing.list_projects(), _ing.PROJECTS, refresh=bool(refresh))


class UntrackIn(BaseModel):
    series_url: str
    restore: bool = False


@app.post("/api/tracker/untrack")
def api_tracker_untrack(body: UntrackIn):
    """Remove a series from the watchlist, or put it back.

    Deliberately NOT destructive: the ingested chapters, clips and exports are
    untouched. Deleting actual project data is the Projects tab's job, which
    asks for confirmation; this only stops the tracker checking for new
    chapters, and is reversible from the same panel.
    """
    import ingest as _ing
    import tracker as _trk
    url = (body.series_url or "").strip()
    if not url:
        raise HTTPException(400, "which series?")
    if body.restore:
        _trk.retrack(_ing.PROJECTS, url)
    else:
        _trk.untrack(_ing.PROJECTS, url)
    return _trk.build(_ing.list_projects(), _ing.PROJECTS)


# ===================================================================
# WATCHLIST — canonical series, mirrors, and chapter-level ingest.
#
# The tracker answers "what is new in what I already own". These routes
# answer the question that comes BEFORE money is spent: what should we make
# next, where can it be read, and which chapter do we pull. The two coexist;
# nothing below changes /api/tracker.
# ===================================================================
def _wl_root():
    import ingest as _ing
    return _ing.PROJECTS


def _wl_view():
    import ingest as _ing
    import watchlist as _wl
    return _wl.view(_wl_root(), _ing.list_projects())


class WLSeriesIn(BaseModel):
    title: str
    url: str = ""
    tier: str = "watchlist"
    rank: int | None = None
    aliases: list[str] | None = None
    keywords: list[str] | None = None
    notes: str = ""


class WLMirrorIn(BaseModel):
    series_id: str
    url: str


class WLPrefIn(BaseModel):
    series_id: str
    series_key: str


class WLUpdateIn(BaseModel):
    series_id: str
    title: str | None = None
    tier: str | None = None
    rank: int | None = None
    notes: str | None = None
    aliases: list[str] | None = None
    keywords: list[str] | None = None


class WLIngestIn(BaseModel):
    series_id: str
    series_key: str
    chapter: str
    fresh: bool = False
    queue: bool = True
    engine: str = "gemini"   # same choice, default and checks as /api/ingest


@app.get("/api/watchlist")
def api_watchlist():
    return _wl_view()


class WLRestoreIn(BaseModel):
    series: list[dict]
    replace: bool = False


@app.post("/api/watchlist/restore")
def api_watchlist_restore(body: WLRestoreIn):
    """Put a saved copy of the watchlist back (the `series` of an earlier
    GET /api/watchlist). Refuses to overwrite a list that has series unless
    `replace`; the file on disk is kept as _watchlist.json.before-restore-<time>.
    Undo: restore the earlier copy the same way."""
    import watchlist as _wl
    try:
        now_n, before = _wl.restore(_wl_root(), body.series, replace=body.replace)
    except _wl.WatchlistError as e:
        raise HTTPException(409, str(e))
    _ev("settings", f"watchlist restored from a saved copy: {now_n} series (the list had {before})", "warn")
    return {"ok": True, "series": now_n, "before": before}


@app.post("/api/watchlist/seed")
def api_watchlist_seed():
    """Load the owner's demand research. Idempotent — an existing series keeps
    whatever has since been edited about it."""
    import watchlist as _wl
    res = _wl.seed(_wl_root())
    return {"seeded": res, "watchlist": _wl_view()}


@app.post("/api/watchlist/series")
def api_watchlist_add(body: WLSeriesIn):
    """Add a title BEFORE anything is ingested — the whole point of a
    watchlist. A source URL is optional; a title with no mirror yet is a
    legitimate state (we want it, we have not found where to read it)."""
    import watchlist as _wl
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(400, "a title is required")
    s = _wl.add_series(_wl_root(), title, aliases=body.aliases,
                       tier=body.tier, rank=body.rank,
                       keywords=body.keywords, notes=body.notes)
    url = (body.url or "").strip()
    if url:
        try:
            _wl.add_mirror(_wl_root(), s["id"], url)
        except _wl.WatchlistError as e:
            raise HTTPException(409, str(e))
    return {"series_id": s["id"], "watchlist": _wl_view()}


class WLQuickIn(BaseModel):
    url: str
    tier: str = "greenlight"
    make_chapter: bool = False


def _quick_followup(series_id, series_key):
    """After a paste: check the source (chapters, dates, cover), then research
    the cast if the series has none. Background; reported in Logs → Live."""
    import watchlist as _wl
    try:
        m = _wl.refresh_mirror(_wl_root(), series_id, series_key)
        _ev("tracker", f"{series_id}: source checked — " + (
            f"{m.get('chapter_count')} chapters, latest ch.{m.get('latest')}" if m.get("status") == "ok"
            else f"could not read it: {m.get('error')}"), "ok" if m.get("status") == "ok" else "warn")
    except Exception as e:  # noqa
        _ev("tracker", f"{series_id}: source check failed: {e}", "error")
    # 2026-10-11 audit: backup sources are looked up AFTER the pasted link is
    # attached, so the pasted link stays the first (preferred) source
    try:
        found = _wl.discover_and_attach_mirrors(_wl_root(), series_id) or []
        if found:
            _ev("tracker", f"{series_id}: {len(found)} backup source(s) found", "ok")
    except Exception as e:  # noqa
        _ev("tracker", f"{series_id}: backup-source lookup failed: {str(e)[:160]}", "warn")
    try:
        s = _research._series(series_id)
        if s and _research.needs_research(s):
            b = _research.build(series_id)
            _ev("research", f"{b.get('canonical_title', series_id)}: "
                            f"{(_research.STATUS.get(series_id) or {}).get('summary', 'done')}", "ok")
    except usage.UsageCapExceeded as e:
        _ev("research", f"{series_id}: research waits — spend cap reached ({e})", "warn")
    except Exception as e:  # noqa
        _ev("research", f"{series_id}: research failed: {str(e)[:160]}", "error")


@app.post("/api/watchlist/quick")
def api_watchlist_quick(body: WLQuickIn):
    """Paste a link, done (owner, 2026-10-04): a series OR chapter link from a
    supported site. The title comes from the page, the series is created (or the
    existing one reused — never a duplicate), its source is attached, and in the
    background its chapters are checked and its cast researched. A chapter link
    can also queue that chapter."""
    import ingest as _i
    import providers
    import watchlist as _wl
    url = (body.url or "").strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "paste a full link (https://…)")
    d = providers.describe(url)
    if d["support"] != "supported":
        raise HTTPException(400, f"{d['label']} links can't be tracked yet — use an Asura or WEBTOON link")
    data = _wl.load(_wl_root())
    s, _m = _wl.find_by_mirror(data, url)
    created = False
    if s is None:
        title = None
        try:
            title = providers.series_title(providers.fetch(d["series_url"]))
        except Exception:
            title = None
        if not title:
            series, _c = _i.parse_series_chapter(url)
            title = _i.to_title_case(_i.clean_series_slug(series or "")) or "Untitled series"
        s = _wl.find(data, _wl.slugify(title))
        if s is None:
            s = _wl.add_series(_wl_root(), title, tier=body.tier if body.tier in _wl.TIERS else "greenlight")
            created = True
        try:
            _wl.add_mirror(_wl_root(), s["id"], url)
        except _wl.WatchlistError as e:
            raise HTTPException(409, str(e))
        _ev("tracker", f"added {title} ({d['label']}) from a pasted link")
    s = _wl.find(_wl.load(_wl_root()), s["id"])
    canon = providers.canonical_key(d["series_key"])
    key = next((m["series_key"] for m in s["mirrors"] if providers.canonical_key(m["series_key"]) == canon),
               (s["mirrors"] or [{}])[0].get("series_key"))
    threading.Thread(target=_quick_followup, args=(s["id"], key), daemon=True).start()
    chapter = providers.chapter_of(url)
    job = None
    note = None
    if chapter and body.make_chapter:
        pid = _i.project_id(url)
        busy = any(j.get("status") in ("queued", "running") and j.get("url") == url for j in INGEST.values())
        if busy:
            note = f"ch.{chapter} is already being made"
        elif os.path.exists(os.path.join(_i.PROJECTS, pid, "segments.json")):
            note = f"ch.{chapter} is already made — open it in Projects"
        else:
            job = _enqueue_ingest(url, source="manual", why="from a pasted link")
    return {"ok": True, "series_id": s["id"], "title": s["title"], "created": created,
            "source": d["label"], "chapter": chapter, "job": job, "note": note}


@app.post("/api/watchlist/mirror")
def api_watchlist_mirror(body: WLMirrorIn):
    """Attach another place the same story can be read."""
    import watchlist as _wl
    url = (body.url or "").strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "paste a full series URL (http/https)")
    try:
        m = _wl.add_mirror(_wl_root(), body.series_id, url)
    except _wl.WatchlistError as e:
        raise HTTPException(409, str(e))
    return {"mirror": m, "watchlist": _wl_view()}


@app.post("/api/watchlist/preferred")
def api_watchlist_preferred(body: WLPrefIn):
    import watchlist as _wl
    try:
        _wl.set_preferred(_wl_root(), body.series_id, body.series_key)
    except _wl.WatchlistError as e:
        raise HTTPException(400, str(e))
    return _wl_view()


@app.post("/api/watchlist/update")
def api_watchlist_update(body: WLUpdateIn):
    import watchlist as _wl
    try:
        _wl.update_series(_wl_root(), body.series_id, title=body.title,
                          tier=body.tier, rank=body.rank, notes=body.notes,
                          aliases=body.aliases, keywords=body.keywords)
    except _wl.WatchlistError as e:
        raise HTTPException(404, str(e))
    return _wl_view()


@app.post("/api/watchlist/remove")
def api_watchlist_remove(body: WLPrefIn):
    """Drop a title from the watchlist. Never touches ingested project data —
    same rule as untrack."""
    import watchlist as _wl
    _wl.remove_series(_wl_root(), body.series_id)
    return _wl_view()


@app.get("/api/watchlist/chapters")
def api_watchlist_chapters(series_id: str, series_key: str, refresh: int = 0):
    """What this mirror has, with what we already hold marked.

    A refresh that FAILS reports the error instead of an empty list — the
    tracker's lesson: silence must never render as 'no chapters'.
    """
    import watchlist as _wl
    data = _wl.load(_wl_root())
    s = _wl.find(data, series_id)
    if s is None:
        raise HTTPException(404, "not on the watchlist")
    m = next((x for x in s["mirrors"] if x["series_key"] == series_key), None)
    if m is None:
        raise HTTPException(404, "that mirror is not attached to this series")
    if refresh or m.get("status") == "unchecked":
        m = _wl.refresh_mirror(_wl_root(), series_id, series_key)
    have = set()
    view = next((v for v in _wl_view()["series"] if v["id"] == series_id), {})
    for vm in view.get("mirrors", []):
        for c in vm.get("ingested", []):
            have.add(str(c["chapter"]))
    return {"source": m["source"], "label": m["label"], "status": m["status"],
            "error": m["error"], "last_checked": m["last_checked"],
            "support": m["support"],
            "chapters": [{"id": c, "ingested": str(c) in have}
                         for c in m.get("chapters", [])]}


def _source_backup_event(title, m):
    """One Activity line when a backup source added chapters the main one could not show."""
    bk = (m or {}).get("backup") or {}
    if bk.get("added"):
        _ev("tracker", f"{title}: {m.get('label')} could not be read ({m.get('error')}); "
                       f"{bk.get('label')} lists new ch.{', '.join(str(c) for c in bk['added'])}", "warn")


@app.post("/api/watchlist/refresh_all")
def api_watchlist_refresh_all():
    """Check every series' preferred (else best) mirror: chapters, release
    dates and cover. A main source that cannot be read has its backup sources
    asked for the chapter list. Sequential and bounded."""
    import watchlist as _wl
    data = _wl.load(_wl_root())
    done, failed = 0, []
    for srs in data["series"][:60]:
        key = srs.get("preferred_mirror") or (_wl.best_mirror(srs) or {}).get("series_key")
        if not key:
            continue
        m = _wl.refresh_series(_wl_root(), srs["id"])
        if m.get("status") == "ok":
            done += 1
        else:
            bk = m.get("backup") or {}
            failed.append({"series": srs["title"], "error": m.get("error"),
                           "backup": bk.get("label"), "backup_latest": bk.get("latest"),
                           "backup_added": bk.get("added") or [], "backup_skipped": bk.get("skipped")})
            _source_backup_event(srs["title"], m)
    return {"checked": done, "failed": failed,
            "from_backup": sum(1 for f in failed if f["backup"])}


@app.post("/api/watchlist/auto_mirrors")
def api_watchlist_auto_mirrors(series_id: str | None = None):
    """Find and attach BACKUP sources (MGeko, by title with a strict match)
    for one series or all of them. MangaDex is not used: it can't be scraped."""
    import watchlist as _wl
    if series_id:
        attached = _wl.discover_and_attach_mirrors(_wl_root(), series_id)
        return {"series_id": series_id, "attached": attached, "watchlist": _wl_view()}
    res = _wl.sync_all_secondary_mirrors(_wl_root())
    return {"synced": res, "watchlist": _wl_view()}


_FLAT_MEMO = {}


def _flat_picture(data=None, path=None):
    """True for a picture that is nearly one flat colour: a site's "loading"
    placeholder, not cover art (owner review 2026-11-17: mgeko answers
    damn-reincarnation.png with its loading animation, and the studio saved
    it as the cover). Real covers measure 0.02-0.42 here; that placeholder
    0.93. A picture that cannot be read counts as not flat."""
    import io
    from collections import Counter
    key = None
    try:
        if path is not None:
            key = (path, os.path.getmtime(path))
            if key in _FLAT_MEMO:
                return _FLAT_MEMO[key]
            with open(path, "rb") as f:
                data = f.read()
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        im = im.convert("RGB").resize((64, 64))
        px = im.tobytes()
        top = Counter((px[i] >> 4, px[i + 1] >> 4, px[i + 2] >> 4) for i in range(0, len(px), 3)).most_common(1)[0][1]
        flat = top / (64 * 64) >= 0.8
    except Exception:
        flat = False
    if key is not None:
        if len(_FLAT_MEMO) > 500:
            _FLAT_MEMO.clear()
        _FLAT_MEMO[key] = flat
    return flat


@app.get("/api/watchlist/cover/{series_id}")
def api_watchlist_cover(series_id: str):
    """A series' cover, fetched once from its own site (with that site as
    referer — WEBTOON's image CDN refuses hotlinks) and cached on the volume."""
    import re as _re
    import urllib.parse as _up
    import urllib.request as _ur
    import watchlist as _wl
    import providers as _pv
    if not _re.fullmatch(r"[a-z0-9-]{1,120}", series_id):
        raise HTTPException(404, "not found")
    d = os.path.join(_wl_root(), "_covers")
    os.makedirs(d, exist_ok=True)
    srs = _wl.find(_wl.load(_wl_root()), series_id)
    m = next((x for x in (srs or {}).get("mirrors", []) if x.get("cover")), None)
    cover, page = (m["cover"], m["series_url"]) if m else ("", "")
    src_file = os.path.join(d, f"{series_id}.src")
    cached_src = open(src_file).read().strip() if os.path.exists(src_file) else ""
    if cover and _pv.is_share_card(cover) and cached_src and not _pv.is_share_card(cached_src):
        cover = cached_src                       # real cover already found and cached
    if cover and _pv.is_share_card(cover):
        # A generated share card (Asura, Nov 2026), not the art: read the real
        # cover from the series page until the next watchlist check stores it.
        try:
            h = _pv.fetch(page)
            cover = _pv.cover_from_html(h if isinstance(h, str) else h.decode("utf-8", "ignore")) or ""
        except Exception:
            cover = ""
    for ext, mt in (("jpg", "image/jpeg"), ("png", "image/png"), ("webp", "image/webp")):
        p = os.path.join(d, f"{series_id}.{ext}")
        if os.path.exists(p) and time.time() - os.path.getmtime(p) < 7 * 86400 \
                and (not cover or cached_src == cover) and not _flat_picture(path=p):
            return FileResponse(p, media_type=mt, headers={"Cache-Control": "public, max-age=86400"})
    if srs is None:
        raise HTTPException(404, "not on the watchlist")
    # The first source's cover, then every other source's (owner, 2026-11-17:
    # seven series had a broken picture on Home. Asura refused the studio, so
    # its share card could not be swapped for the real cover, and the backup
    # site's own cover was never tried).
    cands = ([(cover, page)] if cover else []) + [
        (x["cover"], x.get("series_url") or "") for x in srs.get("mirrors", [])
        if x.get("cover") and x is not m and not _pv.is_share_card(x["cover"])]
    data, why = None, (404, "no cover yet — check the series first")

    def _get(url, page):
        req = _ur.Request(url, headers={"User-Agent": _pv.UA, "Referer": page})
        try:
            with _ur.urlopen(req, timeout=20, context=_pv._ctx()) as r:
                got, mt = r.read(8_000_000), (r.headers.get_content_type() or "image/jpeg")
        except Exception:
            return None, ""
        if not got or mt.startswith("text/"):        # a block page, not a picture
            return None, ""
        return got, mt

    for cover, page in cands:
        ch, ph = _up.urlparse(cover).hostname or "", _up.urlparse(page).hostname or ""
        same_site = ".".join(ch.split(".")[-2:]) == ".".join(ph.split(".")[-2:])
        if _up.urlparse(cover).scheme != "https" or not (same_site or ch.endswith(".pstatic.net")):
            why = (404, "cover is not on the series' own site")
            continue
        got, mt = _get(cover, page)
        if got is None:
            why = (502, "could not fetch the cover")
            continue
        if _flat_picture(got):
            # The site's "loading" picture. Its series page shows the same file
            # from its picture server; that copy is the real cover.
            got, path = None, _up.urlparse(cover).path
            try:
                h = _pv.fetch(page)
                h = h if isinstance(h, str) else h.decode("utf-8", "ignore")
                alts = [u for u in dict.fromkeys(_re.findall(r'https://[^"\'\s<>]+', h))
                        if u != cover and len(path) > 8 and _up.urlparse(u).path.endswith(path)]
            except Exception:
                alts = []
            for u in alts[:3]:
                got, mt = _get(u, page)
                if got is not None and not _flat_picture(got):
                    break
                got = None
            if got is None:
                why = (404, "this source has no cover picture")
                continue
        data = got
        break
    if data is None:
        # No source answered: the cover saved earlier, however old, beats a broken picture.
        if not _pv.is_share_card(cached_src):
            for ext, mt in (("jpg", "image/jpeg"), ("png", "image/png"), ("webp", "image/webp")):
                p = os.path.join(d, f"{series_id}.{ext}")
                if os.path.exists(p) and not _flat_picture(path=p):
                    return FileResponse(p, media_type=mt, headers={"Cache-Control": "public, max-age=3600"})
        raise HTTPException(*why)
    ext = {"image/png": "png", "image/webp": "webp"}.get(mt, "jpg")
    for old_ext in ("jpg", "png", "webp"):           # one cached cover per series
        if old_ext != ext and os.path.exists(os.path.join(d, f"{series_id}.{old_ext}")):
            os.remove(os.path.join(d, f"{series_id}.{old_ext}"))
    with open(os.path.join(d, f"{series_id}.{ext}"), "wb") as f:
        f.write(data)
    with open(src_file, "w") as f:                   # which URL this file came from
        f.write(cover)
    return Response(data, media_type=mt, headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/watchlist/ingest")
def api_watchlist_ingest(body: WLIngestIn):
    """Ingest one chapter from one mirror of one canonical series.

    This is the join between planning and the existing pipeline: the provider
    builds the chapter URL, then the ORIGINAL /api/ingest path runs unchanged,
    so cost guardrails, dedupe and queueing all still apply.
    """
    import watchlist as _wl
    data = _wl.load(_wl_root())
    s = _wl.find(data, body.series_id)
    if s is None:
        raise HTTPException(404, "not on the watchlist")
    try:
        url = _wl.chapter_url(s, body.series_key, body.chapter)
    except _wl.WatchlistError as e:
        raise HTTPException(400, str(e))
    if not url:
        raise HTTPException(400, "this source cannot build a chapter URL yet")
    res = start_ingest(IngestIn(url=url, fresh=body.fresh, queue=body.queue,
                                engine=body.engine))
    return dict(res, url=url, title=s["title"], chapter=body.chapter)


def _render_lock(except_pid=None):
    """The chapter a render is working on right now, if any other than
    except_pid. Renders read the ACTIVE chapter's timeline and audio clip by
    clip, so switching the active chapter mid-render would mix two chapters
    into one video (found 2026-10-05, before the owner rendered 12 chapters)."""
    for x in list(JOBS.values()):
        if ((x.get("type") == "finalize" or "seg_indices" in x)
                and x.get("status") in ("running", "queued", "paused", "pausing")
                and x.get("project") and x.get("project") != except_pid):
            return x["project"]
    return None


@app.post("/api/activate")
def activate_project(body: ActivateIn):
    """Point the studio at an ingested project: load its segments + audio."""
    global AUDIO_DIR, DESCRIPTIONS
    import ingest
    # 2026-10-13: renders are bound to their own chapter, so opening another
    # chapter mid-render no longer mixes chapters — no refusal here any more
    proj = os.path.join(ingest.PROJECTS, body.id)
    seg = os.path.join(proj, "segments.json")
    if not os.path.exists(seg):
        raise HTTPException(404, "project not found")

    # Persist the active project ID
    try:
        os.makedirs(WORK, exist_ok=True)
        # written whole or not at all: a reader in the instant after a
        # truncate saw "" and fell back to the shared work folder
        _ptr = os.path.join(WORK, "active_project.txt")
        with open(_ptr + ".tmp", "w", encoding="utf-8") as f:
            f.write(body.id)
        os.replace(_ptr + ".tmp", _ptr)
    except Exception as e:
        print(f"Failed to save active project file: {e}", file=sys.stderr)
    _ensure_work_later(proj, " (chapter opened)")       # its pages/crops/voice, if they wait in Drive

    AUDIO_DIR = os.path.join(proj, "audio")
    pdesc = os.path.join(proj, "descriptions.json")
    if os.path.exists(pdesc):
        DESCRIPTIONS = pdesc

    # Initialize review.json if not present
    rpath = os.path.join(proj, "review.json")
    if not os.path.exists(rpath):
        try:
            with open(rpath, "w", encoding="utf-8") as f:
                json.dump({}, f)
        except Exception as e:
            print(f"Failed to init review.json: {e}", file=sys.stderr)

    # Load segments count
    try:
        with open(seg, encoding="utf-8") as f:
            segs = json.load(f)
    except Exception:
        segs = []

    return {"ok": True, "id": body.id, "n_segments": len(segs)}


@app.get("/api/media")
def media():
    """The active chapter's panel library — every real (non-junk) panel with a
    thumbnail — for the Media tab. Sourced from the active project's
    descriptions (kept in sync by /api/activate)."""
    import matcher
    panels = [p for p in _load_descriptions()
              if p.get("ok", True) and not matcher.is_junk_panel(p)]
    # which panels are currently placed on the timeline?
    used = {s["panel_id"] for s in load_segments()}
    out = [{
        "panel_id": p["panel_id"],
        "thumb_url": f"/panelimg/{p['panel_id']}?thumb=1",
        "ocr": (p.get("ocr_text") or "")[:80],
        "desc": (p.get("visual_description") or "")[:120],
        "used": p["panel_id"] in used,
    } for p in panels]
    return {"panels": out, "count": len(out), "used": len(used)}


# ---- D1: interactive storyboard (pre-render review gate) ----------------
from fastapi.responses import HTMLResponse
import storyboard as _storyboard


def _approval_path():
    return os.path.join(active_project_dir(), "storyboard.json")


def storyboard_approved():
    try:
        return bool(json.load(open(_approval_path())).get("approved"))
    except (FileNotFoundError, json.JSONDecodeError):
        return False


@app.get("/storyboard")
def storyboard_page():
    """The combined review table (approved template): EVERY extracted panel,
    OCR/description, script placement, render timing, live controls."""
    import matcher
    return HTMLResponse(_storyboard.build_storyboard_html(
        active_project_dir(), matcher, load_review(),
        usage.daily_summary(), storyboard_approved()))


# ---- Claude validation chain (pre-owner review gate) --------------------
import validator as _validator
from datetime import datetime, timezone


def _run_validate_job(job_id, pdir, mode):
    """The validator can take a minute on a long chapter, so it runs in the
    same background-job machinery renders use — the board polls /api/jobs/{id}
    and the run survives the tab being closed. It is also registered in the
    Logs drawer, so a validation is never silent work."""
    j = JOBS[job_id]
    j["status"] = "running"
    _persist_job(job_id)

    def progress(msg):
        j["stage"] = msg
        j["done"] = min(j.get("done", 0) + 1, j["total"])
        _persist_job(job_id)

    try:
        rep = _validator.validate(pdir, review=_load_reviews_side(pdir), mode=mode,
                                  progress=progress)
        # A report whose own status is 'error' (a refused batch, a missing key,
        # a cap hit) must NOT show as a green job — that is exactly how a
        # half-run validation gets mistaken for a clean board.
        j["status"] = "done" if rep.get("status") == "ok" else "error"
        j["error"] = rep.get("error")
        j["stage"] = ("%d finding(s) · $%.4f" %
                      (len(rep.get("findings", [])), rep.get("cost_usd", 0.0)))
        j["report"] = {k: rep.get(k) for k in
                       ("status", "counts", "cost_usd", "calls", "rows",
                        "model", "mode", "elapsed_sec")}
        j["done"] = j["total"]
    except Exception as e:                       # never leave a job "running"
        j["status"] = "error"
        j["error"] = str(e)[:500]
    _persist_job(job_id)


@app.post("/api/validate")
async def start_validation(request: Request):
    """Run the review chain over the active project's board.

    mode: 'rules' (free, no credentials), 'text' (rules + Claude text), or
    'full' (adds the Claude vision pass on flagged rows only).
    """
    body = await request.json() if await request.body() else {}
    mode = (body or {}).get("mode", "full")
    if mode not in ("rules", "text", "full"):
        raise HTTPException(400, "mode must be rules, text or full")

    pdir = active_project_dir()
    job_id = uuid.uuid4().hex[:12]
    # 'total' is a progress denominator, not a promise: batches + a capped
    # vision pass + the rule pass. The bar is approximate and the stage text
    # carries the truth.
    n_rows = len(_validator.build_rows(pdir))
    steps = 1 + (0 if mode == "rules"
                 else -(-n_rows // _validator.BATCH_ROWS))
    if mode == "full":
        steps += 4
    JOBS[job_id] = {"status": "queued", "done": 0, "total": max(1, steps),
                    "kind": "validate", "mode": mode, "error": None,
                    "stage": "queued"}
    threading.Thread(target=_run_validate_job,
                     args=(job_id, pdir, mode), daemon=True).start()
    return {"job": job_id, "mode": mode, "rows": n_rows}


class ValidateActionIn(BaseModel):
    action: str
    params: dict = {}


@app.post("/api/validate/action")
def validate_action(body: ValidateActionIn):
    """Apply one Check finding action to the REAL project.

    Wrapped in the same undo snapshot the board's own editor ops use, so a fix
    applied from Check lands in one undo step and is indistinguishable from the
    same fix made by hand on the board.
    """
    import validator_actions
    pdir = active_project_dir()
    if body.action in validator_actions.MUTATING:
        _snapshot()
    try:
        out = validator_actions.apply_action(pdir, body.action, body.params)
    except validator_actions.ActionError as e:
        raise HTTPException(400, str(e))

    # A board change invalidates the findings that described the old board.
    # Stamp the stored report so the drawer can say "these findings predate
    # your last fix" instead of presenting them as current.
    if out.get("report_stale"):
        rep = _validator.load_report(pdir)
        if rep:
            rep["stale"] = True
            rep["stale_since"] = datetime.now(timezone.utc).isoformat()
            _validator.save_report(pdir, rep)
    return out


@app.get("/api/validation")
def get_validation():
    """The last saved report for the active project, or a null report so the
    board can say 'never validated' rather than showing nothing."""
    rep = _validator.load_report(active_project_dir())
    if rep is None:
        return {"report": None,
                "model": _validator.MODEL, "effort": _validator.EFFORT}
    return {"report": rep, "model": _validator.MODEL,
            "effort": _validator.EFFORT}


# ---- EXPERIMENT: the non-audio pipeline driven by Claude ----------------
# Isolated on purpose. These routes never write the production
# descriptions.json / script.json / segments.json — everything the experiment
# produces lives under <project>/claude_test/, and the board never reads it.
import claude_pipeline as _ctest


def _run_claude_test_job(job_id, pdir, stages, model):
    j = JOBS[job_id]
    j["status"] = "running"
    _persist_job(job_id)

    def progress(msg):
        j["stage"] = msg
        j["done"] = min(j.get("done", 0) + 1, j["total"])
        _persist_job(job_id)

    try:
        man = _ctest.run(pdir, stages=stages, model=model, progress=progress)
        j["status"] = "done" if man.get("status") == "ok" else "error"
        j["error"] = man.get("error")
        j["stage"] = ("%d panels · %d calls · $%.4f" %
                      (man.get("panels", 0), man.get("calls", 0),
                       man.get("cost_usd", 0.0)))
        j["done"] = j["total"]
    except Exception as e:
        j["status"] = "error"
        j["error"] = str(e)[:500]
    _persist_job(job_id)


# ---- TEST LAB: an independent Claude-driven chapter pipeline ------------
import claude_lab as _lab


def _run_lab_job(job_id, url, splitter, fresh):
    j = JOBS[job_id]
    j["status"] = "running"
    _persist_job(job_id)

    def progress(msg):
        j["stage"] = msg
        j["done"] = min(j.get("done", 0) + 1, j["total"])
        _persist_job(job_id)

    try:
        man = _lab.run_lab(url, splitter=splitter, progress=progress,
                           job_id=job_id, fresh=fresh)
        j["status"] = "done" if man.get("status") == "ok" else "error"
        j["error"] = man.get("error")
        j["project"] = man.get("project")
        j["stage"] = (("%s — %d panels · %d lines · %d segments · $%.4f" %
                       (man.get("project", ""), man.get("panels", 0),
                        man.get("units", 0), man.get("segments", 0),
                        man.get("cost_usd", 0.0)))
                      if man.get("status") == "ok"
                      else ("failed: " + str(man.get("error"))[:160]))
        j["done"] = j["total"]
    except Exception as e:
        j["status"] = "error"
        j["error"] = str(e)[:500]
    _persist_job(job_id)


class LabRunIn(BaseModel):
    url: str
    splitter: str = "claude"
    fresh: bool = False


class SplitRunIn(BaseModel):
    url: str = ""
    project: str = ""
    blur: bool = False


def _splitlab_pages(body):
    """Where the page images come from: an already-ingested project, or a
    chapter URL scraped on demand. Scraping is free, so a preview never needs
    the chapter to be ingested first."""
    import ingest as _ing
    import splitlab as _sl
    if body.project:
        pdir = os.path.join(_ing.PROJECTS, os.path.basename(body.project))
        pages = os.path.join(pdir, "pages")
        if not os.path.isdir(pages):
            raise HTTPException(404, f"no pages for project {body.project}")
        slug = os.path.basename(body.project)
    else:
        url = (body.url or "").strip()
        if not re.match(r"^https?://", url):
            raise HTTPException(400, "paste a full chapter URL, or pick a project")
        slug = _ing._slug(url)
        pages = os.path.join(_sl.runs_dir(slug), "_pages")
        if not os.path.isdir(pages) or not os.listdir(pages):
            os.makedirs(pages, exist_ok=True)
            sys.path.insert(0, RECAP)
            import scraper
            scraper.download_chapter(url, pages)
    files = sorted(os.path.join(pages, f) for f in os.listdir(pages)
                   if os.path.splitext(f)[1].lower()
                   in (".png", ".jpg", ".jpeg", ".webp"))
    if not files:
        raise HTTPException(400, "no page images found")
    return slug, files


@app.post("/api/split/run")
def split_run(body: SplitRunIn):
    """Preview the background-registration splitter. No model calls, no spend."""
    import splitlab as _sl
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"status": "queued", "done": 0, "total": 1, "kind": "split",
                    "stage": "queued", "error": None, "ts": time.time(),
                    "heartbeat": time.time(),
                    "project": body.project or body.url}

    def work():
        j = JOBS[job_id]
        j["status"] = "running"
        _persist_job(job_id)
        try:
            slug, files = _splitlab_pages(body)
            j["slug"] = slug
            j["total"] = len(files)

            def prog(m):
                # Stop is checked between pages, which is the only point a
                # split can be interrupted safely: a half-written crop set
                # would look like a finished run with pages missing.
                _control_gate(JOBS, job_id, _persist_job)
                j["stage"] = m
                j["done"] = min(j["done"] + 1, j["total"])
                _persist_job(job_id)

            meta = _sl.run(slug, files, on_progress=prog, blur=body.blur)
            j["status"] = "done"
            j["stage"] = (f"{meta['panels']} panels from {meta['pages']} "
                          f"{meta['format']} image(s)")
            j["slug"] = slug
            j["done"] = j["total"]
        except JobCancelled:
            j["status"] = "cancelled"
            j["stage"] = "stopped — partial results discarded"
            import shutil as _sh
            _sh.rmtree(_sl.runs_dir(j.get("slug") or ""), ignore_errors=True)
        except HTTPException as e:
            j["status"] = "error"
            j["error"] = str(e.detail)[:300]
        except Exception as e:
            j["status"] = "error"
            j["error"] = str(e)[:300]
        _persist_job(job_id)

    threading.Thread(target=work, daemon=True).start()
    return {"job": job_id}


class DescribePanelsIn(BaseModel):
    slug: str
    limit: int = 0          # 0 = every panel in the run
    # Long-edge cap for the vision call. 1568 is the API's effective maximum:
    # beyond it the service downscales server-side, so larger values buy
    # tokens rather than resolution. Overridden per call so a legibility
    # experiment changes ONE variable without restarting the service.
    max_px: int = 0         # 0 = leave the module default alone
    tile: bool = False      # split over-tall panels into overlapping tiles


@app.post("/api/describe/panels")
def describe_panels(body: DescribePanelsIn):
    """OCR a stored panel set server-side, where the Claude key already lives.

    Built so a benchmark can be OCR'd for cents and RE-OCR'd whenever it
    changes, instead of a one-off full-chapter run that answers the question
    once. The OCR gate consumes `ocr` + `ocr_confidence`; Split Lab panels have
    neither, because splitting makes no model calls.

    Returns COUNTS ONLY. The dialogue text itself is never sent back — the
    caller needs to know whether a panel has text and how confident the reader
    was, not what the characters said.
    """
    import claude_plus as CP
    import splitlab as _sl
    import usage as _u

    slug = os.path.basename(body.slug or "")
    run = _sl.runs_dir(slug)
    if not os.path.isdir(run):
        raise HTTPException(404, f"no split run '{slug}'")
    if not _validator.api_key():
        raise HTTPException(400, "no Claude API key on this server")

    names = sorted(f for f in os.listdir(run)
                   if f.endswith(".png") and not f.endswith("_blur.png"))
    if body.limit:
        names = names[:body.limit]
    if not names:
        raise HTTPException(400, "that run has no panels")

    from PIL import Image
    panels = []
    for i, f in enumerate(names, start=1):
        try:
            w, h = Image.open(os.path.join(run, f)).size
        except OSError:
            continue
        panels.append({"panel_id": os.path.splitext(f)[0], "file": f,
                       "width": w, "height": h, "n": i, "_n": i})

    # describe_plus resolves images as <pdir>/crops/<file>; the run stores them
    # flat. A symlinked view avoids copying a few hundred MB to satisfy a path.
    work = tempfile.mkdtemp(prefix="ocrbench_")
    link = os.path.join(work, "crops")
    try:
        os.symlink(run, link)
    except OSError:
        os.makedirs(link, exist_ok=True)
        for f in names:
            shutil.copyfile(os.path.join(run, f), os.path.join(link, f))

    job_id = "ocrbench_" + slug[:24]
    _u.set_job(job_id)

    import claude_pipeline as CPL
    prev = CPL.VISION_MAX_PX
    if body.max_px:
        if body.max_px > 1568:
            raise HTTPException(400, "max_px above 1568 buys tokens, not "
                                     "resolution — the API downscales past it")
        CPL.VISION_MAX_PX = int(body.max_px)
    try:
        descs, st = CP.describe_plus(work, panels)
    finally:
        CPL.VISION_MAX_PX = prev

    out = os.path.join(run, "descriptions.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(descs, f, indent=2)

    # KEY NAME MATTERS: describe_plus stores the transcription as `ocr_text`,
    # not `ocr`. Counting the wrong key reported with_ocr=0 for all 57 panels
    # and sent a legibility investigation (and real money) chasing a failure
    # that did not exist. Both spellings are accepted so neither producer can
    # silently read as empty again.
    def _ocr_of(d):
        return str(d.get("ocr_text") or d.get("ocr") or "").strip()

    with_ocr = sum(1 for d in descs if _ocr_of(d))
    conf = [d.get("ocr_confidence") for d in descs
            if d.get("ocr_confidence") is not None]
    # Legibility is a function of how much the panel was shrunk, so the
    # response carries the height bins rather than a single average that
    # would hide the cliff.
    by_h = {"<1200": [0, 0], "1200-1568": [0, 0],
            "1569-2500": [0, 0], ">2500": [0, 0]}
    hmap = {p["panel_id"]: p["height"] for p in panels}
    for d in descs:
        h = hmap.get(d.get("panel_id"), 0)
        k = ("<1200" if h < 1200 else "1200-1568" if h <= 1568
             else "1569-2500" if h <= 2500 else ">2500")
        by_h[k][1] += 1
        if _ocr_of(d):
            by_h[k][0] += 1
    return {"slug": slug, "panels": len(descs),
            "max_px": body.max_px or prev,
            "fill_by_height": {k: {"with_ocr": v[0], "panels": v[1]}
                               for k, v in by_h.items()},
            "empty_ids": [d.get("panel_id") for d in descs
                          if not _ocr_of(d)],
            "with_ocr": with_ocr, "empty_ocr": len(descs) - with_ocr,
            "carrying_confidence": len(conf),
            "mean_confidence": round(sum(conf) / len(conf), 3) if conf else None,
            "calls": st.get("calls"), "cost_usd": st.get("cost_usd")}


@app.get("/api/describe/panels/{slug}")
def describe_panels_read(slug: str):
    """The gate-relevant fields for each panel — deliberately NOT the text."""
    import splitlab as _sl
    run = _sl.runs_dir(os.path.basename(slug))
    try:
        with open(os.path.join(run, "descriptions.json"), encoding="utf-8") as f:
            descs = json.load(f)
    except (OSError, ValueError):
        raise HTTPException(404, "that run has not been OCR'd")
    return {"slug": slug, "panels": [
        {"panel_id": d.get("panel_id"),
         "has_ocr": bool(str(d.get("ocr_text") or d.get("ocr") or "").strip()),
         "ocr_len": len(str(d.get("ocr_text") or d.get("ocr") or "").strip()),
         "height": d.get("height"),
         "ocr_confidence": d.get("ocr_confidence"),
         "desc_confidence": d.get("desc_confidence"),
         "subject_type": d.get("subject_type"),
         "needs_review": d.get("needs_review")}
        for d in descs]}


@app.get("/api/split/runs")
def split_runs():
    import splitlab as _sl
    return {"runs": [{k: v for k, v in m.items() if k != "panel_list"}
                     for m in _sl.list_runs()]}


@app.get("/api/split/run/{slug}")
def split_run_detail(slug: str):
    import splitlab as _sl
    d = _sl.runs_dir(os.path.basename(slug))
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        raise HTTPException(404, "no such split run")


@app.get("/splitimg/{slug}/{name}")
def split_image(slug: str, name: str):
    import splitlab as _sl
    p = os.path.join(_sl.runs_dir(os.path.basename(slug)), os.path.basename(name))
    if not os.path.exists(p):
        raise HTTPException(404, "not found")
    return FileResponse(p, media_type="image/png")


@app.post("/api/lab/run")
async def lab_run(body: LabRunIn):
    """Build a whole chapter independently, from a URL, with Claude making the
    decisions. Produces a REAL project — not a report — so the board, Check,
    approve, export and Review all work on the result with no special cases."""
    url = (body.url or "").strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "paste a full http(s) chapter URL")
    if body.splitter not in _lab.SPLITTERS:
        raise HTTPException(400, f"splitter must be one of {_lab.SPLITTERS}")
    if not _validator.api_key():
        raise HTTPException(
            400, "No Claude API key on this server — set CLAUDE_API_KEY or "
                 "ANTHROPIC_API_KEY in the environment.")
    job_id = uuid.uuid4().hex[:12]
    # ts IS NOT OPTIONAL. /api/jobs sorts by it and truncates to `limit`, so a
    # record without one sorts as 0 and falls off the end of the list — which
    # is exactly why finished lab runs were invisible in the Logs drawer while
    # their money had already been spent.
    JOBS[job_id] = {"status": "queued", "done": 0, "total": 60,
                    "kind": "lab", "error": None, "stage": "queued",
                    "url": url, "splitter": body.splitter,
                    "ts": time.time(),
                    # Known up front, not only on completion — the card needs
                    # to match a LIVE run to its row while it is still running.
                    "project": _lab.lab_id(url, body.splitter)}
    threading.Thread(target=_run_lab_job,
                     args=(job_id, url, body.splitter, body.fresh),
                     daemon=True).start()
    return {"job": job_id, "project": _lab.lab_id(url, body.splitter),
            "splitter": body.splitter}


@app.get("/api/lab/projects")
def lab_projects():
    """Every lab chapter built so far, with what it cost and whether it is
    ready to open on the board."""
    out = []
    try:
        names = sorted(os.listdir(_lab.PROJECTS))
    except FileNotFoundError:
        names = []
    active = os.path.basename(active_project_dir().rstrip("/"))
    for n in names:
        if "-lab-" not in n:
            continue
        d = os.path.join(_lab.PROJECTS, n)
        man = _lab.manifest(d) or {}
        meta = _project_label(d)
        segs = 0
        try:
            with open(os.path.join(d, "segments.json"), encoding="utf-8") as f:
                segs = len(json.load(f))
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        out.append({
            "project": n, "title": meta["title"] or n,
            "series": meta["series"], "chapter": meta["chapter"],
            "splitter": man.get("splitter"), "status": man.get("status"),
            "error": man.get("error"), "url": man.get("url"),
            "panels": man.get("panels"), "units": man.get("units"),
            "segments": segs, "duration": man.get("duration"),
            "cost_usd": man.get("cost_usd"), "calls": man.get("calls"),
            "elapsed_sec": man.get("elapsed_sec"),
            # READY MEANS RENDERABLE. It used to mean "segments.json exists",
            # so a chapter whose audio did not fit its windows still showed a
            # green light and then failed at render. A build that predates the
            # check has timeline=None and keeps the old meaning rather than
            # being wrongly marked broken.
            "timeline": man.get("timeline"),
            "timeline_errors": (man.get("timeline") or {}).get("errors"),
            "ready": segs > 0 and ((man.get("timeline") or {}).get("errors")
                                   in (None, 0)),
            "active": n == active,
        })
    return {"projects": out, "splitters": list(_lab.SPLITTERS),
            "key_configured": bool(_validator.api_key())}


@app.get("/api/lab/report")
def lab_report(project: str | None = None):
    """Operational diagnostics for one lab run — what the pipeline measured
    about its OWN work, which is what says where to go next."""
    import claude_compare
    pdir = (os.path.join(_lab.PROJECTS, os.path.basename(project))
            if project else active_project_dir())
    if not os.path.isdir(pdir):
        raise HTTPException(404, "no such project")
    try:
        return claude_compare.lab_report(pdir)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/test/status")
def claude_test_status():
    """What the TEST tab needs to decide what it can offer: does this project
    have a Gemini baseline, has the experiment run, what did it cost."""
    pdir = active_project_dir()
    meta = _project_label(pdir)
    baseline = _ctest.baseline_panels(pdir)
    man = _ctest.load_manifest(pdir)
    return {
        "project": os.path.basename(pdir.rstrip("/")),
        "title": meta["title"], "series": meta["series"],
        "chapter": meta["chapter"],
        "baseline_panels": len(baseline),
        "has_baseline": bool(baseline),
        "manifest": man,
        "has_claude": bool(_ctest.read(pdir, "descriptions.json")),
        "model": _ctest.MODEL,
        "key_configured": bool(_validator.api_key()),
        "stages": list(_ctest.STAGES),
        "panels_per_call": _ctest.PANELS_PER_CALL,
    }


class ClaudeTestIn(BaseModel):
    stages: list[str] = list(_ctest.STAGES)
    model: str | None = None


@app.post("/api/test/run")
def claude_test_run(body: ClaudeTestIn):
    pdir = active_project_dir()
    bad = [s for s in body.stages if s not in _ctest.STAGES]
    if bad:
        raise HTTPException(400, f"unknown stage(s): {', '.join(bad)}")
    n = len(_ctest.baseline_panels(pdir))
    if not n:
        raise HTTPException(
            400, "This project has not been ingested, so there are no panel "
                 "crops to run the experiment on and no baseline to compare "
                 "against. Ingest the chapter normally first.")
    job_id = uuid.uuid4().hex[:12]
    # Progress denominator: one tick per vision batch plus a few for the
    # script/place/timing stages. Approximate by design — the stage text
    # carries the truth.
    steps = -(-n // _ctest.PANELS_PER_CALL) + 3
    JOBS[job_id] = {"status": "queued", "done": 0, "total": max(1, steps),
                    "kind": "claude-test", "error": None, "stage": "queued"}
    threading.Thread(target=_run_claude_test_job,
                     args=(job_id, pdir, tuple(body.stages), body.model),
                     daemon=True).start()
    return {"job": job_id, "panels": n, "stages": body.stages}


@app.get("/api/test/rows")
def claude_test_rows():
    """The Claude variant as board rows, so the tab can show the five columns
    exactly as the real board does."""
    import claude_compare
    pdir = active_project_dir()
    try:
        return {"rows": claude_compare._claude_rows(pdir)}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/test/compare")
def claude_test_compare():
    import claude_compare
    pdir = active_project_dir()
    try:
        return claude_compare.compare(pdir, review=load_review())
    except ValueError as e:
        raise HTTPException(400, str(e))


def _run_promote_job(job_id, pdir):
    j = JOBS[job_id]
    j["status"] = "running"
    _persist_job(job_id)

    def progress(msg):
        j["stage"] = msg
        j["done"] = min(j.get("done", 0) + 1, j["total"])
        _persist_job(job_id)

    try:
        out = _ctest.promote(pdir, progress=progress)
        j["status"] = "done"
        j["stage"] = ("built %s — %d segments, %.0fs" %
                      (out["project"], out["segments"], out["duration"]))
        j["result"] = out
        j["done"] = j["total"]
    except Exception as e:
        j["status"] = "error"
        j["error"] = str(e)[:500]
    _persist_job(job_id)


@app.post("/api/test/promote")
def claude_test_promote():
    """Turn the Claude experiment into a REAL, playable project.

    Runs Claude's script through the STANDARD TTS path and builds render
    segments from Claude's own placement and crops — so the result is a normal
    project the board, approve, export and Review pages already understand, and
    can actually be watched. The baseline is never written to; the result is a
    sibling project you can delete.
    """
    pdir = active_project_dir()
    if not _ctest.read(pdir, "script.json"):
        raise HTTPException(
            400, "Run the Claude pipeline first — there is no experiment "
                 "output to promote yet.")
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"status": "queued", "done": 0, "total": 12,
                    "kind": "claude-promote", "error": None, "stage": "queued"}
    threading.Thread(target=_run_promote_job, args=(job_id, pdir),
                     daemon=True).start()
    return {"job": job_id, "project": _ctest.promoted_id(pdir)}


@app.post("/api/test/reset")
def claude_test_reset():
    """Throw the experiment away. It is a sidecar, so this cannot touch the
    production board."""
    import shutil
    d = _ctest.out_dir(active_project_dir())
    if os.path.isdir(d):
        shutil.rmtree(d)
    return {"ok": True, "removed": os.path.basename(d)}


@app.get("/")
def root_redirect():
    """Storyboard is the main page (v2); the legacy UI lives at /legacy/."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/storyboard")


@app.get("/legacy/")
def legacy_ui():
    """Archived original review UI (cold storage, still functional)."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "static", "legacy", "index.html")
    if not os.path.exists(p):
        raise HTTPException(404, "legacy UI not present in this build")
    return HTMLResponse(open(p, encoding="utf-8").read())


@app.get("/api/storyboard/approval")
def storyboard_approval():
    return {"approved": storyboard_approved()}


# ---- storyboard editor v2 ops (P2-P6): every op rewrites segments.json ----
def _sb_op(fn, *a, **kw):
    import storyboard_edit
    _snapshot()                       # undo covers editor ops too
    try:
        segs = fn(active_project_dir(), *a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))
    total = round(segs[-1]["start"] + segs[-1]["dur"], 3) if segs else 0
    return {"ok": True, "n_segments": len(segs), "total": total}


class IncludeIn(BaseModel):
    panel_id: str
    hold: float = 2.5     # silent-hold seconds for script-less panels


@app.post("/api/storyboard/include")
def sb_include(body: IncludeIn):
    import storyboard_edit
    pdir = active_project_dir()
    scenes = []
    try:
        scenes = json.load(open(os.path.join(pdir, "script.json")))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    descs = json.load(open(os.path.join(pdir, "descriptions.json")))
    return _sb_op(storyboard_edit.include_panel, body.panel_id,
                  scenes, descs, hold=body.hold)


class SetIncludedIn(BaseModel):
    panel_id: str | None = None
    all: bool = False
    included: bool


@app.post("/api/storyboard/set_included")
def sb_set_included(body: SetIncludedIn):
    """T3: the user's final-video inclusion flag. Never set by the system —
    segments are born unchecked; only checked ones export/concat/render."""
    segs = load_segments()
    hit = 0
    for s in segs:
        if body.all or s.get("panel_id") == body.panel_id:
            s["user_included"] = body.included
            hit += 1
    if not hit:
        raise HTTPException(404, "no segment for that panel")
    _snapshot("tick")
    _write_segments(segs)
    return {"ok": True, "updated": hit,
            "included": sum(1 for s in segs if s.get("user_included"))}


class ExcludeIn(BaseModel):
    panel_id: str


@app.post("/api/storyboard/exclude")
def sb_exclude(body: ExcludeIn):
    import storyboard_edit
    return _sb_op(storyboard_edit.exclude_panel, body.panel_id)


class SegIn(BaseModel):
    seg_index: int


@app.post("/api/storyboard/delete")
def sb_delete(body: SegIn):
    """Hard-delete one image slot. Undo covers it (snapshot first)."""
    import storyboard_edit
    _snapshot()
    try:
        segs, info = storyboard_edit.delete_segment(active_project_dir(),
                                                    body.seg_index)
    except (ValueError, IndexError, StopIteration) as e:
        raise HTTPException(400, str(e) or "segment not found")
    total = round(segs[-1]["start"] + segs[-1]["dur"], 3) if segs else 0
    return {"ok": True, "n_segments": len(segs), "total": total, **info}


@app.post("/api/storyboard/duplicate")
def sb_duplicate(body: SegIn):
    """Copy an image into a new silent slot right after it."""
    import storyboard_edit
    _snapshot()
    try:
        segs, info = storyboard_edit.duplicate_segment(active_project_dir(),
                                                       body.seg_index)
    except (ValueError, IndexError, StopIteration) as e:
        raise HTTPException(400, str(e) or "segment not found")
    total = round(segs[-1]["start"] + segs[-1]["dur"], 3) if segs else 0
    return {"ok": True, "n_segments": len(segs), "total": total, **info}


class DurationIn(BaseModel):
    seg_index: int
    dur: float


@app.post("/api/storyboard/duration")
def sb_duration(body: DurationIn):
    import storyboard_edit
    return _sb_op(storyboard_edit.set_duration, body.seg_index, body.dur)


class BoundaryIn(BaseModel):
    seg_index: int
    delta: float          # + grows this segment into the next; - shrinks


@app.post("/api/storyboard/boundary")
def sb_boundary(body: BoundaryIn):
    import storyboard_edit
    return _sb_op(storyboard_edit.move_boundary, body.seg_index, body.delta)


class SegOnlyIn(BaseModel):
    seg_index: int


class RotationIn(BaseModel):
    project: str
    seg_index: int
    degrees: int


@app.post("/api/storyboard/rotation")
def sb_rotation(body: RotationIn):
    import storyboard_edit
    import panel_framing
    if not body.project:
        raise HTTPException(400, "choose the chapter whose picture should turn")
    try:
        panel_framing.rotation({"rotation_deg": body.degrees})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if any(x.get("project") == body.project
           and (x.get("type") == "finalize" or "seg_indices" in x)
           and x.get("status") in ("running", "queued", "paused", "pausing")
           for x in list(JOBS.values())):
        raise HTTPException(409, "wait for this chapter's render to finish before turning a picture")
    with _bind_project(project_dir_for(body.project)):
        return _sb_op(storyboard_edit.set_rotation, body.seg_index, body.degrees)


class AutoFrameIn(BaseModel):
    project: str
    dry_run: bool = False


@app.post("/api/storyboard/auto_framing")
def sb_auto_framing(body: AutoFrameIn):
    """Automatic orientation + subject framing for one named chapter.

    Reframes only default full-panel segments, suggests (or, with
    AUTO_TURN=apply, applies) turns, and leaves every reviewer decision
    alone. Vision calls go through the usage gate and are cached per image.
    One Undo restores the previous board.
    """
    import storyboard_edit
    import auto_framing
    if not body.project:
        raise HTTPException(400, "choose the chapter to frame")
    if auto_framing.default_ask() is None:
        raise HTTPException(409, "automatic framing is off or the vision key is missing")
    if any(x.get("project") == body.project
           and (x.get("type") == "finalize" or "seg_indices" in x)
           and x.get("status") in ("running", "queued", "paused", "pausing")
           for x in list(JOBS.values())):
        raise HTTPException(409, "wait for this chapter's render to finish before reframing")
    pdir = project_dir_for(body.project)
    with _bind_project(pdir):
        if not body.dry_run:
            _snapshot()
        try:
            segs, summary = storyboard_edit.auto_frame(pdir, dry_run=body.dry_run)
        except ValueError as e:
            raise HTTPException(400, str(e))
    return {"ok": True, "n_segments": len(segs), **summary}


@app.post("/api/storyboard/use_full_panel")
def sb_use_full_panel(body: SegOnlyIn):
    """P3: reviewer overrides a bad planner crop with the whole panel.

    Writes crop_bbox_norm=[0,0,1,1] into segments.json — the SAME manifest the
    exporter reads — so the override reaches the video, not just the board.
    The planner's box is preserved in crop_bbox_norm_ai and is restorable.
    """
    import storyboard_edit
    out = _sb_op(storyboard_edit.use_full_panel, body.seg_index)
    out["crop"] = "full"
    return out


@app.post("/api/storyboard/restore_crop")
def sb_restore_crop(body: SegOnlyIn):
    import storyboard_edit
    out = _sb_op(storyboard_edit.restore_ai_crop, body.seg_index)
    out["crop"] = "planner"
    return out


class RepairIn(BaseModel):
    dry_run: bool = False


@app.post("/api/storyboard/repair_slices")
def sb_repair_slices(body: RepairIn):
    """Repair the timeline faults that block rendering.

    Runs all three, because the pre-render error used to point operators here
    for a fault this endpoint could not actually fix: a beat scheduled outside
    its own segment (left behind when a deleted segment handed its audio to a
    later sibling) is a single record, so the slice repairs skipped it entirely
    and the render stayed blocked with no way forward.
    """
    import storyboard_edit
    if not body.dry_run:
        _snapshot()
    try:
        pdir = active_project_dir()
        # One shared sequence (storyboard_edit.repair_all) — the lab and the
        # Gemini ingest run the same one, so the three can never drift apart.
        return storyboard_edit.repair_all(pdir, dry_run=body.dry_run)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/validate")
def api_validate():
    """P0: the timing/crop contract for the active project. Read-only."""
    import storyboard_edit
    try:
        return storyboard_edit.validate_timeline(active_project_dir())
    except storyboard_edit.TimelineNotReady as e:
        # 200 with ready=False, not a 500: the board polls this and a project
        # mid-ingest is a normal state.
        return {"ok": True, "ready": False, "reason": str(e),
                "errors": [], "warnings": [], "n_errors": 0,
                "n_warnings": 0, "n_segments": 0}


def _gate_timeline(seg_indexes, action):
    """Refuse to render/export a timeline that would cut narration off."""
    import storyboard_edit
    try:
        v = storyboard_edit.validate_timeline(active_project_dir())
    except storyboard_edit.TimelineNotReady as e:
        raise HTTPException(409, f"{action} blocked — {e}")
    want = set(seg_indexes)
    import narration_guard
    bad = narration_guard.assistant_lines(_segments_of(active_project_dir()), want)
    if bad:
        detail = "; ".join(f'seg {si}: "{t[:80]}"' for si, _bi, t in bad[:4])
        raise HTTPException(400, f"{action} blocked — narration contains AI assistant text, not story: "
                                 f"{detail}. Edit or delete the line on the board.")
    errs = [e for e in v["errors"] if e["seg"] in want]
    framing = [e for e in errs if e["rule"] == "F4-invalid-rotation"]
    if framing:
        detail = "; ".join(f"seg {e['seg']}: {e['msg']}" for e in framing[:6])
        raise HTTPException(400, f"{action} blocked — {detail}. Choose a valid picture rotation on the board.")
    if errs:
        detail = "; ".join(f"seg {e['seg']}: {e['msg']}" for e in errs[:6])
        raise HTTPException(400,
            f"{action} blocked — {len(errs)} timing error(s) would cut narration. "
            f"{detail}"
            + (f" (+{len(errs) - 6} more)" if len(errs) > 6 else "")
            + ". Run POST /api/storyboard/repair_slices — it re-binds swapped "
              "slices, collapses overlapping duplicates of one sentence, AND "
              "re-seats beats scheduled outside their own segment.")


class MoveIn(BaseModel):
    seg_index: int
    to: int               # target playback position (0-based)


@app.post("/api/storyboard/move")
def sb_move(body: MoveIn):
    import storyboard_edit
    return _sb_op(storyboard_edit.reorder, body.seg_index, body.to)


class AssignIn(BaseModel):
    seg_index: int
    panel_id: str
    move_here: bool = False   # also move to that panel's reading-order spot


@app.post("/api/storyboard/assign")
def sb_assign(body: AssignIn):
    """Free placement: drop a seg card onto ANY row. The narration/timing
    stay put; only the artwork changes (move_here also re-sequences)."""
    import storyboard_edit
    return _sb_op(storyboard_edit.assign_panel, body.seg_index, body.panel_id,
                  _load_descriptions(), body.move_here)


class AddLineIn(BaseModel):
    seg_index: int
    text: str


@app.post("/api/storyboard/addline")
def sb_addline(body: AddLineIn):
    import storyboard_edit
    return _sb_op(storyboard_edit.add_line, body.seg_index, body.text,
                  _synth_rest)      # usage-gated TTS, hash cache applies


class ApproveIn(BaseModel):
    approved: bool
    rerender_all: bool = False   # force: rebuild every ticked clip
    keep_voice: bool = False     # render in the chapter's own voice, no re-voice
    force_start: bool = False    # internal: queue worker starting the single allowed render
    allow_posted: bool = False   # render a chapter that is already in a posted video


class DelLineIn(BaseModel):
    seg_index: int
    beat_index: int


@app.post("/api/storyboard/delline")
def sb_delline(body: DelLineIn):
    """M8: drop one narration line from the video (text + audio)."""
    import storyboard_edit
    _snapshot()
    try:
        storyboard_edit.delete_line(active_project_dir(), body.seg_index,
                                    body.beat_index)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/storyboard/undo")
def storyboard_undo():
    """Walk the timeline back one edit.

    Restores the manifest as it stood before the last mutating op, rather than
    applying an inverse — several ops here slice audio or synthesise it, and
    "apply the opposite" would be fifteen separate chances to drift.
    """
    import storyboard_edit as edit
    pdir = active_project_dir()
    said = {b["index"]: b.get("text") for s in load_segments() for b in s.get("beats", []) if not b.get("file")}
    try:
        res = edit.undo(pdir)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # A walked-back line edit restores the old words; put the old recording
    # back too (free: it is in the saved recordings), or the old text would
    # play with the new voice line.
    for s in load_segments():
        for b in s.get("beats", []):
            if b.get("file") or b["index"] not in said or said[b["index"]] == b.get("text") \
                    or not (b.get("text") or "").strip():
                continue
            try:
                _synth_rest(b["text"], os.path.join(_audio_dir(), f"beat_{b['index']:03d}.mp3"))
            except Exception as e:
                res["voice"] = f"line {b['index']} could not be re-recorded: {e}"
    return res


@app.get("/api/storyboard/undo")
def storyboard_undo_stack():
    """What undo would walk back through — so the button can name the edit."""
    import storyboard_edit as edit
    return {"stack": edit.undo_stack(active_project_dir())}


@app.post("/api/storyboard/approve")
def storyboard_approve(body: ApproveIn):
    import time
    if body.approved and not body.allow_posted:
        cover = _posted_cover(active_project_dir())
        if cover:
            raise HTTPException(409, cover["why"] + " — not rendered (allow_posted renders it anyway)")
    json.dump({"approved": body.approved, "ts": time.time()},
              open(_approval_path(), "w"))
    if not body.approved:
        return {"ok": True, "approved": False}
    # USER CONTRACT: approving RENDERS the ticked segments and EXPORTS the
    # final narrated video, as one visible background job.
    segs = load_segments()
    ticked = video_segments(segs)
    if getattr(body, "rerender_all", False):
        pdir = active_project_dir()
        for s_ in ticked:                      # drop clips so all rebuild
            cp = os.path.join(pdir, s_.get("clip", ""))
            if s_.get("clip") and os.path.exists(cp):
                os.remove(cp)
        try:
            os.remove(_epochs_path())
        except OSError:
            pass
    if not ticked:
        return {"ok": True, "approved": True, "job": None,
                "note": "nothing ticked — tick segments, then approve again"}

    curr_pid = get_active_project_id()
    # Concurrency rule: NEVER RENDER MULTIPLE CHAPTERS AT THE SAME TIME.
    # If another chapter is currently rendering and this is not the queue worker starting it, queue it!
    if not getattr(body, "force_start", False):
        active_other = _render_lock(except_pid=curr_pid)
        is_running = any(j.get("type") == "finalize" and j.get("status") in ("queued", "running") for j in JOBS.values())
        if active_other or is_running:
            it, why = _rq.add(_ingest_mod.PROJECTS, curr_pid, keep_voice=bool(body.keep_voice),
                              allow_posted=bool(body.allow_posted))
            _rq_kick()
            pos = _rq.position(_ingest_mod.PROJECTS, curr_pid) or {}
            return {"ok": True, "approved": True, "job": None, "queued": True, "render_queue": pos,
                    "note": f"Another chapter is rendering — queued #{pos.get('place', 1)} in line (never renders simultaneously)"}

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"type": "finalize", "status": "queued", "stage": "queued",
                    "done": 0, "total": 0, "current_seg": None, "error": None,
                    "export": None, "url": None, "ts": time.time(),
                    "project": curr_pid, "keep_voice": bool(body.keep_voice)}
    _persist_job(job_id)
    threading.Thread(target=_run_finalize_job, args=(job_id,),
                     daemon=True).start()
    return {"ok": True, "approved": True, "job": job_id,
            "n_render": len([s for s in ticked if not os.path.exists(
                os.path.join(active_project_dir(), s.get("clip", "")))]),
            "n_ticked": len(ticked)}


# --- Database Backups & Disaster Recovery (Scrapper Engine) ---
import backup as _backup_mod

@app.get("/api/backup/status")
def api_backup_status():
    return _backup_mod.get_backup_status()


@app.post("/api/backup/run")
def api_backup_run():
    try:
        return _backup_mod.create_backup(tag="manual", upload_to_drive=True)
    except Exception as exc:
        raise HTTPException(500, f"Backup failed: {exc}")


@app.get("/api/backup/download/{filename}")
def api_backup_download(filename: str):
    safe_name = os.path.basename(filename)
    fpath = _backup_mod.get_local_backups_dir() / safe_name
    if not fpath.is_file():
        raise HTTPException(404, "Backup file not found")
    return FileResponse(str(fpath), media_type="application/gzip", filename=safe_name)


# ---- E7: project backup (volume data is as precious as unpushed code) ---
@app.get("/api/backup/{project_id}")
def backup_project(project_id: str):
    """Tar.gz of one project's PAID artifacts: descriptions (Gemini spend),
    audio (TTS spend), scripts, segments, review state. Excludes clips/ and
    crops/ — both regenerable locally at zero API cost."""
    import io
    import tarfile
    import ingest as _ing
    pdir = os.path.join(_ing.PROJECTS, project_id)
    if not os.path.isdir(pdir) or "/" in project_id or ".." in project_id:
        raise HTTPException(404, "unknown project")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for root, dirs, files in os.walk(pdir):
            dirs[:] = [d for d in dirs if d not in ("clips", "crops")]
            for fn in files:
                full = os.path.join(root, fn)
                tar.add(full, arcname=os.path.relpath(full, _ing.PROJECTS))
    buf.seek(0)
    from fastapi.responses import Response
    return Response(content=buf.read(), media_type="application/gzip",
                    headers={"Content-Disposition":
                             f'attachment; filename="{project_id}.tar.gz"'})


@app.get("/health")
def liveness():
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    # Verify workspace is writable
    test_file = os.path.join(WORK, ".ready_test")
    try:
        with open(test_file, "w") as f:
            f.write("ready")
        os.remove(test_file)
        return {"status": "ready"}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Workspace not writeable: {e}")


@app.get("/api/health")
def health():
    import usage
    import shutil
    
    # Disk space check on WORK directory
    total_gb, used_gb, free_gb, pct = 0.0, 0.0, 0.0, 0.0
    try:
        total, used, free = shutil.disk_usage(WORK)
        total_gb = round(total / (1024**3), 2)
        used_gb = round(used / (1024**3), 2)
        free_gb = round(free / (1024**3), 2)
        pct = round((used / total) * 100, 1)
    except Exception:
        pass
        
    # Usage caps check
    summary = usage.daily_summary()
    gemini_calls = summary.get("gemini_calls", 0)
    tts_chars = summary.get("tts_chars", 0)
    est_cost_usd = summary.get("est_cost_usd", 0.0)
    
    warnings = []
    if pct > 85.0:
        warnings.append(f"Low disk space: {pct}% used on persistent volume.")
    if gemini_calls >= usage.MAX_DAILY_GEMINI_CALLS * 0.9:
        warnings.append(f"Gemini daily calls are near limit ({gemini_calls}/{usage.MAX_DAILY_GEMINI_CALLS}).")
    if tts_chars >= usage.MAX_DAILY_TTS_CHARS * 0.9:
        warnings.append(f"TTS daily characters are near limit ({tts_chars}/{usage.MAX_DAILY_TTS_CHARS}).")
    if est_cost_usd >= usage.daily_cap() * 0.9:
        warnings.append(f"Daily spend is near cap (${est_cost_usd:.2f}/${usage.daily_cap():.2f}).")
        
    status = "OK"
    if len(warnings) > 0:
        status = "WARNING"
    if pct > 95.0 or est_cost_usd >= usage.daily_cap():
        status = "CRITICAL"
        
    return {
        "status": status,
        "disk": {
            "total_gb": total_gb,
            "used_gb": used_gb,
            "free_gb": free_gb,
            "percent": pct
        },
        "caps": {
            "gemini_calls": gemini_calls,
            "gemini_limit": usage.MAX_DAILY_GEMINI_CALLS,
            "tts_chars": tts_chars,
            "tts_limit": usage.MAX_DAILY_TTS_CHARS,
            "est_cost_usd": est_cost_usd,
            "spend_limit_usd": usage.daily_cap(),
            "warnings": warnings
        },
        "config": {
            "gemini_api_key_configured": bool(os.environ.get("GEMINI_API_KEY")),
            "tts_api_key_configured": bool(os.environ.get("TTS_API_KEY") or os.environ.get("GEMINI_API_KEY"))
        }
    }


# Debug endpoints (/api/debug/test-planner, /ps, /cat) removed 2026-10-04 in the rebuild cleanup:
# they were left over from Session 21 debugging and no page used them.


# ================================================================ AUTOPILOT
# Chapter Autopilot (owner request 2026-10-03): ingest new chapters of every
# watchlist series on its own, one at a time, round robin, under the daily
# cap; they land in Projects as "Ready for review". Plus resume after stops,
# restarts and cap pauses, and archive-after-publish. Logic in autopilot.py
# and project_archive.py; this is the wiring. OFF by default.
import autopilot as _autopilot
import project_archive as _archive

_SCHED = {"started": False, "last_run": None, "last_error": None}


_MADE_CACHE = {"at": 0.0, "data": None}


def _made_registry(max_age=20):
    """Every chapter that was ever made, per TRACKER series, whatever site it
    came from (owner, 2026-10-16, third report of autopilot remaking chapters):
      * a chapter folder that exists now (any source: Asura, WEBTOON, a mirror);
      * a chapter inside a merged video;
      * a chapter you deleted (in the Deleted bin, or only in the gone record);
      * anything autopilot's own record says it made.
    Before this, only existing folders + autopilot's record counted, so a chapter
    made by hand and later deleted/cleaned up (or made from a mirror under
    another folder name) looked "not made" and could be made again.
    Returns {series_id: {chapter: "where it is"}}."""
    import ingest as _ing
    import autopilot as _ap
    if _MADE_CACHE["data"] is not None and time.time() - _MADE_CACHE["at"] < max_age:
        return _MADE_CACHE["data"]
    reg = {}

    def put(sid, ch, where):
        if sid and ch not in (None, ""):
            reg.setdefault(sid, {}).setdefault(_ap.norm_chapter(ch), where)

    def sid_of(meta):
        try:
            return _canon_series(meta) or meta.get("series_id") or ""
        except Exception:
            return meta.get("series_id") or ""
    def finished(d):
        # a make that failed part-way is NOT made (autopilot must retry it)
        if os.path.exists(os.path.join(d, "segments.json")):
            return True
        try:
            return any(f.endswith(".mp4") for f in os.listdir(os.path.join(d, "exports")))
        except OSError:
            return False
    root = _ing.PROJECTS
    for pid in os.listdir(root):
        pj = os.path.join(root, pid, "project.json")
        if pid.startswith("_") or not os.path.exists(pj) or not finished(os.path.join(root, pid)):
            continue
        meta = _read_json(pj) or {}
        sid = sid_of(meta)
        if meta.get("kind") == "range":
            try:
                for n in range(int(meta["chapters_start"]), int(meta["chapters_end"]) + 1):
                    put(sid, n, f"inside the merged video {pid}")
            except (KeyError, TypeError, ValueError):
                pass
        elif meta.get("chapter"):
            put(sid, meta["chapter"], f"made ({pid})")
    tdir = os.path.join(root, TRASH_DIR)
    if os.path.isdir(tdir):
        for n in os.listdir(tdir):
            if not finished(os.path.join(tdir, n)):
                continue
            meta = _read_json(os.path.join(tdir, n, "project.json")) or {}
            if meta.get("kind") == "range":
                continue                   # its chapters were released when it was deleted
            if meta.get("chapter"):
                put(sid_of(meta), meta["chapter"], f"in Deleted ({n.rsplit('__', 1)[0]}) — restore it there")
    for gpid, g in (_read_json(os.path.join(root, GONE_NAME)) or {}).items():
        if "_ch" in gpid and "-" in gpid.rsplit("_ch", 1)[-1]:
            continue                       # a deleted merged video: its chapters were released
        if g.get("chapter"):
            put(sid_of({"url": g.get("url"), "series": g.get("series")}), g["chapter"],
                f"made before, then {'posted and ' if g.get('posted') else ''}removed ({gpid})")
    try:
        for e in (_ap.load(root).get("ledger") or {}).values():
            if e.get("status") == "done":
                put(e.get("series_id"), e.get("chapter"), f"made by autopilot ({e.get('project')})")
    except Exception:
        pass
    _MADE_CACHE.update(at=time.time(), data=reg)
    return reg


def _already_made(url):
    """(series_id, chapter, where) when the chapter this link points to was
    already made in any form; else None."""
    import ingest as _ing
    import autopilot as _ap
    try:
        _slug, ch = _ing.parse_series_chapter(url)
        sid = _canon_series({"url": url})
        if not sid or ch in (None, ""):
            return None
        where = (_made_registry(max_age=0).get(sid) or {}).get(_ap.norm_chapter(ch))
    except Exception as e:  # noqa — the check must never be what breaks a make
        print(f"[made check] {url}: {e}", flush=True)
        return None
    return (sid, _ap.norm_chapter(ch), where) if where else None


def _ap_deps():
    import providers as _prov
    import watchlist as _wl

    def refresh():
        for s in _wl_view()["series"]:
            if s.get("best_mirror"):
                try:
                    _source_backup_event(s["title"], _wl.refresh_series(_wl_root(), s["id"]))
                except Exception as e:  # noqa
                    print(f"[autopilot] refresh {s['id']} failed: {e}", flush=True)

    def live_projects():
        return {_ingest_mod.project_id(j.get("url", ""), j.get("variant", ""))
                for j in list(INGEST.values())
                if j.get("status") in ("queued", "running", "paused", "pausing")}

    def running_projects():
        return {_job_pid(j) for j in list(INGEST.values()) if j.get("status") == "running"}

    def queue_busy():
        # A chapter paused by a usage limit today also holds the line: starting
        # another would only pause too (owner, 2026-10-06: ch.182 started and
        # paused right after ch.181). They resume first when there is room.
        # With INGEST_WORKERS > 1 the line is "busy" only when every worker
        # has a chapter; a paused or held chapter still stops new starts.
        active = sum(1 for j in list(INGEST.values()) if j.get("status") in ("queued", "running"))
        return active >= _ingest_workers() or bool(_paused_today()) or \
            any(j.get("status") in ("paused", "pausing", "held") for j in list(INGEST.values()))

    def spend():
        d = usage.daily_summary()
        # spent + uncertain + held for running calls: what the cap is checked against
        spent = d.get("committed_usd", d.get("est_cost_usd", 0.0)) if d.get("date") == usage._today() else 0.0
        return float(spent or 0.0), float(usage.daily_cap())

    def chapter_url(row, chapter):
        m = row["mirror"]
        return _prov.by_name(m["source"]).chapter_url(m["series_url"], chapter)

    def view():
        reg = _made_registry()
        out = []
        for sx in _wl_view()["series"]:
            sx = dict(sx)
            sx["made_any"] = sorted((reg.get(sx["id"]) or {}).keys())    # the never-remake list
            out.append(sx)
        return out

    return {"view": view, "refresh": refresh, "ap_spend": _ap_spent_today,
            "canon": _prov.canonical_key, "live_projects": live_projects,
            "queue_busy": queue_busy, "running_projects": running_projects, "spend": spend, "chapter_url": chapter_url,
            "project_id": lambda url: _ingest_mod.project_id(url),
            "enqueue": lambda url, engine: _enqueue_ingest(url, False, engine, "", None,
                                                           source="autopilot"),
            # engine "agent": the pick is prepared for the writer, not ingested
            "prepare": _ap_hand_prepare, "preparing": lambda: bool(_HAND_PREPARING),
            "writer_busy": _hand_writer_busy}


def _ap_spent_today():
    """Metered spend of autopilot's own jobs today (ET), from the usage index —
    the number autopilot's $ budget is checked against. It used to re-read the
    whole usage log every 30 seconds."""
    jobs = {e.get("job") for e in _autopilot.load(_ingest_mod.PROJECTS)["ledger"].values()
            if e.get("source") == "autopilot" and e.get("job")}
    if not jobs:
        return 0.0
    today, by = _autopilot.et_day(time.time()), _usage_index()["by_job_day"]
    return round(sum(by.get((j, today), 0.0) for j in jobs), 4)


def _waiting_ingests(status):
    # The shared directory also contains render/finalize/publish history.
    # Match _job_rows' ingest scope: otherwise startup recovery rewrites a
    # completed render's shadow record or even re-ingests its chapter URL.
    return [j for j in _all_ingest_jobs()
            if j.get("status") == status and not j.get("type")
            and not str(j.get("job", "")).startswith("render_")]


# ---- the line (owner, 2026-10-06: "avoid more than 2 chapters at once — 3
# paused/resumed and 1 running gets messy and doesn't account for daily
# limits"). At most LINE_MAX chapters are in the line (queued, running or
# paused). Others wait OUTSIDE it as "held" and start by themselves, oldest
# first, when a place frees up; one paused by a daily limit only re-enters
# when there is room under the limits.
# with several workers the line holds at least one waiting chapter per worker
LINE_MAX = max(1, int(os.environ.get("INGEST_LINE_MAX", "2")), _ingest_workers() + 1)
_LINE_ST = ("queued", "running", "paused", "pausing")


def _line_count():
    return sum(1 for j in list(INGEST.values()) if j.get("status") in _LINE_ST)


def _hold(job_id, why="waiting its turn — at most %d chapters are made at once; it starts by itself" % LINE_MAX):
    rec = INGEST.get(job_id) or _load_ingest(job_id) or {}
    rec.update(status="held", stage="held", msg=why, error=None)
    INGEST[job_id] = rec
    _persist_ingest(job_id)
    with _QUEUE_LOCK:
        _QUEUE[:] = [q for q in _QUEUE if q[0] != job_id]


def _fill_line():
    """Start waiting chapters, oldest first, until the line is full."""
    n = 0
    waiting = sorted(_waiting_ingests("held") + _waiting_ingests("budget_paused"),
                     key=lambda x: x.get("ts", 0))
    today = usage._today()
    for j in waiting:
        if _line_count() >= LINE_MAX:
            break
        if j.get("status") == "budget_paused" and not _cap_headroom():
            continue
        why = ("resumed: its turn came" if j.get("status") == "held" else
               "resumed: a new spend day started" if j.get("paused_day") != today else
               "resumed: there is room under the limits again")
        _enqueue_ingest(j.get("url", ""), False, j.get("engine", "gemini"), j.get("variant", ""),
                        j.get("direct_speech"), job_id=j["job"], why=why)
        _autopilot.set_status_for_job(_ingest_mod.PROJECTS, j["job"], "queued")
        n += 1
    return n


def _trim_line():
    """If more than LINE_MAX are in the line (e.g. from before this rule),
    hold the newest ones that haven't started."""
    over = _line_count() - LINE_MAX
    if over <= 0:
        return 0
    waiting = sorted((dict(j, id=k) for k, j in list(INGEST.items()) if j.get("status") == "queued"),
                     key=lambda x: -(x.get("ts") or 0))
    for j in waiting[:over]:
        _hold(j["id"])
    return min(over, len(waiting))


def _resume_interrupted():
    """Startup: re-queue ingests a restart cut off (see the boot sweep) — at
    most LINE_MAX; the rest wait their turn ("held")."""
    n = 0
    for j in sorted(_waiting_ingests("interrupted"), key=lambda x: x.get("ts", 0)):
        jid = j["job"]
        rec = _load_ingest(jid) or {}
        rec["resumes"] = rec.get("resumes", 0) + 1
        INGEST[jid] = rec
        if _line_count() >= LINE_MAX:
            _hold(jid, "waiting its turn after a server restart; it starts by itself")
            continue
        url = rec.get("url") or ""
        if not url:
            # 2026-10-11 audit: a record without its link was re-queued with an
            # empty url ("unknown url type: ''"). Recover it from the project;
            # if there's none, say so instead of scraping nothing.
            pid_ = (rec.get("project") or {}).get("id") if isinstance(rec.get("project"), dict) else rec.get("project")
            if pid_:
                url = (_read_json(os.path.join(_ingest_mod.PROJECTS, str(pid_), "project.json")) or {}).get("url") or ""
            if not url:
                rec.update(status="error", error="can't resume after the restart: the job has no chapter link")
                INGEST[jid] = rec
                _persist_ingest(jid)
                _settle_written_off(jid, rec["error"])
                print(f"[boot] {jid}: not resumed — no chapter link on record", flush=True)
                continue
            rec["url"] = url
        ctl = "pause" if rec.get("control") == "pause" else "run"
        _enqueue_ingest(url, False, rec.get("engine", "gemini"),
                        rec.get("variant", ""), rec.get("direct_speech"), job_id=jid,
                        control=ctl, why=f"resumed after a server restart ({rec['resumes']} of {RESUME_MAX})")
        _autopilot.set_status_for_job(_ingest_mod.PROJECTS, jid, "queued")
        n += 1
    # chapters waiting their turn show in the jobs bar right after a restart
    # (the bar reads INGEST; they were only on disk until their turn came)
    for j in _waiting_ingests("held"):
        if j["job"] not in INGEST:
            rec = _load_ingest(j["job"])
            if rec:
                INGEST[j["job"]] = rec
    if n:
        print(f"[boot] resumed {n} interrupted ingest(s)", flush=True)
    return n


def _cap_headroom():
    """Room under EVERY daily limit for one more chapter right now (spend,
    AI calls, voice characters). Used to resume chapters the moment a limit
    is raised, not only at midnight (owner, 2026-10-06)."""
    try:
        d = usage.daily_summary()
        if d.get("date") != usage._today():
            return True
        est = _autopilot.estimate(_autopilot.load(_ingest_mod.PROJECTS)["ledger"])
        return (float(d.get("committed_usd") or d.get("est_cost_usd") or 0) + est <= usage.daily_cap()
                and int(d.get("gemini_calls") or 0) + 700 <= usage.MAX_DAILY_GEMINI_CALLS
                and int(d.get("tts_chars") or 0) + 15000 <= usage.MAX_DAILY_TTS_CHARS)
    except Exception:
        return False


def _paused_today():
    today = usage._today()
    return [j for j in _waiting_ingests("budget_paused") if j.get("paused_day") == today]


def _resume_budget_paused():
    """Scheduler step: trim an over-full line, then fill it from chapters
    waiting their turn or paused by a limit (see _fill_line)."""
    _trim_line()
    return _fill_line()


def _resume_budget_paused_old():
    """(replaced by _fill_line; kept for reference)"""
    today = usage._today()
    room = _cap_headroom()
    n = 0
    for j in sorted(_waiting_ingests("budget_paused"), key=lambda x: x.get("ts", 0)):
        if j.get("paused_day") == today and not room:
            continue
        _enqueue_ingest(j.get("url", ""), False, j.get("engine", "gemini"), j.get("variant", ""),
                        j.get("direct_speech"), job_id=j["job"],
                        why=("resumed: a new spend day started" if j.get("paused_day") != today
                             else "resumed: there is room under the limits again"))
        _autopilot.set_status_for_job(_ingest_mod.PROJECTS, j["job"], "queued")
        n += 1
    return n


def _reworked_since(pdir, when):
    """True when the chapter has a video or an archived re-run newer than `when`."""
    if not when:
        return False
    for sub, ok in (("exports", lambda f: f.endswith(".mp4")), ("_revisions", lambda f: True)):
        d = os.path.join(pdir, sub)
        try:
            if any(ok(f) and os.path.getmtime(os.path.join(d, f)) > when for f in os.listdir(d)):
                return True
        except OSError:
            pass
    return False


def _rerun_blocker(pdir, step):
    """Why re-running `step` would fail AFTER its board and audio were put
    away, or None. Checked before anything is archived (owner review,
    2026-11-17: the only recorded use of this route left Fog Land 46 Failed
    with no board)."""
    import generation_cache as _gc
    if step == "describe":
        return None
    if os.path.exists(os.path.join(pdir, "descriptions.json")) and _gc.described_source(pdir, dry_run=True) is None:
        return ("the panels on disk are not the ones its descriptions were made from, so this step would stop "
                "at the description check. Use 'describe the panels again' instead.")
    if step == "match":
        rec = _read_json(os.path.join(pdir, "voice.cache.json")) or {}
        outs = rec.get("outputs") if isinstance(rec, dict) else None
        audio = os.path.join(pdir, "audio")
        try:
            have = {f for f in os.listdir(audio) if f.startswith("beat_") and f.endswith(".mp3")}
        except OSError:
            have = set()
        if isinstance(outs, dict) and (have != set(outs) or any(
                _gc.file_digest(os.path.join(audio, n)) != h for n, h in outs.items())):
            return ("a line was edited, removed or re-recorded on this board, so the timeline cannot be rebuilt "
                    "from the saved voice. Use 'record the voice again' (it rebuilds the lines from the script; "
                    "edits made on the board are not kept).")
    return None


def _archive_sweep(now=None):
    """Archive published chapters; delete archived folders whose date passed."""
    import ingest
    out = {"archived": [], "deleted": []}
    active = get_active_project_id()
    for m in ingest.list_projects():
        pid = m.get("id")
        pdir = os.path.join(ingest.PROJECTS, pid or "")
        if not pid or not os.path.isdir(pdir):
            continue
        st = _archive.read(pdir)
        if _cs.board_newer(pdir):
            # being worked on again (re-run / new version after posting):
            # never archive or delete it; bring it back if it was archived
            if st is not None:
                _archive.unarchive(pdir)
                _ev("archive", f"{_pretty(pid)}: back in the library — its board was rebuilt after the posted video")
            continue
        if st is None and _archive.is_published(load_publishes(pdir)):
            _archive.archive(pdir, "published", now)
            _autopilot.audit("project_archived", project=pid, reason="published")
            out["archived"].append(pid)
        elif st is not None and _archive.due(pdir, now) and pid != active:
            if _reworked_since(pdir, st.get("archived_at")):
                # a video made or a step re-run after it was put away (its board
                # may be only in _revisions after a failed re-run): not deleted
                _archive.unarchive(pdir)
                _ev("archive", f"{_pretty(pid)}: back in the library — it was worked on after being put away")
                continue
            ok, why, mb = _delete_one_project(pid, why="cleaned up after posting (archive)", to_bin=False)
            _autopilot.audit("archived_project_deleted" if ok else "archived_delete_skipped",
                             project=pid, detail=why, freed_mb=mb)
            if ok:
                out["deleted"].append(pid)
    return out


def _targets_of(x):
    """The channels one queued video posts to (its own setting, else Settings')."""
    try:
        pdir = project_dir_for(x["project"])
    except HTTPException:
        return []
    return list(({**publish_defaults(pdir), **(load_publish(pdir).get(x["name"]) or {})}).get("targets") or [])


def _close_stale_failures():
    """A failed post whose chapter was re-rendered since is closed (owner,
    2026-10-07: 'I re-rendered — why is it in Errors AND Needs review?')."""
    import ingest as _i

    def newest(project):
        try:
            return _cs._latest_export(project_dir_for(project))
        except HTTPException:
            return None
    try:
        return _pq.drop_stale_failures(_i.PROJECTS, newest)
    except Exception:
        return 0


def _local_post_blockers(project, name):
    """The publish checks that need no network: the file exists, it is
    approved, the cut hasn't changed since, the metadata passes. (The full
    publish_eligibility also asks Upload-Post about the channel.)"""
    try:
        pdir = project_dir_for(project)
    except HTTPException:
        return ["the chapter folder is gone"]
    out = []
    if not _export_stat(pdir, name) and not _queued_in_drive(pdir, name):
        return ["the video file no longer exists"]
    rv = review_state(pdir, name)
    if rv["status"] != "approved":
        out.append("not approved in Review")
    if rv["superseded"]:
        out.append("the board changed after you approved it — watch and approve the new render")
    md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
    out += validate_publish(md, pdir, name)
    out += _media_readiness_blockers(pdir, name)
    return out


SCHEDULE_MAX_TRIES = 10


def _reconcile_posting():
    """Like Scrapper's reconcile_posting: every queued item that's "posting"
    asks Upload-Post whether YouTube finished, so a finished upload stops
    showing "uploading now…" (owner, 2026-10-07: Murim Psychopath ch.45 was
    live on YouTube but showed uploading for a day — nothing ever asked)."""
    import ingest as _i
    n = 0
    for it in list(_pq.load(_i.PROJECTS)["items"]):
        if it["status"] != "posting":
            continue
        try:
            os_publish_status(it["project"], it["name"])
            n += 1
        except Exception as e:  # noqa — one bad record never stops the rest
            print(f"[reconcile] {it['project']}: {str(e)[:160]}", flush=True)
    if n:
        _pq.sync(_i.PROJECTS, _pub_status)
    return n


def _schedule_post_pass(now=None):
    """Posting schedule (step 5): one post per due time slot, through the same
    checked publish job as Post now. Off unless switched on.

    Owner, 2026-10-07 ("11, 3 and 9 … none have gone out — look at Scrapper"):
    a video that can't post no longer costs the slot. It is marked with the
    reason (Posting schedule → Errors, and Needs you) and the SAME slot goes to
    the next queued video that can post, like Scrapper's queue, where one bad
    item never blocks the day."""
    import ingest as _i
    try:
        _reconcile_posting()
    except Exception:
        pass
    sched = _studio.load().get("schedule") or {}
    if not sched.get("enabled"):
        return None
    _pq.sync(_i.PROJECTS, _pub_status)
    # Owner, 2026-11-07: the Posting Review sheet gates every post (sheet_gate.py)
    try:
        pins = _gate_for_schedule(now or time.time())
    except Exception as e:
        if time.time() - _SG_CACHE["warned"] > 3600:
            _SG_CACHE["warned"] = time.time()
            _ev("publish", "posting gate: the Posting Review sheet can't be read — nothing posts until it can "
                           f"({_SG_CACHE.get('err') or str(e)[:200]})", "error")
        return {"action": "wait", "why": "the Posting Review sheet can't be read"}
    refused = []
    dec = None
    for _try in range(SCHEDULE_MAX_TRIES):
        dec = _pq.decide(sched, _pq.load(_i.PROJECTS), now or time.time(), _targets_of, pins=pins)
        if dec["action"] == "missed":
            # owner rule 2026-11-07: no catch-up bursts; the slot is recorded as
            # missed and the next video takes the next free top-of-hour slot
            _pq.slot_done(_i.PROJECTS, dec["day"], dec["slot"], "missed: " + dec["why"])
            _ev("publish", f"schedule {dec['slot']}: missed — {dec['why']}", "warn")
            continue
        if dec["action"] == "skip":
            why = dec["why"] + (f" (could not post: {', '.join(refused)})" if refused else "")
            _pq.slot_done(_i.PROJECTS, dec["day"], dec["slot"], "skipped: " + why)
            _ev("publish", f"schedule {dec['slot']}: nothing posted — {why}", "warn")
            break
        if dec["action"] != "post":
            break
        it = dec["item"]
        try:
            _restore_for_post(it["project"], it["name"])
            blockers = _local_post_blockers(it["project"], it["name"])
            if blockers:
                raise HTTPException(409, "; ".join(blockers))
            # owner 2026-12-15: the automatic checks replace the Posting Review sheet; run them
            # here too so a refused video gives its slot to the next one (the upload job re-checks)
            _pd = project_dir_for(it["project"])
            _md = {**publish_defaults(_pd), **(load_publish(_pd).get(it["name"]) or {})}
            why_not = _channel_guard(_pd, list(_md.get("targets") or [])) or _posting_checks(_pd, it["name"], _md)
            if why_not:
                import posting_checks as _pcm
                if _pcm.is_transient(why_not):    # not the video's fault: it stays queued, next pass retries
                    _ev("publish", f"schedule {dec['slot']}: {_pretty(it['project'])} waits — {why_not}", "warn")
                    break
                raise HTTPException(409, why_not)
            r = studio_queue_post(StudioItemIn(id=it["id"]), publish_at=dec.get("publish_at"))
            _pq.mark(_i.PROJECTS, it["id"], posted_day=dec["day"], publish_at=dec.get("publish_at"))
            _res = (f"uploading {it['project']} to go live at {dec['slot']} ({r.get('privacy')})"
                    + (f" after skipping {', '.join(refused)}" if refused else ""))
            if pins is None:             # gate off: the slot stays open for the other channels
                for _t in _targets_of(it) or ["?"]:
                    _pq.slot_done(_i.PROJECTS, dec["day"], f"{dec['slot']}|{_t}", _res)
            else:
                _pq.slot_done(_i.PROJECTS, dec["day"], dec["slot"], _res)
            _ev("publish", f"schedule {dec['slot']}: uploading {_pretty(it['project'])} ahead — "
                           f"YouTube publishes it at {dec['slot']}:00", "ok")
            try:
                note = _ab_test_note(project_dir_for(it["project"]), it["name"])
                if note:
                    _ev("publish", f"{_pretty(it['project'])}: {note}", "warn")
            except Exception:  # noqa — a reminder must never stop a post
                pass
            break
        except HTTPException as e:
            _pq.mark(_i.PROJECTS, it["id"], status="failed", error=str(e.detail)[:300])
            refused.append(_pretty(it["project"]))
            _ev("publish", f"schedule {dec['slot']}: {_pretty(it['project'])} can't post — {e.detail} "
                           "(moved to Errors and Needs you; trying the next video)", "error")
    return dec


def _check_new_sources():
    """A source added by any route is read within 10 minutes, not at the next
    6-hourly autopilot refresh (free: one series page each)."""
    import watchlist as _wl
    done = 0
    for sx in _wl.load(_wl_root())["series"]:
        for m in sx.get("mirrors") or []:
            if m.get("last_checked") is None and m.get("support") == "supported":
                mm = _wl.refresh_mirror(_wl_root(), sx["id"], m["series_key"])
                _ev("tracker", f"{sx['title']}: new source checked — " + (
                    f"{mm.get('chapter_count')} chapters, latest ch.{mm.get('latest')}" if mm.get("status") == "ok"
                    else f"could not read it: {mm.get('error')}"), "ok" if mm.get("status") == "ok" else "warn")
                done += 1
    return done


def _demand_series():
    return [{"id": x["id"], "title": x["title"], "aliases": x.get("aliases") or [], "tier": x.get("tier")}
            for x in _wl_view()["series"]]


def _demand_pass():
    """Weekly YouTube demand check (step 6). Free (quota only); suggestions only."""
    import demand_research as _dr
    import yt_api
    if not yt_api.configured() or not _dr.due(_ingest_mod.PROJECTS) or _dr.STATUS.get("running"):
        return None
    out = _dr.run(_ingest_mod.PROJECTS, _demand_series(), yt_api.Client())
    sug = [k for k, v in out["series"].items() if v.get("differs")]
    _ev("research", f"demand research done: {len(out['series'])} series, {len(sug)} tier suggestion(s), "
                    f"{out.get('quota_used')} YouTube quota units", "ok")
    return out


MERGED_KEEP_HOURS = float(os.environ.get("MERGED_KEEP_HOURS", "1"))   # 6 until 2026-12-04, 24 until 2026-11-23 (disk)


APPROVED_ARCHIVE_MIN = float(os.environ.get("APPROVED_ARCHIVE_MIN", "30"))


def _queued_in_drive(pdir, name):
    """True when Drive holds this video (an approved one waiting to post is
    kept there, owner 2026-12-04; _restore_for_post fetches it at its slot).
    Owner, 2026-12-21: Ready to post showed those as "the video file is gone"
    with no title or channel."""
    import chapter_status as _chst
    return bool(name) and _chst._drive_video(pdir) == os.path.basename(name)


def _restore_for_post(project, name):
    """An approved video waits in Drive (owner, 2026-12-04); bring it back just
    for its upload. Raises HTTPException(409) when it can't be fetched."""
    pdir = project_dir_for(project)
    if os.path.isfile(os.path.join(pdir, "exports", os.path.basename(name))):
        return
    try:
        _restore_from_drive(pdir, os.path.basename(name))
    except Exception as e:  # noqa — the caller turns this into a refused post
        raise HTTPException(409, f"the video is not on the server and couldn't be fetched back from Drive: {str(e)[:160]}")
    _ev("drive", f"{_pretty(project)}: {name} fetched back from Drive for its upload", "ok")


def _inside_a_merge(rv, now=None):
    """Owner, 2026-11-05: a chapter's video that is inside a merged video has
    done its job here — after MERGED_KEEP_HOURS it lives in Drive only (a
    rebuild or an Unmerge fetches it back)."""
    if not isinstance(rv, dict) or rv.get("status") != "merged" or not rv.get("merged_into"):
        return False
    return (now or time.time()) - float(rv.get("merged_at") or 0) > MERGED_KEEP_HOURS * 3600


def _drive_archive_pass(limit=3):
    """Owner, 2026-11-01 (approved retention): Drive is the video archive.
    A POSTED video is copied to Drive if it is not there yet, and its copy
    here is deleted only once Drive holds the same bytes (size + MD5).
    Owner, 2026-12-04 ("once approved, videos should be saved to drive and
    space should be freed up"): an APPROVED video waiting in the posting queue
    goes the same way; the poster fetches it back for its upload
    (_restore_for_post). Unapproved or posting videos are never touched, nor
    a queued file touched in the last APPROVED_ARCHIVE_MIN minutes (it may
    have just been fetched back to post). Bounded per pass."""
    import ingest as _i
    if not _drive.configured():
        return 0
    keep = _pq.protected(_i.PROJECTS)
    queued = {(x["project"], x["name"]) for x in _pq.load(_i.PROJECTS)["items"] if x.get("status") == "queued"}
    done = 0
    for pid, d in _all_export_dirs():
        if done >= limit:
            break
        pdir = os.path.dirname(d)
        pubs = load_publishes(pdir)
        revs = _read_json(os.path.join(pdir, "reviews.json")) or {}
        for f in sorted(os.listdir(d)):
            if not f.endswith(".mp4"):
                continue
            waiting = ((pid, f) in queued and (revs.get(f) or {}).get("status") == "approved"
                       and time.time() - os.path.getmtime(os.path.join(d, f)) > APPROVED_ARCHIVE_MIN * 60)
            if (pid, f) in keep and not waiting:
                continue
            posted = any(r.get("status") == "published" for r in (pubs.get(f) or {}).get("results") or [])
            if not (posted or waiting or _inside_a_merge(revs.get(f))):
                continue
            if not _drive.verify(pdir, f):     # older copies are checked, not re-sent
                done += 1
                if not _drive_copy(pdir, f):
                    continue
            if _drive.verify(pdir, f):
                mb = round(os.path.getsize(os.path.join(d, f)) / 1e6)
                os.remove(os.path.join(d, f))
                _ev("drive", f"{_pretty(pid)}: {'posted' if posted else 'approved' if waiting else 'merged'} video {f} is safe in Drive "
                             f"(checksum matched) — removed from Railway, {mb} MB freed", "ok")
            if done >= limit:
                break
    return done


# ---- Railway holds only the chapters being worked on (owner, 2026-12-06) -----
# A finished chapter's pages/, crops/, audio/ (and any chapter's _revisions/)
# go to Drive as one zip per folder and are deleted here once Drive's copy
# matches (work_offload.py). Whatever needs them again fetches them back first:
# a render, a board edit, opening the chapter, a merge thumbnail.
# WORK_OFFLOAD=0 switches the sending off; fetching back always works.
import work_offload as _wo
WORK_OFFLOAD = os.environ.get("WORK_OFFLOAD", "1") != "0"
WORK_OFFLOAD_SECONDS = int(os.environ.get("WORK_OFFLOAD_SECONDS", "300"))
WORK_OFFLOAD_PASS_GB = float(os.environ.get("WORK_OFFLOAD_PASS_GB", "6"))   # sent per pass, at most
WORK_KINDS = ("pages", "crops", "audio")         # what a render / edit / thumbnail reads
# A chapter that is not finished but untouched this many days goes too (owner,
# 2026-12-18: hand-prepared chapters waiting to be written filled the volume).
# It comes back when anything opens, writes, makes or renders it. 0 = off.
WORK_IDLE_DAYS = float(os.environ.get("WORK_IDLE_DAYS", "7"))
_OFFLOAD = {"last": None, "running": False, "last_error": None}
_OFFLOAD_LOCK = threading.Lock()


def _drive_place(pdir):
    """(series folder, chapter label) in Drive — the same folder _drive_copy uses."""
    import ingest as _ingd
    lab = _project_label(pdir)
    pmeta = _cs.project_meta(pdir)
    sid = (pmeta.get("series_id") or "").strip()
    named = _ingd.to_title_case(_ingd.clean_series_slug(sid)) if sid else (lab["series"] or "")
    chapter = lab["chapter"]
    if not named or not chapter:
        # a chapter prepared for writing by hand has no project.json yet: its
        # folder name says what it is ("<series slug>_<n>")
        base = os.path.basename(os.path.abspath(pdir))
        slug, _, num = base.rpartition("_")
        if slug and num:
            named = named or _ingd.to_title_case(_ingd.clean_series_slug(slug))
            chapter = chapter or num
    return _cs.clean_title(named, pmeta.get("url")), chapter


def _work_busy_projects():
    """Chapters with a job queued, running or paused: never sent away mid-work."""
    live = ("queued", "running", "paused")
    out = {j.get("project") for j in list(JOBS.values()) if j.get("status") in live}
    out |= {j.get("project") for j in list(INGEST.values()) if j.get("status") in live}
    try:
        out |= {i.get("project") for i in _rq.load(_ingest_mod.PROJECTS)["items"]
                if i.get("status") in ("waiting", "rendering", "queued")}
    except Exception:  # noqa
        pass
    out.discard(None)
    return out


def _work_offload_plan():
    """[{project, why, kinds: {kind: bytes}}] — what a pass would send. Changes nothing."""
    import ingest as _i
    import retention as _ret
    import qa_project_policy as policy
    queued = set(tuple(x) for x in _retention_queued())
    projects = _ret.survey(_i.PROJECTS, queued)
    held = _ret._held_merges(projects, queued)
    busy = _work_busy_projects()
    active = get_active_project_id()
    try:                                     # a writer holding a chapter is working on it
        import hand_made as _hmc
        claimed = set(_hmc.claims(_i.PROJECTS))
    except Exception:  # noqa
        claimed = set()
    now = time.time()
    out = []
    for pid, p in projects.items():
        if pid in busy or pid == active or policy.restricted(p["dir"]):
            continue
        why = _wo.chapter_is_done(p, held)
        if not why and not p["range"] and WORK_IDLE_DAYS > 0 and pid not in claimed:
            idle = _wo.idle_days(p["dir"], now)
            if idle is not None and idle >= WORK_IDLE_DAYS:
                why = f"not finished, untouched {int(idle)} days"
        kinds = WORK_KINDS + ("_revisions",) if why else ("_revisions",)
        cands = {k: b for k, b in _wo.candidates(p["dir"]).items() if k in kinds}
        if cands:
            out.append({"project": pid, "why": why or "older versions only", "kinds": cands})
    out.sort(key=lambda x: -sum(x["kinds"].values()))
    return out


def _work_offload_pass(max_gb=None):
    """Send finished chapters' work folders to Drive, largest first, up to
    max_gb per pass. Each folder is deleted here only after Drive's copy
    matches (size + MD5)."""
    if not (_drive.configured() and WORK_OFFLOAD):
        return None
    if not _OFFLOAD_LOCK.acquire(blocking=False):
        return None                                  # a pass is already running
    _OFFLOAD["running"] = True
    budget = (WORK_OFFLOAD_PASS_GB if max_gb is None else float(max_gb)) * 1e9
    summary = {"at": time.time(), "chapters": 0, "freed_bytes": 0, "sent_bytes": 0, "errors": []}
    try:
        for item in _work_offload_plan():
            if summary["sent_bytes"] >= budget:
                break
            pid = item["project"]
            pdir = project_dir_for(pid)
            if pid in _work_busy_projects() or pid == get_active_project_id():
                continue                               # work started on it meanwhile
            series, chapter = _drive_place(pdir)
            res = _wo.offload(pdir, series, chapter, kinds=list(item["kinds"]))
            freed = sum(r.get("freed", 0) for r in res.values())
            errs = {k: r["error"] for k, r in res.items() if r.get("error")}
            summary["sent_bytes"] += sum(item["kinds"][k] for k, r in res.items() if r.get("sent"))
            summary["freed_bytes"] += freed
            if freed:
                summary["chapters"] += 1
                _ev("drive", f"{_pretty(pid)}: {', '.join(k for k in res if not res[k].get('error'))} safe in Drive "
                             f"(checksum matched) — removed from Railway, {round(freed / 1e6)} MB freed "
                             f"({item['why']})", "ok")
            for k, e in errs.items():
                summary["errors"].append(f"{pid}/{k}: {e}")
                _ev("drive", f"{_pretty(pid)}: {k} not sent to Drive — {e} (kept on Railway)", "warn")
        return summary
    except Exception as e:  # noqa
        _OFFLOAD["last_error"] = str(e)[:300]
        raise
    finally:
        summary["ended_at"] = time.time()
        _OFFLOAD["last"] = summary
        _OFFLOAD["running"] = False
        _OFFLOAD_LOCK.release()


def _work_offload_loop():
    time.sleep(120)                                  # let the server finish booting
    while True:
        try:
            _work_offload_pass()
        except Exception as e:  # noqa
            print(f"[offload] pass failed: {e}", flush=True)
        time.sleep(WORK_OFFLOAD_SECONDS)


def _ensure_work_local(pdir, kinds=WORK_KINDS, why=""):
    """Fetch back this chapter's folders that are in Drive only. Raises
    work_offload.OffloadError when Drive can't give them back."""
    if not any(k in kinds for k in _wo.offloaded(pdir)):
        return []
    done = _wo.ensure_local(pdir, kinds)
    if done:
        _ev("drive", f"{_pretty(os.path.basename(pdir.rstrip('/')))}: {', '.join(done)} fetched back from Drive{why}", "ok")
    return done


def _ensure_work_quiet(pdir, kinds=WORK_KINDS, why=""):
    """Same, for callers that carry on without the files (thumbnails, page views)."""
    try:
        return _ensure_work_local(pdir, kinds, why)
    except Exception as e:  # noqa
        _ev("drive", f"{_pretty(os.path.basename(pdir.rstrip('/')))}: could not fetch work files back from Drive — "
                     f"{str(e)[:200]}", "error")
        return []


def _ensure_work_later(pdir, why=""):
    if _wo.offloaded(pdir):
        threading.Thread(target=_ensure_work_quiet, args=(pdir, WORK_KINDS, why), daemon=True).start()


def _thumb_fetch(pdir, kind):
    _ensure_work_quiet(pdir, (kind,), " for a thumbnail")


try:
    import thumbnail_studio as _ts_wo
    _ts_wo.WORK_FETCH = _thumb_fetch
except Exception as _e:  # noqa
    print(f"[offload] thumbnail fetch hook not set: {_e}", flush=True)


@app.get("/api/storage/offload")
def api_storage_offload(detail: int = 0):
    """What lives in Drive only, what the next pass would send, the last pass."""
    import ingest as _i
    in_drive = {"chapters": 0, "bytes": 0, "kinds": {}}
    for pid in os.listdir(_i.PROJECTS) if os.path.isdir(_i.PROJECTS) else []:
        rec = _wo.record(os.path.join(_i.PROJECTS, pid)) if not pid.startswith("_") else {}
        off = [k for k, v in rec.items() if isinstance(v, dict) and v.get("local") is False]
        if off:
            in_drive["chapters"] += 1
            for k in off:
                in_drive["bytes"] += int(rec[k].get("bytes") or 0)
                in_drive["kinds"][k] = in_drive["kinds"].get(k, 0) + int(rec[k].get("bytes") or 0)
    plan = _work_offload_plan()
    out = {"enabled": WORK_OFFLOAD, "drive_configured": _drive.configured(), "every_seconds": WORK_OFFLOAD_SECONDS,
           "pass_gb": WORK_OFFLOAD_PASS_GB, "idle_days": WORK_IDLE_DAYS, "running": _OFFLOAD["running"], "last": _OFFLOAD["last"],
           "last_error": _OFFLOAD["last_error"], "in_drive_only": in_drive,
           "next": {"chapters": len(plan), "bytes": sum(sum(x["kinds"].values()) for x in plan)},
           "undo": "POST /api/storage/offload/restore {project} fetches a chapter's folders back; "
                   "WORK_OFFLOAD=0 stops sending"}
    if detail:
        out["plan"] = plan
    return out


class OffloadRunIn(BaseModel):
    max_gb: float | None = None


@app.post("/api/storage/offload/run")
def api_storage_offload_run(body: OffloadRunIn):
    """Start one pass now (in the background); watch GET /api/storage/offload."""
    if not _drive.configured():
        raise HTTPException(409, "Drive is not connected")
    if _OFFLOAD["running"]:
        return {"ok": True, "started": False, "detail": "a pass is already running"}
    mx = None if body.max_gb is None else max(0.1, min(float(body.max_gb), 60.0))
    threading.Thread(target=lambda: _work_offload_pass(mx), daemon=True).start()
    return {"ok": True, "started": True}


class OffloadRestoreIn(BaseModel):
    project: str
    kinds: list[str] | None = None


@app.post("/api/storage/offload/restore")
def api_storage_offload_restore(body: OffloadRestoreIn):
    """Fetch a chapter's folders back from Drive now."""
    pdir = project_dir_for(body.project)
    kinds = [k for k in (body.kinds or list(_wo.KINDS)) if k in _wo.KINDS]
    try:
        done = _ensure_work_local(pdir, tuple(kinds), " (asked for)")
    except _wo.OffloadError as e:
        raise HTTPException(502, str(e))
    return {"ok": True, "restored": done, "still_in_drive_only": _wo.offloaded(pdir)}


def _scheduler_pass():
    _SCHED["last_run"] = time.time()
    for name, fn in (("budget", _resume_budget_paused), ("archive", _archive_sweep),
                     ("auto approve", _auto_approve_pass),
                     ("posting", _schedule_post_pass), ("daily summary", _daily_summary_pass),
                     ("demand", _demand_pass),
                     ("new sources", _check_new_sources), ("publish prep", _publish_prep_pass),
                     ("drive archive", _drive_archive_pass),
                     ("auto append", _auto_append_pass),
                     ("auto release", _auto_release_pass),
                     ("new-chapter check", _monitor_watchdog),
                     ("autopilot", lambda: _autopilot.tick(_ingest_mod.PROJECTS, _ap_deps())),
                     ("backup", lambda: __import__("backup").maybe_run_nightly_backup())):
        try:
            fn()
        except Exception as e:  # noqa — one failing part must not stop the rest
            _SCHED["last_error"] = f"{name}: {e}"
            print(f"[scheduler] {name} failed: {e}", flush=True)
            _ev("scheduler", f"{name} step failed: {e}", "error")


def _scheduler_loop():
    time.sleep(60)                       # let the server finish booting
    while True:
        _scheduler_pass()
        time.sleep(_autopilot.TICK_SECONDS)


# ---- new-chapter monitor (chapter_monitor.py) -------------------------------
# Owner, 2026-11-18: "a monitor for new chapters that runs constantly and is
# consistent". Its own thread and clock; the scheduler above only checks that
# it is still alive (_monitor_watchdog).
import chapter_monitor as _monitor


def _monitor_root():
    return _ingest_mod.PROJECTS


def _monitor_series():
    return _wl_view()["series"]


def _monitor_refresh(series_id):
    import watchlist as _wl
    m = _wl.refresh_series(_wl_root(), series_id)
    # autopilot's own 6-hourly read of every source is not needed on top of this
    _autopilot.runtime["last_refresh"] = time.time()
    return m


def _monitor_say(kind, text, level="info"):
    _ev(kind, text, level)


def _monitor_watchdog(first_wait=0.0):
    if _monitor.ensure_running(_monitor_root, _monitor_series, _monitor_refresh, _monitor_say,
                               first_wait=first_wait):
        _ev("tracker", "the new-chapter check had stopped; it was started again", "warn")


def _monitor_made(series_id, chapter):
    return bool((_made_registry().get(series_id) or {}).get(_autopilot.norm_chapter(chapter)))


class MonitorIn(BaseModel):
    enabled: bool | None = None
    every_minutes: int | None = None


@app.get("/api/monitor")
def api_monitor():
    """The new-chapter check: on or off, when it last ran, when it runs next,
    which series could not be read, and the chapters it found."""
    return _monitor.status(_monitor_root(), made=_monitor_made)


@app.post("/api/monitor")
def api_monitor_set(body: MonitorIn):
    try:
        s = _monitor.update_settings(_monitor_root(), body.enabled, body.every_minutes)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _ev("settings", "New-chapter check " + (f"on, every {s['every_minutes']} minutes" if s["enabled"] else "switched off"))
    return {"ok": True, **_monitor.status(_monitor_root(), made=_monitor_made)}


@app.post("/api/monitor/run")
def api_monitor_run():
    """Check every series now (free). One pass at a time."""
    if _monitor.runtime["running"]:
        return {"ok": True, "started": False, "running": True}
    threading.Thread(target=_monitor.run_pass, args=(_monitor_root(), _monitor_series, _monitor_refresh),
                     kwargs={"say": _monitor_say}, daemon=True).start()
    return {"ok": True, "started": True}


def _heal_project_folders():
    import ingest as _i
    root = _i.PROJECTS
    if not os.path.isdir(root):
        return
    for pid in list(os.listdir(root)):
        old_dir = os.path.join(root, pid)
        if not os.path.isdir(old_dir):
            continue
        if pid.startswith("en_") and ("-chapter-" in pid or "cultivation" in pid or "regressor" in pid):
            pj = os.path.join(old_dir, "project.json")
            if os.path.exists(pj):
                try:
                    data = json.load(open(pj))
                    url = data.get("url") or ""
                    s, c = _i.parse_series_chapter(url)
                    if s and s != "en" and c:
                        new_pid = f"{_i.clean_series_slug(s)}_{c}"
                        new_dir = os.path.join(root, new_pid)
                        if not os.path.exists(new_dir):
                            os.rename(old_dir, new_dir)
                            data["id"] = new_pid
                            data["series"] = _i.to_title_case(_i.clean_series_slug(s))
                            data["chapter"] = str(c)
                            for k in ("crops", "audio", "descriptions"):
                                if data.get(k) and old_dir in str(data[k]):
                                    data[k] = str(data[k]).replace(old_dir, new_dir)
                            with open(os.path.join(new_dir, "project.json"), "w", encoding="utf-8") as f:
                                json.dump(data, f, indent=2)
                            _ensure_project_cover(new_dir)
                            print(f"[heal_project_folders] Migrated {pid} -> {new_pid}", flush=True)
                except Exception as e:
                    print(f"[heal_project_folders] Error healing {pid}: {e}", flush=True)

    for bad_key in ("en", "En"):
        bad_style = os.path.join(_yt_root(), "_thumbstyles", f"{bad_key}.json")
        if os.path.exists(bad_style):
            try:
                os.remove(bad_style)
            except OSError:
                pass
        bad_pack = os.path.join(_yt_root(), "_series_packs", f"{bad_key}.json")
        if os.path.exists(bad_pack):
            try:
                os.remove(bad_pack)
            except OSError:
                pass

    # Heal metadata, auto-trim tags to 500 chars, and heal range titles
    for pid in list(os.listdir(root)):
        pdir = os.path.join(root, pid)
        if not os.path.isdir(pdir) or pid.startswith("_"):
            continue
        try:
            pj_path = os.path.join(pdir, "project.json")
            meta = {}
            if os.path.exists(pj_path):
                with open(pj_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            store = load_publish(pdir)
            changed = False
            for k, item in store.items():
                if not isinstance(item, dict):
                    continue
                tags = item.get("tags")
                if isinstance(tags, list):
                    trimmed = _trim_tags_to_limit(tags, YT_TAGS_CHARS_MAX)
                    if len(trimmed) != len(tags):
                        item["tags"] = trimmed
                        changed = True
                if meta.get("kind") == "range":
                    a, b = meta.get("chapters_start"), meta.get("chapters_end")
                    if isinstance(a, int) and isinstance(b, int):
                        title = item.get("title") or ""
                        import range_compile as _rc
                        if not _rc.has_range_format(title, a, b):
                            healed_t = re.sub(rf'\b(Chapter|Ch\.?)\s*{a}\b(?!\s*[-–—]\s*{b})', rf'\g<1> {a}-{b}', title, flags=re.I)
                            if healed_t != title:
                                item["title"] = healed_t[:YT_TITLE_MAX]
                                changed = True
            if changed:
                save_publish(pdir, store)
        except Exception as e:
            print(f"[heal_metadata] Error on {pid}: {e}", flush=True)


def _purge_silent_tts_cache():
    """2026-10-11 audit: voice failures used to cache 0.5 s of silence under a
    line's text, so that line stayed silent in every later render. Remove
    clips that short from the voice cache (a real line is longer); the line is
    simply voiced again next time it's needed."""
    n = 0
    try:
        for f in os.listdir(_TTS_CACHE_DIR):
            p = os.path.join(_TTS_CACHE_DIR, f)
            if not f.endswith(".mp3") or os.path.getsize(p) > 20000:
                continue
            try:
                d = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                                   "-of", "csv=p=0", p], text=True, timeout=10).strip() or 0)
            except Exception:
                continue
            if d <= 0.6:
                os.remove(p)
                n += 1
    except OSError:
        pass
    if n:
        print(f"[boot] removed {n} silent clip(s) from the voice cache", flush=True)
    return n


_CANON_CACHE = {"at": 0, "data": None}


def _canon_series(meta):
    """The tracker's series id for a chapter/merged video (by its source link),
    so every chapter of a series shares ONE thumbnail look (2026-10-12)."""
    import watchlist as _wl
    if time.time() - _CANON_CACHE["at"] > 60 or _CANON_CACHE["data"] is None:
        _CANON_CACHE.update(at=time.time(), data=_wl.load(_wl_root()))
    data = _CANON_CACHE["data"] or {}
    if not isinstance(data, dict) or not isinstance(data.get("series"), list):
        return None
    url = (meta or {}).get("url") or ""
    try:
        s_, _m = _wl.find_by_mirror(data, url) if url else (None, None)
        if not s_ and (meta or {}).get("series_id"):
            s_ = _wl.find(data, meta["series_id"])
    except Exception:
        return None
    return s_["id"] if s_ else None


def _adopt_thumbnail_looks():
    """Startup: fold every series' name-keyed looks into its one canonical look."""
    import ingest as _i
    import thumbnail_studio as tstudio
    pairs = []
    for pid in os.listdir(_i.PROJECTS):
        pj = os.path.join(_i.PROJECTS, pid, "project.json")
        if pid.startswith("_") or not os.path.exists(pj):
            continue
        meta = _read_json(pj) or {}
        pairs.append((tstudio.legacy_series_key(meta), tstudio.series_key(meta)))
    got = tstudio.adopt_legacy_styles(_yt_root(), pairs)
    if got:
        print(f"[boot] thumbnail looks unified for {len(got)} series", flush=True)


def _series_look(pdir):
    """The composition this series uses: its approved look, else the one most
    of its chapters already use (so a new chapter matches the last ones)."""
    import ingest as _i
    import thumbnail_studio as tstudio
    meta = _read_json(os.path.join(pdir, "project.json")) or {}
    key = tstudio.series_key(meta)
    st = tstudio.load_style(_yt_root(), key) or {}
    if st.get("approved") and st.get("composition"):
        return st["composition"]
    counts = {}
    for pid in os.listdir(_i.PROJECTS):
        d = os.path.join(_i.PROJECTS, pid)
        if pid.startswith("_") or d.rstrip("/") == pdir.rstrip("/") or not os.path.isdir(d):
            continue
        m = _read_json(os.path.join(d, "project.json")) or {}
        if not m or tstudio.series_key(m) != key:
            continue
        for r in (tstudio.load_concepts(d) or {}).values():
            c = (r.get("chosen") or {}).get("composition") if isinstance(r, dict) else None
            if c:
                counts[c] = counts.get(c, 0) + 1
    return max(counts, key=counts.get) if counts else None


@app.on_event("startup")
def _start_background_work():
    try:
        # paid calls cut off by the restart: their holds become "uncertain"
        # spend (they may have been billed) instead of quietly expiring
        left = usage.recover()
        if left["calls"]:
            _ev("spend", f"{left['calls']} paid call(s) were running when the server restarted; "
                         f"${left['uncertain_usd']:.4f} is counted as uncertain spend", "warn")
    except Exception as e:
        print(f"[startup] spend recovery failed: {e}", flush=True)
    try:
        import thumbnail_studio as _ts_boot
        _ts_boot.CANON = _canon_series        # one thumbnail look per tracker series
        _adopt_thumbnail_looks()
    except Exception as e:
        print(f"[boot] thumbnail look unification failed: {e}", flush=True)
    try:
        _purge_silent_tts_cache()
    except Exception as e:
        print(f"[boot] voice cache sweep failed: {e}", flush=True)
    try:
        _heal_project_folders()
    except Exception as e:
        print(f"[boot] project folder healing failed: {e}", flush=True)
    try:
        import db as _db_mod
        _db_mod.init_db()
    except Exception as e:
        print(f"[boot] db init failed: {e}", flush=True)

    try:
        import resume as _resume_mod
        _resume_mod.recover_interrupted()
    except Exception as e:
        print(f"[boot] resumable recovery failed: {e}", flush=True)

    try:
        import cleanup as _cleanup_mod
        _cleanup_mod.startup_cleanup()
    except Exception as e:
        print(f"[boot] startup cleanup failed: {e}", flush=True)

    try:
        # Railway bills the file cache renders leave behind (see cache_release.py).
        import cache_release as _cr
        _cr.start([_ingest_mod.PROJECTS, WORK, "/app/data"], _work_running)
    except Exception as e:
        print(f"[boot] cache release failed to start: {e}", flush=True)

    # Env switch so a local/dev server never spends money by itself.
    if os.environ.get("AUTOPILOT_SCHEDULER", "1") == "0" or _SCHED["started"]:
        return
    _SCHED["started"] = True
    try:
        _resume_interrupted()
    except Exception as e:  # noqa
        print(f"[boot] resume failed: {e}", flush=True)
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    if os.environ.get("STORAGE_GUARD", "1") != "0":
        threading.Thread(target=_storage_guard_loop, daemon=True).start()   # owner, 2026-11-19: disk full
    threading.Thread(target=_work_offload_loop, daemon=True).start()        # owner, 2026-12-06: Drive holds the rest
    try:
        _monitor_watchdog(first_wait=90.0)     # the new-chapter check, on its own clock
    except Exception as e:  # noqa
        print(f"[boot] new-chapter check failed to start: {e}", flush=True)
    try:
        if _rq.next_waiting(_ingest_mod.PROJECTS) or any(
                i["status"] == "rendering" for i in _rq.load(_ingest_mod.PROJECTS)["items"]):
            _rq_kick()                   # a queue left by a restart carries on
    except Exception as e:  # noqa
        print(f"[boot] render queue resume failed: {e}", flush=True)


@app.get("/api/autopilot")
def autopilot_status():
    st = _autopilot.status(_ingest_mod.PROJECTS, _ap_deps())
    st["scheduler"] = {"running": _SCHED["started"], "last_run": _SCHED["last_run"],
                       "last_error": _SCHED["last_error"]}
    st["waiting_jobs"] = {"budget_paused": len(_waiting_ingests("budget_paused")),
                          "interrupted": len(_waiting_ingests("interrupted"))}
    return st


class AutopilotSettingsIn(BaseModel):
    enabled: bool | None = None
    per_day: int | None = None
    budget_usd: float | None = None
    release_wait_hours: dict[str, float] | None = None   # {"asura": 24, "default": 2}
    engine: str | None = None                 # "gemini" (default) | "agent" (the writer, voice only paid)
    agent_fallback_hours: float | None = None   # 0 = never hand a waiting chapter to Gemini


@app.post("/api/autopilot/settings")
def autopilot_settings(body: AutopilotSettingsIn):
    try:
        before, after = _autopilot.update_settings(_ingest_mod.PROJECTS, body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))
    released = []
    if before.get("engine") == "agent" and after.get("engine") == "gemini":
        # back to the usual way: picks no writer took go to Gemini as usual
        released = _autopilot.release_writer(_ingest_mod.PROJECTS, keep=_hand_writer_busy())
    if after.get("enabled") and not before.get("enabled") and _SCHED["started"]:
        threading.Thread(target=_scheduler_pass, daemon=True).start()   # start now, not in 10 min
    out = {"ok": True, "before": before, "settings": after}
    if before.get("engine") != after.get("engine"):
        out["engine_note"] = (f"engine {before.get('engine')} → {after.get('engine')}; "
                              + (f"{len(released)} chapter(s) waiting for the writer go back to Gemini; "
                                 if released else "")
                              + "undo: " + ('POST /api/autopilot/settings {"engine": "agent"}'
                                            if after.get("engine") == "gemini" else _autopilot.SWITCH_BACK))
        out["released"] = released
    return out


class AutopilotSeriesIn(BaseModel):
    series_id: str
    action: str          # pause | resume | retry


@app.post("/api/autopilot/series")
def autopilot_series(body: AutopilotSeriesIn):
    try:
        return {"ok": True, **_autopilot.set_series(_ingest_mod.PROJECTS, body.series_id, body.action)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/autopilot/check")
def autopilot_check_now():
    """Re-read every series page now (free) and run one scheduler pass."""
    _autopilot.runtime["last_refresh"] = 0.0
    threading.Thread(target=_scheduler_pass, daemon=True).start()
    return {"ok": True, "note": "checking sources — the card updates within a minute"}


class SpendCapIn(BaseModel):
    usd: float | None = None      # None = back to the Railway value


@app.post("/api/spend/cap")
def spend_cap_set(body: SpendCapIn):
    """Change the site's daily spend limit (owner, 2026-10-05). Bounded by the
    Railway ceiling MAX_DAILY_SPEND_CEILING_USD; every paid call is still
    checked against it in usage.gate."""
    try:
        before, after = usage.set_daily_cap(body.usd)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _ev("settings", f"Daily spend limit {('$%g' % before)} → {('$%g' % after)}"
                    + (" (back to the Railway value)" if body.usd is None else ""), "warn" if after > before else "info")
    return {"ok": True, **_spend_cap_view()}


def _spend_cap_view():
    o = usage.cap_override()
    d = usage.daily_summary()
    today = d.get("date") == usage._today()
    return {"limits": [
                {"name": "AI calls", "used": int(d.get("gemini_calls") or 0) if today else 0,
                 "max": usage.MAX_DAILY_GEMINI_CALLS, "var": "MAX_DAILY_GEMINI_CALLS"},
                {"name": "Voice characters", "used": int(d.get("tts_chars") or 0) if today else 0,
                 "max": usage.MAX_DAILY_TTS_CHARS, "var": "MAX_DAILY_TTS_CHARS"}],
            "paused_by_limit": len(_paused_today()),
            "cap": usage.daily_cap(), "railway_default": usage.MAX_DAILY_SPEND_USD,
            "ceiling": max(usage.MAX_DAILY_SPEND_CEILING_USD, usage.MAX_DAILY_SPEND_USD),
            "set_in_app": bool(o), "set_at": (o or {}).get("set_at")}


class QueueBackIn(BaseModel):
    project: str
    name: str


@app.post("/api/studio/queue/back")
def queue_back_to_review(body: QueueBackIn):
    """Owner, 2026-10-05: take a scheduled or failed video off the posting
    queue and back to Home → Needs you ("Watch the video") for another look.
    Its notes, SEO and thumbnail are kept; approving again re-queues it."""
    import publish_queue as _pqb
    import ingest as _i
    pdir = project_dir_for(body.project)
    pid = os.path.basename(pdir.rstrip("/"))
    name = os.path.basename(body.name)
    if not name.endswith(".mp4"):
        raise HTTPException(404, "video not found")
    if not os.path.exists(os.path.join(pdir, "exports", name)):
        # 2026-12-21: an approved video waits in Drive (approved-video archiver); one
        # sent back for review must be watchable, so its file comes back first
        if not (_drive.configured() and _drive.verify(pdir, name)):
            raise HTTPException(404, "video not found")
        try:
            _restore_from_drive(pdir, name)
        except Exception as e:  # noqa
            raise HTTPException(409, f"the video is in Drive but couldn't be fetched back: {str(e)[:160]}")
        _ev("drive", f"{_pretty(pid)}: {name} fetched back from Drive for review", "ok")
    rows = [x for x in _pqb.load(_i.PROJECTS)["items"] if (x["project"], x["name"]) == (pid, name)]
    if any(x["status"] == "posting" for x in rows):
        raise HTTPException(409, "it's being posted right now — stop it from the jobs bar first")
    for x in rows:
        if x["status"] in ("queued", "failed"):
            _pqb.remove(_i.PROJECTS, x["id"])
    recs = load_reviews(pdir)
    rec = recs.get(name) or {"history": []}
    if rec.get("status") and rec["status"] != "review_pending":
        rec.setdefault("history", []).append({"status": rec["status"], "notes": rec.get("notes", ""),
                                              "at": rec.get("reviewed_at")})
    rec["status"] = "review_pending"
    rec["reviewed_at"] = time.time()
    recs[name] = rec
    save_reviews(pdir, recs)
    _ev("publish", f"{_pretty(pid)}: taken off the posting queue and back to Needs you for review")
    return {"ok": True, "review": review_state(pdir, name, rec)}


class PriorityIn(BaseModel):
    action: str                   # add | remove | top | clear | set
    series_id: str = ""
    chapters: list[str] = []
    order: list[dict] = []        # for "set": [{series_id, chapter}, ...]
    mode: str = "round_robin"     # for "mix": round_robin | by_series | random


@app.post("/api/autopilot/priority")
def autopilot_priority(body: PriorityIn):
    """The Make next list: chapters autopilot makes first, in this order
    (owner, 2026-10-05). Returns the list with each entry's state."""
    try:
        _autopilot.priority_edit(_ingest_mod.PROJECTS, body.action, body.series_id,
                                 body.chapters, body.order, body.mode)
    except ValueError as e:
        raise HTTPException(400, str(e))
    st = _autopilot.status(_ingest_mod.PROJECTS, _ap_deps())
    return {"ok": True, "priority": st["priority"], "next": st["next"], "waiting": st["waiting"],
            "enabled": st["enabled"], "can_undo": st["settings"].get("priority_prev") is not None}


class AutopilotRunIn(BaseModel):
    series_id: str
    chapter: str
    remake: bool = False      # a made chapter whose folder was removed


@app.post("/api/autopilot/run")
def autopilot_run_now(body: AutopilotRunIn):
    """Make one specific chapter now through autopilot (skips the daily
    chapter limit, never the budget or the site cap)."""
    try:
        return {"ok": True, **_autopilot.run_now(_ingest_mod.PROJECTS, _ap_deps(),
                                                 body.series_id, body.chapter,
                                                 remake=body.remake)}
    except ValueError as e:
        raise HTTPException(409, str(e))


# ================================================================ SERIES RESEARCH
# Story research (owner, 2026-10-04): a sourced Series Bible for every series.
import research_service as _research


def _run_research(job_id, ids):
    usage.set_job(job_id)          # research calls show under this job in Logs / Spend
    j = JOBS[job_id]
    j.update(status="running", stage="research", total=len(ids), done=0)
    _persist_job(job_id)
    done = []
    for sid in ids:
        if JOBS[job_id].get("control") == "stop":
            j.update(status="cancelled", error="stopped by you")
            break
        j["current"] = sid
        _persist_job(job_id)
        try:
            b = _research.build(sid)
            done.append(sid)
            _ev("research", f"{b.get('canonical_title', sid)}: {(_research.STATUS.get(sid) or {}).get('summary', 'done')}", "ok")
        except usage.UsageCapExceeded as e:
            j.update(status="error", error=f"spend cap reached: {e}")
            break
        except Exception as e:  # noqa — one series failing must not stop the rest
            j.setdefault("failed", []).append({"id": sid, "error": str(e)[:200]})
            _ev("research", f"{sid}: research failed: {str(e)[:160]}", "error")
        j["done"] += 1
        _persist_job(job_id)
    if j.get("status") == "running":
        j["status"] = "done"
    j.update(ended=time.time(), researched=done)
    _persist_job(job_id)


class ResearchIn(BaseModel):
    series_id: str = ""
    series_ids: list[str] = []
    missing_only: bool = True


@app.post("/api/series/research")
def series_research_start(body: ResearchIn):
    """Research one series, or every watchlist series (missing_only: those
    without a bible). One background job, one series at a time."""
    import watchlist as _wl
    if body.series_id or body.series_ids:
        ids = list(dict.fromkeys(([body.series_id] if body.series_id else []) + list(body.series_ids)))
    else:
        ids = []
        for s in _wl.load(_wl_root())["series"]:
            if not body.missing_only or _research.needs_research(s):
                ids.append(s["id"])
    if not ids:
        return {"ok": True, "job": None, "note": "every series already has a bible"}
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"type": "research", "status": "queued", "stage": "queued", "done": 0,
                    "total": len(ids), "error": None, "ts": time.time(),
                    "project": ids[0] if len(ids) == 1 else f"{len(ids)} series"}
    _persist_job(job_id)
    threading.Thread(target=_run_research, args=(job_id, ids), daemon=True).start()
    return {"ok": True, "job": job_id, "series": ids}


@app.get("/api/series/bible")
def series_bible_view(series_id: str):
    try:
        return _research.view(series_id)
    except ValueError as e:
        raise HTTPException(404, str(e))


class BibleIn(BaseModel):
    series_id: str
    bible: dict


@app.post("/api/series/bible")
def series_bible_save(body: BibleIn):
    if not isinstance(body.bible.get("characters", []), list):
        raise HTTPException(400, "characters must be a list")
    try:
        return {"ok": True, "bible": _research.save_owner_edit(body.series_id, body.bible)}
    except ValueError as e:
        raise HTTPException(404, str(e))


# ================================================================ SERIES BOARD
# One card per series (owner, 2026-10-04): the Release calendar and the
# Watchlist merged. "Not made yet" used to count every chapter since ch.1 and
# ignore the autopilot ledger; the board counts what is LEFT IN THE PLAN (from
# autopilot's start window, never-repeat ledger included) and shows the back
# catalogue separately. Chapter lists come per card, on open (the old view drew
# up to 360 chips per series up front).
def _made_by_series(view, st):
    import providers as _prov
    made = {}
    for sx in view:
        got = {str(c) for c in sx.get("ingested") or []}
        keys = {_prov.canonical_key(m.get("series_key", "")) for m in sx.get("mirrors") or []}
        for k, e in st["ledger"].items():
            if e.get("status") in _autopilot.MADE and (e.get("series_id") == sx["id"] or k.split("|")[0] in keys):
                got.add(str(e.get("chapter")))
        made[sx["id"]] = {_autopilot.norm_chapter(c.split(" ")[0]) for c in got if c}
    return made


@app.get("/api/series/board")
def series_board():
    deps = _ap_deps()
    view = deps["view"]()
    with _autopilot._lock:
        st = _autopilot.load(_ingest_mod.PROJECTS)
        rows = {r["series_id"]: r for r in _autopilot.candidates(
            st, view, deps["canon"], deps["live_projects"](), time.time())}
        _autopilot.save(_ingest_mod.PROJECTS, st)
    made = _made_by_series(view, st)
    out = []
    for sx in view:
        r = rows.get(sx["id"], {})
        best = next((m for m in sx.get("mirrors") or [] if m.get("series_key") == (sx.get("preferred_mirror") or sx.get("best_mirror"))),
                    (sx.get("mirrors") or [None])[0])
        chs = sorted({_autopilot.norm_chapter(c) for c in (best or {}).get("chapters") or []}, key=_autopilot.chap_key)
        start = r.get("start_from")
        mine = made.get(sx["id"], set())
        top = max((_autopilot.chap_key(c) for c in mine), default=None)
        earlier = [c for c in chs if start and _autopilot.chap_key(c) < _autopilot.chap_key(start) and c not in mine]
        latest = chs[-1] if chs else None
        rd = ((best or {}).get("release_dates") or {}).get(latest) if latest else None
        bible = None
        try:
            b = _research.existing_bible(sx)
            if b:
                bible = {"characters": len(b.get("characters") or []),
                         "researched_at": (b.get("research") or {}).get("at"),
                         "disputes": len((b.get("research") or {}).get("disputes") or []),
                         "suggested": len(b.get("suggested_characters") or [])}
        except Exception:
            pass
        out.append({
            "id": sx["id"], "title": sx["title"], "tier": sx.get("tier"), "tier_label": sx.get("tier_label"),
            "rank": sx.get("rank"), "source": (best or {}).get("label") or (best or {}).get("source"),
            "series_key": (best or {}).get("series_key"), "cover": bool((best or {}).get("cover")),
            "latest": latest, "latest_date": rd[0] if rd else None, "latest_approx": bool(rd and rd[1]),
            "made": sorted(mine, key=_autopilot.chap_key), "next": r.get("next"),
            "left_in_plan": r.get("remaining") or [], "plan_from": start,
            "earlier_not_planned": len(earlier),
            "new_since_made": [c for c in chs if top is not None and _autopilot.chap_key(c) > top],
            # owner, 2026-10-07: gaps INSIDE what was made (358 made, 361 made,
            # 359-360 not) — said plainly, not hidden in the back catalogue
            "skipped": [c for c in chs if mine and c not in mine
                        and min(_autopilot.chap_key(m) for m in mine) < _autopilot.chap_key(c) < top],
            "state": r.get("state"), "reason": r.get("reason"), "made_by_autopilot": r.get("made_by_autopilot", 0),
            "bible": bible, "checked": sx.get("checked"),
            "source_status": (best or {}).get("status"), "source_checked": (best or {}).get("last_checked"),
        })
    try:
        import demand_research as _dr
        dem = _dr.load(_ingest_mod.PROJECTS).get("series") or {}
    except Exception:
        dem = {}
    for row in out:
        dv = dem.get(row["id"])
        if dv:
            row["demand"] = {k: dv.get(k) for k in ("level", "median_vpd", "recaps", "recent", "suggested_tier", "at", "top")}
            row["demand"]["differs"] = bool(dv.get("suggested_tier") and dv["suggested_tier"] != row.get("tier"))
    return {"series": out, "autopilot": {"enabled": bool(st["settings"].get("enabled")),
                                         "paused": st["settings"].get("paused_series") or []}}


@app.get("/api/pipeline")
def pipeline_view(project: str = ""):
    """One chapter's pipeline strip (LongForm lesson, step 7)."""
    import pipeline_steps as _ps
    pdir = project_dir_for(project)
    meta = _read_json(os.path.join(pdir, "project.json"))
    return {"project": os.path.basename(pdir.rstrip("/")), "steps": _ps.status(pdir),
            "can_rerun": bool(meta.get("url")) and (meta.get("engine") or "gemini") == "gemini",
            "busy": _chapter_busy(pdir)}


def _chapter_busy(pdir):
    pid = os.path.basename(pdir.rstrip("/"))
    url = _read_json(os.path.join(pdir, "project.json")).get("url")
    import ingest as _ib
    for j in list(INGEST.values()):
        # same chapter = same project id; a saved version (-img, -v2) shares the
        # URL but is a different chapter (2026-10-04: it blocked the original)
        jp = _job_pid(j)
        if j.get("status") in ("queued", "running") and (jp == pid or (not jp and url and j.get("url") == url)):
            return "an ingest of this chapter is " + j["status"]
    for j in list(JOBS.values()):
        if j.get("status") in ("queued", "running") and j.get("project") == pid:
            return f"a {j.get('type') or 'render'} job of this chapter is {j['status']}"
    return None


# ============================================ render queue (owner, 2026-10-05)
import render_queue as _rq
_RQ = {"thread": None}
_RQ_LOCK = threading.Lock()
_RQ_POLL = 3.0


def _rq_job_alive(job_id):
    return bool(job_id) and (JOBS.get(job_id) or {}).get("status") in ("running", "queued", "paused", "pausing")


def _rq_kick():
    """Start the queue worker if it isn't running (idempotent)."""
    with _RQ_LOCK:
        t = _RQ["thread"]
        if t and t.is_alive():
            return
        _RQ["thread"] = threading.Thread(target=_rq_worker, daemon=True)
        _RQ["thread"].start()


def _rq_worker():
    """Render queued chapters one at a time, each in its own voice unless the
    owner chose a re-voice for it. Exits when the queue is empty."""
    root = _ingest_mod.PROJECTS
    _rq.recover(root, _rq_job_alive)
    while True:
        it = _rq.next_waiting(root)
        if not it:
            return
        if _render_lock():                    # a render started by hand: wait for it
            time.sleep(_RQ_POLL)
            continue
        name = _pretty(it["project"])
        try:
            # bound, not activated: the owner's open chapter stays theirs (2026-10-13)
            with _bind_project(os.path.join(root, it["project"])):
                r = storyboard_approve(ApproveIn(approved=True, keep_voice=it.get("keep_voice", True), force_start=True,
                                                         allow_posted=bool(it.get("allow_posted"))))
            job = r.get("job")
            if not job:
                raise RuntimeError(r.get("note") or "nothing to render")
        except Exception as e:  # noqa
            why = e.detail if isinstance(e, HTTPException) else str(e)
            _rq.update(root, it["id"], status="error", error=str(why)[:300], ended=time.time())
            _ev("render", f"Render queue: {name} couldn't start: {str(why)[:160]}", "error")
            continue
        _rq.update(root, it["id"], status="rendering", job=job, started=time.time(),
                   attempts=it.get("attempts", 0) + 1)
        _ev("render", f"Render queue: {name} started ({len(_rq.waiting(root))} waiting after it)")
        while _rq_job_alive(job):
            time.sleep(_RQ_POLL)
        j = JOBS.get(job) or {}
        ok = j.get("status") == "done"
        _rq.update(root, it["id"], status="done" if ok else "error", ended=time.time(),
                   error=None if ok else str(j.get("error") or j.get("status") or "the render stopped")[:300])


class RenderQueueIn(BaseModel):
    projects: list[str] = []
    keep_voice: bool = True       # the queue never re-voices unless asked
    allow_posted: bool = False    # also render chapters already in a posted video


class RenderQueueItemIn(BaseModel):
    id: str


def _rq_view(i):
    j = JOBS.get(i.get("job") or "") or {}
    return {**i, "name": _pretty(i["project"]),
            "progress": ({k: j.get(k) for k in ("status", "stage", "done", "total", "note", "ts")}
                         if i["status"] == "rendering" else None)}


@app.get("/api/render-queue")
def render_queue_list():
    root = _ingest_mod.PROJECTS
    items = _rq.load(root)["items"]
    if any(i["status"] == "waiting" for i in items):
        _rq_kick()
    return {"items": [_rq_view(i) for i in items]}


@app.get("/api/sources/fmhy")
def api_sources_fmhy():
    """Curated FMHY sources and unblocked scanlator mirrors."""
    import mangayomi as _myomi
    return {"sources": _myomi.get_fmhy_sources()}


@app.get("/api/sources/mangayomi")
def api_sources_mangayomi(refresh: bool = False):
    """Extension scrapers catalog from kodjodevf/mangayomi-extensions."""
    import mangayomi as _myomi
    exts = _myomi.fetch_mangayomi_extensions(refresh=refresh)
    return {"count": len(exts), "extensions": exts[:100]}


@app.post("/api/render-queue/add")
def render_queue_add(body: RenderQueueIn):
    """Queue chapters to render, in the order given. A chapter that isn't
    ready (no matched board yet, or busy) is skipped with the reason."""
    import ingest as _i
    import pipeline_steps as _ps
    added, skipped = [], []
    spans = None if body.allow_posted else _posted_spans()
    for pid in dict.fromkeys(p for p in body.projects if p):
        pdir = os.path.join(_i.PROJECTS, pid)
        why = None
        if "/" in pid or ".." in pid or not os.path.exists(os.path.join(pdir, "segments.json")):
            why = "not found"
        elif next((s for s in _ps.status(pdir) if s["key"] == "match"), {}).get("state") != "done":
            why = "its board isn't finished yet"
        elif spans is not None and _posted_cover(pdir, spans):
            why = _posted_cover(pdir, spans)["why"]
        else:
            why = _chapter_busy(pdir)
        if not why:
            it, why = _rq.add(_i.PROJECTS, pid, keep_voice=body.keep_voice, allow_posted=body.allow_posted)
        if why:
            skipped.append({"id": pid, "name": _pretty(pid), "reason": why})
        else:
            added.append(pid)
    if added:
        _ev("render", f"Render queue: added {len(added)} chapter(s)"
                      + ("" if body.keep_voice else " (re-recording in the studio voice)"))
        _rq_kick()
    return {"added": added, "skipped": skipped}


@app.post("/api/render-queue/remove")
def render_queue_remove(body: RenderQueueItemIn):
    ok, why = _rq.remove(_ingest_mod.PROJECTS, body.id)
    if not ok:
        raise HTTPException(409, why)
    return {"ok": True}


@app.post("/api/render-queue/clear")
def render_queue_clear():
    return {"ok": True, "removed": _rq.clear_finished(_ingest_mod.PROJECTS)}


class PipelineRerunIn(BaseModel):
    project: str
    step: str


@app.post("/api/pipeline/rerun")
def pipeline_rerun(body: PipelineRerunIn):
    """Re-run ONE step of a chapter: clear its outputs (and what was built from
    them), then queue the chapter's ingest, which reuses everything else."""
    import ingest as _i
    import pipeline_steps as _ps
    pdir = project_dir_for(body.project)
    pid = os.path.basename(pdir.rstrip("/"))
    if body.step not in _ps.CLEARS:
        raise HTTPException(400, f"'{body.step}' cannot be re-run on its own")
    meta = _read_json(os.path.join(pdir, "project.json"))
    url = meta.get("url")
    if not url or (meta.get("engine") or "gemini") != "gemini":
        raise HTTPException(409, "only chapters made by the main (Gemini) pipeline can re-run a step")
    busy = _chapter_busy(pdir)
    if busy:
        raise HTTPException(409, busy + " — wait for it or stop it first")
    blocker = _rerun_blocker(pdir, body.step)
    if blocker:
        raise HTTPException(409, "Nothing was changed: " + blocker)
    base = _i.project_id(url)
    variant = pid[len(base) + 1:] if pid.startswith(base + "-") else ""
    if _i.project_id(url, variant) != pid:
        raise HTTPException(409, "could not work out which chapter version this is")
    removed = _ps.prepare_rerun(pdir, body.step)
    if _archive.read(pdir) is not None:          # a re-run brings an archived chapter back
        _archive.unarchive(pdir)
    job = _enqueue_ingest(url, variant=variant, source="rerun",
                          why=f"re-running from: {_ps.RERUN[body.step]['label']}")
    _ev("ingest", f"{_pretty(pid)}: re-running from '{_ps.RERUN[body.step]['label']}' "
                  f"({len(removed)} file(s) cleared)")
    return {"ok": True, "job": job, "removed": len(removed)}


# ============================================ rebuild step 2: one status model
import chapter_status as _cs


def _job_pid(j):
    """A job record's project id. A FINISHED ingest stores the whole project
    dict under "project" (not just its id) — using that as a key crashed every
    chapter list with "unhashable type: dict" (2026-10-05)."""
    import ingest as _i
    p = j.get("project")
    if isinstance(p, dict):
        p = p.get("id")
    if not p and j.get("url"):
        p = _i.project_id(j["url"], j.get("variant") or "")
    return p if isinstance(p, str) else None


def _ingest_by_project():
    """Read-only chapter context from durable history, with live state winning.

    Partial ingests may stop before project.json exists. Their job files survive
    a restart; reading them must not repopulate INGEST or enqueue recovery.
    Disk-only history needs an existing folder so deleted projects stay deleted.
    """
    import ingest as _i
    out, by_url = {}, {}
    for j in sorted(_all_ingest_jobs(), key=lambda j: j.get("ts") or 0):
        jid = j["job"]
        if j.get("type") or str(jid).startswith("render_"):
            continue
        pid = _job_pid(j)
        if jid not in INGEST and (not pid or not os.path.isdir(os.path.join(_i.PROJECTS, pid))):
            continue
        rec = dict(j, job=jid)
        if pid:
            out[pid] = rec
        if j.get("url"):
            by_url[j["url"]] = rec
    return out, by_url


# Every page polls endpoints built on _chapter_rows (Home, Shell, Queue,
# chapter page), and each build walks every chapter folder: ~0.5-1 s of CPU.
# Five arriving together took 5-13 s each (measured on production
# 2026-11-01: /api/chapters?status=video_ready 1.0 s alone, 13.4 s with the
# Queue page's other calls). One build at a time is shared by everyone who
# asks in the next few seconds; any change (POST/PUT/DELETE) makes the next
# read rebuild, so a click is never answered with the old state.
_ROWS_MEMO = {"at": 0.0, "gen": -1, "rows": None}
_ROWS_LOCK = threading.Lock()
_ROWS_GEN = [0]
_ROWS_TTL = float(os.environ.get("CHAPTER_ROWS_TTL", "5"))


@app.middleware("http")
async def _rows_fresh_after_change(request: Request, call_next):
    response = await call_next(request)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        _ROWS_GEN[0] += 1
    return response


def _chapter_rows():
    """Every chapter the studio knows, with ONE status each (shared copy,
    at most _ROWS_TTL seconds old and never older than the last change)."""
    import copy
    with _ROWS_LOCK:
        m = _ROWS_MEMO
        if m["rows"] is not None and m["gen"] == _ROWS_GEN[0] and time.time() - m["at"] < _ROWS_TTL:
            return copy.deepcopy(m["rows"])
        gen = _ROWS_GEN[0]
        rows = _build_chapter_rows()
        m.update(at=time.time(), gen=gen, rows=rows)
        return copy.deepcopy(rows)


def _build_chapter_rows():
    """Every chapter the studio knows, with ONE status each."""
    import ingest as _i
    import autopilot as _ap
    import project_archive as _arch
    ing, _ = _ingest_by_project()
    rendering = {j.get("project") for j in JOBS.values()
                 if j.get("type") == "finalize" and j.get("status") in ("queued", "running", "paused", "pausing")}
    _close_stale_failures()
    q = _pq.load(_i.PROJECTS)["items"]
    qby = {}
    for x in q:
        qby.setdefault(x["project"], []).append(x)
    try:
        auto = {e.get("project") for e in _ap.load(_i.PROJECTS)["ledger"].values() if e.get("source") == "autopilot"}
    except Exception:
        auto = set()
    rows, seen = [], set()
    spans = None
    try:
        pids = sorted(p for p in os.listdir(_i.PROJECTS) if not p.startswith("_")
                      and os.path.isdir(os.path.join(_i.PROJECTS, p)))
    except OSError:
        pids = []
    for pid in pids:
        pdir = os.path.join(_i.PROJECTS, pid)
        meta = _cs.project_meta(pdir)
        if not meta and pid not in ing:
            continue
        arch = _arch.view(pdir)
        f = _cs.gather(pdir, ingest_rec=ing.get(pid), rendering=pid in rendering, queue_rows=qby.get(pid),
                       review_state=review_state, load_publishes=load_publishes, archived=arch)
        st = _cs.decide(f)
        if st.get("key") == "video_ready":          # owner 2026-11-08: not Video review when already posted
            if spans is None:
                spans = _posted_spans()
            cover = _posted_cover(pdir, spans)
            if cover:
                st = _cs.view("posted", note=cover["why"])
        lab = _project_label(pdir)
        ij = ing.get(pid) or {}
        if not (lab.get("title") or "").strip() or not meta.get("url"):
            # still being made: no project.json yet, so name it from its link
            # (owner, 2026-10-06: blank "Waiting" cards on Home)
            _s, _c = _i.parse_series_chapter(ij.get("url") or "")
            if _s:
                _st = _i.to_title_case(_i.clean_series_slug(_s))
                lab = {**lab, "series": lab.get("series") or _st, "chapter": lab.get("chapter") or _c,
                       "title": (lab.get("title") or "").strip() or f"{_st} Ch.{_c}"}
            meta = {**meta, "url": meta.get("url") or ij.get("url")}
        rows.append({"id": pid, "series": _cs.clean_title(lab["series"] or meta.get("series") or "", meta.get("url")),
                     "chapter": lab["chapter"],
                     "title": _cs.clean_title(lab["title"], meta.get("url")), "url": meta.get("url"), "status": st, "video": f.get("video"),
                     "auto": pid in auto, "engine": meta.get("engine") or "gemini", "archive": arch,
                     "updated": max((os.path.getmtime(os.path.join(pdir, x)) for x in ("segments.json", "project.json")
                                     if os.path.exists(os.path.join(pdir, x))), default=None),
                     "job": (ing.get(pid) or {}).get("job")})
        seen.add(pid)
    for pid, j in ing.items():                       # started, no folder yet
        if pid in seen or j.get("status") not in _cs.LIVE_INGEST + _cs.WAITING_INGEST + ("error",):
            continue
        series, chapter = _i.parse_series_chapter(j.get("url") or "")
        st = _cs.decide({"ingest_status": j.get("status"), "ingest_stage": j.get("stage"),
                         "ingest_error": j.get("error")})
        rows.append({"id": pid, "series": _i.to_title_case(_i.clean_series_slug(series or "")), "chapter": chapter,
                     "title": f"{_i.to_title_case(_i.clean_series_slug(series or ''))} Ch.{chapter}", "url": j.get("url"),
                     "status": st, "video": None, "auto": j.get("source") == "autopilot", "engine": j.get("engine"),
                     "archive": None, "updated": j.get("ts"), "job": j.get("job")})
    # each chapter's series (by its source link) and whether that series has a cover
    try:
        import watchlist as _wl
        wl = _wl.load(_wl_root())
        for r in rows:
            sx, m = _wl.find_by_mirror(wl, r["url"]) if r.get("url") else (None, None)
            sid = (sx["id"] if sx else None) or _i.clean_series_slug(re.sub(r"[^a-z0-9]+", "-", (r.get("series") or "").lower()).strip("-"))
            r["series_id"] = sid
            has_cover = bool(sx and any(mm.get("cover") for mm in sx.get("mirrors") or []))
            if not has_cover and sid:
                for ext in ("jpg", "png", "webp"):
                    if os.path.exists(os.path.join(_wl_root(), "_covers", f"{sid}.{ext}")):
                        has_cover = True
                        break
            r["cover"] = has_cover
    except Exception:
        pass
    rows.sort(key=lambda r: -(r["updated"] or 0))
    return rows


@app.get("/api/chapters")
def chapters_list(series: str = "", status: str = ""):
    rows = _chapter_rows()
    if series:
        rows = [r for r in rows if r["series"].lower() == series.lower()]
    if status:
        rows = [r for r in rows if r["status"]["key"] == status]
    counts = {}
    for r in _chapter_rows() if (series or status) else rows:
        counts[r["status"]["key"]] = counts.get(r["status"]["key"], 0) + 1
    return {"chapters": rows, "counts": counts, "statuses": [_cs.view(k) for k in _cs.ORDER]}


@app.get("/api/home")
def home_view():
    """Home: today's numbers and the things that need the owner."""
    import shutil
    import ingest as _i
    rows = _chapter_rows()
    counts = {}
    for r in rows:
        counts[r["status"]["key"]] = counts.get(r["status"]["key"], 0) + 1
    need = []
    # Owner, 2026-10-06: nothing on the Posting schedule (queued or posting)
    # appears under Needs you, whatever its board status says.
    q = _pq.sync(_i.PROJECTS, _pub_status)
    on_schedule = {x.get("project") for x in q["items"] if x.get("status") in ("queued", "posting")}
    # Owner, 2026-12-21: chapters of a series blocked on every channel (channel registry
    # blocked_series, the 2026-12-13 takedown) can't post anywhere: not Needs you work.
    import channels as _chb
    try:
        _reg = _channel_registry()
    except Exception:  # noqa — a broken registry hides nothing
        _reg = {}
    hidden_blocked = 0
    for r in rows:
        k = r["status"]["key"]
        if r["id"] in on_schedule:
            continue
        if k in ("to_review", "video_ready", "failed", "waiting") and _reg and not _reg.get("implicit") \
                and _chb.blocked(_reg, _series_ids_of(project_dir_for(r["id"]))):
            hidden_blocked += 1
            continue
        if k in ("to_review", "video_ready", "failed", "waiting"):
            need.append({"kind": k, "id": r["id"], "title": r["title"], "status": r["status"],
                         "series": r.get("series") or "", "chapter": r.get("chapter"),
                         "series_id": r.get("series_id"), "cover": r.get("cover"), "auto": r.get("auto"),
                         "action": {"to_review": "Check the board", "video_ready": "Watch the video",
                                    "failed": "See why and retry", "waiting": "Resume"}[k]})
    # Owner, 2026-11-22: no "Pick the title hook" item any more — a series
    # without a locked hook takes its saved search-pack hook by itself.
    # Owner, 2026-10-07: review a series in chapter order (ch.81 before ch.93)
    # so posting follows it — Needs you is grouped by series, chapters ascending.
    def _chn(x):
        try:
            return float(str(x.get("chapter") or "").split(" ")[0])
        except ValueError:
            return float("inf")
    need.sort(key=lambda x: ((x.get("series") or x.get("title") or "").lower(), _chn(x)))
    try:
        dem = __import__("demand_research").load(_i.PROJECTS).get("series") or {}
        tiers = {s["id"]: s.get("tier") for s in _wl_view()["series"]}
        n_sug = sum(1 for k, v in dem.items() if v.get("suggested_tier") and v["suggested_tier"] != tiers.get(k))
        if n_sug:
            # owner, 2026-10-06: "what is '3 tier suggestion(s) from demand research'?"
            need.append({"kind": "demand",
                         "title": f"YouTube demand suggests a new priority for {n_sug} series",
                         "status": {"key": "found", "label": "Suggestion", "tone": "info",
                                    "reason": "The weekly demand check compares YouTube interest in each series and "
                                              "suggests moving it to Make now, Next up or Watching. Nothing changes until you accept."},
                         "action": "See the suggestions"})
    except Exception:
        pass
    sched = _studio.load().get("schedule") or {}
    spent, cap = _ap_deps()["spend"]()
    st = _autopilot.load(_i.PROJECTS)
    try:
        du = shutil.disk_usage(_i.PROJECTS)
        disk = {"used_gb": round(du.used / 1e9, 1), "total_gb": round(du.total / 1e9, 1)}
    except OSError:
        disk = {}
    try:
        _prio = _autopilot.settings(_ingest_mod.PROJECTS).get("priority") or []
    except Exception:
        _prio = []
    # every chapter that needs you, so Home matches Library (owner, 2026-10-06:
    # the old 20-card cap hid 5 of 25)
    return {"counts": counts, "need": need[:200], "hidden_blocked": hidden_blocked, "make_next": len(_prio),
            "queue": {"scheduled": sum(1 for x in q["items"] if x["status"] == "queued"),
                      "next_post": _pq.next_slot(sched, time.time()) if sched.get("enabled") else None,
                      "schedule_on": bool(sched.get("enabled"))},
            "spend": {"today": round(spent, 2), "cap": cap, "autopilot": _ap_spent_today(),
                      "autopilot_budget": st["settings"].get("budget_usd")},
            "autopilot": {"enabled": bool(st["settings"].get("enabled")), "per_day": st["settings"].get("per_day")},
            "disk": disk, "jobs": jobs_active().get("jobs", []),
            "n_series": len(_wl_view()["series"])}


@app.get("/api/library")
def library_view():
    """Library: every series with its chapters (made ones with their status,
    plus the next ones the source has)."""
    import watchlist as _wl
    board = series_board()
    rows = _chapter_rows()
    data = _wl.load(_wl_root())
    owner = {}
    for r in rows:                                   # which series each chapter belongs to, by its source link
        s_, _m = _wl.find_by_mirror(data, r["url"]) if r.get("url") else (None, None)
        if s_:
            owner[r["id"]] = s_["id"]
    import ingest as _i
    gone = _read_json(os.path.join(_i.PROJECTS, GONE_NAME)) or {}
    gone_by = {}
    for gpid, g in gone.items():
        s_, _m = _wl.find_by_mirror(data, g.get("url") or "") if g.get("url") else (None, None)
        if s_:
            gone_by[(s_["id"], _autopilot.norm_chapter(g.get("chapter") or ""))] = dict(g, project=gpid)
    out = []
    for sx in board["series"]:
        made = [r for r in rows if owner.get(r["id"]) == sx["id"]]
        have = {_autopilot.norm_chapter(str(r.get("chapter") or "")) for r in made}
        # Owner, 2026-10-07: a chapter autopilot made whose folder was removed
        # (deleted, or cleaned up after posting) is still MADE — show it as such,
        # never as "Not made" with a paid Make button.
        for c in sx.get("made") or []:
            if _autopilot.norm_chapter(c) in have:
                continue
            g = gone_by.get((sx["id"], _autopilot.norm_chapter(c))) or {}
            why = g.get("why") or "removed before removals were recorded (deleted, or cleaned up after posting)"
            posted = g.get("posted")
            made.append({"id": None, "chapter": c, "title": f"{sx['title']} ch.{c}", "gone": True,
                         "posted_url": posted if isinstance(posted, str) else None,
                         "status": {"key": "archived", "label": "Made · folder removed", "tone": "muted",
                                    "reason": ("posted, then " if posted else "") + why}})
        counts = {}
        for r in made:
            counts[r["status"]["key"]] = counts.get(r["status"]["key"], 0) + 1
        out.append({**sx, "chapters": made, "counts": counts})
    return {"series": out, "autopilot": board["autopilot"]}


@app.get("/api/chapter/{pid}")
def chapter_view(pid: str):
    """Chapter page: its status, step strip, video and publish details."""
    import pipeline_steps as _ps
    pdir = project_dir_for(pid)
    row = next((r for r in _chapter_rows() if r["id"] == pid), None)
    if row is None:
        raise HTTPException(404, "unknown chapter")
    meta = _cs.project_meta(pdir)
    out = {**row, "steps": _ps.status(pdir), "busy": _chapter_busy(pdir), "drive": _drive.record(pdir),
           "drive_ready": _drive.configured(),
           "can_rerun": bool(meta.get("url")) and (meta.get("engine") or "gemini") == "gemini"}
    import qa_project_policy as policy
    out["qa_only"] = policy.restricted(pdir)
    if out["qa_only"]:
        out["drive_ready"] = False
    rj = [dict(j, id=k) for k, j in JOBS.items() if j.get("type") == "finalize" and j.get("project") == pid]
    rj.sort(key=lambda j: j.get("ts") or 0)
    if rj:
        last = rj[-1]
        out["render_job"] = {k: last.get(k) for k in ("id", "status", "stage", "done", "total", "error", "export", "ts", "ended", "note", "keep_voice")}
    out["revoice"] = _revoice_plan(pdir)
    out["render_queue"] = _rq.position(_ingest_mod.PROJECTS, pid)
    vids = []
    ed = os.path.join(pdir, "exports")
    for f in sorted(os.listdir(ed) if os.path.isdir(ed) else [], key=lambda f: -os.path.getmtime(os.path.join(ed, f))):
        if f.endswith(".mp4"):
            st_ = os.stat(os.path.join(ed, f))
            age = (time.time() - st_.st_mtime) / 86400
            try:
                rs = review_state(pdir, f)
            except Exception:
                rs = {}
            vids.append({"name": f, "size_mb": round(st_.st_size / 1e6, 1), "at": st_.st_mtime,
                         "expires_in_days": max(0, round(EXPORT_RETENTION_DAYS - age, 1)),
                         "review": rs.get("status"), "superseded": rs.get("superseded"),
                         "phone_ok": _phone_ok(os.path.join(ed, f)),
                         "phone_fix": _phonefix_job(pid, f)})
    out["videos"] = vids
    ing, _u = _ingest_by_project()
    ij = ing.get(pid)
    if ij and ij.get("status") in ("queued", "running", "paused", "pausing", "budget_paused", "interrupted", "error", "cancelled"):
        out["ingest"] = {k: ij.get(k) for k in ("job", "status", "stage", "pct", "msg", "error", "ts", "source")}
        if ij.get("status") == "error":
            out["changed_panels"] = _changed_panels(pdir)
    # a "send back" verdict must reach the board with its notes (classic banner)
    for v in vids:
        if v.get("review") == "sent_back":
            out["sent_back"] = {"video": v["name"], "notes": (load_reviews(pdir).get(v["name"]) or {}).get("notes", "")}
            break
    out["built_with"] = {"match": meta.get("match_method"), "engine": meta.get("engine") or "gemini",
                         "made_by": meta.get("made_by") or None,
                         "split": (meta.get("split_coverage") or {}).get("engine") or (meta.get("split_coverage") or {}).get("format"),
                         "pages": meta.get("n_pages"), "scrape_warning": meta.get("scrape_warning") or None}
    if row.get("video"):
        name = row["video"]
        store = load_publish(pdir)
        out["publish"] = {"metadata": {**publish_defaults(pdir), **(store.get(name) or {})},
                          "record": load_publishes(pdir).get(name),
                          "review": review_state(pdir, name),
                          "url": f"/export/{name}?project={pid}"}
    return out


@app.get("/api/qa/chapters")
def api_qa_chapters():
    """Read-only identity QA over every chapter (chapter_qa.py): its pictures
    are its own, its pages aren't a neighbour's, its video matches its cut."""
    import chapter_qa as _q
    import ingest as _ing
    cache, out = {}, []
    for m in _ing.list_projects():
        pid = m.get("id") or ""
        if not pid or not os.path.exists(os.path.join(_ing.PROJECTS, pid, "segments.json")):
            continue
        exp = None
        url = m.get("url") or ""
        if url and "/" in url:
            try:
                exp = _ing.project_id(url, m.get("variant") or "")
            except Exception:
                exp = None
        try:
            out.append(_q.check(_ing.PROJECTS, pid, exp, cache))
        except Exception as e:  # noqa — one broken folder never hides the rest
            out.append({"project": pid, "status": "bad", "issues": [f"check failed: {str(e)[:160]}"]})
    order = {"bad": 0, "warn": 1, "ok": 2}
    out.sort(key=lambda r: (order.get(r["status"], 3), r["project"]))
    return {"checked": len(out), "bad": sum(r["status"] == "bad" for r in out),
            "warn": sum(r["status"] == "warn" for r in out), "chapters": out}


@app.get("/api/board/{pid}")
def board_view(pid: str, activate: int = 1):
    """The Chapter page's board as data (board_data.py). Board edits act on the
    ACTIVE chapter, so opening a chapter here makes it active (activate=1)."""
    import board_data
    import matcher
    pdir = project_dir_for(pid)
    locked = None
    if activate and get_active_project_id() != pid and os.path.exists(os.path.join(pdir, "segments.json")):
        try:
            activate_project(ActivateIn(id=pid))
        except HTTPException as e:
            if e.status_code != 409:
                raise
            locked = e.detail             # shown read-only until the render ends
    review = _load_reviews_side(pdir)
    out = board_data.build(pdir, review, junk_reason=matcher.junk_reason)
    try:
        approved = bool(json.load(open(os.path.join(pdir, "storyboard.json"))).get("approved"))
    except (OSError, ValueError):
        approved = False
    out["rendered_once"] = approved
    out["active"] = get_active_project_id() == pid
    out["locked"] = locked
    out["project"] = pid                      # media URLs name this chapter
    return out


# ============================================ rebuild step 6: Google Drive copy
import drive_store as _drive
_DRIVE_RUNNING = set()


def _drive_copy_later(pdir, name):
    """Copy a finished export to Drive in the background (never blocks or fails the render)."""
    import qa_project_policy as policy
    if policy.restricted(pdir) or not name or not _drive.configured():
        return
    threading.Thread(target=_drive_copy, args=(pdir, name), daemon=True).start()


def _drive_copy(pdir, name):
    import qa_project_policy as policy
    if policy.restricted(pdir):
        return None
    import thumbnail as _tb
    pid = os.path.basename(pdir.rstrip("/"))
    if pid in _DRIVE_RUNNING:
        return None
    _DRIVE_RUNNING.add(pid)
    try:
        import ingest as _ingd
        lab = _project_label(pdir)
        pmeta = _cs.project_meta(pdir)
        # owner, 2026-11-05: one Drive folder per series — named from the series id, so a
        # merge whose project carries the YouTube spelling ("Revenge of the Baskerville
        # Bloodhound") lands beside its chapters, not in a second folder
        sid = (pmeta.get("series_id") or "").strip()
        named = _ingd.to_title_case(_ingd.clean_series_slug(sid)) if sid else (lab["series"] or "")
        series = _cs.clean_title(named, pmeta.get("url"))
        try:
            thumb = _tb.path_for(pdir, name) or None
        except Exception:
            thumb = None
        rec = _drive.copy_chapter(pdir, name, series, lab["chapter"], thumb_path=thumb)
        msg = f"{_pretty(pid)}: copied to Drive ({series} / Ch {lab['chapter']})"
        # free the render clips only when this is still the chapter's newest video and nothing is rendering it
        rendering = any(j.get("type") == "finalize" and j.get("project") == pid and j.get("status") in ("queued", "running")
                        for j in JOBS.values())
        latest = _cs._latest_export(pdir)
        if latest == name and not rendering:
            mb = _drive.free_clips(pdir)
            if mb:
                msg += f" · freed {mb} MB of render clips"
        _ev("drive", msg, "ok")
        return rec
    except Exception as e:  # noqa — a Drive problem never costs the video
        _ev("drive", f"{_pretty(pid)}: Drive copy failed — {str(e)[:220]}", "error")
        return None
    finally:
        _DRIVE_RUNNING.discard(pid)


@app.get("/api/drive/status")
def drive_status():
    import ingest as _i
    return _drive.status(_i.PROJECTS)


class DriveCopyIn(BaseModel):
    project: str


@app.post("/api/drive/copy")
def drive_copy_now(body: DriveCopyIn):
    """Copy (or re-copy) a chapter's newest video to Drive now."""
    pdir = project_dir_for(body.project)
    if not _drive.configured():
        raise HTTPException(409, "Drive is not set up: GOOGLE_SERVICE_ACCOUNT_JSON and the folder id are needed on Railway")
    name = _cs._latest_export(pdir)
    if not name:
        raise HTTPException(404, "this chapter has no video to copy")
    if os.path.basename(pdir.rstrip("/")) in _DRIVE_RUNNING:
        raise HTTPException(409, "a copy of this chapter is already running")
    _drive_copy_later(pdir, name)
    return {"ok": True, "video": name}


@app.get("/api/critique")
def critique_view(project: str = ""):
    """What the narration's second pass (the script editor) flagged and rewrote."""
    pdir = project_dir_for(project)
    try:
        with open(os.path.join(pdir, "critique.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"missing": True}


@app.get("/api/source-review")
def source_review_view(project: str):
    pdir = project_dir_for(project)
    return _read_json(os.path.join(pdir, "source_review.json")) or {"missing": True}


@app.get("/api/source-coverage")
def source_coverage_view(project: str):
    import source_coverage
    return source_coverage.inspect(project_dir_for(project))


@app.get("/api/demand")
def demand_view():
    import demand_research as _dr
    import yt_api
    d = _dr.load(_ingest_mod.PROJECTS)
    return {**d, "status": dict(_dr.STATUS), "configured": yt_api.configured(),
            "every_days": _dr.EVERY_DAYS}


@app.post("/api/demand/run")
def demand_run():
    import demand_research as _dr
    import yt_api
    if not yt_api.configured():
        raise HTTPException(409, "no YouTube API key is configured")
    if _dr.STATUS.get("running"):
        raise HTTPException(409, "demand research is already running")
    series = _demand_series()

    def work():
        try:
            out = _dr.run(_ingest_mod.PROJECTS, series, yt_api.Client())
            _ev("research", f"demand research done: {len(out['series'])} series, "
                            f"{out.get('quota_used')} YouTube quota units", "ok")
        except Exception as e:  # noqa
            _dr.STATUS["error"] = str(e)[:300]
            _ev("research", f"demand research failed: {e}", "error")
    threading.Thread(target=work, daemon=True).start()
    _ev("research", f"demand research started for {len(series)} series")
    return {"ok": True, "series": len(series)}


@app.get("/api/series/chapters")
def series_chapters(series_id: str):
    """One series' chapters, newest first, with date and made — for its card."""
    view = _wl_view()["series"]
    sx = next((x for x in view if x["id"] == series_id), None)
    if sx is None:
        raise HTTPException(404, "unknown series")
    st = _autopilot.load(_ingest_mod.PROJECTS)
    mine = _made_by_series([sx], st)[series_id]
    best = next((m for m in sx.get("mirrors") or [] if m.get("series_key") == (sx.get("preferred_mirror") or sx.get("best_mirror"))),
                (sx.get("mirrors") or [None])[0]) or {}
    dates = best.get("release_dates") or {}
    chs = sorted({_autopilot.norm_chapter(c) for c in best.get("chapters") or []}, key=_autopilot.chap_key, reverse=True)
    return {"series_id": series_id, "series_key": best.get("series_key"),
            "chapters": [{"ch": c, "date": (dates.get(c) or [None])[0], "approx": bool((dates.get(c) or [0, 0])[1]),
                          "made": c in mine} for c in chs]}


class BackfillIn(BaseModel):
    series_id: str
    from_chapter: str


@app.post("/api/autopilot/backfill")
def autopilot_backfill(body: BackfillIn):
    """Plan a series' back catalogue from ch.N: autopilot then makes N, N+1, …
    in story order (before newer chapters of THAT series). Owner rule: never
    by default, only through this button."""
    view = _wl_view()["series"]
    sx = next((x for x in view if x["id"] == body.series_id), None)
    if sx is None:
        raise HTTPException(404, "unknown series")
    ch = _autopilot.norm_chapter(body.from_chapter)
    listed = {_autopilot.norm_chapter(c) for m in sx.get("mirrors") or [] for c in m.get("chapters") or []}
    if ch not in listed:
        raise HTTPException(400, f"ch.{ch} is not listed on the source")
    with _autopilot._lock:
        st = _autopilot.load(_ingest_mod.PROJECTS)
        before = st["start_from"].get(body.series_id)
        st["start_from"][body.series_id] = ch
        _autopilot.save(_ingest_mod.PROJECTS, st)
    _autopilot.audit("backfill_planned", series=body.series_id, before=before, after=ch)
    return {"ok": True, "series_id": body.series_id, "plan_from": ch, "before": before}


# ================================================================ LOGS (step 2)
# Owner, 2026-10-04: Logs like Scrapper's — a live feed, a jobs bar on every
# page, jobs with real names and costs, and spend in one place.
import events as _events

def _usage_index():
    """Per-job, per-day, per-provider and per-stage spend from the usage log.
    Only lines appended since the last call are parsed (spend_index.py)."""
    import spend_index
    return spend_index.refresh(usage.LOG_PATH, _autopilot.et_day)


@app.get("/api/events")
def events_feed(after: int = 0, limit: int = 300, kind: str = ""):
    ev = _events.since(after, min(max(limit, 1), 1000), kind or None)
    return {"events": ev, "last": ev[-1]["id"] if ev else after}


_LIVE = ("running", "queued", "paused", "pausing")
_WAITING = ("budget_paused", "interrupted", "held")


def _job_rows():
    import ingest as _i
    projects = set(os.listdir(_i.PROJECTS)) if os.path.isdir(_i.PROJECTS) else set()
    cost = _usage_index()["by_job"]
    rows = []
    for x in _all_ingest_jobs():
        if str(x.get("job", "")).startswith("render_") or x.get("type"):
            continue          # render/research records share the folder; listed below
        url = x.get("url") or ""
        pid = (x.get("project") or {}).get("id") if isinstance(x.get("project"), dict) else None
        pid = pid or (_i.project_id(url, x.get("variant", "")) if "://" in url else None)
        kind = "export" if url.startswith("/export") else ("autopilot" if x.get("source") == "autopilot" else "ingest")
        rows.append({"id": x["job"], "kind": kind, "name": _pretty(url, x.get("variant", "")) if "://" in url else (url or "(no chapter recorded)"),
                     "project": pid, "status": x.get("status") or "queued", "stage": x.get("stage"),
                     "pct": x.get("pct"), "msg": x.get("msg"), "error": x.get("error"),
                     "ts": x.get("ts") or 0, "ended": x.get("ended"), "cost": round(cost.get(x["job"], 0.0), 3),
                     "deleted": bool(pid) and pid not in projects and x.get("status") == "done"})
    disk = {}
    try:
        for fn in os.listdir(_jobs_dir()):
            if fn.startswith("render_") and fn.endswith(".json"):
                try:
                    disk[fn[7:-5]] = json.load(open(os.path.join(_jobs_dir(), fn)))
                except (OSError, ValueError):
                    pass
    except OSError:
        pass
    disk.update(JOBS)
    for jid, x in disk.items():
        t = x.get("type") or x.get("kind") or "render"
        proj = x.get("project") or ""
        rows.append({"id": jid, "kind": t, "name": _pretty(proj) if proj and "series" not in str(proj) else (proj or t),
                     "project": proj, "status": x.get("status") or "queued", "stage": x.get("stage"),
                     "pct": (round(100 * x.get("done", 0) / x["total"]) if x.get("total") else None),
                     "msg": x.get("note") or (f"{x.get('done', 0)}/{x.get('total')}" if x.get("total") else ""),
                     "error": x.get("error"), "ts": x.get("ts") or x.get("heartbeat") or 0, "ended": x.get("ended"),
                     "cost": round(cost.get(jid, 0.0), 3), "export": x.get("export"),
                     "deleted": bool(proj) and "series" not in str(proj) and proj not in projects})
    now = time.time()
    for r in rows:
        r["elapsed"] = round((r["ended"] or now) - r["ts"]) if r["ts"] else None
    rows.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return rows


@app.get("/api/logs/jobs")
def logs_jobs(limit: int = 80):
    rows = _job_rows()
    day = _autopilot.et_day()
    groups = {"running": [], "waiting": [], "today": [], "earlier": []}
    for r in rows:
        if r["status"] in _LIVE:
            groups["running"].append(r)
        elif r["status"] in _WAITING:
            groups["waiting"].append(r)
        elif r["ts"] and _autopilot.et_day(r["ts"]) == day:
            groups["today"].append(r)
        else:
            groups["earlier"].append(r)
    groups["earlier"] = groups["earlier"][:limit]
    return groups


def _work_running():
    """True while anything is actually working (for idle housekeeping).
    Paused, held or stopped work is idle: it does no file I/O and may sit
    for days, so it must not block housekeeping forever."""
    busy = ("running", "queued", "pausing")
    if any(x.get("status") in busy for x in list(INGEST.values()) + list(JOBS.values())):
        return True
    try:
        return any(i.get("status") == "rendering" for i in _rq.load(_ingest_mod.PROJECTS)["items"])
    except Exception:
        return True                       # unsure -> treat as busy


@app.get("/api/jobsbar")
def jobs_active(failed: int = 0):
    """Light: in-memory only, for the jobs bar on every page."""
    out = []
    for jid, x in list(INGEST.items()):
        if x.get("status") in _LIVE + _WAITING:
            url = x.get("url") or ""
            out.append({"id": jid, "kind": "autopilot" if x.get("source") == "autopilot" else "ingest",
                        "name": _pretty(url, x.get("variant", "")), "status": x.get("status"),
                        "stage": x.get("stage"), "pct": x.get("pct"), "msg": x.get("msg"),
                        "elapsed": round(time.time() - (x.get("ts") or time.time())),
                        "can_pause": True, "can_stop": True})
    for jid, x in list(JOBS.items()):
        if x.get("status") in _LIVE:
            # 2026-10-13: show only the buttons a job really honours — ⏸/■ on a
            # job that never checks them looked broken
            pausable = (x.get("type") in ("finalize", "publish") or "seg_indices" in x
                        or x.get("kind") == "split")
            out.append({"id": jid, "kind": x.get("type") or x.get("kind") or "render",
                        "name": _pretty(x.get("project") or "") if x.get("project") else (x.get("type") or "job"),
                        "status": x.get("status"), "stage": x.get("stage"),
                        "pct": round(100 * x.get("done", 0) / x["total"]) if x.get("total") else None,
                        "msg": x.get("note") or "", "elapsed": round(time.time() - (x.get("ts") or time.time())),
                        "can_pause": pausable,
                        "can_stop": pausable or x.get("type") in ("phonefix", "research")})
    # ?failed=1 (new studio): a render that failed in the last 2 hours stays
    # on the bar, so a failure that happens in a second is still seen
    # (owner, 2026-10-05). The classic bar doesn't ask, so it is unchanged.
    if failed:
        words = {"revoice": "re-recording the voice", "render": "rendering clips", "export": "exporting", "queued": "starting"}
        for o in out:
            x = JOBS.get(o["id"]) or {}
            if x.get("type") == "finalize":
                o["project"] = x.get("project")
                o["stage"] = words.get(x.get("stage"), x.get("stage"))
                if x.get("total") and x.get("stage") in ("revoice", "render"):
                    o["msg"] = f"{x.get('done', 0)} of {x['total']}"
                elif x.get("stage") == "export":
                    o["msg"] = ""
        for n, it in enumerate(_rq.waiting(_ingest_mod.PROJECTS), 1):
            out.append({"id": it["id"], "kind": "render", "name": _pretty(it["project"]), "project": it["project"],
                        "status": "in_queue", "stage": None, "pct": None,
                        "msg": "next" if n == 1 else f"#{n} in line", "elapsed": None})
    for jid, x in list(JOBS.items()) if failed else []:
        if (x.get("type") == "finalize" and x.get("status") == "error"
                and time.time() - (x.get("ended") or x.get("ts") or 0) < 7200):
            out.append({"id": jid, "kind": "render", "name": _pretty(x.get("project") or ""),
                        "project": x.get("project"), "status": "error", "stage": x.get("stage"),
                        "pct": None, "msg": str(x.get("error") or "")[:240], "elapsed": None})
    return {"jobs": out}


@app.get("/api/spend")
def spend_summary():
    idx = _usage_index()
    day = _autopilot.et_day()
    month = day[:7]
    days = sorted((d, round(v, 3)) for d, v in idx["by_day"].items() if d.startswith(month))
    spent, cap = _ap_deps()["spend"]()
    st = _autopilot.load(_ingest_mod.PROJECTS)
    chapters = [{"name": _pretty(e.get("project") or ""), "cost": e.get("cost"), "at": e.get("updated_at")}
                for e in sorted(st["ledger"].values(), key=lambda e: e.get("updated_at") or 0, reverse=True)
                if e.get("cost")][:15]
    return {"day": day, "today": {"spent": round(spent, 3), "cap": cap},
            "autopilot": {"spent": _ap_spent_today(), "budget": st["settings"].get("budget_usd")},
            "month": {"label": month, "days": days, "total": round(sum(v for _, v in days), 2),
                      "by_provider": {k[1]: round(v, 3) for k, v in idx["by_kind"].items() if k[0] == month},
                      # which pipeline stage the money went to; lines written before
                      # 2026-11-13 carry no stage and show as "unlabelled"
                      "by_stage": {k[1]: round(v, 3) for k, v in sorted(
                          idx["by_stage"].items(), key=lambda kv: -kv[1]) if k[0] == month},
                      "thinking_tokens": {k[1]: int(v) for k, v in idx["thinking"].items() if k[0] == month},
                      "tiers": [{"requested": k[1] or "standard", "served": k[2] or "standard", "calls": int(v)}
                                for k, v in idx["tiers"].items() if k[0] == month]},
            "flex": usage.flex_state(),
            "chapters": chapters,
            "rates": usage.rate_card(),
            "note": "Measured from real tokens since 2026-10-03; earlier Gemini Flash calls were under-counted. "
                    "Google billing is the ground truth."}


# ================================================================ SETTINGS & CHANNELS (step 3)
@app.get("/api/settings/overview")
def settings_overview():
    import shutil
    import gemini_tts
    import worklog
    import ingest as _i
    st = _autopilot.load(_ingest_mod.PROJECTS)
    try:
        du = shutil.disk_usage(_i.PROJECTS)
        disk = {"used_gb": round(du.used / 1e9, 2), "total_gb": round(du.total / 1e9, 2)}
    except OSError:
        disk = {}
    sizes = []
    for m in _i.list_projects():
        pd = os.path.join(_i.PROJECTS, m.get("id") or "")
        tot = 0
        for rt, _d, fs in os.walk(pd):
            for fn in fs:
                try:
                    tot += os.path.getsize(os.path.join(rt, fn))
                except OSError:
                    pass
        sizes.append({"id": m.get("id"), "name": _pretty(m.get("id") or ""), "mb": round(tot / 1e6)})
    sizes.sort(key=lambda x: -x["mb"])
    try:
        pub = os_status()
    except Exception as e:  # noqa
        pub = {"state": "error", "detail": str(e)[:200], "accounts": []}
    spent, cap = _ap_deps()["spend"]()
    return {
        "connection": {"commit": worklog.deployed_commit(), "scheduler": {"running": _SCHED["started"], "last_run": _SCHED["last_run"],
                                                                        "last_error": _SCHED["last_error"]},
                       "now": time.time()},
        "spending": {"today": round(spent, 2), "cap": cap, "autopilot_spent": _ap_spent_today(),
                     "autopilot_budget": st["settings"].get("budget_usd"),
                     "prices_read": usage.GEMINI_PRICES_READ, **_spend_cap_view()},
        "autopilot": {"enabled": st["settings"].get("enabled"), "per_day": st["settings"].get("per_day"),
                      "window": st["settings"].get("window"),
                      "model": os.environ.get("PIPELINE_MODEL", "gemini-3.8-flash"),
                      "tier": os.environ.get("AUTOPILOT_TIER", "flex")},
        "channels": {"status": {k: pub.get(k) for k in ("state", "detail", "backend")},
                     "accounts": [{k: a.get(k) for k in ("account_id", "network", "username", "active")}
                                  for a in pub.get("accounts") or []],
                     "defaults": _studio.publish_defaults()},
        "voice": gemini_tts.load_default(_i.PROJECTS) or {},
        "export": {"speed": _studio.export_speed(), "env_override": bool(os.environ.get("EXPORT_SPEED"))},
        "title_template": _studio.title_template(),
        "music_credit": _studio.load().get("music_credit") or "",
        "drive": __import__("drive_store").status(_i.PROJECTS),
        "schedule": {**(_studio.load().get("schedule") or {}),
                     "next": _pq.next_slot(_studio.load().get("schedule") or {}, time.time())},
        "storage": {"disk": disk, "projects": sizes[:8], "n_projects": len(sizes),
                    "exports_kept_days": EXPORT_RETENTION_DAYS, "archive_days": _archive.ARCHIVE_DAYS},
    }


# ---------------------------------------------- 📺 Publishing Studio (step 4)
import publish_queue as _pq


def _yt_id(url):
    import re as _re
    m = _re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def _pub_status(project, name):
    try:
        return load_publishes(project_dir_for(project)).get(name)
    except HTTPException:
        return None


# ---------------------------------------------- Posting gate + sheet control (sheet_gate.py)
# Owner, 2026-11-07: a video publishes only if the Posting Review sheet (Flamingo tab)
# lets it, with the sheet's text, at the sheet's slot. Off: POST /api/sheet_gate {"on": false}
# or SHEET_GATE_OFF=1.
import sheet_gate as _sg

_SG_CACHE = {"at": 0.0, "rows": None, "err": None, "warned": 0.0}


def _sheet_rows(max_age=60):
    """The sheet's Flamingo rows (Drive API export, cached max_age seconds). Raises when unreadable."""
    now = time.time()
    if _SG_CACHE["rows"] is not None and now - _SG_CACHE["at"] < max_age:
        return _SG_CACHE["rows"]
    try:
        if not _drive.configured():
            raise RuntimeError("Drive is not configured (GOOGLE_SERVICE_ACCOUNT_JSON / folder)")
        grid = _sg.xlsx_tabs(_sg.fetch_xlsx(_drive)).get(_sg.TAB)
        if grid is None:
            raise RuntimeError(f"the Posting Review sheet has no {_sg.TAB} tab")
        rows = _sg.parse_rows(grid)
    except Exception as e:
        _SG_CACHE["err"] = f"{type(e).__name__}: {str(e)[:200]}"
        raise
    _SG_CACHE.update(at=now, rows=rows, err=None)
    return rows


def _pending_exports():
    """Read-only: the newest not-yet-queued, not-posted export of each project that is in
    Video review (or approved but not queued). {project: {name, review_status, mtime}}."""
    import ingest as _i
    active = {(x["project"], x["name"]) for x in _pq.load(_i.PROJECTS)["items"]
              if x["status"] in _pq.ACTIVE + ("posted",)}
    out = {}
    spans = None
    for pid, d in _all_export_dirs():
        pdir = os.path.dirname(d)
        if spans is None:
            spans = _posted_spans()
        if _posted_cover(pdir, spans):          # owner 2026-11-08: already in a posted video
            continue
        pubs = load_publishes(pdir)
        for f in os.listdir(d):
            if not f.endswith(".mp4") or (pid, f) in active:
                continue
            if any(r.get("status") == "published" for r in (pubs.get(f) or {}).get("results") or []):
                continue
            try:
                rv = review_state(pdir, f)
            except Exception:  # noqa
                continue
            if rv["status"] in ("merged", "sent_back"):
                continue
            mt = os.path.getmtime(os.path.join(d, f))
            if pid not in out or mt > out[pid]["mtime"]:
                out[pid] = {"name": f, "mtime": mt,
                            "review_status": "approved" if rv["status"] == "approved" and not rv["superseded"]
                            else "review_pending"}
    return out


def _sheet_videos(q, now=None):
    """{project: {lane, name, qid, publish_at}}: queued, uploaded (posting/posted through the
    queue in the last 14 days) and pending (Video review) videos, for sheet_gate.evaluate."""
    now = now or time.time()
    vids = {}
    for x in q["items"]:
        if x["status"] in ("posting", "posted") and now - float(x.get("updated_at") or 0) < 14 * 86400:
            vids[x["project"]] = {"lane": "uploaded", "name": x["name"], "qid": x["id"],
                                  "publish_at": x.get("publish_at")}
    for x in q["items"]:
        if x["status"] == "queued":
            vids[x["project"]] = {"lane": "queued", "name": x["name"], "qid": x["id"]}
    for pid, p in _pending_exports().items():
        vids.setdefault(pid, {"lane": "pending", "name": p["name"], "review_status": p["review_status"]})
    return vids


def _sheet_sync(apply=True, now=None, rows=None):
    """Read the sheet and apply it: Approve -> the sheet's text on the queued video and its
    slot; Approve on a Video-review video -> approved + queued at that slot. Never touches an
    uploaded video. Returns {rows, changes, needs_owner, pins}. pins = {queue item id: slot}
    of the videos the gate lets post."""
    import ingest as _i
    now = now or time.time()
    root = _i.PROJECTS
    rows = rows if rows is not None else _sheet_rows()
    st = _sg.load(root)
    by_row = {r["queue_id"]: r for r in rows}
    changes, extra_needs, text_preview = [], [], {}

    def evaluate():
        q = _pq.load(root)
        v = _sheet_videos(q, now)
        return v, _sg.evaluate(rows, v, st.get("slots") or {}, now)

    vids, ev = evaluate()
    _lead, min_lead = _pq._leads(_studio.load().get("schedule") or {})
    approved_now = False
    for er in ev["rows"]:
        pid, r, v = er["queue_id"], by_row.get(er["queue_id"]), vids.get(er["queue_id"])
        if not r or not v or (r["decision"] or "").strip().lower() != "approve":
            continue
        pdir = project_dir_for(pid)
        md = {**publish_defaults(pdir), **(load_publish(pdir).get(v["name"]) or {})}
        new, changed, probs = _sg.sheet_text(md, r)
        text_preview[pid] = {"changed": changed, "problems": probs,
                             "title": new.get("title"), "title_before": md.get("title")}
        if v["lane"] == "uploaded":
            if changed:
                extra_needs.append(f"{pid}: already uploaded; the sheet's {'/'.join(changed)} differs from what was "
                                   "uploaded — changing it needs the owner's OK in chat")
            continue
        if probs:
            extra_needs.append(f"{pid}: sheet text not applied — {'; '.join(probs)}")
            continue
        if v["lane"] == "pending":
            at = ev["slots"].get(pid)
            if not at or at - now < min_lead:
                extra_needs.append(f"{pid}: Approve on a Video-review video, but it has no usable slot "
                                   "(needs an on-the-hour slot at least 45 min ahead)")
                continue
            if apply:
                try:
                    if v.get("review_status") == "approved":
                        _pq.add(root, [{"project": pid, "name": v["name"]}])
                    else:
                        api_review_save(ReviewIn(project=pid, name=v["name"], status="approved",
                                                 notes="Approved in the Posting Review sheet"))
                except HTTPException as e:
                    extra_needs.append(f"{pid}: could not be approved from the sheet — {e.detail}")
                    continue
                changes.append({"queue_id": pid, "action": "approved from the sheet, queued",
                                "slot": _sg.label(at), "slot_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)),
                                "fields": "", "title": new.get("title") or ""})
                _ev("publish", f"{_pretty(pid)}: approved in the Posting Review sheet → queued for {_sg.label(at)} ET", "ok")
                approved_now = True
        if changed and apply:
            api_publish_save(PublishIn(project=pid, name=v["name"], metadata=new))
            back = {**publish_defaults(pdir), **(load_publish(pdir).get(v["name"]) or {})}
            ok = all(back.get(k) == new.get(k) for k in ("title", "description"))
            changes.append({"queue_id": pid, "action": "sheet text applied" + ("" if ok else " (READ-BACK MISMATCH)"),
                            "slot": _sg.label(ev["slots"][pid]) if ev["slots"].get(pid) else "",
                            "slot_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ev["slots"][pid]))
                            if ev["slots"].get(pid) else "", "fields": "+".join(changed), "title": new.get("title") or ""})
            _ev("publish", f"{_pretty(pid)}: {', '.join(changed)} set from the Posting Review sheet", "ok" if ok else "error")
            if not ok:
                extra_needs.append(f"{pid}: sheet text saved but did not read back the same")
    if approved_now:
        vids, ev = evaluate()          # the newly queued videos get their queue ids
    old = st.get("slots") or {}
    sheet_slots = dict(ev["slots"])
    for pid, at in sheet_slots.items():
        if vids.get(pid, {}).get("lane") == "queued" and old.get(pid) and int(old[pid]) != int(at):
            changes.append({"queue_id": pid, "action": "slot moved from the sheet", "slot": _sg.label(at),
                            "slot_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)),
                            "fields": f"slot (was {_sg.label(old[pid])})", "title": ""})
    # missed slot -> next free top-of-hour posting time (HEAD_RULES_20261107T1345Z rule 3, owner 2026-11-08)
    sched = _studio.load().get("schedule") or {}
    ev["slots"], moves, moved, move_needs = _sg.auto_move(
        ev, vids, st.get("moves") or {}, now, min_lead, sched.get("times") or [],
        int(sched.get("per_channel_per_day") or 0) or None)
    extra_needs += move_needs
    for m in moved:
        changes.append({"queue_id": m["queue_id"], "action": "missed slot, moved to the next free slot",
                        "slot": _sg.label(m["to"]), "slot_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(m["to"])),
                        "fields": f"slot (missed {_sg.label(m['from'])}; sheet shows {_sg.label(m['sheet'])})",
                        "title": ""})
        if apply:
            _ev("publish", f"{_pretty(m['queue_id'])}: missed {_sg.label(m['from'])} ET → moved to the next free "
                f"slot {_sg.label(m['to'])} ET", "warn")
    pins = {vids[pid]["qid"]: at for pid, at in ev["slots"].items()
            if vids.get(pid, {}).get("lane") == "queued"
            and next((x["gate"] for x in ev["rows"] if x["queue_id"] == pid), "") == "post"}
    needs = ev["needs_owner"] + extra_needs
    for x in ev["rows"]:
        x["text"] = text_preview.get(x["queue_id"])
    if apply:
        logged = _sg.add_log(root, changes)
        with _sg._lock:
            d = _sg.load(root)
            d["slots"] = {k: v for k, v in sheet_slots.items() if v > now - 86400}
            d["moves"] = moves
            d["last_sync"] = {"at": now, "rows": len(rows), "needs_owner": needs, "pins": pins,
                              "holds": {vids[x["queue_id"]]["qid"]: x["why"] for x in ev["rows"]
                                        if vids.get(x["queue_id"], {}).get("lane") == "queued" and x["gate"] != "post"}}
            _sg._save(root, d)
        changes = logged
    return {"ok": True, "applied": bool(apply), "rows": ev["rows"], "changes": changes,
            "needs_owner": needs, "pins": pins}


def _gate_display():
    """(pins, holds) from the last sheet check for the studio page and exports, or (None, {})
    when the gate is off. No sheet read here."""
    import ingest as _i
    if not _sg.enabled(_i.PROJECTS):
        return None, {}
    ls = _sg.load(_i.PROJECTS).get("last_sync") or {}
    return dict(ls.get("pins") or {}), dict(ls.get("holds") or {})


def _gate_for_schedule(now):
    """None (gate off) or the pins for decide(). Unreadable sheet -> raises."""
    import ingest as _i
    if not _sg.enabled(_i.PROJECTS):
        return None
    return _sheet_sync(apply=True, now=now)["pins"]


# ---------------------------------------------- Sheet replacement (owner, 2026-12-15)
# "Get rid of the review sheet, it's a bottleneck": automatic checks before each upload
# (_posting_checks), a hold window (each video sits Scheduled on YouTube for hours before
# it goes public; settings schedule.upload_lead_min / upload_min_lead_min) with a Stop
# below, and one daily summary (daily_summary.py).

def _channel_name(target):
    try:
        for c in (_channel_registry().get("channels") or []):
            if target in (c.get("targets") or []):
                return c.get("name") or c.get("id") or target
    except Exception:
        pass
    return target


def _daily_summary_pass(now=None):
    import daily_summary as _ds
    import ingest as _i
    day = _ds.due(_i.PROJECTS, now or time.time())
    if not day:
        return None
    out = _ds.build(_pq.load(_i.PROJECTS)["items"], day, _targets_of, _channel_name)
    _ds.save(_i.PROJECTS, out)
    _ev("publish", out["text"], "warn" if out["refused"] else "ok")
    return out


AUTO_APPROVE_NOTE = ("Approved automatically: the Posting Review sheet is off (owner, 2026-12-15); "
                     "the checks before upload decide whether it posts")
_AA_NOTED = {}          # (project, why) -> when it was last put in the activity log


def _auto_approve_off():
    return os.environ.get("AUTO_APPROVE_OFF", "").strip().lower() in ("1", "true", "yes", "on")


def _auto_approve_pass(apply=True, now=None):
    """Scheduler step (2026-12-17). With the Posting Review sheet off, nothing moved a
    rendered video from Video review into the posting queue (the sheet's Approve did
    that), so every slot skipped with "the queue is empty". While the gate is off and
    the posting schedule is on, finished videos are approved the way the Approve button
    does it (same refusals) and so join the queue; the checks before each upload (channel
    registry, Claude script read) and the hold window still stand between the queue and
    YouTube. Paused series, a chapter a longer waiting video holds, a video sent back and
    a series that posts as merges (its chapter waits for the merge) are left alone.
    AUTO_APPROVE_OFF=1 turns this step off; AUTO_APPROVE_PER_PASS (10) bounds a pass."""
    import auto_approve as _aa
    import ingest as _i
    now = now or time.time()
    root = _i.PROJECTS
    if _auto_approve_off():
        return {"on": False, "why": "AUTO_APPROVE_OFF"}
    if _sg.enabled(root):
        return {"on": False, "why": "the Posting Review sheet gate is on: Approve in the sheet"}
    if not (_studio.load().get("schedule") or {}).get("enabled"):
        return {"on": False, "why": "the posting schedule is off"}
    pending = _pending_exports()
    if not pending:
        return {"on": True, "approved": [], "skipped": {}}
    rows = {r["id"]: r for r in _chapter_rows()}
    paused = _paused_series_ids()
    cands = []
    for pid, p in pending.items():
        r = rows.get(pid)
        if not r:
            continue
        pdir = project_dir_for(pid)
        try:
            sid, _s, n, meta = _series_ident(pdir)
            if meta.get("kind") == "range":
                a_, e_ = int(meta["chapters_start"]), int(meta["chapters_end"])
            else:
                a_ = e_ = n
        except Exception:  # noqa — an unreadable project is never approved
            continue
        cands.append({"project": pid, "name": p["name"], "sid": sid, "start": a_, "end": e_,
                      "range": meta.get("kind") == "range", "singles_ok": singles_may_post(),
                      "mtime": p.get("mtime"), "status_key": (r.get("status") or {}).get("key"),
                      "review_status": p.get("review_status"), "paused": bool(sid and sid in paused)})
    try:
        limit = max(1, int(os.environ.get("AUTO_APPROVE_PER_PASS", "10")))
    except ValueError:
        limit = 10
    picks, skipped = _aa.pick(cands, limit)
    approved = []
    for c in picks:
        pid, name = c["project"], c["name"]
        pdir = project_dir_for(pid)
        md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
        why = _channel_guard(pdir, list(md.get("targets") or []))
        if why:
            skipped[pid] = why
            continue
        if not apply:
            approved.append(pid)
            continue
        try:
            if c["review_status"] == "approved":
                added, _skip = _pq.add(root, [{"project": pid, "name": name}])
                if not added:
                    continue
            else:
                api_review_save(ReviewIn(project=pid, name=name, status="approved", notes=AUTO_APPROVE_NOTE))
        except HTTPException as e:
            skipped[pid] = str(e.detail)
            continue
        except Exception as e:  # noqa — one video must not stop the rest
            skipped[pid] = f"{type(e).__name__}: {str(e)[:200]}"
            continue
        approved.append(pid)
        _ev("publish", f"{_pretty(pid)}: approved automatically (review sheet is off) → on the posting "
                       "schedule; the checks run before it uploads", "ok")
    if apply:
        fresh = 0
        for pid, why in skipped.items():
            key = (pid, why)
            if now - _AA_NOTED.get(key, 0) < 24 * 3600:
                continue
            _AA_NOTED[key] = now
            fresh += 1
            _ev("publish", f"{_pretty(pid)}: not approved automatically — {why}", "info")
        if approved or fresh:
            print(f"[auto-approve] approved {len(approved)}: {', '.join(approved) or '-'}; "
                  f"left {len(skipped)}: " + "; ".join(f"{k} ({v[:80]})" for k, v in sorted(skipped.items())),
                  flush=True)
    return {"on": True, "approved": approved, "skipped": skipped}


@app.get("/api/posting/auto_approve")
def api_posting_auto_approve():
    """Read-only: what the auto-approve step would do now (nothing is approved)."""
    return _auto_approve_pass(apply=False)


@app.get("/api/posting/daily")
def api_posting_daily(day: str = ""):
    """The daily posting summaries (newest first), or one day's, built now if not saved yet."""
    import daily_summary as _ds
    import ingest as _i
    saved = _ds.load(_i.PROJECTS)
    if day:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise HTTPException(400, "day must be YYYY-MM-DD")
        return saved.get(day) or _ds.build(_pq.load(_i.PROJECTS)["items"], day, _targets_of, _channel_name)
    return {"summaries": [saved[k] for k in sorted(saved, reverse=True)]}


class PostingStopIn(BaseModel):
    project: str
    name: str


@app.post("/api/posting/stop")
def api_posting_stop(body: PostingStopIn):
    """Stop a video that is uploaded but not public yet: it is made private on YouTube with
    its publish time cleared, then read back from YouTube. A video already public is not
    touched (say so); one still in the queue is taken out with the queue's Remove."""
    import ingest as _i
    import upload_post as _up
    pdir = project_dir_for(body.project)
    name = os.path.basename(body.name)
    rec = (load_publishes(pdir) or {}).get(name) or {}
    now = time.time()
    out = []
    for r in rec.get("results") or []:
        acct = r.get("account_id") or ""
        user, _, net = acct.partition(":")
        if net != "youtube":
            continue
        vid = _up.youtube_video_id(r.get("url") or "")
        public_at = float(r.get("public_at") or rec.get("publish_at") or 0)
        if not vid:
            out.append({"channel": acct, "stopped": False, "why": "no YouTube link recorded yet (still uploading?)"})
            continue
        if not public_at or public_at <= now:
            out.append({"channel": acct, "video_id": vid, "stopped": False,
                        "why": "already public — not changed (ask to make it private if you want that)"})
            continue
        try:
            _up.youtube_keep_private(user, vid)
            time.sleep(3)
            st = _up.youtube_video_status(user, vid)
        except Exception as e:  # noqa — reported, never hidden
            out.append({"channel": acct, "video_id": vid, "stopped": False, "why": str(e)[:300]})
            continue
        ok = st.get("privacyStatus") == "private" and not st.get("publishAt")
        out.append({"channel": acct, "video_id": vid, "stopped": ok, "youtube_now": st,
                    "why": "" if ok else "YouTube still shows it scheduled — stop it in YouTube Studio"})
        if ok:
            r.update(visibility="stopped", stopped_at=now)
    if any(x["stopped"] for x in out):
        _publish_record(pdir, name, results=rec.get("results"), stopped_at=now)
        for it in _pq.load(_i.PROJECTS)["items"]:
            if it.get("project") == os.path.basename(pdir.rstrip("/")) and it.get("name") == name:
                _pq.mark(_i.PROJECTS, it["id"], stopped_at=now)
    _ev("publish", f"{_pretty(body.project)}: stop before going public — "
                   + "; ".join(f"{x['channel']}: {'stopped' if x['stopped'] else x['why']}" for x in out)
                   if out else f"{_pretty(body.project)}: stop asked, but it has no YouTube upload",
        "ok" if out and all(x["stopped"] for x in out) else "warn")
    return {"project": body.project, "name": name, "results": out,
            "stopped": bool(out) and all(x["stopped"] for x in out)}


class SheetGateIn(BaseModel):
    on: bool


class SheetSyncIn(BaseModel):
    apply: bool = False


@app.get("/api/sheet_gate")
def api_sheet_gate():
    """Read-only: the gate switch, the last sheet check and the change log."""
    import ingest as _i
    d = _sg.load(_i.PROJECTS)
    return {"on": _sg.enabled(_i.PROJECTS), "env_off": _sg.env_off(), "stored_on": d.get("on", True) is not False,
            "set_at": d.get("set_at"), "set_by": d.get("set_by"), "sheet_id": _sg.SHEET_ID, "tab": _sg.TAB,
            "last_sync": d.get("last_sync"), "last_error": _SG_CACHE.get("err"),
            "log_seq": d.get("log_seq", 0), "log": (d.get("log") or [])[-100:],
            "how_to_turn_off": 'POST /api/sheet_gate {"on": false}  (or SHEET_GATE_OFF=1 on Railway)'}


@app.post("/api/sheet_gate")
def api_sheet_gate_set(body: SheetGateIn):
    import ingest as _i
    _sg.set_on(_i.PROJECTS, body.on, by="api")
    _ev("publish", "posting gate (Posting Review sheet) switched " + ("ON" if body.on else
        "OFF — the schedule posts by posting times and queue order again"), "warn")
    return api_sheet_gate()


@app.post("/api/sheet_gate/sync")
def api_sheet_gate_sync(body: SheetSyncIn):
    """Check the sheet now. apply=false: what would happen (no writes). apply=true (gate on):
    apply Approve rows and slots, as the scheduler does on every pass."""
    import ingest as _i
    if body.apply and not _sg.enabled(_i.PROJECTS):
        raise HTTPException(409, "the posting gate is off; only a dry run (apply=false) is possible")
    try:
        rows = _sheet_rows(max_age=0)
    except Exception as e:
        raise HTTPException(502, f"could not read the Posting Review sheet: {_SG_CACHE.get('err') or e}")
    return {"gate_on": _sg.enabled(_i.PROJECTS), **_sheet_sync(apply=body.apply, rows=rows)}


def _studio_drive_row(project, name):
    """A queued video kept in Drive until its slot: its card from the saved
    title, channels and thumbnail (no local file to list). None if Drive
    doesn't hold it."""
    import thumbnail as _tb
    try:
        pdir = project_dir_for(project)
    except HTTPException:
        return None
    if not _queued_in_drive(pdir, name):
        return None
    md = {**publish_defaults(pdir), **(load_publish(pdir).get(name) or {})}
    lab = _project_label(pdir)
    try:
        has_thumb = bool(_tb.path_for(pdir, name))
    except Exception:
        has_thumb = False
    try:
        rs = review_state(pdir, name)
    except Exception:
        rs = {"status": None, "superseded": False}
    return {"project": project, "name": name, "series": lab["series"], "chapter": lab["chapter"],
            "label": lab["title"], "duration": None, "created": None, "mtime": None,
            "expires_in_days": None, "url": None, "review_url": f"/review?project={project}&name={name}",
            "review_status": rs.get("status"), "superseded": rs.get("superseded"),
            "title": md.get("title"), "privacy": md.get("privacy") or "private",
            "targets": md.get("targets") or [],
            "thumb": f"/thumbnail?project={project}&name={name}" if has_thumb else None,
            "last_error": None, "in_drive": True}


@app.get("/api/studio")
def studio_overview():
    """Every export sorted into the studio's lanes: waiting for review, ready to
    post, queued, published (plus failed posts, which go back to Ready)."""
    import ingest as _i
    import thumbnail as _tb
    _close_stale_failures()
    q = _pq.sync(_i.PROJECTS, _pub_status)
    active = {(x["project"], x["name"]): x for x in q["items"] if x["status"] in _pq.ACTIVE}
    exports = list_exports()
    review, ready, queue_rows = [], [], []
    by_key = {}
    for e in exports["exports"]:
        pdir = os.path.join(_i.PROJECTS, e["project"])
        md = {**publish_defaults(pdir), **(load_publish(pdir).get(e["name"]) or {})}
        rec = load_publishes(pdir).get(e["name"]) or {}
        done = [r for r in rec.get("results") or [] if r.get("status") == "published"]
        try:
            has_thumb = bool(_tb.path_for(pdir, e["name"]))
        except Exception:
            has_thumb = False
        row = {"project": e["project"], "name": e["name"], "series": e["series"], "chapter": e["chapter"],
               "label": e["title"], "duration": e["duration"], "created": e["created"], "mtime": e["mtime"],
               "expires_in_days": e["expires_in_days"], "url": e["url"], "review_url": e["review_url"],
               "review_status": e["review_status"], "superseded": e["superseded"],
               "title": md.get("title"), "privacy": md.get("privacy") or "private",
               "targets": md.get("targets") or [],
               "thumb": f"/thumbnail?project={e['project']}&name={e['name']}" if has_thumb else None,
               "last_error": rec.get("error") if rec.get("status") == "failed" else None}
        by_key[(e["project"], e["name"])] = row
        if done or (e["project"], e["name"]) in active:
            continue
        if e["review_status"] == "merged":
            continue
        if e["review_status"] == "approved" and not e["superseded"]:
            ready.append(row)
        else:
            review.append(row)
    sched = _studio.load().get("schedule") or {}
    # A queued video that would be refused gets no planned time and says why,
    # so the schedule shows it before its slot comes (owner, 2026-10-07).
    blocked = {}
    pins, holds = _gate_display()
    for x in q["items"]:
        if x["status"] == "queued" and x["id"] in holds:
            blocked[x["id"]] = "held by the Posting Review sheet: " + holds[x["id"]]
            continue
        if x["status"] == "queued":
            try:
                b = _local_post_blockers(x["project"], x["name"])
            except Exception:
                b = []
            has_earlier, earlier_item = _pq.has_unposted_earlier_chapter(x, q["items"])
            if has_earlier:
                b.append(f"Waiting for earlier chapter ({earlier_item.get('project')}) to post first")
            if b:
                blocked[x["id"]] = "; ".join(b)
    try:
        plan = _pq.planned(sched, q, time.time(),
                           lambda x: [] if x["id"] in blocked else _targets_of(x), pins=pins)
    except Exception:
        plan = {}
    for x in q["items"]:
        if x["status"] in _pq.ACTIVE or (x["status"] == "failed" and time.time() - x["updated_at"] < 7 * 86400):
            r = dict(by_key.get((x["project"], x["name"])) or _studio_drive_row(x["project"], x["name"]) or
                     {"project": x["project"], "name": x["name"], "label": x["name"], "missing": True})
            r.update(qid=x["id"], qstatus=x["status"], qerror=x.get("error"), added_at=x.get("added_at", 0),
                     planned=plan.get(x["id"]), blocked=blocked.get(x["id"]))
            queue_rows.append(r)
    return {"review": review, "ready": ready, "queue": queue_rows, "published": _studio_published(),
            "retention_days": exports["retention_days"],
            "can_undo_order": bool(q.get("prev_order")),
            "undo_label": _pq.undo_label(q),
            "schedule": {"enabled": bool(sched.get("enabled")), "times": sched.get("times"),
                         "per_channel_per_day": sched.get("per_channel_per_day"),
                         "next": _pq.next_slot(sched, time.time()),
                         "last": (q.get("slots_done") or {})},
            "yt_stats": __import__("yt_api").configured()}


def _studio_published():
    import ingest as _i
    out = []
    try:
        pids = [p for p in os.listdir(_i.PROJECTS) if not p.startswith("_")]
    except OSError:
        pids = []
    for pid in pids:
        pdir = os.path.join(_i.PROJECTS, pid)
        if not os.path.isdir(pdir):
            continue
        pubs = load_publishes(pdir)
        if not pubs:
            continue
        label = _project_label(pdir)
        store = load_publish(pdir)
        for name, rec in pubs.items():
            ok = [r for r in rec.get("results") or [] if r.get("status") == "published"]
            if not ok:
                continue
            md = store.get(name) or {}
            out.append({"project": pid, "name": name, "label": label["title"], "series": label["series"],
                        "chapter": label["chapter"], "title": md.get("title") or label["title"],
                        "privacy": md.get("privacy") or "private",
                        "at": max((r.get("published_at") or 0) for r in ok) or rec.get("ended_at"),
                        "posts": [{"account_id": r.get("account_id"), "username": r.get("username"),
                                   "url": _post_url({"post_url": r.get("url"), "platform_post_id": r.get("platform_post_id")},
                                                    r.get("network") or "youtube"),
                                   "video_id": _yt_id(r.get("url")) or (r.get("platform_post_id")
                                                                       if (r.get("network") or "youtube") == "youtube" else None),
                                   # hold window (owner, 2026-12-15): scheduled until public_at, can be stopped
                                   "visibility": r.get("visibility"), "public_at": r.get("public_at")}
                                  for r in ok],
                        "partial": len(ok) < len(rec.get("results") or [])})
    out.sort(key=lambda x: -(x["at"] or 0))
    return out


class StudioQueueIn(BaseModel):
    items: list[dict]
    targets: list[str] | None = None
    privacy: str | None = None


@app.post("/api/studio/queue")
def studio_queue_add(body: StudioQueueIn):
    """Send approved exports to the posting queue. Channels/privacy picked once
    are saved onto each video's publish details (its own page can still change them)."""
    import ingest as _i
    if body.privacy is not None and body.privacy not in ("private", "unlisted", "public"):
        raise HTTPException(400, "privacy must be private, unlisted or public")
    entries = []
    for it in body.items[:50]:
        pdir = project_dir_for(str(it.get("project") or ""))
        name = os.path.basename(str(it.get("name") or ""))
        if not name.endswith(".mp4") or not os.path.exists(os.path.join(pdir, "exports", name)):
            raise HTTPException(404, f"no export {name!r} in {it.get('project')!r}")
        rv = review_state(pdir, name)
        if rv["status"] != "approved" or rv["superseded"]:
            raise HTTPException(409, f"{name} is not approved in Video review yet")
        if body.targets is not None or body.privacy is not None:
            store = load_publish(pdir)
            md = {**publish_defaults(pdir), **(store.get(name) or {})}
            if body.targets is not None:
                md["targets"] = [t for t in body.targets if isinstance(t, str)]
            if body.privacy is not None:
                md["privacy"] = body.privacy
            store[name] = md
            save_publish(pdir, store, actor="owner", why="channels / privacy set when queued")
        entries.append({"project": os.path.basename(pdir.rstrip("/")), "name": name})
    added, skipped = _pq.add(_i.PROJECTS, entries)
    for a in added:
        _ev("publish", f"queued for posting: {_pretty(a['project'])}")
    return {"ok": True, "added": added, "skipped": skipped}


class StudioItemIn(BaseModel):
    id: str


@app.post("/api/studio/queue/remove")
def studio_queue_remove(body: StudioItemIn):
    import ingest as _i
    try:
        it = _pq.remove(_i.PROJECTS, body.id)
    except KeyError:
        raise HTTPException(404, "no such queue item")
    except ValueError as e:
        raise HTTPException(409, str(e))
    _ev("publish", f"taken off the posting queue: {_pretty(it['project'])}")
    return {"ok": True, "item": it}


class StudioOrderIn(BaseModel):
    ids: list[str]


@app.post("/api/studio/queue/reorder")
def studio_queue_reorder(body: StudioOrderIn):
    import ingest as _i
    return {"ok": True, "order": _pq.reorder(_i.PROJECTS, body.ids)}


@app.post("/api/studio/queue/post")
def studio_queue_post(body: StudioItemIn, publish_at: float | None = None):
    """Post one queued video now (the same checked publish job as Video review).
    The schedule passes publish_at: uploaded now as private, live on YouTube at that time."""
    import ingest as _i
    it = next((x for x in _pq.load(_i.PROJECTS)["items"] if x["id"] == body.id), None)
    if it is None:
        raise HTTPException(404, "no such queue item")
    if it["status"] not in ("queued", "failed"):
        raise HTTPException(409, f"this item is {it['status']}")
    _restore_for_post(it["project"], it["name"])
    r = os_publish(PublishNowIn(project=it["project"], name=it["name"], publish_at=publish_at))
    sched = _studio.load().get("schedule") or {}
    _pq.ensure_posting(_i.PROJECTS, it["project"], it["name"], r.get("job"),
                       day=_pq._local(time.time(), sched.get("tz")).strftime("%Y-%m-%d"))
    _ev("publish", f"posting {_pretty(it['project'])} ({r.get('privacy')})")
    return {"ok": True, "job": r.get("job"), "privacy": r.get("privacy")}


class QueueShuffleIn(BaseModel):
    mode: str = "round_robin"


def _series_of_row(x):
    try:
        return _project_label(project_dir_for(x["project"]))["series"] or x["project"].rsplit("_", 1)[0]
    except Exception:
        return x["project"].rsplit("_", 1)[0]


@app.post("/api/studio/queue/shuffle")
def studio_queue_shuffle(body: QueueShuffleIn):
    """🔀 Mix & Shuffle the scheduled videos (Scrapper's SocialPilot), with Undo."""
    import ingest as _i
    try:
        ids = _pq.shuffle(_i.PROJECTS, body.mode, _series_of_row)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _ev("publish", f"posting order mixed ({body.mode.replace('_', ' ')}, {len(ids)} videos)")
    return {"ok": True, "order": ids}


@app.post("/api/studio/queue/undo")
def studio_queue_undo():
    import ingest as _i
    try:
        _pq.undo_order(_i.PROJECTS)
    except ValueError as e:
        raise HTTPException(409, str(e))
    _ev("publish", "posting order: last change undone")
    return {"ok": True}


@app.post("/api/studio/queue/top")
def studio_queue_top(body: StudioItemIn):
    """⏫ Post next: first in line, so it takes the next posting time."""
    import ingest as _i
    try:
        it = next((x for x in _pq.load(_i.PROJECTS)["items"] if x["id"] == body.id), None)
        _pq.to_top(_i.PROJECTS, body.id, _pretty(it["project"]) if it else "")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


class StudioBulkIn(BaseModel):
    action: str                    # approve | back | remove | post_now | channels | seo | requeue | edit
    items: list[dict]              # [{project, name, qid?}]
    targets: list[str] = []        # for "channels"
    # for "edit" (Scrapper's Mass Edit): only the fields given are changed
    title: str | None = None
    description: str | None = None
    tags: list[str] | str | None = None
    privacy: str | None = None


def _redo_seo(project, name):
    """New suggestions with the current research and title format, applied to
    title, description and tags (the owner asked for it explicitly)."""
    try:
        api_seo_generate(SeoGenIn(project=project, name=name))
        for field in ("title", "description", "tags"):
            try:
                api_seo_apply(SeoApplyIn(project=project, name=name, field=field))
            except HTTPException:
                pass
        _ev("publish", f"{_pretty(project)}: SEO redone — title, description and tags refreshed", "ok")
    except Exception as e:  # noqa
        _ev("publish", f"{_pretty(project)}: SEO redo failed — {str(e)[:150]}", "warn")


@app.post("/api/studio/bulk")
def studio_bulk(body: StudioBulkIn):
    """Do one thing to many videos at once (SocialPilot's bulk bar). Each item
    gets its own result; one failure never stops the rest."""
    if body.action not in ("approve", "back", "remove", "post_now", "channels", "seo", "requeue", "edit"):
        raise HTTPException(400, "action must be approve, back, remove, post_now, channels, seo, requeue or edit")
    if body.action == "edit" and body.privacy is not None and body.privacy not in YT_PRIVACY:
        raise HTTPException(400, f"privacy must be one of {', '.join(YT_PRIVACY)}")
    done, failed = [], []
    for it in body.items[:100]:
        pid, name, qid = it.get("project"), it.get("name"), it.get("qid")
        try:
            if body.action == "approve":
                pdir = project_dir_for(pid)
                notes = (load_reviews(pdir).get(os.path.basename(name or "")) or {}).get("notes", "")
                api_review_save(ReviewIn(project=pid, name=name, status="approved", notes=notes))
            elif body.action == "back":
                queue_back_to_review(QueueBackIn(project=pid, name=name))
            elif body.action == "remove":
                import ingest as _i
                _pq.remove(_i.PROJECTS, qid)
            elif body.action == "post_now":
                studio_queue_post(StudioItemIn(id=qid))
            elif body.action == "channels":
                pdir = project_dir_for(pid)
                store = load_publish(pdir)
                md = {**publish_defaults(pdir), **(store.get(name) or {})}
                md["targets"] = [t for t in body.targets if isinstance(t, str)]
                store[name] = md
                save_publish(pdir, store, actor="owner", why="channels changed for the selected videos")
            elif body.action == "seo":
                threading.Thread(target=_redo_seo, args=(pid, name), daemon=True).start()
            elif body.action == "requeue":
                # Scrapper's "back to the line": a failed post waits for the next free slot
                import ingest as _i
                if not qid or not _pq.requeue(_i.PROJECTS, qid):
                    raise HTTPException(409, "only a failed or removed video can go back in line")
            elif body.action == "edit":
                pdir = project_dir_for(pid)
                store = load_publish(pdir)
                md = {**publish_defaults(pdir), **(store.get(name) or {})}
                if body.title is not None and body.title.strip():
                    md["title"] = body.title.strip()[:YT_TITLE_MAX]
                if body.description is not None and body.description.strip():
                    md["description"] = body.description.strip()[:YT_DESC_MAX]
                if body.tags is not None:
                    tg = body.tags if isinstance(body.tags, list) else str(body.tags).split(",")
                    tg = [t.strip() for t in tg if t and t.strip()]
                    if tg:
                        md["tags"] = tg
                if body.privacy is not None:
                    md["privacy"] = body.privacy
                store[name] = md
                save_publish(pdir, store, actor="owner", why="details edited for the selected videos")
            else:
                raise HTTPException(400, "unknown action")
            done.append({"project": pid, "name": name})
        except HTTPException as e:
            failed.append({"project": pid, "name": name, "reason": str(e.detail)[:200]})
        except Exception as e:  # noqa
            failed.append({"project": pid, "name": name, "reason": str(e)[:200]})
    _ev("publish", f"bulk {body.action}: {len(done)} done" + (f", {len(failed)} not" if failed else ""))
    return {"ok": True, "done": done, "failed": failed}


class StudioStatsIn(BaseModel):
    video_ids: list[str]


@app.post("/api/studio/stats")
def studio_stats(body: StudioStatsIn):
    """YouTube views/likes for published videos (1 quota unit per 50 ids)."""
    import yt_api
    if not yt_api.configured():
        raise HTTPException(409, "no YouTube API key is configured")
    ids = [v for v in body.video_ids if isinstance(v, str) and len(v) == 11][:50]
    try:
        st = yt_api.Client().video_stats(ids)
    except Exception as e:
        raise HTTPException(502, str(e)[:300])
    return {"stats": {k: {"views": v["views"], "likes": v["likes"]} for k, v in st.items()}}


class StudioSettingsIn(BaseModel):
    export_speed: float | None = None
    title_template: str | None = None
    music_credit: str | None = None            # spec 10 C2
    publish: dict | None = None
    schedule: dict | None = None


@app.post("/api/settings")
def settings_save(body: StudioSettingsIn):
    try:
        before, after = _studio.update(body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))
    sch = after.get("schedule") or {}
    _ev("settings", f"settings saved: export {after['export_speed']}x, publish to "
                    f"{', '.join(after['publish']['targets']) or 'nobody'} as {after['publish']['privacy']}; "
                    f"posting schedule {'ON at ' + ', '.join(sch.get('times') or []) if sch.get('enabled') else 'off'}; "
                    f"title format “{after.get('title_template')}”")
    return {"ok": True, "before": before, "settings": after}


class JobResumeIn(BaseModel):
    job_id: str


def _changed_panels(pdir):
    """Panels the describe safety check stopped on (panel-describe/run.py
    writes descriptions.json.cache.json "needs_review"): good descriptions
    whose crop image, model, prompt or code no longer match. None when the
    chapter is not blocked on that. Owner, 2026-11-01: Dark Mage 110 stuck on
    2 panels re-cut after a restart, with no way past it from the site."""
    rep = _read_json(os.path.join(pdir, "descriptions.json.cache.json")) or {}
    if rep.get("status") != "needs_review":
        return None
    recs = {r.get("panel_id"): r for r in (_read_json(os.path.join(pdir, "descriptions.json")) or [])
            if isinstance(r, dict)}
    ids = sorted(os.path.splitext(f)[0] for f, st in (rep.get("panels") or {}).items()
                 if st != "current" and (recs.get(os.path.splitext(f)[0]) or {}).get("ok"))
    if not ids:
        return None
    per = usage._gemini_call_cost(os.environ.get("PIPELINE_MODEL", "gemini-3.8-flash"))
    return {"panels": ids, "n": len(ids), "est_usd": round(per * len(ids), 3)}


class RedescribeIn(BaseModel):
    project: str


@app.post("/api/chapter/redescribe-changed")
def chapter_redescribe_changed(body: RedescribeIn):
    """Owner-confirmed: drop the descriptions of the panels the safety check
    stopped on (old file kept as descriptions.json.previous-<id>.json) and
    resume the chapter, so only those panels are described again."""
    import uuid
    pdir = project_dir_for(body.project)
    ch = _changed_panels(pdir)
    if not ch:
        raise HTTPException(409, "this chapter is not waiting on changed panels")
    ing, _u = _ingest_by_project()
    ij = ing.get(body.project) or {}
    if ij.get("status") != "error" or not ij.get("job"):
        raise HTTPException(409, f"the chapter is {ij.get('status') or 'not being made'} — nothing to re-describe")
    path = os.path.join(pdir, "descriptions.json")
    recs = _read_json(path) or []
    backup = f"{path}.previous-{uuid.uuid4().hex}.json"
    shutil.copy2(path, backup)
    drop = set(ch["panels"])
    keep = [r for r in recs if not (isinstance(r, dict) and r.get("panel_id") in drop)]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(keep, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    r = jobs_resume(JobResumeIn(job_id=ij["job"]))
    return {**r, "panels": ch["panels"], "est_usd": ch["est_usd"], "backup": os.path.basename(backup)}


@app.post("/api/jobs/resume")
def jobs_resume(body: JobResumeIn):
    """Resume a stopped, failed, restart-cut or cap-paused job.

    Ingest: re-queued under the same record, reusing every cached stage.
    Approve/render (finalize): re-run for the open project — clips already
    rendered are kept, so it continues where it stopped."""
    rec = INGEST.get(body.job_id) or _load_ingest(body.job_id)
    if rec is not None:
        if rec.get("status") not in ("cancelled", "error", "budget_paused", "interrupted", "held"):
            raise HTTPException(409, f"job is {rec.get('status')} — nothing to resume")
        if rec.get("status") == "budget_paused":
            spent, cap = _ap_deps()["spend"]()
            if spent >= cap:
                raise HTTPException(409, f"today's spend cap is reached (${spent:.2f} of "
                                         f"${cap:.2f}) — it resumes by itself after midnight ET")
        if _line_count() >= LINE_MAX:
            INGEST[body.job_id] = dict(rec)
            _hold(body.job_id, f"resumed by you — waiting its turn (at most {LINE_MAX} chapters at once); it starts by itself")
            return {"ok": True, "job": body.job_id, "kind": "ingest", "held": True}
        _enqueue_ingest(rec.get("url", ""), False, rec.get("engine", "gemini"),
                        rec.get("variant", ""), rec.get("direct_speech"),
                        job_id=body.job_id, why="resumed by you")
        _autopilot.set_status_for_job(_ingest_mod.PROJECTS, body.job_id, "queued")
        return {"ok": True, "job": body.job_id, "kind": "ingest"}
    j = JOBS.get(body.job_id)
    if j is None:
        try:
            j = json.load(open(os.path.join(_jobs_dir(), f"render_{body.job_id}.json")))
        except (OSError, ValueError):
            j = None
    if j is None:
        raise HTTPException(404, "unknown job")
    if j.get("type") != "finalize":
        raise HTTPException(400, "only ingests and approve-renders can be resumed here")
    if j.get("status") not in ("cancelled", "error"):
        raise HTTPException(409, f"job is {j.get('status')} — nothing to resume")
    if j.get("project") != get_active_project_id():
        raise HTTPException(409, f"open {j.get('project')} first (Projects → Open), then resume")
    r = storyboard_approve(ApproveIn(approved=True))
    return {"ok": True, "job": r.get("job"), "kind": "finalize"}


class ArchiveIn(BaseModel):
    id: str
    action: str          # archive | unarchive | keep


@app.post("/api/projects/archive")
def project_archive_action(body: ArchiveIn):
    import ingest
    pid = body.id
    if not pid or "/" in pid or ".." in pid or pid.startswith("_"):
        raise HTTPException(400, "bad project id")
    pdir = os.path.join(ingest.PROJECTS, pid)
    if not os.path.isdir(pdir):
        raise HTTPException(404, "unknown project")
    if body.action == "archive":
        rec = _archive.archive(pdir, "by you")
    elif body.action == "unarchive":
        rec = _archive.unarchive(pdir)
    elif body.action == "keep":
        try:
            rec = _archive.keep(pdir)
        except ValueError as e:
            raise HTTPException(409, str(e))
    else:
        raise HTTPException(400, "action must be archive, unarchive or keep")
    _autopilot.audit("project_" + body.action, project=pid)
    return {"ok": True, "id": pid, "archive": _archive.view(pdir)}


# -----------------------------------------------------------------
# Scrapper-Grade Studio, Disaster Recovery, Control, and Ops Routes
# -----------------------------------------------------------------
import db as _db
import backup as _backup_mod
import control as _control_mod
import queue_manager as _qm
import space as _space_mod
import cleanup as _clean_mod
import undo as _undo_mod


# --- Process Control & Zombie Prevention ---
@app.get("/api/control/jobs")
def api_control_jobs():
    return _control_mod.list_jobs()


@app.post("/api/control/jobs/{job_id}/stop")
def api_control_stop(job_id: str):
    try:
        j = _control_mod.request_stop(job_id)
        return {"ok": True, "job": j.public()}
    except KeyError:
        raise HTTPException(404, "Job not found")


# --- Mathematical Pacing Engine & Runway Meter ---
@app.get("/api/schedule")
def api_get_schedule():
    with _db.SessionLocal() as s:
        return _qm.get_schedule_info(s)


@app.post("/api/schedule")
def api_post_schedule(body: dict):
    with _db.SessionLocal() as s:
        try:
            saved = _qm.save_schedule(s, body)
            return {"ok": True, "schedule": saved}
        except ValueError as exc:
            raise HTTPException(400, str(exc))


# --- Universal Undo Stack ---
@app.get("/api/undo/{scope}/stack")
def api_undo_stack(scope: str):
    with _db.SessionLocal() as s:
        return {"scope": scope, "stack": _undo_mod.stack(s, scope)}


@app.post("/api/undo/{scope}")
def api_undo_pop(scope: str):
    with _db.SessionLocal() as s:
        try:
            label = _undo_mod.undo(s, scope)
            return {"ok": True, "undone": label, "stack": _undo_mod.stack(s, scope)}
        except _undo_mod.NothingToUndo as exc:
            raise HTTPException(400, str(exc))


# --- Disk Quota & Volume Hygiene ---
@app.get("/api/space")
def api_space():
    return _space_mod.get_disk_usage()


@app.post("/api/space/cleanup")
def api_space_cleanup():
    with _db.SessionLocal() as s:
        return _clean_mod.run_full_sweep(s)


app.mount("/", StaticFiles(directory=os.path.join(HERE, "static"), html=True), name="static")
