"""One-command daily runner for Orca Automations.

Gate on the trading calendar, run fetch -> render -> validate -> publish, push the
publish commit, and print a notification card as the final stdout block.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.calendar_gate import load_calendar
from tools.lib.constants import EXIT_ENV_FAIL, EXIT_HARD_FAIL, EXIT_OK, EXIT_PARTIAL, TZ_SHANGHAI
from tools.lib.logger import redact_text
from tools.notify import format_failure_card, format_success_card

BASE_URL = "https://darkmodest.github.io/ai-finance-daily/"
SLOTS = ("morning", "evening", "single")


def _today_shanghai() -> str:
    return datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d")


def data_path_for(issue_date: str, slot: str, repo_root: Path = ROOT) -> Path:
    y, m, _ = issue_date.split("-")
    return Path(repo_root) / "data" / "fetched" / y / m / f"{issue_date}-{slot}.json"


def _run(
    cmd: list[str],
    *,
    repo_root: Path,
    runner: Callable[..., Any],
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    # Always decode child output as UTF-8: the Windows default is GBK and the
    # Python tools emit UTF-8, which otherwise raises UnicodeDecodeError.
    child_env = os.environ.copy() if env is None else dict(env)
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    proc = runner(
        cmd,
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=child_env,
    )
    code = int(getattr(proc, "returncode", 1))
    out = (getattr(proc, "stdout", "") or "") + (getattr(proc, "stderr", "") or "")
    return code, out.strip()


def _snippet(out: str, limit: int = 300) -> str:
    """Redact full output before slicing the tail so secrets never leak by truncation."""
    return redact_text(out, max_len=None)[-limit:]


def _fail(
    issue_date: str,
    slot: str,
    stage: str,
    error: str,
    status_line: str | None = None,
) -> tuple[int, str]:
    card = format_failure_card(
        issue_date=issue_date,
        edition=slot,
        stage=stage,
        error=error,
        status_line=status_line,
    )
    return EXIT_HARD_FAIL, card


def run_daily(
    *,
    issue_date: str,
    slot: str,
    repo_root: Path = ROOT,
    runner: Callable[..., Any] = subprocess.run,
    calendar: Any = None,
    enable_publish: bool = True,
    push: bool = True,
    allow_late: bool = False,
    base_url: str = BASE_URL,
) -> tuple[int, str]:
    """Run one daily edition. Returns (exit_code, final_card_or_skip_message)."""
    try:
        day = date.fromisoformat(issue_date)
    except ValueError:
        return EXIT_ENV_FAIL, f"ERROR invalid --date: {issue_date}"
    if slot not in SLOTS:
        return EXIT_ENV_FAIL, f"ERROR invalid --slot: {slot}"

    cal = calendar if calendar is not None else load_calendar()
    is_trading = cal.is_trading_day(day)
    if not is_trading and slot in ("morning", "evening"):
        return EXIT_OK, "休市，跳过"

    py = sys.executable
    tools = Path(repo_root) / "tools"
    fetch_cmd = [py, str(tools / "fetch.py"), "--slot", slot, "--date", issue_date]
    if not is_trading and slot == "single":
        # single must still produce a 休市合刊 on any closed day; fetch's own
        # single gate only fires on the final closed day, so bypass it here.
        fetch_cmd.append("--skip-gate")
    if allow_late:
        fetch_cmd.append("--allow-late")
    data_path = data_path_for(issue_date, slot, repo_root)

    code, out = _run(fetch_cmd, repo_root=repo_root, runner=runner)
    print(f"[daily] stage=fetch exit={code}", file=sys.stderr)
    if code not in (EXIT_OK, EXIT_PARTIAL):
        return _fail(issue_date, slot, "fetch", f"exit={code} {_snippet(out)}")
    if code == EXIT_PARTIAL:
        print(f"[daily] stage=fetch warning=partial {_snippet(out)}", file=sys.stderr)

    render_cmd = [py, str(tools / "render.py"), "--data", str(data_path)]
    code, out = _run(render_cmd, repo_root=repo_root, runner=runner)
    print(f"[daily] stage=render exit={code}", file=sys.stderr)
    if code != EXIT_OK:
        return _fail(issue_date, slot, "render", f"exit={code} {_snippet(out)}")

    validate_cmd = [py, str(tools / "validate.py"), "--site", "public"]
    code, out = _run(validate_cmd, repo_root=repo_root, runner=runner)
    print(f"[daily] stage=validate exit={code}", file=sys.stderr)
    if code != EXIT_OK:
        return _fail(issue_date, slot, "validate", f"exit={code} {_snippet(out)}")

    published = False
    pushed = False
    publish_cmd = [py, str(tools / "publish.py"), "--date", issue_date, "--slot", slot]
    publish_env = os.environ.copy()
    publish_env["FIN_DAILY_PUBLISH"] = "1" if enable_publish else "0"
    code, out = _run(publish_cmd, repo_root=repo_root, runner=runner, env=publish_env)
    print(f"[daily] stage=publish exit={code}", file=sys.stderr)
    if code != EXIT_OK:
        return _fail(issue_date, slot, "publish", f"exit={code} {_snippet(out)}")
    published = enable_publish

    if enable_publish and push:
        code, out = _run(["git", "push", "origin", "HEAD:main"], repo_root=repo_root, runner=runner)
        if code != EXIT_OK:
            setup_code, setup_out = _run(["gh", "auth", "setup-git"], repo_root=repo_root, runner=runner)
            print(f"[daily] gh auth setup-git exit={setup_code}", file=sys.stderr)
            code, out = _run(["git", "push", "origin", "HEAD:main"], repo_root=repo_root, runner=runner)
        print(f"[daily] stage=push exit={code}", file=sys.stderr)
        if code != EXIT_OK:
            return _fail(issue_date, slot, "push", f"exit={code} {_snippet(out)}")
        pushed = True

    try:
        data = json.loads(data_path.read_text(encoding="utf-8"))
        card = format_success_card(data, base_url=base_url)
    except Exception as exc:  # card formatting must never turn a good publish into a silent success
        status_line = None
        if pushed:
            status_line = "状态：已推送成功，仅通知发送失败"
        elif published:
            status_line = "状态：发布阶段已完成（未推送），仅通知发送失败"
        else:
            status_line = "状态：预览阶段已完成（已跳过发布），通知发送失败"
        return _fail(issue_date, slot, "notify", f"{type(exc).__name__}: {exc}", status_line=status_line)
    return EXIT_OK, card


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Run one AI Finance Daily edition end to end")
    parser.add_argument("--slot", choices=SLOTS, default="evening")
    parser.add_argument("--date", dest="issue_date", default=_today_shanghai())
    parser.add_argument("--allow-late", action="store_true", help="Permit an off-schedule manual/e2e fetch")
    args = parser.parse_args(argv)
    code, card = run_daily(issue_date=args.issue_date, slot=args.slot, allow_late=args.allow_late)
    print(card)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
