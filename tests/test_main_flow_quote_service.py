from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from deploy.quote_service import app_patched_reference as app
from deploy.quote_service import quote_adapter as qa

TZ = ZoneInfo("Asia/Shanghai")


def dt(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("QUOTE_HTTP_RETRIES", "0")
    monkeypatch.setenv("QUOTE_MAIN_FLOW_INTERVAL", "60")
    monkeypatch.delenv("FORCE_MARKET", raising=False)
    monkeypatch.delenv("FORCE_MARKET_FILE", raising=False)
    monkeypatch.setattr(app, "FORCE_MARKET", "auto")
    monkeypatch.setattr(app, "FORCE_MARKET_FILE", "")
    monkeypatch.setattr(app, "HOLIDAYS", set())
    monkeypatch.setattr(app, "WATCH_FILE", str(tmp_path / "watch.json"))
    qa.set_now_fn(None)
    qa.reset_state()
    app.reset_state()
    yield
    qa.set_now_fn(None)
    qa.reset_state()
    app.reset_state()


def test_parse_tencent_rank_page_validation():
    total, rows = qa.parse_tencent_rank_page({
        "code": 0,
        "data": {"total": 2, "rank_list": [{"code": "sh600000", "zljlr": "100"}, "bad"]},
    })
    assert total == 2
    assert rows == [{"code": "sh600000", "zljlr": "100"}]

    for bad in (
        {"code": 1, "data": {"total": 1, "rank_list": []}},
        {"code": 0, "data": None},
        {"code": 0, "data": {"total": True, "rank_list": []}},
        {"code": 0, "data": {"total": 1, "rank_list": "nope"}},
        {"code": 0, "data": {"total": -1, "rank_list": []}},
    ):
        with pytest.raises(RuntimeError):
            qa.parse_tencent_rank_page(bad)


def test_aggregate_tencent_main_flow_excludes_bj_and_invalid():
    rows = [
        {"code": "sh600000", "zljlr": "-301200"},     # -30.12 yi
        {"code": "sz000001", "zljlr": "-432900"},     # -43.29 yi
        {"code": "sz000002", "zljlr": "--"},          # skipped
        {"code": "sh600001", "zljlr": None},          # skipped
        {"code": "sh600002", "zljlr": float("nan")},  # skipped
        {"code": "bj920001", "zljlr": "8888888"},     # strictly excluded
        {"code": "bj830799", "zljlr": "0"},           # strictly excluded
        {"code": "invalid", "zljlr": "99999"},        # ignored
        # Duplicate SH code later in list overrides earlier value (same as adapters.py)
        {"code": "sh600000", "zljlr": "-301250"},     # -30.125 yi
    ]
    agg = qa.aggregate_tencent_main_flow(rows)
    assert agg == {
        "main_net_yi": -73.42,
        "sh_net_yi": -30.12,
        "sz_net_yi": -43.29,
        "stock_count": 2,
    }


def test_aggregate_tencent_main_flow_never_fakes_zero_and_bounds():
    with pytest.raises(RuntimeError):
        qa.aggregate_tencent_main_flow([
            {"code": "bj920001", "zljlr": "12345"},
            {"code": "sh600000", "zljlr": None},
        ])
    with pytest.raises(RuntimeError):
        qa.aggregate_tencent_main_flow([])
    with pytest.raises(RuntimeError):
        qa.aggregate_tencent_main_flow([{"code": "sh600000", "zljlr": "25000000"}])


def test_fetch_snapshot_overlap_pagination_and_bj_excluded():
    # 250 stocks total: 240 SH/SZ + 10 BJ; page size 200 -> offset 0 then offset 160
    all_rows = []
    for i in range(120):
        all_rows.append({"code": f"sh600{i:03d}", "zljlr": "-100"})
    for i in range(120):
        all_rows.append({"code": f"sz000{i:03d}", "zljlr": "-200"})
    for i in range(10):
        all_rows.append({"code": f"bj920{i:03d}", "zljlr": "999999"})
    assert len(all_rows) == 250

    seen_offsets = []

    def fake_page(offset, count):
        seen_offsets.append((offset, count))
        return {
            "code": 0,
            "data": {
                "total": len(all_rows),
                "rank_list": all_rows[offset : offset + count],
            },
        }

    agg = qa.fetch_tencent_main_flow_snapshot(page_fetcher=fake_page)
    assert seen_offsets == [(0, 200), (160, 200)]
    assert agg == {
        "main_net_yi": -3.6,
        "sh_net_yi": -1.2,
        "sz_net_yi": -2.4,
        "stock_count": 240,
    }


def test_fetch_snapshot_retries_on_total_change():
    all_rows = [{"code": "sh600000", "zljlr": "10000"}, {"code": "sz000001", "zljlr": "20000"}]
    calls = []

    def flaky_page(offset, count):
        calls.append(offset)
        if len(calls) == 1:
            return {"code": 0, "data": {"total": 3, "rank_list": [all_rows[0]]}}
        if len(calls) == 2:
            # total changed mid-pass -> triggers second pass
            return {"code": 0, "data": {"total": 2, "rank_list": [all_rows[1]]}}
        return {"code": 0, "data": {"total": 2, "rank_list": all_rows}}

    agg = qa.fetch_tencent_main_flow_snapshot(page_fetcher=flaky_page)
    assert agg == {"main_net_yi": 3.0, "sh_net_yi": 1.0, "sz_net_yi": 2.0, "stock_count": 2}
    assert len(calls) == 3


def test_closed_market_zero_requests_and_open_transition(monkeypatch):
    calls = []

    def boom():
        calls.append("called")
        raise AssertionError("upstream must not be called while closed")

    # Never fetched yet -> null + stale=true, zero calls
    for ts in (
        "2026-12-28 09:29",  # pre-open
        "2026-12-28 11:31",  # lunch
        "2026-12-28 15:01",  # post-close
        "2026-12-26 10:00",  # weekend
    ):
        snap, ev = qa.refresh_main_flow(now=dt(ts), fetcher=boom)
        assert ev is None
        assert set(snap.keys()) == set(qa.MAIN_FLOW_KEYS)
        assert snap["main_net_yi"] is None
        assert snap["sh_net_yi"] is None
        assert snap["sz_net_yi"] is None
        assert snap["stock_count"] is None
        assert snap["caliber"] == "tencent"
        assert snap["src"] == "tencent.market_snapshot"
        assert snap["ts"] is None
        assert snap["stale"] is True
        assert snap["last_error"] is None
    assert calls == []

    # Holiday gate via FORCE_MARKET=closed during trading hours
    monkeypatch.setattr(app, "FORCE_MARKET", "closed")
    monkeypatch.setattr(qa, "fetch_tencent_main_flow_snapshot", boom)
    snap, opn = app.main_flow_poll_once(now=dt("2026-12-28 14:00"))
    assert opn is False
    assert snap["stale"] is True
    assert calls == []

    # Transition closed -> open triggers fetch immediately even if backoff timer was in future
    with qa._main_flow_lock:
        qa._main_flow_state["prev_open"] = False
        qa._main_flow_state["next_attempt_mono"] = time.monotonic() + 300.0
    monkeypatch.setattr(
        qa,
        "fetch_tencent_main_flow_snapshot",
        lambda: {"main_net_yi": -12.34, "sh_net_yi": -5.12, "sz_net_yi": -7.22, "stock_count": 5200},
    )
    snap, ev = qa.refresh_main_flow(now=dt("2026-12-28 13:00"), market_open=True)
    assert ev is not None and ev["ok"] is True
    assert snap["main_net_yi"] == -12.34
    assert snap["ts"] == "2026-12-28T13:00:00+08:00"
    assert snap["stale"] is False
    assert snap["last_error"] is None

    # Subsequent closed-market poll makes zero requests and preserves snapshot
    snap_closed, ev_closed = qa.refresh_main_flow(now=dt("2026-12-28 15:01"), fetcher=boom)
    assert ev_closed is None
    assert snap_closed["main_net_yi"] == -12.34
    assert snap_closed["ts"] == "2026-12-28T13:00:00+08:00"
    assert snap_closed["stale"] is False


def test_failure_retains_snapshot_marks_stale_sanitizes_and_backs_off():
    good = {"main_net_yi": -73.41, "sh_net_yi": -30.12, "sz_net_yi": -43.29, "stock_count": 5225}
    snap, ev = qa.refresh_main_flow(now=dt("2026-12-28 14:52"), market_open=True, fetcher=lambda: good)
    assert ev["ok"] is True and snap["stale"] is False

    # Normal failure -> keeps good numbers & ts, sets stale=true, sanitizes secret/query/newline
    def fail_normal():
        raise RuntimeError("boom\nhttps://example.com/api?token=secret123&foo=bar")

    snap_f1, ev_f1 = qa.refresh_main_flow(
        now=dt("2026-12-28 14:53"), market_open=True, force=True, fetcher=fail_normal
    )
    assert ev_f1["ok"] is False
    assert ev_f1["failures"] == 1
    assert ev_f1["backoff_s"] == 60.0
    assert snap_f1["main_net_yi"] == -73.41
    assert snap_f1["ts"] == "2026-12-28T14:52:00+08:00"
    assert snap_f1["stale"] is True
    assert "secret123" not in snap_f1["last_error"]
    assert "\n" not in snap_f1["last_error"]

    # Severe 429 failure -> escalates backoff stronger
    def fail_429():
        raise qa._RankHttpError(429, "HTTP 429 rate limited")

    snap_f2, ev_f2 = qa.refresh_main_flow(
        now=dt("2026-12-28 14:54"), market_open=True, force=True, fetcher=fail_429
    )
    assert ev_f2["failures"] == 2
    assert ev_f2["backoff_s"] == 240.0
    assert snap_f2["stale"] is True
    assert snap_f2["main_net_yi"] == -73.41

    # Recovery resets failures & backoff and clears stale/last_error
    snap_ok, ev_ok = qa.refresh_main_flow(
        now=dt("2026-12-28 14:55"), market_open=True, force=True, fetcher=lambda: {
            "main_net_yi": -70.0, "sh_net_yi": -28.0, "sz_net_yi": -42.0, "stock_count": 5225
        }
    )
    assert ev_ok["ok"] is True
    assert snap_ok["stale"] is False
    assert snap_ok["last_error"] is None
    assert snap_ok["main_net_yi"] == -70.0
    with qa._main_flow_lock:
        assert qa._main_flow_state["consecutive_failures"] == 0
        assert qa._main_flow_state["last_backoff_s"] == 0.0


def test_non_blocking_read_and_fetch_mutex(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    fetch_calls = []

    def slow_fetch():
        fetch_calls.append(1)
        started.set()
        release.wait(timeout=5.0)
        return {"main_net_yi": -1.5, "sh_net_yi": -0.5, "sz_net_yi": -1.0, "stock_count": 100}

    t = threading.Thread(
        target=qa.refresh_main_flow,
        kwargs={"now": dt("2026-12-28 14:52"), "market_open": True, "fetcher": slow_fetch},
    )
    t.start()
    assert started.wait(timeout=2.0)

    try:
        # Read must be instant and non-blocking
        t0 = time.monotonic()
        cur = qa.get_main_flow()
        assert time.monotonic() - t0 < 0.2
        assert cur["main_net_yi"] is None
        assert cur["stale"] is True

        # Concurrent refresh must skip instead of overlapping
        _, ev_skip = qa.refresh_main_flow(
            now=dt("2026-12-28 14:52"), market_open=True, force=True, fetcher=slow_fetch
        )
        assert ev_skip is None
        assert len(fetch_calls) == 1

        # Main quote poll_once must NOT block on main_flow fetch
        monkeypatch.setattr(
            app, "fetch_once", lambda now=None: ([{"code": "000001", "name": "上证指数", "price": 3400.0}], "sina", (100e8, 120e8))
        )
        monkeypatch.setattr(qa, "get_breadth", lambda **k: qa.empty_breadth())
        monkeypatch.setattr(qa, "get_turnover", lambda **k: qa.empty_turnover())
        t1 = time.monotonic()
        payload = app.poll_once(now=dt("2026-12-28 14:52"))
        assert time.monotonic() - t1 < 0.5
        assert payload["src"] == "sina"
        assert len(payload["items"]) == 1
        assert "main_flow" in payload
        assert set(payload["main_flow"].keys()) == set(qa.MAIN_FLOW_KEYS)
    finally:
        release.set()
        t.join(timeout=2.0)

    after = qa.get_main_flow()
    assert after["main_net_yi"] == -1.5
    assert after["stale"] is False
