import { useEffect, useState } from 'react';

export type EngineHeartbeat = {
  server_time: string; heartbeat: string | null; engine_stale: boolean;
  paused: boolean; pause_reason: string; connected: boolean; reconciled: boolean; error: string | null;
};
export type HealthSample = {value: EngineHeartbeat; receivedAt: number};

export function useEngineHealth(session: string | null) {
  const [sample, setSample] = useState<HealthSample | null>(null);
  useEffect(() => {
    setSample(null);
    if (!session) return;
    let stopped = false, timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    async function poll() {
      controller = new AbortController();
      const timeout = setTimeout(() => controller?.abort(), 5000);
      try {
        const response = await fetch('/api/heartbeat', {credentials: 'same-origin', signal: controller.signal});
        if (!response.ok) throw new Error('Heartbeat unavailable');
        const value: EngineHeartbeat = await response.json();
        if (!stopped) setSample({value, receivedAt: performance.now()});
      } catch { /* Expired samples become unknown; an HTTP failure is not proof the engine stopped. */ }
      finally {
        clearTimeout(timeout);
        if (!stopped) timer = setTimeout(poll, 3000);
      }
    }
    void poll();
    return () => {stopped = true; clearTimeout(timer); controller?.abort();};
  }, [session]);
  return sample;
}
