"""Owner, 2026-12-21: "All videos have to be merged before it ever goes to ready to
post." Single chapters are never approved, queued or auto-approved; a merged video
whose older posted pieces were cleaned up still gets its script check."""
import json
import os

import pytest

import auto_approve
import posting_checks as pc
import publish_queue as pq


def _proj(root, pid, meta, segments=None, posted=False):
    d = root / pid
    d.mkdir(parents=True)
    (d / "project.json").write_text(json.dumps(meta))
    if segments is not None:
        (d / "segments.json").write_text(json.dumps(segments))
    if posted:
        (d / "publishes.json").write_text(json.dumps({"v.mp4": {"results": [{"status": "published"}]}}))
    return d


def test_queue_refuses_single_chapter(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLES_TO_POST", raising=False)
    _proj(tmp_path, "s_5", {"chapter": "5"})
    _proj(tmp_path, "s_ch1-5", {"kind": "range", "chapters_start": 1, "chapters_end": 5})
    added, skipped = pq.add(str(tmp_path), [{"project": "s_5", "name": "a.mp4"},
                                            {"project": "s_ch1-5", "name": "b.mp4"}])
    assert [a["project"] for a in added] == ["s_ch1-5"]
    assert skipped[0]["project"] == "s_5" and "single chapter" in skipped[0]["reason"]
    monkeypatch.setenv("SINGLES_TO_POST", "1")                    # undo switch
    added, _ = pq.add(str(tmp_path), [{"project": "s_5", "name": "a.mp4"}])
    assert [a["project"] for a in added] == ["s_5"]


def test_auto_approve_skips_singles(monkeypatch):
    monkeypatch.delenv("SINGLES_TO_POST", raising=False)
    c = [{"project": "s_5", "name": "a", "sid": "s", "start": 5, "end": 5, "status_key": "video_ready",
          "range": False},
         {"project": "t_ch1-6", "name": "b", "sid": "t", "start": 1, "end": 6, "status_key": "video_ready",
          "range": True}]
    picks, skipped = auto_approve.pick(c)
    assert [p["project"] for p in picks] == ["t_ch1-6"]
    assert "single chapter" in skipped["s_5"]
    picks, _ = auto_approve.pick([{**c[0], "singles_ok": True}])
    assert [p["project"] for p in picks] == ["s_5"]


def test_script_check_reads_new_chapters_when_posted_base_lost_pieces(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "_beats_text", lambda pdir: f"text of {os.path.basename(pdir)}" if os.path.isdir(pdir) else "")
    _proj(tmp_path, "s_ch1-4", {"kind": "range", "merged_from": [{"project": "s_ch1-3"}, {"project": "s_4"}]},
          posted=True)                                             # s_ch1-3 was cleaned up
    _proj(tmp_path, "s_4", {"chapter": "4"})
    _proj(tmp_path, "s_5", {"chapter": "5"})
    top = _proj(tmp_path, "s_ch1-5", {"kind": "range", "merged_from": [{"project": "s_ch1-4"}, {"project": "s_5"}]})
    text, missing = pc.script_text(str(top))
    assert missing == [] and "text of s_5" in text


def test_script_check_still_refuses_unposted_base_with_lost_pieces(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "_beats_text", lambda pdir: f"text of {os.path.basename(pdir)}" if os.path.isdir(pdir) else "")
    _proj(tmp_path, "s_ch1-4", {"kind": "range", "merged_from": [{"project": "s_ch1-3"}]})
    _proj(tmp_path, "s_5", {"chapter": "5"})
    top = _proj(tmp_path, "s_ch1-5", {"kind": "range", "merged_from": [{"project": "s_ch1-4"}, {"project": "s_5"}]})
    _text, missing = pc.script_text(str(top))
    assert missing == ["s_ch1-3"]


def test_back_to_review_fetches_an_archived_video_from_drive(tmp_path, monkeypatch):
    import ingest
    import server as srv
    from fastapi.testclient import TestClient
    monkeypatch.setattr(ingest, "PROJECTS", str(tmp_path))
    monkeypatch.setattr(srv, "_ev", lambda *a, **k: None)
    d = _proj(tmp_path, "s_ch1-6", {"kind": "range", "chapters_start": 1, "chapters_end": 6})
    (d / "exports").mkdir()
    (d / "reviews.json").write_text(json.dumps({"v.mp4": {"status": "approved"}}))
    monkeypatch.setattr(srv._drive, "configured", lambda: True)
    monkeypatch.setattr(srv._drive, "verify", lambda pdir, name: name == "v.mp4")

    def fetch(pdir, name):
        p = os.path.join(pdir, "exports", name)
        open(p, "wb").write(b"video")
        return p
    monkeypatch.setattr(srv, "_restore_from_drive", fetch)
    c = TestClient(srv.app)
    r = c.post("/api/studio/queue/back", json={"project": "s_ch1-6", "name": "v.mp4"})
    assert r.status_code == 200, r.text
    assert (d / "exports" / "v.mp4").read_bytes() == b"video"
    assert json.loads((d / "reviews.json").read_text())["v.mp4"]["status"] == "review_pending"
    assert c.post("/api/studio/queue/back", json={"project": "s_ch1-6", "name": "nope.mp4"}).status_code == 404


def test_status_counts_a_drive_only_video(tmp_path):
    import chapter_status as cs
    d = _proj(tmp_path, "s_ch1-6", {"kind": "range"})
    (d / "drive.json").write_text(json.dumps({"video": "v.mp4", "files": {"video": {"id": "F1"}}}))
    f = cs.gather(str(d), review_state=lambda p, n: {"status": "review_pending"})
    assert f["has_video"] and f["in_drive"] and f["video"] == "v.mp4"
    assert cs.decide(f)["key"] == "video_ready"
    (d / "drive.json").write_text(json.dumps({"video": "v.mp4.part.mp4", "files": {"video": {"id": "F2"}}}))
    assert not cs.gather(str(d))["has_video"]                       # a half-written build is no video
    c = _proj(tmp_path, "s_2", {"chapter": "2"})
    (c / "segments.json").write_text("[]")
    assert cs.decide(cs.gather(str(c)))["key"] == "to_review"        # no video anywhere: board check


def test_home_hides_blocked_series(tmp_path, monkeypatch):
    import ingest
    import server as srv
    monkeypatch.setattr(ingest, "PROJECTS", str(tmp_path))
    for pid in ("blk_1", "ok_1"):
        p = _proj(tmp_path, pid, {"chapter": "1", "series_id": pid[:-2]})
        (p / "segments.json").write_text("[]")
    monkeypatch.setattr(srv, "_channel_registry",
                        lambda: {"implicit": False, "channels": [], "blocked_series": ["blk"]})
    monkeypatch.setattr(srv, "_series_ids_of", lambda pdir: {os.path.basename(pdir)[:-2]})
    out = srv.home_view()
    ids = [x["id"] for x in out["need"] if x.get("id")]
    assert "ok_1" in ids and "blk_1" not in ids and out["hidden_blocked"] == 1
