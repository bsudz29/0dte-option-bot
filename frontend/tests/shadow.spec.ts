import { expect, test } from '@playwright/test';

test('paired trail study shows coverage, frozen rules and held-out results without trading controls', async ({page}) => {
  test.setTimeout(60000);
  async function seed(mode: string) {
    const response = await page.request.post('/__test/shadow', {data: {mode}});
    expect(response.ok()).toBe(true);
  }
  await seed('disabled');
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name: 'Open trading desk'}).click();
  const navigation = page.getByRole('navigation', {name: 'Main navigation'});
  const tab = navigation.getByRole('button', {name: 'Experiment', exact: true});
  await tab.click();
  const main = page.getByRole('main');
  const state = main.getByRole('region', {name: 'Experiment status'});
  await expect(state.getByText('Disabled', {exact:true})).toBeVisible();
  await expect(main.getByRole('button', {name: /pause|resume|flatten/i})).toHaveCount(0);
  const settings = (await (await page.request.get('/api/status')).json()).settings;
  try {
    await seed('waiting');
    await expect(state.getByText('Waiting', {exact:true})).toBeVisible();
    const progress = main.getByRole('region', {name:'Independent paired sessions'});
    await expect(progress.getByText('0 / 20', {exact:true})).toBeVisible();
    await expect(main.getByText('P&L withheld until the first valid pair closes.')).toBeVisible();
    const schedule = main.getByRole('region', {name: 'Session results'});
    await expect(schedule.locator('details')).toHaveCount(20);
    await expect(schedule.getByText('Nov 23, 2026', {exact:true})).toBeVisible();
    await seed('collecting');
    await expect(state.getByText('Collecting', {exact:true})).toBeVisible();
    await expect(schedule.locator('details').first()).toContainText('Collecting');
    await seed('amended');
    await expect(main.getByRole('note')).toContainText('Ranking now waits up to 10 seconds.');
    await expect(main.getByRole('note')).toContainText('excluded from paired results');
    await seed('recovery');
    await expect(main.getByRole('note')).toHaveCount(2);
    await expect(main.getByRole('note').filter({hasText:'Feed and recording recovery amended'})).toContainText('Earlier incomplete sessions remain excluded.');
    await expect(main.getByRole('note').filter({hasText:'Entry timing amended'})).toContainText('risk settings and scheduled dates are unchanged');
    await seed('quote_recovery');
    await expect(main.getByRole('note')).toHaveCount(3);
    await expect(main.getByRole('note').filter({hasText:'Exit quote policy amended'})).toContainText('indicative fallback quotes cannot drive exits');
    const recorder = main.getByRole('region', {name:'Daily recording status'});
    await expect(recorder).toContainText('Recorder current');
    await expect(recorder).toContainText('Queue 0 · Dropped 0 · Write failures 0');
    const logged = schedule.locator('details').first();
    await logged.locator('summary').click();
    await expect(logged).toContainText('Recorded simulation trades · 5%: 12 · 8%: 10');
    await expect(logged).toContainText('198 / 355');
    await expect(logged).toContainText('197 / 355');
    await expect(logged).toContainText('Primary feed gap earlier in this session');
    await expect(logged.getByRole('table')).toHaveCount(0);
    await logged.locator('summary').click();
    await seed('stale');
    await expect(state.getByText('Updates stale', {exact:true})).toBeVisible();
    await seed('incomplete');
    await expect(state.getByText('Incomplete coverage', {exact:true})).toBeVisible();
    await expect(progress.getByText('1 / 20', {exact:true})).toBeVisible();
    await expect(progress.getByText('0 valid pairs', {exact:true})).toBeVisible();
    await progress.locator('summary').click();
    await expect(progress.getByText(/Missing opening bars for QQQ/)).toBeVisible();
    const first = schedule.locator('details').first();
    await first.locator('summary').click();
    await expect(first.getByText('P&L withheld for both trails because session coverage is incomplete.')).toBeVisible();
    await expect(first.getByRole('table')).toHaveCount(0);
    await seed('completed');
    await expect(state.getByText('Completed', {exact:true})).toBeVisible();
    await expect(progress.getByText('20 / 20', {exact:true})).toBeVisible();
    await expect(progress.getByText('10 of 10 valid', {exact:true})).toHaveCount(2);
    const table = main.getByRole('table', {name:'Cumulative simulated results'});
    await expect(table.getByRole('row', {name:/Net P&L/}).locator('td')).toHaveText(['$40.00','-$20.00']);
    await expect(table.getByRole('row', {name:/Win rate/}).locator('td')).toHaveText(['50.0%','33.3%']);
    await expect(table.getByRole('row', {name:/Average hold/}).locator('td')).toHaveText(['1m 10s','2m 10s']);
    const heldout = main.getByRole('heading',{name:'Held-out comparison'}).locator('..');
    await expect(heldout).toContainText('-$3.00');
    await expect(heldout).toContainText('Candidate max drawdown was larger.');
    await expect(first.getByRole('row',{name:/Net P&L/}).locator('td')).toHaveText(['$2.00','-$1.00']);
    const frozen = main.locator('details').filter({has:page.locator('summary', {hasText:'Frozen rules'})});
    await frozen.locator('summary').click();
    await expect(frozen).toContainText('SPY / QQQ');
    await expect(frozen).toContainText('$249.68');
    await expect(frozen).toContainText('250 ms');
    for (const width of [1440, 1024, 911, 768, 390, 320]) {
      await page.setViewportSize({width, height:900});
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      for (const button of await navigation.getByRole('button').all()) {
        const bounds = await button.boundingBox();
        expect(bounds!.x).toBeGreaterThanOrEqual(0);
        expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(width);
      }
    }
    await page.reload();
    await tab.click();
    await expect(table).toBeVisible();
    await seed('partial_final');
    await expect(heldout.getByText('Withheld', {exact:true})).toBeVisible();
    await expect(heldout).toContainText('9 of 10 held-out pairs met coverage.');
    await expect(progress.getByText('19 valid pairs', {exact:true})).toBeVisible();
    expect((await (await page.request.get('/api/status')).json()).settings).toEqual(settings);
  } finally { await seed('disabled'); }
});
