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
  status: 'running' | 'done' | 'error';
  progress: string;
  error: string;
  elapsed: number;
  result: ImportResult | null;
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
  const [maxQuestions, setMaxQuestions] = useState(4);
  const [maxPages, setMaxPages] = useState(8);
  const [rounds, setRounds] = useState(2);
  const [kind, setKind] = useState('auto');
  const [file, setFile] = useState<File | null>(null);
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
    const poll = async () => {
      try {
        const j = await api<ImportJob>(`/api/knowledge/import/${encodeURIComponent(jobId)}`);
        if (stopped) return;
        setJob(j);
        if (j.status !== 'running') {
          stopped = true;
          clearInterval(iv);
          if (j.status === 'done' && doneRef.current !== j.id) {
            doneRef.current = j.id;
            onDone();
          }
        }
      } catch (e) {
        if (!stopped) setError(errorText(e));
      }
    };
    const iv = setInterval(poll, 1000);
    poll();
    return () => { stopped = true; clearInterval(iv); };
  }, [jobId, onDone]);

  const close = useCallback(() => {
    // 2026-11-29: closing never waits for the job. The job runs on the server
    // and its result is shown in the Knowledge page's job list, so the dialog
    // can always be dismissed (it used to refuse while a run was active, which
    // blocked the whole page).
    setJob(null); setJobId(null); setError(''); setFile(null);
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
    setJob(null); setJobId(null); setError(''); setFile(null);
    setSource(''); setRequest('');
    if (fileRef.current) fileRef.current.value = '';
  }, [open]);

  // The page's Import / Assimilation buttons pick the tab.
  useEffect(() => { if (open) setTab(initialTab); }, [open, initialTab]);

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
    setError(''); setJob(null); setStarting(true);
    try {
      const res = await api<{ job_id: string; items: number }>('/api/knowledge/assimilation', {
        method: 'POST',
        body: JSON.stringify({ base, request: r, max_questions: maxQuestions, max_pages: maxPages, rounds, choice }),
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
    if (!file) { setError('Choose a file first.'); return; }
    if (file.size > MAX_UPLOAD_MB * 1024 * 1024) {
      setError(`The file is larger than ${MAX_UPLOAD_MB} MB. Import it with: zensynora knowledge import FILE`);
      return;
    }
    setError(''); setJob(null); setStarting(true);
    try {
      const q = new URLSearchParams({ base, kind, filename: file.name });
      const r = await api<{ job_id: string }>(`/api/knowledge/import?${q.toString()}`, {
        method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' },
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
            className={`settings-tab${tab === 'upload' ? ' active' : ''}`} onClick={() => setTab('upload')}>Upload a file</button>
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
            <textarea className="field-input" rows={4}
              placeholder={'e.g. How does Rust ownership and borrowing work?\nhttps://example.com/article\n~/Documents/report.pdf'}
              value={request} onChange={e => setRequest(e.target.value)} />
            <div style={row}>
              <label className="muted small" htmlFor="kb-assim-q">At most</label>
              <input id="kb-assim-q" className="field-input" type="number" min={1} max={6} style={{ width: 70 }}
                value={maxQuestions}
                onChange={e => setMaxQuestions(Math.max(1, Math.min(6, Number(e.target.value) || 4)))} />
              <span className="muted small">questions ·</span>
              <input className="field-input" type="number" min={1} max={12} style={{ width: 70 }}
                value={maxPages} aria-label="At most pages"
                onChange={e => setMaxPages(Math.max(1, Math.min(12, Number(e.target.value) || 8)))} />
              <span className="muted small">pages ·</span>
              <input className="field-input" type="number" min={1} max={3} style={{ width: 60 }}
                value={rounds} aria-label="Research rounds" title="How many times the AI may research again when the result is not enough"
                onChange={e => setRounds(Math.max(1, Math.min(3, Number(e.target.value) || 2)))} />
              <span className="muted small">rounds</span>
              <span style={{ flex: 1 }} />
              <button type="button" className="primary-btn" disabled={starting || !request.trim()} onClick={() => startAssimilation()}>
                {starting ? 'Starting…' : `Assimilate${batchCount > 1 ? ` (${batchCount})` : ''}`}
              </button>
            </div>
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
              <input ref={fileRef} type="file" disabled={running}
                accept=".zip,.json,.jsonl,.md,.markdown,.txt,.pdf,.docx,.pptx,.xlsx,.xlsm,.odt,.ods,.odp,.rtf,.epub,.mobi,.azw3,.eml,.mbox,.msg,.srt,.vtt,.csv,.tsv,.html,.htm,.png,.jpg,.jpeg,.gif,.webp,.svg,.mp4,.mkv,.mp3,.m4a,.wav"
                onChange={e => setFile(e.target.files?.[0] ?? null)} />
            </div>
            <p className="muted small" style={{ margin: 0 }}>{kindHint} Up to {MAX_UPLOAD_MB} MB; importing the same export
              again updates the notes instead of duplicating them.</p>
            <div style={{ ...row, justifyContent: 'flex-end' }}>
              <button type="button" className="primary-btn" disabled={running || !file} onClick={startUpload}>
                {starting ? 'Uploading…' : 'Import'}
              </button>
            </div>
          </>
        )}

        {error && <div className="notice error">{error}</div>}

        {job?.status === 'running' && (
          <div className="notice" style={{ ...row, justifyContent: 'space-between' }}>
            <span>⏳ {job.progress || 'working'} · {Math.round(job.elapsed)} s</span>
            <button type="button" className="ghost-btn" onClick={cancel} title="Stop; notes saved so far are kept">Stop</button>
          </div>
        )}

        {job?.status === 'error' && <div className="notice error">{job.error}</div>}

        {job?.status === 'done' && result && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {job.kind === 'assimilation' ? (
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
