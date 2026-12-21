// Knowledge jobs panel (2026-11-29).
//
// Import and Assimilation run as background jobs on the server. The dialog
// closes as soon as a job starts, so this panel is where progress and the
// result are shown — the Web UI is never blocked by a long run.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { VirtualList } from './VirtualList';

export interface KnowledgeJob {
  id: string;
  kind: string;
  source: string;
  base: string;
  status: 'running' | 'done' | 'error';
  progress: string;
  error: string;
  elapsed: number;
  result: Record<string, unknown> | null;
}

interface Props {
  base: string;
  jobs: KnowledgeJob[];
  setJobs: React.Dispatch<React.SetStateAction<KnowledgeJob[]>>;
  /** Called when a job finishes, so the page reloads the notes. */
  onDone: () => void;
}

const POLL_MS = 2000;

function summary(job: KnowledgeJob): string {
  const r = job.result as Record<string, unknown> | null;
  if (!r) return '';
  if (r.batch) {
    const runs = (r.runs as Record<string, unknown>[]) || [];
    const ok = runs.filter(x => x.success).length;
    const text = `${ok}/${runs.length} succeeded · ${r.created} new · ${r.updated} updated`;
    const failed = (r.failed as string[]) || [];
    return failed.length ? `${text} · failed: ${failed.slice(0, 2).join(', ')}` : text;
  }
  // 2026-12-01: a topic that can mean several things stopped to ask which one.
  if (r.needs_clarification) return 'needs a choice: which subject?';
  const parts = [`${r.created ?? 0} new`, `${r.updated ?? 0} updated`];
  if (r.enough === false) parts.push('AI: not enough');
  else if (r.enough === true) parts.push('AI: enough');
  if (typeof r.score === 'number') parts.push(`score ${r.score}/10`);
  return parts.join(' · ');
}

/** Why a run did not succeed: the first error, or what it skipped (2026-11-29). */
function reason(job: KnowledgeJob): string {
  const r = job.result as Record<string, unknown> | null;
  if (!r) return '';
  const runs = r.batch ? ((r.runs as Record<string, unknown>[]) || []) : [r];
  for (const run of runs) {
    if (run.success) continue;
    if (run.needs_clarification) {
      const names = ((run.candidates as { name: string }[]) || []).map(c => c.name);
      return names.length ? `choose: ${names.slice(0, 3).join(' / ')}` : 'choose the subject';
    }
    const errors = (run.errors as string[]) || [];
    if (errors.length) return errors[0];
    const skipped = (run.skipped as string[]) || [];
    if (skipped.length) return skipped[0];
    if (run.enough === false) return String(run.evaluation || 'the AI judged the research not enough');
  }
  return '';
}

function crawlSummary(result: Record<string, unknown> | null): string[] {
  if (!result) return [];
  const runs = result.batch && Array.isArray(result.runs) ? result.runs : [result];
  return runs.flatMap((run: Record<string, unknown>) => {
    if (!Array.isArray(run.crawl_levels) || typeof run.crawl_depth !== 'number') return [];
    const attempted = run.crawl_levels.filter(level =>
      typeof level.level === 'number' && Array.isArray(level.items) && level.items.length > 0
    );
    if (!attempted.length) return [];
    const highest = Math.max(...attempted.map(level => level.level as number));
    const source = result.batch ? `${String(run.request || 'Source')}: ` : '';
    const levels = run.crawl_levels as { level: number; count?: number; items: unknown[] }[];
    const counts = Array.from({ length: Math.min(3, run.crawl_depth) + 1 }, (_, level) => {
      const current = levels.find(item => item.level === level);
      if (!current) return `L${level} not reached`;
      const count = typeof current.count === 'number' ? current.count : current.items.length;
      return `L${level} ${count} found (${current.items.length} attempted)`;
    }).join(', ');
    return [
      `${source}crawl depth selected ${run.crawl_depth}, highest level attempted ${highest}`,
      `${source}pages per level: ${counts}`,
    ];
  });
}

const KnowledgeJobs: React.FC<Props> = ({ base, jobs, setJobs, onDone }) => {
  const [open, setOpen] = useState(true);
  const doneRef = useRef<Set<string>>(new Set());

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const r = await api<{ jobs: KnowledgeJob[] }>(
        `/api/knowledge/import?base=${encodeURIComponent(base)}&limit=20`,
        { signal, timeoutMs: 10000 },
      );
      setJobs(r.jobs);
      let finished = false;
      for (const j of r.jobs) {
        if (j.status !== 'running' && !doneRef.current.has(j.id)) {
          doneRef.current.add(j.id);
          finished = true;
        }
      }
      if (finished) onDone();
    } catch { /* the page shows its own error */ }
  }, [base, setJobs, onDone]);

  // Poll while something runs; slower when everything is finished.
  const anyRunning = jobs.some(j => j.status === 'running');
  useEffect(() => {
    let live = true;
    let timer: number | undefined;
    let controller: AbortController | null = null;
    const poll = async () => {
      controller?.abort();
      controller = new AbortController();
      await load(controller.signal);
      if (live) timer = window.setTimeout(poll, anyRunning ? POLL_MS : 15000);
    };
    void poll();
    return () => {
      live = false;
      controller?.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [load, anyRunning]);

  const cancel = async (id: string) => {
    try { await api(`/api/knowledge/import/${encodeURIComponent(id)}`, { method: 'DELETE' }); }
    catch { /* already finished */ }
    load();
  };

  if (jobs.length === 0) return null;
  const running = jobs.filter(j => j.status === 'running').length;

  return (
    <div className="kb-jobs" role="region" aria-label="Knowledge jobs">
      <button type="button" className="kb-jobs-head" onClick={() => setOpen(o => !o)} aria-expanded={open}>
        <span>{open ? '▾' : '▸'} Jobs</span>
        {running > 0 && <span className="kb-jobs-badge">{running} running</span>}
        <span className="muted small">{jobs.length} recent</span>
      </button>
      {open && (
        <VirtualList
          items={jobs}
          itemHeight={34}
          height={Math.min(240, Math.max(68, jobs.length * 34 + 10))}
          className="kb-jobs-list"
          itemKey={job => job.id}
          renderItem={j => (
            <div role="listitem" className={`kb-job ${j.status}`} style={{ height: 34 }}>
              <span className={`kb-job-dot ${j.status}`} aria-hidden />
              <span className="kb-job-kind">{j.kind === 'assimilation' ? '🧠' : '⇪'}</span>
              <span className="kb-job-source" title={j.source}>{j.source}</span>
              <span className="kb-job-state">
                {j.status === 'running'
                  ? <>{j.progress || 'working'} · {Math.round(j.elapsed)} s</>
                  : j.status === 'error'
                    ? <span className="probe-err">{j.error || 'failed'}</span>
                    : <>
                        <span className={j.result && j.result.success === false ? 'probe-err' : 'probe-ok'}>
                          {summary(j) || 'done'}
                        </span>
                        {reason(j) && <span className="muted small" title={reason(j)}> — {reason(j)}</span>}
                        {crawlSummary(j.result).map((text, index) => (
                          <span className="muted small" key={index}> · {text}</span>
                        ))}
                      </>}
              </span>
              {j.status === 'running' && (
                <button type="button" className="ghost-btn small" onClick={() => cancel(j.id)} title="Stop this job; notes saved so far are kept">Stop</button>
              )}
              {j.status !== 'running' && (
                <button type="button" className="ghost-btn small" onClick={() => void cancel(j.id)}
                  title="Dismiss this completed job from the panel">Dismiss</button>
              )}
            </div>
          )}
        />
      )}
    </div>
  );
};

export default KnowledgeJobs;
