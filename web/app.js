(() => {
  const $ = (id) => document.getElementById(id);

  const ui = {
    market: "futures_um",
    category: "all",
    symbol: "BTCUSDT",
    interval: "1h",
    chartMarket: "futures_um",
    search: "",
    pollMs: 15000,
    quoteMs: 700,
    lastScannedAt: null,
    universe: [],
    strategy: "channel_local",
  };
  let strategyCatalog = [];
  let riskLines = [];

  const THEME_KEY = "gbt.desk.theme";
  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }
  function themeColors() {
    if (currentTheme() === "dark") {
      return {
        bg: "#1b2030",
        text: "#9aa3b5",
        grid: "#2c3346",
        border: "#2c3346",
        radarFill: "#151922",
      };
    }
    return {
      bg: "#ffffff",
      text: "#8b90a0",
      grid: "#eef1f4",
      border: "#e6e9ef",
      radarFill: "#f4faf7",
    };
  }
  // ===== 2026-12-08 21:40：K 线图时间轴 / 十字光标统一显示北京时间（UTC+8）=====
  // lightweight-charts 默认按 UTC 显示 unix 秒；这里只改显示格式，不改 K 线数据的 time。
  const BJ_CLOCK_FMT = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Shanghai", hourCycle: "h23",
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  function beijingClockParts(time) {
    let sec = null;
    if (typeof time === "number") sec = time;
    else if (typeof time === "string" && /^\d+$/.test(time)) sec = Number(time);
    else if (time && typeof time === "object" && Number.isFinite(Number(time.timestamp))) sec = Number(time.timestamp);
    if (sec == null || !Number.isFinite(sec)) {
      if (time && typeof time === "object" && time.year) {
        const pad = (n) => String(n).padStart(2, "0");
        return { year: String(time.year), month: pad(time.month), day: pad(time.day), hour: "00", minute: "00", second: "00" };
      }
      return null;
    }
    if (sec > 1e12) sec = sec / 1000;
    const parts = BJ_CLOCK_FMT.formatToParts(new Date(sec * 1000));
    const get = (ty) => (parts.find((x) => x.type === ty) || {}).value || "";
    let hour = get("hour");
    if (hour === "24") hour = "00";
    return { year: get("year"), month: get("month"), day: get("day"), hour, minute: get("minute"), second: get("second") };
  }
  // TickMarkType: 0 年, 1 月, 2 日, 3 时:分, 4 时:分:秒
  function formatBeijingTickMark(time, tickMarkType) {
    const p = beijingClockParts(time);
    if (!p) return null;
    switch (tickMarkType) {
      case 0: return p.year;
      case 1: return `${p.year}-${p.month}`;
      case 2: return `${p.month}-${p.day}`;
      case 3: return `${p.hour}:${p.minute}`;
      case 4: return `${p.hour}:${p.minute}:${p.second}`;
      default: return `${p.month}-${p.day} ${p.hour}:${p.minute}`;
    }
  }
  function formatBeijingCrosshairTime(time) {
    const p = beijingClockParts(time);
    if (!p) return "";
    return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
  }

  function chartLayoutOptions() {
    const c = themeColors();
    return {
      layout: { background: { color: c.bg }, textColor: c.text, fontFamily: "Segoe UI, Microsoft YaHei, sans-serif" },
      grid: { vertLines: { color: c.grid }, horzLines: { color: c.grid } },
      rightPriceScale: { borderColor: c.border },
      timeScale: {
        borderColor: c.border, timeVisible: true, secondsVisible: false,
        tickMarkFormatter: (time, tickMarkType) => formatBeijingTickMark(time, tickMarkType),
      },
      localization: {
        locale: "zh-CN",
        timeFormatter: (time) => formatBeijingCrosshairTime(time),
      },
    };
  }
  function applyTheme(theme, persist) {
    const tname = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", tname);
    const btn = $("btnTheme");
    if (btn) {
      btn.setAttribute("aria-checked", tname === "dark" ? "true" : "false");
      btn.setAttribute("aria-pressed", tname === "dark" ? "true" : "false");
      btn.setAttribute("aria-label", tname === "dark" ? "暗色主题" : "亮色主题");
      btn.title = tname === "dark" ? "切换为亮色（白底黑字）" : "切换为暗色（黑底白字）";
    }
    const opts = chartLayoutOptions();
    try { if (klineChart) klineChart.applyOptions(opts); } catch (e) {}
    try { if (macdChart) macdChart.applyOptions(opts); } catch (e) {}
    if (persist !== false) {
      try { localStorage.setItem(THEME_KEY, tname); } catch (e) {}
    }
    try { window.dispatchEvent(new CustomEvent("desk-theme-change")); } catch (e) {}
    if (typeof syncTradesWindowTheme === "function") syncTradesWindowTheme();
  }
  function initTheme() {
    let saved = "light";
    try { saved = localStorage.getItem(THEME_KEY) || "light"; } catch (e) {}
    applyTheme(saved === "dark" ? "dark" : "light", false);
    const btn = $("btnTheme");
    if (btn) {
      btn.addEventListener("click", () => {
        applyTheme(currentTheme() === "dark" ? "light" : "dark", true);
      });
    }
  }


  let klineChart = null;
  let macdChart = null;
  let series = {};
  let lastState = null;

  let liveQuotes = { prices: {}, spot_connected: false, futures_connected: false };
  let lastChartData = null;
  let liveWs = null;
  let wsRetry = 0;

  function paintPriceStrip(s) {
    const market = effectiveMarket();
    const px = priceOf(ui.symbol, [market]);
    const q = liveQuotes || {};
    const rec = quoteRec(ui.symbol, market);
    const ageMs = rec && rec.event_ms && q.server_time_ms ? (q.server_time_ms - rec.event_ms) : (market === "spot" ? q.spot_age_ms : q.futures_age_ms);
    const liveOn = market === "spot" ? !!q.spot_connected : !!q.futures_connected;
    const age = (ageMs != null && Number.isFinite(ageMs)) ? Math.max(0, ageMs / 1000) : null;
    const ageTxt = age == null ? "" : (age < 2 ? "实时" : age.toFixed(1) + "s 前");
    if (px == null) {
      $("priceStrip").innerHTML = "";
      return;
    }
    $("priceStrip").innerHTML = `<span><span class="live-dot${liveOn ? " on" : ""}"></span>${ui.symbol} ${MARKET_CN[market] || market} <b>${fmtPrice(px)}</b><span class="age">${ageTxt}</span></span>`;
  }

  function updateSymbolListPrices() {
    document.querySelectorAll("#symbolList .sym-item").forEach((btn) => {
      const inst = instOf(btn.dataset.symbol);
      const pxEl = btn.querySelector(".p");
      if (!pxEl) return;
      const px = priceOf(btn.dataset.symbol, availableMarkets(btn.dataset.symbol));
      pxEl.textContent = px == null ? "—" : fmtPrice(px);
    });
  }

  function applyForming(forming) {
    if (!forming || !series.candles) return;
    if (forming.symbol && forming.symbol !== ui.symbol) return;
    if (forming.market && forming.market !== effectiveMarket()) return;
    if (forming.interval && forming.interval !== ui.interval) return;
    if (lastChartData) {
      if (lastChartData.symbol && forming.symbol && lastChartData.symbol !== forming.symbol) return;
      if (lastChartData.market && forming.market && lastChartData.market !== forming.market) return;
      if (lastChartData.interval && forming.interval && lastChartData.interval !== forming.interval) return;
    }
    let t = Number(forming.time);
    if (t > 1e11) t = Math.floor(t / 1000);
    const candle = {
      time: t,
      open: Number(forming.open),
      high: Number(forming.high),
      low: Number(forming.low),
      close: Number(forming.close),
    };
    if (!Number.isFinite(candle.time) || !Number.isFinite(candle.close)) return;
    if (lastChartData) {
      const bars = lastChartData.candles || [];
      const last = bars.length ? bars[bars.length - 1] : null;
      if (last) {
        const lt = Number(last.time);
        if (Number.isFinite(lt) && lt > candle.time) return;
        if (Number.isFinite(lt) && candle.time - lt > 60 * 60 * 24 * 14) return;
        if (lt === candle.time) bars[bars.length - 1] = candle;
        else bars.push(candle);
      } else {
        bars.push(candle);
      }
      lastChartData.candles = bars;
      lastChartData.live_price = candle.close;
    }
    try { series.candles.update(candle); }
    catch (err) {
      try { if (lastChartData && lastChartData.candles) series.candles.setData(sanitizeCandles(lastChartData.candles)); } catch (err2) { /* ignore */ }
    }
  }

  function applyQuotes(payload) {
    if (!payload) return;
    const watch = payload.watch;
    if (watch && (watch.symbol !== ui.symbol || watch.market !== effectiveMarket() || watch.interval !== ui.interval)) {
      if (payload.quotes) liveQuotes = payload.quotes;
      else if (payload.prices) liveQuotes = payload;
      if (liveQuotes && !liveQuotes.server_time_ms) liveQuotes.server_time_ms = Date.now();
      paintPriceStrip(lastState || {});
      updateSymbolListPrices();
      paintLivePoolPnl();
      return;
    }
    if (payload.quotes) liveQuotes = payload.quotes;
    else if (payload.prices) liveQuotes = payload;
    if (liveQuotes && !liveQuotes.server_time_ms) liveQuotes.server_time_ms = Date.now();
    paintPriceStrip(lastState || {});
    updateSymbolListPrices();
    paintLivePoolPnl();
    if (payload.forming) applyForming(payload.forming);
  }

  function sendWatch() {
    if (!liveWs || liveWs.readyState !== 1) return;
    try {
      liveWs.send(JSON.stringify({ op: "watch", symbol: ui.symbol, market: effectiveMarket(), interval: ui.interval }));
    } catch (err) { /* ignore */ }
  }

  function connectLive() {
    if (liveWs && (liveWs.readyState === 0 || liveWs.readyState === 1)) return;
    try {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      liveWs = new WebSocket(`${proto}://${location.host}/ws`);
      liveWs.onopen = () => { wsRetry = 0; sendWatch(); };
      liveWs.onmessage = (ev) => {
        try { applyQuotes(JSON.parse(ev.data)); } catch (err) { /* ignore */ }
      };
      liveWs.onclose = () => {
        liveWs = null;
        setTimeout(connectLive, Math.min(8000, 1000 + wsRetry * 1000));
        wsRetry += 1;
      };
      liveWs.onerror = () => { try { liveWs.close(); } catch (err) { /* ignore */ } };
    } catch (err) {
      liveWs = null;
    }
  }

  async function pollQuotes() {
    try {
      const market = effectiveMarket();
      const url = `/api/forming?symbol=${encodeURIComponent(ui.symbol)}&market=${encodeURIComponent(market)}&interval=${encodeURIComponent(ui.interval)}`;
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) return;
      applyQuotes(await res.json());
    } catch (err) { /* ignore */ }
  }


  const MARKET_CN = { spot: "现货", futures_um: "合约" };
  const INTERVAL_CN = { "1m": "1分钟", "5m": "5分钟", "15m": "15分钟", "30m": "30分钟", "1h": "1小时", "4h": "4小时", "1d": "日线" };
  const CAT_CN = { crypto: "加密", tradfi: "RWA" };

  function fmtPrice(price) {
    const n = Number(price);
    if (!Number.isFinite(n)) return "—";
    if (Math.abs(n) >= 1000) return n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (Math.abs(n) >= 1) return n.toFixed(4);
    return n.toFixed(6);
  }

  function fmtMoney(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "—";
    return n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  const ACTIVE_STRATEGY_IDS = ["channel_local", "ema_cross", "donchian", "supertrend"];
  const HIDDEN_STRATEGY_TEXT = /RSI|布林|Bollinger|MACD|压制/i;
  function isActiveStrategyVote(v) {
    if (!v) return false;
    const id = String(v.id || "");
    if (id) return ACTIVE_STRATEGY_IDS.indexOf(id) >= 0;
    const name = String(v.short || v.name || "");
    return name && !HIDDEN_STRATEGY_TEXT.test(name);
  }
  function sanitizeConfluence(raw) {
    const c = raw || {};
    const agree = (c.agree || []).filter(isActiveStrategyVote);
    const against = (c.against || []).filter(isActiveStrategyVote);
    const neutral = (c.neutral || []).filter(isActiveStrategyVote);
    const longs = agree.concat(against).filter((v) => v.side === "long");
    const shorts = agree.concat(against).filter((v) => v.side === "short");
    // 只按启用四项重算，避免已关闭策略的旧票还留在文案里。
    let side = null, agree2 = [], against2 = [];
    if (longs.length >= 2 && longs.length > shorts.length) { side = "long"; agree2 = longs; against2 = shorts; }
    else if (shorts.length >= 2 && shorts.length > longs.length) { side = "short"; agree2 = shorts; against2 = longs; }
    const active = !!side;
    const tally = active ? (agree2.length + "对" + against2.length) : (longs.length + "对" + shorts.length);
    const dirCn = side === "long" ? "买入" : (side === "short" ? "卖出" : "");
    const names = agree2.map((v) => v.short || v.name).filter(Boolean).join("、");
    return {
      ...c,
      active: active,
      side: side,
      label: active ? ("多策略共振" + dirCn) : "",
      tally: tally,
      agree_count: active ? agree2.length : 0,
      against_count: active ? against2.length : 0,
      agree: agree2,
      against: against2,
      neutral: neutral,
      summary: active ? (names + "同意" + dirCn + "（" + tally + "）") : "",
    };
  }
  function confluenceOf(sig) {
    return sanitizeConfluence((sig && sig.confluence) || {});
  }
  function stripHiddenStrategyText(s) {
    return String(s || "").replace(/[；;、,，]?\s*(RSI[^；;、,，]*)/g, "").replace(/[；;、,，]?\s*(布林[^；;、,，]*|唐奇安[^；;、,，]*|超级趋势[^；;、,，]*|Supertrend[^；;、,，]*)/gi, "").replace(/^[；;、,，\s]+|[；;、,，\s]+$/g, "").trim();
  }
  function isResonance(sig) {
    return !!(confluenceOf(sig).active);
  }
  function resonanceLabel(sig) {
    const c = confluenceOf(sig);
    if (!c.active) return "";
    if (c.label) return c.label;
    return c.side === "short" ? "多策略共振卖出" : "多策略共振买入";
  }
  function resonanceTally(sig) {
    const c = confluenceOf(sig);
    return c.tally || "";
  }
  function resonanceNames(sig) {
    const c = confluenceOf(sig);
    return (c.agree || []).map((v) => v.short || v.name).filter(Boolean).join("、");
  }
  function clsForAction(action, suppressed, sig) {
    // Phase C：共振不再给买卖高亮色，按通道规则自身的动作着色。
    const act = String(action || "");
    if (act.indexOf("多策略共振卖") >= 0) return "sell strong resonance";
    if (act.indexOf("多策略共振买") >= 0) return "buy strong resonance";
    if (suppressed || action === "观望") return "watch";
    if (action === "强烈该买") return "buy strong";
    if (action === "强烈该卖") return "sell strong";
    if (action === "该买") return "buy";
    if (action === "该卖") return "sell";
    return "watch";
  }

  // Phase C（2026-12-08）：「多策略共振 N对M」不再当结论展示；只作诊断备注，不带票数。
  function resonanceDiagnostic(sig) {
    if (!isResonance(sig)) return "";
    const c = confluenceOf(sig);
    const names = resonanceNames(sig);
    const dir = c.side === "short" ? "偏空" : "偏多";
    return "诊断：多策略同向" + dir + (names ? "（" + names + "）" : "") + "，非交易结论";
  }
  function labelAction(sig) {
    if (isResonance(sig)) {
      const base = sig.suppressed ? "观望（买入被抑制）" : (sig.action || "观望");
      return base + " · " + resonanceDiagnostic(sig);
    }
    if (sig.suppressed) return "观望（买入被抑制）";
    if (sig.action === "该卖" && sig.strengthened) return "该卖【加强】";
    if ((sig.action === "该买" || sig.action === "强烈该买") && (sig.interval === "4h" || sig.interval === "1d")) {
      return sig.action === "强烈该买" ? "方向参考（高周期强烈买点）" : "方向参考（高周期买点）";
    }
    return sig.action;
  }

  function instOf(symbol) {
    return (ui.universe || []).find((x) => x.symbol === symbol) || null;
  }

  function availableMarkets(symbol) {
    const inst = instOf(symbol);
    let ms = (inst && inst.markets && inst.markets.length) ? inst.markets.slice() : ["spot", "futures_um"];
    if (!SHOW_SPOT_MARKET) ms = ms.filter((m) => m === "futures_um");
    return ms.length ? ms : ["futures_um"];
  }

  function effectiveMarket() {
    if (!SHOW_SPOT_MARKET) return "futures_um";
    const markets = availableMarkets(ui.symbol);
    if (ui.market !== "all" && markets.includes(ui.market)) return ui.market;
    if (markets.includes(ui.chartMarket)) return ui.chartMarket;
    return markets[0];
  }

  function resolveSignalMarket(sig) {
    if (!sig) return null;
    if (sig.market === "spot" || sig.market === "futures_um") return sig.market;
    if (sig.market_cn === "合约") return "futures_um";
    if (sig.market_cn === "现货") return "spot";
    return null;
  }

  function setChartFoot(text, mode) {
    const el = $("chartFoot");
    if (!el) return;
    el.textContent = text || "";
    const show = mode === "busy" || mode === "error";
    el.hidden = !show;
    el.classList.toggle("is-busy", mode === "busy");
    el.classList.toggle("is-error", mode === "error");
  }

  // 复用 highlightTabs + loadChart（内部会 clearChartSeries），避免只改标题不换蜡烛。
  function jumpToSignalChart(sig) {
    if (!sig || !sig.symbol) return;
    ui.symbol = sig.symbol;
    const market = resolveSignalMarket(sig);
    if (!SHOW_SPOT_MARKET && market === "spot") return;
    if (market) {
      ui.chartMarket = market;
      if (ui.market !== "all" && ui.market !== market) ui.market = market;
    }
    if (sig.interval) ui.interval = HIDDEN_DISPLAY_INTERVALS.includes(sig.interval) ? "5m" : sig.interval;
    highlightTabs();
    renderSymbolList();
    const btn = document.querySelector('#symbolList .sym-item[data-symbol="' + CSS.escape(ui.symbol) + '"]');
    if (btn && btn.scrollIntoView) btn.scrollIntoView({ block: "nearest" });
    loadChart();
    // 不滚动整页，避免顶栏周期按钮滚出视口；仅在交易对列表内就近对齐
  }

  function chartOptions(height) {
    const themed = chartLayoutOptions();
    return {
      height,
      layout: themed.layout,
      grid: themed.grid,
      rightPriceScale: themed.rightPriceScale,
      timeScale: themed.timeScale,
      localization: themed.localization,
      crosshair: { mode: 0 },
    };
  }

  let rangeSyncLock = 0;
  let rangeUnlockTimer = 0;

  function lockRangeSync(ms) {
    rangeSyncLock += 1;
    if (rangeUnlockTimer) clearTimeout(rangeUnlockTimer);
    rangeUnlockTimer = setTimeout(() => {
      rangeSyncLock = 0;
      rangeUnlockTimer = 0;
    }, ms || 160);
  }

  const KLINE_H_KEY = "gbt.desk.klineH";
  function defaultKlineHeight() {
    const vh = window.innerHeight || 900;
    // 吃掉顶栏/工具条/MACD/新信号之外的竖向空白，默认先把 K 线拉高。
    return Math.max(520, Math.min(740, Math.round(vh - 520)));
  }
  function currentKlineHeight() {
    try {
      const v = parseInt(localStorage.getItem(KLINE_H_KEY), 10);
      if (Number.isFinite(v) && v >= 280 && v <= 1200) return v;
    } catch (e) {}
    return defaultKlineHeight();
  }
  function applyKlineHeight(h, persist) {
    h = Math.max(280, Math.min(1200, Math.round(Number(h) || 0)));
    const kEl = $("klineChart");
    const card = $("chartCard");
    if (kEl) kEl.style.height = h + "px";
    if (card) card.style.setProperty("--kline-h", h + "px");
    document.documentElement.style.setProperty("--kline-h", h + "px");
    if (persist) {
      try { localStorage.setItem(KLINE_H_KEY, String(h)); } catch (e) {}
    }
    applyChartSize();
    return h;
  }
  function bindKlineResize() {
    const handle = $("klineResize");
    if (!handle || handle.dataset.bound) return;
    handle.dataset.bound = "1";
    let drag = null;
    const end = (ev) => {
      if (!drag) return;
      try { handle.releasePointerCapture(ev.pointerId); } catch (e) {}
      const kEl = $("klineChart");
      applyKlineHeight(kEl ? kEl.getBoundingClientRect().height : drag.h, true);
      drag = null;
    };
    handle.addEventListener("pointerdown", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      handle.setPointerCapture(ev.pointerId);
      const kEl = $("klineChart");
      drag = { y: ev.clientY, h: kEl ? kEl.getBoundingClientRect().height : currentKlineHeight() };
    });
    handle.addEventListener("pointermove", (ev) => {
      if (!drag) return;
      applyKlineHeight(drag.h + (ev.clientY - drag.y), false);
    });
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
  }

  function applyChartSize() {
    if (!klineChart) return false;
    const kEl = $("klineChart");
    const mEl = $("macdChart");
    let ok = false;
    if (kEl && kEl.clientWidth >= 40 && kEl.clientHeight >= 40) {
      try { klineChart.applyOptions({ width: kEl.clientWidth, height: kEl.clientHeight }); ok = true; } catch (err) { /* ignore */ }
    }
    if (macdChart && mEl && mEl.clientWidth >= 40 && mEl.clientHeight >= 20) {
      try { macdChart.applyOptions({ width: mEl.clientWidth, height: mEl.clientHeight }); } catch (err) { /* ignore */ }
    }
    return ok;
  }

  function resetPriceScale() {
    try { klineChart && klineChart.priceScale("right").applyOptions({ autoScale: true }); } catch (err) { /* ignore */ }
    try { macdChart && macdChart.priceScale("right").applyOptions({ autoScale: true }); } catch (err) { /* ignore */ }
    try { series.candles && series.candles.priceScale().applyOptions({ autoScale: true }); } catch (err) { /* ignore */ }
  }

  function visibleRangeOk(chart, n) {
    if (!chart || !n) return false;
    try {
      const range = chart.timeScale().getVisibleLogicalRange();
      if (!range) return false;
      const from = Number(range.from), to = Number(range.to);
      if (!Number.isFinite(from) || !Number.isFinite(to) || to <= from) return false;
      if (to < 0 || from > n - 0.5) return false;
      return (Math.min(to, n - 1) - Math.max(from, 0)) >= 1;
    } catch (err) {
      return false;
    }
  }

  function resetChartView(barCount) {
    if (!klineChart) return;
    lockRangeSync(200);
    applyChartSize();
    resetPriceScale();
    try { klineChart.timeScale().fitContent(); } catch (err) { /* ignore */ }
    try { macdChart && macdChart.timeScale().fitContent(); } catch (err) { /* ignore */ }
    const n = barCount || ((lastChartData && lastChartData.candles) ? lastChartData.candles.length : 0);
    const again = () => {
      if (!visibleRangeOk(klineChart, n) || (macdChart && !visibleRangeOk(macdChart, n))) {
        lockRangeSync(200);
        resetPriceScale();
        try { klineChart.timeScale().fitContent(); } catch (err) { /* ignore */ }
        try { macdChart && macdChart.timeScale().fitContent(); } catch (err) { /* ignore */ }
      }
    };
    requestAnimationFrame(() => requestAnimationFrame(again));
    setTimeout(again, 80);
  }

  function ensureCharts() {
    if (klineChart) return;
    const kEl = $("klineChart");
    const mEl = $("macdChart");
    applyKlineHeight(currentKlineHeight(), false);
    bindKlineResize();
    klineChart = LightweightCharts.createChart(kEl, chartOptions(kEl.clientHeight || currentKlineHeight()));
    macdChart = LightweightCharts.createChart(mEl, chartOptions(mEl.clientHeight || 130));
    series.candles = klineChart.addCandlestickSeries({
      upColor: "#0ecb81", downColor: "#f6465d", borderVisible: false,
      wickUpColor: "#0ecb81", wickDownColor: "#f6465d",
    });
    series.ema = klineChart.addLineSeries({ color: "#e67e22", lineWidth: 2, priceLineVisible: false, lastValueVisible: true, title: "EMA20" });
    series.chUpper = klineChart.addLineSeries({ color: "#d4a017", lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
    series.chMid = klineChart.addLineSeries({ color: "#d4a017", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
    series.chLower = klineChart.addLineSeries({ color: "#d4a017", lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
    series.boxTop = klineChart.addLineSeries({ color: "#3b6fd8", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
    series.boxBot = klineChart.addLineSeries({ color: "#3b6fd8", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
    series.macdHist = macdChart.addHistogramSeries({ priceLineVisible: false, lastValueVisible: false });
    series.dif = macdChart.addLineSeries({ color: "#5b8def", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    series.dea = macdChart.addLineSeries({ color: "#e67e22", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    let syncingRange = false;
    const hookRange = (from, to) => {
      from.timeScale().subscribeVisibleLogicalRangeChange((range) => {
        if (rangeSyncLock || syncingRange || !range) return;
        if (!Number.isFinite(range.from) || !Number.isFinite(range.to) || range.to <= range.from) return;
        if (range.to - range.from < 0.5) return;
        syncingRange = true;
        try { to.timeScale().setVisibleLogicalRange(range); } catch (err) { /* ignore */ }
        syncingRange = false;
      });
    };
    hookRange(klineChart, macdChart);
    hookRange(macdChart, klineChart);
    const resize = () => { applyChartSize(); };
    window.addEventListener("resize", resize);
    new ResizeObserver((entries) => {
      const cr = entries && entries[0] && entries[0].contentRect;
      if (cr && (cr.width < 40 || cr.height < 40)) return;
      applyChartSize();
    }).observe(kEl);
    applyChartSize();
    series.ema50 = klineChart.addLineSeries({ color: "#7c5cbf", lineWidth: 1, priceLineVisible: false, lastValueVisible: false, title: "EMA50" });
    series.ema200 = klineChart.addLineSeries({ color: "#5b8def", lineWidth: 2, priceLineVisible: false, lastValueVisible: false, title: "EMA200" });
    series.bandUpper = klineChart.addLineSeries({ color: "#8b90a0", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dotted, priceLineVisible: false, lastValueVisible: false });
    series.bandMid = klineChart.addLineSeries({ color: "#8b90a0", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
    series.bandLower = klineChart.addLineSeries({ color: "#8b90a0", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dotted, priceLineVisible: false, lastValueVisible: false });
    series.stLine = klineChart.addLineSeries({ color: "#12b886", lineWidth: 2, priceLineVisible: false, lastValueVisible: false, title: "Supertrend" });
    series.ema120 = klineChart.addLineSeries({ color: "#c44569", lineWidth: 2, priceLineVisible: false, lastValueVisible: true, title: "EMA120" });
    series.ema120d = klineChart.addLineSeries({ color: "#8e3b54", lineWidth: 2, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: true, title: "日EMA120" });
    series.ema120High = klineChart.addLineSeries({ color: "#d9480f", lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dotted, priceLineVisible: false, lastValueVisible: true, title: "日线高点" });
  }

  function applyRiskLines(lines) {
    (riskLines || []).forEach((ln) => { try { series.candles.removePriceLine(ln); } catch (err) { /* ignore */ } });
    riskLines = [];
    (lines || []).forEach((r) => {
      if (r == null || !Number.isFinite(Number(r.price))) return;
      try {
        const ln = series.candles.createPriceLine({
          price: Number(r.price),
          color: r.color || "#8b90a0",
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: true,
          title: r.title || "",
        });
        riskLines.push(ln);
      } catch (err) { /* ignore */ }
    });
  }

  function setOverlay(s, arr) {
    if (!s) return;
    try { s.setData(sanitizeLine(arr || [])); } catch (err) { try { s.setData([]); } catch (e2) { /* ignore */ } }
  }

  function precisionOf(candles) {
    const last = candles && candles.length ? Number(candles[candles.length - 1].close) : 0;
    if (last >= 1000) return 2;
    if (last >= 1) return 4;
    return 6;
  }

  function structureStateLabel(obj) {
    if (!obj) return "";
    if (obj.state_cn) return obj.state_cn;
    const st = obj.break_state;
    if (st === "true_turn") return "真拐点";
    if (st === "false_break") return "假突破";
    if (st === "pending_retest") return "突破待回踩";
    return "有效";
  }

  function structureStateClass(label) {
    if (label === "真拐点") return "true-turn";
    if (label === "假突破") return "false-break";
    if (label === "突破待回踩") return "pending";
    return "ok";
  }

  function channelFoot(ch, box) {
    const bits = [];
    if (ch && ch.valid) {
      const kind = ch.kind || "通道";
      let t = kind.indexOf("通道") >= 0 ? kind : (kind + "通道");
      t += " · " + structureStateLabel(ch);
      bits.push(t);
    } else if (ch && ch.reason) bits.push(ch.reason);
    if (box && box.valid) bits.push("箱体 · " + structureStateLabel(box));
    else if (box && box.reason) bits.push(box.reason);
    return bits.join("  ·  ");
  }

  function channelBreakoutInfo(ch, candles, atr) {
    if (!ch || !ch.valid || !candles || !candles.length) return null;
    const upArr = ch.upper || [];
    const loArr = ch.lower || [];
    if (!upArr.length || !loArr.length) return null;
    const upMap = new Map(upArr.map((p) => [Number(p.time), Number(p.value)]));
    const loMap = new Map(loArr.map((p) => [Number(p.time), Number(p.value)]));
    const width = Math.abs(Number(upArr[0].value) - Number(loArr[0].value)) || 0;
    const tol = Math.max(0.35 * Number(atr || 0), 0.10 * width, 0);
    let startTime = Number(upArr[0].time);
    if (ch.fit_end_index != null && ch.start_index != null) {
      const off = Math.max(0, Number(ch.fit_end_index) - Number(ch.start_index));
      if (upArr[off]) startTime = Number(upArr[off].time);
    }
    for (const c of candles) {
      const t = Number(c.time);
      if (t < startTime) continue;
      const up = upMap.get(t);
      const lo = loMap.get(t);
      if (up == null || lo == null) continue;
      if (c.close > up + tol) return { side: "up", time: t, price: c.close, rail: up };
      if (c.close < lo - tol) return { side: "down", time: t, price: c.close, rail: lo };
    }
    if (ch.breakout === "up" || ch.breakout === "down") {
      return { side: ch.breakout, time: null, price: null, rail: null };
    }
    return null;
  }

  function ema120DistText(st) {
    if (!st) return "";
    if (st.source === "ema120" && st.dist_pct != null) return "距均线 " + (st.dist_pct > 0 ? "+" : "") + Number(st.dist_pct).toFixed(2) + "%";
    if (st.source === "swing_high" && st.dist_high_pct != null) return "距高点 " + Number(st.dist_high_pct).toFixed(2) + "%";
    if (st.source === "swing_low" && st.dist_low_pct != null) return "距低点 " + Number(st.dist_low_pct).toFixed(2) + "%";
    return "";
  }

  function ema120ShortAndLines(data) {
    const mtf = (data && data.ema120_mtf) || {};
    const intervals = mtf.intervals || {};
    const daily = (data && data.ema120_daily) || {};
    const order = ["1d", "4h", "1h", "15m"];
    const current = mtf.current || (data && data.interval) || "";
    const focus = intervals[current] || daily || {};
    const short = focus.state_cn || "";
    const lines = [];
    order.forEach((iv) => {
      const st = intervals[iv];
      if (!st || !st.ok) return;
      const mark = iv === current ? "本周期 · " : "";
      const dist = ema120DistText(st);
      const ready = st.ema_ready ? "" : "（EMA120未走满 " + (st.bars || 0) + "/120）";
      lines.push(mark + (st.state_cn || iv) + (dist ? "  " + dist : "") + ready);
    });
    if (!lines.length && (mtf.summary || daily.note)) lines.push(mtf.summary || daily.note);
    return { short: short, lines: lines, cls: focus.state || daily.state || "watch", has: !!(daily.ok || Object.keys(intervals).length) };
  }

  let chartBadgeTipTimer = 0;
  let chartBadgeTipAnchor = null;
  function bindChartBadgeTipShell() {
    const tip = $("chartBadgeTip");
    if (!tip || tip.dataset.bound) return;
    tip.dataset.bound = "1";
    tip.addEventListener("pointerenter", () => clearTimeout(chartBadgeTipTimer));
    tip.addEventListener("pointerleave", hideChartBadgeTipSoon);
    window.addEventListener("resize", () => {
      if (chartBadgeTipAnchor && tip && !tip.hidden) placeChartBadgeTip(chartBadgeTipAnchor);
    });
  }
  function placeChartBadgeTip(anchor) {
    const tip = $("chartBadgeTip");
    if (!tip || !anchor) return;
    const payload = anchor._badgeTip || {};
    const v = $("chartBadgeTipVerdict");
    const list = $("chartBadgeTipList");
    if (v) v.textContent = payload.verdict || "";
    if (list) {
      const lines = payload.lines || [];
      list.innerHTML = lines.length ? lines.map((t) => "<li>" + escapeHtml(t) + "</li>").join("") : "";
    }
    tip.dataset.verdict = payload.verdict || "";
    tip.hidden = false;
    const r = anchor.getBoundingClientRect();
    const tw = tip.offsetWidth || 220;
    const th = tip.offsetHeight || 40;
    let left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    let top = r.bottom + 10;
    let below = true;
    if (top + th > window.innerHeight - 8 && r.top - 10 - th > 8) {
      top = r.top - 10 - th;
      below = false;
    }
    // 悬停气泡不要盖住标题里的通道状态。
    const titleBox = document.querySelector("#chartCard .chart-title-row") || $("chartTitle") || $("chartChannelState");
    if (titleBox) {
      const tr = titleBox.getBoundingClientRect();
      const overlapY = top < tr.bottom + 6 && (top + th) > tr.top - 6;
      const overlapX = left < tr.right && left + tw > tr.left;
      if (overlapY && overlapX) {
        if (r.bottom + 10 + th <= window.innerHeight - 8 || r.bottom >= tr.bottom) {
          top = Math.max(r.bottom + 10, tr.bottom + 8);
          below = true;
        }
      }
    }
    tip.style.left = left + "px";
    tip.style.top = top + "px";
    tip.classList.toggle("is-above", !below);
    const arrow = tip.querySelector(".strategy-tip-arrow");
    if (arrow) {
      const ax = r.left + r.width / 2 - left - 6;
      arrow.style.left = Math.max(10, Math.min(ax, tw - 16)) + "px";
    }
  }
  function showChartBadgeTip(anchor) {
    clearTimeout(chartBadgeTipTimer);
    chartBadgeTipAnchor = anchor;
    bindChartBadgeTipShell();
    placeChartBadgeTip(anchor);
  }
  function hideChartBadgeTipSoon() {
    clearTimeout(chartBadgeTipTimer);
    chartBadgeTipTimer = setTimeout(() => {
      const tip = $("chartBadgeTip");
      if (tip) tip.hidden = true;
      chartBadgeTipAnchor = null;
    }, 160);
  }
  function setChartBadgeHover(el, verdict, lines) {
    if (!el) return;
    el._badgeTip = { verdict: verdict || "", lines: lines || [] };
    el.setAttribute("tabindex", "0");
    if (el.dataset.tipBound) return;
    el.dataset.tipBound = "1";
    el.addEventListener("pointerenter", () => showChartBadgeTip(el));
    el.addEventListener("pointerleave", hideChartBadgeTipSoon);
    el.addEventListener("focus", () => showChartBadgeTip(el));
    el.addEventListener("blur", hideChartBadgeTipSoon);
  }


  // ===== UI 2026-12-08：K 线箭头只留形状，悬停用 #chartBadgeTip 显示策略/时间/价格 =====
  let chartMarkerTips = [];
  let chartMarkerHoverBound = false;
  let chartMarkerTipTimer = 0;

  function formatBeijingParts(sec) {
    try {
      const d = new Date(Number(sec) * 1000);
      const parts = new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hour12: false,
      }).formatToParts(d);
      const get = (ty) => (parts.find((p) => p.type === ty) || {}).value || "";
      return `${get("year")}-${get("month")}-${get("day")} ${get("hour")}:${get("minute")} 北京时间`;
    } catch (e) {
      return "无";
    }
  }

  function parseBeijingBarTime(str) {
    const m = String(str || "").match(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
    if (!m) return null;
    const t = Date.parse(`${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:00+08:00`);
    return Number.isFinite(t) ? Math.floor(t / 1000) : null;
  }

  function findCandleNear(candles, wantSec, candleTimes) {
    if (wantSec == null || !candles || !candles.length) return null;
    const w = Number(wantSec);
    if (candleTimes && candleTimes.has(w)) {
      return candles.find((c) => Number(c.time) === w) || null;
    }
    let best = null, bestD = Infinity;
    for (const c of candles) {
      const d = Math.abs(Number(c.time) - w);
      if (d < bestD) { bestD = d; best = c; }
    }
    // allow at most one bar interval of drift for 15m (~900s) up to 1d
    if (best && bestD <= 86400) return best;
    return null;
  }

  function clearChartMarkerTips() {
    chartMarkerTips = [];
    clearTimeout(chartBadgeTipTimer);
    chartBadgeTipAnchor = null;
    const tip = $("chartBadgeTip");
    if (tip) {
      tip.hidden = true;
      const v = $("chartBadgeTipVerdict");
      const list = $("chartBadgeTipList");
      if (v) v.textContent = "";
      if (list) list.innerHTML = "";
    }
  }

  function pushChartMarkerTip(tip) {
    if (!tip || tip.time == null) return;
    chartMarkerTips.push(tip);
  }

  const MARKER_HIT_RADIUS_PX = 16;

  function oddCeil(t) {
    const i = Math.ceil(t);
    return i % 2 === 0 ? i - 1 : i;
  }
  function markerSpacingUnit(barSpacing, mult) {
    return oddCeil(Math.min(Math.max(Number(barSpacing) || 6, 12), 30) * mult);
  }
  function markerShapeSize(barSpacing) {
    const odd = markerSpacingUnit(barSpacing, 1);
    const i = Math.ceil(odd);
    return i % 2 !== 0 ? i - 1 : i;
  }
  function markerBaseGap(barSpacing) {
    return Math.max(markerSpacingUnit(barSpacing, 0.1), 3);
  }
  function chartBarSpacing() {
    try {
      const bs = klineChart && klineChart.timeScale().options().barSpacing;
      if (Number.isFinite(Number(bs)) && Number(bs) > 0) return Number(bs);
    } catch (err) { /* ignore */ }
    return 6;
  }

  function markerArrowPoint(tip) {
    if (!tip || tip.time == null || !klineChart) return null;
    let x = null;
    try { x = klineChart.timeScale().timeToCoordinate(Number(tip.time)); } catch (err) { x = null; }
    if (x == null || !Number.isFinite(Number(x))) return null;
    const host = tip.seriesKey === "chUpper" ? series.chUpper
      : tip.seriesKey === "chLower" ? series.chLower
      : series.candles;
    const anchor = Number(tip.anchorPrice);
    if (!host || !Number.isFinite(anchor)) return null;
    let yBase = null;
    try { yBase = host.priceToCoordinate(anchor); } catch (err) { yBase = null; }
    if (yBase == null || !Number.isFinite(Number(yBase))) return null;
    const bs = chartBarSpacing();
    const d = markerShapeSize(bs) * (Number.isFinite(Number(tip.size)) ? Math.max(Number(tip.size), 0) : 1);
    const f = d / 2;
    const gap = markerBaseGap(bs);
    const stack = Math.max(0, Number(tip.stackIndex) || 0);
    const extra = stack * (d + gap);
    const pos = tip.position || "aboveBar";
    let y = Number(yBase);
    if (pos === "belowBar") y = Number(yBase) + f + gap + extra;
    else if (pos === "inBar") y = Number(yBase);
    else y = Number(yBase) - f - gap - extra;
    return { x: Number(x), y };
  }

  function hideMarkerTipNow() {
    clearTimeout(chartBadgeTipTimer);
    const tip = $("chartBadgeTip");
    if (tip) tip.hidden = true;
    chartBadgeTipAnchor = null;
  }

  function bindChartMarkerHover() {
    if (!klineChart || chartMarkerHoverBound) return;
    chartMarkerHoverBound = true;
    klineChart.subscribeCrosshairMove((param) => {
      if (!param || !param.point || !chartMarkerTips.length) {
        hideMarkerTipNow();
        return;
      }
      const px = Number(param.point.x);
      const py = Number(param.point.y);
      if (!Number.isFinite(px) || !Number.isFinite(py)) {
        hideMarkerTipNow();
        return;
      }
      const hits = [];
      for (const tip of chartMarkerTips) {
        const pt = markerArrowPoint(tip);
        if (!pt) continue;
        const dist = Math.hypot(px - pt.x, py - pt.y);
        if (dist <= MARKER_HIT_RADIUS_PX) hits.push({ tip, dist });
      }
      if (!hits.length) {
        hideMarkerTipNow();
        return;
      }
      hits.sort((a, b) => a.dist - b.dist);
      showMarkerTipsAtPoint(param, hits.map((h) => h.tip));
    });
    const kEl = $("klineChart");
    if (kEl && !kEl.dataset.markerTipBound) {
      kEl.dataset.markerTipBound = "1";
      kEl.addEventListener("pointerleave", hideMarkerTipNow);
    }
  }

  function showMarkerTipsAtPoint(param, hits) {
    clearTimeout(chartBadgeTipTimer);
    const tip = $("chartBadgeTip");
    if (!tip) return;
    bindChartBadgeTipShell();
    const v = $("chartBadgeTipVerdict");
    const list = $("chartBadgeTipList");
    const first = hits[0];
    const verdict = hits.length === 1
      ? (first.verdict || first.source || "信号")
      : (`同根 K 线 ${hits.length} 个标记`);
    if (v) v.textContent = verdict;
    const lines = [];
    const sides = new Set();
    const sources = new Set();
    hits.forEach((h, i) => {
      if (hits.length > 1) lines.push(`— ${h.verdict || h.source || ("标记" + (i + 1))} —`);
      (h.lines || []).forEach((ln) => lines.push(ln));
      if (h.side === "long" || h.side === "short") sides.add(h.side);
      if (h.source) sources.add(h.source);
    });
    if (sides.has("long") && sides.has("short") && sources.size > 1) {
      lines.push("注意：趋势通道内交易信号与四道门方向不一致（两套逻辑并存，不互相覆盖）");
    }
    if (list) list.innerHTML = lines.length ? lines.map((t) => "<li>" + escapeHtml(t) + "</li>").join("") : "";
    tip.dataset.verdict = verdict;
    tip.hidden = false;
    // place near pointer if available, else near chart
    const kEl = $("klineChart");
    const anchorRect = (param && param.point && kEl)
      ? { left: kEl.getBoundingClientRect().left + param.point.x, top: kEl.getBoundingClientRect().top + param.point.y, width: 1, height: 1, right: 0, bottom: 0, getBoundingClientRect: null }
      : null;
    if (anchorRect) {
      chartBadgeTipAnchor = {
        getBoundingClientRect: () => ({
          left: anchorRect.left, top: anchorRect.top, right: anchorRect.left + 1, bottom: anchorRect.top + 1,
          width: 1, height: 1,
        }),
        _badgeTip: { verdict, lines },
      };
      placeChartBadgeTip(chartBadgeTipAnchor);
    } else {
      tip.style.left = "24px";
      tip.style.top = "120px";
    }
  }

  function farOutsideCandleRange(arr, candles, padRatio) {
    if (!arr || !arr.length || !candles || !candles.length) return true;
    let lo = Infinity, hi = -Infinity;
    for (const c of candles) {
      const l = Number(c.low), h = Number(c.high);
      if (Number.isFinite(l)) lo = Math.min(lo, l);
      if (Number.isFinite(h)) hi = Math.max(hi, h);
    }
    if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi <= lo) return false;
    let vlo = Infinity, vhi = -Infinity;
    for (const p of arr) {
      const v = Number(p && p.value);
      if (!Number.isFinite(v)) continue;
      vlo = Math.min(vlo, v); vhi = Math.max(vhi, v);
    }
    if (!Number.isFinite(vlo) || !Number.isFinite(vhi)) return true;
    const span = Math.max(hi - lo, Math.abs(hi) * 1e-6, 1e-9);
    const pad = (padRatio == null ? 0.35 : padRatio) * span;
    return (vlo > hi + pad) || (vhi < lo - pad);
  }

  function applyFarOverlayAutoscale(s, arr, candles) {
    if (!s) return;
    const far = farOutsideCandleRange(arr, candles, 0.35);
    try {
      s.applyOptions({
        lastValueVisible: !far,
        autoscaleInfoProvider: far
          ? (() => null)
          : ((original) => {
              try { return original(); } catch (e) { return null; }
            }),
      });
    } catch (err) { /* ignore */ }
  }

  function renderChannelBadge(data) {
    const floatEl = $("channelBadge");
    if (floatEl) {
      floatEl.hidden = true;
      floatEl.className = "channel-badge";
      floatEl.innerHTML = "";
    }
    const el = $("chartChannelState") || floatEl;
    if (!el) return;
    const ch = (data && data.channel) || {};
    const box = (data && data.box) || {};
    const bits = [];
    const hover = [];
    let cls = "ok";
    let verdict = "";
    if (ch.valid) {
      const kind = ch.kind || "通道";
      const title = kind.indexOf("通道") >= 0 ? kind : (kind + "通道");
      const state = structureStateLabel(ch);
      const short = state ? (title + " " + state) : title;
      bits.push('<span class="ch-title">' + escapeHtml(title) + '</span>' + (state ? '<span class="ch-sub">' + escapeHtml(state) + '</span>' : ""));
      cls = structureStateClass(state);
      verdict = short;
      if (ch.reason) hover.push(ch.reason);
      if (ch.retest_note && hover.indexOf(ch.retest_note) < 0) hover.push(ch.retest_note);
      const candles = sanitizeCandles((data && data.candles) || []);
      if (state === "有效" && candles.length && ch.upper && ch.lower) {
        const last = candles[candles.length - 1];
        const up = (ch.upper.find((p) => Number(p.time) === Number(last.time)) || {}).value;
        const lo = (ch.lower.find((p) => Number(p.time) === Number(last.time)) || {}).value;
        if (up != null && last.close > Number(up)) hover.push("未收盘暂现刺破上轨（确认用已收盘）");
        else if (lo != null && last.close < Number(lo)) hover.push("未收盘暂现刺破下轨（确认用已收盘）");
      }
    }
    if (box.valid) {
      const bs = structureStateLabel(box);
      bits.push('<span class="ch-title">箱体</span>' + (bs ? '<span class="ch-sub">' + escapeHtml(bs) + '</span>' : ""));
      if (!ch.valid) {
        cls = structureStateClass(bs);
        verdict = bs ? ("箱体 " + bs) : "箱体";
      }
      if (box.reason) hover.push(box.reason);
      if (box.retest_note && hover.indexOf(box.retest_note) < 0) hover.push(box.retest_note);
    }
    if (!bits.length) {
      el.hidden = true;
      el.className = el.id === "chartChannelState" ? "chart-channel-state" : "channel-badge";
      el.innerHTML = "";
      return;
    }
    el.hidden = false;
    el.className = "chart-channel-state is-on " + cls;
    el.innerHTML = bits.join(" ");
    setChartBadgeHover(el, verdict || "通道", hover.length ? hover : ["暂无更多说明"]);
  }

  function renderEma120Badge(data) {
    const el = $("ema120Badge");
    if (!el) return;
    // 2026-12-11：旧「均线压制·对照」已下线，直接隐藏该角标保持图表顶部清爽
    el.hidden = true;
    el.textContent = "";
    return;
    const info = ema120ShortAndLines(data);
    if (!info.has || !info.short) {
      el.hidden = true;
      el.className = "ema120-badge";
      el.innerHTML = "";
      return;
    }
    el.hidden = false;
    el.className = "ema120-badge is-short " + info.cls;
    el.innerHTML = '<span class="e120-sub">' + escapeHtml(info.short) + '</span>';
    setChartBadgeHover(el, info.short, info.lines);
  }


  function renderResonanceBadge(data) {
    const el = $("chartResonance");
    if (!el) return;
    const role = (data && data.strategy && data.strategy.role) || "";
    if (role === "reference" || (data && data.strategy && ["macd_cross","ema_cross","ema120_daily"].indexOf(data.strategy.id) >= 0)) {
      el.hidden = true;
      el.className = "resonance-badge";
      el.innerHTML = "";
      return;
    }
    const c = (data && data.confluence) || {};
    if (!c.active) {
      el.hidden = true;
      el.className = "resonance-badge";
      el.innerHTML = "";
      return;
    }
    const buy = c.side !== "short";
    el.hidden = false;
    el.className = "resonance-badge " + (buy ? "buy" : "sell");
    const names = (c.agree || []).map((v) => v.short || v.name).filter(Boolean).join("、");
    const shortTitle = "诊断·策略同向" + (buy ? "偏多" : "偏空");
    el.innerHTML = '<span class="res-title">' + escapeHtml(shortTitle) + '</span>';
    const hoverLines = ["仅诊断，非交易结论"];
    if (names) hoverLines.push(names + "同向");
    setChartBadgeHover(el, shortTitle, hoverLines);
  }

  function clearChartSeries() {
    ensureCharts();
    try { series.candles && series.candles.setData([]); } catch (err) { /* ignore */ }
    try { series.candles && series.candles.setMarkers([]); } catch (err) { /* ignore */ }
    const clearLine = (s) => { if (s) try { s.setData([]); } catch (err) { /* ignore */ } };
    clearLine(series.ema);
    clearLine(series.chUpper); clearLine(series.chMid); clearLine(series.chLower);
    clearLine(series.boxTop); clearLine(series.boxBot);
    clearLine(series.dif); clearLine(series.dea);
    try { series.macdHist && series.macdHist.setData([]); } catch (err) { /* ignore */ }
    (series.altChannels || []).forEach((pair) => {
      clearLine(pair.upper); clearLine(pair.mid); clearLine(pair.lower);
    });
    (series.guidesSr || []).forEach(clearLine);
    (series.guidesTrend || []).forEach(clearLine);
    clearLine(series.ema50); clearLine(series.ema200);
    clearLine(series.bandUpper); clearLine(series.bandMid); clearLine(series.bandLower);
    clearLine(series.stLine);
    clearLine(series.ema120);
    clearLine(series.ema120d);
    clearLine(series.ema120High);
    applyRiskLines([]);
    try { resetPriceScale(); } catch (err) { /* ignore */ }
  }

  function syncEmaLegend(isEmaCross, fastP, slowP) {
    const setSpan = (id, text, show) => {
      const el = $(id);
      if (!el) return;
      el.hidden = !show;
      const sw = el.querySelector("i");
      el.textContent = "";
      if (sw) el.appendChild(sw);
      el.appendChild(document.createTextNode(text));
    };
    setSpan("legendEma", isEmaCross ? ("EMA" + fastP) : "EMA20", true);
    setSpan("legendEmaSlow", "EMA" + (slowP || 26), !!isEmaCross);
    setSpan("legendEma200", "EMA200", !!isEmaCross);
  }

  function renderChart(data) {

    ensureCharts();
    const same =
      lastChartData &&
      lastChartData.symbol === data.symbol &&
      lastChartData.market === data.market &&
      lastChartData.interval === data.interval;
    lastChartData = data;
    const candles = sanitizeCandles(data.candles || []);
    const prec = precisionOf(candles);
    const ch = data.channel || {};
    const box = data.box || {};
    if (!same) {
      lockRangeSync(200);
      applyChartSize();
      resetPriceScale();
    }
    const setLine = (s, arr) => { if (s) try { s.setData(sanitizeLine(arr || [])); } catch (err) { try { s.setData([]); } catch (e2) { /* ignore */ } } };
    try {
      series.candles.applyOptions({ priceFormat: { type: "price", precision: prec, minMove: Math.pow(10, -prec) } });
      series.candles.setData(candles);
      const sid = (data.strategy && data.strategy.id) || "";
      const ovEarly = data.overlays || {};
      const isEmaCross = sid === "ema_cross";
      const fastP = Number((data.strategy && data.strategy.ema_cross_fast) || ovEarly.ema_cross_fast_period) || 9;
      const slowP = Number((data.strategy && data.strategy.ema_cross_slow) || ovEarly.ema_cross_slow_period) || 26;
      try { series.ema.applyOptions({ title: isEmaCross ? ("EMA" + fastP) : "EMA20" }); } catch (e1) {}
      try { series.ema50.applyOptions({ title: isEmaCross ? ("EMA" + slowP) : "EMA50", lastValueVisible: !!isEmaCross, lineWidth: isEmaCross ? 2 : 1 }); } catch (e2) {}
      setLine(series.ema, isEmaCross ? (ovEarly.ema_cross_fast || []) : (data.ema || []));
      syncEmaLegend(isEmaCross, fastP, slowP);
      setLine(series.chUpper, ch.valid ? ch.upper : []);
      setLine(series.chMid, ch.valid ? ch.mid : []);
      setLine(series.chLower, ch.valid ? ch.lower : []);
      const candleTimes = new Set(candles.map((c) => Number(c.time)));
      const railTime = (() => {
        const ext = ch.rail_arrows && ch.rail_arrows.time;
        const line = ch.upper || [];
        for (let i = line.length - 1; i >= 0; i--) {
          const t = Number(line[i].time);
          if (candleTimes.has(t)) return t;
        }
        return ext || (line.length ? Number(line[line.length - 1].time) : null);
      })();
      // 2026-12-08 UI：K 线只画小箭头；策略/时间/价格放悬停气泡（#chartBadgeTip）
      clearChartMarkerTips();
      bindChartMarkerHover();
      const strategyRole = (data.strategy && data.strategy.role) || ((data.strategy && ["macd_cross","ema_cross","ema120_daily"].indexOf(data.strategy.id) >= 0) ? "reference" : "direction");
      if (strategyRole === "reference") {
        // 对照页：后端已不返回买卖箭头；这里再兜底清空，避免旧缓存/旧字段画出独立方向
        data.markers = [];
        data.risk_lines = [];
        if (data.confluence) {
          data.confluence = { ...data.confluence, active: false, side: null, label: "", agree: [], against: [], summary: "指标仅对照，不定方向" };
        }
      }
      const opp = data.opportunity || null;
      const oppStatus = opp && opp.status;
      const oppDir = opp && (opp.direction || opp.trend_side);
      const oppSide = (oppDir === "多" || oppDir === "long") ? "long"
        : ((oppDir === "空" || oppDir === "short") ? "short" : null);
      const diagSide = (() => {
        const c = data.confluence || {};
        if (c.active) return c.side === "short" ? "short" : (c.side === "long" ? "long" : null);
        return null;
      })();
      const disagree = !!(oppSide && diagSide && oppSide !== diagSide);

      const oppBarSec = (() => {
        if (!opp) return null;
        if (opp.bar_time) {
          const p = parseBeijingBarTime(opp.bar_time);
          if (p != null) return p;
        }
        if (opp.time_label) {
          const p = parseBeijingBarTime(opp.time_label);
          if (p != null) return p;
        }
        return null;
      })();
      const oppCandle = findCandleNear(candles, oppBarSec, candleTimes);
      const oppMarkTime = oppCandle ? Number(oppCandle.time) : (oppBarSec != null && candleTimes.has(Number(oppBarSec)) ? Number(oppBarSec) : null);
      const oppPriceRaw = (opp && (opp.price != null ? opp.price : opp.price_label));
      const oppPriceLabel = (opp && opp.price_label != null && String(opp.price_label) !== "") ? String(opp.price_label)
        : (oppPriceRaw != null ? String(oppPriceRaw) : "无");
      const oppTimeLabel = (opp && (opp.time_label || (opp.bar_time ? (opp.bar_time + " 北京时间") : ""))) || "无";
      const oppGroups = ((opp && opp.hit_group_labels) || (opp && opp.hit_groups) || []).slice(0, 6);
      const g0 = (opp && opp.hit_groups && opp.hit_groups[0]) ? opp.hit_groups[0]
        : ((opp && opp.signal_tags && opp.signal_tags[0]) ? String(opp.signal_tags[0]).slice(0, 10) : "G1");

      // 通道轨末端只保留几何示意圆点（无方向），完整四道门箭头改画在机会所属 K 线
      if (series.chUpper.setMarkers || series.chLower.setMarkers) {
        let upperMarks = [];
        let lowerMarks = [];
        if (ch.valid && railTime) {
          const kind = ch.kind || "";
          const railBar = findCandleNear(candles, railTime, candleTimes);
          const railT = railBar ? Number(railBar.time) : Number(railTime);
          const railClose = railBar && railBar.close != null ? String(railBar.close) : "无";
          const railTlab = railBar ? formatBeijingParts(railBar.time) : "无";
          upperMarks = [{ time: railT, position: "aboveBar", color: "#868e96", shape: "circle", text: "" }];
          lowerMarks = [{ time: railT, position: "belowBar", color: "#868e96", shape: "circle", text: "" }];
          const railLines = [
            "来源：通道几何示意（非下单）",
            kind ? ("通道：" + kind) : "通道",
            kind === "下降" ? "下降通道下轨不默认开多" : "仅轨线位置示意",
            "时间 " + railTlab,
            "收盘价 " + railClose,
          ];
          const railValueAt = (arr, t) => {
            const pts = arr || [];
            const exact = pts.find((p) => Number(p.time) === Number(t));
            if (exact && Number.isFinite(Number(exact.value))) return Number(exact.value);
            let best = null, bestD = Infinity;
            for (const p of pts) {
              const d = Math.abs(Number(p.time) - Number(t));
              if (d < bestD && Number.isFinite(Number(p.value))) { bestD = d; best = Number(p.value); }
            }
            return best;
          };
          const upperPx = railValueAt(ch.upper, railT);
          const lowerPx = railValueAt(ch.lower, railT);
          if (upperPx != null) {
            pushChartMarkerTip({
              time: railT,
              price: railBar ? railBar.close : null,
              source: "通道几何",
              side: null,
              verdict: "通道上轨·示意",
              lines: railLines,
              seriesKey: "chUpper",
              position: "aboveBar",
              anchorPrice: upperPx,
              stackIndex: 0,
            });
          }
          if (lowerPx != null) {
            pushChartMarkerTip({
              time: railT,
              price: railBar ? railBar.close : null,
              source: "通道几何",
              side: null,
              verdict: "通道下轨·示意",
              lines: railLines,
              seriesKey: "chLower",
              position: "belowBar",
              anchorPrice: lowerPx,
              stackIndex: 0,
            });
          }
        }
        if (series.chUpper.setMarkers) series.chUpper.setMarkers(upperMarks);
        if (series.chLower.setMarkers) series.chLower.setMarkers(lowerMarks);
      }

      const alts = data.channels || [];
      (series.altChannels || []).forEach((pair, i) => {
        const ac = alts[i] && alts[i].valid ? alts[i] : null;
        setLine(pair.upper, ac ? ac.upper : []);
        setLine(pair.mid, ac ? ac.mid : []);
        setLine(pair.lower, ac ? ac.lower : []);
      });
      const guides = data.guides || [];
      const srs = guides.filter((g) => g.kind === "sr");
      const trends = guides.filter((g) => g.kind === "trend");
      (series.guidesSr || []).forEach((s, i) => setLine(s, srs[i] ? srs[i].line : []));
      (series.guidesTrend || []).forEach((s, i) => setLine(s, trends[i] ? trends[i].line : []));
      setLine(series.boxTop, box.valid ? box.top_line : []);
      setLine(series.boxBot, box.valid ? box.bottom_line : []);

      const marks = (data.markers || []).filter((m) => m && candleTimes.has(Number(m.time))).map((m) => {
        const mk = { ...m, time: Number(m.time), text: "" };
        const bar = candles.find((c) => Number(c.time) === Number(mk.time));
        const tStr = bar ? formatBeijingParts(bar.time) : "无";
        const px = bar ? (bar.close != null ? bar.close : (bar.open != null ? bar.open : null)) : null;
        const pStr = px == null ? "无" : String(px);
        const raw = String(m.text || "");
        let verdict = raw || "信号";
        let source = "趋势通道内交易信号";
        let side = null;
        if (/多策略共振|诊断/.test(raw)) {
          const shortSide = /卖|空|偏空/.test(raw);
          side = shortSide ? "short" : "long";
          verdict = "诊断·策略同向" + (shortSide ? "偏空" : "偏多");
          mk.color = shortSide ? "#f03e5e" : "#0ca678";
          mk.shape = shortSide ? "arrowDown" : "arrowUp";
          mk.position = shortSide ? "aboveBar" : "belowBar";
        } else if (/卖|空/.test(raw)) {
          side = "short";
          verdict = /强烈/.test(raw) ? "卖·强烈" : "卖";
          mk.color = mk.color || "#f03e5e";
          mk.shape = "arrowDown";
          mk.position = "aboveBar";
        } else if (/买|多/.test(raw)) {
          side = "long";
          verdict = /强烈/.test(raw) ? "买·强烈" : "买";
          mk.color = mk.color || "#0ca678";
          mk.shape = "arrowUp";
          mk.position = "belowBar";
        }
        const lines = [
          "来源：趋势通道内交易信号（旧通道/箱体规则，仅诊断展示）",
          "标记：" + (raw || verdict),
          "时间 " + tStr,
          "收盘价 " + pStr,
        ];
        if (disagree && oppSide && side && side !== oppSide) {
          lines.push("注意：与当前图上的四道门方向不一致（两套逻辑并存）");
        }
        const pos = mk.position || (side === "short" ? "aboveBar" : "belowBar");
        const anchorPrice = pos === "belowBar"
          ? (bar && bar.low != null ? Number(bar.low) : px)
          : (pos === "inBar" ? px : (bar && bar.high != null ? Number(bar.high) : px));
        pushChartMarkerTip({
          time: mk.time, price: px, source, side, verdict, lines,
          seriesKey: "candles", position: pos, anchorPrice, stackIndex: 0,
        });
        return mk;
      });

      const stLabel = structureStateLabel(ch);
      const brkTime = ch.breakout_time || (channelBreakoutInfo(ch, candles, data.atr) || {}).time;
      if (ch.break_state && brkTime && candleTimes.has(Number(brkTime))) {
        const up = ch.breakout === "up";
        const txt = stLabel === "有效" ? "突破待回踩" : stLabel;
        const mk = {
          time: Number(brkTime),
          position: up ? "aboveBar" : "belowBar",
          color: stLabel === "真拐点" ? (up ? "#12b886" : "#f03e5e") : (stLabel === "假突破" ? "#8b90a0" : "#d4a017"),
          shape: up ? "arrowUp" : "arrowDown",
          text: "",
        };
        const bar = candles.find((c) => Number(c.time) === Number(mk.time));
        marks.push(mk);
        const stPos = mk.position || (up ? "aboveBar" : "belowBar");
        const stAnchor = stPos === "belowBar"
          ? (bar && bar.low != null ? Number(bar.low) : (bar ? bar.close : null))
          : (bar && bar.high != null ? Number(bar.high) : (bar ? bar.close : null));
        pushChartMarkerTip({
          time: mk.time,
          price: bar ? bar.close : null,
          source: "结构",
          side: null,
          verdict: txt,
          lines: [
            "来源：通道/箱体结构状态",
            "状态：" + txt,
            "时间 " + (bar ? formatBeijingParts(bar.time) : "无"),
            "收盘价 " + (bar && bar.close != null ? String(bar.close) : "无"),
          ],
          seriesKey: "candles",
          position: stPos,
          anchorPrice: stAnchor,
          stackIndex: 0,
        });
      }

      // 四道门：落在机会所属 K 线（不是轨末端未来点）
      if (opp && oppMarkTime != null && candleTimes.has(Number(oppMarkTime))) {
        const st = String(oppStatus || "等");
        const isTrade = st === "可交易机会" || st === "机会靠近";
        const isNeutral = st === "有分歧" || st === "等";
        if (isTrade || isNeutral) {
          let shape = "circle";
          let color = "#9aa3b2";
          let position = "aboveBar";
          let side = null;
          if (isTrade) {
            side = oppSide;
            if (oppSide === "long") { shape = "arrowUp"; color = st === "可交易机会" ? "#0ca678" : "#d99a1e"; position = "belowBar"; }
            else if (oppSide === "short") { shape = "arrowDown"; color = st === "可交易机会" ? "#e03147" : "#d99a1e"; position = "aboveBar"; }
            else { shape = "circle"; color = "#d99a1e"; position = "aboveBar"; }
          } else {
            // 有分歧 / 等：中性圆点，不选边
            shape = "circle";
            color = st === "有分歧" ? "#8b5cf6" : "#9aa3b2";
            position = "aboveBar";
            side = null;
          }
          marks.push({ time: Number(oppMarkTime), position, color, shape, text: "" });
          const lines = [
            "来源：四道门",
            "状态：" + st,
            side ? ("方向：" + (side === "long" ? "多" : "空")) : (isNeutral ? "方向：不选边" : "方向：无"),
            "策略组：" + (oppGroups.length ? oppGroups.join(" · ") : g0),
            "时间 " + oppTimeLabel,
            "价格 " + oppPriceLabel,
          ];
          if (opp && opp.why) lines.push(String(opp.why).slice(0, 160));
          if (disagree) lines.push("注意：与趋势通道内交易信号（诊断）方向不一致（两套逻辑并存）");
          const oppBar = candles.find((c) => Number(c.time) === Number(oppMarkTime)) || oppCandle;
          const oppAnchor = position === "belowBar"
            ? (oppBar && oppBar.low != null ? Number(oppBar.low) : oppPriceRaw)
            : (oppBar && oppBar.high != null ? Number(oppBar.high) : oppPriceRaw);
          pushChartMarkerTip({
            time: Number(oppMarkTime),
            price: oppPriceRaw,
            source: "四道门",
            side,
            verdict: "四道门·" + st,
            lines,
            seriesKey: "candles",
            position,
            anchorPrice: oppAnchor,
            stackIndex: 0,
          });
        }
      }

      const stackCount = new Map();
      chartMarkerTips.forEach((tip) => {
        const key = [tip.seriesKey || "candles", Number(tip.time), tip.position || "aboveBar"].join("|");
        const idx = stackCount.get(key) || 0;
        tip.stackIndex = idx;
        stackCount.set(key, idx + 1);
      });
      series.candles.setMarkers(marks);
      const ov = data.overlays || {};
      setOverlay(series.ema50, isEmaCross ? (ov.ema_cross_slow || []) : ov.ema50);
      setOverlay(series.ema200, ov.ema200);
      setOverlay(series.bandUpper, ov.band_upper);
      setOverlay(series.bandMid, ov.band_mid);
      setOverlay(series.bandLower, ov.band_lower);
      setOverlay(series.stLine, ov.supertrend);
      setOverlay(series.ema120, ov.ema120);
      setOverlay(series.ema120d, ov.ema120d);
      setOverlay(series.ema120High, ov.ema120_high);
      applyFarOverlayAutoscale(series.ema120d, ov.ema120d, candles);
      applyFarOverlayAutoscale(series.ema120High, ov.ema120_high, candles);
      applyRiskLines(data.risk_lines || []);
      series.macdHist.setData(sanitizeLine(data.macd_hist || []));
      setLine(series.dif, data.dif);
      setLine(series.dea, data.dea);
    } catch (err) {
      console.warn("renderChart", err);
    }
    if (!same) {
      resetChartView(candles.length);
    } else if (!visibleRangeOk(klineChart, candles.length)) {
      resetChartView(candles.length);
    }
    const marketCn = data.market_cn || MARKET_CN[data.market] || data.market;
    const intervalCn = data.interval_cn || INTERVAL_CN[data.interval] || data.interval;
    $("chartTitle").textContent = `${data.symbol} ${marketCn} · ${intervalCn}`;
    paintOiBadge(data.symbol);
    if (data && data.confluence) data.confluence = sanitizeConfluence(data.confluence);
    renderResonanceBadge(data);
    renderEma120Badge(data);
    renderChannelBadge(data);
    const st = data.strategy || {};
    const latest = st.latest;
    let foot = channelFoot(ch, box);
    if (st.name) {
      const evn = st.event_count != null ? (" · " + st.event_count + " 个已收盘买卖点") : "";
      foot = (st.name + evn + "  ·  ") + foot;
      if (latest && latest.reason) foot += "  ·  最近：" + (latest.side === "long" ? "买" : "卖") + " " + latest.reason;
    }
    setChartFoot(foot, "quiet");
    try { window.__deskChartMeta = { symbol: data.symbol, market: data.market, interval: data.interval, market_cn: marketCn, interval_cn: intervalCn, n: candles.length, last: candles.length ? candles[candles.length - 1] : null }; } catch (e) {}
    if ($("strategyNote")) {
      $("strategyNote").hidden = true;
      $("strategyNote").textContent = "";
    }
    if ($("strategyTip") && !$("strategyTip").hidden) {
      fillStrategyTip();
      if (strategyTipAnchor) placeStrategyTip(strategyTipAnchor);
    }
    sendWatch();
  }

  function sanitizeLine(arr) {
    const out = [];
    let lastT = null;
    (arr || []).forEach((p) => {
      if (!p) return;
      const t = Number(p.time);
      if (!Number.isFinite(t)) return;
      const point = { ...p, time: t };
      if (point.value != null && !Number.isFinite(Number(point.value))) return;
      if (lastT != null && t < lastT) return;
      if (lastT === t) { out[out.length - 1] = point; return; }
      out.push(point);
      lastT = t;
    });
    return out;
  }

  function sanitizeCandles(arr) {
    const out = [];
    let lastT = null;
    (arr || []).forEach((p) => {
      if (!p) return;
      const t = Number(p.time);
      const o = Number(p.open), h = Number(p.high), l = Number(p.low), c = Number(p.close);
      if (!Number.isFinite(t) || !Number.isFinite(c)) return;
      const point = { time: t, open: o, high: h, low: l, close: c };
      if (lastT != null && t < lastT) return;
      if (lastT === t) { out[out.length - 1] = point; return; }
      out.push(point);
      lastT = t;
    });
    return out;
  }

  // Phase A：1m/5m/30m 只用于看图；扫描/信号仍只用 config intervals（15m/1h/4h/1d）。
  // 2026-12-08 21:46 店小二：剔除 1 分钟级别——K 线周期切换不再提供 1m（仅展示层）。
  const HIDDEN_DISPLAY_INTERVALS = ["1m"];
  const VIEW_ONLY_INTERVALS = ["5m", "30m"];
  const INTERVAL_ORDER = ["5m", "15m", "30m", "1h", "4h", "1d"];
  function buildIntervalTabs(scanIntervals) {
    const base = ((scanIntervals && scanIntervals.length) ? scanIntervals.slice() : ["15m", "1h", "4h", "1d"])
      .filter((iv) => !HIDDEN_DISPLAY_INTERVALS.includes(iv));
    const intervals = [...new Set([...base, ...VIEW_ONLY_INTERVALS])].filter((iv) => !HIDDEN_DISPLAY_INTERVALS.includes(iv)).sort((a, b) => {
      const ia = INTERVAL_ORDER.indexOf(a), ib = INTERVAL_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
    });
    const intEl = $("intervalTabs");
    if (intEl.dataset.intervals === intervals.join(",")) return;
    intEl.innerHTML = "";
    intervals.forEach((iv) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const viewOnly = VIEW_ONLY_INTERVALS.includes(iv) && !base.includes(iv);
      btn.textContent = (INTERVAL_CN[iv] || iv);
      if (viewOnly) { btn.classList.add("view-only-iv"); btn.title = "仅看图：此周期不参与扫描与信号"; }
      btn.dataset.interval = iv;
      btn.addEventListener("click", () => { ui.interval = iv; highlightTabs(); loadChart(); });
      intEl.appendChild(btn);
    });
    intEl.dataset.intervals = (intervals || []).join(",");
    if (HIDDEN_DISPLAY_INTERVALS.includes(ui.interval)) ui.interval = intervals.includes("5m") ? "5m" : (intervals[0] || "15m");
    if (!intervals.includes(ui.interval) && intervals.length) ui.interval = intervals[0];
  }

  function highlightTabs() {
    document.querySelectorAll("#intervalTabs button").forEach((b) => b.classList.toggle("is-on", b.dataset.interval === ui.interval));
    document.querySelectorAll(".market-switch button").forEach((b) => b.classList.toggle("is-on", b.dataset.market === ui.market));
    document.querySelectorAll(".cat-switch button").forEach((b) => b.classList.toggle("is-on", b.dataset.cat === ui.category));
    document.querySelectorAll("#symbolList .sym-item").forEach((b) => b.classList.toggle("is-on", b.dataset.symbol === ui.symbol));
  }

  function quoteRec(symbol, market) {
    const bag = (liveQuotes && liveQuotes.prices) || {};
    const rec = bag[`${symbol}|${market}`];
    if (rec == null) return null;
    if (typeof rec === "number") return { price: rec };
    return rec;
  }

  function priceOf(symbol, markets) {
    for (const m of markets || ["spot", "futures_um"]) {
      const rec = quoteRec(symbol, m);
      if (rec && rec.price != null) return rec.price;
    }
    const prices = (lastState && lastState.prices) || {};
    for (const m of markets || ["spot", "futures_um"]) {
      const v = prices[`${symbol}|${m}`];
      if (v != null && typeof v === "object" && v.price != null) return v.price;
      if (v != null && typeof v !== "object") return v;
    }
    return null;
  }

  function positionsFor(symbol) {
    const pack = (lastState && lastState.positions) || {};
    const items = pack.items || [];
    const market = ui.market;
    const sides = new Set();
    const labels = [];
    items.forEach((p) => {
      if (!p || p.symbol !== symbol) return;
      if (!SHOW_SPOT_MARKET && isSpotRow(p)) return;
      if (market !== "all" && p.market !== market) return;
      if (p.side === "long" || p.side === "short") sides.add(p.side);
      const src = p.source === "test" ? "测试" : (p.source === "paper" ? "纸面" : "只读");
      const sideCn = p.side === "short" ? "空" : "多";
      labels.push(`<span class="pos-pill ${p.side}${p.source === "test" ? " test" : ""}">${sideCn}·${src}</span>`);
    });
    return { sides, pills: labels.join("") };
  }

  function signalMarksFor(symbol) {
    const buyIds = new Set();
    const sellIds = new Set();
    const buyNames = [];
    const sellNames = [];
    const rows = ((lastState && lastState.signals) || []).filter((sig) => {
      if (!sig || sig.symbol !== symbol) return false;
      if (ui.market !== "all" && sig.market !== ui.market) return false;
      return true;
    });
    const remember = (set, names, id, name) => {
      if (!id || set.has(id)) return;
      set.add(id);
      if (name) names.push(name);
    };
    rows.forEach((sig) => {
      const conf = confluenceOf(sig);
      if (conf.active && (conf.agree || []).length) {
        (conf.agree || []).forEach((v) => {
          const id = v.id || v.short || v.name;
          const name = v.short || v.name || id;
          if (conf.side === "short") remember(sellIds, sellNames, id, name);
          else remember(buyIds, buyNames, id, name);
        });
        return;
      }
      if (sig.suppressed) return;
      const act = String(sig.action || "");
      const isBuy = act.indexOf("该买") >= 0 || act.indexOf("共振买") >= 0;
      const isSell = act.indexOf("该卖") >= 0 || act.indexOf("共振卖") >= 0;
      if (isBuy) remember(buyIds, buyNames, "solo-buy", "单策略买入");
      if (isSell) remember(sellIds, sellNames, "solo-sell", "单策略卖出");
    });
    return { buy: buyIds.size, sell: sellIds.size, buyNames, sellNames };
  }
  // t1887 暂时不在左侧列表画买入/卖出三角（同一标的常同时有涨有跌）。改 true 即可恢复，不删策略逻辑。
  const SHOW_LIST_SIGNAL_MARKS = false;
  // t1897 面板只看合约。改 true 即可恢复顶部「全部/现货」入口与现货标的；后端现货拉取未删。
  const SHOW_SPOT_MARKET = false;
  function applySpotMarketGate() {
    document.documentElement.classList.toggle("hide-spot-market", !SHOW_SPOT_MARKET);
    if (!SHOW_SPOT_MARKET) {
      ui.market = "futures_um";
      ui.chartMarket = "futures_um";
    }
  }
  function isSpotRow(x) {
    if (!x) return false;
    return x.market === "spot" || x.market_cn === "现货";
  }
  function renderSignalMarks(marks) {
    if (!SHOW_LIST_SIGNAL_MARKS) return "";
    if (!marks || (!marks.buy && !marks.sell)) return "";
    const buys = new Array(marks.buy).fill('<span class="sig-buy" aria-hidden="true">▲</span>').join("");
    const sells = new Array(marks.sell).fill('<span class="sig-sell" aria-hidden="true">▼</span>').join("");
    const tip = [];
    if (marks.buy) tip.push("买入 " + marks.buy + " 个策略" + (marks.buyNames && marks.buyNames.length ? "（" + marks.buyNames.join("、") + "）" : ""));
    if (marks.sell) tip.push("卖出 " + marks.sell + " 个策略" + (marks.sellNames && marks.sellNames.length ? "（" + marks.sellNames.join("、") + "）" : ""));
    return `<span class="sym-signals" title="${escapeHtml(tip.join("；"))}">${buys}${sells ? (buys ? " " : "") + sells : ""}</span>`;
  }


  // —— OI 异动盯盘（只读；不参与开平仓）——
  let oiWatch = { ts: 0, items: {}, alerts: [], thresholds: { "5m": 0.02, "15m": 0.05, "1h": 0.08 }, error: null };
  let oiInflight = false;
  const OI_POLL_MS = 60 * 1000;
  function oiRow(symbol) {
    const sym = String(symbol || "").toUpperCase();
    return (oiWatch.items && oiWatch.items[sym]) || null;
  }
  function oiFmtPct(pct) {
    if (pct === null || pct === undefined || !Number.isFinite(Number(pct))) return "—";
    const n = Number(pct);
    const sign = n >= 0 ? "+" : "";
    return sign + (n * 100).toFixed(2) + "%";
  }
  function oiFmtVal(v) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "—";
    const n = Number(v);
    const abs = Math.abs(n);
    const sign = n < 0 ? "-" : "";
    if (abs >= 1e9) return sign + (abs / 1e9).toFixed(2) + "B";
    if (abs >= 1e6) return sign + (abs / 1e6).toFixed(2) + "M";
    if (abs >= 1e3) return sign + (abs / 1e3).toFixed(1) + "K";
    return sign + abs.toFixed(2);
  }
  function oiDominantPct(row) {
    if (!row || !row.chg) return null;
    let best = null;
    (row.alert_periods || ["5m", "15m", "1h"]).forEach((p) => {
      const slot = row.chg[p];
      if (!slot || slot.pct == null || !Number.isFinite(Number(slot.pct))) return;
      const n = Number(slot.pct);
      if (best == null || Math.abs(n) > Math.abs(best)) best = n;
    });
    if (best != null) return best;
    ["5m", "15m", "1h"].forEach((p) => {
      const slot = row.chg[p];
      if (!slot || slot.pct == null || !Number.isFinite(Number(slot.pct))) return;
      const n = Number(slot.pct);
      if (best == null || Math.abs(n) > Math.abs(best)) best = n;
    });
    return best;
  }
  function oiPillHtml(symbol) {
    const row = oiRow(symbol);
    if (!row) return "";
    if (!row.ok && !row.alert) return "";
    if (!row.alert) return "";
    const pct = oiDominantPct(row);
    const dir = pct == null ? "" : (pct >= 0 ? " up" : " down");
    const tip = [];
    tip.push(row.label || "OI 异动");
    ["5m", "15m", "1h"].forEach((p) => {
      const slot = (row.chg || {})[p] || {};
      tip.push(p + " " + oiFmtPct(slot.pct) + (slot.alert ? "!" : ""));
    });
    if (row.oi_value != null) tip.push("名义 " + oiFmtVal(row.oi_value) + " USDT");
    const text = row.short_label || row.label || "OI异动";
    return `<span class="oi-pill${dir}" title="${escapeHtml(tip.join(" · "))}">${escapeHtml(text)}</span>`;
  }
  function oiCellHtml(symbol) {
    const row = oiRow(symbol);
    if (!row) return `<span class="oi-cell muted">暂无数据</span>`;
    if (!row.ok) return `<span class="oi-cell muted">${escapeHtml(row.note || "暂无数据")}</span>`;
    const parts = [];
    ["5m", "15m", "1h"].forEach((p) => {
      const slot = (row.chg || {})[p] || {};
      if (slot.pct == null) return;
      parts.push(p + oiFmtPct(slot.pct));
    });
    const pct = oiDominantPct(row);
    let cls = "oi-cell";
    if (row.alert) cls += " alert";
    if (pct != null) cls += pct >= 0 ? " up" : " down";
    const text = row.alert ? (row.short_label || parts.join(" ")) : (parts.join(" ") || "平稳");
    const tip = [];
    if (row.oi != null) tip.push("OI " + oiFmtVal(row.oi));
    if (row.oi_value != null) tip.push("名义 " + oiFmtVal(row.oi_value) + " USDT");
    tip.push(parts.join(" · ") || "");
    return `<span class="${cls}" title="${escapeHtml(tip.filter(Boolean).join(" · "))}">${escapeHtml(text)}</span>`;
  }
  function paintOiBadge(symbol) {
    const el = $("oiBadge");
    if (!el) return;
    const row = oiRow(symbol);
    if (!row) {
      el.hidden = true;
      el.textContent = "";
      el.className = "oi-badge";
      return;
    }
    if (!row.ok) {
      // OI 拉取失败（如 fapi 418 限流）时直接隐藏，不在主图上方贴报错信息
      el.hidden = true;
      el.textContent = "";
      el.className = "oi-badge";
      return;
    }
    const parts = [];
    ["5m", "15m", "1h"].forEach((p) => {
      const slot = (row.chg || {})[p] || {};
      if (slot.pct == null) return;
      parts.push(p + " " + oiFmtPct(slot.pct) + (slot.alert ? "!" : ""));
    });
    const pct = oiDominantPct(row);
    let cls = "oi-badge";
    if (row.alert) cls += " alert";
    if (pct != null) cls += pct >= 0 ? " up" : " down";
    const title = row.alert ? "OI 异动" : "OI";
    const sub = [];
    if (row.oi_value != null) sub.push("名义 " + oiFmtVal(row.oi_value));
    if (parts.length) sub.push(parts.join(" · "));
    el.hidden = false;
    el.className = cls;
    el.innerHTML = `<span class="oi-title">${escapeHtml(title)}</span><span class="oi-sub">${escapeHtml(sub.join(" · ") || "平稳")}</span>`;
    el.title = (row.label || title) + (row.oi != null ? (" · 数量 " + oiFmtVal(row.oi)) : "");
  }
  function applyOiPayload(data) {
    if (!data || typeof data !== "object") return;
    oiWatch = {
      ts: Date.now(),
      items: data.items || {},
      alerts: data.alerts || [],
      thresholds: data.thresholds || oiWatch.thresholds,
      error: data.error || null,
    };
    // 刷新列表里的异动标签与当前图角标；持仓抽屉打开时重绘 OI 列。
    try { renderSymbolList(); } catch (e) {}
    try { paintOiBadge(ui.symbol); } catch (e) {}
    if (positionsDrawerOpen()) {
      try {
        renderPosRows($("realPosBody"), lastRealPositions || [], "real");
        renderPosRows($("localPosBody"), liveMarkedLocalRows(lastLocalPositions || []), "local");
      } catch (e) {}
    }
  }
  async function refreshOiWatch(force) {
    if (oiInflight) return;
    if (!force && oiWatch.ts && (Date.now() - oiWatch.ts) < OI_POLL_MS && Object.keys(oiWatch.items || {}).length) {
      paintOiBadge(ui.symbol);
      return;
    }
    oiInflight = true;
    try {
      const res = await fetch("/api/oi", { cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      applyOiPayload(data);
    } catch (err) {
      // 保留上次成功缓存；无缓存时角标显示暂无数据。
      if (!Object.keys(oiWatch.items || {}).length) paintOiBadge(ui.symbol);
    } finally {
      oiInflight = false;
    }
  }

  const VOL24_KEY = "gbt.desk.futVol24";
  const VOL24_TTL_MS = 60 * 1000;
  let futVol24 = { ts: 0, map: {}, source: "" };
  try {
    const cached = JSON.parse(localStorage.getItem(VOL24_KEY) || "null");
    if (cached && cached.map && typeof cached.map === "object") {
      futVol24 = { ts: Number(cached.ts) || 0, map: cached.map, source: cached.source || "cache" };
    }
  } catch (err) { /* 忽略坏缓存，后面再向公开接口拉取 */ }
  function vol24Score(symbol) {
    const rec = futVol24.map[String(symbol || "").toUpperCase()];
    if (!rec) return -1;
    const qv = Number(rec.quoteVolume);
    if (Number.isFinite(qv) && qv > 0) return qv;
    const vol = Number(rec.volume);
    return Number.isFinite(vol) ? vol : -1;
  }
  function sortRowsByVolume(rows) {
    return rows.slice().sort((a, b) => {
      const dv = vol24Score(b.symbol) - vol24Score(a.symbol);
      if (dv) return dv;
      return String(a.symbol || "").localeCompare(String(b.symbol || ""));
    });
  }
  let vol24Inflight = false;
  async function refreshFuturesVolume24(force) {
    if (vol24Inflight) return;
    if (!force && futVol24.ts && (Date.now() - futVol24.ts) < VOL24_TTL_MS && Object.keys(futVol24.map).length) return;
    vol24Inflight = true;
    try {
      const res = await fetch("/api/ticker24h?market=futures_um", { cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      const items = (data && data.items) || {};
      const map = {};
      Object.keys(items).forEach((sym) => {
        const rec = items[sym] || {};
        map[String(sym).toUpperCase()] = { quoteVolume: rec.quoteVolume, volume: rec.volume };
      });
      if (!Object.keys(map).length) return;
      futVol24 = { ts: Date.now(), map: map, source: data.source || "api" };
      try { localStorage.setItem(VOL24_KEY, JSON.stringify(futVol24)); } catch (err) { /* ignore quota */ }
      renderSymbolList();
    } catch (err) {
      // 保留上次成功缓存，不用假数据填。
    } finally {
      vol24Inflight = false;
    }
  }

  let symbolListSig = "";
  // RWA 视图默认展示扫描名单内 TOP 30（实时行情与信号），可一键切换浏览币安全量 RWA 只读目录
  const rwaCatalog = { items: [], ts: 0, loading: false, error: "", meta: null, showFullDir: false };
  function rwaRows() {
    return (rwaCatalog.items || []).map((x) => ({
      symbol: x.symbol,
      name: x.name || x.symbol.replace("USDT", ""),
      category: "rwa",
      category_cn: "RWA",
      subtype_cn: x.subtype_cn || "",
      markets: ["futures_um"],
      note: x.in_desk_universe ? "已在扫描名单" : "",
    }));
  }
  function renderRwaNote() {
    const el = $("rwaNote");
    if (!el) return;
    if (ui.category !== "tradfi") { el.hidden = true; return; }
    el.hidden = false;
    const m = rwaCatalog.meta || {};
    const subs = m.subtype_counts ? Object.entries(m.subtype_counts).map(([k, v]) => `${k}${v}`).join(" · ") : "";
    const modeText = rwaCatalog.showFullDir
      ? (rwaCatalog.error && !(rwaCatalog.items || []).length
          ? `全量目录拉取失败：${rwaCatalog.error}`
          : `全量 RWA 只读目录 ${m.count || (rwaCatalog.items || []).length} 个${subs ? "（" + subs + "）" : ""}`)
      : `RWA 实时扫描 TOP 30（美股/ETF/黄金等）`;
    const btnText = rwaCatalog.showFullDir ? "返回 TOP 30" : "浏览全量目录";
    el.innerHTML = `<span>${modeText}</span> <button type="button" id="btnRwaDirToggle" class="rwa-ai-btn" style="margin-left:6px">${btnText}</button>`;
    const btn = $("btnRwaDirToggle");
    if (btn) {
      btn.addEventListener("click", () => {
        rwaCatalog.showFullDir = !rwaCatalog.showFullDir;
        if (rwaCatalog.showFullDir) loadRwaCatalog(false);
        renderRwaNote();
        renderSymbolList();
      });
    }
  }
  async function loadRwaCatalog(force) {
    if (rwaCatalog.loading) return;
    if (!force && rwaCatalog.ts && Date.now() - rwaCatalog.ts < 10 * 60 * 1000) { renderRwaNote(); return; }
    rwaCatalog.loading = true;
    try {
      const res = await fetch("/api/rwa", { cache: "no-store" });
      const data = await res.json();
      rwaCatalog.items = Array.isArray(data.items) ? data.items : [];
      rwaCatalog.meta = data;
      rwaCatalog.error = data.ok === false ? (data.error || "未知错误") : "";
      rwaCatalog.ts = Date.now();
    } catch (err) {
      rwaCatalog.error = String(err && err.message ? err.message : err);
    } finally {
      rwaCatalog.loading = false;
    }
    renderRwaNote();
    if (ui.category === "tradfi" && rwaCatalog.showFullDir) renderSymbolList();
  }

  // 2026-12-11：美股/RWA 策略提示面板（默认仅展示有买点/接近买点/有建议仓位的重点标的，不刷屏）
  const rwaAiState = { data: null, ts: 0, loading: false, error: "", collapsed: false, showAll: false };
  function renderRwaAiPanel() {
    const panel = $("rwaAiPanel");
    if (!panel) return;
    const show = ui.category === "tradfi";
    panel.hidden = !show;
    if (!show) return;
    const advEl = $("rwaAiAdvice");
    const sumEl = $("rwaAiSummary");
    const listEl = $("rwaAiList");
    const togEl = $("btnRwaAiToggle");
    const allEl = $("btnRwaAiAll");
    if (togEl) togEl.textContent = rwaAiState.collapsed ? "展开" : "收起";
    if (allEl) allEl.textContent = rwaAiState.showAll ? "仅看重点" : "看全部";
    if (listEl) listEl.hidden = rwaAiState.collapsed;
    if (rwaAiState.loading && !rwaAiState.data) {
      if (advEl) { advEl.className = "rwa-ai-advice"; advEl.textContent = "正在评估美股/RWA 市场状态与 RSI-2 买点…"; }
      if (sumEl) sumEl.innerHTML = "";
      if (listEl) listEl.innerHTML = "";
      return;
    }
    const d = rwaAiState.data;
    if (rwaAiState.error || !d || d.ok === false) {
      if (advEl) { advEl.className = "rwa-ai-advice is-bear"; advEl.textContent = `策略评估加载失败：${rwaAiState.error || (d && d.error) || "未知错误"}`; }
      if (sumEl) sumEl.innerHTML = "";
      if (listEl) listEl.innerHTML = "";
      return;
    }
    const items = Array.isArray(d.items) ? d.items : [];
    const expPct = ((Number(d.total_exposure_ensemble) || 0) * 100).toFixed(1);
    const cashPct = ((Number(d.cash_weight) || 0) * 100).toFixed(1);
    const triggers = Number(d.trigger_count || 0);
    const regime = d.regime || "bear";
    if (advEl) {
      advEl.className = `rwa-ai-advice is-${regime}`;
      advEl.textContent = d.advice || "美股/RWA 策略状态已更新";
    }
    if (sumEl) {
      sumEl.innerHTML =
        `<span>AI仓位 <b>${expPct}%</b></span>` +
        `<span>现金 <b>${cashPct}%</b></span>` +
        `<span>买点 <b class="${triggers > 0 ? "is-buy" : ""}">${triggers}</b></span>` +
        `<span class="muted">${d.as_of || "—"}</span>`;
    }
    if (!listEl || rwaAiState.collapsed) return;
    // 默认仅展示有行动意义的标的（触发买点 / 接近买点 / AI 推荐仓位 > 0），避免 15 个空头观望刷屏
    const focused = items.filter((it) =>
      it.pb_signal === "极度超卖买点" ||
      it.pb_signal === "触发回踩买点" ||
      it.pb_signal === "接近买点" ||
      (Number(it.weight_ensemble) || 0) > 0
    );
    const visible = rwaAiState.showAll ? items : focused;
    if (!visible.length) {
      listEl.innerHTML = `<div class="rwa-ai-empty">当前无触发买点或推荐持仓（${items.length} 个标的均处于观望/空头避险期，点右上角「看全部」可查明细）</div>`;
      return;
    }
    listEl.innerHTML = visible.map((it) => {
      const name = String(it.symbol || "").replace("USDT", "");
      const score = it.ai_score != null ? Number(it.ai_score).toFixed(1) : "—";
      const wPct = ((Number(it.weight_ensemble) || 0) * 100).toFixed(1);
      const isBuy = it.pb_signal === "触发回踩买点" || it.pb_signal === "极度超卖买点";
      const isNear = it.pb_signal === "接近买点";
      const isWatch = it.pb_signal === "顺势观察";
      const isBlocked = it.pb_signal === "风控拦截";
      const cls = isBuy ? "rwa-ai-pill is-buy" : (isNear || isWatch ? "rwa-ai-pill is-watch" : (isBlocked ? "rwa-ai-pill is-warn" : "rwa-ai-pill is-off"));
      const label = it.pb_signal === "极度超卖买点"
        ? "极度超卖·可加码"
        : (isBuy ? "RSI-2买点" : (isNear ? `接近买点·R2:${it.rsi2 ?? "—"}` : (isBlocked ? "风控拦截" : (isWatch ? "顺势观察" : "空头观望"))));
      const tip = isBuy
        ? `${it.pb_signal} · 现价 ${it.price} · 建议止损 ${it.pb_stop ?? "—"} · 目标站上MA5 ${it.pb_exit_ma5 ?? "—"}`
        : (isBlocked
          ? `${it.risk_reason} · 现价 ${it.price}`
          : `现价 ${it.price} · 20日 ${it.ret_20d_pct >= 0 ? "+" : ""}${it.ret_20d_pct}% · 60日 ${it.ret_60d_pct >= 0 ? "+" : ""}${it.ret_60d_pct}% · RSI(2)=${it.rsi2 ?? "—"} · MA5=${it.pb_exit_ma5 ?? "—"}`);
      return `<button type="button" class="rwa-ai-row${isBuy ? " is-trigger" : ""}" data-rwa-sym="${it.symbol}" title="${tip}">` +
        `<span class="rwa-ai-sym">${name}</span>` +
        `<span class="rwa-ai-sc" title="Walk-Forward AI 评分 (0-100)">AI ${score}</span>` +
        `<span class="rwa-ai-wt" title="双动量+AI 融合目标仓位">${wPct}%</span>` +
        `<span class="${cls}">${label}</span>` +
        `</button>`;
    }).join("");
    listEl.querySelectorAll(".rwa-ai-row").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sym = btn.getAttribute("data-rwa-sym");
        if (!sym) return;
        ui.symbol = sym;
        ui.chartMarket = "futures_um";
        highlightTabs();
        renderSymbolList();
        loadChart();
      });
    });
  }
  async function loadRwaAi(force) {
    if (rwaAiState.loading) return;
    if (!force && rwaAiState.ts && Date.now() - rwaAiState.ts < 10 * 60 * 1000) {
      renderRwaAiPanel();
      return;
    }
    rwaAiState.loading = true;
    rwaAiState.error = "";
    renderRwaAiPanel();
    try {
      const url = force ? "/api/rwa_ai?refresh=1" : "/api/rwa_ai";
      const res = await fetch(url, { cache: "no-store" });
      const data = await res.json();
      rwaAiState.data = data;
      rwaAiState.error = data && data.ok === false ? (data.error || "未知错误") : "";
      rwaAiState.ts = Date.now();
    } catch (err) {
      rwaAiState.error = String(err && err.message ? err.message : err);
    } finally {
      rwaAiState.loading = false;
    }
    renderRwaAiPanel();
  }

  function renderSymbolList() {
    const list = $("symbolList");
    const q = (ui.search || "").trim().toLowerCase();
    let rows = (ui.category === "tradfi" && rwaCatalog.showFullDir) ? rwaRows() : ui.universe.slice();
    if (ui.category !== "all" && !(ui.category === "tradfi" && rwaCatalog.showFullDir)) {
      rows = rows.filter((r) => r.category === ui.category);
    }
    if (!SHOW_SPOT_MARKET) rows = rows.filter((r) => (r.markets || []).includes("futures_um"));
    if (q) {
      rows = rows.filter((r) =>
        (r.symbol || "").toLowerCase().includes(q) ||
        (r.name || "").toLowerCase().includes(q) ||
        (r.category_cn || "").includes(q) ||
        (r.note || "").toLowerCase().includes(q)
      );
    }
    if (!rows.length) {
      symbolListSig = "";
      list.innerHTML = `<div class="muted" style="padding:8px">没有匹配的交易对</div>`;
      return;
    }
    rows = sortRowsByVolume(rows);
    if (!rows.some((r) => r.symbol === ui.symbol) && rows[0]) {
      ui.symbol = rows[0].symbol;
    }
    const oiSig = Object.keys(oiWatch.items || {}).filter((k) => (oiWatch.items[k] || {}).alert).sort().join(",");
    const sig = ui.category + "\n" + q + "\n" + ui.market + "\n" + futVol24.ts + "\n" + oiWatch.ts + "\n" + oiSig + "\n" + rows.map((r) => {
      return r.symbol + ":" + vol24Score(r.symbol);
    }).join("\n");
    const existing = list.querySelectorAll(".sym-item");
    if (sig === symbolListSig && existing.length === rows.length) {
      highlightTabs();
      updateSymbolListPrices();
      return;
    }
    symbolListSig = sig;
    list.innerHTML = "";
    rows.forEach((r) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const pos = positionsFor(r.symbol);
      const marks = signalMarksFor(r.symbol);
      let posCls = "";
      if (pos.sides.has("long") && pos.sides.has("short")) posCls = " pos-mixed";
      else if (pos.sides.has("long")) posCls = " pos-long";
      else if (pos.sides.has("short")) posCls = " pos-short";
      if (marks.buy || marks.sell) posCls += " has-signals";
      btn.className = "sym-item" + (r.symbol === ui.symbol ? " is-on" : "") + posCls;
      btn.dataset.symbol = r.symbol;
      const volScore = vol24Score(r.symbol);
      if (volScore >= 0) btn.dataset.quoteVolume = String(volScore);
      const px = priceOf(r.symbol, r.markets);
      const mkMarkets = SHOW_SPOT_MARKET ? (r.markets || []) : ["futures_um"];
      const mk = mkMarkets.map((m) => MARKET_CN[m] || m).join("/");
      btn.innerHTML = `<span><span class="n">${r.name || r.symbol}${pos.pills}${renderSignalMarks(marks)}${oiPillHtml(r.symbol)}</span><div class="s">${r.symbol} · ${mk}</div></span><span><div class="p">${px == null ? "—" : fmtPrice(px)}</div><div class="tag">${r.category === "rwa" ? ("RWA·" + (r.subtype_cn || "")) : (r.category_cn || CAT_CN[r.category] || "")}</div></span>`;
      btn.addEventListener("click", () => {
        ui.symbol = r.symbol;
        const ms = availableMarkets(ui.symbol);
        if (!ms.includes(ui.chartMarket)) ui.chartMarket = ms[0] || "futures_um";
        if (!SHOW_SPOT_MARKET) ui.chartMarket = "futures_um";
        highlightTabs();
        renderSymbolList();
        loadChart();
        renderTable(lastState || {});
      });
      list.appendChild(btn);
    });
  }

  function applyPaperBook(paper) {
    if (!paper) return;
    const eqEl = $("paperEquity");
    if (eqEl && paper.equity != null && paper.equity !== "") {
      eqEl.textContent = `${fmtMoney(paper.equity)} ${paper.currency || "USDT"}`;
    }
    const pnlEl = $("paperPnl");
    if (pnlEl && (paper.pnl != null || paper.initial_cash != null)) {
      const pnl = Number(paper.pnl || 0);
      const init = paper.initial_cash;
      pnlEl.textContent = `本金 ${fmtMoney(init)}  ·  盈亏 ${pnl >= 0 ? "+" : ""}${fmtMoney(pnl)}（纸面）`;
      pnlEl.className = "pnl " + (pnl > 0 ? "up" : pnl < 0 ? "down" : "");
    }
  }

  function renderHeader(s) {
    $("title").textContent = "Grok Bot Trading Desk";
    document.title = "Grok Bot Trading Desk";
    const at = s.autotrade || {};
    const armed = !!at.autotrade_armed;
    $("subtitle").textContent = armed ? "RWA 合约 · 全能投机组合 · 已开启实盘" : "RWA 合约 · 全能投机组合";
    const badge = $("modeBadge");
    badge.textContent = at.mode_label || (armed ? "已开启自动交易" : "只提醒 · 不下单");
    badge.className = "badge-mode" + (armed ? " armed" : "");
    $("updatedAt").textContent = s.scanned_at || (s.ready ? "—" : "尚未完成首轮扫描");
    const paper = s.paper || {};
    $("paperEquity").textContent = `${fmtMoney(paper.equity)} ${paper.currency || "USDT"}`;
    const pnl = Number(paper.pnl || 0);
    const pnlEl = $("paperPnl");
    pnlEl.textContent = `本金 ${fmtMoney(paper.initial_cash)}  ·  盈亏 ${pnl >= 0 ? "+" : ""}${fmtMoney(pnl)}（纸面）`;
    pnlEl.className = "pnl " + (pnl > 0 ? "up" : pnl < 0 ? "down" : "");
    const dd = Number(paper.drawdown_pct || 0) * 100;
    const ddEl = $("paperDd");
    ddEl.textContent = `当前回撤 ${dd.toFixed(2)}%  ·  最大 ${(Number(paper.max_drawdown_pct || 0) * 100).toFixed(2)}%`;
    ddEl.className = "dd " + (dd > 0.0001 ? "warn" : "ok");

    paintPriceStrip(s);

    const scanEl = $("scanStatus");
    if (scanEl) {
      scanEl.classList.remove("is-done");
      scanEl.hidden = false;
      if (s.scanning) scanEl.textContent = "正在扫描行情…";
      else if (!s.ready) scanEl.textContent = "等待首轮扫描…";
      else if (s.errors && s.errors.length) scanEl.textContent = `已更新，但有 ${s.errors.length} 路失败（${s.ok_count}/${s.expected}）`;
      else {
        scanEl.textContent = `已拉取 ${s.ok_count}/${s.expected} 路`;
        scanEl.classList.add("is-done");
      }
    }
  }

  function factorLine(sig) {
    const notes = (sig.factor_notes || []).map(stripHiddenStrategyText).filter(Boolean);
    const fac = (sig.factors || []).map(stripHiddenStrategyText).filter(Boolean);
    const bits = [];
    if (notes.length) bits.push(notes.join("；"));
    if (fac.length) bits.push("因子：" + fac.join("、"));
    return bits.join("  ·  ");
  }

  // ===== Phase C（2026-12-08）：右侧「主推荐」卡改为四道门机会（来自 /api/opportunities，只读）=====
  // 不再把「多策略共振 N对M」投票当主推荐。卡片只展示四道门状态：可交易机会 / 机会靠近 / 有分歧 / 等。
  const RECO_STYLES = [["intraday", "日内 15m/30m"], ["swing", "波段 1h/4h/日"]];
  const RECO_STATUS_ORDER = ["可交易机会", "机会靠近", "有分歧"];

  function recoStyleData(style) {
    return (opp.all && opp.all[style]) || null;
  }

  function fourDoorBriefLine() {
    const parts = [];
    for (const [style, cn] of RECO_STYLES) {
      const d = recoStyleData(style);
      if (!d) { parts.push(cn + " 读取中"); continue; }
      const c = d.counts || {};
      parts.push(cn + " " + RECO_STATUS_ORDER.concat(["等"]).map((k) => k + " " + (c[k] || 0)).join(" · "));
    }
    return parts.join("；") + "（不做综合分；旧「多策略共振」投票不作为推荐）";
  }

  function renderReco(s) {
    const el = $("recoAction");
    const card = $("recoCard");
    const head = $("recoHeadline");
    const box = $("recoItems");
    if (!el || !box) return;
    if (card) card.classList.remove("resonance-buy", "resonance-sell", "strong-buy", "strong-sell");
    const loaded = RECO_STYLES.filter(([st]) => recoStyleData(st));
    if (!loaded.length) {
      el.textContent = "读取中";
      el.className = "reco-action watch fd-status opp-wait";
      if (head) head.textContent = "正在按四道门计算机会…";
      box.innerHTML = "";
      return;
    }
    const rows = [];
    const seen = new Set();
    for (const [st, cn] of RECO_STYLES) {
      const d = recoStyleData(st);
      if (!d) continue;
      for (const r of d.items || []) {
        if (!RECO_STATUS_ORDER.includes(r.status)) continue;
        const key = st + "|" + r.symbol + "|" + r.interval;
        if (seen.has(key)) continue;
        seen.add(key);
        rows.push({ ...r, _style: st, _styleCn: cn.split(" ")[0] });
      }
    }
    rows.sort((a, b) => RECO_STATUS_ORDER.indexOf(a.status) - RECO_STATUS_ORDER.indexOf(b.status));
    const tradeN = rows.filter((r) => r.status === "可交易机会").length;
    const nearN = rows.filter((r) => r.status === "机会靠近").length;
    const confN = rows.filter((r) => r.status === "有分歧").length;
    let top = "等";
    if (tradeN) top = "可交易机会";
    else if (nearN) top = "机会靠近";
    else if (confN) top = "有分歧";
    el.textContent = top;
    el.className = "reco-action watch fd-status " + (OPP_CLS[top] || "opp-wait");
    if (head) {
      head.innerHTML = RECO_STYLES.map(([st, cn]) => {
        const d = recoStyleData(st);
        if (!d) return `<span class="fd-count-line">${oppEsc(cn)}：读取中</span>`;
        const c = d.counts || {};
        return `<span class="fd-count-line"><b>${oppEsc(cn)}</b> ` +
          RECO_STATUS_ORDER.concat(["等"]).map((k) => `<span class="fd-c ${OPP_CLS[k] || ""}">${k} ${c[k] || 0}</span>`).join(" · ") +
          `</span>`;
      }).join("") + `<span class="fd-policy muted">四道门：定周期 → 看趋势 → 关键位 → 信号 · 不做综合分 · 旧「多策略共振」投票仅作诊断</span>`;
    }
    box.innerHTML = "";
    const focus = rows.filter((r) => r.status === "可交易机会" || r.status === "机会靠近");
    const conflicts = rows.filter((r) => r.status === "有分歧");
    const addGroup = (title, list, limit) => {
      if (!list.length) return;
      const h = document.createElement("div");
      h.className = "fd-group muted";
      h.textContent = title + "（" + list.length + "）";
      box.appendChild(h);
      list.slice(0, limit).forEach((r) => {
        const div = document.createElement("div");
        div.className = "reco-item fd-item " + (OPP_CLS[r.status] || "");
        div.title = "点击在主图打开";
        const dir = r.direction ? `<span class="opp-dir ${r.direction === "多" ? "long" : "short"}">${oppEsc(r.direction)}</span>` : "";
        const gbrief = ((r.hit_group_labels || []).slice(0, 3).join(" · ")) || ((r.hit_groups || []).slice(0, 3).map((g) => GROUP_LABELS[g] || g).join(" · ")) || "无";
        div.innerHTML = `<span class="tag fd-tag ${OPP_CLS[r.status] || ""}">${oppEsc(r.status)}</span>${dir}` +
          `<b class="reco-sym">${oppEsc(r.symbol)}</b> <span class="muted">${oppEsc(r._styleCn)} · ${oppEsc(r.interval_cn || r.interval)}</span>` +
          oppTimePriceLine(r) +
          `<div class="fd-groups muted">策略组 ${oppEsc(gbrief)}</div>` +
          `<div class="fd-why" title="${oppEsc(r.why || "")}"><span class="fd-why-brief">${oppEsc((r.why || "").slice(0, 72))}${(r.why && r.why.length > 72) ? "…" : ""}</span>${(r.why && r.why.length > 72) ? `<details class="fd-why-more"><summary>展开</summary><div>${oppEsc(r.why || "")}</div></details>` : ""}</div>`;
        div.addEventListener("click", () => jumpToSignalChart({ symbol: r.symbol, market: "futures_um", interval: r.interval }));
        box.appendChild(div);
      });
      if (list.length > limit) {
        const more = document.createElement("div");
        more.className = "reco-more";
        more.textContent = "还有 " + (list.length - limit) + " 条，见下方「四道门机会」卡片";
        box.appendChild(more);
      }
    };
    if (!focus.length) {
      const div = document.createElement("div");
      div.className = "reco-item";
      div.textContent = "当前没有「可交易机会」或「机会靠近」。";
      box.appendChild(div);
    } else {
      addGroup("可交易机会 / 机会靠近", focus, 12);
    }
    addGroup("有分歧（同层冲突，先等）", conflicts, 6);
    requestAnimationFrame(() => {
      if (window.__deskTiles && typeof window.__deskTiles.capReco === "function") window.__deskTiles.capReco();
    });
  }

  function structureText(sig) {
    const parts = [];
    if (sig.channel_valid) {
      const kind = sig.channel_kind || "通道";
      let t = kind.indexOf("通道") >= 0 ? kind : (kind + "通道");
      t += " · " + (sig.state_cn || structureStateLabel(sig) || "有效");
      parts.push(t);
    } else if (sig.channel_reason) parts.push(sig.channel_reason);
    if (sig.box_valid) {
      let t = "箱体 · " + (sig.state_cn && sig.channel_valid ? sig.state_cn : (structureStateLabel(sig) || "有效"));
      parts.push(t);
    } else if (sig.box_reason) parts.push(sig.box_reason);
    return parts.join("；") || "—";
  }


  function noteStar(text) {
    const raw = String(text || "").trim();
    if (!raw || raw === "—") return "—";
    const note = raw.replace(/</g, "&lt;").replace(/"/g, "&quot;");
    return `<span class="note-wrap"><button type="button" class="note-star" data-note="${note}" aria-label="下单理由">★</button></span>`;
  }

  function hideNoteStarTip() {
    const tip = $("noteStarTip");
    if (tip) tip.hidden = true;
  }
  function showNoteStarTip(btn) {
    const tip = $("noteStarTip");
    const textEl = $("noteStarTipText");
    if (!tip || !textEl || !btn) return;
    const raw = btn.getAttribute("data-note") || "";
    if (!raw) { hideNoteStarTip(); return; }
    textEl.textContent = raw.replace(/&lt;/g, "<").replace(/&quot;/g, '"');
    tip.hidden = false;
    const r = btn.getBoundingClientRect();
    const tw = Math.min(340, Math.max(220, tip.offsetWidth || 220));
    const th = tip.offsetHeight || 48;
    let left = r.right - tw;
    if (left < 8) left = 8;
    if (left + tw > window.innerWidth - 8) left = window.innerWidth - tw - 8;
    let top = r.top - th - 8;
    if (top < 8) top = r.bottom + 8;
    if (top + th > window.innerHeight - 8) top = Math.max(8, window.innerHeight - th - 8);
    tip.style.left = left + "px";
    tip.style.top = top + "px";
  }
  function bindNoteStarTips() {
    if (document.documentElement.dataset.noteStarBound) return;
    document.documentElement.dataset.noteStarBound = "1";
    document.addEventListener("pointerover", (ev) => {
      const btn = ev.target && ev.target.closest && ev.target.closest(".note-star");
      if (btn) showNoteStarTip(btn);
    });
    document.addEventListener("pointerout", (ev) => {
      const fromBtn = ev.target && ev.target.closest && ev.target.closest(".note-star");
      if (!fromBtn) return;
      const to = ev.relatedTarget;
      if (to && to.closest && (to.closest(".note-star") === fromBtn || to.closest("#noteStarTip"))) return;
      hideNoteStarTip();
    });
    window.addEventListener("scroll", hideNoteStarTip, true);
  }
  bindNoteStarTips();

  function renderTable(s) {
    const body = $("signalBody");
    let rows = (s.signals || []).slice();
    rows = rows.filter((r) => r.market === "futures_um" || r.market_cn === "合约");
    if (ui.market !== "all" && ui.market !== "spot") rows = rows.filter((r) => r.market === ui.market);
    if (ui.category === "rwa") rows = rows.filter((r) => r.category === "tradfi");
    else if (ui.category !== "all") rows = rows.filter((r) => r.category === ui.category);
    if (ui.search) {
      const q = ui.search.toLowerCase();
      rows = rows.filter((r) => (r.symbol || "").toLowerCase().includes(q) || (r.category_cn || "").includes(q));
    }
    const order = { "15m": 0, "1h": 1, "4h": 2, "1d": 3 };
    rows.sort((a, b) => (a.category || "").localeCompare(b.category || "") || (a.symbol || "").localeCompare(b.symbol) || (a.market || "").localeCompare(b.market) || (order[a.interval] ?? 9) - (order[b.interval] ?? 9));
    if (!rows.length) {
      body.innerHTML = `<tr><td colspan="9" class="muted">${s.ready ? "当前筛选下没有合约信号" : "等待本轮扫描结果…"}</td></tr>`;
      return;
    }
    body.innerHTML = rows
      .map((sig) => {
        const cls = "sig-" + clsForAction(sig.action, sig.suppressed, sig);
        const primary = sig.primary ? " · 主推荐" : "";
        return `<tr>
          <td>${sig.category_cn || CAT_CN[sig.category] || "—"}</td>
          <td>${sig.symbol}</td>
          <td>${sig.market_cn || sig.market}</td>
          <td>${sig.interval_cn || sig.interval}</td>
          <td class="${cls}">${labelAction(sig)}${primary}</td>
          <td>${fmtPrice(sig.price)}</td>
          <td>${sig.bar_time || "—"}</td>
          <td>${structureText(sig)}</td>
          <td>${noteStar([(sig.reasons || []).join("；"), factorLine(sig)].filter(Boolean).join("  ·  "))}</td>
        </tr>`;
      })
      .join("");
    // t1896 分周期信号恢复为普通表，点击不再跳转 K 线。
  }

  function bindSignalTableJumps() {
    const body = $("signalBody");
    if (!body || body.dataset.jumpBound) return;
    body.dataset.jumpBound = "1";
    body.addEventListener("click", (ev) => {
      if (ev.target.closest(".note-star, .note-pop, .note-wrap, button")) return;
      const tr = ev.target.closest("tr[data-symbol]");
      if (!tr || !tr.dataset.symbol) return;
      jumpToSignalChart({
        symbol: tr.dataset.symbol,
        market: tr.dataset.market,
        interval: tr.dataset.interval,
        market_cn: tr.dataset.marketCn,
        interval_cn: tr.dataset.intervalCn,
      });
    });
  }

  function tradeExplain(t) {
    const parts = [];
    const conf = t.confluence || {};
    if (conf.active || conf.summary || conf.label) {
      const names = (conf.agree || []).map((v) => v.short || v.name).filter(Boolean).join("、");
      const dir = conf.side === "short" ? "偏空" : (conf.side === "long" ? "偏多" : "");
      const head = "诊断：多策略同向" + dir + (names ? "（" + names + "）" : "");
      parts.push(head);
    }
    (t.reasons || []).forEach((r) => {
      let s = String(r || "").replace(/[；;]+$/g, "").trim();
      if (!s || /[：:]$/.test(s)) return;
      if (!parts.includes(s)) parts.push(s);
    });
    let outcome = "";
    const kind = t.kind || "";
    const note = String(t.note || "");
    if (kind === "卖出信号") outcome = "未成交：当时没有纸面多单，按当时规则不做空";
    else if (kind === "卖出") outcome = "纸面已平多";
    else if (kind === "开空") outcome = "纸面已开空";
    else if (kind === "平空") outcome = "纸面已平空";
    else if (kind === "买入") outcome = "纸面已开多";
    else if (kind === "买入跳过" || kind === "卖出跳过") {
      if (note.indexOf("现金不足") >= 0) outcome = "未成交：纸面现金不足，未开仓";
      else if (kind === "卖出跳过") outcome = "未成交：已有纸面空单，未加仓";
      else outcome = "未成交：已有纸面多单，未加仓";
    }
    if (outcome && !parts.includes(outcome)) parts.push(outcome);
    return parts.join("；");
  }
  function renderTrades(s) {
    const paper = s.paper || {};
    const body = $("tradeBody");
    const simLine = $("paperSimLine");
    if (simLine) {
      simLine.hidden = true;
      simLine.textContent = "";
    }
    let trades = paper.trades || [];
    // 下单记录展示账本里已有的全部纸面成交（含历史现货），不恢复现货行情入口。
    if (!trades.length) {
      body.innerHTML = `<p class="muted trade-log-empty">暂无记录</p>`;
    } else {
      body.innerHTML = trades
        .map((t) => {
          const filled = Number(t.qty) > 0;
          const kind = t.kind || "";
          const isSkip = kind.indexOf("信号") >= 0 || kind.indexOf("跳过") >= 0 || !filled;
          const isBuy = /买入|开多|平空/.test(kind);
          const isSell = /卖出|开空|平多|平仓/.test(kind);
          const rowCls = "trade-log-item" + (isSkip ? " is-skip" : "") + (isBuy ? " is-buy" : isSell ? " is-sell" : "");
          let amt = "—";
          if (filled && t.notional != null && Number.isFinite(Number(t.notional))) {
            amt = fmtMoney(t.notional) + " USDT";
          } else if (!filled) {
            amt = "未成交";
          }
          const pnl = (filled && t.pnl != null)
            ? `${Number(t.pnl) >= 0 ? "+" : ""}${fmtMoney(t.pnl)} USDT`
            : "";
          const when = t.recorded_at || t.entry_time || t.bar_time || "";
          const iv = t.interval_cn || t.interval || "—";
          const star = noteStar(tradeExplain(t));
          const pnlCls = (filled && t.pnl != null && Number(t.pnl) < 0) ? " pnl-down" : ((filled && t.pnl != null && Number(t.pnl) > 0) ? " pnl-up" : "");
          return `<article class="${rowCls}">
            <div class="tl-top"><span class="tl-sym">${escapeHtml(t.symbol || "—")}</span><span class="tl-iv">${escapeHtml(iv)}</span>${star}</div>
            <div class="tl-mid"><time datetime="${escapeHtml(when)}">${escapeHtml(when)}</time></div>
            <div class="tl-amt">金额 ${escapeHtml(amt)}${pnl ? ` · 盈亏 <span class="${pnlCls.trim()}">${escapeHtml(pnl)}</span>` : ""}</div>
          </article>`;
        })
        .join("");
    }
    // 持仓只在「查看持仓」表里展示，不在成交流水底部拼摘要行。
    renderTradeDetails(s);
    renderBriefing(s);
    $("briefPath").textContent = s.briefing_path ? s.briefing_path : "";
    const ev = s.activity || [];
    const ul = $("activityList");
    if (!ev.length) ul.innerHTML = `<li class="muted">暂无记录</li>`;
    else {
      ul.innerHTML = ev
        .map((e) => `<li><span class="t">${e.time || ""}</span><b>${e.kind || ""}</b> ${e.message || ""}</li>`)
        .join("");
    }
    syncActivityBadge(ev);
  }

  function tradeDirLabel(t) {
    const kind = t.kind || "";
    if (/开空/.test(kind)) return "开空";
    if (/平空/.test(kind)) return "平空";
    if (/卖出|平多/.test(kind)) return "平多";
    if (/买入|开多/.test(kind)) return "开多";
    return kind || "—";
  }
  function paperSimLeverage(s) {
    // 展示用：取 sim / 配置里的纸面杠杆（paper.sim.leverage，回退 paper.leverage），不改写账本记录
    const paper = (s && s.paper) || {};
    const sim = paper.sim || {};
    for (const v of [sim.leverage, paper.leverage]) {
      if (v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v)) && Number(v) > 0) return Number(v);
    }
    return null;
  }
  function tradeLeverageText(t, simLev) {
    if (t.leverage !== null && t.leverage !== undefined && t.leverage !== "") return t.leverage + "x";
    const filled = Number(t.qty) > 0;
    if (t.paper && filled) {
      if (simLev !== null && simLev !== undefined) return simLev + "x";
      return "—";
    }
    return "—";
  }
  function tradeDetailsRowsHtml(s) {
    const paper = (s && s.paper) || {};
    const trades = paper.trades || [];
    const simLev = paperSimLeverage(s);
    if (!trades.length) {
      return `<tr><td colspan="10" class="muted">暂无记录</td></tr>`;
    }
    return trades.map((t) => {
      const filled = Number(t.qty) > 0;
      const kind = t.kind || "";
      const isBuy = /买入|开多|平空/.test(kind);
      const isSell = /卖出|开空|平多|平仓/.test(kind);
      const sideCls = isSell ? "side-short" : (isBuy ? "side-long" : "");
      const when = t.recorded_at || t.entry_time || t.bar_time || "—";
      let amt = "—";
      if (filled && t.notional != null && Number.isFinite(Number(t.notional))) amt = fmtMoney(t.notional) + " USDT";
      else if (!filled) amt = "未成交";
      let pnlTxt = "—";
      let pnlCls = "";
      if (filled && t.pnl != null && Number.isFinite(Number(t.pnl))) {
        const n = Number(t.pnl);
        pnlCls = n > 0 ? "pnl-up" : (n < 0 ? "pnl-down" : "");
        pnlTxt = (n >= 0 ? "+" : "") + fmtMoney(n) + " USDT";
      }
      return `<tr>
        <td>${escapeHtml(when)}</td>
        <td>${escapeHtml(t.symbol || "—")}</td>
        <td class="${sideCls}">${escapeHtml(tradeDirLabel(t))}</td>
        <td>${escapeHtml(t.interval_cn || t.interval || "—")}</td>
        <td>${t.price != null ? fmtPrice(t.price) : "—"}</td>
        <td>${filled ? fmtPosNum(t.qty) : "—"}</td>
        <td>${escapeHtml(amt)}</td>
        <td class="${pnlCls}">${escapeHtml(pnlTxt)}</td>
        <td>${escapeHtml(tradeLeverageText(t, simLev))}</td>
        <td>${noteStar(tradeExplain(t))}</td>
      </tr>`;
    }).join("");
  }
  function renderTradeDetails(s) {
    const body = $("tradesBody");
    if (body) body.innerHTML = tradeDetailsRowsHtml(s);
    paintTradesWindow(s);
  }
  function fillSettings(st) {
    const at = st.autotrade || st;
    $("inpKey").placeholder = at.configured ? `已保存 ${at.api_key_masked || ""}` : "未配置";
    if (!$("inpKey").dataset.dirty) $("inpKey").value = "";
    $("inpSecret").placeholder = at.configured ? "已保存（已掩码）" : "未配置";
    if (!$("inpSecret").dataset.dirty) $("inpSecret").value = "";
    $("inpTestnet").checked = !!at.use_testnet;
    $("inpAuto").checked = !!at.autotrade_enabled;
    $("inpFrac").value = at.trade_fraction;
    $("inpMax").value = at.max_notional_usdt;
    $("inpMin").value = at.min_notional_usdt;
    if (at.paper_leverage != null && at.paper_leverage !== "") $("inpPaperLev").value = at.paper_leverage;
    if (at.autotrade_leverage != null && at.autotrade_leverage !== "") $("inpLiveLev").value = at.autotrade_leverage;
  }

  function openSettings() {
    $("settingsBackdrop").hidden = false;
    $("settingsDrawer").hidden = false;
    if (lastState) fillSettings(lastState);
  }
  function closeSettings() {
    $("settingsBackdrop").hidden = true;
    $("settingsDrawer").hidden = true;
    $("inpKey").dataset.dirty = "";
    $("inpSecret").dataset.dirty = "";
  }


  let lastLocalPositions = [];
  let lastPaperBook = null;
  let lastRealPositions = [];
  let posLiveTimer = 0;
  let posRefreshSeq = 0;

  function positionsDrawerOpen() {
    const d = $("positionsDrawer");
    return !!(d && !d.hidden);
  }

  function livePriceForPos(symbol, market) {
    const prefer = market || "futures_um";
    const order = prefer === "spot" ? ["spot", "futures_um"] : ["futures_um", "spot"];
    for (const m of order) {
      const rec = quoteRec(symbol, m);
      if (rec && rec.price != null && Number.isFinite(Number(rec.price)) && Number(rec.price) > 0) {
        return Number(rec.price);
      }
    }
    return null;
  }

  function markLocalPosRow(r) {
    if (!r || r.source === "binance") return r;
    const px = livePriceForPos(r.symbol, r.market);
    if (px == null) return r;
    const qty = Math.abs(Number(r.qty) || 0);
    const entry = Number(r.entry_price);
    const out = Object.assign({}, r, { mark_price: px });
    if (qty > 0) {
      out.notional = Math.round(qty * px * 10000) / 10000;
      out.notional_basis = "mark";
      out.notional_ccy = r.notional_ccy || "USDT";
    }
    if (qty > 0 && Number.isFinite(entry) && entry > 0) {
      const pnl = r.side === "short" ? (entry - px) * qty : (px - entry) * qty;
      out.unrealized_pnl = Math.round(pnl * 10000) / 10000;
    }
    return out;
  }

  function liveMarkedLocalRows(rows) {
    return (rows || []).map(markLocalPosRow);
  }

  function recomputePaperBook(rows, book) {
    if (!book) return null;
    const cash = Number(book.cash);
    if (!Number.isFinite(cash)) return book;
    let equity = cash;
    (rows || []).forEach((r) => {
      if (!r || r.source !== "paper") return;
      const qty = Math.abs(Number(r.qty) || 0);
      if (!qty) return;
      const entry = Number(r.entry_price);
      const mark = Number(r.mark_price);
      if (!Number.isFinite(mark) || mark <= 0) return;
      if (r.side === "short" && Number.isFinite(entry) && entry > 0) {
        equity += qty * entry + (entry - mark) * qty;
      } else {
        equity += qty * mark;
      }
    });
    const init = Number(book.initial_cash);
    const pnl = Number.isFinite(init) ? equity - init : book.pnl;
    const pnlPct = Number.isFinite(init) && init ? pnl / init : book.pnl_pct;
    return Object.assign({}, book, {
      equity: Math.round(equity * 10000) / 10000,
      pnl: Number.isFinite(Number(pnl)) ? Math.round(Number(pnl) * 10000) / 10000 : book.pnl,
      pnl_pct: Number.isFinite(Number(pnlPct)) ? Number(pnlPct) : book.pnl_pct,
    });
  }

  function syncPosCacheFromState(s) {
    const pack = (s && s.positions) || {};
    const paper = pack.paper || [];
    const test = pack.test || [];
    const real = pack.real || (pack.items || []).filter((x) => x && x.source === "binance");
    const local = [].concat(paper, test).filter(Boolean);
    if (local.length || !lastLocalPositions.length) lastLocalPositions = local;
    if (real.length || !lastRealPositions.length) lastRealPositions = real;
    const paperSnap = (s && s.paper) || pack.paper_book || null;
    if (paperSnap) {
      lastPaperBook = {
        cash: paperSnap.cash,
        equity: paperSnap.equity,
        pnl: paperSnap.pnl,
        pnl_pct: paperSnap.pnl_pct,
        trade_count: paperSnap.trade_count,
        updated_at: paperSnap.updated_at,
        currency: paperSnap.currency || "USDT",
        initial_cash: paperSnap.initial_cash,
      };
    }
  }

  function paintLivePoolPnl() {
    if (!lastLocalPositions.length && !lastPaperBook) return;
    const marked = liveMarkedLocalRows(lastLocalPositions);
    const book = recomputePaperBook(marked, lastPaperBook);
    if (book) {
      lastPaperBook = book;
      applyPaperBook(book);
      if (lastState && lastState.paper) {
        lastState.paper.equity = book.equity;
        lastState.paper.pnl = book.pnl;
        lastState.paper.pnl_pct = book.pnl_pct;
        if (book.cash != null) lastState.paper.cash = book.cash;
      }
    }
    if (positionsDrawerOpen()) {
      renderPosRows($("localPosBody"), marked, "local");
      const hint = $("positionsHint");
      if (hint && !hint.hidden) {
        const now = new Date();
        const pad = (n) => String(n).padStart(2, "0");
        hint.textContent = "实时更新 " + pad(now.getHours()) + ":" + pad(now.getMinutes()) + ":" + pad(now.getSeconds());
      }
    }
  }

  function armPositionsLivePoll(on) {
    clearInterval(posLiveTimer);
    posLiveTimer = 0;
    if (!on) return;
    posLiveTimer = setInterval(() => {
      if (!positionsDrawerOpen()) {
        armPositionsLivePoll(false);
        return;
      }
      loadPositionsView(false);
    }, 2000);
  }

  function fmtPosNum(v, digits) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    if (!Number.isFinite(n)) return String(v);
    if (Math.abs(n) >= 1000) return n.toLocaleString("en-US", { maximumFractionDigits: digits == null ? 4 : digits });
    const d = digits == null ? (Math.abs(n) >= 1 ? 4 : 6) : digits;
    return n.toLocaleString("en-US", { maximumFractionDigits: d });
  }
  function sideLabel(side) {
    if (side === "long") return "多";
    if (side === "short") return "空";
    return side || "—";
  }
  function shortSourceLabel(r) {
    const raw = String((r && (r.source_label || r.source)) || "");
    if (!raw) return "—";
    if (raw.indexOf("测试") >= 0 || raw === "test") return "测试";
    if (raw.indexOf("纸面") >= 0 || raw === "paper") return "纸面";
    if (raw.indexOf("币安") >= 0 || raw === "binance") return "账户";
    return raw;
  }
  function renderPosRows(tbody, rows, kind) {

    if (!tbody) return;
    if (!rows || !rows.length) {
      const cols = kind === "real" ? 9 : 11;
      const empty = kind === "real" ? "当前没有币安真实持仓" : "没有纸面或本地测试仓位";
      tbody.innerHTML = `<tr><td colspan="${cols}" class="muted">${empty}</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((r) => {
      const sideCls = r.side === "short" ? "side-short" : "side-long";
      const pnl = r.unrealized_pnl;
      let pnlCls = "";
      let pnlTxt = "—";
      if (pnl !== null && pnl !== undefined && pnl !== "") {
        const n = Number(pnl);
        if (Number.isFinite(n)) {
          pnlCls = n > 0 ? "pnl-up" : (n < 0 ? "pnl-down" : "");
          pnlTxt = (n > 0 ? "+" : "") + fmtPosNum(n, 4);
        }
      }
      if (kind === "real") {
        return `<tr>
          <td>${r.symbol || "—"}</td>
          <td>${r.market_cn || r.market || "—"}</td>
          <td class="${sideCls}">${sideLabel(r.side)}</td>
          <td>${fmtPosNum(r.qty)}</td>
          <td>${fmtPosNum(r.entry_price)}</td>
          <td>${fmtPosNum(r.mark_price)}</td>
          <td class="${pnlCls}">${pnlTxt}</td>
          <td>${r.leverage ? r.leverage + "x" : "—"}</td>
          <td>${oiCellHtml(r.symbol)}</td>
        </tr>`;
      }
      let notionalTxt = "—";
      if (r.notional !== null && r.notional !== undefined && r.notional !== "") {
        const n = Number(r.notional);
        if (Number.isFinite(n)) {
          const unit = r.notional_ccy || "USDT";
          notionalTxt = fmtPosNum(n, 2) + " " + unit;
        }
      }
      const levTxt = (r.leverage !== null && r.leverage !== undefined && r.leverage !== "") ? (r.leverage + "x") : "—";
      return `<tr>
        <td>${r.symbol || "—"}</td>
        <td>${r.market_cn || r.market || "—"}</td>
        <td class="${sideCls}">${sideLabel(r.side)}</td>
        <td>${fmtPosNum(r.qty)}</td>
        <td>${fmtPosNum(r.entry_price)}</td>
        <td>${fmtPosNum(r.mark_price)}</td>
        <td>${notionalTxt}</td>
        <td class="${pnlCls}">${pnlTxt}</td>
        <td>${levTxt}</td>
        <td>${shortSourceLabel(r)}</td>
        <td>${oiCellHtml(r.symbol)}</td>
      </tr>`;
    }).join("");
  }
  async function loadPositionsView(refresh) {
    const banner = $("positionsBanner");
    const hint = $("positionsHint");
    const btn = $("btnRefreshPositions");
    const seq = ++posRefreshSeq;
    if (banner && refresh) { banner.hidden = true; banner.textContent = ""; }
    if (btn && refresh) { btn.disabled = true; btn.textContent = "刷新中…"; }
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => { try { ctrl.abort(); } catch (e) {} }, refresh ? 4500 : 8000) : 0;
    try {
      const url = refresh ? "/api/positions?refresh=1" : "/api/positions";
      const res = await fetch(url, { cache: "no-store", signal: ctrl ? ctrl.signal : undefined });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      if (seq !== posRefreshSeq) return;
      let real = data.real || (data.has_binance_keys ? (data.items || []).filter((x) => x.source === "binance") : []);
      let local = [].concat(data.paper || [], data.test || []).filter(Boolean);
      let fallbackLocal = (!data.paper && !data.test) ? (data.items || []).filter((x) => x.source !== "binance") : local;
      if (!SHOW_SPOT_MARKET) {
        real = real.filter((x) => !isSpotRow(x));
        // 现货市场入口已关，但纸面/本地测试仓仍展示，避免把已有现货纸面持仓从「查看持仓」里抹掉
      }
      lastRealPositions = real;
      lastLocalPositions = fallbackLocal;
      if (data.paper_book) lastPaperBook = data.paper_book;
      const marked = liveMarkedLocalRows(fallbackLocal);
      const book = recomputePaperBook(marked, lastPaperBook || data.paper_book);
      if (book) lastPaperBook = book;
      renderPosRows($("realPosBody"), real, "real");
      renderPosRows($("localPosBody"), marked, "local");
      if (banner) {
        if (data.binance_error) {
          banner.hidden = false;
          banner.textContent = "读取持仓失败";
          banner.className = "pos-banner err";
        } else {
          banner.hidden = true;
          banner.textContent = "";
          banner.className = "pos-banner";
        }
      }
      if (book) applyPaperBook(book);
      else if (data.paper_book) applyPaperBook(data.paper_book);
      if (hint) {
        const now = new Date();
        const pad = (n) => String(n).padStart(2, "0");
        const liveTs = pad(now.getHours()) + ":" + pad(now.getMinutes()) + ":" + pad(now.getSeconds());
        const ts = (book && book.updated_at) || (data.paper_book && data.paper_book.updated_at) || data.refreshed_at || "";
        hint.hidden = false;
        hint.textContent = refresh ? ("已刷新 · 实时 " + liveTs) : ("实时更新 " + liveTs + (ts ? (" · " + ts) : ""));
      }
      // refresh=1 的币安账户拉取在后台；稍后再静默取一次，避免手动刷新干等。
      if (refresh) {
        setTimeout(() => {
          if (!positionsDrawerOpen()) return;
          loadPositionsView(false);
        }, 1200);
      }
    } catch (err) {
      if (seq !== posRefreshSeq) return;
      // 超时/中断时仍用内存报价刷新本地盈亏，不再整页卡住。
      paintLivePoolPnl();
      if (refresh) {
        if (banner) {
          banner.hidden = false;
          banner.textContent = "账户刷新较慢，纸面盈亏已按实时价更新";
          banner.className = "pos-banner";
        }
        setTimeout(() => {
          if (!positionsDrawerOpen()) return;
          loadPositionsView(false);
        }, 800);
      } else if (banner && !lastLocalPositions.length) {
        banner.hidden = false;
        banner.textContent = "读取持仓失败";
        banner.className = "pos-banner err";
        renderPosRows($("realPosBody"), [], "real");
      }
    } finally {
      if (timer) clearTimeout(timer);
      if (btn && refresh) { btn.disabled = false; btn.textContent = "刷新"; }
    }
  }
  let tradesWin = null;
  function tradesWindowOpen() {
    return !!(tradesWin && !tradesWin.closed);
  }
  function tradesWindowDoc() {
    if (!tradesWindowOpen()) return null;
    try { return tradesWin.document; } catch (e) { return null; }
  }
  function syncTradesButtons() {
    if (tradesWin && tradesWin.closed) tradesWin = null;
    const open = tradesWindowOpen();
    ["btnToggleTrades", "btnTradesFromLog"].forEach((id) => {
      const btn = $(id);
      if (!btn) return;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      btn.classList.toggle("is-on", open);
    });
  }
  function syncTradesWindowTheme() {
    const doc = tradesWindowDoc();
    if (!doc) return;
    doc.documentElement.setAttribute("data-theme", currentTheme());
  }
  function paintTradesWindow(s) {
    syncTradesButtons();
    const doc = tradesWindowDoc();
    if (!doc) return;
    const body = doc.getElementById("tradesBody");
    const meta = doc.getElementById("tradesWinMeta");
    const state = s || lastState || {};
    if (body) body.innerHTML = tradeDetailsRowsHtml(state);
    if (meta) {
      const paper = state.paper || {};
      const n = (paper.trades || []).filter((t) => t && !t.skipped && String(t.kind || "").indexOf("跳过") < 0 && Number(t.qty) > 0).length;
      const skipped = Number(paper.skipped_trade_count);
      const skipNote = Number.isFinite(skipped) && skipped > 0 ? ("（另有 " + skipped + " 条跳过未成交，不计入）") : "";
      meta.textContent = n ? ("共 " + n + " 笔成交" + skipNote + " · 随看板自动更新") : "暂无成交 · 随看板自动更新";
    }
    syncTradesWindowTheme();
  }
  function tradesWindowSkeletonHtml() {
    const themeAttr = currentTheme() === "dark" ? ' data-theme="dark"' : "";
    const origin = (location && location.origin) ? location.origin : "";
    return `<!DOCTYPE html>
<html lang="zh-CN"${themeAttr}>
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <base href="${origin}/" />
  <title>交易明细</title>
  <link rel="icon" href="${origin}/static/avatar.jpg" />
  <link rel="stylesheet" href="${origin}/static/styles.css?v=desk-t2020" />
</head>
<body class="trades-win-page">
  <div class="trades-win">
    <div class="trades-win-head">
      <h2>交易明细</h2>
      <span class="muted" id="tradesWinMeta">纸面成交</span>
    </div>
    <div class="trades-win-body">
      <div class="pos-table-wrap">
        <table class="pos-table" id="tradesTable">
          <thead>
            <tr>
              <th>下单时间</th>
              <th>标的</th>
              <th>方向</th>
              <th>级别</th>
              <th>价格</th>
              <th>数量</th>
              <th>金额</th>
              <th>盈亏</th>
              <th>杠杆</th>
              <th></th>
            </tr>
          </thead>
          <tbody id="tradesBody">
            <tr><td colspan="10" class="muted">正在加载…</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
  <div id="noteStarTip" class="note-star-tip" hidden>
    <div class="note-star-tip-text" id="noteStarTipText"></div>
  </div>
</body>
</html>`;
  }
  function bindTradesWindowChrome(win) {
    if (!win) return;
    let doc = null;
    try { doc = win.document; } catch (e) { return; }
    if (!doc || doc.documentElement.dataset.tradesBound) return;
    doc.documentElement.dataset.tradesBound = "1";
    const hide = () => {
      const tip = doc.getElementById("noteStarTip");
      if (tip) tip.hidden = true;
    };
    const show = (btn) => {
      const tip = doc.getElementById("noteStarTip");
      const textEl = doc.getElementById("noteStarTipText");
      if (!tip || !textEl || !btn) return;
      const raw = btn.getAttribute("data-note") || "";
      if (!raw) { hide(); return; }
      textEl.textContent = raw.replace(/&lt;/g, "<").replace(/&quot;/g, '"');
      tip.hidden = false;
      const r = btn.getBoundingClientRect();
      const tw = Math.min(340, Math.max(220, tip.offsetWidth || 220));
      const th = tip.offsetHeight || 48;
      let left = r.right - tw;
      if (left < 8) left = 8;
      if (left + tw > win.innerWidth - 8) left = win.innerWidth - tw - 8;
      let top = r.top - th - 8;
      if (top < 8) top = r.bottom + 8;
      if (top + th > win.innerHeight - 8) top = Math.max(8, win.innerHeight - th - 8);
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    };
    doc.addEventListener("pointerover", (ev) => {
      const btn = ev.target && ev.target.closest && ev.target.closest(".note-star");
      if (btn) show(btn);
    });
    doc.addEventListener("pointerout", (ev) => {
      const fromBtn = ev.target && ev.target.closest && ev.target.closest(".note-star");
      if (!fromBtn) return;
      const to = ev.relatedTarget;
      if (to && to.closest && (to.closest(".note-star") === fromBtn || to.closest("#noteStarTip"))) return;
      hide();
    });
    win.addEventListener("scroll", hide, true);
    win.addEventListener("resize", hide);
    win.addEventListener("unload", () => {
      if (tradesWin === win) tradesWin = null;
      syncTradesButtons();
    });
  }
  function openTradesWindow() {
    const features = "width=1120,height=740,left=80,top=80,menubar=no,toolbar=no,location=no,status=no,resizable=yes,scrollbars=yes";
    let win = tradesWindowOpen() ? tradesWin : null;
    if (!win) {
      win = window.open("", "deskTradesWindow", features);
      if (!win) {
        window.alert("浏览器拦截了交易明细窗口，请允许本站点弹出窗口后重试。");
        syncTradesButtons();
        return;
      }
      tradesWin = win;
      try {
        const doc = win.document;
        if (!doc.getElementById("tradesBody")) {
          doc.open();
          doc.write(tradesWindowSkeletonHtml());
          doc.close();
        }
      } catch (e) {}
      bindTradesWindowChrome(win);
    }
    paintTradesWindow(lastState || {});
    try { win.focus(); } catch (e) {}
  }
  function toggleTradesDetails() {
    if (tradesWindowOpen()) {
      paintTradesWindow(lastState || {});
      try { tradesWin.focus(); } catch (e) {}
      return;
    }
    openTradesWindow();
  }
  function openPositions(opts) {
    $("positionsBackdrop").hidden = false;
    $("positionsDrawer").hidden = false;
    renderTradeDetails(lastState || {});
    syncPosCacheFromState(lastState || {});
    paintLivePoolPnl();
    // 先瞬时加载（内存标记价），再后台 refresh，避免一打开就卡死。
    loadPositionsView(false).then(() => {
      if (positionsDrawerOpen()) loadPositionsView(true);
    });
    armPositionsLivePoll(true);
    if (opts && opts.showTrades) openTradesWindow();
  }
  function closePositions() {
    hideNoteStarTip();
    armPositionsLivePoll(false);
    $("positionsBackdrop").hidden = true;
    $("positionsDrawer").hidden = true;
  }


  let chartReq = 0;
  async function fetchChartPayload(symbol, market, interval, req) {
    const url = `/api/chart?symbol=${encodeURIComponent(symbol)}&market=${encodeURIComponent(market)}&interval=${encodeURIComponent(interval)}&strategy=${encodeURIComponent(ui.strategy || "channel_local")}`;
    const res = await fetch(url, { cache: "no-store" });
    if (req !== chartReq) return { aborted: true };
    if (res.status === 503) return { status: 503 };
    if (!res.ok) return { status: res.status, ok: false };
    const data = await res.json();
    if (req !== chartReq) return { aborted: true };
    return { status: 200, ok: true, data };
  }

  async function loadChart() {
    // 2026-12-08 店小二：面板不再看 1 分钟——任何入口把周期设成 1m 时回落到 5m。
    if (HIDDEN_DISPLAY_INTERVALS.includes(ui.interval)) ui.interval = "5m";
    const symbol = ui.symbol;
    const interval = ui.interval;
    let market = effectiveMarket();
    ui.chartMarket = market;
    sendWatch();
    const req = ++chartReq;
    const marketCn = MARKET_CN[market] || market;
    const intervalCn = INTERVAL_CN[interval] || interval;
    if ($("chartTitle")) $("chartTitle").textContent = symbol + " " + marketCn + " · " + intervalCn;
    paintOiBadge(symbol);
    const stale =
      lastChartData &&
      (lastChartData.symbol !== symbol || lastChartData.market !== market || lastChartData.interval !== interval);
    if (stale) {
      // Never leave the previous symbol's candles/TP/SL on screen under a new title.
      clearChartSeries();
      lastChartData = null;
      if ($("chartResonance")) $("chartResonance").hidden = true;
      if ($("ema120Badge")) $("ema120Badge").hidden = true;
      if ($("channelBadge")) $("channelBadge").hidden = true;
      if ($("chartChannelState")) { $("chartChannelState").hidden = true; $("chartChannelState").innerHTML = ""; }
      setChartFoot("正在加载 " + symbol + " …", "busy");
    }
    try {
      let got = await fetchChartPayload(symbol, market, interval, req);
      if (got.aborted) return;
      if (got.status === 503) {
        setChartFoot("行情尚未就绪，正在重试…", "busy");
        setTimeout(() => { if (req === chartReq) loadChart(); }, 800);
        return;
      }
      // If this market has no chart (e.g. futures IP-ban after tradfi), try the symbol's other markets.
      if (!got.ok) {
        const alts = availableMarkets(symbol).filter((m) => m !== market);
        for (const alt of alts) {
          const retry = await fetchChartPayload(symbol, alt, interval, req);
          if (retry.aborted) return;
          if (retry.ok && retry.data && (retry.data.candles || []).length) {
            market = alt;
            ui.chartMarket = alt;
            got = retry;
            break;
          }
        }
      }
      if (!got.ok) {
        clearChartSeries();
        lastChartData = null;
        if ($("chartResonance")) $("chartResonance").hidden = true;
        setChartFoot("暂时没有这张图的数据。该标的可能只有另一种市场，或扫描尚未覆盖。", "error");
        return;
      }
      const data = got.data;
      if (data.symbol && data.symbol !== ui.symbol) return;
      if (data.interval && data.interval !== ui.interval) return;
      if (data.market && data.market !== market) return;
      const candles = data.candles || [];
      if (!candles.length) {
        clearChartSeries();
        lastChartData = null;
        setChartFoot("这张图没有可用 K 线。", "error");
        return;
      }
      renderChart(data);
      const mtf = data.ema120_mtf || {};
      if (mtf.pending && req === chartReq) {
        setTimeout(() => {
          if (req !== chartReq) return;
          fetchChartPayload(symbol, market, interval, req).then((again) => {
            if (again.aborted || !again.ok || !again.data) return;
            if (again.data.symbol && again.data.symbol !== ui.symbol) return;
            if (again.data.interval && again.data.interval !== ui.interval) return;
            renderChart(again.data);
          }).catch(() => {});
        }, 350);
      }
    } catch (err) {
      if (req !== chartReq) return;
      clearChartSeries();
      lastChartData = null;
      setChartFoot("读取图数据失败：" + err, "error");
    }
  }

  async function loadState() {
    try {
      const res = await fetch("/api/state", { cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const s = await res.json();
      lastState = s;
      syncPosCacheFromState(s);
      paintLivePoolPnl();
      // t1891 左侧持仓长说明已收起，不再把 API 说明写进 #posLegend。
      ui.universe = s.universe || (s.symbols || []).map((sym) => ({ symbol: sym, name: sym, category: "crypto", markets: s.markets || [] }));
      applySpotMarketGate();
      if (!SHOW_SPOT_MARKET) {
        const ok = (ui.universe || []).some((r) => r.symbol === ui.symbol && (r.markets || []).includes("futures_um"));
        if (!ok) {
          const first = (ui.universe || []).find((r) => (r.markets || []).includes("futures_um"));
          if (first) ui.symbol = first.symbol;
        }
      }
      buildIntervalTabs(s.intervals || ["15m", "1h", "4h", "1d"]);
      renderHeader(s);
      renderSymbolList();
      refreshFuturesVolume24(false);
      if (s.oi && s.oi.items) applyOiPayload(s.oi);
      else refreshOiWatch(false);
      highlightTabs();
      renderReco(s);
      renderTable(s);
      renderTrades(s);
      renderRadar(s);
      maybeSignalToasts(s);
      if (s.ready && s.scanned_at !== ui.lastScannedAt) {
        ui.lastScannedAt = s.scanned_at;
        loadChart();
      }
    } catch (err) {
      $("scanStatus").textContent = "无法连接本机服务，请确认 run.bat 仍在运行";
    }
  }

  applyKlineHeight(currentKlineHeight(), false);
  bindKlineResize();
  applySpotMarketGate();
  document.querySelectorAll(".market-switch button").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!SHOW_SPOT_MARKET && btn.dataset.market !== "futures_um") return;
      ui.market = btn.dataset.market;
      if (ui.market !== "all") ui.chartMarket = ui.market;
      highlightTabs();
      loadChart();
      renderTable(lastState || {});
    });
  });
  document.querySelectorAll(".cat-switch button").forEach((btn) => {
    btn.addEventListener("click", () => {
      const prev = ui.symbol;
      ui.category = btn.dataset.cat;
      if (ui.category === "tradfi") {
        loadRwaAi(false);
        if (rwaCatalog.showFullDir) loadRwaCatalog(false);
      }
      renderRwaNote();
      renderRwaAiPanel();
      highlightTabs();
      renderSymbolList();
      renderTable(lastState || {});
      if (ui.symbol !== prev) loadChart();
    });
  });
  if ($("btnRwaAiAll")) {
    $("btnRwaAiAll").addEventListener("click", () => {
      rwaAiState.showAll = !rwaAiState.showAll;
      if (rwaAiState.collapsed) rwaAiState.collapsed = false;
      renderRwaAiPanel();
    });
  }
  if ($("btnRwaAiRefresh")) {
    $("btnRwaAiRefresh").addEventListener("click", () => loadRwaAi(true));
  }
  if ($("btnRwaAiToggle")) {
    $("btnRwaAiToggle").addEventListener("click", () => {
      rwaAiState.collapsed = !rwaAiState.collapsed;
      renderRwaAiPanel();
    });
  }
  $("symbolSearch").addEventListener("input", (e) => {
    ui.search = e.target.value || "";
    renderSymbolList();
    renderTable(lastState || {});
  });
  $("btnRefresh").addEventListener("click", async () => {
    $("scanStatus").textContent = "已请求立即扫描…";
    try { await fetch("/api/refresh", { method: "POST" }); } catch (err) { $("scanStatus").textContent = "请求刷新失败"; }
    setTimeout(loadState, 800);
  });
  $("btnReset").addEventListener("click", async () => {
    if (!window.confirm("确定清空本地纸面账本？")) return;
    try { await fetch("/api/ledger/reset", { method: "POST" }); await loadState(); } catch (err) { alert("重置失败：" + err); }
  });
  $("btnSettings").addEventListener("click", openSettings);
  $("btnCloseSettings").addEventListener("click", closeSettings);
  $("settingsBackdrop").addEventListener("click", closeSettings);
  $("btnPositions").addEventListener("click", () => openPositions());
  $("btnClosePositions").addEventListener("click", closePositions);
  $("positionsBackdrop").addEventListener("click", closePositions);
  const btnToggleTrades = $("btnToggleTrades");
  if (btnToggleTrades) btnToggleTrades.addEventListener("click", toggleTradesDetails);
  const btnTradesFromLog = $("btnTradesFromLog");
  if (btnTradesFromLog) btnTradesFromLog.addEventListener("click", openTradesWindow);
  window.addEventListener("focus", syncTradesButtons);
  window.addEventListener("beforeunload", () => {
    if (tradesWindowOpen()) {
      try { tradesWin.close(); } catch (e) {}
    }
  });
  $("btnRefreshPositions").addEventListener("click", () => loadPositionsView(true));
  $("inpKey").addEventListener("input", () => { $("inpKey").dataset.dirty = "1"; });
  $("inpSecret").addEventListener("input", () => { $("inpSecret").dataset.dirty = "1"; });

  function settingsPayload() {
    const clampLev = (el) => {
      const n = Number($(el).value);
      if (!Number.isFinite(n)) return undefined;
      return Math.min(10, Math.max(1, Math.round(n)));
    };
    const body = {
      use_testnet: $("inpTestnet").checked,
      autotrade_enabled: $("inpAuto").checked,
      trade_fraction: Number($("inpFrac").value),
      max_notional_usdt: Number($("inpMax").value),
      min_notional_usdt: Number($("inpMin").value),
    };
    const paperLev = clampLev("inpPaperLev");
    const liveLev = clampLev("inpLiveLev");
    if (paperLev !== undefined) body.paper_leverage = paperLev;
    if (liveLev !== undefined) body.autotrade_leverage = liveLev;
    if ($("inpKey").dataset.dirty === "1" && $("inpKey").value.trim()) body.api_key = $("inpKey").value.trim();
    if ($("inpSecret").dataset.dirty === "1" && $("inpSecret").value.trim()) body.api_secret = $("inpSecret").value.trim();
    return body;
  }

  $("btnSaveSettings").addEventListener("click", async () => {
    const msg = $("settingsMsg");
    msg.textContent = "正在保存…";
    msg.className = "settings-msg";
    try {
      const res = await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(settingsPayload()) });
      const data = await res.json();
      $("inpKey").value = "";
      $("inpSecret").value = "";
      $("inpKey").dataset.dirty = "";
      $("inpSecret").dataset.dirty = "";
      fillSettings({ autotrade: data });
      msg.textContent = data.autotrade_armed ? "已保存。自动交易已开启，将按规则真实下单。" : "已保存。自动交易关闭，仅提醒与纸面记账。";
      msg.className = "settings-msg ok";
      await loadState();
    } catch (err) {
      msg.textContent = "保存失败：" + err;
      msg.className = "settings-msg err";
    }
  });

  $("btnTest").addEventListener("click", async () => {
    const msg = $("settingsMsg");
    msg.textContent = "正在测试连接…";
    msg.className = "settings-msg";
    try {
      const res = await fetch("/api/settings/test-connection", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settingsPayload()),
      });
      const data = await res.json();
      msg.textContent = data.message || (data.ok ? "连接成功" : "连接失败");
      msg.className = "settings-msg " + (data.ok ? "ok" : "err");
      await loadState();
    } catch (err) {
      msg.textContent = "测试失败：" + err;
      msg.className = "settings-msg err";
    }
  });


  const aiState = { status: null, busy: false, active: "claude", setupOpen: false };

  function setAiSetupOpen(open) {
    aiState.setupOpen = !!open;
    const wrap = $("aiSetupWrap");
    if (wrap) wrap.hidden = !aiState.setupOpen;
    const btn = $("btnAiAccess");
    if (btn) {
      btn.classList.toggle("is-open", aiState.setupOpen);
      btn.setAttribute("aria-expanded", aiState.setupOpen ? "true" : "false");
      btn.textContent = aiState.setupOpen ? "收起模型设置" : "模型与密钥设置";
    }
  }

  function toggleAiSetup() {
    setAiSetupOpen(!aiState.setupOpen);
  }

  function aiActiveMeta() {
    const st = aiState.status || {};
    const list = st.providers || [];
    return list.find((p) => p.id === aiState.active) || list[0] || null;
  }

  function renderAiProviders() {
    const box = $("aiProviders");
    if (!box) return;
    const list = (aiState.status && aiState.status.providers) || [];
    box.innerHTML = "";
    list.forEach((p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.id = p.id;
      if (p.id === aiState.active) btn.classList.add("is-on");
      if (p.has_key) btn.classList.add("has-key");
      btn.innerHTML = `<span class="dot"></span>${p.name}`;
      btn.addEventListener("click", () => selectAiProvider(p.id));
      box.appendChild(btn);
    });
  }

  function fillAiForm() {
    const p = aiActiveMeta();
    if (!p) return;
    const model = $("aiModel");
    const base = $("aiBaseUrl");
    const key = $("aiKey");
    const list = $("aiModelList");
    const baseWrap = $("aiBaseWrap");
    model.value = p.model || p.default_model || "";
    list.innerHTML = (p.models || []).map((m) => `<option value="${m}"></option>`).join("");
    const picks = $("aiModelPicks");
    if (picks) {
      const cur = model.value.trim();
      picks.innerHTML = (p.models || []).map((m) =>
        `<button type="button" class="ai-model-chip${m === cur ? " is-on" : ""}" data-m="${m}">${m}</button>`
      ).join("");
      picks.querySelectorAll(".ai-model-chip").forEach((b) => {
        b.addEventListener("click", () => {
          model.value = b.getAttribute("data-m") || "";
          picks.querySelectorAll(".ai-model-chip").forEach((x) => x.classList.toggle("is-on", x === b));
        });
      });
    }
    base.value = p.base_url || "";
    baseWrap.style.display = p.needs_base_url || (p.id === "custom") ? "" : "none";
    if (!p.needs_base_url && p.id !== "custom") {
      base.placeholder = p.base_url || "官方默认地址，一般无需修改";
    }
    if (p.has_key) {
      key.value = p.api_key_masked || "********";
      key.placeholder = "已保存（掩码显示，留空或保持掩码则不改密钥）";
    } else {
      key.value = "";
      key.placeholder = "尚未配置，在此粘贴后点保存";
    }
    const setup = $("aiSetupStatus");
    if (!setup.dataset.sticky) {
      setup.textContent = p.has_key
        ? ("已在本机保存 " + p.name + " 密钥（" + (p.api_key_masked || "********") + "）")
        : ("尚未配置 " + p.name + " 的 API Key");
      setup.className = "scan-status";
    }
  }

  async function loadAiStatus() {
    const res = await fetch("/api/ai/status", { cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const st = await res.json();
    aiState.status = st;
    if (!aiState.active || !(st.providers || []).some((p) => p.id === aiState.active)) {
      aiState.active = st.active_provider || (st.providers && st.providers[0] && st.providers[0].id) || "claude";
    }
    renderAiProviders();
    fillAiForm();
    return st;
  }

  async function loadAiHistory() {
    try {
      const res = await fetch("/api/ai/history", { cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      renderAiHistory(data.items || []);
    } catch (err) { /* 历史是附加能力 */ }
  }

  function renderAiHistory(items) {
    const box = $("aiHistory");
    if (!box) return;
    const rows = (items || []).slice().reverse();
    if (!rows.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = rows.slice(0, 8).map((it, idx) => {
      const title = (it.provider_name || it.provider || "") + " · " + (it.model || "") + " · " + (it.ts || "");
      const prompt = (it.prompt || "").replace(/</g, "&lt;").slice(0, 80);
      return `<div class="ai-hist-item" data-idx="${idx}" title="点击查看这次回复">${title}<br>${prompt}</div>`;
    }).join("");
    box.querySelectorAll(".ai-hist-item").forEach((el) => {
      el.addEventListener("click", () => {
        const it = rows[Number(el.dataset.idx)];
        if (!it) return;
        $("aiResult").className = "ai-result";
        $("aiResult").textContent = it.text || "";
        $("aiResultMeta").textContent = (it.provider_name || it.provider || "") + " / " + (it.model || "") + " · " + (it.ts || "") + (it.used_chart_context ? " · 含图表上下文" : "");
      });
    });
    const latest = rows[0];
    if (latest && latest.text && $("aiResult").dataset.filled !== "1") {
      $("aiResult").className = "ai-result";
      $("aiResult").textContent = latest.text;
      $("aiResultMeta").textContent = (latest.provider_name || "") + " / " + (latest.model || "") + " · " + (latest.ts || "") + "（最近一次）";
    }
  }

  async function selectAiProvider(id) {
    aiState.active = id;
    $("aiSetupStatus").dataset.sticky = "";
    renderAiProviders();
    fillAiForm();
    try {
      await fetch("/api/ai/select", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider: id }),
      });
    } catch (err) { /* 选择失败不挡本地切换 */ }
  }

  function aiFormPayload() {
    const key = ($("aiKey").value || "").trim();
    const payload = {
      provider: aiState.active,
      model: ($("aiModel").value || "").trim(),
      base_url: ($("aiBaseUrl").value || "").trim(),
    };
    if (key && !/^\*+$/.test(key) && !key.startsWith("********") && !key.startsWith("••••")) {
      payload.api_key = key;
    }
    return payload;
  }

  async function saveAiSettings() {
    const msg = $("aiSetupStatus");
    msg.dataset.sticky = "1";
    msg.textContent = "正在保存到本机…";
    msg.className = "scan-status";
    try {
      const res = await fetch("/api/ai/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(aiFormPayload()),
      });
      const data = await res.json();
      if (!res.ok) throw new Error((data && (data.detail || data.message)) || ("HTTP " + res.status));
      aiState.status = data;
      renderAiProviders();
      fillAiForm();
      const p = aiActiveMeta();
      msg.textContent = p && p.has_key ? ("已保存 " + p.name) : "已保存";
      msg.className = "scan-status ok";
    } catch (err) {
      msg.textContent = "保存失败：" + err;
      msg.className = "scan-status err";
    }
  }

  async function testAiConnection() {
    const msg = $("aiSetupStatus");
    msg.dataset.sticky = "1";
    msg.textContent = "正在测试连接…";
    msg.className = "scan-status";
    $("btnAiTest").disabled = true;
    try {
      const res = await fetch("/api/ai/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(aiFormPayload()),
      });
      const data = await res.json();
      msg.textContent = data.message || (data.ok ? "连接成功" : "连接失败");
      msg.className = "scan-status " + (data.ok ? "ok" : "err");
    } catch (err) {
      msg.textContent = "测试失败：" + err;
      msg.className = "scan-status err";
    } finally {
      $("btnAiTest").disabled = false;
    }
  }

  async function clearAiKey() {
    const p = aiActiveMeta();
    const name = p ? p.name : "当前提供商";
    if (!window.confirm("确定清除本机保存的 " + name + " API Key？")) return;
    const msg = $("aiSetupStatus");
    msg.dataset.sticky = "1";
    try {
      const res = await fetch("/api/ai/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider: aiState.active }),
      });
      const data = await res.json();
      aiState.status = data;
      renderAiProviders();
      fillAiForm();
      msg.textContent = "已清除 " + name + " 的本机密钥";
      msg.className = "scan-status ok";
    } catch (err) {
      msg.textContent = "清除失败：" + err;
      msg.className = "scan-status err";
    }
  }

  function chartContextPayload() {
    if (!$("aiIncludeChart").checked) return null;
    const chart = lastChartData || {};
    const candles = (chart.candles || []).slice(-20).map((b) => ({
      time: b.time, open: b.open, high: b.high, low: b.low, close: b.close,
    }));
    return {
      symbol: ui.symbol,
      market: ui.chartMarket || effectiveMarket(),
      interval: ui.interval,
      price: (chart.live_price != null ? chart.live_price : null),
      candles,
    };
  }

  async function sendAiQuery() {
    if (aiState.busy) return;
    const prompt = ($("alphaPrompt").value || "").trim();
    const resultEl = $("aiResult");
    const meta = $("aiResultMeta");
    const status = $("aiQueryStatus");
    if (!prompt) {
      status.textContent = "请先输入提示词";
      status.className = "scan-status err";
      return;
    }
    const p = aiActiveMeta();
    if (p && !p.has_key) {
      resultEl.className = "ai-result is-error";
      resultEl.textContent = "尚未配置 " + p.name + " 的 API Key";
      setAiSetupOpen(true);
      resultEl.dataset.filled = "1";
      meta.textContent = "未配置密钥";
      status.textContent = "请先配置密钥";
      status.className = "scan-status err";
      return;
    }
    aiState.busy = true;
    $("btnAiSend").disabled = true;
    status.textContent = "正在向 " + ((p && p.name) || "所选模型") + " 官方 API 发送查询…";
    status.className = "scan-status";
    resultEl.className = "ai-result is-loading";
    const fold = $("aiResultFold");
    if (fold) fold.open = true;
    resultEl.textContent = "等待模型返回…";
    resultEl.dataset.filled = "1";
    const body = {
      provider: aiState.active,
      prompt,
      include_chart_context: !!$("aiIncludeChart").checked,
    };
    const chart = chartContextPayload();
    if (chart) body.chart = chart;
    try {
      const res = await fetch("/api/ai/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (data.ok && data.text) {
        resultEl.className = "ai-result";
        resultEl.textContent = data.text;
        const rec = data.record || {};
        meta.textContent = ((rec.provider_name || (p && p.name) || "") + " / " + (rec.model || (p && p.model) || "") + (rec.elapsed_ms ? (" · " + rec.elapsed_ms + "ms") : "") + (rec.used_chart_context ? " · 已附加图表上下文" : ""));
        status.textContent = "已显示模型返回";
        status.className = "scan-status ok";
        await loadAiHistory();
      } else {
        resultEl.className = "ai-result is-error";
        resultEl.textContent = data.message || "查询未完成，没有模型回复可显示。";
        meta.textContent = "调用未成功，未编造回复";
        status.textContent = data.message || "查询失败";
        status.className = "scan-status err";
      }
    } catch (err) {
      resultEl.className = "ai-result is-error";
      resultEl.textContent = "查询失败：" + err;
      meta.textContent = "本机请求出错";
      status.textContent = "查询失败";
      status.className = "scan-status err";
    } finally {
      aiState.busy = false;
      $("btnAiSend").disabled = false;
    }
  }

  function initAiPanel() {
    if (!$("aiCard")) return;
    setAiSetupOpen(false);
    if ($("btnAiAccess")) $("btnAiAccess").addEventListener("click", toggleAiSetup);
    $("btnAiSave").addEventListener("click", saveAiSettings);
    $("btnAiTest").addEventListener("click", testAiConnection);
    $("btnAiClear").addEventListener("click", clearAiKey);
    $("btnAiSend").addEventListener("click", sendAiQuery);
    $("alphaPrompt").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        sendAiQuery();
      }
    });
    loadAiStatus().catch((err) => {
      $("aiSetupStatus").textContent = "无法读取 AI 接入配置：" + err;
      $("aiSetupStatus").className = "scan-status err";
    });
    loadAiHistory();
  }


  window.__csChartDebug = {
    info() {
      const n = (lastChartData && lastChartData.candles) ? lastChartData.candles.length : 0;
      let range = null, size = null;
      try { range = klineChart ? klineChart.timeScale().getVisibleLogicalRange() : null; } catch (e) { range = String(e); }
      const el = $("klineChart");
      if (el) size = { w: el.clientWidth, h: el.clientHeight };
      return {
        symbol: ui.symbol, market: effectiveMarket(), interval: ui.interval,
        bars: n, range, rangeOk: visibleRangeOk(klineChart, n), size,
        title: ($("chartTitle") || {}).textContent || ""
      };
    },
    simulateWornState() {
      if (!klineChart) return { ok: false, reason: "no chart" };
      try { klineChart.priceScale("right").applyOptions({ autoScale: false }); } catch (e) {}
      try { klineChart.timeScale().setVisibleLogicalRange({ from: 8000, to: 8300 }); } catch (e) {}
      try { macdChart && macdChart.timeScale().setVisibleLogicalRange({ from: 8000, to: 8300 }); } catch (e) {}
      if (lastChartData && lastChartData.candles && lastChartData.candles.length) {
        const last = lastChartData.candles[lastChartData.candles.length - 1];
        const forming = {
          symbol: lastChartData.symbol || ui.symbol,
          market: lastChartData.market || effectiveMarket(),
          interval: lastChartData.interval || ui.interval,
          time: last.time, open: last.open, high: last.high, low: last.low, close: last.close
        };
        for (let i = 0; i < 1800; i += 1) applyForming(forming);
      }
      try { klineChart.applyOptions({ width: 0, height: 0 }); } catch (e) {}
      return this.info();
    }
  };

  initTheme();
  initAiPanel();
  initLogoMenu();
  initStrategySwitch();
  connectLive();
  pollQuotes();
  loadState().then(() => {
    if (location.hash === "#settings") openSettings();
    if (location.hash === "#positions") openPositions();
  });

  let statePollTimer = 0;
  function armStatePoll() {
    clearTimeout(statePollTimer);
    const ready = !!(lastState && lastState.ready);
    statePollTimer = setTimeout(() => {
      loadState().finally(armStatePoll);
    }, ready ? ui.pollMs : 1000);
  }


  function intervalSec(iv) {
    return ({ "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400 })[iv] || 3600;
  }
  function lastClosedCandle(data) {
    const bars = (data && data.candles) || [];
    if (!bars.length) return null;
    const step = intervalSec(data.interval);
    const now = Date.now() / 1000;
    const last = bars[bars.length - 1];
    const t = Number(last && last.time);
    if (Number.isFinite(t) && now < t + step - 1) {
      return bars.length >= 2 ? bars[bars.length - 2] : null;
    }
    return last;
  }
  function formatEmaStatus(data) {
    const mtf = (data && data.ema120_mtf) || {};
    const daily = (data && data.ema120_daily) || {};
    const d = (mtf.intervals && mtf.intervals["1d"]) || daily;
    if (d && (d.state_cn || d.ok)) {
      const name = d.state_cn || "";
      if (d.ema_ready && d.dist_pct != null && Number.isFinite(Number(d.dist_pct))) {
        const n = Number(d.dist_pct);
        return name + "，距均线 " + (n > 0 ? "+" : "") + n.toFixed(2) + "%";
      }
      if (d.dist_high_pct != null && Number.isFinite(Number(d.dist_high_pct))) {
        const n = Number(d.dist_high_pct);
        return name + "，距高点 " + (n > 0 ? "+" : "") + n.toFixed(2) + "%";
      }
      return name;
    }
    if (mtf.summary) return String(mtf.summary).split("；")[0];
    return "";
  }
  function strategyJudgment(data) {
    const st = (data && data.strategy) || {};
    const latest = st.latest;
    const closed = lastClosedCandle(data);
    const closedT = closed ? Number(closed.time) : null;
    let fresh = false;
    if (latest && latest.time != null && closedT != null) {
      fresh = Number(latest.time) === closedT;
    }
    const symbol = (data && data.symbol) || ui.symbol;
    const items = ((lastState && lastState.positions) || {}).items || [];
    const pos = items.filter((p) => p && p.symbol === symbol && (p.side === "long" || p.side === "short") && p.source !== "test");
    const realPos = pos.filter((p) => p.source === "binance");
    const holdPos = realPos.length ? realPos : pos;
    let verdict = "观望";
    if (fresh && latest.side === "long") verdict = "买入";
    else if (fresh && latest.side === "short") verdict = "卖出做空";
    else if (holdPos.length) verdict = "持有";
    let status = formatEmaStatus(data);
    if (!status && latest && latest.reason) {
      status = (fresh ? "" : "最近已收盘信号已过：") + ((latest.side === "long" ? "买 " : "卖 ") + latest.reason);
    }
    if (verdict === "持有" && holdPos.length) {
      const p = holdPos[0];
      const src = p.source === "binance" ? "账户持仓" : "纸面持仓";
      const side = p.side === "short" ? "空头" : "多头";
      status = (status ? status + "。" : "") + src + side;
    }
    if (!status) status = "当前没有新的已收盘买卖点";
    return { verdict: verdict, status: status };
  }
  let strategyTipTimer = 0;
  let strategyTipAnchor = null;
  function fillStrategyTip() {
    const tip = $("strategyTip");
    if (!tip) return;
    const j = strategyJudgment(lastChartData || {});
    tip.dataset.verdict = j.verdict;
    const v = $("strategyTipVerdict");
    const s = $("strategyTipStatus");
    if (v) v.textContent = j.verdict;
    if (s) s.textContent = j.status;
  }
  function placeStrategyTip(btn) {
    const tip = $("strategyTip");
    if (!tip || !btn) return;
    tip.hidden = false;
    fillStrategyTip();
    const r = btn.getBoundingClientRect();
    const tw = tip.offsetWidth || 180;
    let left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    tip.style.left = left + "px";
    tip.style.top = (r.bottom + 10) + "px";
    const arrow = tip.querySelector(".strategy-tip-arrow");
    if (arrow) {
      const ax = r.left + r.width / 2 - left - 6;
      arrow.style.left = Math.max(10, Math.min(ax, tw - 16)) + "px";
    }
  }
  function showStrategyTip(btn) {
    clearTimeout(strategyTipTimer);
    strategyTipAnchor = btn;
    placeStrategyTip(btn);
  }
  function hideStrategyTipSoon() {
    clearTimeout(strategyTipTimer);
    strategyTipTimer = setTimeout(() => {
      const tip = $("strategyTip");
      if (tip) tip.hidden = true;
      strategyTipAnchor = null;
    }, 160);
  }
  function bindStrategyTipShell() {
    const tip = $("strategyTip");
    if (!tip || tip.dataset.bound) return;
    tip.dataset.bound = "1";
    tip.addEventListener("pointerenter", () => clearTimeout(strategyTipTimer));
    tip.addEventListener("pointerleave", hideStrategyTipSoon);
    window.addEventListener("resize", () => {
      if (strategyTipAnchor && tip && !tip.hidden) placeStrategyTip(strategyTipAnchor);
    });
  }


  function renderStrategySwitch() {
    const box = $("strategySwitch");
    if (!box) return;
    const raw = strategyCatalog.length ? strategyCatalog : [
      { id: "channel_local", short: "通道箱体", name: "本机通道/箱体", enabled: true },
      { id: "ema_cross", short: "EMA9/26交叉", name: "EMA9/26 均线交叉（1h 主力）", enabled: true },
      { id: "donchian", short: "唐奇安突破", name: "Donchian 20/10 通道突破（4h 主力）", enabled: true },
      { id: "supertrend", short: "Supertrend", name: "Supertrend(10,3) 趋势线（4h 共振）", enabled: true },
    ];
    // 暂时只展示 enabled !== false 的四项（后端会标 enabled）
    const items = raw.filter((s) => s && s.enabled !== false);
    if (!items.some((s) => s.id === ui.strategy)) {
      ui.strategy = (items[0] && items[0].id) || "channel_local";
    }
    box.innerHTML = "";
    bindStrategyTipShell();
    items.forEach((s) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = s.short || s.name;
      btn.setAttribute("aria-label", s.short || s.name || "策略");
      if (s.id === ui.strategy) btn.classList.add("is-on");
      btn.addEventListener("click", () => {
        if (ui.strategy === s.id) return;
        ui.strategy = s.id;
        renderStrategySwitch();
        loadChart();
      });
      btn.addEventListener("pointerenter", () => showStrategyTip(btn));
      btn.addEventListener("pointerleave", hideStrategyTipSoon);
      box.appendChild(btn);
    });
  }

  async function initStrategySwitch() {
    try {
      const res = await fetch("/api/strategies", { cache: "no-store" });
      if (res.ok) {
        const data = await res.json();
        strategyCatalog = data.items || [];
      }
    } catch (err) { /* 使用默认 */ }
    renderStrategySwitch();
  }
  armStatePoll();
  setInterval(pollQuotes, ui.quoteMs || 1000);
  setInterval(() => refreshFuturesVolume24(false), VOL24_TTL_MS);
  refreshFuturesVolume24(false);
  setInterval(() => refreshOiWatch(false), OI_POLL_MS);
  refreshOiWatch(false);
  const DEFAULT_ALPHA_PROMPT_ALL = `1. 代币属于 BSC 链
2. 代币已经上市币安合约
3. 如果其他交易所也有现货、合约，请列出
4. IO/市值 不小于 30%
5. IO 按 U 本位计算不低于 5M
6. 代币近一年没有超过 1000% 涨幅`;
  const DEFAULT_ALPHA_PROMPT_FUTURES = `1. 代币属于 BSC 链
2. 代币已经上市币安合约
3. 如果其他交易所也有合约，请列出
4. IO/市值 不小于 30%
5. IO 按 U 本位计算不低于 5M
6. 代币近一年没有超过 1000% 涨幅`;
  const DEFAULT_ALPHA_PROMPT = SHOW_SPOT_MARKET ? DEFAULT_ALPHA_PROMPT_ALL : DEFAULT_ALPHA_PROMPT_FUTURES;
  function spotSafePrompt(text) {
    if (SHOW_SPOT_MARKET || !text) return text;
    return String(text)
      .replace(/如果其他交易所也有现货、合约，请列出/g, "如果其他交易所也有合约，请列出")
      .replace(/现货、/g, "")
      .replace(/、现货/g, "")
      .replace(/现货/g, "合约");
  }

  function fmtCompact(n, suffix) {
    if (n == null || !Number.isFinite(Number(n))) return "暂无数据";
    const v = Number(n);
    if (Math.abs(v) >= 1e6) return (v / 1e6).toFixed(2) + "M" + (suffix || "");
    if (Math.abs(v) >= 1e3) return (v / 1e3).toFixed(2) + "K" + (suffix || "");
    return v.toFixed(2) + (suffix || "");
  }

  function renderAlphaSteps(steps) {
    const el = $("alphaSteps");
    if (!el) return;
    if (!steps || !steps.length) {
      el.innerHTML = `<li class="muted">尚未开始</li>`;
      return;
    }
    el.innerHTML = steps.map((s) => {
      const st = s.status || "wait";
      const detail = s.detail ? `<span class="detail">${s.detail}</span>` : "";
      return `<li class="${st}"><span class="flow-dot"></span><div><b>${s.title || s.id || ""}</b>${detail}</div></li>`;
    }).join("");
  }

  function renderAlphaJob(job) {
    if (!job) return;
    const counts = job.counts || {};
    $("alphaTotal").textContent = counts.total != null ? counts.total : "—";
    $("alphaKept").textContent = counts.kept != null ? counts.kept : "—";
    $("alphaDrop").textContent = counts.eliminated != null ? counts.eliminated : "—";
    renderAlphaSteps(job.steps || []);
    if (job.logs && job.logs.length) $("alphaLog").textContent = job.logs.join("\n");
    const st = $("alphaStatus");
    if (job.status === "running") st.textContent = "正在筛选…";
    else if (job.status === "done") st.textContent = "筛选完成（本机规则，未调用云端模型）";
    else if (job.status === "error") st.textContent = "筛选中断：" + (job.error || "");
    if (job.status === "done" || (job.results && job.results.length)) renderAlphaResults(job);
  }

  function renderAlphaResults(job) {
    const body = $("alphaBody");
    const rows = job.results || [];
    const hint = $("alphaResultHint");
    if (job.status === "running" && !rows.length) return;
    if (!rows.length) {
      hint.hidden = true;
      hint.textContent = "";
      const sample = (job.eliminated_sample || []).slice(0, 8).map((r) => `${r.symbol || "?"}：${r.eliminate_reason || ""}`).join("；");
      body.innerHTML = `<tr><td colspan="8" class="muted">无通过结果</td></tr>`;
      return;
    }
    hint.hidden = false;
    hint.textContent = `通过 ${rows.length} 个`;
    body.innerHTML = rows.map((r) => {
      const fut = (r.binance_futures || []).join(", ") || "—";
      const others = formatOtherExchanges(r);
      const io = r.io_usdt == null ? "暂无数据" : fmtCompact(r.io_usdt, " USDT");
      const cap = r.market_cap == null ? "暂无数据" : fmtCompact(r.market_cap, " USDT");
      const ratio = r.io_mcap == null ? "暂无数据" : (r.io_mcap * 100).toFixed(1) + "%";
      const gain = r.year_gain == null ? "暂无数据" : (r.year_gain * 100).toFixed(1) + "%" + (r.year_gain_note ? `（${r.year_gain_note}）` : "");
      return `<tr>
        <td><b>${r.symbol || ""}</b><div class="muted">${r.name || ""}</div></td>
        <td>${r.chain || "暂无数据"}</td>
        <td>${fut}${(SHOW_SPOT_MARKET && r.binance_spot_on) ? `<div class="muted">现货 ${ (r.binance_spot || []).join(", ") }</div>` : ""}</td>
        <td class="ex-cell">${others}</td>
        <td>${io}${r.io_note && r.io_usdt != null ? `<div class="muted">${r.io_note}</div>` : ""}</td>
        <td>${cap}</td>
        <td>${ratio}</td>
        <td>${gain}</td>
      </tr>`;
    }).join("");
  }

  let alphaSource = null;
  async function runAlphaScreen() {
    const prompt = ($("alphaPrompt").value || "").trim() || DEFAULT_ALPHA_PROMPT;
    $("btnAlphaRun").disabled = true;
    $("alphaStatus").textContent = "已提交，正在启动检索…";
    $("alphaLog").textContent = "开始…";
    $("alphaBody").innerHTML = `<tr><td colspan="8" class="muted">正在筛选…</td></tr>`;
    try {
      const res = await fetch("/api/alpha/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt }),
      });
      const data = await res.json();
      if (!data.job_id) throw new Error("未返回任务编号");
      if (alphaSource) { try { alphaSource.close(); } catch (e) {} }
      alphaSource = new EventSource("/api/alpha/stream?job_id=" + encodeURIComponent(data.job_id));
      alphaSource.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "snapshot") renderAlphaJob(msg);
          else {
            // 轻量刷新：事件后拉一份快照也可以，这里直接合并到 UI
            if (msg.type === "log" && $("alphaLog")) {
              $("alphaLog").textContent = ($("alphaLog").textContent + "\n" + (msg.text || "")).trim();
              $("alphaLog").scrollTop = $("alphaLog").scrollHeight;
            }
            if (msg.type === "step") {
              // 拉取完整快照，保证步骤顺序
              fetch("/api/alpha/job/" + encodeURIComponent(data.job_id), { cache: "no-store" })
                .then((r) => r.json()).then(renderAlphaJob).catch(() => {});
            }
            if (msg.type === "counts") {
              if (msg.total != null) $("alphaTotal").textContent = msg.total;
              if (msg.kept != null) $("alphaKept").textContent = msg.kept;
              if (msg.eliminated != null) $("alphaDrop").textContent = msg.eliminated;
            }
            if (msg.type === "done") {
              fetch("/api/alpha/job/" + encodeURIComponent(data.job_id), { cache: "no-store" })
                .then((r) => r.json()).then((job) => { renderAlphaJob(job); $("btnAlphaRun").disabled = false; })
                .catch(() => { $("btnAlphaRun").disabled = false; });
              try { alphaSource.close(); } catch (e) {}
            }
          }
        } catch (err) { /* ignore parse */ }
      };
      alphaSource.onerror = () => {
        // 回退轮询
        const timer = setInterval(async () => {
          try {
            const job = await (await fetch("/api/alpha/job/" + encodeURIComponent(data.job_id), { cache: "no-store" })).json();
            renderAlphaJob(job);
            if (job.status && job.status !== "running") {
              clearInterval(timer);
              $("btnAlphaRun").disabled = false;
            }
          } catch (e) { /* ignore */ }
        }, 800);
        try { alphaSource.close(); } catch (e) {}
      };
    } catch (err) {
      $("alphaStatus").textContent = "提交失败：" + err;
      $("btnAlphaRun").disabled = false;
    }
  }

  if ($("alphaPrompt")) {
    // 2026-12-11：不再预填旧版 BSC 链筛币文案，保持干净输入框供 AI 问答使用
    $("alphaPrompt").value = "";
    $("alphaPrompt").addEventListener("input", () => { $("alphaPrompt").dataset.dirty = "1"; });
  }
  document.querySelectorAll("#aiQuickRow .ai-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const q = chip.getAttribute("data-q") || "";
      if ($("alphaPrompt") && q) {
        $("alphaPrompt").value = q;
        $("alphaPrompt").dataset.dirty = "1";
        $("alphaPrompt").focus();
      }
    });
  });
  if ($("btnAlphaRun")) $("btnAlphaRun").addEventListener("click", runAlphaScreen);


  function escapeHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }

  function shortExchangeName(raw) {
    let s = String(raw || "").trim();
    if (!s) return "";
    if (/^0x[a-fA-F0-9]{16,}/.test(s) || /coingecko id=/i.test(s)) return "";
    if (/(uniswap|pancakeswap|sushiswap|curve |balancer|raydium|orca |aerodrome|camelot|trader joe|pumpswap|v3 \(|v2 \(|\bpool\b)/i.test(s)) return "";
    s = s.replace(/\s+0x[a-fA-F0-9]{6,}.*$/, "").trim();
    s = s.replace(/\s+[A-Za-z0-9.]+\/[A-Za-z0-9.]+.*$/, "").trim();
    s = s.replace(/\s+(Spot|Futures|Future|Perp|Perpetual|Swap|Derivatives?)$/i, "").trim();
    if (/现货\s*\d+\s*处|合约\s*\d+\s*处/.test(s)) return "";
    return s;
  }

  function uniqueExchanges(list) {
    const out = [];
    const seen = new Set();
    (list || []).forEach((raw) => {
      const name = shortExchangeName(raw);
      const key = name.toLowerCase();
      if (!name || seen.has(key)) return;
      seen.add(key);
      out.push(name);
    });
    return out;
  }

  function formatOtherExchanges(r) {
    const spot = uniqueExchanges(r.other_spot || []);
    const futs = uniqueExchanges(r.other_futures || []).filter((n) => !spot.some((s) => s.toLowerCase() === n.toLowerCase()) ? true : true);
    // 现货与合约都列出（同行去重名称仍可同时出现在两类中，若同一所兼有则两类都保留）
    if (!spot.length && !futs.length) return "暂无数据";
    const bits = [];
    if (SHOW_SPOT_MARKET && spot.length) bits.push(`<div class="ex-line"><span class="ex-tag spot">现货</span>${escapeHtml(spot.join("、"))}</div>`);
    if (futs.length) bits.push(`<div class="ex-line"><span class="ex-tag fut">合约</span>${escapeHtml(futs.join("、"))}</div>`);
    return bits.join("");
  }

  function spaceBriefing(text) {
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    for (let i = 0; i < lines.length; i += 1) {
      out.push(lines[i]);
      const cur = lines[i];
      const next = i + 1 < lines.length ? lines[i + 1] : null;
      if (next == null) continue;
      if (!cur.trim() || !next.trim()) continue;
      if (/^\s+/.test(next)) continue;
      out.push("");
    }
    return out.join("\n");
  }

  function renderBriefing(s) {
    const el = $("briefing");
    if (!el) return;
    // Phase C：简报里的「主推荐 / 多策略共振 N对M」只按展示层改写成四道门口径与诊断备注；var/briefing.md 文件本身不改。
    const text = spaceBriefing(s.briefing || "等待简报…")
      .replace(/^- 主推荐：.*$/m, () => "- 四道门机会：" + fourDoorBriefLine())
      .replace(/^## 主推荐与非观望\s*$/m, "## 旧通道/箱体信号（仅诊断，非交易结论）")
      .replace(/多策略共振：/g, "诊断·策略同向：")
      .replace(/同意(买入|卖出)（\d+对\d+）/g, (m, d) => "同向" + (d === "买入" ? "偏多" : "偏空"));
    const esc = escapeHtml(text);
    const html = esc
      .replace(/🟢\s*/g, "")
      .replace(/🔴\s*/g, "")
      .replace(/多策略共振卖出（\d+对\d+）/g, "诊断：多策略同向偏空（非交易结论）")
      .replace(/多策略共振买入（\d+对\d+）/g, "诊断：多策略同向偏多（非交易结论）")
      .replace(/多策略共振卖出/g, "诊断：多策略同向偏空（非交易结论）")
      .replace(/多策略共振买入/g, "诊断：多策略同向偏多（非交易结论）")
      .replace(/（(\d+)对(\d+)；/g, "（")
      .replace(/(\*\*)?(诊断：多策略同向偏空（非交易结论）)(\*\*)?/g, '<span class="br-res-sell">$2</span>')
      .replace(/(\*\*)?(诊断：多策略同向偏多（非交易结论）)(\*\*)?/g, '<span class="br-res-buy">$2</span>')
      .replace(/(\*\*)?(强烈该卖|该卖【加强】|该卖)(\*\*)?/g, '<span class="br-sell">▼ $2</span>')
      .replace(/(\*\*)?(强烈该买|该买)(\*\*)?/g, '<span class="br-buy">▲ $2</span>');
    el.innerHTML = html;
  }

  function radarScore(sig) {
    const a = sig.action || "";
    if (isResonance(sig)) return 1;
    if (a.indexOf("强烈该买") >= 0 || a.indexOf("强烈该卖") >= 0) return 0.92;
    if (a.indexOf("该买") >= 0 || a.indexOf("该卖") >= 0) return 0.72;
    if (sig.retest_hold || sig.suppressed) return 0.48;
    if (sig.channel_valid || sig.box_valid) return 0.32;
    return 0.14;
  }

  function inStructure(sig) {
    const px = Number(sig && sig.price);
    if (!Number.isFinite(px)) return null;
    if (sig.box_valid && sig.box_top != null && sig.box_bottom != null) {
      return px <= Number(sig.box_top) && px >= Number(sig.box_bottom);
    }
    if (sig.channel_valid && sig.channel_upper != null && sig.channel_lower != null) {
      return px <= Number(sig.channel_upper) && px >= Number(sig.channel_lower);
    }
    return null;
  }

  function radarBaseKey(sig) {
    const explicit = String((sig && (sig.base_asset || sig.base || sig.asset)) || "").toUpperCase().trim();
    let raw = explicit || String((sig && sig.symbol) || "").toUpperCase();
    raw = raw.replace(/[:\/_-]/g, "");
    raw = raw.replace(/PERP$/i, "");
    const quotes = ["USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USD"];
    for (let i = 0; i < quotes.length; i += 1) {
      const q = quotes[i];
      if (raw.length > q.length && raw.endsWith(q)) {
        raw = raw.slice(0, -q.length);
        break;
      }
    }
    raw = raw.replace(/^(1000000|100000|10000|1000)/, "");
    return raw || String((sig && sig.symbol) || "").toUpperCase();
  }

  function preferRadarPoint(next, prev) {
    if (!prev) return true;
    if (next.score !== prev.score) return next.score > prev.score;
    const nextSpot = (next.sig && next.sig.market) === "spot";
    const prevSpot = (prev.sig && prev.sig.market) === "spot";
    if (nextSpot && !prevSpot) return true;
    return false;
  }

  function radarPoints(s) {
    const map = new Map();
    let list = (s && s.signals) || [];
    if (ui.market && ui.market !== "all") {
      list = list.filter((sig) => sig && sig.market === ui.market);
    }
    list.forEach((sig) => {
      const key = radarBaseKey(sig);
      if (!key) return;
      const score = radarScore(sig);
      const row = {
        symbol: sig.symbol || key,
        name: (sig.name || sig.symbol || key).replace(/USDT$/i, ""),
        action: sig.action,
        score,
        inBox: inStructure(sig),
        sig,
        base: key,
      };
      const prev = map.get(key);
      if (preferRadarPoint(row, prev)) map.set(key, row);
    });
    return [...map.values()];
  }

  let radarRaf = 0;
  let radarAngle = 0;
  let radarData = [];
  function renderRadar(s) {
    radarData = radarPoints(s);
    try { window.__deskRadar = { points: () => radarData.slice() }; } catch (e) {}
    const canvas = $("signalRadar");
    if (!canvas || !canvas.getContext) return;
    if (!radarRaf) tickRadar();
  }

  function tickRadar() {
    const canvas = $("signalRadar");
    if (!canvas || !canvas.getContext) { radarRaf = 0; return; }
    const ctx = canvas.getContext("2d");
    const w = canvas.width, h = canvas.height;
    const cx = w / 2, cy = h / 2, radius = Math.min(w, h) * 0.42;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = themeColors().radarFill;
    ctx.beginPath(); ctx.arc(cx, cy, radius + 10, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = "rgba(18,184,134,0.28)";
    ctx.lineWidth = 1;
    for (let i = 1; i <= 4; i++) {
      ctx.beginPath(); ctx.arc(cx, cy, radius * (i / 4), 0, Math.PI * 2); ctx.stroke();
    }
    ctx.strokeStyle = "rgba(18,184,134,0.16)";
    ctx.beginPath(); ctx.moveTo(cx - radius, cy); ctx.lineTo(cx + radius, cy); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(cx, cy - radius); ctx.lineTo(cx, cy + radius); ctx.stroke();

    const ang = radarAngle;
    const sweep = 0.95;
    const fan = ctx.createRadialGradient(cx, cy, 0, cx, cy, radius);
    fan.addColorStop(0, "rgba(18,184,134,0.02)");
    fan.addColorStop(0.45, "rgba(18,184,134,0.16)");
    fan.addColorStop(1, "rgba(18,184,134,0.42)");
    // 扫描扇形：前缘亮、尾部淡，持续旋转
    const angGrad = ctx.createConicGradient(ang - sweep, cx, cy);
    angGrad.addColorStop(0, "rgba(18,184,134,0.00)");
    angGrad.addColorStop(0.72, "rgba(18,184,134,0.05)");
    angGrad.addColorStop(0.92, "rgba(18,184,134,0.28)");
    angGrad.addColorStop(1, "rgba(46,214,160,0.55)");
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(cx, cy);
    ctx.arc(cx, cy, radius, ang - sweep, ang, false);
    ctx.closePath();
    ctx.clip();
    ctx.fillStyle = angGrad;
    ctx.fillRect(cx - radius, cy - radius, radius * 2, radius * 2);
    ctx.restore();
    ctx.strokeStyle = "rgba(18,184,134,0.95)";
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(cx, cy);
    ctx.lineTo(cx + Math.cos(ang) * radius, cy + Math.sin(ang) * radius);
    ctx.stroke();
    ctx.fillStyle = "rgba(18,184,134,0.95)";
    ctx.beginPath();
    ctx.arc(cx + Math.cos(ang) * radius, cy + Math.sin(ang) * radius, 3, 0, Math.PI * 2);
    ctx.fill();

    const pts = radarData;
    const n = Math.max(pts.length, 1);
    const now = performance.now();
    const labeled = pts
      .slice()
      .sort((a, b) => {
        const wa = (isResonance(a.sig) ? 4 : 0) + ((a.action || "").indexOf("该买") >= 0 || (a.action || "").indexOf("该卖") >= 0 ? 2 : 0) + a.score;
        const wb = (isResonance(b.sig) ? 4 : 0) + ((b.action || "").indexOf("该买") >= 0 || (b.action || "").indexOf("该卖") >= 0 ? 2 : 0) + b.score;
        return wb - wa;
      })
      .slice(0, 12)
      .map((p) => p.symbol);
    pts.forEach((p, i) => {
      const hash = [...(p.symbol || "")].reduce((s, c) => s + c.charCodeAt(0), 0);
      const theta = (i / n) * Math.PI * 2 - Math.PI / 2 + 0.11;
      const base = p.inBox === true ? 0.40 : p.inBox === false ? 0.76 : 0.60;
      const r = radius * (base + (0.10 - Math.min(0.95, p.score) * 0.10));
      const x = cx + Math.cos(theta) * r;
      const y = cy + Math.sin(theta) * r;
      const act = p.action || "";
      const res = isResonance(p.sig);
      const resBuy = res && confluenceOf(p.sig).side !== "short";
      const resSell = res && confluenceOf(p.sig).side === "short";
      const buy = resBuy || act.indexOf("该买") >= 0 || act.indexOf("共振买") >= 0;
      const sell = resSell || act.indexOf("该卖") >= 0 || act.indexOf("共振卖") >= 0;
      const pulse = 1 + (res ? 0.34 : 0.22) * Math.sin(now / 280 + hash);
      const rad = (res ? 6.2 : (buy || sell ? 4.4 : 3.1)) * pulse;
      const fill = res ? (resSell ? "#c81e3c" : "#0b7a5a") : (p.inBox === true ? "#12b886" : p.inBox === false ? "#e2a23a" : "#9aa0ae");
      ctx.beginPath();
      ctx.fillStyle = fill;
      ctx.globalAlpha = 0.95;
      ctx.arc(x, y, rad, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalAlpha = 1;
      // 买/卖用细环弱区分，主色仍是箱内/箱外；共振用更粗的呼吸环
      if (buy || sell) {
        ctx.strokeStyle = buy ? "#0b7a5a" : "#c81e3c";
        ctx.lineWidth = res ? 2.6 : 1.6;
        ctx.beginPath();
        ctx.arc(x, y, rad + (res ? 3.2 : 1.6), 0, Math.PI * 2);
        ctx.stroke();
      }
      if (res || labeled.includes(p.symbol)) {
        ctx.fillStyle = resSell ? "#c81e3c" : (p.inBox === false && !res ? "#8a5a12" : "#0b7a5a");
        ctx.font = (res ? "bold 10px" : "10px") + " Segoe UI, PingFang SC, sans-serif";
        ctx.textAlign = "center";
        const nm = (p.name || p.symbol).slice(0, 8);
        ctx.fillText(res ? nm + " 共振" : nm, x, y - rad - 5);
      }
    });
    radarAngle += 0.048;
    window.__radarAngle = radarAngle;
    radarRaf = requestAnimationFrame(tickRadar);
  }
  window.__radarSnap = function (angle) {
    if (typeof angle === "number") radarAngle = angle;
    // 停掉 rAF 一帧、按指定角度重绘，便于核对扫描扇形
    const canvas = $("signalRadar");
    if (!canvas || !canvas.getContext) return radarAngle;
    const keep = radarRaf;
    radarRaf = 0;
    // 直接调用绘制体：复用 tickRadar 但避免递归安排；临时替换 rAF
    const raf = window.requestAnimationFrame;
    window.requestAnimationFrame = function () { return 0; };
    try { tickRadar(); } finally { window.requestAnimationFrame = raf; radarRaf = keep || requestAnimationFrame(tickRadar); }
    window.__radarAngle = radarAngle;
    return radarAngle;
  };

  let latestActivityKey = "";
  function activityKey(ev) {
    if (!ev || !ev.length) return "";
    const e = ev[0];
    return [e.time || "", e.kind || "", e.message || ""].join("|");
  }
  function syncActivityBadge(ev) {
    const badge = $("logoBadge");
    latestActivityKey = activityKey(ev);
    if (!badge) return;
    if (!latestActivityKey) { badge.hidden = true; return; }
    let seen = "";
    try { seen = sessionStorage.getItem("gbt.activitySeen") || ""; } catch (err) { seen = ""; }
    badge.hidden = (latestActivityKey === seen);
  }
  function clearActivityBadge() {
    if (latestActivityKey) {
      try { sessionStorage.setItem("gbt.activitySeen", latestActivityKey); } catch (err) { /* ignore */ }
    }
    const badge = $("logoBadge");
    if (badge) badge.hidden = true;
  }

  function initLogoMenu() {
    const btn = $("logoMenuBtn");
    const menu = $("logoMenu");
    if (!btn || !menu) return;
    const panels = ["aiCard", "activityCard", "briefCard"];
    const closeMenu = () => {
      menu.hidden = true;
      btn.setAttribute("aria-expanded", "false");
    };
    const closePanels = () => {
      if (window.__deskLogoPanels && window.__deskLogoPanels.close) {
        window.__deskLogoPanels.close();
      } else {
        panels.forEach((id) => { const el = $(id); if (el) el.hidden = true; });
        const bd = $("logoBackdrop");
        if (bd) bd.hidden = true;
      }
    };
    const openPanel = (id) => {
      closeMenu();
      if (window.__deskLogoPanels && window.__deskLogoPanels.open) {
        window.__deskLogoPanels.open(id);
      } else {
        panels.forEach((pid) => {
          const el = $(pid);
          if (el) el.hidden = pid !== id;
        });
        const bd = $("logoBackdrop");
        if (bd) bd.hidden = false;
      }
      if (id === "activityCard") clearActivityBadge();
    };
    btn.addEventListener("click", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const anyOpen = panels.some((id) => $(id) && !$(id).hidden);
      if (anyOpen) { closePanels(); closeMenu(); return; }
      menu.hidden = !menu.hidden;
      btn.setAttribute("aria-expanded", menu.hidden ? "false" : "true");
    });
    menu.querySelectorAll("[data-panel]").forEach((b) => {
      b.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        openPanel(b.getAttribute("data-panel"));
      });
    });
    document.querySelectorAll("[data-close-panel]").forEach((b) => {
      b.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        closePanels();
      });
    });
    document.addEventListener("click", (ev) => {
      if (menu.hidden) return;
      if (btn.contains(ev.target) || menu.contains(ev.target)) return;
      closeMenu();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") { closeMenu(); closePanels(); }
    });
    closePanels();
    closeMenu();
  }

  const seenToastKeys = new Set();
  let toastedInitial = false;
  function toastKey(sig) {
    return [sig.symbol, sig.market, sig.interval, sig.action, sig.bar_time, isResonance(sig) ? "res" : ""].join("|");
  }
  function paperFor(s, sig) {
    const paper = (s && s.paper) || {};
    const trades = paper.trades || [];
    const hit = [...trades].reverse().find((t) => t.symbol === sig.symbol && (t.market === sig.market || t.market_cn === sig.market_cn) && (t.interval === sig.interval || t.interval_cn === sig.interval_cn));
    const pos = (paper.positions || []).find((p) => p.symbol === sig.symbol && (p.market === sig.market || p.market_cn === sig.market_cn));
    return { trade: hit, pos };
  }
  // t1888 新信号列表只展示 USDT-M 合约，不受顶部市场切换影响。t1897 主推荐与左侧列表也只展示合约。
  function isFuturesUmSignal(sig) {
    if (!sig) return false;
    return sig.market === "futures_um" || sig.market_cn === "合约";
  }
  function pruneSpotTickerItems() {
    const host = $("signalTickerList");
    if (!host) return;
    [...host.querySelectorAll(".ticker-item")].forEach((el) => {
      const sig = (el.querySelector(".toast-sym") || {})._sig;
      const meta = (el.querySelector(".toast-meta") || {}).textContent || "";
      const isFut = sig ? isFuturesUmSignal(sig) : /合约/.test(meta);
      if (!isFut) el.remove();
    });
  }
  function maybeSignalToasts(s) {
    const host = $("signalTickerList") || $("signalToasts");
    if (!host) return;
    pruneSpotTickerItems();
    const actionable = (s.signals || []).filter((sig) => {
      if (!isFuturesUmSignal(sig)) return false;
      const a = sig.action || "";
      return isResonance(sig) || a.indexOf("该买") >= 0 || a.indexOf("该卖") >= 0;
    });
    let batch = actionable.filter((sig) => !seenToastKeys.has(toastKey(sig)));
    if (!toastedInitial) {
      toastedInitial = true;
      // 首轮优先弹出多策略共振，其次强烈信号，避免刷屏
      const res = batch.filter((sig) => isResonance(sig));
      const strong = batch.filter((sig) => (sig.action || "").indexOf("强烈") >= 0);
      batch = (res.length ? res : (strong.length ? strong : batch)).slice(0, 3);
    } else {
      batch = batch.slice(0, 3);
    }
    batch.forEach((sig) => {
      seenToastKeys.add(toastKey(sig));
      prependTickerItem(s, sig);
    });
  }
  function showSignalToast(s, sig) {
    prependTickerItem(s, sig);
  }
  function briefWhyLines(sig) {
    const lines = [];
    if (isResonance(sig)) {
      lines.push(resonanceDiagnostic(sig));
    }
    const reasons = (sig.reasons || []).map((r) => stripHiddenStrategyText(r)).filter(Boolean);
    for (const r of reasons) {
      let t = r.replace(/[；;]+$/g, "").trim();
      if (!t || /[：:]$/.test(t)) continue;
      if (t.length > 48) t = t.slice(0, 46) + "…";
      if (lines.includes(t)) continue;
      lines.push(t);
      if (lines.length >= 5) break;
    }
    if (!lines.length) {
      const fac = (sig.factors || []).join("、");
      if (fac) lines.push(fac);
    }
    return lines;
  }
  let signalWhyTimer = 0;
  let signalWhyAnchor = null;
  function placeSignalWhyTip(anchor) {
    const tip = $("signalWhyTip");
    if (!tip || !anchor) return;
    const lines = briefWhyLines(anchor._sig || {});
    const list = $("signalWhyList");
    if (list) {
      list.innerHTML = lines.length
        ? lines.map((t) => "<li>" + escapeHtml(t) + "</li>").join("")
        : "<li>暂无简要说明</li>";
    }
    tip.hidden = false;
    const r = anchor.getBoundingClientRect();
    const tw = tip.offsetWidth || 220;
    const th = tip.offsetHeight || 40;
    let left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    let top = r.bottom + 10;
    let below = true;
    if (top + th > window.innerHeight - 8 && r.top - 10 - th > 8) {
      top = r.top - 10 - th;
      below = false;
    }
    tip.style.left = left + "px";
    tip.style.top = top + "px";
    tip.classList.toggle("is-above", !below);
    const arrow = tip.querySelector(".strategy-tip-arrow");
    if (arrow) {
      const ax = r.left + r.width / 2 - left - 6;
      arrow.style.left = Math.max(10, Math.min(ax, tw - 16)) + "px";
    }
  }
  function showSignalWhyTip(anchor) {
    clearTimeout(signalWhyTimer);
    signalWhyAnchor = anchor;
    placeSignalWhyTip(anchor);
  }
  function hideSignalWhyTipSoon() {
    clearTimeout(signalWhyTimer);
    signalWhyTimer = setTimeout(() => {
      const tip = $("signalWhyTip");
      if (tip) tip.hidden = true;
      signalWhyAnchor = null;
    }, 160);
  }
  function hideSignalWhyTipNow() {
    clearTimeout(signalWhyTimer);
    const tip = $("signalWhyTip");
    if (tip) tip.hidden = true;
    signalWhyAnchor = null;
  }
  function bindSignalWhyTipShell() {
    const tip = $("signalWhyTip");
    if (!tip || tip.dataset.bound) return;
    tip.dataset.bound = "1";
    tip.addEventListener("pointerenter", () => clearTimeout(signalWhyTimer));
    tip.addEventListener("pointerleave", hideSignalWhyTipSoon);
    window.addEventListener("resize", () => {
      if (signalWhyAnchor && tip && !tip.hidden) placeSignalWhyTip(signalWhyAnchor);
    });
  }
  function prependTickerItem(s, sig) {
    if (!isFuturesUmSignal(sig)) return;
    const host = $("signalTickerList");
    if (!host) return;
    const res = isResonance(sig);
    const buy = res ? confluenceOf(sig).side !== "short" : (sig.action || "").indexOf("该买") >= 0;
    const empty = host.querySelector(".ticker-empty");
    if (empty) empty.remove();
    const el = document.createElement("article");
    el.className = "ticker-item " + (buy ? "buy" : "sell") + (res ? " resonance" : "");
    const market = sig.market_cn || sig.market || "";
    const interval = sig.interval_cn || sig.interval || "";
    const price = fmtPrice(sig.price);
    const when = sig.bar_time ? (sig.bar_time + " 北京时间") : (sig.time_label || "无");
    el.innerHTML = `<button type="button" class="toast-x" aria-label="关闭">×</button>
      <div class="toast-row"><span class="toast-dir">${buy ? "▲" : "▼"}</span><span class="toast-sym" tabindex="0">${escapeHtml(sig.symbol || "")}</span></div>
      <div class="toast-meta">${escapeHtml(market)}${market && interval ? " · " : ""}${escapeHtml(interval)}${(market || interval) ? " · " : ""}时间 ${escapeHtml(when)} · 价格 ${escapeHtml(price)}</div>`;
    const closeBtn = el.querySelector(".toast-x");
    if (closeBtn) closeBtn.addEventListener("click", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      if (signalWhyAnchor && el.contains(signalWhyAnchor)) hideSignalWhyTipNow();
      el.remove();
    });
    // t1918 只有虚线上方的交易对名字可点跳 K；虚线下方文案和卡片其它区域不跳。
    const name = el.querySelector(".toast-sym");
    if (name) {
      name._sig = sig;
      name.classList.add("is-jump");
      bindSignalWhyTipShell();
      name.addEventListener("pointerenter", () => showSignalWhyTip(name));
      name.addEventListener("pointerleave", hideSignalWhyTipSoon);
      name.addEventListener("focus", () => showSignalWhyTip(name));
      name.addEventListener("blur", hideSignalWhyTipSoon);
      name.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        jumpToSignalChart(sig);
      });
    }
    host.insertBefore(el, host.firstChild);
    el.classList.add("is-new");
    setTimeout(() => { el.classList.remove("is-new"); }, 1600);
    while (host.children.length > 80) host.removeChild(host.lastChild);
    host.scrollTop = 0;
  }



  // ===== Phase B（2026-12-08）：四道门机会卡（只读，来自 /api/opportunities）=====
  const opp = { style: "swing", data: null, loading: false, lastScan: null, filter: "focus", all: {} };
  const OPP_STATUSES = ["可交易机会", "机会靠近", "有分歧", "等"];
  const OPP_CLS = { "可交易机会": "opp-trade", "机会靠近": "opp-near", "有分歧": "opp-conflict", "等": "opp-wait" };

  function oppDoorMark(pass, conflict) {
    if (conflict) return '<span class="opp-door conflict">分歧</span>';
    return pass ? '<span class="opp-door pass">✓</span>' : '<span class="opp-door fail">✗</span>';
  }

  function oppEsc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }


  // ===== 策略组展示（与看板 / opportunity.RULES.group 对齐）=====
  const GROUP_LABELS = {
    G1: "G1 框架·四道门",
    G2: "G2 环境·趋势/震荡",
    G3: "G3 突破与假突破",
    G4: "G4 回调",
    G5: "G5 反转与顺势确认",
    G6: "G6 动能·背驰与质量",
    G7: "G7 风控",
    G8: "G8 备查与分歧",
    G9: "G9 执行备注",
  };
  const GROUP_ORDER = ["G1","G2","G3","G4","G5","G6","G7","G8","G9"];

  function oppTimePriceLine(r) {
    const t = (r && (r.time_label || (r.bar_time ? (r.bar_time + " 北京时间") : ""))) || "";
    const p = (r && (r.price_label != null && r.price_label !== "" ? r.price_label : (r.price != null ? String(r.price) : ""))) || "";
    const tShow = t || "无";
    const pShow = p || "无";
    return `<div class="opp-tp"><span class="opp-time">时间 ${oppEsc(tShow)}</span><span class="opp-price">价格 ${oppEsc(pShow)}</span></div>`;
  }

  function oppHitGroupsHtml(r) {
    const labels = (r && r.hit_group_labels && r.hit_group_labels.length)
      ? r.hit_group_labels
      : ((r && r.hit_groups) || []).map((g) => GROUP_LABELS[g] || g);
    if (!labels.length) return `<div class="opp-groups muted">策略组 无</div>`;
    return `<div class="opp-groups">` + labels.map((x) => `<span class="opp-gchip">${oppEsc(x)}</span>`).join("") + `</div>`;
  }

  function oppQualityGroupedHtml(r) {
    const by = (r && r.quality_by_group) || null;
    if (by && typeof by === "object") {
      const parts = [];
      for (const g of GROUP_ORDER) {
        const arr = by[g] || [];
        if (!arr.length) continue;
        const note = g === "G9" ? "（不进可交易判定）" : "";
        const lines = arr.slice(0, 4).map((x) => oppEsc((x.name ? x.name + "：" : "") + (x.text || ""))).join("；");
        parts.push(`<div class="opp-qg"><b>${oppEsc(GROUP_LABELS[g] || g)}</b>${note} ${lines}</div>`);
      }
      if (!parts.length) return "";
      return `<details class="opp-quality-g"><summary>质量备注（按策略组）</summary>${parts.join("")}</details>`;
    }
    // fallback: collapse flat quality
    const qs = (r && r.quality) || [];
    if (!qs.length) return "";
    const brief = qs.slice(0, 6).map((x) => oppEsc(x.text || x.name || "")).join("；");
    return `<details class="opp-quality-g"><summary>质量备注</summary><div class="opp-quality muted">${brief}${qs.length > 6 ? " …" : ""}</div></details>`;
  }

  function oppRulesByGroupHtml(rules) {
    const buckets = {};
    for (const g of GROUP_ORDER) buckets[g] = [];
    for (const x of rules || []) {
      const g = x.group || "G1";
      if (!buckets[g]) buckets[g] = [];
      buckets[g].push(x);
    }
    return GROUP_ORDER.map((g) => {
      const arr = buckets[g] || [];
      if (!arr.length) return "";
      const note = g === "G9" ? '<span class="muted"> · 不进机会判定、不抬分</span>' : "";
      const lis = arr.map((x) => `<li><b>${oppEsc(x.door || "")}</b> ${oppEsc(x.rule || "")} <span class="muted">— ${oppEsc(x.source || "")}</span></li>`).join("");
      return `<div class="opp-rule-group"><h4>${oppEsc(GROUP_LABELS[g] || g)}${note}</h4><ul>${lis}</ul></div>`;
    }).join("");
  }


  function renderOpportunities() {
    const grid = $("oppGrid");
    const countsEl = $("oppCounts");
    const note = $("oppNote");
    if (!grid) return;
    document.querySelectorAll("#oppStyleSwitch button").forEach((b) => b.classList.toggle("is-on", b.dataset.style === opp.style));
    const d = opp.data;
    if (!d) {
      grid.innerHTML = '<p class="muted">正在按四道门计算机会…</p>';
      return;
    }
    const c = d.counts || {};
    if (countsEl) {
      countsEl.innerHTML = OPP_STATUSES.map((s) =>
        `<button type="button" class="opp-count ${OPP_CLS[s]}${opp.filter === s ? " is-on" : ""}" data-status="${s}">${s} <b>${c[s] || 0}</b></button>`
      ).join("") + `<button type="button" class="opp-count${opp.filter === "focus" ? " is-on" : ""}" data-status="focus">重点</button>`;
    }
    const styleMeta = (d.styles || {})[opp.style] || {};
    if (note) {
      const base = `${d.style_cn || ""}（${(styleMeta.intervals || []).join("/")}）· 扫描 ${d.scanned_at || "—"} · 不做综合分；同层冲突=有分歧；MACD/均线只做质量过滤`;
      note.textContent = opp.style === "scalp" && !(d.items || []).length
        ? `短线 5m 暂无机会计算。${base}`
        : base;
    }
    let rows = (d.items || []).slice();
    if (opp.filter === "focus") rows = rows.filter((r) => r.status !== "等");
    else if (opp.filter !== "all") rows = rows.filter((r) => r.status === opp.filter);
    if (!rows.length) {
      grid.innerHTML = `<p class="muted">${opp.filter === "focus" ? "当前没有可交易机会 / 机会靠近 / 有分歧，全部为「等」。" : "没有匹配的机会。"}</p>`;
    } else {
      grid.innerHTML = rows.map((r) => {
        const doors = r.doors || {};
        const d1 = doors["1"] || {}, d2 = doors["2"] || {}, d3 = doors["3"] || {}, d4 = doors["4"] || {};
        const conflicts = r.conflicts || [];
        const dir = r.direction ? `<span class="opp-dir ${r.direction === "多" ? "long" : "short"}">${r.direction}</span>` : "";
        const tags = (d4.signal_tags || []).slice(0, 4).map((x) => `<span class="opp-stag">${oppEsc(x)}</span>`).join("");
        return `<div class="opp-item ${OPP_CLS[r.status] || ""}" data-symbol="${oppEsc(r.symbol)}" data-interval="${oppEsc(r.interval)}" title="点击在主图打开">
          <div class="opp-item-head"><span class="opp-status">${oppEsc(r.status)}</span>${dir}<b>${oppEsc(r.symbol)}</b><span class="muted">${oppEsc(r.interval_cn || r.interval)}</span></div>
          ${oppTimePriceLine(r)}
          <div class="opp-doors">
            <span>1 周期 ${oppDoorMark(d1.pass)}</span>
            <span>2 趋势 ${oppDoorMark(!!d2.side, (d2.conflicts || []).length > 0)}</span>
            <span>3 关键位 ${oppDoorMark(!!d3.in_zone)}</span>
            <span>4 信号 ${oppDoorMark(!!d4.found, (d4.conflicts || []).length > 0)}</span>
          </div>
          ${oppHitGroupsHtml(r)}
          <div class="opp-why" title="${oppEsc(r.why || "")}">${oppEsc((r.why || "").slice(0, 88))}${(r.why && r.why.length > 88) ? "…" : ""}</div>
          ${tags ? `<div class="opp-stags">形态 ${tags}</div>` : ""}
          ${conflicts.length ? `<div class="opp-src">分歧来源（G8·不选边）：${conflicts.map((x) => oppEsc((x.sources || []).join(" vs "))).join("；")}</div>` : ""}
          <details class="opp-detail-more"><summary>门明细 / 质量</summary>
            <div class="opp-detail muted">趋势：${oppEsc(d2.detail)}<br>关键位：${oppEsc(d3.detail)}<br>信号：${oppEsc(d4.detail)}</div>
            ${oppQualityGroupedHtml(r)}
          </details>
        </div>`;
      }).join("");
    }
    const rules = $("oppRules");
    if (rules && d.rules) {
      rules.innerHTML = oppRulesByGroupHtml(d.rules);
    }
  }

  async function loadOpportunities(force) {
    if (opp.loading) return;
    const scan = lastState && lastState.scanned_at;
    if (!force && opp.data && opp.lastScan === scan && opp.data.style === opp.style
        && RECO_STYLES.every(([st]) => opp.all[st] && opp.all[st].scanned_at === opp.data.scanned_at)) return;
    opp.loading = true;
    try {
      const res = await fetch(`/api/opportunities?style=${encodeURIComponent(opp.style)}&market=futures_um`, { cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      opp.data = await res.json();
      opp.lastScan = scan;
      if (opp.data && opp.data.style) opp.all[opp.data.style] = opp.data;
      else opp.all[opp.style] = opp.data;
    } catch (err) {
      const note = $("oppNote");
      if (note) note.textContent = "机会层读取失败：" + (err && err.message ? err.message : err);
    } finally {
      opp.loading = false;
    }
    renderOpportunities();
    // Phase C：右侧四道门机会卡需要日内 + 波段两档计数
    for (const [st] of RECO_STYLES) {
      if (st === opp.style || (opp.all[st] && opp.data && opp.all[st].scanned_at === opp.data.scanned_at)) continue;
      try {
        const r2 = await fetch(`/api/opportunities?style=${encodeURIComponent(st)}&market=futures_um`, { cache: "no-store" });
        if (r2.ok) opp.all[st] = await r2.json();
      } catch (err) { /* 保留上次 */ }
    }
    renderReco(lastState);
  }

  document.querySelectorAll("#oppStyleSwitch button").forEach((btn) => {
    btn.addEventListener("click", () => {
      opp.style = btn.dataset.style || "swing";
      loadOpportunities(true);
    });
  });
  const oppCountsEl = $("oppCounts");
  if (oppCountsEl) {
    oppCountsEl.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-status]");
      if (!b) return;
      opp.filter = opp.filter === b.dataset.status ? "focus" : b.dataset.status;
      renderOpportunities();
    });
  }
  const oppGridEl = $("oppGrid");
  if (oppGridEl) {
    oppGridEl.addEventListener("click", (e) => {
      const item = e.target.closest(".opp-item");
      if (!item) return;
      const sym = item.dataset.symbol;
      const iv = item.dataset.interval;
      if (sym) ui.symbol = sym;
      if (iv) ui.interval = HIDDEN_DISPLAY_INTERVALS.includes(iv) ? "5m" : iv;
      ui.chartMarket = "futures_um";
      highlightTabs();
      renderSymbolList();
      loadChart();
      // 不滚动整页，保留顶栏周期按钮可见
    });
  }
  // 2026-12-11：全能投机组合主力策略看板（/api/spec_signals）
  async function loadSpecSignals() {
    const stratEl = $("specStratList");
    const listEl = $("specSigList");
    const cntEl = $("specSigCount");
    if (!stratEl || !listEl) return;
    try {
      const res = await fetch("/api/spec_signals", { cache: "no-store" });
      const data = await res.json();
      if (!data || !data.ok) return;
      const strats = Array.isArray(data.strategies) ? data.strategies : [];
      stratEl.innerHTML = strats.map((s) =>
        `<div class="spec-strat-item">` +
          `<div class="spec-strat-top"><span>${s.name}</span><span class="spec-strat-iv">${s.interval}</span></div>` +
          `<div class="spec-strat-sub">${s.backtest}</div>` +
        `</div>`
      ).join("");
      const sigs = Array.isArray(data.signals) ? data.signals : [];
      if (cntEl) cntEl.textContent = sigs.length ? `${sigs.length} 个信号` : `已扫 ${data.scanned_charts || 0} 图 · 暂无新信号`;
      if (!sigs.length) {
        listEl.innerHTML = `<div class="rwa-ai-empty">当前无新触发的 1h/4h RWA 投机信号，系统每分钟自动盯盘，触发即自动纸面开仓。</div>`;
        return;
      }
      listEl.innerHTML = sigs.map((x) => {
        const cls = x.side === "long" ? "is-long" : "is-short";
        return `<button type="button" class="spec-sig-row ${cls}" data-sym="${x.symbol}" data-iv="${x.interval}">` +
          `<div class="spec-sig-r1"><b>${x.name}</b><span>${x.interval} · ${x.strategy_name}</span><span class="spec-sig-pill ${cls}">${x.side_cn}</span></div>` +
          `<div class="spec-sig-r2">现价 ${x.price} · 止损 ${x.stop_price} · ${x.exit_mode}</div>` +
        `</button>`;
      }).join("");
      listEl.querySelectorAll(".spec-sig-row").forEach((btn) => {
        btn.addEventListener("click", () => {
          const sym = btn.getAttribute("data-sym");
          const iv = btn.getAttribute("data-iv");
          if (sym) ui.symbol = sym;
          if (iv) ui.interval = iv;
          ui.chartMarket = "futures_um";
          highlightTabs();
          renderSymbolList();
          loadChart();
        });
      });
    } catch (_err) {
      if (cntEl) cntEl.textContent = "待本轮扫描完成";
    }
  }
  setInterval(() => loadSpecSignals(), 30000);
  setTimeout(() => loadSpecSignals(), 1200);
  setInterval(() => loadOpportunities(false), 30000);
  setTimeout(() => loadOpportunities(true), 1500);
})();
