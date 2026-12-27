from __future__ import annotations

import copy
import json

import sys

from tools.daily import _run, data_path_for, run_daily
from tools.lib.constants import EXIT_HARD_FAIL, EXIT_PARTIAL


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    def __init__(self, fail_when: str | None = None, fail_code: int = 1):
        self.calls: list[tuple[list[str], dict]] = []
        self.fail_when = fail_when
        self.fail_code = fail_code

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if self.fail_when and any(self.fail_when in str(part) for part in cmd):
            return _Proc(self.fail_code, "", f"simulated {self.fail_when} failure")
        return _Proc(0, "ok", "")

    def joined(self) -> str:
        return "\n".join(" ".join(c[0]) for c in self.calls)


class FixedCalendar:
    def __init__(self, trading: bool):
        self.trading = trading

    def is_trading_day(self, _day) -> bool:
        return self.trading


def _write_data(tmp_path, sample_data, issue_date="2026-12-24", slot="evening"):
    data = copy.deepcopy(sample_data)
    data["meta"]["issue_date"] = issue_date
    data["meta"]["edition"] = slot
    path = data_path_for(issue_date, slot, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_non_trading_day_skips_without_commands(tmp_path):
    runner = FakeRunner()
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(False),
    )
    assert code == 0
    assert card == "休市，跳过"
    assert runner.calls == []


def test_publish_disabled_is_preview_and_does_not_push(tmp_path, sample_data):
    _write_data(tmp_path, sample_data)
    runner = FakeRunner()
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(True), enable_publish=False,
    )
    assert code == 0
    assert "AI 财经日报" in card
    assert "git push" not in runner.joined()
    publish_calls = [call for call in runner.calls if "publish.py" in " ".join(call[0])]
    assert publish_calls and publish_calls[0][1]["env"].get("FIN_DAILY_PUBLISH") != "1"


def test_success_chain_runs_all_stages_and_pushes(tmp_path, sample_data):
    _write_data(tmp_path, sample_data)
    runner = FakeRunner()
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(True),
    )
    assert code == 0
    assert "阅读：https://darkmodest.github.io/ai-finance-daily/issues/2026/12/24/evening/" in card
    joined = runner.joined()
    for needle in ("fetch.py", "render.py", "validate.py", "publish.py"):
        assert needle in joined
    publish_call = next(c for c in runner.calls if "publish.py" in " ".join(c[0]))
    assert publish_call[1]["env"]["FIN_DAILY_PUBLISH"] == "1"
    assert runner.calls[-1][0] == ["git", "push", "origin", "HEAD:main"]


def test_failure_stops_before_commit_and_push(tmp_path, sample_data):
    _write_data(tmp_path, sample_data)
    runner = FakeRunner(fail_when="fetch.py")
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(True),
    )
    assert code != 0
    assert "发布失败" in card
    joined = runner.joined()
    assert "render.py" not in joined
    assert "publish.py" not in joined
    assert "git push" not in joined


def test_non_trading_single_still_generates_and_skips_fetch_gate(tmp_path, sample_data):
    _write_data(tmp_path, sample_data, issue_date="2026-12-26", slot="single")
    runner = FakeRunner()
    code, card = run_daily(
        issue_date="2026-12-26", slot="single", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(False),
    )
    assert code == 0
    fetch_call = next(c for c in runner.calls if "fetch.py" in " ".join(c[0]))
    assert "--skip-gate" in fetch_call[0]
    assert "publish.py" in runner.joined()


def test_fetch_partial_continues_to_publish_and_push(tmp_path, sample_data, capsys):
    path = _write_data(tmp_path, sample_data)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["meta"]["data_status"] = "partial"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    runner = FakeRunner(fail_when="fetch.py", fail_code=EXIT_PARTIAL)
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(True),
    )
    assert code == 0
    assert "数据提示" in card
    joined = runner.joined()
    for needle in ("fetch.py", "render.py", "validate.py", "publish.py"):
        assert needle in joined
    assert runner.calls[-1][0] == ["git", "push", "origin", "HEAD:main"]
    assert "warning=partial" in capsys.readouterr().err


def test_fetch_hard_fail_stops_before_render_and_push(tmp_path, sample_data):
    _write_data(tmp_path, sample_data)
    runner = FakeRunner(fail_when="fetch.py", fail_code=EXIT_HARD_FAIL)
    code, card = run_daily(
        issue_date="2026-12-24", slot="evening", repo_root=tmp_path,
        runner=runner, calendar=FixedCalendar(True),
    )
    assert code == EXIT_HARD_FAIL
    assert "发布失败" in card
    joined = runner.joined()
    assert "render.py" not in joined
    assert "publish.py" not in joined
    assert "git push" not in joined


def test_run_captures_utf8_child_output_without_decode_error(tmp_path):
    code, out = _run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write('中文输出\\n'.encode('utf-8'))"],
        repo_root=tmp_path,
        runner=__import__("subprocess").run,
    )
    assert code == 0
    assert "中文输出" in out
