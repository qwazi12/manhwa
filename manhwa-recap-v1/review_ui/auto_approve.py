"""Approve finished videos by themselves while the Posting Review sheet is off.

Owner, 2026-12-15: "get rid of the review sheet, it's a bottleneck" — the sheet was
replaced by automatic checks before every upload (posting_checks.py, the channel
registry), a hold window with Stop, and a daily summary. But the sheet was also the
only thing that moved a rendered video from Video review ("Watch the video" on Home)
into the posting queue, so after the switch nothing reached the queue and every slot
on 2026-12-16 skipped with "the queue is empty".

This module is the pure choice (no files, no network): which waiting videos the
scheduler's auto-approve step approves on this pass. server._auto_approve_pass
gathers the facts, runs the same approval the Approve button runs (with all of its
refusals: restricted project, a chapter that belongs in a merge, a merge built
before one of its chapters changed), and the checks before upload still decide
whether each queued video may post.
"""

import os

READY = ("video_ready", "scheduled")   # scheduled = approved but its queue row is missing


def _span(c):
    a, e = c.get("start"), c.get("end")
    if a is None or e is None:
        return None
    return int(a), int(e)


def pick(cands, limit=10):
    """cands: [{project, name, sid, start, end, mtime, status_key, review_status, paused}]
    -> (to_approve, skipped {project: why}).

    * only videos whose chapter status is Watch the video (or approved without a queue row);
    * never a paused series ("series paused by you");
    * never a video whose chapters a longer waiting video of the same series also holds
      (the longer one posts; a shorter merge would post the same chapters twice);
    * of two waiting videos with the same chapters, the newest;
    * series by series, in chapter order, at most `limit` per pass."""
    ready = [c for c in cands if c.get("status_key") in READY]
    skipped = {}
    keep = []
    for c in ready:
        if c.get("paused"):
            skipped[c["project"]] = "series paused by you"
            continue
        singles_ok = c.get("singles_ok")
        if singles_ok is None:
            singles_ok = os.environ.get("SINGLES_TO_POST", "").strip().lower() in ("1", "true", "yes", "on")
        if not c.get("range") and not singles_ok:
            # owner, 2026-12-21: only merged videos go to Ready to post
            skipped[c["project"]] = "a single chapter waits to join a merged video"
            continue
        keep.append(c)
    out = []
    for c in keep:
        sp = _span(c)
        sid = c.get("sid") or ""
        why = ""
        if sp and sid:
            for o in keep:
                if o is c or (o.get("sid") or "") != sid:
                    continue
                osp = _span(o)
                if not osp:
                    continue
                if osp[0] <= sp[0] and osp[1] >= sp[1] and (osp[1] - osp[0]) > (sp[1] - sp[0]):
                    why = f"the longer video {o['project']} holds these chapters and posts instead"
                    break
                if osp == sp and (float(o.get("mtime") or 0), o["project"]) > (float(c.get("mtime") or 0),
                                                                                c["project"]):
                    why = f"a newer video of the same chapters ({o['project']}) posts instead"
                    break
        if why:
            skipped[c["project"]] = why
            continue
        out.append(c)

    def order(c):
        sp = _span(c) or (float("inf"), float("inf"))
        return ((c.get("sid") or c["project"]).lower(), sp[0], sp[1], c["project"])

    out.sort(key=order)
    return out[:max(0, int(limit))], skipped
