from __future__ import annotations

import pytest

from tools.notify import check_card_lines, format_failure_card, format_success_card, make_idempotency_key
from tools.publish import check_staged_paths, format_commit_message, run_publish


def test_publish_refuses_without_env_flag(tmp_path):
    code, msg = run_publish(repo_root=tmp_path, issue_date="2025-06-13", edition="evening", env={})
    assert code == 0
    assert "PREVIEW-ONLY" in msg


def test_publish_whitelist_and_commit_message():
    assert check_staged_paths(["content/issues/2025/06/a.json", "public/index.html"]) == []
    assert check_staged_paths(["data/fetched/2025/06/b.json"]) == ["data/fetched/2025/06/b.json"]
    assert check_staged_paths(["config.yaml", "tools/fetch.py"]) == ["config.yaml", "tools/fetch.py"]
    assert format_commit_message("2025-06-13", "evening") == "daily(2025-06-13): evening 晚刊"
    assert format_commit_message("2025-06-08", "single") == "daily(2025-06-08): single 休市合刊"
    with pytest.raises(ValueError):
        format_commit_message("bad-date", "evening")


def test_notify_card_formats_and_redaction(sample_data):
    ok_card = format_success_card(sample_data)
    assert len(ok_card.splitlines()) == 6
    assert "科创综指 1450.00 +0.21%" in ok_card
    assert "深成" not in ok_card
    assert check_card_lines(ok_card)

    deg_card = format_success_card(sample_data, degraded_hint="yfinance 429 降级")
    assert len(deg_card.splitlines()) == 7
    assert "数据提示" in deg_card
    assert check_card_lines(deg_card)

    fail_card = format_failure_card(
        issue_date="2025-06-13",
        edition="evening",
        stage="fetch",
        error="HTTP 502 token=secret999",
    )
    assert len(fail_card.splitlines()) == 8
    assert "secret999" not in fail_card
    assert "[REDACTED]" in fail_card
    assert check_card_lines(fail_card)

    key = make_idempotency_key("2025-06-13", "evening", "success", "abcdef1234567890")
    assert key == "fin-daily:2025-06-13:evening:success:abcdef123456"
