import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Activity, ArrowDownLeft, ArrowUpRight, Check, CircleHelp, Clock3,
  LogOut, Pause, Play, RefreshCw, Square } from 'lucide-react';
import type { Command, Report, Settings, Snapshot, Symbol } from './types';
import './style.css';
import { MarketChart } from './PriceChart';
import { AlertPanel, useBrowserSound } from './Alerts';
import { EntryActivity, ReplayEvaluations } from './EntryActivity';
import { ShadowExperiment } from './ShadowExperiment';
import './secondary.css';
import { hydrateSnapshot } from './stream';
import { useEngineHealth } from './useEngineHealth';
import { TradeJournal } from './TradeJournal';

const dollars = (n: number | null | undefined) => n == null ? '—' : new Intl.NumberFormat('en-US', {
  style: 'currency', currency: 'USD', minimumFractionDigits: 2,
}).format(n);
const clock = (v: string | null | undefined) => v ? new Date(v).toLocaleTimeString('en-US', {
  timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', second: '2-digit',
}) : '—';
const conviction = ['No trade', 'Weak', 'Marginal', 'Probable', 'Confirmed'];
const researchPrice = new Intl.NumberFormat('en-US', {style:'currency', currency:'USD', maximumFractionDigits:4});
function requestId(): string {
  if (crypto.randomUUID) return crypto.randomUUID();
  // getRandomValues also works on a private HTTP tailnet address, unlike randomUUID.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = bytes[6] & 15 | 64; bytes[8] = bytes[8] & 63 | 128;
  const hex = [...bytes].map(b => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
}
const presets = [
  {id: 'confirmed_breakout', title: 'Confirmed + breakout', text: '4/4 conviction. Close beyond the prior high or low.'},
  {id: 'confirmed_transition', title: 'Confirmed bias', text: 'First completed candle that turns confirmed long or short.'},
  {id: 'probable_breakout', title: 'Probable + breakout', text: '3/4 or higher. Close beyond the prior high or low.'},
] as const;

class HttpError extends Error {
  constructor(message: string, readonly status: number) {super(message);}
}

function definitiveRefusal(error: unknown): error is HttpError {
  return error instanceof HttpError && [400, 401, 403, 409, 413, 422].includes(error.status);
}

function acknowledgmentMessage(command: Command) {
  if (command.kind === 'withdrawn') return 'Request withdrawn. A late copy cannot apply.';
  return `${command.status === 'rejected' ? 'Rejected' : 'Engine acknowledged'}: ${command.result}`;
}

async function request(path: string, options: RequestInit = {}, csrf = '') {
  const response = await fetch(path, {...options, credentials: 'same-origin', headers: {
    'Content-Type': 'application/json', ...(csrf ? {'X-CSRF-Token': csrf} : {}), ...options.headers,
  }});
  if (!response.ok) {
    const data = await response.json().catch(() => ({detail: 'Server unavailable'}));
    const detail = typeof data.detail === 'string' ? data.detail : data.detail?.map(
      (e: {loc: string[]; msg: string}) => `${e.loc.slice(1).join('.')}: ${e.msg}`,
    ).join('; ');
    throw new HttpError(detail || `Request failed (${response.status})`, response.status);
  }
  return response.json();
}

function Brand() {
  return <span className="brand">Intraday<span className="brand-mark" aria-hidden="true"/></span>;
}

function Login({onLogin}: {onLogin: (csrf: string) => void}) {
  const [password, setPassword] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  return <div className="login">
    <header className="masthead"><div className="masthead-inner"><Brand/><span className="paper-label">Paper trading</span></div></header>
    <main className="login-panel"><div className="desk-label">0DTE / Paper</div>
    <h1>Trading desk</h1><p className="muted">Sign in to your paper trading account.</p>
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
    </form></main></div>;
}

function Metrics({data}: {data: Snapshot}) {
  const pnl = data.day_pnl;
  const metrics = [
    {label: 'Paper equity', value: dollars(data.equity), detail: 'Starting budget $200.00'},
    {label: 'Session P&L', value: `${pnl > 0 ? '+' : ''}${dollars(pnl)}`, tone: pnl < 0 ? 'negative' : pnl > 0 ? 'positive' : '', detail: `Daily loss trigger ${dollars(data.settings.daily_loss_limit)}`},
    {label: 'Open exposure', value: data.position ? '1 contract' : 'Flat', detail: data.position ? `${data.position.contract.underlying} ${data.position.contract.strike} ${data.position.contract.kind}` : data.order ? 'Order pending' : 'No open position'},
    {label: 'Entries today', value: `${data.entries_today}${data.settings.max_entries_per_day == null ? '' : ` / ${data.settings.max_entries_per_day}`}`, detail: data.settings.max_entries_per_day == null ? 'No daily trade-count limit' : `Max premium ${dollars(data.settings.max_premium)}`},
  ];
  return <dl className="metrics" aria-label="Session totals">{metrics.map(m => <div className="metric" key={m.label}>
    <dt>{m.label}</dt><dd className={`metric-value ${m.tone || ''}`}>{m.value}</dd>
    <dd className="metric-detail">{m.detail}</dd></div>)}</dl>;
}

function Overview({data}: {data: Snapshot}) {
  const b = data.bias, p = data.position;
  const a = data.entry_alignment;
  const filtered = data.settings.require_alignment;
  const gated = filtered || data.settings.require_session_pivots;
  const conflicted = gated && a.status === 'conflict';
  const noFreshSignal = data.market_bar_stale;
  const neutral = conflicted || noFreshSignal || (gated && a.status !== 'aligned');
  const rawDirection = b.direction === 'flat' ? 'Flat' : b.direction === 'long' ? 'Long' : 'Short';
  const pivots = data.settings.require_session_pivots ? b.session_structure_direction : b.structure_direction;
  const title = !b.ready ? 'Warming up' : noFreshSignal ? 'No fresh signal' : conflicted ? 'Mixed signals' :
    gated && a.status === 'warming_up' ? 'Checking alignment' : b.direction === 'flat' ? 'No direction' :
    `${filtered ? 'Aligned ' : data.settings.require_session_pivots ? 'Pivot-aligned ' : ''}${b.direction === 'long' ? 'Long' : 'Short'} bias`;
  const rows = [
    [data.settings.require_session_pivots ? 'Session pivot structure' : 'Confirmed pivots',
      data.settings.require_session_pivots && !b.session_pivots_ready ? 'Waiting for confirmation' :
      pivots === 'long' ? 'Higher highs / lows' : pivots === 'short' ? 'Lower highs / lows' : 'Mixed'],
    [`${data.settings.lookback}-bar slope`, b.regression_span == null ? '—' : b.regression_span > 0 ? 'Rising' : b.regression_span < 0 ? 'Falling' : 'Flat'],
    ['Momentum / volume', b.momentum_label],
    ['VWAP', b.vwap_label], ['EMA stack', b.ema_stack],
  ];
  return <><Metrics data={data}/><div className="market-grid">
    <MarketChart data={data}/>
    <section className="panel bias-panel"><div className="panel-head"><h2>Market bias</h2><span className={`tag ${noFreshSignal ? 'warning' : ''}`}>{noFreshSignal ? 'Stale candle' : 'Closed 1m'}</span></div>
      <div className={`bias-verdict ${noFreshSignal || conflicted ? 'warning' : neutral || !b.ready ? '' : b.direction === 'long' ? 'positive' : b.direction === 'short' ? 'negative' : ''}`}>
        <strong>{title}</strong>
        {!neutral && b.ready && b.direction !== 'flat' && (b.direction === 'long' ? <ArrowUpRight size={25}/> : <ArrowDownLeft size={25}/>)}
        <span>{!b.ready ? `${data.bars.length} candles loaded` : noFreshSignal ? 'Waiting for the next completed candle' : conflicted ? 'Entries blocked by alignment' : conviction[b.conviction]}</span>
      </div>
      <div className="indicator-reference"><div><span>Pine bias</span><strong>{b.ready ? `${rawDirection} · ${conviction[b.conviction]} (${b.conviction}/4)` : 'Warming up'}</strong></div>
        <div className="conviction-meter" aria-hidden="true">{[1,2,3,4].map(n => <i key={n} className={b.ready && n <= b.conviction ? 'filled' : ''}/>)}</div>
      </div>
      <dl className="bias-rows">{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{b.ready ? value : '—'}</dd></div>)}</dl>
      <details className="alignment-details"><summary><span>Entry alignment</span><strong>{!gated ? 'off' : a.status === 'aligned' ? 'passes' : a.status === 'conflict' ? 'blocked' : a.status === 'no_bias' ? 'no bias' : 'warming up'}</strong></summary>
        {!gated && <p>Using the original Pine entry rules. Alignment checks are shown for reference.</p>}
        {Object.keys(a.checks).length > 0 && <dl>{Object.entries(a.checks).map(([key, passes]) => <div key={key}><dt>{{vwap:'VWAP position & slope',ema:'EMA stack',regression:'Regression direction',structure:'Unbroken pivot structure',session_structure:'Current-session pivots'}[key] || key}</dt><dd className={passes ? 'positive' : 'warning'}>{passes ? 'Pass' : 'Fail'}</dd></div>)}</dl>}
        {a.reasons.length > 0 && <ul>{a.reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>}
      </details>
      <div className="panel-note bias-time"><Clock3 size={14}/><span>{data.last_bar ? `Candle closed ${clock(new Date(new Date(data.last_bar.timestamp).getTime() + 60000).toISOString())} ET` : 'Awaiting first candle close'}</span></div>
    </section>
  </div><div className="bottom-grid"><section className="panel"><div className="panel-head"><h2>Position</h2>{p && <span className="tag">Open</span>}</div>
    {p ? <div className="position-content"><div className="position-title"><strong>{p.contract.underlying} {p.contract.strike} {p.contract.kind}</strong><span className="mono">{dollars(data.unrealized)}</span></div>
      <p className={`small ${data.position_quote_stale ? 'warning' : 'muted'}`}>{data.position_quote_stale ? 'Bid unavailable or stale — P&L uses the last observed bid.' : `Bid updated ${Math.max(0, Math.round(data.position_quote_age_seconds || 0))}s ago.`}</p>
      <dl className="position-grid"><div><dt>Entry</dt><dd className="mono">{dollars(p.entry_price)}</dd></div><div><dt>Last bid</dt><dd className="mono">{dollars(p.last_bid)}</dd></div>
      <div><dt>Trailing stop</dt><dd>{p.trailing_active ? 'Active' : 'Waiting for activation'}</dd></div><div><dt>Config</dt><dd>Version {p.config_version}</dd></div>
      {p.settings.break_even_activation_pct != null && <div><dt>Break-even stop</dt><dd>{p.break_even_active ? 'Active' : `Arms at +${p.settings.break_even_activation_pct}%`}</dd></div>}
      {p.settings.take_profit_pct != null && <div><dt>Take profit</dt><dd>+{p.settings.take_profit_pct}%</dd></div>}</dl>
      <p className="muted small">Entered {clock(p.entry_time)} ET · Max hold {p.settings.max_hold_minutes} min</p></div>
    : <div className="empty-position"><span className="empty-dash" aria-hidden="true">—</span><strong>No open position</strong>{data.order && <p>{data.order.side} order {data.order.status} · Awaiting broker confirmation</p>}</div>}
    <div className="signal-note"><span className="small muted">Latest decision</span><p>{data.skip_reason}</p></div>
    {data.entry_research && <details className="entry-research"><summary>Last contract estimate</summary>
      <p>Research only. These estimates do not change entries or contract selection.</p>
      <p>{data.entry_research.contract_symbol} · {researchPrice.format(data.entry_research.strike)} {data.entry_research.kind} · {journalTime(data.entry_research.at)}</p>
      {data.entry_research.status === 'estimated' && data.entry_research.delta != null && data.entry_research.iv != null ?
        <p>Delta {data.entry_research.delta.toFixed(3)} · Implied volatility {(data.entry_research.iv * 100).toFixed(1)}%</p>
        : <p>Estimate unavailable{data.entry_research.reason && ` · ${data.entry_research.reason}`}</p>}
      <p>Underlying {researchPrice.format(data.entry_research.spot)} at {clock(data.entry_research.spot_at)} ET · Option midpoint {researchPrice.format(data.entry_research.mid)} at {clock(data.entry_research.quote_at)} ET</p>
      <p>{data.entry_research.model === 'black_scholes_merton_european' ? 'European Black–Scholes–Merton' : data.entry_research.model} · Rate {data.entry_research.rate * 100}% · Dividend yield {data.entry_research.dividend_yield * 100}% · {data.entry_research.year_basis}</p>
      {data.entry_research.maturity && <p>Model expiration {journalTime(data.entry_research.maturity)}</p>}
    </details>}
  </section><section className="panel"><div className="panel-head"><h2>Execution limits</h2></div>
    <dl className="guardrails"><div><dt>Entry window</dt><dd>{data.settings.entry_start}–{data.settings.entry_end} ET</dd></div><div><dt>Begin closing</dt><dd>{data.settings.flatten_time} ET</dd></div>
    <div><dt>Initial stop / trail</dt><dd>{data.settings.initial_stop_pct}% / {data.settings.trailing_distance_pct}%</dd></div><div><dt>Trail activates at</dt><dd>+{data.settings.trailing_activation_pct}%</dd></div>
    <div><dt>Broker ledger</dt><dd>{data.reconciled ? <span>Reconciled</span> : <span className="warning">Awaiting reconciliation</span>}</dd></div></dl>
    <div className="panel-note"><Clock3 size={14}/><span>Short sessions close earlier. Stop targets are not guaranteed fills.</span></div>
  </section></div><TradeTable data={data}/></>;
}

const logDate = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric',
});

function journalTime(timestamp: string) {
  return `${logDate.format(new Date(timestamp))} · ${clock(timestamp)} ET`;
}

function TradeTable({data}: {data: Snapshot}) {
  return <TradeJournal revision={data.trades.map(row => row.payload.id).join('|')}/>;
}

function sameSettings(a: Settings, b: Settings) {
  return Object.keys(a).length === Object.keys(b).length &&
    (Object.keys(a) as (keyof Settings)[]).every(key => JSON.stringify(a[key]) === JSON.stringify(b[key]));
}

function Strategy({data, save, busy, withdrawal}: {withdrawal: number; data: Snapshot; save: (settings: Settings) => Promise<void>; busy: boolean}) {
  const [draft, setDraft] = useState<Settings>(() => ({...(data.pending_settings || data.settings)}));
  const [dirty, setDirty] = useState(false);
  const [version, setVersion] = useState(data.settings_revision);
  const submittedSettings = useRef<Settings | null>(null);
  useEffect(() => {submittedSettings.current = null;}, [withdrawal]);
  useEffect(() => {
    const saved = data.pending_settings || data.settings;
    const submitted = submittedSettings.current;
    const accepted = submitted != null && sameSettings(submitted, saved);
    if (accepted) {
      setVersion(data.settings_revision);
      submittedSettings.current = null;
    }
    if (!dirty || (sameSettings(draft, saved) && (!submitted || accepted))) {
      setDraft(current => sameSettings(current, saved) ? current : {...saved});
      setVersion(data.settings_revision);
      setDirty(false);
    }
  }, [data.settings_revision, data.pending_settings, data.settings, draft, dirty, withdrawal]);
  function field<K extends keyof Settings>(key: K, value: Settings[K]) {setDraft(v => ({...v, [key]: value})); setDirty(true);}
  function number(key: keyof Settings, label: string, min: number, max: number, step = 1, suffix = '', optional = false) {
    return <label className="field" key={key} htmlFor={key}>{label}<div className="input-unit"><input id={key} type="number" min={min} max={max} step={step} required={!optional}
      placeholder={optional ? 'Off' : undefined} value={String(draft[key] ?? '')}
      onChange={e => field(key, e.target.value !== '' ? Number(e.target.value) : optional ? null : '')}/><span>{suffix}</span></div></label>;
  }
  const stale = dirty && data.settings_revision !== version;
  return <form className="strategy-form" onSubmit={async e => {
    e.preventDefault(); submittedSettings.current = draft;
    try {await save(draft);} catch (error) {
      if (definitiveRefusal(error)) submittedSettings.current = null;
      // An uncertain response can still change saved settings; retain newer edits.
    }
  }}>
    <section className="panel"><div className="panel-head"><h2>Markets</h2><span className="section-meta">Shared account limits</span></div>
      <fieldset className="market-selection"><legend className="sr-only">Markets to scan</legend>
        {(['SPY', 'QQQ', 'IWM'] as Symbol[]).map(symbol => <label key={symbol}>
          <input type="checkbox" aria-label={`Enable ${symbol}`} checked={draft.enabled_symbols.includes(symbol)}
            disabled={draft.enabled_symbols.length === 1 && draft.enabled_symbols.includes(symbol)}
            onChange={event => {
              const enabled = (['SPY', 'QQQ', 'IWM'] as Symbol[]).filter(ticker => ticker === symbol ? event.target.checked : draft.enabled_symbols.includes(ticker));
              field('enabled_symbols', enabled);
              if (!enabled.includes(draft.symbol)) field('symbol', enabled[0]);
            }}/><span><strong>{symbol}</strong><span>{{SPY: 'S&P 500', QQQ: 'Nasdaq-100', IWM: 'Russell 2000'}[symbol]}</span></span>
        </label>)}
      </fieldset><label className="field">Primary market<select aria-label="Primary market" value={draft.symbol} onChange={e => field('symbol', e.target.value as Symbol)}>{draft.enabled_symbols.map(symbol => <option key={symbol}>{symbol}</option>)}</select></label><div className="panel-note">One shared budget, daily loss limit, and open position across all enabled markets.</div>
    </section>
    <section className="panel"><div className="panel-head"><h2>Entry trigger</h2><span className="section-meta">Active config v{data.config_version}</span></div>
      <fieldset className="preset-grid"><legend className="sr-only">Entry preset</legend>{presets.map(p => <label key={p.id} className={`preset ${draft.entry_preset === p.id ? 'selected' : ''}`}>
        <input type="radio" name="entry_preset" value={p.id} checked={draft.entry_preset === p.id} onChange={() => field('entry_preset', p.id)}/>
        <strong>{p.title}</strong><span>{p.text}</span></label>)}</fieldset>
      <div className="alignment-setting"><label className="check-field"><input type="checkbox" aria-describedby="alignment-hint" checked={draft.require_alignment} onChange={e => field('require_alignment', e.target.checked)}/>Require aligned trend, VWAP, and EMAs</label><p id="alignment-hint">Calls require a rising trend, bullish VWAP and EMAs, and intact bullish pivots. Puts require the reverse.</p></div>
      <div className="alignment-setting"><label className="check-field"><input type="checkbox" aria-describedby="session-pivot-hint" checked={draft.require_session_pivots} onChange={e => field('require_session_pivots', e.target.checked)}/>Require current-session pivots</label><p id="session-pivot-hint">Entries wait for two confirmed pivot highs and two confirmed lows whose full confirmation windows fall in this session. This filter can run independently of trend alignment.</p></div>
    </section><div className="settings-grid"><section className="panel"><div className="panel-head"><h2>Position & daily risk</h2></div><div className="fields">
      {number('max_premium', 'Maximum position premium', 1, 200, .01, '$')}{number('daily_loss_limit', 'Daily loss trigger', 1, 200, .01, '$')}
      {number('max_entries_per_day', 'Maximum daily entries', 1, 50, 1, '', true)}
      {number('cooldown_minutes', 'Entry cooldown', 0, 60, 1, 'min')}
    </div><div className="panel-note">One contract at a time · {draft.max_entries_per_day == null ? "Unlimited daily entries" : `${draft.max_entries_per_day} daily entries`} · Daily loss trigger applies</div></section>
    <section className="panel"><div className="panel-head"><h2>Exit rules</h2></div><div className="fields">
      {number('initial_stop_pct', 'Initial stop below entry', 1, 80, .1, '%')}{number('trailing_activation_pct', 'Profit to activate trail', 1, 200, .1, '%')}
      {number('trailing_distance_pct', 'Distance below highest bid', 1, 50, .1, '%')}{number('max_hold_minutes', 'Maximum holding time', 1, 60, 1, 'min')}
      {number('exit_buffer_cents', 'Sell limit buffer below bid', 0, .05, .01, '$')}
      {number('take_profit_pct', 'Take profit at gain', 5, 200, .1, '%', true)}
      {number('break_even_activation_pct', 'Gain to arm break-even stop', 5, 50, .1, '%', true)}
    </div><div className="panel-note">The sell buffer is dollars per share. Leave an optional exit percentage blank to turn it off. Opposite bias and the closing cutoff also trigger an exit.</div></section>
    <section className="panel"><div className="panel-head"><h2>Session & indicators</h2></div><div className="fields">
      {(['entry_start', 'entry_end', 'flatten_time'] as const).map((key, i) => <label className="field" key={key} htmlFor={key}>{['Start entries · ET', 'Stop entries · ET', 'Begin closing · ET'][i]}<input type="time" id={key} required value={draft[key]} onChange={e => field(key, e.target.value)}/></label>)}
      {number('lookback', 'Trend lookback', 20, 200, 1, 'bars')}{number('momentum_bars', 'Momentum window', 2, 10, 1, 'bars')}
      <label className="check-field"><input type="checkbox" checked={draft.extended_hours} onChange={e => field('extended_hours', e.target.checked)}/>Include extended-hours candles</label>
    </div></section><section className="panel"><div className="panel-head"><h2>Contract filters</h2></div><div className="fields">
      {number('max_strike_distance_pct', 'Maximum distance from spot', .01, 10, .01, '%')}{number('max_spread_absolute', 'Maximum absolute spread', .01, .25, .01, '$')}
      {number('max_spread_pct', 'Maximum relative spread', 1, 30, .1, '%')}{number('quote_max_age_seconds', 'Maximum quote age', 1, 60, 1, 'sec')}
      {number('estimated_fee_per_side', 'Estimated fee per side', 0, 5, .01, '$')}
    </div><div className="panel-note">Strike distance applies on either side of each underlying’s price.</div></section></div>
    <div className="save-bar"><div><strong>{data.position || data.order ? 'Open trade settings stay locked' : 'Changes apply to the next position'}</strong>{(stale || data.pending_settings || dirty) && <p>{stale ? 'Settings changed in another session. Reset edits to load the latest version.' : data.pending_settings ? 'Saved settings are queued for the next position.' : 'You have unsaved edits.'}</p>}</div>
      <div className="save-actions"><button type="button" disabled={!dirty || busy} onClick={() => {submittedSettings.current = null; setDirty(false); setDraft({...data.pending_settings || data.settings}); setVersion(data.settings_revision);}}>Reset edits</button><button className="primary" disabled={!dirty || busy || stale}>{busy ? 'Sending…' : 'Save settings'}<Check size={16}/></button></div></div>
  </form>;
}

function Backtests({data, csrf, announce}: {data: Snapshot; csrf: string; announce: (v: string) => void}) {
  const [datasets, setDatasets] = useState<string[]>([]), [selected, setSelected] = useState(''), [busy, setBusy] = useState(false);
  const load = useCallback(() => {request('/api/datasets').then(r => {setDatasets(r.datasets); setSelected(v => v || r.datasets[0] || '');}).catch(e => announce(e.message));}, [announce]);
  useEffect(load, [load]);
  return <div className="backtest-page">
    <section className="panel"><div className="panel-head"><h2>Replay a dataset</h2><button className="icon-button" aria-label="Refresh datasets" title="Refresh datasets" onClick={load}><RefreshCw size={16}/></button></div>
      <form className="backtest-form" onSubmit={async e => {e.preventDefault(); setBusy(true); try {await request('/api/backtests', {method: 'POST', body: JSON.stringify({dataset: selected, settings: data.pending_settings || data.settings})}, csrf); announce('Backtest queued. Start the worker if it is not running.');} catch (e) {announce((e as Error).message);} finally {setBusy(false);}}}>
        <label className="field" htmlFor="dataset">Dataset<select id="dataset" value={selected} onChange={e => setSelected(e.target.value)} required><option value="">Choose a dataset</option>{datasets.map(d => <option key={d}>{d}</option>)}</select></label>
        <button className="primary" disabled={busy || !selected || !data.backtest_allowed || data.jobs.some(j => ['queued','running'].includes(j.status))}><Play size={15}/>{busy ? 'Submitting…' : 'Run backtest'}</button>
      </form><div className="panel-note">{!datasets.length ? 'Add a normalized .jsonl or .jsonl.gz file to DATA_DIR/datasets, then refresh.' : data.backtest_reason}</div>
    </section>
    {!data.jobs.length ? <section className="panel"><div className="panel-head"><h2>Run history</h2></div><div className="record-empty"><strong>No backtests yet</strong><p>Each run records signal counts. Options P&L requires complete bid and ask coverage.</p></div></section> : data.jobs.map(job => {
      const result = job.result && 'mode' in job.result ? job.result as Report : null;
      return <section className="panel" key={job.id}><div className="panel-head run-header"><div><h2>{job.dataset}</h2><time dateTime={job.created_at} className="section-meta">{journalTime(job.created_at)}</time></div><div className="run-actions"><span className="record-status" data-status={job.status}>{job.status}</span>{job.status === 'queued' && <button type="button" onClick={async () => {try {await request(`/api/backtests/${job.id}/cancel`, {method: 'POST'}, csrf); announce('Queued backtest canceled.');} catch(e) {announce((e as Error).message);}}}>Cancel queued job</button>}</div></div>
        {job.result && 'error' in job.result ? <p className="error-text report-note">{job.result.error}</p> : result ? <>
          <div className="report-metrics"><div><span>Options P&L</span><strong className="mono">{dollars(result.pnl)}</strong></div><div><span>Maximum drawdown</span><strong className="mono">{dollars(result.max_drawdown)}</strong></div><div><span>Signals / trades</span><strong className="mono">{result.signals} / {result.trade_count}</strong></div><div><span>Win rate</span><strong className="mono">{result.win_rate == null ? '—' : `${result.win_rate.toFixed(1)}%`}</strong></div></div>
          <div className="report-note"><span className="tag">{result.mode.replaceAll('_', ' ')}</span><p>{result.note}</p><span className="small muted">{result.coverage.bars.toLocaleString()} bars · {result.coverage.quotes.toLocaleString()} quotes · {result.coverage.gaps} gaps · {result.alignment_blocks || 0} setups filtered · {result.source}</span></div>
          {result.contract_evaluations && <ReplayEvaluations totals={result.contract_evaluations}/>}
        </> : job.status === 'queued' || job.status === 'running' ? <p className="job-progress">{job.status === 'queued' ? 'Waiting for the separate backtest worker.' : 'Replay in progress.'}</p> : null}
      </section>;
    })}</div>;
}

function ActivityLog({data, stale, sound}: {data: Snapshot; stale: boolean; sound: ReturnType<typeof useBrowserSound>}) {
  return <div className="activity-page"><AlertPanel health={data.alert_status} stale={stale} sound={sound}/>
    <EntryActivity data={data}/>
    <section className="panel activity-log"><div className="panel-head">
    <h2>Command acknowledgments</h2><span className="section-meta">Heartbeat {clock(data.heartbeat)} ET</span>
  </div>
    {data.commands.length ? <ol className="command-list">{data.commands.map(command =>
      <li key={command.id}>
        <time dateTime={command.created_at}>{journalTime(command.created_at)}</time>
        <div><strong>{command.kind}</strong><p>{command.result || 'Waiting for the engine'}</p></div>
        <span className="record-status" data-status={command.status}>{command.status}</span>
      </li>
    )}</ol> : <div className="record-empty"><strong>No commands yet</strong><p>Bot controls and settings changes appear here with the engine’s response.</p></div>}
  </section><TradeTable data={data}/></div>;
}

type PendingRequest = {session: string; kind: string; path: string; method: 'POST' | 'PUT'; body: string};

function App() {
  const [csrf, setCsrf] = useState<string | null>(null), [initializing, setInitializing] = useState(true);
  const health = useEngineHealth(csrf);
  const sound = useBrowserSound(csrf);
  const {observe, resetStream} = sound;
  const [data, setData] = useState<Snapshot | null>(null), [tab, setTab] = useState('Overview');
  const [streamEpoch, setStreamEpoch] = useState(0);
  const delayedSince = useRef<number | null>(null), lastResync = useRef(-Infinity);
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const [selectedSymbol, setSelectedSymbol] = useState<Symbol>('SPY');
  const [connected, setConnected] = useState(false), [message, setMessage] = useState(''), [busy, setBusy] = useState(false);
  const [tick, setTick] = useState(Date.now()), [pendingIds, setPendingIds] = useState<string[]>([]);
  const [flattenBusy, setFlattenBusy] = useState(false);
  const [missingIds, setMissingIds] = useState<string[]>([]), [pendingActions, setPendingActions] = useState<string[]>([]);
  const pendingRequests = useRef(new Map<string, PendingRequest>()), inFlightActions = useRef(new Set<string>());
  const flattenInFlight = useRef(false), sessionRef = useRef(csrf);
  const flattenRequest = useRef<{session: string; id: string} | null>(null);
  sessionRef.current = csrf;
  const announce = useCallback((v: string) => setMessage(v), []);
  const [settingsWithdrawal, setSettingsWithdrawal] = useState(0);
  const finishPending = useCallback((id: string, result: Command) => {
    if ((result.kind === 'withdrawn' || result.status === 'rejected')
        && pendingRequests.current.get(id)?.kind === 'settings') setSettingsWithdrawal(n => n + 1);
    if (flattenRequest.current?.id === id) flattenRequest.current = null;
    pendingRequests.current.delete(id);
    setMissingIds(ids => ids.includes(id) ? ids.filter(value => value !== id) : ids);
    setPendingIds(ids => ids.filter(value => value !== id));
  }, []);
  useEffect(() => {
    setPendingIds([]); setMissingIds([]); setPendingActions([]); setBusy(false); setFlattenBusy(false);
    pendingRequests.current.clear(); inFlightActions.current.clear();
    flattenInFlight.current = false; flattenRequest.current = null;
  }, [csrf]);
  useEffect(() => {request('/api/session').then(r => setCsrf(r.csrf)).catch(() => {}).finally(() => setInitializing(false));}, []);
  useEffect(() => {const timer = setInterval(() => setTick(Date.now()), 2000); return () => clearInterval(timer);}, []);
  useEffect(() => {
    if (!csrf) return;
    let canceled = false, abandoned = false, streamed = false;
    let previous: Snapshot | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const bootstrapController = new AbortController();
    const recover = () => {
      if (canceled || abandoned || retry) return;
      abandoned = true; bootstrapController.abort(); resetStream(); setConnected(false); events.close();
      const delay = Math.max(1000, lastResync.current + 30000 - performance.now());
      retry = setTimeout(() => {
        if (!canceled) {lastResync.current = performance.now(); setStreamEpoch(epoch => epoch + 1);}
      }, delay);
    };
    // A complete stream initializer normally wins; avoid downloading the large history twice.
    const bootstrap = setTimeout(() => {
      if (!canceled && !streamed) request('/api/status', {signal: bootstrapController.signal}).then(r => {
        if (!canceled && !streamed) {setData(r); setReceivedAt(performance.now());}
      }).catch(e => {if (!canceled && !abandoned && e.name !== 'AbortError') announce(e.message);});
    }, 5000);
    setConnected(false);
    const events = new EventSource('/api/events?compact=1&journal_delta=1');
    events.onmessage = event => {
      if (canceled || abandoned) return;
      try { const snapshot = hydrateSnapshot(JSON.parse(event.data), previous); previous = snapshot; streamed = true; bootstrapController.abort(); setData(snapshot); setReceivedAt(performance.now()); setConnected(true); observe(snapshot); }
      catch { recover(); }
    };
    events.onerror = () => {if (!canceled) {announce('Dashboard stream interrupted; reconnecting.'); recover();}};
    events.addEventListener('expired', () => {if (!canceled) {setCsrf(null); setData(null); events.close();}});
    const initializerDeadline = setTimeout(() => {if (!streamed) recover();}, 15000);
    return () => {canceled = true; bootstrapController.abort(); clearTimeout(bootstrap); clearTimeout(initializerDeadline); clearTimeout(retry); resetStream(); events.close();};
  }, [csrf, announce, observe, resetStream, streamEpoch]);
  useEffect(() => {
    if (!csrf || pendingIds.length === 0) return;
    let canceled = false, timer: ReturnType<typeof setTimeout> | undefined, warned = false;
    let controller: AbortController | undefined;
    const started = performance.now();
    async function poll() {
      controller = new AbortController();
      const signal = controller.signal, deadline = setTimeout(() => controller?.abort(), 5000);
      let unresolved = false;
      try {
        await Promise.all(pendingIds.map(async id => {
          try {
            const result: Command = await request('/api/commands/' + id, {signal});
            if (canceled || !pendingRequests.current.has(id)) return;
            if (result.id !== id || !['queued', 'applied', 'rejected'].includes(result.status)) throw new Error('Invalid acknowledgment');
            setMissingIds(ids => ids.includes(id) ? ids.filter(value => value !== id) : ids);
            if (result.status !== 'queued') {
              finishPending(id, result);
              announce(acknowledgmentMessage(result));
            } else if (result.status === 'queued') unresolved = true;
          } catch (error) {
            if (canceled || !pendingRequests.current.has(id)) return;
            unresolved = true;
            if (error instanceof HttpError && error.status === 404) {
              setMissingIds(ids => ids.includes(id) ? ids : [...ids, id]);
            }
          }
        }));
        if (!canceled && unresolved && !warned && performance.now() - started >= 15000) {
          warned = true;
          announce('Command acknowledgment delayed. The request may still apply; Flatten & pause remains available.');
        }
      } finally {
        clearTimeout(deadline);
        if (!canceled) timer = setTimeout(poll, 2000);
      }
    }
    void poll();
    return () => {canceled = true; clearTimeout(timer); controller?.abort();};
  }, [csrf, pendingIds, announce, finishPending]);
  async function resolvePending(id: string, action: 'retry' | 'withdraw') {
    const original = pendingRequests.current.get(id);
    const operation = action + ':' + id;
    if (!original || original.session !== csrf || inFlightActions.current.has(operation)) return;
    if (action === 'retry' && (inFlightActions.current.has('withdraw:' + id) ||
      (original.kind === 'resume' && flattenRequest.current))) return;
    inFlightActions.current.add(operation); setPendingActions(actions => [...actions, operation]);
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 10000);
    try {
      // Preserve identity, payload, and settings revision even if the first request arrives late.
      const result: Command = await request(action === 'withdraw' ? '/api/commands/' + id + '/withdraw' : original.path,
        {method:action === 'withdraw' ? 'POST' : original.method,
          body:action === 'withdraw' ? undefined : original.body, signal:controller.signal}, original.session);
      if (result.id !== id || !['queued', 'applied', 'rejected'].includes(result.status)) throw new Error('Invalid acknowledgment');
      if (sessionRef.current === original.session && pendingRequests.current.has(id)) {
        setMissingIds(ids => ids.filter(value => value !== id));
        if (result.status !== 'queued') {
          finishPending(id, result); announce(acknowledgmentMessage(result));
        } else announce(action === 'withdraw'
          ? 'Request was already accepted and may still apply; waiting for engine acknowledgment.'
          : 'Original request resent — waiting for engine acknowledgment.');
      }
    } catch (error) {
      if (sessionRef.current === original.session && pendingRequests.current.has(id)) {
        announce(`${(error as Error).message}. Original request remains unconfirmed; Flatten & pause is available.`);
      }
    } finally {
      clearTimeout(timeout);
      if (sessionRef.current === original.session) {
        inFlightActions.current.delete(operation); setPendingActions(actions => actions.filter(value => value !== operation));
      }
    }
  }
  async function command(kind: string) {
    const flatten = kind === 'flatten', session = csrf;
    if (!session || (flatten ? flattenInFlight.current : busy || flattenInFlight.current || pendingIds.length > 0)) return;
    if (flatten) {flattenInFlight.current = true; setFlattenBusy(true);} else setBusy(true);
    const id = flatten ? flattenRequest.current?.id ?? requestId() : requestId();
    const wasPending = pendingIds.includes(id);
    if (flatten) flattenRequest.current = {session, id};
    const body = JSON.stringify({id, kind, ...(kind === 'recover_unknown' ? {client_id:data?.order?.client_id} : {})});
    pendingRequests.current.set(id, {session, kind, path:'/api/commands', method:'POST', body});
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      await request('/api/commands', {method: 'POST', body, signal:controller.signal}, session);
      if (sessionRef.current === session && pendingRequests.current.has(id)) {
        setPendingIds(ids => ids.includes(id) ? ids : [...ids, id]);
        setMessage(`${flatten ? 'Flatten & pause' : kind} queued — waiting for the engine.`);
      }
    } catch (e) {
      if (sessionRef.current === session && pendingRequests.current.has(id)) {
        if (!wasPending && definitiveRefusal(e)) {
          if (flattenRequest.current?.id === id) flattenRequest.current = null;
          pendingRequests.current.delete(id);
          setMessage(e.message);
        } else {
          // A lost POST response does not prove rejection; resolve the original ID.
          setPendingIds(ids => ids.includes(id) ? ids : [...ids, id]);
          setMessage(`${(e as Error).message}. Command outcome unconfirmed; checking acknowledgment.`);
        }
      }
    } finally {
      clearTimeout(timeout);
      if (sessionRef.current === session) {
        if (flatten) {flattenInFlight.current = false; setFlattenBusy(false);} else setBusy(false);
      }
    }
  }
  const healthCurrent = health != null && performance.now() - health.receivedAt <= 10000;
  const engine = healthCurrent ? health.value : null;
  // Anchor freshness to a small current server response, independent of browser clock skew.
  const snapshotAge = engine && data ? Date.parse(engine.server_time) + performance.now() - health!.receivedAt
    - Date.parse(data.server_time) : 0;
  const updatesDelayed = receivedAt == null || performance.now() - receivedAt > 10000 || snapshotAge > 10000;
  // Discard a backed-up stream instead of replaying old frames indefinitely.
  // Keep the independent health channel and all trading state outside this recovery.
  useEffect(() => {
    const now = performance.now();
    if (!csrf || !healthCurrent || !connected || !updatesDelayed) {delayedSince.current = null; return;}
    if (delayedSince.current == null) delayedSince.current = now;
    if (now - delayedSince.current >= 4000 && now - lastResync.current >= 30000) {
      lastResync.current = now;
      delayedSince.current = null;
      setStreamEpoch(epoch => epoch + 1);
    }
  }, [csrf, healthCurrent, connected, updatesDelayed, tick, streamEpoch]);
  if (initializing) return <div className="boot"><Brand/><span>Opening desk…</span></div>;
  if (!csrf) return <Login onLogin={setCsrf}/>;
  const stale = !engine || engine.engine_stale || updatesDelayed;
  const paused = engine?.paused ?? data?.paused ?? true;
  const engineLabel = !engine ? 'Engine status unknown' : engine.engine_stale ? 'Engine offline'
    : engine.paused ? 'Bot paused' : !engine.connected ? 'Waiting for data' : 'Bot running';
  const engineNote = !engine ? 'Cannot confirm engine health. Dashboard details may be out of date.'
    : engine.error || (engine.engine_stale ? 'Check the engine service. Broker exposure may still exist.'
    : engine.paused ? engine.pause_reason : !engine.connected ? 'Entries blocked while market data reconnects.'
    : updatesDelayed ? 'Engine heartbeat current. Dashboard updates are delayed; trade details may be out of date.'
    : 'Entries enabled. Monitoring exits.');
  const controls = <><button disabled={busy || flattenBusy || pendingIds.length > 0 || stale || (paused && (!engine?.reconciled || !engine.connected))} onClick={() => command(paused ? 'resume' : 'pause')}>
    {paused ? <Play size={15}/> : <Pause size={15}/>} {paused ? 'Resume bot' : 'Pause entries'}</button>
    <button className="danger" disabled={flattenBusy} onClick={() => command('flatten')}><Square size={14}/>Flatten & pause</button></>;
  return <div className="app-shell"><a className="skip-link" href="#main">Skip to content</a>
    <header className="masthead"><div className="masthead-inner">
      <Brand/>
      <nav aria-label="Main navigation">{['Overview', 'Strategy', 'Backtests', 'Experiment', 'Activity'].map(label =>
        <button key={label} aria-current={tab === label ? 'page' : undefined} onClick={() => setTab(label)}>{label}</button>
      )}</nav>
      <div className="masthead-status"><span className={`connection ${connected && !updatesDelayed ? '' : 'offline'}`}><i aria-hidden="true"/><span className="connection-text">{!connected ? 'Reconnecting' : updatesDelayed ? 'Updates delayed' : 'Desk connected'}</span></span>
        <span className="paper-label">Paper trading</span>
        <button className="sign-out" aria-label="Sign out" title="Sign out" onClick={async () => {try {await request('/api/logout', {method: 'POST'}, csrf); setCsrf(null); setData(null);} catch(e) {if (e instanceof HttpError && e.status === 401) {setCsrf(null); setData(null);} else announce((e as Error).message);}}}><LogOut size={17}/></button>
      </div>
    </div></header>
    <main id="main" className="workspace" tabIndex={-1}><div className="page-heading"><div>
      <h1>{tab === 'Overview' ? 'Trading overview' : tab === 'Strategy' ? 'Strategy settings' : tab === 'Experiment' ? 'Trailing stop experiment' : tab === 'Backtests' ? 'Backtests' : 'Engine activity'}</h1>
      <p className="session-clock"><span>{new Date(tick).toLocaleDateString('en-US', {timeZone: 'America/New_York', weekday: 'short', month: 'short', day: 'numeric', year: 'numeric'})}</span><time dateTime={new Date(tick).toISOString()}>{clock(new Date(tick).toISOString())} ET</time></p>
    </div>{tab !== 'Experiment' && <div className="bot-controls">{controls}</div>}</div>
    {message && <div className="toast" role="status"><Activity size={17}/><span>{message}</span><button className="text-button" onClick={() => setMessage('')}>Dismiss</button></div>}
    {missingIds.length > 0 && <section className="panel" aria-label="Unconfirmed requests">
      <div className="panel-head"><h2>Unconfirmed requests</h2></div>
      <p className="panel-note">These requests may still arrive. Retry repeats the original request. Withdraw blocks a late copy only if the request has not already been accepted. Flatten & pause remains available.</p>
      <div className="journal-pagination">{missingIds.map(id => {
        const original = pendingRequests.current.get(id);
        if (!original) return null;
        return <div key={id}><button type="button" disabled={pendingActions.includes('retry:' + id) || pendingActions.includes('withdraw:' + id) || (original.kind === 'resume' && !!flattenRequest.current)}
          onClick={() => void resolvePending(id, 'retry')}>Retry {original.kind} request</button>
          <button type="button" disabled={pendingActions.includes('withdraw:' + id)} onClick={() => void resolvePending(id, 'withdraw')}>Withdraw {original.kind} request</button></div>;
      })}</div>
    </section>}
    {!data ? <section className="panel empty-state"><RefreshCw size={24}/><p>Loading engine state…</p></section> : tab === 'Experiment' ? <ShadowExperiment data={data.shadow_experiment} connected={connected && !updatesDelayed}/> : <>
      <div className={`status-strip ${engine?.error || stale || !engine?.connected ? 'attention' : ''}`}><div><span className={`status-dot ${paused || stale || !engine?.connected ? 'idle' : ''}`}/><strong>{engineLabel}</strong><span className="status-description">{engineNote}</span></div><span className="small mono">{data.settings.enabled_symbols.join(' / ')} · 0DTE</span></div>
      {data.feed_quality !== 'real' && <div className="feed-notice"><CircleHelp size={15}/><span>{data.feed_quality === 'unconfigured' ? 'Market data is not configured.' : 'Development feed · Indicative or limited coverage. Paper results cannot validate scalping performance.'}</span></div>}
      {data.order?.status === 'unknown' && data.order.client_id && <section className="panel"><h2>Unresolved broker order</h2><p>Recovery checks broker orders and exposure before clearing a missing intent. Entries stay paused; this does not cancel a broker order.</p><button disabled={busy || pendingIds.length > 0} onClick={() => void command('recover_unknown')}>Check and recover unknown order</button></section>}
      {data.backup_feed_status === 'degraded' && <div className="feed-notice" role="status">Backup option quotes unavailable: {data.backup_feed_error || 'Check backup-feed access.'} Existing positions remain managed.</div>}
      {tab === 'Overview' && !stale && connected && data.alert_status?.status === 'degraded' && <div className="feed-notice"><span>Webhook delivery is degraded.</span><button className="text-button" onClick={() => setTab('Activity')}>View delivery status</button></div>}
      {tab === 'Overview' ? (() => {
        const symbol = data.settings.enabled_symbols.includes(selectedSymbol) ? selectedSymbol : data.settings.symbol;
        const market = data.markets[symbol];
        return <>
          <nav className="market-tabs" aria-label="Market charts">{data.settings.enabled_symbols.map(ticker =>
            <button key={ticker} aria-pressed={ticker === symbol} onClick={() => setSelectedSymbol(ticker)}>{ticker}
              <span className={data.markets[ticker].market_bar_stale ? 'warning' : ''}>{data.markets[ticker].market_bar_stale ? 'Waiting' : '1 min'}</span>
            </button>
          )}</nav>
          {market.market_error && <p className="market-error">{symbol} · {market.market_error}</p>}
          <Overview data={{...data, ...market, settings: {...data.settings, symbol}}}/>
        </>;
      })() : tab === 'Strategy' ? <Strategy data={data} withdrawal={settingsWithdrawal} busy={busy || flattenBusy || pendingIds.length > 0} save={async settings => {
        const session = csrf;
        setBusy(true); const id = requestId();
        const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 10000);
        const body = JSON.stringify({id, expected_version: data.settings_revision, settings});
        pendingRequests.current.set(id, {session, kind:'settings', path:'/api/settings', method:'PUT', body});
        try {await request('/api/settings', {method: 'PUT', body, signal:controller.signal}, session); if (sessionRef.current === session) {setPendingIds(ids => [...ids, id]); announce('Settings queued — waiting for engine validation.');}}
        catch(e) {if (sessionRef.current === session) {
          if (definitiveRefusal(e)) {pendingRequests.current.delete(id); announce(e.message);}
          else {setPendingIds(ids => [...ids, id]); announce(`${(e as Error).message}. Command outcome unconfirmed; checking acknowledgment.`);}
        } throw e;}
        finally {clearTimeout(timeout); if (sessionRef.current === session) setBusy(false);}
      }}/> : tab === 'Backtests' ? <Backtests data={data} csrf={csrf} announce={announce}/> : <ActivityLog data={data} stale={stale || !connected || data.engine_stale} sound={sound}/>}
    </>}
    </main></div>;
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
