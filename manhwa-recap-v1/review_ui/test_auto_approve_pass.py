"""The scheduler's auto-approve step (2026-12-17): with the review sheet off, a finished
video is approved the Approve-button way and joins the posting queue; it does nothing
while the sheet gate is on, the schedule is off or AUTO_APPROVE_OFF=1, and a refused
approval (e.g. a chapter that belongs in a merge) leaves the video where it is."""
import pytest

import server


class _HE(Exception):
    pass


@pytest.fixture
def world(monkeypatch, tmp_path):
    calls = {"approve": [], "add": []}
    import ingest
    monkeypatch.setattr(ingest, "PROJECTS", str(tmp_path))
    monkeypatch.delenv("AUTO_APPROVE_OFF", raising=False)
    monkeypatch.setattr(server._sg, "enabled", lambda root: False)
    monkeypatch.setattr(server._studio, "load", lambda: {"schedule": {"enabled": True}})
    monkeypatch.setattr(server, "_pending_exports", lambda: {
        "s_3": {"name": "a.mp4", "review_status": "review_pending", "mtime": 1},
        "s_4": {"name": "b.mp4", "review_status": "approved", "mtime": 2},
        "m_7": {"name": "c.mp4", "review_status": "review_pending", "mtime": 3}})
    monkeypatch.setattr(server, "_chapter_rows", lambda: [
        {"id": "s_3", "status": {"key": "video_ready"}}, {"id": "s_4", "status": {"key": "scheduled"}},
        {"id": "m_7", "status": {"key": "video_ready"}}])
    monkeypatch.setattr(server, "_paused_series_ids", lambda: set())
    ident = {"s_3": ("s", 3), "s_4": ("s", 4), "m_7": ("m", 7)}
    monkeypatch.setattr(server, "project_dir_for", lambda pid: str(tmp_path / pid))
    monkeypatch.setattr(server, "_series_ident",
                        lambda pdir: (ident[pdir.rsplit("/", 1)[-1]][0], "", ident[pdir.rsplit("/", 1)[-1]][1], {}))
    monkeypatch.setattr(server, "publish_defaults", lambda pdir: {"targets": ["mk:youtube"]})
    monkeypatch.setattr(server, "load_publish", lambda pdir: {})
    monkeypatch.setattr(server, "_channel_guard", lambda pdir, targets: "")
    monkeypatch.setattr(server, "_ev", lambda *a, **k: None)

    def approve(body):
        if body.project == "m_7":
            raise server.HTTPException(409, "m 7 belongs in the merge 1-6")
        calls["approve"].append((body.project, body.name, body.status))
        return {"ok": True}
    monkeypatch.setattr(server, "api_review_save", approve)
    monkeypatch.setattr(server._pq, "add", lambda root, e: (calls["add"].append(e) or e, []))
    return calls


def test_finished_videos_join_the_queue(world):
    out = server._auto_approve_pass(now=1000.0)
    assert out["approved"] == ["s_3", "s_4"]
    assert world["approve"] == [("s_3", "a.mp4", "approved")]
    assert world["add"] == [[{"project": "s_4", "name": "b.mp4"}]]
    assert out["skipped"] == {"m_7": "m 7 belongs in the merge 1-6"}


def test_dry_run_changes_nothing(world):
    out = server._auto_approve_pass(apply=False)
    assert set(out["approved"]) == {"s_3", "s_4", "m_7"} and world["approve"] == [] and world["add"] == []


def test_off_while_the_sheet_decides(world, monkeypatch):
    monkeypatch.setattr(server._sg, "enabled", lambda root: True)
    assert server._auto_approve_pass()["on"] is False and world["approve"] == []


def test_off_switch_and_schedule_off(world, monkeypatch):
    monkeypatch.setenv("AUTO_APPROVE_OFF", "1")
    assert server._auto_approve_pass()["on"] is False
    monkeypatch.delenv("AUTO_APPROVE_OFF")
    monkeypatch.setattr(server._studio, "load", lambda: {"schedule": {"enabled": False}})
    assert server._auto_approve_pass()["on"] is False and world["approve"] == []


def test_blocked_channel_is_not_approved(world, monkeypatch):
    monkeypatch.setattr(server, "_channel_guard", lambda pdir, t: "blocked series" if "s_3" in pdir else "")
    out = server._auto_approve_pass()
    assert "s_3" not in out["approved"] and out["skipped"]["s_3"] == "blocked series"


def test_runs_before_posting_in_the_scheduler():
    import inspect
    src = inspect.getsource(server._scheduler_pass)
    assert src.index('"auto approve"') < src.index('"posting"')
