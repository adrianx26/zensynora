// Settings → LLMs (2026-12-03): one shared folder of model files, llama.cpp
// and Ollama. The folder is where uploads and downloads land and where
// llama.cpp finds its .gguf files; Ollama keeps its own store, so its models
// are listed, pulled and deleted through Ollama's API.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { useAutoClear } from '../notice';

interface ModelFile {
  name: string;
  size: number;
  modified: number;
  model: boolean;
}

interface LlamaState {
  running: boolean;
  model: string;
  pid: number | null;
  started: number;
  url: string;
  binary: string;
}

interface OllamaModel {
  name: string;
  size: number;
  modified: string;
}

interface RecommendedFile {
  name: string;
  url: string;
  state: 'downloaded' | 'downloading' | 'not_downloaded' | 'error';
  size: number;
  total?: number | null;
  error?: string;
}

interface RecommendedModel {
  profile: string;
  name: string;
  url: string;
  urls?: string[];
  files?: RecommendedFile[];
  downloaded_files?: number;
  total_files?: number;
  note: string;
  state: 'downloaded' | 'downloading' | 'partial' | 'not_downloaded' | 'error';
  size: number;
  total: number | null;
  error: string;
}

interface Overview {
  folder: string;
  writable: boolean;
  max_file_mb: number;
  files: ModelFile[];
  recommended?: RecommendedModel[];
  llamacpp: LlamaState;
  ollama: { ok: boolean; url?: string; error?: string; models: OllamaModel[] };
  ollama_startup?: { state: string; message: string };
}

type TestResult = { ok?: boolean; error?: string; reply?: string; ms?: number; loading?: boolean };

function humanSize(n: number): string {
  if (!n) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v < 10 ? v.toFixed(1) : Math.round(v)} ${units[i]}`;
}

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

const card: React.CSSProperties = {
  border: '1px solid var(--panel-border)', borderRadius: 10, padding: 14,
  display: 'flex', flexDirection: 'column', gap: 10,
};
const row: React.CSSProperties = { display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' };
const mono: React.CSSProperties = { fontFamily: 'monospace', fontSize: '0.78rem', wordBreak: 'break-all' };

const LLMsView: React.FC = () => {
  const [ov, setOv] = useState<Overview | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [notice, setNotice] = useState<{ kind: 'ok'; text: string } | null>(null);
  useAutoClear(notice, setNotice);  // a success message goes away by itself
  const [tests, setTests] = useState<Record<string, TestResult>>({});
  const [pullName, setPullName] = useState('');
  const [downloadUrl, setDownloadUrl] = useState('');
  const [downloadName, setDownloadName] = useState('');
  const [extraArgs, setExtraArgs] = useState('');
  const [log, setLog] = useState<string[]>([]);
  const fileRef = useRef<HTMLInputElement>(null);

  const load = useCallback(async () => {
    try {
      setOv(await api<Overview>('/api/llms'));
      setError('');
    } catch (e) {
      setError(errorText(e));
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    const downloading = ov?.recommended?.some(m => m.state === 'downloading');
    if (ov?.ollama_startup?.state !== 'starting' && !downloading) return;
    const timer = window.setInterval(load, 2500);
    return () => window.clearInterval(timer);
  }, [ov?.ollama_startup?.state, ov?.recommended, load]);

  // While llama-server runs, follow its log.
  useEffect(() => {
    if (!ov?.llamacpp.running) { setLog([]); return; }
    let stopped = false;
    const tick = async () => {
      try {
        const r = await api<{ lines: string[] }>('/api/llms/llamacpp/log');
        if (!stopped) setLog(r.lines);
      } catch { /* the page shows the state */ }
    };
    tick();
    const iv = window.setInterval(tick, 3000);
    return () => { stopped = true; window.clearInterval(iv); };
  }, [ov?.llamacpp.running]);

  const run = async (label: string, fn: () => Promise<void>) => {
    setBusy(label); setError(''); setNotice(null);
    try { await fn(); } catch (e) { setError(errorText(e)); } finally { setBusy(''); }
  };

  const upload = async () => {
    const files = Array.from(fileRef.current?.files ?? []);
    if (files.length === 0) { setError('Choose a model file first.'); return; }
    await run('upload', async () => {
      for (const f of files) {
        const q = new URLSearchParams({ name: f.name });
        await api(`/api/llms/upload?${q.toString()}`, {
          method: 'POST', body: f, headers: { 'Content-Type': 'application/octet-stream' },
        });
      }
      if (fileRef.current) fileRef.current.value = '';
      setNotice({ kind: 'ok', text: `${files.length} file(s) uploaded.` });
      await load();
    });
  };

  const download = async () => {
    if (!downloadUrl.trim()) { setError('Give the address of the model file.'); return; }
    await run('download', async () => {
      const r = await api<{ name: string; size: number }>('/api/llms/download', {
        method: 'POST', body: JSON.stringify({ url: downloadUrl.trim(), name: downloadName.trim() }),
      });
      setNotice({ kind: 'ok', text: `Downloaded ${r.name} (${humanSize(r.size)}).` });
      setDownloadUrl(''); setDownloadName('');
      await load();
    });
  };

  const downloadRecommended = async (m: RecommendedModel) => {
    await run(`download:${m.name}`, async () => {
      const payload = m.urls && m.urls.length > 0 ? { urls: m.urls } : { url: m.url, name: m.name };
      const r = await api<{ name: string; size: number; files?: { name: string }[] }>('/api/llms/download', {
        method: 'POST', body: JSON.stringify(payload),
      });
      const count = r.files?.length || 1;
      setNotice({ kind: 'ok', text: `Downloaded ${r.name}${count > 1 ? ` (${count} files)` : ''} (${humanSize(r.size)}).` });
      await load();
    });
  };

  const remove = async (name: string) => {
    if (!window.confirm(`Delete "${name}" from the model folder? This cannot be undone.`)) return;
    await run(`delete:${name}`, async () => {
      await api(`/api/llms/file/${encodeURIComponent(name)}`, { method: 'DELETE' });
      setNotice({ kind: 'ok', text: `Deleted ${name}.` });
      await load();
    });
  };

  const startLlama = async (model: string) => {
    await run('start', async () => {
      await api('/api/llms/llamacpp/start', {
        method: 'POST', body: JSON.stringify({ model, extra_args: extraArgs }),
      });
      setNotice({ kind: 'ok', text: `llama-server started with ${model}.` });
      await load();
    });
  };

  const stopLlama = async () => {
    await run('stop', async () => {
      await api('/api/llms/llamacpp/stop', { method: 'POST' });
      setNotice({ kind: 'ok', text: 'llama-server stopped.' });
      await load();
    });
  };

  const pull = async () => {
    if (!pullName.trim()) { setError('Enter an Ollama model name, e.g. qwen2.5:0.5b.'); return; }
    await run('pull', async () => {
      const r = await api<{ model: string; status: string }>('/api/llms/ollama/pull', {
        method: 'POST', body: JSON.stringify({ model: pullName.trim() }),
      });
      setNotice({ kind: 'ok', text: `Ollama: ${r.model} — ${r.status}.` });
      setPullName('');
      await load();
    });
  };

  const removeOllama = async (name: string) => {
    if (!window.confirm(`Delete the Ollama model "${name}"? This cannot be undone.`)) return;
    await run(`odel:${name}`, async () => {
      await api(`/api/llms/ollama/model/${encodeURIComponent(name)}`, { method: 'DELETE' });
      setNotice({ kind: 'ok', text: `Ollama model ${name} deleted.` });
      await load();
    });
  };

  const test = async (target: 'llamacpp' | 'ollama', model = '') => {
    const key = `${target}:${model}`;
    setTests(t => ({ ...t, [key]: { loading: true } }));
    try {
      const r = await api<TestResult>('/api/llms/test', {
        method: 'POST', body: JSON.stringify({ target, model }),
      });
      setTests(t => ({ ...t, [key]: r }));
    } catch (e) {
      setTests(t => ({ ...t, [key]: { ok: false, error: errorText(e) } }));
    }
  };

  const testLine = (key: string) => {
    const r = tests[key];
    if (!r) return null;
    if (r.loading) return <span className="muted small"> testing…</span>;
    if (r.ok) return <span className="probe-ok small"> ✓ {r.reply || 'OK'} ({r.ms} ms)</span>;
    return <span className="probe-err small"> ✖ {r.error}</span>;
  };

  if (!ov) {
    return <div className="settings-card">{error ? <div className="notice error">{error}</div> : <p className="muted">Loading…</p>}</div>;
  }

  const gguf = ov.files.filter(f => f.model);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      {error && <div className="notice error">{error}</div>}
      {notice && <div className="notice">{notice.text}</div>}

      {/* ── the shared folder ── */}
      <div className="settings-card" style={card}>
        <h3 style={{ margin: 0 }}>Model folder</h3>
        <p className="muted small" style={{ margin: 0 }}>
          One folder for every local model file. Uploads and downloads land here, and llama.cpp
          runs the <code>.gguf</code> files in it. Ollama keeps its own store (below).
        </p>
        <div style={mono}>{ov.folder}{!ov.writable && <span className="probe-err"> (not writable)</span>}</div>

        <div style={row}>
          <input ref={fileRef} type="file" multiple accept=".gguf,.ggml,.bin,.safetensors,.onnx" />
          <button type="button" className="primary-btn" disabled={!!busy} onClick={upload}>
            {busy === 'upload' ? 'Uploading…' : 'Upload'}
          </button>
        </div>

        <div style={row}>
          <input className="field-input" style={{ flex: 1, minWidth: 220 }} placeholder="https://…/model.gguf (or Hugging Face /blob/, /tree/, or -00001-of-0000N.gguf)"
            value={downloadUrl} onChange={e => setDownloadUrl(e.target.value)} />
          <input className="field-input" style={{ width: 180 }} placeholder="file name (optional)"
            value={downloadName} onChange={e => setDownloadName(e.target.value)} />
          <button type="button" className="ghost-btn" disabled={!!busy} onClick={download}>
            {busy === 'download' ? 'Downloading…' : 'Download'}
          </button>
        </div>

        {ov.recommended && ov.recommended.length > 0 && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 4 }}>
            <div className="small muted"><strong>Recommended Qwen GGUF downloads</strong></div>
            {ov.recommended.map(m => {
              const badgeClass = m.state === 'downloaded' ? 'badge ok' : m.state === 'error' ? 'badge err' : 'badge';
              const stateText = m.state === 'downloaded'
                ? `downloaded (${humanSize(m.size)})`
                : m.state === 'downloading'
                  ? `downloading (${humanSize(m.size)}${m.total ? ` / ${humanSize(m.total)}` : ''})`
                  : m.state === 'partial'
                    ? `partial (${m.downloaded_files ?? 0}/${m.total_files ?? 1} files)`
                    : m.state === 'error'
                      ? 'error'
                      : 'not downloaded';
              const files = m.files && m.files.length > 0 ? m.files : [{ name: m.name, url: m.url, state: m.state as RecommendedFile['state'], size: m.size }];
              return (
                <div key={m.name} style={{ border: '1px solid var(--panel-border)', borderRadius: 8, padding: 8, display: 'flex', flexDirection: 'column', gap: 4 }}>
                  <div style={{ ...row, justifyContent: 'space-between' }}>
                    <div style={row}>
                      <span className="badge">{m.profile}</span>
                      <strong>{m.name}</strong>
                      <span className="muted small">{m.note}</span>
                    </div>
                    <div style={row}>
                      <span className={badgeClass}>{stateText}</span>
                      {m.state !== 'downloaded' && (
                        <button type="button" className="ghost-btn small" disabled={!!busy || m.state === 'downloading'} onClick={() => void downloadRecommended(m)}>
                          {busy === `download:${m.name}` || m.state === 'downloading'
                            ? 'Downloading…'
                            : m.state === 'partial' ? 'Download remaining' : 'Download'}
                        </button>
                      )}
                    </div>
                  </div>
                  {files.map(f => (
                    <div key={f.url} style={{ ...mono, display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                      <span className="small">{f.state === 'downloaded' ? '✓' : f.state === 'downloading' ? '⏳' : '•'}</span>
                      <a href={f.url} target="_blank" rel="noreferrer">{f.url}</a>
                    </div>
                  ))}
                  {m.state === 'error' && m.error && <div className="probe-err small">{m.error}</div>}
                </div>
              );
            })}
          </div>
        )}
        <div className="muted small">Largest file: {ov.max_file_mb} MB (Settings → LLMs).</div>

        {ov.files.length === 0 ? (
          <p className="muted small" style={{ margin: 0 }}>The folder is empty.</p>
        ) : (
          <table className="small" style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr><th style={{ textAlign: 'left' }}>File</th><th style={{ textAlign: 'right' }}>Size</th><th /></tr>
            </thead>
            <tbody>
              {ov.files.map(f => (
                <tr key={f.name}>
                  <td style={mono}>{f.name}{!f.model && <span className="muted"> (not a model)</span>}</td>
                  <td style={{ textAlign: 'right' }}>{humanSize(f.size)}</td>
                  <td style={{ textAlign: 'right', whiteSpace: 'nowrap' }}>
                    {f.model && (
                      <button type="button" className="ghost-btn small" disabled={!!busy || ov.llamacpp.running}
                        title="Start llama-server with this model"
                        onClick={() => startLlama(f.name)}>▶ Run</button>
                    )}{' '}
                    <button type="button" className="ghost-btn small" disabled={!!busy}
                      onClick={() => remove(f.name)}>Delete</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {/* ── llama.cpp ── */}
      <div className="settings-card" style={card}>
        <h3 style={{ margin: 0 }}>llama.cpp</h3>
        <div className="small">
          Program: <code>{ov.llamacpp.binary || 'not found — set it in Settings → LLMs'}</code>
          {' · '}URL: <code>{ov.llamacpp.url}</code>
        </div>
        <div className="small">
          {ov.llamacpp.running
            ? <>Running <b>{ov.llamacpp.model}</b> (pid {ov.llamacpp.pid})</>
            : <>Not running.</>}
          {testLine('llamacpp:')}
        </div>
        <div style={row}>
          <input className="field-input" style={{ flex: 1, minWidth: 220 }}
            placeholder="extra arguments, e.g. -ngl 99 -c 8192"
            value={extraArgs} onChange={e => setExtraArgs(e.target.value)} />
          <button type="button" className="ghost-btn" disabled={!!busy || !ov.llamacpp.running}
            onClick={() => test('llamacpp')}>Test</button>
          <button type="button" className="ghost-btn" disabled={!!busy || !ov.llamacpp.running}
            onClick={stopLlama}>{busy === 'stop' ? 'Stopping…' : 'Stop'}</button>
        </div>
        {gguf.length === 0 && <div className="muted small">Upload a .gguf file above to run it.</div>}
        {log.length > 0 && (
          <details>
            <summary className="small">llama-server output ({log.length} lines)</summary>
            <pre style={{ ...mono, maxHeight: 200, overflow: 'auto', margin: 0 }}>{log.join('\n')}</pre>
          </details>
        )}
      </div>

      {/* ── Ollama ── */}
      <div className="settings-card" style={card}>
        <h3 style={{ margin: 0 }}>Ollama</h3>
        <div className="small">
          {ov.ollama.ok
            ? <>Reachable at <code>{ov.ollama.url}</code> · {ov.ollama.models.length} model(s)</>
            : <span className="probe-err">{ov.ollama.error}</span>}
          {testLine('ollama:')}
        </div>
        {ov.ollama_startup?.message && (
          <div className={ov.ollama_startup.state === 'error' ? 'probe-err small' : 'muted small'}>
            {ov.ollama_startup.message}
          </div>
        )}
        <div style={row}>
          <input className="field-input" style={{ flex: 1, minWidth: 220 }} placeholder="model to pull, e.g. qwen2.5:0.5b"
            value={pullName} onChange={e => setPullName(e.target.value)} />
          <button type="button" className="ghost-btn" disabled={!!busy || !ov.ollama.ok} onClick={pull}>
            {busy === 'pull' ? 'Pulling…' : 'Pull'}
          </button>
          <button type="button" className="ghost-btn" disabled={!!busy || !ov.ollama.ok}
            onClick={() => test('ollama')}>Test</button>
        </div>
        {ov.ollama.models.length > 0 && (
          <table className="small" style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr><th style={{ textAlign: 'left' }}>Model</th><th style={{ textAlign: 'right' }}>Size</th><th /></tr>
            </thead>
            <tbody>
              {ov.ollama.models.map(m => (
                <tr key={m.name}>
                  <td style={mono}>{m.name}{testLine(`ollama:${m.name}`)}</td>
                  <td style={{ textAlign: 'right' }}>{humanSize(m.size)}</td>
                  <td style={{ textAlign: 'right', whiteSpace: 'nowrap' }}>
                    <button type="button" className="ghost-btn small" disabled={!!busy}
                      onClick={() => test('ollama', m.name)}>Test</button>{' '}
                    <button type="button" className="ghost-btn small" disabled={!!busy}
                      onClick={() => removeOllama(m.name)}>Delete</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};

export default LLMsView;
