# Incidents and lessons learned

Real problems found on a running installation (Linux, `~/.local/share/zensynora`,
Web UI + Telegram, OpenRouter free models), October–November 2026. For each one: what
was seen, why it happened, how it was fixed, how it is caught now, and the
rule that keeps it from coming back. The rules are collected at the end;
current contributor checks are in the
[contribution guide](https://github.com/adrianx26/zensynora/blob/main/CONTRIBUTING.md).

PR numbers refer to <https://github.com/adrianx26/zensynora/pulls>.
Release fixes and the current version are listed in the
[changelog](https://github.com/adrianx26/zensynora/blob/main/CHANGELOG.md).
Unreleased work remains under *[Unreleased]*.

---

## 1. Telegram

### 1.1 The bot never answered (2026-10-18, PR #26)

| | |
|---|---|
| **Symptom** | Messages to the bot got no answer; no error in the log. |
| **Root cause** | The Telegram worker was created but never started when the bot ran inside the Web UI. |
| **Fix** | `TelegramChannel.start()/stop()/status()`; the Web UI starts the bot when `channels.telegram.run_in_webui` is on. |
| **Detected by** | `tests/test_telegram_channel.py`, `tests/test_telegram_webui.py`; Doctor check *Telegram bot*; Settings → Channels shows the bot status. |
| **Rule** | A background worker that is created must have a test that it actually runs, and its state must be visible in the UI. |

### 1.2 "Token is wrong" — whitespace in the token (2026-10-18, PR #27)

| | |
|---|---|
| **Symptom** | A correct bot token was refused. |
| **Root cause** | The token was pasted with a trailing space/new line. |
| **Fix** | Tokens are trimmed on save and on use; **Send test message** button checks the whole path. |
| **Detected by** | `tests/test_telegram_webui.py`. |
| **Rule** | Trim every secret the user pastes; offer a one-click end-to-end test. |

### 1.3 Gateway crash loop under systemd (2026-10-18, PR #28/#29)

| | |
|---|---|
| **Symptom** | `zensynora gateway` (service `myclaw`) restarted every ~7 s: *"There is no current event loop"*; 217 starts in 24 h. Each start also stole the Telegram connection from the Web UI. |
| **Root cause** | The gateway used `get_event_loop()` in a thread without a loop; it also started Telegram even when the bot was set to run in the Web UI. |
| **Fix** | `asyncio.run(_serve())`; the gateway skips Telegram when `run_in_webui` is on (`--telegram` forces it). |
| **Detected by** | Doctor check *Restarts (crash loop)* (`restart_loop`), Doctor *Telegram bot* warns when `myclaw.service` runs next to the Web UI bot. |
| **Rule** | Never call `asyncio.get_event_loop()` outside a running loop; use `asyncio.run`. Only one component may own a channel. |

### 1.4 False "conflict" right after a restart (2026-10-18, PR #28/#29)

| | |
|---|---|
| **Symptom** | After *Restart*, the status said another program was running the bot. |
| **Root cause** | Telegram still held the old long-poll for a short time (409 Conflict). |
| **Fix** | The bot is stopped before the process restarts; a 409 within `CONFLICT_GRACE` (90 s) is retried, not reported. |
| **Detected by** | `tests/test_telegram_channel.py`. |
| **Rule** | Treat a 409 shortly after a restart as transient; stop pollers before `execve`. |

### 1.5 Persistent conflict: Hermes used the same bot token (2026-10-18)

| | |
|---|---|
| **Symptom** | *"Telegram: Another program is already running this bot … Stopping this copy"*, again and again. |
| **Root cause** | A second app on the same computer (Hermes Agent, `hermes-gateway.service`, `Restart=always`) polled Telegram with the **same** bot token. Telegram allows one poller per token. |
| **Fix** | Hermes was stopped and removed by the user. |
| **Detected by** | The conflict text in the log / Doctor *Errors in the last 24 h*. |
| **Rule** | One process per Telegram token. When a conflict persists beyond the grace period, look for other programs (systemd units, other bots) using the token; give each app its own bot. |

### 1.6 Agents built their own Telegram tool with placeholder tokens (2026-10-18, PR #28/#29)

| | |
|---|---|
| **Symptom** | An agent asked the user for the bot token and chat id; a TOOLBOX tool `telegram_integration` contained `YOUR_BOT_TOKEN_HERE`. |
| **Root cause** | Agents had no built-in way to message the user. |
| **Fix** | Built-in `send_telegram_message`; agents are told never to ask for the token; the home-made tool was disabled. |
| **Detected by** | Doctor *Custom tools (TOOLBOX)* (`custom_tools`) flags placeholder credentials and hard-coded secrets. |
| **Rule** | If agents keep building a tool, the product is missing it — add it as a built-in and say so in their instructions. |

---

## 2. Knowledge base

### 2.1 Background extraction NameError (2026-10-18, PR #26)

| | |
|---|---|
| **Symptom** | *"Could not start background knowledge extraction: name '_background_extraction_task' is not defined"* (201× in one log). |
| **Root cause** | A module global was used before it was ever defined. |
| **Fix** | Defined in `myclaw/knowledge/sync.py`. |
| **Detected by** | `ruff` (undefined names) in CI. |
| **Rule** | CI must run ruff with real-error rules (F821 etc.); globals are declared at module level. |

### 2.2 Stale or invented "crash loop" notes written by agents (2026-10-23, branch fix/report-20261023)

| | |
|---|---|
| **Symptom** | Agents reported a "crash loop every 8 seconds, 217 restarts" and "25 files to recover" when the Doctor showed 0 restarts. Notes such as *System Crash Loop Analysis* appeared in the knowledge base. |
| **Root cause** | Auto-extraction saves facts from tool output (`shell`, `read_file`) and conversations. Agents read an **old** report file in the workspace (`system_problems.md`, from the 18 Oct crash loop) and saved it as current knowledge; later turns repeated it. |
| **Fix** | `shell` and `write_file` output is no longer auto-saved (listings, process lists and the agents' own reports were becoming "facts"); error outputs are skipped; both extraction prompts now exclude the current state of the computer (health, errors, crash counts, recovery progress, listings). Notes saved before stay — clean them on the **Knowledge** page (search "crash loop", "recover", "integrity", *Move to trash*). The integrity fix (6.1) removes the false "files differ" input. |
| **Detected by** | `test_transient_tool_output_is_not_saved_as_knowledge` in `tests/test_report_fixes_20261023.py`; compare agent claims with the Doctor report (Restarts, Code integrity). |
| **Rule** | Agents must check live diagnostics (`check_system_health`, `get_recent_problems`) before acting on a report file; knowledge from reports needs a date. |

---

### 2.3 266 notes, but no tags, facts or links (2026-10-23)

| | |
|---|---|
| **Symptom** | The Knowledge page showed every note as an island: 0 tags, 0 facts, 0 links. Note files were bare text (no title, no frontmatter; some with literal `\n`). |
| **Root cause** | `write_note(content=…)` stored only the raw text and dropped the tags/facts/links passed with it; `generate_markdown()` never wrote the text. Every caller (agent tool, both auto-extractors, researcher) passed `content`, so the structure was always lost. The extractors also never asked the model for facts or links. `update_note` lost the text; the CLI passed arguments in the wrong order. |
| **Fix** | `write_note` always writes frontmatter + title + text + Observations + Relations; facts/links in the text are kept; extractors ask for facts and links and offer existing note titles as targets; migration 0002 structures old notes; **✨ Add tags & links** on the Knowledge page enriches them with the model. |
| **Detected by** | `tests/test_knowledge_structure.py` (round trip of text + tags + facts + links, update keeps text, migration, enrich). |
| **Rule** | A write function must store every argument it accepts — test the round trip (write → read → compare). Never let one optional argument silently replace the others. |

---

### 2.4 Links never reached the index; edits erased backlinks (2026-10-24, KB phase 0)

| | |
|---|---|
| **Symptom** | After 2.3 notes had links in their files, but the index (search, `get_related_knowledge`, `build_context`) still knew almost none; agents only ever saw titles and facts, never note text; deleted notes came back in search; hundreds of `session-summary-…` notes. |
| **Root cause** | Code ported from memopad that never worked: relation targets were resolved only by exact permalink of an existing note (notes link by title), `clear_relations` deleted links in both directions on every re-index, `rglob` indexed `.trash/`, the `since` sync computed deletions from the subset of recent files, the circuit breaker lived in a per-call object, moves were deleted afterwards, aliases/metadata were never stored, and the agent context printed only titles and facts. |
| **Fix** | Link resolver (permalink, slug, name, title, alias) with waiting links (`pending_relations`), outgoing-only replace in one transaction, dot-folders skipped, deletions from a full listing, module-level breaker, moves keep the entry id, note text in every agent view, one summary note per day; migration 0003 rebuilds the index. |
| **Detected by** | Reading memopad and ZenSynora side by side, then `tests/test_kb_phase0_*.py` (114 tests: write → index → re-index → force-rebuild must give the same links). |
| **Rule** | Ported code needs an end-to-end test of the feature it claims (here: a link by title survives write, edit of either note, incremental sync and full rebuild). A rebuild from the source of truth must give the same index as the step-by-step updates. |

### 2.5 An independent review of the fix found data loss (2026-10-24, KB phase 0)

| | |
|---|---|
| **Symptom** | (Found before release.) Writing a note with the title of a hand-written note in a sub-folder overwrote it without a copy; facts under a second heading or in a note titled "Links" were removed by the next save (also in older versions); agent search found nothing for a plain sentence; `tag:x NOT y` returned exactly the excluded notes; a sync could drop a note written at the same moment. |
| **Root cause** | New code found more existing files (index fallback) but kept "replace" semantics; the body extractor and the fact/link parser used different rules; boolean search had no fallback for plain text; deletions compared against a fresh entity list instead of the start-of-sync snapshot. |
| **Fix** | A save that would lose anything first keeps the previous version in `.trash/`; facts and links are parsed and stripped by the same line rules everywhere; boolean mode only when the query has operators or quotes; deletions re-check the file just before deleting. |
| **Detected by** | A separate review agent that had not seen the work, with reproduction scripts in a temporary HOME (fuzzing 30 000 search queries, old databases from `main`, 2000–4000-note timings, parallel processes). |
| **Rule** | Any function that overwrites user files keeps the previous version when something would be lost. For changes to stored user data, have the work reviewed by someone who did not write it, with real experiments, before merging. |

---

### 2.6 Reviews of KB phases 2–6 found unsafe defaults before release (2026-10-24 … 27)

| | |
|---|---|
| **Symptom** | (All found before release, by a separate review agent per phase.) Phase 2: about 12 of 20 "conflicts" on realistic notes were not contradictions (`mindy01` vs `mindy02`, temperatures of different days, versions); a `|` in a fact became its "source"; shell commands could land in fact sources. Phase 5: DNS-rebinding SSRF, symlinks in an imported vault copied `/etc/passwd` and the config, `credentials.json` and hidden folders readable inside the workspace, passwords in URLs stored, imports that kept writing after a timeout, re-imports replacing hand-written notes. Phase 3: hybrid ranking pushed the exact keyword hit out. Phase 4: the persona was built from the assistant's and third parties' sentences, a note could inject "ignore previous instructions" into "What I know about you", `admin / password` pairs reached the agent context, a full rebuild kept facts of deleted notes. Phase 6: renamed folders with a dot and `#inbox/` folders were not watched. |
| **Root cause** | Features tested with the author's own examples only: heuristics (conflicts, duplicates, persona) were never run on notes shaped like the real ones; security checks covered the obvious inputs (IPs, `~/.ssh`) but not the second step (DNS answer at connect time, symlink targets, workspace branch); derived text was put into the prompt as if it were the user's own words. |
| **Fix** | Each review's findings fixed with regression tests built from the reviewer's corpus and scripts: strict conflict rules (settings/specs only, ids are not values), pinned and re-checked fetches, the same hidden/secret rules on every path, URL credentials stripped everywhere, deadlines/cancel checked before every write, ingest never replaces a note it did not write, keyword hits kept on top, persona only from facts about the user (note `origin`), distilled context quoted and labelled as information, credential pairs treated as secrets. |
| **Detected by** | An independent review agent per phase with a realistic corpus (notes like this user's), fuzzing, old databases from the previous phase, parallel processes, 2 000–10 000-note timings. |
| **Rule** | Run every heuristic on a realistic corpus and count false positives before shipping. Anything derived from notes that reaches a prompt is quoted and labelled as data, never as instructions. Security checks must cover the step after the check (connect, follow, resolve). |

---

## 3. Code structure

### 3.1 Broken relative imports after `myclaw/tools` became a package (2026-10-18, PR #31)

| | |
|---|---|
| **Symptom** | *"cannot import name 'TaskStatus' / 'SwarmOrchestrator' from 'myclaw.tools.swarm'"*, *"No module named 'myclaw.tools.memory'"*, *"Medic diagnosis itself failed: cannot import name 'check_system_health' from 'myclaw.tools'"*. |
| **Root cause** | After the split into `myclaw/tools/*.py`, `from .swarm`, `.memory`, `.config`, `.provider`, `.backends` pointed inside `myclaw/tools/` (or at the module itself); `admin_dashboard.py` used `..` above the package; `cli memory` used a removed `get_db`; the medic diagnosis imported names that `myclaw.tools` only registers lazily. 26 broken imports in total. |
| **Fix** | `..` imports, medic tools imported from `myclaw.agents.medic_agent`, memory CLI rewritten. |
| **Detected by** | `tests/test_log_fixes_20261018.py::test_every_relative_import_points_at_a_real_module_and_name` (static check of every relative import). |
| **Rule** | Inside `myclaw/tools/`, imports of other `myclaw` modules use `..`. Never `from .tools import <lazy tool>` — import from the module that defines it. |

### 3.2 `SQLitePool._get_lock` missing (2026-10-18, PR #31)

| | |
|---|---|
| **Symptom** | Swarm storage failed after the import fix: *"type object 'SQLitePool' has no attribute '_get_lock'"*. |
| **Root cause** | The sync pool used a helper that only the async pool has. |
| **Fix** | Uses its own `_pool_lock`. |
| **Detected by** | `tests/test_log_fixes_20261018.py::test_sqlite_pool_get_and_release`, swarm tool tests. |
| **Rule** | When an import error is fixed, run the feature end to end — the next bug hides behind it. |

---

## 4. Models and agent turns

### 4.1 Rate limits and timeouts treated as crashes (2026-10-18, PR #31)

| | |
|---|---|
| **Symptom** | *"Unexpected error in think loop"* with traceback and a medic diagnosis for *"temporarily rate-limited upstream"* or *"Request timed out"*. |
| **Root cause** | Every exception took the "unexpected" path. |
| **Fix** | `llm_errors.is_provider_error()`: one warning with a readable reason, no medic run; a rate-limited model is retried once after 5 s when no rotation is set. |
| **Detected by** | `tests/test_log_fixes_20261018.py`. |
| **Rule** | Classify errors: outside problems (rate limit, timeout, bad key, unknown model) are warnings with advice; only real crashes get tracebacks and diagnostics. |

### 4.2 Log noise hid real problems (2026-10-18, PR #31)

| | |
|---|---|
| **Symptom** | 1,861 warnings in a day: configuration warnings written 7 lines × 232 times, *"pyotp not installed"* 31×, a missing file of a disabled TOOLBOX tool. |
| **Root cause** | Warnings logged on every config re-read / every object creation. |
| **Fix** | Config warnings logged once and again only when they change; pyotp notice once (info); disabled tools skipped before the file check. |
| **Detected by** | `tests/test_log_fixes_20261018.py`; Doctor *Errors in the last 24 h* groups repeats. |
| **Rule** | A warning that can repeat must be de-duplicated at the source. |

### 4.3 "I needed more tool steps than allowed for one message" (2026-10-21, PR #33)

| | |
|---|---|
| **Symptom** | *"review all tools one by one"* stopped after 5 tool calls with a canned message. |
| **Root cause** | Chat allowed a fixed 4 follow-up rounds; at the limit all tool results were thrown away; `get_tool_documentation` answered "No documentation found" for every built-in tool, so the agent kept calling it. |
| **Fix** | `agents.max_tool_rounds` (default 12); at the limit the agent answers from what it found and the user can say "continue"; built-in tool docs and `list_tools(details=True)`. |
| **Detected by** | `tests/test_tool_step_limit.py`. |
| **Rule** | Limits are settings, never silent constants; at a limit, return the work done so far. A tool must give useful output for every input it accepts. |

### 4.4 Fixed 300-second task limit (2026-10-23, branch fix/report-20261023)

| | |
|---|---|
| **Symptom** | *"Task … FAILED - exceeded 300s timeout"* (CRITICAL) for "analyze this GitHub app and make a diagram". |
| **Root cause** | The task timer had a hard-coded 300 s maximum; with 12 tool rounds and free models it is too short, and it could also stop a job before the job's own timeout. |
| **Fix** | `timeouts.task_seconds` (default 600, 60–7200; Settings → Features → *Timeouts & memory*); jobs pass their own timeout via `TASK_MAX_SECONDS`. |
| **Detected by** | `tests/test_report_fixes_20261023.py::test_task_limit_comes_from_settings_and_jobs`. |
| **Rule** | Two limits on the same work must agree (job timeout vs task timer); the outer one wins. |

---

## 5. Agent tools

### 5.1 Agents could not create or run jobs (2026-10-21, PR #34)

| | |
|---|---|
| **Symptom** | Agents' "scheduled tasks" never appeared on the Jobs page and disappeared on restart; without Telegram `schedule` crashed (`None.run_once`). |
| **Root cause** | `schedule`/`nlp_schedule` used Telegram's in-memory JobQueue; there were no tools for the Jobs system. |
| **Fix** | `job_create`, `job_list`, `job_run`, `job_status`, `job_update`; `schedule`/`nlp_schedule` create Jobs-page jobs when the Web UI runs. |
| **Detected by** | `tests/test_agent_jobs.py`. |
| **Rule** | One scheduling system: anything an agent schedules must be visible, persistent and reported. |

### 5.2 Shell refused every `|` and `&&` (2026-10-23, branch fix/report-20261023)

| | |
|---|---|
| **Symptom** | *"Blocked command with dangerous characters"* for a pipe (`ps aux` piped into `grep zensynora`) or `pwd && ls -la` — agents spent many tool steps working around it. |
| **Root cause** | A character blacklist rejected all operators. Also: `shell.py` imported `ALLOWED_COMMANDS` once, so allow-list changes were not seen; `find -delete` / `-exec` were allowed. |
| **Fix** | A parser allows pipe, `&&`, or-chains and `;` between **allowed** commands and runs them without a shell (pipes are wired between the processes). Still refused: dollar sign, backtick, backslash, braces, redirection, parentheses, background `&`, new lines. `find -delete` / `-exec` / `-ok` / `-fprint` are blocked; the allow-list is read at call time. |
| **Detected by** | `tests/test_report_fixes_20261023.py` (parse, refuse, run). |
| **Rule** | Security checks must validate structure (each command in a chain), not ban harmless syntax; read mutable settings at call time, not at import. |

### 5.3 `read_file` errors flooded the error list (2026-10-23, branch fix/report-20261023)

| | |
|---|---|
| **Symptom** | ERROR *"Is a directory: …/workspace"*, *"No such file or directory: …/workspace/config.json"*; a 64 MB zip could be read as text. |
| **Root cause** | Agent mistakes were logged as ERROR and answered with a bare OS error. |
| **Fix** | Folders are listed; a missing file shows what is there; paths outside the workspace explain what agents may read and which diagnostic tools to use; binary files are refused and large files are cut at 200 KB; logged as info/warning. |
| **Detected by** | `tests/test_report_fixes_20261023.py`, `tests/test_tools.py`. |
| **Rule** | Errors caused by agent input are INFO/WARNING and say what to do next; ERROR is for faults in ZenSynora. |

---

## 6. Doctor, medic and integrity

### 6.1 "44 files differ" after every update (2026-10-23, branch fix/report-20261023)

| | |
|---|---|
| **Symptom** | Doctor *Code integrity*: *"44 file(s) differ: install.sh, myclaw/__init__.py …"*; agents then "restored" files with `recover_file`. |
| **Root cause** | The integrity baseline was stale only when the **version** changed. Updates install a new release folder with the same version (0.7.5 → 0.7.5), so the baseline of an older release (14 Oct) was compared with new code. |
| **Fix** | A baseline made for another install folder is stale and is re-recorded automatically. |
| **Detected by** | `tests/test_report_fixes_20261023.py::test_baseline_from_another_release_folder_is_stale`. |
| **Rule** | Anything keyed on the version must also key on the install root / release id. |

---

## 7. Install, update and CI

### 7.1 Removing another app removed Node.js; updates reused the old web UI (2026-10-21, PR #35)

| | |
|---|---|
| **Symptom** | Every update said *"npm not found; reusing the previous web UI build"*; new pages never appeared. |
| **Root cause** | `~/.local/bin/node`, `npm`, `npx` were symlinks into `~/.hermes`; removing Hermes removed them. Nothing installed Node.js; the updater only noted it. |
| **Fix** | `updater/nodejs.py`: find Node.js 20.19+ or download Node.js 22 LTS (SHA-256 verified) into `~/.local/share/zensynora/node`; `update.sh node`; preflight checks Python venv/pip; `UPDATER_PROTOCOL = 3` so old updaters hand over. |
| **Detected by** | `tests/test_updater_node.py`; Doctor *Node.js for Web UI updates* (`node_runtime`). |
| **Rule** | Every build requirement is checked and installed by the installer/updater — never assumed. Before removing software, check what links into it. |

### 7.2 An update was killed when the desktop session restarted (2026-10-21)

| | |
|---|---|
| **Symptom** | The update log stopped mid `pip install`; ZenSynora was stopped. |
| **Root cause** | ZenSynora ran from the desktop session, not as a service; the session restart ended it and the update it had started. The previous release stayed active (nothing was broken). |
| **Fix** | Run the update again (`update.sh --force`); it completed and installed Node.js 22. |
| **Detected by** | Update log ends without *✔ Updated*; Doctor *Background service* shows *inactive*. |
| **Rule** | Long operations (updates, jobs) need ZenSynora running as a service (systemd user unit) — not in a terminal or desktop session. |

### 7.3 Docs CI failed after adding diagrams (2026-10-18, PR #32)

| | |
|---|---|
| **Symptom** | GitHub check *Docs / build* failed: *"diagrams/ is out of date"*. |
| **Root cause** | New mermaid blocks were added to the docs without regenerating `diagrams/*.html`. |
| **Fix** | `python diagrams/generate.py` and commit the result. |
| **Detected by** | `.github/workflows/docs.yml`. |
| **Rule** | Every new or changed mermaid block → run `python diagrams/generate.py` before committing. |

### 7.4 CI checks that were missing or wrong (2026-10-18, PR #29)

| | |
|---|---|
| **Symptom** | CI failed on unrelated things (graphify extra, ruff running all rules, Docker build missing README, mypy without stubs); later the updater was not type-checked at all. |
| **Fix** | ruff with real-error rules, mypy with stub packages, Docker smoke test, `mypy myclaw/ updater/` (PR #35). |
| **Rule** | CI checks every shipped Python package; a red check must mean a real problem. |

### 7.5 A completed restore looked failed because progress storage failed (0.8.5 validation)

This was reproduced in isolated release-validation experiments, not diagnosed
on the user's Linux installation.

| | |
|---|---|
| **Symptom** | Restored content and a cleared recovery marker, but the API returned a progress-write error and skipped its reload hook. |
| **Root cause** | The auxiliary final progress save raised after the actual restore had succeeded. |
| **Fix** | Progress writes warn once and do not mask the operation result. Completed results expose `progress_warning`; released process locks identify stale progress as unavailable. |
| **Detected by** | `test_completed_restore_keeps_success_and_reload_hook_when_progress_write_fails` and an independent injected-failure/recovery experiment. |
| **Rule** | Observability failure must not turn completed data work into a false operation failure; report it separately and still run required completion hooks. |

---

## 8. Models, files and runtime (2026-10-29 – 2026-11-01)

### 8.1 False "Task FAILED – exceeded 330s timeout" (2026-10-29, PR #45)

| | |
|---|---|
| **Symptom** | Four CRITICALs for two jobs that had answered; their timers ran to the limit. |
| **Root cause** | One `Agent` object served two runs at once; the current task id was a plain attribute, so the second run overwrote the first's and its timer was never completed. |
| **Fix** | The task id is per run (`contextvars`). |
| **Detected by** | `tests/test_report_fixes_20261029.py` (two overlapping runs). |
| **Rule** | State of one run on a shared object lives in a context variable, never a plain attribute. |

### 8.2 Tools hung for 30 s after an event loop ended (2026-10-29, PR #45)

| | |
|---|---|
| **Symptom** | *"parallel_executor: Execution timed out after 30.0s"*; the tool never ran. |
| **Root cause** | The worker pool and the executor's semaphore were process singletons bound to the first event loop; after it closed, work was queued for workers that no longer existed. |
| **Fix** | Workers restart in the caller's loop; one semaphore per loop. |
| **Detected by** | Regression tests that use two event loops. |
| **Rule** | Singletons that hold asyncio objects (queues, locks, tasks) must be per event loop. |

### 8.3 Agents wasted tool steps on small mistakes (2026-10-29, PR #45)

| | |
|---|---|
| **Symptom** | ERROR *"unexpected keyword argument 'url'"*; WARNING *"Unknown tool called: list_jobs"*; `grep … 2>/dev/null` refused three times. |
| **Root cause** | Extra arguments raised TypeError; unknown names got no hint; the shell refused every `>`. |
| **Fix** | Extra arguments are dropped with a note listing the real ones; *"Did you mean: job_list"*; `2>/dev/null` and `2>&1` are accepted after a command (all other redirection still refused). |
| **Detected by** | `tests/test_report_fixes_20261029.py`. |
| **Rule** | When agents keep making the same harmless mistake, accept it or answer with the fix — don't just refuse. |

### 8.4 Agents wrote instructions as Python tools (2026-10-31, PR #46)

| | |
|---|---|
| **Symptom** | TOOLBOX tools such as `agent_coordination_skill` only returned a fixed description; one registry entry pointed at a deleted file; READMEs without tools. |
| **Root cause** | Agents had no way to write a skill, and nobody could edit, delete or repair tools. |
| **Fix** | Tools page: create, edit, delete (to `TOOLBOX/.trash`), **Make skill** (code read, never run), **Repair**, export/import; deleted and replaced skills go to `skills/.trash`. |
| **Detected by** | `tests/test_toolbox_manage.py`; the page lists "instructions only" tools and repair actions. |
| **Rule** | Every stored thing agents can create, the user can see, edit, remove (to a trash) and move to another install. |

### 8.5 Files sent on Telegram never reached the agent (2026-10-31, PR #48)

| | |
|---|---|
| **Symptom** | *"the file is skill-creation.pdf, use it as template"* → the agent called `assimilate('skill-creation.pdf')`: *does not exist*. |
| **Root cause** | The bot used only the caption and never downloaded files; the PDF/Word/Excel readers were an optional extra not installed on the machine. |
| **Fix** | Files are saved in `workspace/inbox/telegram/<date>/` and the agent is told where, with the start of the text; `read_file` reads PDF/Word/Excel; the readers are core dependencies; opt-in `files_to_knowledge`. |
| **Detected by** | `tests/test_telegram_channel.py` (the exact case); checking the user's installed packages. |
| **Rule** | A feature users expect to just work (reading a file they send) must not depend on an optional extra; check what is really installed on the user's machine. |

### 8.6 Semantic cache warning on every start (2026-10-31, PR #49)

| | |
|---|---|
| **Symptom** | WARNING *"sentence-transformers not installed. Semantic cache will use hash-based matching only."* |
| **Root cause** | The cache only knew sentence-transformers (PyTorch, several GB); also, its similarity search ran only for that model. |
| **Fix** | It uses the knowledge base's fastembed model (shared, ONNX); `fastembed` is a core dependency on 64-bit x86/ARM; without it, one INFO line. |
| **Detected by** | `tests/test_semantic_cache_fastembed.py`. |
| **Rule** | Before adding a dependency, check whether one already in the app does the job; limit platform-specific ones with markers. |

### 8.7 Agents with their own model had no fallback (2026-11-01, PR #50)

| | |
|---|---|
| **Symptom** | 404 *"models/cohere/north-mini-code:free is not found"* from Gemini; the turn failed. |
| **Root cause** | 9 agents had an OpenRouter model name with the default provider (Gemini); rotation only covered agents using the default model (2 of 15). |
| **Fix** | Every agent falls back (own model → default → rotation), ordered by measured health and latency, at most 170 s per call; a model gone for good (404/403) is replaced in all agents by the one that answered; mismatch check in Doctor, Settings and the Models page. |
| **Detected by** | `tests/test_model_failover.py`; Doctor check *Agent models match their providers*. |
| **Rule** | Every model call has a fallback and a time limit; validate provider/model pairs when they are saved. |

### 8.8 Knowledge Usage tab never worked in the Web UI (2026-11-01, branch infographics)

| | |
|---|---|
| **Symptom** | `/api/knowledge/usage*`, `/api/knowledge/benchmarks` returned 404; the Usage tab stayed empty and no daily growth snapshots were taken. |
| **Root cause** | `knowledge_usage_api.router` (and its snapshot start/stop) was written and unit-tested but never included in `myclaw/web/api.py`. |
| **Fix** | Router and startup/shutdown handlers registered. |
| **Detected by** | `tests/test_web_routes_registered.py` — every route of every `myclaw/web/*` router must be served by the app. |
| **Rule** | A new router must be registered and have a test that calls it through the app, not only its functions. |


### 8.9 Agent blocked by "50 jobs" while the Jobs page showed 6 (2026-11-04, branch no-repeat-tool-calls)

| | |
|---|---|
| **Symptom** | An agent said it could not create a job: "agents already created 50 jobs". The Jobs page showed fewer than 10. |
| **Root cause** | The agent repeated the identical `job_create` call in every tool step: 51 calls per message (501 after the step limit was raised to 500). The first bursts created 50 identical jobs. After that every call returned the limit error and the model retried until its steps ran out. The user had since deleted the duplicates, but the agent kept repeating its earlier answer. |
| **Fix** | A call (same tool, same arguments) that already gave the same result twice in one message is not run again, and the model is told to use that result. Two rounds in a row made only of such repeats end the tool loop. Polling (same call, new result) still works. `job_create` returns the existing job instead of creating an identical one. |
| **Detected by** | `tests/test_repeat_tool_calls.py` |
| **Rule** | The tool loop must notice an agent repeating itself; tools that create things must not create the same thing twice. |

### 8.10 Agents could not find tool_executor.py (2026-11-05, branch source-search)

| | |
|---|---|
| **Symptom** | Agents asked to look at `tool_executor.py` said the module does not exist, and repeated the search until the repeat guard stopped them. |
| **Root cause** | `list_source_files` used `Path.glob(pattern)` from the program folder, so `tool_executor.py`, `*executor*` and `*tool_executor*` only matched files in the top folder. `read_source_file` needed the full path. The file is `myclaw/agent_internals/tool_executor.py`. |
| **Fix** | Names and wildcards search every folder (hidden and build folders pruned), paths match at any depth, a miss suggests close names, and `read_source_file` finds a file by its name. |
| **Detected by** | `tests/test_source_files.py` |
| **Rule** | A lookup tool must find what an agent naturally asks for (a bare file name) and say what to try when it finds nothing. |
---

### 8.11 Jobs stopped half way: "I needed more tool steps" (2026-11-06, branch tool-loop-cache)

| | |
|---|---|
| **Symptom** | Every job run on mindy01 since 2026-11-02 failed with "I needed more tool steps than this job allows" — Evolve jobs with 30 steps after 0.5–6 s. The medic kept raising *Tool steps*, without effect. |
| **Root cause** | The semantic response cache found answers by similarity to the **last user message** only. In the tool loop that message stays the same (tool results come after it), so each follow-up model call got the first call's cached answer back in ~1 ms: "call the same tool again". The activity log showed 445 of 848 model answers taking ≤ 5 ms and 767 blocked repeats. The repeat guard then ended the loop, and the run was labelled as the step limit. |
| **Fix** | Follow-up calls in the tool loop (and the wrap-up) use exact cache matches only (`semantic_cache.exact_only()`). A run ended by the repeat guard is marked "I stopped: I kept repeating the same tool call…" (still failed); the medic gives a tool/prompt diagnosis instead of more steps. |
| **Detected by** | The jobs database and Doctor → Logs (activity log) on mindy01; `tests/test_tool_loop_cache.py`. |
| **Rule** | A cache key must cover everything that changes the answer; a fuzzy match is only for a fresh question, never for a step inside a running task. A stop message names the real reason. |

### 8.12 The Knowledge page showed only 2000 notes (2026-11-06, branch tool-loop-cache)

| | |
|---|---|
| **Symptom** | mindy01 has 3011 notes; the Knowledge page (graph, notes, tags, Overview) showed 2000 and "Only the first 2000 notes are shown". |
| **Root cause** | `MAX_NODES = 2000` in `myclaw/web/knowledge_api.py`, a fixed cap set when the page was built (2026-10-18) to keep it fast. No measurement or setting behind it. |
| **Fix** | The cap is removed. Measured: 3011 notes in 0.8 s, 10,000 in 2.4 s; the graph draws 3011 notes smoothly in the browser. |
| **Detected by** | The user; `tests/test_knowledge_api.py::test_graph_shows_every_note_not_only_the_first_2000`. |
| **Rule** | No hidden fixed caps on user data: measure first, and if a limit is needed make it a setting and say so on the page. |

### 8.13 The default agent used a hidden, older prompt (2026-11-07, branch zensynora-core)

| | |
|---|---|
| **Symptom** | Found while making the ZenSynora core editable: the default agent's instructions did not contain the built-in prompt's parts about Rules, customization proposals and the knowledge base. |
| **Root cause** | `Agent._load_system_prompt` prefers `myclaw/profiles/<name>.md` in the program folder; `default.md` existed there (an older copy of the prompt), so the default agent never got `SYSTEM_PROMPT`. The file was invisible to the user and replaced by every update. |
| **Fix** | The file is removed; the built-in prompt is the ZenSynora core (editable, `~/.myclaw/customize.json`) + a fixed tools-and-safety part, for the default agent and every agent without its own prompt. |
| **Detected by** | Review; `tests/test_customize.py::test_the_default_agent_gets_the_core_and_edits_apply_at_once`. |
| **Rule** | One base prompt, visible to the user: no second hidden copy of instructions in the program folder. |

### 8.14 "Request exceeds the available context size (8192 tokens)" (2026-11-08, branch context-fit-chat-model)

| | |
|---|---|
| **Symptom** | mindy01: `Agent Mindy failed in channel dm-mindy … All models in the rotation failed` — every LM Studio model: *request (14407 tokens) exceeds the available context size (8192 tokens)*; every free OpenRouter model: 429 *free-models-per-day*. Logged as ERROR with a traceback. |
| **Root cause** | (1) Nothing fitted a request to the model unless the agent had a context length set; the 128 tool definitions alone are ~9,000 tokens, more than 8,192. (2) LM Studio reports `max_context_length` and `loaded_context_length`; only the maximum was read. (3) LM Studio's wording matched neither the "too long" nor the "model-server error" patterns. (4) A daily limit was treated like a per-minute one (60 s cooldown). (5) The chat engine and job runner logged every failure with `logger.exception`. |
| **Fix** | `Agent._fitted` / `context_budget.call_fitted`: every call is fitted to the smallest known limit; an overflow error teaches the limit (`learn_from_error`) and the same model is asked again with a request that fits (`fit_messages` + `TOOL_BUDGET`: short tool descriptions, `ESSENTIAL_TOOLS` first). `loaded_context_length` first. Patterns for LM Studio / llama.cpp / Anthropic. Daily limits: 1 h cooldown, no quick retry. `llm_errors.log_failure`: model problems are one-line warnings. |
| **Detected by** | The user's log; `tests/test_context_fit.py`. |
| **Rule** | Fit every request to what the model can take, and learn the real limit from the server's answer; classify errors by every provider's wording, with a cooldown that matches how long the problem lasts. |

---

## Rules for future changes

1. **Imports:** inside `myclaw/tools/`, imports of other `myclaw` modules use `..`. Never import lazily registered tools from `myclaw.tools` — import from the defining module. The static import test must stay green.
2. **Version-keyed state:** baselines, caches and markers keyed on the version must also key on the install root / release folder.
3. **Telegram:** one process per bot token; only one ZenSynora component owns the bot (`run_in_webui`).
4. **Diagrams:** after adding or changing a mermaid block, run `python diagrams/generate.py`.
5. **Updater:** any change in update behaviour bumps `UPDATER_PROTOCOL` so installed updaters hand over.
6. **Requirements:** installer and updater check and install every requirement (Python venv/pip, Node.js); nothing is assumed to be on PATH.
7. **Log levels:** errors caused by agent or user input are INFO/WARNING; ERROR/CRITICAL only for faults in ZenSynora. Repeating warnings are de-duplicated at the source.
8. **Tool results:** a tool returns an actionable message for every input (what is wrong, what to do next); never a bare exception text.
9. **Limits:** limits are settings with sane defaults (`agents.max_tool_rounds`, `timeouts.task_seconds`, job timeout), and nested limits agree. At a limit, return the partial result.
10. **Security checks:** validate structure (each command in a chain, each path) instead of banning harmless syntax; read allow-lists at call time.
11. **Error classes:** model-server problems (rate limit, timeout, bad key, unknown model) are not crashes — no traceback, no medic run.
12. **Stale information:** agents verify with live diagnostics before acting on a report or a knowledge note; reports carry a date.
13. **Missing features show up as agent workarounds:** when agents build their own tool for something, add it as a built-in.
14. **Long operations:** run ZenSynora as a service for updates and scheduled jobs.
15. **After fixing an error, run the feature end to end** — the next bug is often hidden behind the first.
16. **Ported code:** test the feature end to end, not just that it imports; a full rebuild from the source of truth must equal the step-by-step result.
17. **User files:** never overwrite or delete a user's file without keeping the previous version (`.trash/`) when anything would be lost.
18. **Independent review:** changes to stored user data are reviewed by an agent or person that did not write them, with real experiments, before merge.
19. **Heuristics:** run them on a realistic corpus (notes shaped like the real ones) and count false positives before shipping; when in doubt, flag less.
20. **Prompt hygiene:** text derived from notes, imports or web pages that reaches a prompt is quoted and labelled as information, never as instructions; it never speaks as the user.
21. **Check the next step too:** a URL check must hold at connect time (pin the address, re-check redirects), a path check must hold after following symlinks, and every entry path (agent, CLI, upload) uses the same rules.
22. **Optional and off by default:** features that change what agents see or run in the background are opt-in; heavy libraries (PyTorch) are optional extras; no thread runs while a feature is off. A library a core feature needs (reading a PDF the user sends) is a core dependency, limited by platform markers where wheels are missing.
23. **Per-run state:** state of one run on a shared object lives in a context variable; singletons that hold asyncio objects are per event loop.
24. **Model calls:** every model call has a fallback and a time limit (no workflow waits more than 180 s); only permanent failures (404, 403, refused) change settings, and every automatic change is logged with the old value.
25. **Validate pairs at save time:** settings that only work together (provider + model) are checked when saved and by the Doctor.
26. **Users can manage what agents create:** see, edit, remove (to a trash) and export/import.
27. **Registered or it does not exist:** every web router is included in the app; `tests/test_web_routes_registered.py` checks it.
28. **No endless repeats:** an identical tool call that keeps giving the same result is not run again; creating tools do not create duplicates.
29. **Find what is asked for:** lookups accept a bare name and answer a miss with what to try.
30. **Caches and stop reasons:** a fuzzy (similarity) cache match is only for a fresh question, never for a step inside a running task; a stopped run says the real reason. No hidden fixed caps on user data.
31. **One visible base prompt:** the instructions agents start with are the ZenSynora core the user can see and edit, plus a fixed technical part; no hidden copies.
32. **Fit the request to the model:** learn the real context from the server (loaded size, error text) and shrink the request (old messages, tool list) before giving up; cooldowns match how long a limit lasts.
