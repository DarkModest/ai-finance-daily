from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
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
    monkeypatch.delenv("FORCE_MARKET", raising=False)
    monkeypatch.delenv("FORCE_MARKET_FILE", raising=False)
    monkeypatch.delenv("QUOTE_HOLIDAY_FILE", raising=False)
    monkeypatch.delenv("HOLIDAY_FILE", raising=False)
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

EMOTION_FIELDS = {
    "up": 2532,
    "flat": 204,
    "down": 2839,
    "limit_up": 45,
    "limit_down": 39,
    "limit_up_ex_st": 41,
    "paused": 10,
    "total": 5575,
}


def _full_day_curve(total_yuan: float = 12000e8, point_1000: float = 500e8) -> dict[str, float]:
    """Generate a realistic 242-point monotonic A-share cumulative curve (09:30..11:30, 13:00..15:00)."""
    keys = []
    for mins in range(9 * 60 + 30, 11 * 60 + 31):
        keys.append(f"{mins // 60:02d}:{mins % 60:02d}")
    for mins in range(13 * 60, 15 * 60 + 1):
        keys.append(f"{mins // 60:02d}:{mins % 60:02d}")
    curve: dict[str, float] = {}
    i_1000 = keys.index("10:00")
    last_i = len(keys) - 1
    for i, k in enumerate(keys):
        if i <= i_1000:
            val = 100e8 + (point_1000 - 100e8) * (i / i_1000)
        else:
            val = point_1000 + (total_yuan - point_1000) * ((i - i_1000) / (last_i - i_1000))
        curve[k] = round(val, 2)
    curve["09:30"] = 100e8
    curve["10:00"] = point_1000
    curve["15:00"] = total_yuan
    return curve


def _seed_yest(cache_dir: Path, day: str = "2026-12-25") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"{day}.json").write_text(
        json.dumps({
            "date": day,
            "cum_yuan": _full_day_curve(12000e8, 500e8),
            "sh_yuan": 6000e8,
            "sz_yuan": 6000e8,
            "total_yuan": 12000e8,
            "full_day": True,
            "source": "seed",
            "updated_at": f"{day}T15:00:00+08:00",
        }),
        encoding="utf-8",
    )


def _tencent_minute_rows(compact_day: str, total_yuan: float, point_1000: float) -> list[str]:
    curve = _full_day_curve(total_yuan, point_1000)
    return [f"{k.replace(':', '')} 3900 100 {v:.2f}" for k, v in curve.items()]


def _forbid_network(monkeypatch):
    calls = []

    def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("unexpected upstream call")

    for name in (
        "_http_get_bytes",
        "_http_get_json",
        "fetch_breadth_cls_emotion",
        "fetch_breadth_cls_pool",
        "fetch_breadth_legulegu",
        "fetch_sina_sh_sz_amount_yuan",
        "fetch_tencent_day_query_minute",
        "fetch_tencent_kline_daily",
        "fetch_fund_flow_tencent",
        "fetch_fund_flow_sina",
    ):
        monkeypatch.setattr(qa, name, boom)
    for name in ("fetch_once", "fetch_sina", "fetch_tencent", "http_get"):
        monkeypatch.setattr(app, name, boom)
    return calls


def test_breadth_emotion_contract(monkeypatch):
    calls = []

    def fake_json(url, headers=None, timeout=None, retries=None):
        calls.append(url)
        assert "x-quote.cls.cn/v2/quote/a/stock/emotion" in url
        return EMOTION_PAYLOAD

    monkeypatch.setattr(qa, "_http_get_json", fake_json)

    res = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:00"))

    assert set(res.keys()) == set(qa.BREADTH_KEYS)
    assert len(res) == 11
    assert res["src"] == "cls"
    assert res["stale"] is False
    assert isinstance(res["ts"], str)
    assert res["ts"].startswith("2026-12-28T10:00:00")
    assert res["up"] == 2532
    assert res["down"] == 2839
    assert res["flat"] == 204
    assert res["limit_up"] == 45
    assert res["limit_up_ex_st"] == 41
    assert res["limit_down"] == 39
    assert res["paused"] == 10
    assert res["total"] == 2532 + 2839 + 204
    assert len(calls) == 1

    parsed = qa.parse_cls_emotion_payload({
        "code": 200,
        "data": {"up_down_dis": {
            "up_num": 10, "rise_num": 100, "fall_num": 200, "flat_num": 5,
        }},
    })
    assert parsed["limit_up_ex_st"] is None
    assert parsed["limit_down"] is None
    assert parsed["paused"] is None
    assert parsed["total"] == 305


def test_breadth_failure_keeps_last_good_and_none_without_last_good(monkeypatch):
    monkeypatch.setattr(
        qa, "fetch_breadth_cls_emotion", lambda *a, **k: dict(EMOTION_FIELDS)
    )
    good = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:00"))
    assert good["stale"] is False

    def boom(*args, **kwargs):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(qa, "fetch_breadth_cls_emotion", boom)
    monkeypatch.setattr(qa, "fetch_breadth_cls_pool", boom)
    monkeypatch.setattr(qa, "fetch_breadth_legulegu", boom)

    stale = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:01"))
    assert set(stale.keys()) == set(qa.BREADTH_KEYS)
    assert stale["stale"] is True
    assert stale["src"] == "cls"
    assert stale["ts"] == good["ts"]
    for key in ("up", "flat", "down", "limit_up", "limit_down", "limit_up_ex_st", "paused", "total"):
        assert stale[key] == good[key]

    qa.reset_state()
    none_snap = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:02"))
    assert set(none_snap.keys()) == set(qa.BREADTH_KEYS)
    assert none_snap["stale"] is True
    assert none_snap["src"] == "none"
    assert isinstance(none_snap["ts"], str)
    for key in ("up", "flat", "down", "limit_up", "limit_down", "limit_up_ex_st", "paused", "total"):
        assert none_snap[key] is None


def test_breadth_fallback_cls_pool_and_legulegu(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("emotion down")

    monkeypatch.setattr(qa, "fetch_breadth_cls_emotion", boom)
    monkeypatch.setattr(
        qa,
        "fetch_breadth_cls_pool",
        lambda *a, **k: {"limit_up": 51, "limit_down": 6, "limit_up_ex_st": 50},
    )
    res = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:00"))
    assert res["src"] == "cls_pool"
    assert res["stale"] is True
    assert res["limit_up"] == 51 and res["limit_down"] == 6 and res["limit_up_ex_st"] == 50
    assert res["up"] is None and res["flat"] is None and res["down"] is None
    assert res["total"] is None

    # merge last-good up/flat/down into cls_pool fallback
    qa.reset_state()
    monkeypatch.setattr(
        qa, "fetch_breadth_cls_emotion", lambda *a, **k: dict(EMOTION_FIELDS)
    )
    qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:00"))
    monkeypatch.setattr(qa, "fetch_breadth_cls_emotion", boom)
    merged = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:01"))
    assert merged["src"] == "cls_pool"
    assert merged["stale"] is True
    assert merged["up"] == 2532 and merged["flat"] == 204 and merged["down"] == 2839
    assert merged["total"] == 5575
    assert merged["limit_up"] == 51

    # legulegu cold fallback
    qa.reset_state()
    monkeypatch.setattr(qa, "fetch_breadth_cls_pool", boom)
    html = """<!DOCTYPE html><html><body>
    <div class="ma-metric-grid">
      <div class="ma-metric-card"><span class="ma-metric-label">上涨</span><strong class="ma-metric-value is-up">712</strong></div>
      <div class="ma-metric-card"><span class="ma-metric-label">下跌</span><strong class="ma-metric-value is-down">4450</strong></div>
      <div class="ma-metric-card"><span class="ma-metric-label">平盘</span><strong class="ma-metric-value is-flat">55</strong></div>
      <div class="ma-metric-card"><span class="ma-metric-label">停牌</span><strong class="ma-metric-value is-flat">8</strong></div>
      <div class="ma-metric-card"><span class="ma-metric-label">涨停</span><strong class="ma-metric-value is-up">29</strong></div>
      <div class="ma-metric-card"><span class="ma-metric-label">跌停</span><strong class="ma-metric-value is-down">94</strong></div>
    </div>
    <script id="marketActivityChartData">{"totalUp":712,"totalDown":4450,"priceStop":55,"pricePaused":8,"limitUp":29,"limitDown":94}</script>
    <script type="application/ld+json">{"dateModified":"2026-12-28"}</script>
    </body></html>"""
    monkeypatch.setattr(
        qa,
        "fetch_breadth_legulegu",
        lambda *a, **k: qa.parse_legulegu_market_activity_html(html),
    )
    legu = qa.get_breadth(force_refresh=True, now=dt("2026-12-28 10:02"))
    assert legu["src"] == "legulegu"
    assert legu["stale"] is False
    assert legu["up"] == 712 and legu["down"] == 4450 and legu["flat"] == 55
    assert legu["limit_up"] == 29 and legu["limit_down"] == 94 and legu["paused"] == 8
    assert legu["limit_up_ex_st"] is None
    assert legu["total"] == 712 + 4450 + 55


def test_closed_market_zero_upstream_and_last_good_retained(tmp_path, monkeypatch):
    hol = tmp_path / "holidays.json"
    hol.write_text(json.dumps(["2026-01-01"]), encoding="utf-8")
    monkeypatch.setenv("QUOTE_HOLIDAY_FILE", str(hol))
    monkeypatch.setattr(app, "HOLIDAYS", {"2026-01-01"})
    qa.reset_state()

    cache = tmp_path / "cache"
    _seed_yest(cache, "2026-12-25")

    monkeypatch.setattr(
        qa, "fetch_breadth_cls_emotion", lambda *a, **k: dict(EMOTION_FIELDS)
    )
    items = [{
        "code": "000001", "name": "上证指数", "price": 3900.0,
        "chg": 10.0, "pct": 0.26, "prev": 3890.0, "time": "10:00:00",
    }]
    monkeypatch.setattr(
        app, "fetch_once", lambda now=None: (items, "sina", (300e8, 300e8))
    )

    open_payload = app.poll_once(now=dt("2026-12-28 10:00"))
    assert open_payload["market_open"] is True
    good_ts = open_payload["ts"]
    good_items = open_payload["items"]
    good_breadth = dict(open_payload["breadth"])
    good_turnover = dict(open_payload["turnover"])
    assert good_breadth["src"] == "cls"
    assert good_turnover["today_yi"] == 600.0

    calls = _forbid_network(monkeypatch)
    closed_times = [
        dt("2026-12-26 10:00"),  # Saturday
        dt("2026-12-28 11:45"),  # lunch
        dt("2026-12-28 09:00"),  # pre-open
        dt("2026-12-28 15:30"),  # post-close
        dt("2026-01-01 10:00"),  # holiday
    ]
    for t in closed_times:
        assert qa.get_breadth(now=t) == good_breadth
        assert qa.get_turnover(now=t) == good_turnover
        p = app.poll_once(now=t)
        assert p["market_open"] is False
        assert p["ts"] == good_ts
        assert p["items"] == good_items
        assert p["breadth"] == good_breadth
        assert p["turnover"] == good_turnover
    assert calls == []

    # fresh closed state still makes zero upstream calls
    qa.reset_state()
    app.reset_state()
    fresh_b = qa.get_breadth(now=dt("2026-12-26 10:00"))
    assert fresh_b["stale"] is True and fresh_b["src"] == "none"
    assert all(fresh_b[k] is None for k in ("up", "flat", "down", "limit_up", "limit_down", "limit_up_ex_st", "paused", "total"))
    fresh_t = qa.get_turnover(now=dt("2026-12-26 10:00"))
    assert fresh_t["today_yi"] is None
    assert fresh_t["yest_full_yi"] == 12000.0
    assert fresh_t["prev_date"] == "2026-12-25"
    fresh_p = app.poll_once(now=dt("2026-12-26 10:00"))
    assert fresh_p["market_open"] is False
    assert calls == []


def test_turnover_steady_state_uses_local_yesterday(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    _seed_yest(cache, "2026-12-25")

    fallback_calls = []

    def forbidden(*args, **kwargs):
        fallback_calls.append(args)
        raise AssertionError("external fallback must not be called")

    monkeypatch.setattr(qa, "fetch_tencent_day_query_minute", forbidden)
    monkeypatch.setattr(qa, "fetch_tencent_kline_daily", forbidden)
    monkeypatch.setattr(
        qa, "fetch_sina_sh_sz_amount_yuan", lambda *a, **k: (300e8, 300e8)
    )

    res = qa.get_turnover(now=dt("2026-12-28 10:00"))
    assert fallback_calls == []
    assert res["today_yi"] == 600.0
    assert res["yest_same_yi"] == 500.0
    assert res["yest_full_yi"] == 12000.0
    assert res["prev_yi"] == 12000.0
    assert res["prev_date"] == "2026-12-25"
    assert res["chg_pct"] == 20.0
    assert res["asof"] == "10:00"

    today_snap = json.loads((cache / "2026-12-28.json").read_text(encoding="utf-8"))
    assert today_snap["date"] == "2026-12-28"
    assert today_snap["cum_yuan"]["10:00"] == 600e8
    assert today_snap["total_yuan"] == 600e8
    assert today_snap["full_day"] is False

    res2 = qa.get_turnover(
        now=dt("2026-12-28 10:01"), today_amount_yuan=(310e8, 310e8)
    )
    assert res2["today_yi"] == 620.0
    assert res2["asof"] == "10:01"
    assert res2["yest_same_yi"] == 554.5
    assert res2["chg_pct"] == round((620.0 / 554.5 - 1.0) * 100.0, 2)
    snap2 = json.loads((cache / "2026-12-28.json").read_text(encoding="utf-8"))
    assert snap2["cum_yuan"]["10:01"] == 620e8
    assert fallback_calls == []


def test_turnover_cold_start_minute_fallback_and_cache(tmp_path, monkeypatch):
    calls = []

    def fake_json(url, headers=None, timeout=None, retries=None):
        calls.append(url)
        if "day/query" in url:
            if "code=sh000001" in url:
                return {"code": 0, "data": {"sh000001": {"data": [{
                    "date": "20261225",
                    "data": _tencent_minute_rows("20261225", 5000e8, 300e8),
                }]}}}
            if "code=sz399001" in url:
                return {"code": 0, "data": {"sz399001": {"data": [{
                    "date": "20261225",
                    "data": _tencent_minute_rows("20261225", 7000e8, 200e8),
                }]}}}
        raise AssertionError("unexpected url " + url)

    monkeypatch.setattr(qa, "_http_get_json", fake_json)
    monkeypatch.setattr(
        qa, "fetch_sina_sh_sz_amount_yuan", lambda *a, **k: (300e8, 300e8)
    )

    res = qa.get_turnover(now=dt("2026-12-28 10:00"))
    assert res["today_yi"] == 600.0
    assert res["yest_same_yi"] == 500.0
    assert res["yest_full_yi"] == 12000.0
    assert res["chg_pct"] == 20.0
    assert res["prev_date"] == "2026-12-25"

    day_calls = [u for u in calls if "day/query" in u]
    assert len(day_calls) == 2
    cache = tmp_path / "cache"
    yest = json.loads((cache / "2026-12-25.json").read_text(encoding="utf-8"))
    assert yest["source"] == "tencent_minute"
    assert yest["full_day"] is True
    assert yest["total_yuan"] == 12000e8
    assert yest["cum_yuan"]["10:00"] == 500e8
    assert yest["cum_yuan"]["15:00"] == 12000e8
    attempts = json.loads((cache / "fallback_attempts.json").read_text(encoding="utf-8"))
    assert attempts["2026-12-25"]["attempted_for"] == "2026-12-28"

    qa.get_turnover(now=dt("2026-12-28 10:01"), today_amount_yuan=(310e8, 310e8))
    assert len([u for u in calls if "day/query" in u]) == 2

    qa.reset_state()
    res3 = qa.get_turnover(
        now=dt("2026-12-28 10:02"), today_amount_yuan=(320e8, 320e8)
    )
    assert len([u for u in calls if "day/query" in u]) == 2
    assert res3["asof"] == "10:02"
    assert res3["yest_same_yi"] == 609.0
    snap = json.loads((cache / "2026-12-28.json").read_text(encoding="utf-8"))
    assert snap["cum_yuan"]["10:01"] == 620e8
    assert snap["cum_yuan"]["10:02"] == 640e8


def test_turnover_cold_start_kline_fallback(tmp_path, monkeypatch):
    calls = []

    def fake_json(url, headers=None, timeout=None, retries=None):
        calls.append(url)
        if "day/query" in url:
            code = "sh000001" if "sh000001" in url else "sz399001"
            return {"code": 0, "data": {code: {"data": [{
                "date": "20261224",
                "data": ["0930 1 1 1000000000"],
            }]}}}
        if "newfqkline" in url:
            if "sh000001" in url:
                row = ["2026-12-25", "3900", "3910", "3920", "3890", "100", "0", "0", "50000000"]
                return {"code": 0, "data": {"sh000001": {"day": [row]}}}
            row = ["2026-12-25", "13000", "13100", "13200", "12900", "100", "0", "0", "70000000"]
            return {"code": 0, "data": {"sz399001": {"day": [row]}}}
        raise AssertionError("unexpected url " + url)

    monkeypatch.setattr(qa, "_http_get_json", fake_json)
    monkeypatch.setattr(
        qa, "fetch_sina_sh_sz_amount_yuan", lambda *a, **k: (300e8, 300e8)
    )

    res = qa.get_turnover(now=dt("2026-12-28 10:00"))
    assert res["today_yi"] == 600.0
    assert res["yest_full_yi"] == 12000.0
    assert res["prev_yi"] == 12000.0
    assert res["yest_same_yi"] is None
    assert res["chg_pct"] is None
    assert res["prev_date"] == "2026-12-25"
    assert res["asof"] is None

    cache = tmp_path / "cache"
    yest = json.loads((cache / "2026-12-25.json").read_text(encoding="utf-8"))
    assert yest["source"] == "tencent_kline"
    assert yest["full_day"] is True
    assert yest["total_yuan"] == 12000e8
    assert yest["cum_yuan"] == {}
    assert len([u for u in calls if "day/query" in u]) >= 1
    assert len([u for u in calls if "newfqkline" in u]) == 2
    calls_after_first = len(calls)

    # Within cooldown window: no repeat upstream request
    res2 = qa.get_turnover(
        now=dt("2026-12-28 10:01"), today_amount_yuan=(300e8, 300e8)
    )
    assert len(calls) == calls_after_first
    assert res2["yest_full_yi"] == 12000.0
    assert res2["yest_same_yi"] is None
    assert res2["chg_pct"] is None

    # After 15-minute cooldown expires: retry is allowed
    qa.get_turnover(
        now=dt("2026-12-28 10:16"), today_amount_yuan=(320e8, 320e8)
    )
    assert len(calls) > calls_after_first


def test_turnover_afternoon_only_cache_triggers_fallback_and_repairs(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    # Reproduce 2026-12-29 incident: 2026-12-28.json only has 68 afternoon points
    pm_curve = {
        f"{m // 60:02d}:{m % 60:02d}": 9100e8 + (m - (13 * 60 + 51)) * 30e8
        for m in range(13 * 60 + 51, 15 * 60 + 1)
    }
    pm_curve["15:00"] = 11346.1e8
    (cache / "2026-12-28.json").write_text(
        json.dumps({
            "date": "2026-12-28",
            "cum_yuan": pm_curve,
            "sh_yuan": 5205.3e8,
            "sz_yuan": 6140.8e8,
            "total_yuan": 11346.1e8,
            "full_day": True,
            "source": "sina",
            "updated_at": "2026-12-28T15:01:59+08:00",
        }),
        encoding="utf-8",
    )
    calls = []

    def fake_json(url, headers=None, timeout=None, retries=None):
        calls.append(url)
        if "day/query" in url and "code=sh000001" in url:
            return {"code": 0, "data": {"sh000001": {"data": [{
                "date": "20261228",
                "data": _tencent_minute_rows("20261228", 5205.3e8, 2000e8),
            }]}}}
        if "day/query" in url and "code=sz399001" in url:
            return {"code": 0, "data": {"sz399001": {"data": [{
                "date": "20261228",
                "data": _tencent_minute_rows("20261228", 6140.8e8, 2500e8),
            }]}}}
        raise AssertionError("unexpected url " + url)

    monkeypatch.setattr(qa, "_http_get_json", fake_json)
    res = qa.get_turnover(now=dt("2026-12-29 10:00"), today_amount_yuan=(1800e8, 2250e8))
    assert len(calls) == 2
    assert res["today_yi"] == 4050.0
    assert res["yest_same_yi"] == 4500.0
    assert res["yest_full_yi"] == 11346.1
    assert res["chg_pct"] == -10.0
    assert res["asof"] == "10:00"
    assert res["prev_date"] == "2026-12-28"

    repaired = json.loads((cache / "2026-12-28.json").read_text(encoding="utf-8"))
    assert len(repaired["cum_yuan"]) == 242
    assert repaired["source"] == "tencent_minute"
    assert repaired["full_day"] is True

    # Next 60s poll reads repaired local cache only (0 upstream calls)
    res2 = qa.get_turnover(now=dt("2026-12-29 10:01"), today_amount_yuan=(1850e8, 2250e8))
    assert len(calls) == 2
    assert res2["yest_same_yi"] is not None


def test_turnover_mismatched_date_and_internal_gap_trigger_fallback(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    # Wrong date inside 2026-12-28.json
    (cache / "2026-12-28.json").write_text(
        json.dumps({
            "date": "2026-12-25",
            "cum_yuan": _full_day_curve(12000e8, 500e8),
            "total_yuan": 12000e8,
            "full_day": True,
            "source": "seed",
        }),
        encoding="utf-8",
    )
    assert qa._snapshot_complete(qa.load_yest_snapshot("2026-12-28"), "2026-12-28") is False

    # Internal 30-min gap inside otherwise 200+ point curve
    gapped = _full_day_curve(12000e8, 500e8)
    for m in range(10 * 60 + 1, 10 * 60 + 30):
        gapped.pop(f"{m // 60:02d}:{m % 60:02d}", None)
    assert qa._snapshot_complete({
        "date": "2026-12-28",
        "cum_yuan": gapped,
        "total_yuan": 12000e8,
        "full_day": True,
    }, "2026-12-28") is False

    calls = []

    def fake_json(url, headers=None, timeout=None, retries=None):
        calls.append(url)
        if "day/query" in url and "code=sh000001" in url:
            return {"code": 0, "data": {"sh000001": {"data": [{
                "date": "20261228",
                "data": _tencent_minute_rows("20261228", 5000e8, 2000e8),
            }]}}}
        if "day/query" in url and "code=sz399001" in url:
            return {"code": 0, "data": {"sz399001": {"data": [{
                "date": "20261228",
                "data": _tencent_minute_rows("20261228", 7000e8, 3000e8),
            }]}}}
        raise AssertionError("unexpected url " + url)

    monkeypatch.setattr(qa, "_http_get_json", fake_json)
    res = qa.get_turnover(now=dt("2026-12-29 10:00"), today_amount_yuan=(2500e8, 2500e8))
    assert len(calls) == 2
    assert res["yest_same_yi"] == 5000.0
    assert res["chg_pct"] == 0.0


def test_turnover_fallback_failure_keeps_partial_and_no_full_day_chg(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    pm_curve = {
        f"{m // 60:02d}:{m % 60:02d}": 9100e8 + (m - (13 * 60 + 51)) * 30e8
        for m in range(13 * 60 + 51, 15 * 60 + 1)
    }
    pm_curve["15:00"] = 11346.1e8
    (cache / "2026-12-28.json").write_text(
        json.dumps({
            "date": "2026-12-28",
            "cum_yuan": pm_curve,
            "total_yuan": 11346.1e8,
            "full_day": True,
            "source": "sina",
        }),
        encoding="utf-8",
    )

    def boom(*args, **kwargs):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr(qa, "_http_get_json", boom)
    res = qa.get_turnover(now=dt("2026-12-29 10:15"), today_amount_yuan=(1700e8, 1813.9e8))
    assert res["today_yi"] == 3513.9
    assert res["yest_same_yi"] is None
    assert res["chg_pct"] is None
    assert res["yest_full_yi"] == 11346.1
    assert res["asof"] is None
    # Existing afternoon points must remain intact
    saved = json.loads((cache / "2026-12-28.json").read_text(encoding="utf-8"))
    assert len(saved["cum_yuan"]) == len(pm_curve)


def test_watch_fund_flow_tencent_and_sina_fallback(monkeypatch):
    def payload(five_date="2026-12-25"):
        return {
            "code": 0,
            "data": {
                "historyFundFlow": {
                    "oneDayKlineList": [
                        {"date": "2026-12-24", "price": "100", "mainNetIn": "1000000"},
                        {"date": "2026-12-25", "price": "101", "mainNetIn": "12345678"},
                    ]
                },
                "fiveDayFundFlow": {
                    "DayMainNetInList": [
                        {"date": "2026-12-24", "mainNetIn": "1000000"},
                        {"date": five_date, "mainNetIn": "12345678"},
                    ]
                },
                "todayFundFlow": {
                    "stockCode": "sh600519",
                    "mainNetIn": "12345678",
                    "superFlow": "5000000",
                    "bigFlow": "3000000",
                    "normalFlow": "2000000",
                    "smallFlow": "-1000000",
                },
            },
        }

    seen = []

    def fake_json(url, headers=None, timeout=None, retries=None):
        seen.append(url)
        if "hsfundtab" in url:
            return payload()
        raise AssertionError(url)

    monkeypatch.setattr(qa, "_http_get_json", fake_json)
    res = qa.fetch_watch_fund_flow("600519")
    assert res == {
        "code": "600519",
        "date": "2026-12-25",
        "main_net": 12345678.0,
        "super_net": 5000000.0,
        "big_net": 3000000.0,
        "mid_net": 2000000.0,
        "small_net": -1000000.0,
        "source": "tencent",
    }
    assert len(seen) == 1 and "code=sh600519" in seen[0]

    monkeypatch.setattr(qa, "_http_get_json", lambda *a, **k: payload("2026-12-24"))
    mism = qa.fetch_watch_fund_flow("600519")
    assert mism["source"] == "tencent"
    assert mism["main_net"] == 12345678.0
    assert mism["super_net"] is None
    assert mism["big_net"] is None
    assert mism["mid_net"] is None
    assert mism["small_net"] is None

    sina_rows = json.dumps([
        {
            "opendate": "2026-12-25",
            "netamount": "12345678",
            "r0_net": "2345678",
            "turnover": "9999999",
        }
    ])

    def fake_bytes(url, headers=None, timeout=None, retries=None):
        if "MoneyFlow.ssl_qsfx_zjlrqs" in url:
            assert "daima=sh600519" in url
            return sina_rows.encode("utf-8")
        raise AssertionError(url)

    def tencent_down(*args, **kwargs):
        raise RuntimeError("tencent down")

    monkeypatch.setattr(qa, "_http_get_json", tencent_down)
    monkeypatch.setattr(qa, "_http_get_bytes", fake_bytes)
    fb = qa.fetch_watch_fund_flow("600519")
    assert fb["source"] == "sina"
    assert fb["net_amount"] == 12345678.0
    assert fb["r0_net"] == 2345678.0
    assert fb["turnover"] == 9999999.0
    assert fb["super_net"] is None
    assert fb["big_net"] is None
    assert fb["mid_net"] is None
    assert fb["small_net"] is None

    bj_urls = []

    def fake_bytes_bj(url, headers=None, timeout=None, retries=None):
        bj_urls.append(url)
        return sina_rows.encode("utf-8")

    monkeypatch.setattr(qa, "_http_get_bytes", fake_bytes_bj)
    bj = qa.fetch_watch_fund_flow("920002")
    assert bj["source"] == "sina"
    assert len(bj_urls) == 1 and "daima=bj920002" in bj_urls[0]
