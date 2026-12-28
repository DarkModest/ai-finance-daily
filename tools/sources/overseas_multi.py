"""Multi-source overseas (US/JP/KR) quote adapter with an ordered fallback chain.

Public API::

    fetch_overseas_multi(symbols_cfg=None) -> (us_obj, jpkr_obj, extras, provenance)

Chain (first change-bearing success per symbol wins; see SOURCE_ORDER):
    1. Yahoo chart API   query1.finance.yahoo.com/v8/finance/chart/<SYM>
    2. sina hq           hq.sinajs.cn (Referer finance.sina.com.cn)
    3. Tencent           qt.gtimg.cn
    4. Treasury/FRED/Naver/eastmoney kline/akshare
    5. Stooq CSV         stooq.com/q/l/?s=<sym>&f=sd2t2ohlcv&h&e=csv (value-only fallback)
    6. yfinance          last resort (also enriches Stooq value-only fills)

Every source is best effort: a blocked / rate-limited / empty source is skipped
and recorded honestly in ``provenance`` (status ``ok`` / ``fallback`` /
``unavailable``). The function never fabricates values and never zero-fills.
It raises only when *every* source yields nothing at all.

The design keeps every network access behind a module-level ``_fetch_*``
function taking a list of :class:`Spec` and returning ``{key: quote}`` so tests
can monkeypatch the chain fully offline.
"""
from __future__ import annotations

import contextvars
import csv
import io
import json
import logging
import math
import shutil
import subprocess
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from typing import Any, Callable

import requests

from tools.lib.constants import TZ_SHANGHAI
from tools.lib.fetch_policy import (
    ScopedDict,
    is_push2_block_error,
    is_push2_blocked,
    mark_push2_blocked,
    push2_blocked_reason,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
SINA_REFERER = "https://finance.sina.com.cn"
HTTP_TIMEOUT = 8
log = logging.getLogger(__name__)
EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_ScopedDict = ScopedDict


# Run-scoped dict (also reset via `.clear()` by cross-slice conftest).
LAST_OVERSEAS_EXTRAS: dict[str, Any] = _ScopedDict("overseas_multi_last_overseas_extras")


class BlockedSource(Exception):
    """Source is unreachable / blocked / rate-limited: stop trying it this run."""


# ---------------------------------------------------------------------------
# Symbol specification: one entry per quote we try to cover.
# ---------------------------------------------------------------------------


class Spec:
    __slots__ = ("key", "kind", "region", "name", "symbols", "unit")

    def __init__(
        self,
        key: str,
        kind: str,
        region: str | None,
        name: str,
        *,
        yahoo: str | None = None,
        stooq: str | None = None,
        sina: str | None = None,
        tencent: str | None = None,
        push2: str | None = None,
        push2his: str | None = None,
        naver: str | None = None,
        unit: str | None = None,
    ) -> None:
        self.key = key
        self.kind = kind  # index|bond|dxy|fx|commodity|leader
        self.region = region  # US|JP|KR|None
        self.name = name
        self.unit = unit
        self.symbols = {
            "yahoo": yahoo,
            "stooq": stooq,
            "sina": sina,
            "tencent": tencent,
            "push2": push2,
            "push2his": push2his,
            "naver": naver,
        }

    def sym(self, source: str) -> str | None:
        return self.symbols.get(source)


US_INDEX = [
    Spec("GSPC", "index", "US", "标普500", yahoo="^GSPC", stooq="^spx", sina="gb_$inx", tencent="usINX", push2="100.SPX"),
    Spec("IXIC", "index", "US", "纳斯达克", yahoo="^IXIC", stooq="^ndq", sina="gb_$ixic", tencent="usIXIC", push2="100.NDX"),
    Spec("DJI", "index", "US", "道琼斯", yahoo="^DJI", stooq="^dji", sina="gb_$dji", tencent="usDJI", push2="100.DJIA"),
    Spec("SOX", "index", "US", "费城半导体", yahoo="^SOX", stooq="^sox", sina="gb_$sox", tencent="usSOX"),
]
US_BOND = [
    Spec("TNX", "bond", "US", "美国10年期国债收益率", yahoo="^TNX", stooq="^tnx", sina="gb_$tnx", tencent="usTNX", push2="171.US10Y", push2his="171.US10Y"),
]
US_DXY = [
    Spec("DXY", "dxy", "US", "美元指数", yahoo="DX-Y.NYB", stooq="dx.f", sina="gb_$dxy", tencent="usDXY", push2="100.UDI", push2his="100.UDI", naver=".DXY"),
]
JPKR_INDEX = [
    # Sina int_nikkei is frozen at a stale print (44946.64, no date); use live b_NKY / b_KOSPI.
    Spec("N225", "index", "JP", "日经225", yahoo="^N225", stooq="^nkx", sina="b_NKY", tencent="jpN225", push2="100.N225", push2his="100.N225", naver=".N225"),
    Spec("KS11", "index", "KR", "韩国KOSPI", yahoo="^KS11", stooq="^kospi", sina="b_KOSPI", tencent="krKOSPI", push2="100.KS11", push2his="100.KS11", naver="KOSPI"),
]
FX = [
    Spec("USDCNY", "fx", None, "美元/人民币", yahoo="CNY=X", stooq="usdcny", sina="fx_susdcny", push2="133.USDCNH"),
    Spec("USDJPY", "fx", "JP", "美元/日元", yahoo="JPY=X", stooq="usdjpy", sina="fx_susdjpy", push2="119.USDJPY"),
    Spec("USDKRW", "fx", "KR", "美元/韩元", yahoo="KRW=X", stooq="usdkrw", sina="fx_susdkrw", push2="119.USDKRW"),
]
COMMODITY = [
    Spec("GOLD", "commodity", None, "黄金", unit="USD/oz", yahoo="GC=F", stooq="xauusd", sina="hf_GC", push2="101.GC00Y"),
    Spec("OIL", "commodity", None, "布油", unit="USD/bbl", yahoo="BZ=F", sina="hf_OIL", push2="112.B00Y", push2his="112.B00Y"),
]
US_LEADERS = [
    Spec("NVDA", "leader", "US", "英伟达", yahoo="NVDA", sina="gb_nvda", tencent="usNVDA"),
    Spec("AAPL", "leader", "US", "苹果", yahoo="AAPL", sina="gb_aapl", tencent="usAAPL"),
    Spec("MSFT", "leader", "US", "微软", yahoo="MSFT", sina="gb_msft", tencent="usMSFT"),
    Spec("GOOGL", "leader", "US", "谷歌", yahoo="GOOGL", sina="gb_googl", tencent="usGOOGL"),
    Spec("AMZN", "leader", "US", "亚马逊", yahoo="AMZN", sina="gb_amzn", tencent="usAMZN"),
    Spec("META", "leader", "US", "Meta", yahoo="META", sina="gb_meta", tencent="usMETA"),
    Spec("TSLA", "leader", "US", "特斯拉", yahoo="TSLA", sina="gb_tsla", tencent="usTSLA"),
    Spec("AMD", "leader", "US", "AMD", yahoo="AMD", sina="gb_amd", tencent="usAMD"),
    Spec("AVGO", "leader", "US", "博通", yahoo="AVGO", sina="gb_avgo", tencent="usAVGO"),
    Spec("TSM", "leader", "US", "台积电", yahoo="TSM", sina="gb_tsm", tencent="usTSM"),
]
JP_LEADERS = [
    Spec("7203", "leader", "JP", "丰田汽车", yahoo="7203.T", tencent="jp7203"),
    Spec("6758", "leader", "JP", "索尼", yahoo="6758.T", tencent="jp6758"),
    Spec("9984", "leader", "JP", "软银", yahoo="9984.T", tencent="jp9984"),
    Spec("8035", "leader", "JP", "东京电子", yahoo="8035.T", tencent="jp8035"),
    Spec("6857", "leader", "JP", "爱德万测试", yahoo="6857.T", tencent="jp6857"),
]
KR_LEADERS = [
    Spec("005930", "leader", "KR", "三星电子", yahoo="005930.KS", tencent="kr005930"),
    Spec("000660", "leader", "KR", "SK海力士", yahoo="000660.KS", tencent="kr000660"),
]

ALL_SPECS: list[Spec] = (
    US_INDEX + US_BOND + US_DXY + JPKR_INDEX + FX + COMMODITY + US_LEADERS + JP_LEADERS + KR_LEADERS
)
SPEC_BY_KEY = {s.key: s for s in ALL_SPECS}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")


def _f(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    else:
        text = str(val).strip().replace(",", "").replace("%", "")
        if not text or text in ("-", "--", "nan", "NaN", "None", "null", "N/A"):
            return None
        try:
            f = float(text)
        except ValueError:
            return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _r(val: float | None, digits: int = 2) -> float | None:
    return round(val, digits) if val is not None else None


def _mk_quote(value: float | None, prev: float | None = None, chg_pct: float | None = None,
              session_date: str | None = None) -> dict[str, Any] | None:
    value = _f(value)
    if value is None:
        return None
    prev = _f(prev)
    chg = None
    pct = _f(chg_pct)
    if prev is not None and prev > 0:
        chg = value - prev
        if pct is None:
            pct = (value / prev - 1.0) * 100.0
    return {
        "value": _r(value),
        "prev_close": _r(prev),
        "chg": _r(chg),
        "chg_pct": _r(pct),
        "session_date": (session_date or "")[:10] or None,
    }


def _session_from(text: str) -> str | None:
    """Extract a YYYY-MM-DD date embedded in a free-form string."""
    import re

    m = re.search(r"(\d{4}-\d{2}-\d{2})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"(\d{4}/\d{2}/\d{2})", text or "")
    if m:
        return m.group(1).replace("/", "-")
    return None


_SOURCE_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "overseas_source_deadline", default=None
)


def _past_deadline() -> bool:
    dl = _SOURCE_DEADLINE.get()
    return dl is not None and time.monotonic() > dl


def _get(url: str, *, headers: dict[str, str] | None = None,
         params: dict[str, str] | None = None,
         timeout: float | None = None) -> requests.Response:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    if timeout is None:
        timeout = min(float(HTTP_TIMEOUT), 6.0)
        dl = _SOURCE_DEADLINE.get()
        if dl is not None:
            timeout = max(0.5, min(timeout, dl - time.monotonic()))
    return requests.get(url, headers=hdrs, params=params, timeout=timeout)


# ---------------------------------------------------------------------------
# Source 1: Yahoo chart API
# ---------------------------------------------------------------------------


def _fetch_yahoo(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for spec in specs:
        if _past_deadline():
            break
        sym = spec.sym("yahoo")
        if not sym:
            continue
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(sym)}?range=5d&interval=1d"
        try:
            resp = _get(url)
        except requests.RequestException as exc:
            raise BlockedSource(f"yahoo connection: {exc}") from exc
        if resp.status_code in (401, 403, 429):
            raise BlockedSource(f"yahoo HTTP {resp.status_code} (blocked/rate-limited)")
        if resp.status_code != 200:
            continue
        try:
            payload = json.loads(resp.text)
            result = payload["chart"]["result"][0]
            closes = result["indicators"]["quote"][0]["close"]
            ts = result.get("timestamp") or []
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        # Filter (timestamp, close) pairs together so dropping a None close never
        # misaligns the session date with its quote value.
        if ts:
            pairs = [(t, c) for t, c in zip(ts, closes) if c is not None and _f(c) is not None]
        else:
            pairs = [(None, c) for c in closes if c is not None and _f(c) is not None]
        if len(pairs) < 2:
            continue
        last_t, val = pairs[-1]
        prev = pairs[-2][1]
        sdate = None
        if last_t is not None:
            try:
                sdate = datetime.fromtimestamp(int(last_t), TZ_SHANGHAI).strftime("%Y-%m-%d")
            except (ValueError, OSError, OverflowError, TypeError):
                sdate = None
        q = _mk_quote(val, prev, session_date=sdate)
        if q:
            out[spec.key] = q
    return out


# ---------------------------------------------------------------------------
# Source 2: Stooq CSV
# ---------------------------------------------------------------------------


def _fetch_stooq(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    targets = [s for s in specs if s.sym("stooq")]
    for i, spec in enumerate(targets):
        if _past_deadline():
            break
        sym = spec.sym("stooq")
        url = f"https://stooq.com/q/l/?s={requests.utils.quote(sym)}&f=sd2t2ohlcv&h&e=csv"
        try:
            resp = _get(url)
        except requests.RequestException as exc:
            # A connection-level failure means the host is unreachable; stop the whole source.
            raise BlockedSource(f"stooq connection: {exc}") from exc
        text = (resp.text or "").strip()
        if resp.status_code != 200 or "Date," not in text:
            # Stooq answers every symbol with a generic 404 HTML page when the host is
            # blocked/moved; don't burn a timeout on each remaining symbol.
            raise BlockedSource(f"stooq: HTTP {resp.status_code}, non-CSV response (blocked)")
        lines = text.splitlines()
        if len(lines) < 2:
            continue
        header = [h.strip() for h in lines[0].split(",")]
        row = [c.strip() for c in lines[1].split(",")]
        rec = dict(zip(header, row))
        q = _mk_quote(_f(rec.get("Close")), None, session_date=rec.get("Date"))
        if q:
            out[spec.key] = q
    return out


# ---------------------------------------------------------------------------
# Source 2b: US Treasury official CSV (DGS10 / "10 Yr") — authoritative prior close
# ---------------------------------------------------------------------------


def _iso_date(text: str) -> str | None:
    """Parse a treasury/FRED date cell (MM/DD/YYYY or YYYY-MM-DD) to ISO YYYY-MM-DD."""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _parse_treasury_yield_csv(text: str) -> dict[str, Any] | None:
    """Parse the treasury daily_treasury_yield_curve CSV, return latest 10Y close + prior."""
    rows = list(csv.reader(io.StringIO(text or "")))
    if len(rows) < 2:
        return None
    header = [h.strip().lower() for h in rows[0]]
    idx = None
    for i, h in enumerate(header):
        if h in ("10 yr", "10yr", "10 y", "10y", "dgs10", "10 year", "10-year"):
            idx = i
            break
    if idx is None:
        return None
    data: list[tuple[str, float]] = []
    for r in rows[1:]:
        if len(r) <= idx:
            continue
        iso = _iso_date(r[0])
        val = _f(r[idx])
        if iso and val is not None:
            data.append((iso, val))
    if not data:
        return None
    data.sort(key=lambda x: x[0])
    last = data[-1]
    prev = data[-2] if len(data) >= 2 else None
    return {"value": last[1], "prev": prev[1] if prev else None, "session_date": last[0]}


def _fetch_treasury(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not any(s.key == "TNX" for s in specs):
        return out
    year = datetime.now(TZ_SHANGHAI).year
    for y in (year, year - 1):
        url = f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{y}/all"
        params = {"type": "daily_treasury_yield_curve", "field_tdr_date_value": str(y), "page": "", "_format": "csv"}
        try:
            resp = _get(url, params=params)
        except requests.RequestException as exc:
            raise BlockedSource(f"treasury connection: {exc}") from exc
        if resp.status_code in (401, 403, 429):
            raise BlockedSource(f"treasury HTTP {resp.status_code} (blocked/rate-limited)")
        if resp.status_code != 200:
            continue
        body = (resp.text or "").lstrip("\ufeff")
        if not body or "date" not in body[:200].lower():
            continue
        parsed = _parse_treasury_yield_csv(body)
        if parsed:
            q = _mk_quote(parsed["value"], parsed["prev"], session_date=parsed["session_date"])
            if q:
                out["TNX"] = q
                break
    return out


# ---------------------------------------------------------------------------
# Source 2c: FRED CSV (DGS10) — last observation
# ---------------------------------------------------------------------------


def _parse_fred_csv(text: str) -> dict[str, Any] | None:
    """Parse a FRED graph CSV (observation_date,DGS10), return last + prior non-missing."""
    rows = list(csv.reader(io.StringIO(text or "")))
    if len(rows) < 2:
        return None
    header = [h.strip().lower() for h in rows[0]]
    idx = header.index("dgs10") if "dgs10" in header else (1 if len(header) > 1 else None)
    if idx is None:
        return None
    data: list[tuple[str, float]] = []
    for r in rows[1:]:
        if len(r) <= idx:
            continue
        iso = _iso_date(r[0])
        val = _f(r[idx])
        if iso and val is not None:
            data.append((iso, val))
    if not data:
        return None
    data.sort(key=lambda x: x[0])
    last = data[-1]
    prev = data[-2] if len(data) >= 2 else None
    return {"value": last[1], "prev": prev[1] if prev else None, "session_date": last[0]}


def _fetch_fred(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not any(s.key == "TNX" for s in specs):
        return out
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
    resp = None
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            # FRED can be slow; keep a tight per-attempt timeout so it never
            # eats the whole overseas budget, and retry once.
            resp = _get(url, timeout=6)
            break
        except requests.RequestException as exc:
            last_exc = exc
            time.sleep(0.4 * (attempt + 1))
    if resp is None:
        raise BlockedSource(f"fred connection: {last_exc}")
    if resp.status_code in (401, 403, 429):
        raise BlockedSource(f"fred HTTP {resp.status_code} (blocked/rate-limited)")
    if resp.status_code != 200:
        return out
    parsed = _parse_fred_csv(resp.text)
    if parsed:
        q = _mk_quote(parsed["value"], parsed["prev"], session_date=parsed["session_date"])
        if q:
            out["TNX"] = q
    return out


# ---------------------------------------------------------------------------
# Source 3: sina hq.sinajs.cn
# ---------------------------------------------------------------------------


def _parse_sina_line(code: str, raw: str) -> dict[str, Any] | None:
    parts = raw.split(",")
    if code.startswith("gb_"):
        # name, value, chg_pct, datetime, chg, prev, open, high, low, ...
        if len(parts) < 5 or parts[1] == "":
            return None
        value = _f(parts[1])
        chg = _f(parts[4])
        pct = _f(parts[2])
        prev = (value - chg) if (value is not None and chg is not None) else None
        return _mk_quote(value, prev, chg_pct=pct, session_date=_session_from(parts[3]) if len(parts) > 3 else None)
    if code.startswith("b_"):
        # name(0), value(1), chg(2), chg_pct(3), time12(4), time24(5), date(6), ..., open(8), prev_close(9)
        if len(parts) < 4 or parts[1] == "":
            return None
        value = _f(parts[1])
        chg = _f(parts[2])
        pct = _f(parts[3])
        prev = _f(parts[9]) if len(parts) > 9 else None
        if prev is None and value is not None and chg is not None:
            prev = value - chg
        sdate = _session_from(parts[6]) if len(parts) > 6 else None
        if sdate is None and len(parts) > 5:
            sdate = _session_from(parts[5])
        return _mk_quote(value, prev, chg_pct=pct, session_date=sdate)
    if code.startswith("int_"):
        # name, value, chg, chg_pct
        if len(parts) < 4 or parts[1] == "":
            return None
        return _mk_quote(_f(parts[1]), None, chg_pct=_f(parts[3]))
    if code.startswith("fx_"):
        # time, bid, ask, prev, ..., value(idx 8), name(9), chg_pct(10), chg(11)...
        if len(parts) < 10 or parts[8] == "":
            return None
        return {
            "value": _r(_f(parts[8]), 4),
            "prev_close": None,
            "chg": _r(_f(parts[11]), 4) if len(parts) > 11 else None,
            "chg_pct": _r(_f(parts[10]), 2) if len(parts) > 10 else None,
            # Never stamp today's date on an undated Sina FX quote.
            "session_date": _session_from(parts[-1]) or _session_from(raw),
        }
    if code.startswith("hf_"):
        # value(0),,bid,ask,high,low,time,open,prev_settle(8),...,date(12),name(13)
        if not parts or parts[0] == "":
            return None
        value = _f(parts[0])
        prev = _f(parts[8]) if len(parts) > 8 else None
        sdate = _session_from(parts[12]) if len(parts) > 12 else None
        return _mk_quote(value, prev, session_date=sdate)
    return None


def _fetch_sina(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    wanted = [(s.sym("sina"), s.key) for s in specs if s.sym("sina")]
    if not wanted:
        return out
    codes = ",".join(code for code, _ in wanted)
    url = f"https://hq.sinajs.cn/list={codes}"
    try:
        resp = _get(url, headers={"Referer": SINA_REFERER})
    except requests.RequestException as exc:
        raise BlockedSource(f"sina connection: {exc}") from exc
    if resp.status_code in (401, 403, 429):
        raise BlockedSource(f"sina HTTP {resp.status_code} (needs Referer / blocked)")
    if resp.status_code != 200:
        return out
    resp.encoding = "gbk"
    content = resp.text or ""
    key_by_code = {code: key for code, key in wanted}
    for line in content.splitlines():
        line = line.strip()
        if not line.startswith("var hq_str_"):
            continue
        try:
            head, body = line.split("=", 1)
            code = head.replace("var hq_str_", "").strip()
            raw = body.strip().strip(";").strip('"')
        except ValueError:
            continue
        if not raw:
            continue
        key = key_by_code.get(code)
        if not key:
            continue
        q = _parse_sina_line(code, raw)
        if q:
            out[key] = q
    return out


# ---------------------------------------------------------------------------
# Source 4: Tencent qt.gtimg.cn
# ---------------------------------------------------------------------------


def _parse_tencent_line(raw: str) -> dict[str, Any] | None:
    parts = raw.split("~")
    if len(parts) < 6:
        return None
    # ..., name(1), code(2), value(3), prev_close(4), open(5), ...
    value = _f(parts[3])
    prev = _f(parts[4])
    sdate = None
    for p in parts:
        d = _session_from(p)
        if d:
            sdate = d
            break
    return _mk_quote(value, prev, session_date=sdate)


def _fetch_tencent(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    wanted = [(s.sym("tencent"), s.key) for s in specs if s.sym("tencent")]
    if not wanted:
        return out
    codes = ",".join(code for code, _ in wanted)
    url = f"https://qt.gtimg.cn/q={codes}"
    try:
        resp = _get(url)
    except requests.RequestException as exc:
        raise BlockedSource(f"tencent connection: {exc}") from exc
    if resp.status_code in (401, 403, 429):
        raise BlockedSource(f"tencent HTTP {resp.status_code}")
    if resp.status_code != 200:
        return out
    resp.encoding = "gbk"
    key_by_code = {code: key for code, key in wanted}
    for line in (resp.text or "").splitlines():
        line = line.strip()
        if not line.startswith("v_") or "=" not in line:
            continue
        head, body = line.split("=", 1)
        code = head[2:].strip()
        raw = body.strip().strip(";").strip('"')
        if not raw:
            continue
        key = key_by_code.get(code)
        if not key:
            continue
        q = _parse_tencent_line(raw)
        if q:
            out[key] = q
    return out


# ---------------------------------------------------------------------------
# Source 5: akshare / eastmoney push2
# ---------------------------------------------------------------------------


def _fetch_akshare(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    # 5a. Direct eastmoney push2 — honours shared per-run push2_blocked breaker.
    push_specs = [(s.sym("push2"), s.key) for s in specs if s.sym("push2")]
    if push_specs and is_push2_blocked():
        log.info("overseas direct push2 skipped: push2_blocked (%s)", push2_blocked_reason())
    if push_specs and not is_push2_blocked():
        secids = ",".join(sec for sec, _ in push_specs)
        url = f"https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids={secids}"
        try:
            resp = _get(url)
            if resp.status_code == 200:
                diff = ((json.loads(resp.text).get("data") or {}).get("diff")) or []
                key_by_code = {sec.split(".")[-1]: key for sec, key in push_specs}
                for row in diff:
                    code = str(row.get("f12") or "")
                    key = key_by_code.get(code)
                    if not key:
                        continue
                    value = _f(row.get("f2"))
                    chg = _f(row.get("f4"))
                    prev = (value - chg) if (value is not None and chg is not None) else None
                    q = _mk_quote(value, prev, chg_pct=_f(row.get("f3")))
                    if q:
                        out[key] = q
            elif is_push2_block_error(f"HTTP {resp.status_code} {(resp.text or '')[:160]}"):
                mark_push2_blocked(f"overseas push2 ulist HTTP {resp.status_code}")
        except (requests.RequestException, ValueError, TypeError) as exc:
            if is_push2_block_error(exc):
                mark_push2_blocked(f"overseas push2 ulist: {exc}")

    # 5b. akshare library fallback for anything still missing (best effort).
    missing = [s for s in specs if s.key not in out]
    if missing:
        _fetch_akshare_lib(missing, out)
    return out


def _fetch_akshare_lib(specs: list[Spec], out: dict[str, dict[str, Any]]) -> None:
    try:
        import akshare as ak
    except Exception:
        return

    have = set(out)

    def setq(key: str, value: Any, prev: Any = None, pct: Any = None, sdate: str | None = None) -> None:
        if key in have:
            return
        q = _mk_quote(_f(value), _f(prev), chg_pct=_f(pct), session_date=sdate)
        if q:
            out[key] = q
            have.add(key)

    # Global spot (US indices, Nikkei, KOSPI, DXY) — eastmoney push2 backed.
    if any(s.kind in ("index", "dxy") for s in specs) and not is_push2_blocked():
        try:
            df = ak.index_global_spot_em()
            by_name = {str(r.get("名称", "")).strip(): r for _, r in df.iterrows()}
            for name_key, key in (
                ("标普500", "GSPC"), ("纳斯达克", "IXIC"), ("道琼斯", "DJI"),
                ("日经225", "N225"), ("韩国KOSPI", "KS11"), ("美元指数", "DXY"),
            ):
                r = by_name.get(name_key)
                if r is not None:
                    setq(key, r.get("最新价"), r.get("昨收价"), r.get("涨跌幅"))
        except Exception as exc:  # noqa: BLE001
            if is_push2_block_error(exc):
                mark_push2_blocked(f"index_global_spot_em: {exc}")

    # US daily via sina (close-to-close) for US indices still missing.
    us_keys = {"GSPC": ".INX", "IXIC": ".IXIC", "DJI": ".DJI"}
    fn_us = getattr(ak, "index_us_daily_sina", None)
    if fn_us:
        for key, sym in us_keys.items():
            if key in have:
                continue
            try:
                df = fn_us(symbol=sym)
                if df is not None and len(df) >= 2:
                    cur = float(df.iloc[-1]["close"])
                    prev = float(df.iloc[-2]["close"])
                    setq(key, cur, prev, None, str(df.iloc[-1]["date"])[:10])
            except Exception:
                continue


# ---------------------------------------------------------------------------
# Source 5b2: Naver Finance realtime domestic index (KR fallback)
# ---------------------------------------------------------------------------

NAVER_INDEX_URL = "https://polling.finance.naver.com/api/realtime/domestic/index/{code}"
NAVER_WORLD_URL = "https://polling.finance.naver.com/api/realtime/worldstock/index/{code}"


def _parse_naver_index(payload: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(payload)
        row = (obj.get("datas") or [])[0]
    except (TypeError, ValueError, IndexError, AttributeError):
        return None
    value = _f(row.get("closePrice"))
    if value is None:
        return None
    chg = _f(row.get("compareToPreviousClosePrice"))
    prev = (value - chg) if chg is not None else None
    sdate = _session_from(str(row.get("localTradedAt") or ""))
    return _mk_quote(value, prev, chg_pct=_f(row.get("fluctuationsRatio")), session_date=sdate)


def _fetch_naver(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for spec in specs:
        if _past_deadline():
            break
        code = spec.sym("naver")
        if not code:
            continue
        url = (NAVER_WORLD_URL if code.startswith(".") else NAVER_INDEX_URL).format(code=code)
        try:
            resp = _get(url)
        except requests.RequestException as exc:
            log.warning("naver %s connection failed: %s", code, exc)
            continue
        if resp.status_code in (401, 403, 429):
            raise BlockedSource(f"naver HTTP {resp.status_code}")
        if resp.status_code != 200:
            log.warning("naver %s HTTP %s", code, resp.status_code)
            continue
        q = _parse_naver_index(resp.text)
        if q is None:
            log.warning("naver %s: no parsable quote", code)
            continue
        out[spec.key] = q
    return out


# ---------------------------------------------------------------------------
# Source 5c: eastmoney push2his daily klines (reliable for global indices)
# ---------------------------------------------------------------------------


def _parse_eastmoney_kline(payload: str) -> dict[str, Any] | None:
    """Parse a push2his kline payload into a quote.

    Klines are ``date,open,close`` rows (fields2=f51,f52,f53).  The last row is
    today's session; the previous row's close is the change baseline.
    """
    try:
        obj = json.loads(payload)
    except (TypeError, ValueError):
        return None
    data = obj.get("data") or {}
    klines = data.get("klines") or []
    rows: list[list[str]] = []
    for line in klines:
        parts = str(line).split(",")
        if len(parts) >= 3:
            rows.append(parts)
    if not rows:
        return None
    last = rows[-1]
    value = _f(last[2])
    prev = _f(rows[-2][2]) if len(rows) >= 2 else _f(last[1])
    return _mk_quote(value, prev, session_date=last[0])


def _eastmoney_kline_text(params: dict[str, str]) -> str | None:
    """Fetch a push2his kline payload, using system curl when OpenSSL is blocked.

    On some Windows networks push2his closes Python's OpenSSL connection
    immediately, while the OS curl (schannel) gets a normal response.  Try
    requests first, then curl, and return None only when both fail.
    """
    if is_push2_blocked():
        return None
    url = f"{EASTMONEY_KLINE_URL}?{urlencode(params)}"
    try:
        resp = _get(EASTMONEY_KLINE_URL, params=params)
        if resp.status_code == 200:
            return resp.text
        log.warning("eastmoney kline HTTP %s: %s", resp.status_code, url)
        if is_push2_block_error(f"HTTP {resp.status_code} {(resp.text or '')[:160]}"):
            mark_push2_blocked(f"overseas eastmoney kline HTTP {resp.status_code}")
            return None
    except requests.RequestException as exc:
        log.warning("eastmoney kline requests failed: %s", exc)
        if is_push2_block_error(exc):
            mark_push2_blocked(f"overseas eastmoney kline: {exc}")
            return None
    if is_push2_blocked():
        return None
    curl = shutil.which("curl")
    if not curl:
        return None
    try:
        cp = subprocess.run(
            [curl, "-sS", "--http1.1", "--max-time", str(HTTP_TIMEOUT), url],
            capture_output=True, text=True, timeout=HTTP_TIMEOUT + 3,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            return cp.stdout
        log.warning("eastmoney kline curl rc=%s stderr=%s", cp.returncode, (cp.stderr or "")[:200])
        curl_err = f"{(cp.stderr or '').strip()} curl rc={cp.returncode}"
        if is_push2_block_error(curl_err):
            mark_push2_blocked(f"overseas eastmoney kline curl: {curl_err[:160]}")
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("eastmoney kline curl failed: %s", exc)
        if is_push2_block_error(exc):
            mark_push2_blocked(f"overseas eastmoney kline curl: {exc}")
    return None


def _fetch_eastmoney_kline(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    if is_push2_blocked():
        raise BlockedSource(f"push2_blocked: {push2_blocked_reason()}")
    out: dict[str, dict[str, Any]] = {}
    for spec in specs:
        if is_push2_blocked() or _past_deadline():
            break
        secid = spec.sym("push2his")
        if not secid:
            continue
        params = {
            "secid": secid,
            "fields1": "f1,f2,f3",
            "fields2": "f51,f52,f53",
            "klt": "101",
            "fqt": "0",
            "lmt": "3",
            "end": "20500101",
        }
        text = None
        for attempt in range(2):
            if is_push2_blocked():
                break
            text = _eastmoney_kline_text(params)
            if text or is_push2_blocked():
                break
            time.sleep(0.3 * (attempt + 1))
        if not text:
            log.warning("eastmoney kline %s unreachable after retries", secid)
            continue  # one broken secid must not sink the whole source
        q = _parse_eastmoney_kline(text)
        if q is None:
            log.warning("eastmoney kline %s: no parsable klines (empty/invalid)", secid)
            continue
        out[spec.key] = q
    return out


# ---------------------------------------------------------------------------
# Source 6: yfinance (last resort)
# ---------------------------------------------------------------------------


def _fetch_yfinance(specs: list[Spec]) -> dict[str, dict[str, Any]]:
    try:
        import yfinance as yf
    except Exception:
        return {}
    symbols = [s.sym("yahoo") for s in specs if s.sym("yahoo")]
    if not symbols:
        return {}
    try:
        df = yf.download(symbols, period="5d", interval="1d", auto_adjust=False,
                         progress=False, threads=False, timeout=8)
    except Exception as exc:
        raise BlockedSource(f"yfinance: {exc}") from exc
    out: dict[str, dict[str, Any]] = {}
    if df is None or getattr(df, "empty", True) or "Close" not in df:
        return out
    close = df["Close"]
    for spec in specs:
        sym = spec.sym("yahoo")
        if not sym:
            continue
        try:
            series = close[sym].dropna() if hasattr(close, "columns") and sym in close.columns else None
            if series is None or len(series) < 2:
                continue
            q = _mk_quote(float(series.iloc[-1]), float(series.iloc[-2]), session_date=str(series.index[-1])[:10])
            if q:
                out[spec.key] = q
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

# Ordered chain. Each step is resolved by name at call time (globals()[f"_fetch_{name}"])
# so a test can monkeypatch ``overseas_multi._fetch_yahoo`` etc. and the runner picks it up.
# Stooq returns value-only quotes (prev_close=None); run it AFTER change-bearing
# sources so it cannot starve prev_close/chg/chg_pct, and leave yfinance after it
# to enrich any provisional value-only fills that lack change info.
SOURCE_ORDER: list[str] = ["yahoo", "sina", "tencent", "treasury", "fred", "naver", "eastmoney_kline", "akshare", "stooq", "yfinance"]

# Hard wall-clock budget (seconds) per provider. A provider exceeding it is abandoned so the
# whole overseas step stays bounded even when several upstreams hang or rate-limit.
PROVIDER_BUDGET: dict[str, int] = {"sina": 10, "tencent": 10, "akshare": 12, "naver": 8, "eastmoney_kline": 10, "yahoo": 6, "stooq": 5, "yfinance": 6, "treasury": 8, "fred": 8}


def _select_specs(symbols_cfg: dict[str, Any] | None) -> list[Spec]:
    """Return the spec list to fetch.

    ``symbols_cfg`` mirrors config.yaml's overseas.symbols mapping
    ``{"US": [...], "JP": [...], "KR": [...]}``. When provided we keep only the
    default specs whose Yahoo symbol is in the configured set (plus always keep
    fx / commodities defaults); when absent we use the full default set.
    """
    if not symbols_cfg:
        return list(ALL_SPECS)
    wanted: set[str] = set()
    for grp in symbols_cfg.values():
        for sym in grp or []:
            wanted.add(str(sym))
    if not wanted:
        return list(ALL_SPECS)
    chosen = [s for s in ALL_SPECS if s.sym("yahoo") in wanted or s.kind in ("fx", "commodity", "leader")]
    return chosen or list(ALL_SPECS)


def _has_change(q: dict[str, Any]) -> bool:
    return q.get("chg_pct") is not None or q.get("prev_close") is not None


def _run_overseas_source(
    fn: Callable[[list[Spec]], dict[str, dict[str, Any]]],
    specs: list[Spec],
    holder: dict[str, Any],
    lock: threading.Lock,
) -> dict[str, dict[str, Any]]:
    """Run one overseas source in a worker context, sharing push2 breaker state."""
    with lock:
        h_blocked = bool(holder.get("blocked"))
        h_reason = str(holder.get("reason") or "")
    if h_blocked and not is_push2_blocked():
        mark_push2_blocked(h_reason or "push2 blocked")
    try:
        return fn(specs)
    finally:
        if is_push2_blocked():
            with lock:
                if not holder.get("blocked"):
                    holder["blocked"] = True
                    holder["reason"] = push2_blocked_reason()


def _sync_push2_holder_to_parent(holder: dict[str, Any], lock: threading.Lock) -> None:
    with lock:
        h_blocked = bool(holder.get("blocked"))
        h_reason = str(holder.get("reason") or "")
    if h_blocked and not is_push2_blocked():
        mark_push2_blocked(h_reason or "push2 blocked")


def fetch_overseas_multi(
    symbols_cfg: dict[str, Any] | None = None,
    *,
    asof: str | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any], dict[str, dict[str, Any]]]:
    if asof is not None:
        asof = str(asof)
    elif now is not None:
        now_sh = now.astimezone(TZ_SHANGHAI) if now.tzinfo else now.replace(tzinfo=TZ_SHANGHAI)
        asof = now_sh.isoformat(timespec="seconds")
    else:
        asof = _now_iso()
    specs = _select_specs(symbols_cfg)
    LAST_OVERSEAS_EXTRAS.clear()
    filled: dict[str, dict[str, Any]] = {}
    # Keys whose value came from a changeless source (e.g. Stooq) and can still be
    # enriched/replaced by a later source carrying prev_close/chg_pct.
    provisional: set[str] = set()

    provenance: dict[str, dict[str, Any]] = {
        name: {"status": "unavailable", "count": 0, "reason": None, "latency_ms": 0,
               "_primary": 0, "_fallback": 0}
        for name in SOURCE_ORDER
    }

    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutTimeout

    # Shared mutable holder bridges the push2 breaker across worker copy_context()
    # copies (which otherwise discard worker mark_push2_blocked() on exit).
    push2_lock = threading.Lock()
    push2_holder: dict[str, Any] = {
        "blocked": is_push2_blocked(),
        "reason": push2_blocked_reason(),
    }

    for idx, name in enumerate(SOURCE_ORDER):
        fn: Callable[[list[Spec]], dict[str, dict[str, Any]]] = globals()[f"_fetch_{name}"]
        remaining = [
            s for s in specs
            if s.key not in filled or (s.key in provisional and name != "stooq")
        ]
        if not remaining:
            break
        entry = provenance[name]
        t0 = time.monotonic()
        budget = PROVIDER_BUDGET.get(name, 8)
        _ex = ThreadPoolExecutor(max_workers=1)
        fut = None
        try:
            # Propagate a cooperative deadline into the worker context so a
            # timed-out source stops issuing further symbol requests promptly.
            _dl_token = _SOURCE_DEADLINE.set(time.monotonic() + budget)
            try:
                ctx = contextvars.copy_context()
            finally:
                _SOURCE_DEADLINE.reset(_dl_token)
            fut = _ex.submit(ctx.run, _run_overseas_source, fn, remaining, push2_holder, push2_lock)
            got = fut.result(timeout=budget) or {}
        except _FutTimeout:
            if fut is not None:
                fut.cancel()
            entry["latency_ms"] = int((time.monotonic() - t0) * 1000)
            entry["reason"] = f"timeout>{budget}s"
            # cancel_futures=True cancels unstarted work. wait=False avoids blocking
            # the run on an in-flight socket read; all worker HTTP requests carry
            # explicit bounded timeouts (HTTP_TIMEOUT / smaller per-source values)
            # so lingering threads terminate promptly on their own.
            _ex.shutdown(wait=False, cancel_futures=True)
            continue
        except BlockedSource as exc:
            _ex.shutdown(wait=True, cancel_futures=True)
            entry["latency_ms"] = int((time.monotonic() - t0) * 1000)
            entry["reason"] = str(exc)[:240]
            continue
        except Exception as exc:  # noqa: BLE001 - any source failure must not abort the others
            _ex.shutdown(wait=True, cancel_futures=True)
            entry["latency_ms"] = int((time.monotonic() - t0) * 1000)
            entry["reason"] = f"{type(exc).__name__}: {exc}"[:240]
            continue
        finally:
            _sync_push2_holder_to_parent(push2_holder, push2_lock)
        _ex.shutdown(wait=True, cancel_futures=True)
        entry["latency_ms"] = int((time.monotonic() - t0) * 1000)
        won = 0
        for key, quote in got.items():
            if key not in SPEC_BY_KEY or not quote or quote.get("value") is None:
                continue
            if key not in filled:
                filled[key] = {**quote, "asof": asof}
                if not _has_change(quote):
                    provisional.add(key)
                won += 1
            elif key in provisional and _has_change(quote):
                # Replace/enrich provisional value-only fill with change-bearing data,
                # retaining any non-null fields (e.g. session_date) the new source lacks.
                merged = {**filled[key], **{k: v for k, v in quote.items() if v is not None}}
                filled[key] = {**merged, "asof": asof}
                provisional.discard(key)
                won += 1
            else:
                continue
            if idx == 0:
                entry["_primary"] += 1
            else:
                entry["_fallback"] += 1
        if won:
            entry["count"] = won
        else:
            entry["reason"] = entry.get("reason") or "no valid quotes"
            log.info("overseas source %s returned no valid quotes", name)

    _sync_push2_holder_to_parent(push2_holder, push2_lock)

    # Finalise provenance status semantics.
    for entry in provenance.values():
        if entry["_primary"] > 0:
            entry["status"] = "ok"
        elif entry["_fallback"] > 0:
            entry["status"] = "fallback"
        else:
            entry["status"] = "unavailable"
        entry.pop("_primary", None)
        entry.pop("_fallback", None)

    _apply_freshness(filled, asof)
    us_obj = _build_us_obj(filled, asof)
    jpkr_obj = _build_jpkr_obj(filled, asof)
    extras = _build_extras(filled)
    LAST_OVERSEAS_EXTRAS.clear()
    LAST_OVERSEAS_EXTRAS.update(extras)

    if us_obj is None and jpkr_obj is None and not (extras["leaders"] or extras["commodities"] or extras["fx"]):
        raise RuntimeError("all overseas sources failed (no quotes from any provider)")

    return us_obj, jpkr_obj, extras, provenance


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (nth - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    nxt = date(year, month + 1, 1) if month < 12 else date(year + 1, 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian computus for Easter Sunday (used for Good Friday)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:  # Saturday -> observed Friday (may fall in prior year for Jan 1)
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> observed Monday
        return d + timedelta(days=1)
    return d


_US_HOLIDAY_CACHE: dict[int, frozenset[date]] = {}


def _us_market_holidays(year: int) -> frozenset[date]:
    """NYSE/Nasdaq full-day closures (incl. observed dates and Good Friday)."""
    cached = _US_HOLIDAY_CACHE.get(year)
    if cached is not None:
        return cached
    holidays = {
        _observed_fixed_holiday(year, 1, 1),          # New Year's Day
        _nth_weekday_of_month(year, 1, 0, 3),         # MLK Day
        _nth_weekday_of_month(year, 2, 0, 3),         # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),     # Good Friday
        _last_weekday_of_month(year, 5, 0),           # Memorial Day
        _observed_fixed_holiday(year, 6, 19),         # Juneteenth
        _observed_fixed_holiday(year, 7, 4),          # Independence Day
        _nth_weekday_of_month(year, 9, 0, 1),         # Labor Day
        _nth_weekday_of_month(year, 11, 3, 4),        # Thanksgiving (4th Thu)
        _observed_fixed_holiday(year, 12, 25),        # Christmas Day
    }
    # New Year's Day of year+1 falling on Saturday is observed on Dec 31 of `year`.
    ny_next = date(year + 1, 1, 1)
    if ny_next.weekday() == 5:
        holidays.add(date(year, 12, 31))
    res = frozenset(holidays)
    _US_HOLIDAY_CACHE[year] = res
    return res


def _is_us_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    if d in _us_market_holidays(d.year):
        return False
    if d.month == 12 and d in _us_market_holidays(d.year + 1):
        return False
    return True


def _us_trading_days_between(start_d: date, end_d: date) -> int:
    """Count US market trading sessions strictly between ``start_d`` and ``end_d``."""
    if end_d <= start_d:
        return 0
    cur = start_d + timedelta(days=1)
    n = 0
    while cur < end_d:
        if _is_us_trading_day(cur):
            n += 1
        cur += timedelta(days=1)
    return n


def _apply_freshness(
    filled: dict[str, dict[str, Any]],
    asof: str | date | datetime,
    max_age_days: int = 3,
    *,
    now: datetime | date | None = None,
) -> None:
    """Mark a quote stale (blank its change) only after too many missed US trading sessions.

    Counts intervening US market trading days (Mon-Fri excluding NYSE/Nasdaq full-day
    holidays such as Christmas, New Year's Day, Thanksgiving, Good Friday, MLK,
    Presidents' Day, Memorial Day, Juneteenth, Independence Day, Labor Day) rather
    than raw calendar days or plain weekdays. Reference date itself is excluded
    because US session may still be pre-open when the report builds (18:00 CST).

    When ``max_age_days`` intervening US trading sessions have already elapsed
    (``>= max_age_days``) the quote has missed multiple full trading sessions and
    is marked ``stale=True`` with ``chg``/``chg_pct`` cleared (never faked to 0).
    Holiday/weekend spans of 4-5 calendar days have 0-1 intervening trading sessions
    and keep valid ``chg``/``chg_pct`` (and therefore valid ``us10y_bp``).
    """
    if now is not None:
        asof_d = now.date() if isinstance(now, datetime) else now
    elif isinstance(asof, datetime):
        asof_d = asof.astimezone(TZ_SHANGHAI).date() if asof.tzinfo else asof.date()
    elif isinstance(asof, date):
        asof_d = asof
    else:
        try:
            asof_d = date.fromisoformat(str(asof)[:10])
        except ValueError:
            return
    for q in filled.values():
        if not q:
            continue
        sd = q.get("session_date")
        if not sd:
            continue
        try:
            sd_d = date.fromisoformat(str(sd)[:10])
        except ValueError:
            continue
        if _us_trading_days_between(sd_d, asof_d) >= max_age_days:
            q["stale"] = True
            q["chg"] = None
            q["chg_pct"] = None
        else:
            q.pop("stale", None)


def _build_us_obj(filled: dict[str, dict[str, Any]], asof: str) -> dict[str, Any] | None:
    indices: list[dict[str, Any]] = []
    for spec in US_INDEX:
        q = filled.get(spec.key)
        if not q:
            continue
        indices.append(
            {
                "code": spec.key,
                "name": spec.name,
                "value": q["value"],
                "prev_close": q["prev_close"],
                "chg": q["chg"],
                "chg_pct": q["chg_pct"],
                "session_date": q["session_date"],
                **({"stale": True} if q.get("stale") else {}),
                "asof": asof,
            }
        )

    bond_fx: dict[str, Any] = {"us10y_pct": None, "us10y_bp": None, "dxy": None, "dxy_chg_pct": None, "asof": asof}
    tnx = filled.get("TNX")
    if tnx and tnx.get("value") is not None:
        # ^TNX quotes yield in percent*10 (e.g. 42.5 -> 4.25%); normalise value and
        # change with the SAME scale factor so us10y_bp is never 10x too large.
        raw = tnx["value"]
        raw_ok = isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw > 0
        prev = tnx.get("prev_close")
        prev_ok = (
            isinstance(prev, (int, float)) and not isinstance(prev, bool)
            and math.isfinite(prev) and prev > 0
        )
        scale = 10.0 if (raw_ok and raw > 20) else 1.0
        if raw_ok:
            bond_fx["us10y_pct"] = _r(raw / scale, 2)
        chg = tnx.get("chg")
        chg_ok = isinstance(chg, (int, float)) and not isinstance(chg, bool) and math.isfinite(chg)
        # Require positive finite raw/prev_close on the same >20 unit scale, close
        # in relative ratio (reject 10x mixed scales), and a plausible bp delta.
        if prev_ok and raw_ok and (raw > 20) == (prev > 20) and not tnx.get("stale"):
            ratio = raw / prev
            delta = chg if chg_ok else (raw - prev)
            bp = (delta / scale) * 100.0
            if 0.8 <= ratio <= 1.25 and math.isfinite(bp) and abs(bp) <= 50.0:
                bond_fx["us10y_bp"] = int(round(bp))
        if tnx.get("stale"):
            bond_fx["us10y_stale"] = True
    dxy = filled.get("DXY")
    if dxy:
        bond_fx["dxy"] = dxy.get("value")
        bond_fx["dxy_chg_pct"] = dxy.get("chg_pct")

    if not indices and bond_fx["us10y_pct"] is None and bond_fx["dxy"] is None:
        return None
    return {"indices": indices, "bond_fx": bond_fx}


def _build_jpkr_obj(filled: dict[str, dict[str, Any]], asof: str) -> dict[str, Any] | None:
    n225 = filled.get("N225")
    ks = filled.get("KS11")
    jpy = filled.get("USDJPY")
    krw = filled.get("USDKRW")
    obj = {
        "nikkei225": n225["value"] if n225 else None,
        "nikkei_chg_pct": n225["chg_pct"] if n225 else None,
        "nikkei_session_date": n225["session_date"] if n225 else None,
        "usdjpy": jpy["value"] if jpy else None,
        "usdjpy_chg_pct": jpy["chg_pct"] if jpy else None,
        "kospi": ks["value"] if ks else None,
        "kospi_chg_pct": ks["chg_pct"] if ks else None,
        "kospi_session_date": ks["session_date"] if ks else None,
        "usdkrw": krw["value"] if krw else None,
        "asof": asof,
        **({"nikkei_stale": True} if n225 and n225.get("stale") else {}),
        **({"kospi_stale": True} if ks and ks.get("stale") else {}),
    }
    if all(obj[k] is None for k in ("nikkei225", "kospi", "usdjpy", "usdkrw")):
        return None
    return obj


def _build_extras(filled: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    leaders: list[dict[str, Any]] = []
    for spec in US_LEADERS + JP_LEADERS + KR_LEADERS:
        q = filled.get(spec.key)
        if not q:
            continue
        leaders.append(
            {
                "code": spec.key,
                "name": spec.name,
                "value": q["value"],
                "chg_pct": q["chg_pct"],
                "region": spec.region,
                "stale": bool(q.get("stale", False)),
                "session_date": q.get("session_date"),
            }
        )
    commodities: list[dict[str, Any]] = []
    for spec in COMMODITY:
        q = filled.get(spec.key)
        if not q:
            continue
        commodities.append({"name": spec.name, "value": q["value"], "chg_pct": q["chg_pct"], "unit": spec.unit})
    fx: list[dict[str, Any]] = []
    for spec in FX:
        q = filled.get(spec.key)
        if not q:
            continue
        fx.append({"pair": spec.name, "value": q["value"], "chg_pct": q["chg_pct"]})
    return {"leaders": leaders, "commodities": commodities, "fx": fx}


__all__ = ["fetch_overseas_multi", "Spec", "BlockedSource"]
