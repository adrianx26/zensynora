// "Neuron" layout for the knowledge graph (2026-11-04).
//
// Every group of linked notes becomes one radial burst: its best-connected note
// (the hub) in the centre, the notes it links to on the first ring, theirs on the
// next ring, and so on (a breadth-first tree). Each branch gets a slice of the
// circle in proportion to how many notes hang from it, and rings grow until
// neighbouring notes are at least GAP apart. Groups are then placed side by
// side without overlapping, the biggest in the middle. Notes without links form
// one more cluster (a sunflower spiral). Deterministic: same data, same picture.

export interface NeuronPos {
  x: number; y: number;
  angle: number;           // direction from the group centre
  bend: number;            // -1..1: which way its branch curls (fixed per note)
  parent: string | null;   // tree parent (the branch it hangs from); null for hubs and unlinked notes
  depth: number;           // 0 = hub
  group: number;           // index of the group, biggest first; -1 = unlinked notes
  hub: boolean;
}
export interface NeuronGroup { cx: number; cy: number; r: number; hub: string | null; size: number }

export interface NeuronOptions {
  step?: number;      // distance between rings
  gap?: number;       // smallest distance between two notes on one ring
  margin?: number;    // space between groups
  mode?: 'burst' | 'clusters' | 'radial';
}

function hash(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
  return ((h >>> 0) % 1000) / 1000;   // 0..1
}

export function neuronLayout(ids: string[], edges: { source: string; target: string }[],
                             options: NeuronOptions = {}):
    { pos: Map<string, NeuronPos>; groups: NeuronGroup[] } {
  const STEP = options.step ?? 72;
  const GAP = options.gap ?? 16;
  const MARGIN = options.margin ?? 50;
  const mode = options.mode ?? 'burst';
  const adj = new Map<string, Set<string>>(ids.map(id => [id, new Set<string>()]));
  for (const e of edges) {
    if (e.source === e.target || !adj.has(e.source) || !adj.has(e.target)) continue;
    adj.get(e.source)!.add(e.target);
    adj.get(e.target)!.add(e.source);
  }
  const deg = (id: string) => adj.get(id)!.size;

  // groups of linked notes, biggest first
  const seen = new Set<string>();
  const comps: string[][] = [];
  const singles: string[] = [];
  for (const id of ids) {
    if (seen.has(id)) continue;
    if (deg(id) === 0) { seen.add(id); singles.push(id); continue; }
    const comp: string[] = [];
    const queue = [id];
    seen.add(id);
    while (queue.length) {
      const v = queue.pop()!;
      comp.push(v);
      for (const w of adj.get(v)!) if (!seen.has(w)) { seen.add(w); queue.push(w); }
    }
    comps.push(comp);
  }
  comps.sort((a, b) => b.length - a.length);

  const pos = new Map<string, NeuronPos>();
  const local: { r: number; hub: string | null; size: number; members: string[] }[] = [];

  comps.forEach((comp, g) => {
    const hub = comp.reduce((best, v) => (deg(v) > deg(best) || (deg(v) === deg(best) && v < best) ? v : best), comp[0]);
    // breadth-first tree from the hub; children of a note: best connected first
    const parent = new Map<string, string | null>([[hub, null]]);
    const children = new Map<string, string[]>();
    const depth = new Map<string, number>([[hub, 0]]);
    const order = [hub];
    for (let i = 0; i < order.length; i++) {
      const v = order[i];
      const kids = [...adj.get(v)!].filter(w => !parent.has(w)).sort((a, b) => deg(b) - deg(a) || (a < b ? -1 : 1));
      for (const w of kids) { parent.set(w, v); depth.set(w, depth.get(v)! + 1); order.push(w); }
      children.set(v, kids);
    }
    // notes hanging from each note (itself included)
    const weight = new Map<string, number>();
    for (let i = order.length - 1; i >= 0; i--) {
      const v = order[i];
      weight.set(v, 1 + (children.get(v) || []).reduce((s, w) => s + weight.get(w)!, 0));
    }
    // ring radii: far enough apart, and wide enough for the notes on them
    const perRing: number[] = [];
    for (const v of order) { const d = depth.get(v)!; perRing[d] = (perRing[d] || 0) + 1; }
    const ringR: number[] = [0];
    for (let d = 1; d < perRing.length; d++) {
      ringR[d] = Math.max(ringR[d - 1] + STEP, (perRing[d] * GAP) / (2 * Math.PI));
    }
    // angles: each child gets a slice by the square root of its weight (single notes keep some
    // room next to big branches), big and small branches alternating around the parent
    const range = new Map<string, [number, number]>([[hub, [0, 2 * Math.PI]]]);
    const slot = new Map<string, number>();   // place among its siblings
    for (const v of order) {
      const [a0, a1] = range.get(v)!;
      const byWeight = [...(children.get(v) || [])].sort((x, y) => weight.get(y)! - weight.get(x)! || (x < y ? -1 : 1));
      const kids: string[] = [];
      for (let i = 0, j = byWeight.length - 1; i <= j; i++, j--) { kids.push(byWeight[i]); if (i !== j) kids.push(byWeight[j]); }
      const share = (w: string) => Math.sqrt(weight.get(w)!);
      const total = kids.reduce((s, w) => s + share(w), 0);
      let a = a0;
      kids.forEach((w, i) => slot.set(w, i));
      for (const w of kids) {
        const span = ((a1 - a0) * share(w)) / (total || 1);
        range.set(w, [a, a + span]);
        a += span;
      }
    }
    for (const v of order) {
      const d = depth.get(v)!;
      const [a0, a1] = range.get(v)!;
      const ang = (a0 + a1) / 2;
      // a little organic unevenness, the same every time; single notes (no branch of their
      // own) step outwards in three layers so a crowded ring becomes a burst
      const leaf = weight.get(v) === 1 ? ((slot.get(v) || 0) % 3) * STEP * 0.42 : 0;
      const r = d === 0 ? 0 : ringR[d] + leaf + (hash(v) - 0.5) * STEP * 0.35;
      pos.set(v, { x: Math.cos(ang) * r, y: Math.sin(ang) * r, angle: ang, bend: hash(v + '~') * 2 - 1,
                   parent: parent.get(v) ?? null, depth: d, group: g, hub: d === 0 });
    }
    local.push({ r: (ringR[ringR.length - 1] || 0) + STEP * 1.0, hub, size: comp.length, members: comp });
  });

  if (singles.length) {
    // 2026-11-29: the unlinked notes used to be packed on a tight spiral and
    // overlapped each other. They now get a ring of their own, spaced by the
    // same GAP as the notes on a ring, so every name stays readable.
    const n = singles.length;
    const ringR = Math.max(STEP * 0.9, (n * GAP * 1.6) / (2 * Math.PI));
    singles.sort();
    singles.forEach((v, i) => {
      const a = (i / Math.max(1, n)) * 2 * Math.PI - Math.PI / 2;
      const r = ringR + (hash(v) - 0.5) * GAP * 0.5;
      pos.set(v, { x: Math.cos(a) * r, y: Math.sin(a) * r, angle: a, bend: 0, parent: null,
                   depth: 0, group: -1, hub: false });
    });
    local.push({ r: ringR + STEP * 0.5, hub: null, size: n, members: singles });
  }

  // place the groups: biggest in the middle, the others around it without overlapping
  const groups: NeuronGroup[] = [];
  if (mode === 'radial' && local.length > 1) {
    // 2026-11-29 "radial": every group on one big circle around an empty
    // centre, so no group hides behind another and the whole picture reads
    // as one ring. The biggest group goes at the top.
    const total = local.reduce((s, L) => s + L.r * 2 + MARGIN, 0);
    const radius = Math.max(total / (2 * Math.PI), local[0].r + MARGIN);
    let angle = -Math.PI / 2;
    for (const L of local) {
      const span = ((L.r * 2 + MARGIN) / total) * 2 * Math.PI;
      const a = angle + span / 2;
      const cx = Math.cos(a) * radius, cy = Math.sin(a) * radius;
      groups.push({ cx, cy, r: L.r, hub: L.hub, size: L.size });
      for (const v of L.members) { const p = pos.get(v)!; p.x += cx; p.y += cy; }
      angle += span;
    }
    return { pos, groups };
  }
  for (const L of local) {
    let cx = 0, cy = 0;
    if (groups.length) {
      if (mode === 'clusters') {
        // 2026-11-29 "clusters": a tidy grid of tight blobs, biggest first —
        // easy to scan when there are many small groups.
        const cols = Math.ceil(Math.sqrt(local.length));
        const i = groups.length;
        const row = Math.floor(i / cols), col = i % cols;
        const cellW = Math.max(...local.map(G => G.r * 2 + MARGIN));
        const cellH = cellW;
        cx = (col - (cols - 1) / 2) * cellW;
        cy = (row - (Math.ceil(local.length / cols) - 1) / 2) * cellH;
        // nudge until it does not overlap (a big neighbour may still reach in)
        for (let t = 0; t < 200; t++) {
          if (groups.every(G => Math.hypot(G.cx - cx, G.cy - cy) >= G.r + L.r + MARGIN)) break;
          cx += cellW * 0.12;
          cy += cellH * 0.05;
        }
      } else {
        // 2026-11-29: place each group in the first free spot of a spiral that
        // grows by the group's own size, so the picture stays compact instead
        // of leaving a big empty ring between groups.
        const step = Math.max(24, (L.r + MARGIN) * 0.55);
        let placed = false;
        for (let t = 1; t < 4000 && !placed; t++) {
          const dist = step * Math.sqrt(t), ang = t * 2.39996;   // golden-angle spiral
          cx = Math.cos(ang) * dist; cy = Math.sin(ang) * dist;
          if (groups.every(G => Math.hypot(G.cx - cx, G.cy - cy) >= G.r + L.r + MARGIN)) placed = true;
        }
      }
    }
    groups.push({ cx, cy, r: L.r, hub: L.hub, size: L.size });
    for (const v of L.members) { const p = pos.get(v)!; p.x += cx; p.y += cy; }
  }
  return { pos, groups };
}
