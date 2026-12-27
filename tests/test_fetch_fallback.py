from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from tools.fetch import run_fetch
from tools.lib.calendar_gate import calendar_from_holidays_file
from tools.lib.constants import EXIT_HARD_FAIL, EXIT_LOCK_BUSY, EXIT_OK, EXIT_PARTIAL, TZ_SHANGHAI
from tools.lib.fetch_policy import CaptchaError, NonRetryableError, ProviderCircuitBreaker, RetryableError, call_with_retry
from tools.lib.io_utils import FileLock
from tools.lib.logger import JsonlLogger


def _good_indices():
    return [
        {"code": "000001", "name": "上证指数", "value": 3400.0, "chg": 10.0, "chg_pct": 0.29, "prev_close": 3390.0, "amount_yi": 5000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000680", "name": "科创综指", "value": 1450.0, "chg": 3.0, "chg_pct": 0.21, "prev_close": 1447.0, "amount_yi": 6000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "399006", "name": "创业板指", "value": 2200.0, "chg": 20.0, "chg_pct": 0.92, "prev_close": 2180.0, "amount_yi": 2500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000688", "name": "科创50", "value": 1000.0, "chg": 5.0, "chg_pct": 0.50, "prev_close": 995.0, "amount_yi": 500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "899050", "name": "北证50", "value": 1100.0, "chg": -2.0, "chg_pct": -0.18, "prev_close": 1102.0, "amount_yi": 150.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
    ]


def test_retry_on_429_and_circuit_break_on_captcha():
    calls = {"n": 0}
    breaker = ProviderCircuitBreaker(failure_threshold=3)

    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise RetryableError("HTTP 429 rate limit")
        return "ok"

    res, attempts, _ = call_with_retry("prov", flaky, retries=2, backoff=(0.0,), breaker=breaker, sleep_fn=lambda _: None)
    assert res == "ok" and attempts == 2

    cap_calls = {"n": 0}

    def captcha_fn():
        cap_calls["n"] += 1
        raise CaptchaError("验证码 intercept")

    try:
        call_with_retry("cls", captcha_fn, retries=3, backoff=(0.0,), breaker=breaker, sleep_fn=lambda _: None)
    except CaptchaError:
        pass
    assert cap_calls["n"] == 1
    assert breaker.is_open("cls") is True

    # 403 must not retry
    f403 = {"n": 0}

    def err403():
        f403["n"] += 1
        raise NonRetryableError("HTTP 403 Forbidden")

    try:
        call_with_retry("bad", err403, retries=3, backoff=(0.0,), sleep_fn=lambda _: None)
    except NonRetryableError:
        pass
    assert f403["n"] == 1


def test_fetch_fallback_and_partial_degrade_no_zero_fill(tmp_path, cfg):
    cal = calendar_from_holidays_file()
    fake = SimpleNamespace(
        fetch_indices_akshare=lambda d: (_ for _ in ()).throw(RetryableError("timeout")),
        fetch_indices_easyquotation=lambda d: _good_indices(),
        fetch_indices_akshare_daily=lambda d: [],
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_akshare=lambda: [{"code": "BK1", "name": "半导体", "chg_pct": 2.1, "leader_name": "北方华创", "leader_chg_pct": 4.0}],
        fetch_breadth_akshare=lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000},
        fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4, "limit_up_count": 50, "limit_broken": 12},
        fetch_fund_flow_akshare=lambda: {"main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "south_net_yi": 12.3, "hsgt_turnover_yi": None},
        fetch_news_cls=lambda: (_ for _ in ()).throw(CaptchaError("验证码")),
        fetch_news_em=lambda: (_ for _ in ()).throw(NonRetryableError("403")),
        fetch_overseas_yfinance=lambda syms=None: (_ for _ in ()).throw(RetryableError("429")),
    )
    out = tmp_path / "out.json"
    code, data = run_fetch(
        issue_date=date(2025, 6, 13),
        edition="evening",
        cfg=cfg,
        cal=cal,
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=out,
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        adapters=fake,
        backoff=(0.0,),
        sleep_fn=lambda _: None,
    )
    assert code == EXIT_PARTIAL
    assert out.is_file()
    assert data["meta"]["provenance"]["a_share.indices"]["source"] == "easyquotation.sina"
    assert data["meta"]["provenance"]["a_share.indices"]["status"] == "fallback"
    assert {r["code"] for r in data["a_share"]["indices"]} == {"000001", "000680", "399006", "000688", "899050"}
    assert data["a_share"]["capital"]["north_net_yi"] is None
    assert data["us"] is None and data["jpkr"] is None
    assert data["a_share"]["turnover"]["total_yi"] == 11000.0  # sh 5000 + sz 6000 only


def test_fetch_all_fail_returns_30_no_file(tmp_path, cfg):
    cal = calendar_from_holidays_file()
    boom = lambda *a, **kw: (_ for _ in ()).throw(NonRetryableError("down"))
    fake = SimpleNamespace(
        fetch_indices_akshare=boom,
        fetch_indices_easyquotation=boom,
        fetch_indices_akshare_daily=boom,
        fetch_sectors_akshare=boom,
        fetch_breadth_akshare=boom,
        fetch_sentiment_akshare=boom,
        fetch_fund_flow_akshare=boom,
        fetch_news_cls=boom,
        fetch_news_em=boom,
        fetch_overseas_yfinance=boom,
    )
    out = tmp_path / "should_not_exist.json"
    code, data = run_fetch(
        issue_date=date(2025, 6, 13),
        edition="evening",
        cfg=cfg,
        cal=cal,
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=out,
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        adapters=fake,
        backoff=(0.0,),
        sleep_fn=lambda _: None,
    )
    assert code == EXIT_HARD_FAIL
    assert data is None
    assert not out.exists()


def test_lock_contention_and_stale_reclaim(tmp_path, cfg):
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock_file = lock_dir / "2025-06-13-evening.lock"
    with FileLock(lock_file):
        cal = calendar_from_holidays_file()
        code, _ = run_fetch(
            issue_date=date(2025, 6, 13),
            edition="evening",
            cfg=cfg,
            cal=cal,
            now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
            log_dir=tmp_path / "logs",
            lock_dir=lock_dir,
            sleep_fn=lambda _: None,
        )
        assert code == EXIT_LOCK_BUSY

    # Stale dead-pid lock reclaimed safely
    lock_file.write_text(json.dumps({"pid": 999999, "host": "other-host", "started_at": 1.0}), encoding="utf-8")
    reclaimed = FileLock(lock_file, stale_seconds=10)
    with reclaimed:
        assert reclaimed.reclaimed_stale is True


def test_fetch_deterministic_content_hash(tmp_path, cfg):
    cal = calendar_from_holidays_file()
    fake = SimpleNamespace(
        fetch_indices_akshare=lambda d: _good_indices(),
        fetch_indices_easyquotation=lambda d: [],
        fetch_indices_akshare_daily=lambda d: [],
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_akshare=lambda: [{"code": "BK1", "name": "半导体", "chg_pct": 2.1, "leader_name": "北方华创", "leader_chg_pct": 4.0}],
        fetch_breadth_akshare=lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000},
        fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4, "limit_up_count": 50, "limit_broken": 12},
        fetch_fund_flow_akshare=lambda: {"main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": 20.0, "north_available": True, "north_status": "ok", "south_net_yi": 12.3, "hsgt_turnover_yi": None},
        fetch_news_cls=lambda: [{"title": "央行开展中期借贷便利操作净投放资金", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00", "url": None, "raw": "流动性保持充裕"}],
        fetch_news_em=lambda: [],
        fetch_overseas_yfinance=lambda syms=None: (
            {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "prev_close": 5990.0, "chg": 10.0, "chg_pct": 0.17, "session_date": "2025-06-12", "asof": "2025-06-13T04:00:00+08:00"}], "bond_fx": {"us10y_pct": 4.2, "us10y_bp": -1, "dxy": 104.0, "dxy_chg_pct": -0.1, "asof": "2025-06-13T04:00:00+08:00"}},
            {"nikkei225": 39000.0, "nikkei_chg_pct": 0.5, "nikkei_session_date": "2025-06-13", "usdjpy": 156.0, "usdjpy_chg_pct": 0.1, "kospi": 2700.0, "kospi_chg_pct": 0.3, "kospi_session_date": "2025-06-13", "usdkrw": 1370.0, "asof": "2025-06-13T17:30:00+08:00"},
        ),
    )
    c1, d1 = run_fetch(issue_date=date(2025, 6, 13), edition="evening", cfg=cfg, cal=cal, now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI), out_path=tmp_path / "r1.json", log_dir=tmp_path / "logs", lock_dir=tmp_path / "locks", adapters=fake, sleep_fn=lambda _: None)
    c2, d2 = run_fetch(issue_date=date(2025, 6, 13), edition="evening", cfg=cfg, cal=cal, now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI), out_path=tmp_path / "r2.json", log_dir=tmp_path / "logs", lock_dir=tmp_path / "locks", adapters=fake, sleep_fn=lambda _: None)
    assert c1 == EXIT_OK and c2 == EXIT_OK
    assert d1["meta"]["content_hash"] == d2["meta"]["content_hash"]


def test_jsonl_logger_redacts_secrets(tmp_path):
    log_path = tmp_path / "audit.jsonl"
    logger = JsonlLogger(log_path, run_id="r1", issue_date="2025-06-13", slot="evening")
    logger.emit(
        stage="fetch",
        event="fail",
        provider="yfinance",
        outcome="error",
        message="Authorization: Bearer supersecret123 Cookie: sid=abc token=xyz https://api.example.com/q?api_key=999",
        counts={"api_token": "never_leak"},
    )
    raw = log_path.read_text(encoding="utf-8")
    obj = json.loads(raw.strip())
    assert obj["run_id"] == "r1"
    assert "supersecret123" not in raw
    assert "sid=abc" not in raw
    assert "xyz" not in raw
    assert "api_key=999" not in raw
    assert "never_leak" not in raw


def test_missing_main_flow_with_north_turnover_stays_ok_and_valid(tmp_path, cfg):
    from tools.lib.validate_core import validate_data

    cal = calendar_from_holidays_file()

    def make_fake(north_turnover_yi):
        return SimpleNamespace(
            fetch_indices_akshare=lambda d: _good_indices(),
            fetch_indices_easyquotation=lambda d: [],
            fetch_indices_akshare_daily=lambda d: [],
            fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
            fetch_sectors_akshare=lambda: [{"code": "BK1", "name": "半导体", "chg_pct": 2.1, "leader_name": "北方华创", "leader_chg_pct": 4.0}],
            fetch_breadth_akshare=lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000},
            fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4, "limit_up_count": 50, "limit_broken": 12},
            fetch_fund_flow_akshare=lambda: {
                "main_net_yi": None,
                "main_net_pct": None,
                "main_source": None,
                "main_degrade_chain": [{"source": "eastmoney.push2.fflow", "status": "blocked", "reason": "rate limited"}],
                "north_net_yi": None,
                "north_available": False,
                "north_status": "unavailable",
                "north_turnover_yi": north_turnover_yi,
                "north_turnover_source": "eastmoney.datacenter.north_turnover" if north_turnover_yi is not None else None,
                "south_net_yi": 12.3,
                "hsgt_turnover_yi": None,
            },
            fetch_news_cls=lambda: [{"title": "央行开展中期借贷便利操作净投放资金", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00", "url": None, "raw": "流动性保持充裕"}],
            fetch_news_em=lambda: [],
            fetch_overseas_yfinance=lambda syms=None: (
                {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "prev_close": 5990.0, "chg": 10.0, "chg_pct": 0.17, "session_date": "2025-06-12", "asof": "2025-06-13T04:00:00+08:00"}], "bond_fx": {"us10y_pct": 4.2, "us10y_bp": -1, "dxy": 104.0, "dxy_chg_pct": -0.1, "asof": "2025-06-13T04:00:00+08:00"}},
                {"nikkei225": 39000.0, "nikkei_chg_pct": 0.5, "nikkei_session_date": "2025-06-13", "usdjpy": 156.0, "usdjpy_chg_pct": 0.1, "kospi": 2700.0, "kospi_chg_pct": 0.3, "kospi_session_date": "2025-06-13", "usdkrw": 1370.0, "asof": "2025-06-13T17:30:00+08:00"},
            ),
        )

    c_fb, d_fb = run_fetch(
        issue_date=date(2025, 6, 13), edition="evening", cfg=cfg, cal=cal,
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=tmp_path / "fb.json", log_dir=tmp_path / "logs", lock_dir=tmp_path / "locks",
        adapters=make_fake(1249.1), sleep_fn=lambda _: None,
    )
    assert c_fb == EXIT_OK
    assert d_fb["meta"]["data_status"] == "ok"
    assert d_fb["meta"]["provenance"]["a_share.capital"]["status"] == "fallback"
    assert d_fb["meta"]["provenance"]["a_share.capital"]["source"] == "eastmoney.datacenter.north_turnover"
    assert validate_data(d_fb, strict_schema=False) == []

    c_un, d_un = run_fetch(
        issue_date=date(2025, 6, 13), edition="evening", cfg=cfg, cal=cal,
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=tmp_path / "un.json", log_dir=tmp_path / "logs", lock_dir=tmp_path / "locks",
        adapters=make_fake(None), sleep_fn=lambda _: None,
    )
    assert c_un == EXIT_PARTIAL
    assert d_un["meta"]["data_status"] == "partial"
    assert d_un["meta"]["provenance"]["a_share.capital"]["status"] == "unavailable"


def test_fetch_indices_akshare_daily_renamed_and_error_logged(monkeypatch, caplog):
    import logging
    import sys
    import pandas as pd
    from tools.sources import adapters
    from tools.lib.fetch_policy import EmptyDataError

    def fake_daily(symbol=None):
        return pd.DataFrame(
            [
                {"date": "2026-12-24", "open": 100.0, "close": 100.0, "high": 102.0, "low": 99.0, "volume": 1000.0, "amount": 5e11},
                {"date": "2026-12-25", "open": 100.5, "close": 101.0, "high": 103.0, "low": 100.0, "volume": 1100.0, "amount": 5.5e11},
            ]
        )

    fake_ak = SimpleNamespace(index_zh_daily_em=fake_daily)
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)
    rows = adapters.fetch_indices_akshare_daily("2026-12-25")
    assert len(rows) == 5
    assert rows[0]["session_date"] == "2026-12-25"
    assert rows[0]["chg_pct"] == 1.0

    def failing_daily(symbol=None):
        raise RuntimeError("push2 rate limit boom")

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(index_zh_daily_em=failing_daily))
    with caplog.at_level(logging.WARNING, logger="tools.sources.adapters"):
        try:
            adapters.fetch_indices_akshare_daily("2026-12-25")
            raise AssertionError("expected EmptyDataError")
        except EmptyDataError as exc:
            assert "RuntimeError" in str(exc)
            assert "push2 rate limit boom" in str(exc)
    assert any("RuntimeError: push2 rate limit boom" in rec.message for rec in caplog.records)


def test_adapters_surface_last_sub_provenance(monkeypatch):
    import sys
    import tools.sources as sources_pkg
    from tools.sources import adapters

    fake_mce = SimpleNamespace(
        fetch_industry_boards_full=lambda: (
            [{"code": f"BK{i}", "name": f"行业{i}", "chg_pct": 1.0, "board_type": "industry"} for i in range(30)]
            + [{"code": "C1", "name": "CPO", "chg_pct": 2.0, "board_type": "concept"}],
            {"industry_ths": {"status": "ok", "count": 30}, "concept_em": {"status": "blocked", "count": 0, "reason": "429"}},
        ),
        fetch_announcements=lambda d: (
            [{"title": "某公司重大合同公告", "source": "东方财富", "published_at": f"{d}T10:00:00+08:00", "time": "10:00", "url": "https://x", "raw": "r"}],
            {"em_notice": {"status": "ok", "count": 1}, "cninfo": {"status": "blocked", "count": 0, "reason": "403"}},
        ),
        fetch_fund_extras=lambda: (
            {"industry_flow": [], "lhb": [], "dt_pool": [], "margin": {"szse": {"date": "2026-12-24", "fin_balance_yi": 10307.24}}},
            {"margin": {"status": "ok", "count": 1}, "dt_pool": {"status": "unavailable", "count": 0, "reason": "empty"}},
        ),
    )
    fake_news = SimpleNamespace(
        collect_news=lambda max_total=300: (
            [{"title": "财联社快讯测试条目", "source": "财联社", "published_at": "2026-12-25T10:00:00+08:00", "time": "10:00"}],
            {"财联社": {"status": "ok", "count": 1}, "中国证券网": {"status": "blocked", "count": 0, "reason": "403"}},
        )
    )
    fake_ov = SimpleNamespace(
        fetch_overseas_multi=lambda cfg=None: (
            {"indices": [{"code": "GSPC", "value": 6000.0}], "bond_fx": {}},
            None,
            {"leaders": []},
            {"yahoo": {"status": "ok", "count": 1}, "stooq": {"status": "unavailable", "count": 0, "reason": "timeout"}},
        )
    )
    for attr, mod in (("market_cn_extra", fake_mce), ("news_cn", fake_news), ("overseas_multi", fake_ov)):
        monkeypatch.setitem(sys.modules, f"tools.sources.{attr}", mod)
        monkeypatch.setattr(sources_pkg, attr, mod, raising=False)

    assert len(adapters.fetch_sectors_full()) == 30
    assert adapters.LAST_SUB_PROVENANCE["sectors"]["concept_em"]["status"] == "blocked"
    assert len(adapters.fetch_news_multi()) == 1
    assert adapters.LAST_SUB_PROVENANCE["news"]["中国证券网"]["status"] == "blocked"
    assert len(adapters.fetch_announcements_multi("2026-12-25")) == 1
    assert adapters.LAST_SUB_PROVENANCE["announcements"]["cninfo"]["status"] == "blocked"
    extras = adapters.fetch_market_extras()
    assert len(extras["concept_boards"]) == 1
    assert adapters.LAST_SUB_PROVENANCE["market_extras"]["margin"]["status"] == "ok"
    assert adapters.LAST_SUB_PROVENANCE["market_extras"]["concept_em"]["status"] == "blocked"
    us_obj, jpkr_obj = adapters.fetch_overseas_multi_chain()
    assert us_obj is not None and jpkr_obj is None
    assert adapters.LAST_SUB_PROVENANCE["overseas"]["stooq"]["status"] == "unavailable"
