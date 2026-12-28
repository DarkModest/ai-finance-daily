"""Cross-issue "近期要闻" 10-item sliding window (pure aggregation + safe disk scan).

Design notes:
- Never mutates issue ``data.json`` objects and never touches schema: callers get
  fresh view-only item dicts (with ``url``, ``issue_date`` and ``date_label``).
- Cross-issue dedup deliberately ignores ``news_rank.items[].ids`` / news table
  ``id`` (``n_<hash>`` / ``n1`` / ``001``): those are per-issue local references,
  not stable global article IDs, so matching on them across issues would kill
  unrelated news.
"""
from __future__ import annotations

from collections.abc import Iterable
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
from typing import Any
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Chronological (oldest -> newest) intra-day edition order. Do NOT confuse with
# build_archive_index._EDITION_ORDER, which sorts newest-first for archive lists.
CHRON_EDITION_ORDER: dict[str, int] = {"morning": 0, "single": 1, "evening": 2}

RECENT_NEWS_WINDOW_SIZE = 10

_DATE_DIR_RE = re.compile(r"^\d{4}/\d{2}/\d{2}$")
_TRACKING_QUERY_KEYS = frozenset({"spm", "mc_cid", "mc_eid", "fbclid", "gclid"})
_FUZZY_MIN_LEN = 8
_FUZZY_MIN_RATIO = 0.85
_FUZZY_MIN_BIGRAM_JACCARD = 0.60


def _is_valid_iso_date(val: str) -> bool:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        return False
    try:
        from datetime import date

        return date.fromisoformat(val).isoformat() == val
    except ValueError:
        return False


def normalize_url(url: Any) -> str:
    """Canonicalize URL for dedup: lowercase scheme/host, drop fragment, tracking query and trailing slash."""
    if not isinstance(url, str) or not url.strip():
        return ""
    raw = url.strip()
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return ""
    default_port = 80 if scheme == "http" else 443
    netloc = host if (port is None or port == default_port) else f"{host}:{port}"
    path = parts.path.rstrip("/")
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_QUERY_KEYS)
    ]
    query_pairs.sort()
    return urlunsplit((scheme, netloc, path, urlencode(query_pairs), ""))


def normalize_title(text: Any) -> str:
    """NFKC + casefold, stripping whitespace and punctuation for exact title dedup."""
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return "".join(
        ch for ch in s if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    )


def _latin_tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{2,}", text.casefold()))


def _number_tokens(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", text))


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def titles_similar(raw_a: str, raw_b: str) -> bool:
    """Fuzzy title match for LLM paraphrases, guarded against distinct figures/indicators."""
    na, nb = normalize_title(raw_a), normalize_title(raw_b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) < _FUZZY_MIN_LEN or len(nb) < _FUZZY_MIN_LEN:
        return False
    # Latin acronyms distinguish indicators (e.g. CPI vs PPI, MLF vs LPR).
    if _latin_tokens(raw_a) != _latin_tokens(raw_b):
        return False
    # Different concrete figures almost never paraphrase to the same event.
    nums_a, nums_b = _number_tokens(raw_a), _number_tokens(raw_b)
    if nums_a and nums_b and not (nums_a & nums_b):
        return False
    ratio = SequenceMatcher(None, na, nb).ratio()
    if ratio < _FUZZY_MIN_RATIO:
        return False
    ba, bb = _bigrams(na), _bigrams(nb)
    jaccard = len(ba & bb) / max(1, len(ba | bb))
    return jaccard >= _FUZZY_MIN_BIGRAM_JACCARD


def _item_title(item: dict[str, Any]) -> str:
    return str(item.get("headline") or item.get("title") or "")


def is_duplicate_candidate(candidate: dict[str, Any], existing_items: Iterable[dict[str, Any]]) -> bool:
    """Return True if candidate duplicates an already-queued item (URL -> title -> fuzzy)."""
    cand_url = normalize_url(candidate.get("url"))
    cand_title = _item_title(candidate)
    cand_norm = normalize_title(cand_title)
    for existing in existing_items:
        ex_url = normalize_url(existing.get("url"))
        if cand_url and ex_url and cand_url == ex_url:
            return True
        ex_title = _item_title(existing)
        ex_norm = normalize_title(ex_title)
        if cand_norm and ex_norm and cand_norm == ex_norm:
            return True
        if titles_similar(cand_title, ex_title):
            return True
    return False


def build_recent_news_items(
    current_data: dict[str, Any],
    entries: Iterable[tuple[str, str, dict[str, Any]]],
    *,
    max_items: int = RECENT_NEWS_WINDOW_SIZE,
) -> list[dict[str, Any]]:
    """Replay issues in chronological order and keep a newest-at-front sliding window.

    - ``entries`` yields ``(issue_date, edition, data)`` tuples (typically from
      :func:`scan_issue_entries`); only issues with ``(date, edition) <= current``
      are considered, and the current issue slot is overridden by ``current_data``.
    - Within an issue, items are ordered by ``rank`` ascending (rank 1 first).
      New non-duplicate entries are pushed to the front; queue length is capped
      at ``max_items`` (tail eviction). Duplicates are skipped in place (the
      already-queued copy keeps its text and position).
    """
    from tools.render import build_news_rank_items

    cap = max(1, int(max_items))
    meta = current_data.get("meta") if isinstance(current_data.get("meta"), dict) else {}
    cur_date = str(meta.get("issue_date") or "")
    cur_ed = str(meta.get("edition") or "")
    cur_cutoff = (cur_date, CHRON_EDITION_ORDER.get(cur_ed, 99))

    by_slot: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}
    for issue_date, edition, issue_data in entries:
        if not isinstance(issue_data, dict) or edition not in CHRON_EDITION_ORDER:
            continue
        if not _is_valid_iso_date(str(issue_date)):
            continue
        if (str(issue_date), CHRON_EDITION_ORDER[edition]) > cur_cutoff:
            continue
        key = (str(issue_date), str(edition))
        by_slot[key] = (key[0], key[1], issue_data)
    if _is_valid_iso_date(cur_date) and cur_ed in CHRON_EDITION_ORDER:
        by_slot[(cur_date, cur_ed)] = (cur_date, cur_ed, current_data)

    queue: list[dict[str, Any]] = []
    ordered = sorted(by_slot.values(), key=lambda t: (t[0], CHRON_EDITION_ORDER[t[1]]))
    for issue_date, _edition, issue_data in ordered:
        date_label = f"{issue_date[5:7]}/{issue_date[8:10]}"
        issue_kept: list[dict[str, Any]] = []
        # Cross-issue dedup only (queue holds earlier issues' items): skip a repeated
        # story and keep the existing item's original text and queue position.
        for item in build_news_rank_items(issue_data):  # already sorted by rank asc
            if is_duplicate_candidate(item, queue):
                continue
            view_item = dict(item)
            view_item["issue_date"] = issue_date
            view_item["date_label"] = date_label
            issue_kept.append(view_item)
        # Push reversed so rank 1 ends up ahead of rank 2 at the front of queue.
        for view_item in reversed(issue_kept):
            queue.insert(0, view_item)
            if len(queue) > cap:
                queue.pop()  # evict oldest (tail)

    for idx, view_item in enumerate(queue, start=1):
        view_item["rank"] = idx
    return queue


def scan_issue_entries(public_dir: str | Path) -> list[tuple[str, str, dict[str, Any]]]:
    """Safely scan ``public/issues/YYYY/MM/DD/<edition>/data.json`` (never follows escaping symlinks)."""
    issues_root = Path(public_dir) / "issues"
    if not issues_root.is_dir() or issues_root.is_symlink():
        return []
    issues_root_resolved = issues_root.resolve()
    entries: list[tuple[str, str, dict[str, Any]]] = []
    for data_path in sorted(issues_root.glob("*/*/*/*/data.json")):
        if data_path.is_symlink() or not data_path.is_file():
            continue
        edition_dir = data_path.parent
        edition = edition_dir.name
        if edition not in CHRON_EDITION_ORDER:
            continue
        try:
            rel_parts = edition_dir.relative_to(issues_root)
        except ValueError:
            continue
        try:
            if not data_path.resolve().is_relative_to(issues_root_resolved):
                continue
            if not edition_dir.resolve().is_relative_to(issues_root_resolved):
                continue
        except (OSError, ValueError):
            continue
        date_rel = rel_parts.parent.as_posix()
        if not _DATE_DIR_RE.match(date_rel):
            continue
        issue_date = date_rel.replace("/", "-")
        if not _is_valid_iso_date(issue_date):
            continue
        try:
            raw = json.loads(data_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if isinstance(raw, dict):
            entries.append((issue_date, edition, raw))
    entries.sort(key=lambda t: (t[0], CHRON_EDITION_ORDER[t[1]]))
    return entries
