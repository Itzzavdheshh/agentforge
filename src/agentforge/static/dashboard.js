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

  const state = {
    activeJobId: "",
    trackedIds: loadTrackedIds(),
    recentSummaries: [],
    pollTimer: null,
    autoPoll: false,
    lastPair: null,
    lastTrace: null,
    retryPending: false,
    traceFailuresOnly: false,
  };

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
      // Ignore storage quota errors gracefully.
    }
  }

  function clearEl(node) {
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
    if (["PARTIAL", "UNVERIFIED", "NEEDS_REVISION", "DEGRADED", "PENDING", "COOLDOWN", "IN_PROGRESS"].includes(up)) {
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
    if (st === "COOLDOWN") {
      return `COOLDOWN (${Number(retryInfo.cooldown_remaining_seconds || 0)}s)`;
    }
    if (st === "EXHAUSTED") return "RETRY EXHAUSTED";
    if (st === "IN_PROGRESS") return "IN PROGRESS";
    if (st === "NOT_NEEDED") return "COMPLETED";
    return "RETRY UNAVAILABLE";
  }

  function showBanner(msg, isError) {
    const b = document.getElementById("global-banner");
    if (!msg) {
      b.classList.add("hidden");
      b.textContent = "";
      return;
    }
    b.textContent = msg;
    b.className = isError ? "banner banner-err" : "banner banner-ok";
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
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
  }

  function setPromptValue(text) {
    const area = document.getElementById("prompt-input");
    area.value = text;
    document.getElementById("prompt-char-count").textContent = `${text.length} / 8000`;
  }

  function setActiveJob(jobId, opts = { fetchDetails: true }) {
    const clean = (jobId || "").trim();
    state.activeJobId = clean;
    document.getElementById("global-job-input").value = clean;
    if (clean) {
      saveTrackedId(clean);
      if (opts.fetchDetails) {
        void Promise.all([loadLiveStatus(clean), loadResult(clean), loadTrace(clean), refreshRecentTasks()]);
      }
    }
  }

  async function refreshOverview() {
    try {
      const ov = await apiJson("/api/overview");
      document.getElementById("brand-name").textContent = ov.identity.name || "AgentForge";
      document.getElementById("brand-tagline").textContent = ov.identity.tagline || "";
      document.getElementById("milestone-badge").textContent = ov.identity.milestone || "M9";
      const fullMcp = `${window.location.origin}${ov.identity.mcp_endpoint || "/mcp"}`;
      document.getElementById("mcp-url-preview").textContent = fullMcp;

      const pillH = document.getElementById("pill-health");
      const pillDb = document.getElementById("pill-db");
      const pillW = document.getElementById("pill-worker");

      const hOk = ov.health.status === "ready";
      pillH.textContent = `System: ${ov.health.status}`;
      pillH.className = `status-pill ${hOk ? "status-ok" : ov.health.status === "degraded" ? "status-warn" : "status-err"}`;

      const dbOk = ov.health.database === "ok";
      pillDb.textContent = `DB: ${ov.health.database}`;
      pillDb.className = `status-pill ${dbOk ? "status-ok" : "status-err"}`;

      pillW.textContent = `Worker: ${ov.worker.enabled ? "active" : "disabled"}`;
      pillW.className = `status-pill ${ov.worker.enabled ? "status-ok" : "status-warn"}`;

      document.getElementById("ov-health-state").textContent = ov.health.emergency_stop ? "EMERGENCY STOP" : ov.health.status.toUpperCase();
      document.getElementById("ov-db-detail").textContent = `Database: ${ov.health.database}`;

      document.getElementById("ov-worker-state").textContent = ov.worker.enabled ? "Running" : "Off";
      document.getElementById("ov-worker-detail").textContent = `max_jobs=${ov.worker.max_active_jobs} poll=${ov.worker.poll_interval_seconds}s lease=${ov.worker.lease_seconds}s`;

      document.getElementById("ov-provider-state").textContent = ov.provider.model;
      document.getElementById("ov-provider-detail").textContent = `provider=${ov.provider.name} ready=${ov.provider.configured} web=${ov.provider.web_search_enabled}`;

      const qc = ov.queue_counts;
      document.getElementById("ov-queue-total").textContent = `${qc.total} tasks`;
      document.getElementById("ov-queue-detail").textContent = `Q:${qc.queued} Active:${qc.active} Done:${qc.completed} Partial:${qc.partial} Fail:${qc.failed + qc.interrupted}`;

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
    } catch (err) {
      showBanner(`Overview error: ${err.message}`, true);
    }
  }

  async function refreshRecentTasks() {
    const wrap = document.getElementById("recent-tasks-container");
    clearEl(wrap);
    if (!state.trackedIds.length) {
      wrap.appendChild(el("div", "empty-state", "No tasks submitted or loaded in this session yet. Submit a task or paste a job_id above."));
      return;
    }
    try {
      const resp = await apiJson("/api/tasks/summaries", {
        method: "POST",
        body: JSON.stringify({ job_ids: state.trackedIds }),
      });
      const tasks = resp.tasks || [];
      state.recentSummaries = tasks;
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
        const bLive = el("button", "btn btn-ghost btn-sm", "Live");
        bLive.type = "button";
        bLive.addEventListener("click", () => {
          setActiveJob(t.job_id);
          switchTab("live");
        });
        const bRes = el("button", "btn btn-ghost btn-sm", "Result");
        bRes.type = "button";
        bRes.addEventListener("click", () => {
          setActiveJob(t.job_id);
          switchTab("results");
        });
        const bTrace = el("button", "btn btn-ghost btn-sm", "Trace");
        bTrace.type = "button";
        bTrace.addEventListener("click", () => {
          setActiveJob(t.job_id);
          switchTab("trace");
        });
        const bCmp = el("button", "btn btn-ghost btn-sm", t.mode === "single_agent" ? "→ Compare SA" : "→ Compare MA");
        bCmp.type = "button";
        bCmp.addEventListener("click", () => {
          const targetId = t.mode === "single_agent" ? "cmp-sa-input" : "cmp-ma-input";
          document.getElementById(targetId).value = t.job_id;
          switchTab("compare");
        });
        actRow.appendChild(bLive);
        actRow.appendChild(bRes);
        actRow.appendChild(bTrace);
        actRow.appendChild(bCmp);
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

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    state.autoPoll = false;
    document.getElementById("toggle-poll-btn").textContent = "Auto-Poll: Off";
  }

  function startPolling() {
    stopPolling();
    if (!state.activeJobId) return;
    state.autoPoll = true;
    document.getElementById("toggle-poll-btn").textContent = "Auto-Poll: On (2.5s)";
    state.pollTimer = setInterval(async () => {
      if (!state.activeJobId) {
        stopPolling();
        return;
      }
      const st = await loadLiveStatus(state.activeJobId);
      if (st && st.is_terminal) {
        stopPolling();
        await Promise.all([loadResult(state.activeJobId), loadTrace(state.activeJobId), refreshOverview()]);
      }
    }, 2500);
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
      setActiveJob(receipt.job_id, { fetchDetails: false });
      await refreshOverview();
      showBanner(`Task ${receipt.job_id} queued successfully (${receipt.mode}).`, false);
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
      setActiveJob(receipt.job_id, { fetchDetails: false });
      await refreshOverview();
      showBanner(`Single-agent baseline ${receipt.job_id} queued successfully.`, false);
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
      const ma = await apiJson("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          prompt: document.getElementById("prompt-input").value.trim(),
          mode: "multi_agent",
          ...(idemRaw ? { idempotency_key: `${idemRaw}-ma` } : {}),
        }),
      });
      const sa = await apiJson("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          prompt: document.getElementById("prompt-input").value.trim(),
          mode: "single_agent",
          ...(idemRaw ? { idempotency_key: `${idemRaw}-sa` } : {}),
        }),
      });
      saveTrackedId(ma.job_id);
      saveTrackedId(sa.job_id);
      state.lastPair = { ma: ma.job_id, sa: sa.job_id };
      document.getElementById("cmp-ma-input").value = ma.job_id;
      document.getElementById("cmp-sa-input").value = sa.job_id;
      renderReceiptCard([ma, sa]);
      setActiveJob(ma.job_id, { fetchDetails: false });
      await refreshOverview();
      showBanner(`Paired runs queued (${ma.job_id} & ${sa.job_id}).`, false);
    } catch (err) {
      showBanner(`Pair submission failed: ${err.message}`, true);
    } finally {
      btn.disabled = false;
    }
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
        ["Recoverable / Failed Branches", (rInfo.recoverable_nodes || []).join(", ") || "None / Stage Retry"],
        ["Attempts Used", `${rInfo.attempts_used ?? 0} / ${rInfo.max_attempts ?? 0}`],
        [
          "Provider Circuit Cooldown",
          rInfo.circuit_open ? `OPEN (${rInfo.cooldown_remaining_seconds}s remaining)` : "CLOSED (Ready)",
        ],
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
    state.retryPending = true;
    const liveBtn = document.getElementById("live-retry-btn");
    const resBtn = document.getElementById("res-retry-btn");
    liveBtn.disabled = true;
    resBtn.disabled = true;
    showBanner("", false);
    try {
      const receipt = await apiJson(`/api/tasks/${encodeURIComponent(state.activeJobId)}/retry`, {
        method: "POST",
        body: JSON.stringify({ reason: "User triggered checkpoint-preserving retry from dashboard." }),
      });
      showBanner(
        `Task ${receipt.job_id} resumed cleanly into QUEUED (preserved ${receipt.preserved_completed_nodes} completed branch(es)).`,
        false
      );
      switchTab("live");
      await Promise.all([loadLiveStatus(state.activeJobId), loadTrace(state.activeJobId), refreshOverview()]);
      startPolling();
    } catch (err) {
      showBanner(`Retry blocked: ${err.message}`, true);
    } finally {
      state.retryPending = false;
      liveBtn.disabled = false;
      resBtn.disabled = false;
    }
  }

  function updateStageTrack(statusStr) {
    const order = ["QUEUED", "PLANNING", "EXECUTING", "VERIFYING", "SYNTHESIZING", "TERMINAL"];
    const normalized = statusStr === "CLAIMED" ? "QUEUED" : statusStr;
    const isFailed = ["FAILED", "INTERRUPTED"].includes(normalized);
    const isTerminalDone = ["COMPLETED", "PARTIAL"].includes(normalized);
    const activeIdx = isFailed || isTerminalDone ? 5 : Math.max(0, order.indexOf(normalized));

    document.querySelectorAll("#stage-pipeline .stage-step").forEach((stepEl, idx) => {
      stepEl.className = "stage-step";
      if (isFailed && idx === 5) {
        stepEl.classList.add("fail");
        stepEl.textContent = normalized;
      } else if (isTerminalDone && idx === 5) {
        stepEl.classList.add("done");
        stepEl.textContent = normalized;
      } else if (idx < activeIdx) {
        stepEl.classList.add("done");
      } else if (idx === activeIdx) {
        stepEl.classList.add("current");
      }
      if (idx === 5 && !isFailed && !isTerminalDone) {
        stepEl.textContent = "FINAL";
      }
    });
  }

  async function loadLiveStatus(jobId) {
    if (!jobId) return null;
    try {
      const [st, tr] = await Promise.all([
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/status`),
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/trace`),
      ]);
      document.getElementById("live-empty-state").classList.add("hidden");
      document.getElementById("live-content").classList.remove("hidden");

      document.getElementById("live-job-id").textContent = st.job_id;
      document.getElementById("live-mode-title").textContent = `${st.mode} execution`;
      const badge = document.getElementById("live-status-badge");
      badge.className = statusBadgeClass(st.status);
      badge.textContent = st.status;
      updateStageTrack(st.status);

      document.getElementById("live-attempts").textContent =
        st.attempt_count > 1 ? `${st.attempt_count} (Recovered)` : String(st.attempt_count);
      document.getElementById("live-uncertain").textContent = String(st.uncertain_calls);
      document.getElementById("live-started").textContent = st.started_at || "Pending";
      document.getElementById("live-completed").textContent = st.completed_at || "In progress";

      renderFailureCard("live", st.failure_summary || tr.failure_summary, st.retry_info || tr.retry_info);

      const nodeChips = document.getElementById("live-node-counts");
      clearEl(nodeChips);
      Object.entries(st.node_counts || {}).forEach(([k, v]) => {
        nodeChips.appendChild(el("span", "badge badge-neutral mono", `${k}:${v}`));
      });

      const nodesList = document.getElementById("live-nodes-list");
      clearEl(nodesList);
      if (!(tr.nodes || []).length) {
        nodesList.appendChild(el("div", "muted", "No DAG specialist nodes yet (planning or single-agent mode)."));
      } else {
        tr.nodes.forEach((n) => {
          const item = el("div", "sub-card");
          const top = el("div", "card-header-row");
          top.appendChild(el("strong", "mono", `${n.node_id} · ${n.role_title}`));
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

      return st;
    } catch (err) {
      showBanner(`Live status error: ${err.message}`, true);
      return null;
    }
  }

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

    if (vf.claim_id) {
      top.appendChild(el("span", "mono card-sub", vf.claim_id));
    }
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
          if (/^https?:\/\//i.test(src.url || "")) {
            const a = el("a", "link mono", src.url);
            a.href = src.url;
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
      if (vf.checker_notes) {
        metaBox.appendChild(el("div", "", `Sourced Checker: ${vf.checker_notes}`));
      }
    } else if (ctype === "COMPUTED") {
      metaBox.appendChild(
        el(
          "div",
          "mono",
          `AST Expression: ${vf.expression || "None recorded"} · Deterministic Check: ${
            vf.deterministic_check_passed === true ? "PASSED" : vf.deterministic_check_passed === false ? "FAILED" : "RECORDED"
          }`
        )
      );
      if (vf.checker_notes) {
        metaBox.appendChild(el("div", "", `Checker Result: ${vf.checker_notes}`));
      }
      metaBox.appendChild(el("div", "", "Verified via deterministic Python AST math evaluator (not an external source)."));
    } else {
      if (vf.checker_notes) {
        metaBox.appendChild(el("div", "", `Reasoned Checker Audit: ${vf.checker_notes}`));
      }
      metaBox.appendChild(
        el("div", "", "No external source citation — verified for logical coherence and peer consistency only.")
      );
    }

    card.appendChild(metaBox);
    return card;
  }

  async function loadResult(jobId) {
    if (!jobId) return;
    try {
      const [r, st] = await Promise.all([
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/result`),
        apiJson(`/api/tasks/${encodeURIComponent(jobId)}/status`),
      ]);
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
        r.verified_findings.forEach((vf) => {
          verList.appendChild(renderVerifiedFindingCard(vf, sourcesById));
        });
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
          if (/^https?:\/\//i.test(src.url || "")) {
            const a = el("a", "link mono", src.url);
            a.href = src.url;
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
    } catch (err) {
      showBanner(`Result error: ${err.message}`, true);
    }
  }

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
      if (rowFailureFlags && rowFailureFlags[rowIdx]) {
        tr.classList.add("row-failure");
      }
      cells.forEach((cell) => {
        const td = document.createElement("td");
        if (cell && cell.nodeType) {
          td.appendChild(cell);
        } else {
          td.textContent = cell == null ? "—" : String(cell);
        }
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

  function isFailureLedgerOutcome(outcome) {
    return String(outcome || "").toUpperCase() !== "SUCCEEDED";
  }

  function populateTraceEventDropdown(events) {
    const sel = document.getElementById("trace-filter-event-type");
    const prev = sel.value || "ALL";
    clearEl(sel);
    sel.appendChild(el("option", "", "All Event Types")).value = "ALL";
    sel.appendChild(el("option", "", "Failures & Recovery Only")).value = "FAILURES_ONLY";
    const distinct = Array.from(new Set((events || []).map((e) => e.event_type).filter(Boolean))).sort();
    distinct.forEach((evType) => {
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

    const matchesQuery = (...parts) =>
      !q || parts.some((p) => String(p || "").toLowerCase().includes(q));

    const allNodes = tr.nodes || [];
    const filteredNodes = allNodes.filter((n) => {
      if (state.traceFailuresOnly && !["FAILED", "CANCELLED"].includes(n.status)) return false;
      if (nodeFilter !== "ALL" && n.status !== nodeFilter) return false;
      return matchesQuery(n.node_id, n.role_title, n.status, n.summary, (n.depends_on || []).join(" "));
    });
    document.getElementById("trace-nodes-count").textContent = `${filteredNodes.length} / ${allNodes.length}`;
    renderSimpleTable(
      document.getElementById("trace-nodes-wrap"),
      ["Node ID", "Role", "Status", "Depends On", "Attempts", "Summary"],
      filteredNodes.map((n) => [
        el("span", "mono col-nowrap", n.node_id),
        el("span", "col-nowrap", n.role_title),
        el("span", statusBadgeClass(n.status), n.status),
        el("span", "mono", (n.depends_on || []).join(", ") || "—"),
        n.attempt_count,
        el("div", "col-wrap", n.summary || "—"),
      ]),
      allNodes.length ? "No DAG task nodes match the active filter/search." : "No DAG task nodes recorded.",
      filteredNodes.map((n) => ["FAILED", "CANCELLED"].includes(n.status))
    );

    const allClaims = tr.claims || [];
    const filteredClaims = allClaims.filter((c) => {
      if (state.traceFailuresOnly && !["UNVERIFIED", "REMOVED"].includes(c.status)) return false;
      if (claimFilter !== "ALL" && c.status !== claimFilter) return false;
      return matchesQuery(
        c.claim_id,
        c.author_agent,
        c.claim_type,
        c.status,
        c.claim_text,
        c.expression,
        (c.source_ids || []).join(" "),
        c.latest_reviewer_notes
      );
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
      if (state.traceFailuresOnly && !["REMOVED", "UNVERIFIED", "NEEDS_REVISION"].includes(r.verdict)) {
        return false;
      }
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
      allRevs.length
        ? "No verification revisions match the active filter/search."
        : "No verification revisions recorded (expected for single-agent baseline).",
      filteredRevs.map((r) => ["REMOVED", "UNVERIFIED", "NEEDS_REVISION"].includes(r.verdict))
    );

    const allMsgs = tr.messages || [];
    const filteredMsgs = allMsgs.filter((m) =>
      matchesQuery(m.sender, m.recipient, m.message_type, m.content)
    );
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
      if ((state.traceFailuresOnly || eventFilter === "FAILURES_ONLY") && !isFailureEventType(e.event_type)) {
        return false;
      }
      if (eventFilter !== "ALL" && eventFilter !== "FAILURES_ONLY" && e.event_type !== eventFilter) {
        return false;
      }
      return matchesQuery(e.event_type, e.message, e.created_at);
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
      if (state.traceFailuresOnly && !isFailureLedgerOutcome(u.outcome)) return false;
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
      filteredLedger.map((u) => isFailureLedgerOutcome(u.outcome))
    );

    const isFiltered =
      Boolean(q) ||
      state.traceFailuresOnly ||
      nodeFilter !== "ALL" ||
      claimFilter !== "ALL" ||
      eventFilter !== "ALL" ||
      ledgerFilter !== "ALL";
    document.getElementById("trace-filter-summary").textContent = isFiltered
      ? "Filters active (client-side view only; backend trace intact)"
      : "Showing all trace records";
  }

  async function loadTrace(jobId) {
    if (!jobId) return;
    try {
      const tr = await apiJson(`/api/tasks/${encodeURIComponent(jobId)}/trace`);
      state.lastTrace = tr;
      document.getElementById("trace-empty-state").classList.add("hidden");
      document.getElementById("trace-content").classList.remove("hidden");
      populateTraceEventDropdown(tr.events || []);
      renderTraceTables();
    } catch (err) {
      showBanner(`Trace error: ${err.message}`, true);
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
    } catch (err) {
      showBanner(`Compare failed: ${err.message}`, true);
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    // Prefill Judge Demo Task cleanly without auto-submitting.
    setPromptValue(DEMO_PROMPT);

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.getElementById("ov-try-demo-btn").addEventListener("click", () => {
      setPromptValue(DEMO_PROMPT);
      document.getElementById("mode-select").value = "multi_agent";
      switchTab("run");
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
      btn.addEventListener("click", () => {
        const p = PRESETS[btn.dataset.preset] || "";
        setPromptValue(p);
      });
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
        switchTab("live");
        startPolling();
      }
    });

    document.getElementById("goto-compare-pair-btn").addEventListener("click", () => {
      switchTab("compare");
    });

    document.getElementById("toggle-poll-btn").addEventListener("click", () => {
      if (state.autoPoll) stopPolling();
      else startPolling();
    });

    document.getElementById("refresh-live-btn").addEventListener("click", () => loadLiveStatus(state.activeJobId));
    document.getElementById("refresh-results-btn").addEventListener("click", () => loadResult(state.activeJobId));
    document.getElementById("refresh-trace-btn").addEventListener("click", () => loadTrace(state.activeJobId));
    document.getElementById("compare-form").addEventListener("submit", handleCompareSubmit);

    // Trace filtering, search & collapsible controls (Improvement C).
    ["trace-search-input", "trace-filter-node-status", "trace-filter-claim-status", "trace-filter-event-type", "trace-filter-ledger-outcome"].forEach((id) => {
      const target = document.getElementById(id);
      const evt = id === "trace-search-input" ? "input" : "change";
      target.addEventListener(evt, renderTraceTables);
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

    void refreshOverview();
  });
})();
