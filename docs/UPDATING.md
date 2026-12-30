# Updating ZenSynora safely

ZenSynora updates **side by side**: the new version is downloaded and built in
its own folder while the current one keeps working. It is only switched in
after it has passed its checks against your configuration. Before anything
changes, **your data is backed up by default**, along with the whole installed
program folder is backed up too. Failures trigger rollback; the detailed
log distinguishes successful recovery from a rollback that needs attention.

> **Release information:** [documentation index](README.md). **Updated 2026-12-20.** Structured progress and optional
> decisions use updater protocol 5; the explicit CLI no-backup override requires
> protocol 6. Normal updates and Doctor keep data backup and recovery enabled.

## Everyday use

The managed side-by-side updater and online bootstrap are Linux-only. On
macOS, use the traditional source checkout: update it with `git pull`, then
rerun `bash install.sh --no-docker`. Do not use the managed `zensynora update`
command for a macOS installation.

Windows uses the portable batch launcher: update its source and rerun
`install_and_run_portable.bat`. It refreshes the portable environment without
using managed-release activation and does not build the Web UI. Keep
`data/.myclaw` when removing portable program files if you want to retain data.

Current release builds install `requirements-lock.txt` with `--require-hashes`,
then install the application with `--no-deps`. After restoring optional packages,
the updater reasserts the locked core and runs `pip check` before verification
and activation. Older tags without an exported lock retain their declared
requirements installation, followed by the same dependency check.

SSH deployment with `deploy.py` reports success only after the remote
`doctor --offline --problems` check and staging cleanup succeed. A failed
health check preserves staging for investigation and exits unsuccessfully;
it does not claim the new installation is healthy.

Built wheels include both `myclaw` and `updater`: migrations run with
`python -m updater` from the new release's environment. The Linux locked-install
CI smoke verifies that imports come from that environment, activates a new
release, applies migrations and exercises rollback after a forced failure.
This POSIX activation smoke is separate from portable Windows application tests.

The updater installs core dependencies from the sdist's
`requirements-lock.txt` using pip hash verification, installs the project
without re-resolving dependencies, then runs `pip check`. Optional packages
preserved from the old environment are restored separately.

**From the Web UI** (v0.7.4): open **Updates** (or click the version at the
bottom of the sidebar). *Check for updates* compares the installed version
with GitHub; *Update now* runs the same safe update described below and shows
each step and the log while it runs (it keeps going if you close the page);
*Roll back* returns to the previous version. When it is done, click
**Restart ZenSynora** — the server restarts with the new version and the page
reloads by itself. *Branch or tag* and *Reinstall even if up to date* match
`--ref` and `--force` below. Updating from the Web UI needs a standard install
(`~/.local/share/zensynora`); it is available from this computer or with the
admin key, like Settings.

### Detailed progress and optional steps

Updates show a timestamped event log, named steps, duration and explicit
**RUNNING / OK / FAILED / SKIPPED / WAITING** outcomes. Rollback has its own
outcomes, so a failed step is not presented as successful work. Terminal
output is colored when connected to a terminal; redirected output retains
structured `PROCESS` JSON events. Existing updater logs remain available.

In **Updates**, choose **Program backup: Full / Code only / Skip program
backup**. This affects only the program-folder archive, never the user-data
backup. Code only is the fast default because the existing release remains
side-by-side and its `venv/` can be rebuilt. Choose Full when you explicitly
need a byte-for-byte archive of installed packages. Skipping it reduces
program-file rollback protection. If disk space cannot cover a full archive
the updater falls back to code only; if even that cannot fit, it records and
skips the optional program archive rather than aborting the mandatory data
backup and update.

Enable **Pause before optional steps** to decide at the program-folder
backup: **Continue step**, **Skip optional step**, or **Abort and roll back**.
An interactive Web UI update stays paused if the page closes; reopen Updates
to decide. Data backup, release verification, migrations, activation and
data recovery cannot be skipped.

```bash
zensynora update --interactive
zensynora update --force --interactive
zensynora update --app-backup none  # still takes the mandatory data backup
```

Interactive terminal updates require a terminal (not an unattended pipe).
Decision files used by the Web UI are private, one-use requests tied to the
currently waiting step. Updates from older releases retain their existing
plain-text progress until the newer updater takes over (protocol 5).

### Explicit no-backup forced update (Linux CLI only)

```bash
bash ~/.local/share/zensynora/source/update.sh update --ref main --force --no-backup
```

`--no-backup` requires `--force`. It skips both the user-data snapshot and
program-folder archive, and disables backup-based missing-file recovery.
It does not delete existing backups, bypass Python/Node.js checks, skip
release verification or prevent data migrations. The previous program release
is retained, but cannot undo migrated data and may no longer be compatible.
This mode is not exposed in the Web UI, Doctor or agent update actions.

For a fresh updater downloaded from GitHub `main`, use
[`force-update-no-backup.sh`](https://github.com/adrianx26/zensynora/blob/main/force-update-no-backup.sh):

```bash
bash force-update-no-backup.sh
# Nonstandard install base and optional custom data directory:
ZENSYNORA_DATA_DIR=/path/to/user-data bash force-update-no-backup.sh /path/to/install-base
```

The script refuses to proceed if the downloaded updater lacks `--no-backup`.
It needs Linux, curl, tar and Python 3.11.5+; the normal updater checks venv/pip
and installs a suitable Node.js when needed. Run as the installation owner,
not root. Stop manually launched Web UI, agent and Telegram processes first;
the normal systemd handling remains in place.

**Risk:** if a migration fails or a later step fails after data changes,
recovery reports **ROLLBACK-FAILED**, not a successful data rollback. Inspect
the log and recover from an existing external backup if available.
`rollback --keep-data` only switches program versions; it cannot recover data.
GitHub must contain the new option before the download script can use it.

### Doctor: reinstall the application from GitHub

Open **Doctor → Repair installation**, select the GitHub branch/tag and click
**Approve GitHub reinstall**. After explicit confirmation, Doctor uses the
normal updater with `--force`: it stages and builds a clean copy even when
the version number is unchanged, verifies it, then switches the installation.
Settings, credentials, knowledge, conversations and release-local user files
are preserved; mandatory data backup and the faster code-only program
archive remain enabled. Progress and rollback outcomes appear on the repair screen.

This replaces application code; it does not let an agent rewrite user data
or bypass backup failures. It needs a managed installation. Docker copies
must be repaired by rebuilding their image; ordinary git checkouts use
their normal git/install workflow.

**From a terminal:**

```bash
zensynora update                  # update to the latest version (GitHub main)
zensynora update status --check   # what's installed, is a newer version out?
zensynora update rollback         # go back to the previous version
```

If the `zensynora` command isn't available, use the script directly:
`bash ~/.local/share/zensynora/source/update.sh` (same options).

| Command | What it does |
|---|---|
| `update` *(default)* | Update to the latest `main`. `--ref v0.7.1` for a tag/branch, `--from-dir PATH` / `--from-archive FILE` for offline updates, `--run-tests` to run the test suite before switching, `--force` to reinstall the same version, `--app-backup full\|code\|none` for the program-folder backup (default `code`; `full` includes `venv/`). |
| `rollback` | Activate the previous version. Restores `~/.myclaw` too **only if** that update changed your data (`--restore-data` / `--keep-data` to override). `--to RELEASE` picks a specific one. |
| `status [--check] [--json]` | Installed version, available releases and backups, recent updates. |
| `backup [--label X]` | Back up `~/.myclaw` now (for selective backups use `zensynora backup create` or the Web UI **Backups** page). |
| `restore --backup NAME` | Restore `~/.myclaw` from a backup (current data is saved first). |
| `prune` | Delete old releases/backups (defaults: keep 3 releases, 5 backups). |

**After an update, restart ZenSynora** if it was running: click *Restart
now* in the Web UI banner, or stop `zensynora webui` (Ctrl+C) and start it again. A terminal opened *before* the update
still points at the old version — since 0.7.2 commands started there switch
to the installed version by themselves, and the Web UI shows a banner while an
older server is still running. Reload the browser page afterwards.

**Upgrading from an install made before 0.6.0** (no `update.sh` yet): run the
online installer once — it detects the existing install and runs the updater:

```bash
curl -fsSL https://raw.githubusercontent.com/adrianx26/zensynora/main/install-online.sh | bash
```

## What happens during an update

```mermaid
flowchart TD
    start["Update or approved Doctor reinstall"] --> pre["Preflight, fetch, updater handoff"]
    pre --> unsafe{"Explicit CLI no-backup override?"}
    unsafe -- no --> data["User-data backup"]
    unsafe -- yes --> risk["SKIPPED: both backups<br/>no data recovery"]
    risk --> build
    data --> mode{"Program archive enabled?"}
    mode -- no --> skip["SKIPPED: program archive"]
    mode -- yes --> pause{"Interactive mode?"}
    pause -- no --> archive["Create program archive"]
    pause -- yes --> decision{"WAITING: user decision"}
    decision -- Continue --> archive
    decision -- Skip --> skip
    decision -- Abort --> rollback["Roll back completed steps"]
    archive --> build["Carry user files, build, verify"]
    skip --> build
    build --> activate["Stop service, migrate, activate"]
    activate --> recovery{"No-backup mode?"}
    recovery -- no --> check["Verify or restore user data"]
    recovery -- yes --> unchecked["SKIPPED: backup-based recovery"]
    unchecked --> finish
    check --> finish["Start service, record history, prune"]
    build & activate & check & finish -. failure .-> rollback
    rollback --> outcome{"Recovery succeeded?"}
    outcome -- yes --> recovered["ROLLED-BACK: inspect outcomes"]
    outcome -- no --> failed["ROLLBACK-FAILED: repair<br/>no-backup cannot undo changed data"]
    finish --> ok["OK: restart into installed release"]
    pre & data & archive & build & activate & check & finish -. events .-> logs[("Timestamped colored progress and logs")]
```

```
 1 preflight        Python ≥ 3.11.5 that can make a venv with pip, ~1.5 GB free,
                    find current version, service running?
 2 fetch            download/copy new source → releases/<version>-<time>/
 3 handoff          if the new version ships a newer updater, it takes over
 4–7 backup & build (in parallel when non-interactive)
   - backup data    ~/.myclaw + .env + data/ → backups/<time>-<from>-to-<to>/  (mode 700)
                    excludes models/ and bin/ (preserved in-place across restores)
   - backup program program code/web UI/.env and release-local files by default
                    (the rebuildable venv is omitted; full backup is opt-in)
                    → app-folder.tar.gz + an inventory of archived files
   - carry-over     copy .env and data/ into the new release
   - build          new venv (`uv` when available, else `pip`), hash-locked core,
                    `pip install --no-deps -e`, extra packages, `pip check`,
                    concurrently with web UI (reuses `dist/` if sources unchanged,
                    or builds with Node.js ^20.19.0, ^22.13.0 or >=24.0.0)
 8 verify           imports, load YOUR config with the new code, `zensynora --help`
 9 stop service     systemd `myclaw` (only if it was running)
10 migrate          versioned data migrations (see below)
11 activate         atomically repoint  source -> releases/<new>
12 restore data     settings, API keys and knowledge base checked; anything missing
                    is put back from the backup of step 4
13 start service    and confirm it stays up
14 finalize         record history, prune old releases/backups
```

Steps 1–10 never touch the running version. If any step fails, the completed
steps are undone in reverse order: the new release folder is deleted, data is
restored from the backup if a migration ran, `source` is pointed back, the
service is restarted — and the previous program folder is compared with the
inventory from step 5 and **restored from the archive if anything in it
differs** (changed, missing or extra files). The update log says what was
restored.

Program-folder archives are large (about the size of the folder,
compressed), so they are kept for the last two updates; data backups follow
`--keep-backups` (default 5). Backups you make yourself (`update.sh backup`,
`zensynora backup`, the Web UI) are never pruned automatically.

**How the data backup works (updater protocol 7).** ZenSynora may still be
running while the backup copies `~/.myclaw`, so databases are copied with
SQLite's online-backup API (a consistent copy that already includes the
`-wal` file) and files that change or disappear meanwhile don't stop the
update. Regenerable or bulky folders at the top of `~/.myclaw` (`logs`,
`task_logs`, `semantic_cache`, `sandbox`, `benchmarks`, `models`, `bin`) are
excluded from the archive and preserved in-place across restores; a folder
with one of those names inside your knowledge base is still backed up.

To keep updates fast on both Linux and Windows:
- **Multi-core compression**: uses `pigz` when available on `PATH`, falling back
  to Python `gzip` (`COMPRESS_LEVEL = 1`).
- **Incremental SQLite snapshot cache**: unchanged SQLite databases without
  active `-wal`/`-journal` sidecars reuse cached snapshots in `<base>/cache/sqlite`
  (hardlinked via `os.link` with `shutil.copy2` fallback) instead of re-running
  `sqlite3.backup()`.
- **Single-pass hashing + O(1) verification**: the SHA-256 checksum is computed
  while writing, followed by `fsync` and a byte-size verification check
  (avoiding a second multi-GB disk read); full SHA-256 verification still runs
  before any `restore`.
- **Parallel backup & build**: non-interactive updates run data/app backups
  concurrently with `CarryOverUserFiles` and `BuildRelease` (which itself runs
  Python `venv`/`uv` installation and the Web UI build in parallel).
- The backup is written to `<name>.partial` and renamed only after completion,
  so a failed or interrupted backup never looks usable.

## Requirements checked by the update (2026-10-21)

| Needed | If it is missing |
|---|---|
| Python 3.11.5+ | the update stops before downloading anything and says so |
| Python `venv` with `pip` | stops at once with the command to run, e.g. `sudo apt install python3.12-venv` (Debian/Ubuntu ship it separately) |
| ~1.5 GB free disk | stops before downloading |
| **Node.js ^20.19.0, ^22.13.0 or >=24.0.0 with npm** (builds the web UI) | **downloaded automatically**: the latest Node.js 22 LTS for your OS/CPU from nodejs.org, checked against its SHA-256 sums, into `~/.local/share/zensynora/node` — no sudo, nothing else on the computer changes. A supported system Node.js is used if there is one. |

Without Node.js (e.g. no access to nodejs.org) the update still finishes but
keeps the previous web UI build and says why in the log and on the Updates
page. Before this change updates silently reused the old web UI whenever
`npm` was missing.

```bash
bash ~/.local/share/zensynora/source/update.sh node          # install / check Node.js now
bash ~/.local/share/zensynora/source/update.sh node --check  # only look
zensynora update status                                      # shows the Node.js in use
```

`ZENSYNORA_NO_NODE_DOWNLOAD=1` turns the download off (then install Node.js
22 yourself, e.g. from https://nodejs.org). The Doctor's *Node.js for Web UI
updates* check warns ahead of time. `uninstall.sh` offers to remove
ZenSynora's own Node.js; a system Node.js is never touched. Updates run with
the new updater as soon as it is downloaded (updater protocol 3), so this
already applies to the first update after this change.

**Optional packages (2026-10-27, updater protocol 4).** Packages you added
yourself — for example `fastembed` installed by the Knowledge page's
*Install* button for semantic search, or the `[ingest]` / `[watch]` extras —
are installed again into the new release. When such a package belongs to one
of ZenSynora's optional extras (`semantic`, `ingest`, `watch` in
`pyproject.toml`), it is installed with the version range of the **new**
release, so an update can never pull an incompatible version.

**Readers and embeddings are part of ZenSynora (2026-10-31).** `pypdf`,
`python-docx`, `openpyxl` (PDF, Word and Excel — files sent on Telegram and
knowledge imports) and, on 64-bit x86 and ARM, `fastembed` (semantic search
and the semantic response cache) are now normal dependencies, so the next
update installs them; nothing to do by hand.

## Layout

```
~/.local/share/zensynora/
  source -> releases/0.8.5-20261127T235538   # active release (example)
  releases/                                  # one complete copy per version (own venv)
  backups/                                   # data snapshots + program archives (contain API keys)
  staging/                                   # temporary copies for approved self-update proposals
  logs/update-*.log                          # full log of every update
  logs/webui-update-*.log                    # structured Web UI process events
  logs/decisions-<id>/                       # private, one-use optional-step decisions
  node -> node-v22.x.y-linux-x64/            # Node.js for building the web UI (only if
                                             # the computer had no usable node/npm)
  updater-state.json                         # history used by rollback
~/.myclaw/                                   # your data, shared by all versions
  .migrations.json                           # which data migrations have run
  maintenance-progress.json                  # latest backup/restore steps and recent events
```

Paths through `source/` (systemd unit, `source/venv/bin/activate`) keep
working across updates because `source` is a symlink. The first update of an
older in-place install moves it to `releases/<version>-legacy-…` so it stays
available for rollback.

Docker deployments update by rebuilding the image (`install.sh --docker`);
data lives in the Docker volume and is not touched by this updater. Back it up
first with the Web UI **Backups** page or `docker compose exec zensynora
zensynora backup create`.

## Changes proposed by agents

Agents can propose changes to ZenSynora's own code. An approved proposal is
installed by this updater exactly like an update from a local folder
(`--from-dir` a copy of the current release with the change applied,
`--force`), so every safeguard above applies, and `rollback` undoes it.
Details: [Medic & Doctor → Self-update proposals](medic_agent_guide.md#6-self-update-proposals).

## For developers: extending the update procedure

The updater (`updater/`) uses **only the Python standard library**, so it runs
even when the app's own environment is broken.

### Add a data migration

When a release changes the format of anything in `~/.myclaw` (config keys,
database schema, folder layout), add `updater/migrations/m_NNNN_name.py`:

```python
ID = "0002_rename_provider_key"          # unique, sortable, never reused
DESCRIPTION = "Rename providers.llama -> providers.llamacpp"
REVERSIBLE = False                       # informational

def apply(ctx):                          # ctx.data_dir, ctx.app_version, ctx.log
    cfg = ctx.data_dir / "config.json"
    ...                                  # must be safe to run more than once
```

Migrations run once each, in ID order, inside the **new** release's
environment (so they may `import myclaw`), after the backup and before the
switch. A failing migration aborts the update and the backup is restored.
Fresh installs record all current migrations as applied (`install.sh` runs
`python -m updater migrate`).

| Migration | What it does |
|---|---|
| `0001_data_layout` | creates the standard `~/.myclaw` folders, makes the config private |
| `0002_knowledge_note_structure` (2026-10-23) | gives plain-text knowledge notes a title and frontmatter (text kept, `.trash` untouched, idempotent) and re-indexes the knowledge base |
| `0003_knowledge_reindex_links` (2026-10-23) | rebuilds each knowledge base's index from the note files so links by title/alias, waiting links, aliases and metadata are stored (notes are not changed) |

### Add or change an update step

Steps live in `updater/steps.py`; each is a class with `run(ctx)` and
`rollback(ctx)`, and the order is `default_pipeline()`. To add behaviour
(e.g. "pull a new Ollama model"), write a `Step`, make its `rollback` undo
it, and insert it in the list. `Context` carries everything steps share.

### Change the updater itself

Users run the updater of the version they have installed. If a newer release
needs different update logic, bump `UPDATER_PROTOCOL` in
`updater/__init__.py`; older updaters then hand over to the newly downloaded
one before doing anything else.

### Test

`tests/test_updater.py` covers the pipeline rollback, backups, migrations,
adoption of legacy installs, version policy and pruning without network
access; `tests/test_selfupdate.py` covers proposals going through it. For an end-to-end check, point `--base`/`--data-dir` at a scratch
folder and update between two local source trees with `--from-dir`.
