"""Offline tests for tools/sources/news_cn.py.

No network: the module's NEWS_SOURCES registry is monkeypatched with fake
zero-arg fetch functions before every test.
"""
from __future__ import annotations

import re
from datetime import datetime

import pytest

from tools.sources import news_cn


ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
HHMM_RE = re.compile(r"^\d{2}:\d{2}$")


def make_item(title: str, source: str, hhmm: str = "09:30",
              url: str | None = "https://example.com/x",
              raw: str | None = "raw body") -> dict:
    return {
        "title": title,
        "source": source,
        "published_at": f"2026-12-24T{hhmm}:00+08:00",
        "time": hhmm,
        "url": url,
        "raw": raw,
    }


def _install(monkeypatch, sources) -> None:
    monkeypatch.setattr(news_cn, "NEWS_SOURCES", sources)


def test_merges_multiple_sources(monkeypatch):
    _install(monkeypatch, [
        ("A", lambda: [make_item("来源A的第一条新闻标题", "A")]),
        ("B", lambda: [make_item("来源B的另一条新闻标题", "B")]),
    ])
    items, prov = news_cn.collect_news()
    assert len(items) == 2
    assert {i["source"] for i in items} == {"A", "B"}
    assert prov["A"]["status"] == "ok" and prov["A"]["count"] == 1
    assert prov["B"]["status"] == "ok" and prov["B"]["count"] == 1


def test_failing_source_does_not_abort_others(monkeypatch):
    def boom():
        raise RuntimeError("upstream returned 403 forbidden")

    _install(monkeypatch, [
        ("OK", lambda: [make_item("正常来源的一条新闻标题", "OK")]),
        ("BAD", boom),
    ])
    items, prov = news_cn.collect_news()
    assert len(items) == 1
    assert items[0]["source"] == "OK"
    assert prov["BAD"]["status"] in ("blocked", "fallback", "unavailable")
    assert prov["BAD"]["count"] == 0
    assert prov["BAD"]["reason"]


def test_dedupe_removes_duplicate_titles(monkeypatch):
    same = "同一条重复的新标题内容"
    _install(monkeypatch, [
        ("A", lambda: [make_item(same, "A", "09:00")]),
        ("B", lambda: [make_item(same, "B", "10:00")]),
    ])
    items, prov = news_cn.collect_news()
    assert len(items) == 1
    assert items[0]["source"] == "A"  # keep first
    assert prov["B"]["count"] == 1    # B still fetched one row


def test_max_total_cap(monkeypatch):
    rows = [make_item(f"条目编号{i:03d}的完整标题", "A") for i in range(50)]
    _install(monkeypatch, [("A", lambda: rows)])
    items, _ = news_cn.collect_news(max_total=10)
    assert len(items) == 10


def test_item_shape_and_time_format(monkeypatch):
    _install(monkeypatch, [
        ("A", lambda: [make_item("用于校验结构的新闻标题", "A", "13:07")]),
    ])
    items, _ = news_cn.collect_news()
    assert len(items) == 1
    it = items[0]
    assert set(it) >= {"title", "source", "published_at", "time", "url", "raw"}
    assert isinstance(it["title"], str) and len(it["title"]) >= 6
    assert ISO_RE.match(it["published_at"])
    datetime.strptime(it["published_at"], "%Y-%m-%dT%H:%M:%S+08:00")
    assert HHMM_RE.match(it["time"])
    assert it["url"] is None or isinstance(it["url"], str)
    assert it["raw"] is None or isinstance(it["raw"], str)


def test_short_title_dropped(monkeypatch):
    _install(monkeypatch, [
        ("A", lambda: [make_item("短", "A"), make_item("合格长度的新闻标题", "A")]),
    ])
    items, _ = news_cn.collect_news()
    assert [i["title"] for i in items] == ["合格长度的新闻标题"]


def test_live_registry_shape():
    # Registry must be (name, zero-arg callable) pairs.
    assert news_cn.NEWS_SOURCES
    for name, fn in news_cn.NEWS_SOURCES:
        assert isinstance(name, str) and name
        assert callable(fn)


# --------------------------------------------------------------------------- #
# B1: list pages must NEVER stamp a missing date as "today"; a real adjacent
# date cell is used, otherwise the row is dropped (2021 CSRC archive bug).
# --------------------------------------------------------------------------- #
def test_date_helpers_no_today_fallback():
    from datetime import datetime

    assert news_cn._date_from_href("/csrc/c1600543/content.shtml") is None
    assert news_cn._date_from_href("/202612/t20261210_123.html") == datetime(2026, 12, 10, tzinfo=news_cn.TZ)
    assert news_cn._date_from_text("<span class='date'>2021-12-10</span>") == datetime(2021, 12, 10, tzinfo=news_cn.TZ)
    assert news_cn._date_from_text("没有日期") is None


def test_fetch_html_list_uses_span_date_and_drops_undated(monkeypatch):
    html = """
    <li><a href="/csrc/c1600543/content.shtml">李克强签署国务院令公布证券期货行政执法当事人承诺制度实施办法</a>
        <span class="date">2021-11-26</span></li>
    <li><a href="/csrc/c1600000/content.shtml">无日期且无相邻日期的一条旧闻标题</a></li>
    """
    monkeypatch.setattr(news_cn, "_http_get_text", lambda url: html)
    items = news_cn._fetch_html_list("http://x/list.shtml", "证监会", include_sub=("content",))
    # only the dated row survives, and it keeps the REAL 2021 date (never today)
    assert len(items) == 1
    assert items[0]["published_at"].startswith("2021-11-26")
    assert not any(i["published_at"][:10] == datetime.now(news_cn.TZ).date().isoformat()
                   for i in items)


def test_fetch_csrc_drops_frozen_2021_archive(monkeypatch):
    payload = {"data": {"results": [
        {"title": "陈华平任深圳证券交易所党委书记",
         "url": "//www.csrc.gov.cn/csrc/c100028/c1605899/content.shtml",
         "publishedTimeStr": "2021-12-09 10:00:00"},
    ]}}
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: payload)
    assert news_cn.fetch_csrc() == []


def test_fetch_csrc_parses_searchlist_json(monkeypatch):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=news_cn.TZ)
    monkeypatch.setattr(news_cn, "_now", lambda: now)
    payload = {"data": {"results": [
        {"title": "<em>中国证监会</em>就资本市场改革发展稳定相关工作召开座谈会",
         "url": "//www.csrc.gov.cn/csrc/c100028/c7680206/content.shtml",
         "publishedTimeStr": "2027-01-09 19:10:26"},
        {"title": "缺日期的一条证监会记录不应被补成当天",
         "url": "//www.csrc.gov.cn/csrc/c100028/c0000000/content.shtml",
         "publishedTimeStr": ""},
        {"title": "短", "url": "//www.csrc.gov.cn/x",
         "publishedTimeStr": "2027-01-09 10:00:00"},
    ]}}
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: payload)
    items = news_cn.fetch_csrc()
    assert len(items) == 1
    it = items[0]
    assert it["source"] == "证监会"
    assert it["title"] == "中国证监会就资本市场改革发展稳定相关工作召开座谈会"
    assert it["url"] == "https://www.csrc.gov.cn/csrc/c100028/c7680206/content.shtml"
    assert it["published_at"] == "2027-01-09T19:10:26+08:00"
    assert it["time"] == "19:10"


def test_fetch_cnstock_parses_next_data(monkeypatch):
    import json

    now = datetime(2026, 12, 27, 20, 0, 0, tzinfo=news_cn.TZ)
    monkeypatch.setattr(news_cn, "_now", lambda: now)
    next_data = {
        "props": {"pageProps": {"data": {
            "headline": {"contId": "848023", "name": "资本市场高质量发展相关政策解读",
                         "pubTime": "12-26", "forwardType": 4, "link": ""},
            "recommendList": [
                {"contId": "848042", "name": "1—11月份全国规模以上工业企业利润增长14.8%",
                 "pubTime": "11小时前", "forwardType": 4, "link": ""},
                {"contId": "848042", "name": "重复 contId 应去重的一条标题",
                 "pubTime": "1小时前", "forwardType": 4, "link": ""},
                {"contId": "999999", "name": "无日期条目必须丢弃不得伪造当天",
                 "pubTime": None, "forwardType": 4, "link": ""},
            ],
            "imgList": [
                {"contId": "844463", "name": "从争规模到重回报公募基金行业破局之年",
                 "pubTime": "12-26", "forwardType": 9, "link": ""},
            ],
            "smartAnnouncement": {"contList": [
                {"contId": "848122", "name": "重庆钢铁拟回购公司股份用于注销减资",
                 "pubTime": "30分钟前", "forwardType": 4, "link": ""},
            ]},
        }}}
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data, ensure_ascii=False)}</script></html>'
    monkeypatch.setattr(news_cn, "_http_get_text", lambda url: html)
    items = news_cn.fetch_cnstock()
    assert len(items) == 4
    by_url = {i["url"]: i for i in items}
    assert by_url["https://www.cnstock.com/commonDetail/848023"]["published_at"] == "2026-12-26T00:00:00+08:00"
    assert by_url["https://www.cnstock.com/commonDetail/848042"]["published_at"] == "2026-12-27T09:00:00+08:00"
    assert by_url["https://www.cnstock.com/topicDetail/844463"]["published_at"] == "2026-12-26T00:00:00+08:00"
    assert by_url["https://www.cnstock.com/commonDetail/848122"]["published_at"] == "2026-12-27T19:30:00+08:00"


def test_parse_cnstock_time_year_rollover():
    now = datetime(2027, 1, 2, 10, 0, 0, tzinfo=news_cn.TZ)
    dt = news_cn._parse_cnstock_time("12-30", now=now)
    assert dt == datetime(2026, 12, 30, 0, 0, 0, tzinfo=news_cn.TZ)
    assert news_cn._parse_cnstock_time("bad", now=now) is None


def test_fetch_thepaper_parses_right_sidebar_json(monkeypatch):
    ts1 = int(datetime(2026, 12, 27, 19, 31, tzinfo=news_cn.TZ).timestamp() * 1000)
    ts2 = int(datetime(2026, 12, 27, 20, 14, tzinfo=news_cn.TZ).timestamp() * 1000)
    payload = {"resultCode": 1, "data": {
        "financialInformationNews": [
            {"contId": "34797732", "name": "沪市主板本周超60家公司释放积极信号",
             "pubTimeLong": ts1, "link": ""},
            {"contId": "34797732", "name": "重复ID条目应去重",
             "pubTimeLong": ts1, "link": ""},
        ],
        "editorHandpicked": [
            {"contId": "34797654", "name": "言短意长一篇文章政务信息发布规范",
             "pubTimeLong": ts2, "link": ""},
            {"contId": "99999999", "name": "缺失时间戳的条目必须丢弃",
             "pubTimeLong": None, "link": ""},
        ],
        "hotNews": [],
    }}
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: payload)
    items = news_cn.fetch_thepaper()
    assert len(items) == 2
    assert items[0]["url"] == "https://www.thepaper.cn/newsDetail_forward_34797732"
    assert items[0]["published_at"] == "2026-12-27T19:31:00+08:00"
    assert items[1]["published_at"] == "2026-12-27T20:14:00+08:00"


def test_classify_error_405_is_blocked():
    status, reason = news_cn._classify_error(RuntimeError("405 Client Error: Method Not Allowed"))
    assert status == "blocked"
    assert "405" in reason
