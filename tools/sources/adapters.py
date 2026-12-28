"""Live market and news adapters wrapping akshare 1.20.x, efinance, easyquotation, and yfinance."""
from __future__ import annotations

import contextlib
import contextvars
import copy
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
from tools.lib.fetch_policy import (
    CaptchaError,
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


class _ScopedDict(MutableMapping):
    """Dict-like proxy delegating to a ContextVar dict with a module fallback dict.

    Outside fetch_run_scope() all callers share the fallback dict; inside each
    fetch_run_scope() context every actor gets its own isolated dict and reset token.
    """

    def __init__(self, var_name: str) -> None:
        self._var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(var_name, default=None)
        self._fallback: dict[str, Any] = {}

    def _target(self) -> dict[str, Any]:
        cur = self._var.get()
        return self._fallback if cur is None else cur

    def _push(self):
        return self._var.set({})

    def _pop(self, token) -> None:
        self._var.reset(token)

    def __getitem__(self, key: Any) -> Any:
        return self._target()[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._target()[key] = value

    def __delitem__(self, key: Any) -> None:
        del self._target()[key]

    def __iter__(self):
        return iter(self._target())

    def __len__(self) -> int:
        return len(self._target())

    def __repr__(self) -> str:
        return repr(self._target())


@contextlib.contextmanager
def fetch_run_scope():
    """Activate per-run adapter caches and push2 breaker scope (isolated per context)."""
    token = _INDUSTRY_BOARDS_CACHE.set({})
    t_prov = LAST_SUB_PROVENANCE._push()
    t_extras = LAST_OVERSEAS_EXTRAS._push()
    t_meta = SECTORS_RUN_META._push()
    try:
        with push2_breaker_scope():
            yield
    finally:
        SECTORS_RUN_META._pop(t_meta)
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


def fetch_indices_akshare(issue_date: str) -> list[dict[str, Any]]:
    import akshare as ak

    if is_push2_blocked():
        raise NonRetryableError(f"push2_blocked: skipped index_zh_spot_em ({push2_blocked_reason()})")
    fn = getattr(ak, "index_zh_spot_em", None) or getattr(ak, "stock_zh_index_spot_em")
    # Default symbol="上证系列指数" only returns SH indices and drops 399006/899050.
    # "沪深重要指数" covers core SH+SZ/BJ indices; query per-market lists for any gaps.
    try:
        main_df = _check_df(fn(symbol="沪深重要指数"), "akshare.index_zh_spot_em(沪深重要指数)")
    except Exception as exc:
        if is_push2_block_error(exc):
            mark_push2_blocked(f"index_zh_spot_em: {exc}")
        raise _wrap_exc(exc, "akshare.index_zh_spot_em") from exc

    asof = _now_iso()
    by_code: dict[str, dict[str, Any]] = _extract_spot_index_items(main_df, issue_date, asof)
    supplementary = (
        ("上证系列指数", ("000001", "000680", "000688")),
        ("深证系列指数", ("399006",)),
    )
    for supp_sym, wanted_codes in supplementary:
        if len(by_code) >= len(A_SHARE_INDEX_CODES) or is_push2_blocked():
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
                mark_push2_blocked(f"index_zh_spot_em({supp_sym}): {exc}")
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

    if is_push2_blocked():
        raise NonRetryableError(f"push2_blocked: skipped index_zh_daily_em ({push2_blocked_reason()})")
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
                mark_push2_blocked(f"index_zh_daily_em.{sina_sym}: {exc}")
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
    if not is_push2_blocked():
        candidates.append(("akshare.stock_board_industry_name_em", lambda: ak.stock_board_industry_name_em()))
    for label, fn in candidates:
        try:
            df = _check_df(fn(), label)
            break
        except Exception as exc:
            if label == "akshare.stock_board_industry_name_em" and is_push2_block_error(exc):
                mark_push2_blocked(f"sectors_em: {exc}")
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


def fetch_sentiment_akshare(issue_date: str, limit_up: int | None) -> dict[str, Any]:
    import akshare as ak

    compact = issue_date.replace("-", "")
    max_streak = None
    limit_broken = None
    limit_up_count = limit_up
    try:
        zt = ak.stock_zt_pool_em(date=compact)
        if zt is not None and not zt.empty:
            if "连板数" in zt.columns:
                vals = [_to_int(v) for v in zt["连板数"].tolist()]
                vals = [v for v in vals if v is not None]
                max_streak = max(vals) if vals else None
            limit_up_count = len(zt)
    except Exception:
        pass
    try:
        zb = ak.stock_zt_pool_zbgc_em(date=compact)
        if zb is not None:
            limit_broken = len(zb)
    except Exception:
        pass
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
    if is_push2_blocked():
        raise Push2RateLimited(f"push2_blocked: skipped ({push2_blocked_reason()})")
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
            mark_push2_blocked(f"push2 daykline: {exc}")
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

    if is_push2_blocked():
        raise Push2RateLimited(f"push2_blocked: skipped stock_fund_flow_market_em ({push2_blocked_reason()})")
    fn = getattr(ak, "stock_fund_flow_market_em", None) or getattr(ak, "stock_market_fund_flow", None)
    if fn is None:
        return None
    try:
        df = fn()
    except Exception as exc:
        if is_push2_block_error(exc):
            mark_push2_blocked(f"stock_fund_flow_market_em: {exc}")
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
    except Exception:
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


def fetch_fund_flow_akshare() -> dict[str, Any]:
    """全市场主力净流入 + 北向资金，带多级降级链。

    主力净流入降级链：eastmoney push2 fflow（直连）-> akshare.stock_fund_flow_market_em
    -> efinance 实时行情主力净流入求和；任一成功即返回并记录 main_source 与 main_degrade_chain。
    北向：净买入自 2024-08 停披露 -> north_net_yi 保持 None/unavailable 并写明原因；
    成交额替代口径另存 north_turnover_yi（标注口径），不混入净买入。全部来源失败才抛 EmptyDataError。
    """
    out: dict[str, Any] = {
        "main_net_yi": None,
        "main_net_pct": None,
        "main_net_date": None,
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

    chain: list[dict[str, Any]] = []
    main_chain = (
        ("eastmoney.push2.fflow", _main_flow_push2),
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
            chain.append({"source": name, "status": "ok"})
            break
        chain.append({"source": name, "status": "empty"})
    out["main_degrade_chain"] = chain

    try:
        hs = _hsgt_summary()
        out["south_net_yi"] = hs.get("south_net_yi")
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

