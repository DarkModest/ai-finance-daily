"""Offline regression tests for Slice B fixes (full-repo review 2026-12-28).

All network/data-source and LLM calls are mocked. Run with isolated pytest cache
and basetemp.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

import tools.fetch as F
from tools.lib.calendar_gate import (
    DEFAULT_HOLIDAYS_PATH,
    TradingCalendar,
    calendar_from_holidays_file,
    calendar_from_trade_dates,
    load_calendar,
    resolve_gate,
)
from tools.lib.constants import A_SHARE_INDEX_CODES, TZ_SHANGHAI
from tools.lib.fetch_policy import (
    CaptchaError,
    NonRetryableError,
    classify_exception,
    is_captcha_or_block,
    is_push2_block_error,
    is_push2_blocked,
    mark_push2_blocked,
    push2_blocked_reason,
    reset_push2_breaker,
)
from tools.sources import adapters as A
from tools.sources import market_cn_extra as mce
from tools.sources import overseas_multi as om
from tools.sources import turnover as tv


@pytest.fixture(autouse=True)
def _no_llm_calls(monkeypatch):
    """Never invoke real paid LLM ranking during run_fetch in these tests."""
    def _fake_rank(data, cfg):
        return (
            {
                "items": [],
                "generated_at": "2026-12-28T18:00:00+08:00",
                "count": 0,
                "mode": "disabled",
                "llm_available": False,
                "status": "disabled",
            },
            [],
        )

    monkeypatch.setattr("tools.rank_news.rank_news_data", _fake_rank, raising=False)
    reset_push2_breaker()
    yield
    reset_push2_breaker()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _spot_df(codes):
    rows = []
    for c in codes:
        rows.append(
            {
                "代码": c,
                "名称": f"指数{c}",
                "最新价": 101.0,
                "昨收": 100.0,
                "涨跌额": 1.0,
                "涨跌幅": 1.0,
                "今开": 100.5,
                "最高": 102.0,
                "最低": 99.5,
                "成交额": 5e10,
            }
        )
    return pd.DataFrame(rows)


def _good_indices(session_date="2025-06-13"):
    return [
        {
            "code": c,
            "name": n,
            "value": 100.0,
            "chg": 1.0,
            "chg_pct": 1.0,
            "prev_close": 99.0,
            "amount_yi": 5000.0,
            "session_date": session_date,
        }
        for c, n in [
            ("000001", "上证指数"),
            ("000680", "科创综指"),
            ("399006", "创业板指"),
            ("000688", "科创50"),
            ("899050", "北证50"),
        ]
    ]


def _base_fake_adapters(**over):
    base = dict(
        fetch_indices_akshare=lambda d: _good_indices(d),
        fetch_indices_easyquotation=lambda d: _good_indices(d),
        fetch_indices_akshare_daily=lambda d: _good_indices(d),
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_akshare=lambda: [
            {"code": "BK1", "name": "半导体", "chg_pct": 2.1, "leader_name": "北方华创"}
        ],
        fetch_breadth_akshare=lambda: {
            "up": 3000, "down": 1800, "flat": 200, "limit_up": 50,
            "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000,
        },
        fetch_sentiment_akshare=lambda d, lu: {
            "money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4,
            "limit_up_count": 50, "limit_broken": 12,
        },
        fetch_fund_flow_akshare=lambda: {
            "main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": None,
            "north_available": False, "north_status": "unavailable", "south_net_yi": 12.3,
        },
        fetch_news_cls=lambda: [
            {"title": "央行开展千亿逆回购操作稳定流动性", "source": "财联社",
             "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00", "url": None, "raw": ""}
        ],
        fetch_news_em=lambda: [],
        fetch_overseas_yfinance=lambda syms=None: (
            {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "chg_pct": 0.2}], "bond_fx": {}},
            None,
        ),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _run_fetch(tmp_path, cfg, fake, issue=date(2025, 6, 13), edition="evening", cal=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "locks").mkdir(exist_ok=True)
    out = tmp_path / "out.json"
    code, data = F.run_fetch(
        issue_date=issue,
        edition=edition,
        cfg=cfg,
        cal=cal or calendar_from_holidays_file(),
        now=datetime(issue.year, issue.month, issue.day, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=out,
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        adapters=fake,
        backoff=(0.0,),
        sleep_fn=lambda _: None,
        skip_gate=True,
    )
    return code, data


# --------------------------------------------------------------------------- #
# R-P1-03: index_zh_spot_em explicit symbol + full 5-index coverage
# --------------------------------------------------------------------------- #


def test_r_p1_03_spot_passes_explicit_symbol_and_covers_all_five(monkeypatch):
    calls: list = []

    def fake_spot(symbol="上证系列指数"):
        calls.append(symbol)
        return _spot_df(list(A_SHARE_INDEX_CODES))

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(index_zh_spot_em=fake_spot))
    rows = A.fetch_indices_akshare("2026-12-28")
    assert calls[0] == "沪深重要指数"
    assert [r["code"] for r in rows] == list(A_SHARE_INDEX_CODES)
    assert "399006" in {r["code"] for r in rows} and "899050" in {r["code"] for r in rows}


def test_r_p1_03_supplements_missing_sz_and_never_reports_partial_ok(monkeypatch):
    def fake_spot(symbol="沪深重要指数"):
        if symbol == "沪深重要指数":
            return _spot_df(["000001", "000680", "000688", "899050"])
        if symbol == "深证系列指数":
            return _spot_df(["399001", "399006"])
        return _spot_df(["000001"])

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(index_zh_spot_em=fake_spot))
    rows = A.fetch_indices_akshare("2026-12-28")
    assert {r["code"] for r in rows} == set(A_SHARE_INDEX_CODES)

    # Only 3 SH codes available anywhere -> raise EmptyDataError so run_fetch
    # degrades to L1/L2 rather than marking a partial 3-index spot result ok.
    monkeypatch.setitem(
        sys.modules, "akshare",
        SimpleNamespace(index_zh_spot_em=lambda symbol="沪深重要指数": _spot_df(["000001", "000680", "000688"])),
    )
    with pytest.raises(A.EmptyDataError, match="incomplete"):
        A.fetch_indices_akshare("2026-12-28")


# --------------------------------------------------------------------------- #
# R-P1-04: per-upstream circuit breaker keys (no eastmoney -> THS/legulegu cascade)
# --------------------------------------------------------------------------- #


def test_r_p1_04_eastmoney_captcha_does_not_trip_ths_or_legulegu(tmp_path, cfg, monkeypatch):
    called = {"ths": 0, "legu": 0, "sent": 0}

    def em_spot_fail(d):
        raise CaptchaError("eastmoney push2 验证码访问受限")

    def ths_sectors():
        called["ths"] += 1
        return [{"code": "BK1", "name": "半导体", "chg_pct": 2.1, "leader_name": "北方华创"}]

    def legu_breadth():
        called["legu"] += 1
        return {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "total_stocks": 5000}

    def sentiment(d, lu):
        called["sent"] += 1
        return {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4}

    fake = _base_fake_adapters(
        fetch_indices_akshare=em_spot_fail,
        fetch_sectors_akshare=ths_sectors,
        fetch_breadth_akshare=legu_breadth,
        fetch_sentiment_akshare=sentiment,
    )
    # Remove fetch_sectors_full so fetch.py uses fetch_sectors_akshare fallback path.
    code, data = _run_fetch(tmp_path, cfg, fake)
    assert data is not None
    assert called == {"ths": 1, "legu": 1, "sent": 1}
    prov = data["meta"]["provenance"]
    assert prov["a_share.sectors"]["status"] == "ok"
    assert prov["a_share.breadth"]["status"] == "ok"
    assert prov["a_share.indices"]["source"] == "easyquotation.sina"
    for entry in prov.values():
        assert "circuit_open:akshare:" not in str(entry.get("reason") or "")


def test_r_p1_04_ths_captcha_does_not_trip_legulegu_or_eastmoney_push2(tmp_path, cfg):
    def ths_fail():
        raise CaptchaError("同花顺验证码")

    fake = _base_fake_adapters(fetch_sectors_akshare=ths_fail)
    code, data = _run_fetch(tmp_path, cfg, fake)
    assert data is not None
    prov = data["meta"]["provenance"]
    assert prov["a_share.indices"]["status"] == "ok"
    assert prov["a_share.breadth"]["status"] == "ok"
    assert "legulegu" not in str(prov["a_share.breadth"].get("reason") or "") or "circuit_open" not in str(prov["a_share.breadth"].get("reason") or "")
    assert prov["a_share.sectors"]["status"] == "unavailable"
    sec_reason = str(prov["a_share.sectors"].get("reason") or "")
    assert "ths" in sec_reason and "circuit_open:akshare" not in sec_reason


# --------------------------------------------------------------------------- #
# R-P1-05: push2 block predicate, gated callers, ContextVar scoping
# --------------------------------------------------------------------------- #


def test_r_p1_05_push2_block_predicate_word_boundaries_and_unblocked():
    for false_s in (
        "error id=14032",
        "connect port 54290 failed",
        "unblocked endpoint ok",
        "push2 daykline: bad json body",
        "turnover push2his curl rc=0",
        "HTTP 404 Not Found",
    ):
        assert is_push2_block_error(false_s) is False, false_s
    for true_s in (
        "HTTP 429 Too Many Requests",
        "HTTP 403 Forbidden",
        "东方财富 push2 限流",
        "访问受限",
        "风控拦截",
        "验证码拦截",
        "RemoteDisconnected: remote end closed connection without response",
        "endpoint is blocked",
    ):
        assert is_push2_block_error(true_s) is True, true_s


class _UrlBytesResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_r_p1_05_main_flow_push2_no_breaker_trip_on_bad_json_or_404(monkeypatch):
    monkeypatch.setattr(A.urllib.request, "urlopen", lambda *a, **k: _UrlBytesResp(b"not-json"))
    with pytest.raises(ValueError):
        A._main_flow_push2()
    assert is_push2_blocked() is False

    def raise_404(*a, **k):
        raise urllib.error.HTTPError("https://push2his", 404, "Not Found", hdrs=None, fp=None)

    monkeypatch.setattr(A.urllib.request, "urlopen", raise_404)
    with pytest.raises(urllib.error.HTTPError):
        A._main_flow_push2()
    assert is_push2_blocked() is False

    def raise_429(*a, **k):
        raise urllib.error.HTTPError("https://push2his", 429, "Too Many Requests", hdrs=None, fp=None)

    monkeypatch.setattr(A.urllib.request, "urlopen", raise_429)
    with pytest.raises(A.Push2RateLimited):
        A._main_flow_push2()
    assert is_push2_blocked("push2his") is True
    assert is_push2_blocked("push2") is False


def test_r_p1_05_turnover_em_text_no_trip_on_404_or_missing_curl(monkeypatch):
    class _Resp404:
        status_code = 404
        text = "not found"

    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: _Resp404())
    monkeypatch.setattr(tv.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(
        tv.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    assert tv._em_text({"secid": "1.000001"}) is None
    assert is_push2_blocked() is False

    # requests fails with non-block HTTP 500 fallback and curl binary missing:
    # local missing curl binary must not trip upstream breaker.
    reset_push2_breaker()

    class _Resp500:
        status_code = 500
        text = "internal error"

    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: _Resp500())
    monkeypatch.setattr(tv.shutil, "which", lambda name: None)
    assert tv._em_text({"secid": "1.000001"}) is None
    assert is_push2_blocked() is False


def test_r_p1_05_contextvar_no_cross_thread_leak_or_reset():
    barrier = threading.Barrier(2)
    seen: dict[str, object] = {}

    def thread_a():
        mark_push2_blocked("threadA block")
        barrier.wait(timeout=5)
        # B calls reset inside its own context; A must still be blocked.
        barrier.wait(timeout=5)
        seen["a_still_blocked_after_b_reset"] = is_push2_blocked()
        seen["a_reason"] = push2_blocked_reason()

    def thread_b():
        seen["b_initially_blocked"] = is_push2_blocked()
        reset_push2_breaker()
        barrier.wait(timeout=5)
        barrier.wait(timeout=5)

    ta = threading.Thread(target=thread_a)
    tb = threading.Thread(target=thread_b)
    ta.start(); tb.start()
    ta.join(timeout=10); tb.join(timeout=10)
    assert seen["b_initially_blocked"] is False
    assert seen["a_still_blocked_after_b_reset"] is True
    assert seen["a_reason"] == "threadA block"

    # Scope isolation: nested fetch_run_scope restores outer context state.
    reset_push2_breaker()
    with A.fetch_run_scope():
        assert is_push2_blocked() is False
        mark_push2_blocked("inner scope")
        assert is_push2_blocked() is True
    assert is_push2_blocked() is False


# --------------------------------------------------------------------------- #
# R-P1-06: ^TNX shared scale factor
# --------------------------------------------------------------------------- #


def test_r_p1_06_tnx_scaled_value_and_bp_share_scale():
    q = om._mk_quote(42.50, 42.30, session_date="2026-12-28")
    us = om._build_us_obj({"TNX": q}, "2026-12-28T18:00:00+08:00")
    assert us["bond_fx"]["us10y_pct"] == pytest.approx(4.25)
    assert us["bond_fx"]["us10y_bp"] == 2  # +0.02% = +2bp, not +20bp

    q2 = om._mk_quote(4.28, 4.25, session_date="2026-12-28")
    us2 = om._build_us_obj({"TNX": q2}, "2026-12-28T18:00:00+08:00")
    assert us2["bond_fx"]["us10y_pct"] == pytest.approx(4.28)
    assert us2["bond_fx"]["us10y_bp"] == 3


# --------------------------------------------------------------------------- #
# R-P1-07: Stooq doesn't starve change-bearing quotes; value kept as fallback
# --------------------------------------------------------------------------- #


def test_r_p1_07_stooq_after_change_sources_and_value_kept(monkeypatch):
    order_idx = om.SOURCE_ORDER.index("stooq")
    assert order_idx > om.SOURCE_ORDER.index("sina")
    assert order_idx > om.SOURCE_ORDER.index("tencent")
    assert order_idx > om.SOURCE_ORDER.index("akshare")

    sdate = "2026-12-28"
    # Yahoo empty; sina supplies GSPC with chg; stooq supplies IXIC only (value-only)
    # and nobody else has IXIC -> IXIC keeps stooq value while GSPC has real change.
    monkeypatch.setattr(om, "_fetch_yahoo", lambda specs: {})
    monkeypatch.setattr(om, "_fetch_sina", lambda specs: {"GSPC": om._mk_quote(5900.0, 5880.0, session_date=sdate)})
    monkeypatch.setattr(om, "_fetch_stooq", lambda specs: {"IXIC": om._mk_quote(21000.0, None, session_date=sdate)})
    for name in om.SOURCE_ORDER:
        if name not in ("yahoo", "sina", "stooq"):
            monkeypatch.setattr(om, f"_fetch_{name}", lambda specs: {})

    us, _, _, prov = om.fetch_overseas_multi(now=datetime(2026, 12, 28, 20, 0, tzinfo=TZ_SHANGHAI))
    by_code = {i["code"]: i for i in us["indices"]}
    assert by_code["GSPC"]["chg_pct"] is not None and by_code["GSPC"]["prev_close"] == 5880.0
    assert by_code["IXIC"]["value"] == 21000.0  # Stooq-only value preserved
    assert prov["sina"]["status"] == "fallback"


def test_r_p1_07_provisional_changeless_quote_enriched_by_later_source(monkeypatch):
    # Force stooq before yfinance via SOURCE_ORDER override to prove enrichment path.
    custom_order = ["yahoo", "stooq", "yfinance"]
    monkeypatch.setattr(om, "SOURCE_ORDER", custom_order)
    for n in om.PROVIDER_BUDGET:
        monkeypatch.setitem(om.PROVIDER_BUDGET, n, 3)

    monkeypatch.setattr(om, "_fetch_yahoo", lambda specs: {})
    monkeypatch.setattr(
        om, "_fetch_stooq",
        lambda specs: {"GSPC": om._mk_quote(5900.0, None, session_date="2026-12-28")},
    )
    monkeypatch.setattr(
        om, "_fetch_yfinance",
        lambda specs: {"GSPC": om._mk_quote(5900.0, 5880.0, session_date="2026-12-28")},
    )
    us, _, _, prov = om.fetch_overseas_multi(now=datetime(2026, 12, 28, 20, 0, tzinfo=TZ_SHANGHAI))
    assert us["indices"][0]["value"] == 5900.0
    assert us["indices"][0]["prev_close"] == 5880.0
    assert us["indices"][0]["chg_pct"] is not None
    assert prov["yfinance"]["count"] >= 1


# --------------------------------------------------------------------------- #
# R-P2-01: weekday-aware freshness (Christmas/weekend span)
# --------------------------------------------------------------------------- #


def test_r_p2_01_weekday_freshness_boundaries():
    filled = {
        "a": {"value": 1.0, "chg": 0.01, "chg_pct": 0.44, "session_date": "2026-12-24"},
        "b": {"value": 1.0, "chg": 0.01, "chg_pct": 0.5, "session_date": "2026-12-22"},
        "c": {"value": 1.0, "chg": 0.01, "chg_pct": 0.6, "session_date": "2026-12-21"},
    }
    om._apply_freshness(filled, "2026-12-28T18:00:00+08:00")
    # Dec 24 -> Dec 28 has only Dec 25 as intervening weekday (1 <= 3): fresh.
    assert filled["a"]["chg_pct"] == 0.44 and "stale" not in filled["a"]
    # Dec 22 -> Dec 28 has 3 intervening weekdays (23,24,25): fresh at boundary.
    assert filled["b"]["chg_pct"] == 0.5 and "stale" not in filled["b"]
    # Dec 21 -> Dec 28 has 4 intervening weekdays (22,23,24,25): stale.
    assert filled["c"]["stale"] is True and filled["c"]["chg_pct"] is None and filled["c"]["chg"] is None

    # ``now`` injection override also supported.
    filled2 = {"x": {"value": 1.0, "chg_pct": 1.0, "session_date": "2026-12-24"}}
    om._apply_freshness(filled2, "2099-01-01T00:00:00+08:00", now=date(2026, 12, 28))
    assert filled2["x"]["chg_pct"] == 1.0


# --------------------------------------------------------------------------- #
# R-P2-09: industry_sw skipped when industry already filled
# --------------------------------------------------------------------------- #


def test_r_p2_09_industry_sw_skipped_after_ths_or_em(monkeypatch):
    sw_calls = []
    monkeypatch.setattr("akshare.stock_board_industry_name_ths", lambda *a, **k: pd.DataFrame())
    df_ths = pd.DataFrame([
        {"板块": f"行业{i}", "涨跌幅": 1.0, "总成交额": 10.0, "领涨股": "龙头"}
        for i in range(30)
    ])
    monkeypatch.setattr("akshare.stock_board_industry_summary_ths", lambda *a, **k: df_ths)
    monkeypatch.setattr("akshare.index_spot_sw", lambda *a, **k: sw_calls.append(1))
    monkeypatch.setattr("akshare.stock_board_concept_name_em", lambda *a, **k: pd.DataFrame([{
        "板块名称": "CPO", "板块代码": "BK1", "涨跌幅": 1.0,
    }]))
    boards, prov = mce.fetch_industry_boards_full()
    assert prov["industry_ths"]["status"] == "ok"
    assert prov["industry_em"]["status"] == "skipped"
    assert prov["industry_sw"]["status"] == "skipped"
    assert sw_calls == []

    # THS fails, EM fallback succeeds -> SW still skipped.
    reset_push2_breaker()
    monkeypatch.setattr("akshare.stock_board_industry_summary_ths", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ths down")))
    df_em = pd.DataFrame([{"板块名称": f"EM{i}", "板块代码": f"BK{i}", "涨跌幅": 0.5} for i in range(30)])
    monkeypatch.setattr("akshare.stock_board_industry_name_em", lambda *a, **k: df_em)
    _, prov2 = mce.fetch_industry_boards_full()
    assert prov2["industry_em"]["status"] == "ok"
    assert prov2["industry_sw"]["status"] == "skipped"
    assert sw_calls == []


# --------------------------------------------------------------------------- #
# R-P2-10: issue_date (CST default) + TradingCalendar SZSE margin lookback
# --------------------------------------------------------------------------- #


def test_r_p2_10_szse_crosses_spring_festival_without_wasted_calls(monkeypatch):
    cal = calendar_from_holidays_file()
    calls: list[str] = []
    monkeypatch.setattr(mce.time, "sleep", lambda s: None)
    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_sse", lambda *a, **k: pd.DataFrame())

    def fake_szse(date=None):
        calls.append(date)
        if date == "20270204":  # last trading day before 2027 Spring Festival (Feb 5-14 closed)
            return pd.DataFrame([{"融资余额": 10000.0, "融资买入额": 500.0, "融资融券余额": 10100.0}])
        raise AssertionError(f"unexpected non-trading / holiday SZSE query {date}")

    monkeypatch.setattr("akshare.stock_margin_szse", fake_szse)
    data, prov = mce.fetch_fund_extras(issue_date=date(2027, 2, 14), calendar=cal)
    assert calls == ["20270204"]
    assert data["margin"]["szse"]["date"] == "2027-02-04"
    assert prov["margin"]["status"] == "ok"


def test_r_p2_10_issue_date_drives_lhb_window_and_default_is_shanghai_date(monkeypatch):
    lhb_args = []
    sse_args = []
    monkeypatch.setattr(mce.time, "sleep", lambda s: None)
    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda **kw: lhb_args.append(kw) or pd.DataFrame())
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_sse", lambda **kw: sse_args.append(kw) or pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_szse", lambda **kw: pd.DataFrame())

    mce.fetch_fund_extras(issue_date=date(2027, 1, 10), calendar=calendar_from_holidays_file())
    assert lhb_args[0]["end_date"] == "20270110"
    assert sse_args[0]["end_date"] == "20270110"

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            # 2027-01-10 23:30 UTC == 2027-01-11 07:30 Shanghai -> CST date 2027-01-11.
            from datetime import timezone as _tz
            base = datetime(2027, 1, 10, 23, 30, tzinfo=_tz.utc)
            return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

    monkeypatch.setattr(mce, "datetime", _FixedDatetime)
    lhb_args.clear()
    mce.fetch_fund_extras(calendar=calendar_from_holidays_file())
    assert lhb_args[0]["end_date"] == "20270111"


# --------------------------------------------------------------------------- #
# R-P2-11: overseas_multi honours shared push2 breaker
# --------------------------------------------------------------------------- #


def test_r_p2_11_overseas_push2_skipped_when_already_blocked(monkeypatch):
    mark_push2_blocked("pre-existing 429")
    called = {"get": 0, "spot_em": 0}

    def fake_get(url, **kw):
        if "push2" in url:
            called["get"] += 1
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(om, "_get", fake_get)
    fake_ak = SimpleNamespace(index_global_spot_em=lambda: called.__setitem__("spot_em", called["spot_em"] + 1))
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    specs = [om.SPEC_BY_KEY["GSPC"], om.SPEC_BY_KEY["TNX"]]
    om._fetch_akshare(specs)
    assert called["get"] == 0 and called["spot_em"] == 0

    with pytest.raises(om.BlockedSource, match="push2_blocked"):
        om._fetch_eastmoney_kline(specs)
    assert called["get"] == 0


def test_r_p2_11_overseas_marks_push2_on_429_and_stops(monkeypatch):
    called = {"get": 0, "curl": 0}

    def fake_get(url, **kw):
        called["get"] += 1
        return SimpleNamespace(status_code=429, text="too many requests")

    monkeypatch.setattr(om, "_get", fake_get)
    monkeypatch.setattr(om.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(om.subprocess, "run", lambda *a, **k: called.__setitem__("curl", called["curl"] + 1))
    monkeypatch.setattr(om.time, "sleep", lambda s: None)

    specs = [om.SPEC_BY_KEY["TNX"], om.SPEC_BY_KEY["N225"]]
    out = om._fetch_eastmoney_kline(specs)
    assert out == {}
    assert is_push2_blocked() is True
    assert called["get"] == 1 and called["curl"] == 0  # second secid not requested


# --------------------------------------------------------------------------- #
# R-P2-12: legulegu per-card DOM parse + narrowed _CAPTCHA_RE
# --------------------------------------------------------------------------- #


def test_r_p2_12_legulegu_card_cannot_steal_neighbor_value():
    html = """<html><body>
      <div class="ma-metric-card"><span class="ma-metric-label">上涨</span></div>
      <div class="ma-metric-card"><span class="ma-metric-label">下跌</span><strong class="ma-metric-value">3000</strong></div>
      <div class="ma-metric-card"><span class="ma-metric-label">平盘</span><strong class="ma-metric-value">50</strong></div>
    </body></html>"""
    # 上涨 card lacks <strong> -> must NOT borrow 3000 from 下跌 card; should raise for missing up.
    with pytest.raises(NonRetryableError):
        A.parse_legulegu_market_activity_html(html)

    # With chart JSON providing totalUp, falling card value must still stay 3000.
    html2 = html.replace("<body>", '<body><script type="application/json" id="marketActivityChartData">{"totalUp": 712, "priceStop": 50}</script>')
    res = A.parse_legulegu_market_activity_html(html2)
    assert res["up"] == 712 and res["down"] == 3000 and res["flat"] == 50


def test_r_p2_12_captcha_regex_no_bare_cloudflare():
    assert is_captcha_or_block("Cloudflare CDN edge reached") is False
    assert is_captcha_or_block("Powered by Cloudflare Ray ID abc") is False
    assert classify_exception(Exception("Cloudflare worker generic error")) != "captcha"
    for true_s in ("cf-turnstile-response", "cf-chl widget", "recaptcha", "人机验证", "验证您是人类", "请完成滑块验证"):
        assert is_captcha_or_block(true_s) is True, true_s


# --------------------------------------------------------------------------- #
# R-P2-13: turnover finite/positive filters, sina date, stale < prev_td rejection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad_val", ["nan", "inf", "-inf", "0", "-123456"])
def test_r_p2_13_em_amount_rejects_nonfinite_or_nonpositive(monkeypatch, bad_val):
    payload = json.dumps({"data": {"klines": [f"2026-12-24,3900,3910,{bad_val}"]}})
    monkeypatch.setattr(tv, "_em_text", lambda params: payload)
    assert tv._em_amount_for_date("1.000001", "2026-12-24") is None


def test_r_p2_13_sina_turnover_has_date_and_filters_bad_values(monkeypatch):
    def line(code: str, amt: str, dt: str = "2026-12-24") -> str:
        parts = ["0"] * 32
        parts[0] = "name"
        parts[9] = amt
        parts[30] = dt
        return f'var hq_str_{code}="' + ",".join(parts) + '";'

    text = "\n".join([
        line("sh000001", "nan"),
        line("sz399001", "541126000000.0"),
    ])
    fake_resp = SimpleNamespace(status_code=200, content=text.encode("gb18030"))
    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: fake_resp)
    out = tv.fetch_live_sh_sz_amounts()
    assert out["sh_yi"] is None and out["sz_yi"] == pytest.approx(5411.3)
    assert out["date"] == "2026-12-24"

    text2 = "\n".join([line("sh000001", "600000000000.0", "2026-12-23")])
    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, content=text2.encode("gb18030")))
    assert tv.fetch_live_sh_sz_amounts()["date"] == "2026-12-23"


def test_r_p2_13_attach_prev_turnover_rejects_older_date(monkeypatch):
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 12000.0, "date": "2026-12-22", "source": "eastmoney_kline"})
    t = {"total_yi": 12500.0, "prev_yi": None, "chg_pct": None}
    tv.attach_prev_turnover(t, date(2026, 12, 24))
    assert t["prev_yi"] is None and t["chg_pct"] is None

    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 12000.0, "date": "2026-12-24", "source": "eastmoney_kline"})
    tv.attach_prev_turnover(t, date(2026, 12, 24))
    assert t["prev_yi"] == 12000.0 and t["prev_date"] == "2026-12-24"


def test_r_p2_13_run_fetch_blocks_prev_date_below_prev_td_but_accepts_equal(tmp_path, cfg):
    # Issue Friday 2025-06-13, prev_td = Thursday 2025-06-12, index session 2025-06-13.
    def stale_prev(turnover, prev_td):
        turnover["prev_yi"] = 10000.0
        turnover["chg_pct"] = 5.0
        turnover["prev_date"] = "2025-06-10"  # < prev_td (2025-06-12): stale
        turnover["prev_source"] = "eastmoney_kline"

    import unittest.mock as mock
    with mock.patch.object(F, "attach_prev_turnover", stale_prev):
        code, data = _run_fetch(tmp_path / "a", cfg, _base_fake_adapters())
    assert data["a_share"]["turnover"]["prev_yi"] is None
    assert data["a_share"]["turnover"]["chg_pct"] is None
    tp = data["meta"]["provenance"]["a_share.turnover_prev"]
    assert tp["status"] == "unavailable" and "stale prev turnover" in tp["reason"]

    def exact_prev(turnover, prev_td):
        turnover["prev_yi"] = 10000.0
        turnover["chg_pct"] = round((turnover["total_yi"] / 10000.0 - 1) * 100, 1)
        turnover["prev_date"] = prev_td.isoformat()
        turnover["prev_source"] = "eastmoney_kline"

    with mock.patch.object(F, "attach_prev_turnover", exact_prev):
        code2, data2 = _run_fetch(tmp_path / "b", cfg, _base_fake_adapters())
    assert data2["a_share"]["turnover"]["prev_yi"] == 10000.0
    assert data2["meta"]["provenance"]["a_share.turnover_prev"]["status"] == "ok"


# --------------------------------------------------------------------------- #
# R-P2-14: Yahoo pair alignment, Sina FX None date, JPKR stale propagation
# --------------------------------------------------------------------------- #


def test_r_p2_14_yahoo_filters_ts_and_closes_together(monkeypatch):
    # ts = [t0, t1, t2] where t2 has close=None -> session_date must be t1 (the last
    # non-null close's timestamp), and prev_close must be t0's close.
    from datetime import timezone
    t0 = int(datetime(2026, 12, 23, 21, 0, tzinfo=timezone.utc).timestamp())
    t1 = int(datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc).timestamp())
    t2 = int(datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc).timestamp())
    payload = json.dumps({
        "chart": {"result": [{
            "timestamp": [t0, t1, t2],
            "indicators": {"quote": [{"close": [100.0, 105.0, None]}]},
        }]}
    })
    monkeypatch.setattr(om, "_get", lambda *a, **k: SimpleNamespace(status_code=200, text=payload))
    spec = om.Spec("GSPC", "index", "US", "标普500", yahoo="^GSPC")
    out = om._fetch_yahoo([spec])
    q = out["GSPC"]
    assert q["value"] == 105.0 and q["prev_close"] == 100.0
    expected_sdate = datetime.fromtimestamp(t1, TZ_SHANGHAI).strftime("%Y-%m-%d")
    assert q["session_date"] == expected_sdate


def test_r_p2_14_sina_fx_missing_date_stays_none_and_jpkr_stale_propagates():
    q = om._parse_sina_line(
        "fx_susdjpy",
        "05:22:09,161.92,161.93,161.92,2400,161.91,162.00,161.76,161.92,美元兑日元,-0.01,-0.02,0.001,,163.98,152.10,,",
    )
    assert q is not None and q["session_date"] is None

    filled = {
        "N225": {**om._mk_quote(39000.0, 38900.0, session_date="2026-12-01"), "asof": "2026-12-28T18:00:00+08:00"},
        "KS11": {**om._mk_quote(2600.0, 2590.0, session_date="2026-12-01"), "asof": "2026-12-28T18:00:00+08:00"},
    }
    om._apply_freshness(filled, "2026-12-28T18:00:00+08:00")
    jp = om._build_jpkr_obj(filled, "2026-12-28T18:00:00+08:00")
    assert jp["nikkei_stale"] is True and jp["kospi_stale"] is True
    assert jp["nikkei_chg_pct"] is None and jp["kospi_chg_pct"] is None


# --------------------------------------------------------------------------- #
# R-P2-15: fetch_sectors_full fallback provenance + main status "fallback"
# --------------------------------------------------------------------------- #


def test_r_p2_15_sectors_fallback_updates_sub_provenance_and_main_status(tmp_path, cfg, monkeypatch):
    few_boards = [
        {"code": f"B{i}", "name": f"行业{i}", "chg_pct": 1.0, "board_type": "industry"}
        for i in range(5)
    ]
    fb_boards = [
        {"code": f"BK{i}", "name": f"全行{i}", "chg_pct": 1.0, "leader_name": "龙头", "board_type": "industry"}
        for i in range(30)
    ]
    fake_mce = SimpleNamespace(
        fetch_industry_boards_full=lambda: (few_boards, {"industry_ths": {"status": "unavailable", "count": 0}}),
    )
    monkeypatch.setitem(sys.modules, "tools.sources.market_cn_extra", fake_mce)
    import tools.sources as sources_pkg
    monkeypatch.setattr(sources_pkg, "market_cn_extra", fake_mce, raising=False)
    monkeypatch.setattr(A, "fetch_sectors_akshare", lambda: fb_boards)

    # Other network-touching A functions stubbed offline; real fetch_sectors_full runs.
    monkeypatch.setattr(A, "fetch_indices_akshare", lambda d: _good_indices(d))
    monkeypatch.setattr(A, "fetch_indices_tencent", lambda d: _good_indices(d))
    monkeypatch.setattr(A, "fetch_breadth_akshare", lambda: {"up": 3000, "down": 1800, "flat": 200, "total_stocks": 5000})
    monkeypatch.setattr(A, "fetch_breadth_full", lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5, "total_stocks": 5000, "source": "cls"})
    monkeypatch.setattr(A, "fetch_sentiment_akshare", lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4})
    monkeypatch.setattr(A, "fetch_fund_flow_akshare", lambda: {"main_net_yi": 1.0, "north_turnover_yi": 100.0})
    monkeypatch.setattr(A, "fetch_news_multi", lambda n=300: [
        {"title": "央行开展千亿逆回购操作稳定流动性", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00"}
    ])
    monkeypatch.setattr(A, "fetch_announcements_multi", lambda d: [])
    monkeypatch.setattr(A, "fetch_overseas_multi_chain", lambda c=None: (
        {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "chg_pct": 0.2}], "bond_fx": {}}, None
    ))
    monkeypatch.setattr(A, "fetch_market_extras", lambda: {})

    original_dict = A.LAST_SUB_PROVENANCE
    code, data = _run_fetch(tmp_path, cfg, A)
    assert data is not None
    assert A.LAST_SUB_PROVENANCE is original_dict  # module dict identity preserved
    prov = data["meta"]["provenance"]["a_share.sectors"]
    assert prov["status"] == "fallback"
    assert prov["sub_sources"]["sectors_akshare_fallback"]["status"] == "fallback"
    assert prov["sub_sources"]["sectors_akshare_fallback"]["count"] == 30
    # Same module dict still supports conftest-style .clear().
    A.LAST_SUB_PROVENANCE.clear()
    assert A.LAST_SUB_PROVENANCE == {}


# --------------------------------------------------------------------------- #
# R-P3-03: TradingCalendar.covers + partial-year _merge_holidays_fallback
# --------------------------------------------------------------------------- #


def test_r_p3_03_covers_partial_year_checks_bounds_and_merge_fills_tail(tmp_path):
    partial_dates = [
        (date(2026, 1, 2) + timedelta(days=i)).isoformat()
        for i in range(90)
        if (date(2026, 1, 2) + timedelta(days=i)).weekday() < 5
    ]
    cal = calendar_from_trade_dates(partial_dates, source="partial")
    assert cal.covers(date(2026, 2, 2)) is True
    assert cal.covers(date(2026, 10, 15)) is False  # was True with naive year check
    assert cal.covers(date(2027, 6, 1)) is False

    cache_file = tmp_path / "cache.json"
    cache_file.write_text(json.dumps({"source": "partial", "dates": partial_dates}), encoding="utf-8")
    merged = load_calendar(cache_path=cache_file, holidays_path=DEFAULT_HOLIDAYS_PATH, refresh=False)
    # 2026 partial head is filled from holidays_cn.json through Dec 31 without overwriting primary days.
    assert merged.is_trading_day(date(2026, 1, 5)) is True
    assert merged.covers(date(2026, 10, 9)) is True
    assert merged.is_trading_day(date(2026, 10, 9)) is True  # National Day holiday ended before Oct 9
    assert merged.is_trading_day(date(2026, 10, 1)) is False
    assert "calendar_fallback" in merged.source


def test_r_p3_03_resolve_gate_fails_closed_on_truncated_coverage():
    # Calendar ending mid-year with no holiday fallback: Dec 31 or tomorrow Jan 1 not covered.
    cal = calendar_from_trade_dates(["2026-06-11", "2026-06-12"])
    res = resolve_gate(
        issue_date=date(2026, 6, 25),
        edition="evening",
        now=datetime(2026, 6, 25, 17, 30, tzinfo=TZ_SHANGHAI),
        cal=cal,
    )
    assert res.exit_code == 30 and not res.allowed


# --------------------------------------------------------------------------- #
# R-P3-04: build_mainlines 证券 -> 券商 tag + no _allow dead field
# --------------------------------------------------------------------------- #


def test_r_p3_04_build_mainlines_normalizes_broker_tag(cfg):
    sectors = [{"name": "证券", "chg_pct": 1.2, "leader_name": "中信证券"}]
    out = F.build_mainlines(cfg, sectors, {"policy": [], "macro": [], "company": [], "flash": []})
    assert len(out) == 1
    assert "券商" in out[0]["tags"] and "证券" not in out[0]["tags"]
    assert "_allow" not in out[0] and "_pin" not in out[0]


# --------------------------------------------------------------------------- #
# R-P3-05: dynamic rolling start_date in fetch_overseas_akshare
# --------------------------------------------------------------------------- #


def test_r_p3_05_bond_yield_start_date_is_dynamic(monkeypatch):
    seen = {}

    def fake_bond(start_date=None):
        seen["start_date"] = start_date
        return pd.DataFrame([
            {"美国国债收益率10年": 4.20},
            {"美国国债收益率10年": 4.25},
        ])

    monkeypatch.setitem(
        sys.modules, "akshare",
        SimpleNamespace(index_global_spot_em=lambda: pd.DataFrame(), bond_zh_us_yield_em=fake_bond),
    )
    us, _ = A.fetch_overseas_akshare()
    expected = (datetime.now(TZ_SHANGHAI).date() - timedelta(days=45)).strftime("%Y%m%d")
    assert seen["start_date"] == expected and seen["start_date"] != "20261201"
    assert us["bond_fx"]["us10y_pct"] == 4.25 and us["bond_fx"]["us10y_bp"] == 5


# --------------------------------------------------------------------------- #
# R-P3-06: sector threshold 30%, turnover filter, easyquotation https
# --------------------------------------------------------------------------- #


def test_r_p3_06_sector_pct_threshold_30_matches_market_cn_extra(monkeypatch):
    reset_push2_breaker()
    rows = [{"板块": f"板块{i}", "板块代码": f"BK{i}", "涨跌幅": 1.0, "总成交额": 10.0} for i in range(32)]
    rows[0]["涨跌幅"] = 25.0   # >20% but <=30% -> keep
    rows[1]["涨跌幅"] = 35.0   # >30% -> drop
    df = pd.DataFrame(rows)
    monkeypatch.setitem(
        sys.modules, "akshare",
        SimpleNamespace(stock_board_industry_summary_ths=lambda: df),
    )
    out = A.fetch_sectors_akshare()
    names = {r["name"] for r in out}
    assert "板块0" in names and "板块1" not in names


def test_r_p3_06_easyquotation_uses_https_and_keeps_small_positive_amount(monkeypatch):
    seen_urls = []

    class FakeSina:
        __module__ = "easyquotation.sina"

        def __init__(self):
            self._session = None

        @property
        def stock_api(self):
            return "http://hq.sinajs.cn/rn=1&list="

        def _get_headers(self):
            return {"Referer": "http://finance.sina.com.cn/"}

        def stocks(self, syms, prefix=True):
            seen_urls.append(self.stock_api)
            return {
                sym: {
                    "now": 1000.0, "close": 990.0, "open": 995.0, "high": 1005.0, "low": 990.0,
                    "volume": 0.5e8 if sym == "bj899050" else 5e10,  # 0.5亿 < old 1亿 cutoff
                    "date": "2026-12-28",
                }
                for sym in syms
            }

    fake_eq = SimpleNamespace(use=lambda src: FakeSina())
    monkeypatch.setitem(sys.modules, "easyquotation", fake_eq)
    rows = A.fetch_indices_easyquotation("2026-12-28")
    assert seen_urls and seen_urls[0].startswith("https://hq.sinajs.cn/")
    assert len(rows) == 5
    bj = next(r for r in rows if r["code"] == "899050")
    assert bj["amount_yi"] == 0.5  # no longer dropped by <=1亿 filter


# --------------------------------------------------------------------------- #
# R-P3-07: ThreadPoolExecutor bounded lifecycle + cooperative deadline
# --------------------------------------------------------------------------- #


def test_r_p3_07_timed_out_source_cooperative_deadline_and_pool_cleanup(monkeypatch):
    monkeypatch.setitem(om.PROVIDER_BUDGET, "yahoo", 0.15)
    calls = []

    def slow_yahoo(specs):
        for i in range(50):
            if om._past_deadline():
                break
            calls.append(i)
            time.sleep(0.02)
        return {}

    monkeypatch.setattr(om, "_fetch_yahoo", slow_yahoo)
    for n in om.SOURCE_ORDER:
        if n != "yahoo":
            monkeypatch.setattr(om, f"_fetch_{n}", lambda specs: {})

    t0 = time.monotonic()
    with pytest.raises(RuntimeError):
        om.fetch_overseas_multi(now=datetime(2026, 12, 28, 20, 0, tzinfo=TZ_SHANGHAI))
    elapsed = time.monotonic() - t0
    # Orchestrator abandoned yahoo at its 0.15s budget (did not wait for 50*0.02=1s loop).
    assert elapsed < 1.5
    time.sleep(0.15)
    assert 0 < len(calls) < 50  # worker stopped issuing work via propagated deadline


# --------------------------------------------------------------------------- #
# R-P3-08: _main_flow_efinance capital-flow fallback intentionally preserved
# --------------------------------------------------------------------------- #


def test_r_p3_08_capital_flow_efinance_fallback_preserved(monkeypatch):
    def boom():
        raise RuntimeError("push2 unavailable")

    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: None)
    monkeypatch.setattr(A, "_main_flow_push2", boom)
    monkeypatch.setattr(A, "_main_flow_akshare", lambda: None)
    monkeypatch.setattr(A, "_main_flow_efinance", lambda: {"main_net_yi": 23.4, "main_net_pct": None, "main_net_date": "2026-12-28"})
    monkeypatch.setattr(A, "_hsgt_summary", lambda: {})
    monkeypatch.setattr(A, "_north_turnover", lambda: None)
    out = A.fetch_fund_flow_akshare()
    assert out["main_net_yi"] == 23.4
    assert out["main_source"] == "efinance.get_realtime_quotes"


# --------------------------------------------------------------------------- #
# R-P3-16 (Slice B fetch.py part): _DOTENV_LOADED non-destructive, repairable
# --------------------------------------------------------------------------- #


def test_r_p3_16_fetch_dotenv_idempotent_nondestructive_and_repairs(tmp_path, monkeypatch):
    assert hasattr(F, "_DOTENV_LOADED") and isinstance(F._DOTENV_LOADED, bool)
    env_file = tmp_path / ".env"
    key1, key2 = "SLICE_B_FAKE_KEY_ONE", "SLICE_B_FAKE_KEY_TWO"
    env_file.write_text(f"{key1}=from_dotenv_1\n", encoding="utf-8")
    monkeypatch.delenv(key1, raising=False)
    monkeypatch.delenv(key2, raising=False)
    monkeypatch.setattr(F, "_DOTENV_CACHE", None)
    monkeypatch.setattr(F, "_DOTENV_LOADED", False)

    F._load_dotenv(env_file)
    assert F._DOTENV_LOADED is True and os.environ.get(key1) == "from_dotenv_1"

    # Simulate env var lost/cleared after initial load without resetting flag:
    # _load_dotenv must repair it even though _DOTENV_LOADED is still True.
    monkeypatch.delenv(key1, raising=False)
    F._load_dotenv(env_file)
    assert os.environ.get(key1) == "from_dotenv_1"

    # Process env always wins over dotenv.
    monkeypatch.setenv(key1, "real_process_env")
    F._load_dotenv(env_file)
    assert os.environ[key1] == "real_process_env"

    # Updated .env file (mtime bumped) loads new missing key without clobbering key1.
    env_file.write_text(f"{key1}=changed_file\n{key2}=added_later\n", encoding="utf-8")
    import os as _os
    st = env_file.stat()
    _os.utime(env_file, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    F._load_dotenv(env_file)
    assert os.environ[key1] == "real_process_env"
    assert os.environ[key2] == "added_later"

    # conftest-style reset of _DOTENV_LOADED keeps module attribute a bool.
    monkeypatch.setattr(F, "_DOTENV_LOADED", False)
    F._load_dotenv(env_file)
    assert F._DOTENV_LOADED is True


# --------------------------------------------------------------------------- #
# R-P3-21 (Slice B part): clock injection for overseas freshness tests
# --------------------------------------------------------------------------- #


def test_r_p3_21_fetch_overseas_accepts_explicit_now_and_asof(monkeypatch):
    monkeypatch.setattr(om, "SOURCE_ORDER", ["yahoo"])
    monkeypatch.setattr(
        om, "_fetch_yahoo",
        lambda specs: {"GSPC": om._mk_quote(5900.0, 5880.0, session_date="2026-12-24")},
    )
    # Fixed `asof` overrides wall clock so Dec 24 session stays fresh on Dec 28.
    us, _, _, _ = om.fetch_overseas_multi(asof="2026-12-28T18:00:00+08:00")
    assert us["indices"][0]["chg_pct"] is not None


# --------------------------------------------------------------------------- #
# Round 3 Slice B regressions (NR-P2-06, NR-P3-08, R-P1-05, R-P2-15)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw,prev,chg,exp_pct,exp_bp", [
    (42.5, 42.3, None, 4.25, 2),
    (4.25, 4.20, None, 4.25, 5),
    (4.25, 4.15, None, 4.25, 10),
    (0, 4.20, None, None, None),
    (-1, 4.20, None, None, None),
    (4.25, 0, None, 4.25, None),
    (4.25, -1, None, 4.25, None),
    (4.25, None, None, 4.25, None),
    (4.25, float("nan"), None, 4.25, None),
    (4.25, float("inf"), None, 4.25, None),
    (4.25, True, None, 4.25, None),
    (4.25, False, None, 4.25, None),
    (15.0, 1.5, None, 15.0, None),
    (1.2, 12.0, None, 1.2, None),
    (20.0, 20.1, None, 20.0, None),
    (20.1, 20.0, None, 2.01, None),
    (19.9, 2.0, None, 19.9, None),
    (20.0, 2.0, None, 20.0, None),
    (14.9, 1.5, None, 14.9, None),
    (15.1, 1.5, None, 15.1, None),
    (42.5, 4.20, 0.2, 4.25, None),
    (None, 4.20, None, None, None),
    (float("nan"), 4.20, None, None, None),
    (float("inf"), 4.20, None, None, None),
    (True, 4.20, None, None, None),
    (False, 4.20, None, None, None),
])
def test_r3_nr_p2_06_us10y_scale_and_positive_matrix(raw, prev, chg, exp_pct, exp_bp):
    tnx = {"TNX": {"value": raw, "prev_close": prev, "chg": chg, "stale": False}}
    us = om._build_us_obj(tnx, "2026-12-28T18:00:00+08:00")
    if exp_pct is None:
        assert us is None or us["bond_fx"]["us10y_pct"] is None
        if us is not None:
            assert us["bond_fx"]["us10y_bp"] is None
    else:
        assert us["bond_fx"]["us10y_pct"] == exp_pct
        assert us["bond_fx"]["us10y_bp"] == exp_bp


def test_r3_nr_p2_06_us10y_stale_yields_none_bp():
    tnx = {"TNX": {"value": 42.5, "prev_close": 42.3, "chg": 0.2, "stale": True}}
    assert om._build_us_obj(tnx, "2026-12-28T18:00:00+08:00")["bond_fx"]["us10y_bp"] is None


@pytest.mark.parametrize("bad_total", [True, False])
def test_r3_turnover_total_yi_bool_rejected(monkeypatch, bad_total):
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 8000.0, "date": "2026-12-25"})
    t = {"total_yi": bad_total, "prev_yi": None, "chg_pct": None}
    tv.attach_prev_turnover(t, date(2026, 12, 25))
    assert t["prev_yi"] is None and t["chg_pct"] is None


@pytest.mark.parametrize("got_date", [None, "", "   ", "2026-12-24", "bad"])
def test_r3_attach_prev_turnover_missing_or_empty_date_rejected(monkeypatch, got_date):
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 8000.0, "date": got_date})
    t = {"total_yi": 8000.0, "prev_yi": None, "chg_pct": None}
    tv.attach_prev_turnover(t, date(2026, 12, 25))
    assert t["prev_yi"] is None and t["chg_pct"] is None


@pytest.mark.parametrize("sh_date", ["2026-12-29", "", "2026-02-29", "not-a-date"])
def test_r3_fetch_live_sh_sz_drops_bad_date_amounts(monkeypatch, sh_date):
    sina_body = (
        'var hq_str_sh000001="上证指数,1,2,3,4,5,6,7,8,500000000000,'
        + ",".join(["0"] * 20) + f',{sh_date},15:00:00,00";\n'
        'var hq_str_sz399001="深证成指,1,2,3,4,5,6,7,8,600000000000,'
        + ",".join(["0"] * 20) + ',2026-12-25,15:00:00,00";\n'
    )
    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, content=sina_body.encode("gb18030")))
    out = tv.fetch_live_sh_sz_amounts(target_date=date(2026, 12, 28))
    assert out == {"sh_yi": None, "sz_yi": 6000.0, "date": "2026-12-25"}


def test_r3_run_fetch_turnover_sum_overflow_rejected(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(F, "attach_prev_turnover", lambda t, d: t)

    def _no_amt_indices(d):
        rows = _good_indices(d)
        for r in rows:
            r["amount_yi"] = None
        return rows

    fake = _base_fake_adapters(
        fetch_indices_akshare=_no_amt_indices,
        fetch_indices_easyquotation=_no_amt_indices,
        fetch_indices_akshare_daily=_no_amt_indices,
        fetch_turnover_amounts=lambda: {"sh_yi": 1e308, "sz_yi": 1e308},
    )
    code, data = _run_fetch(tmp_path / "ovf", cfg, fake)
    assert data["a_share"]["turnover"]["total_yi"] is None


def test_r3_push2_reset_regex_connection_scoped():
    for s in ("please reset cache", "reset password failed", "obj.reset()", "cache reset", "button.reset: clicked"):
        assert is_push2_block_error(s) is False, s
    for s in ("connection reset", "Connection reset by peer", "ECONNRESET", "read: connection reset",
              "push2.eastmoney.com reset", "ConnectionResetError: [WinError 10054] boom"):
        assert is_push2_block_error(s) is True, s


def test_r3_scoped_dict_json_serializable_and_both_extras_isolated():
    assert isinstance(A.LAST_OVERSEAS_EXTRAS, dict) and isinstance(om.LAST_OVERSEAS_EXTRAS, dict)
    A.LAST_OVERSEAS_EXTRAS.clear()
    om.LAST_OVERSEAS_EXTRAS.clear()
    A.LAST_OVERSEAS_EXTRAS["k"] = 1
    om.LAST_OVERSEAS_EXTRAS["ok"] = 1
    assert json.dumps(A.LAST_OVERSEAS_EXTRAS) == '{"k": 1}'
    assert json.dumps(om.LAST_OVERSEAS_EXTRAS) == '{"ok": 1}'
    with A.fetch_run_scope():
        assert json.dumps(A.LAST_OVERSEAS_EXTRAS) == "{}"
        assert json.dumps(om.LAST_OVERSEAS_EXTRAS) == "{}"
        A.LAST_OVERSEAS_EXTRAS["in_a"] = 2
        om.LAST_OVERSEAS_EXTRAS["in_om"] = 2
        assert json.dumps(A.LAST_OVERSEAS_EXTRAS) == '{"in_a": 2}'
        assert json.dumps(om.LAST_OVERSEAS_EXTRAS) == '{"in_om": 2}'
    assert json.dumps(A.LAST_OVERSEAS_EXTRAS) == '{"k": 1}'
    assert json.dumps(om.LAST_OVERSEAS_EXTRAS) == '{"ok": 1}'
    A.LAST_OVERSEAS_EXTRAS.clear()
    om.LAST_OVERSEAS_EXTRAS.clear()
