import { test, expect } from '@playwright/test';
import { fixtureDatabase } from './fixture-db.mjs';
import { createHmac } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

// A plain PNG large enough for Seedance's 300 px minimum.
function still(color) {
  const directory = mkdtempSync(path.join(tmpdir(), 'veevee-still-'));
  const file = path.join(directory, 'still.png');
  try {
    execFileSync('ffmpeg', ['-nostdin', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i', `color=c=${color}:s=640x400`, '-frames:v', '1', file]);
    return readFileSync(file);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

const MIX = 'Seedance 2.5 cannot use a first or last frame together with reference images, videos or audio. Turn First frame off or remove the references.';

// Production, 2026-12-03: BytePlus refused Seedance 2.5 drafts that sent a first and last frame with reference media.
test('Seedance 2.5 first and last frames staged with references are stopped before Generate, in the composer and on the server', async ({ page, context, baseURL }, testInfo) => {
  test.setTimeout(120000);
  const payload = Buffer.from(JSON.stringify({ uid: 'e33e1832-9e29-427f-af61-796b842a4b37', ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  const signature = createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url');
  await context.addCookies([{ name: 'veevee_session', value: `${payload}.${signature}`, url: baseURL }]);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  const [{ count: before }] = await db`SELECT count(*)::int AS count FROM generations`;
  const posts = [];
  page.on('request', (request) => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/generate/video') posts.push(request);
  });

  await page.goto('/');
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible();
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Video', exact: true }).click();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Seedance 2\.5(?:\s|$)/ }).click();
  const composer = page.getByTestId('prompt-composer');
  await page.locator('textarea').first().fill('walk from the door to the window');
  const frames = page.locator('input[type=file]:not([multiple])[accept="image/*,video/*"]');
  await frames.nth(0).setInputFiles({ name: 'first.png', mimeType: 'image/png', buffer: still('red') });
  await expect(page.getByAltText('First frame')).toBeVisible();
  await frames.nth(1).setInputFiles({ name: 'last.png', mimeType: 'image/png', buffer: still('blue') });
  await expect(page.getByAltText('Last frame')).toBeVisible();
  await page.locator('input[type=file][multiple][accept="image/*,video/*,audio/*"]').setInputFiles([
    { name: 'hero.png', mimeType: 'image/png', buffer: still('green') },
  ]);
  await expect(page.getByRole('button', { name: 'Remove reference 1', exact: true })).toBeVisible();

  // The composer names the problem as soon as both are staged, before Generate.
  const warning = page.getByRole('status').filter({ hasText: 'cannot use a first or last frame' });
  await expect(warning).toHaveText(`${MIX} All attachments remain staged; remove extras or choose a compatible model before generating.`);
  await page.screenshot({ path: testInfo.outputPath('frame-references-warning.png') });
  await composer.getByRole('button', { name: 'Generate', exact: true }).click();
  await expect(page.getByText(MIX, { exact: true }).last()).toBeVisible();
  expect(posts).toHaveLength(0);
  await expect(page.getByAltText('First frame')).toBeVisible();
  await expect(page.getByAltText('Last frame')).toBeVisible();

  // Removing the reference clears the warning and the frames-only job is queued.
  await page.getByRole('button', { name: 'Remove reference 1', exact: true }).click();
  await expect(warning).toHaveCount(0);
  const accepted = page.waitForResponse(response => new URL(response.url()).pathname === '/api/generate/video' && response.request().method() === 'POST');
  await composer.getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok(), await response.text()).toBeTruthy();
  const { firstFrame, lastFrame, referenceImages } = response.request().postDataJSON();
  expect(referenceImages).toEqual([]);
  expect(firstFrame && lastFrame).toBeTruthy();
  expect((await db`SELECT count(*)::int AS count FROM generations`)[0].count).toBe(before + 1);

  // The server applies the same rule: a client that skips the check gets FRAMES_WITH_REFERENCES and nothing is queued.
  for (const options of [{ resolution: '480p', draftMode: true, aspectRatio: '21:9' }, { resolution: '1080p' }, { resolution: '4k', aspectRatio: 'adaptive' }]) {
    const refused = await context.request.post('/api/generate/video', { headers: { Origin: baseURL },
      data: { prompt: 'walk from the door to the window', model: 'Seedance 2.5', firstFrame, lastFrame, referenceImages: [firstFrame], ...options } });
    expect(refused.status(), JSON.stringify(options)).toBe(400);
    expect(await refused.json()).toEqual({ code: 'FRAMES_WITH_REFERENCES',
      error: 'Seedance 2.5 cannot use a first or last frame together with reference images, videos or audio (this request has 1 reference image). '
        + 'Remove the frames or the references and try again; nothing was queued.' });
  }
  expect((await db`SELECT count(*)::int AS count FROM generations`)[0].count).toBe(before + 1);
  await db.end();
});
