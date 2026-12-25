"""Offline tests for tools/rank_news.py: LLM fallback, gate, quotas, count bounds."""
from __future__ import annotations

import json
import urllib.error

import pytest

from tools.rank_news import (
    _build_prompt,
    _fallback_item,
    _strip_leading_title,
    build_candidates,
    gate_item,
    rank_news_data,
)

TEST_KEY_ENV = "RANK_TEST_KEY"


def item(title, *, cat="company", code=None, name=None, source="中国证券报",
         published_at="2026-12-24T09:30:00+08:00", _id="n1", raw=""):
    it = {"title": title, "raw": raw or title, "source": source,
          "published_at": published_at, "id": _id, "tags": []}
    if code:
        it["code"] = code
    if name:
        it["name"] = name
    return it


def make_data(items, *, market=None, issue_id="2026-12-24.evening"):
    news = {"policy": [], "macro": [], "company": [], "flash": []}
    for it in items:
        cat = it.get("cat", "company")
        clean = {k: v for k, v in it.items() if k != "cat"}
        news[cat].append(clean)
    news["counts"] = {c: len(news[c]) for c in ("policy", "macro", "company", "flash")}
    news["counts"]["total"] = sum(news["counts"][c] for c in ("policy", "macro", "company", "flash"))
    news["status"] = "ok"
    return {
        "meta": {"issue_id": issue_id, "issue_date": "2026-12-24",
                 "edition": "evening", "slot": "evening"},
        "overview": market or {},
        "a_share": {},
        "news": news,
    }


def make_cfg(*, news_rank=None):
    nr = {
        "enabled": True,
        "use_llm": "llm",
        "score_threshold": 65,
        "min_items": 2,
        "max_items": 10,
        "weights": {"llm": 0.75, "rule": 0.25, "a_share_bonus": 3},
        "quota": {"per_industry": 2, "per_category": 3, "per_company": 1},
        "decision_log_keep": 30,
    }
    if news_rank:
        nr.update(news_rank)
    return {
        "news_rank": nr,
        "llm": {"provider": "deepseek", "base_url": "https://api.deepseek.com",
                "api_key_env": TEST_KEY_ENV, "model": "deepseek-chat",
                "temperature": 0.2, "timeout_sec": 5},
        "watchlist": {"sectors": ["半导体"], "alias": {"半导体": ["芯片"]}},
    }


STRONG_ITEMS = [
    item("央行：开展2000亿元MLF操作 期限为1年期", cat="policy", source="央行", _id="p1"),
    item("华工科技：拟收购海科激光70%股权", code="000988", name="华工科技", _id="c1"),
]


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv(TEST_KEY_ENV, raising=False)


def test_fallback_without_key_produces_items():
    data = make_data(STRONG_ITEMS)
    nr, decisions = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert nr["mode"] == "rule_fallback"
    assert nr["llm_available"] is False
    assert nr["count"] >= 2
    assert all(i["rank"] == idx + 1 for idx, i in enumerate(nr["items"]))
    assert all(i["category"] in ("基本面", "盘面", "海外") for i in nr["items"])


def test_fallback_when_llm_raises(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)

    def boom(prompt, cfg):
        raise RuntimeError("network down")

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=boom, history=[], write_log=False)
    assert nr["mode"] == "rule_fallback"
    assert nr["count"] >= 2


def test_fallback_when_llm_returns_invalid_json(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    nr, _ = rank_news_data(data, make_cfg(), llm_caller=lambda p, c: "这不是JSON", history=[], write_log=False)
    assert nr["mode"] == "rule_fallback"
    assert nr["fallback_reason"] == "bad_json"


def test_fallback_reason_missing_api_key():
    # autouse fixture removes TEST_KEY_ENV; config is complete except the key.
    data = make_data(STRONG_ITEMS)
    nr, _ = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert nr["mode"] == "rule_fallback"
    assert nr["llm_available"] is False
    assert nr["fallback_reason"] == "missing_api_key"


def test_fallback_reason_timeout(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)

    def boom(prompt, cfg):
        raise TimeoutError("The read operation timed out")

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=boom, history=[], write_log=False)
    assert nr["mode"] == "rule_fallback"
    assert nr["fallback_reason"] == "timeout"


def test_fallback_reason_http_code(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)

    def boom(prompt, cfg):
        raise urllib.error.HTTPError("http://gw", 503, "Service Unavailable", {}, None)

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=boom, history=[], write_log=False)
    assert nr["mode"] == "rule_fallback"
    assert nr["fallback_reason"] == "http_503"


def test_fallback_reason_prompt_too_large(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    calls = {"n": 0}

    def spy(prompt, cfg):
        calls["n"] += 1
        return "{}"

    nr, _ = rank_news_data(
        data, make_cfg(news_rank={"llm_max_prompt_chars": 200}),
        llm_caller=spy, history=[], write_log=False,
    )
    assert nr["mode"] == "rule_fallback"
    assert nr["fallback_reason"] == "prompt_too_large"
    assert calls["n"] == 0  # never sent an oversized prompt


def test_llm_success_has_no_fallback_reason(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    cands, _ = build_candidates(data, history=[])
    payload = {"items": [{
        "cluster_id": c["cluster_id"], "score": 92, "category": c["category"],
        "scope": "市场", "direction": "中性", "affected_sectors": [],
        "headline": c["title"][:18], "summary": c["title"][:26],
        "key_numbers": [], "importance_reason": "测试",
    } for c in cands[:2]]}
    nr, _ = rank_news_data(
        data, make_cfg(), llm_caller=lambda p, c: json.dumps(payload, ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["mode"] == "llm"
    assert "fallback_reason" not in nr


def test_build_prompt_clips_candidate_text():
    data = make_data([item("某公司：拟收购标的70%股权并扩展产能", code="000001", name="某公司",
                           _id="c1", raw="某公司" + "扩展" * 400)])
    cands, _ = build_candidates(data, history=[])
    short = _build_prompt(cands, text_chars=40)
    long = _build_prompt(cands, text_chars=600)
    assert len(short) < len(long)


def test_fallback_summary_strips_title_and_digest():
    cluster = {
        "title": "财联社12月25日早间新闻精选",
        "body": (
            "财联社12月25日早间新闻精选。\n"
            "1、央行行长潘功胜与证监会主席吴清举行会谈，双方就优化稳市机制进行了讨论。\n"
            "2、摩根士丹利上调沪深300指数目标，预计约有15%上行空间。\n"
            "3、其他无关要点。"
        ),
    }
    fb = _fallback_item(cluster, "基本面", 68)
    summary = fb["summary"]
    assert "财联社12月25日早间新闻精选" not in summary  # repeated title removed
    assert not summary.startswith("1、")
    assert "2、" not in summary and "摩根士丹利" not in summary  # only first point kept
    assert summary.startswith("央行行长潘功胜")
    assert summary.endswith("。")
    assert len(summary) <= 90


def test_fallback_headline_strips_brackets():
    fb = _fallback_item({"title": "【重磅】央行宣布降准0.5个百分点", "body": "正文内容。"}, "基本面", 70)
    assert fb["headline"] == "央行宣布降准0.5个百分点"


def test_strip_leading_title_handles_wire_prefix():
    text = _strip_leading_title("财联社12月25日电，央行开展2000亿元MLF操作。", "央行开展MLF")
    assert text.startswith("央行开展2000亿元MLF操作")


def test_llm_success_path(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    cands, _ = build_candidates(data, history=[])
    assert len(cands) >= 2
    payload = {"items": []}
    for c in cands[:2]:
        payload["items"].append({
            "cluster_id": c["cluster_id"], "score": 92, "category": c["category"],
            "scope": "市场", "direction": "中性", "affected_sectors": [],
            "headline": c["title"][:18], "summary": c["title"][:26],
            "key_numbers": [], "importance_reason": "测试",
        })
    nr, _ = rank_news_data(
        data, make_cfg(), llm_caller=lambda p, c: json.dumps(payload, ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["mode"] == "llm"
    assert nr["llm_available"] is True
    assert nr["count"] >= 2


def test_gate_rejects_fabricated_number(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    cands, _ = build_candidates(data, history=[])
    # Point every LLM item at a summary containing a number absent from the source.
    payload = {"items": [{
        "cluster_id": c["cluster_id"], "score": 95, "category": "基本面",
        "scope": "公司", "direction": "利好", "affected_sectors": [],
        "headline": "编造标题", "summary": "公司拟出资999999亿元收购",
        "key_numbers": ["999999亿元"], "importance_reason": "测试",
    } for c in cands[:2]]}
    nr, _ = rank_news_data(
        data, make_cfg(), llm_caller=lambda p, c: json.dumps(payload, ensure_ascii=False),
        history=[], write_log=False,
    )
    # All LLM items gated out → empty list, never a fabricated headline.
    assert nr["items"] == []
    assert nr["count"] == 0


def test_gate_unit_rules():
    cluster = {
        "title": "公司拟出资3.2亿元收购某标的70%股权",
        "raw": "公司拟出资3.2亿元收购某标的70%股权，交易完成后纳入合并报表。",
    }
    ok, _ = gate_item({"headline": "拟3.2亿元收购", "summary": "拟出资3.2亿元收购70%股权",
                       "category": "基本面", "key_numbers": ["3.2亿元", "70%"]}, cluster)
    assert ok is True
    bad_num, _ = gate_item({"headline": "拟5.8亿元收购", "summary": "拟出资5.8亿元收购",
                            "category": "基本面", "key_numbers": ["5.8亿元"]}, cluster)
    assert bad_num is False
    banned, _ = gate_item({"headline": "必涨牛股", "summary": "目标价翻倍",
                           "category": "基本面", "key_numbers": []}, cluster)
    assert banned is False
    bad_cat, _ = gate_item({"headline": "标题", "summary": "摘要", "category": "其它",
                            "key_numbers": []}, cluster)
    assert bad_cat is False


def test_min_items_not_met_returns_empty():
    data = make_data([STRONG_ITEMS[0]])  # only one qualifying event
    nr, _ = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert nr["count"] == 0
    assert nr["items"] == []
    assert nr["status"] == "empty"


def test_all_procedural_yields_empty():
    data = make_data([
        item("某某股份:关于召开2026年第一次临时股东大会的通知", code="000001", name="某某股份", _id="a"),
        item("某某股份:公司章程(2026年修订)", code="000001", name="某某股份", _id="b"),
        item("某某股份：关于聘任公司财务总监的公告", code="000001", name="某某股份", _id="c"),
    ])
    nr, decisions = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert nr["count"] == 0
    assert nr["items"] == []


def test_count_upper_bound_respects_max_items():
    items = [
        item(f"公司{i}：拟收购标的{i}70%股权", code=f"00{i:04d}", name=f"公司{i}",
             _id=f"c{i}")
        for i in range(1, 8)
    ]
    data = make_data(items)
    cfg = make_cfg(news_rank={"max_items": 4, "quota": {"per_industry": 10, "per_category": 10, "per_company": 1}})
    nr, _ = rank_news_data(data, cfg, history=[], write_log=False)
    assert 2 <= nr["count"] <= 4
    assert nr["count"] == 4


def test_per_company_quota_limits_single_company():
    items = [
        item("A公司：拟收购甲标的70%股权", code="000001", name="A公司", _id="a1",
             published_at="2026-12-24T09:00:00+08:00"),
        item("A公司：拟中标5亿元工程合同", code="000001", name="A公司", _id="a2",
             published_at="2026-12-24T15:00:00+08:00"),
        item("B公司：拟收购乙标的60%股权", code="000002", name="B公司", _id="b1",
             published_at="2026-12-24T09:10:00+08:00"),
    ]
    data = make_data(items)
    nr, decisions = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert nr["count"] == 2  # A once + B once
    a_selected = [
        d for d in decisions
        if d["decision"] == "selected" and ({"a1", "a2"} & set(d["ids"]))
    ]
    assert len(a_selected) == 1


def test_market_anomaly_enters_as_panmian(monkeypatch, tmp_path):
    history = [{"turnover_yi": 8000 + i, "limit_up": 30, "index_chg_pct": 0.1, "north_net_yi": None}
               for i in range(25)]
    data = make_data(
        [STRONG_ITEMS[0], STRONG_ITEMS[1]],
        market={"turnover_total_yi": 22000.0, "lead_index": {"chg_pct": 0.2}},
    )
    nr, decisions = rank_news_data(
        data, make_cfg(news_rank={"fallback_threshold": 45}),
        history=history, write_log=False,
    )
    # The deliberately huge turnover should surface a 盘面 candidate in decisions.
    assert any(d.get("category") == "盘面" for d in decisions)


def test_decision_log_written_and_pruned(tmp_path):
    cfg = make_cfg(news_rank={"decision_log_keep": 2})
    for day in ("2026-12-20", "2026-12-21", "2026-12-22"):
        data = make_data(STRONG_ITEMS, issue_id=f"{day}.evening")
        data["meta"]["issue_date"] = day
        rank_news_data(data, cfg, history=[], write_log=True, log_dir=tmp_path)
    logs = sorted(p.name for p in tmp_path.glob("*.json"))
    assert len(logs) == 2
    assert logs[-1] == "2026-12-22_evening.json"
