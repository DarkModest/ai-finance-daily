"""Safe publisher: preview-only unless FIN_DAILY_PUBLISH=1; whitelist staging & commit message gate."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.constants import EDITION_LABELS, EXIT_ENV_FAIL, EXIT_OK

WHITELIST_PREFIXES = ("content/issues", "public")  # data/fetched is gitignored and inlined into public/report.json
COMMIT_MSG_RE = re.compile(
    r"(?:daily\((\d{4}-\d{2}-\d{2})\): (morning|evening|single) \S+|"
    r"fix\(daily\): (\d{4}-\d{2}-\d{2}) (morning|evening|single) .+)"
)


def is_publish_enabled(env: dict[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    return source.get("FIN_DAILY_PUBLISH") == "1"


def format_commit_message(issue_date: str, edition: str, *, fix_reason: str | None = None) -> str:
    if fix_reason:
        msg = f"fix(daily): {issue_date} {edition} {fix_reason.strip()}"
    elif edition in EDITION_LABELS or edition == "single":
        label = "休市合刊" if edition == "single" else EDITION_LABELS[edition]
        msg = f"daily({issue_date}): {edition} {label}"
    else:
        raise ValueError(f"invalid edition: {edition!r}")
    m = COMMIT_MSG_RE.fullmatch(msg)
    if not m or "\n" in msg or "\r" in msg or any(ord(c) < 32 for c in msg):
        raise ValueError(f"invalid commit message: {msg}")
    date_str = m.group(1) or m.group(3)
    try:
        parsed = date.fromisoformat(date_str)
    except ValueError as exc:
        raise ValueError(f"invalid commit date: {date_str}") from exc
    if parsed.isoformat() != date_str:
        raise ValueError(f"invalid commit date: {date_str}")
    return msg


def check_staged_paths(paths: list[str]) -> list[str]:
    """Return any staged paths outside the allowed whitelist."""
    bad: list[str] = []
    for raw in paths:
        norm = raw.replace("\\", "/").lstrip("./")
        if not norm:
            continue
        if not any(norm == p or norm.startswith(p + "/") for p in WHITELIST_PREFIXES):
            bad.append(norm)
    return bad


def _staged_paths(repo_root: Path) -> list[str]:
    """List staged paths as UTF-8 without quoting (immune to core.quotepath / cp936)."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--cached", "--name-only", "-z"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=False,
    )
    raw = proc.stdout or b""
    text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="strict")
    return [p for p in text.split("\0") if p]


def _unstage_added(repo_root: Path, added_paths: list[str]) -> None:
    """Reset only index entries we added back to HEAD, leaving pre-staged paths untouched."""
    if not added_paths:
        return
    try:
        proc = subprocess.run(
            ["git", "reset", "-q", "HEAD", "--", *added_paths],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=False,
        )
        if proc.returncode != 0:
            subprocess.run(
                ["git", "rm", "--cached", "-r", "-q", "--", *added_paths],
                cwd=repo_root,
                check=False,
                capture_output=True,
                text=False,
            )
    except Exception:
        pass


def run_publish(
    *,
    repo_root: Path,
    issue_date: str,
    edition: str,
    dry_push: bool = False,
    fix_reason: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    msg = format_commit_message(issue_date, edition, fix_reason=fix_reason)
    if not is_publish_enabled(env):
        return EXIT_OK, f"[PREVIEW-ONLY] FIN_DAILY_PUBLISH!=1; refusing git add/commit/push. Planned commit: {msg}"

    if dry_push:
        return EXIT_OK, f"[DRY-PUSH] Would stage {list(WHITELIST_PREFIXES)} and commit: {msg}"

    try:
        pre_staged = _staged_paths(repo_root)
    except Exception as exc:
        return EXIT_ENV_FAIL, f"REFUSED: cannot inspect index before staging: {type(exc).__name__}"
    pre_bad = check_staged_paths(pre_staged)
    if pre_bad:
        return EXIT_ENV_FAIL, f"REFUSED: non-whitelist paths already staged: {pre_bad}"
    pre_set = set(pre_staged)

    existing_targets = [p for p in WHITELIST_PREFIXES if (repo_root / p).exists()]
    added_by_us: list[str] = []
    try:
        if existing_targets:
            subprocess.run(
                ["git", "add", "-A", "--", *existing_targets],
                cwd=repo_root,
                check=True,
                capture_output=True,
                text=False,
            )
        post_staged = _staged_paths(repo_root)
        added_by_us = [p for p in post_staged if p not in pre_set]
        bad = check_staged_paths(post_staged)
        if bad:
            _unstage_added(repo_root, added_by_us)
            return EXIT_ENV_FAIL, f"REFUSED: non-whitelist paths staged: {bad}"
        if not post_staged:
            return EXIT_OK, "[NO-OP] nothing staged"
        subprocess.run(["git", "commit", "-m", msg], cwd=repo_root, check=True, capture_output=True, text=False)
    except Exception as exc:
        _unstage_added(repo_root, added_by_us)
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr)
            detail = stderr.strip()[:200]
        return EXIT_ENV_FAIL, f"publish failed cleanly ({type(exc).__name__}): {detail or str(exc)[:200]}"
    return EXIT_OK, f"[COMMITTED] {msg} ({len(post_staged)} files; push handled by daily runner)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe preview/publish wrapper for AI Finance Daily")
    parser.add_argument("--date", dest="issue_date", required=True)
    parser.add_argument("--slot", choices=["morning", "evening", "single"], required=True)
    parser.add_argument("--dry-push", action="store_true")
    parser.add_argument("--fix-reason", default=None)
    args = parser.parse_args(argv)

    code, msg = run_publish(
        repo_root=ROOT,
        issue_date=args.issue_date,
        edition=args.slot,
        dry_push=args.dry_push,
        fix_reason=args.fix_reason,
    )
    print(msg)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
