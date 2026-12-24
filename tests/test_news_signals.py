"""Offline tests for tools/lib/news_signals.py (rule layer, stdlib only)."""
from __future__ import annotations

from tools.lib.news_signals import (
    cluster_events,
    detect_market_anomalies,
    is_procedural,
    is_soft_ad,
    percentile_rank,
    rule_score,
)


def row(title, *, code=None, name=None, raw="", source="财联社", published_at="2026-12-24T09:30:00+08:00", _id="n1"):
    item = {"title": title, "raw": raw or title, "source": source,
            "published_at": published_at, "id": _id}
    if code:
        item["code"] = code
    if name:
        item["name"] = name
    return item


def test_procedural_filings_are_dropped():
    cases = [
        "某某股份:关于召开2026年第一次临时股东大会的通知",
        "某某股份：第三届董事会第十次会议决议公告",
        "某某股份:关于使用闲置募集资金进行现金管理的公告",
        "某某股份:公司章程(2026年修订)",
        "某某股份:关于为全资子公司提供担保的公告",
        "某某股份:关于聘任公司财务总监的公告",
        "某某股份:2026年半年度业绩说明会召开情况公告",
        "某某股份:关于制定、修订公司部分治理制度的公告",
        "某某股份:关于公司对部分应收款项进行债务重组的说明",
    ]
    for title in cases:
        ok, reason = is_procedural(row(title, code="000001", name="某某股份"))
        assert ok is True, f"should be procedural: {title}"
        assert reason


def test_genuine_events_survive_procedural_filter():
    for title in [
        "中金辐照：拟收购云南元赫科技70%股权",
        "某某科技:关于中标8.5亿元重大项目合同的公告",
        "某某医药:关于创新药获得临床试验批准的公告",
        "央行：开展2000亿元MLF操作 期限为1年期",
    ]:
        ok, _ = is_procedural(row(title, code="000002", name="某某科技"))
        assert ok is False, f"should NOT be procedural: {title}"


def test_policy_method_title_not_dropped_as_procedural():
    # A policy 管理办法 is not a listed-company filing → must survive.
    item = row("证监会发布《上市公司重大资产重组管理办法》的决定", source="证监会")
    ok, _ = is_procedural(item)
    assert ok is False


def test_soft_ad_detection():
    assert is_soft_ad(row("这只牛股即将翻倍，扫码进群领取") ) is True
    assert is_soft_ad(row("央行开展2000亿元MLF操作")) is False


def test_cluster_same_company_within_30min_merges():
    items = [
        row("中金辐照：拟收购云南元赫科技70%股权", code="300962", name="中金辐照",
            published_at="2026-12-24T09:00:00+08:00", _id="a"),
        row("中金辐照：筹划收购股权事项的提示性公告", code="300962", name="中金辐照",
            published_at="2026-12-24T09:20:00+08:00", _id="b"),
    ]
    clusters = cluster_events(items)
    assert len(clusters) == 1
    assert set(clusters[0]["ids"]) == {"a", "b"}


def test_cluster_same_title_across_feeds_merges_by_jaccard():
    items = [
        row("央行开展2000亿元MLF操作 期限为1年期", source="财联社", _id="a"),
        row("央行开展2000亿元MLF操作，期限为1年期", source="中国证券报", _id="b"),
    ]
    clusters = cluster_events(items)
    assert len(clusters) == 1
    assert set(clusters[0]["ids"]) == {"a", "b"}


def test_unrelated_events_stay_separate():
    items = [
        row("央行开展2000亿元MLF操作", code="", _id="a", published_at="2026-12-24T09:00:00+08:00"),
        row("光伏组件价格本周继续下行", code="", _id="b", published_at="2026-12-24T14:00:00+08:00"),
    ]
    clusters = cluster_events(items)
    assert len(clusters) == 2


def test_percentile_rank_basic():
    series = [float(i) for i in range(1, 101)]  # 1..100
    assert percentile_rank(series, 100) == 99.0
    assert percentile_rank(series, 1) == 0.0


def test_market_anomaly_turnover_and_index():
    history = [{"turnover_yi": 8000 + i, "limit_up": 30 + i, "index_chg_pct": 0.1 - 0.02 * (i % 5), "north_net_yi": None}
               for i in range(25)]
    current = {"turnover_yi": 20000, "limit_up": 200, "index_chg_pct": 3.5, "north_net_yi": None}
    anomalies = detect_market_anomalies(current, history, min_samples=20)
    kinds = {a["metric"] for a in anomalies}
    assert "turnover" in kinds
    assert "limit_up" in kinds
    assert "index_move" in kinds
    assert all(a["category"] == "盘面" for a in anomalies)


def test_market_anomaly_skips_missing_or_short_history():
    history = [{"turnover_yi": 8000 + i, "limit_up": None, "index_chg_pct": None, "north_net_yi": None}
               for i in range(3)]  # too few
    current = {"turnover_yi": 99999, "limit_up": 10, "index_chg_pct": 0.2, "north_net_yi": None}
    assert detect_market_anomalies(current, history, min_samples=20) == []


def test_rule_score_rewards_policy_authority_and_magnitude():
    big = cluster_events([row("央行：开展2000亿元MLF操作 期限为1年期", source="央行", _id="x")])[0]
    small = cluster_events([row("某公司参加行业展会", source="东方财富", _id="y")])[0]
    rs_big = rule_score(big)
    rs_small = rule_score(small)
    assert rs_big["score"] > rs_small["score"]
    assert rs_big["score"] >= 65
