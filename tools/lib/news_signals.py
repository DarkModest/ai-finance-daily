"""Rule-layer signals for the daily "今日要闻" (today's must-read) ranking.

Pure standard-library module: no third-party imports. It provides four things:

* procedural / soft-ad filtering for company filings (三会/章程/保荐/理财…);
* event clustering (2-gram Jaccard >= 0.42, or same subject within 30 min);
* a coarse 0-100 rule score ``S_rule`` (authority + event level + magnitude +
  novelty − routine penalty);
* adaptive "重大盘面异动" detection via trailing-60-day percentiles.

Nothing here fabricates data: every metric must come from an existing market
source, and a missing source is simply skipped.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Iterable

from tools.lib.constants import TZ_SHANGHAI

_WS_RE = re.compile(r"\s+")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_AMOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万亿|亿|万元|万|%)")

# ---------------------------------------------------------------------------
# Procedural announcement blacklist
# ---------------------------------------------------------------------------
# Titles/raw text carrying these markers are routine corporate housekeeping, not
# news: 三会 (股东大会/董事会/监事会), 章程, 保荐/核查, 理财, 担保, 换届,
# 业绩说明会, 投资者关系活动 … (the 92%+ procedural tail measured in the issue).
PROCEDURAL_KEYWORDS: tuple[str, ...] = (
    "股东大会", "董事会", "监事会", "三会", "议事规则", "议事制度",
    "公司章程", "章程修正", "章程", "保荐", "保荐机构", "保荐人",
    "核查意见", "核查报告", "持续督导", "辅导验收", "辅导工作",
    "募集资金", "募集资金存放", "现金管理", "理财", "理财产品",
    "担保", "对外担保", "关联交易", "关联方", "换届", "选举", "聘任",
    "业绩说明会", "投资者关系活动", "调研活动", "路演", "网上说明会",
    "独立董事", "独立董事候选人", "审计机构", "会计师事务所", "续聘",
    "会计政策变更", "会计估计变更", "前期会计差错", "更正公告",
    "限售股上市流通", "限售股解禁", "股份变动", "权益分派实施",
    "回购股份进展", "股份回购进展", "增持计划进展", "减持计划进展",
    "问询函回复", "关注函回复", "监管函", "澄清公告", "风险提示公告",
    "关于变更公司注册资本", "关于完成工商变更", "股票交易异常波动公告",
    "股票期权", "限制性股票", "股权激励计划", "员工持股计划",
    "募集说明书", "上市公告书", "发行保荐书", "上市保荐书",
    # governance-doc / routine disclosure titles (company filings only)
    "治理制度", "管理制度", "信息披露管理办法", "信息披露管理制度",
    "信息披露", "分红回报规划", "股东回报规划", "回报规划",
    "议事规则", "工作制度", "内部控制", "审计委员会", "提名委员会",
    "薪酬与考核", "独立董事专门会议", "超募资金", "委托理财",
    "关于制定", "关于修订", "修订公司", "制度(2026", "制度（2026",
)

# Governance-document markers: a company filing whose title carries one of these
# is housekeeping even if it also mentions 重组/分红 (e.g. "董事会关于…重组的说明").
GOVERNANCE_DOC_KW = (
    "制度", "办法", "规划", "细则", "规则", "章程", "议事",
    "说明", "工作汇报", "工作总结",
)

# Concrete corporate events strong enough to override a non-说明 governance-doc
# marker (e.g. 重大资产重组并修改公司章程). Bare 并购/重组/分红/可转债 words do
# NOT override: 分红回报规划 / 并购重组管理制度 / 可转债管理办法 stay procedural.
GOVERNANCE_EVENT_OVERRIDE_KW: tuple[str, ...] = (
    "重大合同", "重大资产", "收购", "中标", "订单", "临床", "获批",
    "集采", "业绩预告", "业绩快报", "预增", "预盈", "扭亏",
)

# A real fundamental event overrides a procedural marker (e.g. a 董事会 that
# approves a 重大资产重组 or a big 中标).
FUNDAMENTAL_OVERRIDE_KW: tuple[str, ...] = (
    "并购", "重组", "重大资产", "收购", "要约", "中标", "订单", "合同",
    "预增", "预盈", "扭亏", "业绩快报", "业绩预告", "临床", "获批", "注册证",
    "集采", "医保", "定增", "增发", "可转债", "分拆", "上市首发", "IPO",
    "分红", "回购注销", "增持计划", "减持计划",
)

# A listed-company filing usually starts with a 2-12 char company name + colon.
_COMPANY_PREFIX_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9*]{2,12}\s*[：:]")

# Self-media / promotion / soft-ad markers: never a "must-read" event.
SOFT_AD_KEYWORDS: tuple[str, ...] = (
    "荐股", "牛股", "翻倍", "暴涨", "抄底", "稳赚", "必涨", "目标价",
    "扫码", "点击关注", "加微信", "开户", "免费领取", "内部消息", "盘中宝",
    "投资建议", "仅供参考", "免责声明", "广告", "推广", "软文",
)


def _norm(text: str) -> str:
    return _WS_RE.sub("", str(text or ""))


def _filing_shape(title: str, item: dict[str, Any]) -> bool:
    """True when a row looks like a listed-company filing (not a policy flash)."""
    if item.get("code") or item.get("name"):
        return True
    if title.endswith(("公告", "说明书", "保荐书")) or _COMPANY_PREFIX_RE.match(title):
        return True
    return False


def is_procedural(item: dict[str, Any]) -> tuple[bool, str]:
    """Return ``(is_procedural, reason)`` for a news row.

    A policy flash that merely mentions 章程 in passing is *not* dropped: only
    rows shaped like a listed-company filing (stock code/name, a "公司名:" prefix,
    or a "…公告" title) are evaluated against the procedural blacklist.
    """
    title = str(item.get("title") or "")
    raw = str(item.get("raw") or "")
    blob = title + " " + raw[:200]
    if not _filing_shape(title, item):
        return False, ""
    # Pure "说明" documents stay housekeeping unless tied to a concrete event
    # (e.g. 重大资产重组进展/收购/中标, not 债务重组的说明).
    for kw in GOVERNANCE_DOC_KW:
        if kw in title:
            if kw == "说明":
                if any(k in title for k in ("收购", "中标", "订单", "临床", "获批", "集采")) or (
                    "重组" in title and "债务重组" not in title
                ):
                    continue
                return True, f"程序性公告:{kw}"
            if not any(k in title for k in GOVERNANCE_EVENT_OVERRIDE_KW):
                return True, f"程序性公告:{kw}"
    # A genuine fundamental event approved by a board overrides 董事会/决议 etc.
    if any(kw in title for kw in FUNDAMENTAL_OVERRIDE_KW):
        return False, ""
    for kw in PROCEDURAL_KEYWORDS:
        if kw in title:
            return True, f"程序性公告:{kw}"
    # No raw-only keyword match: a real event's body often name-drops 关联交易/
    # 担保 etc. as context, and filtering on body text would kill genuine news.
    _ = blob
    return False, ""


def is_soft_ad(item: dict[str, Any]) -> bool:
    blob = _norm(item.get("title")) + _norm(item.get("raw"))
    return any(k in blob for k in SOFT_AD_KEYWORDS)


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------
def _bigrams(text: str) -> set[str]:
    t = _norm(text)
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def jaccard(a: str, b: str) -> float:
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    union = len(ga | gb)
    return inter / union if union else 0.0


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _parse_dt_utc(value: Any) -> datetime | None:
    dt = _parse_dt(value)
    return dt.astimezone(timezone.utc) if dt is not None else None


def _row_sort_key(row: dict[str, Any]) -> tuple[datetime, str]:
    dt = _parse_dt_utc(row.get("published_at"))
    return (dt or _MIN_UTC, str(row.get("id") or ""))


def _subject_key(item: dict[str, Any]) -> str:
    code = str(item.get("code") or "").strip()
    if code:
        return f"code:{code}"
    name = str(item.get("name") or "").strip()
    if name:
        return f"name:{name}"
    return ""


def _category_hint(items: list[dict[str, Any]]) -> str:
    cats = {str(i.get("_cat") or "") for i in items}
    if "盘面" in cats or "海外" in cats:
        return "盘面" if "盘面" in cats else "海外"
    if "policy" in cats or "macro" in cats:
        return "基本面"
    return "基本面"


def _make_cluster(items: list[dict[str, Any]], cid: int) -> dict[str, Any]:
    items = sorted(items, key=_row_sort_key)
    rep = items[0]
    ids: list[str] = []
    for it in items:
        if it.get("id") and str(it["id"]) not in ids:
            ids.append(str(it["id"]))
    raws: list[str] = []
    sources: list[str] = []
    codes: list[str] = []
    names: list[str] = []
    body = ""
    for it in items:
        r = str(it.get("raw") or "").strip()
        t = str(it.get("title") or "").strip()
        for chunk in (t, r):
            if chunk and chunk not in raws:
                raws.append(chunk)
        if not body:
            r = str(it.get("raw") or "").strip()
            if r and r != t:
                body = r
        src = str(it.get("source") or "").strip()
        if src and src not in sources:
            sources.append(src)
        c = str(it.get("code") or "").strip()
        if c and c not in codes:
            codes.append(c)
        n = str(it.get("name") or "").strip()
        if n and n not in names:
            names.append(n)
    return {
        "cluster_id": cid,
        "ids": ids,
        "items": items,
        "title": str(rep.get("title") or ""),
        "raw": " ".join(raws)[:1200],
        "body": body[:1200],
        "sources": sources,
        "codes": codes,
        "names": names,
        "subject": _subject_key(rep),
        "published_at": str(rep.get("published_at") or ""),
        "category": _category_hint(items),
    }


def cluster_events(
    items: Iterable[dict[str, Any]],
    *,
    jaccard_threshold: float = 0.42,
    time_gap_min: float = 30.0,
) -> list[dict[str, Any]]:
    """Group news rows into event clusters.

    Two rows join the same event when their titles share a char 2-gram Jaccard
    >= ``jaccard_threshold``, OR they name the same subject (company code/name)
    and their publish times are within ``time_gap_min`` minutes.
    """
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for i in items:
        if not isinstance(i, dict) or not i.get("title"):
            continue
        rid = str(i.get("id") or "")
        if rid and rid in seen_ids:
            continue
        if rid:
            seen_ids.add(rid)
        rows.append(dict(i))
    if not rows:
        return []

    # 1) Subject groups: merge by same subject + time proximity (fast, exact).
    by_subject: dict[str, list[dict[str, Any]]] = {}
    rest: list[dict[str, Any]] = []
    for row in rows:
        subj = _subject_key(row)
        if subj:
            by_subject.setdefault(subj, []).append(row)
        else:
            rest.append(row)

    groups: list[list[dict[str, Any]]] = []
    for subj in sorted(by_subject):
        group = sorted(by_subject[subj], key=_row_sort_key)
        current: list[dict[str, Any]] = []
        prev_dt: datetime | None = None
        for row in group:
            dt = _parse_dt(row.get("published_at"))
            gap_ok = True
            if prev_dt is not None and dt is not None:
                gap_ok = abs((dt - prev_dt).total_seconds()) <= time_gap_min * 60.0
            if current and not gap_ok:
                groups.append(current)
                current = []
            current.append(row)
            # Unparseable timestamps never erase the last known anchor time.
            if dt is not None:
                prev_dt = dt
        if current:
            groups.append(current)

    # 2) Subject-less rows: greedy title-similarity clustering.
    rest = sorted(rest, key=_row_sort_key)
    greedy: list[list[dict[str, Any]]] = []
    for row in rest:
        placed = False
        for grp in greedy:
            if jaccard(str(row.get("title") or ""), str(grp[0].get("title") or "")) >= jaccard_threshold:
                grp.append(row)
                placed = True
                break
        if not placed:
            greedy.append([row])
    groups.extend(greedy)

    clusters = [_make_cluster(g, idx) for idx, g in enumerate(groups)]
    clusters.sort(key=lambda c: (_parse_dt_utc(c.get("published_at")) or _MIN_UTC, c["cluster_id"]))
    for rank, c in enumerate(clusters):
        c["cluster_id"] = rank
    return clusters


# ---------------------------------------------------------------------------
# Rule scoring
# ---------------------------------------------------------------------------
_OFFICIAL_SOURCES = ("央行", "证监会", "财政部", "发改委", "统计局", "工信部", "商务部",
                     "国务院", "中国政府网", "国资委", "外汇局", "金融监管", "上交所", "深交所", "北交所",
                     "医保局", "社保基金", "人民银行", "新华社", "央视", "央视新闻", "人民网", "人民网财经")
_TOP_SOURCES = ("财联社", "中国证券报", "中国证券网", "第一财经", "上海证券报", "证券时报",
                "金十数据", "澎湃新闻", "界面新闻", "华尔街见闻", "每日经济新闻")

_POLICY_STRONG = ("降准", "降息", "LPR", "MLF", "中期借贷便利", "逆回购", "公开市场操作",
                  "国库现金", "再贷款", "PSL", "买断式回购", "以上率下", "国常会", "国务院常务",
                  "金融法", "减持新规", "并购六条", "印花税", "注册制", "退市新规", "楼市新政",
                  "专项债", "增发国债", "降费", "减税", "对外开放", "规划", "条例", "办法")
_EVENT_HIGH = {
    "并购重组": ("并购", "重组", "重大资产", "要约收购", "借壳", "收购", "购买资产", "股权转让"),
    "集采中标": ("集采", "中标", "中标公告", "带量采购", "获配"),
    "进入医保": ("医保", "医保目录", "纳入目录", "国谈"),
    "大额订单": ("大额订单", "签订合同", "重大合同", "订单", "供货协议", "框架协议"),
    "定增融资": ("定增", "增发", "可转债", "配股", "非公开发行"),
    "业绩爆发": ("预增", "预盈", "扭亏", "业绩快报", "净利大增", "超预期"),
}
_NOVELTY_KW = ("首次", "首个", "首单", "首台", "首家", "首款", "最大", "突破", "填补空白",
               "创纪录", "破纪录", "历史新高")
_ROUTINE_KW = ("例行", "如期", "按期", "再次", "常规", "进展公告", "提示性公告")


def _authority_score(sources: list[str]) -> int:
    src = " ".join(sources)
    if any(s in src for s in _OFFICIAL_SOURCES):
        return 25
    if any(s in src for s in _TOP_SOURCES):
        return 18
    return 8


def _event_score(blob: str) -> tuple[int, str]:
    best, label = 0, ""
    if any(k in blob for k in _POLICY_STRONG):
        best, label = 30, "重大政策"
    for name, kws in _EVENT_HIGH.items():
        if any(k in blob for k in kws):
            score = {"并购重组": 28, "集采中标": 26, "进入医保": 26,
                     "大额订单": 24, "定增融资": 20, "业绩爆发": 18}.get(name, 14)
            if score > best:
                best, label = score, name
    if not label:
        best = 10
    return best, label


def _magnitude_score(blob: str) -> int:
    best_yi = 0.0
    best_pct = 0.0
    for num, unit in _AMOUNT_RE.findall(blob):
        try:
            v = float(num)
        except ValueError:
            continue
        if unit == "万亿":
            best_yi = max(best_yi, v * 10000.0)
        elif unit == "亿":
            best_yi = max(best_yi, v)
        elif unit == "万元":
            best_yi = max(best_yi, v / 10000.0)
        elif unit == "万":
            best_yi = max(best_yi, v / 10000.0)
        elif unit == "%":
            best_pct = max(best_pct, v)
    if best_yi >= 100:
        return 20
    if best_yi >= 50:
        return 17
    if best_yi >= 10:
        return 13
    if best_yi >= 1:
        return 8
    if best_pct >= 50:
        return 10
    if best_pct >= 20:
        return 6
    return 0


def rule_score(cluster: dict[str, Any]) -> dict[str, Any]:
    """Compute ``S_rule`` in 0..100 plus an itemised breakdown."""
    blob = f"{cluster.get('title', '')} {cluster.get('raw', '')}"[:1200]
    authority = _authority_score(cluster.get("sources") or [])
    event, event_label = _event_score(blob)
    magnitude = _magnitude_score(blob)
    novelty = 10 if any(k in blob for k in _NOVELTY_KW) else 0
    routine = 0
    if any(k in blob for k in _ROUTINE_KW):
        routine -= 6
    # Category nudge: policy is inherently more "must-read".
    if cluster.get("category") == "盘面":
        event = max(event, 15)
    raw_score = authority + event + magnitude + novelty + routine
    score = max(0, min(100, int(round(raw_score))))
    return {
        "score": score,
        "authority": authority,
        "event": event,
        "event_label": event_label,
        "magnitude": magnitude,
        "novelty": novelty,
        "routine": routine,
    }


# ---------------------------------------------------------------------------
# Market anomaly detection (trailing 60-day percentiles)
# ---------------------------------------------------------------------------
def percentile_rank(series: list[float], value: float) -> float:
    """Fraction (0-100) of ``series`` values strictly below ``value``."""
    vals = [float(x) for x in series if x is not None]
    if not vals:
        return 0.0
    below = sum(1 for x in vals if x < value)
    return round(below / len(vals) * 100.0, 2)


def _std(vals: list[float]) -> float:
    if len(vals) < 2:
        return 0.0
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / len(vals)
    return math.sqrt(var)


def current_market_metrics(data: dict[str, Any]) -> dict[str, float | None]:
    """Extract the four anomaly metrics from a fetched ``data`` document."""
    ov = data.get("overview") or {}
    a = data.get("a_share") or {}
    breadth = (a.get("breadth") or ov.get("breadth") or {})
    capital = (a.get("capital") or ov.get("capital") or {})
    lead = ov.get("lead_index") or {}
    chg = lead.get("chg_pct")
    if chg is None:
        ovs = ov.get("overview") if isinstance(ov.get("overview"), dict) else None
        if ovs:
            chg = ovs.get("chg_pct")
    return {
        "turnover_yi": ov.get("turnover_total_yi"),
        "limit_up": breadth.get("limit_up"),
        "index_chg_pct": chg,
        "north_net_yi": capital.get("north_net_yi"),
    }


def _as_float(v: Any) -> float | None:
    try:
        if v is None or isinstance(v, bool):
            return None
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def detect_market_anomalies(
    current: dict[str, Any],
    history: list[dict[str, Any]] | None,
    *,
    min_samples: int = 20,
) -> list[dict[str, Any]]:
    """Return adaptive "盘面" anomaly candidates.

    Thresholds:
      * 成交额 > 95th percentile of trailing history;
      * 涨停家数 > 90th percentile;
      * |指数单日涨跌幅| > mean + 2·std;
      * 北向净流入 extreme (|x| >= 95th pct of |history|).

    Each absent metric (or too-short history) is skipped — never faked.
    """
    hist = [h for h in (history or []) if isinstance(h, dict)]
    out: list[dict[str, Any]] = []
    cur = current or {}

    def _series(key: str) -> list[float]:
        return [v for v in (_as_float(h.get(key)) for h in hist) if v is not None]

    # turnover
    val = _as_float(cur.get("turnover_yi"))
    series = _series("turnover_yi")
    if val is not None and len(series) >= min_samples:
        pct = percentile_rank(series, val)
        if pct >= 95.0:
            out.append(_anomaly("turnover", "两市成交额创阶段新高", val,
                                f"近{len(series)}日{pct:.0f}分位（>{95}分位）",
                                min(100, 55 + int((pct - 95) * 2)),
                                detail=f"成交额 {val:.0f} 亿元，处于近 {len(series)} 日 {pct:.0f} 分位"))

    # limit-up count
    val = _as_float(cur.get("limit_up"))
    series = _series("limit_up")
    if val is not None and len(series) >= min_samples:
        pct = percentile_rank(series, val)
        if pct >= 90.0:
            out.append(_anomaly("limit_up", "涨停家数显著放大", val,
                                f"近{len(series)}日{pct:.0f}分位（>{90}分位）",
                                min(100, 50 + int((pct - 90) * 2)),
                                detail=f"涨停 {val:.0f} 家，处于近 {len(series)} 日 {pct:.0f} 分位"))

    # index move (> mean + 2σ)
    val = _as_float(cur.get("index_chg_pct"))
    series = _series("index_chg_pct")
    if val is not None and len(series) >= min_samples:
        mean = sum(series) / len(series)
        sd = _std(series)
        if sd > 0 and abs(val - mean) > 2 * sd:
            out.append(_anomaly("index_move", "指数单日波动异常放大", val,
                                f"偏离均值2σ以上（均值{mean:.2f}%，σ={sd:.2f}%）",
                                min(100, 55 + int(abs(val - mean) / sd * 5)),
                                detail=f"指数单日涨跌幅 {val:.2f}%，偏离 {len(series)} 日均值 {mean:.2f}% 超过 2σ"))

    # north-bound extreme
    val = _as_float(cur.get("north_net_yi"))
    series = _series("north_net_yi")
    if val is not None and len(series) >= min_samples:
        abs_series = [abs(x) for x in series]
        pct = percentile_rank(abs_series, abs(val))
        if pct >= 95.0:
            out.append(_anomaly("north", "北向资金单日异动", val,
                                f"绝对额近{len(series)}日{pct:.0f}分位",
                                min(100, 50 + int((pct - 95) * 2)),
                                detail=f"北向净流入 {val:+.1f} 亿元，绝对额处于近 {len(series)} 日 {pct:.0f} 分位"))
    return out


def _anomaly(kind: str, label: str, value: float, threshold_desc: str,
             score: int, *, detail: str) -> dict[str, Any]:
    event_id = f"mkt_{kind}"
    return {
        "cluster_id": -1,  # assigned by rank_news
        "ids": [event_id],
        "items": [],
        "title": f"{label}：{detail}",
        "raw": detail,
        "sources": ["market"],
        "codes": [],
        "names": [],
        "subject": "",
        "published_at": "",
        "category": "盘面",
        "is_market": True,
        "metric": kind,
        "metric_value": value,
        "threshold_desc": threshold_desc,
        "score_hint": score,
    }
