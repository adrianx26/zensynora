// Knowledge base health line (KB phase 6, 2026-10-25): live sync (file watcher)
// on/off and its last re-index, index drift, notes waiting for embeddings or
// distillation, open conflicts — with what to do for each warning.
// Data: GET /api/knowledge/health (the same rules as the doctor).
import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api';

interface Warning { id: string; text: string; fix: string }
interface Health {
  base: string;
  ok: boolean;
  warnings: Warning[];
  index: { files: number; indexed: number; missing: number; extra: number; changed: number };
  embeddings: {
    enabled: boolean; waiting: number; notes: number; truncated?: boolean;
    covered?: number; total?: number; coverage_percent?: number;
  };
  distill: { enabled: boolean; pending: number; running: boolean };
  conflicts: { open: number };
  links: { pending: number };
  watcher: {
    enabled: boolean; running: boolean; mode: string | null;
    last_reindex: number | null; watchfiles_installed: boolean; poll_seconds: number;
    truncated?: boolean; covered?: number; total?: number; coverage_percent?: number;
  };
  workloads?: {
    active: { name: string; elapsed_ms: number; estimate: { duration_ms: number; memory_mb: number } }[];
    ui: { active: boolean; knowledge_active: boolean };
    resources: { cpu_pct?: number; ram_available_gb?: number };
  };
}

interface MaintenanceJob {
  status: 'running' | 'done' | 'error' | 'stopped';
  phase: string;
  error: string | null;
  actions: string[];
  estimate?: { duration_ms: number; memory_mb: number; cpu_seconds: number };
}
interface Maintenance {
  database: {
    exists: boolean;
    path: string;
    size_bytes: number;
    wal_bytes: number;
    free_pages: number;
    reclaimable_bytes: number;
    free_disk_bytes?: number;
    vacuum_supported: boolean;
  };
  job: MaintenanceJob | null;
}

const POLL_MS = 15000;

function clock(ts: number | null): string {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

const KnowledgeHealth: React.FC<{ base: string; reloadKey: unknown; onReindexed: () => void }> = ({ base, reloadKey, onReindexed }) => {
  const [h, setH] = useState<Health | null>(null);
  const [open, setOpen] = useState(false);
  const [maintenanceOpen, setMaintenanceOpen] = useState(false);
  const [maintenance, setMaintenance] = useState<Maintenance | null>(null);
  const [maintenanceError, setMaintenanceError] = useState<string | null>(null);
  const lastSeen = useRef<number | null>(null);
  const cb = useRef(onReindexed);
  useEffect(() => { cb.current = onReindexed; }, [onReindexed]);

  useEffect(() => {
    let live = true;
    let controller: AbortController | null = null;
    let timer: number | undefined;
    lastSeen.current = null;
    const get = async () => {
      controller?.abort();
      controller = new AbortController();
      try {
        const d = await api<Health>(
          `/api/knowledge/health?base=${encodeURIComponent(base)}`,
          { signal: controller.signal, timeoutMs: 12000 },
        );
        if (!live) return;
        setH(d);
        // the watcher re-indexed notes changed on disk: refresh the graph
        const ts = d.watcher?.last_reindex ?? null;
        if (ts && lastSeen.current !== null && ts > lastSeen.current) cb.current();
        lastSeen.current = ts ?? 0;
      } catch {
        if (live) setH(null);
      } finally {
        if (live) {
          timer = window.setTimeout(() => {
            if (!document.hidden) void get();
            else timer = window.setTimeout(() => void get(), POLL_MS);
          }, POLL_MS);
        }
      }
    };
    void get();
    return () => { live = false; controller?.abort(); if (timer !== undefined) window.clearTimeout(timer); };
  }, [base, reloadKey]);

  useEffect(() => {
    if (!maintenanceOpen) return;
    const controller = new AbortController();
    void api<Maintenance>(
      `/api/knowledge/maintenance?base=${encodeURIComponent(base)}`,
      { signal: controller.signal, timeoutMs: 12000 },
    )
      .then(value => { setMaintenance(value); setMaintenanceError(null); })
      .catch(e => { if ((e as Error).name !== 'AbortError') setMaintenanceError((e as Error).message); });
    return () => controller.abort();
  }, [base, maintenanceOpen]);

  const maintenanceRunning = maintenance?.job?.status === 'running';
  useEffect(() => {
    if (!maintenanceOpen || !maintenanceRunning) return;
    let live = true;
    let controller: AbortController | null = null;
    let timer: number | undefined;
    const poll = async () => {
      controller?.abort();
      controller = new AbortController();
      try {
        const value = await api<Maintenance>(
          `/api/knowledge/maintenance?base=${encodeURIComponent(base)}`,
          { signal: controller.signal, timeoutMs: 12000 },
        );
        if (live) setMaintenance(value);
        if (live && value.job?.status === 'running') timer = window.setTimeout(poll, 1200);
      } catch (e) {
        if (live && (e as Error).name !== 'AbortError') setMaintenanceError((e as Error).message);
      }
    };
    void poll();
    return () => { live = false; controller?.abort(); if (timer !== undefined) window.clearTimeout(timer); };
  }, [base, maintenanceOpen, maintenanceRunning]);

  const runMaintenance = async (vacuum: boolean) => {
    if (vacuum && !window.confirm('VACUUM exclusively rewrites the whole index. It can take time and needs free disk space. Continue?')) return;
    setMaintenanceError(null);
    try {
      const result = await api<{ job: MaintenanceJob }>(
        `/api/knowledge/maintenance?base=${encodeURIComponent(base)}`,
        {
          method: 'POST',
          body: JSON.stringify({
            actions: vacuum ? ['quick_check', 'vacuum', 'analyze', 'checkpoint'] : ['quick_check', 'optimize', 'analyze', 'checkpoint'],
            vacuum_confirmed: vacuum,
          }),
          timeoutMs: 15000,
        },
      );
      setMaintenance(current => current ? { ...current, job: result.job } : current);
    } catch (e) {
      setMaintenanceError((e as Error).message);
    }
  };

  const maintenanceTools = (
    <div style={{ flexBasis: '100%', marginTop: 4 }}>
      <span className="muted">
        Index {maintenance ? `${Math.round(maintenance.database.size_bytes / 1048576)} MB` : '…'}
        {maintenance?.database.wal_bytes ? ` · WAL ${Math.round(maintenance.database.wal_bytes / 1048576)} MB` : ''}
        {maintenance?.database.reclaimable_bytes ? ` · ${Math.round(maintenance.database.reclaimable_bytes / 1048576)} MB reclaimable` : ''}
      </span>
      {' '}
      <button type="button" className="ghost-btn small-btn" disabled={!maintenance?.database.exists || maintenanceRunning}
        onClick={() => void runMaintenance(false)} title="Check integrity, optimize queries, refresh statistics and trim the WAL">
        {maintenanceRunning ? `Running ${maintenance?.job?.phase || 'maintenance'}…` : 'Optimize'}
      </button>
      {' '}
      <button type="button" className="ghost-btn small-btn" disabled={!maintenance?.database.vacuum_supported || maintenanceRunning}
        onClick={() => void runMaintenance(true)} title="Rewrite the index to reclaim unused pages; this operation is exclusive and slower">
        Compact
      </button>
      {maintenance?.job && maintenance.job.status !== 'running' && (
        <span className={maintenance.job.status === 'error' ? 'probe-err' : 'muted'}>
          {' '} · {maintenance.job.status === 'done' ? 'maintenance complete' : maintenance.job.error || maintenance.job.status}
        </span>
      )}
      {maintenance?.job?.estimate && (
        <span className="muted">
          {' '} · estimate ~{Math.max(1, Math.round(maintenance.job.estimate.duration_ms / 1000))} s,
          {' '}{Math.round(maintenance.job.estimate.memory_mb)} MB peak process memory
        </span>
      )}
      {maintenanceError && <span className="probe-err"> · {maintenanceError}</span>}
    </div>
  );

  if (!h) {
    return (
      <div className="kb-health small" style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 12px', alignItems: 'center', margin: '2px 0 6px' }}>
        <span className="muted">Health status is temporarily unavailable.</span>
        <button type="button" className="chip small-chip" onClick={() => setMaintenanceOpen(o => !o)} aria-expanded={maintenanceOpen}>
          Database {maintenanceOpen ? '▴' : '▾'}
        </button>
        {maintenanceOpen && maintenanceTools}
      </div>
    );
  }
  const w = h.watcher || ({} as Health['watcher']);
  const drift = (h.index?.missing || 0) + (h.index?.extra || 0) + (h.index?.changed || 0);
  const parts: React.ReactNode[] = [];
  parts.push(
    <span key="w" title={w.enabled
      ? `Notes edited by hand are re-indexed automatically (${w.mode === 'watchfiles' ? 'change events' : `checked every ${w.poll_seconds} s`})`
      : 'Turn on Settings → Features → Watch note files to re-index notes edited by hand automatically'}>
      Live sync <b>{w.enabled ? (w.running ? 'on' : 'on (not running)') : 'off'}</b>
      {w.enabled && w.last_reindex ? <span className="muted"> · re-indexed {clock(w.last_reindex)}</span> : null}
    </span>);
  parts.push(drift
    ? <span key="i" style={{ color: '#d29922' }} title="Files and search index differ — press ↻ Re-index">⚠ index: {drift} note(s) out of date</span>
    : <span key="i" className="muted" title={`${h.index?.files ?? 0} files, ${h.index?.indexed ?? 0} indexed`}>index in sync</span>);
  if (h.embeddings?.enabled && h.embeddings.waiting) parts.push(<span key="e">{h.embeddings.waiting} waiting for embeddings</span>);
  if (w.truncated) parts.push(
    <span key="wc" style={{ color: '#d29922' }}>
      live sync covers {w.covered ?? 0}/{w.total ?? 0} files
    </span>
  );
  if (h.embeddings?.truncated) parts.push(
    <span key="ec" style={{ color: '#d29922' }}>
      semantic search covers {h.embeddings.covered ?? 0}/{h.embeddings.total ?? 0} chunks
    </span>
  );
  if (h.distill?.enabled && h.distill.pending) parts.push(<span key="d">{h.distill.pending} to distil{h.distill.running ? ' (running)' : ''}</span>);
  const activeWork = h.workloads?.active.filter(item => item.name !== 'graph_page' && item.name !== 'knowledge_search') || [];
  if (activeWork.length) {
    const job = activeWork[0];
    parts.push(
      <span key="workload" title={`Estimated ${Math.max(1, Math.round(job.estimate.duration_ms / 1000))} s; ${Math.round(job.estimate.memory_mb)} MB`}>
        background: {job.name} ({Math.max(1, Math.round(job.elapsed_ms / 1000))} s)
      </span>,
    );
  } else if (h.workloads?.ui.active) {
    parts.push(<span key="workload" className="muted">automatic KB maintenance is waiting for UI idle time</span>);
  }

  return (
    <div className="kb-health small" style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 12px', alignItems: 'center', margin: '2px 0 6px' }}>
      {parts.map((p, i) => <React.Fragment key={i}>{i > 0 && <span className="muted">·</span>}{p}</React.Fragment>)}
      {h.warnings.length > 0 && (
        <button type="button" className="chip small-chip" onClick={() => setOpen(o => !o)} aria-expanded={open}
          style={{ color: '#d29922' }}>{h.warnings.length} warning{h.warnings.length === 1 ? '' : 's'} {open ? '▴' : '▾'}</button>
      )}
      <button type="button" className="chip small-chip" onClick={() => setMaintenanceOpen(o => !o)} aria-expanded={maintenanceOpen}>
        Database {maintenanceOpen ? '▴' : '▾'}
      </button>
      {open && h.warnings.length > 0 && (
        <ul style={{ flexBasis: '100%', margin: '4px 0 0', paddingLeft: 18 }}>
          {h.warnings.map(x => <li key={x.id}>{x.text} — <span className="muted">{x.fix}</span></li>)}
        </ul>
      )}
      {maintenanceOpen && maintenanceTools}
    </div>
  );
};

export default KnowledgeHealth;
