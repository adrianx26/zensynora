// ZenSynora Web UI shell.
//
// v0.7.1: the single-agent chat was replaced by channels — group rooms with
// several agents (#general, …) and direct messages with one agent — plus the
// Models, Jobs and Backups pages. Agent-to-agent activity (delegations, tool
// calls, job runs) is shown inside each channel.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import './index.css';
import ChatView from './components/ChatView';
import { agentColor } from './colors';
import { restartServer } from './updates';
import { ADMIN_KEY_EVENT, api, type AgentInfo, type Channel, type SystemHealth } from './api';
import { restartApp } from './updates';
import { reportCrash } from './crashReport';
import { attachIframeAutoResize } from './iframeResize';

const KnowledgeView = React.lazy(() => import('./components/KnowledgeView'));
const SettingsView = React.lazy(() => import('./components/SettingsView'));
const ToolsView = React.lazy(() => import('./components/ToolsView'));
const DoctorView = React.lazy(() => import('./components/DoctorView'));
const CostDashboard = React.lazy(() => import('./components/CostDashboard'));
const ModelsView = React.lazy(() => import('./components/ModelsView'));
const JobsView = React.lazy(() => import('./components/JobsView'));
const BackupsView = React.lazy(() => import('./components/BackupsView'));
const ChannelsView = React.lazy(() => import('./components/ChannelsView'));
const UpdatesView = React.lazy(() => import('./components/UpdatesView'));
const SkillsView = React.lazy(() => import('./components/SkillsView'));
const RulesView = React.lazy(() => import('./components/RulesView'));
const EvolveView = React.lazy(() => import('./components/EvolveView'));
const CustomizeView = React.lazy(() => import('./components/CustomizeView'));

export class ViewErrorBoundary extends React.Component<React.PropsWithChildren, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch(error: Error, info: React.ErrorInfo) {
    reportCrash(error, info.componentStack || '');
  }
  render() {
    return this.state.failed
      ? <div role="alert" className="notice error">Unable to load this view. Try reloading the page.</div>
      : this.props.children;
  }
}

type View = 'chat' | 'channels' | 'models' | 'jobs' | 'skills' | 'rules' | 'knowledge' | 'evolve' | 'customize' | 'backups' | 'updates' | 'settings' | 'costs' | 'tools' | 'doctor';
const VIEWS: View[] = ['chat', 'channels', 'models', 'jobs', 'skills', 'rules', 'knowledge', 'evolve', 'customize', 'backups', 'updates', 'settings', 'costs', 'tools', 'doctor'];
const VIEW_KEY = 'zensynora_view';
const CHANNEL_KEY = 'zensynora_channel';
const THEME_KEY = 'zensynora_theme';
const SIDEBAR_COLLAPSED_KEY = 'zensynora_sidebar_collapsed';
const VIEW_TITLES: Record<View, string> = {
  chat: 'Chat', channels: 'Channels', models: 'Models', jobs: 'Jobs', skills: 'Skills', rules: 'Rules', knowledge: 'Knowledge base', evolve: 'Evolve', customize: 'Customize', backups: 'Backups', updates: 'Updates', settings: 'Settings',
  costs: 'Costs & usage', tools: 'Tools', doctor: 'Doctor',
};

function load<T extends string>(key: string, allowed: readonly T[] | null, fallback: T): T {
  try {
    const v = localStorage.getItem(key) as T | null;
    if (v && (!allowed || allowed.includes(v))) return v;
  } catch { /* storage may be blocked */ }
  return fallback;
}

function store(key: string, value: string) {
  try { localStorage.setItem(key, value); } catch { /* ignore */ }
}

function newUiTabId(): string {
  try { return crypto.randomUUID(); }
  catch { return `ui-${Date.now()}-${Math.random().toString(36).slice(2)}`; }
}

function setThemeDoc(theme: 'dark' | 'light') {
  document.documentElement.setAttribute('data-theme', theme);
  store(THEME_KEY, theme);
}

function HealthRow({ label, value, state }: { label: string; value: string; state?: 'ok' | 'warn' | 'err' | 'off' }) {
  return (
    <div className="health-row">
      <span>{label}</span>
      <span className={`health-value ${state || ''}`} title={value}>{value}</span>
    </div>
  );
}

function NavButton({ id, icon, label, count, view, go }: {
  id: View; icon: string; label: string; count?: number; view: View; go: (v: View) => void;
}) {
  return (
    <button className={`nav-btn ${view === id ? 'active' : ''}`} onClick={() => go(id)} aria-current={view === id ? 'page' : undefined}>
      <span className="nav-icon" aria-hidden>{icon}</span>{label}
      {!!count && <span className="nav-count">{count}</span>}
    </button>
  );
}

function App() {
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  const [channels, setChannels] = useState<Channel[]>([]);
  const [channelId, setChannelId] = useState<string>(() => load(CHANNEL_KEY, null, 'general'));
  const [theme, setTheme] = useState<'dark' | 'light'>(() => load(THEME_KEY, ['dark', 'light'] as const, 'dark'));
  const [view, setView] = useState<View>(() => load(VIEW_KEY, VIEWS, 'chat'));
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try { return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'; } catch { return false; }
  });
  const mainPanelRef = useRef<HTMLDivElement>(null);
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [restarting, setRestarting] = useState<string | null>(null);
  const [healthError, setHealthError] = useState(false);
  // 2026-12-01: the Restart button stops and starts the app again.
  const [restartError, setRestartError] = useState('');
  const [newChannel, setNewChannel] = useState<{ name: string; members: string[] } | null>(null);
  const [pending, setPending] = useState(0); // proposals waiting for approval
  const [rulesPending, setRulesPending] = useState(0); // 2026-10-27: rule proposals waiting
  const [error, setError] = useState<string | null>(null);
  const [uiTabId] = useState(() => newUiTabId());

  useEffect(() => { setThemeDoc(theme); }, [theme]);
  // v0.7.2: chat history now lives on the server (chat channels). Remove the
  // per-agent copies the pre-0.7.1 chat kept in this browser.
  useEffect(() => {
    try {
      Object.keys(localStorage).filter(k => k.startsWith('zensynora_chat_history_')).forEach(k => localStorage.removeItem(k));
    } catch { /* storage may be blocked */ }
  }, []);
  useEffect(() => { store(VIEW_KEY, view); }, [view]);
  useEffect(() => { store(CHANNEL_KEY, channelId); }, [channelId]);
  useEffect(() => {
    try { localStorage.setItem(SIDEBAR_COLLAPSED_KEY, sidebarCollapsed ? '1' : '0'); } catch { /* ignore */ }
  }, [sidebarCollapsed]);

  const toggleSidebar = useCallback(() => {
    if (window.innerWidth <= 768) {
      setSidebarOpen(p => !p);
    } else {
      setSidebarCollapsed(p => !p);
    }
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'b') {
        e.preventDefault();
        toggleSidebar();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [toggleSidebar]);

  useEffect(() => {
    if (!mainPanelRef.current) return;
    return attachIframeAutoResize(mainPanelRef.current);
  }, []);

  useEffect(() => {
    const tab = uiTabId;
    let lastSent = 0;
    const send = (active: boolean, force = false) => {
      const now = Date.now();
      if (!force && now - lastSent < 10000) return;
      lastSent = now;
      void api('/api/ui/activity', {
        method: 'POST',
        body: JSON.stringify({ tab_id: tab, active, view: view === 'knowledge' ? 'knowledge' : 'other' }),
      }).catch(() => { /* local UI may still be locked; do not surface a heartbeat error */ });
    };
    let timer: number | undefined;
    const startTimer = () => {
      if (timer === undefined && document.visibilityState === 'visible') {
        timer = window.setInterval(() => send(true), 20000);
      }
    };
    const stopTimer = () => {
      if (timer !== undefined) {
        window.clearInterval(timer);
        timer = undefined;
      }
    };
    const interaction = () => send(document.visibilityState === 'visible');
    const visibility = () => {
      const visible = document.visibilityState === 'visible';
      if (visible) startTimer(); else stopTimer();
      send(visible, true);
    };
    const leaving = () => {
      stopTimer();
      send(false, true);
    };
    send(document.visibilityState === 'visible', true);
    startTimer();
    window.addEventListener('pointerdown', interaction, { passive: true });
    window.addEventListener('keydown', interaction);
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('pagehide', leaving);
    return () => {
      stopTimer();
      window.removeEventListener('pointerdown', interaction);
      window.removeEventListener('keydown', interaction);
      document.removeEventListener('visibilitychange', visibility);
      window.removeEventListener('pagehide', leaving);
      send(false, true);
    };
  }, [view, uiTabId]);

  const loadAgents = useCallback(() => {
    api<{ agents: AgentInfo[]; warning?: string }>('/api/agents')
      .then(d => {
        setAgents(d.agents || []);
        if (d.warning) setError(d.warning);  // the list still loads; the problem is shown
      })
      .catch(() => { /* health shows it */ });
  }, []);

  const loadChannels = useCallback(() => {
    api<{ channels: Channel[] }>('/api/channels')
      .then(d => {
        setChannels(d.channels);
        setChannelId(cur => (d.channels.some(c => c.id === cur) ? cur : 'general'));
      })
      .catch(e => setError((e as Error).message));
  }, []);

  const doRestart = useCallback(async () => {
    if (restarting) return;
    if (!window.confirm('Restart ZenSynora now? The page reloads when the server is back.')) return;
    setRestartError('');
    setRestarting('Restarting…');
    try {
      await restartApp(setRestarting);
    } catch (e) {
      setRestartError(e instanceof Error ? e.message : String(e));
      setRestarting(null);
    }
  }, [restarting]);

  const loadHealth = useCallback(() => {
    api<SystemHealth>('/api/system/health').then(h => { setHealth(h); setHealthError(false); }).catch(() => setHealthError(true));
    api<{ proposals: { status: string }[] }>('/api/medic/proposals?status=pending')
      .then(d => setPending(d.proposals.length)).catch(() => setPending(0));
    api<{ pending: number; review?: number }>('/api/rules')
      .then(d => setRulesPending(d.pending + (d.review || 0))).catch(() => setRulesPending(0));
  }, []);

  useEffect(() => {
    loadAgents();
    loadChannels();
    loadHealth();
    let iv: number | undefined;
    const startPoll = () => {
      if (iv === undefined && document.visibilityState === 'visible') {
        iv = window.setInterval(loadHealth, 15000);
      }
    };
    const stopPoll = () => {
      if (iv !== undefined) {
        window.clearInterval(iv);
        iv = undefined;
      }
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        loadHealth();
        startPoll();
      } else {
        stopPoll();
      }
    };
    startPoll();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      stopPoll();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [loadAgents, loadChannels, loadHealth]);

  // 2026-11-28: on another computer the first loads fail with 403 until the admin
  // key is entered; after unlocking, drop that stale error and load again.
  useEffect(() => {
    const onKey = () => { setError(null); loadAgents(); loadChannels(); loadHealth(); };
    window.addEventListener(ADMIN_KEY_EVENT, onKey);
    return () => window.removeEventListener(ADMIN_KEY_EVENT, onKey);
  }, [loadAgents, loadChannels, loadHealth]);

  const go = (v: View) => { setView(v); setSidebarOpen(false); };

  const openChannel = (id: string) => { setChannelId(id); go('chat'); };

  const openDm = async (agent: string) => {
    try {
      const ch = await api<Channel>(`/api/channels/dm/${encodeURIComponent(agent)}`);
      loadChannels();
      openChannel(ch.id);
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const createChannel = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newChannel?.name.trim()) return;
    try {
      const ch = await api<Channel>('/api/channels', {
        method: 'POST',
        body: JSON.stringify({ name: newChannel.name.trim(), members: newChannel.members.length ? newChannel.members : ['default'], reply_mode: newChannel.members.length > 1 ? 'all' : 'lead' }),
      });
      setNewChannel(null);
      loadChannels();
      openChannel(ch.id);
    } catch (err) {
      setError((err as Error).message);
    }
  };

  const deleteChannel = async (ch: Channel) => {
    if (ch.id === 'general') return;
    if (!window.confirm(`Delete ${ch.kind === 'dm' ? 'the conversation with @' + ch.members[0] : '#' + ch.name} and its history?`)) return;
    try {
      await api(`/api/channels/${encodeURIComponent(ch.id)}`, { method: 'DELETE' });
      if (channelId === ch.id) setChannelId('general');
      loadChannels();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const onSettingsSaved = () => { loadAgents(); loadHealth(); };

  const rooms = channels.filter(c => c.kind === 'channel');
  const dms = channels.filter(c => c.kind === 'dm');
  const llm = health?.llm;

  return (
    <div className={`app-container ${sidebarCollapsed ? 'sidebar-collapsed' : ''}`}>
      {sidebarOpen && (
        <div className="sidebar-overlay-backdrop" aria-hidden onClick={() => setSidebarOpen(false)} />
      )}
      <button
        type="button"
        className={`sidebar-toggle-btn ${sidebarCollapsed ? 'collapsed' : ''}`}
        onClick={toggleSidebar}
        aria-label={sidebarCollapsed ? 'Show sidebar' : 'Toggle sidebar'}
        aria-expanded={!sidebarCollapsed}
        title="Toggle sidebar (Ctrl+B)"
      >
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
          <rect x="3" y="4" width="18" height="16" rx="2" />
          <line x1="9" y1="4" x2="9" y2="20" />
        </svg>
      </button>

      <div className={`sidebar glass-panel ${sidebarOpen ? 'open' : ''}`}>
        <div className="sidebar-top-bar">
          <span className="sidebar-brand text-gradient">ZenSynora</span>
          <button
            type="button"
            className="icon-btn sidebar-collapse-btn"
            onClick={toggleSidebar}
            aria-label="Hide sidebar"
            title="Hide sidebar (Ctrl+B)"
          >
            «
          </button>
        </div>
        <div className="sidebar-section">
          <div className="sidebar-title">
            <span>Channels</span>
            <span className="row-actions">
              <button className="icon-btn" title="New channel" onClick={() => setNewChannel(n => (n ? null : { name: '', members: ['default'] }))}>＋</button>
              <button className="icon-btn" title="Manage channels" onClick={() => go('channels')}>⚙</button>
            </span>
          </div>
          {newChannel && (
            <form className="new-channel" onSubmit={createChannel}>
              <input className="field-input" autoFocus placeholder="channel name, e.g. research" value={newChannel.name}
                onChange={e => setNewChannel({ ...newChannel, name: e.target.value })} />
              <div className="chip-row tight">
                {agents.map(a => (
                  <button type="button" key={a.name} className={`chip small ${newChannel.members.includes(a.name) ? 'active' : ''}`}
                    onClick={() => setNewChannel({ ...newChannel, members: newChannel.members.includes(a.name) ? newChannel.members.filter(m => m !== a.name) : [...newChannel.members, a.name] })}>
                    @{a.name}
                  </button>
                ))}
              </div>
              <button className="primary-btn" type="submit" disabled={!newChannel.name.trim()}>Create</button>
            </form>
          )}
          <div className="channel-list">
            {rooms.map(c => (
              <div key={c.id} className={`channel-item ${view === 'chat' && channelId === c.id ? 'active' : ''}`} onClick={() => openChannel(c.id)}>
                <span className="channel-hash">#</span>
                <span className="channel-name">{c.name}</span>
                <span className="channel-count" title={c.members.join(', ')}>{c.members.length}</span>
                {c.id !== 'general' && <button className="icon-btn hover-only" title="Delete channel" onClick={e => { e.stopPropagation(); deleteChannel(c); }}>×</button>}
              </div>
            ))}
          </div>
        </div>

        <div className="sidebar-section bordered">
          <div className="sidebar-title"><span>Agents</span><button className="icon-btn" title="Add or edit agents" onClick={() => go('settings')}>⚙</button></div>
          <div className="agent-list">
            {agents.map(a => {
              const dm = dms.find(d => d.members[0] === a.name);
              const active = view === 'chat' && dm && channelId === dm.id;
              return (
                <div key={a.name} className={`agent-item ${active ? 'active' : ''}`} onClick={() => openDm(a.name)} title={a.description || `Direct chat with @${a.name}`}>
                  <div className="agent-avatar" style={{ background: agentColor(a.name), color: '#0d1117' }}>{a.name.charAt(0).toUpperCase()}</div>
                  <div className="agent-info">
                    <span className="agent-name">@{a.name}</span>
                    <span className="agent-status">{a.provider ? `${a.provider} · ` : ''}{a.model}</span>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        <div className="sidebar-section bordered">
          <div className="sidebar-title">Navigate</div>
          <nav className="nav-list">
            <NavButton id="chat" icon="💬" label="Chat" view={view} go={go} />
            <NavButton id="channels" icon="#" label="Channels" view={view} go={go} />
            <NavButton id="models" icon="🧠" label="Models" view={view} go={go} />
            <NavButton id="jobs" icon="⏱" label="Jobs" view={view} go={go} />
            <NavButton id="skills" icon="📚" label="Skills" view={view} go={go} />
            <NavButton id="rules" icon="📜" label="Rules" count={rulesPending} view={view} go={go} />
            <NavButton id="knowledge" icon="🕸" label="Knowledge" view={view} go={go} />
            <NavButton id="evolve" icon="🧬" label="Evolve" view={view} go={go} />
            <NavButton id="customize" icon="🎛️" label="Customize" view={view} go={go} />
            <NavButton id="backups" icon="💾" label="Backups" view={view} go={go} />
            <NavButton id="updates" icon="⬆️" label="Updates" count={health?.update_installed ? 1 : undefined} view={view} go={go} />
            <NavButton id="settings" icon="⚙️" label="Settings" view={view} go={go} />
            <NavButton id="costs" icon="📊" label="Costs & usage" view={view} go={go} />
            <NavButton id="tools" icon="🧰" label="Tools" view={view} go={go} />
            <NavButton id="doctor" icon="🩺" label="Doctor" count={pending} view={view} go={go} />
          </nav>
        </div>

        <div className="sidebar-section bordered">
          <div className="sidebar-title">
            <span>System health</span>
            <button className="icon-btn" onClick={loadHealth} title="Refresh" aria-label="Refresh health">↻</button>
          </div>
          {healthError && <div className="health-row"><span className="health-value err">Backend unreachable</span></div>}
          {health && (
            <div className="health-list">
              <HealthRow label="LLM" value={llm?.ok ? `${llm.provider} · ${llm.latency_ms} ms` : `${llm?.provider}: offline`}
                state={llm?.ok ? (llm.model_available === false ? 'warn' : 'ok') : 'err'} />
              {llm?.ok && llm.model_available === false && <div className="health-note">Model “{llm.model}” not found — pick one on the Models page.</div>}
              {!llm?.ok && llm?.error && <div className="health-note">{llm.error}</div>}
              <HealthRow label="Knowledge" value={health.knowledge.ok ? `${health.knowledge.entities ?? 0} notes` : 'error'} state={health.knowledge.ok ? 'ok' : 'err'} />
              <HealthRow label="Tools" value={`${health.tools}`} />
              <HealthRow label="Messaging"
                value={[health.channels.telegram && 'Telegram', health.channels.whatsapp && 'WhatsApp'].filter(Boolean).join(', ') || 'none'}
                state={health.channels.telegram || health.channels.whatsapp ? 'ok' : 'off'} />
              {health.channels.telegram && health.telegram_bot && (
                <HealthRow label="Telegram"
                  value={health.telegram_bot}
                  state={health.telegram_bot.startsWith('running') ? 'ok'
                    : health.telegram_bot === 'conflict' || health.telegram_bot === 'error' ? 'err'
                      : health.telegram_bot === 'starting' ? 'warn' : 'off'} />
              )}
              {health.telegram_bot === 'conflict' && <div className="health-note">Another ZenSynora (zensynora gateway?) is already running this Telegram bot.</div>}
              <button className="link-btn" onClick={() => go('doctor')}>Full diagnostics →</button>
              {!health.config_file_exists && <div className="health-note">Not configured yet — open Models to pick a model.</div>}
            </div>
          )}
        </div>

        <div className="sidebar-section sidebar-controls bordered">
          <button className="control-btn" onClick={() => setTheme(t => (t === 'dark' ? 'light' : 'dark'))}>
            {theme === 'dark' ? '☀️ Light mode' : '🌙 Dark mode'}
          </button>
          <button className="control-btn" onClick={doRestart} disabled={!!restarting}
            title="Stop and start the app again (settings and background jobs are reloaded)">
            {restarting ? `⏳ ${restarting}` : '🔄 Restart'}
          </button>
          {restartError && <div className="health-note err">{restartError}</div>}
          {health?.version && (
            <button className="app-version link-btn" onClick={() => go('updates')} title="Check for updates">ZenSynora v{health.version}</button>
          )}
        </div>
      </div>

      <div className="main-content">
        <div ref={mainPanelRef} className="glass-panel main-panel">
          {view !== 'chat' && (
            <div className="main-header">
              <button
                type="button"
                className="ghost-btn small header-sidebar-toggle"
                onClick={toggleSidebar}
                aria-label="Toggle sidebar"
                title="Toggle sidebar (Ctrl+B)"
              >
                ☰
              </button>
              <h2 className="text-gradient">ZenSynora</h2>
              <span className="view-title">{VIEW_TITLES[view]}</span>
              <div className="header-actions"><button className="ghost-btn" onClick={() => go('chat')}>← Back to chat</button></div>
            </div>
          )}
          {/* v0.7.2: the server still runs an older version than the one installed */}
          {health?.update_installed && view !== 'updates' && (
            <div className="update-banner">
              {health.update_installed.installed === health.update_installed.running
                ? <><b>A new copy of ZenSynora {health.update_installed.installed} is installed</b>; restart to use it.</>
                : <><b>ZenSynora {health.update_installed.installed} is installed</b>, but this server still runs {health.update_installed.running}.</>}
              {' '}<button className="primary-btn" disabled={!!restarting} onClick={async () => {
                try { await restartServer(setRestarting); } catch (e) { setRestarting(null); setError((e as Error).message); }
              }}>{restarting || 'Restart now'}</button>
            </div>
          )}
          {error && <div className="notice error">{error} <button className="ghost-btn" onClick={() => setError(null)}>×</button></div>}

          <ViewErrorBoundary key={view}>
          <React.Suspense fallback={<div role="status" className="muted" style={{ padding: 24 }}>Loading {VIEW_TITLES[view]}…</div>}>
          {view === 'chat' && (
            <ChatView key={channelId} channelId={channelId} agents={agents} onChannelChanged={loadChannels} onOpenSettings={() => go('settings')} onAgentsChanged={loadAgents} />
          )}
          {view === 'models' && <ModelsView onChanged={onSettingsSaved} />}
          {view === 'jobs' && <JobsView agents={agents} channels={channels} />}
          {view === 'channels' && <ChannelsView agents={agents} onChanged={loadChannels} onOpen={openChannel} />}
          {view === 'updates' && <UpdatesView />}
          {view === 'skills' && <SkillsView />}
          {view === 'rules' && <RulesView onChanged={loadHealth} />}
          {view === 'knowledge' && <KnowledgeView />}
          {view === 'customize' && <CustomizeView />}
          {view === 'evolve' && <EvolveView onOpenModels={() => go('models')} onOpenJobs={() => go('jobs')} onOpenUpdates={() => go('updates')} />}
          {view === 'backups' && <BackupsView onRestored={() => { loadAgents(); loadChannels(); loadHealth(); }} />}
          {view === 'settings' && <SettingsView onSaved={onSettingsSaved} />}
          {view === 'tools' && <ToolsView />}
          {view === 'doctor' && <DoctorView />}
          {view === 'costs' && (
            <div className="settings-view"><div className="settings-body">
              <CostDashboard />
            </div></div>
          )}
          </React.Suspense>
          </ViewErrorBoundary>
        </div>
      </div>
    </div>
  );
}

export default App;
