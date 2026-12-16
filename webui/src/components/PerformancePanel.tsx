import React, { useEffect, useState } from 'react';
import { performanceMetrics, recordPerformance, subscribePerformance } from '../performance';

const PerformancePanel: React.FC = () => {
  const [, setVersion] = useState(0);
  useEffect(() => subscribePerformance(() => setVersion(value => value + 1)), []);
  useEffect(() => {
    if (!('PerformanceObserver' in window)) return;
    let observer: PerformanceObserver | null = null;
    try {
      observer = new PerformanceObserver(list => {
        for (const entry of list.getEntries()) {
          recordPerformance('browser.long_task', entry.duration, { start: Math.round(entry.startTime) });
        }
      });
      observer.observe({ entryTypes: ['longtask'] });
    } catch {
      // Older browsers do not support the longtask entry type.
    }
    return () => observer?.disconnect();
  }, []);
  const rows = [...performanceMetrics()].slice(-8).reverse();
  if (!rows.length) return null;
  return (
    <details className="muted small" style={{ marginTop: 10 }}>
      <summary>Performance diagnostics ({rows.length})</summary>
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(150px, 1fr) auto auto', gap: '3px 12px', marginTop: 6 }}>
        {rows.map((row, index) => (
          <React.Fragment key={`${row.at}-${index}`}>
            <span title={row.meta?.path ? String(row.meta.path) : undefined}>{row.name}</span>
            <span>{row.duration_ms < 1 ? '<1' : Math.round(row.duration_ms)} ms</span>
            <span>{new Date(row.at).toLocaleTimeString()}</span>
          </React.Fragment>
        ))}
      </div>
    </details>
  );
};

export default PerformancePanel;
