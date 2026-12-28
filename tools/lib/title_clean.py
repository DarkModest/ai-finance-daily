"""Shared news-title cleanup used by both the data pipeline and the renderer.

Keeping this logic in one place guarantees the freshly-fetched data (and thus the
embedded ``#report`` JSON the client searches/filters) carries the same clean
titles that the server-rendered HTML shows.
"""
from __future__ import annotations

import html as _html
import re
from typing import Any

_DT_PREFIX_RE = re.compile(r"^\s*\d{1,2}\s*[-/]\s*\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\s*")
_ENTITY_RE = re.compile(r"&(?:[a-zA-Z]{2,8}|#\d{1,6}|#x[0-9a-fA-F]{1,4});")
_ORG_SUFFIX_RE = re.compile(r"^(?:[^\s]{2,16}(?:基金|证券|银行|期货|保险|信托|资管|公司|集团|报社|传媒|资讯))$")
# Only strip benign formatting tags (br/p/span/...); never swallow arbitrary tags
# such as <script> from untrusted titles (those must remain and be HTML-escaped).
_HTML_TAG_RE = re.compile(
    r"<\/?(?:br|p|div|span|font|a|em|strong|b|i|u|li|ul|ol|img|hr|table|tr|td|th)\b[^>]{0,60}>",
    re.IGNORECASE,
)
_STRAY_CLOSE_BRACKET_RE = re.compile(r"(?<![【\[])\s*】")
# Trailing portal feed furniture such as "快讯 · 商务部4小时前".
_FEED_SUFFIX_RE = re.compile(r"\s*(?:快讯\s*)?[·•|]?\s*[^·•|\s]{0,12}\d+\s*(?:分钟|小时|天)前\s*$")


def _unescape_text(s: str) -> str:
    out = str(s or "")
    for _ in range(2):
        nxt = _html.unescape(out)
        if nxt == out:
            break
        out = nxt
    return out.replace("\xa0", " ")


def _dedupe_phrases(s: str) -> tuple[str, str]:
    tokens = s.split(" ")
    res: list[str] = []
    first_rep_block = ""
    for tok in tokens:
        if not tok:
            continue
        res.append(tok)
        for k in range(1, 5):
            if len(res) >= 2 * k and sum(len(x) for x in res[-k:]) >= 6 and res[-2 * k:-k] == res[-k:]:
                if not first_rep_block:
                    first_rep_block = " ".join(res[-k:])
                del res[-k:]
                break
    out = " ".join(res)
    for _ in range(3):
        nxt = re.sub(r"([\u4e00-\u9fff]{4,20})\1+", r"\1", out)
        if nxt == out:
            break
        out = nxt
    return out, first_rep_block


def _strip_noise_prefixes(s: str, source: str = "") -> tuple[str, bool]:
    had = False
    m = _DT_PREFIX_RE.match(s)
    if m:
        s = s[m.end():]
        had = True
    # Remove an org token glued to leading --> runs (e.g. '海富通基金 --> --> ...')
    if re.match(r"^[^\s\-]{2,20}\s*(?:-{2,}>\s*)+", s):
        s = re.sub(r"^[^\s\-]{2,20}(?=\s*(?:-{2,}>))", "", s, count=1)
        had = True
    # Strip leading institution label when datetime prefix was present and org separated by space
    if had and " " in s:
        first, rest = s.split(" ", 1)
        src = (source or "").strip()
        if rest and (_ORG_SUFFIX_RE.match(first) or (src and (first == src or src in first))):
            s = rest
            had = True
    # Remove consecutive '-->' fragments and bare HTML comment closers
    s = re.sub(r"(?:-{2,}>\s*)+", " ", s)
    s = s.replace("<!--", " ").replace("-->", " ")
    # Strip literal HTML tags (<br/>, <p> ...) that survive entity unescaping
    if _HTML_TAG_RE.search(s):
        s = _HTML_TAG_RE.sub(" ", s)
        had = True
    # Strip a leading portal "推荐" push prefix so duplicates dedupe by real title.
    s = re.sub(r"^推荐(?=[\u4e00-\u9fa5])", "", s)
    # Strip leading rank numbers ONLY with an explicit rank delimiter ("1. ", "1、")
    # or on an explicit ranking-list source. Bare "3部门"/"10家券商"/"1季度" are
    # real financial quantities and must never lose their digits.
    s = re.sub(r"^\s*(?:No\.?\s*\d{1,3}|\d{1,3})\s*(?:[.．:：](?!\d)|[、)）])\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^\s*No\.?\s*\d{1,3}\s+(?=\S)", "", s, flags=re.IGNORECASE)
    if any(tag in source for tag in ("排行榜", "榜单", "热榜", "人气榜")):
        s = re.sub(r"^\s*\d{1,3}(?![月日年季度个只家条人次倍%部项股秒大户名连亿元万])(?=\s*[\u4e00-\u9fa5])", "", s)
    # Legacy card-heading artifact: glued "N时来势至" column label.
    s = re.sub(r"^\d{1,2}时来势至", "时来势至", s)
    # Drop a leading / isolated '】' fragment left over from a broken bracket prefix
    if "】" in s and "【" not in s and "[" not in s:
        s = _STRAY_CLOSE_BRACKET_RE.sub(" ", s)
        had = True
    s = re.sub(r"^[\s】\]]+", "", s)
    if _FEED_SUFFIX_RE.search(s) and ("快讯" in s or "前" in s):
        stripped = _FEED_SUFFIX_RE.sub("", s).strip()
        if len(stripped) >= 8:
            s = stripped
            had = True
    s = re.sub(r"\s+", " ", s).strip(" -—|·:：\t\n\r")
    return s, had


def _first_sentence(s: str) -> str:
    s = s.strip()
    parts = re.split(r"(?<=[。！？!?])", s)
    sent = parts[0] if parts and parts[0] else s
    return sent.rstrip("。．.").strip()


def clean_news_title(title: Any, raw: Any = None, source: Any = None) -> str:
    """Display cleanup for dirty news titles (safe to run at both data and render layers).

    Unescapes HTML entities, strips leading MM-DD HH:MM org prefixes and '-->' runs,
    collapses adjacent repeated phrases; falls back to the first sentence of `raw`
    when the cleaned title is still a truncated fragment of a longer sentence.
    """
    orig = str(title or "")
    src = str(source or "")
    had_struct = bool(
        "-->" in orig or _ENTITY_RE.search(orig) or _DT_PREFIX_RE.match(orig)
        or "<!--" in orig or "&nbsp" in orig
    )
    s = _unescape_text(orig)
    s, had_prefix = _strip_noise_prefixes(s, src)
    s_dedup, rep_block = _dedupe_phrases(s)
    if s_dedup != s:
        had_struct = True
    cleaned = s_dedup.strip(" ，,、；;：:") or s.strip() or orig.strip()

    # Fallback only for structurally noisy items that are still incomplete fragments of raw
    raw_clean = ""
    if raw and isinstance(raw, str) and raw.strip():
        rc = _unescape_text(raw)
        rc, _ = _strip_noise_prefixes(rc, src)
        rc, _ = _dedupe_phrases(rc)
        raw_clean = _first_sentence(rc)

    is_truncated_fragment = bool(
        raw_clean and len(raw_clean) > len(cleaned) and raw_clean.startswith(cleaned)
        and len(cleaned) >= 20
    )
    if had_struct and raw_clean and (is_truncated_fragment or ("-->" in orig and len(cleaned) > 50)):
        cand = raw_clean
        # Strip the exact headline slogan block that was duplicated in the raw title prefix
        if rep_block and len(rep_block) <= 40 and cand.startswith(rep_block + " "):
            cand = cand[len(rep_block) + 1:]
        cand = cand.strip(" ，,、；;：:").rstrip("。").strip()
        if len(cand) >= 8:
            cleaned = cand
    return cleaned or orig.strip()
