/* Interactive Three.js 3D Multi-Agent DAG & Lifecycle Orchestration Scene */

let _threePromise = null;
function loadThree() {
  if (!_threePromise) {
    _threePromise = import("/dashboard/assets/vendor/three.module.min.js");
  }
  return _threePromise;
}

const COLORS = {
  bg: 0xf8fafc,
  floor: 0xf1f5f9,
  gridMajor: 0xcbd5e1,
  gridMinor: 0xe2e8f0,
  cardBase: 0xffffff,
  queued: 0x94a3b8,
  running: 0x4f46e5,
  completed: 0x059669,
  partial: 0xd97706,
  failed: 0xe11d48,
  comms: 0x0d9488,
  sourced: 0x0284c7,
  computed: 0x7c3aed,
  reasoned: 0x0d9488,
  selected: 0x4338ca,
};

function colorForStatus(status) {
  const up = String(status || "PENDING").toUpperCase();
  if (["COMPLETED", "VERIFIED"].includes(up)) return COLORS.completed;
  if (["RUNNING", "PLANNING", "VERIFYING", "SYNTHESIZING"].includes(up)) return COLORS.running;
  if (["PARTIAL", "NEEDS_REVISION"].includes(up)) return COLORS.partial;
  if (["FAILED", "INTERRUPTED", "CANCELLED", "REMOVED"].includes(up)) return COLORS.failed;
  return COLORS.queued;
}

function makeSpriteLabel(THREE, title, subtitle, statusColorHex) {
  const canvas = document.createElement("canvas");
  canvas.width = 320;
  canvas.height = 96;
  const ctx = canvas.getContext("2d");

  ctx.fillStyle = "rgba(255, 255, 255, 0.94)";
  ctx.strokeStyle = `#${statusColorHex.toString(16).padStart(6, "0")}`;
  ctx.lineWidth = 4;

  // Rounded rect
  const r = 16;
  ctx.beginPath();
  ctx.moveTo(r, 4);
  ctx.lineTo(316 - r, 4);
  ctx.quadraticCurveTo(316, 4, 316, 4 + r);
  ctx.lineTo(316, 92 - r);
  ctx.quadraticCurveTo(316, 92, 316 - r, 92);
  ctx.lineTo(r, 92);
  ctx.quadraticCurveTo(4, 92, 4, 92 - r);
  ctx.lineTo(4, 4 + r);
  ctx.quadraticCurveTo(4, 4, r, 4);
  ctx.closePath();
  ctx.fill();
  ctx.stroke();

  // Status dot
  ctx.fillStyle = ctx.strokeStyle;
  ctx.beginPath();
  ctx.arc(24, 32, 7, 0, Math.PI * 2);
  ctx.fill();

  // Title
  ctx.fillStyle = "#0f172a";
  ctx.font = "bold 20px Inter, system-ui, sans-serif";
  const safeTitle = title.length > 22 ? `${title.slice(0, 20)}…` : title;
  ctx.fillText(safeTitle, 40, 39);

  // Subtitle
  if (subtitle) {
    ctx.fillStyle = "#475569";
    ctx.font = "600 15px ui-monospace, monospace";
    const safeSub = subtitle.length > 30 ? `${subtitle.slice(0, 28)}…` : subtitle;
    ctx.fillText(safeSub, 20, 72);
  }

  const texture = new THREE.CanvasTexture(canvas);
  texture.needsUpdate = true;
  const mat = new THREE.SpriteMaterial({ map: texture, transparent: true, depthTest: false });
  const sprite = new THREE.Sprite(mat);
  sprite.scale.set(2.9, 0.87, 1);
  return sprite;
}

export async function createPipeline3DRenderer({ host, onSelect, onHover }) {
  const THREE = await loadThree();

  const width = Math.max(320, host.clientWidth || 720);
  const height = Math.max(320, host.clientHeight || 480);

  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "high-performance" });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(width, height);
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;

  host.innerHTML = "";
  host.appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(COLORS.bg);
  scene.fog = new THREE.Fog(COLORS.bg, 28, 56);

  const camera = new THREE.PerspectiveCamera(42, width / height, 0.1, 100);
  const camState = {
    radius: 21.5,
    theta: 0.14,
    phi: 1.02,
    targetX: 0,
    targetY: 0.3,
    targetZ: 0,
    goalRadius: 21.5,
    goalTheta: 0.14,
    goalPhi: 1.02,
    goalTargetX: 0,
    goalTargetZ: 0,
  };

  function syncCameraImmediate() {
    const sinPhi = Math.sin(camState.phi);
    camera.position.set(
      camState.targetX + camState.radius * sinPhi * Math.sin(camState.theta),
      camState.targetY + camState.radius * Math.cos(camState.phi),
      camState.targetZ + camState.radius * sinPhi * Math.cos(camState.theta)
    );
    camera.lookAt(camState.targetX, camState.targetY, camState.targetZ);
  }
  syncCameraImmediate();

  // Soft Light Architectural Studio Lighting
  const hemi = new THREE.HemisphereLight(0xffffff, 0xe2e8f0, 1.15);
  scene.add(hemi);

  const dirLight = new THREE.DirectionalLight(0xffffff, 1.05);
  dirLight.position.set(9, 18, 12);
  dirLight.castShadow = true;
  dirLight.shadow.mapSize.set(1024, 1024);
  dirLight.shadow.camera.near = 2;
  dirLight.shadow.camera.far = 45;
  dirLight.shadow.camera.left = -16;
  dirLight.shadow.camera.right = 16;
  dirLight.shadow.camera.top = 12;
  dirLight.shadow.camera.bottom = -12;
  scene.add(dirLight);

  // Matte light floor + grid
  const floorGeo = new THREE.PlaneGeometry(46, 28);
  const floorMat = new THREE.MeshStandardMaterial({
    color: COLORS.floor,
    roughness: 0.95,
    metalness: 0.0,
  });
  const floor = new THREE.Mesh(floorGeo, floorMat);
  floor.rotation.x = -Math.PI / 2;
  floor.position.y = -0.85;
  floor.receiveShadow = true;
  scene.add(floor);

  const grid = new THREE.GridHelper(38, 38, COLORS.gridMajor, COLORS.gridMinor);
  grid.position.y = -0.84;
  scene.add(grid);

  const dynamicGroup = new THREE.Group();
  scene.add(dynamicGroup);

  let currentModel = null;
  let currentOpts = {};
  const pickTargets = [];
  const animatedRings = [];
  const animatedPackets = [];
  const nodeWorldPos = new Map();
  let needsStaticRender = true;
  let destroyed = false;
  let rafId = null;

  function disposeGroup(group) {
    while (group.children.length > 0) {
      const obj = group.children.pop();
      obj.traverse((child) => {
        if (child.geometry) child.geometry.dispose();
        if (child.material) {
          const mats = Array.isArray(child.material) ? child.material : [child.material];
          mats.forEach((m) => {
            if (m.map) m.map.dispose();
            m.dispose();
          });
        }
      });
    }
    pickTargets.length = 0;
    animatedRings.length = 0;
    animatedPackets.length = 0;
    nodeWorldPos.clear();
  }

  function addPipe(p1, p2, colorHex, liftY, dashed, animated, pickMeta = null) {
    const mid = new THREE.Vector3((p1.x + p2.x) / 2, Math.max(p1.y, p2.y) + liftY, (p1.z + p2.z) / 2);
    const curve = new THREE.CatmullRomCurve3([p1, mid, p2]);
    const tubeGeo = new THREE.TubeGeometry(curve, 24, pickMeta ? 0.065 : 0.052, 8, false);
    const tubeMat = new THREE.MeshStandardMaterial({
      color: colorHex,
      roughness: 0.35,
      metalness: 0.1,
      transparent: dashed,
      opacity: dashed ? 0.78 : 0.92,
    });
    const mesh = new THREE.Mesh(tubeGeo, tubeMat);
    if (pickMeta) {
      mesh.userData = {
        pickType: "message",
        pickId: pickMeta.message_id,
        hoverText: `${pickMeta.sender} → ${pickMeta.recipient} (${pickMeta.message_type}): ${pickMeta.content.slice(0, 90)}`,
      };
      pickTargets.push(mesh);
    }
    dynamicGroup.add(mesh);

    if (animated && currentModel && !currentModel.isHistorical && !currentOpts.paused && !currentOpts.reducedMotion) {
      const sphereGeo = new THREE.SphereGeometry(0.14, 14, 14);
      const sphereMat = new THREE.MeshBasicMaterial({
        color: colorHex === COLORS.queued ? COLORS.running : colorHex,
      });
      const sphere = new THREE.Mesh(sphereGeo, sphereMat);
      dynamicGroup.add(sphere);
      animatedPackets.push({
        mesh: sphere,
        curve,
        speed: 0.32 + (animatedPackets.length % 3) * 0.08,
        offset: (animatedPackets.length * 0.27) % 1,
      });
    }
  }

  function addNodeUnit({
    x,
    y = 0,
    z,
    radius = 0.72,
    height = 0.9,
    shape = "cylinder",
    colorHex,
    title,
    subtitle,
    status,
    pickType,
    pickId,
    hoverText,
    selected,
    isActive,
    failHighlight,
  }) {
    const unit = new THREE.Group();
    unit.position.set(x, y, z);

    // Pedestal base
    const baseGeo = new THREE.CylinderGeometry(radius * 1.15, radius * 1.25, 0.24, shape === "hex" ? 6 : 24);
    const baseMat = new THREE.MeshStandardMaterial({
      color: COLORS.cardBase,
      roughness: 0.45,
      metalness: 0.05,
    });
    const base = new THREE.Mesh(baseGeo, baseMat);
    base.position.y = -0.72;
    base.castShadow = true;
    base.receiveShadow = true;
    unit.add(base);

    // Core 3D node geometry
    let coreGeo;
    if (shape === "oct") coreGeo = new THREE.OctahedronGeometry(radius * 0.75, 0);
    else if (shape === "pillar") coreGeo = new THREE.BoxGeometry(radius * 1.35, height * 1.2, radius * 1.35);
    else if (shape === "hex") coreGeo = new THREE.CylinderGeometry(radius * 0.85, radius * 0.95, height, 6);
    else coreGeo = new THREE.CylinderGeometry(radius * 0.78, radius * 0.88, height, 24);

    const effectiveColor = colorHex || colorForStatus(status);
    const coreMat = new THREE.MeshStandardMaterial({
      color: effectiveColor,
      roughness: 0.32,
      metalness: 0.12,
      emissive: selected || isActive ? effectiveColor : 0x000000,
      emissiveIntensity: selected ? 0.25 : isActive ? 0.16 : 0.0,
    });
    const core = new THREE.Mesh(coreGeo, coreMat);
    core.position.y = -0.15;
    core.castShadow = true;
    core.receiveShadow = true;
    core.userData = { pickType, pickId, hoverText };
    pickTargets.push(core);
    unit.add(core);

    // Selection or Active / Fail indicator ring
    if (selected || isActive || failHighlight) {
      const ringGeo = new THREE.TorusGeometry(radius * 1.12, 0.055, 10, 32);
      const ringMat = new THREE.MeshBasicMaterial({
        color: failHighlight ? COLORS.failed : selected ? COLORS.selected : effectiveColor,
      });
      const ring = new THREE.Mesh(ringGeo, ringMat);
      ring.rotation.x = Math.PI / 2;
      ring.position.y = -0.52;
      unit.add(ring);
      if (isActive && !currentModel.isHistorical) {
        animatedRings.push(ring);
      }
    }

    const label = makeSpriteLabel(THREE, title, subtitle, effectiveColor);
    label.position.set(0, height + 0.65, 0);
    unit.add(label);

    dynamicGroup.add(unit);
    return new THREE.Vector3(x, y - 0.1, z);
  }

  function rebuildScene() {
    disposeGroup(dynamicGroup);
    if (!currentModel) return;

    const m = currentModel;
    const opts = currentOpts || {};
    const showEdges = opts.showEdges !== false;

    // Stage 1: Submission
    const subPos = addNodeUnit({
      x: -10.5,
      z: 0,
      shape: "pillar",
      radius: 0.62,
      height: 0.7,
      title: "1. Submission",
      subtitle: m.jobId.slice(0, 12),
      status: m.stages.submission,
      pickType: "stage",
      pickId: "submission",
      hoverText: `Stage 1: Task Submission (${m.jobId})`,
      selected: opts.selectedId === "submission",
      isActive: m.stages.submission === "RUNNING",
    });
    nodeWorldPos.set("submission", subPos);

    // Stage 2: Lead Planner
    const leadPos = addNodeUnit({
      x: -6.8,
      z: 0,
      shape: "hex",
      radius: 0.84,
      height: 1.05,
      title: "2. Lead Agent",
      subtitle: m.planSummary?.complexity || m.mode,
      status: m.stages.planning,
      pickType: "stage",
      pickId: "lead",
      hoverText: m.planSummary?.summary || "Lead orchestrator & DAG planner",
      selected: opts.selectedId === "lead",
      isActive: m.stages.planning === "RUNNING",
    });
    nodeWorldPos.set("lead", leadPos);

    if (showEdges) {
      addPipe(subPos, leadPos, colorForStatus(m.stages.planning), 0.3, false, m.stages.planning === "RUNNING");
    }

    // Stage 3: Dynamic Specialist DAG
    const visibleNodes = m.nodes.filter((n) => {
      if (!opts.showCompleted && n.status === "COMPLETED") return false;
      if (opts.statusFilter && opts.statusFilter !== "ALL" && n.status !== opts.statusFilter) return false;
      if (opts.agentFilter && opts.agentFilter !== "ALL" && n.node_id !== opts.agentFilter) return false;
      return true;
    });

    const specialistPositions = new Map();
    const maxDepth = Math.max(0, ...visibleNodes.map((n) => n.depth || 0));
    const dagSpanX = maxDepth > 0 ? Math.min(2.8, 5.6 / maxDepth) : 0;
    const dagCenterX = -0.8;

    const byDepth = new Map();
    visibleNodes.forEach((n) => {
      const d = n.depth || 0;
      if (!byDepth.has(d)) byDepth.set(d, []);
      byDepth.get(d).push(n);
    });

    if (visibleNodes.length === 0) {
      const sPos = addNodeUnit({
        x: dagCenterX,
        z: 0,
        radius: 0.78,
        height: 0.85,
        title: m.mode === "single_agent" ? "Single-Agent" : "3. Specialists",
        subtitle: m.mode === "single_agent" ? "Baseline path" : "Awaiting DAG nodes",
        status: m.stages.executing,
        pickType: "stage",
        pickId: "specialists",
        hoverText: m.mode === "single_agent" ? "Single-agent direct execution" : "Specialist execution stage",
        selected: opts.selectedId === "specialists",
        isActive: m.stages.executing === "RUNNING",
      });
      specialistPositions.set("__stage__", sPos);
      if (showEdges) {
        addPipe(leadPos, sPos, colorForStatus(m.stages.executing), 0.35, false, m.stages.executing === "RUNNING");
      }
    } else {
      byDepth.forEach((col, depth) => {
        const nx = dagCenterX - (maxDepth * dagSpanX) / 2 + depth * dagSpanX;
        const zSpacing = col.length > 3 ? 2.5 : 3.2;
        const startZ = -((col.length - 1) * zSpacing) / 2;
        col.forEach((n, idx) => {
          const nz = startZ + idx * zSpacing;
          const pos = addNodeUnit({
            x: nx,
            z: nz,
            radius: 0.7,
            height: 0.9,
            title: n.role_title || n.node_id,
            subtitle: `${n.node_id} · ${n.status}`,
            status: n.status,
            pickType: "node",
            pickId: n.node_id,
            hoverText: `${n.role_title} (${n.status}) — ${n.summary || n.objective || "Click to inspect"}`,
            selected: opts.selectedId === n.node_id,
            isActive: n.status === "RUNNING",
            failHighlight: Boolean(opts.highlightFailures) && ["FAILED", "CANCELLED"].includes(n.status),
          });
          specialistPositions.set(n.node_id, pos);
          nodeWorldPos.set(n.node_id, pos);
        });
      });

      if (showEdges) {
        visibleNodes.forEach((n) => {
          const pTarget = specialistPositions.get(n.node_id);
          if (!pTarget) return;
          const deps = (n.depends_on || []).filter((d) => specialistPositions.has(d));
          if (!deps.length) {
            addPipe(
              leadPos,
              pTarget,
              n.status === "RUNNING" ? COLORS.running : colorForStatus(n.status),
              0.35,
              false,
              n.status === "RUNNING"
            );
          } else {
            deps.forEach((d) => {
              const pSrc = specialistPositions.get(d);
              const flow = n.status === "RUNNING";
              addPipe(
                pSrc,
                pTarget,
                flow ? COLORS.running : colorForStatus(n.status),
                0.3,
                n.status === "CANCELLED",
                flow
              );
            });
          }
        });
      }
    }

    // Stage 4: Real Peer Messages
    if (showEdges && m.messages.length > 0) {
      m.messages.slice(0, 12).forEach((msg, idx) => {
        const sPos = specialistPositions.get(msg.senderNodeId);
        const rPos = specialistPositions.get(msg.recipientNodeId);
        if (sPos && rPos && sPos !== rPos) {
          addPipe(sPos, rPos, COLORS.comms, 1.15 + (idx % 3) * 0.25, true, true, msg);
        }
      });
    }

    // Stage 5: Three-Way Verification Pillars
    const verDefs = [
      { id: "verification", key: "SOURCED", label: "SOURCED", color: COLORS.sourced, z: -2.8 },
      { id: "verification", key: "COMPUTED", label: "COMPUTED", color: COLORS.computed, z: 0 },
      { id: "verification", key: "REASONED", label: "REASONED", color: COLORS.reasoned, z: 2.8 },
    ];
    const verX = 5.4;
    const verPositions = [];
    const sinkNodes = Array.from(specialistPositions.values()).slice(-3);

    verDefs.forEach((vd) => {
      const cnt = m.claimCountsByType[vd.key] || { verified: 0, total: 0, rejected: 0 };
      const pPos = addNodeUnit({
        x: verX,
        z: vd.z,
        shape: "pillar",
        radius: 0.62,
        height: 1.05,
        colorHex: cnt.rejected > 0 && cnt.verified === 0 ? COLORS.failed : vd.color,
        title: `5. ${vd.label}`,
        subtitle: `${cnt.verified} verified / ${cnt.total} total`,
        status: m.stages.verifying,
        pickType: "stage",
        pickId: "verification",
        hoverText: `${vd.label} Verification: ${cnt.verified} verified, ${cnt.rejected} unresolved/removed`,
        selected: opts.selectedId === "verification",
        isActive: m.stages.verifying === "RUNNING",
        failHighlight: Boolean(opts.highlightFailures) && cnt.rejected > 0,
      });
      verPositions.push(pPos);
      if (showEdges) {
        sinkNodes.forEach((sp) => {
          addPipe(sp, pPos, COLORS.queued, 0.35, false, m.stages.verifying === "RUNNING");
        });
      }
    });
    nodeWorldPos.set("verification", verPositions[1]);

    // Stage 6: Revision Return Loop (only when claim revisions actually occurred)
    if (m.hasRevisions) {
      const revPos = addNodeUnit({
        x: 2.3,
        y: 2.2,
        z: 3.8,
        shape: "oct",
        radius: 0.56,
        height: 0.8,
        colorHex: COLORS.partial,
        title: "6. Revision Loop",
        subtitle: `${m.revisions.length} revision round(s)`,
        status: m.revisionHasRejection ? "PARTIAL" : "COMPLETED",
        pickType: "stage",
        pickId: "revision",
        hoverText: `Bounded claim revisions (${m.revisions.length} audit events)`,
        selected: opts.selectedId === "revision",
        isActive: m.stages.verifying === "RUNNING",
      });
      nodeWorldPos.set("revision", revPos);
      if (showEdges) {
        addPipe(verPositions[1], revPos, COLORS.partial, 0.7, true, !m.isHistorical);
        addPipe(revPos, leadPos, COLORS.partial, 1.1, true, !m.isHistorical);
      }
    }

    // Stage 7: Final Synthesis Core
    const synPos = addNodeUnit({
      x: 9.6,
      z: 0,
      shape: "oct",
      radius: 0.92,
      height: 1.1,
      title: "7. Synthesis",
      subtitle: `${m.verifiedCount} verified · ${m.gapCount} gaps`,
      status: m.stages.synthesis,
      pickType: "stage",
      pickId: "synthesis",
      hoverText: `Final Synthesis (${m.stages.synthesis}): ${m.verifiedCount} verified findings`,
      selected: opts.selectedId === "synthesis",
      isActive: m.stages.synthesis === "SYNTHESIZING",
      failHighlight: Boolean(opts.highlightFailures) && ["FAILED", "INTERRUPTED", "PARTIAL"].includes(m.stages.synthesis),
    });
    nodeWorldPos.set("synthesis", synPos);
    if (showEdges) {
      verPositions.forEach((vp) => {
        addPipe(
          vp,
          synPos,
          m.stages.synthesis === "COMPLETED" ? COLORS.completed : colorForStatus(m.stages.synthesis),
          0.35,
          false,
          m.stages.synthesis === "SYNTHESIZING"
        );
      });
    }

    // Optional Follow-Latest gentle target update
    if (opts.followLatest && m.activeFocusId && nodeWorldPos.has(m.activeFocusId)) {
      const fp = nodeWorldPos.get(m.activeFocusId);
      camState.goalTargetX = fp.x * 0.55;
      camState.goalTargetZ = fp.z * 0.55;
    }

    needsStaticRender = true;
  }

  // Interactive Pointer & Raycast Controls
  const raycaster = new THREE.Raycaster();
  const pointer = new THREE.Vector2();
  let dragMode = null;
  let lastPointer = null;
  let movedDist = 0;

  function updatePointer(ev) {
    const rect = renderer.domElement.getBoundingClientRect();
    pointer.x = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
    pointer.y = -((ev.clientY - rect.top) / rect.height) * 2 + 1;
  }

  function pickAt(ev) {
    updatePointer(ev);
    raycaster.setFromCamera(pointer, camera);
    const hits = raycaster.intersectObjects(pickTargets, false);
    return hits.length > 0 ? hits[0].object : null;
  }

  function onPointerDown(ev) {
    lastPointer = { x: ev.clientX, y: ev.clientY };
    movedDist = 0;
    dragMode = ev.button === 2 || ev.shiftKey ? "pan" : "rotate";
  }

  function onPointerMove(ev) {
    if (dragMode && lastPointer) {
      const dx = ev.clientX - lastPointer.x;
      const dy = ev.clientY - lastPointer.y;
      movedDist += Math.hypot(dx, dy);
      lastPointer = { x: ev.clientX, y: ev.clientY };
      if (dragMode === "rotate") {
        camState.goalTheta -= dx * 0.0075;
        camState.goalPhi = Math.max(0.32, Math.min(1.42, camState.goalPhi - dy * 0.0065));
      } else {
        camState.goalTargetX = Math.max(-12, Math.min(12, camState.goalTargetX - dx * 0.025));
        camState.goalTargetZ = Math.max(-8, Math.min(8, camState.goalTargetZ - dy * 0.025));
      }
      needsStaticRender = true;
      return;
    }

    const hit = pickAt(ev);
    renderer.domElement.style.cursor = hit ? "pointer" : "grab";
    if (onHover) {
      onHover(hit ? hit.userData.hoverText : null, ev.clientX, ev.clientY);
    }
  }

  function onPointerUp(ev) {
    if (dragMode && movedDist < 5) {
      const hit = pickAt(ev);
      if (hit && onSelect) {
        onSelect(hit.userData.pickType, hit.userData.pickId);
      }
    }
    dragMode = null;
    lastPointer = null;
  }

  function onWheel(ev) {
    ev.preventDefault();
    camState.goalRadius = Math.max(9, Math.min(34, camState.goalRadius + ev.deltaY * 0.014));
    needsStaticRender = true;
  }

  function onContextMenu(ev) {
    ev.preventDefault();
  }

  renderer.domElement.addEventListener("pointerdown", onPointerDown);
  renderer.domElement.addEventListener("pointermove", onPointerMove);
  window.addEventListener("pointerup", onPointerUp);
  renderer.domElement.addEventListener("wheel", onWheel, { passive: false });
  renderer.domElement.addEventListener("contextmenu", onContextMenu);

  const resizeObserver = new ResizeObserver(() => {
    if (destroyed) return;
    const w = Math.max(320, host.clientWidth || 720);
    const h = Math.max(320, host.clientHeight || 480);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setSize(w, h);
    needsStaticRender = true;
  });
  resizeObserver.observe(host);

  let prevTime = performance.now();
  function animate(now) {
    if (destroyed) return;
    rafId = window.requestAnimationFrame(animate);

    if (document.hidden) return;
    const dt = Math.min(0.08, (now - prevTime) / 1000);
    prevTime = now;

    // Camera damping
    const camDiff =
      Math.abs(camState.radius - camState.goalRadius) +
      Math.abs(camState.theta - camState.goalTheta) +
      Math.abs(camState.phi - camState.goalPhi) +
      Math.abs(camState.targetX - camState.goalTargetX) +
      Math.abs(camState.targetZ - camState.goalTargetZ);

    if (camDiff > 0.002) {
      const alpha = Math.min(1, dt * 8);
      camState.radius += (camState.goalRadius - camState.radius) * alpha;
      camState.theta += (camState.goalTheta - camState.theta) * alpha;
      camState.phi += (camState.goalPhi - camState.phi) * alpha;
      camState.targetX += (camState.goalTargetX - camState.targetX) * alpha;
      camState.targetZ += (camState.goalTargetZ - camState.targetZ) * alpha;
      syncCameraImmediate();
      needsStaticRender = true;
    }

    const shouldAnimate =
      currentModel && !currentModel.isHistorical && !currentOpts.paused && !currentOpts.reducedMotion;

    if (shouldAnimate && (animatedRings.length > 0 || animatedPackets.length > 0)) {
      animatedRings.forEach((ring) => {
        ring.rotation.z += dt * 1.9;
      });
      animatedPackets.forEach((pkt) => {
        const u = ((now * 0.00035 * pkt.speed) + pkt.offset) % 1;
        pkt.curve.getPointAt(u, pkt.mesh.position);
      });
      needsStaticRender = true;
    }

    if (needsStaticRender) {
      renderer.render(scene, camera);
      needsStaticRender = false;
    }
  }
  rafId = window.requestAnimationFrame(animate);

  return {
    type: "3d",
    setState(model, opts = {}) {
      currentModel = model;
      currentOpts = opts;
      rebuildScene();
    },
    zoomIn() {
      camState.goalRadius = Math.max(9, camState.goalRadius - 2.6);
      needsStaticRender = true;
    },
    zoomOut() {
      camState.goalRadius = Math.min(34, camState.goalRadius + 2.6);
      needsStaticRender = true;
    },
    resetView() {
      camState.goalRadius = 21.5;
      camState.goalTheta = 0.14;
      camState.goalPhi = 1.02;
      camState.goalTargetX = 0;
      camState.goalTargetZ = 0;
      needsStaticRender = true;
    },
    fitScreen() {
      camState.goalRadius = 23.8;
      camState.goalTheta = 0.06;
      camState.goalPhi = 1.05;
      camState.goalTargetX = 0;
      camState.goalTargetZ = 0;
      needsStaticRender = true;
    },
    focusNode(id) {
      if (id && nodeWorldPos.has(id)) {
        const p = nodeWorldPos.get(id);
        camState.goalTargetX = p.x * 0.65;
        camState.goalTargetZ = p.z * 0.65;
        camState.goalRadius = 16.5;
        needsStaticRender = true;
      }
    },
    destroy() {
      destroyed = true;
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      resizeObserver.disconnect();
      renderer.domElement.removeEventListener("pointerdown", onPointerDown);
      renderer.domElement.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
      renderer.domElement.removeEventListener("wheel", onWheel);
      renderer.domElement.removeEventListener("contextmenu", onContextMenu);
      disposeGroup(dynamicGroup);
      floorGeo.dispose();
      floorMat.dispose();
      renderer.dispose();
      host.innerHTML = "";
    },
  };
}
