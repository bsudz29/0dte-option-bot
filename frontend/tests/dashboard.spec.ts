import { test, expect, Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name: 'Open trading desk'}).click();
  await expect(page.getByRole('heading', {name: 'Trading overview'})).toBeVisible();
  await expect(page.getByText('Desk connected')).toBeVisible();
  await expect(page.getByText('No daily trade-count limit', {exact: true})).toBeVisible();
}

test('sign in, navigation, saved settings, acknowledgments, and sign out', async ({page}) => {
  const errors: string[] = []; page.on('pageerror', e => errors.push(e.message));
  await signIn(page);
  await page.getByRole('button', {name: 'Strategy', exact: true}).click();
  await expect(page.getByLabel('Maximum entries per day')).toHaveCount(0);
  await expect(page.getByText('One contract at a time · Unlimited daily entries · Daily loss trigger applies')).toBeVisible();
  await page.getByRole('radio', {name: 'Probable + breakout'}).check();
  await expect(page.getByLabel('Require aligned trend, VWAP, and EMAs')).toBeChecked();
  await page.getByLabel('Distance below highest bid').fill('8');
  await page.getByLabel('Maximum distance from spot').fill('10');
  await page.getByRole('button', {name: 'Save settings'}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout: 10000});
  await page.reload();
  await page.getByRole('button', {name: 'Strategy', exact: true}).click();
  await expect(page.getByRole('radio', {name: 'Probable + breakout'})).toBeChecked();
  await expect(page.getByLabel('Distance below highest bid')).toHaveValue('8');
  await expect(page.getByLabel('Maximum distance from spot')).toHaveValue('10');
  await expect(page.getByLabel('Require aligned trend, VWAP, and EMAs')).toBeChecked();
  await page.getByRole('button', {name: 'Activity', exact: true}).click();
  await expect(page.getByRole('heading', {name: 'Command acknowledgments'})).toBeVisible();
  await page.getByRole('button', {name: 'Sign out'}).click();
  await expect(page.getByLabel('Dashboard password')).toBeVisible();
  expect(errors).toEqual([]);
});

test('conflicting original bias is blocked, aligned bias passes, and stale data is explicit', async ({page}) => {
  await signIn(page);
  await page.request.post('/__test/bias-case', {data: {case: 'conflict'}});
  const panel = page.locator('.bias-panel');
  await expect(panel.getByText('Mixed signals', {exact: true})).toBeVisible({timeout: 10000});
  await expect(panel.getByText('Long · Probable (3/4)', {exact: true})).toBeVisible();
  await panel.locator('summary').click();
  await expect(panel.getByText('Fail', {exact: true})).toHaveCount(4);
  await expect(panel.getByText('Falling', {exact: true})).toBeVisible();
  await page.setViewportSize({width: 390, height: 1000});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.setViewportSize({width: 1440, height: 1100});
  await page.screenshot({path: '../artifacts/alignment-conflict.png'});
  await page.request.post('/__test/bias-case', {data: {case: 'aligned'}});
  await expect(panel.getByText('Aligned Long bias', {exact: true})).toBeVisible({timeout: 10000});
  await expect(panel.getByText('Pass', {exact: true})).toHaveCount(4);
  await page.request.post('/__test/bias-case', {data: {case: 'vwap_warming'}});
  await expect(panel.getByText('Checking alignment', {exact: true})).toBeVisible({timeout: 10000});
  await expect(panel.getByText('Warming up session VWAP (insufficient same-session samples for slope)', {exact: true})).toBeVisible();
  await page.request.post('/__test/bias-case', {data: {case: 'stale'}});
  await expect(panel.getByText('No fresh signal', {exact: true})).toBeVisible({timeout: 10000});
  await expect(panel.getByText('Stale candle', {exact: true})).toBeVisible();
});

test('forming trade samples move the chart without changing closed-candle bias', async ({page}) => {
  await signIn(page);
  await page.request.post('/__test/bias-case', {data: {case: 'aligned'}});
  await page.request.post('/__test/live-quote', {data: {price: 718.25}});
  await expect(page.locator('.price')).toContainText('$718.25', {timeout: 10000});
  await expect(page.getByText('Forming · sampled trades', {exact: true})).toBeVisible();
  await expect(page.locator('.chart-readout')).toContainText('C 718.25');
  const bias = await page.locator('.indicator-reference').innerText();
  await page.request.post('/__test/live-quote', {data: {price: 717.75}});
  await expect(page.locator('.price')).toContainText('$717.75', {timeout: 10000});
  await expect(page.locator('.chart-readout')).toContainText('C 717.75');
  expect(await page.locator('.indicator-reference').innerText()).toBe(bias);
  await expect(page.locator('.chart-sampling-note')).toContainText('Signals use completed candles');
  const chart = page.getByRole('img', {name: /SPY one-minute candlestick chart/});
  await chart.focus();
  await chart.press('ArrowLeft');
  await expect(page.locator('.chart-readout')).toContainText('Vol 100K');
  await expect(page.locator('.chart-readout')).not.toContainText('Forming');
  await chart.press('Escape');
  await expect(page.locator('.chart-readout')).toContainText('C 717.75');
  await expect(page.locator('.chart-readout')).not.toContainText('Vol');
  await page.screenshot({path: '../artifacts/forming-candle.png'});
});

test('open position retains exit settings across edits and browser reload', async ({page}) => {
  await signIn(page);
  await page.request.post('/__test/position');
  await expect(page.getByText('1 contract', {exact: true})).toBeVisible({timeout: 10000});
  await page.getByRole('button', {name: 'Strategy', exact: true}).click();
  const original = await page.getByLabel('Distance below highest bid').inputValue();
  await page.getByLabel('Distance below highest bid').fill(original === '7' ? '6' : '7');
  await page.getByRole('button', {name: 'Save settings'}).click();
  await expect(page.getByRole('status')).toContainText('next position', {timeout: 10000});
  await expect(page.getByText('Open trade settings stay locked')).toBeVisible();
  await page.reload();
  await expect(page.getByText('1 contract', {exact: true})).toBeVisible();
  await page.request.post('/__test/close');
});

test('backtests queue in the separate worker and expose pending state', async ({page}) => {
  await signIn(page);
  await page.getByRole('button', {name: 'Backtests', exact: true}).click();
  await expect(page.getByRole('combobox', {name: 'Dataset', exact: true})).toHaveValue('signal-fixture.jsonl');
  await page.getByRole('button', {name: 'Run backtest'}).click();
  await expect(page.getByText('Waiting for the separate backtest worker.')).toBeVisible({timeout: 10000});
  await expect(page.getByRole('button', {name: 'Run backtest'})).toBeDisabled();
  await page.getByRole('button', {name: 'Cancel queued job'}).click();
  await expect(page.getByRole('button', {name: 'Run backtest'})).toBeEnabled({timeout: 10000});
});

test('responsive desk has no horizontal overflow and controls remain reachable', async ({page}) => {
  await signIn(page);
  for (const width of [1440, 1024, 768, 390, 320]) {
    await page.setViewportSize({width, height: 1000});
    await expect(page.getByRole('button', {name: 'Flatten & pause'})).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.getByRole('button', {name: 'Strategy', exact: true}).click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.getByRole('button', {name: 'Overview', exact: true}).click();
  }
  await page.setViewportSize({width: 1440, height: 1100});
  await page.screenshot({path: '../artifacts/dashboard-desktop.png', fullPage: true});
  await page.setViewportSize({width: 390, height: 844});
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await page.screenshot({path: '../artifacts/dashboard-mobile.png'});
});

test('watchlist settings persist and chart selection stays separate from shared risk', async ({page}) => {
  await signIn(page);
  await page.getByRole('button', {name: 'Strategy', exact: true}).click();
  await page.getByRole('checkbox', {name: 'Enable QQQ', exact: true}).check();
  await page.getByRole('checkbox', {name: 'Enable IWM', exact: true}).check();
  await page.getByRole('button', {name: 'Save settings'}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged');
  await page.getByRole('button', {name: 'Overview', exact: true}).click();
  const charts = page.getByRole('navigation', {name: 'Market charts'});
  await charts.getByRole('button', {name: /QQQ/}).click();
  await expect(page.getByText('Nasdaq-100 ETF', {exact: true})).toBeVisible();
  await expect(page.getByRole('img', {name: /QQQ one-minute candlestick chart/})).toBeVisible();
  const qqq = await page.locator('.price').innerText();
  await charts.getByRole('button', {name: /IWM/}).click();
  await expect(page.getByText('Russell 2000 ETF', {exact: true})).toBeVisible();
  await expect(page.getByRole('img', {name: /IWM one-minute candlestick chart/})).toBeVisible();
  expect(await page.locator('.price').innerText()).not.toBe(qqq);
  await page.setViewportSize({width: 320, height: 844});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.reload();
  await page.getByRole('button', {name: 'Strategy', exact: true}).click();
  for (const symbol of ['SPY', 'QQQ', 'IWM'])
    await expect(page.getByRole('checkbox', {name: 'Enable ' + symbol, exact: true})).toBeChecked();
  await expect(page.getByLabel('Daily loss trigger')).toHaveValue('20');
  await expect(page.getByLabel('Maximum position premium')).toHaveValue('60');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
