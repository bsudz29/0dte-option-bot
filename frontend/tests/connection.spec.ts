import { expect, test } from '@playwright/test';

test('delayed stream preserves charts and shows current engine health; real stale health and failed health stay distinct', async ({page}) => {
  test.setTimeout(90000);
  let healthMode = 'healthy';
  await page.route('**/api/heartbeat', async route => {
    if (healthMode === 'unavailable') return route.fulfill({status:503, json:{detail:'Unavailable'}});
    const at = new Date();
    await route.fulfill({json:{server_time:at.toISOString(),
      heartbeat:new Date(at.getTime()-(healthMode==='stale'?20000:0)).toISOString(),
      engine_stale:healthMode==='stale', paused:false, pause_reason:'', connected:true, reconciled:true, error:null}});
  });
  await page.addInitScript(() => {
    const Base = window.EventSource;
    const control = (window as any).connectionProbe = {delayed:false, frames:0, compactFrames:0, connections:0, corruptEpoch:0};
    window.EventSource = class extends Base {
      constructor(url: string) {
        super(url);
        const epoch = ++control.connections;
        let handler: ((event: MessageEvent) => void) | null = null;
        Object.defineProperty(this, 'onmessage', {get:()=>handler, set:next=>{handler=next;}});
        this.addEventListener('message', event => {
          const s=JSON.parse(event.data); control.frames++;
          if (s.stream_version>=1 && s.markets.SPY.bars===undefined) control.compactFrames++;
          if (control.delayed || control.corruptEpoch === epoch) {s.server_time=new Date(Date.now()-15000).toISOString();s.heartbeat=s.server_time;}
          handler?.(new MessageEvent('message',{data:JSON.stringify(s)}));
        });
      }
    };
  });
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button',{name:'Open trading desk'}).click();
  const engine=page.locator('.status-strip strong'), header=page.locator('.connection-text');
  await expect(engine).toHaveText('Bot running');
  await expect.poll(()=>page.evaluate(()=>(window as any).connectionProbe.compactFrames)).toBeGreaterThan(0);
  const chart=page.getByRole('img',{name:/SPY one-minute candlestick chart/});
  await expect(chart).toBeVisible();
  await chart.focus();
  await chart.press('ArrowLeft');
  const selectedTime=await page.locator('.candle-kind time').getAttribute('datetime');
  expect(selectedTime).toBeTruthy();
  await page.evaluate(()=>(window as any).connectionProbe.delayed=true);
  await expect(header).toHaveText('Updates delayed',{timeout:10000});
  await expect(engine).toHaveText('Bot running');
  await expect(page.getByText('Engine heartbeat current. Dashboard updates are delayed; trade details may be out of date.')).toBeVisible();
  await expect(page.getByRole('button',{name:'Pause entries',exact:true})).toBeDisabled();
  await expect(page.getByRole('button',{name:'Flatten & pause',exact:true})).toBeEnabled();
  await expect(chart).toBeVisible();
  await expect(page.locator('.candle-kind time')).toHaveAttribute('datetime',selectedTime!);
  await expect(page.getByRole('group',{name:'Chart overlays'}).getByRole('button',{name:'EMA 9',exact:true})).not.toContainText('—');
  await page.request.post('/__test/shadow', {data:{mode:'quote_recovery'}});
  await page.getByRole('navigation',{name:'Main navigation'}).getByRole('button',{name:'Experiment',exact:true}).click();
  await expect(page.getByRole('region',{name:'Daily recording status'})).not.toContainText('Recorder current');
  await page.getByRole('navigation',{name:'Main navigation'}).getByRole('button',{name:'Overview',exact:true}).click();
  await page.evaluate(()=>(window as any).connectionProbe.delayed=false);
  await expect(header).toHaveText('Desk connected',{timeout:10000});
  const settingsBefore = (await (await page.request.get('/api/status')).json()).settings;
  const connectionsBefore=await page.evaluate(()=>(window as any).connectionProbe.connections);
  await page.evaluate(() => {const c=(window as any).connectionProbe;c.corruptEpoch=c.connections;});
  await expect(header).toHaveText('Updates delayed',{timeout:10000});
  await expect.poll(()=>page.evaluate(()=>(window as any).connectionProbe.connections),{timeout:40000}).toBeGreaterThan(connectionsBefore);
  await expect(header).toHaveText('Desk connected',{timeout:10000});
  await expect(engine).toHaveText('Bot running');
  expect((await (await page.request.get('/api/status')).json()).settings).toEqual(settingsBefore);
  // Browser wall-clock skew must not masquerade as an engine outage.
  await page.clock.setSystemTime(new Date(Date.now()+3600000));
  await page.waitForTimeout(2500);
  await expect(engine).toHaveText('Bot running');
  healthMode='stale';
  await expect(engine).toHaveText('Engine offline',{timeout:10000});
  healthMode='unavailable';
  await expect(engine).toHaveText('Engine status unknown',{timeout:16000});
  await expect(page.getByRole('button',{name:/^(Pause entries|Resume bot)$/})).toBeDisabled();
  healthMode='healthy';
  await expect(engine).toHaveText('Bot running',{timeout:10000});
  await page.request.post('/__test/shadow', {data:{mode:'disabled'}});
});

test('a malformed first initializer opens a fresh stream and restores the charts', async ({page}) => {
  await page.addInitScript(() => {
    const Base = window.EventSource;
    const probe = (window as any).initialProbe = {connections:0, dropped:false};
    window.EventSource = class extends Base {
      constructor(url:string) {
        super(url); probe.connections++;
        let handler: ((event:MessageEvent)=>void) | null = null;
        Object.defineProperty(this, 'onmessage', {get:()=>handler, set:value=>{handler=value;}});
        this.addEventListener('message', event => {
          if (!probe.dropped) {probe.dropped=true;handler?.(new MessageEvent('message',{data:'{broken'}));}
          else handler?.(event);
        });
      }
    };
  });
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button',{name:'Open trading desk'}).click();
  await expect(page.locator('.connection-text')).toHaveText('Desk connected',{timeout:20000});
  await expect(page.getByRole('img',{name:/SPY one-minute candlestick chart/})).toBeVisible();
  expect(await page.evaluate(()=>(window as any).initialProbe.connections)).toBe(2);
  await page.waitForTimeout(3000);
  expect(await page.evaluate(()=>(window as any).initialProbe.connections)).toBe(2);
});
