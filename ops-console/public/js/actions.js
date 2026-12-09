/* global window */
(function () {
  window.OpsConsole = window.OpsConsole || {};
  const OC = window.OpsConsole;

  const inFlightActions = new Set();
  const orphanIds = new Map();
  const actionTimeouts = { 'notes-retry': 195000, rollback: 315000, redeploy: 240000, 'clear-block': 240000,
    cancel: 135000, restart: 90000, disable: 150000, enable: 330000, promote: 240000 };
  OC.postAction = async function postAction(url, body = {}, options = {}) {
    if (inFlightActions.has(url)) throw new Error('Esta ação já está em andamento. Aguarde o resultado.');
    const action = String(url).match(/^\/api\/v1\/actions\/([^/]+)/)?.[1];
    inFlightActions.add(url);
    try {
      return await OC.fetchJson(url, {
        method: "POST",
        body: JSON.stringify(body),
        timeoutMs: actionTimeouts[action] || OC.FETCH_TIMEOUT_MS || 8000,
        ...options,
      });
    } finally {
      inFlightActions.delete(url);
    }
  };

  OC.putJson = async function putJson(url, body = {}) {
    return OC.fetchJson(url, { method: "PUT", body: JSON.stringify(body) });
  };

  OC.confirmAction = function confirmAction(message) {
    return window.confirm(message);
  };

  OC.runRollback = async function runRollback(env, sha, onDone) {
    const msg = sha
      ? `Reverter ${env} para o commit ${sha}? O schema do banco pode nao ser revertido automaticamente.`
      : `Reverter ${env} para a versao anterior? O schema do banco pode nao ser revertido automaticamente.`;
    if (!OC.confirmAction(msg)) return;
    try {
      const body = { reason: "console" };
      if (sha) body.sha = sha;
      const result = await OC.postAction(`/api/v1/actions/rollback/${env}`, body);
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.runRedeploy = async function runRedeploy(env, sha, onDone) {
    const msg = sha
      ? `Re-implantar ${env} com o commit ${sha}?`
      : `Re-implantar ${env} com o commit mais recente de origin/${env.toLowerCase()}?`;
    if (!OC.confirmAction(msg)) return;
    try {
      const body = sha ? { sha, async: true } : { async: true };
      const result = await OC.postAction(`/api/v1/actions/redeploy/${env}`, body);
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.runClearBlockRedeploy = async function runClearBlockRedeploy(env, onDone) {
    const msg = `Limpar bloqueio de deploy em ${env} e publicar o commit mais recente do remoto?`;
    if (!OC.confirmAction(msg)) return;
    try {
      const result = await OC.postAction(`/api/v1/actions/clear-block/${env}`, {});
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.runCancelDeploy = async function runCancelDeploy(env, onDone) {
    const msg =
      `Cancelar o deploy em andamento em ${env}?\n\n` +
      `O pipeline sera interrompido e o ambiente liberado para um novo redeploy.\n` +
      `Se o cancelamento ocorrer durante a publicacao (promote), o ambiente pode ficar inconsistente — use Rollback se necessario.`;
    if (!OC.confirmAction(msg)) return;
    try {
      const result = await OC.postAction(`/api/v1/actions/cancel/${env}`, {});
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.runRestartService = async function runRestartService(env, service, onDone) {
    if (!OC.confirmAction(`Reiniciar ${service} em ${env}?`)) return;
    try {
      const result = await OC.postAction(`/api/v1/actions/restart/${env}`, { service });
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  const supervisorIds = new Map();
  OC.supervisorActionResults = {};
  OC.supervisorResultText = function (result) {
    const counts = result.counts || {};
    const details = Object.keys(counts).length ? ` BI cancelados: ${counts.biCancelled || 0}; interrompidos: ${counts.biInterrupted || 0}; bloqueados: ${counts.biBlocked || 0}. Robôs sinalizados: ${counts.robotsSignalled || 0}; bloqueados: ${counts.robotsBlocked || 0}. Nativos com parada solicitada: ${counts.nativeStopsRequested || 0}; pendentes: ${counts.nativePending || 0}; bloqueados: ${counts.nativeBlocked || 0}. Registros sem confirmação: ${counts.unconfirmedRecords || 0}.` : '';
    return (result.message || 'Acao continua no servidor; repita para acompanhar a mesma solicitacao.') + details;
  };
  OC.supervisorControlsHtml = function (env, blueGreen, disabled = false) {
    if (!blueGreen) return "";
    let last = OC.supervisorActionResults[env];
    try { last = last || JSON.parse(window.sessionStorage.getItem('pplid-supervisor-result:' + env) || 'null'); } catch { /* storage unavailable */ }
    const background = blueGreen.background || {};
    const phase = {running: 'Em execução', stopped: 'Parado', draining: 'Em drenagem', starting: 'Iniciando'}[background.phase];
    return `<section class="drawer-detail-card">
      <div class="drawer-section-heading">
        <h3>Supervisor</h3>
        ${phase ? `<span class="drawer-detail-muted">${phase}${background.sha ? ` · <code>${OC.escapeHtml(background.sha)}</code>` : ''}</span>` : ''}
      </div>
      <p class="drawer-detail-muted">Somente workers de ${OC.escapeHtml(env)}. Cancelar fecha a admissão e pode deixar gravações parciais.</p>
      <div class="drawer-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-supervisor-operation="start" ${disabled ? 'disabled' : ''}>Ligar supervisor</button>
        <button type="button" class="btn btn-secondary btn-sm" data-supervisor-operation="restart" ${disabled ? 'disabled' : ''}>Reiniciar supervisor</button>
        <button type="button" class="btn btn-outline-danger btn-sm" data-supervisor-operation="cancel-all" ${disabled ? 'disabled' : ''}>Cancelar todos os trabalhos</button>
      </div>
      ${last ? `<p class="drawer-detail-muted" role="status">Última solicitação neste navegador: ${OC.escapeHtml(OC.supervisorResultText(last))}</p>` : ''}
      <details class="drawer-detail-disclosure">
        <summary>Atualizar supervisor</summary>
        <div class="drawer-supervisor-form">
          <label>Versão instalada <input class="env-input" data-supervisor-sha placeholder="SHA da release" maxlength="40" spellcheck="false" ${disabled ? 'disabled' : ''}></label>
          <label class="drawer-supervisor-check"><input type="checkbox" data-supervisor-interrupt ${disabled ? 'disabled' : ''}> Autorizar interrupção após 600 s de drenagem</label>
          <button type="button" class="btn btn-secondary btn-sm" data-supervisor-operation="update" ${disabled ? 'disabled' : ''}>Atualizar supervisor</button>
        </div>
      </details>
      <details class="drawer-detail-disclosure" data-orphan-section>
        <summary>Registros de execução órfãos</summary>
        <button type="button" class="btn btn-secondary btn-sm" data-orphan-refresh ${disabled ? 'disabled' : ''}>Consultar registros</button>
        <div class="drawer-detail-muted" data-orphan-list role="status"></div>
      </details>
    </section>`;
  };
  OC.runSupervisorAction = async function (env, operation, parameters = {}) {
    if (operation === 'update' && !/^[0-9a-f]{7,40}$/.test(parameters.sha || '')) throw new Error('Informe o SHA de uma release já instalada.');
    const key = env + ':' + operation + (operation === 'update' ? ':' + parameters.sha : '');
    const message = operation === 'cancel-all'
      ? `Cancelar a fila BI e os robôs de ${env}? Novas admissões serão fechadas e o supervisor ficará em drenagem. Execuções interrompidas podem ter gravações parciais. Casos sem prova serão informados como bloqueados.`
      : operation === 'update' ? `Atualizar somente o supervisor de ${env} para ${parameters.sha}, sem trocar o portal? ${parameters.interruptAfterTimeout ? 'Você autoriza interromper trabalhos remanescentes após 600 s; eles podem ter gravações parciais.' : 'Aguardar drenagem cooperativa; trabalhos não serão encerrados à força.'}`
      : operation === 'restart' ? `Reiniciar somente o supervisor de ${env}, na mesma versão, após drenar os trabalhos? Sem deploy do portal.`
      : `Ligar somente o supervisor de ${env}, na versão registrada? Sem deploy do portal.`;
    if (!OC.confirmAction(message)) return null;
    let id = supervisorIds.get(key);
    const storageKey = 'pplid-supervisor:' + key;
    try { id = id || window.sessionStorage.getItem(storageKey); } catch { /* storage unavailable */ }
    if (!id) {
      id = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
      supervisorIds.set(key, id);
      try { window.sessionStorage.setItem(storageKey, id); } catch { /* storage unavailable */ }
    }
    let result = await OC.postAction(`/api/v1/actions/supervisor/${env}`, {...parameters, operation, commandId: id, confirmed: true});
    const deadline = Date.now() + 180000;
    while (!['complete', 'partial', 'blocked'].includes(result.phase) && Date.now() < deadline) {
      if (result.ok === false) throw new Error(result.error || 'Acao nao aceita.');
      await new Promise(resolve => setTimeout(resolve, 1000));
      result = await OC.fetchJson(`/api/v1/supervisor/${env}?commandId=${id}`);
    }
    const terminal = ['complete', 'partial', 'blocked'].includes(result.phase);
    if (terminal && !(operation === 'update' && result.phase === 'blocked')) {
      supervisorIds.delete(key);
      try { window.sessionStorage.removeItem(storageKey); } catch { /* storage unavailable */ }
    }
    OC.supervisorActionResults[env] = result;
    try { window.sessionStorage.setItem('pplid-supervisor-result:' + env, JSON.stringify(result)); } catch { /* storage unavailable */ }
    OC.showToast(OC.supervisorResultText(result),
      result.phase === 'complete' ? 'success' : 'warn');
    OC.refresh?.();
    return result;
  };
  OC.bindSupervisorControls = function (root, env) {
    root.querySelectorAll('[data-orphan-refresh]').forEach(btn => {
      if (btn.dataset.orphanBound) return;
      btn.dataset.orphanBound = '1';
      btn.addEventListener('click', () => OC.withActionButton(btn, () => OC.loadOrphanRecords(btn.closest('[data-orphan-section]'), env)));
    });
    root.querySelectorAll('[data-supervisor-operation]').forEach(btn => {
      if (btn.dataset.supervisorBound) return;
      btn.dataset.supervisorBound = '1';
      btn.addEventListener('click', () => OC.withActionButton(btn,
        () => OC.runSupervisorAction(env, btn.getAttribute('data-supervisor-operation'), {
          sha: root.querySelector('[data-supervisor-sha]')?.value.trim(),
          interruptAfterTimeout: root.querySelector('[data-supervisor-interrupt]')?.checked === true,
          drainTimeout: 600})));
    });
  };

  OC.portalNotesHtml = function (receipt, disabled) {
    if (!receipt) return '';
    return `<div class="drawer-notes" role="status"><p>${OC.escapeHtml(receipt.message || '')}${receipt.version ? ` · <code>${OC.escapeHtml(receipt.version)}</code>` : ''}</p>
      ${receipt.phase === 'pending' ? `<button type="button" class="btn btn-secondary btn-sm" data-notes-retry ${disabled ? 'disabled' : ''}>Tentar publicar notas novamente</button>` : ''}</div>`;
  };
  OC.bindPortalNotes = function (root, env) {
    root.querySelectorAll('[data-notes-retry]').forEach(btn => {
      btn.addEventListener('click', () => OC.withActionButton(btn, async () => {
        const result = await OC.postAction(`/api/v1/actions/notes-retry/${env}`);
        OC.showToast(result.portalRelease?.message || 'Notas publicadas', result.ok ? 'success' : 'error');
        OC.refresh?.();
      }));
    });
  };

  OC.loadOrphanRecords = async function (section, env) {
    const host = section.querySelector('[data-orphan-list]');
    const payload = await OC.fetchJson(`/api/v1/supervisor/${env}/orphan-records`, {timeoutMs: 35000});
    const esc = OC.escapeHtml;
    const labels = {active: 'Executor ativo', suspect: 'Registro suspeito', confirmed: 'Órfão confirmado'};
    host.innerHTML = (payload.records || []).map((row, i) => `<article>
      <p>${esc(row.environment)} · ${esc(row.lane || 'não identificada')} · ${esc(row.kind)} · ${esc(labels[row.classification] || 'Registro suspeito')}</p>
      <p>Geração ${esc(row.generation)} · PID ${esc(row.pid || 'indisponível')} · início ${esc(row.created ? new Date(row.created * 1000).toLocaleString('pt-BR') : 'indisponível')}</p>
      <p>${esc((row.evidence || []).join('; '))}</p>
      ${row.classification === 'confirmed' ? `<button type="button" class="btn btn-danger btn-sm" data-orphan-index="${i}">Cancelar registro órfão</button>` : ''}
      </article>`).join('') || '<p>Nenhum registro encontrado.</p>';
    host.innerHTML += (payload.archived || []).map(row => `<p>Lane ${esc(row.lane || 'não identificada')}: registro arquivado em ${esc(row.at)}. ${esc(({observed: 'Retomada observada no PostgreSQL', not_observed: 'Retomada ainda não observada', no_pending: 'Sem jobs pendentes para demonstrar retomada', unavailable: 'Consulta de retomada indisponível'})[row.resumption?.state] || 'Retomada ainda não comprovada')}.</p>`).join('');
    host.querySelectorAll('[data-orphan-index]').forEach(btn => {
      btn.addEventListener('click', () => OC.withActionButton(btn, async () => {
        const row = payload.records[Number(btn.dataset.orphanIndex)];
        if (!OC.confirmAction(`Arquivar este registro de ${env} e liberar seu bloqueio para que a fila possa retomar jobs pendentes? Isso não cancela o job de negócio, não encerra processos e não reinicia serviços.`)) return;
        const storageKey = `pplid-orphan:${env}:${row.recordId}:${row.fingerprint}`;
        let id = orphanIds.get(storageKey);
        try { id = id || window.sessionStorage.getItem(storageKey); } catch { /* private mode */ }
        if (!id) id = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
        orphanIds.set(storageKey, id);
        try { window.sessionStorage.setItem(storageKey, id); } catch { /* retain in memory */ }
        const result = await OC.postAction(`/api/v1/actions/supervisor/${env}/orphan-records/archive`,
          {commandId: id, recordId: row.recordId, fingerprint: row.fingerprint}, {timeoutMs: 35000});
        if (!result.ok) throw new Error(result.error);
        const archived = ['archived', 'already_archived'].includes(result.result);
        OC.showToast(archived ? 'Registro arquivado. Retomada ainda não comprovada; consulte a fila BI.' : 'Registro preservado: ' + (result.evidence || []).join('; '), archived ? 'success' : 'warn');
        await OC.loadOrphanRecords(section, env);
      }));
    });
  };

  OC.showToast = function showToast(message, type = "info") {
    let host = document.getElementById("toast-host");
    if (!host) {
      host = document.createElement("div");
      host.id = "toast-host";
      host.className = "toast-host";
      host.setAttribute("aria-live", "polite");
      document.body.appendChild(host);
    }
    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.textContent = message;
    host.appendChild(el);
    setTimeout(() => el.remove(), 6000);
  };

  const deployTrackers = new Map();
  OC.trackAcceptedDeploy = function trackAcceptedDeploy(env, runId) {
    if (!env || !runId || deployTrackers.has(runId)) return;
    const started = Date.now();
    let warned = false;
    const schedule = delay => deployTrackers.set(runId, setTimeout(poll, delay));
    const finish = () => deployTrackers.delete(runId);
    const poll = async () => {
      if (Date.now() - started > 45 * 60 * 1000) {
        finish();
        OC.showToast('Acompanhamento do deploy expirou. Consulte o histórico antes de tentar novamente.', 'warn');
        return;
      }
      if (OC.authState?.locked) { schedule(15000); return; }
      try {
        const status = await OC.fetchJson(`/api/v1/actions/deploy-status/${encodeURIComponent(env)}?runId=${encodeURIComponent(runId)}`, { timeoutMs: 10000 });
        warned = false;
        if (status.state === 'failed') {
          finish();
          OC.showToast(`Deploy ${env} não concluiu: ${status.error || 'verifique os logs.'}`, 'error');
          OC.refresh?.();
          return;
        }
        if (status.state === 'completed') {
          finish();
          OC.showToast(`Pipeline ${env} concluído.`, 'success');
          OC.refresh?.();
          return;
        }
        if (status.state === 'unknown') {
          finish();
          OC.showToast(`Não foi possível confirmar o pipeline ${env}. Consulte o histórico de deploy.`, 'warn');
          return;
        }
        schedule(5000);
      } catch (error) {
        if (!warned) {
          OC.showToast(`Acompanhamento do deploy ${env} indisponível; tentando novamente.`, 'warn');
          warned = true;
        }
        schedule(15000);
      }
    };
    schedule(5000);
  };

  OC.runDisableEnv = async function runDisableEnv(env, onDone) {
    const strong =
      env === "MAIN"
        ? `\n\nAtenção: MAIN é o ambiente de produção. Processos serão parados e watch/deploy/probes ficam pausados.`
        : `\n\nProcessos serão parados e watch/deploy/probes deste ambiente ficam pausados.`;
    if (!OC.confirmAction(`Desativar o ambiente ${env}?${strong}`)) return;
    try {
      const result = await OC.postAction(`/api/v1/actions/disable/${env}`, {});
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.runEnableEnv = async function runEnableEnv(env, onDone) {
    if (!OC.confirmAction(`Ativar o ambiente ${env} e iniciar os serviços?`)) return;
    try {
      const result = await OC.postAction(`/api/v1/actions/enable/${env}`, {});
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.runPromote = async function runPromote(source, target, onDone) {
    const overview = OC.lastOverview;
    const sourceData = overview?.environments?.[source] || {};
    const targetData = overview?.environments?.[target] || {};
    const sha =
      sourceData.deployState?.activeSha ||
      sourceData.activeSha ||
      sourceData.deployedSha ||
      "—";
    const homBusy = (targetData.displayPhase || targetData.phase) === "deploying";
    let msg = `Promover SHA ${sha} de ${source} para ${target}?`;
    if (homBusy) msg += `\n\nAtenção: ${target} já está em deploy.`;
    if (!OC.confirmAction(msg)) return;
    try {
      const result = await OC.postAction("/api/v1/actions/promote", { source, target });
      if (onDone) onDone(null, result);
      return result;
    } catch (err) {
      if (onDone) { onDone(err); return; }
      throw err;
    }
  };

  OC.afterActionRefresh = function afterActionRefresh(err, result, btn, context) {
    if (btn) {
      btn.disabled = false;
      btn.classList.remove("is-loading");
    }
    if (err) {
      const detail = err.timedOut ? '\n\nA operação pode continuar no servidor. Confira o status antes de tentar novamente.' : '';
      window.alert((err.message || "Falha na acao") + detail);
      return;
    }
    if (result && !result.ok) {
      const detail = result.logTail ? `\n\n${result.logTail.slice(-800)}` : "";
      window.alert((result.error || "Falha na acao") + detail);
      return;
    }
    if (result?.accepted && result.environment) {
      OC.showToast(
        `Solicitação de deploy ${result.environment} aceita — SHA ${result.targetSha || "?"}, run ${result.runId || "?"}. Acompanhe o pipeline.`,
        "success"
      );
      OC.focusEnvCard?.(result.environment);
      OC.trackAcceptedDeploy(result.environment, result.runId);
    } else if (result?.ok && result.action === "cancel") {
      OC.showToast(result.message || `Deploy ${result.environment || ""} cancelado.`, "success");
      if (result.environment) OC.focusEnvCard?.(result.environment);
    } else if (result?.ok && result.action === "disable") {
      OC.showToast(result.message || `Ambiente ${result.environment || ""} desativado.`, "success");
      if (result.environment) OC.focusEnvCard?.(result.environment);
    } else if (result?.ok && result.action === "enable") {
      OC.showToast(result.message || `Ambiente ${result.environment || ""} ativado.`, "success");
      if (result.environment) OC.focusEnvCard?.(result.environment);
    } else if (result?.ok) {
      const svc = context?.service || result.service;
      const env = context?.env;
      let portOk = true;
      if (svc === "frontend") portOk = result.portListening !== false;
      else if (svc === "backend") portOk = result.portListening !== false;
      else if (svc === "all" && result.portListening) {
        portOk = result.portListening.frontend !== false && result.portListening.backend !== false;
      }
      if (!svc) {
        OC.showToast(result.message || "Ação concluída.", "success");
      } else if (portOk) {
        OC.showToast("Serviço reiniciado e porta respondendo.", "success");
      } else {
        OC.showToast("Restart concluído, mas a porta ainda não responde — veja logs de runtime.", "warn");
        if (env && svc && svc !== "all") {
          OC.drawerServiceLog = svc;
          OC.drawerActiveTab = "logs";
        }
      }
    }
    OC.refresh?.();
  };

  OC.withActionButton = async function withActionButton(btn, handler) {
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    btn.classList.add("is-loading");
    try {
      return await handler();
    } catch (err) {
      OC.afterActionRefresh(err, null, btn);
    } finally {
      btn.disabled = false;
      btn.classList.remove("is-loading");
    }
  };

  OC.bindActionButton = function bindActionButton(btn, handler) {
    btn.addEventListener("click", () => OC.withActionButton(btn, handler));
  };
})();
