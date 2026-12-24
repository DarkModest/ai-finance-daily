"""Fully offline tests for the multi-source overseas quote adapter.

Every network source is monkeypatched with a fake payload/behaviour; nothing
touches the network. The chain runner resolves ``_fetch_<name>`` from globals,
so patching those module attributes is enough.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.sources import overseas_multi as om


def _q(value, prev=None, pct=None, sdate="2026-12-23"):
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
        "USDJPY": _q(161.86, 161.84, 0.01),
        "KS11": _q(5265.43, 5223.6, 0.80),
        "USDKRW": _q(1335.82, 1359.0, -1.73),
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
        "VIX": _q(21.67, 21.67, 0.0),
        "TNX": _q(4.15, 4.10, None),
        "DXY": _q(106.2, 106.3, -0.09),
        "N225": _q(44946.64, 45355.0, -0.90),
        "KS11": _q(5265.43, 5223.6, 0.80),
        "USDJPY": _q(161.86, 161.84, 0.01),
        "USDKRW": _q(1335.82, 1359.0, -1.73),
        "NVDA": _q(140.81, 134.93, 4.36),
        "GOLD": _q(3670.11, 3641.6, 0.78),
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
    assert all({"code", "name", "value", "chg_pct", "region"} <= set(l) for l in extras["leaders"])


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
    assert {"USDJPY", "GOLD"} <= keys
