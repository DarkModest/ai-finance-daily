"""Deterministic report builder and Jinja2 static site renderer."""
from __future__ import annotations

import argparse
import html as _html
import json
import re
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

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
from tools.lib.validate_core import validate_data, validate_report


_DT_PREFIX_RE = re.compile(r"^\s*\d{1,2}\s*[-/]\s*\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\s*")
_ENTITY_RE = re.compile(r"&(?:[a-zA-Z]{2,8}|#\d{1,6}|#x[0-9a-fA-F]{1,4});")
_ORG_SUFFIX_RE = re.compile(r"^(?:[^\s]{2,16}(?:基金|证券|银行|期货|保险|信托|资管|公司|集团|报社|传媒|资讯))$")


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
    s = re.sub(r"\s+", " ", s).strip(" -—|·:：\t\n\r")
    return s, had


def _first_sentence(s: str) -> str:
    s = s.strip()
    parts = re.split(r"(?<=[。！？!?])", s)
    sent = parts[0] if parts and parts[0] else s
    return sent.rstrip("。．.").strip()


def clean_news_title(title: Any, raw: Any = None, source: Any = None) -> str:
    """Render-layer display cleanup for dirty news titles (does not mutate report/data contract).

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


def _build_overview_indices(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Overview table: A-share Big 3 + S&P500, Nasdaq, SOX, Nikkei225, KOSPI."""
    a_list = (data.get("a_share") or {}).get("indices") or []
    a_by_code = {i.get("code"): i for i in a_list if isinstance(i, dict)}
    chosen: list[dict[str, Any]] = []
    used_ids: set[int] = set()
    for code in ("000001", "399001", "399006"):
        row = a_by_code.get(code)
        if row is not None and id(row) not in used_ids:
            chosen.append({
                "name": row.get("name") or code,
                "code": row.get("code") or code,
                "value": row.get("value"),
                "chg_pct": row.get("chg_pct"),
                "amount_yi": row.get("amount_yi"),
            })
            used_ids.add(id(row))
    if not chosen:
        for row in a_list[:3]:
            if isinstance(row, dict):
                chosen.append({
                    "name": row.get("name"), "code": row.get("code"),
                    "value": row.get("value"), "chg_pct": row.get("chg_pct"),
                    "amount_yi": row.get("amount_yi"),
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
        })
    jp = data.get("jpkr") or {}
    chosen.append({
        "name": "日经225",
        "code": "N225",
        "value": jp.get("nikkei225"),
        "chg_pct": jp.get("nikkei_chg_pct"),
        "amount_yi": None,
    })
    chosen.append({
        "name": "KOSPI",
        "code": "KS11",
        "value": jp.get("kospi"),
        "chg_pct": jp.get("kospi_chg_pct"),
        "amount_yi": None,
    })
    return chosen


def _build_flow_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Aggregate real industry_flow net amounts; never fabricate 0."""
    flows = ((data.get("market_extras") or {}).get("industry_flow") or [])
    net_vals = [
        f.get("net_yi") for f in flows
        if isinstance(f, dict) and isinstance(f.get("net_yi"), (int, float)) and not isinstance(f.get("net_yi"), bool)
    ]
    agg_net = round(sum(net_vals), 2) if net_vals else None
    main_direct = (data.get("a_share") or {}).get("capital", {}).get("main_net_yi")
    main_yi = main_direct if isinstance(main_direct, (int, float)) and not isinstance(main_direct, bool) else agg_net
    total_direct = ((data.get("overview") or {}).get("capital") or {}).get("total_net_yi")
    total_yi = total_direct if isinstance(total_direct, (int, float)) and not isinstance(total_direct, bool) else agg_net
    scope = f"{len(net_vals)} 个行业净额合计口径" if agg_net is not None else "暂无可聚合行业净额数据"
    return {"total_yi": total_yi, "main_yi": main_yi, "count": len(net_vals), "scope_note": scope}


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for inline <script type='application/json'> embedding."""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def _fmt_turnover(val: float | None) -> str:
    if val is None:
        return "—"
    if abs(val) >= 10000:
        return f"{val / 10000.0:.2f}万亿"
    return f"{val:.1f}亿"


def _fmt_num(val: float | int | None, digits: int = 2) -> str:
    return f"{float(val):.{digits}f}" if val is not None else "—"


def _fmt_pct(val: float | None) -> str:
    return f"{float(val):+.2f}%" if val is not None else "—"


def _tone(val: float | None) -> str:
    if val is None:
        return "flat"
    return "up" if val > 0 else ("down" if val < 0 else "flat")


def build_report_from_data(data: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Deterministically generate a schema-compliant report.json from data.json (no banned words, zero invented facts)."""
    meta = data["meta"]
    dhash = compute_data_hash(data)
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

    if lead.get("value") is not None:
        title = f"{lead.get('name', '上证指数')}{_fmt_pct(lead.get('chg_pct'))}"
    else:
        title = f"{meta['issue_date']} {EDITION_LABELS[meta['edition']]}"
    if sectors and sectors[0].get("name"):
        cand = f"{sectors[0]['name']}领涨，{lead.get('name', '上证')}{_fmt_pct(lead.get('chg_pct'))}"
        if len(cand) <= 22:
            title = cand
    title = title[:22]

    dek_parts = [f"{lead.get('name', '上证指数')}{_fmt_num(lead.get('value'))}点（{_fmt_pct(lead.get('chg_pct'))}）"]
    if ov.get("turnover_total_yi") is not None:
        dek_parts.append(f"两市成交{_fmt_turnover(ov['turnover_total_yi'])}")
    if br.get("up") is not None and br.get("down") is not None:
        dek_parts.append(f"涨{br['up']}跌{br['down']}")
    dek = "，".join(dek_parts)[:60] + "。"
    dek = dek[:60]

    lede_parts = []
    if lead.get("value") is not None:
        lede_parts.append(f"{lead.get('name', '上证指数')}报 {_fmt_num(lead.get('value'))} 点，涨跌幅 {_fmt_pct(lead.get('chg_pct'))}。")
    if ov.get("turnover_total_yi") is not None:
        lede_parts.append(f"沪深两市成交额合计 {_fmt_turnover(ov['turnover_total_yi'])}（不含北交所）。")
    if br.get("up") is not None and br.get("down") is not None:
        lede_parts.append(f"全市场上涨 {br['up']} 家、下跌 {br['down']} 家，涨停 {br.get('limit_up') if br.get('limit_up') is not None else '—'} 家。")
    if cap.get("main_net_yi") is not None:
        lede_parts.append(f"主力资金净额 {cap['main_net_yi']:+.1f} 亿，北向单日净买额暂停披露。")
    lede = "".join(lede_parts) or "本期盘面数据待补齐，缺失字段均标记为 —。"

    clues = []
    if sectors:
        s0 = sectors[0]
        clues.append(f"板块涨幅居前：{s0['name']} {_fmt_pct(s0.get('chg_pct'))}，领涨 {s0.get('leader_name') or '—'}。")
    if ov.get("turnover_total_yi") is not None:
        clues.append(f"两市成交 {_fmt_turnover(ov['turnover_total_yi'])}，后续量能变化待观察。")
    if cap.get("south_net_yi") is not None:
        clues.append(f"南向资金净额 {cap['south_net_yi']:+.1f} 亿，北向净买额以 — 标记。")
    elif data.get("us") and (data["us"].get("bond_fx") or {}).get("us10y_pct") is not None:
        bf = data["us"]["bond_fx"]
        clues.append(f"美债10Y 收益率 {bf['us10y_pct']:.2f}%（{bf.get('us10y_bp', 0):+d}bp），海外利率波动需跟踪。")
    while len(clues) < 3:
        clues.append("部分外部数据源降级，缺失项已标为 —，待下次抓取核对。")
    clues = clues[:3]

    cells = [
        {"label": lead.get("name", "上证指数"), "display": _fmt_num(lead.get("value")), "delta_display": _fmt_pct(lead.get("chg_pct")), "tone": _tone(lead.get("chg_pct")), "ref": "overview.lead_index.value"},
        {"label": "两市成交", "display": _fmt_turnover(ov.get("turnover_total_yi")), "delta_display": _fmt_pct(ov.get("turnover_chg_pct")) if ov.get("turnover_chg_pct") is not None else None, "tone": _tone(ov.get("turnover_chg_pct")), "ref": "overview.turnover_total_yi"},
        {"label": "涨跌家数", "display": f"{br['up']} / {br['down']}" if (br.get("up") is not None and br.get("down") is not None) else "—", "delta_display": f"涨停{br['limit_up']}" if br.get("limit_up") is not None else None, "tone": "neutral", "ref": "overview.breadth.up"},
        {"label": "主力净流入", "display": f"{cap['main_net_yi']:+.1f}亿" if cap.get("main_net_yi") is not None else "—", "delta_display": None, "tone": _tone(cap.get("main_net_yi")), "ref": "overview.capital.main_net_yi"},
        {"label": "北向净流入", "display": f"{cap['north_net_yi']:+.1f}亿" if cap.get("north_net_yi") is not None else "—", "delta_display": None, "tone": _tone(cap.get("north_net_yi")), "ref": "overview.capital.north_net_yi"},
        {"label": "赚钱效应", "display": f"{sm['money_effect_pct']:.1f}%" if sm.get("money_effect_pct") is not None else "—", "delta_display": f"最高{sm['max_streak']}板" if sm.get("max_streak") is not None else None, "tone": "neutral", "ref": "overview.sentiment.money_effect_pct"},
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
            if (n.get("date_offset") or 0) < 0:
                time_disp = f"{time_disp}（前一日）"
            block_items.append(
                {
                    "id": n.get("id"),
                    "title": n["title"],
                    "source": n["source"],
                    "time": time_disp,
                    "note": n.get("note"),
                    "tags": tags,
                    "url": n.get("url"),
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
                    {"name": "USDJPY", "display_value": _fmt_num(jp.get("usdjpy")), "display_chg": None, "tone": "flat"},
                    {"name": "USDKRW", "display_value": _fmt_num(jp.get("usdkrw")), "display_chg": None, "tone": "flat"},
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
    return {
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
    }


def _copy_assets(public_dir: Path) -> None:
    src = ROOT / "assets"
    dst = public_dir / "assets"
    dst.mkdir(parents=True, exist_ok=True)
    for fname in ("app.css", "app.js"):
        s = src / fname
        if s.is_file():
            shutil.copy2(s, dst / fname)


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
) -> tuple[int, Path]:
    config = cfg or load_config(ROOT / "config.yaml")
    data = json.loads(data_path.read_text(encoding="utf-8"))
    d_errs = validate_data(data)
    if d_errs:
        for e in d_errs:
            print(f"[FAIL] {e}", file=sys.stderr)
        return EXIT_VALIDATE_FAIL, public_dir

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
    atomic_write_json(c_target, report)

    # Ensure public/ skeleton and assets
    public_dir.mkdir(parents=True, exist_ok=True)
    if not (public_dir / ".nojekyll").exists():
        atomic_write(public_dir / ".nojekyll", "")
    _copy_assets(public_dir)

    issue_dir = public_dir / "issues" / dstr[:4] / dstr[5:7] / dstr[8:10] / ed
    atomic_write_json(issue_dir / "data.json", data)
    atomic_write_json(issue_dir / "report.json", report)

    ref_day = today or date.fromisoformat(dstr)
    if prune:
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
    archive_index = build_archive_index(
        public_dir,
        today=ref_day,
        retention_days=int(config["archive"]["retention_days"]),
        aliases=alias_rev,
        watchlist_sectors=wl_sectors,
        generated_at=(data.get("meta") or {}).get("generated_at"),
    )

    # Enrich mainlines for template watch badge
    watch_set = set(wl_sectors)
    for m in data.get("mainlines") or []:
        m["is_watch"] = any(t in watch_set for t in (m.get("tags") or [])) or m.get("name") in watch_set

    degraded = [
        k for k, v in (meta.get("provenance") or {}).items()
        if isinstance(v, dict) and v.get("status") in ("unavailable", "stale", "fallback")
    ]
    ov_block = next((b for b in report["blocks"] if b["type"] == "overview"), {"lede": "", "clues": []})
    ml_block = next((b for b in report["blocks"] if b["type"] == "mainlines"), {})
    news_blocks = [b for b in report["blocks"] if b["type"] == "news_group"]
    filter_sectors = list(dict.fromkeys(wl_sectors + archive_index["sectors"]))[:8]

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "templates")),
        autoescape=select_autoescape(["html", "xml", "j2"]),
    )
    issue_tmpl = env.get_template("issue.html.j2")
    common_ctx = {
        "data": data,
        "report": report,
        "edition_label": EDITION_LABELS[ed],
        "ov_block": ov_block,
        "edit_note": ml_block.get("edit_note") or "主线按资金与涨幅排序，仅提示观察顺序，不构成建议。",
        "news_blocks": news_blocks,
        "watchlist_sectors": wl_sectors,
        "degraded_sources": degraded,
        "clean_titles": clean_titles,
        "clean_notes": clean_notes,
        "overview_indices": _build_overview_indices(data),
        "flow_summary": _build_flow_summary(data),
        "archive_index": archive_index,
        "filter_sectors": filter_sectors,
        "report_json": _safe_json_for_script(report),
        "archive_json": _safe_json_for_script(archive_index),
    }

    # Per-issue HTML (depth: issues/YYYY/MM/DD/<edition>/ -> 5 levels up)
    atomic_write(issue_dir / "index.html", issue_tmpl.render(**common_ctx, base_prefix="../../../../../"))

    if set_latest:
        atomic_write(public_dir / "index.html", issue_tmpl.render(**common_ctx, base_prefix=""))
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
    )
    if code == EXIT_OK:
        print(f"[RENDER OK] {out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
