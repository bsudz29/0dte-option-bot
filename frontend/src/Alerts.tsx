import { useCallback, useEffect, useRef, useState } from 'react';
import type { AlertStatus, NotificationEvent, Snapshot } from './types';

const pitches = {entry_fill: [510, 690], exit_fill: [690, 510], daily_halt: [330, 330, 245]};
type Kind = NotificationEvent['kind'];
const storageKey = 'intraday.browser-sound';

function preferences(): {wanted: boolean; volume: number} {
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || '{}');
    return {wanted: saved.wanted === true, volume: Number.isInteger(saved.volume)
      && saved.volume >= 0 && saved.volume <= 100 ? saved.volume : 35};
  } catch { return {wanted: false, volume: 35}; }
}

function play(context: AudioContext, kind: Kind, volume: number, start: number) {
  if (volume === 0) return;
  pitches[kind].forEach((pitch, i) => {
    const oscillator = context.createOscillator(), gain = context.createGain();
    const at = start + i * .13;
    oscillator.frequency.value = pitch;
    gain.gain.setValueAtTime(0, at);
    gain.gain.linearRampToValueAtTime(volume / 100 * .12, at + .012);
    gain.gain.linearRampToValueAtTime(0, at + .105);
    oscillator.connect(gain); gain.connect(context.destination);
    oscillator.onended = () => { oscillator.disconnect(); gain.disconnect(); };
    oscillator.start(at); oscillator.stop(at + .11);
  });
}

export function useBrowserSound(session: string | null) {
  const [settings, setSettings] = useState(preferences);
  const [armed, setArmed] = useState(false), [issue, setIssue] = useState('');
  const audio = useRef<AudioContext | null>(null), active = useRef(false), volume = useRef(settings.volume);
  const last = useRef<{server: number; received: number} | null>(null), armedAt = useRef(0);
  const seen = useRef(new Set<string>());
  const resetStream = useCallback(() => { last.current = null; }, []);
  const unavailable = useCallback(() => {
    active.current = false;
    setArmed(false); setIssue('Sound paused. Enable sound to try again.');
  }, []);
  const close = useCallback(() => {
    const ctx = audio.current;
    active.current = false; audio.current = null;
    if (ctx) { ctx.onstatechange = null; void ctx.close().catch(() => {}); }
  }, []);
  useEffect(() => {
    setArmed(false); setIssue(''); resetStream(); seen.current.clear();
    return close;
  }, [session, close, resetStream]);
  useEffect(() => {
    volume.current = settings.volume;
    try { localStorage.setItem(storageKey, JSON.stringify(settings)); } catch { /* Private tabs may disallow storage. */ }
  }, [settings]);

  async function enable() {
    const Audio = window.AudioContext ??
      (window as Window & {webkitAudioContext?: typeof AudioContext}).webkitAudioContext;
    if (!Audio) { setIssue('This browser does not support Web Audio.'); return; }
    try {
      const ctx = audio.current ?? new Audio();
      audio.current = ctx;
      if (ctx.state !== 'running') await ctx.resume();
      if (ctx !== audio.current) return;
      if (ctx.state !== 'running') { unavailable(); return; }
      ctx.onstatechange = () => { if (active.current && ctx.state !== 'running') unavailable(); };
      const previous = last.current;
      armedAt.current = previous ? previous.server + performance.now() - previous.received : 0;
      active.current = true; setArmed(true); setIssue('');
      setSettings(old => ({...old, wanted: true}));
    } catch { unavailable(); }
  }
  function disable() {
    close(); setArmed(false); setIssue(''); setSettings(old => ({...old, wanted: false}));
  }
  function test() {
    try {
      if (active.current && audio.current?.state === 'running')
        play(audio.current, 'entry_fill', volume.current, audio.current.currentTime);
    } catch { unavailable(); }
  }

  const observe = useCallback((snapshot: Snapshot) => {
    const events = snapshot.notification_events ?? [];
    const server = Date.parse(snapshot.server_time), received = performance.now(), previous = last.current;
    const heartbeatAge = server - Date.parse(snapshot.heartbeat || '');
    const healthy = !snapshot.engine_stale && heartbeatAge >= -1000 && heartbeatAge <= 10_000;
    const continuous = healthy && previous && received - previous.received <= 10_000
      && server >= previous.server && server - previous.server <= 10_000;
    last.current = healthy ? {server, received} : null;
    const ctx = audio.current;
    const fresh: NotificationEvent[] = [];
    for (const event of events) {
      if (seen.current.has(event.id)) continue;
      const time = Date.parse(event.timestamp);
      const eligible = continuous && active.current && ctx?.state === 'running'
        && Object.hasOwn(pitches, event.kind) && Number.isFinite(time)
        && time >= armedAt.current && time >= server - 10_000;
      // Keep bounded future events eligible for the next frame, without ever playing early.
      if (eligible && time > server && time <= server + 2000) continue;
      seen.current.add(event.id);
      if (eligible && time <= server) fresh.push(event);
    }
    // The server retains at most 100 IDs. Keep a second window to deduplicate overlapping snapshots.
    if (seen.current.size > 300) seen.current = new Set([...seen.current].slice(-200));
    if (ctx && fresh.length) {
      try {
        fresh.sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
        fresh.forEach((event, i) => play(ctx, event.kind, volume.current, ctx.currentTime + i * .4));
      } catch { unavailable(); }
    }
  }, [unavailable]);
  return {armed, preferred: settings.wanted, volume: settings.volume, issue, enable, disable, test,
    setVolume: (next: number) => setSettings(old => ({...old, volume: next})), observe, resetStream};
}

const providerNames: Record<string, string> = {discord: 'Discord', telegram: 'Telegram', ntfy: 'ntfy', generic: 'Generic webhook'};
const failureReasons = new Set(['Invalid configuration','HTTP transport unavailable','Delivery failed','Queue full','Shutdown deadline','Worker stopped','Status unavailable']);
const stamp = new Intl.DateTimeFormat('en-US', {timeZone:'America/New_York', month:'short', day:'numeric',
  hour:'2-digit', minute:'2-digit', second:'2-digit'});
const when = (date: string | null) => date && Number.isFinite(Date.parse(date)) ? stamp.format(new Date(date)) + ' ET' : '—';

export function AlertPanel({health, stale, sound}: {
  health: AlertStatus; stale: boolean; sound: ReturnType<typeof useBrowserSound>;
}) {
  const state = stale || !health ? 'unknown' : health.status;
  const provider = health?.provider;
  const reason = health?.last_failure_reason;
  return <div className="alert-panels">
    <section className="panel"><div className="panel-head"><h2>Webhook delivery</h2>
      <strong className={state === 'degraded' || state === 'unknown' ? 'warning' : 'section-meta'}>
        {{disabled:'Disabled', untested:'Awaiting first delivery', healthy:'Healthy', degraded:'Degraded', unknown:'Unknown'}[state]}</strong></div>
      {state === 'unknown' ? <p className="alert-summary">Waiting for a current engine heartbeat.</p>
        : state === 'disabled' ? <p className="alert-summary">Webhook delivery is off.</p>
        : <><dl className="delivery-metrics">
          <div><dt>Delivered</dt><dd>{health.delivered}</dd></div><div><dt>Failed</dt><dd>{health.failed}</dd></div>
          <div><dt>Dropped</dt><dd>{health.dropped}</dd></div><div><dt>Queued</dt><dd>{health.queued}</dd></div>
          <div><dt>In flight</dt><dd>{health.in_flight ? 'Yes' : 'No'}</dd></div>
        </dl><dl className="guardrails">
          {provider && <div><dt>Provider</dt><dd>{Object.hasOwn(providerNames, provider) ? providerNames[provider] : 'Webhook'}</dd></div>}
          <div><dt>Counts since</dt><dd>{when(health.started_at)}</dd></div>
          <div><dt>Last delivery</dt><dd>{when(health.last_success_at)}</dd></div>
          {health.last_failure_at && <div><dt>Last failure</dt><dd>{when(health.last_failure_at)}</dd></div>}
          {reason && <div><dt>Failure reason</dt><dd>{failureReasons.has(reason) ? reason : 'Delivery failed'}</dd></div>}
        </dl></>}
    </section>
    <section className="panel"><div className="panel-head"><h2>Browser sounds</h2><span className="section-meta">{sound.armed ? 'On in this tab' : 'Off in this tab'}</span></div>
      <p className="alert-summary">Chime on entry fills, exit fills, and daily loss halts.</p>
      <div className="sound-controls"><label>Volume <input type="range" min="0" max="100" step="1" value={sound.volume}
        onChange={event => sound.setVolume(Number(event.target.value))}/><output>{sound.volume}%</output></label>
        <div><button onClick={sound.armed ? sound.disable : sound.enable}>
          {sound.armed ? 'Disable sound' : sound.preferred ? 'Enable sound in this tab' : 'Enable sound'}</button>
          <button onClick={sound.test} disabled={!sound.armed}>Test sound</button></div>
        {sound.issue && <p role="alert" className="warning">{sound.issue}</p>}
      </div>
    </section>
  </div>;
}
