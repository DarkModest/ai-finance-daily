"""Pure-stdlib adapters for the VPS quote service.

This module intentionally imports only the Python standard library so it can be
dropped next to ``/home/findaily/quote/app.py`` and run on ``/usr/bin/python3``
without third-party packages.

Public capabilities:
  * ``get_breadth(force_refresh=False, now=None, market_open=None)``
    Market breadth contract backed by CLS emotion (primary), CLS limit pools
    (merged fallback), legulegu HTML (cold fallback).
  * ``get_turnover(now=None, today_amount_yuan=None, ...)``
    Today's SH+SZ cumulative turnover plus yesterday same-time / full-day
    comparison, persisted in local per-day JSON files.
  * ``fetch_watch_fund_flow(code)``
    On-demand watch-list fund flow (Tencent primary, Sina fallback). Not called
    by the 60s quote poll loop by default.

Closed-market rule: when ``market_status(now)`` is closed (pre-open, lunch,
post-close, weekend, holiday), this module makes ZERO upstream requests. It
serves the last-good in-memory snapshot (or local cache files) unchanged.
"""
from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

CLS_REFERER = "https://www.cls.cn/"
SINA_REFERER = "https://finance.sina.com.cn/"
TENCENT_REFERER = "https://gu.qq.com/"

LEGULEGU_URL = "https://legulegu.com/stockdata/market-activity"
CLS_EMOTION_URL = "https://x-quote.cls.cn/v2/quote/a/stock/emotion"
CLS_POOL_URL = "https://x-quote.cls.cn/quote/index/up_down_analysis"
SINA_HQ_URL = "https://hq.sinajs.cn/list=sh000001,sz399001"
TENCENT_DAY_QUERY_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get"
TENCENT_FUND_FLOW_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab"
TENCENT_RANK_HOST = "proxy.finance.qq.com"
TENCENT_RANK_PATH = "/cgi/cgi-bin/rank/hs/getBoardRankList"
TENCENT_RANK_REFERER = "https://stockapp.finance.qq.com/"
TENCENT_RANK_PAGE_SIZE = 200
TENCENT_RANK_MAX_PAGES = 80
TENCENT_RANK_MAX_PASSES = 2
TENCENT_RANK_ROUND_DEADLINE_S = 25.0
MAIN_FLOW_CALIBER = "tencent"
MAIN_FLOW_SRC = "tencent.market_snapshot"
MAIN_FLOW_MAX_ABS_YI = 2000.0
MAIN_FLOW_KEYS = (
    "main_net_yi",
    "sh_net_yi",
    "sz_net_yi",
    "stock_count",
    "caliber",
    "src",
    "ts",
    "stale",
    "last_error",
)
_SYMBOL_RE = re.compile(r"^(sh|sz|bj)[0-9]{6}$")
_SECRET_KV_RE = re.compile(
    r"(?i)(token|secret|apikey|api_key|authorization|cookie|password)=[^&\s]+"
)
_URL_QUERY_RE = re.compile(r"\?[^\s]+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
SINA_FUND_FLOW_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "MoneyFlow.ssl_qsfx_zjlrqs"
)

BREADTH_KEYS = (
    "ts",
    "src",
    "stale",
    "up",
    "flat",
    "down",
    "limit_up",
    "limit_down",
    "limit_up_ex_st",
    "paused",
    "total",
)

_HTTP_RETRY_STATUS = {429, 500, 502, 503, 504}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}

# ---------- injectable clock / env helpers ----------
_now_fn = None


def set_now_fn(fn):
    """Override the adapter clock (mainly for tests). Pass None to reset."""
    global _now_fn
    _now_fn = fn


def _now():
    if _now_fn is not None:
        return _to_shanghai(_now_fn())
    return datetime.now(TZ)


def _to_shanghai(dt):
    if dt is None:
        return _now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(raw)
        return val if math.isfinite(val) else default
    except ValueError:
        return default


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _timeout():
    return _env_float("QUOTE_UPSTREAM_TIMEOUT", _env_float("UPSTREAM_TIMEOUT", 8.0))


def _http_retries():
    return max(0, _env_int("QUOTE_HTTP_RETRIES", 2))


def _breadth_interval():
    return max(0.0, _env_float("QUOTE_BREADTH_INTERVAL", 60.0))


def get_cache_dir():
    return os.environ.get("QUOTE_CACHE_DIR") or os.path.join(BASE_DIR, "cache", "turnover")


# ---------- HTTP helper (stdlib urllib, bounded retry/backoff) ----------
def _http_get_bytes(url, headers=None, timeout=None, retries=None):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    timeout_v = float(timeout) if timeout is not None else _timeout()
    retries_v = max(0, int(retries)) if retries is not None else _http_retries()
    last_exc = None
    for attempt in range(retries_v + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout_v) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in _HTTP_RETRY_STATUS and attempt < retries_v:
                time.sleep(min(0.5 * (2 ** attempt), 2.0))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < retries_v:
                time.sleep(min(0.5 * (2 ** attempt), 2.0))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("http request failed")


def _http_get_json(url, headers=None, timeout=None, retries=None):
    raw = _http_get_bytes(url, headers=headers, timeout=timeout, retries=retries)
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError(f"{url} 返回的不是 JSON") from exc


# ---------- holidays / market status ----------
_HOLIDAY_CACHE = {"path": None, "mtime": None, "days": set()}


def load_holidays(path):
    """Load a holiday set from flat list / {"holidays": [...]} / {"years": {...}}."""
    days = set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return days
    try:
        if isinstance(data, dict) and "holidays" in data:
            for d in data["holidays"]:
                days.add(str(d).strip())
        elif isinstance(data, dict) and "years" in data:
            for _year, info in data["years"].items():
                for d in info.get("off_weekdays", []):
                    days.add(str(d).strip())
        elif isinstance(data, list):
            for d in data:
                days.add(str(d).strip())
    except Exception:
        pass
    days.discard("")
    return days


def _holiday_path():
    return (
        os.environ.get("QUOTE_HOLIDAY_FILE")
        or os.environ.get("HOLIDAY_FILE")
        or os.path.join(BASE_DIR, "holidays.json")
    )


def _get_holidays():
    path = _holiday_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    cache = _HOLIDAY_CACHE
    if cache["path"] != path or cache["mtime"] != mtime:
        cache["path"] = path
        cache["mtime"] = mtime
        cache["days"] = load_holidays(path)
    return cache["days"]


def market_status(dt, holidays=None):
    """Pure A-share market status in Asia/Shanghai.

    Returns ``(open: bool, session: str)`` with session in
    pre/morning/noon/after/closed/weekend/holiday. Boundaries are inclusive at
    minute granularity: [09:30, 11:30] and [13:00, 15:00].
    """
    d = _to_shanghai(dt)
    if d.weekday() >= 5:
        return False, "weekend"
    days = _get_holidays() if holidays is None else holidays
    if d.date().isoformat() in days:
        return False, "holiday"
    hm = d.hour * 60 + d.minute
    if hm < 9 * 60 + 30:
        return False, "pre"
    if hm <= 11 * 60 + 30:
        return True, "morning"
    if hm < 13 * 60:
        return False, "noon"
    if hm <= 15 * 60:
        return True, "after"
    return False, "closed"


def _date_str(value):
    if isinstance(value, datetime):
        return _to_shanghai(value).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    raise ValueError(f"无法识别日期 {value!r}")


def prev_trading_day(day, holidays=None):
    if isinstance(day, datetime):
        d = _to_shanghai(day).date()
    elif isinstance(day, date):
        d = day
    else:
        d = datetime.strptime(_date_str(day), "%Y-%m-%d").date()
    days = _get_holidays() if holidays is None else holidays
    for _ in range(60):
        d = d - timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in days:
            return d
    raise RuntimeError("无法确定上一交易日")


# ---------- number parsing ----------
def _parse_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        raise ValueError(f"invalid integer {value!r}")
    text = str(value).strip().replace(",", "")
    if text == "":
        return None
    try:
        return int(text)
    except ValueError:
        try:
            f = float(text)
        except ValueError as exc:
            raise ValueError(f"invalid integer {value!r}") from exc
        if math.isfinite(f) and f.is_integer():
            return int(f)
        raise ValueError(f"invalid integer {value!r}")


def _req_int(value, name):
    parsed = _parse_int(value)
    if parsed is None:
        raise ValueError(f"missing required integer field {name}")
    return parsed


def _opt_int(value, name):
    try:
        return _parse_int(value)
    except ValueError:
        raise ValueError(f"invalid integer field {name}: {value!r}")


def _opt_float(value, name="value"):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        return float(value)
    text = str(value).replace(",", "").strip()
    if text in ("", "-", "--", "None", "null"):
        return None
    try:
        f = float(text)
    except ValueError as exc:
        raise ValueError(f"invalid float field {name}: {value!r}") from exc
    return f if math.isfinite(f) else None


def _positive_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


# ======================================================================
# Breadth
# ======================================================================
_breadth_lock = threading.Lock()
_breadth_state = {
    "snapshot": None,
    "last_attempt_mono": 0.0,
}


def empty_breadth(now=None, stale=True, src="none"):
    d = _to_shanghai(now)
    return {
        "ts": d.isoformat(timespec="seconds"),
        "src": src,
        "stale": bool(stale),
        "up": None,
        "flat": None,
        "down": None,
        "limit_up": None,
        "limit_down": None,
        "limit_up_ex_st": None,
        "paused": None,
        "total": None,
    }


def _make_breadth(ts, src, stale, fields):
    return {
        "ts": ts,
        "src": src,
        "stale": bool(stale),
        "up": fields.get("up"),
        "flat": fields.get("flat"),
        "down": fields.get("down"),
        "limit_up": fields.get("limit_up"),
        "limit_down": fields.get("limit_down"),
        "limit_up_ex_st": fields.get("limit_up_ex_st"),
        "paused": fields.get("paused"),
        "total": fields.get("total"),
    }


def _cls_sign(params):
    qs = urllib.parse.urlencode(sorted((str(k), str(v)) for k, v in params.items()))
    sha = hashlib.sha1(qs.encode("utf-8")).hexdigest()
    return hashlib.md5(sha.encode("utf-8")).hexdigest()


def parse_cls_emotion_payload(payload):
    """Parse CLS emotion payload into breadth fields; raise on invalid shape."""
    if not isinstance(payload, dict):
        raise ValueError("cls emotion payload is not an object")
    code = payload.get("code")
    if code != 200 and str(code) != "200":
        raise ValueError(f"cls emotion code={code!r}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("cls emotion data missing")
    udd = data.get("up_down_dis")
    if not isinstance(udd, dict):
        raise ValueError("cls emotion up_down_dis missing")

    up = _req_int(udd.get("rise_num"), "rise_num")
    down = _req_int(udd.get("fall_num"), "fall_num")
    flat = _req_int(udd.get("flat_num"), "flat_num")
    limit_up = _req_int(udd.get("up_num"), "up_num")
    if up < 0 or down < 0 or flat < 0 or limit_up < 0:
        raise ValueError("cls emotion negative counts")
    if up + down + flat <= 0:
        raise ValueError("cls emotion empty breadth")

    limit_down = _opt_int(udd.get("down_num"), "down_num")
    limit_up_ex_st = _opt_int(udd.get("up_ratio_num"), "up_ratio_num")
    paused = _opt_int(udd.get("suspend_num"), "suspend_num")
    for val in (limit_down, limit_up_ex_st, paused):
        if val is not None and val < 0:
            raise ValueError("cls emotion negative optional count")

    return {
        "up": up,
        "flat": flat,
        "down": down,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "limit_up_ex_st": limit_up_ex_st,
        "paused": paused,
        "total": up + flat + down,
    }


def fetch_breadth_cls_emotion(timeout=None):
    params = {"app": "CailianpressWeb", "os": "web", "sv": "8.7.9"}
    params["sign"] = _cls_sign(params)
    url = CLS_EMOTION_URL + "?" + urllib.parse.urlencode(params)
    payload = _http_get_json(
        url,
        headers={"User-Agent": UA, "Referer": CLS_REFERER},
        timeout=timeout if timeout is not None else 8.0,
    )
    return parse_cls_emotion_payload(payload)


def _fetch_cls_pool_rows(pool_type, timeout=None):
    params = {
        "app": "CailianpressWeb",
        "os": "web",
        "sv": "8.7.9",
        "type": pool_type,
        "way": "last_px",
        "rever": 1,
    }
    params["sign"] = _cls_sign(params)
    url = CLS_POOL_URL + "?" + urllib.parse.urlencode(params)
    payload = _http_get_json(
        url,
        headers={"User-Agent": UA, "Referer": CLS_REFERER},
        timeout=timeout if timeout is not None else 8.0,
    )
    if not isinstance(payload, dict) or str(payload.get("code")) != "200":
        raise ValueError(f"cls pool {pool_type} error")
    data = payload.get("data")
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise ValueError(f"cls pool {pool_type} data is not a list of objects")
    for rec in data:
        if "num_stocks" in rec:
            ns = _opt_int(rec.get("num_stocks"), "num_stocks")
            if ns is not None and ns != len(data):
                raise ValueError(
                    f"cls pool {pool_type} self-reported {ns} rows, got {len(data)}"
                )
    return data


def fetch_breadth_cls_pool(timeout=None):
    up_rows = _fetch_cls_pool_rows("up_pool", timeout=timeout)
    down_rows = _fetch_cls_pool_rows("down_pool", timeout=timeout)
    limit_up = len(up_rows)
    limit_down = len(down_rows)
    limit_up_ex_st = sum(
        1 for rec in up_rows if str(rec.get("is_st", "")).strip() != "1"
    )
    return {
        "limit_up": limit_up,
        "limit_down": limit_down,
        "limit_up_ex_st": limit_up_ex_st,
    }


class _LeguleguCardParser(HTMLParser):
    """Extract .ma-metric-card label/value pairs without BeautifulSoup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.card_depth = 0
        self.cur_label = None
        self.cur_value = None
        self.cards = {}
        self._capture = None
        self._capture_depth = 0
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in _VOID_TAGS:
            return
        cls = ""
        for key, value in attrs:
            if key.lower() == "class" and value:
                cls = value
                break
        tokens = cls.split()
        self.stack.append(tag)
        if "ma-metric-card" in tokens:
            self.card_depth = len(self.stack)
            self.cur_label = None
            self.cur_value = None
        if self.card_depth and "ma-metric-label" in tokens:
            self._capture = "label"
            self._capture_depth = len(self.stack)
            self._buf = []
        elif self.card_depth and "ma-metric-value" in tokens:
            self._capture = "value"
            self._capture_depth = len(self.stack)
            self._buf = []

    def handle_startendtag(self, tag, attrs):
        return

    def handle_data(self, data):
        if self._capture:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._capture and len(self.stack) == self._capture_depth:
            text = "".join(self._buf).strip()
            if self._capture == "label":
                self.cur_label = text
            else:
                self.cur_value = text
            self._capture = None
            self._buf = []
        if self.card_depth and len(self.stack) == self.card_depth:
            if self.cur_label is not None and self.cur_value is not None:
                self.cards.setdefault(self.cur_label, self.cur_value)
            self.card_depth = 0
            self.cur_label = None
            self.cur_value = None
        if self.stack:
            self.stack.pop()


def _parse_card_count(text):
    if text is None:
        return None
    s = str(text).replace("&nbsp;", " ").replace("\xa0", " ").strip()
    s = s.replace(",", "").replace("%", "")
    if s in ("", "-", "--"):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    if math.isfinite(f) and f.is_integer():
        return int(f)
    return None


def parse_legulegu_market_activity_html(html_text):
    """Parse legulegu market-activity HTML using only stdlib regex/HTMLParser."""
    if not html_text or not str(html_text).strip():
        raise ValueError("legulegu html empty")
    text = str(html_text)
    if "验证码" in text or "captcha" in text.lower():
        raise ValueError("legulegu blocked or captcha")

    chart_data = {}
    m_json = re.search(
        r'<script[^>]*\bid=["\']marketActivityChartData["\'][^>]*>(.*?)</script>',
        text,
        re.S | re.I,
    )
    if m_json:
        raw_json = m_json.group(1).strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    chart_data = parsed
            except ValueError:
                chart_data = {}

    cards = {}
    try:
        parser = _LeguleguCardParser()
        parser.feed(text)
        parser.close()
        cards = parser.cards
    except Exception:
        cards = {}

    def chart_int(key):
        if key not in chart_data:
            return None
        try:
            return _parse_int(chart_data.get(key))
        except ValueError:
            return None

    def pick(json_key, card_key):
        val = chart_int(json_key)
        if val is not None:
            return val
        return _parse_card_count(cards.get(card_key))

    up = pick("totalUp", "上涨")
    down = pick("totalDown", "下跌")
    flat = pick("priceStop", "平盘")
    if up is None or down is None or flat is None:
        raise ValueError(f"legulegu missing core metrics: up={up} down={down} flat={flat}")
    if up < 0 or down < 0 or flat < 0 or (up + down + flat) <= 0:
        raise ValueError(f"legulegu invalid core metrics: up={up} down={down} flat={flat}")

    limit_up = pick("limitUp", "涨停")
    limit_down = pick("limitDown", "跌停")
    paused = pick("pricePaused", "停牌")

    m_date = re.search(
        r"(?:数据日期|更新时间[：:])\s*(\d{4}-\d{2}-\d{2})", text
    ) or re.search(r'"dateModified"\s*:\s*"(\d{4}-\d{2}-\d{2})"', text)
    stat_date = m_date.group(1) if m_date else None

    return {
        "up": up,
        "flat": flat,
        "down": down,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "limit_up_ex_st": None,
        "paused": paused,
        "total": up + flat + down,
        "stat_date": stat_date,
    }


def fetch_breadth_legulegu(timeout=None):
    raw = _http_get_bytes(
        LEGULEGU_URL,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        timeout=timeout if timeout is not None else 15.0,
    )
    return parse_legulegu_market_activity_html(raw.decode("utf-8", errors="replace"))


def get_breadth(force_refresh=False, now=None, market_open=None):
    """Return the fixed 11-key breadth contract.

    Closed market (or market_open=False) makes zero upstream requests and
    returns the last-good snapshot unchanged (or an all-None snapshot with
    stale=True when nothing has ever been fetched). Open market caches the
    attempt for QUOTE_BREADTH_INTERVAL seconds so CLS emotion is hit at most
    once per interval.
    """
    now_dt = _to_shanghai(now)
    opn = market_status(now_dt)[0] if market_open is None else bool(market_open)

    with _breadth_lock:
        snap = _breadth_state["snapshot"]
        if not opn:
            if snap is not None:
                return dict(snap)
            return empty_breadth(now_dt, stale=True, src="none")

        mono = time.monotonic()
        last_attempt = _breadth_state["last_attempt_mono"]
        if not force_refresh and last_attempt and (mono - last_attempt) < _breadth_interval():
            if snap is not None:
                return dict(snap)
            return empty_breadth(now_dt, stale=True, src="none")

        _breadth_state["last_attempt_mono"] = mono
        last_good = snap
        ts = now_dt.isoformat(timespec="seconds")

        try:
            fields = fetch_breadth_cls_emotion()
            snap = _make_breadth(ts, "cls", False, fields)
            _breadth_state["snapshot"] = snap
            return dict(snap)
        except Exception:
            pass

        try:
            pool = fetch_breadth_cls_pool()
            lg = last_good if isinstance(last_good, dict) else None
            up = lg.get("up") if lg else None
            flat = lg.get("flat") if lg else None
            down = lg.get("down") if lg else None
            paused = lg.get("paused") if lg else None
            total = (
                up + flat + down
                if up is not None and flat is not None and down is not None
                else None
            )
            snap = {
                "ts": ts,
                "src": "cls_pool",
                "stale": True,
                "up": up,
                "flat": flat,
                "down": down,
                "limit_up": pool["limit_up"],
                "limit_down": pool["limit_down"],
                "limit_up_ex_st": pool["limit_up_ex_st"],
                "paused": paused,
                "total": total,
            }
            _breadth_state["snapshot"] = snap
            return dict(snap)
        except Exception:
            pass

        try:
            fields = fetch_breadth_legulegu()
            stat_date = fields.pop("stat_date", None)
            stale = bool(stat_date and stat_date != now_dt.date().isoformat())
            snap = _make_breadth(ts, "legulegu", stale, fields)
            _breadth_state["snapshot"] = snap
            return dict(snap)
        except Exception:
            pass

        if isinstance(last_good, dict):
            snap = dict(last_good)
            snap["stale"] = True
            _breadth_state["snapshot"] = snap
            return dict(snap)

        snap = empty_breadth(now_dt, stale=True, src="none")
        _breadth_state["snapshot"] = snap
        return dict(snap)


# ======================================================================
# Turnover
# ======================================================================
_cache_lock = threading.Lock()
_turnover_state = {"last_result": None}
_fallback_mem = {}
_FALLBACK_ATTEMPTS_FILE = "fallback_attempts.json"
MIN_COMPLETE_CURVE_POINTS = 200
MIN_SESSION_CURVE_POINTS = 90
MAX_TRADING_GAP_MINUTES = 15
CURVE_TOTAL_TOLERANCE = 0.02
MAX_SAME_TIME_GAP_MINUTES = 15
FALLBACK_RETRY_COOLDOWN_S = 900.0


def empty_turnover():
    return {
        "today_yi": None,
        "yest_same_yi": None,
        "yest_full_yi": None,
        "prev_yi": None,
        "prev_date": None,
        "chg_pct": None,
        "asof": None,
    }


def _valid_hhmm(key):
    if not isinstance(key, str) or not re.fullmatch(r"\d{2}:\d{2}", key):
        return False
    hh, mm = int(key[:2]), int(key[3:])
    return 0 <= hh <= 23 and 0 <= mm <= 59


def _load_snapshot_file(path, date_str=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if date_str is not None and data.get("date") != date_str:
        return None
    cum_raw = data.get("cum_yuan")
    if cum_raw is None:
        cum_raw = {}
    if not isinstance(cum_raw, dict):
        return None
    cum = {}
    for k, v in cum_raw.items():
        ks = str(k)
        if _valid_hhmm(ks) and _positive_number(v):
            cum[ks] = float(v)
    return {
        "date": data.get("date"),
        "cum_yuan": cum,
        "sh_yuan": float(data["sh_yuan"]) if _positive_number(data.get("sh_yuan")) else None,
        "sz_yuan": float(data["sz_yuan"]) if _positive_number(data.get("sz_yuan")) else None,
        "total_yuan": float(data["total_yuan"]) if _positive_number(data.get("total_yuan")) else None,
        "full_day": bool(data.get("full_day")),
        "source": str(data.get("source") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def _write_json_atomic(path, obj):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _record_point_unlocked(
    cdir, date_s, hhmm, total_yuan, sh_yuan=None, sz_yuan=None,
    full_day=False, source="sina", now_dt=None,
):
    path = os.path.join(cdir, date_s + ".json")
    snap = _load_snapshot_file(path, date_s)
    if snap is None:
        snap = {
            "date": date_s,
            "cum_yuan": {},
            "sh_yuan": None,
            "sz_yuan": None,
            "total_yuan": None,
            "full_day": False,
            "source": "",
            "updated_at": "",
        }
    cum = snap["cum_yuan"]
    prev_max = max(cum.keys()) if cum else ""
    cum[str(hhmm)] = float(total_yuan)
    if str(hhmm) >= prev_max:
        snap["total_yuan"] = float(total_yuan)
        if _positive_number(sh_yuan):
            snap["sh_yuan"] = float(sh_yuan)
        if _positive_number(sz_yuan):
            snap["sz_yuan"] = float(sz_yuan)
        if source:
            snap["source"] = source
    if full_day or str(hhmm) >= "15:00":
        snap["full_day"] = True
    snap["updated_at"] = _to_shanghai(now_dt).isoformat(timespec="seconds")
    _write_json_atomic(path, snap)
    return snap


def record_turnover_point(
    date_str, hhmm, total_yuan, sh_yuan=None, sz_yuan=None,
    full_day=False, source="sina", cache_dir=None, now=None,
):
    """Merge one cumulative turnover point into <cache_dir>/<date>.json."""
    hhmm_s = str(hhmm)
    if not _valid_hhmm(hhmm_s):
        raise ValueError(f"hhmm must be HH:MM, got {hhmm!r}")
    if not _positive_number(total_yuan):
        raise ValueError(f"total_yuan must be positive, got {total_yuan!r}")
    date_s = _date_str(date_str)
    now_dt = _to_shanghai(now)
    with _cache_lock:
        cdir = cache_dir or get_cache_dir()
        return _record_point_unlocked(
            cdir, date_s, hhmm_s, total_yuan, sh_yuan=sh_yuan, sz_yuan=sz_yuan,
            full_day=full_day, source=source, now_dt=now_dt,
        )


def load_yest_snapshot(prev_day, cache_dir=None):
    """Load <cache_dir>/<prev_day>.json; return normalized dict or None."""
    date_s = _date_str(prev_day)
    with _cache_lock:
        cdir = cache_dir or get_cache_dir()
        return _load_snapshot_file(os.path.join(cdir, date_s + ".json"), date_s)


def _trading_minute_index(hhmm):
    """Map HH:MM to continuous A-share trading minute offset (0..240).

    09:30 -> 0, 11:30..13:00 -> 120 (lunch has zero trading gap), 15:00+ -> 240.
    Returns None for invalid strings or times before 09:30.
    """
    if not _valid_hhmm(hhmm):
        return None
    mins = int(hhmm[:2]) * 60 + int(hhmm[3:])
    am_start, am_end = 9 * 60 + 30, 11 * 60 + 30
    pm_start, pm_end = 13 * 60, 15 * 60
    if mins < am_start:
        return None
    if mins <= am_end:
        return mins - am_start
    if mins < pm_start:
        return am_end - am_start
    if mins <= pm_end:
        return (am_end - am_start) + (mins - pm_start)
    return 240


def _snapshot_complete(snap, prev_day_iso):
    """Validity predicate for a complete yesterday snapshot.

    Complete means: date matches, full_day is true, total_yuan > 0, and the
    minute curve covers both morning and afternoon sessions continuously with
    final cumulative value matching total_yuan within tolerance. A daily-kline
    fallback or partial-session capture (e.g. afternoon-only after restart) is
    intentionally NOT complete so fallback repair can run.
    """
    if not isinstance(snap, dict) or snap.get("date") != prev_day_iso:
        return False
    if not snap.get("full_day"):
        return False
    total_yuan = snap.get("total_yuan")
    if not _positive_number(total_yuan):
        return False
    cum = snap.get("cum_yuan")
    if not isinstance(cum, dict):
        return False
    valid = {
        k: float(v) for k, v in cum.items()
        if _valid_hhmm(k) and _positive_number(v)
    }
    if len(valid) < MIN_COMPLETE_CURVE_POINTS:
        return False
    keys = sorted(valid.keys())
    if keys[0] > "09:35" or keys[-1] < "14:58":
        return False
    am_count = sum(1 for k in keys if "09:30" <= k <= "11:35")
    pm_count = sum(1 for k in keys if "13:00" <= k <= "15:05")
    if am_count < MIN_SESSION_CURVE_POINTS or pm_count < MIN_SESSION_CURVE_POINTS:
        return False
    indices = sorted(
        idx for k in keys
        for idx in (_trading_minute_index(k),)
        if idx is not None
    )
    if len(indices) < MIN_COMPLETE_CURVE_POINTS:
        return False
    for a, b in zip(indices, indices[1:]):
        if (b - a) > MAX_TRADING_GAP_MINUTES:
            return False
    last_val = valid[keys[-1]]
    if abs(last_val - float(total_yuan)) / float(total_yuan) > CURVE_TOTAL_TOLERANCE:
        return False
    return True


def _load_attempts_unlocked(cdir):
    path = os.path.join(cdir, _FALLBACK_ATTEMPTS_FILE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _fallback_attempted_unlocked(cdir, prev_day, today_iso, now_dt=None):
    now_ref = _to_shanghai(now_dt)
    now_ts = now_ref.timestamp()
    mem_ts = _fallback_mem.get((cdir, prev_day, today_iso))
    if mem_ts is not None and (now_ts - mem_ts) < FALLBACK_RETRY_COOLDOWN_S:
        return True
    attempts = _load_attempts_unlocked(cdir)
    rec = attempts.get(prev_day)
    if not isinstance(rec, dict) or rec.get("attempted_for") != today_iso:
        return False
    ts_raw = rec.get("ts")
    if isinstance(ts_raw, str) and ts_raw:
        try:
            prev_dt = _to_shanghai(datetime.fromisoformat(ts_raw))
            if (now_ref - prev_dt).total_seconds() >= FALLBACK_RETRY_COOLDOWN_S:
                return False
        except ValueError:
            pass
    return True


def _mark_fallback_unlocked(cdir, prev_day, today_iso, result, now_dt=None):
    now_ref = _to_shanghai(now_dt)
    _fallback_mem[(cdir, prev_day, today_iso)] = now_ref.timestamp()
    attempts = _load_attempts_unlocked(cdir)
    attempts[prev_day] = {
        "attempted_for": today_iso,
        "result": result,
        "ts": now_ref.isoformat(timespec="seconds"),
    }
    _write_json_atomic(os.path.join(cdir, _FALLBACK_ATTEMPTS_FILE), attempts)


def fetch_sina_sh_sz_amount_yuan(timeout=None):
    """Current cumulative SH+SZ turnover from Sina field [9] (元)."""
    raw = _http_get_bytes(
        SINA_HQ_URL,
        headers={"User-Agent": UA, "Referer": SINA_REFERER},
        timeout=timeout if timeout is not None else _timeout(),
    )
    text = raw.decode("gbk", errors="replace")
    vals = {}
    for line in text.splitlines():
        m = re.search(r'hq_str_([a-z]{2}\d+)="([^"]*)"', line)
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        fields = payload.split(",")
        if len(fields) <= 9:
            continue
        try:
            amount = float(fields[9])
        except (TypeError, ValueError):
            continue
        if math.isfinite(amount) and amount >= 0:
            vals[code] = amount
    if "sh000001" not in vals or "sz399001" not in vals:
        raise RuntimeError("sina turnover fields missing")
    sh, sz = vals["sh000001"], vals["sz399001"]
    if sh + sz <= 0:
        raise RuntimeError("sina turnover is zero")
    return sh, sz


def fetch_tencent_day_query_minute(prev_day, timeout=None):
    """Fetch previous-day minute cumulative SH+SZ turnover via Tencent day/query.

    Exactly two HTTP GETs (sh000001 + sz399001). Returns a snapshot dict with
    cum_yuan in 元 and full_day=True when the last minute is >= 15:00.
    """
    ds = _date_str(prev_day)
    compact = ds.replace("-", "")
    series_by_code = {}
    for code in ("sh000001", "sz399001"):
        url = TENCENT_DAY_QUERY_URL + "?" + urllib.parse.urlencode({"code": code})
        payload = _http_get_json(
            url,
            headers={"User-Agent": UA, "Referer": TENCENT_REFERER},
            timeout=timeout if timeout is not None else _timeout(),
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        node = data.get(code) if isinstance(data, dict) else None
        entries = node.get("data") if isinstance(node, dict) else None
        if not isinstance(entries, list):
            raise ValueError(f"tencent day/query {code} data missing")
        entry = None
        for item in entries:
            if isinstance(item, dict) and str(item.get("date")) == compact:
                entry = item
                break
        if entry is None:
            raise ValueError(f"tencent day/query missing {ds} for {code}")
        rows = entry.get("data")
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"tencent day/query empty rows for {code} {ds}")
        series = {}
        for row in rows:
            parts = str(row).split()
            if len(parts) < 4:
                continue
            raw_hm = parts[0]
            if not re.fullmatch(r"\d{4}", raw_hm):
                continue
            hhmm = raw_hm[:2] + ":" + raw_hm[2:]
            if not _valid_hhmm(hhmm):
                continue
            try:
                amount = float(parts[3])
            except ValueError:
                continue
            if math.isfinite(amount) and amount >= 0:
                series[hhmm] = amount
        if not series:
            raise ValueError(f"tencent day/query no valid minute rows for {code}")
        series_by_code[code] = series

    sh_series = series_by_code["sh000001"]
    sz_series = series_by_code["sz399001"]
    keys = sorted(set(sh_series) | set(sz_series))

    def value_at(series, minute):
        best = None
        for k in series:
            if k <= minute and (best is None or k > best):
                best = k
        return series[best] if best is not None else None

    cum = {}
    for minute in keys:
        sh_v = value_at(sh_series, minute)
        sz_v = value_at(sz_series, minute)
        if sh_v is not None and sz_v is not None:
            cum[minute] = sh_v + sz_v
    if not cum:
        raise ValueError("tencent day/query merged curve empty")
    last_key = max(cum)
    last_sh = value_at(sh_series, last_key)
    last_sz = value_at(sz_series, last_key)
    if not _positive_number(cum[last_key]):
        raise ValueError("tencent day/query total is zero")
    return {
        "date": ds,
        "cum_yuan": cum,
        "sh_yuan": last_sh,
        "sz_yuan": last_sz,
        "total_yuan": cum[last_key],
        "full_day": last_key >= "15:00",
        "source": "tencent_minute",
    }


def fetch_tencent_kline_daily(prev_day, timeout=None):
    """Daily K-line fallback for exact previous-day full-day turnover (元)."""
    ds = _date_str(prev_day)
    totals = {}
    for code in ("sh000001", "sz399001"):
        url = f"{TENCENT_KLINE_URL}?param={code},day,,,10,"
        payload = _http_get_json(
            url,
            headers={"User-Agent": UA, "Referer": TENCENT_REFERER},
            timeout=timeout if timeout is not None else _timeout(),
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        node = data.get(code) if isinstance(data, dict) else None
        if not isinstance(node, dict):
            raise ValueError(f"tencent kline {code} data missing")
        rows = node.get("day") or node.get("qfqday") or []
        if not isinstance(rows, list):
            raise ValueError(f"tencent kline {code} rows missing")
        amount = None
        for row in rows:
            if isinstance(row, list) and row and str(row[0]) == ds:
                if len(row) <= 8:
                    raise ValueError(f"tencent kline {code} row missing item[8]")
                try:
                    wan = float(row[8])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"tencent kline {code} invalid item[8]") from exc
                if not math.isfinite(wan) or wan <= 0:
                    raise ValueError(f"tencent kline {code} item[8] not positive")
                amount = wan * 10000.0
                break
        if amount is None:
            raise ValueError(f"tencent kline missing {ds} for {code}")
        totals[code] = amount
    total = totals["sh000001"] + totals["sz399001"]
    return {
        "date": ds,
        "cum_yuan": {},
        "sh_yuan": totals["sh000001"],
        "sz_yuan": totals["sz399001"],
        "total_yuan": total,
        "full_day": True,
        "source": "tencent_kline",
    }


def _merge_cum_yuan(base_cum, overlay_cum):
    merged = {}
    if isinstance(base_cum, dict):
        for k, v in base_cum.items():
            if _valid_hhmm(k) and _positive_number(v):
                merged[k] = float(v)
    if isinstance(overlay_cum, dict):
        for k, v in overlay_cum.items():
            if _valid_hhmm(k) and _positive_number(v):
                merged[k] = float(v)
    return merged


def _resolve_yesterday_snapshot_unlocked(prev_day, now_dt, cdir, allow_upstream):
    prev_iso = _date_str(prev_day)
    path = os.path.join(cdir, prev_iso + ".json")
    snap = _load_snapshot_file(path, prev_iso)
    if _snapshot_complete(snap, prev_iso) or not allow_upstream:
        return snap
    today_iso = now_dt.date().isoformat()
    if _fallback_attempted_unlocked(cdir, prev_iso, today_iso, now_dt=now_dt):
        return snap

    _mark_fallback_unlocked(cdir, prev_iso, today_iso, "attempting", now_dt=now_dt)
    existing_cum = snap.get("cum_yuan") if isinstance(snap, dict) else {}
    new_snap = None
    result = "failed"
    try:
        new_snap = fetch_tencent_day_query_minute(prev_day)
        if existing_cum:
            new_snap["cum_yuan"] = _merge_cum_yuan(existing_cum, new_snap.get("cum_yuan"))
        if not new_snap.get("full_day") or not _snapshot_complete(new_snap, prev_iso):
            try:
                kline = fetch_tencent_kline_daily(prev_day)
                new_snap["total_yuan"] = kline["total_yuan"]
                new_snap["sh_yuan"] = kline["sh_yuan"]
                new_snap["sz_yuan"] = kline["sz_yuan"]
                new_snap["full_day"] = True
                new_snap["source"] = "tencent_minute+tencent_kline"
            except Exception:
                pass
        if _snapshot_complete(new_snap, prev_iso):
            result = str(new_snap.get("source") or "tencent_minute")
        else:
            result = str(new_snap.get("source") or "tencent_minute") + "_partial"
    except Exception:
        try:
            kline = fetch_tencent_kline_daily(prev_day)
            if existing_cum:
                kline["cum_yuan"] = _merge_cum_yuan(existing_cum, {})
                kline["source"] = "tencent_kline+local_partial"
            new_snap = kline
            result = str(new_snap["source"])
        except Exception:
            new_snap = None
            result = "failed"

    chosen = snap
    if new_snap is not None:
        old_n = len(existing_cum) if isinstance(existing_cum, dict) else 0
        new_n = len(new_snap.get("cum_yuan") or {})
        if (
            snap is None
            or _snapshot_complete(new_snap, prev_iso)
            or new_n >= old_n
            or (not _positive_number(snap.get("total_yuan")) and _positive_number(new_snap.get("total_yuan")))
        ):
            new_snap["updated_at"] = now_dt.isoformat(timespec="seconds")
            _write_json_atomic(path, new_snap)
            chosen = new_snap
    _mark_fallback_unlocked(cdir, prev_iso, today_iso, result, now_dt=now_dt)
    return chosen


def get_yesterday_curve(prev_day, now=None, cache_dir=None, allow_upstream=None):
    """Load yesterday's local snapshot, using guarded fallback when incomplete."""
    now_dt = _to_shanghai(now)
    if allow_upstream is None:
        allow_upstream = market_status(now_dt)[0]
    cdir = cache_dir or get_cache_dir()
    with _cache_lock:
        return _resolve_yesterday_snapshot_unlocked(prev_day, now_dt, cdir, allow_upstream)


def _latest_point(snap, hhmm=None):
    if not isinstance(snap, dict):
        return None, None
    cum = snap.get("cum_yuan")
    if not isinstance(cum, dict):
        return None, None
    keys = [
        k for k, v in cum.items()
        if _valid_hhmm(k) and _positive_number(v) and (hhmm is None or k <= hhmm)
    ]
    if not keys:
        return None, None
    key = max(keys)
    return cum[key], key


def _build_turnover_result(now_dt, today_yuan, today_hhmm, yest_snap, prev_iso):
    compare_hhmm = today_hhmm or now_dt.strftime("%H:%M")
    yest_same_yuan = None
    asof = None
    if isinstance(yest_snap, dict):
        cum = yest_snap.get("cum_yuan") or {}
        keys = [
            k for k, v in cum.items()
            if _valid_hhmm(k) and _positive_number(v) and k <= compare_hhmm
        ]
        if keys:
            cand = max(keys)
            cmp_idx = _trading_minute_index(compare_hhmm)
            cand_idx = _trading_minute_index(cand)
            if cmp_idx is None or cand_idx is None or (cmp_idx - cand_idx) <= MAX_SAME_TIME_GAP_MINUTES:
                asof = cand
                yest_same_yuan = cum[asof]

    yest_full_yuan = None
    if (
        isinstance(yest_snap, dict)
        and yest_snap.get("full_day")
        and _positive_number(yest_snap.get("total_yuan"))
    ):
        yest_full_yuan = float(yest_snap["total_yuan"])

    today_yi = round(today_yuan / 1e8, 1) if _positive_number(today_yuan) else None
    yest_same_yi = (
        round(yest_same_yuan / 1e8, 1) if _positive_number(yest_same_yuan) else None
    )
    yest_full_yi = (
        round(yest_full_yuan / 1e8, 1) if _positive_number(yest_full_yuan) else None
    )
    chg_pct = None
    if _positive_number(today_yuan) and _positive_number(yest_same_yuan):
        chg_pct = round((today_yuan / yest_same_yuan - 1.0) * 100.0, 2)
    prev_date = prev_iso if isinstance(yest_snap, dict) else None
    return {
        "today_yi": today_yi,
        "yest_same_yi": yest_same_yi,
        "yest_full_yi": yest_full_yi,
        "prev_yi": yest_full_yi,
        "prev_date": prev_date,
        "chg_pct": chg_pct,
        "asof": asof,
    }


def _compute_turnover_unlocked(now_dt, cdir, today_total=None, today_hhmm=None, allow_upstream=True):
    hhmm = now_dt.strftime("%H:%M")
    today_iso = now_dt.date().isoformat()
    prev_day = prev_trading_day(now_dt.date())
    prev_iso = prev_day.isoformat()
    yest_snap = _resolve_yesterday_snapshot_unlocked(prev_day, now_dt, cdir, allow_upstream)
    if today_total is None:
        today_snap = _load_snapshot_file(os.path.join(cdir, today_iso + ".json"), today_iso)
        today_total, today_hhmm = _latest_point(today_snap, hhmm)
    return _build_turnover_result(now_dt, today_total, today_hhmm, yest_snap, prev_iso)


def get_turnover(
    now=None, today_amount_yuan=None, force_refresh=False,
    market_open=None, cache_dir=None,
):
    """Return turnover dict for /quote (yi rounded to 1 decimal).

    Open market: uses today_amount_yuan=(sh_yuan, sz_yuan) when supplied (the
    caller's Sina batch already contains it), otherwise fetches Sina itself.
    Closed market: zero upstream requests; returns the last-good result or a
    local-files-only computation when no in-memory result exists.
    """
    now_dt = _to_shanghai(now)
    opn = market_status(now_dt)[0] if market_open is None else bool(market_open)
    cdir = cache_dir or get_cache_dir()

    with _cache_lock:
        if not opn:
            last = _turnover_state.get("last_result")
            if isinstance(last, dict):
                return dict(last)
            return _compute_turnover_unlocked(
                now_dt, cdir, today_total=None, today_hhmm=None, allow_upstream=False
            )

        hhmm = now_dt.strftime("%H:%M")
        today_iso = now_dt.date().isoformat()
        sh_yuan = sz_yuan = None
        total_yuan = None

        if today_amount_yuan is not None:
            try:
                sh_v, sz_v = today_amount_yuan
                sh_f, sz_f = float(sh_v), float(sz_v)
                if (
                    math.isfinite(sh_f) and math.isfinite(sz_f)
                    and sh_f >= 0 and sz_f >= 0 and (sh_f + sz_f) > 0
                ):
                    sh_yuan, sz_yuan = sh_f, sz_f
                    total_yuan = sh_f + sz_f
            except (TypeError, ValueError):
                total_yuan = None

        if total_yuan is None:
            try:
                sh_f, sz_f = fetch_sina_sh_sz_amount_yuan()
                sh_f, sz_f = float(sh_f), float(sz_f)
                if (
                    math.isfinite(sh_f) and math.isfinite(sz_f)
                    and sh_f >= 0 and sz_f >= 0 and (sh_f + sz_f) > 0
                ):
                    sh_yuan, sz_yuan = sh_f, sz_f
                    total_yuan = sh_f + sz_f
            except Exception:
                total_yuan = None

        today_hhmm = hhmm
        if total_yuan is not None:
            _record_point_unlocked(
                cdir, today_iso, hhmm, total_yuan, sh_yuan=sh_yuan, sz_yuan=sz_yuan,
                full_day=(hhmm >= "15:00"), source="sina", now_dt=now_dt,
            )
        else:
            today_snap = _load_snapshot_file(
                os.path.join(cdir, today_iso + ".json"), today_iso
            )
            local_val, local_key = _latest_point(today_snap, hhmm)
            total_yuan = local_val
            today_hhmm = local_key

        prev_day = prev_trading_day(now_dt.date())
        prev_iso = prev_day.isoformat()
        yest_snap = _resolve_yesterday_snapshot_unlocked(
            prev_day, now_dt, cdir, allow_upstream=True
        )
        result = _build_turnover_result(
            now_dt, total_yuan, today_hhmm, yest_snap, prev_iso
        )
        _turnover_state["last_result"] = result
        return dict(result)


# ======================================================================
# Watch fund flow (on-demand helper; not in the 60s quote poll loop)
# ======================================================================
def _normalize_code(code):
    c = str(code).strip().lower().replace(".", "")
    if not c:
        raise ValueError("empty code")
    if c[:2] in ("sh", "sz", "bj"):
        prefix, digits = c[:2], c[2:]
        if not re.fullmatch(r"\d{6}", digits):
            raise ValueError(f"invalid code {code!r}")
        return prefix, digits
    if not re.fullmatch(r"\d{6}", c):
        raise ValueError(f"invalid code {code!r}")
    if c.startswith(("92", "8", "4")):
        prefix = "bj"
    elif c.startswith(("6", "9", "5")):
        prefix = "sh"
    else:
        prefix = "sz"
    return prefix, c


def _normalize_date_value(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    raise ValueError(f"无法识别日期 {value!r}")


def _num_close(a, b):
    if a is None or b is None:
        return False
    return abs(a - b) < 1e-6


def fetch_fund_flow_tencent(code, timeout=None):
    """Tencent fund flow with 5-day date-verified four-tier breakdown (元)."""
    prefix, digits = _normalize_code(code)
    if prefix == "bj":
        raise ValueError("腾讯资金流不含北交所")
    symbol = prefix + digits
    url = TENCENT_FUND_FLOW_URL + "?" + urllib.parse.urlencode({
        "code": symbol,
        "type": "historyFundFlow,todayFundFlow,fiveDayFundFlow",
        "klineNeedDay": 5,
    })
    payload = _http_get_json(
        url,
        headers={"User-Agent": UA, "Referer": TENCENT_REFERER},
        timeout=timeout if timeout is not None else _timeout(),
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("腾讯资金流返回错误")
    hist = data.get("historyFundFlow")
    rows = hist.get("oneDayKlineList") if isinstance(hist, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"腾讯没有 {symbol} 的资金流")
    today = data.get("todayFundFlow") or {}
    if not isinstance(today, dict):
        today = {}
    if today and today.get("stockCode") not in (None, symbol):
        raise RuntimeError(
            f"腾讯资金流返回的是 {today.get('stockCode')}，不是 {symbol}"
        )
    parsed_rows = []
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("腾讯资金流日线格式异常")
        main_net = _opt_float(row.get("mainNetIn"), "mainNetIn")
        if main_net is None:
            raise RuntimeError("腾讯资金流日线缺少 mainNetIn")
        parsed_rows.append({
            "date": _normalize_date_value(row.get("date")),
            "main_net": main_net,
        })
    last = parsed_rows[-1]

    five = data.get("fiveDayFundFlow") or {}
    five_rows = five.get("DayMainNetInList") if isinstance(five, dict) else None
    matched = False
    if isinstance(five_rows, list) and five_rows and isinstance(five_rows[-1], dict):
        last_five = five_rows[-1]
        five_date = _normalize_date_value(last_five.get("date"))
        five_main = _opt_float(last_five.get("mainNetIn"), "mainNetIn")
        today_main = _opt_float(today.get("mainNetIn"), "mainNetIn") if today else None
        if (
            five_date == last["date"]
            and today_main is not None
            and _num_close(today_main, five_main)
            and _num_close(today_main, last["main_net"])
        ):
            matched = True

    tiers = {"super_net": None, "big_net": None, "mid_net": None, "small_net": None}
    if matched:
        tiers["super_net"] = _opt_float(today.get("superFlow"), "superFlow")
        tiers["big_net"] = _opt_float(today.get("bigFlow"), "bigFlow")
        tiers["mid_net"] = _opt_float(today.get("normalFlow"), "normalFlow")
        tiers["small_net"] = _opt_float(today.get("smallFlow"), "smallFlow")

    return {
        "code": digits,
        "date": last["date"],
        "main_net": last["main_net"],
        **tiers,
        "source": "tencent",
    }


def fetch_fund_flow_sina(code, timeout=None):
    """Sina daily fund flow fallback (net_amount / r0_net / turnover, no tiers)."""
    prefix, digits = _normalize_code(code)
    symbol = prefix + digits
    url = SINA_FUND_FLOW_URL + "?" + urllib.parse.urlencode({
        "page": 1,
        "num": 5,
        "sort": "opendate",
        "asc": 0,
        "daima": symbol,
    })
    raw = _http_get_bytes(
        url,
        headers={"User-Agent": UA, "Referer": SINA_REFERER},
        timeout=timeout if timeout is not None else _timeout(),
    )
    text = raw.decode("utf-8", errors="replace")
    try:
        start = text.index("[")
        end = text.rindex("]") + 1
        arr = json.loads(text[start:end])
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"新浪资金流解析失败: {exc}") from exc
    if not isinstance(arr, list) or not arr:
        raise RuntimeError("新浪资金流为空")
    row = arr[0]
    if not isinstance(row, dict):
        raise RuntimeError("新浪资金流格式异常")
    date_s = _normalize_date_value(row.get("opendate"))
    net_amount = _opt_float(row.get("netamount"), "netamount")
    if net_amount is None:
        raise RuntimeError("新浪资金流缺少 netamount")
    return {
        "code": digits,
        "date": date_s,
        "net_amount": net_amount,
        "r0_net": _opt_float(row.get("r0_net"), "r0_net"),
        "turnover": _opt_float(row.get("turnover"), "turnover"),
        "super_net": None,
        "big_net": None,
        "mid_net": None,
        "small_net": None,
        "source": "sina",
    }


def fetch_watch_fund_flow(code, timeout=None):
    """On-demand watch-list fund flow: Tencent primary, Sina fallback.

    Deliberately not part of the 60s /quote loop (each call is one extra
    upstream request per stock). Call from a separate endpoint/refresh.
    """
    try:
        return fetch_fund_flow_tencent(code, timeout=timeout)
    except Exception as tencent_exc:
        try:
            return fetch_fund_flow_sina(code, timeout=timeout)
        except Exception as sina_exc:
            raise RuntimeError(
                f"资金流获取失败 tencent={tencent_exc}; sina={sina_exc}"
            ) from sina_exc


# ======================================================================
# Market-wide main flow (Tencent market_snapshot, SH+SZ only, non-blocking)
# ======================================================================
_main_flow_lock = threading.Lock()
_main_flow_fetch_lock = threading.Lock()


def _default_main_flow_state():
    return {
        "snapshot": None,
        "stale": True,
        "last_error": None,
        "consecutive_failures": 0,
        "next_attempt_mono": 0.0,
        "last_attempt_mono": 0.0,
        "last_duration_s": None,
        "last_backoff_s": 0.0,
        "prev_open": None,
    }


_main_flow_state = _default_main_flow_state()


class _RankHttpError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)


def _main_flow_interval():
    return max(10.0, _env_float("QUOTE_MAIN_FLOW_INTERVAL", 60.0))


def _sanitize_error(exc):
    text = f"{type(exc).__name__}: {exc}"
    text = _SECRET_KV_RE.sub(r"\1=<redacted>", text)
    text = _URL_QUERY_RE.sub("", text)
    text = _CTRL_RE.sub(" ", text)
    text = " ".join(text.split())
    return text[:160] if text else "unknown error"


def empty_main_flow():
    return {
        "main_net_yi": None,
        "sh_net_yi": None,
        "sz_net_yi": None,
        "stock_count": None,
        "caliber": MAIN_FLOW_CALIBER,
        "src": MAIN_FLOW_SRC,
        "ts": None,
        "stale": True,
        "last_error": None,
    }


def _snapshot_main_flow_unlocked():
    snap = _main_flow_state["snapshot"]
    if snap is None:
        out = empty_main_flow()
        out["stale"] = True
        out["last_error"] = _main_flow_state["last_error"]
        return out
    out = dict(snap)
    out["stale"] = bool(_main_flow_state["stale"])
    out["last_error"] = _main_flow_state["last_error"]
    return out


def get_main_flow():
    """Return the latest in-memory main_flow snapshot without network I/O."""
    with _main_flow_lock:
        return _snapshot_main_flow_unlocked()


def main_flow_next_delay_s():
    """Seconds until the next scheduled main_flow refresh attempt."""
    with _main_flow_lock:
        nxt = _main_flow_state["next_attempt_mono"]
    if nxt <= 0.0:
        return 0.0
    return max(0.0, nxt - time.monotonic())


def _main_flow_backoff_seconds(failures, base_interval, severe=False):
    step = min(max(0, failures - 1), 3)
    if severe:
        return min(600.0, max(base_interval, 120.0) * (2 ** step))
    return min(300.0, base_interval * (2 ** step))


def _is_severe_rank_error(exc):
    if isinstance(exc, _RankHttpError) and exc.status in (403, 429):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "403", "waf", "captcha", "non-json"))


def parse_tencent_rank_page(payload):
    """Validate one getBoardRankList JSON page and return (total, rank_list)."""
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise RuntimeError("tencent rank returned non-zero code")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("tencent rank missing data object")
    total_raw = data.get("total")
    if isinstance(total_raw, bool):
        raise RuntimeError("tencent rank invalid total")
    total = _parse_int(total_raw)
    rows = data.get("rank_list")
    if total is None or total < 0 or not isinstance(rows, list):
        raise RuntimeError("tencent rank missing total or rank_list")
    return total, [r for r in rows if isinstance(r, dict)]


def _parse_stock_zljlr_wan(symbol, rec):
    if not isinstance(symbol, str) or not _SYMBOL_RE.match(symbol):
        return None
    if symbol.startswith("bj"):
        return None
    raw = rec.get("zljlr") if isinstance(rec, dict) else rec
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text in ("-", "--", "null", "None"):
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def aggregate_tencent_main_flow(rows):
    """Aggregate SH+SZ main net inflow (万元 -> 亿元, 2 decimals), excluding BJ.

    Matches ``tools/sources/adapters.py::_main_flow_tencent_snapshot`` caliber:
    - only valid ``(sh|sz)[0-9]{6}`` codes contribute; ``bj*`` is excluded
    - missing/invalid ``zljlr`` values are skipped; all-empty raises (no fake 0)
    - sanity-bounds total magnitude to ``<= 2000`` 亿元
    """
    if isinstance(rows, dict):
        items = rows.items()
    else:
        dedup = {}
        for rec in rows or ():
            if not isinstance(rec, dict):
                continue
            symbol = str(rec.get("code") or "")
            if not _SYMBOL_RE.match(symbol):
                continue
            if symbol.startswith("bj"):
                dedup[symbol] = None
                continue
            raw = rec.get("zljlr") if "zljlr" in rec else rec.get("main_net_wan")
            dedup[symbol] = _parse_stock_zljlr_wan(symbol, raw)
        items = dedup.items()

    sh_wan = 0.0
    sz_wan = 0.0
    sh_cnt = 0
    sz_cnt = 0
    for symbol, val in items:
        if not isinstance(symbol, str) or not _SYMBOL_RE.match(symbol):
            continue
        if not symbol.startswith(("sh", "sz")):
            continue
        if val is None or isinstance(val, bool) or not math.isfinite(val):
            continue
        if symbol.startswith("sh"):
            sh_wan += val
            sh_cnt += 1
        else:
            sz_wan += val
            sz_cnt += 1

    total_cnt = sh_cnt + sz_cnt
    if total_cnt == 0:
        raise RuntimeError("tencent main flow has no valid SH/SZ stocks")
    main_yi = (sh_wan + sz_wan) / 10000.0
    if not math.isfinite(main_yi) or abs(main_yi) > MAIN_FLOW_MAX_ABS_YI:
        raise RuntimeError("tencent main flow magnitude out of bounds")
    return {
        "main_net_yi": round(main_yi, 2),
        "sh_net_yi": round(sh_wan / 10000.0, 2) if sh_cnt > 0 else None,
        "sz_net_yi": round(sz_wan / 10000.0, 2) if sz_cnt > 0 else None,
        "stock_count": total_cnt,
    }


class _TencentRankClient:
    """Keep-alive HTTPS client for Tencent getBoardRankList."""

    def __init__(self, timeout):
        self.timeout = float(timeout)
        self._conn = None
        self.reconnects = 0

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _ensure_conn(self):
        if self._conn is None:
            self._conn = http.client.HTTPSConnection(
                TENCENT_RANK_HOST, timeout=self.timeout
            )
        return self._conn

    def fetch_page(self, offset, count):
        query = urllib.parse.urlencode({
            "_appver": "11.17.0",
            "board_code": "aStock",
            "sort_type": "price",
            "direct": "down",
            "offset": int(offset),
            "count": int(count),
        })
        path = f"{TENCENT_RANK_PATH}?{query}"
        headers = {
            "User-Agent": UA,
            "Referer": TENCENT_RANK_REFERER,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive",
        }
        last_exc = None
        for attempt in range(2):
            try:
                conn = self._ensure_conn()
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                status = resp.status
                enc = (resp.getheader("Content-Encoding") or "").lower()
                conn_hdr = (resp.getheader("Connection") or "").lower()
                if conn_hdr == "close":
                    self.close()
                if status != 200:
                    raise _RankHttpError(status, f"HTTP {status} from tencent rank")
                if enc == "gzip":
                    body = gzip.decompress(body)
                try:
                    return json.loads(body.decode("utf-8", errors="strict"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise RuntimeError(f"non-JSON response from tencent rank: {exc}") from exc
            except (_RankHttpError, RuntimeError):
                raise
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self.close()
                if attempt == 0 and self.reconnects < 3:
                    self.reconnects += 1
                    continue
                raise RuntimeError(f"tencent rank network error: {exc}") from exc
        raise RuntimeError(f"tencent rank network error: {last_exc}")


def fetch_tencent_main_flow_snapshot(timeout=None, page_fetcher=None, deadline_s=None):
    """Fetch full A-share Tencent snapshot and aggregate SH+SZ main net inflow.

    Pagination overlaps by 1/5 (step ``max(1, len*4//5)``) and deduplicates by
    stock code, matching ``tools/sources/adapters.py::_tencent_rank_all``.
    Only compact ``code -> zljlr_wan|None`` entries are retained in memory.
    """
    per_page_timeout = min(8.0, float(timeout if timeout is not None else _timeout()))
    max_duration = float(deadline_s if deadline_s is not None else TENCENT_RANK_ROUND_DEADLINE_S)
    deadline_mono = time.monotonic() + max_duration
    client = None if page_fetcher is not None else _TencentRankClient(per_page_timeout)
    fetch_fn = page_fetcher if page_fetcher is not None else client.fetch_page
    last_err = "incomplete"
    try:
        for _pass in range(TENCENT_RANK_MAX_PASSES):
            found = {}
            total = None
            offset = 0
            pages = 0
            while total is None or offset < total:
                if time.monotonic() >= deadline_mono:
                    raise TimeoutError(f"tencent rank round exceeded {max_duration:.0f}s deadline")
                if pages >= TENCENT_RANK_MAX_PAGES:
                    raise RuntimeError(f"tencent rank exceeded {TENCENT_RANK_MAX_PAGES} pages")
                payload = fetch_fn(offset, TENCENT_RANK_PAGE_SIZE)
                pages += 1
                count, batch = parse_tencent_rank_page(payload)
                if count == 0:
                    raise RuntimeError("tencent rank returned 0 rows")
                if not batch or (total is not None and count != total):
                    last_err = f"batch empty or total changed ({count} != {total})"
                    break
                total = count
                for rec in batch:
                    code = rec.get("code")
                    if code is None:
                        continue
                    symbol = str(code)
                    found[symbol] = _parse_stock_zljlr_wan(symbol, rec)
                step = len(batch) if offset + len(batch) >= total else max(1, len(batch) * 4 // 5)
                offset += step
            else:
                if len(found) == total:
                    return aggregate_tencent_main_flow(found)
                last_err = f"got {len(found)} unique rows, expected {total}"
        raise RuntimeError(f"tencent rank incomplete after {TENCENT_RANK_MAX_PASSES} passes: {last_err}")
    finally:
        if client is not None:
            client.close()


def refresh_main_flow(now=None, market_open=None, force=False, fetcher=None):
    """Refresh market-wide main_flow snapshot if open and due.

    Returns ``(snapshot_dict, event_dict_or_None)``. Closed market guarantees
    zero upstream requests and leaves the last in-memory snapshot intact.
    Concurrent calls never overlap (non-blocking fetch mutex).
    """
    now_dt = _to_shanghai(now)
    if market_open is None:
        is_open, _ = market_status(now_dt)
    else:
        is_open = bool(market_open)

    if not is_open:
        with _main_flow_lock:
            _main_flow_state["prev_open"] = False
            return _snapshot_main_flow_unlocked(), None

    now_mono = time.monotonic()
    with _main_flow_lock:
        was_closed = _main_flow_state["prev_open"] is False
        _main_flow_state["prev_open"] = True
        if was_closed:
            _main_flow_state["next_attempt_mono"] = 0.0
        if not force and now_mono < _main_flow_state["next_attempt_mono"]:
            return _snapshot_main_flow_unlocked(), None

    if not _main_flow_fetch_lock.acquire(blocking=False):
        with _main_flow_lock:
            return _snapshot_main_flow_unlocked(), None

    interval = _main_flow_interval()
    start_mono = time.monotonic()
    fetch_fn = fetcher if fetcher is not None else fetch_tencent_main_flow_snapshot
    try:
        agg = fetch_fn()
        dur = time.monotonic() - start_mono
        ts_iso = now_dt.isoformat(timespec="seconds")
        snap = {
            "main_net_yi": agg["main_net_yi"],
            "sh_net_yi": agg["sh_net_yi"],
            "sz_net_yi": agg["sz_net_yi"],
            "stock_count": agg["stock_count"],
            "caliber": MAIN_FLOW_CALIBER,
            "src": MAIN_FLOW_SRC,
            "ts": ts_iso,
            "stale": False,
            "last_error": None,
        }
        with _main_flow_lock:
            _main_flow_state["snapshot"] = snap
            _main_flow_state["stale"] = False
            _main_flow_state["last_error"] = None
            _main_flow_state["consecutive_failures"] = 0
            _main_flow_state["last_attempt_mono"] = start_mono
            _main_flow_state["last_duration_s"] = round(dur, 2)
            _main_flow_state["last_backoff_s"] = 0.0
            _main_flow_state["next_attempt_mono"] = max(
                time.monotonic() + 10.0, start_mono + interval
            )
            return _snapshot_main_flow_unlocked(), {
                "ok": True,
                "dur_s": round(dur, 2),
                "main_net_yi": snap["main_net_yi"],
                "sh_net_yi": snap["sh_net_yi"],
                "sz_net_yi": snap["sz_net_yi"],
                "stock_count": snap["stock_count"],
            }
    except Exception as exc:
        dur = time.monotonic() - start_mono
        err = _sanitize_error(exc)
        severe = _is_severe_rank_error(exc)
        with _main_flow_lock:
            fails = _main_flow_state["consecutive_failures"] + 1
            backoff = _main_flow_backoff_seconds(fails, interval, severe=severe)
            _main_flow_state["consecutive_failures"] = fails
            _main_flow_state["stale"] = True
            _main_flow_state["last_error"] = err
            _main_flow_state["last_attempt_mono"] = start_mono
            _main_flow_state["last_duration_s"] = round(dur, 2)
            _main_flow_state["last_backoff_s"] = backoff
            _main_flow_state["next_attempt_mono"] = time.monotonic() + backoff
            return _snapshot_main_flow_unlocked(), {
                "ok": False,
                "dur_s": round(dur, 2),
                "failures": fails,
                "backoff_s": backoff,
                "error": err,
            }
    finally:
        _main_flow_fetch_lock.release()


# ======================================================================
# Test helpers
# ======================================================================
def reset_state():
    """Clear in-memory state only (disk cache files are preserved)."""
    with _breadth_lock:
        _breadth_state["snapshot"] = None
        _breadth_state["last_attempt_mono"] = 0.0
    with _cache_lock:
        _turnover_state["last_result"] = None
        _fallback_mem.clear()
    with _main_flow_lock:
        _main_flow_state.clear()
        _main_flow_state.update(_default_main_flow_state())
    _HOLIDAY_CACHE["path"] = None
    _HOLIDAY_CACHE["mtime"] = None
    _HOLIDAY_CACHE["days"] = set()
