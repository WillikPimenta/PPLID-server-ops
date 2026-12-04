import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

function setup() {
  const storage = new Map();
  const messages = [];
  let random = 0;
  const OC = {escapeHtml: s => String(s ?? '').replaceAll('<', '&lt;'), refresh: () => {}};
  const context = {window: {OpsConsole: OC, confirm: text => {messages.push(text); return true;},
    crypto: {getRandomValues: array => {array.fill(++random); return array;}},
    sessionStorage: {getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v), removeItem: k => storage.delete(k)}},
    setTimeout, clearTimeout, setInterval, clearInterval, Date, Uint8Array};
  vm.runInNewContext(readFileSync(new URL('../public/js/actions.js', import.meta.url), 'utf8'), context);
  OC.showToast = (text, type) => messages.push({text, type});
  return {OC, messages, storage};
}

test('controls expose manual start restart and environment-scoped bulk cancellation', () => {
  const {OC} = setup();
  const html = OC.supervisorControlsHtml('MAIN', {background: {phase: 'stopped'}});
  assert.match(html, /Ligar supervisor/);
  assert.match(html, /Reiniciar supervisor/);
  assert.match(html, /Cancelar todos os trabalhos/);
  assert.match(html, /Somente workers de MAIN/);
  assert.equal(OC.supervisorControlsHtml('DEV', null), '');
});

test('partial bulk result is warning and never a deployment request', async () => {
  const {OC, messages} = setup();
  const requests = [];
  OC.fetchJson = async (url, options) => {
    requests.push({url, body: JSON.parse(options.body)});
    return {phase: 'partial', message: 'Registros preservados', counts: {biBlocked: 1}};
  };
  await OC.runSupervisorAction('MAIN', 'cancel-all');
  assert.equal(requests[0].url, '/api/v1/actions/supervisor/MAIN');
  assert.equal(requests[0].body.operation, 'cancel-all');
  assert.equal(requests[0].body.confirmed, true);
  assert.equal(requests[0].body.sha, undefined);
  assert.match(messages[0], /gravações parciais/);
  assert.equal(messages.at(-1).type, 'warn');
  assert.match(OC.supervisorControlsHtml('MAIN', {}), /Última solicitação/);
  assert.match(OC.supervisorControlsHtml('MAIN', {}), /bloqueados: 1/);
});

test('transport retry preserves the same command identity', async () => {
  const {OC} = setup();
  const ids = [];
  OC.fetchJson = async (url, options) => {
    ids.push(JSON.parse(options.body).commandId);
    if (ids.length === 1) throw new Error('response lost');
    return {phase: 'complete', message: 'Supervisor pronto'};
  };
  await assert.rejects(OC.runSupervisorAction('DEV', 'restart'));
  await OC.runSupervisorAction('DEV', 'restart');
  assert.equal(ids[0], ids[1]);
});

test('orphan diagnostics render confirmation only for confirmed records', async () => {
  const {OC} = setup();
  const host = {innerHTML: '', querySelectorAll: () => []};
  const section = {querySelector: () => host};
  OC.fetchJson = async () => ({records: [
    {environment: 'DEV', lane: 'quality', kind: 'db-sync-lane:quality', classification: 'confirmed', evidence: ['proof']},
    {environment: 'DEV', lane: 'high', kind: 'db-sync-job', classification: 'suspect', evidence: ['<unsafe>']},
  ]});
  await OC.loadOrphanRecords(section, 'DEV');
  assert.equal((host.innerHTML.match(/data-orphan-index=/g) || []).length, 1);
  assert.match(host.innerHTML, /Registro suspeito/);
  assert.match(host.innerHTML, /&lt;unsafe>/);
});

test('blocked worker update retains identity when authorizing interruption', async () => {
  const {OC} = setup();
  const requests = [];
  OC.fetchJson = async (url, options) => {
    requests.push(JSON.parse(options.body));
    return {phase: 'blocked', message: 'still draining'};
  };
  await OC.runSupervisorAction('DEV', 'update', {sha: 'abcdef12'});
  await OC.runSupervisorAction('DEV', 'update', {sha: 'abcdef12', interruptAfterTimeout: true});
  assert.equal(requests[0].commandId, requests[1].commandId);
  assert.equal(requests[1].interruptAfterTimeout, true);
});

test('orphan action works over LAN HTTP and retries the same identity after response loss', async () => {
  const {OC} = setup();
  let click;
  const button = {dataset: {orphanIndex: '0'}, addEventListener: (_type, fn) => {click = fn;}};
  const host = {innerHTML: '', querySelectorAll: () => [button]};
  const row = {recordId: 'a'.repeat(64), fingerprint: 'b'.repeat(64), classification: 'confirmed', evidence: []};
  const posts = [];
  OC.withActionButton = (_btn, handler) => handler();
  OC.fetchJson = async (_url, options) => {
    if (options?.method === 'POST') {
      posts.push(JSON.parse(options.body));
      if (posts.length === 1) throw new Error('response lost');
      return {ok: true, result: 'archived'};
    }
    return {records: [row]};
  };
  await OC.loadOrphanRecords({querySelector: () => host}, 'DEV');
  await assert.rejects(click(), /response lost/);
  await click();
  assert.equal(posts.length, 2);
  assert.equal(posts[0].commandId, posts[1].commandId);
  assert.equal(posts[0].recordId, row.recordId);
});
