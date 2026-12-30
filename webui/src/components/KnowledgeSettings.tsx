// Knowledge -> Settings: all KnowledgeConfig settings with current values,
// safe-default loader, and AI-assisted selection.
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { useAutoClear } from '../notice';

type KBSettingsMap = Record<string, unknown>;

interface KBStats {
  notes: number;
  facts: number;
  distilled_facts: number;
}

interface SettingsPayload {
  settings: KBSettingsMap;
  defaults: KBSettingsMap;
  providers: string[];
  stats?: KBStats;
}

interface AiSelectResponse {
  summary: string;
  settings: KBSettingsMap;
  why: Record<string, string>;
  rejected?: Record<string, string>;
}

type FieldKind = 'bool' | 'number' | 'text' | 'select' | 'json';

interface FieldSpec {
  key: string;
  label: string;
  kind: FieldKind;
  help?: string;
  options?: string[];
  min?: number;
  max?: number;
  step?: number;
  int?: boolean;
  skipInSafeDefaults?: boolean;
}

interface GroupSpec {
  id: string;
  title: string;
  fields: FieldSpec[];
}

const EMBEDDING_MODELS = [
  'BAAI/bge-small-en-v1.5',
  'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2',
  'BAAI/bge-base-en-v1.5',
  'BAAI/bge-large-en-v1.5',
  'sentence-transformers/paraphrase-multilingual-mpnet-base-v2',
  'intfloat/multilingual-e5-large',
];

const GROUPS: GroupSpec[] = [
  {
    id: 'core',
    title: 'Core & Storage',
    fields: [
      { key: 'enabled', label: 'Knowledge base enabled', kind: 'bool', help: 'Master switch for knowledge base indexing and recall.' },
      { key: 'knowledge_dir', label: 'Knowledge directory', kind: 'text', help: 'Folder where knowledge base markdown notes are stored.', skipInSafeDefaults: true },
      { key: 'extract_from_conversations', label: 'Extract knowledge from conversations', kind: 'bool', help: 'Agents may save useful facts from chats and tool results.' },
      { key: 'watch_files', label: 'Watch note files (live re-index)', kind: 'bool', help: 'Automatically re-index notes edited on disk.' },
      { key: 'detect_conflicts', label: 'Flag contradicting facts', kind: 'bool', help: 'Highlight conflicting facts on notes without altering text.' },
      { key: 'hub_penalty', label: 'Rank hub notes lower in context', kind: 'bool', help: 'Keep heavily linked hub notes ranked lower so specific notes surface first.' },
      { key: 'hub_degree', label: 'Hub link threshold', kind: 'number', min: 1, max: 10000, step: 1, int: true, help: 'A note is treated as a hub above this many links.' },
      { key: 'max_facts_per_note', label: 'Max facts per note', kind: 'number', min: 1, max: 1000, step: 1, int: true, help: 'Maximum facts allowed per note during strict note validation.' },
    ],
  },
  {
    id: 'recall',
    title: 'Recall & Decision',
    fields: [
      { key: 'recall_timeout_seconds', label: 'Recall time budget (seconds)', kind: 'number', min: 0.1, max: 30, step: 0.1, help: 'Max wait across word, meaning, graph, and time searches.' },
      { key: 'decision_mode', label: 'Decision strategy', kind: 'select', options: ['rules', 'local', 'rules_then_local', 'cloud', 'rules_then_cloud'], help: 'How recall evidence is reranked. Rules is the safe default.' },
      { key: 'decision_provider', label: 'Decision provider', kind: 'select', help: 'Provider used when decision strategy is local or cloud.' },
      { key: 'decision_model', label: 'Decision model', kind: 'text', help: 'Model identifier for local/cloud decision strategy.' },
      { key: 'decision_cloud_timeout_seconds', label: 'Cloud decision timeout (seconds)', kind: 'number', min: 0.1, max: 30, step: 0.1, help: 'Timeout before falling back to rules.' },
    ],
  },
  {
    id: 'semantic',
    title: 'Semantic Search, Fusion & Chunking',
    fields: [
      { key: 'embedding_model', label: 'Local semantic model', kind: 'select', options: EMBEDDING_MODELS, help: 'Changing the model re-embeds notes.' },
      { key: 'semantic_min_score', label: 'Minimum semantic similarity', kind: 'number', min: 0, max: 1, step: 0.01, help: '0 = use the model default threshold.' },
      { key: 'fusion_fts_weight', label: 'Word match weight', kind: 'number', min: 0, max: 3, step: 0.05, help: 'Weight of full-text word ranking in hybrid search.' },
      { key: 'fusion_sem_weight', label: 'Meaning match weight', kind: 'number', min: 0, max: 3, step: 0.05, help: 'Weight of semantic similarity in hybrid search.' },
      { key: 'fusion_keep_fts', label: 'Word matches kept on top', kind: 'number', min: 0, max: 10, step: 1, int: true, help: 'Top exact word matches pinned first.' },
      { key: 'chunk_chars', label: 'Chunk size (characters)', kind: 'number', min: 0, max: 4000, step: 50, int: true, help: '0 = model default. Changing re-embeds notes.' },
      { key: 'chunk_overlap', label: 'Chunk overlap (characters)', kind: 'number', min: 0, max: 1000, step: 10, int: true, help: 'Shared characters between consecutive chunks.' },
    ],
  },
  {
    id: 'decay',
    title: 'Temporal Decay & AI Tuning',
    fields: [
      { key: 'decay_half_life_days', label: 'Decay half-life (days)', kind: 'number', min: 0, max: 36500, step: 1, help: '0 = no decay. Old unused notes count half after this many days.' },
      { key: 'decay_floor', label: 'Decay lowest weight', kind: 'number', min: 0, max: 1, step: 0.05, help: 'Minimum weight for old notes.' },
      { key: 'decay_categories', label: 'Per-category half-lives (JSON)', kind: 'json', help: 'Object mapping tag/category to half-life days (0 = never decays).' },
      { key: 'decay_ai', label: 'Weekly AI decay review', kind: 'bool', help: 'Allow weekly AI review of temporal decay policy.' },
      { key: 'tuning_ai', label: 'AI & agent tuning mode', kind: 'select', options: ['suggest', 'safe'], help: 'suggest = propose changes for approval; safe = apply within safe limits.' },
    ],
  },
  {
    id: 'distill',
    title: 'Distillation',
    fields: [
      { key: 'distill', label: 'Distil facts, scenarios & persona', kind: 'bool', help: 'Local deterministic distillation into facts, scenarios, and profile.' },
      { key: 'distill_every', label: 'Distil after N changed notes', kind: 'number', min: 1, max: 100000, step: 1, int: true },
      { key: 'distill_idle_minutes', label: 'Distil after idle minutes', kind: 'number', min: 0, max: 10080, step: 1, help: '0 = only trigger by changed note count.' },
      { key: 'max_facts_total', label: 'Max distilled facts per base', kind: 'number', min: 100, max: 10000000, step: 1000, int: true, help: 'Maximum distilled facts kept per knowledge base (lowest confidence trimmed first).' },
      { key: 'max_notes_per_run', label: 'Max notes per distillation run', kind: 'number', min: 10, max: 1000000, step: 100, int: true, help: 'Notes processed per distillation batch before continuing in the next run.' },
    ],
  },
  {
    id: 'evaluate',
    title: 'Idle Evaluation',
    fields: [
      { key: 'evaluate_idle', label: 'Evaluate notes at idle time', kind: 'bool', help: 'Check notes, links, tags, and embeddings when idle.' },
      { key: 'evaluate_idle_minutes', label: 'Idle time before evaluating (minutes)', kind: 'number', min: 1, max: 10080, step: 1 },
      { key: 'evaluate_mode', label: 'Idle evaluation mode', kind: 'select', options: ['rules', 'ai'] },
      { key: 'evaluate_batch', label: 'Notes per idle-time batch', kind: 'number', min: 1, max: 100, step: 1, int: true },
    ],
  },
  {
    id: 'workloads',
    title: 'Adaptive Workloads',
    fields: [
      { key: 'adaptive_workloads', label: 'Adapt Knowledge work to hardware & UI activity', kind: 'bool', help: 'Defer heavy background work while UI is active or resources are tight.' },
      { key: 'workload_idle_seconds', label: 'UI idle time before automatic work (seconds)', kind: 'number', min: 0, max: 3600, step: 1 },
      { key: 'workload_cpu_max_pct', label: 'Maximum CPU before deferring (%)', kind: 'number', min: 1, max: 99, step: 1 },
      { key: 'workload_memory_min_gb', label: 'Minimum free RAM (GB)', kind: 'number', min: 0.1, max: 128, step: 0.1 },
      { key: 'workload_startup_delay_seconds', label: 'Startup delay between workloads (seconds)', kind: 'number', min: 0, max: 600, step: 1 },
    ],
  },
  {
    id: 'assimilation',
    title: 'Assimilation & Import',
    fields: [
      { key: 'assimilation_job_seconds', label: 'Max single assimilation duration (seconds)', kind: 'number', min: 0, max: 86400, step: 10, int: true, help: '0 = no time limit.' },
      { key: 'assimilation_max_jobs', label: 'Concurrent import/assimilation jobs', kind: 'number', min: 1, max: 16, step: 1, int: true },
      { key: 'assimilation_chunk_chars', label: 'Assimilation chunk size (chars)', kind: 'number', min: 0, max: 200000, step: 500, int: true, help: '0 = built-in default (12000).' },
      { key: 'assimilation_max_chunks', label: 'Assimilation max chunks per source', kind: 'number', min: 0, max: 2000, step: 1, int: true, help: '0 = built-in default (40).' },
      { key: 'assimilation_verify', label: 'Verify assimilation summary against sources', kind: 'bool' },
    ],
  },
  {
    id: 'usage',
    title: 'Usage Log',
    fields: [
      { key: 'usage_log', label: 'Knowledge usage log enabled', kind: 'bool', help: 'Record which agent searched, read, or wrote notes locally.' },
      { key: 'usage_retention_days', label: 'Usage log retention (days)', kind: 'number', min: 1, max: 3650, step: 1, int: true },
      { key: 'usage_max_rows', label: 'Usage log max rows', kind: 'number', min: 1000, max: 10000000, step: 1000, int: true },
    ],
  },
];

export const GearWrenchIcon: React.FC<{ size?: number }> = ({ size = 15 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" style={{ flexShrink: 0 }}>
    <circle cx="9" cy="14" r="2.6" />
    <path d="M9 9.2v1.2M9 17.6v1.2M4.2 14h1.2M12.6 14h1.2M5.6 10.6l.9.9M11.5 16.5l.9.9M12.4 10.6l-.9.9M6.5 16.5l-.9.9" />
    <path d="M14.7 6.3a4 4 0 0 0 5 5l-6.2 6.2a1.4 1.4 0 1 1-2-2l6.2-6.2a4 4 0 0 0-3-3Z" />
  </svg>
);

function formatValue(val: unknown, kind: FieldKind): string {
  if (kind === 'bool') return val ? 'On' : 'Off';
  if (kind === 'json') return JSON.stringify(val ?? {});
  if (val === null || val === undefined || val === '') return '—';
  return String(val);
}

function normalizeVal(val: unknown, kind: FieldKind): unknown {
  if (kind === 'bool') return Boolean(val);
  if (kind === 'json') return val && typeof val === 'object' ? val : {};
  if (val === null || val === undefined) return '';
  return val;
}

function valuesEqual(a: unknown, b: unknown, kind: FieldKind): boolean {
  if (kind === 'bool') return Boolean(a) === Boolean(b);
  if (kind === 'number') return Number(a) === Number(b);
  if (kind === 'json') return JSON.stringify(a ?? {}) === JSON.stringify(b ?? {});
  return String(a ?? '') === String(b ?? '');
}

const KnowledgeSettings: React.FC<{ base: string; onChanged?: () => void }> = ({ base, onChanged }) => {
  const [current, setCurrent] = useState<KBSettingsMap | null>(null);
  const [defaults, setDefaults] = useState<KBSettingsMap>({});
  const [providers, setProviders] = useState<string[]>([]);
  const [stats, setStats] = useState<KBStats | null>(null);
  const [draft, setDraft] = useState<KBSettingsMap>({});
  const [jsonText, setJsonText] = useState<Record<string, string>>({});
  const [jsonErr, setJsonErr] = useState<Record<string, string>>({});
  const [aiWhy, setAiWhy] = useState<Record<string, string>>({});
  const [aiSummary, setAiSummary] = useState<string>('');
  const [busy, setBusy] = useState<string>('');
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  useAutoClear(msg, setMsg);

  const applyDraft = useCallback((settings: KBSettingsMap) => {
    setDraft({ ...settings });
    setJsonText({ decay_categories: JSON.stringify(settings.decay_categories ?? {}, null, 0) });
    setJsonErr({});
  }, []);

  const load = useCallback(async () => {
    try {
      const r = await api<SettingsPayload>(`/api/knowledge/settings?base=${encodeURIComponent(base)}`);
      setCurrent(r.settings);
      setDefaults(r.defaults);
      setProviders(r.providers || []);
      setStats(r.stats || null);
      applyDraft(r.settings);
    } catch (e) {
      setMsg({ ok: false, text: (e as Error).message });
    }
  }, [applyDraft, base]);

  useEffect(() => { void load(); }, [load]);

  const changedKeys = useMemo(() => {
    if (!current) return [];
    const out: string[] = [];
    for (const g of GROUPS) {
      for (const f of g.fields) {
        if (!valuesEqual(draft[f.key], current[f.key], f.kind)) out.push(f.key);
      }
    }
    return out;
  }, [current, draft]);

  const dirty = changedKeys.length > 0;
  const hasJsonError = Object.values(jsonErr).some(Boolean);

  const loadSafeDefaults = () => {
    if (!current) return;
    const next: KBSettingsMap = { ...draft };
    let count = 0;
    for (const g of GROUPS) {
      for (const f of g.fields) {
        if (f.skipInSafeDefaults) continue;
        if (f.key in defaults) {
          next[f.key] = defaults[f.key];
          if (!valuesEqual(defaults[f.key], current[f.key], f.kind)) count++;
        }
      }
    }
    setAiSummary('');
    setAiWhy({});
    applyDraft(next);
    setMsg({
      ok: true,
      text: count > 0
        ? `Loaded safe default values (${count} setting${count === 1 ? '' : 's'} differ from current). Click Save to apply.`
        : 'All settings already match the safe defaults.',
    });
  };

  const runAiSelect = async () => {
    setBusy('ai');
    setMsg(null);
    try {
      const r = await api<AiSelectResponse>(`/api/knowledge/settings/ai-select?base=${encodeURIComponent(base)}`, {
        method: 'POST',
      });
      const chosen = r.settings || {};
      const next: KBSettingsMap = { ...draft, ...chosen };
      applyDraft(next);
      setAiWhy(r.why || {});
      setAiSummary(r.summary || 'AI selected settings loaded into the form.');
      const changed = Object.keys(chosen).length;
      setMsg({
        ok: true,
        text: changed > 0
          ? `AI selected ${changed} setting${changed === 1 ? '' : 's'}. Review below and click Save to apply.`
          : 'AI recommends keeping your current settings.',
      });
    } catch (e) {
      setMsg({ ok: false, text: (e as Error).message });
    } finally {
      setBusy('');
    }
  };

  const save = async () => {
    if (!current || !dirty || hasJsonError) return;
    setBusy('save');
    setMsg(null);
    try {
      const changes: Record<string, unknown> = {};
      for (const key of changedKeys) {
        const spec = GROUPS.flatMap(g => g.fields).find(f => f.key === key);
        let val = draft[key];
        if (spec?.kind === 'bool') val = Boolean(val);
        else if (spec?.kind === 'number') {
          const n = Number(val);
          if (!Number.isFinite(n)) throw new Error(`${spec.label}: enter a valid number.`);
          val = spec.int ? Math.round(n) : n;
        }
        changes[`knowledge.${key}`] = val;
      }
      await api('/api/settings', { method: 'PUT', body: JSON.stringify({ changes }) });
      setAiWhy({});
      setAiSummary('');
      await load();
      onChanged?.();
      setMsg({ ok: true, text: `Saved ${changedKeys.length} knowledge base setting${changedKeys.length === 1 ? '' : 's'}.` });
    } catch (e) {
      setMsg({ ok: false, text: (e as Error).message });
    } finally {
      setBusy('');
    }
  };

  if (!current) return <div className="kb-empty">{msg ? msg.text : 'Loading settings…'}</div>;

  return (
    <div className="kt">
      <div className="settings-card kt-head">
        <div className="card-head">
          <h3><GearWrenchIcon size={18} /> Knowledge base settings</h3>
          <div className="row-actions">
            <button type="button" className="ghost-btn" disabled={!!busy} onClick={loadSafeDefaults}
              title="Load the built-in safe default values into the form">
              Load default (safe options)
            </button>
            <button type="button" className="primary-btn" disabled={!!busy} onClick={runAiSelect}
              title="Ask the configured LLM to choose settings tailored to this knowledge base">
              {busy === 'ai' ? 'Thinking…' : '🤖 AI select'}
            </button>
          </div>
        </div>
        <p className="muted small">
          View and change every Knowledge Base setting. Changes are staged here until you click <b>Save</b>.
        </p>
        {stats && (
          <div className="kb-stats">
            <span>Notes: <b>{stats.notes.toLocaleString()}</b></span>
            <span>Facts: <b>{stats.facts.toLocaleString()}</b></span>
            <span>
              Distilled facts: <b>{stats.distilled_facts.toLocaleString()}</b>
              {' / '}
              <b>{Number(current.max_facts_total ?? 50000).toLocaleString()}</b> max
            </span>
            <span>Max notes/run: <b>{Number(current.max_notes_per_run ?? 5000).toLocaleString()}</b></span>
            <span>Max facts/note: <b>{Number(current.max_facts_per_note ?? 10).toLocaleString()}</b></span>
          </div>
        )}
        {msg && <div className={`notice ${msg.ok ? '' : 'error'}`} role="status">{msg.text}</div>}
        {aiSummary && (
          <div className="notice">
            <b>🤖 AI selection:</b> {aiSummary}
          </div>
        )}
        <div className="save-actions">
          {dirty && (
            <button type="button" className="ghost-btn" disabled={!!busy} onClick={() => { applyDraft(current); setAiWhy({}); setAiSummary(''); }}>
              Discard changes
            </button>
          )}
          <button type="button" className="primary-btn" disabled={!dirty || hasJsonError || !!busy} onClick={save}>
            {busy === 'save' ? 'Saving…' : `Save${dirty ? ` (${changedKeys.length})` : ''}`}
          </button>
        </div>
      </div>

      <div className="kbs-grid">
        {GROUPS.map(g => (
          <div className="settings-card" key={g.id}>
            <h4>{g.title}</h4>
            {g.fields.map(f => {
              const curVal = current[f.key];
              const defVal = defaults[f.key];
              const val = draft[f.key];
              const isDirty = !valuesEqual(val, curVal, f.kind);
              const isNotDefault = !f.skipInSafeDefaults && f.key in defaults && !valuesEqual(val, defVal, f.kind);
              const why = aiWhy[f.key];

              const selectOpts = f.key === 'decision_provider'
                ? Array.from(new Set([...(providers.length ? providers : ['ollama']), String(val || 'ollama')]))
                : (f.options || []);
              if (f.key === 'embedding_model' && val && !selectOpts.includes(String(val))) {
                selectOpts.push(String(val));
              }

              return (
                <div className="field kt-field" key={f.key}>
                  <label className="field-label" htmlFor={`kbs-${f.key}`}>
                    {f.label}
                    {isDirty && <span className="badge kt-warn">modified</span>}
                  </label>
                  <div className="field-row">
                    {f.kind === 'bool' && (
                      <label className="kb-check">
                        <input id={`kbs-${f.key}`} type="checkbox" checked={Boolean(val)}
                          onChange={e => setDraft({ ...draft, [f.key]: e.target.checked })} />
                        <span>{val ? 'Enabled' : 'Disabled'}</span>
                      </label>
                    )}
                    {f.kind === 'number' && (
                      <input id={`kbs-${f.key}`} className="field-input narrow" type="number"
                        min={f.min} max={f.max} step={f.step ?? 1}
                        value={normalizeVal(val, 'number') as string | number}
                        onChange={e => setDraft({ ...draft, [f.key]: e.target.value })} />
                    )}
                    {f.kind === 'text' && (
                      <input id={`kbs-${f.key}`} className="field-input" type="text"
                        value={String(val ?? '')}
                        onChange={e => setDraft({ ...draft, [f.key]: e.target.value })} />
                    )}
                    {f.kind === 'select' && (
                      <select id={`kbs-${f.key}`} className="field-input" value={String(val ?? '')}
                        onChange={e => setDraft({ ...draft, [f.key]: e.target.value })}>
                        {selectOpts.map(opt => <option key={opt} value={opt}>{opt}</option>)}
                      </select>
                    )}
                    {f.kind === 'json' && (
                      <input id={`kbs-${f.key}`} className="field-input" type="text"
                        value={jsonText[f.key] ?? JSON.stringify(val ?? {})}
                        onChange={e => {
                          const raw = e.target.value;
                          setJsonText({ ...jsonText, [f.key]: raw });
                          try {
                            const parsed = JSON.parse(raw || '{}');
                            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
                              throw new Error('Must be a JSON object, e.g. {"news": 30}');
                            }
                            setJsonErr({ ...jsonErr, [f.key]: '' });
                            setDraft({ ...draft, [f.key]: parsed });
                          } catch (err) {
                            setJsonErr({ ...jsonErr, [f.key]: (err as Error).message });
                          }
                        }} />
                    )}
                    {isNotDefault && (
                      <button type="button" className="link-btn"
                        onClick={() => {
                          const next = { ...draft, [f.key]: defVal };
                          setDraft(next);
                          if (f.kind === 'json') {
                            setJsonText({ ...jsonText, [f.key]: JSON.stringify(defVal ?? {}) });
                            setJsonErr({ ...jsonErr, [f.key]: '' });
                          }
                        }}>
                        default {formatValue(defVal, f.kind)}
                      </button>
                    )}
                  </div>
                  {jsonErr[f.key] && <span className="muted small" style={{ color: '#f85149' }}>{jsonErr[f.key]}</span>}
                  <span className="field-help">
                    Current: <code>{formatValue(curVal, f.kind)}</code>
                    {!f.skipInSafeDefaults && f.key in defaults ? ` · Safe default: ${formatValue(defVal, f.kind)}` : ''}
                    {f.help ? ` — ${f.help}` : ''}
                  </span>
                  {why && <span className="field-help">🤖 {why}</span>}
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
};

export default KnowledgeSettings;
