import {expect, Page, test} from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name:'Open trading desk'}).click();
  await expect(page.locator('.connection-text')).toHaveText('Desk connected');
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
}

test('acknowledgments resolve by ID even when the stream never contains the command', async ({page}) => {
  await page.addInitScript(() => {
    const Base = window.EventSource;
    window.EventSource = class extends Base {
      constructor(url: string) {
        super(url);
        let handler: ((event: MessageEvent) => void) | null = null;
        Object.defineProperty(this, 'onmessage', {get:()=>handler, set:value=>{handler=value;}});
        this.addEventListener('message', event => {
          const snapshot = JSON.parse(event.data); snapshot.commands = [];
          handler?.(new MessageEvent('message', {data:JSON.stringify(snapshot)}));
        });
      }
    };
  });
  let lookups = 0;
  await page.route('**/api/commands/*', async route => {
    lookups++;
    if (lookups === 1) return route.fulfill({status:503, json:{detail:'Temporary failure'}});
    await route.continue();
  });
  await signIn(page);
  await page.getByRole('button', {name:/^(Pause entries|Resume bot)$/}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
  expect(lookups).toBeGreaterThan(1);
});

test('unconfirmed commands never lock Flatten, retries retain its ID, and sign-out clears pending state', async ({page}) => {
  test.setTimeout(45000);
  const sent: {id:string; kind:string}[] = [];
  await page.route('**/api/commands', async route => {
    const command = route.request().postDataJSON(); sent.push(command);
    await route.fulfill({status:202, json:{...command, status:'queued'}});
  });
  await page.route('**/api/commands/*', route => route.fulfill({status:503, json:{detail:'Unavailable'}}));
  await signIn(page);
  await page.getByRole('button', {name:/^(Pause entries|Resume bot)$/}).click();
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeDisabled();
  await expect(page.getByRole('status')).toContainText('Command acknowledgment delayed', {timeout:22000});
  const flatten = page.getByRole('button', {name:'Flatten & pause'});
  await expect(flatten).toBeEnabled();
  await flatten.click();
  await expect(flatten).toBeEnabled();
  await flatten.click();
  await expect.poll(()=>sent.length).toBe(3);
  expect(sent[1].kind).toBe('flatten');
  expect(sent[2].id).toBe(sent[1].id);
  await page.getByRole('button', {name:'Sign out'}).click();
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name:'Open trading desk'}).click();
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
});

test('a lost submission response is resolved by its original command ID', async ({page}) => {
  let submitted = '';
  await page.route('**/api/commands', async route => {
    submitted = route.request().postDataJSON().id;
    await route.fetch();
    await route.abort('failed');
  });
  const lookedUp: string[] = [];
  await page.route('**/api/commands/*', async route => {
    lookedUp.push(route.request().url().split('/').at(-1)!);
    await route.continue();
  });
  await signIn(page);
  await page.getByRole('button', {name:/^(Pause entries|Resume bot)$/}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  expect(lookedUp).toContain(submitted);
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
});

test('Flatten remains available while a settings submission is in flight', async ({page}) => {
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;});
  let settingsStarted = false;
  await page.route('**/api/settings', async route => {
    settingsStarted = true;
    await held;
    await route.fulfill({status:422, json:{detail:'Test validation refusal'}});
  });
  let flattened = false;
  await page.route('**/api/commands', async route => {
    const body = route.request().postDataJSON();
    flattened = body.kind === 'flatten';
    await route.fulfill({status:202, json:{...body, status:'queued'}});
  });
  await page.route('**/api/commands/*', route => route.fulfill({status:503, json:{detail:'Unavailable'}}));
  await signIn(page);
  await page.getByRole('button', {name:'Strategy', exact:true}).click();
  await page.getByLabel('Entry cooldown').fill('2');
  await page.getByRole('button', {name:'Save settings'}).click();
  await expect.poll(()=>settingsStarted).toBe(true);
  const flatten = page.getByRole('button', {name:'Flatten & pause'});
  await expect(flatten).toBeEnabled();
  await flatten.click();
  await expect.poll(()=>flattened).toBe(true);
  release();
  await expect(page.getByRole('status')).toContainText('Test validation refusal');
});

test('a refused command does not leave normal controls waiting for a nonexistent acknowledgment', async ({page}) => {
  await page.route('**/api/commands', route => route.fulfill({status:409, json:{detail:'Queue full'}}));
  await signIn(page);
  const normal = page.getByRole('button', {name:/^(Pause entries|Resume bot)$/});
  await normal.click();
  await expect(page.getByRole('status')).toContainText('Queue full');
  await expect(normal).toBeEnabled();
  await expect(page.getByRole('button', {name:'Flatten & pause'})).toBeEnabled();
});
