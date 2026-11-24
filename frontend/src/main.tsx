import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Activity, ArrowDownLeft, ArrowUpRight, Check, CircleHelp, Clock3,
  LogOut, Pause, Play, RefreshCw, Square } from 'lucide-react';
import type { Report, Settings, Snapshot, Symbol } from './types';
import './style.css';
import { MarketChart } from './PriceChart';
import { AlertPanel, useBrowserSound } from './Alerts';
import { EntryActivity, ReplayEvaluations } from './EntryActivity';
import { ShadowExperiment } from './ShadowExperiment';
import './secondary.css';
import { hydrateSnapshot } from './stream';
import { useEngineHealth } from './useEngineHealth';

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
  const count = data.trades.length;
  return <section className="panel trade-journal" aria-labelledby="journal-heading">
    <div className="panel-head">
      <h2 id="journal-heading">Trade journal</h2>
      {count > 0 && <span className="section-meta">{count} closed {count === 1 ? 'trade' : 'trades'}</span>}
    </div>
    {count ? <div className="table-scroll"><table aria-labelledby="journal-heading">
      <thead><tr><th scope="col">Contract / closed</th><th scope="col">Entry</th><th scope="col">Exit</th><th scope="col">Net P&L</th><th scope="col">Close reason</th></tr></thead>
      <tbody>{data.trades.map(({payload: trade}) => <tr key={trade.id}>
        <td className="journal-contract"><strong>{trade.symbol}</strong><time className="table-sub" dateTime={trade.exit_time}>{journalTime(trade.exit_time)}</time></td>
        <td className="journal-number"><span className="mobile-column" aria-hidden="true">Entry</span>{dollars(trade.entry_price)}</td>
        <td className="journal-number"><span className="mobile-column" aria-hidden="true">Exit</span>{dollars(trade.exit_price)}</td>
        <td className="journal-number journal-pnl"><span className="mobile-column" aria-hidden="true">Net P&L</span>
          <strong className={trade.pnl < 0 ? 'negative' : trade.pnl > 0 ? 'positive' : undefined}>{trade.pnl > 0 ? '+' : ''}{dollars(trade.pnl)}</strong>
        </td>
        <td className="journal-reason"><span className="mobile-column" aria-hidden="true">Close reason</span>{trade.reason}{trade.exit_quote && <span className="table-sub">Exit data: {trade.exit_quote.source || 'Source not recorded'} · {trade.exit_quote.quality}</span>}</td>
      </tr>)}</tbody>
    </table></div> : <div className="record-empty"><strong>No closed trades yet</strong><p>Trades appear here after the broker confirms the exit fill.</p></div>}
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
  function number(key: keyof Settings, label: string, min: number, max: number, step = 1, suffix = '', optional = false) {
    return <label className="field" key={key} htmlFor={key}>{label}<div className="input-unit"><input id={key} type="number" min={min} max={max} step={step} required={!optional}
      placeholder={optional ? 'Off' : undefined} value={String(draft[key] ?? '')}
      onChange={e => field(key, e.target.value !== '' ? Number(e.target.value) : optional ? null : '')}/><span>{suffix}</span></div></label>;
  }
  const stale = dirty && data.settings_revision !== version;
  return <form className="strategy-form" onSubmit={async e => {e.preventDefault(); try {await save(draft); setDirty(false);} catch { /* The parent announces server errors; keep edits. */ }}}>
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
      </fieldset><div className="panel-note">One shared budget, daily loss limit, and open position across all enabled markets.</div>
    </section>
    <section className="panel"><div className="panel-head"><h2>Entry trigger</h2><span className="section-meta">Active config v{data.config_version}</span></div>
      <fieldset className="preset-grid"><legend className="sr-only">Entry preset</legend>{presets.map(p => <label key={p.id} className={`preset ${draft.entry_preset === p.id ? 'selected' : ''}`}>
        <input type="radio" name="entry_preset" value={p.id} checked={draft.entry_preset === p.id} onChange={() => field('entry_preset', p.id)}/>
        <strong>{p.title}</strong><span>{p.text}</span></label>)}</fieldset>
      <div className="alignment-setting"><label className="check-field"><input type="checkbox" aria-describedby="alignment-hint" checked={draft.require_alignment} onChange={e => field('require_alignment', e.target.checked)}/>Require aligned trend, VWAP, and EMAs</label><p id="alignment-hint">Calls require a rising trend, bullish VWAP and EMAs, and intact bullish pivots. Puts require the reverse.</p></div>
      <div className="alignment-setting"><label className="check-field"><input type="checkbox" aria-describedby="session-pivot-hint" checked={draft.require_session_pivots} onChange={e => field('require_session_pivots', e.target.checked)}/>Require current-session pivots</label><p id="session-pivot-hint">Entries wait for two confirmed pivot highs and two confirmed lows whose full confirmation windows fall in this session. This filter can run independently of trend alignment.</p></div>
    </section><div className="settings-grid"><section className="panel"><div className="panel-head"><h2>Position & daily risk</h2></div><div className="fields">
      {number('max_premium', 'Maximum position premium', 1, 200, .01, '$')}{number('daily_loss_limit', 'Daily loss trigger', 1, 200, .01, '$')}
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
      <div className="save-actions"><button type="button" disabled={!dirty || busy} onClick={() => {setDirty(false); setDraft({...data.pending_settings || data.settings}); setVersion(data.settings_revision);}}>Reset edits</button><button className="primary" disabled={!dirty || busy || stale}>{busy ? 'Sending…' : 'Save settings'}<Check size={16}/></button></div></div>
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
  const [tick, setTick] = useState(Date.now()), [pendingId, setPendingId] = useState<string | null>(null);
  const announce = useCallback((v: string) => setMessage(v), []);
  useEffect(() => {request('/api/session').then(r => setCsrf(r.csrf)).catch(() => {}).finally(() => setInitializing(false));}, []);
  useEffect(() => {const timer = setInterval(() => setTick(Date.now()), 2000); return () => clearInterval(timer);}, []);
  useEffect(() => {
    if (!csrf) return;
    let canceled = false, streamed = false;
    let previous: Snapshot | null = null;
    // A complete stream initializer normally wins; avoid downloading the large history twice.
    const bootstrap = setTimeout(() => {
      if (!canceled && !streamed) request('/api/status').then(r => {
        if (!canceled && !streamed) {setData(r); setReceivedAt(performance.now());}
      }).catch(e => announce(e.message));
    }, 5000);
    setConnected(false);
    const events = new EventSource('/api/events?compact=1&journal_delta=1');
    events.onmessage = event => {
      if (canceled) return;
      try { const snapshot = hydrateSnapshot(JSON.parse(event.data), previous); previous = snapshot; streamed = true; setData(snapshot); setReceivedAt(performance.now()); setConnected(true); observe(snapshot); }
      catch { resetStream(); setConnected(false); }
    };
    events.onerror = () => { resetStream(); setConnected(false); };
    events.addEventListener('expired', () => {setCsrf(null); setData(null); events.close();});
    return () => {canceled = true; clearTimeout(bootstrap); resetStream(); events.close();};
  }, [csrf, announce, observe, resetStream, streamEpoch]);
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
  const controls = <><button disabled={busy || pendingId != null || stale || (paused && (!engine?.reconciled || !engine.connected))} onClick={() => command(paused ? 'resume' : 'pause')}>
    {paused ? <Play size={15}/> : <Pause size={15}/>} {paused ? 'Resume bot' : 'Pause entries'}</button>
    <button className="danger" disabled={busy || pendingId != null} onClick={() => command('flatten')}><Square size={14}/>Flatten & pause</button></>;
  return <div className="app-shell"><a className="skip-link" href="#main">Skip to content</a>
    <header className="masthead"><div className="masthead-inner">
      <Brand/>
      <nav aria-label="Main navigation">{['Overview', 'Strategy', 'Backtests', 'Experiment', 'Activity'].map(label =>
        <button key={label} aria-current={tab === label ? 'page' : undefined} onClick={() => setTab(label)}>{label}</button>
      )}</nav>
      <div className="masthead-status"><span className={`connection ${connected && !updatesDelayed ? '' : 'offline'}`}><i aria-hidden="true"/><span className="connection-text">{!connected ? 'Reconnecting' : updatesDelayed ? 'Updates delayed' : 'Desk connected'}</span></span>
        <span className="paper-label">Paper trading</span>
        <button className="sign-out" aria-label="Sign out" title="Sign out" onClick={async () => {try {await request('/api/logout', {method: 'POST'}, csrf); setCsrf(null); setData(null);} catch(e) {announce((e as Error).message);}}}><LogOut size={17}/></button>
      </div>
    </div></header>
    <main id="main" className="workspace" tabIndex={-1}><div className="page-heading"><div>
      <h1>{tab === 'Overview' ? 'Trading overview' : tab === 'Strategy' ? 'Strategy settings' : tab === 'Experiment' ? 'Trailing stop experiment' : tab === 'Backtests' ? 'Backtests' : 'Engine activity'}</h1>
      <p className="session-clock"><span>{new Date(tick).toLocaleDateString('en-US', {timeZone: 'America/New_York', weekday: 'short', month: 'short', day: 'numeric', year: 'numeric'})}</span><time dateTime={new Date(tick).toISOString()}>{clock(new Date(tick).toISOString())} ET</time></p>
    </div>{tab !== 'Experiment' && <div className="bot-controls">{controls}</div>}</div>
    {message && <div className="toast" role="status"><Activity size={17}/><span>{message}</span><button className="text-button" onClick={() => setMessage('')}>Dismiss</button></div>}
    {!data ? <section className="panel empty-state"><RefreshCw size={24}/><p>Loading engine state…</p></section> : tab === 'Experiment' ? <ShadowExperiment data={data.shadow_experiment} connected={connected}/> : <>
      <div className={`status-strip ${engine?.error || stale || !engine?.connected ? 'attention' : ''}`}><div><span className={`status-dot ${paused || stale || !engine?.connected ? 'idle' : ''}`}/><strong>{engineLabel}</strong><span className="status-description">{engineNote}</span></div><span className="small mono">{data.settings.enabled_symbols.join(' / ')} · 0DTE</span></div>
      {data.feed_quality !== 'real' && <div className="feed-notice"><CircleHelp size={15}/><span>{data.feed_quality === 'unconfigured' ? 'Market data is not configured.' : 'Development feed · Indicative or limited coverage. Paper results cannot validate scalping performance.'}</span></div>}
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
      })() : tab === 'Strategy' ? <Strategy data={data} busy={busy || pendingId != null} save={async settings => {
        setBusy(true); const id = requestId(); try {await request('/api/settings', {method: 'PUT', body: JSON.stringify({id, expected_version: data.settings_revision, settings})}, csrf); setPendingId(id); announce('Settings queued — waiting for engine validation.');} catch(e) {announce((e as Error).message); throw e;} finally {setBusy(false);}
      }}/> : tab === 'Backtests' ? <Backtests data={data} csrf={csrf} announce={announce}/> : <ActivityLog data={data} stale={stale || !connected || data.engine_stale} sound={sound}/>}
    </>}
    </main></div>;
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
