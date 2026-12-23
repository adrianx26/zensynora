# Web UI Guide — chat, models, jobs, backups

> **Current release:** see the [documentation index](README.md). Hardware-aware
> Knowledge scheduling, detailed colored
> maintenance steps, safe optional decisions, approved Doctor GitHub reinstall,
> reviewed Medic investigation exports, and opt-in job insights.

Start the Web UI with `zensynora webui` and open <http://localhost:8000>
(`--host 127.0.0.1` keeps it on this computer only). This guide covers the
pages added in 0.7.1. Settings, Costs, Tools and Doctor are described in the
[documentation index](README.md) and the [Medic & Doctor guide](medic_agent_guide.md).

**Reverse proxies.** Outside the Vite development server, the UI sends API
and WebSocket requests to the page's same origin, including standard HTTP
and HTTPS ports. Proxy both `/api/` and `/ws/` to the Web UI backend, with
WebSocket upgrades enabled. Vite on port 5173 instead uses backend port 8000.

**Costs.** The Costs page refreshes every 60 seconds. If a refresh fails, it
shows the error while retaining the last successful results until a later
refresh succeeds.

**Loading and failures.** Major pages load on demand. A failed view displays an
accessible fallback and reports its crash to Doctor. Chat cancels obsolete
history requests and replays live messages, edits, deletions and stream updates
over the current snapshot; switching channels cannot apply an old response.

**Backup restore.** Restore destinations are checked for symbolic links and
Windows junctions before user data changes. Interrupted restores retain their
recovery marker and named safety archive; see [Updating](UPDATING.md).

![Chat with several agents](images/webui-chat.png)

## Chat: channels and several agents

| Where | What it is |
|---|---|
| **Channels** (`#general`, `＋` for more) | Group rooms. Pick the members when you create one; change them with ⚙ in the channel bar. |
| **Agents** (sidebar) | Click an agent for a private conversation (direct message) with it alone. |

**Managing channels** (v0.7.3): the **Channels** page (⚙ next to *Channels*
in the sidebar) creates channels with a name, a **topic** (the agents are told
it is the channel's purpose), members and reply mode, and renames, edits,
clears or deletes them. It shows message counts and last activity, and lists
the direct-message conversations too.

**Who answers.** In a channel, `@name` addresses an agent (type `@` for a
list; an agent that is not a member yet is added), `@all` asks every
member. Without a mention the channel's *reply mode* decides:

| Reply mode | Behaviour |
|---|---|
| Lead answers | The first member answers; others only when mentioned (default) |
| Everyone, in turn | Each member answers and sees the earlier answers — good for review chains |
| Everyone, at once | All members answer in parallel — fastest, independent opinions |

**Agent-to-agent talk.** When an agent hands work to another one (the
`delegate` tool or a swarm), uses a tool, or a job posts into the channel,
you see it in the conversation. Steps that follow each other are **grouped
into one line** — *⚙ 12 steps · 2.0 s — @Executor: browse ×5 · @default asked
@Executor* — and a click shows each step (*@default asked @writer*, *@writer
answered @default · 1.2 s*, every tool call) with its task and answer. The
**Activity** panel on the right lists every step for the channel. The menu at
the top of the chat switches between *Activity: grouped* (default), *every
step* (one line per step, as before) and *hidden*; the choice is remembered in
this browser.

**Change an agent's model from the chat** (2026-11-08). Next to the agent's
name (a direct chat) or on each member chip (a channel) a small chip shows
*provider · model* ▾. Click it to pick another provider and one of the models
it offers (↻ reloads the list, *Other…* takes a name the list does not show)
and **Save**: it is the same setting as Settings → Agents, checked the same
way, and the next message uses it. Changing the provider clears a key chosen
for the old one.

**Agents as a team** (v0.7.5). Every agent knows the other agents and what
they do, and hands work to them with `delegate` when another one fits better —
you see the hand-over as a card. An agent can also **create a new agent**
(`create_agent`) when a task needs a specialist nobody is; it appears in the
sidebar at once (✨ card in the channel) and can be changed or removed in
Settings → Agents. A task is handed over at most twice, so agents cannot pass
it back and forth forever. Switch creation off with
`agents.allow_agent_creation` (Settings → Features).

**Deleted agents.** When you rename an agent in Settings, its channels,
direct messages and jobs move to the new name. An agent you delete is removed
from its channels (the channel says so).

**Message actions.** Point at a message (on a phone: tap **…**) for a small
bar with the time (hover it for the full date) and these actions:

| Action | Your messages | Agent answers |
|---|---|---|
| **Copy** | Copies the text | Copies the text; each ``` code block also has its own **Copy code** button |
| **Edit** | Edit in place, **Save & send** (Enter; Esc cancels): everything after it in the channel is removed and the agents answer the edited message again (same rules, `@mentions` work) | Correct the text in place; nothing is run again |
| **Delete** | *Delete this message*, or *Delete this message and the answers to it* (up to your next message) | Deletes the answer (asks first) |
| **Regenerate** | — | The same agent writes this answer again, in the same place |

Edited messages show *(edited)*. Changes and deletions appear in every open
browser at once. While the agents are answering these actions wait: press ■
or let them finish. **↑** in the empty input edits your last message.
**⤓ MD** in the channel bar copies or downloads the conversation as
Markdown (`GET /api/channels/{id}/export.md`).

After an edit, delete or regenerate, each agent's memory of the channel is
rebuilt from the messages you see (your messages and its own answers), so it
never answers an edited question with the old one in mind. Details of earlier
tool calls are not kept in that memory.

**Good to know.**
* Under each answer: model, time and **⚡ tokens per second** (hover for the
  token count and the time to the first token; counts are estimates).
* Answers stream; ■ stops the agents. Messages you send meanwhile wait their turn.
* Enter sends, Shift+Enter starts a new line.
* Every agent keeps its own memory per channel; the knowledge base is shared.
* History lives in `~/.myclaw/chat.db` and is included in backups (*Conversations*).
* Switching channels or reconnecting cancels obsolete history requests;
  live messages received during a history refresh are kept.
* With two-factor authentication on, the chat asks for the code first.

**Tool steps per message.** An agent may call tools several times to answer
one message (search, then read, then write …). Settings → Features → *Tool
steps per chat message* (`agents.max_tool_rounds`, default 12, at least 1, no
upper limit) limits the rounds; the time limit per message
(`timeouts.task_seconds`) still applies. At the limit the agent answers with what it found so far and says
what is left — reply **continue** to let it go on. An agent that calls the
same tool with the same arguments and keeps getting the same result is
stopped earlier and says so ("I stopped: I kept repeating the same tool
call…") — more steps would not help there. To look at the tools
themselves, an agent can call `list_tools(details=True)` (all tools with
arguments and purpose) and `get_tool_documentation(name)`.

**How long an agent may work.** Settings → Features → *Timeouts & memory* →
*Longest an agent may work on one message (s)* (`timeouts.task_seconds`,
default 600, 60–7200; it was a fixed 300 s before 2026-10-23). After that the
task is stopped and logged as a timeout. Jobs use their own *Timeout* instead.

**What agents may run in the shell.** Commands from the allow-list (Settings
→ Security → *Shell commands the agent may run*) run in
`~/.myclaw/workspace`, without a shell. Since 2026-10-23 agents may chain
allowed commands with `|`, `&&`, `||` and `;` (e.g. `ps aux | grep zensynora`
once `ps` is allowed, `pwd && ls -la`), at most 8 per call. Refused: `$`,
backticks, `\`, `{ }`, `< >`, `( )`, background `&`, new lines, and
`find -delete` / `-exec`. `read_file` lists a folder when given one and says
what is there when a file is missing.

### An agent's own model is not silently replaced (2026-12-03)

A named agent with its own model (e.g. **Medic** on `phi4-mini`) used to fall
back to the default agent's model when its own model did not answer — and the
chat header then showed the default model, so the agent looked like it ignored
its setting.

Now the fallback is **opt-in**: Settings → Agents → *Let the default model
answer when an agent's own model fails* (`agents.fallback_to_default`, off by
default). With it off, a model that does not answer is reported as an error in
the chat, and the header keeps showing the model the agent is set to. The
rotation list (Settings → Model) still applies either way — that is an explicit
choice. When the fallback is on, the answer is labelled with the model that
really answered.

The chat header also follows a saved change at once: the model chip reads the
agent list, which is reloaded after every settings save.

### LLMs: one model folder, llama.cpp and Ollama (2026-12-03)

Settings → **LLMs** manages the local models in one place.

| Part | What it does |
|---|---|
| Model folder | `local_models.models_dir` (empty = `~/.myclaw/models`). Uploads and downloads land here, and llama.cpp runs the `.gguf` files in it. |
| Upload | Pick one or more files; each is written into the folder (largest file: `local_models.max_file_mb`, default 20 GB). |
| Download | Give a public URL (and optionally a file name); the file is fetched into the folder. |
| Delete | Removes a file from the folder. A model llama-server is running cannot be deleted until it is stopped. |
| llama.cpp | Shows the program (`local_models.llamacpp_binary`, else `llama-server` on PATH), the URL (`local_models.llamacpp_port`) and whether it runs. **▶ Run** starts `llama-server -m <file> --host 127.0.0.1 --port <port>` with `local_models.llamacpp_extra_args`; **Stop** ends only the process this page started; the last output lines are shown. |
| Ollama | Lists the models in the configured Ollama server, **Pull** downloads one by name, **Delete** removes one. Ollama keeps its own store, so its files are not in the shared folder. |
| Test | A real one-word chat request to llama.cpp or Ollama, with the reply and the time it took. |

The folder is the only place the page writes; every file name is reduced to
its base name, so nothing can land outside it. Nothing here runs a shell: the
llama-server process is started with an argument list.

#### Ollama startup

A fresh configuration selects Ollama and `phi4-mini` for the default agent.
Existing saved providers and models remain unchanged. When the default agent
uses a loopback Ollama endpoint, the Web UI, gateway and interactive agent
start Ollama if needed and warm the selected model in the background. A
running Ollama server is reused and is never restarted or stopped by
ZenSynora. Remote Ollama endpoints and Ollama cloud models are not started or
warmed automatically.

Install Ollama separately and pull the selected model first: use **Pull** in
Settings → LLMs, or run `ollama pull phi4-mini` (about 2.5 GB). ZenSynora does
not download it automatically. Startup errors, including a missing model,
appear in Settings → LLMs and the application logs. Pulling the selected model
from the page retries the warm-up. With Ollama `keep_alive` set to zero,
startup checks the model but does not warm it.

Settings → LLMs can disable automatic startup or allow GPU detection for an
Ollama server ZenSynora starts. CPU-only is the default; these settings take
effect at the next app start. An already-running server keeps its own CPU/GPU
configuration. Ollama started by ZenSynora remains available after the app
exits.

#### Windows: CPU-only local servers

From the repository folder, run:

```powershell
powershell -File scripts\install-local-llms.ps1
ollama pull phi4-mini
```

The installer checks official releases, updates Ollama using winget when
needed, and installs the latest **Windows x64 CPU** llama.cpp build in
`%LOCALAPPDATA%\Programs\llama.cpp`. Settings finds this program automatically
when no explicit path or PATH entry is set. Existing settings and models are
preserved; replaced installations are retained in a sibling backup folder.
Close llama.cpp before upgrading. `-SkipOllama` and `-SkipLlamaCpp` leave the
respective installation untouched. No model is downloaded automatically.
For a side-by-side update without stopping a running server, pass
`-InstallDir C:\path\to\another\llama.cpp` and select that folder's
`llama-server.exe` in Settings.

Ollama distributes one official package containing CPU and optional GPU
libraries, not a separate CPU-only installer. ZenSynora starts it in CPU mode
by default when needed. Alternatively, the `scripts\start-ollama-cpu.ps1`
launcher runs a CPU-only server until Ctrl+C. Neither approach changes GPU
settings for other applications. Close another Ollama server before using the
launcher; starting Ollama from its normal desktop app may enable GPU detection.

In Settings → LLMs, set Ollama's URL to `http://127.0.0.1:11434`, and llama.cpp's
URL to `http://127.0.0.1:8080/v1`. Upload/download a compatible GGUF, select it,
and press **Run**, then **Test**. `-c 4096 -t 8` is an example of llama.cpp
extra arguments; choose threads for your CPU. Ollama models still use their
own store and are managed with **Pull**.

**GPU is optional:** turn off **Start Ollama on CPU only** or use Ollama's
normal launcher when acceleration is wanted. For llama.cpp, install an official matching
CUDA, ROCm or Vulkan build separately and select its binary path in Settings;
its runtime/driver requirements depend on the build. This CPU installer does
not install accelerator toolkits, and re-running it replaces the managed
llama.cpp installation with a CPU build.

### Run agents as ROOT (2026-12-03)

Settings → Security → **Run agents as ROOT — full access to this computer**
(`security.agent_root_access`, off by default) removes the workspace boundary
for **every** agent:

| Without ROOT | With ROOT |
|---|---|
| `read_file` / `write_file` only inside `~/.myclaw/workspace` | any path the user account can read or write |
| `shell` runs only allow-listed commands, no shell, writes only in the workspace | any command through the platform shell (`cmd /c`, `/bin/sh -c`): interpreters, `rm`, `powershell`, pipes, redirection, any folder |
| local imports read only the home folder and the workspace | any file (hidden and secret files are still refused) |

The timeout, the rate limit and the audit log stay. The switch is read at call
time, so saving it applies to the next tool call without a restart, and the
Security tab shows a red warning while it is on. Only turn it on for a machine
you control: an agent can then change or delete anything your user account can.

## Models: switch, rotate, add providers

![Models page](images/webui-models.png)

* **Default model** — pick a provider and a model (the list comes from the
  server; ↻ refreshes) and click *Make default*. The previous default is
  remembered in the rotation list, so switching back is one click (★).
* **Rotation** — extra models used together with the default one:
  * *Fallback on errors*: the default answers; if it fails (rate limit,
    server down, model missing) the next model in the list answers.
  * *Round-robin*: requests are spread over all models.
  * *Rotate now* makes the next model the default.
  Agents with their own model use it first; when it fails they fall back to
  the default model and then the rotation list (since 2026-11-01). A model
  that was just refused, unknown or rate-limited is skipped for a while.
* **Model health** (2026-11-01) — calls, failures, average answer time and
  last error of every model since ZenSynora started. Fallbacks are tried best
  first by these numbers (an agent's own model stays first while it works).
  One model gets 90 s to start answering and a whole call at most 170 s, so
  no agent or job waits longer for a model. On *context too long*, models
  with a bigger known context are tried first.
* **Model gone for good** — when a model is unknown or refused for this app
  or account (404, 403, "only available on agentic harnesses"), it is
  replaced automatically, in every agent, the default and the rotation list,
  by the model that answered instead. Rate limits, timeouts and a server
  that is down only cause a fallback, never a replacement. Every replacement
  is listed under *Replacements* and in `~/.myclaw/model_changes.jsonl`
  (old and new model). **Replace in all agents…** does the same by hand.
* **Cannot work with their provider** — e.g. an OpenRouter name
  (`vendor/model`) on Gemini, or `gpt-4o` on OpenRouter (it needs
  `openai/gpt-4o`). Shown here, on Settings → Agents and by `zensynora doctor`.
* **Test / Test all** (v0.7.3) sends a tiny real request. A model can be
  listed and still refuse to work with ZenSynora (OpenRouter answers some
  free models with "only available on agentic harnesses"), need credits or not
  be loaded — test before you rely on it.
* **Your providers** — *Add provider* for any OpenAI-compatible server
  (local: vLLM, LocalAI, Jan, KoboldCpp, text-generation-webui; online:
  Mistral, Cerebras, Together, GitHub
  Models, Hugging Face, NVIDIA NIM, Gemini, xAI, Fireworks — several have free
  tiers) or another Ollama server. Presets fill the URL; add the key, *Test
  connection*, save. The built-in **DeepSeek** and **BytePlus ModelArk
  (DeepSeek)** providers live in *Settings → Providers*: each has named-key
  rotation, editable base URL and saved model names. The BytePlus list can be
  changed when your account uses endpoint IDs or a different region. The new
  provider then appears everywhere a provider can be chosen. Keys are stored
  in `~/.myclaw/config.json` and never sent back to the browser.
  Existing custom providers already named `deepseek` or `byteplus` keep
  working through a compatibility path until their key/URL is moved to the
  built-in provider card.

**Settings → Providers** separates Ollama Local from Ollama Cloud; configure
the cloud API key separately. Each provider card offers model selection and
saved model names. For LM Studio, test the connection to list available
models, or enter a model name. The Compatible LLM card accepts an
OpenAI-compatible endpoint, optional key and model settings; select whether
the endpoint is local. Saving these settings does not start a model server.

### Several keys for one provider

A provider can have more than one API key — for example two free OpenRouter
accounts, or a work and a personal key.

* **Add keys.** Settings → Providers shows a **Keys** list under each
  provider (for your own providers: Models → Your providers → **Keys**).
  *+ Add key*, give it a name and paste the key. The provider's normal API
  key is the **Default key**.
* **Per key:** *Test* checks the connection with that key and lists the
  models it can use; *Edit* renames it or replaces the secret (leave the key
  field empty to keep it); *Delete* removes it. Each key shows which agents
  use it; a key in use cannot be deleted — pick another key for those agents
  first.
* **Pick a key.** Settings → Agents: *Provider*, then *Key*, then *Model*
  (↻ lists the models of that provider and key). The Models page has the same
  *Key* picker for the default model and for rotation entries. *Default key*
  means the provider's normal key; an agent that has no provider of its own
  also uses the default agent's key.
* **Use the other keys when one is limited.** Turn on *When a key hits a rate
  limit or runs out of quota, try the other keys* (shown once a provider has
  two keys). On a rate limit, missing credits or a refused key, the same model
  is tried with the provider's other keys before the next model in the
  rotation. A key that just failed is skipped for a while (per provider, model
  and key). Off by default.
* If an agent's key was deleted (for example by editing the config file), the
  agent uses the default key; the log and the Doctor warn about it.

In `config.json`:

```json
"providers": {"openrouter": {
  "api_key": "sk-or-main",
  "keys": [{"id": "work", "label": "Work account", "api_key": "sk-or-work"}],
  "rotate_keys": true}},
"agents": {"named": [{"name": "Coder", "provider": "openrouter", "model": "…", "key": "work"}]}
```

Key ids use lower-case letters, digits, `-` and `_`; `default` is reserved.

**Choosing a model and testing its speed.** Settings → Agents has a
*Provider / Key / Model* row for the default agent and for every named agent.
The *Model* list holds the models that provider (with that key) offers; it is
loaded when the tab opens, ↻ reloads it and *Other — type a name…* takes a
model the list does not show. **⚡ Test** sends one short real request and
shows how long the answer took:

| Light | Round trip | Meaning |
|---|---|---|
| 🟢 Low | under 1.5 s | quick |
| 🟡 Medium | 1.5 – 5 s | usable, slower |
| 🔴 High / Failed | over 5 s, or no answer | slow, or not working (the reason is shown) |

The first request to a local model (Ollama, LM Studio, llama.cpp) also loads
it into memory — test a second time to see the normal speed.

![Agents tab with model list and latency test](images/webui-agents-latency.png)

**Context length per provider** (2026-11-08). Settings → Providers has a
*Context length (tokens)* for every provider (Models → your own providers
too; 0 = unknown). Every request to that provider is fitted to it — also when
the rotation moves a turn from one model to another, so each model gets what
it can take. The smallest of the agent's own context length, the provider's,
what the server reports (LM Studio: the loaded context) and what an "exceeds
the context" error said is used; Ollama gets the agent's or provider's number
as `num_ctx`.

**A model with a small context** (2026-11-08). When a model answers that the
request is longer than its context (for example LM Studio: *exceeds the
available context size (8192 tokens)*), ZenSynora remembers that size and asks
the same model again with a request that fits: the oldest messages are left
out and, if the tool list alone is too big (all tools are about 9,000 tokens),
the tools get short descriptions with the most useful first. LM Studio's
*loaded* context length is used, not the model's maximum. For the full tool
list, load the model with a larger context (16k or more).

**Context length.** How much text (in tokens) the agent's model works with
per turn. Each agent has a slider and a number box (type `16384` or `16k`);
*model default* leaves it to the model.

![Context length slider](images/webui-agent-context.png)

* **min** (amber mark) — what the agent needs at the very least: its system
  prompt, skills list and team list, the tool definitions sent with every
  request (about 7k tokens for ZenSynora's ~105 tools), one exchange and a
  short reply. Below it the bar is red: the agent forgets the conversation or
  fails.
* **rec.** (green mark) — the minimum plus knowledge-base results, the recent
  conversation (`agents.summarization_threshold` messages) and a longer
  reply.
* **The end of the bar** is the model's own maximum, asked from the provider
  (or the model library; "max unknown" if neither knows it).

The marks are recalculated (≈ 1 s) after you write, generate or change the
prompt, or change the skills or the model. Token counts are estimates
(±20 %). The setting takes effect on save: Ollama loads the model with this
`num_ctx` (Ollama's own default is usually 4k — less than ZenSynora needs);
for every provider the oldest messages are left out when a turn would not
fit.

**Writing agent prompts.** In Settings → Agents, give a new agent a name and a
short description and click **✨ Generate prompt**: the default model writes
a system prompt (role, how to work, tools to prefer, limits). Review it and
save. If the default model is refused or busy, the rotation models are tried
in turn (v0.7.4); the message under the button names the model that wrote it.

![Generate prompt](images/webui-generate-prompt.png)

## Jobs: scheduled and on-demand tasks

**Views** (2026-12-03): the Jobs page has four layouts — **Compact** (tiles),
**Table**, **List** (tabs: past, finished, scheduled, new) and **Board**.

The **Board** shows one column per category, each with its count:

| Column | What it holds | Dropping a job there |
|---|---|---|
| Scheduled jobs | enabled, not manual, with a next run | turns it on with a schedule (a manual job becomes daily at its time) |
| Need to run | due now, or never run, and not running | makes it due now (`schedule: once`, `run_at` = now) and unpauses it |
| Ran jobs | has a finished run | runs it now |
| All jobs | every job | a view only — nothing changes |

Drag a card onto another column to move the job; the change is saved on the
job itself, so the columns stay true after a reload. The tabs above the board
filter it to one column.

![Jobs page](images/webui-jobs.png)

A job is an instruction an agent carries out on a schedule or when you click
**Run**. Scheduled jobs run while `zensynora webui` is running. The page has a
compact tile view (the default), table view, and list view. In list view,
**Past jobs** have run before, **Finished jobs** last succeeded without an
unresolved recovery, **Scheduled jobs** are enabled non-manual jobs with a
next run, and **New jobs** have never run. Categories can overlap. Tiles use small
icon actions for **▶ Run**, **Pause/Resume**, **Edit**, **🗑 Delete** and
**✦ AI Ask**; deletion is refused while a run is active.

Jobs that 2 or more agents work on show a row of small agent avatars before
the agent name, in both views. The count includes the planned team, subtask
jobs, a Doctor plan waiting for approval, and every agent that has already run
the job or one of its steps. Hover over the avatars to see which agents are
planned and which already ran the job.
**✦ AI Ask** analyses the job, latest selected run, Medic workflow review and
bounded tool evidence, then recommends the best available agent for the task.
It can also propose prompt, timeout, retry or tool-step changes, but changes
nothing automatically. Click **Use @agent** to apply the suggested agent.
The model-side analysis is restricted to the configured local
knowledge-decision endpoint; if it is unavailable, deterministic routing
provides a fallback answer instead of sending job evidence to a cloud model.
Every completed job and every tool use is recorded and reviewed by Medic;
successful, failed and warning findings appear as proposal-only workflow
reviews on the Doctor page.

| Field | Meaning |
|---|---|
| Agent | Who does the work |
| Schedule | Manual, once, every N minutes, daily at HH:MM, weekly on chosen days |
| Post results in | A channel (the run and its result appear there as activity) or nowhere |
| Success criteria | What a good result looks like — used for scoring |
| Score every run | The default model scores each run 0–10 against the criteria |
| Retries / timeout | Retry failed runs; stop runs that take too long |
| Clean memory | Each run starts without the previous runs' conversation |
| Prior runs context | How many previous finished runs the agent sees as background (0–20; default 0 = none) |
| Insight notes / profile updates | Opt-in: save knowledge-base notes or propose profile updates |
| Let Doctor assign | Start unassigned and let Doctor propose an active agent, team or ordered subtasks |
| Doctor recovery | Opt-in investigation and safe retries, bounded by recovery attempts and total time |
| Automatic workflows | Explicit permission to apply team/subtask plans without a separate approval |

### Doctor-managed jobs

Enable **Settings → Features → Doctor manages new agent-created jobs**
(`medic.plan_jobs`). Agent-created jobs then start **unassigned**, even when
the caller names an agent. Doctor analyzes one queued job at a time while
the Web UI runs. A *Run now* request at creation waits for planning and,
when required, approval. Manual UI assignments retain their existing behavior;
individual UI jobs can opt in with **Let Doctor assign this job**.
Agent-created jobs have no default fixed capacity cap; an optional
`agents.max_created_jobs` setting can impose an explicit limit.

**Doctor: analyze / reassign** also works explicitly with automatic planning
off. Doctor uses the configured main/fallback models with a deadline and
deterministic active-agent routing when models are unavailable. Teams and
ordered subtasks require **Approve this workflow**, unless the job explicitly
permits automatic workflows. Tool recommendations never grant permissions.
Editing a waiting plan invalidates it; analyze again rather than approving
an outdated suggestion.

**AI Finish** asks the active Mindy and Medic agents to propose a workflow for
a job with success criteria. Review and approve it before it starts. The
approved tool and skill suggestions are passed to the executing agents as
context; they do not grant permissions or guarantee use.
Execution uses the job's retry, recovery-attempt and timeout settings. When
execution succeeds, both agents review the result and their recommendations
appear in the job details. A failed review or unavailable supervisor stops
for user attention rather than repeating potentially irreversible actions.
This is bounded assistance, not a guarantee of completion. Knowledge notes
and profile proposals use the job's existing opt-in settings; arbitrary job
outputs and transient status snapshots are not automatically saved as facts.
New tools, skills and agents are recommendations only.

Jobs, subtasks and runs have stable **audit UUIDs**. Existing job IDs and
integer run IDs remain valid. Expand a run to see its UUID, executing agent
and linked parent run; **Audit / subtasks** shows privacy-filtered changes.
Complete prior job snapshots remain in the local jobs database, and replaced
subtasks are retained as superseded revisions.
Deleting a parent preserves its subtasks and their history as paused
standalone jobs, with their previous parent link retained in the audit.

Enable **Doctor / Medic assisted recovery on failure**, or select
**Doctor / Medic: investigate & retry** on a failed run. Doctor diagnoses the
failure, adjusts safe execution limits, can select another active agent or
propose a revised workflow, and retries within the job's configured limits
(defaults: three recovery rounds, 1,800 seconds total). Success criteria are
checked before calling an assisted run successful. Credentials, code repairs,
prompt/criteria changes and risky workflow changes wait for review.
**Stop job / recovery** cancels execution or diagnosis; partial results and
the reason for stopping remain visible. This is bounded recovery, not a
guarantee of eventual success.
Unchanged completed steps are reused when resuming a failed workflow;
changed subtask prompts invalidate that reuse. A failed team-member retry
resumes its parent workflow. Repeating an already completed assisted recovery
returns the existing successful run instead of repeating actions.

With automatic Doctor planning enabled, jobs affected by fusion or agent
removal enter the same one-at-a-time queue instead of being blindly reassigned.
Inactive graveyard agents are always blocked, even in stale registries.

**Job insights** (v0.8.6): a run can teach the next one. *Prior runs context*
gives the agent a bounded, sanitised summary of its last finished runs (status,
output, score, Medic review — secrets and personal data are scrubbed before
anything reaches the prompt, and a run never sees itself). Job results feed
your **knowledge base** and **profile** only when you opt in per job
(*Save insight notes* / *Propose profile updates* in the editor). Insight
notes are kept as one durable *Job insights* note per job, updated in place
after each run. Their editable text and recent lessons now enter subsequent
job prompts as quoted evidence, independently of *Prior runs context*;
assisted retries can consume the diagnosed failure lesson. Optional model
distillation extracts a durable lesson, falling back to deterministic text.
Profile changes stay **proposals you review** on the Customize
page — your profile is never changed automatically. The
small **💡 insights** link on a compact tile asks AI Ask what the recent runs
taught us; the chip is highlighted while either insight option is on.

**When a run fails** (v0.7.5): click **🩺 Ask the medic** on the run. The
medic says what went wrong, explains it, and suggests changes to the job
(shown as *now → suggested*) and anything only you can do (start a model
server, add credits). **Apply fix & run again** changes the job and runs it;
**Ask the medic to fix the code** is offered when ZenSynora itself is at fault —
the medic reads the code and files a proposal you approve on the Doctor page.
Common failures are recognised even when no model answers. In the job's
settings, *When a run fails* can do this automatically (diagnose, or diagnose,
fix the job and run once more). **Tool steps** sets how many extra tool rounds
(search, read, retry…) the agent may use per run — raise it for research jobs.
A run that ends with "I stopped: I kept repeating the same tool call…" did
not run out of steps: check the tool and the prompt instead (2026-11-06).

**Agents make jobs too** (2026-10-21). Ask an agent in chat — *"check the
backups every morning at 7 and tell me here"*, *"remind me in 30 minutes"* —
and it creates the job with `job_create`; it shows up in this table with
*by agent:<name>*, and its results are posted in the channel where you asked.
Agents can also list jobs, start one (`job_run`), read how the last runs went
(`job_status`) and pause / resume jobs; only jobs they made can they change
further. Turn this off in Settings → Features → *Agents may create and change
jobs*. Repeating jobs made by agents run at most every 5 minutes.

**Monitor** in the table: running state, last and next run, success rate,
average score. **Runs** shows each run's output, model, duration and
evaluation (*Evaluate* scores a run on demand). **Benchmark** runs the same
job on up to 8 models at once and compares time and score — a quick way to
choose a model for a task. Templates: morning briefing, weekly knowledge
clean-up, medic self-review.

## Knowledge base

All agents share one knowledge base (notes in `~/.myclaw/knowledge/default`,
Markdown files you can also edit yourself — format, search syntax and CLI in
the [Knowledge base guide](knowledge_base_guide.md)). Before answering, an agent
searches it automatically; agents can also use these tools themselves:

| Tool | What it does |
|---|---|
| `search_knowledge` | Full-text search over titles, note text, tags and observations; `AND`/`OR`/`NOT`, `"phrases"`, `tag:name` |
| `read_knowledge` / `list_knowledge` | Read one note (text, facts, links, *Linked from*) / list the notes |
| `write_to_knowledge` | Save a note (title, text, tags, observations, relations) |
| `get_knowledge_context` / `get_related_knowledge` | Follow relations between notes (knowledge graph) |
| `list_knowledge_tags` / `sync_knowledge_base` | Tags; re-read files you edited by hand |
| `record_lesson` | The medic's lessons (note `medic-lessons`) |

With *Extract knowledge from conversations* on (Settings → Features →
`knowledge.extract_from_conversations`), useful facts from conversations and
tool results are saved by themselves. The separate *Watch note files* option
re-indexes notes edited by hand. Old `knowledge.auto_extract` configs still
work as a compatibility alias. The **knowledge-keeper** skill teaches an agent
when to save and how. Allowed
Telegram users use the same knowledge base as the Web UI (switch it off in
Settings → Channels to give each Telegram user their own); WhatsApp users each
keep their own knowledge base.

### Knowledge page: graph, notes, tags

![Knowledge graph](images/webui-knowledge-graph.png)

The **Knowledge** page (sidebar) shows the knowledge base visually. Every
note is shown (until 2026-11-06 only the first 2000):

* **Tune** (2026-11-11) — similarity thresholds (note search and answer
  cache), weights of word and meaning matches, chunking, the embedding model
  (bigger models too), temporal decay with **🤖 Let the AI decide**, a
  relevance test with 👍 / 👎 and **📏 Measure**, link strengths and AI link
  proposals, and who may change the values (you; the AI and agents propose or
  stay inside safe ranges). See the
  [Knowledge base guide](knowledge_base_guide.md#tuning-thresholds-decay-models-relevance-link-strength).
  **⧉ Duplicates** in the toolbar curates duplicate notes (Merge, Keep the
  other, Different notes, Merge all identical, Curate with AI).
* **Overview** (the page opens here) — the knowledge base at a glance: notes, facts, links, tags
  and groups of linked notes, each with this week's change; growth by
  **Days / Weeks / Months** (counted by each note's own date, so a re-index
  does not make everything look new); how often agents' knowledge searches
  found something (30 days) and how often the response cache answered
  (since the start); **embeddings** (notes ready for semantic search vs
  waiting, and the model); **tags** (how many, share of notes tagged, tags
  per note, tags used only once, the most used ones); **duplicates** (pairs
  of notes that look the same, by kind of evidence, with examples and
  **Review and merge…**, which opens *Find duplicates*); the largest groups (click to open the main note); groups
  that are new or grew this week; and **Needs attention or more data** —
  notes without links, facts or tags, links to notes that do not exist,
  open conflicts, two-note islands, notes no agent used in 30 days, notes
  not changed in 90 days — each with examples to click and what to do.
  The last summary is stored for the current browser session and the backend
  keeps a revisioned snapshot in the knowledge index. Opening the page shows
  the saved values immediately; if notes changed, one debounced background
  worker refreshes the snapshot while the old values remain usable. The status
  says when it was updated and whether a refresh is running. The initial
  request loads only summary values; growth, connected groups and attention
  details arrive as a second, idle-time section.
  **Show as table** lists the numbers; **⬇ Download as image** saves the
  whole panel as a PNG.
* **Graph** — the toolbar's **Graph on/off** button is remembered by the
  browser. Turning it off unmounts the canvas and stops graph layout/animation;
  opening the Graph tab will not load graph data until it is enabled again.
  *Show in graph* enables it automatically for the selected note. When on,
  its deterministic layout is calculated in a Web Worker and cached in the
  browser for the current knowledge revision, style and spacing. Large bases
  arrive in bounded graph pages instead of one unbounded transfer. The canvas
  redraws only while it needs animation or interaction, and pauses while the
  browser tab is hidden. When on,
  every note is a dot and every link (`- uses [[Other note]]`) a
  line. *Style* (2026-11-04, more in 2026-11-29): **neurons** (the default)
  draws every group of linked notes as its own radial burst. Its
  best-connected note sits in the centre (named, bigger dot), the notes it
  links to fan out around it, theirs further out, along thin curved branches
  with glowing dots. The groups sit apart, biggest in the middle, and the
  notes without links form one grey ring. The picture is the same every time
  and nothing moves: drag to pan, click a note to open it, hover to light up
  its links (links across branches or groups are faint until then).
  **clusters** packs each group as a tight blob in a tidy grid — easiest to
  scan when there are many small groups. **radial** puts every group on one
  big circle around an empty centre, so no group hides behind another.
  **classic** is the force layout where all notes push and pull each other
  (you can drag and pin notes). Bigger dots have more links and facts.
  *Spacing* (2026-11-29) sets how much room each note gets — **compact**,
  **normal**, **airy** or **wide** — and applies to every style: it changes
  the link length, the repulsion and the gap between notes, so a crowded
  graph can be spread out and a large one packed. *Colour*: **by group**
  (notes connected by links share a colour; grey = no links), by tag, or by
  number of links. Links are coloured by type (the legend under the graph
  lists the types — click one to show only those links), curved when two
  notes link both ways, and keep their width when you zoom; **Links: bold**
  draws them thicker. *Names* (auto / all that fit / only selected) — names
  never overlap. Unlinked notes sit on an outer ring, spaced so their names
  stay readable; when more than 40 % of the notes have no links they start
  hidden (*N unlinked notes hidden — show them*). **⛶ Full screen** shows the
  graph over the whole window (Esc closes it). Drag the background to pan,
  use the wheel to zoom, drag a note to pin it (double-click releases it),
  hover for a preview, click to open it. *Around selected* shows only the
  notes 1–3 links away; *link names*, *hide missing*, *hide unlinked*,
  *Fit*, *Freeze* and *Re-layout* change the view. A dashed dot is a note
  that is linked to but does not exist yet
  — click it and *Create this note*.
* **Notes** — all notes with tags, number of facts and links, and last
  change; click a column to sort.
* **Tags & types** — tag cloud, fact categories (`- [category] text`) and
  link types; click one to filter the graph and the list.
* **Usage** — which agent searched, read or wrote which notes and for what
  message or job (a filterable log), with numbers and charts: accesses per
  day and per agent, hit rate, latency, notes never used, searches that found
  nothing, growth and structure benchmarks ([details](knowledge_base_guide.md#usage-log-and-benchmarks)).
* **Side panel** — text, facts by category, *Links to* and *Linked from*
  (click to jump), **✎ Edit** (the Markdown file), **Move to trash** (moved
  to `.trash` in the same folder, not deleted).
* **Search** filters by full text; **+ New note** creates one; **↻
  Re-index** re-reads all files into the search index (after editing files by
  hand). **✨ Add tags & links** asks the default model to add tags, facts
  and links to notes that have none (10 per click; the note text is not
  changed) — useful for notes saved before 2026-10-23, which were stored as
  plain text. **🤖 AI resolve** proposes how to settle conflicts and
  duplicates (with a reason and how sure the model is); you tick what to
  apply ([details](knowledge_base_guide.md)). **✔ Evaluate** checks notes,
  links, tags and embeddings and marks them valid or invalid with a proposed
  fix (1 / 10 / 100 at a time, rules or AI, or at idle time). The picker at the top switches between the shared base and the
  separate bases of Telegram/WhatsApp users.
* **⇪ Import** and **🧠 Assimilation** (2026-11-29) open a floating panel in
  the bottom-right corner — not a modal, so the page stays usable while it is
  open. Each button opens its own tab: *Import* reads one web page, GitHub
  repository, folder or uploaded file; *Assimilation* runs deep research on a
  topic, question, URL or file (one per line for a batch). Pressing
  *Assimilate* starts a background job and closes the panel at once; the
  **Jobs** panel on the page then shows progress, the result (new/updated
  notes, the AI verdict and score) and, when a run did not succeed, the
  reason, with a **Stop** button for a running job. Closing the panel never
  cancels a run, and reopening it starts empty. See the
  [Knowledge base guide](knowledge_base_guide.md#assimilation-deep-research-that-adds-knowledge-2026-11-29).

**Responsive while maintenance runs.** The Web UI reports coarse visible/hidden
presence to the backend (an opaque tab token only, with no page text or note
content). Automatic Knowledge embeddings, distillation, usage snapshots,
overview refreshes and startup scans are staggered and wait for a short UI/agent
idle window. They also wait when CPU usage is high, free RAM is low or another
heavy Knowledge workload is active. User-initiated searches and saves remain
foreground work. Manual backfill, assimilation and maintenance jobs include a
duration/memory estimate, and the Knowledge health line shows the active
workload or explains why automatic work is waiting. Configure thresholds in
**Settings → Features → Adapt Knowledge work to hardware and Web UI activity**.

**MCP memory servers.** Any MCP server (a memo/notes server, a database, a
file system …) can be added in `~/.myclaw/config.json`:

```json
"mcp": {"servers": {"memo": {"command": "npx", "args": ["-y", "<memo-mcp-package>"]}}}
```

Its tools appear for all agents as `mcp_<server>_<tool>` when the Web UI (or
`zensynora agent`) starts. In the other direction, `zensynora mcp-server`
offers ZenSynora's tools — knowledge base included — to other MCP clients.

## Telegram bot (Settings → Channels)

*Settings → Channels* is about messaging apps — not the chat channels above.
With the Telegram bot switched on, `zensynora webui` runs the bot too, so you
can talk to your agents from your phone. No separate `zensynora gateway` is
needed. The bot restarts by itself when you save a change to a Telegram
setting. WhatsApp still runs in `zensynora gateway` — restart the gateway
after changing WhatsApp settings.

| Setting or button | What it does |
|---|---|
| **Telegram bot enabled** · **Telegram bot token** | Switch the bot on; paste the token from @BotFather |
| **Allowed Telegram users** | Your numeric user id — send `/whoami` to the bot to see it — or `@username`. Nobody else can use the bot. |
| **Run the bot inside the Web UI** | On (default). Turn off if you run the bot with `zensynora gateway` instead. |
| **Telegram uses the same knowledge base as the Web UI** | On (default): notes are shared; each Telegram user keeps their own conversation memory |
| **Who answers** (Customize → Telegram, 0.8.1) | The agent that answers a message without `@name`, and optionally the team it leads |
| **Add files sent on Telegram to the knowledge base** | Off (default). Files you send are always saved in the agent workspace (`inbox/telegram/…`) and shown to the agent; on: documents and photos also go into the knowledge base right away |
| **Test bot** | Checks the token with Telegram — the token you just typed, or else the saved one. Success: *Token works — bot @name (Name)*. |
| **Restart bot** | Starts the bot again. Not available when the bot is turned off, runs in `zensynora gateway`, or has no saved token. |
| **Send test message** | The running bot writes a short message to every numeric id in *Allowed Telegram users* — proves the whole path works. If it says the bot cannot write first, open the bot in Telegram and press **Start**. |

The **Telegram bot** panel shows the **Status**:

| Status | Meaning |
|---|---|
| Running as @name | All good |
| Starting… | Wait a few seconds |
| Stopped · Turned off | The bot is not running / *Telegram bot enabled* is off |
| No bot token yet | Paste the token from @BotFather and Save |
| Runs in zensynora gateway, not in the Web UI | *Run the bot inside the Web UI* is off |
| Another ZenSynora (zensynora gateway?) is already running this bot … | Conflict: Telegram allows only one copy. Stop the other one, or turn off *Run the bot inside the Web UI*. |
| Error: … | Read the message; click **Test bot** |

While nobody is allowed, the panel warns: *Nobody can use the bot yet: add your
user id to Allowed Telegram users below.* The sidebar health has a
**Telegram** row too (running @name / stopped / conflict / error). Set-up step by step, commands and
troubleshooting: [Telegram guide](telegram_guide.md).

## Skills: instructions agents load when needed

**Skills** in the sidebar. A skill is a Markdown file of instructions for one
kind of task — how to research the web and cite sources, how to write a
PowerShell script, how to review code.

* **Give a skill to an agent**: click the agent's chip under the skill
  (bright = has it). The same chips are in Settings → Agents.
* The agent's prompt lists its skills by name and description; when a task
  matches, it reads the full text with the `use_skill` tool. *Always include
  the full instructions* puts the whole text in the prompt instead — better
  for small local models that rarely call tools, but it costs tokens.
* **+ New skill** writes one; **Import…** adds a `SKILL.md` made elsewhere
  (the same format other agent tools use: a `name:` and `description:` header,
  then Markdown) or a ZenSynora export file (`.json`). Built-in skills are
  read-only: **Copy to change** makes your own version (deleting it brings the
  built-in one back).
* **Export** downloads one skill as `SKILL.md`; **Export skills** downloads all
  of yours as one file.
* Changing or deleting a skill keeps the previous version in
  `~/.myclaw/skills/.trash` — nothing is erased.

Your skills are files in `~/.myclaw/skills/<name>/SKILL.md` and are included
in backups (*Jobs, own tools, skills & rules*). `zensynora skills list` shows all
skills and which agents have them.

## Tools: your own tools, export and import

**Tools** in the sidebar. *Your tools* are the Python tools in
`~/.myclaw/TOOLBOX` — made by agents (`register_tool`) or by you. Below them is
the list of every tool agents can call.

* **+ New tool** / **Edit**: the code must define a function with the tool's
  name; its docstring is what agents read. A tool you write or edit is marked
  *yours*. Every own tool runs in a separate, locked-down process.
* **Turn off / on**, **Delete**: deleting moves the files to
  `TOOLBOX/.trash`; editing keeps the previous version there too.
* **Make skill**: many agent-made tools only return a fixed text
  (*instructions only*) — they work better as a skill. This makes a skill
  from the tool's description and README (the code is read, never run) and
  turns the tool off (it is kept).
* **Repair** appears when something is inconsistent: a registry entry whose
  file is gone, a tool file that is not registered (added turned off), a README
  without a tool, paths from another computer, old formats. Nothing is erased.
* **Export tools** / **Export all** / **Export** on one tool download a
  `zensynora-bundle` JSON file; **Import…** takes such a file, one `.py` tool or
  one `SKILL.md`. A name that already exists is skipped until you choose
  **Replace existing** (the current one goes to the trash). Imported code that
  fails the safety check comes in turned off with the reason; **I checked the
  code — trust it** turns it on (still in the locked-down process).

## Customize: how the agents work

**Customize** in the sidebar (🎛️, since 0.8.1). The **ZenSynora core** is what
every agent starts with; profiles set the
**communication style**, **response structure**, **behaviour** and the **tools
switched off**; they are added on top of ZenSynora's built-in prompt, before
your Rules. Each agent uses a profile per situation — **chat**, **jobs** and
**tasks from another agent** (built-in *Agent to agent*: clear, precise,
minimal). Tabs:

| Tab | What you do there |
|---|---|
| **ZenSynora core** | The key characteristics every agent starts with (the default agent too): identity, communication style, behaviour, knowledge base habits — edit, undo, reset, 🤖 review; the tools and safety part is shown, fixed |
| **Profiles** | Edit, create, undo, reset or delete (to `.trash`) profiles; tick tools to switch off; **🤖 Review and improve** (issues + suggested text, saved only when you press Save) and **Adapt** for a scenario (a draft profile) |
| **Who uses what** | The profile per situation for all agents, and per agent; whether agents may propose changes |
| **Telegram** | Who answers without `@name`: one agent, or a team whose **leader** answers and manages the members; `@Agent` still goes straight to that agent |
| **Proposals** | Changes agents propose (`propose_customization`) — *Now* and *Proposed* side by side, Approve / Reject |
| **Built-in features** | The switches of Settings → Features |

See the [Customize guide](customize_guide.md).

## Rules: what every agent must follow

**Rules** in the sidebar (the number = proposals waiting). Write rules every agent
follows (title, priority, which agents, text); agents can only propose new rules,
changes or deletions, shown at the top with a diff for you to approve or reject.
See the [Rules guide](rules_guide.md).

### Scripts and the admin API key

Changes through the protected routes (settings, rules, proposals, backups …)
need the header `X-ZenSynora-UI: 1`, which the Web UI sends. A script that uses
the admin API key from another computer must send it too
(`curl -H 'X-API-Key: …' -H 'X-ZenSynora-UI: 1' -X PUT …`). Requests from other
web sites are refused.

## Backups: settings, API keys, knowledge

![Backups page](images/webui-backups.png)

* **Back up now** — choose what to include: *Settings & API keys* (always;
  includes the config encryption key so the backup can be restored on a new
  machine), *Knowledge base*, *Conversations & chat channels*, *Jobs, own
  tools & skills*. Add a note if you like.
* **Automatic backups** — every N hours while the Web UI runs; keeps the
  last N automatic ones (manual backups are never deleted automatically).
  If a backup is blocked by agent work or an interrupted fusion, it retries
  while the Web UI is running; the cause is logged.
* **Restore** — choose which parts to restore (click the part chips);
  your current files are backed up first, so a restore can be undone.
  **Check** verifies every file against its checksum; ⬇ downloads;
  **Import…** adds a backup file made elsewhere.

**Detailed process log:** backup and restore show named stages, file counts,
timestamps, durations and text status labels. Green means **OK**, red means
**FAILED**, yellow means **SKIPPED / WAITING / ROLLBACK**, and blue means
**RUNNING**. The latest manual or automatic operation remains visible after
completion; its recent progress is stored privately in
`~/.myclaw/maintenance-progress.json`. Backup archives are checksum-verified
before publication.

Skip optional data parts using the chips **before** starting. Settings remain
required for a backup, and lifecycle-linked restore parts must be selected
together. Safety checks, archive verification and the before-restore safety
backup cannot be skipped. A failed restore retains its recovery journal and
names the safety backup to restore; overwritten knowledge notes are kept in
their notebook's `.trash`.

```mermaid
flowchart TD
    select["Select parts before starting"] --> action{"Backup or restore?"}
    action -- Backup --> safe["Check active work and lifecycle"]
    safe --> snapshot["Snapshot selected parts"]
    snapshot --> verify["Manifest, compress, verify checksums"]
    verify --> publish["Publish verified archive"]
    action -- Restore --> inspect["Verify archive and part dependencies"]
    inspect --> safety["Mandatory verified safety backup"]
    safety --> journal["Recovery journal"]
    journal --> extract["Extract selected files into staging"]
    extract --> trash["Preserve overwritten notes in trash"]
    trash --> replace["Restore selected files"]
    replace --> reload["Reload configuration and clear journal"]
    replace & trash & reload -. failure .-> recovery["Keep journal; restore named safety backup"]
    snapshot & verify & publish & inspect & safety & journal & replace & reload -. events .-> progress[("Private progress; colored steps and counts")]
```

Backups are `.tar.gz` files in `~/.myclaw-backups` (change it in Settings or
with `MYCLAW_BACKUP_DIR`). They contain your API keys — keep them private.
Backups wait until agent work is finished and interrupted fusions are recovered;
they do not bypass restore or lifecycle safety checks. If the error identifies
a pending fusion, recover the named operation via
`POST /api/evolve/fuse/resume` with `{"id": "OPERATION_ID"}`.

Execution leases created by older releases use process IDs alone. If a backup
still reports running work after a restart, a reused process ID can leave an
old lease ambiguous. First stop **all** ZenSynora instances and their workers,
including containers, CLI and gateway processes sharing the data directory.
Confirm no work is still running and no fusion or restore needs recovery.
Then move `~/.myclaw/agent-executions.sqlite` and any accompanying `-wal`,
`-shm` or `-journal` files together into a private, retained recovery folder
before restarting ZenSynora. Do not remove the graveyard, fusion or restore
records. The app creates a fresh lease database. New leases use process-held
locks so a terminated process is not mistaken for a reused PID.

The same works from a terminal:

```bash
zensynora backup create                 # parts chosen in Settings
zensynora backup create -p settings     # only settings + API keys
zensynora backup create --interactive  # asks which optional parts to include
zensynora backup list
zensynora backup restore NAME [-p knowledge]
zensynora backup restore NAME --interactive
```

Updates make their own backups automatically — see [UPDATING.md](UPDATING.md).

## Updates: check, update, roll back, restart

Open **Updates** in the sidebar (or click the version at the bottom).

| Part | What it does |
|---|---|
| Version | The version this server runs, the installed one and the latest on GitHub. **↻ Check for updates** asks GitHub again. |
| Update now | Runs the safe updater: backups of your data and the program folder, side-by-side install, checks, switch, automatic rollback on failure. Shows the step (*step 7 of 14 …*), a progress bar and the log. It keeps running if you close the page. |
| Roll back | Back to the previous installed version. |
| Branch or tag / Reinstall | Install a branch or tag instead of `main`; reinstall the same version to repair an install. |
| Restart ZenSynora | After an update or rollback the server still runs the old code. This restarts it with the installed version; the page reloads when it is back (a few seconds). The same button appears in the yellow banner on every page. |
| History | Recent updates and rollbacks, and the versions kept for rollback. |

**Program backup** selects full, code-only (the fast default) or skipped program-folder
archiving. The user-data backup remains mandatory. **Pause before optional
steps** pauses at the optional program backup for **Continue**, **Skip** or
**Abort and roll back**; reopen the page if it was closed while waiting.
Named steps and the colored event log show separate processing and rollback
outcomes. Required safety, verification, migration and recovery stages
cannot be skipped.

Works for standard installs (`~/.local/share/zensynora`); a git checkout
shows why it cannot update itself. Restart works when the server was started
with `zensynora webui`. Details: [UPDATING.md](UPDATING.md).

### Restart button (2026-12-01)

**🔄 Restart** at the bottom of the sidebar stops the server and starts it
again with the same interpreter and arguments — no update, no version change.
Use it after changing a setting that needs a reload, or when a background job
is stuck. The page reloads by itself when the server answers again (a few
seconds); if it does not come back within 90 s, the button says so and you can
start it from a terminal.

It works for any launch style (`zensynora webui`, a launcher script, a
service), unlike **Restart ZenSynora** on the Updates page, which switches to a
newly installed release and therefore needs a standard install started with
`zensynora webui`.

## Doctor: report, errors and download

The Doctor page has **Checks**, **Report**, **Logs** and **Repair installation**
tabs. **Checks** is the health check (the same as `zensynora doctor`).
**Repair installation** offers an explicitly approved GitHub reinstall of
application code through the safe updater, even at the same version. It keeps
your data and shows detailed progress; it cannot bypass backup failures.
Managed installations only (Docker repairs use image rebuilds).
**Report** shows:

* **🤖 AI health summary** (2026-11-04) — *Write the summary*: the default
  model reads the checks, errors, restarts, failed jobs and model health of
  the period and writes what is wrong and what to fix first, naming the page
  or setting. It changes nothing;
* **🤖 Explain** on every error group (and on every failing or warning check
  on the *Checks* tab): what it means, the likely cause, the steps, and how
  serious it is. The explanation is kept and shown again (*ask again* for a new
  one). **🔎 Investigate with an agent** starts a job (*Doctor: …* on the Jobs
  page). The agent checks the problem live (health report, recent problems,
  the code) and, if the code is at fault, files a change proposal for you to
  approve; it changes nothing itself. **Explain new errors automatically**
  (*Settings → Features*, `medic.auto_explain_errors`, off by default) writes
  the explanation of each new kind of ERROR / CRITICAL in the background, a
  few every 10 minutes; such groups show *🤖 explained*;
* the period (1, 2, 4, 8, 12 or 24 hours, 7 days) at the top; it applies to
  the whole page;
* **Health overview** — Overall status, errors + critical, failures, job
  runs, restarts and models failing; warnings / errors / critical over time
  (▲ marks a restart); job runs OK / failed over time; the checks; the
  **biggest problems** (click one to show it in the error list below); and,
  per model, the share of calls that failed (⚠ = failing now). **Show as
  table** and **⬇ Download as image** as on the Knowledge overview;
* summary cards — checks OK / warnings / failures, errors and warnings in the
  last 24 h, restarts (marked *crash loop* when the service keeps
  restarting), failed jobs;
* **Errors** — warnings and errors from the log, grouped (messages that
  differ only in numbers count as one). Filter by level and text; click a group to see its log lines and
  traceback, and **Copy** them. Three buttons (each with its count) narrow it
  down: **Failures** — errors, plus warnings about work that failed, timed out
  or crashed; **Failed jobs** — job runs that ended with an error, a timeout
  or were interrupted (click one for its error); **Restarts** — each start of
  ZenSynora with the time since the previous one (red = within 2 minutes;
  many in a short time is a crash loop);
* **Web UI crashes** (2026-11-28) — when a page crashes and the screen goes
  black, the browser reports it to the server log as an ERROR group
  *Web UI crashed on the … page: …*, with the browser stack in its log lines.
  This works from other computers without the admin key; identical crashes are
  reported once every 10 minutes (with a repeat count) and at most 20 reports
  are logged per 10 minutes. To leave the black screen, run
  `localStorage.setItem('zensynora_view', 'chat'); location.reload()` in the
  browser console, then look the crash up here;
* **View report** — the whole diagnostics report in the page;
* **Download** — **Markdown**, **JSON** or **ZIP** (report + the last log
  lines). Keys and tokens are never included, so the file is safe to attach
  to a bug report.

## Evolve: let the AI improve ZenSynora

The **Evolve** page (🧬 in the sidebar, 2026-11-03) has everything that lets
the AI improve ZenSynora. **Nothing in the program changes until you approve
it.** An approved change is installed like an update: a full backup, the new
version installed next to the current one, checks (and the test suite when
`medic.self_update.run_tests` is on), the switch, and automatic rollback if
anything fails. *Updates → Roll back* undoes it later.

1. **Ask the AI for a change.** Pick *what to do* (optimise: faster, simpler
   or more reliable with the same behaviour; change; add; move or rename;
   remove), *to what* (a module, a function, a script, code anywhere, or the
   LLM setup), *where* (a file such as `myclaw/knowledge/overview.py`, a
   function such as `myclaw/knowledge/overview.py:_fill`, or empty), the
   agent that does the work, and the **goal**: what should be different
   afterwards and how to tell. The request becomes a one-off job (*Evolve: …*
   on the Jobs page; up to 30 steps and 15 minutes). The agent gets precise
   instructions: read the code and its tests first, make the smallest change
   that reaches the goal, add or update tests, file it with
   `propose_code_change`, and finish with a report (what it found, the
   proposal, the risks, how to check it). If the goal is unclear or unsafe it
   explains why instead of proposing. For the *LLM setup* it does not change
   code; it recommends which model each agent should use and why.
   **🤖 Suggest improvements** (2026-11-04): the default model looks at
   recent problems, failing models and what was already proposed or
   requested, and lists up to 6 concrete requests. *Edit in the form* copies
   one into the form; *Start* runs it. Nothing starts by itself. *Where* has a
   picker: start typing and it lists the program files agents may change, and
   after a Python file, its functions and classes (`file:function`).
2. **Change proposals.** The same panel as on the Doctor page: the reason,
   the exact diff, *Approve & install* or *Reject*. Above it are the
   proposal settings (`medic.self_update.*`): agents may file proposals; run
   the test suite before switching; install documentation-only changes
   without asking. Below it, **Undo the last installed change** switches the
   whole program back to the previous version (the same as *Updates → Roll
   back*; data, settings and knowledge stay; not available on a development
   checkout).
3. **Models (LLMs).** Health of every model (calls, failures, answer time,
   last error). *Replace in all agents* opens the Models page;
   *Ask the AI to review the model setup* starts an LLM-setup request.
4. **Agents: levels, new agents and fusion.** **Create an agent with AI**:
   describe the agent you need; the default model writes the name,
   description and system prompt, and picks skills from the ones that exist.
   You edit the draft, then *Add* creates it at level 1 with the default
   model (change that in *Settings → Agents*). Every agent has a level from 1 to 9 (new
   agents start at 1; for now it is a label), changed here
   (`agents.named[].level`, `agents.defaults.level`). **Fuse two agents into
   one:** **🤖 Evaluate fusion candidates** first uses deterministic candidate
   scoring, then asks the configured local knowledge-decision model to choose
   the strongest pairs to assess. The page shows why the AI selected them and
   which evidence ids it used. Compatibility and fusion-success
   numbers are uncalibrated model estimates, not measured probabilities;
   progress summarizes available job history. Quality, performance and
   security findings are suggestions, not verified tests or scans. A local
   loopback provider and model can be configured under Settings → Features;
   if missing or unavailable, heuristic candidates still appear with an
   explicit fallback reason. The optional **Use my configured main / fallback
   models** checkbox authorizes sending sanitized candidate evidence to those
   providers when you click Evaluate; it is off by default. Then pick two named agents
   and *Draft the merged agent*. The default
   model writes a name, description and one system prompt that keeps the
   duties and rules of both; if the model is unavailable, both prompts are
   joined. You edit the draft and pick whose model (provider, key, context
   length) to keep. Skills are combined and the level is the lower of the
   two. *Replace A and B by …* saves it. Channels, direct messages and jobs
   of both move to the new agent (jobs instead enter individual Doctor
   reassignment when `medic.plan_jobs` is enabled), and the two originals go to the
   **Graveyard** (`~/.myclaw/agents-graveyard.json`), removed from the active
   configuration. Recovery snapshots retain their previous configuration;
   the graveyard overview does not expose it. The guarded revival action
   delegates to the Medic service; revived agents can be fused again. The
   default agent cannot be fused; Mindy and Medic, including their fusion
   lineages, cannot be fused with each other. If reference migration is
   interrupted, Evolve shows a pending operation with a *Resume recovery*
   button; review the reported state before retrying.

API: `GET /api/evolve/overview`, `PUT /api/evolve/agents/{name}/level`,
`POST /api/evolve/request`, `POST /api/evolve/fuse/preview`,
`POST /api/evolve/fuse`, `POST /api/evolve/fuse/evaluate`, `POST /api/evolve/fuse/resume`,
`POST /api/evolve/graveyard/revive`,
`GET /api/evolve/files?q=`, `GET /api/evolve/functions?path=`,
`POST /api/evolve/suggest`, `POST /api/evolve/agents/draft`,
`POST /api/evolve/agents`; proposals use
`/api/medic/proposals`.

## Doctor: Logs

**Doctor → Logs** (2026-11-05) shows two sources:

* **What the app did**, the activity log: one line for every agent answer, tool
  call, script (shell command), job run, model call, settings save (key
  names only, never values), update, backup and knowledge write. Each line
  has the time, what it was, the result (✓ ok, ✗ failed, ⏱ timed out,
  ↺ repeated call stopped), the agent, how long it took and a short detail.
  An answer that only says the model could not be reached counts as failed.
  It is kept in `~/.myclaw/logs/activity.jsonl` (10 MB, 5 older files), with
  secrets hidden.
* **App log**: the full program log (`zensynora.log`), filtered by level.

Choose the period: *Last 1 / 2 / 4 / 8 / 12 / 24* **hours** or **days**
(only as far back as the log files reach; the line under the filters says
how far). You can also filter by kind and result (or by level), and search.
**⬇ Export .log / .jsonl** downloads the filtered period. **🤖 Analyse with
AI** has the default model read what ran, what failed, what was slow, what
repeated and what the app log complains about. It writes a short summary
and 3–6 options, each with why, how much it matters and the steps. Each
option offers *🧬 Ask the AI for this change* (an Evolve request; the code
change waits for your approval), *🔎 Investigate with an agent* (a job), or
says which setting to change. Nothing starts until you click.

API: `GET /api/doctor/logs`, `GET /api/doctor/logs/export`,
`POST /api/doctor/logs/analyze`, `POST /api/doctor/logs/act`.

## Doctor: change proposals

![Change proposals](images/webui-proposals.png)

Below the health checks, **Change proposals** lists code changes that agents
proposed, with the reason and the exact diff. *Approve & install* installs
the change through the safe updater (backup, side-by-side build, checks,
automatic rollback); *Reject* drops it. **Run self-review** asks the medic to
look at recent errors and failed jobs and propose a fix; **What the medic
learned** lists the lessons it saved. Details:
[Medic & Doctor guide](medic_agent_guide.md#6-self-update-proposals).
