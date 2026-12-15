import { test, expect } from '@playwright/test';
import { createHmac, randomUUID } from 'node:crypto';
import sharp from 'sharp';

// The NB3 mask editor's display and uploaded-mask handling, as an artist sees them in the real app.
const USER_ID = 'e33e1832-9e29-427f-af61-796b842a4b37';

async function signIn(page, context, baseURL) {
  const payload = Buffer.from(JSON.stringify({ uid: USER_ID, ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  const signature = createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url');
  await context.addCookies([{ name: 'veevee_session', value: `${payload}.${signature}`, url: baseURL }]);
  const projectLoaded = page.waitForResponse((response) => /\/api\/history\?projectId=[0-9a-f-]{36}&/.test(response.url()), { timeout: 0 });
  await page.goto('/', { timeout: 0 });
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible({ timeout: 0 });
  await projectLoaded;
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Image', exact: true }).click();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Nano Banana 3(?:\s|$)/ }).click();
}

async function stage(page, name, buffer) {
  await page.locator('input[type=file][multiple][accept="image/*,video/*,audio/*"]').setInputFiles({ name, mimeType: 'image/png', buffer });
  await expect(page.locator('[data-reference-id]')).toHaveCount(1, { timeout: 60000 });
}

async function openEditor(page) {
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.getByRole('button', { name: /Paint mask on reference/ }).click();
  const editor = page.getByRole('dialog', { name: 'Edit mask' });
  // Opening the editor closes the settings popover; wait so it cannot cover the canvas and swallow a stroke.
  await expect(page.locator('button', { hasText: 'Paint mask on reference' })).toHaveCount(0);
  await expect(editor.getByText(/640 × 640/)).toBeVisible();
  await expect(editor.getByRole('button', { name: 'Region 1', exact: true })).toBeVisible();
  return editor;
}

async function stroke(page, editor) {
  const box = await editor.locator('canvas').boundingBox();
  const hit = await page.evaluate(([x, y]) => { const el = document.elementFromPoint(x, y); return `${el?.tagName}.${el?.className}`; }, [box.x + box.width * 0.5, box.y + box.height * 0.5]);
  expect(hit, 'the canvas is the top element under the stroke').toMatch(/^CANVAS/);
  await page.mouse.move(box.x + box.width * 0.2, box.y + box.height * 0.5);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.8, box.y + box.height * 0.5, { steps: 10 });
  await page.mouse.up();
}

/** RGBA of the editor's display canvas at the centre of the stroke. */
const centrePixel = (editor) => editor.locator('canvas').evaluate((canvas) =>
  Array.from(canvas.getContext('2d').getImageData(canvas.width / 2, canvas.height / 2, 1, 1).data));

test.setTimeout(480000);

test('Erasing a stroke over a transparent reference leaves no stale tint on the mask display', async ({ page, context, baseURL }, testInfo) => {
  await signIn(page, context, baseURL);
  // A fully transparent 640x640 reference, like an earlier NB3 cut-out output.
  const transparent = await sharp({ create: { width: 640, height: 640, channels: 4, background: { r: 0, g: 0, b: 0, alpha: 0 } } }).png().toBuffer();
  await stage(page, `transparent-${randomUUID().slice(0, 6)}.png`, transparent);
  const editor = await openEditor(page);
  expect((await centrePixel(editor))[3]).toBe(0);

  await stroke(page, editor);
  const painted = await centrePixel(editor);
  expect(painted[3]).toBeGreaterThan(0);
  await page.screenshot({ path: testInfo.outputPath('09a-transparent-painted.png') });

  await editor.getByRole('button', { name: 'Eraser' }).click();
  await stroke(page, editor);
  await stroke(page, editor);
  // Erased pixels show the reference again (fully transparent), not a stacked leftover tint.
  expect(await centrePixel(editor)).toEqual([0, 0, 0, 0]);
  await page.screenshot({ path: testInfo.outputPath('09b-transparent-erased.png') });
});

test('An uploaded coloured mask is binarized by luminance, so dark colours stay preserved and bright colours are edited', async ({ page, context, baseURL }, testInfo) => {
  await signIn(page, context, baseURL);
  const base = await sharp({ create: { width: 640, height: 640, channels: 3, background: { r: 70, g: 120, b: 90 } } }).png().toBuffer();
  await stage(page, `base-${randomUUID().slice(0, 6)}.png`, base);
  const editor = await openEditor(page);

  // Three vertical bands: pure red (luminance 76 -> preserved), cyan (luminance 179 -> edited), pure blue (29 -> preserved).
  const band = (r, g, b) => sharp({ create: { width: 213, height: 640, channels: 3, background: { r, g, b } } }).png().toBuffer();
  const mask = await sharp({ create: { width: 640, height: 640, channels: 3, background: { r: 0, g: 0, b: 0 } } })
    .composite([{ input: await band(255, 0, 0), left: 0, top: 0 }, { input: await band(0, 255, 255), left: 213, top: 0 }, { input: await band(0, 0, 255), left: 426, top: 0 }])
    .png().toBuffer();
  const chooser = page.waitForEvent('filechooser');
  await editor.getByRole('button', { name: 'Upload mask PNG' }).click();
  await (await chooser).setFiles({ name: 'coloured-mask.png', mimeType: 'image/png', buffer: mask });
  await expect.poll(async () => (await centrePixel(editor))[0]).not.toBe(70);
  await page.screenshot({ path: testInfo.outputPath('10a-uploaded-coloured-mask.png') });
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await expect(editor).toBeHidden();

  await page.locator('textarea').first().fill(`Uploaded mask ${randomUUID().slice(0, 8)}`);
  const accepted = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
  await page.getByTestId('prompt-composer').getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok()).toBeTruthy();
  const sent = response.request().postDataJSON();
  expect(sent.imageMask.regions).toBeUndefined();
  const stored = await page.request.get(new URL(sent.imageMask.mask, baseURL).toString());
  expect(stored.ok()).toBeTruthy();
  const bytes = await stored.body();
  const { data, info } = await sharp(bytes).removeAlpha().raw().toBuffer({ resolveWithObject: true });
  const at = (x) => data[(320 * info.width + x) * info.channels];
  expect([info.width, info.height]).toEqual([640, 640]);
  expect({ red: at(100), cyan: at(320), blue: at(540) }).toEqual({ red: 0, cyan: 255, blue: 0 });
  await sharp(bytes).toFile(testInfo.outputPath('10b-submitted-mask.png'));
});
