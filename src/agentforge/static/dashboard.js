(() => {
  "use strict";

  const STORAGE_KEY = "agentforge_recent_jobs_v1";
  const DEMO_PROMPT =
    "An application has 10,000 daily active users and an average API response time of 250 ms. " +
    "Its monthly infrastructure cost is $2,000. Evaluate its reliability and performance, " +
    "calculate the impact of a 15% infrastructure cost reduction, and recommend measurable " +
    "improvements. Clearly distinguish calculations from engineering recommendations and " +
    "identify information that cannot be independently verified.";

  const PRESETS = {
    demo: DEMO_PROMPT,
    roi:
      "An automation rollout costs $120,000 upfront. It reduces support labor by $8,500/month and " +
      "adds $3,000/month in cloud/licensing fees starting month 1. Calculate net monthly savings, " +
      "exact payback months, Year-1 cumulative cashflow, and whether Year 1 turns positive.",
    sla:
      "Compare 99.9% vs 99.95% monthly availability over a 30-day month (43,200 minutes): compute " +
      "allowed outage minutes for each tier and the exact minute delta.",
    abstain:
      "Company Delta reported prior-year Q1 revenue of $2.00M. Without inventing Q1 expenses or " +
      "Q2 figures, explain strictly what can be verified and list missing inputs before computing Q2 net profit.",
  };

  const EVIDENCE_META = {
    SOURCED: {
      badgeClass: "badge badge-sourced",
      cardClass: "finding-sourced",
      label: "SOURCED · External Source",
    },
    COMPUTED: {
      badgeClass: "badge badge-computed",
      cardClass: "finding-computed",
      label: "COMPUTED · Deterministic AST Math",
    },
    REASONED: {
      badgeClass: "badge badge-reasoned",
      cardClass: "finding-reasoned",
      label: "REASONED · Logical Reasoning Audit",
    },
  };

  const REDUCED_MOTION =
    typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const state = {
    activeTab: "overview",
    activeJobId: "",
    activeSelectionSeq: 0,
    trackedIds: loadTrackedIds(),
    recentSummaries: [],
    lastOverview: null,
    lastStatus: null,
    lastTrace: null,
    lastResult: null,
    lastComparison: null,
    lastPair: null,
    selectedAgentKey: "lead",
    selectedPipelinePick: null,
    sseSource: null,
    pollTimer: null,
    pollInFlight: false,
    syncPausedByUser: false,
    retryPending: false,
    traceFailuresOnly: false,
    pipeMode: "3d",
    pipeRenderer: null,
    pipeMountPromise: null,
    pipeLoadToken: 0,
    pipeOpts: {
      paused: REDUCED_MOTION,
      followLatest: true,
      showCompleted: true,
      showEdges: true,
      highlightFailures: false,
      statusFilter: "ALL",
      agentFilter: "ALL",
      selectedId: null,
      reducedMotion: REDUCED_MOTION,
    },
  };

  let chartsModulePromise = null;
  function loadChartsModule() {
    if (!chartsModulePromise) {
      chartsModulePromise = import("/dashboard/assets/charts.js");
    }
    return chartsModulePromise;
  }

  function loadTrackedIds() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed.filter((x) => typeof x === "string").slice(0, 20) : [];
    } catch {
      return [];
    }
  }

  function saveTrackedId(jobId) {
    if (!jobId || typeof jobId !== "string") return;
    const clean = jobId.trim();
    if (!/^[A-Za-z0-9_-]{8,64}$/.test(clean)) return;
    state.trackedIds = [clean, ...state.trackedIds.filter((id) => id !== clean)].slice(0, 20);
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state.trackedIds));
    } catch {
      // Ignore quota failures gracefully.
    }
    syncSessionJobSelect();
  }

  function syncSessionJobSelect() {
    const sel = document.getElementById("session-job-select");
    if (!sel) return;
    const current = state.activeJobId;
    clearEl(sel);
    const placeholder = el("option", "", state.trackedIds.length ? "Recent session tasks…" : "No recent session tasks");
    placeholder.value = "";
    sel.appendChild(placeholder);
    const byId = {};
    (state.recentSummaries || []).forEach((s) => {
      byId[s.job_id] = s;
    });
    state.trackedIds.forEach((jid) => {
      const meta = byId[jid];
      const lbl = meta ? `${jid.slice(0, 12)}… · ${meta.status} (${meta.mode})` : jid;
      const opt = el("option", "", lbl);
      opt.value = jid;
      sel.appendChild(opt);
    });
    sel.value = current && state.trackedIds.includes(current) ? current : "";
  }

  function clearEl(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function statusBadgeClass(status) {
    const up = String(status || "").toUpperCase();
    if (["COMPLETED", "VERIFIED", "SUCCEEDED", "OK", "READY", "AVAILABLE"].includes(up)) {
      return "badge badge-emerald";
    }
    if (["PARTIAL", "UNVERIFIED", "NEEDS_REVISION", "DEGRADED", "PENDING", "WAITING", "COOLDOWN", "IN_PROGRESS"].includes(up)) {
      return "badge badge-warn";
    }
    if (
      [
        "FAILED",
        "INTERRUPTED",
        "REMOVED",
        "UNAVAILABLE",
        "CANCELLED",
        "EXHAUSTED",
        "CONFIRMED_PROVIDER_FAILURE",
        "RATE_LIMITED",
        "PRE_DISPATCH_FAILURE",
        "TIMEOUT_UNCERTAIN",
        "UNCERTAIN_OUTCOME",
      ].includes(up)
    ) {
      return "badge badge-rose";
    }
    return "badge badge-info";
  }

  function evidenceMeta(claimType) {
    const key = String(claimType || "REASONED").toUpperCase();
    return EVIDENCE_META[key] || EVIDENCE_META.REASONED;
  }

  function retryBadgeText(retryInfo) {
    const st = String((retryInfo && retryInfo.retry_status) || "unavailable").toUpperCase();
    if (st === "AVAILABLE") return "RETRY AVAILABLE";
    if (st === "COOLDOWN") return `COOLDOWN (${Number(retryInfo.cooldown_remaining_seconds || 0)}s)`;
    if (st === "EXHAUSTED") return "RETRY EXHAUSTED";
    if (st === "IN_PROGRESS") return "IN PROGRESS";
    if (st === "NOT_NEEDED") return "COMPLETED";
    return "RETRY UNAVAILABLE";
  }

  function showBanner(msg, isError) {
    const b = document.getElementById("global-banner");
    if (!b) return;
    if (!msg) {
      b.classList.add("hidden");
      b.textContent = "";
      return;
    }
    b.textContent = msg;
    b.className = isError ? "banner banner-err" : "banner banner-ok";
  }

  function showTooltip(text, x, y) {
    const tip = document.getElementById("pipeline-tooltip");
    if (!tip) return;
    if (!text) {
      tip.classList.add("hidden");
      return;
    }
    tip.textContent = text;
    tip.classList.remove("hidden");
    const left = Math.min(window.innerWidth - 300, Math.max(8, x + 14));
    const top = Math.min(window.innerHeight - 90, Math.max(8, y + 14));
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }

  async function apiJson(url, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.body && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, { ...options, headers, credentials: "same-origin" });
    let data = null;
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
    if (!resp.ok) {
      const detail = (data && (data.detail || data.message)) || `HTTP ${resp.status}`;
      throw new Error(String(detail));
    }
    return data;
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });

    if (tabName === "pipeline" && state.activeJobId && state.lastStatus && state.lastTrace) {
      void ensureAndUpdatePipeline();
    }
    if (tabName === "analytics") {
      void refreshAnalytics();
    }
    if (tabName === "workspace" && state.lastTrace) {
      renderAgentWorkspace();
    }
  }

  function setPromptValue(text) {
    const area = document.getElementById("prompt-input");
    if (area) area.value = text;
    const cnt = document.getElementById("prompt-char-count");
    if (cnt) cnt.textContent = `${text.length} / 8000`;
  }

  function updateSyncBadge(mode, text) {
    const badge = document.getElementById("sync-mode-badge");
    if (!badge) return;
    badge.textContent = text;
    if (mode === "live") badge.className = "badge badge-emerald live-pulse";
    else if (mode === "historical") badge.className = "badge badge-neutral";
    else if (mode === "fallback") badge.className = "badge badge-warn";
    else badge.className = "badge badge-neutral";
  }

  function isCurrentJob(jobId, seq) {
    return Boolean(jobId) && state.activeJobId === jobId && state.activeSelectionSeq === seq;
  }

  function safeHttpUrl(raw) {
    const trimmed = String(raw || "").trim();
    if (!trimmed) return null;
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch {
      return null;
    }
    return null;
  }

  function stopLiveSync() {
    if (state.sseSource) {
      const es = state.sseSource;
      state.sseSource = null;
      try {
        es.onopen = null;
        es.onerror = null;
        es.close();
      } catch {
        // Ignore close errors
      }
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    state.pollInFlight = false;
  }

  function refreshOverviewOnTerminal(jobId, statusObj) {
    if (!statusObj || !statusObj.is_terminal) return Promise.resolve();
    const key = `${jobId}:${statusObj.attempt_count ?? 0}:${statusObj.completed_at || statusObj.status || ""}`;
    if (state.lastTerminalOverviewKey === key) return Promise.resolve();
    state.lastTerminalOverviewKey = key;
    return refreshOverview();
  }

  function startPollingFallback(jobId, seq = state.activeSelectionSeq) {
    stopLiveSync();
    if (!isCurrentJob(jobId, seq) || state.syncPausedByUser) return;
    if (state.lastStatus && state.lastStatus.is_terminal) {
      updateSyncBadge("historical", `HISTORICAL · ${state.lastStatus.status}`);
      return;
    }
    if (document.hidden) {
      updateSyncBadge("fallback", "PAUSED (Tab Hidden)");
      return;
    }
    updateSyncBadge("fallback", "LIVE POLLING (Fallback 2.5s)");
    state.pollTimer = setInterval(async () => {
      if (!isCurrentJob(jobId, seq) || state.syncPausedByUser || state.sseSource) {
        stopLiveSync();
        return;
      }
      if (document.hidden || state.pollInFlight) return;
      state.pollInFlight = true;
      try {
        const st = await loadLiveStatus(jobId, seq);
        if (!isCurrentJob(jobId, seq)) return;
        if (st && st.is_terminal) {
          stopLiveSync();
          updateSyncBadge("historical", `HISTORICAL · ${st.status}`);
          await Promise.all([loadResult(jobId, seq), refreshOverviewOnTerminal(jobId, st)]);
        }
      } finally {
        state.pollInFlight = false;
      }
    }, 2500);
  }

  function startLiveSync(jobId, seq = state.activeSelectionSeq) {
    stopLiveSync();
    if (!isCurrentJob(jobId, seq) || state.syncPausedByUser) return;
    if (state.lastStatus && state.lastStatus.is_terminal) {
      updateSyncBadge("historical", `HISTORICAL · ${state.lastStatus.status}`);
      return;
    }
    if (document.hidden) {
      updateSyncBadge("fallback", "PAUSED (Tab Hidden)");
      return;
    }

    if (typeof window.EventSource === "function") {
      try {
        const es = new window.EventSource(`/api/tasks/${encodeURIComponent(jobId)}/stream`);
        state.sseSource = es;
        updateSyncBadge("live", "LIVE STREAM (SSE)");

        es.addEventListener("snapshot", async (ev) => {
          if (!isCurrentJob(jobId, seq) || state.sseSource !== es) return;
          try {
            const payload = JSON.parse(ev.data);
            if (
              payload &&
              typeof payload === "object" &&
              payload.status &&
              payload.trace &&
              payload.status.job_id === jobId
            ) {
              applyStatusAndTrace(payload.status, payload.trace, jobId, seq);
              if (payload.status.is_terminal && isCurrentJob(jobId, seq)) {
                stopLiveSync();
                updateSyncBadge("historical", `HISTORICAL · ${payload.status.status}`);
                await Promise.all([
                  loadResult(jobId, seq),
                  refreshOverviewOnTerminal(jobId, payload.status),
                ]);
              }
            }
          } catch {
            // Ignore malformed chunk cleanly
          }
        });

        es.onerror = () => {
          if (state.sseSource === es) {
            state.sseSource = null;
            try {
              es.onopen = null;
              es.onerror = null;
              es.close();
            } catch {
              // Ignore close errors
            }
          }
          if (
            isCurrentJob(jobId, seq) &&
            !document.hidden &&
            !state.syncPausedByUser &&
            !(state.lastStatus && state.lastStatus.is_terminal)
          ) {
            startPollingFallback(jobId, seq);
          }
        };
        return;
      } catch {
        // Fall through to polling fallback
      }
    }
    startPollingFallback(jobId, seq);
  }

  function setActiveJob(jobId, opts = { fetchDetails: true }) {
    const clean = (jobId || "").trim();
    const seq = ++state.activeSelectionSeq;
    const prevJob = state.activeJobId;
    stopLiveSync();
    state.activeJobId = clean;
    state.syncPausedByUser = false;
    if (clean !== prevJob) {
      state.lastStatus = null;
      state.lastTrace = null;
      state.lastResult = null;
      state.selectedPipelinePick = null;
      state.pipeOpts.selectedId = null;
    }
    const toggleBtn = document.getElementById("toggle-poll-btn");
    if (toggleBtn) toggleBtn.textContent = "Live Sync: Auto";
    document.getElementById("global-job-input").value = clean;
    syncSessionJobSelect();
    if (!clean) {
      updateSyncBadge("idle", "IDLE · Select or Run a Task");
      return;
    }
    saveTrackedId(clean);
    if (opts.fetchDetails) {
      void (async () => {
        const [st] = await Promise.all([
          loadLiveStatus(clean, seq),
          loadResult(clean, seq),
          refreshRecentTasks(),
        ]);
        if (!isCurrentJob(clean, seq)) return;
        if (st && !st.is_terminal) {
          startLiveSync(clean, seq);
        } else if (st) {
          updateSyncBadge("historical", `HISTORICAL · ${st.status}`);
          void refreshOverviewOnTerminal(clean, st);
        }
      })();
    }
  }

  function setOverviewPill(id, label, cls) {
    const p = document.getElementById(id);
    if (!p) return;
    clearEl(p);
    p.className = `status-pill ${cls}`;
    p.appendChild(el("span", "pill-dot"));
    p.appendChild(document.createTextNode(label));
  }

  async function refreshOverview() {
    try {
      const ov = await apiJson("/api/overview");
      state.lastOverview = ov;
      document.getElementById("brand-name").textContent = ov.identity.name || "AgentForge";
      document.getElementById("brand-tagline").textContent = ov.identity.tagline || "";
      const fullMcp = `${window.location.origin}${ov.identity.mcp_endpoint || "/mcp"}`;
      document.getElementById("mcp-url-preview").textContent = fullMcp;

      const hOk = ov.health.status === "ready";
      setOverviewPill(
        "pill-health",
        `System: ${ov.health.emergency_stop ? "degraded (E-STOP)" : ov.health.status}`,
        hOk ? "status-ok" : ov.health.status === "degraded" ? "status-warn" : "status-err"
      );
      setOverviewPill(
        "pill-db",
        `DB: ${ov.health.database}`,
        ov.health.database === "ok" ? "status-ok" : "status-err"
      );

      const wStatus = ov.worker.status || (ov.worker.enabled && hOk ? "active" : ov.worker.enabled ? "stopped" : "disabled");
      const wMap = {
        active: ["Worker: active", "status-ok"],
        disabled: ["Worker: disabled", "status-warn"],
        halted: ["Worker: halted (E-STOP)", "status-err"],
        blocked: ["Worker: blocked (DB)", "status-err"],
        stopped: ["Worker: stopped", "status-err"],
      };
      const [wLabel, wCls] = wMap[wStatus] || [`Worker: ${wStatus}`, "status-warn"];
      setOverviewPill("pill-worker", wLabel, wCls);

      const pStatus = ov.provider.status || (ov.provider.configured ? "configured" : "unconfigured");
      const pModel = ov.provider.model || "unknown";
      let pLabel = `LLM: ${pModel}`;
      let pCls = "status-neutral";
      if (pStatus === "ready") {
        pLabel = `LLM: ${pModel}`;
        pCls = "status-ok";
      } else if (pStatus === "configured") {
        pLabel = `LLM: ${pModel} (untested)`;
        pCls = "status-neutral";
      } else if (pStatus === "circuit_open") {
        const cd = Math.ceil(Number(ov.provider.cooldown_remaining_seconds || 0));
        pLabel = `LLM: ${pModel} (cooldown ${cd}s)`;
        pCls = "status-err";
      } else if (pStatus === "error") {
        pLabel = `LLM: ${pModel} (auth/config err)`;
        pCls = "status-err";
      } else if (pStatus === "degraded") {
        pLabel = `LLM: ${pModel} (last call failed)`;
        pCls = "status-warn";
      } else {
        pLabel = "LLM: unconfigured";
        pCls = "status-warn";
      }
      setOverviewPill("pill-provider", pLabel, pCls);

      document.getElementById("ov-health-state").textContent = ov.health.emergency_stop ? "EMERGENCY STOP" : ov.health.status.toUpperCase();
      document.getElementById("ov-db-detail").textContent = `Database: ${ov.health.database}`;
      document.getElementById("ov-worker-state").textContent = wStatus.toUpperCase();
      document.getElementById("ov-worker-detail").textContent = `max_jobs=${ov.worker.max_active_jobs} poll=${ov.worker.poll_interval_seconds}s lease=${ov.worker.lease_seconds}s`;
      document.getElementById("ov-provider-state").textContent = pModel;
      document.getElementById("ov-provider-detail").textContent = `provider=${ov.provider.name} status=${pStatus} web=${ov.provider.web_search_enabled}`;

      const qc = ov.queue_counts;
      document.getElementById("ov-queue-total").textContent = `${qc.total} tasks`;
      document.getElementById("ov-queue-detail").textContent = `Q:${qc.queued} Active:${qc.active} Done:${qc.completed} Partial:${qc.partial} Fail:${qc.failed + qc.interrupted}`;
      document.getElementById("ov-cnt-active").textContent = String(qc.queued + qc.active);
      document.getElementById("ov-cnt-completed").textContent = String(qc.completed);
      document.getElementById("ov-cnt-partial").textContent = String(qc.partial);
      document.getElementById("ov-cnt-failed").textContent = String(qc.failed + qc.interrupted);

      const b = ov.budget;
      const pct = b.rolling_24h_tokens_limit > 0
        ? Math.min(100, Math.round((b.rolling_24h_tokens_used_or_reserved / b.rolling_24h_tokens_limit) * 100))
        : 0;
      document.getElementById("ov-budget-pct").textContent = `${pct}%`;
      document.getElementById("ov-budget-bar").style.width = `${pct}%`;
      document.getElementById("ov-budget-tokens").textContent = `${b.rolling_24h_tokens_used_or_reserved.toLocaleString()} / ${b.rolling_24h_tokens_limit.toLocaleString()}`;
      document.getElementById("ov-budget-cost").textContent = `$${b.rolling_24h_estimated_cost_usd.toFixed(6)} / $${b.rolling_24h_cost_limit_usd.toFixed(2)}`;
      document.getElementById("ov-job-cap-tokens").textContent = b.default_job_budget_tokens.toLocaleString();
      document.getElementById("ov-job-cap-cost").textContent = `$${b.default_job_budget_usd.toFixed(2)}`;

      await refreshRecentTasks();
      if (state.activeTab === "analytics") void refreshAnalytics();
    } catch (err) {
      setOverviewPill("pill-health", "System: unreachable", "status-err");
      setOverviewPill("pill-db", "DB: unknown", "status-err");
      setOverviewPill("pill-worker", "Worker: unknown", "status-err");
      setOverviewPill("pill-provider", "LLM: unknown", "status-err");
      showBanner(`Overview error: ${err.message}`, true);
    }
  }

  async function refreshRecentTasks() {
    const wrap = document.getElementById("recent-tasks-container");
    clearEl(wrap);
    syncSessionJobSelect();
    if (!state.trackedIds.length) {
      wrap.appendChild(el("div", "empty-state", "No tasks submitted or loaded in this session yet. Launch the Judge Demo above or paste a job_id."));
      return;
    }
    try {
      const resp = await apiJson("/api/tasks/summaries", {
        method: "POST",
        body: JSON.stringify({ job_ids: state.trackedIds }),
      });
      const tasks = resp.tasks || [];
      state.recentSummaries = tasks;
      syncSessionJobSelect();
      if (!tasks.length) {
        wrap.appendChild(el("div", "empty-state", "Tracked job IDs were not found in current database."));
        return;
      }

      const table = document.createElement("table");
      const thead = document.createElement("thead");
      const hr = document.createElement("tr");
      ["Job ID", "Mode", "Status", "Prompt", "Verified / Unv", "Tokens", "Actions"].forEach((h) => {
        hr.appendChild(el("th", "", h));
      });
      thead.appendChild(hr);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      tasks.forEach((t) => {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", "mono col-nowrap", t.job_id));
        tr.appendChild(el("td", "mono col-nowrap", t.mode));
        const stTd = document.createElement("td");
        stTd.appendChild(el("span", statusBadgeClass(t.status), t.status));
        tr.appendChild(stTd);
        tr.appendChild(el("td", "col-wrap", t.prompt_preview || ""));
        tr.appendChild(el("td", "mono col-nowrap", `${t.verified_findings_count} / ${t.unverified_claims_count}`));
        tr.appendChild(el("td", "mono col-nowrap", String(t.total_tokens)));

        const actTd = document.createElement("td");
        const actRow = el("div", "action-row");
        const mkBtn = (txt, fn) => {
          const b = el("button", "btn btn-ghost btn-sm", txt);
          b.type = "button";
          b.addEventListener("click", fn);
          return b;
        };
        actRow.appendChild(mkBtn("3D Pipeline", () => { setActiveJob(t.job_id); switchTab("pipeline"); }));
        actRow.appendChild(mkBtn("Agents", () => { setActiveJob(t.job_id); switchTab("workspace"); }));
        actRow.appendChild(mkBtn("Results", () => { setActiveJob(t.job_id); switchTab("results"); }));
        actRow.appendChild(mkBtn("Trace", () => { setActiveJob(t.job_id); switchTab("trace"); }));
        actRow.appendChild(mkBtn(t.mode === "single_agent" ? "→ Compare SA" : "→ Compare MA", () => {
          document.getElementById(t.mode === "single_agent" ? "cmp-sa-input" : "cmp-ma-input").value = t.job_id;
          switchTab("analytics");
        }));
        actTd.appendChild(actRow);
        tr.appendChild(actTd);
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
    } catch (err) {
      wrap.appendChild(el("div", "empty-state", `Could not hydrate recent tasks: ${err.message}`));
    }
  }

  async function submitSingleTask(modeOverride) {
    const prompt = document.getElementById("prompt-input").value.trim();
    const mode = modeOverride || document.getElementById("mode-select").value;
    const tokRaw = document.getElementById("budget-tokens-input").value.trim();
    const idem = document.getElementById("idem-input").value.trim() || null;

    const payload = { prompt, mode };
    if (idem) payload.idempotency_key = idem;
    if (tokRaw) payload.budget_tokens = Number(tokRaw);

    const receipt = await apiJson("/api/tasks", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    saveTrackedId(receipt.job_id);
    return receipt;
  }

  function renderReceiptCard(receipts) {
    const card = document.getElementById("submit-receipt-card");
    const body = document.getElementById("submit-receipt-body");
    const pairBtn = document.getElementById("goto-compare-pair-btn");
    clearEl(body);
    receipts.forEach((r) => {
      const kv = el("div", "sub-card");
      kv.appendChild(el("div", "kv-k", `${r.mode} · created ${r.created_at}`));
      kv.appendChild(el("div", "kv-v mono", `${r.job_id} (${r.status}${r.deduplicated ? ", deduplicated" : ""})`));
      body.appendChild(kv);
    });
    pairBtn.classList.toggle("hidden", receipts.length < 2);
    card.classList.remove("hidden");
  }

  async function handleFormSubmit(ev) {
    ev.preventDefault();
    const btn = document.getElementById("submit-task-btn");
    const singleBtn = document.getElementById("submit-single-btn");
    btn.disabled = true;
    singleBtn.disabled = true;
    showBanner("", false);
    try {
      const receipt = await submitSingleTask(null);
      renderReceiptCard([receipt]);
      setActiveJob(receipt.job_id);
      await refreshOverview();
      showBanner(`Task ${receipt.job_id} queued (${receipt.mode}). Watch live in Pipeline tab.`, false);
    } catch (err) {
      showBanner(`Submission failed: ${err.message}`, true);
    } finally {
      btn.disabled = false;
      singleBtn.disabled = false;
    }
  }

  async function handleSingleBaselineSubmit() {
    const btn = document.getElementById("submit-task-btn");
    const singleBtn = document.getElementById("submit-single-btn");
    btn.disabled = true;
    singleBtn.disabled = true;
    showBanner("", false);
    try {
      document.getElementById("mode-select").value = "single_agent";
      const receipt = await submitSingleTask("single_agent");
      renderReceiptCard([receipt]);
      setActiveJob(receipt.job_id);
      await refreshOverview();
      showBanner(`Single-agent baseline ${receipt.job_id} queued cleanly.`, false);
    } catch (err) {
      showBanner(`Submission failed: ${err.message}`, true);
    } finally {
      btn.disabled = false;
      singleBtn.disabled = false;
    }
  }

  async function handlePairSubmit() {
    const btn = document.getElementById("submit-pair-btn");
    btn.disabled = true;
    showBanner("", false);
    try {
      const idemRaw = document.getElementById("idem-input").value.trim();
      const prompt = document.getElementById("prompt-input").value.trim();
      const ma = await apiJson("/api/tasks", {
        method: "POST",
        body: JSON.stringify({ prompt, mode: "multi_agent", ...(idemRaw ? { idempotency_key: `${idemRaw}-ma` } : {}) }),
      });
      const sa = await apiJson("/api/tasks", {
        method: "POST",
        body: JSON.stringify({ prompt, mode: "single_agent", ...(idemRaw ? { idempotency_key: `${idemRaw}-sa` } : {}) }),
      });
      saveTrackedId(ma.job_id);
      saveTrackedId(sa.job_id);
      state.lastPair = { ma: ma.job_id, sa: sa.job_id };
      document.getElementById("cmp-ma-input").value = ma.job_id;
      document.getElementById("cmp-sa-input").value = sa.job_id;
      renderReceiptCard([ma, sa]);
      setActiveJob(ma.job_id);
      await refreshOverview();
      showBanner(`Paired runs queued (${ma.job_id} & ${sa.job_id}).`, false);
    } catch (err) {
      showBanner(`Pair submission failed: ${err.message}`, true);
    } finally {
      btn.disabled = false;
    }
  }

  // ---------- PIPELINE MODEL ADAPTER & RENDERER ----------
  function computeNodeDepths(nodes) {
    const byId = new Map();
    nodes.forEach((n) => byId.set(n.node_id, n));
    const memo = new Map();
    function depthOf(id, visiting = new Set()) {
      if (memo.has(id)) return memo.get(id);
      if (visiting.has(id)) return 0;
      visiting.add(id);
      const n = byId.get(id);
      if (!n || !n.depends_on || !n.depends_on.length) {
        memo.set(id, 0);
        return 0;
      }
      const maxDep = Math.max(
        0,
        ...n.depends_on.filter((d) => byId.has(d)).map((d) => 1 + depthOf(d, visiting))
      );
      memo.set(id, maxDep);
      return maxDep;
    }
    return nodes.map((n) => ({ ...n, depth: depthOf(n.node_id) }));
  }

  function buildPipelineModel(st, tr, res) {
    const nodesWithDepth = computeNodeDepths(tr.nodes || []);
    const roleToNodeId = {};
    nodesWithDepth.forEach((n) => {
      if (n.role_title) roleToNodeId[n.role_title] = n.node_id;
      roleToNodeId[n.node_id] = n.node_id;
    });

    const messages = (tr.messages || []).map((m) => ({
      ...m,
      senderNodeId: roleToNodeId[m.sender] || m.sender,
      recipientNodeId: roleToNodeId[m.recipient] || m.recipient,
    }));

    const claims = tr.claims || [];
    const revisions = tr.claim_revisions || [];
    const claimCountsByType = {
      SOURCED: { verified: 0, rejected: 0, total: 0 },
      COMPUTED: { verified: 0, rejected: 0, total: 0 },
      REASONED: { verified: 0, rejected: 0, total: 0 },
    };
    claims.forEach((c) => {
      const k = claimCountsByType[c.claim_type] ? c.claim_type : "REASONED";
      claimCountsByType[k].total += 1;
      if (c.status === "VERIFIED") claimCountsByType[k].verified += 1;
      else if (c.status === "UNVERIFIED" || c.status === "REMOVED") claimCountsByType[k].rejected += 1;
    });

    const hasRevisions = revisions.some(
      (r) => Number(r.attempt_no || 1) > 1 || ["NEEDS_REVISION", "UNVERIFIED", "REMOVED"].includes(r.verdict)
    );
    const revisionHasRejection = revisions.some((r) => ["NEEDS_REVISION", "REMOVED"].includes(r.verdict));

    const upStatus = String(st.status || "QUEUED").toUpperCase();
    const isHist = Boolean(st.is_terminal);
    const order = ["QUEUED", "PLANNING", "EXECUTING", "VERIFYING", "SYNTHESIZING", "TERMINAL"];
    const idx = isHist ? 5 : Math.max(0, order.indexOf(upStatus === "CLAIMED" ? "QUEUED" : upStatus));

    const stages = {
      submission: idx > 0 ? "COMPLETED" : "RUNNING",
      planning: upStatus === "PLANNING" ? "RUNNING" : idx > 1 || tr.plan_summary ? "COMPLETED" : "PENDING",
      executing:
        upStatus === "EXECUTING"
          ? "RUNNING"
          : nodesWithDepth.some((n) => n.status === "FAILED")
          ? nodesWithDepth.some((n) => n.status === "COMPLETED")
            ? "PARTIAL"
            : "FAILED"
          : idx > 2
          ? "COMPLETED"
          : "PENDING",
      verifying: upStatus === "VERIFYING" ? "RUNNING" : idx > 3 || claims.length ? "COMPLETED" : "PENDING",
      synthesis: ["COMPLETED", "PARTIAL", "FAILED", "INTERRUPTED"].includes(upStatus)
        ? upStatus
        : upStatus === "SYNTHESIZING"
        ? "SYNTHESIZING"
        : "PENDING",
    };

    const runningNode = nodesWithDepth.find((n) => n.status === "RUNNING");
    let activeFocusId = "lead";
    if (runningNode) activeFocusId = runningNode.node_id;
    else if (upStatus === "VERIFYING") activeFocusId = "verification";
    else if (isHist) activeFocusId = "synthesis";

    return {
      jobId: st.job_id,
      status: upStatus,
      mode: st.mode,
      isHistorical: isHist,
      planSummary: tr.plan_summary || null,
      nodes: nodesWithDepth,
      messages,
      claims,
      revisions,
      events: tr.events || [],
      ledger: tr.usage_ledger || [],
      claimCountsByType,
      hasRevisions,
      revisionHasRejection,
      verifiedCount: claims.filter((c) => c.status === "VERIFIED").length || ((res && res.verified_findings) || []).length,
      gapCount: (res && (res.missing_gaps || []).length) || 0,
      failureSummary: st.failure_summary || tr.failure_summary,
      retryInfo: st.retry_info || tr.retry_info,
      stages,
      activeFocusId,
    };
  }

  async function mountPipelineRenderer(mode) {
    const loadTok = ++state.pipeLoadToken;
    const prevMount = state.pipeMountPromise;
    const mountTask = (async () => {
      if (prevMount) {
        try {
          await prevMount;
        } catch {
          // Ignore prior failed mount
        }
      }
      if (loadTok !== state.pipeLoadToken) return;

      const host = document.getElementById("pipeline-canvas-host");
      const badge = document.getElementById("pipe-renderer-badge");
      if (state.pipeRenderer) {
        state.pipeRenderer.destroy();
        state.pipeRenderer = null;
      }

      const commonArgs = {
        host,
        onSelect: (pickType, pickId) => handlePipelineSelect(pickType, pickId),
        onHover: (txt, x, y) => showTooltip(txt, x, y),
      };

      if (mode === "3d") {
        try {
          const mod3d = await import("/dashboard/assets/pipeline3d.js");
          if (loadTok !== state.pipeLoadToken) return;
          state.pipeRenderer = await mod3d.createPipeline3DRenderer(commonArgs);
          state.pipeMode = "3d";
          badge.textContent = "WebGL 3D Scene";
          badge.className = "badge badge-info";
        } catch {
          if (loadTok !== state.pipeLoadToken) return;
          const mod2d = await import("/dashboard/assets/pipeline2d.js");
          if (loadTok !== state.pipeLoadToken) return;
          state.pipeRenderer = mod2d.createPipeline2DRenderer(commonArgs);
          state.pipeMode = "2d";
          badge.textContent = "2D DAG (WebGL Fallback)";
          badge.className = "badge badge-warn";
        }
      } else {
        const mod2d = await import("/dashboard/assets/pipeline2d.js");
        if (loadTok !== state.pipeLoadToken) return;
        state.pipeRenderer = mod2d.createPipeline2DRenderer(commonArgs);
        state.pipeMode = "2d";
        badge.textContent = "2D DAG View";
        badge.className = "badge badge-neutral";
      }

      document.getElementById("pipe-mode-3d-btn").classList.toggle("btn-active-pill", state.pipeMode === "3d");
      document.getElementById("pipe-mode-2d-btn").classList.toggle("btn-active-pill", state.pipeMode === "2d");
    })();
    state.pipeMountPromise = mountTask;
    await mountTask;
  }

  async function ensureAndUpdatePipeline() {
    if (!state.lastStatus || !state.lastTrace) return;
    if (!state.pipeRenderer && !state.pipeMountPromise) {
      await mountPipelineRenderer(state.pipeMode);
    } else if (state.pipeMountPromise) {
      await state.pipeMountPromise;
    }
    if (!state.pipeRenderer) return;
    const model = buildPipelineModel(state.lastStatus, state.lastTrace, state.lastResult);
    state.pipeRenderer.setState(model, state.pipeOpts);

    // Sync agent filter dropdown
    const agSel = document.getElementById("pipe-agent-filter");
    const prevAg = agSel.value || "ALL";
    clearEl(agSel);
    agSel.appendChild(el("option", "", "Agent: All")).value = "ALL";
    (model.nodes || []).forEach((n) => {
      const opt = el("option", "", `${n.node_id} (${n.role_title})`);
      opt.value = n.node_id;
      agSel.appendChild(opt);
    });
    agSel.value = Array.from(agSel.options).some((o) => o.value === prevAg) ? prevAg : "ALL";
  }

  function handlePipelineSelect(pickType, pickId) {
    state.pipeOpts.selectedId = pickId;
    state.selectedPipelinePick = { pickType, pickId };
    if (pickType === "node") state.selectedAgentKey = pickId;
    else if (pickId === "lead") state.selectedAgentKey = "lead";
    else if (pickId === "verification") state.selectedAgentKey = "verifier";

    if (state.pipeRenderer && state.lastStatus && state.lastTrace) {
      const model = buildPipelineModel(state.lastStatus, state.lastTrace, state.lastResult);
      state.pipeRenderer.setState(model, state.pipeOpts);
    }
    renderPipelineInspector(pickType, pickId);
  }

  function renderPipelineInspector(pickType, pickId) {
    const tr = state.lastTrace;
    const st = state.lastStatus;
    const titleEl = document.getElementById("insp-title");
    const badgeEl = document.getElementById("insp-status-badge");
    const bodyEl = document.getElementById("insp-body");
    const actionsEl = document.getElementById("insp-actions");
    clearEl(bodyEl);

    if (!tr || !st) {
      titleEl.textContent = "Pipeline Overview";
      badgeEl.textContent = "—";
      actionsEl.classList.add("hidden");
      return;
    }

    const addSection = (heading, text, mono = false) => {
      const sec = el("div", "inspector-section");
      sec.appendChild(el("h4", "", heading));
      sec.appendChild(el("div", mono ? "mono card-sub" : "card-sub", text));
      bodyEl.appendChild(sec);
    };

    if (pickType === "node") {
      const n = (tr.nodes || []).find((item) => item.node_id === pickId);
      if (!n) return;
      titleEl.textContent = `${n.role_title} (${n.node_id})`;
      badgeEl.className = statusBadgeClass(n.status);
      badgeEl.textContent = n.status;
      addSection("Objective", n.objective || "Specialist execution task");
      addSection("Dependencies & Tools", `Depends on: ${(n.depends_on || []).join(", ") || "Lead Planner"} · Tools: ${(n.allowed_tools || []).join(", ") || "None"}`, true);
      addSection("Timing & Tokens", `Duration: ${n.duration_seconds != null ? `${n.duration_seconds}s` : "Unavailable"} · Tokens: ${n.tokens_used != null ? n.tokens_used : "Unavailable"} · Attempts: ${n.attempt_count}`, true);
      addSection("Output Summary", n.summary || "No output recorded yet.");
      const nodeClaims = (tr.claims || []).filter((c) => c.task_id === n.db_node_id || c.author_agent === n.role_title);
      addSection("Verification & Claims", nodeClaims.length ? `${nodeClaims.filter((c) => c.status === "VERIFIED").length}/${nodeClaims.length} VERIFIED` : "No specialist claims persisted yet.", true);
      actionsEl.classList.remove("hidden");
      return;
    }

    if (pickType === "message") {
      const m = (tr.messages || []).find((item) => item.message_id === pickId);
      if (!m) return;
      titleEl.textContent = `Message · ${m.message_type}`;
      badgeEl.className = "badge badge-reasoned";
      badgeEl.textContent = m.message_type;
      addSection("Route", `${m.sender} → ${m.recipient}`, true);
      addSection("Timestamp", m.created_at || "Recorded", true);
      addSection("Message Content", m.content);
      actionsEl.classList.add("hidden");
      return;
    }

    // Stages
    actionsEl.classList.toggle("hidden", !["lead", "verification"].includes(pickId));
    if (pickId === "submission") {
      titleEl.textContent = "Stage 1 · Task Submission";
      badgeEl.className = statusBadgeClass(st.status);
      badgeEl.textContent = st.mode;
      addSection("Job ID", st.job_id, true);
      addSection("Timestamps", `Created: ${st.created_at}\nStarted: ${st.started_at || "Pending"}`, true);
    } else if (pickId === "lead") {
      titleEl.textContent = "Stage 2 · Lead Planner";
      badgeEl.className = tr.plan_summary ? "badge badge-emerald" : statusBadgeClass(st.status);
      badgeEl.textContent = tr.plan_summary ? tr.plan_summary.complexity : st.status;
      addSection("Plan Summary", (tr.plan_summary && tr.plan_summary.summary) || "Planning complexity & specialist DAG.");
      addSection("Triage Rationale", (tr.plan_summary && tr.plan_summary.rationale) || "Awaiting planner checkpoint.");
    } else if (pickId === "verification") {
      titleEl.textContent = "Stage 5 · 3-Way Verification";
      const total = (tr.claims || []).length;
      const ver = (tr.claims || []).filter((c) => c.status === "VERIFIED").length;
      badgeEl.className = ver > 0 ? "badge badge-emerald" : "badge badge-neutral";
      badgeEl.textContent = `${ver}/${total} VERIFIED`;
      addSection("Important Distinction", "VERIFIED ≠ Externally Sourced. SOURCED requires external source records; COMPUTED uses AST math evaluation; REASONED audits logical coherence.");
    } else if (pickId === "revision") {
      titleEl.textContent = "Stage 6 · Bounded Revision Loop";
      badgeEl.className = "badge badge-warn";
      badgeEl.textContent = `${(tr.claim_revisions || []).length} Revision Row(s)`;
      addSection("Policy", "Claims failing initial checks enter up to 2 bounded revision rounds before terminal VERIFIED, UNVERIFIED, or REMOVED.");
    } else {
      titleEl.textContent = "Stage 7 · Final Synthesis";
      badgeEl.className = statusBadgeClass(st.status);
      badgeEl.textContent = st.status;
      addSection("Outcome", st.is_terminal ? `Terminal status: ${st.status}. Check Results & Evidence for verified findings and gaps.` : "Synthesis begins after execution and verification complete.");
    }
  }

  function updateStageTrack(statusStr, model) {
    const stagesMap = (model && model.stages) || {};
    const stepState = {
      QUEUED: stagesMap.submission || "PENDING",
      PLANNING: stagesMap.planning || "PENDING",
      EXECUTING: stagesMap.executing || "PENDING",
      MESSAGES: (model && model.messages && model.messages.length) ? "COMPLETED" : stagesMap.executing === "RUNNING" ? "RUNNING" : "PENDING",
      VERIFYING: stagesMap.verifying || "PENDING",
      REVISING: (model && model.hasRevisions) ? (model.revisionHasRejection ? "PARTIAL" : "COMPLETED") : "PENDING",
      TERMINAL: stagesMap.synthesis || "PENDING",
    };

    document.querySelectorAll("#stage-pipeline .stage-step").forEach((stepEl) => {
      const key = stepEl.dataset.stage;
      const st = stepState[key] || "PENDING";
      stepEl.className = "stage-step";
      if (st === "COMPLETED" || st === "VERIFIED") stepEl.classList.add("done");
      else if (st === "RUNNING" || st === "SYNTHESIZING") stepEl.classList.add("current");
      else if (st === "PARTIAL") stepEl.classList.add("partial");
      else if (["FAILED", "INTERRUPTED"].includes(st)) stepEl.classList.add("fail");
    });
  }

  function renderFailureCard(prefix, failureSummary, retryInfo) {
    const card = document.getElementById(`${prefix}-failure-card`);
    const stageEl = document.getElementById(`${prefix}-failure-stage`);
    const catBadge = document.getElementById(`${prefix}-failure-cat-badge`);
    const retryBadge = document.getElementById(`${prefix}-retry-status-badge`);
    const expEl = document.getElementById(`${prefix}-failure-explanation`);
    const retryBtn = document.getElementById(`${prefix}-retry-btn`);
    const reasonEl = document.getElementById(`${prefix}-retry-reason`);
    const metaGrid = document.getElementById(`${prefix}-retry-meta`);

    if (!failureSummary) {
      card.classList.add("hidden");
      return;
    }

    card.classList.remove("hidden");
    stageEl.textContent = `Stage: ${failureSummary.failed_stage || "UNKNOWN"}`;
    catBadge.textContent = failureSummary.category_label || failureSummary.category || "Execution Failure";
    catBadge.className = failureSummary.category === "rate_limited" ? "badge badge-warn" : "badge badge-rose";

    const rInfo = retryInfo || {};
    retryBadge.textContent = retryBadgeText(rInfo);
    retryBadge.className = statusBadgeClass(rInfo.retry_status || "unavailable");
    expEl.textContent = failureSummary.explanation || "Failure occurred during execution.";
    reasonEl.textContent = rInfo.reason || "";

    const canRetry = Boolean(rInfo.can_retry) && !state.retryPending;
    retryBtn.classList.toggle("hidden", !rInfo.can_retry);
    retryBtn.disabled = !canRetry;

    if (metaGrid) {
      clearEl(metaGrid);
      const items = [
        ["Preserved Completed Branches", String(rInfo.preserved_completed_nodes ?? 0)],
        ["Recoverable / Failed Branches", (rInfo.recoverable_nodes || []).join(", ") || "Stage Retry"],
        ["Attempts Used", `${rInfo.attempts_used ?? 0} / ${rInfo.max_attempts ?? 0}`],
        ["Provider Circuit Cooldown", rInfo.circuit_open ? `OPEN (${rInfo.cooldown_remaining_seconds}s remaining)` : "CLOSED (Ready)"],
      ];
      items.forEach(([k, v]) => {
        const box = document.createElement("div");
        box.appendChild(el("span", "kv-k", k));
        box.appendChild(el("span", "kv-v mono", v));
        metaGrid.appendChild(box);
      });
    }
  }

  async function handleRetryTask() {
    if (!state.activeJobId || state.retryPending) return;
    const targetId = state.activeJobId;
    const seq = state.activeSelectionSeq;
    state.retryPending = true;
    const liveBtn = document.getElementById("live-retry-btn");
    const resBtn = document.getElementById("res-retry-btn");
    liveBtn.disabled = true;
    resBtn.disabled = true;
    showBanner("", false);
    try {
      const receipt = await apiJson(`/api/tasks/${encodeURIComponent(targetId)}/retry`, {
        method: "POST",
        body: JSON.stringify({ reason: "User triggered checkpoint-preserving retry from dashboard." }),
      });
      if (!isCurrentJob(targetId, seq)) return;
      state.syncPausedByUser = false;
      showBanner(
        `Task ${receipt.job_id} resumed cleanly into QUEUED (preserved ${receipt.preserved_completed_nodes} completed branch(es)).`,
        false
      );
      switchTab("pipeline");
      await Promise.all([loadLiveStatus(targetId, seq), refreshOverview()]);
      if (isCurrentJob(targetId, seq)) {
        startLiveSync(targetId, seq);
      }
    } catch (err) {
      if (isCurrentJob(targetId, seq)) {
        showBanner(`Retry blocked: ${err.message}`, true);
      }
    } finally {
      state.retryPending = false;
      liveBtn.disabled = false;
      resBtn.disabled = false;
    }
  }

  function applyStatusAndTrace(st, tr, jobId = state.activeJobId, seq = state.activeSelectionSeq) {
    if (jobId && !isCurrentJob(jobId, seq)) return;
    state.lastStatus = st;
    state.lastTrace = tr;

    document.getElementById("live-empty-state").classList.add("hidden");
    document.getElementById("live-content").classList.remove("hidden");
    document.getElementById("live-job-id").textContent = `${st.job_id} (${st.mode})`;
    const badge = document.getElementById("live-status-badge");
    badge.className = statusBadgeClass(st.status);
    badge.textContent = st.status;
    document.getElementById("pipe-timing-chip").textContent =
      `Attempt ${st.attempt_count} · Uncertain: ${st.uncertain_calls} · Elapsed: ${tr.timings?.elapsed_seconds ?? "Live"}`;

    const model = buildPipelineModel(st, tr, state.lastResult);
    updateStageTrack(st.status, model);
    renderFailureCard("live", st.failure_summary || tr.failure_summary, st.retry_info || tr.retry_info);

    const nodeChips = document.getElementById("live-node-counts");
    clearEl(nodeChips);
    Object.entries(st.node_counts || {}).forEach(([k, v]) => {
      nodeChips.appendChild(el("span", "badge badge-neutral mono", `${k}:${v}`));
    });

    const nodesList = document.getElementById("live-nodes-list");
    clearEl(nodesList);
    if (!(tr.nodes || []).length) {
      nodesList.appendChild(el("div", "muted", "No specialist sub-nodes (planning stage or single_agent baseline)."));
    } else {
      tr.nodes.forEach((n) => {
        const item = el("div", "sub-card");
        const top = el("div", "card-header-row");
        const titleBtn = el("button", "btn btn-ghost btn-sm mono", `${n.node_id} · ${n.role_title}`);
        titleBtn.type = "button";
        titleBtn.addEventListener("click", () => handlePipelineSelect("node", n.node_id));
        top.appendChild(titleBtn);
        top.appendChild(el("span", statusBadgeClass(n.status), n.status));
        item.appendChild(top);
        if (n.summary) item.appendChild(el("div", "card-sub", n.summary));
        nodesList.appendChild(item);
      });
    }

    const claimChips = document.getElementById("live-claim-counts");
    clearEl(claimChips);
    Object.entries(st.claim_counts || {}).forEach(([k, v]) => {
      claimChips.appendChild(el("span", "badge badge-neutral mono", `${k}:${v}`));
    });

    const evList = document.getElementById("live-events-list");
    clearEl(evList);
    (tr.events || []).slice(-6).reverse().forEach((ev) => {
      const item = el("div", "sub-card");
      item.appendChild(el("div", "kv-k mono", `${ev.event_type} · ${ev.created_at}`));
      item.appendChild(el("div", "", ev.message));
      evList.appendChild(item);
    });

    // Trace UI
    document.getElementById("trace-empty-state").classList.add("hidden");
    document.getElementById("trace-content").classList.remove("hidden");
    populateTraceEventDropdown(tr.events || []);
    renderTraceTables();

    // Workspace & Inspector & Charts & Pipeline
    renderAgentWorkspace();
    if (state.selectedPipelinePick) {
      renderPipelineInspector(state.selectedPipelinePick.pickType, state.selectedPipelinePick.pickId);
    } else {
      renderPipelineInspector("stage", model.activeFocusId === "lead" ? "lead" : "submission");
    }

    if (state.activeTab === "pipeline" || state.pipeRenderer) {
      void ensureAndUpdatePipeline();
    }
    if (state.activeTab === "analytics") {
      void refreshAnalytics();
    }
  }

  async function loadLiveStatus(jobId, seq = state.activeSelectionSeq) {
    if (!jobId) return null;
    try {
      const [st, tr] = await Promise.all([
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/status`),
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/trace`),
      ]);
      if (!isCurrentJob(jobId, seq)) return null;
      applyStatusAndTrace(st, tr, jobId, seq);
      return st;
    } catch (err) {
      if (isCurrentJob(jobId, seq)) {
        showBanner(`Status error: ${err.message}`, true);
      }
      return null;
    }
  }

  // ---------- AGENT WORKSPACE ----------
  function renderAgentWorkspace() {
    const tr = state.lastTrace;
    const st = state.lastStatus;
    if (!tr || !st) return;

    document.getElementById("ws-empty-state").classList.add("hidden");
    document.getElementById("ws-content").classList.remove("hidden");

    const rosterEl = document.getElementById("ws-roster");
    clearEl(rosterEl);

    const agents = [
      {
        key: "lead",
        title: "Lead Orchestrator",
        subtitle: tr.plan_summary ? tr.plan_summary.complexity : tr.mode,
        status: tr.plan_summary ? "COMPLETED" : st.status,
        objective: (tr.plan_summary && tr.plan_summary.summary) || "Complexity triage, DAG construction, and adjudication.",
        depends: "Task Entry",
        tools: [],
        output: (tr.plan_summary && tr.plan_summary.rationale) || "No plan rationale recorded.",
        duration: null,
        tokens: null,
        steps: null,
        attempts: 1,
        dbNodeId: null,
        roleMatch: "Lead",
        toolTraces: [],
      },
      ...(tr.nodes || []).map((n) => ({
        key: n.node_id,
        title: n.role_title,
        subtitle: `${n.node_id} · ${n.depends_on.length ? `deps: ${n.depends_on.join(",")}` : "root"}`,
        status: n.status,
        objective: n.objective || "Specialist execution branch",
        depends: n.depends_on.join(", ") || "Lead Planner",
        tools: n.allowed_tools || [],
        output: [n.summary || "No output summary yet.", ...(n.evidence_gaps || []).map((g) => `Gap: ${g}`)].join("\n"),
        duration: n.duration_seconds,
        tokens: n.tokens_used,
        steps: n.steps_used,
        attempts: n.attempt_count,
        dbNodeId: n.db_node_id,
        roleMatch: n.role_title,
        toolTraces: n.tool_traces || [],
      })),
      {
        key: "verifier",
        title: "3-Way Verification Engine",
        subtitle: `${(tr.claims || []).length} claims · ${(tr.claim_revisions || []).length} revisions`,
        status: (tr.claims || []).some((c) => c.status === "VERIFIED") ? "COMPLETED" : st.status === "VERIFYING" ? "RUNNING" : "PENDING",
        objective: "Independent SOURCED, AST COMPUTED, and REASONED audit with contradiction detection.",
        depends: "Specialist Outputs",
        tools: ["evaluate_math", "SourceStore"],
        output: "Audits claims in isolated context without inheriting specialist reasoning.",
        duration: null,
        tokens: null,
        steps: null,
        attempts: 1,
        dbNodeId: null,
        roleMatch: "Reviewer",
        toolTraces: [],
      },
    ];

    if (!agents.some((a) => a.key === state.selectedAgentKey)) {
      state.selectedAgentKey = agents[0].key;
    }

    agents.forEach((ag) => {
      const btn = el("button", `agent-roster-card ${ag.key === state.selectedAgentKey ? "selected" : ""}`);
      btn.type = "button";
      const top = el("div", "card-header-row");
      top.appendChild(el("strong", "", ag.title));
      top.appendChild(el("span", statusBadgeClass(ag.status), ag.status));
      btn.appendChild(top);
      btn.appendChild(el("div", "card-sub mono", ag.subtitle));
      btn.addEventListener("click", () => {
        state.selectedAgentKey = ag.key;
        renderAgentWorkspace();
      });
      rosterEl.appendChild(btn);
    });

    const cur = agents.find((a) => a.key === state.selectedAgentKey) || agents[0];
    document.getElementById("ws-agent-title").textContent = cur.title;
    document.getElementById("ws-agent-sub").textContent = `${cur.subtitle} · Job ${tr.job_id}`;
    const wsBadge = document.getElementById("ws-agent-status");
    wsBadge.className = statusBadgeClass(cur.status);
    wsBadge.textContent = cur.status;

    const metricsEl = document.getElementById("ws-agent-metrics");
    clearEl(metricsEl);
    [
      ["Execution Duration", cur.duration != null ? `${cur.duration}s` : "Unavailable"],
      ["Tokens Used", cur.tokens != null ? cur.tokens.toLocaleString() : "Unavailable"],
      ["Tool Steps", cur.steps != null ? String(cur.steps) : "Unavailable"],
      ["Attempts", String(cur.attempts)],
      ["Parent / Dependencies", cur.depends],
    ].forEach(([k, v]) => {
      const d = document.createElement("div");
      d.appendChild(el("span", "kv-k", k));
      d.appendChild(el("span", "kv-v mono", v));
      metricsEl.appendChild(d);
    });

    document.getElementById("ws-agent-objective").textContent = cur.objective;
    const toolsWrap = document.getElementById("ws-agent-tools");
    clearEl(toolsWrap);
    if (cur.tools.length) {
      cur.tools.forEach((t) => toolsWrap.appendChild(el("span", "badge badge-neutral mono", `tool:${t}`)));
    } else {
      toolsWrap.appendChild(el("span", "badge badge-neutral", "No specialist tools granted"));
    }

    document.getElementById("ws-agent-output").textContent = cur.output;

    const claimsWrap = document.getElementById("ws-agent-claims");
    clearEl(claimsWrap);
    const agClaims = (tr.claims || []).filter((c) =>
      cur.key === "verifier"
        ? true
        : cur.dbNodeId
        ? c.task_id === cur.dbNodeId || c.author_agent === cur.roleMatch
        : c.author_agent === cur.roleMatch
    );
    if (!agClaims.length) {
      claimsWrap.appendChild(el("div", "card-sub", "No claims recorded for this agent."));
    } else {
      agClaims.forEach((c) => {
        const box = el("div", "sub-card-white");
        const top = el("div", "card-header-row");
        top.appendChild(el("span", evidenceMeta(c.claim_type).badgeClass, c.claim_type));
        top.appendChild(el("span", statusBadgeClass(c.status), c.status));
        box.appendChild(top);
        box.appendChild(el("div", "", c.claim_text));
        if (c.latest_reviewer_notes) box.appendChild(el("div", "card-sub", `Audit: ${c.latest_reviewer_notes}`));
        claimsWrap.appendChild(box);
      });
    }

    const msgsWrap = document.getElementById("ws-agent-messages");
    clearEl(msgsWrap);
    const agMsgs = (tr.messages || []).filter(
      (m) => m.sender === cur.roleMatch || m.recipient === cur.roleMatch || cur.key === "lead"
    );
    if (!agMsgs.length) {
      msgsWrap.appendChild(el("div", "card-sub", "No structured peer messages involving this agent."));
    } else {
      agMsgs.forEach((m) => {
        const box = el("div", "sub-card-white");
        box.appendChild(el("div", "kv-k mono", `${m.sender} → ${m.recipient} (${m.message_type})`));
        box.appendChild(el("div", "", m.content));
        msgsWrap.appendChild(box);
      });
    }

    const ledWrap = document.getElementById("ws-agent-ledger");
    clearEl(ledWrap);
    const agLedger = (tr.usage_ledger || []).filter((u) =>
      cur.dbNodeId ? u.task_id === cur.dbNodeId : u.task_id === null
    );
    (cur.toolTraces || []).forEach((tt) => {
      const box = el("div", "sub-card-white");
      box.appendChild(el("div", "kv-k mono", `Tool Step ${tt.step}: ${tt.tool_name} (${tt.ok ? "OK" : "ERR"})`));
      box.appendChild(el("div", "card-sub mono", tt.output_preview || ""));
      ledWrap.appendChild(box);
    });
    if (!agLedger.length && !(cur.toolTraces || []).length) {
      ledWrap.appendChild(el("div", "card-sub", "No matched provider or tool invocations."));
    } else {
      agLedger.forEach((u) => {
        const box = el("div", "sub-card-white");
        box.appendChild(el("div", "kv-k mono", `${u.model} · ${u.outcome} · ${u.actual_tokens} tok`));
        if (u.error_message) box.appendChild(el("div", "card-sub text-rose", u.error_message));
        ledWrap.appendChild(box);
      });
    }
  }

  // ---------- RESULTS & EVIDENCE ----------
  function renderVerifiedFindingCard(vf, sourcesById) {
    const ctype = String(vf.claim_type || "REASONED").toUpperCase();
    const meta = evidenceMeta(ctype);
    const card = el("div", `sub-card finding-card ${meta.cardClass}`);
    const top = el("div", "card-header-row");

    const leftBadges = el("div", "action-row");
    leftBadges.appendChild(el("span", meta.badgeClass, meta.label));
    leftBadges.appendChild(el("span", "badge badge-emerald", vf.verification_status || "VERIFIED"));
    leftBadges.appendChild(el("span", "badge badge-neutral", vf.author_agent || "Specialist"));
    top.appendChild(leftBadges);
    if (vf.claim_id) top.appendChild(el("span", "mono card-sub", vf.claim_id));
    card.appendChild(top);
    card.appendChild(el("div", "", vf.statement));

    const metaBox = el("div", "finding-meta");
    if (ctype === "SOURCED") {
      const attrs = Array.isArray(vf.source_attributions) && vf.source_attributions.length
        ? vf.source_attributions
        : (vf.source_ids || []).map((sid) => sourcesById[sid]).filter(Boolean);
      if (attrs.length) {
        attrs.forEach((src) => {
          const line = el("div", "action-row");
          line.appendChild(el("span", "mono", `Source ${src.source_id}${src.title ? ` (${src.title})` : ""}:`));
          const safeHref = safeHttpUrl(src.url);
          if (safeHref) {
            const a = el("a", "link mono", src.url);
            a.href = safeHref;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            line.appendChild(a);
          } else if (src.url) {
            line.appendChild(el("span", "mono", src.url));
          }
          metaBox.appendChild(line);
        });
      } else if (vf.source_ids && vf.source_ids.length) {
        metaBox.appendChild(el("div", "mono", `Source reference(s): ${vf.source_ids.join(", ")}`));
      } else {
        metaBox.appendChild(el("div", "", "Source attribution: No external source record attached."));
      }
      if (vf.checker_notes) metaBox.appendChild(el("div", "", `Sourced Checker: ${vf.checker_notes}`));
    } else if (ctype === "COMPUTED") {
      metaBox.appendChild(
        el("div", "mono", `AST Expression: ${vf.expression || "None recorded"} · Deterministic Check: ${
          vf.deterministic_check_passed === true ? "PASSED" : vf.deterministic_check_passed === false ? "FAILED" : "RECORDED"
        }`)
      );
      if (vf.checker_notes) metaBox.appendChild(el("div", "", `Checker Result: ${vf.checker_notes}`));
      metaBox.appendChild(el("div", "", "Verified via deterministic Python AST math evaluator (not an external source)."));
    } else {
      if (vf.checker_notes) metaBox.appendChild(el("div", "", `Reasoned Checker Audit: ${vf.checker_notes}`));
      metaBox.appendChild(el("div", "", "No external source citation — verified for logical coherence and peer consistency only."));
    }
    card.appendChild(metaBox);
    return card;
  }

  async function loadResult(jobId, seq = state.activeSelectionSeq) {
    if (!jobId) return;
    try {
      const [r, st] = await Promise.all([
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/result`),
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/status`),
      ]);
      if (!isCurrentJob(jobId, seq)) return;
      state.lastResult = r;
      document.getElementById("results-empty-state").classList.add("hidden");
      document.getElementById("results-content").classList.remove("hidden");

      const metrics = r.verification_metrics || {};
      const bt = r.budget_and_timings || {};

      document.getElementById("res-status-value").textContent = r.status;
      document.getElementById("res-mode-sub").textContent = `${r.execution_mode} · ${r.job_id}`;
      document.getElementById("res-verified-count").textContent = String((r.verified_findings || []).length);
      document.getElementById("res-total-claims-sub").textContent = `Total claims: ${metrics.total_claims ?? 0}`;
      document.getElementById("res-unverified-removed").textContent = `${(r.unverified_claims || []).length} / ${r.removed_claims_count ?? 0}`;

      const tokTotal = (bt.actual_tokens || 0) + (bt.reserved_tokens || 0) + (bt.uncertain_tokens || 0);
      const costTotal = (bt.actual_cost_usd || 0) + (bt.reserved_cost_usd || 0) + (bt.uncertain_cost_usd || 0);
      document.getElementById("res-tokens-latency").textContent = `${tokTotal.toLocaleString()} tok · ${bt.elapsed_seconds != null ? `${bt.elapsed_seconds}s` : "—"}`;
      document.getElementById("res-cost-sub").textContent = `Est. $${costTotal.toFixed(6)} (uncertain tok: ${bt.uncertain_tokens || 0})`;

      renderFailureCard("res", st.failure_summary, st.retry_info);

      document.getElementById("res-partial-badge").classList.toggle("hidden", !r.is_partial);
      const fallbackMsg =
        r.status === "FAILED" || r.status === "INTERRUPTED"
          ? `Task ended with status ${r.status}. Inspect Failure Diagnostics and Execution Trace.`
          : "Task has not produced a final answer yet.";
      document.getElementById("res-final-answer").textContent = r.final_answer || fallbackMsg;

      const sourcesById = {};
      (r.evidence_sources || []).forEach((s) => {
        if (s && s.source_id) sourcesById[s.source_id] = s;
      });

      const verList = document.getElementById("res-verified-list");
      clearEl(verList);
      if (!(r.verified_findings || []).length) {
        verList.appendChild(el("div", "empty-state", "No verified findings recorded for this task."));
      } else {
        r.verified_findings.forEach((vf) => verList.appendChild(renderVerifiedFindingCard(vf, sourcesById)));
      }

      document.getElementById("res-sources-count").textContent = String((r.evidence_sources || []).length);
      const srcList = document.getElementById("res-sources-list");
      clearEl(srcList);
      if (!(r.evidence_sources || []).length) {
        srcList.appendChild(el("div", "empty-state", "No external evidence URLs stored for this task."));
      } else {
        r.evidence_sources.forEach((src) => {
          const item = el("div", "sub-card");
          item.appendChild(el("div", "kv-k mono", `${src.source_id} · sha256:${String(src.content_hash || "").slice(0, 12)}`));
          if (src.title) item.appendChild(el("div", "", src.title));
          const safeHref = safeHttpUrl(src.url);
          if (safeHref) {
            const a = el("a", "link mono", src.url);
            a.href = safeHref;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            item.appendChild(a);
          } else {
            item.appendChild(el("span", "mono muted", src.url || ""));
          }
          srcList.appendChild(item);
        });
      }

      const unvList = document.getElementById("res-unverified-list");
      clearEl(unvList);
      if (!(r.unverified_claims || []).length && !r.removed_claims_count) {
        unvList.appendChild(el("div", "empty-state", "Zero unverified or removed claims."));
      } else {
        if (r.removed_claims_count > 0) {
          unvList.appendChild(el("div", "sub-card", `Removed ${r.removed_claims_count} claim(s) that failed deterministic math or citation checks.`));
        }
        (r.unverified_claims || []).forEach((u) => unvList.appendChild(el("div", "sub-card", u)));
      }

      const gapsList = document.getElementById("res-gaps-list");
      clearEl(gapsList);
      const branches = bt.failed_branches || {};
      if (!(r.missing_gaps || []).length && !Object.keys(branches).length) {
        gapsList.appendChild(el("div", "empty-state", "No missing gaps or failed execution branches reported."));
      } else {
        (r.missing_gaps || []).forEach((g) => gapsList.appendChild(el("div", "sub-card", g)));
        Object.entries(branches).forEach(([nodeId, msg]) => {
          gapsList.appendChild(el("div", "sub-card mono", `Branch ${nodeId}: ${msg}`));
        });
      }

      if (state.activeTab === "pipeline" || state.pipeRenderer) void ensureAndUpdatePipeline();
      if (state.activeTab === "analytics") void refreshAnalytics();
    } catch (err) {
      if (isCurrentJob(jobId, seq)) {
        showBanner(`Result error: ${err.message}`, true);
      }
    }
  }

  // ---------- EXECUTION TRACE ----------
  function renderSimpleTable(container, headers, rows, emptyMsg, rowFailureFlags = null) {
    clearEl(container);
    if (!rows.length) {
      container.appendChild(el("div", "empty-state", emptyMsg));
      return;
    }
    const table = document.createElement("table");
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    headers.forEach((h) => hr.appendChild(el("th", "", h)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");
    rows.forEach((cells, rowIdx) => {
      const tr = document.createElement("tr");
      if (rowFailureFlags && rowFailureFlags[rowIdx]) tr.classList.add("row-failure");
      cells.forEach((cell) => {
        const td = document.createElement("td");
        if (cell && cell.nodeType) td.appendChild(cell);
        else td.textContent = cell == null ? "—" : String(cell);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    container.appendChild(table);
  }

  function isFailureEventType(evType) {
    const up = String(evType || "").toUpperCase();
    return up.includes("FAIL") || up.includes("CANCEL") || up.includes("ORPHAN") || up.includes("ERROR");
  }

  function populateTraceEventDropdown(events) {
    const sel = document.getElementById("trace-filter-event-type");
    const prev = sel.value || "ALL";
    clearEl(sel);
    sel.appendChild(el("option", "", "All Event Types")).value = "ALL";
    sel.appendChild(el("option", "", "Failures & Recovery Only")).value = "FAILURES_ONLY";
    Array.from(new Set((events || []).map((e) => e.event_type).filter(Boolean))).sort().forEach((evType) => {
      const opt = el("option", "", evType);
      opt.value = evType;
      sel.appendChild(opt);
    });
    sel.value = Array.from(sel.options).some((o) => o.value === prev) ? prev : "ALL";
  }

  function renderTraceTables() {
    const tr = state.lastTrace;
    if (!tr) return;

    const q = (document.getElementById("trace-search-input").value || "").trim().toLowerCase();
    const nodeFilter = document.getElementById("trace-filter-node-status").value;
    const claimFilter = document.getElementById("trace-filter-claim-status").value;
    const eventFilter = document.getElementById("trace-filter-event-type").value;
    const ledgerFilter = document.getElementById("trace-filter-ledger-outcome").value;

    const matchesQuery = (...parts) => !q || parts.some((p) => String(p || "").toLowerCase().includes(q));

    const allNodes = tr.nodes || [];
    const filteredNodes = allNodes.filter((n) => {
      if (state.traceFailuresOnly && !["FAILED", "CANCELLED"].includes(n.status)) return false;
      if (nodeFilter !== "ALL" && n.status !== nodeFilter) return false;
      return matchesQuery(n.node_id, n.role_title, n.status, n.summary, (n.depends_on || []).join(" "));
    });
    document.getElementById("trace-nodes-count").textContent = `${filteredNodes.length} / ${allNodes.length}`;
    renderSimpleTable(
      document.getElementById("trace-nodes-wrap"),
      ["Node ID", "Role", "Status", "Depends On", "Duration / Tok", "Summary"],
      filteredNodes.map((n) => {
        const navBtn = el("button", "btn btn-ghost btn-sm mono", n.node_id);
        navBtn.type = "button";
        navBtn.title = "Inspect node in Pipeline";
        navBtn.addEventListener("click", () => {
          handlePipelineSelect("node", n.node_id);
          switchTab("pipeline");
        });
        return [
          navBtn,
          el("span", "col-nowrap", n.role_title),
          el("span", statusBadgeClass(n.status), n.status),
          el("span", "mono", (n.depends_on || []).join(", ") || "—"),
          el("span", "mono col-nowrap", `${n.duration_seconds != null ? `${n.duration_seconds}s` : "—"} · ${n.tokens_used ?? "—"}`),
          el("div", "col-wrap", n.summary || "—"),
        ];
      }),
      allNodes.length ? "No DAG task nodes match the active filter/search." : "No DAG task nodes recorded.",
      filteredNodes.map((n) => ["FAILED", "CANCELLED"].includes(n.status))
    );

    const allClaims = tr.claims || [];
    const filteredClaims = allClaims.filter((c) => {
      if (state.traceFailuresOnly && !["UNVERIFIED", "REMOVED"].includes(c.status)) return false;
      if (claimFilter !== "ALL" && c.status !== claimFilter) return false;
      return matchesQuery(c.claim_id, c.author_agent, c.claim_type, c.status, c.claim_text, c.expression, (c.source_ids || []).join(" "), c.latest_reviewer_notes);
    });
    document.getElementById("trace-claims-count").textContent = `${filteredClaims.length} / ${allClaims.length}`;
    renderSimpleTable(
      document.getElementById("trace-claims-wrap"),
      ["Claim ID", "Author", "Evidence Type", "Verification", "Details (Expr / Sources)", "Claim Text"],
      filteredClaims.map((c) => {
        const meta = evidenceMeta(c.claim_type);
        const detailTxt = c.expression
          ? `AST: ${c.expression}`
          : c.source_ids && c.source_ids.length
          ? `Sources: ${c.source_ids.join(", ")}`
          : c.claim_type === "REASONED"
          ? "No external source (logical audit)"
          : "None";
        return [
          el("span", "mono col-nowrap", c.claim_id),
          el("span", "col-nowrap", c.author_agent),
          el("span", meta.badgeClass, meta.label),
          el("span", statusBadgeClass(c.status), c.status),
          el("div", "mono col-wrap", detailTxt),
          el("div", "col-wrap", c.claim_text),
        ];
      }),
      allClaims.length ? "No claims match the active filter/search." : "No extracted claims recorded.",
      filteredClaims.map((c) => ["REMOVED", "UNVERIFIED"].includes(c.status))
    );

    const allRevs = tr.claim_revisions || [];
    const filteredClaimIds = new Set(filteredClaims.map((c) => c.claim_id));
    const filteredRevs = allRevs.filter((r) => {
      if (claimFilter !== "ALL" && !filteredClaimIds.has(r.claim_id)) return false;
      if (state.traceFailuresOnly && !["REMOVED", "UNVERIFIED", "NEEDS_REVISION"].includes(r.verdict)) return false;
      return matchesQuery(r.claim_id, r.claim_type, r.verdict, r.reviewer_notes);
    });
    document.getElementById("trace-revisions-count").textContent = `${filteredRevs.length} / ${allRevs.length}`;
    renderSimpleTable(
      document.getElementById("trace-revisions-wrap"),
      ["Claim ID", "Evidence Type", "Attempt", "Verdict", "Deterministic", "Reviewer Notes"],
      filteredRevs.map((r) => {
        const meta = evidenceMeta(r.claim_type);
        return [
          el("span", "mono col-nowrap", r.claim_id),
          el("span", meta.badgeClass, meta.label),
          r.attempt_no,
          el("span", statusBadgeClass(r.verdict), r.verdict),
          r.deterministic_check_passed === null ? "N/A" : String(r.deterministic_check_passed),
          el("div", "col-wrap", r.reviewer_notes || "—"),
        ];
      }),
      allRevs.length ? "No verification revisions match the active filter/search." : "No verification revisions recorded.",
      filteredRevs.map((r) => ["REMOVED", "UNVERIFIED", "NEEDS_REVISION"].includes(r.verdict))
    );

    const allMsgs = tr.messages || [];
    const filteredMsgs = allMsgs.filter((m) => matchesQuery(m.sender, m.recipient, m.message_type, m.content));
    document.getElementById("trace-messages-count").textContent = `${filteredMsgs.length} / ${allMsgs.length}`;
    renderSimpleTable(
      document.getElementById("trace-messages-wrap"),
      ["Sender", "Recipient", "Type", "Content"],
      filteredMsgs.map((m) => [
        el("span", "col-nowrap", m.sender),
        el("span", "col-nowrap", m.recipient),
        el("span", "badge badge-neutral mono", m.message_type),
        el("div", "col-wrap", m.content),
      ]),
      allMsgs.length ? "No peer messages match the active search." : "No inter-agent messages recorded."
    );

    const allEvents = tr.events || [];
    const filteredEvents = allEvents.filter((e) => {
      if ((state.traceFailuresOnly || eventFilter === "FAILURES_ONLY") && !isFailureEventType(e.event_type)) return false;
      if (eventFilter !== "ALL" && eventFilter !== "FAILURES_ONLY" && e.event_type !== eventFilter) return false;
      return matchesQuery(e.event_type, e.message, e.created_at, e.node_id);
    });
    document.getElementById("trace-events-count").textContent = `${filteredEvents.length} / ${allEvents.length}`;
    renderSimpleTable(
      document.getElementById("trace-events-wrap"),
      ["Event", "Message", "Created (UTC)"],
      filteredEvents.map((e) => [
        el("span", isFailureEventType(e.event_type) ? "badge badge-rose mono" : "mono col-nowrap", e.event_type),
        el("div", "col-wrap", e.message),
        el("span", "mono col-nowrap", e.created_at),
      ]),
      allEvents.length ? "No events match the active filter/search." : "No job events recorded.",
      filteredEvents.map((e) => isFailureEventType(e.event_type))
    );

    const allLedger = tr.usage_ledger || [];
    const filteredLedger = allLedger.filter((u) => {
      if (state.traceFailuresOnly && String(u.outcome || "").toUpperCase() === "SUCCEEDED") return false;
      if (ledgerFilter !== "ALL" && u.outcome !== ledgerFilter) return false;
      return matchesQuery(u.call_id, u.provider, u.model, u.outcome, u.error_category, u.error_message);
    });
    document.getElementById("trace-ledger-count").textContent = `${filteredLedger.length} / ${allLedger.length}`;
    renderSimpleTable(
      document.getElementById("trace-ledger-wrap"),
      ["Call ID", "Model", "Outcome", "Error / Category", "Actual Tok", "Uncertain Tok", "Est. Cost"],
      filteredLedger.map((u) => [
        el("span", "mono col-nowrap", u.call_id),
        el("span", "mono col-nowrap", u.model),
        el("span", statusBadgeClass(u.outcome), u.outcome),
        el("div", "col-wrap mono", u.error_category ? `${u.error_category}: ${u.error_message || ""}` : u.error_message || "—"),
        u.actual_tokens,
        u.uncertain_tokens,
        `$${Number(u.actual_cost_usd || 0).toFixed(6)}`,
      ]),
      allLedger.length ? "No ledger rows match the active filter/search." : "No provider calls recorded.",
      filteredLedger.map((u) => String(u.outcome || "").toUpperCase() !== "SUCCEEDED")
    );

    const isFiltered = Boolean(q) || state.traceFailuresOnly || nodeFilter !== "ALL" || claimFilter !== "ALL" || eventFilter !== "ALL" || ledgerFilter !== "ALL";
    document.getElementById("trace-filter-summary").textContent = isFiltered
      ? "Filters active (client-side view only; backend trace intact)"
      : "Showing all trace records";
  }

  // ---------- ANALYTICS & COMPARE ----------
  async function refreshAnalytics() {
    try {
      const charts = await loadChartsModule();
      const scope = document.getElementById("analytics-scope-select").value;
      const summaries = scope === "ACTIVE_ONLY" ? [] : state.recentSummaries;
      charts.renderDurationChart(document.getElementById("chart-duration"), state.lastTrace, showTooltip);
      charts.renderEvidenceChart(document.getElementById("chart-evidence"), state.lastTrace, state.lastResult, showTooltip);
      charts.renderTokenCostChart(document.getElementById("chart-tokens"), state.lastTrace, state.lastOverview, showTooltip);
      charts.renderComparisonChart(document.getElementById("chart-compare"), state.lastComparison, summaries, showTooltip);
    } catch (err) {
      showBanner(`Analytics render error: ${err.message}`, true);
    }
  }

  async function handleCompareSubmit(ev) {
    ev.preventDefault();
    const maId = document.getElementById("cmp-ma-input").value.trim();
    const saId = document.getElementById("cmp-sa-input").value.trim();
    showBanner("", false);
    try {
      const cmp = await apiJson(
        `/api/compare?multi_agent_job_id=${encodeURIComponent(maId)}&single_agent_job_id=${encodeURIComponent(saId)}`
      );
      state.lastComparison = cmp;
      const card = document.getElementById("compare-result-card");
      card.classList.remove("hidden");
      const m = cmp.multi_agent;
      const s = cmp.single_agent;
      const d = cmp.comparison_summary || {};
      document.getElementById("cmp-delta-pill").textContent =
        `Verified delta: ${d.verified_findings_delta >= 0 ? "+" : ""}${d.verified_findings_delta}`;
      document.getElementById("cmp-notes").textContent = d.notes || "";

      renderSimpleTable(
        document.getElementById("compare-table-wrap"),
        ["Metric", "Multi-Agent Team", "Single-Agent Baseline", "Delta (Team − Baseline)"],
        [
          ["Job ID", el("span", "mono", m.job_id), el("span", "mono", s.job_id), "—"],
          ["Status", el("span", statusBadgeClass(m.status), m.status), el("span", statusBadgeClass(s.status), s.status), "—"],
          ["Verified Findings", m.verified_findings_count, s.verified_findings_count, d.verified_findings_delta],
          ["Unverified Claims", m.unverified_claims_count, s.unverified_claims_count, d.unverified_claims_delta],
          ["Removed Claims", m.removed_claims_count, s.removed_claims_count, m.removed_claims_count - s.removed_claims_count],
          ["Evidence Sources", m.evidence_sources_count, s.evidence_sources_count, d.evidence_sources_delta],
          ["Total Tokens", m.total_tokens, s.total_tokens, d.tokens_delta],
          ["Latency (s)", m.elapsed_seconds ?? "—", s.elapsed_seconds ?? "—", d.elapsed_seconds_delta ?? "—"],
          ["Est. Cost (USD)", `$${m.total_cost_usd.toFixed(6)}`, `$${s.total_cost_usd.toFixed(6)}`, `$${Number(d.cost_delta_usd || 0).toFixed(6)}`],
        ],
        "No comparison loaded."
      );
      void refreshAnalytics();
    } catch (err) {
      showBanner(`Compare failed: ${err.message}`, true);
    }
  }

  // ---------- INIT & EVENTS ----------
  document.addEventListener("DOMContentLoaded", () => {
    setPromptValue(DEMO_PROMPT);

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.getElementById("ov-open-pipeline-btn").addEventListener("click", () => switchTab("pipeline"));
    document.getElementById("ov-try-demo-btn").addEventListener("click", () => {
      setPromptValue(DEMO_PROMPT);
      document.getElementById("mode-select").value = "multi_agent";
      document.getElementById("prompt-input").focus();
    });
    document.getElementById("load-demo-btn").addEventListener("click", () => {
      setPromptValue(DEMO_PROMPT);
      document.getElementById("mode-select").value = "multi_agent";
    });
    document.getElementById("clear-prompt-btn").addEventListener("click", () => {
      setPromptValue("");
      document.getElementById("prompt-input").focus();
    });

    document.getElementById("copy-mcp-btn").addEventListener("click", async () => {
      const txt = document.getElementById("mcp-url-preview").textContent;
      try {
        await navigator.clipboard.writeText(txt);
        showBanner("Copied MCP endpoint URL.", false);
      } catch {
        showBanner("Copy failed; select URL manually.", true);
      }
    });

    document.getElementById("session-job-select").addEventListener("change", (e) => {
      if (e.target.value) setActiveJob(e.target.value);
    });

    document.getElementById("load-job-btn").addEventListener("click", () => {
      const val = document.getElementById("global-job-input").value.trim();
      if (!val) {
        showBanner("Enter a job_id first.", true);
        return;
      }
      showBanner("", false);
      setActiveJob(val);
    });

    document.getElementById("refresh-overview-btn").addEventListener("click", refreshOverview);
    document.getElementById("clear-history-btn").addEventListener("click", () => {
      state.trackedIds = [];
      localStorage.removeItem(STORAGE_KEY);
      void refreshRecentTasks();
    });

    document.querySelectorAll(".preset-btn").forEach((btn) => {
      btn.addEventListener("click", () => setPromptValue(PRESETS[btn.dataset.preset] || ""));
    });

    document.getElementById("prompt-input").addEventListener("input", (e) => {
      document.getElementById("prompt-char-count").textContent = `${e.target.value.length} / 8000`;
    });

    document.getElementById("submit-task-form").addEventListener("submit", handleFormSubmit);
    document.getElementById("submit-single-btn").addEventListener("click", handleSingleBaselineSubmit);
    document.getElementById("submit-pair-btn").addEventListener("click", handlePairSubmit);
    document.getElementById("live-retry-btn").addEventListener("click", handleRetryTask);
    document.getElementById("res-retry-btn").addEventListener("click", handleRetryTask);

    document.getElementById("watch-live-btn").addEventListener("click", () => {
      if (state.activeJobId) {
        setActiveJob(state.activeJobId);
        switchTab("pipeline");
      }
    });
    document.getElementById("goto-compare-pair-btn").addEventListener("click", () => switchTab("analytics"));

    document.getElementById("toggle-poll-btn").addEventListener("click", () => {
      if (state.sseSource || state.pollTimer) {
        state.syncPausedByUser = true;
        stopLiveSync();
        updateSyncBadge("fallback", "SYNC PAUSED BY USER");
        document.getElementById("toggle-poll-btn").textContent = "Live Sync: Off";
      } else if (state.activeJobId) {
        state.syncPausedByUser = false;
        const jid = state.activeJobId;
        const seq = state.activeSelectionSeq;
        startLiveSync(jid, seq);
        document.getElementById("toggle-poll-btn").textContent = "Live Sync: Auto";
      }
    });

    document.getElementById("refresh-live-btn").addEventListener("click", () => loadLiveStatus(state.activeJobId, state.activeSelectionSeq));
    document.getElementById("refresh-results-btn").addEventListener("click", () => loadResult(state.activeJobId, state.activeSelectionSeq));
    document.getElementById("refresh-trace-btn").addEventListener("click", () => loadLiveStatus(state.activeJobId, state.activeSelectionSeq));
    document.getElementById("compare-form").addEventListener("submit", handleCompareSubmit);
    document.getElementById("analytics-scope-select").addEventListener("change", refreshAnalytics);

    // Pipeline interactive toolbar controls
    document.getElementById("pipe-mode-3d-btn").addEventListener("click", async () => {
      await mountPipelineRenderer("3d");
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-mode-2d-btn").addEventListener("click", async () => {
      await mountPipelineRenderer("2d");
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-play-pause-btn").addEventListener("click", () => {
      state.pipeOpts.paused = !state.pipeOpts.paused;
      document.getElementById("pipe-play-pause-btn").textContent = state.pipeOpts.paused ? "Resume Visuals" : "Pause Visuals";
      document.getElementById("pipe-playback-note").textContent = state.pipeOpts.paused ? "Visuals Paused (Backend Active)" : "Visuals Live";
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-follow-btn").addEventListener("click", () => {
      state.pipeOpts.followLatest = !state.pipeOpts.followLatest;
      document.getElementById("pipe-follow-btn").classList.toggle("btn-active-pill", state.pipeOpts.followLatest);
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-zoom-in-btn").addEventListener("click", () => state.pipeRenderer && state.pipeRenderer.zoomIn());
    document.getElementById("pipe-zoom-out-btn").addEventListener("click", () => state.pipeRenderer && state.pipeRenderer.zoomOut());
    document.getElementById("pipe-fit-btn").addEventListener("click", () => state.pipeRenderer && state.pipeRenderer.fitScreen());
    document.getElementById("pipe-reset-cam-btn").addEventListener("click", () => state.pipeRenderer && state.pipeRenderer.resetView());
    document.getElementById("pipe-fullscreen-btn").addEventListener("click", () => {
      const lay = document.getElementById("pipeline-layout");
      const active = lay.classList.toggle("fullscreen-active");
      document.getElementById("pipe-fullscreen-btn").textContent = active ? "Exit Fullscreen" : "Fullscreen";
      if (state.pipeRenderer && state.pipeRenderer.fitScreen) state.pipeRenderer.fitScreen();
    });
    document.getElementById("pipe-toggle-completed-btn").addEventListener("click", () => {
      state.pipeOpts.showCompleted = !state.pipeOpts.showCompleted;
      const btn = document.getElementById("pipe-toggle-completed-btn");
      btn.textContent = `Completed: ${state.pipeOpts.showCompleted ? "Shown" : "Hidden"}`;
      btn.classList.toggle("btn-active-pill", state.pipeOpts.showCompleted);
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-toggle-edges-btn").addEventListener("click", () => {
      state.pipeOpts.showEdges = !state.pipeOpts.showEdges;
      const btn = document.getElementById("pipe-toggle-edges-btn");
      btn.textContent = `Edges: ${state.pipeOpts.showEdges ? "Shown" : "Hidden"}`;
      btn.classList.toggle("btn-active-pill", state.pipeOpts.showEdges);
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-highlight-fail-btn").addEventListener("click", () => {
      state.pipeOpts.highlightFailures = !state.pipeOpts.highlightFailures;
      document.getElementById("pipe-highlight-fail-btn").classList.toggle("btn-active-pill", state.pipeOpts.highlightFailures);
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-status-filter").addEventListener("change", (e) => {
      state.pipeOpts.statusFilter = e.target.value;
      void ensureAndUpdatePipeline();
    });
    document.getElementById("pipe-agent-filter").addEventListener("change", (e) => {
      state.pipeOpts.agentFilter = e.target.value;
      if (e.target.value !== "ALL" && state.pipeRenderer) state.pipeRenderer.focusNode(e.target.value);
      void ensureAndUpdatePipeline();
    });

    // Stage stepper click inspection
    document.querySelectorAll("#stage-pipeline .stage-step").forEach((stepEl) => {
      stepEl.addEventListener("click", () => {
        const sMap = {
          QUEUED: "submission",
          PLANNING: "lead",
          EXECUTING: "lead",
          MESSAGES: "lead",
          VERIFYING: "verification",
          REVISING: "revision",
          TERMINAL: "synthesis",
        };
        handlePipelineSelect("stage", sMap[stepEl.dataset.stage] || "lead");
      });
    });

    document.getElementById("insp-open-workspace-btn").addEventListener("click", () => switchTab("workspace"));
    document.getElementById("insp-open-trace-btn").addEventListener("click", () => switchTab("trace"));
    document.getElementById("ws-open-pipeline-btn").addEventListener("click", () => {
      const k = state.selectedAgentKey;
      switchTab("pipeline");
      if (k && !["lead", "verifier"].includes(k)) {
        handlePipelineSelect("node", k);
        if (state.pipeRenderer) state.pipeRenderer.focusNode(k);
      } else {
        handlePipelineSelect("stage", k === "verifier" ? "verification" : "lead");
      }
    });

    // Debounced Trace Filtering
    let searchTimer = null;
    document.getElementById("trace-search-input").addEventListener("input", () => {
      if (searchTimer) clearTimeout(searchTimer);
      searchTimer = setTimeout(renderTraceTables, 120);
    });
    ["trace-filter-node-status", "trace-filter-claim-status", "trace-filter-event-type", "trace-filter-ledger-outcome"].forEach((id) => {
      document.getElementById(id).addEventListener("change", renderTraceTables);
    });
    document.getElementById("trace-failures-only-btn").addEventListener("click", () => {
      state.traceFailuresOnly = !state.traceFailuresOnly;
      document.getElementById("trace-failures-only-btn").classList.toggle("btn-primary", state.traceFailuresOnly);
      renderTraceTables();
    });
    document.getElementById("trace-clear-filters-btn").addEventListener("click", () => {
      state.traceFailuresOnly = false;
      document.getElementById("trace-failures-only-btn").classList.remove("btn-primary");
      document.getElementById("trace-search-input").value = "";
      document.getElementById("trace-filter-node-status").value = "ALL";
      document.getElementById("trace-filter-claim-status").value = "ALL";
      document.getElementById("trace-filter-event-type").value = "ALL";
      document.getElementById("trace-filter-ledger-outcome").value = "ALL";
      renderTraceTables();
    });
    document.getElementById("trace-expand-all-btn").addEventListener("click", () => {
      document.querySelectorAll("#trace-content details").forEach((d) => { d.open = true; });
    });
    document.getElementById("trace-collapse-all-btn").addEventListener("click", () => {
      document.querySelectorAll("#trace-content details").forEach((d) => { d.open = false; });
    });

    // Browser tab visibility lifecycle management
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stopLiveSync();
        if (state.activeJobId && !(state.lastStatus && state.lastStatus.is_terminal)) {
          updateSyncBadge("fallback", "PAUSED (Tab Hidden)");
        }
      } else if (state.activeJobId && !state.syncPausedByUser) {
        const targetId = state.activeJobId;
        const seq = state.activeSelectionSeq;
        void (async () => {
          const st = await loadLiveStatus(targetId, seq);
          if (document.hidden || state.syncPausedByUser || !isCurrentJob(targetId, seq)) return;
          if (st && !st.is_terminal) {
            startLiveSync(targetId, seq);
          } else if (st && st.is_terminal) {
            updateSyncBadge("historical", `HISTORICAL · ${st.status}`);
            void Promise.all([
              loadResult(targetId, seq),
              refreshOverviewOnTerminal(targetId, st),
            ]);
          }
        })();
      }
    });

    window.addEventListener("beforeunload", () => {
      stopLiveSync();
      if (state.pipeRenderer) state.pipeRenderer.destroy();
    });

    void refreshOverview();
  });
})();
