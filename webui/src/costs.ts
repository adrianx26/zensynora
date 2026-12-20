import { api } from './api';

export interface SummaryRow {
  total_cost_usd: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  tracked_months: string[];
}
export interface ProviderRow {
  provider: string;
  total_cost: number;
  total_prompt: number;
  total_completion: number;
  request_count: number;
}
export interface ModelRow extends ProviderRow { model: string }
export interface TimelineRow {
  day: string;
  total_cost: number;
  total_tokens: number;
  request_count: number;
}
export interface Costs {
  summary: SummaryRow;
  providers: ProviderRow[];
  models: ModelRow[];
  timeline: TimelineRow[];
}

export async function fetchCosts(signal: AbortSignal): Promise<Costs> {
  const results = await Promise.allSettled([
    api<SummaryRow>('/api/v1/costs/summary', { signal, timeoutMs: 15000 }),
    api<{ rows: ProviderRow[] }>('/api/v1/costs/by-provider', { signal, timeoutMs: 15000 }),
    api<{ rows: ModelRow[] }>('/api/v1/costs/by-model?limit=10', { signal, timeoutMs: 15000 }),
    api<{ rows: TimelineRow[] }>('/api/v1/costs/timeline?days=30', { signal, timeoutMs: 15000 }),
  ] as const);
  const [s, p, m, t] = results;
  if (s.status === 'rejected') throw s.reason;
  if (p.status === 'rejected') throw p.reason;
  if (m.status === 'rejected') throw m.reason;
  if (t.status === 'rejected') throw t.reason;
  const [summary, providers, models, timeline] = [s.value, p.value, m.value, t.value];
  return { summary, providers: providers.rows || [], models: models.rows || [], timeline: timeline.rows || [] };
}
