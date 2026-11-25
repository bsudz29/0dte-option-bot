import {expect, test} from '@playwright/test';

test('journal browses beyond 100 records, keeps older pages stable, and refreshes new rows', async ({page}) => {
  const rows = Array.from({length:125},(_,i)=>({id:'record-'+String(i).padStart(3,'0'),payload:{
    id:'record-'+String(i).padStart(3,'0'),symbol:'Record '+i,kind:'sample',entry_time:'2026-11-24T12:00:00Z',
    exit_time:'2026-11-24T12:01:00Z',entry_price:1,exit_price:1,pnl:0,reason:'Synthetic journal record'}}));
  let latest=rows;
  await page.route('**/api/journal?**',async route=>{
    const c=new URL(route.request().url()).searchParams.get('cursor');
    const offset=c ? Number(c.split(':')[0]) : 0, total=c ? Number(c.split(':')[1]) : latest.length;
    const collection=total===125?rows:latest;
    await route.fulfill({json:{items:collection.slice(offset,offset+50),total,limit:50,cursor:offset+':'+total,
      next_cursor:offset+50<total?(offset+50)+':'+total:null}});
  });
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button',{name:'Open trading desk'}).click();
  const journal=page.locator('.trade-journal');
  await expect(journal).toContainText('125 closed trades');
  await expect(journal).toContainText('Showing 1–50 of 125');
  await expect(journal.locator('tbody tr')).toHaveCount(50);
  await journal.getByRole('button',{name:'Older records'}).click();
  await expect(journal).toContainText('Showing 51–100 of 125');
  latest=[{...rows[0],id:'new',payload:{...rows[0].payload,id:'new',symbol:'New record'}},...rows];
  await journal.getByRole('button',{name:'Older records'}).click();
  await expect(journal).toContainText('Showing 101–125 of 125');
  await expect(journal.locator('tbody tr')).toHaveCount(25);
  await expect(journal.getByRole('button',{name:'Older records'})).toBeDisabled();
  await journal.getByRole('button',{name:'Newer records'}).click();
  await journal.getByRole('button',{name:'Newer records'}).click();
  await expect(journal).toContainText('Showing 1–50 of 125');
  await journal.getByRole('button',{name:'Refresh latest'}).click();
  await expect(journal).toContainText('126 closed trades');
  await expect(journal).toContainText('New record');
  await page.setViewportSize({width:320,height:900});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});


test('journal read errors remain retryable and do not look like an empty history', async ({page}) => {
  let failed=true;
  await page.route('**/api/journal?**', route=>failed
    ? route.fulfill({status:503,json:{detail:'Unavailable'}})
    : route.fulfill({json:{items:[],total:0,limit:50,cursor:'empty',next_cursor:null}}));
  await page.goto('/');
  await page.getByLabel('Dashboard password').fill('browser-test-password');
  await page.getByRole('button',{name:'Open trading desk'}).click();
  const journal=page.locator('.trade-journal');
  await expect(journal.getByRole('alert')).toContainText('Journal unavailable (503)');
  await expect(journal.getByText('No closed trades yet')).toHaveCount(0);
  failed=false;
  await journal.getByRole('button',{name:'Retry journal'}).click();
  await expect(journal.getByText('No closed trades yet')).toBeVisible();
  await expect(journal.getByRole('alert')).toHaveCount(0);
});
