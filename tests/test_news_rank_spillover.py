"""Tests for the industry-spillover rubric, min_items=0 boundary and queue requalification."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from tools.lib.config import ConfigError, load_config, validate_config
from tools.lib.io_utils import compute_data_hash
from tools.lib.news_signals import rule_score
from tools.rank_news import rank_news_data
from tools.requalify_news import reevaluate_issue_data, requalify_public_queue
from tools.render import render_site

ROOT = Path(__file__).resolve().parents[1]
TEST_KEY_ENV = "SPILLOVER_TEST_KEY"


def _news(title: str, *, cat: str = "policy", source: str = "央行", _id: str = "n1") -> dict:
    return {
        "title": title,
        "raw": title,
        "source": source,
        "published_at": "2026-12-29T08:00:00+08:00",
        "id": _id,
        "tags": [],
        "cat": cat,
    }


def _data(items: list[dict], *, issue_date: str = "2026-12-29", edition: str = "morning") -> dict:
    news = {"policy": [], "macro": [], "company": [], "flash": []}
    for it in items:
        cat = it.get("cat", "company")
        news[cat].append({k: v for k, v in it.items() if k != "cat"})
    news["counts"] = {c: len(news[c]) for c in ("policy", "macro", "company", "flash")}
    news["counts"]["total"] = sum(news["counts"][c] for c in ("policy", "macro", "company", "flash"))
    news["status"] = "ok"
    return {
        "meta": {
            "issue_id": f"{issue_date}.{edition}",
            "issue_date": issue_date,
            "edition": edition,
            "slot": edition,
        },
        "overview": {},
        "a_share": {},
        "news": news,
    }


def _cfg_with_test_key(monkeypatch) -> dict:
    cfg = load_config(ROOT / "config.yaml")
    cfg["llm"]["api_key_env"] = TEST_KEY_ENV
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    return cfg


def test_config_allows_min_items_zero_and_rejects_out_of_range():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg["news_rank"]["min_items"] == 0
    validate_config(copy.deepcopy(cfg))

    for patch in ({"min_items": -1}, {"min_items": True}, {"min_items": 11}, {"max_items": 21}):
        bad = copy.deepcopy(cfg)
        bad["news_rank"].update(patch)
        with pytest.raises(ConfigError):
            validate_config(bad)


def test_min_items_zero_normal_empty_result_not_fallback(monkeypatch):
    cfg = _cfg_with_test_key(monkeypatch)
    data = _data([_news("央行开展2000亿元MLF操作")])
    # LLM succeeds but scores below threshold 70: min_items=0 must return a normal empty result.
    payload = {"items": [{
        "cluster_id": 0, "score": 30, "category": "基本面", "scope": "市场",
        "direction": "中性", "affected_sectors": [], "headline": "央行开展2000亿元MLF操作",
        "summary": "央行开展2000亿元MLF操作。", "key_numbers": ["2000亿元"],
        "importance_reason": "低于阈值测试",
    }]}
    nr, _ = rank_news_data(
        data, cfg, llm_caller=lambda p, c: json.dumps(payload, ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["mode"] == "llm"
    assert nr["status"] == "empty"
    assert nr["llm_available"] is True
    assert nr["items"] == [] and nr["count"] == 0


def test_min_items_zero_llm_failure_still_failed_and_old_queue_kept(tmp_path, sample_data, monkeypatch):
    cfg = _cfg_with_test_key(monkeypatch)
    data = _data([_news("央行开展2000亿元MLF操作")])

    def boom(prompt, llm_cfg):
        raise TimeoutError("read timed out")

    nr, _ = rank_news_data(data, cfg, llm_caller=boom, history=[], write_log=False)
    assert nr["mode"] == "failed"
    assert nr["status"] == "error"
    assert nr["llm_available"] is False
    assert nr["items"] == [] and nr["count"] == 0

    # Persisted old queue is still rendered with the failure banner (never treated as empty success).
    pub = tmp_path / "public"
    old = copy.deepcopy(sample_data)
    old["meta"]["issue_date"] = "2026-12-24"
    old["meta"]["edition"] = "evening"
    old["meta"]["issue_id"] = "2026-12-24.evening"
    old["meta"]["content_hash"] = compute_data_hash(old)
    old["news_rank"] = {
        "items": [{
            "rank": 1, "category": "基本面", "headline": "历史留存要闻",
            "summary": "历史摘要", "reason": "历史理由", "score": 88,
            "ids": [], "sectors": [], "sources": ["测试来源"],
            "direction": "中性", "key_numbers": [],
        }],
        "count": 1, "mode": "llm", "status": "ok", "llm_available": True,
    }
    old_path = pub / "issues" / "2026" / "12" / "24" / "evening" / "data.json"
    old_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")

    cur = copy.deepcopy(sample_data)
    cur["meta"]["issue_date"] = "2026-12-28"
    cur["meta"]["edition"] = "morning"
    cur["meta"]["issue_id"] = "2026-12-28.morning"
    cur["news_rank"] = nr
    cur["news_rank_ids"] = []
    cur["meta"]["content_hash"] = compute_data_hash(cur)
    inp = tmp_path / "cur.json"
    inp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    code, _ = render_site(
        data_path=inp, public_dir=pub, content_dir=tmp_path / "content", cfg=cfg,
    )
    assert code == 0
    html = (pub / "index.html").read_text(encoding="utf-8")
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert 'class="nr-fail-box"' in nr_sec
    assert "历史留存要闻" in nr_sec
    assert "近期无重大基本面要闻" not in nr_sec


def _issue_with_items(items: list[dict]) -> dict:
    data = {
        "meta": {
            "issue_date": "2026-12-29", "edition": "morning",
            "issue_id": "2026-12-29.morning",
        },
        "news_rank": {
            "items": items, "count": len(items), "mode": "llm",
            "status": "ok", "llm_available": True,
        },
        "news_rank_ids": [str(nid) for it in items for nid in (it.get("ids") or [])],
    }
    data["meta"]["content_hash"] = compute_data_hash(data)
    return data


def _rank_item(headline: str, summary: str, *, rank: int, ids: list[str], source: str) -> dict:
    return {
        "rank": rank, "category": "基本面", "headline": headline,
        "summary": summary, "reason": "旧理由", "score": 58,
        "ids": ids, "sectors": [], "sources": [source],
        "direction": "中性", "key_numbers": [],
    }


def _fake_caller(score_by_headline: dict[str, int], reason_by_headline: dict[str, str]):
    def call(prompt: str, _cfg: dict) -> str:
        payload = json.loads(prompt.rsplit("候选事件：\n", 1)[1])
        out = []
        for cand in payload:
            title = cand["title"]
            out.append({
                "cluster_id": cand["cluster_id"],
                "score": score_by_headline[title],
                "category": "基本面", "scope": "行业", "direction": "中性",
                "affected_sectors": ["银行"], "headline": title,
                "summary": cand["text"], "key_numbers": [],
                "importance_reason": reason_by_headline.get(title, "新理由"),
            })
        return json.dumps({"items": out}, ensure_ascii=False)
    return call


def test_requalify_drops_below_70_and_keeps_above_with_updated_score_and_reason():
    keep = _rank_item(
        "央行开展2000亿元MLF操作", "央行开展2000亿元MLF操作，保持流动性充裕。",
        rank=1, ids=["k1"], source="央行",
    )
    drop = _rank_item(
        "某公司获国资要约收购1.07亿股", "某公司获国资要约收购1.07亿股。",
        rank=2, ids=["d1"], source="中国证券报",
    )
    data = _issue_with_items([keep, drop])
    cfg = load_config(ROOT / "config.yaml")
    new_reason = "全市场流动性投放，影响银行体系与资金面。"
    caller = _fake_caller(
        {"央行开展2000亿元MLF操作": 80, "某公司获国资要约收购1.07亿股": 20},
        {"央行开展2000亿元MLF操作": new_reason, "某公司获国资要约收购1.07亿股": "单一公司股权变化"},
    )
    updated, summary = reevaluate_issue_data(data, cfg=cfg, llm_caller=caller)
    assert summary["before"] == 2 and summary["after"] == 1
    assert [x["headline"] for x in summary["kept"]] == ["央行开展2000亿元MLF操作"]
    assert [x["headline"] for x in summary["dropped"]] == ["某公司获国资要约收购1.07亿股"]

    items = updated["news_rank"]["items"]
    assert len(items) == 1
    assert items[0]["headline"] == "央行开展2000亿元MLF操作"
    assert items[0]["rank"] == 1
    assert items[0]["reason"] == new_reason
    think = rule_score({"title": keep["headline"], "raw": keep["summary"], "sources": ["央行"]})["score"]
    assert items[0]["score"] == int(round(0.9 * 80 + 0.1 * think))
    assert updated["news_rank"]["count"] == 1
    assert updated["news_rank"]["status"] == "ok"
    assert updated["news_rank_ids"] == ["k1"]
    assert updated["meta"]["content_hash"] == compute_data_hash(updated)
    # Input data is untouched.
    assert len(data["news_rank"]["items"]) == 2


def test_requalify_all_dropped_is_normal_empty_not_failed():
    drop = _rank_item("某地国资拟要约收购某非龙头公司", "单一公司股权结构变化。", rank=1, ids=["d1"], source="中国证券报")
    data = _issue_with_items([drop])
    cfg = load_config(ROOT / "config.yaml")
    caller = _fake_caller({"某地国资拟要约收购某非龙头公司": 20}, {})
    updated, summary = reevaluate_issue_data(data, cfg=cfg, llm_caller=caller)
    assert summary["after"] == 0
    assert updated["news_rank"]["items"] == []
    assert updated["news_rank"]["count"] == 0
    assert updated["news_rank"]["status"] == "empty"
    assert updated["news_rank"]["mode"] == "llm"
    assert updated["news_rank"]["llm_available"] is True
    assert updated["news_rank_ids"] == []


def test_requalify_failure_aborts_before_any_file_write(tmp_path):
    pub = tmp_path / "public"
    data = _issue_with_items([
        _rank_item("央行开展2000亿元MLF操作", "央行开展2000亿元MLF操作。", rank=1, ids=["k1"], source="央行")
    ])
    path = pub / "issues" / "2026" / "12" / "29" / "morning" / "data.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False)
    path.write_text(raw, encoding="utf-8")
    cfg = load_config(ROOT / "config.yaml")

    def boom(prompt, llm_cfg):
        raise RuntimeError("bad_json")

    with pytest.raises(RuntimeError, match="bad_json"):
        requalify_public_queue(pub, cfg=cfg, llm_caller=boom, apply=True)
    assert path.read_text(encoding="utf-8") == raw


def test_requalify_public_queue_apply_writes_cleaned_issue(tmp_path):
    pub = tmp_path / "public"
    data = _issue_with_items([
        _rank_item("央行开展2000亿元MLF操作", "央行开展2000亿元MLF操作。", rank=1, ids=["k1"], source="央行"),
        _rank_item("某地国资拟要约收购某非龙头公司", "单一公司股权结构变化。", rank=2, ids=["d1"], source="中国证券报"),
    ])
    path = pub / "issues" / "2026" / "12" / "29" / "morning" / "data.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cfg = load_config(ROOT / "config.yaml")
    caller = _fake_caller(
        {"央行开展2000亿元MLF操作": 80, "某地国资拟要约收购某非龙头公司": 20}, {}
    )
    report = requalify_public_queue(pub, cfg=cfg, llm_caller=caller, apply=True)
    assert report["applied"] is True and report["total_before"] == 2 and report["total_after"] == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert [it["headline"] for it in saved["news_rank"]["items"]] == ["央行开展2000亿元MLF操作"]
