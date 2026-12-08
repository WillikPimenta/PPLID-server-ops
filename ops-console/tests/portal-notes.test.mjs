import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

test('pending notes show a separate retry action and respect disabled state', async () => {
  const OC = {escapeHtml: s => String(s ?? '').replaceAll('<', '&lt;')};
  vm.runInNewContext(readFileSync(new URL('../public/js/actions.js', import.meta.url), 'utf8'), {window: {OpsConsole: OC}});
  assert.equal(OC.portalNotesHtml(null, false), '');
  assert.match(OC.portalNotesHtml({phase: 'pending', message: '<pending>'}, true), /&lt;pending>/);
  assert.match(OC.portalNotesHtml({phase: 'pending'}, true), /data-notes-retry disabled/);
  assert.doesNotMatch(OC.portalNotesHtml({phase: 'published'}, false), /data-notes-retry/);
  let listener;
  const button = {addEventListener: (event, fn) => {listener = fn;}};
  const calls = [];
  OC.withActionButton = async (btn, action) => action();
  OC.postAction = async url => {calls.push(url); return {ok: true, portalRelease: {message: 'published'}};};
  OC.showToast = () => {};
  OC.bindPortalNotes({querySelectorAll: () => [button]}, 'HOM');
  await listener();
  assert.deepEqual(calls, ['/api/v1/actions/notes-retry/HOM']);
});
