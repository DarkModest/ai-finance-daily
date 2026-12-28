"""Fully offline tests for the multi-source overseas quote adapter.

Every network source is monkeypatched with a fake payload/behaviour; nothing
touches the network. The chain runner resolves ``_fetch_<name>`` from globals,
so patching those module attributes is enough.
"""
from __future__ import annotations

from datetime import datetime
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.sources import overseas_multi as om


def _q(value, prev=None, pct=None, sdate=None):
    if sdate is None:
        sdate = datetime.now(om.TZ_SHANGHAI).date().isoformat()
    return {"value": value, "prev_close": prev, "chg": (value - prev) if prev is not None else None,
            "chg_pct": pct if pct is not None else ((value / prev - 1) * 100 if prev else None),
            "session_date": sdate}


@pytest.fixture
def patch_chain(monkeypatch):
    """Install fake source functions; unspecified sources return {} (empty)."""

    def install(**fakes):
        calls = {"order": []}

        def make(name, behaviour):
            def fn(specs):
                calls["order"].append(name)
                if isinstance(behaviour, Exception):
                    raise behaviour
                return behaviour
            return fn

        for name in om.SOURCE_ORDER:
            monkeypatch.setattr(om, f"_fetch_{name}", make(name, fakes.get(name, {})))
        return calls

    return install


def test_falls_back_when_first_source_raises_429(patch_chain):
    """(1) primary source 429 -> second source supplies, provenance=fallback."""
    sina_payload = {
        "GSPC": _q(7378.44, 7316.93, 0.82),
        "IXIC": _q(25028.96, 24745.98, 1.14),
        "DJI": _q(50106.46, 49781.23, 0.65),
        "N225": _q(44946.64, 45355.0, -0.90),
        "KS11": _q(5265.43, 5223.6, 0.80),
    }
    patch_chain(yahoo=om.BlockedSource("yahoo HTTP 429 rate limited"), sina=sina_payload)

    us, jpkr, extras, prov = om.fetch_overseas_multi()

    # yahoo blocked -> unavailable; sina is not first priority -> fallback.
    assert prov["yahoo"]["status"] == "unavailable"
    assert prov["sina"]["status"] == "fallback"
    assert prov["sina"]["count"] == len(sina_payload)
    # data actually came through on the fallback source.
    assert us is not None and us["indices"]
    assert jpkr is not None and jpkr["nikkei225"] == pytest.approx(44946.64)


def test_shapes_are_stable(patch_chain):
    """(2) stable us_obj / jpkr_obj / extras shapes; first source -> ok."""
    yahoo_payload = {
        "GSPC": _q(7378.44, 7316.93, 0.82),
        "IXIC": _q(25028.96, 24745.98, 1.14),
        "DJI": _q(50106.46, 49781.23, 0.65),
        "SOX": _q(9831.26, 9662.63, 1.75),
        "TNX": _q(4.15, 4.10, None),
        "DXY": _q(106.2, 106.3, -0.09),
        "N225": _q(44946.64, 45355.0, -0.90),
        "KS11": _q(5265.43, 5223.6, 0.80),
        "USDJPY": _q(161.86, 161.84, 0.01),
        "USDKRW": _q(1335.82, 1359.0, -1.73),
        "NVDA": _q(140.81, 134.93, 4.36),
        "GOLD": _q(3670.11, 3641.6, 0.78),
        "OIL": _q(87.91, 88.18, -0.31),
    }
    patch_chain(yahoo=yahoo_payload)

    us, jpkr, extras, prov = om.fetch_overseas_multi()

    assert prov["yahoo"]["status"] == "ok"  # first-priority source supplied
    assert set(us.keys()) == {"indices", "bond_fx"}
    assert set(us["bond_fx"].keys()) == {"us10y_pct", "us10y_bp", "dxy", "dxy_chg_pct", "asof"}
    idx = us["indices"][0]
    assert set(idx.keys()) == {"code", "name", "value", "prev_close", "chg", "chg_pct", "session_date", "asof"}

    assert set(jpkr.keys()) == {
        "nikkei225", "nikkei_chg_pct", "nikkei_session_date",
        "usdjpy", "usdjpy_chg_pct", "kospi", "kospi_chg_pct",
        "kospi_session_date", "usdkrw", "asof",
    }
    assert set(extras.keys()) == {"leaders", "commodities", "fx"}
    assert extras["commodities"][0]["unit"] == "USD/oz"
    oil_item = next(c for c in extras["commodities"] if c["name"] == "布油")
    assert oil_item == {"name": "布油", "value": 87.91, "chg_pct": -0.31, "unit": "USD/bbl"}
    assert all(c["name"] != "原油" for c in extras["commodities"])
    assert all({"code", "name", "value", "chg_pct", "region"} <= set(l) for l in extras["leaders"])


def test_brent_spec_and_sina_fallback(patch_chain):
    """Brent (布油) replaces WTI: BZ=F / hf_OIL, sina fallback yields real quote."""
    brent = om.SPEC_BY_KEY["OIL"]
    assert brent.name == "布油"
    assert brent.sym("yahoo") == "BZ=F"
    assert brent.sym("sina") == "hf_OIL"
    assert brent.sym("stooq") is None

    # Sina hq_str_hf_OIL real-world field layout: 0=last, 8=prev_settle, 12=date.
    raw = "87.908,,87.970,88.000,88.530,87.410,03:00:00,88.450,88.180,0,1,1,2026-12-25,布伦特原油,146817"
    patch_chain(yahoo=om.BlockedSource("yahoo HTTP 429"),
                sina={"OIL": om._parse_sina_line("hf_OIL", raw)})

    _, _, extras, prov = om.fetch_overseas_multi()

    assert prov["sina"]["status"] == "fallback"
    assert extras["commodities"] == [
        {"name": "布油", "value": 87.91, "chg_pct": -0.31, "unit": "USD/bbl"}
    ]


def test_partial_symbol_failure_does_not_raise(patch_chain):
    """(3) only some symbols resolve -> no raise, missing fields stay None (no zero-fill)."""
    patch_chain(sina={"GSPC": _q(7378.44, 7316.93, 0.82)})

    us, jpkr, extras, prov = om.fetch_overseas_multi()

    assert us is not None
    assert [i["code"] for i in us["indices"]] == ["GSPC"]
    assert us["bond_fx"]["dxy"] is None  # not fabricated
    assert jpkr is None  # nothing JP/KR -> honestly None, no zero fill


def test_provenance_records_ok_and_fallback_together(patch_chain):
    """(4) a source that supplies later is 'fallback'; an earlier one is 'ok'."""
    # yahoo supplies GSPC (primary -> ok); sina fills the rest (fallback).
    patch_chain(
        yahoo={"GSPC": _q(7378.44, 7316.93, 0.82)},
        stooq=om.BlockedSource("stooq 404"),
        sina={"IXIC": _q(25028.96, 24745.98, 1.14),
              "N225": _q(44946.64, 45355.0, -0.90)},
    )
    us, jpkr, extras, prov = om.fetch_overseas_multi()

    assert prov["yahoo"]["status"] == "ok"
    assert prov["yahoo"]["count"] == 1
    assert prov["stooq"]["status"] == "unavailable"
    assert prov["sina"]["status"] == "fallback"
    assert prov["sina"]["count"] == 2
    assert prov["tencent"]["status"] == "unavailable"


def test_raises_only_when_everything_fails(patch_chain):
    patch_chain(
        yahoo=om.BlockedSource("429"),
        stooq=om.BlockedSource("404"),
        sina=om.BlockedSource("403"),
        tencent=om.BlockedSource("403"),
        akshare=om.BlockedSource("rate limit"),
        yfinance=om.BlockedSource("429"),
    )
    with pytest.raises(RuntimeError):
        om.fetch_overseas_multi()


def test_symbols_cfg_filters_specs():
    specs = om._select_specs({"US": ["^GSPC", "^IXIC"], "JP": ["^N225"], "KR": []})
    keys = {s.key for s in specs}
    assert {"GSPC", "IXIC", "N225"} <= keys
    assert "DJI" not in keys and "KS11" not in keys
    # fx + commodities defaults are always retained.
    assert {"USDCNY", "GOLD"} <= keys


def test_parse_treasury_yield_csv_dgs10():
    csv_text = (
        'Date,"1 Mo","3 Mo","2 Yr","10 Yr","30 Yr"\n'
        '12/23/2026,4.30,4.28,4.10,4.25,4.45\n'
        '12/24/2026,4.33,4.31,4.15,4.28,4.49\n'
    )
    q = om._parse_treasury_yield_csv(csv_text)
    assert q is not None
    assert q["value"] == pytest.approx(4.28)
    assert q["prev"] == pytest.approx(4.25)
    assert q["session_date"] == "2026-12-24"


def test_parse_treasury_yield_csv_bad():
    assert om._parse_treasury_yield_csv("") is None
    assert om._parse_treasury_yield_csv("Date,1 Mo\n12/24/2026,4.3") is None


def test_parse_fred_dgs10_csv():
    csv_text = (
        "observation_date,DGS10\n"
        "2026-12-22,4.20\n"
        "2026-12-23,4.25\n"
        "2026-12-24,4.28\n"
    )
    q = om._parse_fred_csv(csv_text)
    assert q is not None
    assert q["value"] == pytest.approx(4.28)
    assert q["prev"] == pytest.approx(4.25)
    assert q["session_date"] == "2026-12-24"


def test_parse_fred_skips_missing_dots():
    csv_text = (
        "observation_date,DGS10\n"
        "2026-12-22,4.20\n"
        "2026-12-23,.\n"
        "2026-12-24,4.28\n"
    )
    q = om._parse_fred_csv(csv_text)
    assert q is not None and q["value"] == pytest.approx(4.28)
    assert q["prev"] == pytest.approx(4.20)


def test_bond_fx_from_treasury_value_not_scaled():
    """A treasury 4.28% quote must land as 4.28, not 0.43."""
    tnx = om._parse_treasury_yield_csv(
        'Date,"10 Yr"\n12/23/2026,4.25\n12/24/2026,4.28\n'
    )
    filled = {"TNX": {**om._mk_quote(tnx["value"], tnx["prev"], session_date=tnx["session_date"]), "asof": "2026-12-24T18:00:00+08:00"}}
    us = om._build_us_obj(filled, "2026-12-24T18:00:00+08:00")
    assert us is not None
    assert us["bond_fx"]["us10y_pct"] == pytest.approx(4.28)
    assert us["bond_fx"]["us10y_bp"] == 3


def test_parse_eastmoney_kline_kospi_scales_to_points():
    """KOSPI klines already carry points: 5246.43, not 524643."""
    payload = ('{"rc":0,"data":{"code":"KS11","market":100,"klines":'
               '["2026-12-23,5200.64,5223.44","2026-12-24,5293.32,5246.43"]}}')
    q = om._parse_eastmoney_kline(payload)
    assert q is not None
    assert q["value"] == pytest.approx(5246.43)
    assert q["prev_close"] == pytest.approx(5223.44)
    assert q["chg_pct"] == pytest.approx(0.44, abs=0.01)
    assert q["session_date"] == "2026-12-24"


def test_parse_eastmoney_kline_invalid_returns_none():
    assert om._parse_eastmoney_kline('{"rc":100,"data":null}') is None
    assert om._parse_eastmoney_kline('not json') is None
    assert om._parse_eastmoney_kline('{"data":{"klines":[]}}') is None


def test_empty_sources_fall_through_to_eastmoney_kline(patch_chain):
    """sina empty / tencent none_match / akshare empty must not count as success."""
    patch_chain(
        yahoo={}, stooq={}, sina={}, tencent={}, akshare={},
        eastmoney_kline={"KS11": _q(5246.43, 5223.44, 0.44, "2026-12-24")},
        yfinance={},
    )
    # Fixed injected clock (Mon 2026-12-28, 1 intervening weekday after Christmas
    # weekend): wall-clock independent (R-P2-01 / R-P3-21).
    us, jpkr, extras, prov = om.fetch_overseas_multi(
        now=datetime(2026, 12, 28, 18, 0, tzinfo=om.TZ_SHANGHAI)
    )
    assert jpkr is not None and jpkr["kospi"] == pytest.approx(5246.43)
    assert jpkr["kospi_chg_pct"] == pytest.approx(0.44)
    assert prov["eastmoney_kline"]["status"] == "fallback"
    assert prov["eastmoney_kline"]["count"] == 1
    assert prov["sina"]["status"] == "unavailable"


def test_parse_naver_kospi_quote():
    payload = ('{"datas":[{"closePrice":"5,246.43","compareToPreviousClosePrice":"22.99",'
               '"fluctuationsRatio":"0.44","localTradedAt":"2026-12-24T16:15:00+09:00"}]}')
    q = om._parse_naver_index(payload)
    assert q is not None
    assert q["value"] == pytest.approx(5246.43)
    assert q["prev_close"] == pytest.approx(5223.44)
    assert q["chg_pct"] == pytest.approx(0.44)
    assert q["session_date"] == "2026-12-24"


def test_naver_fills_kospi_before_eastmoney(patch_chain):
    """KR fallback: Naver supplies KOSPI when yahoo/stooq/sina/tencent are empty."""
    patch_chain(
        yahoo={}, stooq={}, sina={}, tencent={}, akshare={},
        naver={"KS11": _q(5246.43, 5223.44, 0.44, "2026-12-24")},
        eastmoney_kline={}, yfinance={},
    )
    us, jpkr, extras, prov = om.fetch_overseas_multi(
        now=datetime(2026, 12, 28, 18, 0, tzinfo=om.TZ_SHANGHAI)
    )
    assert jpkr is not None and jpkr["kospi"] == pytest.approx(5246.43)
    assert prov["naver"]["status"] == "fallback"
    assert prov["naver"]["count"] == 1


def test_parse_naver_world_dxy_quote():
    payload = ('{"datas":[{"closePrice":"106.31","compareToPreviousClosePrice":"-0.05",'
               '"fluctuationsRatio":"-0.05","localTradedAt":"2026-12-24T04:55:17-05:00"}]}')
    q = om._parse_naver_index(payload)
    assert q is not None and q["value"] == pytest.approx(106.31)
    assert q["prev_close"] == pytest.approx(106.36)
    assert q["chg_pct"] == pytest.approx(-0.05)


# ---------------------------------------------------------------------------
# US 10Y bond yield: treasury/FRED robustness (task: us10y_pct must resolve)
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


def test_fetch_treasury_strips_bom_and_fills_tnx(monkeypatch):
    csv_text = (
        "\ufeffDate,\"1 Mo\",\"10 Yr\",\"30 Yr\"\n"
        "12/23/2026,4.30,4.25,4.45\n"
        "12/24/2026,4.33,5.03,4.49\n"
    )
    monkeypatch.setattr(om, "_get", lambda *a, **k: _Resp(200, csv_text))
    out = om._fetch_treasury([s for s in om.US_BOND if s.key == "TNX"])
    assert "TNX" in out
    assert out["TNX"]["value"] == pytest.approx(5.03)
    assert out["TNX"]["prev_close"] == pytest.approx(4.25)


def test_fetch_fred_retries_once_then_succeeds(monkeypatch):
    import requests

    calls = {"n": 0}

    def fake_get(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ReadTimeout("slow")
        return _Resp(200, "observation_date,DGS10\n2026-12-23,4.25\n2026-12-24,4.30\n")

    monkeypatch.setattr(om, "_get", fake_get)
    monkeypatch.setattr(om.time, "sleep", lambda *_: None)
    out = om._fetch_fred([s for s in om.US_BOND if s.key == "TNX"])
    assert out["TNX"]["value"] == pytest.approx(4.30)
    assert calls["n"] == 2


def test_fetch_fred_raises_blocked_after_retries(monkeypatch):
    import requests

    def fake_get(*a, **k):
        raise requests.ReadTimeout("still slow")

    monkeypatch.setattr(om, "_get", fake_get)
    monkeypatch.setattr(om.time, "sleep", lambda *_: None)
    with pytest.raises(om.BlockedSource):
        om._fetch_fred([s for s in om.US_BOND if s.key == "TNX"])


def test_tnx_final_bond_fx_has_value_and_bp(mark=None):
    """End-to-end: a treasury 5.03 print lands as 5.03% with +1bp, not scaled/comma'd."""
    parsed = om._parse_treasury_yield_csv(
        'Date,"10 Yr"\n12/23/2026,5.02\n12/24/2026,5.03\n'
    )
    q = om._mk_quote(parsed["value"], parsed["prev"], session_date=parsed["session_date"])
    filled = {"TNX": {**q, "asof": "2026-12-24T20:00:00+08:00"}}
    us = om._build_us_obj(filled, "2026-12-24T20:00:00+08:00")
    assert us["bond_fx"]["us10y_pct"] == pytest.approx(5.03)
    assert us["bond_fx"]["us10y_bp"] == 1


# ---------------------------------------------------------------------------
# P1 fixes: USDJPY/USDKRW specs, removed TYX/IRX/KQ11, Sina b_NKY/fx_ parsing
# ---------------------------------------------------------------------------


def test_removed_symbols_absent_from_specs_and_config():
    import yaml

    for removed in ("TYX", "IRX", "KQ11"):
        assert removed not in om.SPEC_BY_KEY
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    syms = {s for grp in cfg["sources"]["overseas"]["symbols"].values() for s in grp}
    for removed_sym in ("^TYX", "^IRX", "^KQ11"):
        assert removed_sym not in syms


def test_jpkr_fx_specs_retained_and_populated(patch_chain):
    for key, yahoo in (("USDJPY", "JPY=X"), ("USDKRW", "KRW=X")):
        assert key in om.SPEC_BY_KEY
        assert om.SPEC_BY_KEY[key].sym("yahoo") == yahoo
    selected = {s.key for s in om._select_specs({"US": ["^GSPC"], "JP": ["^N225"], "KR": ["^KS11"]})}
    assert {"USDJPY", "USDKRW", "USDCNY"} <= selected

    patch_chain(
        yahoo=om.BlockedSource("yahoo blocked"),
        sina={
            "N225": om._parse_sina_line(
                "b_NKY",
                "日经225指数,60244.8200,-370.57,-0.61,2:12 AM,14:12:00,2026-12-25,14:30:01,60493.3600,60615.3900,60722.8500,60153.6200,0",
            ),
            "USDJPY": om._parse_sina_line(
                "fx_susdjpy",
                "05:22:09,161.920000,161.930000,161.920000,2400,161.910000,162.000000,161.760000,161.920000,美元兑日元即期汇率,-0.010000,-0.020000,0.001482,,163.980000,152.100000,,2026-12-26",
            ),
            "USDKRW": om._parse_sina_line(
                "fx_susdkrw",
                "05:55:43,1332.4,1333.2,1332.800000,9.88e+04,1333.520000,1342.320000,1332.440000,1332.4,美元兑韩元即期汇率,-0.03,-0.4,0.007409,,1561.500000,1310.300000,,2026-12-26",
            ),
        },
    )
    _, jpkr, extras, prov = om.fetch_overseas_multi(
        now=datetime(2026, 12, 28, 18, 0, tzinfo=om.TZ_SHANGHAI)
    )
    assert prov["sina"]["status"] == "fallback"
    assert jpkr is not None
    assert jpkr["nikkei225"] == pytest.approx(60244.82)
    assert jpkr["nikkei_session_date"] == "2026-12-25"
    assert jpkr["usdjpy"] == pytest.approx(161.92)
    assert jpkr["usdjpy_chg_pct"] == pytest.approx(-0.01)
    assert jpkr["usdkrw"] == pytest.approx(1332.4)
    fx_by_pair = {f["pair"]: f for f in extras["fx"]}
    assert fx_by_pair["美元/日元"]["chg_pct"] == pytest.approx(-0.01)
    assert fx_by_pair["美元/韩元"]["chg_pct"] == pytest.approx(-0.03)


def test_n225_uses_live_sina_b_nky_and_naver():
    n225 = om.SPEC_BY_KEY["N225"]
    assert n225.sym("sina") == "b_NKY"
    assert n225.sym("naver") == ".N225"
    ks11 = om.SPEC_BY_KEY["KS11"]
    assert ks11.sym("sina") == "b_KOSPI"

    q_n225 = om._parse_sina_line(
        "b_NKY",
        "日经225指数,60244.8200,-370.57,-0.61,2:12 AM,14:12:00,2026-12-25,14:30:01,60493.3600,60615.3900,60722.8500,60153.6200,0",
    )
    assert q_n225 == {
        "value": 60244.82,
        "prev_close": 60615.39,
        "chg": -370.57,
        "chg_pct": -0.61,
        "session_date": "2026-12-25",
    }

    q_ks = om._parse_sina_line(
        "b_KOSPI",
        "韩国KOSPI指数,5246.4300,22.99,0.44,2:27 AM,14:27:00,2026-12-24,21:26:42,5293.3200,5223.4400,5297.6000,5230.4800,0",
    )
    assert q_ks == {
        "value": 5246.43,
        "prev_close": 5223.44,
        "chg": 22.99,
        "chg_pct": 0.44,
        "session_date": "2026-12-24",
    }


def test_sina_fx_chg_and_chg_pct_not_swapped():
    q = om._parse_sina_line(
        "fx_susdkrw",
        "05:55:43,1332.4,1333.2,1332.800000,9.88e+04,1333.520000,1342.320000,1332.440000,1332.4,美元兑韩元即期汇率,-0.03,-0.4,0.007409,,1561.500000,1310.300000,,2026-12-26",
    )
    assert q is not None
    assert q["value"] == pytest.approx(1332.4)
    assert q["chg_pct"] == pytest.approx(-0.03)
    assert q["chg"] == pytest.approx(-0.4)
    assert q["session_date"] == "2026-12-26"
