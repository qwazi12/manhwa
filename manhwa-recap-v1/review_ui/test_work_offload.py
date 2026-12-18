"""Railway holds only the chapters being worked on; Drive holds the rest
(owner, 2026-12-06). A folder leaves Railway only after Drive's copy matches;
anything that needs it fetches it back first."""
import hashlib
import json
import os

import pytest

import work_offload as wo


class FakeDrive:
    def __init__(self):
        self.files, self.n, self.corrupt, self.down = {}, 0, False, 0

    def install(self, mp):
        d = wo._drive
        mp.setattr(d, "folder_id", lambda: "ROOT")
        mp.setattr(d, "find_or_create_folder", lambda name, parent, _open=None: f"{parent}/{name}")
        mp.setattr(d, "upload", self.upload)
        mp.setattr(d, "meta", self.meta)
        mp.setattr(d, "download", self.download)

    def upload(self, path, name, parent, stop=None, _open=None):
        self.n += 1
        data = open(path, "rb").read()
        fid = f"f{self.n}"
        self.files[fid] = data + (b"!" if self.corrupt else b"")
        b = self.files[fid]
        return {"id": fid, "size": str(len(b)), "md5Checksum": hashlib.md5(b).hexdigest()}

    def meta(self, fid, _open=None):
        b = self.files[fid]
        return {"id": fid, "size": str(len(b)), "md5Checksum": hashlib.md5(b).hexdigest(), "trashed": False}

    def download(self, fid, dest, stop=None, _open=None):
        self.down += 1
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        open(dest, "wb").write(self.files[fid])
        return dest


@pytest.fixture
def drive(monkeypatch):
    f = FakeDrive()
    f.install(monkeypatch)
    return f


@pytest.fixture
def ch(tmp_path):
    p = tmp_path / "s_5"
    for i in range(4):
        (p / "pages").mkdir(parents=True, exist_ok=True)
        (p / "pages" / f"{i:03d}.jpg").write_bytes(b"page%d" % i * 100)
    (p / "pages" / "_cover.jpg").write_bytes(b"cover")
    (p / "crops" / "sub").mkdir(parents=True)
    for i in range(3):
        (p / "crops" / f"p{i}.png").write_bytes(b"crop%d" % i * 200)
    (p / "crops" / "sub" / "x.png").write_bytes(b"nested")
    (p / "audio").mkdir()
    (p / "audio" / "beat_000.mp3").write_bytes(b"mp3" * 50)
    return p


def _tree(path):
    return {os.path.relpath(os.path.join(b, n), path): open(os.path.join(b, n), "rb").read()
            for b, _d, ns in os.walk(path) for n in ns}


def test_offload_then_restore_round_trip(ch, drive):
    before = {k: _tree(ch / k) for k in ("pages", "crops", "audio")}
    res = wo.offload(str(ch), "Series", "5", free_bytes=10 ** 12)
    assert set(res) == {"pages", "crops", "audio"} and all(r["sent"] and r["freed"] > 0 for r in res.values())
    assert not (ch / "crops").exists() and not (ch / "audio").exists()
    # the cover and the first 3 pages stay for thumbnails of other chapters
    assert sorted(os.listdir(ch / "pages")) == ["000.jpg", "001.jpg", "002.jpg", "_cover.jpg"]
    assert sorted(wo.offloaded(str(ch))) == ["audio", "crops", "pages"]
    assert wo.ensure_local(str(ch)) == ["pages", "crops", "audio"]
    assert {k: _tree(ch / k) for k in ("pages", "crops", "audio")} == before
    assert wo.offloaded(str(ch)) == [] and not (ch / ".offload").exists()


def test_mismatched_drive_copy_keeps_the_folder(ch, drive):
    drive.corrupt = True
    res = wo.offload(str(ch), "Series", "5", kinds=["crops"], free_bytes=10 ** 12)
    assert "does not match" in res["crops"]["error"]
    assert (ch / "crops" / "p0.png").exists() and wo.offloaded(str(ch)) == []


def test_no_room_to_pack_keeps_the_folder(ch, drive):
    res = wo.offload(str(ch), "Series", "5", kinds=["crops"], free_bytes=0)
    assert "not enough free space" in res["crops"]["error"] and (ch / "crops").exists() and drive.n == 0


def test_unchanged_after_restore_is_not_sent_twice(ch, drive):
    wo.offload(str(ch), "S", "5", kinds=["crops"], free_bytes=10 ** 12)
    wo.ensure_local(str(ch), ["crops"])
    sent = drive.n
    res = wo.offload(str(ch), "S", "5", kinds=["crops"], free_bytes=10 ** 12)
    assert res["crops"]["sent"] is False and drive.n == sent and not (ch / "crops").exists()


def test_new_files_after_offload_merge_with_drive_copy(ch, drive):
    """A new revision lands after _revisions went to Drive: the new zip holds old + new."""
    (ch / "_revisions").mkdir()
    (ch / "_revisions" / "old.json").write_text("old")
    wo.offload(str(ch), "S", "5", kinds=["_revisions"], free_bytes=10 ** 12)
    assert not (ch / "_revisions").exists()
    (ch / "_revisions").mkdir()
    (ch / "_revisions" / "new.json").write_text("new")
    wo.offload(str(ch), "S", "5", kinds=["_revisions"], free_bytes=10 ** 12)
    wo.ensure_local(str(ch), ["_revisions"])
    assert sorted(os.listdir(ch / "_revisions")) == ["new.json", "old.json"]


def test_unsafe_zip_names_are_refused(tmp_path):
    import zipfile
    z = tmp_path / "bad.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("../escape.txt", "x")
    with pytest.raises(wo.OffloadError):
        wo._unpack(str(z), str(tmp_path / "out"))
    assert not (tmp_path / "escape.txt").exists()


def test_restore_failure_raises_and_keeps_record(ch, drive, monkeypatch):
    wo.offload(str(ch), "S", "5", kinds=["crops"], free_bytes=10 ** 12)
    monkeypatch.setattr(wo._drive, "download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gone")))
    with pytest.raises(wo.OffloadError):
        wo.ensure_local(str(ch), ["crops"])
    assert wo.offloaded(str(ch)) == ["crops"]


def test_chapter_is_done_rules():
    held = {"s_1-6": {"series": "s", "span": (1, 6), "why": "approved, not posted yet"}}
    assert wo.chapter_is_done({"posted": {"v": 1}}, held) == "posted"
    assert "inside s_1-6" in wo.chapter_is_done({"posted": {}, "range": False, "span": (3, 3), "series": "s"}, held)
    assert wo.chapter_is_done({"posted": {}, "range": False, "span": (7, 7), "series": "s"}, held) is None
    assert wo.chapter_is_done({"posted": {}, "range": False, "span": (3, 3), "series": "t"}, held) is None


# ---- server wiring ---------------------------------------------------------
import server as srv  # noqa: E402


@pytest.fixture
def root(tmp_path, monkeypatch, drive):
    import ingest
    r = tmp_path / "projects"
    r.mkdir()
    monkeypatch.setattr(ingest, "PROJECTS", str(r))
    monkeypatch.setattr(srv._drive, "configured", lambda: True)
    monkeypatch.setattr(srv, "_ev", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_retention_queued", lambda: [])
    monkeypatch.setattr(srv, "get_active_project_id", lambda: "")
    monkeypatch.setattr(srv, "_drive_place", lambda pdir: ("S", "1"))
    monkeypatch.setattr(srv, "JOBS", {})
    monkeypatch.setattr(srv, "INGEST", {})
    return r


def _chapter(root, pid, posted):
    p = root / pid
    (p / "crops").mkdir(parents=True)
    (p / "crops" / "a.png").write_bytes(b"a" * 100)
    (p / "project.json").write_text(json.dumps({"chapter": pid.rsplit("_", 1)[1], "series_id": "s"}))
    if posted:
        (p / "publishes.json").write_text(json.dumps({"v.mp4": {"results": [{"status": "published", "published_at": 1}]}}))
    return p


def test_plan_sends_only_finished_and_idle_chapters(root, monkeypatch):
    _chapter(root, "s_1", posted=True)
    _chapter(root, "s_2", posted=False)
    _chapter(root, "s_3", posted=True)
    srv.JOBS["j"] = {"project": "s_3", "status": "running"}
    plan = {x["project"]: x for x in srv._work_offload_plan()}
    assert set(plan) == {"s_1"} and plan["s_1"]["why"] == "posted"


def test_active_chapter_is_never_sent(root, monkeypatch):
    _chapter(root, "s_1", posted=True)
    monkeypatch.setattr(srv, "get_active_project_id", lambda: "s_1")
    assert srv._work_offload_plan() == []


def test_pass_frees_and_switch_off_sends_nothing(root, monkeypatch):
    p = _chapter(root, "s_1", posted=True)
    monkeypatch.setattr(srv, "WORK_OFFLOAD", False)
    assert srv._work_offload_pass() is None and (p / "crops").exists()
    monkeypatch.setattr(srv, "WORK_OFFLOAD", True)
    monkeypatch.setattr(wo.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    out = srv._work_offload_pass()
    assert out["chapters"] == 1 and out["freed_bytes"] == 100 and not (p / "crops").exists()


def test_render_fetches_work_back_first(root, monkeypatch):
    p = _chapter(root, "s_1", posted=True)
    monkeypatch.setattr(wo.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    srv._work_offload_pass()
    assert not (p / "crops").exists()
    seen = {}
    monkeypatch.setattr(srv, "_do_run_finalize_job", lambda jid: seen.setdefault("crops", (p / "crops" / "a.png").exists()))
    srv.JOBS["j1"] = {"project": "s_1", "status": "queued"}
    srv._run_finalize_job("j1")
    assert seen["crops"] is True and wo.offloaded(str(p)) == []


def test_render_without_drive_copy_errors_cleanly(root, monkeypatch):
    p = _chapter(root, "s_1", posted=True)
    monkeypatch.setattr(wo.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    srv._work_offload_pass()
    monkeypatch.setattr(wo._drive, "download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gone")))
    monkeypatch.setattr(srv, "_do_run_finalize_job", lambda jid: pytest.fail("must not render without its files"))
    srv.JOBS["j2"] = {"project": "s_1", "status": "queued"}
    srv._run_finalize_job("j2")
    assert srv.JOBS["j2"]["status"] == "error" and "Drive" in srv.JOBS["j2"]["error"]


def test_merge_thumbnail_fetches_chapter_crops(root, monkeypatch):
    import thumbnail_studio as ts
    p = _chapter(root, "s_1", posted=True)
    monkeypatch.setattr(wo.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    srv._work_offload_pass()
    assert ts.WORK_FETCH is not None
    assert ts.panel_paths(str(p)) == [str(p / "crops" / "a.png")]


# ---- idle unfinished chapters (owner, 2026-12-18) --------------------------
def _age(p, days):
    import time as _t
    t = _t.time() - days * 86400
    for base, dirs, files in os.walk(p):
        for n in dirs + files:
            os.utime(os.path.join(base, n), (t, t))
    os.utime(p, (t, t))


def test_idle_days_ignores_offload_record(tmp_path):
    p = tmp_path / "s_1"
    (p / "crops").mkdir(parents=True)
    _age(p, 10)
    (p / wo.RECORD).write_text("{}")             # its own bookkeeping
    os.utime(p, (os.stat(p / "crops").st_mtime,) * 2)
    assert wo.idle_days(str(p)) >= 9.9
    (p / "hand.json").write_text("{}")           # real work
    assert wo.idle_days(str(p)) < 0.1
    assert wo.idle_days(str(tmp_path / "missing")) is None


def test_plan_sends_idle_unfinished_chapter(root, monkeypatch):
    old = _chapter(root, "s_2", posted=False)
    _age(old, 8)
    fresh = _chapter(root, "s_3", posted=False)
    _age(fresh, 2)
    plan = {x["project"]: x for x in srv._work_offload_plan()}
    assert set(plan) == {"s_2"} and plan["s_2"]["why"].startswith("not finished, untouched 8")
    assert "crops" in plan["s_2"]["kinds"]
    monkeypatch.setattr(srv, "WORK_IDLE_DAYS", 0)             # switch off
    assert srv._work_offload_plan() == []


def test_idle_rule_skips_claimed_busy_and_merges(root, monkeypatch):
    import hand_made
    for pid in ("s_2", "s_3"):
        _age(_chapter(root, pid, posted=False), 30)
    m = root / "s_ch1-6"
    (m / "crops").mkdir(parents=True)
    (m / "crops" / "x.png").write_bytes(b"x")
    (m / "project.json").write_text(json.dumps({"kind": "range", "chapters_start": 1, "chapters_end": 6, "series_id": "s"}))
    _age(m, 30)
    monkeypatch.setattr(hand_made, "claims", lambda r, now=None: {"s_2": {"by": "w"}})
    srv.JOBS["j"] = {"project": "s_3", "status": "queued"}
    assert srv._work_offload_plan() == []


def test_hand_panels_come_back_from_drive(root, monkeypatch):
    p = _chapter(root, "s_2", posted=False)
    _age(p, 30)
    monkeypatch.setattr(wo.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    srv._work_offload_pass()
    assert not (p / "crops").exists()
    r = srv.api_hand_panel("s_2", "a")
    assert (p / "crops" / "a.png").read_bytes() == b"a" * 100 and r.path.endswith("a.png")


# ---- 2026-12-18 incident: unnamed chapters shared one Drive folder ---------
class BinningDrive(FakeDrive):
    """Like Drive: an upload bins a same-named file in the same folder."""
    def __init__(self):
        super().__init__()
        self.names, self.trashed = {}, set()

    def install(self, mp):
        super().install(mp)
        mp.setattr(wo._drive, "untrash", self.untrash)

    def upload(self, path, name, parent, stop=None, _open=None):
        for fid, key in list(self.names.items()):
            if key == (parent, name):
                self.trashed.add(fid)
        out = super().upload(path, name, parent, stop, _open)
        self.names[out["id"]] = (parent, name)
        return out

    def meta(self, fid, _open=None):
        return {**super().meta(fid), "trashed": fid in self.trashed}

    def download(self, fid, dest, stop=None, _open=None):
        assert fid not in self.trashed, "that Drive copy is in the bin"
        return super().download(fid, dest, stop, _open)

    def untrash(self, fid, _open=None):
        self.trashed.discard(fid)
        return {}


def test_two_chapters_in_one_folder_both_come_back(tmp_path, monkeypatch):
    d = BinningDrive()
    d.install(monkeypatch)
    pdirs = []
    for pid in ("s_1", "s_2"):
        p = tmp_path / pid
        (p / "crops").mkdir(parents=True)
        (p / "crops" / "a.png").write_bytes(pid.encode() * 50)
        wo.offload(str(p), "", "", free_bytes=10 ** 12)          # same (unnamed) folder
        pdirs.append(p)
    assert not d.trashed                                          # names differ now
    for p in pdirs:
        wo.ensure_local(str(p))
        assert (p / "crops" / "a.png").read_bytes() == p.name.encode() * 50


def test_restore_takes_a_binned_copy_back_out(tmp_path, monkeypatch):
    d = BinningDrive()
    d.install(monkeypatch)
    p = tmp_path / "s_1"
    (p / "crops").mkdir(parents=True)
    (p / "crops" / "a.png").write_bytes(b"z" * 10)
    wo.offload(str(p), "S", "1", free_bytes=10 ** 12)
    d.trashed.add(wo.record(str(p))["crops"]["id"])               # binned by an old same-named upload
    assert wo.ensure_local(str(p)) == ["crops"]
    assert (p / "crops" / "a.png").read_bytes() == b"z" * 10 and not d.trashed


def test_drive_place_uses_folder_name_without_project_json(tmp_path):
    p = tmp_path / "0tqq-a-space-marine-gets-a-status-window_11"
    p.mkdir()
    series, chapter = srv._drive_place(str(p))
    assert chapter == "11" and "Space Marine" in series
