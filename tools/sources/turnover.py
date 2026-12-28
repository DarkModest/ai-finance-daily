"""Previous-trading-day A-share turnover (SH + SZ), same 亿元 caliber as the issue.

Steady state reads yesterday's full-day turnover and intraday cumulative curve from
the local snapshot cache under ``cache/turnover`` with zero upstream requests.
Cold starts, interrupted sessions, or missing/invalid snapshots fall back in order
to Tencent daily klines (+ best-effort minute curves), THS daily klines, then the
official exchange summaries (SSE 每日股票成交概况 + SZSE 证券类别统计).  Eastmoney
``push2his`` is never used by ``fetch_prev_turnover``.  No value is ever fabricated:
every failure path returns ``None``.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import date, datetime
from pathlib import Path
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

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_DIR = ROOT / "cache" / "turnover"
CACHE_DIR_ENV = "AFD_TURNOVER_CACHE_DIR"

EM_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get"
TENCENT_MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
THS_KLINE_URL = "https://quota-h.10jqka.com.cn/fuyao/common_hq_aggr/quote/v1/single_kline"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
TIMEOUT = 8
SECIDS = {"sh": "1.000001", "sz": "0.399001"}
TENCENT_SYMBOLS = {"sh": "sh000001", "sz": "sz399001"}
TENCENT_HEADERS = {"User-Agent": UA, "Referer": "https://gu.qq.com/"}
THS_SYMBOLS = {"sh": ("1A0001", "16"), "sz": ("399001", "32")}
THS_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://stock.10jqka.com.cn/",
    "Content-Type": "application/json",
}
SINA_HQ_URL = "https://hq.sinajs.cn/list=sh000001,sz399001"
SINA_HQ_HEADERS = {"Referer": "https://finance.sina.com.cn", "User-Agent": UA}


# --------------------------------------------------------------------------- #
# Eastmoney push2his (legacy helpers kept for backwards compatibility / tests;
# never called by fetch_prev_turnover)
# --------------------------------------------------------------------------- #

def _em_text(params: dict[str, str]) -> str | None:
    if is_push2_blocked("push2his"):
        log.info("turnover eastmoney skipped: push2his_blocked (%s)", push2_blocked_reason("push2his"))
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
            mark_push2_blocked(f"turnover push2his HTTP {r.status_code}", host="push2his")
            return None
    except requests.RequestException as exc:
        last_err = str(exc)
        log.warning("turnover eastmoney requests failed: %s", exc)
        if is_push2_block_error(exc):
            mark_push2_blocked(f"turnover push2his: {exc}", host="push2his")
            return None
    if is_push2_blocked("push2his"):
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
            mark_push2_blocked(f"turnover push2his curl: {curl_err[:160]}", host="push2his")
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("turnover eastmoney curl failed: %s", exc)
        if is_push2_block_error(exc):
            mark_push2_blocked(f"turnover push2his curl: {exc}", host="push2his")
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
    if is_push2_blocked("push2his"):
        return None
    day = prev_date.isoformat()
    sh = _em_amount_for_date(SECIDS["sh"], day)
    if sh is None or not (math.isfinite(sh) and sh > 0) or is_push2_blocked("push2his"):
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


# --------------------------------------------------------------------------- #
# Date / number / time normalization helpers
# --------------------------------------------------------------------------- #

_SINA_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ISO_DATE_FULL_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _parse_iso_day(val: Any) -> date | None:
    s = str(val or "").strip()
    if not _ISO_DATE_FULL_RE.fullmatch(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _norm_day(val: Any) -> date | None:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return _parse_iso_day(val)


def _norm_hhmm(val: Any) -> str | None:
    if val is None:
        return None
    m = _HHMM_RE.fullmatch(str(val).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def _pos_num(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def _clean_cum(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for key, val in raw.items():
        hk = _norm_hhmm(key)
        fv = _pos_num(val)
        if hk is None or fv is None:
            continue
        out[hk] = round(fv, 2)
    return out


# --------------------------------------------------------------------------- #
# Local on-disk snapshot cache
# --------------------------------------------------------------------------- #

def _cache_dir(cache_dir: str | Path | None = None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    env = os.environ.get(CACHE_DIR_ENV)
    if env and env.strip():
        return Path(env.strip())
    return DEFAULT_CACHE_DIR


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> bool:
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        log.warning("turnover cache write failed for %s: %s", path, exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _validate_snapshot(payload: Any, d: date) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if _norm_day(payload.get("date")) != d:
        return None
    total = _pos_num(payload.get("total_yi"))
    if total is None:
        return None
    out = dict(payload)
    out["date"] = d.isoformat()
    out["total_yi"] = round(total, 2)
    out["cum_yi"] = _clean_cum(payload.get("cum_yi"))
    sh = _pos_num(payload.get("sh_yi"))
    sz = _pos_num(payload.get("sz_yi"))
    out["sh_yi"] = round(sh, 1) if sh is not None else None
    out["sz_yi"] = round(sz, 1) if sz is not None else None
    out["full_day"] = payload.get("full_day") is True
    out["source"] = str(payload.get("source") or "")
    return out


def record_turnover_snapshot(
    day: date | str,
    *,
    total_yi: float | None = None,
    sh_yi: float | None = None,
    sz_yi: float | None = None,
    cum_yi: dict[str, float] | None = None,
    full_day: bool | None = None,
    source: str = "live",
    cache_dir: str | Path | None = None,
) -> None:
    """Merge one day's turnover snapshot into ``cache/turnover`` (best effort).

    Never overwrites a larger/fuller curve with an empty or partial one: totals and
    per-minute cumulative points keep the max of existing and incoming values, and a
    known ``full_day=True`` is never downgraded.  Invalid/non-finite/<=0 totals are
    ignored.  Disk failures are logged and swallowed.
    """
    d = _norm_day(day)
    if d is None:
        return
    base = _cache_dir(cache_dir)
    path = base / f"{d.isoformat()}.json"
    existing = _read_json_file(path)
    if not isinstance(existing, dict) or _norm_day(existing.get("date")) != d:
        existing = None

    merged_cum = _clean_cum(existing.get("cum_yi") if existing else None)
    new_cum = _clean_cum(cum_yi)
    for key, val in new_cum.items():
        merged_cum[key] = round(max(val, merged_cum.get(key, 0.0)), 2)

    new_total = _pos_num(total_yi)
    old_total = _pos_num(existing.get("total_yi")) if existing else None
    if new_total is None:
        total_out = old_total
    elif old_total is None:
        total_out = new_total
    else:
        total_out = max(old_total, new_total)

    new_sh = _pos_num(sh_yi)
    new_sz = _pos_num(sz_yi)
    old_sh = _pos_num(existing.get("sh_yi")) if existing else None
    old_sz = _pos_num(existing.get("sz_yi")) if existing else None
    sh_out = max((x for x in (old_sh, new_sh) if x is not None), default=None)
    sz_out = max((x for x in (old_sz, new_sz) if x is not None), default=None)

    has_new = (
        new_total is not None
        or new_sh is not None
        or new_sz is not None
        or bool(new_cum)
        or full_day is True
    )
    if not has_new:
        return

    full_out = bool((existing.get("full_day") is True) if existing else False)
    if full_day is True:
        full_out = True
    src = str(source or (existing.get("source") if existing else "") or "live")
    updated_at = datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")
    payload: dict[str, Any] = {
        "date": d.isoformat(),
        "cum_yi": dict(sorted(merged_cum.items())),
        "total_yi": round(total_out, 2) if total_out is not None else None,
        "sh_yi": round(sh_out, 1) if sh_out is not None else None,
        "sz_yi": round(sz_out, 1) if sz_out is not None else None,
        "full_day": full_out,
        "source": src,
        "updated_at": updated_at,
    }
    if not _atomic_write_json(path, payload):
        return

    latest_path = base / "latest.json"
    latest = _read_json_file(latest_path)
    latest_d = _norm_day(latest.get("date")) if isinstance(latest, dict) else None
    if latest_d is None or d >= latest_d:
        _atomic_write_json(latest_path, payload)


def record_today_turnover(
    total_yi: float,
    sh_yi: float | None = None,
    sz_yi: float | None = None,
    session_date: date | str | None = None,
    *,
    hhmm: str | None = None,
    full_day: bool | None = None,
    cache_dir: str | Path | None = None,
) -> None:
    """Record today's (or ``session_date``'s) turnover, optionally with one curve point."""
    total = _pos_num(total_yi)
    if total is None:
        return
    if session_date is None:
        d = datetime.now(TZ_SHANGHAI).date()
    else:
        d = _norm_day(session_date)
        if d is None:
            return
    norm_hh = _norm_hhmm(hhmm) if hhmm is not None else None
    cum = {norm_hh: total} if norm_hh is not None else None
    if full_day is None:
        if hhmm is None:
            full_day = True
        elif norm_hh is not None:
            full_day = norm_hh >= "15:00"
        else:
            full_day = False
    record_turnover_snapshot(
        d,
        total_yi=total,
        sh_yi=sh_yi,
        sz_yi=sz_yi,
        cum_yi=cum,
        full_day=full_day,
        source="live",
        cache_dir=cache_dir,
    )


def read_local_snapshot(day: date, cache_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Read a valid local snapshot for the exact ``day``, or None."""
    d = _norm_day(day)
    if d is None:
        return None
    base = _cache_dir(cache_dir)
    out = _validate_snapshot(_read_json_file(base / f"{d.isoformat()}.json"), d)
    if out is not None:
        return out
    # Last-good fallback: latest.json only when it describes the same exact day.
    return _validate_snapshot(_read_json_file(base / "latest.json"), d)


def yest_same_from_snapshot(day: date, hhmm: str, cache_dir: str | Path | None = None) -> float | None:
    """Return yesterday's cumulative turnover (亿元) at the latest curve minute <= hhmm."""
    target = _norm_hhmm(hhmm)
    if target is None:
        return None
    snap = read_local_snapshot(day, cache_dir=cache_dir)
    if not snap:
        return None
    cum = snap.get("cum_yi")
    if not isinstance(cum, dict) or not cum:
        return None
    best_key: str | None = None
    best_val: float | None = None
    for key, val in cum.items():
        hk = _norm_hhmm(key)
        fv = _pos_num(val)
        if hk is None or fv is None:
            continue
        if hk <= target and (best_key is None or hk > best_key):
            best_key, best_val = hk, fv
    if best_val is None:
        return None
    return round(best_val, 2)


def compute_same_time_compare(
    prev_date: date,
    now_hhmm: str,
    current_total_yi: float,
    cache_dir: str | Path | None = None,
) -> tuple[float | None, float | None]:
    """Return ``(yest_same_yi, same_time_chg_pct)`` from the local curve snapshot.

    ``same_time_chg_pct`` is rounded to 2 decimals and only computed when both
    ``yest_same_yi`` and ``current_total_yi`` are finite and > 0.
    """
    yest_same = yest_same_from_snapshot(prev_date, now_hhmm, cache_dir=cache_dir)
    if yest_same is None:
        return (None, None)
    current = _pos_num(current_total_yi)
    if current is None:
        return (yest_same, None)
    chg = round((current / yest_same - 1.0) * 100.0, 2)
    return (yest_same, chg)


# --------------------------------------------------------------------------- #
# Non-push2his fallback sources
# --------------------------------------------------------------------------- #

def _get_json(url: str, *, params: dict[str, str], headers: dict[str, str]) -> dict[str, Any] | None:
    try:
        r = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
        if r.status_code != 200 or not (r.text or "").strip():
            log.warning("turnover GET %s -> HTTP %s", url, getattr(r, "status_code", "?"))
            return None
        payload = json.loads(r.text)
    except (requests.RequestException, ValueError) as exc:
        log.warning("turnover GET %s failed: %s", url, exc)
        return None
    return payload if isinstance(payload, dict) else None


def _post_json(url: str, *, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any] | None:
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=TIMEOUT)
        if r.status_code != 200 or not (r.text or "").strip():
            log.warning("turnover POST %s -> HTTP %s", url, getattr(r, "status_code", "?"))
            return None
        data = json.loads(r.text)
    except (requests.RequestException, ValueError) as exc:
        log.warning("turnover POST %s failed: %s", url, exc)
        return None
    return data if isinstance(data, dict) else None


def _tencent_kline_amount(sym: str, day_iso: str) -> float | None:
    payload = _get_json(
        TENCENT_KLINE_URL,
        params={"param": f"{sym},day,,,10,"},
        headers=TENCENT_HEADERS,
    )
    if not payload:
        return None
    data = payload.get("data")
    node = data.get(sym) if isinstance(data, dict) else None
    if not isinstance(node, dict):
        return None
    rows = node.get("day")
    if not isinstance(rows, list) or not rows:
        rows = node.get("qfqday")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 9:
            continue
        if str(row[0]).strip() != day_iso:
            continue
        try:
            amount_wan = float(row[8])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(amount_wan) and amount_wan > 0):
            continue
        yi = amount_wan / 10000.0
        if math.isfinite(yi) and yi > 0:
            return yi
    return None


def _tencent_minute_curve(sym: str, day_compact: str) -> dict[str, float] | None:
    payload = _get_json(
        TENCENT_MINUTE_URL,
        params={"code": sym},
        headers=TENCENT_HEADERS,
    )
    if not payload:
        return None
    data = payload.get("data")
    node = data.get(sym) if isinstance(data, dict) else None
    entries = node.get("data") if isinstance(node, dict) else None
    if not isinstance(entries, list):
        return None
    day_rows = None
    for entry in entries:
        if isinstance(entry, dict) and str(entry.get("date", "")).strip() == day_compact:
            day_rows = entry.get("data")
            break
    if not isinstance(day_rows, list):
        return None
    curve: dict[str, float] = {}
    for line in day_rows:
        parts = str(line).split()
        if len(parts) < 4:
            continue
        raw_time = parts[0]
        if len(raw_time) != 4 or not raw_time.isdigit():
            continue
        hhmm = f"{raw_time[:2]}:{raw_time[2:]}"
        if _norm_hhmm(hhmm) is None:
            continue
        try:
            amount_yuan = float(parts[3])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(amount_yuan) and amount_yuan > 0):
            continue
        curve[hhmm] = round(amount_yuan / 1e8, 2)
    return curve or None


def _combine_curves(sh_curve: dict[str, float] | None, sz_curve: dict[str, float] | None) -> dict[str, float] | None:
    if not sh_curve or not sz_curve:
        return None
    common = sorted(set(sh_curve) & set(sz_curve))
    if not common:
        return None
    out: dict[str, float] = {}
    for key in common:
        val = sh_curve[key] + sz_curve[key]
        if math.isfinite(val) and val > 0:
            out[key] = round(val, 2)
    return out or None


def _fetch_tencent_kline(prev_date: date, cache_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Tencent daily klines for SH+SZ on ``prev_date`` (+ best-effort minute curves)."""
    d = _norm_day(prev_date)
    if d is None:
        return None
    day_iso = d.isoformat()
    sh = _tencent_kline_amount(TENCENT_SYMBOLS["sh"], day_iso)
    sz = _tencent_kline_amount(TENCENT_SYMBOLS["sz"], day_iso)
    if sh is None or sz is None:
        return None
    total = sh + sz
    if not (math.isfinite(total) and total > 0):
        return None
    curve: dict[str, float] | None = None
    try:
        compact = d.strftime("%Y%m%d")
        sh_curve = _tencent_minute_curve(TENCENT_SYMBOLS["sh"], compact)
        sz_curve = _tencent_minute_curve(TENCENT_SYMBOLS["sz"], compact)
        curve = _combine_curves(sh_curve, sz_curve)
    except Exception as exc:  # noqa: BLE001 - minute curve is best effort only
        log.warning("turnover tencent minute curve failed: %s", exc)
        curve = None
    record_turnover_snapshot(
        d,
        total_yi=round(total, 1),
        sh_yi=round(sh, 1),
        sz_yi=round(sz, 1),
        cum_yi=curve,
        full_day=True,
        source="tencent_kline",
        cache_dir=cache_dir,
    )
    return {
        "prev_yi": round(total, 1),
        "sh_yi": round(sh, 1),
        "sz_yi": round(sz, 1),
        "source": "tencent_kline",
        "date": day_iso,
    }


def _ths_kline_amount(code: str, market: str, day_iso: str) -> float | None:
    payload = _post_json(
        THS_KLINE_URL,
        payload={
            "code_list": [{"codes": [code], "market": market}],
            "data_fields": ["1", "7", "8", "9", "11", "13", "19"],
            "trade_class": "intraday",
            "time_period": "day_1",
            "trade_date": -1,
            "begin_time": 0,
            "end_time": int(time.time() * 1000),
            "adjust_type": "actual",
        },
        headers=THS_HEADERS,
    )
    if not payload:
        return None
    data = payload.get("data")
    quote_data = data.get("quote_data") if isinstance(data, dict) else None
    if not isinstance(quote_data, list) or not quote_data:
        return None
    first = quote_data[0]
    rows = first.get("value") if isinstance(first, dict) else None
    if not isinstance(rows, list):
        return None
    for bar in rows:
        if not isinstance(bar, (list, tuple)) or len(bar) < 7:
            continue
        try:
            ts_ms = float(bar[0])
            amount_yuan = float(bar[6])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(ts_ms) and ts_ms > 0):
            continue
        try:
            bar_day = datetime.fromtimestamp(ts_ms / 1000.0, tz=TZ_SHANGHAI).date().isoformat()
        except (OSError, OverflowError, ValueError):
            continue
        if bar_day != day_iso:
            continue
        if not (math.isfinite(amount_yuan) and amount_yuan > 0):
            continue
        yi = amount_yuan / 1e8
        if math.isfinite(yi) and yi > 0:
            return yi
    return None


def _fetch_ths_kline(prev_date: date, cache_dir: str | Path | None = None) -> dict[str, Any] | None:
    """THS daily klines for SH+SZ on ``prev_date``."""
    d = _norm_day(prev_date)
    if d is None:
        return None
    day_iso = d.isoformat()
    sh_code, sh_mkt = THS_SYMBOLS["sh"]
    sz_code, sz_mkt = THS_SYMBOLS["sz"]
    sh = _ths_kline_amount(sh_code, sh_mkt, day_iso)
    sz = _ths_kline_amount(sz_code, sz_mkt, day_iso)
    if sh is None or sz is None:
        return None
    total = sh + sz
    if not (math.isfinite(total) and total > 0):
        return None
    record_turnover_snapshot(
        d,
        total_yi=round(total, 1),
        sh_yi=round(sh, 1),
        sz_yi=round(sz, 1),
        full_day=True,
        source="ths_kline",
        cache_dir=cache_dir,
    )
    return {
        "prev_yi": round(total, 1),
        "sh_yi": round(sh, 1),
        "sz_yi": round(sz, 1),
        "source": "ths_kline",
        "date": day_iso,
    }


def _valid_prev_result(got: Any, target_day: date) -> bool:
    if not isinstance(got, dict):
        return False
    got_d = _parse_iso_day(got.get("date"))
    if got_d is None or got_d != target_day:
        return False
    return _pos_num(got.get("prev_yi")) is not None


def fetch_prev_turnover(prev_date: date, cache_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Previous trading day's SH+SZ turnover (亿元); local snapshot first, 0 upstream on hit.

    Fallback chain (bounded to one round, never push2his):
    tencent_kline -> ths_kline -> sse_szse.  Each success is persisted locally.
    """
    d = _norm_day(prev_date)
    if d is None:
        return None
    snap = read_local_snapshot(d, cache_dir=cache_dir)
    if snap is not None:
        return {
            "prev_yi": round(snap["total_yi"], 1),
            "sh_yi": snap.get("sh_yi"),
            "sz_yi": snap.get("sz_yi"),
            "source": "local_snapshot",
            "date": d.isoformat(),
        }
    for fetcher, default_source in (
        (_fetch_tencent_kline, "tencent_kline"),
        (_fetch_ths_kline, "ths_kline"),
    ):
        try:
            got = fetcher(d, cache_dir=cache_dir)
        except Exception as exc:  # noqa: BLE001 - fallback chain must stay bounded
            log.warning("turnover %s fallback failed: %s", default_source, exc)
            got = None
        if _valid_prev_result(got, d):
            record_turnover_snapshot(
                d,
                total_yi=got.get("prev_yi"),
                sh_yi=got.get("sh_yi"),
                sz_yi=got.get("sz_yi"),
                full_day=True,
                source=str(got.get("source") or default_source),
                cache_dir=cache_dir,
            )
            return got
    try:
        got = _fetch_exchange(d)
    except Exception as exc:  # noqa: BLE001 - official fallback must stay bounded
        log.warning("turnover sse_szse fallback failed: %s", exc)
        got = None
    if _valid_prev_result(got, d):
        record_turnover_snapshot(
            d,
            total_yi=got.get("prev_yi"),
            sh_yi=got.get("sh_yi"),
            sz_yi=got.get("sz_yi"),
            full_day=True,
            source=str(got.get("source") or "sse_szse"),
            cache_dir=cache_dir,
        )
        return got
    return None


def attach_prev_turnover(
    turnover: dict[str, Any],
    prev_date: date | None,
    *,
    now_hhmm: str | None = None,
    cache_dir: str | Path | None = None,
    session_date: date | str | None = None,
) -> dict[str, Any]:
    """Fill prev_yi/chg_pct/yest_full_yi in-place; leave None if unavailable/stale.

    Static ``chg_pct`` always compares against yesterday's full-day ``prev_yi``
    (validate_core A3 + template SSR).  Same-time comparison is exposed separately
    via ``compute_same_time_compare`` and never written into ``yest_same_yi`` here.
    """
    total = turnover.get("total_yi")
    if prev_date is None or isinstance(total, bool) or not isinstance(total, (int, float)) or not (math.isfinite(total) and total > 0):
        return turnover
    d_prev = _norm_day(prev_date)
    if d_prev is None:
        return turnover
    if session_date is not None:
        try:
            record_today_turnover(
                total,
                sh_yi=turnover.get("sh_yi"),
                sz_yi=turnover.get("sz_yi"),
                session_date=session_date,
                hhmm=now_hhmm,
                cache_dir=cache_dir,
            )
        except Exception as exc:  # noqa: BLE001 - local cache write is best effort
            log.warning("turnover record today failed: %s", exc)
    if cache_dir is None:
        got = fetch_prev_turnover(d_prev)
    else:
        got = fetch_prev_turnover(d_prev, cache_dir=cache_dir)
    if not got:
        return turnover
    got_date_raw = got.get("date")
    got_d = _parse_iso_day(got_date_raw)
    if got_d is None or got_d != d_prev:
        log.warning(
            "turnover invalid/mismatched prev date: got=%s target=%s",
            got_date_raw, d_prev.isoformat(),
        )
        return turnover
    got_day = got_d.isoformat()
    prev_yi = got.get("prev_yi")
    if isinstance(prev_yi, (int, float)) and not isinstance(prev_yi, bool) and math.isfinite(prev_yi) and prev_yi > 0:
        turnover["prev_yi"] = prev_yi
        turnover["chg_pct"] = round((total - prev_yi) / prev_yi * 100.0, 1)
        turnover["prev_date"] = got_day
        turnover["prev_source"] = got.get("source")
        turnover["yest_full_yi"] = prev_yi
    return turnover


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
        d_val = _parse_iso_day(d_str) if d_str else None
        if d_val is None or d_val > target_day:
            continue
        if "sh000001" in head:
            out["sh_yi"] = round(amt, 1)
        elif "sz399001" in head:
            out["sz_yi"] = round(amt, 1)
        else:
            continue
        dates.append(d_val.isoformat())
    out["date"] = max(dates) if dates else None
    return out
