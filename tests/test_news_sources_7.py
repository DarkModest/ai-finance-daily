"""Offline tests for the 7 new item-128 news sources in tools/sources/news_cn.py.

No network: every HTTP helper is monkeypatched with a canned payload that mirrors
the real upstream response shape.  Each source is exercised end to end through its
``fetch_*`` function so parsing, time handling, day filtering and item shape are
covered without touching the wire.
"""
from __future__ import annotations

import re
from datetime import datetime

import pytest

from tools.sources import news_cn

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
HHMM_RE = re.compile(r"^\d{2}:\d{2}$")


def _ts(y, mo, d, hh=0, mm=0):
    return int(datetime(y, mo, d, hh, mm, tzinfo=news_cn.TZ).timestamp() * 1000)


def _assert_item(it: dict, source: str):
    assert it["source"] == source
    assert isinstance(it["title"], str) and len(it["title"]) >= 6
    assert ISO_RE.match(it["published_at"])
    datetime.strptime(it["published_at"], "%Y-%m-%dT%H:%M:%S+08:00")
    assert HHMM_RE.match(it["time"])


# --------------------------------------------------------------------------- #
# 华尔街见闻 — lives feed (title may be empty -> derive from content_text)
# --------------------------------------------------------------------------- #
def test_fetch_wallstreetcn(monkeypatch):
    payload = {"data": {"items": [
        {"title": "", "content_text": "央行开展4000亿元逆回购操作，维护流动性合理充裕。",
         "display_time": _ts(2026, 12, 25, 9, 1) // 1000,
         "uri": "https://wallstreetcn.com/livenews/1"},
        {"title": "沪指高开0.3% 半导体板块走强", "content_text": "正文",
         "display_time": _ts(2026, 12, 25, 9, 2) // 1000,
         "uri": "https://wallstreetcn.com/livenews/2"},
    ]}}
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: payload)
    items = news_cn.fetch_wallstreetcn()
    assert len(items) == 2
    _assert_item(items[0], "华尔街见闻")
    assert "逆回购" in items[0]["title"]
    assert items[0]["published_at"].startswith("2026-12-25T09:01")
    assert items[1]["title"] == "沪指高开0.3% 半导体板块走强"
    assert items[1]["url"] == "https://wallstreetcn.com/livenews/2"


# --------------------------------------------------------------------------- #
# 中国政府网·要闻 — JSON list, keep latest day window, drop old + blank
# --------------------------------------------------------------------------- #
def test_fetch_gov_yaowen_latest_days_only(monkeypatch):
    rows = [
        {"TITLE": "努力完成全年经济社会发展目标 推动高质量发展", "URL": "https://www.gov.cn/a.htm",
         "DOCRELPUBTIME": "2026-12-24"},
        {"TITLE": "中办国办印发做好2027年元旦春节期间有关工作的通知",
         "URL": "https://www.gov.cn/b.htm", "DOCRELPUBTIME": "2026-12-23"},
        {"TITLE": "这是很久以前的旧闻不应纳入日报清单", "URL": "https://www.gov.cn/old.htm",
         "DOCRELPUBTIME": "2020-01-01"},
        {"TITLE": "短", "URL": "https://www.gov.cn/short.htm", "DOCRELPUBTIME": "2026-12-24"},
    ]
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: rows)
    items = news_cn.fetch_gov_yaowen()
    urls = {i["url"] for i in items}
    assert "https://www.gov.cn/a.htm" in urls
    assert "https://www.gov.cn/b.htm" in urls       # within newest-1 day
    assert "https://www.gov.cn/old.htm" not in urls  # too old
    assert "https://www.gov.cn/short.htm" not in urls
    for it in items:
        _assert_item(it, "中国政府网")


# --------------------------------------------------------------------------- #
# 每日经济新闻 — server-rendered anchors with date in the path
# --------------------------------------------------------------------------- #
def test_fetch_nbd_parses_article_anchors(monkeypatch):
    html = """
    <a href="https://www.nbd.com.cn/articles/2026-12-24/4686801.html">25.31亿元！*ST某公司重整投资款全额到账</a>
    <a href="https://www.nbd.com.cn/articles/2026-12-24/4686801.html"><img src="x"></a>
    <a href="https://www.nbd.com.cn/articles/2026-12-24/4686706.html">短</a>
    <a href="/articles/2026-12-24/4686707.html">相对路径拼接的一条合格长度新闻标题</a>
    """
    monkeypatch.setattr(news_cn, "_http_get_text", lambda *a, **k: html)
    items = news_cn.fetch_nbd()
    titles = [i["title"] for i in items]
    assert any("重整投资款" in t for t in titles)
    assert all(len(t) >= 6 for t in titles)
    # duplicate href collapses to one row
    assert sum(1 for i in items if i["url"].endswith("4686801.html")) == 1
    for it in items:
        _assert_item(it, "每日经济新闻")
        assert it["published_at"].startswith("2026-12-24")


# --------------------------------------------------------------------------- #
# 人民网财经 — homepage anchors /n1/YYYY/MMDD/
# --------------------------------------------------------------------------- #
def test_fetch_people_finance(monkeypatch):
    html = """
    <a href="https://finance.people.com.cn/n1/2026/1224/c1004-40857187.html">财苑：如何看待节假日消费与资本市场联动</a>
    <a href="http://finance.people.com.cn/n1/2026/1224/c1004-40856058.html">【财经观察】</a>
    <a href="http://finance.people.com.cn/n1/2026/1224/c1004-40856058.html">多措并举提振消费 释放内需潜力</a>
    <a href="http://other.example.com/n1/2026/1224/c1-1.html">站外链接不应纳入人民网财经来源</a>
    """
    monkeypatch.setattr(news_cn, "_http_get_text", lambda *a, **k: html)
    items = news_cn.fetch_people_finance()
    assert any("消费与资本市场联动" in i["title"] for i in items)
    assert any("释放内需潜力" in i["title"] for i in items)
    assert all("other.example.com" not in (i["url"] or "") for i in items)
    for it in items:
        _assert_item(it, "人民网财经")
        assert it["published_at"].startswith("2026-12-24")


# --------------------------------------------------------------------------- #
# 北交所公告 — initDisclosureList.do, latest day only, code/url/_force_cat
# --------------------------------------------------------------------------- #
def test_fetch_bse_latest_trading_day(monkeypatch):
    payload = {"status": 0, "data": {"content": [{"disclosures": [
        {"disclosureTitle": "[临时公告]合富中国:使用部分闲置募集资金进行现金管理的公告",
         "disclosureCode": "aaa", "companyCd": "920196", "companyName": "合富中国",
         "publishDate": "2026-12-24", "destFilePath": "/disclosure/2026/2026-12-24/aaa.pdf"},
        {"disclosureTitle": "[临时公告]某公司:关于签署重大合同的公告",
         "disclosureCode": "bbb", "companyCd": "920001", "companyName": "某公司",
         "publishDate": "2026-12-23", "destFilePath": "/disclosure/2026/2026-12-23/bbb.pdf"},
    ]}]}}
    monkeypatch.setattr(news_cn, "_http_post_form_json", lambda *a, **k: payload)
    items = news_cn.fetch_bse()
    assert len(items) == 1  # only newest trading day 2026-12-24
    it = items[0]
    _assert_item(it, "北交所公告")
    assert it["code"] == "920196"
    assert it["ann_id"] == "aaa"
    assert it["_force_cat"] == "company"
    assert it["url"].startswith("https://www.bse.cn/disclosure/")
    assert it["published_at"].startswith("2026-12-24")


# --------------------------------------------------------------------------- #
# 深交所公告 — annList JSON, latest day only, attach URL + code
# --------------------------------------------------------------------------- #
def test_fetch_szse_latest_trading_day(monkeypatch):
    payload = {"announceCount": 2, "data": [
        {"annId": 111, "title": "某公司关于签订重大合同的公告", "publishTime": "2026-12-25 07:46:07",
         "attachPath": "/disc/disk03/finalpage/2026-12-25/111.PDF",
         "secCode": ["002416"], "secName": ["某公司"]},
        {"annId": 222, "title": "另一公司关于股票交易异常波动的公告", "publishTime": "2026-12-24 00:00:00",
         "attachPath": "/disc/disk03/finalpage/2026-12-24/222.PDF",
         "secCode": ["000573"], "secName": ["另一公司"]},
    ]}
    monkeypatch.setattr(news_cn, "_http_post_json_body", lambda *a, **k: payload)
    items = news_cn.fetch_szse()
    assert len(items) == 1
    it = items[0]
    _assert_item(it, "深交所公告")
    assert it["code"] == "002416"
    assert it["ann_id"] == "111"
    assert it["_force_cat"] == "company"
    assert it["url"] == "https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-12-25/111.PDF"
    assert it["time"] == "07:46"


# --------------------------------------------------------------------------- #
# 互动易 — newircs search Q&A pairs
# --------------------------------------------------------------------------- #
def test_fetch_irm_qa_pairs(monkeypatch):
    payload = {"results": [
        {"indexId": "2395951562276450304", "mainContent": "请问公司CPO产品的客户验证与量产节奏如何？",
         "companyShortName": "立讯精密", "stockCode": "002475",
         "updateDate": str(_ts(2026, 12, 24, 13, 7)), "attachedContent": "您好，公司光模块已获量产订单。"},
        {"indexId": "2", "mainContent": "短", "companyShortName": "某公司",
         "stockCode": "000001", "updateDate": str(_ts(2026, 12, 24, 10, 0))},
    ]}
    monkeypatch.setattr(news_cn, "_http_post_json_body", lambda *a, **k: payload)
    items = news_cn.fetch_irm()
    assert len(items) == 1
    it = items[0]
    _assert_item(it, "互动易")
    assert it["code"] == "002475"
    assert it["_force_cat"] == "company"
    assert "立讯精密" in it["title"]
    assert it["published_at"].startswith("2026-12-24T13:07")
    assert "答：" in (it["raw"] or "")


# --------------------------------------------------------------------------- #
# registry shape + cross-source announcement dedupe (code + title identity)
# --------------------------------------------------------------------------- #
def test_new_sources_registered():
    names = {name for name, _ in news_cn.NEWS_SOURCES}
    for name in ("华尔街见闻", "中国政府网", "每日经济新闻", "人民网财经",
                 "北交所公告", "深交所公告", "互动易"):
        assert name in names
    for _, fn in news_cn.NEWS_SOURCES:
        assert callable(fn)


def test_announcement_dedupe_by_code_title_across_sources():
    from tools.lib.fetch_policy import dedupe_and_clean_news

    # same filing from 东财 (raw title) and 北交所 (prefixed title) + different URL
    kept, dropped = dedupe_and_clean_news([
        {"title": "关于使用部分闲置募集资金进行现金管理的公告", "source": "东方财富",
         "code": "920196", "published_at": "2026-12-24T00:00:00+08:00",
         "url": "http://eastmoney/x", "_force_cat": "company"},
        {"title": "[临时公告]某公司:关于使用部分闲置募集资金进行现金管理的公告", "source": "北交所公告",
         "code": "920196", "published_at": "2026-12-24T00:00:00+08:00",
         "url": "https://www.bse.cn/y", "_force_cat": "company"},
    ])
    assert len(kept) == 1 and dropped == 1
