"""Offline regression tests for full-review findings (Slice E).

Covers: R-P1-01 (wire-url XSS), R-P2-18 / R-P2-17 (malformed LLM envelope),
R-P2-18 / R-P2-16 (429 Retry-After + exhaustion, non-finite score / bad cluster_id),
R-P1-14 (affected_sectors type normalization), R-P1-12 (NaN/Infinity).
All imports of mutable tools modules are lazy inside tests; no network or real .env.
"""
from __future__ import annotations

import copy
import email.message
import io
import json
import math
import urllib.error
import urllib.request

import pytest

KEY_ENV = "SLICE_E_TEST_LLM_KEY"
DUMMY_KEY = "sk-dummy-offline-test-key-00000000"


def _llm_cfg() -> dict:
    return {
        "provider": "openai_compatible",
        "base_url": "https://token.sensenova.cn/v1",
        "api_key_env": KEY_ENV,
        "model": "sensenova-6.9-flash",
        "temperature": 0.2,
        "timeout_sec": 60,
    }


class _FakeResp:
    def __init__(self, payload) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self) -> bytes:
        return self._raw


def _http_429(retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "https://token.sensenova.cn/v1/chat/completions",
        429,
        "Too Many Requests",
        headers,
        io.BytesIO(b'{"error":{"code":"rate_limit"}}'),
    )


@pytest.fixture(autouse=True)
def _stub_llm_connect_probe(monkeypatch):
    import tools.rank_news as rn

    monkeypatch.setattr(rn, "_probe_endpoint", lambda *_args, **_kwargs: None)


# ---------------------------------------------------------------------------
# a) wire-url XSS (R-P1-01)
# ---------------------------------------------------------------------------
def test_wire_url_javascript_rejected_by_validate_data(sample_data):
    from tools.lib.validate_core import validate_data

    bad = copy.deepcopy(sample_data)
    bad["news"]["flash"][0]["url"] = "javascript:alert(1)"
    errs = validate_data(bad)
    assert errs


def test_wire_url_javascript_rejected_by_validate_report(sample_data, cfg):
    from tools.lib.validate_core import validate_report
    from tools.render import build_report_from_data

    d = copy.deepcopy(sample_data)
    d["news"]["flash"][0]["url"] = "javascript:alert(1)"
    report = build_report_from_data(d, cfg)
    built_urls = [
        it.get("url")
        for b in report["blocks"]
        if b["type"] == "news_group"
        for it in (b.get("items") or [])
    ]
    assert all(u is None or u.startswith(("http://", "https://")) for u in built_urls)

    # Directly injected non-http url on a report item must be rejected by validate_report.
    clean = build_report_from_data(sample_data, cfg)
    ng = next(b for b in clean["blocks"] if b["type"] == "news_group" and b["items"])
    ng["items"][0]["url"] = "javascript:alert(1)"
    assert validate_report(clean)


def test_render_site_does_not_emit_javascript_wire_href(tmp_path, sample_data, cfg):
    from tools.render import render_site

    d = copy.deepcopy(sample_data)
    d["news"]["flash"][0]["url"] = "javascript:alert(1)"
    data_path = tmp_path / "data.json"
    data_path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    public_dir = tmp_path / "public"

    code, _ = render_site(
        data_path=data_path,
        public_dir=public_dir,
        content_dir=tmp_path / "content",
        cfg=cfg,
    )
    assert code == 41
    index_file = public_dir / "index.html"
    if index_file.exists():
        low = index_file.read_text(encoding="utf-8").lower()
        assert 'href="javascript:' not in low
        assert "href='javascript:" not in low


# ---------------------------------------------------------------------------
# b) Malformed LLM envelope (R-P2-18, R-P2-17)
# ---------------------------------------------------------------------------
def test_parse_llm_json_strips_think_and_handles_outer_braces():
    from tools.rank_news import _parse_llm_json

    think_wrapped = '<think>分析过程 {"draft": 1}</think>\n{"items":[{"cluster_id":2,"score":80}]}'
    parsed = _parse_llm_json(think_wrapped)
    assert isinstance(parsed, list) and len(parsed) == 1
    assert parsed[0]["cluster_id"] == 2

    prose = '以下是结果：{"items":[{"cluster_id":3,"score":70}]} 尾部备注 {非JSON'
    parsed2 = _parse_llm_json(prose)
    assert isinstance(parsed2, list) and len(parsed2) == 1
    assert parsed2[0]["cluster_id"] == 3


@pytest.mark.parametrize(
    "body",
    [
        {"message": None},
        {"choices": [{"message": None}]},
        {"choices": [{"message": "not-a-dict"}]},
        [1, 2, 3],
        "just-a-string",
        None,
    ],
    ids=["message_null", "msg_field_null", "msg_string", "list_body", "str_body", "null_body"],
)
def test_http_chat_malformed_envelopes_no_attribute_error(monkeypatch, body):
    import tools.rank_news as rn

    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr(rn, "_DOTENV_LOADED", True)
    monkeypatch.setattr(rn.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResp(body),
    )
    with pytest.raises((RuntimeError, ValueError, KeyError)) as exc_info:
        rn.http_chat("hi", _llm_cfg())
    assert not isinstance(exc_info.value, AttributeError)


def test_rank_news_data_malformed_llm_output_explicit_failure(sample_data, cfg, monkeypatch):
    from tools.rank_news import rank_news_data

    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr("tools.rank_news._DOTENV_LOADED", True)
    c2 = copy.deepcopy(cfg)
    c2["llm"] = _llm_cfg()
    c2["news_rank"]["use_llm"] = "llm"

    nr, _ = rank_news_data(
        sample_data, c2, llm_caller=lambda _p, _c: "not json at all {broken", write_log=False
    )
    assert nr["mode"] == "failed"
    assert nr["status"] == "error"
    assert nr["items"] == []
    assert nr.get("fallback_reason") == "bad_json"


# ---------------------------------------------------------------------------
# c) 429 exhaustion & Retry-After (R-P2-18, R-P2-16), affected_sectors (R-P1-14)
# ---------------------------------------------------------------------------
def test_http_chat_429_respects_retry_after_and_exhausts(monkeypatch):
    import tools.rank_news as rn

    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr(rn, "_DOTENV_LOADED", True)
    sleeps: list[float] = []
    calls = {"n": 0}
    monkeypatch.setattr(rn.time, "sleep", lambda s: sleeps.append(float(s)))

    def always_429(req, timeout=None):
        calls["n"] += 1
        raise _http_429("4")

    monkeypatch.setattr(urllib.request, "urlopen", always_429)
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        rn.http_chat("hi", _llm_cfg())
    assert exc_info.value.code == 429
    assert calls["n"] >= 2
    assert len(sleeps) == calls["n"] - 1
    # Retry-After: 4 must be honored (default first backoff is 2s).
    assert sleeps[0] >= 4.0
    assert sleeps[0] <= 60.0


def test_rank_news_data_429_exhaustion_returns_failed_mode(sample_data, cfg, monkeypatch):
    from tools.rank_news import rank_news_data

    c2 = copy.deepcopy(cfg)
    c2["llm"] = _llm_cfg()
    c2["news_rank"]["use_llm"] = "llm"
    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr("tools.rank_news._DOTENV_LOADED", True)
    sleeps: list[float] = []
    monkeypatch.setattr("tools.rank_news.time.sleep", lambda s: sleeps.append(float(s)))

    def always_429(req, timeout=None):
        raise _http_429("2")

    monkeypatch.setattr(urllib.request, "urlopen", always_429)
    nr, _ = rank_news_data(sample_data, c2, write_log=False)
    assert nr["mode"] == "failed"
    assert nr["status"] == "error"
    assert nr["items"] == []
    assert nr["count"] == 0
    assert nr["llm_available"] is False
    assert nr.get("fallback_reason") == "http_429"
    assert sleeps and sleeps[0] >= 2.0


def _llm_item_for(cluster_id, score, **extra) -> dict:
    base = {
        "cluster_id": cluster_id,
        "score": score,
        "category": "基本面",
        "scope": "行业",
        "direction": "中性",
        "affected_sectors": [],
        "headline": "行业政策重要进展",
        "summary": "行业政策出现重要进展，市场关注后续落地。",
        "key_numbers": [],
        "importance_reason": "政策影响较大",
    }
    base.update(extra)
    return base


def test_rank_news_data_non_finite_score_skipped_without_crash(sample_data, cfg, monkeypatch):
    from tools.rank_news import build_candidates, rank_news_data

    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr("tools.rank_news._DOTENV_LOADED", True)
    c2 = copy.deepcopy(cfg)
    c2["llm"] = _llm_cfg()
    c2["news_rank"]["use_llm"] = "llm"
    c2["news_rank"]["min_items"] = 1
    c2["news_rank"]["score_threshold"] = 30

    cands, _ = build_candidates(sample_data)
    assert len(cands) >= 4
    payload = json.dumps(
        {
            "items": [
                _llm_item_for(cands[2]["cluster_id"], float("inf"), headline="无穷分条目"),
                _llm_item_for(cands[3]["cluster_id"], 90),
            ]
        }
    )
    nr, _ = rank_news_data(sample_data, c2, llm_caller=lambda _p, _c: payload, write_log=False)
    assert nr["mode"] == "llm"
    assert all(math.isfinite(it["score"]) for it in nr["items"])
    assert all(it["headline"] != "无穷分条目" for it in nr["items"])


def test_rank_news_data_bool_cluster_id_not_mapped(sample_data, cfg, monkeypatch):
    from tools.rank_news import rank_news_data

    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr("tools.rank_news._DOTENV_LOADED", True)
    c2 = copy.deepcopy(cfg)
    c2["llm"] = _llm_cfg()
    c2["news_rank"]["use_llm"] = "llm"
    c2["news_rank"]["min_items"] = 1

    # True would coerce to cluster_id 1 under bare int(); must be rejected.
    payload = json.dumps({"items": [_llm_item_for(True, 99)]})
    nr, _ = rank_news_data(sample_data, c2, llm_caller=lambda _p, _c: payload, write_log=False)
    assert nr["items"] == []
    assert nr["count"] == 0


@pytest.mark.parametrize("bad_sectors", ["半导体", 123, {"x": 1}], ids=["str", "int", "dict"])
def test_select_items_handles_malformed_affected_sectors(cfg, bad_sectors):
    from tools.rank_news import select_items

    scored = [
        {
            "cluster": {"cluster_id": 0, "title": "甲公司公告", "s_rule": 90, "ids": [], "sources": []},
            "item": {"category": "基本面", "headline": "甲公司动态", "affected_sectors": bad_sectors},
            "s_llm": 90,
        }
    ]
    selected, decisions = select_items(scored, cfg=cfg, sectors=["半导体"], alias_map={})
    assert isinstance(selected, list) and isinstance(decisions, list)


def test_select_items_string_sector_not_split_into_chars(cfg):
    from tools.rank_news import select_items

    c_local = copy.deepcopy(cfg)
    c_local["news_rank"]["min_items"] = 1
    c_local["news_rank"]["quota"]["per_industry"] = 1
    c_local["news_rank"]["quota"]["per_category"] = 5
    c_local["news_rank"]["quota"]["per_company"] = 5

    scored = []
    for idx, code in enumerate(("000001", "000002")):
        scored.append({
            "cluster": {"cluster_id": idx, "title": "半导体行业新闻", "s_rule": 90,
                        "codes": [code], "ids": [], "sources": []},
            "item": {"category": "基本面", "headline": "半导体动态", "affected_sectors": "半导体"},
            "s_llm": 90,
        })
    selected, decisions = select_items(scored, cfg=c_local, sectors=[], alias_map={})
    assert len(selected) == 1
    assert any("行业超配额" in d["reason"] for d in decisions)


@pytest.mark.parametrize("bad_sectors", ["半导体", 123, {"x": 1}], ids=["str", "int", "dict"])
def test_rank_news_data_llm_item_bad_affected_sectors_does_not_crash(sample_data, cfg, bad_sectors, monkeypatch):
    from tools.rank_news import build_candidates, rank_news_data

    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    monkeypatch.setattr("tools.rank_news._DOTENV_LOADED", True)
    c2 = copy.deepcopy(cfg)
    c2["llm"] = _llm_cfg()
    c2["news_rank"]["use_llm"] = "llm"
    c2["news_rank"]["min_items"] = 1
    c2["news_rank"]["score_threshold"] = 30

    cands, _ = build_candidates(sample_data)
    payload = json.dumps({"items": [_llm_item_for(cands[0]["cluster_id"], 90, affected_sectors=bad_sectors)]})
    nr, _ = rank_news_data(sample_data, c2, llm_caller=lambda _p, _c: payload, write_log=False)
    assert isinstance(nr["items"], list)
    assert nr["mode"] == "llm"
    assert nr["status"] == "ok"
    assert all(isinstance(s, str) for it in nr["items"] for s in it["sectors"])


# ---------------------------------------------------------------------------
# d) NaN / Infinity (R-P1-12)
# ---------------------------------------------------------------------------
def test_atomic_write_json_rejects_nan_and_infinity(tmp_path):
    from tools.lib.io_utils import atomic_write_json

    for i, val in enumerate((float("nan"), float("inf"), float("-inf"))):
        target = tmp_path / f"bad_{i}.json"
        with pytest.raises(ValueError):
            atomic_write_json(target, {"value": val})
        assert not target.exists()


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf")], ids=["nan", "inf"])
def test_validate_data_rejects_nan_and_infinity(sample_data, bad_value):
    from tools.lib.validate_core import validate_data

    d = copy.deepcopy(sample_data)
    d["a_share"]["indices"][0]["value"] = bad_value
    assert validate_data(d)

    d2 = copy.deepcopy(sample_data)
    d2["a_share"]["turnover"]["total_yi"] = bad_value
    d2["overview"]["turnover_total_yi"] = bad_value
    assert validate_data(d2)
