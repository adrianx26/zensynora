// Knowledge base import dialog (KB phase 5, 2026-10-24): read a web page, a
// GitHub repository or a local file/folder into linked notes ("assimilate"),
// or upload an export (ChatGPT, Claude.ai, MCP memory, Markdown/Obsidian zip,
// a document). Work runs as a background job on the server; this dialog polls
// /api/knowledge/import/{id} and shows the notes it made.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';

export interface KnowledgeImportProps {
  base: string;
  open: boolean;
  onClose: () => void;
  /** Called after a run that saved notes (refresh the graph / list). */
  onDone: () => void;
  /** Optional: open a note in the Knowledge page's side panel. */
  onOpenNote?: (permalink: string) => void;
  /** Which tab to show when the dialog opens (2026-11-29: the page has a
   *  dedicated Assimilation button, so it opens straight on that tab). */
  initialTab?: Tab;
  /** Called when an assimilation job starts, so the page can show its progress
   *  while the panel is closed (2026-11-29). */
  onStarted?: (jobId: string, items: number) => void;
}

interface ImportNote { permalink: string; title: string; action: 'created' | 'updated' | 'unchanged' | 'kept' }
interface ImportResult {
  base: string;
  source: string;
  kind: string;
  created: number;
  updated: number;
  unchanged: number;
  /** Notes changed by hand since the import: left as they were. */
  kept?: number;
  notes: ImportNote[];
  overview: { permalink: string; title: string } | null;
  diagram: string;
  errors: string[];
  skipped: string[];
  stopped: string;
  duration: number;
}
interface ImportJob {
  id: string;
  kind?: string;
  status: 'running' | 'done' | 'error' | 'stopped';
  progress: string;
  error: string;
  elapsed: number;
  result: ImportResult | null;
  estimate?: { duration_ms: number; memory_mb: number; network: boolean; model: boolean };
}

/** Result of an assimilation run (deep research on a topic). */
interface AssimilationResult {
  base: string;
  request: string;
  scope: string;
  questions: string[];
  pages: { url: string; title: string; created: number; updated: number; unchanged: number; notes: string[] }[];
  overview: string;
  created: number;
  updated: number;
  unchanged: number;
  skipped: string[];
  errors: string[];
  stopped: string;
  duration: number;
  /** 2026-12-01: the subject the model resolved, and the choices when the
   *  words can mean several clearly different things. */
  topic?: string;
  candidates?: { name: string; description: string }[];
  ambiguous?: boolean;
  needs_clarification?: boolean;
  crawl_depth?: number;
  crawl_levels?: { level: number; count?: number; items: {
    url: string; parent?: string; status: string; reason?: string; discovered_urls?: string[]
  }[] }[];
}

interface CrawlManifest {
  id: string;
  source: string;
  depth: number;
  status: string;
  updated: string;
}

type Tab = 'link' | 'upload' | 'assimilate';
const KINDS: { value: string; label: string; hint: string }[] = [
  { value: 'auto', label: 'Detect automatically', hint: 'Recognises the exports below and documents.' },
  { value: 'chatgpt', label: 'ChatGPT export', hint: 'The .zip from ChatGPT → Settings → Data controls → Export (or its conversations.json).' },
  { value: 'claude', label: 'Claude.ai export', hint: 'The .zip from Claude.ai → Settings → Privacy → Export data (conversations and projects).' },
  { value: 'mcp_memory', label: 'MCP memory file', hint: 'memory.json / .jsonl of the MCP memory server: entities become notes, relations links.' },
  { value: 'markdown', label: 'Markdown folder (zip)', hint: 'A zipped folder of .md notes, e.g. an Obsidian vault. Copied into imported/<name>/; nothing is overwritten.' },
  { value: 'document', label: 'Document', hint: 'PDF, Word, PowerPoint, Excel, OpenDocument, RTF, EPUB/MOBI e-book, email (.eml/.mbox/.msg), subtitles, media, text, Markdown, HTML, CSV, JSON or an image.' },
];
const MAX_UPLOAD_MB = 200;
// 2026-12-01: one upload may carry a selection of files (the server's limit).
const MAX_UPLOAD_FILES = 50;
const LISTED = 30;

// 2026-11-29: the dialog is a floating panel, not a modal. It used to cover
// the whole page with a dark overlay and refuse to close while a job ran, so
// the Web UI was blocked until the run finished. Now the page stays usable:
// the panel can be moved out of the way and closed at any time, and the job
// keeps running on the server.
const overlay: React.CSSProperties = {
  position: 'fixed', right: 24, bottom: 24, zIndex: 1000,
  display: 'flex', alignItems: 'flex-end', justifyContent: 'flex-end', padding: 0,
  pointerEvents: 'none',
};
const dialog: React.CSSProperties = {
  width: 'min(640px, calc(100vw - 48px))', maxHeight: 'calc(100vh - 48px)', overflowY: 'auto',
  background: 'var(--bg-color)', border: '1px solid var(--panel-border)', borderRadius: 12,
  padding: 20, display: 'flex', flexDirection: 'column', gap: 12,
  boxShadow: '0 12px 40px rgba(0,0,0,0.45)', pointerEvents: 'auto',
};
const row: React.CSSProperties = { display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' };
const pre: React.CSSProperties = {
  whiteSpace: 'pre-wrap', fontSize: '0.78rem', maxHeight: 220, overflow: 'auto', margin: 0,
  padding: 10, borderRadius: 8, border: '1px solid var(--panel-border)', background: 'rgba(128,128,128,0.06)',
};

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** 2026-12-01: the subject can mean several things — let the user pick one.
 *  Picking runs the same request again with the chosen subject. */
const ClarifySubject: React.FC<{
  result: AssimilationResult;
  onPick: (name: string) => void;
  busy: boolean;
}> = ({ result, onPick, busy }) => (
  <div className="notice" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
    <div>
      <b>Which “{result.request}” do you mean?</b>
      <div className="muted small">
        The words can name several different subjects, so nothing was researched yet.
        Pick one to continue.
      </div>
    </div>
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      {(result.candidates || []).map((c, i) => (
        <button key={i} type="button" className="chip" disabled={busy}
          style={{ textAlign: 'left', whiteSpace: 'normal' }}
          onClick={() => onPick(c.name)} title={c.description || c.name}>
          <b>{c.name}</b>
          {c.description && <span className="muted small"> — {c.description}</span>}
        </button>
      ))}
    </div>
  </div>
);

/** 2026-12-01: a multi-file upload reports one run per file. */
interface ImportBatch {
  batch: true;
  count: number;
  runs: ImportResult[];
  created: number;
  updated: number;
  unchanged: number;
  success: boolean;
  failed: string[];
}

/** What a multi-file upload did: every file, with its own counts and problems. */
const ImportBatchSummary: React.FC<{
  result: ImportBatch;
  noteLink: (n: { permalink: string; title: string }) => React.ReactNode;
}> = ({ result, noteLink }) => (
  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
    <div className="notice">
      ✅ {result.created} created · {result.updated} updated · {result.unchanged} unchanged
      <span className="muted small"> ({result.count} file(s))</span>
      {result.failed.length > 0 && (
        <div className="small">Failed: {result.failed.slice(0, 5).join(', ')}</div>
      )}
    </div>
    {result.runs.map((r, i) => (
      <details key={i} open={result.runs.length <= 3}>
        <summary className="small">
          {r.source || `file ${i + 1}`} — {r.created} new, {r.updated} updated
          {r.errors.length > 0 && <span className="probe-err"> · {r.errors.length} problem(s)</span>}
        </summary>
        {r.overview && <div className="small"><b>Overview:</b> {noteLink(r.overview)}</div>}
        {r.notes.length > 0 && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {r.notes.filter(n => n.permalink !== r.overview?.permalink).slice(0, LISTED).map(n => (
              <span key={n.permalink} className="small">{noteLink(n)}</span>
            ))}
            {r.notes.length > LISTED + 1 && (
              <span className="muted small">… and {r.notes.length - LISTED - 1} more</span>
            )}
          </div>
        )}
        {r.stopped && <div className="small">Stopped early: {r.stopped}.</div>}
        {r.skipped.length > 0 && (
          <details>
            <summary className="small">Left out ({r.skipped.length})</summary>
            <ul className="small" style={{ margin: 0 }}>{r.skipped.slice(0, 20).map((x, k) => <li key={k}>{x}</li>)}</ul>
          </details>
        )}
        {r.errors.length > 0 && (
          <ul className="small" style={{ margin: 0 }}>{r.errors.slice(0, 20).map((x, k) => <li key={k}>{x}</li>)}</ul>
        )}
      </details>
    ))}
  </div>
);

/** What an assimilation run did: the questions, the pages read and the overview note. */
const AssimilationSummary: React.FC<{
  result: AssimilationResult;
  noteLink: (n: { permalink: string; title: string }) => React.ReactNode;
}> = ({ result, noteLink }) => (
  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
    <div className="notice">
      ✅ {result.created} created · {result.updated} updated · {result.unchanged} unchanged
      <span className="muted small"> ({result.pages.length} page(s), {Math.round(result.duration)} s)</span>
      {result.topic && <div className="small">Subject: {result.topic}</div>}
      {result.scope && <div className="small">Scope: {result.scope}</div>}
      {result.stopped && <div className="small">Stopped early: {result.stopped}.</div>}
    </div>
    {result.overview && <div><b>Overview:</b> {noteLink({ permalink: result.overview, title: result.overview })}</div>}
    {result.questions.length > 0 && (
      <details open>
        <summary className="small">Questions researched ({result.questions.length})</summary>
        <ul className="small" style={{ margin: 0 }}>{result.questions.map((q, i) => <li key={i}>{q}</li>)}</ul>
      </details>
    )}
    {result.pages.length > 0 && (
      <details open>
        <summary className="small">Sources read ({result.pages.length})</summary>
        <ul className="small" style={{ margin: 0 }}>
          {result.pages.map((p, i) => (
            <li key={i}>
              <a href={p.url} target="_blank" rel="noreferrer">{p.title || p.url}</a>
              {' — '}{p.created} new, {p.updated} updated
            </li>
          ))}
        </ul>
      </details>
    )}
    {(result.crawl_levels?.length ?? 0) > 0 && (
      <details open>
        <summary className="small">Crawl levels (depth {result.crawl_depth ?? 0})</summary>
        {Array.from({ length: Math.min(3, result.crawl_depth ?? 0) + 1 }, (_, levelNumber) => {
          const level = result.crawl_levels?.find(item => item.level === levelNumber);
          if (!level) return <div key={levelNumber} className="small"><b>Level {levelNumber} — not reached</b></div>;
          return (
            <div key={level.level} className="small">
              <b>Level {level.level} ({level.count ?? level.items.length} found, {level.items.length} attempted)</b>
              <ul style={{ marginTop: 4 }}>
                {level.items.map((item, i) => (
                  <li key={`${level.level}-${i}`}>
                    <a href={item.url} target="_blank" rel="noreferrer">{item.url}</a>
                    {' — '}{item.status}
                    {item.reason ? `: ${item.reason}` : ''}
                  </li>
                ))}
              </ul>
            </div>
          );
        })}
      </details>
    )}
    {result.skipped.length > 0 && (
      <details>
        <summary className="small">Left out ({result.skipped.length})</summary>
        <ul className="small" style={{ margin: 0 }}>{result.skipped.slice(0, 40).map((s, i) => <li key={i}>{s}</li>)}</ul>
      </details>
    )}
    {result.errors.length > 0 && (
      <details open>
        <summary className="small">Problems ({result.errors.length})</summary>
        <ul className="small" style={{ margin: 0 }}>{result.errors.slice(0, 40).map((s, i) => <li key={i}>{s}</li>)}</ul>
      </details>
    )}
  </div>
);

const KnowledgeImport: React.FC<KnowledgeImportProps> = ({ base, open, onClose, onDone, onOpenNote, initialTab = 'link', onStarted }) => {
  const [tab, setTab] = useState<Tab>(initialTab);
  const [source, setSource] = useState('');
  const [maxNotes, setMaxNotes] = useState(40);
  const [request, setRequest] = useState('');
  const [crawlDepth, setCrawlDepth] = useState(1);
  const [duration, setDuration] = useState('');
  const [unlimited, setUnlimited] = useState(false);
  const [manifests, setManifests] = useState<CrawlManifest[]>([]);
  const [manifestsLoaded, setManifestsLoaded] = useState(false);
  const [manifestsError, setManifestsError] = useState('');
  const [kind, setKind] = useState('auto');
  // 2026-12-01: the picker takes a selection — several files are imported in
  // one job, each on its own.
  const [files, setFiles] = useState<File[]>([]);
  const [jobId, setJobId] = useState<string | null>(null);
  const [job, setJob] = useState<ImportJob | null>(null);
  const [error, setError] = useState('');
  const [starting, setStarting] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const doneRef = useRef<string | null>(null);

  const running = starting || job?.status === 'running';
  // 2026-11-29: one request per line runs as a batch.
  const batchCount = request.split('\n').map(l => l.trim()).filter(Boolean).length;

  // Poll the job while it runs.
  useEffect(() => {
    if (!jobId) return;
    let stopped = false;
    let controller: AbortController | null = null;
    let timer: number | undefined;
    const poll = async () => {
      try {
        controller?.abort();
        controller = new AbortController();
        const j = await api<ImportJob>(
          `/api/knowledge/import/${encodeURIComponent(jobId)}`,
          { signal: controller.signal, timeoutMs: 10000 },
        );
        if (stopped) return;
        setJob(j);
        if (j.status !== 'running') {
          stopped = true;
          if (j.status === 'done' && doneRef.current !== j.id) {
            doneRef.current = j.id;
            onDone();
          }
          return;
        }
      } catch (e) {
        if (!stopped && (e as Error).name !== 'AbortError') setError(errorText(e));
      }
      if (!stopped) timer = window.setTimeout(poll, 1000);
    };
    void poll();
    return () => { stopped = true; controller?.abort(); if (timer !== undefined) window.clearTimeout(timer); };
  }, [jobId, onDone]);

  const close = useCallback(() => {
    // 2026-11-29: closing never waits for the job. The job runs on the server
    // and its result is shown in the Knowledge page's job list, so the dialog
    // can always be dismissed (it used to refuse while a run was active, which
    // blocked the whole page).
    setJob(null); setJobId(null); setError(''); setFiles([]);
    setSource(''); setRequest('');   // a new open starts empty (it used to keep the last URL)
    if (fileRef.current) fileRef.current.value = '';
    onClose();
  }, [onClose]);
  // The page passes a new onClose on every render, so `close` changes on every
  // render. Effects must not depend on it: doing so re-ran the reset below on
  // each keystroke and wiped what the user was typing.
  const closeRef = useRef(close);
  closeRef.current = close;

  // Reset once per open (not on every render).
  useEffect(() => {
    if (!open) return;
    setJob(null); setJobId(null); setError(''); setFiles([]);
    setSource(''); setRequest('');
    if (fileRef.current) fileRef.current.value = '';
  }, [open]);

  // The page's Import / Assimilation buttons pick the tab.
  useEffect(() => { if (open) setTab(initialTab); }, [open, initialTab]);
  useEffect(() => {
    if (!open || tab !== 'assimilate') return;
    let live = true;
    setManifests([]);
    setManifestsLoaded(false);
    setManifestsError('');
    api<{ manifests: CrawlManifest[] }>(
      `/api/knowledge/assimilation/manifests?base=${encodeURIComponent(base)}`
    ).then(result => {
      if (live) {
        setManifests(result.manifests || []);
        setManifestsLoaded(true);
      }
    }).catch(e => {
      if (live) {
        setManifestsLoaded(true);
        setManifestsError(`Could not load saved assimilations: ${errorText(e)}`);
      }
    });
    return () => { live = false; };
  }, [open, tab, base]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') closeRef.current(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  const startAssimilate = async () => {
    const s = source.trim();
    if (!s) { setError('Enter a web address, a GitHub repository URL or a file/folder path.'); return; }
    setError(''); setJob(null); setStarting(true);
    try {
      const r = await api<{ job_id: string }>('/api/knowledge/assimilate', {
        method: 'POST', body: JSON.stringify({ base, source: s, max_notes: maxNotes }),
      });
      setJobId(r.job_id);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setStarting(false);
    }
  };

  const startAssimilation = async (choice = '') => {
    const r = request.trim();
    if (!r) { setError('Give a topic, a question, a web address or a file to assimilate.'); return; }
    const durationSeconds = Number(duration);
    if (!unlimited && (!Number.isFinite(durationSeconds) || durationSeconds <= 0)) {
      setError('Choose a run duration or explicitly select unlimited.'); return;
    }
    setError(''); setJob(null); setStarting(true);
    try {
      const res = await api<{ job_id: string; items: number }>('/api/knowledge/assimilation', {
        method: 'POST',
        body: JSON.stringify({
          base, request: r, choice, crawl_depth: crawlDepth,
          ...(unlimited ? { unlimited: true } : { duration_seconds: durationSeconds * 60 }),
        }),
      });
      setJobId(res.job_id);
      // 2026-11-29: the job runs on the server, so the panel closes at once and
      // the page stays usable. Progress and the result are in the job list.
      onStarted?.(res.job_id, res.items || 1);
      setRequest('');
      onClose();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setStarting(false);
    }
  };

  const startUpload = async () => {
    if (files.length === 0) { setError('Choose at least one file.'); return; }
    const tooBig = files.find(f => f.size > MAX_UPLOAD_MB * 1024 * 1024);
    if (tooBig) {
      setError(`"${tooBig.name}" is larger than ${MAX_UPLOAD_MB} MB. Import it with: zensynora knowledge import FILE`);
      return;
    }
    if (files.length > MAX_UPLOAD_FILES) {
      setError(`At most ${MAX_UPLOAD_FILES} files at once; send the rest in another batch.`);
      return;
    }
    setError(''); setJob(null); setStarting(true);
    try {
      // 2026-12-01: one multipart request carries the whole selection; the
      // server imports each file on its own and reports every one of them.
      const form = new FormData();
      form.append('base', base);
      form.append('kind', kind);
      for (const f of files) form.append('file', f, f.name);
      const r = await api<{ job_id: string; files: number }>('/api/knowledge/import', {
        method: 'POST', body: form,
      });
      setJobId(r.job_id);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setStarting(false);
    }
  };

  const cancel = async () => {
    if (!jobId) return;
    try { await api(`/api/knowledge/import/${encodeURIComponent(jobId)}`, { method: 'DELETE' }); }
    catch (e) { setError(errorText(e)); }
  };

  if (!open) return null;
  const result = job?.result ?? null;
  const kindHint = KINDS.find(k => k.value === kind)?.hint ?? '';

  const noteLink = (n: { permalink: string; title: string }) => (
    onOpenNote
      ? <button type="button" className="chip small-chip" onClick={() => { onOpenNote(n.permalink); close(); }}
          title={n.permalink}>{n.title}</button>
      : <span title={n.permalink}>{n.title} <code className="muted small">{n.permalink}</code></span>
  );

  return (
    <div style={overlay}>
      <div style={dialog} role="dialog" aria-modal="false"
        aria-label={tab === 'assimilate' ? 'Assimilation (deep research)' : 'Import into the knowledge base'}>
        <div style={{ ...row, justifyContent: 'space-between' }}>
          <h3 style={{ margin: 0 }}>{tab === 'assimilate' ? 'Assimilation (deep research)' : 'Import'} into “{base}”</h3>
          <button type="button" className="ghost-btn" onClick={close} aria-label="Close"
            title="Close — a running job keeps going on the server">✕</button>
        </div>

        <div className="kb-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={tab === 'link'}
            className={`settings-tab${tab === 'link' ? ' active' : ''}`} onClick={() => setTab('link')}>From a link or folder</button>
          <button type="button" role="tab" aria-selected={tab === 'upload'}
            className={`settings-tab${tab === 'upload' ? ' active' : ''}`} onClick={() => setTab('upload')}>Upload files</button>
          <button type="button" role="tab" aria-selected={tab === 'assimilate'}
            className={`settings-tab${tab === 'assimilate' ? ' active' : ''}`} onClick={() => setTab('assimilate')}>Assimilation (deep research)</button>
        </div>

        {tab === 'assimilate' ? (
          <>
            <p className="muted small" style={{ margin: 0 }}>
              Give a topic, a question, a web address or a file — <b>one per line</b> to run a batch. ZenSynora
              plans the sub-questions, searches the web, reads the pages it finds, asks the model whether the
              result is enough (researching again when it is not) and writes one overview note that links every
              source. A URL or file you name is read first, then researched. Reading the same page again updates
              its notes instead of adding a copy.
            </p>
            <details>
              <summary className="small">Extend Assimilation — saved URL/file sources ({manifests.length})</summary>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 6 }}>
                <span className="muted small">
                  Choose a saved source, select a greater crawl depth if available, choose a duration, then click
                  Assimilate. This refreshes previously visited pages from the start; it does not resume a saved frontier.
                </span>
                {manifestsError && <span className="probe-err small">{manifestsError}</span>}
                {manifestsLoaded && !manifestsError && manifests.length === 0 && (
                  <span className="muted small">No saved URL/file crawls available in this knowledge base yet.
                    Depth 0 runs do not create saved crawls.</span>
                )}
                {!manifestsLoaded && <span className="muted small">Loading saved sources…</span>}
                {manifests.map(item => (
                  <div key={item.id} className="small" style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                    <span style={{ flex: 1, overflowWrap: 'anywhere' }}>
                      {item.source} · selected depth {item.depth} · {item.status} · last run {item.updated}
                    </span>
                    <button type="button" className="chip small-chip"
                      title={item.depth < 3 ? 'Select this source and the next depth' : 'Select this source for refresh; depth 3 is the maximum'}
                      onClick={() => { setRequest(item.source); setCrawlDepth(Math.min(3, item.depth + 1)); }}>
                      {item.depth < 3 ? 'Select to extend' : 'Select to refresh'}
                    </button>
                  </div>
                ))}
              </div>
            </details>
            <textarea className="field-input" rows={4}
              placeholder={'e.g. How does Rust ownership and borrowing work?\nhttps://example.com/article\n~/Documents/report.pdf'}
              value={request} onChange={e => setRequest(e.target.value)} />
            <div style={{
              padding: '10px 12px', border: '1px solid var(--panel-border)', borderRadius: 8,
              display: 'flex', flexDirection: 'column', gap: 6,
            }}>
              <label className="small" htmlFor="kb-assim-depth"><b>URL crawl depth</b></label>
              <select id="kb-assim-depth" className="field-input"
                value={crawlDepth} onChange={e => setCrawlDepth(Number(e.target.value))}>
                <option value={0}>0 — source page only; do not follow links</option>
                <option value={1}>1 — source + directly linked pages (default)</option>
                <option value={2}>2 — also follow links from level 1</option>
                <option value={3}>3 — follow links through level 3 (maximum)</option>
              </select>
              <span className="muted small">
                For each URL/file request, the starting source is level 0. Depth does not apply to topic-only
                research; separate research may read other pages through web search.
              </span>
            </div>
            <div style={row}>
              <span className="muted small">· duration</span>
              <input className="field-input" type="number" min={1} step={1} style={{ width: 80 }}
                value={duration} disabled={unlimited} aria-label="Run duration in minutes"
                placeholder="minutes" onChange={e => setDuration(e.target.value)} />
              <label className="muted small" style={{ display: 'flex', gap: 4 }}>
                <input type="checkbox" checked={unlimited} onChange={e => setUnlimited(e.target.checked)} />
                unlimited
              </label>
              <span style={{ flex: 1 }} />
              <button type="button" className="primary-btn"
                disabled={starting || !request.trim() || (!unlimited && Number(duration) <= 0)}
                onClick={() => startAssimilation()}>
                {starting ? 'Starting…' : `Assimilate${batchCount > 1 ? ` (${batchCount})` : ''}`}
              </button>
            </div>
            <p className="muted small" style={{ margin: 0 }}>
              Selected URL depth: {crawlDepth}. Check Jobs for the level currently being crawled.
            </p>
            <p className="muted small" style={{ margin: 0 }}>
              The run continues on the server after this panel closes; its progress and result appear in the
              Knowledge page's job list.
            </p>
          </>
        ) : tab === 'link' ? (
          <>
            <p className="muted small" style={{ margin: 0 }}>
              A web page, a GitHub repository (<code>https://github.com/owner/repo</code>) or a file/folder on this
              computer (<code>~/Documents/report.pdf</code>). You get an overview note with a diagram and one note per
              part, linked together. Running it again updates the same notes.
            </p>
            <input className="field-input" placeholder="https://… or ~/folder" value={source} disabled={running}
              onChange={e => setSource(e.target.value)} onKeyDown={e => { if (e.key === 'Enter' && !running) startAssimilate(); }} />
            <div style={row}>
              <label className="muted small" htmlFor="kb-import-max">At most</label>
              <input id="kb-import-max" className="field-input" type="number" min={1} max={500} style={{ width: 90 }}
                value={maxNotes} disabled={running}
                onChange={e => setMaxNotes(Math.max(1, Math.min(500, Number(e.target.value) || 40)))} />
              <span className="muted small">notes</span>
              <span style={{ flex: 1 }} />
              <button type="button" className="primary-btn" disabled={running || !source.trim()} onClick={startAssimilate}>
                {starting ? 'Starting…' : 'Read into notes'}
              </button>
            </div>
          </>
        ) : (
          <>
            <div style={row}>
              <select className="field-input" style={{ width: 'auto' }} value={kind} disabled={running}
                onChange={e => setKind(e.target.value)} aria-label="What the file is">
                {KINDS.map(k => <option key={k.value} value={k.value}>{k.label}</option>)}
              </select>
              <input ref={fileRef} type="file" multiple disabled={running}
                accept=".zip,.json,.jsonl,.md,.markdown,.txt,.pdf,.docx,.pptx,.xlsx,.xlsm,.odt,.ods,.odp,.rtf,.epub,.mobi,.azw3,.eml,.mbox,.msg,.srt,.vtt,.csv,.tsv,.html,.htm,.png,.jpg,.jpeg,.gif,.webp,.svg,.mp4,.mkv,.mp3,.m4a,.wav"
                onChange={e => setFiles(Array.from(e.target.files ?? []))} />
            </div>
            <p className="muted small" style={{ margin: 0 }}>{kindHint} Up to {MAX_UPLOAD_MB} MB per file,
              {' '}{MAX_UPLOAD_FILES} files at once; importing the same export again updates the notes
              instead of duplicating them.</p>
            {files.length > 0 && (
              <div className="small" style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {files.map((f, i) => (
                  <span key={`${f.name}-${i}`} className="chip small-chip" title={`${f.name} (${Math.round(f.size / 1024)} KB)`}>
                    {f.name}
                  </span>
                ))}
                <span className="muted small">
                  {files.length} file{files.length === 1 ? '' : 's'} ·{' '}
                  {Math.round(files.reduce((n, f) => n + f.size, 0) / 1024)} KB
                </span>
              </div>
            )}
            <div style={{ ...row, justifyContent: 'flex-end' }}>
              <button type="button" className="primary-btn" disabled={running || files.length === 0} onClick={startUpload}>
                {starting ? 'Uploading…' : `Import${files.length > 1 ? ` (${files.length})` : ''}`}
              </button>
            </div>
          </>
        )}

        {error && <div className="notice error">{error}</div>}

        {job?.status === 'running' && (
          <div className="notice" style={{ ...row, justifyContent: 'space-between' }}>
            <span>
              ⏳ {job.progress || 'working'} · {Math.round(job.elapsed)} s
              {job.estimate ? ` · estimate ~${Math.max(1, Math.round(job.estimate.duration_ms / 1000))} s / ${Math.round(job.estimate.memory_mb)} MB` : ''}
            </span>
            <button type="button" className="ghost-btn" onClick={cancel} title="Stop; notes saved so far are kept">Stop</button>
          </div>
        )}

        {job?.status === 'error' && <div className="notice error">{job.error}</div>}

        {job?.status === 'done' && result && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {(result as unknown as ImportBatch).batch && job.kind !== 'assimilation' ? (
              <ImportBatchSummary result={result as unknown as ImportBatch} noteLink={noteLink} />
            ) : job.kind === 'assimilation' ? (
              <>
                {(result as unknown as AssimilationResult).needs_clarification && (
                  <ClarifySubject result={result as unknown as AssimilationResult}
                    busy={starting} onPick={name => startAssimilation(name)} />
                )}
                <AssimilationSummary result={result as unknown as AssimilationResult} noteLink={noteLink} />
              </>
            ) : (
            <>
            <div className="notice">
              ✅ {result.created} created · {result.updated} updated · {result.unchanged} unchanged
              {result.kept ? <> · {result.kept} kept as you edited them</> : null}
              <span className="muted small"> ({result.kind}, {Math.round(result.duration)} s)</span>
              {result.stopped && <div className="small">Stopped early: {result.stopped}. Run it again to continue.</div>}
            </div>
            {result.overview && <div><b>Overview:</b> {noteLink(result.overview)}</div>}
            {result.notes.length > 0 && (
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {result.notes.filter(n => n.permalink !== result.overview?.permalink).slice(0, LISTED).map(n => (
                  <span key={n.permalink} className="small">{noteLink(n)}</span>
                ))}
                {result.notes.length > LISTED + 1 && <span className="muted small">… and {result.notes.length - LISTED - 1} more</span>}
              </div>
            )}
            {result.diagram && (
              <details>
                <summary className="small">Diagram (Mermaid, also in the overview note)</summary>
                <pre style={pre}>{result.diagram}</pre>
              </details>
            )}
            {result.skipped.length > 0 && (
              <details>
                <summary className="small">Left out ({result.skipped.length})</summary>
                <ul className="small" style={{ margin: 0 }}>{result.skipped.slice(0, 40).map((s, i) => <li key={i}>{s}</li>)}</ul>
              </details>
            )}
            {result.errors.length > 0 && (
              <details open>
                <summary className="small">Problems ({result.errors.length})</summary>
                <ul className="small" style={{ margin: 0 }}>{result.errors.slice(0, 40).map((s, i) => <li key={i}>{s}</li>)}</ul>
              </details>
            )}
            </>
            )}
          </div>
        )}
      </div>
    </div>
  );
};

export default KnowledgeImport;
