import { test, expect } from './fixtures';

test('stream refusal reconnects promptly and optional settings retain normal validation', async ({page}) => {
  let refused = false;
  await page.route('**/api/events?*', async route => {
    if (!refused) {refused = true; return route.fulfill({status:429,json:{detail:'Too many dashboard connections'}});}
    return route.continue();
  });
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name:'Open trading desk'}).click();
  await expect(page.getByText('Desk connected')).toBeVisible({timeout:10000});
  await page.getByRole('button', {name:'Strategy',exact:true}).click();
  await page.getByLabel('Maximum daily entries').fill('7');
  await page.getByRole('button', {name:'Save settings',exact:true}).click();
  await expect.poll(async () => (await (await page.request.get('/api/status')).json()).settings.max_entries_per_day).toBe(7);
  await expect(page.getByText('You have unsaved edits.', {exact:true})).toHaveCount(0);
  await expect(page.getByLabel('Primary market')).toHaveValue('SPY');
  await page.getByLabel('Maximum daily entries').fill('');
  await page.getByRole('button', {name:'Save settings',exact:true}).click();
  await expect.poll(async () => (await (await page.request.get('/api/status')).json()).settings.max_entries_per_day).toBeNull();
});

test('sign out clears local state after the server session expires', async ({page}) => {
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name:'Open trading desk'}).click();
  await expect(page.getByRole('button', {name:'Sign out'})).toBeVisible();
  await page.route('**/api/logout', route => route.fulfill({status:401,json:{detail:'Session expired'}}));
  await page.getByRole('button', {name:'Sign out'}).click();
  await expect(page.getByLabel('Dashboard password')).toBeVisible();
});
