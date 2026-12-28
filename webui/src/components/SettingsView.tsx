/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { api, ApiError, getAdminKey, setAdminKey, type ProbeResult, type ProviderKeysMap } from '../api';
import { KeySelect, ProviderKeysPanel } from './ProviderKeys';
import { LatencyTest, ModelPicker } from './ModelPicker';
import { ContextLength } from './ContextLength';
import { useAutoClear } from '../notice';
import LLMsView from './LLMsView';
import StartupView from './StartupView';

type Json = any;

interface SettingsResponse {
  config: Json;
  secrets_set: string[];
  secret_paths: string[];
  providers: string[];
  config_file: string;
  config_file_exists: boolean;
  security_warnings?: string[];
  model_warnings?: string[];
}

type Kind = 'text' | 'password' | 'number' | 'bool' | 'select' | 'list';

interface FieldDef {
  path: string;
  label: string;
  kind: Kind;
  help?: string;
  options?: string[];
  placeholder?: string;
  step?: string;
  min?: number;
  max?: number;
  nullable?: boolean;
}

const PROVIDER_LABELS: Record<string, string> = {
  ollama: 'Ollama Local (local)',
  ollama_cloud: 'Ollama Cloud',
  lmstudio: 'LM Studio (local)',
  llamacpp: 'llama.cpp server (local)',
  nvpair: 'NVIDIA PAIR — Personal AI Router (local)',
  freetoken: 'FreeToken / FreeToken Desktop (local)',
  bionic: 'Bionic / BionicGPT (local)',
  compatible: 'Compatible LLM (OpenAI-compatible)',
  openai: 'OpenAI',
  anthropic: 'Anthropic',
  gemini: 'Google Gemini',
  groq: 'Groq',
  openrouter: 'OpenRouter',
  deepseek: 'DeepSeek',
  byteplus: 'BytePlus ModelArk (DeepSeek)',
  copilot: 'GitHub Copilot',
  github: 'GitHub Models',
  kilo: 'Kilo',
  opencode: 'OpenCode',
};

const PROVIDER_API_KEY_LINKS: Record<string, { url: string; label: string }> = {
  ollama: { url: 'https://ollama.com/download', label: 'Website / docs' },
  ollama_cloud: { url: 'https://ollama.com/settings/keys', label: 'API keys' },
  lmstudio: { url: 'https://lmstudio.ai/docs/app/api', label: 'API docs' },
  llamacpp: { url: 'https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md', label: 'Server docs' },
  nvpair: { url: 'https://github.com/NVIDIA/Personal-AI-Router', label: 'Setup / docs' },
  freetoken: { url: 'https://github.com/FlashML-org/FreeToken', label: 'Setup / docs' },
  bionic: { url: 'https://bionic-gpt.com/docs/administration/api-keys', label: 'API key docs' },
  compatible: { url: 'https://platform.openai.com/docs/api-reference', label: 'OpenAI-compatible API spec' },
  openai: { url: 'https://platform.openai.com/api-keys', label: 'API keys' },
  anthropic: { url: 'https://console.anthropic.com/settings/keys', label: 'API keys' },
  gemini: { url: 'https://aistudio.google.com/apikey', label: 'API keys' },
  groq: { url: 'https://console.groq.com/keys', label: 'API keys' },
  openrouter: { url: 'https://openrouter.ai/settings/keys', label: 'API keys' },
  deepseek: { url: 'https://platform.deepseek.com/api_keys', label: 'API keys' },
  byteplus: { url: 'https://console.byteplus.com/ark', label: 'ModelArk console' },
  copilot: { url: 'https://github.com/settings/copilot', label: 'Copilot / token page' },
  github: { url: 'https://github.com/settings/tokens', label: 'GitHub tokens' },
  kilo: { url: 'https://app.kilo.ai/settings/api-keys', label: 'API keys' },
  opencode: { url: 'https://opencode.ai/auth', label: 'API keys' },
};

const TABS = ['Model', 'Providers', 'LLMs', 'Startup', 'Agents', 'Channels', 'Features', 'Security', 'Damage Control'] as const;
type Tab = typeof TABS[number];

const CHANNEL_FIELDS: FieldDef[] = [
  { path: 'channels.telegram.enabled', label: 'Telegram bot enabled', kind: 'bool' },
  { path: 'channels.telegram.token', label: 'Telegram bot token', kind: 'password', help: 'From @BotFather.' },
  {
    path: 'channels.telegram.allowFrom', label: 'Allowed Telegram users', kind: 'list',
    help: 'Your numeric user id — send /whoami to the bot to see it — or @username. Nobody else can use the bot.',
  },
  { path: 'channels.telegram.run_in_webui', label: 'Run the bot inside the Web UI', kind: 'bool', help: 'Turn off if you run the bot with zensynora gateway instead.' },
  { path: 'channels.telegram.shared_knowledge', label: 'Telegram uses the same knowledge base as the Web UI', kind: 'bool' },
  {
    path: 'channels.telegram.files_to_knowledge', label: 'Add files sent on Telegram to the knowledge base', kind: 'bool',
    help: 'Files you send are always saved in the agent workspace (inbox/telegram/…) and shown to the agent. On: documents and photos are also added to the knowledge base right away.',
  },
  { path: 'channels.telegram.max_workers', label: 'Telegram worker threads', kind: 'number' },
  { path: 'channels.whatsapp.enabled', label: 'WhatsApp enabled', kind: 'bool' },
  { path: 'channels.whatsapp.phone_number_id', label: 'WhatsApp phone number ID', kind: 'text' },
  { path: 'channels.whatsapp.business_account_id', label: 'WhatsApp business account ID', kind: 'text' },
  { path: 'channels.whatsapp.access_token', label: 'WhatsApp access token', kind: 'password' },
  { path: 'channels.whatsapp.verify_token', label: 'WhatsApp verify token', kind: 'password' },
  {
    path: 'channels.whatsapp.app_secret', label: 'WhatsApp app secret', kind: 'password',
    help: 'Required to verify Meta webhook signatures. Copy it from the WhatsApp app settings.',
  },
];

const FEATURE_FIELDS: { title: string; fields: FieldDef[] }[] = [
  {
    title: 'Knowledge & research',
    fields: [
      { path: 'knowledge.enabled', label: 'Knowledge base', kind: 'bool' },
      {
        path: 'knowledge.extract_from_conversations', label: 'Extract knowledge from conversations',
        kind: 'bool', help: 'After opt-in, agents may save useful facts from chats and tool results. File watching is configured separately below.',
      },
      { path: 'knowledge.detect_conflicts', label: 'Flag facts that contradict each other', kind: 'bool', help: 'E.g. "32 GB RAM" and "64 GB RAM" on the same note. Only flags them (⚠ on the Knowledge page); nothing is changed until you choose.' },
      { path: 'knowledge.hub_penalty', label: 'Rank very linked notes lower in the agent’s context', kind: 'bool', help: 'Notes with many links (hubs) match many questions but say little about each; they are kept, just ranked lower, and not walked through.' },
      { path: 'knowledge.hub_degree', label: 'A note is a hub above this many links', kind: 'number', help: 'Default 25.' },
      { path: 'knowledge.recall_timeout_seconds', label: 'Knowledge recall time budget (seconds)', kind: 'number', help: 'All four searches (word, meaning, graph, and time) run concurrently. This is the maximum wait; if any stream misses it, the answer is marked partial. Default 1.5 seconds.' },
      { path: 'knowledge.assimilation_job_seconds', label: 'Longest one assimilation may run (seconds)', kind: 'number', min: 0, max: 86400, help: 'Default 1800 (30 minutes); 0 = no limit. Applies to a single file or URL. A batch of several files/URLs is never stopped by time — it ends when every request is done, and you can stop it from the Jobs panel.' },
      { path: 'knowledge.assimilation_max_jobs', label: 'Import and assimilation jobs at once', kind: 'number', min: 1, max: 16, help: 'Default 2. How many imports, uploads and assimilation runs may work at the same time; a further one is refused with "wait until one has finished". Each job can hold a model call and several page downloads. Note writes to one knowledge base still take turns, so a higher number overlaps the research, not the writing.' },
      { path: 'knowledge.decision_mode', label: 'Knowledge decision strategy', kind: 'select', options: ['rules', 'local', 'rules_then_local', 'cloud', 'rules_then_cloud'], help: 'Rules are the default. Local uses a loopback model; cloud sends the query and excerpts to the selected provider. Rules-then modes call the model only when uncertain. Calls fall back to rules on timeout/error and only rerank evidence.' },
      { path: 'knowledge.decision_provider', label: 'Decision provider', kind: 'select', help: 'Configure the provider and its key in Settings → Providers. Local strategies require a loopback server; cloud strategies send note excerpts to a cloud provider.' },
      { path: 'knowledge.decision_model', label: 'Decision model', kind: 'text', help: 'Select an available model or type its exact identifier. For Ollama you can download a missing model below.' },
      { path: 'knowledge.decision_cloud_timeout_seconds', label: 'Cloud decision timeout (seconds)', kind: 'number', min: 0.1, max: 30, step: '0.1', help: 'Default 5 seconds; slow or failed requests fall back to rules. Local decisions use 900 ms.' },
      { path: 'knowledge.distill', label: 'Distil facts, scenarios and a persona', kind: 'bool', help: 'Enabled by default. Local, deterministic processing builds deduplicated facts, scenarios, a user profile and evidence-linked pages; matching distilled information can enter agent context. Turn off to stop automatic processing and omit distilled context. Source notes are not modified; secrets are excluded.' },
      { path: 'knowledge.adaptive_workloads', label: 'Adapt Knowledge work to hardware and Web UI activity', kind: 'bool', help: 'Recommended. Heavy automatic Knowledge work waits while the Web UI is active, CPU is busy, or free RAM is low. Foreground searches and user-requested work remain available.' },
      { path: 'knowledge.workload_idle_seconds', label: 'UI idle time before automatic Knowledge work (seconds)', kind: 'number', min: 0, max: 3600, help: 'Default 20. Embeddings, distillation, cache maintenance and growth snapshots wait for this idle window.' },
      { path: 'knowledge.workload_cpu_max_pct', label: 'Maximum CPU before deferring heavy Knowledge work (%)', kind: 'number', min: 1, max: 99, help: 'Default 80. Hardware pressure is measured again before a workload starts.' },
      { path: 'knowledge.workload_memory_min_gb', label: 'Minimum free RAM for heavy Knowledge work (GB)', kind: 'number', min: 0.1, max: 128, step: '0.1', help: 'Default 1 GB. If less RAM is available, semantic and distillation work is deferred.' },
      { path: 'knowledge.workload_startup_delay_seconds', label: 'Startup delay between automatic Knowledge workloads (seconds)', kind: 'number', min: 0, max: 600, help: 'Default 15. Startup maintenance is staggered to avoid semantic, distillation and snapshot work beginning together.' },
      { path: 'knowledge.distill_every', label: 'Distil after this many changed notes', kind: 'number', help: 'Default 20 (or after the idle time below).' },
      { path: 'knowledge.distill_idle_minutes', label: 'Distil after this many minutes without changes', kind: 'number', help: 'Default 10; 0 = only after the number of changed notes above.' },
      { path: 'medic.auto_explain_errors', label: 'Explain new errors automatically', kind: 'bool', help: 'When a new kind of error appears, the default model writes its explanation in the background (a few every 10 minutes) so it is ready on Doctor → Report. Only explains; changes nothing.' },
      { path: 'medic.plan_jobs', label: 'Doctor manages new agent-created jobs', kind: 'bool', help: 'Opt-in. New agent-created jobs start unassigned. Doctor analyzes one queued job at a time, choosing active agents or proposing teams/subtasks. Also reassigns jobs whose agents become inactive. No planner task runs while off.' },
      { path: 'medic.job_plan_timeout_s', label: 'Doctor planning deadline (seconds)', kind: 'number', help: 'Default 60; maximum 180. Model errors fall back to deterministic active-agent routing.' },
      { path: 'medic.job_max_team', label: 'Doctor team size limit', kind: 'number', help: 'Default 4. Teams run as tracked, ordered cooperating steps; no new tool permissions are granted.' },
      { path: 'medic.job_max_subtasks', label: 'Doctor subtask limit per plan', kind: 'number', help: 'Default 6. Subtasks get their own IDs and linked run history.' },
      { path: 'knowledge.evaluate_idle', label: 'Evaluate notes at idle time', kind: 'bool', help: 'When no agent has worked for the minutes below, checks the next batch of notes, links, tags and embeddings (Knowledge page → ✔ Evaluate). Only marks them valid / invalid and proposes fixes; nothing changes until you apply them.' },
      { path: 'knowledge.evaluate_idle_minutes', label: 'Idle time before evaluating (minutes)', kind: 'number', help: 'Default 15.' },
      { path: 'knowledge.evaluate_mode', label: 'Idle-time evaluation mode', kind: 'select', options: ['rules', 'ai'], help: 'rules: fast, no model calls. ai: rules + the default model reads each note (one call per note).' },
      { path: 'knowledge.evaluate_batch', label: 'Notes per idle-time batch', kind: 'number', help: 'Default 10 (1–100).' },
      { path: 'knowledge.watch_files', label: 'Watch note files (live re-index)', kind: 'bool', help: 'The Web UI re-indexes a note within about a second when you create, edit, move or delete its file by hand (editor, Obsidian, git pull). Ignores its own writes, .trash, dot-folders and temporary files. Uses the optional package watchfiles (pip install "zensynora[watch]"); without it the folder is checked every 5 seconds.' },
      { path: 'knowledge.usage_log', label: 'Knowledge usage log', kind: 'bool', help: 'Records which agent searched, read or wrote which notes, and for what message, job or task (Knowledge page → Usage). Local only (~/.myclaw/knowledge-usage.db), secrets redacted, no model calls; kept 90 days (knowledge.usage_retention_days).' },
      { path: 'knowledge.embedding_model', label: 'Local semantic model', kind: 'select', options: ['BAAI/bge-small-en-v1.5', 'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', 'BAAI/bge-base-en-v1.5', 'BAAI/bge-large-en-v1.5', 'sentence-transformers/paraphrase-multilingual-mpnet-base-v2', 'intfloat/multilingual-e5-large'], help: 'Local meaning search is one of the four required knowledge searches. bge-small-en-v1.5: English, 67 MB (default). paraphrase-multilingual-MiniLM: ~50 languages incl. Romanian, 220 MB. Larger models rank more slowly. Changing it re-embeds every note; check readiness in Knowledge → Tags & types.' },
      { path: 'intelligence.research_enabled', label: 'Background researcher', kind: 'bool' },
      { path: 'intelligence.research_interval_hours', label: 'Research interval (hours)', kind: 'number' },
      { path: 'intelligence.research_idle_minutes', label: 'Research only after idle (minutes)', kind: 'number' },
      { path: 'intelligence.offline_mode', label: 'Fall back to a local model when offline', kind: 'bool' },
    ],
  },
  {
    title: 'Agents & tools',
    fields: [
      { path: 'agents.allow_agent_creation', label: 'Agents may create new agents', kind: 'bool' },
      { path: 'agents.allow_job_creation', label: 'Agents may create and change jobs', kind: 'bool', help: 'Tools job_create, job_run, job_status, job_update. Jobs made by agents show "by agent:<name>" on the Jobs page.' },
      { path: 'swarm.enabled', label: 'Agent swarms', kind: 'bool' },
      { path: 'swarm.max_concurrent_swarms', label: 'Max concurrent swarms', kind: 'number' },
      { path: 'mcp.enabled', label: 'MCP client', kind: 'bool' },
      { path: 'semantic_cache.enabled', label: 'Semantic response cache', kind: 'bool' },
      { path: 'sandbox.enabled', label: 'Sandbox for generated tools', kind: 'bool' },
      { path: 'sandbox.allow_network', label: 'Sandbox may use the network', kind: 'bool' },
      { path: 'sandbox.max_time_seconds', label: 'Longest an agent-made tool may run (s)', kind: 'number', help: 'Agent-made tools run in a separate, locked-down process (no ZenSynora data, writes only in the workspace, public internet only).' },
    ],
  },
  {
    // v0.7.1: approval-gated self-update (see Doctor → Change proposals)
    title: 'Self-update by agents',
    fields: [
      { path: 'medic.self_update.enabled', label: 'Agents may read the code and propose changes', kind: 'bool', help: 'Nothing is installed without your approval.' },
      { path: 'medic.self_update.auto_approve_low_risk', label: 'Install documentation-only changes without asking', kind: 'bool' },
      { path: 'medic.self_update.run_tests', label: 'Run the test suite before switching to a changed version', kind: 'bool', help: 'Needs pytest in the virtual environment.' },
    ],
  },
  {
    // 2026-10-27: the user's rules (Rules page)
    title: 'Rules',
    fields: [
      { path: 'rules.enabled', label: 'Agents follow the rules', kind: 'bool', help: 'The enabled rules from the Rules page are added to every agent\'s instructions. Off: they are kept but not sent.' },
      { path: 'rules.prompt_chars', label: 'Most characters of rules per prompt', kind: 'number', help: '500–20000, default 4000. Higher-priority rules come first; agents are told when some are left out.' },
      { path: 'rules.max_pending_per_agent', label: 'Proposals one agent may have waiting', kind: 'number', help: 'Default 5.' },
      { path: 'rules.notify_telegram', label: 'Tell me on Telegram about new proposals', kind: 'bool', help: 'Uses the Telegram bot running in the Web UI (allowed users only).' },
    ],
  },
  {
    title: 'Timeouts & memory',
    fields: [
      { path: 'timeouts.llm_seconds', label: 'LLM request timeout (s)', kind: 'number' },
      { path: 'timeouts.shell_seconds', label: 'Shell command timeout (s)', kind: 'number' },
      { path: 'timeouts.http_seconds', label: 'HTTP request timeout (s)', kind: 'number' },
      { path: 'timeouts.task_seconds', label: 'Longest an agent may work on one message (s)', kind: 'number', help: '60–7200, default 600. Jobs use their own timeout.' },
      { path: 'memory.auto_cleanup_enabled', label: 'Delete old conversation history', kind: 'bool' },
      { path: 'memory.auto_cleanup_days', label: 'Keep history for (days)', kind: 'number' },
      { path: 'agents.summarization_threshold', label: 'Summarize after N messages', kind: 'number' },
      { path: 'agents.max_tool_rounds', label: 'Tool steps per chat message', kind: 'number', help: 'How many rounds of tool calls an agent may use to answer one message (at least 1, no upper limit; default 12). At the limit it answers with what it found and you can say "continue". The time limit per message (timeouts.task_seconds) still applies. Jobs have their own setting.' },
    ],
  },
];

const SECURITY_FIELDS: FieldDef[] = [
  {
    path: 'security.admin_api_key', label: 'Admin API key', kind: 'password',
    help: 'Lets other computers open these settings (sent as X-API-Key). Leave empty to allow settings only from this computer.',
  },
  {
    path: 'security.agent_root_access', label: 'Run agents as ROOT — full access to this computer', kind: 'bool',
    help: 'Off by default. When on, every agent loses the workspace boundary: read_file and write_file reach any path, shell runs any command (interpreters, shells, rm, powershell …) in any folder, and local imports may read any file. The timeout, the rate limit and the audit log stay. Only turn this on for a machine you control — an agent can then change or delete anything your user account can.',
  },
  { path: 'security.cors_origins', label: 'Allowed browser origins (CORS)', kind: 'list', help: 'One per line. Needs a Web UI restart.' },
  { path: 'security.allowed_commands', label: 'Shell commands the agent may run', kind: 'list', help: 'One per line. Interpreters and shells (python, bash, node, env, xargs, sudo, nc …) are never run. Every argument is checked: writes only in the workspace, no ZenSynora settings or rules, curl/wget only to public web addresses.' },
  { path: 'security.blocked_commands', label: 'Always-blocked shell commands', kind: 'list', help: 'One per line.' },
  { path: 'security.gdpr_enabled', label: 'GDPR helpers', kind: 'bool' },
];

const DAMAGE_CONTROL_GUARDRAILS: FieldDef[] = [
  { path: 'sandbox.enabled', label: 'Sandbox for generated tools', kind: 'bool', help: 'Runs agent-created tools in an isolated process without ZenSynora data.' },
  { path: 'sandbox.allow_network', label: 'Sandbox may use the network', kind: 'bool' },
  { path: 'sandbox.max_time_seconds', label: 'Sandbox max run time (s)', kind: 'number' },
  { path: 'timeouts.shell_seconds', label: 'Shell command timeout (s)', kind: 'number' },
  { path: 'security.allowed_commands', label: 'Shell commands the agent may run', kind: 'list', help: 'One per line. Interpreters and shells (python, bash, node, env, xargs, sudo, nc …) are never run.' },
  { path: 'security.blocked_commands', label: 'Always-blocked shell commands', kind: 'list', help: 'One per line.' },
];

const DAMAGE_CONTROL_RECOVERY: FieldDef[] = [
  { path: 'medic.enabled', label: 'Medic Agent system health monitoring', kind: 'bool' },
  { path: 'medic.enable_hash_check', label: 'Verify core file integrity hashes', kind: 'bool' },
  { path: 'medic.self_update.enabled', label: 'Agents may propose code updates', kind: 'bool', help: 'Nothing is installed without your approval.' },
  { path: 'knowledge.enabled', label: 'Knowledge base automatic actions', kind: 'bool' },
  { path: 'knowledge.detect_conflicts', label: 'Flag contradicting knowledge facts', kind: 'bool' },
];

function getPath(obj: Json, path: string): Json {
  return path.split('.').reduce((o, k) => (o == null ? undefined : o[k]), obj);
}

function setPathImmutable(obj: Json, path: string, value: Json): Json {
  const [head, ...rest] = path.split('.');
  const clone = Array.isArray(obj) ? [...obj] : { ...(obj || {}) };
  clone[head] = rest.length ? setPathImmutable(clone[head], rest.join('.'), value) : value;
  return clone;
}

interface Props {
  onSaved?: () => void;
  // 2026-11-07: show only this tab, without the tab row (Customize → Built-in features)
  only?: Tab;
}

interface TelegramBot {
  state: 'stopped' | 'starting' | 'running' | 'conflict' | 'error' | string;
  bot_username?: string | null;
  error?: string | null;
}

interface TelegramStatus {
  enabled: boolean;
  run_in_webui: boolean;
  token_set: boolean;
  allow_from: string[];
  allow_from_placeholder: boolean;
  bot: TelegramBot;
}

type TelegramTest = { ok: boolean; bot_username?: string | null; bot_name?: string | null; error?: string; loading?: boolean };

function botStateText(bot: TelegramBot): { text: string; ok: boolean } {
  switch (bot.state) {
    case 'running': return { text: bot.bot_username ? `Running as @${bot.bot_username}` : 'Running', ok: true };
    case 'starting': return { text: 'Starting…', ok: true };
    case 'conflict': return {
      text: "Another ZenSynora (zensynora gateway?) is already running this bot — stop it or turn off 'Run the bot inside the Web UI'.",
      ok: false,
    };
    case 'error': return { text: `Error: ${bot.error || 'the bot could not start.'}`, ok: false };
    default: return { text: 'Stopped', ok: false };
  }
}

const SettingsView: React.FC<Props> = ({ onSaved, only }) => {
  const [data, setData] = useState<SettingsResponse | null>(null);
  const [draft, setDraft] = useState<Json>(null);
  const [changes, setChanges] = useState<Record<string, Json>>({});
  const [clearSecrets, setClearSecrets] = useState<string[]>([]);
  const [tab, setTab] = useState<Tab>(only ?? 'Model');
  const [loadError, setLoadError] = useState<string | null>(null);
  const [needsKey, setNeedsKey] = useState(false);
  const [keyInput, setKeyInput] = useState(getAdminKey());
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);
  useAutoClear(notice, setNotice);  // 2026-11-08: success messages go away within 3 s
  const [probe, setProbe] = useState<Record<string, ProbeResult & { loading?: boolean }>>({});
  const [decisionDownload, setDecisionDownload] = useState<{state: string; model?: string; message?: string}>({ state: 'idle' });
  const [providerModelPick, setProviderModelPick] = useState<Record<string, string>>({});
  const [dcCmd, setDcCmd] = useState('');
  const [dcMode, setDcMode] = useState<'direct' | 'policy'>('direct');
  const [dcTimeout, setDcTimeout] = useState(30);
  const [dcBusy, setDcBusy] = useState(false);
  const [dcResult, setDcResult] = useState<{ ok: boolean; mode: string; exit_code: number; output: string; duration_ms: number } | null>(null);
  const [dcDoctorBusy, setDcDoctorBusy] = useState(false);
  const [dcDoctor, setDcDoctor] = useState<{ summary?: Record<string, number>; error?: string } | null>(null);
  const [copiedLink, setCopiedLink] = useState<string | null>(null);
  const runDamageCommand = async (e?: React.FormEvent, overrideCmd?: string) => {
    if (e) e.preventDefault();
    const command = (overrideCmd ?? dcCmd).trim();
    if (!command) return;
    if (overrideCmd !== undefined) setDcCmd(overrideCmd);
    setDcBusy(true);
    try {
      const res = await api<{ ok: boolean; mode: string; exit_code: number; output: string; duration_ms: number }>(
        '/api/settings/damage-control/run',
        { method: 'POST', body: JSON.stringify({ command, mode: dcMode, timeout: dcTimeout }) },
      );
      setDcResult(res);
    } catch (err) {
      setDcResult({ ok: false, mode: dcMode, exit_code: 1, output: (err as Error).message, duration_ms: 0 });
    } finally {
      setDcBusy(false);
    }
  };

  const runDoctorQuick = async (fix: boolean) => {
    setDcDoctorBusy(true);
    try {
      if (fix) {
        const res = await api<{ report: { summary: Record<string, number> } }>('/api/system/doctor/fix', { method: 'POST' });
        setDcDoctor({ summary: res.report?.summary });
      } else {
        const res = await api<{ summary: Record<string, number> }>('/api/system/doctor');
        setDcDoctor({ summary: res.summary });
      }
    } catch (err) {
      setDcDoctor({ error: (err as Error).message });
    } finally {
      setDcDoctorBusy(false);
    }
  };

  const copyProviderLink = async (provider: string, url: string) => {
    try {
      await navigator.clipboard.writeText(url);
      setCopiedLink(provider);
      window.setTimeout(() => setCopiedLink(prev => (prev === provider ? null : prev)), 2000);
    } catch {
      setNotice({ kind: 'error', text: `Could not copy link: ${url}` });
    }
  };
  // v0.7.1: index of the named agent whose prompt is being generated
  const [generating, setGenerating] = useState<number | null>(null);
  // v0.7.5: skills that can be given to agents (names + descriptions)
  const [skillList, setSkillList] = useState<{ name: string; description: string }[]>([]);
  // v0.7.5: every provider's API keys (no secrets) — for the Keys lists and key pickers
  const [keysMap, setKeysMap] = useState<ProviderKeysMap | null>(null);
  const loadKeys = useCallback(async () => {
    try {
      setKeysMap((await api<{ providers: ProviderKeysMap }>('/api/provider-keys')).providers);
    } catch { /* optional: older server */ }
  }, []);
  // Telegram bot running inside the Web UI
  const [tgStatus, setTgStatus] = useState<TelegramStatus | null>(null);
  const [tgTest, setTgTest] = useState<TelegramTest | null>(null);
  const [tgBusy, setTgBusy] = useState(false);
  const [tgError, setTgError] = useState<string | null>(null);
  const loadTelegram = useCallback(async () => {
    try {
      setTgStatus(await api<TelegramStatus>('/api/telegram/status'));
    } catch { /* optional panel */ }
  }, []);
  useEffect(() => {
    api<{ skills: { name: string; description: string }[] }>('/api/skills').then(r => setSkillList(r.skills)).catch(() => { /* optional */ });
  }, []);
  const skillChips = (current: string[], onChange: (next: string[]) => void) => (
    <div className="field">
      <span className="field-label">Skills <span className="muted small">— instructions this agent can load (manage them on the Skills page)</span></span>
      <div className="chip-row">
        {skillList.map(s => {
          const on = current.includes(s.name);
          return (
            <button type="button" key={s.name} className={`chip small-chip ${on ? 'active' : ''}`} title={s.description}
              onClick={() => onChange(on ? current.filter(x => x !== s.name) : [...current, s.name])}>{s.name}</button>
          );
        })}
        {skillList.length === 0 && <span className="muted small">No skills found.</span>}
      </div>
    </div>
  );

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const res = await api<SettingsResponse>('/api/settings');
      setData(res);
      setDraft(res.config);
      setChanges({});
      setClearSecrets([]);
      setNeedsKey(false);
    } catch (e) {
      if (e instanceof ApiError && e.status === 403) setNeedsKey(true);
      setLoadError((e as Error).message);
    }
  }, []);

  useEffect(() => { load(); loadKeys(); }, [load, loadKeys]);

  const secretSet = useMemo(() => new Set(data?.secrets_set || []), [data]);
  const secretPaths = useMemo(() => new Set(data?.secret_paths || []), [data]);

  const update = (path: string, value: Json) => {
    // A key belongs to one provider: switching provider goes back to its default key.
    if (path === 'agents.defaults.provider' && getPath(draft, 'agents.defaults.key')) update('agents.defaults.key', '');
    setDraft((d: Json) => setPathImmutable(d, path, value));
    setChanges(prev => {
      const next = { ...prev };
      const original = getPath(data?.config, path);
      const isSecret = secretPaths.has(path);
      if ((isSecret && value === '') || (!isSecret && JSON.stringify(original) === JSON.stringify(value))) {
        delete next[path];
      } else {
        next[path] = value;
      }
      return next;
    });
    if (secretPaths.has(path) && value) setClearSecrets(prev => prev.filter(p => p !== path));
    setNotice(null);
  };

  const toggleClearSecret = (path: string) => {
    setClearSecrets(prev => (prev.includes(path) ? prev.filter(p => p !== path) : [...prev, path]));
    setNotice(null);
  };

  const dirtyCount = Object.keys(changes).length + clearSecrets.length;

  const save = async () => {
    setSaving(true);
    setNotice(null);
    try {
      const res = await api<{ restart_needed_for: string[] }>('/api/settings', {
        method: 'PUT',
        body: JSON.stringify({ changes, clear_secrets: clearSecrets }),
      });
      const restart = res.restart_needed_for.length
        ? ' Channel/MCP/CORS changes apply after restarting the gateway or Web UI.'
        : ' New chats use the new settings right away.';
      setNotice({ kind: 'ok', text: `Saved.${restart}` });
      await load();
      loadTelegram();
      onSaved?.();
    } catch (e) {
      setNotice({ kind: 'error', text: (e as Error).message });
    } finally {
      setSaving(false);
    }
  };

  const runProbe = async (provider: string) => {
    setProbe(p => ({ ...p, [provider]: { ok: false, models: [], loading: true } }));
    const base = getPath(draft, `providers.${provider}.base_url`);
    const key = changes[`providers.${provider}.api_key`];
    try {
      const res = await api<ProbeResult>('/api/settings/probe', {
        method: 'POST',
        body: JSON.stringify({ provider, base_url: base || null, api_key: key || null }),
      });
      setProbe(p => ({ ...p, [provider]: res }));
    } catch (e) {
      setProbe(p => ({ ...p, [provider]: { ok: false, models: [], error: (e as Error).message } }));
    }
  };

  // Models of a provider with one of its keys (Agents tab model list).
  const probeKeyId = (provider: string, key?: string) => (key ? `${provider}#${key}` : provider);
  const runKeyProbe = async (provider: string, key?: string) => {
    const id = probeKeyId(provider, key);
    setProbe(p => ({ ...p, [id]: { ok: false, models: [], loading: true } }));
    try {
      const res = await api<ProbeResult>('/api/settings/probe', { method: 'POST', body: JSON.stringify({ provider, key_id: key || null }) });
      setProbe(p => ({ ...p, [id]: res }));
    } catch (e) {
      setProbe(p => ({ ...p, [id]: { ok: false, models: [], error: (e as Error).message } }));
    }
  };

  const decisionProvider = getPath(draft, 'knowledge.decision_provider') || 'ollama';
  useEffect(() => {
    if (tab === 'Features' && draft && !probe[decisionProvider]) runKeyProbe(decisionProvider);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, decisionProvider, !!draft]);

  useEffect(() => {
    if (tab !== 'Features') return;
    const refresh = async () => {
      try {
        setDecisionDownload(await api('/api/settings/decision-download'));
      } catch (e) {
        setDecisionDownload({ state: 'failed', message: (e as Error).message });
      }
    };
    refresh();
    const timer = window.setInterval(refresh, 2000);
    return () => window.clearInterval(timer);
  }, [tab]);

  const downloadDecisionModel = async () => {
    const model = String(getPath(draft, 'knowledge.decision_model') || '').trim();
    if (!model || !window.confirm(`Download ${model} to the configured local Ollama server? This may use significant disk space and network data.`)) return;
    try {
      setDecisionDownload(await api('/api/settings/decision-download', {
        method: 'POST', body: JSON.stringify({ model }),
      }));
    } catch (e) {
      setDecisionDownload({ state: 'failed', message: (e as Error).message });
    }
  };

  // Agents tab: load the model list of every provider + key in use (once each).
  const agentPairs: string = !draft ? '' : JSON.stringify([
    [getPath(draft, 'agents.defaults.provider'), getPath(draft, 'agents.defaults.key') || ''],
    ...((getPath(draft, 'agents.named') || []) as Json[]).map((a: Json) => [
      a.provider || getPath(draft, 'agents.defaults.provider'),
      a.key || (a.provider ? '' : getPath(draft, 'agents.defaults.key') || ''),
    ]),
  ]);
  useEffect(() => {
    if (tab !== 'Agents' || !agentPairs) return;
    const seen = new Set<string>();
    for (const [prov, key] of JSON.parse(agentPairs) as [string, string][]) {
      const id = probeKeyId(prov, key);
      if (!prov || seen.has(id) || probe[id]) continue;
      seen.add(id);
      runKeyProbe(prov, key);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, agentPairs]);

  const testTelegram = async () => {
    setTgTest({ ok: false, loading: true });
    const token = changes['channels.telegram.token'];
    try {
      setTgTest(await api<TelegramTest>('/api/telegram/test', {
        method: 'POST',
        body: JSON.stringify({ token: token || null }),
      }));
    } catch (e) {
      setTgTest({ ok: false, error: (e as Error).message });
    }
  };

  const restartTelegram = async () => {
    setTgBusy(true);
    setTgError(null);
    try {
      await api('/api/telegram/restart', { method: 'POST' });
    } catch (e) {
      setTgError((e as Error).message);
    } finally {
      setTgBusy(false);
      loadTelegram();
    }
  };

  // "Send test message": the bot writes to the allowed users (checks the whole path).
  const [tgSent, setTgSent] = useState<{ ok: boolean; text: string } | null>(null);
  const sendTelegramTest = async () => {
    setTgSent(null);
    try {
      const r = await api<{ ok: boolean; results: { chat_id: string; ok: boolean; error?: string }[] }>(
        '/api/telegram/send-test', { method: 'POST', body: '{}' });
      setTgSent({
        ok: r.ok,
        text: r.results.map(x => (x.ok ? `Sent to ${x.chat_id} ✔` : `${x.chat_id}: ${x.error}`)).join(' · '),
      });
    } catch (e) {
      setTgSent({ ok: false, text: (e as Error).message });
    }
  };

  // Refresh the bot state while the Channels tab is open (it may change on its own).
  useEffect(() => {
    if (tab !== 'Channels') return;
    loadTelegram();
    const t = window.setInterval(loadTelegram, 5000);
    return () => window.clearInterval(t);
  }, [tab, loadTelegram]);

  // v0.7.1: write an agent's system prompt from its name + description with the main LLM.
  const generatePrompt = async (i: number, a: Json, onDone: (prompt: string) => void) => {
    if (a.system_prompt?.trim() && !window.confirm('Replace the current system prompt with a generated one?')) return;
    setGenerating(i);
    setNotice(null);
    try {
      const res = await api<{ prompt: string; provider: string; model: string }>('/api/agents/generate-prompt', {
        method: 'POST',
        body: JSON.stringify({ name: a.name || '', description: a.description || '' }),
      });
      onDone(res.prompt);
      setNotice({ kind: 'ok', text: `Prompt written by ${res.provider}/${res.model} — review it, then Save settings.` });
    } catch (e) {
      setNotice({ kind: 'error', text: (e as Error).message });
    } finally {
      setGenerating(null);
    }
  };

  // ── Field renderer ────────────────────────────────────────────────────────
  const renderField = (f: FieldDef) => {
    const value = getPath(draft, f.path);
    if (value === undefined && f.kind !== 'password') return null;
    const id = `f-${f.path}`;
    const changed = f.path in changes || clearSecrets.includes(f.path);

    let control: React.ReactNode;
    if (f.path === 'knowledge.decision_model') {
      control = <>
        <ModelPicker value={value || ''} onChange={m => update(f.path, m)}
          probe={probe[decisionProvider]} onRefresh={() => runKeyProbe(decisionProvider)} />
        {decisionProvider === 'ollama' && <>
          <button type="button" className="ghost-btn" disabled={!String(value || '').trim() || decisionDownload.state === 'downloading'}
            onClick={downloadDecisionModel}>Download entered model</button>{' '}
          {decisionDownload.state !== 'idle' && <span className={decisionDownload.state === 'failed' ? 'probe-err small' : 'muted small'}>
            {decisionDownload.model}: {decisionDownload.message}
            {decisionDownload.state === 'complete' && <button type="button" className="ghost-btn" onClick={() => runKeyProbe('ollama')}>Refresh models</button>}
          </span>}
        </>}
      </>;
    } else if (f.path === 'knowledge.decision_provider') {
      const local = ['ollama', 'lmstudio', 'llamacpp', 'nvpair', 'freetoken', 'bionic'];
      const mode = getPath(draft, 'knowledge.decision_mode');
      const providers = (data?.providers || []).filter(p =>
        mode === 'rules' || (mode === 'local' || mode === 'rules_then_local' ? local.includes(p) : !local.includes(p)));
      control = <select id={id} className="field-input" value={value ?? ''} onChange={e => update(f.path, e.target.value)}>
        {!providers.includes(value) && <option value={value}>{value} (change provider)</option>}
        {providers.map(p => <option key={p} value={p}>{PROVIDER_LABELS[p] || p}</option>)}
      </select>;
    } else if (f.kind === 'bool') {
      control = (
        <label className="switch">
          <input id={id} type="checkbox" checked={!!value} onChange={e => update(f.path, e.target.checked)} />
          <span className="switch-track"><span className="switch-thumb" /></span>
        </label>
      );
      // 2026-12-03: ROOT mode is a dangerous switch — make it look like one.
      if (f.path === 'security.agent_root_access' && value) {
        control = (
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            {control}
            <span className="probe-err small" role="status">
              ⚠ ROOT mode is ON — agents can read, change and delete anything this user account can.
            </span>
          </div>
        );
      }
    } else if (f.kind === 'select') {
      control = (
        <select id={id} className="field-input" value={value ?? ''} onChange={e => update(f.path, e.target.value)}>
          {(f.options || []).map(o => <option key={o} value={o}>{PROVIDER_LABELS[o] || o}</option>)}
        </select>
      );
    } else if (f.kind === 'number') {
      control = (
        <input id={id} className="field-input narrow" type="number"
          step={f.step} min={f.min} max={f.max}
          placeholder={f.placeholder}
          value={value ?? ''}
          onChange={e => update(f.path, e.target.value === '' ? (f.nullable ? null : 0) : Number(e.target.value))} />
      );
    } else if (f.kind === 'list') {
      control = (
        <textarea id={id} className="field-input" rows={Math.min(8, Math.max(3, (value || []).length))}
          value={(value || []).join('\n')}
          onChange={e => update(f.path, e.target.value.split('\n').map(s => s.trim()).filter(Boolean))} />
      );
    } else if (f.kind === 'password') {
      const isSet = secretSet.has(f.path);
      const clearing = clearSecrets.includes(f.path);
      control = (
        <div className="field-row">
          <input id={id} className="field-input" type="password" autoComplete="off"
            placeholder={clearing ? 'Will be removed on save' : isSet ? '•••••••• saved — type to replace' : 'Not set'}
            value={changes[f.path] ?? ''} onChange={e => update(f.path, e.target.value)} />
          {isSet && (
            <button type="button" className={`ghost-btn ${clearing ? 'active' : ''}`} onClick={() => toggleClearSecret(f.path)}>
              {clearing ? 'Undo' : 'Remove'}
            </button>
          )}
        </div>
      );
    } else {
      control = (
        <input id={id} className="field-input" type="text" value={value ?? ''} placeholder={f.placeholder}
          onChange={e => update(f.path, e.target.value)} />
      );
    }

    return (
      <div className={`field ${f.kind === 'bool' ? 'field-inline' : ''}`} key={f.path}>
        <label htmlFor={id} className="field-label">
          {f.label}{changed && <span className="changed-dot" title="Unsaved change" />}
        </label>
        {control}
        {f.help && <div className="field-help">{f.help}</div>}
      </div>
    );
  };

  const providerFields = (p: string): FieldDef[] => {
    const cfg = getPath(draft, `providers.${p}`) || {};
    const out: FieldDef[] = [];
    if ('base_url' in cfg) out.push({ path: `providers.${p}.base_url`, label: 'Server URL', kind: 'text' });
    if ('api_key' in cfg) out.push({
      path: `providers.${p}.api_key`,
      label: p === 'ollama' ? 'API key (optional)' : 'API key',
      kind: 'password',
    });
    if ('local' in cfg) out.push({
      path: `providers.${p}.local`, label: 'Local server (runs on this computer / LAN)', kind: 'bool',
    });
    if ('site_url' in cfg) out.push({ path: `providers.${p}.site_url`, label: 'Site URL (optional header)', kind: 'text' });
    if ('site_name' in cfg) out.push({ path: `providers.${p}.site_name`, label: 'Site name (optional header)', kind: 'text' });
    // 2026-11-08: the context this provider's models run with; kept when the routing moves a turn here
    if ('context_length' in cfg) out.push({ path: `providers.${p}.context_length`, label: 'Context length (tokens)', kind: 'number',
      help: p === 'nvpair' ? '0 = unknown. PAIR sends each request to one machine: use the smallest context among them.'
        : '0 = unknown. Set what the models run with (LM Studio: the context you load the model with); requests are fitted to it, also after the rotation picks this provider. The smaller of this and the agent’s own context length wins.' });
    if ('keep_alive' in cfg) out.push({
      path: `providers.${p}.keep_alive`, label: 'Keep alive (Ollama)', kind: 'text',
      placeholder: '5m', help: 'How long Ollama keeps the model in memory after a request (e.g. 5m, 30m, 0, -1). Leave empty for server default.',
    });
    return out;
  };

  const compatibleFields = (p: string): FieldDef[] => {
    const cfg = getPath(draft, `providers.${p}`) || {};
    const out: FieldDef[] = [];
    if ('models' in cfg) out.push({
      path: `providers.${p}.models`, label: 'Saved / custom models', kind: 'list',
      help: 'One model ID per line. Merged with live /models results so you can pick models even when the server is offline.',
    });
    if ('temperature' in cfg) out.push({
      path: `providers.${p}.temperature`, label: 'Default temperature', kind: 'number',
      step: '0.1', min: 0, max: 2, nullable: true, placeholder: 'server default',
      help: '0.0–2.0; leave empty to use the server default.',
    });
    if ('max_tokens' in cfg) out.push({
      path: `providers.${p}.max_tokens`, label: 'Max output tokens', kind: 'number',
      min: 0, help: '0 = use the model/server default.',
    });
    if ('timeout_seconds' in cfg) out.push({
      path: `providers.${p}.timeout_seconds`, label: 'Request timeout (s)', kind: 'number',
      min: 0, max: 3600, help: '0 = use global LLM request timeout (Settings → Features).',
    });
    return out;
  };

  const ProviderModelSelector: React.FC<{ provider: string }> = ({ provider }) => {
    const probed = probe[provider]?.models || [];
    const saved: string[] = getPath(draft, `providers.${provider}.models`) || [];
    const available = Array.from(new Set([...probed, ...saved])).filter(Boolean);
    const activeDefault = defaultProvider === provider ? (getPath(draft, 'agents.defaults.model') || '') : '';
    const selected = providerModelPick[provider] ?? (activeDefault || available[0] || '');
    const setSelected = (val: string) => setProviderModelPick(prev => ({ ...prev, [provider]: val }));
    const applyDefault = () => {
      const m = selected.trim();
      if (!m) return;
      update('agents.defaults.provider', provider);
      update('agents.defaults.model', m);
      if (!saved.includes(m) && getPath(draft, `providers.${provider}.models`) !== undefined) {
        update(`providers.${provider}.models`, [...saved, m]);
      }
    };
    return (
      <div className="field" style={{ marginTop: 8 }}>
        <label className="field-label">
          Select / set model
          {defaultProvider === provider && activeDefault && (
            <span className="badge default-badge" style={{ marginLeft: 8 }}>active: {activeDefault}</span>
          )}
        </label>
        <div className="field-row">
          {available.length > 0 ? (
            <select className="field-input" value={available.includes(selected) ? selected : ''}
              aria-label={`Select model for ${provider}`}
              onChange={e => setSelected(e.target.value)}>
              <option value="">Pick a model…</option>
              {available.map(m => <option key={m} value={m}>{m}</option>)}
            </select>
          ) : null}
          <input className="field-input" type="text" value={selected}
            placeholder="Type or select model ID (e.g. qwen2.5-7b)"
            aria-label={`Model ID for ${provider}`}
            onChange={e => setSelected(e.target.value)} />
          <button type="button" className="ghost-btn" disabled={!selected.trim()} onClick={applyDefault}
            title="Set this provider and model as the default agent model (click Save settings to persist)">
            Use as default
          </button>
        </div>
        {available.length > 0 && (
          <div className="chip-row" style={{ marginTop: 4 }}>
            {available.slice(0, 12).map(m => (
              <button type="button" key={m}
                className={`chip ${selected === m ? 'active' : ''}`}
                onClick={() => setSelected(m)}>
                {m}
              </button>
            ))}
          </div>
        )}
      </div>
    );
  };

  const ProviderLinkRow: React.FC<{ provider: string }> = ({ provider }) => {
    const info = PROVIDER_API_KEY_LINKS[provider];
    if (!info) return null;
    return (
      <div className="probe-row small" style={{ marginBottom: 8 }}>
        <span className="muted">{info.label}:</span>{' '}
        <a href={info.url} target="_blank" rel="noopener noreferrer">{info.url}</a>
        <button type="button" className="ghost-btn" onClick={() => copyProviderLink(provider, info.url)}
          title="Copy link to clipboard">
          {copiedLink === provider ? 'Copied!' : 'Copy link'}
        </button>
      </div>
    );
  };

  const ProbeLine: React.FC<{ provider: string }> = ({ provider }) => {
    const r = probe[provider];
    return (
      <div className="probe-row">
        <button type="button" className="ghost-btn" onClick={() => runProbe(provider)} disabled={r?.loading}>
          {r?.loading ? 'Testing…' : 'Test connection & list models'}
        </button>
        {r && !r.loading && (
          <span className={r.ok ? 'probe-ok' : 'probe-err'}>
            {r.ok ? `Connected (${r.latency_ms} ms) — ${r.models.length} model${r.models.length === 1 ? '' : 's'}` : r.error}
          </span>
        )}
      </div>
    );
  };

  // ── Access / loading states ───────────────────────────────────────────────
  if (needsKey) {
    return (
      <div className="settings-view">
        <div className="settings-card narrow-card">
          <h3>Admin key required</h3>
          <p className="muted">Settings can be changed from this computer without a key. From another device, enter the admin API key set in Settings → Security.</p>
          <form className="field-row" onSubmit={e => { e.preventDefault(); setAdminKey(keyInput.trim()); load(); }}>
            <input className="field-input" type="password" value={keyInput} onChange={e => setKeyInput(e.target.value)} placeholder="Admin API key" />
            <button className="primary-btn" type="submit">Unlock</button>
          </form>
          {loadError && <div className="notice error">{loadError}</div>}
        </div>
      </div>
    );
  }
  if (loadError) {
    return <div className="settings-view"><div className="notice error">Could not load settings: {loadError} <button className="ghost-btn" onClick={load}>Retry</button></div></div>;
  }
  if (!data || !draft) return <div className="settings-view muted">Loading settings…</div>;

  const defaultProvider: string = getPath(draft, 'agents.defaults.provider');
  const models = probe[defaultProvider]?.models || [];
  const named: Json[] = getPath(draft, 'agents.named') || [];

  return (
    <div className="settings-view">
      {!only && (
        <div className="settings-tabs" role="tablist">
          {TABS.map(t => (
            <button key={t} role="tab" aria-selected={tab === t} className={`settings-tab ${tab === t ? 'active' : ''}`} onClick={() => setTab(t)}>
              {t}
            </button>
          ))}
        </div>
      )}

      <div className="settings-body">
        {!data.config_file_exists && (
          <div className="notice">No config file yet — saving here creates <code>{data.config_file}</code> (same as running <code>zensynora onboard</code>).</div>
        )}

        {tab === 'Model' && (
          <div className="settings-card">
            <h3>Default model</h3>
            <p className="muted">Used by the <b>default</b> agent and by named agents that don't pick their own.</p>
            {renderField({ path: 'agents.defaults.provider', label: 'Provider', kind: 'select', options: data.providers })}
            {(keysMap?.[defaultProvider]?.keys.length || 0) > 1 && (
              <div className="field">
                <label className="field-label">Key{'agents.defaults.key' in changes && <span className="changed-dot" />}</label>
                <KeySelect provider={defaultProvider} keysMap={keysMap} value={getPath(draft, 'agents.defaults.key')}
                  onChange={k => update('agents.defaults.key', k)} />
              </div>
            )}
            <div className="field">
              <label htmlFor="f-model" className="field-label">
                Model{'agents.defaults.model' in changes && <span className="changed-dot" />}
              </label>
              <input id="f-model" className="field-input" list="model-options" value={getPath(draft, 'agents.defaults.model') ?? ''}
                onChange={e => update('agents.defaults.model', e.target.value)} />
              <datalist id="model-options">{models.map(m => <option key={m} value={m} />)}</datalist>
              {models.length > 0 && (
                <div className="chip-row">
                  {models.slice(0, 24).map(m => (
                    <button type="button" key={m} className={`chip ${getPath(draft, 'agents.defaults.model') === m ? 'active' : ''}`}
                      onClick={() => update('agents.defaults.model', m)}>{m}</button>
                  ))}
                </div>
              )}
            </div>
            <LatencyTest provider={defaultProvider} model={getPath(draft, 'agents.defaults.model') || ''} keyId={getPath(draft, 'agents.defaults.key') || ''} />
            <h4>{PROVIDER_LABELS[defaultProvider] || defaultProvider} connection</h4>
            {providerFields(defaultProvider).map(renderField)}
            <ProbeLine provider={defaultProvider} />
          </div>
        )}

        {tab === 'Providers' && (
          <div className="notice">Add local or online providers of your own (vLLM, LocalAI, DeepSeek, Mistral, Cerebras, GitHub Models…) on the <b>Models</b> page.</div>
        )}
        {tab === 'LLMs' && (
          <>
            <div className="settings-card">
              <h3>Local model files</h3>
              <p className="muted small" style={{ marginTop: 0 }}>
                One folder for llama.cpp and for the files you upload or download. Ollama keeps its own
                store; the page below lists, pulls and deletes those through Ollama.
              </p>
              {renderField({ path: 'local_models.models_dir', label: 'Model folder', kind: 'text',
                help: 'Empty = ~/.myclaw/models (survives updates). Uploads and downloads land here and llama.cpp runs the .gguf files in it.' })}
              {renderField({ path: 'local_models.max_file_mb', label: 'Largest file (MB)', kind: 'number', min: 1, max: 500000 })}
              {renderField({ path: 'local_models.llamacpp_binary', label: 'llama.cpp program (llama-server)', kind: 'text',
                help: 'Full path to llama-server. Empty = look for it on PATH.' })}
              {renderField({ path: 'local_models.llamacpp_port', label: 'llama.cpp port', kind: 'number', min: 1, max: 65535,
                help: 'The provider URL is http://127.0.0.1:<port>/v1 — keep it in step with Settings → Providers → llama.cpp.' })}
              {renderField({ path: 'local_models.llamacpp_profile', label: 'llama.cpp CPU / RAM profile', kind: 'select',
                options: ['low', 'balance', 'high', 'custom'],
                help: 'low = 8K CPU (--jinja -ngl 0 -c 8192 --parallel 1); balance = 16K CPU (60 GB RAM sweet spot); high = 32K CPU + mmap/lazy-mode (Qwen4); custom = use Extra arguments below.' })}
              {renderField({ path: 'local_models.llamacpp_extra_args', label: 'llama.cpp extra arguments', kind: 'text',
                placeholder: '--jinja -ngl 0 -c 16384 --parallel 1', help: 'Optional override added to every start; when empty, the CPU / RAM profile above is used.' })}
              {renderField({ path: 'local_models.llamacpp_auto_start', label: 'Start llama.cpp on app startup', kind: 'bool',
                help: 'At app startup, start llama-server automatically with the selected model below.' })}
              {renderField({ path: 'local_models.llamacpp_auto_model', label: 'llama.cpp startup model', kind: 'text',
                placeholder: 'Empty = first runnable .gguf in the model folder',
                help: 'File name in the model folder (for split GGUFs, use -00001-of-0000N.gguf). Empty = first runnable model.' })}
              {renderField({ path: 'local_models.ollama_models_dir', label: 'Ollama model store (optional)', kind: 'text',
                help: 'Only for reference: Ollama manages its own files. Empty = ~/.ollama/models.' })}
              {renderField({ path: 'local_models.ollama_auto_start', label: 'Start local Ollama with the default model', kind: 'bool',
                help: 'At app startup, start local Ollama if needed and warm the selected default model. Install the model first; applies after restart.' })}
              {renderField({ path: 'local_models.ollama_cpu_only', label: 'Start Ollama on CPU only', kind: 'bool',
                help: 'Applies only when ZenSynora starts Ollama. Turn off to allow GPU detection; an already running server is not changed.' })}
            </div>
            <LLMsView />
          </>
        )}
        {tab === 'Startup' && <StartupView />}
        {tab === 'Providers' && data.providers.filter(p => PROVIDER_LABELS[p]).map(p => {
          const extra = compatibleFields(p);
          return (
            <div className="settings-card" key={p}>
              <h3>{PROVIDER_LABELS[p] || p}{p === defaultProvider && <span className="badge default-badge">default</span>}</h3>
              <ProviderLinkRow provider={p} />
              {providerFields(p).map(renderField)}
              <ProbeLine provider={p} />
              <ProviderModelSelector provider={p} />
              {extra.length > 0 && (
                <details style={{ marginTop: 8 }} open={p === 'compatible' || p === 'lmstudio' || p === 'ollama' || p === 'ollama_cloud'}>
                  <summary className="small muted" style={{ cursor: 'pointer', marginBottom: 6 }}>
                    Model list &amp; compatible LLM settings
                  </summary>
                  {extra.map(renderField)}
                </details>
              )}
              <ProviderKeysPanel provider={p} keysMap={keysMap} onChanged={next => { setKeysMap(next); onSaved?.(); }} />
            </div>
          );
        })}

        {tab === 'Agents' && (data.model_warnings || []).length > 0 && (
          <div className="notice error">
            <b>These models cannot work with their provider</b> — the agents fall back to other models on every call.
            Pick the right provider (OpenRouter models are named vendor/model), or use Models → Replace in all agents.
            <ul className="skipped-tools">{(data.model_warnings || []).map(w => <li key={w}>{w}</li>)}</ul>
          </div>
        )}
        {tab === 'Agents' && (
          <div className="settings-card">
            <h3>Default agent</h3>
            <p className="muted">Its model is also the default for named agents that don't pick their own.</p>
            <div className="agent-editor">
              <div className="agent-editor-grid three-model">
                <div className="field">
                  <label className="field-label">Provider{'agents.defaults.provider' in changes && <span className="changed-dot" />}</label>
                  <select className="field-input" value={defaultProvider} onChange={e => update('agents.defaults.provider', e.target.value)}>
                    {data.providers.map(p => <option key={p} value={p}>{PROVIDER_LABELS[p] || p}</option>)}
                  </select>
                </div>
                <div className="field">
                  <label className="field-label">Key</label>
                  {(keysMap?.[defaultProvider]?.keys.length || 0) > 1 || getPath(draft, 'agents.defaults.key')
                    ? <KeySelect provider={defaultProvider} keysMap={keysMap} value={getPath(draft, 'agents.defaults.key') || ''}
                      onChange={k => update('agents.defaults.key', k)} />
                    : <span className="muted small key-none">Default key</span>}
                </div>
                <div className="field">
                  <label className="field-label">Model{'agents.defaults.model' in changes && <span className="changed-dot" />}</label>
                  <ModelPicker value={getPath(draft, 'agents.defaults.model') || ''} onChange={m => update('agents.defaults.model', m)}
                    probe={probe[probeKeyId(defaultProvider, getPath(draft, 'agents.defaults.key') || '')]}
                    onRefresh={() => runKeyProbe(defaultProvider, getPath(draft, 'agents.defaults.key') || '')} />
                </div>
              </div>
              <LatencyTest provider={defaultProvider} model={getPath(draft, 'agents.defaults.model') || ''} keyId={getPath(draft, 'agents.defaults.key') || ''} />
              <ContextLength agentName="default" systemPrompt="" skills={getPath(draft, 'agents.defaults.skills') || []}
                provider={defaultProvider} model={getPath(draft, 'agents.defaults.model') || ''} keyId={getPath(draft, 'agents.defaults.key') || ''}
                value={getPath(draft, 'agents.defaults.context_length') || 0} onChange={v => update('agents.defaults.context_length', v)} />
            </div>
            {skillChips(getPath(draft, 'agents.defaults.skills') || [], next => update('agents.defaults.skills', next))}
            <h3>Named agents</h3>
            <p className="muted">Extra agents appear in the sidebar and can be addressed in chat with <code>@name</code>.</p>
            {renderField({
              path: 'agents.fallback_to_default', label: 'Let the default model answer when an agent’s own model fails', kind: 'bool',
              help: 'Off by default. When off, an agent whose model does not answer reports the error, so the chat header always shows the model the agent is set to. When on, the default agent’s model answers instead (the answer is labelled with the model that really answered). The rotation list in Settings → Model still applies either way.',
            })}
            {named.length === 0 && <div className="muted">No named agents yet.</div>}
            {named.map((a: Json, i: number) => {
              const setAgent = (key: string, val: Json) => {
                const next = named.map((x: Json, j: number) => (j === i ? { ...x, [key]: val } : x));
                update('agents.named', next);
              };
              // v0.7.5: provider → key → model; the model list comes from that provider + key
              const agentProvider: string = a.provider || defaultProvider;
              const agentKey: string = a.key || (a.provider ? '' : getPath(draft, 'agents.defaults.key') || '');
              const agentModels = probe[probeKeyId(agentProvider, agentKey)];
              return (
                <div className="agent-editor" key={i}>
                  <div className="agent-editor-grid four">
                    <div className="field">
                      <label className="field-label">Name</label>
                      <input className="field-input" value={a.name} onChange={e => setAgent('name', e.target.value.replace(/\s+/g, '_'))} />
                    </div>
                    <div className="field">
                      <label className="field-label">Provider</label>
                      <select className="field-input" value={a.provider || ''}
                        onChange={e => update('agents.named', named.map((x: Json, j: number) => (j === i ? { ...x, provider: e.target.value, key: '' } : x)))}>
                        <option value="">Same as default ({defaultProvider})</option>
                        {data.providers.map(p => <option key={p} value={p}>{PROVIDER_LABELS[p] || p}</option>)}
                      </select>
                    </div>
                    <div className="field">
                      <label className="field-label">Key</label>
                      {(keysMap?.[agentProvider]?.keys.length || 0) > 1 || a.key
                        ? <KeySelect provider={agentProvider} keysMap={keysMap} value={a.key || ''} onChange={k => setAgent('key', k)} />
                        : <span className="muted small key-none">Default key</span>}
                    </div>
                    <div className="field">
                      <label className="field-label">Model</label>
                      <ModelPicker value={a.model || ''} onChange={m => setAgent('model', m)} probe={agentModels}
                        placeholder={a.provider ? 'Pick a model…' : `Default (${getPath(draft, 'agents.defaults.model') || 'none'})`}
                        onRefresh={() => runKeyProbe(agentProvider, agentKey)} />
                    </div>
                  </div>
                  <LatencyTest provider={agentProvider} model={a.model || getPath(draft, 'agents.defaults.model') || ''} keyId={agentKey} />
                  <ContextLength agentName={a.name || `agent${i + 1}`} systemPrompt={a.system_prompt || ''} skills={a.skills || []}
                    provider={agentProvider} model={a.model || getPath(draft, 'agents.defaults.model') || ''} keyId={agentKey}
                    value={a.context_length || 0} onChange={v => setAgent('context_length', v)} />
                  <div className="field">
                    <label className="field-label">Short description</label>
                    <input className="field-input" value={a.description || ''} placeholder="e.g. Reviews Python code for bugs and explains fixes simply"
                      onChange={e => setAgent('description', e.target.value)} />
                  </div>
                  <div className="field">
                    <div className="field-label-row">
                      <label className="field-label">System prompt</label>
                      <button type="button" className="ghost-btn" disabled={generating !== null || !(a.name || a.description)}
                        title="Write the prompt from the name and description with the default (main) model"
                        onClick={() => generatePrompt(i, a, prompt => setAgent('system_prompt', prompt))}>
                        {generating === i ? 'Writing…' : '✨ Generate prompt'}
                      </button>
                    </div>
                    <textarea className="field-input" rows={a.system_prompt ? 8 : 3} value={a.system_prompt || ''} onChange={e => setAgent('system_prompt', e.target.value)} />
                  </div>
                  {skillChips(a.skills || [], next => setAgent('skills', next))}
                  <button type="button" className="ghost-btn danger" onClick={() => update('agents.named', named.filter((_: Json, j: number) => j !== i))}>
                    Remove agent
                  </button>
                </div>
              );
            })}
            <button type="button" className="ghost-btn" onClick={() => update('agents.named', [...named, {
              name: `agent${named.length + 1}`, provider: '', key: '', model: getPath(draft, 'agents.defaults.model') || '', system_prompt: '', description: '', skills: [], context_length: 0,
            }])}>+ Add agent</button>
          </div>
        )}

        {tab === 'Channels' && (
          <div className="settings-card">
            <h3>Messaging channels</h3>
            <p className="muted">The Telegram bot runs inside the Web UI and restarts by itself when you save. WhatsApp runs in the gateway (<code>zensynora gateway</code>) — restart it after changing those.</p>
            {tgStatus && (
              <div className="telegram-status">
                <h4>Telegram bot</h4>
                <div className="probe-row">
                  <span>Status:</span>
                  {!tgStatus.enabled ? <span className="muted">Turned off</span>
                    : !tgStatus.run_in_webui ? <span className="muted">Runs in zensynora gateway, not in the Web UI</span>
                      : !tgStatus.token_set ? <span className="muted">No bot token yet</span>
                        : <span className={botStateText(tgStatus.bot).ok ? 'probe-ok' : 'probe-err'}>{botStateText(tgStatus.bot).text}</span>}
                </div>
                {tgStatus.enabled && tgStatus.allow_from_placeholder && (
                  <div className="notice">Nobody can use the bot yet: add your user id to <b>Allowed Telegram users</b> below.</div>
                )}
                <div className="probe-row">
                  <button type="button" className="ghost-btn" onClick={testTelegram} disabled={tgTest?.loading}>
                    {tgTest?.loading ? 'Testing…' : 'Test bot'}
                  </button>
                  <button type="button" className="ghost-btn" onClick={restartTelegram}
                    disabled={tgBusy || !tgStatus.enabled || !tgStatus.run_in_webui || !tgStatus.token_set}>
                    {tgBusy ? 'Restarting…' : 'Restart bot'}
                  </button>
                  <button type="button" className="ghost-btn" onClick={sendTelegramTest}
                    disabled={tgStatus.bot?.state !== 'running'}
                    title="The bot sends a short message to every user id in Allowed Telegram users">
                    Send test message
                  </button>
                  {tgTest && !tgTest.loading && (
                    <span className={tgTest.ok ? 'probe-ok' : 'probe-err'}>
                      {tgTest.ok ? `Token works — bot @${tgTest.bot_username}${tgTest.bot_name ? ` (${tgTest.bot_name})` : ''}` : tgTest.error}
                    </span>
                  )}
                  {tgError && <span className="probe-err">{tgError}</span>}
                  {tgSent && <span className={tgSent.ok ? 'probe-ok' : 'probe-err'}>{tgSent.text}</span>}
                </div>
              </div>
            )}
            {CHANNEL_FIELDS.map(renderField)}
          </div>
        )}

        {tab === 'Features' && FEATURE_FIELDS.map(g => (
          <div className="settings-card" key={g.title}>
            <h3>{g.title}</h3>
            {g.fields.map(renderField)}
          </div>
        ))}

        {tab === 'Security' && (
          <div className="settings-card">
            <h3>Security</h3>
            {(data.security_warnings || []).map(w => <div className="notice error" key={w}>{w}</div>)}
            {SECURITY_FIELDS.map(renderField)}
          </div>
        )}

        {tab === 'Damage Control' && (
          <>
            <div className="settings-card">
              <h3>Run command</h3>
              <p className="muted">Run a diagnostic or recovery command directly from the Web UI (localhost or Admin API key required), or test what the agent shell policy allows.</p>
              <form onSubmit={e => runDamageCommand(e)}>
                <div className="field-row" style={{ marginBottom: 8 }}>
                  <input
                    className="field-input"
                    type="text"
                    value={dcCmd}
                    onChange={e => setDcCmd(e.target.value)}
                    placeholder="e.g. git status, zensynora doctor, ls"
                    aria-label="Command to run"
                  />
                  <select
                    className="field-input"
                    style={{ maxWidth: 210 }}
                    value={dcMode}
                    onChange={e => setDcMode(e.target.value as 'direct' | 'policy')}
                    aria-label="Execution mode"
                  >
                    <option value="direct">Direct operator shell</option>
                    <option value="policy">Agent shell policy check</option>
                  </select>
                  <input
                    className="field-input"
                    style={{ maxWidth: 85 }}
                    type="number"
                    min={1}
                    max={120}
                    value={dcTimeout}
                    onChange={e => setDcTimeout(Math.max(1, Math.min(120, Number(e.target.value) || 30)))}
                    title="Timeout in seconds (1–120)"
                    aria-label="Timeout seconds"
                  />
                  <button className="primary-btn" type="submit" disabled={dcBusy || !dcCmd.trim()}>
                    {dcBusy ? 'Running…' : 'Run command'}
                  </button>
                </div>
              </form>
              <div className="probe-row small" style={{ marginBottom: 8 }}>
                <span className="muted">Quick commands:</span>
                {['git status', 'zensynora doctor', 'python -V'].map(preset => (
                  <button key={preset} type="button" className="ghost-btn" disabled={dcBusy}
                    onClick={() => runDamageCommand(undefined, preset)}>
                    {preset}
                  </button>
                ))}
              </div>
              {dcResult && (
                <div style={{ marginTop: 8 }}>
                  <div className={dcResult.ok ? 'probe-ok small' : 'probe-err small'} style={{ marginBottom: 4 }}>
                    {dcResult.ok ? 'OK' : 'Failed'} · mode: {dcResult.mode} · exit {dcResult.exit_code} · {dcResult.duration_ms} ms
                  </div>
                  <pre className="field-input" style={{ whiteSpace: 'pre-wrap', maxHeight: 320, overflow: 'auto', fontFamily: 'monospace' }}>
                    {dcResult.output}
                  </pre>
                </div>
              )}
            </div>

            <div className="settings-card">
              <h3>Containment &amp; shell guardrails</h3>
              <p className="muted">Control what tools and shell commands agents are permitted to execute.</p>
              {(data.security_warnings || []).map(w => <div className="notice error" key={w}>{w}</div>)}
              {DAMAGE_CONTROL_GUARDRAILS.map(renderField)}
            </div>

            <div className="settings-card">
              <h3>Integrity, Medic &amp; recovery</h3>
              <p className="muted">Monitor file integrity, control self-update proposals, and run Doctor diagnostics.</p>
              {DAMAGE_CONTROL_RECOVERY.map(renderField)}
              <div className="probe-row" style={{ marginTop: 8 }}>
                <button type="button" className="ghost-btn" disabled={dcDoctorBusy} onClick={() => runDoctorQuick(false)}>
                  {dcDoctorBusy ? 'Checking…' : 'Run Doctor check'}
                </button>
                <button type="button" className="ghost-btn" disabled={dcDoctorBusy} onClick={() => runDoctorQuick(true)}>
                  Apply safe Doctor fixes
                </button>
                {dcDoctor?.error && <span className="probe-err">{dcDoctor.error}</span>}
                {dcDoctor?.summary && (
                  <span className="probe-ok small">
                    Doctor: {dcDoctor.summary.ok ?? 0} ok · {dcDoctor.summary.warn ?? 0} warn · {dcDoctor.summary.fail ?? 0} fail
                  </span>
                )}
              </div>
            </div>
          </>
        )}
      </div>

      <div className={`save-bar ${dirtyCount || notice ? 'visible' : ''}`}>
        {notice ? (
          <span className={notice.kind === 'ok' ? 'probe-ok' : 'probe-err'}>{notice.text}</span>
        ) : (
          <span className="muted">{dirtyCount} unsaved change{dirtyCount === 1 ? '' : 's'}</span>
        )}
        <div className="save-actions">
          <button className="ghost-btn" onClick={load} disabled={saving || !dirtyCount}>Discard</button>
          <button className="primary-btn" onClick={save} disabled={saving || !dirtyCount}>{saving ? 'Saving…' : 'Save settings'}</button>
        </div>
      </div>
    </div>
  );
};

export default SettingsView;
