"""Disk-scanned archive/search index builder and 365-day rolling retention pruner."""
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.config import load_config
from tools.lib.constants import EDITION_LABELS, EXIT_OK, TZ_SHANGHAI
from tools.lib.io_utils import atomic_write_json

_DATE_DIR_RE = re.compile(r"^\d{4}/\d{2}/\d{2}$")
_SLOT_NAME_RE = re.compile(r"^(morning|evening|single)$")
_ISSUE_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.(morning|evening|single)$")
_EDITION_ORDER = {"evening": 0, "single": 1, "morning": 2}


def _parse_news_total(block: dict[str, Any]) -> int | None:
    items = block.get("items")
    default = len(items) if isinstance(items, list) else 0
    raw = block.get("total", default)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, float):
        return int(raw) if (math.isfinite(raw) and raw.is_integer() and raw >= 0) else None
    if isinstance(raw, str):
        s = raw.strip()
        return int(s) if re.fullmatch(r"[0-9]+", s) else None
    return None


def _is_valid_iso_date(val: str) -> bool:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        return False
    try:
        return date.fromisoformat(val).isoformat() == val
    except ValueError:
        return False


def _collect_sectors(blocks: list[dict[str, Any]], watchlist_sectors: list[str]) -> list[str]:
    found: list[str] = []
    for b in blocks:
        if b.get("type") not in ("mainlines", "news_group"):
            continue
        items = b.get("items")
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            tags = it.get("tags")
            if not isinstance(tags, list):
                continue
            for t in tags:
                if isinstance(t, str) and t.strip() and t.strip() not in found:
                    found.append(t.strip())
    if not found:
        found.extend(watchlist_sectors[:3])
    return found[:6]


def scan_entries(public_dir: str | Path, watchlist_sectors: list[str] | None = None) -> list[dict[str, Any]]:
    pub = Path(public_dir)
    issues_root = pub / "issues"
    if not issues_root.is_dir():
        return []
    issues_root_resolved = issues_root.resolve()
    wl = watchlist_sectors or []
    entries: list[dict[str, Any]] = []
    for rep_path in sorted(issues_root.glob("*/*/*/*/report.json")):
        if rep_path.is_symlink():
            continue
        edition_dir = rep_path.parent
        if edition_dir.name not in _EDITION_ORDER or not _SLOT_NAME_RE.match(edition_dir.name):
            continue
        try:
            rel_parts = edition_dir.relative_to(issues_root)
        except ValueError:
            continue
        if not rep_path.resolve().is_relative_to(issues_root_resolved):
            continue
        if not edition_dir.resolve().is_relative_to(issues_root_resolved):
            continue
        date_rel = rel_parts.parent.as_posix()
        if not _DATE_DIR_RE.match(date_rel):
            continue
        dir_date = date_rel.replace("/", "-")
        if not _is_valid_iso_date(dir_date):
            continue
        try:
            report = json.loads(rep_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(report, dict):
            continue
        rmeta = report.get("meta") or {}
        if not isinstance(rmeta, dict):
            rmeta = {}
        date_str = dir_date
        raw_issue_id = rmeta.get("issue_id")
        raw_date = str(rmeta.get("issue_date") or date_str)
        if not _is_valid_iso_date(raw_date):
            continue
        issue_date = raw_date
        valid_issue_id = (
            isinstance(raw_issue_id, str)
            and bool(_ISSUE_ID_RE.fullmatch(raw_issue_id))
            and _is_valid_iso_date(raw_issue_id[:10])
        )
        # Never trust meta.edition from report.json for URLs or identity.
        edition = edition_dir.name
        raw_blocks = report.get("blocks")
        if raw_blocks is not None and not isinstance(raw_blocks, list):
            continue
        blocks = raw_blocks or []
        if any(not isinstance(b, dict) for b in blocks):
            continue
        news_total = 0
        total_ok = True
        for b in blocks:
            if b.get("type") != "news_group":
                continue
            parsed_total = _parse_news_total(b)
            if parsed_total is None:
                total_ok = False
                break
            news_total += parsed_total
        if not total_ok:
            continue
        dek = str(rmeta.get("dek") or "")
        # Emit the first full semantic sentence (no fixed-width hard cut, which
        # previously clipped "涨2717跌22" out of "涨2717跌2271").
        headline = dek.split("。", 1)[0].strip() if dek else ""
        if not headline:
            headline = dek.strip()
        entries.append(
            {
                "id": raw_issue_id if valid_issue_id else f"{issue_date}.{edition}",
                "date": issue_date,
                "weekday": str(rmeta.get("weekday") or ""),
                "edition": edition,
                "edition_label": EDITION_LABELS.get(edition, edition),
                "slot": str(rmeta.get("slot") or ""),
                "url": f"issues/{date_rel}/{edition}/",
                "title": str(rmeta.get("title") or ""),
                "headline": headline,
                "sectors": _collect_sectors(blocks, wl),
                "news_count": news_total,
            }
        )
    entries.sort(key=lambda e: (e["date"], -_EDITION_ORDER.get(e["edition"], 9)), reverse=True)
    return entries


def build_archive_index(
    public_dir: str | Path,
    *,
    today: date | None = None,
    retention_days: int = 365,
    aliases: dict[str, str] | None = None,
    watchlist_sectors: list[str] | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    pub = Path(public_dir)
    ref_day = today or datetime.now(TZ_SHANGHAI).date()
    cutoff = (ref_day - timedelta(days=retention_days - 1)).isoformat()
    entries = scan_entries(pub, watchlist_sectors=watchlist_sectors)
    sectors = sorted({s for e in entries for s in e.get("sectors") or [] if isinstance(s, str)})
    payload = {
        "schema_version": "1.0",
        "generated_at": generated_at or datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
        "retention_days": retention_days,
        "cutoff_date": cutoff,
        "count": len(entries),
        "sectors": sectors,
        "aliases": aliases or {"芯片": "半导体", "CPO": "AI算力"},
        "entries": entries,
    }
    atomic_write_json(pub / "archive" / "index.json", payload)
    return payload


def prune_archive(
    public_dir: str | Path,
    *,
    today: date,
    retention_days: int = 365,
    min_keep_issues: int = 8,
    apply: bool = False,
) -> list[Path]:
    """Identify (and delete if apply=True) issues older than retention_days while keeping min_keep_issues and today."""
    pub = Path(public_dir)
    issues_root = (pub / "issues").resolve()
    if not issues_root.is_dir():
        return []

    candidates: list[tuple[date, str, Path]] = []
    for edition_dir in issues_root.glob("*/*/*/*"):
        if not edition_dir.is_dir() or edition_dir.is_symlink():
            continue
        resolved = edition_dir.resolve()
        if issues_root not in resolved.parents:
            continue
        date_rel = edition_dir.parent.relative_to(issues_root).as_posix()
        if not _DATE_DIR_RE.match(date_rel) or ".." in date_rel:
            continue
        try:
            d = date.fromisoformat(date_rel.replace("/", "-"))
        except ValueError:
            continue
        candidates.append((d, edition_dir.name, edition_dir))

    candidates.sort(key=lambda x: (x[0], -_EDITION_ORDER.get(x[1], 9)), reverse=True)
    protected = {item[2].resolve() for item in candidates[:min_keep_issues]}
    to_delete: list[Path] = []
    for d, _ed, path in candidates:
        if path.resolve() in protected or d >= today:
            continue
        age_days = (today - d).days
        if age_days >= retention_days:
            to_delete.append(path)

    if apply:
        for path in to_delete:
            if path.exists():
                shutil.rmtree(path)
            # Clean empty parent dirs bottom-up (DD -> MM -> YYYY)
            parent = path.parent
            while parent != issues_root and parent.is_dir():
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
    return to_delete


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build archive/index.json and optionally prune old issues")
    parser.add_argument("--public", default=str(ROOT / "public"))
    parser.add_argument("--today", default=None, help="YYYY-MM-DD override")
    parser.add_argument("--retention-days", type=int, default=None)
    parser.add_argument("--min-keep", type=int, default=None)
    parser.add_argument("--prune", action="store_true", help="Run rolling retention check")
    parser.add_argument("--apply", action="store_true", help="Actually delete expired dirs (default is dry-run)")
    args = parser.parse_args(argv)

    cfg = load_config(ROOT / "config.yaml")
    ret_days = args.retention_days if args.retention_days is not None else int(cfg["archive"]["retention_days"])
    min_keep = args.min_keep if args.min_keep is not None else int(cfg["archive"].get("min_keep_issues", 8))
    ref_day = date.fromisoformat(args.today) if args.today else datetime.now(TZ_SHANGHAI).date()

    if args.prune:
        targets = prune_archive(args.public, today=ref_day, retention_days=ret_days, min_keep_issues=min_keep, apply=args.apply)
        mode = "APPLY" if args.apply else "DRY-RUN"
        print(f"[PRUNE {mode}] candidates={len(targets)}")
        for t in targets:
            print(f"  - {t}")

    wl = list((cfg.get("watchlist") or {}).get("sectors") or [])
    alias_rev = {}
    for sec, als in ((cfg.get("watchlist") or {}).get("alias") or {}).items():
        for a in als:
            alias_rev[a] = sec
    payload = build_archive_index(args.public, today=ref_day, retention_days=ret_days, aliases=alias_rev, watchlist_sectors=wl)
    print(f"[INDEX] count={payload['count']} cutoff={payload['cutoff_date']}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
