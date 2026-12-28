"""Fail-state webpage banner + data.json validity for 近期要闻 LLM failure (no fallback)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from tools.lib.io_utils import compute_data_hash
from tools.lib.validate_core import validate_data, validate_site
from tools.render import build_news_rank_fail, render_site

SECRET = "sk-sensenova-DO-NOT-LEAK-987654321"


def _render_data(tmp_path: Path, d: dict, cfg: dict):
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    code, _ = render_site(
        data_path=df,
        public_dir=tmp_path / "public",
        content_dir=tmp_path / "content",
        cfg=cfg,
    )
    assert code == 0
    assert validate_site(tmp_path / "public") == []
    html = (tmp_path / "public" / "index.html").read_text(encoding="utf-8")
    dstr = d["meta"]["issue_date"]
    saved = json.loads(
        (tmp_path / "public" / "issues" / dstr[:4] / dstr[5:7] / dstr[8:10]
         / d["meta"]["edition"] / "data.json").read_text(encoding="utf-8")
    )
    return html, saved


def _failed_news_rank(reason: str = "missing_api_key") -> dict:
    return {
        "items": [],
        "generated_at": "2025-06-13T17:30:00+08:00",
        "count": 0,
        "mode": "failed",
        "llm_available": False,
        "status": "error",
        "fallback_reason": reason,
        "error": f"redacted detail ({reason})",
        "model": "sensenova-6.9-flash",
        "provider": "openai_compatible",
        "base_url": "https://token.sensenova.cn/v1",
    }


def test_llm_fail_state_valid_and_banner_rendered(tmp_path, sample_data, cfg):
    d = copy.deepcopy(sample_data)
    d["news_rank"] = _failed_news_rank("missing_api_key")
    d["news_rank_ids"] = []
    # Even if a raw error field accidentally held a key, the webpage must not show it.
    d["news_rank"]["error"] = f"boom key={SECRET}"
    d["meta"]["content_hash"] = compute_data_hash(d)
    assert validate_data(d) == []

    html, saved = _render_data(tmp_path, d, cfg)
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]

    # Top-of-page banner + in-section banner/tag, all with alert semantics.
    assert 'class="llm-fail-banner"' in html
    assert 'class="nr-fail-box"' in nr_sec
    assert 'class="nr-fail-tag"' in nr_sec
    assert html.count("LLM 生成失败") >= 3
    assert "missing_api_key" in nr_sec
    assert 'role="alert"' in nr_sec
    # Never fall back to fake/truncated snippets or misleading empty-success copy.
    assert '<article class="nr-card"' not in nr_sec
    assert "近期无重大基本面要闻" not in nr_sec
    assert "算法初筛" not in nr_sec
    # Secret only existed in `error` (never rendered).
    assert SECRET not in html
    # Persisted data.json stays structurally valid and keeps explicit failure metadata.
    assert validate_data(saved) == []
    assert saved["news_rank"]["mode"] == "failed"
    assert saved["news_rank"]["llm_available"] is False
    assert saved["news_rank"]["items"] == []


def test_http_timeout_and_bad_json_fail_reasons_render(tmp_path, sample_data, cfg):
    for reason in ("http_503", "timeout", "bad_json", "empty_response"):
        d = copy.deepcopy(sample_data)
        d["news_rank"] = _failed_news_rank(reason)
        d["meta"]["content_hash"] = compute_data_hash(d)
        html, _ = _render_data(tmp_path, d, cfg)
        assert 'class="llm-fail-banner"' in html
        assert reason in html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]


def test_llm_success_renders_normally_without_fail_banner(tmp_path, sample_data, cfg):
    d = copy.deepcopy(sample_data)
    flash = d["news"]["flash"][0]
    d["news_rank"] = {
        "items": [{
            "rank": 1, "category": "基本面", "headline": "测试要闻标题",
            "summary": "这是真实 LLM 生成的摘要。", "reason": "重要性说明",
            "score": 88, "ids": [flash["id"]], "sources": ["测试来源"],
            "direction": "中性", "key_numbers": [], "sectors": [],
        }],
        "generated_at": "2025-06-13T17:30:00+08:00",
        "count": 1,
        "mode": "llm",
        "llm_available": True,
        "status": "ok",
        "model": "sensenova-6.9-flash",
        "provider": "openai_compatible",
        "base_url": "https://token.sensenova.cn/v1",
    }
    d["news_rank_ids"] = [flash["id"]]
    d["meta"]["content_hash"] = compute_data_hash(d)
    assert validate_data(d) == []

    html, _ = _render_data(tmp_path, d, cfg)
    nr_sec = html.split('id="news-rank"', 1)[1].split('id="watch"', 1)[0]
    assert 'class="llm-fail-banner"' not in html
    assert 'class="nr-fail-box"' not in nr_sec
    assert "LLM 生成失败" not in html
    assert '<article class="nr-card"' in nr_sec
    assert "测试要闻标题" in nr_sec


def test_build_news_rank_fail_sanitizes_reason_token():
    res = build_news_rank_fail({
        "news_rank": {
            "mode": "failed",
            "llm_available": False,
            "fallback_reason": f"http_401 <script>alert('{SECRET}')</script>\nTraceback:",
            "error": f"api_key={SECRET}",
        }
    })
    assert res["failed"] is True
    assert res["reason"] == "llm_error"
    assert SECRET not in res["reason"]


def test_llm_unavailable_flag_without_failed_mode_still_shows_banner(tmp_path, sample_data, cfg):
    d = copy.deepcopy(sample_data)
    d["news_rank"] = _failed_news_rank("timeout")
    d["news_rank"]["mode"] = "llm"
    d["news_rank"]["llm_available"] = False
    d["meta"]["content_hash"] = compute_data_hash(d)
    html, _ = _render_data(tmp_path, d, cfg)
    assert 'class="llm-fail-banner"' in html
