"""Offline targeted tests for datasource-opt Slice 2 (tools/sources/overseas_multi.py)."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from tools.sources import overseas_multi as om
from tools.lib.constants import TZ_SHANGHAI


def test_us_holiday_calendar_covers_major_closures():
    # Easter 2026 = Apr 5 -> Good Friday = Apr 3 (Friday).
    assert om._easter_sunday(2026) == date(2026, 4, 5)
    assert not om._is_us_trading_day(date(2026, 4, 3))
    # Thanksgiving 2026 = 4th Thursday of Nov = Nov 26.
    assert not om._is_us_trading_day(date(2026, 11, 26))
    assert om._is_us_trading_day(date(2026, 11, 27))  # Black Friday market is open (early close)
    # Christmas 2026-12-25 (Friday) and New Year's 2027-01-01 (Friday) closed.
    assert not om._is_us_trading_day(date(2026, 12, 25))
    assert not om._is_us_trading_day(date(2027, 1, 1))
    # Christmas 2027-12-25 is Saturday -> observed Friday Dec 24 closed.
    assert not om._is_us_trading_day(date(2027, 12, 24))


@pytest.mark.parametrize(
    "session_date,asof_iso",
    [
        ("2026-12-24", "2026-12-28T18:00:00+08:00"),  # Christmas Thu -> Mon = 4 calendar days
        ("2026-12-23", "2026-12-28T18:00:00+08:00"),  # Christmas Wed -> Mon = 5 calendar days
        ("2026-12-31", "2027-01-05T18:00:00+08:00"),  # New Year holiday span
        ("2026-11-25", "2026-11-30T18:00:00+08:00"),  # Thanksgiving span
        ("2026-04-02", "2026-04-07T18:00:00+08:00"),  # Good Friday Easter long weekend
    ],
)
def test_holiday_gaps_keep_chg_and_us10y_bp(session_date, asof_iso):
    tnx = om._mk_quote(42.5, 42.3, session_date=session_date)
    gspc = om._mk_quote(6900.0, 6880.0, session_date=session_date)
    assert tnx is not None and gspc is not None
    filled = {"TNX": tnx, "GSPC": gspc}
    om._apply_freshness(filled, asof_iso)

    assert tnx.get("stale") is not True
    assert tnx["chg"] == pytest.approx(0.2, abs=1e-6)
    assert tnx["chg_pct"] is not None
    assert gspc.get("stale") is not True and gspc["chg_pct"] is not None

    us = om._build_us_obj(filled, asof_iso)
    assert us is not None
    assert us["bond_fx"]["us10y_pct"] == 4.25
    assert us["bond_fx"]["us10y_bp"] == 2  # +0.02% yield = +2bp, preserved across holiday
    assert "us10y_stale" not in us["bond_fx"]


def test_genuinely_stale_still_flagged_and_clears_change():
    filled = {
        "TNX": {**om._mk_quote(42.5, 42.3, session_date="2026-12-18"), "stale": False},
        "GSPC": om._mk_quote(6900.0, 6880.0, session_date="2026-12-16"),
    }
    om._apply_freshness(filled, "2026-12-28T18:00:00+08:00")
    assert filled["TNX"]["stale"] is True
    assert filled["TNX"]["chg"] is None and filled["TNX"]["chg_pct"] is None
    assert filled["GSPC"]["stale"] is True and filled["GSPC"]["chg_pct"] is None

    us = om._build_us_obj(filled, "2026-12-28T18:00:00+08:00")
    assert us["bond_fx"]["us10y_bp"] is None
    assert us["bond_fx"]["us10y_stale"] is True


def test_fresh_session_clears_prior_stale_marker():
    q = {**om._mk_quote(42.5, 42.3, session_date="2026-12-24"), "stale": True}
    om._apply_freshness({"TNX": q}, "2026-12-28T18:00:00+08:00")
    assert "stale" not in q and q["chg_pct"] is not None


def test_nr_p2_06_us10y_scale_guard_no_regression():
    # Mixed scales (raw >20 vs prev <20 or vice versa) never produce bp.
    mixed1 = {"TNX": {"value": 42.5, "prev_close": 4.23, "chg": 38.27, "stale": False}}
    mixed2 = {"TNX": {"value": 4.25, "prev_close": 42.3, "chg": -38.05, "stale": False}}
    for m in (mixed1, mixed2):
        us = om._build_us_obj(m, "2026-12-28T18:00:00+08:00")
        assert us["bond_fx"]["us10y_bp"] is None

    # Implausible bp jump rejected.
    crazy = {"TNX": {"value": 47.5, "prev_close": 42.3, "chg": 5.2, "stale": False}}  # +52bp > 50bp guard
    assert om._build_us_obj(crazy, "2026-12-28T18:00:00+08:00")["bond_fx"]["us10y_bp"] is None

    # Non-finite / non-positive rejected.
    nan_tnx = {"TNX": {"value": float("nan"), "prev_close": 42.3, "chg": 0.2, "stale": False}}
    assert om._build_us_obj(nan_tnx, "2026-12-28T18:00:00+08:00") is None

    # Valid same-scale pairs still work.
    ok1 = {"TNX": om._mk_quote(42.5, 42.3, session_date="2026-12-24")}
    ok2 = {"TNX": om._mk_quote(4.25, 4.20, session_date="2026-12-24")}
    assert om._build_us_obj(ok1, "2026-12-28T18:00:00+08:00")["bond_fx"]["us10y_bp"] == 2
    assert om._build_us_obj(ok2, "2026-12-28T18:00:00+08:00")["bond_fx"]["us10y_bp"] == 5


def test_leaders_carry_stale_and_session_date():
    filled = {
        "NVDA": {**om._mk_quote(150.0, 148.0, session_date="2026-12-24"), "asof": "2026-12-28T18:00:00+08:00"},
        "AAPL": {**om._mk_quote(250.0, 248.0, session_date="2026-12-10"), "asof": "2026-12-28T18:00:00+08:00"},
        "7203": {**om._mk_quote(3000.0, 2990.0, session_date="2026-12-26"), "asof": "2026-12-28T18:00:00+08:00"},
    }
    om._apply_freshness(filled, "2026-12-28T18:00:00+08:00")
    extras = om._build_extras(filled)
    leaders = {l["code"]: l for l in extras["leaders"]}
    assert len(leaders) == 3
    for l in extras["leaders"]:
        assert "stale" in l and "session_date" in l

    assert leaders["NVDA"]["stale"] is False
    assert leaders["NVDA"]["session_date"] == "2026-12-24"
    assert leaders["NVDA"]["chg_pct"] is not None
    assert leaders["AAPL"]["stale"] is True
    assert leaders["AAPL"]["session_date"] == "2026-12-10"
    assert leaders["AAPL"]["chg_pct"] is None


def test_fetch_overseas_multi_end_to_end_holiday_and_leaders(monkeypatch):
    asof = datetime(2026, 12, 28, 18, 0, tzinfo=om.TZ_SHANGHAI).isoformat(timespec="seconds")
    tnx = om._mk_quote(42.5, 42.3, session_date="2026-12-24")
    gspc = om._mk_quote(6900.0, 6880.0, session_date="2026-12-24")
    nvda = om._mk_quote(150.0, 148.0, session_date="2026-12-24")

    monkeypatch.setattr(om, "_fetch_yahoo", lambda specs: {"TNX": dict(tnx), "GSPC": dict(gspc), "NVDA": dict(nvda)})
    for name in om.SOURCE_ORDER:
        if name != "yahoo":
            monkeypatch.setattr(om, f"_fetch_{name}", lambda specs: {})
    monkeypatch.setattr(om.time, "sleep", lambda *_: None)

    us_obj, _jpkr, extras, prov = om.fetch_overseas_multi(now=datetime(2026, 12, 28, 18, 0, tzinfo=om.TZ_SHANGHAI))
    assert prov["yahoo"]["status"] == "ok"
    assert us_obj is not None
    assert us_obj["bond_fx"]["us10y_bp"] == 2
    assert all(i.get("stale") is not True for i in us_obj["indices"])
    nvda_row = next(l for l in extras["leaders"] if l["code"] == "NVDA")
    assert nvda_row["stale"] is False and nvda_row["session_date"] == "2026-12-24"
    assert extras["leaders"][0]["chg_pct"] is not None or nvda_row["chg_pct"] is not None
