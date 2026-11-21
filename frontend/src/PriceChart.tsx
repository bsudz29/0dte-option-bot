import { useEffect, useMemo, useRef, useState } from 'react';
import type { Bar, ChartIndicatorPoint, FormingCandle, Snapshot, Symbol } from './types';
import './chart.css';

type Candle = Bar | FormingCandle;
const overlays = [
  {key: 'vwap', name: 'VWAP', color: '#3656a6', dash: [], style: 'solid'},
  {key: 'ema9', name: 'EMA 9', color: '#96651a', dash: [], style: 'solid'},
  {key: 'ema20', name: 'EMA 20', color: '#74518e', dash: [5, 3], style: 'dashed'},
  {key: 'ema50', name: 'EMA 50', color: '#526779', dash: [1.5, 2.5], style: 'dotted'},
] as const;
type OverlayKey = typeof overlays[number]['key'];

const minute = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit',
});
const dateTime = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: '2-digit',
  minute: '2-digit', hourCycle: 'h23',
});
const tradeTime = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', second: '2-digit',
});
const price = new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 4});
const shares = new Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1});
const left = 6, rightGutter = 70;

function drawChart(canvas: HTMLCanvasElement, candles: Candle[], selected: number,
                   points: (ChartIndicatorPoint | undefined)[], enabled: ReadonlySet<OverlayKey>,
                   entrySpot: number | null) {
  const ctx = canvas.getContext('2d');
  const width = canvas.clientWidth, height = canvas.clientHeight;
  if (!ctx || !width || !height || width < rightGutter + left) return;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  ctx.scale(scale, scale);

  const styles = getComputedStyle(canvas);
  const color = (name: string) => styles.getPropertyValue(name).trim();
  const grid = color('--chart-grid'), ink = color('--chart-axis');
  const up = color('--chart-up'), down = color('--chart-down');
  const right = width - rightGutter, top = 12, bottom = height - 23;
  const line = (x1: number, y1: number, x2: number, y2: number, stroke: string) => {
    ctx.strokeStyle = stroke;
    ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
  };
  ctx.font = '11px ' + styles.getPropertyValue('--mono');
  ctx.textBaseline = 'middle';
  if (!candles.length) {
    for (let row = 0; row <= 4; row++) {
      const y = top + (bottom - top) * row / 4;
      line(left, y, right, y, grid);
    }
    return;
  }

  const maxVolume = Math.max(...candles.map(b => 'volume' in b ? b.volume : 0));
  const volumeHeight = maxVolume > 0 ? Math.min(50, height * .15) : 0;
  const priceBottom = bottom - volumeHeight - (volumeHeight ? 12 : 0);
  const levels: number[] = entrySpot == null ? [] : [entrySpot];
  for (const point of points) {
    if (point) for (const key of enabled) {
      const value = point[key];
      if (value != null) levels.push(value);
    }
  }
  const high = Math.max(...candles.map(b => b.high), ...levels);
  const low = Math.min(...candles.map(b => b.low), ...levels);
  const pad = Math.max((high - low) * .09, .02), min = low - pad, max = high + pad;
  const y = (value: number) => priceBottom - (value - min) / (max - min) * (priceBottom - top);
  const barWidth = (right - left) / candles.length;
  const x = (index: number) => left + (index + .5) * barWidth;
  const body = Math.min(12, Math.max(1, barWidth * .65));
  const latest = candles[candles.length - 1], latestY = y(latest.close);
  const marker = color('origin' in latest ? '--accent' : '--chart-marker');

  // Pick readable price intervals at any intraday range.
  const rough = Math.max(.01, (max - min) / 5);
  const unit = 10 ** Math.floor(Math.log10(rough));
  const tick = [1, 2, 2.5, 5, 10].reduce((best, step) =>
    Math.abs(step - rough / unit) < Math.abs(best - rough / unit) ? step : best) * unit;
  const digits = Number.isInteger(Math.round(tick * 1000) / 10) ? 2 : 3;
  for (let n = Math.ceil(min / tick); n <= Math.floor(max / tick); n++) {
    const value = n * tick, tickY = y(value);
    line(left, tickY, right, tickY, grid);
    if (Math.abs(tickY - latestY) > 15) {
      ctx.fillStyle = ink;
      ctx.fillText(value.toFixed(digits), right + 8, tickY);
    }
  }
  const labels = Math.min(candles.length, 5, Math.max(2, Math.floor((right - left) / 88)));
  for (let i = 0; i < labels; i++) {
    const index = labels === 1 ? 0 : Math.round(i * (candles.length - 1) / (labels - 1));
    const column = x(index);
    ctx.setLineDash([2, 5]);
    line(column, top, column, bottom, grid);
    ctx.setLineDash([]);
    ctx.fillStyle = ink;
    const label = minute.format(new Date(candles[index].timestamp));
    const labelWidth = ctx.measureText(label).width;
    ctx.fillText(label, Math.max(left, Math.min(column - labelWidth / 2, right - labelWidth)), height - 7);
  }
  for (const overlay of overlays) {
    if (!enabled.has(overlay.key)) continue;
    ctx.beginPath();
    ctx.strokeStyle = overlay.color;
    ctx.lineWidth = overlay.key === 'vwap' ? 1.7 : 1.2;
    ctx.setLineDash([...overlay.dash]);
    let previousTime = NaN;
    points.forEach((point, i) => {
      const value = point?.[overlay.key];
      if (point == null || value == null) { previousTime = NaN; return; }
      const time = Date.parse(point.timestamp);
      if (time - previousTime !== 60_000) ctx.moveTo(x(i) - .5, y(value));
      ctx.lineTo(x(i), y(value));
      previousTime = time;
    });
    ctx.stroke();
  }
  ctx.lineWidth = 1;
  ctx.setLineDash([]);
  candles.forEach((b, i) => {
    const candleColor = b.close === b.open ? ink : b.close > b.open ? up : down;
    line(x(i), y(b.high), x(i), y(b.low), candleColor);
    const bodyLeft = x(i) - body / 2, bodyTop = Math.min(y(b.open), y(b.close));
    const bodyHeight = Math.max(1, Math.abs(y(b.open) - y(b.close)));
    ctx.fillStyle = candleColor;
    if ('origin' in b) ctx.strokeRect(bodyLeft, bodyTop, body, bodyHeight);
    else ctx.fillRect(bodyLeft, bodyTop, body, bodyHeight);
    if (volumeHeight && 'volume' in b && b.volume > 0) {
      const h = Math.max(1, b.volume / maxVolume * volumeHeight);
      ctx.globalAlpha = .38;
      ctx.fillRect(x(i) - body / 2, bottom - h, body, h);
      ctx.globalAlpha = 1;
    }
  });
  if (volumeHeight) {
    line(left, bottom + .5, right, bottom + .5, grid);
    ctx.fillStyle = ink;
    ctx.fillText('VOL', right + 8, bottom - volumeHeight / 2);
  }
  if (entrySpot != null) {
    ctx.setLineDash([8, 3]);
    line(left, y(entrySpot), right, y(entrySpot), color('--chart-entry'));
  }
  ctx.setLineDash([3, 4]);
  line(left, latestY, right, latestY, marker);
  if (selected >= 0) line(x(selected), top, x(selected), bottom, ink);
  ctx.setLineDash([]);
  ctx.fillStyle = marker;
  ctx.fillRect(right, latestY - 9, rightGutter - 2, 18);
  ctx.fillStyle = '#fff';
  ctx.fillText(price.format(latest.close), right + 7, latestY + .5, rightGutter - 13);
}

function Candles({bars, forming, symbol, history, entrySpot}: {
  bars: Bar[]; forming: FormingCandle | null; symbol: Symbol; history: ChartIndicatorPoint[];
  entrySpot: number | null;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const [inspected, setInspected] = useState<string | null>(null);
  const [enabled, setEnabled] = useState<ReadonlySet<OverlayKey>>(() => new Set(overlays.map(o => o.key)));
  const candles = useMemo(() =>
    [...bars.filter(b => b.timestamp !== forming?.timestamp), ...(forming ? [forming] : [])].slice(-120),
  [bars, forming]);
  const points = useMemo(() => {
    const historyByTime = new Map(history.map(point => [point.timestamp, point]));
    return candles.map(candle => 'origin' in candle ? undefined : historyByTime.get(candle.timestamp));
  }, [candles, history]);
  const index = inspected ? candles.findIndex(b => b.timestamp === inspected) : -1;
  const selected = candles[index] ?? candles.at(-1);
  const point = index >= 0 ? points[index] : points.at(-1);
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    const draw = () => drawChart(canvas, candles, index, points, enabled, entrySpot);
    draw();
    const observer = new ResizeObserver(draw);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, [candles, index, points, enabled, entrySpot]);

  return <div className="candle-view">
    {selected && <div className="chart-readout">
      <div className="candle-kind"><time dateTime={selected.timestamp}>{dateTime.format(new Date(selected.timestamp))} ET</time>
        {'origin' in selected && <span>Forming · sampled trades</span>}</div>
      <div className="candle-values">{([['O', selected.open], ['H', selected.high], ['L', selected.low], ['C', selected.close]] as const).map(([name, value]) =>
        <span key={name}>{name} <b>{price.format(value)}</b></span>)}
        {'volume' in selected && <span title={selected.volume.toLocaleString('en-US') + ' shares'}>Vol <b>{shares.format(selected.volume)}</b></span>}</div>
    </div>}
    <div className="candle-stage">
      <canvas ref={ref} role="img" tabIndex={selected ? 0 : undefined}
        aria-label={selected ? `${symbol} one-minute candlestick chart, ${dateTime.format(new Date(selected.timestamp))} Eastern, open ${price.format(selected.open)}, high ${price.format(selected.high)}, low ${price.format(selected.low)}, close ${price.format(selected.close)}. Use left and right arrows to inspect bars.` : `${symbol} chart awaiting market data`}
        onKeyDown={event => {
          if (event.key === 'Escape') { setInspected(null); return; }
          if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
          event.preventDefault();
          const at = index >= 0 ? index : candles.length - 1;
          const step = event.key === 'ArrowLeft' ? -1 : 1;
          setInspected(candles[Math.max(0, Math.min(candles.length - 1, at + step))]?.timestamp ?? null);
        }}
        onBlur={() => setInspected(null)}
        onPointerMove={event => {
          const r = event.currentTarget.getBoundingClientRect();
          const relative = (event.clientX - r.left - left) / (r.width - rightGutter - left);
          setInspected(relative >= 0 && relative < 1 ? candles[Math.floor(relative * candles.length)]?.timestamp ?? null : null);
        }}
        onPointerLeave={() => setInspected(null)}/>
      {!selected && <div className="candle-empty">Waiting for {symbol} market data</div>}
    </div>
    <div className="overlay-legend" role="group" aria-label="Chart overlays">
      {overlays.map(({key, name, color, style}) => <button type="button" key={key}
        aria-label={name} aria-pressed={enabled.has(key)} onClick={() => setEnabled(current => {
          const next = new Set(current);
          if (next.has(key)) next.delete(key); else next.add(key);
          return next;
        })}>
        <i aria-hidden="true" style={{borderColor: color, borderTopStyle: style}}/>{name}
        {enabled.has(key) && point?.[key] != null && <span>{price.format(point[key])}</span>}
      </button>)}
      {entrySpot != null && <span className="entry-level" title="Underlying close used for the entry order">
        <i aria-hidden="true"/>{symbol} entry spot <b>${price.format(entrySpot)}</b></span>}
    </div>
  </div>;
}

export function MarketChart({data}: {data: Snapshot}) {
  const live = data.live_quote_fresh ? data.live_quote : null;
  const latest = live?.price ?? data.last_bar?.close;
  const closed = data.last_bar && new Date(Date.parse(data.last_bar.timestamp) + 60_000);
  return <section className="panel chart-panel" aria-labelledby="chart-title">
    <header className="tape-header">
      <div><div className="tape-instrument"><h2 id="chart-title">{data.settings.symbol}</h2><span>{{SPY: 'S&P 500 ETF', QQQ: 'Nasdaq-100 ETF', IWM: 'Russell 2000 ETF'}[data.settings.symbol]}</span></div>
        <div className="tape-session">1 min · {data.settings.extended_hours ? 'Extended' : 'Regular'} hours</div></div>
      <div className="price">{latest == null ? '—' : '$' + price.format(latest)}<span>
        {live ? `Trade ${tradeTime.format(new Date(live.timestamp))} ET` : 'Last completed candle'}</span></div>
    </header>
    <Candles symbol={data.settings.symbol} bars={data.bars} forming={data.forming_candle}
      history={data.indicator_points} entrySpot={data.position?.contract.underlying === data.settings.symbol
        ? data.position.entry_spot : null}/>
    <div className="chart-sampling-note">{data.forming_candle ? 'Sampled trades form the current candle.' : 'Awaiting the next live trade.'} Signals use completed candles.</div>
    <div className="tape-footer"><span>{data.provider}</span><span>Bar close {closed ? tradeTime.format(closed) + ' ET' : '—'}</span></div>
  </section>;
}
