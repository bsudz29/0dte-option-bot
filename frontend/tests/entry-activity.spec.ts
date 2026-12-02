import { expect, test } from './fixtures';

test('entry activity explains gate outcomes, overlapping failures, and conditional quote comparisons', async ({page}) => {
  test.setTimeout(60000);
  await page.request.post('/__test/entry-activity', {data:{seed:false}});
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name:'Open trading desk'}).click();
  const activity = page.getByRole('button', {name:'Activity',exact:true});
  await activity.click();
  const log = page.getByRole('region', {name:'Entry decisions',exact:true});
  const rows = log.locator('.entry-events > li');
  await expect(log.getByText('No entry decisions recorded')).toBeVisible();
  const fixture = await page.request.post('/__test/entry-activity', {data:{seed:true}});
  expect(fixture.ok()).toBe(true);
  const {cheapest,tightest} = await fixture.json();
  try {
    await expect(rows).toHaveCount(4);
    await expect(log.getByText(/1 writes failed and 2 events were dropped/)).toBeVisible();
    const market = log.getByLabel('Filter by market'), stage = log.getByLabel('Filter by stage');
    await market.selectOption('SPY');
    await expect(rows).toHaveCount(2);
    const ranking = rows.filter({hasText:'Market ranking'});
    await expect(ranking.getByText('Blocked', {exact:true})).toBeVisible();
    await expect(ranking).toContainText('Another market ranked first');
    const selected = rows.filter({hasText:'Contract selection'});
    await expect(selected.getByText('Selected', {exact:true})).toBeVisible();
    await selected.locator('summary').click();
    await expect(selected.locator('.eval-counts dd')).toHaveText(['4','3','2','1','2']);
    await expect(selected.locator('.eval-rules').first()).toContainText('Strike outside search range');
    const checks = selected.getByRole('heading', {name:'Quote and risk checks'}).locator('..');
    await expect(checks.locator('dd')).toHaveText(['1','1','1']);
    await expect(checks).toContainText('One contract can fail several checks.');
    const premium = selected.getByRole('heading', {name:'Lowest fresh executable premium'}).locator('..');
    await expect(premium).toContainText(cheapest);
    await expect(premium).toContainText('$10.00 per contract');
    await expect(premium).toContainText('Dollar spread above limit');
    const spread = selected.getByRole('heading', {name:'Tightest spread within premium and cash limits'}).locator('..');
    await expect(spread).toContainText(tightest);
    await expect(spread).toContainText('$0.01 per share');
    await expect(spread).toContainText('Contract premium $50.00');
    await expect(selected.locator('.eval-examples li')).toHaveCount(3);
    await expect(selected.locator('.eval-examples')).toContainText('Quote age 2 s');
    await expect(selected.locator('.eval-examples')).toContainText('Missing quote');
    await expect(selected).toContainText('Premium cap $60.00 per contract');
    for (const width of [1440,768,390,320]) {
      await page.setViewportSize({width,height:950});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
    await stage.selectOption('quote_fetch');
    await expect(log.getByText('No matching entry decisions')).toBeVisible();
    await market.selectOption('IWM');
    await expect(rows).toHaveCount(1);
    await expect(rows).toContainText('Option quotes were unavailable.');
    await page.reload(); await activity.click();
    await expect(market).toHaveValue('IWM'); await expect(stage).toHaveValue('quote_fetch');
    await market.selectOption('QQQ'); await stage.selectOption('contract_selection');
    await expect(rows).toHaveCount(1);
    await expect(rows).toContainText('No fresh executable quotes for 1 eligible contract.');
    await rows.locator('summary').click();
    await expect(rows).toContainText('No fresh executable quote within both limits.');
    await page.getByRole('button', {name:'Backtests',exact:true}).click();
    await page.getByText('Contract evaluations · 2', {exact:true}).click();
    const replay = page.locator('.replay-evaluations[open]');
    await expect(replay).toContainText('Contract selected in 1 · No qualifying contract in 1');
    await expect(replay).toContainText('Eligible contract observations 4 · Rejected by quote or risk checks 3');
    await expect(replay).toContainText('Market ranking · Blocked');
    await expect(replay).toContainText('Quote request · Unavailable');
  } finally { await page.request.post('/__test/entry-activity', {data:{seed:false}}); }
});

test('operational descriptions retain nonempty status, ranking, quality and recovery context', async ({page}) => {
  await page.addInitScript(() => {
    const Base=window.EventSource;
    window.EventSource=class extends Base {
      constructor(url:string) {
        super(url);
        let handler:((event:MessageEvent)=>void)|null=null;
        Object.defineProperty(this,'onmessage',{get:()=>handler,set:value=>{handler=value;}});
        this.addEventListener('message',event=>{
          const data=JSON.parse(event.data),created_at=new Date().toISOString();
          data.operational_events=[
            {id:1,kind:'order_terminal',created_at,payload:{symbol:'SPY fixture',reason:'',status:'canceled'}},
            {id:2,kind:'setup_ranking',created_at,payload:{selected:'QQQ',reason:''}},
            {id:3,kind:'exit_quote_fallback',created_at,payload:{symbol:'IWM fixture',quality:'real'}},
            {id:4,kind:'unknown_order_recovered',created_at,payload:{reason:'',action:'absence verified',client_id:'recovery-fixture'}},
            {id:5,kind:'external_close_imported',created_at,payload:{broker_id:'close-fixture'}},
          ];
          handler?.(new MessageEvent('message',{data:JSON.stringify(data)}));
        });
      }
    };
  });
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button',{name:'Open trading desk'}).click();
  await page.getByRole('button',{name:'Activity',exact:true}).click();
  const panel=page.locator('section',{has:page.getByRole('heading',{name:'Operational diagnostics',exact:true})});
  await expect(panel.getByText('SPY fixture · canceled',{exact:true})).toBeVisible();
  await expect(panel.getByText('QQQ',{exact:true})).toBeVisible();
  await expect(panel.getByText('IWM fixture · real',{exact:true})).toBeVisible();
  await expect(panel.getByText('absence verified · recovery-fixture',{exact:true})).toBeVisible();
  await expect(panel.getByText('close-fixture',{exact:true})).toBeVisible();
});
