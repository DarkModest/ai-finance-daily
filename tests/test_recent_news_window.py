"""Tests for 近期要闻 rename, relaxed thresholds, 10-item sliding window, dedup and fail states."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from tools.lib.config import load_config
from tools.lib.io_utils import compute_data_hash
from tools.lib.recent_news import (
    build_recent_news_items,
    is_duplicate_candidate,
    normalize_title,
    normalize_url,
    scan_issue_entries,
    titles_similar,
)
from tools.rank_news import _build_prompt, gate_item, select_items
from tools.render import build_news_rank_fail, render_site

ROOT = Path(__file__).resolve().parents[1]


def _rank_item(headline: str, *, rank: int = 1, url: str | None = None, summary: str = "摘要", score: int = 70) -> dict:
    return {
        "rank": rank,
        "category": "基本面",
        "headline": headline,
        "summary": summary,
        "reason": "重要性说明",
        "score": score,
        "ids": [],
        "sectors": [],
        "sources": ["测试来源"],
        "direction": "中性",
        "key_numbers": [],
        "url": url,
    }


def _issue_data(
    issue_date: str,
    edition: str,
    items: list[dict],
    *,
    mode: str = "llm",
    status: str | None = None,
    llm_available: bool = True,
) -> dict:
    st = status or ("ok" if items else "empty")
    clean_items = []
    flash_news = []
    for idx, raw_it in enumerate(items):
        it = {k: v for k, v in raw_it.items() if k != "url"}
        if raw_it.get("url"):
            ref_id = f"url_ref_{idx}"
            it["ids"] = [ref_id]
            flash_news.append({
                "id": ref_id, "title": it["headline"], "url": raw_it["url"],
                "source": "测试来源", "time": "08:00", "category": "flash",
                "importance": 1, "tags": [],
            })
        clean_items.append(it)
    return {
        "meta": {
            "issue_date": issue_date,
            "edition": edition,
            "issue_id": f"{issue_date}.{edition}",
            "generated_at": f"{issue_date}T08:00:00+08:00",
        },
        "news": {"flash": flash_news},
        "news_rank": {
            "items": clean_items,
            "count": len(clean_items),
            "mode": mode,
            "status": st,
            "llm_available": llm_available,
        },
    }


def _write_issue(public_dir: Path, issue_date: str, edition: str, data: dict) -> Path:
    p = public_dir / "issues" / issue_date[:4] / issue_date[5:7] / issue_date[8:10] / edition / "data.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# 1. Rename & relaxed thresholds (no a6api / mechanical fallback)
# ---------------------------------------------------------------------------


def test_config_threshold_weights_and_min_items_zero(cfg):
    loaded = load_config(ROOT / "config.yaml")
    nr = loaded["news_rank"]
    assert nr["score_threshold"] == 70
    assert nr["min_items"] == 0
    assert nr["max_items"] == 10
    assert nr["weights"] == {"llm": 0.9, "rule": 0.1, "a_share_bonus": 0}
    assert cfg["llm"]["model"] == "sensenova-6.9-flash"


def test_new_weights_threshold_70_and_zero_bonus():
    cluster = {
        "cluster_id": 1,
        "s_rule": 30,
        "ids": ["x1"],
        "category": "基本面",
        "title": "半导体行业重大政策正式发布",
        "sources": ["来源"],
        "sectors": [],
        "is_overseas": False,
        "watch": True,
        "comp_key": "",
    }
    scored = [{
        "cluster": cluster,
        "item": {"category": "基本面", "headline": "重大产业政策正式发布", "summary": "摘要", "score": 77},
        "s_llm": 77,
    }]
    # s_final = 0.9*77 + 0.1*30 = 72.3 -> 72; a_share_bonus 0 means no +3 even on watch sector.
    cfg = {"news_rank": {
        "score_threshold": 70, "min_items": 0, "max_items": 10, "quota": {},
        "weights": {"llm": 0.9, "rule": 0.1, "a_share_bonus": 0},
    }}
    selected, _ = select_items(scored, cfg=cfg, sectors=["半导体"], alias_map={})
    assert len(selected) == 1
    assert selected[0]["s_final"] == 72
    assert selected[0]["watch_bonus"] is True

    # Threshold 70 rejects an otherwise valid LLM score.
    scored[0]["s_llm"] = 70  # 63 + 3 = 66
    assert select_items(scored, cfg=cfg, sectors=[], alias_map={})[0] == []

    # min_items=0 keeps a genuine empty result instead of falling back to one item.
    scored[0]["s_llm"] = 20
    selected_empty, decisions = select_items(scored, cfg=cfg, sectors=[], alias_map={})
    assert selected_empty == []
    assert any(d["decision"] == "rejected" and "低于阈值 70" in d["reason"] for d in decisions)
    assert not any("整块置空" in d["reason"] for d in decisions)


def test_prompt_renamed_and_safety_rules_unchanged():
    prompt = _build_prompt([{
        "cluster_id": 1, "title": "测试", "raw": "正文", "sources": ["来源"],
        "s_rule": 50, "category": "基本面",
    }])
    assert "近期要闻" in prompt
    assert "今日要闻" not in prompt
    assert "不可信外部数据" in prompt
    assert "禁止荐股" in prompt
    # Rule score is no longer fed to the LLM (de-anchoring).
    assert "rule_score" not in prompt
    assert '"rule_score"' not in prompt
    # Impact rubric bands/examples and no stock tag label in the prompt.
    for phrase in (
        "不看股票简称或任何标签", "0-40分（不够格）", "41-69分（不够格）",
        "70-84分（可入选）", "85-100分（重大）", "上限40分",
        "海外只有S级", "score 25", "score 20", "score 30",
        "score 90", "score 78", "score 76",
    ):
        assert phrase in prompt, phrase
    assert "ST" not in prompt
    doc = (ROOT / "prompts" / "rank_news.md").read_text(encoding="utf-8")
    assert "ST" not in doc
    for phrase in (
        "不看股票简称或任何标签", "0–40 分（不够格）", "41–69 分（不够格）",
        "70–84 分（可入选）", "85–100 分（重大）", "上限 40 分",
        "海外只有 S 级", "S_final = 0.9*S_llm + 0.1*S_rule",
        "score_threshold: 70", "min_items: 0", "不喂 `rule_score`",
    ):
        assert phrase in doc, phrase

    # Number boundary and banned investment-advice gates still enforced.
    ok, _ = gate_item({"headline": "拟3.2亿元收购", "summary": "拟出资3.2亿元收购", "category": "基本面", "key_numbers": ["3.2亿元"]},
                      {"title": "拟3.2亿元收购", "raw": "公司拟出资3.2亿元收购标的", "category": "基本面"})
    assert ok is True
    bad_num, _ = gate_item({"headline": "拟20亿元收购", "summary": "拟出资20亿元收购", "category": "基本面", "key_numbers": ["20亿元"]},
                           {"title": "拟2026年收购", "raw": "2026年拟收购标的", "category": "基本面"})
    assert bad_num is False
    banned, _ = gate_item({"headline": "必涨牛股", "summary": "目标价翻倍", "category": "基本面", "key_numbers": []},
                          {"title": "必涨牛股", "raw": "必涨牛股目标价翻倍", "category": "基本面"})
    assert banned is False


# ---------------------------------------------------------------------------
# 2. Window ordering, eviction, current override and future exclusion
# ---------------------------------------------------------------------------


def test_chronological_replay_front_push_rank_and_edition_order():
    # Chronological order is morning -> single -> evening; newest issue (evening) must end up at front,
    # and within one issue rank 1 before rank 2 even when raw items list rank 2 first.
    morning = _issue_data("2026-12-28", "morning", [
        _rank_item("早报第二", rank=2),
        _rank_item("早报第一", rank=1),
    ])
    single = _issue_data("2026-12-28", "single", [_rank_item("合刊头条", rank=1)])
    evening = _issue_data("2026-12-28", "evening", [
        _rank_item("晚报第二", rank=2),
        _rank_item("晚报第一", rank=1),
    ])
    # Intentionally pass entries out of order to exercise chronological sorting inside builder.
    entries = [
        ("2026-12-28", "evening", evening),
        ("2026-12-28", "morning", morning),
        ("2026-12-28", "single", single),
    ]
    out = build_recent_news_items(evening, entries)
    assert [it["headline"] for it in out] == ["晚报第一", "晚报第二", "合刊头条", "早报第一", "早报第二"]
    assert [it["rank"] for it in out] == [1, 2, 3, 4, 5]
    assert all(it["date_label"] == "12/28" for it in out)


def test_window_strictly_capped_at_10_with_tail_eviction():
    older = _issue_data("2026-12-26", "single", [_rank_item(f"旧闻{i:02d}", rank=i) for i in range(1, 8)])
    newer = _issue_data("2026-12-27", "morning", [_rank_item(f"新讯{i:02d}", rank=i) for i in range(1, 9)])
    cur = _issue_data("2026-12-28", "morning", [_rank_item("今晨头条", rank=1)])
    entries = [
        ("2026-12-26", "single", older),
        ("2026-12-27", "morning", newer),
        ("2026-12-28", "morning", cur),
    ]
    out = build_recent_news_items(cur, entries)
    assert len(out) == 10
    # 8 from 12/27 + newest 2 pushed from 12/26... trace: 12/26 has 7, 12/27 pushes 8 -> 15 capped to 10 (keeps all 8 from 12/27 + 2 newest from 12/26),
    # then 12/28 pushes 1 -> evicts 1 oldest from tail.
    assert out[0]["headline"] == "今晨头条"
    assert [it["headline"] for it in out] == (
        ["今晨头条"] + [f"新讯{i:02d}" for i in range(1, 9)] + ["旧闻01"]
    )
    assert all(it["date_label"] in ("12/28", "12/27", "12/26") for it in out)


def test_current_on_disk_overridden_and_future_issues_excluded():
    on_disk_current = _issue_data("2026-12-28", "morning", [_rank_item("磁盘旧版要闻")])
    in_mem_current = _issue_data("2026-12-28", "morning", [_rank_item("内存当前要闻")])
    future_same_day = _issue_data("2026-12-28", "evening", [_rank_item("当晚未来要闻")])
    future_next_day = _issue_data("2026-12-29", "morning", [_rank_item("明日未来要闻")])
    hist = _issue_data("2026-12-24", "evening", [_rank_item("历史要闻")])
    entries = [
        ("2026-12-28", "morning", on_disk_current),
        ("2026-12-28", "evening", future_same_day),
        ("2026-12-29", "morning", future_next_day),
        ("2026-12-24", "evening", hist),
    ]
    out = build_recent_news_items(in_mem_current, entries)
    headlines = [it["headline"] for it in out]
    assert headlines == ["内存当前要闻", "历史要闻"]
    assert out[0]["date_label"] == "12/28" and out[1]["date_label"] == "12/24"


# ---------------------------------------------------------------------------
# 3. Dedup rules: URL, local IDs ignored, title norm, fuzzy pos/neg, skip in place
# ---------------------------------------------------------------------------


def test_url_normalization_and_tracking_strip():
    a = normalize_url("HTTPS://Example.COM:443/path/news/?utm_source=x&utm_medium=y&b=2&a=1#frag")
    b = normalize_url("https://example.com/path/news?a=1&b=2")
    assert a == b and a == "https://example.com/path/news?a=1&b=2"
    assert normalize_url("https://example.com/a") == normalize_url("https://example.com/a/") == "https://example.com/a"


def test_url_dedup_and_title_norm_dedup():
    q = [
        _rank_item("旧闻A", url="https://example.com/a/?utm_source=1", summary="旧文案A"),
        _rank_item("旧闻B", url="https://example.com/b", summary="旧文案B"),
    ]
    cand_url_dup = _rank_item("改了个标题但同URL", url="https://EXAMPLE.com/a#top", summary="新文案")
    assert is_duplicate_candidate(cand_url_dup, q) is True
    cand_title_dup = _rank_item("旧闻Ｂ！", summary="另一个文案")
    assert is_duplicate_candidate(cand_title_dup, q) is True
    assert normalize_title(" 央行：开展 2000亿元 MLF 操作！ ") == normalize_title("央行开展2000亿元MLF操作")


def test_local_news_ids_never_dedup_across_issues():
    # Both issues use identical local ids ("n1", "001", "n_abc") but different stories & URLs.
    old_issue = _issue_data("2026-12-24", "evening", [_rank_item("旧政策新闻标题", url="https://example.com/old")])
    old_issue["news_rank"]["items"][0]["ids"] = ["n1"]
    new_issue = _issue_data("2026-12-28", "morning", [_rank_item("完全不同的事件进展新闻", url="https://example.com/new")])
    new_issue["news_rank"]["items"][0]["ids"] = ["n1"]
    old_issue2 = _issue_data("2026-12-24", "evening", [dict(old_issue["news_rank"]["items"][0], ids=["001"])])
    new_issue2 = _issue_data("2026-12-28", "morning", [dict(new_issue["news_rank"]["items"][0], ids=["001"])])
    out = build_recent_news_items(
        new_issue2,
        [("2026-12-24", "evening", old_issue2), ("2026-12-28", "morning", new_issue2)],
    )
    assert [it["headline"] for it in out] == ["完全不同的事件进展新闻", "旧政策新闻标题"]


def test_fuzzy_positive_and_negative_pairs():
    assert titles_similar("央行25日开展2000亿元MLF操作", "央行开展2000亿元MLF操作") is True
    assert titles_similar("央行开展2000亿元MLF操作", "央行明日将开展2000亿元MLF操作") is True
    assert titles_similar("工业软件加速突破 赋能新型工业化", "工业软件加速突破，赋能新型工业化发展") is True

    # Different figures or distinct Latin indicators must NOT be merged.
    assert titles_similar("前11月规上工业企业利润同比增长14.8%", "前10月规上工业企业利润同比增长15.2%") is False
    assert titles_similar("国家统计局发布11月CPI数据", "国家统计局发布11月PPI数据") is False
    assert titles_similar("半导体板块集体走强多股涨停", "光伏板块午后拉升多股上涨") is False


def test_duplicate_hit_keeps_old_text_and_position():
    old_item = _rank_item("央行25日开展2000亿元MLF操作", rank=1, url=None, summary="旧摘要原文")
    other_old = _rank_item("另一条完全无关的历史政策要闻标题", rank=2, summary="其他摘要")
    old_issue = _issue_data("2026-12-24", "evening", [old_item, other_old])
    dup_newer = _rank_item("央行开展2000亿元MLF操作", rank=2, summary="新写的摘要不应覆盖")
    fresh_new = _rank_item("今日全新的独立行业重大事件", rank=1, summary="新事件摘要")
    new_issue = _issue_data("2026-12-28", "morning", [fresh_new, dup_newer])

    out = build_recent_news_items(
        new_issue,
        [("2026-12-24", "evening", old_issue), ("2026-12-28", "morning", new_issue)],
    )
    headlines = [it["headline"] for it in out]
    # Fresh item from 12/28 at front, original old item stays in place after it (not overwritten, not topped),
    # other_old follows. dup_newer skipped.
    assert headlines == [
        "今日全新的独立行业重大事件",
        "央行25日开展2000亿元MLF操作",
        "另一条完全无关的历史政策要闻标题",
    ]
    assert out[1]["summary"] == "旧摘要原文"
    assert out[1]["date_label"] == "12/24"


# ---------------------------------------------------------------------------
# 4. Disk scan safety + render integration (fail states, MM/DD labels, no schema writes)
# ---------------------------------------------------------------------------


def test_scan_issue_entries_path_safety(tmp_path):
    pub = tmp_path / "public"
    _write_issue(pub, "2026-12-28", "morning", _issue_data("2026-12-28", "morning", [_rank_item("有效要闻")]))
    # Invalid date path and invalid edition must be skipped.
    bad_date = pub / "issues" / "2026" / "13" / "99" / "morning" / "data.json"
    bad_date.parent.mkdir(parents=True)
    bad_date.write_text(json.dumps(_issue_data("2026-12-28", "morning", [_rank_item("非法日期目录")])), encoding="utf-8")
    bad_ed = pub / "issues" / "2026" / "12" / "28" / "noon" / "data.json"
    bad_ed.parent.mkdir(parents=True)
    bad_ed.write_text(json.dumps(_issue_data("2026-12-28", "morning", [_rank_item("非法期次")])), encoding="utf-8")
    broken = pub / "issues" / "2026" / "12" / "27" / "single" / "data.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{broken json", encoding="utf-8")

    entries = scan_issue_entries(pub)
    assert [(d, ed) for d, ed, _ in entries] == [("2026-12-28", "morning")]


def _render_current(public_dir: Path, current: dict, cfg: dict, tmp_path: Path) -> str:
    current["meta"]["content_hash"] = compute_data_hash(current)
    dp = tmp_path / "input.json"
    dp.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
    code, _ = render_site(data_path=dp, public_dir=public_dir, content_dir=tmp_path / "content", cfg=cfg)
    assert code == 0
    return (public_dir / "index.html").read_text(encoding="utf-8")


def test_render_fail_keeps_old_queue_and_both_banners(tmp_path, sample_data, cfg):
    pub = tmp_path / "public"
    # Persisted older issues on disk with real schema-compliant sample data.
    hist1 = copy.deepcopy(sample_data)
    hist1["meta"]["issue_date"] = "2026-12-24"
    hist1["meta"]["edition"] = "evening"
    hist1["meta"]["issue_id"] = "2026-12-24.evening"
    hist1["news_rank"] = _issue_data("2026-12-24", "evening", [
        _rank_item("历史要闻甲", rank=1, url="https://example.com/ha"),
        _rank_item("历史要闻乙", rank=2),
    ])["news_rank"]
    _write_issue(pub, "2026-12-24", "evening", hist1)

    cur = copy.deepcopy(sample_data)
    cur["meta"]["issue_date"] = "2026-12-28"
    cur["meta"]["edition"] = "morning"
    cur["meta"]["issue_id"] = "2026-12-28.morning"
    cur["news_rank"] = {
        "items": [], "count": 0, "mode": "failed", "status": "error",
        "llm_available": False, "fallback_reason": "timeout", "model": "sensenova-6.9-flash",
    }
    cur["news_rank_ids"] = []

    html = _render_current(pub, cur, cfg, tmp_path)
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert 'class="llm-fail-banner"' in html
    assert 'class="nr-fail-box"' in nr_sec
    assert "本期未更新" in nr_sec and "列表本期未更新" in nr_sec
    assert nr_sec.count('<article class="nr-card"') == 2
    assert "历史要闻甲" in nr_sec and "历史要闻乙" in nr_sec
    assert "算法初筛" not in nr_sec
    assert "nr-empty" not in nr_sec and "近期无重大基本面要闻" not in nr_sec
    # Issue ordering within cards: 12/24 labels only, no edition names inside .nr-meta or cards.
    for meta_block in nr_sec.split('<div class="nr-meta">')[1:]:
        meta_html = meta_block.split("</div>", 1)[0]
        assert "12/24" in meta_html
        assert "早刊" not in meta_html and "晚刊" not in meta_html and "合刊" not in meta_html

    # And empty-window failure: banners stay, no cards AND no misleading empty-success box.
    pub2 = tmp_path / "public_empty"
    cur2 = copy.deepcopy(cur)
    html2 = _render_current(pub2, cur2, cfg, tmp_path)
    nr_sec2 = html2.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert 'class="llm-fail-banner"' in html2
    assert 'class="nr-fail-box"' in nr_sec2
    assert '<article class="nr-card"' not in nr_sec2
    assert "nr-empty" not in nr_sec2 and "近期无重大基本面要闻" not in nr_sec2

    # status == "error" alone also triggers failure.
    assert build_news_rank_fail({"news_rank": {"mode": "llm", "status": "error", "llm_available": True, "fallback_reason": "timeout"}})["failed"] is True


def test_render_empty_success_shows_recent_empty_state(tmp_path, sample_data, cfg):
    cur = copy.deepcopy(sample_data)
    cur["meta"]["issue_date"] = "2026-12-28"
    cur["meta"]["edition"] = "morning"
    cur["meta"]["issue_id"] = "2026-12-28.morning"
    cur["news_rank"] = {
        "items": [], "count": 0, "mode": "llm", "status": "empty",
        "llm_available": True, "model": "sensenova-6.9-flash",
    }
    cur["news_rank_ids"] = []
    html = _render_current(tmp_path / "pub", cur, cfg, tmp_path)
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert 'id="nr-title">近期要闻</h2>' in nr_sec
    assert "今日要闻" not in html
    assert "近期无重大基本面要闻" in nr_sec
    assert 'class="llm-fail-banner"' not in html and "nr-fail-box" not in nr_sec
    assert "算法初筛" not in nr_sec


def test_homepage_only_leaves_issues_and_latest_untouched(tmp_path, sample_data, cfg):
    pub = tmp_path / "public"
    old = copy.deepcopy(sample_data)
    old["meta"]["issue_date"] = "2026-12-24"
    old["meta"]["edition"] = "evening"
    old["meta"]["issue_id"] = "2026-12-24.evening"
    old["news_rank"] = _issue_data("2026-12-24", "evening", [_rank_item("12月24日要闻")])["news_rank"]
    _write_issue(pub, "2026-12-24", "evening", old)
    # Write an old index.html inside the issue dir with sentinel bytes to prove it isn't touched.
    issue_html = pub / "issues" / "2026" / "12" / "24" / "evening" / "index.html"
    issue_html.write_text("SENTINEL_OLD_HTML", encoding="utf-8")
    latest_path = pub / "data" / "latest.json"
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    latest_path.write_text('{"sentinel": true}', encoding="utf-8")

    before_data = (pub / "issues" / "2026" / "12" / "24" / "evening" / "data.json").read_bytes()
    cur = copy.deepcopy(sample_data)
    cur["meta"]["issue_date"] = "2026-12-28"
    cur["meta"]["edition"] = "morning"
    cur["meta"]["issue_id"] = "2026-12-28.morning"
    cur["news_rank"] = _issue_data("2026-12-28", "morning", [
        _rank_item("12月28日要闻一", rank=1, score=61),
        _rank_item("12月28日要闻二", rank=2, score=60),
    ])["news_rank"]
    cur["meta"]["content_hash"] = compute_data_hash(cur)
    dp = tmp_path / "cur.json"
    dp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")

    code, _ = render_site(data_path=dp, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg, homepage_only=True)
    assert code == 0
    assert (pub / "issues" / "2026" / "12" / "24" / "evening" / "data.json").read_bytes() == before_data
    assert issue_html.read_text(encoding="utf-8") == "SENTINEL_OLD_HTML"
    assert latest_path.read_text(encoding="utf-8") == '{"sentinel": true}'

    html = (pub / "index.html").read_text(encoding="utf-8")
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert "近期要闻" in nr_sec and "今日要闻" not in html
    assert "12月28日要闻一" in nr_sec and "12月28日要闻二" in nr_sec and "12月24日要闻" in nr_sec
    assert nr_sec.index("12月28日要闻二") < nr_sec.index("12月24日要闻")
    for meta_block in nr_sec.split('<div class="nr-meta">')[1:]:
        meta_html = meta_block.split("</div>", 1)[0]
        assert ("12/28" in meta_html) or ("12/24" in meta_html)
        assert "早刊" not in meta_html and "晚刊" not in meta_html and "合刊" not in meta_html
    assert "算法初筛" not in nr_sec
    assert "data-label" not in (json.loads(before_data)["news_rank"]["items"][0])


def test_real_repo_public_data_json_untouched_by_tests():
    # Guard: our feature itself never writes into repo public/issues.
    import subprocess
    out = subprocess.run(["git", "status", "--porcelain", "--", "public/issues"], cwd=ROOT, capture_output=True, text=True)
    assert out.stdout.strip() == ""
