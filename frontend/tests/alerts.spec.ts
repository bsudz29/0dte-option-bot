import { test, expect, Page } from './fixtures';

type Probe = {
  starts: number[]; gains: number[]; contexts: number; resumedByGesture: boolean; messages: number;
  healthy: boolean; ids: string[]; disconnect: () => void; reconnect: () => void; unsafeStatus: () => void;
  frame: (patch: Record<string, unknown>) => void;
};
type FixtureWindow = Window & {probe: Probe};

async function installProbe(page: Page) {
  await page.addInitScript(() => {
    const probe = (window as FixtureWindow).probe = {
      starts: [] as number[], gains: [] as number[], contexts: 0, resumedByGesture: false,
      messages: 0, healthy: false, ids: [] as string[], disconnect() {}, reconnect() {}, unsafeStatus() {}, frame() {},
    };
    class AudioMock {
      state = 'suspended'; currentTime = 2; destination = {}; onstatechange = null;
      constructor() { probe.contexts++; }
      async resume() { probe.resumedByGesture = navigator.userActivation.isActive; this.state = 'running'; }
      async close() { this.state = 'closed'; }
      createGain() { return {gain: {setValueAtTime() {}, linearRampToValueAtTime(value: number) { probe.gains.push(value); }}, connect() {}, disconnect() {}}; }
      createOscillator() {
        return {frequency: {value: 0}, connect() {}, disconnect() {}, stop() {},
          start() { probe.starts.push(this.frequency.value); }};
      }
    }
    Object.defineProperty(window, 'AudioContext', {configurable: true, value: AudioMock});
    class ControlledEvents extends EventSource {
      constructor(url: string) {
        super(url);
        let held = false, last = '';
        let handler: ((event: MessageEvent) => void) | null = null;
        Object.defineProperty(this, 'onmessage', {get: () => handler, set: next => { handler = next; }});
        const emit = (data: string) => handler?.(new MessageEvent('message', {data}));
        this.addEventListener('message', event => {
          last = event.data;
          const payload = JSON.parse(last);
          if (payload.notification_events) probe.ids = payload.notification_events.map((e: {id: string}) => e.id);
          probe.messages++;
          probe.healthy = !payload.engine_stale;
          if (!held) emit(last);
        });
        probe.disconnect = () => { held = true; this.dispatchEvent(new Event('error')); };
        probe.reconnect = () => { held = false; if (last) emit(last); };
        probe.frame = patch => {held = true; emit(JSON.stringify({...JSON.parse(last), ...patch}));};
        probe.unsafeStatus = () => {
          held = true;
          const payload = JSON.parse(last);
          payload.alert_status.provider = 'https://fake-webhook.invalid/private-secret';
          payload.alert_status.last_failure_reason = 'Response contains private-secret';
          emit(JSON.stringify(payload));
        };
      }
    }
    Object.defineProperty(window, 'EventSource', {configurable: true, value: ControlledEvents});
  });
}

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name: 'Open trading desk'}).click();
  await expect(page.getByText('Desk connected', {exact: true})).toBeVisible();
}

async function notify(page: Page, kind: string) {
  const response = await page.request.post('/__test/notification', {data: {kind}});
  expect(response.ok()).toBe(true);
  const {id} = await response.json();
  await expect.poll(() => page.evaluate(id => (window as FixtureWindow).probe.ids.includes(id), id)).toBe(true);
}

test('browser sounds require a gesture and skip history, duplicates and reconnect backlog', async ({page}) => {
  test.setTimeout(60000);
  await installProbe(page);
  await page.request.post('/__test/notification', {data: {kind:'daily_halt'}});
  await signIn(page);
  await page.getByRole('button', {name:'Activity', exact:true}).click();
  const tones = () => page.evaluate(() => (window as FixtureWindow).probe.starts);
  await expect(page.getByRole('button', {name:'Test sound'})).toBeDisabled();
  expect(await page.evaluate(() => (window as FixtureWindow).probe.contexts)).toBe(0);
  await page.getByRole('button', {name:'Enable sound', exact:true}).click();
  expect(await page.evaluate(() => (window as FixtureWindow).probe.resumedByGesture)).toBe(true);
  expect(await tones()).toEqual([]);
  await page.getByRole('slider', {name:/Volume/}).press('End');
  await page.getByRole('button', {name:'Test sound'}).click();
  expect(await tones()).toEqual([510,690]);
  expect(await page.evaluate(() => Math.max(...(window as FixtureWindow).probe.gains))).toBeCloseTo(.12);
  await page.getByRole('button', {name:'Overview', exact:true}).click();
  await notify(page,'entry_fill');
  await expect.poll(tones).toEqual([510,690,510,690]);
  // Redelivery of the same snapshot must not replay its ID.
  await page.evaluate(() => (window as FixtureWindow).probe.reconnect());
  expect(await tones()).toHaveLength(4);
  await page.evaluate(() => (window as FixtureWindow).probe.disconnect());
  await notify(page, 'daily_halt');
  await page.evaluate(() => (window as FixtureWindow).probe.reconnect());
  await expect(page.getByText('Desk connected')).toBeVisible();
  expect(await tones()).toHaveLength(4);
  await notify(page, 'exit_fill');
  await expect.poll(tones).toEqual([510,690,510,690,690,510]);
  try {
    await page.request.post('/__test/delivery', {data:{state:'disabled',stale:true}});
    await expect(page.getByText('Engine offline', {exact:true})).toBeVisible();
    await notify(page, 'daily_halt');
  } finally { await page.request.post('/__test/delivery', {data:{state:'disabled'}}); }
  // Stream connectivity is now independent of engine health. Wait for its first fresh
  // frame to reset audio continuity before testing a subsequent new notification.
  await expect.poll(() => page.evaluate(() => (window as FixtureWindow).probe.healthy)).toBe(true);
  await expect(page.getByText('Desk connected')).toBeVisible();
  expect(await tones()).toHaveLength(6);
  await notify(page, 'daily_halt');
  await expect.poll(tones).toEqual([510,690,510,690,690,510,330,330,245]);
  await page.reload();
  await page.getByRole('button', {name:'Activity', exact:true}).click();
  await expect(page.getByRole('button', {name:'Enable sound in this tab'})).toBeVisible();
  await expect(page.getByRole('slider', {name:/Volume/})).toHaveValue('100');
  await notify(page,'entry_fill');
  expect(await tones()).toEqual([]);
  expect(await page.evaluate(() => (window as FixtureWindow).probe.contexts)).toBe(0);
});

test('delivery health distinguishes disabled, degraded and stale; hides raw diagnostics', async ({page}) => {
  await installProbe(page);
  await page.request.post('/__test/delivery', {data:{state:'disabled'}});
  await signIn(page);
  await page.getByRole('button', {name:'Activity', exact:true}).click();
  const health = page.locator('section', {has: page.getByRole('heading',{name:'Webhook delivery'})});
  await expect(health.getByText('Disabled', {exact:true})).toBeVisible();
  try {
    await page.request.post('/__test/delivery', {data:{state:'degraded'}});
    await expect(health.getByText('Degraded', {exact:true})).toBeVisible();
    await expect(health.getByText('Telegram', {exact:true})).toBeVisible();
    await expect(health.getByText('Delivery failed', {exact:true})).toBeVisible();
    await expect(health.locator('.delivery-metrics dd')).toHaveText(['3','1','2','1','Yes']);
    await page.evaluate(() => (window as FixtureWindow).probe.unsafeStatus());
    await expect(health.getByText('Webhook', {exact:true})).toBeVisible();
    await expect(health).not.toContainText('private-secret');
    await page.evaluate(() => (window as FixtureWindow).probe.reconnect());
    for (const width of [1440,1024,768,390,320]) {
      await page.setViewportSize({width,height:940});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
    await page.request.post('/__test/delivery', {data:{state:'degraded',stale:true}});
    await expect(health.getByText('Unknown', {exact:true})).toBeVisible();
    await expect(health.getByText('Degraded', {exact:true})).toHaveCount(0);
  } finally { await page.request.post('/__test/delivery', {data:{state:'disabled'}}); }
});

test('unsupported browser audio leaves the feed connected', async ({page}) => {
  await page.addInitScript(() => {
    for (const key of ['AudioContext','webkitAudioContext']) Object.defineProperty(window, key, {value:undefined});
  });
  await signIn(page);
  await page.getByRole('button', {name:'Activity', exact:true}).click();
  await page.getByRole('button', {name:'Enable sound', exact:true}).click();
  await expect(page.getByRole('alert')).toHaveText('This browser does not support Web Audio.');
  await expect(page.getByText('Desk connected')).toBeVisible();
});

test('independent session pivots persist and research shows exact sampled inputs', async ({page}) => {
  await signIn(page);
  await page.request.post('/__test/bias-case', {data:{case:'aligned'}});
  const strategy = page.getByRole('button', {name:'Strategy',exact:true});
  const overview = page.getByRole('button', {name:'Overview',exact:true});
  const pivots = page.getByLabel('Require current-session pivots');
  const alignment = page.getByLabel('Require aligned trend, VWAP, and EMAs');
  const save = page.getByRole('button', {name:'Save settings'});
  await strategy.click();
  await expect(pivots).not.toBeChecked();
  await alignment.uncheck(); await pivots.check(); await save.click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged');
  try {
    await page.reload(); await strategy.click();
    await expect(pivots).toBeChecked(); await expect(alignment).not.toBeChecked();
    await overview.click();
    await expect(page.getByText('Checking alignment', {exact:true})).toBeVisible();
    await page.locator('.alignment-details summary').click();
    await expect(page.getByText('Current-session pivots', {exact:true})).toBeVisible();
    await expect(page.getByText('Waiting for two confirmed pivot highs and two confirmed pivot lows in this session')).toBeVisible();
    await page.request.post('/__test/research', {data:{enabled:true}});
    await page.getByText('Last contract estimate', {exact:true}).click();
    await expect(page.locator('.entry-research')).toContainText('Delta 0.502 · Implied volatility 20.4%');
    await expect(page.locator('.entry-research')).toContainText('Underlying $715.1234');
    await expect(page.locator('.entry-research')).toContainText('Option midpoint $0.495');
  } finally {
    await page.request.post('/__test/research', {data:{enabled:false}});
    await strategy.click(); await pivots.uncheck(); await alignment.check(); await save.click();
    await expect(page.getByRole('status')).toContainText('Engine acknowledged');
  }
});

test('slightly future fills chime once after source time and never after a health gap', async ({page}) => {
  await installProbe(page);
  await signIn(page);
  await page.getByRole('button', {name:'Activity', exact:true}).click();
  await page.getByRole('button', {name:'Enable sound', exact:true}).click();
  const base = Date.now()+100;
  const emit = async (offset: number, events: {id:string;timestamp:string;kind:string;message:string}[], stale=false) => {
    await page.evaluate(({offset,events,stale,base}) => {
      const time = new Date(base+offset).toISOString();
      (window as FixtureWindow).probe.frame({server_time:time,heartbeat:time,engine_stale:stale,notification_events:events});
    }, {offset,events,stale,base});
  };
  const event = {id:'future-fill',timestamp:new Date(base+1000).toISOString(),kind:'entry_fill',message:'fixture'};
  const tones = () => page.evaluate(() => (window as FixtureWindow).probe.starts);
  await emit(0,[event]);
  expect(await tones()).toEqual([]);
  await emit(999,[event]);
  expect(await tones()).toEqual([]);
  await emit(1000,[event]);
  await expect.poll(tones).toEqual([510,690]);
  await emit(1001,[event]);
  expect(await tones()).toEqual([510,690]);
  const far = {...event,id:'far-future',timestamp:new Date(base+8000).toISOString()};
  await emit(1002,[event,far]);
  await emit(8000,[event,far]);
  expect(await tones()).toEqual([510,690]);
  const interrupted = {...event,id:'interrupted',timestamp:new Date(base+9000).toISOString()};
  await emit(8001,[interrupted]);
  await emit(8500,[interrupted],true);
  await emit(9000,[interrupted]);
  await emit(9001,[interrupted]);
  expect(await tones()).toEqual([510,690]);
});
