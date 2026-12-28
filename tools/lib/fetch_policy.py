"""Retry, backoff, circuit breaker, validation, and news normalization policies."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import re
import time
from typing import Any, Callable, Iterator, TypeVar
from urllib.parse import urlsplit

from tools.lib.title_clean import _unescape_text, clean_news_title

T = TypeVar("T")


class ScopedDict(dict):
    """Real ``dict`` subclass delegating to a ContextVar dict, keeping C storage synced.

    Outside fetch_run_scope() all callers share the fallback dict; inside each
    fetch_run_scope() context every actor gets its own isolated dict.
    Underlying dict storage is kept in sync with the active target so C-level
    consumers (``json.dumps``, ``dict.copy``) always see the active scope's entries.
    """

    def __init__(self, var_name: str) -> None:
        super().__init__()
        self._var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(var_name, default=None)
        self._fallback: dict[str, Any] = {}

    def _target(self) -> dict[str, Any]:
        cur = self._var.get()
        return self._fallback if cur is None else cur

    def _sync_storage(self) -> None:
        dict.clear(self)
        dict.update(self, self._target())

    def _push(self):
        token = self._var.set({})
        self._sync_storage()
        return token

    def _pop(self, token) -> None:
        self._var.reset(token)
        self._sync_storage()

    def __getitem__(self, key: Any) -> Any:
        return self._target()[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._target()[key] = value
        self._sync_storage()

    def __delitem__(self, key: Any) -> None:
        del self._target()[key]
        self._sync_storage()

    def __contains__(self, key: Any) -> bool:
        return key in self._target()

    def __iter__(self):
        return iter(self._target())

    def __len__(self) -> int:
        return len(self._target())

    def __repr__(self) -> str:
        return repr(dict(self._target().items()))

    def __eq__(self, other: Any) -> bool:
        return dict.__eq__(self._target(), other)

    def __ne__(self, other: Any) -> bool:
        return not self.__eq__(other)

    __hash__ = None  # type: ignore[assignment]

    def get(self, key: Any, default: Any = None) -> Any:
        return self._target().get(key, default)

    def keys(self):
        return dict.keys(self._target())

    def items(self):
        return dict.items(self._target())

    def values(self):
        return dict.values(self._target())

    def copy(self) -> dict[str, Any]:
        return dict(self._target())

    def clear(self) -> None:
        self._target().clear()
        self._sync_storage()

    def update(self, *args: Any, **kwargs: Any) -> None:
        self._target().update(*args, **kwargs)
        self._sync_storage()

    def pop(self, key: Any, *default: Any) -> Any:
        res = self._target().pop(key, *default)
        self._sync_storage()
        return res

    def popitem(self) -> tuple[Any, Any]:
        res = self._target().popitem()
        self._sync_storage()
        return res

    def setdefault(self, key: Any, default: Any = None) -> Any:
        res = self._target().setdefault(key, default)
        self._sync_storage()
        return res

_CAPTCHA_RE = re.compile(
    r"(?i)(captcha|recaptcha|hcaptcha|turnstile|cf-turnstile|cf-chl|"
    r"verify you are human|are you a robot|人机验证|验证您是人类|"
    r"验证码|安全验证|访问受限|风控|行为验证|滑块验证)"
)
_NON_RETRY_STATUS_RE = re.compile(r"\b(401|403|409)\b")
_RETRY_STATUS_RE = re.compile(r"\b(429|500|502|503|504)\b")
_NOISE_NEWS_RE = re.compile(r"(转发|扫码|免责声明|开户|加微信|点击关注|广告)")
_STRIP_BRACKETS_RE = re.compile(r"^[【\[]\s*([^】\]]+?)\s*[】\]]\s*")
_WS_RE = re.compile(r"\s+")

POLICY_KW = (
    "央行", "证监会", "国常会", "国务院", "发改委", "财政部", "工信部",
    "国资委", "交易所", "商务部", "金融监管", "银保监", "外汇局", "政策",
    "条例", "办法", "部署", "降准", "降息", "MLF", "LPR", "并购六条",
    "金融法", "草案", "三审", "成品油", "调价", "现场会",
)
MACRO_KW = (
    "CPI", "PPI", "PMI", "GDP", "社融", "M2", "进出口", "出口", "统计局",
    "海关", "BLS", "美联储", "FOMC", "非农", "通胀", "国债", "收益率", "汇率",
)
COMPANY_KW = (
    "公告", "回购", "增持", "减持", "中标", "签订", "订单", "三期临床",
    "临床", "业绩预告", "业绩快报", "分红", "停牌", "复牌", "收购", "重组",
    "备案", "H股", "招股", "配售",
)
# Official central-bank / ministry notices that must bucket into policy, before the
# generic individual-company "公告" rule can steal them.
OFFICIAL_NOTICE_RE = re.compile(r"(〔\d{4}〕|中国人民银行|澳门金管局|联合公告)")
# Private-issuer action verbs: when they appear in the TITLE, an individual company
# announcement is company news even if the title also name-drops 证监会 (e.g.
# "易点天下…获得证监会备案"), while official notices that START with a regulator stay policy.
COMPANY_ACTION_KW = (
    "回购", "备案", "增持", "减持", "中标", "签订", "订单", "业绩预告",
    "业绩快报", "停牌", "复牌", "股权激励", "招股", "配售",
    "参股公司", "子公司", "交割品牌", "获批",
)
# A listed-company flash item usually starts with a 2-6 char stock name + colon.
_LISTED_COMPANY_PREFIX_RE = re.compile(r"^[\u4e00-\u9fa5]{2,6}[：:]")
# Market digest / price round-ups are行情, never policy.
_MARKET_DIGEST_RE = re.compile(
    r"(稀土价格|价格维持|价格弱稳|每日债券市场要闻|要闻速递|行情汇总)")
_OFFICIAL_TITLE_PREFIXES = (
    "证监会", "中国人民银行", "央行", "财政部", "发改委", "商务部", "国务院",
    "银保监", "海关总署", "海关", "国家统计局", "统计局", "工信部", "国资委",
    "外汇局", "金融监管总局",
    # exchanges / healthcare / social-security regulators whose titles were
    # previously mis-bucketed into "company" because they start with e.g.
    # "关于…" and mention 公告/上市/回购.
    "上交所", "上海证券交易所", "深交所", "深圳证券交易所", "北交所", "北京证券交易所",
    "医保局", "国家医保局", "社保基金", "全国社保基金", "国家外汇管理局",
)

# --- finance-relevance gate -------------------------------------------------
# Professional financial / policy verticals: their rows are always kept (a
# whitelist prevents the keyword gate from ever false-killing genuine finance).
FINANCE_VERTICAL_SOURCES = frozenset({
    "财联社", "金十数据", "中国证券网", "中国证券报", "第一财经",
    "央行", "证监会", "财政部", "发改委", "统计局", "巨潮资讯",
    # item 128 finance verticals: dedicated financial-press feeds whose rows are
    # finance by default (still subject to HARD_NON_FINANCE / SOFT_AD filtering).
    "华尔街见闻", "每日经济新闻", "人民网财经",
})

# Broad general-purpose feeds (portals + TV news + WeChat-style push feeds).
# Their rows only survive when they contain a finance keyword below. 东方财富 /
# 新浪财经 / 同花顺 are market portals whose *flash* feeds also carry social
# fluff, so they are gated too; their company filings are exempted separately via
# the ``_force_cat`` marker in tools/fetch.py.
GENERIC_NEWS_SOURCES = frozenset({
    "澎湃新闻", "央视新闻联播", "央视快评", "央视", "新华网", "人民网",
    "中国新闻网", "环球网", "观察者网", "界面新闻", "东方财富", "新浪财经",
    "同花顺", "新浪", "网易", "搜狐", "腾讯新闻", "凤凰网",
})

# Substrings that mark a row as finance / macro relevant.  Compound market words
# (涨停/上涨/……) are used instead of bare 涨/跌 so social words like "黄瓜涨价"
# are not accidentally kept.
FINANCE_KW = (
    # securities / market
    "证券", "股票", "A股", "港股", "美股", "指数", "板块", "题材", "概念股",
    "涨停", "跌停", "上涨", "下跌", "涨幅", "跌幅", "大涨", "大跌", "拉升",
    "走弱", "走高", "走低", "异动", "主力", "成交额", "成交量", "成交", "换手",
    "北向", "沪股通", "深股通", "融资", "融券", "打新", "两融", "宽基", "ETF",
    # fundamentals / corporate actions
    "营收", "净利", "利润", "业绩", "财报", "年报", "季报", "中报", "预告",
    "IPO", "上市", "退市", "并购", "重组", "减持", "增持", "回购", "分红",
    "定增", "增发", "配股", "股权", "质押", "商誉", "市值", "估值", "中标",
    "合同", "订单", "扩产", "减产", "产能", "供货", "客户", "毛利",
    # money / banking / policy
    "社融", "信贷", "贷款", "货币", "银行", "保险", "券商", "基金", "债",
    "利率", "汇率", "降准", "降息", "加息", "央行", "财政", "税收", "监管",
    "证监会", "银保监", "金融监管", "外汇", "逆回购", "MLF", "LPR", "流动性",
    "存款", "准备金", "专项资金", "国债", "地方债",
    # property
    "楼市", "房地产", "房贷", "住房", "土拍", "拿地", "房企", "公积金",
    "现房销售", "保障房", "城市更新",
    # trade / macro
    "关税", "贸易", "进出口", "出口", "进口", "经济", "GDP", "CPI", "PPI",
    "PMI", "工业", "制造业", "消费", "零售", "投资", "供需", "库存", "大宗",
    "原油", "黄金", "白银", "铜", "铝", "钢", "煤", "锂", "芯片", "半导体",
    "新能源", "光伏", "汽车", "医药", "创新药", "临床", "白酒", "电价", "油价",
    "天然气", "期货", "主力合约", "现货", "涨停板",
    # macro / industrial-policy connectors that must not be false-killed
    "经贸", "磋商", "服务业", "数据要素", "扩能提质", "以旧换新", "稳增长",
    "逆周期", "产业链", "供应链", "对外开放", "专项债",
)


# Hard non-finance markers: social / political / disaster / war / party-building /
# self-media soft-ads. Applied even to whitelisted verticals so a whitelist source
# cannot leak a clearly non-finance row; a strong FINANCE_KW hit overrides the block.
NON_FINANCE_BLOCK = (
    "服刑", "捐血", "干细胞", "押解", "济公", "文化人物", "追忆", "渔船", "翻扣",
    "树兰医院", "误导患者", "遇难", "失联", "走失", "判决", "刑拘", "被捕",
    # disaster
    "地震", "台风", "洪灾", "火灾", "爆炸", "救援", "遇险", "坍塌",
    # war / geopolitics
    "泽连斯基", "和平计划", "俄乌", "换俘", "停火", "军事计划", "军演", "空袭",
    "导弹", "加沙", "以色列", "伊朗", "朝鲜", "也门", "战事", "冲突升级",
    # diplomacy / party-building / internal governance
    "使馆", "安全提醒", "外交部", "全球治理", "G20", "党建", "党员", "政治引领",
    "过紧日子", "领导干部", "违纪违法", "开除党籍", "老干部", "巡视", "换届",
    "国务院新闻办", "见面会", "总统会见", "会见以",
    # self-media soft ads / empty titles
    "点击查看", "扫码关注", "开户福利", "免责声明",
    # military / diplomacy / weather / science soft-ads (gemini recheck M3)
    "湄公河", "联合巡逻执法", "国防大臣", "寒潮", "供暖", "数据泄露",
    "抗衰", "科普", "细胞治疗", "基因检测", "创业故事", "创刊", "特刊",
    "网络攻击",
)

# Internal party/administrative-governance markers that are always non-finance,
# even when the text also contains a weak finance connector like 财政部/监管.
HARD_NON_FINANCE = (
    "政治引领", "过紧日子", "党建", "党员", "违纪违法", "开除党籍", "老干部",
    "巡视", "换届", "领导干部会议", "严重违纪",
    # publisher anniversary / column soft content (never a market fact)
    "创刊", "特刊", "创业故事",
)

# Self-media columns that are never news, even when they mention a market word.
SOFT_AD_MARKERS = ("盘中宝", "今日投资舆情热点")


def is_finance_relevant(title: str, raw: str = "", source: str = "",
                        *, keep_sources: frozenset[str] | set[str] | None = None) -> bool:
    """Return True when a news row belongs in a finance/macro daily.

    * A row carrying a hard NON_FINANCE_BLOCK marker is dropped unless it also hits
      a strong finance keyword (so ``财政部 … 政治引翠`` is dropped but
      ``中美经贸磋商`` survives).
    * Whitelisted vertical sources (``FINANCE_VERTICAL_SOURCES``) are kept after that.
    * Every other source is kept only when the title/raw contains ``FINANCE_KW``.
    """
    src = _WS_RE.sub("", str(source or ""))
    keep = FINANCE_VERTICAL_SOURCES if keep_sources is None else frozenset(keep_sources)
    title_s = str(title or "")
    if any(s in title_s for s in SOFT_AD_MARKERS):
        return False
    if any(h in title_s for h in HARD_NON_FINANCE):
        return False
    strong_fin = any(k in title_s for k in FINANCE_KW)
    if any(b in title_s for b in NON_FINANCE_BLOCK) and not strong_fin:
        return False
    if src in keep:
        return True
    blob = f"{title_s} {str(raw or '')[:200]}"
    return any(k in blob for k in FINANCE_KW)



class NonRetryableError(RuntimeError):
    """Error that must degrade immediately without retry."""


class CaptchaError(NonRetryableError):
    """Raised when anti-bot/captcha/block page is detected."""


class RetryableError(RuntimeError):
    """Transient network/5xx/429 error eligible for bounded retry."""


class EmptyDataError(NonRetryableError):
    """Raised when upstream returns an empty dataset."""


def is_captcha_or_block(text: str) -> bool:
    return bool(_CAPTCHA_RE.search(text or ""))


def classify_exception(exc: Exception) -> str:
    """Return 'captcha', 'non_retryable', or 'retryable'."""
    if isinstance(exc, CaptchaError):
        return "captcha"
    if isinstance(exc, NonRetryableError):
        return "non_retryable"
    if isinstance(exc, (RetryableError, TimeoutError, ConnectionError)):
        return "retryable"
    msg = str(exc)
    if is_captcha_or_block(msg):
        return "captcha"
    if _NON_RETRY_STATUS_RE.search(msg):
        return "non_retryable"
    if _RETRY_STATUS_RE.search(msg):
        return "retryable"
    lowered = msg.lower()
    if any(k in lowered for k in ("timed out", "timeout", "connection reset", "connection aborted", "remote disconnected", "temporarily unavailable")):
        return "retryable"
    return "non_retryable"


class ProviderCircuitBreaker:
    """Per-run circuit breaker: trip on N consecutive failures or 1 block/captcha."""

    def __init__(self, failure_threshold: int = 3) -> None:
        self.failure_threshold = failure_threshold
        self._failures: dict[str, int] = {}
        self._open_reasons: dict[str, str] = {}

    def is_open(self, provider: str) -> bool:
        return provider in self._open_reasons

    def reason(self, provider: str) -> str:
        return self._open_reasons.get(provider, "")

    def record_success(self, provider: str) -> None:
        self._failures[provider] = 0

    def record_failure(self, provider: str, reason: str, *, trip_immediately: bool = False) -> None:
        count = self._failures.get(provider, 0) + 1
        self._failures[provider] = count
        if trip_immediately or count >= self.failure_threshold:
            self._open_reasons[provider] = reason


# Per-context Eastmoney host circuit breaker state. ContextVars isolate
# concurrent runs/threads so one run's block/reset never leaks into another.
# Stored as a copy-on-write dict {canonical_host: reason} so contextvars
# isolation (threads and copy_context) holds without in-place mutation.
_PUSH2_BLOCKS: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "push2_blocks", default=None
)
_PUSH2_STATUS_RE = re.compile(r"\b(403|429)\b|\b10054\b")
_PUSH2_POS_RE = re.compile(
    r"(?i)\b(?:row|line|col|column|pos|position|byte|char(?:acter)?|index|id)\s*(?:[:=#]\s*|\s+)(?:index\s+)?\d+\b"
)
_PUSH2_BLOCKED_RE = re.compile(r"(?<!un)\bblocked\b", re.I)
_PUSH2_NEG_BLOCKED_RE = re.compile(r"(?i)\b(?:not|never|isn't|is not|wasn't|no longer)\s+(?:\w+\s+){0,2}blocked\b")
_PUSH2_RESET_RE = re.compile(
    r"(?i)(connection\s*reset|reset\s+by\s+peer|\beconnreset\b|remote\s+host\s+reset|"
    r"eastmoney\.com\s+reset|远程主机强迫关闭|连接被重置|连接已重置|连接重置)"
)
_PUSH2_BLOCK_EXC_NAMES = frozenset({
    "ConnectionError", "RemoteDisconnected", "ConnectionResetError", "ConnectionAbortedError",
})
_PUSH2_BLOCK_MARKERS = (
    "remote disconnected",
    "remotedisconnected",
    "connectionreseterror",
    "remote end closed connection",
    "connection reset",
    "connection aborted",
    "timed out",
    "timeout",
    "too many requests",
    "rate limit",
    "限流",
    "断开",
    "访问受限",
    "风控",
    "forbidden",
)


def _host_key_from_hostname(hostname: str) -> str | None:
    host = hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    if host == "push2his" or host.startswith("push2his."):
        return "push2his"
    if host == "push2ex" or host.startswith("push2ex."):
        return "push2ex"
    if host == "push2" or host.startswith("push2."):
        return "push2"
    if host == "datacenter" or host.startswith("datacenter.") or host.startswith("datacenter-"):
        return "datacenter"
    return None


def em_host_for_url(url_or_host: str) -> str | None:
    """Map an Eastmoney URL or hostname to its canonical breaker host key."""
    raw = str(url_or_host or "").strip()
    if not raw:
        return None
    lowered = raw.lower()
    if "://" in lowered:
        try:
            hostname = urlsplit(lowered).hostname or ""
        except ValueError:
            return None
    else:
        hostname = lowered
    hostname = hostname.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    return _host_key_from_hostname(hostname)


def _canon_host(host: str | None) -> str:
    if host is None:
        return "push2"
    text = str(host).strip()
    if not text:
        return "push2"
    mapped = em_host_for_url(text)
    return mapped if mapped is not None else text


def _push2_blocks() -> dict[str, str]:
    return _PUSH2_BLOCKS.get() or {}


def reset_push2_blocked(host: str | None = None) -> None:
    """Clear one host (or all hosts when host is None) in the current context."""
    current = _push2_blocks()
    if host is None:
        if current:
            _PUSH2_BLOCKS.set({})
        return
    key = _canon_host(host)
    if key in current:
        updated = dict(current)
        updated.pop(key, None)
        _PUSH2_BLOCKS.set(updated)


def reset_push2_breaker() -> None:
    """Clear every Eastmoney host breaker in the current context."""
    _PUSH2_BLOCKS.set({})


@contextlib.contextmanager
def push2_breaker_scope() -> Iterator[None]:
    """Isolate breaker state for a fetch run; restore prior per-host state on exit."""
    token = _PUSH2_BLOCKS.set({})
    try:
        yield
    finally:
        _PUSH2_BLOCKS.reset(token)


def is_push2_blocked(host: str = "push2") -> bool:
    """Return True if the given Eastmoney host was marked blocked in this context."""
    return _canon_host(host) in _push2_blocks()


def push2_blocked_reason(host: str = "push2") -> str:
    """Return the first reason recorded for the given host in this context."""
    return _push2_blocks().get(_canon_host(host), "")


def mark_push2_blocked(reason: str, host: str = "push2") -> None:
    """Trip the given host breaker for this context (keeps the first reason)."""
    key = _canon_host(host)
    current = _push2_blocks()
    if key in current:
        return
    text = str(reason or "push2 blocked")[:200]
    updated = dict(current)
    updated[key] = text
    _PUSH2_BLOCKS.set(updated)


def is_push2_block_error(exc: Exception | str) -> bool:
    """Return True for push2/push2his throttle, disconnect, timeout, 403/429, or block errors.

    Numeric status codes require word boundaries and ignore row/line/col/id/pos
    prefixes (no match on row 429, line 403, id=14032 or port 54290); ``blocked``
    excludes ``unblocked`` and negated ``not blocked``.
    """
    if isinstance(exc, (CaptchaError, TimeoutError, ConnectionError)):
        return True
    if _PUSH2_BLOCK_EXC_NAMES.intersection(cls.__name__ for cls in type(exc).__mro__):
        return True
    if isinstance(exc, Exception):
        reason = getattr(exc, "reason", None)
        if reason is not None and reason is not exc and is_push2_block_error(reason):
            return True
    msg = str(exc)
    text = _PUSH2_NEG_BLOCKED_RE.sub(" ", msg)
    if _PUSH2_BLOCKED_RE.search(text):
        return True
    if _PUSH2_STATUS_RE.search(_PUSH2_POS_RE.sub(" ", text)) or _PUSH2_RESET_RE.search(text):
        return True
    if is_captcha_or_block(msg):
        return True
    lowered = msg.lower()
    return any(m in lowered for m in _PUSH2_BLOCK_MARKERS)


def call_with_retry(
    provider: str,
    fn: Callable[[], T],
    *,
    retries: int = 2,
    backoff: tuple[float, ...] = (0.8, 2.4),
    breaker: ProviderCircuitBreaker | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[T, int, int]:
    """Execute fn with bounded retries and circuit breaker. Returns (result, attempts, latency_ms)."""
    if breaker and breaker.is_open(provider):
        raise NonRetryableError(f"circuit_open:{provider}:{breaker.reason(provider)}")

    start = time.monotonic()
    last_exc: Exception | None = None
    max_attempts = max(1, 1 + retries)

    for attempt in range(1, max_attempts + 1):
        try:
            result = fn()
            if breaker:
                breaker.record_success(provider)
            latency_ms = int((time.monotonic() - start) * 1000)
            return result, attempt, latency_ms
        except Exception as exc:
            last_exc = exc
            kind = classify_exception(exc)
            if kind == "captcha":
                if breaker:
                    breaker.record_failure(provider, f"captcha_or_block:{exc}", trip_immediately=True)
                raise CaptchaError(f"{provider} blocked/captcha: {exc}") from exc
            if kind == "non_retryable" or attempt >= max_attempts:
                if breaker:
                    breaker.record_failure(provider, f"{type(exc).__name__}:{exc}")
                raise
            delay = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0.0
            if delay > 0:
                sleep_fn(delay)

    assert last_exc is not None
    raise last_exc


def validate_index_row(row: dict[str, Any]) -> bool:
    """Validate a normalized A-share or global index record."""
    try:
        value = row.get("value")
        chg_pct = row.get("chg_pct")
        prev_close = row.get("prev_close")
        if value is None or float(value) <= 0:
            return False
        if chg_pct is not None and not (-25.0 <= float(chg_pct) <= 25.0):
            return False
        if prev_close is not None and float(prev_close) > 0 and chg_pct is not None:
            expected = (float(value) / float(prev_close) - 1.0) * 100.0
            if abs(float(chg_pct) - expected) > 0.15:
                return False
        return True
    except (TypeError, ValueError):
        return False


def normalize_title(title: str) -> str:
    text = (title or "").replace("\u3000", " ").strip()
    text = _WS_RE.sub(" ", text)
    text = _STRIP_BRACKETS_RE.sub("", text).strip()
    if len(text) > 120:
        text = text[:120]
    return text


def classify_news(title: str, raw: str = "") -> str:
    title_s = str(title or "")
    # 行情/汇总 round-ups belong in flash, never policy (e.g. 包头稀交所稀土价格).
    if _MARKET_DIGEST_RE.search(title_s):
        return "flash"
    # Anything that starts with a regulator/exchange prefix is a policy/notice row,
    # ahead of the generic company "公告" rule (e.g. "上交所：关于…停牌的公告").
    if title_s.startswith(_OFFICIAL_TITLE_PREFIXES):
        return "policy"
    # A stock-name-prefixed listed-company flash ("伟明环保：参股公司…") is company,
    # even though it also mentions 上期所/注册.  Official regulator prefixes stay policy.
    if (_LISTED_COMPANY_PREFIX_RE.match(title_s)
            and not title_s.startswith(_OFFICIAL_TITLE_PREFIXES)
            and not OFFICIAL_NOTICE_RE.search(title_s)):
        return "company"
    # Individual-issuer action in the title → company, ahead of a generic 证监会 mention.
    if any(k in title_s for k in COMPANY_ACTION_KW) and not title_s.startswith(_OFFICIAL_TITLE_PREFIXES):
        return "company"
    blob = f"{title} {raw[:120]}"
    # Official central-bank / ministry notices are policy, even though they contain
    # "公告"; individual-company filings (回购/备案/H股) fall through to company.
    if OFFICIAL_NOTICE_RE.search(blob):
        return "policy"
    if any(k in blob for k in POLICY_KW):
        return "policy"
    if any(k in blob for k in MACRO_KW):
        return "macro"
    if any(k in blob for k in COMPANY_KW):
        return "company"
    return "flash"


def dedupe_and_clean_news(items: list[dict[str, Any]], max_items: int = 300) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate by normalized title + minute and drop noisy short rows."""
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in items:
        raw_val = str(item.get("raw", "") or "")
        title = normalize_title(clean_news_title(str(item.get("title", "")), raw=raw_val, source=item.get("source")))
        if re.match(r"^专题[·•]", title):
            dropped += 1
            continue
        if len(title) < 8 or _NOISE_NEWS_RE.search(title):
            dropped += 1
            continue
        published_at = str(item.get("published_at", ""))
        minute_key = published_at[:16]
        # Announcements share a date-only minute (00:00) and often a generic title, so include
        # code + url in the key to keep distinct company filings instead of collapsing them.
        # Timed news dedupes by cleaned title alone, so the same story picked up by two
        # feeds at slightly different minutes (e.g. 澎湃 "推荐…" vs 财联社) collapses to one.
        # Curated announcements (code / _force_cat marker) legitimately share a
        # date-only minute and a generic title; keep code+url to separate filings.
        # All other news dedupes by cleaned title alone so a story carried at
        # different times by different feeds (澎湃 00:00 vs 财联社 16:18) collapses.
        is_announcement = bool(item.get("code") or item.get("_force_cat"))
        if is_announcement:
            # Dedupe filings across exchanges/feeds.  The same announcement shows up
            # from 巨潮/东财/北交所/深交所 with different file URLs but the same stock
            # code and title, so key on (code + title with exchange/company prefixes
            # stripped) — i.e. by announcement identity rather than raw URL.  Rows with
            # no code fall back to url/ann_id + date-only minute.
            code = str(item.get("code") or "").strip()
            if code:
                t = re.sub(r"^\[[^\]]{1,8}\]\s*", "", title)
                t = re.sub(r"^[\u4e00-\u9fa5A-Za-z0-9*]{2,14}[：:]\s*", "", t) or t
                dedupe_key = hashlib.sha1(f"ann|{code}|{t}".encode("utf-8")).hexdigest()
            else:
                disc = f"{item.get('url') or ''}|{item.get('ann_id') or ''}"
                dedupe_key = hashlib.sha1(f"{title}|{minute_key}|{disc}".encode("utf-8")).hexdigest()
        else:
            dedupe_key = hashlib.sha1(title.encode("utf-8")).hexdigest()
        if dedupe_key in seen:
            dropped += 1
            continue
        seen.add(dedupe_key)
        clean = dict(item)
        clean["title"] = title
        clean["id"] = f"n_{dedupe_key[:10]}"
        if raw_val:
            # Bake display-safe raw text in too, so no HTML entities / comment
            # fragments survive into the report/embedded JSON.
            raw_clean = _unescape_text(raw_val)
            raw_clean = re.sub(r"(?:-{2,}>\s*)+", " ", raw_clean)
            raw_clean = raw_clean.replace("<!--", " ").replace("-->", " ")
            clean["raw"] = raw_clean[:400]
        if clean.get("note"):
            clean["note"] = _unescape_text(str(clean["note"]))
        kept.append(clean)
        if len(kept) >= max_items:
            break
    return kept, dropped


def match_watchlist_tags(text: str, watchlist_cfg: dict[str, Any]) -> list[str]:
    sectors = list(watchlist_cfg.get("sectors") or [])
    alias_map = watchlist_cfg.get("alias") or {}
    matched: list[str] = []
    for sector in sectors:
        if sector in text:
            matched.append(sector)
            continue
        for alias in alias_map.get(sector) or []:
            if alias and alias in text:
                matched.append(sector)
                break
    return matched
