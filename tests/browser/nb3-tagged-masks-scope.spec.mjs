import { test, expect } from '@playwright/test';
import { writeFileSync } from 'node:fs';
import { createHmac, randomUUID } from 'node:crypto';
import sharp from 'sharp';
import { fixtureDatabase } from './fixture-db.mjs';

// Nano Banana 3 tagged masks: chain steps are summarized only beside steps in the same project, and Retry on a legacy
// (untagged) mask edit keeps its pre-tagging behaviour.
const ADMIN = 'e33e1832-9e29-427f-af61-796b842a4b37';
const FAKE = process.env.E2E_FAKE_PROVIDER_URL;
const NEEDS_FAKE = 'Tagged mask execution runs the real Gemini adapter against the fake provider server (--fake-providers).';
test.setTimeout(480000);

function sessionCookie(uid) {
  const payload = Buffer.from(JSON.stringify({ uid, ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  return `${payload}.${createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url')}`;
}

async function fakeImageRequests() {
  const state = await (await fetch(FAKE + '/state')).json();
  return state.image_requests.filter((request) => request.model === 'gemini-nano-banana-3');
}

const dataUrl = async (image) => 'data:image/png;base64,' + (await image.png().toBuffer()).toString('base64');
const halfMask = (left) => dataUrl(sharp({ create: { width: 640, height: 640, channels: 3, background: '#000' } })
  .composite([{ input: { create: { width: 320, height: 640, channels: 3, background: '#fff' } }, left, top: 0 }]));

test('A chain step moved into a project the viewer cannot see is not summarized beside the visible step', async ({ browser, baseURL }, testInfo) => {
  test.skip(!FAKE, NEEDS_FAKE);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  const shared = randomUUID(), hidden = randomUUID(), viewer = randomUUID();
  await db`INSERT INTO projects (id,name,created_by,created_at,updated_at,access) VALUES (${shared},${'Shared ' + shared.slice(0, 6)},${ADMIN},1,1,'all')`;
  await db`INSERT INTO projects (id,name,created_by,created_at,updated_at,access) VALUES (${hidden},${'Hidden ' + hidden.slice(0, 6)},${ADMIN},1,1,'users')`;
  await db`INSERT INTO users (id, email, password_hash, password_salt, created_at, name, role, is_active, auth_version)
    VALUES (${viewer}, ${`viewer-${viewer.slice(0, 8)}@example.test`}, 'unused', 'unused', 1, 'Scope viewer', 'user', true, 0)`;

  const admin = await browser.newContext();
  await admin.addCookies([{ name: 'veevee_session', value: sessionCookie(ADMIN), url: baseURL }]);
  const base = await dataUrl(sharp({ create: { width: 640, height: 640, channels: 3, background: { r: 70, g: 120, b: 90 } } }));
  const created = await admin.request.post('/api/generate/image', { headers: { Origin: baseURL }, data: {
    model: 'Nano Banana 3', prompt: `Loft ${randomUUID().slice(0, 8)}`, aspectRatio: '1:1', resolution: '1K', projectId: shared,
    imageMask: { baseImage: base, regions: [
      { tag: 'Jacket', instruction: 'Secret jacket instruction', mask: await halfMask(0) },
      { tag: 'Lamp', instruction: 'Make the lamp brass', mask: await halfMask(320) }] } } });
  expect(created.status()).toBe(200);
  const { id } = await created.json();
  const chain = async () => db`SELECT id, status, project_id FROM generations
    WHERE submission_input->'maskChain'->>'rootId' = ${id} ORDER BY created_at, id`;
  await expect.poll(async () => (await chain()).map((row) => row.status), { timeout: 90000 }).toEqual(['succeeded', 'succeeded']);
  const [first, second] = await chain();

  const list = async (context) => {
    const response = await context.request.get(`/api/history?projectId=${shared}&limit=50`);
    expect(response.status()).toBe(200);
    return (await response.json()).items;
  };
  // Before the move both steps live in the shared project and each one lists both.
  const beforeMove = (await list(admin)).find((item) => item.id === second.id);
  expect(beforeMove.maskSteps.map((step) => step.tag)).toEqual(['Jacket', 'Lamp']);

  const moved = await admin.request.post('/api/history/move', { headers: { Origin: baseURL }, data: {
    ids: [first.id], destination: { type: 'project_root', projectId: hidden }, idempotencyKey: randomUUID() } });
  expect(moved.status()).toBe(200);
  expect((await db`SELECT project_id FROM generations WHERE id = ${first.id}`)[0].project_id).toBe(hidden);

  // The viewer cannot see the hidden project; the visible step carries nothing of the moved step.
  const viewerContext = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await viewerContext.addCookies([{ name: 'veevee_session', value: sessionCookie(viewer), url: baseURL }]);
  await viewerContext.addInitScript((projectId) => {
    localStorage.setItem('veevee-draft-settings-v1', JSON.stringify({ activeProjectId: projectId }));
  }, shared);
  const hiddenList = await viewerContext.request.get(`/api/history?projectId=${hidden}&limit=50`);
  const items = await list(viewerContext);
  expect(items.map((item) => item.id)).not.toContain(first.id);
  const visible = items.find((item) => item.id === second.id);
  expect(visible.maskSteps.map((step) => step.id)).toEqual([second.id]);
  expect(visible.imageMask.regions.map((entry) => entry.tag)).toEqual(['Lamp']);
  // The row's own maskChain names its root (step 1's id) by design; the hidden step's tag, instruction and output do not appear.
  const [{ url: hiddenOutput }] = await db`SELECT url FROM generations WHERE id = ${first.id}`;
  expect(hiddenOutput).toBeTruthy();
  const payload = JSON.stringify(visible);
  for (const leak of ['Jacket', 'Secret jacket instruction', hiddenOutput]) expect(payload).not.toContain(leak);
  expect(visible.maskSteps.map((step) => step.id)).not.toContain(first.id);
  // The scoping is by project, not by viewer: the owner's listing of the shared project is the same.
  const ownerView = (await list(admin)).find((item) => item.id === second.id);
  expect(ownerView.maskSteps.map((step) => step.id)).toEqual([second.id]);

  // The viewer's details panel for the visible step lists only that step.
  const page = await viewerContext.newPage();
  await page.goto('/', { timeout: 0 });
  await page.getByRole('button', { name: /^All assets/ }).click({ timeout: 120000 });
  const card = page.locator(`[data-testid="media-card-${second.id}"]:visible`).first();
  await expect(card).toBeVisible({ timeout: 60000 });
  await card.hover();
  await card.getByRole('button', { name: 'More actions' }).click();
  await expect(page.getByText('Tagged mask edits')).toBeVisible();
  await expect(page.getByText('1. Lamp')).toBeVisible();
  await expect(page.getByText('Jacket')).toHaveCount(0);
  await expect(page.getByText('Secret jacket instruction')).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath('07-viewer-sees-only-visible-step.png') });
  writeFileSync(testInfo.outputPath('scope.json'), JSON.stringify({ steps: { first: first.id, second: second.id }, shared, hidden,
    hiddenProjectListStatus: hiddenList.status(), beforeMoveTags: beforeMove.maskSteps.map((step) => step.tag),
    viewerItemIds: items.map((item) => item.id), viewerVisibleStep: { maskSteps: visible.maskSteps, regions: visible.imageMask.regions } }, null, 2));
  await viewerContext.close();
  await admin.close();
});

test('Retry on a legacy single-mask edit keeps its pre-tagging behaviour and does not resend the stored mask', async ({ page, context, baseURL }, testInfo) => {
  test.skip(!FAKE, NEEDS_FAKE);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  await context.addCookies([{ name: 'veevee_session', value: sessionCookie(ADMIN), url: baseURL }]);
  const projectLoaded = page.waitForResponse((response) => /\/api\/history\?projectId=[0-9a-f-]{36}&/.test(response.url()), { timeout: 0 });
  await page.goto('/', { timeout: 0 });
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible({ timeout: 0 });
  await projectLoaded;
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Image', exact: true }).click();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Nano Banana 3(?:\s|$)/ }).click();
  const png = await sharp({ create: { width: 640, height: 640, channels: 3, background: { r: 200, g: 60, b: 60 } } }).png().toBuffer();
  await page.locator('input[type=file][multiple][accept="image/*,video/*,audio/*"]').setInputFiles({ name: 'legacy-base.png', mimeType: 'image/png', buffer: png });
  await expect(page.locator('[data-reference-id]')).toHaveCount(1, { timeout: 60000 });
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.getByRole('button', { name: /Paint mask on reference/ }).click();
  const editor = page.getByRole('dialog', { name: 'Edit mask' });
  // As in nb3-tagged-masks.spec.mjs: wait for the settings popover to close and the region list to render, so the
  // stroke cannot land before the canvas takes input.
  await expect(page.locator('button', { hasText: 'Paint mask on reference' })).toHaveCount(0);
  await expect(editor.getByText(/640 × 640/)).toBeVisible();
  await expect(editor.getByRole('button', { name: 'Region 1', exact: true })).toBeVisible();
  const box = await editor.locator('canvas').boundingBox();
  await page.mouse.move(box.x + box.width * 0.3, box.y + box.height * 0.5);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.7, box.y + box.height * 0.5, { steps: 8 });
  await page.mouse.up();
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await expect(editor).toBeHidden();
  await page.locator('textarea').first().fill(`Legacy retry ${randomUUID().slice(0, 8)}`);
  const first = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
  await page.getByTestId('prompt-composer').getByRole('button', { name: 'Generate', exact: true }).click();
  const original = await first;
  expect(original.request().postDataJSON().imageMask.mask).toMatch(/^\/api\//);
  const { id } = await original.json();
  await expect.poll(async () => (await db`SELECT status FROM generations WHERE id = ${id}`)[0]?.status, { timeout: 90000 }).toBe('succeeded');
  const [stored] = await db`SELECT submission_input->'maskChain' AS chain, submission_input->'maskEdit' AS edit FROM generations WHERE id = ${id}`;
  expect(stored.chain).toBeNull();
  expect(stored.edit.mask).toBeTruthy();

  // Retry on the legacy row is still the paid "Generate again" flow, and the composer clone does not restore the mask.
  const before = (await fakeImageRequests()).length;
  await page.getByRole('button', { name: /^All assets/ }).click();
  const card = page.locator(`[data-testid="media-card-${id}"]:visible`).first();
  await expect(card).toBeVisible({ timeout: 30000 });
  await card.hover();
  await card.getByRole('button', { name: 'More actions' }).click();
  await page.getByRole('menuitem', { name: /^Retry/ }).click();
  const confirm = page.getByRole('alertdialog');
  await expect(confirm.getByRole('button', { name: 'Generate again', exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('08-legacy-retry-confirm.png') });
  const retried = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
  await confirm.getByRole('button', { name: 'Generate again', exact: true }).click();
  const retry = await retried;
  expect(retry.ok()).toBeTruthy();
  const sent = retry.request().postDataJSON();
  expect(sent.imageMask).toBeUndefined();
  const { id: retryId } = await retry.json();
  await expect.poll(async () => (await db`SELECT status FROM generations WHERE id = ${retryId}`)[0]?.status, { timeout: 90000 }).toBe('succeeded');
  const [row] = await db`SELECT submission_input->'maskChain' AS chain, submission_input->'maskEdit' AS edit FROM generations WHERE id = ${retryId}`;
  expect(row.chain).toBeNull();
  expect(row.edit).toBeNull();
  expect((await fakeImageRequests()).slice(before)).toHaveLength(1);
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByText('Hard binary mask attached; output matches the base image, scaled down to 4.2 megapixels if larger.')).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath('08b-legacy-retry-composer.png') });
  writeFileSync(testInfo.outputPath('legacy-retry.json'), JSON.stringify({ original: id, retry: retryId, retryBodyKeys: Object.keys(sent), storedRetry: row }, null, 2));
});
