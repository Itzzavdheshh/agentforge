/* Zero-Dependency Light-Theme Interactive SVG Analytics Charts */

const SVG_NS = "http://www.w3.org/2000/svg";

function sEl(tag, attrs = {}, text = null) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  }
  if (text !== null && text !== undefined) el.textContent = String(text);
  return el;
}

function emptyChart(container, message) {
  container.innerHTML = "";
  const div = document.createElement("div");
  div.className = "empty-state";
  div.textContent = message;
  container.appendChild(div);
}

function attachHover(el, text, onTooltip) {
  el.classList.add("chart-bar-hover");
  el.addEventListener("mouseenter", (ev) => {
    if (onTooltip) onTooltip(text, ev.clientX, ev.clientY);
  });
  el.addEventListener("mousemove", (ev) => {
    if (onTooltip) onTooltip(text, ev.clientX, ev.clientY);
  });
  el.addEventListener("mouseleave", () => {
    if (onTooltip) onTooltip(null);
  });
}

export function renderDurationChart(container, trace, onTooltip) {
  const nodes = (trace && trace.nodes) || [];
  if (!nodes.length) {
    emptyChart(
      container,
      trace && trace.mode === "single_agent"
        ? `Single-agent baseline (${trace.timings?.elapsed_seconds ?? "—"}s total; no specialist sub-nodes).`
        : "Load a multi-agent task with specialist DAG nodes to view parallel execution timings."
    );
    return;
  }

  const parsed = nodes.map((n) => {
    const startMs = Date.parse(n.started_at || n.created_at || "") || 0;
    const endMs = n.completed_at ? Date.parse(n.completed_at) : startMs;
    const dur = n.duration_seconds != null ? Number(n.duration_seconds) : Math.max(0, (endMs - startMs) / 1000);
    return { node: n, startMs, endMs: Math.max(startMs, endMs), dur };
  });

  const minStart = Math.min(...parsed.map((p) => p.startMs));
  const maxEnd = Math.max(minStart + 1000, ...parsed.map((p) => p.endMs));
  const totalSpanSec = Math.max(1, (maxEnd - minStart) / 1000);

  const rowH = 34;
  const topPad = 24;
  const leftPad = 148;
  const rightPad = 28;
  const width = 540;
  const plotW = width - leftPad - rightPad;
  const height = Math.max(210, topPad + parsed.length * rowH + 34);

  const svg = sEl("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "chart-svg",
    role: "img",
    "aria-label": "Specialist parallel execution timeline chart",
  });

  // Grid ticks
  for (let i = 0; i <= 4; i++) {
    const gx = leftPad + (plotW * i) / 4;
    svg.appendChild(sEl("line", { x1: gx, y1: topPad - 6, x2: gx, y2: height - 26, class: "chart-grid-line" }));
    svg.appendChild(
      sEl("text", { x: gx, y: height - 10, "text-anchor": "middle", class: "chart-axis-text" }, `${((totalSpanSec * i) / 4).toFixed(1)}s`)
    );
  }

  const colorMap = {
    COMPLETED: "#059669",
    RUNNING: "#4f46e5",
    FAILED: "#e11d48",
    CANCELLED: "#fb7185",
    PENDING: "#94a3b8",
  };

  parsed.forEach((p, idx) => {
    const y = topPad + idx * rowH;
    const relStart = Math.max(0, (p.startMs - minStart) / 1000);
    const barX = leftPad + (relStart / totalSpanSec) * plotW;
    const barW = p.node.completed_at
      ? Math.max(8, (p.dur / totalSpanSec) * plotW)
      : Math.max(12, plotW * 0.08);
    const fill = colorMap[p.node.status] || "#94a3b8";

    const label = `${p.node.node_id} (${p.node.role_title})`;
    svg.appendChild(
      sEl(
        "text",
        { x: leftPad - 8, y: y + 16, "text-anchor": "end", class: "chart-label-text" },
        label.length > 20 ? `${label.slice(0, 18)}…` : label
      )
    );

    svg.appendChild(sEl("rect", { x: leftPad, y: y + 4, width: plotW, height: 18, rx: 4, fill: "#f1f5f9" }));
    const bar = sEl("rect", {
      x: Math.min(leftPad + plotW - 8, barX),
      y: y + 4,
      width: Math.min(plotW, barW),
      height: 18,
      rx: 4,
      fill,
    });
    attachHover(
      bar,
      `${p.node.role_title} [${p.node.status}]: ${p.node.duration_seconds != null ? `${p.node.duration_seconds}s` : "In progress / Unavailable"}`,
      onTooltip
    );
    svg.appendChild(bar);
  });

  container.innerHTML = "";
  container.appendChild(svg);
}

export function renderEvidenceChart(container, trace, result, onTooltip) {
  const claims = (trace && trace.claims) || [];
  if (!claims.length && !(result && (result.verified_findings || []).length)) {
    emptyChart(container, "No claims recorded yet for this job.");
    return;
  }

  const types = ["SOURCED", "COMPUTED", "REASONED"];
  const counts = {
    SOURCED: { VERIFIED: 0, UNVERIFIED: 0, REMOVED: 0 },
    COMPUTED: { VERIFIED: 0, UNVERIFIED: 0, REMOVED: 0 },
    REASONED: { VERIFIED: 0, UNVERIFIED: 0, REMOVED: 0 },
  };

  if (claims.length) {
    claims.forEach((c) => {
      const t = types.includes(c.claim_type) ? c.claim_type : "REASONED";
      const st = c.status === "VERIFIED" ? "VERIFIED" : c.status === "REMOVED" ? "REMOVED" : "UNVERIFIED";
      counts[t][st] += 1;
    });
  } else if (result && result.verified_findings) {
    result.verified_findings.forEach((f) => {
      const t = types.includes(f.claim_type) ? f.claim_type : "REASONED";
      counts[t].VERIFIED += 1;
    });
  }

  const maxVal = Math.max(
    1,
    ...types.map((t) => counts[t].VERIFIED + counts[t].UNVERIFIED + counts[t].REMOVED)
  );

  const width = 540;
  const height = 225;
  const leftPad = 48;
  const bottomPad = 44;
  const topPad = 24;
  const plotW = width - leftPad - 24;
  const plotH = height - topPad - bottomPad;

  const svg = sEl("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "chart-svg",
    role: "img",
    "aria-label": "Evidence classification vs verification chart",
  });

  for (let i = 0; i <= 4; i++) {
    const gy = topPad + (plotH * i) / 4;
    const val = Math.round(maxVal * (1 - i / 4));
    svg.appendChild(sEl("line", { x1: leftPad, y1: gy, x2: width - 20, y2: gy, class: "chart-grid-line" }));
    svg.appendChild(sEl("text", { x: leftPad - 8, y: gy + 4, "text-anchor": "end", class: "chart-axis-text" }, val));
  }

  const seriesColors = { VERIFIED: "#059669", UNVERIFIED: "#d97706", REMOVED: "#e11d48" };
  const colW = plotW / 3;

  types.forEach((t, idx) => {
    const cx = leftPad + idx * colW + colW * 0.25;
    const bw = colW * 0.5;
    let curY = topPad + plotH;

    ["VERIFIED", "UNVERIFIED", "REMOVED"].forEach((st) => {
      const v = counts[t][st];
      if (!v) return;
      const segH = Math.max(4, (v / maxVal) * plotH);
      curY -= segH;
      const rect = sEl("rect", {
        x: cx,
        y: curY,
        width: bw,
        height: segH,
        rx: 3,
        fill: seriesColors[st],
      });
      attachHover(rect, `${t} · ${st}: ${v} claim(s)`, onTooltip);
      svg.appendChild(rect);
    });

    svg.appendChild(
      sEl("text", { x: cx + bw / 2, y: height - 22, "text-anchor": "middle", class: "chart-label-text" }, t)
    );
  });

  // Legend
  [
    ["Verified", "#059669", 70],
    ["Unverified", "#d97706", 170],
    ["Removed", "#e11d48", 278],
  ].forEach(([lbl, col, lx]) => {
    svg.appendChild(sEl("rect", { x: lx, y: 6, width: 10, height: 10, rx: 2, fill: col }));
    svg.appendChild(sEl("text", { x: lx + 14, y: 15, class: "chart-axis-text" }, lbl));
  });

  container.innerHTML = "";
  container.appendChild(svg);
}

export function renderTokenCostChart(container, trace, overview, onTooltip) {
  const ledger = (trace && trace.usage_ledger) || [];
  const nodes = (trace && trace.nodes) || [];
  if (!ledger.length && !nodes.length) {
    emptyChart(container, "Load a task with provider calls to inspect token and estimated cost breakdown.");
    return;
  }

  const nameByDbId = {};
  nodes.forEach((n) => {
    if (n.db_node_id) nameByDbId[n.db_node_id] = n.role_title || n.node_id;
  });

  const grouped = new Map();
  ledger.forEach((row) => {
    const label = row.task_id ? nameByDbId[row.task_id] || row.task_id.slice(-14) : "Lead / Verify / Synth";
    const prev = grouped.get(label) || { tokens: 0, cost: 0, calls: 0 };
    prev.tokens += Number(row.actual_tokens || 0) + Number(row.uncertain_tokens || 0);
    prev.cost += Number(row.actual_cost_usd || 0) + Number(row.uncertain_cost_usd || 0);
    prev.calls += 1;
    grouped.set(label, prev);
  });

  const entries = Array.from(grouped.entries()).slice(0, 7);
  if (!entries.length) {
    emptyChart(container, "Zero provider token rows recorded.");
    return;
  }

  const maxTok = Math.max(1, ...entries.map(([, v]) => v.tokens));
  const width = 540;
  const rowH = 34;
  const leftPad = 152;
  const rightPad = 92;
  const plotW = width - leftPad - rightPad;
  const height = Math.max(210, 26 + entries.length * rowH + 24);

  const svg = sEl("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "chart-svg",
    role: "img",
    "aria-label": "Token and estimated cost attribution chart",
  });

  entries.forEach(([label, val], idx) => {
    const y = 20 + idx * rowH;
    const w = Math.max(6, (val.tokens / maxTok) * plotW);

    svg.appendChild(
      sEl(
        "text",
        { x: leftPad - 8, y: y + 16, "text-anchor": "end", class: "chart-label-text" },
        label.length > 20 ? `${label.slice(0, 18)}…` : label
      )
    );
    svg.appendChild(sEl("rect", { x: leftPad, y: y + 4, width: plotW, height: 18, rx: 4, fill: "#f1f5f9" }));
    const bar = sEl("rect", { x: leftPad, y: y + 4, width: w, height: 18, rx: 4, fill: "#4f46e5" });
    attachHover(
      bar,
      `${label}: ${val.tokens.toLocaleString()} tokens across ${val.calls} call(s) (Est. $${val.cost.toFixed(6)})`,
      onTooltip
    );
    svg.appendChild(bar);
    svg.appendChild(
      sEl(
        "text",
        { x: leftPad + plotW + 6, y: y + 16, class: "chart-axis-text" },
        `${val.tokens.toLocaleString()} tok`
      )
    );
  });

  if (overview && overview.budget) {
    const used = overview.budget.rolling_24h_tokens_used_or_reserved || 0;
    const cap = overview.budget.rolling_24h_tokens_limit || 500000;
    svg.appendChild(
      sEl(
        "text",
        { x: 10, y: height - 8, class: "chart-axis-text" },
        `Global 24h budget usage: ${used.toLocaleString()} / ${cap.toLocaleString()} tokens`
      )
    );
  }

  container.innerHTML = "";
  container.appendChild(svg);
}

export function renderComparisonChart(container, comparison, summaries, onTooltip) {
  if (comparison && comparison.multi_agent && comparison.single_agent) {
    const m = comparison.multi_agent;
    const s = comparison.single_agent;
    const metrics = [
      { label: "Verified Claims", ma: m.verified_findings_count, sa: s.verified_findings_count },
      { label: "Unverified Claims", ma: m.unverified_claims_count, sa: s.unverified_claims_count },
      { label: "Latency (s)", ma: Number(m.elapsed_seconds || 0), sa: Number(s.elapsed_seconds || 0) },
      { label: "Tokens (×1k)", ma: +(m.total_tokens / 1000).toFixed(2), sa: +(s.total_tokens / 1000).toFixed(2) },
    ];

    const width = 540;
    const height = 225;
    const leftPad = 128;
    const plotW = width - leftPad - 36;
    const rowH = 42;

    const svg = sEl("svg", {
      viewBox: `0 0 ${width} ${height}`,
      class: "chart-svg",
      role: "img",
      "aria-label": "Multi-agent vs single-agent comparison chart",
    });

    [
      ["Multi-Agent Team", "#4f46e5", leftPad],
      ["Single-Agent Baseline", "#0d9488", leftPad + 145],
    ].forEach(([lbl, col, lx]) => {
      svg.appendChild(sEl("rect", { x: lx, y: 6, width: 10, height: 10, rx: 2, fill: col }));
      svg.appendChild(sEl("text", { x: lx + 14, y: 15, class: "chart-axis-text" }, lbl));
    });

    metrics.forEach((row, idx) => {
      const y = 30 + idx * rowH;
      const maxPair = Math.max(1, row.ma, row.sa);
      svg.appendChild(
        sEl("text", { x: leftPad - 8, y: y + 18, "text-anchor": "end", class: "chart-label-text" }, row.label)
      );
      const maBar = sEl("rect", {
        x: leftPad,
        y,
        width: Math.max(4, (row.ma / maxPair) * plotW),
        height: 12,
        rx: 3,
        fill: "#4f46e5",
      });
      attachHover(maBar, `Multi-Agent ${row.label}: ${row.ma}`, onTooltip);
      const saBar = sEl("rect", {
        x: leftPad,
        y: y + 15,
        width: Math.max(4, (row.sa / maxPair) * plotW),
        height: 12,
        rx: 3,
        fill: "#0d9488",
      });
      attachHover(saBar, `Single-Agent ${row.label}: ${row.sa}`, onTooltip);
      svg.appendChild(maBar);
      svg.appendChild(saBar);
    });

    container.innerHTML = "";
    container.appendChild(svg);
    return;
  }

  // Fallback to session outcome distribution if no active pair compared yet
  const tasks = summaries || [];
  if (!tasks.length) {
    emptyChart(container, "Run a Paired Comparison or select two jobs below to plot Multi-Agent vs. Baseline metrics.");
    return;
  }

  const buckets = { COMPLETED: 0, PARTIAL: 0, FAILED: 0, OTHER: 0 };
  tasks.forEach((t) => {
    if (t.status === "COMPLETED") buckets.COMPLETED += 1;
    else if (t.status === "PARTIAL") buckets.PARTIAL += 1;
    else if (t.status === "FAILED" || t.status === "INTERRUPTED") buckets.FAILED += 1;
    else buckets.OTHER += 1;
  });

  const width = 540;
  const height = 210;
  const leftPad = 110;
  const plotW = width - leftPad - 40;
  const total = Math.max(1, tasks.length);

  const svg = sEl("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart-svg", role: "img" });
  [
    ["Completed", buckets.COMPLETED, "#059669"],
    ["Partial", buckets.PARTIAL, "#d97706"],
    ["Failed/Int.", buckets.FAILED, "#e11d48"],
    ["Active/Queued", buckets.OTHER, "#4f46e5"],
  ].forEach(([lbl, val, col], idx) => {
    const y = 24 + idx * 40;
    svg.appendChild(sEl("text", { x: leftPad - 8, y: y + 16, "text-anchor": "end", class: "chart-label-text" }, lbl));
    svg.appendChild(sEl("rect", { x: leftPad, y: y + 4, width: plotW, height: 18, rx: 4, fill: "#f1f5f9" }));
    const bar = sEl("rect", {
      x: leftPad,
      y: y + 4,
      width: val > 0 ? Math.max(8, (val / total) * plotW) : 0,
      height: 18,
      rx: 4,
      fill: col,
    });
    attachHover(bar, `${lbl}: ${val} session task(s)`, onTooltip);
    svg.appendChild(bar);
    svg.appendChild(sEl("text", { x: leftPad + plotW + 8, y: y + 17, class: "chart-axis-text" }, val));
  });

  container.innerHTML = "";
  container.appendChild(svg);
}
