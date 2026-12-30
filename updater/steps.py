"""The individual update steps. Order is defined in ``default_pipeline()``."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from . import UPDATER_PROTOCOL, app_backup
from .backup import RELEASE_USER_FILES, _safe_extract, create_backup, ensure_user_data, restore_backup
from .layout import read_version, version_tuple
from .pipeline import Context, Handoff, NothingToDo, Step, UpdateError, _safe_rollback, clean_env, sh

log = logging.getLogger("zensynora.updater")

COPY_IGNORE = shutil.ignore_patterns(
    ".git", "venv", ".venv", "node_modules", "__pycache__", "*.pyc", ".pytest_cache",
    ".mypy_cache", "graphify-out", ".update.lock",
)
MIN_FREE_BYTES = 1_500_000_000


def build_python() -> str:
    """System interpreter used to create the new venv (never a venv python)."""
    for cand in (os.environ.get("ZENSYNORA_PYTHON"), shutil.which("python3")):
        if cand and Path(cand).exists():
            prefix = sh([cand, "-c", "import sys; print(sys.prefix == sys.base_prefix)"], check=False)
            if prefix.returncode == 0 and prefix.stdout.strip() == "True":
                return cand
    return getattr(sys, "_base_executable", sys.executable)


def _venv_bin(release: Path, name: str) -> Path:
    sub = "Scripts" if os.name == "nt" else "bin"
    exe = f"{name}.exe" if os.name == "nt" and not name.endswith(".exe") else name
    return release / "venv" / sub / exe


def check_venv_support(py: str, ver: str, fast: bool = False) -> None:
    """Fail early (before any download) when Python cannot make a venv with pip.

    Debian/Ubuntu ship venv/ensurepip as a separate package (python3.X-venv);
    without it the build step failed half-way with a long pip/ensurepip error.
    """
    if fast:
        r = sh([py, "-c", "import venv, ensurepip"], check=False, timeout=30)
        if r.returncode == 0:
            return
    with tempfile.TemporaryDirectory() as tmp:
        vdir = Path(tmp) / "v"
        r = sh([py, "-m", "venv", vdir], check=False, timeout=300)
        pip_bin = vdir / ("Scripts" if os.name == "nt" else "bin") / ("pip.exe" if os.name == "nt" else "pip")
        pip_ok = r.returncode == 0 and pip_bin.exists()
    if not pip_ok:
        raise UpdateError(
            f"Python {ver} cannot create virtual environments with pip. Install the venv package "
            f"first, e.g.  sudo apt install python{ver}-venv  (Debian/Ubuntu)  or  "
            "sudo dnf install python3-pip  (Fedora), then update again.")


def venv_python(release: Path) -> Path:
    return _venv_bin(release, "python")


# ── 1. Preflight ─────────────────────────────────────────────────────────────
class Preflight(Step):
    name = "preflight"
    description = "Checking the current installation"

    def run(self, ctx: Context) -> None:
        lay = ctx.layout
        lay.ensure_dirs()
        cur = lay.current_release_dir()
        if cur is None:
            raise UpdateError(
                f"No installation found at {lay.source}. Install first with install-online.sh."
            )
        if (cur / ".git").exists() and not ctx.opts.force:
            raise UpdateError(
                f"{cur} is a git checkout. Update it with `git pull` + install.sh, "
                "or pass --force to convert it into a managed install."
            )
        ctx.current_dir = cur
        ctx.current_version = read_version(cur)
        log.info("  installed: %s (%s)", ctx.current_version, cur)

        py = build_python()
        ver = sh([py, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"]).stdout.strip()
        if version_tuple(ver) < version_tuple("3.11.5"):
            raise UpdateError(f"Python {ver} found; ZenSynora needs 3.11.5 or newer.")
        check_venv_support(py, ver, fast=venv_python(cur).exists())
        ctx.extra["build_python"] = py

        free = shutil.disk_usage(lay.base).free
        if free < MIN_FREE_BYTES:
            raise UpdateError(
                f"Only {free // 1_000_000} MB free in {lay.base}; need about "
                f"{MIN_FREE_BYTES // 1_000_000} MB for a side-by-side update."
            )

        if ctx.opts.manage_service and shutil.which("systemctl"):
            r = sh(["systemctl", "is-active", "--quiet", "myclaw"], check=False)
            ctx.service_was_active = r.returncode == 0
            if ctx.service_was_active:
                log.info("  systemd service 'myclaw' is running (will be restarted)")


# ── 2. Fetch the new release ─────────────────────────────────────────────────
class FetchRelease(Step):
    name = "fetch"
    description = "Getting the new version"

    def run(self, ctx: Context) -> None:
        lay = ctx.layout
        incoming = lay.releases / f".incoming-{ctx.stamp}-{os.getpid()}"
        ctx.extra["incoming"] = incoming
        kind, value = ctx.opts.source_kind, ctx.opts.source_value

        if kind == "dir":
            src = Path(value).expanduser().resolve()
            if not (src / "pyproject.toml").exists():
                raise UpdateError(f"{src} does not look like a ZenSynora source tree")
            shutil.copytree(src, incoming, ignore=COPY_IGNORE, symlinks=True)
        else:
            if kind == "git":
                url = f"https://codeload.github.com/{ctx.opts.repo}/tar.gz/{value}"
                log.info("  downloading %s", url)
                tmp = Path(tempfile.mkstemp(suffix=".tar.gz")[1])
                try:
                    with urllib.request.urlopen(url, timeout=120) as resp, open(tmp, "wb") as out:
                        shutil.copyfileobj(resp, out)
                    self._extract(tmp, incoming)
                finally:
                    tmp.unlink(missing_ok=True)
            elif kind == "archive":
                self._extract(Path(value).expanduser(), incoming)
            else:
                raise UpdateError(f"Unknown source kind: {kind}")

        if not (incoming / "pyproject.toml").exists() or not (incoming / "myclaw").is_dir():
            raise UpdateError("Downloaded source is incomplete (pyproject.toml / myclaw missing)")

        new_version = read_version(incoming)
        cur_v = version_tuple(ctx.current_version or "0")
        new_v = version_tuple(new_version)
        if new_v == cur_v and not ctx.opts.force:
            raise NothingToDo(f"Already on {new_version}. Use --force to reinstall it.")
        if new_v < cur_v and not (ctx.opts.allow_downgrade or ctx.opts.force):
            raise UpdateError(
                f"Source is older ({new_version}) than installed ({ctx.current_version}). "
                "Use --allow-downgrade to install it anyway (or `rollback`)."
            )
        ctx.new_version = new_version
        ctx.new_id = f"{new_version}-{ctx.stamp}"
        n = 1
        # Fixed in v0.7.1: after a hand-over the new updater can start in the
        # same second as the old one, whose staged copy already uses this name.
        while (lay.releases / ctx.new_id).exists():
            n += 1
            ctx.new_id = f"{new_version}-{ctx.stamp}-{n}"
        ctx.new_dir = lay.releases / ctx.new_id
        os.rename(incoming, ctx.new_dir)
        log.info("  new version: %s -> %s", ctx.current_version, new_version)

    @staticmethod
    def _extract(archive: Path, dest: Path) -> None:
        tmp = dest.parent / (dest.name + ".x")
        tmp.mkdir(parents=True)
        try:
            if zipfile.is_zipfile(archive):
                with zipfile.ZipFile(archive) as z:
                    for name in z.namelist():
                        target = (tmp / name).resolve()
                        if not str(target).startswith(str(tmp.resolve())):
                            raise UpdateError(f"Unsafe path in archive: {name}")
                    z.extractall(tmp)
            else:
                with tarfile.open(archive) as tar:
                    _safe_extract(tar, tmp)
            entries = [p for p in tmp.iterdir()]
            root = entries[0] if len(entries) == 1 and entries[0].is_dir() else tmp
            os.rename(root, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def rollback(self, ctx: Context) -> None:
        if ctx.extra.get("keep_staged"):
            return
        for p in (ctx.extra.get("incoming"), ctx.new_dir):
            if p and Path(p).exists():
                shutil.rmtree(p, ignore_errors=True)


# ── 2b. Let a newer updater take over ────────────────────────────────────────
class HandoffIfNewer(Step):
    name = "handoff"
    description = "Checking for a newer updater"

    def should_run(self, ctx: Context) -> bool:
        return not ctx.extra.get("no_handoff")

    def run(self, ctx: Context) -> None:
        init = ctx.new_dir / "updater" / "__init__.py"
        if not init.exists():
            return
        ns: dict = {}
        try:
            exec(compile(init.read_text(encoding="utf-8"), str(init), "exec"), ns)
        except Exception:
            return
        if int(ns.get("UPDATER_PROTOCOL", 0)) > UPDATER_PROTOCOL:
            log.info("  the new version ships a newer updater — handing over to it")
            ctx.extra["keep_staged"] = True
            raise Handoff(ctx.new_dir)


# ── 3. Back up user data ─────────────────────────────────────────────────────
class BackupUserData(Step):
    name = "backup"
    description = "Backing up your settings and data (~/.myclaw)"

    def should_run(self, ctx: Context) -> bool:
        return not ctx.opts.no_backup

    def run(self, ctx: Context) -> None:
        ctx.backup_dir = create_backup(
            ctx.layout,
            f"{ctx.current_version}-to-{ctx.new_version}",
            release_dir=ctx.current_dir,
            extra_manifest={
                "from_version": ctx.current_version,
                "to_version": ctx.new_version,
                "from_release": str(ctx.current_dir),
            },
        )
    # No rollback: a backup is never deleted automatically on failure.


# ── 3b. Optional backup of the installed program folder (v0.7.1) ─────────────
class BackupAppFolder(Step):
    """Archive the selected portion of the running version.

    The old folder is never modified by an update (the new version is built
    next to it), but if anything goes wrong — a crash half-way through, a
    disk problem, a first update that moves a legacy install — the rollback
    checks the folder against the inventory taken here and puts the archived
    copy back if it differs. Result: a failed update leaves the install
    exactly as it was.
    """

    name = "backup-app"
    description = "Backing up the installed program code"
    skippable = True

    def should_run(self, ctx: Context) -> bool:
        return not ctx.opts.no_backup and ctx.opts.app_backup != "none" and ctx.backup_dir is not None

    def run(self, ctx: Context) -> None:
        folder = ctx.current_dir
        mode = ctx.opts.app_backup
        inv = app_backup.inventory(folder, mode)  # one walk: size check, archive and later comparison
        need = app_backup.folder_size(folder, inv=inv) // 2 + 200_000_000  # compressed estimate + margin
        free = shutil.disk_usage(ctx.layout.base).free
        if mode == "full" and free < need + MIN_FREE_BYTES:
            mode = "code"
            inv = app_backup.for_mode(inv, mode)
            ctx.note("Not enough free disk space for a full program-folder backup including venv/; "
                     "backed up everything except venv/ instead.")
            need = app_backup.folder_size(folder, inv=inv) // 2 + 200_000_000
        if free < need + MIN_FREE_BYTES // 3:
            ctx.note(f"Not enough free disk space for an optional program-folder archive; "
                     f"skipped it (the mandatory user-data backup remains at {ctx.backup_dir}).")
            ctx.extra["app_backup_mode"] = "none"
            _add_to_manifest(ctx.backup_dir, {"app_folder": str(folder), "app_backup_mode": "none"})
            return
        app_backup.snapshot(folder, ctx.backup_dir, mode, inv=inv)
        ctx.extra["app_folder"] = str(folder)
        ctx.extra["app_backup_mode"] = mode
        _add_to_manifest(ctx.backup_dir, {"app_folder": str(folder), "app_backup_mode": mode})

    def rollback(self, ctx: Context) -> None:
        folder = ctx.extra.get("app_folder")
        if not folder or not ctx.backup_dir or not (ctx.backup_dir / app_backup.INVENTORY).exists():
            return
        diffs = app_backup.differences(Path(folder), ctx.backup_dir)
        if not diffs:
            log.info("  previous program folder verified: unchanged")
            return
        log.warning("  previous program folder differs from the backup (%d+ changes, e.g. %s) — restoring it",
                    len(diffs), diffs[0])
        app_backup.restore(Path(folder), ctx.backup_dir)
        left = app_backup.differences(Path(folder), ctx.backup_dir)
        if left:
            log.error("  program folder still differs after restore: %s", "; ".join(left[:5]))
        else:
            log.info("  previous program folder restored and verified")


def _add_to_manifest(backup_dir: Path, fields: dict) -> None:
    path = backup_dir / "manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.update(fields)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ── 4. Carry user files from the old release into the new one ───────────────
class CarryOverUserFiles(Step):
    name = "carry-over"
    description = "Copying your release-local files (.env, data/)"

    def run(self, ctx: Context) -> None:
        for name in RELEASE_USER_FILES:
            src = ctx.current_dir / name
            if not src.exists():
                continue
            dst = ctx.new_dir / name
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst)
            log.info("  kept %s", name)


def _norm_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def optional_specs(release_dir: Path) -> Dict[str, str]:
    """``{normalised package name: requirement}`` from a release's optional extras."""
    try:
        import tomllib

        data = tomllib.loads((Path(release_dir) / "pyproject.toml").read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: Dict[str, str] = {}
    for reqs in (data.get("project", {}).get("optional-dependencies", {}) or {}).values():
        for req in reqs or []:
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(req))
            if m:
                out.setdefault(_norm_name(m.group(1)), str(req).strip())
    return out


def _tree_digest(root: Path, names: tuple[str, ...]) -> str:
    """Fast content digest of selected files/dirs under *root*."""
    h = hashlib.sha256()
    for name in names:
        p = root / name
        if p.is_file():
            h.update(name.encode("utf-8"))
            h.update(p.read_bytes())
        elif p.is_dir():
            for dp, dns, fns in os.walk(p):
                dns[:] = sorted(d for d in dns if d not in ("node_modules", "dist", ".git"))
                for fn in sorted(fns):
                    fp = Path(dp) / fn
                    h.update(fp.relative_to(root).as_posix().encode("utf-8"))
                    h.update(fp.read_bytes())
    return h.hexdigest()


# ── 5. Build: venv, Python packages, web UI ──────────────────────────────────
class BuildRelease(Step):
    name = "build"
    description = "Installing the new version side by side (old one keeps working)"

    def run(self, ctx: Context) -> None:
        if ctx.opts.skip_webui:
            self._build_python(ctx)
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            py_fut = pool.submit(self._build_python, ctx)
            ui_fut = pool.submit(self._build_webui, ctx)
            py_fut.result()
            ui_fut.result()

    def _build_python(self, ctx: Context) -> None:
        new = ctx.new_dir
        py = ctx.extra.get("build_python") or build_python()
        uv = shutil.which("uv") if os.environ.get("ZENSYNORA_NO_UV") != "1" else None
        if uv:
            sh([uv, "venv", "--seed", "--python", py, new / "venv"])
        else:
            sh([py, "-m", "venv", new / "venv"])
        vpy = venv_python(new)
        pip = [vpy, "-m", "pip", "--disable-pip-version-check"]
        if not uv:
            sh(pip + ["install", "--quiet", "--upgrade", "pip", "setuptools", "wheel"])
        log.info("  installing Python packages (can take a few minutes)…")
        lock = new / "requirements-lock.txt"
        installer = [uv, "pip", "install", "--python", vpy, "--quiet"] if uv else pip + ["install", "--quiet"]
        locked_install = installer + ["--require-hashes", "-r", lock]
        if lock.is_file():
            sh(locked_install, timeout=3600)
            sh(installer + ["--no-deps", "-e", new], timeout=3600)
        else:
            log.info("  this older release has no core lock; resolving its declared dependencies")
            sh(installer + ["-r", new / "requirements.txt", "-e", new], timeout=3600)
        restored = self._keep_optional_packages(ctx, pip)
        if lock.is_file() and restored:
            # Restoring extras may resolve different core versions.
            sh(locked_install, timeout=3600)
        sh(pip + ["check"])

    def _keep_optional_packages(self, ctx: Context, pip: List) -> bool:
        """Re-install extras the user added to the old venv (anthropic, playwright…)."""
        old_py = venv_python(ctx.current_dir)
        if not old_py.exists():
            return False
        try:
            old = json.loads(sh([old_py, "-m", "pip", "list", "--format=json", "--not-required"],
                                check=False).stdout or "[]")
            new = json.loads(sh(pip + ["list", "--format=json"]).stdout or "[]")
        except ValueError:
            return False
        have = {p["name"].lower() for p in new}
        missing = [p["name"] for p in old
                   if p["name"].lower() not in have and p["name"].lower() not in ("zensynora", "pip")]
        if not missing:
            return False
        # 2026-10-24 (KB phase 3 review): a package that is one of ZenSynora's
        # optional extras (fastembed, pypdf…) is re-installed with the version
        # range the NEW release declares in pyproject.toml, not just by name.
        specs = optional_specs(ctx.new_dir)
        wanted = [specs.get(_norm_name(n), n) for n in missing]
        log.info("  re-installing your extra packages: %s", ", ".join(wanted))
        r = sh(pip + ["install", "--quiet", *wanted], check=False, timeout=1800)
        if r.returncode == 0:
            return True
        installed_any = False
        for name in wanted:
            if sh(pip + ["install", "--quiet", name], check=False).returncode == 0:
                installed_any = True
            else:
                ctx.note(f"Could not re-install optional package '{name}' — install it manually.")
        return installed_any

    def _build_webui(self, ctx: Context) -> None:
        from .nodejs import ensure_node, node_env

        webui = ctx.new_dir / "webui"
        if not (webui / "package.json").exists():
            return
        old_webui = ctx.current_dir / "webui"
        old_dist = old_webui / "dist"
        ui_inputs = ("package.json", "package-lock.json", "index.html", "tsconfig.json",
                     "tsconfig.app.json", "tsconfig.node.json", "vite.config.ts", "src", "public")
        if (old_dist / "index.html").exists() and (old_webui / "package.json").exists():
            try:
                if _tree_digest(old_webui, ui_inputs) == _tree_digest(webui, ui_inputs):
                    log.info("  web UI sources unchanged — reusing previous build")
                    if (webui / "dist").exists():
                        shutil.rmtree(webui / "dist")
                    shutil.copytree(old_dist, webui / "dist")
                    return
            except OSError:
                pass
        # Find Node.js accepted by the locked dependencies, or download
        # Node 22 into BASE/node (no sudo); never silently reuse the old Web UI.
        bin_dir, why = ensure_node(ctx.layout.base,
                                   allow_download=os.environ.get("ZENSYNORA_NO_NODE_DOWNLOAD") != "1")
        if bin_dir is not None:
            npm = str(bin_dir / ("npm.cmd" if os.name == "nt" else "npm"))
            env = node_env(bin_dir, clean_env())
            npm_cache = ctx.layout.base / "cache" / "npm"
            npm_cache.mkdir(parents=True, exist_ok=True)
            log.info("  building the web UI with Node.js from %s…", bin_dir)
            install = [npm, "ci"] if (webui / "package-lock.json").exists() else [npm, "install"]
            r = sh(install + ["--prefer-offline", "--cache", str(npm_cache), "--no-fund", "--no-audit"],
                   cwd=webui, env=env, check=False, timeout=1800)
            if r.returncode == 0:
                r = sh([npm, "run", "build"], cwd=webui, env=env, check=False, timeout=900)
            if r.returncode == 0 and (webui / "dist" / "index.html").exists():
                shutil.rmtree(webui / "node_modules", ignore_errors=True)  # 100+ MB, not needed at runtime
                return
            tail = " ".join((r.stdout or "").strip().splitlines()[-3:])[:300]
            ctx.note(f"Web UI build failed ({tail or 'see the log'}); reusing the previous build.")
        else:
            ctx.note(f"{why}; reusing the previous web UI build. "
                     "Install Node.js 22 (https://nodejs.org) and update again.")
        if old_dist.exists() and not (webui / "dist").exists():
            shutil.copytree(old_dist, webui / "dist")


# ── 6. Verify the new release before switching ───────────────────────────────
VERIFY_IMPORTS = [
    "telegram", "httpx", "h2", "fastapi", "uvicorn", "websockets", "openai",
    "yaml", "aiosqlite", "pydantic", "numpy", "mcp",
    "myclaw", "myclaw.cli", "myclaw.web.api",
]


class VerifyRelease(Step):
    name = "verify"
    description = "Checking the new version works with your settings"

    def run(self, ctx: Context) -> None:
        vpy = venv_python(ctx.new_dir)
        code = (
            "import importlib, sys, myclaw\n"
            f"mods = {VERIFY_IMPORTS!r}\n"
            "bad = []\n"
            "for m in mods:\n"
            "    try: importlib.import_module(m)\n"
            "    except Exception as e: bad.append(f'{m}: {e}')\n"
            "from myclaw.config import load_config\n"
            "load_config()  # validates YOUR config file against the new schema\n"
            "print('VERSION', myclaw.__version__)\n"
            "print('FROM', myclaw.__file__)\n"
            "print('BAD', bad)\n"
            "sys.exit(1 if bad else 0)\n"
        )
        r = sh([vpy, "-c", code], cwd=Path("/"), check=False, timeout=300)
        out = r.stdout or ""
        if r.returncode != 0:
            raise UpdateError("New version failed its self-check:\n" + "\n".join(out.splitlines()[-10:]))
        if f"FROM {ctx.new_dir}" not in out:
            raise UpdateError(f"Self-check imported code from the wrong place:\n{out[-300:]}")
        if f"VERSION {ctx.new_version}" not in out:
            raise UpdateError(f"New release reports an unexpected version:\n{out[-300:]}")
        cli = _venv_bin(ctx.new_dir, "zensynora")
        sh([cli, "--help"], cwd=ctx.new_dir, timeout=120)
        log.info("  imports, config and CLI OK")
        if ctx.opts.run_tests:
            if sh([vpy, "-c", "import pytest"], check=False).returncode != 0:
                sh([vpy, "-m", "pip", "install", "--quiet", "pytest", "pytest-asyncio"], check=False)
            log.info("  running the test suite…")
            sh([vpy, "-m", "pytest", "-q", "-x", "-o", "addopts=", "-p", "no:cacheprovider"],
               cwd=ctx.new_dir, timeout=1800)


# ── 7. Data migrations ───────────────────────────────────────────────────────
class MigrateUserData(Step):
    name = "migrate"
    description = "Applying data migrations"

    def run(self, ctx: Context) -> None:
        vpy = venv_python(ctx.new_dir)
        ctx.extra["migrate_attempted"] = True
        r = sh(
            [vpy, "-m", "updater", "migrate", "--data-dir", ctx.layout.data_dir,
             "--app-version", ctx.new_version, "--json"],
            cwd=ctx.new_dir, timeout=1800, env=clean_env(PYTHONPATH=str(ctx.new_dir)),
        )
        try:
            result = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise UpdateError(f"Migration runner returned unexpected output:\n{r.stdout[-500:]}")
        ctx.migrations_applied = result.get("applied", [])
        ctx.extra["migrate_completed"] = True
        if ctx.migrations_applied:
            log.info("  applied: %s", ", ".join(ctx.migrations_applied))
        else:
            log.info("  no migrations needed")

    def rollback(self, ctx: Context) -> None:
        if ctx.extra.get("migrate_attempted") and ctx.backup_dir and not ctx.opts.no_backup:
            log.info("  restoring your data from the pre-update backup")
            restore_backup(ctx.layout, ctx.backup_dir, take_safety_copy=False)
        elif ctx.opts.no_backup and ctx.extra.get("migrate_attempted"):
            if ctx.extra.get("migrate_completed") and not ctx.migrations_applied:
                return
            raise UpdateError("User data may have changed, but --no-backup disabled recovery. "
                              "Do not assume the previous release can read it; inspect migration logs "
                              "and recover from an existing external backup if available.")


# ── 8. Stop the service ──────────────────────────────────────────────────────
class StopService(Step):
    name = "stop-service"
    description = "Stopping the background service"

    def should_run(self, ctx: Context) -> bool:
        return ctx.service_was_active

    def run(self, ctx: Context) -> None:
        r = sh(["sudo", "-n", "systemctl", "stop", "myclaw"], check=False)
        if r.returncode != 0:
            ctx.service_was_active = False
            ctx.note("Could not stop the 'myclaw' service without a password; "
                     "restart it yourself: sudo systemctl restart myclaw")
        else:
            ctx.extra["service_stopped"] = True

    def rollback(self, ctx: Context) -> None:
        if ctx.extra.get("service_stopped"):
            sh(["sudo", "-n", "systemctl", "start", "myclaw"], check=False)


# ── 9. Switch to the new release (atomic) ────────────────────────────────────
def point_source_to(layout, release_dir: Path) -> None:
    tmp = layout.base / ".source.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(os.path.relpath(release_dir, layout.base), tmp)
    os.replace(tmp, layout.source)


class ActivateRelease(Step):
    name = "activate"
    description = "Switching to the new version"

    def run(self, ctx: Context) -> None:
        lay = ctx.layout
        if lay.is_legacy():
            # First managed update: keep the old in-place install as a release
            # so it stays available for rollback.
            legacy_id = f"{ctx.current_version}-legacy-{ctx.stamp}"
            legacy_dir = lay.releases / legacy_id
            os.rename(lay.source, legacy_dir)
            ctx.adopted_legacy_as = legacy_id
            ctx.current_dir = legacy_dir
            log.info("  previous install kept as releases/%s", legacy_id)
        point_source_to(lay, ctx.new_dir)
        ctx.extra["activated"] = True

    def rollback(self, ctx: Context) -> None:
        lay = ctx.layout
        if ctx.adopted_legacy_as:
            legacy = lay.releases / ctx.adopted_legacy_as
            if lay.source.is_symlink():
                lay.source.unlink()
            if legacy.exists() and not lay.source.exists():
                os.rename(legacy, lay.source)
        elif ctx.extra.get("activated") and ctx.current_dir:
            point_source_to(lay, ctx.current_dir)


# ── 9b. Put settings, API keys and knowledge base back in place (v0.7.1) ────
class RestoreUserData(Step):
    """After switching, make sure nothing the user owns went missing.

    Settings (config.json and its key file), the knowledge base and the
    release's .env are compared with the pre-update backup; any file that is
    missing is restored from it. Files a migration changed on purpose are left
    alone — only missing ones come back.
    """

    name = "restore-data"
    description = "Restoring your settings, API keys and knowledge base in place"

    def should_run(self, ctx: Context) -> bool:
        return not ctx.opts.no_backup and ctx.backup_dir is not None

    def run(self, ctx: Context) -> None:
        restored = ensure_user_data(ctx.layout, ctx.backup_dir, ctx.new_dir)
        if restored:
            log.info("  restored %d missing file(s): %s", len(restored), ", ".join(restored[:8]))
        else:
            log.info("  settings, API keys and knowledge base are all in place")


# ── 10. Start the service again and confirm it stays up ──────────────────────
class StartService(Step):
    name = "start-service"
    description = "Starting the background service"

    def should_run(self, ctx: Context) -> bool:
        return bool(ctx.extra.get("service_stopped"))

    def run(self, ctx: Context) -> None:
        sh(["sudo", "-n", "systemctl", "start", "myclaw"])
        time.sleep(5)
        if sh(["systemctl", "is-active", "--quiet", "myclaw"], check=False).returncode != 0:
            raise UpdateError("The service did not stay up with the new version "
                              "(see: journalctl -u myclaw -n 50)")


# ── 11. Record the result and clean up old releases/backups ──────────────────
class Finalize(Step):
    name = "finalize"
    description = "Recording the update and cleaning up old versions"

    def run(self, ctx: Context) -> None:
        st = ctx.state
        from_id = ctx.adopted_legacy_as or (ctx.current_dir.name if ctx.current_dir else None)
        st.current = ctx.new_id
        st.record({
            "action": "update",
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "id": ctx.new_id,
            "version": ctx.new_version,
            "from_id": from_id,
            "from_version": ctx.current_version,
            "backup": ctx.backup_dir.name if ctx.backup_dir else None,
            "no_backup": ctx.opts.no_backup,
            "migrations": ctx.migrations_applied,
            "notes": ctx.notes,
        })
        st.save()
        prune(ctx.layout, st, ctx.opts.keep_releases, ctx.opts.keep_backups)


def prune(layout, state, keep_releases: int, keep_backups: int) -> List[str]:
    removed: List[str] = []
    current = layout.current_release_dir()
    protected = {current.name if current else None}
    for entry in reversed(state.history):  # the release we'd roll back to
        if entry.get("id") == state.current and entry.get("from_id"):
            protected.add(entry["from_id"])
            break
    releases = sorted(
        (p for p in layout.releases.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=lambda p: p.stat().st_mtime, reverse=True,
    )
    keep = {p.name for p in releases[:max(keep_releases, 1)]} | protected
    for p in releases:
        if p.name not in keep:
            shutil.rmtree(p, ignore_errors=True)
            removed.append(f"releases/{p.name}")
    # Leftovers of a backup that was interrupted (killed, power loss): never usable.
    # Safe here: prune runs under the update lock, so no backup is being written.
    for p in layout.backups.iterdir():
        if p.is_dir() and p.name.endswith(".partial"):
            shutil.rmtree(p, ignore_errors=True)
            removed.append(f"backups/{p.name}")
    # Only backups made by updates are pruned (v0.7.1): manual ones and
    # "before-restore" safety copies are kept until you delete them.
    backups = sorted((p for p in layout.backups.iterdir() if p.is_dir() and _is_update_backup(p)),
                     key=lambda p: p.name, reverse=True)
    for p in backups[max(keep_backups, 1):]:
        shutil.rmtree(p, ignore_errors=True)
        removed.append(f"backups/{p.name}")
    # Program-folder archives are large: keep them for the newest 2 updates only
    # (the data backups next to them stay).
    for p in backups[:max(keep_backups, 1)][2:]:
        for name in (app_backup.ARCHIVE, app_backup.INVENTORY):
            if (p / name).exists():
                (p / name).unlink()
                removed.append(f"backups/{p.name}/{name}")
    for r in removed:
        log.info("  removed old %s", r)
    return removed


def _is_update_backup(path: Path) -> bool:
    try:
        label = json.loads((path / "manifest.json").read_text(encoding="utf-8")).get("label", "")
    except (OSError, ValueError):
        return False
    return "-to-" in label


class ParallelBackupAndBuild(Step):
    """Run data/app backups concurrently with CarryOverUserFiles + BuildRelease."""

    name = "backup-and-build"
    description = "Backing up your data and building the new version in parallel"

    def __init__(self) -> None:
        self._done: List[Step] = []

    def run(self, ctx: Context) -> None:
        self._done = []
        backup_branch = [BackupUserData(), BackupAppFolder()]
        build_branch = [CarryOverUserFiles(), BuildRelease()]

        def _run_branch(branch: List[Step]) -> List[Step]:
            ran: List[Step] = []
            for s in branch:
                if s.should_run(ctx):
                    s.run(ctx)
                    ran.append(s)
            return ran

        if ctx.opts.interactive:
            for s in backup_branch + build_branch:
                if s.should_run(ctx):
                    s.run(ctx)
                    self._done.append(s)
            return

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_bak = pool.submit(_run_branch, backup_branch)
            f_bld = pool.submit(_run_branch, build_branch)
            errs: List[BaseException] = []
            for fut in (f_bak, f_bld):
                try:
                    self._done.extend(fut.result())
                except BaseException as exc:
                    errs.append(exc)
            if errs:
                raise errs[0]

    def rollback(self, ctx: Context) -> None:
        for s in reversed(self._done):
            _safe_rollback(s, ctx)


def default_pipeline() -> List[Step]:
    return [
        Preflight(),
        FetchRelease(),
        HandoffIfNewer(),
        ParallelBackupAndBuild(),
        VerifyRelease(),
        StopService(),      # stop before touching data so nothing writes during migration
        MigrateUserData(),
        ActivateRelease(),
        RestoreUserData(),  # v0.7.1: settings, API keys, knowledge base back in place
        StartService(),
        Finalize(),
    ]
