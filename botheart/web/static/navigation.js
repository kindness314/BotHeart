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
  var DURATION_CROSS_GROUP = 700;
  var DURATION_SAME_GROUP = 240;
  var WHEEL_LOCK_HORIZONTAL = 600;
  var WHEEL_LOCK_VERTICAL = 760;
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
          label: page.label || page.key || String(index + 1),
          index: index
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

    var index = 0;
    var pending = null;
    var anim = null;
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

    function setHidden(page, hidden) {
      if (hidden) {
        page.clip.setAttribute("aria-hidden", "true");
        page.clip.setAttribute("inert", "");
      } else {
        page.clip.removeAttribute("aria-hidden");
        page.clip.removeAttribute("inert");
      }
      page.clip.classList.toggle("is-hidden", Boolean(hidden));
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
          dot.classList.toggle("on", i === page.index);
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
        .map(function (page) {
          return "<i role='button' tabindex='0' data-page='" + page.key +
            "' data-tab='" + page.key + "' aria-label='" + labelOf(page, page.index) + "'></i>";
        })
        .join("");
    }

    function activate(page, source) {
      index = page.index;
      updateChrome(page);
      onActivate(page.key, page.index, source || "program");
    }

    /* ---------------- 转场 ---------------- */

    function finishTransition() {
      var done = anim;
      anim = null;
      var target = done ? done.to : pages[index];
      layoutSingle(target);
      target.element.scrollLeft = 0;
      if (pending) {
        var queued = pending;
        pending = null;
        if (queued.index !== index) startTransition(queued.index, queued.source);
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
      if (u < 1) {
        anim.raf = window.requestAnimationFrame(step);
        return;
      }
      finishTransition();
    }

    function startTransition(targetIndex, source) {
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
        return;
      }

      setClipWidth(from, stageWidth);
      setClipWidth(to, 0);
      anim = {
        from: from,
        to: to,
        start: performance.now(),
        duration: duration,
        source: source || "program",
        raf: 0
      };
      anim.raf = window.requestAnimationFrame(step);
    }

    function goTo(targetIndex, source) {
      var target = clamp(Math.round(Number(targetIndex) || 0), 0, pages.length - 1);
      if (anim) {
        /* 转场中只记最后一个目标，落定后再开始下一段 */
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
      return goTo(index + 1, source || "program");
    }

    function prev(source) {
      return goTo(index - 1, source || "program");
    }

    function current() {
      return index;
    }

    function isTransitioning() {
      return Boolean(anim);
    }

    function refresh() {
      if (anim) finishTransition();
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

    function onWheel(event) {
      var panel = pages[index] && pages[index].element;
      if (Math.abs(event.deltaX) > Math.abs(event.deltaY) * 1.2) {
        event.preventDefault();
        if (Date.now() < wheelLockUntil) return;
        wheelLockUntil = Date.now() + WHEEL_LOCK_HORIZONTAL;
        if (event.deltaX > 0) next("wheel"); else prev("wheel");
        return;
      }
      if (!panel) return;
      var atTop = panel.scrollTop <= 0;
      var atBottom = panel.scrollTop + panel.clientHeight >= panel.scrollHeight - 2;
      if ((event.deltaY > 0 && atBottom) || (event.deltaY < 0 && atTop)) {
        event.preventDefault();
        if (Date.now() < wheelLockUntil) return;
        wheelLockUntil = Date.now() + WHEEL_LOCK_VERTICAL;
        if (event.deltaY > 0) next("wheel"); else prev("wheel");
      }
    }

    function onResize() {
      refresh();
    }

    if (tabbar) tabbar.addEventListener("click", onTabClick);
    if (subbar) subbar.addEventListener("click", onSubbarClick);
    if (dots) dots.addEventListener("click", onDotsClick);
    if (prevBtn) prevBtn.addEventListener("click", onPrevClick);
    if (nextBtn) nextBtn.addEventListener("click", onNextClick);
    document.addEventListener("keydown", onKeydown);
    if (viewport) viewport.addEventListener("wheel", onWheel, { passive: false });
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
