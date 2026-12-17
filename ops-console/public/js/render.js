/* global window */
(function () {
  window.OpsConsole = window.OpsConsole || {};
  const OC = window.OpsConsole;

  OC.expandedEnvCards = OC.expandedEnvCards || new Set();

  OC.refreshHomeHostSummary = OC.refreshHomeHostSummary || async function refreshHomeHostSummary() {
    const age = Date.now() - Number(OC._homeHostFetchedAt || 0);
    if (OC._homeHostInFlight || (OC.lastHostSummary && age < 10000)) return OC._homeHostInFlight;
    OC._homeHostInFlight = OC.fetchJson("/api/v1/host/summary")
      .then((data) => {
        OC.lastHostSummary = data;
        OC._homeHostFetchedAt = Date.now();
        if (OC.currentRoute?.view === "deploy" && OC.lastOverview) OC.renderDeployHomeShell?.(OC.lastOverview);
      })
      .catch(() => {
        const previous = OC.lastHostSummary || {};
        OC.lastHostSummary = { ...previous, collector: { ...(previous.collector || {}), status: "stale" } };
        OC._homeHostFetchedAt = Date.now();
        if (OC.currentRoute?.view === "deploy" && OC.lastOverview) OC.renderDeployHomeShell?.(OC.lastOverview);
      })
      .finally(() => { OC._homeHostInFlight = null; });
    return OC._homeHostInFlight;
  };

  async function ensureDeployRuntime(feature) {
    try {
      await OC.ensureFeature?.(feature || "deployDetails");
    } catch (error) {
      const now = Date.now();
      if (feature === "deployDetails" || now - (OC._deployRuntimeErrorAt || 0) >= 30000) {
        OC.showToast?.(`Não foi possível carregar os detalhes de deploy: ${error.message || error}`, "error");
        OC._deployRuntimeErrorAt = now;
      }
      throw error;
    }
    if (OC.bindDrawer && !OC._drawerEventsBound) {
      OC.bindDrawer();
      OC._drawerEventsBound = true;
    }
    if (OC.bindDeployDrawerEvents && !OC._deployDrawerEventsBound) {
      OC.bindDeployDrawerEvents();
      OC._deployDrawerEventsBound = true;
    }
  }

  OC.rowDurationLabel = function rowDurationLabel(row) {
    if (row.isRunning) return `Rodando · ${OC.formatLiveDuration(row.startedAt)}`;
    if (row.durationSeconds != null) return `${OC.STATUS_META[row.statusKey]?.label || "Concluído"} · ${OC.formatDuration(row.durationSeconds)}`;
    if (row.finishedAt && row.startedAt) {
      const sec = Math.floor((parseTime(row.finishedAt) - parseTime(row.startedAt)) / 1000);
      if (sec > 0) return `Duração · ${OC.formatDuration(sec)}`;
    }
    return OC.STATUS_META[row.statusKey]?.label || "—";
  };

  function parseTime(iso) {
    if (!iso) return 0;
    const t = new Date(iso).getTime();
    return Number.isNaN(t) ? 0 : t;
  }

  function envPrimaryRow(envName, overview) {
    const rows = OC.buildEnvRows(overview);
    return rows.find((r) => r.environment === envName);
  }

  function deployingBannerHtml(name, data) {
    if (OC.deployProgressBannerHtml) return OC.deployProgressBannerHtml(name, data);
    const phase = data.displayPhase || data.phase;
    if (phase !== "deploying") return "";
    return "";
  }

  function blockedDeployBannerHtml(name, data) {
    const blockedSha = data.deployState?.blockedSha || data.blockedSha;
    if (!blockedSha) return "";
    const reason = data.deployState?.blockedReason || data.blockedReason || "deploy_failed";
    const busy = (data.displayPhase || data.phase) === "deploying";
    return `
      <div class="env-deploy-banner env-blocked-banner" data-env-blocked="${name}">
        <div class="env-deploy-banner-head">
          <span class="env-deploy-label">Deploy pausado</span>
          <code class="env-deploy-sha">${OC.escapeHtml(blockedSha)}</code>
          <span class="detail-muted">· ${OC.escapeHtml(reason)}</span>
        </div>
        <p class="detail-muted">O watcher nao repete este commit apos falha. Use o botao abaixo para limpar o bloqueio e publicar o commit mais recente do remoto.</p>
        <button type="button" class="btn btn-primary btn-sm" data-card-action="clear-block" data-env="${name}" ${busy ? "disabled" : ""}>Limpar bloqueio e deployar</button>
       </div>`;
  }

  function localChangesBannerHtml(name, data) {
    const wt = data.gitWorktree;
    if (!wt?.dirty) return "";
    const reason =
      wt.reason || "Working tree com alteracoes locais. Resolva manualmente antes de atualizar.";
    const locations = (wt.locations || []).filter((loc) => loc.dirty);
    const detail = locations.length
      ? locations
          .map((loc) => {
            const label = loc.label || loc.id || "repositorio";
            return loc.changeCount ? `${label} (${loc.changeCount})` : label;
          })
          .join(" · ")
      : "";
    return `
      <div class="env-deploy-banner env-local-changes-banner" data-env-local-changes="${name}">
        <div class="env-deploy-banner-head">
          <span class="env-deploy-label">Alterações locais</span>
          ${detail ? `<span class="detail-muted">· ${OC.escapeHtml(detail)}</span>` : ""}
        </div>
        <p class="detail-muted">${OC.escapeHtml(reason)}</p>
      </div>`;
  }

  function shortCommit(value) {
    if (!value || value === "—") return "—";
    return String(value).slice(0, 8);
  }

  function envReleaseSummaryHtml(data) {
    const phase = data.displayPhase || data.phase;
    const busy = phase === "deploying";
    const deployedSha = OC.resolveCommitSha(data);
    const repoSha = data.repoSha || data.currentCommit?.sha || data.gitSha || "";
    const deployedAt = busy
      ? data.lastDeployStartedAt || data.deployState?.startedAt
      : data.deployedAt || data.lastDeployFinishedAt;
    const timeLabel = deployedAt
      ? busy
        ? `desde ${OC.formatTimeShort(deployedAt)}`
        : OC.formatRelativeTime(deployedAt)
      : "Sem registro";

    let syncLabel = "Verificando";
    let syncClass = "is-muted";
    if (data.enabled === false) {
      syncLabel = "Pausado";
    } else if (data.deployPending) {
      syncLabel = "Atualização pendente";
      syncClass = "is-warn";
    } else if (data.shaInSync === false) {
      syncLabel = "Versão divergente";
      syncClass = "is-alert";
    } else if (data.shaInSync === true || (repoSha && deployedSha !== "—" && repoSha === deployedSha)) {
      syncLabel = "Sincronizado";
      syncClass = "is-ok";
    }

    return `<dl class="summary-release-grid" aria-label="Versão implantada">
      <div class="summary-release-item">
        <dt>${busy ? "Alvo" : "Versão"}</dt>
        <dd><code title="${OC.escapeHtml(deployedSha)}">${OC.escapeHtml(shortCommit(deployedSha))}</code></dd>
      </div>
      <div class="summary-release-item">
        <dt>${busy ? "Deploy iniciado" : "Implantado"}</dt>
        <dd>${OC.escapeHtml(timeLabel || "—")}</dd>
      </div>
      <div class="summary-release-item">
        <dt>Repositório</dt>
        <dd><span class="summary-sync ${syncClass}">${OC.escapeHtml(syncLabel)}</span></dd>
      </div>
    </dl>`;
  }

  function envExpandPanelHtml(name, data, isExpanded) {
    const deployedSha = OC.resolveCommitSha(data);
    const previousSha = OC.resolveDeployedSha ? OC.resolveDeployedSha(data) : data.activeSha;
    const repoSha = data.repoSha || data.currentCommit?.sha || data.gitSha || "—";
    const subject = OC.resolveCommitSubject(data);
    const diskMatch =
      !data.deployPending && data.shaInSync !== false && deployedSha !== "—" && repoSha !== "—";
    const phase = data.displayPhase || data.phase;
    const envEnabled = data.enabled !== false;
    const busy = phase === "deploying";
    const timeLabel = busy
      ? `iniciado ${OC.formatTimeShort(data.lastDeployStartedAt || data.deployState?.startedAt)}`
      : `implantado ${OC.formatRelativeTime(data.deployedAt || data.lastDeployFinishedAt)}`;
    const lastGood = data.lastGoodSha || data.deployState?.lastGoodSha || "";
    const canRollback = envEnabled && !busy && !!lastGood;
    const localChanges = Boolean(data.gitWorktree?.dirty);
    const redeployDisabled = !envEnabled || busy || localChanges;
    const redeployTitle = localChanges
      ? "Resolva as alteracoes locais antes de fazer redeploy"
      : "";
    const expandClass = isExpanded ? "env-card-expand" : "env-card-expand hidden";
    const toggleAction = envEnabled ? "disable-env" : "enable-env";
    const toggleLabel = envEnabled ? "Desativar" : "Ativar";
    const toggleClass = envEnabled ? "btn btn-outline-danger btn-sm" : "btn btn-primary btn-sm";
    const toggleDisabled = busy ? "disabled" : "";

    return `
      <div class="${expandClass}" id="env-config-${name}" data-env-expand="${name}">
        <div class="env-expand-panel">
          <h4 class="env-expand-title">Detalhes do deploy</h4>
          <dl class="detail-grid env-expand-grid">
            <dt class="detail-label">${busy ? "Alvo" : "Commit"}</dt>
            <dd class="detail-value"><code>${OC.escapeHtml(deployedSha)}</code>${busy && previousSha && previousSha !== "—" && previousSha !== deployedSha ? ` <span class="detail-muted">(anterior ${OC.escapeHtml(previousSha)})</span>` : ""}</dd>
            <dt class="detail-label">Mensagem</dt>
            <dd class="detail-value detail-subject">${OC.escapeHtml(subject || "—")}</dd>
            <dt class="detail-label">${busy ? "Início" : "Implantado"}</dt>
            <dd class="detail-value"><span class="detail-muted">${OC.escapeHtml(timeLabel)}</span></dd>
            <dt class="detail-label">No disco</dt>
            <dd class="detail-value"><code>${OC.escapeHtml(repoSha)}</code> ${diskMatch ? '<span class="disk-ok">✓</span>' : '<span class="disk-warn">≠</span>'}</dd>
          </dl>
          <div class="env-expand-action-group">
            <p class="env-expand-action-label">Configuração</p>
            <div class="env-expand-actions">
              <a class="btn btn-secondary btn-sm" href="/env/${name}">Variáveis</a>
              <a class="btn btn-secondary btn-sm" href="/database/${name}">Banco</a>
              ${data.githubCommitUrl ? `<a class="btn btn-secondary btn-sm" href="${data.githubCommitUrl}" target="_blank" rel="noopener">GitHub ↗</a>` : ""}
            </div>
          </div>
          <div class="env-expand-action-group env-expand-action-group--operational">
            <p class="env-expand-action-label">Ações operacionais</p>
            <div class="env-expand-actions">
              <button type="button" class="btn btn-primary btn-sm" data-card-action="redeploy" data-env="${name}" title="${OC.escapeHtml(redeployTitle)}" ${redeployDisabled ? "disabled" : ""}>Re-deploy</button>
              <button type="button" class="btn btn-outline-danger btn-sm" data-card-action="rollback" data-env="${name}" title="${canRollback ? "Restaurar a última versão estável" : "Nenhuma versão estável disponível"}" ${!canRollback ? "disabled" : ""}>Rollback</button>
              ${busy && envEnabled ? `<button type="button" class="btn btn-danger btn-sm" data-card-action="cancel-deploy" data-env="${name}">Cancelar deploy</button>` : ""}
              <button type="button" class="${toggleClass}" data-card-action="${toggleAction}" data-env="${name}" ${toggleDisabled}>${toggleLabel}</button>
            </div>
          </div>
        </div>
      </div>`;
  }

  OC.envCardFingerprint = function envCardFingerprint(data) {
    if (!data) return "";
    const services = (data.services || [])
      .map((s) => `${s.id}:${s.status}:${s.port || ""}:${s.database || ""}:${s.connections ?? ""}:${s.sizeHuman || ""}`)
      .join(",");
    const links = data.links || {};
    return [
      data.enabled === false ? "0" : "1",
      data.branch || "",
      data.displayPhase || data.phase || "",
      data.pipelineStatus || "",
      data.deployState?.status || "",
      data.deployState?.runId || "",
      data.blueGreen?.phase || "",
      data.blueGreen?.backgroundUpdateBlocked ? "1" : "0",
      data.deployProgress?.currentStep?.label || "",
      data.deployProgress?.currentStep?.status || "",
      data.runtime?.reachable ? "1" : "0",
      data.runtime?.status || "",
      data.runtime?.database || "",
      data.repoSha || data.currentCommit?.sha || "",
      data.shaInSync === false ? "0" : data.shaInSync === true ? "1" : "",
      data.deployPending ? "1" : "0",
      data.deployedAt || data.lastDeployFinishedAt || "",
      links.frontend || "",
      links.health || "",
      links.api || "",
      services,
      data.lastDeployMessage || "",
      data.gitSha || data.deployedSha || "",
      data.gitWorktree?.dirty ? "1" : "0",
      (data.gitWorktree?.locations || [])
        .filter((loc) => loc.dirty)
        .map((loc) => `${loc.id}:${loc.changeCount || 0}`)
        .join(","),
    ].join("|");
  };

  OC.patchSummaryCard = function patchSummaryCard(name, data, overview) {
    const root = document.getElementById("env-summary");
    if (!root) return false;
    let card = root.querySelector(`[data-env="${name}"]`);
    const statusKey = OC.summaryStatusKey(data);
    const isExpanded = OC.expandedEnvCards.has(name);
    const html = OC.renderSummaryCardHtml(name, data, statusKey, isExpanded);
    if (!card) {
      root.insertAdjacentHTML("beforeend", html);
      return true;
    }
    const fp = card.getAttribute("data-fingerprint") || "";
    const nextFp = OC.envCardFingerprint(data);
    if (fp === nextFp) return false;
    card.outerHTML = html;
    return true;
  };

  OC.renderSummaryCardHtml = function renderSummaryCardHtml(name, data, statusKey, isExpanded) {
    const links = data.links || {};
    const linkChip = (url, label, extraClass) =>
      url
        ? `<a class="link-chip ${extraClass || ""}" href="${url}" target="_blank" rel="noopener">${label}<span class="link-chip-external" aria-hidden="true">↗</span></a>`
        : "";
    const services = data.services || [];
    const healthyServices = services.filter((service) => service.status === "ok").length;
    const serviceTone = !services.length
      ? "is-muted"
      : healthyServices === services.length
        ? "is-ok"
        : services.some((service) => service.status === "fail")
          ? "is-alert"
          : "is-warn";
    const serviceSummary = services.length ? `${healthyServices}/${services.length} saudáveis` : "Sem dados";
    const disabledClass = data.enabled === false ? " summary-card--disabled" : "";
    const localChanges = Boolean(data.gitWorktree?.dirty);
    return `
        <article class="summary-card status-border-${OC.STATUS_META[statusKey]?.badgeClass || "idle"}${disabledClass}${isExpanded ? " is-config-expanded" : ""}${localChanges ? " has-local-changes" : ""}" data-env="${name}" data-fingerprint="${OC.escapeHtml(OC.envCardFingerprint(data))}" aria-label="Ambiente ${name}">
          <header class="summary-card-header">
            <div class="summary-card-title">
              <h3 class="summary-env-name">${name}</h3>
              <span class="summary-env-branch"><code>${OC.escapeHtml(data.branch || "—")}</code></span>
              ${localChanges ? `<span class="status-badge status-running summary-local-changes-badge">Alterações locais</span>` : ""}
            </div>
            <div class="summary-card-tools">
              ${OC.statusBadgeHtml(statusKey, "summary-badge")}
            </div>
          </header>
          ${blockedDeployBannerHtml(name, data)}
          ${localChangesBannerHtml(name, data)}
          ${deployingBannerHtml(name, data)}
          ${data.blueGreen?.backgroundUpdateBlocked ? `
            <div class="env-deploy-banner env-blocked-banner" role="status">
              <strong>Atualização do supervisor bloqueada</strong>
              <p>Consulte os detalhes dos workers para retomar a atualização.</p>
              <button type="button" class="btn btn-primary btn-sm" data-open-deploy-drawer="${OC.escapeHtml(name)}">Ver detalhes do deploy</button>
            </div>` : ""}
          ${envReleaseSummaryHtml(data)}
          <section class="summary-card-services">
            <div class="summary-section-heading">
              <span>Serviços</span>
              <span class="summary-service-count ${serviceTone}">${OC.escapeHtml(serviceSummary)}</span>
            </div>
            ${OC.servicesHtml(services) || `<p class="summary-empty">Sem dados de serviços</p>`}
          </section>
          ${envExpandPanelHtml(name, data, isExpanded)}
          <footer class="summary-card-footer">
            <div class="summary-card-actions-row summary-card-access">
              ${linkChip(links.frontend, "Abrir aplicação", "link-chip-primary")}
              ${linkChip(links.health, "Health")}
              ${linkChip(links.api, "API")}
            </div>
            <div class="summary-card-actions-row summary-card-actions-meta">
              <button type="button" class="card-meta-btn ${isExpanded ? "is-active" : ""}" data-card-toggle="config" data-env="${name}" aria-controls="env-config-${name}" aria-expanded="${isExpanded ? "true" : "false"}" title="Configuração e ações de deploy">
                <span class="card-meta-icon" aria-hidden="true">⚙</span> Gerenciar
              </button>
              <button type="button" class="card-meta-btn" data-card-toggle="history" data-env="${name}" title="Histórico de deploys">
                <span class="card-meta-icon" aria-hidden="true">🕘</span> Histórico
              </button>
            </div>
          </footer>
        </article>`;
  };

  OC.renderSummaryCards = function renderSummaryCards(overview, options = {}) {
    const root = document.getElementById("env-summary");
    if (!root) return;

    const environments = overview?.environments || {};
    const incremental = options.incremental === true;
    let rebound = false;

    if (incremental) {
      OC.ENV_ORDER.filter((name) => environments[name]).forEach((name) => {
        if (OC.patchSummaryCard(name, environments[name], overview)) {
          rebound = true;
        }
      });
    } else {
      root.innerHTML = OC.ENV_ORDER.filter((name) => environments[name])
        .map((name) => {
          const data = environments[name];
          const statusKey = OC.summaryStatusKey(data);
          const isExpanded = OC.expandedEnvCards.has(name);
          return OC.renderSummaryCardHtml(name, data, statusKey, isExpanded);
        })
        .join("");
      rebound = true;
    }

    if (rebound || !incremental) {
      OC.bindEnvCardEvents(overview);
      if (OC.bindDeployProgressEvents) OC.bindDeployProgressEvents();
      if (OC.bindDeployDrawerEvents && !OC._deployDrawerEventsBound) {
        OC.bindDeployDrawerEvents();
        OC._deployDrawerEventsBound = true;
      }
      if (OC.syncDeployProgress) OC.syncDeployProgress(overview);
      else if ((OC.getRunningEnvironments?.(overview) || []).length) {
        ensureDeployRuntime("deployProgress").then(() => {
          if (OC.currentRoute?.view !== "deploy") return;
          OC.renderSummaryCards(OC.lastOverview || overview);
          OC.bindDeployProgressEvents?.();
          OC.syncDeployProgress?.(OC.lastOverview || overview);
        }).catch(() => {});
      }
    }
  };

  OC.bindEnvCardEvents = function bindEnvCardEvents(overview) {
    document.querySelectorAll("[data-card-toggle]").forEach((btn) => {
      if (btn.dataset.cardToggleBound) return;
      btn.dataset.cardToggleBound = "1";
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const env = btn.getAttribute("data-env");
        const mode = btn.getAttribute("data-card-toggle");
        if (mode === "config") {
          OC.toggleEnvConfigExpand(env);
        } else if (mode === "history") {
          try {
            await ensureDeployRuntime("deployDetails");
            OC.openEnvHistoryDrawer(env, OC.lastOverview || overview, btn);
          } catch { /* ensureDeployRuntime already reports the error. */ }
        }
      });
    });

    document.querySelectorAll("[data-card-action]").forEach((btn) => {
      if (btn.dataset.cardActionBound) return;
      btn.dataset.cardActionBound = "1";
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const action = btn.getAttribute("data-card-action");
        const env = btn.getAttribute("data-env");
        await OC.withActionButton(btn, async () => {
          if (action === "rollback") {
            await OC.runRollback(env, "", (err, result) => OC.afterActionRefresh(err, result, btn));
          } else if (action === "redeploy") {
            await OC.runRedeploy(env, "", (err, result) => OC.afterActionRefresh(err, result, btn));
          } else if (action === "clear-block") {
            await OC.runClearBlockRedeploy(env, (err, result) => OC.afterActionRefresh(err, result, btn));
          } else if (action === "cancel-deploy") {
            await OC.runCancelDeploy(env, (err, result) => OC.afterActionRefresh(err, result, btn));
          } else if (action === "disable-env") {
            await OC.runDisableEnv(env, (err, result) => OC.afterActionRefresh(err, result, btn));
          } else if (action === "enable-env") {
            await OC.runEnableEnv(env, (err, result) => OC.afterActionRefresh(err, result, btn));
          }
        });
      });
    });
  };

  OC.toggleEnvConfigExpand = function toggleEnvConfigExpand(envName) {
    const panel = document.querySelector(`[data-env-expand="${envName}"]`);
    const card = document.querySelector(`.summary-card[data-env="${envName}"]`);
    const btn = document.querySelector(`[data-card-toggle="config"][data-env="${envName}"]`);
    if (!panel || !card) return;

    const willExpand = panel.classList.contains("hidden");
    if (willExpand) {
      OC.expandedEnvCards.add(envName);
      panel.classList.remove("hidden");
      card.classList.add("is-config-expanded");
      btn?.classList.add("is-active");
      btn?.setAttribute("aria-expanded", "true");
    } else {
      OC.expandedEnvCards.delete(envName);
      panel.classList.add("hidden");
      card.classList.remove("is-config-expanded");
      btn?.classList.remove("is-active");
      btn?.setAttribute("aria-expanded", "false");
    }
  };

  OC.renderHistoryDrawerSkeleton = function renderHistoryDrawerSkeleton(envName) {
    const body = document.getElementById("drawer-body");
    if (!body) return;
    body.innerHTML = `
      <div class="history-drawer-loading">
        <div class="loading-spinner"></div>
        <p>Carregando histórico de ${OC.escapeHtml(envName)}…</p>
      </div>`;
  };

  OC.openEnvHistoryDrawer = async function openEnvHistoryDrawer(envName, overview, triggerBtn) {
    overview = overview || OC.lastOverview;
    if (!overview) return;

    OC.drawerMode = "history";
    OC.historyDrawerEnv = envName;

    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.classList.add("is-loading");
    }

    const overlay = document.getElementById("drawer-overlay");
    const drawer = document.getElementById("deployment-drawer");
    const title = document.getElementById("drawer-title");
    if (title) title.textContent = `Histórico — ${envName}`;

    overlay?.classList.remove("hidden");
    overlay?.setAttribute("aria-hidden", "false");
    drawer?.classList.remove("hidden");
    drawer?.classList.add("open");
    drawer?.setAttribute("aria-hidden", "false");
    document.body.classList.add("drawer-open");
    OC.setDrawerWide?.(true);

    OC.renderHistoryDrawerSkeleton(envName);

    try {
      let rows = OC.getHistoryForEnv(overview, envName);
      if (OC.historyRowsNeedEnrich(rows)) {
        rows = await OC.enrichEventSubjects(rows);
      }
      OC.renderHistoryDrawerContent(envName, rows, overview);
    OC.resetDrawerBodyScroll?.();
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.classList.remove("is-loading");
      }
    }
  };

  OC.drawerHistoryRowHtml = function drawerHistoryRowHtml(row, envData) {
    const data = envData || row.envData || {};
    const subject = OC.truncate(row.subject || row.message || "", 72);
    const time = row.startedAt ? OC.formatDate(row.startedAt) : "—";
    const isActive = OC.isHistoryRowActive ? OC.isHistoryRowActive(row, data) : false;
    const durationClass = row.isRunning ? "row-duration live-duration" : "row-duration";
    const durationAttr = row.isRunning && row.startedAt ? ` data-started="${OC.escapeHtml(row.startedAt)}"` : "";
    const logsBtn = row.runId
      ? `<button type="button" class="btn btn-secondary btn-sm" data-action="run-logs" data-run-id="${OC.escapeHtml(row.runId)}">Ver logs</button>`
      : `<button type="button" class="btn btn-secondary btn-sm" disabled title="Run ID indisponivel para este evento">Ver logs</button>`;

    return `<article class="history-row drawer-history-row ${row.isRunning ? "is-running" : ""} ${isActive ? "is-active-deploy" : ""}" data-row-id="${OC.escapeHtml(row.id)}" data-env="${OC.escapeHtml(row.environment)}">
      <div class="history-row-main">
        <div class="history-row-top">
          ${OC.statusBadgeHtml(row.statusKey)}
          ${row.isRunning ? '<span class="running-badge">Rodando</span>' : ""}
          ${isActive ? '<span class="active-badge">Ativo</span>' : ""}
        </div>
        <div class="history-commit-block">
          <code class="history-sha-prominent">${OC.escapeHtml(row.sha || "—")}</code>
          ${subject ? `<p class="history-subject">${OC.escapeHtml(subject)}</p>` : ""}
        </div>
        <p class="history-meta">
          <span>${OC.escapeHtml(row.author || "—")}</span>
          <span class="meta-sep">·</span>
          <span>${OC.escapeHtml(time)}</span>
          <span class="meta-sep">·</span>
          <span class="${durationClass}"${durationAttr}>${OC.escapeHtml(OC.rowDurationLabel(row))}</span>
        </p>
      </div>
      <div class="history-row-actions">
        ${logsBtn}
        <button type="button" class="btn btn-secondary btn-sm" data-action="details">Detalhes</button>
      </div>
    </article>`;
  };

  OC.patchHistoryDrawerRows = function patchHistoryDrawerRows(envName, rows, overview) {
    const list = document.querySelector(".drawer-history-list");
    if (!list) return false;
    const articles = Array.from(list.querySelectorAll("[data-row-id]"));
    if (articles.length !== rows.length || articles.some((article, index) => article.dataset.rowId !== rows[index].id)) {
      return false;
    }

    rows.forEach((row, index) => {
      const article = articles[index];
      const badgeHost = article.querySelector(".history-row-top");
      if (badgeHost) {
        const data = overview?.environments?.[envName] || row.envData || {};
        const isActive = OC.isHistoryRowActive ? OC.isHistoryRowActive(row, data) : false;
        article.classList.toggle("is-running", !!row.isRunning);
        article.classList.toggle("is-active-deploy", !!isActive);
        badgeHost.innerHTML = `${OC.statusBadgeHtml(row.statusKey)}${row.isRunning ? '<span class="running-badge">Rodando</span>' : ""}${isActive ? '<span class="active-badge">Ativo</span>' : ""}`;
      }
      const dur = article.querySelector(".row-duration, .live-duration");
      if (dur) {
        dur.textContent = OC.rowDurationLabel(row);
        dur.className = row.isRunning ? "row-duration live-duration" : "row-duration";
        if (row.isRunning && row.startedAt) dur.setAttribute("data-started", row.startedAt);
        else dur.removeAttribute("data-started");
      }
    });

    const countEl = document.querySelector(".drawer-history-count");
    if (countEl) countEl.textContent = `${rows.length} evento(s)`;
    return true;
  };

  OC.renderHistoryDrawerContent = function renderHistoryDrawerContent(envName, rows, overview) {
    const body = document.getElementById("drawer-body");
    if (!body) return;

    const data = overview?.environments?.[envName] || {};
    const orderedRows = [...rows.filter((row) => row.isRunning), ...rows.filter((row) => !row.isRunning)];
    const listEl = body.querySelector(".drawer-history-list");
    if (listEl && (OC.isAnyLogScrollLocked?.("history:") || OC.deployLogScrollState?.["history:list"]?.userLocked)) {
      if (OC.patchHistoryDrawerRows(envName, orderedRows, overview)) return;
    }

    OC.captureLogScrollState?.(body, "history:body");
    OC.captureLogScrollState?.(listEl, "history:list");


    const listHtml = orderedRows.length
      ? orderedRows.map((row) => OC.drawerHistoryRowHtml(row, data)).join("")
      : `<p class="empty-hint">Nenhum evento de deploy registrado para ${OC.escapeHtml(envName)}.</p>`;

    body.innerHTML = `
      <div class="drawer-history-header">
        ${OC.statusBadgeHtml(OC.summaryStatusKey(data))}
        <span class="drawer-history-env">${OC.escapeHtml(envName)}</span>
        <span class="drawer-history-count">${rows.length} evento(s)</span>
      </div>
      ${OC.isDeployInProgress?.(data) ? `<div class="drawer-live-banner"><p>Deploy em andamento em ${OC.escapeHtml(envName)}.</p><button type="button" class="btn btn-primary btn-sm" data-open-deploy-drawer="${OC.escapeHtml(envName)}">Acompanhar ao vivo</button></div>` : ""}
      <label class="technical-toggle drawer-history-filter">
        <input type="checkbox" id="drawer-filter-technical" ${OC.showTechnicalActivity ? "checked" : ""} />
        Exibir logs técnicos
      </label>
      <div class="history-list drawer-history-list" role="list" data-log-scroll-key="history:list">${listHtml}</div>
    `;

    document.getElementById("drawer-filter-technical")?.addEventListener("change", async (e) => {
      OC.showTechnicalActivity = !!e.target.checked;
      if (OC.lastOverview) {
        OC.lastDeploymentRows = OC.buildDeploymentRows(OC.lastOverview);
        const refreshed = OC.getHistoryForEnv(OC.lastOverview, envName);
        const enriched = OC.historyRowsNeedEnrich(refreshed)
          ? await OC.enrichEventSubjects(refreshed)
          : refreshed;
        OC.renderHistoryDrawerContent(envName, enriched, OC.lastOverview);
      }
    });

    const list = body.querySelector(".drawer-history-list");
    if (list && orderedRows.length) {
      OC.bindHistoryRowEvents(list, orderedRows);
      list.querySelectorAll('[data-action="run-logs"]').forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          if (btn.disabled) return;
          const article = e.target.closest(".history-row");
          const id = article?.getAttribute("data-row-id");
          const row = orderedRows.find((r) => r.id === id);
          if (!row) return;
          OC.openDrawer(row, { keepTab: false });
          OC.drawerActiveTab = "logs";
          OC.setDrawerWide?.(true);
          const tab = document.querySelector('[data-drawer-tab="logs"]');
          tab?.click();
        });
      });
    }

    OC.applySmartLogScroll?.(body, "history:body");
    OC.applySmartLogScroll?.(list, "history:list");
    if (!OC.deployLogScrollState?.["history:list"]?.userLocked) {
      if (list) list.scrollTop = 0;
      body.scrollTop = 0;
    }
  };

  OC.historyRowHtml = function historyRowHtml(row) {
    const subject = OC.truncate(row.subject || row.message || "", 72);
    const data = row.envData || {};
    const isActive = OC.isHistoryRowActive ? OC.isHistoryRowActive(row, data) : false;
    const timeRange =
      row.startedAt && row.finishedAt
        ? `${OC.formatTimeShort(row.startedAt)} → ${OC.formatTimeShort(row.finishedAt)}`
        : row.startedAt
          ? OC.formatTimeShort(row.startedAt)
          : row.finishedAt
            ? OC.formatDate(row.finishedAt)
            : "—";

    const durationClass = row.isRunning ? "row-duration live-duration" : "row-duration";
    const durationAttr = row.isRunning && row.startedAt ? ` data-started="${OC.escapeHtml(row.startedAt)}"` : "";

    return `
    <article class="history-row ${row.isRunning ? "is-running" : ""} ${isActive ? "is-active-deploy" : ""}" role="listitem" data-row-id="${OC.escapeHtml(row.id)}" data-env="${OC.escapeHtml(row.environment)}">
      <div class="history-row-main">
        <div class="history-row-top">
          ${OC.statusBadgeHtml(row.statusKey)}
          ${isActive ? '<span class="active-badge">Ativo</span>' : ""}
          <span class="history-env">${OC.escapeHtml(row.environment)}</span>
          <code class="history-branch">${OC.escapeHtml(row.branch)}</code>
          <code class="history-sha">${OC.escapeHtml(row.sha)}</code>
        </div>
        ${subject ? `<p class="history-subject" title="${OC.escapeHtml(row.subject || row.message || "")}">${OC.escapeHtml(subject)}</p>` : ""}
        <p class="history-meta">
          <span>${OC.escapeHtml(row.author || "—")}</span>
          <span class="meta-sep">·</span>
          <span>${OC.escapeHtml(timeRange)}</span>
          <span class="meta-sep">·</span>
          <span class="${durationClass}"${durationAttr}>${OC.escapeHtml(OC.rowDurationLabel(row))}</span>
        </p>
      </div>
      <div class="history-row-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-action="details">Detalhes</button>
        <div class="action-menu-wrap">
          <button type="button" class="btn-icon" data-action="menu" aria-label="Mais ações">⋯</button>
          <div class="action-menu hidden" role="menu">
            ${OC.actionMenuItems(row)}
          </div>
        </div>
      </div>
    </article>
  `;
  };

  OC.actionMenuItems = function actionMenuItems(row) {
    const data = row.envData || {};
    const links = data.links || {};
    const phase = data.displayPhase || data.phase;
    const disabled = phase === "deploying" || phase === "offline";
    const activeSha = data.activeSha || data.deployedSha;
    const canRollback = row.sha && row.sha !== "—" && row.sha !== activeSha;
    const item = (href, label, enabled) =>
      enabled
        ? `<a href="${href}" target="_blank" rel="noopener" role="menuitem">${label}</a>`
        : `<span class="menu-disabled" role="menuitem">${label}</span>`;
    const btn = (action, label, enabled = true) =>
      enabled
        ? `<button type="button" role="menuitem" data-quick-action="${action}" data-env="${OC.escapeHtml(row.environment)}" data-sha="${OC.escapeHtml(row.sha)}">${label}</button>`
        : `<span class="menu-disabled" role="menuitem">${label}</span>`;

    return `
    ${data.githubCommitUrl ? item(data.githubCommitUrl, "Abrir GitHub", !disabled) : ""}
    ${item(links.frontend, "Abrir Frontend", links.frontend && !disabled)}
    ${item(links.api, "Abrir API", links.api && !disabled)}
    ${item(links.health, "Abrir Health", links.health && !disabled)}
    ${btn("rollback", "Rollback para este SHA", canRollback && !disabled)}
    ${btn("redeploy", "Re-deploy deste SHA", row.sha && row.sha !== "—" && !disabled)}
    <button type="button" role="menuitem" data-copy-sha="${OC.escapeHtml(row.sha)}">Copiar SHA</button>
  `;
  };

  OC.renderHistoryList = function renderHistoryList(rows) {
    const list = document.getElementById("deployment-history");
    const empty = document.getElementById("history-empty");
    if (!list || !empty) return;

    if (!rows.length) {
      list.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }

    empty.classList.add("hidden");
    list.innerHTML = rows.map((row) => OC.historyRowHtml(row)).join("");
    OC.bindHistoryRowEvents(list, rows);
  };

  OC.bindHistoryRowEvents = function bindHistoryRowEvents(list, rows) {
    list.querySelectorAll('[data-action="details"]').forEach((btn) => {
      btn.addEventListener("click", (e) => {
        const article = e.target.closest(".history-row");
        const id = article?.getAttribute("data-row-id");
        const row = rows.find((r) => r.id === id);
        if (row) OC.openDrawer(row);
      });
    });

    list.querySelectorAll('[data-action="menu"]').forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const wrap = btn.closest(".action-menu-wrap");
        const menu = wrap?.querySelector(".action-menu");
        document.querySelectorAll(".action-menu").forEach((m) => {
          if (m !== menu) m.classList.add("hidden");
        });
        menu?.classList.toggle("hidden");
      });
    });

    list.querySelectorAll("[data-copy-sha]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sha = btn.getAttribute("data-copy-sha");
        OC.copyText(sha, { button: btn, successMessage: "SHA copiado." });
        btn.closest(".action-menu")?.classList.add("hidden");
      });
    });

    list.querySelectorAll("[data-quick-action]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = btn.getAttribute("data-quick-action");
        const env = btn.getAttribute("data-env");
        const sha = btn.getAttribute("data-sha");
        btn.closest(".action-menu")?.classList.add("hidden");
        await OC.withActionButton(btn, async () => {
          if (action === "rollback") {
            await OC.runRollback(env, sha, (err, result) => OC.afterActionRefresh(err, result));
          } else if (action === "redeploy") {
            await OC.runRedeploy(env, sha, (err, result) => OC.afterActionRefresh(err, result));
          }
        });
      });
    });

    list.querySelectorAll(".action-menu a").forEach((a) => {
      a.addEventListener("click", () => {
        a.closest(".action-menu")?.classList.add("hidden");
      });
    });
  };

  OC.updateLiveDurations = function updateLiveDurations() {
    document.querySelectorAll(".live-duration[data-started]").forEach((el) => {
      const started = el.getAttribute("data-started");
      if (started) {
        const label = el.classList.contains("row-duration")
          ? `Rodando · ${OC.formatLiveDuration(started)}`
          : OC.formatLiveDuration(started);
        el.textContent = label;
      }
    });
  };

  OC.computeHomeKpis = function computeHomeKpis(overview, alertGroups) {
    const environments = overview?.environments || {};
    const names = OC.ENV_ORDER.filter((name) => environments[name]);
    const total = names.length || OC.ENV_ORDER.length;
    let healthy = 0;
    let attention = 0;
    names.forEach((name) => {
      const key = OC.summaryStatusKey(environments[name]);
      const badge = OC.STATUS_META[key]?.badgeClass || "idle";
      if (badge === "success" || badge === "online") healthy += 1;
      else if (badge === "failed" || badge === "waiting" || badge === "offline") attention += 1;
    });
    const deploying = OC.getRunningEnvironments?.(overview)?.length || 0;
    const lastUpdate = overview?.generatedAt
      ? OC.formatRelativeTime?.(overview.generatedAt) || OC.formatDate?.(overview.generatedAt) || "—"
      : "—";
    const groups = alertGroups || OC.lastAlertGroups || [];
    const alertCountFromGroups = OC.countActiveAlerts ? OC.countActiveAlerts(groups) : 0;
    // Na home, ambientes offline/failed também são impacto ativo
    const alertCount = Math.max(attention, alertCountFromGroups);
    const occurredCount = OC.countOccurredProblems ? OC.countOccurredProblems(groups) : 0;
    return { total, healthy, attention, deploying, lastUpdate, alertCount, occurredCount };
  };

  OC.renderDeployHomeShell = function renderDeployHomeShell(overview) {
    const heroRoot = document.getElementById("deploy-hero");
    const kpiRoot = document.getElementById("deploy-kpi");
    if (!heroRoot && !kpiRoot) return;
    const kpis = OC.computeHomeKpis(overview, OC.lastAlertGroups);
    if (heroRoot && OC.renderOpsHero) {
      heroRoot.innerHTML = OC.renderOpsHero({
        title: "Console de Operações",
        subtitle: "Status dos ambientes, deploys e acesso rápido ao monitoramento.",
        stats: [
          { label: "Saudáveis", value: `${kpis.healthy}/${kpis.total}` },
          { label: "Deploys ativos", value: String(kpis.deploying) },
          { label: "Alertas ativos", value: String(kpis.alertCount), action: "alerts" },
          { label: "Problemas 24h", value: String(kpis.occurredCount), action: "alerts" },
        ],
      });
    }
    if (kpiRoot && OC.renderOpsKpiRow) {
      const alertTone = kpis.alertCount > 0 ? "warn" : "ok";
      const occurredTone = kpis.occurredCount > 0 ? "warn" : "ok";
      const host = OC.lastHostSummary;
      const hostThresholds = host?.thresholds || {};
      const cpu = host?.cpu?.usedPct == null ? NaN : Number(host.cpu.usedPct);
      const memory = host?.memory?.usedPct == null ? NaN : Number(host.memory.usedPct);
      const hostTone = (value, warn, critical) => {
        if (!Number.isFinite(value)) return "info";
        if (value >= Number(critical || 95)) return "critical";
        if (value >= Number(warn || 85)) return "warn";
        return "ok";
      };
      const items = [
        {
          label: "Ambientes saudáveis",
          value: `${kpis.healthy} de ${kpis.total}`,
          hint: "Online ou último deploy ok",
          tone: "ok",
          icon: "check",
        },
        {
          label: "Deploys em andamento",
          value: String(kpis.deploying),
          hint: deployingHint(kpis.deploying),
          tone: "deploy",
          icon: "rocket",
        },
        {
          label: "Alertas ativos",
          value: String(kpis.alertCount),
          hint:
            kpis.alertCount > 0
              ? "Impacto agora · clique para detalhar"
              : "Nenhum impacto ativo agora",
          tone: alertTone,
          icon: "alert",
          action: "alerts",
        },
        {
          label: "Problemas ocorridos",
          value: String(kpis.occurredCount),
          hint: "Warn/critical nas últimas 24h",
          tone: occurredTone,
          icon: "pulse",
          action: "alerts",
        },
        {
          label: "CPU do computador",
          value: Number.isFinite(cpu) ? `${cpu.toFixed(0)}%` : "Carregando…",
          hint: host?.collector?.status === "stale" ? "Coleta desatualizada" : "Abrir desempenho do host",
          tone: hostTone(cpu, hostThresholds.cpuWarnPct, hostThresholds.cpuCriticalPct),
          icon: "pulse",
          action: "host",
        },
        {
          label: "Memória RAM",
          value: Number.isFinite(memory) ? `${memory.toFixed(0)}%` : "Carregando…",
          hint: host?.collector?.status === "stale" ? "Coleta desatualizada" : "Abrir desempenho do host",
          tone: hostTone(memory, hostThresholds.memoryWarnPct, hostThresholds.memoryCriticalPct),
          icon: "pulse",
          action: "host",
        },
      ];
      kpiRoot.innerHTML = OC.renderOpsKpiRow(items);
    }
    const openAlerts = async () => {
      let groups = OC.lastAlertGroups || [];
      if (!groups.length && OC.fetchActiveAlertGroups) {
        groups = await OC.fetchActiveAlertGroups(24);
      }
      if (OC.openMonitorAlertsDrawer) OC.openMonitorAlertsDrawer(groups);
      else OC.navigate("monitoring", null, { tab: "incidents" });
    };
    const shell = document.getElementById("view-deploy");
    OC.bindOpsStatActions?.(shell, {
      alerts: openAlerts,
      host: () => OC.navigate("host"),
    });
    OC.refreshHomeHostSummary?.();
    OC.initConsoleUpdate?.();
  };

  function deployingHint(count) {
    if (count === 0) return "Nenhum pipeline ativo";
    if (count === 1) return "1 ambiente implantando";
    return `${count} ambientes implantando`;
  }

  OC.refreshHomeAlerts = async function refreshHomeAlerts() {
    if (!OC.fetchActiveAlertGroups) return;
    try {
      await OC.fetchActiveAlertGroups(24);
      if (OC.lastOverview) OC.renderDeployHomeShell(OC.lastOverview);
    } catch {
      /* ignore */
    }
  };

  OC.renderDashboard = function renderDashboard(overview, options = {}) {
    OC.lastOverview = overview;
    OC.lastDeploymentRows = OC.buildDeploymentRows(overview);

    OC.renderDeployHomeShell(overview);
    OC.renderSummaryCards(overview, options);
    if (!options.skipAlertRefresh) {
      OC.refreshHomeAlerts?.();
    }

    const logDirEl = document.getElementById("footer-log-dir");
    if (logDirEl && overview?.logDir) {
      logDirEl.textContent = overview.logDir.endsWith("\\") ? overview.logDir : `${overview.logDir}\\`;
    }

    if (OC.selectedRowId && OC.drawerMode === "detail") {
      const still = OC.lastDeploymentRows.find((r) => r.id === OC.selectedRowId);
      if (still) {
        document.querySelectorAll(".history-row.selected").forEach((el) => el.classList.remove("selected"));
        document.querySelector(`.history-row[data-row-id="${OC.selectedRowId}"]`)?.classList.add("selected");
      } else if (!document.getElementById("deployment-drawer")?.classList.contains("open")) {
        OC.closeDrawer();
      }
    }
  };

  OC.refreshDeployView = async function refreshDeployView(overview, options = {}) {
    OC.renderDashboard(overview, options);
    const selected = OC.drawerSelectedRow;
    if (OC.drawerMode === "detail" && selected && !selected.isPrimary) {
      const active = OC.isHistoryRowActive(selected, overview?.environments?.[selected.environment], overview);
      if (active !== OC.drawerCanManage) OC.renderDrawerContent(selected);
    }
    if (OC.drawerMode === "history" && OC.historyDrawerEnv && document.getElementById("deployment-drawer")?.classList.contains("open")) {
      let rows = OC.getHistoryForEnv(overview, OC.historyDrawerEnv);
      if (OC.historyRowsNeedEnrich(rows)) {
        rows = await OC.enrichEventSubjects(rows);
      }
      OC.renderHistoryDrawerContent(OC.historyDrawerEnv, rows, overview);
    }
  };

  OC.setDashboardVisible = function setDashboardVisible(visible) {
    document.getElementById("loading-panel")?.classList.toggle("hidden", visible);
    document.getElementById("dashboard")?.classList.toggle("hidden", !visible);
  };

  OC.setGlobalError = function setGlobalError(message, options = {}) {
    const el = document.getElementById("global-error");
    if (!el) return;
    if (message) {
      el.textContent = message;
      el.classList.remove("hidden");
      if (!options.preserveDashboard) OC.setDashboardVisible(false);
    } else {
      el.classList.add("hidden");
    }
  };
})();
