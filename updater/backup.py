"""User-data snapshots (``~/.myclaw``) — create, verify, restore."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import time
from pathlib import Path
from typing import Dict, List, Optional

from .layout import Layout, timestamp

log = logging.getLogger("zensynora.updater")

# Regenerable or bulky folders that do not need to survive an update. Only
# skipped at the top of the data folder: a restore replaces the whole folder,
# so a user's own "logs" folder inside knowledge/ must stay in the backup.
EXCLUDE_DIRS = {"semantic_cache", "task_logs", "logs", "sandbox", "__pycache__", "benchmarks"}
_SKIP_EVERYWHERE = {"__pycache__"}
# SQLite side files: the database is copied with SQLite's online-backup API
# (a consistent copy that already contains them).
_SQLITE_SIDE = ("-wal", "-shm", "-journal")
# Files up to this size are read into memory before archiving, so a file the
# running server rewrites meanwhile is still stored consistently.
_READ_WHOLE = 64 * 1024 * 1024
# gzip level 3: several times faster than the default 9, archives ~10% larger.
COMPRESS_LEVEL = 3
PARTIAL = ".partial"

# Files inside a release directory that belong to the user, not to the code.
RELEASE_USER_FILES = [".env", "data"]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class _HashingWriter(io.BufferedIOBase):
    """File wrapper that hashes what is written (no second read for the checksum)."""

    def __init__(self, f):
        super().__init__()
        self._f = f
        self.sha = hashlib.sha256()
        self.size = 0

    def write(self, data) -> int:
        self.sha.update(data)
        self.size += len(data)
        return self._f.write(data)

    def flush(self) -> None:
        self._f.flush()


def _is_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _snapshot_sqlite(src: Path, dst: Path) -> None:
    s = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()


class _Archiver:
    """Writes one tree into a tar, tolerating a live data folder."""

    def __init__(self, tar: tarfile.TarFile, scratch: Path):
        self.tar = tar
        self.scratch = scratch
        self.files = 0
        self.vanished = 0

    def add_tree(self, root: Path, arc_root: str, top_level_skip: frozenset = frozenset()) -> None:
        self.add_path(root, arc_root)
        for dirpath, dirnames, filenames in os.walk(root):
            here = Path(dirpath)
            rel = here.relative_to(root)
            keep = []
            for d in sorted(dirnames):
                if d in _SKIP_EVERYWHERE or (not rel.parts and d in top_level_skip):
                    continue
                full = here / d
                self.add_path(full, f"{arc_root}/{(rel / d).as_posix()}")
                if not full.is_symlink():
                    keep.append(d)
            dirnames[:] = keep
            snapshotted = set()
            for name in sorted(n for n in filenames if not n.endswith(_SQLITE_SIDE)):
                if name.endswith((".pyc", ".pyo")):
                    continue
                full = here / name
                arc = f"{arc_root}/{(rel / name).as_posix()}"
                if not full.is_symlink() and _is_sqlite(full) and self._add_sqlite(full, arc):
                    snapshotted.add(name)
                else:
                    self.add_path(full, arc)
            for name in sorted(n for n in filenames if n.endswith(_SQLITE_SIDE)):
                if name[:name.rindex("-")] not in snapshotted:
                    self.add_path(here / name, f"{arc_root}/{(rel / name).as_posix()}")

    def add_path(self, path: Path, arcname: str) -> None:
        try:
            info = self.tar.gettarinfo(str(path), arcname)
        except FileNotFoundError:
            self.vanished += 1  # deleted by the running server meanwhile (temp file)
            return
        if info is None:  # socket / unsupported type
            return
        if not info.isreg():
            self.tar.addfile(info)
            return
        try:
            with open(path, "rb") as f:
                if info.size <= _READ_WHOLE:
                    data = f.read()
                    info.size = len(data)
                    self.tar.addfile(info, io.BytesIO(data))
                else:
                    self.tar.addfile(info, f)
        except FileNotFoundError:
            self.vanished += 1
            return
        self.files += 1

    def _add_sqlite(self, path: Path, arcname: str) -> bool:
        snap = self.scratch / f"db-{self.files}.sqlite"
        try:
            _snapshot_sqlite(path, snap)
            st = path.stat()
        except (sqlite3.Error, OSError) as e:
            log.debug("  %s: consistent SQLite copy failed (%s); archiving the raw file", path, e)
            snap.unlink(missing_ok=True)
            return False
        try:
            info = self.tar.gettarinfo(str(snap), arcname)
            info.mode, info.mtime = st.st_mode & 0o7777, st.st_mtime
            info.uid, info.gid = st.st_uid, st.st_gid
            with open(snap, "rb") as f:
                self.tar.addfile(info, f)
        finally:
            snap.unlink(missing_ok=True)
        self.files += 1
        return True


def _write_archive(archive: Path, scratch: Path, fill) -> Dict:
    """Write ``archive`` via ``fill(_Archiver)``; returns sha256/bytes of the file."""
    with open(archive, "wb") as raw:
        with _HashingWriter(raw) as out:
            with tarfile.open(fileobj=out, mode="w:gz", compresslevel=COMPRESS_LEVEL) as tar:
                arch = _Archiver(tar, scratch)
                fill(arch)
        raw.flush()
        os.fsync(raw.fileno())
    os.chmod(archive, 0o600)
    if arch.vanished:
        log.info("  %d file(s) disappeared while backing up (temporary files) — skipped", arch.vanished)
    return {"sha256": out.sha.hexdigest(), "bytes": out.size, "entries": arch.files}


def _unique_dir(parent: Path, name: str) -> Path:
    target, n = parent / name, 1
    while target.exists() or (parent / (target.name + PARTIAL)).exists():
        n += 1
        target = parent / f"{name}-{n}"
    return target


def create_backup(
    layout: Layout,
    label: str,
    release_dir: Optional[Path] = None,
    extra_manifest: Optional[Dict] = None,
) -> Path:
    """Snapshot user data (+ user files of the active release). Returns the backup dir.

    Written into ``<name>.partial`` and renamed when complete and verified, so
    a failed or interrupted backup never looks like a usable one.
    """
    layout.ensure_dirs()
    bdir = _unique_dir(layout.backups, f"{timestamp()}-{label}")
    work = bdir.with_name(bdir.name + PARTIAL)
    work.mkdir(mode=0o700)
    started = time.monotonic()
    manifest: Dict = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "label": label,
        "data_dir": str(layout.data_dir),
        "files": {},
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    scratch = work / ".scratch"
    scratch.mkdir()
    try:
        if layout.data_dir.exists():
            name = "user-data.tar.gz"
            info = _write_archive(work / name, scratch, lambda a: a.add_tree(
                layout.data_dir, layout.data_dir.name, frozenset(EXCLUDE_DIRS)))
            _verify_archive(work / name, info["sha256"])
            manifest["files"][name] = info
        else:
            log.info("  no user data at %s yet — nothing to back up", layout.data_dir)

        if release_dir is not None:
            present = [n for n in RELEASE_USER_FILES if (release_dir / n).exists()]
            if present:
                name = "release-files.tar.gz"

                def fill(a: _Archiver) -> None:
                    for item in present:
                        if (release_dir / item).is_dir() and not (release_dir / item).is_symlink():
                            a.add_tree(release_dir / item, item)
                        else:
                            a.add_path(release_dir / item, item)

                info = _write_archive(work / name, scratch, fill)
                manifest["files"][name] = {**info, "items": present}

        shutil.rmtree(scratch)
        (work / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.rename(work, bdir)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    size = sum(f.get("bytes", 0) for f in manifest["files"].values())
    log.info("  backup written: %s (%d MB, %.1fs)", bdir, size // 1_000_000, time.monotonic() - started)
    return bdir


def _verify_archive(archive: Path, expected_sha256: Optional[str] = None) -> None:
    """Read the archive once: gzip CRC/length check and (optionally) the checksum."""
    h = hashlib.sha256()

    class _Reader(io.RawIOBase):
        def __init__(self, f):
            self._f = f

        def readable(self) -> bool:
            return True

        def readinto(self, b) -> int:
            n = self._f.readinto(b)
            if n:
                h.update(memoryview(b)[:n])
            return n

    with open(archive, "rb") as f:
        with gzip.GzipFile(fileobj=io.BufferedReader(_Reader(f), 1 << 20), mode="rb") as gz:
            while gz.read(1 << 20):
                pass
        h.update(f.read())  # anything after the gzip stream
    if expected_sha256 and h.hexdigest() != expected_sha256:
        raise RuntimeError(f"Backup archive {archive} failed verification (checksum mismatch)")


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    try:
        tar.extractall(dest, filter="data")  # Python 3.12+ / patched 3.11
    except TypeError:  # pragma: no cover - very old Python
        for m in tar.getmembers():
            target = (dest / m.name).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise ValueError(f"Unsafe path in archive: {m.name}")
        tar.extractall(dest)


def restore_backup(layout: Layout, backup_dir: Path, take_safety_copy: bool = True) -> Optional[Path]:
    """Replace ``~/.myclaw`` with the snapshot in ``backup_dir``.

    The current data is first moved aside (and snapshotted) so a restore can
    itself be undone. Returns the safety backup dir, if one was taken.
    """
    archive = backup_dir / "user-data.tar.gz"
    if not archive.exists():
        log.info("  backup %s has no user-data archive; data left as is", backup_dir.name)
        return None

    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    expected = manifest.get("files", {}).get("user-data.tar.gz", {}).get("sha256")
    if expected and _sha256(archive) != expected:
        raise RuntimeError(f"Backup {backup_dir.name} is corrupted (checksum mismatch)")

    safety = None
    if take_safety_copy and layout.data_dir.exists():
        safety = create_backup(layout, "before-restore")

    parent = layout.data_dir.parent
    staging = parent / f".{layout.data_dir.name}.restore-{timestamp()}"
    staging.mkdir()
    try:
        with tarfile.open(archive, "r:gz") as tar:
            _safe_extract(tar, staging)
        restored = staging / layout.data_dir.name
        if not restored.is_dir():
            raise RuntimeError("Backup archive does not contain the data directory")
        old = parent / f".{layout.data_dir.name}.old-{timestamp()}"
        if layout.data_dir.exists():
            os.rename(layout.data_dir, old)
        try:
            os.rename(restored, layout.data_dir)
        except OSError:
            if old.exists() and not layout.data_dir.exists():
                os.rename(old, layout.data_dir)  # never leave the user without a data folder
            raise
        # Regenerable folders were excluded from the backup; keep the current ones.
        if old.exists():
            for name in EXCLUDE_DIRS:
                if (old / name).exists() and not (layout.data_dir / name).exists():
                    os.rename(old / name, layout.data_dir / name)
            shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    log.info("  user data restored from %s", backup_dir.name)
    return safety


# Files that must survive every update: settings + API keys, the config key,
# the knowledge base (v0.7.1). Patterns are relative to the data directory.
PROTECTED = ("config.json", ".config_key", "knowledge_*.db", "vectors.db", "knowledge_gaps.jsonl")
PROTECTED_DIRS = ("knowledge/",)


def _protected(rel: str) -> bool:
    import fnmatch

    return rel.startswith(PROTECTED_DIRS) or any(fnmatch.fnmatch(rel, p) for p in PROTECTED)


def ensure_user_data(layout: Layout, backup_dir: Path, release_dir: Optional[Path] = None) -> List[str]:
    """Put back any protected file that is missing after an update.

    Compares ``~/.myclaw`` (and the new release's ``.env``) with the pre-update
    backup and restores only what is *missing*; files a migration changed on
    purpose are kept. Returns the restored paths (relative).
    """
    restored: List[str] = []
    archive = backup_dir / "user-data.tar.gz"
    if archive.exists():
        top = layout.data_dir.name
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                parts = Path(member.name).parts
                if len(parts) < 2 or parts[0] != top or ".." in parts:
                    continue
                rel = "/".join(parts[1:])
                dst = layout.data_dir.joinpath(*parts[1:])
                if not _protected(rel) or dst.exists():
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if src is None:
                    continue
                with open(dst, "wb") as out:
                    shutil.copyfileobj(src, out)
                os.chmod(dst, member.mode & 0o777 or 0o600)
                os.utime(dst, (member.mtime, member.mtime))
                restored.append(rel)
    rel_archive = backup_dir / "release-files.tar.gz"
    if release_dir is not None and rel_archive.exists():
        with tarfile.open(rel_archive, "r:gz") as tar:
            for member in tar.getmembers():
                if member.isfile() and member.name == ".env" and not (release_dir / ".env").exists():
                    src = tar.extractfile(member)
                    if src is not None:
                        (release_dir / ".env").write_bytes(src.read())
                        os.chmod(release_dir / ".env", 0o600)
                        restored.append(".env (program folder)")
    return restored


def restore_release_files(backup_dir: Path, release_dir: Path) -> None:
    archive = backup_dir / "release-files.tar.gz"
    if archive.exists():
        with tarfile.open(archive, "r:gz") as tar:
            _safe_extract(tar, release_dir)
