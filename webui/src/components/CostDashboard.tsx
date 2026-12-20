/**
 * CostDashboard — visualizes LLM spend across providers, models, and time.
 *
 * The component fetches /api/v1/costs/* on mount and refreshes every 60s.
 */

import React, { useEffect, useState } from 'react';
import { ADMIN_KEY_EVENT } from '../api';
import { fetchCosts, type Costs, type TimelineRow } from '../costs';

interface Props {
  /** Polling interval in seconds. 0 disables auto-refresh. */
  refreshSeconds?: number;
}

function formatUSD(value: number): string {
  if (!value) return '$0.00';
  if (value < 0.01) return `$${value.toFixed(4)}`;
  return `$${value.toFixed(2)}`;
}

function formatInt(value: number): string {
  return new Intl.NumberFormat().format(value || 0);
}

const CostDashboard: React.FC<Props> = ({ refreshSeconds = 60 }) => {
  const [data, setData] = useState<Costs | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [keyVersion, setKeyVersion] = useState(0);

  useEffect(() => {
    const onKey = () => setKeyVersion(v => v + 1);
    window.addEventListener(ADMIN_KEY_EVENT, onKey);
    return () => window.removeEventListener(ADMIN_KEY_EVENT, onKey);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const next = await fetchCosts(controller.signal);
        if (!controller.signal.aborted) { setData(next); setError(null); }
      } catch (e) {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : String(e));
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
          if (refreshSeconds > 0) timer = setTimeout(refresh, refreshSeconds * 1000);
        }
      }
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [refreshSeconds, keyVersion]);

  // Inline SVG sparkline. Fewer deps, fewer surprises.
  const Sparkline: React.FC<{ rows: TimelineRow[] }> = ({ rows }) => {
    if (!rows.length) return <span style={{ color: 'var(--muted, #888)' }}>No activity in the last 30 days</span>;
    const max = Math.max(...rows.map(r => r.total_cost), 0.0001);
    const w = 360;
    const h = 60;
    const step = rows.length > 1 ? w / (rows.length - 1) : 0;
    const points = rows
      .map((r, i) => `${i * step},${h - (r.total_cost / max) * (h - 4) - 2}`)
      .join(' ');
    return (
      <svg width={w} height={h} role="img" aria-label="Daily spend (last 30 days)">
        <polyline
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          points={points}
        />
      </svg>
    );
  };

  if (loading) return <div className="cost-dashboard" role="status">Loading cost data…</div>;
  if (!data) return <div className="cost-dashboard cost-error" role="alert">Failed to load costs: {error}</div>;
  const { summary, providers, models, timeline } = data;

  return (
    <div className="cost-dashboard">
      <h2>LLM Cost Dashboard</h2>
      {error && <div className="cost-error" role="alert">Could not refresh costs: {error}. Showing the last successful results.</div>}

      <section className="cost-summary">
        <div className="cost-card">
          <div className="cost-label">Total spend (all time)</div>
          <div className="cost-value">{formatUSD(summary?.total_cost_usd || 0)}</div>
        </div>
        <div className="cost-card">
          <div className="cost-label">Prompt tokens</div>
          <div className="cost-value">{formatInt(summary?.total_prompt_tokens || 0)}</div>
        </div>
        <div className="cost-card">
          <div className="cost-label">Completion tokens</div>
          <div className="cost-value">{formatInt(summary?.total_completion_tokens || 0)}</div>
        </div>
        <div className="cost-card">
          <div className="cost-label">Months tracked</div>
          <div className="cost-value">{summary?.tracked_months?.length ?? 0}</div>
        </div>
      </section>

      <section className="cost-section">
        <h3>Last 30 days</h3>
        <Sparkline rows={timeline} />
      </section>

      <section className="cost-section">
        <h3>By provider (this month)</h3>
        <table className="cost-table">
          <thead>
            <tr>
              <th>Provider</th>
              <th>Cost</th>
              <th>Prompt tokens</th>
              <th>Completion tokens</th>
              <th>Requests</th>
            </tr>
          </thead>
          <tbody>
            {providers.length === 0 ? (
              <tr><td colSpan={5} style={{ color: 'var(--muted, #888)' }}>No spend recorded this month.</td></tr>
            ) : providers.map(row => (
              <tr key={row.provider}>
                <td>{row.provider}</td>
                <td>{formatUSD(row.total_cost)}</td>
                <td>{formatInt(row.total_prompt)}</td>
                <td>{formatInt(row.total_completion)}</td>
                <td>{formatInt(row.request_count)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      <section className="cost-section">
        <h3>Top models (this month)</h3>
        <table className="cost-table">
          <thead>
            <tr>
              <th>Provider</th>
              <th>Model</th>
              <th>Cost</th>
              <th>Requests</th>
            </tr>
          </thead>
          <tbody>
            {models.length === 0 ? (
              <tr><td colSpan={4} style={{ color: 'var(--muted, #888)' }}>No model usage recorded.</td></tr>
            ) : models.map(row => (
              <tr key={`${row.provider}/${row.model}`}>
                <td>{row.provider}</td>
                <td>{row.model}</td>
                <td>{formatUSD(row.total_cost)}</td>
                <td>{formatInt(row.request_count)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
};

export default CostDashboard;
