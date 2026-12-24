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
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: {"prev_yi": 13123.5, "source": "sse_szse"})
    tv.attach_prev_turnover(t, date(2026, 12, 23))
    assert t["prev_yi"] == pytest.approx(13123.5)
    assert t["chg_pct"] == pytest.approx(round((11982.7 - 13123.5) / 13123.5 * 100, 1))
    assert t["prev_source"] == "sse_szse"

    t2 = {"total_yi": 11982.7, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
    monkeypatch.setattr(tv, "fetch_prev_turnover", lambda d: None)
    tv.attach_prev_turnover(t2, date(2026, 12, 23))
    assert t2["prev_yi"] is None and t2["chg_pct"] is None


def test_render_shows_yesterday_and_change(sample_data, cfg, tmp_path):
    from tools.render import render_site

    d = sample_data
    t = d["a_share"]["turnover"]
    assert t["total_yi"] and t["prev_yi"] and t["chg_pct"] is not None
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    pub = tmp_path / "public"
    code, _ = render_site(data_path=data_file, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0
    html = (pub / "index.html").read_text(encoding="utf-8")
    assert "昨日" in html and "较昨日" in html and "%" in html
    assert "1.03万亿" in html
