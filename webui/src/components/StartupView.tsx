// Settings -> Startup: what starts when ZenSynora starts (LLMs, services, scripts).
import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { useAutoClear } from '../notice';

interface StartupStatus {
  state: string;
  message: string;
  pid?: number | null;
}

interface StartupService {
  id: string;
  name: string;
  enabled: boolean;
  where: string;
  detail: string;
}

interface StartupScriptItem {
  index: number;
  name: string;
  command: string;
  enabled: boolean;
  status: StartupStatus;
}

interface StartupSummary {
  llms: {
    ollama: {
      auto_start: boolean;
      cpu_only: boolean;
      default_provider: string;
      default_model: string;
      status: StartupStatus;
    };
    llamacpp: {
      auto_start: boolean;
      auto_model: string;
      profile: 'low' | 'balance' | 'high' | 'custom';
      port: number;
      extra_args: string;
      runtime: { running: boolean; model: string; pid: number | null; url: string; binary: string };
      status: StartupStatus;
      models: string[];
    };
  };
  services: StartupService[];
  scripts: StartupScriptItem[];
}

interface DraftScript {
  name: string;
  command: string;
  enabled: boolean;
}

function statusBadgeClass(state: string): string {
  if (state === 'ready' || state === 'running') return 'badge ok';
  if (state === 'error') return 'badge err';
  return 'badge';
}

const StartupView: React.FC = () => {
  const [data, setData] = useState<StartupSummary | null>(null);
  const [ollamaAuto, setOllamaAuto] = useState(true);
  const [ollamaCpu, setOllamaCpu] = useState(true);
  const [llamaAuto, setLlamaAuto] = useState(false);
  const [llamaModel, setLlamaModel] = useState('');
  const [llamaProfile, setLlamaProfile] = useState<'low' | 'balance' | 'high' | 'custom'>('balance');
  const [scripts, setScripts] = useState<DraftScript[]>([]);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);
  useAutoClear(notice, setNotice);

  const load = useCallback(async () => {
    try {
      const res = await api<StartupSummary>('/api/startup');
      setData(res);
      setOllamaAuto(res.llms.ollama.auto_start);
      setOllamaCpu(res.llms.ollama.cpu_only);
      setLlamaAuto(res.llms.llamacpp.auto_start);
      setLlamaModel(res.llms.llamacpp.auto_model);
      setLlamaProfile(res.llms.llamacpp.profile || 'balance');
      setScripts(res.scripts.map(s => ({ name: s.name, command: s.command, enabled: s.enabled })));
    } catch (e) {
      setNotice({ kind: 'error', text: (e as Error).message });
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const saveStartup = async () => {
    setBusy(true);
    setNotice(null);
    try {
      await api('/api/settings', {
        method: 'PUT',
        body: JSON.stringify({
          changes: {
            'local_models.ollama_auto_start': ollamaAuto,
            'local_models.ollama_cpu_only': ollamaCpu,
            'local_models.llamacpp_auto_start': llamaAuto,
            'local_models.llamacpp_auto_model': llamaModel,
            'local_models.llamacpp_profile': llamaProfile,
            'startup.scripts': scripts.filter(s => s.command.trim() !== ''),
          },
          clear_secrets: [],
        }),
      });
      setNotice({ kind: 'ok', text: 'Startup settings saved. Restart ZenSynora to apply boot-time changes.' });
      await load();
    } catch (e) {
      setNotice({ kind: 'error', text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const startLlamaNow = async () => {
    setBusy(true);
    setNotice(null);
    try {
      const res = await api<StartupStatus>('/api/startup/llamacpp/start', { method: 'POST' });
      setNotice({ kind: res.state === 'error' ? 'error' : 'ok', text: res.message || res.state });
      await load();
    } catch (e) {
      setNotice({ kind: 'error', text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const runScriptNow = async (index: number) => {
    setBusy(true);
    setNotice(null);
    try {
      const res = await api<StartupStatus>('/api/startup/scripts/run', {
        method: 'POST',
        body: JSON.stringify({ index }),
      });
      setNotice({ kind: res.state === 'error' ? 'error' : 'ok', text: res.message || res.state });
      await load();
    } catch (e) {
      setNotice({ kind: 'error', text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const addScript = () => {
    setScripts(cur => [...cur, { name: '', command: '', enabled: true }]);
  };

  const updateScript = (index: number, patch: Partial<DraftScript>) => {
    setScripts(cur => cur.map((item, i) => (i === index ? { ...item, ...patch } : item)));
  };

  const removeScript = (index: number) => {
    setScripts(cur => cur.filter((_, i) => i !== index));
  };

  return (
    <>
      {notice && <div className={`notice ${notice.kind === 'error' ? 'error' : ''}`}>{notice.text}</div>}

      <div className="settings-card">
        <h3>Local LLMs at startup</h3>
        <p className="muted small" style={{ marginTop: 0 }}>
          Choose which local model servers ZenSynora starts automatically when the app boots.
        </p>

        <div className="field">
          <label className="check">
            <input type="checkbox" checked={ollamaAuto} onChange={e => setOllamaAuto(e.target.checked)} />
            <span>Start local Ollama and warm the default model</span>
          </label>
          <label className="check">
            <input type="checkbox" checked={ollamaCpu} onChange={e => setOllamaCpu(e.target.checked)} />
            <span>Force CPU-only when ZenSynora starts Ollama</span>
          </label>
          {data && (
            <div className="field-help">
              <span className={statusBadgeClass(data.llms.ollama.status.state)}>
                ollama: {data.llms.ollama.status.state}
              </span>{' '}
              Default: <code>{data.llms.ollama.default_provider}/{data.llms.ollama.default_model}</code>
              {data.llms.ollama.status.message ? ` — ${data.llms.ollama.status.message}` : ''}
            </div>
          )}
        </div>

        <hr style={{ border: 0, borderTop: '1px solid var(--panel-border)', margin: '8px 0' }} />

        <div className="field">
          <label className="check">
            <input type="checkbox" checked={llamaAuto} onChange={e => setLlamaAuto(e.target.checked)} />
            <span>Start llama.cpp (<code>llama-server</code>) automatically at boot</span>
          </label>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', marginTop: 6 }}>
            <label htmlFor="startup-llamacpp-model" className="small muted">Boot model:</label>
            <select
              id="startup-llamacpp-model"
              value={llamaModel}
              onChange={e => setLlamaModel(e.target.value)}
            >
              <option value="">First model in folder</option>
              {(data?.llms.llamacpp.models || []).map(m => (
                <option key={m} value={m}>{m}</option>
              ))}
            </select>
            <label htmlFor="startup-llamacpp-profile" className="small muted">Profile:</label>
            <select
              id="startup-llamacpp-profile"
              value={llamaProfile}
              onChange={e => setLlamaProfile(e.target.value as 'low' | 'balance' | 'high' | 'custom')}
            >
              <option value="low">Low — 8K CPU (~6–8 GB RAM)</option>
              <option value="balance">Balance — 16K CPU (~20 GB RAM)</option>
              <option value="high">High — 32K CPU + mmap (~23–33 GB RAM)</option>
              <option value="custom">Custom (extra args)</option>
            </select>
            <button type="button" className="btn small" disabled={busy} onClick={() => void startLlamaNow()}>
              Start llama.cpp now
            </button>
          </div>
          {data && (
            <div className="field-help">
              <span className={statusBadgeClass(data.llms.llamacpp.runtime.running ? 'running' : data.llms.llamacpp.status.state)}>
                llama.cpp: {data.llms.llamacpp.runtime.running ? `running (${data.llms.llamacpp.runtime.model})` : data.llms.llamacpp.status.state}
              </span>{' '}
              Port <code>{data.llms.llamacpp.port}</code>
              {data.llms.llamacpp.extra_args ? <> · Args: <code>{data.llms.llamacpp.extra_args}</code></> : null}
              {data.llms.llamacpp.status.message ? ` — ${data.llms.llamacpp.status.message}` : ''}
            </div>
          )}
        </div>

        <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
          <button type="button" className="btn primary" disabled={busy} onClick={() => void saveStartup()}>
            {busy ? 'Saving…' : 'Save startup settings'}
          </button>
          <button type="button" className="btn" disabled={busy} onClick={() => void load()}>
            Refresh
          </button>
        </div>
      </div>

      <div className="settings-card">
        <h3>Built-in services & background workers</h3>
        <p className="muted small" style={{ marginTop: 0 }}>
          Overview of ZenSynora subsystems that start automatically with the Web UI.
        </p>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {(data?.services || []).map(svc => (
            <div key={svc.id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, padding: '6px 0', borderBottom: '1px solid var(--panel-border)' }}>
              <div>
                <div><strong>{svc.name}</strong> <span className="muted small">({svc.where})</span></div>
                <div className="muted small">{svc.detail}</div>
              </div>
              <span className={svc.enabled ? 'badge ok' : 'badge'}>
                {svc.enabled ? 'enabled' : 'disabled'}
              </span>
            </div>
          ))}
        </div>
      </div>

      <div className="settings-card">
        <h3>Custom startup scripts</h3>
        <p className="muted small" style={{ marginTop: 0 }}>
          Commands launched directly (without a shell) when ZenSynora starts, e.g. a local model server, tunnel, or helper script.
        </p>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          {scripts.length === 0 && <div className="muted small">No custom startup scripts configured.</div>}
          {scripts.map((s, idx) => {
            const live = data?.scripts[idx]?.status;
            return (
              <div key={idx} style={{ border: '1px solid var(--panel-border)', borderRadius: 8, padding: 10, display: 'flex', flexDirection: 'column', gap: 8 }}>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                  <input
                    type="text"
                    placeholder="Name (e.g. Local tunnel)"
                    value={s.name}
                    onChange={e => updateScript(idx, { name: e.target.value })}
                    style={{ flex: '1 1 160px' }}
                  />
                  <label className="check">
                    <input type="checkbox" checked={s.enabled} onChange={e => updateScript(idx, { enabled: e.target.checked })} />
                    <span>Enabled</span>
                  </label>
                  {live && (
                    <span className={statusBadgeClass(live.state)}>
                      {live.state}{live.pid ? ` (PID ${live.pid})` : ''}
                    </span>
                  )}
                  <button type="button" className="btn small" disabled={busy || idx >= (data?.scripts.length || 0)} onClick={() => void runScriptNow(idx)}>
                    Run now
                  </button>
                  <button type="button" className="btn small" disabled={busy} onClick={() => removeScript(idx)}>
                    Remove
                  </button>
                </div>
                <input
                  type="text"
                  placeholder="Command (e.g. python scripts/my_helper.py --port 9000)"
                  value={s.command}
                  onChange={e => updateScript(idx, { command: e.target.value })}
                  style={{ fontFamily: 'monospace' }}
                />
                {live?.message && <div className="muted small">{live.message}</div>}
              </div>
            );
          })}
        </div>
        <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
          <button type="button" className="btn" disabled={busy} onClick={addScript}>
            + Add script
          </button>
          <button type="button" className="btn primary" disabled={busy} onClick={() => void saveStartup()}>
            {busy ? 'Saving…' : 'Save scripts'}
          </button>
        </div>
      </div>
    </>
  );
};

export default StartupView;
