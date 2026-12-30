import { expect, test } from '@playwright/test';

import { mockBackend } from './backend';

test('lists USB media and safely ejects it after confirmation', async ({
  page,
}) => {
  const backend = await mockBackend(page);
  await page.goto('/#/settings');
  await expect(page.locator('#settings')).toBeVisible();

  const header = page.getByRole('button', {
    exact: true,
    name: 'USB Storage',
  });
  if (await header.getAttribute('aria-expanded') === 'false') {
    await header.click();
  }
  await expect(page.getByText('MUSIC', { exact: true })).toBeVisible();
  expect(backend.subscribedTopics.has('usb.storage')).toBe(true);

  await page.getByRole('button', {
    name: 'Safely eject MUSIC',
  }).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.getByRole('button', { exact: true, name: 'Eject' }).click();

  await expect.poll(() => backend.rpcCalls.some(
    call => call.method === 'unmount' && call.kwargs?.uuid === 'ABCD-1234',
  )).toBe(true);
  await expect(page.getByRole('dialog')).toBeHidden();
  await expect(page.getByText('MUSIC', { exact: true })).toBeHidden();
});
