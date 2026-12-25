"""News items render without date/time and are filtered by the edition time window."""
from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

import pytest

from tools.fetch import run_fetch
from tools.lib.calendar_gate import calendar_from_holidays_file, compute_window
from tools.lib.constants import EXIT_OK, EXIT_PARTIAL, TZ_SHANGHAI
from tools.lib.validate_core import validate_data
from tools.render import render_site

ROOT = Path(__file__).resolve().parents[1]
CAL = calendar_from_holidays_file()


def test_compute_window_matches_spec():
    # 2025-06-13 is a Friday; 2025-06-16 is the next Monday (a trading day).
    f, t = compute_window(date(2025, 6, 13), "morning", CAL)
    assert f == "2025-06-12T15:00:00+08:00" and t == "2025-06-13T08:15:00+08:00"
    f, t = compute_window(date(2025, 6, 13), "evening", CAL)
    assert f == "2025-06-13T08:15:00+08:00" and t == "2025-06-13T17:30:00+08:00"
    f, t = compute_window(date(2025, 6, 15), "single", CAL)
    assert f == "2025-06-13T15:00:00+08:00" and t == "2025-06-15T18:00:00+08:00"


def _indices():
    return [
        {"code": c, "name": n, "value": 3000.0, "chg": 10.0, "chg_pct": 0.3, "prev_close": 2990.0,
         "amount_yi": 5000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:00:00+08:00"}
        for c, n in [("000001", "上证指数"), ("000680", "科创综指"), ("399006", "创业板指"), ("000688", "科创50"), ("899050", "北证50")]
    ]


def _news(title, pub, tm, cat=None):
    row = {"title": title, "source": "财联社", "published_at": pub, "time": tm,
           "url": "http://example.com/n", "raw": "市场流动性"}
    if cat:
        row["_force_cat"] = cat
    return row


def _run_news(tmp_path, cfg, edition, rows):
    from types import SimpleNamespace

    fake = SimpleNamespace(
        fetch_indices_akshare=lambda d: _indices(),
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_full=lambda: [
            {"code": f"BK{i:03d}", "name": f"行业{i:02d}", "chg_pct": 1.0, "up_count": 20, "down_count": 10,
             "turnover_yi": 100.0, "leader_name": "龙头", "leader_chg_pct": 5.0, "board_type": "industry"}
            for i in range(25)
        ],
        fetch_breadth_akshare=lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5,
                                       "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000},
        fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4,
                                               "limit_up_count": 50, "limit_broken": 12},
        fetch_fund_flow_akshare=lambda: {"main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": None,
                                         "north_available": False, "north_status": "unavailable",
                                         "south_net_yi": 12.3, "hsgt_turnover_yi": None},
        fetch_news_multi=lambda max_total=300: rows,
        fetch_news_cls=lambda: [],
        fetch_news_em=lambda: [],
        fetch_announcements_multi=lambda d: [],
        fetch_overseas_multi_chain=lambda syms=None: (
            {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "prev_close": 5990.0,
                          "chg": 10.0, "chg_pct": 0.17, "session_date": "2025-06-12",
                          "asof": "2025-06-13T04:00:00+08:00"}], "bond_fx": {}},
            {"nikkei225": 39000.0, "nikkei_chg_pct": 0.5, "kospi": 2700.0, "kospi_chg_pct": 0.3},
        ),
    )
    from unittest.mock import patch

    def _fake_prev(t, prev_td):
        t["prev_yi"] = 9000.0
        t["chg_pct"] = round((t["total_yi"] / 9000.0 - 1.0) * 100.0, 2)
        t["prev_source"] = "mock"

    with patch("tools.fetch.attach_prev_turnover", _fake_prev):
        code, data = _call_fetch(tmp_path, cfg, edition, fake)
    return _check_news(data, code)


def _call_fetch(tmp_path, cfg, edition, fake):
    return run_fetch(
        issue_date=date(2025, 6, 15) if edition == "single" else date(2025, 6, 13),
        edition=edition, cfg=cfg, cal=CAL,
        now=datetime(2025, 6, 13, 12, 0, tzinfo=TZ_SHANGHAI),
        out_path=tmp_path / f"{edition}.json", log_dir=tmp_path / "logs", lock_dir=tmp_path / "locks",
        skip_gate=True, adapters=fake, backoff=(0.0,), sleep_fn=lambda _: None,
        )


def _check_news(data, code):
    assert code in (EXIT_OK, EXIT_PARTIAL), f"unexpected fetch exit {code}"
    assert data is not None
    assert validate_data(data) == []
    all_items = [it for cat in ("policy", "macro", "company", "flash") for it in data["news"][cat]]
    return {it["published_at"] for it in all_items}, all_items


def test_morning_window_filter(tmp_path, cfg):
    pubs, items = _run_news(tmp_path, cfg, "morning", [
        _news("央行昨日傍晚开展逆回购操作补充流动性", "2025-06-12T16:30:00+08:00", "16:30"),
        _news("央行昨日午后十四点非窗口操作公告", "2025-06-12T14:30:00+08:00", "14:30"),
        _news("央行今日早盘七点三十分流动性操作", "2025-06-13T07:30:00+08:00", "07:30"),
        _news("央行今日九点以后超出早刊窗口消息", "2025-06-13T09:00:00+08:00", "09:00"),
        _news("半导体行业昨日晚间公告日期级条目一", "2025-06-12T00:00:00+08:00", "00:00", "company"),
        _news("半导体行业前日旧闻日期级条目不应入", "2025-06-11T00:00:00+08:00", "00:00", "company"),
    ])
    assert "2025-06-12T16:30:00+08:00" in pubs  # 昨日 15:00 后 -> 早报可含
    assert "2025-06-13T07:30:00+08:00" in pubs
    assert "2025-06-12T14:30:00+08:00" not in pubs
    assert "2025-06-13T09:00:00+08:00" not in pubs
    assert "2025-06-12T00:00:00+08:00" in pubs  # 昨日日期级条目属于早报覆盖日期
    assert "2025-06-11T00:00:00+08:00" not in pubs
    day_item = next(it for it in items if it["published_at"] == "2025-06-12T00:00:00+08:00")
    assert day_item["time"] == "00:00"  # 数据 time 字段保留原值，不改写为 MM-DD


def test_evening_and_single_window_filter(tmp_path, cfg):
    pubs, _ = _run_news(tmp_path, cfg, "evening", [
        _news("央行早间八点十四分消息不在晚刊窗", "2025-06-13T08:14:00+08:00", "08:14"),
        _news("央行上午十点整开展中期借贷便利操作", "2025-06-13T10:00:00+08:00", "10:00"),
        _news("央行傍晚十七点半以后消息超出窗口", "2025-06-13T17:31:00+08:00", "17:31"),
        _news("半导体公司今日公告日期级条目晚刊收", "2025-06-13T00:00:00+08:00", "00:00", "company"),
        _news("半导体公司昨日公告日期级条目不重收", "2025-06-12T00:00:00+08:00", "00:00", "company"),
    ])
    assert "2025-06-13T10:00:00+08:00" in pubs
    assert "2025-06-13T08:14:00+08:00" not in pubs
    assert "2025-06-13T17:31:00+08:00" not in pubs
    assert "2025-06-13T00:00:00+08:00" in pubs
    assert "2025-06-12T00:00:00+08:00" not in pubs

    spubs, _ = _run_news(tmp_path, cfg, "single", [
        _news("半导体周五收盘后消息进入周末单刊", "2025-06-13T15:30:00+08:00", "15:30"),
        _news("半导体周六上午消息进入周末单刊内", "2025-06-14T10:00:00+08:00", "10:00"),
        _news("半导体周四消息超出周末单刊时间窗", "2025-06-12T16:00:00+08:00", "16:00"),
        _news("半导体周六日期级公告落入单刊窗口", "2025-06-14T00:00:00+08:00", "00:00", "company"),
    ])
    assert "2025-06-13T15:30:00+08:00" in spubs
    assert "2025-06-14T10:00:00+08:00" in spubs
    assert "2025-06-12T16:00:00+08:00" not in spubs
    assert "2025-06-14T00:00:00+08:00" in spubs


def test_rendered_news_items_have_no_date_or_time(tmp_path, sample_data, cfg):
    data_path = tmp_path / "data.json"
    import json
    data_path.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")
    pub_dir = tmp_path / "public"
    code, _ = render_site(data_path=data_path, public_dir=pub_dir, content_dir=tmp_path / "content", cfg=cfg, set_latest=True, today=date(2025, 6, 13))
    assert code == 0
    html = (pub_dir / "index.html").read_text(encoding="utf-8")
    wire_sec = html.split('id="wire"', 1)[1].split('id="global"', 1)[0]
    items_html = re.findall(r'<li class="wire-item".*?</li>', wire_sec, flags=re.S)
    assert items_html, "expected rendered news items"
    for block in items_html:
        assert "w-time" not in block
        src_m = re.search(r'<p class="wire-src">(.*?)</p>', block, flags=re.S)
        assert src_m
        src_txt = re.sub(r"<[^>]+>", "", src_m.group(1))
        assert "w-src-name" in src_m.group(1)
        assert not re.search(r"\d{1,2}:\d{2}", src_txt)
        assert not re.search(r"\d{2}-\d{2}", src_txt)
