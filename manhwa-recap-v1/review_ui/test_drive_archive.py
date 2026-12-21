"""Drive as the archive (owner, 2026-11-01): posted videos leave Railway only
once Drive holds the same bytes; merges fetch missing pieces from Drive."""
import json
import os

import pytest

import server as srv


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    p = root / "s_5"
    (p / "exports").mkdir(parents=True)
    (p / "exports" / "v.mp4").write_bytes(b"x" * 10)
    import ingest
    monkeypatch.setattr(ingest, "PROJECTS", str(root))
    monkeypatch.setattr(srv._drive, "configured", lambda: True)
    monkeypatch.setattr(srv._pq, "protected", lambda r: set())
    monkeypatch.setattr(srv, "_ev", lambda *a, **k: None)
    return p


def _posted(p, ok=True):
    (p / srv.PUBLISHES_NAME).write_text(json.dumps(
        {"v.mp4": {"results": [{"status": "published" if ok else "failed"}]}}))


def test_posted_and_verified_is_removed(proj, monkeypatch):
    _posted(proj)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: True)
    monkeypatch.setattr(srv, "_drive_copy", lambda *a: pytest.fail("no re-upload when Drive already matches"))
    srv._drive_archive_pass()
    assert not (proj / "exports" / "v.mp4").exists()


def test_unverified_copy_keeps_the_file(proj, monkeypatch):
    _posted(proj)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: False)
    sent = []
    monkeypatch.setattr(srv, "_drive_copy", lambda d, n: sent.append(n) or {"ok": 1})
    srv._drive_archive_pass()
    assert sent == ["v.mp4"] and (proj / "exports" / "v.mp4").exists()


@pytest.mark.parametrize("why", ["not posted", "posting"])
def test_unposted_or_posting_is_never_touched(proj, monkeypatch, why):
    _posted(proj, ok=(why == "posting"))
    if why == "posting":
        monkeypatch.setattr(srv._pq, "protected", lambda r: {("s_5", "v.mp4")})
        monkeypatch.setattr(srv._pq, "load", lambda r: {"items": [{"project": "s_5", "name": "v.mp4", "status": "posting"}]})
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: True)
    srv._drive_archive_pass()
    assert (proj / "exports" / "v.mp4").exists()


def _queued(proj, monkeypatch, review="approved", age_min=120):
    monkeypatch.setattr(srv._pq, "protected", lambda r: {("s_5", "v.mp4")})
    monkeypatch.setattr(srv._pq, "load", lambda r: {"items": [{"project": "s_5", "name": "v.mp4", "status": "queued"}]})
    (proj / "reviews.json").write_text(json.dumps({"v.mp4": {"status": review}}))
    t = __import__("time").time() - age_min * 60
    os.utime(proj / "exports" / "v.mp4", (t, t))


def test_approved_and_queued_goes_to_drive(proj, monkeypatch):
    """Owner, 2026-12-04: once approved, the video is saved to Drive and leaves the server."""
    _queued(proj, monkeypatch)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: True)
    srv._drive_archive_pass()
    assert not (proj / "exports" / "v.mp4").exists()


@pytest.mark.parametrize("review,age_min,verified", [("review_pending", 120, True), ("approved", 5, True),
                                                     ("approved", 120, False)])
def test_queued_kept_when_unapproved_fresh_or_unverified(proj, monkeypatch, review, age_min, verified):
    _queued(proj, monkeypatch, review, age_min)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: verified)
    monkeypatch.setattr(srv, "_drive_copy", lambda d, n: None)
    srv._drive_archive_pass()
    assert (proj / "exports" / "v.mp4").exists()


def test_post_fetches_archived_video_back(tmp_path, monkeypatch):
    p = tmp_path / "s_6"
    (p / "exports").mkdir(parents=True)
    monkeypatch.setattr(srv, "project_dir_for", lambda pid: str(p))
    monkeypatch.setattr(srv, "_ev", lambda *a, **k: None)
    got = []
    monkeypatch.setattr(srv, "_restore_from_drive", lambda d, n: got.append(n))
    srv._restore_for_post("s_6", "v.mp4")
    assert got == ["v.mp4"]
    (p / "exports" / "w.mp4").write_bytes(b"x")
    monkeypatch.setattr(srv, "_restore_from_drive", lambda d, n: pytest.fail("file is here: no download"))
    srv._restore_for_post("s_6", "w.mp4")


def test_post_refused_when_drive_copy_missing(tmp_path, monkeypatch):
    p = tmp_path / "s_7"
    (p / "exports").mkdir(parents=True)
    monkeypatch.setattr(srv, "project_dir_for", lambda pid: str(p))

    def boom(d, n):
        raise RuntimeError("gone and has no Drive copy")
    monkeypatch.setattr(srv, "_restore_from_drive", boom)
    with pytest.raises(srv.HTTPException) as e:
        srv._restore_for_post("s_7", "v.mp4")
    assert e.value.status_code == 409


def test_merge_piece_comes_back_from_drive(tmp_path, monkeypatch):
    p = tmp_path / "s_4"
    (p / "exports").mkdir(parents=True)
    (p / "drive.json").write_text(json.dumps({"video": "old.mp4", "files": {"video": {"id": "v9"}}}))
    monkeypatch.setattr(srv, "_ev", lambda *a, **k: None)
    got = []
    monkeypatch.setattr(srv._drive, "download", lambda fid, dest: got.append((fid, dest)) or dest)
    assert srv._export_or_drive(str(p)) == "old.mp4"
    srv._restore_from_drive(str(p), "old.mp4")
    assert got == [("v9", os.path.join(str(p), "exports", "old.mp4"))]
    with pytest.raises(RuntimeError, match="no Drive copy"):
        srv._restore_from_drive(str(p), "other.mp4")


def _merged(p, hours_ago):
    import time
    (p / "reviews.json").write_text(json.dumps(
        {"v.mp4": {"status": "merged", "merged_into": "s_ch1-5", "merged_at": time.time() - hours_ago * 3600}}))


def test_chapter_inside_a_merge_leaves_after_a_day(proj, monkeypatch):
    # owner, 2026-11-05: merged chapters live in Drive, not on Railway
    _merged(proj, 25)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: True)
    srv._drive_archive_pass()
    assert not (proj / "exports" / "v.mp4").exists()


def test_fresh_merge_or_unverified_copy_keeps_the_chapter(proj, monkeypatch):
    _merged(proj, 0.5)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: True)
    srv._drive_archive_pass()
    assert (proj / "exports" / "v.mp4").exists()                 # still within MERGED_KEEP_HOURS
    _merged(proj, 25)
    monkeypatch.setattr(srv._drive, "verify", lambda d, n: False)
    monkeypatch.setattr(srv, "_drive_copy", lambda d, n: None)  # Drive copy failed
    srv._drive_archive_pass()
    assert (proj / "exports" / "v.mp4").exists()


def test_unmerge_fetches_a_piece_back_from_drive(tmp_path, monkeypatch):
    import ingest
    root = tmp_path / "projects"
    cp = root / "s_5"
    (cp / "exports").mkdir(parents=True)
    (cp / "reviews.json").write_text(json.dumps({"v.mp4": {"status": "merged", "merged_into": "s_ch4-5"}}))
    monkeypatch.setattr(ingest, "PROJECTS", str(root))
    monkeypatch.setattr(srv, "_ev", lambda *a, **k: None)
    got = []
    monkeypatch.setattr(srv, "_restore_from_drive", lambda d, n: got.append((os.path.basename(d), n)))
    srv._release_merge_pieces(str(root / "s_ch4-5"), {"merged_from": [{"project": "s_5", "name": "v.mp4", "review": None}]})
    import time
    for _ in range(50):
        if got:
            break
        time.sleep(0.02)
    assert got == [("s_5", "v.mp4")]


def _in_drive(proj):
    (proj / "exports" / "v.mp4").unlink()
    (proj / "drive.json").write_text(json.dumps({"video": "v.mp4", "files": {"video": {"id": "f1"}}}))


def test_queued_video_in_drive_is_not_gone(proj):
    """Owner 2026-12-21: approved videos kept in Drive showed 'the video file is gone' in Ready to post."""
    _in_drive(proj)
    assert "the video file no longer exists" not in srv._local_post_blockers("s_5", "v.mp4")
    assert srv._local_post_blockers("s_5", "other.mp4") == ["the video file no longer exists"]


def test_queued_video_in_drive_has_its_card(proj):
    _in_drive(proj)
    (proj / srv.PUBLISH_NAME).write_text(json.dumps({"v.mp4": {"title": "[1-2] T | S", "targets": ["recap:youtube"]}}))
    r = srv._studio_drive_row("s_5", "v.mp4")
    assert r["in_drive"] and r["title"] == "[1-2] T | S" and r["targets"] == ["recap:youtube"]
    (proj / "drive.json").unlink()
    assert srv._studio_drive_row("s_5", "v.mp4") is None
