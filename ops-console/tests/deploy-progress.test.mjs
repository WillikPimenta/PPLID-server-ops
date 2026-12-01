import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

function context() {
  const OC = { ENV_ORDER: ['MAIN'], escapeHtml: s => String(s ?? ''), fixMojibake: s => s,
    STATUS_META: {}, formatLiveDuration: () => '1s' };
  const ctx = { window: { OpsConsole: OC }, document: {}, setInterval, clearInterval, setTimeout, Date };
  for (const name of ['history', 'deploy-progress', 'deploy-drawer']) {
    vm.runInNewContext(readFileSync(new URL(`../public/js/${name}.js`, import.meta.url), 'utf8'), ctx);
  }
  return OC;
}

test('pending deployment keeps automatic log polling alive', () => {
  const OC = context();
  const overview = { environments: { MAIN: { displayPhase: 'deploy_pending', pipelineStatus: 'idle', deployState: { runId: 'one' } } } };
  let started = false;
  OC.startDeployLogPolling = () => { started = true; };
  OC.syncDeployProgress(overview);
  assert.equal(started, true);
  assert.equal(OC.getRunningEnvironments(overview).length, 1);
});

test('new run discards cached logs from previous deployment', () => {
  const OC = context();
  const incoming = { runId: 'two', logs: {} };
  assert.equal(OC.mergeRunLogData({ runId: 'one', logs: { 'build.log': { lines: ['old'] } } }, incoming), incoming);
});

test('raw preparation logs and publication events are visible', () => {
  const OC = context();
  assert.equal(OC.collectParsedLogs({ logs: { 'bluegreen-prepare.log': { parsed: [{ text: 'pip' }] }, 'bluegreen.log': { parsed: [{ text: 'switch' }] } } }).length, 2);
  assert.equal(OC.DEPLOY_TIMELINE_GROUPS.find(g => g.id === 'bluegreen-prepare').unfiltered, true);
  const panel = OC.deployNowPanelHtml('MAIN', { pipelineStatus: 'promoting', blueGreen: {} }, { currentStep: { label: 'Observando a saúde', status: 'running' }, activeLogKey: 'bluegreen.log' });
  assert.match(panel, /Observando a saúde/);
  assert.match(panel, /bluegreen.log/);
  assert.doesNotMatch(panel, /Reiniciando servi/);
});

test('pending panel identifies last completed step instead of pretending it is running', () => {
  const OC = context();
  const panel = OC.deployNowPanelHtml('MAIN', { displayPhase: 'deploy_pending', pipelineStatus: 'idle' }, { currentStep: { label: 'Validação', status: 'success' } });
  assert.match(panel, /Aguardando publicação/);
  assert.match(panel, /Deploy pendente/);
});

test('late log response cannot overwrite a newer deployment', async () => {
  const OC = context();
  OC.lastOverview = { environments: { MAIN: { displayPhase: 'deploy_pending', deployState: { runId: 'one' } } } };
  let updated = false;
  OC.updateDeployLiveLog = () => { updated = true; };
  OC.fetchJson = async () => {
    OC.lastOverview.environments.MAIN.deployState.runId = 'two';
    return { found: true, runId: 'one', logs: {} };
  };
  await OC.pollDeployRunLogs();
  assert.equal(updated, false);
  assert.equal(OC.deployRunCache.MAIN, undefined);
});
