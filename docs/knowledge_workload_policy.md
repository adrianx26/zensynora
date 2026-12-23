# Knowledge workloads, hardware admission and Medic

Knowledge work is no longer scheduled only by whether it has an item in a
queue. Automatic work must also be safe for the machine and responsive for the
person using the Web UI.

## Why there is a workload controller

The existing knowledge write budget still owns the SQLite write lock: one
background writer per base and at most two global writer slots. It does not
coordinate CPU-heavy reads, embedding model loading, filesystem scans, graph
serialization, network research or overview generation. Those workloads use
the controller in `myclaw/knowledge/workloads.py`.

```mermaid
flowchart TD
    request["Foreground user/agent request"] --> admit["Workload admission"]
    auto["Startup · timer · watcher · stale cache"] --> admit
    ui["Coarse Web UI presence<br/>visible tab + last interaction"] --> admit
    hardware["CPU · available RAM · disk<br/>process RSS · process CPU time"] --> admit
    history["Previous duration and peak RSS<br/>knowledge-workloads.db"] --> admit
    admit --> allowed{"Allowed now?"}
    allowed -- "no" --> defer["Record deferred + reason<br/>retry later; never start together"]
    allowed -- "yes" --> run["Start and record process / thread / estimate"]
    run --> writes["Shared SQLite write budget<br/>per-base + global slots"]
    run --> finish["Record OK / error / cancelled / interrupted<br/>duration + resource result"]
    finish --> medic["Doctor report and Medic advisor<br/>recommend safer mode, idle delay, batch or model"]
    finish --> prometheus["Prometheus workload counters<br/>activity log lifecycle rows"]
```

## Default operating modes

| Mode | Processes | Current default |
|---|---|---|
| Foreground | Agent/search request, graph and duplicate UI work | Starts for the user request and is timed. A Web UI presence signal does not block foreground work. |
| Idle automatic | Embeddings and distillation | Staggered after startup; deferred while the UI/agent is active, CPU is high, RAM is low or another heavy Knowledge workload is running. |
| Background automatic | File-watcher initial scan, indexing, overview refresh | Debounced/coalesced; uses the same UI and resource admission policy. Foreground note saves retain priority. |
| Scheduled | Usage snapshots and idle evaluation | Run after the configured idle/startup window; no immediate all-base snapshot on process startup. |
| Manual | Full backfill, rebuild, assimilation, crawl, VACUUM/maintenance | Explicit user/agent action. The API returns a cost estimate. Manual work can run while the UI is visible and accepts user-chosen CPU contention, but is still refused below the hard free-RAM minimum. |

The default thresholds are in Settings:

* `knowledge.adaptive_workloads`: `true`
* `knowledge.workload_idle_seconds`: 20 seconds
* `knowledge.workload_cpu_max_pct`: 80%
* `knowledge.workload_memory_min_gb`: 1 GB
* `knowledge.workload_startup_delay_seconds`: 15 seconds between staggered
  startup categories

The scheduler staggers major startup work further: usage/watch, semantic
embedding and distillation do not receive the same startup due time.

## What a process costs

Before admission, every registered workload returns an estimate containing:

* p95 duration from up to 20 prior matching runs, or a profile fallback;
* estimated CPU seconds and peak process memory;
* estimated disk I/O;
* whether model and network work is expected;
* whether the workload is low, medium, high or very high weight.

The fallback is deliberately conservative and is not a billing estimate.
After the run, ZenSynora records actual duration and process-level CPU/RSS
samples. CPU and RSS are snapshots of the ZenSynora process, not an exact
per-thread accounting claim. Heavy workloads also sample peak process RSS.
Medic uses the measured history to refine future duration and memory estimates.

## Web UI activity

The browser sends an opaque, random tab ID, a visible/hidden flag and only a
coarse `knowledge` / `other` view classification. It does not send page URLs,
titles, prompts, note text, channels or identities. Entries expire after 90
seconds; the backend exposes only aggregate tab activity. Chat WebSocket pings
are still transport keepalives and are not treated as human activity.

Visible UI presence blocks new automatic maintenance, while foreground
requests remain responsive. On active interaction the client refreshes the
presence signal at most every ten seconds, with a twenty-second heartbeat.

## Lifecycle records

Every admitted, deferred or completed workload is stored in
`~/.myclaw/knowledge-workloads.db`, retained for 31 days:

`queued/deferred → started → progress → ok | error | cancelled | interrupted`.

Each record contains:

* workload name, base, trigger and policy;
* run ID, PID and thread name;
* start, finish and duration;
* pre-run estimate and resource snapshot;
* actual result summary, process CPU/RSS data and error;
* the reason for deferral (UI active, heavy workload running, CPU pressure,
  memory pressure, same workload running, or agent/job activity).

The same lifecycle is written to Doctor Logs as
`kind=knowledge_workload`. Prometheus exports:

* `zensynora_knowledge_workloads_total`;
* `zensynora_knowledge_workload_duration_seconds`;
* `zensynora_knowledge_workloads_active`.

A dead PID is marked `interrupted` the next time status/history is read.

## Medic decisions

Medic receives:

* current CPU and free RAM;
* active Web UI presence;
* active and recent Knowledge workloads;
* p95 observed duration versus estimate;
* deferred-run reasons and failure rate;
* process resource samples.

`analyze_knowledge_workloads(hours)` is read-only and returns findings. It can
recommend deferring heavy work, increasing the idle window, reducing batch
size/concurrency, inspecting repeated failures or using a smaller embedding
model. `tune_knowledge_workloads()` applies only conservative in-process
thresholds: it increases idle/startup delays on CPU or RAM pressure. It does
not edit code, settings, notes, providers or user data and disappears on
restart, allowing the next start to adapt again.

The same findings are included in Doctor reports and exposed by
`GET /api/knowledge/workloads`. The Knowledge health line shows active
maintenance and explains when automatic work is waiting for UI idle time.

## Limits and guarantees

* The controller does not make an overloaded machine safe by itself. It
  reduces avoidable contention; the OS, model runtime and hardware remain the
  final limit.
* Process-level CPU/RSS metrics include other work in the same ZenSynora
  process. Heavy automatic KB work is intentionally serialized to make those
  samples useful.
* Foreground user latency is prioritized, not silently cancelled.
* Manual/backfill/maintenance actions are blocked only by same-workload
  concurrency and the configured free-RAM minimum; the UI reports the cost
  estimate and reason. CPU pressure defers automatic work, not an explicit
  user decision.
* No workload policy can bypass the existing data, merge, approval or
  self-update safety boundaries.

## Windows and Linux

The controller contains no POSIX-only APIs. Paths use `pathlib.Path.home()`,
SQLite uses the same timeout/WAL settings on both platforms, and threads,
monotonic timers, PID checks, CPU/RAM and disk probes use Python, `threading`
and `psutil`. CPU sampling is primed with a short first sample so a cold
`psutil.cpu_percent()` value cannot bypass saturation checks. Disk, process,
CPU and RAM probes fail independently: an unavailable drive does not erase
usable CPU/RAM telemetry.

Browser presence uses standard `visibilitychange`, `pagehide`, `fetch` and
Web Crypto APIs. `crypto.randomUUID()` falls back to an opaque per-document
random token when unavailable. A duplicated tab receives a new identity.

The repository's CI test matrix runs the full suite on Linux (Python 3.11 and
3.12) and Windows (Python 3.11). Focused workload tests cover CPU priming,
independent disk failures, monotonic idle/expiry timing, SQLite lifecycle
history and per-tab aggregate presence. Production code has no
`windows-only`/`linux-only` branch for this feature.
