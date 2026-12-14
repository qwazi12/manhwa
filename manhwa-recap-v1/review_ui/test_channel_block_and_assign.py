"""Owner 2026-12-14: Naver series post only to Heron (recap:youtube); the 13
once posted on Flamingo never post anywhere. An explicit registry assignment
beats the series' saved default targets; the upload refuses anything else."""
import json
import os

import pytest

import channels as ch
import ingest
import server

REG = {"version": 1, "default_channel": "flamingo",
       "blocked_series": ["fog-land"],
       "channels": [{"id": "flamingo", "name": "Flamingo", "targets": ["mk:youtube"], "series": []},
                    {"id": "heron", "name": "Heron Recaps", "targets": ["recap:youtube"],
                     "series": ["eleceed"]}]}


def test_registry_validation():
    assert ch.problems(REG) == []
    bad = json.loads(json.dumps(REG))
    bad["blocked_series"] = ["eleceed"]
    assert any("both blocked and assigned" in p for p in ch.problems(bad))
    bad["blocked_series"] = "fog-land"
    assert any("blocked_series" in p for p in ch.problems(bad))


def test_check_targets():
    assert ch.check_targets(REG, {"fog-land-9299", "fog-land"}, ["recap:youtube"]).startswith("this series is blocked")
    assert "refused: mk:youtube" in ch.check_targets(REG, {"eleceed"}, ["mk:youtube"])
    assert ch.check_targets(REG, {"eleceed"}, ["recap:youtube"]) == ""
    assert ch.check_targets(REG, {"murim-login"}, ["mk:youtube"]) == ""        # unassigned: as before
    assert ch.summary(REG, ["eleceed", "fog-land", "murim-login"])["unassigned_series"] == ["murim-login"]


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = str(tmp_path)
    monkeypatch.setattr(ingest, "PROJECTS", root)
    ch.save(root, REG)
    url = "https://www.webtoons.com/en/action/eleceed/episode-3/viewer?title_no=1571&episode_no=3"
    data = {"series": [{"id": "eleceed", "mirrors": [{"series_key": "webtoon:1571"}]},
                       {"id": "fog-land", "mirrors": [{"series_key": "webtoon:9299"}]}]}
    import watchlist
    monkeypatch.setattr(watchlist, "load", lambda r: data)
    monkeypatch.setattr(server, "_wl_root", lambda: os.path.join(root, "_wl"))
    server._LIB_IDS.update(at=0.0, map={})
    for pid, meta in (("eleceed-1571_3", {"series_id": "eleceed-1571", "chapter": "3", "url": url}),
                      ("eleceed-1571_ch3-4", {"series_id": "eleceed-1571", "kind": "range",
                                              "chapters_start": 3, "chapters_end": 4}),
                      ("fog-land-9299_50", {"series_id": "fog-land-9299", "chapter": "50",
                                            "url": url.replace("eleceed", "fog-land").replace("1571", "9299")}),
                      ("murim-login_9", {"series_id": "murim-login", "chapter": "9"})):
        d = os.path.join(root, pid)
        os.makedirs(d)
        json.dump({"id": pid, **meta}, open(os.path.join(d, "project.json"), "w"))
    return root


def test_library_id_reaches_chapters_and_merges(lib):
    assert server._series_ids_of(os.path.join(lib, "eleceed-1571_3")) == {"eleceed-1571", "eleceed"}
    # a merged video has no link of its own: it borrows the chapter's
    assert server._series_ids_of(os.path.join(lib, "eleceed-1571_ch3-4")) == {"eleceed-1571", "eleceed"}
    assert server._assigned_channel_targets(os.path.join(lib, "eleceed-1571_ch3-4")) == ["recap:youtube"]
    assert server._channel_targets(os.path.join(lib, "eleceed-1571_3")) == ["recap:youtube"]
    assert server._assigned_channel_targets(os.path.join(lib, "murim-login_9")) == []
    assert server._channel_targets(os.path.join(lib, "murim-login_9")) == ["mk:youtube"]


def test_upload_guard(lib):
    assert server._channel_guard(os.path.join(lib, "eleceed-1571_3"), ["mk:youtube"]).startswith("this series posts only to Heron")
    assert server._channel_guard(os.path.join(lib, "eleceed-1571_3"), ["recap:youtube"]) == ""
    assert "blocked" in server._channel_guard(os.path.join(lib, "fog-land-9299_50"), ["recap:youtube"])
    assert server._channel_guard(os.path.join(lib, "murim-login_9"), ["mk:youtube"]) == ""


def test_no_registry_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "PROJECTS", str(tmp_path))
    d = tmp_path / "x_1"
    d.mkdir()
    (d / "project.json").write_text(json.dumps({"series_id": "x", "chapter": "1"}))
    assert server._channel_guard(str(d), ["mk:youtube"]) == ""
    assert server._assigned_channel_targets(str(d)) == []
