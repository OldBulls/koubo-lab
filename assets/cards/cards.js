/* ==========================================================================
   口播工坊 · 卡片排版自适应  assets/cards/cards.js
   在截图前于页面内完成两件事：
     1) 中文按「词」折行：用 Intl.Segmenter 切词，每个词包一层 .w（nowrap），
        标点收敛到相邻词，绝不在词中间断行。
     2) 字号自适应：带 data-fit 的元素二分逼近最大可用字号，满足
        data-max-lines / data-min-size / data-max-height；仍溢出才兜底截断。
   结果写到 window.__fits = {ready, overflow:[...]}，selftest 会读它做验收。
   ========================================================================== */
(function () {
  "use strict";

  var OPENERS = "（《「『“‘【〔([{<〈";
  var CLOSERS = "，。、；：？！）》」』”’】〕…—,.;:!?%)]}>〉·:";

  function escapeNeeded(ch) { return CLOSERS.indexOf(ch) >= 0; }

  function segment(text) {
    var parts;
    if (typeof Intl !== "undefined" && Intl.Segmenter) {
      try {
        var seg = new Intl.Segmenter("zh-CN", { granularity: "word" });
        parts = [];
        var it = seg.segment(text);
        for (var s of it) parts.push(s.segment);
      } catch (e) { parts = null; }
    }
    if (!parts) {
      // 兜底：标点断句
      parts = text.match(/[^，。！？；：、]{0,12}[，。！？；：、]?/g) || [text];
    }
    // 标点收敛：尾巴紧贴前一个词，开引号紧贴后一个词
    var out = [];
    for (var i = 0; i < parts.length; i++) {
      var p = parts[i];
      if (!p) continue;
      if (/^\s+$/.test(p)) { out.push(p); continue; }
      var prev = out.length ? out[out.length - 1] : null;
      var closed = prev && !/^\s+$/.test(prev) && escapeNeeded(p[0]);
      var opened = prev && OPENERS.indexOf(prev[prev.length - 1]) >= 0;
      if (prev && (closed || opened)) out[out.length - 1] = prev + p;
      else out.push(p);
    }
    return out;
  }

  function wrapNode(node) {
    var text = node.nodeValue;
    if (!text || !text.trim()) return;
    var parts = segment(text);
    var frag = document.createDocumentFragment();
    for (var i = 0; i < parts.length; i++) {
      var p = parts[i];
      if (!p) continue;
      if (/^\s+$/.test(p)) { frag.appendChild(document.createTextNode(" ")); continue; }
      var span = document.createElement("span");
      span.className = "w";
      span.textContent = p;
      frag.appendChild(span);
    }
    node.parentNode.replaceChild(frag, node);
  }

  function wrapAll() {
    var roots = document.querySelectorAll("[data-wrap]");
    for (var r = 0; r < roots.length; r++) {
      // 高亮词组（.hl）整体不折行：先把它的内容包成一个 nowrap 词块
      var hls = roots[r].querySelectorAll(".hl");
      for (var h = 0; h < hls.length; h++) {
        if (hls[h].querySelector(":scope > .w--hl")) continue;
        var wrap = document.createElement("span");
        wrap.className = "w w--hl";
        while (hls[h].firstChild) wrap.appendChild(hls[h].firstChild);
        hls[h].appendChild(wrap);
      }
      var walker = document.createTreeWalker(roots[r], NodeFilter.SHOW_TEXT, {
        acceptNode: function (n) {
          if (!n.nodeValue || !n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
          var p = n.parentNode;
          if (p && p.classList && (p.classList.contains("w") || p.classList.contains("w--hl"))) return NodeFilter.FILTER_REJECT;
          return NodeFilter.FILTER_ACCEPT;
        }
      });
      var nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      for (var i = 0; i < nodes.length; i++) wrapNode(nodes[i]);
    }
  }

  function lineCount(el) {
    var range = document.createRange();
    range.selectNodeContents(el);
    var rects = range.getClientRects();
    var tops = [];
    for (var i = 0; i < rects.length; i++) {
      var r = rects[i];
      if (r.width < 0.4 && r.height < 0.4) continue;
      var t = Math.round(r.top * 2) / 2;
      if (tops.indexOf(t) < 0) tops.push(t);
    }
    return Math.max(1, tops.length);
  }

  function fits(el, opts) {
    if (el.scrollWidth > el.clientWidth + 1) return false;
    if (opts.maxLines && lineCount(el) > opts.maxLines) return false;
    if (opts.maxHeight && el.getBoundingClientRect().height > opts.maxHeight + 0.6) return false;
    return true;
  }

  // 「宽度填充」：给 metric 的巨数字 / bignum-bg 的巨字用。
  // 在 [min-size, max-size] 里二分找「内容宽度最接近 target 且不超过它」的字号，
  // 目标宽度 = 卡片内容宽 × data-fit-w（metric = .62，即数字占卡片 62% 宽）。
  // 用 Range 量内容宽（元素本身可能是 flex 容器、宽度铺满父级，量 box 没有意义）。
  function contentWidth(el) {
    var range = document.createRange();
    range.selectNodeContents(el);
    var rect = range.getBoundingClientRect();
    return rect.width || 0;
  }

  // 设计尺度：cards.py 把 width/880 写进 --s，所有 data-min-size 也跟着它缩放，
  // 否则 1240 宽时还按 880 的绝对 px 兜底，字号就不再和宽度成比例了。
  function designScale() {
    var v = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--s"));
    return v > 0 ? v : 1;
  }

  // data-min-em = 名义字号的百分比（跟宽度天然成比例，新模板优先用它）
  function minSizeOf(el, nominal) {
    var em = parseFloat(el.dataset.minEm || "0") || 0;
    if (em > 0) return Math.max(10, nominal * em);
    var raw = parseFloat(el.dataset.minSize || "0") || 0;
    if (raw > 0) return raw * designScale();
    return 16 * designScale();
  }

  function fitWidthOne(el) {
    var ratio = parseFloat(el.dataset.fitW || "0");
    if (!(ratio > 0)) return;
    var card = el.closest(".card") || document.body;
    var cs = getComputedStyle(card);
    var inner = card.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
    if (!(inner > 0)) return;
    var target = inner * Math.min(1, ratio);
    var nominal = parseFloat(getComputedStyle(el).fontSize) || 32;
    var min = minSizeOf(el, nominal);
    var max = (parseFloat(el.dataset.maxSize || "0") || nominal * 1.9) * designScale();
    if (max < min) max = min;
    function widthAt(size) {
      el.style.fontSize = size + "px";
      return contentWidth(el);
    }
    if (widthAt(min) >= target) return;      // 最小号都塞不下，交给后面的降字号逻辑
    var lo = min, hi = max, best = min;
    for (var guard = 0; guard < 16 && hi - lo > 0.5; guard++) {
      var mid = (lo + hi) / 2;
      if (widthAt(mid) <= target) { best = mid; lo = mid; } else { hi = mid; }
    }
    el.style.fontSize = best + "px";
    el.dataset.fitWUsed = best.toFixed(1);
  }

  function fitOne(el) {
    var nominal0 = parseFloat(getComputedStyle(el).fontSize) || 32;
    var opts = {
      maxLines: parseInt(el.dataset.maxLines || "0", 10) || 0,
      minSize: minSizeOf(el, nominal0),
      maxHeight: (parseFloat(el.dataset.maxHeight || "0") || 0) * designScale()
    };
    var nominal = nominal0;
    if (el.dataset.fitW) fitWidthOne(el);
    var base = parseFloat(getComputedStyle(el).fontSize) || nominal;
    if (opts.minSize > base) opts.minSize = base;
    if (!fits(el, opts)) {
      var lo = opts.minSize, hi = base, best = opts.minSize;
      el.style.fontSize = lo + "px";
      if (fits(el, opts)) {
        for (var guard = 0; guard < 18 && hi - lo > 0.5; guard++) {
          var mid = (lo + hi) / 2;
          el.style.fontSize = mid + "px";
          if (fits(el, opts)) { best = mid; lo = mid; } else { hi = mid; }
        }
        el.style.fontSize = best + "px";
      }
    }
    if (!fits(el, opts)) {
      // 极端兜底：允许硬断行 + 行数截断（宁可少字，不出画、不压字）
      el.style.wordBreak = "break-all";
      el.classList.add("is-clamped");
      if (opts.maxLines) el.style.setProperty("--clamp", String(opts.maxLines));
      el.dataset.overflow = "clamped";
    }
    var finalSize = parseFloat(el.style.fontSize) || base;
    el.dataset.fitted = finalSize.toFixed(1);
    // 相对「CSS 名义字号」的压缩比例：1 = 完全没缩，越小越接近溢出
    el.dataset.squeeze = (finalSize / (nominal || base)).toFixed(3);
  }

  // 全场最狠的一次压缩（自检用它排序「哪种卡最容易溢出」）
  function worstSqueeze() {
    var els = document.querySelectorAll("[data-fit]");
    var worst = 1;
    for (var i = 0; i < els.length; i++) {
      var s = parseFloat(els[i].dataset.squeeze || "1");
      if (s < worst) worst = s;
    }
    return worst;
  }

  function fitAll() {
    var els = document.querySelectorAll("[data-fit]");
    for (var i = 0; i < els.length; i++) fitOne(els[i]);
  }

  function checkOverflow() {
    var bad = [];
    var cards = document.querySelectorAll(".card");
    for (var c = 0; c < cards.length; c++) {
      var card = cards[c];
      var box = card.getBoundingClientRect();
      if (card.scrollWidth > card.clientWidth + 1) bad.push("card:scrollX");
      var inner = card.querySelectorAll("[data-fit]");
      for (var i = 0; i < inner.length; i++) {
        var el = inner[i];
        var r = el.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        if (r.right > box.right + 1.5 || r.left < box.left - 1.5) {
          bad.push((el.className || el.tagName) + ":x");
        }
        if (r.bottom > box.bottom + 1.5 && !card.classList.contains("bare")) {
          bad.push((el.className || el.tagName) + ":y");
        }
        if (el.dataset.overflow) bad.push((el.className || el.tagName) + ":clamped");
      }
    }
    return bad;
  }

  // headless Chrome 里 requestAnimationFrame 不保证触发，所以全部用同步布局 +
  // 显式字体加载；布局是同步的（getBoundingClientRect 会强制排版），不需要等帧。
  async function loadFonts() {
    if (!document.fonts) return;
    var specs = [];
    var els = document.querySelectorAll(
      ".h1, .kp-text, .stat-value, .term-line, .q-text, .kicker, .cta-text, .warn-text, "
      + ".ch-title, .bul-text, .step-text, .lt-name, .m-value, .m-label, .tl-text, .tl-time, "
      + ".pc-item, .my-wrong-text, .my-right-text, .df-term, .df-text, .fl-text, .tc-word, "
      + ".bn-main, .bn-sub, .t-en, .ch-sub, .ch-count, "
      + ".nh-num, .nh-label, .sm-text, .ck-text, .sp-num, .qc-text, .qc-name, .tk-word");
    for (var i = 0; i < els.length; i++) {
      var cs = getComputedStyle(els[i]);
      var first = (cs.fontFamily || "").split(",")[0].replace(/["']/g, "").trim();
      if (first) specs.push(cs.fontWeight + " " + cs.fontSize + " \"" + first + "\"");
    }
    try {
      await Promise.all(specs.slice(0, 24).map(function (s) { return document.fonts.load(s).catch(function () {}); }));
      await document.fonts.ready;
    } catch (e) { /* 字体加载失败就用回退字体，不阻塞出图 */ }
  }

  // ---- 几何探针：把「行 / 数字块」的盒位置落到 <html data-geom>，cards.py 的
  //      自检用它量"点亮的是哪一行""数字槽漂没漂"。两个后端都能读到：
  //      CDP 读 documentElement.dataset.geom，chrome-cli 走 --dump-dom 的 data-geom。
  //      offsetLeft/offsetTop **不含 transform**，所以"当前条左移"不会污染这份几何；
  //      多帧之间它必须完全一样 —— 这就是"布局不因 active 变化而移动"的硬证据。
  var GEOM_SEL = {
    steps: ".tpl-steps .step",
    bullets: ".tpl-bullets .bul-item",
    timeline: ".tpl-timeline .tl-item",
    flow: ".tpl-flow .fl-node",
    proscons: ".tpl-proscons .pc-item",
    checklist: ".tpl-checklist .ck-item",
    stat: ".tpl-stat .stat-item .num",
    metric: ".tpl-metric .m-num",
    "number-hero": ".tpl-number-hero .nh-val",
    "stat-pair": ".tpl-stat-pair .sp-val"
  };

  function relBox(el) {
    var x = 0, y = 0, n = el;
    while (n && n !== document.body) { x += n.offsetLeft; y += n.offsetTop; n = n.offsetParent; }
    return { x: x, y: y, w: el.offsetWidth, h: el.offsetHeight, cls: String(el.className || ""),
             tb: textBox(el) };
  }

  // 元素内容的「渲染文本框」（Range 实测）：数字滚动时，槽位 / 单位的文本框必须一动不动，
  // 而墨迹 bbox 会因为字形侧边距（"1" 比 "0" 窄）天然有差异 —— 两者分开量。
  function textBox(el) {
    try {
      var rg = document.createRange();
      rg.selectNodeContents(el);
      var b = rg.getBoundingClientRect();
      if (!b || (!b.width && !b.height)) return null;
      return { x: Math.round(b.left * 100) / 100, y: Math.round(b.top * 100) / 100,
               w: Math.round(b.width * 100) / 100, h: Math.round(b.height * 100) / 100 };
    } catch (e) { return null; }
  }

  function geom() {
    var tpl = document.documentElement.dataset.tpl || "";
    var out = { tpl: tpl, rows: [] };
    var sel = GEOM_SEL[tpl];
    if (sel) {
      var els = document.querySelectorAll(sel);
      for (var i = 0; i < els.length; i++) out.rows.push(relBox(els[i]));
    }
    // 卡片盒 + 内容盒（所有模板都有）：自检用它们量"留白占比"——
    // (卡高 - 内容高) / 卡高 必须 ≥ 18%（设计准则 3b）。
    // 有没有眉标类元素（kicker / 章节眉标 / 误区 chip / 避坑 label）：
    // 自检用它统计"≤1/3 的卡片才带 kicker"这条设计准则。
    out.kicker = document.querySelectorAll(".kicker, .ch-label, .my-chip, .warn-label").length > 0;
    var card = document.querySelector(".card");
    if (card) {
      out.card = { w: card.offsetWidth, h: card.offsetHeight };
      var top = null, bottom = null, left = null, right = null;
      for (var c = 0; c < card.children.length; c++) {
        var ch = card.children[c];
        if (ch.getAttribute("aria-hidden") === "true") continue;   // 装饰层不算内容
        var r = ch.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        top = top === null ? r.top : Math.min(top, r.top);
        bottom = bottom === null ? r.bottom : Math.max(bottom, r.bottom);
        left = left === null ? r.left : Math.min(left, r.left);
        right = right === null ? r.right : Math.max(right, r.right);
      }
      if (top !== null) {
        var cb = card.getBoundingClientRect();
        out.content = { top: top - cb.top, bottom: cb.bottom - bottom, left: left - cb.left, right: cb.right - right };
      }
    }
    return out;
  }
  window.__geom = geom;

  window.__fits = { ready: false, overflow: [], squeeze: 1 };
  window.__fitNow = function () {
    wrapAll();
    fitAll();
    window.__fits.overflow = checkOverflow();
    window.__fits.squeeze = worstSqueeze();
    window.__fits.ready = true;
  };

  (async function () {
    await loadFonts();
    wrapAll();
    fitAll();
    window.__fits.overflow = checkOverflow();
    window.__fits.squeeze = worstSqueeze();
    window.__fits.ready = true;
    document.documentElement.dataset.ready = "1";
    document.documentElement.dataset.squeeze = String(window.__fits.squeeze);
    // 同时落到 DOM 上：cli 后端没法回读 JS 变量，--dump-dom 能验证"无溢出"
    document.documentElement.dataset.overflow = JSON.stringify(window.__fits.overflow);
    var sizes = [];
    var fits = document.querySelectorAll("[data-fit]");
    for (var i = 0; i < fits.length; i++) sizes.push(fits[i].dataset.fitted || "");
    document.documentElement.dataset.fitlog = sizes.join(",");
    try { document.documentElement.dataset.geom = JSON.stringify(geom()); } catch (e) { /* 几何探针失败不影响出图 */ }
  })();
})();
