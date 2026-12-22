"""The Posting Review sheet's replacement (owner, 2026-12-15): one post per channel per
slot, a Claude script read before each upload, the AI label on every upload, a hold
window with Stop, and a daily summary. No network: Claude and Upload-Post are faked."""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import daily_summary as ds  # noqa: E402
import posting_checks as pc  # noqa: E402
import publish_queue as pq  # noqa: E402
import studio_settings  # noqa: E402
import upload_post as up  # noqa: E402

ET = ZoneInfo("America/New_York")
S = {"enabled": True, "times": ["15:00", "18:00"], "per_channel_per_day": 3, "tz": "America/New_York"}
TG = {"f1": ["mk:youtube"], "f2": ["mk:youtube"], "h1": ["recap:youtube"], "h2": ["recap:youtube"]}


def at(hm, day=16):
    h, m = map(int, hm.split(":"))
    return datetime(2026, 12, day, h, m, tzinfo=ET).timestamp()


def tg(x):
    return TG.get(x["id"], [])


def q(*ids, done=None):
    return {"items": [{"id": i, "project": i, "status": "queued"} for i in ids],
            "slots_done": done or {}}


# ------------------------------------------------------------------ one post per channel per slot
def test_each_slot_posts_once_per_channel():
    d = pq.decide(S, q("f1", "f2", "h1"), at("14:00"), tg)
    assert d["action"] == "post" and d["item"]["id"] == "f1"
    # Flamingo took 15:00: Heron's video gets the same slot, Flamingo's second does not
    d2 = pq.decide(S, q("f2", "h1", done={"2026-12-16": {"15:00|mk:youtube": "uploading f1"}}), at("14:05"), tg)
    assert d2["action"] == "post" and d2["item"]["id"] == "h1" and d2["slot"] == "15:00"
    both = {"2026-12-16": {"15:00|mk:youtube": "x", "15:00|recap:youtube": "y"}}
    d3 = pq.decide(S, q("f2", "h2", done=both), at("14:10"), tg)
    assert d3["action"] == "skip" and "posted to" in d3["why"]


def test_a_closed_slot_still_never_fires_twice():
    d = pq.decide(S, q("h1", done={"2026-12-16": {"15:00": "skipped: x"}}), at("14:00"), tg)
    assert d["action"] == "wait"


def test_forecast_gives_both_channels_the_same_slot():
    plan = pq.planned(S, q("f1", "f2", "h1", "h2"), at("12:00"), tg)
    assert plan["f1"]["at"] == plan["h1"]["at"] == at("15:00")
    assert plan["f2"]["at"] == plan["h2"]["at"] == at("18:00")


# ------------------------------------------------------------------ AI label
def test_every_upload_sends_the_ai_label():
    import inspect
    src = inspect.getsource(up.upload_video_post)
    assert '("containsSyntheticMedia", "true")' in src     # unconditional, whatever the video's setting


# ------------------------------------------------------------------ Claude script read
def _chapter(root, pid, lines):
    p = root / pid
    p.mkdir()
    (p / "project.json").write_text(json.dumps({"series": "S"}))
    (p / "segments.json").write_text(json.dumps(
        [{"seg_index": 0, "beats": [{"text": t} for t in lines]}]))
    return p


def test_script_read_passes_and_is_paid_once(tmp_path):
    p = _chapter(tmp_path, "s_5", ["He drew his sword.", "The gate fell."])
    calls = []

    def ask(script, chapters, title, desc, model, source=""):
        calls.append((script, chapters))
        return {"ok": True, "problems": []}, 0.001

    md = {"title": "T", "description": "D"}
    r1 = pc.script_review(str(p), "v.mp4", md, _ask=ask)
    r2 = pc.script_review(str(p), "v.mp4", md, _ask=ask)
    assert r1["ok"] and not r1["cached"] and r2["cached"] and len(calls) == 1
    assert calls[0] == ("He drew his sword. The gate fell.", "chapter 5")
    pc.script_review(str(p), "v.mp4", {**md, "title": "T2"}, _ask=ask)      # new text: read again
    assert len(calls) == 2


def test_script_read_refuses_copied_text_and_spoilers(tmp_path):
    p = _chapter(tmp_path, "s_6", ["line"])
    res = pc.script_review(str(p), "v.mp4", {}, _ask=lambda *a: (pc.parse_reply(json.dumps(
        {"ok": False, "problems": [{"kind": "spoiler", "detail": "tells the ending of the series", "quote": "later"}]})), 0))
    assert not res["ok"] and "spoiler: tells the ending" in pc.problems_text(res)


def test_merged_video_reads_every_chapter_and_refuses_when_one_is_missing(tmp_path):
    _chapter(tmp_path, "s_1", ["one"])
    _chapter(tmp_path, "s_2", ["two"])
    m = tmp_path / "s_ch1-3"
    m.mkdir()
    meta = {"kind": "range", "chapters_start": 1, "chapters_end": 3,
            "merged_from": [{"project": "s_1"}, {"project": "s_2"}]}
    (m / "project.json").write_text(json.dumps(meta))
    assert pc.script_text(str(m)) == ("one\n\ntwo", [])
    meta["merged_from"].append({"project": "s_3"})
    (m / "project.json").write_text(json.dumps(meta))
    with pytest.raises(pc.PostCheckError) as e:
        pc.script_review(str(m), "v.mp4", {}, _ask=lambda *a: ({"ok": True, "problems": []}, 0))
    assert "s_3" in str(e.value) and not pc.is_transient(str(e.value))


def test_cumulative_merge_reads_the_posted_merge_it_extends(tmp_path):
    """ch1-3 is built from the posted ch1-2 video plus ch3: the check reads every chapter."""
    for n in (1, 2, 3):
        _chapter(tmp_path, f"s_{n}", [f"line {n}"])
    def rng(pid, a, b, pieces):
        m = tmp_path / pid
        m.mkdir()
        (m / "project.json").write_text(json.dumps({"kind": "range", "chapters_start": a, "chapters_end": b,
                                                    "merged_from": [{"project": x} for x in pieces]}))
        return m
    rng("s_ch1-2", 1, 2, ["s_1", "s_2"])
    top = rng("s_ch1-3", 1, 3, ["s_ch1-2", "s_3"])
    assert pc.script_text(str(top)) == ("line 1\n\nline 2\n\nline 3", [])
    rng("s_ch1-4", 1, 4, ["s_ch1-3", "s_4"])
    assert pc.script_text(str(tmp_path / "s_ch1-4"))[1] == ["s_4"]


def test_the_check_reads_the_chapters_own_text(tmp_path):
    """2026-12-22: a caption saying 'which later sparked a battle' is the chapter, not a
    spoiler: the check is given the panel text of every covered chapter (credits left out)."""
    for n, ocr in ((1, "WHICH LATER SPARKED A BATTLE"), (2, "THE HEAVENLY COURT!")):
        p = _chapter(tmp_path, f"s_{n}", [f"line {n}"])
        (p / "descriptions.json").write_text(json.dumps(
            [{"ocr_text": "SCAN SITE", "role": "credits"}, {"ocr_text": ocr}]))
    m = tmp_path / "s_ch1-2"
    m.mkdir()
    (m / "project.json").write_text(json.dumps({"kind": "range", "chapters_start": 1, "chapters_end": 2,
                                                "merged_from": [{"project": "s_1"}, {"project": "s_2"}]}))
    seen = []
    pc.script_review(str(m), "v.mp4", {}, _ask=lambda *a: (seen.append(a[5]) or {"ok": True, "problems": []}, 0))
    assert seen == ["WHICH LATER SPARKED A BATTLE\n\nTHE HEAVENLY COURT!"]
    assert "NOT a spoiler" in pc.SYSTEM


def test_a_very_long_video_is_read_by_the_larger_model(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "LONG_CHARS", 20)
    models = []
    ask = lambda *a: (models.append(a[4]) or {"ok": True, "problems": []}, 0)
    pc.script_review(str(_chapter(tmp_path, "s_7", ["short"])), "v.mp4", {}, _ask=ask)
    pc.script_review(str(_chapter(tmp_path, "s_8", ["a much longer narration line"])), "v.mp4", {}, _ask=ask)
    assert models == [pc.MODEL, pc.MODEL_LONG]


def test_an_unreadable_answer_is_never_a_pass():
    with pytest.raises(pc.PostCheckError) as e:
        pc.parse_reply("Looks fine to me!")
    assert pc.is_transient(str(e.value))


# ------------------------------------------------------------------ server wiring
@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.delenv("POST_SCRIPT_CHECK_OFF", raising=False)
    import server
    return server


def test_scheduler_check_refusal_and_transient_wait(srv, tmp_path, monkeypatch):
    p = _chapter(tmp_path, "s_7", ["x"])
    monkeypatch.setattr(pc, "_ask_claude", lambda *a: ({"ok": False, "problems": [
        {"kind": "copied_text", "detail": "reads the dialogue out"}]}, 0))
    assert srv._posting_checks(str(p), "v.mp4", {}).startswith("script check: copied text")

    def down(*a):
        raise pc.PostCheckError(pc.TRANSIENT + " overloaded")
    monkeypatch.setattr(pc, "_ask_claude", down)
    assert pc.is_transient(srv._posting_checks(str(p), "v2.mp4", {}))
    monkeypatch.setenv("POST_SCRIPT_CHECK_OFF", "1")
    assert srv._posting_checks(str(p), "v3.mp4", {}) == ""


def test_stop_makes_a_scheduled_video_private_and_leaves_a_public_one(srv, tmp_path, monkeypatch):
    p = tmp_path / "s_8"
    p.mkdir()
    future, past = 4e9, 1.0
    srv.save_publishes(str(p), {"v.mp4": {"results": [
        {"account_id": "recap:youtube", "url": "https://youtu.be/AAAAAAAAAAA", "public_at": future},
        {"account_id": "mk:youtube", "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB", "public_at": past}]}})
    monkeypatch.setattr(srv, "project_dir_for", lambda project: str(p))
    monkeypatch.setattr(srv.time, "sleep", lambda s: None)
    edits = []
    monkeypatch.setattr(up, "youtube_keep_private", lambda user, vid: edits.append((user, vid)))
    monkeypatch.setattr(up, "youtube_video_status", lambda user, vid: {"privacyStatus": "private", "publishAt": None})
    out = srv.api_posting_stop(srv.PostingStopIn(project="s_8", name="v.mp4"))
    assert edits == [("recap", "AAAAAAAAAAA")]
    by = {r["channel"]: r for r in out["results"]}
    assert by["recap:youtube"]["stopped"] and not by["mk:youtube"]["stopped"]
    assert "already public" in by["mk:youtube"]["why"]


def test_stop_reports_when_youtube_still_shows_it_scheduled(srv, tmp_path, monkeypatch):
    p = tmp_path / "s_9"
    p.mkdir()
    srv.save_publishes(str(p), {"v.mp4": {"results": [
        {"account_id": "recap:youtube", "url": "https://youtu.be/CCCCCCCCCCC", "public_at": 4e9}]}})
    monkeypatch.setattr(srv, "project_dir_for", lambda project: str(p))
    monkeypatch.setattr(srv.time, "sleep", lambda s: None)
    monkeypatch.setattr(up, "youtube_keep_private", lambda user, vid: None)
    monkeypatch.setattr(up, "youtube_video_status",
                        lambda user, vid: {"privacyStatus": "private", "publishAt": "2096-01-01T00:00:00Z"})
    out = srv.api_posting_stop(srv.PostingStopIn(project="s_9", name="v.mp4"))
    assert not out["stopped"] and "YouTube Studio" in out["results"][0]["why"]


def test_youtube_video_id_from_links():
    assert up.youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1") == "dQw4w9WgXcQ"
    assert up.youtube_video_id("https://youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert up.youtube_video_id("") == ""


# ------------------------------------------------------------------ hold window setting
def test_hold_window_setting_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(studio_settings, "_path", lambda: str(tmp_path / "s.json"))
    _b, cur = studio_settings.update({"schedule": {"upload_lead_min": 240, "upload_min_lead_min": 180}})
    assert cur["schedule"]["upload_min_lead_min"] == 180
    assert pq._leads(cur["schedule"]) == (240 * 60, 180 * 60)
    with pytest.raises(ValueError):
        studio_settings.update({"schedule": {"upload_min_lead_min": 300}})


# ------------------------------------------------------------------ daily summary
def test_daily_summary_by_channel_with_refusals():
    items = [{"project": "f1", "status": "posted", "posted_day": "2026-12-16"},
             {"project": "h1", "status": "posting", "posted_day": "2026-12-16"},
             {"project": "h0", "status": "posted", "posted_day": "2026-12-15"},
             {"project": "x", "status": "failed", "updated_at": at("16:00"), "error": "script check: spoiler"}]
    tmap = {"f1": ["mk:youtube"], "h1": ["recap:youtube"], "h0": ["recap:youtube"]}
    names = {"mk:youtube": "Flamingo Recap", "recap:youtube": "Heron Recaps"}
    out = ds.build(items, "2026-12-16", lambda x: tmap.get(x["project"], []), names.get)
    assert [p["project"] for p in out["posted"]["Flamingo Recap"]] == ["f1"]
    assert [p["project"] for p in out["posted"]["Heron Recaps"]] == ["h1"]
    assert out["refused"][0]["project"] == "x" and "spoiler" in out["text"]


def test_daily_summary_is_written_once_after_the_hour(tmp_path):
    root = str(tmp_path)
    assert ds.due(root, at("12:00")) is None
    day = ds.due(root, at(f"{ds.SUMMARY_HOUR}:30"))
    assert day == "2026-12-16"
    ds.save(root, {"day": day, "text": "x"})
    assert ds.due(root, at(f"{ds.SUMMARY_HOUR}:45")) is None
