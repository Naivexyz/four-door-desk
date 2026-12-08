(() => {
  const STORAGE_KEY = "gbt.desk.tileLayout.v5";
  const OLD_KEYS = ["gbt.desk.tileLayout.v1", "gbt.desk.tileLayout.v2", "gbt.desk.tileLayout.v3", "gbt.desk.tileLayout.v4"];
  const GRID = 16;
  const TILE_IDS = ["recoCard", "radarCard", "signalCard", "tradeCard"];
  const MIN = {
    recoCard: [240, 180],
    radarCard: [220, 240],
    aiCard: [480, 280],
    signalCard: [400, 160],
    tradeCard: [280, 160],
  };
  const HANDLES = ["n", "s", "e", "w", "ne", "nw", "se", "sw"];

  const $ = (id) => document.getElementById(id);
  const workspace = () => $("deskWorkspace");
  const chartCard = () => $("chartCard");

  let defaults = null;
  let current = null;
  let zTop = 6;
  let session = null;
  let saveTimer = 0;

  function snap(n) {
    return Math.round(n / GRID) * GRID;
  }

  function clone(map) {
    const out = {};
    Object.keys(map || {}).forEach((id) => {
      const r = map[id];
      if (r) out[id] = { x: r.x, y: r.y, w: r.w, h: r.h };
    });
    return out;
  }

  function sameLayout(a, b) {
    if (!a || !b) return false;
    return TILE_IDS.every((id) => {
      const p = a[id], q = b[id];
      if (!p || !q) return false;
      return p.x === q.x && p.y === q.y && p.w === q.w && p.h === q.h;
    });
  }

  function loadStore() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      const data = JSON.parse(raw);
      if (!data || data.v !== 3 || !data.tiles) return null;
      const tiles = {};
      TILE_IDS.forEach((id) => {
        const r = data.tiles[id];
        if (r && Number.isFinite(r.x) && Number.isFinite(r.y) && Number.isFinite(r.w) && Number.isFinite(r.h)) {
          tiles[id] = { x: r.x, y: r.y, w: r.w, h: r.h };
        }
      });
      if (TILE_IDS.some((id) => !tiles[id])) return null;
      return { tiles, wsW: Number(data.wsW) || 0 };
    } catch (err) {
      return null;
    }
  }

  function saveStore() {
    if (!current) return;
    try {
      const ws = workspace();
      localStorage.setItem(STORAGE_KEY, JSON.stringify({
        v: 3,
        wsW: ws ? ws.clientWidth : 0,
        tiles: current,
      }));
    } catch (err) { /* ignore quota / private mode */ }
    markRestoreBtn();
  }

  function saveSoon() {
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(saveStore, 80);
  }

  function markRestoreBtn() {
    const btn = $("btnResetLayout");
    if (!btn) return;
    const isDefault = !current || !defaults || sameLayout(current, defaults);
    btn.classList.toggle("is-default", isDefault);
  }

  function wsBox() {
    const el = workspace();
    if (!el) return { x: 0, y: 0, w: 0, h: 0 };
    const r = el.getBoundingClientRect();
    return { x: r.left, y: r.top, w: el.clientWidth, h: r.height };
  }

  function chartBox() {
    const el = chartCard();
    const ws = workspace();
    if (!el || !ws) return null;
    const a = el.getBoundingClientRect();
    const b = ws.getBoundingClientRect();
    return { x: a.left - b.left, y: a.top - b.top, w: a.width, h: a.height };
  }

  function overlapArea(a, b, pad) {
    const p = pad || 0;
    const x = Math.max(0, Math.min(a.x + a.w, b.x + b.w - p) - Math.max(a.x, b.x + p));
    const y = Math.max(0, Math.min(a.y + a.h, b.y + b.h - p) - Math.max(a.y, b.y + p));
    return x * y;
  }

  function intersects(a, b, pad) {
    return overlapArea(a, b, pad) > 24;
  }

  function minSize(id) {
    return MIN[id] || [200, 140];
  }

  function recoMaxHeight() {
    const chart = chartCard();
    const vh = Math.round((window.innerHeight || 800) - 120);
    // 右侧整列已让给四道门机会（成交流水移到主图下方），可延伸到主图下方的成交流水底部。
    let cap = Math.max(760, Math.round(vh * 1.2));
    if (chart && chart.offsetHeight > 200) {
      cap = Math.max(cap, chart.offsetHeight + 16 + 420);
    }
    return cap;
  }

  function clampRect(id, rect, opts) {
    const ws = workspace();
    const width = ws ? ws.clientWidth : rect.w;
    const [minW, minH] = minSize(id);
    let x = rect.x, y = rect.y, w = rect.w, h = rect.h;
    w = Math.max(minW, w);
    h = Math.max(minH, h);
    if (id === "recoCard") h = Math.min(h, recoMaxHeight());
    if (w > width) w = width;
    x = Math.min(Math.max(0, x), Math.max(0, width - w));
    y = Math.max(0, y);
    const out = { x, y, w, h };
    if (!opts || opts.avoidChart !== false) shiftFromChart(out);
    return out;
  }

  function shiftFromChart(rect) {
    const chart = chartBox();
    if (!chart) return rect;
    const area = overlapArea(rect, chart, 8);
    if (area <= 80) return rect;
    const ws = workspace();
    const width = ws ? ws.clientWidth : rect.x + rect.w;
    const gap = GRID;
    const candidates = [
      { x: chart.x + chart.w + gap, y: rect.y, w: rect.w, h: rect.h },
      { x: rect.x, y: chart.y + chart.h + gap, w: rect.w, h: rect.h },
      { x: chart.x - rect.w - gap, y: rect.y, w: rect.w, h: rect.h },
    ];
    let best = null, bestCost = Infinity;
    candidates.forEach((c) => {
      if (c.x < 0) c.x = 0;
      if (c.x + c.w > width) c.x = Math.max(0, width - c.w);
      if (c.y < 0) c.y = 0;
      const ov = overlapArea(c, chart, 8);
      if (ov > 80) return;
      const cost = Math.abs(c.x - rect.x) + Math.abs(c.y - rect.y);
      if (cost < bestCost) { bestCost = cost; best = c; }
    });
    if (best) {
      rect.x = snap(best.x); rect.y = snap(best.y); rect.w = snap(best.w); rect.h = snap(best.h);
    }
    return rect;
  }

  function measureDefaults() {
    const ws = workspace();
    if (!ws) return null;
    const box = ws.getBoundingClientRect();
    const map = {};
    TILE_IDS.forEach((id) => {
      const el = $(id);
      if (!el) return;
      const r = el.getBoundingClientRect();
      let h = Math.max(minSize(id)[1], Math.round(r.height));
      if (id === "recoCard") {
        const cap = recoMaxHeight();
        // 内容尚未到达时量到的是最小高度，默认直接用封顶高度，避免卡片过扁
        if (h <= minSize(id)[1] + 40) h = cap;
        else h = Math.min(h, cap);
      }
      map[id] = {
        x: Math.max(0, Math.round(r.left - box.left)),
        y: Math.max(0, Math.round(r.top - box.top)),
        w: Math.max(minSize(id)[0], Math.round(r.width)),
        h: h,
      };
    });
    if (map.recoCard && map.tradeCard && Math.abs(map.tradeCard.x - map.recoCard.x) < 48) {
      const need = map.recoCard.y + map.recoCard.h + 16;
      if (map.tradeCard.y < need) map.tradeCard.y = need;
    }
    return TILE_IDS.every((id) => map[id]) ? map : null;
  }

  function computeDefaultLayout() {
    const ws = workspace();
    const chartEl = chartCard();
    if (!ws || !chartEl) return null;
    const box = ws.getBoundingClientRect();
    const chart = chartEl.getBoundingClientRect();
    const W = Math.max(640, ws.clientWidth);
    const gap = GRID;
    const side = 300;
    const chartX = Math.max(0, Math.round(chart.left - box.left));
    const chartY = Math.max(0, Math.round(chart.top - box.top));
    const chartW = Math.max(320, Math.round(chart.width));
    const chartH = Math.max(280, Math.ceil(chart.height), Math.ceil(chartEl.offsetHeight || 0));
    let recoX = snap(chartX + chartW + gap);
    let recoW = W - recoX;
    if (recoW < MIN.recoCard[0]) {
      recoX = snap(Math.max(0, W - side));
      recoW = W - recoX;
    }
    recoW = Math.max(MIN.recoCard[0], recoW);
    if (recoX + recoW > W) recoX = Math.max(0, W - recoW);
    const cap = recoMaxHeight();
    const tradeMin = MIN.tradeCard[1];
    const recoY = chartY;
    // 右侧栏与主图同高：上观望、下流水，雷达隐藏不占位。
    let recoH = Math.round((chartH - gap) * 0.62);
    recoH = Math.max(MIN.recoCard[1], Math.min(cap, recoH, Math.max(MIN.recoCard[1], chartH - tradeMin - gap)));
    const tradeY = recoY + recoH + gap;
    const tradeH = Math.max(tradeMin, chartH - recoH - gap);
    const fullW = W;
    const sigH = 240;
    // 2026-12-08 19:04/19:06：AI 策略盒移入 LOGO 菜单；成交流水移到主图（含「趋势通道内交易信号」）下方左侧，
    // 右侧整列让给四道门机会。
    const tradeBelowH = 260;
    const chartColW = Math.max(MIN.tradeCard[0], recoX - gap);
    const below = chartY + chartH + gap + tradeBelowH + gap;
    const map = {
      recoCard: { x: recoX, y: recoY, w: recoW, h: Math.max(MIN.recoCard[1], chartH + gap + tradeBelowH) },
      radarCard: { x: recoX, y: tradeY, w: recoW, h: tradeH },
      signalCard: { x: 0, y: below, w: fullW, h: sigH },
      tradeCard: { x: chartX, y: chartY + chartH + gap, w: chartColW, h: tradeBelowH },
    };
    TILE_IDS.forEach((id) => { map[id] = clampRect(id, map[id], { avoidChart: true }); });
    stackBelow(map);
    return map;
  }

  function placeTradeAndReco(map) {
    const chart = chartBox();
    const ws = workspace();
    if (!chart || !ws || !map) return map;
    const W = ws.clientWidth;
    const gap = GRID;
    const rightX = Math.round(chart.x + chart.w + gap);
    if (map.tradeCard) {
      const h = Math.max(MIN.tradeCard[1], Math.round(map.tradeCard.h || 0) >= MIN.tradeCard[1] ? Math.round(map.tradeCard.h) : 260);
      map.tradeCard = { x: Math.round(chart.x), y: Math.round(chart.y + chart.h + gap), w: Math.max(MIN.tradeCard[0], Math.round(chart.w)), h: Math.min(h, 420) };
    }
    if (map.recoCard && rightX < W - MIN.recoCard[0] + 40) {
      const bottom = map.tradeCard ? map.tradeCard.y + map.tradeCard.h : chart.y + chart.h;
      map.recoCard.x = rightX;
      map.recoCard.y = Math.round(chart.y);
      map.recoCard.w = Math.max(MIN.recoCard[0], W - rightX);
      map.recoCard.h = Math.max(MIN.recoCard[1], Math.round(bottom - chart.y));
    }
    return map;
  }

  function stackBelow(map) {
    if (!map) return map;
    // 成交流水固定在主图（含趋势通道内交易信号）正下方、左侧列；右侧整列给四道门机会。
    placeTradeAndReco(map);
    const chart = chartBox();
    const bottoms = [];
    if (chart) bottoms.push(chart.y + chart.h);
    if (map.recoCard) bottoms.push(map.recoCard.y + map.recoCard.h);
    if (map.tradeCard) bottoms.push(map.tradeCard.y + map.tradeCard.h);
    let y = (bottoms.length ? Math.max.apply(null, bottoms) : 0) + GRID;
    ["signalCard"].forEach((id) => {
      if (!map[id]) return;
      if (map[id].y < y) map[id].y = y;
      y = map[id].y + map[id].h + GRID;
    });
    return map;
  }

  function layoutBroken(map) {
    if (!map || TILE_IDS.some((id) => !map[id])) return true;
    const chart = chartBox();
    const ws = workspace();
    const W = ws ? ws.clientWidth : 0;
    const ids = TILE_IDS.filter((id) => map[id]);
    for (let i = 0; i < ids.length; i += 1) {
      const r = map[ids[i]];
      const [minW, minH] = minSize(ids[i]);
      if (r.w < minW - 8 || r.h < minH - 8) return true;
      if (r.x < -16 || r.y < -16) return true;
      if (W && r.x + r.w > W + 40) return true;
      if (chart && overlapArea(r, chart, 8) > 80) return true;
    }
    for (let i = 0; i < ids.length; i += 1) {
      for (let j = i + 1; j < ids.length; j += 1) {
        if (overlapArea(map[ids[i]], map[ids[j]], 4) > 40) return true;
      }
    }
    return false;
  }

  function dropOldLayouts() {
    OLD_KEYS.forEach((k) => { try { localStorage.removeItem(k); } catch (err) { /* ignore */ } });
  }

  function settleLayout() {
    if (!current) return;
    const next = clone(current);
    stackBelow(next);
    if (layoutBroken(next)) {
      const fresh = computeDefaultLayout();
      if (fresh && !layoutBroken(fresh)) {
        defaults = fresh;
        applyPositions(fresh);
        return;
      }
    }
    if (!sameLayout(next, current)) {
      applyPositions(next);
    }
  }

  function applyPositions(map) {
    const ws = workspace();
    if (!ws || !map) return;
    ws.classList.add("is-tiled");
    TILE_IDS.forEach((id) => {
      const el = $(id);
      const r = map[id];
      if (!el || !r) return;
      el.style.left = r.x + "px";
      el.style.top = r.y + "px";
      el.style.width = r.w + "px";
      el.style.height = r.h + "px";
    });
    fitWorkspaceHeight(map);
    current = clone(map);
    markRestoreBtn();
  }

  function clearInline() {
    const ws = workspace();
    if (ws) {
      ws.classList.remove("is-tiled", "is-grid");
      ws.style.minHeight = "";
    }
    TILE_IDS.forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.style.left = "";
      el.style.top = "";
      el.style.width = "";
      el.style.height = "";
      el.style.zIndex = "";
      el.classList.remove("is-dragging", "is-resizing", "is-front", "is-overlap");
    });
  }

  function fitWorkspaceHeight(map) {
    const ws = workspace();
    const chart = chartCard();
    if (!ws) return;
    let bottom = chart ? chart.offsetHeight : 0;
    Object.keys(map || {}).forEach((id) => {
      const r = map[id];
      if (r) bottom = Math.max(bottom, r.y + r.h);
    });
    ws.style.minHeight = Math.ceil(bottom + 8) + "px";
  }

  function bringToFront(el) {
    zTop += 1;
    el.style.zIndex = String(zTop);
    TILE_IDS.forEach((id) => {
      const node = $(id);
      if (node) node.classList.toggle("is-front", node === el);
    });
  }

  function reflowRadar() {
    const canvas = $("signalRadar");
    const card = $("radarCard");
    if (!canvas || !card) return;
    const head = card.querySelector(".radar-head");
    const legend = card.querySelector(".radar-legend");
    const style = getComputedStyle(card);
    const padX = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
    const padY = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
    const availW = Math.max(80, card.clientWidth - padX);
    const usedY = (head ? head.offsetHeight : 0) + (legend ? legend.offsetHeight : 0) + padY + 8;
    const availH = Math.max(80, card.clientHeight - usedY);
    const size = Math.max(120, Math.floor(Math.min(availW, availH)));
    if (canvas.width !== size || canvas.height !== size) {
      canvas.width = size;
      canvas.height = size;
    }
    canvas.style.width = size + "px";
    canvas.style.height = size + "px";
    canvas.style.maxWidth = "none";
  }

  function reflowWidgets() {
    reflowRadar();
  }

  function adaptToWidth(map, oldW, newW) {
    if (!map || !oldW || !newW || oldW === newW) return map;
    const next = clone(map);
    TILE_IDS.forEach((id) => {
      const r = next[id];
      if (!r) return;
      const rightAligned = Math.abs((r.x + r.w) - oldW) <= 24;
      const stretched = r.x <= 24 && Math.abs(r.w - oldW) <= 24;
      if (stretched) {
        r.w = newW;
        r.x = 0;
      } else if (rightAligned) {
        r.x = Math.max(0, newW - r.w);
      } else {
        r.x = Math.round(r.x * (newW / oldW));
      }
      next[id] = clampRect(id, r, { avoidChart: true });
    });
    return next;
  }

  function liftTiles(map) {
    applyPositions(map);
    reflowWidgets();
  }

  function restoreDefault() {
    try { localStorage.removeItem(STORAGE_KEY); } catch (err) { /* ignore */ }
    dropOldLayouts();
    clearInline();
    void (workspace() && workspace().offsetHeight);
    defaults = computeDefaultLayout() || measureDefaults() || defaults;
    if (!defaults) return;
    liftTiles(defaults);
    current = clone(defaults);
    markRestoreBtn();
  }

  function noDragTarget(t) {
    return !!(t && t.closest && t.closest("button, input, textarea, select, a, label, .tile-resize"));
  }

  function startDrag(ev, id) {
    if (ev.button != null && ev.button !== 0) return;
    if (noDragTarget(ev.target)) return;
    const el = $(id);
    if (!el || !current || !current[id]) return;
    ev.preventDefault();
    bringToFront(el);
    const r = current[id];
    session = {
      kind: "drag",
      id,
      sx: ev.clientX,
      sy: ev.clientY,
      ox: r.x,
      oy: r.y,
      ow: r.w,
      oh: r.h,
    };
    el.classList.add("is-dragging");
    workspace().classList.add("is-grid");
    try { ev.currentTarget.setPointerCapture(ev.pointerId); } catch (err) { /* ignore */ }
  }

  function startResize(ev, id, dir) {
    if (ev.button != null && ev.button !== 0) return;
    const el = $(id);
    if (!el || !current || !current[id]) return;
    ev.preventDefault();
    ev.stopPropagation();
    bringToFront(el);
    const r = current[id];
    session = {
      kind: "resize",
      id,
      dir,
      sx: ev.clientX,
      sy: ev.clientY,
      ox: r.x,
      oy: r.y,
      ow: r.w,
      oh: r.h,
    };
    el.classList.add("is-resizing");
    workspace().classList.add("is-grid");
    try { ev.currentTarget.setPointerCapture(ev.pointerId); } catch (err) { /* ignore */ }
  }

  function liveRect(sess, ev) {
    const dx = ev.clientX - sess.sx;
    const dy = ev.clientY - sess.sy;
    let x = sess.ox, y = sess.oy, w = sess.ow, h = sess.oh;
    const [minW, minH] = minSize(sess.id);
    if (sess.kind === "drag") {
      x = sess.ox + dx;
      y = sess.oy + dy;
    } else {
      const dir = sess.dir;
      if (dir.indexOf("e") >= 0) w = sess.ow + dx;
      if (dir.indexOf("s") >= 0) h = sess.oh + dy;
      if (dir.indexOf("w") >= 0) { w = sess.ow - dx; x = sess.ox + dx; }
      if (dir.indexOf("n") >= 0) { h = sess.oh - dy; y = sess.oy + dy; }
      if (w < minW) {
        if (dir.indexOf("w") >= 0) x = sess.ox + sess.ow - minW;
        w = minW;
      }
      if (h < minH) {
        if (dir.indexOf("n") >= 0) y = sess.oy + sess.oh - minH;
        h = minH;
      }
    }
    return { x, y, w, h };
  }

  function moveSession(ev) {
    if (!session) return;
    const raw = liveRect(session, ev);
    const preview = {
      x: snap(raw.x),
      y: snap(raw.y),
      w: snap(raw.w),
      h: snap(raw.h),
    };
    const rect = clampRect(session.id, preview, { avoidChart: false });
    const el = $(session.id);
    const chart = chartBox();
    if (el) {
      el.style.left = rect.x + "px";
      el.style.top = rect.y + "px";
      el.style.width = rect.w + "px";
      el.style.height = rect.h + "px";
      el.classList.toggle("is-overlap", !!(chart && overlapArea(rect, chart, 8) > 80));
    }
    session.live = rect;
    if (session.kind === "resize") reflowWidgets();
    const tmp = clone(current);
    tmp[session.id] = rect;
    fitWorkspaceHeight(tmp);
  }

  function endSession(ev) {
    if (!session) return;
    const id = session.id;
    const el = $(id);
    const raw = session.live || liveRect(session, ev);
    const snapped = {
      x: snap(raw.x),
      y: snap(raw.y),
      w: snap(raw.w),
      h: snap(raw.h),
    };
    const rect = clampRect(id, snapped, { avoidChart: true });
    current[id] = rect;
    if (el) {
      el.style.left = rect.x + "px";
      el.style.top = rect.y + "px";
      el.style.width = rect.w + "px";
      el.style.height = rect.h + "px";
      el.classList.remove("is-dragging", "is-resizing", "is-overlap");
    }
    const ws = workspace();
    if (ws) ws.classList.remove("is-grid");
    fitWorkspaceHeight(current);
    session = null;
    reflowWidgets();
    saveStore();
  }

  function bindTile(id) {
    const el = $(id);
    if (!el || el.dataset.tileBound) return;
    el.dataset.tileBound = "1";
    HANDLES.forEach((dir) => {
      const h = document.createElement("div");
      h.className = "tile-resize " + dir;
      h.dataset.dir = dir;
      h.addEventListener("pointerdown", (ev) => startResize(ev, id, dir));
      el.appendChild(h);
    });
    el.querySelectorAll("[data-tile-drag]").forEach((bar) => {
      bar.addEventListener("pointerdown", (ev) => startDrag(ev, id));
    });
  }

  function onPointerMove(ev) {
    if (session) moveSession(ev);
  }
  function onPointerUp(ev) {
    if (session) endSession(ev);
  }

  let lastWsW = 0;
  function onResize() {
    const ws = workspace();
    if (!ws || !current) return;
    const w = ws.clientWidth;
    if (!w) return;
    if (lastWsW && w !== lastWsW) {
      current = adaptToWidth(current, lastWsW, w);
      applyPositions(current);
    }
    lastWsW = w;
    reflowWidgets();
  }

  function watchAiSetup() {
    /* AI 接入已移到头像菜单浮层，不再撑开桌面上的策略盒。 */
  }

  function init() {
    const ws = workspace();
    if (!ws || TILE_IDS.some((id) => !$(id))) return;
    TILE_IDS.forEach(bindTile);
    const btn = $("btnResetLayout");
    if (btn) btn.addEventListener("click", restoreDefault);

    dropOldLayouts();
    defaults = computeDefaultLayout() || measureDefaults();
    if (!defaults) return;
    const saved = loadStore();
    let map = clone(defaults);
    if (saved && saved.tiles) {
      const w = ws.clientWidth;
      let cand = saved.wsW && w ? adaptToWidth(saved.tiles, saved.wsW, w) : saved.tiles;
      TILE_IDS.forEach((id) => {
        if (cand[id]) cand[id] = clampRect(id, cand[id], { avoidChart: true });
      });
      stackBelow(cand);
      if (!layoutBroken(cand)) map = cand;
    }
    lastWsW = ws.clientWidth;
    liftTiles(map);
    current = clone(map);
    markRestoreBtn();
    [0, 200, 600, 1200].forEach((ms) => setTimeout(settleLayout, ms));
    const chartEl = chartCard();
    if (chartEl && typeof ResizeObserver !== "undefined") {
      let tmr = 0;
      const ro = new ResizeObserver(() => {
        clearTimeout(tmr);
        tmr = setTimeout(settleLayout, 80);
      });
      ro.observe(chartEl);
    }
    window.addEventListener("desk-theme-change", () => setTimeout(settleLayout, 80));

    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("pointercancel", onPointerUp);
    window.addEventListener("resize", onResize);
    watchAiSetup();
    window.__deskTiles = {
      restore: restoreDefault,
      layout: () => clone(current),
      defaults: () => clone(defaults),
      apply(map) {
        if (!map) return null;
        const next = {};
        TILE_IDS.forEach((id) => {
          const r = map[id] || (current && current[id]) || (defaults && defaults[id]);
          if (r) next[id] = clampRect(id, r, { avoidChart: true });
        });
        liftTiles(next);
        current = clone(next);
        saveStore();
        return clone(current);
      },
      reflow: reflowWidgets,
      settle: settleLayout,
      capReco() {
        if (!current || !current.recoCard) return;
        const cap = recoMaxHeight();
        const next = clone(current);
        if (next.recoCard.h < cap) next.recoCard.h = cap;
        else next.recoCard.h = Math.min(next.recoCard.h, cap);
        stackBelow(next);
        applyPositions(next);
        current = next;
      },
    };
    try { window.dispatchEvent(new CustomEvent("desk-tiles-ready")); } catch (err) { /* ignore */ }
  }

  function whenReady(fn) {
    requestAnimationFrame(() => requestAnimationFrame(fn));
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => whenReady(init));
  } else {
    whenReady(init);
  }
})();


(() => {
  const FLOAT_IDS = ["aiCard", "aiAccessPanel", "activityCard", "briefCard"];
  const FLOAT_MIN = {
    aiCard: [720, 420],
    aiAccessPanel: [440, 280],
    activityCard: [380, 240],
    briefCard: [440, 280],
  };
  const FLOAT_DEFAULT = {
    aiCard: { w: 1180, h: 720 },
    aiAccessPanel: { w: 560, h: 420 },
    activityCard: { w: 520, h: 380 },
    briefCard: { w: 640, h: 480 },
  };
  const FLOAT_KEY = "gbt.desk.logoPanels.v1";
  const GRID = 16;
  const HANDLES = ["n", "s", "e", "w", "ne", "nw", "se", "sw"];
  const $ = (id) => document.getElementById(id);
  const snap = (n) => Math.round(n / GRID) * GRID;

  let store = {};
  let session = null;
  let zTop = 40;

  function loadStore() {
    try {
      const raw = localStorage.getItem(FLOAT_KEY);
      const data = raw ? JSON.parse(raw) : null;
      if (data && data.v === 1 && data.rects) store = data.rects;
    } catch (err) { store = store || {}; }
  }
  function saveStore() {
    try { localStorage.setItem(FLOAT_KEY, JSON.stringify({ v: 1, rects: store })); } catch (err) {}
  }

  function vw() { return Math.max(640, window.innerWidth || 1280); }
  function vh() { return Math.max(480, window.innerHeight || 800); }

  function clampRect(id, rect) {
    const [minW, minH] = FLOAT_MIN[id] || [360, 220];
    let x = rect.x, y = rect.y, w = rect.w, h = rect.h;
    w = Math.max(minW, Math.min(w, vw() - 24));
    h = Math.max(minH, Math.min(h, vh() - 24));
    x = Math.min(Math.max(8, x), Math.max(8, vw() - w - 8));
    y = Math.min(Math.max(56, y), Math.max(56, vh() - h - 8));
    return { x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) };
  }

  function defaultRect(id) {
    const d = FLOAT_DEFAULT[id] || { w: 520, h: 380 };
    return clampRect(id, { x: 28, y: 76, w: d.w, h: d.h });
  }

  function applyRect(id, rect) {
    const el = $(id);
    if (!el || !rect) return;
    el.style.left = rect.x + "px";
    el.style.top = rect.y + "px";
    el.style.width = rect.w + "px";
    el.style.height = rect.h + "px";
    el.style.right = "auto";
    el.style.bottom = "auto";
    store[id] = { x: rect.x, y: rect.y, w: rect.w, h: rect.h };
  }

  function currentRect(id) {
    if (store[id]) return clampRect(id, store[id]);
    // AI 策略盒内容多：没有保存过尺寸时直接用默认大尺寸，不用 CSS 初始宽度。
    if (id === "aiCard") return defaultRect(id);
    const el = $(id);
    if (el && el.offsetWidth > 40) {
      const r = el.getBoundingClientRect();
      return clampRect(id, { x: r.left, y: r.top, w: r.width, h: r.height });
    }
    return defaultRect(id);
  }

  function backdrop() { return $("logoBackdrop"); }

  function syncBackdrop() {
    const open = FLOAT_IDS.some((id) => { const el = $(id); return el && !el.hidden; });
    const bd = backdrop();
    if (bd) bd.hidden = !open;
    document.body.classList.toggle("has-logo-panel", open);
    return open;
  }

  function closeAll() {
    FLOAT_IDS.forEach((id) => { const el = $(id); if (el) el.hidden = true; });
    syncBackdrop();
    const menu = $("logoMenu");
    const btn = $("logoMenuBtn");
    if (menu) menu.hidden = true;
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function openPanel(id) {
    FLOAT_IDS.forEach((pid) => {
      const el = $(pid);
      if (!el) return;
      el.hidden = pid !== id;
      if (pid === id) {
        applyRect(pid, currentRect(pid));
        el.style.zIndex = String(++zTop);
        el.classList.add("is-front");
      }
    });
    syncBackdrop();
  }

  function noDragTarget(t) {
    return !!(t && t.closest && t.closest("button, input, textarea, select, a, label, .tile-resize"));
  }

  function bindPanel(id) {
    const el = $(id);
    if (!el || el.dataset.logoBound) return;
    el.dataset.logoBound = "1";
    HANDLES.forEach((dir) => {
      const h = document.createElement("div");
      h.className = "tile-resize " + dir;
      h.dataset.dir = dir;
      h.addEventListener("pointerdown", (ev) => startResize(ev, id, dir));
      el.appendChild(h);
    });
    const bar = el.querySelector("[data-logo-drag]") || el.querySelector(".panel-head");
    if (bar) {
      bar.addEventListener("pointerdown", (ev) => startDrag(ev, id));
    }
    el.addEventListener("pointerdown", () => {
      el.style.zIndex = String(++zTop);
    });
  }

  function startDrag(ev, id) {
    if (ev.button != null && ev.button !== 0) return;
    if (noDragTarget(ev.target)) return;
    ev.preventDefault();
    ev.stopPropagation();
    const el = $(id);
    const r = currentRect(id);
    applyRect(id, r);
    if (el) {
      el.classList.add("is-dragging");
      el.style.zIndex = String(++zTop);
      try { el.setPointerCapture(ev.pointerId); } catch (err) {}
    }
    session = { kind: "drag", id, sx: ev.clientX, sy: ev.clientY, ox: r.x, oy: r.y, ow: r.w, oh: r.h };
  }

  function startResize(ev, id, dir) {
    if (ev.button != null && ev.button !== 0) return;
    ev.preventDefault();
    ev.stopPropagation();
    const el = $(id);
    const r = currentRect(id);
    applyRect(id, r);
    if (el) {
      el.classList.add("is-resizing");
      el.style.zIndex = String(++zTop);
      try { el.setPointerCapture(ev.pointerId); } catch (err) {}
    }
    session = { kind: "resize", id, dir, sx: ev.clientX, sy: ev.clientY, ox: r.x, oy: r.y, ow: r.w, oh: r.h };
  }

  function moveSession(ev) {
    if (!session) return;
    const dx = ev.clientX - session.sx;
    const dy = ev.clientY - session.sy;
    let rect;
    if (session.kind === "drag") {
      rect = { x: session.ox + dx, y: session.oy + dy, w: session.ow, h: session.oh };
    } else {
      const dir = session.dir || "";
      let x = session.ox, y = session.oy, w = session.ow, h = session.oh;
      if (dir.indexOf("e") >= 0) w = session.ow + dx;
      if (dir.indexOf("s") >= 0) h = session.oh + dy;
      if (dir.indexOf("w") >= 0) { x = session.ox + dx; w = session.ow - dx; }
      if (dir.indexOf("n") >= 0) { y = session.oy + dy; h = session.oh - dy; }
      rect = { x, y, w, h };
    }
    applyRect(session.id, clampRect(session.id, rect));
  }

  function endSession(ev) {
    if (!session) return;
    const el = $(session.id);
    if (el) el.classList.remove("is-dragging", "is-resizing");
    if (session.kind === "drag" || session.kind === "resize") {
      const r = store[session.id];
      if (r) applyRect(session.id, clampRect(session.id, { x: snap(r.x), y: snap(r.y), w: snap(r.w), h: snap(r.h) }));
    }
    saveStore();
    session = null;
  }

  function init() {
    loadStore();
    FLOAT_IDS.forEach(bindPanel);
    const bd = backdrop();
    if (bd && !bd.dataset.logoBound) {
      bd.dataset.logoBound = "1";
      bd.addEventListener("click", () => closeAll());
    }
    window.addEventListener("pointermove", moveSession);
    window.addEventListener("pointerup", endSession);
    window.addEventListener("pointercancel", endSession);
    window.addEventListener("resize", () => {
      FLOAT_IDS.forEach((id) => {
        const el = $(id);
        if (el && !el.hidden) applyRect(id, currentRect(id));
      });
    });
    syncBackdrop();
    window.__deskLogoPanels = {
      open: openPanel,
      close: closeAll,
      sync: syncBackdrop,
    };
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();


(() => {
  const WIN_SEL = [
    "#deskWorkspace .tile",
    ".symbol-pane",
    "#symbolList",
    ".logo-panel",
    "#settingsDrawer",
    "#signalTicker",
  ].join(",");

  let focused = null;

  function closestWin(node) {
    if (!node) return null;
    const el = node.nodeType === 1 ? node : node.parentElement;
    return el && el.closest ? el.closest(WIN_SEL) : null;
  }

  function setFocus(win) {
    if (focused && focused !== win) {
      focused.classList.remove("is-scroll-focus");
      focused.removeAttribute("data-scroll-focus");
    }
    focused = win || null;
    if (focused) {
      focused.classList.add("is-scroll-focus");
      focused.setAttribute("data-scroll-focus", "1");
    }
  }

  function pageScroller() {
    return document.scrollingElement || document.documentElement;
  }

  function deltaOf(e, scroller) {
    let dx = e.deltaX;
    let dy = e.deltaY;
    if (e.deltaMode === 1) {
      dx *= 16;
      dy *= 16;
    } else if (e.deltaMode === 2) {
      const w = (scroller && scroller.clientWidth) || window.innerWidth;
      const h = (scroller && scroller.clientHeight) || window.innerHeight;
      dx *= w;
      dy *= h;
    }
    return { dx, dy };
  }

  function canOverflow(el) {
    if (!el || el.nodeType !== 1) return false;
    const st = window.getComputedStyle(el);
    const ox = st.overflowX;
    const oy = st.overflowY;
    const y = (oy === "auto" || oy === "scroll") && el.scrollHeight > el.clientHeight + 1;
    const x = (ox === "auto" || ox === "scroll") && el.scrollWidth > el.clientWidth + 1;
    return x || y;
  }

  function tryScroll(el, dx, dy) {
    if (!el) return false;
    const top = el.scrollTop;
    const left = el.scrollLeft;
    el.scrollTop = top + dy;
    el.scrollLeft = left + dx;
    return el.scrollTop !== top || el.scrollLeft !== left;
  }

  function scrollablesIn(root, start) {
    const found = [];
    let el = start && start.nodeType === 1 ? start : (start && start.parentElement);
    while (el) {
      if (canOverflow(el)) found.push(el);
      if (el === root) break;
      el = el.parentElement;
    }
    if (root && canOverflow(root) && found.indexOf(root) < 0) found.push(root);
    if (root && found.length === 0) {
      const all = root.querySelectorAll("*");
      for (let i = 0; i < all.length; i += 1) {
        if (canOverflow(all[i])) found.push(all[i]);
      }
    }
    return found;
  }

  function scrollPage(e) {
    e.preventDefault();
    const scroller = pageScroller();
    const { dx, dy } = deltaOf(e, scroller);
    scroller.scrollBy(dx, dy);
  }

  function scrollFocused(e, root) {
    e.preventDefault();
    const { dx, dy } = deltaOf(e, root);
    const chain = scrollablesIn(root, e.target);
    for (let i = 0; i < chain.length; i += 1) {
      if (tryScroll(chain[i], dx, dy)) return true;
    }
    return false;
  }

  function sameWin(a, b) {
    if (!a || !b) return false;
    return a === b || a.contains(b) || b.contains(a);
  }

  document.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    setFocus(closestWin(e.target));
  }, true);

  document.addEventListener("wheel", (e) => {
    if (e.ctrlKey || e.metaKey) return;
    const win = closestWin(e.target);
    if (!win) return;
    if (focused && sameWin(win, focused)) {
      scrollFocused(e, focused.contains(win) ? focused : win);
      return;
    }
    scrollPage(e);
  }, { capture: true, passive: false });
})();
