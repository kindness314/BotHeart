/* BotHeart 世界长卷 —— 四段一联画，细节只由真实事实加深。
 *
 *   window.BHStoryArt.drawWorld(ctx, frame)
 *   frame = { W, H, now, dt, state, level, view, world }
 *
 * 四段共享同一条地平线与同一条数据路径；摄影机在 world.x 上横移，
 * 近景只按 (slot - world.x) * W 平移，不做槽内裁剪，也不做半透明叠影。
 * 段内元素严格按“段位 × 真实事实”出现：
 *   01 机器 → 02 数据汇聚成人 → 03 加入“我”、年轮与日期刻度 → 04 外部数据退去、
 *   心层齐备时核心落入少女胸中。宽屏（≥1100px）人物完整站在右侧视觉带，窄屏不画人物。
 */
(function () {
  "use strict";

  var MACHINE = [24, 209, 255];
  var WARM = [255, 148, 51];
  var CORE = "255, 215, 135";
  var BODY = "14, 20, 28";

  var GROUND_Y = 0.72;
  var SLOT_COUNT = 4;
  var MAX_RINGS = 9;
  var RING_CX = 0.52;
  var RING_CY = 0.57;
  var RING_BASE = 30;
  var RING_STEP = 36;
  var NARROW = 1100;
  /* 唯一的完整人物：凯尔希（凯尔希 © Hypergryph / 明日方舟）。
   * 画面上没有一张位图：轮廓、明暗层次与内部线都是 scripts/trace_kaltsit.py 从官方立绘
   * 离线描出的矢量路径（/static/kaltsit-paths.js），运行时只 new Path2D 并缩放。
   * 02 是 E0 轮廓的半成形，03 是同一轮廓成形，04 换成 E2 轮廓。
   * 人物身体轴距画布右缘 catXOf(H)，身高 = H * CAT_H，脚底落在地平线上。 */
  var CAT_H = 0.44;
  var SHAPES = typeof window !== "undefined" ? window.BHKaltsitPaths || null : null;
  var FIG_SPEC = {
    1: { mode: "e0", scale: 0.955, alpha: 0.72, ink: 0.3 },
    2: { mode: "e0", scale: 1, alpha: 1, ink: 1 },
    3: { mode: "e2", scale: 1, alpha: 1, ink: 1 },
  };
  /* 机器是起源，退到右侧视觉带里：卡片右缘之外、凯尔希左侧。 */
  var SERVER_RIGHT = 234;
  var SERVER_W = 58;
  var SERVER_H = 0.3;
  var CHEST = 0.62;
  var MINT = [150, 234, 202];
  var COOL = [126, 196, 224];
  /* “我”不再是一只手：一个冷色节点停在画面左缘外，一个暖色节点落在她身侧，
   * 两者之间只有一条弧。陪伴是“连起来了”，不是“伸过来一只手”。 */
  /* 连接符号：暖节点离她轮廓左缘 0.06f、冷节点再往左 0.36f。锚在轮廓左缘而不是身体中轴——
     E2 的外套与前景比她本人宽一倍，按中轴摆会把暖节点压在她的衣摆上。 */
  var LINK_GAP = 0.06;
  var LINK_SPAN = 0.36;
  var LINK_HEIGHT = 0.86;
  var LINK_LIFT = 0.09;
  /* 人物与机器的盒子只有绘制时才知道绝对像素（高度按 H 换算），由每帧回写；
   * METRICS 冻结的只是顶层，这几个嵌套对象是活的单一来源。 */
  var LIVE = {
    catX: 150,
    figure: {
      mode: "",
      scale: 1,
      charH: 1,
      charTop: 1,
      charFeet: 2,
      bodyHalf: 0.13,
      box: { x0: 1, y0: 1, x1: 2, y1: 2 },
      char: { x0: 1, y0: 1, x1: 2, y1: 2 },
    },
    link: { x0: 1, y0: 1, x1: 2, y1: 2, w: 1, h: 1, coolX: 1, coolY: 1, warmX: 2, warmY: 2 },
    server: { rightInset: SERVER_RIGHT, width: SERVER_W, height: 0 },
  };
  /* 人物中心距画布右缘：小视口停在 150，高视口随高度外推，1800 视口下让出更宽的右侧视觉带。 */
  function catXOf(H) {
    return Math.max(150, 0.125 * H + 40);
  }
  /* 矢量路径只解析一次：Path2D 在首次绘制时按模式建好并缓存，之后每帧只 fill/stroke。
   * 路径数据缺失或环境没有 Path2D 时返回 null，人物整层不画（不退回任何位图）。 */
  var PATH_CACHE = {};

  function pathsFor(mode) {
    if (!SHAPES || !SHAPES[mode]) return null;
    var cached = PATH_CACHE[mode];
    if (cached) return cached;
    if (typeof Path2D !== "function") return null;
    var shape = SHAPES[mode];
    var built = { outline: new Path2D(shape.outline), tones: [], details: [] };
    var tones = shape.tones || [];
    var i;
    for (i = 0; i < tones.length; i++) {
      built.tones.push({ path: new Path2D(tones[i].d), color: tones[i].color });
    }
    var details = shape.details || [];
    for (i = 0; i < details.length; i++) {
      built.details.push(new Path2D(details[i]));
    }
    PATH_CACHE[mode] = built;
    return built;
  }

  function rgba(c, a) {
    return "rgba(" + c[0] + "," + c[1] + "," + c[2] + "," + a + ")";
  }

  function mix(a, b, t) {
    var k = Math.max(0, Math.min(1, t));
    return [
      Math.round(a[0] + (b[0] - a[0]) * k),
      Math.round(a[1] + (b[1] - a[1]) * k),
      Math.round(a[2] + (b[2] - a[2]) * k),
    ];
  }

  function clamp01(v) {
    return Math.max(0, Math.min(1, Number(v) || 0));
  }

  /* 数据路径：一条贯穿四段的世界坐标曲线，位置连续、段与段之间不断裂。 */
  function pathY(W, wx) {
    var u = wx / Math.max(1, W);
    return 0.652 + 0.02 * Math.sin(u * 1.7 + 0.6) + 0.008 * Math.sin(u * 4.1);
  }

  function drawSky(ctx, W, H, horizon, warm) {
    var top = ctx.createLinearGradient(0, 0, 0, horizon);
    top.addColorStop(0, rgba(mix([16, 30, 46], [34, 26, 24], warm * 0.5), 0.26));
    top.addColorStop(0.7, rgba(mix([18, 34, 50], [52, 36, 30], warm * 0.55), 0.17));
    top.addColorStop(1, rgba(mix([26, 46, 62], [86, 56, 40], warm * 0.6), 0.12));
    ctx.fillStyle = top;
    ctx.fillRect(0, 0, W, horizon);

    var glow = ctx.createRadialGradient(W * 0.78, horizon * 0.92, 0, W * 0.78, horizon * 0.92, Math.max(W * 0.5, H * 0.5));
    glow.addColorStop(0, rgba(mix(MACHINE, WARM, 0.35 + warm * 0.5), 0.05 + warm * 0.04));
    glow.addColorStop(1, rgba(mix(MACHINE, WARM, 0.4), 0));
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, W, horizon);
  }

  /* 远景（0.25 速）：机房山脊似的服务器剪影与远处数据山脊。 */
  function drawFar(ctx, W, H, horizon, world, warm) {
    var shift = -(world.x || 0) * W * 0.25;
    var i;
    ctx.save();
    ctx.translate(shift, 0);
    var blocks = SLOT_COUNT * 6;
    for (i = -2; i < blocks; i++) {
      var bx = i * (W * 0.17) + W * 0.04;
      var bh = H * (0.05 + 0.055 * ((i * 37) % 5) / 5);
      var bw = W * 0.085;
      ctx.fillStyle = rgba(mix([40, 70, 92], [70, 54, 44], warm * 0.45), 0.17);
      ctx.fillRect(bx, horizon - bh, bw, bh);
      ctx.fillStyle = rgba(mix(MACHINE, WARM, warm * 0.4), 0.05);
      for (var r = 0; r < 3; r++) {
        ctx.fillRect(bx + bw * 0.18, horizon - bh + 6 + r * 7, bw * 0.64, 1);
      }
      ctx.fillStyle = rgba(mix(MACHINE, WARM, warm * 0.5), 0.14);
      ctx.fillRect(bx + bw * 0.2, horizon - bh + 3, 2, 2);
    }
    ctx.beginPath();
    for (i = -3; i <= blocks * 2; i++) {
      var rx = i * W * 0.06;
      var ry = horizon - H * (0.02 + 0.012 * Math.sin(i * 0.9));
      if (i === -3) ctx.moveTo(rx, ry);
      else ctx.lineTo(rx, ry);
    }
    ctx.strokeStyle = rgba(mix(MACHINE, WARM, warm * 0.3), 0.16);
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.restore();
  }

  /* 中景（0.58 速）：地平线、数据路径与地面、真实活跃日期刻度、段间校准点。 */
  function drawMid(ctx, W, H, horizon, world, state, companion, warm, now) {
    var shift = -(world.x || 0) * W * 0.58;
    var span = SLOT_COUNT * W;
    var line = mix(MACHINE, WARM, warm * 0.6);

    var ground = ctx.createLinearGradient(0, horizon, 0, H);
    ground.addColorStop(0, rgba(line, 0.1));
    ground.addColorStop(1, rgba(line, 0.02));
    ctx.fillStyle = ground;
    ctx.fillRect(0, horizon, W, H - horizon);

    ctx.save();
    ctx.translate(shift, 0);

    ctx.beginPath();
    ctx.moveTo(-W, horizon);
    ctx.lineTo(span + W, horizon);
    ctx.strokeStyle = rgba(line, 0.26);
    ctx.lineWidth = 1.2;
    ctx.stroke();

    ctx.beginPath();
    ctx.moveTo(-W, horizon + 7.5);
    ctx.lineTo(span + W, horizon + 7.5);
    ctx.strokeStyle = rgba(line, 0.08);
    ctx.setLineDash([2, 9]);
    ctx.stroke();
    ctx.setLineDash([]);

    /* 数据路径与移动点都是“机器已就绪”的产物：未就绪时世界只剩暗色硬件轮廓，
       地平线、站点与日期刻度属于长卷结构，仍按事实静态绘制。 */
    if (state && state.machineReady) {
      ctx.beginPath();
      for (var px = -W; px <= span + W; px += 12) {
        var py = pathY(W, px) * H;
        if (px === -W) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.strokeStyle = rgba(line, 0.22);
      ctx.lineWidth = 1.2;
      ctx.stroke();

      var phase = (now * 0.00004) % 1;
      for (var i = 0; i < 7; i++) {
        var u = (phase + i / 7) % 1;
        var wx = -W * 0.4 + u * span * 1.2;
        var wy = pathY(W, wx) * H;
        ctx.fillStyle = rgba(mix(MACHINE, WARM, 0.15 + 0.5 * u), 0.5);
        ctx.beginPath();
        ctx.arc(wx, wy, 1.8, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    var days = Math.max(0, Math.min(6, Number(state.activeDays) || 0));
    for (var slot = 0; slot < SLOT_COUNT; slot++) {
      /* 中景是 0.58 速的连续平面：站点与刻度也要按 0.58 排布，
         否则摄影机走到第 3 段时该段刻度会被推到 W 之外，第 3 段就等于没有刻度。 */
      var base = slot * W * 0.58 + W * 0.3;
      ctx.fillStyle = rgba(line, slot === 0 ? 0.2 : 0.12);
      ctx.fillRect(base, horizon + 9, 1, 14);
      /* 刻度是陪伴事实的产物：活跃日期不足 2 天时第 3/4 段只有站点，没有日期刻度。 */
      if (slot >= 2 && companion) {
        for (var d = 0; d < days; d++) {
          ctx.fillStyle = rgba(mix(MACHINE, WARM, 0.2 + 0.12 * d), 0.24);
          ctx.fillRect(base - W * 0.12 + d * 18, horizon + 9, 2, 10 + d);
        }
      }
    }
    ctx.restore();
  }

  /* 近景（1.0 速）：一格一景，只按摄影机位移平移；离开视口的格不再绘制。 */
  function drawStage(ctx, rt, slot) {
    var dx = (slot - rt.frontier.x) * rt.W;
    if (dx <= -rt.W || dx >= rt.W) return;
    ctx.save();
    ctx.translate(dx, 0);
    if (slot === 0) drawMachineSlot(ctx, rt, { dim: 1 });
    else if (slot === 1) drawBirthSlot(ctx, rt);
    else if (slot === 2) drawCompanionSlot(ctx, rt);
    else drawHumanSlot(ctx, rt);
    ctx.restore();
  }

  /* 那台机器：四段共用同一个位置（右侧视觉带里，卡片之外），越往后越暗，成为“起源”。
   * 盒子尺寸进 LIVE.server，探针与断点断言都从这里取，不另设数字。 */
  function drawServer(ctx, rt, dim, scale) {
    var W = rt.W;
    var H = rt.H;
    var ground = H * GROUND_Y;
    var sc = clamp01(scale == null ? 1 : scale);
    var w = SERVER_W * sc;
    var h = H * SERVER_H * sc;
    var x = W - SERVER_RIGHT - SERVER_W / 2;
    var left = x - w / 2;
    var top = ground - h;
    var lit = rt.state.machineReady ? 0.9 : 0.3;

    ctx.fillStyle = "rgba(0, 0, 0, " + 0.22 * dim + ")";
    ctx.beginPath();
    ctx.ellipse(x, ground + 3, w * 0.62, 5, 0, 0, Math.PI * 2);
    ctx.fill();

    ctx.fillStyle = "rgba(" + BODY + ", " + 0.86 * dim + ")";
    ctx.beginPath();
    ctx.moveTo(left + 4, top);
    ctx.lineTo(left + w - 4, top);
    ctx.quadraticCurveTo(left + w, top, left + w, top + 5);
    ctx.lineTo(left + w, ground);
    ctx.lineTo(left, ground);
    ctx.lineTo(left, top + 5);
    ctx.quadraticCurveTo(left, top, left + 4, top);
    ctx.closePath();
    ctx.fill();
    ctx.strokeStyle = rgba(rt.line, 0.5 * dim);
    ctx.lineWidth = 1.2;
    ctx.stroke();

    var inner = ctx.createLinearGradient(left, top, left + w, ground);
    inner.addColorStop(0, rgba(rt.line, 0.26 * dim * lit));
    inner.addColorStop(1, rgba(rt.line, 0.06 * dim * lit));
    ctx.fillStyle = inner;
    ctx.fillRect(left + w * 0.12, top + h * 0.12, w * 0.76, h * 0.42);

    for (var r = 0; r < 3; r++) {
      var ry = top + h * (0.12 + r * 0.15);
      ctx.fillStyle = rgba(rt.line, 0.18 * dim * lit);
      ctx.fillRect(left + w * 0.18, ry, w * 0.5, 2);
      ctx.fillStyle = rgba(mix(MACHINE, WARM, 0.2), (0.4 * lit + 0.1) * dim);
      ctx.fillRect(left + w * 0.72, ry, 3, 3);
    }

    for (var p = 0; p < 4; p++) {
      ctx.fillStyle = rgba(rt.line, 0.24 * dim * lit);
      ctx.fillRect(left + w * 0.16 + p * w * 0.11, ground - h * 0.12, w * 0.06, h * 0.05);
    }

    ctx.strokeStyle = rgba(rt.line, 0.1 * dim);
    ctx.lineWidth = 1;
    for (var v = 1; v < 4; v++) {
      ctx.beginPath();
      ctx.moveTo(left + w * v * 0.2, top + 6);
      ctx.lineTo(left + w * v * 0.2, ground - 3);
      ctx.stroke();
    }
  }

  /* 01 机器：尚未有人，数据只有出站线，没有落点。线自机身向左散进世界。 */
  function drawMachineSlot(ctx, rt) {
    var W = rt.W;
    var H = rt.H;
    drawServer(ctx, rt, 1);
    if (!rt.state.machineReady) return;
    var srcX = W - SERVER_RIGHT - SERVER_W - 6;
    for (var i = 0; i < 3; i++) {
      var y = H * (0.5 + i * 0.06);
      ctx.beginPath();
      ctx.moveTo(srcX, y);
      ctx.bezierCurveTo(srcX - W * 0.16, y, W * 0.42, y - H * 0.02, W * 0.2, y - H * 0.01);
      ctx.strokeStyle = rgba(rt.line, 0.16 - i * 0.03);
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 7]);
      ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  /* 人物几何：路径坐标以“身高 = 1、脚底 y = 0、身体轴 x = 0”为单位，
   * 这里把单位换成像素。`box` 是这条轮廓真正落到的画布范围（含 E2 轮廓带出的一点点背景），
   * `char` 是她本人的包围盒——探针用 `box` 检查“整个人在视口里”，用 `char` 判断她够不够大。 */
  function figureOf(rt, slot) {
    var spec = FIG_SPEC[slot];
    if (!spec) return null;
    var shape = SHAPES && SHAPES[spec.mode];
    if (!shape) return null;
    var f = rt.H * CAT_H * spec.scale;
    var cx = rt.W - catXOf(rt.H);
    var feet = rt.H * GROUND_Y;
    var sc = shape.scene || { left: -0.16, right: 0.16, top: -1, bottom: 0 };
    var ch = shape.char || sc;
    return {
      mode: spec.mode,
      scale: spec.scale,
      alpha: spec.alpha,
      ink: spec.ink,
      cx: cx,
      feet: feet,
      f: f,
      charH: f,
      bodyHalf: Math.max(Math.abs(ch.left), Math.abs(ch.right)) * f,
      box: {
        x0: cx + sc.left * f, y0: feet + sc.top * f,
        x1: cx + sc.right * f, y1: feet + sc.bottom * f,
      },
      char: {
        x0: cx + ch.left * f, y0: feet + ch.top * f,
        x1: cx + ch.right * f, y1: feet + ch.bottom * f,
      },
    };
  }

  /* 把当下阶段的矢量轮廓画进右侧视觉带：先一层人物背后的光晕，再按轮廓裁出人物，
   * 依次落剪影底色 → 六级明暗 → 内部线 → 薄荷轮廓光；04 心层齐备时把心核压在她胸口。
   * 02 只画到六成墨量与三成明暗，像是刚被数据拼出来的人。 */
  function drawFigure(ctx, rt, slot, alpha, withCore) {
    var g = figureOf(rt, slot);
    if (!g || !rt.wide) return;
    var paths = pathsFor(g.mode);
    if (!paths) return;
    var a = clamp01(alpha == null ? 1 : alpha) * g.alpha;
    if (a <= 0.004) return;
    var f = g.f;
    var rim = mix(MINT, WARM, 0.2 + rt.warm * 0.5);

    var halo = ctx.createRadialGradient(g.cx, g.feet - 0.55 * f, 0, g.cx, g.feet - 0.55 * f, 0.46 * f);
    halo.addColorStop(0, rgba(rim, 0.1 * a));
    halo.addColorStop(1, rgba(rim, 0));
    ctx.fillStyle = halo;
    ctx.fillRect(g.cx - 0.52 * f, g.feet - 1.14 * f, 1.04 * f, 1.2 * f);

    ctx.save();
    ctx.translate(g.cx, g.feet);
    ctx.scale(f, f);
    /* 剪影先铺一层实心底色：世界线绝不能从人物中间穿过去。 */
    ctx.globalAlpha = 0.96 * a;
    ctx.fillStyle = "rgba(" + BODY + ",1)";
    ctx.fill(paths.outline);
    var ink = g.ink;
    var i;
    for (i = 0; i < paths.tones.length; i++) {
      ctx.globalAlpha = Math.min(1, 0.98 * a * ink);
      ctx.fillStyle = paths.tones[i].color;
      ctx.fill(paths.tones[i].path);
      ctx.strokeStyle = "rgba(12,17,22,0.55)";
      ctx.lineWidth = 1.1 / f;
      ctx.stroke(paths.tones[i].path);
    }
    if (ink > 0.5) {
      ctx.globalAlpha = 0.5 * a;
      ctx.strokeStyle = "rgba(10,14,18,0.85)";
      ctx.lineWidth = 1 / f;
      for (i = 0; i < paths.details.length; i++) ctx.stroke(paths.details[i]);
    }
    /* 轮廓光：她始终是“被画出来的那条线”，不是一块贴上去的图。 */
    ctx.globalAlpha = (0.42 + 0.3 * a) * Math.min(1, 0.6 + ink * 0.4);
    ctx.strokeStyle = rgba(rim, 1);
    ctx.lineWidth = 1.7 / f;
    ctx.stroke(paths.outline);
    ctx.restore();

    if (!withCore || !rt.heart) return;
    var k = clamp01(rt.view.heart);
    if (k <= 0.004) return;
    ctx.save();
    ctx.translate(g.cx, g.feet);
    var f = g.f;
    var coreGlow = ctx.createRadialGradient(0, -CHEST * f, 0, 0, -CHEST * f, 0.14 * f);
    coreGlow.addColorStop(0, rgba(mix(WARM, [255, 238, 196], 0.62), 0.52 * k));
    coreGlow.addColorStop(0.42, rgba(mix(MINT, WARM, 0.35), 0.2 * k));
    coreGlow.addColorStop(1, rgba(WARM, 0));
    ctx.fillStyle = coreGlow;
    ctx.fillRect(-0.14 * f, -(CHEST + 0.14) * f, 0.28 * f, 0.28 * f);
    /* 核心是一点暖金：胸口这颗心是“被养出来的”，不是一块冷白的机器灯。 */
    ctx.fillStyle = "rgba(" + CORE + "," + 0.94 * k + ")";
    ctx.beginPath();
    ctx.arc(0, -CHEST * f, 0.015 * f, 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = rgba(mix(MINT, [255, 255, 255], 0.4), 0.5 * k);
    ctx.lineWidth = 1;
    ctx.beginPath();
    /* 核心是“已经稳定下来的心”：外环用固定半径，不随时间鼓动；
       数据流动画只留在中景路径与 02 汇聚层，核心区逐帧像素必须完全一致。 */
    ctx.arc(0, -CHEST * f, 0.034 * f, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }

  /* 年轮：只在有有效记忆的段出现；每条记忆一环，首次生成 900ms 由内向外长出。 */
  function drawRings(ctx, rt) {
    var n = rt.memories;
    var fade = clamp01(rt.view.rings || 0);
    if (!n || fade <= 0.004) return;
    var cx = rt.W * RING_CX;
    var cy = rt.H * RING_CY;
    var births = rt.view.ringBirths || [];
    var ground = rt.H * GROUND_Y;

    ctx.strokeStyle = rgba(rt.line, 0.1 * fade);
    ctx.lineWidth = 1;
    for (var r0 = 0; r0 < 3; r0++) {
      ctx.beginPath();
      ctx.moveTo(cx, cy + 4);
      ctx.quadraticCurveTo(cx + (r0 - 1) * 26, cy + (ground - cy) * 0.6, cx + (r0 - 1) * 54, ground);
      ctx.stroke();
    }

    for (var k = 0; k < n; k++) {
      var born = Number(births[k]) || 0;
      /* 减少动态（snap 帧，dt=0）时年轮直接是完成态，不播 900ms 生长。 */
      var t = born > 0 && rt.dt > 0 ? clamp01((rt.now - born) / 900) : 1;
      var grow = Math.sin(t * Math.PI / 2);
      var r = (RING_BASE + k * RING_STEP) * grow;
      if (r < 6) continue;
      ctx.beginPath();
      ctx.arc(cx, cy, r, -Math.PI * 0.86, Math.PI * 0.8);
      ctx.strokeStyle = rgba(mix(MACHINE, WARM, 0.1 + 0.08 * k), (0.4 + 0.03 * k) * fade);
      ctx.lineWidth = k === n - 1 ? 1.9 : 1.2;
      ctx.stroke();
      ctx.fillStyle = rgba(rt.line, 0.42 * fade);
      ctx.beginPath();
      ctx.arc(cx + Math.cos(-Math.PI * 0.86) * r, cy + Math.sin(-Math.PI * 0.86) * r, 1.7, 0, Math.PI * 2);
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(cx + Math.cos(-0.75 + k * 0.5) * r * 0.98, cy + Math.sin(-0.75 + k * 0.5) * r * 0.98);
      ctx.strokeStyle = rgba(rt.line, 0.14 * fade);
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    ctx.fillStyle = rgba(rt.line, 0.55 * fade);
    ctx.beginPath();
    ctx.arc(cx, cy, 2.6, 0, Math.PI * 2);
    ctx.fill();
  }

  /* “我”不再是一只手：陪伴由一条连线表示——画面左缘外的冷色节点（机器那头来的、看不见的“我”）、
   * 她身侧的暖色节点，两节点之间只有一条微微抬起的弧。两个节点都落在一个紧凑的盒子里，
   * 盒子由 METRICS.link 回写，探针只认“有陪伴事实时这条连线存在、没事实时一个像素都没有”。 */
  function linkGeom(rt, slot) {
    var W = rt.W;
    var f = rt.H * CAT_H;
    var feet = rt.H * GROUND_Y;
    var cx = W - catXOf(rt.H);
    var spec = FIG_SPEC[Number(slot)] || FIG_SPEC[1];
    var shape = SHAPES && SHAPES[spec.mode];
    var ch = (shape && shape.char) || { left: -0.26 };
    var edge = cx + ch.left * f * spec.scale;
    var warm = { x: edge - LINK_GAP * f, y: feet - LINK_HEIGHT * f };
    var cool = { x: warm.x - LINK_SPAN * f, y: feet - (LINK_HEIGHT + 0.14) * f };
    return {
      f: f,
      cool: cool,
      warm: warm,
      left: cool.x - 0.055 * f,
      right: warm.x + 0.045 * f,
      top: Math.min(cool.y, warm.y) - 0.12 * f,
      bottom: Math.max(cool.y, warm.y) + 0.06 * f,
    };
  }

  function drawCompanionLink(ctx, rt, alpha, slot) {
    var k = clamp01(alpha);
    if (k <= 0.004 || !rt.wide || !rt.companion) return;
    var g = linkGeom(rt, slot);
    var f = g.f;
    var warmCol = mix(CORE ? [255, 215, 135] : WARM, WARM, 0.35 + rt.warm * 0.4);
    var coolCol = mix(COOL, MINT, 0.35);
    var mid = {
      x: (g.cool.x + g.warm.x) / 2,
      y: Math.min(g.cool.y, g.warm.y) - LINK_LIFT * f * 1.9,
    };

    /* 弧：冷到暖的一次渐变，细到像一根神经，而不是一根管子。
     * 先垫一层散光，再压一条实线——面板玻璃前也读得出一条连续的线。 */
    var arc = ctx.createLinearGradient(g.cool.x, g.cool.y, g.warm.x, g.warm.y);
    arc.addColorStop(0, rgba(coolCol, 0.62 * k));
    arc.addColorStop(0.55, rgba(mix(coolCol, warmCol, 0.5), 0.56 * k));
    arc.addColorStop(1, rgba(warmCol, 0.72 * k));
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(g.cool.x, g.cool.y);
    ctx.quadraticCurveTo(mid.x, mid.y, g.warm.x, g.warm.y);
    ctx.strokeStyle = rgba(mix(coolCol, warmCol, 0.5), 0.14 * k);
    ctx.lineWidth = 6;
    ctx.stroke();
    ctx.strokeStyle = arc;
    ctx.lineWidth = 1.8;
    ctx.stroke();

    /* 冷节点：一枚空心环，像画面外的另一端还亮着；半个环落在左侧视觉带里。 */
    ctx.strokeStyle = rgba(coolCol, 0.82 * k);
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(g.cool.x, g.cool.y, 0.03 * f, 0, Math.PI * 2);
    ctx.stroke();
    ctx.fillStyle = rgba(coolCol, 0.6 * k);
    ctx.beginPath();
    ctx.arc(g.cool.x, g.cool.y, 0.009 * f, 0, Math.PI * 2);
    ctx.fill();

    /* 暖节点：紧挨她的身侧，实心一点——那头已经有人了。 */
    var glow = ctx.createRadialGradient(g.warm.x, g.warm.y, 0, g.warm.x, g.warm.y, 0.075 * f);
    glow.addColorStop(0, rgba(warmCol, 0.42 * k));
    glow.addColorStop(1, rgba(warmCol, 0));
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(g.warm.x, g.warm.y, 0.075 * f, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = rgba(warmCol, 0.95 * k);
    ctx.beginPath();
    ctx.arc(g.warm.x, g.warm.y, 0.014 * f, 0, Math.PI * 2);
    ctx.fill();
  }

  /* 02 数据诞生：机器的数据弧线汇聚成猫娘；没有人物事实时只是尚未成形的数据点云。 */
  function drawBirthSlot(ctx, rt) {
    var W = rt.W;
    var H = rt.H;
    var ground = H * GROUND_Y;
    var f = H * CAT_H;
    drawServer(ctx, rt, 0.62, 0.68);
    var srcX = W - SERVER_RIGHT - SERVER_W - 4;
    var targetX = W - catXOf(H);
    var targetY = ground - f * CHEST;
    var ready = Boolean(rt.state.machineReady);
    if (ready && rt.human && rt.wide) {
      /* 数据正在成形的光柱只属于 02：03/04 是已经成形的人，没有这一层，
       * 四段站位因此各有各的地面与轮廓。画在她之前，不压她的实心墨迹。 */
      var veil = ctx.createRadialGradient(
        targetX, ground - 0.62 * f, 0, targetX, ground - 0.62 * f, 0.64 * f
      );
      veil.addColorStop(0, rgba(MINT, 0.15));
      veil.addColorStop(0.55, rgba(MINT, 0.08));
      veil.addColorStop(1, rgba(MINT, 0));
      ctx.fillStyle = veil;
      ctx.fillRect(targetX - 0.7 * f, ground - 1.08 * f, 1.4 * f, 1.14 * f);
    }
    /* 汇聚弧与成形点云同属“数据抵达”这一层：机器未就绪时只有暗色服务器剪影，
       不画弧线，也不画“正在长成的人”。 */
    if (ready) {
      for (var i = 0; i < 4; i++) {
        ctx.beginPath();
        ctx.moveTo(srcX, ground - H * (0.30 - i * 0.035));
        ctx.bezierCurveTo(
          srcX - W * 0.1, ground - H * (0.46 + i * 0.05),
          targetX + f * 0.34, targetY - f * (0.34 - i * 0.06),
          targetX, targetY + (i - 1.5) * f * 0.09
        );
        ctx.strokeStyle = rgba(rt.line, 0.14 + i * 0.02);
        ctx.lineWidth = 1;
        ctx.stroke();
      }
    }
    if (rt.human && rt.wide) {
      drawFigure(ctx, rt, 1, rt.view.figure || 0, false);
    } else if (ready) {
      for (var d = 0; d < 9; d++) {
        var a = (d / 9) * Math.PI * 2 + 0.4;
        ctx.fillStyle = rgba(rt.line, 0.3);
        ctx.beginPath();
        ctx.arc(
          targetX + Math.cos(a) * f * (0.14 + 0.03 * d),
          targetY + Math.sin(a) * f * 0.16, 1.4, 0, Math.PI * 2
        );
        ctx.fill();
      }
    }
  }

  /* 03 陪伴成长：机器退成背景，猫娘站在带里，陪伴事实到了一只手从右侧伸向她。 */
  function drawCompanionSlot(ctx, rt) {
    var W = rt.W;
    var H = rt.H;
    var ground = H * GROUND_Y;
    drawServer(ctx, rt, 0.45);
    /* 一条低伏的线从机身连到她脚下：起源与人的关系只剩这一根，不再跨画面。 */
    ctx.beginPath();
    ctx.moveTo(W - SERVER_RIGHT - SERVER_W, ground - 6);
    ctx.quadraticCurveTo(W - SERVER_RIGHT - SERVER_W * 0.4, ground - 2, W - catXOf(H), ground - 4);
    ctx.strokeStyle = rgba(rt.line, 0.12);
    ctx.lineWidth = 1;
    ctx.stroke();
    drawRings(ctx, rt);
    if (rt.human && rt.wide) drawFigure(ctx, rt, 2, rt.view.figure || 0, false);
    if (rt.companion && rt.wide) drawCompanionLink(ctx, rt, rt.view.companion || 0, 2);
  }

  /* 04 成为人：外部数据只剩一条来路，猫娘站定，心层齐备时核心亮起。 */
  function drawHumanSlot(ctx, rt) {
    var W = rt.W;
    var H = rt.H;
    var ground = H * GROUND_Y;
    drawServer(ctx, rt, 0.3);
    ctx.beginPath();
    ctx.moveTo(W - SERVER_RIGHT - SERVER_W, ground - 6);
    ctx.quadraticCurveTo(W - SERVER_RIGHT - SERVER_W * 0.4, ground - 2, W - catXOf(H), ground - 4);
    ctx.strokeStyle = rgba(rt.line, 0.08);
    ctx.lineWidth = 1;
    ctx.stroke();
    drawRings(ctx, rt);
    if (rt.heart) {
      /* 心亮起时地面也暖：04 段独有的近景光，不与 03 共用同一片地面。 */
      var glow = ctx.createRadialGradient(W - catXOf(H), ground + 6, 0, W - catXOf(H), ground + 6, W * 0.42);
      glow.addColorStop(0, rgba(mix([200, 150, 90], WARM, 0.45), (0.16 + 0.05 * clamp01(rt.view.love)) * clamp01(rt.view.heart)));
      glow.addColorStop(1, rgba(WARM, 0));
      ctx.fillStyle = glow;
      ctx.fillRect(0, ground - 8, W, H - ground + 8);
    }
    if (rt.human && rt.wide) drawFigure(ctx, rt, 3, rt.view.figure || 0, true);
    if (rt.companion && rt.wide) drawCompanionLink(ctx, rt, rt.view.companion || 0, 3);
  }


  /* ---------------- 时间沉淀层（跨组 1200ms） ----------------
   * 只按 frame.time 的进度落笔：加速蓄势 → 流逝掠过 → 沉积落地。idle 一笔都不画，
   * 所以减少动态与转场结束后都不会留下临时时间层。形状由进度与固定哈希决定，
   * 不读时钟、不累积，同一进度重复绘制得到同一画面。
   */
  var TIME_MARKS = 13;
  var TIME_DUST = 16;

  function hash01(i) {
    var v = Math.sin(i * 12.9898) * 43758.5453;
    return v - Math.floor(v);
  }

  /* 阶段包络：加速期升起，流逝期满，沉积期退到零——local=1 时与 idle 完全一致，不留残墨。 */
  function timeEnvelope(phase, local) {
    if (phase === "accelerate") return 0.35 + 0.65 * local;
    if (phase === "elapse") return 1;
    /* 沉积段的淡出比线性更陡：进度到顶时墨迹已经先化开，收尾是渐隐而不是被切掉。 */
    if (phase === "settle") return Math.pow(1 - local, 2);
    return 0;
  }

  /* 掠过的时间刻痕：只有长短，不写年份、日期或计数。 */
  function drawTimeScars(ctx, rt, envelope, progress, ground) {
    var W = rt.W;
    var H = rt.H;
    ctx.lineWidth = 1;
    for (var i = 0; i < TIME_MARKS; i++) {
      var u = (i / TIME_MARKS + progress * 1.35) % 1;
      var x = u * (W + 120) - 60;
      var tall = H * (0.028 + 0.07 * hash01(i + 1));
      var alpha = 0.16 * envelope * (0.35 + 0.65 * Math.sin(u * Math.PI));
      if (alpha <= 0.004) continue;
      ctx.strokeStyle = rgba(rt.line, alpha);
      ctx.beginPath();
      ctx.moveTo(x, ground - tall);
      ctx.lineTo(x, ground - tall * 0.3);
      ctx.stroke();
    }
  }

  /* 扩张弧只画成地面椭圆弧：真实记忆年轮仍是唯一的同心圆。 */
  function drawTimeRings(ctx, rt, envelope, progress, ground) {
    var cx = rt.W * 0.5;
    var grow = 0.35 + 0.65 * progress;
    for (var i = 0; i < 3; i++) {
      var r = rt.W * (0.05 + 0.05 * i) + rt.W * 0.18 * grow;
      var alpha = 0.13 * envelope * (1 - 0.4 * progress) * (1 - 0.22 * i);
      if (alpha <= 0.004) continue;
      ctx.beginPath();
      ctx.ellipse(cx, ground, r, r * 0.2, 0, Math.PI * 1.04, Math.PI * 1.96);
      ctx.strokeStyle = rgba(mix(MACHINE, WARM, 0.35 + 0.35 * progress), alpha);
      ctx.lineWidth = 1.1;
      ctx.stroke();
    }
  }

  /* 下沉光尘：起点由固定哈希给出，落点永远是地面；进度到 1 时全部落到地面上。 */
  function drawTimeDust(ctx, rt, envelope, progress, ground) {
    var W = rt.W;
    var H = rt.H;
    for (var i = 0; i < TIME_DUST; i++) {
      var startY = rt.horizon - H * (0.04 + 0.28 * hash01(i + 11));
      var stagger = 0.14 * hash01(i + 5);
      var fall = clamp01((progress - stagger) / (1 - stagger));
      var y = startY + (ground - startY) * fall;
      var x = W * (0.04 + 0.92 * hash01(i + 3)) + W * 0.012 * Math.sin(progress * 5 + i);
      var alpha = 0.42 * envelope * (1 - 0.6 * fall);
      if (alpha <= 0.006) continue;
      ctx.fillStyle = rgba(mix(MACHINE, WARM, 0.2 + 0.5 * fall), alpha);
      ctx.beginPath();
      ctx.arc(x, y, 1 + 1.1 * hash01(i + 17), 0, Math.PI * 2);
      ctx.fill();
    }
  }

  /* 沉积：光尘落定后地面留下短横纹，只在沉积阶段存在；两端都归零，进出都没有断点。 */
  function drawTimeBed(ctx, rt, envelope, local, ground) {
    var W = rt.W;
    var k = clamp01(local);
    var ink = 0.15 * envelope * Math.sin(Math.PI * k);
    if (ink <= 0.004) return;
    ctx.lineWidth = 1;
    for (var i = 0; i < 5; i++) {
      var width = W * (0.05 + 0.11 * hash01(i + 21)) * (0.4 + 0.6 * k);
      var cx = W * (0.1 + 0.19 * i) + W * 0.02 * Math.sin(k * 4 + i);
      ctx.strokeStyle = rgba(rt.line, ink * (1 - 0.22 * i));
      ctx.beginPath();
      ctx.moveTo(cx - width / 2, ground + 4 + i * 2.2);
      ctx.lineTo(cx + width / 2, ground + 4 + i * 2.2);
      ctx.stroke();
    }
  }

  /* 阶段衔接各有侧重：0→1 数据汇聚，1→2 刻痕与路径延伸，2→3 外部数据退去、核心落位。 */
  function drawTimePassage(ctx, rt, envelope, progress, ground) {
    var W = rt.W;
    var H = rt.H;
    var target = Number(rt.timeTo);
    var cameraX = rt.frontier.x;
    if (target === 1) {
      /* 机器的落点已经在她身后：汇聚线从世界左端的长弧收进她胸口，跨度远超画面三分之一。 */
      var catX = W - catXOf(H);
      var sourceX = W * 0.1;
      var chestY = ground - H * CAT_H * CHEST;
      ctx.lineWidth = 1;
      for (var i = 0; i < 4; i++) {
        var y0 = ground - H * (0.2 + i * 0.035);
        ctx.beginPath();
        ctx.moveTo(sourceX, y0);
        ctx.quadraticCurveTo((sourceX + catX) / 2, y0 - H * 0.12 * envelope, catX, chestY + (i - 1.5) * H * 0.04);
        /* 整条汇聚线的墨量都挂在包络上：收尾时和 accel/settle 一样归零，idle 前不留 0.07 的底墨。 */
        ctx.strokeStyle = rgba(rt.line, 0.17 * envelope * (1 - 0.15 * i));
        ctx.stroke();
      }
      return;
    }
    if (target === 2) {
      var shift = -cameraX * W * 0.58;
      ctx.save();
      ctx.setLineDash([4, 9]);
      ctx.lineDashOffset = -progress * 140;
      ctx.beginPath();
      for (var px = 0; px <= W; px += 18) {
        var py = pathY(W, px - shift) * H;
        if (px === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.strokeStyle = rgba(rt.line, 0.2 * envelope);
      ctx.lineWidth = 1.4;
      ctx.stroke();
      ctx.restore();
      return;
    }
    if (target !== 3) return;
    var veil = ctx.createLinearGradient(0, rt.horizon - H * 0.26, 0, ground + 8);
    veil.addColorStop(0, rgba([10, 14, 20], 0.1 * envelope));
    veil.addColorStop(1, rgba([10, 14, 20], 0));
    ctx.fillStyle = veil;
    ctx.fillRect(0, rt.horizon - H * 0.26, W, ground + 8 - (rt.horizon - H * 0.26));
    if (!rt.heart) return;
    var settleX = W - catXOf(H);
    var drop = clamp01((progress - 0.1) / 0.9);
    ctx.fillStyle = "rgba(" + CORE + "," + 0.5 * envelope * (1 - 0.3 * drop) + ")";
    ctx.beginPath();
    ctx.arc(settleX, ground - H * CAT_H * CHEST - H * 0.24 * (1 - drop), 2.4, 0, Math.PI * 2);
    ctx.fill();
  }

  function drawTimeLayer(ctx, rt) {
    var time = rt.time || {};
    var phase = String(time.phase || "idle");
    if (phase === "idle") return;
    var envelope = timeEnvelope(phase, clamp01(time.local));
    if (envelope <= 0.004) return;
    var ground = rt.H * GROUND_Y;
    var progress = clamp01(time.progress);
    drawTimeScars(ctx, rt, envelope, progress, ground);
    drawTimeRings(ctx, rt, envelope, progress, ground);
    drawTimeDust(ctx, rt, envelope, progress, ground);
    if (phase === "settle") drawTimeBed(ctx, rt, envelope, clamp01(time.local), ground);
    drawTimePassage(ctx, rt, envelope, progress, ground);
  }

  /* ---------------- 小栏目边缘短动作（13 页各自一次，800ms） ----------------
   * 只画在宽屏视觉带右上的留白里：1px 线、alpha ≤0.24、运动光点 ≤3 个。
   * 进度只来自 story.js 的 edge.progress（0→1 一次），这里不读时钟也不累积：
   * progress=0 一笔不画，progress=1 是各页不同的终态形状，之后不再重复。
   */
  var EDGE_W = 220;
  var EDGE_H = 48;
  var EDGE_RIGHT = 32;
  var EDGE_TOP = 0.155;
  /* 画布坐标：顶栏 76 + 新闻条 30 + 画布上移 24 = 130，再留 4px。 */
  var EDGE_TOP_MIN = 134;
  var EDGE_HEAD_GAP = 8;
  var EDGE_ALPHA = 0.24;

  /* 生长进度：在 start..end 之间推进，其余时间停在 0/1。 */
  function edgeGrow(p, start, end) {
    if (end <= start) return p >= start ? 1 : 0;
    return clamp01((p - start) / (end - start));
  }

  /* 长度为 0 的线在圆头下会留下一个点：alpha 也跟着生长一起抬起来。 */
  function edgeGate(k) {
    return k <= 0.004 ? 0 : Math.min(1, k * 2.2);
  }

  function edgeStroke(ctx, rt, k, build) {
    var a = EDGE_ALPHA * clamp01(k);
    if (a <= 0.004) return;
    ctx.strokeStyle = rgba(rt.line, a);
    ctx.beginPath();
    build(ctx);
    ctx.stroke();
  }

  function edgeSeg(ctx, rt, k, x0, y0, x1, y1) {
    edgeStroke(ctx, rt, k, function (c) {
      c.moveTo(x0, y0);
      c.lineTo(x1, y1);
    });
  }

  function edgeH(ctx, rt, k, x0, x1, y) {
    edgeSeg(ctx, rt, k, x0, y, x1, y);
  }

  function edgeV(ctx, rt, k, x, y0, y1) {
    edgeSeg(ctx, rt, k, x, y0, x, y1);
  }

  function edgeBox(ctx, rt, k, x, y, w, h) {
    var a = EDGE_ALPHA * clamp01(k);
    if (a <= 0.004) return;
    ctx.strokeStyle = rgba(rt.line, a);
    ctx.strokeRect(x, y, w, h);
  }

  /* weight：光点压在线端上时用 0.5，避免两笔叠墨把 alpha 顶到上限以上。 */
  function edgeDot(ctx, rt, k, x, y, r, weight) {
    var a = EDGE_ALPHA * clamp01(k) * (weight == null ? 1 : weight);
    if (a <= 0.004) return;
    ctx.fillStyle = rgba(rt.line, a);
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fill();
  }

  function edgeCircle(ctx, rt, k, x, y, r) {
    edgeStroke(ctx, rt, k, function (c) {
      c.arc(x, y, r, 0, Math.PI * 2);
    });
  }

  /* 圆弧从缺口一端扫到另一端：t=0 不画，t=1 是完整弧段。 */
  function edgeArc(ctx, rt, k, cx, cy, r, a0, a1, t) {
    if (t <= 0.004) return;
    edgeStroke(ctx, rt, k, function (c) {
      c.arc(cx, cy, r, a0, a0 + (a1 - a0) * clamp01(t));
    });
  }

  function edgePolyHead(pts, t) {
    var total = 0;
    var i;
    for (i = 1; i < pts.length; i++) {
      total += Math.abs(pts[i][0] - pts[i - 1][0]) + Math.abs(pts[i][1] - pts[i - 1][1]);
    }
    var target = total * clamp01(t);
    if (target <= 0) return [pts[0][0], pts[0][1]];
    var walked = 0;
    for (i = 1; i < pts.length; i++) {
      var x0 = pts[i - 1][0];
      var y0 = pts[i - 1][1];
      var x1 = pts[i][0];
      var y1 = pts[i][1];
      var seg = Math.abs(x1 - x0) + Math.abs(y1 - y0);
      if (walked + seg <= target) {
        walked += seg;
        continue;
      }
      var f = (target - walked) / (seg || 1);
      return [x0 + (x1 - x0) * f, y0 + (y1 - y0) * f];
    }
    return [pts[pts.length - 1][0], pts[pts.length - 1][1]];
  }

  /* 折线按长度部分落笔：一条路径一次 stroke，拐点不会叠墨。 */
  function edgePoly(ctx, rt, k, pts, t) {
    var total = 0;
    var i;
    for (i = 1; i < pts.length; i++) {
      total += Math.abs(pts[i][0] - pts[i - 1][0]) + Math.abs(pts[i][1] - pts[i - 1][1]);
    }
    var target = total * clamp01(t);
    if (target <= 0.6) return;
    edgeStroke(ctx, rt, k, function (c) {
      c.moveTo(pts[0][0], pts[0][1]);
      var walked = 0;
      for (var j = 1; j < pts.length; j++) {
        var x0 = pts[j - 1][0];
        var y0 = pts[j - 1][1];
        var x1 = pts[j][0];
        var y1 = pts[j][1];
        var seg = Math.abs(x1 - x0) + Math.abs(y1 - y0);
        if (walked + seg <= target) {
          c.lineTo(x1, y1);
          walked += seg;
          continue;
        }
        var f = (target - walked) / (seg || 1);
        c.lineTo(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f);
        return;
      }
    });
  }

  /* 二次曲线按参数部分落笔：用来做“曲线依次收束”的生长，而不是整条淡入。 */
  function edgeQuad(ctx, rt, k, x0, y0, cx, cy, x1, y1, t) {
    var steps = 28;
    var last = Math.max(1, Math.round(steps * clamp01(t)));
    if (clamp01(t) <= 0.01) return;
    edgeStroke(ctx, rt, k, function (c) {
      var i;
      for (i = 0; i <= last; i++) {
        var u = i / steps;
        var inv = 1 - u;
        var px = inv * inv * x0 + 2 * inv * u * cx + u * u * x1;
        var py = inv * inv * y0 + 2 * inv * u * cy + u * u * y1;
        if (i === 0) c.moveTo(px, py);
        else c.lineTo(px, py);
      }
    });
  }

  /* 13 页各自的终态形状：结构互不相同，换色冒充不了页身份。 */
  var EDGE_GLYPHS = {
    /* 01 运行状态：一排服务器指示刻度依次点亮。 */
    status: function (ctx, rt, p) {
      edgeH(ctx, rt, edgeGrow(p, 0, 0.35), 18, 202, 40);
      for (var i = 0; i < 5; i++) {
        var k = edgeGrow(p, 0.12 + i * 0.13, 0.42 + i * 0.13);
        edgeV(ctx, rt, edgeGate(k), 34 + i * 38, 38, 38 - 15 * k);
      }
    },

    /* 02 测试对话：两端各自长出一半，接成一条连接线，再落三个消息块。 */
    chat: function (ctx, rt, p) {
      edgeCircle(ctx, rt, edgeGrow(p, 0, 0.3), 26, 24, 5);
      edgeCircle(ctx, rt, edgeGrow(p, 0.05, 0.35), 194, 24, 5);
      var k = edgeGrow(p, 0.1, 0.75);
      edgeH(ctx, rt, edgeGate(k), 34, 34 + 74 * k, 24);
      edgeH(ctx, rt, edgeGate(k), 186 - 74 * k, 186, 24);
      for (var i = 0; i < 3; i++) {
        edgeBox(ctx, rt, edgeGrow(p, 0.5 + i * 0.15, 0.8 + i * 0.15), 66 + i * 40, 34, 5, 5);
      }
    },

    /* 03 会话：三条短路径依次归入同一个边缘节点。 */
    history: function (ctx, rt, p) {
      var ends = [[176, 14], [176, 24], [176, 34]];
      for (var i = 0; i < 3; i++) {
        var k = edgeGrow(p, 0.05 + i * 0.16, 0.55 + i * 0.16);
        edgeQuad(ctx, rt, edgeGate(k), 14, 6 + i * 18, 96, 6 + i * 18, ends[i][0], ends[i][1], k);
      }
      edgeCircle(ctx, rt, edgeGrow(p, 0.55, 0.95), 188, 24, 6);
      edgeDot(ctx, rt, edgeGrow(p, 0.75, 1), 188, 24, 2);
    },

    /* 04 任务：一个光点沿边缘路径走到终点后停下。 */
    tasks: function (ctx, rt, p) {
      var pts = [[12, 40], [52, 40], [52, 16], [120, 16], [120, 34], [178, 34]];
      var k = edgeGrow(p, 0.05, 0.9);
      edgePoly(ctx, rt, edgeGate(k), pts, k);
      if (k > 0.02 && k < 0.98) {
        /* 笔头落在刚画过的折线上：光点只做半强度，叠墨后仍不超过 0.24。 */
        var head = edgePolyHead(pts, k);
        edgeDot(ctx, rt, 1, head[0], head[1], 1.6, 0.5);
      }
    },

    /* 05 日志：细刻度从下向上短暂滚动一段后停住。 */
    logs: function (ctx, rt, p) {
      for (var i = 0; i < 6; i++) {
        var k = edgeGrow(p, i * 0.1, 0.4 + i * 0.1);
        var y = 7 + i * 6 + (1 - k) * 12;
        edgeH(ctx, rt, edgeGate(k), 18, 18 + (42 + (i % 3) * 38) * k, y);
      }
    },

    /* 06 记忆库：年轮弧一圈圈从缺口处延伸出来。 */
    memories: function (ctx, rt, p) {
      var radii = [36, 28, 20];
      for (var i = 0; i < 3; i++) {
        var k = edgeGrow(p, 0.05 + i * 0.14, 0.6 + i * 0.14);
        edgeArc(ctx, rt, edgeGate(k), 110, 52, radii[i], -Math.PI * 0.86, -Math.PI * 0.14, k);
      }
    },

    /* 07 人物：一个轮廓节点与既有数据路径接通。 */
    persons: function (ctx, rt, p) {
      edgeCircle(ctx, rt, edgeGrow(p, 0, 0.25), 26, 15, 6);
      var k = edgeGrow(p, 0.15, 0.8);
      edgeSeg(ctx, rt, edgeGate(k), 34, 21, 34 + 112 * k, 21 + 16 * k);
      edgeBox(ctx, rt, edgeGrow(p, 0.7, 1), 150, 30, 7, 7);
    },

    /* 08 人设：几段短划线重新排列成稳定参数刻度。 */
    persona: function (ctx, rt, p) {
      edgeV(ctx, rt, edgeGrow(p, 0, 0.3), 30, 6, 44);
      var lens = [26, 54, 40, 68, 34];
      for (var i = 0; i < 5; i++) {
        var k = edgeGrow(p, 0.1 + i * 0.12, 0.5 + i * 0.12);
        var jitter = (1 - k) * (i % 2 ? 5 : -5);
        edgeH(ctx, rt, edgeGate(k), 34, 34 + lens[i] * k, 10 + i * 8 + jitter);
      }
    },

    /* 09 设置：调节刻度移动到定位点后停下。 */
    settings: function (ctx, rt, p) {
      edgeH(ctx, rt, edgeGrow(p, 0, 0.3), 20, 200, 22);
      for (var i = 0; i < 5; i++) {
        edgeV(ctx, rt, edgeGrow(p, 0.15 + i * 0.08, 0.4 + i * 0.08), 48 + i * 28, 26, 31);
      }
      var k = edgeGrow(p, 0.2, 0.95);
      edgeDot(ctx, rt, edgeGate(k), 48 + 112 * k, 38, 2.4);
    },

    /* 10 QQ 接入：两个端点各走一步并接通。 */
    qq: function (ctx, rt, p) {
      if (p >= 0.999) {
        edgeStroke(ctx, rt, 1, function (c) {
          c.moveTo(16, 40);
          c.lineTo(16, 16);
          c.lineTo(204, 16);
          c.lineTo(204, 40);
        });
        return;
      }
      var left = edgeGrow(p, 0, 0.6);
      var right = edgeGrow(p, 0.4, 1);
      edgeStroke(ctx, rt, edgeGate(left), function (c) {
        c.moveTo(16, 40);
        c.lineTo(16, 16);
        c.lineTo(16 + 94 * left, 16);
      });
      edgeStroke(ctx, rt, edgeGate(right), function (c) {
        c.moveTo(204, 40);
        c.lineTo(204, 16);
        c.lineTo(204 - 94 * right, 16);
      });
    },

    /* 11 QQ 管理：两条短通道依次接通到同一节点。 */
    qqadmin: function (ctx, rt, p) {
      edgePoly(ctx, rt, edgeGate(edgeGrow(p, 0, 0.55)), [[196, 10], [104, 10], [44, 22]], edgeGrow(p, 0, 0.55));
      edgePoly(ctx, rt, edgeGate(edgeGrow(p, 0.4, 1)), [[196, 38], [104, 38], [44, 26]], edgeGrow(p, 0.4, 1));
      edgeCircle(ctx, rt, edgeGrow(p, 0.3, 0.9), 36, 24, 6);
      edgeDot(ctx, rt, edgeGrow(p, 0.75, 1), 36, 24, 1.8);
    },

    /* 12 插件：一个小模块沿边缘滑入插槽。 */
    plugins: function (ctx, rt, p) {
      edgeStroke(ctx, rt, edgeGrow(p, 0, 0.45), function (c) {
        c.moveTo(132, 8);
        c.lineTo(172, 8);
        c.lineTo(172, 40);
        c.lineTo(132, 40);
      });
      var k = edgeGrow(p, 0.3, 0.95);
      edgeBox(ctx, rt, edgeGate(k), 40 + 112 * k, 15, 12, 12);
    },

    /* 13 审批：两侧括弧向中间合拢成门形后停下。 */
    approvals: function (ctx, rt, p) {
      edgeV(ctx, rt, edgeGrow(p, 0, 0.35), 64, 8, 40);
      edgeV(ctx, rt, edgeGrow(p, 0.05, 0.4), 156, 8, 40);
      var k = edgeGrow(p, 0.25, 0.9);
      edgeH(ctx, rt, edgeGate(k), 66, 66 + 36 * k, 15);
      edgeH(ctx, rt, edgeGate(k), 66, 66 + 36 * k, 33);
      edgeH(ctx, rt, edgeGate(k), 154 - 36 * k, 154, 15);
      edgeH(ctx, rt, edgeGate(k), 154 - 36 * k, 154, 33);
    }
  };

  /* 边缘动作的落笔区：右侧视觉带上缘、人物头顶之上的留白。
   * 1266×803 下画布 1314×851 → x 1062–1282、y 136–184（人物实心墨迹从 194 起）。 */
  /* 猫娘头顶（含描边的猫耳尖）：边缘动作带必须停在这条线以上的留白里，放不下就省略。
   * 耳尖 1.044f，加上 1px 描边按 1.052f 取。 */
  var CAT_TOP = 1.052;

  function edgeHeadTop(rt) {
    var feet = rt.H * GROUND_Y;
    return feet - CAT_TOP * CAT_H * rt.H;
  }

  function edgeBoxOf(rt) {
    var y0 = Math.max(EDGE_TOP_MIN, rt.H * EDGE_TOP);
    var x0 = rt.W - EDGE_RIGHT - EDGE_W;
    if (x0 < 8) return null;
    if (y0 + EDGE_H + EDGE_HEAD_GAP > edgeHeadTop(rt)) return null;
    return { x: x0, y: y0, w: EDGE_W, h: EDGE_H };
  }

  function drawPageEdge(ctx, frame, edge) {
    if (!frame) return;
    var rt = runtimeOf(frame);
    if (!rt || !rt.wide) return;
    var box = edgeBoxOf(rt);
    if (!box) return;
    var glyph = EDGE_GLYPHS[edge && edge.page];
    if (typeof glyph !== "function") return;
    var p = edge && typeof edge.progress === "number" ? clamp01(edge.progress) : 1;
    ctx.save();
    ctx.translate(box.x, box.y);
    ctx.lineWidth = 1;
    ctx.lineCap = "round";
    glyph(ctx, rt, p);
    ctx.restore();
  }

  function drawWorld(ctx, frame) {
    var W = frame.W;
    var H = frame.H;
    var runtime = runtimeOf(frame);
    if (!runtime) return;

    drawSky(ctx, W, H, runtime.horizon, runtime.warm);
    drawFar(ctx, W, H, runtime.horizon, runtime.frontier, runtime.warm);
    drawMid(ctx, W, H, runtime.horizon, runtime.frontier, runtime.state, runtime.companion, runtime.warm, runtime.now);
    for (var slot = 0; slot < SLOT_COUNT; slot++) drawStage(ctx, runtime, slot);
    drawTimeLayer(ctx, runtime);
  }

  /* 两个绘制入口（世界 + 边缘动作）共用同一份运行时快照，颜色与断点只算一次。 */
  function runtimeOf(frame) {
    var W = frame.W;
    var H = frame.H;
    if (!(W > 1 && H > 1)) return null;
    var state = frame.state || {};
    var view = frame.view || {};
    var level = Number(frame.level) || 1;
    var horizon = Math.round(H * GROUND_Y) + 0.5;
    var human = Boolean(state.humanPresent || (Number(state.sessionCount) || 0) > 0);
    var runtime = {
      W: W,
      H: H,
      now: frame.now || 0,
      dt: Number(frame.dt) || 0,
      state: state,
      view: view,
      frontier: worldOf(frame),
      time: frame.time || { phase: "idle", progress: 1, local: 1 },
      timeTo: Number((frame.world || {}).to) || 0,
      horizon: horizon,
      level: level,
      human: human,
      companion: human && (Number(state.activeDays) || 0) >= 2,
      memories: Math.max(0, Math.min(MAX_RINGS, Number(state.memoryCount) || 0)),
      heart: level >= 6,
      warm: clamp01((view.warm || 0) * 0.6 + (view.love || 0) * 0.4),
    };
    runtime.line = mix(MACHINE, WARM, Math.min(0.72, runtime.warm * 0.6 + (level >= 4 ? 0.12 : 0)));
    runtime.wide = (Number(frame.viewW) || W) >= NARROW;
    /* 连线、人物与机器的盒子按当前画布回写一次：探针在任何人画出来之前也要读到有效数字。 */
    var slot = Math.round(Math.max(0, Math.min(3, runtime.frontier.x)));
    LIVE.catX = catXOf(H);
    var fig = figureOf(runtime, slot || 1);
    if (fig) {
      LIVE.figure.mode = fig.mode;
      LIVE.figure.scale = fig.scale;
      LIVE.figure.charH = fig.charH;
      LIVE.figure.charTop = fig.char.y0;
      LIVE.figure.charFeet = fig.feet;
      LIVE.figure.bodyHalf = fig.bodyHalf;
      LIVE.figure.box.x0 = fig.box.x0;
      LIVE.figure.box.y0 = fig.box.y0;
      LIVE.figure.box.x1 = fig.box.x1;
      LIVE.figure.box.y1 = fig.box.y1;
      LIVE.figure.char.x0 = fig.char.x0;
      LIVE.figure.char.y0 = fig.char.y0;
      LIVE.figure.char.x1 = fig.char.x1;
      LIVE.figure.char.y1 = fig.char.y1;
    }
    var link = linkGeom(runtime, slot || 1);
    LIVE.link.x0 = link.left;
    LIVE.link.y0 = link.top;
    LIVE.link.x1 = link.right;
    LIVE.link.y1 = link.bottom;
    LIVE.link.w = link.right - link.left;
    LIVE.link.h = link.bottom - link.top;
    LIVE.link.coolX = link.cool.x;
    LIVE.link.coolY = link.cool.y;
    LIVE.link.warmX = link.warm.x;
    LIVE.link.warmY = link.warm.y;
    LIVE.server.height = SERVER_H * H;
    return runtime;
  }

  function worldOf(frame) {
    var world = frame.world || {};
    return { x: Number(world.x) || 0 };
  }

  /* 只读绘制指标：探针从这里取锚点与断点，测试与绘制只有一个数字来源。 */
  var METRICS = Object.freeze({
    groundY: GROUND_Y,
    get catX() { return LIVE.catX; },
    figure: LIVE.figure,
    catH: CAT_H,
    link: LIVE.link,
    server: LIVE.server,
    chest: CHEST,
    ringCx: RING_CX,
    ringCy: RING_CY,
    slots: SLOT_COUNT,
    narrow: NARROW,
    edge: Object.freeze({
      width: EDGE_W,
      height: EDGE_H,
      rightInset: EDGE_RIGHT,
      top: EDGE_TOP,
      topMin: EDGE_TOP_MIN,
      headGap: EDGE_HEAD_GAP,
      alpha: EDGE_ALPHA,
    }),
  });

  window.BHStoryArt = Object.freeze({
    drawWorld: drawWorld,
    drawPageEdge: drawPageEdge,
    METRICS: METRICS,
  });
})();
