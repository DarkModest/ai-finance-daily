#!/usr/bin/env python3
"""REFERENCE ONLY — NOT auto-deployed. Diff against VPS /home/findaily/quote/app.py before applying after #168 merges.

AI财经日报 实时行情转发服务（纯标准库，无第三方依赖）参考改版。

在原 quote.service（开闭市门控 + 5 指数 + watch 股票批量行情）基础上接入
quote_adapter：
  * /quote 新增 breadth（11 键固定契约）与 turnover（今日累计/昨日同期/昨日全天）
  * 开市时单次批量拉取行情（新浪主、腾讯备），新浪同一批响应里的
    sh000001/sz399001 成交额直接传给 quote_adapter.get_turnover，避免重复请求
  * 闭市/午休/周末/节假日零上游请求，只复用内存里的最后快照
  * 开->闭切换时用已抓到的最后成交额把当日 full_day 快照落盘一次（不再请求上游）

部署前务必与线上 /home/findaily/quote/app.py 做 diff（线上可能已在
2026-12-25 之后加入 sh000680 / 其它字段）。本文件只作 review 参考，不会被
自动部署。
"""
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from . import quote_adapter
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import quote_adapter

# ---------- 配置 ----------
INTERVAL = int(os.environ.get("INTERVAL", "60"))
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "8"))
HOST = os.environ.get("QUOTE_HOST", "127.0.0.1")
PORT = int(os.environ.get("QUOTE_PORT", "8791"))
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WATCH_FILE = os.environ.get("WATCH_FILE", os.path.join(_BASE_DIR, "watch.json"))
HOLIDAY_FILE = os.environ.get("HOLIDAY_FILE", os.path.join(_BASE_DIR, "holidays.json"))
TZ = ZoneInfo("Asia/Shanghai")

_FORCE_RAW = os.environ.get("FORCE_MARKET", "auto").strip().lower()
FORCE_MARKET = _FORCE_RAW if _FORCE_RAW in ("auto", "closed", "open") else "auto"
FORCE_MARKET_FILE = os.environ.get("FORCE_MARKET_FILE", "").strip()

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 展示用 5 大指数（与当前仓库 A_SHARE_INDICES 一致；线上旧版可能是 sz399001，
# 部署前请 diff）。sz399001 仍保留在抓取代码里供沪深成交额合计使用。
INDEX_LIST = [
    ("sh000001", "上证指数"),
    ("sh000680", "科创综指"),
    ("sz399006", "创业板指"),
    ("sh000688", "科创50"),
    ("bj899050", "北证50"),
]
# 成交额需要 sh000001 + sz399001 两个新浪代码，同批抓取，避免额外请求
TURNOVER_INDEX_CODES = ["sh000001", "sz399001"]


# ---------- 全局快照 ----------
_lock = threading.Lock()
_main_flow_wake = threading.Event()


def _default_state():
    return {
        "ts": 0,
        "items": [],
        "src": None,
        "stale": True,
        "last_ok_ts": 0,
        "last_error": "not fetched yet",
        "market_open": False,
        "session": "closed",
        "breadth": quote_adapter.empty_breadth(),
        "turnover": quote_adapter.empty_turnover(),
        "last_amount": None,
        "prev_open": None,
    }


_state = _default_state()


def reset_state():
    """Test helper: reset in-memory snapshot state."""
    global _state
    with _lock:
        _state = _default_state()


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


# ---------- 节假日 ----------
def load_holidays(path):
    """加载休市日集合（"YYYY-MM-DD" 字符串）。支持扁平列表或 {"years":{...}} 结构。"""
    return quote_adapter.load_holidays(path)


HOLIDAYS = load_holidays(HOLIDAY_FILE)


# ---------- 开闭市判断 ----------
def _hhmm(h, m):
    return h * 60 + m


def market_status(dt):
    """按 Asia/Shanghai 判断 A 股开市状态（纯函数，委托 quote_adapter）。"""
    return quote_adapter.market_status(dt, holidays=HOLIDAYS)


def current_force_mode():
    """当前生效的强制模式：优先 FORCE_MARKET_FILE 内容，其次启动时的 FORCE_MARKET。"""
    if FORCE_MARKET_FILE:
        try:
            with open(FORCE_MARKET_FILE, "r", encoding="utf-8") as f:
                m = f.read().strip().lower()
            if m in ("auto", "closed", "open"):
                return m
        except FileNotFoundError:
            pass
        except Exception:
            pass
    return FORCE_MARKET


def resolve_status(dt):
    """在 market_status 基础上应用 FORCE_MARKET 测试开关。"""
    opn, session = market_status(dt)
    mode = current_force_mode()
    if mode == "closed":
        return False, "closed"
    if mode == "open":
        return True, session
    return opn, session


# ---------- watch.json ----------
def load_watch():
    """返回 Sina 代码列表（去重、排除与指数重复的）。"""
    codes = []
    try:
        with open(WATCH_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as e:
        log("WARN watch.json 解析失败: %s" % e)
        return []
    if isinstance(data, dict):
        raw = data.get("stocks", [])
    elif isinstance(data, list):
        raw = data
    else:
        raw = []
    for it in raw:
        if isinstance(it, dict):
            it = it.get("code", "")
        code = to_sina(str(it))
        if code and code not in codes:
            codes.append(code)
    return codes


def to_sina(code):
    c = code.strip().lower().replace(".", "")
    if not c:
        return ""
    if c[:2] in ("sh", "sz", "bj"):
        return c
    if c.isdigit() and len(c) == 6:
        h = c[0]
        if h in ("6", "9", "5"):
            return "sh" + c
        if h in ("0", "3", "1", "2"):
            return "sz" + c
        if h in ("4", "8"):
            return "bj" + c
        return "sh" + c
    return ""


# ---------- 上游抓取 ----------
def http_get(url, headers, timeout):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _with_retry(fn, retries=1):
    last = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as e:
            last = e
            if attempt < retries:
                time.sleep(1)
    raise last


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_sina(payload, code):
    """解析单条 Sina payload。返回 dict 或 None。"""
    f = payload.split(",")
    if len(f) < 6:
        return None
    name = f[0].strip()
    try:
        prev = float(f[2])
        cur = float(f[3])
    except (ValueError, IndexError):
        return None
    date = ""
    tm = ""
    for i, x in enumerate(f):
        if DATE_RE.match(x.strip()):
            date = x.strip()
            if i + 1 < len(f):
                tm = f[i + 1].strip()
            break
    if cur <= 0:  # 未开盘/停牌，退化为昨收
        cur = prev
    chg = cur - prev
    pct = (chg / prev * 100.0) if prev else 0.0
    return {
        "code": code[2:] if code[:2] in ("sh", "sz", "bj") else code,
        "name": name,
        "price": round(cur, 2),
        "chg": round(chg, 2),
        "pct": round(pct, 2),
        "prev": round(prev, 2),
        "time": tm,
    }


def fetch_sina(codes):
    """批量抓取新浪行情，同时返回 sh000001/sz399001 的成交额字段（元）。"""
    url = "https://hq.sinajs.cn/list=" + ",".join(codes)
    headers = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn"}
    raw = _with_retry(lambda: http_get(url, headers, TIMEOUT))
    text = raw.decode("gbk", errors="replace")
    items = []
    by_code = {}
    amounts = {}
    for line in text.splitlines():
        m = re.search(r'hq_str_([a-z]{2}\d+)="([^"]*)"', line)
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        if not payload.strip():
            continue
        item = parse_sina(payload, code)
        if item:
            by_code[code] = item
            fields = payload.split(",")
            if len(fields) > 9:
                try:
                    amount = float(fields[9])
                    if math.isfinite(amount) and amount >= 0:
                        amounts[code] = amount
                except (TypeError, ValueError):
                    pass
    for c in codes:
        if c in by_code:
            items.append(by_code[c])
    if not items:
        raise RuntimeError("sina 无有效数据")
    return items, amounts


def parse_tencent(payload, code):
    f = payload.split("~")
    if len(f) < 35:
        return None
    name = f[1].strip()
    try:
        cur = float(f[3])
        prev = float(f[4])
    except (ValueError, IndexError):
        return None
    ts = f[30].strip()  # YYYYMMDDHHMMSS
    tm = ""
    if len(ts) >= 14:
        tm = "%s:%s:%s" % (ts[8:10], ts[10:12], ts[12:14])
    if cur <= 0:
        cur = prev
    chg = cur - prev
    pct = (chg / prev * 100.0) if prev else 0.0
    return {
        "code": code[2:] if code[:2] in ("sh", "sz", "bj") else code,
        "name": name,
        "price": round(cur, 2),
        "chg": round(chg, 2),
        "pct": round(pct, 2),
        "prev": round(prev, 2),
        "time": tm,
    }


def fetch_tencent(codes):
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    headers = {"User-Agent": UA, "Referer": "https://gu.qq.com/"}
    raw = _with_retry(lambda: http_get(url, headers, TIMEOUT))
    text = raw.decode("gbk", errors="replace")
    by_code = {}
    for line in text.splitlines():
        m = re.search(r'v_([a-z]{2}\d+)="([^"]*)"', line)
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        item = parse_tencent(payload, code)
        if item:
            by_code[code] = item
    items = [by_code[c] for c in codes if c in by_code]
    if not items:
        raise RuntimeError("tencent 无有效数据")
    return items


def fetch_once(now=None):
    """抓取一轮，返回 (items, src, today_amount_yuan|None)。失败抛异常。"""
    watch = load_watch()
    codes = [c for c, _ in INDEX_LIST]
    for extra in TURNOVER_INDEX_CODES:
        if extra not in codes:
            codes.append(extra)
    for w in watch:
        if w not in codes:
            codes.append(w)
    # 主源 Sina（同批响应里带成交额字段），失败回退 Tencent
    try:
        items, amounts = fetch_sina(codes)
        today_amount = None
        sh_amt = amounts.get("sh000001")
        sz_amt = amounts.get("sz399001")
        if sh_amt is not None and sz_amt is not None and (sh_amt + sz_amt) > 0:
            today_amount = (sh_amt, sz_amt)
        return items, "sina", today_amount
    except Exception as e:
        log("WARN sina 失败: %s，回退 tencent" % e)
    items = fetch_tencent(codes)
    return items, "tencent", None


def _persist_close_snapshot(now_dt):
    """开->闭切换时用已抓到的最后成交额落盘 full_day 快照（不请求上游）。"""
    with _lock:
        last = _state.get("last_amount")
    if not isinstance(last, dict):
        return
    try:
        quote_adapter.record_turnover_point(
            last["date"],
            last["hhmm"],
            last["total"],
            sh_yuan=last.get("sh"),
            sz_yuan=last.get("sz"),
            full_day=(last["hhmm"] >= "15:00"),
            source="sina",
            now=now_dt,
        )
    except Exception as e:
        log("WARN 收盘快照持久化失败: %s" % e)


def _build_quote_payload():
    with _lock:
        payload = {
            "ts": _state["ts"],
            "interval": INTERVAL,
            "src": _state["src"] or "none",
            "stale": _state["stale"],
            "market_open": _state["market_open"],
            "session": _state["session"],
            "last_error": _state["last_error"],
            "items": list(_state["items"]),
            "breadth": dict(_state["breadth"]) if isinstance(_state["breadth"], dict) else _state["breadth"],
            "turnover": dict(_state["turnover"]) if isinstance(_state["turnover"], dict) else _state["turnover"],
        }
    payload["main_flow"] = quote_adapter.get_main_flow()
    return payload


def poll_once(now=None):
    """执行一轮刷新并返回当前 /quote 负载（测试可直接注入北京时间）。"""
    now_dt = now if now is not None else datetime.now(TZ)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=TZ)
    else:
        now_dt = now_dt.astimezone(TZ)

    opn, session = resolve_status(now_dt)
    with _lock:
        prev_open = _state.get("prev_open")
        _state["market_open"] = opn
        _state["session"] = session

    if not opn:
        # 闭市：零上游请求，仅复用内存快照；开->闭切换时落盘一次收盘快照
        if prev_open is True:
            _persist_close_snapshot(now_dt)
        with _lock:
            _state["prev_open"] = False
        return _build_quote_payload()

    if prev_open is False:
        _main_flow_wake.set()

    ts = int(now_dt.timestamp())
    errors = []
    items = None
    src = None
    today_amount = None
    quote_ok = False
    try:
        items, src, today_amount = fetch_once(now_dt)
        quote_ok = True
    except Exception as e:
        errors.append("quote %s: %s" % (type(e).__name__, e))
        log("ERROR 抓取失败: %s: %s" % (type(e).__name__, e))

    breadth = None
    try:
        breadth = quote_adapter.get_breadth(now=now_dt, market_open=True)
    except Exception as e:
        errors.append("breadth %s: %s" % (type(e).__name__, e))

    turnover = None
    try:
        turnover = quote_adapter.get_turnover(
            now=now_dt, today_amount_yuan=today_amount, market_open=True
        )
    except Exception as e:
        errors.append("turnover %s: %s" % (type(e).__name__, e))

    with _lock:
        if quote_ok:
            _state.update({
                "ts": ts,
                "items": items,
                "src": src,
                "stale": False,
                "last_ok_ts": ts,
                "last_error": None,
            })
        else:
            _state["stale"] = True
            _state["last_error"] = errors[0] if errors else "fetch failed"
        if breadth is not None:
            _state["breadth"] = breadth
        if turnover is not None:
            _state["turnover"] = turnover
        if today_amount is not None:
            _state["last_amount"] = {
                "date": now_dt.date().isoformat(),
                "hhmm": now_dt.strftime("%H:%M"),
                "sh": today_amount[0],
                "sz": today_amount[1],
                "total": today_amount[0] + today_amount[1],
            }
        if errors and quote_ok:
            _state["last_error"] = "; ".join(errors)
        _state["prev_open"] = True

    if quote_ok:
        log("OK src=%s items=%d ts=%d session=%s" % (src, len(items), ts, session))
    return _build_quote_payload()


def refresh_loop():
    while True:
        poll_once()
        time.sleep(INTERVAL)


def main_flow_poll_once(now=None):
    """单次检查并在开市且到期时刷新腾讯主力净流入（独立线程调用）。"""
    now_dt = now if now is not None else datetime.now(TZ)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=TZ)
    else:
        now_dt = now_dt.astimezone(TZ)
    opn, _ = resolve_status(now_dt)
    snap, event = quote_adapter.refresh_main_flow(now=now_dt, market_open=opn)
    if event is not None:
        if event["ok"]:
            log("MAIN_FLOW ok net=%.2f sh=%.2f sz=%.2f n=%d dur=%.2fs" % (
                event["main_net_yi"],
                event["sh_net_yi"] if event["sh_net_yi"] is not None else 0.0,
                event["sz_net_yi"] if event["sz_net_yi"] is not None else 0.0,
                event["stock_count"],
                event["dur_s"],
            ))
        else:
            log("WARN MAIN_FLOW fail #%d backoff=%ds dur=%.2fs: %s" % (
                event["failures"], event["backoff_s"], event["dur_s"], event["error"],
            ))
    return snap, opn


def main_flow_loop(stop_event=None):
    while stop_event is None or not stop_event.is_set():
        opn = False
        try:
            _, opn = main_flow_poll_once()
        except Exception as e:
            log("WARN MAIN_FLOW loop: %s: %s" % (type(e).__name__, e))
        if opn:
            delay = min(5.0, max(0.5, quote_adapter.main_flow_next_delay_s()))
        else:
            delay = 5.0
        _main_flow_wake.wait(timeout=delay)
        _main_flow_wake.clear()


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self, code, obj, head=False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS, HEAD")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._respond(204, {})

    def do_HEAD(self):
        self._route(head=True)

    def do_GET(self):
        self._route(head=False)

    def _route(self, head=False):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("/quote", ""):
            self._respond(200, _build_quote_payload(), head=head)
        elif path == "/healthz":
            with _lock:
                s = dict(_state)
            now = int(time.time())
            self._respond(200, {
                "ok": not s["stale"],
                "market_open": s["market_open"],
                "session": s["session"],
                "last_ok_ts": s["last_ok_ts"],
                "age_s": (now - s["last_ok_ts"]) if s["last_ok_ts"] else None,
                "src": s["src"] or "none",
                "stale": s["stale"],
                "items": len(s["items"]),
                "last_error": s["last_error"],
            }, head=head)
        else:
            self._respond(404, {"error": "not found", "hint": "GET /quote or /healthz"}, head=head)

    def log_message(self, fmt, *args):
        pass


# ---------- 自检 ----------
def selftest():
    print("FORCE_MARKET=%s  (selftest 仅测纯函数 market_status，忽略强制开关)" % FORCE_MARKET)
    print("节假日表: %s (共 %d 天)" % (HOLIDAY_FILE, len(HOLIDAYS)))
    print("-" * 64)
    cases = [
        ("2026-12-25 09:29", "周五 盘前"),
        ("2026-12-25 09:30", "周五 开盘"),
        ("2026-12-25 11:30", "周五 上午收盘边界"),
        ("2026-12-25 11:31", "周五 午休"),
        ("2026-12-25 12:59", "周五 午休末尾"),
        ("2026-12-25 13:00", "周五 下午开盘"),
        ("2026-12-25 15:00", "周五 收盘边界"),
        ("2026-12-25 15:01", "周五 盘后"),
        ("2026-12-26 10:00", "周六"),
        ("2026-01-01 10:00", "元旦 节假日"),
    ]
    for s, label in cases:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        opn, session = market_status(dt)
        print("%s  %-16s open=%-5s session=%s" % (s, label, opn, session))
    print("-" * 64)
    print("2026-12-25 weekday=%d (0=周一..4=周五,5=周六)" % datetime(2026, 12, 25).weekday())


def main():
    if "--selftest" in sys.argv:
        selftest()
        return

    opn0, sess0 = resolve_status(datetime.now(TZ))
    with _lock:
        _state["market_open"] = opn0
        _state["session"] = sess0

    log("quote service starting: %s:%d interval=%ds timeout=%ss tz=Asia/Shanghai force_market=%s holidays=%d cache=%s"
        % (HOST, PORT, INTERVAL, TIMEOUT, FORCE_MARKET, len(HOLIDAYS), quote_adapter.get_cache_dir()))
    t = threading.Thread(target=refresh_loop, name="refresh", daemon=True)
    t.start()
    t_mf = threading.Thread(target=main_flow_loop, name="main_flow", daemon=True)
    t_mf.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log("listening on http://%s:%d" % (HOST, PORT))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")


if __name__ == "__main__":
    main()
