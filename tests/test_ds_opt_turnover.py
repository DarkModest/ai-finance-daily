from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from tools.lib.constants import TZ_SHANGHAI
from tools.sources import turnover as tv


def _boom(*args, **kwargs):
    raise AssertionError("unexpected upstream call")


def _forbid_upstream(monkeypatch):
    for name in (
        "_fetch_tencent_kline",
        "_fetch_ths_kline",
        "_fetch_exchange",
        "_fetch_eastmoney",
    ):
        monkeypatch.setattr(tv, name, _boom)
    monkeypatch.setattr(tv.requests, "get", _boom)
    monkeypatch.setattr(tv.requests, "post", _boom)
    monkeypatch.setattr(tv.subprocess, "run", _boom)
    monkeypatch.setattr(tv.shutil, "which", lambda name: (_ for _ in ()).throw(AssertionError("curl must not be used")))


class _Resp:
    def __init__(self, payload):
        self.status_code = 200
        self.text = json.dumps(payload, ensure_ascii=False)


def test_steady_state_uses_local_snapshot_with_zero_upstream(tmp_path, monkeypatch):
    cache = tmp_path / "turnover"
    prev = date(2026, 12, 25)
    tv.record_turnover_snapshot(
        prev,
        total_yi=12002.5,
        sh_yi=5563.9,
        sz_yi=6438.6,
        cum_yi={
            "09:30": 1200.0,
            "10:30": 8000.0,
            "11:30": 10000.0,
            "15:00": 12002.5,
        },
        full_day=True,
        source="tencent_kline",
        cache_dir=cache,
    )
    _forbid_upstream(monkeypatch)

    got = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert got is not None
    assert got["source"] == "local_snapshot"
    assert got["date"] == "2026-12-25"
    assert got["prev_yi"] == pytest.approx(12002.5)
    assert got["sh_yi"] == pytest.approx(5563.9)
    assert got["sz_yi"] == pytest.approx(6438.6)

    turnover = {"total_yi": 11982.7, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    tv.attach_prev_turnover(turnover, prev, now_hhmm="10:30", cache_dir=cache)
    assert turnover["prev_yi"] == pytest.approx(12002.5)
    assert turnover["yest_full_yi"] == pytest.approx(12002.5)
    assert turnover["prev_date"] == "2026-12-25"
    assert turnover["prev_source"] == "local_snapshot"
    # Static chg_pct stays vs yesterday full-day (validate_core A3 + SSR template).
    assert turnover["chg_pct"] == pytest.approx(round((11982.7 - 12002.5) / 12002.5 * 100.0, 1))
    assert turnover.get("yest_same_yi") is None

    same, chg = tv.compute_same_time_compare(prev, "10:30", 8400.0, cache_dir=cache)
    assert same == pytest.approx(8000.0)
    assert chg == pytest.approx(round((8400.0 / 8000.0 - 1.0) * 100.0, 2))

    # Nearest curve minute <= hhmm; before first point / missing total stays None.
    assert tv.yest_same_from_snapshot(prev, "10:45", cache_dir=cache) == pytest.approx(8000.0)
    assert tv.yest_same_from_snapshot(prev, "09:00", cache_dir=cache) is None
    same_none, chg_none = tv.compute_same_time_compare(prev, "10:30", 0.0, cache_dir=cache)
    assert same_none == pytest.approx(8000.0) and chg_none is None


def test_cold_start_falls_back_tencent_once_and_persists(tmp_path, monkeypatch):
    cache = tmp_path / "turnover"
    prev = date(2026, 12, 25)
    calls = {"get": 0, "post": 0}

    def fake_get(url, params=None, headers=None, timeout=None, **kwargs):
        calls["get"] += 1
        params = params or {}
        if "newfqkline" in url:
            sym = str(params.get("param", "")).split(",")[0]
            amount_wan = 55638629.76 if sym == "sh000001" else 72038250.0
            return _Resp(
                {
                    "data": {
                        sym: {
                            "day": [
                                ["2026-12-24", 1, 1, 1, 1, 1, {}, 0, 99999999.0],
                                ["2026-12-25", 1, 1, 1, 1, 1, {}, 0, amount_wan],
                            ]
                        }
                    }
                }
            )
        if "day/query" in url:
            code = params.get("code")
            if code == "sh000001":
                rows = [
                    "0930 3500 100 100000000000",
                    "1000 3510 200 300000000000",
                    "1500 3520 900 556386297600",
                ]
            else:
                rows = [
                    "0930 12000 100 200000000000",
                    "1000 12100 200 500000000000",
                    "1500 12200 900 720382500000",
                ]
            return _Resp(
                {
                    "data": {
                        code: {
                            "data": [
                                {"date": "20261224", "data": ["0930 1 1 1"]},
                                {"date": "20261225", "data": rows},
                            ]
                        }
                    }
                }
            )
        raise AssertionError(f"unexpected GET {url}")

    def fake_post(*args, **kwargs):
        calls["post"] += 1
        raise AssertionError("THS POST must not be called when tencent succeeds")

    monkeypatch.setattr(tv.requests, "get", fake_get)
    monkeypatch.setattr(tv.requests, "post", fake_post)
    monkeypatch.setattr(tv, "_fetch_ths_kline", _boom)
    monkeypatch.setattr(tv, "_fetch_exchange", _boom)
    monkeypatch.setattr(tv, "_fetch_eastmoney", _boom)

    got = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert got is not None
    assert got["source"] == "tencent_kline"
    assert got["date"] == "2026-12-25"
    assert got["prev_yi"] == pytest.approx(round(55638629.76 / 10000.0 + 72038250.0 / 10000.0, 1))
    assert got["sh_yi"] == pytest.approx(round(55638629.76 / 10000.0, 1))
    assert got["sz_yi"] == pytest.approx(round(72038250.0 / 10000.0, 1))
    # One bounded round: 2 daily klines + 2 minute curves; no POST, no push2his.
    assert calls == {"get": 4, "post": 0}

    snap = tv.read_local_snapshot(prev, cache_dir=cache)
    assert snap is not None
    assert snap["source"] == "tencent_kline"
    assert snap["full_day"] is True
    assert snap["cum_yi"]["10:00"] == pytest.approx(8000.0)
    assert snap["total_yi"] == pytest.approx(got["prev_yi"], abs=0.1)
    assert (cache / "2026-12-25.json").exists()
    assert (cache / "latest.json").exists()

    # Second and third calls hit local snapshot with zero additional HTTP.
    got2 = tv.fetch_prev_turnover(prev, cache_dir=cache)
    got3 = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert got2 is not None and got3 is not None
    assert got2["source"] == "local_snapshot"
    assert got3["source"] == "local_snapshot"
    assert got2["prev_yi"] == pytest.approx(got["prev_yi"])
    assert calls == {"get": 4, "post": 0}
    assert tv.yest_same_from_snapshot(prev, "10:00", cache_dir=cache) == pytest.approx(8000.0)
    same, chg = tv.compute_same_time_compare(prev, "10:30", 8400.0, cache_dir=cache)
    assert same == pytest.approx(8000.0) and chg == pytest.approx(5.0)


def test_fallback_ths_kline_when_tencent_fails(tmp_path, monkeypatch):
    cache = tmp_path / "turnover"
    prev = date(2026, 12, 25)
    ts_ms = int(datetime(2026, 12, 25, 15, 0, tzinfo=TZ_SHANGHAI).timestamp() * 1000)
    posts = []

    def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
        body = json or {}
        code = body["code_list"][0]["codes"][0]
        posts.append((url, code, body["code_list"][0]["market"]))
        amount_yuan = 592000000000.0 if code == "1A0001" else 720000000000.0
        return _Resp({"data": {"quote_data": [{"value": [[ts_ms, 1, 1, 1, 1, 1, amount_yuan]]}]}})

    monkeypatch.setattr(tv.requests, "post", fake_post)
    monkeypatch.setattr(tv.requests, "get", _boom)
    monkeypatch.setattr(tv, "_fetch_tencent_kline", lambda d, cache_dir=None: None)
    monkeypatch.setattr(tv, "_fetch_exchange", _boom)
    monkeypatch.setattr(tv, "_fetch_eastmoney", _boom)

    got = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert got is not None
    assert got["source"] == "ths_kline"
    assert got["prev_yi"] == pytest.approx(13120.0)
    assert got["sh_yi"] == pytest.approx(5920.0)
    assert got["sz_yi"] == pytest.approx(7200.0)
    assert len(posts) == 2
    assert {p[1] for p in posts} == {"1A0001", "399001"}
    assert (cache / "2026-12-25.json").exists()
    snap = tv.read_local_snapshot(prev, cache_dir=cache)
    assert snap is not None and snap["source"] == "ths_kline"
    assert snap["total_yi"] == pytest.approx(13120.0)

    got2 = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert got2 is not None and got2["source"] == "local_snapshot"
    assert len(posts) == 2


def test_interrupted_snapshot_triggers_fallback_chain_and_persists(tmp_path, monkeypatch):
    cache = tmp_path / "turnover"
    cache.mkdir(parents=True)
    prev = date(2026, 12, 25)
    # Snapshot exists but total_yi is missing/invalid -> not a valid local hit.
    (cache / "2026-12-25.json").write_text(
        json.dumps({"date": "2026-12-25", "cum_yi": {"10:00": 5000.0}, "source": "tencent_kline"}),
        encoding="utf-8",
    )
    assert tv.read_local_snapshot(prev, cache_dir=cache) is None

    calls = []
    monkeypatch.setattr(tv, "_fetch_tencent_kline", lambda d, cache_dir=None: calls.append("tencent") or None)
    monkeypatch.setattr(tv, "_fetch_ths_kline", lambda d, cache_dir=None: calls.append("ths") or None)
    monkeypatch.setattr(
        tv,
        "_fetch_exchange",
        lambda d: calls.append("exchange")
        or {
            "prev_yi": 13123.5,
            "sh_yi": 5919.7,
            "sz_yi": 7203.8,
            "source": "sse_szse",
            "date": "2026-12-25",
        },
    )
    monkeypatch.setattr(tv, "_fetch_eastmoney", _boom)
    monkeypatch.setattr(tv.requests, "get", _boom)
    monkeypatch.setattr(tv.requests, "post", _boom)

    got = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert calls == ["tencent", "ths", "exchange"]
    assert got is not None
    assert got["source"] == "sse_szse"
    assert got["prev_yi"] == pytest.approx(13123.5)
    snap = tv.read_local_snapshot(prev, cache_dir=cache)
    assert snap is not None
    assert snap["source"] == "sse_szse" and snap["full_day"] is True
    assert snap["total_yi"] == pytest.approx(13123.5)

    got2 = tv.fetch_prev_turnover(prev, cache_dir=cache)
    assert got2 is not None and got2["source"] == "local_snapshot"
    assert calls == ["tencent", "ths", "exchange"]


def test_all_fallbacks_fail_keeps_prev_none_never_zero(tmp_path, monkeypatch):
    cache = tmp_path / "turnover"
    prev = date(2026, 12, 25)
    calls = []
    monkeypatch.setattr(tv, "_fetch_tencent_kline", lambda d, cache_dir=None: calls.append("tencent") or None)
    monkeypatch.setattr(tv, "_fetch_ths_kline", lambda d, cache_dir=None: calls.append("ths") or None)
    monkeypatch.setattr(tv, "_fetch_exchange", lambda d: calls.append("exchange") or None)
    monkeypatch.setattr(tv, "_fetch_eastmoney", _boom)
    monkeypatch.setattr(tv.requests, "get", _boom)
    monkeypatch.setattr(tv.requests, "post", _boom)

    assert tv.fetch_prev_turnover(prev, cache_dir=cache) is None
    assert calls == ["tencent", "ths", "exchange"]

    turnover = {"total_yi": 11200.0, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    tv.attach_prev_turnover(turnover, prev, now_hhmm="10:30", cache_dir=cache)
    assert turnover["prev_yi"] is None
    assert turnover["chg_pct"] is None
    assert turnover.get("yest_same_yi") is None
    assert turnover.get("yest_full_yi") is None
    assert tv.yest_same_from_snapshot(prev, "10:30", cache_dir=cache) is None
    assert tv.compute_same_time_compare(prev, "10:30", 11200.0, cache_dir=cache) == (None, None)


def test_wrong_date_snapshot_not_used_as_prev_match(tmp_path, monkeypatch):
    cache = tmp_path / "turnover"
    prev = date(2026, 12, 25)
    tv.record_turnover_snapshot(
        date(2026, 12, 24),
        total_yi=12000.0,
        cum_yi={"10:30": 7000.0},
        full_day=True,
        source="tencent_kline",
        cache_dir=cache,
    )
    assert tv.read_local_snapshot(date(2026, 12, 24), cache_dir=cache) is not None
    assert tv.read_local_snapshot(prev, cache_dir=cache) is None

    # A file named for 12-25 whose internal date says 12-24 is rejected too.
    (cache / "2026-12-25.json").write_text(
        json.dumps({"date": "2026-12-24", "total_yi": 12000.0, "cum_yi": {"10:30": 7000.0}}),
        encoding="utf-8",
    )
    assert tv.read_local_snapshot(prev, cache_dir=cache) is None

    monkeypatch.setattr(tv, "_fetch_tencent_kline", lambda d, cache_dir=None: None)
    monkeypatch.setattr(tv, "_fetch_ths_kline", lambda d, cache_dir=None: None)
    monkeypatch.setattr(tv, "_fetch_exchange", lambda d: None)
    monkeypatch.setattr(tv, "_fetch_eastmoney", _boom)
    monkeypatch.setattr(tv.requests, "get", _boom)
    monkeypatch.setattr(tv.requests, "post", _boom)
    assert tv.fetch_prev_turnover(prev, cache_dir=cache) is None

    # Fallback result carrying the wrong date is rejected.
    monkeypatch.setattr(
        tv,
        "_fetch_tencent_kline",
        lambda d, cache_dir=None: {
            "prev_yi": 12000.0,
            "sh_yi": 5000.0,
            "sz_yi": 7000.0,
            "source": "tencent_kline",
            "date": "2026-12-24",
        },
    )
    assert tv.fetch_prev_turnover(prev, cache_dir=cache) is None

    # attach_prev_turnover rejects a mismatched date from fetch_prev_turnover.
    monkeypatch.setattr(
        tv,
        "fetch_prev_turnover",
        lambda d: {"prev_yi": 12000.0, "date": "2026-12-24", "source": "tencent_kline"},
    )
    turnover = {"total_yi": 12500.0, "prev_yi": None, "chg_pct": None}
    tv.attach_prev_turnover(turnover, prev)
    assert turnover["prev_yi"] is None and turnover["chg_pct"] is None


def test_record_snapshot_merge_never_downgrades(tmp_path):
    cache = tmp_path / "turnover"
    day = date(2026, 12, 25)
    tv.record_turnover_snapshot(
        day,
        total_yi=12000.0,
        sh_yi=5000.0,
        sz_yi=7000.0,
        cum_yi={"10:00": 8000.0, "15:00": 12000.0},
        full_day=False,
        source="tencent_kline",
        cache_dir=cache,
    )
    snap = tv.read_local_snapshot(day, cache_dir=cache)
    assert snap is not None
    assert snap["total_yi"] == pytest.approx(12000.0)
    assert snap["cum_yi"] == {"10:00": 8000.0, "15:00": 12000.0}

    # Empty/partial/invalid records never shrink or erase the fuller snapshot.
    tv.record_turnover_snapshot(day, total_yi=None, cum_yi={}, cache_dir=cache)
    tv.record_turnover_snapshot(day, total_yi=float("nan"), sh_yi=-1, cache_dir=cache)
    tv.record_turnover_snapshot(day, total_yi=-5, cum_yi={"10:00": 100.0}, cache_dir=cache)
    snap = tv.read_local_snapshot(day, cache_dir=cache)
    assert snap is not None
    assert snap["total_yi"] == pytest.approx(12000.0)
    assert snap["cum_yi"] == {"10:00": 8000.0, "15:00": 12000.0}
    assert snap["full_day"] is False

    # full_day=True is sticky; larger total/curve point wins.
    tv.record_turnover_snapshot(
        day, total_yi=12500.0, cum_yi={"15:00": 12500.0}, full_day=True,
        source="tencent_kline", cache_dir=cache,
    )
    snap = tv.read_local_snapshot(day, cache_dir=cache)
    assert snap is not None
    assert snap["total_yi"] == pytest.approx(12500.0)
    assert snap["cum_yi"]["15:00"] == pytest.approx(12500.0)
    assert snap["full_day"] is True
    tv.record_turnover_snapshot(day, total_yi=9000.0, full_day=False, source="live", cache_dir=cache)
    snap = tv.read_local_snapshot(day, cache_dir=cache)
    assert snap is not None
    assert snap["total_yi"] == pytest.approx(12500.0)
    assert snap["full_day"] is True


def test_record_today_turnover_curve_point_and_full_day_inference(tmp_path):
    cache = tmp_path / "turnover"
    day = date(2026, 12, 25)
    tv.record_today_turnover(5000.0, 2000.0, 3000.0, session_date=day, hhmm="10:30", cache_dir=cache)
    snap = tv.read_local_snapshot(day, cache_dir=cache)
    assert snap is not None
    assert snap["full_day"] is False
    assert snap["cum_yi"] == {"10:30": 5000.0}
    assert snap["total_yi"] == pytest.approx(5000.0)

    tv.record_today_turnover(12000.0, 5000.0, 7000.0, session_date=day, hhmm="15:00", cache_dir=cache)
    snap = tv.read_local_snapshot(day, cache_dir=cache)
    assert snap is not None
    assert snap["full_day"] is True
    assert snap["cum_yi"] == {"10:30": 5000.0, "15:00": 12000.0}

    # Invalid hhmm must not fabricate a curve point.
    day2 = date(2026, 12, 28)
    tv.record_today_turnover(8000.0, session_date=day2, hhmm="25:99", cache_dir=cache)
    snap2 = tv.read_local_snapshot(day2, cache_dir=cache)
    assert snap2 is not None
    assert snap2["cum_yi"] == {}
    assert snap2["full_day"] is False

    # No hhmm -> daily/close record, full day, no fabricated curve points.
    day3 = date(2026, 12, 29)
    tv.record_today_turnover(9000.0, session_date=day3, cache_dir=cache)
    snap3 = tv.read_local_snapshot(day3, cache_dir=cache)
    assert snap3 is not None
    assert snap3["cum_yi"] == {}
    assert snap3["full_day"] is True

    # Invalid totals are ignored entirely.
    day4 = date(2026, 12, 30)
    tv.record_today_turnover(float("nan"), session_date=day4, cache_dir=cache)
    tv.record_today_turnover(0, session_date=day4, cache_dir=cache)
    tv.record_today_turnover(True, session_date=day4, cache_dir=cache)
    assert tv.read_local_snapshot(day4, cache_dir=cache) is None


def test_cache_dir_env_override_and_disk_failure_never_crash(tmp_path, monkeypatch):
    env_cache = tmp_path / "env_turnover"
    monkeypatch.setenv("AFD_TURNOVER_CACHE_DIR", str(env_cache))
    day = date(2026, 12, 25)
    tv.record_turnover_snapshot(day, total_yi=11000.0, cum_yi={"10:00": 6000.0}, full_day=True, source="live")
    assert (env_cache / "2026-12-25.json").exists()
    assert (env_cache / "latest.json").exists()
    snap = tv.read_local_snapshot(day)
    assert snap is not None and snap["total_yi"] == pytest.approx(11000.0)

    # Cache dir pointing at a regular file: disk IO fails safely, fetch still returns.
    bad_cache = tmp_path / "not_a_dir"
    bad_cache.write_text("x", encoding="utf-8")
    tv.record_turnover_snapshot(day, total_yi=12345.0, cache_dir=bad_cache)
    tv.record_today_turnover(12345.0, session_date=day, hhmm="10:30", cache_dir=bad_cache)
    monkeypatch.setattr(tv, "_fetch_tencent_kline", lambda d, cache_dir=None: None)
    monkeypatch.setattr(tv, "_fetch_ths_kline", lambda d, cache_dir=None: None)
    monkeypatch.setattr(
        tv,
        "_fetch_exchange",
        lambda d: {
            "prev_yi": 13000.0,
            "sh_yi": 6000.0,
            "sz_yi": 7000.0,
            "source": "sse_szse",
            "date": "2026-12-25",
        },
    )
    monkeypatch.setattr(tv, "_fetch_eastmoney", _boom)
    got = tv.fetch_prev_turnover(day, cache_dir=bad_cache)
    assert got is not None and got["source"] == "sse_szse"
