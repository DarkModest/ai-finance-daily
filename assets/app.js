(function () {
  'use strict';

  /* ---------- 主题切换 ---------- */
  var root = document.documentElement;
  var themeBtn = document.getElementById('themeToggle');
  var themeLabel = document.getElementById('themeLabel');

  /* ---------- 吸顶目录高度 → CSS 变量（锚点不被遮挡） ---------- */
  function syncTocHeight() {
    var toc = document.querySelector('.toc');
    var h = toc ? Math.round(toc.getBoundingClientRect().height) : 0;
    root.style.setProperty('--toc-h', h + 'px');
  }
  syncTocHeight();
  window.addEventListener('resize', syncTocHeight);
  window.addEventListener('load', syncTocHeight);
  if (window.ResizeObserver) {
    var tocEl = document.querySelector('.toc');
    if (tocEl) { try { new ResizeObserver(syncTocHeight).observe(tocEl); } catch (e) {} }
  }

  function readStoredTheme() {
    try { return localStorage.getItem('afd-theme'); } catch (e) { return null; }
  }
  function storeTheme(t) {
    try { localStorage.setItem('afd-theme', t); } catch (e) { /* file:// safe */ }
  }
  function applyTheme(t) {
    var theme = t === 'dark' ? 'dark' : 'light';
    root.setAttribute('data-theme', theme);
    if (themeLabel && themeBtn) {
      var dark = theme === 'dark';
      themeLabel.textContent = dark ? '切换浅色' : '切换深色';
      themeBtn.setAttribute('aria-label', dark ? '切换为浅色主题' : '切换为深色主题');
    }
  }
  applyTheme(readStoredTheme() || 'light');
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      applyTheme(next);
      storeTheme(next);
    });
  }

  /* ---------- 折叠清单 ---------- */
  var accBtns = Array.prototype.slice.call(document.querySelectorAll('.acc-btn'));
  function setAccordion(btn, open) {
    var panel = document.getElementById(btn.getAttribute('aria-controls'));
    var sign = btn.querySelector('.acc-sign');
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (panel) panel.hidden = !open;
    if (sign) sign.textContent = open ? '−' : '+';
  }
  accBtns.forEach(function (btn) {
    btn.addEventListener('click', function () {
      setAccordion(btn, btn.getAttribute('aria-expanded') !== 'true');
    });
  });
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
  Array.prototype.forEach.call(document.querySelectorAll('[data-goto]'), function (a) {
    a.addEventListener('click', function () {
      var id = a.getAttribute('data-goto');
      var tgt = document.getElementById(id);
      if (!tgt) return;
      var btn = tgt.classList && tgt.classList.contains('acc-btn') ? tgt : null;
      if (!btn) {
        var panel = tgt.closest ? tgt.closest('.acc-panel') : null;
        if (panel) btn = document.querySelector('.acc-btn[aria-controls="' + panel.id + '"]');
      }
      if (btn) setAccordion(btn, true);
      setTimeout(function () { tgt.scrollIntoView({ behavior: 'smooth', block: 'center' }); }, 40);
    });
  });

  /* ---------- 365 天归档搜筛（内联 + HTTP 异步兼容） ---------- */
  var arcList = document.getElementById('arcList');
  if (!arcList) return;

  var EDITIONS = {
    morning: { label: '早刊', time: '08:15' },
    evening: { label: '晚刊', time: '17:30' },
    single: { label: '单刊', time: '18:00' }
  };
  var WATCH = ['半导体', '光伏', '创新药', '券商'];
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

  function readHash() {
    var h = (window.location.hash || '').replace(/^#/, '');
    if (!h || h.indexOf('=') === -1) return;
    h.split('&').forEach(function (pair) {
      var idx = pair.indexOf('=');
      if (idx < 0) return;
      var k = decodeURIComponent(pair.slice(0, idx));
      var v = decodeURIComponent(pair.slice(idx + 1));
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
    return '<li><article class="arc-row">' +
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
      rsBody.innerHTML = '<span class="rs-tag">当前筛选</span><span>无匹配期次</span>';
      if (rsPrev) rsPrev.disabled = true;
      if (rsNext) rsNext.disabled = true;
      return;
    }
    var item = findEntry(state.selectedId) || list[0];
    state.selectedId = item.id;
    var idx = -1;
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === item.id) { idx = i; break; }
    }
    var info = EDITIONS[item.edition] || { label: item.edition, time: item.slot };
    var href = basePrefix + item.url + 'index.html';
    rsBody.innerHTML =
      '<span class="rs-tag">当前选中</span>' +
      '<strong>' + escapeHtml(item.date + ' ' + item.weekday + ' ' + info.label + ' ' + (item.slot || info.time)) + '</strong>' +
      '<span>' + escapeHtml(item.headline || item.title) + '</span>' +
      '<a class="rs-open" href="' + escapeHtml(href) + '">打开本期 ↗</a>';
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
    if (arcPager) arcPager.hidden = filtered.length === 0;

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
      if (pgInfo) pgInfo.textContent = '第 ' + (start + 1) + '–' + end + ' 日，共 ' + groups.length + ' 日 / ' + filtered.length + ' 期，第 ' + state.page + '/' + totalPages + ' 页';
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
    renderAll();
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
    if (idx < 0) return;
    var ni = idx + dir;
    if (ni < 0 || ni >= list.length) return;
    state.selectedId = list[ni].id;
    renderAll();
  }
  if (rsPrev) rsPrev.addEventListener('click', function () { stepIssue(-1); });
  if (rsNext) rsNext.addEventListener('click', function () { stepIssue(1); });

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && arcSearch && document.activeElement === arcSearch && arcSearch.value) {
      arcSearch.value = '';
      state.q = '';
      state.page = 1;
      syncClear();
      writeHash();
      renderAll();
    }
  });

  /* Prefer inline JSON (works under file:// without CORS); refresh via fetch only over http(s) */
  var inlineData = loadInlineArchive();
  if (inlineData) {
    hydrate(inlineData);
  } else if (window.location.protocol === 'http:' || window.location.protocol === 'https:') {
    fetch(basePrefix + 'archive/index.json')
      .then(function (r) { return r.json(); })
      .then(hydrate)
      .catch(function () {});
  }
})();
