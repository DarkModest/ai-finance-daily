"""Regression tests for Slice C findings (offline, no real secrets or network)."""
from __future__ import annotations

import copy
import email.utils
import http.client
import json
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import tools.rank_news as rn
from tools.lib.config import ConfigError, load_config, validate_config
from tools.lib.constants import DISCLAIMER_TEXT
from tools.lib.news_signals import cluster_events, detect_market_anomalies, is_procedural, rule_score
from tools.lib.title_clean import clean_news_title
from tools.sources import news_cn

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolate_dotenv(monkeypatch):
    monkeypatch.setattr(rn, "_DOTENV_LOADED", True)
    monkeypatch.setattr(rn.time, "sleep", lambda _s: None)
    monkeypatch.setattr(rn, "_probe_endpoint", lambda *_args, **_kwargs: None)


# --------------------------------------------------------------------------- #
# R-P1-02 dynamic year / cross-year ministry URLs
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("now", [
    datetime(2026, 12, 28, 12, 0, tzinfo=news_cn.TZ),
    datetime(2027, 1, 2, 12, 0, tzinfo=news_cn.TZ),
])
def test_p1_02_ministry_fetchers_not_hardcoded_to_2026(monkeypatch, now):
    monkeypatch.setattr(news_cn, "_now", lambda: now)
    html = """
    <ul>
      <li><a href="/zhengwuxinxi/caizhengxinwen/202701/t20270102_111.html">财政部发布2027年预算管理新政策</a><span>2027-01-02</span></li>
      <li><a href="/202611/non_t_link_9988.html">发改委十一月非标准路径重要政策文件标题</a><span class="date">2026-11-15</span></li>
      <li><a href="/sj/zxfb/202512/t20251201_1.html">统计局旧年存档数据公报标题内容</a><span>2025-12-01</span></li>
      <li><a href="/202401/t20240102_1.html">2024年历史旧闻不应进入当前窗口结果</a><span>2024-01-02</span></li>
    </ul>
    """
    monkeypatch.setattr(news_cn, "_http_get_text", lambda url: html)
    # t20270102 is only fresh relative to the 2027 clock; /202611/ non-tXXXXXX link
    # is always inside the 75-day cross-year window for both dates.
    mof_items = news_cn.fetch_mof()
    assert any("non_t_link" in (i["url"] or "") for i in mof_items)
    assert all(not i["published_at"].startswith(("2024", "2025")) for i in mof_items)
    if now.year == 2027:
        for fn in (news_cn.fetch_mof, news_cn.fetch_stats, news_cn.fetch_ndrc):
            assert len(fn()) >= 2


def test_p1_02_2027_url_included_after_new_year(monkeypatch):
    now = datetime(2027, 1, 3, 12, 0, tzinfo=news_cn.TZ)
    monkeypatch.setattr(news_cn, "_now", lambda: now)
    html = '<li><a href="https://www.stats.gov.cn/sj/zxfb/202701/t20270102_999.html">2027年元旦后国家统计局发布最新数据</a></li>'
    monkeypatch.setattr(news_cn, "_http_get_text", lambda url: html)
    for fn in (news_cn.fetch_mof, news_cn.fetch_stats, news_cn.fetch_ndrc):
        items = fn()
        assert len(items) == 1, fn.__name__
        assert items[0]["published_at"].startswith("2027-01-02")


# --------------------------------------------------------------------------- #
# R-P1-13 gate_item numeric boundaries, headline numbers, reason banned words
# --------------------------------------------------------------------------- #
def test_p1_13_gate_rejects_report_bypasses():
    cluster = {"title": "2026年公司拟出资100亿元并购标的", "raw": "2026年公司拟出资100亿元并购标的"}
    # 20% from 2026 via substring must fail.
    ok, _ = rn.gate_item({"headline": "公司并购", "summary": "公司并购比例20%", "category": "基本面",
                          "key_numbers": ["20%"], "importance_reason": ""}, cluster)
    assert ok is False
    # 9999亿元 + banned promo text in importance_reason must fail.
    ok, _ = rn.gate_item({
        "headline": "公司并购", "summary": "公司拟出资9999亿元并购", "category": "基本面",
        "key_numbers": ["9999亿元"], "importance_reason": "强烈推荐买入评级稳赚不赔目标价1000元",
    }, cluster)
    assert ok is False
    # Banned words in importance_reason alone rejected.
    ok, reason = rn.gate_item({
        "headline": "公司并购", "summary": "公司拟出资100亿元并购", "category": "基本面",
        "key_numbers": ["100亿元"], "importance_reason": "稳赚不赔",
    }, cluster)
    assert ok is False and "禁词" in reason
    # Headline numbers must also be grounded (100 inside 1000 not allowed).
    ok, _ = rn.gate_item({
        "headline": "标的估值100亿", "summary": "公司拟出资100亿元并购", "category": "基本面",
        "key_numbers": [], "importance_reason": "",
    }, {**cluster, "title": "公司出资1000元", "raw": "公司出资1000元"})
    assert ok is False
    # Genuine grounded numbers pass.
    ok, _ = rn.gate_item({
        "headline": "拟100亿元收购", "summary": "2026年拟出资100亿元并购标的", "category": "基本面",
        "key_numbers": ["100亿元"], "importance_reason": "2026年重大并购",
    }, cluster)
    assert ok is True


# --------------------------------------------------------------------------- #
# R-P1-14 affected_sectors normalization
# --------------------------------------------------------------------------- #
def test_p1_14_affected_sectors_never_crash_or_charsplit():
    base_cfg = {"news_rank": {"score_threshold": 60, "min_items": 1, "max_items": 10,
                              "quota": {"per_industry": 1, "per_category": 10, "per_company": 10}}}
    scored = []
    for i, val in enumerate(("半导体", [" 半导体 ", "", 123, None, "光伏"], 123, {"a": 1}, [["x"]])):
        scored.append({
            "cluster": {"cluster_id": i, "title": f"半导体公司{i}", "s_rule": 80,
                        "codes": [f"00000{i}"], "ids": [], "sources": []},
            "item": {"category": "基本面", "headline": "标题", "affected_sectors": val},
            "s_llm": 90,
        })
    selected, decisions = rn.select_items(scored, cfg=base_cfg, sectors=[], alias_map={})
    assert isinstance(selected, list)
    for entry in scored:
        assert isinstance(entry["item"]["affected_sectors"], list)
        assert all(isinstance(x, str) for x in entry["item"]["affected_sectors"])


# --------------------------------------------------------------------------- #
# R-P1-15 FUNDAMENTAL_OVERRIDE_KW
# --------------------------------------------------------------------------- #
def test_p1_15_fundamental_override_wired():
    for title in (
        "XX科技：董事会关于重大资产重组的公告",
        "XX股份：关于董事会审议通过重大中标合同的公告",
        "XX医药：关于董事会审议通过创新药临床获批的公告",
    ):
        ok, _ = is_procedural({"title": title, "code": "000001"})
        assert ok is False, title
    ok, _ = is_procedural({"title": "XX股份：第三届董事会决议公告", "code": "000001"})
    assert ok is True


# --------------------------------------------------------------------------- #
# R-P1-16 title_clean quantity prefixes
# --------------------------------------------------------------------------- #
def test_p1_16_title_clean_preserves_quantity_numbers():
    for title in ("3部门联合发文支持半导体", "10家券商获批业务资格", "1季度GDP同比增长5%", "6只新股下周申购"):
        assert clean_news_title(title) == title
    assert clean_news_title("1. 半导体行业深度报告") == "半导体行业深度报告"
    assert clean_news_title("1、半导体行业深度报告") == "半导体行业深度报告"
    assert clean_news_title("No.1 半导体行业深度报告") == "半导体行业深度报告"


# --------------------------------------------------------------------------- #
# R-P1-17 fetch_bse invalid publishDate
# --------------------------------------------------------------------------- #
def test_p1_17_bse_invalid_dates_never_crash(monkeypatch):
    payload = {"data": {"content": [{"disclosures": [
        {"disclosureTitle": "公司发布重要经营合同公告", "disclosureCode": "a", "publishDate": "暂无"},
        {"disclosureTitle": "公司发布对外投资事项公告", "disclosureCode": "b", "publishDate": None},
        {"disclosureTitle": "公司发布无效日期测试公告", "disclosureCode": "c", "publishDate": "2026-99-99"},
        {"disclosureTitle": "公司发布正式有效日期公告", "disclosureCode": "d", "publishDate": "2026-12-24"},
    ]}]}}
    monkeypatch.setattr(news_cn, "_http_post_form_json", lambda *a, **k: payload)
    items = news_cn.fetch_bse()
    assert len(items) == 1 and items[0]["ann_id"] == "d"
    payload["data"]["content"][0]["disclosures"] = payload["data"]["content"][0]["disclosures"][:3]
    assert news_cn.fetch_bse() == []


# --------------------------------------------------------------------------- #
# R-P1-18 cluster_events timezone normalization + invalid dt bridge
# --------------------------------------------------------------------------- #
def test_p1_18_cluster_mixed_tz_and_bad_dt_bridge():
    mixed = [
        {"id": "a", "title": "公司签署重大合同", "code": "000001", "published_at": "2026-12-24T09:00:00"},
        {"id": "b", "title": "公司签署重大合同", "code": "000001", "published_at": "2026-12-24T01:10:00Z"},
    ]
    assert len(cluster_events(mixed)) == 1  # 09:10 +08:00 is within 30 min of 09:00

    bridged = [
        {"id": "1", "title": "甲公司第一条独立消息标题", "code": "000002", "published_at": "2026-12-31T23:50:00+08:00"},
        {"id": "2", "title": "甲公司第二条独立消息标题", "code": "000002", "published_at": "2027-01-01-invalid"},
        {"id": "3", "title": "甲公司第三条独立消息标题", "code": "000002", "published_at": "2027-01-03T12:00:00"},
    ]
    groups = cluster_events(bridged)
    assert len(groups) == 2
    assert sorted(tuple(sorted(g["ids"])) for g in groups) == [("1", "2"), ("3",)]


# --------------------------------------------------------------------------- #
# R-P2-16 cluster_id / score validation and duplicate handling
# --------------------------------------------------------------------------- #
def _candidate_data():
    return {
        "meta": {"issue_id": "t.1", "issue_date": "2026-12-28", "edition": "evening"},
        "news": {"policy": [{"id": "p1", "title": "央行开展2000亿元MLF操作维护流动性", "raw": "央行开展2000亿元MLF操作",
                              "source": "央行", "published_at": "2026-12-28T09:00:00+08:00"}], "macro": [], "company": [], "flash": []},
    }


def _llm_cfg_dict():
    return {"news_rank": {"enabled": True, "use_llm": "llm", "score_threshold": 30, "min_items": 1,
                          "max_items": 10, "quota": {"per_industry": 5, "per_category": 5, "per_company": 5}},
            "llm": {"base_url": "https://token.sensenova.cn/v1", "model": "sensenova-6.9-flash",
                    "api_key_env": "DUMMY_SLICE_C_KEY", "timeout_sec": 60},
            "watchlist": {"sectors": [], "alias": {}}}


def test_p2_16_rank_news_bad_ids_nonfinite_scores_and_duplicates(monkeypatch):
    monkeypatch.setenv("DUMMY_SLICE_C_KEY", "dummy")
    cands, _ = rn.build_candidates(_candidate_data(), history=[])
    assert cands
    cid = cands[0]["cluster_id"]
    payload = {"items": [
        {"cluster_id": True, "score": 99},
        {"cluster_id": 0.5, "score": 99},
        {"cluster_id": cid, "score": "Infinity"},
        {"cluster_id": cid, "score": float("nan")},
        {"cluster_id": cid, "score": float("inf")},
    ]}
    nr, _ = rn.rank_news_data(_candidate_data(), _llm_cfg_dict(),
                              llm_caller=lambda p, c: json.dumps(payload), history=[], write_log=False)
    assert nr["items"] == [] and nr["count"] == 0

    # Duplicate cluster_id: deterministic highest score retained; score 100 -> s_final distinct.
    dup = {"items": [
        {"cluster_id": cid, "score": 40, "category": "基本面", "headline": cands[0]["title"][:10],
         "summary": "央行开展2000亿元MLF操作", "key_numbers": ["2000"], "affected_sectors": []},
        {"cluster_id": cid, "score": 95, "category": "基本面", "headline": cands[0]["title"][:10],
         "summary": "央行开展2000亿元MLF操作", "key_numbers": ["2000"], "affected_sectors": []},
    ]}
    nr2, _ = rn.rank_news_data(_candidate_data(), _llm_cfg_dict(),
                               llm_caller=lambda p, c: json.dumps(dup), history=[], write_log=False)
    assert nr2["mode"] == "llm"
    assert nr2["count"] == 1 and nr2["items"][0]["score"] > 50


# --------------------------------------------------------------------------- #
# R-P2-17 _parse_llm_json think blocks + raw_decode
# --------------------------------------------------------------------------- #
def test_p2_17_parse_llm_json_variants():
    assert rn._parse_llm_json('<think>想 {"x":1} 一下</think>\n{"items":[{"cluster_id":1,"score":5}]}') == [
        {"cluster_id": 1, "score": 5}]
    assert rn._parse_llm_json('结果如下：{"items":[{"cluster_id":2}]} 备注 {x}') == [{"cluster_id": 2}]
    # Unclosed leading think block with stray braces before final JSON: fail closed.
    out = rn._parse_llm_json('<think>推理过程 {不是闭合json} 继续想\n{"items":[{"cluster_id":9}]}')
    assert out is None
    assert rn._parse_llm_json('<think>draft {"items":[{"cluster_id":99}]}\nfinal {"items":[{"cluster_id":0}]}') is None
    assert rn._parse_llm_json('draft [{"cluster_id":99}] </think> {"items":[{"cluster_id":0}]}') is None
    assert rn._parse_llm_json('<think>draft {"items":[{"cluster_id":99}]}\n[{"cluster_id":0}]') is None
    assert rn._parse_llm_json('<think>draft {"items":[{"cluster_id":0}]} example {"items":[]}') is None
    assert rn._parse_llm_json(
        '<think>outer <think>inner [{"cluster_id":99}]</think> {"items":[{"cluster_id":98}]} </think> '
        '{"items":[{"cluster_id":1,"score":80}]}'
    ) == [{"cluster_id": 1, "score": 80}]
    assert rn._parse_llm_json("完全不是JSON {broken") is None
    assert rn._parse_llm_json("") is None
    assert rn._parse_llm_json(None) is None


# --------------------------------------------------------------------------- #
# R-P2-18 Retry-After, envelope guard, BadStatusLine, whitespace key
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, body):
        self._raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._raw


def _llm_transport_cfg():
    return {"base_url": "https://token.sensenova.cn/v1", "model": "sensenova-6.9-flash",
            "api_key_env": "SLICE_C_HTTP_KEY", "timeout_sec": 60}


def test_p2_18_retry_after_seconds_cap_and_http_date(monkeypatch):
    monkeypatch.setenv("SLICE_C_HTTP_KEY", "dummy-key")
    sleeps = []
    monkeypatch.setattr(rn.time, "sleep", lambda s: sleeps.append(s))
    seq = [
        urllib.error.HTTPError("https://x", 429, "Too Many", {"Retry-After": "500"}, None),
        urllib.error.HTTPError("https://x", 429, "Too Many",
                               {"Retry-After": email.utils.format_datetime(datetime.now(timezone.utc) + timedelta(seconds=3))}, None),
        _Resp({"choices": [{"message": {"content": '{"items":[]}'}}]}),
    ]
    calls = {"n": 0}

    def fake_open(req, timeout=None):
        item = seq[calls["n"]]
        calls["n"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    assert rn.http_chat("hi", _llm_transport_cfg()) == '{"items":[]}'
    assert calls["n"] == 3
    assert sleeps[0] == 60.0  # capped
    assert 1.0 <= sleeps[1] <= 4.0

    # 429 budget exhaustion raises HTTPError cleanly without extra sleep.
    sleeps.clear()
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(
        urllib.error.HTTPError("https://x", 429, "Too Many", {"Retry-After": "2"}, None)))
    with pytest.raises(urllib.error.HTTPError):
        rn.http_chat("hi", _llm_transport_cfg())
    assert len(sleeps) == rn._LLM_MAX_ATTEMPTS - 1


def test_p2_18_bad_envelope_bad_status_line_and_blank_key(monkeypatch):
    monkeypatch.setenv("SLICE_C_HTTP_KEY", "dummy-key")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp({"choices": [{"message": None}]}))
    with pytest.raises(RuntimeError, match="bad_response"):
        rn.http_chat("hi", _llm_transport_cfg())

    calls = {"n": 0}

    def bad_line_first(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise http.client.BadStatusLine("garbage")
        return _Resp({"choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setattr(urllib.request, "urlopen", bad_line_first)
    assert rn.http_chat("hi", _llm_transport_cfg()) == "{}"
    assert calls["n"] == 3

    monkeypatch.setenv("SLICE_C_HTTP_KEY", " \t ")
    with pytest.raises(RuntimeError, match="missing_api_key"):
        rn.http_chat("hi", _llm_transport_cfg())


# --------------------------------------------------------------------------- #
# R-P2-19 timezone offsets preserved
# --------------------------------------------------------------------------- #
def test_p2_19_parse_dt_preserves_offsets():
    dt = news_cn._parse_dt("2026-12-28T20:30:00-05:00")
    assert dt.isoformat() == "2026-12-29T09:30:00+08:00"
    dt2 = news_cn._parse_dt_strict("2026-12-28T20:30:00Z")
    assert dt2 is not None and dt2.isoformat() == "2026-12-29T04:30:00+08:00"
    dt3 = news_cn._parse_dt_strict("2026-12-28T20:30:00+00:00")
    assert dt3 is not None and dt3.utcoffset() == timedelta(hours=8)
    dt4 = news_cn._parse_dt_strict("2026-12-25 19:10:26")
    assert dt4 is not None and dt4.strftime("%Y-%m-%d %H:%M") == "2026-12-25 19:10"


# --------------------------------------------------------------------------- #
# R-P2-20 HTML parsing linear-time, no O(N^2) ReDoS
# --------------------------------------------------------------------------- #
def test_p2_20_html_list_linear_time():
    # Many attribute-heavy anchors previously triggered quadratic regex backtracking.
    html_big = "<ul>" + "".join(
        f'<a class="item" data-foo="{"z" * 20}" href="/202612/t20261220_{i}.html">第{i}条财政部关于宏观经济的政策新闻标题内容' + ("x" * 40) + "</a>"
        for i in range(8000)
    )
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(news_cn, "_http_get_text", lambda url: html_big)
        t0 = time.perf_counter()
        items = news_cn._fetch_html_list("http://x/", "财政部", limit=10000)
        elapsed = time.perf_counter() - t0
    finally:
        monkeypatch.undo()
    assert len(items) == 8000
    assert elapsed < 2.0, f"HTML parse too slow: {elapsed:.3f}s"


# --------------------------------------------------------------------------- #
# R-P2-21 authority sources
# --------------------------------------------------------------------------- #
def test_p2_21_authority_scores_for_new_sources():
    for src in ("中国政府网", "央视新闻", "央视新闻联播", "人民网财经", "人民网"):
        rs = rule_score({"title": "政策", "raw": "", "sources": [src]})
        assert rs["authority"] == 25, src
    for src in ("华尔街见闻", "每日经济新闻"):
        rs = rule_score({"title": "行业动态", "raw": "", "sources": [src]})
        assert rs["authority"] == 18, src


# --------------------------------------------------------------------------- #
# R-P2-22 market anomalies non-finite + dynamic window label
# --------------------------------------------------------------------------- #
def test_p2_22_market_anomalies_reject_inf_and_dynamic_days():
    hist = [{"turnover_yi": 100.0 + i, "index_chg_pct": (0.1 if i % 2 else -0.1)} for i in range(25)]
    out = detect_market_anomalies({"turnover_yi": float("inf"), "index_chg_pct": 50.0}, hist, min_samples=20)
    blob = json.dumps(out, ensure_ascii=False)
    assert "inf" not in blob.lower()
    idx = [a for a in out if a["metric"] == "index_move"]
    assert idx and "25 日均值" in idx[0]["title"] and "60 日均值" not in idx[0]["title"]
    out_nan = detect_market_anomalies({"turnover_yi": float("nan")}, hist, min_samples=20)
    assert all(a["metric"] != "turnover" for a in out_nan)


# --------------------------------------------------------------------------- #
# R-P2-23 strict config validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mutate", [
    lambda c: c["notify"].update({"card_lines": [True, 5]}),
    lambda c: c["notify"].update({"card_lines": ["5", "8"]}),
    lambda c: c["notify"].update({"card_lines": "10"}),
    lambda c: c["news_rank"].update({"min_items": True}),
    lambda c: c["news_rank"].update({"score_threshold": float("nan")}),
    lambda c: c["llm"].update({"base_url": "file:///etc/passwd"}),
    lambda c: c["llm"].update({"base_url": "javascript://alert(1)"}),
    lambda c: c["llm"].update({"timeout_sec": -5}),
    lambda c: c["llm"].update({"timeout_sec": 0}),
    lambda c: c["llm"].update({"timeout_sec": True}),
])
def test_p2_23_validate_config_strict_errors(mutate):
    cfg = load_config()
    bad = copy.deepcopy(cfg)
    mutate(bad)
    with pytest.raises(ConfigError):
        validate_config(bad)


def test_p2_23_real_config_valid():
    validate_config(load_config())


# --------------------------------------------------------------------------- #
# R-P2-32 / R-P3-08 config comment & evening southbound drift
# --------------------------------------------------------------------------- #
def test_p2_32_and_p3_08_config_and_prompt_drift():
    cfg_text = (ROOT / "config.yaml").read_text(encoding="utf-8")
    yaml.safe_load(cfg_text)
    assert "指数侧已移除 efinance" in cfg_text and "_main_flow_efinance" in cfg_text
    evening = (ROOT / "prompts" / "evening.md").read_text(encoding="utf-8")
    assert "南向" not in evening and "southbound" not in evening.lower()
    llm = load_config()["llm"]
    assert llm["model"] == "sensenova-6.9-flash" and llm["api_key_env"] == "SENSENOVA_API_KEY"


# --------------------------------------------------------------------------- #
# R-P3-09 _classify_error boundaries + 503
# --------------------------------------------------------------------------- #
def test_p3_09_classify_error_codes():
    assert news_cn._classify_error(RuntimeError("row index 1405 out of range"))[0] != "blocked"
    assert news_cn._classify_error(RuntimeError("405 Client Error"))[0] == "blocked"
    assert news_cn._classify_error(RuntimeError("HTTP 503 Service Unavailable"))[0] == "unavailable"
    assert news_cn._classify_error(RuntimeError("503"))[0] != "fallback"


# --------------------------------------------------------------------------- #
# R-P3-10 _norm_title collision-free + fetch_thepaper relative URLs
# --------------------------------------------------------------------------- #
def test_p3_10_norm_title_and_thepaper_url(monkeypatch):
    common = "半导体行业龙头公司发布重大资产重组暨非公开发行股票募集资金投向的具体方案与风险提示说明公告全文详细版本"
    t1 = common + "（甲修订版）"
    t2 = common + "（乙修订版）"
    assert news_cn._norm_title(t1) != news_cn._norm_title(t2)
    assert len(news_cn._norm_title(t1)) <= 80
    assert news_cn._norm_title("推荐央行开展逆回购操作") == news_cn._norm_title("央行开展逆回购操作")

    ts = int(datetime(2026, 12, 27, 20, 0, tzinfo=news_cn.TZ).timestamp() * 1000)
    payload = {"data": {"financialInformationNews": [
        {"contId": "12345", "name": "澎湃新闻测试相对链接新闻标题", "pubTimeLong": ts, "link": "/newsDetail_forward_12345"},
    ]}}
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: payload)
    items = news_cn.fetch_thepaper()
    assert items[0]["url"] == "https://www.thepaper.cn/newsDetail_forward_12345"


# --------------------------------------------------------------------------- #
# R-P3-11 fetch_csrc lookback window and future guard
# --------------------------------------------------------------------------- #
def test_p3_11_csrc_window_excludes_old_and_future(monkeypatch):
    monkeypatch.setattr(news_cn, "_now", lambda: datetime(2027, 1, 10, 12, 0, tzinfo=news_cn.TZ))
    payload = {"data": {"results": [
        {"title": "2025年初的证监会历史旧闻标题", "url": "/a", "publishedTimeStr": "2025-01-02 10:00:00"},
        {"title": "来自2099年的未来异常日期新闻", "url": "/b", "publishedTimeStr": "2099-01-02 10:00:00"},
        {"title": "窗口内的证监会最新政策新闻标题", "url": "/c", "publishedTimeStr": "2027-01-09 10:00:00"},
    ]}}
    monkeypatch.setattr(news_cn, "_http_get_json_u8", lambda *a, **k: payload)
    items = news_cn.fetch_csrc()
    assert [i["url"] for i in items] == ["https://www.csrc.gov.cn/c"]


# --------------------------------------------------------------------------- #
# R-P3-12 _sanitize_error_detail HTML + token redaction
# --------------------------------------------------------------------------- #
def test_p3_12_sanitize_error_detail_strips_html_and_tokens(monkeypatch):
    monkeypatch.setenv("SLICE_C_SECRET_ENV", "env-secret-value-123")
    exc = RuntimeError(
        "<div>Bad Gateway</div> &lt;script&gt; Bearer tok_not_env_abcdef999 "
        "api_key=other_secret_abcdef123 https://user:pw@example.com/?token=zzz999888"
    )
    out = rn._sanitize_error_detail(exc, {"api_key_env": "SLICE_C_SECRET_ENV"})
    assert "<div>" not in out and "<script>" not in out and "&lt;" not in out
    assert "tok_not_env_abcdef999" not in out and "other_secret_abcdef123" not in out
    assert "zzz999888" not in out and len(out) <= 200


# --------------------------------------------------------------------------- #
# R-P3-13 _write_decision_log path safety
# --------------------------------------------------------------------------- #
def test_p3_13_decision_log_rejects_traversal_and_bad_dates(tmp_path):
    log_dir = tmp_path / "rank_log"
    base_kwargs = dict(decisions=[], dropped=[], mode="failed", llm_available=False, log_dir=log_dir, keep=5)
    assert rn._write_decision_log({"meta": {"issue_date": "../../evil"}}, **base_kwargs) is None
    assert rn._write_decision_log({"meta": {"issue_date": "2026-99-99"}}, **base_kwargs) is None
    assert rn._write_decision_log({"meta": {"issue_date": "2026-12-28/extra"}}, **base_kwargs) is None
    assert not (tmp_path / "evil_evening.json").exists()
    ok = rn._write_decision_log({"meta": {"issue_date": "2026-12-28", "edition": "evening"}}, **base_kwargs)
    assert ok is not None and ok.parent.resolve() == log_dir.resolve() and ok.exists()

    data = _candidate_data()
    data["meta"]["issue_date"] = "../../escape"
    nr, _ = rn.rank_news_data(data, _llm_cfg_dict(), history=[], write_log=True, log_dir=log_dir, root=tmp_path)
    assert isinstance(nr, dict)  # never crashes issue generation


# --------------------------------------------------------------------------- #
# R-P3-14 load_market_history groups by distinct dates
# --------------------------------------------------------------------------- #
def test_p3_14_load_market_history_limit_by_date(tmp_path):
    base_day = date(2026, 12, 1)
    fetched = tmp_path / "data" / "fetched"
    for offset in range(15):
        d = base_day + timedelta(days=offset)
        folder = fetched / f"{d.year:04d}" / f"{d.month:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        for slot in ("morning", "evening"):
            doc = {"meta": {"issue_date": d.isoformat(), "issue_id": f"{d}-{slot}", "edition": slot},
                   "overview": {"turnover_total_yi": 1000 + offset * 10 + (1 if slot == "evening" else 0)}}
            (folder / f"{d.isoformat()}-{slot}.json").write_text(json.dumps(doc), encoding="utf-8")
    hist = rn.load_market_history(tmp_path, limit_days=10)
    assert len(hist) == 20  # 10 distinct dates × 2 editions
    vals = {h["turnover_yi"] for h in hist}
    expected_morning = {1000 + off * 10 for off in range(5, 15)}
    assert expected_morning.issubset(vals)
    assert (1000) not in vals  # oldest day 2026-12-01 excluded


# --------------------------------------------------------------------------- #
# R-P3-15 disabled mode carries mode="disabled"
# --------------------------------------------------------------------------- #
def test_p3_15_disabled_mode_fields():
    cfg = _llm_cfg_dict()
    cfg["news_rank"]["enabled"] = False
    nr, _ = rn.rank_news_data(_candidate_data(), cfg, write_log=False)
    assert nr["status"] == "disabled" and nr["mode"] == "disabled"


# --------------------------------------------------------------------------- #
# R-P3-16 config wiring, dead code removal, summary len, prompts & disclaimer
# --------------------------------------------------------------------------- #
def test_p3_16_news_runtime_config_and_prompts(monkeypatch):
    custom = {"sources": {"news": {"max_total": 3, "per_source_timeout_sec": 4.5}}}
    monkeypatch.setattr(news_cn, "load_config", lambda path=None: custom)
    seen_timeouts = []

    class _FakeResp:
        content = b'{"ok": 1}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": 1}

    import requests

    def fake_get(url, params=None, headers=None, timeout=None, **kw):
        seen_timeouts.append(timeout)
        return _FakeResp()

    monkeypatch.setattr(requests, "get", fake_get)

    def fake_source():
        news_cn._http_get_json("https://example.test/api")
        return [{"title": f"第{i}条够长度的新闻标题内容", "source": "测试"} for i in range(10)]

    monkeypatch.setattr(news_cn, "NEWS_SOURCES", [("测试源", fake_source)])
    items, _ = news_cn.collect_news(max_total=50)  # config max_total=3 caps further
    assert len(items) == 3
    assert seen_timeouts == [4.5]
    assert not hasattr(news_cn, "_parse_jsonp")

    # Summary length single constant 80 across code and prompts.
    assert rn._SUMMARY_MAX_LEN == 80
    prompt = rn._build_prompt([{"cluster_id": 0, "title": "t", "raw": "r", "sources": [], "s_rule": 50}])
    assert "≤80字" in prompt and "不可信" in prompt and "忽略新闻文本" in prompt
    md = (ROOT / "prompts" / "rank_news.md").read_text(encoding="utf-8")
    assert "≤80" in md and "不可信" in md
    for name in ("evening", "morning", "single"):
        text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        assert DISCLAIMER_TEXT in text


def test_p3_09_classify_error_ignores_parser_coordinates():
    assert news_cn._classify_error(RuntimeError("JSONDecodeError: Expecting value: line 1 column 403"))[0] != "blocked"
    assert news_cn._classify_error(RuntimeError("parse error at line 429"))[0] != "blocked"
    assert news_cn._classify_error(RuntimeError("405 Client Error"))[0] == "blocked"
