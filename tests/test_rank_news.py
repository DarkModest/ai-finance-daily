"""Offline tests for tools/rank_news.py: LLM failure/success, gate, quotas, transport."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

import tools.rank_news as rn
from tools.rank_news import (
    _build_prompt,
    build_candidates,
    gate_item,
    http_chat,
    rank_news_data,
)

TEST_KEY_ENV = "RANK_TEST_KEY"
TEST_KEY_VALUE = "sk-test-secret-abcdef1234567890"
_REAL_PROBE_ENDPOINT = rn._probe_endpoint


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


def make_cfg(*, news_rank=None, llm=None):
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
    base_llm = {
        "provider": "openai_compatible", "base_url": "https://token.sensenova.cn/v1",
        "api_key_env": TEST_KEY_ENV, "model": "sensenova-6.9-flash",
        "temperature": 0.2, "timeout_sec": 60,
    }
    if llm:
        base_llm.update(llm)
    return {
        "news_rank": nr,
        "llm": base_llm,
        "watchlist": {"sectors": ["半导体"], "alias": {"半导体": ["芯片"]}},
    }


STRONG_ITEMS = [
    item("央行：开展2000亿元MLF操作 期限为1年期", cat="policy", source="央行", _id="p1"),
    item("华工科技：拟收购海科激光70%股权", code="000988", name="华工科技", _id="c1"),
]


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv(TEST_KEY_ENV, raising=False)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(rn.time, "sleep", lambda _s: None)


@pytest.fixture(autouse=True)
def _stub_connect_probe(monkeypatch):
    monkeypatch.setattr(rn, "_probe_endpoint", lambda *_args, **_kwargs: None)


def llm_payload_for(cands, limit=None, score=92):
    chosen = cands if limit is None else cands[:limit]
    return {"items": [{
        "cluster_id": c["cluster_id"], "score": score, "category": c["category"],
        "scope": "市场", "direction": "中性", "affected_sectors": [],
        # Full un-cut text keeps numeric tokens intact (never slices mid-number).
        "headline": c["title"], "summary": c.get("raw") or c["title"],
        "key_numbers": [], "importance_reason": "测试",
    } for c in chosen]}


# ---------------------------------------------------------------------------
# Explicit failure contract (no mechanical / rule_fallback items)
# ---------------------------------------------------------------------------
def assert_failed_empty(nr, expected_reason=None):
    assert nr["mode"] == "failed"
    assert nr["llm_available"] is False
    assert nr["items"] == []
    assert nr["count"] == 0
    assert nr["status"] == "error"
    assert nr.get("fallback_reason")
    assert "error" in nr
    assert "model" in nr and "base_url" in nr
    if expected_reason:
        assert nr["fallback_reason"] == expected_reason


def test_failure_without_key_no_fallback_items():
    data = make_data(STRONG_ITEMS)
    nr, decisions = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert_failed_empty(nr, "missing_api_key")
    assert decisions == []
    assert "降级" not in json.dumps(nr["items"], ensure_ascii=False)


def test_failure_when_llm_raises(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)

    def boom(prompt, cfg):
        raise RuntimeError("network down")

    nr, decisions = rank_news_data(data, make_cfg(), llm_caller=boom, history=[], write_log=False)
    assert_failed_empty(nr, "llm_error")
    assert decisions == []


def test_failure_when_llm_returns_invalid_json(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    nr, _ = rank_news_data(data, make_cfg(), llm_caller=lambda p, c: "这不是JSON", history=[], write_log=False)
    assert_failed_empty(nr, "bad_json")


@pytest.mark.parametrize("raw", ["", "   \n  "])
def test_failure_when_llm_returns_empty_content(monkeypatch, raw):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    nr, _ = rank_news_data(data, make_cfg(), llm_caller=lambda p, c: raw, history=[], write_log=False)
    assert_failed_empty(nr, "empty_response")


def test_failure_reason_missing_api_key():
    data = make_data(STRONG_ITEMS)
    nr, _ = rank_news_data(data, make_cfg(), history=[], write_log=False)
    assert_failed_empty(nr, "missing_api_key")


def test_failure_reason_timeout(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)

    def boom(prompt, cfg):
        raise TimeoutError("The read operation timed out")

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=boom, history=[], write_log=False)
    assert_failed_empty(nr, "timeout")


def test_failure_reason_http_code(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)

    def boom(prompt, cfg):
        raise urllib.error.HTTPError("http://gw", 503, "Service Unavailable", {}, None)

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=boom, history=[], write_log=False)
    assert_failed_empty(nr, "http_503")


def test_failure_reason_prompt_too_large(monkeypatch):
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
    assert_failed_empty(nr, "prompt_too_large")
    assert calls["n"] == 0  # never sent an oversized prompt


def test_secret_never_leaks_in_error_metadata(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    data = make_data(STRONG_ITEMS)

    def leak(prompt, cfg):
        raise RuntimeError(
            f"upstream rejected Bearer {TEST_KEY_VALUE} api_key={TEST_KEY_VALUE} "
            f"https://token.sensenova.cn/v1?token={TEST_KEY_VALUE}"
        )

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=leak, history=[], write_log=False)
    assert_failed_empty(nr)
    blob = json.dumps(nr, ensure_ascii=False)
    assert TEST_KEY_VALUE not in blob
    assert "[REDACTED]" in nr["error"]
    assert len(nr["error"]) <= 200


def test_sensitive_key_sanitizer_helper():
    cfg = make_cfg()["llm"]
    os_key_patch = TEST_KEY_ENV
    assert os_key_patch  # env handled via monkeypatch in other tests
    # direct helper with short detail
    detail = rn._sanitize_error_detail("ValueError: bad", cfg)
    assert detail == "ValueError: bad"


# ---------------------------------------------------------------------------
# Success contract
# ---------------------------------------------------------------------------
def test_llm_success_has_no_fallback_reason(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    cands, _ = build_candidates(data, history=[])
    nr, _ = rank_news_data(
        data, make_cfg(),
        llm_caller=lambda p, c: json.dumps(llm_payload_for(cands, 2), ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["mode"] == "llm"
    assert nr["llm_available"] is True
    assert nr["status"] == "ok"
    assert nr["count"] >= 2
    assert "fallback_reason" not in nr
    assert "error" not in nr
    assert all(i["category"] in ("基本面", "盘面", "海外") for i in nr["items"])


def test_llm_returns_empty_items_list_is_clean_empty_not_failed(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    nr, _ = rank_news_data(
        data, make_cfg(), llm_caller=lambda p, c: '{"items": []}',
        history=[], write_log=False,
    )
    assert nr["mode"] == "llm"
    assert nr["llm_available"] is True
    assert nr["items"] == [] and nr["count"] == 0


def test_build_prompt_clips_candidate_text():
    data = make_data([item("某公司：拟收购标的70%股权并扩展产能", code="000001", name="某公司",
                           _id="c1", raw="某公司" + "扩展" * 400)])
    cands, _ = build_candidates(data, history=[])
    short = _build_prompt(cands, text_chars=40)
    long = _build_prompt(cands, text_chars=600)
    assert len(short) < len(long)


def test_llm_success_path(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    cands, _ = build_candidates(data, history=[])
    assert len(cands) >= 2
    nr, _ = rank_news_data(
        data, make_cfg(), llm_caller=lambda p, c: json.dumps(llm_payload_for(cands, 2), ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["mode"] == "llm"
    assert nr["llm_available"] is True
    assert nr["count"] >= 2


def test_gate_rejects_fabricated_number(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data(STRONG_ITEMS)
    cands, _ = build_candidates(data, history=[])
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
    assert nr["items"] == []
    assert nr["count"] == 0
    assert nr["mode"] == "llm"  # LLM succeeded; quality gate dropped items (not LLM failure)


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


def test_min_items_not_met_returns_empty(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data([STRONG_ITEMS[0]])  # only one qualifying event
    cands, _ = build_candidates(data, history=[])
    nr, _ = rank_news_data(
        data, make_cfg(),
        llm_caller=lambda p, c: json.dumps(llm_payload_for(cands, 1), ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["count"] == 0
    assert nr["items"] == []
    assert nr["status"] == "empty"
    assert nr["mode"] == "llm"


def test_all_procedural_yields_empty_without_calling_llm(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    data = make_data([
        item("某某股份:关于召开2026年第一次临时股东大会的通知", code="000001", name="某某股份", _id="a"),
        item("某某股份:公司章程(2026年修订)", code="000001", name="某某股份", _id="b"),
        item("某某股份：关于聘任公司财务总监的公告", code="000001", name="某某股份", _id="c"),
    ])
    calls = {"n": 0}

    def spy(p, c):
        calls["n"] += 1
        return '{"items": []}'

    nr, _ = rank_news_data(data, make_cfg(), llm_caller=spy, history=[], write_log=False)
    assert nr["count"] == 0
    assert nr["items"] == []
    assert calls["n"] == 0


def test_count_upper_bound_respects_max_items(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    items = [
        item(f"公司{i}：拟收购标的{i}70%股权", code=f"00{i:04d}", name=f"公司{i}",
             _id=f"c{i}")
        for i in range(1, 8)
    ]
    data = make_data(items)
    cands, _ = build_candidates(data, history=[])
    cfg = make_cfg(news_rank={"max_items": 4, "quota": {"per_industry": 10, "per_category": 10, "per_company": 1}})
    nr, _ = rank_news_data(
        data, cfg, llm_caller=lambda p, c: json.dumps(llm_payload_for(cands), ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["count"] == 4


def test_per_company_quota_limits_single_company(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    items = [
        item("A公司：拟收购甲标的70%股权", code="000001", name="A公司", _id="a1",
             published_at="2026-12-24T09:00:00+08:00"),
        item("A公司：拟中标5亿元工程合同", code="000001", name="A公司", _id="a2",
             published_at="2026-12-24T15:00:00+08:00"),
        item("B公司：拟收购乙标的60%股权", code="000002", name="B公司", _id="b1",
             published_at="2026-12-24T09:10:00+08:00"),
    ]
    data = make_data(items)
    cands, _ = build_candidates(data, history=[])
    nr, decisions = rank_news_data(
        data, make_cfg(), llm_caller=lambda p, c: json.dumps(llm_payload_for(cands), ensure_ascii=False),
        history=[], write_log=False,
    )
    assert nr["count"] == 2  # A once + B once
    a_selected = [
        d for d in decisions
        if d["decision"] == "selected" and ({"a1", "a2"} & set(d["ids"]))
    ]
    assert len(a_selected) == 1


def test_market_anomaly_enters_as_panmian(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, "dummy")
    history = [{"turnover_yi": 8000 + i, "limit_up": 30, "index_chg_pct": 0.1, "north_net_yi": None}
               for i in range(25)]
    data = make_data(
        [STRONG_ITEMS[0], STRONG_ITEMS[1]],
        market={"turnover_total_yi": 22000.0, "lead_index": {"chg_pct": 0.2}},
    )
    cands, _ = build_candidates(data, history=history)
    nr, decisions = rank_news_data(
        data, make_cfg(),
        llm_caller=lambda p, c: json.dumps(llm_payload_for(cands, score=95), ensure_ascii=False),
        history=history, write_log=False,
    )
    assert nr["mode"] == "llm"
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
    last = json.loads((tmp_path / "2026-12-22_evening.json").read_text(encoding="utf-8"))
    assert last["mode"] == "failed"
    assert last["fallback_reason"] == "missing_api_key"


# ---------------------------------------------------------------------------
# http_chat transport behavior (SenseNova OpenAI-compatible)
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def _http_error(code):
    return urllib.error.HTTPError("https://token.sensenova.cn/v1/chat/completions", code, "err", {}, None)


def test_http_chat_missing_key(monkeypatch):
    monkeypatch.delenv("SENSENOVA_API_KEY", raising=False)
    monkeypatch.setattr(rn, "_DOTENV_LOADED", True)
    called = {"n": 0}

    def fake_urlopen(*a, **kw):
        called["n"] += 1

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="missing_api_key"):
        http_chat("hi", make_cfg()["llm"])
    assert called["n"] == 0


def test_http_chat_sensenova_success_payload_and_reasoning_field(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp({
            "model": "sensenova-6.9-flash",
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": '{"items": []}', "reasoning": "思考过程…",
            }}],
            "usage": {"completion_tokens_details": {"reasoning_tokens": 16}},
        })

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = http_chat("测试", make_cfg()["llm"])
    assert out == '{"items": []}'
    assert seen["url"] == "https://token.sensenova.cn/v1/chat/completions"
    assert seen["body"]["model"] == "sensenova-6.9-flash"
    assert seen["body"]["temperature"] == 0.2
    assert seen["timeout"] == 60


def test_http_chat_empty_content_raises(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResp({
        "choices": [{"finish_reason": "length", "message": {"content": "", "reasoning": "long"}}],
    }))
    with pytest.raises(RuntimeError, match="empty_content"):
        http_chat("hi", make_cfg()["llm"])


def test_http_chat_retries_5xx_and_429_but_not_4xx(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    seq = [_http_error(503), _http_error(429), _FakeResp({"choices": [{"message": {"content": "{}"}}]})]
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        item_ = seq[min(calls["n"], len(seq) - 1)]
        calls["n"] += 1
        if isinstance(item_, Exception):
            raise item_
        return item_

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert http_chat("hi", make_cfg()["llm"]) == "{}"
    assert calls["n"] == 3

    # 401 must fail immediately without retry, and key must not be in error text
    calls["n"] = 0

    def always_401(req, timeout=None):
        calls["n"] += 1
        raise _http_error(401)

    monkeypatch.setattr(urllib.request, "urlopen", always_401)
    with pytest.raises(urllib.error.HTTPError) as ei:
        http_chat("hi", make_cfg()["llm"])
    assert calls["n"] == 1
    assert TEST_KEY_VALUE not in str(ei.value)


def test_sensenova_config_and_env_key_present(monkeypatch):
    """Repo config wires SenseNova to SENSENOVA_API_KEY env (never reads real key)."""
    import os

    from tools.lib.config import load_config

    cfg = load_config()
    llm = cfg["llm"]
    assert llm["base_url"] == "https://token.sensenova.cn/v1"
    assert llm["model"] == "sensenova-6.9-flash"
    assert llm["api_key_env"] == "SENSENOVA_API_KEY"
    assert llm["timeout_sec"] == 60
    assert llm["connect_timeout_sec"] == 10
    assert llm["total_budget_sec"] == 150
    for bad in ("a6api", "deepseek-v4.1-flash-1017", "LLM_API_KEY"):
        assert bad not in json.dumps(llm)

    dummy = "dummy-sensenova-key-for-wiring-test"
    monkeypatch.setenv("SENSENOVA_API_KEY", dummy)
    monkeypatch.setattr(rn, "_DOTENV_LOADED", True)
    assert os.environ.get(llm["api_key_env"]) == dummy
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["auth"] = req.headers.get("Authorization")
        return _FakeResp({"choices": [{"message": {"content": '{"items": []}'}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert http_chat("ping", llm) == '{"items": []}'
    assert seen["auth"] == f"Bearer {dummy}"

    monkeypatch.setenv("SENSENOVA_API_KEY", "   ")
    with pytest.raises(RuntimeError, match="missing_api_key"):
        http_chat("ping", llm)


def test_probe_endpoint_uses_tls_sni_and_connect_timeout(monkeypatch):
    seen = {}

    class _FakeSock:
        def settimeout(self, timeout):
            seen["sock_timeout"] = timeout

        def close(self):
            seen["closed"] = True

    class _FakeTLS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeContext:
        def wrap_socket(self, sock, server_hostname=None):
            seen["sni"] = server_hostname
            return _FakeTLS()

    def fake_create_connection(addr, timeout=None):
        seen["addr"] = addr
        seen["timeout"] = timeout
        return _FakeSock()

    monkeypatch.setattr(rn.socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(rn.ssl, "create_default_context", lambda: _FakeContext())
    _REAL_PROBE_ENDPOINT("https://token.sensenova.cn/v1/chat/completions", 7.5)
    assert seen["addr"] == ("token.sensenova.cn", 443)
    assert seen["timeout"] == 7.5
    assert seen["sni"] == "token.sensenova.cn"
    assert 0 < seen["sock_timeout"] <= 7.5
    assert seen["closed"] is True


def test_http_chat_probe_failure_retries_without_calling_urlopen(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    sleeps = []
    monkeypatch.setattr(rn.time, "sleep", lambda s: sleeps.append(float(s)))
    probes = {"n": 0}

    def always_timeout_probe(endpoint, timeout):
        probes["n"] += 1
        raise TimeoutError("connect probe timed out")

    urlopen_calls = {"n": 0}

    def forbidden_urlopen(*args, **kwargs):
        urlopen_calls["n"] += 1
        raise AssertionError("urlopen must not be called when probe fails")

    monkeypatch.setattr(rn, "_probe_endpoint", always_timeout_probe)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden_urlopen)
    with pytest.raises(TimeoutError) as ei:
        http_chat("hi", make_cfg()["llm"])
    assert probes["n"] == rn._LLM_MAX_ATTEMPTS == 5
    assert urlopen_calls["n"] == 0
    assert sleeps == [2.0, 5.0, 10.0, 20.0]
    assert rn._classify_llm_error(ei.value) == "timeout"


def test_http_chat_probe_success_on_later_attempt(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    probes = {"n": 0}
    probe_timeouts = []

    def flaky_probe(endpoint, timeout):
        probes["n"] += 1
        probe_timeouts.append(float(timeout))
        if probes["n"] < 3:
            raise TimeoutError("connect probe timed out")

    urlopen_calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        urlopen_calls["n"] += 1
        return _FakeResp({"choices": [{"message": {"content": '{"items": []}'}}]})

    monkeypatch.setattr(rn, "_probe_endpoint", flaky_probe)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    cfg = make_cfg(llm={"connect_timeout_sec": 3.5, "total_budget_sec": 60.0})
    assert http_chat("hi", cfg["llm"]) == '{"items": []}'
    assert probes["n"] == 3
    assert urlopen_calls["n"] == 1
    assert probe_timeouts == [3.5, 3.5, 3.5]


def test_http_chat_all_attempts_exhausted_is_timeout(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    calls = {"n": 0}
    probe_timeouts = []

    def fake_probe(endpoint, timeout):
        probe_timeouts.append(float(timeout))

    def always_timeout(req, timeout=None):
        calls["n"] += 1
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(rn, "_probe_endpoint", fake_probe)
    monkeypatch.setattr(urllib.request, "urlopen", always_timeout)
    with pytest.raises(TimeoutError) as ei:
        http_chat("hi", make_cfg()["llm"])
    assert calls["n"] == rn._LLM_MAX_ATTEMPTS
    assert probe_timeouts == [10.0] * rn._LLM_MAX_ATTEMPTS
    assert rn._classify_llm_error(ei.value) == "timeout"


def test_probe_failure_exhausted_reports_timeout_failure(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)

    def hung_probe(endpoint, timeout):
        raise TimeoutError("connect probe timed out")

    monkeypatch.setattr(rn, "_probe_endpoint", hung_probe)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("urlopen called"))
    nr, decisions = rank_news_data(make_data(STRONG_ITEMS), make_cfg(), history=[], write_log=False)
    assert_failed_empty(nr, "timeout")
    assert decisions == []


def test_http_chat_total_budget_exhausted_is_timeout(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    clock = {"t": 100.0}
    monkeypatch.setattr(rn.time, "monotonic", lambda: clock["t"])
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(float(seconds))
        clock["t"] += float(seconds)

    monkeypatch.setattr(rn.time, "sleep", fake_sleep)
    calls = {"n": 0}

    def always_timeout(req, timeout=None):
        calls["n"] += 1
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(urllib.request, "urlopen", always_timeout)
    with pytest.raises(TimeoutError) as ei:
        http_chat("hi", make_cfg(llm={"total_budget_sec": 4.0})["llm"])
    assert calls["n"] == 2
    assert sleeps == [2.0, 2.0]
    assert clock["t"] == 104.0
    assert rn._classify_llm_error(ei.value) == "timeout"

    nr, _ = rank_news_data(
        make_data(STRONG_ITEMS), make_cfg(llm={"total_budget_sec": 4.0}),
        history=[], write_log=False,
    )
    assert_failed_empty(nr, "timeout")


def test_http_chat_401_fails_fast_without_retry(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)
    probes = {"n": 0}

    def fake_probe(endpoint, timeout):
        probes["n"] += 1

    calls = {"n": 0}

    def always_401(req, timeout=None):
        calls["n"] += 1
        raise _http_error(401)

    sleeps = []
    monkeypatch.setattr(rn, "_probe_endpoint", fake_probe)
    monkeypatch.setattr(rn.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(urllib.request, "urlopen", always_401)
    with pytest.raises(urllib.error.HTTPError) as ei:
        http_chat("hi", make_cfg()["llm"])
    assert ei.value.code == 401
    assert calls["n"] == 1
    assert probes["n"] == 1
    assert sleeps == []


def test_probe_failure_error_detail_redacts_secret(monkeypatch):
    monkeypatch.setenv(TEST_KEY_ENV, TEST_KEY_VALUE)

    def leaky_probe(endpoint, timeout):
        raise TimeoutError(f"connect probe timed out Bearer {TEST_KEY_VALUE} api_key={TEST_KEY_VALUE}")

    monkeypatch.setattr(rn, "_probe_endpoint", leaky_probe)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("urlopen called"))
    nr, _ = rank_news_data(make_data(STRONG_ITEMS), make_cfg(), history=[], write_log=False)
    assert_failed_empty(nr, "timeout")
    blob = json.dumps(nr, ensure_ascii=False)
    assert TEST_KEY_VALUE not in blob
    assert "[REDACTED]" in nr["error"]
    assert len(nr["error"]) <= 200


@pytest.mark.parametrize("key", ["connect_timeout_sec", "total_budget_sec"])
@pytest.mark.parametrize("bad", [0, -5, True, "10", float("nan"), float("inf")])
def test_llm_transport_timeout_config_validation(key, bad):
    from tools.lib.config import ConfigError, load_config, validate_config

    cfg = load_config()
    cfg["llm"][key] = bad
    with pytest.raises(ConfigError):
        validate_config(cfg)
