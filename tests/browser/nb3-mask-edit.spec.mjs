import { test, expect } from '@playwright/test';
import { createHmac, randomUUID } from 'node:crypto';

const USER_ID = 'e33e1832-9e29-427f-af61-796b842a4b37';

test('Nano Banana 3 manual mask edit paints a mask on a library image and submits it through Django', async ({ page, context, baseURL }, testInfo) => {
  const payload = Buffer.from(JSON.stringify({ uid: USER_ID, ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  const signature = createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url');
  await context.addCookies([{ name: 'veevee_session', value: `${payload}.${signature}`, url: baseURL }]);
  await page.goto('/');
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible();
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Image', exact: true }).click();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Nano Banana 3(?:\s|$)/ }).click();

  await page.getByRole('button', { name: /^All assets/ }).click();
  await page.locator('.media-card').first().click();
  await page.getByRole('button', { name: 'Edit with mask' }).click();
  const editor = page.getByRole('dialog', { name: 'Edit mask' });
  const canvas = editor.locator('canvas');
  await expect(editor.getByText('384 × 384')).toBeVisible();
  const box = await canvas.boundingBox();
  await page.mouse.move(box.x + box.width * 0.3, box.y + box.height * 0.5);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.7, box.y + box.height * 0.5, { steps: 8 });
  await page.mouse.up();
  await page.screenshot({ path: testInfo.outputPath('nb3-mask-painted.png') });
  await page.getByRole('button', { name: 'Apply mask' }).click();
  await expect(editor).toBeHidden();

  await expect(page.getByRole('button', { name: /^Model:.*Nano Banana 3/ })).toBeVisible();
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Edit mask', exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('nb3-mask-settings.png') });
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();

  await page.locator('textarea').first().fill(`Replace the masked stripe with a red ribbon ${randomUUID().slice(0, 8)}`);
  const accepted = page.waitForResponse(response => response.url().endsWith('/api/generate/image') && response.request().method() === 'POST');
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  const body = response.request().postDataJSON();
  testInfo.attach('request', { body: JSON.stringify(body, null, 2), contentType: 'application/json' });
  testInfo.attach('response', { body: await response.text(), contentType: 'application/json' });
  expect(response.ok()).toBeTruthy();
  expect(body).toMatchObject({ model: 'Nano Banana 3' });
  expect(body.imageMask?.baseImage).toBeTruthy();
  expect(body.imageMask?.mask).toBeTruthy();
});
