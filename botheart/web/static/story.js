/* BotHeart 叙事画布 —— 只由真实运行状态驱动。
 *
 *   window.BHStory.update({ machineReady?, humanPresent?, memoryCount?, sessionCount?,
 *     activeDays?, preferenceCount?, correctionCount?, scene?, page? })
 *   window.BHStory.getState() → 真实事实 + level + scene + page 只读快照
 *
 * 四个功能组只改变观察重点，不推进阶段。六层只由真实事实累积：
 * 机器 → 人 → 成长 → 陪伴（不同日期互动）→ 爱（偏好/修正）→ 心（各层共存）。
 * 每层构图与直白说明同时变化；减少动态跟随系统偏好随时停止/启动。
 * page 是 13 屏之一的页键（默认 status），只记录当前页，不新增路由、不推进世界轴。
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

  var STAGE_NAMES = ["连接中", "机器", "人", "成长", "陪伴", "爱", "心"];
  var SCENES = ["status", "session", "memory", "config"];
  var SCENE_SLOT = { status: 0, session: 1, memory: 2, config: 3 };
  /* 13 屏页键：只用于世界构图，不新增路由；未知页键保持上一个已知页面。 */
  var PAGES = ["status", "chat", "history", "tasks", "logs", "memories", "persons", "persona", "settings", "qq", "qqadmin", "plugins", "approvals"];
  var WORLD_MOVE_MS = 850;
  var state = { machineReady: false, humanPresent: false, memoryCount: 0, sessionCount: 0, activeDays: 0, preferenceCount: 0, correctionCount: 0, scene: "status", page: "status" };
  var view = { figure: 0, secondBeat: 0, warm: 0, rings: 0, companion: 0, love: 0, heart: 0 };
  var sceneWeights = { status: 1, session: 0, memory: 0, config: 0 };
  var shot = { active: false, progress: 1, direction: 1 };
  var world = { from: 0, to: 0, x: 0, start: 0, duration: WORLD_MOVE_MS, active: false, progress: 1 };
  var rings = { shown: 0, births: [], initialized: false };

  function levelOf() {
    if (!state.machineReady) return 0;
    var human = state.humanPresent || state.sessionCount > 0;
    var companion = human && state.activeDays >= 2;
    var love = state.preferenceCount + state.correctionCount > 0;
    var heart = companion && love && state.memoryCount > 0 && state.preferenceCount > 0 && state.correctionCount > 0;
    if (heart) return 6;
    if (companion && love) return 5;
    if (companion) return 4;
    if (state.memoryCount > 0) return 3;
    if (human) return 2;
    return 1;
  }

  function updateNote() {
    var level = levelOf();
    var note = document.getElementById("storyNote");
    var stage = document.getElementById("storyStage");
    var reason = document.getElementById("storyReason");
    if (note) note.dataset.level = String(level);
    if (stage) stage.textContent = "0" + level + " " + STAGE_NAMES[level];
    document.body.dataset.storyHuman = level >= 2 ? "true" : "false";
    document.body.dataset.storyLevel = String(level);
    var path = document.getElementById("storyPath");
    if (path) {
      Array.prototype.forEach.call(path.querySelectorAll("[data-stage]"), function (el) {
        var n = Number(el.dataset.stage);
        el.classList.toggle("on", n === level);
        el.classList.toggle("done", n < level);
      });
    }
    if (!reason) return;
    if (level === 0) reason.textContent = "正在读取真实运行与互动记录";
    else if (level === 1) reason.textContent = "系统在线 · 等待第一次真实对话";
    else if (level === 2) reason.textContent = state.sessionCount + " 条真实会话 · 人物与回应进入画面";
    else if (level === 3) reason.textContent = state.memoryCount + " 条记忆 · 年轮与轨迹开始累积";
    else if (level === 4) reason.textContent = "在 " + state.activeDays + " 个不同日期有真实互动";
    else if (level === 5) reason.textContent = "记住 " + state.preferenceCount + " 项偏好、" + state.correctionCount + " 次修正 · 双向回应增强";
    else reason.textContent = "机器、人、记忆与长期互动共同存在";
  }

  function getState() {
    return {
      machineReady: state.machineReady,
      humanPresent: state.humanPresent,
      memoryCount: state.memoryCount,
      sessionCount: state.sessionCount,
      activeDays: state.activeDays,
      preferenceCount: state.preferenceCount,
      correctionCount: state.correctionCount,
      scene: state.scene,
      page: state.page,
      level: levelOf(),
      camera: cameraSnapshot(),
    };
  }

  function worldLayers() {
    return {
      far: -world.x * W * 0.25,
      mid: -world.x * W * 0.58,
      near: -world.x * W,
    };
  }

  function cameraSnapshot() {
    return {
      x: +world.x.toFixed(4),
      from: world.from,
      to: world.to,
      progress: +world.progress.toFixed(4),
      active: world.active,
      layers: worldLayers(),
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
    ["activeDays", "preferenceCount", "correctionCount"].forEach(function (field) {
      if (patch[field] === undefined) return;
      var value = Math.floor(Number(patch[field]));
      if (isFinite(value) && value >= 0 && value !== state[field]) {
        state[field] = value;
        changed = true;
      }
    });
    if (typeof patch.scene === "string" && SCENES.indexOf(patch.scene) >= 0 && patch.scene !== state.scene) {
      state.scene = patch.scene;
      world.from = world.x;
      world.to = SCENE_SLOT[patch.scene];
      world.start = now;
      world.duration = WORLD_MOVE_MS;
      world.progress = 0;
      world.active = !reduced();
      if (!world.active) {
        world.x = world.to;
        world.progress = 1;
      }
      changed = true;
    }
    if (typeof patch.page === "string" && PAGES.indexOf(patch.page) >= 0 && patch.page !== state.page) {
      state.page = patch.page;
      changed = true;
    }
    updateNote();
    if (changed && !running) {
      if (world.active) start();
      else draw(now, 0);
    }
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

  /* 六套场景轮廓：不只换透明度，色块、方向与空间结构随真实层级改变。 */
  function drawAtmosphere() {
    var level = levelOf();
    if (level < 2) return;
    var palette = [null, null, [42, 145, 184], [82, 116, 190], [48, 158, 125], [220, 126, 55], [225, 184, 96]];
    var strengths = [0, 0, view.figure, view.rings, view.companion, view.love, view.heart];
    var alphas = [0, 0, 0.13, 0.16, 0.19, 0.22, 0.2];
    var color = palette[level];
    var alpha = alphas[level] * strengths[level];
    var sky = ctx.createLinearGradient(0, 0, 0, H);
    sky.addColorStop(0, rgba(color, alpha * 0.75));
    sky.addColorStop(0.55, rgba(color, alpha));
    sky.addColorStop(1, rgba(color, alpha * 0.08));
    ctx.fillStyle = sky;
    ctx.fillRect(0, 0, W, H);

    if (level === 2) {
      /* 人：右侧打开一个明确的空间入口，对应宽屏右侧视觉带。 */
      var dx = W - 210, dy = H * 0.13, dw = 170, dh = H * 0.57;
      ctx.fillStyle = rgba(color, 0.09 * view.figure);
      ctx.fillRect(dx, dy, dw, dh);
      ctx.strokeStyle = rgba(color, 0.48 * view.figure);
      ctx.lineWidth = 1.5;
      ctx.strokeRect(dx, dy, dw, dh);
      ctx.beginPath(); ctx.moveTo(dx, dy + dh); ctx.lineTo(dx + dw, dy); ctx.stroke();
    } else if (level === 3) {
      /* 成长：斜向轨迹穿过画面，每条记忆都有可见节点。 */
      ctx.strokeStyle = rgba(color, 0.5 * view.rings);
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(W * 0.04, H * 0.82); ctx.lineTo(W * 0.62, H * 0.18); ctx.stroke();
      var count = Math.min(7, state.memoryCount);
      for (var m = 0; m < count; m++) {
        var u = (m + 1) / (count + 1);
        var mx = W * (0.04 + 0.58 * u), my = H * (0.82 - 0.64 * u);
        ctx.fillStyle = rgba([145, 181, 238], 0.72 * view.rings);
        ctx.beginPath(); ctx.arc(mx, my, 5 + m * 0.7, 0, 6.2832); ctx.fill();
      }
    } else if (level === 4) {
      /* 陪伴：横向日层和不同日期刻度，空间从斜向生长变成稳定延续。 */
      for (var b = 0; b < 3; b++) {
        var by = H * (0.24 + b * 0.2);
        ctx.fillStyle = rgba(color, (0.045 + b * 0.025) * view.companion);
        ctx.fillRect(0, by, W, H * 0.09);
        ctx.strokeStyle = rgba(color, 0.24 * view.companion);
        ctx.beginPath(); ctx.moveTo(0, by); ctx.lineTo(W, by); ctx.stroke();
      }
    } else if (level === 5) {
      /* 爱：冷暖两个区域在画面中央相遇，双向回应成为主构图。 */
      var left = ctx.createRadialGradient(W * 0.18, H * 0.42, 0, W * 0.18, H * 0.42, W * 0.62);
      left.addColorStop(0, rgba([60, 158, 190], 0.22 * view.love));
      left.addColorStop(1, rgba([60, 158, 190], 0));
      ctx.fillStyle = left; ctx.fillRect(0, 0, W, H);
      var right = ctx.createRadialGradient(W * 0.82, H * 0.42, 0, W * 0.82, H * 0.42, W * 0.62);
      right.addColorStop(0, rgba([242, 137, 66], 0.28 * view.love));
      right.addColorStop(1, rgba([242, 137, 66], 0));
      ctx.fillStyle = right; ctx.fillRect(0, 0, W, H);
      ctx.strokeStyle = rgba([247, 186, 116], 0.45 * view.love);
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(W * 0.5, H * 0.12); ctx.lineTo(W * 0.5, H * 0.82); ctx.stroke();
    } else if (level === 6) {
      /* 心：大面积稳定核心和收敛框架，画面从双向相遇变成共存。 */
      var cx = state.scene === "memory" ? W * 0.36 : W * 0.2, cy = H * 0.57;
      var core = ctx.createRadialGradient(cx, cy, 0, cx, cy, W * 0.52);
      core.addColorStop(0, rgba([255, 215, 135], 0.3 * view.heart));
      core.addColorStop(0.45, rgba([225, 184, 96], 0.12 * view.heart));
      core.addColorStop(1, rgba([225, 184, 96], 0));
      ctx.fillStyle = core; ctx.fillRect(0, 0, W, H);
      ctx.strokeStyle = rgba([244, 211, 143], 0.34 * view.heart);
      ctx.lineWidth = 1.5;
      ctx.strokeRect(W * 0.06, H * 0.12, W * 0.88, H * 0.66);
      ctx.beginPath(); ctx.moveTo(W * 0.06, H * 0.12); ctx.lineTo(cx, cy); ctx.lineTo(W * 0.94, H * 0.12); ctx.stroke();
    }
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


    /* 陪伴是事实刻度：每个标记对应一个有真实用户互动的日期。 */
    if (view.companion > 0.01) {
      var days = Math.min(7, state.activeDays);
      ctx.strokeStyle = rgba([112, 196, 169], 0.45 * view.companion);
      for (var d = 0; d < days; d++) {
        var dx = W * 0.08 + d * 18;
        ctx.beginPath();
        ctx.moveTo(dx, horizon + 12);
        ctx.lineTo(dx, horizon + 22 + (d % 2) * 5);
        ctx.stroke();
      }
    }
    if (view.warm <= 0.01) return;

    /* 地面：地平线以下一整条很淡的暖色带，让“有地面”可被感知而不是一块黑 */
    var band = ctx.createLinearGradient(0, horizon, 0, H);
    band.addColorStop(0, rgba(mix(color, WARM, 0.7), 0.16 * view.warm));
    band.addColorStop(1, rgba(color, 0));
    ctx.fillStyle = band;
    ctx.fillRect(0, horizon, W, H - horizon);

    /* 视觉带脚下的环境光；不加载任何现成人物资产。 */
    var cx = W - 110;
    var radius = 280;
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
    var cx = state.scene === "memory" ? W * 0.36 : W * 0.2, cy = H * 0.57;

    /* 树根：每一条都对应一条真实记忆 */
    ctx.strokeStyle = rgba(mix(color, [242, 168, 92], 0.35), 0.22 * rootA);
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
      ctx.strokeStyle = rgba(color, 0.16 + 0.3 * fade);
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

  /* 爱：双向回应，不用爱心或亲密值。两条方向相反的数据流来自真实偏好/修正。 */
  function drawReciprocity(now) {
    if (view.love <= 0.004) return;
    var t = (now - T0) / 1000;
    var x1 = W * 0.16, x2 = W * 0.84, y = H * 0.43;
    ctx.strokeStyle = rgba([242, 164, 93], 0.22 * view.love);
    ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(x2, y); ctx.stroke();
    for (var dir = 0; dir < 2; dir++) {
      var u = (t * 0.18 + dir * 0.5) % 1;
      if (dir) u = 1 - u;
      var x = x1 + (x2 - x1) * u;
      ctx.fillStyle = rgba([255, 190, 117], 0.8 * view.love);
      ctx.beginPath(); ctx.arc(x, y + (dir ? 6 : -6), 3, 0, 6.2832); ctx.fill();
      ctx.strokeStyle = rgba([255, 190, 117], 0.28 * view.love);
      ctx.beginPath(); ctx.arc(x, y + (dir ? 6 : -6), 9, 0, 6.2832); ctx.stroke();
    }
  }

  /* 远景：整条世界轴上的低对比长线条，滚动速度 0.35。 */
  function drawWorldFar() {
    ctx.save();
    ctx.translate(-world.x * W * 0.25, 0);
    var total = W * (SCENES.length + 1);
    ctx.strokeStyle = rgba([86, 112, 138], 0.16);
    for (var x = 0; x <= total; x += 180) {
      ctx.beginPath(); ctx.moveTo(x, H * 0.08); ctx.lineTo(x + W * 0.08, H * 0.86); ctx.stroke();
    }
    for (var i = 0; i < 7; i++) {
      var y = H * (0.14 + i * 0.11);
      ctx.strokeStyle = rgba([86, 112, 138], 0.08 + (i % 3) * 0.02);
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(total, y + H * 0.04); ctx.stroke();
    }
    ctx.restore();
  }

  /* 中景：四段世界轴的连续轨迹和站点，滚动速度 0.62。 */
  function drawWorldMid() {
    ctx.save();
    ctx.translate(-world.x * W * 0.58, 0);
    var total = W * (SCENES.length + 1);
    ctx.strokeStyle = rgba([94, 151, 168], 0.24);
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(0, H * 0.68);
    for (var s = 0; s <= SCENES.length; s++) {
      var sx = s * W;
      ctx.quadraticCurveTo(sx + W * 0.5, H * (s % 2 ? 0.4 : 0.78), sx + W, H * 0.62);
    }
    ctx.stroke();
    for (var station = 0; station <= SCENES.length; station++) {
      var px = station * W + W * 0.5;
      var py = H * (station % 2 ? 0.52 : 0.66);
      ctx.strokeStyle = rgba([94, 151, 168], 0.38);
      ctx.beginPath(); ctx.arc(px, py, 9, 0, 6.2832); ctx.stroke();
      ctx.fillStyle = rgba([94, 151, 168], 0.2);
      ctx.fillRect(px - 18, py + 12, 36, 2);
    }
    ctx.lineWidth = 1;
    ctx.restore();
  }

  /* 近景：四个栏目各占世界轴一格，滚动速度 1.0；相邻构图在跨组时真实滑入滑出。 */
  function drawSceneSlot(slot, w) {
    if (slot === 0) {
      ctx.strokeStyle = rgba([54, 170, 207], 0.24 * w);
      for (var x = 0; x <= W; x += 96) {
        ctx.beginPath(); ctx.moveTo(x, H * 0.12); ctx.lineTo(x, H * 0.84); ctx.stroke();
      }
      for (var y = H * 0.12; y <= H * 0.84; y += 96) {
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
      }
      ctx.fillStyle = rgba([54, 170, 207], 0.065 * w);
      ctx.fillRect(W * 0.72, H * 0.12, W * 0.08, H * 0.72);
    } else if (slot === 1) {
      ctx.strokeStyle = rgba([75, 190, 178], 0.44 * w);
      ctx.lineWidth = 2;
      ctx.strokeRect(W * 0.07, H * 0.18, W * 0.25, H * 0.55);
      ctx.strokeRect(W * 0.68, H * 0.18, W * 0.25, H * 0.55);
      ctx.beginPath(); ctx.moveTo(W * 0.32, H * 0.45); ctx.bezierCurveTo(W * 0.44, H * 0.24, W * 0.56, H * 0.66, W * 0.68, H * 0.45); ctx.stroke();
      ctx.fillStyle = rgba([75, 190, 178], 0.075 * w);
      ctx.fillRect(W * 0.07, H * 0.18, W * 0.25, H * 0.55);
      ctx.fillRect(W * 0.68, H * 0.18, W * 0.25, H * 0.55);
      ctx.lineWidth = 1;
    } else if (slot === 2) {
      var cx = W * 0.32, cy = H * 0.55;
      ctx.strokeStyle = rgba([137, 139, 220], 0.36 * w);
      for (var r = 70; r <= 350; r += 70) {
        ctx.beginPath(); ctx.arc(cx, cy, r, 0, 6.2832); ctx.stroke();
      }
      for (var k = 0; k < 5; k++) {
        var yy = H * (0.2 + k * 0.13);
        ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(W * 0.92, yy); ctx.stroke();
      }
      ctx.fillStyle = rgba([137, 139, 220], 0.065 * w);
      ctx.fillRect(0, H * 0.12, W * 0.58, H * 0.72);
    } else {
      ctx.strokeStyle = rgba([137, 154, 166], 0.36 * w);
      for (var i = 0; i < 4; i++) {
        for (var j = 0; j < 3; j++) ctx.strokeRect(W * (0.05 + i * 0.24), H * (0.15 + j * 0.24), W * 0.2, H * 0.18);
      }
      ctx.fillStyle = rgba([137, 154, 166], 0.06 * w);
      ctx.fillRect(W * 0.05, H * 0.15, W * 0.92, H * 0.66);
    }
  }

  function drawSceneFrame() {
    for (var slot = 0; slot < SCENES.length; slot++) {
      var w = sceneWeights[SCENES[slot]];
      if (w <= 0.004) continue;
      ctx.save();
      ctx.translate((slot - world.x) * W, 0);
      drawSceneSlot(slot, w);
      ctx.restore();
    }
  }

  /* 心：各层共存后的稳定结构，核心不跳动，避免把完成态做成情绪分数。 */
  function drawCore() {
    if (view.heart <= 0.004) return;
    var cx = state.scene === "memory" ? W * 0.36 : W * 0.2, cy = H * 0.57;
    var slotX = W - 110, slotY = H * 0.42;
    ctx.strokeStyle = rgba([242, 205, 139], 0.28 * view.heart);
    ctx.beginPath(); ctx.moveTo(0, cy); ctx.lineTo(cx, cy); ctx.lineTo(slotX, slotY); ctx.stroke();
    for (var k = 0; k < 3; k++) {
      ctx.strokeStyle = rgba([242, 205, 139], (0.42 - k * 0.09) * view.heart);
      ctx.beginPath(); ctx.arc(cx, cy, 15 + k * 14, 0, 6.2832); ctx.stroke();
    }
    ctx.fillStyle = rgba([255, 224, 165], 0.72 * view.heart);
    ctx.beginPath(); ctx.arc(cx, cy, 7, 0, 6.2832); ctx.fill();
  }

  function advanceWorld(now, snap) {
    if (!world.active) {
      world.x = world.to;
      world.progress = 1;
    } else {
      var p = clamp01((now - world.start) / world.duration);
      var eased = p < 0.5 ? 2 * p * p : 1 - Math.pow(-2 * p + 2, 2) / 2;
      world.progress = p;
      world.x = world.from + (world.to - world.from) * eased;
      if (p >= 1 || snap) {
        world.x = world.to;
        world.progress = 1;
        world.active = false;
      }
    }
    SCENES.forEach(function (name, slot) {
      sceneWeights[name] = Math.max(0, 1 - Math.abs(world.x - slot));
    });
  }


  function draw(now, dt) {
    if (!ctx) return;
    var snap = dt <= 0;
    var level = levelOf();
    var targetFigure = level >= 2 ? 1 : 0;
    var targetSecond = level >= 2 ? 1 : 0;
    var targetWarm = level >= 3 ? 1 : 0;
    var targetRings = state.memoryCount > 0 ? 1 : 0;
    var targetCompanion = level >= 4 ? 1 : 0;
    var targetLove = level >= 5 ? 1 : 0;
    var targetHeart = level >= 6 ? 1 : 0;
    if (snap) {
      view.figure = targetFigure;
      view.secondBeat = targetSecond;
      view.warm = targetWarm;
      view.rings = targetRings;
      view.companion = targetCompanion;
      view.love = targetLove;
      view.heart = targetHeart;
    } else {
      view.figure += (targetFigure - view.figure) * clear(dt, 3.2);
      view.secondBeat += (targetSecond - view.secondBeat) * clear(dt, 3.0);
      view.warm += (targetWarm - view.warm) * clear(dt, 1.1);
      view.rings += (targetRings - view.rings) * clear(dt, 2.4);
      view.companion += (targetCompanion - view.companion) * clear(dt, 1.8);
      view.love += (targetLove - view.love) * clear(dt, 1.5);
      view.heart += (targetHeart - view.heart) * clear(dt, 1.3);
    }
    advanceWorld(now, snap);

    colorNow = mix(MACHINE, WARM, Math.min(0.75, view.warm * 0.35 + view.love * 0.3));
    now_ = now;
    yBase = H * 0.5;

    ctx.clearRect(0, 0, W, H);
    ctx.save();
    if (shot.active) {
      var zoom = 1.085 - 0.085 * shot.progress;
      var pan = shot.direction * (1 - shot.progress) * 44;
      ctx.translate(W / 2 + pan, H * 0.52);
      ctx.rotate(0.007 * (1 - shot.progress) * shot.direction);
      ctx.translate(-W / 2, -H * 0.52);
    }
    drawWorldFar();
    drawWorldMid();
    drawAtmosphere();
    drawSceneFrame();
    drawWorld(colorNow);
    drawCircuit(now, colorNow, state.machineReady);
    drawBeat(0, 0.72 + view.warm * 0.1, 80, 1);
    if (view.secondBeat > 0.01) {
      drawBeat(
        34 * (1 - view.secondBeat * 0.8),
        (0.4 + view.companion * 0.2) * view.secondBeat,
        54 * view.secondBeat + 8 + view.companion * 8,
        1.2 - view.companion * 0.2
      );
    }
    drawReciprocity(now);
    drawRings(now, colorNow, snap);
    drawCore();
    ctx.restore();
  }

  /* ---------------------------------------------------------------- 主循环 */

  function tick(now) {
    if (!running) return;
    var dt = Math.min(0.1, Math.max(0, (now - last) / 1000));
    last = now;
    draw(now, dt);
    raf = requestAnimationFrame(tick);
  }
  document.addEventListener("bh:shot", function (event) {
    var detail = event.detail || {};
    shot.active = Boolean(detail.active);
    shot.progress = clamp01(Number(detail.progress) || 0);
    shot.direction = Number(detail.direction) || 1;
    if (!running) draw(performance.now(), 0);
  });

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
  updateNote();

  if (cv) {
    resize();
    draw(performance.now(), 0);
    start();
  }

  window.BHStory = Object.freeze({ update: update, getState: getState });
})();
