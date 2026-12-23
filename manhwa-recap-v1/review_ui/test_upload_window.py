"""Uploads start after Upload-Post's shared YouTube limit resets (owner, 2026-12-23).

On Dec 22 the shared allowance was gone by late morning ET, so the 3 PM and 10 PM
uploads failed and a late retry went public hours off its slot. Pure: no server, no network."""
import os
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import publish_queue as pq  # noqa: E402
import pytest  # noqa: E402

ET = ZoneInfo("America/New_York")
S = {"enabled": True, "times": ["10:00", "15:00", "22:00"], "tz": "America/New_York",
     "per_channel_per_day": 3, "upload_lead_min": 240, "upload_min_lead_min": 180}
FL, HR = "mk:youtube", "recap:youtube"


@pytest.fixture(autouse=True)
def _reset_window_on(monkeypatch):
    monkeypatch.setenv("UPLOAD_FROM_RESET", "1")   # conftest keeps it off for the older suites


def at(hm, day=23):
    h, m = map(int, hm.split(":"))
    return datetime(2026, 12, day, h, m, tzinfo=ET).timestamp()


def tg(x):
    return x.get("t", [FL])


def q(*items, **extra):
    return {"items": [dict(id=i, status="queued", project=f"p{i}", t=t) for i, t in items], **extra}


def test_reset_is_midnight_pacific_plus_grace():
    assert pq.quota_reset_before(at("22:00")) == at("03:05")
    assert pq.quota_reset_before(at("02:59")) == at("03:05", day=22)
    assert pq.next_quota_reset(at("11:40")) == at("03:05", day=24)


def test_whole_day_uploads_from_the_morning_reset():
    d = q(("a", [FL]))
    assert pq.decide(S, d, at("03:00"), tg)["action"] == "wait"         # before the reset
    first = pq.decide(S, d, at("03:10"), tg)
    assert first["action"] == "post" and first["slot"] == "10:00" and first["publish_at"] == at("10:00")
    # with the 10:00 slot taken by this channel, the 22:00 slot can upload in the morning too
    d["slots_done"] = {"2026-12-23": {"10:00": "done", "15:00": "done"}}
    late = pq.decide(S, d, at("04:00"), tg)
    assert late["action"] == "post" and late["slot"] == "22:00" and late["publish_at"] == at("22:00")


def test_switch_off_keeps_the_old_lead(monkeypatch):
    d = q(("a", [FL]))
    d["slots_done"] = {"2026-12-23": {"10:00": "done", "15:00": "done"}}
    off = dict(S, upload_from_reset=False)
    assert pq.decide(off, d, at("04:00"), tg)["action"] == "wait"
    assert pq.decide(off, d, at("18:05"), tg)["action"] == "post"
    monkeypatch.setenv("UPLOAD_FROM_RESET", "0")
    assert pq.decide(S, d, at("04:00"), tg)["action"] == "wait"


def test_never_uploads_after_the_slot_or_inside_the_cutoff():
    d = q(("a", [FL]))
    assert pq.decide(S, d, at("09:30"), tg)["action"] == "missed"      # 10:00 cut-off was 7:00
    d["slots_done"] = {"2026-12-23": {"10:00": "missed"}}
    assert pq.decide(S, d, at("09:30"), tg)["slot"] == "15:00"


def test_hold_waits_without_spending_the_slot():
    d = q(("a", [FL]), ("b", [HR]), youtube_hold_until=at("03:05", day=24))
    r = pq.decide(S, d, at("11:50"), tg)
    assert r["action"] == "wait" and "upload limit" in r["why"]
    # after the reset the next day's slots upload as usual
    r2 = pq.decide(S, d, at("03:10", day=24), tg)
    assert r2["action"] == "post" and r2["day"] == "2026-12-24" and r2["slot"] == "10:00"


def test_planned_skips_slots_the_hold_makes_unreachable():
    d = q(("a", [FL]), youtube_hold_until=at("03:05", day=24))
    plan = pq.planned(S, d, at("11:50"), tg)
    assert plan["a"]["at"] == at("10:00", day=24)


def _root_with(item, rec):
    root = tempfile.mkdtemp()
    pq._save(root, {"items": [item]})
    return root, (lambda p, n: rec)


QUOTA_MSG = ("YouTube's daily upload limit for Upload-Post's Google Cloud project has been reached. "
             "It resets at midnight Pacific Time.")


def test_quota_refusal_goes_back_in_line_and_holds_youtube():
    rec = {"status": "failed", "ended_at": at("16:39", day=22),
           "results": [{"status": "failed", "error": QUOTA_MSG}]}
    root, st = _root_with({"id": "x", "project": "p", "name": "v.mp4", "status": "posting"}, rec)
    d = pq.sync(root, st)
    it = d["items"][0]
    assert it["status"] == "queued" and it["quota_retries"] == 1 and "upload limit" in it["last_error"]
    assert d["youtube_hold_until"] == at("03:05", day=23)
    assert pq.load(root)["items"][0]["status"] == "queued"


def test_old_quota_failures_in_errors_go_back_too_then_stop_after_retries():
    rec = {"status": "failed", "error": QUOTA_MSG, "ended_at": at("23:13", day=22)}
    root, st = _root_with({"id": "x", "project": "p", "name": "v.mp4", "status": "failed",
                           "error": QUOTA_MSG}, rec)
    assert pq.sync(root, st)["items"][0]["status"] == "queued"
    pq.mark(root, "x", status="posting", quota_retries=pq.QUOTA_RETRIES)
    assert pq.sync(root, st)["items"][0]["status"] == "failed"     # third strike: Errors, as before


def test_other_failures_still_go_to_errors():
    rec = {"status": "failed", "error": "not posted: the script check refused it"}
    root, st = _root_with({"id": "x", "project": "p", "name": "v.mp4", "status": "posting"}, rec)
    d = pq.sync(root, st)
    assert d["items"][0]["status"] == "failed" and not d.get("youtube_hold_until")
