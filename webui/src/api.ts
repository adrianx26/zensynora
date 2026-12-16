// Shared helpers for talking to the ZenSynora backend.
import { recordPerformance } from './performance';

export function getApiBase(): string {
  const { protocol, hostname, port } = window.location;
  // Vite dev server (5173) → backend on 8000; otherwise same origin.
  const apiPort = port === '5173' || port === '' ? '8000' : port;
  return `${protocol}//${hostname}:${apiPort}`;
}

export function getWsBase(): string {
  const { protocol, hostname, port } = window.location;
  const wsProtocol = protocol === 'https:' ? 'wss:' : 'ws:';
  const apiPort = port === '5173' || port === '' ? '8000' : port;
  return `${wsProtocol}//${hostname}:${apiPort}`;
}

const ADMIN_KEY = 'zensynora_admin_key';
/** Fired on window when the admin key changes, so data loaded without it is fetched again. */
export const ADMIN_KEY_EVENT = 'zensynora-admin-key';

export function getAdminKey(): string {
  try { return sessionStorage.getItem(ADMIN_KEY) || ''; } catch { return ''; }
}

export function setAdminKey(key: string) {
  try {
    if (key) sessionStorage.setItem(ADMIN_KEY, key);
    else sessionStorage.removeItem(ADMIN_KEY);
  } catch { /* ignore */ }
  window.dispatchEvent(new Event(ADMIN_KEY_EVENT));
}

export function authHeaders(contentType = false): Record<string, string> {
  const headers: Record<string, string> = { 'X-ZenSynora-UI': '1' };
  if (contentType) headers['Content-Type'] = 'application/json';
  const key = getAdminKey();
  if (key) headers['X-API-Key'] = key;
  return headers;
}

export async function websocketUrl(path: string): Promise<string> {
  const { ticket } = await api<{ ticket: string }>('/api/ws-ticket', { method: 'POST' });
  const separator = path.includes('?') ? '&' : '?';
  return `${getWsBase()}${path}${separator}ticket=${encodeURIComponent(ticket)}`;
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export interface ApiRequestInit extends RequestInit {
  /** Abort an interactive read if the backend does not answer in this many ms. */
  timeoutMs?: number;
}

export async function api<T = unknown>(path: string, init: ApiRequestInit = {}): Promise<T> {
  // 2026-10-27: marks requests from this UI; rule and code approvals need it.
  const headers = authHeaders(true);
  const { timeoutMs, signal, ...requestInit } = init;
  const controller = new AbortController();
  const started = performance.now();
  const tracked = path.startsWith('/api/knowledge');
  let status = 0;
  let timedOut = false;
  const forwardAbort = () => controller.abort(signal?.reason);
  if (signal) {
    if (signal.aborted) forwardAbort();
    else signal.addEventListener('abort', forwardAbort, { once: true });
  }
  const timer = timeoutMs
    ? window.setTimeout(() => { timedOut = true; controller.abort(new Error('Request timed out')); }, timeoutMs)
    : null;
  try {
    const res = await fetch(`${getApiBase()}${path}`, {
      ...requestInit,
      signal: controller.signal,
      headers: { ...headers, ...(requestInit.headers as Record<string, string> | undefined) },
    });
    status = res.status;
    if (!res.ok) {
      if (res.status === 304) return undefined as T;
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
      } catch { /* ignore */ }
      throw new ApiError(res.status, detail);
    }
    if (res.status === 204) return undefined as T;
    const parseStarted = performance.now();
    const body = await res.json() as T;
    if (tracked) recordPerformance('api.json_parse', performance.now() - parseStarted, { path, bytes: res.headers.get('content-length') || 0 });
    return body;
  } catch (error) {
    if (timedOut) throw new ApiError(408, `The request took too long. Try again; the page is still responsive.`);
    throw error;
  } finally {
    if (tracked) recordPerformance('api.request', performance.now() - started, { path, status });
    if (timer !== null) window.clearTimeout(timer);
    signal?.removeEventListener('abort', forwardAbort);
  }
}

/** Download a file from the backend (sends the admin key, like api()). 2026-10-31 */
export async function downloadFile(path: string, fallbackName: string): Promise<void> {
  const headers: Record<string, string> = { 'X-ZenSynora-UI': '1' };
  const key = getAdminKey();
  if (key) headers['X-API-Key'] = key;
  const res = await fetch(`${getApiBase()}${path}`, { headers });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
    } catch { /* ignore */ }
    throw new ApiError(res.status, detail);
  }
  const m = /filename="([^"]+)"/.exec(res.headers.get('content-disposition') || '');
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement('a');
  a.href = url;
  a.download = m ? m[1] : fallbackName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** Result of POST /api/transfer/import (tools and skills from a file). */
export interface ImportResult {
  imported: { kind: 'tool' | 'skill'; name: string; enabled?: boolean; loaded?: boolean; replaced?: boolean; problem?: string | null }[];
  skipped: { kind: 'tool' | 'skill'; name: string; reason: string }[];
}

export interface ProbeResult {
  ok: boolean;
  models: string[];
  error?: string;
  latency_ms?: number;
  url?: string;
}

export interface SystemHealth {
  llm: { provider: string; model: string; ok: boolean; error?: string | null; latency_ms?: number | null; model_available?: boolean | null };
  knowledge: { ok: boolean; entities?: number; observations?: number; relations?: number; error?: string };
  mcp: { enabled: boolean; servers: number };
  swarm: { enabled: boolean };
  channels: { telegram: boolean; whatsapp: boolean };
  // Telegram bot inside the Web UI: "running @name" | "stopped" | "starting" | "conflict" | "error"
  telegram_bot?: string | null;
  tools: number;
  config_file_exists: boolean;
  websocket_clients: number;
  version?: string;
  /** v0.7.2: set when a newer version was installed than the one this server runs. */
  update_installed?: { running: string; installed: string; folder: string } | null;
}

// ── v0.7.1: channels, jobs, models, backups, medic proposals ─────────────────

export interface Channel {
  id: string;
  name: string;
  kind: 'channel' | 'dm';
  topic: string;
  members: string[];
  reply_mode: 'lead' | 'all' | 'parallel';
  last_text?: string;
  last_id?: number | null;
  orphan?: boolean; // v0.7.5: DM whose agent was deleted
}

/** A stored chat message. role "event" = agent-to-agent activity (meta.type says which). */
export interface ChatMsg {
  id: number;
  channel_id: string;
  role: 'user' | 'agent' | 'system' | 'event';
  sender: string;
  text: string;
  meta: Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
  created: number;
}

export interface AgentInfo {
  name: string;
  model: string;
  provider?: string;
  description?: string;
  system_prompt?: string;
}

export interface Job {
  id: string;
  uid?: string;
  doctor_managed?: boolean;
  doctor_recovery?: boolean;
  doctor_auto_workflow?: boolean;
  recovery_attempts?: number;
  recovery_timeout_s?: number;
  recovery_state?: string;
  planning_state?: string;
  parent_job_id?: string;
  team_agents?: string[];
  doctor_plan?: {
    id?: string; agent?: string; team_agents?: string[]; reason?: string; fallback_reason?: string;
    tools?: string[]; requires_approval?: boolean;
    ai_finish?: boolean; supervisors?: string[]; mindy_reason?: string; skills?: string[];
    subtasks?: { name: string; prompt: string; agents: string[] }[];
  };
  name: string;
  prompt: string;
  agent: string;
  schedule: 'manual' | 'once' | 'interval' | 'daily' | 'weekly';
  every_minutes: number;
  at_time: string;
  days: string;
  run_at: number | null;
  enabled: boolean;
  channel_id: string;
  success_criteria: string;
  auto_evaluate: boolean;
  fresh_context: boolean;
  timeout_s: number;
  retries: number;
  on_failure?: '' | 'diagnose' | 'fix'; // v0.7.5: what the medic does when a run fails
  max_steps?: number;                    // v0.7.5: tool rounds per run
  context_runs?: number;                 // prior finished runs shown to the agent as context (0 = off)
  insight_notes?: boolean;               // v0.8.5: save knowledge-base notes from run insights (opt-in)
  insight_profile?: boolean;             // v0.8.5: propose profile updates from run insights (opt-in)
  created_by: string;
  next_run: number | null;
  last_run: number | null;
  last_status: string;
  running?: boolean;
  stats?: { runs: number; success_rate: number | null; avg_score: number | null; avg_ms: number | null; agents?: string[] };
}

export interface JobRun {
  id: number;
  uid?: string;
  agent?: string;
  parent_run_id?: number | null;
  task_hash?: string;
  input_hash?: string;
  execution_prompt?: string;
  job_id: string;
  kind: 'run' | 'bench' | 'step';
  trigger: string;
  status: 'running' | 'ok' | 'error' | 'timeout' | 'cancelled' | 'interrupted' | 'blocked';
  started: number;
  finished: number | null;
  ms: number | null;
  provider: string;
  model: string;
  output: string;
  error: string;
  score: number | null;
  evaluation: Record<string, any> | null; // eslint-disable-line @typescript-eslint/no-explicit-any
  attempt: number;
  diagnosis?: Diagnosis | null;
}

/** The medic's look at a failed run (v0.7.5). */
export interface Diagnosis {
  cause: string;
  category: string;
  explanation: string;
  job_changes: Partial<Pick<Job, 'prompt' | 'agent' | 'timeout_s' | 'retries' | 'max_steps' | 'success_criteria' | 'fresh_context'>>;
  current?: Record<string, unknown>;
  manual_steps: string[];
  code_fix_needed: boolean;
  confidence: number;
  by?: string;
  note?: string;
  applied?: boolean;
  rerun_id?: number;
}

// key: id of one of the provider's API keys (missing / '' = its default key)
export interface ModelChoice { provider: string; model: string; key?: string }

// v0.7.5: several API keys per provider (secrets are never sent to the browser)
export interface ProviderKeyInfo { id: string; label: string; set: boolean; used_by: string[] }
export type ProviderKeysMap = Record<string, { rotate_keys: boolean; keys: ProviderKeyInfo[] }>;

export interface ModelsOverview {
  default: ModelChoice;
  rotation: { enabled: boolean; strategy: 'fallback' | 'round_robin'; entries: ModelChoice[] };
  providers: { name: string; label: string; local: boolean; custom: boolean; configured: boolean }[];
  keys?: ProviderKeysMap;
}

export interface BackupInfo {
  name: string;
  progress_warning?: string;
  bytes: number;
  mtime: number;
  created?: string;
  label?: string;
  files?: Record<string, number>;
  error?: string;
  note?: string;
  version?: string;
  parts?: string[];
  valid?: boolean;
}

export interface Proposal {
  id: string;
  title: string;
  reason: string;
  author: string;
  status: 'pending' | 'approved' | 'applying' | 'applied' | 'failed' | 'rejected';
  risk: 'low' | 'high';
  created: number;
  updated?: number;
  files?: Record<string, string>;
  diff?: string;
  notes?: string[];
  history?: { at: number; action: string; by: string; note?: string }[];
  result?: { ok: boolean; note: string; log: string; log_tail: string };
}

/** "3 min ago" style, for timestamps in seconds. */
export function ago(ts?: number | null): string {
  if (!ts) return '—';
  const s = Math.round(Date.now() / 1000 - ts);
  const future = s < 0;
  const a = Math.abs(s);
  const txt = a < 60 ? `${a}s` : a < 3600 ? `${Math.round(a / 60)} min` : a < 86400 ? `${Math.round(a / 3600)} h` : `${Math.round(a / 86400)} d`;
  return future ? `in ${txt}` : `${txt} ago`;
}

export function fmtTime(ts?: number | null): string {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleString();
}

export function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}
