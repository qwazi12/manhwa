"""Fully automatic posting (owner, 2026-12-16): a series with nothing posted gets its
first merged video once AUTO_FIRST_MERGE_MIN chapters in a row are rendered, and a
finished merged video is approved and queued by itself (fetched back from Drive when
the server cleared it). Paused / blocked series and a person's verdict are left alone.
No network: the build, Drive and the queue's neighbours are faked."""
import json
import os

import pytest

import auto_append as aa
import ingest
import publish_queue as pq
import server


def _single(n, status="review_pending", has_video=True):
    return {"project": f"s_{n}", "name": "final.mp4", "status": status, "superseded": False,
            "merged_into": None, "has_video": has_video}


# ------------------------------------------------------------------ first merge (pure)
def test_first_merge_waits_for_enough_chapters_then_builds():
    singles = {n: _single(n) for n in range(1, 5)}
    d = aa.decide([], singles, [], first_min=6)
    assert d["action"] == "wait" and "4 chapter(s) ready from 1" in d["why"]
    singles.update({5: _single(5), 6: _single(6)})
    d = aa.decide([], singles, [], first_min=6)
    assert d["action"] == "build" and d["first"] and d["base"] is None
    assert (d["start"], d["end"], d["projects"]) == (1, 6, [f"s_{n}" for n in range(1, 7)])


def test_first_merge_off_and_with_a_waiting_merge_keeps_the_old_rule():
    singles = {n: _single(n) for n in range(1, 8)}
    assert aa.decide([], singles, [], first_min=0)["why"] == "nothing posted yet"
    pending = [{"project": "s_ch1-7", "start": 1, "end": 7, "building": False, "approved": False, "pieces": []}]
    assert aa.decide([], singles, pending, first_min=6)["action"] == "none"


def test_first_merge_starts_at_the_first_rendered_chapter_and_stops_at_a_gap():
    singles = {113: _single(113, has_video=False), **{n: _single(n) for n in range(114, 121)}}
    singles[118] = _single(118, status="sent_back")
    d = aa.decide([], singles, [], first_min=3)
    assert (d["action"], d["start"], d["end"]) == ("build", 114, 117)


# ------------------------------------------------------------------ automatic approval (server)
def _range(root, pid, a, b, exported=True, drive=True, sid="hound"):
    p = os.path.join(root, pid)
    os.makedirs(os.path.join(p, "exports"))
    name = f"final_range_{a}-{b}.mp4"
    if exported:
        open(os.path.join(p, "exports", name), "wb").write(b"v")
    json.dump({"id": pid, "kind": "range", "series": "Hound", "series_id": sid, "chapters_start": a,
               "chapters_end": b, "build": {"status": "done", "at": a, "export": name}},
              open(os.path.join(p, "project.json"), "w"))
    if drive:
        json.dump({"video": name, "files": {"video": {"id": "drv" + pid, "size": 10}}},
                  open(os.path.join(p, "drive.json"), "w"))
    return p, name


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = str(tmp_path)
    monkeypatch.setattr(ingest, "PROJECTS", root)
    monkeypatch.setenv("AUTO_RELEASE", "1")
    monkeypatch.setattr(server, "_paused_series_ids", lambda *a, **k: set())
    monkeypatch.setattr(server, "_channel_registry", lambda: {"implicit": True})
    monkeypatch.setattr(server, "_pin_packaging", lambda *a, **k: None)
    monkeypatch.setattr(server, "_take_place_of_extended", lambda *a, **k: None)
    monkeypatch.setattr(server, "_merge_room", lambda projects: "")
    monkeypatch.setattr(server, "_ev", lambda *a, **k: None)
    return root


def _queued(root):
    return [(x["project"], x["name"]) for x in pq.load(root)["items"] if x["status"] == "queued"]


def test_a_finished_merge_is_approved_and_queued(lib):
    _p, name = _range(lib, "hound_ch1-6", 1, 6)
    out = server._auto_release_pass()
    assert out[0]["action"] == "approved"
    assert _queued(lib) == [("hound_ch1-6", name)]
    assert server._auto_release_pass() == []            # never twice


def test_a_cleared_merge_is_fetched_back_from_drive_one_per_pass(lib, monkeypatch):
    got = []
    monkeypatch.setattr(server._drive, "download", lambda fid, dest: (got.append(fid), open(dest, "wb").write(b"v")))
    _range(lib, "hound_ch1-6", 1, 6, exported=False)
    _range(lib, "hound_ch7-12", 7, 12, exported=False)
    out = server._auto_release_pass()
    assert [r["action"] for r in out] == ["approved", "wait"] and got == ["drvhound_ch1-6"]
    server._auto_release_pass()
    assert got == ["drvhound_ch1-6", "drvhound_ch7-12"] and len(_queued(lib)) == 2


def test_no_file_and_no_drive_copy_is_reported_not_queued(lib):
    _range(lib, "hound_ch1-6", 1, 6, exported=False, drive=False)
    out = server._auto_release_pass()
    assert out[0]["action"] == "error" and "no Drive copy" in out[0]["why"] and _queued(lib) == []


def test_paused_blocked_and_reviewed_are_left_alone(lib, monkeypatch):
    p, name = _range(lib, "hound_ch1-6", 1, 6)
    json.dump({name: {"status": "sent_back"}}, open(os.path.join(p, "reviews.json"), "w"))
    _range(lib, "fog_ch1-6", 1, 6, sid="fog")
    _range(lib, "mount_ch1-6", 1, 6, sid="mount")
    monkeypatch.setattr(server, "_paused_series_ids", lambda *a, **k: {"fog"})
    monkeypatch.setattr(server, "_channel_registry", lambda: {"blocked_series": ["mount"], "channels": []})
    out = {r["project"]: r for r in server._auto_release_pass()}
    assert "hound_ch1-6" not in out                       # a person's verdict
    assert out["fog_ch1-6"]["action"] == "skip" and "paused" in out["fog_ch1-6"]["why"]
    assert out["mount_ch1-6"]["action"] == "skip" and "blocked" in out["mount_ch1-6"]["why"]
    assert _queued(lib) == []


def test_off_switch_and_dry_run(lib, monkeypatch):
    _range(lib, "hound_ch1-6", 1, 6)
    assert server.api_auto_release()["videos"][0]["action"] == "approve" and _queued(lib) == []
    monkeypatch.setenv("AUTO_RELEASE", "0")
    assert server._auto_release_pass() == [] and _queued(lib) == []


def test_scheduler_runs_it_after_auto_append():
    import inspect
    src = inspect.getsource(server._scheduler_pass)
    assert src.index('"auto append"') < src.index('"auto release"')


def test_merge_pass_builds_a_first_video(lib, monkeypatch):
    monkeypatch.setenv("AUTO_FIRST_MERGE_MIN", "3")
    monkeypatch.setenv("AUTO_APPEND", "1")
    singles = {n: _single(n) for n in (1, 2, 3)}
    monkeypatch.setattr(server, "_auto_append_inputs", lambda: {"s": ([], singles, [])})
    monkeypatch.setattr(server._autopilot, "skipped_chapters", lambda *a: set())
    monkeypatch.setattr(server, "_series_label", lambda sid, pid: sid)
    built = []
    monkeypatch.setattr(server, "api_range_build", lambda body: (built.append((body.projects, body.append)),
                                                                 {"project": "s_ch1-3"})[1])
    out = server._auto_append_pass()
    assert built == [(["s_1", "s_2", "s_3"], None)] and out[0]["started"] == "s_ch1-3"
    assert server._auto_append_pass(apply=False)[0]["action"] == "build"     # dry run builds nothing
    assert len(built) == 1
