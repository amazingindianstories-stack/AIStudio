import { test, expect } from '@playwright/test';
import { createHash, createHmac, randomInt, randomUUID } from 'node:crypto';
import { fixtureDatabase } from './fixture-db.mjs';
import { portraitPng } from './portrait-image.mjs';

const USER_ID = 'e33e1832-9e29-427f-af61-796b842a4b37';

async function authenticate(context, baseURL) {
  const payload = Buffer.from(JSON.stringify({ uid: USER_ID, ver: 0, exp: Date.now() + 3600000 })).toString('base64url');
  const signature = createHmac('sha256', process.env.AUTH_SECRET).update(payload).digest('base64url');
  await context.addCookies([{ name: 'veevee_session', value: `${payload}.${signature}`, url: baseURL }]);
}

test('a face sheet whose portrait came from another upload shows the badge, and a refused face says why and can be tried again', async ({ page, context, baseURL }, testInfo) => {
  test.setTimeout(120000);
  await authenticate(context, baseURL);
  const db = fixtureDatabase(process.env.E2E_DATABASE_URL);
  const image = portraitPng(randomInt(1, 1000000));
  const sha = createHash('sha256').update(image).digest('hex');
  const lookups = [];
  page.on('response', (response) => { if (new URL(response.url()).pathname === '/api/portraits/references') lookups.push(response); });
  const answered = async () => {
    const count = lookups.length;
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await expect.poll(() => lookups.length).toBeGreaterThan(count);
    await lookups.at(-1).finished();
  };

  await page.goto('/');
  await expect(page.getByRole('button', { name: /Desktop fixture/ })).toBeVisible();
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Video', exact: true }).click();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Seedance 2\.5(?:\s|$)/ }).click();
  await page.locator('input[type=file][multiple][accept="image/*,video/*,audio/*"]').setInputFiles([
    { name: 'SC015_sheet_sati.png', mimeType: 'image/png', buffer: image },
  ]);
  const card = page.locator('[data-reference-media="image"]');
  await expect(card).toHaveCount(1);
  await expect.poll(async () => (await db`SELECT count(*)::int AS count FROM upload_sessions WHERE sha256 = ${sha} AND state = 'ready'`)[0].count).toBe(1);

  // Never judged yet: no badge until a generation decides.
  await answered();
  await expect(card.locator('[data-reference-source]')).toHaveCount(0);

  // Production, 2026-12-03: another artist's upload of the identical file registered the portrait, so its Gallery card
  // points at their upload, not this one. The badge follows the bytes, not the Gallery card's URL.
  const now = Date.now();
  await db`INSERT INTO managed_portrait_assets (content_sha256, source_key, byteplus_asset_id, status, receipt, created_at, updated_at,
    last_used_at, expires_at, name, origin, media_kind)
    VALUES (${sha}, ${`uploads/image-reference/other-${randomUUID()}`}, ${`asset-${randomUUID()}`}, 'ACTIVE', '{}'::jsonb, ${now}, ${now},
    ${now}, ${now + 3600000}, 'Sati sheet', 'upload', 'image') RETURNING id`;
  await db`INSERT INTO reference_face_scans (content_sha256, has_face, faces, detector_version, scanned_at) VALUES (${sha}, true, 1, 'yunet-2023mar-v1', ${now}) RETURNING content_sha256`;
  await answered();
  const badge = card.locator('[data-reference-source="portrait"]');
  await expect(badge).toBeVisible();
  await expect(badge).toHaveAttribute('title', 'Portrait Gallery: Sati sheet');
  await page.getByTestId('prompt-composer').screenshot({ path: testInfo.outputPath('reference-portrait-badge.png') });

  // The portrait service refused it: the chip warns, the strip says so in our words, and Try again lets the next generation register it.
  await db`DELETE FROM managed_portrait_assets WHERE content_sha256 = ${sha} RETURNING id`;
  await db`INSERT INTO managed_portrait_assets (content_sha256, source_key, status, error_code, receipt, created_at, updated_at, last_used_at, origin, media_kind)
    VALUES (${sha}, ${`uploads/image-reference/other-${randomUUID()}`}, 'FAILED', 'provider_rejected',
    ${JSON.stringify({ lastError: { message: 'The image does not contain a clear human face. Request id: 0217962487528042504cb05148e9a08c' } })}::jsonb,
    ${now}, ${now}, ${now}, 'reference', 'image') RETURNING id`;
  await db`UPDATE reference_face_scans SET has_face = false, forced = 'provider_refused_asset' WHERE content_sha256 = ${sha} RETURNING content_sha256`;
  await answered();
  await expect(card.locator('[data-reference-source="portrait-problem"]')).toBeVisible();
  const problems = page.getByRole('list', { name: "References that can't be portraits" });
  const problem = problems.locator('[data-reference-problem="@img1"]');
  await expect(problem).toContainText("@img1 This face couldn't be prepared as a portrait, so it is sent as a plain image");
  await expect(problem).toContainText('Try again or use a different image.');
  await expect(problem).not.toContainText('clear human face');
  await expect(problem).not.toContainText('Request id');
  await page.getByTestId('prompt-composer').screenshot({ path: testInfo.outputPath('reference-portrait-refused.png') });

  const retried = page.waitForResponse(response => new URL(response.url()).pathname === '/api/portraits/references/retry');
  await problem.getByRole('button', { name: 'Try again', exact: true }).click();
  expect((await retried).ok()).toBeTruthy();
  await expect(problems).toHaveCount(0);
  await expect(card.locator('[data-reference-source="portrait"]')).toHaveAttribute('title', /sent as a portrait.*when you generate/);
  const [scan] = await db`SELECT has_face, forced FROM reference_face_scans WHERE content_sha256 = ${sha}`;
  expect(scan).toEqual({ has_face: true, forced: null });

  // Image models never send portraits, so they do not show faces or refusals.
  await db`UPDATE reference_face_scans SET has_face = false, forced = 'provider_refused_asset' WHERE content_sha256 = ${sha} RETURNING content_sha256`;
  await page.getByRole('navigation', { name: 'Sections' }).getByRole('button', { name: 'Image', exact: true }).click();
  await answered();
  await expect(card.locator('[data-reference-source]')).toHaveCount(0);
  await expect(problems).toHaveCount(0);
  await db.end();
});
