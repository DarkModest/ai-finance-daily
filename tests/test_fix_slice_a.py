"""Regression tests for Slice A full-review findings (2026-12-28)."""
from __future__ import annotations

import copy
import json
import subprocess
from datetime import timedelta, timezone
from pathlib import Path

import pytest
import yaml

import tools.daily as daily_mod
import tools.preflight as preflight_mod
import tools.publish as publish_mod
from tools.build_archive_index import scan_entries
from tools.daily import run_daily
from tools.lib.io_utils import atomic_write_json, canonical_json, resolve_ref
from tools.lib.logger import redact_obj, redact_text
from tools.lib.validate_core import (
    _parse_display_number,
    validate_data,
    validate_report,
    validate_site,
)
from tools.notify import check_card_lines, format_failure_card, format_success_card
from tools.publish import format_commit_message, run_publish
from tools.render import build_report_from_data

REPO_ROOT = Path(__file__).resolve().parents[1]


# --- R-P1-01 -----------------------------------------------------------------

def test_url_whitelist_validate_data_and_report(sample_data, cfg):
    for bad_url in (
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "//evil.example/x",
        " https://example.com/a",
        "\thttps://example.com/a",
        "https://example.com/a\n",
        "ftp://example.com/a",
        "http://",
    ):
        d = copy.deepcopy(sample_data)
        d["news"]["flash"][0]["url"] = bad_url
        errs = validate_data(d)
        assert errs, f"expected validate_data error for {bad_url!r}"
        assert any("url" in e.lower() or "https?://" in e for e in errs)
        errs_no_schema = validate_data(d, strict_schema=False)
        assert any("url" in e.lower() for e in errs_no_schema)

        rep = build_report_from_data(sample_data, cfg)
        for b in rep["blocks"]:
            if b["type"] == "news_group" and b.get("category") == "flash" and b["items"]:
                b["items"][0]["url"] = bad_url
                break
        rerrs = validate_report(rep, sample_data)
        assert rerrs, f"expected report url error for {bad_url!r}"

    ok_d = copy.deepcopy(sample_data)
    ok_d["news"]["flash"][0]["url"] = None
    assert validate_data(ok_d) == []
    ok_d["news"]["flash"][0]["url"] = "https://example.com/a?b=1"
    assert validate_data(ok_d) == []


# --- R-P1-08 -----------------------------------------------------------------

def test_redact_text_bypasses_and_idempotence():
    cases = [
        "fatal: Authentication failed for 'https://myuser:ghp_SECRET123@github.com/org/repo.git/'",
        'api_key="sk-SECRET1234567890"',
        '{"SENSENOVA_API_KEY": "sk-SECRET1234567890", "token": "tok_SECRET999"}',
        "upstream rejected Bearer sk-SECRET1234567890",
        "Cookie: sid=SECRET_COOKIE_VAL; session=SECRET2; theme=dark",
        'x-api-key: "sk-SECRET1234567890" passwd=my_password_123 credential=cred_abc',
    ]
    secrets = ["myuser", "ghp_SECRET123", "sk-SECRET1234567890", "tok_SECRET999", "SECRET_COOKIE_VAL", "SECRET2", "my_password_123", "cred_abc"]
    for text in cases:
        out = redact_text(text)
        assert redact_text(out) == out  # idempotent
        for s in secrets:
            assert s not in out, f"{s!r} leaked in {out!r}"
    assert redact_obj({"x-api-key": "abc", "passwd": "p", "user-session": "s", "api_key": "k"}) == {
        "x-api-key": "[REDACTED]",
        "passwd": "[REDACTED]",
        "user-session": "[REDACTED]",
        "api_key": "[REDACTED]",
    }


# --- R-P1-09 / R-P1-10 -------------------------------------------------------

class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _Cal:
    def is_trading_day(self, _day):
        return True


def test_daily_redacts_before_tail_truncation(tmp_path, sample_data):
    out = "token=" + ("Q" * 350) + "SECRET_TAIL_999"
    # Ensure naive slicing would cut off 'token=' prefix and expose tail.
    assert "token=" not in out[-300:]

    def runner(cmd, **kw):
        if any("fetch.py" in str(p) for p in cmd):
            return _Proc(1, "", out)
        return _Proc(0, "ok", "")

    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=_Cal(), enable_publish=False, push=False,
    )
    assert code != 0
    assert "SECRET_TAIL_999" not in card
    assert "QQQQ" not in card
    assert check_card_lines(card)


def test_daily_notify_failure_after_push_has_accurate_status(tmp_path, sample_data, monkeypatch):
    p = tmp_path / "data" / "fetched" / "2026" / "12" / "2026-12-24-evening.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")

    def runner(cmd, **kw):
        return _Proc(0, "ok", "")

    def boom(*a, **kw):
        raise RuntimeError("card boom\nsecond line")

    monkeypatch.setattr(daily_mod, "format_success_card", boom)
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=_Cal(), enable_publish=True, push=True,
    )
    assert code != 0
    assert "状态：已推送成功，仅通知发送失败" in card
    assert "已停止发布，未推送，未覆盖历史期次" not in card
    assert "card boom second line" in card
    assert check_card_lines(card)


# --- R-P1-11 / R-P2-06 -------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8")
    return proc.stdout


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "slice-a@example.com")
    _git(repo, "config", "user.name", "Slice A")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def test_publish_non_ascii_quotepath_and_dirty_index(tmp_path):
    repo = _init_git_repo(tmp_path)
    _git(repo, "config", "core.quotepath", "true")
    pub = repo / "public"
    pub.mkdir()
    (pub / "中文页面.html").write_text("<html>ok</html>\n", encoding="utf-8")
    code, msg = run_publish(repo_root=repo, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert code == 0, msg
    assert "push omitted until M3" not in msg
    committed = _git(repo, "-c", "core.quotepath=false", "show", "--name-only", "--format=", "HEAD")
    assert "public/中文页面.html" in committed

    # Dirty index refusal BEFORE git add: pre-staged secret.env stays, public/new.html NOT staged.
    (repo / "secret.env").write_text("X=1\n", encoding="utf-8")
    _git(repo, "add", "secret.env")
    (pub / "new.html").write_text("new\n", encoding="utf-8")
    code2, msg2 = run_publish(repo_root=repo, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert code2 != 0
    assert "REFUSED" in msg2
    staged = _git(repo, "-c", "core.quotepath=false", "diff", "--cached", "--name-only").splitlines()
    assert staged == ["secret.env"]


def test_publish_post_stage_refusal_unstages_only_own_adds(tmp_path, monkeypatch):
    repo = _init_git_repo(tmp_path)
    pub = repo / "public"
    pub.mkdir()
    (pub / "pre.html").write_text("pre\n", encoding="utf-8")
    _git(repo, "add", "public/pre.html")  # pre-existing whitelist staging
    (pub / "added_by_publish.html").write_text("new\n", encoding="utf-8")

    real_staged = publish_mod._staged_paths
    calls = {"n": 0}

    def fake_staged(rp):
        calls["n"] += 1
        paths = real_staged(rp)
        if calls["n"] == 2:
            return paths + ["post_injected_nonwhitelist.env"]
        return paths

    monkeypatch.setattr(publish_mod, "_staged_paths", fake_staged)
    code, msg = run_publish(repo_root=repo, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert code != 0 and "REFUSED" in msg
    monkeypatch.setattr(publish_mod, "_staged_paths", real_staged)
    staged_after = real_staged(repo)
    assert "public/pre.html" in staged_after  # pre-existing staging preserved
    assert "public/added_by_publish.html" not in staged_after  # our add unstaged
    assert (pub / "added_by_publish.html").exists()  # worktree untouched


def test_commit_message_strict_date_and_trailer_injection():
    assert format_commit_message("2026-12-28", "single") == "daily(2026-12-28): single 休市合刊"
    for bad_date in ("2026-99-99", "2026-02-30", "bad-date"):
        with pytest.raises(ValueError):
            format_commit_message(bad_date, "evening")
    for bad_reason in ("ok\nFake-Trailer: injected", "ok\r\nFake-Trailer: x", "line1\nline2"):
        with pytest.raises(ValueError):
            format_commit_message("2026-12-28", "evening", fix_reason=bad_reason)
    assert format_commit_message("2026-12-28", "evening", fix_reason="补跑数据修正")


# --- R-P1-12 -----------------------------------------------------------------

@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_json_serialization_and_data_validation_reject_nonfinite(tmp_path, sample_data, bad):
    with pytest.raises(ValueError):
        atomic_write_json(tmp_path / "nan.json", {"v": bad})
    assert not (tmp_path / "nan.json").exists()
    with pytest.raises(ValueError):
        canonical_json({"v": bad})

    d = copy.deepcopy(sample_data)
    d["a_share"]["turnover"]["total_yi"] = bad
    errs = validate_data(d)
    assert any("non-finite" in e for e in errs)


def test_validate_site_catches_nan_and_bad_json_in_report_script(tmp_path):
    (tmp_path / ".nojekyll").write_text("", encoding="utf-8")
    for payload in (
        '{"blocks": [], "v": NaN}',
        '{"blocks": [], "v": Infinity}',
        '{"blocks": [], "v": -Infinity}',
        '{"blocks": [',
    ):
        (tmp_path / "index.html").write_text(
            f'<html><body><script type="application/json" id="report">{payload}</script></body></html>',
            encoding="utf-8",
        )
        errs = validate_site(tmp_path)
        assert any("#report JSON" in e for e in errs), payload

    (tmp_path / "index.html").write_text(
        '<html><body><script type="application/json" id="report">{"blocks":[]}</script></body></html>',
        encoding="utf-8",
    )
    assert validate_site(tmp_path) == []


# --- R-P2-02 / R-P2-07 / R-P2-31 ---------------------------------------------

def test_a12_skips_best_effort_provenance(sample_data):
    d = copy.deepcopy(sample_data)
    d["meta"]["data_status"] = "ok"
    d["meta"]["provenance"]["a_share.market_extras"] = {"status": "unavailable", "best_effort": True}
    assert validate_data(d) == []
    d["meta"]["provenance"]["a_share.market_extras"]["best_effort"] = False
    assert any("A12" in e for e in validate_data(d))


def test_validate_data_malformed_types_never_raise(sample_data):
    d1 = copy.deepcopy(sample_data)
    d1["a_share"]["indices"][0]["value"] = "not-a-number"
    errs = validate_data(d1, strict_schema=False)
    assert errs and all(isinstance(e, str) for e in errs)

    for nr in ("corrupt", 123, ["x"], {"items": "corrupt"}, {"items": ["not-dict"]}):
        d2 = copy.deepcopy(sample_data)
        d2["news_rank"] = nr
        errs = validate_data(d2, strict_schema=False)
        assert errs, f"expected error for news_rank={nr!r}"

    for junk in (None, [], "str", 42, {"meta": "bad"}, {"meta": {"issue_date": 123}, "a_share": {"indices": [None, "x", 3]}}):
        assert isinstance(validate_data(junk, strict_schema=False), list)


def test_b5_unicode_minus_bool_and_b6_id_url_consistency(sample_data, cfg):
    assert _parse_display_number("−1.23%") == pytest.approx(-1.23)
    assert _parse_display_number("−1.23") == pytest.approx(-1.23)

    # B5 must exclude bool (True must not compare as 1.0).
    d_bool = copy.deepcopy(sample_data)
    d_bool["custom_flag"] = True
    rep_bool = build_report_from_data(sample_data, cfg)
    rep_bool["blocks"][0]["cells"].append({"label": "t", "display": "1.00", "ref": "custom_flag"})
    assert any("B5" in e for e in validate_report(rep_bool, d_bool))

    # B6: tampered URL and duplicate items without id
    rep = build_report_from_data(sample_data, cfg)
    for b in rep["blocks"]:
        if b["type"] == "news_group" and b["items"]:
            b["items"][0]["url"] = "https://evil.example/tampered"
            break
    assert any("B6 news url mismatch" in e for e in validate_report(rep, sample_data))

    rep2 = build_report_from_data(sample_data, cfg)
    for b in rep2["blocks"]:
        if b["type"] == "news_group" and b["items"]:
            it = copy.deepcopy(b["items"][0])
            it.pop("id", None)
            b["items"].extend([it, copy.deepcopy(it)])
            break
    assert any("without id" in e for e in validate_report(rep2, sample_data))


def test_effective_date_index_codes_24_25_27():
    p24 = REPO_ROOT / "public/issues/2026/12/24/evening/data.json"
    p25 = REPO_ROOT / "public/issues/2026/12/25/morning/data.json"
    p27 = REPO_ROOT / "public/issues/2026/12/27/single/data.json"
    d24 = json.loads(p24.read_text(encoding="utf-8"))
    assert validate_data(d24) == []
    d25 = json.loads(p25.read_text(encoding="utf-8"))
    assert validate_data(d25) == []
    d27 = json.loads(p27.read_text(encoding="utf-8"))
    assert validate_data(d27) == []

    # 25+ with legacy 399001 set still fails A2
    bad25 = copy.deepcopy(d25)
    bad25["a_share"]["indices"] = copy.deepcopy(d24["a_share"]["indices"])
    bad25["meta"]["data_status"] = "ok"
    assert any("A2" in e for e in validate_data(bad25))


# --- R-P2-03 -----------------------------------------------------------------

def test_validate_site_root_escape_external_img_protocol_relative(tmp_path):
    root = tmp_path / "site"
    root.mkdir()
    (root / ".nojekyll").write_text("", encoding="utf-8")
    (tmp_path / "outside.html").write_text("secret", encoding="utf-8")
    report_script = '<script type="application/json" id="report">{"blocks":[]}</script>'

    (root / "index.html").write_text(f'<html><body><a href="../outside.html">x</a>{report_script}</body></html>', encoding="utf-8")
    assert any("escapes site root" in e for e in validate_site(root))

    (root / "index.html").write_text(
        f'<html><body><img src="https://evil.example/a.png"><script src="//evil.example/b.js"></script>'
        f'<link href="//evil.example/c.css" rel="stylesheet"><a href="//evil.example">l</a>{report_script}</body></html>',
        encoding="utf-8",
    )
    errs = validate_site(root)
    assert any("external resource src" in e for e in errs)
    assert any("external <script" in e for e in errs)
    assert any("external <link" in e for e in errs)
    assert any("protocol-relative" in e for e in errs)

    # Legitimate outbound article links remain allowed.
    (root / "index.html").write_text(
        f'<html><body><a href="https://quote.eastmoney.com/unify/r/1.000001">quote</a>{report_script}</body></html>',
        encoding="utf-8",
    )
    assert validate_site(root) == []
    assert validate_site(REPO_ROOT / "public") == []


# --- R-P2-04 -----------------------------------------------------------------

def test_archive_index_uses_dir_slot_not_meta_edition(tmp_path):
    pub = tmp_path / "public"
    ed = pub / "issues" / "2026" / "12" / "24" / "evening"
    ed.mkdir(parents=True)
    (ed / "report.json").write_text(
        json.dumps({"meta": {"issue_date": "2026-12-24", "edition": "../../evil", "issue_id": "../../evil"}, "blocks": []}),
        encoding="utf-8",
    )
    bad_slot = pub / "issues" / "2026" / "12" / "24" / "evilslot"
    bad_slot.mkdir()
    (bad_slot / "report.json").write_text(json.dumps({"meta": {"edition": "morning"}, "blocks": []}), encoding="utf-8")

    entries = scan_entries(pub)
    assert len(entries) == 1
    assert entries[0]["url"] == "issues/2026/12/24/evening/"
    assert entries[0]["edition"] == "evening"
    assert ".." not in entries[0]["url"]


# --- R-P2-05 -----------------------------------------------------------------

def test_cards_sanitize_multiline_and_secrets():
    card = format_failure_card(
        issue_date="2026-12-28\nFAKE",
        edition="evening",
        stage="fetch\nstage2",
        error="line1\nline2 token=secret999\r\nline3",
    )
    assert check_card_lines(card)
    assert len(card.split("\n")) == 8
    assert "secret999" not in card
    assert "[REDACTED]" in card


def test_success_card_sanitizes_policy_title_newlines_and_secrets(sample_data):
    d = copy.deepcopy(sample_data)
    d["news"]["policy"][0]["title"] = "利好标题\n第二行 token=abcSECRET"
    card = format_success_card(d)
    assert check_card_lines(card)
    assert "abcSECRET" not in card
    policy_lines = [ln for ln in card.split("\n") if ln.startswith("政策：")]
    assert len(policy_lines) == 1


# --- R-P2-08 / R-P2-33 -------------------------------------------------------

def test_pages_workflow_sha_pins_permissions_and_checkout():
    wf = yaml.safe_load((REPO_ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8"))
    assert "permissions" not in wf
    assert wf["jobs"]["deploy"]["permissions"] == {"contents": "read", "pages": "write", "id-token": "write"}
    steps = wf["jobs"]["deploy"]["steps"]
    uses = [s["uses"] for s in steps if "uses" in s]
    assert len(uses) == 4
    for u in uses:
        ref = u.split("@", 1)[1]
        assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref)
    checkout_step = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout_step["with"]["persist-credentials"] is False


def test_gitignore_ignores_data_scratch():
    proc = subprocess.run(["git", "check-ignore", "-v", "data/other.txt"], cwd=REPO_ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# --- R-P3-01 -----------------------------------------------------------------

def test_resolve_ref_malformed_never_raises():
    data = {"a": [{"b": [{"code": "SOX", "chg_pct": 1.5, "k": "v"}]}]}
    assert resolve_ref(data, "a...b[]") == (False, None)
    assert resolve_ref(data, "a[²]") == (False, None)
    assert resolve_ref(data, "a[]") == (False, None)
    assert resolve_ref(data, "a..b") == (False, None)
    assert resolve_ref(data, "a[0]b") == (False, None)
    assert resolve_ref(data, "a.[0]") == (False, None)
    assert resolve_ref(data, "a[99]") == (False, None)
    assert resolve_ref(data, "") == (False, None)

    assert resolve_ref(data, "a[0].b[0].chg_pct") == (True, 1.5)
    assert resolve_ref(data, "a[0].b[code=SOX].k") == (True, "v")
    assert resolve_ref({"us": {"indices": [{"code": "SOX", "chg_pct": 2.5}]}}, "us.indices[SOX].chg_pct") == (True, 2.5)


def test_resolve_ref_real_contract_refs(sample_data):
    ok, val = resolve_ref(sample_data, "overview.lead_index.value")
    assert ok and isinstance(val, (int, float))


# --- R-P3-02 -----------------------------------------------------------------

def _preflight_check(res: dict, name: str) -> dict:
    return next(c for c in res["checks"] if c["check"] == name)


def test_preflight_clock_and_api_key_checks(monkeypatch):
    monkeypatch.delenv("SENSENOVA_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setattr(preflight_mod, "_read_dotenv", lambda _p: {})

    res = preflight_mod.run_preflight(offline=True)
    assert _preflight_check(res, "clock_iso")["ok"] is True
    sn = _preflight_check(res, "sensenova_api_key")
    assert sn["ok"] is False and sn["fatal"] is False
    assert res["ok"] is True  # missing key is WARN, offline preflight still ok

    monkeypatch.setenv("SENSENOVA_API_KEY", "  sk-sensenova-testkey  ")
    res2 = preflight_mod.run_preflight(offline=True)
    sn2 = _preflight_check(res2, "sensenova_api_key")
    assert sn2["ok"] is True and sn2["fatal"] is False
    assert "sk-sensenova-testkey" not in sn2["detail"]

    monkeypatch.setenv("LLM_API_KEY", "legacy-secret-value-123")
    res3 = preflight_mod.run_preflight(offline=True)
    leg = _preflight_check(res3, "legacy_llm_credentials")
    assert leg["ok"] is False and leg["fatal"] is False
    assert "legacy-secret-value-123" not in leg["detail"]
    assert res3["ok"] is True

    # Prove clock_iso is NOT tautological: non-UTC+8 offset fails fatally.
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setattr(preflight_mod, "ZoneInfo", lambda _key: timezone(timedelta(hours=9), name="Wrong/TZ"))
    res4 = preflight_mod.run_preflight(offline=True)
    assert _preflight_check(res4, "clock_iso")["ok"] is False
    assert res4["ok"] is False


# --- Round 3 Slice A regressions --------------------------------------------


def test_r3_logger_multiline_negotiate_escaped_kv_wss_and_max_len():
    sec = "SUPER_SECRET_XYZ_987"
    cases = [
        f"Authorization: Bearer\n{sec}\n  CONT_{sec}",
        f"Authorization: Bearer\n{sec}\nUser-Agent: keepme",
        f"Authorization: Negotiate\n{sec}",
        f"Authorization: NTLM\n{sec}",
        f"Authorization: Negotiate {sec}",
        f"Authorization: NTLM {sec}",
        f'{{"body": "{{\\"Authorization\\": \\"Basic {sec}\\", \\"ok\\": true}}"}}',
        f'{{"body": "{{\\"Cookie\\": \\"sid={sec}\\", \\"ok\\": true}}"}}',
        f'{{"body": "{{\\"api_key\\": \\"{sec}\\"}}"}}',
        f'{{\\"token\\": \\"{sec}\\", \\"password\\": \\"{sec}\\"}}',
        f'{{\\"api_key\\": \\"Basic {sec}',
        f"wss://user:pass@host/live?foo=BAR_{sec}",
        f"ws://user:pass@host/path?foo={sec}",
    ]
    for s in cases:
        out1 = redact_text(s, max_len=None)
        out2 = redact_text(out1, max_len=None)
        assert sec not in out1, (s, out1)
        assert out1 == out2, (s, out1, out2)
    assert redact_text(f"Authorization: Bearer\n{sec}\n  CONT_{sec}", max_len=None) == "Authorization: [REDACTED]"
    assert redact_text(f"Authorization: Bearer\n{sec}\nUser-Agent: keepme", max_len=None) == (
        "Authorization: [REDACTED]\nUser-Agent: keepme"
    )
    wss_out = redact_text(f"wss://user:pass@host/live?foo=BAR_{sec}", max_len=None)
    assert wss_out == "wss://[REDACTED]@host/live?[REDACTED]"
    assert redact_text("abcdefghij", max_len=0) == ""
    assert redact_text("abcdefghij", max_len=-5) == ""
    assert len(redact_text("abcdefghij", max_len=1)) <= 1
    assert len(redact_text("abcdefghij", max_len=2)) <= 2
    assert len(redact_text("abcdefghij", max_len=3)) <= 3
    assert redact_text("abcdefghij", max_len=10) == "abcdefghij"


def _init_repo_with_files(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path)
    pub = repo / "public"
    pub.mkdir()
    (pub / "delme.html").write_text("del\n", encoding="utf-8")
    (pub / "other.html").write_text("other\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add public files")
    return repo


def test_r3_publish_pre_staged_deletion_preserved_and_restored(tmp_path, monkeypatch):
    # Commit failure path: pre-staged deletion stays staged as D.
    repo = _init_repo_with_files(tmp_path)
    _git(repo, "rm", "--cached", "public/delme.html")
    real_run = subprocess.run

    def fail_commit(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"token=SECRET_TOK_XYZ boom")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(publish_mod.subprocess, "run", fail_commit)
    code, msg = run_publish(repo_root=repo, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert code != 0 and "SECRET_TOK_XYZ" not in msg
    staged_status = _git(repo, "diff", "--cached", "--name-status")
    assert "D\tpublic/delme.html" in staged_status

    # Clean path: pre-staged deletion survives git add -A and gets committed.
    monkeypatch.setattr(publish_mod.subprocess, "run", real_run)
    (repo / "public" / "new.html").write_text("new\n", encoding="utf-8")
    code2, msg2 = run_publish(repo_root=repo, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert code2 == 0, msg2
    committed = _git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "HEAD")
    assert "D\tpublic/delme.html" in committed


def test_r3_publish_staged_only_snapshot_and_rollback_timeout(tmp_path, monkeypatch):
    repo = _init_repo_with_files(tmp_path)
    (repo / "a.txt").write_text("a1\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "track a")
    (repo / "a.txt").write_text("a2\n", encoding="utf-8")  # unstaged only
    (repo / "public" / "other.html").write_text("other2\n", encoding="utf-8")
    _git(repo, "add", "public/other.html")  # only staged path
    snap = publish_mod._pre_staged_index_entries(repo)
    assert list(snap.keys()) == ["public/other.html"]

    (repo / "public" / "brand_new.html").write_text("x\n", encoding="utf-8")
    real_run = subprocess.run

    def timeout_restore(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"commit fail")
        if isinstance(cmd, list) and cmd[:2] in (["git", "update-index"], ["git", "reset"]):
            raise subprocess.TimeoutExpired(cmd, 30)
        if isinstance(cmd, list) and cmd[:2] == ["git", "rm"]:
            raise OSError("simulated os error")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(publish_mod.subprocess, "run", timeout_restore)
    code, msg = run_publish(repo_root=repo, issue_date="2026-12-28", edition="evening", env={"FIN_DAILY_PUBLISH": "1"})
    assert code != 0 and isinstance(msg, str)


def test_r3_notify_fmt_and_non_dict_items(sample_data):
    import math
    from tools.notify import _fmt_pct, _fmt_yi_or_trillion

    for bad in (None, True, False, float("nan"), float("inf"), float("-inf"), "bad", "1.2", [], {}):
        assert _fmt_pct(bad) == "—"
        assert _fmt_yi_or_trillion(bad) == "—"
    assert _fmt_pct(1.25) == "+1.25%"
    assert _fmt_yi_or_trillion(12000) == "1.20 万亿"

    d = copy.deepcopy(sample_data)
    d["mainlines"] = [None, "bad", 42, {"name": "AI", "chg_pct": float("nan")}]
    d["a_share"]["indices"] = [None, "bad"] + list(d["a_share"]["indices"])
    d["overview"]["turnover_total_yi"] = float("nan")
    d["overview"]["turnover_chg_pct"] = float("inf")
    card = format_success_card(d)
    assert "nan" not in card.split("阅读：")[0].lower()
    assert "+nan%" not in card and "nan 亿" not in card


def test_r3_b10_extra_vectors_and_is_http_url_alignment(tmp_path):
    from tools.lib.validate_core import _is_http_url

    (tmp_path / ".nojekyll").write_text("", encoding="utf-8")
    rep_script = '<script type="application/json" id="report">{"blocks":[]}</script>'
    vectors = [
        '<style>body{background:url("https://evil.com/bg 1.png")}</style>',
        '<style>.a{background:url( https://evil.com/a.png )}</style>',
        "<style>@import 'https://evil.com/x.css';</style>",
        '<a href="data:text/html,<script>alert(1)</script>">x</a>',
        '<meta http-equiv="refresh" content="0;url=https://evil.com">',
        '<svg><image href="https://evil.com/x.png"/></svg>',
        '<form action="https://evil.com/submit"><input></form>',
        '<link rel="preload" as="image" imagesrcset="https://evil.com/a.png 1x, //evil.com/b.png 2x">',
    ]
    for v in vectors:
        (tmp_path / "index.html").write_text(f"<html><body>{v}{rep_script}</body></html>", encoding="utf-8")
        assert any("B10" in e for e in validate_site(tmp_path)), v
    for ok in (
        '<div data-href="https://example.com" data-src="https://example.com"></div>',
        '<img src="data:image/png;base64,AAAA">',
        '<a href="https://example.com">ok</a>',
    ):
        (tmp_path / "index.html").write_text(f"<html><body>{ok}{rep_script}</body></html>", encoding="utf-8")
        assert validate_site(tmp_path) == []
    assert validate_site(REPO_ROOT / "public") == []

    for u in (
        "http://user:pass@ok.com/", "https://ok.com foo", "https://ok.com\u2028x",
        "https://ok.com\xa0x", "https://ok.com\x85x", "http://:80/", "https://[bad",
        "http://ok.com:abc/", "http://ok.com:99999/",
    ):
        assert _is_http_url(u) is False, u
    for u in ("HTTP://OK.COM/x", "HTTPS://ok.com/x", "https://ok.com/a?b=1"):
        assert _is_http_url(u) is True, u


def test_r3_archive_unhashable_tags_totals_and_invalid_dates(tmp_path):
    import tools.build_archive_index as bai

    for bad_total in (-5, 2.9, "1_000", "-5", True, float("nan"), float("inf")):
        assert bai._parse_news_total({"total": bad_total, "items": []}) is None
    assert bai._parse_news_total({"total": 5.0, "items": []}) == 5
    assert bai._parse_news_total({"total": "12", "items": []}) == 12

    pub = tmp_path / "public"
    rows = [
        ("2026/12/24", ["a", ["b"], {"k": 1}, None, 1, True], 3, "2026-12-24"),
        ("2026/12/23", [1, "a", "AI"], "5", "2026-12-23"),
        ("2026/12/22", ["x"], 3, "2026-99-99"),
        ("2026/12/21", ["x"], 3, "2026-02-30"),
        ("2026/12/20", ["x"], -5, "2026-12-20"),
    ]
    for drel, tags, total, idate in rows:
        p = pub / "issues" / drel / "evening" / "report.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({
                "meta": {"issue_date": idate},
                "blocks": [
                    {"type": "mainlines", "items": [{"tags": tags}]},
                    {"type": "news_group", "total": total, "items": []},
                ],
            }),
            encoding="utf-8",
        )
    payload = bai.build_archive_index(pub)
    assert {e["date"] for e in payload["entries"]} == {"2026-12-24", "2026-12-23"}
    assert all(isinstance(s, str) for s in payload["sectors"])
