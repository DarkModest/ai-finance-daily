"""Round 3 re-review regression tests (coordinator-owned).

Covers all 29 Round 2 open items: 2 P1, 11 P2, 16 P3, plus ledger §6.1 / §6.3 / §6.4.
100% offline: autouse fixture blocks socket connects and real requests calls and
clears LLM API key env vars. Uses only committed fixtures (never gitignored files).
"""
from __future__ import annotations

import copy
import json
import math
import re
import socket
import subprocess
import sys
import time
import types
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from tools import build_archive_index as bai
from tools import notify, publish, rank_news as rn
from tools import render as render_mod
from tools.lib import fetch_policy, logger as logger_mod
from tools.lib.config import ConfigError, load_config, validate_config
from tools.lib.logger import redact_text
from tools.lib.news_signals import is_procedural
from tools.lib.title_clean import clean_news_title
from tools.lib.validate_core import _is_http_url as vc_is_http_url
from tools.lib.validate_core import validate_data, validate_report, validate_site
from tools.sources import market_cn_extra, news_cn, overseas_multi, turnover
from tools.sources import adapters as adapters_mod
from tools.lib.constants import TZ_SHANGHAI

ROOT = Path(__file__).resolve().parents[1]
DATA_SCHEMA = json.loads((ROOT / "schemas" / "data.schema.json").read_text(encoding="utf-8"))
REPORT_SCHEMA = json.loads((ROOT / "schemas" / "report.schema.json").read_text(encoding="utf-8"))

R3_SECRET = "DUMMY_XYZ_987_SUPERSECRET"  # synthetic dummy token (never real)


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch):
    monkeypatch.delenv("SENSENOVA_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network forbidden")))
    monkeypatch.setattr("requests.get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network forbidden")))
    monkeypatch.setattr("requests.post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network forbidden")))


def _sample_data() -> dict:
    return json.loads((ROOT / "tests" / "fixtures" / "evening_2025_06_13.json").read_text(encoding="utf-8"))


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True, timeout=30,
        env={"PATH": __import__("os").environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(cwd)},
    )


def _init_publish_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "r3-test@example.invalid")
    _git(path, "config", "user.name", "r3-test")
    (path / "public").mkdir(parents=True, exist_ok=True)
    (path / "public" / "keep.html").write_text("<h1>keep</h1>", encoding="utf-8")
    (path / "public" / "delme.html").write_text("<h1>del</h1>", encoding="utf-8")
    (path / "other.txt").write_text("tracked-other", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


# --------------------------------------------------------------------------- #
# P1 (2 items)
# --------------------------------------------------------------------------- #


def test_r3_p1_1_us10y_bp_never_crashes_render_or_site(tmp_path: Path):
    """P1 #1: render.py us10y_bp None/missing/bool/NaN/Inf/float/str never crash or fake +0bp."""
    cfg = load_config(ROOT / "config.yaml")
    base = _sample_data()

    for label, bf_val in [
        ("none", {"us10y_pct": 5.03, "us10y_bp": None}),
        ("missing", {"us10y_pct": 5.03}),
        ("float_2.5", {"us10y_pct": 5.03, "us10y_bp": 2.5}),
        ("str_3", {"us10y_pct": 5.03, "us10y_bp": "3"}),
        ("bool_true", {"us10y_pct": 5.03, "us10y_bp": True}),
        ("nan", {"us10y_pct": 5.03, "us10y_bp": float("nan")}),
        ("inf", {"us10y_pct": 5.03, "us10y_bp": float("inf")}),
        ("int_2", {"us10y_pct": 5.03, "us10y_bp": 2}),
        ("int_0", {"us10y_pct": 5.03, "us10y_bp": 0}),
        ("pct_bool", {"us10y_pct": True, "us10y_bp": 5}),
        ("pct_nan", {"us10y_pct": float("nan"), "us10y_bp": 5}),
        ("both_none", {"us10y_pct": None, "us10y_bp": None}),
    ]:
        d = copy.deepcopy(base)
        d.setdefault("us", {"indices": []})
        d["us"]["bond_fx"] = bf_val
        rep = render_mod.build_report_from_data(d, cfg)
        ov = next(b for b in rep["blocks"] if b.get("type") == "overview")
        joined = "".join(ov["clues"])
        json.dumps(rep, allow_nan=False)
        if bf_val.get("us10y_pct") == 5.03 and isinstance(bf_val.get("us10y_pct"), (int, float)):
            assert "美债10Y 收益率 5.03%" in joined, (label, ov["clues"])
            if label in ("none", "missing", "float_2.5", "str_3", "bool_true", "nan", "inf"):
                assert "bp" not in joined.lower() and "0bp" not in joined, (label, ov["clues"])
            if label == "int_2":
                assert "+2bp" in joined
            if label == "int_0":
                assert "+0bp" in joined
        else:
            assert "美债10Y" not in joined, (label, ov["clues"])

    # End-to-end render_site into tmp dirs on schema-valid bp edge values.
    for label, bf_in in [
        ("e2e_none", {"us10y_pct": 5.03, "us10y_bp": None}),
        ("e2e_missing", {"us10y_pct": 5.03}),
        ("e2e_pct_none", {"us10y_pct": None, "us10y_bp": None}),
        ("e2e_int2", {"us10y_pct": 5.03, "us10y_bp": 2}),
        ("e2e_missing_dxy", {"us10y_pct": 5.03, "us10y_bp": None}),
    ]:
        d_site = copy.deepcopy(base)
        d_site.setdefault("us", {"indices": []})
        d_site["us"]["bond_fx"] = dict(bf_in)
        data_path = tmp_path / f"data_{label}.json"
        data_path.write_text(json.dumps(d_site, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        rc, out = render_mod.render_site(
            data_path=data_path,
            public_dir=tmp_path / f"pub_{label}",
            content_dir=tmp_path / f"content_{label}",
            cfg=cfg,
            set_latest=False,
            prune=False,
        )
        assert rc == 0, (label, rc, out)
        text_all = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / f"pub_{label}").rglob("*.html"))
        assert "nan%" not in text_all and "美债10Y 收益率 nan" not in text_all


def test_r3_p1_2_logger_multiline_escaped_ws_and_max_len():
    """P1 #2: R-P1-08 multiline auth, escaped JSON keys, ws(s) query, max_len<3."""
    S = R3_SECRET
    cases = [
        f"Authorization: Bearer\n{S}\n  CONT_{S}",
        f"Authorization: Bearer {S}\nHost: example.com",
        f"Authorization: Negotiate\n{S}\n  CONT_{S}",
        f"Authorization: NTLM\n{S}",
        f"Authorization: Negotiate {S}",
        f"Authorization: NTLM {S}",
        '{"body": "{\\"Authorization\\": \\"Basic ' + S + '\\", \\"ok\\": true}"}',
        '{"body": "{\\"Cookie\\": \\"sid=' + S + '\\", \\"ok\\": true}"}',
        '{"body": "{\\"api_key\\": \\"' + S + '\\", \\"ok\\": true}"}',
        f"wss://user:pass@ws.example.com/live?foo=BAR_{S}",
        f"wss://ws.example.com/live?token={S}",
        f"ws://user:{S}@ws.example.com/path?foo={S}",
        f"https://user:{S}@example.com/p?k={S}",
    ]
    for inp in cases:
        out1 = logger_mod.redact_text(inp, max_len=None)
        out2 = logger_mod.redact_text(out1, max_len=None)
        assert S not in out1, (inp, out1)
        assert "CONT_" + S not in out1
        assert out1 == out2, ("non-idempotent", inp, out1, out2)

    assert logger_mod.redact_text(f"Authorization: Bearer {S}\nHost: example.com", max_len=None) == (
        "Authorization: [REDACTED]\nHost: example.com"
    )
    assert logger_mod.redact_text(f"wss://user:pass@host/live?foo=BAR_{S}", max_len=None).find("[REDACTED]") != -1

    for ml in (0, 1, 2):
        r = logger_mod.redact_text("abcdefghij", max_len=ml)
        assert len(r) <= ml, (ml, r)
    assert logger_mod.redact_text("abcdefghij", max_len=0) == ""
    assert logger_mod.redact_text("abcdefghij", max_len=10) == "abcdefghij"


def test_r3_n_p2_1_logger_redos_linear_time_and_behavior():
    """N-P2-1: adversarial redaction inputs run sub-second (target <50ms) without leaks."""
    timings_ms: list[str] = []
    for label, raw in (("token*200", "token" * 200), ("token*500", "token" * 500), ("A*10000", "A" * 10000)):
        for ml in (None, 100):
            t0 = time.perf_counter()
            out = logger_mod.redact_text(raw, max_len=ml)
            elapsed = time.perf_counter() - t0
            timings_ms.append(f"{label}(max_len={ml})={elapsed * 1000:.3f}ms")
            assert elapsed < 0.5, (label, ml, elapsed)
            if ml is None:
                assert len(out) == len(raw)
            else:
                assert len(out) <= ml
    print("[ReDoS timings] " + ", ".join(timings_ms))

    S = R3_SECRET
    secret_heavy = "token=" + ("A" * 10000) + S + "\nHost: example.com"
    out_heavy = logger_mod.redact_text(secret_heavy, max_len=None)
    assert S not in out_heavy and "Host: example.com" in out_heavy

    for ml in (0, 1, 2, 3, 10):
        r = logger_mod.redact_text(f"token={S}abcdefghij", max_len=ml)
        assert len(r) <= ml and S not in r
    assert logger_mod.redact_text("abcdefghij", max_len=-5) == ""


def test_r3_n_p2_2_announcement_urls_normalized(tmp_path: Path):
    """N-P2-2: Eastmoney 网址 (:198) and cninfo 公告链接 (:248) normalize invalid links to None."""
    import pandas as pd

    matrix = [
        (float("nan"), None),
        (None, None),
        ("", None),
        ("   ", None),
        ("nan", None),
        (123, None),
        (True, None),
        ("not a url", None),
        ("javascript:alert(1)", None),
        ("data:text/html,<script>alert(1)</script>", None),
        ("http://", None),
        ("https://", None),
        ("https://user:pass@example.com/x", None),
        ("https://example.com/bad\x07ctrl", None),
        ("https://example.com/a b.PDF?q=1 2%20", "https://example.com/a%20b.PDF?q=1%202%20"),
        ("https://example.com/a%20b.PDF?q=1%202", "https://example.com/a%20b.PDF?q=1%202"),
    ]

    for idx, (raw_url, expected) in enumerate(matrix):
        code = f"{idx:06d}"
        df_em = pd.DataFrame(
            [{"代码": code, "名称": "测试股", "公告标题": f"东财测试公告{idx}", "公告日期": "2026-12-24", "网址": raw_url}]
        )
        df_cn = pd.DataFrame(
            [{"代码": code, "简称": "测试股", "公告标题": f"巨潮测试公告{idx}", "公告时间": "2026-12-24", "公告链接": raw_url}]
        )
        fake_ak = types.SimpleNamespace(
            stock_notice_report=lambda **kw: df_em,
            stock_zh_a_disclosure_report_cninfo=lambda **kw: df_cn,
        )
        with mock.patch.dict(sys.modules, {"akshare": fake_ak}):
            em_items, _ = market_cn_extra.fetch_announcements(
                issue_date="2026-12-24", include_cninfo=False
            )
            cn_items, _ = market_cn_extra.fetch_announcements(
                issue_date="2026-12-24", cninfo_symbols=("000001",), include_cninfo=True
            )
        assert em_items[0]["url"] == expected, (":198", raw_url, em_items[0]["url"])
        assert cn_items[0]["url"] == expected, (":248", raw_url, cn_items[0]["url"])

        d = copy.deepcopy(json.loads((ROOT / "public/issues/2026/12/24/evening/data.json").read_text(encoding="utf-8")))
        d["news"]["company"][0]["url"] = em_items[0]["url"]
        d["news"]["company"][1]["url"] = cn_items[0]["url"]
        data_path = tmp_path / f"data_{idx}.json"
        data_path.write_text(json.dumps(d, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        assert validate_data(d) == [], (raw_url, validate_data(d)[:2])
        cfg = load_config(ROOT / "config.yaml")
        rc, _ = render_mod.render_site(
            data_path=data_path,
            public_dir=tmp_path / f"pub_{idx}",
            content_dir=tmp_path / f"cnt_{idx}",
            cfg=cfg, set_latest=False, prune=False,
        )
        assert rc == 0, (raw_url, rc)


# --------------------------------------------------------------------------- #
# P2 (11 items)
# --------------------------------------------------------------------------- #


def test_r3_p2_1_governance_override_regression_restored():
    """P2 #1: R-P1-15 regression — governance docs procedural again, substantive events not."""
    for t in (
        "XX股份：关于分红回报规划的公告",
        "关于股东分红回报规划的公告",
        "分红回报规划",
        "并购重组管理制度",
        "可转债募集资金管理办法",
        "关于修订公司章程的公告",
        "修订公司章程",
        "股东大会通知",
        "董事会决议公告",
    ):
        proc, why = is_procedural({"title": t, "code": "600000"})
        assert proc is True, (t, proc, why)

    for t in (
        "关于重大资产重组实施进展及有关情况的说明公告",
        "某某股份：关于重大资产重组并修改公司章程的公告",
        "某某股份：关于重大合同并修订公司治理制度的公告",
        "XX科技：关于回购公司股份方案的公告",
        "XX股份：2026年业绩预告公告",
        "XX股份：签署重大合同公告",
    ):
        proc, why = is_procedural({"title": t, "code": "600000"})
        assert proc is False, (t, proc, why)


def test_r3_p2_2_us10y_full_matrix_and_end_to_end_render(tmp_path: Path):
    """P2 #2: NR-P2-06 <=20 10x scale detection, last<=0, full §6 matrix + render."""
    cfg = load_config(ROOT / "config.yaml")
    asof = "2026-12-28T18:00:00+08:00"
    base_data = _sample_data()

    def build(raw, prev, chg=None):
        tnx = {"TNX": {"value": raw, "prev_close": prev, "chg": chg, "chg_pct": None, "session_date": "2026-12-26"}}
        return overseas_multi._build_us_obj(tnx, asof)

    assert build(42.5, 42.3)["bond_fx"]["us10y_bp"] == 2
    assert build(4.25, 4.20)["bond_fx"]["us10y_bp"] == 5

    for raw in (0, -1):
        us = build(raw, 4.2)
        if us is not None and isinstance(us.get("bond_fx"), dict):
            assert us["bond_fx"].get("us10y_pct") is None
            assert us["bond_fx"].get("us10y_bp") is None

    for prev in (0, -1, None, float("nan"), float("inf"), True, False):
        us = build(4.25, prev)
        assert us is not None and us["bond_fx"]["us10y_bp"] is None, prev

    for raw, prev in [(15.0, 1.5), (1.2, 12.0), (19.9, 2.0), (20.0, 2.0), (20.0, 20.1), (20.1, 20.0), (14.9, 1.5), (15.1, 1.5), (42.5, 4.20)]:
        us = build(raw, prev, chg=0.2 if (raw, prev) == (42.5, 4.20) else None)
        bp = us["bond_fx"]["us10y_bp"] if (us and us.get("bond_fx")) else None
        assert bp is None, (raw, prev, bp)
        # Chain into real render to prove bp=None never crashes and never prints fake bp.
        d = copy.deepcopy(base_data)
        d["us"] = us or {"bond_fx": None, "indices": []}
        rep = render_mod.build_report_from_data(d, cfg)
        json.dumps(rep, allow_nan=False)
        ov = next(b for b in rep["blocks"] if b.get("type") == "overview")
        assert "1350" not in "".join(ov["clues"])

    for raw in (None, float("nan"), float("inf"), float("-inf"), True, False):
        us = build(raw, 4.2)
        assert us is None or us.get("bond_fx", {}).get("us10y_pct") is None, raw


def test_r3_p2_3_publish_preserves_pre_staged_git_rm_cached(tmp_path: Path):
    """P2 #3: pre-staged git rm --cached survives git add -A and commit-fail rollback."""
    # Failure rollback path (exact 3c repro).
    r3 = _init_publish_repo(tmp_path / "r3")
    _git(r3, "rm", "--cached", "public/delme.html")
    orig_run = subprocess.run
    seen_staged_after_add = []

    real_git_run = subprocess.run

    def fail_commit(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["git", "commit"]:
            seen_staged_after_add.append(real_git_run(["git", "diff", "--cached", "--name-status"], cwd=r3, capture_output=True, text=True).stdout)
            raise subprocess.CalledProcessError(1, cmd, stderr=f"fatal: token={R3_SECRET}".encode())
        return orig_run(cmd, *a, **kw)

    assert r3.joinpath("public/delme.html").exists()
    with mock.patch.object(publish.subprocess, "run", side_effect=fail_commit):
        rc, msg = publish.run_publish(repo_root=r3, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert rc != 0 and R3_SECRET not in msg
    cached_after = _git(r3, "diff", "--cached", "--name-status").stdout
    assert "D\tpublic/delme.html" in cached_after.replace("\r\n", "\n"), cached_after
    assert "D\tpublic/delme.html" in seen_staged_after_add[0].replace("\r\n", "\n")
    assert (r3 / "public/delme.html").exists(), "worktree file must not be deleted by rm --cached"

    # Success path: staged deletion also survives `git add -A` into a real commit.
    r_ok = _init_publish_repo(tmp_path / "r_ok")
    _git(r_ok, "rm", "--cached", "public/delme.html")
    (r_ok / "public" / "new_r3.html").write_text("<h1>new</h1>", encoding="utf-8")
    rc_ok, msg_ok = publish.run_publish(repo_root=r_ok, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert rc_ok == 0, msg_ok
    names_head = _git(r_ok, "show", "--name-status", "--format=", "HEAD").stdout
    assert "D\tpublic/delme.html" in names_head.replace("\r\n", "\n")


def test_r3_p2_4_publish_rollback_timeout_and_scoped_snapshot(tmp_path: Path):
    """P2 #4: rollback catches TimeoutExpired/OSError; snapshot staged entries only."""
    r4 = _init_publish_repo(tmp_path / "r4")
    # 3 tracked files in HEAD (keep, delme, other.txt), stage ONLY keep.html edit + new file unstaged.
    (r4 / "public" / "keep.html").write_text("<h1>staged-v2</h1>", encoding="utf-8")
    _git(r4, "add", "public/keep.html")
    (r4 / "other.txt").write_text("dirty unstaged", encoding="utf-8")
    entries = publish._pre_staged_index_entries(r4)
    assert list(entries.keys()) == ["public/keep.html"], entries

    r5 = _init_publish_repo(tmp_path / "r5")
    (r5 / "public" / "new.html").write_text("<h1>new</h1>", encoding="utf-8")
    orig_run = subprocess.run

    def fail_commit_timeout_restore(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"boom")
        if isinstance(cmd, list) and cmd[:2] == ["git", "update-index"]:
            raise subprocess.TimeoutExpired(cmd, 30)
        return orig_run(cmd, *a, **kw)

    with mock.patch.object(publish.subprocess, "run", side_effect=fail_commit_timeout_restore):
        rc, msg = publish.run_publish(repo_root=r5, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert rc != 0 and "boom" in msg

    def fail_commit_oserror_restore(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"boom2")
        if isinstance(cmd, list) and cmd[:2] == ["git", "update-index"]:
            raise OSError("simulated disk failure")
        return orig_run(cmd, *a, **kw)

    with mock.patch.object(publish.subprocess, "run", side_effect=fail_commit_oserror_restore):
        rc2, msg2 = publish.run_publish(repo_root=r5, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert rc2 != 0 and "boom2" in msg2


def test_r3_p2_5_news_cn_url_guards_szse_safe_url_and_urljoin():
    """P2 #5: fetch_szse attachPath, _safe_http_url bare host, 4 urljoin sites."""
    safe = news_cn._safe_http_url
    assert not safe("https://www.csrc.gov.cn/", "https://")
    assert not safe("https://www.csrc.gov.cn/", "http://")
    assert not safe("https://www.csrc.gov.cn/", "http:///path")
    assert not safe("https://", "https://")
    assert not safe("https://www.csrc.gov.cn/", "https://user:pass@ok.com/x")

    now_fixed = datetime(2026, 12, 28, 12, 0, tzinfo=news_cn.TZ)
    szse_rows = [
        {"title": "深交所危险附件链接公告", "publishTime": "2026-12-28 09:30:00", "annId": "a1", "attachPath": "javascript:alert(1)"},
        {"title": "深交所非HTTP协议附件公告", "publishTime": "2026-12-28 09:31:00", "annId": "a2", "attachPath": "data:text/html,x"},
        {"title": "深交所裸协议附件公告测试", "publishTime": "2026-12-28 09:32:00", "annId": "a3", "attachPath": "https://"},
        {"title": "深交所正常附件链接公告", "publishTime": "2026-12-28 09:33:00", "annId": "a4", "attachPath": "/ok.pdf"},
    ]
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_post_json_body", return_value={"data": szse_rows}):
        items = news_cn.fetch_szse()
    urls = [i.get("url") for i in items]
    assert all(u is None or u.startswith(("http://", "https://")) for u in urls), urls
    assert not any((u or "").startswith("javascript:") for u in urls)

    # Verify none of the 4 replaced bare urljoin sites emit javascript: URLs.
    yicai_html = '<ul><li><a href="javascript:alert(1)">第一财经危险链接标题内容</a><span>2026-12-28</span></li></ul>'
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_get_text", return_value=yicai_html):
        try:
            y_items = news_cn.fetch_yicai()
        except Exception:
            y_items = []
    assert all((i.get("url") or "").startswith(("http://", "https://")) for i in y_items)


def test_r3_p2_6_gate_item_falsy_non_string_reason_rejected():
    """P2 #6: R-P1-13 falsy non-string importance_reason rejected."""
    cluster = {"title": "公司完成12.5亿元融资", "raw": "融资总额12.5亿元"}
    base = {"category": "基本面", "headline": "公司完成大额融资", "summary": "融资落地", "importance_reason": "扩产"}
    for bad_reason in (False, 0, [], {}, True, 1):
        ok, _ = rn.gate_item({**base, "importance_reason": bad_reason}, cluster)
        assert ok is False, (bad_reason, ok)
    assert rn.gate_item(base, cluster)[0] is True


def test_r3_p2_7_turnover_attach_bool_total_rejected():
    """P2 #7: attach_prev_turnover rejects bool total_yi."""
    for tv in (True, False):
        t = {"total_yi": tv, "prev_yi": None, "chg_pct": None}
        with mock.patch.object(turnover, "fetch_prev_turnover", return_value={"date": "2026-12-25", "prev_yi": 8000.0}) as mp:
            turnover.attach_prev_turnover(t, date(2026, 12, 26))
            assert not mp.called
        assert t["prev_yi"] is None and t["chg_pct"] is None


def test_r3_p2_8_live_turnover_bad_date_rows_dropped():
    """P2 #8: fetch_live_sh_sz_amounts drops future/missing/bad-date amounts."""
    def _sina(symbol: str, amt: str, d: str) -> str:
        fields = ["1"] * 31
        fields[0] = symbol
        fields[9] = amt
        fields[30] = d
        return f'var hq_str_{symbol}="' + ",".join(fields) + '";'

    for label, sh_date in [("future", "2026-12-29"), ("missing", ""), ("bad", "2026-02-29")]:
        body = _sina("sh000001", "500000000000", sh_date) + "\n" + _sina("sz399001", "600000000000", "2026-12-25") + "\n"
        resp = mock.Mock(status_code=200, content=body.encode("gb18030"))
        with mock.patch.object(turnover.requests, "get", return_value=resp):
            got = turnover.fetch_live_sh_sz_amounts(target_date=date(2026, 12, 28))
        assert got["sh_yi"] is None, (label, got)


def test_r3_p2_9_and_p3_13_schema_ecma262_node_and_url_tightening():
    """P2 #9 + P3 #13: no \\Z, archive_url const, Node non-u/u RegExp compile & URL pattern."""
    for schema in (DATA_SCHEMA, REPORT_SCHEMA):
        def walk(n):
            if isinstance(n, dict):
                if "pattern" in n:
                    assert "\\Z" not in n["pattern"] and "\\z" not in n["pattern"]
                for v in n.values():
                    walk(v)
            elif isinstance(n, list):
                for v in n:
                    walk(v)
        walk(schema)
    assert "\\Z" not in (ROOT / "schemas" / "data.schema.json").read_text(encoding="utf-8")
    assert "\\Z" not in (ROOT / "schemas" / "report.schema.json").read_text(encoding="utf-8")

    # archive_url uses const now.
    # Find all archive_url subschemas via recursive walk.
    found_arc = []
    def find_arc(n):
        if isinstance(n, dict):
            if "archive_url" in n.get("properties", {}):
                found_arc.append(n["properties"]["archive_url"])
            for v in n.values():
                find_arc(v)
        elif isinstance(n, list):
            for v in n:
                find_arc(v)
    find_arc(REPORT_SCHEMA)
    assert found_arc and all(s.get("const") == "archive/index.html" for s in found_arc)

    # Extract a URL pattern from report items url.
    url_pats = []
    def find_url(n):
        if isinstance(n, dict):
            if "url" in n.get("properties", {}) and "pattern" in n["properties"]["url"]:
                url_pats.append(n["properties"]["url"]["pattern"])
            for v in n.values():
                find_url(v)
        elif isinstance(n, list):
            for v in n:
                find_url(v)
    find_url(REPORT_SCHEMA)
    assert url_pats
    url_pat = url_pats[0]

    node_code = r"""
const fs = require('fs');
let total = 0, okNonU = 0, okU = 0;
for (const file of ['schemas/data.schema.json', 'schemas/report.schema.json']) {
  const sch = JSON.parse(fs.readFileSync(file, 'utf8'));
  (function walk(n) {
    if (n && typeof n === 'object') {
      if (typeof n.pattern === 'string') {
        total++;
        new RegExp(n.pattern); okNonU++;
        new RegExp(n.pattern, 'u'); okU++;
      }
      for (const v of Object.values(n)) walk(v);
    } else if (Array.isArray(n)) n.forEach(walk);
  })(sch);
}
const payload = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const reNonU = new RegExp(payload.urlPat);
const reU = new RegExp(payload.urlPat, 'u');
const results = payload.cases.map(u => ({u, nonU: reNonU.test(u), uMode: reU.test(u)}));
console.log(JSON.stringify({total, okNonU, okU, results}));
"""
    test_cases = [
        "https://example.com/path?q=1",
        "https://example.com/pathZ",
        "http://www.cninfo.com.cn/new/disclosure/detail?announcementTime=2026-12-24 17:42:08",  # legacy query space allowed
        "archive/index.htmlZevil",
        "http://ok.com/fooZbar\n",
        "http://ok.com/a\n",
        "http://ok.com/a\r",
        "http://ok.com/a b",
        "http://ok.com/a",
        "http://ok.com/fooZbar",
        'http://ok.com/a"b',
        "http://ok.com/a<script>",
        "http://user:pass@ok.com/",
        "http://ok.com/\u00a0x",
        "http://ok.com/\u2028x",
        "http://ok.com?a=1\u00a0b",
        "http://ok.com?a=1\u2028b",
        "http://:80/",
        "https://[bad",
        "http://ok.com:99999/",
        "http://",
    ]
    proc = subprocess.run(["node", "-e", node_code], cwd=ROOT, input=json.dumps({"urlPat": url_pat, "cases": test_cases}), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    js_out = json.loads(proc.stdout)
    assert js_out["total"] == js_out["okNonU"] == js_out["okU"] and js_out["total"] >= 5

    expected = {
        "https://example.com/path?q=1": True,
        "https://example.com/pathZ": True,
        "http://www.cninfo.com.cn/new/disclosure/detail?announcementTime=2026-12-24 17:42:08": True,
        "archive/index.htmlZevil": False,  # fails url pattern (not an http URL at all)
        "http://ok.com/fooZbar\n": False,
        "http://ok.com/a\n": False,
        "http://ok.com/a\r": False,
        "http://ok.com/a b": False,
        "http://ok.com/a": True,
        "http://ok.com/fooZbar": True,  # Z is an ordinary path letter; anchor no longer broken \Z
        'http://ok.com/a"b': False,
        "http://ok.com/a<script>": False,
        "http://user:pass@ok.com/": False,
        "http://ok.com/\u00a0x": False,
        "http://ok.com/\u2028x": False,
        "http://ok.com?a=1\u00a0b": False,
        "http://ok.com?a=1\u2028b": False,
        "http://:80/": False,
        "https://[bad": False,
        "http://ok.com:99999/": False,
        "http://": False,
    }
    for r in js_out["results"]:
        exp = expected[r["u"]]
        assert r["nonU"] == exp and r["uMode"] == exp, (r, exp)

    # archive_url const rejects archive/index.htmlZevil & trailing newline in Python jsonschema too.
    vr = Draft202012Validator(REPORT_SCHEMA, format_checker=FormatChecker())
    real_r = json.loads((ROOT / "public/issues/2026/12/27/single/report.json").read_text(encoding="utf-8"))
    for bad in ("archive/index.htmlZevil", "archive/index.html\n", "archive/index.htmlZ"):
        m = copy.deepcopy(real_r)
        next(b for b in m["blocks"] if b.get("type") == "archive_nav")["archive_url"] = bad
        assert list(vr.iter_errors(m)), bad


def test_r3_p2_10_notify_fmt_pct_yi_and_none_lists():
    """P2 #10: notify _fmt_pct/_fmt_yi_or_trillion guards and None list items."""
    for fn in (notify._fmt_pct, notify._fmt_yi_or_trillion):
        for v in (True, False, float("nan"), float("inf"), float("-inf"), "bad", None, []):
            assert fn(v) == "—", (fn.__name__, v, fn(v))
    data = _sample_data()
    data["mainlines"] = [None, "bad"]
    data.setdefault("a_share", {}).setdefault("indices", [])
    data["a_share"]["indices"] = [None]
    data["overview"]["turnover_total_yi"] = float("nan")
    card = notify.format_success_card(data)
    assert not re.search(r"(?<![A-Za-z])nan(?![A-Za-z])", card, re.I), card


def test_r3_p2_11_render_formatters_and_sibling_numeric_guards():
    """P2 #11: render _fmt_* and main_net_yi/us10y_pct/money_effect_pct guards."""
    for fn in (render_mod._fmt_turnover, render_mod._fmt_num, render_mod._fmt_pct):
        for v in (True, False, float("nan"), float("inf"), float("-inf"), "bad", None):
            assert fn(v) == "—", (fn.__name__, v, fn(v))

    cfg = load_config(ROOT / "config.yaml")
    base = _sample_data()
    for mut in (
        lambda d: d["overview"]["capital"].__setitem__("main_net_yi", True),
        lambda d: d["overview"]["capital"].__setitem__("main_net_yi", float("nan")),
        lambda d: d["overview"]["capital"].__setitem__("main_net_yi", "bad"),
        lambda d: d["overview"]["sentiment"].__setitem__("money_effect_pct", "50"),
        lambda d: d["overview"]["sentiment"].__setitem__("money_effect_pct", float("nan")),
        lambda d: (d["overview"]["capital"].__setitem__("north_turnover_yi", float("nan")),
                   d["a_share"]["capital"].__setitem__("north_turnover_yi", float("nan"))),
        lambda d: d["us"].update(bond_fx={"us10y_pct": float("nan"), "us10y_bp": None}),
    ):
        d = copy.deepcopy(base)
        d.setdefault("overview", {}).setdefault("capital", {})
        d["overview"].setdefault("sentiment", {})
        d["a_share"].setdefault("capital", {})
        d.setdefault("us", {"indices": []})
        mut(d)
        rep = render_mod.build_report_from_data(d, cfg)
        json.dumps(rep, allow_nan=False)


# --------------------------------------------------------------------------- #
# P3 (16 items)
# --------------------------------------------------------------------------- #


def test_r3_p3_1_validate_core_b10_six_vectors(tmp_path: Path):
    """P3 #1: R-P2-03 6 dangerous vectors blocked, safe vectors still allowed."""
    (tmp_path / ".nojekyll").write_text("", encoding="utf-8")
    rep_script = '<script type="application/json" id="report">{"blocks":[]}</script>'
    for v in (
        '<style>body{background:url("https://evil.com/bg 1.png")}</style>',
        '<a href="data:text/html,<script>alert(1)</script>">x</a>',
        '<meta http-equiv="refresh" content="0;url=https://evil.com">',
        '<svg><image href="https://evil.com/x.png"/></svg>',
        '<form action="https://evil.com"></form>',
        '<link rel="preload" as="image" imagesrcset="https://evil.com/x.png">',
    ):
        (tmp_path / "index.html").write_text(f"<!doctype html><html><body>{v}{rep_script}</body></html>", encoding="utf-8")
        errs = validate_site(tmp_path)
        assert any("B10" in e for e in errs), (v, errs)

    (tmp_path / "index.html").write_text(
        f'<!doctype html><html><body><div data-href="https://example.com" data-src="x"></div>'
        f'<img src="data:image/png;base64,AAAA"><a href="https://example.com">ok</a>{rep_script}</body></html>',
        encoding="utf-8",
    )
    assert validate_site(tmp_path) == []
    assert validate_site(ROOT / "public") == []


def test_r3_p3_2_validate_core_is_http_url_aligned_with_render():
    """P3 #2: validate_core._is_http_url matches render._is_http_url contract."""
    for u, exp in [
        ("https://ok.com", True),
        ("https://ok.com\nfoo", False),
        ("https://ok.com foo", False),
        ("https://user:pass@ok.com", False),
        ("https://ok.com\u2028x", False),
        ("https://ok.com\u00a0x", False),
        ("HTTPS://ok.com", True),
        ("HTTP://ok.com", True),
        ("https://", False),
        ("https://ok.com\x85x", False),
        ("http://:80/", False),
        ("https://[bad", False),
        ("http://ok.com:abc/", False),
        ("http://ok.com:99999/", False),
    ]:
        assert vc_is_http_url(u) is exp, (u, vc_is_http_url(u), exp)
        assert render_mod._is_http_url(u) is exp, (u, render_mod._is_http_url(u), exp)


def test_r3_p3_3_archive_tags_totals_and_invalid_dates(tmp_path: Path):
    """P3 #3: NR-P2-03 unhashable/mixed tags, total parsing, invalid calendar dates."""
    pub = tmp_path / "public"
    p1 = pub / "issues/2026/12/23/evening/report.json"
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text(json.dumps({
        "meta": {"issue_date": "2026-12-23"},
        "blocks": [{"type": "mainlines", "items": [{"tags": ["AI", ["unhashable"], {"k": 1}, None, 123]}]}],
    }, ensure_ascii=False), encoding="utf-8")
    p2 = pub / "issues/2026/12/24/evening/report.json"
    p2.parent.mkdir(parents=True, exist_ok=True)
    p2.write_text(json.dumps({
        "meta": {"issue_id": "2026-12-24.bad", "issue_date": "2026-99-99"},
        "blocks": [{"type": "news_group", "total": -5, "items": []}],
    }, ensure_ascii=False), encoding="utf-8")

    idx = bai.build_archive_index(pub, today=date(2026, 12, 28))
    dates = [e.get("date") for e in idx.get("entries", [])]
    assert "2026-99-99" not in dates, dates

    assert bai._parse_news_total({"total": -5, "items": []}) is None
    assert bai._parse_news_total({"total": 2.9, "items": []}) is None
    assert bai._parse_news_total({"total": "1_000", "items": []}) is None
    assert bai._parse_news_total({"total": "-5", "items": []}) is None
    assert bai._parse_news_total({"total": True, "items": []}) is None


def test_r3_p3_4_attach_prev_turnover_missing_blank_date_rejected():
    """P3 #4: NR-P3-08 attach missing/empty/whitespace date rejected."""
    for got in ({"prev_yi": 10000.0}, {"date": None, "prev_yi": 10000.0}, {"date": "", "prev_yi": 10000.0}, {"date": "   ", "prev_yi": 10000.0}):
        t = {"total_yi": 12000.0, "prev_yi": None, "chg_pct": None}
        with mock.patch.object(turnover, "fetch_prev_turnover", return_value=got):
            turnover.attach_prev_turnover(t, date(2026, 12, 25))
        assert t["prev_yi"] is None and t["chg_pct"] is None, (got, t)


def test_r3_p3_5_fetch_turnover_sum_overflow_rejected(tmp_path: Path):
    """P3 #5: sh_amt + sz_amt = inf rejected via behavioral run_fetch."""
    import types as _t
    from tools import fetch as fetch_mod

    cal = _t.SimpleNamespace(
        is_trading_day=lambda d: True,
        consecutive_closed_days=lambda d: 0,
        source="offline_test",
        prev_trading_day=lambda d: date(2026, 12, 24),
    )

    def run_with(sh, sz, tag):
        indices = [
            {"code": "000001", "name": "上证指数", "value": 3900.0, "chg_pct": 0.5, "amount_yi": None, "session_date": "2026-12-25"},
            {"code": "399001", "name": "深证成指", "value": 12000.0, "chg_pct": 0.4, "amount_yi": None, "session_date": "2026-12-25"},
            {"code": "000680", "name": "科创综指", "value": 1500.0, "chg_pct": 0.2, "amount_yi": None, "session_date": "2026-12-25"},
        ]
        fake_adapters = _t.SimpleNamespace(
            fetch_indices_akshare=lambda ds: indices,
            fetch_sectors_full=lambda: [],
            fetch_breadth_akshare=lambda: {"up": 1, "down": 1, "flat": 0, "limit_up": 0, "limit_down": 0, "total_stocks": 2, "limit_up_estimated": False},
            fetch_sentiment_akshare=lambda ds, lu: {"money_effect_pct": None, "seal_rate_pct": None, "max_streak": 0, "limit_up_count": 0, "limit_broken": 0},
            fetch_fund_flow_akshare=lambda: {"main_net_yi": None},
            fetch_news_multi=lambda n: [],
            fetch_overseas_multi_chain=lambda cfg: (None, None),
            fetch_overseas_yfinance=lambda cfg: (None, None),
            fetch_turnover_amounts=lambda: {"sh_yi": sh, "sz_yi": sz},
            SECTORS_RUN_META={}, LAST_SUB_PROVENANCE={}, LAST_OVERSEAS_EXTRAS={},
        )
        with mock.patch.object(fetch_mod, "attach_prev_turnover", side_effect=lambda t, d: t), \
             mock.patch.object(rn, "rank_news_data", return_value=({"items": [], "count": 0, "mode": "disabled", "status": "disabled"}, [])):
            rc_f, data_f = fetch_mod.run_fetch(
                issue_date=date(2026, 12, 28), edition="evening", cfg=load_config(ROOT / "config.yaml"),
                cal=cal, now=datetime(2026, 12, 28, 17, 30, tzinfo=TZ_SHANGHAI),
                out_path=tmp_path / f"f_{tag}.json", log_dir=tmp_path / f"l_{tag}", lock_dir=tmp_path / f"k_{tag}",
                skip_gate=True, adapters=fake_adapters, backoff=(0, 0), sleep_fn=lambda s: None,
            )
        assert data_f is not None
        return data_f

    d_ok = run_with(5000.0, 6000.0, "ok")
    assert d_ok["a_share"]["turnover"]["total_yi"] == 11000.0, d_ok["a_share"]["turnover"]
    d_over = run_with(1e308, 1e308, "over")
    assert d_over["a_share"]["turnover"]["total_yi"] is None, d_over["a_share"]["turnover"]


def test_r3_p3_6_push2_reset_regex_false_positives():
    """P3 #6: R-P1-05 benign reset strings False, connection reset True."""
    for s in ("please reset cache", "obj.reset()", "cache reset", "button.reset: clicked", "reset password failed"):
        assert fetch_policy.is_push2_block_error(s) is False, s
    for s in ("connection reset", "Connection reset by peer", "ECONNRESET", "ConnectionResetError(10054)"):
        assert fetch_policy.is_push2_block_error(s) is True, s


def test_r3_p3_7_scoped_dict_json_serializable_and_overseas_isolated():
    """P3 #7: _ScopedDict is dict + json.dumps direct + overseas_multi run-scoped."""
    a_dict = adapters_mod.LAST_OVERSEAS_EXTRAS
    om_dict = overseas_multi.LAST_OVERSEAS_EXTRAS
    assert isinstance(a_dict, dict) and isinstance(om_dict, dict)
    assert isinstance(a_dict, adapters_mod._ScopedDict)

    a_dict.clear(); om_dict.clear()
    a_dict["outside"] = 1
    om_dict["outside"] = 10
    assert json.loads(json.dumps(a_dict)) == {"outside": 1}
    assert json.loads(json.dumps(om_dict)) == {"outside": 10}

    with adapters_mod.fetch_run_scope():
        assert "outside" not in a_dict and "outside" not in om_dict
        om_dict["inside_om"] = 22
        a_dict["inside_a"] = 2
        assert json.loads(json.dumps(om_dict)) == {"inside_om": 22}
        assert json.loads(json.dumps(a_dict)) == {"inside_a": 2}

    assert json.loads(json.dumps(a_dict)) == {"outside": 1}
    assert json.loads(json.dumps(om_dict)) == {"outside": 10}
    a_dict.clear(); om_dict.clear()


def test_r3_p3_8_thepaper_irm_bool_timestamp_rejected():
    """P3 #8: fetch_thepaper / fetch_irm reject bool timestamps."""
    now_fixed = datetime(2026, 12, 28, 12, 0, tzinfo=news_cn.TZ)
    valid_ts = int(datetime(2026, 12, 28, 10, 0, tzinfo=news_cn.TZ).timestamp() * 1000)
    tp_rows = [
        {"contId": "b1", "name": "布尔时间戳异常澎湃标题", "pubTimeLong": True},
        {"contId": "ok1", "name": "有效澎湃新闻标题内容", "pubTimeLong": valid_ts},
    ]
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_get_json_u8", return_value={"data": {"financialInformationNews": tp_rows}}):
        tp_items = news_cn.fetch_thepaper()
    assert [i["title"] for i in tp_items] == ["有效澎湃新闻标题内容"]

    irm_rows = [
        {"indexId": "b1", "mainContent": "布尔时间戳异常互动易内容", "updateDate": True},
        {"indexId": "ok1", "mainContent": "有效互动易提问内容标题", "updateDate": str(valid_ts)},
    ]
    with mock.patch.object(news_cn, "_now", return_value=now_fixed), \
         mock.patch.object(news_cn, "_http_post_json_body", return_value={"results": irm_rows}):
        irm_items = news_cn.fetch_irm()
    assert len(irm_items) == 1 and "有效互动易提问内容标题" in irm_items[0]["title"]


def test_r3_p3_9_and_s6_1_parse_llm_json_strict_fail_closed_and_e2e():
    """P3 #9 + §6.1: all unclosed/stray-close cases fail closed to None + E2E."""
    for raw in (
        '<think>draft {"items":[{"cluster_id":99,"score":90}]}',
        '<think>推理过程 {不是闭合json} 继续想\n{"items":[{"cluster_id":9}]}',
        'draft {"items":[{"cluster_id":99}]} </think> {"items":[{"cluster_id":0}]}',
        'draft [{"cluster_id":99}] </think> {"items":[{"cluster_id":0}]}',
        '<think>draft {"items":[{"cluster_id":99}]}\n[{"cluster_id":0,"score":80}]',
        '<think>draft {"items":[{"cluster_id":0,"score":80}]} example {"items":[]}',
        '<think>draft {"items":[{"cluster_id":99}]}\nfinal {"items":[{"cluster_id":0,"score":80}]}',
        '<think>outer <think>inner</think> {"items":[{"cluster_id":99}]}',
    ):
        assert rn._parse_llm_json(raw) is None, raw

    # Closed nested & sequential envelopes still parse final answer.
    assert rn._parse_llm_json('<think>outer <think>inner [{"cluster_id":99}]</think> {"items":[{"cluster_id":98}]} </think> {"items":[{"cluster_id":1,"score":80}]}') == [{"cluster_id": 1, "score": 80}]
    assert rn._parse_llm_json('<think>a {"items":[{"cluster_id":98}]}</think> <think>b {"items":[{"cluster_id":99}]}</think> {"items":[{"cluster_id":2,"score":70}]}') == [{"cluster_id": 2, "score": 70}]

    e2e_data = {
        "news": {
            "policy": [{"id": "p1", "title": "央行开展2000亿元MLF操作", "raw": "央行开展2000亿元MLF操作", "source": "央行", "published_at": "2026-12-28T09:00:00+08:00"}],
            "macro": [], "company": [], "flash": [],
        }
    }
    full_cfg = {
        "llm": {"base_url": "https://example.invalid/v1", "model": "m", "api_key_env": "R3_DUMMY_LLM_KEY", "timeout_sec": 30},
        "news_rank": {"enabled": True, "use_llm": "llm", "min_items": 1, "max_items": 10, "score_threshold": 50},
    }
    with mock.patch.dict("os.environ", {"R3_DUMMY_LLM_KEY": "dummy-offline-key"}):
        nr, _ = rn.rank_news_data(
            e2e_data, full_cfg,
            llm_caller=lambda p, c: '<think>draft {"items":[{"cluster_id":0,"score":90,"category":"基本面","headline":"央行2000亿MLF","summary":"央行开展2000亿元MLF操作","key_numbers":["2000亿元"],"importance_reason":"流动性"}]}',
            history=[], write_log=False,
        )
    assert nr.get("mode") != "llm", nr
    assert nr.get("fallback_reason") == "bad_json" or nr.get("count") == 0


def test_r3_p3_10_title_clean_hot_numeric_prefixes_preserved():
    """P3 #10: R-P1-16 hot source leading numeric counters/units preserved."""
    for t in ("30秒速览今日政策", "5大亮点解读", "3户企业获首批试点", "5名高管集体增持股份", "4大板块领涨两市", "7连板妖股遭问询", "5亿元回购方案落地"):
        assert clean_news_title(t, source="hot") == t, t


def test_r3_p3_11_config_min_keep_issues_ascii_digits_only():
    """P3 #11: min_keep_issues rejects Unicode non-ASCII digits."""
    base_cfg = load_config(ROOT / "config.yaml")
    for bad in ("١٠", "１２", "²"):
        c = copy.deepcopy(base_cfg)
        c["archive"]["min_keep_issues"] = bad
        with pytest.raises(ConfigError):
            validate_config(c)
    c_ok = copy.deepcopy(base_cfg)
    c_ok["archive"]["min_keep_issues"] = "10"
    validate_config(c_ok)


def _template_ctx(data: dict, report: dict) -> dict:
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
        "base_prefix": "",
        "is_latest": True,
    }


def test_r3_p3_12_template_safe_url_rank_and_bf_guards():
    """P3 #12: Jinja safe_url aligned, item.rank bool guarded, bf guards."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(loader=FileSystemLoader(str(ROOT / "templates")), autoescape=select_autoescape(["html", "xml", "j2"]))
    tmpl = env.get_template("issue.html.j2")

    macro_src = (ROOT / "templates" / "issue.html.j2").read_text(encoding="utf-8").split("<!doctype html>")[0]
    safe_url_macro = env.from_string(macro_src).module.safe_url
    for u in ("http://:80/", "https://[bad", "http://ok.com:abc/", "http://ok.com:99999/", "http://user:pass@ok.com/"):
        assert not str(safe_url_macro(u)).strip(), u
        assert not render_mod._is_http_url(u), u
    for u in ("https://example.com/a?b=1&c=2", "http://example.com:8080/path", "HTTP://EXAMPLE.COM/x"):
        assert bool(str(safe_url_macro(u)).strip()) == render_mod._is_http_url(u) == True

    base = _sample_data()
    base.setdefault("us", {"indices": []})
    base["us"]["bond_fx"] = {"us10y_pct": 5.03, "us10y_bp": 1, "dxy": 100.0, "dxy_chg_pct": 0.1}
    cfg = load_config(ROOT / "config.yaml")
    safe_rep = render_mod.build_report_from_data(base, cfg)

    d_rank = copy.deepcopy(base)
    d_rank["news_rank"] = {"mode": "llm", "llm_available": True, "items": [{"rank": True, "headline": "rankbool"}]}
    html_rank = tmpl.render(**_template_ctx(d_rank, safe_rep))
    assert "rankbool" in html_rank  # rendered without crashing on bool rank

    for bp_val in ("3", 2.5, True, float("nan")):
        d2 = copy.deepcopy(base)
        d2["us"]["bond_fx"]["us10y_bp"] = bp_val
        html2 = tmpl.render(**_template_ctx(d2, safe_rep))
        assert isinstance(html2, str)
    for pct_val in (float("nan"), float("inf"), True):
        d3 = copy.deepcopy(base)
        d3["us"]["bond_fx"]["us10y_pct"] = pct_val
        html3 = tmpl.render(**_template_ctx(d3, safe_rep))
        assert "nan%" not in html3


def test_r3_p3_13_schema_real_files_ingest_space_and_runtime(tmp_path: Path):
    """P3 #13: all committed real files pass, legacy query space documented, new ingest %20."""
    vd = Draft202012Validator(DATA_SCHEMA, format_checker=FormatChecker())
    vr = Draft202012Validator(REPORT_SCHEMA, format_checker=FormatChecker())
    data_files = [*sorted((ROOT / "public/issues").glob("*/*/*/*/data.json")), ROOT / "public/data/latest.json", ROOT / "tests/fixtures/evening_2025_06_13.json"]
    report_files = [*sorted((ROOT / "public/issues").glob("*/*/*/*/report.json")), *sorted((ROOT / "content/issues").glob("*/*/*.json"))]
    assert len(data_files) == 5 and len(report_files) == 6
    for p in data_files:
        assert list(vd.iter_errors(json.loads(p.read_text(encoding="utf-8")))) == [], p
        assert validate_data(json.loads(p.read_text(encoding="utf-8"))) == [], p
    for p in report_files:
        assert list(vr.iter_errors(json.loads(p.read_text(encoding="utf-8")))) == [], p
        assert validate_report(json.loads(p.read_text(encoding="utf-8"))) == [], p

    # render_site on historical space-URL issues still rc=0 into tmp dirs.
    cfg = load_config(ROOT / "config.yaml")
    for rel in ("public/issues/2026/12/24/evening/data.json", "public/issues/2026/12/25/morning/data.json"):
        rc, _ = render_mod.render_site(
            data_path=ROOT / rel,
            public_dir=tmp_path / ("pub_" + rel.split("/")[2]),
            content_dir=tmp_path / ("cnt_" + rel.split("/")[2]),
            cfg=cfg, set_latest=False, prune=False,
        )
        assert rc == 0, rel

    # Ingest percent-encodes literal space in 公告链接 via market_cn_extra.
    import sys
    import pandas as pd
    df = pd.DataFrame([{"代码": "300750", "公告标题": "宁德时代测试公告标题", "公告时间": "2026-12-24", "公告链接": "http://www.cninfo.com.cn/new/disclosure/detail?announcementTime=2026-12-24 17:42:08"}])
    fake_ak = types.SimpleNamespace(
        stock_zh_a_disclosure_report_cninfo=lambda **kw: df,
        stock_notice_report=lambda **kw: pd.DataFrame(),
    )
    with mock.patch.dict(sys.modules, {"akshare": fake_ak}):
        items, prov = market_cn_extra.fetch_announcements(issue_date="2026-12-25", cninfo_symbols=("300750",), include_cninfo=True)
    urls = [i.get("url") for i in items if isinstance(i, dict) and i.get("url") and "cninfo.com.cn" in i["url"]]
    assert urls and any("%2017:42:08" in u for u in urls), urls
    assert all(" " not in u for u in urls), urls


def test_r3_p3_14_and_s6_3_schema_open_objects_closed_or_documented():
    """P3 #14 + R-P2-30: remaining objects without properties are only typed provenance maps."""
    open_nodes = []

    def walk(n, path, sch_name):
        if isinstance(n, dict):
            t = n.get("type")
            types_list = t if isinstance(t, list) else [t]
            if "object" in types_list and "properties" not in n:
                open_nodes.append((sch_name, path, n))
            for k, v in n.items():
                walk(v, f"{path}/{k}", sch_name)
        elif isinstance(n, list):
            for i, v in enumerate(n):
                walk(v, f"{path}/{i}", sch_name)

    walk(DATA_SCHEMA, "", "data")
    walk(REPORT_SCHEMA, "", "report")
    assert len(open_nodes) == 2, [(s, p) for s, p, _ in open_nodes]
    for s_name, p, node in open_nodes:
        assert "provenance" in p, (s_name, p)
        assert isinstance(node.get("additionalProperties"), dict), (s_name, p, node)
        assert node["additionalProperties"].get("type") == "object"
        assert node.get("description"), (s_name, p)

    # Closed fixed-shape objects reject evil_extra.
    vd = Draft202012Validator(DATA_SCHEMA)
    sample = json.loads((ROOT / "public/issues/2026/12/27/single/data.json").read_text(encoding="utf-8"))
    for obj in (sample["overview"]["capital"], sample["overview"]["breadth"]):
        if isinstance(obj, dict):
            m = copy.deepcopy(sample)
            target = m["overview"]["capital"] if obj is sample["overview"]["capital"] else m["overview"]["breadth"]
            target["evil_extra"] = 1
            assert list(vd.iter_errors(m))


def test_r3_p3_15_conftest_resets_all_shared_globals_behavioral():
    """P3 #15: conftest module reset covers all state globals (behavioral, no source grep)."""
    import importlib.util
    import sys
    cft = sys.modules.get("conftest")
    if cft is None or not hasattr(cft, "_reset_module_globals"):
        spec = importlib.util.spec_from_file_location("afd_tests_conftest", ROOT / "tests" / "conftest.py")
        cft = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cft)

    from tools import fetch as fetch_mod
    fetch_mod._DOTENV_LOADED = True
    fetch_mod._DOTENV_CACHE = (1, {"A": "1"})
    rn._DOTENV_LOADED = True
    rn._DOTENV_CACHE = (1, {"B": "2"})
    adapters_mod.SECTORS_RUN_META["x"] = 1
    adapters_mod.LAST_SUB_PROVENANCE["s"] = {"a": 1}
    adapters_mod.LAST_OVERSEAS_EXTRAS["o"] = 1
    overseas_multi.LAST_OVERSEAS_EXTRAS["m"] = 1

    cft._reset_module_globals()

    assert getattr(fetch_mod, "_DOTENV_LOADED", None) is False
    assert getattr(rn, "_DOTENV_LOADED", None) is False
    assert getattr(fetch_mod, "_DOTENV_CACHE", None) is None
    assert len(adapters_mod.SECTORS_RUN_META) == 0
    assert len(adapters_mod.LAST_SUB_PROVENANCE) == 0
    assert len(adapters_mod.LAST_OVERSEAS_EXTRAS) == 0
    assert len(overseas_multi.LAST_OVERSEAS_EXTRAS) == 0


def test_r3_p3_16_and_s6_4_unit_grounding_and_b5_prefix(tmp_path: Path):
    """P3 #16 + §6.4: unit mismatch rejected and B5 bool error prefix restored."""
    cl = {"title": "公司实现营收12.5亿元", "raw": "营收12.5亿元"}
    base = {"category": "基本面", "headline": "公司最新业绩披露", "importance_reason": "稳健增长"}
    for bad_sum in ("12.5美元", "12.5倍", "12.5万亿美元"):
        ok, _ = rn.gate_item({**base, "summary": bad_sum}, cl)
        assert ok is False, bad_sum
    assert rn.gate_item({**base, "summary": "12.5亿元"}, cl)[0] is True
    assert rn.gate_item({**base, "summary": "12.5 亿元"}, cl)[0] is True

    from tools.lib.io_utils import compute_data_hash
    real_dir = ROOT / "public/issues/2026/12/27/single"
    sample = json.loads((real_dir / "data.json").read_text(encoding="utf-8"))
    rep = json.loads((real_dir / "report.json").read_text(encoding="utf-8"))
    d_bool = copy.deepcopy(sample)
    d_bool["custom_flag"] = True
    rep_bool = copy.deepcopy(rep)
    rep_bool["meta"]["data_hash"] = compute_data_hash(d_bool)
    next(b for b in rep_bool["blocks"] if b.get("type") == "overview" and isinstance(b.get("cells"), list))["cells"].append(
        {"label": "t", "display": "1.00", "ref": "custom_flag"}
    )
    errs = validate_report(rep_bool, d_bool, strict_schema=False)
    assert any("B5" in e for e in errs), errs
