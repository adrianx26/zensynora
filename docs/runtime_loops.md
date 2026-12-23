# Runtime loops and recurring control cycles

> Applies to the current Web UI and knowledge subsystem. Updated 2026-12-20.

This document counts a **logical loop** as a long-lived scheduler, queue
consumer, polling cycle, WebSocket session loop or animation cycle. It does not
count ordinary `for` loops, bounded retries, graph traversal, database chunking
or a one-off stream read. The same loop class can be instantiated more than
once—for example, one mailbox per agent or one typing loop per active Telegram
reply.

This is a catalog of loop families, not a runtime worker count. Feature
switches, lazy-loaded views and active connections determine how many are alive
at a particular moment.

## 1. Whole-application loop landscape

The Web UI is not driven by one central loop. Small, bounded loops sit around
the event loop, while the knowledge subsystem owns independent workers so that
filesystem, SQLite, embedding and browser work do not share one lock.

```mermaid
flowchart TB
    subgraph FE["Browser — recurring loop families"]
        direction LR
        FE_H["1 · app health poll"]
        FE_C["1 · chat heartbeat / reconnect"]
        FE_J["2 · jobs + backups polling"]
        FE_O["1 · costs polling"]
        FE_M["3 · models, proposals + settings/Telegram"]
        FE_U["1 · update polling"]
        FE_K["7 · Knowledge semantic, evaluate, health,<br/>maintenance, import, jobs + overview"]
        FE_D["1 · distilled progress / decisions"]
        FE_R["2 · graph canvas RAF + typewriter RAF"]
    end

    subgraph API["Web API / event loop"]
        API_WS["WebSocket receive + event pumps"]
        API_HTTP["REST requests"]
        API_START["startup / shutdown wiring"]
    end

    subgraph BE["Backend — recurring loop families"]
        direction LR
        BE_S["2 · async scheduler<br/>job runner"]
        BE_W["3 · worker pool<br/>agent mailboxes<br/>semantic inference"]
        BE_C["4 · channel WebSocket<br/>legacy WebSocket<br/>Telegram queue + typing"]
        BE_K["8 · background sync<br/>watcher · embedding · recall<br/>distill · evaluate · usage<br/>overview cache"]
        BE_O["3 · hourly snapshots<br/>Doctor auto-explain<br/>Medic review"]
    end

    subgraph STORE["State and external work"]
        DB[("SQLite indexes<br/>usage · cache · jobs")]
        FS[("Markdown files<br/>and imports")]
        LLM["Model / provider calls"]
    end

    FE_H --> API_HTTP
    FE_J --> API_HTTP
    FE_K --> API_HTTP
    FE_C --> API_WS
    FE_R -. local canvas/text work .-> FE_R

    API_HTTP --> BE_S
    API_HTTP --> BE_W
    API_WS --> BE_C
    API_START --> BE_K
    API_START --> BE_O

    BE_S --> DB
    BE_W --> LLM
    BE_K --> DB
    BE_K --> FS
    BE_C --> API_WS
    BE_O --> DB
```

## 2. Knowledge-page loop cascade

The Knowledge page can activate several loops, but they serve different
purposes and run with different bounds. The graph visualisation can be turned
off independently, which removes its request and canvas work.

```mermaid
flowchart LR
    V["Open Knowledge page"]
    O["Overview summary<br/>session cache + 204 revision check"]
    S["Semantic status<br/>recursive poll while busy"]
    H["Health poll<br/>15 s after request settles"]
    J["Import/job poll<br/>1–15 s; active jobs faster"]
    E["Evaluation poll<br/>while a run is active"]
    M["Maintenance poll<br/>only while Optimize / Compact runs"]
    G{"Graph enabled?"}
    R["Graph RAF + layout<br/>only while mounted / animated"]
    A["Lazy analytics<br/>growth · groups · attention"]
    OFF["No graph request<br/>no canvas · no layout"]

    V --> O --> A
    V --> H
    V --> S
    V --> J
    V --> E
    V --> M
    V --> G
    G -- "yes" --> R
    G -- "no" --> OFF

    O -. revision stale .-> C["Overview refresh worker<br/>3 s debounce · one per base"]
    C --> DB[("overview cache<br/>revision + JSON")]
    DB --> O
    DB -. graph/note changes .-> R
```

## 3. Start, wait, work, stop

The recurring loops use one of three stopping models: an application shutdown
event, an explicit per-job stop flag, or unmount/visibility cleanup in React.
No polling loop should begin another request before the previous one settles.

Chat history and reconnect requests are owned by the mounted channel view:
disconnect, channel change and unmount abort obsolete work, and live events are
replayed over the current snapshot. Costs schedules its next refresh only after
the previous batch settles, retains successful data on failure, and cancels both
requests and timers on unmount or admin-key change. Typewriter text uses timed
reveals and a cancellable animation frame for its cursor, without effect-driven
state resets that retrigger lint errors.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Waiting: feature enabled / component mounted / job queued
    Waiting --> Working: due time, event, queue item or state change
    Working --> Waiting: result committed; schedule next wake
    Working --> Debounced: more changes arrived during work
    Debounced --> Working: debounce expires
    Waiting --> Stopped: shutdown, tab hidden, feature off
    Working --> Stopped: cancellation requested
    Stopped --> Idle: remount / restart / next user action

    state Working {
        [*] --> AcquireBudget
        AcquireBudget --> ReadOrCompute
        ReadOrCompute --> Persist
        Persist --> Publish
        Publish --> [*]
    }
```

## Knowledge loop inventory

| Loop | Trigger | Main stop condition | Purpose |
|---|---|---|---|
| Background sync | Timer, interval 60 s | Task cancellation | Re-read changed Markdown into the index |
| File watcher | Filesystem events or 5 s polling | Stop event | Debounce edits and re-index only relevant files |
| Embedding scheduler | Note indexed / periodic scan | Stop flag; feature off | Queue semantic vectors by base |
| Embedding inference engine | Priority queue item | Process shutdown | Serialize model inference and prioritize user queries |
| Recall workers | Search request | Queue shutdown | Run four search strategies within configured limits |
| Distillation scheduler | Note count, idle time, periodic scan | Stop flag / feature off | Create or refresh distilled knowledge |
| Idle evaluation | 5-minute timer + idle threshold | Task cancellation | Check notes and run weekly decay review |
| Usage writer | Wake event or 5-second wait | Process shutdown | Batch access-log writes |
| Usage snapshots | 1-hour timer | Web UI shutdown | Preserve daily growth counts |
| Overview cache refresh | Revision mismatch or 60-second dynamic TTL | Worker completes / newer revision causes one more pass | Materialize page statistics without blocking reads |
| Semantic UI poll | Backfill/install/queue busy | Job finishes / unmount | Show embedding progress |
| Knowledge health poll | 15 seconds after previous request | Unmount | Refresh drift/watcher warnings |
| Overview UI poll | Snapshot is stale/refreshing | Snapshot becomes fresh | Swap cached values without blocking the page |
| Graph animation frame | Graph mounted and alpha/interaction active | Graph disabled, frozen, hidden or settled | Draw layout movement and interactions |
| Workload admission | Timer, event or request wants Knowledge work | Allowed immediately or deferred/retried | Estimate cost; check UI/agent activity, concurrent heavy work and CPU/RAM before starting |
| Workload resource monitor | High/very-high-cost workload admitted | Workload ends | Sample process CPU/RSS for history without sampling note contents |

## Knowledge workload coordination

The SQLite write budget remains the final per-base writer lock, but the new
workload controller handles the CPU, model, filesystem and UI contention that
happens before a write. Startup semantic, distillation and snapshot jobs are
staggered. Every run records `started`, `ok/error/cancelled`, duration, trigger,
PID/thread, estimate, reason and process resource snapshots in
`~/.myclaw/knowledge-workloads.db` and Doctor's activity log.

```mermaid
flowchart LR
    starts["Automatic or manual trigger"]
    starts --> estimate["Estimate duration / CPU / RAM / disk / network / model"]
    estimate --> gate{"UI idle? Agent idle? CPU/RAM OK? Heavy slot free?"}
    gate -- "defer" --> wait["Record reason and retry later"]
    gate -- "admit" --> lifecycle["Record started · run/cooperate with write budget"]
    lifecycle --> result["Record OK/error/cancelled + process CPU/RSS"]
    result --> medic["Medic recommendations and future estimates"]
```

## Runtime timing and reproducible workloads

Doctor's existing activity log now includes `performance` rows with monotonic
elapsed milliseconds for `kb.search` (including executor queue wait),
`agent.llm` (initial non-streaming request), `agent.tools` (including follow-up
reasoning), `swarm.worker.queue` and `swarm.worker`. Search and phase spans
also use the existing optional OpenTelemetry integration; streaming turns
have an `agent.stream_think` span. Existing `agent` activity rows retain
whole-turn timing. Phase rows contain names/status/duration, not prompts or
retrieved content. Search for the phase name in Doctor's Logs.

Prompt loading overlaps knowledge search in both `think` and `stream_think`.
Identical `read_file`, `read_knowledge` and `get_tool_documentation` calls
share work within a single parallel dispatch only. There is deliberately no
cross-user, cross-round or persistent content cache. Tool results stay in
request order; completed results survive a sibling's timeout, and progress
events are emitted on each completion.

Run from the repository root with the project's Python environment:

```powershell
python -m eval.runtime_benchmarks --notes 10000 --workers 8 --output runtime.json
python -m eval.runtime_benchmarks --notes 2000 --workers 8 --profile runtime.pstats
python -m pstats runtime.pstats
```

The harness owns a temporary HOME in a child process (including Windows
cleanup of retained cancellation leases), writes generated Markdown, builds
the actual SQLite/FTS index, changes 250 notes, searches, walks converging
graph paths and ingests local documentation. It also runs eight actual Agent
instances through `think`, four-tool batches, memory, audit/Medic recording,
and one `stream_think` request. The model and lookup tool are deterministic
fixtures with 20 ms / 10 ms delays. Embeddings are disabled by a benchmark
fixture; no model download, live inference, web research or API is used.
The large KB and multi-agent cases are separate workloads: the swarm uses
its own conversation/knowledge scope, not the populated default KB.

### Local comparison, 2026-12-22

Windows, Python 3.11.16, SQLite 3.53.1; pristine HEAD compared with this change,
serial runs on the same machine. Values below are observed wall times, not
performance guarantees. Initial/incremental indexing have one sample each;
sync/graph/chat medians have three; FTS has twenty. Cold chat startup is
included in its three runs.

| 10,000-note workload | Before | After |
|---|---:|---:|
| Initial incremental index | 59.09 s | 51.52 s |
| 250-note incremental update | 2.71 s | 2.51 s |
| Unchanged sync, median | 1.13 s | 1.12 s |
| FTS search, median / p95 | 10.72 / 12.79 ms | 10.31 / 12.39 ms |
| Converging graph paths, median | 51.92 ms | 8.29 ms |
| Graph entity-lookup batches per search | 1,093 | 16 |
| Eight-agent `think`, median | Stalled; stopped after 15 s | 724 ms |
| Single `stream_think`, total duration | 256 ms | 297 ms |

The swarm stall was connection-pool exhaustion: agents retained connections
to the same conversation database, leaving later agents waiting for a slot.
Per-agent histories fix that; the worker limit separately bounds fan-out.
Streaming's single sample did not improve, and no streaming latency gain is
claimed. FTS/unchanged-sync differences are small enough to treat as noise.

A separate final 2,000-note run measured actual local-file assimilation:
7,363 bytes of runtime documentation produced eight notes in 426 ms before /
425 ms after. Unchanged re-import medians were 42 / 38 ms. A synthetic
30-section document exercised the shared document writer too. Assimilation
therefore remains on its existing incremental/background implementation;
these measurements do not establish an initial-ingest speedup.

The cProfile run exercised both agent paths and 100 lookup executions over
25 turns. cProfile primarily accounts for work on the event-loop thread;
use the Doctor/OTel wall timings for awaited or threaded work. Profiles have
overhead and are not the source of the comparison table.

This pass does not add a vector service, change model routing/health policy,
rewrite distillation/aggregation, or alter frontend caching/list rendering.
WAL settings and the existing embedding workers are retained. Measure live
provider/embedding, mixed KB + swarm, and UI workloads on the deployment's
models and hardware before tuning those paths or introducing cross-agent
result caching with invalidation/isolation requirements.

