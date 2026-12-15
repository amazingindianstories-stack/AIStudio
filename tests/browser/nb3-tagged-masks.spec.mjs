import { test, expect } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { writeFileSync } from 'node:fs';
import { createHash, createHmac, randomUUID } from 'node:crypto';
import sharp from 'sharp';
import { fixtureDatabase } from './fixture-db.mjs';

// Nano Banana 3 tagged masks: several named regions on one image, one paid edit per tag, applied in order.
const USER_ID = 'e33e1832-9e29-427f-af61-796b842a4b37';
const FAKE = process.env.E2E_FAKE_PROVIDER_URL;

async function signIn(page, context, baseURL) {
  const payload = Buffer.from(JSON.stringify({ uid: USER_ID, ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  const signature = createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url');
  await context.addCookies([{ name: 'veevee_session', value: `${payload}.${signature}`, url: baseURL }]);
  // The composer draft is scoped per project: a reference staged before the default project loads is replaced by that
  // project's draft when the scope switches, so wait for the project-scoped history before staging anything. The first
  // test of a run pays the dev server's cold compile of `/` (72 s seen on a loaded machine) and Django's cold first
  // requests (the first project-scoped history took 46 s), so these waits are bounded by the test budget alone
  // (timeout 0) rather than by separate fixed timers that the cold start can outrun.
  const projectLoaded = page.waitForResponse((response) => /\/api\/history\?projectId=[0-9a-f-]{36}&/.test(response.url()), { timeout: 0 });
  await page.goto('/', { timeout: 0 });
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible({ timeout: 0 });
  await projectLoaded;
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Image', exact: true }).click();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Nano Banana 3(?:\s|$)/ }).click();
}

/** A 640x640 opaque PNG (inside the 0.26-4.2 MP tagged-mask range); `seed` makes the bytes unique. */
async function basePng(seed) {
  return sharp({ create: { width: 640, height: 640, channels: 3, background: { r: 40 + seed, g: 110, b: 160 } } }).png().toBuffer();
}

async function stageBase(page, seed) {
  await page.locator('input[type=file][multiple][accept="image/*,video/*,audio/*"]').setInputFiles({ name: `base-${seed}.png`, mimeType: 'image/png', buffer: await basePng(seed) });
  await expect(page.locator('[data-reference-id]')).toHaveCount(1, { timeout: 60000 });
}

async function openEditor(page) {
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.getByRole('button', { name: /Paint mask on reference/ }).click();
  const editor = page.getByRole('dialog', { name: 'Edit mask' });
  // Opening the editor closes the settings popover by itself, so it can never cover the canvas and swallow a stroke.
  // A CSS locator, because the editor's aria-modal hides the popover from role queries even while it is painted on top.
  await expect(page.locator('button', { hasText: 'Paint mask on reference' })).toHaveCount(0);
  await expect(editor.getByText(/640 × 640/)).toBeVisible();
  await expect(editor.getByRole('button', { name: 'Region 1', exact: true })).toBeVisible();
  return editor;
}

async function paint(page, editor, fromX, toX) {
  const box = await editor.locator('canvas').boundingBox();
  await page.mouse.move(box.x + box.width * fromX, box.y + box.height * 0.5);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * toX, box.y + box.height * 0.5, { steps: 8 });
  await page.mouse.up();
}

async function region(editor, tag, instruction) {
  await editor.getByLabel('Region tag', { exact: true }).fill(tag);
  await editor.getByLabel('Region instruction', { exact: true }).fill(instruction);
}

async function fakeImageRequests() {
  const state = await (await fetch(FAKE + '/state')).json();
  return state.image_requests.filter((request) => request.model === 'gemini-nano-banana-3');
}

/** The generation worker this harness started (a sibling of this Playwright run); never another checkout's. */
function generationWorkerPid() {
  const table = execFileSync('ps', ['-axo', 'pid=,ppid=,command=']).toString().trim().split('\n')
    .map((line) => line.trim().match(/^(\d+)\s+(\d+)\s+(.*)$/)).filter(Boolean).map(([, pid, ppid, command]) => ({ pid: +pid, ppid: +ppid, command }));
  const parent = (pid) => table.find((row) => row.pid === pid)?.ppid;
  const ancestors = new Set();
  for (let pid = process.pid; pid > 1; pid = parent(pid)) ancestors.add(pid);
  const worker = table.find((row) => row.command.includes('manage.py generation_worker') && ancestors.has(row.ppid));
  if (!worker) throw new Error('This harness run has no generation worker.');
  return worker.pid;
}

/** Opens a card's details in the All assets grid (the thread view has no per-generation details menu). */
async function openDetails(page, id) {
  await page.getByRole('button', { name: /^All assets/ }).click();
  const card = page.locator(`[data-testid="media-card-${id}"]:visible`).first();
  await expect(card).toBeVisible({ timeout: 30000 });
  await card.hover();
  await card.getByRole('button', { name: 'More actions' }).click();
  await expect(page.getByText('Tagged mask edits')).toBeVisible();
}

// The first test also pays the dev server cold compile and Django's cold start (about 2 min on a loaded machine); the
// full two-step chain has taken 2.9 min on top of that.
test.setTimeout(480000);
const NEEDS_FAKE = 'Tagged mask execution runs the real Gemini adapter against the fake provider server (--fake-providers).';

test('Tagged regions submit one paid NB3 edit per tag, in order, each step editing the previous output', async ({ page, context, baseURL }, testInfo) => {
  test.skip(!FAKE, NEEDS_FAKE);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  await signIn(page, context, baseURL);
  await stageBase(page, 1);
  const editor = await openEditor(page);

  // Guards: an unnamed second region, a duplicate tag and an unpainted region are refused before anything is sent.
  await region(editor, 'Shirt', 'Change the shirt to blue linen');
  await paint(page, editor, 0.15, 0.4);
  await editor.getByRole('button', { name: 'Add region', exact: true }).click();
  await paint(page, editor, 0.6, 0.85);
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await expect(editor.getByRole('alert')).toHaveText('Give every region a tag and an instruction.');
  await region(editor, 'shirt', 'Add a starry night sky');
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await expect(editor.getByRole('alert')).toHaveText('Use a unique tag for each region.');
  await editor.getByLabel('Region tag', { exact: true }).fill('Sky');
  await editor.getByRole('button', { name: 'Add region', exact: true }).click();
  await region(editor, 'Hat', 'Add a red hat');
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await expect(editor.getByRole('alert')).toHaveText('Paint an area in every region, or delete empty regions.');
  await editor.getByRole('button', { name: 'Delete region', exact: true }).click();
  await expect(editor.locator('[aria-label="Mask regions"]').getByRole('button', { name: /^(Shirt|Sky|Hat)$/ })).toHaveCount(2);
  await editor.getByRole('button', { name: 'Shirt', exact: true }).click();
  await expect(editor.getByLabel('Region instruction', { exact: true })).toHaveValue('Change the shirt to blue linen');
  await page.screenshot({ path: testInfo.outputPath('01-tagged-mask-editor.png') });
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await expect(editor).toBeHidden();

  // The composer names the tags in order and prices one paid edit per tag before submission.
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByText('Shirt → Sky. One paid edit per region, applied in order.')).toBeVisible();
  await expect(page.getByText('2 tagged regions').first()).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: /2 paid edits × .* total/ }).first()).toBeVisible({ timeout: 15000 });
  const prompt = `Studio portrait ${randomUUID().slice(0, 8)}`;
  await page.screenshot({ path: testInfo.outputPath('02-composer-tagged-summary.png') });
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.locator('textarea').first().fill(prompt);

  const before = (await fakeImageRequests()).length;
  const accepted = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
  await page.getByTestId('prompt-composer').getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok()).toBeTruthy();
  const sent = response.request().postDataJSON();
  expect(sent.model).toBe('Nano Banana 3');
  expect(sent.imageMask.regions.map(({ tag, instruction }) => ({ tag, instruction }))).toEqual([
    { tag: 'Shirt', instruction: 'Change the shirt to blue linen' }, { tag: 'Sky', instruction: 'Add a starry night sky' }]);
  expect(sent.imageMask.regions.every((entry) => entry.mask.startsWith('/api/'))).toBe(true);
  const { id } = await response.json();

  const chain = async () => db`SELECT id, status, cost_cents, provider_status, url, submitted_at, completed_at,
    submission_input->'maskChain' AS chain, submission_input->'maskEdit' AS edit FROM generations
    WHERE submission_input->'maskChain'->>'rootId' = ${id} ORDER BY created_at, id`;
  await expect.poll(async () => (await chain()).map((row) => row.status), { timeout: 60000 }).toEqual(['succeeded', 'succeeded']);
  const rows = await chain();
  expect(rows.map((row) => row.chain.tag)).toEqual(['Shirt', 'Sky']);
  expect(rows[1].chain.previousId).toBe(rows[0].id);
  expect(rows.every((row) => row.cost_cents > 0)).toBe(true);
  expect(rows[1].completed_at).toBeGreaterThanOrEqual(rows[0].completed_at);
  expect(rows[0].edit.mask).not.toBe(rows[1].edit.mask);
  const [activity] = await db`SELECT count(*)::int AS n FROM activity_logs WHERE detail->>'id' IN ${db([rows[0].id, rows[1].id])} AND action = 'generate'`;
  expect(activity.n).toBe(2);

  // Exactly two Gemini edits: each carries base + its own mask and its own tagged instruction, in order.
  const requests = (await fakeImageRequests()).slice(before);
  expect(requests).toHaveLength(2);
  expect(requests.map((request) => request.texts.join('\n'))).toEqual([
    expect.stringContaining('Region Shirt: Change the shirt to blue linen'), expect.stringContaining('Region Sky: Add a starry night sky')]);
  expect(requests[0].texts.join('\n')).not.toContain('Region Sky');
  // Hard mask edits pin output to the base image: PNG output, no aspect ratio or size.
  for (const { imageConfig } of requests) {
    expect(imageConfig).toMatchObject({ imageOutputOptions: { mimeType: 'image/png' } });
    expect(imageConfig).not.toHaveProperty('aspectRatio');
    expect(imageConfig).not.toHaveProperty('imageSize');
  }
  expect(requests.every((request) => request.images >= 2)).toBe(true);
  // Step 2 edits step 1's stored output (not the original base) with its own mask.
  const sha = async (path) => createHash('sha256').update(await (await context.request.get(path)).body()).digest('hex');
  const firstOutput = await sha(`/api/generations/${rows[0].id}/download`);
  expect(requests[1].imageSha256[0]).toBe(firstOutput);
  expect(requests[0].imageSha256[0]).not.toBe(firstOutput);
  expect(requests[0].imageSha256[1]).not.toBe(requests[1].imageSha256[1]);

  // The card's details list both tagged steps with their outputs.
  await openDetails(page, rows[0].id);
  await expect(page.getByText('1. Shirt')).toBeVisible();
  await expect(page.getByText('2. Sky')).toBeVisible();
  await expect(page.getByRole('link', { name: 'View step output' })).toHaveCount(2);
  await page.screenshot({ path: testInfo.outputPath('03-chain-details.png') });

  // Retry on the second step only reloads the original prompt and both regions: it confirms a load, never a paid
  // generation, and nothing is submitted until Generate is pressed.
  await page.keyboard.press('Escape');
  await page.locator('textarea').first().fill('A draft the retry replaces');
  let submits = 0;
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/api/generate/image' && request.method() === 'POST') submits += 1;
  });
  const stepTwo = page.locator(`[data-testid="media-card-${rows[1].id}"]:visible`).first();
  await stepTwo.hover();
  await stepTwo.getByRole('button', { name: 'More actions' }).click();
  await page.getByRole('menuitem', { name: /^Retry/ }).click();
  const confirm = page.getByRole('alertdialog');
  await expect(confirm).toContainText('Loads this edit back into the composer');
  await expect(confirm).not.toContainText('paid');
  await page.screenshot({ path: testInfo.outputPath('03b-retry-step-confirm.png') });
  await confirm.getByRole('button', { name: 'Load', exact: true }).click();
  await expect(confirm).toBeHidden();
  await expect(page.locator('textarea').first()).toHaveValue(prompt);
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByText('Shirt → Sky. One paid edit per region, applied in order.')).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('03c-retry-step-composer.png') });
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.waitForTimeout(3000);
  expect(submits).toBe(0);
  expect((await fakeImageRequests()).slice(before)).toHaveLength(2);
  expect(await chain()).toHaveLength(2);
  writeFileSync(testInfo.outputPath('chain.json'), JSON.stringify({ rows: rows.map(({ id, status, cost_cents, chain }) => ({ id, status, cost_cents, tag: chain.tag, index: chain.index, previousId: chain.previousId })), activity, requests: requests.map(({ images, imageSha256, texts, imageConfig }) => ({ images, imageSha256, texts, imageConfig })), firstOutput }, null, 2));
});

test('A failed first region skips the later region at zero cost and makes no second paid call', async ({ page, context, baseURL }, testInfo) => {
  test.skip(!FAKE, NEEDS_FAKE);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  await signIn(page, context, baseURL);
  await stageBase(page, 2);
  const editor = await openEditor(page);
  await region(editor, 'Door', 'Paint the door green');
  await paint(page, editor, 0.15, 0.4);
  await editor.getByRole('button', { name: 'Add region', exact: true }).click();
  await region(editor, 'Window', 'Add flower boxes');
  await paint(page, editor, 0.6, 0.85);
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await page.locator('textarea').first().fill(`Cottage ${randomUUID().slice(0, 8)}`);
  // The provider refuses the request outright (non-retryable).
  await fetch(FAKE + '/control', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ faults: [
    { match: 'POST generativelanguage.googleapis.com/v1beta/models/gemini-nano-banana-3:generateContent', status: 400,
      payload: { error: { code: 400, status: 'INVALID_ARGUMENT', message: 'Request contains an invalid argument.' } }, count: 1 }] }) });
  const before = (await fakeImageRequests()).length;
  const accepted = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
  await page.getByTestId('prompt-composer').getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok()).toBeTruthy();
  const { id } = await response.json();
  const chain = async () => db`SELECT id, status, cost_cents, provider_status, error FROM generations
    WHERE submission_input->'maskChain'->>'rootId' = ${id} ORDER BY created_at, id`;
  await expect.poll(async () => (await chain()).map((row) => row.status), { timeout: 60000 }).toEqual(['failed', 'cancelled']);
  const rows = await chain();
  expect(rows[1]).toMatchObject({ provider_status: 'MASK_SKIPPED', cost_cents: 0, error: 'A previous region did not finish. This region was skipped.' });
  expect((await fakeImageRequests()).slice(before).some((request) => request.texts.join('\n').includes('Region Window'))).toBe(false);
  await fetch(FAKE + '/control', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ faults: [] }) });
  await openDetails(page, rows[0].id);
  await expect(page.getByText('2. Window')).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('04-failed-region-skipped.png') });
  // The thread shows the same terminal state as the grid (no region stays "Queued").
  await page.keyboard.press('Escape');
  const thread = (row) => page.locator(`[data-generation-id="${row.id}"]`);
  await expect(thread(rows[0]).getByText('Queued')).toHaveCount(0, { timeout: 30000 });
  await expect(thread(rows[1]).getByText('Queued')).toHaveCount(0, { timeout: 30000 });
  await page.screenshot({ path: testInfo.outputPath('04b-thread-after-failure.png') });
  writeFileSync(testInfo.outputPath('chain.json'), JSON.stringify(rows, null, 2));
});

test('Stop remaining regions cancels the queued chain before any paid call; estimate failure never blocks submit', async ({ page, context, baseURL }, testInfo) => {
  test.skip(!FAKE, NEEDS_FAKE);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  await signIn(page, context, baseURL);
  await stageBase(page, 3);
  // The quote endpoint is advisory: when it fails the composer says so and Generate still submits.
  await page.route('**/api/generate/image/quote', (route) => route.fulfill({ status: 503, contentType: 'application/json', body: '{"error":"down"}' }));
  const editor = await openEditor(page);
  await region(editor, 'Car', 'Make the car red');
  await paint(page, editor, 0.15, 0.4);
  await editor.getByRole('button', { name: 'Add region', exact: true }).click();
  await region(editor, 'Road', 'Make the road wet');
  await paint(page, editor, 0.6, 0.85);
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Estimate unavailable' }).first()).toBeVisible({ timeout: 15000 });
  await page.screenshot({ path: testInfo.outputPath('05-estimate-unavailable.png') });
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.locator('textarea').first().fill(`Street ${randomUUID().slice(0, 8)}`);
  const worker = generationWorkerPid();
  process.kill(worker, 'SIGSTOP');
  let id;
  const before = (await fakeImageRequests()).length;
  try {
    const accepted = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
    await page.getByTestId('prompt-composer').getByRole('button', { name: 'Generate', exact: true }).click();
    const response = await accepted;
    expect(response.ok()).toBeTruthy();
    ({ id } = await response.json());
    await openDetails(page, id);
    await page.screenshot({ path: testInfo.outputPath('06-stop-remaining-before.png') });
    const cancelled = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/generate/cancel');
    await page.getByRole('button', { name: 'Stop remaining regions', exact: true }).click();
    expect((await cancelled).status()).toBe(200);
  } finally {
    process.kill(worker, 'SIGCONT');
  }
  const rows = await db`SELECT status, cost_cents, provider_status, error FROM generations
    WHERE submission_input->'maskChain'->>'rootId' = ${id} ORDER BY created_at, id`;
  expect(rows).toEqual([0, 1].map(() => ({ status: 'cancelled', cost_cents: 0, provider_status: 'MASK_SKIPPED',
    error: 'Remaining regions were cancelled. Completed outputs were kept.' })));
  await page.waitForTimeout(3000);
  expect((await fakeImageRequests()).slice(before)).toHaveLength(0);
  writeFileSync(testInfo.outputPath('chain.json'), JSON.stringify(rows, null, 2));
});

test('A single untagged mask keeps the legacy one-edit contract', async ({ page, context, baseURL }) => {
  test.skip(!FAKE, NEEDS_FAKE);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  await signIn(page, context, baseURL);
  await stageBase(page, 4);
  const editor = await openEditor(page);
  await paint(page, editor, 0.3, 0.7);
  await editor.getByRole('button', { name: 'Apply mask', exact: true }).click();
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await expect(page.getByText('Hard binary mask attached; output matches the base image, scaled down to 4.2 megapixels if larger.')).toBeVisible();
  await page.getByRole('button', { name: 'Generation settings', exact: true }).click();
  await page.locator('textarea').first().fill(`Plain mask ${randomUUID().slice(0, 8)}`);
  const before = (await fakeImageRequests()).length;
  const accepted = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/generate/image' && response.request().method() === 'POST');
  await page.getByTestId('prompt-composer').getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok()).toBeTruthy();
  const sent = response.request().postDataJSON();
  expect(sent.imageMask.regions).toBeUndefined();
  expect(sent.imageMask.mask).toMatch(/^\/api\//);
  const { id } = await response.json();
  await expect.poll(async () => (await db`SELECT status FROM generations WHERE id = ${id}`)[0]?.status, { timeout: 60000 }).toBe('succeeded');
  const [row] = await db`SELECT submission_input->'maskChain' AS chain, submission_input->'maskEdit' AS edit FROM generations WHERE id = ${id}`;
  expect(row.chain).toBeNull();
  expect(row.edit.mask).toBeTruthy();
  expect((await fakeImageRequests()).slice(before)).toHaveLength(1);
});

test('The API refuses malformed tagged masks before any paid row exists', async ({ page, context, baseURL }, testInfo) => {
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  await signIn(page, context, baseURL);
  const png = async (width, height, paint) => 'data:image/png;base64,' + (await sharp({ create: { width, height, channels: 3, background: paint } }).png().toBuffer()).toString('base64');
  const base = await png(640, 640, { r: 30, g: 90, b: 140 });
  const halfWhite = 'data:image/png;base64,' + (await sharp({ create: { width: 640, height: 640, channels: 3, background: '#000' } })
    .composite([{ input: { create: { width: 320, height: 640, channels: 3, background: '#fff' } }, left: 0, top: 0 }]).png().toBuffer()).toString('base64');
  const grey = await png(640, 640, { r: 128, g: 128, b: 128 });
  const small = await png(320, 320, { r: 255, g: 255, b: 255 });
  const region = (tag, mask = halfWhite) => ({ tag, instruction: `Change ${tag}`, mask });
  const marker = `Refused ${randomUUID().slice(0, 8)}`;
  const cases = {
    'five regions': { regions: ['A', 'B', 'C', 'D', 'E'].map((tag) => region(tag)) },
    'duplicate tags': { regions: [region('Shirt'), region('shirt')] },
    'grey (non-binary) mask': { regions: [region('Shirt', grey)] },
    'mask size differs from base': { regions: [region('Shirt', small)] },
    'missing instruction': { regions: [{ tag: 'Shirt', mask: halfWhite }] },
    'mask and regions together': { mask: halfWhite, regions: [region('Shirt')] },
  };
  const results = {};
  for (const [name, mask] of Object.entries(cases)) {
    const response = await context.request.post('/api/generate/image', { headers: { Origin: baseURL }, data: {
      model: 'Nano Banana 3', prompt: `${marker} ${name}`, aspectRatio: '1:1', resolution: '1K', imageMask: { baseImage: base, ...mask } } });
    results[name] = { status: response.status(), body: await response.json() };
  }
  const transparent = await context.request.post('/api/generate/image', { headers: { Origin: baseURL }, data: {
    model: 'Nano Banana 3', prompt: `${marker} transparent`, aspectRatio: '1:1', resolution: '1K', imageBackground: 'transparent',
    imageMask: { baseImage: base, regions: [region('Shirt')] } } });
  results['transparent background'] = { status: transparent.status(), body: await transparent.json() };
  writeFileSync(testInfo.outputPath('refusals.json'), JSON.stringify(results, null, 2));
  for (const [name, result] of Object.entries(results)) expect(result.status, name).toBe(400);
  const [{ n }] = await db`SELECT count(*)::int AS n FROM generations WHERE prompt LIKE ${marker + '%'}`;
  expect(n).toBe(0);
});
