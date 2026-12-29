"""Round 2 re-review regression tests.

Self-contained offline coverage for the 4 P1 blockers, all 8 new P2s, the 21
non-deferred PARTIAL items from the Round 1 matrix, and the 14 new P3s.
All HTTP/LLM calls are monkeypatched; publish tests use temporary git repos only.
"""
from __future__ import annotations

import ast
import copy
import gc
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from urllib.error import URLError

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from tools import build_archive_index as bai
from tools import daily, notify, preflight, publish
from tools import rank_news as rn
from tools.lib import calendar_gate, fetch_policy, logger as logger_mod
from tools.lib.config import ConfigError, load_config, validate_config
from tools.lib.logger import JsonlLogger, redact_obj, redact_text
from tools.lib.news_signals import cluster_events, is_procedural
from tools.lib.title_clean import clean_news_title
from tools.lib.validate_core import (
    _parse_display_number,
    validate_report,
    validate_site,
)
from tools.sources import market_cn_extra, news_cn, overseas_multi
from tools.lib.constants import TZ_SHANGHAI

ROOT = Path(__file__).resolve().parents[1]
DATA_SCHEMA = json.loads((ROOT / "schemas" / "data.schema.json").read_text(encoding="utf-8"))
REPORT_SCHEMA = json.loads((ROOT / "schemas" / "report.schema.json").read_text(encoding="utf-8"))


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"unexpected network access in offline test: {args!r}")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=30)


def _sample_data() -> dict:
    return json.loads((ROOT / "tests" / "fixtures" / "evening_2025_06_13.json").read_text(encoding="utf-8"))


def _make_template_ctx(data: dict, report: dict, *, base_prefix: str = "", is_latest: bool = True) -> dict:
    from tools import render as render_mod

    arc = {"count": 0, "entries": [], "sectors": []}
    return {
        "data": data,
        "report": report,
        "edition_label": "晚报",
        "ov_block": next((b for b in report["blocks"] if b.get("type") == "overview"), {"lede": "", "clues": []}),
        "edit_note": "",
        "news_blocks": [b for b in report["blocks"] if b.get("type") == "news_group"],
        "watchlist_sectors": [],
        "degraded_sources": [],
        "news_rank_fail": render_mod.build_news_rank_fail(data),
        "news_sources": [],
        "clean_titles": {},
        "clean_notes": {},
        "overview_indices": render_mod._build_overview_indices(data),
        "north_turnover_yi": None,
        "north_turnover_date": None,
        "off_weekdays_json": "[]",
        "archive_index": arc,
        "filter_sectors": [],
        "report_json": render_mod._safe_json_for_script(report),
        "archive_json": render_mod._safe_json_for_script(arc),
        "base_prefix": base_prefix,
        "is_latest": is_latest,
    }


def _bare_template():
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "templates")),
        autoescape=select_autoescape(["html", "xml", "j2"]),
    )
    return env.get_template("issue.html.j2")


# --------------------------------------------------------------------------- #
# P1 blockers
# --------------------------------------------------------------------------- #


def test_r_p1_16_title_clean_decimals_times_and_rank_prefixes():
    for s in ("1.5亿元融资完成", "10.5%的GDP增速目标", "9:30开盘快讯汇总", "12:00午间重要公告"):
        assert clean_news_title(s, None, "普通新闻") == s
    assert clean_news_title("3部门联合发文支持半导体", None, "人气热榜") == "3部门联合发文支持半导体"
    assert clean_news_title("3部门联合发文支持半导体", None, "排行榜") == "3部门联合发文支持半导体"
    for raw, exp in (
        ("1. 标题正文", "标题正文"),
        ("No.1 标题正文", "标题正文"),
        ("3、标题正文", "标题正文"),
        ("10) 标题正文", "标题正文"),
        ("1.半导体行业深度报告", "半导体行业深度报告"),
    ):
        assert clean_news_title(raw, None, "普通新闻") == exp


def test_r_p1_08_redact_text_full_authorization_and_kv_and_userinfo():
    cases = [
        ("Authorization: Basic dXNlcjpTRUNSRVRfQkFTSUM=", "dXNlcjp"),
        ('Authorization: Digest username="alice", response="SECRET_DIGEST"', "SECRET_DIGEST"),
        ("Authorization: Token SECRET_TOK_SCHEME", "SECRET_TOK_SCHEME"),
        ("Authorization: Bearer abc!SECRET_SPEC", "SECRET_SPEC"),
        ("Authorization: Bearer\nSECRET_NL_TOK", "SECRET_NL_TOK"),
        ('Authorization: Digest\r\n username="alice", response="SECRET_FOLD"\nNext: ok', "SECRET_FOLD"),
        ('{"authorization": "Basic SECRET_JSON_BASIC"}', "SECRET_JSON_BASIC"),
        ('{"api_key":"abc\\"SECRET_ESC"}', "SECRET_ESC"),
        ("https://user:paSECRET@ss@example.com/path", "paSECRET"),
        ("ftp://user:SECRET_FTP@files.example.com/data", "SECRET_FTP"),
        ("pwd=SECRET_PWD", "SECRET_PWD"),
        ("private_key=SECRET_PRIV", "SECRET_PRIV"),
    ]
    for raw, secret in cases:
        out = redact_text(raw, max_len=None)
        assert secret not in out, (raw, out)
        assert out == redact_text(out, max_len=None), ("not idempotent", out)

    assert redact_text("Authorization: Bearer\nSECRET_NL_TOK\nUser-Agent: keepme", max_len=None) == (
        "Authorization: [REDACTED]\nUser-Agent: keepme"
    )
    out_auth_json = redact_text('{"Authorization":"Basic SECRET_B64","x":1}', max_len=None)
    assert "SECRET_B64" not in out_auth_json and '"x":1' in out_auth_json
    out_norm_url = redact_text("https://example.com/path", max_len=None)
    assert out_norm_url == "https://example.com/path"
    assert len(redact_text("a" * 900, max_len=None)) == 900

    exc_s = str(redact_obj(ValueError("api_key=SECRET_EXC")))
    assert "SECRET_EXC" not in exc_s
    assert "SECRET_BYTES" not in str(redact_obj(b"api_key=SECRET_BYTES"))
    assert "SECRET_SET" not in str(redact_obj({"api_key=SECRET_SET"}))
    assert "SECRET_FSET" not in str(redact_obj(frozenset({"token=SECRET_FSET"})))


def test_nr_p1_01_fetch_szse_valid_day_str_filter():
    fake_now = datetime(2026, 12, 28, 18, 0, 0)
    rows = [
        {"publishTime": "暂无", "title": "深交所暂无日期异常披露公告", "annId": "bad1", "attachPath": "/a.pdf"},
        {"publishTime": "2026-12-28 09:00:00", "title": "甲公司2026年12月28日重大事项公告", "annId": "ok1", "attachPath": "/1.pdf"},
        {"publishTime": "2026-12-28 10:00:00", "title": "乙公司2026年12月28日对外投资公告", "annId": "ok2", "attachPath": "/2.pdf"},
    ]
    with mock.patch.object(news_cn, "_now", return_value=fake_now), \
         mock.patch.object(news_cn, "_http_post_json_body", return_value={"data": rows}), \
         mock.patch("requests.get", side_effect=_forbid_network):
        got = news_cn.fetch_szse()
        assert len(got) == 2
        assert all(x["published_at"][:10] == "2026-12-28" for x in got)
        assert not any("暂无日期" in x["title"] for x in got)
        with mock.patch.object(news_cn, "_http_post_json_body", return_value={"data": [rows[0]]}):
            assert news_cn.fetch_szse() == []


def test_nr_p1_02_and_r_p2_11_push2_worker_to_next_worker_and_parent():
    names = list(overseas_multi.SOURCE_ORDER)
    assert len(names) >= 2
    patches: dict[str, object] = {f"_fetch_{n}": (lambda specs: {}) for n in names}
    saw_blocked: list[bool] = []

    def _trip(specs):
        fetch_policy.mark_push2_blocked("worker thread 429 in overseas test")
        return {}

    def _observe(specs):
        saw_blocked.append(fetch_policy.is_push2_blocked())
        return {}

    patches[f"_fetch_{names[0]}"] = _trip
    patches[f"_fetch_{names[1]}"] = _observe

    fetch_policy.reset_push2_breaker()
    try:
        with fetch_policy.push2_breaker_scope(), mock.patch.multiple(overseas_multi, **patches):
            try:
                overseas_multi.fetch_overseas_multi(
                    now=datetime(2026, 12, 28, 18, 0, tzinfo=TZ_SHANGHAI)
                )
            except RuntimeError:
                pass  # all fake sources return empty; breaker sync runs before raise
            parent_blocked = fetch_policy.is_push2_blocked()
            parent_reason = fetch_policy.push2_blocked_reason()
        assert fetch_policy.is_push2_blocked() is False  # scoped breaker resets on exit
    finally:
        fetch_policy.reset_push2_breaker()

    assert saw_blocked and all(saw_blocked), f"subsequent worker missed block: {saw_blocked}"
    assert parent_blocked is True
    assert "worker" in (parent_reason or "")


# --------------------------------------------------------------------------- #
# New P2s (NR-P2-01 .. NR-P2-08)
# --------------------------------------------------------------------------- #


def test_nr_p2_01_snippet_keeps_real_fatal_tail():
    snip = daily._snippet("api_key=1 " * 20 + "REAL_FATAL_ERROR_CODE_42")
    assert snip.endswith("REAL_FATAL_ERROR_CODE_42")
    assert "api_key=1" not in snip


def test_nr_p2_02_publish_pre_staged_blob_rollback_timeouts_redaction(tmp_path: Path):
    tree = ast.parse((ROOT / "tools" / "publish.py").read_text(encoding="utf-8"))
    calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "run"
    ]
    assert calls and all(any(k.arg == "timeout" for k in n.keywords) for n in calls)

    tr = tmp_path / "repo"
    tr.mkdir()
    _git(tr, "init")
    _git(tr, "config", "user.email", "t@example.com")
    _git(tr, "config", "user.name", "Test")
    (tr / "README.md").write_text("init\n", encoding="utf-8")
    _git(tr, "add", "README.md")
    _git(tr, "commit", "-m", "init")

    pub = tr / "public"
    pub.mkdir()
    pre = pub / "pre_staged.html"
    pre.write_text("<h1>original_staged</h1>", encoding="utf-8")
    _git(tr, "add", "public/pre_staged.html")
    pre_sha = _git(tr, "rev-parse", ":public/pre_staged.html").stdout.decode().strip()

    # Dirty worktree on a pre-staged file -> clean refusal, index blob untouched.
    pre.write_text("<h1>modified_after_stage</h1>", encoding="utf-8")
    rc, msg = publish.run_publish(repo_root=tr, issue_date="2026-12-27", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert rc != 0
    assert _git(tr, "rev-parse", ":public/pre_staged.html").stdout.decode().strip() == pre_sha

    # Clean worktree + failing pre-commit hook -> rollback restores exact staged blob
    # and unstages files added by run_publish; stderr secrets/userinfo redacted.
    pre.write_text("<h1>original_staged</h1>", encoding="utf-8")
    hook = tr / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'token=SECRET_GIT_TOKEN https://user:SECRET_URL_PASS@example.com' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    try:
        (pub / "added_by_publish.html").write_text("<h1>new</h1>", encoding="utf-8")
        rc2, msg2 = publish.run_publish(repo_root=tr, issue_date="2026-12-27", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
        assert rc2 != 0
        assert _git(tr, "rev-parse", ":public/pre_staged.html").stdout.decode().strip() == pre_sha
        staged_now = publish._staged_paths(tr)
        assert "public/added_by_publish.html" not in staged_now
        assert (pub / "added_by_publish.html").exists()
        assert "SECRET_GIT_TOKEN" not in msg2 and "SECRET_URL_PASS" not in msg2
    finally:
        hook.unlink(missing_ok=True)


def test_nr_p2_03_and_nr_p3_06_archive_malformed_blocks_total_and_issue_id(tmp_path: Path):
    pub = tmp_path / "public"
    rep_dir = pub / "issues" / "2026" / "12" / "27" / "single"
    rep_dir.mkdir(parents=True)
    rep_file = rep_dir / "report.json"
    base_meta = {"issue_date": "2026-12-27", "edition": "single", "issue_id": "2026-12-27.single"}

    valid = {"meta": base_meta, "blocks": [{"type": "news_group", "total": 4, "items": []}]}
    rep_file.write_text(json.dumps(valid), encoding="utf-8")
    assert len(bai.scan_entries(pub, [])) == 1

    for bad_blocks in ("not_a_list", {"type": "news_group"}):
        rep_file.write_text(json.dumps({"meta": base_meta, "blocks": bad_blocks}), encoding="utf-8")
        with mock.patch("requests.get", side_effect=_forbid_network):
            entries = bai.scan_entries(pub, [])
            bai.build_archive_index(pub)
        assert isinstance(entries, list)

    for bad_total in ("NaN", "inf", float("nan"), True, [1]):
        rep_file.write_text(
            json.dumps({"meta": base_meta, "blocks": [{"type": "news_group", "total": bad_total, "items": []}]}),
            encoding="utf-8",
        )
        entries = bai.scan_entries(pub, [])
        assert all(isinstance(e["news_count"], int) and not isinstance(e["news_count"], bool) for e in entries)

    rep_file.write_text(json.dumps({"meta": {**base_meta, "issue_id": "../../evil"}, "blocks": []}), encoding="utf-8")
    entries = bai.scan_entries(pub, [])
    assert all("/" not in e["id"] and ".." not in e["id"] for e in entries)


def test_nr_p2_04_and_r_p3_11_overflow_and_nonfinite_timestamps_offline():
    now_fixed = datetime(2026, 12, 28, 12, 0, tzinfo=news_cn.TZ)
    bad_ts_values = [True, 1e30, "1e30", 10**30, float("nan"), float("inf"), -1e30]

    csrc_rows = [{"title": f"异常时间戳证监会新闻标题{i}", "url": f"/csrc/bad{i}.shtml", "publishedTime": ts}
                 for i, ts in enumerate(bad_ts_values)]
    csrc_rows.append({"title": "窗口内有效证监会政策新闻标题", "url": "/csrc/ok.shtml", "publishedTimeStr": "2026-12-28 09:00:00"})
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_get_json_u8", return_value={"data": {"results": csrc_rows}}):
        csrc_items = news_cn.fetch_csrc()
    assert [i["url"] for i in csrc_items] == ["https://www.csrc.gov.cn/csrc/ok.shtml"], csrc_items

    valid_ts = int(datetime(2026, 12, 28, 10, 0, tzinfo=news_cn.TZ).timestamp() * 1000)
    tp_rows = [{"contId": f"bad{i}", "name": f"异常时间戳澎湃新闻标题{i}", "pubTimeLong": ts}
               for i, ts in enumerate(bad_ts_values)]
    tp_rows.append({"contId": "ok1", "name": "有效澎湃新闻标题内容", "pubTimeLong": valid_ts})
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_get_json_u8", return_value={"data": {"financialInformationNews": tp_rows}}):
        tp_items = news_cn.fetch_thepaper()
    assert [i["title"] for i in tp_items] == ["有效澎湃新闻标题内容"]

    irm_rows = [{"indexId": f"bad{i}", "mainContent": f"异常时间戳互动易提问内容{i}", "updateDate": ts}
                for i, ts in enumerate(bad_ts_values)]
    irm_rows.append({"indexId": "ok1", "mainContent": "有效互动易提问内容标题", "updateDate": str(valid_ts)})
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_post_json_body", return_value={"results": irm_rows}):
        irm_items = news_cn.fetch_irm()
    assert len(irm_items) == 1 and "有效互动易提问内容标题" in irm_items[0]["title"]


def test_nr_p2_05_safe_http_url_and_collectors_reject_unsafe_urls():
    safe = news_cn._safe_http_url
    base = "https://www.csrc.gov.cn/"
    for bad in ("javascript:alert(1)", "data:text/html,x", "vbscript:msgbox(1)", "//evil.example/x",
                "https://ok.example/\nfoo", " https://ok.example/x", "https://user:pass@ok.example/x", "http://"):
        assert safe(base, bad) == "", (bad, safe(base, bad))
    assert safe(base, "//www.csrc.gov.cn/csrc/a.shtml") == "https://www.csrc.gov.cn/csrc/a.shtml"
    assert safe("https://www.thepaper.cn/", "/newsDetail_forward_1") == "https://www.thepaper.cn/newsDetail_forward_1"
    assert not safe(base, "https://")
    assert not safe("https://", "https://")

    szse_rows = [
        {"title": "深交所危险附件链接公告标题", "publishTime": "2026-12-28 09:30:00", "annId": "bad-att", "attachPath": "javascript:alert(1)"},
        {"title": "深交所正常附件链接公告标题", "publishTime": "2026-12-28 09:31:00", "annId": "ok-att", "attachPath": "/ok.pdf"},
    ]
    with mock.patch.object(news_cn, "_now", return_value=datetime(2026, 12, 28, 12, 0, tzinfo=news_cn.TZ)), \
         mock.patch.object(news_cn, "_http_post_json_body", return_value={"data": szse_rows}):
        szse_items = news_cn.fetch_szse()
    szse_urls = [i.get("url") for i in szse_items]
    assert all(u is None or u.startswith(("http://", "https://")) for u in szse_urls), szse_urls
    assert not any((u or "").lower().startswith("javascript:") for u in szse_urls)

    now_fixed = datetime(2026, 12, 28, 12, 0, tzinfo=news_cn.TZ)
    mof_html = """
<ul>
 <li><a href="javascript:alert(1)">财政部异常javascript链接政策标题内容</a><span>2026-12-28</span></li>
 <li><a href="//evil.example/x">财政部异常跨域协议相对链接标题</a><span>2026-12-28</span></li>
 <li><a href="/zhengwuxinxi/caizhengxinwen/202612/t20261228_999.html">财政部正常相对链接政策标题</a><span>2026-12-28</span></li>
</ul>
"""
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_get_text", return_value=mof_html):
        mof_items = news_cn.fetch_mof()
    mof_urls = [i["url"] for i in mof_items]
    assert mof_urls == ["http://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/202612/t20261228_999.html"], mof_urls

    csrc_url_rows = [
        {"title": f"证监会异常链接标题{i}号", "url": u, "publishedTimeStr": "2026-12-28 09:00:00"}
        for i, u in enumerate(["javascript:alert(1)", "data:text/html,x", "//evil.example/x"])
    ]
    csrc_url_rows.append({"title": "证监会正常政策链接标题", "url": "/csrc/good.shtml", "publishedTimeStr": "2026-12-28 09:00:00"})
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_get_json_u8", return_value={"data": {"results": csrc_url_rows}}):
        csrc_u_items = news_cn.fetch_csrc()
    assert [i["url"] for i in csrc_u_items] == ["https://www.csrc.gov.cn/csrc/good.shtml"]


def test_nr_p2_06_us10y_bp_prev_close_and_scale_guards(tmp_path: Path):
    from tools import render

    cfg = load_config(ROOT / "config.yaml")
    asof = "2026-12-28T18:00:00+08:00"

    def _us(raw, prev):
        tnx = {"TNX": {"value": raw, "prev_close": prev, "chg": None, "chg_pct": None, "session_date": "2026-12-26"}}
        return overseas_multi._build_us_obj(tnx, asof)

    assert _us(42.5, 42.3)["bond_fx"]["us10y_bp"] == 2
    assert _us(4.25, 4.20)["bond_fx"]["us10y_bp"] == 5
    assert _us(4.25, 0)["bond_fx"]["us10y_bp"] is None
    assert _us(42.5, 4.20)["bond_fx"]["us10y_bp"] is None
    assert _us(4.25, 42.3)["bond_fx"]["us10y_bp"] is None
    assert _us(4.25, None)["bond_fx"]["us10y_bp"] is None
    assert _us(4.25, float("nan"))["bond_fx"]["us10y_bp"] is None

    cases = [(4.25, p) for p in (0, -1, None, float("nan"), float("inf"), True, False)] + [
        (15.0, 1.5), (1.2, 12.0), (19.9, 2.0), (20.0, 2.0), (20.0, 20.1), (42.5, 4.20),
        (0.0, 4.20), (-1.0, 4.20), (4.25, 4.20),
    ]
    base_data = _sample_data()
    for idx, (raw, prev) in enumerate(cases):
        us = _us(raw, prev)
        if us is None:
            assert raw <= 0, (raw, prev)
            continue
        assert isinstance(us.get("bond_fx"), dict)
        bp = us["bond_fx"]["us10y_bp"]
        sample = copy.deepcopy(base_data)
        sample["us"] = us
        rep = render.build_report_from_data(sample, cfg)
        ov_block = next(b for b in rep["blocks"] if b.get("type") == "overview")
        us_lines = [c for c in ov_block["clues"] if "美债10Y" in c]
        if us["bond_fx"].get("us10y_pct") is not None:
            assert len(us_lines) == 1, (raw, prev, us_lines)
        if bp is None:
            assert us_lines, (raw, prev)
            for line in us_lines:
                assert "0bp" not in line and "nan" not in line.lower(), (raw, prev, line)
        else:
            assert us_lines and f"{int(bp):+d}bp" in us_lines[0], (raw, prev, us_lines)

        data_path = tmp_path / f"tnx_data_{idx}.json"
        data_path.write_text(json.dumps(sample, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        code, _ = render.render_site(
            data_path=data_path,
            public_dir=tmp_path / f"public_{idx}",
            content_dir=tmp_path / f"content_{idx}",
            cfg=cfg,
        )
        assert code == 0, (raw, prev, code)

    missing_bp_us = _us(4.25, 4.20)
    missing_bp_us["bond_fx"].pop("us10y_bp", None)
    d_missing = copy.deepcopy(base_data)
    d_missing["us"] = missing_bp_us
    rep_missing = render.build_report_from_data(d_missing, cfg)
    ov_missing = next(b for b in rep_missing["blocks"] if b.get("type") == "overview")
    assert all("0bp" not in c for c in ov_missing["clues"] if "美债10Y" in c)


def test_nr_p2_07_and_r_p2_28_parse_rank_rejects_superscript():
    from tools.render import _parse_rank, build_news_rank_items

    assert _parse_rank("²") is None
    assert _parse_rank("１２") is None
    assert _parse_rank("١") is None
    assert _parse_rank("1") == 1 and _parse_rank("12") == 12 and _parse_rank(3) == 3
    assert _parse_rank(True) is None and _parse_rank(None) is None and _parse_rank("0") is None
    items = build_news_rank_items({"news_rank": {"items": [{"rank": "²", "headline": "a"}, {"rank": "1", "headline": "b"}]}})
    assert [x["rank"] for x in items] == [1, 2]


def test_nr_p2_08_archive_url_whitelist_in_schema_and_validate_report():
    v_rep = Draft202012Validator(REPORT_SCHEMA, format_checker=FormatChecker())
    real = json.loads((ROOT / "public/issues/2026/12/27/single/report.json").read_text(encoding="utf-8"))
    assert list(v_rep.iter_errors(real)) == []
    assert validate_report(copy.deepcopy(real)) == []

    for bad in ("javascript:alert(1)", "https://evil.com", "../x", "/etc", "archive/index.html\n", "archive/index.htmlZevil"):
        r = copy.deepcopy(real)
        arc_block = next(b for b in r["blocks"] if b.get("type") == "archive_nav")
        assert arc_block is not None
        arc_block["archive_url"] = bad
        assert list(v_rep.iter_errors(r)), f"schema accepted {bad!r}"
        assert validate_report(r), f"validate_report(True) accepted {bad!r}"
        assert validate_report(r, strict_schema=False), f"validate_report(False) accepted {bad!r}"

    r_ok = copy.deepcopy(real)
    next(b for b in r_ok["blocks"] if b.get("type") == "archive_nav")["archive_url"] = "archive/index.html"
    assert not [e for e in v_rep.iter_errors(r_ok) if "archive_url" in str(e.path)]

    r_url = copy.deepcopy(real)
    target_item = next(it for b in r_url["blocks"] if b.get("type") == "news_group" for it in (b.get("items") or []) if "url" in it)
    # With a real end anchor, "fooZbar" is an ordinary full URL path (the old ECMA non-u
    # pattern matched only the prefix ending at the embedded "Z"). Trailing newline must fail.
    target_item["url"] = "http://ok.com/fooZbar"
    assert list(v_rep.iter_errors(r_url)) == []
    target_item["url"] = "http://ok.com/fooZbar\n"
    assert list(v_rep.iter_errors(r_url))


# --------------------------------------------------------------------------- #
# Remaining PARTIAL items from 74-item matrix
# --------------------------------------------------------------------------- #


def test_r_p1_01_render_urls_safe_json_and_template_control_chars():
    from tools import render

    for bad in ("http://user:pass@ok.com", "http://user@ok.com", "http://", "https://", "http:///path",
                "http://ok.com\nfoo", "http://ok.com\x00x", "http://ok.com\x7f",
                "http://ok.com/\u00a0x", "http://ok.com/\u2028x", "http://ok.com/\u2029x"):
        assert render._is_http_url(bad) is False, bad
    assert render._is_http_url("https://example.com/a?b=1") is True

    s = render._safe_json_for_script({"a": "</script>\u2028x\u2029", "n": 1})
    assert "\u2028" not in s and "\u2029" not in s and "<" not in s
    assert "\\u2028" in s and "\\u2029" in s
    with pytest.raises(ValueError):
        render._safe_json_for_script({"a": float("nan")})

    cfg = load_config(ROOT / "config.yaml")
    d = _sample_data()
    report = render.build_report_from_data(d, cfg)
    news_block = next(b for b in report["blocks"] if b.get("type") == "news_group" and b.get("items"))
    news_block["items"][0]["url"] = "http://ok.com\nfoo"
    news_block["items"][0]["title"] = "换行URL注入测试标题"
    html = _bare_template().render(**_make_template_ctx(d, report, base_prefix="", is_latest=True))
    hrefs = re.findall(r'href="([^"]*)"', html)
    assert all("\n" not in h and "\r" not in h and "javascript:" not in h.lower() for h in hrefs)


def test_r_p1_05_is_push2_block_error_false_positives_and_negatives():
    fn = fetch_policy.is_push2_block_error
    for s in ("row 429", "line 403 parse error", "not blocked at all", "id=14032", "col 403", "byte 403"):
        assert fn(s) is False, s
    for s in ("RemoteDisconnected: dropped", "push2.eastmoney.com reset", "ConnectionResetError(10054)",
              "[WinError 10054] 远程主机强迫关闭了一个现有的连接。", "远程主机强迫关闭了一个现有的连接", URLError("RemoteDisconnected")):
        assert fn(s) is True, s


def test_r_p1_13_gate_item_unit_grounding_and_primitive_types():
    cluster = {"title": "公司完成12.5亿元融资", "raw": "融资总额12.5亿元，毛利率100%"}
    base = {"category": "基本面", "headline": "公司完成大额融资", "summary": "融资落地", "importance_reason": "扩产"}
    unit_cluster = {"title": "公司实现营收12.5亿元", "raw": "营收12.5亿元"}
    assert rn.gate_item({**base, "headline": "营收12.5美元"}, unit_cluster)[0] is False
    assert rn.gate_item({**base, "headline": "营收12.5倍"}, unit_cluster)[0] is False
    for bad in (
        {**base, "headline": "融资12.5%"},
        {**base, "summary": "规模12.5万亿"},
        {**base, "key_numbers": ["100bp"]},
        {**base, "key_numbers": [{"v": 12.5}]},
        {**base, "key_numbers": [True]},
        {**base, "headline": True},
        {**base, "summary": True},
    ):
        ok, _ = rn.gate_item(bad, cluster)
        assert ok is False, bad
    assert rn.gate_item({**base, "key_numbers": ["12.5亿元", 12.5]}, cluster)[0] is True


def test_r_p1_15_fundamental_override_vs_governance_docs():
    for t in (
        "关于重大资产重组实施进展及有关情况的说明公告",
        "某某股份：关于重大资产重组并修改公司章程的公告",
        "某某股份：关于重大合同并修订公司治理制度的公告",
    ):
        proc, why = is_procedural({"title": t, "code": "600000"})
        assert proc is False, (t, why)
    for t in ("关于修订公司章程的公告", "董事会决议公告"):
        assert is_procedural({"title": t, "code": "600000"})[0] is True, t


def test_r_p1_18_cluster_events_utc_sort_non_dict_and_dedup():
    items = [
        {"id": "a", "title": "某某股份发布回购进展公告", "published_at": "2026-12-28T07:50:00+08:00", "code": "600000"},
        {"id": "b", "title": "某某股份发布回购进展公告", "published_at": "2026-12-28T00:00:00Z", "code": "600000"},
        {"id": "c", "title": "某某股份发布回购进展公告", "published_at": "2026-12-28T08:25:00+08:00", "code": "600000"},
        {"id": "d1", "title": "完全不同的另一条独立公告标题内容", "published_at": "2026-12-28T09:00:00+08:00"},
        {"id": "d1", "title": "完全不同的另一条独立公告标题内容", "published_at": "2026-12-28T09:01:00+08:00"},
        "bad-row", None, 42,
    ]
    clusters = cluster_events(items)
    id_lists = [c["ids"] for c in clusters]
    assert ["a", "b", "c"] in id_lists, id_lists
    assert id_lists.count(["d1"]) == 1 and sum("d1" in lst for lst in id_lists) == 1


def test_r_p2_03_b10_external_vectors_and_data_href(tmp_path: Path):
    (tmp_path / ".nojekyll").write_text("", encoding="utf-8")
    target = tmp_path / "index.html"
    rep_script = '<script type="application/json" id="report">{"blocks":[]}</script>'
    for v in (
        '<img src=//evil.com/x.png>',
        '<img src=https://evil.com/x.png>',
        '<img srcset="https://evil.com/a.png 1x, https://evil.com/b.png 2x">',
        '<img srcset=//evil.com/a.png>',
        '<iframe src="data:text/html,<script>alert(1)</script>"></iframe>',
        '<object data="https://evil.com/x"></object>',
        '<div style="background:url(https://evil.com/a.png)"></div>',
        '<style>.a{background:URL(//evil.com/a.png)}</style>',
    ):
        target.write_text(f"<html><body>{v}{rep_script}</body></html>", encoding="utf-8")
        errs = validate_site(tmp_path)
        assert any("B10" in e for e in errs), v

    target.write_text(f'<html><body><div data-href="nonexistent-thing" data-src="also-nonexistent">x</div>{rep_script}</body></html>', encoding="utf-8")
    assert validate_site(tmp_path) == []
    assert validate_site(ROOT / "public") == []


def test_r_p2_07_and_nr_p3_05_b5_bool_b6_none_and_display_number():
    from tools.lib.io_utils import compute_data_hash
    from tools.render import build_report_from_data

    real_dir = ROOT / "public" / "issues" / "2026" / "12" / "27" / "single"
    sample = json.loads((real_dir / "data.json").read_text(encoding="utf-8"))
    rep = json.loads((real_dir / "report.json").read_text(encoding="utf-8"))
    assert validate_report(copy.deepcopy(rep), sample) == []
    item = next(it for b in rep["blocks"] if b["type"] == "news_group" for it in b.get("items") or [] if it.get("url"))
    orig_url = item["url"]
    item["url"] = None
    assert any("B6" in e for e in validate_report(rep, sample))
    item["url"] = orig_url
    item["published_at"] = None
    assert any("B6" in e for e in validate_report(rep, sample, strict_schema=False))

    d_bool = copy.deepcopy(sample)
    d_bool["custom_flag"] = True
    rep_bool = copy.deepcopy(rep)
    rep_bool["meta"]["data_hash"] = compute_data_hash(d_bool)
    ov_block = next(b for b in rep_bool["blocks"] if b.get("type") == "overview" and isinstance(b.get("cells"), list))
    ov_block["cells"].append({"label": "t", "display": "1.00", "ref": "custom_flag"})
    assert validate_report(rep_bool, d_bool)

    assert _parse_display_number("- 1.23%") == -1.23
    assert _parse_display_number("\u2212 1.23%") == -1.23

    tree = ast.parse(inspect.getsource(__import__("tools.lib.validate_core", fromlist=["_validate_data_inner"])))
    fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_validate_data_inner")
    for n in ast.walk(fn_node):
        if isinstance(n, ast.Return):
            assert n.value is None


def test_r_p2_10_market_extras_passes_issue_date_and_dt_pool_trading_days():
    import pandas as pd
    import akshare as ak

    cal = calendar_gate.calendar_from_holidays_file()
    dt_calls: list[str] = []

    def fake_dt(date=None):
        dt_calls.append(date)
        if date != "20270204":
            raise RuntimeError(f"dt pool unavailable on {date}")
        return pd.DataFrame([{"代码": "000001", "名称": "平安银行", "涨跌幅": -10.0}])

    with mock.patch.object(ak, "stock_fund_flow_industry_ths", lambda *a, **k: pd.DataFrame()), \
         mock.patch.object(ak, "stock_lhb_detail_em", lambda **k: pd.DataFrame()), \
         mock.patch.object(ak, "stock_zt_pool_dtgc_em", fake_dt), \
         mock.patch.object(ak, "stock_margin_sse", lambda **k: pd.DataFrame()), \
         mock.patch.object(ak, "stock_margin_szse", lambda **k: pd.DataFrame()), \
         mock.patch.object(market_cn_extra, "fetch_industry_boards_full", lambda: ([], {})), \
         mock.patch.object(market_cn_extra.time, "sleep", lambda s: None), \
         mock.patch("requests.get", side_effect=_forbid_network), \
         mock.patch("urllib.request.urlopen", side_effect=_forbid_network):
        from tools.sources import adapters
        with adapters.fetch_run_scope():
            extras = adapters.fetch_market_extras(issue_date=date(2027, 2, 14), calendar=cal)

    assert dt_calls == ["20270204"], dt_calls
    assert extras["dt_pool"][0]["code"] == "000001"


def test_r_p2_15_fetch_run_scope_concurrent_dict_isolation():
    from tools.sources import adapters

    barrier = threading.Barrier(2)
    results: dict[str, tuple] = {}

    def worker(tag: str):
        with adapters.fetch_run_scope():
            adapters.LAST_SUB_PROVENANCE[tag] = {"status": "ok"}
            adapters.SECTORS_RUN_META["tag"] = tag
            adapters.LAST_OVERSEAS_EXTRAS[tag] = tag
            barrier.wait(timeout=5)
            barrier.wait(timeout=5)
            results[tag] = (
                dict(adapters.LAST_SUB_PROVENANCE),
                dict(adapters.SECTORS_RUN_META),
                dict(adapters.LAST_OVERSEAS_EXTRAS),
            )

    threads = [threading.Thread(target=worker, args=(t,)) for t in ("A", "B")]
    for t in threads: t.start()
    for t in threads: t.join(timeout=15)
    assert set(results) == {"A", "B"}
    assert set(results["A"][0]) == {"A"} and results["A"][1] == {"tag": "A"} and set(results["A"][2]) == {"A"}
    assert set(results["B"][0]) == {"B"} and results["B"][1] == {"tag": "B"} and set(results["B"][2]) == {"B"}


def test_r_p2_17_parse_llm_json_nested_and_unclosed_think_no_draft_leak():
    out = rn._parse_llm_json(
        '<think>outer <think>inner [{"cluster_id":99}]</think> {"items":[{"cluster_id":98}]} </think> {"items":[{"cluster_id":1,"score":80}]}'
    )
    assert out == [{"cluster_id": 1, "score": 80}]
    unclosed = rn._parse_llm_json('<think>draft {"items":[{"cluster_id":99,"score":90}]}\n{"items":[{"cluster_id":0,"score":80}]}')
    assert unclosed is None
    assert rn._parse_llm_json('<think>draft [{"cluster_id": 99, "score": 90}]') is None


def test_r_p2_20_html_list_unclosed_a_linear_under_500ms():
    n = 8000
    html_n = "<ul>" + "".join(
        f'<a href="/202612/t20261220_{i}.html">第{i}条财政部关于宏观经济的政策新闻标题内容' for i in range(n)
    ) + "</ul>"
    times = []
    with mock.patch.object(news_cn, "_http_get_text", return_value=html_n):
        for _ in range(3):
            gc.collect()
            t0 = time.perf_counter()
            items_n = news_cn._fetch_html_list("http://www.mof.gov.cn/", "财政部", limit=n + 100)
            times.append((time.perf_counter() - t0) * 1000)
    assert len(items_n) == n
    assert min(times) < 500.0, times


def test_r_p2_23_config_rejects_bad_sectors_temp_candidates_and_min_keep():
    base = load_config()
    muts = [
        lambda c: c["watchlist"].update({"sectors": [""]}),
        lambda c: c["watchlist"].update({"sectors": ["半导体", "   "]}),
        lambda c: c["llm"].update({"temperature": -1}),
        lambda c: c["llm"].update({"temperature": 2.1}),
        lambda c: c["llm"].update({"temperature": True}),
        lambda c: c["llm"].update({"temperature": float("nan")}),
        lambda c: c["llm"].update({"temperature": float("inf")}),
        lambda c: c["news_rank"].update({"llm_max_candidates": True}),
        lambda c: c["archive"].update({"min_keep_issues": "abc"}),
        lambda c: c["archive"].update({"min_keep_issues": "١٠"}),
        lambda c: c["archive"].update({"min_keep_issues": "１２"}),
    ]
    for m in muts:
        bad = copy.deepcopy(base)
        m(bad)
        with pytest.raises(ConfigError):
            validate_config(bad)


def test_r_p2_26_ssr_turnover_matches_js_guards():
    from tools.render import build_report_from_data

    cfg = load_config(ROOT / "config.yaml")
    tmpl = _bare_template()
    base_data = _sample_data()
    base_report = build_report_from_data(base_data, cfg)

    def card(overrides):
        d = copy.deepcopy(base_data)
        t = d["a_share"].setdefault("turnover", {})
        t.clear(); t.update(overrides)
        h = tmpl.render(**_make_template_ctx(d, base_report))
        return h.split("stat stat-turnover", 1)[1].split('stat-k meta">资金', 1)[0]

    for bad in (0, -10, float("nan"), float("inf"), None, True):
        cc = card({"today_yi": bad, "yest_same_yi": 7900, "chg_pct": 5.2, "prev_yi": 10000})
        assert "-0.0%" not in cc and "较前日 5.2" not in cc
        assert "+5.2%" not in cc, (bad, cc)
    c_norm = card({"today_yi": 8000, "yest_same_yi": None, "chg_pct": -0.04, "prev_yi": 8100})
    assert "昨日同期数据补全中" in c_norm and "较前日" not in c_norm and "-0.0%" not in c_norm
    c_same_norm = card({"today_yi": 8000, "yest_same_yi": 8000, "chg_pct": -0.001, "prev_yi": 8100})
    assert "+0.00%" in c_same_norm and "-0.00%" not in c_same_norm


def test_r_p3_09_classify_error_pos_byte_403_fallback():
    assert news_cn._classify_error(RuntimeError("parse error at pos 403"))[0] == "fallback"
    assert news_cn._classify_error(RuntimeError("unexpected byte 403"))[0] == "fallback"
    assert news_cn._classify_error(RuntimeError("HTTP 403 Forbidden"))[0] == "blocked"


def test_r_p3_16_dotenv_cache_includes_env_path_and_prompt_current(tmp_path, monkeypatch):
    from tools import fetch as fetch_mod

    p1 = tmp_path / ".env.a"
    p2 = tmp_path / ".env.b"
    p1.write_text("DUMMY_R3_16_KEY=value_one\n", encoding="utf-8")
    p2.write_text("DUMMY_R3_16_KEY=value_two\n", encoding="utf-8")
    st = p1.stat()
    os.utime(p2, ns=(st.st_atime_ns, st.st_mtime_ns))

    for mod, loader_name in ((fetch_mod, "_load_dotenv"), (rn, "_load_env_file")):
        monkeypatch.setattr(mod, "_DOTENV_CACHE", None, raising=False)
        monkeypatch.setattr(mod, "_DOTENV_LOADED", False, raising=False)
        monkeypatch.delenv("DUMMY_R3_16_KEY", raising=False)
        getattr(mod, loader_name)(p1)
        v1 = os.environ.get("DUMMY_R3_16_KEY")
        monkeypatch.setattr(mod, "_DOTENV_LOADED", False, raising=False)
        monkeypatch.delenv("DUMMY_R3_16_KEY", raising=False)
        getattr(mod, loader_name)(p2)
        v2 = os.environ.get("DUMMY_R3_16_KEY")
        assert (v1, v2) == ("value_one", "value_two"), (mod.__name__, v1, v2)
        monkeypatch.delenv("DUMMY_R3_16_KEY", raising=False)

    prompt = (ROOT / "prompts" / "rank_news.md").read_text(encoding="utf-8")
    assert "近 60 日分位自适应" not in prompt


def test_nr_p3_18_and_r_p2_26_and_nr_p3_14_frontend_js_via_node(tmp_path: Path):
    import ast as _ast

    src = (ROOT / "tests" / "test_fix_slice_d.py").read_text(encoding="utf-8")
    node_js = None
    for n in _ast.parse(src).body:
        if isinstance(n, _ast.Assign) and any(isinstance(t, _ast.Name) and t.id == "NODE_PROBE_JS" for t in n.targets):
            node_js = _ast.literal_eval(n.value)
            break
    assert node_js, "NODE_PROBE_JS not found"
    cut = node_js.find("\n(async () => {")
    assert cut > 0
    harness = node_js[:cut]
    root_posix = str(ROOT).replace("\\", "/")
    harness = re.sub(r"const ROOT = '[^']*';", f"const ROOT = '{root_posix}';", harness, count=1)

    scenario = r"""
(async () => {
  const bodyAttrs = { 'data-off-weekdays': JSON.stringify(JSON.parse(process.env.AFD_OFF_WEEKDAYS || '[]')) };
  for (const badToday of [0, -10, NaN, Infinity, -Infinity, null, undefined]) {
    let payload = { ts: 1790000000, items: [], turnover: { today_yi: badToday, yest_same_yi: null, chg_pct: 5.2, prev_yi: 10000, prev_date: '2026-12-25' } };
    const r = runHarness({
      nowIso: '2026-12-28T10:00:00+08:00', bodyAttrs,
      archiveJson: makeArchive('issues/2026/12/27/single/'),
      fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve(payload) }),
    });
    await flushPromises();
    check(r.thrown === null, 'no throw for today_yi=' + String(badToday));
    check(r.dom.prevChgWrap.hidden === true && !r.dom.prevChgWrap.hasAttribute('title'), 'prevChg hidden & no title for today_yi=' + String(badToday));
    check(r.dom.todayEl.textContent === '—' && r.dom.unitEl.hidden === true, 'today em-dash for today_yi=' + String(badToday));
  }
  let okPayload = { ts: 1790000200, items: [], turnover: { today_yi: 8000, yest_same_yi: null, chg_pct: -69.0, prev_yi: 10000, prev_date: '2026-12-25' } };
  const okR = runHarness({ nowIso: '2026-12-28T10:00:00+08:00', bodyAttrs, fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve(okPayload) }) });
  await flushPromises();
  check(okR.dom.prevChgWrap.hidden === true && okR.dom.emptyEl.hidden === false && okR.dom.emptyEl.textContent === '昨日同期数据补全中', 'missing yest_same_yi never falls back to full-day -69.0%');
  okPayload = { ts: 1790000300, items: [], turnover: { today_yi: 8000, yest_same_yi: 8000, chg_pct: -0.001, prev_yi: 10000, prev_date: '2026-12-25' } };
  okR.fireInterval(); await flushPromises();
  check(okR.dom.chgEl.textContent === '+0.00%' && okR.dom.chgEl.textContent.indexOf('-0.0') === -1, 'JS -0.001 -> +0.00%');

  const stalePayload = { ts: new Date('2026-12-28T15:00:00+08:00').getTime() / 1000, stale: true, items: [] };
  const st = runHarness({ nowIso: '2026-12-28T15:00:00+08:00', bodyAttrs, fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve(stalePayload) }) });
  await flushPromises();
  check(!st.statusEl.hidden && st.statusEl.textContent.indexOf('（延迟）') !== -1 && st.statusEl.classList.contains('is-stale'), 'stale at 15:00');
  st.tick(2 * 60000); st.fireInterval(); await flushPromises();
  check(!st.statusEl.hidden && st.statusEl.textContent.indexOf('（延迟）') !== -1 && st.statusEl.classList.contains('is-stale') && st.statusEl.textContent.indexOf('截至 15:00:00') !== -1, 'R-P3-18 stale survives past 15:01: ' + st.statusEl.textContent);

  const emptyOverride = runHarness({ nowIso: '2026-10-01T10:00:00+08:00', bodyAttrs: { 'data-off-weekdays': '[]' }, archiveJson: makeArchive('issues/2026/12/27/single/') });
  await flushPromises();
  check(!emptyOverride.thrown && emptyOverride.fetchCalls.length === 1, 'NR-P3-14 data-off-weekdays=[] removes baseline holiday');
  const absentBase = runHarness({ nowIso: '2026-10-01T10:00:00+08:00', bodyAttrs: {}, archiveJson: makeArchive('issues/2026/12/27/single/') });
  await flushPromises();
  check(!absentBase.thrown && absentBase.fetchCalls.length === 1, 'NR-P3-14 absent data-off-weekdays uses baseline holiday (initial snapshot only)');

  console.log('SUMMARY passed=' + passed + ' failed=' + failures.length);
  if (failures.length) { console.log(failures.join('\n')); process.exit(1); }
})();
"""
    script = tmp_path / "r2_frontend_probe.js"
    script.write_text(harness + scenario, encoding="utf-8")
    node = shutil.which("node")
    assert node
    env = dict(os.environ)
    env.pop("SENSENOVA_API_KEY", None); env.pop("LLM_API_KEY", None)
    env["AFD_OFF_WEEKDAYS"] = json.dumps(json.loads((ROOT / "config/holidays_cn.json").read_text(encoding="utf-8")).get("off_weekdays", []) or [], ensure_ascii=False)
    proc = subprocess.run([node, str(script)], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and "failed=0" in proc.stdout, proc.stdout + "\n" + proc.stderr


def test_nr_p3_14_template_explicit_is_latest_false_respected():
    from tools.render import build_report_from_data

    cfg = load_config(ROOT / "config.yaml")
    d = _sample_data()
    r = build_report_from_data(d, cfg)
    tmpl = _bare_template()
    h_false = tmpl.render(**_make_template_ctx(d, r, base_prefix="", is_latest=False))
    h_true = tmpl.render(**_make_template_ctx(d, r, base_prefix="", is_latest=True))
    assert "data-quote-endpoint" not in h_false
    assert "data-quote-endpoint" in h_true


# --------------------------------------------------------------------------- #
# New P3s (NR-P3-01 .. NR-P3-14)
# --------------------------------------------------------------------------- #


def test_nr_p3_01_preview_mode_daily_does_not_mark_published(tmp_path, monkeypatch):
    class _Cal:
        def is_trading_day(self, d):
            return True

    data_path = daily.data_path_for("2026-12-28", "evening", tmp_path)
    data_path.parent.mkdir(parents=True, exist_ok=True)
    data_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(daily, "_run", lambda *a, **kw: (0, "ok"))
    monkeypatch.setattr(daily, "format_success_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("notify down")))
    rc, card = daily.run_daily(
        issue_date="2026-12-28", slot="evening", repo_root=tmp_path,
        calendar=_Cal(), enable_publish=False, push=False,
    )
    assert rc != 0
    assert "发布阶段已完成（未推送）" not in card
    assert "预览" in card or "跳过发布" in card


def test_nr_p3_02_jsonl_logger_nan_inf_never_written_as_invalid_json(tmp_path: Path):
    p = tmp_path / "log.jsonl"
    lg = JsonlLogger(p, run_id="r1", issue_date="2026-12-28", slot="evening")
    lg.emit(stage="t", event="e", message="token=SECRET_M", counts={"n": float("nan"), "i": float("inf"), "ok": 1.25})

    def _reject(c):
        raise ValueError(c)

    line = p.read_text(encoding="utf-8").strip()
    rec = json.loads(line, parse_constant=_reject)
    assert rec["counts"] == {"n": None, "i": None, "ok": 1.25}
    assert "SECRET_M" not in line


def test_nr_p3_03_notify_none_policy_title_and_fmt_num_guard():
    data = _sample_data()
    for pol in ([None], [{"title": None}]):
        d = copy.deepcopy(data)
        d.setdefault("news", {})["policy"] = pol
        card = notify.format_success_card(d)
        assert "政策：None" not in card and "None" not in card
    for v in (True, False, float("nan"), float("inf"), float("-inf"), None, "bad"):
        assert notify._fmt_num(v) == "—", ("_fmt_num", v)
        assert notify._fmt_pct(v) == "—", ("_fmt_pct", v)
        assert notify._fmt_yi_or_trillion(v) == "—", ("_fmt_yi_or_trillion", v)

    for field in ("mainlines", "indices"):
        d = copy.deepcopy(data)
        if field == "mainlines":
            d["mainlines"] = [None]
        else:
            d.setdefault("a_share", {})["indices"] = [None]
        card = notify.format_success_card(d)
        assert not re.search(r"\bnan\b|\bnan%|\bnan\s*亿", card, re.I) and "政策：None" not in card

    d_both = copy.deepcopy(data)
    d_both["mainlines"] = [None]
    d_both.setdefault("a_share", {})["indices"] = [None]
    card_both = notify.format_success_card(d_both)
    assert not re.search(r"\bnan\b|\bnan%|\bnan\s*亿", card_both, re.I) and "政策：None" not in card_both


def test_nr_p3_04_fix_reason_rejects_trailing_nl_and_traversal_paths():
    for bad in ("ok\n", "ok\u2028Fake: yes", "ok\x7f", "ok\u2029Fake: yes"):
        with pytest.raises(ValueError):
            publish.format_commit_message("2026-12-28", "evening", fix_reason=bad)
    assert publish.format_commit_message("2026-12-28", "evening", fix_reason="补跑数据修正") == (
        "fix(daily): 2026-12-28 evening 补跑数据修正"
    )
    assert publish.check_staged_paths(["public/../secret.env"])
    assert publish.check_staged_paths(["public\\..\\secret.env"])
    assert publish.check_staged_paths(["public/ok.html"]) == []


def test_nr_p3_07_preflight_handles_missing_watchlist(monkeypatch):
    monkeypatch.setattr(preflight, "load_config", lambda *a, **kw: {"version": "1"})
    res = preflight.run_preflight(offline=True)
    assert isinstance(res, dict) and "checks" in res
    cfg_checks = [c for c in res["checks"] if c.get("check") == "config_valid"]
    assert cfg_checks


def test_nr_p3_08_turnover_iso_future_dup_zero_and_finite_sum(tmp_path: Path):
    import types

    from tools import fetch as fetch_mod
    from tools.sources import turnover

    payload = json.dumps({"data": {"klines": [
        "2026-12-25,0,0,0",
        "2026-12-25,0,0,123456789000",
    ]}})
    with mock.patch.object(turnover, "_em_text", return_value=payload):
        val = turnover._em_amount_for_date("1.000001", "2026-12-25")
    assert val is not None and val > 0

    with mock.patch.object(turnover, "_em_text", return_value=payload):
        assert turnover._em_amount_for_date("1.000001", "not-a-date") is None

    for bad_date in ("2026-12-29", "not-a-date", "2026-12-24"):
        t = {"total_yi": 12000.0, "prev_yi": None, "chg_pct": None}
        with mock.patch.object(turnover, "fetch_prev_turnover", return_value={"date": bad_date, "prev_yi": 10000.0}):
            turnover.attach_prev_turnover(t, date(2026, 12, 25))
        assert t["prev_yi"] is None, (bad_date, t)

    # attach_prev_turnover rejects bool total_yi without even fetching prev data.
    t_bool = {"total_yi": True, "prev_yi": None, "chg_pct": None}
    with mock.patch.object(turnover, "fetch_prev_turnover", return_value={"date": "2026-12-24", "prev_yi": 8000.0}) as m_prev:
        turnover.attach_prev_turnover(t_bool, date(2026, 12, 25))
        assert not m_prev.called
    assert t_bool["prev_yi"] is None and t_bool["chg_pct"] is None

    # attach_prev_turnover requires an explicit valid matching date (missing/blank rejected).
    for got in (
        {"prev_yi": 10000.0},
        {"date": None, "prev_yi": 10000.0},
        {"date": "", "prev_yi": 10000.0},
        {"date": "   ", "prev_yi": 10000.0},
    ):
        t_miss = {"total_yi": 12000.0, "prev_yi": None, "chg_pct": None}
        with mock.patch.object(turnover, "fetch_prev_turnover", return_value=got):
            turnover.attach_prev_turnover(t_miss, date(2026, 12, 25))
        assert t_miss["prev_yi"] is None, (got, t_miss)

    # Sina live rows with future, invalid, or missing date must not keep their amounts.
    def _sina_line(symbol: str, amount_yuan: str, day_field: str) -> str:
        fields = ["1"] * 31
        fields[0] = symbol
        fields[9] = amount_yuan
        fields[30] = day_field
        return f'var hq_str_{symbol}="' + ",".join(fields) + '";'

    for bad_day in ("2026-12-29", "not-a-date", "", "2026-02-30"):
        for symbol, key in (("sh000001", "sh_yi"), ("sz399001", "sz_yi")):
            resp = mock.Mock(status_code=200, content=_sina_line(symbol, "5e11", bad_day).encode("gb18030"))
            with mock.patch.object(turnover.requests, "get", return_value=resp):
                got_live = turnover.fetch_live_sh_sz_amounts(target_date=date(2026, 12, 25))
            assert got_live[key] is None, (symbol, bad_day, got_live)

    valid_sina = (
        _sina_line("sh000001", "5e11", "2026-12-24") + "\n" +
        _sina_line("sz399001", "6e11", "2026-12-24") + "\n"
    )
    resp_ok = mock.Mock(status_code=200, content=valid_sina.encode("gb18030"))
    with mock.patch.object(turnover.requests, "get", return_value=resp_ok):
        live_ok = turnover.fetch_live_sh_sz_amounts(target_date=date(2026, 12, 25))
    assert live_ok["sh_yi"] == 5000.0 and live_ok["sz_yi"] == 6000.0 and live_ok["date"] == "2026-12-24"

    # Behavioral run_fetch path: sh_amt=1e308 and sz_amt=1e308 individually finite
    # but their sum overflows to inf -> turnover.total_yi must be None, not inf.
    cal = types.SimpleNamespace(
        is_trading_day=lambda d: True,
        consecutive_closed_days=lambda d: 0,
        source="offline_test",
        prev_trading_day=lambda d: date(2026, 12, 24),
    )

    def _run_with_amounts(sh_amt: float, sz_amt: float, tag: str) -> dict:
        indices = [
            {"code": "000001", "name": "上证指数", "value": 3900.0, "chg_pct": 0.5, "amount_yi": sh_amt, "session_date": "2026-12-25"},
            {"code": "399001", "name": "深证成指", "value": 12000.0, "chg_pct": 0.4, "amount_yi": sz_amt, "session_date": "2026-12-25"},
            {"code": "000680", "name": "科创综指", "value": 1500.0, "chg_pct": 0.2, "amount_yi": 100.0, "session_date": "2026-12-25"},
        ]
        fake_adapters = types.SimpleNamespace(
            fetch_indices_akshare=lambda ds: indices,
            fetch_sectors_full=lambda: [],
            fetch_breadth_akshare=lambda: {"up": 2000, "down": 2000, "flat": 100, "limit_up": 30, "limit_down": 10, "total_stocks": 4100, "limit_up_estimated": False},
            fetch_sentiment_akshare=lambda ds, lu: {"money_effect_pct": 50.0, "seal_rate_pct": 60.0, "max_streak": 3, "limit_up_count": lu, "limit_broken": 10},
            fetch_fund_flow_akshare=lambda: {"main_net_yi": None, "main_net_pct": None, "north_net_yi": None, "north_available": False, "north_status": "unavailable"},
            fetch_news_multi=lambda n: [],
            fetch_overseas_multi_chain=lambda cfg: (None, None),
            fetch_overseas_yfinance=lambda cfg: (None, None),
            SECTORS_RUN_META={},
            LAST_SUB_PROVENANCE={},
            LAST_OVERSEAS_EXTRAS={},
        )
        with mock.patch.object(fetch_mod, "attach_prev_turnover", side_effect=lambda t, d: t), \
             mock.patch.object(rn, "rank_news_data", return_value=({"items": [], "count": 0, "mode": "disabled", "status": "disabled"}, [])), \
             mock.patch("requests.get", side_effect=_forbid_network), \
             mock.patch("requests.post", side_effect=_forbid_network):
            rc_f, data_f = fetch_mod.run_fetch(
                issue_date=date(2026, 12, 28),
                edition="evening",
                cfg=load_config(ROOT / "config.yaml"),
                cal=cal,
                now=datetime(2026, 12, 28, 17, 30, tzinfo=TZ_SHANGHAI),
                out_path=tmp_path / f"fetched_{tag}.json",
                log_dir=tmp_path / f"logs_{tag}",
                lock_dir=tmp_path / f"locks_{tag}",
                skip_gate=True,
                adapters=fake_adapters,
                backoff=(0, 0),
                sleep_fn=lambda s: None,
            )
        assert data_f is not None, (rc_f, data_f)
        return data_f

    d_inf = _run_with_amounts(1e308, 1e308, "overflow")
    assert d_inf["a_share"]["turnover"]["total_yi"] is None
    assert d_inf["overview"]["turnover_total_yi"] is None
    d_ok = _run_with_amounts(5000.0, 6000.0, "normal")
    assert d_ok["a_share"]["turnover"]["total_yi"] == 11000.0
    assert d_ok["overview"]["turnover_total_yi"] == 11000.0


def test_nr_p3_09_dup_nan_spot_and_calendar_covers_internal_gap():
    import pandas as pd
    from tools.sources import adapters

    rows = [
        {"代码": "sh000001", "名称": "上证指数", "最新价": 3900.0, "涨跌幅": 0.5},
        {"代码": "sh000001", "名称": "上证指数", "最新价": float("nan"), "涨跌幅": float("nan")},
    ]
    out = adapters._extract_spot_index_items(pd.DataFrame(rows), "2026-12-28", "2026-12-28T15:00:00+08:00")
    assert out["000001"]["value"] == 3900.0

    gappy = calendar_gate.calendar_from_trade_dates(["2026-01-05", "2026-12-20"])
    assert gappy.covers(date(2026, 6, 1)) is False


def test_nr_p3_11_conftest_resets_dotenv_cache_and_adapters_state():
    import importlib

    cft = importlib.import_module("conftest")
    from tools import fetch as fetch_mod
    from tools.sources import adapters

    def _pollute_and_assert_reset():
        fetch_mod._DOTENV_CACHE = (123, {"K": "V"})
        rn._DOTENV_CACHE = (123, {"K": "V"})
        fetch_mod._DOTENV_LOADED = True
        rn._DOTENV_LOADED = True
        adapters.SECTORS_RUN_META["stale"] = 1
        adapters._INDUSTRY_BOARDS_CACHE.set({"stale": True})
        adapters._set_sub_provenance("stale_src", {"sub": {"status": "ok"}})
        adapters.LAST_OVERSEAS_EXTRAS["stale_ov"] = {"x": 1}
        overseas_multi.LAST_OVERSEAS_EXTRAS["stale_om"] = {"y": 2}

        cft._reset_module_globals()
        assert getattr(fetch_mod, "_DOTENV_CACHE", "missing") is None
        assert getattr(rn, "_DOTENV_CACHE", "missing") is None
        assert fetch_mod._DOTENV_LOADED is False and rn._DOTENV_LOADED is False
        assert len(adapters.SECTORS_RUN_META) == 0
        assert adapters._INDUSTRY_BOARDS_CACHE.get() is None
        assert len(adapters.LAST_SUB_PROVENANCE) == 0
        assert len(adapters.LAST_OVERSEAS_EXTRAS) == 0
        assert len(overseas_multi.LAST_OVERSEAS_EXTRAS) == 0

    _pollute_and_assert_reset()
    with adapters.fetch_run_scope():
        _pollute_and_assert_reset()
    assert len(adapters.LAST_SUB_PROVENANCE) == 0 and len(adapters.LAST_OVERSEAS_EXTRAS) == 0


def test_nr_p3_12_review_regressions_assertions_tightened(tmp_path: Path, monkeypatch):
    from tools import render

    cfg = load_config(ROOT / "config.yaml")
    d_bad = _sample_data()
    d_bad["news"]["flash"][0]["url"] = "javascript:alert(1)"
    data_path = tmp_path / "bad_url_data.json"
    data_path.write_text(json.dumps(d_bad, ensure_ascii=False), encoding="utf-8")
    code, _ = render.render_site(
        data_path=data_path,
        public_dir=tmp_path / "public",
        content_dir=tmp_path / "content",
        cfg=cfg,
    )
    assert code == 41

    monkeypatch.setenv("SLICE_E_OFFLINE_LLM_KEY", "sk-dummy-offline-test-key-00000000")
    monkeypatch.setattr(rn, "_DOTENV_LOADED", True)
    c2 = copy.deepcopy(cfg)
    c2["llm"] = {
        "provider": "openai_compatible",
        "base_url": "https://token.sensenova.cn/v1",
        "api_key_env": "SLICE_E_OFFLINE_LLM_KEY",
        "model": "sensenova-6.9-flash",
        "temperature": 0.2,
        "timeout_sec": 60,
    }
    c2["news_rank"]["use_llm"] = "llm"
    c2["news_rank"]["min_items"] = 1
    c2["news_rank"]["score_threshold"] = 30
    sample_data = _sample_data()
    cands, _ = rn.build_candidates(sample_data)
    assert cands
    payload = json.dumps({"items": [{
        "cluster_id": cands[0]["cluster_id"],
        "score": 90,
        "category": "基本面",
        "scope": "行业",
        "direction": "中性",
        "affected_sectors": "半导体",
        "headline": "行业政策重要进展",
        "summary": "行业政策出现重要进展，市场关注后续落地。",
        "key_numbers": [],
        "importance_reason": "政策影响较大",
    }]})
    nr, _ = rn.rank_news_data(sample_data, c2, llm_caller=lambda _p, _c: payload, write_log=False)
    assert nr["mode"] == "llm"
    assert nr["status"] == "ok"
    assert all(isinstance(s, str) for it in nr["items"] for s in it["sectors"])


def test_nr_p3_13_and_r_p2_30_schemas_closed_and_real_files_pass():
    v_data = Draft202012Validator(DATA_SCHEMA, format_checker=FormatChecker())
    v_rep = Draft202012Validator(REPORT_SCHEMA, format_checker=FormatChecker())

    data_files = sorted((ROOT / "public/issues").glob("**/data.json")) + [
        ROOT / "public/data/latest.json",
        ROOT / "tests/fixtures/evening_2025_06_13.json",
    ]
    report_files = sorted((ROOT / "public/issues").glob("**/report.json")) + [
        ROOT / "content/issues/2026/12/2026-12-24-evening.json",
        ROOT / "content/issues/2026/12/2026-12-25-morning.json",
        ROOT / "content/issues/2026/12/2026-12-27-single.json",
    ]
    assert len(data_files) == 6 and len(report_files) == 7

    # URL pattern rejects space in path/authority and all control/angle/quote/backslash chars,
    # while permitting literal ASCII space ONLY in the query component for legacy cninfo
    # announcementTime=2026-12-24 17:42:08 compatibility (new ingest percent-encodes %20).
    # All committed real files therefore validate with zero schema errors.
    for p in data_files:
        assert list(v_data.iter_errors(json.loads(p.read_text(encoding="utf-8")))) == [], p
    for p in report_files:
        assert list(v_rep.iter_errors(json.loads(p.read_text(encoding="utf-8")))) == [], p

    # Percent-encoded equivalent URL passes strict schema cleanly.
    clean_d = json.loads((ROOT / "public/issues/2026/12/27/single/data.json").read_text(encoding="utf-8"))
    some_item = next(it for cat in ("policy", "macro", "company", "flash") for it in clean_d["news"][cat] if isinstance(it, dict))
    some_item["url"] = "http://www.cninfo.com.cn/new/disclosure/detail?stockCode=300750&announcementTime=2026-12-24%2017:42:08"
    assert list(v_data.iter_errors(clean_d)) == []

    sample_d = json.loads((ROOT / "public/issues/2026/12/27/single/data.json").read_text(encoding="utf-8"))
    d1 = copy.deepcopy(sample_d); d1["meta"]["window"]["evil_extra"] = 1
    pk = next(iter(sample_d["meta"]["provenance"]))
    d2 = copy.deepcopy(sample_d); d2["meta"]["provenance"][pk]["evil_extra"] = 1
    d3 = copy.deepcopy(sample_d); d3["mainlines"][0]["evil_extra"] = 1
    nr_src = next(json.loads(p.read_text(encoding="utf-8")) for p in data_files
                  if isinstance(json.loads(p.read_text(encoding="utf-8")).get("news_rank"), dict)
                  and json.loads(p.read_text(encoding="utf-8"))["news_rank"].get("items"))
    d4 = copy.deepcopy(nr_src); d4["news_rank"]["items"][0]["evil_extra"] = 1
    d5 = copy.deepcopy(sample_d); d5["news"]["flash"][0]["evil_extra"] = 1
    for label, m in (("window", d1), ("provenance detail", d2), ("mainlines", d3), ("news_rank items", d4), ("news flash items", d5)):
        assert list(v_data.iter_errors(m)), f"extra property not rejected on {label}"

    sample_r = json.loads((ROOT / "public/issues/2026/12/27/single/report.json").read_text(encoding="utf-8"))
    m = copy.deepcopy(sample_r)
    target_cell = next((c for b in m["blocks"] for c in (b.get("cells") or []) if isinstance(c, dict)), None)
    if target_cell is not None:
        target_cell["evil_extra"] = 1
        assert list(v_rep.iter_errors(m))
    m2 = copy.deepcopy(sample_r)
    target_item = next((it for b in m2["blocks"] for it in (b.get("items") or []) if isinstance(it, dict)), None)
    if target_item is not None:
        target_item["evil_extra"] = 1
        assert list(v_rep.iter_errors(m2))


def test_assets_synced_and_public_untouched():
    for name in ("app.js", "app.css"):
        a = (ROOT / "assets" / name).read_bytes()
        b = (ROOT / "public" / "assets" / name).read_bytes()
        assert a == b and hashlib.sha256(a).hexdigest() == hashlib.sha256(b).hexdigest()
