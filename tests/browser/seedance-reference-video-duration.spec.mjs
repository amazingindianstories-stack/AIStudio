import { test, expect } from '@playwright/test';
import { fixtureDatabase } from './fixture-db.mjs';
import { createHmac } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

// A WebM clip of `seconds` (VP9 decodes in Playwright's Chromium; ffprobe reads it on the server).
function clip(seconds) {
  const directory = mkdtempSync(path.join(tmpdir(), 'veevee-clip-'));
  const file = path.join(directory, 'clip.webm');
  try {
    execFileSync('ffmpeg', ['-nostdin', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i', `testsrc=duration=${seconds}:size=160x90:rate=10`,
      '-c:v', 'libvpx-vp9', '-b:v', '50k', file]);
    return readFileSync(file);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

const OVER = 'The reference videos add up to 52.0s. Seedance 2.5 accepts at most 30s of reference video in total. Trim or remove a clip.';

test('Seedance 2.5 reference clips longer than 30 s in total are stopped before Generate, in the composer and on the server', async ({ page, context, baseURL }, testInfo) => {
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
  await page.locator('textarea').first().fill('@vid1 walks into @vid2');
  await page.locator('input[type=file][multiple][accept="image/*,video/*,audio/*"]').setInputFiles([
    { name: 'first-26s.webm', mimeType: 'video/webm', buffer: clip(26) },
    { name: 'second-26s.webm', mimeType: 'video/webm', buffer: clip(26) },
  ]);
  await expect(page.locator('[data-reference-media="video"]')).toHaveCount(2);

  // The composer names the problem as soon as both clips are measured, before Generate.
  const warning = page.getByRole('status').filter({ hasText: 'The reference videos add up to' });
  await expect(warning).toHaveText(`${OVER} All attachments remain staged; remove extras or choose a compatible model before generating.`);
  await page.screenshot({ path: testInfo.outputPath('reference-video-total-warning.png') });
  await composer.getByRole('button', { name: 'Generate', exact: true }).click();
  await expect(page.getByText(OVER, { exact: true }).last()).toBeVisible();
  expect(posts).toHaveLength(0);

  // Naming one clip in the prompt sends only that one, so the warning goes and the job is queued.
  await page.locator('textarea').first().fill('@vid1 walks alone');
  await expect(warning).toHaveCount(0);
  const accepted = page.waitForResponse(response => new URL(response.url()).pathname === '/api/generate/video' && response.request().method() === 'POST');
  await composer.getByRole('button', { name: 'Generate', exact: true }).click();
  const response = await accepted;
  expect(response.ok()).toBeTruthy();
  const { referenceVideos } = response.request().postDataJSON();
  expect(referenceVideos).toHaveLength(2);
  expect((await db`SELECT count(*)::int AS count FROM generations`)[0].count).toBe(before + 1);

  // The server measures the same clips itself: a client that skips the check gets REFERENCE_VIDEO_DURATION and nothing is queued.
  for (const options of [{ resolution: '480p', draftMode: true }, { resolution: '4k' }, { videoTaskMode: 'edit' }]) {
    const refused = await context.request.post('/api/generate/video', { headers: { Origin: baseURL },
      data: { prompt: '@vid1 walks into @vid2', model: 'Seedance 2.5', referenceVideos, ...options } });
    expect(refused.status(), JSON.stringify(options)).toBe(400);
    expect(await refused.json()).toEqual({ code: 'REFERENCE_VIDEO_DURATION',
      error: 'The reference videos add up to 52.0s. Seedance 2.5 accepts at most 30s of reference video in total. Trim or remove a clip and try again; nothing was queued.' });
  }
  expect((await db`SELECT count(*)::int AS count FROM generations`)[0].count).toBe(before + 1);
  await db.end();
});
