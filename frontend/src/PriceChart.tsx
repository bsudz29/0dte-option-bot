import { useEffect, useMemo, useRef, useState } from 'react';
import type { Bar, FormingCandle, Snapshot, Symbol } from './types';
import './chart.css';

type Candle = Bar | FormingCandle;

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

function drawChart(canvas: HTMLCanvasElement, candles: Candle[], selected: number) {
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
  const high = Math.max(...candles.map(b => b.high)), low = Math.min(...candles.map(b => b.low));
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
  ctx.setLineDash([3, 4]);
  line(left, latestY, right, latestY, marker);
  if (selected >= 0) line(x(selected), top, x(selected), bottom, ink);
  ctx.setLineDash([]);
  ctx.fillStyle = marker;
  ctx.fillRect(right, latestY - 9, rightGutter - 2, 18);
  ctx.fillStyle = '#fff';
  ctx.fillText(price.format(latest.close), right + 7, latestY + .5, rightGutter - 13);
}

function Candles({bars, forming, symbol}: {bars: Bar[]; forming: FormingCandle | null; symbol: Symbol}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const [inspected, setInspected] = useState<string | null>(null);
  const candles = useMemo(() =>
    [...bars.filter(b => b.timestamp !== forming?.timestamp), ...(forming ? [forming] : [])].slice(-120),
  [bars, forming]);
  const index = inspected ? candles.findIndex(b => b.timestamp === inspected) : -1;
  const selected = candles[index] ?? candles.at(-1);
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    const draw = () => drawChart(canvas, candles, index);
    draw();
    const observer = new ResizeObserver(draw);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, [candles, index]);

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
    <Candles symbol={data.settings.symbol} bars={data.bars} forming={data.forming_candle}/>
    <div className="chart-sampling-note">{data.forming_candle ? 'Sampled trades form the current candle.' : 'Awaiting the next live trade.'} Signals use completed candles.</div>
    <div className="tape-footer"><span>{data.provider}</span><span>Bar close {closed ? tradeTime.format(closed) + ' ET' : '—'}</span></div>
  </section>;
}
