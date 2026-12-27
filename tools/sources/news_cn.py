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

import json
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


def _json_bytes(resp: Any) -> Any:
    """Decode a JSON body as UTF-8 regardless of the server charset header."""
    return json.loads(resp.content.decode("utf-8", "replace"))


def _http_get_json_u8(url: str, params: dict | None = None,
                      headers: dict | None = None) -> Any:
    import requests

    resp = requests.get(url, params=params, headers=headers or _HEADERS,
                        timeout=_TIMEOUT)
    resp.raise_for_status()
    return _json_bytes(resp)


def _http_post_form_json(url: str, data: Any, headers: dict | None = None) -> Any:
    import requests

    resp = requests.post(url, data=data, headers=headers or _HEADERS,
                         timeout=_TIMEOUT)
    resp.raise_for_status()
    return _json_bytes(resp)


def _http_post_json_body(url: str, obj: Any, headers: dict | None = None) -> Any:
    import requests

    hdrs = dict(_HEADERS)
    hdrs["Content-Type"] = "application/json;charset=UTF-8"
    if headers:
        hdrs.update(headers)
    resp = requests.post(url, data=json.dumps(obj), headers=hdrs,
                         timeout=_TIMEOUT)
    resp.raise_for_status()
    return _json_bytes(resp)


def _parse_jsonp(text: str) -> Any:
    """Parse a BSE-style ``null([...])`` / ``cb([...])`` JSONP envelope."""
    body = str(text or "").strip()
    body = _WS_RE.sub("", body)
    start = body.find("(")
    end = body.rfind(")")
    if start != -1 and end > start:
        body = body[start + 1:end]
    return json.loads(body)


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
    # ``common_list.shtml`` is a frozen 2021 archive; use the official CSRC
    # public searchList JSON endpoint (carries real ``publishedTimeStr``).
    url = (
        "https://www.csrc.gov.cn/searchList/"
        "a1a078ee0bc54721ab6b148884c784a8"
        "?_isAgg=true&_isJson=true&_pageSize=20&_template=index"
        "&_rangeTimeGte=&_channelName=&page=1"
    )
    data = _http_get_json_u8(url, headers={"User-Agent": _UA,
                                           "Referer": "https://www.csrc.gov.cn/"})
    rows = ((data.get("data") or {}).get("results") or []) if isinstance(data, dict) else []
    min_year = _now().year - 1
    items: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        raw_title = re.sub(r"<[^>]+>", "", str(r.get("title") or ""))
        title = _clean_title(raw_title)
        if len(title) < 6 or title[:60] in seen:
            continue
        dt = _parse_dt_strict(r.get("publishedTimeStr"))
        if dt is None:
            ts = r.get("publishedTime")
            if ts:
                try:
                    dt = datetime.fromtimestamp(float(ts) / 1000.0, TZ)
                except (ValueError, TypeError, OSError):
                    dt = None
        if dt is None or dt.year < min_year:
            continue
        raw_url = str(r.get("url") or "").strip()
        full_url = urljoin("https://www.csrc.gov.cn/", raw_url) if raw_url else None
        seen.add(title[:60])
        item = _mk_item(title, "证监会", dt, full_url, title)
        if item:
            items.append(item)
    return items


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


_NEXT_DATA_RE = re.compile(
    r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_REL_MIN_RE = re.compile(r"^(\d+)\s*分钟前$")
_REL_HOUR_RE = re.compile(r"^(\d+)\s*小时前$")
_REL_DAY_RE = re.compile(r"^(\d+)\s*天前$")
_MMDD_RE = re.compile(r"^(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?")


def _parse_dt_strict(text: str | None) -> datetime | None:
    """Parse an explicit timestamp string; return None instead of today."""
    raw = str(text or "").strip()
    if not raw:
        return None
    fmts = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
            "%Y/%m/%d %H:%M:%S", "%Y%m%d%H%M%S", "%Y-%m-%d")
    for fmt in fmts:
        try:
            return datetime.strptime(raw[:len(fmt) + 2], fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return _date_from_text(raw)


def _parse_cnstock_time(text: str | None, now: datetime | None = None) -> datetime | None:
    """Parse cnstock ``pubTime`` (relative Chinese strings or ``MM-DD``)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    ref = now or _now()
    if raw == "刚刚":
        return ref
    m = _REL_MIN_RE.match(raw)
    if m:
        return ref - timedelta(minutes=int(m.group(1)))
    m = _REL_HOUR_RE.match(raw)
    if m:
        return ref - timedelta(hours=int(m.group(1)))
    m = _REL_DAY_RE.match(raw)
    if m:
        d = (ref - timedelta(days=int(m.group(1)))).date()
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ)
    dt = _parse_dt_strict(raw)
    if dt is not None:
        return dt
    m = _MMDD_RE.match(raw)
    if m:
        mo, dd = int(m.group(1)), int(m.group(2))
        hh = int(m.group(3)) if m.group(3) else 0
        mm = int(m.group(4)) if m.group(4) else 0
        year = ref.year - 1 if (mo, dd) > (ref.month, ref.day) else ref.year
        try:
            return datetime(year, mo, dd, hh, mm, 0, tzinfo=TZ)
        except ValueError:
            return None
    return None


def fetch_cnstock(limit: int = 30) -> list[dict]:
    # ``www.cnstock.com`` is a Next.js SSR page: anchor tags carry no dates
    # (so ``_fetch_html_list`` dropped every row).  Parse ``__NEXT_DATA__``
    # directly for headline/imgList/recommendList/smartAnnouncement items.
    html = _http_get_text("https://www.cnstock.com/")
    m = _NEXT_DATA_RE.search(html)
    if not m:
        return []
    try:
        payload = json.loads(m.group(1))
    except (ValueError, TypeError):
        return []
    data = ((payload.get("props") or {}).get("pageProps") or {}).get("data") or {}
    if not isinstance(data, dict):
        return []
    candidates: list[dict] = []
    if isinstance(data.get("headline"), dict):
        candidates.append(data["headline"])
    for key in ("recommendList", "imgList"):
        rows = data.get(key)
        if isinstance(rows, list):
            candidates.extend(r for r in rows if isinstance(r, dict))
    smart = data.get("smartAnnouncement")
    if isinstance(smart, dict) and isinstance(smart.get("contList"), list):
        candidates.extend(r for r in smart["contList"] if isinstance(r, dict))

    now = _now()
    items: list[dict] = []
    seen: set[str] = set()
    for r in candidates:
        cid = str(r.get("contId") or "").strip()
        if cid and cid in seen:
            continue
        title = _clean_title(str(r.get("name") or ""))
        if len(title) < 6:
            continue
        dt = _parse_cnstock_time(r.get("pubTime"), now=now)
        if dt is None:
            continue
        link = str(r.get("link") or "").strip()
        if link:
            url: str | None = urljoin("https://www.cnstock.com/", link)
        elif cid:
            seg = "topicDetail" if str(r.get("forwardType") or "") == "9" else "commonDetail"
            url = f"https://www.cnstock.com/{seg}/{cid}"
        else:
            url = None
        if cid:
            seen.add(cid)
        item = _mk_item(title, "中国证券网", dt, url, title)
        if item:
            items.append(item)
        if len(items) >= limit:
            break
    return items


def fetch_cs() -> list[dict]:
    return _fetch_html_list(
        "https://www.cs.com.cn/", "中国证券报",
        include_sub=("/detail_", "htmlInfo"), limit=30)


def fetch_thepaper(limit: int = 30) -> list[dict]:
    # ``www.thepaper.cn`` HTML returns HTTP 403 from overseas cloud IPs (VPS);
    # the official public ``cache.thepaper.cn`` rightSidebar JSON endpoint is
    # anonymously reachable from both local and VPS with ms-epoch timestamps.
    data = _http_get_json_u8(
        "https://cache.thepaper.cn/contentapi/wwwIndex/rightSidebar",
        headers={"User-Agent": _UA, "Referer": "https://www.thepaper.cn/"},
    )
    body = (data.get("data") or {}) if isinstance(data, dict) else {}
    items: list[dict] = []
    seen: set[str] = set()
    for key in ("financialInformationNews", "editorHandpicked", "hotNews"):
        rows = body.get(key)
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            cid = str(r.get("contId") or "").strip()
            if cid and cid in seen:
                continue
            title = _clean_title(str(r.get("name") or ""))
            if len(title) < 6:
                continue
            ts = r.get("pubTimeLong")
            if not ts:
                continue
            try:
                dt = datetime.fromtimestamp(float(ts) / 1000.0, TZ)
            except (ValueError, TypeError, OSError):
                continue
            raw_link = str(r.get("link") or "").strip()
            if raw_link:
                url: str | None = raw_link
            elif cid:
                url = f"https://www.thepaper.cn/newsDetail_forward_{cid}"
            else:
                url = None
            if cid:
                seen.add(cid)
            item = _mk_item(title, "澎湃新闻", dt, url, title)
            if item:
                items.append(item)
            if len(items) >= limit:
                return items
    return items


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
# source: 华尔街见闻 — direct live feed (api-one-wscn.awtmt.com mirror)
# --------------------------------------------------------------------------- #
def fetch_wallstreetcn(limit: int = 40) -> list[dict]:
    data = _http_get_json_u8(
        "https://api-one-wscn.awtmt.com/apiv1/content/lives",
        params={"channel": "global-channel", "client": "pc", "limit": str(limit)},
        headers={"User-Agent": _UA, "Referer": "https://wallstreetcn.com/"},
    )
    rows = (data.get("data") or {}).get("items") or []
    items: list[dict] = []
    for row in rows[:limit]:
        ctime = int(row.get("display_time") or 0)
        dt = datetime.fromtimestamp(ctime, TZ) if ctime else _now()
        body = row.get("content_text") or row.get("content") or ""
        title = _derive_title(row.get("title"), body)
        item = _mk_item(title, "华尔街见闻", dt, row.get("uri"), body)
        if item:
            items.append(item)
    return items


# --------------------------------------------------------------------------- #
# source: 中国政府网·要闻 — static JSON list (YAOWENLIEBIAO.json, date only)
# --------------------------------------------------------------------------- #
def fetch_gov_yaowen(limit: int = 40) -> list[dict]:
    rows = _http_get_json_u8(
        "https://www.gov.cn/yaowen/liebiao/YAOWENLIEBIAO.json",
        headers={"User-Agent": _UA, "Referer": "https://www.gov.cn/yaowen/"},
    )
    if not isinstance(rows, list):
        return []
    parsed: list[tuple[datetime, str, str]] = []
    for r in rows:
        dt = _date_from_text(str(r.get("DOCRELPUBTIME") or ""))
        title = _clean_title(str(r.get("TITLE") or ""))
        url = str(r.get("URL") or "").strip()
        if dt is None or not title or not url:
            continue
        parsed.append((dt, title, url))
    if not parsed:
        return []
    parsed.sort(key=lambda x: x[0], reverse=True)
    newest = parsed[0][0].date()
    cutoff = newest - timedelta(days=1)
    items: list[dict] = []
    seen: set[str] = set()
    for dt, title, url in parsed:
        if dt.date() < cutoff:
            break
        if url in seen:
            continue
        seen.add(url)
        item = _mk_item(title, "中国政府网", dt, url, title)
        if item:
            items.append(item)
        if len(items) >= limit:
            break
    return items


# --------------------------------------------------------------------------- #
# source: 每日经济新闻 — server-rendered homepage/columns anchors (/articles/date/id.html)
# --------------------------------------------------------------------------- #
_NBD_ARTICLE_RE = re.compile(
    r'<a[^>]+href="([^"]*/articles/(20\d{2})-(\d{2})-(\d{2})/[^"]+\.html)"[^>]*>(.*?)</a>',
    re.S,
)


def fetch_nbd(limit: int = 40) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    for page in ("https://www.nbd.com.cn/columns/3", "https://www.nbd.com.cn/"):
        try:
            html = _http_get_text(page)
        except Exception:
            continue
        for m in _NBD_ARTICLE_RE.finditer(html):
            href, y, mo, dd, inner = m.groups()
            title = _clean_title(re.sub(r"<[^>]+>", "", inner))
            key = re.sub(r"[?#].*$", "", href)
            if len(title) < 6 or key in seen:
                continue
            try:
                dt = datetime(int(y), int(mo), int(dd), 0, 0, 0, tzinfo=TZ)
            except ValueError:
                continue
            seen.add(key)
            item = _mk_item(title, "每日经济新闻", dt, href, title)
            if item:
                items.append(item)
            if len(items) >= limit:
                return items
    return items


# --------------------------------------------------------------------------- #
# source: 人民网财经 — server-rendered homepage anchors (/n1/YYYY/MMDD/...)
# --------------------------------------------------------------------------- #
_PEOPLE_ARTICLE_RE = re.compile(
    r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_PEOPLE_DATE_RE = re.compile(r"/(20\d{2})/(\d{2})(\d{2})/")


def fetch_people_finance(limit: int = 40) -> list[dict]:
    html = _http_get_text("http://finance.people.com.cn/")
    items: list[dict] = []
    seen: set[str] = set()
    for m in _PEOPLE_ARTICLE_RE.finditer(html):
        href, inner = m.group(1), m.group(2)
        dm = _PEOPLE_DATE_RE.search(href)
        if not dm or "people.com.cn" not in href:
            continue
        title = _clean_title(re.sub(r"<[^>]+>", "", inner))
        if len(title) < 6 or href in seen:
            continue
        try:
            dt = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)),
                          0, 0, 0, tzinfo=TZ)
        except ValueError:
            continue
        seen.add(href)
        item = _mk_item(title, "人民网财经", dt, href, title)
        if item:
            items.append(item)
        if len(items) >= limit:
            break
    return items


# --------------------------------------------------------------------------- #
# source: 北交所公告 — initDisclosureList.do JSON, latest trading day only
# --------------------------------------------------------------------------- #
def _latest_day_rows(rows: list[dict], day_of: Callable[[dict], str]) -> str:
    days = [day_of(r) for r in rows if day_of(r)]
    return max(days) if days else ""


def fetch_bse(limit: int = 40) -> list[dict]:
    payload = _http_post_form_json(
        "https://www.bse.cn/disclosureInfoController/initDisclosureList.do",
        data={"siteId": "6", "flag": "0", "page": "0", "size": "100",
              "isNewThree": "1", "xxfcbj[]": "2"},
        headers={"User-Agent": _UA,
                 "Referer": "https://www.bse.cn/disclosure/announcement.html",
                 "X-Requested-With": "XMLHttpRequest"},
    )
    disclosures: list[dict] = []
    for grp in (payload.get("data") or {}).get("content") or []:
        disclosures.extend(grp.get("disclosures") or [])
    if not disclosures:
        return []
    day_of = lambda r: str(r.get("publishDate") or "")[:10]
    newest = _latest_day_rows(disclosures, day_of)
    items: list[dict] = []
    seen: set[str] = set()
    for r in disclosures:
        if day_of(r) != newest:
            continue
        title = _clean_title(str(r.get("disclosureTitle") or ""))
        ann_id = str(r.get("disclosureCode") or "")
        if len(title) < 6 or (ann_id and ann_id in seen):
            continue
        dt = _date_from_text(newest)
        path = str(r.get("destFilePath") or "")
        url = ("https://www.bse.cn" + path) if path.startswith("/") else (path or None)
        item = _mk_item(title, "北交所公告", dt, url, title)
        if not item:
            continue
        item["code"] = str(r.get("companyCd") or "")
        item["name"] = str(r.get("companyName") or "")
        item["ann_id"] = ann_id
        item["_force_cat"] = "company"
        if ann_id:
            seen.add(ann_id)
        items.append(item)
        if len(items) >= limit:
            break
    return items


# --------------------------------------------------------------------------- #
# source: 深交所公告 — api/disc/announcement/annList JSON, latest trading day only
# --------------------------------------------------------------------------- #
def fetch_szse(limit: int = 40) -> list[dict]:
    now = _now()
    body = {
        "seDate": [(now - timedelta(days=4)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")],
        "channelCode": ["listedNotice_disc"],
        "pageSize": 100,
        "pageNum": 1,
    }
    payload = _http_post_json_body(
        "https://www.szse.cn/api/disc/announcement/annList", body,
        headers={"User-Agent": _UA,
                 "Referer": "https://www.szse.cn/disclosure/listed/notice/index.html",
                 "X-Request-Type": "ajax"},
    )
    rows = payload.get("data") or []
    if not rows:
        return []
    day_of = lambda r: str(r.get("publishTime") or "")[:10]
    newest = _latest_day_rows(rows, day_of)
    items: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        if day_of(r) != newest:
            continue
        title = _clean_title(str(r.get("title") or ""))
        ann_id = str(r.get("annId") or "")
        if len(title) < 6 or (ann_id and ann_id in seen):
            continue
        dt = _parse_dt(r.get("publishTime"))
        path = str(r.get("attachPath") or "")
        url = ("https://disc.static.szse.cn/download" + path) if path.startswith("/") else (path or None)
        item = _mk_item(title, "深交所公告", dt, url, title)
        if not item:
            continue
        codes = r.get("secCode") or []
        names = r.get("secName") or []
        item["code"] = str(codes[0]) if codes else ""
        item["name"] = str(names[0]) if names else ""
        item["ann_id"] = ann_id
        item["_force_cat"] = "company"
        if ann_id:
            seen.add(ann_id)
        items.append(item)
        if len(items) >= limit:
            break
    return items


# --------------------------------------------------------------------------- #
# source: 互动易 (深交所投资者互动) — newircs search JSON (Q&A pairs)
# --------------------------------------------------------------------------- #
def fetch_irm(limit: int = 40) -> list[dict]:
    payload = _http_post_json_body(
        "https://irm.cninfo.com.cn/newircs/index/search",
        {"pageNo": 1, "pageSize": min(limit * 2, 60), "highLight": False},
        headers={"User-Agent": _UA, "Referer": "https://irm.cninfo.com.cn/",
                 "X-Requested-With": "XMLHttpRequest"},
    )
    rows = payload.get("results") or []
    items: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        qid = str(r.get("indexId") or "")
        if qid and qid in seen:
            continue
        question = _WS_RE.sub(" ", str(r.get("mainContent") or "")).strip()
        company = str(r.get("companyShortName") or "").strip()
        if len(question) < 6:
            continue
        lead = _SENT_SPLIT_RE.split(question, 1)[0].strip()
        title = _clean_title(f"{company}：{lead}" if company else lead)
        if len(title) < 6:
            continue
        ts = r.get("updateDate") or r.get("attachedPubDate") or r.get("pubDate")
        try:
            dt = datetime.fromtimestamp(int(ts) / 1000, TZ) if ts else _now()
        except (TypeError, ValueError, OSError):
            dt = _now()
        url = f"https://irm.cninfo.com.cn/ircs/question/questionDetail?questionId={qid}" if qid else None
        answer = str(r.get("attachedContent") or "").strip()
        raw = (f"问：{question} 答：{answer}" if answer else question)
        item = _mk_item(title, "互动易", dt, url, raw)
        if not item:
            continue
        item["code"] = str(r.get("stockCode") or "")
        item["_force_cat"] = "company"
        if qid:
            seen.add(qid)
        items.append(item)
        if len(items) >= limit:
            break
    return items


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
    # 7 new sources (item 128): finance news + exchange/policy/Q&A feeds
    ("华尔街见闻", fetch_wallstreetcn),
    ("中国政府网", fetch_gov_yaowen),
    ("每日经济新闻", fetch_nbd),
    ("人民网财经", fetch_people_finance),
    ("北交所公告", fetch_bse),
    ("深交所公告", fetch_szse),
    ("互动易", fetch_irm),
]

_BLOCK_KW = ("captcha", "验证码", "403", "401", "405", "forbidden", "login", "登录",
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
        # Balanced per-source quota.  With many sources (item 128 added 7), a fixed
        # floor of 20 overflows max_total and starves the sources registered last, so
        # scale the floor down to fit every active source in the first pass.
        quota = max(6, min(20, max_total // max(1, len(active))))
        _take(active, quota)          # pass 1: balanced
        if len(items) < max_total:
            _take(active, None)       # pass 2: fill remaining
    return items[:max_total], provenance
