// Bounded in-session performance telemetry for the Web UI. No data leaves the
// browser; the Knowledge page can surface these measurements for diagnosis.

export interface PerformanceMetric {
  name: string;
  duration_ms: number;
  at: number;
  meta?: Record<string, string | number>;
}

const metrics: PerformanceMetric[] = [];
const listeners = new Set<() => void>();

export function recordPerformance(
  name: string,
  durationMs: number,
  meta?: Record<string, string | number>,
): void {
  metrics.push({
    name,
    duration_ms: Math.max(0, durationMs),
    at: Date.now(),
    ...(meta ? { meta } : {}),
  });
  if (metrics.length > 120) metrics.splice(0, metrics.length - 120);
  listeners.forEach(listener => listener());
}

export function performanceMetrics(): readonly PerformanceMetric[] {
  return metrics;
}

export function subscribePerformance(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
