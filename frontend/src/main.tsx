import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Activity, ArrowDownLeft, ArrowUpRight, BarChart3, Check, ChevronRight,
  CircleHelp, Clock3, FlaskConical, Layers3, LockKeyhole, LogOut, Pause, Play,
  Radio, RefreshCw, Settings2, ShieldCheck, Square, TrendingUp, WifiOff } from 'lucide-react';
import type { Bar, FormingCandle, Report, Settings, Snapshot } from './types';
import './style.css';
import './alignment.css';

const dollars = (n: number | null | undefined) => n == null ? '—' : new Intl.NumberFormat('en-US', {
  style: 'currency', currency: 'USD', minimumFractionDigits: 2,
}).format(n);
const clock = (v: string | null | undefined) => v ? new Date(v).toLocaleTimeString('en-US', {
  timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', second: '2-digit',
}) : '—';
const conviction = ['No trade', 'Weak', 'Marginal', 'Probable', 'Confirmed'];
function requestId(): string {
  if (crypto.randomUUID) return crypto.randomUUID();
  // getRandomValues also works on a private HTTP tailnet address, unlike randomUUID.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = bytes[6] & 15 | 64; bytes[8] = bytes[8] & 63 | 128;
  const hex = [...bytes].map(b => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
}
const presets = [
  {id: 'confirmed_breakout', title: 'Confirmed + breakout', text: 'Strongest conviction, with a close through the prior candle.'},
  {id: 'confirmed_transition', title: 'Confirmed bias', text: 'The first completed candle that turns confirmed long or short.'},
  {id: 'probable_breakout', title: 'Probable + breakout', text: 'Allow probable conviction, with the same breakout check.'},
] as const;

async function request(path: string, options: RequestInit = {}, csrf = '') {
  const response = await fetch(path, {...options, credentials: 'same-origin', headers: {
    'Content-Type': 'application/json', ...(csrf ? {'X-CSRF-Token': csrf} : {}), ...options.headers,
  }});
  if (!response.ok) {
    const data = await response.json().catch(() => ({detail: 'Server unavailable'}));
    const detail = typeof data.detail === 'string' ? data.detail : data.detail?.map(
      (e: {loc: string[]; msg: string}) => `${e.loc.slice(1).join('.')}: ${e.msg}`,
    ).join('; ');
    throw new Error(detail || `Request failed (${response.status})`);
  }
  return response.json();
}

function PriceChart({bars, forming}: {bars: Bar[]; forming: FormingCandle | null}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  const shown = [...bars.filter(b => !forming || b.timestamp !== forming.timestamp), ...(forming ? [forming] : [])].slice(-120);
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    function draw() {
      const ctx = canvas!.getContext('2d');
      if (!ctx) return;
      const width = canvas!.clientWidth, height = canvas!.clientHeight;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas!.width = width * dpr; canvas!.height = height * dpr; ctx.scale(dpr, dpr);
      const left = 8, right = width - 68, top = 18, bottom = height - 28;
      ctx.font = '12px ui-monospace, monospace';
      if (!shown.length) {
        ctx.strokeStyle = '#242d2b';
        for (let y = top; y <= bottom; y += (bottom - top) / 4) {
          ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
        }
        return;
      }
      const high = Math.max(...shown.map(b => b.high)), low = Math.min(...shown.map(b => b.low));
      const padding = Math.max((high - low) * .12, .05), min = low - padding, max = high + padding;
      const y = (v: number) => bottom - (v - min) / (max - min) * (bottom - top);
      for (let i = 0; i < 5; i++) {
        const price = min + (max - min) * i / 4, line = y(price);
        ctx.strokeStyle = '#242d2b'; ctx.beginPath(); ctx.moveTo(left, line); ctx.lineTo(right, line); ctx.stroke();
        ctx.fillStyle = '#97a7a1'; ctx.fillText(price.toFixed(2), right + 12, line + 4);
      }
      const step = (right - left) / shown.length, body = Math.max(1.3, step * .55);
      shown.forEach((b, i) => {
        const x = left + (i + .5) * step;
        ctx.fillStyle = ctx.strokeStyle = b.close >= b.open ? '#a4d9b4' : '#d59184';
        ctx.globalAlpha = 'origin' in b ? .65 : 1;
        ctx.beginPath(); ctx.moveTo(x, y(b.high)); ctx.lineTo(x, y(b.low)); ctx.stroke();
        ctx.fillRect(x - body / 2, Math.min(y(b.open), y(b.close)), body, Math.max(1, Math.abs(y(b.open) - y(b.close))));
      });
      ctx.globalAlpha = 1;
      if (forming) {
        ctx.strokeStyle = '#a4d9b4'; ctx.setLineDash([3, 4]); ctx.beginPath();
        ctx.moveTo(left, y(forming.close)); ctx.lineTo(right, y(forming.close)); ctx.stroke(); ctx.setLineDash([]);
      }
      [0, Math.floor(shown.length / 2), shown.length - 1].forEach(i => {
        ctx.fillStyle = '#97a7a1';
        ctx.fillText(clock(shown[i].timestamp).replace(/:\d{2} /, ' '),
          Math.min(right - 50, left + i * step), height - 4);
      });
      if (hover != null && shown[hover]) {
        const x = left + (hover + .5) * step;
        ctx.strokeStyle = '#e3ece7'; ctx.setLineDash([3, 4]); ctx.beginPath();
        ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke(); ctx.setLineDash([]);
      }
    }
    draw();
    const observer = new ResizeObserver(draw); observer.observe(canvas);
    return () => observer.disconnect();
  }, [bars, forming, hover]);
  const selected = hover == null ? shown.at(-1) : shown[hover];
  return <div className="chart-wrap">
    <div className="chart-readout mono">{selected ? <>
      {'origin' in selected && <span className="positive">Forming · sampled trades</span>}<span>O {selected.open.toFixed(2)}</span><span>H {selected.high.toFixed(2)}</span>
      <span>L {selected.low.toFixed(2)}</span><span>C {selected.close.toFixed(2)}</span>
    </> : <span>Completed candles will appear when market data connects</span>}</div>
    <canvas ref={ref} role="img" aria-label={shown.length ? `SPY one-minute candlestick chart, ${forming ? 'forming price' : 'last close'} ${shown.at(-1)!.close}` : 'SPY chart awaiting market data'}
      onMouseMove={event => {
        const r = event.currentTarget.getBoundingClientRect();
        setHover(Math.max(0, Math.min(shown.length - 1, Math.floor((event.clientX - r.left - 8) / (r.width - 76) * shown.length))));
      }} onMouseLeave={() => setHover(null)} />
    {!shown.length && <div className="chart-empty"><Radio size={28}/><strong>Waiting for the market feed</strong>
      <span>Connect your data provider to see SPY candles.</span></div>}
  </div>;
}

function Login({onLogin}: {onLogin: (csrf: string) => void}) {
  const [password, setPassword] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  return <main className="login"><div className="login-panel">
    <div className="brand"><Layers3 size={26}/><span>intraday<span className="brand-dot">.</span></span></div>
    <div className="login-icon"><LockKeyhole size={24}/></div>
    <p className="eyebrow">Your private trading desk</p><h1>Stay close to the trade.</h1>
    <p className="muted">SPY bias, execution, and risk. One place to follow your paper bot.</p>
    <form onSubmit={async event => {
      event.preventDefault(); setBusy(true); setError('');
      try { const r = await request('/api/login', {method: 'POST', body: JSON.stringify({password})}); onLogin(r.csrf); }
      catch (error) { setError((error as Error).message); } finally { setBusy(false); }
    }}>
      <label htmlFor="password">Dashboard password</label>
      <input id="password" type="password" autoComplete="current-password" required maxLength={256}
        value={password} onChange={e => setPassword(e.target.value)} aria-describedby="login-error"/>
      <p id="login-error" role="alert" className="error-text">{error}</p>
      <button className="primary full" disabled={busy}>{busy ? 'Signing in…' : 'Open trading desk'}<ArrowUpRight size={17}/></button>
    </form><div className="login-foot"><ShieldCheck size={15}/> Paper execution only · Private access</div>
  </div><div className="login-art" aria-hidden="true"><span>Observe.<br/>Test.<br/><em>Refine.</em></span><div className="art-lines"/></div></main>;
}

function Metrics({data}: {data: Snapshot}) {
  const metrics = [
    {label: 'Paper equity', value: dollars(data.equity), detail: 'Starting budget $200.00', icon: <BarChart3 size={16}/>},
    {label: 'Session P&L', value: dollars(data.day_pnl), detail: `Daily loss trigger ${dollars(data.settings.daily_loss_limit)}`, icon: <TrendingUp size={16}/>},
    {label: 'Open exposure', value: data.position ? '1 contract' : 'Flat', detail: data.position ? data.position.contract.kind.toUpperCase() : 'No open position', icon: <Layers3 size={16}/>},
    {label: 'Entries today', value: `${data.entries_today}${data.settings.max_entries_per_day == null ? '' : ` / ${data.settings.max_entries_per_day}`}`, detail: data.settings.max_entries_per_day == null ? 'No daily trade-count limit' : `Max premium ${dollars(data.settings.max_premium)}`, icon: <ShieldCheck size={16}/>},
  ];
  return <div className="metrics">{metrics.map((m, i) => <section className="metric" key={m.label}>
    <div className="metric-label">{m.label}{m.icon}</div><div className={`metric-value mono ${i === 1 && data.day_pnl < 0 ? 'negative' : ''}`}>{m.value}</div>
    <div className="metric-detail">{m.detail}</div></section>)}</div>;
}

function Overview({data}: {data: Snapshot}) {
  const b = data.bias, p = data.position;
  const a = data.entry_alignment;
  const filtered = data.settings.require_alignment;
  const conflicted = filtered && a.status === 'conflict';
  const noFreshSignal = data.market_bar_stale;
  const neutral = conflicted || noFreshSignal || (filtered && a.status !== 'aligned');
  const rawDirection = b.direction === 'flat' ? 'Flat' : b.direction === 'long' ? 'Long' : 'Short';
  const title = !b.ready ? 'Warming up' : noFreshSignal ? 'No fresh signal' : conflicted ? 'Mixed signals' :
    filtered && a.status === 'warming_up' ? 'Checking alignment' : b.direction === 'flat' ? 'No direction' :
    `${filtered ? 'Aligned ' : ''}${b.direction === 'long' ? 'Long' : 'Short'} bias`;
  const rows = [
    ['Confirmed pivots', b.structure_direction === 'long' ? 'Higher highs / lows' : b.structure_direction === 'short' ? 'Lower highs / lows' : 'Mixed'],
    [`${data.settings.lookback}-bar slope`, b.regression_span == null ? '—' : b.regression_span > 0 ? 'Rising' : b.regression_span < 0 ? 'Falling' : 'Flat'],
    ['Momentum / volume', b.momentum_label],
    ['VWAP', b.vwap_label], ['EMA stack', b.ema_stack],
  ];
  return <><Metrics data={data}/><div className="market-grid">
    <section className="panel chart-panel"><div className="panel-head"><div className="instrument"><span className="symbol-mark">S</span>
      <div><h2>SPY <span className="muted normal">S&P 500 ETF</span></h2><span className="small muted">1 minute · {data.settings.extended_hours ? 'Extended' : 'Regular'} hours · Eastern</span></div></div>
      <div className="price mono">{data.live_quote_fresh && data.live_quote ? dollars(data.live_quote.price) : data.last_bar ? dollars(data.last_bar.close) : '—'}<span>{data.live_quote_fresh && data.live_quote ? `Trade ${clock(data.live_quote.timestamp)} ET` : 'Last completed candle'}</span></div></div>
      <PriceChart bars={data.bars} forming={data.forming_candle}/><div className="chart-sampling-note">{data.forming_candle ? "Forming candle uses sampled trades; official OHLC replaces it at close." : "Waiting for a fresh trade to form the current candle."} Signals use completed candles.</div><div className="chart-footer"><span><span className="dot"/>{data.provider}</span><span>Bar close {data.last_bar ? clock(new Date(new Date(data.last_bar.timestamp).getTime() + 60000).toISOString()) : '—'} ET</span></div>
    </section>
    <section className="panel bias-panel"><div className="panel-head"><h2>Market bias</h2><span className={`tag ${noFreshSignal ? 'warning' : ''}`}>{noFreshSignal ? 'Stale candle' : 'Closed 1m'}</span></div>
      <div className={`bias-verdict ${neutral ? 'warning' : b.direction === 'long' ? 'positive' : b.direction === 'short' ? 'negative' : ''}`}>
        {neutral || b.direction === 'flat' ? <span className="flat-line"/> : b.direction === 'long' ? <ArrowUpRight size={34}/> : <ArrowDownLeft size={34}/>}
        <strong>{title}</strong>
        <span>{!b.ready ? `${data.bars.length} candles loaded` : noFreshSignal ? 'Awaiting a fresh completed candle' : conflicted ? 'Entries blocked by alignment' : conviction[b.conviction]}</span>
      </div><div className={`conviction-meter ${neutral ? 'conflicted' : ''}`} aria-label={`Original Pine conviction ${b.conviction} of 4`}>{[1,2,3,4].map(n => <i key={n} className={b.ready && n <= b.conviction ? 'filled' : ''}/>)}</div>
      <div className="indicator-reference">Original Pine: <strong>{b.ready ? `${rawDirection} · ${conviction[b.conviction]} (${b.conviction}/4)` : 'Warming up'}</strong></div>
      <dl className="bias-rows">{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{b.ready ? value : '—'}</dd></div>)}</dl>
      <details className="alignment-details"><summary>Entry alignment: {!filtered ? 'off' : a.status === 'aligned' ? 'passes' : a.status === 'conflict' ? 'blocked' : a.status === 'no_bias' ? 'no bias' : 'warming up'}</summary>
        {!filtered && <p>Original signal rules selected. Alignment checks are informational.</p>}
        {Object.keys(a.checks).length > 0 && <dl>{Object.entries(a.checks).map(([key, passes]) => <div key={key}><dt>{{vwap:'VWAP position & slope',ema:'EMA stack',regression:'Regression direction',structure:'Unbroken pivot structure'}[key] || key}</dt><dd className={passes ? 'positive' : 'warning'}>{passes ? 'Pass' : 'Fail'}</dd></div>)}</dl>}
        {a.reasons.length > 0 && <ul>{a.reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>}
      </details>
      <div className="panel-note"><Clock3 size={14}/><span>As of {data.last_bar ? clock(new Date(new Date(data.last_bar.timestamp).getTime() + 60000).toISOString()) : '—'} ET. Alignment is an entry filter; exits remain active.</span></div>
    </section>
  </div><div className="bottom-grid"><section className="panel"><div className="panel-head"><h2>Position management</h2><span className="tag">{p ? 'Managing' : 'No position'}</span></div>
    {p ? <div className="position-content"><div className="position-title"><strong>SPY {p.contract.strike} {p.contract.kind}</strong><span className="mono">{dollars(data.unrealized)}</span></div>
      <p className={`small ${data.position_quote_stale ? 'warning' : 'muted'}`}>{data.position_quote_stale ? 'Bid unavailable or stale — P&L uses the last observed bid.' : `Bid updated ${Math.max(0, Math.round(data.position_quote_age_seconds || 0))}s ago.`}</p>
      <dl className="position-grid"><div><dt>Entry</dt><dd className="mono">{dollars(p.entry_price)}</dd></div><div><dt>Last bid</dt><dd className="mono">{dollars(p.last_bid)}</dd></div>
      <div><dt>Trailing stop</dt><dd>{p.trailing_active ? 'Active' : 'Waiting for activation'}</dd></div><div><dt>Config</dt><dd>Version {p.config_version}</dd></div></dl>
      <p className="muted small">Entered {clock(p.entry_time)} ET · Max hold {p.settings.max_hold_minutes} min</p></div>
    : <div className="empty-state compact"><ShieldCheck size={24}/><div><strong>No capital in a trade</strong><p>{data.order ? `${data.order.side} order ${data.order.status} — awaiting broker confirmation.` : 'The engine is watching for the next eligible setup.'}</p></div></div>}
    <div className="signal-note"><span className="small muted">Latest decision</span><p>{data.skip_reason}</p></div>
  </section><section className="panel"><div className="panel-head"><h2>Execution guardrails</h2><ShieldCheck size={17} className="muted"/></div>
    <dl className="guardrails"><div><dt>Entry window</dt><dd>{data.settings.entry_start}–{data.settings.entry_end} ET</dd></div><div><dt>Begin closing</dt><dd>{data.settings.flatten_time} ET</dd></div>
    <div><dt>Initial stop / trail</dt><dd>{data.settings.initial_stop_pct}% / {data.settings.trailing_distance_pct}%</dd></div><div><dt>Trail activates at</dt><dd>+{data.settings.trailing_activation_pct}%</dd></div>
    <div><dt>Broker ledger</dt><dd>{data.reconciled ? <span className="positive">Reconciled</span> : <span className="warning">Awaiting reconciliation</span>}</dd></div></dl>
    <div className="panel-note"><Clock3 size={14}/><span>Short sessions close earlier. Stop targets are not guaranteed fills.</span></div>
  </section></div><TradeTable data={data}/></>;
}

function TradeTable({data}: {data: Snapshot}) {
  return <section className="panel"><div className="panel-head"><h2>Trade journal</h2><span className="small muted">Latest {Math.min(100, data.trades.length)} closed trades</span></div>
    {data.trades.length ? <div className="table-scroll"><table><thead><tr><th>Contract</th><th>Entry</th><th>Exit</th><th>P&L</th><th>Close reason</th></tr></thead>
      <tbody>{data.trades.map(({payload: t}) => <tr key={t.id}><td><strong>{t.symbol}</strong><span className="table-sub">{clock(t.exit_time)} ET</span></td><td className="mono">{dollars(t.entry_price)}</td><td className="mono">{dollars(t.exit_price)}</td><td className={`mono ${t.pnl < 0 ? 'negative' : 'positive'}`}>{dollars(t.pnl)}</td><td>{t.reason}</td></tr>)}</tbody></table></div>
    : <div className="empty-state"><BarChart3 size={26}/><div><strong>Your first trade starts the journal</strong><p>Broker-confirmed fills and closing reasons will appear here.</p></div></div>}
  </section>;
}

function Strategy({data, save, busy}: {data: Snapshot; save: (settings: Settings) => Promise<void>; busy: boolean}) {
  const [draft, setDraft] = useState<Settings>(() => ({...(data.pending_settings || data.settings)}));
  const [dirty, setDirty] = useState(false);
  const [version, setVersion] = useState(data.settings_revision);
  useEffect(() => {
    if (!dirty) { setDraft({...data.pending_settings || data.settings}); setVersion(data.settings_revision); }
  }, [data.settings_revision, data.pending_settings, dirty]);
  function field<K extends keyof Settings>(key: K, value: Settings[K]) {setDraft(v => ({...v, [key]: value})); setDirty(true);}
  function number(key: keyof Settings, label: string, min: number, max: number, step = 1, suffix = '') {
    return <label className="field" key={key} htmlFor={key}>{label}<div className="input-unit"><input id={key} type="number" min={min} max={max} step={step} required value={String(draft[key])}
      onChange={e => field(key, e.target.value === '' ? '' as never : Number(e.target.value) as never)}/><span>{suffix}</span></div></label>;
  }
  const stale = dirty && data.settings_revision !== version;
  return <form className="strategy-form" onSubmit={async e => {e.preventDefault(); try {await save(draft); setDirty(false);} catch { /* The parent announces server errors; keep edits. */ }}}>
    <section className="panel"><div className="panel-head"><div><h2>Choose the entry trigger</h2><p className="small muted">The original bias calculations stay the same across these presets.</p></div><span className="tag">Version {data.config_version}</span></div>
      <fieldset className="preset-grid"><legend className="sr-only">Entry preset</legend>{presets.map(p => <label key={p.id} className={`preset ${draft.entry_preset === p.id ? 'selected' : ''}`}>
        <input type="radio" name="entry_preset" value={p.id} checked={draft.entry_preset === p.id} onChange={() => field('entry_preset', p.id)}/><span className="radio-mark">{draft.entry_preset === p.id && <Check size={13}/>}</span>
        <strong>{p.title}</strong><span>{p.text}</span></label>)}</fieldset>
      <div className="alignment-setting"><label className="check-field"><input type="checkbox" checked={draft.require_alignment} onChange={e => field('require_alignment', e.target.checked)}/>Require aligned trend, VWAP, and EMAs</label><p>Calls require rising regression, bullish VWAP and EMA alignment, and unbroken bullish pivots. Puts require the reverse. Turn off only to compare the original signal rules.</p></div>
    </section><div className="settings-grid"><section className="panel"><div className="panel-head"><h2>Position & daily risk</h2><ShieldCheck size={17}/></div><div className="fields">
      {number('max_premium', 'Maximum position premium', 1, 200, .01, '$')}{number('daily_loss_limit', 'Daily loss trigger', 1, 200, .01, '$')}
      {number('cooldown_minutes', 'Entry cooldown', 0, 60, 1, 'min')}
    </div><div className="panel-note">One contract at a time · {draft.max_entries_per_day == null ? "Unlimited daily entries" : `${draft.max_entries_per_day} daily entries`} · Daily loss trigger applies</div></section>
    <section className="panel"><div className="panel-head"><h2>Trailing exit</h2><TrendingUp size={17}/></div><div className="fields">
      {number('initial_stop_pct', 'Initial stop below entry', 1, 80, .1, '%')}{number('trailing_activation_pct', 'Profit to activate trail', 1, 200, .1, '%')}
      {number('trailing_distance_pct', 'Distance below highest bid', 1, 50, .1, '%')}{number('max_hold_minutes', 'Maximum holding time', 1, 60, 1, 'min')}
    </div><div className="panel-note">Opposite bias and the closing cutoff also trigger an exit.</div></section>
    <section className="panel"><div className="panel-head"><h2>Session & indicator</h2><Clock3 size={17}/></div><div className="fields">
      {(['entry_start', 'entry_end', 'flatten_time'] as const).map((key, i) => <label className="field" key={key} htmlFor={key}>{['Start entries · ET', 'Stop entries · ET', 'Begin closing · ET'][i]}<input type="time" id={key} required value={draft[key]} onChange={e => field(key, e.target.value)}/></label>)}
      {number('lookback', 'Trend lookback', 20, 200, 1, 'bars')}{number('momentum_bars', 'Momentum window', 2, 10, 1, 'bars')}
      <label className="check-field"><input type="checkbox" checked={draft.extended_hours} onChange={e => field('extended_hours', e.target.checked)}/>Include extended-hours candles</label>
    </div></section><section className="panel"><div className="panel-head"><h2>Contract quality</h2><Settings2 size={17}/></div><div className="fields">
      {number('max_strike_distance_pct', 'Maximum distance from spot', .01, 10, .01, '%')}{number('max_spread_absolute', 'Maximum absolute spread', .01, .25, .01, '$')}
      {number('max_spread_pct', 'Maximum relative spread', 1, 30, .1, '%')}{number('quote_max_age_seconds', 'Maximum quote age', 1, 60, 1, 'sec')}
      {number('estimated_fee_per_side', 'Estimated fee per side', 0, 5, .01, '$')}
    </div><div className="panel-note">Strike distance applies above and below SPY’s price. Premium and spread limits still apply.</div></section></div>
    <div className="save-bar"><div><strong>{data.position || data.order ? 'Open trade settings stay locked' : 'Changes apply to the next position'}</strong><p>{stale ? 'Another session changed settings. Reload before saving.' : data.pending_settings ? 'A saved configuration is waiting for the current position to close.' : 'Saved changes are validated and acknowledged by the engine.'}</p></div>
      <div className="save-actions"><button type="button" disabled={!dirty || busy} onClick={() => {setDirty(false); setDraft({...data.pending_settings || data.settings}); setVersion(data.settings_revision);}}>Reset edits</button><button className="primary" disabled={!dirty || busy || stale}>{busy ? 'Sending…' : 'Save settings'}<Check size={16}/></button></div></div>
  </form>;
}

function Backtests({data, csrf, announce}: {data: Snapshot; csrf: string; announce: (v: string) => void}) {
  const [datasets, setDatasets] = useState<string[]>([]), [selected, setSelected] = useState(''), [busy, setBusy] = useState(false);
  const load = useCallback(() => {request('/api/datasets').then(r => {setDatasets(r.datasets); setSelected(v => v || r.datasets[0] || '');}).catch(e => announce(e.message));}, [announce]);
  useEffect(load, [load]);
  return <><div className="section-intro"><p className="eyebrow">Research before conviction</p><h2>Test the rules. Keep the evidence.</h2><p className="muted">Replay the same strategy against time-ordered data. Options P&L needs real bid/ask coverage.</p></div>
    <section className="panel"><div className="panel-head"><h2>Run a backtest</h2><button className="icon-button" aria-label="Refresh datasets" onClick={load}><RefreshCw size={16}/></button></div>
      <form className="backtest-form" onSubmit={async e => {e.preventDefault(); setBusy(true); try {await request('/api/backtests', {method: 'POST', body: JSON.stringify({dataset: selected, settings: data.pending_settings || data.settings})}, csrf); announce('Backtest queued. Start the worker if it is not running.');} catch (e) {announce((e as Error).message);} finally {setBusy(false);}}}>
        <label className="field" htmlFor="dataset">Dataset<select id="dataset" value={selected} onChange={e => setSelected(e.target.value)} required><option value="">Choose a dataset</option>{datasets.map(d => <option key={d}>{d}</option>)}</select></label>
        <button className="primary" disabled={busy || !selected || !data.backtest_allowed || data.jobs.some(j => ['queued','running'].includes(j.status))}><Play size={15}/>{busy ? 'Submitting…' : 'Run backtest'}</button>
      </form><div className="panel-note"><CircleHelp size={14}/>{!datasets.length ? 'Add a normalized .jsonl or .jsonl.gz file to DATA_DIR/datasets, then refresh.' : data.backtest_reason}</div>
    </section>
    {!data.jobs.length ? <section className="panel empty-state"><FlaskConical size={30}/><div><strong>A clean slate for your research</strong><p>No backtests yet. Missing quotes produce signal analysis, never estimated options returns.</p></div></section> : data.jobs.map(job => {
      const result = job.result && 'mode' in job.result ? job.result as Report : null;
      return <section className="panel" key={job.id}><div className="panel-head"><div><h2>{job.dataset}</h2><span className="small muted">{clock(job.created_at)} ET</span></div><div className="save-actions"><span className={`tag ${job.status === 'failed' ? 'negative' : ''}`}>{job.status}</span>{job.status === 'queued' && <button type="button" onClick={async () => {try {await request(`/api/backtests/${job.id}/cancel`, {method: 'POST'}, csrf); announce('Queued backtest canceled.');} catch(e) {announce((e as Error).message);}}}>Cancel queued job</button>}</div></div>
        {job.result && 'error' in job.result ? <p className="error-text report-note">{job.result.error}</p> : result ? <>
          <div className="report-metrics"><div><span>Options P&L</span><strong className="mono">{dollars(result.pnl)}</strong></div><div><span>Maximum drawdown</span><strong className="mono">{dollars(result.max_drawdown)}</strong></div><div><span>Signals / trades</span><strong className="mono">{result.signals} / {result.trade_count}</strong></div><div><span>Win rate</span><strong className="mono">{result.win_rate == null ? '—' : `${result.win_rate.toFixed(1)}%`}</strong></div></div>
          <div className="report-note"><span className="tag">{result.mode.replaceAll('_', ' ')}</span><p>{result.note}</p><span className="small muted">{result.coverage.bars.toLocaleString()} bars · {result.coverage.quotes.toLocaleString()} quotes · {result.coverage.gaps} gaps · {result.alignment_blocks || 0} setups filtered · {result.source}</span></div>
        </> : <div className="empty-state compact"><RefreshCw size={22}/><p>{job.status === 'queued' ? 'Waiting for the separate backtest worker.' : 'Reading data in bounded chunks. The trading engine runs independently.'}</p></div>}
      </section>;
    })}</>;
}

function App() {
  const [csrf, setCsrf] = useState<string | null>(null), [initializing, setInitializing] = useState(true);
  const [data, setData] = useState<Snapshot | null>(null), [tab, setTab] = useState('Overview');
  const [connected, setConnected] = useState(false), [message, setMessage] = useState(''), [busy, setBusy] = useState(false);
  const [tick, setTick] = useState(Date.now()), [pendingId, setPendingId] = useState<string | null>(null);
  const announce = useCallback((v: string) => setMessage(v), []);
  useEffect(() => {request('/api/session').then(r => setCsrf(r.csrf)).catch(() => {}).finally(() => setInitializing(false));}, []);
  useEffect(() => {const timer = setInterval(() => setTick(Date.now()), 2000); return () => clearInterval(timer);}, []);
  useEffect(() => {
    if (!csrf) return;
    let canceled = false;
    request('/api/status').then(r => {if (!canceled) setData(r);}).catch(e => announce(e.message));
    const events = new EventSource('/api/events');
    events.onmessage = event => {try {setData(JSON.parse(event.data)); setConnected(true);} catch {setConnected(false);}};
    events.onerror = () => setConnected(false);
    events.addEventListener('expired', () => {setCsrf(null); setData(null); events.close();});
    return () => {canceled = true; events.close();};
  }, [csrf, announce]);
  useEffect(() => {
    if (!pendingId || !data) return;
    const command = data.commands.find(c => c.id === pendingId);
    if (command && command.status !== 'queued') {
      setMessage(`${command.status === 'rejected' ? 'Rejected' : 'Engine acknowledged'}: ${command.result}`);
      setPendingId(null);
    }
  }, [data, pendingId]);
  async function command(kind: string) {
    if (busy || !csrf) return;
    setBusy(true); const id = requestId();
    try {await request('/api/commands', {method: 'POST', body: JSON.stringify({id, kind})}, csrf); setPendingId(id); setMessage(`${kind === 'flatten' ? 'Flatten & pause' : kind} queued — waiting for the engine.`);}
    catch (e) {setMessage((e as Error).message);} finally {setBusy(false);}
  }
  if (initializing) return <div className="boot"><Layers3 size={30}/><span>Opening your desk…</span></div>;
  if (!csrf) return <Login onLogin={setCsrf}/>;
  const stale = !data?.heartbeat || tick - new Date(data.heartbeat).getTime() > 10000;
  const controls = <><button disabled={busy || pendingId != null || (!data?.paused && stale) || (data?.paused && (!data.reconciled || !data.connected || stale))} onClick={() => command(data?.paused ? 'resume' : 'pause')}>
    {data?.paused ? <Play size={15}/> : <Pause size={15}/>} {data?.paused ? 'Resume bot' : 'Pause entries'}</button>
    <button className="danger" disabled={busy || pendingId != null} onClick={() => command('flatten')}><Square size={14}/>Flatten & pause</button></>;
  return <div className="app-shell"><a className="skip-link" href="#main">Skip to content</a><aside className="sidebar">
    <div className="brand"><Layers3 size={24}/><span>intraday<span className="brand-dot">.</span></span></div>
    <div className="workspace-label">Trading workspace</div><nav aria-label="Main navigation">{[
      ['Overview', <BarChart3 size={18}/>], ['Strategy', <Settings2 size={18}/>], ['Backtests', <FlaskConical size={18}/>], ['Activity', <Activity size={18}/>],
    ].map(([label, icon]) => <button key={String(label)} aria-label={String(label)} className={tab === label ? 'active' : ''} aria-current={tab === label ? 'page' : undefined} onClick={() => setTab(String(label))}>{icon}<span>{label}</span>{tab === label && <ChevronRight size={14}/>}</button>)}</nav>
    <div className="sidebar-bottom"><div className="paper-card"><ShieldCheck size={20}/><strong>Paper environment</strong><p>Alpaca execution.<br/>No live trading adapter.</p></div>
      </div>
  </aside><div className="workspace"><header className="topbar"><div className="breadcrumb">Workspace <ChevronRight size={13}/><span>{tab}</span></div><div className="topbar-right"><span className={`connection ${connected && !stale ? 'positive' : 'warning'}`}>{connected && !stale ? <Radio size={14}/> : <WifiOff size={14}/>}<span>{connected && !stale ? 'Desk connected' : 'Reconnecting'}</span></span><span className="tag paper">PAPER</span><button className="icon-button" aria-label="Sign out" onClick={async () => {try {await request('/api/logout', {method: 'POST'}, csrf); setCsrf(null); setData(null);} catch(e) {announce((e as Error).message);}}}><LogOut size={15}/></button></div></header>
    <main id="main"><div className="page-heading"><div><p className="eyebrow">{new Date(tick).toLocaleDateString('en-US', {timeZone: 'America/New_York', month: 'long', day: 'numeric', year: 'numeric'})} <span>·</span> {clock(new Date(tick).toISOString())} ET</p><h1>{tab === 'Overview' ? 'Trading overview' : tab === 'Strategy' ? 'Strategy settings' : tab === 'Backtests' ? 'Strategy lab' : 'Engine activity'}</h1></div><div className="bot-controls">{controls}</div></div>
    {message && <div className="toast" role="status"><Activity size={17}/><span>{message}</span><button className="text-button" onClick={() => setMessage('')}>Dismiss</button></div>}
    {!data ? <section className="panel empty-state"><RefreshCw size={24}/><p>Loading engine state…</p></section> : <>
      <div className={`status-strip ${data.error || stale || !data.connected ? 'attention' : ''}`}><div><span className={`status-dot ${data.paused || stale || !data.connected ? 'idle' : ''}`}/><strong>{stale ? 'Engine offline' : data.paused ? 'Bot paused' : !data.connected ? 'Waiting for data' : 'Bot running'}</strong><span className="status-description">{data.error || (stale ? 'Check the engine service. Broker exposure may still exist.' : data.paused ? data.pause_reason : !data.connected ? 'Market data unavailable. Entries blocked; reconnecting.' : 'Automatic entries enabled. Exits managed continuously.')}</span></div><span className="small mono">SPY · 0DTE</span></div>
      {data.feed_quality !== 'real' && <div className="feed-notice"><CircleHelp size={15}/><span>{data.feed_quality === 'unconfigured' ? 'Market data is not configured.' : 'Development feed — indicative or limited coverage. Paper results do not validate scalping performance.'}</span></div>}
      {tab === 'Overview' ? <Overview data={data}/> : tab === 'Strategy' ? <Strategy data={data} busy={busy || pendingId != null} save={async settings => {
        setBusy(true); const id = requestId(); try {await request('/api/settings', {method: 'PUT', body: JSON.stringify({id, expected_version: data.settings_revision, settings})}, csrf); setPendingId(id); announce('Settings queued — waiting for engine validation.');} catch(e) {announce((e as Error).message); throw e;} finally {setBusy(false);}
      }}/> : tab === 'Backtests' ? <Backtests data={data} csrf={csrf} announce={announce}/> : <>
        <section className="panel"><div className="panel-head"><h2>Command acknowledgments</h2><span className="small muted">Engine heartbeat {clock(data.heartbeat)} ET</span></div>
          {data.commands.length ? <div className="command-list">{data.commands.map(c => <div key={c.id}><span className={`command-icon ${c.status === 'rejected' ? 'negative' : ''}`}>{c.status === 'applied' ? <Check size={17}/> : <Clock3 size={17}/>}</span><div><strong>{c.kind}</strong><p>{c.result || 'Waiting for the engine'}</p></div><span className="tag">{c.status}</span><time className="small muted">{clock(c.created_at)}</time></div>)}</div> : <div className="empty-state"><Activity size={26}/><p>Commands and acknowledgments will appear here.</p></div>}
        </section><TradeTable data={data}/></>}
    </>}
    <footer><span><LockKeyhole size={12}/>Private trading desk</span><span>One contract. Defined rules. Every decision recorded.</span></footer>
    </main></div></div>;
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
