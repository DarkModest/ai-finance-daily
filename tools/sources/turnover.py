"""Previous-trading-day A-share turnover (SH + SZ), same 亿元 caliber as the issue.

Primary: Eastmoney push2his daily klines (secid 1.000001 + 0.399001, f57=成交额).
Fallback: official exchange daily summaries (SSE 每日股票成交概况 + SZSE 证券类别统计),
which carry the same all-stock 成交金额 caliber.  No value is ever fabricated: every
failure path returns ``None``.
"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import subprocess
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

import requests

from tools.lib.constants import TZ_SHANGHAI
from tools.lib.fetch_policy import (
    is_push2_block_error,
    is_push2_blocked,
    mark_push2_blocked,
    push2_blocked_reason,
)

log = logging.getLogger(__name__)

EM_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
TIMEOUT = 8
SECIDS = {"sh": "1.000001", "sz": "0.399001"}
SINA_HQ_URL = "https://hq.sinajs.cn/list=sh000001,sz399001"
SINA_HQ_HEADERS = {"Referer": "https://finance.sina.com.cn", "User-Agent": UA}


def _em_text(params: dict[str, str]) -> str | None:
    if is_push2_blocked():
        log.info("turnover eastmoney skipped: push2_blocked (%s)", push2_blocked_reason())
        return None
    url = f"{EM_KLINE_URL}?{urlencode(params)}"
    last_err = ""
    try:
        r = requests.get(EM_KLINE_URL, params=params, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=TIMEOUT)
        if r.status_code == 200 and r.text.strip():
            return r.text
        last_err = f"HTTP {r.status_code} {(r.text or '')[:160]}"
        log.warning("turnover eastmoney HTTP %s", r.status_code)
        # Only trip the shared push2 breaker on confirmed block/throttle errors,
        # never on plain HTTP 404/500 responses.
        if is_push2_block_error(last_err):
            mark_push2_blocked(f"turnover push2his HTTP {r.status_code}")
            return None
    except requests.RequestException as exc:
        last_err = str(exc)
        log.warning("turnover eastmoney requests failed: %s", exc)
        if is_push2_block_error(exc):
            mark_push2_blocked(f"turnover push2his: {exc}")
            return None
    if is_push2_blocked():
        return None
    curl = shutil.which("curl")
    if not curl:
        log.warning("turnover push2his requests failed and curl unavailable: %s", last_err[:120])
        return None
    try:
        cp = subprocess.run(
            [curl, "-sS", "--http1.1", "--max-time", str(TIMEOUT), url],
            capture_output=True, text=True, timeout=TIMEOUT + 3,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            return cp.stdout
        curl_err = f"{(cp.stderr or '').strip()} curl rc={cp.returncode}"
        log.warning("turnover eastmoney curl rc=%s stderr=%s", cp.returncode, (cp.stderr or "")[:160])
        if is_push2_block_error(curl_err):
            mark_push2_blocked(f"turnover push2his curl: {curl_err[:160]}")
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("turnover eastmoney curl failed: %s", exc)
        if is_push2_block_error(exc):
            mark_push2_blocked(f"turnover push2his curl: {exc}")
    return None


def _em_amount_for_date(secid: str, day: str) -> float | None:
    """Return the f57 成交额 (亿元) of ``secid`` on ISO date ``day``, or None."""
    params = {
        "secid": secid,
        "fields1": "f1,f2,f3",
        "fields2": "f51,f52,f53,f57",
        "klt": "101",
        "fqt": "0",
        "lmt": "8",
        "end": "20500101",
    }
    text = _em_text(params)
    if not text:
        return None
    try:
        klines = (json.loads(text).get("data") or {}).get("klines") or []
    except (TypeError, ValueError):
        return None
    if _parse_iso_day(day) is None:
        return None
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 4 or parts[0] != day:
            continue
        try:
            yi = float(parts[3]) / 1e8
        except (TypeError, ValueError):
            continue
        # Duplicate session rows: skip bad/non-positive amounts and try later rows.
        if math.isfinite(yi) and yi > 0:
            return round(yi, 1)
    return None


def _fetch_eastmoney(prev_date: date) -> dict[str, Any] | None:
    if is_push2_blocked():
        return None
    day = prev_date.isoformat()
    sh = _em_amount_for_date(SECIDS["sh"], day)
    if sh is None or not (math.isfinite(sh) and sh > 0) or is_push2_blocked():
        return None
    sz = _em_amount_for_date(SECIDS["sz"], day)
    if sz is None or not (math.isfinite(sz) and sz > 0):
        return None
    total = sh + sz
    if not math.isfinite(total):
        return None
    return {"prev_yi": round(total, 1), "sh_yi": sh, "sz_yi": sz, "source": "eastmoney_kline", "date": day}


def _fetch_exchange(prev_date: date) -> dict[str, Any] | None:
    """Official fallback: SSE deal daily + SZSE market summary (成交金额 in 亿元)."""
    try:
        import akshare as ak
    except Exception as exc:  # pragma: no cover - import environment guard
        log.warning("turnover akshare unavailable: %s", exc)
        return None
    ds = prev_date.strftime("%Y%m%d")
    try:
        sse = ak.stock_deal_daily_sse(date=ds)
        row = sse[sse["单日情况"].astype(str).str.strip() == "成交金额"]
        sh = float(row.iloc[0]["股票"]) if len(row) else None
        szdf = ak.stock_summary_szse(date=ds)
        r2 = szdf[szdf["证券类别"].astype(str).str.strip() == "股票"]
        sz = float(r2.iloc[0]["成交金额"]) / 1e8 if len(r2) else None
    except Exception as exc:
        log.warning("turnover exchange fallback failed for %s: %s", ds, exc)
        return None
    if sh is None or sz is None or not (math.isfinite(sh) and sh > 0) or not (math.isfinite(sz) and sz > 0):
        return None
    total = sh + sz
    if not math.isfinite(total):
        return None
    return {"prev_yi": round(total, 1), "sh_yi": round(sh, 1), "sz_yi": round(sz, 1), "source": "sse_szse", "date": prev_date.isoformat()}


_SINA_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ISO_DATE_FULL_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_iso_day(val: Any) -> date | None:
    s = str(val or "").strip()
    if not _ISO_DATE_FULL_RE.fullmatch(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def fetch_live_sh_sz_amounts(target_date: date | None = None) -> dict[str, Any]:
    """Current-session SH (000001) + SZ (399001) turnover in 亿元 from sina hq quotes.

    Keeps the 两市成交额 figure available even though 深证成指 left the displayed
    index set. Sina index line fields: [8]=成交量(股), [9]=成交额(元), [30]=date.
    Returns ``{"sh_yi", "sz_yi", "date"}``; invalid (NaN/Inf/<=0) values stay None.
    """
    target_day = target_date or datetime.now(TZ_SHANGHAI).date()
    out: dict[str, Any] = {"sh_yi": None, "sz_yi": None, "date": None}
    dates: list[str] = []
    try:
        r = requests.get(SINA_HQ_URL, headers=SINA_HQ_HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            log.warning("sina hq HTTP %s", r.status_code)
            return out
        text = r.content.decode("gb18030", errors="replace")
    except requests.RequestException as exc:
        log.warning("sina hq requests failed: %s", exc)
        return out
    for raw in text.splitlines():
        head, sep, body = raw.partition("=")
        if not sep:
            continue
        parts = body.strip().strip(";").strip('"').split(",")
        if len(parts) < 10:
            continue
        try:
            amt = float(parts[9]) / 1e8
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(amt) and amt > 0):
            continue
        m = _SINA_DATE_RE.search(parts[30]) if len(parts) > 30 else _SINA_DATE_RE.search(body[-60:])
        d_str = m.group(0) if m else None
        if "sh000001" in head:
            out["sh_yi"] = round(amt, 1)
        elif "sz399001" in head:
            out["sz_yi"] = round(amt, 1)
        else:
            continue
        d_val = _parse_iso_day(d_str) if d_str else None
        if d_val is not None and d_val <= target_day:
            dates.append(d_val.isoformat())
    out["date"] = max(dates) if dates else None
    return out


def fetch_prev_turnover(prev_date: date) -> dict[str, Any] | None:
    """Fetch previous trading day's SH+SZ turnover (亿元). None on any failure."""
    got = _fetch_eastmoney(prev_date)
    if got:
        return got
    return _fetch_exchange(prev_date)


def attach_prev_turnover(turnover: dict[str, Any], prev_date: date | None) -> dict[str, Any]:
    """Fill prev_yi/chg_pct in-place from fetch_prev_turnover; leave None if unavailable/stale."""
    total = turnover.get("total_yi")
    if prev_date is None or not isinstance(total, (int, float)) or not (math.isfinite(total) and total > 0):
        return turnover
    got = fetch_prev_turnover(prev_date)
    if not got:
        return turnover
    got_date_raw = got.get("date")
    if got_date_raw is not None and str(got_date_raw).strip() != "":
        got_d = _parse_iso_day(got_date_raw)
        if got_d is None or got_d != prev_date:
            log.warning(
                "turnover invalid/mismatched prev date: got=%s target=%s",
                got_date_raw, prev_date.isoformat(),
            )
            return turnover
        got_day = got_d.isoformat()
    else:
        got_day = prev_date.isoformat()
    prev_yi = got.get("prev_yi")
    if isinstance(prev_yi, (int, float)) and not isinstance(prev_yi, bool) and math.isfinite(prev_yi) and prev_yi > 0:
        turnover["prev_yi"] = prev_yi
        turnover["chg_pct"] = round((total - prev_yi) / prev_yi * 100.0, 1)
        turnover["prev_date"] = got_day
        turnover["prev_source"] = got.get("source")
    return turnover
