/* BotHeart 世界长卷 —— 四段一联画，细节只由真实事实加深。
 *
 *   window.BHStoryArt.drawWorld(ctx, frame)
 *   frame = { W, H, now, dt, state, level, view, world }
 *
 * 四段共享同一条地平线与同一条数据路径；摄影机在 world.x 上横移，
 * 近景只按 (slot - world.x) * W 平移，不做槽内裁剪，也不做半透明叠影。
 * 画面上没有任何人物、手、头或躯干：世界只由机器、数据、年轮与红蓝光点轨道构成。
 *   01 机器 → 02 蓝点为主、暖点弱，轨道开始形成 → 03 红蓝两点沿椭圆轨道互相环绕、
 *   一条细线把它们连起来（陪伴）→ 04 轨道收束、红蓝汇成视觉带中央的稳定金核（心）。
 * 宽屏（≥1100px）抽象标记落在右侧视觉带，并按宽高共同缩放（≥1400 明显更大）；
 * 窄屏不省略，缩成新闻条与首屏正文之间顶部右侧留白里的一份同构缩略轨道，正文不压缩。
 */
(function () {
  "use strict";

  var MACHINE = [24, 209, 255];
  var WARM = [255, 148, 51];
  var CORE = "255, 215, 135";
  var BODY = "14, 20, 28";
  /* 两个光点：蓝＝她/机器/数据，红暖＝用户/真实回应。颜色本身就是角色，不靠形状。 */
  var BLUE = [104, 190, 255];
  var RED_WARM = [230, 106, 134];
  var GOLD = [255, 215, 135];

  var GROUND_Y = 0.72;
  var SLOT_COUNT = 4;
  var MAX_RINGS = 9;
  var RING_CX = 0.52;
  var RING_CY = 0.57;
  var RING_BASE = 30;
  var RING_STEP = 36;
  var NARROW = 1100;
  /* 抽象标记全部落在右侧视觉带里：机器是起源，标记是这条世界长卷上“事实出现”的证据。 */
  var SERVER_RIGHT = 234;
  var SERVER_W = 58;
  var SERVER_H = 0.3;
  var MINT = [150, 234, 202];
  /* 视觉带中心：小视口固定让出 150px，高视口随高度外推；视觉带本身仍宽 240px。 */
  var BAND_MIN = 150;
  var BAND_SLOPE = 0.125;
  var BAND_PAD = 40;
  /* 02 轨道开始形成：一圈淡蓝弧 + 一枚主蓝点、一枚弱暖点；中心落点不锚在任何身体上。 */
  var RESP_Y = 0.39;
  var RESP_R = 0.075;
  var RESP_OUT = 0.105;
  var RESP_BLUE_X = 0.045;
  var RESP_BLUE_Y = 0.004;
  var RESP_WARM_X = 0.052;
  var RESP_WARM_Y = 0.012;
  /* 全屏开普勒大椭圆轨道（方案 2）：宽屏以整屏偏右为中心斜向展开，右侧露白慢行亮显，
   * 卡片后方自然压暗留光尾；窄屏仍退回顶部右侧缩略轨道，正文零压缩。 */
  var FULL_CX = 0.54;
  var FULL_CY = 0.53;
  var FULL_TILT = -0.12;
  var KEPLER_ECC = 0.085;
  var LINK_Y = 0.60;
  var ORBIT_PERIOD = 15000;
  /* 轨道尺度同时看宽与高：只按高度，1800 宽的大画布会显得局促；只按宽度，
     矮宽窗口又会把轨道撑出画外。以 1266×803 设计稿为 1，两端都设上下限。 */
  var REF_W = 1266;
  var REF_H = 803;
  var CANVAS_BLEED = 24;
  var BIG_VIEW = 1400;
  var ORBIT_AX_REF = 60;
  var ORBIT_AX_MIN = 34;
  var ORBIT_AX_MAX = 118;
  var ORBIT_AY_RATIO = 0.56;
  var ORBIT_DOT_REF = 9.6;
  var ORBIT_DOT_MIN = 3.2;
  var ORBIT_DOT_MAX = 15;
  var ORBIT_HALO_RATIO = 2.8;
  /* 窄屏缩略轨道：新闻条（--hdr 76 + --news 30）之下、首屏正文（面板上内边距 36px）
     之上的一条留白；右缘对齐世界虚线框（22px 内缩）。坐标都含背景层 -24px 外扩。 */
  var MINI_TOP = CANVAS_BLEED + 76 + 30 + 18;
  var MINI_RIGHT = CANVAS_BLEED + 22;
  var MINI_AX = 30;
  var MINI_AY = 9;
  var MINI_DOT = 3.2;
  var MINI_HALO = 7;
  /* 04 稳定金核：轨道收束成一点，固定半径、固定墨量，不再旋转或脉动。 */
  var CORE_Y = 0.52;
  var CORE_RING = 0.03;
  var CORE_DOT = 0.011;
  var CORE_GLOW = 0.05;
  /* 17 屏页面光点层：红蓝两点是每一屏背景的主体，不再只属于 03 段。
     五个大栏目各有自己的几何路径。 */
  var PAGE_KEYS = [
    "status", "sandbox", "logs", "chat", "history", "tasks", "memories",
    "persons", "reading", "settings", "persona", "qq", "qqadmin", "plugins", "guardrails", "approvals", "features",
  ];
  var TAU = Math.PI * 2;
  /* 抽象标记的盒子只有绘制时才知道绝对像素（高度按 H 换算），由每帧回写；
   * METRICS 冻结的只是顶层，这几个嵌套对象是活的单一来源。 */
  var LIVE = {
    band: { cx: 150, right: 150 },
    response: {
      cx: 1, cy: 1, r: 1, width: 1, out: 1, dot: 1, halo: 1,
      blueX: 1, blueY: 1, warmX: 2, warmY: 1, warmHalo: 1,
      x0: 1, y0: 1, x1: 2, y1: 2,
    },
    link: {
      x0: 1, y0: 1, x1: 2, y1: 2, blueX: 1, blueY: 1, redX: 2, redY: 2,
      radius: 1, halo: 1, ax: 1, ay: 1, width: 1,
    },
    mini: { cx: 1, cy: 1, ax: 1, ay: 1, dot: 1, halo: 1, x0: 1, y0: 1, x1: 2, y1: 2 },
    page: {
      cx: 1, cy: 1, ax: 1, ay: 1, blueX: 1, blueY: 1, warmX: 2, warmY: 1,
      dot: 1, halo: 1, width: 1, x0: 1, y0: 1, x1: 2, y1: 2,
      key: null, kind: null,
    },
    core: { cx: 1, cy: 1, r: 1, dot: 1, glow: 1, x0: 1, y0: 1, x1: 2, y1: 2 },
    server: { rightInset: SERVER_RIGHT, width: SERVER_W, height: 0 },
  };
  function bandRightOf(H) {
    return Math.max(BAND_MIN, BAND_SLOPE * H + BAND_PAD);
  }
  function bandCxOf(W, H) {
    return W - bandRightOf(H);
  }
  function clamp(value, lo, hi) {
    return value < lo ? lo : value > hi ? hi : value;
  }
  /* 宽屏尺度：宽高各占一半权重，以设计稿为 1；≥1400 视口再放大一档，
     让大界面里的轨道、光点、光晕与连接线都有明显变化。 */
  function viewScaleOf(rt) {
    var s = clamp(0.5 * (rt.H / REF_H) + 0.5 * (rt.W / REF_W), 0.62, 1.55);
    if (rt.viewW >= BIG_VIEW) s *= 1.12;
    return s;
  }
  /* 窄屏缩略尺度：只随画布宽度温和变化，保证 900 下光点仍不小于 3px。 */
  function miniScaleOf(rt) {
    return clamp(rt.W / 900, 0.8, 1.15);
  }
  /* 窄屏缩略构图：落在新闻条与首屏正文之间的顶部留白，右对齐世界虚线框。
     这是一份“同构缩略版”，不压缩正文，也不压到 pager。 */
  function miniGeom(rt) {
    var k = miniScaleOf(rt);
    var ax = MINI_AX * k;
    var ay = MINI_AY * k;
    var cx = rt.W - MINI_RIGHT - ax - MINI_HALO;
    var cy = Math.min(MINI_TOP, Math.max(48, rt.H - 60));
    return {
      cx: cx, cy: cy, ax: ax, ay: ay,
      dot: MINI_DOT, halo: MINI_HALO,
      x0: cx - ax - MINI_HALO, y0: cy - ay - MINI_HALO,
      x1: cx + ax + MINI_HALO, y1: cy + ay + MINI_HALO,
    };
  }
  function responseGeom(rt) {
    if (!rt.wide) {
      var mini = miniGeom(rt);
      var k = miniScaleOf(rt);
      return {
        cx: mini.cx, cy: mini.cy,
        r: 13 * k,
        width: 1,
        out: 18 * k,
        dot: 4 * k,
        halo: 8 * k,
        blueX: mini.cx - 9 * k, blueY: mini.cy + 1.5 * k,
        warmX: mini.cx + 10 * k, warmY: mini.cy - 2 * k, warmHalo: 6 * k,
        x0: mini.cx - mini.ax - mini.halo, y0: mini.cy - mini.ay - mini.halo,
        x1: mini.cx + mini.ax + mini.halo, y1: mini.cy + mini.ay + mini.halo,
      };
    }
    var cx = bandCxOf(rt.W, rt.H);
    var H = rt.H;
    var cy = H * RESP_Y;
    var s = viewScaleOf(rt);
    var boost = clamp(0.55 + 0.45 * s, 0.9, 1.3);
    var r = H * RESP_R * boost;
    var dot = clamp(ORBIT_DOT_REF * s, ORBIT_DOT_MIN, ORBIT_DOT_MAX);
    var halo = dot * ORBIT_HALO_RATIO;
    var blueX = cx - H * RESP_BLUE_X;
    var blueY = cy + H * RESP_BLUE_Y;
    var warmX = cx + H * RESP_WARM_X;
    var warmY = cy - H * RESP_WARM_Y;
    var warmHalo = halo * 0.72;
    /* 外弧是描边：墨迹最外沿是中心线半径 + 半个线宽（1800 时约 1px），
     * 半线宽必须进包络，否则最右/最上的那一条会被探针漏掉。 */
    var width = clamp(1.2 * s, 1, 2);
    var reach = r + width / 2;
    /* 盒子是绘制几何的包络：外弧按 boost 后的半径，两枚光点各自带上光晕；
     * 探针与净距都只读这里，所以不能再用与 boost 无关的常数兜底。 */
    return {
      cx: cx, cy: cy,
      r: r,
      width: width,
      out: H * RESP_OUT * boost,
      dot: dot,
      halo: halo,
      blueX: blueX, blueY: blueY, warmX: warmX, warmY: warmY, warmHalo: warmHalo,
      x0: Math.min(cx - reach, blueX - halo, warmX - warmHalo),
      y0: Math.min(cy - reach, blueY - halo, warmY - warmHalo),
      x1: Math.max(cx + reach, blueX + halo, warmX + warmHalo),
      y1: Math.max(cy + reach, blueY + halo, warmY + warmHalo),
    };
  }
  /* 页面光点层只认合法页键：未知页键（含缺省）不画页专属构图，
     生产里 story.js 永远带一个合法 page，测试替身可以显式传入。 */
  function pageKeyOf(rt) {
    var page = rt.state && rt.state.page;
    return PAGE_KEYS.indexOf(page) >= 0 ? page : null;
  }
  function keplerPhase(u) {
    /* 平滑单调的开普勒相位：cos(2πu)>0（右侧露白区）放慢停留，左侧卡片后方轻快掠过。 */
    return fracOf(u - KEPLER_ECC * Math.sin(TAU * u));
  }
  function projectOrbit(cx, cy, ax, ay, tilt, nx, ny) {
    var lx = nx * ax;
    var ly = ny * ay;
    var ct = Math.cos(tilt);
    var st = Math.sin(tilt);
    return {
      x: cx + lx * ct - ly * st,
      y: cy + lx * st + ly * ct,
    };
  }
  function exposureOf(rt, x) {
    /* 露白可见度：节点在右侧露白满亮（1.0），掠过半透明深色卡片后方保持 0.62 清晰穿透可见。 */
    if (!rt.wide) return 1;
    var bandLeft = rt.W - bandRightOf(rt.H) - 110;
    var fadeSpan = Math.max(160, rt.W * 0.22);
    var t = clamp01((x - (bandLeft - fadeSpan)) / fadeSpan);
    var smooth = t * t * (3 - 2 * t);
    return 0.62 + 0.38 * smooth;
  }
  function pagePhase(rt, motion) {
    /* 减少动态（snap 帧，dt=0）停在该页自己的固定构型：静帧逐笔一致，16 页却各不相同。 */
    if (!(rt.dt > 0)) return motion.still;
    var raw = fracOf((rt.now || 0) / motion.period);
    return rt.wide ? keplerPhase(raw) : raw;
  }
  /* 页面光点几何：宽屏沿全屏斜向开普勒大椭圆展开，窄屏落在顶部右侧缩略盒；
     两点位置来自该页的运动函数，包络由 METRICS 统一回写。 */
  function pageGeom(rt) {
    var page = pageKeyOf(rt);
    var motion = page ? PAGE_MOTION[page] : null;
    var u = motion ? pagePhase(rt, motion) : 0;
    var p = motion ? motion.at(u) : { bx: 0, by: 0, wx: 0, wy: 0 };
    var kind = motion ? motion.kind : null;
    var transition = rt.pageTransition;
    var from = transition && PAGE_MOTION[transition.from];
    if (rt.dt > 0 && transition && transition.active && from && transition.from !== page
        && (!transition.to || transition.to === page)) {
      var previous = from.at(pagePhase(rt, from));
      var k = easeOf(transition.progress);
      p = {
        bx: previous.bx + (p.bx - previous.bx) * k,
        by: previous.by + (p.by - previous.by) * k,
        wx: previous.wx + (p.wx - previous.wx) * k,
        wy: previous.wy + (p.wy - previous.wy) * k,
      };
    }
    if (!rt.wide) {
      var mini = miniGeom(rt);
      return {
        cx: mini.cx, cy: mini.cy, ax: mini.ax, ay: mini.ay, tilt: 0, phase: u,
        key: page, kind: kind, motion: motion,
        blue: { x: mini.cx + p.bx * mini.ax, y: mini.cy + p.by * mini.ay },
        warm: { x: mini.cx + p.wx * mini.ax, y: mini.cy + p.wy * mini.ay },
        dot: mini.dot,
        halo: mini.halo,
        width: 1,
        x0: mini.x0, y0: mini.y0, x1: mini.x1, y1: mini.y1,
      };
    }
    var s = viewScaleOf(rt);
    var dot = clamp(ORBIT_DOT_REF * s, ORBIT_DOT_MIN, ORBIT_DOT_MAX);
    var halo = dot * ORBIT_HALO_RATIO;
    var cx = rt.W * FULL_CX;
    var cy = rt.H * FULL_CY;
    var tilt = FULL_TILT;
    var maxAx = Math.max(160, Math.min(cx - halo - 18, rt.W - cx - halo - 18));
    var maxAy = Math.max(110, Math.min(cy - halo - 126, rt.H - cy - halo - 74));
    var ax = clamp(rt.W * 0.38, 220, Math.min(640, maxAx));
    var ay = clamp(rt.H * 0.29, 120, Math.min(290, maxAy));
    var ct = Math.cos(tilt);
    var st = Math.sin(tilt);
    var rx = Math.hypot(ax * ct, ay * st);
    var ry = Math.hypot(ax * st, ay * ct);
    /* 二次约束旋转后的包络严格落在画布安全区内 */
    if (cx - rx - halo < 12 || cx + rx + halo > rt.W - 12) {
      var shrinkX = (Math.min(cx - 12, rt.W - cx - 12) - halo) / Math.max(1, rx);
      ax *= clamp(shrinkX, 0.5, 1);
      rx = Math.hypot(ax * ct, ay * st);
    }
    if (cy - ry - halo < 118 || cy + ry + halo > rt.H - 68) {
      var shrinkY = (Math.min(cy - 118, rt.H - cy - 68) - halo) / Math.max(1, ry);
      ay *= clamp(shrinkY, 0.5, 1);
      ry = Math.hypot(ax * st, ay * ct);
    }
    var blue = projectOrbit(cx, cy, ax, ay, tilt, p.bx, p.by);
    var warm = projectOrbit(cx, cy, ax, ay, tilt, p.wx, p.wy);
    return {
      cx: cx, cy: cy, ax: ax, ay: ay, tilt: tilt, phase: u,
      key: page, kind: kind, motion: motion,
      blue: blue,
      warm: warm,
      dot: dot,
      halo: halo,
      width: clamp(1.25 * s, 1.2, 2),
      x0: Math.max(0, cx - rx - halo),
      y0: Math.max(0, cy - ry - halo),
      x1: Math.min(rt.W, cx + rx + halo),
      y1: Math.min(rt.H, cy + ry + halo),
    };
  }
  function coreGeom(rt) {
    if (!rt.wide) {
      var mini = miniGeom(rt);
      var k = miniScaleOf(rt);
      return {
        cx: mini.cx, cy: mini.cy,
        r: 8 * k,
        dot: 3.4 * k,
        glow: 11 * k,
        x0: mini.cx - mini.ax - mini.halo, y0: mini.cy - mini.ay - mini.halo,
        x1: mini.cx + mini.ax + mini.halo, y1: mini.cy + mini.ay + mini.halo,
      };
    }
    var H = rt.H;
    var cx = bandCxOf(rt.W, H);
    var cy = H * CORE_Y;
    var s = viewScaleOf(rt);
    var boost = clamp(0.55 + 0.45 * s, 0.9, 1.32);
    var glow = H * CORE_GLOW * boost;
    return {
      cx: cx, cy: cy,
      r: H * CORE_RING * boost,
      dot: H * CORE_DOT * boost,
      glow: glow,
      x0: cx - glow, y0: cy - glow, x1: cx + glow, y1: cy + glow,
    };
  }

  /* ---------------- 16 屏页面光点运动 ----------------
   * 每个页键都有一条几何路径，
   * 坐标是相对锚点的归一化值（bx/by 蓝点、wx/wy 暖点），
   * 乘上轨道的 ax/ay 才是像素：宽屏与窄屏因此共用同一套运动，只是尺度不同。
   * 大栏目四种动作类型：遥测脉冲 / 双向交流 / 关系运动 / 配置动作。
   */
  function fracOf(v) {
    return v - Math.floor(v);
  }
  /* 交替脉冲：0→1→0，两个半周期各推一次。 */
  function pulseOf(u) {
    return Math.max(0, Math.sin(TAU * u));
  }
  /* 三角波：0→1→0，用来做往复但不交错的运动。 */
  function triangleOf(u) {
    return 1 - Math.abs(2 * fracOf(u) - 1);
  }
  function easeOf(v) {
    var x = clamp01(v);
    return x * x * (3 - 2 * x);
  }

  var PAGE_MOTION = {
    /* 01 遥测脉冲：两点在各自那行上对扫（交错推进再交错退回），纵向恒定，
       像一条来回扫的读数；两行分开，扫到同一侧也不会叠在一起。 */
    status: {
      kind: "pulse", period: 4200, still: 0.06,
      at: function (u) {
        var up = 0.5 + 0.5 * Math.sin(TAU * u);
        return { bx: -0.62 + 1.24 * up, by: -0.36, wx: 0.62 - 1.24 * up, wy: 0.36 };
      },
    },
    /* 沙盒沿用框形几何：两点在有界框边相对巡行，不表示真实执行状态。 */
    sandbox: {
      kind: "patrol", period: 8000, still: 0.11,
      at: function (u) {
        var leg = fracOf(u) * 4;
        var x, y;
        if (leg < 1) { x = -0.72 + 1.44 * leg; y = -0.62; }
        else if (leg < 2) { x = 0.72; y = -0.62 + 1.24 * (leg - 1); }
        else if (leg < 3) { x = 0.72 - 1.44 * (leg - 2); y = 0.62; }
        else { x = -0.72; y = 0.62 - 1.24 * (leg - 3); }
        return { bx: x, by: y, wx: -x, wy: -y };
      },
    },
    /* 会话组：双向交流——两点在同一条轴上交换位置。 */
    chat: {
      kind: "pingpong", period: 6000, still: 0.34,
      at: function (u) {
        var k = triangleOf(u);
        return { bx: -0.8 + 1.6 * k, by: -0.16, wx: 0.8 - 1.6 * k, wy: 0.16 };
      },
    },
    history: {
      kind: "dock", period: 7000, still: 0.72,
      at: function (u) {
        /* 归档：两点一起行进到右侧停靠位，停住不动直到本轮结束。 */
        var k = u < 0.58 ? easeOf(u / 0.58) : 1;
        var x = -0.84 + 1.52 * k;
        return { bx: x, by: -0.3, wx: x, wy: 0.3 };
      },
    },
    tasks: {
      kind: "waypoints", period: 6400, still: 0.42,
      at: function (u) {
        /* waypoint：四个离散航点，暖点跟在蓝点上一站。 */
        var stations = [-0.86, -0.29, 0.29, 0.86];
        var i = Math.min(3, Math.floor(u * 4));
        return { bx: stations[i], by: -0.36, wx: stations[(i + 3) % 4], wy: 0.36 };
      },
    },
    logs: {
      kind: "flow", period: 5200, still: 0.3,
      at: function (u) {
        /* 日志纵向短流：两点各自沿一条竖线向下走，走到头折回。 */
        var down = fracOf(u);
        var up = fracOf(u + 0.4);
        return { bx: -0.34, by: -0.82 + 1.64 * down, wx: 0.34, wy: -0.82 + 1.64 * up };
      },
    },
    /* 记忆组：关系运动。 */
    memories: {
      kind: "orbit", period: ORBIT_PERIOD, still: 0.13,
      at: function (u) {
        var a = TAU * u;
        return { bx: Math.cos(a), by: Math.sin(a), wx: -Math.cos(a), wy: -Math.sin(a) };
      },
    },
    persons: {
      kind: "approach", period: 9600, still: 0.22,
      at: function (u) {
        /* 靠近 → 保持 → 退开 → 保持距离 → 再靠近 → 回到起点。 */
        var d;
        if (u < 0.28) d = easeOf(u / 0.28);
        else if (u < 0.42) d = 1;
        else if (u < 0.6) d = 1 - 0.45 * easeOf((u - 0.42) / 0.18);
        else if (u < 0.72) d = 0.55;
        else if (u < 0.9) d = 0.55 + 0.45 * easeOf((u - 0.72) / 0.18);
        else d = 1 - easeOf((u - 0.9) / 0.1);
        return { bx: 0.2 + 0.7 * d, by: -0.12 - 0.5 * d, wx: -(0.2 + 0.7 * d), wy: 0.12 + 0.5 * d };
      },
    },
    /* 阅读：两点沿错开的波线前行，表示阅读与回应。 */
    reading: {
      kind: "reading", period: 11000, still: 0.2,
      at: function (u) {
        var a = TAU * u;
        return { bx: 0.8 * Math.sin(a), by: -0.35 + 0.2 * Math.cos(a),
          wx: -0.8 * Math.sin(a), wy: 0.35 - 0.2 * Math.cos(a) };
      },
    },
    persona: {
      kind: "lock", period: 10000, still: 0.75,
      at: function (u) {
        /* 三段步进调到目标姿态，之后锁定不再动。 */
        var k = u < 0.48 ? Math.min(1, (Math.floor(u / 0.16) + 1) / 3) : 1;
        return { bx: -0.55 + 1.15 * k, by: 0.45 - 0.8 * k, wx: 0.55 - 1.15 * k, wy: -0.45 + 0.8 * k };
      },
    },
    /* 配置组：定位动作。 */
    settings: {
      kind: "detent", period: 6800, still: 0.5,
      at: function (u) {
        /* 五个定位档：两点各占相邻一档，一格一格往前挪，不是平滑滑动。 */
        var detents = [-0.84, -0.42, 0, 0.42, 0.84];
        var i = Math.min(4, Math.floor(u * 5));
        return { bx: detents[i], by: -0.18, wx: detents[(i + 4) % 5], wy: 0.34 };
      },
    },
    qq: {
      kind: "handshake", period: 7600, still: 0.2,
      at: function (u) {
        /* 握手：两点斜向靠近到最近，再各自退回原处。 */
        var k = triangleOf(u);
        return { bx: -0.82 + 0.58 * k, by: 0.34 - 0.5 * k, wx: 0.82 - 0.58 * k, wy: -0.34 + 0.5 * k };
      },
    },
    qqadmin: {
      kind: "sync", period: 7000, still: 0.45,
      at: function (u) {
        /* 双通道同步：两条平行轨道同相同向平移。 */
        var x = -0.78 + 1.56 * triangleOf(u);
        return { bx: x, by: -0.52, wx: x, wy: 0.52 };
      },
    },
    plugins: {
      kind: "plug", period: 8200, still: 0.66,
      at: function (u) {
        /* 插件：蓝点占住插槽，暖点接入、停留，再被释放。 */
        var k;
        if (u < 0.3) k = easeOf(u / 0.3);
        else if (u < 0.55) k = 1;
        else k = 1 - easeOf((u - 0.55) / 0.45);
        /* 蓝点占住插槽；暖点接进来时插槽自己让开一点，接入结束后再回到原位。 */
        return {
          bx: 0.62 - 0.14 * k, by: -0.18 + 0.18 * k,
          wx: -0.8 + 1.42 * k, wy: 0.5 - 0.68 * k,
        };
      },
    },
    guardrails: {
      kind: "shield", period: 9200, still: 0.62,
      at: function (u) {
        /* 沿用配置门形运动，以横向展开、偏置轨道区分页身份；不代表真实门禁状态。 */
        var open = 0.5 - 0.5 * Math.cos(TAU * u);
        var sep = 0.28 + 0.6 * open;
        return { bx: -sep, by: -0.7, wx: sep, wy: 0.18 };
      },
    },
    approvals: {
      kind: "gate", period: 5600, still: 0.32,
      at: function (u) {
        /* 门形：两点上下对称分合，闭合与全开各停一下。不表示任何真实审批状态。 */
        var open = 0.5 - 0.5 * Math.cos(TAU * u);
        var sep = 0.16 + 0.84 * open;
        return { bx: -0.16, by: -sep, wx: 0.16, wy: sep };
      },
    },
    features: {
      kind: "hub", period: 8400, still: 0.4,
      at: function (u) {
        /* 枢纽：一点稳居中轴，另一点沿缓弧外扩回落，映射扩展接入与回收。 */
        var a = TAU * u;
        return { bx: -0.18 + 0.14 * Math.cos(a), by: 0.08 * Math.sin(a), wx: 0.42 * Math.cos(a), wy: 0.62 * Math.sin(a) };
      },
    },
  };
  var PAGE_GROUPS = {
    telemetry: ["status", "sandbox", "logs"],
    exchange: ["chat", "history", "tasks"],
    relation: ["memories", "persons", "reading"],
    config: ["settings", "persona", "qq", "qqadmin", "plugins", "guardrails", "approvals"],
    features: ["features"],
  };
  var PAGE_PERIODS = (function () {
    var out = {};
    for (var i = 0; i < PAGE_KEYS.length; i++) out[PAGE_KEYS[i]] = PAGE_MOTION[PAGE_KEYS[i]].period;
    return out;
  })();
  var PAGE_KINDS = (function () {
    var out = {};
    for (var i = 0; i < PAGE_KEYS.length; i++) out[PAGE_KEYS[i]] = PAGE_MOTION[PAGE_KEYS[i]].kind;
    return out;
  })();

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

  /* 一枚克制的光点：很淡的小光晕 + 实心点。 */
  function drawGlowDot(ctx, x, y, r, col, alpha, halo) {
    var glow = ctx.createRadialGradient(x, y, 0, x, y, halo);
    glow.addColorStop(0, rgba(col, 0.26 * alpha));
    glow.addColorStop(0.55, rgba(col, 0.09 * alpha));
    glow.addColorStop(1, rgba(col, 0));
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(x, y, halo, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = rgba(col, alpha);
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fill();
  }

  /* 机器/她（方向 A）：精密十字准星 + 缺口仪环 + 针尖冷青核心（所有笔墨严格留在 halo 包络内）。 */
  function drawMachineNode(ctx, x, y, r, col, alpha, halo, angle) {
    var a = angle || 0;
    var ringR = Math.min(halo * 0.62, Math.max(r * 1.25, r + 3));
    var tickIn = Math.min(halo * 0.72, ringR + 1.5);
    var tickOut = Math.min(halo * 0.94, ringR + Math.max(3.5, r * 0.65));
    var glow = ctx.createRadialGradient(x, y, 0, x, y, halo);
    glow.addColorStop(0, rgba(col, 0.24 * alpha));
    glow.addColorStop(0.55, rgba(col, 0.08 * alpha));
    glow.addColorStop(1, rgba(col, 0));
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(x, y, halo, 0, Math.PI * 2);
    ctx.fill();

    ctx.save();
    ctx.translate(x, y);
    /* 双段缺口精密仪环 */
    ctx.strokeStyle = rgba(col, 0.68 * alpha);
    ctx.lineWidth = r >= 6 ? 1.2 : 1;
    ctx.beginPath();
    ctx.arc(0, 0, ringR, a + 0.22, a + Math.PI - 0.22);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(0, 0, ringR, a + Math.PI + 0.22, a + TAU - 0.22);
    ctx.stroke();
    /* 四向正交游标刻度（宽屏尺度下绘制，窄屏极小点不挤糊） */
    if (r >= 4.2) {
      ctx.strokeStyle = rgba(col, 0.48 * alpha);
      ctx.lineWidth = 1;
      for (var k = 0; k < 4; k++) {
        var ang = k * (Math.PI / 2);
        ctx.beginPath();
        ctx.moveTo(Math.cos(ang) * tickIn, Math.sin(ang) * tickIn);
        ctx.lineTo(Math.cos(ang) * tickOut, Math.sin(ang) * tickOut);
        ctx.stroke();
      }
    }
    /* 针尖精密核心（菱形 + 圆心） */
    ctx.fillStyle = rgba(col, alpha);
    ctx.beginPath();
    ctx.arc(0, 0, Math.max(2, r * 0.52), 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  /* 人（方向 A）：温润暖琥珀双层切线弧 + 有机光核（非刚性几何，与机器准星形成质地对照）。 */
  function drawHumanNode(ctx, x, y, r, col, alpha, halo, angle) {
    var a = angle || 0;
    var arc1 = Math.min(halo * 0.58, Math.max(r * 1.18, r + 2.5));
    var arc2 = Math.min(halo * 0.86, Math.max(r * 1.65, r + 6));
    var glow = ctx.createRadialGradient(x, y, 0, x, y, halo);
    glow.addColorStop(0, rgba(col, 0.30 * alpha));
    glow.addColorStop(0.5, rgba(col, 0.11 * alpha));
    glow.addColorStop(1, rgba(col, 0));
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(x, y, halo, 0, Math.PI * 2);
    ctx.fill();

    ctx.save();
    ctx.translate(x, y);
    /* 非对称柔弧：呼应手写感/有机温度 */
    ctx.lineCap = "round";
    ctx.strokeStyle = rgba(col, 0.62 * alpha);
    ctx.lineWidth = r >= 6 ? 1.4 : 1;
    ctx.beginPath();
    ctx.arc(0, 0, arc1, a - 1.1, a + 1.35);
    ctx.stroke();
    if (r >= 4.2) {
      ctx.strokeStyle = rgba(mix(col, GOLD, 0.35), 0.38 * alpha);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(0, 0, arc2, a + 1.75, a + 3.85);
      ctx.stroke();
    }
    ctx.fillStyle = rgba(mix(col, GOLD, 0.2), alpha);
    ctx.beginPath();
    ctx.arc(0, 0, Math.max(2.2, r * 0.62), 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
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
  function drawMid(ctx, W, H, horizon, world, state, companion, warm, now, dt) {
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
    ctx.strokeStyle = rgba(line, 0.28);
    ctx.lineWidth = 1.2;
    ctx.stroke();

    /* 时间观测标尺（方向 A）：沿 0.72H 地平线用像素对齐短刻线刻出主/次游标暗刻度 */
    ctx.fillStyle = rgba(line, 0.14);
    for (var tx = -W; tx <= span + W; tx += 24) {
      var major = Math.round(tx / 24) % 5 === 0;
      ctx.fillRect(tx, horizon + 1, 1, major ? 6 : 3);
    }

    ctx.beginPath();
    ctx.moveTo(-W, horizon + 9.5);
    ctx.lineTo(span + W, horizon + 9.5);
    ctx.strokeStyle = rgba(line, 0.07);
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

      /* 陪伴成立后，在机器数据路径旁浮出一条暖琥珀并行轨迹（activeDays 越多靠得越近） */
      if (companion) {
        var daysCloseness = clamp01(((Number(state.activeDays) || 2) - 1) / 6);
        var sep = H * (0.022 - 0.011 * daysCloseness);
        ctx.beginPath();
        for (var qx = -W; qx <= span + W; qx += 14) {
          var qu = qx / Math.max(1, W);
          var qy = pathY(W, qx) * H + sep * Math.cos(qu * 2.2 - 0.5);
          if (qx === -W) ctx.moveTo(qx, qy);
          else ctx.lineTo(qx, qy);
        }
        ctx.strokeStyle = rgba(RED_WARM, 0.16 + 0.08 * daysCloseness);
        ctx.lineWidth = 1;
        ctx.stroke();
      }

      var phase = dt === 0 ? 0.25 : ((now * 0.00004) % 1);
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
      ctx.fillStyle = rgba(line, slot === 0 ? 0.24 : 0.14);
      ctx.fillRect(base, horizon + 9, 1, 15);
      /* 刻度是陪伴事实的产物：活跃日期不足 2 天时第 3/4 段只有站点，没有日期刻度。 */
      if (slot >= 2 && companion) {
        var spanStart = base - W * 0.12;
        var spanEnd = spanStart + Math.max(1, days - 1) * 18 + 2;
        ctx.fillStyle = rgba(WARM, 0.22);
        ctx.fillRect(spanStart, horizon - 1, spanEnd - spanStart, 2);
        for (var d = 0; d < days; d++) {
          ctx.fillStyle = rgba(mix(MACHINE, WARM, 0.2 + 0.14 * d), 0.28);
          ctx.fillRect(spanStart + d * 18, horizon + 9, 2, 10 + d);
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
    else if (slot === 1) drawResponseSlot(ctx, rt);
    else if (slot === 2) drawCompanionSlot(ctx, rt);
    else drawCoreSlot(ctx, rt);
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

    /* 切角精密仪架（呼应工业暗黑 --cut 切角几何） */
    var cut = Math.min(10, w * 0.22);
    ctx.fillStyle = "rgba(" + BODY + ", " + 0.88 * dim + ")";
    ctx.beginPath();
    ctx.moveTo(left, top);
    ctx.lineTo(left + w - cut, top);
    ctx.lineTo(left + w, top + cut);
    ctx.lineTo(left + w, ground);
    ctx.lineTo(left + cut, ground);
    ctx.lineTo(left, ground - cut);
    ctx.closePath();
    ctx.fill();
    ctx.strokeStyle = rgba(rt.line, 0.54 * dim);
    ctx.lineWidth = 1.2;
    ctx.stroke();

    /* 右侧精密游标刻度槽 */
    ctx.strokeStyle = rgba(rt.line, 0.24 * dim * lit);
    ctx.lineWidth = 1;
    for (var tk = 0; tk < 7; tk++) {
      var ty = top + h * (0.14 + tk * 0.105);
      var tl = tk % 2 === 0 ? 5 : 3;
      ctx.beginPath();
      ctx.moveTo(left + w - 2, ty);
      ctx.lineTo(left + w - 2 - tl, ty);
      ctx.stroke();
    }

    var inner = ctx.createLinearGradient(left, top, left + w, ground);
    inner.addColorStop(0, rgba(rt.line, 0.26 * dim * lit));
    inner.addColorStop(1, rgba(rt.line, 0.05 * dim * lit));
    ctx.fillStyle = inner;
    ctx.fillRect(left + w * 0.12, top + h * 0.12, w * 0.68, h * 0.42);

    for (var r = 0; r < 3; r++) {
      var ry = top + h * (0.15 + r * 0.13);
      ctx.fillStyle = rgba(rt.line, 0.22 * dim * lit);
      ctx.fillRect(left + w * 0.18, ry, w * 0.44, 2);
      /* 随关系升温，底部状态灯由冷青渐透暖琥珀 */
      var lampCol = r === 2 && rt.warm > 0.12 ? mix(MACHINE, WARM, 0.35 + rt.warm * 0.5) : mix(MACHINE, WARM, 0.18);
      ctx.fillStyle = rgba(lampCol, (0.45 * lit + 0.12) * dim);
      ctx.fillRect(left + w * 0.68, ry - 0.5, 3, 3);
    }

    for (var p = 0; p < 4; p++) {
      ctx.fillStyle = rgba(rt.line, 0.24 * dim * lit);
      ctx.fillRect(left + w * 0.18 + p * w * 0.12, ground - h * 0.12, w * 0.06, h * 0.05);
    }

    ctx.strokeStyle = rgba(rt.line, 0.1 * dim);
    ctx.lineWidth = 1;
    for (var v = 1; v < 4; v++) {
      ctx.beginPath();
      ctx.moveTo(left + w * v * 0.2, top + 6);
      ctx.lineTo(left + w * v * 0.2, ground - 6);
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

  /* 02 轨道开始形成：机器的数据在右侧视觉带中央汇聚成一片柔和的数据空间，
   * 人事实成立后浮出一圈淡蓝轨道弧、一枚主蓝点与一枚弱暖点。这里没有任何人形：
   * 回应只以光点与刚刚开始的轨道出现，画布上不存在手、头或躯干。 */
  function drawResponseSlot(ctx, rt) {
    var H = rt.H;
    var ready = Boolean(rt.state.machineReady);
    var g = responseGeom(rt);
    drawServer(ctx, rt, 0.62, 0.45);
    if (!ready) return;
    if (!rt.wide) {
      drawMiniResponse(ctx, rt, g);
      return;
    }
    var srcX = rt.W - SERVER_RIGHT - SERVER_W - 4;

    if (rt.human) {
      /* 柔和的数据空间：一整片很淡的横向空间，让 02 在世界尺度上就和机器段不同，
         而不是只在视觉带里多两笔。它是回应事实的一部分，无人时整片不出现。 */
      var space = ctx.createLinearGradient(rt.W * 0.3, 0, rt.W - SERVER_RIGHT, 0);
      space.addColorStop(0, rgba(MINT, 0));
      space.addColorStop(0.45, rgba(MINT, 0.12));
      space.addColorStop(1, rgba(MINT, 0.06));
      ctx.fillStyle = space;
      ctx.fillRect(rt.W * 0.3, H * 0.16, rt.W * 0.7 - SERVER_RIGHT, H * 0.52);

      /* 视觉带中央再叠一层薄荷色径向光，落点同样固定。 */
      var veil = ctx.createRadialGradient(g.cx, g.cy, 0, g.cx, g.cy, g.out * 1.7);
      veil.addColorStop(0, rgba(MINT, 0.14));
      veil.addColorStop(0.55, rgba(MINT, 0.07));
      veil.addColorStop(1, rgba(MINT, 0));
      ctx.fillStyle = veil;
      ctx.fillRect(g.cx - g.out * 1.7, g.cy - g.out * 1.7, g.out * 3.4, g.out * 3.4);
    }

    /* 四条汇聚弧：机器的数据向右收进视觉带中央，跨度远小于半幅画面。 */
    for (var i = 0; i < 4; i++) {
      ctx.beginPath();
      ctx.moveTo(srcX, rt.H * (0.30 + i * 0.035));
      ctx.bezierCurveTo(
        srcX - H * 0.06, H * (0.46 + i * 0.04),
        g.cx + H * 0.16, g.cy - H * (0.12 - i * 0.03),
        g.cx, g.cy - H * 0.03 + i * H * 0.02
      );
      ctx.strokeStyle = rgba(rt.line, 0.14 + i * 0.02);
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    if (rt.human) {
      /* 轨道开始形成：带游标刻度的淡蓝弧；机器准星为主，外部暖弧刚刚亮起。 */
      ctx.beginPath();
      ctx.arc(g.cx, g.cy, g.r, -Math.PI * 0.62, Math.PI * 0.68);
      ctx.strokeStyle = rgba(mix(BLUE, MINT, 0.3), 0.36);
      ctx.lineWidth = g.width;
      ctx.stroke();
      for (var rtTick = -2; rtTick <= 2; rtTick++) {
        var rAng = rtTick * 0.42;
        ctx.beginPath();
        ctx.moveTo(g.cx + Math.cos(rAng) * (g.r - 3), g.cy + Math.sin(rAng) * (g.r - 3));
        ctx.lineTo(g.cx + Math.cos(rAng) * (g.r + 3), g.cy + Math.sin(rAng) * (g.r + 3));
        ctx.strokeStyle = rgba(mix(BLUE, MINT, 0.3), 0.28);
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      /* 试探性的虚线引桥：尚未进入稳定陪伴，仅建立初次回应连结 */
      ctx.beginPath();
      ctx.moveTo(g.blueX, g.blueY);
      ctx.quadraticCurveTo(g.cx, g.cy - g.r * 0.32, g.warmX, g.warmY);
      ctx.strokeStyle = rgba(mix(BLUE, RED_WARM, 0.45), 0.24);
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 5]);
      ctx.stroke();
      ctx.setLineDash([]);

      drawMachineNode(ctx, g.blueX, g.blueY, g.dot, BLUE, 0.92, g.halo, 0.3);
      drawHumanNode(ctx, g.warmX, g.warmY, g.dot * 0.66, RED_WARM, 0.62, g.warmHalo, -0.4);
    } else {
      /* 还没有回应事实：只剩一圈尚未聚拢的点云，径小、墨淡。 */
      for (var d = 0; d < 9; d++) {
        var ang = (d / 9) * Math.PI * 2 + 0.4;
        ctx.fillStyle = rgba(rt.line, 0.3);
        ctx.beginPath();
        ctx.arc(g.cx + Math.cos(ang) * H * 0.05, g.cy + Math.sin(ang) * H * 0.05, 1.4, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }

  /* 窄屏 02：同一套蓝主暖弱的回应，缩成顶部右侧留白里的一条小弧与两点。
     正文不动，也不再有横跨画面的数据空间与汇聚弧。 */
  function drawMiniResponse(ctx, rt, g) {
    if (rt.human) {
      /* 缩略回应只剩这张外弧：顶部的红蓝两点由页面光点层统一画（每一屏都有，
         900 也不挤成两对点）。弧和页面光点共用同一个缩略锚点，不是另一套位置。 */
      ctx.beginPath();
      ctx.arc(g.cx, g.cy, g.r, -Math.PI * 0.62, Math.PI * 0.68);
      ctx.strokeStyle = rgba(mix(BLUE, MINT, 0.3), 0.34);
      ctx.lineWidth = g.width;
      ctx.stroke();
      return;
    }
    /* 还没有回应事实：缩略图里只是一小圈尚未聚拢的点。 */
    for (var d = 0; d < 7; d++) {
      var ang = (d / 7) * Math.PI * 2 + 0.4;
      ctx.fillStyle = rgba(rt.line, 0.3);
      ctx.beginPath();
      ctx.arc(g.cx + Math.cos(ang) * g.r * 0.7, g.cy + Math.sin(ang) * g.r * 0.7 * 0.7, 1.1, 0, Math.PI * 2);
      ctx.fill();
    }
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

    var corrections = Math.max(0, Math.min(n, Number(rt.state.correctionCount) || 0));
    var prefs = Math.max(0, Math.min(n, Number(rt.state.preferenceCount) || 0));
    for (var k = 0; k < n; k++) {
      var born = Number(births[k]) || 0;
      /* 减少动态（snap 帧，dt=0）时年轮直接是完成态，不播 900ms 生长。 */
      var t = born > 0 && rt.dt > 0 ? clamp01((rt.now - born) / 900) : 1;
      var grow = Math.sin(t * Math.PI / 2);
      var r = (RING_BASE + k * RING_STEP) * grow;
      if (r < 6) continue;
      var ringCol = mix(MACHINE, WARM, 0.1 + 0.08 * k);
      var hasCorrection = k < corrections;
      var notchAng = -0.35 + k * 0.62;
      /* 带“修正折口”的非完美星盘年轮：被纠正过的圈留出校准缺口与双切线标 */
      ctx.strokeStyle = rgba(ringCol, (0.4 + 0.03 * k) * fade);
      ctx.lineWidth = k === n - 1 ? 1.9 : 1.2;
      if (hasCorrection && t > 0.7) {
        ctx.beginPath();
        ctx.arc(cx, cy, r, -Math.PI * 0.86, notchAng - 0.07);
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(cx, cy, r, notchAng + 0.07, Math.PI * 0.8);
        ctx.stroke();
        /* 修正校准刻痕：径向短标，寓意“校准过、重新长出自己的轮廓” */
        ctx.strokeStyle = rgba(mix(WARM, GOLD, 0.4), 0.52 * fade);
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(notchAng) * (r - 5), cy + Math.sin(notchAng) * (r - 5));
        ctx.lineTo(cx + Math.cos(notchAng) * (r + 5), cy + Math.sin(notchAng) * (r + 5));
        ctx.stroke();
      } else {
        ctx.beginPath();
        ctx.arc(cx, cy, r, -Math.PI * 0.86, Math.PI * 0.8);
        ctx.stroke();
      }
      /* 精密星盘角度微刻度 */
      for (var tk = 0; tk < 4; tk++) {
        var ta = -Math.PI * 0.65 + tk * 0.92 + k * 0.18;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(ta) * (r - 2.5), cy + Math.sin(ta) * (r - 2.5));
        ctx.lineTo(cx + Math.cos(ta) * (r + 2.5), cy + Math.sin(ta) * (r + 2.5));
        ctx.strokeStyle = rgba(ringCol, 0.24 * fade);
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      /* 起点标点；已形成偏好认识时加亮暖金星标菱形 */
      var sx = cx + Math.cos(-Math.PI * 0.86) * r;
      var sy = cy + Math.sin(-Math.PI * 0.86) * r;
      ctx.fillStyle = rgba(k < prefs ? GOLD : rt.line, (k < prefs ? 0.65 : 0.42) * fade);
      ctx.beginPath();
      if (k < prefs) {
        ctx.moveTo(sx, sy - 3);
        ctx.lineTo(sx + 3, sy);
        ctx.lineTo(sx, sy + 3);
        ctx.lineTo(sx - 3, sy);
        ctx.closePath();
      } else {
        ctx.arc(sx, sy, 1.7, 0, Math.PI * 2);
      }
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

  /* 页面光点层：每一屏背景的主体都是一对红蓝点，按页键走自己的路径。
   * 事实门禁：机器未就绪或还没有人 → 一个点都不画；陪伴事实成立 → 补上椭圆轨道与
   * 两点之间的细线。level 6 也不改变这一层：金核是额外叠加的，两点照旧各走各的。
   * dt=0（减少动态）时停在每页自己的固定构型，静帧逐笔一致。 */
  function drawPagePoints(ctx, rt) {
    var g = pageGeom(rt);
    if (!g.key) return;
    if (!rt.state.machineReady || !rt.human) return;
    /* level 6 也不例外：04 中央的金核是**额外**叠加的一枚稳定标记，不是红蓝两点的替代。
       机器未就绪 / 还没有人这两条真实事实仍然决定有没有这一对点。 */
    var ang = rt.dt > 0 ? (rt.now * 0.00028) % TAU : 0.4;
    var blueVis = exposureOf(rt, g.blue.x);
    var warmVis = exposureOf(rt, g.warm.x);
    var avgVis = 0.5 * (blueVis + warmVis);
    ctx.save();
    if (rt.companion) {
      /* 全屏斜向星盘大椭圆：透出半透明深色卡片，带 12 向观测刻度 */
      ctx.beginPath();
      ctx.ellipse(g.cx, g.cy, g.ax, g.ay, g.tilt || 0, 0, Math.PI * 2);
      ctx.strokeStyle = rgba(mix(BLUE, RED_WARM, 0.5), rt.wide ? 0.20 : 0.14);
      ctx.lineWidth = rt.wide ? 1.15 : 1;
      ctx.stroke();
      if (rt.wide) {
        var tickCount = 12;
        for (var q = 0; q < tickCount; q++) {
          var qa = (q / tickCount) * TAU;
          var pt = projectOrbit(g.cx, g.cy, g.ax, g.ay, g.tilt || 0, Math.cos(qa), Math.sin(qa));
          var ptOut = projectOrbit(g.cx, g.cy, g.ax + (q % 3 === 0 ? 6 : 3), g.ay + (q % 3 === 0 ? 6 : 3), g.tilt || 0, Math.cos(qa), Math.sin(qa));
          var tVis = exposureOf(rt, pt.x);
          ctx.strokeStyle = rgba(mix(BLUE, RED_WARM, 0.45), (q % 3 === 0 ? 0.36 : 0.20) * tVis);
          ctx.beginPath();
          ctx.moveTo(pt.x, pt.y);
          ctx.lineTo(ptOut.x, ptOut.y);
          ctx.stroke();
        }
      }

      /* 陪伴双轨谐波连线：横贯全屏的蓝→暖张力弧 + 中心弦线 + 中段共振菱形 */
      var mx = (g.blue.x + g.warm.x) * 0.5;
      var my = (g.blue.y + g.warm.y) * 0.5;
      var dx = g.warm.x - g.blue.x;
      var dy = g.warm.y - g.blue.y;
      var dist = Math.hypot(dx, dy) || 1;
      var nx = -dy / dist;
      var ny = dx / dist;
      var bow = Math.min(rt.wide ? 38 : 14, dist * 0.11);

      var wire = ctx.createLinearGradient(g.blue.x, g.blue.y, g.warm.x, g.warm.y);
      wire.addColorStop(0, rgba(BLUE, 0.52 * blueVis));
      wire.addColorStop(0.5, rgba(mix(BLUE, RED_WARM, 0.5), 0.36 * avgVis));
      wire.addColorStop(1, rgba(RED_WARM, 0.58 * warmVis));
      ctx.lineCap = "round";
      /* 中心基准弦线：给出清晰轴向锚点 */
      ctx.beginPath();
      ctx.moveTo(g.blue.x, g.blue.y);
      ctx.lineTo(g.warm.x, g.warm.y);
      ctx.strokeStyle = wire;
      ctx.lineWidth = Math.max(1, g.width * 0.72);
      ctx.stroke();

      /* 双轨谐波弧：蓝→暖上下微弧张力，体现“并行与回声” */
      ctx.beginPath();
      ctx.moveTo(g.blue.x, g.blue.y);
      ctx.quadraticCurveTo(mx + nx * bow, my + ny * bow, g.warm.x, g.warm.y);
      ctx.strokeStyle = rgba(mix(BLUE, RED_WARM, 0.45), 0.26 * avgVis);
      ctx.lineWidth = 1;
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(g.blue.x, g.blue.y);
      ctx.quadraticCurveTo(mx - nx * (bow * 0.72), my - ny * (bow * 0.72), g.warm.x, g.warm.y);
      ctx.strokeStyle = rgba(mix(BLUE, RED_WARM, 0.55), 0.19 * avgVis);
      ctx.lineWidth = 1;
      ctx.stroke();

      /* 中段共振微节 */
      if (rt.wide) {
        var midVis = exposureOf(rt, mx);
        ctx.fillStyle = rgba(rt.warm > 0.35 ? GOLD : mix(BLUE, RED_WARM, 0.5), 0.52 * midVis);
        ctx.beginPath();
        ctx.moveTo(mx, my - 3);
        ctx.lineTo(mx + 3, my);
        ctx.lineTo(mx, my + 3);
        ctx.lineTo(mx - 3, my);
        ctx.closePath();
        ctx.fill();
      }
    } else if (rt.wide) {
      /* 初遇态（level 2–3）：极淡虚线微弧试探，尚未结成陪伴连线 */
      var mx0 = (g.blue.x + g.warm.x) * 0.5;
      var my0 = (g.blue.y + g.warm.y) * 0.5 - 18;
      ctx.beginPath();
      ctx.moveTo(g.blue.x, g.blue.y);
      ctx.quadraticCurveTo(mx0, my0, g.warm.x, g.warm.y);
      ctx.strokeStyle = rgba(mix(BLUE, RED_WARM, 0.45), 0.16 * avgVis);
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 6]);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    /* 宽屏动态光尾（方案 2）：掠过全屏时在两节点后方留下柔和渐消光轨 */
    if (rt.wide && rt.dt > 0 && g.motion && !(rt.pageTransition && rt.pageTransition.active)) {
      var rawU = fracOf((rt.now || 0) / g.motion.period);
      var steps = 6;
      var prevB = g.blue;
      var prevW = g.warm;
      ctx.lineCap = "round";
      for (var stIdx = 1; stIdx <= steps; stIdx++) {
        var pastU = keplerPhase(fracOf(rawU - stIdx * 0.008));
        var pastP = g.motion.at(pastU);
        var curB = projectOrbit(g.cx, g.cy, g.ax, g.ay, g.tilt || 0, pastP.bx, pastP.by);
        var curW = projectOrbit(g.cx, g.cy, g.ax, g.ay, g.tilt || 0, pastP.wx, pastP.wy);
        var fade = (1 - stIdx / (steps + 1));
        /* 仅当相邻点距离合理（跳过离散跳点如 waypoints/detent）时画光尾 */
        if (Math.hypot(prevB.x - curB.x, prevB.y - curB.y) < g.ax * 0.35) {
          ctx.beginPath();
          ctx.moveTo(prevB.x, prevB.y);
          ctx.lineTo(curB.x, curB.y);
          ctx.strokeStyle = rgba(BLUE, 0.40 * fade * fade * blueVis);
          ctx.lineWidth = Math.max(1.2, g.dot * 0.32 * fade);
          ctx.stroke();
        }
        if (Math.hypot(prevW.x - curW.x, prevW.y - curW.y) < g.ax * 0.35) {
          ctx.beginPath();
          ctx.moveTo(prevW.x, prevW.y);
          ctx.lineTo(curW.x, curW.y);
          ctx.strokeStyle = rgba(RED_WARM, 0.40 * fade * fade * warmVis);
          ctx.lineWidth = Math.max(1.2, g.dot * 0.32 * fade);
          ctx.stroke();
        }
        prevB = curB;
        prevW = curW;
      }
    }

    drawMachineNode(ctx, g.blue.x, g.blue.y, g.dot, BLUE, 0.94 * blueVis, g.halo, ang);
    drawHumanNode(ctx, g.warm.x, g.warm.y, g.dot, RED_WARM, 0.92 * warmVis, g.halo, -ang * 0.8);
    ctx.restore();
  }

  /* 03 陪伴成长：机器退成背景，年轮沉积；红蓝两点与陪伴连线由页面光点层统一绘制。 */
  function drawCompanionSlot(ctx, rt) {
    var W = rt.W;
    var H = rt.H;
    var ground = H * GROUND_Y;
    var cx = bandCxOf(W, H);
    drawServer(ctx, rt, 0.45);
    /* 一条低伏的线从机身连到视觉带中央：起源只剩这一根，不再跨画面。
       窄屏没有视觉带，这条线也就不画，缩略轨道自己站在顶部留白里。 */
    if (rt.wide) {
      ctx.beginPath();
      ctx.moveTo(W - SERVER_RIGHT - SERVER_W, ground - 6);
      ctx.quadraticCurveTo(W - SERVER_RIGHT - SERVER_W * 0.4, ground - 2, cx, ground - 4);
      ctx.strokeStyle = rgba(rt.line, 0.12);
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    /* 成长空间：陪伴事实一旦成立，中景就铺开一层很淡的暖色沉积带，
       让 03 在世界尺度上就和 01 分开，而不是只靠视觉带里的一圈环。 */
    var grown = rt.view.companion || 0;
    if (rt.wide && grown > 0.02) {
      var space = ctx.createLinearGradient(W * 0.22, 0, W - SERVER_RIGHT, 0);
      space.addColorStop(0, rgba(WARM, 0));
      space.addColorStop(0.5, rgba(WARM, 0.1 * grown));
      space.addColorStop(1, rgba(WARM, 0.05 * grown));
      ctx.fillStyle = space;
      ctx.fillRect(W * 0.22, H * 0.42, W * 0.78 - SERVER_RIGHT, H * 0.3);
    }
    drawRings(ctx, rt);
  }

  /* 04 成为人：外部数据只剩一条来路；心层齐备时，视觉带中央留下一枚稳定核心。 */
  function drawCoreSlot(ctx, rt) {
    var W = rt.W;
    var H = rt.H;
    var ground = H * GROUND_Y;
    var g = coreGeom(rt);
    drawServer(ctx, rt, 0.3);
    if (rt.wide) {
      ctx.beginPath();
      ctx.moveTo(W - SERVER_RIGHT - SERVER_W, ground - 6);
      ctx.quadraticCurveTo(W - SERVER_RIGHT - SERVER_W * 0.4, ground - 2, g.cx, ground - 4);
      ctx.strokeStyle = rgba(rt.line, 0.08);
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    drawRings(ctx, rt);
    if (!rt.heart) return;

    /* 地面暖光只属于 04：心亮起时，视觉带下方的地面跟着暖起来。
       窄屏不铺这条横贯画面的大地暖光，金核缩在顶部留白里。 */
    if (rt.wide) {
      var glow = ctx.createRadialGradient(g.cx, ground + 6, 0, g.cx, ground + 6, W * 0.42);
      glow.addColorStop(0, rgba(mix([200, 150, 90], WARM, 0.45), 0.16 + 0.05 * clamp01(rt.view.love)));
      glow.addColorStop(1, rgba(WARM, 0));
      ctx.fillStyle = glow;
      ctx.fillRect(0, ground - 8, W, H - ground + 8);
    }

    /* 轨道收束（方向 A）：机械秩序外环 + 彼此呼应的蓝/暖双弧 + 中央稳定静息金核。
       所有笔墨严格落在 g.glow 包络内，固定半径与墨量、不抖动不乱闪——心是安静的。 */
    ctx.save();
    ctx.translate(g.cx, g.cy);
    drawGlowDot(ctx, 0, 0, g.dot, GOLD, 0.95, g.glow);
    /* 外圈：12 等分精密机械游标刻度（机器的秩序） */
    var dialR = g.r;
    ctx.strokeStyle = rgba(mix(GOLD, [255, 255, 255], 0.3), 0.42);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.arc(0, 0, dialR, 0, Math.PI * 2);
    ctx.stroke();
    if (rt.wide) {
      for (var cTick = 0; cTick < 12; cTick++) {
        var ca = (cTick / 12) * TAU;
        var maj = cTick % 3 === 0;
        ctx.beginPath();
        ctx.moveTo(Math.cos(ca) * (dialR - (maj ? 3.5 : 2)), Math.sin(ca) * (dialR - (maj ? 3.5 : 2)));
        ctx.lineTo(Math.cos(ca) * (dialR + (maj ? 3 : 1.5)), Math.sin(ca) * (dialR + (maj ? 3 : 1.5)));
        ctx.strokeStyle = rgba(maj ? GOLD : BLUE, maj ? 0.56 : 0.28);
        ctx.stroke();
      }
      /* 中圈：留有呼吸缺口的蓝/暖双弧（机器与人在中央合围出心） */
      var midR = dialR * 0.68;
      ctx.lineCap = "round";
      ctx.lineWidth = 1.4;
      ctx.strokeStyle = rgba(BLUE, 0.58);
      ctx.beginPath();
      ctx.arc(0, 0, midR, Math.PI * 0.72, Math.PI * 1.62);
      ctx.stroke();
      ctx.strokeStyle = rgba(RED_WARM, 0.62);
      ctx.beginPath();
      ctx.arc(0, 0, midR, -Math.PI * 0.28, Math.PI * 0.62);
      ctx.stroke();
    }
    ctx.restore();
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
      /* 机器的落点已经越过视觉带：汇聚线从世界左端的长弧收进 02 的回应落点，跨度远超三分之一。 */
      var resp = responseGeom(rt);
      var sourceX = W * 0.1;
      ctx.lineWidth = 1;
      for (var i = 0; i < 4; i++) {
        var y0 = ground - H * (0.2 + i * 0.035);
        ctx.beginPath();
        ctx.moveTo(sourceX, y0);
        ctx.quadraticCurveTo((sourceX + resp.cx) / 2, y0 - H * 0.12 * envelope, resp.cx, resp.cy + (i - 1.5) * H * 0.025);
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
    var core = coreGeom(rt);
    var drop = clamp01((progress - 0.1) / 0.9);
    ctx.fillStyle = "rgba(" + CORE + "," + 0.5 * envelope * (1 - 0.3 * drop) + ")";
    ctx.beginPath();
    ctx.arc(core.cx, core.cy - H * 0.24 * (1 - drop), 2.4, 0, Math.PI * 2);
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

  /* ---------------- 小栏目边缘短动作（16 页各自一次，800ms） ----------------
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
    var a = rt.edgeAlpha * clamp01(k);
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
    var a = rt.edgeAlpha * clamp01(k);
    if (a <= 0.004) return;
    ctx.strokeStyle = rgba(rt.line, a);
    ctx.strokeRect(x, y, w, h);
  }

  /* weight：光点压在线端上时用 0.5，避免两笔叠墨把 alpha 顶到上限以上。 */
  function edgeDot(ctx, rt, k, x, y, r, weight) {
    var a = rt.edgeAlpha * clamp01(k) * (weight == null ? 1 : weight);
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

  /* 16 页各自的终态形状：结构互不相同，换色冒充不了页身份。 */
  var EDGE_GLYPHS = {
    /* 01 运行状态：一排服务器指示刻度依次点亮。 */
    status: function (ctx, rt, p) {
      edgeH(ctx, rt, edgeGrow(p, 0, 0.35), 18, 202, 40);
      for (var i = 0; i < 5; i++) {
        var k = edgeGrow(p, 0.12 + i * 0.13, 0.42 + i * 0.13);
        edgeV(ctx, rt, edgeGate(k), 34 + i * 38, 38, 38 - 15 * k);
      }
    },

    /* 沙盒复用框线与节点：边界逐段落笔，两个角点随后停住。 */
    sandbox: function (ctx, rt, p) {
      var k = edgeGrow(p, 0, 0.8);
      edgePoly(ctx, rt, edgeGate(k), [[34, 10], [186, 10], [186, 38], [34, 38], [34, 10]], k);
      edgeDot(ctx, rt, edgeGrow(p, 0.65, 0.9), 24, 10, 2);
      edgeDot(ctx, rt, edgeGrow(p, 0.75, 1), 196, 38, 2);
    },

    /* 04 测试对话：两端各自长出一半，接成一条连接线，再落三个消息块。 */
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

    /* 05 会话：三条短路径依次归入同一个边缘节点。 */
    history: function (ctx, rt, p) {
      var ends = [[176, 14], [176, 24], [176, 34]];
      for (var i = 0; i < 3; i++) {
        var k = edgeGrow(p, 0.05 + i * 0.16, 0.55 + i * 0.16);
        edgeQuad(ctx, rt, edgeGate(k), 14, 6 + i * 18, 96, 6 + i * 18, ends[i][0], ends[i][1], k);
      }
      edgeCircle(ctx, rt, edgeGrow(p, 0.55, 0.95), 188, 24, 6);
      edgeDot(ctx, rt, edgeGrow(p, 0.75, 1), 188, 24, 2);
    },

    /* 06 任务：一个光点沿边缘路径走到终点后停下。 */
    tasks: function (ctx, rt, p) {
      var pts = [[12, 40], [52, 40], [52, 16], [120, 16], [120, 34], [178, 34]];
      var k = edgeGrow(p, 0.05, 0.9);
      edgePoly(ctx, rt, edgeGate(k), pts, k);
      if (k > 0.02 && k < 0.98) {
        /* 笔头与折线错开，避免重叠时超出透明度上限。 */
        var head = edgePolyHead(pts, k);
        edgeDot(ctx, rt, 1, head[0], head[1] - 4, 1.6, 0.5);
      }
    },

    /* 03 日志：细刻度从下向上短暂滚动一段后停住。 */
    logs: function (ctx, rt, p) {
      for (var i = 0; i < 6; i++) {
        var k = edgeGrow(p, i * 0.1, 0.4 + i * 0.1);
        var y = 7 + i * 6 + (1 - k) * 12;
        edgeH(ctx, rt, edgeGate(k), 18, 18 + (42 + (i % 3) * 38) * k, y);
      }
    },

    /* 07 记忆库：年轮弧一圈圈从缺口处延伸出来。 */
    memories: function (ctx, rt, p) {
      var radii = [36, 28, 20];
      for (var i = 0; i < 3; i++) {
        var k = edgeGrow(p, 0.05 + i * 0.14, 0.6 + i * 0.14);
        edgeArc(ctx, rt, edgeGate(k), 110, 52, radii[i], -Math.PI * 0.86, -Math.PI * 0.14, k);
      }
    },

    /* 08 人物页：一个节点与既有数据路径接通。 */
    persons: function (ctx, rt, p) {
      edgeCircle(ctx, rt, edgeGrow(p, 0, 0.25), 26, 15, 6);
      var k = edgeGrow(p, 0.15, 0.8);
      edgeSeg(ctx, rt, edgeGate(k), 34, 21, 34 + 112 * k, 21 + 16 * k);
      edgeBox(ctx, rt, edgeGrow(p, 0.7, 1), 150, 30, 7, 7);
    },

    /* 11 人设：几段短划线重新排列成稳定参数刻度。 */
    persona: function (ctx, rt, p) {
      edgeV(ctx, rt, edgeGrow(p, 0, 0.3), 30, 6, 44);
      var lens = [26, 54, 40, 68, 34];
      for (var i = 0; i < 5; i++) {
        var k = edgeGrow(p, 0.1 + i * 0.12, 0.5 + i * 0.12);
        var jitter = (1 - k) * (i % 2 ? 5 : -5);
        edgeH(ctx, rt, edgeGate(k), 34, 34 + lens[i] * k, 10 + i * 8 + jitter);
      }
    },

    /* 10 设置：调节刻度移动到定位点后停下。 */
    settings: function (ctx, rt, p) {
      edgeH(ctx, rt, edgeGrow(p, 0, 0.3), 20, 200, 22);
      for (var i = 0; i < 5; i++) {
        edgeV(ctx, rt, edgeGrow(p, 0.15 + i * 0.08, 0.4 + i * 0.08), 48 + i * 28, 26, 31);
      }
      var k = edgeGrow(p, 0.2, 0.95);
      edgeDot(ctx, rt, edgeGate(k), 48 + 112 * k, 38, 2.4);
    },

    /* 12 QQ 接入：两个端点各走一步并接通。 */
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

    /* 13 QQ 管理：两条短通道依次接通到同一节点。 */
    qqadmin: function (ctx, rt, p) {
      edgePoly(ctx, rt, edgeGate(edgeGrow(p, 0, 0.55)), [[196, 10], [104, 10], [44, 22]], edgeGrow(p, 0, 0.55));
      edgePoly(ctx, rt, edgeGate(edgeGrow(p, 0.4, 1)), [[196, 38], [104, 38], [44, 26]], edgeGrow(p, 0.4, 1));
      edgeCircle(ctx, rt, edgeGrow(p, 0.3, 0.9), 36, 24, 6);
      edgeDot(ctx, rt, edgeGrow(p, 0.75, 1), 36, 24, 1.8);
    },

    /* 14 插件：一个小模块沿边缘滑入插槽。 */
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

    /* 15 禁令：沿用参数框架，以三条错位限位线组成独立终态。 */
    guardrails: function (ctx, rt, p) {
      edgeBox(ctx, rt, edgeGrow(p, 0, 0.45), 22, 10, 176, 28);
      edgeV(ctx, rt, edgeGrow(p, 0.2, 0.65), 78, 10, 27);
      edgeV(ctx, rt, edgeGrow(p, 0.4, 0.8), 112, 21, 38);
      edgeV(ctx, rt, edgeGrow(p, 0.6, 1), 146, 10, 27);
    },

    /* 16 审批：两侧括弧向中间合拢成门形后停下。 */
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
  /* 阅读：书页轮廓展开，三行文字依次显现。 */
  EDGE_GLYPHS.reading = function (ctx, rt, p) {
    var k = edgeGrow(p, 0, 0.65);
    edgePoly(ctx, rt, edgeGate(k), [[44, 38], [44, 10], [176, 10], [176, 38]], k);
    for (var i = 0; i < 3; i++) {
      var line = edgeGrow(p, 0.3 + i * 0.14, 0.65 + i * 0.14);
      edgeH(ctx, rt, edgeGate(line), 62, 62 + (88 - i * 18) * line, 18 + i * 8);
    }
  };
  /* 功能中心：中心枢纽连接左右两个扩展模块槽位。 */
  EDGE_GLYPHS.features = function (ctx, rt, p) {
    edgeCircle(ctx, rt, edgeGrow(p, 0, 0.45), 110, 24, 7);
    edgeH(ctx, rt, edgeGrow(p, 0.25, 0.7), 62, 102, 24);
    edgeH(ctx, rt, edgeGrow(p, 0.25, 0.7), 118, 158, 24);
    edgeBox(ctx, rt, edgeGrow(p, 0.55, 1), 40, 16, 20, 16);
    edgeBox(ctx, rt, edgeGrow(p, 0.55, 1), 160, 16, 20, 16);
  };

  /* 边缘动作的落笔区：右侧视觉带上缘、回应构图之上的留白。
   * 1266×803 下画布 1314×851 → x 1062–1282、y 136–184（02 回应框从 221 起）；
   * 放不下就整体省略，绝不压到回应弧或核心上。 */
  function edgeBoxOf(rt) {
    var y0 = Math.max(EDGE_TOP_MIN, rt.H * EDGE_TOP);
    var x0 = rt.W - EDGE_RIGHT - EDGE_W;
    if (x0 < 8) return null;
    if (y0 + EDGE_H + EDGE_HEAD_GAP > responseGeom(rt).y0) return null;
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
    rt.edgeAlpha = ["sandbox", "plugins", "guardrails"].includes(edge.page) ? 0.18 :
      edge.page === "tasks" ? 0.22 : EDGE_ALPHA;
    ctx.save();
    ctx.translate(box.x, box.y);
    ctx.lineWidth = 1;
    ctx.lineCap = edge.page === "tasks" ? "butt" : "round";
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
    drawMid(ctx, W, H, runtime.horizon, runtime.frontier, runtime.state, runtime.companion, runtime.warm, runtime.now, runtime.dt);
    for (var slot = 0; slot < SLOT_COUNT; slot++) drawStage(ctx, runtime, slot);
    /* 红蓝两点是每一屏背景的主体：它不属于任何槽，换页只换运动路径。 */
    drawPagePoints(ctx, runtime);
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
      pageTransition: frame.pageTransition || null,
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
    /* viewW 是真实视口宽度：画布比视口大 24px 外扩，界面档位不能按画布判断。 */
    runtime.viewW = Number(frame.viewW) || W;
    runtime.wide = runtime.viewW >= NARROW;
    /* 抽象标记与机器的盒子按当前画布回写一次：探针在任何人画出来之前也要读到有效数字。 */
    var resp = responseGeom(runtime);
    var page = pageGeom(runtime);
    var core = coreGeom(runtime);
    var mini = miniGeom(runtime);
    var cx = bandCxOf(runtime.W, H);
    LIVE.band.cx = cx;
    LIVE.band.right = runtime.W - cx;
    LIVE.response.cx = resp.cx;
    LIVE.response.cy = resp.cy;
    LIVE.response.r = resp.r;
    LIVE.response.width = resp.width;
    LIVE.response.out = resp.out;
    LIVE.response.dot = resp.dot;
    LIVE.response.halo = resp.halo;
    LIVE.response.blueX = resp.blueX;
    LIVE.response.blueY = resp.blueY;
    LIVE.response.warmX = resp.warmX;
    LIVE.response.warmY = resp.warmY;
    LIVE.response.warmHalo = resp.warmHalo;
    LIVE.response.x0 = resp.x0;
    LIVE.response.y0 = resp.y0;
    LIVE.response.x1 = resp.x1;
    LIVE.response.y1 = resp.y1;
    LIVE.mini.cx = mini.cx;
    LIVE.mini.cy = mini.cy;
    LIVE.mini.ax = mini.ax;
    LIVE.mini.ay = mini.ay;
    LIVE.mini.dot = mini.dot;
    LIVE.mini.halo = mini.halo;
    LIVE.mini.x0 = mini.x0;
    LIVE.mini.y0 = mini.y0;
    LIVE.mini.x1 = mini.x1;
    LIVE.mini.y1 = mini.y1;
    LIVE.link.x0 = page.x0;
    LIVE.link.y0 = page.y0;
    LIVE.link.x1 = page.x1;
    LIVE.link.y1 = page.y1;
    LIVE.link.blueX = page.blue.x;
    LIVE.link.blueY = page.blue.y;
    LIVE.link.redX = page.warm.x;
    LIVE.link.redY = page.warm.y;
    LIVE.link.radius = page.dot;
    LIVE.link.halo = page.halo;
    LIVE.link.ax = page.ax;
    LIVE.link.ay = page.ay;
    LIVE.link.width = page.width;
    LIVE.page.cx = page.cx;
    LIVE.page.cy = page.cy;
    LIVE.page.ax = page.ax;
    LIVE.page.ay = page.ay;
    LIVE.page.blueX = page.blue.x;
    LIVE.page.blueY = page.blue.y;
    LIVE.page.warmX = page.warm.x;
    LIVE.page.warmY = page.warm.y;
    LIVE.page.dot = page.dot;
    LIVE.page.halo = page.halo;
    LIVE.page.width = page.width;
    LIVE.page.x0 = page.x0;
    LIVE.page.y0 = page.y0;
    LIVE.page.x1 = page.x1;
    LIVE.page.y1 = page.y1;
    LIVE.page.key = page.key;
    LIVE.page.kind = page.kind;
    LIVE.core.cx = core.cx;
    LIVE.core.cy = core.cy;
    LIVE.core.r = core.r;
    LIVE.core.dot = core.dot;
    LIVE.core.glow = core.glow;
    LIVE.core.x0 = core.x0;
    LIVE.core.y0 = core.y0;
    LIVE.core.x1 = core.x1;
    LIVE.core.y1 = core.y1;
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
    band: LIVE.band,
    response: LIVE.response,
    link: LIVE.link,
    mini: LIVE.mini,
    page: LIVE.page,
    pages: Object.freeze({
      keys: Object.freeze(PAGE_KEYS.slice()),
      kinds: Object.freeze(PAGE_KINDS),
      periods: Object.freeze(PAGE_PERIODS),
      groups: Object.freeze(PAGE_GROUPS),
    }),
    core: LIVE.core,
    server: LIVE.server,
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
