"""Integration tests for full sector coverage + single-source resilience + company routing.

Offline only: uses SimpleNamespace fake adapters, no network.
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

from tools.fetch import run_fetch
from tools.lib.calendar_gate import calendar_from_holidays_file
from tools.lib.constants import EXIT_OK, EXIT_PARTIAL, TZ_SHANGHAI
from tools.lib.fetch_policy import NonRetryableError


def _good_indices():
    return [
        {"code": "000001", "name": "上证指数", "value": 3400.0, "chg": 10.0, "chg_pct": 0.29, "prev_close": 3390.0, "amount_yi": 5000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000680", "name": "科创综指", "value": 1450.0, "chg": 3.0, "chg_pct": 0.21, "prev_close": 1447.0, "amount_yi": 6000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "399006", "name": "创业板指", "value": 2200.0, "chg": 20.0, "chg_pct": 0.92, "prev_close": 2180.0, "amount_yi": 2500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000688", "name": "科创50", "value": 1000.0, "chg": 5.0, "chg_pct": 0.50, "prev_close": 995.0, "amount_yi": 500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "899050", "name": "北证50", "value": 1100.0, "chg": -2.0, "chg_pct": -0.18, "prev_close": 1102.0, "amount_yi": 150.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
    ]


def _good_flash():
    return [
        {"title": "央行开展千亿逆回购操作稳定流动性", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00", "url": None, "raw": "宏观"},
        {"title": "工信部发布算力基础设施新一轮行动计划", "source": "财联社", "published_at": "2025-06-13T11:00:00+08:00", "time": "11:00", "url": None, "raw": "政策"},
        {"title": "半导体设备板块午后异动拉升多股涨停", "source": "东方财富", "published_at": "2025-06-13T13:30:00+08:00", "time": "13:30", "url": None, "raw": ""},
        {"title": "创新药企达成十亿美元海外授权合作", "source": "新浪财经", "published_at": "2025-06-13T14:20:00+08:00", "time": "14:20", "url": None, "raw": ""},
    ]


def _good_announcements():
    return [
        {"title": "某芯片公司关于收购子公司股权的公告", "source": "巨潮资讯", "published_at": "2025-06-13T16:00:00+08:00", "time": "16:00", "url": "http://example.com/a1", "raw": "收购", "_force_cat": "company"},
        {"title": "某光模块公司关于签订重大合同的公告", "source": "东方财富", "published_at": "2025-06-13T16:10:00+08:00", "time": "16:10", "url": "http://example.com/a2", "raw": "合同", "_force_cat": "company"},
    ]


def _good_overseas(syms=None):
    return (
        {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "prev_close": 5990.0, "chg": 10.0, "chg_pct": 0.17, "session_date": "2025-06-12", "asof": "2025-06-13T04:00:00+08:00"}], "bond_fx": {"us10y_pct": 4.2, "us10y_bp": -1, "dxy": 104.0, "dxy_chg_pct": -0.1, "asof": "2025-06-13T04:00:00+08:00"}},
        {"nikkei225": 39000.0, "nikkei_chg_pct": 0.5, "nikkei_session_date": "2025-06-13", "usdjpy": 156.0, "usdjpy_chg_pct": 0.1, "kospi": 2700.0, "kospi_chg_pct": 0.3, "kospi_session_date": "2025-06-13", "usdkrw": 1370.0, "asof": "2025-06-13T17:30:00+08:00"},
    )


def _fake(**overrides):
    base = dict(
        fetch_indices_akshare=lambda d: _good_indices(),
        fetch_indices_efinance=lambda d: _good_indices(),
        fetch_indices_easyquotation=lambda d: [],
        fetch_indices_akshare_daily=lambda d: [],
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_full=lambda: [
            {"code": f"BK{i:03d}", "name": f"行业{i:02d}", "chg_pct": round(3.0 - i * 0.1, 2), "up_count": 20, "down_count": 10, "turnover_yi": 100.0, "leader_name": f"龙头{i}", "leader_chg_pct": 5.0, "board_type": "industry"}
            for i in range(42)
        ],
        fetch_breadth_akshare=lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000},
        fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4, "limit_up_count": 50, "limit_broken": 12},
        fetch_fund_flow_akshare=lambda: {"main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "south_net_yi": 12.3, "hsgt_turnover_yi": None},
        fetch_news_multi=lambda max_total=300: _good_flash(),
        fetch_news_cls=lambda: [],
        fetch_news_em=lambda: [],
        fetch_announcements_multi=lambda d: _good_announcements(),
        fetch_market_extras=lambda: {"concept_boards": [], "lhb": [], "dt_pool": [], "margin": {}, "industry_flow": []},
        fetch_overseas_multi_chain=lambda syms=None: _good_overseas(syms),
        fetch_overseas_yfinance=_good_overseas,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _run(fake, tmp_path, cfg):
    out = tmp_path / "out.json"
    code, data = run_fetch(
        issue_date=date(2025, 6, 13),
        edition="evening",
        cfg=cfg,
        cal=calendar_from_holidays_file(),
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=out,
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        adapters=fake,
        backoff=(0.0,),
        sleep_fn=lambda _: None,
    )
    return code, data, out


def test_full_industry_coverage_not_truncated(tmp_path, cfg):
    code, data, out = _run(_fake(), tmp_path, cfg)
    assert code == EXIT_OK
    assert len(data["a_share"]["sectors"]) == 42, "all industry boards must be kept, not capped at 20"
    assert data["meta"]["provenance"]["a_share.sectors"]["source"] == "adapters.fetch_sectors_full"


def test_announcements_routed_to_company_category(tmp_path, cfg):
    code, data, out = _run(_fake(), tmp_path, cfg)
    assert code == EXIT_OK
    assert data["news"]["counts"]["company"] == 2
    assert all(it["source"] in ("巨潮资讯", "东方财富") for it in data["news"]["company"])


def test_single_source_failure_does_not_block_issue(tmp_path, cfg):
    def boom(_d):
        raise NonRetryableError("403 blocked")

    code, data, out = _run(_fake(fetch_announcements_multi=boom), tmp_path, cfg)
    # One source down => partial (still written), never hard-fail with no file.
    assert code == EXIT_PARTIAL
    assert out.is_file()
    assert data["news"]["counts"]["total"] > 0
    assert data["meta"]["provenance"]["news.company"]["status"] == "unavailable"


def test_market_extras_and_overseas_extras_keys_present(tmp_path, cfg):
    code, data, out = _run(_fake(), tmp_path, cfg)
    assert "market_extras" in data
    assert "overseas_extras" in data
