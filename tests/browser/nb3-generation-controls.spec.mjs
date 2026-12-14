import { test, expect } from '@playwright/test';
import { createHmac, randomUUID } from 'node:crypto';

const USER_ID = 'e33e1832-9e29-427f-af61-796b842a4b37';

test('Nano Banana 3 generation controls submit custom transparent grounded images through Django', async ({ page, context, baseURL }, testInfo) => {
  const payload = Buffer.from(JSON.stringify({ uid: USER_ID, ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  const signature = createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url');
  await context.addCookies([{ name: 'veevee_session', value: `${payload}.${signature}`, url: baseURL }]);
  await page.goto('/');
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible();
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Image', exact: true }).click();
  const picker = page.getByRole('button', { name: /^Model:/ });
  await picker.click();
  await page.getByRole('menuitem', { name: /^Nano Banana 3(?:\s|$)/ }).click();
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByRole('button', { name: '8K', exact: true })).toBeVisible();
  await page.getByRole('button', { name: '8K', exact: true }).click();
  await page.getByLabel('Thinking', { exact: true }).selectOption('HIGH');
  await page.getByLabel('Search grounding', { exact: true }).selectOption('webAndImage');
  await page.getByRole('button', { name: 'Transparent', exact: true }).click();
  await page.getByLabel('Custom pixel dimensions', { exact: true }).check();
  await page.getByLabel('Image width', { exact: true }).fill('1920');
  await page.getByLabel('Image height', { exact: true }).fill('1080');
  await expect(page.getByLabel('File format', { exact: true })).toHaveValue('png');
  await page.screenshot({ path: testInfo.outputPath('nb3-generation-controls.png') });
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.locator('textarea').first().fill(`Teapot product cutout ${randomUUID().slice(0, 8)}`);
  const accepted = page.waitForResponse(response => response.url().endsWith('/api/generate/image') && response.request().method() === 'POST');
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok()).toBeTruthy();
  expect(response.request().postDataJSON()).toMatchObject({ model: 'Nano Banana 3', resolution: '8K', imageBackground: 'transparent',
    imageGenerationOptions: { dimensions: { width: 1920, height: 1080 }, thinkingLevel: 'HIGH', search: 'webAndImage', format: 'png' } });
  expect(await response.json()).toMatchObject({ imageGenerationOptions: { background: 'transparent', dimensions: { width: 1920, height: 1080 } } });
});
