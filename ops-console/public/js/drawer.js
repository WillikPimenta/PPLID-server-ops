/* global window */
(function () {
  window.OpsConsole = window.OpsConsole || {};
  const OC = window.OpsConsole;

  OC.selectedRowId = null;
  OC.drawerActiveTab = "summary";
  OC.drawerMode = null;
  OC.historyDrawerEnv = null;
  OC.drawerLogsLoadSeq = 0;
  OC.detailLogsExpandedSteps = new Set(["deps"]);
  OC.drawerSelectedRow = null;

OC.openDrawer = function openDrawer(row, options) {
  if (!row) return;
  OC.drawerMode = "detail";
  OC.historyDrawerEnv = null;
  OC.selectedRowId = row.id;
  OC.drawerSelectedRow = row;
  if (!options?.keepTab) OC.drawerActiveTab = "summary";
  OC.resetDrawerBodyScroll?.();
  document.querySelectorAll(".history-row.selected").forEach((el) => el.classList.remove("selected"));
  const rowEl = document.querySelector(`.history-row[data-row-id="${row.id}"]`);
  rowEl?.classList.add("selected");

  const title = document.getElementById("drawer-title");
  if (title) title.textContent = `Detalhes — ${row.environment}`;

  const overlay = document.getElementById("drawer-overlay");
  const drawer = document.getElementById("deployment-drawer");
  overlay?.classList.remove("hidden");
  overlay?.setAttribute("aria-hidden", "false");
  drawer?.classList.remove("hidden");
  drawer?.classList.add("open");
  drawer?.setAttribute("aria-hidden", "false");
  document.body.classList.add("drawer-open");
  OC.setDrawerWide?.(OC.drawerActiveTab === "logs");

  OC.renderDrawerContent(row);
};

OC.closeDrawer = function closeDrawer() {
  if (OC.stopDeployDrawerPolling) OC.stopDeployDrawerPolling();
  OC.deployDrawerEnv = null;
  OC.selectedRowId = null;
  OC.drawerSelectedRow = null;
  OC.drawerMode = null;
  OC.historyDrawerEnv = null;
  OC.setDrawerWide?.(false);
  document.querySelectorAll(".history-row.selected").forEach((el) => el.classList.remove("selected"));

  const overlay = document.getElementById("drawer-overlay");
  const drawer = document.getElementById("deployment-drawer");
  overlay?.classList.add("hidden");
  overlay?.setAttribute("aria-hidden", "true");
  drawer?.classList.remove("open");
  drawer?.classList.add("hidden");
  drawer?.setAttribute("aria-hidden", "true");
  document.body.classList.remove("drawer-open");
};

OC.renderDrawerContent = function renderDrawerContent(row) {
  const body = document.getElementById("drawer-body");
  if (!body) return;
  OC.resetDrawerBodyScroll?.();

  const data = OC.lastOverview?.environments?.[row.environment] || row.envData || {};
  const phase = data.displayPhase || data.phase || "idle";
  const runtime = data.runtime || {};
  const cc = data.currentCommit || {};
  const dc = data.deployCommit || {};
  const commitSubject = row.subject || (row.isPrimary ? dc.subject || cc.subject || data.gitCommitSubject : "") || "";
  const deployedSha = OC.resolveDeployedSha(data);
  const selectedSha = row.sha || "—";
  const repoSha = data.repoSha || data.currentCommit?.sha || data.gitSha || "—";
  const links = data.links || {};
  const envEnabled = data.enabled !== false;
  const linksDisabled = !envEnabled || phase === "deploying" || phase === "offline" || phase === "disabled";
  const lastGood = data.lastGoodSha || data.deployState?.lastGoodSha || "—";
  const previousSha = data.previousSha || data.deployState?.previousSha || "";
  const canRollback = envEnabled && phase !== "deploying" && (previousSha || lastGood !== "—");
  const busy = phase === "deploying";
  const homOverview = OC.lastOverview?.environments?.HOM || {};
  const homBusy = (homOverview.displayPhase || homOverview.phase) === "deploying";
  const homEnabled = homOverview.enabled !== false;
  const promoteDisabled = !envEnabled || !homEnabled || busy || homBusy;
  const isCurrentDeploy = busy && (row.isPrimary || (row.runId && data.deployState?.runId === row.runId));
  const isActiveRun = OC.isHistoryRowActive(row, data);
  const canManage = Boolean(row.isPrimary || isActiveRun);
  OC.drawerCanManage = canManage;
  if (!canManage && ["database", "env"].includes(OC.drawerActiveTab)) OC.drawerActiveTab = "summary";
  const runKindLabel = isCurrentDeploy
    ? "Deploy em andamento"
    : isActiveRun
      ? "Versão ativa no ambiente"
      : row.isPrimary ? "Ambiente" : "Deploy histórico";

  let alerts = "";
  if (canManage && !envEnabled) {
    alerts += `<div class="alert alert-warn">Ambiente desativado — watch, deploy e probes pausados. Use Ativar para voltar a operar.</div>`;
  }
  const lastDeploy = data.lastDeploy || {};
  const alertMsg = row.isPrimary ? lastDeploy.message || data.lastDeployMessage
    : row.result === "failed" || row.result === "timeout" ? row.message : "";
  if (canManage && (data.deployPending || (data.shaInSync === false && repoSha !== "—" && deployedSha !== "—"))) {
    alerts += `<div class="alert alert-drift">Deploy pendente: disco <code>${OC.escapeHtml(repoSha)}</code> ≠ implantado <code>${OC.escapeHtml(deployedSha)}</code></div>`;
  }
  if (canManage && data.updatePending) {
    const origin = data.originShaShort || (data.originSha || "").slice(0, 7);
    alerts += `<div class="alert alert-pending">Atualização detectada no GitHub${origin ? ` (origin: <code>${OC.escapeHtml(origin)}</code>)` : ""}</div>`;
  }
  if (alertMsg) {
    const cls = (lastDeploy.result || data.lastDeployResult) === "warning" ? "alert alert-warn" : "alert alert-error";
    alerts += `<div class="${cls}">${OC.escapeHtml(OC.fixMojibake(alertMsg))}</div>`;
  } else if (canManage && runtime.error && phase !== "healthy") {
    alerts += `<div class="alert alert-error">${OC.escapeHtml(runtime.error)}</div>`;
  }

  const linkBtn = (key, label) => {
    const url = links[key];
    if (!url) return "";
    const cls = linksDisabled ? "btn btn-secondary btn-sm disabled" : "btn btn-secondary btn-sm";
    const href = linksDisabled ? "#" : url;
    return `<a class="${cls}" href="${OC.escapeHtml(href)}" target="_blank" rel="noopener">${label}</a>`;
  };
  const runResult = row.result || (row.isPrimary ? lastDeploy.result || data.lastDeployResult : null);
  const resultLabel = OC.STATUS_META[runResult]?.label || (runResult === "timeout" ? "Tempo limite excedido" : runResult) || "—";
  const duration = row.isRunning ? OC.formatLiveDuration(row.startedAt)
    : OC.formatDuration(row.durationSeconds == null ? null : Math.round(row.durationSeconds));
  const services = canManage ? OC.servicesHtml(data.services) : "";
  const repoUrl = OC.lastOverview?.repoUrl?.replace(/\/+$/, "").replace(/\.git$/, "");
  const commitUrl = /^[a-f0-9]{7,40}$/i.test(selectedSha) && /^https?:\/\//i.test(repoUrl || "")
    ? `${repoUrl}/commit/${selectedSha}` : row.isPrimary ? data.githubCommitUrl : "";

  body.innerHTML = `
    <div class="drawer-detail-heading">
      <div><code>${OC.escapeHtml(row.branch || "—")}</code><span>${OC.escapeHtml(runKindLabel)}</span></div>
      ${OC.statusBadgeHtml(row.statusKey)}
    </div>
    ${isCurrentDeploy ? `<div class="drawer-live-banner"><p>Deploy em andamento neste ambiente.</p><button type="button" class="btn btn-primary btn-sm" data-open-deploy-drawer="${OC.escapeHtml(row.environment)}">Ver deploy ao vivo</button></div>` : ""}
    ${alerts}
    <div class="drawer-tabs" role="tablist">
      <button type="button" class="drawer-tab ${OC.drawerActiveTab === "summary" ? "is-active" : ""}" data-drawer-tab="summary">Resumo</button>
      ${canManage ? `<button type="button" class="drawer-tab ${OC.drawerActiveTab === "database" ? "is-active" : ""}" data-drawer-tab="database">Banco</button>
      <button type="button" class="drawer-tab ${OC.drawerActiveTab === "env" ? "is-active" : ""}" data-drawer-tab="env">Variáveis</button>` : ""}
      <button type="button" class="drawer-tab ${OC.drawerActiveTab === "logs" ? "is-active" : ""}" data-drawer-tab="logs">Logs</button>
    </div>
    <div class="drawer-tab-panel drawer-detail-summary ${OC.drawerActiveTab === "summary" ? "is-active" : ""}" data-drawer-panel="summary" ${OC.drawerActiveTab === "summary" ? "" : "hidden"}>
      <section class="drawer-detail-card drawer-release-card">
        <div class="drawer-release-heading">
          <div>
            <h3>${row.isPrimary && !isCurrentDeploy ? "Versão implantada" : "Versão do deploy"}</h3>
            <code class="drawer-release-sha">${OC.escapeHtml(selectedSha)}</code>
          </div>
          <button type="button" class="btn btn-secondary btn-sm" data-copy-sha="${OC.escapeHtml(selectedSha)}" ${selectedSha === "—" ? "disabled" : ""}>Copiar SHA</button>
        </div>
        ${commitSubject ? `<p class="drawer-commit-subject">${OC.escapeHtml(commitSubject)}</p>` : ""}
        ${row.author ? `<p class="drawer-detail-muted">${OC.escapeHtml(row.author)}</p>` : ""}
        ${canManage || commitUrl ? `<div class="drawer-actions">
          ${canManage ? linkBtn("frontend", "Frontend") + linkBtn("api", "API") + linkBtn("health", "Health") : ""}
          ${commitUrl ? `<a class="btn btn-secondary btn-sm" href="${OC.escapeHtml(commitUrl)}" target="_blank" rel="noopener">GitHub</a>` : ""}
        </div>` : ""}
        ${canManage ? `<details class="drawer-detail-disclosure">
          <summary>Versões e sincronização</summary>
          <dl class="drawer-detail-fields">
            <div><dt>SHA implantado</dt><dd><code>${OC.escapeHtml(deployedSha)}</code></dd></div>
            <div><dt>Última versão estável</dt><dd><code>${OC.escapeHtml(lastGood)}</code></dd></div>
            <div><dt>SHA no disco</dt><dd><code>${OC.escapeHtml(repoSha)}</code></dd></div>
            <div><dt>Versão no health check</dt><dd><code>${OC.escapeHtml(runtime.version || "—")}</code></dd></div>
            <div><dt>Última sincronização</dt><dd>${OC.escapeHtml(OC.formatDate(data.lastSyncAt))}</dd></div>
          </dl>
        </details>` : ""}
      </section>
      <div${canManage ? ' class="drawer-detail-columns"' : ""}>
        <section class="drawer-detail-card">
          <h3>Execução do deploy</h3>
          <dl class="drawer-detail-fields">
            <div><dt>Início</dt><dd>${OC.escapeHtml(OC.formatDate(row.startedAt))}</dd></div>
            <div><dt>Término</dt><dd>${OC.escapeHtml(OC.formatDate(row.finishedAt))}</dd></div>
            <div><dt>Duração</dt><dd>${OC.escapeHtml(duration)}</dd></div>
            <div><dt>Resultado</dt><dd>${OC.escapeHtml(resultLabel)}</dd></div>
          </dl>
        </section>
        ${canManage ? `<section class="drawer-detail-card">
          <h3>Serviços do ambiente</h3>
          ${services || '<p class="drawer-detail-muted">Sem dados de serviços</p>'}
          ${OC.portalNotesHtml?.(data.portalRelease, !envEnabled || busy) || ""}
        </section>` : ""}
      </div>
      ${canManage ? `<section class="drawer-detail-card">
        <h3>Ações do ambiente</h3>
        <div class="drawer-actions">
          <button type="button" class="btn btn-primary btn-sm" id="drawer-btn-redeploy" ${!envEnabled || busy ? "disabled" : ""}>Reimplantar</button>
          <button type="button" class="btn btn-outline-danger btn-sm" id="drawer-btn-rollback" ${!canRollback || busy ? "disabled" : ""}>Rollback</button>
          <button type="button" class="${envEnabled ? "btn btn-outline-danger btn-sm" : "btn btn-secondary btn-sm"}" id="drawer-btn-toggle-env" ${busy ? "disabled" : ""}>${envEnabled ? "Desativar" : "Ativar"}</button>
          ${row.environment === "DEV" ? '<button type="button" class="btn btn-secondary btn-sm" id="drawer-btn-promote-hom" ' + (promoteDisabled ? "disabled" : "") + ' title="' + (!homEnabled ? "HOM desativado" : homBusy ? "HOM em deploy" : "Promover SHA ativo de DEV para HOM") + '">Promover → HOM</button>' : ""}
        </div>
        <p class="drawer-detail-muted">Rollback reverte o código. Migrações de banco podem exigir ação manual.</p>
        <details class="drawer-detail-disclosure">
          <summary>Reiniciar serviços</summary>
          <div class="drawer-actions">
            <button type="button" class="btn btn-secondary btn-sm drawer-restart" data-service="backend" ${!envEnabled || busy ? "disabled" : ""}>Backend</button>
            <button type="button" class="btn btn-secondary btn-sm drawer-restart" data-service="frontend" ${!envEnabled || busy ? "disabled" : ""}>Frontend</button>
            <button type="button" class="btn btn-secondary btn-sm drawer-restart" data-service="all" ${!envEnabled || busy ? "disabled" : ""}>Todos</button>
          </div>
        </details>
      </section>
      ${OC.supervisorControlsHtml?.(row.environment, data.blueGreen, !envEnabled || busy) || ""}` : ""}
    </div>
    ${canManage ? `<div class="drawer-tab-panel ${OC.drawerActiveTab === "database" ? "is-active" : ""}" data-drawer-panel="database" ${OC.drawerActiveTab === "database" ? "" : "hidden"}>
      <div id="drawer-database"><p class="loading-inline">Carregando métricas do banco…</p></div>
    </div>
    <div class="drawer-tab-panel ${OC.drawerActiveTab === "env" ? "is-active" : ""}" data-drawer-panel="env" ${OC.drawerActiveTab === "env" ? "" : "hidden"}>
      <div id="drawer-env"><p class="loading-inline">Carregando variáveis…</p></div>
    </div>` : ""}
    <div class="drawer-tab-panel ${OC.drawerActiveTab === "logs" ? "is-active" : ""}" data-drawer-panel="logs" ${OC.drawerActiveTab === "logs" ? "" : "hidden"}>
      <div id="drawer-logs"><p class="loading-inline">Carregando logs…</p></div>
    </div>
  `;

  body.querySelectorAll("[data-drawer-tab]").forEach((tab) => {
    tab.addEventListener("click", () => {
      OC.drawerActiveTab = tab.getAttribute("data-drawer-tab") || "summary";
      OC.setDrawerWide?.(OC.drawerActiveTab === "logs");
      body.querySelectorAll(".drawer-tab").forEach((t) => t.classList.toggle("is-active", t === tab));
      const target = OC.drawerActiveTab;
      body.querySelectorAll("[data-drawer-panel]").forEach((p) => {
        const active = p.getAttribute("data-drawer-panel") === target;
        p.classList.toggle("is-active", active);
        p.hidden = !active;
      });
      if (target === "database") OC.loadDrawerDatabase(row.environment);
      if (target === "env") OC.loadDrawerEnv(row.environment);
      if (target === "logs") OC.loadDrawerLogs(row.environment, row.sha, row.runId);
    });
  });

  body.querySelector("[data-copy-sha]")?.addEventListener("click", (e) => {
    const sha = e.currentTarget.getAttribute("data-copy-sha");
    OC.copyText(sha, { button: e.currentTarget, successMessage: "SHA copiado." });
  });

  document.getElementById("drawer-btn-rollback")?.addEventListener("click", async () => {
    const btn = document.getElementById("drawer-btn-rollback");
    await OC.withActionButton(btn, () => OC.runRollback(row.environment, "", (err, result) => {
      OC.afterActionRefresh(err, result, btn);
      if (!err && result?.ok) OC.closeDrawer();
    }));
  });

  document.getElementById("drawer-btn-redeploy")?.addEventListener("click", async () => {
    const btn = document.getElementById("drawer-btn-redeploy");
    await OC.withActionButton(btn, () => OC.runRedeploy(row.environment, row.sha !== "—" ? row.sha : "", (err, result) => {
      OC.afterActionRefresh(err, result, btn);
      if (!err && result?.ok) OC.closeDrawer();
    }));
  });

  document.getElementById("drawer-btn-promote-hom")?.addEventListener("click", async () => {
    const btn = document.getElementById("drawer-btn-promote-hom");
    await OC.withActionButton(btn, () => OC.runPromote("DEV", "HOM", (err, result) => {
      OC.afterActionRefresh(err, result, btn);
    }));
  });

  document.getElementById("drawer-btn-toggle-env")?.addEventListener("click", async () => {
    const btn = document.getElementById("drawer-btn-toggle-env");
    await OC.withActionButton(btn, async () => {
      const env = row.environment;
      const enabled = (OC.lastOverview?.environments?.[env]?.enabled) !== false;
      if (enabled) await OC.runDisableEnv(env, (err, result) => OC.afterActionRefresh(err, result, btn));
      else await OC.runEnableEnv(env, (err, result) => OC.afterActionRefresh(err, result, btn));
    });
  });

  body.querySelectorAll(".drawer-restart").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const service = btn.getAttribute("data-service") || "all";
      await OC.withActionButton(btn, () => OC.runRestartService(row.environment, service, (err, result) => {
        OC.afterActionRefresh(err, result, btn);
      }));
    });
  });
  OC.bindSupervisorControls?.(body, row.environment);
  OC.bindPortalNotes?.(body, row.environment);

  if (OC.drawerActiveTab === "logs") {
    OC.loadDrawerLogs(row.environment, row.sha, row.runId);
  }
};

OC.loadDrawerDatabase = async function loadDrawerDatabase(env) {
  const panel = document.getElementById("drawer-database");
  if (!panel) return;
  try {
    const data = await OC.fetchJson(`/api/v1/database/${env}`);
    if (!data.ok && data.error) {
      panel.innerHTML = `<p class="error-msg">${OC.escapeHtml(data.error)}</p>`;
      return;
    }
    const conns = data.connections || {};
    const byState = conns.byState || {};
    const locks = (data.blockingLocks || [])
      .map((l) => `<li>PID ${l.blockedPid} bloqueado por ${l.blockingPid}: ${OC.escapeHtml(l.query)}</li>`)
      .join("");
    const slow = (data.slowQueries || [])
      .map((q) => `<li>${OC.escapeHtml(q.query)} (${q.calls} calls, ${q.meanMs}ms médio)</li>`)
      .join("");
    const mig = data.migrations || {};
    const sizeLine = data.sizeHuman
      ? `<p>${OC.escapeHtml(data.sizeHuman)}</p>`
      : "";
    const connTotal =
      conns.total != null
        ? `<p>Total: ${conns.total}</p>`
        : "";
    const stateLines = Object.keys(byState).length
      ? Object.keys(byState)
          .map((k) => `<li>${OC.escapeHtml(k)}: ${byState[k]}</li>`)
          .join("")
      : "";
    const connStates = stateLines ? `<ul>${stateLines}</ul>` : "";
    const migLine =
      mig.pending != null ? `<p>Pendentes: ${mig.pending}</p>` : "";
    panel.innerHTML = `
      <div class="db-cards">
        <div class="db-card"><h4>Banco</h4><p><code>${OC.escapeHtml(data.database || "—")}</code></p>${sizeLine}</div>
        ${connTotal || connStates ? `<div class="db-card"><h4>Conexões</h4>${connTotal}${connStates}</div>` : ""}
        ${migLine ? `<div class="db-card"><h4>Migrações</h4>${migLine}</div>` : ""}
      </div>
      ${locks ? `<h4>Locks bloqueantes</h4><ul>${locks}</ul>` : ""}
      ${slow ? `<h4>Queries lentas</h4><ul>${slow}</ul>` : ""}
      ${data.slowQueriesNote ? `<p class="drawer-hint">${OC.escapeHtml(data.slowQueriesNote)}</p>` : ""}
      ${mig.output ? `<h4>showmigrations</h4><pre class="detail-pre">${OC.escapeHtml(mig.output)}</pre>` : ""}
    `;
  } catch (err) {
    panel.innerHTML = `<p class="error-msg">${OC.escapeHtml(err.message)}</p>`;
    if (err.code === 401 && OC.onUnauthorized) OC.onUnauthorized();
  }
};

OC.loadDrawerEnv = async function loadDrawerEnv(env) {
  const panel = document.getElementById("drawer-env");
  if (!panel) return;
  try {
    const data = await OC.fetchJson(`/api/v1/env/${env}`);
    const renderTable = (title, vars) => {
      const keys = Object.keys(vars || {}).sort();
      const rows = keys
        .map((key) => {
          const item = vars[key];
          const masked = item.masked ? " 🔒" : "";
          return `<tr><td><code>${OC.escapeHtml(key)}</code>${masked}</td><td><input class="env-input" data-scope="${title}" data-key="${OC.escapeHtml(key)}" value="${OC.escapeHtml(item.value)}" ${item.masked ? 'type="password"' : ""} /></td></tr>`;
        })
        .join("");
      return `<h4>${title}</h4><table class="env-table"><tbody data-env-tbody="${title}">${rows}</tbody></table>
        <button type="button" class="btn btn-secondary btn-sm env-add-var-btn" data-add-var="${title}">+ Nova variável</button>`;
    };
    panel.innerHTML = `
      ${renderTable("backend", data.backend)}
      ${renderTable("frontend", data.frontend)}
      <div class="drawer-actions">
        <button type="button" class="btn btn-primary btn-sm" id="drawer-env-save">Salvar e sincronizar</button>
      </div>
      <p class="drawer-hint">Segredos mascarados não são alterados se mantiver ••••••••</p>
    `;
    OC.bindEnvVarInputs(panel, () => {});
    document.getElementById("drawer-env-save")?.addEventListener("click", async () => {
      let payload;
      try {
        payload = OC.collectEnvPayload(panel);
      } catch (err) {
        window.alert(err.message);
        return;
      }
      if (env === "MAIN") {
        if (!window.confirm("Confirmar alterações em MAIN?")) return;
        payload.confirmMain = true;
      }
      try {
        await OC.putJson(`/api/v1/env/${env}`, payload);
        window.alert("Variáveis atualizadas.");
        OC.loadDrawerEnv(env);
      } catch (err) {
        window.alert(err.message || "Falha ao salvar");
      }
    });
  } catch (err) {
    panel.innerHTML = `<p class="error-msg">${OC.escapeHtml(err.message)}</p>`;
    if (err.code === 401 && OC.onUnauthorized) OC.onUnauthorized();
  }
};

OC.loadDrawerLogs = async function loadDrawerLogs(env, sha, runId) {
  const panel = document.getElementById("drawer-logs");
  if (!panel) return;

  const seq = ++OC.drawerLogsLoadSeq;
  panel.innerHTML = `<p class="loading-inline">Carregando logs…</p>`;

  try {
    const query = sha && sha !== "—" && sha !== "unknown" ? `?sha=${encodeURIComponent(sha)}` : "";
    const data = await OC.fetchJson(`/api/v1/commits/${env}${query}`);
    if (seq !== OC.drawerLogsLoadSeq) return;

    const gitLog = data.gitLog || "(sem dados git)";
    const gitShow = data.gitShowStat || "";
    const deployLines = (data.deployLogExcerpt || []).join("\n");
    const syncLines = (data.syncLogExcerpt || []).join("\n");

    let runBlock = "";
    let resolvedRunId = runId || "";
    if (!resolvedRunId && sha && sha !== "—") {
      try {
        const bySha = await OC.fetchJson(`/api/v1/runs/${env}?sha=${encodeURIComponent(sha)}`);
        if (bySha.found) resolvedRunId = bySha.runId;
      } catch {
        /* ignore */
      }
    }
    if (seq !== OC.drawerLogsLoadSeq) return;

    if (resolvedRunId) {
      try {
        const runData = await OC.fetchJson(`/api/v1/runs/${env}?runId=${encodeURIComponent(resolvedRunId)}`);
        if (seq !== OC.drawerLogsLoadSeq) return;
        if (runData.found) {
          const summary = runData.summary || {};
          const failureHtml = OC.deployFailureHtml ? OC.deployFailureHtml(runData.lastError, runData) : "";
          const timelineHtml = OC.renderRunLogsTimeline
            ? OC.renderRunLogsTimeline(runData, {
                expandedSteps: OC.detailLogsExpandedSteps,
                scrollKeyPrefix: "detail:",
              })
            : "";
          runBlock = `
            <div class="drawer-run-block">
              <div class="drawer-run-head">
                <h3>Run ${OC.escapeHtml(resolvedRunId)}</h3>
                <button type="button" class="btn btn-secondary btn-sm" data-copy-run-log="${OC.escapeHtml(resolvedRunId)}">Copiar log completo</button>
              </div>
              ${summary.branch ? `<p class="drawer-run-meta">Branch: <code>${OC.escapeHtml(summary.branch)}</code> · ${OC.escapeHtml(summary.fromSha || "—")} → ${OC.escapeHtml(summary.toSha || "—")}</p>` : ""}
              ${failureHtml}
              <div class="deploy-timeline drawer-run-timeline" aria-label="Logs por etapa">${timelineHtml}</div>
            </div>`;
        }
      } catch {
        runBlock = "";
      }
    }

    if (seq !== OC.drawerLogsLoadSeq) return;

    const deployFallback = deployLines
      ? `<h4>Deploy log (legado)</h4>${OC.renderPlainTextLogHtml(deployLines, 200, "detail:deploy-legacy")}`
      : `<p class="empty-hint">Nenhum trecho de deploy encontrado para este commit.</p>`;

    panel.innerHTML = `
      ${runBlock}
      <details class="drawer-log-extra" open>
        <summary>Git e sync</summary>
        <h4>Git — mensagem</h4>
        ${OC.renderPlainTextLogHtml(gitLog, 200, "detail:git-msg")}
        ${gitShow ? `<h4>Git — arquivos</h4>${OC.renderPlainTextLogHtml(gitShow, 300, "detail:git-files")}` : ""}
        ${runBlock ? "" : deployFallback}
        ${syncLines ? `<h4>Sync log</h4>${OC.renderPlainTextLogHtml(syncLines, 200, "detail:sync")}` : ""}
      </details>
    `;

    if (!runBlock && !runId && !resolvedRunId) {
      panel.insertAdjacentHTML(
        "afterbegin",
        `<p class="drawer-hint">Run ID nao disponivel para este evento; exibindo apenas trechos legados por SHA.</p>`
      );
    }

    const timelineRoot = panel.querySelector(".drawer-run-timeline");
    if (timelineRoot) {
      OC.bindTimelineToggle(timelineRoot, OC.detailLogsExpandedSteps);
      OC.bindTimelineLogScroll(timelineRoot, "detail:");
    }

    panel.querySelectorAll(".detail-log-view[data-log-scroll-key]").forEach((el) => {
      const key = el.getAttribute("data-log-scroll-key");
      if (key) OC.applySmartLogScroll(el, key);
    });

    OC.resetDrawerBodyScroll?.();

    panel.querySelectorAll('[data-copy-deploy-error]').forEach(button => {
      if (button.dataset.deployCopyBound) return;
      button.dataset.deployCopyBound = '1';
      button.addEventListener('click', () => OC.copyText(button.getAttribute('data-copy-deploy-error'), { button, successMessage: 'Erro copiado.' }));
    });

    panel.querySelector("[data-copy-run-log]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      const currentRunId = button.getAttribute("data-copy-run-log");
      if (!currentRunId || button.disabled) return;
      button.disabled = true;
      const label = button.textContent;
      button.textContent = 'Buscando log…';
      try {
        const result = await OC.fetchJson(`/api/v1/runs/${encodeURIComponent(env)}/copy/${encodeURIComponent(currentRunId)}`, { timeoutMs: 60000 });
        if (!result.ok) throw new Error(result.error || 'Não foi possível carregar o log.');
        button.textContent = label;
        await OC.copyText(result.text, { button, successMessage: result.truncated ? 'Parte do log copiada; o limite de tamanho foi atingido.' : 'Log copiado.' });
        if (result.truncated || result.warnings?.length) OC.showToast?.(result.truncated ? 'O log excedeu o limite de cópia; o conteúdo está incompleto.' : result.warnings.join('; '), 'warn');
      } catch (err) {
        OC.showToast?.(err.message || 'Falha ao copiar o log.', 'error');
      } finally {
        button.disabled = false;
        if (button.textContent === 'Buscando log…') button.textContent = label;
      }
    });
  } catch (err) {
    if (seq !== OC.drawerLogsLoadSeq) return;
    panel.innerHTML = `<p class="error-msg">${OC.escapeHtml(err.message)}</p>`;
    if (err.code === 401 && OC.onUnauthorized) OC.onUnauthorized();
  }
};

OC.bindDrawer = function bindDrawer() {
  document.getElementById("drawer-close")?.addEventListener("click", OC.closeDrawer);
  document.getElementById("drawer-overlay")?.addEventListener("click", OC.closeDrawer);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") OC.closeDrawer();
  });
};
})();
