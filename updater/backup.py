"""User-data snapshots (``~/.myclaw``) — create, verify, restore."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Dict, List, Optional

from .layout import Layout, timestamp

log = logging.getLogger("zensynora.updater")

# Regenerable or bulky folders that do not need to survive an update. Only
# skipped at the top of the data folder: a restore replaces the whole folder,
# so a user's own "logs" folder inside knowledge/ must stay in the backup.
# ``models`` and ``bin`` hold multi-GB local LLMs / fastembed / llama.cpp
# binaries and are preserved in-place across restores.
EXCLUDE_DIRS = {
    "semantic_cache", "task_logs", "logs", "sandbox", "__pycache__", "benchmarks",
    "models", "bin",
}
_SKIP_EVERYWHERE = {"__pycache__"}
# SQLite side files: the database is copied with SQLite's online-backup API
# (a consistent copy that already contains them).
_SQLITE_SIDE = ("-wal", "-shm", "-journal")
# Files up to this size are read into memory before archiving, so a file the
# running server rewrites meanwhile is still stored consistently.
_READ_WHOLE = 64 * 1024 * 1024
# Favor update latency over a few percent of archive size. Full backups still
# retain the SHA-256 digest, and restore validates the gzip stream while reading.
COMPRESS_LEVEL = 1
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


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


class _Archiver:
    """Writes one tree into a tar, tolerating a live data folder."""

    def __init__(self, tar: tarfile.TarFile, scratch: Path, sqlite_cache_dir: Optional[Path] = None):
        self.tar = tar
        self.scratch = scratch
        self.sqlite_cache_dir = sqlite_cache_dir
        self.files = 0
        self.vanished = 0
        self.sqlite_cache_hits = 0
        self._cache_index: Dict[str, List[int]] = {}
        self._cache_dirty = False
        if self.sqlite_cache_dir is not None:
            self.sqlite_cache_dir.mkdir(parents=True, exist_ok=True)
            idx = self.sqlite_cache_dir / "index.json"
            try:
                raw = json.loads(idx.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._cache_index = raw
            except (OSError, ValueError):
                self._cache_index = {}

    def save_cache_index(self) -> None:
        if self.sqlite_cache_dir is None or not self._cache_dirty:
            return
        idx = self.sqlite_cache_dir / "index.json"
        tmp = idx.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._cache_index), encoding="utf-8")
        os.replace(tmp, idx)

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
        cached_file: Optional[Path] = None
        cache_key = arcname
        st: Optional[os.stat_result] = None
        has_active_sidecar = any(
            (path.with_name(path.name + s)).exists() and (path.with_name(path.name + s)).stat().st_size > 0
            for s in _SQLITE_SIDE
        )
        if self.sqlite_cache_dir is not None and not has_active_sidecar:
            digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]
            cached_file = self.sqlite_cache_dir / f"{digest}.sqlite"
            try:
                st = path.stat()
                prev = self._cache_index.get(cache_key)
                if prev == [st.st_size, st.st_mtime_ns] and cached_file.is_file():
                    self.sqlite_cache_hits += 1
                    info = self.tar.gettarinfo(str(cached_file), arcname)
                    info.mode, info.mtime = st.st_mode & 0o7777, st.st_mtime
                    info.uid, info.gid = st.st_uid, st.st_gid
                    with open(cached_file, "rb") as f:
                        self.tar.addfile(info, f)
                    self.files += 1
                    return True
            except OSError:
                st = None

        try:
            _snapshot_sqlite(path, snap)
            st = path.stat()
        except (sqlite3.Error, OSError) as e:
            log.debug("  %s: consistent SQLite copy failed (%s); archiving the raw file", path, e)
            snap.unlink(missing_ok=True)
            return False
        try:
            if cached_file is not None and not has_active_sidecar:
                try:
                    _link_or_copy(snap, cached_file)
                    self._cache_index[cache_key] = [st.st_size, st.st_mtime_ns]
                    self._cache_dirty = True
                except OSError:
                    pass
            info = self.tar.gettarinfo(str(snap), arcname)
            info.mode, info.mtime = st.st_mode & 0o7777, st.st_mtime
            info.uid, info.gid = st.st_uid, st.st_gid
            with open(snap, "rb") as f:
                self.tar.addfile(info, f)
        finally:
            snap.unlink(missing_ok=True)
        self.files += 1
        return True


def _write_archive(
    archive: Path,
    scratch: Path,
    fill,
    sqlite_cache_dir: Optional[Path] = None,
) -> Dict:
    """Write ``archive`` via ``fill(_Archiver)``; returns sha256/bytes/entries/compression."""
    pigz = shutil.which("pigz")
    compression = "gzip"
    with open(archive, "wb") as raw:
        with _HashingWriter(raw) as out:
            if pigz:
                compression = "pigz"
                proc = subprocess.Popen(
                    [pigz, f"-{COMPRESS_LEVEL}", "-c"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
                assert proc.stdin is not None and proc.stdout is not None
                import threading

                def _pump() -> None:
                    while True:
                        chunk = proc.stdout.read(1 << 16)
                        if not chunk:
                            break
                        out.write(chunk)

                t = threading.Thread(target=_pump, daemon=True)
                t.start()
                try:
                    with tarfile.open(fileobj=proc.stdin, mode="w|") as tar:
                        arch = _Archiver(tar, scratch, sqlite_cache_dir=sqlite_cache_dir)
                        fill(arch)
                        arch.save_cache_index()
                finally:
                    proc.stdin.close()
                    t.join()
                    rc = proc.wait()
                if rc != 0:
                    raise RuntimeError(f"pigz exited with status {rc}")
            else:
                with tarfile.open(fileobj=out, mode="w:gz", compresslevel=COMPRESS_LEVEL) as tar:
                    arch = _Archiver(tar, scratch, sqlite_cache_dir=sqlite_cache_dir)
                    fill(arch)
                    arch.save_cache_index()
        raw.flush()
        os.fsync(raw.fileno())
    os.chmod(archive, 0o600)
    if arch.vanished:
        log.info("  %d file(s) disappeared while backing up (temporary files) — skipped", arch.vanished)
    return {
        "sha256": out.sha.hexdigest(),
        "bytes": out.size,
        "entries": arch.files,
        "compression": compression,
        "sqlite_cache_hits": arch.sqlite_cache_hits,
    }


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
    sqlite_cache = layout.base / "cache" / "sqlite"
    try:
        if layout.data_dir.exists():
            name = "user-data.tar.gz"
            info = _write_archive(
                work / name,
                scratch,
                lambda a: a.add_tree(layout.data_dir, layout.data_dir.name, frozenset(EXCLUDE_DIRS)),
                sqlite_cache_dir=sqlite_cache,
            )
            _verify_archive(work / name, expected_bytes=info["bytes"])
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


def _verify_archive(
    archive: Path,
    expected_sha256: Optional[str] = None,
    expected_bytes: Optional[int] = None,
) -> None:
    """Verify the flushed archive size in O(1), or full SHA-256 when ``expected_sha256`` is given."""
    if expected_bytes is not None and archive.stat().st_size != expected_bytes:
        raise RuntimeError(f"Backup archive {archive} failed verification (size mismatch)")
    if expected_sha256 and _sha256(archive) != expected_sha256:
        raise RuntimeError(f"Backup archive {archive} failed verification (checksum mismatch)")


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    try:
        tar.extractall(dest, filter="data")  # Python 3.12+ / patched 3.11
    except TypeError:  # pragma: no cover - very old Python
        dest_root = dest.resolve()
        for m in tar.getmembers():
            target = (dest / m.name).resolve()
            if not target.is_relative_to(dest_root):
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
