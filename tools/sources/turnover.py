"""Previous-trading-day A-share turnover (SH + SZ), same 亿元 caliber as the issue.

Primary: Eastmoney push2his daily klines (secid 1.000001 + 0.399001, f57=成交额).
Fallback: official exchange daily summaries (SSE 每日股票成交概况 + SZSE 证券类别统计),
which carry the same all-stock 成交金额 caliber.  No value is ever fabricated: every
failure path returns ``None``.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from datetime import date
from typing import Any
from urllib.parse import urlencode

import requests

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
    try:
        r = requests.get(EM_KLINE_URL, params=params, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=TIMEOUT)
        if r.status_code == 200 and r.text.strip():
            return r.text
        log.warning("turnover eastmoney HTTP %s", r.status_code)
        if r.status_code in (403, 429):
            mark_push2_blocked(f"turnover push2his HTTP {r.status_code}")
            return None
    except requests.RequestException as exc:
        log.warning("turnover eastmoney requests failed: %s", exc)
        if is_push2_blocked():
            return None
    if is_push2_blocked():
        return None
    curl = shutil.which("curl")
    if not curl:
        mark_push2_blocked("turnover push2his requests failed (no curl)")
        return None
    try:
        cp = subprocess.run(
            [curl, "-sS", "--http1.1", "--max-time", str(TIMEOUT), url],
            capture_output=True, text=True, timeout=TIMEOUT + 3,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            return cp.stdout
        log.warning("turnover eastmoney curl rc=%s stderr=%s", cp.returncode, (cp.stderr or "")[:160])
        if cp.returncode != 0 or not cp.stdout.strip():
            mark_push2_blocked(f"turnover push2his curl rc={cp.returncode}")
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
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 4 or parts[0] != day:
            continue
        try:
            return round(float(parts[3]) / 1e8, 1)
        except (TypeError, ValueError):
            return None
    return None


def _fetch_eastmoney(prev_date: date) -> dict[str, Any] | None:
    if is_push2_blocked():
        return None
    day = prev_date.isoformat()
    sh = _em_amount_for_date(SECIDS["sh"], day)
    if sh is None or sh <= 0 or is_push2_blocked():
        return None
    sz = _em_amount_for_date(SECIDS["sz"], day)
    if sz is None or sz <= 0:
        return None
    return {"prev_yi": round(sh + sz, 1), "sh_yi": sh, "sz_yi": sz, "source": "eastmoney_kline"}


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
    if sh is None or sz is None or sh <= 0 or sz <= 0:
        return None
    return {"prev_yi": round(sh + sz, 1), "sh_yi": round(sh, 1), "sz_yi": round(sz, 1), "source": "sse_szse"}


def fetch_live_sh_sz_amounts() -> dict[str, float | None]:
    """Current-session SH (000001) + SZ (399001) turnover in 亿元 from sina hq quotes.

    Keeps the 两市成交额 figure available even though 深证成指 left the displayed
    index set. Sina index line fields: [8]=成交量(股), [9]=成交额(元). Never fabricates:
    each side is None on any failure.
    """
    out: dict[str, float | None] = {"sh_yi": None, "sz_yi": None}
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
            amt = float(parts[9])
        except (TypeError, ValueError):
            continue
        if amt <= 0:
            continue
        if "sh000001" in head:
            out["sh_yi"] = round(amt / 1e8, 1)
        elif "sz399001" in head:
            out["sz_yi"] = round(amt / 1e8, 1)
    return out


def fetch_prev_turnover(prev_date: date) -> dict[str, Any] | None:
    """Fetch previous trading day's SH+SZ turnover (亿元). None on any failure."""
    got = _fetch_eastmoney(prev_date)
    if got:
        return got
    return _fetch_exchange(prev_date)


def attach_prev_turnover(turnover: dict[str, Any], prev_date: date | None) -> dict[str, Any]:
    """Fill prev_yi/chg_pct in-place from fetch_prev_turnover; leave None if unavailable."""
    if prev_date is None or turnover.get("total_yi") is None:
        return turnover
    got = fetch_prev_turnover(prev_date)
    if not got:
        return turnover
    prev_yi = got.get("prev_yi")
    if prev_yi and prev_yi > 0:
        turnover["prev_yi"] = prev_yi
        turnover["chg_pct"] = round((turnover["total_yi"] - prev_yi) / prev_yi * 100.0, 1)
        turnover["prev_date"] = prev_date.isoformat()
        turnover["prev_source"] = got.get("source")
    return turnover
