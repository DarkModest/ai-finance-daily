"""Live market and news adapters wrapping akshare 1.20.x, efinance, easyquotation, and yfinance."""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from tools.lib.constants import A_SHARE_INDICES, TZ_SHANGHAI, US_SYMBOLS
from tools.lib.fetch_policy import (
    CaptchaError,
    EmptyDataError,
    NonRetryableError,
    RetryableError,
    is_captcha_or_block,
    normalize_title,
    validate_index_row,
)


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


def fetch_indices_akshare(issue_date: str) -> list[dict[str, Any]]:
    import akshare as ak

    fn = getattr(ak, "index_zh_spot_em", None) or getattr(ak, "stock_zh_index_spot_em")
    try:
        df = _check_df(fn(), "akshare.index_zh_spot_em")
    except Exception as exc:
        raise _wrap_exc(exc, "akshare.index_zh_spot_em") from exc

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

    asof = _now_iso()
    rows: list[dict[str, Any]] = []
    lookup = {str(r[code_col]).strip()[-6:]: r for _, r in df.iterrows()}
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
            rows.append(item)
    if len(rows) < 3:
        raise EmptyDataError(f"akshare indices incomplete: got {len(rows)}/5")
    return rows


def fetch_indices_akshare_daily(issue_date: str) -> list[dict[str, Any]]:
    import akshare as ak

    rows: list[dict[str, Any]] = []
    asof = _now_iso()
    for code, name, sina_sym in A_SHARE_INDICES:
        try:
            df = _check_df(ak.stock_zh_index_daily_em(symbol=sina_sym), f"akshare.daily.{sina_sym}")
        except Exception:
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
        raise EmptyDataError(f"akshare daily indices incomplete: got {len(rows)}/5")
    return rows


def fetch_indices_easyquotation(issue_date: str) -> list[dict[str, Any]]:
    import easyquotation

    q = easyquotation.use("sina")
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
            "amount_yi": _round(vol_amt / 1e8, 1) if (vol_amt and vol_amt > 1e8) else None,
            "session_date": str(entry.get("date") or issue_date)[:10],
            "asof": asof,
        }
        if validate_index_row(item):
            rows.append(item)
    if len(rows) < 3:
        raise EmptyDataError(f"easyquotation indices incomplete: got {len(rows)}/5")
    return rows


def fetch_indices_efinance(issue_date: str) -> list[dict[str, Any]]:
    import efinance as ef

    code_map = [code for code, _, _ in A_SHARE_INDICES]
    try:
        df = _check_df(ef.stock.get_realtime_quotes(code_map), "efinance.get_realtime_quotes")
    except Exception as exc:
        raise _wrap_exc(exc, "efinance.get_realtime_quotes") from exc

    code_col = _pick_col(df, ("股票代码", "代码"))
    val_col = _pick_col(df, ("最新价",))
    pct_col = _pick_col(df, ("涨跌幅",))
    prev_col = _pick_col(df, ("昨日收盘", "昨收"))
    amt_col = _pick_col(df, ("成交额",))
    if not (code_col and val_col):
        raise NonRetryableError("efinance columns drifted")

    lookup = {str(r[code_col]).strip()[-6:]: r for _, r in df.iterrows()}
    asof = _now_iso()
    rows: list[dict[str, Any]] = []
    for code, name, _ in A_SHARE_INDICES:
        r = lookup.get(code)
        if r is None:
            continue
        val = _to_float(r.get(val_col))
        prev = _to_float(r.get(prev_col)) if prev_col else None
        pct = _to_float(r.get(pct_col)) if pct_col else None
        amt_raw = _to_float(r.get(amt_col)) if amt_col else None
        if val is None:
            continue
        if pct is None and prev and prev > 0:
            pct = (val / prev - 1.0) * 100.0
        item = {
            "code": code,
            "name": name,
            "value": _round(val, 2),
            "chg": _round(val - prev, 2) if prev is not None else None,
            "chg_pct": _round(pct, 2),
            "prev_close": _round(prev, 2),
            "open": None,
            "high": None,
            "low": None,
            "amount_yi": _round(amt_raw / 1e8, 1) if amt_raw is not None else None,
            "session_date": issue_date,
            "asof": asof,
        }
        if validate_index_row(item):
            rows.append(item)
    if len(rows) < 3:
        raise EmptyDataError(f"efinance indices incomplete: got {len(rows)}/5")
    return rows


def fetch_sectors_akshare() -> list[dict[str, Any]]:
    """Primary THS industry board summary (avoids Eastmoney push2 throttling), fallback EM."""
    import akshare as ak

    df = None
    last_exc: Exception | None = None
    for label, fn in (
        ("akshare.stock_board_industry_summary_ths", lambda: ak.stock_board_industry_summary_ths()),
        ("akshare.stock_board_industry_name_em", lambda: ak.stock_board_industry_name_em()),
    ):
        try:
            df = _check_df(fn(), label)
            break
        except Exception as exc:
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
        if pct is None or not (-20.0 <= pct <= 20.0):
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


def fetch_breadth_akshare() -> dict[str, Any]:
    import akshare as ak

    try:
        df = _check_df(ak.stock_market_activity_legu(), "akshare.stock_market_activity_legu")
    except Exception as exc:
        raise _wrap_exc(exc, "akshare.stock_market_activity_legu") from exc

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


def fetch_fund_flow_akshare() -> dict[str, Any]:
    import akshare as ak

    out: dict[str, Any] = {
        "main_net_yi": None,
        "main_net_pct": None,
        "north_net_yi": None,
        "north_available": False,
        "north_status": "unavailable",
        "north_reason": "2024-08-19 起交易所停止披露北向单日净买入额",
        "south_net_yi": None,
        "hsgt_turnover_yi": None,
    }
    try:
        fn = getattr(ak, "stock_fund_flow_market_em", None) or getattr(ak, "stock_market_fund_flow")
        df = fn()
        if df is not None and not df.empty:
            last = df.iloc[-1]
            net_col = _pick_col(df, ("主力净流入-净额",))
            pct_col = _pick_col(df, ("主力净流入-净占比",))
            net_raw = _to_float(last.get(net_col)) if net_col else None
            pct_raw = _to_float(last.get(pct_col)) if pct_col else None
            if net_raw is not None:
                net_yi = net_raw / 1e8 if abs(net_raw) > 1e5 else net_raw
                if abs(net_yi) <= 1500:
                    out["main_net_yi"] = _round(net_yi, 1)
            if pct_raw is not None and -30 <= pct_raw <= 30:
                out["main_net_pct"] = _round(pct_raw, 2)
            out["main_net_date"] = str(last.get("日期") or "")[:10] or None
    except Exception:
        pass
    try:
        hsgt = ak.stock_hsgt_fund_flow_summary_em()
        if hsgt is not None and not hsgt.empty and "资金方向" in hsgt.columns:
            dir_col = "资金方向"
            net_col = _pick_col(hsgt, ("成交净买额",))
            south_rows = hsgt[hsgt[dir_col].astype(str).str.contains("南向", na=False)]
            if net_col and not south_rows.empty:
                vals = [_to_float(v) for v in south_rows[net_col].tolist()]
                vals = [v for v in vals if v is not None]
                if vals:
                    out["south_net_yi"] = _round(sum(vals), 1)
            north_rows = hsgt[hsgt[dir_col].astype(str).str.contains("北向", na=False)]
            if net_col and not north_rows.empty:
                nvals = [_to_float(v) for v in north_rows[net_col].tolist()]
                nvals = [v for v in nvals if v is not None and v != 0.0]
                if nvals and abs(sum(nvals)) <= 600:
                    out["north_net_yi"] = _round(sum(nvals), 1)
                    out["north_available"] = True
                    out["north_status"] = "ok"
                    out.pop("north_reason", None)
    except Exception:
        pass
    if out["main_net_yi"] is None and out["south_net_yi"] is None:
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
        all_syms = ["^GSPC", "^IXIC", "^DJI", "^SOX", "^VIX", "^TNX", "DX-Y.NYB", "^N225", "JPY=X", "^KS11", "KRW=X"]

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
        if not (-15.0 <= pct <= 15.0) and code != "VIX":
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
            bdf = fn_bond(start_date="20261201")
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

LAST_OVERSEAS_EXTRAS: dict[str, Any] = {}


def fetch_sectors_full() -> list[dict[str, Any]]:
    """Full A-share INDUSTRY board coverage (uncapped). Prefers market_cn_extra;
    falls back to the native akshare summary (already uncapped). Concept boards
    are collected separately via fetch_market_extras() so the sector table stays
    industry-only."""
    boards: list[dict[str, Any]] = []
    try:
        from tools.sources import market_cn_extra  # lazy optional module
    except Exception:
        market_cn_extra = None  # type: ignore[assignment]
    if market_cn_extra is not None:
        try:
            raw, _prov = market_cn_extra.fetch_industry_boards_full()
            boards = [b for b in (raw or []) if str(b.get("board_type", "industry")) != "concept"]
        except Exception:
            boards = []
    if len(boards) < 25:
        boards = fetch_sectors_akshare()
    boards.sort(key=lambda x: (x.get("chg_pct") is not None, x.get("chg_pct") or -999), reverse=True)
    return boards


def fetch_news_multi(max_total: int = 300) -> list[dict[str, Any]]:
    """Aggregated A-share news/flash/快讯 via optional news_cn module."""
    from tools.sources import news_cn  # lazy; ImportError bubbles to caller fallback

    items, _prov = news_cn.collect_news(max_total=max_total)
    return list(items or [])


def fetch_announcements_multi(issue_date: str) -> list[dict[str, Any]]:
    """Company announcements (CNINFO + EM notices) normalized as company news rows."""
    from tools.sources import market_cn_extra  # lazy

    items, _prov = market_cn_extra.fetch_announcements(issue_date)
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


def fetch_market_extras() -> dict[str, Any]:
    """Concept boards + fund-flow / 龙虎榜 / 跌停池 / 两融 / news-sector links (best effort)."""
    try:
        from tools.sources import market_cn_extra  # lazy
    except Exception:
        return {}
    extras: dict[str, Any] = {}
    try:
        concepts, _p = market_cn_extra.fetch_industry_boards_full()
        extras["concept_boards"] = [b for b in (concepts or []) if str(b.get("board_type")) == "concept"]
    except Exception:
        extras["concept_boards"] = []
    try:
        fund, _p = market_cn_extra.fetch_fund_extras()
        extras.update(fund or {})
    except Exception:
        pass
    return extras


def fetch_overseas_multi_chain(symbols_cfg: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Multi-source US/JP/KR quotes (Yahoo chart -> Stooq -> sina -> tencent -> akshare -> yfinance)."""
    global LAST_OVERSEAS_EXTRAS
    from tools.sources import overseas_multi  # lazy; ImportError -> caller fallback

    us_obj, jpkr_obj, extras, _prov = overseas_multi.fetch_overseas_multi(symbols_cfg)
    LAST_OVERSEAS_EXTRAS = extras or {}
    if us_obj is None and jpkr_obj is None:
        raise EmptyDataError("multi-source overseas returned no quotes")
    return us_obj, jpkr_obj

