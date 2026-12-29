(function () {
  'use strict';

  var root = document.documentElement;

  /* ---------- 吸顶目录高度 → CSS 变量（锚点不被遮挡） ---------- */
  function syncTocHeight() {
    var toc = document.querySelector('.toc');
    var h = toc ? Math.round(toc.getBoundingClientRect().height) : 0;
    root.style.setProperty('--toc-h', h + 'px');
  }
  syncTocHeight();
  window.addEventListener('resize', syncTocHeight, { passive: true });
  window.addEventListener('load', syncTocHeight);
  if (window.ResizeObserver) {
    var tocEl = document.querySelector('.toc');
    if (tocEl) { try { new ResizeObserver(syncTocHeight).observe(tocEl); } catch (e) {} }
  }

  /* ---------- 主题切换（三态：跟随系统 / 浅色 / 深色） ---------- */
  var themeBtn = document.getElementById('themeToggle');
  var themeLabel = document.getElementById('themeLabel');
  var themeMeta = document.querySelector('meta[name="theme-color"]');
  var themeMql = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var THEME_MODES = ['system', 'light', 'dark'];
  var THEME_TEXT = { system: '跟随系统', light: '浅色', dark: '深色' };
  var THEME_ICON = { system: '◐', light: '☀', dark: '☾' };
  var THEME_COLOR = { light: '#f4f1ea', dark: '#141618' };

  function readThemeMode() {
    var m;
    try { m = localStorage.getItem('afd-theme'); } catch (e) { m = null; }
    return (m === 'light' || m === 'dark') ? m : 'system';
  }
  function storeThemeMode(mode) {
    try { localStorage.setItem('afd-theme', mode); } catch (e) { /* file:// safe */ }
  }
  function effectiveTheme(mode) {
    if (mode === 'light' || mode === 'dark') return mode;
    return (themeMql && themeMql.matches) ? 'dark' : 'light';
  }
  function renderTheme(mode) {
    var eff = effectiveTheme(mode);
    root.setAttribute('data-theme', eff);
    root.setAttribute('data-theme-mode', mode);
    if (themeMeta) themeMeta.setAttribute('content', THEME_COLOR[eff] || '#f4f1ea');
    if (themeBtn && themeLabel) {
      var idx = THEME_MODES.indexOf(mode);
      var next = THEME_MODES[(idx + 1) % THEME_MODES.length];
      themeLabel.textContent = THEME_TEXT[mode];
      var icon = themeBtn.querySelector('.th-ico');
      if (icon) icon.textContent = THEME_ICON[mode];
      themeBtn.setAttribute('data-theme-mode', mode);
      themeBtn.setAttribute('title', '主题：' + THEME_TEXT[mode]);
      themeBtn.setAttribute('aria-label', '主题：' + THEME_TEXT[mode] + '（点击切换到' + THEME_TEXT[next] + '）');
    }
  }
  function setThemeMode(mode) {
    renderTheme(mode);
    storeThemeMode(mode);
  }
  var currentThemeMode = readThemeMode();
  renderTheme(currentThemeMode);
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      var idx = THEME_MODES.indexOf(currentThemeMode);
      currentThemeMode = THEME_MODES[(idx + 1) % THEME_MODES.length];
      setThemeMode(currentThemeMode);
    });
  }
  if (themeMql) {
    var onSchemeChange = function () {
      if (currentThemeMode === 'system') renderTheme('system');
    };
    if (themeMql.addEventListener) themeMql.addEventListener('change', onSchemeChange);
    else if (themeMql.addListener) themeMql.addListener(onSchemeChange);
  }

  /* ---------- 折叠清单 ---------- */
  var accBtns = Array.prototype.slice.call(document.querySelectorAll('.acc-btn'));
  function setAccordion(btn, open) {
    var panel = document.getElementById(btn.getAttribute('aria-controls'));
    var sign = btn.querySelector('.acc-sign');
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (panel) panel.hidden = !open;
    if (sign) sign.textContent = open ? '−' : '+';
    var masterLbl = btn.querySelector('.wire-master-label');
    if (masterLbl) masterLbl.textContent = open ? '收起全量快讯' : '展开全量快讯';
    var group = btn.closest ? btn.closest('.wire-block, .acc-group') : null;
    if (group) group.classList.toggle('is-open', !!open);
  }
  accBtns.forEach(function (btn) {
    var g0 = btn.closest ? btn.closest('.wire-block, .acc-group') : null;
    if (g0) g0.classList.toggle('is-open', btn.getAttribute('aria-expanded') === 'true');
    btn.addEventListener('click', function () {
      setAccordion(btn, btn.getAttribute('aria-expanded') !== 'true');
    });
  });
  var wireMasterBtn = document.getElementById('wireMasterBtn');
  if (wireMasterBtn) {
    wireMasterBtn.addEventListener('click', function () {
      setAccordion(wireMasterBtn, wireMasterBtn.getAttribute('aria-expanded') !== 'true');
    });
  }
  var expandAll = document.getElementById('expandAll');
  var collapseAll = document.getElementById('collapseAll');
  if (expandAll) {
    expandAll.addEventListener('click', function () {
      accBtns.forEach(function (btn) { setAccordion(btn, true); });
    });
  }
  if (collapseAll) {
    collapseAll.addEventListener('click', function () {
      accBtns.forEach(function (btn) { setAccordion(btn, false); });
    });
  }

  /* ---------- 锚点联动自动展开 ---------- */
  function scrollToEl(el, offsetCenter) {
    if (!el) return;
    var toc = document.querySelector('.toc');
    var offset = (toc ? toc.getBoundingClientRect().height : 0) + 14;
    var rect = el.getBoundingClientRect();
    var targetY = window.scrollY + rect.top - offset;
    if (offsetCenter) {
      targetY = window.scrollY + rect.top - offset - Math.max(0, (window.innerHeight - offset - rect.height) / 2);
    }
    window.scrollTo(0, Math.max(0, Math.round(targetY)));
  }

  Array.prototype.forEach.call(document.querySelectorAll('[data-goto]'), function (a) {
    a.addEventListener('click', function (e) {
      var id = a.getAttribute('data-goto');
      var tgt = document.getElementById(id);
      if (!tgt) return;
      e.preventDefault();
      var btn = tgt.classList && tgt.classList.contains('acc-btn') ? tgt : null;
      if (!btn) {
        var panel = tgt.closest ? tgt.closest('.acc-panel') : null;
        if (panel) btn = document.querySelector('.acc-btn[aria-controls="' + panel.id + '"]');
      }
      var masterPanel = tgt.closest ? tgt.closest('.wire-master-panel') : null;
      if (masterPanel) {
        var masterBtn = document.getElementById('wireMasterBtn');
        if (masterBtn) setAccordion(masterBtn, true);
      }
      if (btn) setAccordion(btn, true);
      setTimeout(function () { scrollToEl(btn || tgt, false); }, 30);
    });
  });

  /* ---------- 目录点击：精准锚点定位（避开吸顶导航，不依赖平滑滚动时序） ---------- */
  Array.prototype.forEach.call(document.querySelectorAll('.toc a[href^="#"]'), function (link) {
    link.addEventListener('click', function (e) {
      var id = (link.getAttribute('href') || '').slice(1);
      var sec = document.getElementById(id);
      if (!sec) return;
      e.preventDefault();
      syncTocHeight();
      var toc = document.querySelector('.toc');
      var tocH = toc ? toc.getBoundingClientRect().height : 0;
      var y = window.scrollY + sec.getBoundingClientRect().top - tocH - 12;
      window.scrollTo(0, Math.max(0, Math.round(y)));
      try { window.history.replaceState(null, '', '#' + id); } catch (err) {}
    });
  });

  /* ---------- 目录当前章节高亮 ---------- */
  (function initScrollSpy() {
    var tocLinks = Array.prototype.slice.call(document.querySelectorAll('.toc a[href^="#"]'));
    if (!tocLinks.length) return;
    var targets = tocLinks.map(function (a) {
      var id = (a.getAttribute('href') || '').slice(1);
      return { link: a, sec: document.getElementById(id) };
    }).filter(function (t) { return !!t.sec; });
    if (!targets.length) return;
    var ticking = false;
    function update() {
      ticking = false;
      var line = (parseInt(getComputedStyle(root).getPropertyValue('--toc-h'), 10) || 0) + 40;
      var current = targets[0];
      for (var i = 0; i < targets.length; i++) {
        if (targets[i].sec.getBoundingClientRect().top <= line) current = targets[i];
      }
      targets.forEach(function (t) {
        var on = t === current;
        t.link.classList.toggle('is-current', on);
        if (on) t.link.setAttribute('aria-current', 'location');
        else t.link.removeAttribute('aria-current');
      });
    }
    window.addEventListener('scroll', function () {
      if (!ticking) { ticking = true; requestAnimationFrame(update); }
    }, { passive: true });
    update();
  })();

  /* ---------- 04 全量快讯：搜索 + 分组筛选（1516 条） ---------- */
  (function initWireFilter() {
    var wireSearch = document.getElementById('wireSearch');
    var wireBar = document.getElementById('wireFilters');
    var wireCount = document.getElementById('wireCount');
    var wireClear = document.getElementById('wireClear');
    if (!wireSearch && !wireBar) return;

    var groups = [];
    var total = 0;
    var seen = [];
    var candidates = document.querySelectorAll('.acc-btn[aria-controls]');
    Array.prototype.forEach.call(candidates, function (btn) {
      var id = btn.getAttribute('aria-controls');
      var panel = document.getElementById(id);
      if (!panel || seen.indexOf(panel) !== -1) return;
      if (!panel.querySelector('.wire-item') && !/acc-|wire/.test(id || '')) return;
      if (id.indexOf('arc-') === 0) return;
      seen.push(panel);
      var cat = panel.getAttribute('data-cat-group') || (id.indexOf('acc-') === 0 ? id.slice(4) : id);
      var entry = { panel: panel, btn: btn, cat: cat, items: [], visible: 0, total: 0 };
      Array.prototype.forEach.call(panel.querySelectorAll('.wire-item'), function (el) {
        var srcEl = el.querySelector ? (el.querySelector('.w-src-name') || el.querySelector('.wire-src')) : null;
        var dataSrc = el.getAttribute('data-source');
        var dataWatch = el.getAttribute('data-watch');
        var rec = {
          el: el,
          g: entry,
          text: (el.textContent || '').toLowerCase(),
          watch: dataWatch !== null ? dataWatch === '1' : (el.textContent || '').indexOf('★关注') !== -1,
          src: dataSrc !== null ? dataSrc : (srcEl ? (srcEl.textContent || '').trim() : ''),
          tier: el.getAttribute('data-tier') || ''
        };
        entry.items.push(rec);
      });
      entry.total = entry.items.length;
      total += entry.total;
      groups.push(entry);
    });

    var wireSource = document.getElementById('wireSource');
    var wireMatchCount = document.getElementById('wireMatchCount');
    var state = { q: '', cat: 'all', watchOnly: false, source: 'all' };
    var wasFiltering = false;
    var defaultOpenCats = {};
    groups.forEach(function (g) {
      if (g.btn && g.btn.getAttribute('aria-expanded') === 'true') defaultOpenCats[g.cat] = true;
    });

    function setPills() {
      if (wireBar) {
        Array.prototype.forEach.call(wireBar.querySelectorAll('.wire-pill'), function (pill) {
          var on = pill.getAttribute('data-cat') === state.cat;
          pill.classList.toggle('is-active', on);
          pill.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
        Array.prototype.forEach.call(wireBar.querySelectorAll('.wire-chip'), function (chip) {
          var mode = chip.getAttribute('data-wire-filter') || chip.getAttribute('data-cat') || 'all';
          var on;
          if (mode === 'watch' || mode === 'badge') on = state.watchOnly;
          else if (mode === 'all' && chip.getAttribute('data-wire-filter')) on = !state.watchOnly;
          else on = mode === state.cat;
          chip.classList.toggle('is-active', on);
          chip.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
      }
      if (wireClear) wireClear.hidden = !(state.q.trim() || state.cat !== 'all' || state.watchOnly || state.source !== 'all');
    }

    function applyFilter() {
      var q = state.q.trim().toLowerCase();
      var src = (state.source || 'all').toLowerCase();
      var filtering = q !== '' || state.cat !== 'all' || state.watchOnly || src !== 'all';
      var prevWasFiltering = wasFiltering;
      wasFiltering = filtering;
      var tokens = q ? q.split(/\s+/).filter(Boolean) : [];
      var totalHits = 0;
      groups.forEach(function (g) {
        var catOn = state.cat === 'all' || state.cat === g.cat;
        var hits = 0;
        if (!filtering) {
          g.items.forEach(function (rec) { rec.el.hidden = false; });
          g.visible = g.total;
          if (prevWasFiltering && g.btn) setAccordion(g.btn, !!defaultOpenCats[g.cat]);
          hits = g.total;
        } else {
          g.items.forEach(function (rec) {
            if (!catOn || (state.watchOnly && !rec.watch)) { rec.el.hidden = true; return; }
            var ok = tokens.every(function (tk) { return rec.text.indexOf(tk) !== -1; });
            if (ok && src !== 'all') ok = rec.src.trim().toLowerCase() === src;
            rec.el.hidden = !ok;
            if (ok) hits += 1;
          });
          g.visible = hits;
          if (g.btn) setAccordion(g.btn, catOn && hits > 0);
        }
        if (g.panel.parentElement) g.panel.parentElement.setAttribute('data-visible', String(hits));
        totalHits += hits;
      });
      setPills();
      var countText = filtering
        ? '筛选出 ' + totalHits.toLocaleString('zh-CN') + ' / ' + total.toLocaleString('zh-CN') + ' 条'
        : '共 ' + total.toLocaleString('zh-CN') + ' 条';
      if (wireCount) wireCount.textContent = countText;
      if (wireMatchCount) {
        wireMatchCount.textContent = '命中 ' + totalHits.toLocaleString('zh-CN') + ' / ' + total.toLocaleString('zh-CN') + ' 条';
        wireMatchCount.hidden = !filtering;
      }
    }

    var timer = null;
    if (wireSearch) {
      wireSearch.addEventListener('input', function () {
        clearTimeout(timer);
        timer = setTimeout(function () { state.q = wireSearch.value; applyFilter(); }, 120);
      });
      wireSearch.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && wireSearch.value) {
          wireSearch.value = '';
          state.q = '';
          applyFilter();
        }
      });
    }
    if (wireBar) {
      wireBar.addEventListener('click', function (e) {
        var chip = e.target.closest ? e.target.closest('.wire-chip[data-wire-filter], .wire-chip[data-cat]') : null;
        if (chip) {
          var mode = chip.getAttribute('data-wire-filter') || chip.getAttribute('data-cat') || 'all';
          if (mode === 'watch' || mode === 'badge') state.watchOnly = !state.watchOnly;
          else if (mode === 'all' && chip.hasAttribute('data-wire-filter')) state.watchOnly = false;
          else state.cat = mode;
          applyFilter();
          return;
        }
        var pill = e.target.closest ? e.target.closest('.wire-pill') : null;
        if (!pill) return;
        state.cat = pill.getAttribute('data-cat') || 'all';
        applyFilter();
      });
    }
    if (wireSource) {
      wireSource.addEventListener('change', function () {
        state.source = wireSource.value || 'all';
        applyFilter();
      });
    }
    function resetWire() {
      state.q = '';
      state.cat = 'all';
      state.watchOnly = false;
      state.source = 'all';
      if (wireSearch) wireSearch.value = '';
      if (wireSource) wireSource.value = 'all';
      applyFilter();
    }
    if (wireClear) wireClear.addEventListener('click', resetWire);
    var wireReset = document.getElementById('wireReset');
    if (wireReset) wireReset.addEventListener('click', resetWire);
  })();

  /* ---------- 365 天归档搜筛（内联 + HTTP 异步兼容） ---------- */
  var arcList = document.getElementById('arcList');
  if (!arcList) return;

  var EDITIONS = {
    morning: { label: '早刊', time: '08:15' },
    evening: { label: '晚刊', time: '17:30' },
    single: { label: '单刊', time: '18:00' }
  };
  function loadWatchSectors() {
    var raw = (document.body && document.body.getAttribute('data-watch-sectors')) || '';
    var arr = raw ? raw.split(',').map(function (s) { return s.trim(); }).filter(Boolean) : [];
    if (!arr.length) {
      try {
        var repEl = document.getElementById('report');
        var rep = repEl ? JSON.parse(repEl.textContent) : null;
        var blocks = rep && Array.isArray(rep.blocks) ? rep.blocks : [];
        for (var i = 0; i < blocks.length; i++) {
          if (blocks[i] && blocks[i].type === 'watchlist' && Array.isArray(blocks[i].items)) {
            arr = blocks[i].items.map(function (it) { return it && it.name; }).filter(Boolean);
            break;
          }
        }
      } catch (e) {}
    }
    return arr;
  }
  var WATCH = loadWatchSectors();
  var PAGE_SIZE = 6;
  var basePrefix = root.getAttribute('data-base') || '';

  var arcCount = document.getElementById('arcCount');
  var arcSearch = document.getElementById('arcSearch');
  var arcFilters = document.getElementById('arcFilters');
  var arcEmpty = document.getElementById('arcEmpty');
  var arcClear = document.getElementById('arcClear');
  var arcClearEmpty = document.getElementById('arcClearEmpty');
  var arcPager = document.getElementById('arcPager');
  var pgPrev = document.getElementById('pgPrev');
  var pgNext = document.getElementById('pgNext');
  var pgNums = document.getElementById('pgNums');
  var pgInfo = document.getElementById('pgInfo');
  var rsBody = document.getElementById('rsBody');
  var rsPrev = document.getElementById('rsPrev');
  var rsNext = document.getElementById('rsNext');
  var rsStrip = document.getElementById('rsStrip') || (rsBody ? rsBody.parentElement : null);

  var ALIASES = {};
  var ENTRIES = [];
  var DAYS = [];
  var state = {
    q: '',
    sector: 'all',
    edition: 'all',
    page: 1,
    selectedId: null
  };

  function escapeHtml(s) {
    return String(s || '').replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function loadInlineArchive() {
    var el = document.getElementById('archive-data');
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }

  function groupByDay(entries) {
    var map = {};
    var order = [];
    entries.forEach(function (e) {
      if (!map[e.date]) {
        map[e.date] = { date: e.date, weekday: e.weekday || '', items: [] };
        order.push(map[e.date]);
      }
      map[e.date].items.push(e);
    });
    return order;
  }

  function hydrate(data) {
    if (!data || !Array.isArray(data.entries)) return;
    ALIASES = data.aliases || {};
    ENTRIES = data.entries.map(function (e) {
      var secs = Array.isArray(e.sectors) ? e.sectors : [];
      return {
        id: e.id,
        date: e.date,
        weekday: e.weekday || '',
        edition: e.edition,
        slot: e.slot || (EDITIONS[e.edition] ? EDITIONS[e.edition].time : ''),
        url: e.url || ('issues/' + e.date.replace(/-/g, '/') + '/' + e.edition + '/'),
        title: e.title || e.headline || e.id,
        headline: e.headline || '',
        sectors: secs,
        _hay: [e.date, e.weekday || '', e.title || '', e.headline || '', secs.join(' ')].join(' ').toLowerCase()
      };
    });
    DAYS = groupByDay(ENTRIES);
    if (!state.selectedId && ENTRIES.length > 0) {
      state.selectedId = ENTRIES[0].id;
    }
    readHash();
    syncChips();
    syncClear();
    renderAll();
  }

  function safeDecodeUri(s) {
    try { return decodeURIComponent(s); } catch (e) { return ''; }
  }

  function readHash() {
    var h = (window.location.hash || '').replace(/^#/, '');
    if (!h || h.indexOf('=') === -1) return;
    h.split('&').forEach(function (pair) {
      var idx = pair.indexOf('=');
      if (idx < 0) return;
      var k = safeDecodeUri(pair.slice(0, idx));
      var v = safeDecodeUri(pair.slice(idx + 1));
      if (k === 'q') { state.q = v; if (arcSearch) arcSearch.value = v; }
      if (k === 'sector') state.sector = v || 'all';
      if (k === 'edition') state.edition = v || 'all';
    });
  }

  function writeHash() {
    var parts = [];
    if (state.q.trim()) parts.push('q=' + encodeURIComponent(state.q.trim()));
    if (state.sector !== 'all') parts.push('sector=' + encodeURIComponent(state.sector));
    if (state.edition !== 'all') parts.push('edition=' + encodeURIComponent(state.edition));
    try {
      if (parts.length) {
        window.history.replaceState(null, '', '#' + parts.join('&'));
      } else if (window.location.hash.indexOf('=') !== -1) {
        window.history.replaceState(null, '', window.location.pathname + window.location.search);
      }
    } catch (e) { /* file:// safe */ }
  }

  function isFiltered() {
    return state.q.trim() !== '' || state.sector !== 'all' || state.edition !== 'all';
  }
  function syncClear() {
    if (arcClear) arcClear.hidden = !isFiltered();
  }
  function syncChips() {
    if (!arcFilters) return;
    Array.prototype.forEach.call(arcFilters.querySelectorAll('.chip'), function (chip) {
      var g = chip.getAttribute('data-group');
      var v = chip.getAttribute('data-value');
      var active = (g === 'sector' && state.sector === v) || (g === 'edition' && state.edition === v);
      chip.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  function expandAlias(token) {
    return ALIASES[token] || token;
  }

  function getFiltered() {
    var rawQ = state.q.trim().toLowerCase();
    var tokens = rawQ ? rawQ.split(/\s+/).filter(Boolean) : [];
    var out = ENTRIES.filter(function (e) {
      if (state.edition !== 'all' && e.edition !== state.edition) return false;
      if (state.sector !== 'all') {
        var matched = e.sectors.some(function (s) {
          return s === state.sector || expandAlias(s) === state.sector || s.indexOf(state.sector) !== -1;
        });
        if (!matched) return false;
      }
      if (tokens.length) {
        for (var i = 0; i < tokens.length; i++) {
          var tk = tokens[i];
          var alt = String(expandAlias(tk)).toLowerCase();
          if (e._hay.indexOf(tk) === -1 && e._hay.indexOf(alt) === -1) return false;
        }
      }
      return true;
    });
    if (tokens.length) {
      out.sort(function (a, b) {
        function score(it) {
          var s = 0;
          var t = it.title.toLowerCase();
          var h = it.headline.toLowerCase();
          var sec = it.sectors.join(' ').toLowerCase();
          tokens.forEach(function (tk) {
            if (t.indexOf(tk) !== -1) s += 3;
            if (sec.indexOf(tk) !== -1) s += 2;
            if (h.indexOf(tk) !== -1) s += 1;
          });
          return s;
        }
        return score(b) - score(a) || (b.date > a.date ? 1 : b.date < a.date ? -1 : 0);
      });
    }
    return out;
  }

  function rowHTML(dayGroup) {
    var parts = dayGroup.date.split('-');
    var y = parts[0], m = parts[1], d = parts[2];
    var lead = dayGroup.items[0];
    var selectedDay = dayGroup.items.some(function (it) { return it.id === state.selectedId; });
    var seenTags = {};
    var tags = [];
    dayGroup.items.forEach(function (it) {
      it.sectors.forEach(function (t) {
        if (!seenTags[t]) { seenTags[t] = 1; tags.push(t); }
      });
    });
    var tagHtml = tags.map(function (t) {
      return '<span class="tag' + (WATCH.indexOf(t) !== -1 ? ' is-watch' : '') + '">' + escapeHtml(t) + '</span>';
    }).join('');
    var edsHtml = dayGroup.items.map(function (it) {
      var info = EDITIONS[it.edition] || { label: it.edition, time: it.slot };
      var active = state.selectedId === it.id;
      return '<button type="button" class="ed" data-issue-id="' + escapeHtml(it.id) + '" aria-pressed="' + (active ? 'true' : 'false') + '">' +
        escapeHtml(info.label) + ' <span class="ed-t">' + escapeHtml(it.slot || info.time) + '</span></button>';
    }).join('');
    return '<li><article class="arc-row' + (selectedDay ? ' is-selected' : '') + '">' +
      '<div class="arc-date" aria-hidden="true"><span class="arc-day">' + escapeHtml(d) + '</span><span class="arc-meta">' + escapeHtml(y + '.' + m) + '<br>' + escapeHtml(dayGroup.weekday) + '</span></div>' +
      '<div class="arc-main">' +
        '<h3><button type="button" class="arc-title" data-issue-id="' + escapeHtml(lead.id) + '">' + escapeHtml(lead.title) + '</button></h3>' +
        '<p class="arc-tags"><span class="sr-only">' + escapeHtml(dayGroup.date + ' ' + dayGroup.weekday) + '</span>' + tagHtml + '</p>' +
      '</div>' +
      '<div class="arc-eds" role="group" aria-label="' + escapeHtml(dayGroup.date) + ' 可选刊次">' + edsHtml + '</div>' +
    '</article></li>';
  }

  function findEntry(id) {
    for (var i = 0; i < ENTRIES.length; i++) {
      if (ENTRIES[i].id === id) return ENTRIES[i];
    }
    return null;
  }

  function renderReader() {
    if (!rsBody) return;
    var list = getFiltered();
    if (!list.length) {
      rsBody.innerHTML = '<span class="rs-tag">当前筛选</span><span>无匹配期次，请调整关键词或行业筛选。</span>';
      if (rsPrev) rsPrev.disabled = true;
      if (rsNext) rsNext.disabled = true;
      return;
    }
    var item = findEntry(state.selectedId) || list[0];
    var inList = list.some(function (x) { return x.id === item.id; });
    if (!inList) item = list[0];
    state.selectedId = item.id;
    var idx = -1;
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === item.id) { idx = i; break; }
    }
    var info = EDITIONS[item.edition] || { label: item.edition, time: item.slot };
    var itemUrl = String(item.url || '');
    var safeUrl = /^issues\/\d{4}\/\d{2}\/\d{2}\/(morning|evening|single)\/$/.test(itemUrl) ? itemUrl : '';
    var href = safeUrl ? basePrefix + safeUrl + 'index.html' : '';
    var openHtml = href ? '<a class="rs-open" href="' + escapeHtml(href) + '">打开本期 ↗</a>' : '';
    rsBody.innerHTML =
      '<span class="rs-tag">当前选中</span>' +
      '<strong class="rs-when">' + escapeHtml(item.date + ' ' + item.weekday + ' · ' + info.label + ' ' + (item.slot || info.time)) + '</strong>' +
      '<span class="rs-headline">' + escapeHtml(item.headline || item.title) + '</span>' +
      openHtml;
    if (rsPrev) rsPrev.disabled = idx <= 0;
    if (rsNext) rsNext.disabled = idx < 0 || idx >= list.length - 1;
  }

  function renderArchive() {
    var filtered = getFiltered();
    var groups = groupByDay(filtered);
    var totalPages = Math.max(1, Math.ceil(groups.length / PAGE_SIZE));
    state.page = Math.min(Math.max(1, state.page), totalPages);
    var start = (state.page - 1) * PAGE_SIZE;
    var rows = groups.slice(start, start + PAGE_SIZE);

    if (arcCount) arcCount.textContent = '共 ' + filtered.length + ' 期';
    arcList.innerHTML = rows.map(rowHTML).join('');
    if (arcEmpty) arcEmpty.hidden = filtered.length !== 0;
    if (arcPager) arcPager.hidden = filtered.length === 0 || totalPages <= 1;

    if (pgPrev) pgPrev.disabled = state.page <= 1;
    if (pgNext) pgNext.disabled = state.page >= totalPages;

    if (!filtered.length) {
      if (pgNums) pgNums.innerHTML = '';
      if (pgInfo) pgInfo.textContent = '';
    } else {
      var win = 2;
      var pages = [];
      for (var p = 1; p <= totalPages; p++) {
        if (p === 1 || p === totalPages || (p >= state.page - win && p <= state.page + win)) pages.push(p);
      }
      var nums = '';
      var prevP = 0;
      for (var k = 0; k < pages.length; k++) {
        var pg = pages[k];
        if (prevP && pg - prevP > 1) nums += '<span class="pg-gap" aria-hidden="true">…</span>';
        nums += '<button type="button" class="pg-num" data-page="' + pg + '"' + (pg === state.page ? ' aria-current="page"' : '') + ' aria-label="第 ' + pg + ' 页">' + pg + '</button>';
        prevP = pg;
      }
      if (pgNums) pgNums.innerHTML = nums;
      var end = Math.min(start + PAGE_SIZE, groups.length);
      if (pgInfo) pgInfo.textContent = '第 ' + (start + 1) + '–' + end + ' 日 · 共 ' + groups.length + ' 日 / ' + filtered.length + ' 期 · 第 ' + state.page + '/' + totalPages + ' 页';
    }
  }

  function renderAll() {
    renderArchive();
    renderReader();
  }

  function resetFilters() {
    state.q = '';
    state.sector = 'all';
    state.edition = 'all';
    state.page = 1;
    if (arcSearch) arcSearch.value = '';
    syncChips();
    syncClear();
    writeHash();
    renderAll();
  }

  var searchTimer = null;
  if (arcSearch) {
    arcSearch.addEventListener('input', function () {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(function () {
        state.q = arcSearch.value;
        state.page = 1;
        syncClear();
        writeHash();
        renderAll();
      }, 120);
    });
    arcSearch.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && arcSearch.value) {
        arcSearch.value = '';
        state.q = '';
        state.page = 1;
        syncClear();
        writeHash();
        renderAll();
      }
    });
  }

  if (arcFilters) {
    arcFilters.addEventListener('click', function (e) {
      var chip = e.target.closest ? e.target.closest('.chip') : null;
      if (!chip) return;
      var group = chip.getAttribute('data-group');
      var value = chip.getAttribute('data-value');
      if (group === 'sector') state.sector = value;
      if (group === 'edition') state.edition = value;
      syncChips();
      state.page = 1;
      syncClear();
      writeHash();
      renderAll();
    });
  }

  arcList.addEventListener('click', function (e) {
    var btn = e.target.closest ? e.target.closest('button[data-issue-id]') : null;
    if (!btn) return;
    state.selectedId = btn.getAttribute('data-issue-id');
    renderArchive();
    renderReader();
  });

  if (arcClear) arcClear.addEventListener('click', resetFilters);
  if (arcClearEmpty) arcClearEmpty.addEventListener('click', resetFilters);

  if (pgPrev) {
    pgPrev.addEventListener('click', function () {
      if (state.page > 1) { state.page -= 1; renderArchive(); }
    });
  }
  if (pgNext) {
    pgNext.addEventListener('click', function () {
      var total = Math.max(1, Math.ceil(groupByDay(getFiltered()).length / PAGE_SIZE));
      if (state.page < total) { state.page += 1; renderArchive(); }
    });
  }
  if (pgNums) {
    pgNums.addEventListener('click', function (e) {
      var btn = e.target.closest ? e.target.closest('.pg-num') : null;
      if (!btn) return;
      state.page = parseInt(btn.getAttribute('data-page'), 10) || 1;
      renderArchive();
    });
  }

  function stepIssue(dir) {
    var list = getFiltered();
    var idx = -1;
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === state.selectedId) { idx = i; break; }
    }
    if (idx < 0 && list.length) idx = 0;
    if (idx < 0) return;
    var ni = idx + dir;
    if (ni < 0 || ni >= list.length) return;
    state.selectedId = list[ni].id;
    renderAll();
  }
  if (rsPrev) rsPrev.addEventListener('click', function () { stepIssue(-1); });
  if (rsNext) rsNext.addEventListener('click', function () { stepIssue(1); });

  window.AFDArchive = { reload: hydrate, reset: resetFilters };
  var inlineData = loadInlineArchive();
  if (inlineData) {
    hydrate(inlineData);
  } else if (window.location.protocol === 'http:' || window.location.protocol === 'https:') {
    fetch(basePrefix + 'archive/index.json')
      .then(function (r) { return r.json(); })
      .then(hydrate)
      .catch(function () {});
  }

  /* ---------- 顶部行情速览带：自动横向无缝滚动 + 无障碍降级 ---------- */
  (function () {
    var scroller = document.querySelector('.tape-scroll');
    if (!scroller) return;
    var tapeWrap = scroller.parentElement;
    var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    function syncTapeMask() {
      if (scroller.getAttribute('data-marquee') === '1') return;
      var more = scroller.scrollWidth > scroller.clientWidth + 2 &&
        (scroller.scrollLeft + scroller.clientWidth) < (scroller.scrollWidth - 6);
      var target = (tapeWrap && tapeWrap.classList.contains('tape-wrap')) ? tapeWrap : scroller;
      if (more) target.setAttribute('data-more', '1');
      else target.removeAttribute('data-more');
    }

    function buildMarquee() {
      var items = scroller.querySelectorAll('.ticker-item');
      if (!items.length) return;
      var tpl = scroller.innerHTML;
      scroller.innerHTML = '';
      var track = document.createElement('div');
      track.className = 'tape-track';
      track.innerHTML = tpl;
      scroller.appendChild(track);
      var baseW = track.scrollWidth || track.getBoundingClientRect().width || 1;
      var copies = Math.max(2, Math.ceil((scroller.clientWidth * 2) / baseW) + 1);
      copies = Math.min(copies, 10);
      for (var i = 1; i < copies; i++) {
        var c = track.cloneNode(true);
        c.setAttribute('aria-hidden', 'true');
        scroller.appendChild(c);
      }
      var dur = Math.max(16, Math.round((baseW || 1) / 70)); /* ~70px/s */
      scroller.style.setProperty('--tape-dur', dur + 's');
      scroller.setAttribute('data-marquee', '1');
      if (tapeWrap) tapeWrap.setAttribute('data-marquee', '1');
      scroller.addEventListener('pointerdown', function () { scroller.classList.add('is-paused'); }, { passive: true });
      var resume = function () { scroller.classList.remove('is-paused'); };
      scroller.addEventListener('pointerup', resume, { passive: true });
      scroller.addEventListener('pointercancel', resume, { passive: true });
      scroller.addEventListener('pointerleave', resume, { passive: true });
    }

    if (!reduceMotion) buildMarquee();
    scroller.addEventListener('scroll', syncTapeMask, { passive: true });
    window.addEventListener('resize', syncTapeMask);
    syncTapeMask();
  })();
})();

/* ---------- 交易时段实时行情轮询（60s，独立纯原生 IIFE） ---------- */
(function () {
  'use strict';

  var ENDPOINT = '';
  var BASELINE_URL = '';
  var POLL_MS = 60000;
  var TIMEOUT_MS = 8000;
  var BASELINE_TIMEOUT_MS = 6000;
  var MAX_SAME_TIME_GAP_MINUTES = 15;

  var timer = null;
  var inFlight = false;
  var warned = false;
  var failCount = 0;
  var nextAllowedAt = 0;
  var lastUpdatedTs = null;
  var lastStale = false;
  var baselineData = null;
  var baselineDone = false;
  var baselinePromise = null;
  var lastFallbackActive = false;
  var OFF_WEEKDAYS_BASELINE = ["2025-01-01","2025-01-28","2025-01-29","2025-01-30","2025-01-31","2025-02-03","2025-02-04","2025-04-04","2025-05-01","2025-05-02","2025-05-05","2025-06-02","2025-10-01","2025-10-02","2025-10-03","2025-10-06","2025-10-07","2025-10-08","2026-01-01","2026-01-02","2026-02-16","2026-02-17","2026-02-18","2026-02-19","2026-02-20","2026-02-23","2026-04-06","2026-05-01","2026-05-04","2026-05-05","2026-06-19","2026-09-25","2026-10-01","2026-10-02","2026-10-05","2026-10-06","2026-10-07","2027-01-01","2027-02-05","2027-02-08","2027-02-09","2027-02-10","2027-02-11","2027-02-12","2027-04-05","2027-05-03","2027-05-04","2027-05-05","2027-06-09","2027-09-15","2027-10-01","2027-10-04","2027-10-05","2027-10-06","2027-10-07"];
  var OFF_WEEKDAYS = loadOffWeekdays();
  var lastItems = null;
  var lastTurnover = null;
  var lastBreadth = null;
  var lastMainFlow = null;
  var lastSession = '';
  var hasSnapshot = false;
  var nodes = [];
  var turnoverCard = null;
  var breadthCard = null;
  var mainFlowCard = null;
  var statusEl = null;

  function warnOnce(msg, err) {
    if (warned) return;
    warned = true;
    try {
      if (window.console && typeof window.console.warn === 'function') {
        window.console.warn('[afd-quote] ' + msg, err || '');
      }
    } catch (e) {}
  }

  function loadOffWeekdays() {
    var raw = '';
    try {
      raw = (document.body && document.body.getAttribute('data-off-weekdays')) ||
            (document.documentElement && document.documentElement.getAttribute('data-off-weekdays')) || '';
    } catch (e) { raw = ''; }
    function buildMap(list) {
      var out = {};
      for (var i = 0; i < list.length; i++) {
        if (typeof list[i] === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(list[i])) out[list[i]] = true;
      }
      return out;
    }
    if (!raw) return buildMap(OFF_WEEKDAYS_BASELINE);
    try {
      var arr = JSON.parse(raw);
      if (Array.isArray(arr)) return buildMap(arr);
    } catch (e) {}
    return buildMap(OFF_WEEKDAYS_BASELINE);
  }

  function getShanghaiParts(date) {
    var d = date || new Date();
    try {
      if (typeof Intl !== 'undefined' && Intl.DateTimeFormat) {
        var fmt = new Intl.DateTimeFormat('en-US', {
          timeZone: 'Asia/Shanghai',
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
          weekday: 'short',
          hour: '2-digit',
          minute: '2-digit',
          second: '2-digit',
          hour12: false
        });
        var parts = fmt.formatToParts(d);
        var map = {};
        for (var i = 0; i < parts.length; i++) {
          map[parts[i].type] = parts[i].value;
        }
        var wdMap = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };
        if (map.weekday in wdMap && map.year && map.month && map.day && map.hour !== undefined && map.minute !== undefined && map.second !== undefined) {
          return {
            weekday: wdMap[map.weekday],
            year: parseInt(map.year, 10),
            month: parseInt(map.month, 10),
            day: parseInt(map.day, 10),
            hour: parseInt(map.hour, 10) % 24,
            minute: parseInt(map.minute, 10),
            second: parseInt(map.second, 10)
          };
        }
      }
    } catch (e) {}
    var utc8 = new Date(d.getTime() + 8 * 3600000);
    return {
      weekday: utc8.getUTCDay(),
      year: utc8.getUTCFullYear(),
      month: utc8.getUTCMonth() + 1,
      day: utc8.getUTCDate(),
      hour: utc8.getUTCHours(),
      minute: utc8.getUTCMinutes(),
      second: utc8.getUTCSeconds()
    };
  }

  function isTradingTime(now) {
    var p = getShanghaiParts(now);
    if (p.weekday < 1 || p.weekday > 5) return false;
    if (OFF_WEEKDAYS[p.year + '-' + pad2(p.month) + '-' + pad2(p.day)]) return false;
    var mins = p.hour * 60 + p.minute;
    return (mins >= 570 && mins <= 690) || (mins >= 780 && mins <= 900);
  }

  function pad2(n) {
    return n < 10 ? '0' + n : String(n);
  }

  function formatTime(tsSec) {
    var p = getShanghaiParts(new Date(tsSec * 1000));
    return pad2(p.hour) + ':' + pad2(p.minute) + ':' + pad2(p.second);
  }

  function chgClass(val) {
    if (val > 0) return 'up';
    if (val < 0) return 'down';
    return 'flat';
  }

  function normPctVal(val, digits) {
    var threshold = digits === 1 ? 0.05 : 0.005;
    return Math.abs(val) < threshold ? 0 : val;
  }

  function formatPct(val, digits) {
    var d = digits === undefined ? 2 : digits;
    if (!isFiniteNum(val)) return '—';
    var v = normPctVal(val, d);
    return (v >= 0 ? '+' : '') + v.toFixed(d) + '%';
  }

  function updateNode(el, item) {
    if (!item) return;
    var priceEl = el.querySelector('[data-quote-price]');
    if (priceEl && typeof item.price === 'number' && isFinite(item.price)) {
      priceEl.textContent = item.price.toFixed(2);
    }
    var pctEl = el.querySelector('[data-quote-pct]');
    if (pctEl && typeof item.pct === 'number' && isFinite(item.pct)) {
      var cls = chgClass(item.pct);
      pctEl.classList.remove('up', 'down', 'flat');
      pctEl.classList.add(cls);
      var pctText = formatPct(item.pct);
      if (pctEl.classList.contains('idx-chg') || pctEl.querySelector('.tri')) {
        var tri = document.createElement('span');
        tri.className = 'tri';
        tri.setAttribute('aria-hidden', 'true');
        tri.textContent = item.pct > 0 ? '▲' : (item.pct < 0 ? '▼' : '■');
        pctEl.textContent = '';
        pctEl.appendChild(tri);
        pctEl.appendChild(document.createTextNode(pctText));
      } else {
        pctEl.textContent = pctText;
      }
    }
  }

  function isFiniteNum(v) {
    return typeof v === 'number' && isFinite(v);
  }

  function validHhmm(s) {
    if (typeof s !== 'string' || !/^\d{2}:\d{2}$/.test(s)) return false;
    var hh = parseInt(s.slice(0, 2), 10);
    var mm = parseInt(s.slice(3, 5), 10);
    return hh >= 0 && hh <= 23 && mm >= 0 && mm <= 59;
  }

  function tradingMinuteIndex(hhmm) {
    if (!validHhmm(hhmm)) return null;
    var mins = parseInt(hhmm.slice(0, 2), 10) * 60 + parseInt(hhmm.slice(3, 5), 10);
    if (mins < 570) return null;
    if (mins <= 690) return mins - 570;
    if (mins < 780) return 120;
    if (mins <= 900) return 120 + (mins - 780);
    return 240;
  }

  function getShanghaiHhmm(date) {
    var p = getShanghaiParts(date);
    return pad2(p.hour) + ':' + pad2(p.minute);
  }

  function readDomPositiveNum(el) {
    if (!el || typeof el.textContent !== 'string') return null;
    var m = el.textContent.replace(/,/g, '').match(/(\d+(?:\.\d+)?)/);
    if (!m) return null;
    var n = parseFloat(m[1]);
    return isFiniteNum(n) && n > 0 ? n : null;
  }

  function setTurnoverNote(text, titleText) {
    if (!turnoverCard) return;
    var srcEl = turnoverCard.querySelector('[data-quote-turnover-src]');
    var subEl = turnoverCard.querySelector('[data-quote-turnover-sub]');
    if (srcEl) {
      if (text) {
        srcEl.textContent = ' · ' + text;
        srcEl.hidden = false;
      } else {
        srcEl.textContent = '';
        srcEl.hidden = true;
      }
      if (titleText) srcEl.setAttribute('title', titleText);
      else srcEl.removeAttribute('title');
    }
    if (subEl) {
      if (titleText) subEl.setAttribute('title', titleText);
      else subEl.removeAttribute('title');
    }
  }

  function lookupBaselineSame(baseline, asof) {
    if (!baseline || typeof baseline !== 'object' || !validHhmm(asof)) return null;
    var cum = baseline.cum_yi;
    if (!cum || typeof cum !== 'object') return null;
    var cmpIdx = tradingMinuteIndex(asof);
    var bestKey = null;
    var bestVal = null;
    var keys = Object.keys(cum);
    for (var i = 0; i < keys.length; i++) {
      var k = keys[i];
      var v = cum[k];
      if (!validHhmm(k) || !isFiniteNum(v) || v <= 0) continue;
      if (k <= asof && (bestKey === null || k > bestKey)) {
        bestKey = k;
        bestVal = v;
      }
    }
    if (bestKey === null) return null;
    var candIdx = tradingMinuteIndex(bestKey);
    if (cmpIdx !== null && candIdx !== null && (cmpIdx - candIdx) > MAX_SAME_TIME_GAP_MINUTES) {
      return null;
    }
    return { yest_same_yi: bestVal, asof: bestKey };
  }

  function hasLiveSame(t) {
    return !!(t && isFiniteNum(t.today_yi) && t.today_yi > 0 && isFiniteNum(t.yest_same_yi) && t.yest_same_yi > 0);
  }

  function showTurnoverFallbackDegraded(reason, baseline) {
    if (!turnoverCard) return;
    var todayEl = turnoverCard.querySelector('[data-quote-turnover-today]');
    var hasToday = (lastTurnover && isFiniteNum(lastTurnover.today_yi) && lastTurnover.today_yi > 0) || (readDomPositiveNum(todayEl) !== null);
    var emptyEl = turnoverCard.querySelector('.turnover-empty');
    var prevChgWrap = turnoverCard.querySelector('.turnover-prev-chg');
    var sameWrap = turnoverCard.querySelector('.turnover-same');
    var sepEl = turnoverCard.querySelector('.turnover-sep');
    var chgWrap = turnoverCard.querySelector('.turnover-chg');
    var fullEl = turnoverCard.querySelector('[data-quote-turnover-yest-full]');
    if (fullEl && baseline && isFiniteNum(baseline.full_yi) && baseline.full_yi > 0 && readDomPositiveNum(fullEl) === null) {
      fullEl.textContent = baseline.full_yi.toFixed(1) + ' 亿';
    }
    if (!hasToday) {
      if (emptyEl) { emptyEl.textContent = '—'; emptyEl.hidden = false; }
      setTurnoverNote('', '');
      return;
    }
    var msg = reason === 'quote_unreachable' ? '实时不可达 · 昨日同期暂缺' : '昨日同期暂缺';
    var tip = reason === 'quote_unreachable'
      ? '实时行情接口不可达或超时，未取到昨日同期分钟基准；下方昨日全天仅供参考'
      : '暂无昨日同期分钟基准，下方昨日全天仅供参考';
    if (emptyEl) {
      emptyEl.textContent = msg;
      emptyEl.hidden = false;
    }
    if (prevChgWrap) { prevChgWrap.hidden = true; prevChgWrap.removeAttribute('title'); }
    if (sameWrap) sameWrap.hidden = true;
    if (sepEl) sepEl.hidden = true;
    if (chgWrap) chgWrap.hidden = true;
    setTurnoverNote('', tip);
    lastFallbackActive = true;
  }

  function applyBaselineResult(reason, baseline) {
    if (!turnoverCard || hasLiveSame(lastTurnover)) return;
    var todayEl = turnoverCard.querySelector('[data-quote-turnover-today]');
    var fullEl = turnoverCard.querySelector('[data-quote-turnover-yest-full]');
    var useLiveToday = !!(lastTurnover && isFiniteNum(lastTurnover.today_yi) && lastTurnover.today_yi > 0 && reason === 'quote_missing_same');
    var todayYi = useLiveToday ? lastTurnover.today_yi : readDomPositiveNum(todayEl);
    if (fullEl && baseline && isFiniteNum(baseline.full_yi) && baseline.full_yi > 0 && readDomPositiveNum(fullEl) === null) {
      fullEl.textContent = baseline.full_yi.toFixed(1) + ' 亿';
    }
    if (todayYi === null || !baseline || typeof baseline !== 'object') {
      showTurnoverFallbackDegraded(reason, baseline);
      return;
    }
    var targetAsof = null;
    if (useLiveToday) {
      if (typeof lastTurnover.prev_date === 'string' && lastTurnover.prev_date && baseline.date && lastTurnover.prev_date !== baseline.date) {
        showTurnoverFallbackDegraded(reason, baseline);
        return;
      }
      targetAsof = validHhmm(lastTurnover.asof) ? lastTurnover.asof : getShanghaiHhmm();
    } else if (isFiniteNum(baseline.today_yi) && baseline.today_yi > 0 && Math.abs(todayYi - baseline.today_yi) <= 0.2 && validHhmm(baseline.today_asof)) {
      targetAsof = baseline.today_asof;
    }
    var hit = targetAsof ? lookupBaselineSame(baseline, targetAsof) : null;
    if (!hit) {
      showTurnoverFallbackDegraded(reason, baseline);
      return;
    }
    var chgPct = (todayYi / hit.yest_same_yi - 1) * 100;
    var yestFull = (isFiniteNum(baseline.full_yi) && baseline.full_yi > 0) ? baseline.full_yi : null;
    lastFallbackActive = true;
    updateTurnover({
      today_yi: todayYi,
      yest_same_yi: hit.yest_same_yi,
      chg_pct: chgPct,
      yest_full_yi: yestFull,
      prev_date: typeof baseline.date === 'string' ? baseline.date : null
    }, true);
    var srcDate = typeof baseline.date === 'string' && baseline.date ? baseline.date + ' ' : '';
    setTurnoverNote('静态基准 ' + hit.asof, '来自同域静态基准（' + srcDate + hit.asof + '），非实时通道');
  }

  function loadTurnoverBaseline() {
    if (baselineDone) return Promise.resolve(baselineData);
    if (baselinePromise) return baselinePromise;
    if (!BASELINE_URL || typeof fetch !== 'function') {
      baselineDone = true;
      return Promise.resolve(null);
    }
    var ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    var tid = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, BASELINE_TIMEOUT_MS) : null;
    var opts = { method: 'GET', cache: 'no-cache', credentials: 'same-origin' };
    if (ctrl) opts.signal = ctrl.signal;
    baselinePromise = Promise.resolve(fetch(BASELINE_URL, opts))
      .then(function (res) {
        if (!res || !res.ok) throw new Error('HTTP ' + (res ? res.status : 'err'));
        return res.json();
      })
      .then(function (data) {
        baselineData = (data && typeof data === 'object') ? data : null;
        return baselineData;
      })
      .catch(function () {
        baselineData = null;
        return null;
      })
      .then(function (out) {
        if (tid !== null) clearTimeout(tid);
        baselineDone = true;
        baselinePromise = null;
        return out;
      });
    return baselinePromise;
  }

  function applyTurnoverFallback(reason) {
    if (!turnoverCard || hasLiveSame(lastTurnover)) return;
    if (!BASELINE_URL) {
      showTurnoverFallbackDegraded(reason, null);
      return;
    }
    if (baselineDone) {
      applyBaselineResult(reason, baselineData);
      return;
    }
    loadTurnoverBaseline().then(function (data) {
      applyBaselineResult(reason, data);
    });
  }

  function updateTurnover(t, fromFallback) {
    if (!turnoverCard || !t || typeof t !== 'object') return;

    var todayEl = turnoverCard.querySelector('[data-quote-turnover-today]');
    var hasToday = isFiniteNum(t.today_yi) && t.today_yi > 0;
    if (todayEl) {
      todayEl.textContent = hasToday ? t.today_yi.toFixed(1) : '—';
      var unitEl = todayEl.parentElement ? todayEl.parentElement.querySelector('.unit') : null;
      if (unitEl) unitEl.hidden = !hasToday;
    }

    var hasSame = isFiniteNum(t.yest_same_yi) && t.yest_same_yi > 0;
    var hasChg = isFiniteNum(t.chg_pct);
    var emptyEl = turnoverCard.querySelector('.turnover-empty');
    var prevChgWrap = turnoverCard.querySelector('.turnover-prev-chg');
    var prevChgEl = turnoverCard.querySelector('[data-quote-turnover-prev-chg]');
    var sameWrap = turnoverCard.querySelector('.turnover-same');
    var sepEl = turnoverCard.querySelector('.turnover-sep');
    var chgWrap = turnoverCard.querySelector('.turnover-chg');
    var sameEl = turnoverCard.querySelector('[data-quote-turnover-yest-same]');
    var chgEl = turnoverCard.querySelector('[data-quote-turnover-chg]');

    if (prevChgWrap) prevChgWrap.removeAttribute('title');

    if (hasToday && hasSame) {
      if (!fromFallback) {
        lastFallbackActive = false;
        setTurnoverNote('', '');
      }
      if (emptyEl) emptyEl.hidden = true;
      if (prevChgWrap) prevChgWrap.hidden = true;
      if (sameWrap) sameWrap.hidden = false;
      if (sepEl) sepEl.hidden = false;
      if (chgWrap) chgWrap.hidden = false;
      if (sameEl) sameEl.textContent = t.yest_same_yi.toFixed(1) + ' 亿';
      if (chgEl && chgWrap) {
        chgWrap.classList.remove('up', 'down', 'flat');
        if (hasChg) {
          chgWrap.classList.add(chgClass(normPctVal(t.chg_pct, 2)));
          chgEl.textContent = formatPct(t.chg_pct, 2);
        } else {
          chgWrap.classList.add('flat');
          chgEl.textContent = '—';
        }
      }
    } else if (hasToday) {
      if (emptyEl) {
        emptyEl.textContent = (!fromFallback && BASELINE_URL && baselineDone) ? '昨日同期暂缺' : '昨日同期数据补全中';
        emptyEl.hidden = false;
      }
      if (prevChgWrap) prevChgWrap.hidden = true;
      if (sameWrap) sameWrap.hidden = true;
      if (sepEl) sepEl.hidden = true;
      if (chgWrap) chgWrap.hidden = true;
      if (!fromFallback && BASELINE_URL) applyTurnoverFallback('quote_missing_same');
    } else {
      if (emptyEl) {
        emptyEl.textContent = '—';
        emptyEl.hidden = false;
      }
      if (prevChgWrap) prevChgWrap.hidden = true;
      if (sameWrap) sameWrap.hidden = true;
      if (sepEl) sepEl.hidden = true;
      if (chgWrap) chgWrap.hidden = true;
      if (!fromFallback) setTurnoverNote('', '');
    }

    var hasPrev = isFiniteNum(t.prev_yi) && t.prev_yi > 0;
    var yestFull = (isFiniteNum(t.yest_full_yi) && t.yest_full_yi > 0) ? t.yest_full_yi : (hasPrev ? t.prev_yi : null);
    var fullEl = turnoverCard.querySelector('[data-quote-turnover-yest-full]');
    if (fullEl && (!fromFallback || yestFull !== null)) {
      fullEl.textContent = yestFull !== null ? yestFull.toFixed(1) + ' 亿' : '—';
    }
  }

  function updateBreadth(b) {
    if (!breadthCard || !b || typeof b !== 'object') return;
    if (!isFiniteNum(b.up) || !isFiniteNum(b.flat) || !isFiniteNum(b.down)) return;
    if (b.up < 0 || b.flat < 0 || b.down < 0) return;
    var total = b.up + b.flat + b.down;
    if (!(total > 0)) return;

    var upEl = breadthCard.querySelector('[data-quote-breadth-up]');
    var flatEl = breadthCard.querySelector('[data-quote-breadth-flat]');
    var downEl = breadthCard.querySelector('[data-quote-breadth-down]');
    if (upEl) upEl.textContent = '涨 ' + b.up;
    if (flatEl) flatEl.textContent = '平 ' + b.flat;
    if (downEl) downEl.textContent = '跌 ' + b.down;

    var bar = breadthCard.querySelector('.breadth-bar');
    var foot = breadthCard.querySelector('.breadth-foot');
    var emptyEl = breadthCard.querySelector('[data-quote-breadth-empty]');
    if (bar) {
      bar.hidden = false;
      bar.setAttribute('aria-label', '涨跌家数分布：涨 ' + b.up + '，平 ' + b.flat + '，跌 ' + b.down);
    }
    if (foot) foot.hidden = false;
    if (emptyEl) emptyEl.hidden = true;

    var segUp = breadthCard.querySelector('.seg.up');
    var segFlat = breadthCard.querySelector('.seg.flat');
    var segDown = breadthCard.querySelector('.seg.down');
    if (segUp) segUp.style.width = (b.up / total * 100).toFixed(2) + '%';
    if (segFlat) segFlat.style.width = (b.flat / total * 100).toFixed(2) + '%';
    if (segDown) segDown.style.width = (b.down / total * 100).toFixed(2) + '%';

    var luEl = breadthCard.querySelector('[data-quote-breadth-limit-up]');
    var ldEl = breadthCard.querySelector('[data-quote-breadth-limit-down]');
    if (luEl && isFiniteNum(b.limit_up) && b.limit_up >= 0) luEl.textContent = String(b.limit_up);
    if (ldEl && isFiniteNum(b.limit_down) && b.limit_down >= 0) ldEl.textContent = String(b.limit_down);

    var bStatus = breadthCard.querySelector('[data-quote-breadth-status]');
    if (bStatus) {
      bStatus.classList.remove('is-stale');
      if (b.stale === true) {
        bStatus.textContent = '（延迟）';
        bStatus.classList.add('is-stale');
        bStatus.hidden = false;
      } else {
        bStatus.textContent = '';
        bStatus.hidden = true;
      }
    }
  }

  function updateMainFlow(mf) {
    if (!mainFlowCard || !mf || typeof mf !== 'object') return;

    var valueEl = mainFlowCard.querySelector('[data-quote-main-flow-value]');
    if (valueEl && isFiniteNum(mf.main_net_yi)) {
      var v = Math.abs(mf.main_net_yi) < 0.05 ? 0 : mf.main_net_yi;
      valueEl.classList.remove('up', 'down', 'flat');
      valueEl.classList.add(chgClass(v));
      valueEl.textContent = (v >= 0 ? '+' : '') + v.toFixed(1) + ' 亿';
    }

    var tagEl = mainFlowCard.querySelector('[data-quote-main-flow-tag]');
    if (tagEl && mf.caliber === 'tencent') {
      tagEl.hidden = false;
    }

    var rowEl = mainFlowCard.querySelector('[data-quote-main-flow-row]');
    var staleEl = mainFlowCard.querySelector('[data-quote-main-flow-stale]');
    if (mf.stale === true) {
      mainFlowCard.classList.add('is-stale');
      if (rowEl) rowEl.classList.add('is-stale');
      if (staleEl) staleEl.hidden = false;
    } else {
      mainFlowCard.classList.remove('is-stale');
      if (rowEl) rowEl.classList.remove('is-stale');
      if (staleEl) staleEl.hidden = true;
    }
  }

  function applyVisible() {
    if (lastItems) {
      for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        var code = el.getAttribute('data-quote-code');
        if (code && lastItems[code]) updateNode(el, lastItems[code]);
      }
    }
    if (lastTurnover) updateTurnover(lastTurnover);
    if (lastBreadth) updateBreadth(lastBreadth);
    if (lastMainFlow) updateMainFlow(lastMainFlow);
  }

  function setStatus(payload) {
    if (!statusEl) return;
    if (!payload || typeof payload.ts !== 'number' || !isFinite(payload.ts)) {
      statusEl.textContent = '';
      statusEl.classList.remove('is-stale');
      statusEl.hidden = true;
      return;
    }
    lastStale = !!payload.stale;
    lastSession = typeof payload.session === 'string' ? payload.session : '';
    var txt = '截至 ' + formatTime(payload.ts);
    if (payload.session === 'closed') {
      txt += '（已收盘）';
      statusEl.classList.remove('is-stale');
    } else if (payload.stale) {
      txt += '（延迟）';
      statusEl.classList.add('is-stale');
    } else {
      statusEl.classList.remove('is-stale');
    }
    statusEl.textContent = txt;
    statusEl.hidden = false;
  }

  function markFetchFailure(err) {
    failCount += 1;
    var backoffMs = Math.min(300000, POLL_MS * Math.pow(2, Math.min(failCount, 4)));
    nextAllowedAt = Date.now() + backoffMs;
    warnOnce('实时行情暂不可用，保留静态值', err);
    if (!hasLiveSame(lastTurnover)) {
      applyTurnoverFallback('quote_unreachable');
    }
  }

  function syncOutsideTradingStatus() {
    if (lastUpdatedTs !== null) setStatus({ ts: lastUpdatedTs, stale: lastStale, session: lastSession });
    else setStatus(null);
  }

  function fetchQuotes(forceOnce) {
    if (!ENDPOINT || inFlight || document.hidden) return;
    if (!forceOnce && !isTradingTime()) return;
    if (Date.now() < nextAllowedAt) return;
    if (typeof fetch !== 'function') return;
    inFlight = true;
    var ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    var tid = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, TIMEOUT_MS) : null;
    var opts = { method: 'GET', cache: 'no-store', mode: 'cors', credentials: 'omit' };
    if (ctrl) opts.signal = ctrl.signal;

    try {
      Promise.resolve(fetch(ENDPOINT, opts))
        .then(function (res) {
          if (!res || !res.ok) throw new Error('HTTP ' + (res ? res.status : 'err'));
          return res.json();
        })
        .then(function (data) {
          if (!data || !Array.isArray(data.items)) throw new Error('bad payload');
          var map = Object.create(null);
          for (var i = 0; i < data.items.length; i++) {
            var it = data.items[i];
            if (it && it.code !== undefined && it.code !== null) {
              map[String(it.code)] = it;
            }
          }
          lastItems = map;
          hasSnapshot = true;
          failCount = 0;
          nextAllowedAt = 0;
          if (typeof data.ts === 'number' && isFinite(data.ts)) lastUpdatedTs = data.ts;
          if (data.turnover && typeof data.turnover === 'object') {
            lastTurnover = data.turnover;
          }
          if (data.breadth && typeof data.breadth === 'object') {
            lastBreadth = data.breadth;
          }
          if (data.main_flow && typeof data.main_flow === 'object') {
            lastMainFlow = data.main_flow;
          }
          applyVisible();
          setStatus(data);
        })
        .catch(function (err) {
          markFetchFailure(err);
        })
        .then(function () {
          if (tid !== null) clearTimeout(tid);
          inFlight = false;
        });
    } catch (err) {
      if (tid !== null) clearTimeout(tid);
      inFlight = false;
      markFetchFailure(err);
    }
  }

  function stopTimer() {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  }

  function startTimer() {
    stopTimer();
    if (document.hidden) return;
    timer = setInterval(function () {
      if (document.hidden) { stopTimer(); return; }
      if (!isTradingTime()) { syncOutsideTradingStatus(); return; }
      fetchQuotes();
    }, POLL_MS);
  }

  try {
    nodes = Array.prototype.slice.call(document.querySelectorAll('[data-quote-code]'));
    turnoverCard = document.querySelector('[data-quote-turnover-card]');
    breadthCard = document.querySelector('[data-quote-breadth]');
    mainFlowCard = document.querySelector('[data-quote-main-flow]');
    if (!nodes.length && !turnoverCard && !breadthCard && !mainFlowCard) return;
    statusEl = document.getElementById('quoteLiveStatus');
    ENDPOINT = statusEl ? (statusEl.getAttribute('data-quote-endpoint') || '').trim() : '';
    BASELINE_URL = turnoverCard ? (turnoverCard.getAttribute('data-turnover-baseline') || '').trim() : '';
    if (!ENDPOINT) return;

    if (typeof IntersectionObserver === 'function') {
      var io = new IntersectionObserver(function (entries) {
        for (var i = 0; i < entries.length; i++) {
          var entry = entries[i];
          if (!entry.isIntersecting) continue;
          var el = entry.target;
          if (el === turnoverCard) {
            if (lastTurnover && (!lastFallbackActive || hasLiveSame(lastTurnover))) updateTurnover(lastTurnover);
            continue;
          }
          if (el === breadthCard) {
            if (lastBreadth) updateBreadth(lastBreadth);
            continue;
          }
          if (el === mainFlowCard) {
            if (lastMainFlow) updateMainFlow(lastMainFlow);
            continue;
          }
          if (!lastItems) continue;
          var code = el.getAttribute('data-quote-code');
          if (code && lastItems[code]) updateNode(el, lastItems[code]);
        }
      });
      for (var i = 0; i < nodes.length; i++) io.observe(nodes[i]);
      if (turnoverCard) io.observe(turnoverCard);
      if (breadthCard) io.observe(breadthCard);
      if (mainFlowCard) io.observe(mainFlowCard);
    }

    document.addEventListener('visibilitychange', function () {
      try {
        if (document.hidden) {
          stopTimer();
        } else {
          if (!hasSnapshot) fetchQuotes(true);
          else if (isTradingTime()) fetchQuotes();
          else syncOutsideTradingStatus();
          startTimer();
        }
      } catch (e) {}
    });

    if (!document.hidden) {
      fetchQuotes(true);
      startTimer();
    }
  } catch (err) {
    warnOnce('实时行情初始化失败，保留静态值', err);
  }
})();
