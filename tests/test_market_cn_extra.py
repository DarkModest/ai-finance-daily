"""Fully offline tests for tools/sources/market_cn_extra.py.

No network: every akshare call the module makes is monkeypatched with fake
DataFrames (or a fake failure). Covers:
  1. full industry coverage is NOT truncated to 20 (40-row fake -> >=40),
  2. announcement item shape + ``time`` HH:MM format,
  3. ``build_news_sector_links`` matches a watchlist keyword,
  4. ``fetch_fund_extras`` tolerates one sub-source failing.
"""
from __future__ import annotations

import re
from datetime import date

import pandas as pd
import pytest

from tools.sources import market_cn_extra as mce


def _industry_summary_df(n: int = 40) -> pd.DataFrame:
    rows = []
    for i in range(n):
        rows.append(
            {
                "序号": i + 1,
                "板块": f"行业{i:02d}",
                "涨跌幅": round(1.5 - i * 0.1, 2),
                "总成交量": 100.0 + i,
                "总成交额": 50.0 + i,
                "净流入": 3.0,
                "上涨家数": 10 + i,
                "下跌家数": 5,
                "均价": 12.3,
                "领涨股": f"龙头{i}",
                "领涨股-最新价": 9.9,
                "领涨股-涨跌幅": 5.5,
            }
        )
    return pd.DataFrame(rows)


def _industry_name_ths_df() -> pd.DataFrame:
    return pd.DataFrame([{"name": f"行业{i:02d}", "code": f"88{i:04d}"} for i in range(40)])


def _concept_em_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"板块名称": "CPO", "板块代码": "BK0999", "涨跌幅": 3.2, "上涨家数": 30, "下跌家数": 4, "领涨股票": "某股", "领涨股票-涨跌幅": 10.0},
            {"板块名称": "存储芯片", "板块代码": "BK0888", "涨跌幅": 2.1, "上涨家数": 20, "下跌家数": 6, "领涨股票": "另一股", "领涨股票-涨跌幅": 8.0},
        ]
    )


# --------------------------------------------------------------------------- #
# 1. full industry coverage not truncated
# --------------------------------------------------------------------------- #
def test_full_industry_not_truncated(monkeypatch):
    em_called = {"industry": 0}

    def boom_em(*a, **k):
        em_called["industry"] += 1
        raise RuntimeError("push2 rate limited 限流")

    def boom_sw(*a, **k):
        raise RuntimeError("sw unavailable")

    monkeypatch.setattr("akshare.stock_board_industry_name_ths", lambda *a, **k: _industry_name_ths_df())
    monkeypatch.setattr("akshare.stock_board_industry_summary_ths", lambda *a, **k: _industry_summary_df(40))
    monkeypatch.setattr("akshare.stock_board_industry_name_em", boom_em)  # must be skipped when THS succeeds
    monkeypatch.setattr("akshare.index_spot_sw", boom_sw)
    monkeypatch.setattr("akshare.stock_board_concept_name_em", lambda *a, **k: _concept_em_df())

    boards, prov = mce.fetch_industry_boards_full()
    industry = [b for b in boards if b["board_type"] == "industry"]
    concept = [b for b in boards if b["board_type"] == "concept"]

    assert len(industry) >= 40, f"industry truncated: {len(industry)}"
    assert prov["industry_ths"]["status"] == "ok"
    assert prov["industry_em"]["status"] == "skipped"
    assert em_called["industry"] == 0
    # fields present per public item shape
    assert set(industry[0].keys()) == {
        "code", "name", "chg_pct", "up_count", "down_count",
        "turnover_yi", "leader_name", "leader_chg_pct", "board_type",
    }
    assert len(concept) >= 2 and all(b["board_type"] == "concept" for b in concept)


def test_industry_em_blocks_concept_em_via_shared_breaker(monkeypatch):
    from tools.lib.fetch_policy import is_push2_blocked

    calls = {"industry_em": 0, "concept_em": 0, "concept_ths": 0}

    def ths_fail(*a, **k):
        raise RuntimeError("ths down")

    def em_industry_blocked(*a, **k):
        calls["industry_em"] += 1
        raise RuntimeError("Remote end closed connection without response")

    def em_concept_must_skip(*a, **k):
        calls["concept_em"] += 1
        return _concept_em_df()

    def ths_concept_ok(*a, **k):
        calls["concept_ths"] += 1
        return pd.DataFrame([{"行业": "CPO", "行业-涨跌幅": 3.1, "领涨股": "某股", "领涨股-涨跌幅": 9.9}])

    monkeypatch.setattr("akshare.stock_board_industry_name_ths", ths_fail)
    monkeypatch.setattr("akshare.stock_board_industry_summary_ths", ths_fail)
    monkeypatch.setattr("akshare.stock_board_industry_name_em", em_industry_blocked)
    monkeypatch.setattr("akshare.index_spot_sw", ths_fail)
    monkeypatch.setattr("akshare.stock_board_concept_name_em", em_concept_must_skip)
    monkeypatch.setattr("akshare.stock_board_concept_name_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_fund_flow_concept_ths", ths_concept_ok)

    boards, prov = mce.fetch_industry_boards_full()
    assert is_push2_blocked() is True
    assert calls == {"industry_em": 1, "concept_em": 0, "concept_ths": 1}
    assert prov["industry_em"]["status"] == "blocked"
    assert prov["concept_em"]["status"] == "blocked"
    assert prov["concept_ths"]["status"] == "fallback"
    assert any(b["board_type"] == "concept" and b["name"] == "CPO" for b in boards)


# --------------------------------------------------------------------------- #
# 2. announcement shape + time format
# --------------------------------------------------------------------------- #
def test_announcement_shape_and_time(monkeypatch):
    em_df = pd.DataFrame(
        [
            {"代码": "603213", "名称": "镇洋发展", "公告标题": "关于可转债变动的公告", "公告类型": "其他", "公告日期": date(2024, 12, 20), "网址": "https://data.eastmoney.com/x.html"},
            {"代码": "688757", "名称": "胜科纳米", "公告标题": "注册结果通知", "公告类型": "发行", "公告日期": date(2024, 12, 20), "网址": "https://data.eastmoney.com/y.html"},
        ]
    )
    cn_df = pd.DataFrame(
        [
            {"代码": "000001", "简称": "平安银行", "公告标题": "董事会决议公告", "公告时间": "2024-12-19", "公告链接": "http://www.cninfo.com.cn/z.html"},
        ]
    )
    monkeypatch.setattr("akshare.stock_notice_report", lambda *a, **k: em_df)
    monkeypatch.setattr("akshare.stock_zh_a_disclosure_report_cninfo", lambda *a, **k: cn_df)

    items, prov = mce.fetch_announcements("2024-12-20")
    assert items, "expected announcement items"
    for it in items:
        assert set(it.keys()) == {"title", "source", "published_at", "time", "url", "code", "name", "raw"}
        assert re.fullmatch(r"\d{2}:\d{2}", it["time"]), it["time"]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00", it["published_at"]), it["published_at"]
        assert it["title"] and it["source"]
    sources = {it["source"] for it in items}
    assert "东方财富" in sources and "巨潮资讯" in sources
    assert prov["em_notice"]["status"] == "ok" and prov["em_notice"]["count"] >= 2
    assert prov["cninfo"]["count"] >= 1


# --------------------------------------------------------------------------- #
# 3. news -> sector linkage matches a watchlist keyword
# --------------------------------------------------------------------------- #
def test_news_sector_links_match_watchlist_keyword():
    watchlist = {
        "sectors": ["半导体", "券商"],
        "alias": {"半导体": ["芯片", "存储"], "券商": ["两融", "证券"]},
    }
    boards = [{"name": "半导体"}, {"name": "CPO"}, {"name": "券商"}]
    news = [{"title": "国产芯片出货大增，两融余额回升", "raw": ""}]

    links = mce.build_news_sector_links(news, boards, watchlist=watchlist)
    assert len(links) == 1
    assert links[0]["news_title"].startswith("国产芯片")
    assert "半导体" in links[0]["sectors"]      # via alias 芯片
    assert "券商" in links[0]["sectors"]        # via alias 两融
    assert "半导体" in links[0]["boards"]        # literal board name in text


# --------------------------------------------------------------------------- #
# 4. fund extras tolerates one sub-source failing
# --------------------------------------------------------------------------- #
def test_fund_extras_tolerates_one_failure(monkeypatch):
    flow_df = pd.DataFrame(
        [{"序号": 1, "行业": "自动化设备", "行业-涨跌幅": 2.8, "流入资金": 145.5, "流出资金": 109.5, "净额": 36.0, "领涨股": "绿的谐波", "领涨股-涨跌幅": 13.5}]
    )
    lhb_df = pd.DataFrame(
        [{"代码": "000063", "名称": "中兴通讯", "上榜日": date(2024, 12, 19), "涨跌幅": 9.4, "龙虎榜净买额": 1096694477.8, "上榜原因": "涨幅偏离"}]
    )
    margin_sse_df = pd.DataFrame(
        [{"信用交易日期": "20241220", "融资余额": 959699763814, "融资买入额": 69469003386, "融资融券余额": 966773683858}]
    )

    def boom(*a, **k):
        raise RuntimeError("sub-source unavailable")

    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: flow_df)
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda *a, **k: lhb_df)
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", boom)          # this one fails
    monkeypatch.setattr("akshare.stock_margin_sse", lambda *a, **k: margin_sse_df)
    monkeypatch.setattr("akshare.stock_margin_szse", lambda *a, **k: pd.DataFrame())

    data, prov = mce.fetch_fund_extras()  # must NOT raise

    assert len(data["industry_flow"]) == 1
    assert len(data["lhb"]) == 1
    assert data["dt_pool"] == []                       # failed source -> empty, not fabricated
    assert data["margin"].get("sse")
    assert prov["lhb"]["status"] == "ok"
    assert prov["dt_pool"]["status"] != "ok"


# --------------------------------------------------------------------------- #
# 5. SZSE margin lookback + 亿元 unit guard
# --------------------------------------------------------------------------- #
def test_margin_szse_lookback_and_units(monkeypatch):
    class _FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 27)  # Sunday

    calls: list[str] = []

    def fake_szse(date=None):
        calls.append(date)
        if date in ("20261227", "20261225"):
            raise ValueError("Length mismatch: Expected axis has 0 elements, new values have 6 elements")
        if date == "20261224":
            return pd.DataFrame(
                [{"融资买入额": 527.53, "融资余额": 10307.24, "融券卖出量": 0.26, "融券余量": 12.66, "融券余额": 107.3, "融资融券余额": 10414.55}]
            )
        return pd.DataFrame()

    sleeps: list[float] = []
    monkeypatch.setattr(mce.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(mce, "date", _FixedDate)
    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_sse", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_szse", fake_szse)

    data, prov = mce.fetch_fund_extras()
    assert calls == ["20261227", "20261225", "20261224"]
    assert sleeps == [mce._SZSE_LOOKBACK_SLEEP_SEC, mce._SZSE_LOOKBACK_SLEEP_SEC]
    assert 0.3 <= mce._SZSE_LOOKBACK_SLEEP_SEC <= 0.5
    sz = data["margin"]["szse"]
    assert sz["date"] == "2026-12-24"
    assert sz["fin_balance_yi"] == 10307.24
    assert sz["fin_buy_yi"] == 527.53
    assert sz["total_balance_yi"] == 10414.55
    assert prov["margin"]["status"] == "ok"
    assert prov["margin"]["count"] == 1
    assert prov["margin"]["reason"] is None


def test_margin_szse_first_hit_does_not_sleep(monkeypatch):
    class _FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 24)

    sleeps: list[float] = []
    monkeypatch.setattr(mce.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(mce, "date", _FixedDate)
    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_sse", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(
        "akshare.stock_margin_szse",
        lambda date=None: pd.DataFrame([{"融资买入额": 500.0, "融资余额": 10000.0, "融资融券余额": 10100.0}]),
    )

    data, prov = mce.fetch_fund_extras()
    assert sleeps == []
    assert data["margin"]["szse"]["date"] == "2026-12-24"
    assert prov["margin"]["status"] == "ok"


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("read timed out"),
        RuntimeError("HTTP 429 Too Many Requests"),
        ConnectionResetError("connection reset by peer"),
    ],
)
def test_margin_szse_aborts_immediately_on_network_or_block_error(monkeypatch, exc):
    class _FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 27)

    calls: list[str] = []
    sleeps: list[float] = []

    def fail_szse(date=None):
        calls.append(date)
        raise exc

    monkeypatch.setattr(mce.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(mce, "date", _FixedDate)
    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_sse", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_szse", fail_szse)

    data, prov = mce.fetch_fund_extras()
    assert len(calls) == 1
    assert sleeps == []
    assert data["margin"]["szse"] == {}
    assert prov["margin"]["status"] == "unavailable"


def test_margin_szse_all_fail_records_reason_and_stops(monkeypatch):
    class _FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 27)

    calls: list[str] = []
    sleeps: list[float] = []

    def always_mismatch(date=None):
        calls.append(date)
        raise ValueError("Length mismatch: Expected axis has 0 elements, new values have 6 elements")

    monkeypatch.setattr(mce.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(mce, "date", _FixedDate)
    monkeypatch.setattr("akshare.stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_lhb_detail_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_zt_pool_dtgc_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_sse", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_margin_szse", always_mismatch)

    data, prov = mce.fetch_fund_extras()
    assert len(calls) == 6
    assert len(sleeps) == 5
    assert data["margin"]["szse"] == {}
    assert prov["margin"]["status"] == "unavailable"
    assert "ValueError" in (prov["margin"]["reason"] or "")
