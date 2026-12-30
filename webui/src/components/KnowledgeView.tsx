// Knowledge base explorer (Web UI): a live graph of the notes and their links,
// a sortable list of notes, tags / fact categories / link types, and a side
// panel to read, edit, create or trash a note. Data: /api/knowledge/*.
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api';
import KnowledgeJobs, { type KnowledgeJob } from './KnowledgeJobs';
import KnowledgeHealth from './KnowledgeHealth';
import type { GEdge, GNode, GraphHandle, GraphSpacing, GraphStyle, LabelMode } from './KnowledgeGraph';
import { CategoriesCard, CategoryMergePanel, ConflictsSection, DuplicatesPanel, type Conflict } from './KnowledgeQuality';
import { SemanticCard } from './KnowledgeSemantic';
import { useSemanticStatus } from '../knowledgeSemantic';
import { useAutoClear } from '../notice';

const GearWrenchIcon: React.FC<{ size?: number }> = ({ size = 14 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" style={{ flexShrink: 0 }}>
    <circle cx="9" cy="14" r="2.6" />
    <path d="M9 9.2v1.2M9 17.6v1.2M4.2 14h1.2M12.6 14h1.2M5.6 10.6l.9.9M11.5 16.5l.9.9M12.4 10.6l-.9.9M6.5 16.5l-.9.9" />
    <path d="M14.7 6.3a4 4 0 0 0 5 5l-6.2 6.2a1.4 1.4 0 1 1-2-2l6.2-6.2a4 4 0 0 0-3-3Z" />
  </svg>
);

const KnowledgeGraph = React.lazy(() => import('./KnowledgeGraph'));
const KnowledgeImport = React.lazy(() => import('./KnowledgeImport'));
const KnowledgeDistilled = React.lazy(() => import('./KnowledgeDistilled'));
const KnowledgeOverview = React.lazy(() => import('./KnowledgeOverview'));
const KnowledgeUsage = React.lazy(() => import('./KnowledgeUsage'));
const KnowledgeTune = React.lazy(() => import('./KnowledgeTune'));
const KnowledgeSettings = React.lazy(() => import('./KnowledgeSettings'));
const KnowledgeAIResolve = React.lazy(() => import('./KnowledgeAIResolve'));
const KnowledgeEvaluate = React.lazy(() => import('./KnowledgeEvaluate'));
const NoteUsageLine = React.lazy(() =>
  import('./KnowledgeUsage').then(module => ({ default: module.NoteUsageLine }))
);

interface Count { name: string; count: number }
interface GraphNode extends GNode { updated: string | null; size: number; categories?: string[] }
interface GraphData {
  base: string;
  revision?: string;
  nodes: GraphNode[];
  edges: GEdge[];
  stats: { notes: number; observations: number; relations: number; missing: number; orphans: number; tags: number };
  tags: Count[];
  categories: Count[];
  relation_types: Count[];
  facets_partial?: boolean;
  page?: { cursor: number; next_cursor: number; limit: number; total_nodes: number; truncated: boolean };
}
interface NoteDetail {
  permalink: string;
  title: string;
  tags: string[];
  content: string;
  body: string;
  observations: { category: string; content: string; tags: string[]; source?: string | null }[];
  links: { type: string; target: string; label: string; exists: boolean }[];
  backlinks: { type: string; source: string; label: string }[];
  file: string;
  size: number;
  modified: string;
  conflicts?: Conflict[]; // 2026-10-24 (KB phase 2)
}

type Tab = 'overview' | 'graph' | 'notes' | 'tags' | 'distilled' | 'usage' | 'tune' | 'settings';
type ColorBy = 'group' | 'tag' | 'links' | 'none';

// Categorical palette (works on the dark and light themes).
const PALETTE = ['#58a6ff', '#3fb950', '#d29922', '#f778ba', '#a371f7', '#39c5cf', '#ff7b72', '#e3b341', '#7ee787', '#79c0ff'];
const BASE_KEY = 'zensynora_kb_base';
const VIEW_KEY = 'zensynora_kb_graph_view';   // 2026-10-31: colour, links, labels
const GRAPH_ENABLED_KEY = 'zensynora_kb_graph_enabled';
const GRAPH_RENDER_LIMIT = 1200;
const GRAPH_PAGE_SIZE = 1200;
const NOTE_RENDER_LIMIT = 500;
// Link-type colours: distinct from the note colours' blue so links stand out.
const LINK_PALETTE = ['#e3b341', '#3fb950', '#f778ba', '#39c5cf', '#ff7b72', '#a371f7', '#7ee787', '#79c0ff', '#d29922', '#58a6ff'];

interface GraphPrefs { colorBy: ColorBy; linkWeight: number; labels: LabelMode; style: GraphStyle; spacing: GraphSpacing }
function loadPrefs(): GraphPrefs {
  const def: GraphPrefs = { colorBy: 'group', linkWeight: 1, labels: 'auto', style: 'neurons', spacing: 'normal' };
  try {
    const v = JSON.parse(stored(VIEW_KEY) || '{}');
    return {
      colorBy: ['group', 'tag', 'links', 'none'].includes(v.colorBy) ? v.colorBy : def.colorBy,
      linkWeight: v.linkWeight === 2 ? 2 : 1,
      labels: ['auto', 'all', 'none'].includes(v.labels) ? v.labels : def.labels,
      style: ['neurons', 'classic', 'clusters', 'radial'].includes(v.style) ? v.style : def.style,
      spacing: ['compact', 'normal', 'airy', 'wide'].includes(v.spacing) ? v.spacing : def.spacing,
    };
  } catch { return def; }
}

function hashColor(s: string): string {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

function layoutHash(parts: { id: string }[], edgeCount: number): string {
  let hash = 0;
  for (const part of parts) {
    for (let i = 0; i < part.id.length; i++) hash = ((hash * 31) + part.id.charCodeAt(i)) >>> 0;
  }
  return `${hash.toString(36)}-${edgeCount}`;
}

function linkColor(degree: number): string {
  if (degree === 0) return '#8b949e';
  if (degree <= 2) return '#39c5cf';
  if (degree <= 5) return '#58a6ff';
  return '#a371f7';
}

function store(key: string, v: string) { try { localStorage.setItem(key, v); } catch { /* blocked */ } }
function stored(key: string): string | null { try { return localStorage.getItem(key); } catch { return null; } }

const KnowledgeView: React.FC = () => {
  const [bases, setBases] = useState<{ name: string; notes: number }[]>([]);
  const [base, setBase] = useState<string>(() => stored(BASE_KEY) || 'default');
  const [data, setData] = useState<GraphData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [tab, setTab] = useState<Tab>('overview');   // the infographic is the landing view
  const [usageQuery, setUsageQuery] = useState(''); // 2026-10-27: usage log filter from a note
  const [selected, setSelected] = useState<string | null>(null);
  const [importOpen, setImportOpen] = useState(false);  // KB phase 5: import dialog
  const [importTab, setImportTab] = useState<'link' | 'upload' | 'assimilate'>('link');  // 2026-11-29
  const [jobs, setJobs] = useState<KnowledgeJob[]>([]);  // 2026-11-29: background import/assimilation jobs
  const [detail, setDetail] = useState<NoteDetail | null>(null);
  const [detailErr, setDetailErr] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [creating, setCreating] = useState<{ name: string; tags: string; content: string } | null>(null);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  useAutoClear(notice, setNotice);  // 2026-11-08: success messages go away within 3 s
  // 2026-10-24 (KB phase 2): quality tools in the side panel
  const [side, setSide] = useState<{ type: 'dups' } | { type: 'ai' } | { type: 'eval' } | { type: 'catmerge'; from: string; to: string } | null>(null);
  const [catFilter, setCatFilter] = useState<string[]>([]);
  // filters
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<Set<string> | null>(null);
  const [searchNote, setSearchNote] = useState<string | null>(null);
  const [tagFilter, setTagFilter] = useState<string[]>([]);
  const [relFilter, setRelFilter] = useState<string[]>([]);
  const [hideMissing, setHideMissing] = useState(false);
  const [hideOrphans, setHideOrphans] = useState(false);
  const [depth, setDepth] = useState(0); // 0 = whole graph, else hops around the selected note
  const [prefs] = useState<GraphPrefs>(loadPrefs);
  const [colorBy, setColorBy] = useState<ColorBy>(prefs.colorBy);
  const [linkWeight, setLinkWeight] = useState<number>(prefs.linkWeight);
  const [labelMode, setLabelMode] = useState<LabelMode>(prefs.labels);
  const [graphStyle, setGraphStyle] = useState<GraphStyle>(prefs.style);
  const [spacing, setSpacing] = useState<GraphSpacing>(prefs.spacing);
  const [graphEnabled, setGraphEnabled] = useState(() => stored(GRAPH_ENABLED_KEY) !== 'false');
  const [bigGraph, setBigGraph] = useState(false); // 2026-10-31: graph over the whole window
  const [renderFullGraph, setRenderFullGraph] = useState(false);
  const [noteRenderLimit, setNoteRenderLimit] = useState(NOTE_RENDER_LIMIT);
  const orphansAuto = useRef<string | null>(null); // base for which "hide unlinked" was set automatically
  const [edgeLabels, setEdgeLabels] = useState(false);
  const [paused, setPaused] = useState(false);
  const [sort, setSort] = useState<{ key: 'title' | 'observations' | 'degree' | 'updated'; dir: 1 | -1 }>({ key: 'degree', dir: -1 });
  const graphRef = useRef<GraphHandle>(null);
  const searchSeq = useRef(0); // 2026-10-24 (review): only the latest search answer is used
  const basesController = useRef<AbortController | null>(null);
  const graphController = useRef<AbortController | null>(null);
  const detailController = useRef<AbortController | null>(null);
  const baseRef = useRef(base);

  const loadBases = useCallback(async () => {
    basesController.current?.abort();
    const controller = new AbortController();
    basesController.current = controller;
    try {
      const r = await api<{ bases: { name: string; notes: number }[] }>(
        '/api/knowledge/bases',
        { signal: controller.signal, timeoutMs: 15000 },
      );
      if (controller !== basesController.current) return;
      setBases(r.bases);
      if (!r.bases.some(b => b.name === baseRef.current)) setBase('default');
    } catch (e) {
      if ((e as Error).name !== 'AbortError') { /* shown by the graph load */ }
    }
  }, []);

  const load = useCallback(async () => {
    graphController.current?.abort();
    const controller = new AbortController();
    graphController.current = controller;
    setLoading(true);
    setError(null);
    try {
      const next = await api<GraphData>(
        `/api/knowledge/graph?base=${encodeURIComponent(base)}&limit=${GRAPH_PAGE_SIZE}&cursor=0`,
        { signal: controller.signal, timeoutMs: 45000 },
      );
      if (controller === graphController.current) setData(next);
    } catch (e) {
      if ((e as Error).name !== 'AbortError' && controller === graphController.current) {
        setError((e as Error).message);
      }
    } finally {
      if (controller === graphController.current) setLoading(false);
    }
  }, [base]);
  const loadMore = useCallback(async () => {
    if (!data?.page?.truncated || loadingMore) return;
    graphController.current?.abort();
    const controller = new AbortController();
    graphController.current = controller;
    setLoadingMore(true);
    try {
      const page = await api<GraphData>(
        `/api/knowledge/graph?base=${encodeURIComponent(base)}&limit=${GRAPH_PAGE_SIZE}&cursor=${data.page.next_cursor}`,
        { signal: controller.signal, timeoutMs: 45000 },
      );
      if (controller !== graphController.current) return;
      setData(current => {
        if (!current || current.base !== page.base || current.revision !== page.revision) return page;
        const nodeIds = new Set(current.nodes.map(node => node.id));
        const edgeIds = new Set(current.edges.map(edge => `${edge.source}\0${edge.target}\0${edge.type}`));
        return {
          ...current,
          nodes: [...current.nodes, ...page.nodes.filter(node => !nodeIds.has(node.id))],
          edges: [...current.edges, ...page.edges.filter(edge => !edgeIds.has(`${edge.source}\0${edge.target}\0${edge.type}`))],
          page: page.page,
        };
      });
    } catch (e) {
      if ((e as Error).name !== 'AbortError' && controller === graphController.current) setError((e as Error).message);
    } finally {
      if (controller === graphController.current) setLoadingMore(false);
    }
  }, [base, data, loadingMore]);
  const refreshVisibleGraphData = useCallback(async () => {
    // Mutations on other tabs must not wake the expensive graph payload merely
    // because the visualization preference is currently disabled.
    if (tab === 'notes' || tab === 'tags' || (tab === 'graph' && graphEnabled)) {
      await load();
    }
  }, [tab, graphEnabled, load]);

  useEffect(() => { loadBases(); }, [loadBases]);
  const semantic = useSemanticStatus(base, data);
  useEffect(() => {
    baseRef.current = base;
    store(BASE_KEY, base);
    graphController.current?.abort();
    detailController.current?.abort();
    setData(null);
    setLoading(false);
    setLoadingMore(false);
    setSelected(null);
    setTagFilter([]);
    setRelFilter([]);
    setCatFilter([]);
    setSide(null);
    setRenderFullGraph(false);
    setNoteRenderLimit(NOTE_RENDER_LIMIT);
  }, [base]);
  useEffect(() => {
    if (
      ((tab === 'graph' && graphEnabled) || tab === 'notes' || tab === 'tags')
      && (!data || data.base !== base)
    ) void load();
  }, [tab, graphEnabled, load, data, base]);
  useEffect(() => {
    store(GRAPH_ENABLED_KEY, graphEnabled ? 'true' : 'false');
  }, [graphEnabled]);
  useEffect(() => () => {
    basesController.current?.abort();
    graphController.current?.abort();
    detailController.current?.abort();
  }, []);

  const loadDetail = useCallback(async (id: string) => {
    detailController.current?.abort();
    const controller = new AbortController();
    detailController.current = controller;
    setDetailErr(null);
    try {
      const next = await api<NoteDetail>(
        `/api/knowledge/note/${encodeURIComponent(id)}?base=${encodeURIComponent(base)}`,
        { signal: controller.signal, timeoutMs: 30000 },
      );
      if (controller === detailController.current) setDetail(next);
    } catch (e) {
      if ((e as Error).name !== 'AbortError' && controller === detailController.current) {
        setDetail(null);
        setDetailErr((e as Error).message);
      }
    }
  }, [base]);

  useEffect(() => {
    setEditing(null);
    if (!selected || selected.startsWith('missing:')) { setDetail(null); setDetailErr(null); return; }
    loadDetail(selected);
  }, [selected, loadDetail]);

  // full-text search (debounced)
  useEffect(() => {
    const q = query.trim();
    const seq = ++searchSeq.current;
    if (!q) { setHits(null); setSearchNote(null); return; }
    const controller = new AbortController();
    const t = window.setTimeout(async () => {
      try {
        const r = await api<{ results: string[]; note?: string | null; partial?: boolean }>(
          `/api/knowledge/search?base=${encodeURIComponent(base)}&q=${encodeURIComponent(q)}`,
          { signal: controller.signal, timeoutMs: 30000 },
        );
        if (seq !== searchSeq.current) return; // a newer search was started meanwhile
        setSearchNote(r.partial ? (r.note || 'Some search strategies did not finish; these results are partial.') : null);
        setHits(new Set(r.results));
      } catch (e) {
        if (seq === searchSeq.current && (e as Error).name !== 'AbortError') {
          setHits(new Set());
          setSearchNote((e as Error).message);
        }
      }
    }, 250);
    return () => { window.clearTimeout(t); controller.abort(); };
  }, [query, base]);

  // ── Filtered graph ──
  const view = useMemo(() => {
    if (!data) return { nodes: [] as GraphNode[], edges: [] as GEdge[] };
    let edges = data.edges.filter(e => !relFilter.length || relFilter.includes(e.type));
    let keep = new Set(data.nodes.map(n => n.id));
    if (tagFilter.length || catFilter.length) {
      const tagged = new Set(data.nodes.filter(n => (!tagFilter.length || n.tags.some(t => tagFilter.includes(t)))
        && (!catFilter.length || (n.categories || []).some(c => catFilter.includes(c)))).map(n => n.id));
      // keep tagged notes and what they link to directly
      keep = new Set(tagged);
      edges.forEach(e => { if (tagged.has(e.source)) keep.add(e.target); if (tagged.has(e.target)) keep.add(e.source); });
    }
    if (hits) {
      const h = new Set(hits);
      edges.forEach(e => { if (hits.has(e.source)) h.add(e.target); if (hits.has(e.target)) h.add(e.source); });
      keep = new Set([...keep].filter(id => h.has(id)));
    }
    if (depth > 0 && selected && keep.has(selected)) {
      let frontier = new Set([selected]);
      const near = new Set([selected]);
      for (let d = 0; d < depth; d++) {
        const next = new Set<string>();
        edges.forEach(e => {
          if (frontier.has(e.source) && !near.has(e.target)) next.add(e.target);
          if (frontier.has(e.target) && !near.has(e.source)) next.add(e.source);
        });
        next.forEach(x => near.add(x));
        frontier = next;
      }
      keep = new Set([...keep].filter(id => near.has(id)));
    }
    let nodes = data.nodes.filter(n => keep.has(n.id) && !(hideMissing && n.missing));
    const ids = new Set(nodes.map(n => n.id));
    edges = edges.filter(e => ids.has(e.source) && ids.has(e.target));
    if (hideOrphans) {
      const linked = new Set<string>();
      edges.forEach(e => { linked.add(e.source); linked.add(e.target); });
      nodes = nodes.filter(n => linked.has(n.id) || n.id === selected);
    }
    let limited = false;
    if (!renderFullGraph && nodes.length > GRAPH_RENDER_LIMIT) {
      limited = true;
      const selectedNode = selected ? nodes.find(n => n.id === selected) : undefined;
      const ranked = [...nodes].sort((a, b) => b.degree - a.degree).slice(0, GRAPH_RENDER_LIMIT);
      if (selectedNode && !ranked.some(n => n.id === selectedNode.id)) ranked[ranked.length - 1] = selectedNode;
      nodes = ranked;
      const ids = new Set(nodes.map(n => n.id));
      edges = edges.filter(e => ids.has(e.source) && ids.has(e.target));
    }
    return { nodes, edges, limited, total: data.page?.total_nodes || data.nodes.length };
  }, [data, tagFilter, catFilter, relFilter, hits, depth, selected, hideMissing, hideOrphans, renderFullGraph]);

  useEffect(() => {
    const t = window.setTimeout(() => graphRef.current?.fit(), 60);
    if (!bigGraph) return () => window.clearTimeout(t);
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') setBigGraph(false); };
    window.addEventListener('keydown', esc);
    return () => { window.clearTimeout(t); window.removeEventListener('keydown', esc); };
  }, [bigGraph]);

  // 2026-10-31: remember the graph's look
  useEffect(() => { store(VIEW_KEY, JSON.stringify({ colorBy, linkWeight, labels: labelMode, style: graphStyle, spacing })); }, [colorBy, linkWeight, labelMode, graphStyle, spacing]);

  // Many unlinked notes hide the linked ones: start with them hidden (once per base).
  useEffect(() => {
    if (!data || orphansAuto.current === base) return;
    orphansAuto.current = base;
    if (data.stats.notes > 30 && data.stats.orphans / data.stats.notes > 0.4) setHideOrphans(true);
  }, [data, base]);

  // Groups: notes connected by links (largest group first); unlinked notes are grey.
  const groupOf = useMemo(() => {
    const parent = new Map<string, string>();
    const find = (x: string): string => {
      let r = x;
      while (parent.get(r) !== r) r = parent.get(r)!;
      let c = x;
      while (parent.get(c) !== r) { const n = parent.get(c)!; parent.set(c, r); c = n; }
      return r;
    };
    for (const n of data?.nodes || []) parent.set(n.id, n.id);
    for (const e of data?.edges || []) {
      if (!parent.has(e.source) || !parent.has(e.target)) continue;
      const a = find(e.source), b = find(e.target);
      if (a !== b) parent.set(a, b);
    }
    const size = new Map<string, number>();
    for (const id of parent.keys()) { const r = find(id); size.set(r, (size.get(r) || 0) + 1); }
    const rank = new Map([...size.entries()].filter(([, n]) => n > 1).sort((a, b) => b[1] - a[1]).map(([r], i) => [r, i]));
    const out = new Map<string, number>();
    for (const id of parent.keys()) { const i = rank.get(find(id)); out.set(id, i === undefined ? -1 : i); }
    return { of: out, groups: rank.size, sizes: [...size.values()].filter(n => n > 1).sort((a, b) => b - a) };
  }, [data]);

  const relColor = useMemo(() => {
    const m = new Map<string, string>();
    (data?.relation_types || []).forEach((t, i) => m.set(t.name, LINK_PALETTE[i % LINK_PALETTE.length]));
    return (type: string) => m.get(type) || '#8b949e';
  }, [data]);

  const tagColor = useMemo(() => {
    const m = new Map<string, string>();
    (data?.tags || []).forEach((t, i) => m.set(t.name, i < PALETTE.length ? PALETTE[i] : hashColor(t.name)));
    return m;
  }, [data]);

  const tagRank = useMemo(() => new Map((data?.tags || []).map((t, i) => [t.name, i])), [data]);

  const colorOf = useCallback((n: GNode) => {
    if (colorBy === 'group') {
      const g = groupOf.of.get(n.id) ?? -1;
      return g < 0 ? '#6e7681' : PALETTE[g % PALETTE.length];
    }
    if (colorBy === 'links') return linkColor(n.degree);
    if (colorBy === 'none') return '#58a6ff';
    // the note's most used tag (the legend lists the most used tags first)
    const pool = tagFilter.length ? n.tags.filter(x => tagFilter.includes(x)) : n.tags;
    const t = [...(pool.length ? pool : n.tags)].sort((x, y) => (tagRank.get(x) ?? 1e9) - (tagRank.get(y) ?? 1e9))[0];
    return t ? tagColor.get(t) || hashColor(t) : '#8b949e';
  }, [colorBy, tagColor, tagRank, tagFilter, groupOf]);

  const toggle = (list: string[], v: string, set: (x: string[]) => void) => set(list.includes(v) ? list.filter(x => x !== v) : [...list, v]);

  const select = (id: string | null) => {
    setSelected(id);
    if (id) setSide(null);
    if (id && tab === 'graph') graphRef.current?.focus(id);
  };

  const toggleGraph = () => {
    setGraphEnabled(enabled => {
      const next = !enabled;
      if (!next) {
        graphController.current?.abort();
        setLoading(false);
        setBigGraph(false);
      }
      return next;
    });
  };

  // ── Note actions ──
  const saveEdit = async () => {
    if (!detail || editing == null) return;
    setSaving(true);
    try {
      const d = await api<NoteDetail>(`/api/knowledge/note/${encodeURIComponent(detail.permalink)}?base=${encodeURIComponent(base)}`, {
        method: 'PUT', body: JSON.stringify({ content: editing }),
      });
      setDetail(d);
      setEditing(null);
      setNotice({ ok: true, text: `Saved “${d.title}”.` });
      void refreshVisibleGraphData();
    } catch (e) {
      setNotice({ ok: false, text: (e as Error).message });
    } finally {
      setSaving(false);
    }
  };

  const trash = async () => {
    if (!detail || !window.confirm(`Move “${detail.title}” to the trash folder? You can move the file back later.`)) return;
    try {
      const r = await api<{ moved_to: string }>(`/api/knowledge/note/${encodeURIComponent(detail.permalink)}?base=${encodeURIComponent(base)}`, { method: 'DELETE' });
      setNotice({ ok: true, text: `Moved to ${r.moved_to}` });
      setSelected(null);
      void refreshVisibleGraphData();
      loadBases();
    } catch (e) {
      setNotice({ ok: false, text: (e as Error).message });
    }
  };

  const create = async () => {
    if (!creating?.name.trim()) return;
    setSaving(true);
    try {
      const d = await api<NoteDetail>(`/api/knowledge/note?base=${encodeURIComponent(base)}`, {
        method: 'POST',
        body: JSON.stringify({ name: creating.name, tags: creating.tags.split(/[,\s]+/).filter(Boolean), content: creating.content }),
      });
      setCreating(null);
      setNotice({ ok: true, text: `Created “${d.title}”.` });
      await refreshVisibleGraphData();
      loadBases();
      setSelected(d.permalink);
    } catch (e) {
      setNotice({ ok: false, text: (e as Error).message });
    } finally {
      setSaving(false);
    }
  };

  // 2026-10-23: add tags, facts and links to plain notes with the default model.
  const [enriching, setEnriching] = useState(false);
  const enrich = async () => {
    setEnriching(true);
    setNotice(null);
    try {
      const r = await api<{ enriched: unknown[]; failed: unknown[]; remaining: number; stopped: string; facts: number; links: number }>(
        `/api/knowledge/enrich?base=${encodeURIComponent(base)}`, { method: 'POST', body: JSON.stringify({ limit: 10 }) });
      const parts = [`Added tags/facts/links to ${r.enriched.length} note(s) (${r.facts} facts, ${r.links} links).`];
      if (r.remaining > 0) parts.push(`${r.remaining} plain note(s) left — click again for the next batch.`);
      if (r.stopped) parts.push(`Stopped: ${r.stopped}`);
      setNotice({ ok: !r.stopped, text: parts.join(' ') });
      await refreshVisibleGraphData();
    } catch (e) {
      setNotice({ ok: false, text: (e as Error).message });
    } finally {
      setEnriching(false);
    }
  };

  const sync = async () => {
    setLoading(true);
    try {
      const r = await api<{ stats: Record<string, number> }>(`/api/knowledge/sync?base=${encodeURIComponent(base)}`, { method: 'POST' });
      const s = Object.entries(r.stats || {}).filter(([, v]) => typeof v === 'number' && v > 0).map(([k, v]) => `${v} ${k}`).join(', ');
      setNotice({ ok: true, text: `Search index rebuilt${s ? ` — ${s}` : ''}.` });
    } catch (e) {
      setNotice({ ok: false, text: (e as Error).message });
    }
    await refreshVisibleGraphData();
  };

  // after a conflict / merge action: message, reload the graph, the open note and the categories
  const qualityDone = (text: string, ok: boolean) => {
    setNotice({ ok, text });
    if (!ok) return;
    void refreshVisibleGraphData(); // new graph data also reloads the category card
    if (selected && !selected.startsWith('missing:')) loadDetail(selected);
  };

  const missingTitle = selected?.startsWith('missing:') ? data?.nodes.find(n => n.id === selected)?.title || selected.slice(8) : null;

  const sortedNotes = useMemo(() => {
    const list = (data?.nodes || []).filter(n => !n.missing && (!hits || hits.has(n.id)) && (!tagFilter.length || n.tags.some(t => tagFilter.includes(t)))
      && (!catFilter.length || (n.categories || []).some(c => catFilter.includes(c))));
    const { key, dir } = sort;
    return [...list].sort((a, b) => {
      const va = a[key] ?? '', vb = b[key] ?? '';
      return (typeof va === 'string' ? va.localeCompare(String(vb)) : (va as number) - (vb as number)) * dir;
    });
  }, [data, hits, tagFilter, catFilter, sort]);

  const sortBtn = (key: typeof sort.key, label: string) => (
    <button type="button" className="kb-sort" onClick={() => setSort(s => ({ key, dir: s.key === key ? (s.dir === 1 ? -1 : 1) : (key === 'title' ? 1 : -1) }))}>
      {label}{sort.key === key ? (sort.dir === 1 ? ' ▲' : ' ▼') : ''}
    </button>
  );

  const maxTag = Math.max(1, ...(data?.tags || []).map(t => t.count));
  const maxRel = Math.max(1, ...(data?.relation_types || []).map(t => t.count));

  return (
    <div className="kb-view">
      <div className="kb-toolbar">
        <select className="field-input kb-base" value={base} onChange={e => setBase(e.target.value)} aria-label="Knowledge base">
          {bases.length === 0 && <option value={base}>{base}</option>}
          {bases.map(b => <option key={b.name} value={b.name}>{b.name === 'default' ? 'Shared (default)' : b.name} · {b.notes}</option>)}
        </select>
        <input className="field-input kb-search" placeholder="Search notes and facts…" value={query} onChange={e => setQuery(e.target.value)} />
        <span className="muted small" title="Every query searches words, meaning, links, and time together">
          All four searches
        </span>
        {query.trim() && searchNote && <span className="muted small" role="status">{searchNote}</span>}
        <div className="kb-tabs" role="tablist">
          {(['overview', 'graph', 'notes', 'tags', 'distilled', 'usage', 'tune', 'settings'] as Tab[]).map(t => (
            <button key={t} role="tab" aria-selected={tab === t} className={`settings-tab ${tab === t ? 'active' : ''}`}
              onClick={() => setTab(t)}
              title={t === 'settings' ? 'Knowledge base settings' : undefined}
              style={t === 'settings' ? { display: 'inline-flex', alignItems: 'center', gap: '6px' } : undefined}>
              {t === 'settings' && <GearWrenchIcon size={14} />}
              {t === 'overview' ? 'Overview' : t === 'graph' ? 'Graph' : t === 'notes' ? 'Notes' : t === 'tags' ? 'Tags & types' : t === 'distilled' ? 'Distilled' : t === 'usage' ? 'Usage' : t === 'tune' ? 'Tune' : 'Settings'}
            </button>
          ))}
        </div>
        <div className="kb-actions">
          <button type="button" className={`ghost-btn ${graphEnabled ? '' : 'muted'}`}
            aria-pressed={graphEnabled} onClick={toggleGraph}
            title={graphEnabled
              ? 'Turn graph visualization off to avoid loading and animating the canvas'
              : 'Turn graph visualization on'}>
            {graphEnabled ? '◉ Graph on' : '○ Graph off'}
          </button>
          <button type="button" className="ghost-btn" onClick={() => setCreating({ name: '', tags: '', content: '' })}>+ New note</button>
          <button type="button" className="ghost-btn" disabled={loading} onClick={sync} title="Re-read every markdown file into the search index">↻ Re-index</button>
          <button type="button" className="ghost-btn" onClick={() => { setImportTab('link'); setImportOpen(true); }}
            title="Read a web page, GitHub repository, folder or document into linked notes, or import ChatGPT / Claude / MCP memory / Obsidian exports">⇪ Import</button>
          <button type="button" className="ghost-btn" onClick={() => { setImportTab('assimilate'); setImportOpen(true); }}
            title="Deep research: give a topic, question, URL or file — ZenSynora plans the sub-questions, searches the web, reads the pages and writes one overview note that links every source">🧠 Assimilation</button>
          {data && data.stats.notes > 1 && (
            <button type="button" className="ghost-btn" onClick={() => { setCreating(null); setSelected(null); setSide({ type: 'dups' }); }}
              title="Curate notes that look like duplicates: merge a pair, merge all identical ones, or mark a pair as different">⧉ Duplicates</button>
          )}
          {data && data.stats.notes > 1 && (
            <button type="button" className="ghost-btn" onClick={() => { setCreating(null); setSelected(null); setSide({ type: 'ai' }); }}
              title="The default model proposes how to settle conflicts and duplicates; you approve before anything changes">🤖 AI resolve</button>
          )}
          {data && data.stats.notes > 0 && (
            <button type="button" className="ghost-btn" onClick={() => { setCreating(null); setSelected(null); setSide({ type: 'eval' }); }}
              title="Check notes, links, tags and embeddings; mark them valid or invalid with a proposed fix (1 / 10 / 100, rules or AI, or at idle time)">✔ Evaluate</button>
          )}
          {data && data.stats.notes > 0 && (
            <button type="button" className="ghost-btn" disabled={enriching}
              title="Ask the default model to add tags, facts and links to notes that have none (10 per click; the text is not changed)"
              onClick={enrich}>{enriching ? 'Working…' : '✨ Add tags & links'}</button>
          )}
        </div>
      </div>

      {data && (
        <div className="kb-stats">
          <span><b>{data.stats.notes}</b> notes</span>
          <span><b>{data.stats.observations}</b> facts</span>
          <span><b>{data.stats.relations}</b> links</span>
          <span><b>{data.stats.tags}</b> tags</span>
          <span title="Linked to, but no note exists yet"><b>{data.stats.missing}</b> missing</span>
          <span title="Notes with no links"><b>{data.stats.orphans}</b> unlinked</span>
          {semantic.st?.enabled && (
            <button type="button" className="chip small-chip" onClick={() => setTab('tags')}
              title={semantic.st.reason || 'Notes with vectors for semantic search (details under Tags & types)'}>
              <b>{semantic.st.embedded}</b>/{semantic.st.notes} embedded{semantic.st.installed ? '' : ' · not installed'}
            </button>
          )}
          {data.nodes.some(n => n.conflicts) && (
            <span title="Notes with facts that contradict each other (open a note to resolve)" style={{ color: '#d29922' }}>
              <b>{data.nodes.filter(n => n.conflicts).length}</b> ⚠ with conflicts</span>
          )}
          {(tagFilter.length > 0 || catFilter.length > 0 || relFilter.length > 0 || hits) && (
            <button type="button" className="chip small-chip" onClick={() => { setTagFilter([]); setCatFilter([]); setRelFilter([]); setQuery(''); }}>✕ Clear filters</button>
          )}
        </div>
      )}
      <KnowledgeHealth base={base} reloadKey={data} onReindexed={() => { void refreshVisibleGraphData(); }} />
      {notice && <div className={`notice ${notice.ok ? '' : 'error'}`} onClick={() => setNotice(null)}>{notice.text}</div>}
      {error && (tab === 'graph' || tab === 'notes' || tab === 'tags') && (
        <div className="notice error">
          Could not load the knowledge browser: {error}
          {' '}<button className="ghost-btn" onClick={load}>Retry</button>
          {' '}The Overview and other knowledge tools remain available.
        </div>
      )}

      <React.Suspense fallback={<div className="kb-empty muted">Loading this Knowledge view…</div>}>
      <div className={`kb-main ${selected || creating || side ? 'with-panel' : ''}`}>
        <div className="kb-content">
          {tab === 'graph' && !graphEnabled && (
            <div className="kb-empty">
              Graph visualization is off, so no canvas or layout work is running.
              {' '}<button type="button" className="ghost-btn" onClick={toggleGraph}>Enable graph</button>
            </div>
          )}

          {tab === 'graph' && graphEnabled && (
            <div className={`kb-graph-card ${bigGraph ? 'kb-graph-full' : ''}`}>
              <div className="kb-graph-controls">
                <label title="Neurons: each group of linked notes fans out from its main note, groups apart. Clusters: a tidy grid of tight groups. Radial: every group on one big circle. Classic: all notes pull and push each other.">Style
                  <select className="field-input" value={graphStyle} onChange={e => setGraphStyle(e.target.value as GraphStyle)}>
                    <option value="neurons">neurons</option>
                    <option value="clusters">clusters</option>
                    <option value="radial">radial</option>
                    <option value="classic">classic</option>
                  </select>
                </label>
                <label title="How much room each note gets: compact packs them, wide spreads them out">Spacing
                  <select className="field-input" value={spacing} onChange={e => setSpacing(e.target.value as GraphSpacing)}>
                    <option value="compact">compact</option>
                    <option value="normal">normal</option>
                    <option value="airy">airy</option>
                    <option value="wide">wide</option>
                  </select>
                </label>
                <label>Colour
                  <select className="field-input" value={colorBy} onChange={e => setColorBy(e.target.value as ColorBy)}>
                    <option value="group">by group (linked notes)</option><option value="tag">by tag</option>
                    <option value="links">by number of links</option><option value="none">one colour</option>
                  </select>
                </label>
                <label title="How strongly links are drawn">Links
                  <select className="field-input" value={linkWeight} onChange={e => setLinkWeight(Number(e.target.value))}>
                    <option value={1}>normal</option><option value={2}>bold</option>
                  </select>
                </label>
                <label title="Which note names to show (they never overlap)">Names
                  <select className="field-input" value={labelMode} onChange={e => setLabelMode(e.target.value as LabelMode)}>
                    <option value="auto">auto</option><option value="all">all that fit</option><option value="none">only selected</option>
                  </select>
                </label>
                <label title="Show only the notes this many links away from the selected one">Around selected
                  <select className="field-input" value={depth} onChange={e => setDepth(Number(e.target.value))}>
                    <option value={0}>whole graph</option><option value={1}>1 link</option><option value={2}>2 links</option><option value={3}>3 links</option>
                  </select>
                </label>
                <label className="kb-check"><input type="checkbox" checked={edgeLabels} onChange={e => setEdgeLabels(e.target.checked)} /> link names</label>
                <label className="kb-check"><input type="checkbox" checked={hideMissing} onChange={e => setHideMissing(e.target.checked)} /> hide missing</label>
                <label className="kb-check"><input type="checkbox" checked={hideOrphans} onChange={e => setHideOrphans(e.target.checked)} /> hide unlinked</label>
                <span className="kb-spacer" />
                <button type="button" className="ghost-btn" onClick={() => graphRef.current?.fit()} title="Fit everything in view">⤢ Fit</button>
                <button type="button" className="ghost-btn" onClick={() => setBigGraph(b => !b)} title={bigGraph ? 'Back to the page (Esc)' : 'Show the graph over the whole window'}>
                  {bigGraph ? '✕ Close full screen' : '⛶ Full screen'}
                </button>
                {graphStyle === 'classic' && <>
                  <button type="button" className="ghost-btn" onClick={() => setPaused(p => !p)}>{paused ? '▶ Resume' : '⏸ Freeze'}</button>
                  <button type="button" className="ghost-btn" onClick={() => { setPaused(false); graphRef.current?.reheat(); }} title="Unpin every note and lay the graph out again">⟳ Re-layout</button>
                </>}
                {graphStyle !== 'classic' && (
                  <button type="button" className="ghost-btn" onClick={() => graphRef.current?.reheat()} title="Lay the graph out again with the current style and spacing">⟳ Re-layout</button>
                )}
              </div>
              {view.limited && (
                <div className="notice kb-graph-limit">
                  Showing the {GRAPH_RENDER_LIMIT.toLocaleString()} most connected notes from {view.total.toLocaleString()} to keep the graph responsive.
                  {' '}<button type="button" className="ghost-btn" onClick={() => setRenderFullGraph(true)}>Render all</button>
                </div>
              )}
              {data?.page?.truncated && (
                <div className="notice kb-graph-limit">
                  Loaded {data.nodes.length.toLocaleString()} of {data.page.total_nodes.toLocaleString()} graph nodes.
                  {data.facets_partial && ' Filters and type totals cover the loaded page.'}
                  {' '}<button type="button" className="ghost-btn" disabled={loadingMore} onClick={() => void loadMore()}>
                    {loadingMore ? 'Loading…' : `Load next ${Math.min(GRAPH_PAGE_SIZE, data.page.total_nodes - data.nodes.length).toLocaleString()}`}
                  </button>
                </div>
              )}
              {loading && !data ? (
                <div className="kb-empty" role="status">Building the knowledge graph… The rest of the page remains available.</div>
              ) : !loading && data && view.nodes.length === 0 ? (
                <div className="kb-empty">
                  {data.stats.notes === 0
                    ? <>This knowledge base is empty. Agents add notes when they learn something (the <code>write_to_knowledge</code> tool), or click <b>+ New note</b>.</>
                    : <>No notes match the filters.</>}
                </div>
              ) : (
                <KnowledgeGraph ref={graphRef} nodes={view.nodes} edges={view.edges} selected={selected} onSelect={select}
                  colorOf={colorOf} showEdgeLabels={edgeLabels} paused={paused}
                  edgeColorOf={relColor} linkWeight={linkWeight} labelMode={labelMode} graphStyle={graphStyle}
                  spacing={spacing}
                  layoutKey={`${base}:${data?.revision || 'legacy'}:${graphStyle}:${spacing}:${layoutHash(view.nodes, view.edges.length)}`} />
              )}
              <div className="kb-legend">
                {hideOrphans && data && data.stats.orphans > 0 && (
                  <button type="button" className="kb-legend-item kb-legend-note" onClick={() => setHideOrphans(false)}
                    title="Show the notes that have no links (they go on an outer ring)">
                    {data.stats.orphans} unlinked notes hidden — show them
                  </button>
                )}
                {(data?.relation_types || []).length > 0 && (
                  <span className="kb-legend-row">
                    <span className="muted small">Links:</span>
                    {(data?.relation_types || []).slice(0, 8).map(t => (
                      <button type="button" key={t.name} className={`kb-legend-item ${relFilter.includes(t.name) ? 'active' : ''}`}
                        onClick={() => toggle(relFilter, t.name, setRelFilter)} title="Show only this kind of link">
                        <span className="kb-swatch kb-swatch-line" style={{ background: relColor(t.name) }} />{t.name.replace(/_/g, ' ')} <span className="muted small">{t.count}</span>
                      </button>
                    ))}
                  </span>
                )}
                {colorBy === 'group' && groupOf.groups > 0 && (
                  <span className="kb-legend-item muted small">
                    {groupOf.groups} group{groupOf.groups === 1 ? '' : 's'} of linked notes (largest: {groupOf.sizes[0]}) · grey = no links
                  </span>
                )}
                {colorBy === 'tag' && (data?.tags || []).slice(0, 10).map(t => (
                  <button type="button" key={t.name} className={`kb-legend-item ${tagFilter.includes(t.name) ? 'active' : ''}`}
                    onClick={() => toggle(tagFilter, t.name, setTagFilter)} title="Show only notes with this tag">
                    <span className="kb-swatch" style={{ background: tagColor.get(t.name) }} />#{t.name}
                  </button>
                ))}
                {colorBy === 'links' && [['0', 0], ['1–2', 1], ['3–5', 3], ['6+', 6]].map(([l, d]) => (
                  <span key={l} className="kb-legend-item"><span className="kb-swatch" style={{ background: linkColor(d as number) }} />{l} links</span>
                ))}
                <span className="kb-legend-item"><span className="kb-swatch missing" />missing note</span>
                {data?.nodes.some(n => n.conflicts) && <span className="kb-legend-item"><span className="kb-swatch" style={{ background: '#d29922', width: 8, height: 8 }} />has conflicts</span>}
                <span className="muted small kb-hint">{graphStyle === 'classic' ? 'Drag to pan · wheel to zoom · drag a note to pin it · double-click to unpin' : 'Drag to pan · wheel to zoom · click a note to open it · hover to see its links'}</span>
              </div>
            </div>
          )}

          {tab === 'notes' && (
            <div className="kb-table-card">
              <div className="kb-table">
                <div className="kb-row kb-head">
                  {sortBtn('title', 'Note')}<span>Tags</span>{sortBtn('observations', 'Facts')}{sortBtn('degree', 'Links')}{sortBtn('updated', 'Updated')}
                </div>
                {sortedNotes.slice(0, noteRenderLimit).map(n => (
                  <button type="button" key={n.id} className={`kb-row ${selected === n.id ? 'active' : ''}`} onClick={() => select(n.id)}>
                    <span className="kb-title"><span className="kb-swatch" style={{ background: colorOf(n) }} />{n.title}
                      {n.preview && <span className="muted small kb-preview">{n.preview}</span>}</span>
                    <span className="kb-tags">{n.tags.slice(0, 4).map(t => <span key={t} className="kb-tag">#{t}</span>)}</span>
                    <span>{n.observations}</span>
                    <span>{n.degree}</span>
                    <span className="muted small">{n.updated ? n.updated.slice(0, 16).replace('T', ' ') : '—'}</span>
                  </button>
                ))}
                {sortedNotes.length === 0 && <div className="kb-empty">No notes{hits || tagFilter.length ? ' match the filters' : ' yet'}.</div>}
                {sortedNotes.length > noteRenderLimit && (
                  <div className="kb-empty">
                    Showing {noteRenderLimit.toLocaleString()} of {sortedNotes.length.toLocaleString()} notes.
                    {' '}<button type="button" className="ghost-btn" onClick={() => setNoteRenderLimit(n => n + NOTE_RENDER_LIMIT)}>Show more</button>
                  </div>
                )}
              </div>
            </div>
          )}

          {tab === 'distilled' && (
            // 2026-10-24 (KB phase 4): persona, scenarios, facts with drill-down
            <KnowledgeDistilled base={base} onOpenNote={p => { setCreating(null); setSide(null); select(p); }} />
          )}

          {tab === 'overview' && (
            // 2026-11-01: the knowledge base on one screen (infographic)
            <KnowledgeOverview key={base} base={base}
              onOpenNote={p => { setCreating(null); setSide(null); select(p); }}
              onReviewDuplicates={() => { setCreating(null); setSelected(null); setSide({ type: 'dups' }); }} />
          )}
          {tab === 'usage' && (
            // 2026-10-27: usage log (which agent used which notes, for what) and benchmarks
            <KnowledgeUsage key={`${base}:${usageQuery}`} base={base} initialNote={usageQuery}
              onOpenNote={p => { setCreating(null); setSide(null); select(p); }} />
          )}

          {tab === 'tune' && (
            // 2026-11-11: thresholds, decay, embedding model, relevance test, relations
            <KnowledgeTune key={base} base={base} onChanged={() => { void refreshVisibleGraphData(); semantic.refresh(); }}
              onOpenNote={p => { setCreating(null); setSide(null); select(p); }} />
          )}

          {tab === 'settings' && (
            <KnowledgeSettings key={base} base={base} onChanged={() => { void refreshVisibleGraphData(); semantic.refresh(); }} />
          )}

          {tab === 'tags' && data && (
            <div className="kb-tags-grid">
              <section className="settings-card">
                <h3>Tags</h3>
                <p className="muted small">Click a tag to filter the graph and the notes.</p>
                <div className="kb-cloud">
                  {data.tags.map(t => (
                    <button type="button" key={t.name} className={`kb-cloud-tag ${tagFilter.includes(t.name) ? 'active' : ''}`}
                      style={{ fontSize: `${0.8 + (t.count / maxTag) * 0.7}rem`, borderColor: tagColor.get(t.name) }}
                      onClick={() => toggle(tagFilter, t.name, setTagFilter)}>
                      #{t.name} <span className="muted">{t.count}</span>
                    </button>
                  ))}
                  {data.tags.length === 0 && <span className="muted">No tags yet.</span>}
                </div>
              </section>
              <SemanticCard base={base} status={semantic} />
              <CategoriesCard base={base} reloadKey={data} active={catFilter}
                onToggle={c => toggle(catFilter, c, setCatFilter)}
                onMerge={sg => { setCreating(null); setSelected(null); setSide({ type: 'catmerge', from: sg.from, to: sg.to }); }} />
              <section className="settings-card">
                <h3>Link types</h3>
                <p className="muted small">Links are lines like <code>- uses [[Other note]]</code>. Click to show only that type.</p>
                {data.relation_types.map(c => (
                  <button type="button" className={`kb-bar ${relFilter.includes(c.name) ? 'active' : ''}`} key={c.name} onClick={() => toggle(relFilter, c.name, setRelFilter)}>
                    <span>{c.name.replace(/_/g, ' ')}</span>
                    <span className="kb-bar-track"><span className="kb-bar-fill alt" style={{ width: `${(c.count / maxRel) * 100}%` }} /></span><b>{c.count}</b></button>
                ))}
                {data.relation_types.length === 0 && <span className="muted">No links yet.</span>}
              </section>
            </div>
          )}
        </div>

        {(selected || creating || side) && (
          <aside className="kb-panel">
            <button type="button" className="kb-close ghost-btn" onClick={() => { setSelected(null); setCreating(null); setSide(null); }} aria-label="Close">✕</button>

            {!creating && side?.type === 'dups' && (
              <DuplicatesPanel base={base} onDone={qualityDone} onCancel={() => setSide(null)}
                onAi={() => setSide({ type: 'ai' })}
                onOpen={id => { setSide(null); select(id); }} />
            )}
            {!creating && side?.type === 'eval' && (
              <KnowledgeEvaluate base={base} onDone={qualityDone} onOpen={id => { setSide(null); select(id); }} />
            )}
            {!creating && side?.type === 'ai' && (
              <KnowledgeAIResolve base={base} onDone={qualityDone} onOpen={id => { setSide(null); select(id); }} />
            )}
            {!creating && side?.type === 'catmerge' && (
              <CategoryMergePanel base={base} from={side.from} to={side.to} onCancel={() => setSide(null)}
                onDone={(t, ok) => { setSide(null); qualityDone(t, ok); }} />
            )}

            {creating && (
              <div className="kb-detail">
                <h3>New note</h3>
                <div className="field"><label className="field-label">Name</label>
                  <input className="field-input" autoFocus value={creating.name} onChange={e => setCreating({ ...creating, name: e.target.value })} placeholder="e.g. Home server" /></div>
                <div className="field"><label className="field-label">Tags</label>
                  <input className="field-input" value={creating.tags} onChange={e => setCreating({ ...creating, tags: e.target.value })} placeholder="homelab, linux" /></div>
                <div className="field"><label className="field-label">Text</label>
                  <textarea className="field-input kb-editor" rows={10} value={creating.content} onChange={e => setCreating({ ...creating, content: e.target.value })}
                    placeholder={'Free text, plus optional facts and links:\n- [fact] Runs Ubuntu 24.04 #os\n- uses [[Docker]]'} /></div>
                <div className="kb-buttons">
                  <button type="button" className="primary-btn" disabled={saving || !creating.name.trim()} onClick={create}>{saving ? 'Creating…' : 'Create note'}</button>
                  <button type="button" className="ghost-btn" onClick={() => setCreating(null)}>Cancel</button>
                </div>
              </div>
            )}

            {!creating && !side && missingTitle && (
              <div className="kb-detail">
                <h3>{missingTitle}</h3>
                <p className="muted">Other notes link to this, but it has no note yet.</p>
                <button type="button" className="primary-btn" onClick={() => setCreating({ name: missingTitle, tags: '', content: '' })}>Create this note</button>
              </div>
            )}

            {!creating && !side && detailErr && <div className="notice error">{detailErr}</div>}

            {!creating && !side && detail && (
              <div className="kb-detail">
                <h3>{detail.title}</h3>
                <div className="kb-tags">{detail.tags.map(t => <span key={t} className="kb-tag" style={{ borderColor: tagColor.get(t) }}>#{t}</span>)}</div>
                <div className="muted small kb-meta" title={detail.file}>{detail.permalink}.md · {detail.modified} · {(detail.size / 1024).toFixed(1)} KB</div>
                <NoteUsageLine base={base} permalink={detail.permalink} onShow={() => { setUsageQuery(detail.permalink); setTab('usage'); }} />

                {editing != null ? (
                  <>
                    <textarea className="field-input kb-editor" rows={18} value={editing} onChange={e => setEditing(e.target.value)} spellCheck={false} />
                    <p className="muted small">Facts: <code>- [category] text #tag</code> · links: <code>- relation [[Note]]</code></p>
                    <div className="kb-buttons">
                      <button type="button" className="primary-btn" disabled={saving} onClick={saveEdit}>{saving ? 'Saving…' : 'Save'}</button>
                      <button type="button" className="ghost-btn" onClick={() => setEditing(null)}>Cancel</button>
                    </div>
                  </>
                ) : (
                  <>
                    <div className="kb-buttons">
                      <button type="button" className="ghost-btn" onClick={() => setEditing(detail.content)}>✎ Edit</button>
                      {tab !== 'graph' && <button type="button" className="ghost-btn" onClick={() => {
                        setGraphEnabled(true);
                        setTab('graph');
                        window.setTimeout(() => graphRef.current?.focus(detail.permalink), 50);
                      }}>◎ Show in graph</button>}
                      <button type="button" className="ghost-btn danger" onClick={trash}>Move to trash</button>
                    </div>
                    <ConflictsSection base={base} conflicts={detail.conflicts || []} onDone={qualityDone} />
                    {detail.body && <div className="kb-body">{detail.body}</div>}

                    {detail.observations.length > 0 && (
                      <section>
                        <h4>Facts <span className="muted">{detail.observations.length}</span></h4>
                        {Object.entries(detail.observations.reduce<Record<string, typeof detail.observations>>((acc, o) => {
                          (acc[o.category] ||= []).push(o); return acc;
                        }, {})).map(([cat, list]) => (
                          <div key={cat} className="kb-obs-group">
                            <div className="kb-obs-cat">{cat}</div>
                            <ul>{list.map((o, i) => <li key={i}>{o.content}{o.tags.map(t => <span key={t} className="kb-tag inline">#{t}</span>)}
                              {o.source && <span className="muted small kb-source" title={`Source: ${o.source}`}> · {o.source}</span>}</li>)}</ul>
                          </div>
                        ))}
                      </section>
                    )}

                    <section>
                      <h4>Links to <span className="muted">{detail.links.length}</span></h4>
                      {detail.links.length === 0 && <div className="muted small">None.</div>}
                      {detail.links.map((l, i) => (
                        <button type="button" key={i} className={`kb-link ${l.exists ? '' : 'missing'}`} onClick={() => select(l.target)}>
                          <span className="kb-rel">{l.type.replace(/_/g, ' ')}</span> → {l.label}{!l.exists && <span className="muted small"> (no note yet)</span>}
                        </button>
                      ))}
                    </section>
                    <section>
                      <h4>Linked from <span className="muted">{detail.backlinks.length}</span></h4>
                      {detail.backlinks.length === 0 && <div className="muted small">Nothing links here yet.</div>}
                      {detail.backlinks.map((l, i) => (
                        <button type="button" key={i} className="kb-link" onClick={() => select(l.source)}>
                          {l.label} <span className="kb-rel">{l.type.replace(/_/g, ' ')}</span> → here
                        </button>
                      ))}
                    </section>
                  </>
                )}
              </div>
            )}
          </aside>
        )}
      </div>
      </React.Suspense>
      {importOpen && (
        <React.Suspense fallback={<div className="muted small">Loading import tools…</div>}>
          <KnowledgeImport base={base} open={importOpen} onClose={() => setImportOpen(false)} initialTab={importTab}
            onStarted={(id, items) => setJobs(prev => [{ id, kind: 'assimilation', source: items > 1 ? `${items} requests` : 'assimilation', base, status: 'running', progress: 'starting', error: '', elapsed: 0, result: null }, ...prev])}
            onDone={refreshVisibleGraphData} onOpenNote={(p) => { setImportOpen(false); setSide(null); setCreating(null); setSelected(p); }} />
        </React.Suspense>
      )}
      <KnowledgeJobs base={base} jobs={jobs} setJobs={setJobs} onDone={refreshVisibleGraphData} />
    </div>
  );
};

export default KnowledgeView;
