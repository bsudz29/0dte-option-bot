import {expect, Page, test} from './fixtures';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button', {name:'Open trading desk'}).click();
  await expect(page.locator('.connection-text')).toHaveText('Desk connected');
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
}

async function pauseFixture(page: Page) {
  const {csrf} = await (await page.request.get('/api/session')).json();
  const id = await page.evaluate(()=>crypto.randomUUID());
  expect((await page.request.post('/api/commands', {headers:{'X-CSRF-Token':csrf}, data:{id, kind:'pause'}})).status()).toBe(202);
  await expect(page.getByRole('button', {name:'Resume bot', exact:true})).toBeEnabled();
  return csrf;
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

test('a command lost before reaching the API can be retried without reloading or changing its ID', async ({page}) => {
  const attempts: {id:string; kind:string}[] = [];
  await page.route('**/api/commands', async route => {
    attempts.push(route.request().postDataJSON());
    if (attempts.length === 1) return route.fulfill({status:503, json:{detail:'Proxy unavailable'}});
    const response = await route.fetch();
    // Model the original request arriving after the retry has already been accepted.
    const {csrf} = await (await page.request.get('/api/session')).json();
    expect((await page.request.post('/api/commands', {headers:{'X-CSRF-Token':csrf}, data:attempts[0]})).status()).toBe(202);
    await route.fulfill({response});
  });
  await signIn(page);
  await page.getByRole('button', {name:/^(Pause entries|Resume bot)$/}).click();
  const recovery = page.getByRole('region', {name:'Unconfirmed requests'});
  await expect(recovery).toBeVisible();
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeDisabled();
  expect(attempts).toHaveLength(1);
  await expect(page.getByRole('button', {name:'Flatten & pause'})).toBeEnabled();
  await recovery.getByRole('button', {name:/Retry (pause|resume) request/}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  expect(attempts).toHaveLength(2);
  expect(attempts[1]).toEqual(attempts[0]);
  const snapshot = await (await page.request.get('/api/status')).json();
  expect(snapshot.commands.filter((row: {id:string})=>row.id===attempts[0].id)).toHaveLength(1);
  await expect(recovery).toHaveCount(0);
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
});

test('recovering settings preserves edits made after the original request and does not submit them', async ({page}) => {
  const attempts: unknown[] = [];
  await page.route('**/api/settings', async route => {
    attempts.push(route.request().postDataJSON());
    if (attempts.length === 1) return route.fulfill({status:503, json:{detail:'Proxy unavailable'}});
    await route.continue();
  });
  await signIn(page);
  await page.getByRole('button', {name:'Strategy', exact:true}).click();
  const cooldown = page.getByLabel('Entry cooldown');
  const edited = await cooldown.inputValue();
  const original = edited === '2' ? '3' : '2';
  await cooldown.fill(original);
  await page.getByRole('button', {name:'Save settings', exact:true}).click();
  const retry = page.getByRole('button', {name:'Retry settings request', exact:true});
  await expect(retry).toBeEnabled();
  await cooldown.fill(edited);
  await retry.click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  await expect(page.getByRole('button', {name:'Save settings', exact:true})).toBeEnabled();
  await expect(cooldown).toHaveValue(edited);
  await expect(page.getByText('You have unsaved edits.', {exact:true})).toBeVisible();
  const snapshot = await (await page.request.get('/api/status')).json();
  expect(snapshot.settings.cooldown_minutes).toBe(Number(original));
  expect(attempts[1]).toEqual(attempts[0]);
});

test('a settings request lost before the API retries its exact original payload and clears saved edits', async ({page}) => {
  const attempts: unknown[] = [];
  await page.route('**/api/settings', async route => {
    attempts.push(route.request().postDataJSON());
    if (attempts.length === 1) return route.fulfill({status:502, json:{detail:'Proxy unavailable'}});
    await route.continue();
  });
  await signIn(page);
  await page.getByRole('button', {name:'Strategy', exact:true}).click();
  const cooldown = page.getByLabel('Entry cooldown');
  const value = await cooldown.inputValue() === '2' ? '3' : '2';
  await cooldown.fill(value);
  await page.getByRole('button', {name:'Save settings', exact:true}).click();
  await page.getByRole('button', {name:'Retry settings request', exact:true}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  expect(attempts).toHaveLength(2);
  expect(attempts[1]).toEqual(attempts[0]);
  await expect(page.getByRole('button', {name:'Reset edits', exact:true})).toBeDisabled();
  await expect(cooldown).toHaveValue(value);
  await expect(page.getByText('You have unsaved edits.', {exact:true})).toHaveCount(0);
});

test('a lost successful settings response becomes clean when the saved settings arrive', async ({page}) => {
  await page.route('**/api/settings', async route => {
    await route.fetch();
    await route.abort('failed');
  });
  await signIn(page);
  await page.getByRole('button', {name:'Strategy', exact:true}).click();
  const cooldown = page.getByLabel('Entry cooldown');
  const value = await cooldown.inputValue() === '2' ? '3' : '2';
  await cooldown.fill(value);
  await page.getByRole('button', {name:'Save settings', exact:true}).click();
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  await expect(page.getByRole('button', {name:'Reset edits', exact:true})).toBeDisabled();
  await expect(cooldown).toHaveValue(value);
  await expect(page.getByText('Settings changed in another session. Reset edits to load the latest version.', {exact:true})).toHaveCount(0);
});

test('a permanently refused retry can be withdrawn and its delayed original cannot resume the bot', async ({page}) => {
  const attempts: {id:string; kind:string}[] = [];
  await page.route('**/api/commands', async route => {
    attempts.push(route.request().postDataJSON());
    await route.fulfill({status:attempts.length === 1 ? 503 : 422, json:{detail:'Submission unavailable'}});
  });
  await signIn(page);
  const csrf = await pauseFixture(page);
  await page.getByRole('button', {name:'Resume bot', exact:true}).click();
  await page.getByRole('button', {name:'Retry resume request', exact:true}).click();
  await expect(page.getByRole('status')).toContainText('remains unconfirmed');
  await page.getByRole('button', {name:'Withdraw resume request', exact:true}).click();
  await expect(page.getByRole('status')).toContainText('Request withdrawn');
  await expect(page.getByRole('region', {name:'Unconfirmed requests'})).toHaveCount(0);
  await expect(page.getByRole('button', {name:'Resume bot', exact:true})).toBeEnabled();
  expect((await page.request.post('/api/commands', {headers:{'X-CSRF-Token':csrf}, data:attempts[0]})).status()).toBe(409);
  expect((await (await page.request.get('/api/status')).json()).paused).toBe(true);
});

test('an unconfirmed Resume can be withdrawn while Flatten is awaiting acknowledgment', async ({page}) => {
  let resume: {id:string; kind:string}, flattenId = '', allowFlattenAck = false;
  await page.route('**/api/commands', async route => {
    const body = route.request().postDataJSON();
    if (body.kind === 'resume') {
      resume = body;
      return route.fulfill({status:503, json:{detail:'Unavailable'}});
    }
    flattenId = body.id;
    await route.continue();
  });
  await page.route('**/api/commands/*', async route => {
    if (route.request().url().endsWith(flattenId) && flattenId && !allowFlattenAck) {
      return route.fulfill({json:{id:flattenId, kind:'flatten', status:'queued', result:null}});
    }
    await route.continue();
  });
  await signIn(page);
  const csrf = await pauseFixture(page);
  await page.getByRole('button', {name:'Resume bot', exact:true}).click();
  const retry = page.getByRole('button', {name:'Retry resume request', exact:true});
  await expect(retry).toBeEnabled();
  await page.getByRole('button', {name:'Flatten & pause', exact:true}).click();
  await expect(retry).toBeDisabled();
  await page.getByRole('button', {name:'Withdraw resume request', exact:true}).click();
  await expect(page.getByRole('status')).toContainText('Request withdrawn');
  allowFlattenAck = true;
  await expect(page.getByRole('button', {name:'Resume bot', exact:true})).toBeEnabled({timeout:10000});
  expect((await page.request.post('/api/commands', {headers:{'X-CSRF-Token':csrf}, data:resume!})).status()).toBe(409);
  expect((await (await page.request.get('/api/status')).json()).paused).toBe(true);
});

test('withdrawal preserves an already accepted command until its real acknowledgment arrives', async ({page}) => {
  let original: {id:string; kind:string}, state = 'missing';
  await page.route('**/api/commands', async route => {
    original = route.request().postDataJSON();
    await route.fulfill({status:503, json:{detail:'Unavailable'}});
  });
  await page.route('**/api/commands/*', async route => {
    if (state === 'missing') return route.fulfill({status:404, json:{detail:'Not found'}});
    await route.fulfill({json:{...original!, status:state, result:'Applied by engine'}});
  });
  await page.route('**/api/commands/*/withdraw', async route => {
    state = 'queued';
    await route.fulfill({json:{...original!, status:'queued', result:null, withdrawn:false}});
  });
  await signIn(page);
  await page.getByRole('button', {name:/^(Pause entries|Resume bot)$/}).click();
  await page.getByRole('button', {name:/Withdraw (pause|resume) request/}).click();
  await expect(page.getByRole('status')).toContainText('already accepted and may still apply');
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeDisabled();
  state = 'applied';
  await expect(page.getByRole('status')).toContainText('Engine acknowledged', {timeout:10000});
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
});

test('a lost successful withdrawal response is resolved by lookup without reactivating the request', async ({page}) => {
  await page.route('**/api/commands', route => route.fulfill({status:503, json:{detail:'Unavailable'}}));
  await page.route('**/api/commands/*/withdraw', async route => {
    await route.fetch();
    await route.abort('failed');
  });
  await signIn(page);
  await page.getByRole('button', {name:/^(Pause entries|Resume bot)$/}).click();
  await page.getByRole('button', {name:/Withdraw (pause|resume) request/}).click();
  await expect(page.getByRole('status')).toContainText('Request withdrawn', {timeout:10000});
  await expect(page.getByRole('button', {name:/^(Pause entries|Resume bot)$/})).toBeEnabled();
  await expect(page.getByRole('region', {name:'Unconfirmed requests'})).toHaveCount(0);
});

test('withdrawal can beat an in-flight retry and its late refusal cannot restore pending state', async ({page}) => {
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;});
  let attempts = 0, retryStarted = false, lateStatus = 0;
  await page.route('**/api/commands', async route => {
    attempts++;
    if (attempts === 1) return route.fulfill({status:503, json:{detail:'Unavailable'}});
    retryStarted = true;
    await held;
    const response = await route.fetch();
    lateStatus = response.status();
    await route.fulfill({response});
  });
  await signIn(page);
  await pauseFixture(page);
  await page.getByRole('button', {name:'Resume bot', exact:true}).click();
  await page.getByRole('button', {name:'Retry resume request', exact:true}).click();
  await expect.poll(()=>retryStarted).toBe(true);
  const withdraw = page.getByRole('button', {name:'Withdraw resume request', exact:true});
  await expect(withdraw).toBeEnabled();
  await withdraw.click();
  await expect(page.getByRole('status')).toContainText('Request withdrawn');
  await expect(page.getByRole('button', {name:'Resume bot', exact:true})).toBeEnabled();
  release();
  await expect.poll(()=>lateStatus).toBe(409);
  await expect(page.getByRole('region', {name:'Unconfirmed requests'})).toHaveCount(0);
  await expect(page.getByRole('button', {name:'Resume bot', exact:true})).toBeEnabled();
  expect((await (await page.request.get('/api/status')).json()).paused).toBe(true);
});

test('withdrawing settings clears their submission marker and preserves later edits as stale', async ({page}) => {
  let original: {id:string} | undefined;
  await page.route('**/api/settings', async route => {
    if (!original) {
      original = route.request().postDataJSON();
      return route.abort('failed');
    }
    return route.continue();
  });
  await signIn(page);
  const initial = await (await page.request.get('/api/status')).json();
  try {
  await page.getByRole('button', {name:'Strategy', exact:true}).click();
  await page.getByLabel('Maximum position premium').fill('55');
  await page.getByRole('button', {name:'Save settings', exact:true}).click();
  await page.getByRole('button', {name:'Withdraw settings request', exact:true}).click();
  await expect(page.getByRole('status')).toContainText('Request withdrawn');
  await page.getByLabel('Maximum position premium').fill('56');
  const session = await (await page.request.get('/api/session')).json();
  const state = await (await page.request.get('/api/status')).json();
  await page.request.put('/api/settings', {headers:{'X-CSRF-Token':session.csrf}, data:{
    id:crypto.randomUUID(), expected_version:state.settings_revision,
    settings:{...state.settings,max_premium:55},
  }});
  await expect(page.getByText('Settings changed in another session. Reset edits to load the latest version.')).toBeVisible();
  await expect(page.getByLabel('Maximum position premium')).toHaveValue('56');
  await expect(page.getByRole('button', {name:'Save settings', exact:true})).toBeDisabled();
  } finally {
    const session = await (await page.request.get('/api/session')).json();
    const current = await (await page.request.get('/api/status')).json();
    await page.request.put('/api/settings', {headers:{'X-CSRF-Token':session.csrf},data:{
      id:crypto.randomUUID(),expected_version:current.settings_revision,settings:initial.settings,
    }});
    await expect.poll(async () => (await (await page.request.get('/api/status')).json()).settings.max_premium).toBe(initial.settings.max_premium);
  }
});

test('asynchronous settings rejection clears the submission marker and preserves later edits', async ({page}) => {
  let id = '';
  let release!: () => void;
  const rejected = new Promise<void>(resolve => {release=resolve;});
  await page.route('**/api/settings', async route => {
    id = route.request().postDataJSON().id;
    await route.fulfill({status:202,json:{id,kind:'settings',status:'queued'}});
  });
  await page.route('**/api/commands/*', async route => {
    await rejected;
    await route.fulfill({status:200,json:{id,kind:'settings',status:'rejected',result:'Test asynchronous rejection'}});
  });
  await signIn(page);
  const saved = (await (await page.request.get('/api/status')).json()).settings.max_premium;
  await page.getByRole('button', {name:'Strategy',exact:true}).click();
  const premium = page.getByLabel('Maximum position premium');
  await premium.fill(String(saved-5));
  await page.getByRole('button', {name:'Save settings',exact:true}).click();
  await expect.poll(()=>id.length).toBeGreaterThan(0);
  await premium.fill(String(saved-4));
  release();
  await expect(page.getByRole('status')).toContainText('Rejected: Test asynchronous rejection');
  await expect(premium).toHaveValue(String(saved-4));
  await expect(page.getByText('You have unsaved edits.',{exact:true})).toBeVisible();
  await premium.fill(String(saved));
  await expect(page.getByText('You have unsaved edits.',{exact:true})).toHaveCount(0);
  await expect(page.getByRole('button', {name:'Save settings',exact:true})).toBeDisabled();
});
