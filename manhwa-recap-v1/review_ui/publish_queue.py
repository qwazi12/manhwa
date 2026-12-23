"""📺 Publishing Studio's posting queue (owner plan, 2026-10-04, step 4).

An ordered list of approved exports waiting to be posted. Posting itself is
the existing publish job (`/api/publishing/publish`): the queue only remembers
WHAT goes next, for which channels, and what happened. Until the posting
schedule (step 5) exists and is switched on, every post is a button press.

A queued export is exempt from the 7-day export cleanup until it is posted or
removed, or a later post would find its file gone (Scrapper's "exempt from
retention" lesson).

One JSON file on the volume: `projects/_post_queue.json`.
"""

import json
import os
import threading
import time
import uuid

NAME = "_post_queue.json"
ACTIVE = ("queued", "posting")
_lock = threading.Lock()


def _path(root):
    return os.path.join(root, NAME)


def load(root):
    try:
        with open(_path(root), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("items"), list):
            return d
    except (OSError, ValueError, AttributeError):
        pass
    return {"items": []}


def _save(root, d):
    tmp = _path(root) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, _path(root))


def _find(d, item_id):
    return next((x for x in d["items"] if x["id"] == item_id), None)



def has_unposted_earlier_chapter(item, items):
    """Chapter Sequential Guard: returns (True, earlier_item) if an earlier chapter
    of the same series exists in the queue and has not been posted yet."""
    ser, ch = series_chapter(item.get("project"))
    if not ser or ch is None:
        return False, None
    for other in items:
        if other.get("id") == item.get("id"):
            continue
        o_ser, o_ch = series_chapter(other.get("project"))
        if o_ser == ser and o_ch is not None and o_ch < ch:
            if other.get("status") in ("queued", "posting", "failed", "paused"):
                return True, other
    return False, None

def series_chapter(project):
    """('series-slug', 81.0) from a project id like 'series-slug_81' (versions
    like '_81-v2' count as 81); (None, None) when it isn't a chapter id."""
    import re
    m = re.match(r"^(.*)_(\d+(?:\.\d+)?)(?:-v\d+)?$", project or "")
    return (m.group(1), float(m.group(2))) if m else (None, None)


def _is_single(root, project):
    """True for a single-chapter project while single chapters may not post."""
    if os.environ.get("SINGLES_TO_POST", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    try:
        with open(os.path.join(root, project, "project.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return False          # unreadable: the approval step already refused it if it was a single
    return isinstance(meta, dict) and meta.get("kind") != "range"


def add(root, entries):
    """Queue exports. Idempotent: one already queued, posting or posted is skipped.
    Returns (added, skipped) lists of {project, name}."""
    added, skipped = [], []
    with _lock:
        d = load(root)
        for e in entries:
            import qa_project_policy as policy
            if policy.restricted(os.path.join(root, e["project"])):
                skipped.append({"project": e["project"], "name": e["name"], "reason": policy.REASON})
                continue
            if _is_single(root, e["project"]):
                # owner, 2026-12-21: only merged videos go to Ready to post (SINGLES_TO_POST=1 undoes)
                skipped.append({"project": e["project"], "name": e["name"],
                                "reason": "a single chapter: only merged videos go to Ready to post"})
                continue
            key = (e["project"], e["name"])
            if any((x["project"], x["name"]) == key and x["status"] in ACTIVE + ("posted",)
                   for x in d["items"]):
                skipped.append({"project": e["project"], "name": e["name"]})
                continue
            now = time.time()
            row = {"id": uuid.uuid4().hex[:10], "project": e["project"], "name": e["name"],
                   "status": "queued", "added_at": now, "updated_at": now, "job": None, "error": None}
            # Owner, 2026-10-07: a series posts in chapter order. A chapter goes
            # in just before any LATER chapter of the same series already waiting
            # (approving ch.81 after ch.93 still posts ch.81 first).
            ser, ch = series_chapter(e["project"])
            at = next((i for i, x in enumerate(d["items"]) if x["status"] == "queued" and ser
                       and series_chapter(x["project"])[0] == ser
                       and (series_chapter(x["project"])[1] or 0) > (ch or 0)), None)
            if at is None:
                d["items"].append(row)
            else:
                d["items"].insert(at, row)
            added.append({"project": e["project"], "name": e["name"]})
        if added:
            _save(root, d)
    return added, skipped


def remove(root, item_id):
    """Take an item off the queue (kept in the file as 'removed' for the record)."""
    with _lock:
        d = load(root)
        it = _find(d, item_id)
        if it is None:
            raise KeyError(item_id)
        if it["status"] == "posting":
            raise ValueError("this video is being posted right now — stop it from the jobs bar")
        if it["status"] in ("queued", "failed"):
            it.update(status="removed", updated_at=time.time())
            _save(root, d)
        return it


def reorder(root, ids):
    """Put queued items in the given order; anything not listed keeps its place after them."""
    with _lock:
        d = load(root)
        queued = [x for x in d["items"] if x["status"] == "queued"]
        pos = {i: n for n, i in enumerate(ids)}
        was = {x["id"]: n for n, x in enumerate(queued)}
        queued.sort(key=lambda x: pos.get(x["id"], len(ids) + was[x["id"]]))
        rest = [x for x in d["items"] if x["status"] != "queued"]
        d["items"] = queued + rest
        _save(root, d)
        return [x["id"] for x in queued]


def mark(root, item_id, **fields):
    with _lock:
        d = load(root)
        it = _find(d, item_id)
        if it is None:
            raise KeyError(item_id)
        it.update(fields, updated_at=time.time())
        _save(root, d)
        return it


def requeue(root, item_id):
    """Scrapper's "back to the line": a failed video goes back in the queue
    (status queued, error cleared) and takes the next free slot."""
    with _lock:
        d = load(root)
        it = _find(d, item_id)
        if not it or it["status"] not in ("failed", "removed"):
            return None
        it.update(status="queued", error=None, job=None, updated_at=time.time())
        _save(root, d)
        return it


def drop_stale_failures(root, latest_export):
    """A failed row for a video that was re-rendered since (the chapter has a
    newer export) is closed, so the chapter isn't in Errors AND Needs review at
    once. latest_export(project) -> the newest export's name or None."""
    n = 0
    with _lock:
        d = load(root)
        for it in d["items"]:
            if it["status"] == "failed":
                newest = latest_export(it["project"])
                if newest and newest != it["name"]:
                    it.update(status="removed", error=(it.get("error") or "") + " [replaced by a new render]",
                              updated_at=time.time())
                    n += 1
        if n:
            _save(root, d)
    return n


def ensure_posting(root, project, name, job, day=None):
    """Every publish goes through a queue row (owner, 2026-10-04: a video posted
    from Video review stayed 'queued' and the schedule tried it again). Marks
    the video's open row as posting, or creates one."""
    with _lock:
        d = load(root)
        it = next((x for x in d["items"] if (x["project"], x["name"]) == (project, name)
                   and x["status"] in ("queued", "failed", "posting")), None)
        now = time.time()
        if it is None:
            it = {"id": uuid.uuid4().hex[:10], "project": project, "name": name, "added_at": now}
            d["items"].append(it)
        it.update(status="posting", job=job, error=None, updated_at=now)
        if day:
            it["posted_day"] = day
        _save(root, d)
        return it


def protected(root):
    """(project, name) pairs the export cleanup must not delete."""
    return {(x["project"], x["name"]) for x in load(root)["items"] if x["status"] in ACTIVE}


def sync(root, publish_status):
    """Settle 'posting' items from the publish record.
    publish_status(project, name) -> the publishes.json record or None."""
    changed = False
    with _lock:
        d = load(root)
        for it in d["items"]:
            if it["status"] not in ("posting", "queued", "failed"):
                continue
            try:
                rec = publish_status(it["project"], it["name"]) or {}
            except Exception:
                continue
            st = rec.get("status")
            err = rec.get("error") or "; ".join(
                r.get("error") or "" for r in rec.get("results") or [] if r.get("error"))
            if (st == "failed" and it["status"] in ("posting", "failed") and is_quota_error(err or it.get("error"))
                    and int(it.get("quota_retries") or 0) < QUOTA_RETRIES
                    and not any(r.get("status") == "published" for r in rec.get("results") or [])):
                # Upload-Post's shared YouTube allowance was used up: not the video's fault.
                # Back in line for the next free slot after the reset; nothing goes to
                # YouTube before then.
                now = time.time()
                it.update(status="queued", error=None, job=None, updated_at=now,
                          quota_retries=int(it.get("quota_retries") or 0) + 1,
                          last_error=str(err or it.get("error") or "")[:300], quota_at=now)
                d["youtube_hold_until"] = max(float(d.get("youtube_hold_until") or 0),
                                              next_quota_reset(rec.get("ended_at") or now))
                changed = True
                continue
            if it["status"] != "posting" and st != "published":
                continue            # only a confirmed post settles a waiting row
            if st == "published":
                it.pop("quota_retries", None)
                it.update(status="posted", posted_at=rec.get("ended_at") or time.time(),
                          urls=[r.get("url") for r in rec.get("results") or [] if r.get("url")])
            elif st in ("failed", "cancelled", "partial"):
                it.update(status="failed" if st != "partial" else "posted",
                          error=rec.get("error") or "; ".join(
                              r.get("error") or "" for r in rec.get("results") or [] if r.get("error")) or st)
            else:
                continue
            it["updated_at"] = time.time()
            changed = True
        if changed:
            _save(root, d)
    return d


# ------------------------------------------------ posting schedule (step 5)
# Owner, 2026-10-04: built but OFF by default; when on, each daily time slot
# (operator timezone, Eastern by default) posts the next queued video, never
# more than `per_channel_per_day` posts to any one channel in a local day.

def _local(now, tz):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(now, ZoneInfo(tz or "America/New_York"))


# Owner rule, 2026-11-07 (HEAD_RULES_20261107T1345Z): every video goes live at
# HH:00 ET. Uploads are 1 GB+, so the upload starts UPLOAD_LEAD_MIN before the
# slot as private with YouTube's scheduled publish time set to exactly HH:00:00.
# A slot whose upload can't start UPLOAD_MIN_LEAD_MIN ahead is missed: nothing
# posts between slots and there are no catch-up bursts; the video simply takes
# the next free top-of-hour slot. One upload per channel at a time.
UPLOAD_LEAD_MIN = 90
UPLOAD_MIN_LEAD_MIN = 45


def _slot_epoch(day, t, tz):
    from datetime import datetime
    h, m = (int(v) for v in t.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=tz).timestamp()


def _hour_times(sched):
    """Only on-the-hour times are posting slots (a stored 10:30 never fires)."""
    return sorted(t for t in (sched or {}).get("times") or [] if str(t).endswith(":00"))


def _leads(sched):
    lead = int((sched or {}).get("upload_lead_min") or UPLOAD_LEAD_MIN)
    return lead * 60, min(int((sched or {}).get("upload_min_lead_min") or UPLOAD_MIN_LEAD_MIN), lead) * 60


# Owner, 2026-12-23 ("post consistently to both accounts"): every YouTube upload goes
# through Upload-Post's own Google project, whose daily YouTube upload allowance is
# shared by all Upload-Post customers. It resets at midnight Pacific and on Dec 22 was
# used up by about 11:40 AM ET, so the 3 PM and 10 PM uploads (4 hours ahead) failed
# and a late retry went public at once, hours off its slot. So:
#   * each slot may upload from the reset of the day it goes live (3 AM ET), not only
#     `upload_lead_min` ahead: the whole day uploads in the morning, each video private
#     with YouTube's publish time at its own HH:00 (switch off: schedule
#     upload_from_reset false, or UPLOAD_FROM_RESET=0);
#   * an upload refused for that limit goes back in line (not to Errors) and nothing is
#     sent to YouTube again until the next reset, so no slot is spent on a sure failure.
QUOTA_TZ = "America/Los_Angeles"
QUOTA_GRACE_S = 5 * 60          # start a few minutes after midnight Pacific
QUOTA_RETRIES = 3               # after this many refusals in a row the video goes to Errors
QUOTA_MARKS = ("youtube_project_daily_upload_limit", "daily upload limit")


def quota_reset_before(at):
    """Epoch of the last reset (midnight Pacific) of Upload-Post's shared YouTube upload
    allowance at or before `at`, plus a few minutes' grace."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    loc = datetime.fromtimestamp(at, ZoneInfo(QUOTA_TZ))
    return loc.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + QUOTA_GRACE_S


def next_quota_reset(now):
    """Epoch of the next reset after `now` (with the same grace)."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    loc = datetime.fromtimestamp(now, ZoneInfo(QUOTA_TZ))
    nxt = (loc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    # build midnight from the calendar date so a DST change can't move it to 23:00/01:00
    nxt = datetime(nxt.year, nxt.month, nxt.day, tzinfo=ZoneInfo(QUOTA_TZ))
    return nxt.timestamp() + QUOTA_GRACE_S


def is_quota_error(text):
    t = str(text or "").lower()
    return any(m in t for m in QUOTA_MARKS)


def _from_reset(sched):
    if os.environ.get("UPLOAD_FROM_RESET", "1").strip() == "0":
        return False
    return (sched or {}).get("upload_from_reset", True) is not False


def upload_opens(sched, at):
    """When the upload for a slot that goes live at `at` may start."""
    lead, _min_lead = _leads(sched)
    opens = at - lead
    if _from_reset(sched):
        opens = min(opens, quota_reset_before(at))
    return opens


def youtube_hold(d, now):
    """Epoch until which nothing is sent to YouTube (the shared allowance is used up), or 0."""
    try:
        h = float((d or {}).get("youtube_hold_until") or 0)
    except (TypeError, ValueError):
        return 0
    return h if h > now else 0


def _youtube(tg):
    return any(str(t).endswith("youtube") for t in tg or [])


def _decide_pinned(sched, d, now, targets_of, pins):
    """Posting gate on (sheet_gate.py, owner 2026-11-07): only videos the Posting Review
    sheet lets post, each at ITS sheet slot. pins: {item_id: slot epoch}. No catch-up:
    a pinned slot too close to upload ahead is recorded missed and the video waits for
    a new slot in the sheet."""
    lead, min_lead = _leads(sched)
    since = float(sched.get("enabled_at") or 0)
    tzname = sched.get("tz") or "America/New_York"
    by_id = {x["id"]: x for x in d["items"] if x["status"] == "queued"}
    due = []
    for iid, at in pins.items():
        x = by_id.get(iid)
        if not x or at <= since or now < upload_opens(sched, at) or now >= at:
            continue
        loc = _local(at, tzname)
        day, slot = loc.strftime("%Y-%m-%d"), loc.strftime("%H:%M")
        if slot in set((d.get("slots_done") or {}).get(day, {})):
            continue
        due.append((at, day, slot, x))
    if not due:
        return {"action": "wait", "day": _local(now, tzname).strftime("%Y-%m-%d"),
                "why": "no sheet-approved video is due"}
    at, day, slot, x = min(due, key=lambda t: t[0])
    if now > at - min_lead:
        return {"action": "missed", "slot": slot, "day": day, "publish_at": at, "item": x,
                "why": f"too late to upload {x['project']} ahead for {slot}; it moves to the next free slot"}
    hold = youtube_hold(d, now)
    if hold and _youtube(targets_of(x)):
        return {"action": "wait", "slot": slot, "day": day,
                "why": f"Upload-Post's shared YouTube upload limit is used up until {_label(hold, tzname)}"}
    blocked, earlier = has_unposted_earlier_chapter(x, d["items"])
    if blocked:
        return {"action": "skip", "slot": slot, "day": day,
                "why": f"{x['project']} waits for the earlier chapter {earlier.get('project')}"}
    cap = int(sched.get("per_channel_per_day") or 1)
    used, busy = {}, set()
    for y in d["items"]:
        if y["status"] in ("posted", "posting") and y.get("posted_day") == day:
            for t in targets_of(y):
                used[t] = used.get(t, 0) + 1
        if y["status"] == "posting":
            busy.update(targets_of(y))
    tg = targets_of(x)
    if not tg:
        return {"action": "skip", "slot": slot, "day": day, "why": f"{x['project']} has no channel to post to"}
    if not all(used.get(t, 0) < cap for t in tg):
        return {"action": "skip", "slot": slot, "day": day,
                "why": f"{x['project']} would go over {cap} post(s) per channel on {day}"}
    if any(t in busy for t in tg):
        return {"action": "wait", "slot": slot, "day": day,
                "why": f"{slot} slot: another video is still uploading to this channel"}
    return {"action": "post", "slot": slot, "day": day, "item": x, "publish_at": at,
            "why": f"{slot} slot from the Posting Review sheet, uploading ahead to go live at {slot}:00"}


def decide(sched, d, now, targets_of, pins=None):
    """What the schedule should do right now. Pure: no writes.

    sched: {"enabled", "times": ["10:00", ...], "tz", "per_channel_per_day"}
    d: the queue file; targets_of(item) -> its channel ids.
    pins: None = posting gate off (posting times + queue order); else {item_id: slot epoch}
    from the Posting Review sheet, and only those videos post, each at its own slot.
    Returns {"action": "off"|"wait"|"post"|"skip"|"missed", "slot", "day",
             "publish_at" (epoch of the slot, for "post"), "item", "why"}.
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    if not (sched or {}).get("enabled"):
        return {"action": "off", "why": "the posting schedule is off"}
    if pins is not None:
        return _decide_pinned(sched, d, now, targets_of, pins)
    tz = ZoneInfo(sched.get("tz") or "America/New_York")
    loc = _local(now, sched.get("tz"))
    lead, min_lead = _leads(sched)
    # slots that had already passed when the schedule was switched on never fire
    since = float(sched.get("enabled_at") or 0)
    open_slots = []
    for add in (-1, 0, 1):
        day = (loc + timedelta(days=add)).date()
        dstr = day.strftime("%Y-%m-%d")
        done = set((d.get("slots_done") or {}).get(dstr, {}))
        for t in _hour_times(sched):
            at = _slot_epoch(day, t, tz)
            if t in done or at <= since or now < upload_opens(sched, at) or now >= at:
                continue            # not open yet, or already gone by: never posted late
            open_slots.append((at, dstr, t))
    if not open_slots:
        return {"action": "wait", "day": loc.strftime("%Y-%m-%d"), "why": "no posting time is due"}
    at, day, slot = min(open_slots)
    # Owner, 2026-12-15 (two channels): each slot posts once PER CHANNEL. A channel's
    # post is recorded as slots_done[day]["HH:MM|<target>"]; the bare "HH:MM" closes the slot.
    chan_done = slot_channels_done(d, day, slot)
    if now > at - min_lead:
        return {"action": "missed", "slot": slot, "day": day, "publish_at": at,
                "why": (f"{slot} upload window closed (posted to {', '.join(sorted(chan_done))})" if chan_done else
                        f"too late to upload ahead for {slot}; the next video takes the next top-of-hour slot")}
    cap = int(sched.get("per_channel_per_day") or 1)
    used, busy = {}, set()
    for x in d["items"]:
        if x["status"] in ("posted", "posting") and x.get("posted_day") == day:
            for t in targets_of(x):
                used[t] = used.get(t, 0) + 1
        if x["status"] == "posting":
            busy.update(targets_of(x))
    queued = [x for x in d["items"] if x["status"] == "queued"]
    if not queued:
        return {"action": "skip", "slot": slot, "day": day,
                "why": "the queue is empty" + (f" (posted to {', '.join(sorted(chan_done))})" if chan_done else "")}
    waiting = False
    hold = youtube_hold(d, now)
    held = False
    for x in queued:
        # Chapter Sequential Guard: Chapter 25 cannot be posted before Chapter 23 or 24
        blocked, earlier = has_unposted_earlier_chapter(x, d["items"])
        if blocked:
            continue
        tg = targets_of(x)
        if not tg or not all(used.get(t, 0) < cap for t in tg):
            continue
        if any(t in chan_done for t in tg):
            continue                # this channel already has its video for this slot
        if hold and _youtube(tg):
            held = True             # the shared YouTube allowance is used up: the slot is not spent
            continue
        if any(t in busy for t in tg):
            waiting = True          # one video per channel at a time
            continue
        return {"action": "post", "slot": slot, "day": day, "item": x, "publish_at": at,
                "why": f"{slot} slot: next in the queue, uploading ahead to go live at {slot}:00"}
    if waiting:
        return {"action": "wait", "slot": slot, "day": day,
                "why": f"{slot} slot: another video is still uploading to this channel"}
    if held:
        return {"action": "wait", "slot": slot, "day": day,
                "why": f"{slot} slot: Upload-Post's shared YouTube upload limit is used up until "
                       f"{_label(hold, sched.get('tz'))}"}
    if chan_done:
        return {"action": "skip", "slot": slot, "day": day,
                "why": f"{slot} slot: posted to {', '.join(sorted(chan_done))}; no other channel has a video "
                       f"that can post now"}
    return {"action": "skip", "slot": slot, "day": day,
            "why": f"every queued video would go over {cap} post(s) per channel today"}


def slot_channels_done(d, day, slot):
    """The channels (targets) that already posted at this slot on this day."""
    keys = (d.get("slots_done") or {}).get(day, {})
    return {k.split("|", 1)[1] for k in keys if k.startswith(slot + "|")}


def slot_done(root, day, slot, result):
    """Record that a slot was used (posted or skipped) so it never fires twice."""
    with _lock:
        d = load(root)
        sd = d.setdefault("slots_done", {})
        sd.setdefault(day, {})[slot] = result
        for k in sorted(sd)[:-7]:          # keep a week
            sd.pop(k, None)
        _save(root, d)


def next_slot(sched, now):
    """The next posting time as a local 'Mon 12:00' string, or None."""
    from datetime import timedelta
    if not (sched or {}).get("enabled") or not sched.get("times"):
        return None
    loc = _local(now, sched.get("tz"))
    for add in (0, 1):
        day = loc + timedelta(days=add)
        for t in sorted(sched["times"]):
            if add or t > loc.strftime("%H:%M"):
                return day.strftime("%a ") + t
    return None


# ------------------------------------------------ SocialPilot-style tools
# Owner, 2026-10-06: the Posting schedule should work like Scrapper's
# SocialPilot — each video's planned post time, Mix & Shuffle with Undo,
# "Post next".

def _label(at, tz):
    loc = _local(at, tz)
    h = loc.hour
    return f"{loc.strftime('%a, %b')} {loc.day} at {h % 12 or 12}:{loc.minute:02d} {'AM' if h < 12 else 'PM'} ET"


def planned(sched, d, now, targets_of, days=21, pins=None):
    """{item_id: {"at": epoch, "label": "Tue 11:00"}} for every queued video:
    the slot the schedule will give it, in queue order, honouring the
    per-channel-per-day cap and slots already used. Same rules as decide().
    pins (posting gate on): each sheet-approved video's own slot; others get none."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    if not (sched or {}).get("enabled"):
        return {}
    if pins is not None:
        _lead, min_lead = _leads(sched)
        q = {x["id"] for x in d["items"] if x["status"] == "queued"}
        return {i: {"at": at, "label": _label(at, sched.get("tz"))} for i, at in pins.items()
                if i in q and now <= at - min_lead}
    if not sched.get("times"):
        return {}
    tz = ZoneInfo(sched.get("tz") or "America/New_York")
    loc = _local(now, sched.get("tz"))
    cap = int(sched.get("per_channel_per_day") or 1)
    used = {}
    for x in d["items"]:
        if x["status"] in ("posted", "posting") and x.get("posted_day"):
            for t in targets_of(x):
                used[(x["posted_day"], t)] = used.get((x["posted_day"], t), 0) + 1
    since = ""
    if sched.get("enabled_at"):
        on = _local(sched["enabled_at"], sched.get("tz"))
        if on.strftime("%Y-%m-%d") == loc.strftime("%Y-%m-%d"):
            since = on.strftime("%H:%M")
    remaining = [x for x in d["items"] if x["status"] == "queued"]
    tg_cache = {x["id"]: targets_of(x) for x in remaining}
    _lead, min_lead = _leads(sched)
    hold = youtube_hold(d, now)
    out = {}
    for add in range(days):
        day = (loc + timedelta(days=add)).date()
        dstr = day.strftime("%Y-%m-%d")
        done = set((d.get("slots_done") or {}).get(dstr, {}))
        for t in _hour_times(sched):
            if t in done or (add == 0 and t < since):
                continue
            at = _slot_epoch(day, t, tz)
            if now > at - min_lead:
                continue            # too late to upload ahead: never posts between slots
            if hold and hold > at - min_lead:
                continue            # the shared YouTube allowance comes back too late for it
            # one video per channel per slot (owner, 2026-12-15: two channels)
            chans = set(slot_channels_done(d, dstr, t))
            for x in list(remaining):
                # Chapter Sequential Guard
                blocked, _ = has_unposted_earlier_chapter(x, remaining)
                if blocked:
                    continue
                tg = tg_cache[x["id"]]
                if tg and not any(c in chans for c in tg) and all(used.get((dstr, c), 0) < cap for c in tg):
                    h, m = (int(v) for v in t.split(":"))
                    hh = h % 12 or 12
                    out[x["id"]] = {"at": at, "label": f"{day.strftime('%a, %b')} {day.day} at {hh}:{m:02d} "
                                                       f"{'AM' if h < 12 else 'PM'} ET"}
                    for c in tg:
                        used[(dstr, c)] = used.get((dstr, c), 0) + 1
                    chans.update(tg)
                    remaining.remove(x)
            if not remaining:
                return out
    return out


def _set_order(d, ids):
    queued = [x for x in d["items"] if x["status"] == "queued"]
    by = {x["id"]: x for x in queued}
    new = [by[i] for i in ids if i in by] + [x for x in queued if x["id"] not in ids]
    d["items"] = new + [x for x in d["items"] if x["status"] != "queued"]


def undo_label(d):
    return d.get("prev_label") if d.get("prev_order") else None


def shuffle(root, mode, series_of, rnd=None):
    """Mix & Shuffle the queued videos (Scrapper's modes, by SERIES instead of
    channel): round_robin = one of each series in turn, each series in chapter
    order; by_series = each series together; random = shuffled, each series
    still in chapter order. Saves the previous order for Undo."""
    import random
    r = rnd or random.Random()
    with _lock:
        d = load(root)
        queued = [x for x in d["items"] if x["status"] == "queued"]
        d["prev_order"] = [x["id"] for x in queued]
        d["prev_label"] = "Mix: " + mode.replace("_", "-")
        groups = {}
        for x in queued:
            groups.setdefault(series_of(x), []).append(x)
        keys = list(groups)
        r.shuffle(keys)
        if mode == "by_series":
            ids = [x["id"] for k in keys for x in groups[k]]
        elif mode == "random":
            slots = [series_of(x) for x in queued]
            r.shuffle(slots)
            it = {k: iter(v) for k, v in groups.items()}
            ids = [next(it[k])["id"] for k in slots]
        elif mode == "round_robin":
            ids, i = [], 0
            while len(ids) < len(queued):
                for k in keys:
                    if i < len(groups[k]):
                        ids.append(groups[k][i]["id"])
                i += 1
        else:
            raise ValueError("mode must be round_robin, by_series or random")
        _set_order(d, ids)
        _save(root, d)
        return ids


def undo_order(root):
    with _lock:
        d = load(root)
        prev = d.get("prev_order")
        if not prev:
            raise ValueError("nothing to undo")
        d["prev_order"] = [x["id"] for x in d["items"] if x["status"] == "queued"]
        d["prev_label"] = "Redo: " + (d.get("prev_label") or "last change").replace("Redo: ", "")
        _set_order(d, prev)
        _save(root, d)
        return prev


def to_top(root, item_id, label=""):
    """⏫ Post next: first in line, so it takes the next posting time."""
    with _lock:
        d = load(root)
        queued = [x["id"] for x in d["items"] if x["status"] == "queued"]
        if item_id not in queued:
            raise ValueError("only a queued video can be moved")
        d["prev_order"] = queued
        d["prev_label"] = "Post next" + (f": {label}" if label else "")
        _set_order(d, [item_id] + [i for i in queued if i != item_id])
        _save(root, d)
