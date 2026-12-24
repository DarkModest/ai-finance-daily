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
