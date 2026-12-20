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

