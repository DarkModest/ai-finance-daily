"""Live market and news adapters wrapping akshare 1.20.x, efinance, easyquotation, and yfinance."""
from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import inspect
import json
import logging
import math
import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import MutableMapping
from datetime import date, datetime, timedelta
from typing import Any

log = logging.getLogger(__name__)

from tools.lib.constants import A_SHARE_INDEX_CODES, A_SHARE_INDICES, TZ_SHANGHAI, US_SYMBOLS
from tools.lib import http_client
from tools.lib.fetch_policy import (
    CaptchaError,
    ScopedDict,
    EmptyDataError,
    NonRetryableError,
    RetryableError,
    is_captcha_or_block,
    is_push2_block_error,
    is_push2_blocked,
    mark_push2_blocked,
    normalize_title,
    push2_blocked_reason,
    push2_breaker_scope,
    validate_index_row,
)

# Per-run cache for market_cn_extra.fetch_industry_boards_full(), scoped by fetch_run_scope().
_INDUSTRY_BOARDS_CACHE: contextvars.ContextVar[dict[str, tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]] | None] = (
    contextvars.ContextVar("industry_boards_cache", default=None)
)


_PROV_LOCK = threading.RLock()


_ScopedDict = ScopedDict


@contextlib.contextmanager
def fetch_run_scope():
    """Activate per-run adapter caches and push2 breaker scope (isolated per context)."""
    from tools.sources import overseas_multi as _overseas_multi

    token = _INDUSTRY_BOARDS_CACHE.set({})
    t_prov = LAST_SUB_PROVENANCE._push()
    t_extras = LAST_OVERSEAS_EXTRAS._push()
    t_om_extras = _overseas_multi.LAST_OVERSEAS_EXTRAS._push()
    t_meta = SECTORS_RUN_META._push()
    try:
        with push2_breaker_scope():
            yield
    finally:
        SECTORS_RUN_META._pop(t_meta)
        _overseas_multi.LAST_OVERSEAS_EXTRAS._pop(t_om_extras)
        LAST_OVERSEAS_EXTRAS._pop(t_extras)
        LAST_SUB_PROVENANCE._pop(t_prov)
        _INDUSTRY_BOARDS_CACHE.reset(token)


def _set_sub_provenance(key: str, value: dict[str, dict[str, Any]]) -> None:
    with _PROV_LOCK:
        cur = LAST_SUB_PROVENANCE.get(key)
        if isinstance(cur, dict):
            cur.clear()
            cur.update(value)
        else:
            LAST_SUB_PROVENANCE[key] = dict(value)


def _fetch_industry_boards_cached(market_cn_extra: Any) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    cache = _INDUSTRY_BOARDS_CACHE.get()
    if cache is not None and "value" in cache:
        raw, sub_prov = cache["value"]
        return copy.deepcopy(raw), copy.deepcopy(sub_prov)
    raw, sub_prov = market_cn_extra.fetch_industry_boards_full()
    raw_list = list(raw or [])
    prov_dict = dict(sub_prov or {})
    if cache is not None:
        cache["value"] = (copy.deepcopy(raw_list), copy.deepcopy(prov_dict))
    return raw_list, prov_dict


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return None
        return float(val)
    text = str(val).strip().replace(",", "").replace("%", "")
    if not text or text in ("-", "--", "nan", "NaN", "None", "null"):
        return None
    try:
        num = float(text)
        return None if (math.isnan(num) or math.isinf(num)) else num
    except ValueError:
        return None


def _to_int(val: Any) -> int | None:
    num = _to_float(val)
    return int(round(num)) if num is not None else None


def _round(val: float | None, digits: int = 2) -> float | None:
    return round(val, digits) if val is not None else None


def _check_df(df: Any, name: str) -> Any:
    if df is None or getattr(df, "empty", True):
        raise EmptyDataError(f"{name} returned empty data")
    return df


def _wrap_exc(exc: Exception, label: str) -> Exception:
    msg = str(exc)
    if is_captcha_or_block(msg):
        return CaptchaError(f"{label}: {msg}")
    lowered = msg.lower()
    if any(k in lowered for k in ("timeout", "timed out", "connection", "502", "503", "504", "429", "remote disconnected", "rate limit", "too many requests")):
        return RetryableError(f"{label}: {msg}")
    return exc


def _pick_col(df: Any, candidates: tuple[str, ...]) -> str | None:
    cols = [str(c) for c in df.columns]
    for cand in candidates:
        if cand in cols:
            return cand
    return None


def _now_iso() -> str:
    return datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")


def _extract_spot_index_items(df: Any, issue_date: str, asof: str) -> dict[str, dict[str, Any]]:
    code_col = _pick_col(df, ("代码", "code"))
    name_col = _pick_col(df, ("名称", "name"))
    val_col = _pick_col(df, ("最新价", "close", "price"))
    pct_col = _pick_col(df, ("涨跌幅", "chg_pct"))
    chg_col = _pick_col(df, ("涨跌额", "chg"))
    prev_col = _pick_col(df, ("昨收", "prev_close"))
    open_col = _pick_col(df, ("今开", "open"))
    high_col = _pick_col(df, ("最高", "high"))
    low_col = _pick_col(df, ("最低", "low"))
    amt_col = _pick_col(df, ("成交额", "amount"))
    if not (code_col and val_col):
        raise NonRetryableError("akshare index columns drifted")

    out: dict[str, dict[str, Any]] = {}
    lookup: dict[str, Any] = {}
    for _, row in df.iterrows():
        rcode = str(row[code_col]).strip()[-6:]
        if rcode not in lookup or (
            _to_float(lookup[rcode].get(val_col)) is None
            and _to_float(row.get(val_col)) is not None
        ):
            # Keep the first valid row for a code; never overwrite valid with NaN/None.
            lookup[rcode] = row
    for code, default_name, _ in A_SHARE_INDICES:
        r = lookup.get(code)
        if r is None:
            continue
        val = _to_float(r.get(val_col))
        prev = _to_float(r.get(prev_col)) if prev_col else None
        pct = _to_float(r.get(pct_col)) if pct_col else None
        chg = _to_float(r.get(chg_col)) if chg_col else None
        amt_raw = _to_float(r.get(amt_col)) if amt_col else None
        amt_yi = _round(amt_raw / 1e8, 1) if amt_raw is not None else None
        if pct is None and val is not None and prev and prev > 0:
            pct = (val / prev - 1.0) * 100.0
        if chg is None and val is not None and prev is not None:
            chg = val - prev
        item = {
            "code": code,
            "name": str(r.get(name_col) or default_name).strip() if name_col else default_name,
            "value": _round(val, 2),
            "chg": _round(chg, 2),
            "chg_pct": _round(pct, 2),
            "prev_close": _round(prev, 2),
            "open": _round(_to_float(r.get(open_col)) if open_col else None, 2),
            "high": _round(_to_float(r.get(high_col)) if high_col else None, 2),
            "low": _round(_to_float(r.get(low_col)) if low_col else None, 2),
            "amount_yi": amt_yi,
            "session_date": issue_date,
            "asof": asof,
        }
        if validate_index_row(item):
            out[code] = item
    return out


def _tencent_qt_payload(syms: list[str]) -> str:
    """Fetch raw qt.gtimg.cn text payload for explicit prefixed symbols."""
    url = "https://qt.gtimg.cn/q=" + ",".join(syms)
    resp = http_client.http_get(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
        timeout=8.0,
        source="tencent_qt",
        max_retries=1,
    )
    raw = resp.content if isinstance(getattr(resp, "content", None), (bytes, bytearray)) else None
    if raw is not None:
        return bytes(raw).decode("gbk", errors="replace")
    return str(resp.text or "")


def _tencent_session_date(text: Any, fallback: str) -> str:
    s = str(text or "").strip()
    m = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 8 and digits.startswith("20"):
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return fallback


def _parse_tencent_index_items(text: str, issue_date: str, asof: str) -> dict[str, dict[str, Any]]:
    by_code: dict[str, dict[str, Any]] = {}
    sym_to_code = {sina_sym: code for code, _name, sina_sym in A_SHARE_INDICES}
    default_names = {code: name for code, name, _s in A_SHARE_INDICES}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("v_") or "=" not in line or '"' not in line:
            continue
        key = line.split("=", 1)[0].strip()[2:]
        code = sym_to_code.get(key)
        if not code:
            continue
        vals = line.split('"', 2)[1].split("~")
        if len(vals) < 38:
            continue
        val = _to_float(vals[3])
        prev = _to_float(vals[4])
        if val is None or val <= 0 or prev is None or prev <= 0:
            continue
        amount_wan = _to_float(vals[37]) if len(vals) > 37 else None
        amt_yi = _round(amount_wan / 10000.0, 1) if amount_wan is not None else None
        is_stale = bool(amount_wan is not None and amount_wan == 0 and val == prev)
        sdate = _tencent_session_date(vals[30] if len(vals) > 30 else None, issue_date)
        pct = (val / prev - 1.0) * 100.0
        item = {
            "code": code,
            "name": str(vals[1] or default_names[code]).strip(),
            "value": _round(val, 2),
            "chg": _round(val - prev, 2),
            "chg_pct": _round(pct, 2),
            "prev_close": _round(prev, 2),
            "open": _round(_to_float(vals[5]), 2),
            "high": _round(_to_float(vals[33]) if len(vals) > 33 else None, 2),
            "low": _round(_to_float(vals[34]) if len(vals) > 34 else None, 2),
            "amount_yi": amt_yi if (amt_yi is not None and amt_yi >= 0) else None,
            "session_date": sdate,
            "is_stale": is_stale,
            "asof": asof,
        }
        if validate_index_row(item):
            by_code[code] = item
    return by_code


def fetch_indices_tencent(issue_date: str) -> list[dict[str, Any]]:
    """A股指数主源：腾讯 qt.gtimg.cn 实时行情（含 amount_yi 与 is_stale，不走东财 push2）。"""
    syms = [sina_sym for _code, _name, sina_sym in A_SHARE_INDICES]
    try:
        text = _tencent_qt_payload(syms)
    except Exception as exc:
        raise _wrap_exc(exc, "tencent.qt.gtimg") from exc
    by_code = _parse_tencent_index_items(text, issue_date, _now_iso())
    rows = [by_code[c] for c in A_SHARE_INDEX_CODES if c in by_code]
    if len(rows) < len(A_SHARE_INDEX_CODES):
        raise EmptyDataError(
            f"tencent indices incomplete: got {len(rows)}/{len(A_SHARE_INDEX_CODES)} codes={[r['code'] for r in rows]}"
        )
    return rows


def _sina_index_payload(syms: list[str]) -> str:
    """Fetch direct Sina hq.sinajs.cn payload with mandatory finance.sina.com.cn Referer."""
    url = "https://hq.sinajs.cn/list=" + ",".join(syms)
    resp = http_client.http_get(
        url,
        referer="https://finance.sina.com.cn/",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=8.0,
        source="sina_hq",
        max_retries=1,
    )
    raw = resp.content if isinstance(getattr(resp, "content", None), (bytes, bytearray)) else None
    if raw is not None:
        return bytes(raw).decode("gbk", errors="replace")
    return str(resp.text or "")


def fetch_indices_sina(issue_date: str) -> list[dict[str, Any]]:
    """A股指数互备源：新浪 hq.sinajs.cn（带 Referer，不走东财 push2）。"""
    syms = [sina_sym for _code, _name, sina_sym in A_SHARE_INDICES]
    try:
        content = _sina_index_payload(syms)
    except Exception as exc:
        raise _wrap_exc(exc, "sina.hq") from exc
    default_names = {code: name for code, name, _s in A_SHARE_INDICES}
    by_sym = {sina_sym: code for code, _name, sina_sym in A_SHARE_INDICES}
    out: dict[str, dict[str, Any]] = {}
    asof = _now_iso()
    for line in (content or "").splitlines():
        line = line.strip()
        if not line.startswith("var hq_str_") or "=" not in line or '"' not in line:
            continue
        sym = line.split("=", 1)[0].replace("var hq_str_", "").strip()
        code = by_sym.get(sym)
        if not code:
            continue
        body = line.split('"', 2)[1]
        if not body:
            continue
        parts = body.split(",")
        if len(parts) < 10:
            continue
        val = _to_float(parts[3])
        prev = _to_float(parts[2])
        if val is None or val <= 0 or prev is None or prev <= 0:
            continue
        amt_raw = _to_float(parts[9])
        amt_yi = _round(amt_raw / 1e8, 1) if (amt_raw is not None and amt_raw > 0) else None
        sdate = parts[30][:10] if len(parts) > 30 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[30][:10]) else issue_date
        item = {
            "code": code,
            "name": str(parts[0] or default_names[code]).strip(),
            "value": _round(val, 2),
            "chg": _round(val - prev, 2),
            "chg_pct": _round((val / prev - 1.0) * 100.0, 2),
            "prev_close": _round(prev, 2),
            "open": _round(_to_float(parts[1]), 2),
            "high": _round(_to_float(parts[4]), 2),
            "low": _round(_to_float(parts[5]), 2),
            "amount_yi": amt_yi,
            "session_date": sdate,
            "is_stale": bool(amt_raw == 0 and val == prev) if amt_raw is not None else False,
            "asof": asof,
        }
        if validate_index_row(item):
            out[code] = item
    rows = [out[c] for c in A_SHARE_INDEX_CODES if c in out]
    if len(rows) < 3:
        raise EmptyDataError(f"sina indices incomplete: got {len(rows)}/{len(A_SHARE_INDEX_CODES)}")
    return rows


def fetch_indices_akshare(issue_date: str) -> list[dict[str, Any]]:
    import akshare as ak

    if is_push2_blocked("push2"):
        raise NonRetryableError(f"push2_blocked: skipped index_zh_spot_em ({push2_blocked_reason('push2')})")
    fn = getattr(ak, "index_zh_spot_em", None) or getattr(ak, "stock_zh_index_spot_em")
    # Default symbol="上证系列指数" only returns SH indices and drops 399006/899050.
    # "沪深重要指数" covers core SH+SZ/BJ indices; query per-market lists for any gaps.
    try:
        main_df = _check_df(fn(symbol="沪深重要指数"), "akshare.index_zh_spot_em(沪深重要指数)")
    except Exception as exc:
        if is_push2_block_error(exc):
            mark_push2_blocked(f"index_zh_spot_em: {exc}", host="push2")
        raise _wrap_exc(exc, "akshare.index_zh_spot_em") from exc

    asof = _now_iso()
    by_code: dict[str, dict[str, Any]] = _extract_spot_index_items(main_df, issue_date, asof)
    supplementary = (
        ("上证系列指数", ("000001", "000680", "000688")),
        ("深证系列指数", ("399006",)),
    )
    for supp_sym, wanted_codes in supplementary:
        if len(by_code) >= len(A_SHARE_INDEX_CODES) or is_push2_blocked("push2"):
            break
        if not (set(A_SHARE_INDEX_CODES) - set(by_code)) & set(wanted_codes):
            continue
        try:
            extra_df = fn(symbol=supp_sym)
            if extra_df is not None and not getattr(extra_df, "empty", True):
                for k, v in _extract_spot_index_items(extra_df, issue_date, asof).items():
                    by_code.setdefault(k, v)
        except Exception as exc:  # noqa: BLE001 - supplementary list is best effort
            log.warning("akshare supplementary index_zh_spot_em(%s) failed: %s", supp_sym, exc)
            if is_push2_block_error(exc):
                mark_push2_blocked(f"index_zh_spot_em({supp_sym}): {exc}", host="push2")
                break

    rows = [by_code[c] for c in A_SHARE_INDEX_CODES if c in by_code]
    if len(rows) < len(A_SHARE_INDEX_CODES):
        got_codes = [r["code"] for r in rows]
        raise EmptyDataError(
            f"akshare indices incomplete: got {len(rows)}/{len(A_SHARE_INDEX_CODES)} codes={got_codes}"
        )
    return rows


def fetch_indices_akshare_daily(issue_date: str) -> list[dict[str, Any]]:
    import akshare as ak

    if is_push2_blocked("push2his"):
        raise NonRetryableError(f"push2_blocked: skipped index_zh_daily_em ({push2_blocked_reason('push2his')})")
    # akshare 1.20.44+ renamed stock_zh_index_daily_em -> index_zh_daily_em.
    fn = getattr(ak, "index_zh_daily_em", None) or getattr(ak, "stock_zh_index_daily_em", None)
    if fn is None:
        raise NonRetryableError("akshare missing index_zh_daily_em and stock_zh_index_daily_em")

    rows: list[dict[str, Any]] = []
    asof = _now_iso()
    last_err: str | None = None
    for code, name, sina_sym in A_SHARE_INDICES:
        try:
            df = _check_df(fn(symbol=sina_sym), f"akshare.daily.{sina_sym}")
        except Exception as exc:
            last_err = f"{sina_sym}: {type(exc).__name__}: {str(exc)[:140]}"
            log.warning("akshare daily index %s failed: %s: %s", sina_sym, type(exc).__name__, exc)
            if is_push2_block_error(exc):
                mark_push2_blocked(f"index_zh_daily_em.{sina_sym}: {exc}", host="push2his")
                break
            continue
        if len(df) < 2:
            continue
        last = df.iloc[-1]
        prev = df.iloc[-2]
        val = _to_float(last.get("close"))
        prev_c = _to_float(prev.get("close"))
        amt_raw = _to_float(last.get("amount"))
        if val is None or prev_c is None or prev_c <= 0:
            continue
        pct = (val / prev_c - 1.0) * 100.0
        item = {
            "code": code,
            "name": name,
            "value": _round(val, 2),
            "chg": _round(val - prev_c, 2),
            "chg_pct": _round(pct, 2),
            "prev_close": _round(prev_c, 2),
            "open": _round(_to_float(last.get("open")), 2),
            "high": _round(_to_float(last.get("high")), 2),
            "low": _round(_to_float(last.get("low")), 2),
            "amount_yi": _round(amt_raw / 1e8, 1) if amt_raw is not None else None,
            "session_date": str(last.get("date", issue_date))[:10],
            "asof": asof,
        }
        if validate_index_row(item):
            rows.append(item)
    if len(rows) < 3:
        detail = f" (last error: {last_err})" if last_err else ""
        raise EmptyDataError(f"akshare daily indices incomplete: got {len(rows)}/5{detail}")
    return rows


def fetch_indices_easyquotation(issue_date: str) -> list[dict[str, Any]]:
    import easyquotation

    q = easyquotation.use("sina")
    try:
        # easyquotation's Sina class hardcodes cleartext http:// URLs; use https:// instead.
        base_cls = type(q)
        if "easyquotation" in str(getattr(base_cls, "__module__", "")):
            class _HttpsSinaQuotation(base_cls):  # type: ignore[misc, valid-type]
                @property
                def stock_api(self) -> str:
                    return f"https://hq.sinajs.cn/rn={int(time.time() * 1000)}&list="

                def _get_headers(self) -> dict[str, str]:
                    hdrs = dict(super()._get_headers())
                    hdrs["Referer"] = "https://finance.sina.com.cn/"
                    return hdrs

            q_https = _HttpsSinaQuotation.__new__(_HttpsSinaQuotation)
            q_https.__dict__.update(getattr(q, "__dict__", {}))
            q = q_https
    except Exception:  # noqa: BLE001 - keep original client if override unsupported
        pass
    syms = [sym for _, _, sym in A_SHARE_INDICES]
    try:
        raw = q.stocks(syms, prefix=True)
    except Exception as exc:
        raise _wrap_exc(exc, "easyquotation.sina") from exc
    if not isinstance(raw, dict) or not raw:
        raise EmptyDataError("easyquotation.sina returned empty dict")

    asof = _now_iso()
    rows: list[dict[str, Any]] = []
    for code, name, sym in A_SHARE_INDICES:
        entry = raw.get(sym) or raw.get(code)
        if not isinstance(entry, dict):
            continue
        val = _to_float(entry.get("now"))
        prev = _to_float(entry.get("close"))
        vol_amt = _to_float(entry.get("volume"))
        if val is None or prev is None or prev <= 0:
            continue
        pct = (val / prev - 1.0) * 100.0
        item = {
            "code": code,
            "name": name,
            "value": _round(val, 2),
            "chg": _round(val - prev, 2),
            "chg_pct": _round(pct, 2),
            "prev_close": _round(prev, 2),
            "open": _round(_to_float(entry.get("open")), 2),
            "high": _round(_to_float(entry.get("high")), 2),
            "low": _round(_to_float(entry.get("low")), 2),
            "amount_yi": _round(vol_amt / 1e8, 1) if (vol_amt is not None and vol_amt > 0) else None,
            "session_date": str(entry.get("date") or issue_date)[:10],
            "asof": asof,
        }
        if validate_index_row(item):
            rows.append(item)
    if len(rows) < 3:
        raise EmptyDataError(f"easyquotation indices incomplete: got {len(rows)}/5")
    return rows


def fetch_turnover_amounts() -> dict[str, Any]:
    """SH+SZ current turnover amounts (亿元) powering the 两市成交额 figure.

    Decoupled from A_SHARE_INDICES so 深证成指 can leave the displayed index set
    without losing the turnover total. Returns {"sh_yi", "sz_yi"}; None per side.
    """
    from tools.sources.turnover import fetch_live_sh_sz_amounts

    return fetch_live_sh_sz_amounts()


def fetch_sectors_akshare() -> list[dict[str, Any]]:
    """Primary THS industry board summary (avoids Eastmoney push2 throttling), fallback EM."""
    import akshare as ak

    df = None
    last_exc: Exception | None = None
    candidates = [
        ("akshare.stock_board_industry_summary_ths", lambda: ak.stock_board_industry_summary_ths()),
    ]
    if not is_push2_blocked("push2"):
        candidates.append(("akshare.stock_board_industry_name_em", lambda: ak.stock_board_industry_name_em()))
    for label, fn in candidates:
        try:
            df = _check_df(fn(), label)
            break
        except Exception as exc:
            if label == "akshare.stock_board_industry_name_em" and is_push2_block_error(exc):
                mark_push2_blocked(f"sectors_em: {exc}", host="push2")
            last_exc = _wrap_exc(exc, label)
    if df is None:
        assert last_exc is not None
        raise last_exc

    name_col = _pick_col(df, ("板块", "板块名称"))
    code_col = _pick_col(df, ("板块代码", "序号"))
    pct_col = _pick_col(df, ("涨跌幅",))
    up_col = _pick_col(df, ("上涨家数",))
    dn_col = _pick_col(df, ("下跌家数",))
    tr_col = _pick_col(df, ("换手率",))
    amt_col = _pick_col(df, ("总成交额", "成交额"))
    net_col = _pick_col(df, ("净流入",))
    leader_col = _pick_col(df, ("领涨股", "领涨股票"))
    leader_pct_col = _pick_col(df, ("领涨股-涨跌幅", "领涨股票-涨跌幅"))
    if not (name_col and pct_col) or len(df) < 30:
        raise EmptyDataError(f"industry board rows insufficient: {len(df)}")

    out: list[dict[str, Any]] = []
    for _, r in df.iterrows():
        pct = _to_float(r.get(pct_col))
        if pct is None or not (-30.0 <= pct <= 30.0):
            continue
        out.append(
            {
                "code": str(r.get(code_col) or "").strip() if code_col else "",
                "name": str(r.get(name_col)).strip(),
                "chg_pct": _round(pct, 2),
                "up_count": _to_int(r.get(up_col)) if up_col else None,
                "down_count": _to_int(r.get(dn_col)) if dn_col else None,
                "turnover_yi": _round(_to_float(r.get(amt_col)), 1) if amt_col else None,
                "turnover_rate_pct": _round(_to_float(r.get(tr_col)), 2) if tr_col else None,
                "leader_name": str(r.get(leader_col)).strip() if leader_col and r.get(leader_col) is not None else None,
                "leader_chg_pct": _round(_to_float(r.get(leader_pct_col)), 2) if leader_pct_col else None,
                "main_net_yi": _round(_to_float(r.get(net_col)), 1) if net_col else None,
            }
        )
    out.sort(key=lambda x: (x["chg_pct"] is not None, x["chg_pct"] or -999), reverse=True)
    # FULL industry coverage: do NOT truncate to 20 (root cause of "only top 20 sectors").
    return out


LEGU_MARKET_ACTIVITY_URL = "https://legulegu.com/stockdata/market-activity"
_LEGU_CHART_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']marketActivityChartData["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
_LEGU_DATE_RE = re.compile(r"(?:数据日期|更新时间[：:])\s*(\d{4}-\d{2}-\d{2})")
_LEGU_LD_DATE_RE = re.compile(r'"dateModified"\s*:\s*"(\d{4}-\d{2}-\d{2})"')


def parse_legulegu_market_activity_html(html_text: str) -> dict[str, Any]:
    """Parse breadth metrics from the redesigned legulegu market-activity HTML page.

    Reads the embedded ``#marketActivityChartData`` JSON payload first and fills
    any missing fields from ``.ma-metric-card`` DOM cards. Keeps ``total_stocks``
    aligned with ``up + down + flat`` (excluding suspended stocks), matching the
    legacy ``akshare.stock_market_activity_legu`` contract.
    """
    if not html_text or not html_text.strip():
        raise EmptyDataError("legulegu.html returned empty body")
    if is_captcha_or_block(html_text):
        raise CaptchaError("legulegu.html blocked or captcha")

    chart_data: dict[str, Any] = {}
    m_json = _LEGU_CHART_DATA_RE.search(html_text)
    if m_json:
        raw_json = m_json.group(1).strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    chart_data = parsed
            except json.JSONDecodeError:
                chart_data = {}

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "html.parser")
    cards: dict[str, str] = {}
    for card_el in soup.select(".ma-metric-card"):
        # Extract label + value strictly inside the same card container so a card
        # missing its <strong> can never steal the next card's value.
        label_el = card_el.select_one(".ma-metric-label")
        val_el = card_el.select_one(".ma-metric-value")
        if label_el is None or val_el is None:
            continue
        label = label_el.get_text(" ", strip=True)
        val_txt = val_el.get_text(" ", strip=True)
        if label and label not in cards:
            cards[label] = val_txt

    def pick_int(json_key: str, card_key: str) -> int | None:
        val = _to_int(chart_data.get(json_key)) if json_key in chart_data else None
        if val is not None:
            return val
        return _to_int(cards.get(card_key))

    up = pick_int("totalUp", "上涨")
    down = pick_int("totalDown", "下跌")
    flat = pick_int("priceStop", "平盘")
    paused = pick_int("pricePaused", "停牌")
    limit_up = pick_int("limitUp", "涨停")
    limit_down = pick_int("limitDown", "跌停")
    real_limit_up = pick_int("realLimitUp", "真实涨停")
    real_limit_down = pick_int("realLimitDown", "真实跌停")

    if up is None or down is None or flat is None:
        raise NonRetryableError(
            f"legulegu.html missing core metrics: up={up}, down={down}, flat={flat}"
        )
    if up < 0 or down < 0 or flat < 0 or (up + down + flat) == 0:
        raise NonRetryableError(
            f"legulegu.html invalid core metrics: up={up}, down={down}, flat={flat}"
        )

    m_date = _LEGU_DATE_RE.search(html_text) or _LEGU_LD_DATE_RE.search(html_text)
    stat_date = m_date.group(1) if m_date else None

    result: dict[str, Any] = {
        "up": up,
        "down": down,
        "flat": flat,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "limit_broken": None,
        "limit_up_estimated": False,
        "total_stocks": up + down + flat,
        "source": "legulegu.html",
    }
    if paused is not None and paused >= 0:
        result["paused"] = paused
    if real_limit_up is not None and real_limit_up >= 0:
        result["real_limit_up"] = real_limit_up
    if real_limit_down is not None and real_limit_down >= 0:
        result["real_limit_down"] = real_limit_down
    if stat_date:
        result["stat_date"] = stat_date
    return result


def fetch_breadth_legulegu_html(timeout: float = 15.0) -> dict[str, Any]:
    import requests

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        resp = requests.get(LEGU_MARKET_ACTIVITY_URL, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except Exception as exc:
        raise _wrap_exc(exc, "legulegu.html") from exc
    return parse_legulegu_market_activity_html(resp.content.decode("utf-8", errors="replace"))


def fetch_breadth_akshare() -> dict[str, Any]:
    try:
        import akshare as ak

        df = _check_df(ak.stock_market_activity_legu(), "akshare.stock_market_activity_legu")
        kv = {str(r.iloc[0]).strip(): r.iloc[1] for _, r in df.iterrows()}
        up = _to_int(kv.get("上涨"))
        down = _to_int(kv.get("下跌"))
        flat = _to_int(kv.get("平盘"))
        limit_up = _to_int(kv.get("涨停"))
        limit_down = _to_int(kv.get("跌停"))
        if up is None or down is None or flat is None:
            raise NonRetryableError(f"legu missing core keys: {list(kv.keys())[:8]}")
        return {
            "up": up,
            "down": down,
            "flat": flat,
            "limit_up": limit_up,
            "limit_down": limit_down,
            "limit_broken": None,
            "limit_up_estimated": False,
            "total_stocks": up + down + flat,
        }
    except Exception as exc:
        wrapped = _wrap_exc(exc, "akshare.stock_market_activity_legu")
        if isinstance(wrapped, CaptchaError):
            raise wrapped from exc
        # akshare 1.20.94 relies on pd.read_html against a table-less redesigned page;
        # fall back to parsing the current legulegu HTML/JSON payload directly.
        try:
            return fetch_breadth_legulegu_html()
        except CaptchaError:
            raise
        except Exception as fb_exc:
            raise _wrap_exc(fb_exc, "legulegu.html") from fb_exc


CLS_EMOTION_URL = "https://x-quote.cls.cn/v2/quote/a/stock/emotion"
CLS_POOL_URL = "https://x-quote.cls.cn/quote/index/up_down_analysis"
CLS_REFERER = "https://www.cls.cn/"
THS_LIMIT_UP_POOL_URL = "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
_CLS_POOL_TYPES = {"up": "up_pool", "streak": "continuous_up_pool", "broken": "up_open_pool", "down": "down_pool"}


def _cls_signed_params(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"app": "CailianpressWeb", "os": "web", "sv": "8.7.9"}
    if extra:
        params.update(extra)
    qs = urllib.parse.urlencode(sorted((str(k), str(v)) for k, v in params.items()))
    sha = hashlib.sha1(qs.encode("utf-8")).hexdigest()
    params["sign"] = hashlib.md5(sha.encode("utf-8")).hexdigest()
    return params


def _cls_get_json(url: str, params: dict[str, Any]) -> Any:
    resp = http_client.http_get(
        url,
        params=params,
        referer=CLS_REFERER,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=8.0,
        source="cls_quote",
        max_retries=1,
    )
    return resp.json()


def parse_cls_emotion_payload(payload: Any) -> dict[str, Any]:
    """Parse CLS emotion payload; limit_up uses 含 ST 的 up_num, limit_up_ex_st = up_ratio_num."""
    if not isinstance(payload, dict):
        raise EmptyDataError("cls emotion payload is not an object")
    code = payload.get("code")
    if code != 200 and str(code) != "200":
        raise EmptyDataError(f"cls emotion code={code!r}")
    data = payload.get("data")
    udd = data.get("up_down_dis") if isinstance(data, dict) else None
    if not isinstance(udd, dict):
        raise EmptyDataError("cls emotion up_down_dis missing")

    up = _to_int(udd.get("rise_num"))
    down = _to_int(udd.get("fall_num"))
    flat = _to_int(udd.get("flat_num"))
    limit_up = _to_int(udd.get("up_num"))
    if up is None or down is None or flat is None or limit_up is None:
        raise EmptyDataError("cls emotion missing core count fields")
    if min(up, down, flat, limit_up) < 0 or (up + down + flat) <= 0:
        raise NonRetryableError(f"cls emotion invalid core counts: {up}/{down}/{flat}/{limit_up}")

    limit_down = _to_int(udd.get("down_num"))
    limit_up_ex_st = _to_int(udd.get("up_ratio_num"))
    paused = _to_int(udd.get("suspend_num"))
    limit_broken = _to_int(udd.get("up_open_num"))
    for val in (limit_down, limit_up_ex_st, paused, limit_broken):
        if val is not None and val < 0:
            raise NonRetryableError(f"cls emotion negative optional count: {val}")

    out: dict[str, Any] = {
        "up": up,
        "down": down,
        "flat": flat,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "limit_broken": limit_broken,
        "limit_up_estimated": False,
        "total_stocks": up + down + flat,
        "limit_up_ex_st": limit_up_ex_st,
        "source": "cls",
    }
    if paused is not None:
        out["paused"] = paused
    return out


def fetch_breadth_cls_emotion() -> dict[str, Any]:
    payload = _cls_get_json(CLS_EMOTION_URL, _cls_signed_params())
    return parse_cls_emotion_payload(payload)


def limit_pool_cls(kind: str = "up") -> list[dict[str, Any]]:
    """财联社涨停/炸板/跌停池备胎（含 ST，只有最近一个交易日）。"""
    if kind not in _CLS_POOL_TYPES:
        raise ValueError(f"kind must be one of {sorted(_CLS_POOL_TYPES)}")
    params = _cls_signed_params({"type": _CLS_POOL_TYPES[kind], "way": "last_px", "rever": 1})
    payload = _cls_get_json(CLS_POOL_URL, params)
    if not isinstance(payload, dict) or str(payload.get("code")) != "200":
        raise EmptyDataError(f"cls pool {kind} bad code={payload.get('code') if isinstance(payload, dict) else None}")
    data = payload.get("data")
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise EmptyDataError(f"cls pool {kind} data is not a list of objects")
    for rec in data:
        ns = _to_int(rec.get("num_stocks"))
        if ns is not None and ns != len(data):
            raise NonRetryableError(f"cls pool {kind} self-reported {ns} rows, got {len(data)}")
    return data


def _breadth_from_cls_pools() -> dict[str, Any]:
    up_rows = limit_pool_cls("up")
    down_rows = limit_pool_cls("down")
    limit_broken: int | None = None
    try:
        limit_broken = len(limit_pool_cls("broken"))
    except Exception:
        limit_broken = None
    limit_up = len(up_rows)
    limit_up_ex_st = sum(1 for r in up_rows if str(r.get("is_st", "")).strip() != "1")
    stat_dates = sorted({str(r.get("time"))[:10] for r in up_rows if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(r.get("time") or "")[:10])})
    out: dict[str, Any] = {
        "up": None,
        "down": None,
        "flat": None,
        "limit_up": limit_up,
        "limit_down": len(down_rows),
        "limit_broken": limit_broken,
        "limit_up_estimated": False,
        "total_stocks": None,
        "limit_up_ex_st": limit_up_ex_st,
        "source": "cls_pool",
    }
    if len(stat_dates) == 1:
        out["stat_date"] = stat_dates[0]
    return out


def _ths_limit_up_pool_rows(date_compact: str | None = None) -> list[dict[str, Any]]:
    params = {
        "page": 1,
        "limit": 200,
        "field": "199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004",
        "filter": "HS,GEM2STAR",
        "order_field": "330324",
        "order_type": "0",
    }
    if date_compact:
        params["date"] = date_compact
    resp = http_client.http_get(
        THS_LIMIT_UP_POOL_URL,
        params=params,
        headers={"User-Agent": "Mozilla/5.0"},
        referer="https://data.10jqka.com.cn/",
        timeout=8.0,
        source="ths_limit_up_pool",
        max_retries=1,
    )
    payload = resp.json()
    info = ((payload or {}).get("data") or {}).get("info") if isinstance(payload, dict) else None
    if not isinstance(info, list):
        raise EmptyDataError("ths limit_up_pool missing data.info list")
    return [r for r in info if isinstance(r, dict)]


def _breadth_from_ths_limit_pool() -> dict[str, Any]:
    rows = _ths_limit_up_pool_rows(datetime.now(TZ_SHANGHAI).strftime("%Y%m%d"))
    if not rows:
        raise EmptyDataError("ths limit_up_pool returned empty info")
    return {
        "up": None,
        "down": None,
        "flat": None,
        "limit_up": len(rows),
        "limit_down": None,
        "limit_broken": None,
        "limit_up_estimated": False,
        "total_stocks": None,
        "limit_up_ex_st": None,
        "source": "ths_limit_up_pool",
    }


def fetch_breadth_full() -> dict[str, Any]:
    """静态构建市场宽度主链：CLS emotion（涨停含 ST up_num）-> CLS 池 / 同花顺涨停池 -> legulegu.html 冷备。

    任何上游失败都向下一级降级，缺失宽度项保留 None（绝不补 0）；全部失败抛 EmptyDataError。
    """
    errors: list[str] = []
    for label, fn in (
        ("cls", fetch_breadth_cls_emotion),
        ("cls_pool", _breadth_from_cls_pools),
        ("ths_limit_up_pool", _breadth_from_ths_limit_pool),
        ("legulegu.html", fetch_breadth_legulegu_html),
    ):
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001 - breadth chain must fall through to cold backup
            errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:100]}")
            continue
        if isinstance(res, dict) and (res.get("limit_up") is not None or res.get("up") is not None):
            res.setdefault("limit_up_ex_st", None)
            res.setdefault("limit_broken", None)
            return res
        errors.append(f"{label}: missing limit_up")
    raise EmptyDataError("all breadth sources failed: " + "; ".join(errors))


def fetch_sentiment_akshare(issue_date: str, limit_up: int | None) -> dict[str, Any]:
    import akshare as ak

    compact = issue_date.replace("-", "")
    max_streak = None
    limit_broken = None
    limit_up_count = limit_up
    if not is_push2_blocked("push2ex"):
        try:
            zt = ak.stock_zt_pool_em(date=compact)
            if zt is not None and not zt.empty:
                if "连板数" in zt.columns:
                    vals = [_to_int(v) for v in zt["连板数"].tolist()]
                    vals = [v for v in vals if v is not None]
                    max_streak = max(vals) if vals else None
                limit_up_count = len(zt)
        except Exception as exc:
            if is_push2_block_error(exc):
                mark_push2_blocked(f"stock_zt_pool_em: {exc}", host="push2ex")
    if not is_push2_blocked("push2ex"):
        try:
            zb = ak.stock_zt_pool_zbgc_em(date=compact)
            if zb is not None:
                limit_broken = len(zb)
        except Exception as exc:
            if is_push2_block_error(exc):
                mark_push2_blocked(f"stock_zt_pool_zbgc_em: {exc}", host="push2ex")
    seal_rate = None
    if limit_up_count is not None and limit_broken is not None and (limit_up_count + limit_broken) > 0:
        seal_rate = round(limit_up_count / (limit_up_count + limit_broken) * 100.0, 1)
    if max_streak is None and limit_broken is None and seal_rate is None:
        raise EmptyDataError("zt/zbgc pools returned no sentiment data")
    return {
        "money_effect_pct": None,
        "seal_rate_pct": seal_rate,
        "max_streak": max_streak,
        "limit_up_count": limit_up_count,
        "limit_broken": limit_broken,
    }


# 北向单日净买入额自 2024-08-19 起停止披露；成交额/持股口径仍在，但都不是"净买入"，
# 按"绝不伪造、不补 0"原则，north_net_yi 缺省为 None + unavailable，并写明原因。
NORTH_UNAVAILABLE_REASON = (
    "2024-08-19 起交易所停止披露北向单日净买入额（接口返回 0/null），"
    "净买入口径不可得，故标 null 不补 0；北向成交额等替代口径见 north_turnover_yi"
)


class Push2RateLimited(RuntimeError):
    """东方财富 push2 行情服务器在短时间内限流/断开连接（RemoteDisconnected）。"""


def _main_flow_push2() -> dict[str, Any] | None:
    """东方财富 push2 大盘资金流（全市场口径：沪深两市主力净额）。

    数据源为 push2his ``qt/stock/fflow/daykline``，secid=1.000001 & secid2=0.399001，
    取最新一根 kline 的 f52（主力净流入-净额，单位元）与 f57（净占比）。
    被 IP 限流时抛 :class:`Push2RateLimited`，由上层降级到 akshare/efinance，不在此重试。
    """
    if is_push2_blocked("push2his"):
        raise Push2RateLimited(f"push2_blocked: skipped ({push2_blocked_reason('push2his')})")
    params = {
        "lmt": "0",
        "klt": "101",
        "secid": "1.000001",
        "secid2": "0.399001",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": str(int(time.time() * 1000)),
    }
    url = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
            "Referer": "https://data.eastmoney.com/",
            "Accept": "application/json, text/plain, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 (固定 https 主机)
            raw_body = resp.read().decode("utf-8", "replace")
    except Exception as exc:
        # Only confirmed rate-limit/block/timeout/disconnect trips push2_blocked;
        # HTTP 404 and other ordinary errors degrade locally without tripping it.
        if is_push2_block_error(exc):
            mark_push2_blocked(f"push2 daykline: {exc}", host="push2his")
            raise Push2RateLimited(f"push2 daykline 连接失败: {exc}") from exc
        raise

    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        # Bad JSON body (e.g. HTML error page or truncated body) is not proof of a block.
        raise ValueError(f"push2 daykline: bad json body ({exc})") from exc

    klines = ((payload or {}).get("data") or {}).get("klines") or []
    if not klines:
        return None
    parts = str(klines[-1]).split(",")
    if len(parts) < 7:
        return None
    main_raw = _to_float(parts[1])  # f52 主力净流入-净额（元）
    pct_raw = _to_float(parts[6])   # f57 主力净流入-净占比
    if main_raw is None:
        return None
    main_yi = main_raw / 1e8
    if abs(main_yi) > 2000:  # 全市场主力日净额的合理上界，异常则丢弃
        return None
    return {
        "main_net_yi": _round(main_yi, 1),
        "main_net_pct": _round(pct_raw, 2) if pct_raw is not None and -30 <= pct_raw <= 30 else None,
        "main_net_date": (parts[0][:10] or None),
    }


def _main_flow_akshare() -> dict[str, Any] | None:
    """akshare 大盘资金流（stock_fund_flow_market_em，同为东财 push2his 口径）。"""
    import akshare as ak

    if is_push2_blocked("push2his"):
        raise Push2RateLimited(f"push2_blocked: skipped stock_fund_flow_market_em ({push2_blocked_reason('push2his')})")
    fn = getattr(ak, "stock_fund_flow_market_em", None) or getattr(ak, "stock_market_fund_flow", None)
    if fn is None:
        return None
    try:
        df = fn()
    except Exception as exc:
        if is_push2_block_error(exc):
            mark_push2_blocked(f"stock_fund_flow_market_em: {exc}", host="push2his")
            raise Push2RateLimited(f"stock_fund_flow_market_em blocked: {exc}") from exc
        raise
    if df is None or getattr(df, "empty", True):
        return None
    last = df.iloc[-1]
    net_col = _pick_col(df, ("主力净流入-净额",))
    pct_col = _pick_col(df, ("主力净流入-净占比",))
    net_raw = _to_float(last.get(net_col)) if net_col else None
    pct_raw = _to_float(last.get(pct_col)) if pct_col else None
    if net_raw is None:
        return None
    net_yi = net_raw / 1e8 if abs(net_raw) > 1e5 else net_raw
    if abs(net_yi) > 2000:
        return None
    return {
        "main_net_yi": _round(net_yi, 1),
        "main_net_pct": _round(pct_raw, 2) if pct_raw is not None and -30 <= pct_raw <= 30 else None,
        "main_net_date": str(last.get("日期") or "")[:10] or None,
    }


def _main_flow_efinance() -> dict[str, Any] | None:
    """efinance 兜底：对全 A 实时行情的主力净流入(f52)求和，得到全市场主力净额。

    说明（R-P3-08）：指数侧 efinance 源已移除，但大盘主力资金流仍有意保留
    efinance 实时行情求和作为最后一级降级兜底，属于预期行为，勿删除。
    """
    import efinance as ef

    df = ef.stock.get_realtime_quotes()
    if df is None or getattr(df, "empty", True):
        return None
    col = next((c for c in df.columns if "主力净流入" in str(c)), None)
    if col is None:
        return None
    import pandas as pd

    vals = pd.to_numeric(df[col], errors="coerce").dropna()
    if vals.empty:
        return None
    total_yi = float(vals.sum()) / 1e8
    if abs(total_yi) > 2000:
        return None
    return {"main_net_yi": _round(total_yi, 1), "main_net_pct": None, "main_net_date": None}


def _hsgt_summary() -> dict[str, Any]:
    """沪深港通资金方向汇总（东财 datacenter，可达）；北向净买入停披露 -> 保留 unavailable。"""
    import akshare as ak

    res: dict[str, Any] = {
        "south_net_yi": None,
        "north_net_yi": None,
        "north_available": False,
        "north_status": "unavailable",
        "north_reason": NORTH_UNAVAILABLE_REASON,
    }
    try:
        hsgt = ak.stock_hsgt_fund_flow_summary_em()
    except Exception:
        return res
    if hsgt is None or getattr(hsgt, "empty", True) or "资金方向" not in hsgt.columns:
        return res
    dir_col = "资金方向"
    net_col = _pick_col(hsgt, ("成交净买额",))
    if not net_col:
        return res
    south_rows = hsgt[hsgt[dir_col].astype(str).str.contains("南向", na=False)]
    vals = [_to_float(v) for v in south_rows[net_col].tolist()]
    vals = [v for v in vals if v is not None]
    if vals:
        res["south_net_yi"] = _round(sum(vals), 1)
    north_rows = hsgt[hsgt[dir_col].astype(str).str.contains("北向", na=False)]
    nvals: list[float] = []
    if not north_rows.empty:
        nvals = [_to_float(v) for v in north_rows[net_col].tolist()]
        nvals = [v for v in nvals if v is not None and v != 0.0]  # 0 即未披露，不能当净买入
    if nvals and abs(sum(nvals)) <= 600:
        res["north_net_yi"] = _round(sum(nvals), 1)
        res["north_available"] = True
        res["north_status"] = "ok"
        res.pop("north_reason", None)
    return res


def _north_turnover() -> dict[str, Any] | None:
    """北向成交额替代口径（东财 datacenter RPT_MUTUAL_DEAL_HISTORY，DEAL_AMT 单位百万元）。

    这是"成交额"不是"净买入"，仅作辅助字段 north_turnover_yi 标注口径，绝不写入 north_net_yi。
    """
    if is_push2_blocked("datacenter"):
        return None
    params = {
        "reportName": "RPT_MUTUAL_DEAL_HISTORY",
        "columns": "ALL",
        "pageNumber": "1",
        "pageSize": "20",
        "sortColumns": "TRADE_DATE,MUTUAL_TYPE",
        "sortTypes": "-1,1",
        "source": "WEB",
        "client": "WEB",
    }
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 (固定 https 主机)
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        if is_push2_block_error(exc):
            mark_push2_blocked(f"north_turnover datacenter: {exc}", host="datacenter")
        return None
    rows = ((payload or {}).get("result") or {}).get("data") or []
    if not rows:
        return None
    latest = str(rows[0].get("TRADE_DATE") or "")[:10]
    north_amt = None
    for r in rows:
        if str(r.get("TRADE_DATE") or "")[:10] != latest:
            continue
        if str(r.get("MUTUAL_TYPE")) == "005":  # 005 = 沪股通(001)+深股通(003) 合计
            north_amt = _to_float(r.get("DEAL_AMT"))
            break
    if north_amt is None:
        acc = 0.0
        got = False
        for r in rows:
            if str(r.get("TRADE_DATE") or "")[:10] != latest:
                continue
            if str(r.get("MUTUAL_TYPE")) in ("001", "003"):
                v = _to_float(r.get("DEAL_AMT"))
                if v is not None:
                    acc += v
                    got = True
        if got:
            north_amt = acc
    if north_amt is None:
        return None
    return {
        "north_turnover_yi": _round(north_amt / 100.0, 1),  # 百万元 -> 亿元
        "north_turnover_source": "eastmoney.datacenter.RPT_MUTUAL_DEAL_HISTORY(北向成交额, MUTUAL_TYPE=005, 单位百万元)",
        "north_turnover_date": latest,
    }


TENCENT_RANK_BASE = "https://proxy.finance.qq.com/cgi/cgi-bin/rank"
TENCENT_SNAPSHOT_BOARDS = {
    "all": ("aStock", None),
    "kcb": ("aStock", "GP-A-KCB"),
    "cyb": ("aStock", "GP-A-CYB"),
    "bj": ("bjs", None),
}
TENCENT_MAIN_CALIBER = (
    "腾讯主力口径：沪深市场 Σ main_net_wan（万元转亿元，剔除北交所与 None；腾讯主力口径 ≠ 东财口径，绝不混比）"
)


def _tencent_rank_page(path: str, params: dict[str, Any], offset: int, size: int, what: str) -> tuple[int, list[dict[str, Any]]]:
    resp = http_client.http_get(
        f"{TENCENT_RANK_BASE}/{path}",
        params={**params, "direct": "down", "offset": offset, "count": size},
        headers={"User-Agent": "Mozilla/5.0"},
        referer="https://stockapp.finance.qq.com/",
        timeout=12.0,
        source="tencent_rank",
        max_retries=1,
    )
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or payload.get("code") != 0:
        raise RetryableError(f"腾讯{what}返回错误: {str(payload)[:160]}")
    total = _to_int(data.get("total"))
    rows = data.get("rank_list")
    if total is None or total < 0 or not isinstance(rows, list):
        raise RetryableError(f"腾讯{what}响应缺少 total/rank_list")
    return total, [r for r in rows if isinstance(r, dict)]


def _tencent_rank_all(path: str, params: dict[str, Any], size: int, what: str) -> dict[str, dict[str, Any]]:
    """翻完一整张腾讯榜单：相邻页重叠 1/5 并按 code 去重，单遍取齐且 total 稳定才算成功。"""
    last_err = "incomplete"
    for _pass in range(4):
        found: dict[str, dict[str, Any]] = {}
        total: int | None = None
        offset = 0
        while total is None or offset < total:
            count, batch = _tencent_rank_page(path, params, offset, size, what)
            if count == 0:
                raise EmptyDataError(f"腾讯{what}返回 0 条")
            if not batch or (total is not None and count != total):
                last_err = f"batch empty or total changed ({count} != {total})"
                break
            total = count
            for rec in batch:
                code = rec.get("code")
                if code is not None:
                    found[str(code)] = rec
            offset += len(batch) if offset + len(batch) >= total else max(1, len(batch) * 4 // 5)
        else:
            if len(found) == total:
                return found
            last_err = f"got {len(found)} unique rows, expected {total}"
    raise RetryableError(f"腾讯{what}扫了 4 遍仍不完整: {last_err}")


def market_snapshot(board: str = "all") -> list[dict[str, Any]]:
    """腾讯全市场实时快照（getBoardRankList）：code/name/main_net_wan（万元，北交所为 None）等。

    注意：返回 list[dict] 而非 DataFrame；北交所来源填的 0 一律改写为 None，绝不当作真实净流入。
    """
    if board not in TENCENT_SNAPSHOT_BOARDS:
        raise ValueError(f"board 只能是 {' / '.join(TENCENT_SNAPSHOT_BOARDS)}")
    source_board, only = TENCENT_SNAPSHOT_BOARDS[board]
    found = _tencent_rank_all(
        "hs/getBoardRankList",
        {"_appver": "11.17.0", "board_code": source_board, "sort_type": "price"},
        200,
        "全市场榜单",
    )
    rows: list[dict[str, Any]] = []
    for symbol in sorted(found):
        rec = found[symbol]
        if only and rec.get("stock_type") != only:
            continue
        if not re.fullmatch(r"(sh|sz|bj)[0-9]{6}", str(symbol)):
            continue
        main_net_wan = _to_float(rec.get("zljlr"))
        if symbol.startswith("bj"):
            main_net_wan = None
        rows.append({
            "code": symbol,
            "name": str(rec.get("name") or "").strip(),
            "price": _to_float(rec.get("zxj")),
            "change_pct": _to_float(rec.get("zdf")),
            "amount_wan": _to_float(rec.get("turnover")),
            "main_net_wan": main_net_wan,
            "suspended": rec.get("state") == "S",
        })
    if not rows:
        raise EmptyDataError(f"腾讯全市场榜单 {board} 无有效股票")
    return rows


def _main_flow_tencent_snapshot() -> dict[str, Any] | None:
    """主力净流入主源（#145）：腾讯 market_snapshot() 沪深聚合 Σ main_net_wan（剔除北交所 None）。"""
    rows = market_snapshot()
    sum_wan = 0.0
    got = 0
    for row in rows or []:
        code = str(row.get("code") or "")
        if not code.startswith(("sh", "sz")):
            continue
        val = _to_float(row.get("main_net_wan"))
        if val is None:
            continue
        sum_wan += val
        got += 1
    if got == 0:
        # 全空绝不补 fake 0。
        return None
    main_yi = sum_wan / 10000.0
    if not math.isfinite(main_yi) or abs(main_yi) > 2000:
        return None
    return {
        "main_net_yi": _round(main_yi, 1),
        "main_net_pct": None,
        "main_net_date": datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d"),
        "main_net_source": "tencent",
        "main_net_caliber": TENCENT_MAIN_CALIBER,
    }


def board_rank_tencent(kind: str = "industry") -> list[dict[str, Any]]:
    """腾讯板块涨跌与资金流备胎（pt/getRank）：industry 申万一级 / industry2 / concept / region。"""
    kinds = {"industry": "hy", "industry2": "hy2", "concept": "gn", "region": "dy"}
    if kind not in kinds:
        raise ValueError("kind 只能是 " + " / ".join(kinds))
    found = _tencent_rank_all("pt/getRank", {"board_type": kinds[kind], "sort_type": "priceRatio"}, 100, "板块榜单")
    out: list[dict[str, Any]] = []
    for rec in found.values():
        breadth = re.fullmatch(r"([0-9]+)/([0-9]+)", str(rec.get("zgb") or ""))
        leader = rec.get("lzg") if isinstance(rec.get("lzg"), dict) else {}
        chg_pct = _to_float(rec.get("zdf"))
        amount_wan = _to_float(rec.get("turnover"))
        leader_pct = _to_float(leader.get("zdf"))
        out.append({
            "code": str(rec.get("code") or "").strip(),
            "name": str(rec.get("name") or "").strip(),
            "chg_pct": chg_pct,
            "change_pct": chg_pct,
            "turnover": amount_wan,
            "amount_wan": amount_wan,
            "turnover_yi": _round(amount_wan / 10000.0, 1) if amount_wan is not None else None,
            "main_net_wan": _to_float(rec.get("zljlr")),
            "up_count": int(breadth.group(1)) if breadth else None,
            "total_count": int(breadth.group(2)) if breadth else None,
            "down_count": None,
            "leader_code": leader.get("code"),
            "leader_name": leader.get("name"),
            "leader_chg_pct": leader_pct,
            "leader_change_pct": leader_pct,
        })
    out.sort(key=lambda x: (x.get("chg_pct") is not None, x.get("chg_pct") or -999), reverse=True)
    return out


def fetch_fund_flow_akshare() -> dict[str, Any]:
    """全市场主力净流入 + 北向成交额，带多级低频降级链（绝不进 60s 轮询）。

    主力净流入降级链：tencent.market_snapshot（主源，main_net_source=tencent）
    -> 东财 push2his fflow（_main_flow_push2）-> akshare.stock_fund_flow_market_em
    -> efinance 实时行情主力净流入求和；任一成功即返回并记录 main_source / main_net_source / main_net_caliber。
    北向：净买入自 2024-08 停披露 -> north_net_yi 保持 None/unavailable 并写明原因；
    成交额替代口径另存 north_turnover_yi（标注口径），资金卡不放南向（south_net_yi 恒 None）。
    全部来源失败才抛 EmptyDataError。
    """
    out: dict[str, Any] = {
        "main_net_yi": None,
        "main_net_pct": None,
        "main_net_date": None,
        "main_net_source": None,
        "main_net_caliber": None,
        "main_source": None,
        "main_degrade_chain": [],
        "north_net_yi": None,
        "north_available": False,
        "north_status": "unavailable",
        "north_reason": NORTH_UNAVAILABLE_REASON,
        "north_turnover_yi": None,
        "south_net_yi": None,
        "hsgt_turnover_yi": None,
    }

    caliber_by_name = {
        "eastmoney.push2his.fflow": ("eastmoney", "东财 push2his fflow 全市场口径（沪深两市主力净额；与腾讯口径不混比）"),
        "akshare.stock_fund_flow_market_em": ("eastmoney", "akshare stock_fund_flow_market_em（东财 push2his 口径，与腾讯口径不混比）"),
        "efinance.get_realtime_quotes": ("efinance", "efinance 全 A 实时行情主力净流入求和兜底口径"),
    }
    chain: list[dict[str, Any]] = []
    main_chain = (
        ("tencent.market_snapshot", _main_flow_tencent_snapshot),
        ("eastmoney.push2his.fflow", _main_flow_push2),
        ("akshare.stock_fund_flow_market_em", _main_flow_akshare),
        ("efinance.get_realtime_quotes", _main_flow_efinance),
    )
    for name, fn in main_chain:
        try:
            res = fn()
        except Push2RateLimited as exc:
            chain.append({"source": name, "status": "blocked", "reason": str(exc)[:160]})
            continue
        except Exception as exc:  # noqa: BLE001 - 单源失败必须降级
            chain.append({"source": name, "status": "error", "reason": str(exc)[:160]})
            continue
        if res and res.get("main_net_yi") is not None:
            out["main_net_yi"] = res.get("main_net_yi")
            out["main_net_pct"] = res.get("main_net_pct")
            out["main_net_date"] = res.get("main_net_date")
            out["main_source"] = name
            default_src, default_caliber = caliber_by_name.get(name, (None, None))
            out["main_net_source"] = res.get("main_net_source") or default_src
            out["main_net_caliber"] = res.get("main_net_caliber") or default_caliber
            chain.append({"source": name, "status": "ok"})
            break
        chain.append({"source": name, "status": "empty"})
    out["main_degrade_chain"] = chain

    try:
        hs = _hsgt_summary()
        out["south_net_yi"] = None  # 资金卡不放南向
        out["north_net_yi"] = hs.get("north_net_yi")
        out["north_available"] = hs.get("north_available", False)
        out["north_status"] = hs.get("north_status", "unavailable")
        if hs.get("north_reason"):
            out["north_reason"] = hs["north_reason"]
        elif out["north_available"]:
            out.pop("north_reason", None)
    except Exception:  # noqa: BLE001 - 北向失败不影响主流程
        pass

    try:
        nt = _north_turnover()
        if nt:
            out["north_turnover_yi"] = nt["north_turnover_yi"]
            out["north_turnover_source"] = nt["north_turnover_source"]
            out["north_turnover_date"] = nt.get("north_turnover_date")
            out["hsgt_turnover_yi"] = nt["north_turnover_yi"]
    except Exception:  # noqa: BLE001
        pass

    if out["main_net_yi"] is None and out["south_net_yi"] is None and out["north_turnover_yi"] is None:
        raise EmptyDataError("fund flow unavailable")
    return out


def fetch_news_cls() -> list[dict[str, Any]]:
    import akshare as ak

    fn = getattr(ak, "stock_news_global_cls", None) or getattr(ak, "stock_info_global_cls")
    try:
        df = _check_df(fn(symbol="全部"), "akshare.stock_news_global_cls")
    except Exception as exc:
        raise _wrap_exc(exc, "akshare.stock_news_global_cls") from exc

    title_col = _pick_col(df, ("标题",))
    content_col = _pick_col(df, ("内容",))
    date_col = _pick_col(df, ("发布日期",))
    time_col = _pick_col(df, ("发布时间",))
    if not title_col:
        raise NonRetryableError("cls columns drifted")

    items: list[dict[str, Any]] = []
    for _, r in df.head(120).iterrows():
        title = normalize_title(str(r.get(title_col) or ""))
        if not title:
            continue
        d_str = str(r.get(date_col) or datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d"))[:10]
        t_str = str(r.get(time_col) or "00:00:00")[:8]
        if len(t_str) == 5:
            t_str += ":00"
        items.append(
            {
                "title": title,
                "source": "财联社",
                "published_at": f"{d_str}T{t_str}+08:00",
                "time": t_str[:5],
                "url": None,
                "raw": str(r.get(content_col) or "")[:400] if content_col else None,
            }
        )
    if not items:
        raise EmptyDataError("cls yielded 0 items")
    return items


def fetch_news_em() -> list[dict[str, Any]]:
    import akshare as ak

    fn = getattr(ak, "stock_news_global_em", None) or getattr(ak, "stock_info_global_em")
    try:
        df = _check_df(fn(), "akshare.stock_news_global_em")
    except Exception as exc:
        raise _wrap_exc(exc, "akshare.stock_news_global_em") from exc

    title_col = _pick_col(df, ("标题",))
    raw_col = _pick_col(df, ("摘要", "内容"))
    time_col = _pick_col(df, ("发布时间",))
    url_col = _pick_col(df, ("链接",))
    if not title_col:
        raise NonRetryableError("global_em columns drifted")

    items: list[dict[str, Any]] = []
    for _, r in df.head(120).iterrows():
        title = normalize_title(str(r.get(title_col) or ""))
        if not title:
            continue
        raw_ts = str(r.get(time_col) or "")
        if len(raw_ts) >= 19:
            pub = raw_ts[:10] + "T" + raw_ts[11:19] + "+08:00"
            hhmm = raw_ts[11:16]
        else:
            now = datetime.now(TZ_SHANGHAI)
            pub = now.isoformat(timespec="seconds")
            hhmm = now.strftime("%H:%M")
        items.append(
            {
                "title": title,
                "source": "东方财富",
                "published_at": pub,
                "time": hhmm,
                "url": str(r.get(url_col)).strip() if url_col and r.get(url_col) else None,
                "raw": str(r.get(raw_col) or "")[:400] if raw_col else None,
            }
        )
    if not items:
        raise EmptyDataError("global_em yielded 0 items")
    return items


def fetch_overseas_yfinance(symbols_cfg: dict[str, list[str]] | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    import yfinance as yf

    all_syms: list[str] = []
    if symbols_cfg:
        for group in symbols_cfg.values():
            all_syms.extend(group)
    if not all_syms:
        all_syms = ["^GSPC", "^IXIC", "^DJI", "^SOX", "^TNX", "DX-Y.NYB", "^N225", "JPY=X", "^KS11", "KRW=X"]

    try:
        df = yf.download(
            all_syms,
            period="5d",
            interval="1d",
            auto_adjust=False,
            progress=False,
            threads=False,
            timeout=8,
        )
    except Exception as exc:
        raise _wrap_exc(exc, "yfinance.download") from exc
    if df is None or df.empty or "Close" not in df:
        raise EmptyDataError("yfinance returned empty dataframe")

    close = df["Close"]
    asof = _now_iso()

    def last_pair(sym: str) -> tuple[float, float, str] | None:
        try:
            series = close[sym].dropna() if hasattr(close, "columns") and sym in close.columns else None
            if series is None or len(series) < 2:
                return None
            cur = float(series.iloc[-1])
            prev = float(series.iloc[-2])
            if math.isnan(cur) or math.isnan(prev) or prev <= 0:
                return None
            return cur, prev, str(series.index[-1])[:10]
        except Exception:
            return None

    us_indices: list[dict[str, Any]] = []
    for sym, code, name in US_SYMBOLS:
        pair = last_pair(sym)
        if not pair:
            continue
        cur, prev, sdate = pair
        pct = (cur / prev - 1.0) * 100.0
        if not (-15.0 <= pct <= 15.0):
            continue
        us_indices.append(
            {
                "code": code,
                "name": name,
                "value": _round(cur, 2),
                "prev_close": _round(prev, 2),
                "chg": _round(cur - prev, 2),
                "chg_pct": _round(pct, 2),
                "session_date": sdate,
                "asof": asof,
            }
        )

    tnx = last_pair("^TNX")
    dxy = last_pair("DX-Y.NYB")
    us_obj: dict[str, Any] | None = None
    if us_indices or tnx or dxy:
        bond_fx: dict[str, Any] = {"us10y_pct": None, "us10y_bp": None, "dxy": None, "dxy_chg_pct": None, "asof": asof}
        if tnx:
            bond_fx["us10y_pct"] = _round(tnx[0], 2)
            bond_fx["us10y_bp"] = int(round((tnx[0] - tnx[1]) * 100))
        if dxy:
            bond_fx["dxy"] = _round(dxy[0], 2)
            bond_fx["dxy_chg_pct"] = _round((dxy[0] / dxy[1] - 1.0) * 100.0, 2)
        us_obj = {"indices": us_indices, "bond_fx": bond_fx}

    n225 = last_pair("^N225")
    jpy = last_pair("JPY=X")
    ks = last_pair("^KS11")
    krw = last_pair("KRW=X")
    jpkr_obj: dict[str, Any] | None = None
    if any((n225, jpy, ks, krw)):
        jpkr_obj = {
            "nikkei225": _round(n225[0], 2) if n225 else None,
            "nikkei_chg_pct": _round((n225[0] / n225[1] - 1.0) * 100.0, 2) if n225 else None,
            "nikkei_session_date": n225[2] if n225 else None,
            "usdjpy": _round(jpy[0], 2) if jpy else None,
            "usdjpy_chg_pct": _round((jpy[0] / jpy[1] - 1.0) * 100.0, 2) if jpy else None,
            "kospi": _round(ks[0], 2) if ks else None,
            "kospi_chg_pct": _round((ks[0] / ks[1] - 1.0) * 100.0, 2) if ks else None,
            "kospi_session_date": ks[2] if ks else None,
            "usdkrw": _round(krw[0], 2) if krw else None,
            "asof": asof,
        }
    if us_obj is None and jpkr_obj is None:
        raise EmptyDataError("yfinance yielded no usable quotes")
    return us_obj, jpkr_obj


def fetch_overseas_akshare() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """L1 overseas fallback using akshare global spot, US daily sina, and US 10Y yield."""
    import akshare as ak

    asof = _now_iso()
    sdate_today = asof[:10]
    us_indices: list[dict[str, Any]] = []
    bond_fx: dict[str, Any] = {"us10y_pct": None, "us10y_bp": None, "dxy": None, "dxy_chg_pct": None, "asof": asof}
    jpkr_obj: dict[str, Any] = {
        "nikkei225": None, "nikkei_chg_pct": None, "nikkei_session_date": None,
        "usdjpy": None, "usdjpy_chg_pct": None,
        "kospi": None, "kospi_chg_pct": None, "kospi_session_date": None,
        "usdkrw": None, "asof": asof,
    }

    try:
        df = ak.index_global_spot_em()
        if df is not None and not df.empty:
            by_name = {str(r.get("名称", "")).strip(): r for _, r in df.iterrows()}
            for name_key, code, disp in (
                ("标普500", "GSPC", "标普500"),
                ("纳斯达克", "IXIC", "纳斯达克"),
                ("道琼斯", "DJI", "道琼斯"),
            ):
                r = by_name.get(name_key)
                if r is not None:
                    val = _to_float(r.get("最新价"))
                    prev = _to_float(r.get("昨收价"))
                    chg = _to_float(r.get("涨跌额"))
                    pct = _to_float(r.get("涨跌幅"))
                    if val is not None:
                        us_indices.append(
                            {
                                "code": code, "name": disp,
                                "value": _round(val, 2), "prev_close": _round(prev, 2),
                                "chg": _round(chg, 2), "chg_pct": _round(pct, 2),
                                "session_date": sdate_today, "asof": asof,
                            }
                        )
            dxy_r = by_name.get("美元指数")
            if dxy_r is not None:
                bond_fx["dxy"] = _round(_to_float(dxy_r.get("最新价")), 2)
                bond_fx["dxy_chg_pct"] = _round(_to_float(dxy_r.get("涨跌幅")), 2)
            nk_r = by_name.get("日经225")
            if nk_r is not None:
                jpkr_obj["nikkei225"] = _round(_to_float(nk_r.get("最新价")), 2)
                jpkr_obj["nikkei_chg_pct"] = _round(_to_float(nk_r.get("涨跌幅")), 2)
                jpkr_obj["nikkei_session_date"] = sdate_today
            ks_r = by_name.get("韩国KOSPI")
            if ks_r is not None:
                jpkr_obj["kospi"] = _round(_to_float(ks_r.get("最新价")), 2)
                jpkr_obj["kospi_chg_pct"] = _round(_to_float(ks_r.get("涨跌幅")), 2)
                jpkr_obj["kospi_session_date"] = sdate_today
    except Exception:
        pass

    if not us_indices:
        fn_us = getattr(ak, "index_us_daily_sina", None)
        if fn_us:
            for sym, code, disp in ((".INX", "GSPC", "标普500"), (".IXIC", "IXIC", "纳斯达克"), (".DJI", "DJI", "道琼斯")):
                try:
                    df = fn_us(symbol=sym)
                    if df is not None and len(df) >= 2:
                        cur, prev = float(df.iloc[-1]["close"]), float(df.iloc[-2]["close"])
                        pct = (cur / prev - 1.0) * 100.0 if prev > 0 else None
                        us_indices.append(
                            {
                                "code": code, "name": disp,
                                "value": _round(cur, 2), "prev_close": _round(prev, 2),
                                "chg": _round(cur - prev, 2), "chg_pct": _round(pct, 2),
                                "session_date": str(df.iloc[-1]["date"])[:10], "asof": asof,
                            }
                        )
                except Exception:
                    continue

    try:
        fn_bond = getattr(ak, "bond_zh_us_yield_em", None)
        if fn_bond:
            start_date = (datetime.now(TZ_SHANGHAI).date() - timedelta(days=45)).strftime("%Y%m%d")
            bdf = fn_bond(start_date=start_date)
            if bdf is not None and len(bdf) >= 2 and "美国国债收益率10年" in bdf.columns:
                cur_y = _to_float(bdf.iloc[-1]["美国国债收益率10年"])
                prev_y = _to_float(bdf.iloc[-2]["美国国债收益率10年"])
                if cur_y is not None:
                    bond_fx["us10y_pct"] = _round(cur_y, 2)
                    if prev_y is not None:
                        bond_fx["us10y_bp"] = int(round((cur_y - prev_y) * 100))
    except Exception:
        pass

    us_obj = {"indices": us_indices, "bond_fx": bond_fx} if (us_indices or bond_fx["us10y_pct"] is not None or bond_fx["dxy"] is not None) else None
    has_jpkr = jpkr_obj["nikkei225"] is not None or jpkr_obj["kospi"] is not None
    if us_obj is None and not has_jpkr:
        raise EmptyDataError("akshare overseas fallback yielded no quotes")
    return us_obj, (jpkr_obj if has_jpkr else None)


# ---------------------------------------------------------------------------
# Optional multi-source adapters (swarm slices A/B/C). These are lazy-imported
# so the pipeline keeps working even if an optional module is missing, and any
# failure degrades gracefully instead of blocking the whole issue.
# ---------------------------------------------------------------------------

LAST_OVERSEAS_EXTRAS: MutableMapping[str, Any] = _ScopedDict("adapters_last_overseas_extras")
LAST_SUB_PROVENANCE: MutableMapping[str, dict[str, dict[str, Any]]] = _ScopedDict("adapters_last_sub_provenance")
SECTORS_RUN_META: MutableMapping[str, Any] = _ScopedDict("adapters_sectors_run_meta")


def fetch_sectors_full() -> list[dict[str, Any]]:
    """Full A-share INDUSTRY board coverage (uncapped). Prefers market_cn_extra;
    falls back to the native akshare summary (already uncapped). Concept boards
    are collected separately via fetch_market_extras() so the sector table stays
    industry-only."""
    t0 = time.monotonic()
    boards: list[dict[str, Any]] = []
    sub: dict[str, dict[str, Any]] = {}
    fallback_reasons: list[str] = []
    try:
        from tools.sources import market_cn_extra  # lazy optional module
    except Exception:
        market_cn_extra = None  # type: ignore[assignment]
    if market_cn_extra is not None:
        try:
            raw, sub_prov = _fetch_industry_boards_cached(market_cn_extra)
            sub = {k: dict(v) for k, v in (sub_prov or {}).items() if isinstance(v, dict)}
            boards = [b for b in (raw or []) if str(b.get("board_type", "industry")) != "concept"]
            if len(boards) < 25:
                fallback_reasons.append(f"market_cn_extra industry boards insufficient ({len(boards)})")
        except Exception as exc:
            sub["market_cn_extra"] = {"status": "unavailable", "count": 0, "reason": f"{type(exc).__name__}: {str(exc)[:180]}", "latency_ms": 0}
            fallback_reasons.append(f"market_cn_extra failed: {type(exc).__name__}")
            boards = []
    else:
        fallback_reasons.append("market_cn_extra unavailable (import failed)")

    fallback_used = False
    if len(boards) < 25:
        try:
            fb_boards = fetch_sectors_akshare()
        except Exception as exc:
            sub["sectors_akshare_fallback"] = {
                "status": "unavailable", "count": 0,
                "reason": f"{type(exc).__name__}: {str(exc)[:180]}",
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }
            _set_sub_provenance("sectors", sub)
            SECTORS_RUN_META["status"] = "unavailable"
            raise
        boards = list(fb_boards or [])
        fallback_used = True
        sub["sectors_akshare_fallback"] = {
            "status": "fallback" if boards else "unavailable",
            "count": len(boards),
            "reason": "; ".join(fallback_reasons)[:200] or "fallback to native akshare sector summary",
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    boards.sort(key=lambda x: (x.get("chg_pct") is not None, x.get("chg_pct") or -999), reverse=True)
    _set_sub_provenance("sectors", sub)
    SECTORS_RUN_META["status"] = "fallback" if (fallback_used and boards) else "ok"
    SECTORS_RUN_META["fallback"] = fallback_used
    return boards


def fetch_news_multi(max_total: int = 300) -> list[dict[str, Any]]:
    """Aggregated A-share news/flash/快讯 via optional news_cn module."""
    _set_sub_provenance("news", {})
    from tools.sources import news_cn  # lazy; ImportError bubbles to caller fallback

    items, sub_prov = news_cn.collect_news(max_total=max_total)
    _set_sub_provenance("news", dict(sub_prov or {}))
    return list(items or [])


def fetch_announcements_multi(issue_date: str) -> list[dict[str, Any]]:
    """Company announcements (CNINFO + EM notices) normalized as company news rows."""
    _set_sub_provenance("announcements", {})
    from tools.sources import market_cn_extra  # lazy

    items, sub_prov = market_cn_extra.fetch_announcements(issue_date)
    _set_sub_provenance("announcements", dict(sub_prov or {}))
    out: list[dict[str, Any]] = []
    for it in items or []:
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        pub = str(it.get("published_at") or "")
        row = {
            "title": title,
            "source": str(it.get("source") or "公司公告"),
            "published_at": pub,
            "time": str(it.get("time") or (pub[11:16] if len(pub) >= 16 else "00:00")),
            "url": it.get("url"),
            "raw": str(it.get("raw") or "")[:400] or None,
            "_force_cat": "company",
        }
        out.append(row)
    return out


def fetch_market_extras(
    issue_date: date | str | None = None,
    calendar: Any = None,
) -> dict[str, Any]:
    """Concept boards + fund-flow / 龙虎榜 / 跌停池 / 两融 / news-sector links (best effort)."""
    _set_sub_provenance("market_extras", {})
    try:
        from tools.sources import market_cn_extra  # lazy
    except Exception:
        return {}
    extras: dict[str, Any] = {}
    extras_prov: dict[str, dict[str, Any]] = {}
    try:
        concepts, sub_prov = _fetch_industry_boards_cached(market_cn_extra)
        extras_prov.update(sub_prov or {})
        extras["concept_boards"] = [b for b in (concepts or []) if str(b.get("board_type")) == "concept"]
    except Exception as exc:
        extras_prov["boards"] = {"status": "unavailable", "count": 0, "reason": f"{type(exc).__name__}: {str(exc)[:180]}", "latency_ms": 0}
        extras["concept_boards"] = []
    try:
        fkw: dict[str, Any] = {}
        if issue_date is not None:
            fkw["issue_date"] = issue_date
        if calendar is not None:
            fkw["calendar"] = calendar
        if fkw:
            params = inspect.signature(market_cn_extra.fetch_fund_extras).parameters
            if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                fkw = {k: v for k, v in fkw.items() if k in params}
        fund, sub_prov = market_cn_extra.fetch_fund_extras(**fkw)
        extras_prov.update(sub_prov or {})
        extras.update(fund or {})
    except Exception as exc:
        extras_prov["fund_extras"] = {"status": "unavailable", "count": 0, "reason": f"{type(exc).__name__}: {str(exc)[:180]}", "latency_ms": 0}
    _set_sub_provenance("market_extras", extras_prov)
    return extras


def fetch_overseas_multi_chain(symbols_cfg: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Multi-source US/JP/KR quotes (Yahoo chart -> sina/tencent -> ... -> Stooq/yfinance)."""
    _set_sub_provenance("overseas", {})
    with _PROV_LOCK:
        LAST_OVERSEAS_EXTRAS.clear()
    from tools.sources import overseas_multi  # lazy; ImportError -> caller fallback

    us_obj, jpkr_obj, extras, sub_prov = overseas_multi.fetch_overseas_multi(symbols_cfg)
    with _PROV_LOCK:
        LAST_OVERSEAS_EXTRAS.clear()
        LAST_OVERSEAS_EXTRAS.update(extras or {})
    _set_sub_provenance("overseas", dict(sub_prov or {}))
    if us_obj is None and jpkr_obj is None:
        raise EmptyDataError("multi-source overseas returned no quotes")
    return us_obj, jpkr_obj

