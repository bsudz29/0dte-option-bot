import type { Snapshot, MarketSnapshot, Symbol } from './types';

export function hydrateSnapshot(raw: Snapshot & {stream_version?: number}, previous: Snapshot | null): Snapshot {
  if (raw.stream_version !== 1 && raw.stream_version !== 2) return raw;
  const snapshot = raw.stream_version === 2 ? {...previous, ...raw} : raw;
  if (raw.stream_version === 2) {
    for (const key of ['notification_events', 'activity_events', 'trades', 'commands', 'jobs'] as const)
      if (!Array.isArray(snapshot[key])) throw new Error('Journal initializer missing; reconnect to load history');
  }
  const markets = {} as Snapshot['markets'];
  for (const [symbol, row] of Object.entries(raw.markets) as [Symbol, MarketSnapshot][]) {
    const prior = previous?.markets[symbol];
    const bars = row.bars ?? prior?.bars, points = row.indicator_points ?? prior?.indicator_points;
    if (!bars || !points) throw new Error('Chart initializer missing; reconnect to load history');
    markets[symbol] = {...row, bars, indicator_points: points};
  }
  const primary = markets[snapshot.settings.symbol];
  if (!primary) throw new Error('Primary chart missing');
  return {...snapshot, markets, bars: primary.bars, indicator_points: primary.indicator_points};
}
