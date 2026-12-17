/* BotHeart 双裁切导航控制器
 *
 * 每个 section.panel 被包进 .page-clip：clip 只负责横向宽度裁切，内部 .panel
 * 始终是舞台宽度并保留自己的纵向滚动。转场由单一 rAF 进度驱动，旧页宽度
 * 取 (1-u)、新页取 u，两者之和恒等于舞台宽度；任一时刻最多两屏参与布局，
 * 任意跨页跳转都不会逐屏播放中间页。
 *
 * 对外只暴露 window.BHNav.create(options)，业务侧的页面清单、数据加载与
 * 子页条渲染通过 onActivate 回灌。
 */
(function () {
  "use strict";

  var EASE_IN_OUT_QUAD = function (u) {
    return u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2;
  };
  /* 跨组平滑转场（360ms 响应，去掉 >1s 阻塞锁） */
  var DURATION_CROSS_GROUP = 360;
  var DURATION_SAME_GROUP = 220;
  var DURATION_SNAP_BACK = 180;
  var WHEEL_LOCK_HORIZONTAL = 300;
  var WHEEL_LOCK_VERTICAL = 360;
  var DRAG_SAMPLES = 6;
  var DRAG_SLOP = 6;
  var DRAG_DISTANCE_RATIO = 0.18;
  var DRAG_VELOCITY = 0.45;
  var REDUCE_QUERY = "(prefers-reduced-motion: reduce)";

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function prefersReducedMotion() {
    try {
      return window.matchMedia(REDUCE_QUERY).matches;
    } catch (err) {
      return false;
    }
  }

  function labelOf(page, index) {
    return page.label || page.key || String(index + 1);
  }

  function create(options) {
    var opts = options || {};
    var viewport = opts.viewport || document.getElementById("viewport");
    var stage = opts.stage || document.getElementById("pageStage");
    var rawPages = Array.isArray(opts.pages) ? opts.pages : [];
    var elements = opts.elements || {};
    var onActivate = typeof opts.onActivate === "function" ? opts.onActivate : function () {};

    var pages = rawPages
      .filter(function (page) { return page && page.element; })
      .map(function (page, index) {
        return {
          key: page.key || String(index),
          element: page.element,
          group: page.group == null ? 0 : page.group,
          inner: page.element.querySelector(".panel-in"),
          label: page.label || page.key || String(index + 1),
          index: index,
        };
      });

    if (!stage) throw new Error("BHNav: 缺少 #pageStage");
    if (!pages.length) throw new Error("BHNav: 页面清单为空");

    var tabbar = elements.tabbar || document.getElementById("tabbar");
    var subbar = elements.subbar || document.getElementById("subbar");
    var dots = elements.dots || document.getElementById("dots");
    var prevBtn = elements.prev || document.getElementById("prev");
    var nextBtn = elements.next || document.getElementById("next");
    var idxEl = elements.idx || document.getElementById("idx");
    var shotVeil = document.getElementById("shotVeil");

    var index = 0;
    var pending = null;
    var anim = null;
    var drag = null;
    var stageWidth = 0;
    var wheelLockUntil = 0;

    /* ---------------- 结构与几何 ---------------- */

    pages.forEach(function (page) {
      var panel = page.element;
      var clip = panel.parentElement;
      if (!clip || !clip.classList.contains("page-clip")) {
        clip = document.createElement("div");
        clip.className = "page-clip";
        panel.parentNode && panel.parentNode.insertBefore(clip, panel);
        clip.appendChild(panel);
      }
      clip.dataset.clip = page.key;
      stage.appendChild(clip);
      page.clip = clip;
      /* 页面容器是可聚焦的目标（键盘落在页面时必须能在视口内被读出） */
      if (!panel.hasAttribute("tabindex")) panel.setAttribute("tabindex", "-1");
      panel.setAttribute("role", "region");
      panel.setAttribute("aria-label", labelOf(page, page.index));
      Array.prototype.forEach.call(panel.querySelectorAll("h1, h2"), function (heading) {
        if (!heading.hasAttribute("tabindex")) heading.setAttribute("tabindex", "-1");
      });
    });

    function measure() {
      var width = stage.clientWidth || stage.getBoundingClientRect().width || 0;
      stageWidth = Math.max(0, width);
      return stageWidth;
    }

    function setClipWidth(page, width) {
      page.clip.style.width = width + "px";
    }

    function setPanelWidth(page, width) {
      page.element.style.width = width + "px";
    }

    /* 跨组是电影镜头交接：前景两层轻错位，遮幅/光缝由 CSS 呈现，背景相机由 story.js 监听事件驱动。 */
    function setShotLayer(page, x, opacity) {
      if (!page || !page.inner) return;
      page.inner.style.setProperty("--shot-x", x.toFixed(2) + "px");
      page.inner.style.setProperty("--shot-o", opacity.toFixed(3));
    }

    function emitShot(active, progress, direction) {
      if (shotVeil) {
        shotVeil.classList.toggle("active", active);
        shotVeil.style.setProperty("--shot-u", progress.toFixed(4));
        shotVeil.style.setProperty("--shot-p", Math.sin(Math.PI * progress).toFixed(4));
        shotVeil.style.setProperty("--shot-dir", String(direction || 1));
      }
      try {
        document.dispatchEvent(
          new CustomEvent("bh:shot", { detail: { active: active, progress: progress, direction: direction || 1 } })
        );
      } catch (err) { /* CustomEvent 不可用时只保留前景镜头 */ }
    }

    function updateShot(from, to, progress) {
      var direction = to.index > from.index ? 1 : -1;
      var distance = 96 * direction;
      setShotLayer(from, -distance * progress, 1 - 0.82 * progress);
      setShotLayer(to, distance * (1 - progress), 0.12 + 0.88 * progress);
      emitShot(progress > 0 && progress < 1, progress, direction);
    }

    function clearShot(from, to) {
      setShotLayer(from, 0, 1);
      setShotLayer(to, 0, 1);
      emitShot(false, 1, to && from && to.index > from.index ? 1 : -1);
    }

    function setHidden(page, hidden) {
      if (hidden) {
        page.clip.setAttribute("aria-hidden", "true");
        page.clip.setAttribute("inert", "");
      } else {
        page.clip.removeAttribute("aria-hidden");
        page.clip.removeAttribute("inert");
      }
    }

    /* 转场期间内容区不可输入；导航控件在舞台外，保持可用 */
    function setStageLocked(locked) {
      if (locked) stage.setAttribute("inert", "");
      else stage.removeAttribute("inert");
    }

    function layoutSingle(activePage) {
      pages.forEach(function (page) {
        var active = page.index === activePage.index;
        setClipWidth(page, active ? stageWidth : 0);
        setHidden(page, !active);
      });
    }

    /* ---------------- 导航界面（顶栏 / dots / 翻页 / 计数） ---------------- */

    function groupFirstIndex(group) {
      for (var i = 0; i < pages.length; i++) {
        if (pages[i].group === group) return pages[i].index;
      }
      return 0;
    }

    function moveFill() {
      if (!tabbar) return;
      var fill = tabbar.querySelector(".nav-fill") || document.getElementById("navfill");
      var btn = tabbar.querySelector(".tab.active");
      if (!fill || !btn) return;
      var left = btn.offsetLeft;
      var right = left + btn.offsetWidth;
      fill.style.clipPath =
        "inset(0 " + Math.max(0, tabbar.clientWidth - right) + "px 0 " + left + "px)";
    }

    function updateChrome(page) {
      if (tabbar) {
        Array.prototype.forEach.call(tabbar.querySelectorAll(".tab"), function (btn) {
          btn.classList.toggle("active", Number(btn.dataset.group) === page.group);
        });
      }
      moveFill();
      if (dots) {
        Array.prototype.forEach.call(dots.children, function (dot, i) {
          var on = i === page.index;
          dot.classList.toggle("on", on);
          if (on) dot.setAttribute("aria-current", "true");
          else dot.removeAttribute("aria-current");
        });
      }
      if (idxEl) {
        idxEl.textContent =
          String(page.index + 1).padStart(2, "0") + " / " +
          String(pages.length).padStart(2, "0");
      }
      if (prevBtn) prevBtn.disabled = page.index === 0;
      if (nextBtn) nextBtn.disabled = page.index === pages.length - 1;
    }

    function buildDots() {
      if (!dots) return;
      dots.innerHTML = pages
        .map(function (page, idx) {
          var label = "第 " + (idx + 1) + " 页 · " + labelOf(page, page.index);
          return "<button type='button' class='dot-btn' data-page='" + page.key +
            "' data-tab='" + page.key + "' aria-label='" + label + "'></button>";
        })
        .join("");
    }

    function activate(page, source) {
      index = page.index;
      updateChrome(page);
      onActivate(page.key, page.index, source || "program");
    }

    /* ---------------- 焦点：回顶主标题 / 视口内首个可见标题或控件 / 页面容器 ---------------- */

    function inScrollport(el, panel) {
      if (!panel) return false;
      var rect = el.getBoundingClientRect();
      var box = panel.getBoundingClientRect();
      return (
        rect.width > 0 &&
        rect.height > 0 &&
        rect.top >= box.top - 1 &&
        rect.left >= box.left - 1 &&
        rect.bottom <= box.bottom + 1 &&
        rect.right <= box.right + 1
      );
    }

    function focusCandidate(panel) {
      var headings = panel.querySelectorAll("h1, h2");
      if (panel.scrollTop <= 1) {
        if (headings.length) return headings[0];
        return panel;
      }
      var headingsVisible = Array.prototype.filter.call(headings, function (el) {
        return inScrollport(el, panel);
      });
      if (headingsVisible.length) return headingsVisible[0];
      var controls = panel.querySelectorAll(
        "h3, button, input, select, textarea, a[href], [tabindex='0']"
      );
      for (var i = 0; i < controls.length; i++) {
        if (inScrollport(controls[i], panel)) return controls[i];
      }
      return panel;
    }

    /* 切页落定后把焦点送进新页：不聚焦视口外元素，不改变目标页 scrollTop */
    function focusPage(page) {
      if (!page) return;
      var panel = page.element;
      var active = document.activeElement;
      if (active && panel.contains(active)) return;
      var target = focusCandidate(panel);
      try {
        target.focus({ preventScroll: true });
      } catch (err) {
        target = panel;
      }
      if (document.activeElement !== target) {
        try {
          panel.focus({ preventScroll: true });
        } catch (err) {
          panel.focus();
        }
      }
    }

    function announce(page) {
      try {
        document.dispatchEvent(
          new CustomEvent("bh:pageshown", { detail: { key: page.key, index: page.index } })
        );
      } catch (err) {
        /* CustomEvent 不可用时静默（老浏览器） */
      }
    }

    /* ---------------- 转场 ---------------- */

    function finishTransition(silent) {
      var done = anim;
      anim = null;
      var target = done ? done.to : pages[index];
      if (done && done.crossGroup) clearShot(done.from, done.to);
      layoutSingle(target);
      target.element.scrollLeft = 0;
      setStageLocked(false);
      if (pending) {
        var queued = pending;
        pending = null;
        if (queued.index !== index) {
          startTransition(queued.index, queued.source);
          return done;
        }
      }
      if (!silent) {
        focusPage(target);
        announce(target);
      }
      return done;
    }

    function step(now) {
      if (!anim) return;
      var elapsed = now - anim.start;
      var u = anim.duration > 0 ? clamp(elapsed / anim.duration, 0, 1) : 1;
      var eased = EASE_IN_OUT_QUAD(u);
      var width = stageWidth || measure();
      setClipWidth(anim.from, width * (1 - eased));
      setClipWidth(anim.to, width * eased);
      if (anim.crossGroup) updateShot(anim.from, anim.to, eased);
      if (u < 1) {
        anim.raf = window.requestAnimationFrame(step);
        return;
      }
      finishTransition();
    }

    function startTransition(targetIndex, source, startProgress) {
      var from = pages[index];
      var to = pages[targetIndex];
      if (!from || !to || from.index === to.index) {
        pending = null;
        return;
      }
      var sameGroup = from.group === to.group;
      var duration = prefersReducedMotion()
        ? 0
        : sameGroup ? DURATION_SAME_GROUP : DURATION_CROSS_GROUP;
      var entered = clamp(Number(startProgress) || 0, 0, 1);

      /* 向后翻回是重新阅读该页：从标题顶端开始；前进重访仍保留原阅读位置。 */
      if (to.index < from.index) to.element.scrollTop = 0;
      activate(to, source);
      measure();
      pages.forEach(function (page) {
        if (page.index !== from.index && page.index !== to.index) {
          setClipWidth(page, 0);
          setHidden(page, true);
        }
        setPanelWidth(page, stageWidth);
        page.element.scrollLeft = 0;
      });
      setHidden(from, true);
      setHidden(to, false);
      if (viewport) viewport.scrollLeft = 0;
      stage.scrollLeft = 0;

      if (duration <= 0) {
        pending = null;
        layoutSingle(to);
        to.element.scrollLeft = 0;
        focusPage(to);
        announce(to);
        if (!sameGroup) clearShot(from, to);
        return;
      }

      setStageLocked(true);
      setClipWidth(from, stageWidth * (1 - entered));
      setClipWidth(to, stageWidth * entered);
      if (!sameGroup) updateShot(from, to, entered);
      anim = {
        from: from,
        to: to,
        start: performance.now() - duration * entered,
        duration: duration,
        source: source || "program",
        crossGroup: !sameGroup,
        raf: 0
      };
      anim.raf = window.requestAnimationFrame(step);
    }

    /* 手势未过阈值时回弹到当前页（不切页） */
    function snapBack(from, to, progress) {
      var entered = clamp(Number(progress) || 0, 0, 1);
      if (prefersReducedMotion() || entered <= 0) {
        layoutSingle(from);
        setStageLocked(false);
        return;
      }
      var start = performance.now();
      function stepBack(now) {
        var k = clamp((now - start) / DURATION_SNAP_BACK, 0, 1);
        var u = entered * (1 - EASE_IN_OUT_QUAD(k));
        var width = stageWidth || measure();
        setClipWidth(from, width * (1 - u));
        setClipWidth(to, width * u);
        if (k < 1) {
          window.requestAnimationFrame(stepBack);
          return;
        }
        layoutSingle(from);
        setStageLocked(false);
      }
      setStageLocked(true);
      window.requestAnimationFrame(stepBack);
    }

    /* 进行中的意图目标：转场里以最后排队的意图为基准继续累计 */
    function intentIndex() {
      return pending ? pending.index : index;
    }

    function goTo(targetIndex, source) {
      var target = clamp(Math.round(Number(targetIndex) || 0), 0, pages.length - 1);
      if (anim) {
        pending = { index: target, source: source || "program" };
        return index;
      }
      if (target === index) {
        updateChrome(pages[index]);
        return index;
      }
      startTransition(target, source || "program");
      return index;
    }

    function next(source) {
      return goTo(intentIndex() + 1, source || "program");
    }

    function prev(source) {
      return goTo(intentIndex() - 1, source || "program");
    }

    function current() {
      return index;
    }

    function isTransitioning() {
      return Boolean(anim);
    }

    function refresh() {
      if (anim) finishTransition(true);
      measure();
      pages.forEach(function (page) {
        setPanelWidth(page, stageWidth);
        page.element.scrollLeft = 0;
      });
      if (!anim) layoutSingle(pages[index]);
      if (viewport) viewport.scrollLeft = 0;
      stage.scrollLeft = 0;
      updateChrome(pages[index]);
    }

    /* ---------------- 输入接管 ---------------- */

    function onTabClick(event) {
      var btn = event.target.closest && event.target.closest(".tab");
      if (!btn || !tabbar || !tabbar.contains(btn)) return;
      var group = Number(btn.dataset.group);
      var activePage = pages[index];
      if (activePage && activePage.group === group) return;
      goTo(groupFirstIndex(group), "tab");
    }

    function onSubbarClick(event) {
      var btn = event.target.closest && event.target.closest(".sub[data-page]");
      if (!btn || !subbar || !subbar.contains(btn)) return;
      var targetIndex = pages.findIndex(function (page) { return page.key === btn.dataset.page; });
      if (targetIndex >= 0) goTo(targetIndex, "subbar");
    }

    function onDotsClick(event) {
      var dot = event.target.closest && event.target.closest("[data-page]");
      if (!dot || !dots || !dots.contains(dot)) return;
      var targetIndex = pages.findIndex(function (page) { return page.key === dot.dataset.page; });
      if (targetIndex >= 0) goTo(targetIndex, "dots");
    }

    function onPrevClick() {
      prev("program");
    }

    function onNextClick() {
      next("program");
    }

    function isEditableTarget(target) {
      if (!target) return false;
      var tag = (target.tagName || "").toLowerCase();
      return tag === "input" || tag === "textarea" || tag === "select" || target.isContentEditable === true;
    }

    function onKeydown(event) {
      if (options.isBlocked && options.isBlocked()) return;
      if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
      if (isEditableTarget(event.target)) return;
      if (event.key === "ArrowRight") {
        event.preventDefault();
        next("keyboard");
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        prev("keyboard");
      }
    }


    function nestedScrollCanConsume(target, panel, deltaX, deltaY) {
      var el = target;
      var horiz = Math.abs(deltaX) >= Math.abs(deltaY);
      while (el && el !== panel) {
        if (el.nodeType === 1) {
          var st = window.getComputedStyle(el);
          if (horiz) {
            var scrollableX = /(auto|scroll)/.test(st.overflowX) && el.scrollWidth > el.clientWidth + 2;
            if (scrollableX) {
              var atLeft = el.scrollLeft <= 0;
              var atRight = el.scrollLeft + el.clientWidth >= el.scrollWidth - 2;
              if ((deltaX > 0 && !atRight) || (deltaX < 0 && !atLeft)) return true;
            }
          } else {
            var scrollableY = /(auto|scroll)/.test(st.overflowY) && el.scrollHeight > el.clientHeight + 2;
            if (scrollableY) {
              var atTop = el.scrollTop <= 0;
              var atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 2;
              if ((deltaY > 0 && !atBottom) || (deltaY < 0 && !atTop)) return true;
            }
          }
        }
        el = el.parentElement;
      }
      return false;
    }
    function onWheel(event) {
      if (options.isBlocked && options.isBlocked()) return;
      /* 仅保留显式横向触控板轻扫切页；彻底取消纵向滚轮到顶/到底自动跳页，避免误触丢阅读上下文 */
      if (Math.abs(event.deltaX) > Math.abs(event.deltaY) * 1.5 && Math.abs(event.deltaX) >= 12) {
        var cur = pages[index];
        if (cur && nestedScrollCanConsume(event.target, cur.element, event.deltaX, event.deltaY)) return;
        event.preventDefault();
        if (Date.now() < wheelLockUntil) return;
        wheelLockUntil = Date.now() + WHEEL_LOCK_HORIZONTAL;
        var horizontal = intentIndex();
        if (event.deltaX > 0) goTo(horizontal + 1, "wheel");
        else goTo(horizontal - 1, "wheel");
      }
    }

    /* ---------------- 拖拽：最近 6 点速度采样，一次手势最多一页 ---------------- */

    function dragTargetIndex(sign) {
      var from = pages[index];
      if (!from) return -1;
      var candidate = from.index + sign;
      return candidate >= 0 && candidate < pages.length ? candidate : -1;
    }

    function interactiveTarget(node) {
      if (!node || !node.closest) return false;
      return Boolean(
        node.closest(
          "button, a, input, textarea, select, label, [contenteditable], [role='button'], #subbar, " +
          "pre, code, table, td, th, .log-view, .chat-messages, .bubble, .growth-layer-body, .reading-value, .card p, .card li, dl"
        )
      );
    }

    function dragLayoutStart(state) {
      var from = pages[index];
      var sign = state.dx < 0 ? 1 : -1;
      var targetIndex = dragTargetIndex(sign);
      if (targetIndex < 0) return false;
      var to = pages[targetIndex];
      measure();
      pages.forEach(function (page) {
        if (page.index !== from.index && page.index !== to.index) {
          setClipWidth(page, 0);
          setHidden(page, true);
        } else {
          setPanelWidth(page, stageWidth);
          page.element.scrollLeft = 0;
        }
      });
      setHidden(from, false);
      setHidden(to, false);
      state.from = from;
      state.to = to;
      state.sign = sign;
      if (viewport) viewport.scrollLeft = 0;
      stage.scrollLeft = 0;
      return true;
    }

    function dragLayoutApply(state) {
      var width = stageWidth || measure();
      /* 只有继续向外的位移才掀开下一页；反向拖回会收回 */
      var open = clamp(-state.dx * state.sign, 0, width);
      setClipWidth(state.from, width - open);
      setClipWidth(state.to, open);
    }

    function outwardDistance(state) {
      return Math.max(0, -state.dx * state.sign);
    }

    function sampledVelocity(samples) {
      if (samples.length < 2) return 0;
      var first = samples[0];
      var last = samples[samples.length - 1];
      var span = last.t - first.t;
      if (span <= 0) return 0;
      return (last.x - first.x) / span;
    }

    function onPointerDown(event) {
      if (anim || drag || event.button !== 0 || event.isPrimary === false) return;
      if (!viewport || !viewport.contains(event.target)) return;
      /* 仅对触控手势启用横向拖拽翻页，桌面鼠标拖选文本不再被翻页劫持 */
      if (event.pointerType === "mouse") return;
      if (interactiveTarget(event.target)) return;
      var sel = window.getSelection && window.getSelection();
      if (sel && sel.toString().length > 0) return;
      drag = {
        id: event.pointerId,
        x0: event.clientX,
        y0: event.clientY,
        dx: 0,
        active: false,
        from: null,
        to: null,
        sign: 0,
        samples: [{ t: performance.now(), x: event.clientX }]
      };
    }

    function onPointerMove(event) {
      if (!drag || event.pointerId !== drag.id) return;
      var dx = event.clientX - drag.x0;
      var dy = event.clientY - drag.y0;
      if (!drag.active) {
        if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > DRAG_SLOP) {
          drag = null;
          return;
        }
        if (Math.abs(dx) < DRAG_SLOP) return;
        drag.dx = dx;
        if (!dragLayoutStart(drag)) {
          drag = null;
          return;
        }
        drag.active = true;
        document.body.classList.add("dragging-track");
        /* 横滑起手前可能已拖出一段选区，激活手势时清掉，避免留下半截高亮 */
        var selection = window.getSelection && window.getSelection();
        if (selection && selection.rangeCount) selection.removeAllRanges();
      }
      event.preventDefault();
      drag.dx = dx;
      drag.samples.push({ t: performance.now(), x: event.clientX });
      while (drag.samples.length > DRAG_SAMPLES) drag.samples.shift();
      dragLayoutApply(drag);
    }

    function onPointerUp(event) {
      if (!drag || event.pointerId !== drag.id) return;
      var state = drag;
      drag = null;
      document.body.classList.remove("dragging-track");
      if (!state.active) return;
      var width = stageWidth || measure();
      var distance = outwardDistance(state);
      var velocity = sampledVelocity(state.samples);
      /* 速度只认继续向外的那一下；反向甩回是撤销意图 */
      var outward = velocity * state.sign < 0;
      var committed =
        distance >= Math.min(140, width * DRAG_DISTANCE_RATIO) ||
        (outward && Math.abs(velocity) > DRAG_VELOCITY);
      var progress = width > 0 ? clamp(distance / width, 0, 1) : 0;
      if (committed) {
        startTransition(state.to.index, "drag", progress);
      } else {
        snapBack(state.from, state.to, progress);
      }
    }

    function onPointerCancel(event) {
      if (!drag || event.pointerId !== drag.id) return;
      var state = drag;
      drag = null;
      document.body.classList.remove("dragging-track");
      if (!state.active) return;
      var width = stageWidth || measure();
      snapBack(state.from, state.to, width > 0 ? clamp(outwardDistance(state) / width, 0, 1) : 0);
    }

    function onSelectStart(event) {
      /* 只有真正横滑手势激活时才禁选；普通正文拖选、双击选词照常 */
      if (drag && drag.active) event.preventDefault();
    }

    function onDotsKeydown(event) {
      var dot = event.target.closest && event.target.closest("[data-page]");
      if (!dot || !dots || !dots.contains(dot)) return;
      if (event.key !== "Enter" && event.key !== " " && event.key !== "Spacebar") return;
      event.preventDefault();
      var targetIndex = pages.findIndex(function (page) { return page.key === dot.dataset.page; });
      if (targetIndex >= 0) goTo(targetIndex, "dots");
    }

    function onResize() {
      refresh();
    }

    if (tabbar) tabbar.addEventListener("click", onTabClick);
    if (subbar) subbar.addEventListener("click", onSubbarClick);
    if (dots) {
      dots.addEventListener("click", onDotsClick);
      dots.addEventListener("keydown", onDotsKeydown);
    }
    if (prevBtn) prevBtn.addEventListener("click", onPrevClick);
    if (nextBtn) nextBtn.addEventListener("click", onNextClick);
    document.addEventListener("keydown", onKeydown);
    if (viewport) {
      viewport.addEventListener("wheel", onWheel, { passive: false });
      viewport.addEventListener("pointerdown", onPointerDown);
      window.addEventListener("pointermove", onPointerMove, { passive: false });
      window.addEventListener("pointerup", onPointerUp);
      window.addEventListener("pointercancel", onPointerCancel);
    }
    document.addEventListener("selectstart", onSelectStart);
    window.addEventListener("resize", onResize);

    /* ---------------- 初始化 ---------------- */

    buildDots();
    measure();
    pages.forEach(function (page) {
      setPanelWidth(page, stageWidth);
    });
    layoutSingle(pages[0]);
    activate(pages[0], "program");
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(moveFill).catch(function () {});
    }

    return {
      goTo: goTo,
      next: next,
      prev: prev,
      current: current,
      refresh: refresh,
      isTransitioning: isTransitioning
    };
  }

  window.BHNav = {
    create: create,
    DURATION_CROSS_GROUP: DURATION_CROSS_GROUP,
    DURATION_SAME_GROUP: DURATION_SAME_GROUP
  };
})();
