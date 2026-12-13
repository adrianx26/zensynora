// Local semantic-stream status for the Knowledge page.
import { useCallback, useEffect, useState } from 'react';
import { api } from './api';

interface ModelInfo { dim: number; size_mb: number; licence: string; languages: string; known?: boolean }
interface Job { status: 'running' | 'done' | 'error' | 'stopped'; phase: string; done: number; total: number; error: string | null; result: { message?: string } | null }
interface Install { running?: boolean; ok?: boolean | null; error?: string | null; log?: string; command?: string }
export interface SemanticStatus {
  enabled: boolean;
  installed: boolean;
  model: string;
  model_info: ModelInfo;
  install_command: string;
  notes: number;
  embedded: number;
  stale: number;
  chunks: number;
  queued: number;
  embedder: string;
  last_error: string | null;
  ready: boolean;
  reason: string | null;
  waiting: number;
  waiting_text: string | null;
  retry_in: number | null;
  in_venv: boolean;
  job: Job | null;
  install: Install;
}

const q = (base: string) => `base=${encodeURIComponent(base)}`;

/** Polls the status (faster while a backfill or an install runs). */
export function useSemanticStatus(base: string, reloadKey: unknown) {
  const [st, setSt] = useState<SemanticStatus | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const refresh = useCallback(() => setTick(t => t + 1), []);
  useEffect(() => {
    let live = true;
    const controller = new AbortController();
    api<SemanticStatus>(
      `/api/knowledge/semantic/status?${q(base)}`,
      { signal: controller.signal, timeoutMs: 10000 },
    )
      .then(d => { if (live) { setSt(d); setErr(null); } })
      .catch(e => { if (live && (e as Error).name !== 'AbortError') setErr((e as Error).message); });
    return () => { live = false; controller.abort(); };
  }, [base, reloadKey, tick]);
  const busy = !!(st?.job?.status === 'running' || st?.install?.running || (st && st.queued !== 0));
  useEffect(() => {
    if (!busy) return;
    let live = true;
    let timer: number | undefined;
    let controller: AbortController | null = null;
    const poll = async () => {
      if (!live) return;
      if (!document.hidden) {
        controller?.abort();
        controller = new AbortController();
        try {
          const next = await api<SemanticStatus>(
            `/api/knowledge/semantic/status?${q(base)}`,
            { signal: controller.signal, timeoutMs: 10000 },
          );
          if (live) { setSt(next); setErr(null); }
        } catch (error) {
          if (live && (error as Error).name !== 'AbortError') setErr((error as Error).message);
        }
      }
      if (live) timer = window.setTimeout(poll, 1500);
    };
    timer = window.setTimeout(poll, 1500);
    return () => {
      live = false;
      controller?.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [base, busy]);
  return { st, err, refresh };
}
