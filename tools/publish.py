"""Safe publisher: preview-only unless FIN_DAILY_PUBLISH=1; whitelist staging & commit message gate."""
from __future__ import annotations

import argparse
import logging
import os
import posixpath
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.constants import EDITION_LABELS, EXIT_ENV_FAIL, EXIT_OK
from tools.lib.logger import redact_text

_GIT_TIMEOUT = 30
_LOG = logging.getLogger(__name__)
WHITELIST_PREFIXES = ("content/issues", "public")  # data/fetched is gitignored and inlined into public/report.json
COMMIT_MSG_RE = re.compile(
    r"(?:daily\((\d{4}-\d{2}-\d{2})\): (morning|evening|single) \S+|"
    r"fix\(daily\): (\d{4}-\d{2}-\d{2}) (morning|evening|single) .+)"
)


def is_publish_enabled(env: dict[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    return source.get("FIN_DAILY_PUBLISH") == "1"


def _has_disallowed_msg_chars(text: str) -> bool:
    return any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in ("\u2028", "\u2029") for c in text)


def format_commit_message(issue_date: str, edition: str, *, fix_reason: str | None = None) -> str:
    if fix_reason is not None and _has_disallowed_msg_chars(fix_reason):
        raise ValueError("fix_reason contains control or newline characters")
    if fix_reason and fix_reason.strip():
        msg = f"fix(daily): {issue_date} {edition} {fix_reason.strip()}"
    elif fix_reason is not None and fix_reason != "":
        raise ValueError("fix_reason must not be blank")
    elif edition in EDITION_LABELS or edition == "single":
        label = "休市合刊" if edition == "single" else EDITION_LABELS[edition]
        msg = f"daily({issue_date}): {edition} {label}"
    else:
        raise ValueError(f"invalid edition: {edition!r}")
    m = COMMIT_MSG_RE.fullmatch(msg)
    if not m or _has_disallowed_msg_chars(msg):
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
    """Return any staged paths outside the allowed whitelist (including '..' traversal)."""
    bad: list[str] = []
    for raw in paths:
        slashed = str(raw).replace("\\", "/")
        parts = slashed.split("/")
        norm = posixpath.normpath(slashed)
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm == ".":
            continue
        if (
            ".." in parts
            or norm == ".."
            or norm.startswith(("../", "/"))
            or not any(norm == p or norm.startswith(p + "/") for p in WHITELIST_PREFIXES)
        ):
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
        timeout=_GIT_TIMEOUT,
    )
    raw = proc.stdout or b""
    text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="strict")
    return [p for p in text.split("\0") if p]


def _pre_staged_index_entries(
    repo_root: Path, staged_paths: list[str] | None = None
) -> dict[str, tuple[str, str]]:
    """Snapshot stage-0 entries for STAGED paths only as {path: (mode, blob_sha)}."""
    if staged_paths is None:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--cached", "--name-only", "-z"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=False,
            timeout=_GIT_TIMEOUT,
        )
        staged_paths = [
            p for p in (proc.stdout or b"").decode("utf-8", errors="strict").split("\0") if p
        ]
    if not staged_paths:
        return {}
    proc = subprocess.run(
        ["git", "ls-files", "--stage", "-z", "--", *staged_paths],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=False,
        timeout=_GIT_TIMEOUT,
    )
    entries: dict[str, tuple[str, str]] = {}
    for rec in (proc.stdout or b"").decode("utf-8", errors="strict").split("\0"):
        if not rec:
            continue
        meta, path = rec.split("\t", 1)
        mode, sha, stage = meta.split()
        if stage != "0":
            raise RuntimeError(f"unmerged index entry for {path!r}")
        entries[path] = (mode, sha)
    return entries


def _unstaged_paths(repo_root: Path, paths: list[str]) -> list[str]:
    """Return pre-staged paths whose working-tree content differs from the index."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", "--", *paths],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=False,
        timeout=_GIT_TIMEOUT,
    )
    return [p for p in (proc.stdout or b"").decode("utf-8", errors="strict").split("\0") if p]


def _log_rollback_warning(action: str, exc: Exception | str) -> None:
    _LOG.warning(
        "publish rollback %s warning: %s",
        action,
        redact_text(str(exc), max_len=200),
    )


def _unstage_added(repo_root: Path, added_paths: list[str]) -> bool:
    """Reset index entries we added back to HEAD (or drop from index if untracked in HEAD)."""
    if not added_paths:
        return True
    try:
        proc = subprocess.run(
            ["git", "reset", "-q", "HEAD", "--", *added_paths],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=False,
            timeout=_GIT_TIMEOUT,
        )
        if proc.returncode == 0:
            return True
        fallback = subprocess.run(
            ["git", "rm", "--cached", "-r", "-f", "-q", "--", *added_paths],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=False,
            timeout=_GIT_TIMEOUT,
        )
        return fallback.returncode == 0
    except Exception as exc:
        _log_rollback_warning("unstage_added", exc)
        return False


def _restore_index_entries(repo_root: Path, entries: dict[str, tuple[str, str]]) -> bool:
    """Restore exact pre-staged (mode, sha) index entries without touching the worktree."""
    ok = True
    for path, (mode, sha) in entries.items():
        try:
            proc = subprocess.run(
                ["git", "update-index", "--cacheinfo", f"{mode},{sha},{path}"],
                cwd=repo_root,
                check=False,
                capture_output=True,
                text=False,
                timeout=_GIT_TIMEOUT,
            )
            if proc.returncode != 0:
                ok = False
        except Exception as exc:
            _log_rollback_warning("restore_entry", exc)
            ok = False
    return ok


def _apply_staged_deletions(repo_root: Path, paths: list[str]) -> bool:
    """Keep/restore pre-existing staged deletions in the index (worktree untouched)."""
    if not paths:
        return True
    try:
        proc = subprocess.run(
            ["git", "rm", "--cached", "-r", "-f", "-q", "--ignore-unmatch", "--", *paths],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=False,
            timeout=_GIT_TIMEOUT,
        )
        return proc.returncode == 0
    except Exception as exc:
        _log_rollback_warning("apply_deletions", exc)
        return False


def _rollback_index(
    repo_root: Path,
    pre_entries: dict[str, tuple[str, str]],
    added_by_us: list[str],
    pre_deleted: list[str],
) -> bool:
    ok_unstage = _unstage_added(repo_root, added_by_us)
    ok_restore = _restore_index_entries(repo_root, pre_entries)
    ok_del = _apply_staged_deletions(repo_root, pre_deleted)
    return ok_unstage and ok_restore and ok_del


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
        pre_entries = _pre_staged_index_entries(repo_root, pre_staged)
    except Exception as exc:
        detail = redact_text(str(exc), max_len=200)
        return EXIT_ENV_FAIL, f"REFUSED: cannot inspect index before staging: {type(exc).__name__}: {detail}"
    pre_bad = check_staged_paths(pre_staged)
    if pre_bad:
        return EXIT_ENV_FAIL, f"REFUSED: non-whitelist paths already staged: {pre_bad}"
    pre_set = set(pre_staged)
    pre_deleted = [p for p in pre_staged if p not in pre_entries]
    if pre_staged:
        try:
            dirty_pre = _unstaged_paths(repo_root, pre_staged)
        except Exception as exc:
            detail = redact_text(str(exc), max_len=200)
            return EXIT_ENV_FAIL, f"REFUSED: cannot check pre-staged worktree state: {type(exc).__name__}: {detail}"
        if dirty_pre:
            return EXIT_ENV_FAIL, f"REFUSED: pre-staged paths have unstaged working-tree changes: {dirty_pre}"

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
                timeout=_GIT_TIMEOUT,
            )
        if pre_deleted and not _apply_staged_deletions(repo_root, pre_deleted):
            raise RuntimeError("failed to preserve pre-staged deletions after git add")
        post_staged = _staged_paths(repo_root)
        added_by_us = [p for p in post_staged if p not in pre_set]
        bad = check_staged_paths(post_staged)
        if bad:
            rolled_back = _rollback_index(repo_root, pre_entries, added_by_us, pre_deleted)
            suffix = "" if rolled_back else " (index rollback incomplete)"
            return EXIT_ENV_FAIL, f"REFUSED: non-whitelist paths staged: {bad}{suffix}"
        if not post_staged:
            return EXIT_OK, "[NO-OP] nothing staged"
        subprocess.run(
            ["git", "commit", "-m", msg],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=False,
            timeout=_GIT_TIMEOUT,
        )
    except Exception as exc:
        rolled_back = _rollback_index(repo_root, pre_entries, added_by_us, pre_deleted)
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr)
            detail = redact_text(stderr.strip(), max_len=200)
        summary = detail or redact_text(str(exc), max_len=200)
        suffix = "" if rolled_back else " (index rollback incomplete)"
        return EXIT_ENV_FAIL, f"publish failed cleanly ({type(exc).__name__}): {summary}{suffix}"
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
