/* BotHeart 叙事画布 —— 只由真实运行状态驱动。
 *
 *   window.BHStory.update({ machineReady?, humanPresent?, memoryCount?, sessionCount?,
 *     activeDays?, preferenceCount?, correctionCount?, scene?, page? })
 *   window.BHStory.getState() → 真实事实 + level + scene + page 只读快照
 *
 * 这里只管事实、世界轴与主循环；画面由 story-art.js（BHStoryArt.drawWorld）绘制。
 * 六层只由真实事实累积：机器 → 人 → 成长 → 陪伴（不同日期互动）→ 爱（偏好/修正）→ 心。
 * page 是 13 屏之一的页键（默认 status），只记录当前页，不新增路由、不推进世界轴。
 */
(function () {
  "use strict";

  var MAX_RINGS = 9;
  var REDUCE_QUERY = "(prefers-reduced-motion: reduce)";

  var STAGE_NAMES = ["连接中", "机器", "人", "成长", "陪伴", "爱", "心"];
  var SCENES = ["status", "session", "memory", "config"];
  var SCENE_SLOT = { status: 0, session: 1, memory: 2, config: 3 };
  /* 13 屏页键：只用于世界构图，不新增路由；未知页键保持上一个已知页面。 */
  var PAGES = ["status", "chat", "history", "tasks", "logs", "memories", "persons", "persona", "settings", "qq", "qqadmin", "plugins", "approvals"];
  /* 跨组镜头与 navigation.js 的 DURATION_CROSS_GROUP 同步：1200ms 走完四段长卷的换组位移。 */
  var WORLD_MOVE_MS = 1200;
  /* 边缘短动作 800ms 一次：只由页键变化触发，不参与世界轴与时间层。 */
  var EDGE_MS = 800;
  /* 页面光点坐标交接：800ms 内从旧页路径渐进进入新页路径。 */
  var PAGE_MOVE_MS = 800;
  /* 时间沉淀三阶段按世界进度切分：0–15% 加速、15–75% 流逝、75–100% 沉积；结束即 idle。 */
  var TIME_ACCELERATE_END = 0.15;
  var TIME_ELAPSE_END = 0.75;
  var state = { machineReady: false, humanPresent: false, memoryCount: 0, sessionCount: 0, activeDays: 0, preferenceCount: 0, correctionCount: 0, scene: "status", page: "status" };
  var view = { warm: 0, rings: 0, companion: 0, love: 0, heart: 0 };
  var shot = { active: false, progress: 1, direction: 1 };
  var world = { from: 0, to: 0, x: 0, start: 0, duration: WORLD_MOVE_MS, active: false, progress: 1 };
  var edge = { page: "status", start: 0, duration: EDGE_MS, active: false, progress: 1 };
  var pageTransition = { from: "status", to: "status", start: 0, duration: PAGE_MOVE_MS, active: false, progress: 1 };
  var rings = { shown: 0, births: [], initialized: false };
  /* 年轮生成时刻随 view 交给绘制模块：环的 900ms 生长只由真实记忆增加触发。 */
  view.ringBirths = rings.births;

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
    else if (level === 2) reason.textContent = state.sessionCount + " 条真实会话 · 蓝暖回应进入画面";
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

  /* 时间沉淀只存在于跨组位移期间；落地即 idle，临时时间层一笔都不留。 */
  function timePhase() {
    if (!world.active) return "idle";
    if (world.progress < TIME_ACCELERATE_END) return "accelerate";
    if (world.progress < TIME_ELAPSE_END) return "elapse";
    return "settle";
  }

  /* local 是“本阶段内的进度”：阶段边界只写在 story.js 一处，绘制模块不再自带一套阈值。 */
  function timeState() {
    var phase = timePhase();
    var p = clamp01(world.progress);
    var local = phase === "accelerate"
      ? p / TIME_ACCELERATE_END
      : phase === "elapse"
        ? (p - TIME_ACCELERATE_END) / (TIME_ELAPSE_END - TIME_ACCELERATE_END)
        : phase === "settle"
          ? (p - TIME_ELAPSE_END) / (1 - TIME_ELAPSE_END)
          : 1;
    return { phase: phase, progress: +p.toFixed(4), local: +clamp01(local).toFixed(4) };
  }

  function cameraSnapshot() {
    return {
      x: +world.x.toFixed(4),
      from: world.from,
      to: world.to,
      progress: +world.progress.toFixed(4),
      active: world.active,
      time: timeState(),
      layers: worldLayers(),
    };
  }

  function clamp01(x) { return x < 0 ? 0 : x > 1 ? 1 : x; }
  function clear(dt, speed) { return 1 - Math.exp(-Math.max(0, dt) * speed); }

  var cv = document.getElementById("story");
  var ctx = cv ? cv.getContext("2d") : null;
  var W = 0, H = 0, DPR = 1;
  var running = false, raf = 0;

  var mq = window.matchMedia ? window.matchMedia(REDUCE_QUERY) : null;
  function reduced() { return Boolean(mq && mq.matches); }

  function resize() {
    if (!cv) return;
    DPR = Math.min(2, window.devicePixelRatio || 1);
    W = cv.clientWidth || window.innerWidth;
    H = cv.clientHeight || window.innerHeight;
    cv.width = Math.round(W * DPR);
    cv.height = Math.round(H * DPR);
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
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
      pageTransition.from = state.page;
      pageTransition.to = patch.page;
      pageTransition.start = now;
      pageTransition.duration = PAGE_MOVE_MS;
      pageTransition.active = !reduced();
      pageTransition.progress = pageTransition.active ? 0 : 1;
      state.page = patch.page;
      /* 换页只重播该页的边缘短动作；人物、年轮、摄影机都保持原样。 */
      edge.page = patch.page;
      edge.start = now;
      edge.active = !reduced();
      edge.progress = edge.active ? 0 : 1;
      changed = true;
    }
    updateNote();
    if (changed && !running) {
      if (world.active || pageTransition.active) start();
      else draw(now, 0);
    }
    return getState();
  }

  /* ---------------------------------------------------------------- 绘制 */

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
  }

  /* 边缘动作的进度只由页键切换时刻决定：800ms 走完即停在终态，不循环、不回退。 */
  function advanceEdge(now, snap) {
    if (!edge.active) {
      edge.progress = 1;
      return;
    }
    var p = clamp01((now - edge.start) / edge.duration);
    edge.progress = p;
    if (p >= 1 || snap) {
      edge.progress = 1;
      edge.active = false;
    }
  }

  /* 光点交接与页面前景分开计时：同组没有摄影机移动，也照样渐进换位。 */
  function advancePageTransition(now, snap) {
    if (!pageTransition.active) {
      pageTransition.progress = 1;
      return;
    }
    var p = clamp01((now - pageTransition.start) / pageTransition.duration);
    pageTransition.progress = p;
    if (p >= 1 || snap) {
      pageTransition.progress = 1;
      pageTransition.active = false;
    }
  }

  function draw(now, dt) {
    if (!ctx) return;
    var snap = dt <= 0;
    var level = levelOf();
    var human = state.humanPresent || state.sessionCount > 0;
    var targetWarm = level >= 3 ? 1 : 0;
    var targetRings = state.memoryCount > 0 ? 1 : 0;
    var targetCompanion = human && state.activeDays >= 2 ? 1 : 0;
    var targetLove = level >= 5 ? 1 : 0;
    var targetHeart = level >= 6 ? 1 : 0;
    if (snap) {
      view.warm = targetWarm;
      view.rings = targetRings;
      view.companion = targetCompanion;
      view.love = targetLove;
      view.heart = targetHeart;
    } else {
      view.warm += (targetWarm - view.warm) * clear(dt, 1.1);
      view.rings += (targetRings - view.rings) * clear(dt, 2.4);
      view.companion += (targetCompanion - view.companion) * clear(dt, 1.8);
      view.love += (targetLove - view.love) * clear(dt, 1.5);
      view.heart += (targetHeart - view.heart) * clear(dt, 1.3);
    }
    advanceWorld(now, snap);
    advanceEdge(now, snap);
    advancePageTransition(now, snap);

    ctx.clearRect(0, 0, W, H);
    ctx.save();
    if (shot.active) {
      var zoom = 1.085 - 0.085 * shot.progress;
      var pan = shot.direction * (1 - shot.progress) * 44;
      ctx.translate(W / 2 + pan, H * 0.52);
      ctx.rotate(0.007 * (1 - shot.progress) * shot.direction);
      ctx.translate(-W / 2, -H * 0.52);
    }
    var art = window.BHStoryArt;
    if (art && typeof art.drawWorld === "function") {
      var frame = {
        W: W,
        H: H,
        now: now,
        dt: dt,
        state: state,
        level: level,
        /* 宽/窄按设计稿的视口断点判定，和 style.css 的 1100px 媒体查询保持一致。 */
        viewW: window.innerWidth || W,
        view: view,
        world: world,
        time: timeState(),
        pageTransition: pageTransition,
      };
      art.drawWorld(ctx, frame);
      /* 边缘短动作画在世界之后：它属于当前页的语义注脚，不改变已落笔的构图。 */
      if (typeof art.drawPageEdge === "function") art.drawPageEdge(ctx, frame, edge);
    }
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
  var last = performance.now();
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
      /* 减少动态：直接落到该页边缘终态，不留中间帧。 */
      edge.active = false;
      edge.progress = 1;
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
  /* 画布比视口宽 48px（背景层外扩），布局略变时 window.resize 不一定触发；
     跟随元素自身尺寸，避免缓冲区与 CSS 尺寸差一两像素把地平线画偏。 */
  if (cv && typeof ResizeObserver === "function") {
    new ResizeObserver(function () { resize(); }).observe(cv);
  }
  updateNote();

  if (cv) {
    resize();
    draw(performance.now(), 0);
    start();
  }

  window.BHStory = Object.freeze({ update: update, getState: getState });
})();
