(() => {
  "use strict";

  const STORAGE_KEY = "agentforge_recent_jobs_v1";
  const PRESETS = {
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

  const state = {
    activeJobId: "",
    trackedIds: loadTrackedIds(),
    recentSummaries: [],
    pollTimer: null,
    autoPoll: false,
    lastPair: null,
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

  function clearEl(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function statusBadgeClass(status) {
    const up = String(status || "").toUpperCase();
    if (["COMPLETED", "VERIFIED", "SUCCEEDED", "OK", "READY"].includes(up)) return "badge badge-emerald";
    if (["PARTIAL", "UNVERIFIED", "NEEDS_REVISION", "DEGRADED", "PENDING"].includes(up)) return "badge badge-warn";
    if (["FAILED", "INTERRUPTED", "REMOVED", "UNAVAILABLE", "CANCELLED"].includes(up)) return "badge badge-rose";
    return "badge badge-info";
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
        tr.appendChild(el("td", "mono", t.job_id));
        tr.appendChild(el("td", "mono", t.mode));
        const stTd = document.createElement("td");
        stTd.appendChild(el("span", statusBadgeClass(t.status), t.status));
        tr.appendChild(stTd);
        tr.appendChild(el("td", "", t.prompt_preview || ""));
        tr.appendChild(el("td", "mono", `${t.verified_findings_count} / ${t.unverified_claims_count}`));
        tr.appendChild(el("td", "mono", String(t.total_tokens)));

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
        const bCmp = el("button", "btn btn-ghost btn-sm", t.mode === "single_agent" ? "→ Compare SA" : "→ Compare MA");
        bCmp.type = "button";
        bCmp.addEventListener("click", () => {
          const targetId = t.mode === "single_agent" ? "cmp-sa-input" : "cmp-ma-input";
          document.getElementById(targetId).value = t.job_id;
          switchTab("compare");
        });
        actRow.appendChild(bLive);
        actRow.appendChild(bRes);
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
    btn.disabled = true;
    showBanner("", false);
    try {
      const receipt = await submitSingleTask(null);
      renderReceiptCard([receipt]);
      setActiveJob(receipt.job_id, { fetchDetails: false });
      await refreshOverview();
      showBanner(`Task ${receipt.job_id} queued successfully.`, false);
    } catch (err) {
      showBanner(`Submission failed: ${err.message}`, true);
    } finally {
      btn.disabled = false;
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


})();
