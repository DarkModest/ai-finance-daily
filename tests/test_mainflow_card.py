from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tools.render import build_report_from_data, render_site

ROOT = Path(__file__).resolve().parents[1]


def _bare_render(data: dict, cfg: dict, *, is_latest: bool = True, north_turnover_yi=1249.1) -> str:
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "templates")),
        autoescape=select_autoescape(["html", "xml", "j2"]),
    )
    report = build_report_from_data(data, cfg)
    arc = {"count": 0, "entries": [], "sectors": []}
    ctx = {
        "data": data,
        "report": report,
        "edition_label": "晚报",
        "ov_block": next((b for b in report["blocks"] if b.get("type") == "overview"), {"lede": "", "clues": []}),
        "edit_note": "",
        "news_blocks": [b for b in report["blocks"] if b.get("type") == "news_group"],
        "watchlist_sectors": [],
        "degraded_sources": [],
        "news_rank_fail": {"failed": False, "reason": "", "model": ""},
        "news_sources": [],
        "clean_titles": {},
        "clean_notes": {},
        "overview_indices": [],
        "north_turnover_yi": north_turnover_yi,
        "north_turnover_date": "2026-12-24",
        "off_weekdays_json": "[]",
        "archive_index": arc,
        "filter_sectors": [],
        "report_json": "{}",
        "archive_json": "{}",
        "base_prefix": "",
        "is_latest": is_latest,
    }
    return env.get_template("issue.html.j2").render(**ctx)


def _fund_card(html: str) -> str:
    return '<div class="stat" data-quote-main-flow>' + html.split('<div class="stat" data-quote-main-flow>', 1)[1].split("</aside>", 1)[0]


def test_capital_card_via_render_site(tmp_path, sample_data, cfg):
    d = json.loads(json.dumps(sample_data, ensure_ascii=False))
    d["a_share"]["capital"].update({"main_net_yi": 12.34, "main_net_source": "tencent", "south_net_yi": 88.8})
    d["a_share"]["capital"]["north_turnover_yi"] = 1249.1
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub = tmp_path / "public"
    code, _ = render_site(data_path=df, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0

    html = (pub / "index.html").read_text(encoding="utf-8")
    card = _fund_card(html)
    assert '<div class="stat-k meta">资金</div>' in card
    assert "data-quote-main-flow-row" in card and "data-quote-main-flow-value" in card
    assert "data-quote-main-flow-tag" in card and "腾讯口径" in card
    assert '<dt>北向成交额</dt><dd>1249.1 亿</dd>' in card
    assert card.index("主力净流入") < card.index("北向成交额")
    assert "成交额（非净买入）" not in card and "截至 2026-12-24" not in card
    assert "南向" not in card and "south" not in card.lower()
    assert "data-quote-endpoint" in html

    # 归档页 is_latest=False 不开启实时轮询，但两行结构一致
    issue_date = d["meta"]["issue_date"]
    ed = d["meta"]["edition"]
    y, m, day = issue_date.split("-")
    issue_html = (pub / "issues" / y / m / day / ed / "index.html").read_text(encoding="utf-8")
    icard = _fund_card(issue_html)
    assert icard.index("主力净流入") < icard.index("北向成交额")
    assert "成交额（非净买入）" not in icard
    assert "data-quote-endpoint" not in issue_html


@pytest.mark.parametrize(
    "mny,expected_text,expected_cls,tag_visible",
    [
        (12.34, "+12.3 亿", "up", True),
        (-73.41, "-73.4 亿", "down", True),
        (0.0, "+0.0 亿", "flat", False),
        (-0.01, "+0.0 亿", "flat", True),
        (None, "—", "flat", False),
        (True, "—", "flat", False),
        ("12.3", "—", "flat", False),
        (float("nan"), "—", "flat", False),
        (float("inf"), "—", "flat", False),
    ],
)
def test_capital_card_static_initial_value(sample_data, cfg, mny, expected_text, expected_cls, tag_visible):
    d = json.loads(json.dumps(sample_data, ensure_ascii=False))
    d["a_share"]["capital"]["main_net_yi"] = mny
    if mny == 0.0:
        d["a_share"]["capital"]["main_source"] = None
    else:
        d["a_share"]["capital"]["main_source"] = "tencent" if tag_visible else "eastmoney"
    html = _bare_render(d, cfg)
    card = _fund_card(html)
    assert f'<dd class="{expected_cls}" data-quote-main-flow-value>{expected_text}</dd>' in card
    tag_html = re.search(r"<span[^>]*data-quote-main-flow-tag[^>]*>", card).group(0)
    assert (re.search(r"\shidden\b", tag_html) is None) is tag_visible
    assert '<dt>北向成交额</dt><dd>1249.1 亿</dd>' in card
    assert "成交额（非净买入）" not in card


def test_public_assets_synced_and_stale_css():
    for name in ("app.js", "app.css"):
        assert (ROOT / "public" / "assets" / name).read_bytes() == (ROOT / "assets" / name).read_bytes()
    css = (ROOT / "assets" / "app.css").read_text(encoding="utf-8")
    assert ".main-flow-row.is-stale" in css
    assert "[data-quote-main-flow].is-stale [data-quote-main-flow-tag]{opacity:.8}" in css
    assert "[data-quote-main-flow].is-stale .main-flow-tag" not in css


def test_static_asset_cache_busting_versions(tmp_path, sample_data, cfg):
    import hashlib

    d = json.loads(json.dumps(sample_data, ensure_ascii=False))
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub = tmp_path / "public"
    code, issue_dir = render_site(data_path=df, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0

    css_v = hashlib.sha256((ROOT / "assets" / "app.css").read_bytes()).hexdigest()[:8]
    js_v = hashlib.sha256((ROOT / "assets" / "app.js").read_bytes()).hexdigest()[:8]
    assert re.fullmatch(r"[0-9a-f]{8}", css_v)
    assert re.fullmatch(r"[0-9a-f]{8}", js_v)

    for html_path, prefix in ((pub / "index.html", ""), (issue_dir / "index.html", "../../../../../")):
        html = html_path.read_text(encoding="utf-8")
        assert f'href="{prefix}assets/app.css?v={css_v}"' in html
        assert f'src="{prefix}assets/app.js?v={js_v}"' in html
        assert re.search(r'assets/app\.css\?v=[0-9a-f]{8}', html)
        assert re.search(r'assets/app\.js\?v=[0-9a-f]{8}', html)


MAINFLOW_VM_JS = r"""
const fs = require('fs');
const vm = require('vm');

const appJs = fs.readFileSync(process.env.AFD_APP_JS, 'utf8');
let passed = 0;
const failures = [];
function check(cond, msg) {
  if (cond) { passed += 1; console.log('PASS ' + msg); }
  else { failures.push(msg); console.log('FAIL ' + msg); }
}

function makeEl(tag, attrs = {}, text = '') {
  const classes = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
  const el = {
    tagName: String(tag).toUpperCase(),
    attrs: { ...attrs },
    textContent: text,
    innerHTML: '',
    hidden: false,
    children: [],
    parentElement: null,
    style: { setProperty() {}, width: '' },
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toString() { return Array.from(classes).join(' '); },
    },
    getAttribute(k) { return k in this.attrs ? String(this.attrs[k]) : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; },
    addEventListener() {},
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; },
    getBoundingClientRect() { return { top: 10, bottom: 60, left: 10, right: 220, width: 210, height: 50 }; },
    querySelector(sel) { return this._qs ? (this._qs(sel) || null) : null; },
    querySelectorAll() { return []; },
  };
  return el;
}

async function flushPromises() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

let currentPayload = null;

function createHarness(opts = {}) {
  let now = new Date('2026-12-28T10:00:00+08:00').getTime();
  const intervals = [];
  const timeouts = [];
  const warns = [];
  const errors = [];
  const ioObserved = [];

  class FakeDate extends Date {
    constructor(...args) { if (args.length === 0) super(now); else super(...args); }
    static now() { return now; }
  }

  const valueEl = makeEl('dd', { class: opts.mfInitCls || 'flat', 'data-quote-main-flow-value': '' }, opts.mfInitText || '—');
  const tagEl = makeEl('span', { class: 'tag', 'data-quote-main-flow-tag': '' }, '腾讯口径');
  tagEl.hidden = true;
  const staleEl = makeEl('span', { class: 'main-flow-stale', 'data-quote-main-flow-stale': '' }, '（延迟）');
  staleEl.hidden = true;
  const mainFlowRow = makeEl('div', { class: 'main-flow-row', 'data-quote-main-flow-row': '' });
  const mfMap = {
    '[data-quote-main-flow-value]': valueEl,
    '[data-quote-main-flow-tag]': tagEl,
    '[data-quote-main-flow-stale]': staleEl,
    '[data-quote-main-flow-row]': mainFlowRow,
  };
  mainFlowRow._qs = s => mfMap[s] || null;
  const mainFlowCard = makeEl('div', { class: 'stat', 'data-quote-main-flow': '' });
  mainFlowCard._qs = s => mfMap[s] || null;

  const todayEl = makeEl('span', { 'data-quote-turnover-today': '' }, '12000.0');
  const unitEl = makeEl('span', { class: 'unit' }, '亿');
  const statBig = makeEl('span', { class: 'stat-big' });
  statBig.appendChild(todayEl); statBig.appendChild(unitEl);
  statBig._qs = s => (s === '.unit' ? unitEl : null);
  const turnoverCard = makeEl('div', { class: 'stat stat-turnover', 'data-quote-turnover-card': '' });
  turnoverCard._qs = s => (s === '[data-quote-turnover-today]' ? todayEl : (s === '.unit' ? unitEl : null));

  const priceEl = makeEl('td', { 'data-quote-price': '' }, '3561.27');
  const quoteNode = makeEl('tr', { 'data-quote-code': '000001' });
  quoteNode._qs = s => (s === '[data-quote-price]' ? priceEl : null);

  const statusEl = makeEl('p', { id: 'quoteLiveStatus', 'data-quote-endpoint': 'https://q.darkmodest.dpdns.org/quote' });
  statusEl.hidden = true;
  const bodyEl = makeEl('body', { 'data-off-weekdays': '[]' });

  const doc = {
    hidden: false,
    body: bodyEl,
    documentElement: makeEl('html', {}),
    getElementById(id) { return id === 'quoteLiveStatus' ? statusEl : null; },
    querySelector(sel) {
      if (sel === '[data-quote-main-flow]') return opts.noMainFlowCard ? null : mainFlowCard;
      if (sel === '[data-quote-turnover-card]') return turnoverCard;
      if (sel === '[data-quote-breadth]') return null;
      return null;
    },
    querySelectorAll(sel) { return sel === '[data-quote-code]' ? [quoteNode] : []; },
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return { textContent: t }; },
    addEventListener() {},
  };
  const win = {
    console: { warn(...a) { warns.push(a.join(' ')); }, error(...a) { errors.push(a.join(' ')); }, log() {} },
    innerHeight: 900, innerWidth: 1280, scrollY: 0,
    location: { hash: '', protocol: 'https:', pathname: '/', search: '' },
    addEventListener() {},
    matchMedia() { return { matches: false, addEventListener() {}, addListener() {} }; },
  };
  class FakeIO {
    constructor(cb) { this.cb = cb; }
    observe(el) { ioObserved.push(el); }
    unobserve() {}
    disconnect() {}
  }
  const ctx = {
    window: win, document: doc, Date: FakeDate, Intl, JSON, Math, Promise, Error, Object, Array, String, Number, RegExp,
    parseInt, isFinite, decodeURIComponent, encodeURIComponent, console: win.console,
    getComputedStyle: () => ({ getPropertyValue: () => '56px' }),
    setInterval(fn, ms) { const id = intervals.length + 1; intervals.push({ id, fn, ms, cleared: false }); return id; },
    clearInterval(id) { intervals.forEach(iv => { if (iv.id === id) iv.cleared = true; }); },
    setTimeout(fn, ms) { const id = timeouts.length + 1; timeouts.push({ id, fn, ms, cleared: false }); return id; },
    clearTimeout(id) { timeouts.forEach(t => { if (t.id === id) t.cleared = true; }); },
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    IntersectionObserver: FakeIO,
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(currentPayload) }),
  };
  win.document = doc;
  vm.createContext(ctx);
  let thrown = null;
  try { vm.runInContext(appJs, ctx, { filename: 'assets/app.js' }); } catch (e) { thrown = e; }

  return {
    thrown, intervals, warns, errors, ioObserved, mainFlowCard, mainFlowRow,
    valueEl, tagEl, staleEl, todayEl, priceEl,
    async push(next) {
      currentPayload = next;
      now += 60000;
      intervals.forEach(iv => { if (!iv.cleared) iv.fn(); });
      await flushPromises();
    },
  };
}

(async () => {
  const base = { ts: 1790000000, items: [{ code: '000001', price: 3500.25, pct: 1.23 }], turnover: { today_yi: 8000.0 } };

  // 1. 缺 main_flow 字段：静默跳过，items/turnover 正常更新，初始 — 不补 0
  const h = createHarness();
  await h.push(base);
  check(h.thrown === null && h.warns.length === 0 && h.errors.length === 0, 'missing main_flow no throw/warn/error');
  check(h.valueEl.textContent === '—' && h.tagEl.hidden === true && h.staleEl.hidden === true, 'missing main_flow keeps initial em-dash');
  check(h.todayEl.textContent === '8000.0' && h.priceEl.textContent === '3500.25', 'missing main_flow items and turnover still update');
  const activeIntervals = h.intervals.filter(iv => !iv.cleared);
  check(activeIntervals.length === 1 && activeIntervals[0].ms === 60000, 'single shared 60s timer reused (count=' + activeIntervals.length + ')');
  check(h.ioObserved.includes(h.mainFlowCard), 'mainFlowCard observed by existing IntersectionObserver');

  // 2. 正向 main_flow：+12.3 亿 up + 腾讯口径徽标显示
  await h.push({ ...base, main_flow: { main_net_yi: 12.34, caliber: 'tencent', stale: false } });
  check(h.valueEl.textContent === '+12.3 亿' && h.valueEl.classList.contains('up') && !h.valueEl.classList.contains('down'), 'positive main_net_yi -> +12.3 亿 up');
  check(h.tagEl.hidden === false, 'caliber=tencent shows 腾讯口径 tag');

  // 3. 负向 main_flow：-73.4 亿 down
  await h.push({ ...base, main_flow: { main_net_yi: -73.41, caliber: 'tencent', stale: false } });
  check(h.valueEl.textContent === '-73.4 亿' && h.valueEl.classList.contains('down') && !h.valueEl.classList.contains('up'), 'negative main_net_yi -> -73.4 亿 down');

  // 4. null 值：保留上一有效值 -73.4 亿，绝不写 0 或 NaN
  await h.push({ ...base, main_flow: { main_net_yi: null, caliber: 'tencent', stale: false } });
  check(h.valueEl.textContent === '-73.4 亿' && h.valueEl.classList.contains('down'), 'null main_net_yi keeps previous value');

  // 5. stale=true：保留数值、加 .is-stale 并显示轻量延迟提示；stale=false 后清除
  await h.push({ ...base, main_flow: { main_net_yi: -73.41, caliber: 'tencent', stale: true } });
  check(h.mainFlowCard.classList.contains('is-stale') && h.mainFlowRow.classList.contains('is-stale') && h.staleEl.hidden === false, 'stale=true adds .is-stale and shows hint');
  await h.push({ ...base, main_flow: { main_net_yi: null, stale: true } });
  check(h.valueEl.textContent === '-73.4 亿' && h.staleEl.hidden === false, 'stale=true with null value still keeps snapshot value and stale state');
  await h.push({ ...base, main_flow: { main_net_yi: 0, caliber: 'tencent', stale: false } });
  check(h.valueEl.textContent === '+0.0 亿' && h.valueEl.classList.contains('flat') && !h.mainFlowCard.classList.contains('is-stale') && h.staleEl.hidden === true, 'real 0 renders +0.0 亿 flat and clears stale');

  // 非有限/布尔/字符串值全部忽略
  const keep = '+0.0 亿';
  for (const bad of [null, NaN, Infinity, -Infinity, true, false, '12.3']) {
    await h.push({ ...base, main_flow: { main_net_yi: bad, stale: false } });
    check(h.valueEl.textContent === keep, 'invalid main_net_yi ignored: ' + String(bad));
  }
  // main_flow 非对象 / 缺字段：保留当前值且不报错
  for (const mfPayload of [null, 'bad', 123]) {
    await h.push({ ...base, main_flow: mfPayload });
    check(h.valueEl.textContent === keep, 'non-object main_flow skipped: ' + String(mfPayload));
  }
  await h.push(base);
  check(h.valueEl.textContent === keep && h.todayEl.textContent === '8000.0' && h.warns.length === 0 && h.errors.length === 0, 'missing main_flow after valid values leaves value untouched, no warnings');

  // 初始非腾讯口径静态值 -> 标签初始 hidden 后由 live caliber=tencent 打开（上面已验证）；
  // 无资金卡时向后兼容不报错
  const noCard = createHarness({ noMainFlowCard: true });
  await noCard.push({ ...base, main_flow: { main_net_yi: -5.0, stale: true } });
  check(noCard.thrown === null && noCard.todayEl.textContent === '8000.0' && noCard.warns.length === 0, 'page without main flow card unaffected');

  console.log('SUMMARY passed=' + passed + ' failed=' + failures.length);
  if (failures.length) { console.error(failures.join('\n')); process.exit(1); }
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node required")
def test_live_main_flow_vm_simulation(tmp_path):
    script = tmp_path / "mainflow_probe.js"
    script.write_text(MAINFLOW_VM_JS, encoding="utf-8")
    env = dict(os.environ, AFD_APP_JS=str(ROOT / "assets" / "app.js"))
    proc = subprocess.run([shutil.which("node"), str(script)], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "failed=0" in proc.stdout


CLOSED_QUOTE_VM_JS = r"""
const fs = require('fs');
const vm = require('vm');

const appJs = fs.readFileSync(process.env.AFD_APP_JS, 'utf8');
let passed = 0;
const failures = [];
function check(cond, msg) {
  if (cond) { passed += 1; console.log('PASS ' + msg); }
  else { failures.push(msg); console.log('FAIL ' + msg); }
}

function makeEl(tag, attrs = {}, text = '', offscreen = false) {
  const classes = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
  const el = {
    tagName: String(tag).toUpperCase(),
    attrs: { ...attrs },
    textContent: text,
    innerHTML: '',
    hidden: false,
    children: [],
    parentElement: null,
    style: { setProperty() {}, width: '' },
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
    },
    getAttribute(k) { return k in this.attrs ? String(this.attrs[k]) : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; },
    addEventListener() {},
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; },
    getBoundingClientRect() {
      return offscreen ? { top: 1800, bottom: 1900, left: 10, right: 220, width: 210, height: 100 }
                       : { top: 10, bottom: 60, left: 10, right: 220, width: 210, height: 50 };
    },
    querySelector(sel) { return this._qs ? (this._qs(sel) || null) : null; },
    querySelectorAll() { return []; },
  };
  return el;
}

async function flushPromises() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

function createClosedHarness(opts = {}) {
  let now = new Date(opts.nowIso).getTime();
  const intervals = [];
  const timeouts = [];
  const fetchCalls = [];
  const docListeners = {};
  const offscreen = !!opts.offscreen;

  class FakeDate extends Date {
    constructor(...args) { if (args.length === 0) super(now); else super(...args); }
    static now() { return now; }
  }

  const mk = (tag, attrs, text) => makeEl(tag, attrs, text, offscreen);
  const priceEl = mk('td', { 'data-quote-price': '' }, '3561.27');
  const pctEl = mk('td', { class: 'idx-chg up', 'data-quote-pct': '' }, '▲+0.10%');
  const quoteNode = mk('tr', { 'data-quote-code': '000001' });
  quoteNode._qs = s => (s === '[data-quote-price]' ? priceEl : (s === '[data-quote-pct]' ? pctEl : null));

  const todayEl = mk('span', { 'data-quote-turnover-today': '' }, '5645.3');
  const unitEl = mk('span', { class: 'unit' }, '亿');
  unitEl.parentElement = mk('span', { class: 'stat-big' });
  unitEl.parentElement._qs = s => (s === '.unit' ? unitEl : null);
  const emptyEl = mk('span', { class: 'turnover-empty' }); emptyEl.hidden = true;
  const prevChgWrap = mk('span', { class: 'turnover-prev-chg' }); prevChgWrap.hidden = true;
  const prevChgEl = mk('span', { 'data-quote-turnover-prev-chg': '' });
  const sameWrap = mk('span', { class: 'turnover-same' }); sameWrap.hidden = true;
  const sameEl = mk('span', { 'data-quote-turnover-yest-same': '' }, '—');
  const sepEl = mk('span', { class: 'turnover-sep' }); sepEl.hidden = true;
  const chgWrap = mk('span', { class: 'turnover-chg' }); chgWrap.hidden = true;
  const chgEl = mk('span', { 'data-quote-turnover-chg': '' }, '—');
  const fullEl = mk('span', { 'data-quote-turnover-yest-full': '' }, '12284.3 亿');
  const tMap = {
    '[data-quote-turnover-today]': todayEl,
    '.unit': unitEl,
    '.turnover-empty': emptyEl,
    '.turnover-prev-chg': prevChgWrap,
    '[data-quote-turnover-prev-chg]': prevChgEl,
    '.turnover-same': sameWrap,
    '.turnover-sep': sepEl,
    '.turnover-chg': chgWrap,
    '[data-quote-turnover-yest-same]': sameEl,
    '[data-quote-turnover-chg]': chgEl,
    '[data-quote-turnover-yest-full]': fullEl,
  };
  const turnoverCard = mk('div', { 'data-quote-turnover-card': '' });
  turnoverCard._qs = s => tMap[s] || null;

  const upEl = mk('span', {}, '涨 2533');
  const flatEl = mk('span', {}, '平 244');
  const downEl = mk('span', {}, '跌 2438');
  const bar = mk('div', { class: 'breadth-bar' });
  const foot = mk('div', { class: 'breadth-foot' });
  const bEmpty = mk('div', {}); bEmpty.hidden = true;
  const segUp = mk('div', { class: 'seg up' });
  const segFlat = mk('div', { class: 'seg flat' });
  const segDown = mk('div', { class: 'seg down' });
  const luEl = mk('span', {}, '36');
  const ldEl = mk('span', {}, '37');
  const bStatus = mk('span', {}); bStatus.hidden = true;
  const bMap = {
    '[data-quote-breadth-up]': upEl, '[data-quote-breadth-flat]': flatEl, '[data-quote-breadth-down]': downEl,
    '.breadth-bar': bar, '.breadth-foot': foot, '[data-quote-breadth-empty]': bEmpty,
    '.seg.up': segUp, '.seg.flat': segFlat, '.seg.down': segDown,
    '[data-quote-breadth-limit-up]': luEl, '[data-quote-breadth-limit-down]': ldEl,
    '[data-quote-breadth-status]': bStatus,
  };
  const breadthCard = mk('div', { 'data-quote-breadth': '' });
  breadthCard._qs = s => bMap[s] || null;

  const mfValue = mk('dd', { class: 'flat' }, '—');
  const mfTag = mk('span', { class: 'tag' }, '腾讯口径'); mfTag.hidden = true;
  const mfStale = mk('span', {}, '（延迟）'); mfStale.hidden = true;
  const mfRow = mk('div', { class: 'main-flow-row' });
  const mfMap = {
    '[data-quote-main-flow-value]': mfValue, '[data-quote-main-flow-tag]': mfTag,
    '[data-quote-main-flow-stale]': mfStale, '[data-quote-main-flow-row]': mfRow,
  };
  const mainFlowCard = mk('div', { 'data-quote-main-flow': '' });
  mainFlowCard._qs = s => mfMap[s] || null;

  const statusEl = mk('p', { id: 'quoteLiveStatus', 'data-quote-endpoint': 'https://q.darkmodest.dpdns.org/quote' });
  statusEl.hidden = true;
  const doc = {
    hidden: !!opts.startHidden,
    body: mk('body', {}),
    documentElement: mk('html', {}),
    getElementById(id) { return id === 'quoteLiveStatus' ? statusEl : null; },
    querySelector(sel) {
      if (sel === '[data-quote-turnover-card]') return turnoverCard;
      if (sel === '[data-quote-breadth]') return breadthCard;
      if (sel === '[data-quote-main-flow]') return mainFlowCard;
      return null;
    },
    querySelectorAll(sel) { return sel === '[data-quote-code]' ? [quoteNode] : []; },
    createElement(tag) { return mk(tag, {}); },
    createTextNode(t) { return { textContent: t }; },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  const warns = [];
  const win = {
    console: { warn(...a) { warns.push(a.join(' ')); }, error(...a) { warns.push(a.join(' ')); }, log() {} },
    innerHeight: 900, innerWidth: 1280, scrollY: 0,
    location: { hash: '', protocol: 'https:', pathname: '/', search: '' },
    addEventListener() {},
    matchMedia() { return { matches: false, addEventListener() {}, addListener() {} }; },
  };
  let payloadQueue = opts.payloads || [];
  const ctx = {
    window: win, document: doc, Date: FakeDate, Intl, JSON, Math, Promise, Error, Object, Array, String, Number, RegExp,
    parseInt, isFinite, decodeURIComponent, encodeURIComponent, console: win.console,
    getComputedStyle: () => ({ getPropertyValue: () => '56px' }),
    setInterval(fn, ms) { const id = intervals.length + 1; intervals.push({ id, fn, ms, cleared: false }); return id; },
    clearInterval(id) { intervals.forEach(iv => { if (iv.id === id) iv.cleared = true; }); },
    setTimeout(fn, ms) { const id = timeouts.length + 1; timeouts.push({ id, fn, ms, cleared: false }); return id; },
    clearTimeout(id) { timeouts.forEach(t => { if (t.id === id) t.cleared = true; }); },
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    IntersectionObserver: class { constructor(cb) {} observe() {} unobserve() {} disconnect() {} },
    fetch: (url) => {
      const p = payloadQueue.length > 1 ? payloadQueue.shift() : payloadQueue[0];
      fetchCalls.push({ url, body: p });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(p) });
    },
  };
  win.document = doc;
  vm.createContext(ctx);
  let thrown = null;
  try { vm.runInContext(appJs, ctx, { filename: 'assets/app.js' }); } catch (e) { thrown = e; }

  return {
    thrown, fetchCalls, intervals, warns, statusEl, doc,
    dom: { priceEl, pctEl, todayEl, sameEl, sameWrap, chgEl, upEl, flatEl, downEl, luEl, ldEl, mfValue, mfTag, segUp },
    advance(ms) { now += ms; },
    fireIntervals() { intervals.forEach(iv => { if (!iv.cleared) iv.fn(); }); },
    setHidden(h) { doc.hidden = h; },
    fireDoc(ev) { (docListeners[ev] || []).forEach(fn => fn()); },
  };
}

(async () => {
  const closedPayload = {
    ts: Math.floor(new Date('2026-12-28T15:00:58+08:00').getTime() / 1000),
    session: 'closed', market_open: false, stale: false,
    items: [{ code: '000001', price: 3553.67, pct: -0.11 }],
    turnover: { today_yi: 11346.1, yest_same_yi: 12265.0, chg_pct: -7.49, yest_full_yi: 12265.0 },
    breadth: { up: 2069, flat: 200, down: 3306, limit_up: 54, limit_down: 59, stale: false },
    main_flow: { main_net_yi: -138.33, caliber: 'tencent', stale: false },
  };

  const closedCases = [
    ['15:01 post-close', '2026-12-28T15:01:00+08:00'],
    ['12:00 lunch break', '2026-12-28T12:00:00+08:00'],
    ['09:00 pre-market', '2026-12-28T09:00:00+08:00'],
    ['weekend Sunday', '2026-12-27T10:00:00+08:00'],
    ['holiday', '2026-10-01T10:00:00+08:00'],
  ];
  for (const [label, iso] of closedCases) {
    const h = createClosedHarness({ nowIso: iso, payloads: [closedPayload], offscreen: true });
    await flushPromises();
    check(h.thrown === null && h.warns.length === 0, label + ': no throw/warn (' + h.warns.join(';') + ')');
    check(h.fetchCalls.length === 1, label + ': exactly 1 /quote fetch on init (got ' + h.fetchCalls.length + ')');
    check(h.dom.priceEl.textContent === '3553.67' && h.dom.pctEl.classList.contains('down'), label + ': items updated (incl offscreen)');
    check(h.dom.todayEl.textContent === '11346.1' && h.dom.sameEl.textContent === '12265.0 亿' && h.dom.sameWrap.hidden === false && h.dom.chgEl.textContent === '-7.49%', label + ': turnover updated offscreen');
    check(h.dom.mfValue.textContent === '-138.3 亿' && h.dom.mfValue.classList.contains('down') && h.dom.mfTag.hidden === false, label + ': main_flow updated offscreen');
    check(h.dom.upEl.textContent === '涨 2069' && h.dom.flatEl.textContent === '平 200' && h.dom.downEl.textContent === '跌 3306' && h.dom.luEl.textContent === '54' && h.dom.ldEl.textContent === '59', label + ': breadth updated offscreen');
    check(!h.statusEl.hidden && h.statusEl.textContent === '截至 15:00:58（已收盘）', label + ': status shows 截至 15:00:58（已收盘）, got "' + h.statusEl.textContent + '"');
    for (let i = 0; i < 3; i++) { h.advance(65000); h.fireIntervals(); await flushPromises(); }
    check(h.fetchCalls.length === 1, label + ': zero extra /quote requests after 3 interval ticks (' + h.fetchCalls.length + ')');
    check(h.statusEl.textContent === '截至 15:00:58（已收盘）', label + ': closed status survives interval tick');
  }

  // Trading time 10:00 keeps 60s polling and 截至 HH:MM:SS without 已收盘
  const openPayload = { ...closedPayload, ts: Math.floor(new Date('2026-12-28T10:00:05+08:00').getTime() / 1000), session: 'open', market_open: true };
  const hOpen = createClosedHarness({ nowIso: '2026-12-28T10:00:00+08:00', payloads: [openPayload] });
  await flushPromises();
  check(hOpen.fetchCalls.length === 1 && hOpen.intervals.filter(iv => !iv.cleared && iv.ms === 60000).length === 1, '10:00 trading: 1 initial fetch and 60s timer');
  check(hOpen.statusEl.textContent === '截至 10:00:05' && !hOpen.statusEl.textContent.includes('已收盘'), '10:00 trading: status without 已收盘');
  const nextPayload = { ...openPayload, ts: openPayload.ts + 60 };
  hOpen.advance(60000); hOpen.fireIntervals(); await flushPromises();
  check(hOpen.fetchCalls.length === 2, '10:00 trading: interval tick triggers 2nd fetch');

  // Hidden at load in closed market: 0 at init, 1 on visibilitychange visible, still 1 afterwards
  const hHidden = createClosedHarness({ nowIso: '2026-12-28T15:05:00+08:00', payloads: [closedPayload], startHidden: true });
  await flushPromises();
  check(hHidden.fetchCalls.length === 0, 'hidden at load: 0 fetches before visible');
  hHidden.setHidden(false); hHidden.fireDoc('visibilitychange'); await flushPromises();
  check(hHidden.fetchCalls.length === 1 && hHidden.dom.todayEl.textContent === '11346.1', 'hidden at load: 1 fetch after becoming visible');
  hHidden.setHidden(true); hHidden.fireDoc('visibilitychange');
  hHidden.setHidden(false); hHidden.fireDoc('visibilitychange'); await flushPromises();
  check(hHidden.fetchCalls.length === 1, 'hidden at load: subsequent visibility changes in closed market do not refetch');

  console.log('SUMMARY passed=' + passed + ' failed=' + failures.length);
  if (failures.length) { console.error(failures.join('\n')); process.exit(1); }
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node required")
def test_closed_market_initial_quote_vm(tmp_path):
    script = tmp_path / "closed_quote_probe.js"
    script.write_text(CLOSED_QUOTE_VM_JS, encoding="utf-8")
    env = dict(os.environ, AFD_APP_JS=str(ROOT / "assets" / "app.js"))
    proc = subprocess.run([shutil.which("node"), str(script)], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "failed=0" in proc.stdout
