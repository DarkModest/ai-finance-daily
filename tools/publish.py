"""Safe publisher: preview-only unless FIN_DAILY_PUBLISH=1; whitelist staging & commit message gate."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.constants import EDITION_LABELS, EXIT_ENV_FAIL, EXIT_OK

WHITELIST_PREFIXES = ("content/issues", "public")  # data/fetched is gitignored and inlined into public/report.json
COMMIT_MSG_RE = re.compile(
    r"^(daily\(\d{4}-\d{2}-\d{2}\): (morning|evening|single) \S+|"
    r"fix\(daily\): \d{4}-\d{2}-\d{2} (morning|evening|single) .+)"
)


def is_publish_enabled(env: dict[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    return source.get("FIN_DAILY_PUBLISH") == "1"


def format_commit_message(issue_date: str, edition: str, *, fix_reason: str | None = None) -> str:
    if fix_reason:
        msg = f"fix(daily): {issue_date} {edition} {fix_reason.strip()}"
    else:
        label = "休市合刊" if edition == "single" else EDITION_LABELS[edition]
        msg = f"daily({issue_date}): {edition} {label}"
    if not COMMIT_MSG_RE.match(msg):
        raise ValueError(f"invalid commit message: {msg}")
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

    subprocess.run(["git", "add", "-A", "--", *WHITELIST_PREFIXES], cwd=repo_root, check=True)
    diff = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    staged = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    bad = check_staged_paths(staged)
    if bad:
        return EXIT_ENV_FAIL, f"REFUSED: non-whitelist paths staged: {bad}"
    if not staged:
        return EXIT_OK, "[NO-OP] nothing staged"
    subprocess.run(["git", "commit", "-m", msg], cwd=repo_root, check=True)
    return EXIT_OK, f"[COMMITTED] {msg} ({len(staged)} files; push omitted until M3)"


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
