import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const OC = {escapeHtml: s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')};
vm.runInNewContext(readFileSync(new URL('../public/js/deploy-drawer.js', import.meta.url), 'utf8'),
  {window: {OpsConsole: OC}, Date, Set});

test('worker diagnostics distinguish admission, work, recovery and stale records', () => {
  const html = OC.workerDrainHtml({admissionInstanceId: 'new', admissionPhase: 'open',
    current: {sha: 'new-sha', ready: true}, fromSha: 'old-sha',
    recovery: {enabled: true, outcome: 'pending', lastAttemptAt: 100, nextAttemptAt: 130},
    servicesPending: ['controle_sla'], servicesTransferred: ['production'],
    blockers: [{message: 'Prova ausente <script>', recordId: '<private>', kind: 'job',
      owner: {pid: 123, created: 10, state: 'exited'}, ageSeconds: 25, ageBasis: 'observed'}]});
  assert.match(html, /Admissão/);
  assert.match(html, /nova pronta: sim/);
  assert.match(html, /Intervenção|Aguardando trabalho/);
  assert.match(html, /Observado há 25 s/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test('old server snapshots still render without diagnostics', () => {
  assert.equal(OC.workerDrainHtml(null), '');
  assert.match(OC.workerDrainHtml({}), /desativada/);
});
