import { useState } from 'react';
import type { ActivityEvent, ContractEvaluation, ContractSample, DecisionPayload, EvaluationTotals, Snapshot } from './types';
import './entry-activity.css';

const stages: Record<string, string> = {
  discovery: 'Contract discovery', quote_fetch: 'Quote request', entry_gate: 'Entry checks',
  contract_selection: 'Contract selection', ranking: 'Market ranking', broker_gate: 'Broker checks',
  submission: 'Order submission',
};
const outcomes: Record<string, string> = {
  blocked: 'Blocked', selected: 'Selected', submitted: 'Submitted', rejected: 'No qualifying contract',
  unavailable: 'Unavailable',
};
const reasons: Record<string, string> = {
  missing_quote: 'Missing quote', stale_quote: 'Stale quote', future_quote: 'Future-dated quote',
  crossed_quote: 'Crossed market', zero_bid: 'Zero bid', zero_bid_size: 'No bid size',
  zero_ask_size: 'No ask size', spread_absolute: 'Dollar spread above limit',
  spread_pct: 'Percentage spread above limit', premium_cap: 'Premium above cap',
  cash_exhausted: 'Premium and fees above available cash', loss_budget: 'Planned loss above remaining budget',
  not_tradable: 'Contract unavailable for trading', multiplier: 'Nonstandard multiplier',
  underlying: 'Different underlying', kind: 'Wrong option type', expiration: 'Different expiration',
  future_known: 'Contract first known later', strike_distance: 'Strike outside search range',
  duplicate_record: 'Repeated contract record',
};
const title = (map: Record<string, string>, key: string) => Object.hasOwn(map,key) ? map[key] : key.replaceAll('_', ' ');
const usd = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 4});
const decimal = new Intl.NumberFormat('en-US', {maximumFractionDigits: 3});
const time = new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', month:'short', day:'numeric',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'});
const money = (v: number | null) => v == null ? '—' : usd.format(v);
const num = (v: number | null, unit = '') => v == null ? '—' : decimal.format(v) + unit;
const stamp = (s: string) => Number.isFinite(Date.parse(s)) ? time.format(new Date(s)) + ' ET' : '—';

function headline(s: ContractEvaluation) {
  if (!s.universe_count) return 'No contracts returned for evaluation.';
  if (!s.eligible_count) return `All ${s.universe_count} contracts were excluded by contract filters.`;
  if (!s.fresh_executable_count) return `No fresh executable quotes for ${s.eligible_count} eligible ${s.eligible_count === 1 ? 'contract' : 'contracts'}.`;
  const result = `${s.accepted_count} of ${s.eligible_count} eligible contracts passed`;
  if (s.selected_symbol) return result + ' · ' + s.selected_symbol;
  const leading = Object.entries(s.rejection_counts).sort(([,a],[,b]) => b-a)[0];
  return leading ? result + ' · ' + title(reasons,leading[0]) + ' (' + leading[1] + ')' : result;
}

function Counts({values}: {values: Record<string, number>}) {
  return <dl className="eval-rules">{Object.entries(values).sort(([,a],[,b]) => b-a).map(([key,count]) =>
    <div key={key}><dt>{title(reasons, key)}</dt><dd>{count}</dd></div>)}</dl>;
}

function QuoteComparison({heading, sample, premiumFirst}: {
  heading: string; sample: ContractSample | null; premiumFirst?: boolean;
}) {
  return <div><h4>{heading}</h4>{sample ? <>
    <strong>{premiumFirst ? money(sample.premium) + ' per contract' : money(sample.spread_absolute) + ' per share'}</strong>
    <code>{sample.symbol}</code>
    <span>{premiumFirst ? `Spread ${money(sample.spread_absolute)} per share` : `Contract premium ${money(sample.premium)}`}
      {' · '}{num(sample.spread_pct, '%')} of midpoint</span>
    {sample.rejection_reasons.length > 0 && <span>{sample.rejection_reasons.map(key => title(reasons,key)).join(' · ')}</span>}
  </> : <span>{premiumFirst ? 'No fresh executable quote.' : 'No fresh executable quote within both limits.'}</span>}</div>;
}

function EvaluationDetail({summary: s}: {summary: ContractEvaluation}) {
  const t = s.thresholds;
  return <><dl className="eval-counts">{([
    ['Scanned',s.universe_count], ['Passed contract filters',s.eligible_count],
    ['Fresh executable quotes',s.fresh_executable_count], ['Passed all checks',s.accepted_count],
    ['Rejected after contract filters',s.rejected_count],
  ] as const).map(([label,count]) => <div key={label}><dt>{label}</dt><dd>{count}</dd></div>)}</dl>
    {s.selected_symbol && <p>Selected contract <code>{s.selected_symbol}</code></p>}
    <div className="eval-columns">
      {Object.keys(s.metadata_exclusion_counts).length > 0 && <section><h4>Contract filter exclusions</h4>
        <Counts values={s.metadata_exclusion_counts}/></section>}
      {Object.keys(s.rejection_counts).length > 0 && <section><h4>Quote and risk checks</h4>
        <Counts values={s.rejection_counts}/><p className="record-hint">One contract can fail several checks.</p></section>}
    </div>
    <div className="eval-comparison"><QuoteComparison heading="Lowest fresh executable premium" sample={s.cheapest_executable} premiumFirst/>
      <QuoteComparison heading="Tightest spread within premium and cash limits" sample={s.tightest_spread_within_budget}/></div>
    {s.examples.length > 0 && <section><h4>Nearest eligible contracts</h4><ul className="eval-examples">{s.examples.slice(0,3).map((ex,i) =>
      <li key={ex.symbol+'-'+i}><code>{ex.symbol}</code> · Strike {money(ex.strike)}
        <span>Bid {money(ex.bid)} × {num(ex.bid_size)} · Ask {money(ex.ask)} × {num(ex.ask_size)} · Quote age {num(ex.quote_age_seconds,' s')}</span>
        <span>Contract premium {money(ex.premium)} · Spread {money(ex.spread_absolute)} ({num(ex.spread_pct,'%')}) · Planned loss {money(ex.planned_loss)}</span>
        <span>{ex.rejection_reasons.length ? ex.rejection_reasons.map(key => title(reasons,key)).join(' · ') : 'Passed all checks'}</span></li>)}</ul></section>}
    <section className="eval-thresholds"><h4>Limits at evaluation</h4>
      <p>Underlying {money(s.spot)} · Strike range ±{num(t.max_strike_distance_pct,'%')} · Quote age up to {num(t.quote_max_age_seconds,' s')}</p>
      <p>Premium cap {money(t.max_premium)} per contract · Available cash {money(t.available_cash)} · Fee per side {money(t.estimated_fee_per_side)}</p>
      <p>Spread up to {money(t.max_spread_absolute)} per share and {num(t.max_spread_pct,'%')} of midpoint</p>
      <p>Remaining loss budget {money(t.remaining_loss_budget)} · Initial stop {num(t.initial_stop_pct,'%')} · Sell buffer {money(t.exit_buffer_cents)} per share</p>
    </section></>;
}

type EntryEvent = ActivityEvent & {payload: DecisionPayload};
function isEntry(event: ActivityEvent): event is EntryEvent {
  const p = event.payload as Partial<DecisionPayload> | null;
  return (event.kind === 'entry_decision' || event.kind === 'contract_evaluation') && !!p
    && typeof p.stage === 'string' && typeof p.outcome === 'string' && typeof p.symbol === 'string';
}
const filterKey = 'intraday.activity.filters';
const defaults = {market:'', stage:'', outcome:''};
function savedFilters(): typeof defaults {
  try {
    const v = JSON.parse(sessionStorage.getItem(filterKey) || '{}');
    return {market: ['SPY','QQQ','IWM'].includes(v.market) ? v.market : '',
      stage: Object.hasOwn(stages,v.stage) ? v.stage : '', outcome: Object.hasOwn(outcomes,v.outcome) ? v.outcome : ''};
  } catch { return defaults; }
}

export function EntryActivity({data}: {data: Snapshot}) {
  const [filters, setFilters] = useState(savedFilters);
  const [limit, setLimit] = useState(12), [expanded, setExpanded] = useState<number | null>(null);
  const records = (data.activity_events ?? []).slice(0,100).filter(isEntry);
  const matches = records.filter(({payload:p}) => (!filters.market || filters.market === p.symbol)
    && (!filters.stage || filters.stage === p.stage) && (!filters.outcome || filters.outcome === p.outcome));
  function filter(key: keyof typeof defaults, value: string) {
    const next = {...filters, [key]:value};
    setFilters(next); setLimit(12);
    try { sessionStorage.setItem(filterKey, JSON.stringify(next)); } catch { /* Filtering works without storage. */ }
  }
  const health = data.entry_diagnostics_health;
  return <><section className="panel entry-log" aria-labelledby="entry-log-title">
    <header className="panel-head"><h2 id="entry-log-title">Entry decisions</h2>
      <span className="section-meta">{matches.length} {matches.length === 1 ? 'record' : 'records'}</span></header>
    <div className="entry-filters">
      {([['market','Market',{'SPY':'SPY','QQQ':'QQQ','IWM':'IWM'}], ['stage','Stage',stages], ['outcome','Outcome',outcomes]] as const).map(([key,label,options]) =>
        <label key={key}>{label}<select aria-label={`Filter by ${label.toLowerCase()}`} value={filters[key]} onChange={e => filter(key,e.target.value)}>
          <option value="">All {key === 'market' ? 'markets' : key === 'stage' ? 'stages' : 'outcomes'}</option>
          {Object.entries(options).map(([value,text]) => <option key={value} value={value}>{text}</option>)}</select></label>)}
    </div>
    {health && (health.failed > 0 || health.dropped > 0) && <p className="eval-storage-warning">Entry history may be incomplete. Since engine startup, {health.failed} writes failed and {health.dropped} events were dropped.</p>}
    {!matches.length ? <div className="record-empty"><strong>{records.length ? 'No matching entry decisions' : 'No entry decisions recorded'}</strong>
      <p>{records.length ? 'Change a filter to see more records.' : 'Contract checks and broker decisions appear here as the engine evaluates entries.'}</p></div>
      : <ol className="entry-events">{matches.slice(0,limit).map(event => {
        const p = event.payload, s = p.summary, open = expanded === event.id;
        const supported = s?.schema_version === 1;
        return <li key={event.id}><details open={open}>
          <summary onClick={e => {e.preventDefault(); setExpanded(open ? null : event.id);}}>
            <strong>{p.symbol}</strong><span className="event-description"><b>{title(stages,p.stage)}</b>
              <span>{supported ? headline(s) : p.reason || p.contract_symbol}</span></span>
            <span className="event-outcome">{title(outcomes,p.outcome)}</span>
            <time dateTime={p.evaluated_at || event.created_at}>{stamp(p.evaluated_at || event.created_at)}</time><i aria-hidden="true">{open ? '−' : '+'}</i>
          </summary>
          {open && <div className="entry-detail">
            <div className="event-context"><span>{p.direction} · Candle {stamp(p.candle_time)}</span>
              <span>Config v{p.config_version} · {p.provider} · {p.feed_quality}</span></div>
            {supported ? <EvaluationDetail summary={s}/> : p.contract_symbol && <p>Contract <code>{p.contract_symbol}</code></p>}
            {p.attempt_id && <p className="record-hint">Attempt <code>{p.attempt_id}</code></p>}
          </div>}
        </details></li>;
      })}</ol>}
    {matches.length > limit && <button type="button" className="text-button more-events" onClick={() => setLimit(n => n+12)}>Show more decisions ({matches.length-limit} remaining)</button>}
    <div className="panel-note">Latest 100 entry records. The engine keeps a shared history of about 5,000 events.</div>
  </section><section className="panel"><h2>Operational diagnostics</h2>
    {!(data.operational_events?.length) ? <p>No operational diagnostics recorded.</p> :
      <ol>{data.operational_events.map(event => {
        const detail = event.payload && typeof event.payload === 'object' ? event.payload as Record<string, unknown> : {};
        const text = (key: string) => typeof detail[key] === 'string' ? (detail[key] as string).trim() : '';
        const subject = text('symbol') || text('selected');
        const reason = text('reason') || text('status') || text('category') || text('action');
        const metadata = event.kind === 'exit_quote_fallback' ? text('quality')
          : ['unknown_order_recovered', 'external_close_imported'].includes(event.kind)
            ? text('client_id') || text('broker_id') : '';
        const description = [subject, reason, metadata].filter(Boolean).join(' · ');
        return <li key={event.id}><strong>{event.kind.replaceAll('_', ' ')}</strong> · <time>{stamp(event.created_at)}</time>{description && <p>{description}</p>}</li>;
      })}</ol>}
  </section></>;
}

export function ReplayEvaluations({totals}: {totals: EvaluationTotals}) {
  return <details className="replay-evaluations"><summary>Contract evaluations · {totals.attempts}</summary>
    <p>Contract selected in {totals.selected} · No qualifying contract in {totals.rejected}</p>
    <p>Eligible contract observations {totals.eligible} · Rejected by quote or risk checks {totals.rejected_contracts}</p>
    {Object.keys(totals.rejection_counts).length > 0 && <><h4>Failed checks</h4><Counts values={totals.rejection_counts}/>
      <p className="record-hint">One contract can fail several checks.</p></>}
    {Object.keys(totals.entry_decisions).length > 0 && <><h4>Entry decisions by stage</h4><dl className="eval-rules">
      {Object.entries(totals.entry_decisions).map(([key,n]) => { const [stage,outcome] = key.split('/');
        return <div key={key}><dt>{title(stages,stage)} · {title(outcomes,outcome)}</dt><dd>{n}</dd></div>; })}</dl></>}
  </details>;
}
