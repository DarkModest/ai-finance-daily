"""A-share Chinese news / 快讯 / 政策 multi-source adapter.

Aggregates live Chinese financial news and policy releases from several
providers (akshare wrappers plus direct JSON/HTML endpoints), normalises every
row to one item shape, and reports per-source provenance.

Public API (imported by the fetch orchestrator):

    NEWS_SOURCES: list[tuple[str, Callable[[], list[dict]]]]
    collect_news(max_total: int = 300) -> tuple[list[dict], dict[str, dict]]

Item shape::

    {"title": str (>=6 chars), "source": str,
     "published_at": "%Y-%m-%dT%H:%M:%S+08:00",
     "time": "HH:MM", "url": str | None, "raw": str | None}

Design notes
------------
* One failing source never aborts the others: ``collect_news`` isolates every
  call in try/except and records a provenance entry.
* No login, no captcha, no anti-scrape bypass: a source that needs any of
  those is left out of ``NEWS_SOURCES`` and recorded as blocked in the verify
  doc.  Here we only ship sources proven to return live data anonymously.
* HTML list pages carry no clock time; those items use ``00:00`` and a real
  calendar date parsed from the href or the adjacent date cell.  If no real
  date can be parsed the row is dropped -- never stamped with today's date.
"""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urljoin

TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
_HEADERS = {"User-Agent": _UA}
_TIMEOUT = 8

_WS_RE = re.compile(r"\s+")
_BRACKET_TITLE_RE = re.compile(r"【(.+?)】")
_SENT_SPLIT_RE = re.compile(r"[。！？!?\n\r]")
_DATE8_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")
_TEXT_DATE_RE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")

# Navigation / footer noise seen on the government + broker list pages.
_SKIP_TEXT = ("备案", "许可证", "English", "客户端", "微博", "网站", "版权",
              "联系我们", "关于我们", "主办", "登录", "注册")


# --------------------------------------------------------------------------- #
# item helpers
# --------------------------------------------------------------------------- #
def _clean_title(text: str, fallback: str = "") -> str:
    text = _WS_RE.sub(" ", str(text or "")).strip().strip("【】").strip()
    if len(text) < 6 and fallback:
        text = _WS_RE.sub(" ", str(fallback or "")).strip().strip("【】").strip()
    return text


def _derive_title(raw_title: str | None, content: str | None) -> str:
    """Prefer an explicit title; else the 【...】 lead; else first sentence."""
    title = _clean_title(raw_title or "")
    if len(title) >= 6:
        return title
    body = _WS_RE.sub(" ", str(content or "")).strip()
    body = re.sub(r"^财联社.{0,12}?电[，,]", "", body).strip()
    m = _BRACKET_TITLE_RE.search(body)
    if m:
        cand = _clean_title(m.group(1))
        if len(cand) >= 6:
            return cand
    first = _SENT_SPLIT_RE.split(body, 1)[0].strip()
    return _clean_title(first[:80])


def _mk_item(title: str, source: str, dt: datetime, url: str | None,
             raw: str | None) -> dict | None:
    title = _clean_title(title)
    if len(title) < 6:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    else:
        dt = dt.astimezone(TZ)
    return {
        "title": title,
        "source": source,
        "published_at": dt.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "time": dt.strftime("%H:%M"),
        "url": url or None,
        "raw": (str(raw)[:400] or None) if raw else None,
    }


def _now() -> datetime:
    return datetime.now(TZ)


def _parse_dt(text: str | None, fallback: datetime | None = None) -> datetime:
    """Parse the handful of timestamp formats the sources use."""
    raw = str(text or "").strip()
    fallbacks = fallback or _now()
    if not raw:
        return fallbacks
    fmts = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
            "%Y/%m/%d %H:%M:%S", "%Y%m%d%H%M%S")
    for fmt in fmts:
        try:
            return datetime.strptime(raw[:19], fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return fallbacks


def _http_get_json(url: str, params: dict | None = None,
                   headers: dict | None = None) -> Any:
    import requests

    resp = requests.get(url, params=params, headers=headers or _HEADERS,
                        timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _http_get_text(url: str) -> str:
    import requests

    resp = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def _date_from_href(href: str) -> datetime | None:
    m = _DATE8_RE.search(href or "")
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            0, 0, 0, tzinfo=TZ)
        except ValueError:
            pass
    return None


def _date_from_text(text: str) -> datetime | None:
    """Parse a real YYYY-MM-DD / YYYY年M月D日 date from list-row text."""
    m = _TEXT_DATE_RE.search(text or "")
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            0, 0, 0, tzinfo=TZ)
        except ValueError:
            pass
    return None


# --------------------------------------------------------------------------- #
# source 1: 财联社电报 — direct, paged to raise volume
# --------------------------------------------------------------------------- #
def _cls_page(last_time: int) -> list[dict]:
    import hashlib
    from urllib.parse import urlencode

    url = "https://www.cls.cn/v1/roll/get_roll_list"
    params = {
        "app": "CailianpressWeb", "category": "", "last_time": last_time,
        "os": "web", "refresh_type": "1", "rn": "20", "sv": "8.4.6",
    }
    params["sign"] = hashlib.md5(
        hashlib.sha1(urlencode(params).encode("utf-8")).hexdigest().encode("utf-8")
    ).hexdigest()
    data = _http_get_json(url, params=params,
                          headers={"User-Agent": _UA,
                                   "Referer": "https://www.cls.cn/telegraph"})
    return (data.get("data") or {}).get("roll_data") or []


def fetch_cls() -> list[dict]:
    """Page back up to 6 pages (20 each) via last_time cursor + dedupe by id."""
    items: list[dict] = []
    seen_ids: set[str] = set()
    last_time = int(time.time())
    for _ in range(6):
        rows = _cls_page(last_time)
        if not rows:
            break
        ctimes: list[int] = []
        for row in rows:
            cid = str(row.get("id") or "")
            ctime = int(row.get("ctime") or 0)
            if ctime:
                ctimes.append(ctime)
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            dt = datetime.fromtimestamp(ctime, TZ) if ctime else _now()
            title = _derive_title(row.get("title"), row.get("content"))
            item = _mk_item(title, "财联社", dt,
                            row.get("shareurl") or row.get("assocArticleUrl"),
                            row.get("content"))
            if item:
                items.append(item)
        if not ctimes:
            break
        last_time = min(ctimes) - 1
        time.sleep(0.3)
    return items


# --------------------------------------------------------------------------- #
# source 2: 东方财富快讯 — akshare
# --------------------------------------------------------------------------- #
def fetch_em() -> list[dict]:
    import akshare as ak

    df = ak.stock_news_global_em()
    if df is None or getattr(df, "empty", True):
        return []
    items: list[dict] = []
    for _, r in df.head(200).iterrows():
        dt = _parse_dt(r.get("发布时间"))
        title = _derive_title(r.get("标题"), r.get("摘要"))
        item = _mk_item(title, "东方财富", dt, r.get("链接"), r.get("摘要"))
        if item:
            items.append(item)
    return items


# --------------------------------------------------------------------------- #
# source 3: 新浪财经 7x24 — direct zhibo JSON (100/page)
# --------------------------------------------------------------------------- #
def fetch_sina() -> list[dict]:
    data = _http_get_json(
        "https://zhibo.sina.com.cn/api/zhibo/feed",
        params={"page": "1", "page_size": "100", "zhibo_id": "152", "tag_id": "0"},
    )
    feed = (((data.get("result") or {}).get("data") or {}).get("feed") or {})
    rows = feed.get("list") or []
    items: list[dict] = []
    for row in rows:
        dt = _parse_dt(row.get("create_time"))
        rich = row.get("rich_text") or ""
        title = _derive_title(None, rich)
        item = _mk_item(title, "新浪财经", dt, row.get("docurl"), rich)
        if item:
            items.append(item)
    return items


# --------------------------------------------------------------------------- #
# source 4: 同花顺快讯 — akshare
# --------------------------------------------------------------------------- #
def fetch_ths() -> list[dict]:
    import akshare as ak

    df = ak.stock_news_global_ths()
    if df is None or getattr(df, "empty", True):
        return []
    items: list[dict] = []
    for _, r in df.head(80).iterrows():
        dt = _parse_dt(r.get("发布时间"))
        title = _derive_title(r.get("标题"), r.get("内容"))
        item = _mk_item(title, "同花顺", dt, r.get("链接"), r.get("内容"))
        if item:
            items.append(item)
    return items


# --------------------------------------------------------------------------- #
# source 5: 金十数据快讯 — direct flash API
# --------------------------------------------------------------------------- #
def fetch_jin10() -> list[dict]:
    data = _http_get_json(
        "https://flash-api.jin10.com/get_flash_list",
        params={"channel": "-8200", "vip": "1"},
        headers={"User-Agent": _UA, "x-app-id": "bVBF4FyRTn5NJF5n",
                 "x-version": "1.0.0"},
    )
    rows = data.get("data") or []
    items: list[dict] = []
    for row in rows:
        rid = str(row.get("id") or "")
        body = row.get("data") or {}
        dt = _parse_dt(rid[:14]) if len(rid) >= 14 else _now()
        title = _derive_title(body.get("title"), body.get("content"))
        url = body.get("source_link") or None
        item = _mk_item(title, "金十数据", dt, url, body.get("content"))
        if item:
            items.append(item)
    return items


# --------------------------------------------------------------------------- #
# source 6: 第一财经 — direct JSON
# --------------------------------------------------------------------------- #
def fetch_yicai() -> list[dict]:
    rows = _http_get_json(
        "https://www.yicai.com/api/ajax/getlistbycid?cid=48&page=1",
    )
    if not isinstance(rows, list):
        return []
    items: list[dict] = []
    for row in rows[:40]:
        dt = _parse_dt(row.get("CreateDate") or row.get("pubDate"))
        title = _derive_title(row.get("NewsTitle"), row.get("NewsNotes"))
        path = row.get("url") or row.get("NewsUrl") or ""
        url = urljoin("https://www.yicai.com/", path) if path else None
        item = _mk_item(title, "第一财经", dt, url, row.get("NewsNotes"))
        if item:
            items.append(item)
    return items


# --------------------------------------------------------------------------- #
# generic HTML list-page fetcher for policy / regulator sites
# --------------------------------------------------------------------------- #
def _fetch_html_list(url: str, source: str, include_sub: tuple[str, ...] = (),
                     skip_sub: tuple[str, ...] = (), base: str | None = None,
                     min_len: int = 8, limit: int = 40) -> list[dict]:
    html = _http_get_text(url)
    items: list[dict] = []
    seen: set[str] = set()
    root = base or url
    for m in re.finditer(
            r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        href, inner = m.group(1), m.group(2)
        text = _WS_RE.sub(" ", re.sub(r"<[^>]+>", "", inner)).strip()
        if len(text) < min_len:
            continue
        if any(w in text for w in _SKIP_TEXT):
            continue
        if include_sub and not any(s in href for s in include_sub):
            continue
        if skip_sub and any(s in href for s in skip_sub):
            continue
        full = urljoin(root, href)
        key = text[:60]
        if key in seen:
            continue
        # Real date only: href first, else the adjacent list-cell date.  A
        # missing date must never fall back to ``today`` (that forged 2021
        # CSRC archives as same-day policy news).  No date -> drop the row.
        dt = _date_from_href(href)
        if dt is None:
            seg = html[m.end():m.end() + 400]
            end_li = seg.find("</li>")
            if end_li != -1:
                seg = seg[:end_li]  # stay inside the same row, never borrow the next row's date
            dt = _date_from_text(seg)
        if dt is None:
            continue
        seen.add(key)
        item = _mk_item(text, source, dt, full, text)
        if item:
            items.append(item)
        if len(items) >= limit:
            break
    return items


def fetch_pbc() -> list[dict]:
    return _fetch_html_list(
        "http://www.pbc.gov.cn/goutongjiaoliu/113456/113469/index.html",
        "央行", include_sub=("/113469/",), limit=30,
        base="http://www.pbc.gov.cn")


def fetch_csrc() -> list[dict]:
    # The public ``common_list.shtml`` mirror is a frozen 2021 archive; keep only
    # rows whose real list-cell date is in the current year, else treat the source
    # as unavailable.  Never re-stamp an old item as today.
    items = _fetch_html_list(
        "http://www.csrc.gov.cn/csrc/c100028/common_list.shtml",
        "证监会", include_sub=("c100028",), limit=30,
        base="http://www.csrc.gov.cn")
    year = str(_now().year)
    return [it for it in items if str(it.get("published_at") or "")[:4] == year]


def fetch_mof() -> list[dict]:
    return _fetch_html_list(
        "http://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/",
        "财政部", include_sub=("t2026", "/202612/"), limit=30,
        base="http://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/")


def fetch_stats() -> list[dict]:
    return _fetch_html_list(
        "https://www.stats.gov.cn/sj/zxfb/", "统计局",
        include_sub=("t2026", "/2026"), limit=30,
        base="https://www.stats.gov.cn/sj/zxfb/")


def fetch_ndrc() -> list[dict]:
    return _fetch_html_list(
        "https://www.ndrc.gov.cn/xwdt/xwfb/", "发改委",
        include_sub=("t2026", "/2026"), limit=30,
        base="https://www.ndrc.gov.cn/xwdt/xwfb/")


def fetch_cnstock() -> list[dict]:
    return _fetch_html_list(
        "https://www.cnstock.com/", "中国证券网",
        include_sub=("/commonDetail/", "/topicDetail/"), limit=30)


def fetch_cs() -> list[dict]:
    return _fetch_html_list(
        "https://www.cs.com.cn/", "中国证券报",
        include_sub=("/detail_", "htmlInfo"), limit=30)


def fetch_thepaper() -> list[dict]:
    return _fetch_html_list(
        "https://www.thepaper.cn/", "澎湃新闻",
        include_sub=("/newsDetail",), limit=30)


# --------------------------------------------------------------------------- #
# source: 央视新闻联播 — akshare (falls back to yesterday when today empty)
# --------------------------------------------------------------------------- #
def fetch_cctv() -> list[dict]:
    import akshare as ak

    today = _now().date()
    for offset in (0, 1):
        d = today - timedelta(days=offset)
        try:
            df = ak.alternative_news_cctv(date=d.strftime("%Y%m%d"))
        except Exception:
            continue
        if df is None or getattr(df, "empty", True):
            continue
        items: list[dict] = []
        for _, r in df.iterrows():
            raw_date = str(r.get("date") or d.strftime("%Y%m%d"))
            dt = _parse_dt(raw_date + "190000", fallback=_now())
            title = _derive_title(r.get("title"), r.get("content"))
            # content is long; keep a trimmed slice as raw
            item = _mk_item(title, "央视新闻联播", dt, None,
                            str(r.get("content") or "")[:400])
            if item:
                items.append(item)
        if items:
            return items
    return []


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
NEWS_SOURCES: list[tuple[str, Callable[[], list[dict]]]] = [
    ("财联社", fetch_cls),
    ("东方财富", fetch_em),
    ("新浪财经", fetch_sina),
    ("同花顺", fetch_ths),
    ("金十数据", fetch_jin10),
    ("第一财经", fetch_yicai),
    ("澎湃新闻", fetch_thepaper),
    ("中国证券网", fetch_cnstock),
    ("中国证券报", fetch_cs),
    ("央行", fetch_pbc),
    ("证监会", fetch_csrc),
    ("财政部", fetch_mof),
    ("统计局", fetch_stats),
    ("发改委", fetch_ndrc),
    ("央视新闻联播", fetch_cctv),
]

_BLOCK_KW = ("captcha", "验证码", "403", "401", "forbidden", "login", "登录",
             "timeout", "timed out", "connection", "429", "too many",
             "remote disconnected", "rate limit", "proxy")


def _norm_title(title: str) -> str:
    text = _WS_RE.sub("", str(title or ""))
    text = re.sub(r"[，,。．.、；;：:！!？?（）()【】\[\]\"'“”‘’·\-—_]", "", text)
    return text[:80].lower()


def _classify_error(exc: Exception) -> tuple[str, str]:
    msg = str(exc) or type(exc).__name__
    low = msg.lower()
    if any(k in low for k in _BLOCK_KW):
        return "blocked", msg[:200]
    return "fallback", msg[:200]


def collect_news(max_total: int = 300) -> tuple[list[dict], dict[str, dict]]:
    """Gather every source, dedupe by normalised title, cap at max_total.

    Returns ``(items, provenance)``.  Each source is isolated: a failure is
    recorded in provenance and the rest continue.  Contributions are balanced
    per source (round-robin quota then fill) so one high-volume feed cannot
    starve the policy sources out of the final list.
    """
    provenance: dict[str, dict] = {}
    per_source: list[tuple[str, list[dict]]] = []

    for name, fn in NEWS_SOURCES:
        t0 = time.time()
        try:
            raw = fn() or []
        except Exception as exc:  # noqa: BLE001 - one source must not abort all
            status, reason = _classify_error(exc)
            provenance[name] = {
                "status": status, "count": 0, "reason": reason,
                "latency_ms": int((time.time() - t0) * 1000),
            }
            continue
        latency = int((time.time() - t0) * 1000)
        clean: list[dict] = []
        for it in raw:
            if isinstance(it, dict) and len(str(it.get("title") or "").strip()) >= 6:
                clean.append(it)
        if clean:
            provenance[name] = {
                "status": "ok", "count": len(clean), "reason": None,
                "latency_ms": latency,
            }
            per_source.append((name, clean))
        else:
            provenance[name] = {
                "status": "unavailable", "count": 0,
                "reason": "返回 0 条", "latency_ms": latency,
            }

    items: list[dict] = []
    seen: set[str] = set()
    active = [p for p in per_source if p[1]]

    def _take(pairs: list[tuple[str, list[dict]]], quota: int | None) -> None:
        for _, rows in pairs:
            added = 0
            for it in rows:
                if len(items) >= max_total:
                    return
                if quota is not None and added >= quota:
                    break
                key = _norm_title(it["title"])
                if not key or key in seen:
                    continue
                seen.add(key)
                items.append(it)
                added += 1

    if active:
        quota = max(20, max_total // len(active))
        _take(active, quota)          # pass 1: balanced
        if len(items) < max_total:
            _take(active, None)       # pass 2: fill remaining
    return items[:max_total], provenance
