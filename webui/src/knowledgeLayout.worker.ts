/// <reference lib="webworker" />

import { neuronLayout, type NeuronOptions } from './neuronLayout';

interface LayoutRequest {
  requestId: number;
  ids: string[];
  edges: { source: string; target: string }[];
  options: NeuronOptions;
}

self.onmessage = (event: MessageEvent<LayoutRequest>) => {
  const started = performance.now();
  const { requestId, ids, edges, options } = event.data;
  const layout = neuronLayout(ids, edges, options);
  self.postMessage({
    requestId,
    duration_ms: performance.now() - started,
    positions: [...layout.pos.entries()],
    groups: layout.groups,
  });
};

export {};
