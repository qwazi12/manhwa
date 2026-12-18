"""Railway holds only the chapters being worked on; Drive holds the rest
(owner, 2026-12-06: "Railway holds only the chapters being worked on, and
Drive holds everything else").

A finished chapter's work folders -- pages/, crops/, audio/ and _revisions/ --
are packed one zip per folder, uploaded next to the chapter's video in the
Shared Drive (<Series>/Ch <N>/<folder>.zip) and deleted here ONLY after
Drive reports the same size and MD5 as the zip we made. Anything that needs
them again (a render, a board edit, opening the chapter, a merge thumbnail)
calls ensure_local() first, which downloads the zip (checksum checked) and
unpacks it.

One zip per folder, not one Drive file per image: a Shared Drive holds at most
400,000 items and a chapter has hundreds of crops.

Record: <chapter>/offload.json
  {"<folder>": {"id", "md5", "size", "files", "bytes", "fingerprint",
                "folder_id", "at", "local": bool, "restored_at"}}
"local": False means the folder lives in Drive only.

Kept here whatever happens: the series cover and the first pages
(pages/_cover.* and the first KEEP_PAGES page images), which thumbnails of
other chapters and merges read without opening this chapter.

Credentials and the Drive calls come from drive_store (service account,
Shared Drive, bounded retries)."""
import hashlib
import json
import os
import shutil
import threading
import time
import zipfile

import drive_store as _drive

RECORD = "offload.json"
KINDS = ("pages", "crops", "audio", "_revisions")
KEEP_PAGES = 3
COVER_PREFIX = "_cover"
PAGE_EXT = (".webp", ".jpg", ".jpeg", ".png")
TMP = ".offload"
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class OffloadError(Exception):
    pass


def lock_for(pdir):
    """One lock per chapter: an offload and a restore never overlap."""
    key = os.path.abspath(pdir)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def record(pdir):
    try:
        with open(os.path.join(pdir, RECORD), encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(pdir, rec):
    tmp = os.path.join(pdir, RECORD + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=1)
    os.replace(tmp, os.path.join(pdir, RECORD))


def _files(path):
    """Relative paths of every file under path, sorted."""
    out = []
    for base, _dirs, names in os.walk(path):
        for n in names:
            out.append(os.path.relpath(os.path.join(base, n), path))
    return sorted(out)


def _size(path):
    total = 0
    for rel in _files(path):
        try:
            total += os.path.getsize(os.path.join(path, rel))
        except OSError:
            pass
    return total


def fingerprint(path):
    """Names + sizes + whole-second mtimes: changes when the folder does."""
    h = hashlib.sha1()
    for rel in _files(path):
        try:
            st = os.stat(os.path.join(path, rel))
        except OSError:
            continue
        h.update(f"{rel}\0{st.st_size}\0{int(st.st_mtime)}\n".encode())
    return h.hexdigest()


def keep_files(kind, path):
    """Files that stay here after the folder goes to Drive."""
    if kind != "pages":
        return set()
    names = sorted(n for n in os.listdir(path) if os.path.isfile(os.path.join(path, n)))
    cover = {n for n in names if n.startswith(COVER_PREFIX)}
    pages = [n for n in names if n.lower().endswith(PAGE_EXT) and n not in cover][:KEEP_PAGES]
    return cover | set(pages)


def offloaded(pdir):
    """Folders of this chapter that are in Drive only right now."""
    return [k for k, v in record(pdir).items() if isinstance(v, dict) and v.get("local") is False]


def candidates(pdir):
    """Folders here with something to send: {kind: bytes}."""
    out = {}
    for kind in KINDS:
        path = os.path.join(pdir, kind)
        if not os.path.isdir(path):
            continue
        keep = keep_files(kind, path)
        if any(rel not in keep for rel in _files(path)):
            out[kind] = _size(path)
    return out


def _pack(src, dest):
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
        for rel in _files(src):
            z.write(os.path.join(src, rel), rel)
    return dest


def _unpack(zpath, dest):
    """Extract into dest, never outside it, never over a file that is already there."""
    real = os.path.realpath(dest)
    n = 0
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            name = info.filename
            target = os.path.realpath(os.path.join(dest, name))
            if os.path.isabs(name) or ".." in name.replace("\\", "/").split("/") or \
                    not (target == real or target.startswith(real + os.sep)):
                raise OffloadError(f"unsafe name in the zip: {name!r}")
            if info.is_dir() or os.path.exists(target):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target + ".part", "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            os.replace(target + ".part", target)
            n += 1
    return n


def _remove_sent(kind, path):
    """Delete what Drive now holds; keep the cover/first pages."""
    keep = keep_files(kind, path)
    if not keep:
        shutil.rmtree(path)
        return
    for rel in _files(path):
        if rel not in keep:
            os.remove(os.path.join(path, rel))
    for base, dirs, _names in os.walk(path, topdown=False):
        for d in dirs:
            try:
                os.rmdir(os.path.join(base, d))
            except OSError:
                pass


def offload(pdir, series, chapter, kinds=None, free_bytes=None, _open=None):
    """Send these folders to Drive and delete them here once Drive's copy
    matches. Returns {kind: {"freed": bytes, "sent": bool} | {"error": str}}."""
    out = {}
    with lock_for(pdir):
        rec = record(pdir)
        todo = candidates(pdir)
        for kind in (kinds or KINDS):
            if kind not in todo:
                continue
            path = os.path.join(pdir, kind)
            try:
                if (rec.get(kind) or {}).get("local") is False:
                    # new files arrived after it went to Drive: merge Drive's copy
                    # back first, so the new zip replaces it without losing anything
                    _restore_one(pdir, kind, rec, _open=_open)
                out[kind] = _offload_one(pdir, kind, path, rec, series, chapter, free_bytes, _open)
            except Exception as e:  # noqa — one folder failing never costs the others
                out[kind] = {"error": str(e)[:300]}
            _save(pdir, rec)
    return out


def _offload_one(pdir, kind, path, rec, series, chapter, free_bytes, _open):
    fp = fingerprint(path)
    size = _size(path)
    prev = rec.get(kind) if isinstance(rec.get(kind), dict) else {}
    sent = False
    if prev.get("id") and prev.get("fingerprint") == fp and prev.get("md5"):
        # unchanged since it came back from Drive: check Drive still has it, don't re-send
        m = _drive.meta(prev["id"], _open=_open)
        if m.get("trashed") or m.get("md5Checksum") != prev["md5"]:
            prev = {}
    else:
        prev = {}
    if not prev:
        free = shutil.disk_usage(pdir).free if free_bytes is None else free_bytes
        if free < size + 256 * 1024 ** 2:
            raise OffloadError(f"not enough free space to pack {kind} ({size // 1024 ** 2} MB)")
        root = _drive.folder_id()
        if not root:
            raise OffloadError("the Drive folder is not set")
        s_id = _drive.find_or_create_folder(series or "Unknown series", root, _open=_open)
        c_id = _drive.find_or_create_folder(f"Ch {chapter}" if chapter else "Chapter", s_id, _open=_open)
        tmpd = os.path.join(pdir, TMP)
        os.makedirs(tmpd, exist_ok=True)
        zpath = os.path.join(tmpd, f"{kind.lstrip('_')}.zip")
        # named after the chapter folder: an upload bins a same-named file in its
        # Drive folder, so two chapters placed in one folder (a version, a chapter
        # with no name on record) must never share a name
        zname = f"{os.path.basename(os.path.abspath(pdir))}_{kind.lstrip('_')}.zip"
        try:
            _pack(path, zpath)
            up = _drive.upload(zpath, zname, c_id, _open=_open)
            if not up.get("id") or not _drive._same(zpath, up):
                raise OffloadError(f"Drive's copy of {kind} does not match (size/MD5) — kept here")
            prev = {"id": up["id"], "md5": up.get("md5Checksum"), "size": int(up.get("size") or 0),
                    "folder_id": c_id, "files": len(_files(path)), "bytes": size, "fingerprint": fp,
                    "at": time.time()}
            sent = True
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
    rec[kind] = {**prev, "local": False, "offloaded_at": time.time()}
    _remove_sent(kind, path)
    return {"freed": size - (_size(path) if os.path.isdir(path) else 0), "sent": sent}


def _restore_one(pdir, kind, rec, _open=None):
    r = rec[kind]
    tmpd = os.path.join(pdir, TMP)
    os.makedirs(tmpd, exist_ok=True)
    zpath = os.path.join(tmpd, f"{kind.lstrip('_')}.zip")
    try:
        # a same-named upload into the same Drive folder used to bin the copy
        # before it (2026-12-18: unnamed chapters shared one folder). It is ours
        # and its id is recorded: take it back out of the bin, then fetch it.
        if _drive.meta(r["id"], _open=_open).get("trashed"):
            _drive.untrash(r["id"], _open=_open)
        _drive.download(r["id"], zpath, _open=_open)      # size + MD5 checked
        dest = os.path.join(pdir, kind)
        os.makedirs(dest, exist_ok=True)
        keep = keep_files(kind, dest)
        extra = [f for f in _files(dest) if f not in keep]   # arrived after it went to Drive
        _unpack(zpath, dest)                             # files already here win
    except Exception as e:  # noqa
        raise OffloadError(f"could not fetch {kind} back from Drive: {str(e)[:200]}")
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    # same as Drive's copy only when nothing new was here: then a later offload
    # needn't send it again; with new files it must (old + new in one zip)
    rec[kind] = {**r, "local": True, "restored_at": time.time(),
                 "fingerprint": None if extra else fingerprint(os.path.join(pdir, kind))}
    _save(pdir, rec)


def ensure_local(pdir, kinds=None, _open=None):
    """Bring back every folder of this chapter that lives in Drive only.
    Returns the kinds restored. Raises OffloadError when one can't be."""
    done = []
    with lock_for(pdir):
        rec = record(pdir)
        for kind in (kinds or KINDS):
            r = rec.get(kind)
            if not isinstance(r, dict) or r.get("local") is not False:
                continue
            _restore_one(pdir, kind, rec, _open=_open)
            done.append(kind)
    return done


def idle_days(pdir, now=None):
    """Days since anything in this chapter folder last changed: the folder,
    its top-level files and its sub-folders (a file written inside crops/
    changes crops/). Its own offload bookkeeping does not count. None when
    unreadable."""
    now = time.time() if now is None else now
    newest = None
    try:
        newest = os.stat(pdir).st_mtime
        with os.scandir(pdir) as it:
            for e in it:
                if e.name in (RECORD, RECORD + ".tmp", TMP):
                    continue
                try:
                    m = e.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                newest = m if newest is None else max(newest, m)
    except OSError:
        return None
    return max(0.0, (now - newest) / 86400.0)


def chapter_is_done(p, held):
    """Why a surveyed chapter (retention.survey) is finished, or None.
    Finished = its own video is posted, or a merged video that holds it is
    posted, approved or in the posting queue (retention's held merges)."""
    if p.get("posted"):
        return "posted"
    if p.get("range") or not p.get("span"):
        return None
    for h, hp in held.items():
        if hp["series"] == p["series"] and hp["span"][0] <= p["span"][0] <= hp["span"][1]:
            return f"inside {h} ({hp['why']})"
    return None
