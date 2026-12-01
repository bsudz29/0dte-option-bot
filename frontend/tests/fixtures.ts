import {test as base} from '@playwright/test';
export {expect} from '@playwright/test';
export type {Page, BrowserContext} from '@playwright/test';

export const test = base.extend<{isolatedServer: void}>({
  isolatedServer: [async ({request}, use) => {
    const reset = async () => {
      const response = await request.post('/__test/reset');
      if (!response.ok()) throw new Error('Browser fixture reset failed');
    };
    await reset();
    try {await use();} finally {await reset();}
  }, {auto:true}],
});
