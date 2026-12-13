"""A paused series stays off (WEBTOON takedown, 2026-12-13): no auto-append
merge, deleting one of its merged videos puts nothing back on the posting
queue or fetches it from Drive, and a chapter deleted while its Drive copy
downloads is not recreated."""
import json
import os

import pytest

import auto_append
import autopilot
import ingest
import server


def _proj(root, pid, **meta):
    d = os.path.join(root, pid)
    os.makedirs(os.path.join(d, "exports"), exist_ok=True)
    with open(os.path.join(d, "project.json"), "w") as f:
        json.dump({"id": pid, **meta}, f)
    return d


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = str(tmp_path)
    monkeypatch.setattr(ingest, "PROJECTS", root)
    monkeypatch.setattr(server, "_wl_root", lambda: os.path.join(root, "_wl"))
    monkeypatch.setenv("AUTO_APPEND", "1")
    return root


def test_paused_ids_follow_the_library_pause(lib):
    _proj(lib, "hound_5", series="Hound", series_id="hound", chapter="5")
    _proj(lib, "mumu_3", series="Mumu", series_id="mumu", chapter="3")
    assert server._paused_series_ids() == set()
    autopilot.set_series(lib, "hound", "pause")
    assert server._paused_series_ids() == {"hound"}
    autopilot.set_series(lib, "hound", "resume")
    assert server._paused_series_ids() == set()


def test_auto_append_skips_a_paused_series(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_auto_append_inputs",
                        lambda: {"hound": ([], {}, []), "mumu": ([], {}, [])})
    monkeypatch.setattr(auto_append, "decide",
                        lambda *a, **k: calls.append(a) or {"action": "none", "why": "x"})
    _proj(lib, "hound_5", series="Hound", series_id="hound", chapter="5")
    _proj(lib, "mumu_3", series="Mumu", series_id="mumu", chapter="3")
    autopilot.set_series(lib, "hound", "pause")
    out = {d["series"]: d for d in server._auto_append_pass(apply=False)}
    assert out["hound"] == {"action": "none", "why": "series paused by you", "series": "hound"}
    assert len(calls) == 1                      # only mumu was decided


def _merge(lib, sid):
    _proj(lib, f"{sid}_7", series=sid, series_id=sid, chapter="7")   # its video went to Drive
    rdir = _proj(lib, f"{sid}_ch7-7", kind="range", series_id=sid, chapters_start=7, chapters_end=7)
    meta = {"merged_from": [{"project": f"{sid}_7", "name": "final.mp4",
                             "review": {"status": "approved"}, "queue_ids": ["q1"]}]}
    return rdir, meta


def test_releasing_a_paused_merge_requeues_and_fetches_nothing(lib, monkeypatch):
    requeued, fetched = [], []
    monkeypatch.setattr(server._pq, "requeue", lambda root, qid: requeued.append(qid))
    monkeypatch.setattr(server, "_restore_piece_quietly", lambda cp, n: fetched.append(cp))
    autopilot.set_series(lib, "hound", "pause")
    rdir, meta = _merge(lib, "hound")
    pieces, restored = server._release_merge_pieces(rdir, meta)
    assert restored == ["hound_7"] and requeued == [] and fetched == []
    # an unpaused series still gets its chapters back as before
    rdir, meta = _merge(lib, "mumu")
    server._release_merge_pieces(rdir, meta)
    assert requeued == ["q1"]


def test_drive_fetch_never_recreates_a_deleted_chapter(lib, monkeypatch):
    def fake_fetch(pdir, name):                 # drive_store.download makes the folder
        os.makedirs(os.path.join(pdir, "exports"), exist_ok=True)
        open(os.path.join(pdir, "exports", name), "wb").write(b"v")
    monkeypatch.setattr(server, "_restore_from_drive", fake_fetch)
    gone = os.path.join(lib, "hound_9")         # deleted before the fetch began
    server._restore_piece_quietly(gone, "final.mp4")
    assert not os.path.exists(gone)

    cp = _proj(lib, "hound_8", series_id="hound", chapter="8")
    def deleted_during(pdir, name):             # moved to the bin while downloading
        os.remove(os.path.join(pdir, "project.json"))
        fake_fetch(pdir, name)
    monkeypatch.setattr(server, "_restore_from_drive", deleted_during)
    server._restore_piece_quietly(cp, "final.mp4")
    assert not os.path.exists(cp)

    live = _proj(lib, "hound_10", series_id="hound", chapter="10")
    monkeypatch.setattr(server, "_restore_from_drive", fake_fetch)
    server._restore_piece_quietly(live, "final.mp4")
    assert os.path.isfile(os.path.join(live, "exports", "final.mp4"))


def test_library_id_and_chapter_id_differ(lib, monkeypatch):
    # live data: Library "fog-land" (mirror webtoon:9299), chapters "fog-land-9299_48"
    import watchlist
    url = "https://www.webtoons.com/en/action/fog-land/episode-48/viewer?title_no=9299&episode_no=48"
    data = {"series": [{"id": "fog-land", "mirrors": [{"series_key": "webtoon:9299"}]}]}
    monkeypatch.setattr(watchlist, "load", lambda root: data)
    _proj(lib, "fog-land-9299_48", series="Fog Land", series_id="fog-land-9299", chapter="48", url=url)
    autopilot.set_series(lib, "fog-land", "pause")
    assert server._paused_series_ids() == {"fog-land-9299"}
