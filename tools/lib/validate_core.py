"""Schema, consistency, zero-tolerance numeric, wording, coverage, and HTML site validators."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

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
_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_SCRIPT_REPORT_RE = re.compile(r'<script[^>]*type="application/json"[^>]*id="report"[^>]*>(.*?)</script>', re.S | re.I)
_EXT_SCRIPT_RE = re.compile(r'<script[^>]+src=["\']https?://', re.I)
_EXT_LINK_RE = re.compile(r'<link[^>]+href=["\']https?://', re.I)
_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.I)
_SRC_RE = re.compile(r'src=["\']([^"\']+)["\']', re.I)
_BAD_RENDER_RE = re.compile(r"(\{\{|\}\}|(?<!\w)undefined(?!\w)|(?<!\w)NaN(?!\w))")


def _load_schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(TZ_SHANGHAI) if dt.tzinfo else dt.replace(tzinfo=TZ_SHANGHAI)
    except ValueError:
        return None


def validate_data(data: dict[str, Any], *, strict_schema: bool = True) -> list[str]:
    """Validate data.json (A-group assertions). Returns list of error strings."""
    errors: list[str] = []
    if strict_schema:
        try:
            jsonschema.validate(instance=data, schema=_load_schema("data.schema.json"))
        except jsonschema.ValidationError as exc:
            errors.append(f"A0 schema: {exc.message}")
            return errors

    meta = data["meta"]
    issue_date = meta["issue_date"]
    edition = meta["edition"]
    if meta["issue_id"] != f"{issue_date}.{edition}":
        errors.append("A1 issue_id mismatch with issue_date.edition")

    gen_dt = _parse_iso(meta.get("generated_at"))
    now_dt = datetime.now(TZ_SHANGHAI)
    if gen_dt and gen_dt > now_dt + timedelta(hours=1):
        errors.append(f"A9 generated_at in the future: {meta.get('generated_at')}")

    win_from = _parse_iso((meta.get("window") or {}).get("from"))
    win_to = _parse_iso((meta.get("window") or {}).get("to"))
    if win_from and win_to and not (win_from < win_to):
        errors.append("A9 window.from must be < window.to")

    indices = (data.get("a_share") or {}).get("indices") or []
    codes = {x.get("code") for x in indices}
    if meta.get("data_status") == "ok" and len(indices) != 5:
        errors.append(f"A2 expected 5 indices when data_status=ok, got {len(indices)}")
    if meta.get("data_status") == "ok" and codes != set(A_SHARE_INDEX_CODES):
        errors.append(f"A2 index code set mismatch: {codes}")
    for row in indices:
        val = row.get("value")
        chg_pct = row.get("chg_pct")
        if val is not None and val <= 0:
            errors.append(f"A2 index {row.get('code')} value must be > 0, got {val}")
        if chg_pct is not None and abs(chg_pct) > 25:
            errors.append(f"A2 index {row.get('code')} |chg_pct| > 25: {chg_pct}")
        if row.get("amount_yi") is not None and row["amount_yi"] < 0:
            errors.append(f"A2 index {row.get('code')} negative amount_yi: {row['amount_yi']}")
        asof_dt = _parse_iso(row.get("asof"))
        if gen_dt and asof_dt and asof_dt > gen_dt + timedelta(seconds=60):
            errors.append(f"A9 index {row.get('code')} asof > generated_at+60s")

    turnover = (data.get("a_share") or {}).get("turnover") or {}
    t_total = turnover.get("total_yi")
    t_prev = turnover.get("prev_yi")
    t_chg = turnover.get("chg_pct")
    if t_total is not None and t_total <= 0:
        errors.append(f"A3 turnover.total_yi must be > 0, got {t_total}")
    if t_total is not None and t_prev not in (None, 0) and t_chg is not None:
        expected = (t_total / t_prev - 1.0) * 100.0
        if abs(t_chg - expected) > 0.2:
            errors.append(f"A3 turnover chg_pct mismatch: {t_chg} vs {expected:.2f}")

    breadth = (data.get("a_share") or {}).get("breadth") or {}
    b_up, b_dn, b_fl = breadth.get("up"), breadth.get("down"), breadth.get("flat")
    if None not in (b_up, b_dn, b_fl):
        bsum = b_up + b_dn + b_fl
        b_tot = breadth.get("total_stocks")
        if b_tot is not None and bsum > b_tot:
            errors.append(f"A4 breadth sum {bsum} > total_stocks {b_tot}")
        if bsum < 4000 and meta.get("data_status") == "ok":
            errors.append(f"A4 breadth sum {bsum} < 4000 when data_status=ok")

    sentiment = (data.get("a_share") or {}).get("sentiment") or {}
    sr = sentiment.get("seal_rate_pct")
    lu = sentiment.get("limit_up_count")
    lb = sentiment.get("limit_broken")
    if None not in (sr, lu, lb) and (lu + lb) > 0:
        exp_sr = lu / (lu + lb) * 100.0
        if abs(sr - exp_sr) > 1.0:
            errors.append(f"A5 seal_rate_pct mismatch: {sr} vs {exp_sr:.1f}")

    overview = data.get("overview") or {}
    if indices:
        lead = overview.get("lead_index") or {}
        first = next((x for x in indices if x.get("code") == "000001"), indices[0])
        if lead.get("value") is not None and first.get("value") is not None:
            if abs(float(lead["value"]) - float(first["value"])) > 0.01:
                errors.append(f"A6 overview.lead_index.value mismatch: {lead['value']} vs {first['value']}")
        if lead.get("chg_pct") is not None and first.get("chg_pct") is not None:
            if abs(float(lead["chg_pct"]) - float(first["chg_pct"])) > 0.01:
                errors.append(f"A6 overview.lead_index.chg_pct mismatch: {lead['chg_pct']} vs {first['chg_pct']}")
    if overview.get("turnover_total_yi") is not None and t_total is not None:
        if abs(float(overview["turnover_total_yi"]) - float(t_total)) > 0.01:
            errors.append("A6 overview.turnover_total_yi mismatch")

    capital = (data.get("a_share") or {}).get("capital") or {}
    if capital.get("north_status") == "unavailable" and capital.get("north_net_yi") is not None:
        errors.append("A7 north_status=unavailable requires north_net_yi=null")
    if capital.get("north_available") is False and capital.get("north_net_yi") is not None:
        errors.append("A7 north_available=false requires north_net_yi=null")
    if capital.get("north_status") == "ok" and capital.get("north_net_yi") is None:
        errors.append("A7 north_status=ok requires non-null north_net_yi")

    # News counts & unique ids & HH:MM check
    news = data.get("news") or {}
    counts = news.get("counts") or {}
    seen_ids: set[str] = set()
    for cat in NEWS_CATEGORIES:
        items = news.get(cat) or []
        if counts.get(cat) != len(items):
            errors.append(f"A10 news.counts[{cat}]={counts.get(cat)} != len={len(items)}")
        for item in items:
            nid = item.get("id")
            if nid in seen_ids:
                errors.append(f"A11 duplicate news id: {nid}")
            seen_ids.add(nid)
            pub = item.get("published_at") or ""
            tm = item.get("time") or ""
            if len(pub) >= 16 and tm and pub[11:16] != tm:
                # Day-level rows carry no real clock time: a MM-DD display is valid
                # (we never fake 00:00 for date-only announcements).
                day_level_ok = pub[11:16] == "00:00" and tm == pub[5:10]
                if not day_level_ok:
                    errors.append(f"A11 news {nid} time {tm} != published_at HH:MM {pub[11:16]}")

    if meta.get("data_status") == "ok":
        prov = meta.get("provenance") or {}
        for k, v in prov.items():
            if isinstance(v, dict) and v.get("status") in ("stale", "unavailable"):
                errors.append(f"A12 data_status=ok but provenance[{k}]={v.get('status')}")

    prev_issue = (data.get("archive") or {}).get("prev_issue")
    if isinstance(prev_issue, dict) and prev_issue.get("issue_id") == meta["issue_id"]:
        errors.append("A13 archive.prev_issue equals current issue_id")

    return errors


def _parse_display_number(display: str) -> float | None:
    if not display or display.strip() in ("—", "-", "暂缺", "N/A"):
        return None
    m = _NUM_RE.search(display.replace(",", ""))
    if not m:
        return None
    val = float(m.group(0))
    if "万亿" in display:
        val *= 10000.0
    return val


def validate_report(report: dict[str, Any], data: dict[str, Any] | None = None) -> list[str]:
    """Validate report.json (B-group assertions: schema, coverage, numeric zero-tolerance, wording, disclaimer)."""
    errors: list[str] = []
    try:
        jsonschema.validate(instance=report, schema=_load_schema("report.schema.json"))
    except jsonschema.ValidationError as exc:
        errors.append(f"B0 schema: {exc.message}")
        return errors

    rmeta = report["meta"]
    blocks = report.get("blocks") or []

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
        return errors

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
    if dmeta["edition"] == "evening":
        req = {"overview", "news_group", "archive_nav"}
    elif dmeta["edition"] == "morning":
        req = {"overview", "news_group", "archive_nav"}
    else:
        req = {"news_group", "archive_nav"}
    if not req.issubset(present):
        errors.append(f"B3 missing required blocks for {dmeta['edition']}: {sorted(req - present)}")

    # B4 + B5: ref resolution & numeric zero-tolerance round-trip
    for b in blocks:
        for ref in b.get("source_refs") or []:
            ok, _ = resolve_ref(data, ref)
            if not ok:
                errors.append(f"B4 unresolved source_ref: {ref} in {b['id']}")
        if b["type"] == "overview":
            for cell in b.get("cells") or []:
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
                elif isinstance(val, (int, float)):
                    parsed = _parse_display_number(disp)
                    if parsed is None:
                        errors.append(f"B5 cannot parse numeric display '{disp}' for {ref}={val}")
                    else:
                        tol = 0.01 if "万亿" not in disp else 50.0  # 1.12万亿 vs 11200亿 rounding
                        if abs(parsed - float(val)) > tol:
                            errors.append(f"B5 numeric mismatch at {ref}: display={disp} ({parsed}) vs data={val}")

    # B6: exact news coverage & no invented news
    data_news_ids: set[str] = set()
    data_news_pairs: set[tuple[str, str, str]] = set()
    for cat in NEWS_CATEGORIES:
        for n in (data.get("news") or {}).get(cat) or []:
            if n.get("id"):
                data_news_ids.add(n["id"])
            data_news_pairs.add((cat, str(n.get("title", "")), str(n.get("source", ""))))

    report_news_ids: list[str] = []
    for b in blocks:
        if b["type"] == "news_group":
            cat = b.get("category")
            for item in b.get("items") or []:
                if item.get("id"):
                    report_news_ids.append(item["id"])
                pair = (cat, str(item.get("title", "")), str(item.get("source", "")))
                if pair not in data_news_pairs:
                    errors.append(f"B6 invented or modified news item: {pair}")

    if data_news_ids and set(report_news_ids) != data_news_ids:
        missing = sorted(data_news_ids - set(report_news_ids))
        extra = sorted(set(report_news_ids) - data_news_ids)
        errors.append(f"B6 news coverage mismatch: missing={missing[:5]} extra={extra[:5]}")
    if len(report_news_ids) != len(set(report_news_ids)):
        errors.append("B6 duplicate news id in report")

    return errors


def validate_site(site_dir: str | Path) -> list[str]:
    """Validate rendered public/ directory (B10: inline JSON, zero external scripts/CSS, links exist, no undefined/NaN)."""
    root = Path(site_dir)
    errors: list[str] = []
    if not (root / "index.html").is_file():
        return [f"B10 missing {root / 'index.html'}"]
    if not (root / ".nojekyll").is_file():
        errors.append("B10 missing public/.nojekyll")

    html_files = sorted(root.rglob("*.html"))
    for hf in html_files:
        text = hf.read_text(encoding="utf-8")
        rel = hf.relative_to(root).as_posix()
        if _EXT_SCRIPT_RE.search(text):
            errors.append(f"B10 external <script src=http...> found in {rel}")
        if _EXT_LINK_RE.search(text):
            errors.append(f"B10 external <link href=http...> found in {rel}")
        bad_m = _BAD_RENDER_RE.search(re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.S | re.I))
        if bad_m:
            errors.append(f"B10 suspicious template artifact '{bad_m.group(0)}' in {rel}")

        if rel == "index.html" or (rel.startswith("issues/") and rel.endswith("/index.html")):
            m = _SCRIPT_REPORT_RE.search(text)
            if not m:
                errors.append(f"B10 missing inline <script id='report'> in {rel}")
            else:
                try:
                    parsed = json.loads(m.group(1))
                    if not isinstance(parsed, dict) or "blocks" not in parsed:
                        errors.append(f"B10 invalid #report JSON structure in {rel}")
                except json.JSONDecodeError as exc:
                    errors.append(f"B10 #report JSON parse failed in {rel}: {exc}")

        # Verify local relative href/src targets exist (skip http, #, mailto, data:, file:)
        for pat, attr in ((_HREF_RE, "href"), (_SRC_RE, "src")):
            for m in pat.finditer(text):
                target = m.group(1).strip()
                if not target or target.startswith(("#", "http://", "https://", "mailto:", "data:", "javascript:", "file:")):
                    continue
                clean = target.split("#", 1)[0].split("?", 1)[0]
                if not clean:
                    continue
                resolved = (hf.parent / clean).resolve() if not clean.startswith("/") else (root / clean.lstrip("/")).resolve()
                if resolved.is_dir():
                    resolved = resolved / "index.html"
                if not resolved.exists():
                    errors.append(f"B10 broken local {attr}='{target}' in {rel}")

    return errors
