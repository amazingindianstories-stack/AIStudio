import test from 'node:test';
import assert from 'node:assert/strict';
import { portraitBadgeTitle, referencePortraitStatus, referenceSource, sendsPortraits } from './PromptComposer.jsx';

const portraits = [{ id: 'p1', byteplusAssetId: 'asset-1', name: 'Sati front', imageUrl: '/api/media/uploads/portrait/u-1' }];

test('portrait gallery references are recognised in every stored form', () => {
  assert.deepEqual(referenceSource('asset://asset-1', 'image', portraits), { type: 'portrait', name: 'Sati front' });
  assert.deepEqual(referenceSource('https://tos.example/x.jpg?sig=1#bp_asset_id=asset-1', 'image', portraits), { type: 'portrait', name: 'Sati front' });
  assert.deepEqual(referenceSource('/api/media/uploads/portrait/u-1', 'image', portraits), { type: 'portrait', name: 'Sati front' });
  assert.equal(referenceSource('https://tos.example/y.jpg#bp_asset_id=asset-gone', 'image', portraits).type, 'portrait');
  assert.equal(referenceSource('/api/media/uploads/portrait/other', 'image', []).type, 'portrait');
});

test('manual uploads and materials are distinguished from portraits', () => {
  assert.deepEqual(referenceSource('/api/media/uploads/image-reference/u-2', 'image', portraits), { type: null, name: null });
  assert.equal(referenceSource('/api/media/assets/a.png', 'material', portraits).type, 'material');
  assert.equal(referenceSource(null, undefined, portraits).type, null);
});

test('media thumbnail URLs split into reference and width', async () => {
  const { splitMediaThumb } = await import('./PromptComposer.jsx');
  assert.deepEqual(splitMediaThumb('/api/media/uploads/image-reference/a?w=512'), { ref: '/api/media/uploads/image-reference/a', width: 512 });
  assert.deepEqual(splitMediaThumb('/api/media/generated/a.png#x'), { ref: '/api/media/generated/a.png', width: undefined });
  assert.deepEqual(splitMediaThumb('https://elsewhere.example/a.png'), { ref: null, width: undefined });
});

test('the server judges any other image by its bytes', () => {
  const upload = '/api/media/uploads/image-reference/u-2';
  // Production, 2026-12-03: the same face sheet registered from another upload is still that portrait.
  assert.deepEqual(referenceSource(upload, 'image', portraits, { state: 'portrait', portrait: { name: 'Sati sheet' } }),
    { type: 'portrait', name: 'Sati sheet', automatic: true });
  assert.deepEqual(referenceSource(upload, 'image', [], { state: 'face' }), { type: 'portrait', name: null, automatic: true, pending: true });
  assert.deepEqual(referenceSource(upload, 'image', [], { state: 'refused', message: 'Refused. Reason: x.', retry: true }),
    { type: 'portrait-problem', name: null, message: 'Refused. Reason: x.', retry: true });
  assert.deepEqual(referenceSource(upload, 'image', [], { state: 'unusable', message: 'Too wide.' }),
    { type: 'portrait-problem', name: null, message: 'Too wide.', retry: false });
  for (const state of ['none', 'unknown', 'untracked']) assert.deepEqual(referenceSource(upload, 'image', [], { state }), { type: null, name: null });
  // A Gallery pick or a material says what it is, whatever the lookup said.
  assert.deepEqual(referenceSource('asset://asset-1', 'image', portraits, { state: 'refused' }), { type: 'portrait', name: 'Sati front' });
  assert.equal(referenceSource('/api/media/assets/a.png', 'material', [], { state: 'portrait' }).type, 'material');
});

test('only Seedance video hears about faces and refusals; a Gallery portrait shows everywhere', () => {
  const ref = '/api/media/uploads/image-reference/u-2';
  const referencePortraits = { [ref]: { state: 'refused' }, other: { state: 'portrait' } };
  const seedance = { referencePortraits, mode: 'video', model: 'seedance-25' };
  assert.equal(referencePortraitStatus(seedance, ref).state, 'refused');
  assert.equal(referencePortraitStatus({ ...seedance, model: 'nano-banana-pro' }, ref), null);
  assert.equal(referencePortraitStatus({ ...seedance, mode: 'image' }, ref), null);
  assert.equal(referencePortraitStatus({ ...seedance, mode: 'image' }, 'other').state, 'portrait');
  assert.equal(referencePortraitStatus({ mode: 'video', model: 'seedance-25' }, ref), null);
});

test('portrait badge titles say where the portrait comes from', () => {
  assert.equal(portraitBadgeTitle({ type: 'portrait', name: 'Sati' }), 'Portrait Gallery: Sati');
  assert.equal(portraitBadgeTitle({ type: 'portrait', name: null }), 'From the Portrait Gallery');
  assert.match(portraitBadgeTitle({ type: 'portrait', name: null, automatic: true }, true), /^In the Portrait Gallery: sent as a portrait/);
  // Outside Seedance video nothing is sent as a portrait, so the badge only says where the image is.
  for (const state of [{ mode: 'image', model: 'seedance-25' }, { mode: 'video', model: 'nano-banana-pro' }]) {
    assert.equal(portraitBadgeTitle({ type: 'portrait', name: null, automatic: true }, sendsPortraits(state)), 'From the Portrait Gallery');
  }
  assert.equal(sendsPortraits({ mode: 'video', model: 'seedance-25' }), true);
  assert.match(portraitBadgeTitle({ type: 'portrait', name: null, automatic: true, pending: true }), /sent as a portrait.*when you generate/);
});
