"""Deterministic report builder and Jinja2 static site renderer."""
from __future__ import annotations

import argparse
import hashlib
import html as _html
import json
import math
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_archive_index import build_archive_index, prune_archive
from tools.lib.config import load_config
from tools.lib.constants import (
    DEMO_DISCLAIMER,
    DISCLAIMER_TEXT,
    EDITION_LABELS,
    EXIT_OK,
    EXIT_VALIDATE_FAIL,
    NEWS_CATEGORIES,
    NEWS_CATEGORY_LABELS,
    TZ_SHANGHAI,
)
from tools.lib.io_utils import atomic_write, atomic_write_json, compute_data_hash
from tools.lib.recent_news import build_recent_news_items, scan_issue_entries
from tools.lib.validate_core import validate_data, validate_report


from tools.lib.title_clean import _unescape_text, clean_news_title


def _build_overview_indices(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Overview table: A-share overview (上证/科创综指/创业板) + S&P500, Nasdaq, SOX, Nikkei225, KOSPI."""
    a_list = (data.get("a_share") or {}).get("indices") or []
    a_by_code = {i.get("code"): i for i in a_list if isinstance(i, dict)}
    chosen: list[dict[str, Any]] = []
    used_ids: set[int] = set()
    for code in ("000001", "000680", "399006"):
        row = a_by_code.get(code)
        if row is not None and id(row) not in used_ids:
            chosen.append({
                "name": row.get("name") or code,
                "code": row.get("code") or code,
                "value": row.get("value"),
                "chg_pct": row.get("chg_pct"),
                "amount_yi": row.get("amount_yi"),
                "market": "a",
            })
            used_ids.add(id(row))
    if not chosen:
        for row in a_list[:3]:
            if isinstance(row, dict):
                chosen.append({
                    "name": row.get("name"), "code": row.get("code"),
                    "value": row.get("value"), "chg_pct": row.get("chg_pct"),
                    "amount_yi": row.get("amount_yi"), "market": "a",
                })

    us_list = ((data.get("us") or {}).get("indices") or [])
    us_by_code = {u.get("code"): u for u in us_list if isinstance(u, dict)}
    for code, label in (("GSPC", "标普500"), ("IXIC", "纳斯达克"), ("SOX", "费城半导体")):
        u = us_by_code.get(code) or {}
        chosen.append({
            "name": u.get("name") or label,
            "code": code,
            "value": u.get("value"),
            "chg_pct": u.get("chg_pct"),
            "amount_yi": None,
            "market": "os",
        })
    jp = data.get("jpkr") or {}
    chosen.append({
        "name": "日经225",
        "code": "N225",
        "value": jp.get("nikkei225"),
        "chg_pct": jp.get("nikkei_chg_pct"),
        "amount_yi": None,
        "market": "os",
    })
    chosen.append({
        "name": "KOSPI",
        "code": "KS11",
        "value": jp.get("kospi"),
        "chg_pct": jp.get("kospi_chg_pct"),
        "amount_yi": None,
        "market": "os",
    })
    return chosen


def _finite_num(val: Any) -> float | None:
    """Return float(val) only for finite, non-bool int/float values; otherwise None."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        num = float(val)
    except (OverflowError, TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _int_bp(val: Any) -> int | None:
    """Integer-valued bp count (int or integral float); None for bool/NaN/2.5/'3'/None."""
    num = _finite_num(val)
    if num is None or not num.is_integer():
        return None
    return int(num)


def _replace_nonfinite(obj: Any) -> Any:
    """Recursively replace non-finite float values with None so JSON allow_nan=False never fails."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _replace_nonfinite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_replace_nonfinite(v) for v in obj]
    return obj


def _north_turnover_yi(data: dict[str, Any]) -> float | None:
    """北向成交额（非净买入）：优先 overview.capital，回退 a_share.capital 同名字段；缺失不补 0。"""
    ov_cap = ((data.get("overview") or {}).get("capital") or {})
    as_cap = ((data.get("a_share") or {}).get("capital") or {})
    for raw in (ov_cap.get("north_turnover_yi"), as_cap.get("north_turnover_yi")):
        num = _finite_num(raw)
        if num is not None:
            return num
    return None


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for inline <script type='application/json'> embedding."""
    return (
        json.dumps(obj, ensure_ascii=False, allow_nan=False)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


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


def _safe_model_name(val: Any) -> str:
    s = str(val or "")
    return s if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", s) else ""


def build_news_rank_fail(data: dict[str, Any]) -> dict[str, Any]:
    """View-only failure flag + sanitized concise reason for the 近期要闻 banner.

    Never exposes raw error text, stack traces or secrets; ``reason`` is a short
    whitelisted token (e.g. ``missing_api_key``, ``http_503``, ``timeout``).
    """
    nr = data.get("news_rank")
    if not isinstance(nr, dict):
        return {"failed": False, "reason": "", "model": ""}
    model = _safe_model_name(nr.get("model"))
    if nr.get("status") == "disabled" or nr.get("mode") == "disabled":
        return {"failed": False, "reason": "", "model": model}
    llm_avail = nr.get("llm_available")
    failed = nr.get("mode") == "failed" or nr.get("status") == "error" or (llm_avail is not None and not llm_avail)
    if not failed:
        return {"failed": False, "reason": "", "model": model}
    raw_reason = str(nr.get("fallback_reason") or "")
    # Strict snake_case/http_NNN code allowlist: arbitrary text (secrets, HTML,
    # stack traces) can never pass through to the page.
    reason = raw_reason if re.fullmatch(r"[a-z][a-z0-9_]{0,39}", raw_reason) else "llm_error"
    return {"failed": True, "reason": reason, "model": model}


def _parse_rank(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    if isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 1:
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if s.isascii() and s.isdigit() and int(s) >= 1:
            return int(s)
    return None


def build_news_rank_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return news_rank items enriched with a representative original-article ``url`` (or None).

    Resolves ``item.ids`` against fetched news items (first id carrying a real http(s) URL,
    preferring the item's primary source when multiple candidates exist). Never fabricates
    URLs and never mutates the input data (so persisted content_hash stays intact).
    """
    nr = data.get("news_rank")
    if not isinstance(nr, dict) or not isinstance(nr.get("items"), list):
        return []
    by_id: dict[str, dict[str, Any]] = {}
    for _cat in NEWS_CATEGORIES:
        for _n in (data.get("news") or {}).get(_cat) or []:
            if isinstance(_n, dict) and _n.get("id"):
                by_id[str(_n["id"])] = _n

    out: list[dict[str, Any]] = []
    for raw in nr["items"]:
        if not isinstance(raw, dict):
            continue
        it = dict(raw)
        sources = it.get("sources") or []
        primary_src = sources[0] if sources and isinstance(sources[0], str) else None
        cands = [
            by_id[str(nid)]
            for nid in (it.get("ids") or [])
            if str(nid) in by_id and _is_http_url(by_id[str(nid)].get("url"))
        ]
        chosen_url = None
        if cands:
            match = next((n for n in cands if primary_src and n.get("source") == primary_src), None)
            chosen_url = (match or cands[0])["url"].strip()
        elif _is_http_url(it.get("url")):
            chosen_url = it["url"].strip()
        it["url"] = chosen_url if _is_http_url(chosen_url) else None
        out.append(it)

    # Sort known ranks first (None/invalid ranks last in original order), then
    # normalize rank to sequential ints so templates never compare None.
    indexed = list(enumerate(out))
    indexed.sort(
        key=lambda pair: (
            _parse_rank(pair[1].get("rank")) is None,
            _parse_rank(pair[1].get("rank")) or 0,
            pair[0],
        )
    )
    sorted_items = [it for _, it in indexed]
    for seq, it in enumerate(sorted_items, start=1):
        it["rank"] = seq
    return sorted_items


def _north_turnover_date(data: dict[str, Any]) -> str | None:
    ov_cap = ((data.get("overview") or {}).get("capital") or {})
    as_cap = ((data.get("a_share") or {}).get("capital") or {})
    for raw in (ov_cap.get("north_turnover_date"), as_cap.get("north_turnover_date")):
        if isinstance(raw, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            return raw
    return None


def _compute_off_weekdays(data: dict[str, Any]) -> list[str]:
    """Mon-Fri non-trading days for issue year + next year and Shanghai now year + next year."""
    years: set[int] = set()
    try:
        iy = int(str((data.get("meta") or {}).get("issue_date") or "")[:4])
        if iy > 0:
            years.update({iy, iy + 1})
    except ValueError:
        pass
    sh_now = datetime.now(TZ_SHANGHAI).date()
    years.update({sh_now.year, sh_now.year + 1})

    off: set[str] = set()
    try:
        from tools.lib.calendar_gate import load_calendar

        cal = load_calendar(refresh=False)
        for y in sorted(years):
            d = date(y, 1, 1)
            end = date(y, 12, 31)
            while d <= end:
                if d.weekday() < 5 and not cal.is_trading_day(d):
                    off.add(d.isoformat())
                d += timedelta(days=1)
    except Exception:
        pass

    try:
        hol_path = ROOT / "config" / "holidays_cn.json"
        if hol_path.is_file():
            raw = json.loads(hol_path.read_text(encoding="utf-8"))
            ycfg = raw.get("years") or {}
            for y in sorted(years):
                for s in (ycfg.get(str(y)) or {}).get("off_weekdays") or []:
                    if isinstance(s, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
                        off.add(s)
    except Exception:
        pass
    return sorted(off)


def _fmt_turnover(val: float | None) -> str:
    num = _finite_num(val)
    if num is None:
        return "—"
    if abs(num) >= 10000:
        return f"{num / 10000.0:.2f}万亿"
    return f"{num:.1f}亿"


def _fmt_num(val: float | int | None, digits: int = 2) -> str:
    num = _finite_num(val)
    return f"{num:.{digits}f}" if num is not None else "—"


def _fmt_pct(val: float | None) -> str:
    num = _finite_num(val)
    return f"{num:+.2f}%" if num is not None else "—"


def _tone(val: float | None) -> str:
    num = _finite_num(val)
    if num is None:
        return "flat"
    return "up" if num > 0 else ("down" if num < 0 else "flat")


def build_report_from_data(data: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Deterministically generate a schema-compliant report.json from data.json (no banned words, zero invented facts)."""
    meta = data["meta"]
    try:
        dhash = compute_data_hash(data)
    except ValueError:
        dhash = compute_data_hash(_replace_nonfinite(data))
    is_demo = bool(meta.get("label") and "DEMO" in str(meta.get("label")))
    disc = DEMO_DISCLAIMER if is_demo else DISCLAIMER_TEXT

    ov = data["overview"]
    lead = ov.get("lead_index") or {}
    br = ov.get("breadth") or {}
    cap = ov.get("capital") or {}
    sm = ov.get("sentiment") or {}

    indices = (data.get("a_share") or {}).get("indices") or []
    sectors = (data.get("a_share") or {}).get("sectors") or []
    watch_names = set((cfg.get("watchlist") or {}).get("sectors") or [])

    if _finite_num(lead.get("value")) is not None:
        title = f"{lead.get('name', '上证指数')}{_fmt_pct(lead.get('chg_pct'))}"
    else:
        title = f"{meta['issue_date']} {EDITION_LABELS[meta['edition']]}"
    if sectors and sectors[0].get("name"):
        cand = f"{sectors[0]['name']}领涨，{lead.get('name', '上证')}{_fmt_pct(lead.get('chg_pct'))}"
        if len(cand) <= 22:
            title = cand
    title = title[:22]

    dek_parts = [f"{lead.get('name', '上证指数')}{_fmt_num(lead.get('value'))}点（{_fmt_pct(lead.get('chg_pct'))}）"]
    if _finite_num(ov.get("turnover_total_yi")) is not None:
        dek_parts.append(f"两市成交{_fmt_turnover(ov['turnover_total_yi'])}")
    if _finite_num(br.get("up")) is not None and _finite_num(br.get("down")) is not None:
        dek_parts.append(f"涨{br['up']}跌{br['down']}")
    dek = "，".join(dek_parts) + "。"

    lede_parts = []
    if _finite_num(lead.get("value")) is not None:
        lede_parts.append(f"{lead.get('name', '上证指数')}报 {_fmt_num(lead.get('value'))} 点，涨跌幅 {_fmt_pct(lead.get('chg_pct'))}。")
    if _finite_num(ov.get("turnover_total_yi")) is not None:
        lede_parts.append(f"沪深两市成交额合计 {_fmt_turnover(ov['turnover_total_yi'])}（不含北交所）。")
    if _finite_num(br.get("up")) is not None and _finite_num(br.get("down")) is not None:
        lede_parts.append(f"全市场上涨 {br['up']} 家、下跌 {br['down']} 家，涨停 {br.get('limit_up') if _finite_num(br.get('limit_up')) is not None else '—'} 家。")
    main_net = _finite_num(cap.get("main_net_yi"))
    if main_net is not None:
        as_cap_src = (((data.get("a_share") or {}).get("capital") or {}).get("main_net_source"))
        caliber_tag = "（腾讯口径）" if as_cap_src == "tencent" else ""
        lede_parts.append(f"主力资金净额{caliber_tag} {main_net:+.1f} 亿，北向单日净买额暂停披露。")
    lede = "".join(lede_parts) or "本期盘面数据待补齐，缺失字段均标记为 —。"

    clues = []
    if sectors:
        s0 = sectors[0]
        clues.append(f"板块涨幅居前：{s0['name']} {_fmt_pct(s0.get('chg_pct'))}，领涨 {s0.get('leader_name') or '—'}。")
    if _finite_num(ov.get("turnover_total_yi")) is not None:
        clues.append(f"两市成交 {_fmt_turnover(ov['turnover_total_yi'])}，后续量能变化待观察。")
    us = data.get("us") if isinstance(data.get("us"), dict) else {}
    bf = (us.get("bond_fx") or {}) if isinstance(us, dict) else {}
    us10y_pct = _finite_num(bf.get("us10y_pct")) if isinstance(bf, dict) else None
    if us10y_pct is not None:
        bp = _int_bp(bf.get("us10y_bp"))
        if bp is not None:
            clues.append(f"美债10Y 收益率 {us10y_pct:.2f}%（{bp:+d}bp），海外利率波动需跟踪。")
        else:
            clues.append(f"美债10Y 收益率 {us10y_pct:.2f}%，海外利率波动需跟踪。")
    while len(clues) < 3:
        # Never fall back to ops/degrade boilerplate; use a real, observable market line.
        clues.append(f"当日行业涨跌分化，关注 {sectors[0]['name'] if sectors else '核心板块'} 与量能的后续配合。")
    clues = clues[:3]

    north_yi = _north_turnover_yi(data)
    money_effect = _finite_num(sm.get("money_effect_pct"))
    cells = [
        {"label": lead.get("name", "上证指数"), "display": _fmt_num(lead.get("value")), "delta_display": _fmt_pct(lead.get("chg_pct")), "tone": _tone(lead.get("chg_pct")), "ref": "overview.lead_index.value"},
        {"label": "两市成交", "display": _fmt_turnover(ov.get("turnover_total_yi")), "delta_display": _fmt_pct(ov.get("turnover_chg_pct")) if _finite_num(ov.get("turnover_chg_pct")) is not None else None, "tone": _tone(ov.get("turnover_chg_pct")), "ref": "overview.turnover_total_yi"},
        {"label": "涨跌家数", "display": f"{br['up']} / {br['down']}" if (_finite_num(br.get("up")) is not None and _finite_num(br.get("down")) is not None) else "—", "delta_display": f"涨停{br['limit_up']}" if _finite_num(br.get("limit_up")) is not None else None, "tone": "neutral", "ref": "overview.breadth.up"},
        {"label": "北向成交额", "display": f"{north_yi:.1f}亿" if north_yi is not None else "—", "delta_display": "成交额（非净买入）", "tone": "neutral", "ref": None},
        {"label": "赚钱效应", "display": f"{money_effect:.1f}%" if money_effect is not None else "—", "delta_display": f"最高{sm['max_streak']}板" if _finite_num(sm.get("max_streak")) is not None else None, "tone": "neutral", "ref": "overview.sentiment.money_effect_pct"},
    ]

    blocks: list[dict[str, Any]] = [
        {
            "type": "overview",
            "id": "b_overview",
            "heading": "盘面总览",
            "source_refs": ["overview"],
            "cells": cells,
            "lede": lede,
            "clues": clues,
        },
        {
            "type": "watchlist",
            "id": "b_watchlist",
            "heading": "我的关注",
            "source_refs": ["watchlist_sectors"],
            "items": [
                {
                    "sector_id": w["id"],
                    "name": w["name"],
                    "display_chg": _fmt_pct(w.get("chg_pct")),
                    "leader": f"{w['leader_name']} {_fmt_pct(w.get('leader_chg_pct'))}" if w.get("leader_name") else None,
                    "badge": "★关注",
                    "ref": f"watchlist_sectors[{i}]",
                }
                for i, w in enumerate(data.get("watchlist_sectors") or [])
            ],
        },
    ]

    if data.get("mainlines"):
        blocks.append(
            {
                "type": "mainlines",
                "id": "b_mainlines",
                "heading": "动态主线",
                "source_refs": ["mainlines"],
                "edit_note": "主线按板块涨跌幅与关注配置排序，仅提示观察顺序，不构成建议。",
                "items": [
                    {
                        "rank": m["rank"],
                        "name": m["name"],
                        "display_chg": _fmt_pct(m.get("chg_pct")),
                        "leaders": m.get("leaders") or [],
                        "note": None,
                        "news_ids": m.get("news_ids") or [],
                        "tags": m.get("tags") or [],
                        "is_watch": any(t in watch_names for t in (m.get("tags") or [])) or m["name"] in watch_names,
                    }
                    for m in data["mainlines"]
                ],
            }
        )

    # 04 Full news list (all 4 categories, zero dropped)
    for cat in NEWS_CATEGORIES:
        raw_items = (data.get("news") or {}).get(cat) or []
        block_items = []
        for n in raw_items:
            tags = list(n.get("tags") or [])
            has_watch = any(t in watch_names for t in tags)
            time_disp = n.get("time") or ""
            if (n.get("date_offset") or 0) < 0 and "-" not in time_disp[:5]:
                time_disp = f"{time_disp}（前一日）"
            block_items.append(
                {
                    "id": n.get("id"),
                    "title": n["title"],
                    "source": n["source"],
                    "time": time_disp,
                    "note": n.get("note"),
                    "tags": tags,
                    "url": n.get("url") if _is_http_url(n.get("url")) else None,
                    "badge": "★关注" if has_watch else None,
                    "tier": "lead" if n.get("importance") == 1 else "normal",
                }
            )
        blocks.append(
            {
                "type": "news_group",
                "id": f"b_news_{cat}",
                "heading": NEWS_CATEGORY_LABELS[cat],
                "category": cat,
                "source_refs": [f"news.{cat}"],
                "total": len(block_items),
                "items": block_items,
            }
        )

    # 05 Overseas markets & mapping
    if data.get("us"):
        blocks.append(
            {
                "type": "markets",
                "id": "b_markets_us",
                "heading": "美股与美债汇率",
                "region": "us",
                "source_refs": ["us"],
                "items": [
                    {
                        "name": u["name"],
                        "display_value": _fmt_num(u.get("value")),
                        "display_chg": _fmt_pct(u.get("chg_pct")),
                        "tone": _tone(u.get("chg_pct")),
                    }
                    for u in (data["us"].get("indices") or [])
                ],
            }
        )
    if data.get("jpkr"):
        jp = data["jpkr"]
        blocks.append(
            {
                "type": "markets",
                "id": "b_markets_jp",
                "heading": "日韩收盘",
                "region": "jp",
                "source_refs": ["jpkr"],
                "items": [
                    {"name": "日经225", "display_value": _fmt_num(jp.get("nikkei225")), "display_chg": _fmt_pct(jp.get("nikkei_chg_pct")), "tone": _tone(jp.get("nikkei_chg_pct"))},
                    {"name": "KOSPI", "display_value": _fmt_num(jp.get("kospi")), "display_chg": _fmt_pct(jp.get("kospi_chg_pct")), "tone": _tone(jp.get("kospi_chg_pct"))},
                ],
            }
        )
    if data.get("mapping"):
        blocks.append(
            {
                "type": "mapping",
                "id": "b_mapping",
                "heading": "A股板块映射参考",
                "source_refs": ["mapping"],
                "items": [
                    {"from": m["from"], "to": m["to"], "direction": m["direction"], "note": m.get("note")}
                    for m in data["mapping"]
                ],
            }
        )

    blocks.append(
        {
            "type": "archive_nav",
            "id": "b_archive_nav",
            "heading": None,
            "source_refs": ["archive"],
            "prev": data.get("archive", {}).get("prev_issue"),
            "next": data.get("archive", {}).get("next_issue"),
            "archive_url": "archive/index.html",
        }
    )

    sections_present = list(dict.fromkeys(b["type"] for b in blocks))
    date_path = meta["issue_date"].replace("-", "/")
    return _replace_nonfinite({
        "schema_version": "1.0",
        "meta": {
            "issue_id": meta["issue_id"],
            "issue_date": meta["issue_date"],
            "weekday": meta["weekday"],
            "edition": meta["edition"],
            "slot": meta["slot"],
            "data_ref": f"data/fetched/{meta['issue_date'][:4]}/{meta['issue_date'][5:7]}/{meta['issue_date']}-{meta['edition']}.json",
            "data_hash": dhash,
            "title": title,
            "dek": dek,
            "published_at": meta["generated_at"],
            "sections_present": sections_present,
            "label": meta.get("label"),
            "disclaimer": disc,
        },
        "blocks": blocks,
    })


def _asset_sha256_prefix(fname: str) -> str:
    p = ROOT / "assets" / fname
    if not p.is_file():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()[:8]


def _extract_turnover_today_asof(data: dict[str, Any]) -> str | None:
    """Return HH:MM (Asia/Shanghai) matching when a_share.turnover.total_yi was captured."""
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    issue_date = str(meta.get("issue_date") or "").strip()
    prov = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    candidates = [
        (prov.get("a_share.turnover_prev") or {}).get("fetched_at"),
        (prov.get("a_share.indices") or {}).get("fetched_at"),
        meta.get("generated_at"),
    ]
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_SHANGHAI)
        else:
            dt = dt.astimezone(TZ_SHANGHAI)
        if issue_date and dt.date().isoformat() != issue_date:
            continue
        mins = dt.hour * 60 + dt.minute
        if 9 * 60 + 30 <= mins <= 15 * 60 + 5:
            return dt.strftime("%H:%M")
        if mins > 15 * 60 + 5:
            return "15:00"
    return None


def _build_turnover_baseline(data: dict[str, Any], public_dir: Path) -> dict[str, Any] | None:
    """Build same-origin static yesterday-turnover baseline (zero network calls)."""
    tv = ((data.get("a_share") or {}).get("turnover") or {}) if isinstance(data.get("a_share"), dict) else {}
    prev_date_s = str(tv.get("prev_date") or "").strip()
    if not prev_date_s:
        return None
    try:
        prev_day = date.fromisoformat(prev_date_s)
    except ValueError:
        return None

    def _pos_float(val: Any) -> float | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        f = float(val)
        return round(f, 1) if math.isfinite(f) and f > 0 else None

    full_yi = _pos_float(tv.get("yest_full_yi")) or _pos_float(tv.get("prev_yi"))
    today_yi = _pos_float(tv.get("today_yi")) or _pos_float(tv.get("total_yi"))
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    today_date = str(meta.get("issue_date") or "").strip() or None
    today_asof = _extract_turnover_today_asof(data)

    cum_yi: dict[str, float] = {}
    source = str(tv.get("prev_source") or "static_prev")
    try:
        from tools.sources.turnover import read_local_snapshot

        snap = read_local_snapshot(prev_day)
    except Exception:
        snap = None
    if isinstance(snap, dict):
        raw_cum = snap.get("cum_yi") or {}
        if isinstance(raw_cum, dict) and raw_cum:
            cum_yi = {str(k): round(float(v), 2) for k, v in sorted(raw_cum.items()) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0}
        if full_yi is None:
            full_yi = _pos_float(snap.get("total_yi"))
        if snap.get("source"):
            source = str(snap["source"])

    # Preserve an existing same-date curve when offline re-render lacks local cache.
    existing_path = public_dir / "data" / "turnover-baseline.json"
    if existing_path.is_file():
        try:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and existing.get("date") == prev_date_s:
            ex_cum = existing.get("cum_yi") if isinstance(existing.get("cum_yi"), dict) else {}
            if len(ex_cum) > len(cum_yi):
                cum_yi = {str(k): round(float(v), 2) for k, v in sorted(ex_cum.items()) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0}
                if existing.get("source"):
                    source = str(existing["source"])
            if full_yi is None:
                full_yi = _pos_float(existing.get("full_yi"))

    if full_yi is None and not cum_yi:
        return None
    return {
        "date": prev_date_s,
        "full_yi": full_yi,
        "source": source,
        "today_date": today_date,
        "today_yi": today_yi,
        "today_asof": today_asof,
        "cum_yi": cum_yi,
    }


def _copy_assets(public_dir: Path) -> None:
    src = ROOT / "assets"
    dst = public_dir / "assets"
    dst.mkdir(parents=True, exist_ok=True)
    for fname in ("app.css", "app.js"):
        s = src / fname
        if s.is_file():
            shutil.copy2(s, dst / fname)


def _compute_degraded_labels(data: dict[str, Any]) -> list[str]:
    """Reader-facing banner labels: only genuinely missing instruments.

    A source that fell back but returned complete rows (a_share.indices
    status=fallback with all 5 indices present) must NOT raise the banner.
    """
    meta = data.get("meta") or {}
    prov_all = meta.get("provenance") or {}
    labels: list[str] = []

    def _add_missing(name: str) -> None:
        if name and name not in labels:
            labels.append(name)

    a_rows = (data.get("a_share") or {}).get("indices") or []
    if not a_rows or any(r.get("value") is None for r in a_rows):
        _add_missing("A股指数")
    us = data.get("us") or {}
    for idx in us.get("indices") or []:
        if idx.get("value") is None:
            _add_missing(str(idx.get("name") or "海外指数"))
    bf = us.get("bond_fx") or {}
    if _finite_num(bf.get("us10y_pct")) is None:
        _add_missing("美债10Y")
    if bf.get("dxy") is None:
        _add_missing("美元指数")
    jpkr = data.get("jpkr") or {}
    if jpkr.get("kospi") is None:
        _add_missing("KOSPI")
    if jpkr.get("nikkei225") is None:
        _add_missing("日经225")
    feed_labels = {"news.flash": "快讯", "news.company": "公司公告"}
    for key, label in feed_labels.items():
        pv = prov_all.get(key) or {}
        if isinstance(pv, dict) and pv.get("status") in ("unavailable", "stale"):
            rows = (data.get("news") or {}).get(key.split(".")[-1]) or []
            if not rows:
                _add_missing(label)
    return labels


def render_site(
    *,
    data_path: Path,
    report_path: Path | None = None,
    public_dir: Path = ROOT / "public",
    content_dir: Path = ROOT / "content" / "issues",
    cfg: dict[str, Any] | None = None,
    set_latest: bool = True,
    prune: bool = False,
    apply_prune: bool = False,
    today: date | None = None,
    homepage_only: bool = False,
) -> tuple[int, Path]:
    config = cfg or load_config(ROOT / "config.yaml")
    data = json.loads(data_path.read_text(encoding="utf-8"))
    d_errs = validate_data(data)
    if d_errs:
        for e in d_errs:
            print(f"[FAIL] {e}", file=sys.stderr)
        return EXIT_VALIDATE_FAIL, public_dir

    data = _replace_nonfinite(data)

    if report_path and report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        report = build_report_from_data(data, config)

    r_errs = validate_report(report, data)
    if r_errs:
        for e in r_errs:
            print(f"[FAIL] {e}", file=sys.stderr)
        return EXIT_VALIDATE_FAIL, public_dir

    meta = data["meta"]
    dstr = meta["issue_date"]
    ed = meta["edition"]
    date_rel = dstr.replace("-", "/")

    # Save report.json to content/issues/
    c_target = content_dir / dstr[:4] / dstr[5:7] / f"{dstr}-{ed}.json"
    if not homepage_only:
        atomic_write_json(c_target, report)

    # Ensure public/ skeleton and assets
    public_dir.mkdir(parents=True, exist_ok=True)
    if not (public_dir / ".nojekyll").exists():
        atomic_write(public_dir / ".nojekyll", "")
    _copy_assets(public_dir)

    issue_dir = public_dir / "issues" / dstr[:4] / dstr[5:7] / dstr[8:10] / ed
    if not homepage_only:
        atomic_write_json(issue_dir / "data.json", data)
        atomic_write_json(issue_dir / "report.json", report)

    ref_day = today or date.fromisoformat(dstr)
    if prune and not homepage_only:
        prune_archive(
            public_dir,
            today=ref_day,
            retention_days=int(config["archive"]["retention_days"]),
            min_keep_issues=int(config["archive"].get("min_keep_issues", 8)),
            apply=apply_prune,
        )

    clean_titles: dict[str, str] = {}
    clean_notes: dict[str, str] = {}
    for _cat in NEWS_CATEGORIES:
        for _n in (data.get("news") or {}).get(_cat) or []:
            if not isinstance(_n, dict) or not _n.get("id"):
                continue
            _nid = str(_n["id"])
            _ct = clean_news_title(_n.get("title"), raw=_n.get("raw"), source=_n.get("source"))
            clean_titles[_nid] = _ct or str(_n.get("title") or "")
            if _n.get("note"):
                clean_notes[_nid] = _unescape_text(str(_n["note"]))

    wl_sectors = list((config.get("watchlist") or {}).get("sectors") or [])
    alias_rev = {}
    for sec, als in ((config.get("watchlist") or {}).get("alias") or {}).items():
        for a in als:
            alias_rev[a] = sec
    archive_json_path = public_dir / "archive" / "index.json"
    prev_archive_bytes = archive_json_path.read_bytes() if (homepage_only and archive_json_path.is_file()) else None
    archive_index = build_archive_index(
        public_dir,
        today=ref_day,
        retention_days=int(config["archive"]["retention_days"]),
        aliases=alias_rev,
        watchlist_sectors=wl_sectors,
        generated_at=(data.get("meta") or {}).get("generated_at"),
    )
    if prev_archive_bytes is not None:
        atomic_write(archive_json_path, prev_archive_bytes.decode("utf-8"))

    degraded_labels = _compute_degraded_labels(data)
    # Dynamic source dropdown: unique real news sources in this issue.
    news_sources: list[str] = []
    for _cat in ("policy", "macro", "company", "flash"):
        for _it in (data.get("news") or {}).get(_cat) or []:
            _s = str(_it.get("source") or "").strip()
            if _s and _s not in news_sources:
                news_sources.append(_s)
    ov_block = next((b for b in report["blocks"] if b["type"] == "overview"), {"lede": "", "clues": []})
    news_blocks = [b for b in report["blocks"] if b["type"] == "news_group"]
    filter_sectors = list(dict.fromkeys(wl_sectors + archive_index["sectors"]))[:8]

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "templates")),
        autoescape=select_autoescape(["html", "xml", "j2"]),
    )
    issue_tmpl = env.get_template("issue.html.j2")
    template_data = dict(data)
    # View-only 近期要闻 10-item sliding window across issues (persisted data.json/latest.json keep per-issue items).
    recent_items = build_recent_news_items(data, scan_issue_entries(public_dir))
    nr_raw = data.get("news_rank")
    if isinstance(nr_raw, dict):
        template_data["news_rank"] = dict(nr_raw, items=recent_items)
    elif recent_items:
        template_data["news_rank"] = {"items": recent_items, "mode": "llm", "status": "ok", "llm_available": True}
    off_weekdays = _compute_off_weekdays(data)
    common_ctx = {
        "data": template_data,
        "report": report,
        "edition_label": EDITION_LABELS[ed],
        "ov_block": ov_block,
        "news_blocks": news_blocks,
        "watchlist_sectors": wl_sectors,
        "degraded_sources": degraded_labels,
        "news_rank_fail": build_news_rank_fail(data),
        "news_sources": news_sources,
        "clean_titles": clean_titles,
        "clean_notes": clean_notes,
        "overview_indices": _build_overview_indices(data),
        "north_turnover_yi": _north_turnover_yi(data),
        "north_turnover_date": _north_turnover_date(data),
        "off_weekdays_json": json.dumps(off_weekdays, ensure_ascii=False),
        "archive_index": archive_index,
        "filter_sectors": filter_sectors,
        "report_json": _safe_json_for_script(report),
        "archive_json": _safe_json_for_script(archive_index),
        "asset_css_v": _asset_sha256_prefix("app.css"),
        "asset_js_v": _asset_sha256_prefix("app.js"),
    }

    turnover_baseline = _build_turnover_baseline(data, public_dir)

    if homepage_only:
        if turnover_baseline is not None:
            atomic_write_json(public_dir / "data" / "turnover-baseline.json", turnover_baseline)
        atomic_write(
            public_dir / "index.html",
            issue_tmpl.render(**common_ctx, base_prefix="", is_latest=True),
        )
        return EXIT_OK, issue_dir

    # Per-issue HTML (depth: issues/YYYY/MM/DD/<edition>/ -> 5 levels up)
    atomic_write(
        issue_dir / "index.html",
        issue_tmpl.render(**common_ctx, base_prefix="../../../../../", is_latest=False),
    )

    if set_latest:
        if turnover_baseline is not None:
            atomic_write_json(public_dir / "data" / "turnover-baseline.json", turnover_baseline)
        atomic_write(
            public_dir / "index.html",
            issue_tmpl.render(**common_ctx, base_prefix="", is_latest=True),
        )
        atomic_write_json(public_dir / "data" / "latest.json", data)

    # Standalone archive page
    arc_tmpl = env.get_template("archive.html.j2")
    atomic_write(
        public_dir / "archive" / "index.html",
        arc_tmpl.render(
            archive_index=archive_index,
            filter_sectors=filter_sectors,
            archive_json=_safe_json_for_script(archive_index),
            disclaimer=DISCLAIMER_TEXT,
            off_weekdays_json=common_ctx["off_weekdays_json"],
            watchlist_sectors=wl_sectors,
        ),
    )
    return EXIT_OK, issue_dir


def main(argv: list[str] | None = None) -> int:
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Render AI Finance Daily static site")
    parser.add_argument("--data", default=None, help="Path to data.json (defaults to latest file under data/fetched/)")
    parser.add_argument("--report", default=None, help="Optional pre-written report.json")
    parser.add_argument("--public", default=str(ROOT / "public"))
    parser.add_argument("--no-latest", action="store_true")
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--apply-prune", action="store_true")
    parser.add_argument("--homepage-only", action="store_true", help="Only re-render public/index.html and sync assets (leave issues/, latest.json and archive untouched)")
    args = parser.parse_args(argv)

    if args.data:
        data_path = Path(args.data)
    else:
        fetched_dir = ROOT / "data" / "fetched"
        candidates = list(fetched_dir.glob("*/*/*-*-*.json")) if fetched_dir.is_dir() else []
        candidates = [p for p in candidates if len(p.name) >= 14 and p.name[4] == "-" and p.name[7] == "-"]
        if candidates:
            data_path = max(candidates, key=lambda p: p.stat().st_mtime)
        elif (ROOT / "public" / "data" / "latest.json").is_file():
            data_path = ROOT / "public" / "data" / "latest.json"
        else:
            print("[FAIL] No --data given and no data/fetched/**/*.json found", file=sys.stderr)
            return EXIT_VALIDATE_FAIL

    code, out = render_site(
        data_path=data_path,
        report_path=Path(args.report) if args.report else None,
        public_dir=Path(args.public),
        set_latest=not args.no_latest,
        prune=args.prune,
        apply_prune=args.apply_prune,
        homepage_only=args.homepage_only,
    )
    if code == EXIT_OK:
        print(f"[RENDER OK] {out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
