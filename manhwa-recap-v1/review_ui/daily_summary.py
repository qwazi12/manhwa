"""Daily posting summary (owner, 2026-12-15), in place of approving sheet rows.

Once a day, after SUMMARY_HOUR (Eastern), the scheduler writes one summary of that day's
posting: what went to each channel (Flamingo, Heron, ...), what was refused or failed and
why, and what was stopped. It is kept in _daily_summary.json (last 30 days), shown in the
site's event feed, and served by GET /api/posting/daily.

Pure: build() takes the queue items; server.py supplies the channel of each item.
"""
import json
import os
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

NAME = "_daily_summary.json"
SUMMARY_HOUR = int(os.environ.get("DAILY_SUMMARY_HOUR", "23"))
TZ = "America/New_York"
_lock = threading.Lock()


def _day_of(ts, tz=TZ):
    return datetime.fromtimestamp(float(ts), ZoneInfo(tz)).strftime("%Y-%m-%d") if ts else ""


def build(items, day, targets_of, channel_name, tz=TZ):
    """items: the publish queue's items. targets_of(item) -> ["mk:youtube", ...];
    channel_name(target) -> "Flamingo Recap". -> {"day", "posted": {channel: [..]},
    "refused": [..], "stopped": [..], "text"}."""
    posted, refused, stopped = {}, [], []
    for x in items:
        st = x.get("status")
        label = x.get("project") or "?"
        if st in ("posted", "posting") and x.get("posted_day") == day:
            for t in targets_of(x) or ["?"]:
                posted.setdefault(channel_name(t), []).append(
                    {"project": label, "status": st, "publish_at": x.get("publish_at")})
        elif st == "failed" and _day_of(x.get("updated_at"), tz) == day:
            refused.append({"project": label, "why": (x.get("error") or "")[:300]})
        if x.get("stopped_at") and _day_of(x.get("stopped_at"), tz) == day:
            stopped.append({"project": label})
    lines = [f"Posting summary for {day}:"]
    if not posted:
        lines.append("Nothing posted.")
    for ch in sorted(posted):
        lines.append(f"{ch}: {len(posted[ch])} — " + ", ".join(p["project"] for p in posted[ch]))
    if refused:
        lines.append(f"Refused / failed ({len(refused)}): "
                     + "; ".join(f"{r['project']} ({r['why'][:120]})" for r in refused))
    if stopped:
        lines.append(f"Stopped before going public ({len(stopped)}): "
                     + ", ".join(s["project"] for s in stopped))
    return {"day": day, "posted": posted, "refused": refused, "stopped": stopped, "text": "\n".join(lines)}


def due(root, now, tz=TZ):
    """The day whose summary should be written now, or None (once a day, after SUMMARY_HOUR)."""
    loc = datetime.fromtimestamp(now, ZoneInfo(tz))
    if loc.hour < SUMMARY_HOUR:
        return None
    day = loc.strftime("%Y-%m-%d")
    return None if day in load(root) else day


def _path(root):
    return os.path.join(root, NAME)


def load(root):
    try:
        with open(_path(root), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(root, summary):
    with _lock:
        d = load(root)
        d[summary["day"]] = summary
        for k in sorted(d)[:-30]:
            d.pop(k, None)
        tmp = _path(root) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, _path(root))
