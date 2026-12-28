"""Offline targeted tests for datasource-opt Slice 1 (tools/sources/adapters.py).

No live network is used: every HTTP or library call is monkeypatched.
"""
from __future__ import annotations

import hashlib
import urllib.parse
from types import SimpleNamespace

import pytest

from tools.sources import adapters as A
from tools.lib import http_client
from tools.lib.fetch_policy import (
    EmptyDataError,
    is_push2_blocked,
    mark_push2_blocked,
    reset_push2_breaker,
)


@pytest.fixture(autouse=True)
def _clean_breakers():
    reset_push2_breaker()
    yield
    reset_push2_breaker()


# --------------------------------------------------------------------------- #
# Tencent / Sina A-share indices
# --------------------------------------------------------------------------- #

SYMS = ("sh000001", "sh000680", "sz399006", "sh000688", "bj899050")
NAMES = ("上证指数", "科创综指", "创业板指", "科创50", "北证50")


def _tencent_line(sym: str, name: str, price: float, prev: float, amount_wan: float, dt: str = "20261228150000") -> str:
    vals = [""] * 45
    vals[1] = name
    vals[2] = sym[2:]
    vals[3] = f"{price:.2f}"
    vals[4] = f"{prev:.2f}"
    vals[5] = f"{prev + 1:.2f}"
    vals[30] = dt
    vals[33] = f"{price + 5:.2f}"
    vals[34] = f"{price - 5:.2f}"
    vals[37] = f"{amount_wan:.0f}"
    return f'v_{sym}="{"~".join(vals)}";'


def test_fetch_indices_tencent_parses_amount_and_stale_flag(monkeypatch):
    lines = [
        _tencent_line("sh000001", "上证指数", 3900.0, 3880.0, 60000000),
        _tencent_line("sh000680", "科创综指", 1450.0, 1447.0, 12000000),
        _tencent_line("sz399006", "创业板指", 2200.0, 2180.0, 30000000),
        _tencent_line("sh000688", "科创50", 1000.0, 1000.0, 0),  # zero amount + unchanged -> is_stale
        _tencent_line("bj899050", "北证50", 1100.0, 1102.0, 1500000),
    ]
    monkeypatch.setattr(A, "_tencent_qt_payload", lambda syms: "\n".join(lines))

    rows = A.fetch_indices_tencent("2026-12-28")
    assert [r["code"] for r in rows] == ["000001", "000680", "399006", "000688", "899050"]
    sh = rows[0]
    assert sh["value"] == 3900.0 and sh["prev_close"] == 3880.0
    assert sh["chg"] == 20.0 and sh["chg_pct"] == pytest.approx(round(20.0 / 3880.0 * 100, 2))
    assert sh["amount_yi"] == pytest.approx(6000.0)  # 6000万万元 -> 6000亿? 60000000万 / 10000 = 6000亿
    assert sh["session_date"] == "2026-12-28"
    assert sh["is_stale"] is False
    assert rows[3]["is_stale"] is True


def test_fetch_indices_tencent_incomplete_raises(monkeypatch):
    monkeypatch.setattr(A, "_tencent_qt_payload", lambda syms: _tencent_line("sh000001", "上证指数", 3900, 3880, 100))
    with pytest.raises(EmptyDataError):
        A.fetch_indices_tencent("2026-12-28")


def test_fetch_indices_sina_direct_uses_referer_and_amount(monkeypatch):
    seen = {}

    def fake_http_get(url, **kwargs):
        seen["url"] = url
        seen["referer"] = kwargs.get("referer")
        parts = []
        for sym, name in zip(SYMS, NAMES):
            vals = [""] * 32
            vals[0] = name
            vals[1] = "3880.00"  # open
            vals[2] = "3880.00"  # prev_close
            vals[3] = "3900.00"  # current
            vals[4] = "3910.00"  # high
            vals[5] = "3870.00"  # low
            vals[9] = "600000000000"  # amount yuan = 6000亿
            vals[30] = "2026-12-28"
            vals[31] = "15:00:00"
            parts.append(f'var hq_str_{sym}="' + ",".join(vals) + '";')
        return SimpleNamespace(content="\n".join(parts).encode("gbk"), text="")

    monkeypatch.setattr(http_client, "http_get", fake_http_get)
    rows = A.fetch_indices_sina("2026-12-28")
    assert seen["url"].startswith("https://hq.sinajs.cn/list=")
    assert seen["referer"] == "https://finance.sina.com.cn/"
    assert len(rows) == 5
    assert rows[0]["amount_yi"] == pytest.approx(6000.0)
    assert rows[0]["value"] == 3900.0 and rows[0]["chg_pct"] == pytest.approx(0.52, abs=0.01)


def test_run_fetch_static_indices_chain_skips_em_push2(tmp_path, cfg, monkeypatch):
    """Real adapters module with tencent failing -> sina fallback wins; EM index hooks never called."""
    from datetime import date, datetime
    from tools.fetch import run_fetch
    from tools.lib.calendar_gate import calendar_from_holidays_file
    from tools.lib.constants import TZ_SHANGHAI

    fake_idx = [
        {"code": "000001", "name": "上证指数", "value": 3900.0, "chg": 10.0, "chg_pct": 0.26, "prev_close": 3890.0, "amount_yi": 6000.0, "session_date": "2025-06-13", "is_stale": False},
        {"code": "399006", "name": "创业板指", "value": 2100.0, "chg": 20.0, "chg_pct": 0.96, "prev_close": 2080.0, "amount_yi": 2000.0, "session_date": "2025-06-13", "is_stale": False},
    ]

    def tencent_down(d):
        raise RuntimeError("tencent timeout")

    def em_must_not_run(*a, **k):
        raise AssertionError("Eastmoney push2 index hook must not run on static primary chain")

    monkeypatch.setattr(A, "fetch_indices_tencent", tencent_down)
    monkeypatch.setattr(A, "fetch_indices_sina", lambda d: fake_idx)
    monkeypatch.setattr(A, "fetch_indices_akshare", em_must_not_run)
    monkeypatch.setattr(A, "fetch_indices_akshare_daily", em_must_not_run)
    monkeypatch.setattr(A, "fetch_breadth_full", lambda: {"up": 3000, "down": 1500, "flat": 200, "limit_up": 50, "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 4700, "source": "cls"})
    monkeypatch.setattr(A, "fetch_sectors_full", lambda: [{"code": "BK1", "name": "半导体", "chg_pct": 2.1}])
    monkeypatch.setattr(A, "fetch_sentiment_akshare", lambda d, lu: {"money_effect_pct": None, "seal_rate_pct": None, "max_streak": 4, "limit_up_count": lu, "limit_broken": 10})
    monkeypatch.setattr(A, "fetch_fund_flow_akshare", lambda: {"main_net_yi": 12.3, "main_net_pct": None, "main_net_source": "tencent", "main_source": "tencent.market_snapshot", "north_net_yi": None, "north_available": False, "north_status": "unavailable", "north_turnover_yi": 1200.0})
    monkeypatch.setattr(A, "fetch_news_multi", lambda n=300: [{"title": "央行开展千亿逆回购操作稳定流动性", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00"}])
    monkeypatch.setattr(A, "fetch_announcements_multi", lambda d: [])
    monkeypatch.setattr(A, "fetch_market_extras", lambda **k: {})
    monkeypatch.setattr(A, "fetch_overseas_multi_chain", lambda c=None: (None, None))
    monkeypatch.setattr("tools.fetch.attach_prev_turnover", lambda t, d: t)

    code, data = run_fetch(
        issue_date=date(2025, 6, 13),
        edition="evening",
        cfg=cfg,
        cal=calendar_from_holidays_file(),
        now=datetime(2025, 6, 13, 18, 0, tzinfo=TZ_SHANGHAI),
        out_path=tmp_path / "data.json",
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        skip_gate=True,
        adapters=A,
        sleep_fn=lambda _: None,
    )
    assert data is not None
    prov = data["meta"]["provenance"]["a_share.indices"]
    assert prov["source"] == "sina.hq" and prov["status"] == "fallback"
    assert data["a_share"]["indices"][0]["amount_yi"] == 6000.0
    assert data["a_share"]["capital"]["main_net_source"] == "tencent"


# --------------------------------------------------------------------------- #
# Breadth: CLS emotion (up_num incl ST) + pool/THS/legulegu fallback chain
# --------------------------------------------------------------------------- #

EMOTION_PAYLOAD = {
    "code": 200,
    "data": {
        "up_down_dis": {
            "up_num": 45,
            "up_ratio_num": "41",
            "rise_num": 2532,
            "fall_num": 2839,
            "flat_num": 204,
            "down_num": 39,
            "suspend_num": 10,
            "up_open_num": 10,
        }
    },
}


def test_cls_emotion_limit_up_includes_st_and_ex_st(monkeypatch):
    calls = []

    def fake_cls_get(url, params):
        calls.append((url, params))
        return EMOTION_PAYLOAD

    monkeypatch.setattr(A, "_cls_get_json", fake_cls_get)
    monkeypatch.setattr(A, "limit_pool_cls", lambda kind="up": (_ for _ in ()).throw(AssertionError("pool not expected")))
    monkeypatch.setattr(A, "fetch_breadth_legulegu_html", lambda *a, **k: (_ for _ in ()).throw(AssertionError("legu not expected")))

    res = A.fetch_breadth_full()
    assert len(calls) == 1
    assert calls[0][0] == "https://x-quote.cls.cn/v2/quote/a/stock/emotion"
    params = dict(calls[0][1])
    sign = params.pop("sign")
    qs = urllib.parse.urlencode(sorted((str(k), str(v)) for k, v in params.items()))
    expected_sign = hashlib.md5(hashlib.sha1(qs.encode("utf-8")).hexdigest().encode("utf-8")).hexdigest()
    assert sign == expected_sign

    assert res["limit_up"] == 45  # 含 ST up_num
    assert res["limit_up_ex_st"] == 41
    assert res["up"] == 2532 and res["down"] == 2839 and res["flat"] == 204
    assert res["limit_down"] == 39 and res["paused"] == 10
    assert res["limit_broken"] == 10
    assert res["total_stocks"] == 2532 + 2839 + 204
    assert res["source"] == "cls"


def test_cls_emotion_optional_fields_absent_stay_none(monkeypatch):
    payload = {"code": 200, "data": {"up_down_dis": {"up_num": 10, "rise_num": 100, "fall_num": 200, "flat_num": 5}}}
    monkeypatch.setattr(A, "_cls_get_json", lambda *a, **k: payload)
    res = A.fetch_breadth_cls_emotion()
    assert res["limit_up"] == 10 and res["limit_up_ex_st"] is None and res["limit_down"] is None


def test_breadth_fallback_to_cls_pools(monkeypatch):
    monkeypatch.setattr(A, "fetch_breadth_cls_emotion", lambda: (_ for _ in ()).throw(RuntimeError("emotion down")))

    def fake_pool(kind="up"):
        if kind == "up":
            return [{"is_st": "0", "time": "2026-12-28 10:00:00"}, {"is_st": "1", "time": "2026-12-28 10:01:00"}, {"is_st": "0", "time": "2026-12-28 10:02:00"}]
        if kind == "down":
            return [{"is_st": "0"}, {"is_st": "1"}]
        if kind == "broken":
            return [{}, {}, {}]
        return []

    monkeypatch.setattr(A, "limit_pool_cls", fake_pool)
    monkeypatch.setattr(A, "_ths_limit_up_pool_rows", lambda *a, **k: (_ for _ in ()).throw(AssertionError("THS not expected")))
    monkeypatch.setattr(A, "fetch_breadth_legulegu_html", lambda *a, **k: (_ for _ in ()).throw(AssertionError("legu not expected")))

    res = A.fetch_breadth_full()
    assert res["source"] == "cls_pool"
    assert res["limit_up"] == 3 and res["limit_up_ex_st"] == 2
    assert res["limit_down"] == 2 and res["limit_broken"] == 3
    assert res["up"] is None and res["total_stocks"] is None
    assert res["stat_date"] == "2026-12-28"


def test_breadth_fallback_to_ths_pool_then_legulegu_cold(monkeypatch):
    real_legu = A.fetch_breadth_legulegu_html
    monkeypatch.setattr(A, "fetch_breadth_cls_emotion", lambda: (_ for _ in ()).throw(RuntimeError("emotion down")))
    monkeypatch.setattr(A, "limit_pool_cls", lambda kind="up": (_ for _ in ()).throw(RuntimeError("cls pool down")))
    monkeypatch.setattr(A, "_ths_limit_up_pool_rows", lambda d=None: [{"code": f"{i:06d}"} for i in range(7)])
    monkeypatch.setattr(A, "fetch_breadth_legulegu_html", lambda *a, **k: (_ for _ in ()).throw(AssertionError("legu not expected yet")))

    res = A.fetch_breadth_full()
    assert res["source"] == "ths_limit_up_pool" and res["limit_up"] == 7

    # All pool tiers fail -> legulegu.html cold backup.
    monkeypatch.setattr(A, "_ths_limit_up_pool_rows", lambda d=None: (_ for _ in ()).throw(RuntimeError("ths down")))
    monkeypatch.setattr(A, "fetch_breadth_legulegu_html", real_legu)
    html = """<!DOCTYPE html><html><body>
    <script id="marketActivityChartData">{"totalUp":712,"totalDown":4450,"priceStop":55,"pricePaused":8,"limitUp":29,"limitDown":94}</script>
    <script type="application/ld+json">{"dateModified":"2026-12-28"}</script>
    </body></html>"""
    fake_resp = SimpleNamespace(content=html.encode("utf-8"), raise_for_status=lambda: None)
    import requests as _requests

    monkeypatch.setattr(_requests, "get", lambda *a, **k: fake_resp)
    legu_res = A.fetch_breadth_legulegu_html()
    assert legu_res["source"] == "legulegu.html" and legu_res["limit_up"] == 29

    cold = A.fetch_breadth_full()
    assert cold["source"] == "legulegu.html" and cold["up"] == 712 and cold["limit_up"] == 29
    assert cold["limit_up_ex_st"] is None

    monkeypatch.setattr(A, "fetch_breadth_legulegu_html", lambda: (_ for _ in ()).throw(RuntimeError("legu down")))
    with pytest.raises(EmptyDataError):
        A.fetch_breadth_full()


# --------------------------------------------------------------------------- #
# Capital: Tencent market_snapshot main flow, aggregation & no fake 0
# --------------------------------------------------------------------------- #

SNAPSHOT_RECS = {
    "sh600000": {"code": "sh600000", "name": "浦发银行", "zxj": "10", "zdf": "1.0", "zljlr": "10000", "turnover": "50000", "state": ""},
    "sz000001": {"code": "sz000001", "name": "平安银行", "zxj": "11", "zdf": "-1.0", "zljlr": "25000", "turnover": "60000", "state": ""},
    "sh600001": {"code": "sh600001", "name": "邯郸钢铁", "zxj": "5", "zdf": "0", "zljlr": None, "turnover": "0", "state": "S"},
    "bj920001": {"code": "bj920001", "name": "北交甲", "zxj": "20", "zdf": "2.0", "zljlr": "0", "turnover": "9000", "state": ""},
    "bj920002": {"code": "bj920002", "name": "北交乙", "zxj": "21", "zdf": "1.0", "zljlr": "88888", "turnover": "9000", "state": ""},
}


def test_market_snapshot_and_main_flow_aggregate_hs_only(monkeypatch):
    seen_params = {}

    def fake_rank_all(path, params, size, what):
        seen_params.update(params)
        assert path == "hs/getBoardRankList"
        return SNAPSHOT_RECS

    monkeypatch.setattr(A, "_tencent_rank_all", fake_rank_all)
    snap = A.market_snapshot()
    by_code = {r["code"]: r for r in snap}
    assert by_code["bj920001"]["main_net_wan"] is None
    assert by_code["bj920002"]["main_net_wan"] is None  # even if source sends non-zero, bj forced None
    assert by_code["sh600000"]["main_net_wan"] == 10000.0

    res = A._main_flow_tencent_snapshot()
    assert res is not None
    assert res["main_net_yi"] == 3.5  # (10000 + 25000) 万元 / 10000 = 3.5 亿; bj excluded; None skipped
    assert res["main_net_source"] == "tencent"
    assert "腾讯" in res["main_net_caliber"] and "东财" in res["main_net_caliber"]
    assert seen_params["board_code"] == "aStock"


def test_main_flow_tencent_all_none_never_fakes_zero(monkeypatch):
    monkeypatch.setattr(A, "market_snapshot", lambda *a, **k: [
        {"code": "bj920001", "main_net_wan": None},
        {"code": "sh600000", "main_net_wan": None},
    ])
    assert A._main_flow_tencent_snapshot() is None

    monkeypatch.setattr(A, "market_snapshot", lambda *a, **k: [{"code": "bj920001", "main_net_wan": None}])
    assert A._main_flow_tencent_snapshot() is None


def test_fund_flow_chain_order_tencent_first_and_no_south(monkeypatch):
    calls = []
    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: calls.append("tencent") or {
        "main_net_yi": -12.5, "main_net_pct": None, "main_net_date": "2026-12-28",
        "main_net_source": "tencent", "main_net_caliber": A.TENCENT_MAIN_CALIBER,
    })
    monkeypatch.setattr(A, "_main_flow_push2", lambda: calls.append("fflow") or {"main_net_yi": 999.0})
    monkeypatch.setattr(A, "_hsgt_summary", lambda: {"south_net_yi": 8.8, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "north_reason": "停披露"})
    monkeypatch.setattr(A, "_north_turnover", lambda: {"north_turnover_yi": 1234.0, "north_turnover_source": "dc", "north_turnover_date": "2026-12-28"})

    out = A.fetch_fund_flow_akshare()
    assert calls == ["tencent"]
    assert out["main_net_yi"] == -12.5 and out["main_net_source"] == "tencent"
    assert out["main_source"] == "tencent.market_snapshot"
    assert out["south_net_yi"] is None  # 资金卡不放南向
    assert out["north_turnover_yi"] == 1234.0
    assert out["main_degrade_chain"] == [{"source": "tencent.market_snapshot", "status": "ok"}]


def test_fund_flow_degrade_order_and_null_not_zero(monkeypatch):
    calls = []

    def t_fail():
        calls.append("tencent")
        raise RuntimeError("tencent down")

    def fflow_fail():
        calls.append("fflow")
        return None

    def ak_fail():
        calls.append("ak")
        raise RuntimeError("ak down")

    def ef_none():
        calls.append("ef")
        return None

    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", t_fail)
    monkeypatch.setattr(A, "_main_flow_push2", fflow_fail)
    monkeypatch.setattr(A, "_main_flow_akshare", ak_fail)
    monkeypatch.setattr(A, "_main_flow_efinance", ef_none)
    monkeypatch.setattr(A, "_hsgt_summary", lambda: {"south_net_yi": None, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "north_reason": "x"})
    monkeypatch.setattr(A, "_north_turnover", lambda: {"north_turnover_yi": 1000.0, "north_turnover_source": "dc", "north_turnover_date": "2026-12-28"})

    out = A.fetch_fund_flow_akshare()
    assert calls == ["tencent", "fflow", "ak", "ef"]
    assert out["main_net_yi"] is None  # 绝不补 fake 0
    assert out["main_net_source"] is None and out["main_source"] is None
    assert [c["status"] for c in out["main_degrade_chain"]] == ["error", "empty", "error", "empty"]


def test_datacenter_breaker_independent_for_north_turnover(monkeypatch):
    calls = []

    class _Resp:
        def read(self):
            return b'{"result":{"data":[{"TRADE_DATE":"2026-12-25 00:00:00","MUTUAL_TYPE":"005","DEAL_AMT":124912.7}]}}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(*a, **k):
        calls.append(1)
        return _Resp()

    mark_push2_blocked("push2 down", host="push2")
    monkeypatch.setattr(A.urllib.request, "urlopen", fake_urlopen)
    nt = A._north_turnover()
    assert nt is not None and nt["north_turnover_yi"] == 1249.1
    assert len(calls) == 1

    mark_push2_blocked("datacenter 429", host="datacenter")
    assert A._north_turnover() is None
    assert len(calls) == 1


def test_subdomain_breakers_for_sectors_pools_and_fund(monkeypatch):
    import sys

    # sectors EM failure trips push2 only, not push2his.
    fake_ak = SimpleNamespace(
        stock_board_industry_summary_ths=lambda: (_ for _ in ()).throw(RuntimeError("ths empty")),
        stock_board_industry_name_em=lambda: (_ for _ in ()).throw(RuntimeError("Remote end closed connection without response")),
        stock_zt_pool_em=lambda date=None: (_ for _ in ()).throw(RuntimeError("push2ex 429 too many requests")),
        stock_zt_pool_zbgc_em=lambda date=None: None,
    )
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)
    with pytest.raises(Exception):
        A.fetch_sectors_akshare()
    assert is_push2_blocked("push2") is True
    assert is_push2_blocked("push2his") is False

    with pytest.raises(EmptyDataError):
        A.fetch_sentiment_akshare("2026-12-28", 40)
    assert is_push2_blocked("push2ex") is True
    assert is_push2_blocked("push2his") is False

    # push2his breaker trips on fflow block error without tripping push2.
    reset_push2_breaker()
    monkeypatch.setattr(A.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("HTTP 429 Too Many Requests")))
    with pytest.raises(A.Push2RateLimited):
        A._main_flow_push2()
    assert is_push2_blocked("push2his") is True
    assert is_push2_blocked("push2") is False


def test_board_rank_tencent_shape(monkeypatch):
    monkeypatch.setattr(A, "_tencent_rank_all", lambda path, params, size, what: {
        "pt001": {
            "code": "pt001", "name": "银行", "zdf": "1.25", "turnover": "3500000",
            "zljlr": "120000", "zgb": "30/42",
            "lzg": {"code": "sh600000", "name": "浦发银行", "zdf": "4.5"},
        }
    })
    rows = A.board_rank_tencent("industry")
    assert len(rows) == 1
    r = rows[0]
    assert r["name"] == "银行" and r["chg_pct"] == 1.25 and r["up_count"] == 30
    assert r["leader_name"] == "浦发银行" and r["leader_chg_pct"] == 4.5
    assert r["turnover_yi"] == pytest.approx(350.0)
