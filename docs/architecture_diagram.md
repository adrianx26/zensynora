# ZenSynora Architecture — Visual Guide

> **Release information:** [documentation index](README.md) · **Last updated:** 2026-12-27
> Modular maintenance progress, safe optional update decisions (§9),
> approved Doctor GitHub reinstall (§10), job insights and reviewed reports
> (§13), and verified backup/restore recovery (§20).
> Earlier feature-introduction versions are kept as history. Source package
> names are provided so you can jump from each flow to its implementation.
> Text-oriented companion: [ARCHITECTURE.md](ARCHITECTURE.md).

**Contents**

1. [System context](#1-system-context)
2. [Component map](#2-component-map)
3. [A chat message, end to end](#3-a-chat-message-end-to-end)
4. [Provider selection, rotation and fallback](#4-provider-selection-rotation-and-fallback)
5. [Tool execution](#5-tool-execution)
6. [Swarms](#6-swarms)
7. [Settings from the Web UI](#7-settings-from-the-web-ui)
8. [Where data lives](#8-where-data-lives)
9. [Safe updates](#9-safe-updates)
10. [Doctor and medic](#10-doctor-and-medic)
11. [Install layout on disk](#11-install-layout-on-disk)
12. [Chat channels and agent-to-agent talk](#12-chat-channels-and-agent-to-agent-talk)
13. [Jobs](#13-jobs)
14. [Self-update proposals](#14-self-update-proposals)
15. [Telegram bot](#15-telegram-bot)
16. [Providers, keys and agents](#16-providers-keys-and-agents)
17. [Knowledge page](#17-knowledge-page-web-ui)
18. [Context length per agent](#18-context-length-per-agent)
19. [Knowledge tuning, decay and re-ranking](#19-knowledge-tuning-decay-and-re-ranking)
20. [Backup and restore maintenance](#20-backup-and-restore-maintenance)
21. [Reliability and delivery](#21-reliability-and-delivery)

---

## 1. System context

Who talks to ZenSynora, and what ZenSynora talks to.

```mermaid
flowchart LR
    user(["You"])
    subgraph entry["Entry points"]
        webui["Web UI<br/>browser · port 8000"]
        cli["Terminal<br/>zensynora agent"]
        tg["Telegram bot<br/>inside zensynora webui<br/>or zensynora gateway"]
        wa["WhatsApp Cloud"]
        mcpc["MCP clients<br/>zensynora mcp-server"]
    end
    core["ZenSynora core<br/>agents · tools · memory · knowledge"]
    subgraph llm["LLM providers"]
        local["Local: llama.cpp · Ollama · LM Studio · NVIDIA PAIR · FreeToken"]
        cloud["Cloud: OpenAI · Anthropic · Gemini · Groq · OpenRouter"]
    end
    subgraph ext["Outside services (optional)"]
        web["Web pages / search"]
        mcps["External MCP servers"]
        vt["VirusTotal"]
        gh["GitHub (updates, file recovery)"]
    end
    disk[("~/.myclaw<br/>config · databases · knowledge")]

    user --> webui & cli & tg & wa
    mcpc --> core
    webui & cli & tg & wa --> core
    core --> local & cloud
    core --> web & mcps & vt & gh
    core <--> disk
```

---

## 2. Component map

The main packages under `myclaw/`, grouped by layer. Arrows point from a
layer to the layer it uses.

```mermaid
flowchart TB
    subgraph L1["Interfaces"]
        direction LR
        cli2["cli.py<br/>click commands"]
        webapi["web/<br/>api · settings · models · chat · jobs · backup · medic · telegram · customize"]
        gw["gateway.py<br/>zensynora gateway: Telegram / WhatsApp / console"]
        channels["channels/<br/>telegram · whatsapp · discord"]
        mcpsrv["mcp/server.py<br/>tools over MCP (stdio)"]
        apisrv["api_server.py<br/>REST API library (/api/v1)"]
    end

    subgraph L2["Agents"]
        direction LR
        agent["agent.py<br/>Agent: think · stream_think"]
        customize["customize.py<br/>profiles per situation and agent"]
        internals["agent_internals/<br/>router · context_builder · tool_executor"]
        swarm["swarm/<br/>orchestrator · strategies"]
        registry["agents/registry.py<br/>agents.yaml profiles"]
        special["agents/<br/>medic · newtech · skill_adapter"]
        chatx["chat/<br/>channels · multi-agent turns"]
        jobsx["jobs/<br/>store · runner · evaluate · benchmark"]
    end

    subgraph L3["Capabilities"]
        direction LR
        tools["tools/<br/>shell · files · web · browser · kb · scheduler · swarm · toolbox"]
        provider["provider.py<br/>local + cloud providers · rotation"]
        events["events.py<br/>agent-to-agent activity"]
        resilience["resilience/ + offline.py<br/>circuit breaker · offline fallback"]
        prompts["prompts/ · structured_output/"]
        sandbox["sandbox.py · worker_pool.py · backends/"]
    end

    subgraph L4["State"]
        direction LR
        memory["memory.py<br/>conversation history (aiosqlite pool)"]
        knowledge["knowledge/<br/>notes · FTS5 · graph<br/>workloads.py admission + history"]
        cache["semantic_cache.py · caching/"]
        vector["vector/<br/>sqlite · qdrant · memory"]
        config["config.py<br/>pydantic · hot reload"]
        stats["cost_tracker.py · metering.py · audit_log.py"]
    end

    workload["Workload admission<br/>UI/agent idle · CPU/RAM · cost estimate<br/>lifecycle DB · Doctor/Medic"]
    workload -. "admit or defer heavy KB work" .-> knowledge
    webapi -. "coarse visible/hidden heartbeat" .-> workload

    subgraph L5["Operations"]
        direction LR
        doctor["doctor/<br/>health checks · integrity"]
        updater["updater/ (repo root)<br/>safe steps · optional decisions · structured progress"]
        selfupd["selfupdate.py<br/>agent proposals → updater"]
        backupx["backup.py + maintenance.py<br/>verified backup · restore · private progress"]
        obs["observability/ · metrics.py · logging_config.py"]
    end

    L1 --> L2 --> L3 --> L4
    L5 -.-> L1 & L2 & L3 & L4
```

---

## 3. A chat message, end to end

What happens inside one agent when it answers (Telegram and the terminal
follow the same path from `Agent` onwards; the Telegram steps before `Agent`
are in [§15](#15-telegram-bot)). Since 0.7.1 the Web UI reaches
`Agent.stream_think` through chat channels — see [§12](#12-chat-channels-and-agent-to-agent-talk);
the per-agent socket shown here still works for scripts.

```mermaid
sequenceDiagram
    autonumber
    actor U as You
    participant UI as Web UI (React)
    participant WS as web/api.py<br/>WebSocket /ws/chat/{agent}
    participant A as Agent.stream_think
    participant R as router + medic loop guard
    participant C as context_builder
    participant M as memory.py
    participant K as knowledge/
    participant P as provider.py
    participant T as tools/

    U->>UI: type a message
    UI->>WS: send text
    WS->>WS: quota + optional MFA check
    WS->>A: stream_think(text, user="webui")
    A->>R: start task timer, depth + loop limits
    A->>M: add(user message)
    A->>C: build context
    C->>M: get_history() (LRU+TTL cache · flushes buffered turns)
    C->>K: search notes for relevant knowledge (cached FTS5 sanitization)
    C-->>A: system prompt + history + knowledge
    A->>P: chat(messages, stream=True)
    P->>P: cached tool schemas (HIDDEN_TOOLS · TOOL_BUDGET)
    P-->>A: token stream (+ tool calls, collected at the end)
    A-->>WS: tokens
    opt no text and no tool calls (empty reply)
        A->>P: ask once more without streaming
        P-->>A: reply, or "model returned an empty answer" note
    end
    WS-->>UI: __STREAM_START__ … tokens … __STREAM_END__
    opt the model asked for tools
        A->>T: execute (parallel when independent)
        T-->>A: results
        A->>P: chat again with tool results
        P-->>A: final answer stream
        A-->>WS: tokens
    end
    A->>M: add(assistant reply)
    UI-->>U: rendered reply
```

---

## 4. Provider selection, rotation and fallback

How a request reaches a model, and what happens when that fails. Changed in
0.5.0: the agent never silently switches to another provider *unless you
asked for it* — 0.7.1 adds an explicit rotation list (Models page). Since
2026-11-01 every agent falls back (its own model, the default model, the
rotation list), ordered by measured health; no call waits longer than 170 s,
and a model that is gone for good is replaced in every agent
(`myclaw/model_health.py`).

```mermaid
flowchart TD
    start(["Agent needs a reply"]) --> rot{"Fallbacks? (own model,<br/>or rotation on)"}
    rot -- yes --> order["Candidates = own model + default + rotation list<br/>ordered by measured health and latency<br/>(own model first while it works)"]
    order --> tryc["provider.chat() with candidate<br/>90 s to start answering · 170 s per call"]
    tryc -- ok --> replied(["Stream reply<br/>(model shown on the message)"])
    tryc -- "error: rate limit, down, too slow,<br/>missing model, in-stream error" --> nextc{"more candidates?<br/>(context too long:<br/>bigger context first)"}
    nextc -- yes --> tryc
    nextc -- no --> fail(["Error shown in chat"])
    replied -. "own model gone for good<br/>(404 · 403 · refused for this app)" .-> replace["Replace it in every agent<br/>by the model that answered<br/>(background · model_changes.jsonl)"]
    rot -- no --> pick["Provider = agent's own, else agents.defaults.provider<br/>(built-in or one of your providers)"]
    pick --> init{"Provider can start?<br/>(SDK installed, API key set)"}
    init -- no --> err["ProviderUnavailableError<br/>clear message shown in chat"]
    init -- yes --> breaker{"Circuit breaker<br/>open?"}
    breaker -- closed --> llmcall["provider.chat()"]
    llmcall -- ok --> replied
    llmcall -- "server rejects tool list<br/>(llama.cpp without --jinja)" --> notools["Retry once without tools<br/>remember for next calls"]
    notools --> replied
    llmcall -- "connection error" --> offline{"intelligence.offline_mode?"}
    breaker -- open --> offline
    offline -- no --> fail
    offline -- yes --> fb["Try local providers in order<br/>Ollama → LM Studio → llama.cpp<br/>(skipping the one that just failed)"]
    fb -- ok --> replied
    fb -- none reachable --> fail
```

| Provider | Talks to | Python package |
|---|---|---|
| `llamacpp` | `llama-server` (OpenAI API, default `:8080/v1`) | `openai` |
| `ollama` | Ollama native API (`:11434/api/chat`) | — (httpx) |
| `lmstudio` | LM Studio (OpenAI API, `:1234/v1`) | `openai` |
| `nvpair` | NVIDIA PAIR — Personal AI Router (OpenAI API, `127.0.0.1:11434/v1`; routes to a free GPU at home) | `openai` |
| `freetoken` | FreeToken / FreeToken Desktop (OpenAI API, `127.0.0.1:1919/v1`) | `openai` |
| `openai`, `groq`, `openrouter` | OpenAI-compatible cloud APIs | `openai` |
| `anthropic` | Anthropic Messages API | `anthropic` (optional) |
| `gemini` | Google Gemini | `google-generativeai` (optional) |
| *your own* (`providers.custom`) | any OpenAI-compatible server, or another Ollama | `openai` / httpx |

---

## 5. Tool execution

```mermaid
flowchart LR
    llm["Model returns tool calls"] --> exec["agent_internals/tool_executor.py"]
    exec --> indep{"Independent<br/>of each other?"}
    indep -- yes --> par["Run in parallel"]
    indep -- no --> seq["Run in order"]
    par & seq --> hooks["pre/post hooks<br/>tools/core.py"]
    hooks --> kind{"Tool type"}
    kind -- shell --> allow["Allow-list + blocked commands<br/>tools/shell.py"]
    kind -- generated / imported tool --> review["Reviewed TOOLBOX source<br/>converted bodies start disabled"]
    review --> sb["tools/tool_sandbox.py → _tool_runner.py<br/>separate process · timeout<br/>Landlock on Linux · audit-hook limits elsewhere"]
    kind -- web / browser --> ssrf["URL safety checks<br/>tools/web.py · tools/browser.py"]
    kind -- other --> direct["Run function"]
    allow & sb & ssrf & direct --> audit["audit_log.py · metrics"]
    audit --> back["Results back to the model"]
```

The legacy `sandbox.py` runner is not the TOOLBOX boundary. It refuses untrusted
code by default; `trusted=True` opts into best-effort execution without OS
isolation. Backend execution is described in [Execution backends](backends_guide.md).

---

## 6. Swarms

A swarm splits one task across several agents (`swarm/orchestrator.py`).

```mermaid
flowchart LR
    task(["Task"]) --> orch["SwarmOrchestrator"]
    orch --> strat{"Strategy"}
    strat --> p["Parallel<br/>all agents at once"]
    strat --> s["Sequential<br/>each builds on the last"]
    strat --> h["Hierarchical<br/>coordinator delegates"]
    strat --> v["Voting<br/>agents vote on answers"]
    p & s & h & v --> agg["Aggregation<br/>synthesis · best · concatenate"]
    agg --> store[("swarm/storage.py<br/>SQLite")]
    agg --> result(["Result"])
```

---

## 7. Settings from the Web UI

Added in 0.5.0 (`web/settings_api.py`).

```mermaid
sequenceDiagram
    actor U as You
    participant S as Settings page
    participant API as /api/settings
    participant G as access guard
    participant F as ~/.myclaw/config.json
    participant R as agent registry

    U->>S: change model / keys / agents
    S->>API: PUT {changes, clear_secrets}
    API->>G: from localhost, or X-API-Key = admin key?
    G-->>API: allowed
    API->>API: validate against AppConfig schema<br/>(empty secret = keep stored value)
    API->>F: save (encrypted if a key exists)
    API->>R: rebuild agents, clear provider cache
    API-->>S: saved (+ which changes need a restart)
    Note over S,API: GET never returns secrets — only which ones are set
```

---

## 8. Where data lives

Everything personal is under `~/.myclaw`, shared by every installed version.

```mermaid
flowchart TB
    subgraph data["~/.myclaw"]
        direction TB
        cfgf["config.json · .config_key<br/>settings + API keys (mode 600)"]
        mem["memory_&lt;user&gt;.db<br/>conversation history"]
        kdb["knowledge/ + knowledge_&lt;user&gt;.db<br/>Markdown notes + FTS5 index"]
        tlb["tools/ · skills/ · plugins/ · hub/<br/>generated tools and installed skills"]
        misc["cost · metering · audit · swarm · state DBs"]
        med["medic/<br/>integrity baseline · file backups · task log · proposals/"]
        chatdb["chat.db · jobs.db<br/>channels + messages · jobs + runs (0.7.1)"]
        logs["logs/zensynora.log<br/>rotating JSON log (since 0.7.0)"]
        mig[".migrations.json<br/>applied data migrations"]
        progress["maintenance-progress.json<br/>latest backup/restore steps and events"]
    end
    app["ZenSynora (any version)"] <--> data
    upd["updater"] -- "backup before every update" --> data
    bkp["~/.myclaw-backups/<br/>your backups (manual / automatic)"] <-- "zensynora backup · Backups page" --> data
    doc["doctor / medic"] -- "reads + safe fixes" --> data
```

---

## 9. Safe updates

`zensynora update` (`updater/`, added in 0.6.0; program-folder backup and
data check added in 0.7.1). Version 0.8.5 records step and rollback outcomes.
In the default flow below, only the program-folder archive is optional;
user-data backup, verification and recovery remain enabled. The separate
CLI-only `--force --no-backup` override (protocol 6) skips both archives and
backup-based recovery; data changes cannot be undone without an external
backup. Failures attempt rollback of completed steps.

```mermaid
flowchart TD
    s1["1 Preflight<br/>Python, disk space, service state"] --> s2["2 Fetch<br/>GitHub, folder or archive"]
    s2 --> s3["3 Hand-off<br/>newer updater takes over"]
    s3 --> s4["4 Back up ~/.myclaw + .env"]
    s4 --> mode{"Program archive enabled?"}
    mode -- no --> skip["SKIPPED: program archive"]
    mode -- yes --> interactive{"Interactive mode?"}
    interactive -- no --> s5["5 Program archive<br/>full or code-only"]
    interactive -- yes --> decision{"WAITING: Continue / Skip / Abort"}
    decision -- Continue --> s5
    decision -- Skip --> skip
    decision -- Abort --> rb
    skip --> s6
    s5 --> s6["6 Carry over .env, data/"]
    s6 --> s7["7 Build side by side<br/>venv · packages · extras · Web UI"]
    s7 --> s8["8 Verify<br/>imports new code, loads YOUR config"]
    s8 --> s9["9 Stop service"]
    s9 --> s10["10 Data migrations"]
    s10 --> s11["11 Activate<br/>atomic symlink switch"]
    s11 --> s12["12 Settings, API keys, knowledge<br/>checked, restored if missing"]
    s12 --> s13["13 Start service, confirm up"]
    s13 --> s14(["14 Record, prune old releases"])

    s2 & s4 & s5 & s7 & s8 & s10 & s11 & s12 & s13 & s14 -. "failure" .-> rb["Attempt reverse rollback<br/>restore changed data and previous activation;<br/>verify program folder when archive exists"]
    rb --> outcomes{"Recovery outcome"}
    outcomes -- success --> restored["ROLLED-BACK"]
    outcomes -- failure --> attention["ROLLBACK-FAILED<br/>preserve backups and repair"]
    s1 & s4 & s5 & s7 & s8 & s10 & s11 & s12 & s13 & s14 -. events .-> log[("PROCESS events<br/>timestamps · durations · colored log")]
```

---

## 10. Doctor and medic

`zensynora doctor`, the Web UI **Doctor** page and the medic agent's tools
share one set of checks (`myclaw/doctor/`, rewritten in 0.7.0).

```mermaid
flowchart LR
    subgraph callers["Callers"]
        c1["zensynora doctor [--fix]"]
        c2["Web UI → Doctor"]
        c3["Medic tools<br/>check_system_health · get_health_report"]
        c4["Gateway startup scan"]
        c5["Agent error diagnosis"]
    end
    callers --> run["run_checks()"]
    subgraph checks["Checks (doctor/checks.py)"]
        e["environment<br/>Python · packages · provider SDKs · disk · RAM · CPU"]
        cf["configuration<br/>file valid · providers · API keys"]
        l["llm (network)<br/>server reachable · model exists"]
        d["data<br/>folders · SQLite quick_check · migrations"]
        sec["security<br/>file permissions · Web UI access"]
        i["install · runtime · integrity<br/>layout · Web UI build · Node.js · log errors · service · hashes"]
    end
    run --> checks --> rep["Report<br/>ok / warn / fail + how to fix"]
    rep -- "--fix" --> fx["Safe fixes<br/>folders · permissions · migrations"]
    c2 --> repair["Repair installation<br/>choose GitHub branch or tag"]
    repair --> confirm{"User confirms?"}
    confirm -- yes --> reinstall["Safe updater --force<br/>mandatory backups · preserve user data"]
    confirm -- no --> keep["No changes"]
    reinstall --> steps["Detailed step and rollback outcomes"]

    subgraph medicx["Other medic tools"]
        m1["scan_files · verify_file_integrity · recover_file"]
        m2["create_backup · list_backups"]
        m3["validate_modification · detect_errors_in_file · check_file_virustotal"]
        m4["record_task_execution · get_task_analytics"]
        m5["prevent_infinite_loop<br/>called by the router on every step"]
        m6["read_source_file · propose_code_change ·<br/>get_recent_problems · record_lesson (0.7.1, §14)"]
    end
```

When an agent turn fails (2026-10-18), errors from the model server are told
apart from real crashes; only the latter start the medic diagnosis.

```mermaid
flowchart LR
    err["exception in the agent turn"] --> kind{"is_provider_error?<br/>(llm_errors.py)"}
    kind -- "rate limit, no rotation" --> retry["wait 5 s, retry once<br/>same model + key"] --> ok(["answer"])
    retry -- "still failing" --> warn
    kind -- "rate limit · timeout · bad key ·<br/>unknown model" --> warn["one WARNING line<br/>+ readable reason in chat"]
    kind -- "anything else" --> crash["ERROR + traceback"] --> diag["medic diagnosis<br/>check_system_health · check_memory_usage ·<br/>get_health_report (from agents.medic_agent)"]
```

---

## 11. Install layout on disk

```mermaid
flowchart TB
    base["~/.local/share/zensynora/"]
    base --> src["source → releases/0.8.5-…<br/>(symlink: the active version)"]
    base --> rel["releases/"]
    rel --> r1["0.8.5-20261127T…<br/>code + venv/ + webui/dist"]
    rel --> r2["0.8.4-…<br/>kept for rollback"]
    base --> bk["backups/<br/>~/.myclaw snapshots + app-folder.tar.gz (mode 700)"]
    base --> stg["staging/<br/>temporary copies for approved proposals"]
    base --> lg["logs/update-*.log · webui-update-*.log<br/>private optional-decision folders"]
    base --> st["updater-state.json"]
    svc["systemd myclaw.service<br/>and source/venv/bin/activate"] -. "use the path through" .-> src
```

---

## 12. Chat channels and agent-to-agent talk

Added in 0.7.1 (`myclaw/chat/`, `myclaw/events.py`, `myclaw/web/chat_api.py`,
`webui/src/components/ChatView.tsx`).

```mermaid
sequenceDiagram
    autonumber
    actor U as You
    participant UI as Chat (React)
    participant WS as /ws/channels/{id}
    participant E as ChatEngine
    participant S as chat.db
    participant A1 as @default
    participant A2 as @writer
    participant EV as events.py

    U->>UI: "@default ask writer for a haiku"
    UI->>WS: {type: message}
    WS->>E: post()
    E->>S: save your message
    E->>E: who answers? @mentions, else reply mode<br/>(lead · everyone in turn · everyone at once)
    E->>A1: stream_think(group context + message)<br/>CURRENT_CHANNEL / CURRENT_AGENT set
    A1->>EV: delegation_start (default → writer)
    EV-->>WS: event → card in chat + Activity panel
    EV->>S: saved as an "event" message
    A1->>A2: delegate tool → think(task)
    A2-->>A1: haiku
    A1->>EV: delegation_end (+ result, ms)
    A1-->>E: answer tokens
    E-->>WS: stream_start · chunk… · stream_end (model, time)
    E->>S: save the answer
```

* Each `(channel, agent)` pair has its own conversation memory
  (`MEMORY_SCOPE`); the knowledge base is shared.
* Tool calls (`tool_start` / `tool_end`), swarm hand-offs and job runs travel
  the same way. Nothing is emitted when no channel is set, so the CLI,
  Telegram and tests are unaffected.

---

## 13. Jobs

Added in 0.7.1 (`myclaw/jobs/`, `myclaw/web/jobs_api.py`, Jobs page).

```mermaid
flowchart LR
    ui["Jobs page / API<br/>add · edit · pause · run now"] --> store[("jobs.db<br/>jobs + runs")]
    tick["runner loop<br/>(every few s, inside zensynora webui)"] -- "due jobs" --> run
    ui -- "Run now" --> run["run_job()<br/>agent.think(prompt)<br/>timeout · retries · clean memory"]
    run --> store
    run -- "post result" --> chan["channel (optional)"]
    run -- "auto-evaluate" --> judge["main model scores 0-10<br/>against success criteria"]
    ui -- "Benchmark" --> bench["same prompt on up to 8 models<br/>time + score side by side"]
    bench --> store
    judge --> store
    tick -- "also" --> ab["automatic backups when due"]
    agent["agents (chat)<br/>job_create · job_update"] --> store
    agent -- "job_run" --> run
    store -- "job_list · job_status" --> agent
    run -- "result in the channel<br/>the job was made in" --> chan
    store -- "opt-in prior runs context" --> context["Scrubbed previous-run evidence"]
    context --> run
    run -- "opt-in insight notes" --> notes[("Stable Job insights note")]
    run -- "opt-in profile proposals" --> review["User reviews profile proposal"]
    run --> actions["Medic action review<br/>timestamps · outcomes · duration"]
    actions --> draft["User exports privacy-filtered bug-report draft"]
    draft --> github["User reviews and pastes into GitHub issue form"]
```

Since 2026-10-21 agents use the Jobs page through tools (`myclaw/tools/jobs.py`);
`schedule` / `nlp_schedule` also create jobs there when the Web UI runs.

---

## 14. Self-update proposals

Added in 0.7.1 (`myclaw/selfupdate.py`, `myclaw/web/medic_api.py`, Doctor page,
`zensynora medic`). Agents never write to the program folder.

```mermaid
flowchart TD
    probs["get_recent_problems<br/>log errors · failed / low-score jobs"] --> agent["Agent (medic self-review job,<br/>or any agent you ask in chat)"]
    agent -- read_source_file --> code[("installed code, read-only")]
    agent -- propose_code_change --> check{"inside program folder? no venv/.git/.env?<br/>Python compiles? size ok?"}
    check -- no --> back["refused · reason returned to the agent"]
    check -- yes --> prop["proposal + diff<br/>~/.myclaw/medic/proposals/"]
    prop --> you{"You review<br/>Doctor → Change proposals"}
    you -- reject --> rj["rejected"]
    you -- approve --> stale{"code unchanged<br/>since the proposal?"}
    stale -- no --> outd["failed: ask for a new proposal"]
    stale -- yes --> stage["staging/ = copy of current release + change"]
    stage --> upd["update.sh update --from-dir staging --force<br/>(all steps of §9)"]
    upd -- ok --> ok["new release active · restart to use it ·<br/>zensynora update rollback undoes it"]
    upd -- failure --> rb["attempt rollback · show recovery outcomes"]
    agent -- record_lesson --> kb[("knowledge note<br/>medic-lessons")]
    kb -. "found by later searches" .-> agent
```

---

## 15. Telegram bot

`myclaw/channels/telegram.py`, started by `myclaw/web/telegram_api.py` (inside
`zensynora webui`) or by `myclaw/gateway.py` (`zensynora gateway`). User guide:
[telegram_guide.md](telegram_guide.md).

**Where the bot runs.** With `channels.telegram.enabled` and
`channels.telegram.run_in_webui` (default on) the Web UI process starts the
bot. `zensynora gateway` runs it without the Web UI. Telegram lets only one
copy of a bot receive messages: a second copy gets "conflict" and the Web UI
stops its own.

```mermaid
flowchart LR
    tgapp(["Telegram app<br/>you, on your phone"]) <--> tgsrv["Telegram servers"]
    subgraph webproc["zensynora webui · one process"]
        tapi["web/telegram_api.py<br/>status · test · restart"]
        tch1["TelegramChannel"]
        reg1["agent registry<br/>same agents as the Web UI"]
        tapi --> tch1 --> reg1
    end
    subgraph gwproc["zensynora gateway · alternative"]
        tch2["TelegramChannel"]
        reg2["agent registry"]
        tch2 --> reg2
    end
    tch1 -- "polling" --> tgsrv
    tch2 -. "polling, only if the Web UI copy is off" .-> tgsrv
    reg1 & reg2 --> kb[("main knowledge base<br/>shared with the Web UI")]
    reg1 & reg2 --> mem[("conversation memory<br/>one per Telegram user")]
    settings["Settings → Channels<br/>Test bot · Restart bot"] --> tapi
```

**One message, end to end.**

```mermaid
sequenceDiagram
    autonumber
    actor U as You in Telegram
    participant T as Telegram servers
    participant C as TelegramChannel
    participant Q as Queue
    participant W as Worker
    participant A as Agent
    U->>T: "@writer a haiku about rain"
    T->>C: update via polling
    C->>C: allowFrom check: numeric id or @username
    alt not allowed
        C-->>C: log the user id once and ignore
    else allowed
        C->>Q: put the message
        Q->>W: next message of this chat
        Note over Q,W: several workers, so several chats in parallel,<br/>one message at a time per chat
        W->>T: typing… while the agent works
        W->>W: @agent routing: remove @YourBot,<br/>match @writer ignoring case, else the answering agent<br/>(Customize → Telegram, else the default agent)
        W->>A: think(text) with this user's memory<br/>(answering agent with a team: it leads the team)
        A-->>W: answer, or a short plain error
        W->>W: split into messages of at most 4096 characters
        W->>T: send each part, as plain text if Markdown fails
        T-->>U: answer
    end
```

* `/start`, `/help` and `/whoami` answer everyone; all other commands need an
  allowed user.
* Documents, photos, voice, audio and video are downloaded into the agent
  workspace (`inbox/telegram/<date>/<name>`); the agent's message says where
  the file is, with the start of a document's text (quoted as file content).
  `channels.telegram.files_to_knowledge` also adds documents and photos to the
  knowledge base (2026-10-31).
* Agents created later (`create_agent`, Settings) are found without a restart.
* Answers from a named agent start with `@Name: `.
* Polling is the default; `zensynora gateway --webhook-url … --port 8443`
  switches the gateway copy to webhook mode (path `/webhook`). The Web UI copy
  always polls. `ZENSYNORA_TELEGRAM_API_URL` points either copy at a
  self-hosted Bot API server.

---

*Diagrams are Mermaid; GitHub renders them directly. Standalone dark-theme
pages are generated into [`diagrams/`](https://github.com/adrianx26/zensynora/tree/main/diagrams) with
`python diagrams/generate.py`.*

## 16. Providers, keys and agents

As of 0.8.5 a provider can hold several named API keys
(`providers.<name>.keys`; the plain `api_key` is the *Default key*). Each agent,
the default model and every rotation entry pick a provider, a key and a model.
With `providers.<name>.rotate_keys` on, a rate-limited or exhausted key makes
the agent try the same model with the provider's other keys before the next
model. Cooldowns are kept per provider, model and key.

```mermaid
flowchart LR
    agent["Agent<br/>provider · key · model"] --> pick{"key id"}
    pick -- "empty" --> defkey["Default key<br/>providers.X.api_key"]
    pick -- "work" --> named["Named key<br/>providers.X.keys[work]"]
    pick -- "unknown" --> warn["warning in the log<br/>uses the Default key"] --> defkey
    defkey & named --> client["provider client<br/>cached per provider + key"]
    client --> llm(["model server"])
    llm -- "429 · quota · 401" --> rot{"rotate_keys on?"}
    rot -- "yes" --> other["same model,<br/>next key of the provider"] --> client
    rot -- "no" --> next["next model in the rotation list"]
```

## 17. Knowledge page (Web UI)

The Knowledge page reads the Markdown notes directly (they are the source of
truth); the SQLite index is used for full-text search and is updated after
every edit. A relation whose target note does not exist becomes a "missing"
node.

```mermaid
flowchart LR
    ui["Knowledge page<br/>graph · notes · tags · panel"] -- "GET graph / note" --> api["knowledge_api.py"]
    ui -- "POST / PUT note" --> api
    ui -- "DELETE note" --> api
    api -- "parse every *.md" --> md[("~/.myclaw/knowledge/&lt;base&gt;/*.md")]
    api -- "nodes · edges · tags · categories" --> ui
    api -- "write file, then re-index" --> md
    api --> db[("knowledge_&lt;base&gt;.db<br/>FTS index")]
    api -- "move, not delete" --> trash[("&lt;base&gt;/.trash")]
    agents["agents<br/>write_to_knowledge …"] --> md
```

The model test on Settings → Agents uses `POST /api/models/test` (one short
real request) and colours the round-trip time: green < 1.5 s, amber < 5 s,
red above or failed.

## 18. Context length per agent

```mermaid
flowchart LR
    ui["Settings → Agents<br/>slider + number box"] -- "prompt · skills · provider · model<br/>(after each edit)" --> est["POST /api/agents/context-estimate"]
    est --> parts["estimate_context()<br/>prompt + skills + team + tool schemas<br/>→ min · recommended"]
    est --> mx["model_context_max()<br/>Ollama /api/show · LM Studio · llama.cpp /props ·<br/>/models lists · Gemini · Anthropic · model library"]
    parts & mx --> ui
    ui -- "save: context_length" --> cfg[("config.json<br/>agents.*.context_length")]
    cfg --> turn["agent turn"]
    turn --> fit["fit_messages()<br/>drop oldest messages to fit"]
    turn --> var["CONTEXT_LENGTH contextvar"] --> oll["Ollama: options.num_ctx"]
```

`myclaw/context_budget.py` holds all of it; token counts are estimated at
about 3.8 characters per token.


## 19. Knowledge tuning, decay and re-ranking

Who may change a ranking value, and where the values act on a search
(2026-11-11). Details: [Knowledge base guide → Tuning](knowledge_base_guide.md#tuning-thresholds-decay-models-relevance-link-strength).

The maintenance flow is documented separately in [§20](#20-backup-and-restore-maintenance).

```mermaid
flowchart TD
    user["You<br/>Knowledge → Tune"] -- "any value inside its limits" --> setv["tuning.set_values()"]
    ai["AI suggest · weekly decay review<br/>agent tool kb_tuning_set"] -- "value + reason" --> setv
    setv -- "you, or mode safe and inside the safe range" --> cfg[("config.json<br/>knowledge.* · semantic_cache.*")]
    setv -- "otherwise" --> prop["proposal<br/>Approve / Reject"]
    prop -- "Approve" --> cfg
    setv --> hist[("knowledge-tuning.json<br/>history · undo · proposals")]
    cfg --> sem["semantic.py<br/>fusion weights · similarity floor · chunking · model"]
    cfg --> dec["decay.py<br/>half-life · floor · per tag / category"]
    cfg --> cache["semantic_cache<br/>similarity threshold"]
    q["search (agent context, tools, Web UI)"] --> sem
    sem -- "ordered notes" --> rr["relevance.rerank()"]
    dec --> rr
    fb[("kb_feedback<br/>your 👍 / 👎 per query")] --> rr
    use[("usage log<br/>last use · notes used together")] --> dec
    use --> rel["relations.py<br/>strengthen from use"]
    rel -- "- uses [[Note]] (x3)" --> md[("notes *.md")]
    rr --> out["results<br/>identical to before when decay is off and the query has no marks"]
```

---

## 20. Backup and restore maintenance

`myclaw/backup.py` keeps the lifecycle and database guards in place.
`myclaw/maintenance.py` records the latest Web UI operation privately;
`updater/progress.py` supplies shared, context-local events. Select optional
parts before starting; settings are always included in a backup, and linked
lifecycle parts must be restored together.

```mermaid
flowchart TD
    user["Backups page or CLI<br/>select optional parts before starting"] --> operation{"Backup or restore?"}
    operation -- Backup --> guard["Check active work and pending lifecycle operations"]
    guard --> copy["Snapshot selected parts<br/>SQLite online backup"]
    copy --> manifest["Manifest, SHA-256 and private compression"]
    manifest --> verify["Verify archived file checksums"]
    verify --> publish["Publish only the verified archive"]
    operation -- Restore --> inspect["Verify archive and selected-part dependencies"]
    inspect --> paths["Reject symlinks / Windows junctions<br/>in restore destinations"]
    paths --> safety["Mandatory verified safety backup"]
    safety --> journal["Record recovery journal"]
    journal --> staging["Extract selected files into staging"]
    staging --> preserve["Keep overwritten notes in trash"]
    preserve --> replace["Restore selected files; reset SQLite side files"]
    replace --> reload["Reload configuration; clear journal"]
    replace & reload -. failure .-> recover["Keep recovery marker<br/>restore named safety backup"]
    copy & manifest & verify & publish & inspect & safety & journal & replace & reload -. events .-> events["Shared progress events<br/>steps · counts · timestamps · durations"]
    events -- CLI --> terminal["Colored terminal output"]
    events -- Web UI --> progress[("maintenance-progress.json<br/>private latest operation")]
    progress --> ui["ProcessProgress<br/>OK / FAILED / SKIPPED / RUNNING"]
```

A failed progress write is reported separately from the operation result.
It must not undo a successful restore or skip the post-restore reload hook.
Interrupted recovery remains blocked until its named safety archive is
restored. Full details: [Updating](UPDATING.md) and
[Backups guide](webui_guide.md#backups-settings-api-keys-knowledge).

---

## 21. Reliability and delivery

These flows describe current source behavior, including changes awaiting the
next release. They do not relabel earlier feature-introduction versions.

### Semantic responses stay in the same context

```mermaid
flowchart TD
    request["Messages + model"] --> exact["Hash the complete request"]
    exact --> hit{"Exact cache hit?"}
    hit -- yes --> response["Return cached response"]
    hit -- no --> context["Fingerprint model + messages<br/>blank only latest user content"]
    context --> candidates["Same model and context fingerprint<br/>legacy entries excluded from similarity"]
    candidates --> similarity{"Embedding similarity meets threshold?"}
    similarity -- yes --> response
    similarity -- no --> provider["Call provider"]
    provider --> save["Store complete hash + context fingerprint<br/>embedding + response"]
    save --> disk[("Persistent semantic cache")]
```

Similarity does not reuse a response from another system prompt, conversation
history or tool result. Legacy persisted entries without a fingerprint remain
available for exact matches only.

### Browser requests have an owner

```mermaid
sequenceDiagram
    participant V as Mounted chat view
    participant H as History API
    participant W as Channel WebSocket
    V->>H: Fetch snapshot with owned AbortController
    W-->>V: Live messages, edits, deletions and stream events
    V->>V: Apply live event and buffer it
    alt Same channel and current request
        H-->>V: History snapshot
        V->>V: Replay buffered events over snapshot
        V->>V: Preserve already displayed streaming text
    else Channel changed, disconnected or unmounted
        V->>H: Abort obsolete request
        V->>V: Ignore late snapshot
    end
```

Major views are lazy-loaded. Their error boundary keeps a visible fallback and
reports crashes to Doctor. Costs uses the authenticated shared API helper:

```mermaid
flowchart LR
    mounted["Mount / admin-key change"] --> fetch["Fetch summary + provider/model/timeline<br/>no overlapping refresh"]
    fetch --> result{"All requests succeeded?"}
    result -- yes --> replace["Replace displayed data"]
    result -- no --> retain["Display error<br/>retain last successful data"]
    replace & retain --> wait["Wait 60 seconds after settling"]
    wait --> fetch
    unmount["Unmount / key changed"] --> abort["Abort owned requests and timer"]
```

### Delivery verifies source and installed artifacts

```mermaid
flowchart TD
    change["Code / documentation change"] --> python["Isolated Python tests<br/>Linux 3.11/3.12 + Windows 3.11"]
    change --> static["Ruff + mypy"]
    change --> ui["npm test + lint + build<br/>Chromium chat/admin/update smoke"]
    change --> lock["uv.lock + matching hashed export"]
    lock --> install["Install hash-verified core dependencies"]
    install --> wheel["Build wheel containing myclaw + updater"]
    wheel --> smoke["Linux disposable release environments<br/>verify installed imports + migrations"]
    smoke --> recovery["Activate new release<br/>force failure and verify rollback"]
    change --> docs["Regenerate diagram pages + SVG<br/>build Markdown site"]
    python & static & ui & recovery & docs --> review["Review verified changes"]
    deploy["SSH deployment"] --> doctor["Remote doctor --offline --problems"]
    doctor -- passes --> cleanup["Clean staging"]
    cleanup -- passes --> success["Report deployment success"]
    doctor -- fails --> failure["Nonzero result<br/>preserve staging for investigation"]
    cleanup -- fails --> failure
```

Test isolation begins during collection, before application modules capture
home paths, and includes Windows `USERPROFILE`. Live integration tests require
`--run-integration`. Platform-specific skips are reported; a Windows run is not
evidence that Linux Landlock, live Docker/WSL or POSIX activation passed.
