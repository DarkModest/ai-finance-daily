from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from tools.sources import turnover as tv


def test_eastmoney_amount_for_date_parses_f57_in_yi(monkeypatch):
    payload = {
        "data": {
            "klines": [
                "2026-12-22,3900,3910,1000.0",
                "2026-12-23,3905,3915,591972000000.0",
                "2026-12-24,3910,3920,541126000000.0",
            ]
        }
    }
    monkeypatch.setattr(tv, "_em_text", lambda params: json.dumps(payload))
    assert tv._em_amount_for_date("1.000001", "2026-12-23") == pytest.approx(5919.7)
    assert tv._em_amount_for_date("1.000001", "2026-12-25") is None


def test_exchange_fallback_uses_official_sse_szse(monkeypatch):
    def sse_df():
        return pd.DataFrame(
            [
                {"单日情况": "挂牌数", "股票": 2359.0},
                {"单日情况": "成交金额", "股票": 5919.72},
            ]
        )

    def szse_df():
        return pd.DataFrame(
            [
                {"证券类别": "股票", "成交金额": 720382500000.0},
                {"证券类别": "基金", "成交金额": 135844900000.0},
            ]
        )

    import akshare as ak

    monkeypatch.setattr(ak, "stock_deal_daily_sse", lambda date=None: sse_df())
    monkeypatch.setattr(ak, "stock_summary_szse", lambda date=None: szse_df())
    got = tv._fetch_exchange(date(2026, 12, 23))
    assert got is not None
    assert got["source"] == "sse_szse"
    assert got["sh_yi"] == pytest.approx(5919.7)
    assert got["sz_yi"] == pytest.approx(7203.8)
    assert got["prev_yi"] == pytest.approx(13123.5)


def test_attach_prev_turnover_computes_chg_and_never_fakes(monkeypatch):
    t = {"total_yi": 11982.7, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 13123.5, "date": "2026-12-23", "source": "sse_szse"})
    tv.attach_prev_turnover(t, date(2026, 12, 23))
    assert t["prev_yi"] == pytest.approx(13123.5)
    assert t["yest_full_yi"] == pytest.approx(13123.5)
    assert t["chg_pct"] == pytest.approx(round((11982.7 - 13123.5) / 13123.5 * 100, 1))
    assert t["prev_source"] == "sse_szse"
    assert t.get("yest_same_yi") is None

    t2 = {"total_yi": 11982.7, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: None)
    tv.attach_prev_turnover(t2, date(2026, 12, 23))
    assert t2["prev_yi"] is None and t2["chg_pct"] is None


def test_render_shows_yesterday_and_change(sample_data, cfg, tmp_path):
    from tools.render import render_site

    d = sample_data
    t = d["a_share"]["turnover"]
    assert t["total_yi"] and t["prev_yi"] and t["chg_pct"] is not None
    # 新卡副行以 yest_same_yi 为对比基准；缺少时回退口径仍由模板兜底
    t["yest_same_yi"] = t["prev_yi"]
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub = tmp_path / "public"
    code, _ = render_site(data_path=data_file, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0
    html = (pub / "index.html").read_text(encoding="utf-8")
    assert "昨日" in html and "较昨日" in html and "%" in html
    stat_html = html.split("stat stat-turnover", 1)[1].split('stat-k meta">资金', 1)[0]
    assert "万亿" not in stat_html and "沪深两市合计" not in stat_html
    assert "今日累计" in stat_html
    assert '<span data-quote-turnover-today>11200.0</span>' in stat_html
    assert "昨日同期" in stat_html
    assert '<span data-quote-turnover-yest-same>10341.6 亿</span>' in stat_html
    assert "较昨日同期" in stat_html
    assert '<span class="turnover-chg up">较昨日同期 <span data-quote-turnover-chg>+8.30%</span></span>' in stat_html
    assert "昨日全天" in stat_html
    assert '<span data-quote-turnover-yest-full>10341.6 亿</span>' in stat_html

    # 昨日同期/涨跌幅/昨日全天缺失时只显示可用部分，不残留多余分隔符或假百分比
    for same, total, prev, chg, prev_date, expect_same in (
        (None, 12265.0, 12002.5, 2.2, "2026-12-24", False),
        (None, 9850.0, 10000.0, -1.5, "2026-12-24", False),
        (None, 11200.0, 10000.0, None, None, False),
        (10000.0, 11200.0, 10000.0, None, None, True),
        (10000.0, 10250.0, None, 2.5, None, True),
    ):
        d2 = json.loads(json.dumps(sample_data, ensure_ascii=False))
        t2 = d2["a_share"]["turnover"]
        t2["yest_same_yi"], t2["total_yi"], t2["prev_yi"], t2["chg_pct"] = same, total, prev, chg
        d2["overview"]["turnover_total_yi"] = total
        d2["overview"]["turnover_chg_pct"] = chg
        if prev_date is not None:
            t2["prev_date"] = prev_date
        else:
            t2.pop("prev_date", None)
        d2["a_share"]["capital"]["south_net_yi"] = 6.6
        tag = f"{same}_{chg}_{prev}"
        data_file2 = tmp_path / f"data_{tag}.json"
        data_file2.write_text(json.dumps(d2, ensure_ascii=False), encoding="utf-8")
        code2, _ = render_site(data_path=data_file2, public_dir=tmp_path / f"pub_{tag}", content_dir=tmp_path / "content", cfg=cfg)
        assert code2 == 0
        html2 = (tmp_path / f"pub_{tag}" / "index.html").read_text(encoding="utf-8")
        stat = html2.split("stat stat-turnover", 1)[1].split('stat-k meta">资金', 1)[0]
        fund_html = html2.split('stat-k meta">资金', 1)[1].split("</aside>", 1)[0]
        assert "南向净买入" not in fund_html
        assert ('<span class="turnover-same">' in stat) is expect_same
        assert ('<span class="turnover-sep">' in stat) is expect_same
        if same is None and total is not None:
            assert '<span class="turnover-empty">昨日同期数据补全中</span>' in stat
            assert "较前日" not in stat
            assert "%" not in stat
        elif same is None:
            assert '<span class="turnover-empty">—</span>' in stat
            assert "较前日" not in stat
            assert "%" not in stat
        elif chg is None:
            assert '<span class="turnover-chg flat">较昨日同期 <span data-quote-turnover-chg>—</span></span>' in stat
            assert "%" not in stat
        else:
            assert '<span class="turnover-chg up">较昨日同期 <span data-quote-turnover-chg>+2.50%</span></span>' in stat
        if prev is None:
            assert '<span data-quote-turnover-yest-full>—</span>' in stat
        else:
            assert f'<span data-quote-turnover-yest-full>{prev:.1f} 亿</span>' in stat


def test_turnover_push2_breaker_skips_http_and_curl(monkeypatch):
    from tools.lib.fetch_policy import is_push2_blocked, mark_push2_blocked, reset_push2_breaker

    reset_push2_breaker()
    called = {"get": 0, "curl": 0}

    class _Resp429:
        status_code = 429
        text = "too many requests"

    def fake_get(*a, **k):
        called["get"] += 1
        return _Resp429()

    def fake_run(*a, **k):
        called["curl"] += 1
        raise AssertionError("curl fallback must be skipped on 429 or blocked breaker")

    monkeypatch.setattr(tv.requests, "get", fake_get)
    monkeypatch.setattr(tv.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(tv.subprocess, "run", fake_run)

    # First 429 marks push2his blocked, skips curl, and avoids querying sz secid.
    assert tv._fetch_eastmoney(date(2026, 12, 24)) is None
    assert is_push2_blocked("push2his") is True
    assert called == {"get": 1, "curl": 0}

    # Subsequent call while blocked skips requests.get and curl completely.
    assert tv._fetch_eastmoney(date(2026, 12, 24)) is None
    assert called == {"get": 1, "curl": 0}

    # Pre-blocked push2his breaker skips on first call.
    reset_push2_breaker()
    mark_push2_blocked("earlier push2his failure", host="push2his")
    assert tv._em_text({"secid": "1.000001"}) is None
    assert called == {"get": 1, "curl": 0}

    # Blocking only the push2 quote host must NOT skip push2his turnover text.
    reset_push2_breaker()
    mark_push2_blocked("only push2 blocked", host="push2")
    assert is_push2_blocked("push2") is True
    assert is_push2_blocked("push2his") is False

    class _Resp200:
        status_code = 200
        text = '{"data":{"klines":["2026-12-24,3900,3910,541126000000.0"]}}'

    def fake_get_ok(*a, **k):
        called["get"] += 1
        return _Resp200()

    monkeypatch.setattr(tv.requests, "get", fake_get_ok)
    assert tv._em_text({"secid": "1.000001"}) == _Resp200.text
    assert called == {"get": 2, "curl": 0}


def test_render_writes_turnover_baseline_and_preserves_curve(sample_data, cfg, tmp_path, monkeypatch):
    from tools.render import render_site

    d = json.loads(json.dumps(sample_data, ensure_ascii=False))
    d["meta"]["issue_date"] = "2026-12-29"
    d["meta"]["issue_id"] = f"2026-12-29.{d['meta']['edition']}"
    d["meta"]["provenance"]["a_share.turnover_prev"] = {
        "source": "local_snapshot",
        "status": "ok",
        "fetched_at": "2026-12-29T10:03:02+08:00",
        "attempts": 1,
        "latency_ms": 0,
    }
    d["a_share"]["turnover"] = {
        "total_yi": 3513.9,
        "prev_yi": 11346.1,
        "yest_full_yi": 11346.1,
        "chg_pct": -69.0,
        "scope": "sh_sz",
        "prev_date": "2026-12-28",
        "prev_source": "local_snapshot",
    }
    d["overview"]["turnover_total_yi"] = 3513.9
    d["overview"]["turnover_chg_pct"] = -69.0
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(
        tv,
        "read_local_snapshot",
        lambda day, cache_dir=None: {
            "date": "2026-12-28",
            "total_yi": 11346.1,
            "full_day": True,
            "source": "tencent_minute",
            "cum_yi": {"10:00": 3732.72, "10:03": 3991.66, "15:00": 11346.11},
        },
    )
    pub = tmp_path / "public"
    code, issue_dir = render_site(data_path=data_file, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0
    baseline_path = pub / "data" / "turnover-baseline.json"
    assert baseline_path.is_file()
    b = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert b["date"] == "2026-12-28"
    assert b["full_yi"] == pytest.approx(11346.1)
    assert b["today_yi"] == pytest.approx(3513.9)
    assert b["today_asof"] == "10:03"
    assert b["cum_yi"]["10:03"] == pytest.approx(3991.66)

    home_html = (pub / "index.html").read_text(encoding="utf-8")
    assert 'data-turnover-baseline="data/turnover-baseline.json"' in home_html
    assert 'data-quote-turnover-src hidden' in home_html
    assert 'data-quote-endpoint="https://api.u1173239.nyat.app:30201/quote"' in home_html
    issue_html = (issue_dir / "index.html").read_text(encoding="utf-8")
    assert "data-turnover-baseline" not in issue_html
    assert "未记录昨日同期" in issue_html
    assert "昨日同期数据补全中" not in issue_html

    # Offline re-render with no local snapshot preserves existing same-date curve.
    monkeypatch.setattr(tv, "read_local_snapshot", lambda day, cache_dir=None: None)
    code2, _ = render_site(data_path=data_file, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg, homepage_only=True)
    assert code2 == 0
    b2 = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert b2["cum_yi"]["10:03"] == pytest.approx(3991.66)


def test_app_js_turnover_baseline_fallback_and_recovery():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    js = Path(__file__).resolve().parents[1] / "assets" / "app.js"
    src = js.read_text(encoding="utf-8")
    iife = src[src.index("/* ---------- 交易时段实时行情轮询"):]
    probe = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.env.APP_JS_PATH, 'utf8');
const iife = code.slice(code.indexOf('/* ---------- 交易时段实时行情轮询'));
function makeEl(text, attrs = {}) {
  const classes = new Set();
  return {
    textContent: text,
    hidden: false,
    _attrs: { ...attrs },
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
    },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null; },
    setAttribute(k, v) { this._attrs[k] = String(v); },
    removeAttribute(k) { delete this._attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k); },
    querySelector() { return null; },
    parentElement: null,
  };
}
function runScenario({ fetchImpl, baselineUrl = 'data/turnover-baseline.json', todayText = '3513.9', fullText = '11346.1 亿', nowIso = '2026-12-29T14:59:00+08:00' }) {
  const todayEl = makeEl(todayText);
  const unitEl = makeEl('亿');
  todayEl.parentElement = { querySelector: s => s === '.unit' ? unitEl : null };
  const emptyEl = makeEl('昨日同期数据补全中');
  const prevChgWrap = makeEl(''); prevChgWrap.hidden = true;
  const prevChgEl = makeEl('—');
  const sameWrap = makeEl(''); sameWrap.hidden = true;
  const sameEl = makeEl('—');
  const sepEl = makeEl(' · '); sepEl.hidden = true;
  const chgWrap = makeEl(''); chgWrap.hidden = true;
  const chgEl = makeEl('—');
  const fullEl = makeEl(fullText);
  const srcEl = makeEl(''); srcEl.hidden = true;
  const subEl = makeEl('');
  const map = {
    '[data-quote-turnover-today]': todayEl,
    '.turnover-empty': emptyEl,
    '.turnover-prev-chg': prevChgWrap,
    '[data-quote-turnover-prev-chg]': prevChgEl,
    '.turnover-same': sameWrap,
    '.turnover-sep': sepEl,
    '.turnover-chg': chgWrap,
    '[data-quote-turnover-yest-same]': sameEl,
    '[data-quote-turnover-chg]': chgEl,
    '[data-quote-turnover-yest-full]': fullEl,
    '[data-quote-turnover-src]': srcEl,
    '[data-quote-turnover-sub]': subEl,
  };
  const card = makeEl('', baselineUrl ? { 'data-turnover-baseline': baselineUrl } : {});
  card.querySelector = s => map[s] || null;
  const statusEl = makeEl('', { 'data-quote-endpoint': 'https://api.u1173239.nyat.app:30201/quote' });
  statusEl.hidden = true;
  let intervalFn = null;
  let nowMs = Date.parse(nowIso);
  function FakeDate(v) { return v === undefined ? new Date(nowMs) : new Date(v); }
  FakeDate.now = () => nowMs;
  FakeDate.parse = Date.parse.bind(Date);
  FakeDate.UTC = Date.UTC.bind(Date);
  const ctx = {
    console: { warn() {} },
    Date: FakeDate,
    Math,
    Object,
    Array,
    Promise,
    JSON,
    Intl,
    AbortController: function () { this.signal = { aborted: false }; this.abort = () => { this.signal.aborted = true; }; },
    setTimeout,
    clearTimeout,
    setInterval(fn) { intervalFn = fn; return 1; },
    clearInterval() {},
    fetch: fetchImpl,
    document: {
      hidden: false,
      body: { getAttribute: () => null },
      documentElement: { getAttribute: () => null },
      querySelectorAll: () => [],
      querySelector: s => s === '[data-quote-turnover-card]' ? card : null,
      getElementById: id => id === 'quoteLiveStatus' ? statusEl : null,
      addEventListener() {},
    },
    window: { console: { warn() {} } },
  };
  vm.runInNewContext(iife, ctx);
  return { todayEl, emptyEl, sameWrap, sameEl, chgWrap, chgEl, fullEl, srcEl, subEl, statusEl, advance: ms => { nowMs += ms; }, fire: () => intervalFn && intervalFn() };
}
const flush = () => new Promise(r => setImmediate(() => setImmediate(() => setImmediate(r))));
const assert = (cond, msg) => { if (!cond) { console.error('FAIL:', msg); process.exit(1); } };
(async () => {
  // 1) /quote unreachable + same-origin baseline matches today_asof -> displays static same-time comparison
  const s1 = runScenario({
    fetchImpl: (url) => url.indexOf('turnover-baseline.json') !== -1
      ? Promise.resolve({ ok: true, json: () => Promise.resolve({ date: '2026-12-28', full_yi: 11346.1, today_yi: 3513.9, today_asof: '10:03', cum_yi: { '10:00': 3732.72, '10:03': 3991.66, '15:00': 11346.11 } }) })
      : Promise.reject(new Error('network timeout')),
  });
  await flush();
  assert(s1.emptyEl.hidden === true, 'fallback hides emptyEl');
  assert(s1.sameWrap.hidden === false && s1.sameEl.textContent === '3991.7 亿', 'fallback uses 10:03 curve point: ' + s1.sameEl.textContent);
  assert(s1.chgEl.textContent === '-11.97%', 'fallback computes same-time pct: ' + s1.chgEl.textContent);
  assert(s1.srcEl.hidden === false && s1.srcEl.textContent.indexOf('静态基准 10:03') !== -1, 'fallback marks static baseline source: ' + s1.srcEl.textContent);

  // 2) Both /quote and baseline unreachable -> never stuck on 补全中
  const s2 = runScenario({
    fetchImpl: () => Promise.reject(new Error('offline')),
  });
  await flush();
  assert(s2.emptyEl.hidden === false && s2.emptyEl.textContent === '实时不可达 · 昨日同期暂缺', 'double failure exits pending: ' + s2.emptyEl.textContent);
  assert(s2.emptyEl.textContent.indexOf('补全中') === -1, 'never stuck on 补全中');
  assert(s2.sameWrap.hidden === true && s2.chgWrap.hidden === true, 'never fakes full-day as same-time');

  // 3) /quote returns missing yest_same_yi, baseline fills it, then /quote recovers and clears static badge
  let liveReady = false;
  const s3 = runScenario({
    fetchImpl: (url) => {
      if (url.indexOf('turnover-baseline.json') !== -1) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ date: '2026-12-28', full_yi: 11346.1, today_yi: 3513.9, today_asof: '10:03', cum_yi: { '10:03': 3991.66, '14:59': 11221.24 } }) });
      }
      if (!liveReady) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ ts: 1798527578, items: [], turnover: { today_yi: 11529.9, yest_same_yi: null, yest_full_yi: 11346.1, prev_date: '2026-12-28', asof: '14:59' } }) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ts: 1798527638, items: [], turnover: { today_yi: 11639.0, yest_same_yi: 11346.1, chg_pct: 2.58, yest_full_yi: 11346.1, prev_date: '2026-12-28', asof: '15:00' } }) });
    },
  });
  await flush();
  assert(s3.sameWrap.hidden === false && s3.sameEl.textContent === '11221.2 亿', 'live missing yest_same_yi filled from baseline at 14:59: ' + s3.sameEl.textContent);
  liveReady = true;
  s3.advance(60000);
  s3.fire();
  await flush();
  assert(s3.srcEl.hidden === true && s3.sameEl.textContent === '11346.1 亿' && s3.chgEl.textContent === '+2.58%', 'recovery clears static badge and renders live values: ' + s3.sameEl.textContent + ' ' + s3.chgEl.textContent);
  console.log('OK');
})();
"""
    import os
    env = dict(os.environ, APP_JS_PATH=str(js))
    cp = subprocess.run([node, "-e", probe], env=env, capture_output=True, text=True, timeout=15)
    assert cp.returncode == 0, f"node failed:\nstdout={cp.stdout}\nstderr={cp.stderr}"
    assert "OK" in cp.stdout
