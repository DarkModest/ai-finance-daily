"""Schema, consistency, zero-tolerance numeric, wording, coverage, and HTML site validators."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import jsonschema

from tools.lib.constants import (
    A_SHARE_INDEX_CODES,
    DISCLAIMER_TEXT,
    DEMO_DISCLAIMER,
    NEWS_CATEGORIES,
    TZ_SHANGHAI,
)
from tools.lib.io_utils import compute_data_hash, resolve_ref
from tools.lib.wording import check_wording, is_question_title

SCHEMAS_DIR = Path(__file__).resolve().parents[2] / "schemas"
_NUM_RE = re.compile(r"[-+]?\s*\d+(?:\.\d+)?")
_SCRIPT_REPORT_RE = re.compile(r'<script[^>]*type="application/json"[^>]*id="report"[^>]*>(.*?)</script>', re.S | re.I)
_SCRIPT_TAG_RE = re.compile(r'<script\b([^>]*)>(.*?)</script>', re.S | re.I)
_ID_REPORT_RE = re.compile(r'(?<![\w\-])id=["\']report["\']', re.I)
_TYPE_JSON_RE = re.compile(r'(?<![\w\-])type=["\']application/json["\']', re.I)
_EXT_SCRIPT_RE = re.compile(r'<script\b[^>]*?(?<![\w:-])src\s*=\s*["\']?\s*(?:https?:)?//', re.I)
_EXT_LINK_RE = re.compile(r'<link\b[^>]*?(?<![\w:-])href\s*=\s*["\']?\s*(?:https?:)?//', re.I)
_EXT_RESOURCE_SRC_RE = re.compile(
    r'<(?:img|iframe|embed|source|video|audio)\b[^>]*?(?<![\w:-])src\s*=\s*["\']?\s*(?:https?:)?//', re.I
)
_SRCSET_RE = re.compile(r'(?<![\w:-])(?:imagesrcset|srcset)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\'>]+))', re.I)
_OBJECT_DATA_RE = re.compile(r'<object\b[^>]*?(?<![\w:-])data\s*=\s*["\']?\s*(?:https?:|data:|//)', re.I)
_CSS_URL_RE = re.compile(r'url\(([^)]*)\)', re.I)
_CSS_IMPORT_RE = re.compile(r'@import\s+([^;]+)', re.I)
_META_TAG_RE = re.compile(r'<meta\b[^>]*>', re.I)
_META_REFRESH_RE = re.compile(r'(?<![\w:-])http-equiv\s*=\s*["\']?\s*refresh\b', re.I)
_EXT_SVG_IMAGE_HREF_RE = re.compile(
    r'<(?:svg:)?image\b[^>]*?(?<![\w:-])(?:href|xlink:href)\s*=\s*["\']?\s*(?:https?:)?//', re.I
)
_EXT_FORM_ACTION_RE = re.compile(
    r'<form\b[^>]*?(?<![\w:-])action\s*=\s*["\']?\s*(?:https?:)?//', re.I
)
_ARCHIVE_URL_RE = re.compile(r"archive/index\.html")
_HREF_RE = re.compile(r'(?<![\w:-])href\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\'>]+))', re.I)
_SRC_RE = re.compile(r'(?<![\w:-])src\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\'>]+))', re.I)
_BAD_RENDER_RE = re.compile(r"(\{\{|\}\}|(?<!\w)undefined(?!\w)|(?<!\w)NaN(?!\w)|(?<!\w)Infinity(?!\w))")
_SCRIPT_STRIP_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.S | re.I)

# 399001 was replaced by 000680 (科创综指) effective 2026-12-25.
_INDEX_SET_EFFECTIVE_DATE = "2026-12-25"
_LEGACY_A_SHARE_INDEX_CODES = frozenset({"000001", "399001", "399006", "000688", "899050"})


def _load_schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _is_http_url(val: Any) -> bool:
    if not isinstance(val, str) or not val.lower().startswith(("http://", "https://")):
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() or c in "\u00a0\u2028\u2029\x85" for c in val):
        return False
    try:
        parts = urlsplit(val)
        _ = parts.port
    except ValueError:
        return False
    return bool(parts.netloc and parts.hostname) and "@" not in parts.netloc


def _is_data_url(val: Any) -> bool:
    """Data/report URL check aligned with schema (space allowed in query only)."""
    if _is_http_url(val):
        return True
    if not isinstance(val, str) or not val.lower().startswith(("http://", "https://")):
        return False
    if val != val.strip() or any(ord(c) < 32 or ord(c) == 127 or c in "\u00a0\u2028\u2029\x85" for c in val):
        return False
    try:
        parts = urlsplit(val)
        _ = parts.port
    except ValueError:
        return False
    return (
        bool(parts.netloc and parts.hostname)
        and "@" not in parts.netloc
        and " " not in parts.netloc
        and "\\" not in parts.netloc
        and " " not in parts.path
        and "\\" not in parts.path
    )


def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant forbidden: {constant}")


def _loads_strict(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_json_constant)


def _collect_nonfinite(obj: Any, path: str = "data", out: list[str] | None = None) -> list[str]:
    if out is None:
        out = []
    if isinstance(obj, float):
        if not math.isfinite(obj) and len(out) < 50:
            out.append(f"A0 non-finite number at {path}: {obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _collect_nonfinite(v, f"{path}.{k}", out)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _collect_nonfinite(v, f"{path}[{i}]", out)
    return out


def _parse_iso(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(TZ_SHANGHAI) if dt.tzinfo else dt.replace(tzinfo=TZ_SHANGHAI)
    except ValueError:
        return None


def validate_data(data: dict[str, Any], *, strict_schema: bool = True) -> list[str]:
    """Validate data.json (A-group assertions). Always returns list[str], never raises."""
    errors: list[str] = []
    try:
        _validate_data_inner(data, strict_schema=strict_schema, errors=errors)
    except Exception as exc:  # malformed input types must never crash callers
        errors.append(f"A0 validation failed on malformed input: {type(exc).__name__}: {exc}")
    return errors


def _validate_data_inner(data: dict[str, Any], *, strict_schema: bool, errors: list[str]) -> None:
    if not isinstance(data, dict):
        errors.append(f"A0 data must be an object, got {type(data).__name__}")
        return

    _collect_nonfinite(data, out=errors)

    if strict_schema:
        try:
            jsonschema.validate(instance=data, schema=_load_schema("data.schema.json"))
        except jsonschema.ValidationError as exc:
            path_str = ".".join(str(p) for p in exc.absolute_path)
            errors.append(f"A0 schema: {exc.message} (path: {path_str})")
            return

    meta = data.get("meta")
    if not isinstance(meta, dict):
        errors.append("A1 meta must be an object")
        return

    issue_date = meta.get("issue_date")
    edition = meta.get("edition")
    issue_date_str = str(issue_date or "")
    if meta.get("issue_id") != f"{issue_date_str}.{edition}":
        errors.append("A1 issue_id mismatch with issue_date.edition")

    gen_dt = _parse_iso(meta.get("generated_at"))
    now_dt = datetime.now(TZ_SHANGHAI)
    if gen_dt and gen_dt > now_dt + timedelta(hours=1):
        errors.append(f"A9 generated_at in the future: {meta.get('generated_at')}")

    win = meta.get("window")
    win = win if isinstance(win, dict) else {}
    win_from = _parse_iso(win.get("from"))
    win_to = _parse_iso(win.get("to"))
    if win_from and win_to and not (win_from < win_to):
        errors.append("A9 window.from must be < window.to")

    a_share = data.get("a_share")
    a_share = a_share if isinstance(a_share, dict) else {}
    raw_indices = a_share.get("indices")
    indices = raw_indices if isinstance(raw_indices, list) else []
    if raw_indices is not None and not isinstance(raw_indices, list):
        errors.append("A2 a_share.indices must be a list")

    codes = {x.get("code") for x in indices if isinstance(x, dict)}
    data_status_ok = meta.get("data_status") == "ok"
    if data_status_ok and len(indices) != 5:
        errors.append(f"A2 expected 5 indices when data_status=ok, got {len(indices)}")
    if data_status_ok:
        new_set = set(A_SHARE_INDEX_CODES)
        if issue_date_str >= _INDEX_SET_EFFECTIVE_DATE:
            code_set_ok = codes == new_set and len(indices) == 5
        else:
            code_set_ok = codes in (new_set, set(_LEGACY_A_SHARE_INDEX_CODES)) and len(indices) == 5
        if not code_set_ok:
            errors.append(f"A2 index code set mismatch: {codes}")

    for row in indices:
        if not isinstance(row, dict):
            errors.append(f"A2 index row must be an object, got {type(row).__name__}")
            continue
        val = row.get("value")
        chg_pct = row.get("chg_pct")
        amt = row.get("amount_yi")
        if val is not None and (not _is_num(val) or val <= 0):
            errors.append(f"A2 index {row.get('code')} value must be > 0, got {val}")
        if chg_pct is not None and (not _is_num(chg_pct) or abs(chg_pct) > 25):
            errors.append(f"A2 index {row.get('code')} |chg_pct| > 25 or invalid: {chg_pct}")
        if amt is not None and (not _is_num(amt) or amt < 0):
            errors.append(f"A2 index {row.get('code')} negative or invalid amount_yi: {amt}")
        asof_dt = _parse_iso(row.get("asof"))
        if gen_dt and asof_dt and asof_dt > gen_dt + timedelta(seconds=60):
            errors.append(f"A9 index {row.get('code')} asof > generated_at+60s")

    turnover = a_share.get("turnover")
    turnover = turnover if isinstance(turnover, dict) else {}
    t_total = turnover.get("total_yi")
    t_prev = turnover.get("prev_yi")
    t_chg = turnover.get("chg_pct")
    if t_total is not None and (not _is_num(t_total) or t_total <= 0):
        errors.append(f"A3 turnover.total_yi must be > 0, got {t_total}")
    if t_prev is not None and not _is_num(t_prev):
        errors.append(f"A3 turnover.prev_yi must be numeric, got {t_prev}")
    if t_chg is not None and not _is_num(t_chg):
        errors.append(f"A3 turnover.chg_pct must be numeric, got {t_chg}")
    if _is_num(t_total) and _is_num(t_prev) and _is_num(t_chg) and t_prev != 0 and t_total > 0:
        expected = (t_total / t_prev - 1.0) * 100.0
        if abs(t_chg - expected) > 0.2:
            errors.append(f"A3 turnover chg_pct mismatch: {t_chg} vs {expected:.2f}")

    breadth = a_share.get("breadth")
    breadth = breadth if isinstance(breadth, dict) else {}
    b_up, b_dn, b_fl = breadth.get("up"), breadth.get("down"), breadth.get("flat")
    for name, bv in (("up", b_up), ("down", b_dn), ("flat", b_fl)):
        if bv is not None and not _is_num(bv):
            errors.append(f"A4 breadth.{name} must be numeric, got {bv}")
    if all(_is_num(x) for x in (b_up, b_dn, b_fl)):
        bsum = b_up + b_dn + b_fl
        b_tot = breadth.get("total_stocks")
        if b_tot is not None and not _is_num(b_tot):
            errors.append(f"A4 breadth.total_stocks must be numeric, got {b_tot}")
        elif _is_num(b_tot) and bsum > b_tot:
            errors.append(f"A4 breadth sum {bsum} > total_stocks {b_tot}")
        if bsum < 4000 and data_status_ok:
            errors.append(f"A4 breadth sum {bsum} < 4000 when data_status=ok")

    sentiment = a_share.get("sentiment")
    sentiment = sentiment if isinstance(sentiment, dict) else {}
    sr = sentiment.get("seal_rate_pct")
    lu = sentiment.get("limit_up_count")
    lb = sentiment.get("limit_broken")
    for name, sv in (("seal_rate_pct", sr), ("limit_up_count", lu), ("limit_broken", lb)):
        if sv is not None and not _is_num(sv):
            errors.append(f"A5 sentiment.{name} must be numeric, got {sv}")
    if all(_is_num(x) for x in (sr, lu, lb)) and (lu + lb) > 0:
        exp_sr = lu / (lu + lb) * 100.0
        if abs(sr - exp_sr) > 1.0:
            errors.append(f"A5 seal_rate_pct mismatch: {sr} vs {exp_sr:.1f}")

    overview = data.get("overview")
    overview = overview if isinstance(overview, dict) else {}
    dict_indices = [x for x in indices if isinstance(x, dict)]
    if dict_indices:
        lead = overview.get("lead_index")
        lead = lead if isinstance(lead, dict) else {}
        first = next((x for x in dict_indices if x.get("code") == "000001"), dict_indices[0])
        if lead.get("value") is not None and first.get("value") is not None:
            if not _is_num(lead["value"]) or not _is_num(first["value"]):
                errors.append(f"A6 overview.lead_index.value must be numeric: {lead.get('value')}")
            elif abs(float(lead["value"]) - float(first["value"])) > 0.01:
                errors.append(f"A6 overview.lead_index.value mismatch: {lead['value']} vs {first['value']}")
        if lead.get("chg_pct") is not None and first.get("chg_pct") is not None:
            if not _is_num(lead["chg_pct"]) or not _is_num(first["chg_pct"]):
                errors.append(f"A6 overview.lead_index.chg_pct must be numeric: {lead.get('chg_pct')}")
            elif abs(float(lead["chg_pct"]) - float(first["chg_pct"])) > 0.01:
                errors.append(f"A6 overview.lead_index.chg_pct mismatch: {lead['chg_pct']} vs {first['chg_pct']}")
    ov_t = overview.get("turnover_total_yi")
    if ov_t is not None and t_total is not None:
        if not _is_num(ov_t) or not _is_num(t_total):
            errors.append(f"A6 overview.turnover_total_yi must be numeric: {ov_t}")
        elif abs(float(ov_t) - float(t_total)) > 0.01:
            errors.append("A6 overview.turnover_total_yi mismatch")

    capital = a_share.get("capital")
    capital = capital if isinstance(capital, dict) else {}
    if capital.get("north_status") == "unavailable" and capital.get("north_net_yi") is not None:
        errors.append("A7 north_status=unavailable requires north_net_yi=null")
    if capital.get("north_available") is False and capital.get("north_net_yi") is not None:
        errors.append("A7 north_available=false requires north_net_yi=null")
    if capital.get("north_status") == "ok" and capital.get("north_net_yi") is None:
        errors.append("A7 north_status=ok requires non-null north_net_yi")

    # News counts & unique ids & HH:MM check & http(s) URL whitelist
    news = data.get("news")
    news = news if isinstance(news, dict) else {}
    counts = news.get("counts")
    counts = counts if isinstance(counts, dict) else {}
    seen_ids: set[str] = set()
    for cat in NEWS_CATEGORIES:
        raw_items = news.get(cat)
        items = raw_items if isinstance(raw_items, list) else []
        if raw_items is not None and not isinstance(raw_items, list):
            errors.append(f"A10 news.{cat} must be a list")
            continue
        if counts.get(cat) != len(items):
            errors.append(f"A10 news.counts[{cat}]={counts.get(cat)} != len={len(items)}")
        for item in items:
            if not isinstance(item, dict):
                errors.append(f"A11 news item in {cat} must be an object")
                continue
            nid = item.get("id")
            if nid is not None and nid in seen_ids:
                errors.append(f"A11 duplicate news id: {nid}")
            if nid is not None:
                seen_ids.add(nid)
            url = item.get("url")
            if url and not _is_data_url(url):
                errors.append(f"A11 news {nid} invalid url (must be http/https): {str(url)[:80]}")
            pub = item.get("published_at") or ""
            tm = item.get("time") or ""
            if isinstance(pub, str) and isinstance(tm, str) and len(pub) >= 16 and tm and pub[11:16] != tm:
                # Day-level rows carry no real clock time: a MM-DD display is valid
                # (we never fake 00:00 for date-only announcements).
                day_level_ok = pub[11:16] == "00:00" and tm == pub[5:10]
                if not day_level_ok:
                    errors.append(f"A11 news {nid} time {tm} != published_at HH:MM {pub[11:16]}")

    # news_rank structure + URL whitelist
    nr = data.get("news_rank")
    if nr is not None:
        if not isinstance(nr, dict):
            errors.append(f"NR0 news_rank must be an object or null, got {type(nr).__name__}")
        else:
            nr_items = nr.get("items")
            if not isinstance(nr_items, list):
                errors.append("NR0 news_rank.items must be a list")
            else:
                for idx, it in enumerate(nr_items):
                    if not isinstance(it, dict):
                        errors.append(f"NR0 news_rank.items[{idx}] must be an object")
                        continue
                    nr_url = it.get("url")
                    if nr_url and not _is_data_url(nr_url):
                        errors.append(f"NR0 news_rank item url invalid (must be http/https): {str(nr_url)[:80]}")

    if data_status_ok:
        prov = meta.get("provenance")
        prov = prov if isinstance(prov, dict) else {}
        for k, v in prov.items():
            if isinstance(v, dict) and v.get("status") in ("stale", "unavailable") and not v.get("best_effort"):
                errors.append(f"A12 data_status=ok but provenance[{k}]={v.get('status')}")

    archive = data.get("archive")
    archive = archive if isinstance(archive, dict) else {}
    prev_issue = archive.get("prev_issue")
    if isinstance(prev_issue, dict) and prev_issue.get("issue_id") == meta.get("issue_id"):
        errors.append("A13 archive.prev_issue equals current issue_id")


def _parse_display_number(display: str) -> float | None:
    if not display or display.strip() in ("—", "-", "−", "暂缺", "N/A"):
        return None
    norm = display.replace("\u2212", "-").replace(",", "")
    m = _NUM_RE.search(norm)
    if not m:
        return None
    val = float(re.sub(r"\s+", "", m.group(0)))
    if "万亿" in display:
        val *= 10000.0
    return val if math.isfinite(val) else None


def validate_report(
    report: dict[str, Any], data: dict[str, Any] | None = None, *, strict_schema: bool = True
) -> list[str]:
    """Validate report.json (B-group assertions). Always returns list[str], never raises."""
    errors: list[str] = []
    try:
        _validate_report_inner(report, data=data, strict_schema=strict_schema, errors=errors)
    except Exception as exc:
        errors.append(f"B0 validation failed on malformed input: {type(exc).__name__}: {exc}")
    return errors


def _validate_report_inner(
    report: dict[str, Any], *, data: dict[str, Any] | None, strict_schema: bool, errors: list[str]
) -> None:
    if not isinstance(report, dict):
        errors.append(f"B0 report must be an object, got {type(report).__name__}")
        return
    if strict_schema:
        try:
            jsonschema.validate(instance=report, schema=_load_schema("report.schema.json"))
        except jsonschema.ValidationError as exc:
            path_str = ".".join(str(p) for p in exc.absolute_path)
            errors.append(f"B0 schema: {exc.message} (path: {path_str})")
            return

    rmeta = report["meta"]
    blocks = report.get("blocks") or []

    # URL whitelist on all block items and block-level url fields (before any data=None return)
    for b in blocks:
        if not isinstance(b, dict):
            continue
        b_url = b.get("url")
        if b_url and not _is_data_url(b_url):
            errors.append(f"B11 invalid block url (must be http/https) in {b.get('id')}: {str(b_url)[:80]}")
        archive_url = b.get("archive_url")
        if archive_url is not None and (
            not isinstance(archive_url, str) or not _ARCHIVE_URL_RE.fullmatch(archive_url)
        ):
            errors.append(f"B11 invalid archive_url (must be archive/index.html) in {b.get('id')}: {str(archive_url)[:80]}")
        raw_items = b.get("items")
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if isinstance(item, dict):
                url = item.get("url")
                if url and not _is_data_url(url):
                    errors.append(f"B11 invalid item url (must be http/https) in {b.get('id')}: {str(url)[:80]}")

    # B2: unique block ids & sections_present matches
    ids = [b["id"] for b in blocks]
    if len(ids) != len(set(ids)):
        errors.append("B2 duplicate block ids")
    actual_types = list(dict.fromkeys(b["type"] for b in blocks))
    if set(rmeta.get("sections_present") or []) != set(actual_types):
        errors.append(f"B2 sections_present mismatch: {rmeta.get('sections_present')} vs {actual_types}")

    # B8/B9: length, question title, wording, disclaimer
    title = rmeta.get("title") or ""
    dek = rmeta.get("dek") or ""
    if len(title) > 22:
        errors.append(f"B8 title too long ({len(title)} > 22)")
    if len(dek) > 60:
        errors.append(f"B8 dek too long ({len(dek)} > 60)")
    if is_question_title(title):
        errors.append(f"B8 question title forbidden: {title}")

    disc = rmeta.get("disclaimer") or ""
    is_demo = bool(rmeta.get("label") and "DEMO" in str(rmeta.get("label")))
    if "不构成" not in disc or "投资建议" not in disc:
        errors.append("B9 disclaimer must contain '不构成...投资建议'")
    if not is_demo and disc != DISCLAIMER_TEXT:
        errors.append("B9 disclaimer does not match standard 3-sentence text verbatim")
    if is_demo and disc not in (DEMO_DISCLAIMER, DISCLAIMER_TEXT):
        errors.append("B9 demo disclaimer mismatch")

    # Wording check on editorial fields (title, dek, lede, notes)
    editorial_texts = [title, dek]
    for b in blocks:
        if b["type"] == "overview" and b.get("lede"):
            editorial_texts.append(str(b["lede"]))
            for c in b.get("clues") or []:
                editorial_texts.append(str(c))
        if b.get("edit_note"):
            editorial_texts.append(str(b["edit_note"]))
        for item in b.get("items") or []:
            if isinstance(item, dict) and item.get("note"):
                if len(str(item["note"])) > 40:
                    errors.append(f"B8 note too long ({len(str(item['note']))} > 40) in {b['id']}")
                editorial_texts.append(str(item["note"]))
    for txt in editorial_texts:
        hits = check_wording(txt)
        if hits:
            errors.append(f"B_wording banned phrase: {hits[0]['category']}='{hits[0]['match']}' in '{txt[:40]}'")

    if data is None:
        return
    if not isinstance(data, dict) or not isinstance(data.get("meta"), dict):
        errors.append("B1 data must be an object with meta")
        return

    # B1: meta alignment & data_hash
    dmeta = data["meta"]
    for key in ("issue_id", "issue_date", "edition", "slot"):
        if rmeta.get(key) != dmeta.get(key):
            errors.append(f"B1 meta.{key} mismatch: {rmeta.get(key)} vs {dmeta.get(key)}")
    expected_hash = compute_data_hash(data)
    if rmeta.get("data_hash") != expected_hash:
        errors.append(f"B1 data_hash mismatch: {rmeta.get('data_hash')} != {expected_hash}")

    # B3: required blocks per edition
    present = set(actual_types)
    if dmeta.get("edition") in ("evening", "morning"):
        req = {"overview", "news_group", "archive_nav"}
    else:
        req = {"news_group", "archive_nav"}
    if not req.issubset(present):
        errors.append(f"B3 missing required blocks for {dmeta.get('edition')}: {sorted(req - present)}")

    # B4 + B5: ref resolution & numeric zero-tolerance round-trip
    for b in blocks:
        for ref in b.get("source_refs") or []:
            ok, _ = resolve_ref(data, ref)
            if not ok:
                errors.append(f"B4 unresolved source_ref: {ref} in {b['id']}")
        if b["type"] == "overview":
            for cell in b.get("cells") or []:
                if not isinstance(cell, dict):
                    continue
                ref = cell.get("ref")
                if not ref:
                    continue
                ok, val = resolve_ref(data, ref)
                if not ok:
                    errors.append(f"B4 unresolved cell ref: {ref}")
                    continue
                disp = str(cell.get("display") or "")
                if val is None:
                    if disp.strip() not in ("—", "-", "暂缺"):
                        errors.append(f"B5 null data at {ref} rendered as '{disp}' instead of '—'")
                elif _is_num(val):
                    if not math.isfinite(float(val)):
                        errors.append(f"B5 non-finite data value at {ref}: {val}")
                        continue
                    parsed = _parse_display_number(disp)
                    if parsed is None:
                        errors.append(f"B5 cannot parse numeric display '{disp}' for {ref}={val}")
                    else:
                        tol = 0.01 if "万亿" not in disp else 50.0  # 1.12万亿 vs 11200亿 rounding
                        if abs(parsed - float(val)) > tol:
                            errors.append(f"B5 numeric mismatch at {ref}: display={disp} ({parsed}) vs data={val}")
                else:
                    errors.append(f"B5 cell ref {ref} resolves to non-numeric {type(val).__name__} value (display='{disp}')")

    # B6: exact news coverage & no invented/modified news
    data_news_ids: set[str] = set()
    data_news_pairs: set[tuple[str, str, str]] = set()
    data_by_id: dict[str, dict[str, Any]] = {}
    data_by_pair: dict[tuple[str, str, str], dict[str, Any]] = {}
    data_news = data.get("news") if isinstance(data.get("news"), dict) else {}
    for cat in NEWS_CATEGORIES:
        cat_items = data_news.get(cat) or []
        if not isinstance(cat_items, list):
            continue
        for n in cat_items:
            if not isinstance(n, dict):
                continue
            pair = (cat, str(n.get("title", "")), str(n.get("source", "")))
            data_news_pairs.add(pair)
            data_by_pair.setdefault(pair, n)
            if n.get("id"):
                data_news_ids.add(n["id"])
                data_by_id[str(n["id"])] = n

    report_news_ids: list[str] = []
    missing_id_keys: list[tuple[str, str, str]] = []
    for b in blocks:
        if b["type"] == "news_group":
            cat = b.get("category")
            items = b.get("items") or []
            if not isinstance(items, list):
                errors.append(f"B6 news_group items must be list in {b.get('id')}")
                continue
            for item in items:
                if not isinstance(item, dict):
                    errors.append(f"B6 news item must be object in {b.get('id')}")
                    continue
                pair = (cat, str(item.get("title", "")), str(item.get("source", "")))
                if item.get("id"):
                    rid = str(item["id"])
                    report_news_ids.append(rid)
                    matched = data_by_id.get(rid)
                else:
                    missing_id_keys.append(pair)
                    matched = data_by_pair.get(pair)
                if pair not in data_news_pairs:
                    errors.append(f"B6 invented or modified news item: {pair}")
                if matched is not None:
                    # render drops URLs with whitespace/userinfo to None, and omits published_at.
                    m_url = matched.get("url")
                    item_url = item.get("url")
                    if item_url is not None and item_url != m_url:
                        errors.append(f"B6 news url mismatch for {item.get('id') or pair[:1]}")
                    elif (
                        item_url is None
                        and "url" in item
                        and _is_http_url(m_url)
                        and not any(c.isspace() for c in str(m_url))
                    ):
                        errors.append(f"B6 news url mismatch (dropped to None) for {item.get('id') or pair[:1]}")
                    if "published_at" in item and item.get("published_at") != matched.get("published_at"):
                        errors.append(f"B6 news published_at mismatch for {item.get('id')}")

    if len(missing_id_keys) != len(set(missing_id_keys)):
        errors.append("B6 duplicate news item without id in report")
    if data_news_ids and set(report_news_ids) != data_news_ids:
        missing = sorted(data_news_ids - set(report_news_ids))
        extra = sorted(set(report_news_ids) - data_news_ids)
        errors.append(f"B6 news coverage mismatch: missing={missing[:5]} extra={extra[:5]}")
    if len(report_news_ids) != len(set(report_news_ids)):
        errors.append("B6 duplicate news id in report")


def validate_site(site_dir: str | Path) -> list[str]:
    """Validate rendered public/ directory (B10: inline JSON, zero external scripts/CSS/img, links exist)."""
    root = Path(site_dir)
    errors: list[str] = []
    if not (root / "index.html").is_file():
        return [f"B10 missing {root / 'index.html'}"]
    if not (root / ".nojekyll").is_file():
        errors.append("B10 missing public/.nojekyll")
    root_resolved = root.resolve()

    html_files = sorted(root.rglob("*.html"))
    for hf in html_files:
        hf_resolved = hf.resolve()
        if hf_resolved != root_resolved and root_resolved not in hf_resolved.parents:
            errors.append(f"B10 html file escapes site root via symlink: {hf}")
            continue
        text = hf.read_text(encoding="utf-8")
        rel = hf.relative_to(root).as_posix()
        if _EXT_SCRIPT_RE.search(text):
            errors.append(f"B10 external <script src=http...> found in {rel}")
        if _EXT_LINK_RE.search(text):
            errors.append(f"B10 external <link href=http...> found in {rel}")
        if _EXT_RESOURCE_SRC_RE.search(text):
            errors.append(f"B10 external resource src=http... or // found in {rel}")
        if _OBJECT_DATA_RE.search(text):
            errors.append(f"B10 external/data <object data=...> found in {rel}")
        if _EXT_SVG_IMAGE_HREF_RE.search(text):
            errors.append(f"B10 external SVG <image href=...> found in {rel}")
        if _EXT_FORM_ACTION_RE.search(text):
            errors.append(f"B10 external <form action=...> found in {rel}")
        for m in _META_TAG_RE.finditer(text):
            if _META_REFRESH_RE.search(m.group(0)):
                errors.append(f"B10 meta http-equiv=refresh found in {rel}")
                break
        for m in _CSS_IMPORT_RE.finditer(text):
            u_imp = m.group(1).strip().strip("\"'").strip()
            if u_imp.lower().startswith(("http://", "https://", "//")):
                errors.append(f"B10 external CSS @import found in {rel}: {u_imp[:80]}")
        for m in _SRCSET_RE.finditer(text):
            raw_srcset = next(g for g in m.groups() if g is not None)
            for cand in raw_srcset.split(","):
                u = cand.strip().split()[0] if cand.strip() else ""
                if u.lower().startswith(("http://", "https://", "//")):
                    errors.append(f"B10 external srcset URL found in {rel}: {u[:80]}")
                    break
        for m in _CSS_URL_RE.finditer(text):
            u = m.group(1).strip().strip("\"'").strip()
            if u.lower().startswith(("http://", "https://", "//")):
                errors.append(f"B10 external CSS url() found in {rel}: {u[:80]}")

        visible_html = _SCRIPT_STRIP_RE.sub("", text)
        bad_m = _BAD_RENDER_RE.search(visible_html)
        if bad_m:
            errors.append(f"B10 suspicious template artifact '{bad_m.group(0)}' in {rel}")

        # Parse every #report JSON script explicitly (parse_constant rejects NaN/Infinity).
        report_scripts = [
            m for m in _SCRIPT_TAG_RE.finditer(text)
            if _ID_REPORT_RE.search(m.group(1)) and _TYPE_JSON_RE.search(m.group(1))
        ]
        is_issue_page = rel == "index.html" or (rel.startswith("issues/") and rel.endswith("/index.html"))
        if is_issue_page and not report_scripts:
            if not _SCRIPT_REPORT_RE.search(text):
                errors.append(f"B10 missing inline <script id='report'> in {rel}")
        for m in report_scripts:
            raw_json = m.group(2)
            try:
                parsed = _loads_strict(raw_json)
                if is_issue_page and (not isinstance(parsed, dict) or "blocks" not in parsed):
                    errors.append(f"B10 invalid #report JSON structure in {rel}")
            except ValueError as exc:
                errors.append(f"B10 #report JSON parse failed in {rel}: {str(exc)[:160]}")

        # Verify local relative href/src targets exist and stay inside root
        for pat, attr in ((_HREF_RE, "href"), (_SRC_RE, "src")):
            for m in pat.finditer(text):
                target = next(g for g in m.groups() if g is not None).strip()
                if target.lower().startswith("data:text/html"):
                    errors.append(f"B10 data:text/html {attr} found in {rel}")
                    continue
                if target.startswith("//"):
                    errors.append(f"B10 protocol-relative external {attr}='{target[:80]}' in {rel}")
                    continue
                if not target or target.startswith(("#", "http://", "https://", "mailto:", "data:", "file:")):
                    continue
                if target.lower().startswith("javascript:"):
                    errors.append(f"B10 javascript: URL in {attr} in {rel}")
                    continue
                clean = target.split("#", 1)[0].split("?", 1)[0]
                if not clean:
                    continue
                resolved = (hf.parent / clean).resolve() if not clean.startswith("/") else (root / clean.lstrip("/")).resolve()
                if resolved.is_dir():
                    resolved = (resolved / "index.html").resolve()
                if resolved != root_resolved and root_resolved not in resolved.parents:
                    errors.append(f"B10 local {attr}='{target}' escapes site root in {rel}")
                    continue
                if not resolved.exists():
                    errors.append(f"B10 broken local {attr}='{target}' in {rel}")

    return errors
