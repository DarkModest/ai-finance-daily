"""Slice D regression tests: render security, calendar gate, front-end consistency."""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from html import unescape
from pathlib import Path

import pytest

import tools.render as render_mod
from tools.render import (
    _compute_off_weekdays,
    _is_http_url,
    _safe_json_for_script,
    build_news_rank_fail,
    build_news_rank_items,
    build_report_from_data,
    render_site,
)

ROOT = Path(__file__).resolve().parents[1]


def _render_ok(data_path: Path, tmp_path: Path, cfg: dict, sub: str = "pub") -> tuple[Path, Path]:
    pub = tmp_path / sub
    code, issue_dir = render_site(
        data_path=data_path,
        public_dir=pub,
        content_dir=tmp_path / (sub + "_content"),
        cfg=cfg,
    )
    assert code == 0
    return pub, issue_dir


def test_r_p1_01_http_url_and_script_json_escaping():
    assert _is_http_url("https://example.com/a")
    assert _is_http_url("http://example.com/a")
    for bad in (
        "javascript:alert(1)",
        "data:text/html,x",
        "//evil.example/x",
        " javascript:alert(1)",
        " https://example.com",
        "\thttps://example.com",
        "https://example.com/\npath",
        None,
        123,
        "",
    ):
        assert not _is_http_url(bad), bad

    payload = {"s": "</script><script>alert(1)</script><!-- & \"quotes\""}
    encoded = _safe_json_for_script(payload)
    assert "<" not in encoded and "</script" not in encoded
    assert "\\u003c" in encoded
    assert json.loads(encoded) == payload


def test_r_p1_01_report_and_template_url_whitelist(tmp_path, sample_data, cfg, monkeypatch):
    d = copy.deepcopy(sample_data)
    d["news"]["flash"][0]["url"] = "javascript:alert(1)"
    rep = build_report_from_data(d, cfg)
    wire_items = [it for b in rep["blocks"] if b["type"] == "news_group" for it in b["items"]]
    first_flash = [it for it in wire_items if it["id"] == d["news"]["flash"][0]["id"]][0]
    assert first_flash["url"] is None

    # Even if an unfiltered report reaches the template, template guard omits href.
    for b in rep["blocks"]:
        if b["type"] == "news_group":
            b["items"][0]["url"] = "javascript:alert(1)"
            b["items"][-1]["url"] = "https://example.com/ok"
    monkeypatch.setattr(render_mod, "validate_data", lambda _d: [])
    monkeypatch.setattr(render_mod, "validate_report", lambda _r, _d=None: [])
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    rf = tmp_path / "report.json"
    rf.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")

    code, issue_dir = render_site(
        data_path=df, report_path=rf, public_dir=tmp_path / "pub",
        content_dir=tmp_path / "content", cfg=cfg,
    )
    assert code == 0
    html = (issue_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="javascript:' not in html
    assert 'href="https://example.com/ok"' in html


def test_r_p1_19_quote_endpoint_only_on_latest_homepage(tmp_path, sample_data, cfg):
    df = tmp_path / "data.json"
    df.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")
    pub, issue_dir = _render_ok(df, tmp_path, cfg)
    home = (pub / "index.html").read_text(encoding="utf-8")
    issue = (issue_dir / "index.html").read_text(encoding="utf-8")
    arc = (pub / "archive" / "index.html").read_text(encoding="utf-8")

    assert 'data-quote-endpoint="https://symptoms-findarticles-innovative-justify.trycloudflare.com/quote"' in home
    assert "data-quote-endpoint" not in issue
    assert "data-quote-endpoint" not in arc


def test_r_p1_20_off_weekdays_rendered_on_pages(tmp_path, sample_data, cfg):
    off = _compute_off_weekdays(sample_data)
    for expected in ("2026-10-01", "2027-01-01", "2027-02-05"):
        assert expected in off
    # Only Monday-Friday dates (no weekend makeup confusion in list)
    from datetime import date
    for s in off:
        assert date.fromisoformat(s).weekday() < 5

    df = tmp_path / "data.json"
    df.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")
    pub, issue_dir = _render_ok(df, tmp_path, cfg)
    for page in (pub / "index.html", issue_dir / "index.html", pub / "archive" / "index.html"):
        text = page.read_text(encoding="utf-8")
        m = re.search(r'<body[^>]*data-off-weekdays="([^"]*)"', text)
        assert m, f"data-off-weekdays missing on {page}"
        vals = json.loads(unescape(m.group(1)))
        assert vals == sorted(vals) and isinstance(vals, list) and all(isinstance(v, str) for v in vals)
        assert "2026-10-01" in vals


def test_r_p2_25_dark_fail_badges_use_on_accent():
    css = (ROOT / "assets/app.css").read_text(encoding="utf-8")
    for sel in (".llm-fail-badge", ".nr-fail-tag"):
        m = re.search(rf"{re.escape(sel)}\s*\{{([^}}]*)\}}", css)
        assert m
        body = m.group(1).replace(" ", "")
        assert "color:var(--on-accent)" in body
        assert "color:#fff" not in body
    assert (ROOT / "assets/app.css").read_bytes() == (ROOT / "public/assets/app.css").read_bytes()
    assert (ROOT / "assets/app.js").read_bytes() == (ROOT / "public/assets/app.js").read_bytes()


def test_r_p2_28_news_rank_safe_rank_sort_and_render(tmp_path, sample_data, cfg, monkeypatch):
    d = copy.deepcopy(sample_data)
    fids = [n["id"] for n in d["news"]["flash"][:5]]
    while len(fids) < 5:
        fids.append(fids[0])
    d["news_rank"] = {
        "mode": "llm",
        "status": "ok",
        "llm_available": True,
        "count": 5,
        "items": [
            {"rank": None, "headline": "无rank", "ids": [fids[0]], "sources": []},
            {"headline": "缺rank", "ids": [fids[1]], "sources": []},
            {"rank": 3, "headline": "第三", "ids": [fids[2]], "sources": []},
            {"rank": "2", "headline": "字符串rank二", "ids": [fids[3]], "sources": []},
            {"rank": 1, "headline": "第一", "ids": [fids[4]], "sources": []},
            "not-a-dict",
        ],
    }
    items = build_news_rank_items(d)
    assert len(items) == 5
    assert [it["rank"] for it in items] == [1, 2, 3, 4, 5]
    assert all(isinstance(it["rank"], int) for it in items)
    assert [it["headline"] for it in items[:3]] == ["第一", "字符串rank二", "第三"]
    assert [it["headline"] for it in items[3:]] == ["无rank", "缺rank"]
    # Input data untouched
    assert d["news_rank"]["items"][0]["rank"] is None
    assert "rank" not in d["news_rank"]["items"][1]

    monkeypatch.setattr(render_mod, "validate_data", lambda _d: [])
    monkeypatch.setattr(render_mod, "validate_report", lambda _r, _d=None: [])
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub, _ = _render_ok(df, tmp_path, cfg)
    html = (pub / "index.html").read_text(encoding="utf-8")
    assert html.count('<article class="nr-card"') == 5


def test_r_p2_29_render_does_not_mutate_data_with_is_watch(tmp_path, sample_data, cfg):
    d = copy.deepcopy(sample_data)
    assert isinstance(d.get("mainlines"), list) and d["mainlines"]
    snapshot = copy.deepcopy(d)
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    pub, issue_dir = _render_ok(df, tmp_path, cfg)
    # Input dict in memory (and source file) unmutated
    assert d == snapshot
    assert json.loads(df.read_text(encoding="utf-8")) == snapshot

    latest = json.loads((pub / "data" / "latest.json").read_text(encoding="utf-8"))
    issue_data = json.loads((issue_dir / "data.json").read_text(encoding="utf-8"))
    assert latest == issue_data == snapshot
    for m in latest["mainlines"]:
        assert "is_watch" not in m

    # View-only is_watch badge still rendered on mainlines cards
    html = (pub / "index.html").read_text(encoding="utf-8")
    ml_sec = html.split('id="mainlines"', 1)[1].split('id="wire"', 1)[0]
    assert "ml-grid" in ml_sec

    # build_report_from_data also pure wrt caller dict
    before = copy.deepcopy(d)
    build_report_from_data(d, cfg)
    assert d == before


def test_r_p2_32_no_dead_southbound_branch_or_flow_summary():
    src = (ROOT / "tools" / "render.py").read_text(encoding="utf-8")
    assert "_build_flow_summary" not in src
    assert not hasattr(render_mod, "_build_flow_summary")


def test_r_p2_32_clues_have_no_southbound(sample_data, cfg):
    d = copy.deepcopy(sample_data)
    d["a_share"]["capital"]["south_net_yi"] = 6.6
    d["overview"]["capital"]["south_net_yi"] = 6.6
    rep = build_report_from_data(d, cfg)
    ov = [b for b in rep["blocks"] if b["type"] == "overview"][0]
    assert "南向" not in " ".join(ov["clues"])


def test_r_p3_15_disabled_news_rank_hides_fallback_badge(tmp_path, sample_data, cfg):
    d = copy.deepcopy(sample_data)
    d["news_rank"] = {
        "items": [],
        "count": 0,
        "mode": "disabled",
        "status": "disabled",
        "llm_available": False,
        "model": "sensenova-6.9-flash",
    }
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub, _ = _render_ok(df, tmp_path, cfg)
    html = (pub / "index.html").read_text(encoding="utf-8")
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert "算法初筛" not in nr_sec
    assert "LLM 生成失败" not in nr_sec

    d2 = copy.deepcopy(sample_data)
    d2["news_rank"] = {"items": [], "count": 0, "mode": "empty", "status": "empty", "llm_available": True}
    assert render_mod.build_news_rank_fail(d2)["failed"] is False


def test_r_p3_15_genuine_fallback_badge_still_shown(tmp_path, sample_data, cfg, monkeypatch):
    monkeypatch.setattr(render_mod, "validate_data", lambda _d: [])
    monkeypatch.setattr(render_mod, "validate_report", lambda _r, _d=None: [])
    d = copy.deepcopy(sample_data)
    d["news_rank"] = {"items": [], "count": 0, "mode": "rule_fallback", "llm_available": True}
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub, _ = _render_ok(df, tmp_path, cfg, sub="pub_fb")
    html = (pub / "index.html").read_text(encoding="utf-8")
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert "算法初筛" in nr_sec


def test_r_p3_17_north_turnover_date_displayed(tmp_path, cfg):
    src = ROOT / "public" / "issues" / "2026" / "12" / "27" / "single" / "data.json"
    if not src.is_file():
        pytest.skip("27/single data.json not present")
    d = json.loads(src.read_text(encoding="utf-8"))
    d["a_share"]["capital"]["north_turnover_date"] = "2026-12-24"
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub, _ = _render_ok(df, tmp_path, cfg)
    html = (pub / "index.html").read_text(encoding="utf-8")
    ov = html.split('id="overview"', 1)[1].split('id="watch"', 1)[0]
    fund_html = ov.split('data-quote-main-flow', 1)[1].split('</aside>', 1)[0]
    assert "北向成交额" in fund_html and "主力净流入" in fund_html
    assert fund_html.index("主力净流入") < fund_html.index("北向成交额")
    assert "成交额（非净买入）" not in fund_html and "截至 2026-12-24" not in fund_html
    assert "南向" not in ov


def test_r_p3_19_build_news_rank_fail_clean_and_model_sanitized():
    ok = build_news_rank_fail({
        "news_rank": {
            "mode": "llm", "status": "ok", "llm_available": True,
            "fallback_reason": "leftover_reason", "model": "sensenova-6.9-flash",
        }
    })
    assert ok == {"failed": False, "reason": "", "model": "sensenova-6.9-flash"}
    assert build_news_rank_fail({}) == {"failed": False, "reason": "", "model": ""}

    for bad_model in ("<img src=x onerror=1>", "evil\nmodel", "m" * 65, "model name with space", ""):
        res = build_news_rank_fail({"news_rank": {"mode": "failed", "llm_available": False, "model": bad_model, "fallback_reason": "timeout"}})
        assert res["failed"] is True
        assert res["model"] == ""
        assert res["reason"] == "timeout"
    assert "reason" in build_news_rank_fail({"news_rank": {"mode": "ok", "llm_available": True}})
    assert build_news_rank_fail({"news_rank": {"mode": "ok", "llm_available": True}})["reason"] == ""


def test_r_p3_20_rendered_wire_items_carry_source_and_watch_attrs(tmp_path, sample_data, cfg):
    df = tmp_path / "data.json"
    df.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")
    pub, _ = _render_ok(df, tmp_path, cfg)
    html = (pub / "index.html").read_text(encoding="utf-8")
    assert 'data-source="' in html
    first_item = html.split('class="wire-item"', 1)[1].split(">", 1)[0]
    assert "data-source=" in first_item and "data-watch=" in first_item
    body_tag = re.search(r"<body[^>]*>", html).group(0)
    assert "data-watch-sectors=" in body_tag


@pytest.mark.skipif(shutil.which("node") is None, reason="node required for JS DOM probe")
@pytest.mark.parametrize("tz", ["America/New_York", None])
def test_frontend_js_behaviors_via_node_harness(tmp_path, tz):
    script_path = tmp_path / "frontend_probe.js"
    root_posix = str(ROOT).replace("\\", "/")
    script_src = NODE_PROBE_JS.replace(
        "const ROOT = 'F:/git-repo/ai-finance-daily';",
        f"const ROOT = '{root_posix}';",
        1,
    )
    script_path.write_text(script_src, encoding="utf-8")
    off = _compute_off_weekdays({"meta": {"issue_date": "2026-12-27"}})
    env = dict(os.environ, AFD_OFF_WEEKDAYS=json.dumps(off, ensure_ascii=False))
    if tz is not None:
        env["TZ"] = tz
    else:
        env.pop("TZ", None)
    proc = subprocess.run(
        [shutil.which("node"), str(script_path)],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "failed=0" in proc.stdout


NODE_PROBE_JS = r'''const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = 'F:/git-repo/ai-finance-daily';
const appJs = fs.readFileSync(path.join(ROOT, 'assets/app.js'), 'utf8');
const appCss = fs.readFileSync(path.join(ROOT, 'assets/app.css'), 'utf8');

let passed = 0;
const failures = [];
function check(cond, msg) {
  if (cond) { passed += 1; console.log('PASS ' + msg); }
  else { failures.push(msg); console.log('FAIL ' + msg); }
}

function decodeEntities(s) {
  return String(s)
    .replace(/&#(\d+);/g, (_, n) => String.fromCharCode(parseInt(n, 10)))
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
}

function makeEl(tag, attrs = {}, text = '') {
  const classes = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    attrs: { ...attrs },
    textContent: text,
    innerHTML: '',
    hidden: Object.prototype.hasOwnProperty.call(attrs, 'hidden') && attrs.hidden !== false,
    disabled: false,
    value: '',
    children: [],
    parentElement: null,
    style: { setProperty() {} },
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) {
        if (force === undefined) { classes.has(c) ? classes.delete(c) : classes.add(c); }
        else { force ? classes.add(c) : classes.delete(c); }
      },
      toString() { return Array.from(classes).join(' '); }
    },
    getAttribute(k) { return k in this.attrs ? String(this.attrs[k]) : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'class') { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); } },
    removeAttribute(k) { delete this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    _fire(ev, target) {
      (listeners[ev] || []).forEach(fn => fn({ target: target || el, preventDefault() {} }));
    },
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; },
    cloneNode() { const c = makeEl(tag, { ...this.attrs }, this.textContent); c.hidden = this.hidden; return c; },
    getBoundingClientRect() { return { top: 10, bottom: 50, left: 10, right: 200, width: 190, height: 40 }; },
    querySelector(sel) { return this._qs ? this._qs(sel) : null; },
    querySelectorAll(sel) { return this._qsa ? this._qsa(sel) : []; },
    closest(sel) { return null; }
  };
  return el;
}

function extractBodyAttrs(htmlText) {
  const m = htmlText.match(/<body\b([^>]*)>/);
  const attrs = {};
  if (m) {
    const re = /([\w-]+)="([^"]*)"/g;
    let mm;
    while ((mm = re.exec(m[1]))) attrs[mm[1]] = decodeEntities(mm[2]);
  }
  return attrs;
}

async function flushPromises() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

function runHarness(opts = {}) {
  const nowIso = opts.nowIso || '2026-12-28T10:00:00+08:00';
  let currentNow = new Date(nowIso).getTime();
  const intervals = [];
  const timeouts = [];
  const fetchCalls = [];
  const warns = [];
  const errors = [];

  class FakeDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(currentNow);
      else super(...args);
    }
    static now() { return currentNow; }
  }

  const unitEl = makeEl('span', { class: 'unit' }, '亿');
  const todayEl = makeEl('span', { 'data-quote-turnover-today': '' }, opts.todayText || '12265.0');
  const statBig = makeEl('span', { class: 'stat-big' });
  statBig.appendChild(todayEl);
  statBig.appendChild(unitEl);
  const emptyEl = makeEl('span', { class: 'turnover-empty' }, '—');
  emptyEl.hidden = true;
  const prevChgEl = makeEl('span', { 'data-quote-turnover-prev-chg': '' }, '+2.2%');
  const prevChgWrap = makeEl('span', { class: 'turnover-prev-chg up' }, '');
  prevChgWrap.appendChild(prevChgEl);
  prevChgWrap.setAttribute('title', '对比前交易日 2026-12-24');
  prevChgWrap.hidden = true;
  const sameEl = makeEl('span', { 'data-quote-turnover-yest-same': '' }, '—');
  const sameWrap = makeEl('span', { class: 'turnover-same' });
  sameWrap.hidden = true;
  sameWrap.appendChild(sameEl);
  const sepEl = makeEl('span', { class: 'turnover-sep' }, ' · ');
  sepEl.hidden = true;
  const chgEl = makeEl('span', { 'data-quote-turnover-chg': '' }, '—');
  const chgWrap = makeEl('span', { class: 'turnover-chg flat' });
  chgWrap.hidden = true;
  chgWrap.appendChild(chgEl);
  const fullEl = makeEl('span', { 'data-quote-turnover-yest-full': '' }, opts.yestFullText || '12002.5 亿');

  const bySel = {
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
  const turnoverCard = makeEl('div', { class: 'stat stat-turnover', 'data-quote-turnover-card': '' });
  turnoverCard._qs = s => bySel[s] || null;
  statBig._qs = s => (s === '.unit' ? unitEl : null);

  const hasEndpoint = opts.endpoint !== null;
  const statusEl = makeEl('p', hasEndpoint ? { id: 'quoteLiveStatus', 'data-quote-endpoint': opts.endpoint || 'https://q.darkmodest.dpdns.org/quote' } : { id: 'quoteLiveStatus' });
  statusEl.hidden = true;
  const arcList = makeEl('ol', { id: 'arcList' });
  const rsBody = makeEl('div', { id: 'rsBody' });
  const arcSearch = makeEl('input', { id: 'arcSearch' });
  const arcDataEl = opts.archiveJson ? makeEl('script', { id: 'archive-data', type: 'application/json' }, JSON.stringify(opts.archiveJson)) : null;
  const bodyEl = makeEl('body', opts.bodyAttrs || {});

  // Optional wire filter DOM
  let wireSearch = null, wireBar = null, wireSourceEl = null, wireItems = [];
  const wireListeners = {};
  if (opts.wireItems) {
    wireSearch = makeEl('input', { id: 'wireSearch' });
    wireSourceEl = makeEl('select', { id: 'wireSource' });
    wireSourceEl.value = 'all';
    wireBar = makeEl('div', { id: 'wireFilters' });
    wireBar.addEventListener = (ev, fn) => { (wireListeners[ev] = wireListeners[ev] || []).push(fn); };
    wireBar._fire = (ev, target) => { (wireListeners[ev] || []).forEach(fn => fn({ target })); };
    wireItems = opts.wireItems.map(it => {
      const el = makeEl('li', { class: 'wire-item', 'data-source': it.source || '', 'data-watch': it.watch ? '1' : '0', 'data-tags': (it.tags || []).join(' ') }, it.text || '');
      const srcSpan = makeEl('span', { class: 'w-src-name' }, it.source || '');
      el._qs = s => (s === '.w-src-name' ? srcSpan : null);
      return el;
    });
  }
  const wirePanel = wireItems.length ? makeEl('div', { id: 'acc-flash', 'data-cat-group': 'flash' }) : null;
  if (wirePanel) {
    wirePanel._qsa = s => (s === '.wire-item' ? wireItems : []);
    wirePanel.querySelectorAll = s => (s === '.wire-item' ? wireItems : []);
    wirePanel.querySelector = () => null;
    const accBtn = makeEl('button', { class: 'acc-btn', 'aria-controls': 'acc-flash', 'aria-expanded': 'false' });
    accBtn.setAttribute('aria-controls', 'acc-flash');
    wirePanel._btn = accBtn;
  }

  const byId = {
    quoteLiveStatus: statusEl,
    arcList,
    rsBody,
    arcSearch,
    'archive-data': arcDataEl,
    wireSource: wireSourceEl,
    wireSearch,
    wireFilters: wireBar,
    accbtn_flash: null,
    'acc-flash': wirePanel,
  };

  const doc = {
    hidden: false,
    body: bodyEl,
    documentElement: makeEl('html', { 'data-base': opts.basePrefix || '' }),
    getElementById(id) { return byId[id] !== undefined ? byId[id] : null; },
    querySelector(sel) {
      if (sel === '[data-quote-turnover-card]') return opts.noTurnoverCard ? null : turnoverCard;
      if (sel === '.acc-btn[aria-controls="acc-flash"]') return wirePanel ? wirePanel._btn : null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.acc-btn[aria-controls]') return wirePanel ? [wirePanel._btn] : [];
      return [];
    },
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return { textContent: t }; },
    addEventListener() {},
  };

  const win = {
    console: { warn(...a) { warns.push(a.join(' ')); }, error(...a) { errors.push(a.join(' ')); }, log() {} },
    innerHeight: 900,
    innerWidth: 1280,
    scrollY: 0,
    location: { hash: opts.hash || '', protocol: 'https:', pathname: '/', search: '' },
    history: { replaceState() {} },
    matchMedia: null,
    addEventListener() {},
    scrollTo() {},
    requestAnimationFrame(fn) { fn(); },
  };

  const ctx = {
    window: win,
    document: doc,
    Date: FakeDate,
    Intl,
    JSON,
    Math,
    Promise,
    Error,
    Object,
    Array,
    String,
    Number,
    RegExp,
    parseInt,
    isFinite,
    decodeURIComponent,
    encodeURIComponent,
    console: win.console,
    getComputedStyle: () => ({ getPropertyValue: () => '56px' }),
    setInterval(fn, ms) { const id = intervals.length + 1; intervals.push({ id, fn, ms, cleared: false }); return id; },
    clearInterval(id) { intervals.forEach(iv => { if (iv.id === id) iv.cleared = true; }); },
    setTimeout(fn, ms) { const id = timeouts.length + 1; timeouts.push({ id, fn, ms, cleared: false }); return id; },
    clearTimeout(id) { timeouts.forEach(t => { if (t.id === id) t.cleared = true; }); },
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    fetch: (url, o) => {
      fetchCalls.push({ url, opts: o, at: new Date(currentNow).toISOString() });
      return opts.fetchImpl ? opts.fetchImpl(url, o) : Promise.resolve({ ok: true, json: () => Promise.resolve({ ts: currentNow / 1000, stale: false, items: [] }) });
    },
  };
  win.document = doc;
  vm.createContext(ctx);
  let thrown = null;
  try {
    vm.runInContext(appJs, ctx, { filename: 'assets/app.js' });
  } catch (e) {
    thrown = e;
  }

  return {
    thrown, fetchCalls, intervals, warns, errors, statusEl, arcList, rsBody, arcSearch,
    dom: { todayEl, unitEl, emptyEl, prevChgWrap, prevChgEl, sameWrap, sameEl, chgWrap, chgEl, fullEl },
    tick(ms, onlyTimer = false) {
      currentNow += ms;
      if (onlyTimer) intervals.forEach(iv => { if (!iv.cleared) iv.fn(); });
    },
    advance(ms) { currentNow += ms; },
    fireInterval() { intervals.forEach(iv => { if (!iv.cleared) iv.fn(); }); },
    setNow(ms) { currentNow = ms; },
    wireItems, wireSearch, wireBar, wireListeners,
    fireWireSource(val) {
      if (wireSourceEl) {
        wireSourceEl.value = val;
        wireSourceEl._fire('change');
      }
    },
    fireWatchChip() {
      const chip = makeEl('button', { class: 'wire-chip', 'data-wire-filter': 'watch' });
      chip.closest = sel => (sel.includes('wire-chip') ? chip : null);
      (wireListeners.click || []).forEach(fn => fn({ target: chip }));
    },
  };
}

function makeArchive(url, id = 'x', date = '2026-12-27', edition = 'single') {
  return {
    entries: [{ id, date, weekday: '周日', edition, url, title: '测试期', headline: '标题', sectors: [] }],
    aliases: {},
  };
}

function cssRuleBody(css, selector) {
  const esc = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp(esc + '\\s*\\{([^}]*)\\}');
  const m = css.match(re);
  return m ? m[1] : '';
}

function relLum(hex) {
  const h = hex.replace('#', '');
  const rgb = [0, 2, 4].map(i => parseInt(h.slice(i, i + 2), 16) / 255).map(c => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)));
  return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
}

(async () => {
  console.log('TZ =', process.env.TZ || '(system default)');
  let offList = [];
  if (process.env.AFD_OFF_WEEKDAYS) {
    try { offList = JSON.parse(process.env.AFD_OFF_WEEKDAYS); } catch (e) {}
    check(offList.length > 0, 'R-P1-20 off_weekdays provided from rendered page context');
  } else {
    const renderedHomePath = path.join(__dirname, 'render_pub', 'index.html');
    const renderedHtml = fs.existsSync(renderedHomePath) ? fs.readFileSync(renderedHomePath, 'utf8') : '';
    const homeBodyAttrs = extractBodyAttrs(renderedHtml);
    const offRaw = homeBodyAttrs['data-off-weekdays'];
    check(!!offRaw, 'R-P1-20 rendered homepage has body data-off-weekdays');
    try { offList = JSON.parse(offRaw || '[]'); } catch (e) {}
  }
  check(['2026-10-01', '2027-01-01', '2027-02-05'].every(d => offList.includes(d)), 'R-P1-20 off_weekdays includes 2026-10-01, 2027-01-01, 2027-02-05');
  const bodyAttrs = { 'data-off-weekdays': JSON.stringify(offList) };

  // R-P1-01: archive item.url whitelist
  for (const badUrl of ['javascript:alert(1)', 'javascript:alert(1)//index.html', 'data:text/html,<script>alert(1)</script>', '//evil.example/x', '../../evil/', 'issues/2026/12/27/other/']) {
    const r = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', archiveJson: makeArchive(badUrl) });
    check(!r.thrown && r.rsBody.innerHTML.indexOf('javascript:') === -1 && r.rsBody.innerHTML.indexOf('class="rs-open"') === -1, 'R-P1-01 unsafe archive url rejected: ' + badUrl);
  }
  const okArc = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', archiveJson: makeArchive('issues/2026/12/27/single/'), basePrefix: '../../../../../' });
  check(okArc.rsBody.innerHTML.includes('href="../../../../../issues/2026/12/27/single/index.html"'), 'R-P1-01 valid archive issue path rendered with basePrefix');

  // R-P1-19: no data-quote-endpoint -> no polling, no errors
  const noEp = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', endpoint: null, bodyAttrs, archiveJson: makeArchive('issues/2026/12/27/single/') });
  await flushPromises();
  check(!noEp.thrown && noEp.fetchCalls.length === 0 && noEp.intervals.filter(i => !i.cleared).length === 0 && noEp.warns.length === 0 && noEp.errors.length === 0, 'R-P1-19 missing data-quote-endpoint => zero fetches, zero timers, zero warnings/errors');

  // R-P1-20: holiday gate in Shanghai time (runs under both TZ=America/New_York and default TZ)
  for (const [label, iso] of [['2026-10-01 National Day', '2026-10-01T10:00:00+08:00'], ['2027-01-01 New Year', '2027-01-01T10:00:00+08:00'], ['2027-02-05 Spring Fest weekday', '2027-02-05T10:00:00+08:00']]) {
    const r = runHarness({ nowIso: iso, bodyAttrs, archiveJson: makeArchive('issues/2026/12/27/single/') });
    await flushPromises();
    r.fireInterval();
    await flushPromises();
    check(r.fetchCalls.length === 1, 'R-P1-20 holiday initial snapshot only, zero interval polling: ' + label + ' calls=' + r.fetchCalls.length);
  }
  const normal = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', bodyAttrs, archiveJson: makeArchive('issues/2026/12/27/single/') }); // Monday
  await flushPromises();
  check(normal.fetchCalls.length === 1, 'R-P1-20 normal trading weekday within session fetches quotes: calls=' + normal.fetchCalls.length);
  const noOffAttr = runHarness({ nowIso: '2026-10-01T10:00:00+08:00', bodyAttrs: {}, archiveJson: makeArchive('issues/2026/12/27/single/') });
  await flushPromises();
  check(!noOffAttr.thrown && noOffAttr.fetchCalls.length === 1, 'R-P1-20 absent data-off-weekdays falls back to built-in holiday baseline (initial snapshot only)');
  const noOffNormal = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', bodyAttrs: {}, archiveJson: makeArchive('issues/2026/12/27/single/') });
  await flushPromises();
  check(!noOffNormal.thrown && noOffNormal.fetchCalls.length === 1, 'R-P1-20 built-in baseline still polls on normal trading weekday');

  // R-P2-24: malformed hash never throws, archive still initializes
  for (const h of ['#q=%E0%A4%A', '#%E0%A4%A=abc&q=%E0%A4%A&sector=%E0%A4', '#q=%ZZ%']) {
    const r = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', hash: h, archiveJson: makeArchive('issues/2026/12/27/single/') });
    check(!r.thrown && r.arcList.innerHTML.includes('arc-row'), 'R-P2-24 malformed hash handled without crash and archive rendered: ' + h);
  }

  // R-P2-25: CSS rules and contrast
  for (const sel of ['.llm-fail-badge', '.nr-fail-tag']) {
    const body = cssRuleBody(appCss, sel);
    check(/color\s*:\s*var\(--on-accent\)/.test(body) && !/color\s*:\s*#fff\b/i.test(body), 'R-P2-25 ' + sel + ' uses var(--on-accent), not hardcoded #fff: ' + body.trim());
  }
  const lFg = relLum('#0f151d'), lBg = relLum('#ff857a');
  const cr = (Math.max(lFg, lBg) + 0.05) / (Math.min(lFg, lBg) + 0.05);
  check(cr > 7.7 && cr < 7.8, 'R-P2-25 dark --on-accent on --accent contrast ratio ~7.76:1 (got ' + cr.toFixed(2) + ')');
  const pubCss = fs.readFileSync(path.join(ROOT, 'public/assets/app.css'));
  const srcCss = fs.readFileSync(path.join(ROOT, 'assets/app.css'));
  check(pubCss.equals(srcCss), 'R-P2-25 public/assets/app.css byte-identical to assets/app.css');
  const pubJs = fs.readFileSync(path.join(ROOT, 'public/assets/app.js'));
  const srcJs = fs.readFileSync(path.join(ROOT, 'assets/app.js'));
  check(pubJs.equals(srcJs), 'R-P1-01 public/assets/app.js byte-identical to assets/app.js');

  // R-P2-26: updateTurnover via live fetch payload
  let currentPayload = { ts: 1790000000, items: [] };
  const tr = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', bodyAttrs, archiveJson: makeArchive('issues/2026/12/27/single/'), fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve(currentPayload) }) });
  await flushPromises();
  currentPayload = { ts: 1790000100, items: [], turnover: { today_yi: 8000.0, yest_same_yi: 7900.0, chg_pct: 1.27, yest_full_yi: 12000.0 } };
  tr.fireInterval(); await flushPromises();
  check(tr.dom.todayEl.textContent === '8000.0' && tr.dom.sameWrap.hidden === false && tr.dom.sameEl.textContent === '7900.0 亿', 'R-P2-26 baseline live turnover values rendered');
  // today_yi null -> clear value and hide unit, no stale 8000.0 left
  currentPayload = { ts: 1790000200, items: [], turnover: { today_yi: null, yest_same_yi: 7900.0, chg_pct: 1.27 } };
  tr.fireInterval(); await flushPromises();
  check(tr.dom.todayEl.textContent === '—' && tr.dom.unitEl.hidden === true, 'R-P2-26 today_yi=null clears stale value and hides unit');
  // yest_same_yi = 0 -> invalid, not shown as comparison
  currentPayload = { ts: 1790000300, items: [], turnover: { today_yi: 500.0, yest_same_yi: 0, chg_pct: null, prev_yi: 12002.5, prev_date: '2026-12-25' } };
  tr.fireInterval(); await flushPromises();
  check(tr.dom.sameWrap.hidden === true && tr.dom.sameEl.textContent !== '0.0 亿' && tr.dom.fullEl.textContent === '12002.5 亿', 'R-P2-26 yest_same_yi=0 not displayed and prev_yi fallback used for yesterday full');
  // missing yest_same_yi must NEVER fall back to comparing today intraday vs yesterday full-day
  currentPayload = { ts: 1790000400, items: [], turnover: { today_yi: 3513.9, yest_same_yi: null, chg_pct: -69.0, prev_yi: 11346.1, prev_date: '2026-12-28' } };
  tr.fireInterval(); await flushPromises();
  check(tr.dom.prevChgWrap.hidden === true && tr.dom.sameWrap.hidden === true && tr.dom.chgWrap.hidden === true, 'R-P2-26 missing yest_same_yi hides prev/same/chg comparison spans');
  check(tr.dom.emptyEl.hidden === false && tr.dom.emptyEl.textContent === '昨日同期数据补全中' && !tr.dom.prevChgWrap.hasAttribute('title'), 'R-P2-26 missing yest_same_yi shows 昨日同期数据补全中 and clears stale title');
  check(tr.dom.fullEl.textContent === '11346.1 亿', 'R-P2-26 yesterday full-day reference remains visible');
  currentPayload = { ts: 1790000500, items: [], turnover: { today_yi: null, yest_same_yi: null, chg_pct: null } };
  tr.fireInterval(); await flushPromises();
  check(tr.dom.emptyEl.hidden === false && tr.dom.emptyEl.textContent === '—' && !tr.dom.prevChgWrap.hasAttribute('title'), 'R-P2-26 missing today_yi shows em-dash and no stale title');
  // near-zero in same-session chg
  currentPayload = { ts: 1790000600, items: [], turnover: { today_yi: 8000.0, yest_same_yi: 8000.0, chg_pct: -0.001 } };
  tr.fireInterval(); await flushPromises();
  check(tr.dom.chgEl.textContent === '+0.00%' && tr.dom.chgEl.textContent.indexOf('-0.0') === -1, 'R-P2-26 session chg avoids -0.00%: ' + tr.dom.chgEl.textContent);

  // R-P2-27: exponential backoff after HTTP 500 and HTTP 429
  for (const status of [500, 429]) {
    let failMode = true;
    const b = runHarness({
      nowIso: '2026-12-28T10:00:00+08:00',
      bodyAttrs,
      archiveJson: makeArchive('issues/2026/12/27/single/'),
      fetchImpl: () => failMode ? Promise.resolve({ ok: false, status }) : Promise.resolve({ ok: true, json: () => Promise.resolve({ ts: 1790000000, items: [] }) }),
    });
    await flushPromises();
    const callsAt0 = b.fetchCalls.length;
    for (let i = 0; i < 4; i++) { b.tick(60000); b.fireInterval(); await flushPromises(); }
    const callsAfter4 = b.fetchCalls.length;
    check(callsAt0 === 1 && callsAfter4 < 5, `R-P2-27 HTTP ${status} backoff: 4x60s ticks sent total ${callsAfter4} requests (expected < 5)`);
    // Advance well past 300s cap -> request allowed again; on success failCount resets
    failMode = false;
    b.advance(400000); b.fireInterval(); await flushPromises();
    const afterRecovery = b.fetchCalls.length;
    check(afterRecovery === callsAfter4 + 1, `R-P2-27 HTTP ${status} recovers after backoff window and resets failCount`);
  }

  // R-P3-18: after 15:01, last-updated timestamp stays visible with refreshed numbers
  let afterPayload = { ts: new Date('2026-12-28T15:00:00+08:00').getTime() / 1000, items: [{ code: '000001', price: 3500.25, pct: 1.23 }], turnover: { today_yi: 12265, yest_full_yi: 12002.5, chg_pct: 2.2 } };
  const late = runHarness({ nowIso: '2026-12-28T15:00:00+08:00', bodyAttrs, fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve(afterPayload) }) });
  await flushPromises();
  late.tick(2 * 60000); late.fireInterval(); await flushPromises(); // now 15:02
  check(!late.statusEl.hidden && late.statusEl.textContent.indexOf('截至 15:00:00') !== -1, 'R-P3-18 after 15:01 last update timestamp stays visible with refreshed numbers: "' + late.statusEl.textContent + '"');

  // R-P3-20: watch pool & source filter from data attributes
  const wireItems = [
    { source: '财联社', watch: false, tags: [], text: '某券商观点：半导体板块活跃' }, // watch word in title, but data-watch=0
    { source: '半导体行业观察', watch: true, tags: ['半导体'], text: '财联社也报道过的行业动态' }, // body mentions 财联社 but source != 财联社
    { source: '新华网', watch: true, tags: ['机器人'], text: '券商合并传闻不实' }, // watch=true via config not in hardcoded 4
  ];
  const wf = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', wireItems });
  check(!wf.thrown && wf.wireItems.length === 3, 'R-P3-20 wire filter harness initialized without errors');
  // Source dropdown exact source-only match
  wf.wireSourceElRef = null;
  const srcSelect = { value: '财联社' };
  // find select via getElementById captured listeners: wf doesn't expose it directly; add via doc lookup
  // fire change on wireSource using its listeners through harness helper:
  wf.fireWireSource('财联社');
  check(wf.wireItems[0].hidden === false && wf.wireItems[1].hidden === true && wf.wireItems[2].hidden === true, 'R-P3-20 source filter matches data-source only (title/body mention of 财联社 not matched)');
  wf.fireWireSource('all');
  wf.fireWatchChip();
  check(wf.wireItems[0].hidden === true && wf.wireItems[1].hidden === false && wf.wireItems[2].hidden === false, 'R-P3-20 watch filter uses data-watch from config (non-hardcoded watch sector included, hardcoded word in text excluded)');

  console.log('SUMMARY passed=' + passed + ' failed=' + failures.length);
  if (failures.length) {
    console.error('FAILURES:\n' + failures.join('\n'));
    process.exit(1);
  }
})();
'''
