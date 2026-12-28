"""A-share supplementary market data: company announcements, FULL industry+concept
board coverage, fund-flow / sentiment extras, and news -> sector linkage.

Wraps akshare 1.20.x.  Every public function returns ``(payload, provenance)`` where
``provenance[name] = {"status": "ok"|"fallback"|"unavailable"|"blocked",
"count": int, "reason": str|None, "latency_ms": int}``.

Sources are probed independently: one failing/blocked source never aborts the
others, and a source that returns nothing is recorded honestly (never faked, never
back-filled with zeros).
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any

from tools.lib.constants import TZ_SHANGHAI
from tools.lib.fetch_policy import (
    is_push2_block_error,
    is_push2_blocked,
    mark_push2_blocked,
    push2_blocked_reason,
)
from tools.lib.validate_core import _is_http_url

TZ_OFFSET = "+08:00"
_SZSE_LOOKBACK_SLEEP_SEC = 0.35
_SZSE_ABORT_MARKERS = ("502", "503", "504", "max retries", "ssl", "dns", "name or service not known", "network")


def _is_szse_abort_error(exc: Exception) -> bool:
    if is_push2_block_error(exc) or isinstance(exc, OSError):
        return True
    lowered = str(exc).lower()
    return any(m in lowered for m in _SZSE_ABORT_MARKERS)

_CNINFO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
_CNINFO_ORGID_CACHE: dict[str, str] = {}


def _cninfo_orgid(code: str) -> str:
    """Resolve CNINFO orgId via official stock map with deterministic fallback."""
    if code in _CNINFO_ORGID_CACHE:
        return _CNINFO_ORGID_CACHE[code]
    if not _CNINFO_ORGID_CACHE:
        try:
            req = urllib.request.Request(
                "https://www.cninfo.com.cn/new/data/szse_stock.json",
                headers={"User-Agent": _CNINFO_UA, "Referer": "https://www.cninfo.com.cn/"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 (固定官方 https 主机)
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            for item in data.get("stockList") or []:
                c, org = str(item.get("code") or "").strip(), str(item.get("orgId") or "").strip()
                if c and org:
                    _CNINFO_ORGID_CACHE[c] = org
        except Exception:
            pass
    if code in _CNINFO_ORGID_CACHE:
        return _CNINFO_ORGID_CACHE[code]
    prefix = "sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8", "92")) else "sz")
    return f"gs{prefix}0{code}"


def _cninfo_post_form(payload: dict[str, str]) -> dict[str, Any]:
    """POST form-urlencoded to CNINFO hisAnnouncement/query with Referer + Origin."""
    url = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    body = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "User-Agent": _CNINFO_UA,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Referer": "https://www.cninfo.com.cn/new/disclosure",
            "Origin": "https://www.cninfo.com.cn",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 (固定官方 https 主机)
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("cninfo non-dict response")
    return parsed


def _fetch_cninfo_direct(symbol: str, start_compact: str, end_compact: str) -> list[dict[str, Any]]:
    """Fetch one stock's CNINFO announcements via standard POST form API.

    Returns normalized announcement dicts (same shape as akshare CNINFO rows).
    """
    start_iso = f"{start_compact[:4]}-{start_compact[4:6]}-{start_compact[6:]}"
    end_iso = f"{end_compact[:4]}-{end_compact[4:6]}-{end_compact[6:]}"
    payload = {
        "stock": f"{symbol},{_cninfo_orgid(symbol)}",
        "tabName": "fulltext",
        "pageSize": "30",
        "pageNum": "1",
        "column": "",
        "category": "",
        "plate": "",
        "seDate": f"{start_iso}~{end_iso}",
        "searchkey": "",
        "secid": "",
        "sortName": "",
        "sortType": "",
        "isHLtitle": "true",
    }
    data = _cninfo_post_form(payload)
    out: list[dict[str, Any]] = []
    for item in data.get("announcements") or []:
        title = str(item.get("announcementTitle") or "").replace("<em>", "").replace("</em>", "").strip()
        if not title:
            continue
        ts = item.get("announcementTime")
        try:
            day = datetime.fromtimestamp(float(ts) / 1000.0, TZ_SHANGHAI).strftime("%Y-%m-%d") if ts is not None else start_iso
        except (TypeError, ValueError, OSError):
            day = start_iso
        adj = str(item.get("adjunctUrl") or "").strip()
        url = _clean_http_url("https://static.cninfo.com.cn/" + adj.lstrip("/")) if adj else None
        out.append(
            {
                "代码": str(item.get("secCode") or symbol).strip(),
                "简称": str(item.get("secName") or "").strip(),
                "公告标题": title,
                "公告时间": day,
                "公告链接": url,
            }
        )
    return out


# Default CNINFO symbol sample. CNINFO's disclosure API is *per-stock*, so a whole
# market feed is not available there; the EM ``stock_notice_report`` endpoint gives
# the full-market feed and CNINFO is used to add structured per-company disclosures
# for a handful of representative large caps. Override with ``cninfo_symbols``.
_DEFAULT_CNINFO_SYMBOLS = ("000001", "600000", "300750", "601318", "000002")

# Keyword -> related concept/board names (used to expand a news item to boards that
# may not literally appear in the headline).
_KEYWORD_BOARD_MAP: dict[str, tuple[str, ...]] = {
    "光模块": ("CPO", "光通信", "通信设备", "光模块(CPO)"),
    "CPO": ("CPO", "光通信", "通信设备"),
    "算力": ("算力概念", "数据中心", "液冷服务器", "AI算力"),
    "芯片": ("半导体", "半导体及元件", "芯片"),
    "存储": ("存储芯片", "半导体及元件"),
    "硅料": ("光伏设备", "光伏"),
    "组件": ("光伏设备", "光伏"),
    "逆变器": ("光伏设备", "光伏"),
    "集采": ("创新药", "化学制药", "生物制品"),
    "创新药": ("创新药", "化学制药", "生物制品"),
    "两融": ("券商", "证券"),
    "券商": ("券商", "证券"),
    "机器人": ("机器人概念", "人形机器人", "减速器"),
    "固态电池": ("固态电池", "电池"),
    "军工": ("军工", "国防军工"),
    "有色": ("有色金属", "小金属"),
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _now_ms() -> float:
    return time.time() * 1000.0


def _elapsed_ms(start: float) -> int:
    return int(round(time.time() * 1000.0 - start))


def _prov(status: str, count: int = 0, reason: str | None = None, latency_ms: int = 0) -> dict[str, Any]:
    return {"status": status, "count": int(count), "reason": reason, "latency_ms": int(latency_ms)}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    text = str(val).strip().replace(",", "").replace("%", "")
    if text in ("", "-", "--", "nan", "NaN", "None", "null"):
        return None
    try:
        f = float(text)
    except ValueError:
        return None
    return None if (f != f or f in (float("inf"), float("-inf"))) else f


def _to_int(val: Any) -> int | None:
    f = _to_float(val)
    return int(round(f)) if f is not None else None


def _round(val: float | None, digits: int = 2) -> float | None:
    return round(val, digits) if val is not None else None


def _pick(row: Any, *names: str) -> Any:
    for name in names:
        if name in row and row.get(name) is not None:
            return row.get(name)
    return None


def _clean_http_url(raw: Any) -> str | None:
    """Return a valid http(s) URL string (literal spaces -> %20) or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if " " in text:
        text = text.replace(" ", "%20")
    return text if _is_http_url(text) else None


def _classify_exc(exc: Exception) -> str:
    """Map an exception to a provenance status word."""
    msg = str(exc)
    lowered = msg.lower()
    block_markers = ("rate limit", "限流", "captcha", "验证码", "403", "forbidden", "blocked", "断开", "abnormal", "登录")
    if any(m in lowered for m in block_markers):
        return "blocked"
    return "unavailable"


def _norm_date(value: Any) -> str:
    """Return 'YYYY-MM-DD' from a date/datetime/'YYYYMMDD'/'YYYY-MM-DD' value."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10] if fmt != "%Y%m%d" else text[:8], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text[:10]


def _iso_at(date_str: str, hhmm: str) -> str:
    return f"{date_str}T{hhmm}:00{TZ_OFFSET}"


def _record_to_dict(row: Any) -> Any:
    if hasattr(row, "to_dict"):
        return row.to_dict()
    return row


# --------------------------------------------------------------------------- #
# 1. company announcements
# --------------------------------------------------------------------------- #
def fetch_announcements(
    issue_date: str,
    cninfo_symbols: tuple[str, ...] | list[str] | None = None,
    include_cninfo: bool = True,
) -> tuple[list[dict], dict[str, dict]]:
    """CNINFO disclosures + Eastmoney market-wide notices for ``issue_date``.

    Returns ``(items, provenance)``. Item shape:
    ``{"title","source","published_at":"%Y-%m-%dT%H:%M:%S+08:00","time":"HH:MM",
    "url","code","name","raw"}``.

    Note: neither upstream feed exposes an intraday timestamp (date only), so
    ``time`` is ``"00:00"`` when only the publication date is known.
    """
    import akshare as ak

    iso_day = _norm_date(issue_date)
    compact = iso_day.replace("-", "")
    items: list[dict] = []
    provenance: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()

    # --- Eastmoney market-wide notices (primary) ---
    start = _now_ms()
    try:
        df = ak.stock_notice_report(symbol="全部", date=compact)
        rows = [] if df is None else df.to_dict("records")
        for r in rows:
            code = str(_pick(r, "代码") or "").strip()
            title = str(_pick(r, "公告标题") or "").strip()
            if not title:
                continue
            day = _norm_date(_pick(r, "公告日期") or iso_day)
            key = (code, title)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "title": title,
                    "source": "东方财富",
                    "published_at": _iso_at(day, "00:00"),
                    "time": "00:00",
                    "url": _clean_http_url(_pick(r, "网址")),
                    "code": code,
                    "name": str(_pick(r, "名称") or "").strip(),
                    "raw": str(_record_to_dict(r)).replace("\n", " ")[:400],
                }
            )
        provenance["em_notice"] = _prov("ok" if items else "unavailable", len(rows), None, _elapsed_ms(start))
    except Exception as exc:  # noqa: BLE001 - isolate single-source failure
        provenance["em_notice"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # --- CNINFO per-stock disclosures (supplementary structured source) ---
    if include_cninfo:
        symbols = tuple(cninfo_symbols) if cninfo_symbols else _DEFAULT_CNINFO_SYMBOLS
        start = _now_ms()
        cn_count = 0
        cn_calls_ok = 0
        last_err: str | None = None
        # A single day is often empty per stock; use a short look-back window so the
        # per-company disclosure feed carries recent filings up to ``issue_date``.
        try:
            _end = datetime.strptime(iso_day, "%Y-%m-%d").date()
            cn_start = (_end - timedelta(days=3)).strftime("%Y%m%d")
        except ValueError:
            cn_start = compact
        for sym in symbols:
            rows_from_direct: list[dict[str, Any]] | None = None
            try:
                rows_from_direct = _fetch_cninfo_direct(sym, cn_start, compact)
            except Exception as exc:  # noqa: BLE001
                last_err = f"cninfo POST: {str(exc)[:120]}"
            if rows_from_direct is not None:
                cn_calls_ok += 1
                import pandas as pd

                df = pd.DataFrame(rows_from_direct)
            else:
                try:
                    df = ak.stock_zh_a_disclosure_report_cninfo(
                        symbol=sym, market="沪深京", start_date=cn_start, end_date=compact
                    )
                    cn_calls_ok += 1
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)[:160]
                    continue
            rows = [] if df is None else df.to_dict("records")
            for r in rows:
                code = str(_pick(r, "代码") or sym).strip()
                title = str(_pick(r, "公告标题") or "").strip()
                if not title:
                    continue
                key = (code, title)
                if key in seen:
                    continue
                seen.add(key)
                day = _norm_date(_pick(r, "公告时间") or iso_day)
                items.append(
                    {
                        "title": title,
                        "source": "巨潮资讯",
                        "published_at": _iso_at(day, "00:00"),
                        "time": "00:00",
                        "url": _clean_http_url(_pick(r, "公告链接")),
                        "code": code,
                        "name": str(_pick(r, "简称") or "").strip(),
                        "raw": str(_record_to_dict(r)).replace("\n", " ")[:400],
                    }
                )
                cn_count += 1
        if cn_calls_ok:
            status = "ok"
            reason = last_err if last_err else (None if cn_count else "0 disclosures in look-back window")
        else:
            status = "unavailable"
            reason = last_err
        provenance["cninfo"] = _prov(status, cn_count, reason, _elapsed_ms(start))

    items.sort(key=lambda x: (x["published_at"], x["code"]), reverse=True)
    return items, provenance


# --------------------------------------------------------------------------- #
# 2. FULL industry + concept board coverage
# --------------------------------------------------------------------------- #
def _industry_from_ths_summary(df: Any, code_map: dict[str, str]) -> list[dict]:
    out: list[dict] = []
    for r in df.to_dict("records"):
        name = str(_pick(r, "板块", "板块名称") or "").strip()
        if not name:
            continue
        pct = _to_float(_pick(r, "涨跌幅"))
        if pct is not None and not (-30.0 <= pct <= 30.0):
            pct = None
        out.append(
            {
                "code": code_map.get(name, ""),
                "name": name,
                "chg_pct": _round(pct, 2),
                "up_count": _to_int(_pick(r, "上涨家数")),
                "down_count": _to_int(_pick(r, "下跌家数")),
                "turnover_yi": _round(_to_float(_pick(r, "总成交额", "成交额")), 1),
                "leader_name": (str(_pick(r, "领涨股", "领涨股票")).strip() if _pick(r, "领涨股", "领涨股票") else None),
                "leader_chg_pct": _round(_to_float(_pick(r, "领涨股-涨跌幅", "领涨股票-涨跌幅")), 2),
                "board_type": "industry",
            }
        )
    return out


def _industry_from_em(df: Any) -> list[dict]:
    out: list[dict] = []
    for r in df.to_dict("records"):
        name = str(_pick(r, "板块名称", "板块") or "").strip()
        if not name:
            continue
        pct = _to_float(_pick(r, "涨跌幅"))
        if pct is not None and not (-30.0 <= pct <= 30.0):
            pct = None
        out.append(
            {
                "code": str(_pick(r, "板块代码") or "").strip(),
                "name": name,
                "chg_pct": _round(pct, 2),
                "up_count": _to_int(_pick(r, "上涨家数")),
                "down_count": _to_int(_pick(r, "下跌家数")),
                "turnover_yi": _round(_to_float(_pick(r, "总成交额", "成交额")), 1),
                "leader_name": (str(_pick(r, "领涨股票", "领涨股")).strip() if _pick(r, "领涨股票", "领涨股") else None),
                "leader_chg_pct": _round(_to_float(_pick(r, "领涨股票-涨跌幅", "领涨股-涨跌幅")), 2),
                "board_type": "industry",
            }
        )
    return out


def _industry_from_sw(df: Any) -> list[dict]:
    out: list[dict] = []
    for r in df.to_dict("records"):
        name = str(_pick(r, "指数名称") or "").strip()
        if not name:
            continue
        last = _to_float(_pick(r, "最新价"))
        prev = _to_float(_pick(r, "昨收盘"))
        pct = None
        if last is not None and prev not in (None, 0):
            pct = (last - prev) / prev * 100.0
        out.append(
            {
                "code": str(_pick(r, "指数代码") or "").strip(),
                "name": name,
                "chg_pct": _round(pct, 2),
                "up_count": None,
                "down_count": None,
                "turnover_yi": _round(_to_float(_pick(r, "成交额")) / 1e8 if _to_float(_pick(r, "成交额")) is not None else None, 1),
                "leader_name": None,
                "leader_chg_pct": None,
                "board_type": "industry",
            }
        )
    return out


def _concept_from_em(df: Any) -> list[dict]:
    out: list[dict] = []
    for r in df.to_dict("records"):
        name = str(_pick(r, "板块名称", "概念名称", "板块") or "").strip()
        if not name:
            continue
        pct = _to_float(_pick(r, "涨跌幅"))
        if pct is not None and not (-30.0 <= pct <= 30.0):
            pct = None
        out.append(
            {
                "code": str(_pick(r, "板块代码") or "").strip(),
                "name": name,
                "chg_pct": _round(pct, 2),
                "up_count": _to_int(_pick(r, "上涨家数")),
                "down_count": _to_int(_pick(r, "下跌家数")),
                "turnover_yi": _round(_to_float(_pick(r, "总成交额", "成交额")), 1),
                "leader_name": (str(_pick(r, "领涨股票", "领涨股")).strip() if _pick(r, "领涨股票", "领涨股") else None),
                "leader_chg_pct": _round(_to_float(_pick(r, "领涨股票-涨跌幅", "领涨股-涨跌幅")), 2),
                "board_type": "concept",
            }
        )
    return out


def _concept_from_ths_flow(df: Any, code_map: dict[str, str]) -> list[dict]:
    """Fallback concept source (THS fund-flow table) used when EM push2 is throttled."""
    out: list[dict] = []
    for r in df.to_dict("records"):
        name = str(_pick(r, "行业", "概念名称", "板块") or "").strip()
        if not name:
            continue
        out.append(
            {
                "code": code_map.get(name, ""),
                "name": name,
                "chg_pct": _round(_to_float(_pick(r, "行业-涨跌幅", "涨跌幅")), 2),
                "up_count": None,
                "down_count": None,
                "turnover_yi": None,
                "leader_name": (str(_pick(r, "领涨股")).strip() if _pick(r, "领涨股") else None),
                "leader_chg_pct": _round(_to_float(_pick(r, "领涨股-涨跌幅")), 2),
                "board_type": "concept",
            }
        )
    return out


def _tencent_board_rank(kind: str) -> list[dict]:
    """Non-EM Tencent SW board-rank backup (adapters.board_rank_tencent)."""
    from tools.sources import adapters

    rows = adapters.board_rank_tencent(kind)
    out: list[dict] = []
    for r in rows or []:
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "code": str(r.get("code") or "").strip(),
                "name": name,
                "chg_pct": _round(_to_float(r.get("chg_pct")), 2),
                "up_count": _to_int(r.get("up_count")),
                "down_count": _to_int(r.get("down_count")),
                "turnover_yi": _round(_to_float(r.get("turnover_yi")), 1) if r.get("turnover_yi") is not None else (
                    _round(_to_float(r.get("turnover")) / 10000.0, 1) if _to_float(r.get("turnover")) is not None else None
                ),
                "leader_name": r.get("leader_name"),
                "leader_chg_pct": _round(_to_float(r.get("leader_chg_pct")), 2),
                "board_type": "concept" if kind == "concept" else "industry",
            }
        )
    return out


def fetch_industry_boards_full() -> tuple[list[dict], dict[str, dict]]:
    """FULL industry + concept board coverage (dozens of boards, never ``[:20]``).

    Industry: THS summary (primary) + Eastmoney industry (if reachable) + Shenwan
    indexes (if reachable), deduped by board name. Concept: Eastmoney concept
    (primary), falling back to the THS concept fund-flow table when EM push2 is
    throttled. Item shape:
    ``{"code","name","chg_pct","up_count","down_count","turnover_yi",
    "leader_name","leader_chg_pct","board_type":"industry"|"concept"}``.
    """
    import akshare as ak

    provenance: dict[str, dict] = {}
    boards: list[dict] = []
    by_name: dict[tuple[str, str], dict] = {}

    def _add(rows: list[dict]) -> int:
        added = 0
        for row in rows:
            key = (row["board_type"], row["name"])
            if key in by_name:
                continue
            by_name[key] = row
            boards.append(row)
            added += 1
        return added

    # --- industry: THS 90-industry is the single primary 口径 ---
    # Only ONE industry source feeds the sector table at a time. Shenwan (申万二级)
    # and Eastmoney are fallbacks used solely when THS fails, never concatenated
    # alongside THS (that produced 165 duplicated boards with no leader/turnover).
    industry_rows: list[dict] = []
    ths_code_map: dict[str, str] = {}
    start = _now_ms()
    try:
        name_df = ak.stock_board_industry_name_ths()
        for r in name_df.to_dict("records"):
            n = str(_pick(r, "name", "板块", "板块名称") or "").strip()
            c = str(_pick(r, "code", "板块代码") or "").strip()
            if n:
                ths_code_map[n] = c
    except Exception:  # noqa: BLE001 - code map is optional
        ths_code_map = {}

    start = _now_ms()
    try:
        df = ak.stock_board_industry_summary_ths()
        rows = _industry_from_ths_summary(df, ths_code_map) if df is not None else []
        if rows:
            industry_rows = rows
        provenance["industry_ths"] = _prov("ok" if rows else "unavailable", len(rows), None, _elapsed_ms(start))
    except Exception as exc:  # noqa: BLE001
        provenance["industry_ths"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # --- industry: Eastmoney fallback (used only when THS failed and push2 is not blocked) ---
    if industry_rows:
        provenance["industry_em"] = _prov("skipped", 0, "skipped: industry_ths succeeded", 0)
    elif is_push2_blocked("push2"):
        provenance["industry_em"] = _prov("blocked", 0, f"skipped: {push2_blocked_reason('push2')}", 0)
    else:
        start = _now_ms()
        try:
            df = ak.stock_board_industry_name_em()
            rows = _industry_from_em(df) if df is not None else []
            if rows and not industry_rows:
                industry_rows = rows
            provenance["industry_em"] = _prov("ok" if rows else "unavailable", len(rows), None, _elapsed_ms(start))
        except Exception as exc:  # noqa: BLE001
            if is_push2_block_error(exc):
                mark_push2_blocked(f"industry_em: {exc}", host="push2")
                status = "blocked"
            else:
                status = _classify_exc(exc)
            provenance["industry_em"] = _prov(status, 0, str(exc)[:200], _elapsed_ms(start))

    # --- industry: Tencent SW board-rank non-EM backup (used when THS and EM empty) ---
    if industry_rows:
        provenance["industry_tencent"] = _prov("skipped", 0, "skipped: industry source already succeeded", 0)
    else:
        start = _now_ms()
        try:
            rows = _tencent_board_rank("industry")
            if rows and not industry_rows:
                industry_rows = rows
            provenance["industry_tencent"] = _prov("fallback" if rows else "unavailable", len(rows), None, _elapsed_ms(start))
        except Exception as exc:  # noqa: BLE001
            provenance["industry_tencent"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # --- industry: Shenwan fallback (used only when THS and EM both empty) ---
    if industry_rows:
        provenance["industry_sw"] = _prov("skipped", 0, "skipped: industry source already succeeded", 0)
    else:
        start = _now_ms()
        try:
            df = ak.index_spot_sw()
            rows = _industry_from_sw(df) if df is not None else []
            if rows and not industry_rows:
                industry_rows = rows
            provenance["industry_sw"] = _prov("ok" if rows else "unavailable", len(rows), None, _elapsed_ms(start))
        except Exception as exc:  # noqa: BLE001
            provenance["industry_sw"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    _add(industry_rows)

    # --- concept: Eastmoney primary ---
    concept_ok = False
    if is_push2_blocked("push2"):
        provenance["concept_em"] = _prov("blocked", 0, f"skipped: {push2_blocked_reason('push2')}", 0)
    else:
        start = _now_ms()
        try:
            df = ak.stock_board_concept_name_em()
            rows = _concept_from_em(df) if df is not None else []
            added = _add(rows)
            provenance["concept_em"] = _prov("ok" if added else "unavailable", added, None, _elapsed_ms(start))
            concept_ok = added > 0
        except Exception as exc:  # noqa: BLE001
            if is_push2_block_error(exc):
                mark_push2_blocked(f"concept_em: {exc}", host="push2")
                status = "blocked"
            else:
                status = _classify_exc(exc)
            provenance["concept_em"] = _prov(status, 0, str(exc)[:200], _elapsed_ms(start))

    # --- concept: THS fallback ---
    if not concept_ok:
        start = _now_ms()
        concept_code_map: dict[str, str] = {}
        try:
            cdf = ak.stock_board_concept_name_ths()
            for r in cdf.to_dict("records"):
                n = str(_pick(r, "name", "概念名称", "板块") or "").strip()
                c = str(_pick(r, "code", "板块代码") or "").strip()
                if n:
                    concept_code_map[n] = c
        except Exception:  # noqa: BLE001
            concept_code_map = {}
        try:
            df = ak.stock_fund_flow_concept_ths(symbol="即时")
            rows = _concept_from_ths_flow(df, concept_code_map) if df is not None else []
            added = _add(rows)
            status = "fallback" if added else "unavailable"
            reason = None if added else "THS concept flow empty"
            provenance["concept_ths"] = _prov(status, added, reason, _elapsed_ms(start))
        except Exception as exc:  # noqa: BLE001
            provenance["concept_ths"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # --- concept: Tencent board-rank non-EM last backup (when EM and THS both failed) ---
    if not concept_ok:
        concept_added = sum(1 for b in boards if b.get("board_type") == "concept")
        if concept_added == 0:
            start = _now_ms()
            try:
                rows = _tencent_board_rank("concept")
                added = _add(rows)
                concept_ok = added > 0
                provenance["concept_tencent"] = _prov("fallback" if added else "unavailable", added, None, _elapsed_ms(start))
            except Exception as exc:  # noqa: BLE001
                provenance["concept_tencent"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))
        else:
            provenance["concept_tencent"] = _prov("skipped", 0, "skipped: concept_ths filled concepts", 0)

    return boards, provenance


# --------------------------------------------------------------------------- #
# 3. fund-flow / sentiment extras
# --------------------------------------------------------------------------- #
def _recent_window(span_days: int = 7, end_date: date | None = None) -> tuple[str, str]:
    end = end_date or datetime.now(TZ_SHANGHAI).date()
    start = end - timedelta(days=span_days)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def _szse_candidate_days(day: date, cal: Any, max_checks: int = 6) -> list[date]:
    """Return up to ``max_checks`` trading days <= ``day`` (skips weekends/holidays)."""
    out: list[date] = []
    cur: date | None = day
    prev_cursor: date | None = None
    steps = 0
    max_steps = max(max_checks * 15, 30)
    while cur is not None and len(out) < max_checks and steps < max_steps:
        steps += 1
        if prev_cursor is not None and cur >= prev_cursor:
            break
        prev_cursor = cur
        covered = bool(cal is not None and (not hasattr(cal, "covers") or cal.covers(cur)))
        is_td = bool(cal.is_trading_day(cur)) if covered else cur.weekday() < 5
        if is_td:
            out.append(cur)
        if covered and hasattr(cal, "prev_trading_day"):
            nxt = cal.prev_trading_day(cur)
            cur = nxt if (nxt is not None and nxt < cur) else (cur - timedelta(days=1))
        else:
            cur = cur - timedelta(days=1)
    return out


def fetch_fund_extras(
    issue_date: date | str | None = None,
    calendar: Any = None,
) -> tuple[dict, dict[str, dict]]:
    """Fund-flow / sentiment extras. Each sub-source isolated: one failing source
    never aborts the others (returns whatever succeeded).

    Returns ``(data, provenance)`` where data has keys
    ``industry_flow`` (list), ``lhb`` (list), ``dt_pool`` (list), ``margin`` (dict).
    """
    import akshare as ak

    if issue_date is None:
        day = datetime.now(TZ_SHANGHAI).date()
    elif isinstance(issue_date, datetime):
        day = issue_date.date()
    elif isinstance(issue_date, date):
        day = issue_date
    else:
        day = date.fromisoformat(_norm_date(issue_date))
    cal = calendar
    if cal is None:
        try:
            from tools.lib.calendar_gate import load_calendar

            cal = load_calendar(refresh=False)
        except Exception:
            cal = None

    data: dict[str, Any] = {"industry_flow": [], "lhb": [], "dt_pool": [], "margin": {}}
    provenance: dict[str, dict] = {}

    # industry fund flow (THS instant)
    start = _now_ms()
    try:
        df = ak.stock_fund_flow_industry_ths(symbol="即时")
        rows = [] if df is None else df.to_dict("records")
        data["industry_flow"] = [
            {
                "industry": str(_pick(r, "行业", "行业名称") or "").strip(),
                "chg_pct": _round(_to_float(_pick(r, "行业-涨跌幅", "涨跌幅")), 2),
                "inflow_yi": _round(_to_float(_pick(r, "流入资金")), 2),
                "outflow_yi": _round(_to_float(_pick(r, "流出资金")), 2),
                "net_yi": _round(_to_float(_pick(r, "净额")), 2),
                "leader_name": (str(_pick(r, "领涨股")).strip() if _pick(r, "领涨股") else None),
                "leader_chg_pct": _round(_to_float(_pick(r, "领涨股-涨跌幅")), 2),
            }
            for r in rows
            if _pick(r, "行业", "行业名称")
        ]
        provenance["industry_flow"] = _prov("ok" if data["industry_flow"] else "unavailable", len(data["industry_flow"]), None, _elapsed_ms(start))
    except Exception as exc:  # noqa: BLE001
        provenance["industry_flow"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # long-hubang (龙虎榜)
    start = _now_ms()
    try:
        sd, ed = _recent_window(7, end_date=day)
        df = ak.stock_lhb_detail_em(start_date=sd, end_date=ed)
        rows = [] if df is None else df.to_dict("records")
        data["lhb"] = [
            {
                "code": str(_pick(r, "代码") or "").strip(),
                "name": str(_pick(r, "名称") or "").strip(),
                "date": _norm_date(_pick(r, "上榜日") or ""),
                "chg_pct": _round(_to_float(_pick(r, "涨跌幅")), 2),
                "net_buy_yi": _round(_to_float(_pick(r, "龙虎榜净买额")) / 1e8 if _to_float(_pick(r, "龙虎榜净买额")) is not None else None, 2),
                "reason": (str(_pick(r, "上榜原因")).strip() if _pick(r, "上榜原因") else None),
            }
            for r in rows
            if _pick(r, "代码")
        ]
        provenance["lhb"] = _prov("ok" if data["lhb"] else "unavailable", len(data["lhb"]), None, _elapsed_ms(start))
    except Exception as exc:  # noqa: BLE001
        provenance["lhb"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # limit-down pool (跌停股池) - only available within last 30 trading days
    start = _now_ms()
    try:
        dt_df = None
        last_err: str | None = None
        # Walk real trading days <= day (calendar trading days when available,
        # weekdays fallback otherwise) rather than blind calendar dates.
        for d in _szse_candidate_days(day, cal, max_checks=6):
            try:
                dt_df = ak.stock_zt_pool_dtgc_em(date=d.strftime("%Y%m%d"))
                break
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)[:160]
                continue
        rows = [] if dt_df is None else dt_df.to_dict("records")
        data["dt_pool"] = [
            {
                "code": str(_pick(r, "代码") or "").strip(),
                "name": str(_pick(r, "名称") or "").strip(),
                "chg_pct": _round(_to_float(_pick(r, "涨跌幅")), 2),
                "continuous": _to_int(_pick(r, "连续跌停")),
                "industry": (str(_pick(r, "所属行业")).strip() if _pick(r, "所属行业") else None),
            }
            for r in rows
            if _pick(r, "代码")
        ]
        provenance["dt_pool"] = _prov("ok" if data["dt_pool"] else ("unavailable" if last_err is None else "unavailable"), len(data["dt_pool"]), last_err, _elapsed_ms(start))
    except Exception as exc:  # noqa: BLE001
        provenance["dt_pool"] = _prov(_classify_exc(exc), 0, str(exc)[:200], _elapsed_ms(start))

    # margin (两融): SSE + SZSE
    start = _now_ms()
    margin: dict[str, Any] = {}
    margin_err: str | None = None
    margin_count = 0
    try:
        sd, ed = _recent_window(7, end_date=day)
        sse = ak.stock_margin_sse(start_date=sd, end_date=ed)
        margin["sse"] = [] if sse is None else [
            {
                "date": _norm_date(_pick(r, "信用交易日期") or ""),
                "fin_balance_yi": _round(_to_float(_pick(r, "融资余额")) / 1e8 if _to_float(_pick(r, "融资余额")) is not None else None, 2),
                "fin_buy_yi": _round(_to_float(_pick(r, "融资买入额")) / 1e8 if _to_float(_pick(r, "融资买入额")) is not None else None, 2),
                "total_balance_yi": _round(_to_float(_pick(r, "融资融券余额")) / 1e8 if _to_float(_pick(r, "融资融券余额")) is not None else None, 2),
            }
            for r in sse.to_dict("records")
            if _pick(r, "信用交易日期")
        ]
        margin_count += len(margin["sse"])
    except Exception as exc:  # noqa: BLE001
        margin_err = str(exc)[:160]
    try:
        szse_row = None
        szse_date: str | None = None
        szse_err: str | None = None
        # Walk real trading days via TradingCalendar.prev_trading_day so Spring
        # Festival / long-holiday closures and Sundays cost zero wasted requests.
        for checked, d in enumerate(_szse_candidate_days(day, cal, max_checks=6), 1):
            if checked > 1:
                time.sleep(_SZSE_LOOKBACK_SLEEP_SEC)
            ds = d.strftime("%Y%m%d")
            try:
                szse = ak.stock_margin_szse(date=ds)
            except Exception as exc:  # noqa: BLE001
                szse_err = f"{type(exc).__name__}: {str(exc)[:140]}"
                if _is_szse_abort_error(exc):
                    break
                continue
            if szse is not None and len(szse) > 0:
                row = szse.iloc[0]
                if any(_to_float(_pick(row, k)) is not None for k in ("融资余额", "融资买入额", "融资融券余额")):
                    szse_row = row
                    szse_date = d.isoformat()
                    break
            szse_err = f"empty szse margin for {d.isoformat()}"

        def _szse_to_yi(val: Any) -> float | None:
            num = _to_float(val)
            if num is None:
                return None
            # SZSE API reports 亿元 directly (unlike SSE which reports 元); guard >1e6 for raw 元.
            return _round(num / 1e8 if abs(num) > 1e6 else num, 2)

        if szse_row is not None:
            margin["szse"] = {
                "date": szse_date,
                "fin_balance_yi": _szse_to_yi(_pick(szse_row, "融资余额")),
                "fin_buy_yi": _szse_to_yi(_pick(szse_row, "融资买入额")),
                "total_balance_yi": _szse_to_yi(_pick(szse_row, "融资融券余额")),
            }
            margin_count += 1
        else:
            margin["szse"] = {}
            if szse_err:
                margin_err = (margin_err + " | " if margin_err else "") + szse_err
    except Exception as exc:  # noqa: BLE001
        margin["szse"] = {}
        margin_err = (margin_err + " | " if margin_err else "") + f"{type(exc).__name__}: {str(exc)[:140]}"
    data["margin"] = margin
    provenance["margin"] = _prov("ok" if margin_count else "unavailable", margin_count, margin_err, _elapsed_ms(start))

    return data, provenance


# --------------------------------------------------------------------------- #
# 4. news -> sector linkage
# --------------------------------------------------------------------------- #
def _load_watchlist() -> dict[str, Any]:
    """Load watchlist config; fall back to the shipped default so linkage works offline."""
    default = {
        "sectors": ["半导体", "光伏", "创新药", "券商"],
        "keywords": ["设备", "存储", "光模块", "CPO", "组件", "集采", "并购", "两融"],
        "alias": {
            "半导体": ["芯片", "IC", "晶圆", "封测", "集成电路", "存储"],
            "光伏": ["组件", "硅料", "逆变器", "电池片", "光伏设备"],
            "创新药": ["生物医药", "临床", "BD", "License-out", "集采", "化学制药", "生物制品"],
            "券商": ["证券", "两融", "经纪", "投行"],
        },
    }
    try:
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        cfg_path = root / "config.yaml"
        if not cfg_path.exists():
            return default
        from tools.lib.config import load_config

        cfg = load_config(cfg_path)
        wl = cfg.get("watchlist") or {}
        if wl.get("sectors"):
            return wl
    except Exception:  # noqa: BLE001 - offline/test safety
        pass
    return default


def _match_watchlist(text: str, wl: dict[str, Any]) -> list[str]:
    matched: list[str] = []
    alias_map = wl.get("alias") or {}
    for sector in wl.get("sectors") or []:
        if sector in text:
            matched.append(sector)
            continue
        for alias in alias_map.get(sector) or []:
            if alias and alias in text:
                matched.append(sector)
                break
    return matched


def build_news_sector_links(
    news_items: list[dict],
    boards: list[dict],
    watchlist: dict[str, Any] | None = None,
) -> list[dict]:
    """Map each news item to the boards and watchlist sectors it relates to.

    Returns ``[{"news_title": str, "boards": [str], "sectors": [str]}]``. Board
    matching is by literal board-name containment plus a small keyword->board map;
    sector matching uses the configured watchlist (sectors + aliases).
    """
    wl = watchlist if watchlist is not None else _load_watchlist()
    board_names = [str(b.get("name") or "").strip() for b in boards if b.get("name")]
    board_name_set = set(board_names)

    out: list[dict] = []
    for item in news_items:
        title = str(item.get("title") or item.get("news_title") or "").strip()
        text = f"{title} {item.get('raw') or ''}"

        hit_boards: list[str] = []
        seen: set[str] = set()
        # 1) literal board-name containment
        for bn in board_names:
            if bn and bn in text and bn not in seen:
                seen.add(bn)
                hit_boards.append(bn)
        # 2) keyword -> related board expansion
        for kw, related in _KEYWORD_BOARD_MAP.items():
            if kw in text:
                for rel in related:
                    if rel in board_name_set and rel not in seen:
                        seen.add(rel)
                        hit_boards.append(rel)

        sectors = _match_watchlist(text, wl)

        out.append({"news_title": title, "boards": hit_boards, "sectors": sectors})
    return out


__all__ = [
    "fetch_announcements",
    "fetch_industry_boards_full",
    "fetch_fund_extras",
    "build_news_sector_links",
]
