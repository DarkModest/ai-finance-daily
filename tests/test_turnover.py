from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from tools.sources import turnover as tv


def test_eastmoney_amount_for_date_parses_f57_in_yi(monkeypatch):
    payload = {
        "data": {
            "klines": [
                "2026-12-22,3900,3910,1000.0",
                "2026-12-23,3905,3915,591972000000.0",
                "2026-12-24,3910,3920,541126000000.0",
            ]
        }
    }
    monkeypatch.setattr(tv, "_em_text", lambda params: json.dumps(payload))
    assert tv._em_amount_for_date("1.000001", "2026-12-23") == pytest.approx(5919.7)
    assert tv._em_amount_for_date("1.000001", "2026-12-25") is None


def test_exchange_fallback_uses_official_sse_szse(monkeypatch):
    def sse_df():
        return pd.DataFrame(
            [
                {"单日情况": "挂牌数", "股票": 2359.0},
                {"单日情况": "成交金额", "股票": 5919.72},
            ]
        )

    def szse_df():
        return pd.DataFrame(
            [
                {"证券类别": "股票", "成交金额": 720382500000.0},
                {"证券类别": "基金", "成交金额": 135844900000.0},
            ]
        )

    import akshare as ak

    monkeypatch.setattr(ak, "stock_deal_daily_sse", lambda date=None: sse_df())
    monkeypatch.setattr(ak, "stock_summary_szse", lambda date=None: szse_df())
    got = tv._fetch_exchange(date(2026, 12, 23))
    assert got is not None
    assert got["source"] == "sse_szse"
    assert got["sh_yi"] == pytest.approx(5919.7)
    assert got["sz_yi"] == pytest.approx(7203.8)
    assert got["prev_yi"] == pytest.approx(13123.5)


def test_attach_prev_turnover_computes_chg_and_never_fakes(monkeypatch):
    t = {"total_yi": 11982.7, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 13123.5, "date": "2026-12-23", "source": "sse_szse"})
    tv.attach_prev_turnover(t, date(2026, 12, 23))
    assert t["prev_yi"] == pytest.approx(13123.5)
    assert t["yest_full_yi"] == pytest.approx(13123.5)
    assert t["chg_pct"] == pytest.approx(round((11982.7 - 13123.5) / 13123.5 * 100, 1))
    assert t["prev_source"] == "sse_szse"
    assert t.get("yest_same_yi") is None

    t2 = {"total_yi": 11982.7, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: None)
    tv.attach_prev_turnover(t2, date(2026, 12, 23))
    assert t2["prev_yi"] is None and t2["chg_pct"] is None


def test_render_shows_yesterday_and_change(sample_data, cfg, tmp_path):
    from tools.render import render_site

    d = sample_data
    t = d["a_share"]["turnover"]
    assert t["total_yi"] and t["prev_yi"] and t["chg_pct"] is not None
    # 新卡副行以 yest_same_yi 为对比基准；缺少时回退口径仍由模板兜底
    t["yest_same_yi"] = t["prev_yi"]
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub = tmp_path / "public"
    code, _ = render_site(data_path=data_file, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0
    html = (pub / "index.html").read_text(encoding="utf-8")
    assert "昨日" in html and "较昨日" in html and "%" in html
    stat_html = html.split("stat stat-turnover", 1)[1].split('stat-k meta">资金', 1)[0]
    assert "万亿" not in stat_html and "沪深两市合计" not in stat_html
    assert "今日累计" in stat_html
    assert '<span data-quote-turnover-today>11200.0</span>' in stat_html
    assert "昨日同期" in stat_html
    assert '<span data-quote-turnover-yest-same>10341.6 亿</span>' in stat_html
    assert "较昨日同期" in stat_html
    assert '<span class="turnover-chg up">较昨日同期 <span data-quote-turnover-chg>+8.30%</span></span>' in stat_html
    assert "昨日全天" in stat_html
    assert '<span data-quote-turnover-yest-full>10341.6 亿</span>' in stat_html

    # 昨日同期/涨跌幅/昨日全天缺失时只显示可用部分，不残留多余分隔符或假百分比
    for same, total, prev, chg, prev_date, expect_same in (
        (None, 12265.0, 12002.5, 2.2, "2026-12-24", False),
        (None, 9850.0, 10000.0, -1.5, "2026-12-24", False),
        (None, 11200.0, 10000.0, None, None, False),
        (10000.0, 11200.0, 10000.0, None, None, True),
        (10000.0, 10250.0, None, 2.5, None, True),
    ):
        d2 = json.loads(json.dumps(sample_data, ensure_ascii=False))
        t2 = d2["a_share"]["turnover"]
        t2["yest_same_yi"], t2["total_yi"], t2["prev_yi"], t2["chg_pct"] = same, total, prev, chg
        d2["overview"]["turnover_total_yi"] = total
        d2["overview"]["turnover_chg_pct"] = chg
        if prev_date is not None:
            t2["prev_date"] = prev_date
        else:
            t2.pop("prev_date", None)
        d2["a_share"]["capital"]["south_net_yi"] = 6.6
        tag = f"{same}_{chg}_{prev}"
        data_file2 = tmp_path / f"data_{tag}.json"
        data_file2.write_text(json.dumps(d2, ensure_ascii=False), encoding="utf-8")
        code2, _ = render_site(data_path=data_file2, public_dir=tmp_path / f"pub_{tag}", content_dir=tmp_path / "content", cfg=cfg)
        assert code2 == 0
        html2 = (tmp_path / f"pub_{tag}" / "index.html").read_text(encoding="utf-8")
        stat = html2.split("stat stat-turnover", 1)[1].split('stat-k meta">资金', 1)[0]
        fund_html = html2.split('stat-k meta">资金', 1)[1].split("</aside>", 1)[0]
        assert "南向净买入" not in fund_html
        assert ('<span class="turnover-same">' in stat) is expect_same
        assert ('<span class="turnover-sep">' in stat) is expect_same
        if same is None and chg is not None:
            assert '<span class="turnover-empty" hidden>—</span>' in stat
            cls = "up" if chg > 0 else ("down" if chg < 0 else "flat")
            assert f'<span class="turnover-prev-chg {cls}"' in stat
            assert f'<span data-quote-turnover-prev-chg>{chg:+.1f}%</span>' in stat
            assert "较前日" in stat
            assert f'title="对比前交易日 {prev_date}"' in stat
        elif same is None:
            assert '<span class="turnover-empty">—</span>' in stat
            assert "%" not in stat
        elif chg is None:
            assert '<span class="turnover-chg flat">较昨日同期 <span data-quote-turnover-chg>—</span></span>' in stat
            assert "%" not in stat
        else:
            assert '<span class="turnover-chg up">较昨日同期 <span data-quote-turnover-chg>+2.50%</span></span>' in stat
        if prev is None:
            assert '<span data-quote-turnover-yest-full>—</span>' in stat
        else:
            assert f'<span data-quote-turnover-yest-full>{prev:.1f} 亿</span>' in stat


def test_turnover_push2_breaker_skips_http_and_curl(monkeypatch):
    from tools.lib.fetch_policy import is_push2_blocked, mark_push2_blocked, reset_push2_breaker

    reset_push2_breaker()
    called = {"get": 0, "curl": 0}

    class _Resp429:
        status_code = 429
        text = "too many requests"

    def fake_get(*a, **k):
        called["get"] += 1
        return _Resp429()

    def fake_run(*a, **k):
        called["curl"] += 1
        raise AssertionError("curl fallback must be skipped on 429 or blocked breaker")

    monkeypatch.setattr(tv.requests, "get", fake_get)
    monkeypatch.setattr(tv.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(tv.subprocess, "run", fake_run)

    # First 429 marks push2his blocked, skips curl, and avoids querying sz secid.
    assert tv._fetch_eastmoney(date(2026, 12, 24)) is None
    assert is_push2_blocked("push2his") is True
    assert called == {"get": 1, "curl": 0}

    # Subsequent call while blocked skips requests.get and curl completely.
    assert tv._fetch_eastmoney(date(2026, 12, 24)) is None
    assert called == {"get": 1, "curl": 0}

    # Pre-blocked push2his breaker skips on first call.
    reset_push2_breaker()
    mark_push2_blocked("earlier push2his failure", host="push2his")
    assert tv._em_text({"secid": "1.000001"}) is None
    assert called == {"get": 1, "curl": 0}

    # Blocking only the push2 quote host must NOT skip push2his turnover text.
    reset_push2_breaker()
    mark_push2_blocked("only push2 blocked", host="push2")
    assert is_push2_blocked("push2") is True
    assert is_push2_blocked("push2his") is False

    class _Resp200:
        status_code = 200
        text = '{"data":{"klines":["2026-12-24,3900,3910,541126000000.0"]}}'

    def fake_get_ok(*a, **k):
        called["get"] += 1
        return _Resp200()

    monkeypatch.setattr(tv.requests, "get", fake_get_ok)
    assert tv._em_text({"secid": "1.000001"}) == _Resp200.text
    assert called == {"get": 2, "curl": 0}
