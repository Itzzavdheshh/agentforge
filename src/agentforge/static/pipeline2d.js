/* Interactive 2D DAG & Lifecycle SVG Renderer (Precision Inspection + Zero-WebGL Fallback) */

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}, text = null) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  }
  if (text !== null && text !== undefined) el.textContent = String(text);
  return el;
}

const STATUS_STYLE = {
  COMPLETED: { fill: "#ecfdf5", stroke: "#059669", text: "#065f46", dot: "#059669" },
  VERIFIED: { fill: "#ecfdf5", stroke: "#059669", text: "#065f46", dot: "#059669" },
  RUNNING: { fill: "#eef2ff", stroke: "#4f46e5", text: "#3730a3", dot: "#4f46e5" },
  PLANNING: { fill: "#eef2ff", stroke: "#4f46e5", text: "#3730a3", dot: "#4f46e5" },
  VERIFYING: { fill: "#eef2ff", stroke: "#4f46e5", text: "#3730a3", dot: "#4f46e5" },
  SYNTHESIZING: { fill: "#eef2ff", stroke: "#4f46e5", text: "#3730a3", dot: "#4f46e5" },
  PENDING: { fill: "#f8fafc", stroke: "#94a3b8", text: "#475569", dot: "#94a3b8" },
  QUEUED: { fill: "#f8fafc", stroke: "#94a3b8", text: "#475569", dot: "#94a3b8" },
  WAITING: { fill: "#f8fafc", stroke: "#94a3b8", text: "#475569", dot: "#94a3b8" },
  PARTIAL: { fill: "#fffbeb", stroke: "#d97706", text: "#92400e", dot: "#d97706" },
  FAILED: { fill: "#fff1f2", stroke: "#e11d48", text: "#9f1239", dot: "#e11d48" },
  INTERRUPTED: { fill: "#fff1f2", stroke: "#e11d48", text: "#9f1239", dot: "#e11d48" },
  CANCELLED: { fill: "#fff1f2", stroke: "#fb7185", text: "#9f1239", dot: "#fb7185" },
};

function styleForStatus(st) {
  return STATUS_STYLE[String(st || "PENDING").toUpperCase()] || STATUS_STYLE.PENDING;
}

export function createPipeline2DRenderer({ host, onSelect, onHover }) {
  let currentModel = null;
  let currentOpts = {};
  let zoom = 1;
  let panX = 0;
  let panY = 0;
  let dragging = false;
  let dragStart = null;
  let animTick = 0;
  let rafId = null;

  const svg = svgEl("svg", {
    viewBox: "0 0 1180 500",
    preserveAspectRatio: "xMidYMid meet",
    role: "img",
    "aria-label": "Interactive 2D AgentForge DAG Pipeline",
  });

  const defs = svgEl("defs");
  const pattern = svgEl("pattern", {
    id: "af-grid-2d",
    width: "24",
    height: "24",
    patternUnits: "userSpaceOnUse",
  });
  pattern.appendChild(
    svgEl("circle", { cx: "2", cy: "2", r: "1", fill: "#cbd5e1", opacity: "0.7" })
  );
  defs.appendChild(pattern);

  const markerArrow = svgEl("marker", {
    id: "af-arrow",
    viewBox: "0 0 10 10",
    refX: "8",
    refY: "5",
    markerWidth: "6",
    markerHeight: "6",
    orient: "auto-start-reverse",
  });
  markerArrow.appendChild(svgEl("path", { d: "M 0 1 L 8 5 L 0 9 z", fill: "#94a3b8" }));
  defs.appendChild(markerArrow);

  const markerActive = svgEl("marker", {
    id: "af-arrow-active",
    viewBox: "0 0 10 10",
    refX: "8",
    refY: "5",
    markerWidth: "6",
    markerHeight: "6",
    orient: "auto-start-reverse",
  });
  markerActive.appendChild(svgEl("path", { d: "M 0 1 L 8 5 L 0 9 z", fill: "#4f46e5" }));
  defs.appendChild(markerActive);

  svg.appendChild(defs);
  svg.appendChild(svgEl("rect", { width: "1180", height: "500", fill: "url(#af-grid-2d)" }));

  const worldGroup = svgEl("g", { id: "af-2d-world" });
  svg.appendChild(worldGroup);

  host.innerHTML = "";
  host.appendChild(svg);

  function applyTransform() {
    worldGroup.setAttribute(
      "transform",
      `translate(${panX.toFixed(1)}, ${panY.toFixed(1)}) scale(${zoom.toFixed(3)})`
    );
  }

  function onWheel(e) {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.1 : 0.9;
    zoom = Math.max(0.55, Math.min(2.4, zoom * factor));
    applyTransform();
  }
  function onPointerDown(e) {
    if (e.target.closest("[data-pick-id]")) return;
    dragging = true;
    dragStart = { x: e.clientX - panX, y: e.clientY - panY };
  }
  function onPointerMove(e) {
    if (!dragging || !dragStart) return;
    panX = e.clientX - dragStart.x;
    panY = e.clientY - dragStart.y;
    applyTransform();
  }
  function onPointerUp() {
    dragging = false;
    dragStart = null;
  }

  svg.addEventListener("wheel", onWheel, { passive: false });
  svg.addEventListener("pointerdown", onPointerDown);
  window.addEventListener("pointermove", onPointerMove);
  window.addEventListener("pointerup", onPointerUp);

  function drawBox(opts) {
    const {
      pickType,
      pickId,
      x,
      y,
      w,
      h,
      title,
      subtitle,
      status,
      selected,
      highlightFail,
      metaBadge,
      hoverData,
    } = opts;
    const st = styleForStatus(status);
    const g = svgEl("g", {
      class: "dag-pickable",
      "data-pick-type": pickType,
      "data-pick-id": pickId,
      tabindex: "0",
      role: "button",
      "aria-label": `${title} (${status})`,
    });

    const strokeW = selected ? 2.8 : highlightFail ? 2.4 : 1.5;
    const strokeCol = selected ? "#4f46e5" : highlightFail ? "#e11d48" : st.stroke;

    g.appendChild(
      svgEl("rect", {
        x,
        y,
        width: w,
        height: h,
        rx: 10,
        fill: st.fill,
        stroke: strokeCol,
        "stroke-width": strokeW,
      })
    );

    g.appendChild(svgEl("circle", { cx: x + 13, cy: y + 16, r: 4.5, fill: st.dot }));
    g.appendChild(
      svgEl(
        "text",
        {
          x: x + 23,
          y: y + 20,
          fill: "#0f172a",
          "font-size": "11.5",
          "font-weight": "700",
          "font-family": "Inter, system-ui, sans-serif",
        },
        title.length > 21 ? `${title.slice(0, 19)}…` : title
      )
    );

    if (subtitle) {
      g.appendChild(
        svgEl(
          "text",
          {
            x: x + 12,
            y: y + 36,
            fill: "#475569",
            "font-size": "9.8",
            "font-family": "ui-monospace, monospace",
          },
          subtitle.length > 26 ? `${subtitle.slice(0, 24)}…` : subtitle
        )
      );
    }

    g.appendChild(
      svgEl(
        "text",
        {
          x: x + 12,
          y: y + h - 10,
          fill: st.text,
          "font-size": "9.5",
          "font-weight": "700",
          "font-family": "ui-monospace, monospace",
        },
        metaBadge ? `${status} · ${metaBadge}` : status
      )
    );

    g.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (onSelect) onSelect(pickType, pickId);
    });
    g.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        if (onSelect) onSelect(pickType, pickId);
      }
    });
    g.addEventListener("mouseenter", (ev) => {
      if (onHover) onHover(hoverData || `${title}: ${status}`, ev.clientX, ev.clientY);
    });
    g.addEventListener("mouseleave", () => {
      if (onHover) onHover(null);
    });

    worldGroup.appendChild(g);
  }

  function drawCurve(x1, y1, x2, y2, color, dashed, animated, pickMeta = null) {
    const dx = Math.max(36, Math.abs(x2 - x1) * 0.45);
    const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
    const path = svgEl("path", {
      d,
      class: pickMeta ? "dag-pickable" : undefined,
      fill: "none",
      stroke: color,
      "stroke-width": pickMeta ? 2.4 : 1.8,
      "stroke-dasharray": dashed ? "6 4" : undefined,
      "marker-end": color === "#4f46e5" ? "url(#af-arrow-active)" : "url(#af-arrow)",
      opacity: pickMeta ? "0.9" : "0.85",
    });
    if (pickMeta) {
      path.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (onSelect) onSelect("message", pickMeta.message_id);
      });
      path.addEventListener("mouseenter", (ev) => {
        if (onHover) {
          onHover(
            `${pickMeta.sender} → ${pickMeta.recipient} (${pickMeta.message_type}): ${pickMeta.content.slice(0, 90)}`,
            ev.clientX,
            ev.clientY
          );
        }
      });
      path.addEventListener("mouseleave", () => {
        if (onHover) onHover(null);
      });
    }
    worldGroup.appendChild(path);

    if (animated && currentModel && !currentModel.isHistorical && !currentOpts.paused && !currentOpts.reducedMotion) {
      const t = (animTick % 100) / 100;
      const dot = svgEl("circle", { r: 4, fill: color === "#94a3b8" ? "#4f46e5" : color });
      // Quadratic/cubic sample via DOM getPointAtLength if attached.
      try {
        const len = path.getTotalLength();
        const pt = path.getPointAtLength(len * t);
        dot.setAttribute("cx", pt.x.toFixed(1));
        dot.setAttribute("cy", pt.y.toFixed(1));
        worldGroup.appendChild(dot);
      } catch {
        // Safe fallback if SVG path length unavailable
      }
    }
  }

  function render() {
    while (worldGroup.firstChild) worldGroup.removeChild(worldGroup.firstChild);
    if (!currentModel) return;

    const m = currentModel;
    const opts = currentOpts || {};
    const showEdges = opts.showEdges !== false;

    // 1. Stage 1: Task Submission
    const subX = 24;
    const subY = 205;
    drawBox({
      pickType: "stage",
      pickId: "submission",
      x: subX,
      y: subY,
      w: 145,
      h: 72,
      title: "1. Submission",
      subtitle: m.jobId.slice(0, 14),
      status: m.stages.submission,
      selected: opts.selectedId === "submission",
      hoverData: `Task ${m.jobId} (${m.mode})`,
    });

    // 2. Stage 2: Lead Agent
    const leadX = 204;
    const leadY = 205;
    drawBox({
      pickType: "stage",
      pickId: "lead",
      x: leadX,
      y: leadY,
      w: 155,
      h: 72,
      title: "2. Lead Planner",
      subtitle: m.planSummary?.complexity || m.mode,
      status: m.stages.planning,
      selected: opts.selectedId === "lead",
      hoverData: m.planSummary?.summary || "Triages complexity & builds DAG",
    });

    if (showEdges) {
      drawCurve(subX + 145, subY + 36, leadX, leadY + 36, "#4f46e5", false, m.stages.planning === "RUNNING");
    }

    // 3. Stage 3: Specialist DAG Nodes (filtered truthfully)
    const nodes = m.nodes.filter((n) => {
      if (!opts.showCompleted && n.status === "COMPLETED") return false;
      if (opts.statusFilter && opts.statusFilter !== "ALL" && n.status !== opts.statusFilter) return false;
      if (opts.agentFilter && opts.agentFilter !== "ALL" && n.node_id !== opts.agentFilter) return false;
      return true;
    });

    const nodePositions = new Map();
    const maxDepth = Math.max(0, ...nodes.map((n) => n.depth || 0));
    const dagStartX = 402;
    const dagColSpan = maxDepth > 0 ? Math.min(185, 310 / Math.max(1, maxDepth)) : 185;

    const byDepth = new Map();
    nodes.forEach((n) => {
      const d = n.depth || 0;
      if (!byDepth.has(d)) byDepth.set(d, []);
      byDepth.get(d).push(n);
    });

    byDepth.forEach((colNodes, depth) => {
      const totalH = colNodes.length * 76 + Math.max(0, colNodes.length - 1) * 16;
      const startY = Math.max(36, 240 - totalH / 2);
      colNodes.forEach((n, idx) => {
        const nx = dagStartX + depth * dagColSpan;
        const ny = startY + idx * 92;
        nodePositions.set(n.node_id, { x: nx, y: ny, w: 162, h: 74, node: n });
      });
    });

    // Draw edges before boxes
    if (showEdges) {
      nodes.forEach((n) => {
        const pos = nodePositions.get(n.node_id);
        if (!pos) return;
        const deps = (n.depends_on || []).filter((d) => nodePositions.has(d));
        if (!deps.length) {
          drawCurve(
            leadX + 155,
            leadY + 36,
            pos.x,
            pos.y + pos.h / 2,
            n.status === "RUNNING" ? "#4f46e5" : "#94a3b8",
            false,
            n.status === "RUNNING"
          );
        } else {
          deps.forEach((depId) => {
            const depPos = nodePositions.get(depId);
            const activeFlow = depPos.node.status === "COMPLETED" && n.status === "RUNNING";
            drawCurve(
              depPos.x + depPos.w,
              depPos.y + depPos.h / 2,
              pos.x,
              pos.y + pos.h / 2,
              activeFlow ? "#4f46e5" : depPos.node.status === "FAILED" ? "#e11d48" : "#94a3b8",
              depPos.node.status === "FAILED",
              activeFlow
            );
          });
        }
      });
    }

    // Draw Specialist boxes (or Single Agent baseline node if zero nodes)
    if (nodes.length === 0) {
      const cx = dagStartX + 18;
      const cy = 205;
      drawBox({
        pickType: "stage",
        pickId: "specialists",
        x: cx,
        y: cy,
        w: 170,
        h: 74,
        title: m.mode === "single_agent" ? "Single-Agent Run" : "3. Specialists",
        subtitle: m.mode === "single_agent" ? "No sub-agents / unverified" : "Awaiting DAG nodes",
        status: m.stages.executing,
        selected: opts.selectedId === "specialists",
      });
      nodePositions.set("__stage__", { x: cx, y: cy, w: 170, h: 74 });
    } else {
      nodes.forEach((n) => {
        const pos = nodePositions.get(n.node_id);
        const failHi = Boolean(opts.highlightFailures) && ["FAILED", "CANCELLED"].includes(n.status);
        drawBox({
          pickType: "node",
          pickId: n.node_id,
          x: pos.x,
          y: pos.y,
          w: pos.w,
          h: pos.h,
          title: n.role_title || n.node_id,
          subtitle: `${n.node_id}${n.duration_seconds != null ? ` · ${n.duration_seconds}s` : ""}`,
          status: n.status,
          metaBadge: n.tokens_used != null ? `${n.tokens_used} tok` : null,
          selected: opts.selectedId === n.node_id,
          highlightFail: failHi,
          hoverData: `${n.role_title} (${n.status}) — ${n.summary || n.objective || "Click to inspect"}`,
        });
      });
    }

    // Inter-agent message arcs (only real messages!)
    if (showEdges && m.messages.length > 0) {
      m.messages.slice(0, 12).forEach((msg) => {
        const sPos = nodePositions.get(msg.senderNodeId);
        const rPos = nodePositions.get(msg.recipientNodeId);
        if (sPos && rPos && sPos !== rPos) {
          drawCurve(
            sPos.x + sPos.w / 2,
            sPos.y,
            rPos.x + rPos.w / 2,
            rPos.y,
            "#0d9488",
            true,
            !m.isHistorical,
            msg
          );
        }
      });
    }

    // 5. Stage 5: 3-Way Verification (SOURCED, COMPUTED, REASONED)
    const verX = 772;
    const pillars = [
      { id: "ver_sourced", label: "SOURCED", type: "SOURCED", y: 105 },
      { id: "ver_computed", label: "COMPUTED", type: "COMPUTED", y: 205 },
      { id: "ver_reasoned", label: "REASONED", type: "REASONED", y: 305 },
    ];
    pillars.forEach((p) => {
      const cnt = m.claimCountsByType[p.type] || { verified: 0, total: 0, rejected: 0 };
      const pStatus =
        cnt.rejected > 0 && cnt.verified === 0
          ? "FAILED"
          : cnt.verified > 0
          ? "VERIFIED"
          : m.stages.verifying;
      drawBox({
        pickType: "stage",
        pickId: "verification",
        x: verX,
        y: p.y,
        w: 162,
        h: 66,
        title: p.label,
        subtitle: `${cnt.verified} verified / ${cnt.total} total`,
        status: pStatus,
        selected: opts.selectedId === "verification",
        highlightFail: Boolean(opts.highlightFailures) && cnt.rejected > 0,
        hoverData: `${p.label}: ${cnt.verified} verified, ${cnt.rejected} unverified/removed`,
      });
      if (showEdges) {
        const sinkNodes = Array.from(nodePositions.values()).slice(-3);
        sinkNodes.forEach((sp) => {
          drawCurve(sp.x + sp.w, sp.y + sp.h / 2, verX, p.y + 33, "#94a3b8", false, m.stages.verifying === "RUNNING");
        });
      }
    });

    // 6. Stage 6: Revision Return Path (visible when revisions occurred!)
    if (m.hasRevisions) {
      const revY = 415;
      drawBox({
        pickType: "stage",
        pickId: "revision",
        x: 560,
        y: revY,
        w: 185,
        h: 62,
        title: "6. Revision Loop",
        subtitle: `${m.revisions.length} audit revision(s)`,
        status: m.revisionHasRejection ? "PARTIAL" : "COMPLETED",
        selected: opts.selectedId === "revision",
        hoverData: "Bounded verification revision loop (max 2 revisions)",
      });
      if (showEdges) {
        drawCurve(verX + 81, 371, 745, revY + 31, "#d97706", true, !m.isHistorical);
        drawCurve(560, revY + 31, dagStartX + 80, 320, "#d97706", true, !m.isHistorical);
      }
    }

    // 7. Stage 7: Final Synthesis
    const synX = 980;
    const synY = 205;
    drawBox({
      pickType: "stage",
      pickId: "synthesis",
      x: synX,
      y: synY,
      w: 166,
      h: 74,
      title: "7. Final Synthesis",
      subtitle: `${m.verifiedCount} verified · ${m.gapCount} gaps`,
      status: m.stages.synthesis,
      selected: opts.selectedId === "synthesis",
      highlightFail: Boolean(opts.highlightFailures) && ["FAILED", "INTERRUPTED", "PARTIAL"].includes(m.stages.synthesis),
      hoverData: `Synthesis status: ${m.stages.synthesis}`,
    });
    if (showEdges) {
      pillars.forEach((p) => {
        drawCurve(verX + 162, p.y + 33, synX, synY + 37, m.stages.synthesis === "COMPLETED" ? "#059669" : "#94a3b8", false, m.stages.synthesis === "SYNTHESIZING");
      });
    }
  }

  let lastFrame = 0;
  function loop(now) {
    if (
      now - lastFrame >= 65 &&
      currentModel &&
      !currentModel.isHistorical &&
      !currentOpts.paused &&
      !currentOpts.reducedMotion &&
      !document.hidden
    ) {
      lastFrame = now;
      animTick = (animTick + 4) % 100000;
      render();
    }
    rafId = window.requestAnimationFrame(loop);
  }
  rafId = window.requestAnimationFrame(loop);

  return {
    type: "2d",
    setState(model, opts = {}) {
      currentModel = model;
      currentOpts = opts;
      render();
    },
    zoomIn() {
      zoom = Math.min(2.4, zoom * 1.15);
      applyTransform();
    },
    zoomOut() {
      zoom = Math.max(0.55, zoom / 1.15);
      applyTransform();
    },
    resetView() {
      zoom = 1;
      panX = 0;
      panY = 0;
      applyTransform();
    },
    fitScreen() {
      zoom = 0.96;
      panX = 16;
      panY = 10;
      applyTransform();
    },
    focusNode(id) {
      // Gently reset/center if user focuses a node
      if (id) {
        zoom = Math.max(1.0, zoom);
        applyTransform();
      }
    },
    destroy() {
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      svg.removeEventListener("wheel", onWheel);
      svg.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
      host.innerHTML = "";
    },
  };
}
