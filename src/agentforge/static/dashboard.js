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

  async function loadResult(jobId) {
    if (!jobId) return;
    try {
      const r = await apiJson(`/api/tasks/${encodeURIComponent(jobId)}/result`);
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

      document.getElementById("res-partial-badge").classList.toggle("hidden", !r.is_partial);
      const fallbackMsg =
        r.status === "FAILED" || r.status === "INTERRUPTED"
          ? `Task ended with status ${r.status}. Inspect Missing Gaps and Execution Trace below.`
          : "Task has not produced a final answer yet.";
      document.getElementById("res-final-answer").textContent = r.final_answer || fallbackMsg;

      const verList = document.getElementById("res-verified-list");
      clearEl(verList);
      if (!(r.verified_findings || []).length) {
        verList.appendChild(el("div", "empty-state", "No verified findings recorded for this task."));
      } else {
        r.verified_findings.forEach((vf) => {
          const card = el("div", "sub-card");
          const top = el("div", "card-header-row");
          top.appendChild(el("span", "badge badge-emerald", `${vf.claim_type} · ${vf.author_agent}`));
          if (vf.expression) top.appendChild(el("code", "badge badge-info", `AST: ${vf.expression}`));
          card.appendChild(top);
          card.appendChild(el("div", "", vf.statement));
          if (vf.source_ids && vf.source_ids.length) {
            card.appendChild(el("div", "card-sub mono mt-sm", `Sources: ${vf.source_ids.join(", ")}`));
          }
          verList.appendChild(card);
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

  function renderSimpleTable(container, headers, rows, emptyMsg) {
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
    rows.forEach((cells) => {
      const tr = document.createElement("tr");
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

  async function loadTrace(jobId) {
    if (!jobId) return;
    try {
      const tr = await apiJson(`/api/tasks/${encodeURIComponent(jobId)}/trace`);
      document.getElementById("trace-empty-state").classList.add("hidden");
      document.getElementById("trace-content").classList.remove("hidden");

      renderSimpleTable(
        document.getElementById("trace-nodes-wrap"),
        ["Node ID", "Role", "Status", "Depends On", "Attempts", "Summary"],
        (tr.nodes || []).map((n) => [
          el("span", "mono", n.node_id),
          n.role_title,
          el("span", statusBadgeClass(n.status), n.status),
          (n.depends_on || []).join(", ") || "—",
          n.attempt_count,
          n.summary || "—",
        ]),
        "No DAG task nodes recorded."
      );

      renderSimpleTable(
        document.getElementById("trace-claims-wrap"),
        ["Claim ID", "Author", "Type", "Status", "Revisions", "Claim Text"],
        (tr.claims || []).map((c) => [
          el("span", "mono", c.claim_id),
          c.author_agent,
          c.claim_type,
          el("span", statusBadgeClass(c.status), c.status),
          c.revision_count,
          c.claim_text,
        ]),
        "No extracted claims recorded."
      );

      renderSimpleTable(
        document.getElementById("trace-revisions-wrap"),
        ["Claim ID", "Attempt", "Verdict", "Deterministic", "Reviewer Notes"],
        (tr.claim_revisions || []).map((r) => [
          el("span", "mono", r.claim_id),
          r.attempt_no,
          el("span", statusBadgeClass(r.verdict), r.verdict),
          r.deterministic_check_passed === null ? "N/A" : String(r.deterministic_check_passed),
          r.reviewer_notes || "—",
        ]),
        "No verification revisions recorded (expected for single-agent baseline)."
      );

      renderSimpleTable(
        document.getElementById("trace-messages-wrap"),
        ["Sender", "Recipient", "Type", "Content"],
        (tr.messages || []).map((m) => [
          m.sender,
          m.recipient,
          el("span", "badge badge-neutral mono", m.message_type),
          m.content,
        ]),
        "No inter-agent messages recorded."
      );

      renderSimpleTable(
        document.getElementById("trace-events-wrap"),
        ["Event", "Message", "Created (UTC)"],
        (tr.events || []).map((e) => [
          el("span", "mono", e.event_type),
          e.message,
          el("span", "mono", e.created_at),
        ]),
        "No job events recorded."
      );

      renderSimpleTable(
        document.getElementById("trace-ledger-wrap"),
        ["Call ID", "Model", "Outcome", "Actual Tok", "Uncertain Tok", "Est. Cost"],
        (tr.usage_ledger || []).map((u) => [
          el("span", "mono", u.call_id),
          u.model,
          el("span", statusBadgeClass(u.outcome), u.outcome),
          u.actual_tokens,
          u.uncertain_tokens,
          `$${Number(u.actual_cost_usd || 0).toFixed(6)}`,
        ]),
        "No provider calls recorded."
      );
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
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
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
        const area = document.getElementById("prompt-input");
        area.value = p;
        document.getElementById("prompt-char-count").textContent = `${p.length} / 8000`;
      });
    });

    document.getElementById("prompt-input").addEventListener("input", (e) => {
      document.getElementById("prompt-char-count").textContent = `${e.target.value.length} / 8000`;
    });

    document.getElementById("submit-task-form").addEventListener("submit", handleFormSubmit);
    document.getElementById("submit-pair-btn").addEventListener("click", handlePairSubmit);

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

    void refreshOverview();
  });
})();
