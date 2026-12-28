"""Focused tests for shared per-run push2 circuit breaker and industry-board caching."""
from __future__ import annotations

import sys
from datetime import date, datetime
from types import SimpleNamespace

import pytest

import tools.sources as sources_pkg
from tools.fetch import run_fetch
from tools.lib.calendar_gate import calendar_from_holidays_file
from tools.lib.constants import TZ_SHANGHAI
from tools.lib.fetch_policy import (
    EmptyDataError,
    NonRetryableError,
    is_push2_blocked,
    mark_push2_blocked,
    reset_push2_breaker,
)
from tools.sources import adapters as A
from tools.sources import turnover as tv


def _cal():
    return calendar_from_holidays_file()


def test_index_zh_daily_em_aborts_on_first_push2_block(monkeypatch):
    calls: list[str] = []

    def fail_daily(symbol=None):
        calls.append(symbol)
        raise RuntimeError("Remote end closed connection without response")

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(index_zh_daily_em=fail_daily))
    with pytest.raises(EmptyDataError):
        A.fetch_indices_akshare_daily("2026-12-27")

    assert len(calls) == 1
    assert is_push2_blocked("push2his") is True
    assert is_push2_blocked("push2") is False

    # Calling again while push2his blocked short-circuits before hitting akshare at all.
    with pytest.raises(NonRetryableError, match="push2_blocked"):
        A.fetch_indices_akshare_daily("2026-12-27")
    assert len(calls) == 1


def test_em_host_breakers_independent_across_subdomains(monkeypatch):
    """push2 failure trips push2 ONLY and never starves push2his / push2ex / datacenter."""
    import pandas as pd

    calls = {"spot": 0, "daily": 0, "sectors_em": 0, "fflow_http": 0, "turnover_http": 0}

    def spot_block(symbol=None):
        calls["spot"] += 1
        raise RuntimeError("东方财富 push2 行情服务器断开了连接，当前 IP 被临时限流")

    def daily_ok(symbol=None):
        calls["daily"] += 1
        return pd.DataFrame([
            {"date": "2026-12-24", "open": 3900.0, "close": 3900.0, "high": 3910.0, "low": 3880.0, "amount": 5e11},
            {"date": "2026-12-25", "open": 3900.0, "close": 3910.0, "high": 3920.0, "low": 3890.0, "amount": 5e11},
        ])

    def sectors_em_must_skip():
        calls["sectors_em"] += 1
        raise AssertionError("sectors EM (push2) should be skipped when push2 is blocked")

    class _FflowResp:
        status_code = 200

        def read(self):
            return b'{"data":{"klines":["2026-12-25,100000000.0,1,2,3,4,-1.2,0,0,0,0,1,0,1,0"]}}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fflow_http_ok(*a, **k):
        calls["fflow_http"] += 1
        return _FflowResp()

    class _TurnoverResp:
        status_code = 200
        text = '{"data":{"klines":["2026-12-24,3900,3900,1,50000000000.0"]}}'

    def turnover_http_ok(*a, **k):
        calls["turnover_http"] += 1
        return _TurnoverResp()

    monkeypatch.setitem(
        sys.modules,
        "akshare",
        SimpleNamespace(
            index_zh_spot_em=spot_block,
            index_zh_daily_em=daily_ok,
            stock_board_industry_summary_ths=lambda: None,
            stock_board_industry_name_em=sectors_em_must_skip,
        ),
    )
    monkeypatch.setattr(A.urllib.request, "urlopen", fflow_http_ok)
    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: (_ for _ in ()).throw(A.Push2RateLimited("no tencent in this test")), raising=False)
    monkeypatch.setattr(A, "_main_flow_akshare", lambda: None)
    monkeypatch.setattr(A, "_main_flow_efinance", lambda: None)
    monkeypatch.setattr(A, "_hsgt_summary", lambda: {"south_net_yi": None, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "north_reason": "x"})
    monkeypatch.setattr(A, "_north_turnover", lambda: {"north_turnover_yi": 1200.0, "north_turnover_source": "dc", "north_turnover_date": "2026-12-24"})
    monkeypatch.setattr(tv.requests, "get", turnover_http_ok)

    with pytest.raises(RuntimeError):
        A.fetch_indices_akshare("2026-12-27")
    assert is_push2_blocked("push2") is True
    assert is_push2_blocked("push2his") is False
    assert is_push2_blocked("push2ex") is False
    assert is_push2_blocked("datacenter") is False

    # push2his daily klines and turnover are NOT skipped by push2 block.
    assert len(A.fetch_indices_akshare_daily("2026-12-25")) >= 1
    assert tv._em_amount_for_date("1.000001", "2026-12-24") is not None
    with pytest.raises(Exception):
        A.fetch_sectors_akshare()

    # push2his fflow is NOT skipped by push2 block and succeeds.
    cap = A.fetch_fund_flow_akshare()
    assert cap["north_turnover_yi"] == 1200.0
    assert cap["south_net_yi"] is None
    if calls["fflow_http"]:
        assert cap["main_net_yi"] is not None

    assert calls["spot"] == 1
    assert calls["daily"] >= 1
    assert calls["sectors_em"] == 0
    assert calls["turnover_http"] >= 1

    # Now trip push2his: its own consumers skip while push2/datacenter state stays independent.
    mark_push2_blocked("push2his 502 test", host="push2his")
    assert is_push2_blocked("push2his") is True and is_push2_blocked("push2") is True
    assert tv._em_text({"secid": "1.000001"}) is None
    prev_turnover_calls = calls["turnover_http"]
    assert tv._em_text({"secid": "1.000001"}) is None
    assert calls["turnover_http"] == prev_turnover_calls


def test_run_fetch_caches_industry_boards_and_resets_breaker(tmp_path, cfg, monkeypatch):
    board_calls = {"count": 0}

    def fake_boards():
        board_calls["count"] += 1
        rows = [
            {"code": f"BK{i:03d}", "name": f"行业{i:02d}", "chg_pct": 1.0, "board_type": "industry"}
            for i in range(30)
        ] + [{"code": "C1", "name": "CPO", "chg_pct": 2.5, "board_type": "concept"}]
        return rows, {"industry_ths": {"status": "ok", "count": 30}, "industry_em": {"status": "skipped", "count": 0}}

    fake_mce = SimpleNamespace(
        fetch_industry_boards_full=fake_boards,
        fetch_fund_extras=lambda: ({"industry_flow": [], "lhb": [], "dt_pool": [], "margin": {}}, {"margin": {"status": "ok", "count": 0}}),
        fetch_announcements=lambda d: ([], {}),
    )
    monkeypatch.setitem(sys.modules, "tools.sources.market_cn_extra", fake_mce)
    monkeypatch.setattr(sources_pkg, "market_cn_extra", fake_mce, raising=False)

    fake_idx = [
        {"code": "000001", "name": "上证指数", "value": 3400.0, "chg": 10.0, "chg_pct": 0.3, "amount_yi": 5000.0, "session_date": "2025-06-13"},
        {"code": "399001", "name": "深证成指", "value": 10500.0, "chg": 50.0, "chg_pct": 0.5, "amount_yi": 6000.0, "session_date": "2025-06-13"},
        {"code": "399006", "name": "创业板指", "value": 2100.0, "chg": 20.0, "chg_pct": 1.0, "amount_yi": 2000.0, "session_date": "2025-06-13"},
    ]
    monkeypatch.setattr(A, "fetch_indices_akshare", lambda d: fake_idx)
    monkeypatch.setattr(A, "fetch_indices_tencent", lambda d: fake_idx, raising=False)
    monkeypatch.setattr(A, "fetch_breadth_akshare", lambda: {"up": 3000, "down": 1500, "flat": 200, "limit_up": 50, "limit_down": 5, "total_stocks": 4700})
    monkeypatch.setattr(A, "fetch_breadth_full", lambda: {"up": 3000, "down": 1500, "flat": 200, "limit_up": 50, "limit_down": 5, "total_stocks": 4700, "source": "cls"}, raising=False)
    monkeypatch.setattr(A, "fetch_sentiment_akshare", lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 75.0, "max_streak": 4, "limit_up_count": 50, "limit_broken": 10})
    monkeypatch.setattr(A, "fetch_fund_flow_akshare", lambda: {"main_net_yi": None, "main_net_pct": None, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "north_turnover_yi": 1200.0, "south_net_yi": 6.6})
    monkeypatch.setattr(A, "fetch_news_multi", lambda n=300: [{"title": "央行发布最新货币政策报告", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00"}])
    monkeypatch.setattr(A, "fetch_overseas_multi_chain", lambda c=None: ({"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "chg_pct": 0.2}], "bond_fx": {}}, None))
    monkeypatch.setattr("tools.fetch.attach_prev_turnover", lambda t, d: t)

    # Pre-trip breaker to prove run_fetch resets it at start.
    mark_push2_blocked("stale block from prior run")
    seen_blocked_at_indices = []
    orig_indices = A.fetch_indices_tencent

    def spy_indices(d):
        seen_blocked_at_indices.append(is_push2_blocked("push2"))
        return orig_indices(d)

    monkeypatch.setattr(A, "fetch_indices_tencent", spy_indices)

    code, data = run_fetch(
        issue_date=date(2025, 6, 13),
        edition="evening",
        cfg=cfg,
        cal=_cal(),
        now=datetime(2025, 6, 13, 18, 0, tzinfo=TZ_SHANGHAI),
        out_path=tmp_path / "data.json",
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        skip_gate=True,
        adapters=A,
        sleep_fn=lambda _: None,
    )
    assert data is not None
    assert seen_blocked_at_indices == [False]
    assert board_calls["count"] == 1
    assert len(data["a_share"]["sectors"]) == 30
    assert len(data["market_extras"]["concept_boards"]) == 1

    # Verify cache isolation: mutating returned list/dict from first caller does not affect second.
    with A.fetch_run_scope():
        s1 = A.fetch_sectors_full()
        s1[0]["name"] = "MUTATED"
        m1 = A.fetch_market_extras()
        assert m1["concept_boards"][0]["name"] == "CPO"
        raw2, _ = A._fetch_industry_boards_cached(fake_mce)
        assert raw2[0]["name"] == "行业00"
    assert board_calls["count"] == 2
