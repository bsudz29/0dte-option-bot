import type { ShadowMetrics, ShadowPair, ShadowProtocol, ShadowSession, ShadowSnapshot } from './types';
import './shadow-experiment.css';

const dollars = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'});
const meanDollars = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 4});
const et = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
  second: '2-digit', timeZoneName: 'short',
});
const day = new Intl.DateTimeFormat('en-US', {timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric'});
const sessionDay = (value: string) => day.format(new Date(value + 'T12:00:00Z'));
const phaseNames = {initial: 'Initial', heldout: 'Held-out'};
const sessionStates = {scheduled: 'Scheduled', active: 'Collecting', valid: 'Valid pair', incomplete: 'Incomplete'};
const statusLabels: Record<string, string> = {
  disabled: 'Disabled', waiting: 'Waiting', collecting: 'Collecting', incomplete: 'Incomplete coverage',
  completed: 'Completed', stale: 'Updates stale', error: 'Status unavailable',
};
const statusNotes: Record<string, string> = {
  disabled: 'No trailing stop study is registered.',
  waiting: 'Waiting for the next scheduled session.',
  collecting: 'Both simulations use the same recorded market observations.',
  incomplete: 'Check the session coverage below. Only complete pairs contribute to results.',
  completed: 'All scheduled sessions have closed.',
  stale: 'The recorder’s current state is unknown. Results show the last available snapshot.',
  error: 'The current study status could not be read.',
};

type Metric = [keyof ShadowMetrics, string, (value: number) => string];
const metrics: Metric[] = [
  ['net_pnl', 'Net P&L', value => dollars.format(value)],
  ['max_drawdown', 'Max drawdown', value => dollars.format(value)],
  ['trades', 'Closed trades', String],
  ['win_rate', 'Win rate', value => value.toFixed(1) + '%'],
  ['payoff_ratio', 'Payoff ratio', value => value.toFixed(2) + '×'],
  ['average_hold_seconds', 'Average hold', value => {
    const seconds = Math.round(value);
    return seconds < 60 ? seconds + ' sec' : Math.floor(seconds / 60) + 'm ' + seconds % 60 + 's';
  }],
  ['average_peak_giveback', 'Average peak giveback per contract', value => dollars.format(value)],
  ['skipped_opportunities', 'Distinct signals skipped while occupied', String],
  ['busy_qualifying_bars', 'Qualifying bars while occupied', String],
];

function Comparison({pair, name}: {pair?: ShadowPair; name: string}) {
  return <table className="study-comparison" aria-label={name}><thead><tr>
    <th scope="col">Metric</th><th scope="col">5% <small>Baseline</small></th><th scope="col">8% <small>Candidate</small></th>
  </tr></thead><tbody>{metrics.map(([key, label, format]) =>
    <tr key={key}><th scope="row">{label}</th>{(['5', '8'] as const).map(trail => {
      const value = pair?.[trail]?.[key];
      return <td key={trail} className={key === 'net_pnl' && value != null ? value > 0 ? 'positive' : value < 0 ? 'negative' : undefined : undefined}>
        {value == null ? <span aria-label="Unavailable">—</span> : format(value)}
      </td>;
    })}</tr>)}</tbody></table>;
}

function FrozenRules({protocol}: {protocol: ShadowProtocol}) {
  const s = protocol.baseline;
  const optionalPct = (value: number | null) => value == null ? 'Off' : value + '%';
  const rows: [string, string][] = [
    ['Markets', s.enabled_symbols.join(' / ')], ['Daily starting cash per variant', dollars.format(protocol.starting_equity)],
    ['Simulated order latency', protocol.latency_ms + ' ms'], ['Simulated slippage per share', dollars.format(protocol.slippage)],
    ['Entry rule', s.entry_preset.replaceAll('_', ' ')], ['Entry window (ET)', s.entry_start + ' – ' + s.entry_end],
    ['Flatten time (ET)', s.flatten_time], ['Premium cap', dollars.format(s.max_premium)],
    ['Daily loss limit', dollars.format(s.daily_loss_limit)], ['Initial stop', s.initial_stop_pct + '%'],
    ['Trailing activation', s.trailing_activation_pct + '%'], ['Break-even activation', optionalPct(s.break_even_activation_pct)],
    ['Take-profit target', optionalPct(s.take_profit_pct)], ['Maximum hold', s.max_hold_minutes + ' min'],
    ['Alignment required', s.require_alignment ? 'Yes' : 'No'], ['Current-session pivots required', s.require_session_pivots ? 'Yes' : 'No'],
    ['Extended-hours bars', s.extended_hours ? 'On' : 'Off'], ['Trend lookback', s.lookback + ' bars'],
    ['Momentum lookback', s.momentum_bars + ' bars'], ['Maximum strike distance', s.max_strike_distance_pct + '%'],
    ['Maximum spread per share', dollars.format(s.max_spread_absolute)], ['Maximum spread vs. midpoint', s.max_spread_pct + '%'],
    ['Maximum quote age', s.quote_max_age_seconds + ' sec'], ['Fee per contract per side', dollars.format(s.estimated_fee_per_side)],
    ['Exit limit buffer per share', dollars.format(s.exit_buffer_cents)], ['Cooldown', s.cooldown_minutes + ' min'],
    ['Daily entry limit', s.max_entries_per_day == null ? 'Unlimited' : String(s.max_entries_per_day)],
    ['Recorded', et.format(new Date(protocol.created_at))],
  ];
  return <details className="panel study-rules"><summary>Frozen rules</summary>
    <p>Both variants use the same settings and fill model. Trail distance is 5% for the baseline and 8% for the candidate.</p>
    <dl>{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
  </details>;
}

function Session({row}: {row: ShadowSession}) {
  const date = sessionDay(row.date);
  return <details className="study-session"><summary><span>{date}</span>
    <span className={'study-state state-' + row.status}>{sessionStates[row.status]}</span></summary>
    {row.status !== 'scheduled' && <p>Recorded simulation trades · 5%: {row.variants['5']?.trades ?? 0} · 8%: {row.variants['8']?.trades ?? 0}</p>}
    {row.coverage && row.status !== 'scheduled' && <dl className="study-coverage" aria-label={'Candle coverage for ' + date}>
      {Object.entries(row.coverage.timely_candles).map(([symbol, count]) => <div key={symbol}><dt>{symbol} timely decision candles</dt><dd>{count} / {row.coverage!.expected_per_symbol}</dd></div>)}
    </dl>}
    {row.reasons.length > 0 && <ul className="study-reasons">{row.reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>}
    {row.status === 'valid'
      ? <Comparison pair={row.variants} name={'Paired results for ' + date}/>
      : <p>{row.status === 'incomplete' ? 'P&L withheld for both trails because session coverage is incomplete.'
        : row.status === 'active' ? 'Results are pending the session coverage check.' : 'Results will appear after this session closes.'}</p>}
  </details>;
}

function Heldout({value, finished}: {value: ShadowSnapshot['heldout']; finished: boolean}) {
  const complete = value && value.valid_pairs === value.required_pairs;
  const required = value?.required_pairs ?? 10;
  const coverage = finished ? (value?.valid_pairs ?? 0) + ' of ' + required + ' held-out pairs met coverage. The schedule has ended.'
    : 'Requires ' + required + ' valid held-out pairs.';
  return <section className="panel study-heldout" aria-labelledby="heldout-title"><h2 id="heldout-title">Held-out comparison</h2>
    <p>Mean daily net P&L difference, 8% minus 5%</p>
    <strong>{complete && value.mean_paired_net_pnl != null ? meanDollars.format(value.mean_paired_net_pnl) : finished ? 'Withheld' : 'Pending'}</strong>
    <p>{complete && value.no_worse_max_drawdown != null ? 'Candidate max drawdown ' + (value.no_worse_max_drawdown ? 'was equal or smaller.' : 'was larger.')
      : coverage}</p>
  </section>;
}

export function ShadowExperiment({data, connected}: {data?: ShadowSnapshot; connected: boolean}) {
  const protocol = data?.protocol;
  const amendment = data?.implementation_amendment;
  const amendments = [];
  for (let item = amendment; item && amendments.length < 8; item = item.prior_amendment) amendments.push(item);
  const timing = amendments.find(item => item.kind === 'minute_ranking_timing');
  const recovery = amendments.find(item => item.kind === 'feed_capture_recovery');
  const quotePolicy = amendments.find(item => item.kind === 'exit_quote_quality');
  const recorderCurrent = data?.capture_healthy === true && !data.stale && connected && !data.replaying;
  const status = !data ? 'error' : !data.enabled ? 'disabled'
    : data.status === 'completed' || data.status === 'error' ? data.status
    : data.stale || !connected ? 'stale' : data.status;
  const byDate = new Map(data?.sessions?.map(row => [row.date, row]));
  if (data?.current_session) byDate.set(data.current_session.date, data.current_session);
  const sessions: ShadowSession[] = (protocol?.session_dates ?? []).map((date, index) =>
    byDate.get(date) ?? {date, phase: index < 10 ? 'initial' : 'heldout', status: 'scheduled', reasons: [], variants: {}});
  const closed = data?.sessions_closed ?? sessions.filter(s => s.status === 'valid' || s.status === 'incomplete').length;
  const valid = data?.valid_pairs ?? sessions.filter(s => s.status === 'valid').length;
  const gaps = sessions.filter(s => s.reasons.length > 0);
  return <div className="shadow-study">
    <section className="study-intro" aria-label="Experiment status">
      <div><strong className={'study-state state-' + status}>{statusLabels[status] ?? 'Status unavailable'}</strong>
        <p>{statusNotes[status] ?? statusNotes.error}</p></div>
      {data?.heartbeat && <p>Study update <time dateTime={data.heartbeat}>{et.format(new Date(data.heartbeat))}</time></p>}
    </section>
    {data?.enabled && <section className="panel study-recorder" aria-label="Daily recording status">
      <header className="panel-head"><h2>Daily recording</h2><strong className={'study-state state-' + (recorderCurrent ? 'valid' : 'incomplete')}>
        {recorderCurrent ? 'Recorder current' : data.replaying ? 'Catching up' : 'Recorder unavailable'}</strong></header>
      <p>Recorder health is separate from session eligibility. Logged days with gaps remain visible; their comparison P&L stays withheld.</p>
      {data.observed_at && <p>Captured through <time dateTime={data.observed_at}>{et.format(new Date(data.observed_at))}</time></p>}
      {data.capture && <p>Queue {data.capture.queued} · Dropped {data.capture.dropped} · Write failures {data.capture.failed}</p>}
    </section>}
    {quotePolicy && <p className="panel-note" role="note">Exit quote policy amended {et.format(new Date(quotePolicy.effective_at!))}.
      {' '}Real quotes are deferred until their source time; indicative fallback quotes cannot drive exits.
      {' '}The changed session remains excluded; earlier logs and scheduled dates are preserved.</p>}
    {timing && <p className="panel-note" role="note">
      Entry timing amended {et.format(new Date(timing.effective_at!))}.
      {' '}Ranking now waits up to {timing.ranking_window_seconds_after} seconds.
      {' '}The session containing the change is excluded from paired results; risk settings and scheduled dates are unchanged.
    </p>}
    {recovery && <p className="panel-note" role="note">
      Feed and recording recovery amended {et.format(new Date(recovery.effective_at!))}.
      {' '}Trading settings and scheduled dates are unchanged. Earlier incomplete sessions remain excluded.
    </p>}
    {protocol && <>
      <section className="panel study-progress" aria-labelledby="study-progress-title"><header className="panel-head">
        <div><h2 id="study-progress-title">Independent paired sessions</h2>
          <p>Both trails start each date flat with {dollars.format(protocol.starting_equity)} in simulated cash. Actual paper fills appear in Overview.</p></div>
      </header><div className="study-progress-body"><div className="study-progress-total">
        <strong>{closed} / {sessions.length}</strong><span>sessions closed</span><span>{valid} valid {valid === 1 ? 'pair' : 'pairs'}</span>
      </div><div className="study-phases">{(['initial', 'heldout'] as const).map(phase => {
        const rows = sessions.filter(row => row.phase === phase);
        return <div key={phase}><h3>{phaseNames[phase]}</h3>
          <div className="study-segments" aria-hidden="true">{rows.map(row => <i key={row.date} className={'state-' + row.status}/>)}</div>
          <p>{rows.filter(row => row.status === 'valid').length} of {rows.length} valid</p>
        </div>;
      })}</div></div>
      {data?.current_session?.status === 'active' && <p className="panel-note">Latest active session · {sessionDay(data.current_session.date)} · {phaseNames[data.current_session.phase]} phase</p>}
      {gaps.length > 0 && <details className="study-gaps"><summary>Coverage notes ({gaps.length} {gaps.length === 1 ? 'session' : 'sessions'})</summary>
        <ul>{gaps.map(row => <li key={row.date}><strong>{sessionDay(row.date)}</strong> · {row.reasons.join(' · ')}</li>)}</ul></details>}
      </section>
      <div className="study-grid"><section className="panel study-results" aria-labelledby="study-results-title">
        <header className="panel-head"><div><h2 id="study-results-title">Simulated results</h2><p>Combined across valid, closed pairs in both phases.</p></div></header>
        {valid > 0 ? <Comparison pair={data?.variants} name="Cumulative simulated results"/> : <p className="study-empty">P&L withheld until the first valid pair closes.</p>}
      </section><div className="study-sidebar"><Heldout value={data?.heldout} finished={closed === sessions.length}/><FrozenRules protocol={protocol}/></div></div>
      <section className="panel study-sessions" aria-labelledby="study-session-title"><header className="panel-head"><h2 id="study-session-title">Session results</h2></header>
        <div className="study-session-groups">{(['initial', 'heldout'] as const).map(phase => <div key={phase}>
          <h3>{phaseNames[phase]}</h3>{sessions.filter(s => s.phase === phase).map(s => <Session key={s.date} row={s}/>)}</div>)}</div>
      </section>
    </>}
  </div>;
}
