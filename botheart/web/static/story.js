/* BotHeart 叙事画布 —— 只由真实运行状态驱动。
 *
 * 契约（Task 4）：
 *   window.BHStory.update({ machineReady?, humanPresent?, memoryCount?, sessionCount? })
 *   window.BHStory.getState() → 同字段只读快照
 *
 * 画布不读取页面索引：切页不清零，也没有页面进度 / 心电脉冲全局变量与主题插值。
 * 电路常驻；人物只在有人出现后显示；年轮环数量 = min(9, memoryCount)，
 * 且只在真实计数增加时播放生成；第二条心电律只在真实会话出现后加入。
 * 暖色只随真实记忆/会话出现，系统主色始终稳定。
 * 减少动态：跟随系统偏好变化随时停止/启动循环，而不是启动时读一次常量。
 */
(function () {
  "use strict";

  var MACHINE = [24, 209, 255];
  var WARM = [255, 148, 51];
  var MAX_RINGS = 9;
  /* 地平线高度：必须落在视口里看得见的区域。0.94 会被底部 pager 挡住，
     等于世界层不存在；0.72 让地面与人物站在内容区下缘，页边与卡片间隙都能看到。 */
  var GROUND_Y = 0.72;
  var REDUCE_QUERY = "(prefers-reduced-motion: reduce)";

  var state = { machineReady: false, humanPresent: false, memoryCount: 0, sessionCount: 0 };
  var view = { figure: 0, secondBeat: 0, warm: 0, rings: 0 };
  var rings = { shown: 0, births: [], initialized: false };

  function getState() {
    return {
      machineReady: state.machineReady,
      humanPresent: state.humanPresent,
      memoryCount: state.memoryCount,
      sessionCount: state.sessionCount,
    };
  }

  function clamp01(x) { return x < 0 ? 0 : x > 1 ? 1 : x; }
  function clear(dt, speed) { return 1 - Math.exp(-Math.max(0, dt) * speed); }

  function mix(a, b, t) {
    return [
      Math.round(a[0] + (b[0] - a[0]) * t),
      Math.round(a[1] + (b[1] - a[1]) * t),
      Math.round(a[2] + (b[2] - a[2]) * t),
    ];
  }

  var cv = document.getElementById("story");
  var ctx = cv ? cv.getContext("2d") : null;
  var W = 0, H = 0, DPR = 1, T0 = performance.now(), last = T0;
  var running = false, raf = 0;

  var mq = window.matchMedia ? window.matchMedia(REDUCE_QUERY) : null;
  function reduced() { return Boolean(mq && mq.matches); }

  /* ---------------------------------------------------------------- 场景资产 */

  var figures = new Image();
  var figureReady = false;
  figures.onload = function () {
    figureReady = true;
    buildFigureAssets();
    if (!running) draw(performance.now(), 0);
  };
  figures.onerror = function () {
    console.warn("[BHStory] 人物剪影加载失败：/static/human-figure.svg，叙事画布将保持无人物层");
  };
  figures.src = "/static/human-figure.svg";

  var figureMask = null, figureTint = null;

  /* 人物在世界里的位置与比例：站在右侧地面上，不铺满画布，也不压出地平线去 */
  function figureBox() {
    var fh = Math.round(H * 0.58);
    var fw = Math.round(Math.min(W * 0.42, fh * 1.15));
    return {
      w: fw,
      h: fh,
      x: Math.round(W - fw * 1.12),
      y: Math.round(H * GROUND_Y) - fh,
    };
  }

  function buildFigureAssets() {
    if (!figureReady || W < 2 || H < 2) return;
    var box = figureBox();
    var fw = box.w, fh = box.h;
    var base = document.createElement("canvas");
    base.width = fw; base.height = fh;
    var bctx = base.getContext("2d");
    var s = Math.max(fw / figures.naturalWidth, fh / figures.naturalHeight) * 0.94;
    var dw = figures.naturalWidth * s, dh = figures.naturalHeight * s;
    bctx.globalAlpha = 1;
    bctx.drawImage(figures, (fw - dw) / 2, fh - dh, dw, dh);
    var src = bctx.getImageData(0, 0, fw, fh);
    var mask = document.createElement("canvas");
    mask.width = fw; mask.height = fh;
    var mctx = mask.getContext("2d");
    var md = mctx.createImageData(fw, fh);
    figureMask = mask;
    var tint = document.createElement("canvas");
    tint.width = fw; tint.height = fh;
    figureTint = tint;
    var tctx = tint.getContext("2d");

    function paintTint(color) {
      var td = tctx.createImageData(fw, fh);
      for (var i = 0; i < md.data.length; i += 4) {
        td.data[i] = color[0];
        td.data[i + 1] = color[1];
        td.data[i + 2] = color[2];
        td.data[i + 3] = md.data[i + 3];
      }
      tctx.putImageData(td, 0, 0);
    }

    for (var i = 0; i < md.data.length; i += 4) {
      var r = src.data[i], g = src.data[i + 1], b = src.data[i + 2], a = src.data[i + 3];
      var lum = 0.299 * r + 0.587 * g + 0.114 * b;
      var alpha = a * (lum / 255) * 0.9;
      md.data[i] = 255;
      md.data[i + 1] = 255;
      md.data[i + 2] = 255;
      md.data[i + 3] = alpha;
    }
    mctx.putImageData(md, 0, 0);

    /* 着色人物：只保留剪影，颜色由实时状态决定 */
    paintTint(MACHINE);
    tint._paint = paintTint;
    tint._warm = 0;
  }

  function tintFigure(warm) {
    if (!figureTint) return;
    var level = Math.round(warm * 20) / 20;
    if (figureTint._warm === level) return;
    figureTint._warm = level;
    figureTint._paint(mix(MACHINE, WARM, level * 0.75));
  }

  /* ECG 波形：双峰 + 基线漂移，返回相对基线的高度 */
  function ecgAt(u) {
    u = ((u % 1) + 1) % 1;
    var p1 = Math.exp(-Math.pow((u - 0.16) / 0.018, 2));
    var p2 = Math.exp(-Math.pow((u - 0.20) / 0.010, 2));
    var p3 = Math.exp(-Math.pow((u - 0.235) / 0.03, 2)) * 0.16;
    var p4 = Math.exp(-Math.pow((u - 0.52) / 0.05, 2)) * 0.3;
    var drift = Math.sin(u * Math.PI * 2 * 1.0) * 0.02;
    return (p1 * 0.55 + p2 * 0.95 + p3 + p4 + drift) * (u > 0.62 && u < 0.98 ? 0.12 : 1);
  }

  function mkRand(seed) {
    var s = seed >>> 0;
    return function () {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    };
  }

  var traces = [];
  function buildTraces() {
    var rnd = mkRand(7);
    traces.length = 0;
    for (var k = 0; k < 7; k++) {
      var pts = [];
      var y0 = H * (0.12 + rnd() * 0.76);
      var x = -W * 0.05;
      pts.push([x, y0]);
      while (x < W * 1.05) {
        x += W * (0.05 + rnd() * 0.12);
        y0 += (rnd() - 0.5) * H * 0.12;
        y0 = Math.max(H * 0.08, Math.min(H * 0.92, y0));
        pts.push([x, y0]);
        if (rnd() > 0.55) {
          var y2 = y0 + (rnd() - 0.5) * H * 0.08;
          pts.push([x + W * 0.01, Math.max(H * 0.08, Math.min(H * 0.92, y2))]);
          y0 = y2;
        }
      }
      var segs = [];
      for (var i = 1; i < pts.length; i++) segs.push([pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]]);
      traces.push({
        segs: segs,
        speed: 0.02 + rnd() * 0.035,
        off: rnd(),
        dash: rnd() > 0.5,
      });
    }
  }

  var pads = [];
  function buildPads() {
    var rnd = mkRand(23);
    pads.length = 0;
    var cols = Math.max(5, Math.round(W / 190));
    var rows = 3;
    for (var r = 0; r < rows; r++) {
      for (var c = 0; c < cols; c++) {
        pads.push({
          x: ((c + 0.5) / cols) * W + (rnd() - 0.5) * 24,
          y: ((r + 0.5) / rows) * H + (rnd() - 0.5) * 24,
          r: 9 + rnd() * 12,
          ph: rnd() * 6.28,
          sp: 0.2 + rnd() * 0.5,
        });
      }
    }
  }

  var rain = [];
  function buildRain() {
    var rnd = mkRand(91);
    rain.length = 0;
    var n = Math.max(20, Math.round(W / 26));
    for (var i = 0; i < n; i++) {
      rain.push({
        x: rnd() * W,
        y: rnd() * H,
        len: 6 + rnd() * 18,
        sp: 5 + rnd() * 18,
        a: 0.02 + rnd() * 0.06,
      });
    }
  }

  function resize() {
    if (!cv) return;
    DPR = Math.min(2, window.devicePixelRatio || 1);
    W = cv.clientWidth || window.innerWidth;
    H = cv.clientHeight || window.innerHeight;
    cv.width = Math.round(W * DPR);
    cv.height = Math.round(H * DPR);
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    buildTraces();
    buildPads();
    buildRain();
    buildFigureAssets();
    if (!running) draw(performance.now(), 0);
  }

  /* ---------------------------------------------------------------- 状态同步 */

  function applyRings(now) {
    var target = Math.min(MAX_RINGS, state.memoryCount);
    if (rings.initialized && target > rings.shown) {
      for (var k = rings.shown; k < target; k++) rings.births[k] = now;
    }
    if (rings.births.length > target) rings.births.length = target;
    rings.shown = target;
    rings.initialized = true;
  }

  function update(patch) {
    if (!patch || typeof patch !== "object") return getState();
    var now = performance.now();
    var changed = false;

    if (typeof patch.machineReady === "boolean") {
      state.machineReady = patch.machineReady;
      changed = true;
    }
    if (typeof patch.humanPresent === "boolean") {
      state.humanPresent = patch.humanPresent;
      changed = true;
    }
    if (patch.memoryCount !== undefined) {
      var memories = Math.floor(Number(patch.memoryCount));
      if (isFinite(memories) && memories >= 0) {
        var memoryChanged = memories !== state.memoryCount;
        state.memoryCount = memories;
        /* 只有状态页已就绪（或确实恢复了记忆）才建立年轮基线：
           首屏 history/persons 可能先到，此时 0 是“未知”而不是“空库”，
           不能先把基线钉成 0，否则暖库的历史记忆会被当成新增而反复生长。 */
        if (state.machineReady || memories > 0) applyRings(now);
        if (memoryChanged) changed = true;
      }
    }
    if (patch.sessionCount !== undefined) {
      var sessions = Math.floor(Number(patch.sessionCount));
      if (isFinite(sessions) && sessions >= 0 && sessions !== state.sessionCount) {
        state.sessionCount = sessions;
        changed = true;
      }
    }
    if (changed && !running) draw(now, 0);
    return getState();
  }

  /* ---------------------------------------------------------------- 绘制 */

  function rgba(c, a) {
    return "rgba(" + c[0] + "," + c[1] + "," + c[2] + "," + a + ")";
  }

  function drawCircuit(now, color, ready) {
    var t = (now - T0) / 1000;
    var base = ready ? 0.15 : 0.1;
    ctx.lineWidth = 1;
    traces.forEach(function (tr, ti) {
      ctx.strokeStyle = rgba(color, base);
      ctx.setLineDash(tr.dash ? [3, 7] : []);
      ctx.beginPath();
      tr.segs.forEach(function (sg) {
        ctx.moveTo(sg[0], sg[1]);
        ctx.lineTo(sg[2], sg[3]);
      });
      ctx.stroke();
      ctx.setLineDash([]);
      if (ti % 2 === 0) {
        tr.segs.forEach(function (sg, si) {
          if ((si + ti) % 4 !== 0) return;
          ctx.fillStyle = rgba(color, base * 1.7);
          ctx.beginPath();
          ctx.arc(sg[2], sg[3], 1.4, 0, 6.2832);
          ctx.fill();
        });
      }
    });

    ctx.setLineDash([1, 6]);
    ctx.strokeStyle = rgba(color, base * 0.55);
    ctx.beginPath();
    ctx.moveTo(0, H * 0.5);
    ctx.lineTo(W, H * 0.5);
    ctx.stroke();
    ctx.setLineDash([]);

    /* 静态节点：不再逐帧脉冲，负空间保持安静 */
    pads.forEach(function (p) {
      var level = ready ? 0.5 : 0.36;
      ctx.strokeStyle = rgba(color, 0.05 + level * 0.1);
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, 6.2832);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r * 0.18 + level * 1.2, 0, 6.2832);
      ctx.fillStyle = rgba(color, 0.1 + level * 0.22);
      ctx.fill();
    });

    var rainA = base * 0.45;
    ctx.strokeStyle = rgba(color, rainA);
    rain.forEach(function (r) {
      ctx.globalAlpha = r.a;
      ctx.beginPath();
      ctx.moveTo(r.x, r.y);
      ctx.lineTo(r.x, r.y + r.len);
      ctx.stroke();
      r.y += r.sp * 0.016;
      if (r.y > H + r.len) {
        r.y = -r.len - Math.random() * 30;
        r.x = Math.random() * W;
      }
    });
    ctx.globalAlpha = 1;

    for (var si = 0; si < 3; si++) {
      var tr = traces[(si * 2 + 1) % traces.length];
      if (!tr) break;
      var kk = (((t * tr.speed + tr.off + si * 0.21) % 1) + 1) % 1;
      var f = kk * tr.segs.length;
      var idx = Math.min(tr.segs.length - 1, Math.floor(f));
      var g = f - idx;
      var sg = tr.segs[idx];
      var x = sg[0] + (sg[2] - sg[0]) * g;
      var y = sg[1] + (sg[3] - sg[1]) * g;
      ctx.fillStyle = rgba(color, 0.5);
      ctx.beginPath();
      ctx.arc(x, y, 2.1, 0, 6.2832);
      ctx.fill();
      ctx.strokeStyle = rgba(color, 0.16);
      ctx.beginPath();
      ctx.arc(x, y, 7, 0, 6.2832);
      ctx.stroke();
    }
  }

  function drawBeat(offsetY, alpha, amp, speed) {
    ctx.strokeStyle = rgba(colorNow, alpha);
    ctx.lineWidth = 1.15;
    ctx.beginPath();
    var steps = 220;
    for (var i = 0; i <= steps; i++) {
      var u = i / steps;
      var x = u * W;
      var y = yBase + offsetY - ecgAt(u * 2.2 + now_ * 0.00012 * speed) * amp;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.stroke();
    ctx.lineWidth = 1;
  }

  var colorNow = MACHINE;
  var now_ = 0;
  var yBase = 0;

  function drawFigure(now) {
    var a = view.figure;
    if (a <= 0.004 || !figureMask) return;
    tintFigure(view.warm);
    var box = figureBox();
    var fw = box.w, fh = box.h;
    var t = (now - T0) / 1000;
    var fxo = box.x + Math.sin(t * 0.32) * 2.5;
    var fyo = box.y + Math.sin(t * 0.42) * 1.5;
    ctx.save();
    /* 人物是世界的背景层：给文案与表格让路，不做全屏插画 */
    ctx.globalAlpha = a * 0.55;
    ctx.drawImage(figureTint || figureMask, fxo, fyo, fw, fh);
    ctx.globalCompositeOperation = "lighter";
    ctx.globalAlpha = a * 0.07;
    ctx.strokeStyle = rgba(MACHINE, 0.5);
    ctx.lineWidth = 1;
    var scanY = ((t * 0.06) % 1) * fh;
    ctx.beginPath();
    ctx.moveTo(fxo, fyo + scanY);
    ctx.lineTo(fxo + fw, fyo + scanY);
    ctx.stroke();
    ctx.restore();
    ctx.globalCompositeOperation = "source-over";

    /* 胸口的心跳点：产品隐喻，不展示任何“真爱值” */
    var hx = fxo + fw * 0.5, hy = fyo + fh * 0.34;
    var beat = 0.5 + 0.5 * Math.sin(t * 1.5);
    ctx.globalAlpha = a;
    ctx.fillStyle = rgba([255, 122, 158], 0.35 + beat * 0.25);
    ctx.beginPath();
    ctx.arc(hx, hy, 2 + beat * 0.9, 0, 6.2832);
    ctx.fill();
    ctx.strokeStyle = rgba([255, 122, 158], 0.1 + beat * 0.1);
    ctx.beginPath();
    ctx.arc(hx, hy, 8 + beat * 4, 0, 6.2832);
    ctx.stroke();
    ctx.globalAlpha = 1;
  }

  /* 世界构图：地平线 + 地面环境光。线始终看得见（冷色基线），
     只有真实记忆 / 会话出现后地面才暖起来——亮度与色温都来自 state，不用计时器制造“情绪”。 */
  function drawWorld(color) {
    var horizon = Math.round(H * GROUND_Y) + 0.5;

    /* 地平线：实线定调，下方一条虚线给地面一个尺度
       亮度要能在页边与卡片间隙里被看见（≈+20 个色阶），但只是 1px 线，不压正文 */
    ctx.strokeStyle = rgba(color, 0.18 + view.warm * 0.14);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, horizon);
    ctx.lineTo(W, horizon);
    ctx.stroke();

    ctx.setLineDash([2, 10]);
    ctx.strokeStyle = rgba(color, 0.07 + view.warm * 0.06);
    ctx.beginPath();
    ctx.moveTo(0, horizon + 7);
    ctx.lineTo(W, horizon + 7);
    ctx.stroke();
    ctx.setLineDash([]);

    if (view.warm <= 0.01) return;

    /* 地面：地平线以下一整条很淡的暖色带，让“有地面”可被感知而不是一块黑 */
    var band = ctx.createLinearGradient(0, horizon, 0, H);
    band.addColorStop(0, rgba(mix(color, WARM, 0.7), 0.16 * view.warm));
    band.addColorStop(1, rgba(color, 0));
    ctx.fillStyle = band;
    ctx.fillRect(0, horizon, W, H - horizon);

    /* 人物脚下的环境光：位置来自 figureBox，强度来自真实事实 */
    var box = figureBox();
    var cx = box.x + box.w * 0.5;
    var radius = Math.max(box.w, 260) * 1.1;
    var g = ctx.createRadialGradient(cx, horizon, 0, cx, horizon, radius);
    g.addColorStop(0, rgba(mix(MACHINE, WARM, 0.7), 0.18 * view.warm));
    g.addColorStop(1, rgba(color, 0));
    ctx.fillStyle = g;
    ctx.fillRect(cx - radius, horizon - radius * 0.5, radius * 2, radius);
  }

  function drawRings(now, color, snap) {
    var rootA = view.rings;
    if (rootA <= 0.004 || rings.shown <= 0) return;
    var t = (now - T0) / 1000;
    var cx = W * 0.5, cy = H * 0.57;

    /* 树根：每一条都对应一条真实记忆 */
    ctx.strokeStyle = rgba(mix(color, [242, 168, 92], 0.35), 0.1 * rootA);
    ctx.lineWidth = 1;
    for (var q = 0; q < rings.shown; q++) {
      var ang = (q / Math.max(1, rings.shown)) * 6.2832 + Math.sin(q * 2.1) * 0.3;
      var r1 = 80 + q * 26;
      var x1 = cx + Math.cos(ang) * r1;
      var y1 = cy + Math.sin(ang) * r1 * 0.5;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.quadraticCurveTo((cx + x1) / 2, y1 + 26, x1, H + 24);
      ctx.stroke();
    }

    for (var k = 0; k < rings.shown; k++) {
      var born = 1;
      if (!snap) {
        var b = rings.births[k];
        born = b == null ? 1 : clamp01((now - b) / 900);
      }
      var r = (30 + k * 36) * (0.4 + 0.6 * born);
      var fade = Math.max(0, 1 - (r - 26) / 440) * born * rootA;
      if (fade <= 0.005) continue;
      ctx.strokeStyle = rgba(color, 0.1 + 0.18 * fade);
      ctx.lineWidth = 1;
      ctx.setLineDash([2 + (k % 3), 6 + k]);
      ctx.lineDashOffset = (t * 4) % 36;
      ctx.beginPath();
      ctx.arc(cx, cy, r, 0, 6.2832);
      ctx.stroke();
      ctx.setLineDash([]);
      for (var g = 0; g < 12; g++) {
        var ga = (g / 12) * 6.2832 + k;
        var rr = r + 2 + (g % 3) * 1.5;
        ctx.strokeStyle = rgba(color, 0.06 * fade);
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(ga) * r, cy + Math.sin(ga) * r);
        ctx.lineTo(cx + Math.cos(ga) * rr, cy + Math.sin(ga) * rr);
        ctx.stroke();
      }
    }

    /* 年轮包裹的核心与沿环数据包 */
    var beat = 0.5 + 0.5 * Math.sin(t * 2.4);
    ctx.fillStyle = rgba(color, 0.1 + beat * 0.15);
    ctx.beginPath();
    ctx.arc(cx, cy, 4 + beat * 2.5, 0, 6.2832);
    ctx.fill();
    for (var pi = 0; pi < Math.min(4, rings.shown); pi++) {
      var pr = 30 + pi * 36;
      var pa = t * (0.3 + pi * 0.05) + pi;
      var px = cx + Math.cos(pa) * pr;
      var py = cy + Math.sin(pa) * pr;
      ctx.fillStyle = rgba(color, 0.3 * rootA);
      ctx.beginPath();
      ctx.arc(px, py, 1.8, 0, 6.2832);
      ctx.fill();
    }
  }

  function draw(now, dt) {
    if (!ctx) return;
    var snap = dt <= 0;
    var targetFigure = state.humanPresent ? 1 : 0;
    var targetSecond = state.sessionCount > 0 ? 1 : 0;
    var targetWarm = state.memoryCount > 0 || state.sessionCount > 0 ? 1 : 0;
    var targetRings = state.memoryCount > 0 ? 1 : 0;
    if (snap) {
      view.figure = targetFigure;
      view.secondBeat = targetSecond;
      view.warm = targetWarm;
      view.rings = targetRings;
    } else {
      view.figure += (targetFigure - view.figure) * clear(dt, 3.2);
      view.secondBeat += (targetSecond - view.secondBeat) * clear(dt, 3.0);
      view.warm += (targetWarm - view.warm) * clear(dt, 1.1);
      view.rings += (targetRings - view.rings) * clear(dt, 2.4);
    }

    colorNow = mix(MACHINE, WARM, view.warm * 0.5);
    now_ = now;
    yBase = H * 0.5;

    ctx.clearRect(0, 0, W, H);
    drawWorld(colorNow);
    drawCircuit(now, colorNow, state.machineReady);
    drawBeat(0, 0.72 + view.warm * 0.1, 80, 1);
    if (view.secondBeat > 0.01) {
      drawBeat(34 * (1 - view.secondBeat * 0.8), 0.4 * view.secondBeat, 54 * view.secondBeat + 8, 1.2);
    }
    drawFigure(now, colorNow);
    drawRings(now, colorNow, snap);
  }

  /* ---------------------------------------------------------------- 主循环 */

  function tick(now) {
    if (!running) return;
    var dt = Math.min(0.1, Math.max(0, (now - last) / 1000));
    last = now;
    draw(now, dt);
    raf = requestAnimationFrame(tick);
  }

  function start() {
    if (running || reduced()) return;
    last = performance.now();
    running = true;
    raf = requestAnimationFrame(tick);
  }

  function stop() {
    running = false;
    if (raf) {
      cancelAnimationFrame(raf);
      raf = 0;
    }
  }

  function onMotionChange() {
    if (reduced()) {
      stop();
      draw(performance.now(), 0);
    } else {
      start();
    }
  }

  if (mq) {
    if (typeof mq.addEventListener === "function") mq.addEventListener("change", onMotionChange);
    else if (typeof mq.addListener === "function") mq.addListener(onMotionChange);
  }

  window.addEventListener("resize", resize, { passive: true });

  if (cv) {
    resize();
    draw(performance.now(), 0);
    start();
  }

  window.BHStory = Object.freeze({ update: update, getState: getState });
})();
