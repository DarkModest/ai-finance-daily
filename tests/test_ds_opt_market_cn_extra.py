"""Offline tests for market_cn_extra P1/P2 backups and CNINFO POST form protocol."""
from __future__ import annotations

import io
import json
from email.message import Message
from urllib.parse import parse_qs

import pandas as pd

from tools.sources import market_cn_extra as mce


def test_cninfo_post_form_headers_origin_referer_and_payload(monkeypatch):
    captured = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        captured["method"] = req.get_method()
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["form"] = parse_qs(req.data.decode("utf-8"))
        body = json.dumps(
            {
                "announcements": [
                    {
                        "secCode": "600519",
                        "secName": "贵州茅台",
                        "announcementTitle": "年度业绩公告",
                        "announcementTime": 1798137600000,
                        "adjunctUrl": "finalpage/2026-12-25/123.pdf",
                    }
                ]
            }
        ).encode("utf-8")
        return _Resp(body)

    monkeypatch.setattr(mce.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setitem(mce._CNINFO_ORGID_CACHE, "600519", "gssh0600519")

    rows = mce._fetch_cninfo_direct("600519", "20261222", "20261225")
    assert captured["method"] == "POST"
    assert captured["url"] == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    assert captured["headers"]["referer"] == "https://www.cninfo.com.cn/new/disclosure"
    assert captured["headers"]["origin"] == "https://www.cninfo.com.cn"
    assert "application/x-www-form-urlencoded" in captured["headers"]["content-type"]
    assert captured["form"]["stock"] == ["600519,gssh0600519"]
    assert captured["form"]["seDate"] == ["2026-12-22~2026-12-25"]
    assert rows and rows[0]["公告标题"] == "年度业绩公告"
    assert rows[0]["公告链接"] == "https://static.cninfo.com.cn/finalpage/2026-12-25/123.pdf"


def test_fetch_announcements_cninfo_direct_primary_and_akshare_fallback(monkeypatch):
    monkeypatch.setattr("akshare.stock_notice_report", lambda *a, **k: pd.DataFrame())
    seen = []

    def direct_ok(sym, s, e):
        seen.append(sym)
        return [{"代码": sym, "简称": "测试", "公告标题": f"{sym}公告", "公告时间": "2026-12-24", "公告链接": "https://static.cninfo.com.cn/a.pdf"}]

    monkeypatch.setattr(mce, "_fetch_cninfo_direct", direct_ok)
    monkeypatch.setattr("akshare.stock_zh_a_disclosure_report_cninfo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("akshare must not be called when direct succeeds")))
    items, prov = mce.fetch_announcements("2026-12-24", cninfo_symbols=["600519"])
    assert prov["cninfo"]["status"] == "ok" and prov["cninfo"]["count"] == 1
    assert seen == ["600519"]
    cn_items = [i for i in items if i["source"] == "巨潮资讯"]
    assert cn_items and set(cn_items[0].keys()) == {"title", "source", "published_at", "time", "url", "code", "name", "raw"}

    monkeypatch.setattr(mce, "_fetch_cninfo_direct", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cninfo 403")))
    monkeypatch.setattr(
        "akshare.stock_zh_a_disclosure_report_cninfo",
        lambda *a, **k: pd.DataFrame([{"代码": "600519", "简称": "茅台", "公告标题": "兜底公告", "公告时间": "2026-12-24", "公告链接": "https://x/a.pdf"}]),
    )
    items2, prov2 = mce.fetch_announcements("2026-12-24", cninfo_symbols=["600519"])
    assert prov2["cninfo"]["status"] == "ok"
    assert any(i["title"] == "兜底公告" for i in items2)


def test_industry_tencent_non_em_backup_before_sw(monkeypatch):
    monkeypatch.setattr("akshare.stock_board_industry_name_ths", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ths down")))
    monkeypatch.setattr("akshare.stock_board_industry_summary_ths", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ths down")))
    monkeypatch.setattr(
        "akshare.stock_board_industry_name_em",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Remote end closed connection without response")),
    )
    sw_calls = []
    monkeypatch.setattr("akshare.index_spot_sw", lambda *a, **k: sw_calls.append(1))
    monkeypatch.setattr(
        mce,
        "_tencent_board_rank",
        lambda kind: [
            {"code": "pt1", "name": f"{kind}-银行", "chg_pct": 1.2, "up_count": 30, "down_count": 5,
             "turnover_yi": 200.0, "leader_name": "龙头", "leader_chg_pct": 3.0,
             "board_type": "concept" if kind == "concept" else "industry"}
        ],
    )
    monkeypatch.setattr("akshare.stock_board_concept_name_em", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_board_concept_name_ths", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_fund_flow_concept_ths", lambda *a, **k: pd.DataFrame())

    boards, prov = mce.fetch_industry_boards_full()
    assert sw_calls == []  # Tencent filled industry before SW fallback
    assert prov["industry_tencent"]["status"] == "fallback"
    assert prov["concept_tencent"]["status"] == "fallback"
    assert any(b["board_type"] == "industry" and b["name"] == "industry-银行" for b in boards)
    assert any(b["board_type"] == "concept" and b["name"] == "concept-银行" for b in boards)
