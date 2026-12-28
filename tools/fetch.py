"""Deterministic market/news fetch orchestrator with gate, fallback, lock, and atomic writes."""
from __future__ import annotations

import argparse
import inspect
import math
import os
import re
import sys
import uuid
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.calendar_gate import TradingCalendar, compute_window, load_calendar, resolve_gate
from tools.lib.config import ConfigError, load_config
from tools.lib.constants import (
    DEMO_DISCLAIMER,
    DISCLAIMER_TEXT,
    EDITION_SLOTS,
    EXIT_CLOCK_WINDOW,
    EXIT_ENV_FAIL,
    EXIT_GATE_SKIP,
    EXIT_HARD_FAIL,
    EXIT_LOCK_BUSY,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_UNKNOWN,
    NEWS_CATEGORIES,
    SECTOR_ID_MAP,
    TZ_SHANGHAI,
    WEEKDAYS_ZH,
)
from tools.lib.fetch_policy import (
    ProviderCircuitBreaker,
    call_with_retry,
    classify_news,
    dedupe_and_clean_news,
    is_finance_relevant,
    match_watchlist_tags,
    reset_push2_breaker,
)
from tools.lib.io_utils import FileLock, LockBusyError, atomic_write_json, compute_data_hash
from tools.lib.logger import JsonlLogger, redact_text
from tools.sources import adapters as default_adapters
from tools.sources.turnover import attach_prev_turnover


def _iso_now() -> str:
    return datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")


_DOTENV_LOADED = False
_DOTENV_CACHE: tuple[str, int, dict[str, str]] | None = None


def _load_dotenv(path: Path | None = None) -> None:
    """Populate missing process env vars from ``.env`` idempotently and non-destructively.

    Never overwrites non-empty process env vars; re-reads the file when it changes
    on disk, and re-checks missing env vars on every call so late repairs or
    ``_DOTENV_LOADED`` resets are honoured instead of permanently skipped.
    """
    global _DOTENV_LOADED, _DOTENV_CACHE
    env_path = Path(path) if path is not None else (ROOT / ".env")
    try:
        mtime_ns = env_path.stat().st_mtime_ns
    except OSError:
        _DOTENV_LOADED = False
        return
    env_key = str(env_path.resolve())
    cached = _DOTENV_CACHE
    if cached is not None and len(cached) == 3 and cached[0] == env_key and cached[1] == mtime_ns and _DOTENV_LOADED:
        values = cached[2]
    else:
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            _DOTENV_LOADED = False
            return
        values: dict[str, str] = {}
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("export "):
                s = s[len("export "):].strip()
            if "=" not in s:
                continue
            key, _, val = s.partition("=")
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                values[key] = val
        _DOTENV_CACHE = (env_key, mtime_ns, values)
        _DOTENV_LOADED = True
    for key, val in values.items():
        if not os.environ.get(key):
            os.environ[key] = val


def _ensure_utf8_stdio() -> None:
    """Force UTF-8 on stdout/stderr so Chinese output never crashes/mojibakes on
    Windows consoles that default to GBK (cp936). Idempotent and safe on 3.7+."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _prov(source: str, status: str, attempts: int = 1, latency_ms: int = 0, reason: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "source": source,
        "status": status,
        "fetched_at": _iso_now(),
        "attempts": attempts,
        "latency_ms": latency_ms,
    }
    if reason:
        entry["reason"] = reason[:240]
    return entry


def _attach_sub_provenance(entry: dict[str, Any] | None, adapters: Any, key: str) -> None:
    if not isinstance(entry, dict):
        return
    sub_all = getattr(adapters, "LAST_SUB_PROVENANCE", None)
    sub = sub_all.get(key) if isinstance(sub_all, Mapping) else None
    if isinstance(sub, dict) and sub:
        entry["sub_sources"] = dict(sub)


# Exact industry board names that cannot sit in config.yaml watchlist.alias
# because substring matching would pollute news/announcement tags (e.g. bare "证券").
_WATCHLIST_EXACT_BOARD_ALIASES: dict[str, tuple[str, ...]] = {
    "券商": ("证券",),
}


def build_watchlist_summary(
    cfg: dict[str, Any],
    sectors: list[dict[str, Any]],
    mainlines: list[dict[str, Any]],
    news_by_cat: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    wl_cfg = cfg.get("watchlist") or {}
    alias_map = wl_cfg.get("alias") or {}
    all_news = [item for cat in NEWS_CATEGORIES for item in news_by_cat.get(cat, [])]
    mainline_names = " ".join(m.get("name", "") for m in mainlines)
    out: list[dict[str, Any]] = []
    for sname in wl_cfg.get("sectors") or []:
        aliases = [sname] + list(alias_map.get(sname) or [])
        exact_boards = set(_WATCHLIST_EXACT_BOARD_ALIASES.get(sname) or ())
        matched = [
            s for s in sectors
            if any(a in s.get("name", "") for a in aliases)
            or str(s.get("name") or "").strip() in exact_boards
        ]
        chgs = [s["chg_pct"] for s in matched if s.get("chg_pct") is not None]
        avg_chg = round(sum(chgs) / len(chgs), 2) if chgs else None
        top = max(matched, key=lambda x: x["chg_pct"] if x.get("chg_pct") is not None else -999) if matched else None
        ncount = sum(
            1 for item in all_news
            if sname in (item.get("tags") or [])
        )
        in_ml = any(a in mainline_names for a in aliases) or any(
            str(m.get("name") or "").strip() in exact_boards for m in mainlines
        )
        out.append(
            {
                "id": SECTOR_ID_MAP.get(sname, sname),
                "name": sname,
                "matched_boards": [m["name"] for m in matched[:4]],
                "chg_pct": avg_chg,
                "leader_name": top.get("leader_name") if top else None,
                "leader_chg_pct": top.get("leader_chg_pct") if top else None,
                "news_count": ncount,
                "in_mainlines": in_ml,
            }
        )
    return out


def build_mainlines(
    cfg: dict[str, Any],
    sectors: list[dict[str, Any]],
    news_by_cat: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    ml_cfg = cfg.get("mainlines") or {}
    pin_top = list(ml_cfg.get("pin_top") or [])
    all_news = [item for cat in NEWS_CATEGORIES for item in news_by_cat.get(cat, [])]
    ranked: list[dict[str, Any]] = []
    for s in sectors:
        sname = s.get("name", "")
        if not sname:
            continue
        matched_ids = [
            n["id"] for n in all_news
            if sname[:2] in n.get("title", "") or sname in (n.get("tags") or [])
        ][:4]
        evidence = []
        if s.get("chg_pct") is not None:
            evidence.append(f"板块涨跌幅 {s['chg_pct']:+.2f}%")
        if s.get("leader_name"):
            evidence.append(f"领涨 {s['leader_name']}")
        raw_tags = match_watchlist_tags(sname, cfg.get("watchlist") or {}) or [sname]
        tags: list[str] = []
        for t in raw_tags:
            nt = "券商" if t == "证券" else t
            if nt and nt not in tags:
                tags.append(nt)
        ranked.append(
            {
                "rank": 0,
                "name": sname,
                "boards": [sname],
                "chg_pct": s.get("chg_pct"),
                "leaders": [s["leader_name"]] if s.get("leader_name") else [],
                "note": None,
                "tags": tags,
                "news_ids": matched_ids,
                "evidence": evidence,
                "_pin": 0 if any(p in sname or sname in p for p in pin_top) else 1,
            }
        )
    ranked.sort(key=lambda x: (x["_pin"], -(x["chg_pct"] if x["chg_pct"] is not None else -999)))
    # Mainlines must be built on a 口径 with real turnover and a leading stock; never
    # surface a row whose leader is unknown ("领涨 —").
    with_leader = [x for x in ranked if x.get("leaders") and x.get("chg_pct") is not None]
    picked = (with_leader or [x for x in ranked if x.get("chg_pct") is not None] or ranked)[:5]
    out = []
    for idx, item in enumerate(picked, 1):
        item.pop("_pin", None)
        item["rank"] = idx
        out.append(item)
    return out


def build_mapping(us: dict[str, Any] | None, jpkr: dict[str, Any] | None) -> list[dict[str, Any]]:
    mapping: list[dict[str, Any]] = []
    if us and us.get("indices"):
        for idx in us["indices"]:
            if idx.get("code") == "SOX" and idx.get("chg_pct") is not None:
                pct = idx["chg_pct"]
                direction = "positive" if pct > 0 else ("negative" if pct < 0 else "neutral")
                mapping.append(
                    {
                        "id": "sox_to_cn_semi",
                        "from": f"费半 {pct:+.2f}%",
                        "from_ref": "us.indices[SOX].chg_pct",
                        "to": "A股半导体设备、光模块",
                        "sectors": ["半导体设备", "光模块"],
                        "direction": direction,
                        "note": None,
                        "auto": True,
                    }
                )
    if jpkr and jpkr.get("nikkei_chg_pct") is not None:
        pct = jpkr["nikkei_chg_pct"]
        direction = "positive" if pct > 0 else ("negative" if pct < 0 else "neutral")
        mapping.append(
            {
                "id": "nikkei_to_cn_equip",
                "from": f"日经225 {pct:+.2f}%",
                "from_ref": "jpkr.nikkei_chg_pct",
                "to": "A股设备链",
                "sectors": ["半导体设备"],
                "direction": direction,
                "note": None,
                "auto": True,
            }
        )
    if jpkr and jpkr.get("kospi_chg_pct") is not None:
        pct = jpkr["kospi_chg_pct"]
        direction = "positive" if pct > 0 else ("negative" if pct < 0 else "neutral")
        mapping.append(
            {
                "id": "kospi_to_cn_mem",
                "from": f"KOSPI {pct:+.2f}%",
                "from_ref": "jpkr.kospi_chg_pct",
                "to": "A股存储链",
                "sectors": ["存储"],
                "direction": direction,
                "note": None,
                "auto": True,
            }
        )
    return mapping


def _compute_date_offset(published_at: str, issue_date: str) -> int:
    try:
        pd = date.fromisoformat(published_at[:10])
        iday = date.fromisoformat(issue_date)
        return (pd - iday).days
    except ValueError:
        return 0


def _parse_iso_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=TZ_SHANGHAI) if dt.tzinfo is None else dt


def run_fetch(
    *,
    issue_date: date,
    edition: str,
    cfg: dict[str, Any],
    cal: TradingCalendar,
    now: datetime,
    out_path: Path | None = None,
    log_dir: Path | None = None,
    lock_dir: Path | None = None,
    skip_gate: bool = False,
    allow_late: bool = False,
    echo_log: bool = False,
    adapters: Any = default_adapters,
    backoff: tuple[float, ...] = (0.8, 2.4),
    sleep_fn=None,
    label: str | None = None,
) -> tuple[int, dict[str, Any] | None]:
    import time as _time

    sleep = sleep_fn or _time.sleep
    run_id = uuid.uuid4().hex[:8]
    date_str = issue_date.isoformat()
    slot_str = EDITION_SLOTS[edition]
    log_file = (log_dir or (ROOT / ".runtime" / "logs" / date_str)) / f"{edition}-{run_id}.jsonl"
    logger = JsonlLogger(log_file, run_id=run_id, issue_date=date_str, slot=edition, echo_stdout=echo_log)

    lock_file = (lock_dir or (ROOT / ".runtime" / "locks")) / f"{date_str}-{edition}.lock"
    try:
        lock = FileLock(lock_file, stale_seconds=1800)
        lock.acquire()
        if lock.reclaimed_stale:
            logger.emit(stage="lock", event="reclaimed_stale_lock", message=f"reclaimed stale lock {lock_file.name}")
    except LockBusyError as exc:
        logger.emit(level="WARN", stage="lock", event="lock_busy", outcome="skip", error_code="50", message=str(exc))
        return EXIT_LOCK_BUSY, None

    _run_scope = None
    try:
        reset_push2_breaker()
        _scope_factory = getattr(adapters, "fetch_run_scope", None)
        if callable(_scope_factory):
            _run_scope = _scope_factory()
            _run_scope.__enter__()
        if skip_gate:
            win_from, win_to = compute_window(issue_date, edition, cal)
            is_td = cal.is_trading_day(issue_date)
            closed_days = cal.consecutive_closed_days(issue_date)
            cal_src = cal.source
            late_flag = False
            logger.emit(stage="gate", event="gate_skipped", message="--skip-gate enabled")
        else:
            gate = resolve_gate(
                issue_date=issue_date,
                edition=edition,
                now=now,
                cal=cal,
                schedule_cfg=cfg.get("schedule"),
                allow_late=allow_late,
            )
            logger.emit(
                level="INFO" if gate.allowed else "WARN",
                stage="gate",
                event="gate_resolved",
                outcome="allow" if gate.allowed else "skip",
                error_code="" if gate.allowed else str(gate.exit_code),
                message=gate.reason,
            )
            if not gate.allowed:
                return gate.exit_code, None
            win_from, win_to = gate.window_from, gate.window_to
            is_td = gate.is_trading_day
            closed_days = gate.consecutive_closed_days
            cal_src = gate.calendar_source
            late_flag = gate.late

        breaker = ProviderCircuitBreaker(failure_threshold=3)
        provenance: dict[str, dict[str, Any]] = {}
        degraded_reasons: list[str] = []

        # 1. A-share indices: static build de-push2 — Tencent qt.gtimg.cn primary,
        # direct Sina hq.sinajs.cn (Referer) backup. Legacy adapters-only namespaces
        # without the new hooks keep their legacy chain for injected test doubles.
        # Circuit breaker keys are per upstream service so one site's block/captcha
        # never cascades to THS, CLS, or an unrelated fallback endpoint.
        indices: list[dict[str, Any]] = []
        idx_chain: list[tuple[str, str, Any]] = []
        if callable(getattr(adapters, "fetch_indices_tencent", None)):
            idx_chain.append(("tencent.gtimg", "tencent_gtimg", lambda: adapters.fetch_indices_tencent(date_str)))
        if callable(getattr(adapters, "fetch_indices_sina", None)):
            idx_chain.append(("sina.hq", "sina_hq", lambda: adapters.fetch_indices_sina(date_str)))
        if not idx_chain:
            idx_chain = [
                ("akshare.index_zh_spot_em", "eastmoney_push2", lambda: adapters.fetch_indices_akshare(date_str)),
                ("easyquotation.sina", "easyquotation_sina", lambda: adapters.fetch_indices_easyquotation(date_str)),
                ("akshare.index_zh_daily_em", "eastmoney_push2his", lambda: adapters.fetch_indices_akshare_daily(date_str)),
            ]
        for prov_name, circuit_key, fn in idx_chain:
            try:
                res, attempts, lat = call_with_retry(
                    circuit_key, fn, retries=1, backoff=backoff, breaker=breaker, sleep_fn=sleep
                )
                indices = res
                status = "ok" if prov_name == idx_chain[0][0] else "fallback"
                provenance["a_share.indices"] = _prov(prov_name, status, attempts, lat)
                logger.emit(stage="fetch", event="indices", provider=prov_name, attempt=attempts, duration_ms=lat, outcome=status, counts={"indices": len(indices)})
                break
            except Exception as exc:
                logger.emit(level="WARN", stage="fetch", event="indices_fail", provider=prov_name, outcome="error", message=str(exc))
                degraded_reasons.append(f"indices:{prov_name}")
        if not indices:
            provenance["a_share.indices"] = _prov("none", "unavailable", 0, 0, reason="all index providers failed")

        # 2. A-share sectors (THS primary upstream)
        sectors: list[dict[str, Any]] = []
        try:
            _sector_fn = getattr(adapters, "fetch_sectors_full", None) or adapters.fetch_sectors_akshare
            sectors, attempts, lat = call_with_retry(
                "ths", lambda: _sector_fn(), retries=1, backoff=backoff, breaker=breaker, sleep_fn=sleep
            )
            sec_meta = getattr(adapters, "SECTORS_RUN_META", None)
            sec_status = sec_meta.get("status", "ok") if isinstance(sec_meta, Mapping) else "ok"
            if sec_status not in ("ok", "fallback"):
                sec_status = "ok"
            provenance["a_share.sectors"] = _prov("adapters.fetch_sectors_full", sec_status, attempts, lat)
            _attach_sub_provenance(provenance["a_share.sectors"], adapters, "sectors")
            logger.emit(stage="fetch", event="sectors", provider="ths", attempt=attempts, duration_ms=lat, outcome=sec_status, counts={"sectors": len(sectors)})
        except Exception as exc:
            provenance["a_share.sectors"] = _prov("akshare.stock_board_industry_summary_ths", "unavailable", 1, 0, reason=str(exc))
            logger.emit(level="WARN", stage="fetch", event="sectors_fail", provider="ths", outcome="error", message=str(exc))

        # 3. Breadth: static build primary CLS emotion (涨停口径含 ST up_num),
        # fallback CLS limit_pool_cls / Tencent snapshot / legulegu cold backup.
        breadth: dict[str, Any] = {
            "up": None, "down": None, "flat": None, "limit_up": None,
            "limit_down": None, "limit_broken": None, "limit_up_estimated": False, "total_stocks": None,
            "limit_up_ex_st": None, "paused": None,
        }
        breadth_fn = getattr(adapters, "fetch_breadth_full", None)
        if not callable(breadth_fn):
            breadth_fn = adapters.fetch_breadth_akshare
            breadth_circuit = "legulegu"
        else:
            breadth_circuit = "breadth_chain"
        try:
            breadth, attempts, lat = call_with_retry(
                breadth_circuit, lambda: breadth_fn(), retries=1, backoff=backoff, breaker=breaker, sleep_fn=sleep
            )
            b_src = str(breadth.get("source") or "cls")
            b_status = "ok" if b_src in ("cls", "akshare.stock_market_activity_legu") else "fallback"
            provenance["a_share.breadth"] = _prov(b_src, b_status, attempts, lat)
            logger.emit(stage="fetch", event="breadth", provider=b_src, attempt=attempts, duration_ms=lat, outcome=b_status, counts={"up": breadth.get("up"), "down": breadth.get("down"), "limit_up": breadth.get("limit_up")})
        except Exception as exc:
            provenance["a_share.breadth"] = _prov("cls+cls_pool+legulegu", "unavailable", 1, 0, reason=str(exc))
            logger.emit(level="WARN", stage="fetch", event="breadth_fail", provider="cls_breadth", outcome="error", message=str(exc))

        # 4. Sentiment (zt/zbgc pools)
        sentiment: dict[str, Any] = {
            "money_effect_pct": None, "seal_rate_pct": None, "max_streak": None,
            "limit_up_count": breadth.get("limit_up"), "limit_broken": None,
        }
        try:
            sentiment, attempts, lat = call_with_retry(
                "eastmoney_push2ex", lambda: adapters.fetch_sentiment_akshare(date_str, breadth.get("limit_up")), retries=0, backoff=backoff, breaker=breaker, sleep_fn=sleep
            )
            if sentiment.get("limit_broken") is not None:
                breadth["limit_broken"] = sentiment["limit_broken"]
            provenance["a_share.sentiment"] = _prov("akshare.stock_zt_pool_em", "ok", attempts, lat)
        except Exception as exc:
            provenance["a_share.sentiment"] = _prov("akshare.stock_zt_pool_em", "unavailable", 1, 0, reason=str(exc))
            logger.emit(level="WARN", stage="fetch", event="sentiment_fail", provider="akshare", outcome="error", message=str(exc))
        # Non-EM fallback seal_rate from real CLS breadth fields when push2ex pools unavailable.
        if sentiment.get("limit_broken") is None and breadth.get("limit_broken") is not None:
            sentiment["limit_broken"] = breadth["limit_broken"]
        if (
            sentiment.get("seal_rate_pct") is None
            and isinstance(breadth.get("limit_up"), (int, float)) and not isinstance(breadth.get("limit_up"), bool)
            and isinstance(sentiment.get("limit_broken"), (int, float)) and not isinstance(sentiment.get("limit_broken"), bool)
        ):
            lu = breadth["limit_up"]
            lb = sentiment["limit_broken"]
            if (lu + lb) > 0:
                sentiment["seal_rate_pct"] = round(lu / (lu + lb) * 100.0, 1)

        # 5. Capital (main flow + hsgt/north)
        # 主力净流入低频降级链: tencent.market_snapshot -> push2his fflow -> akshare -> efinance
        # （见 adapters.fetch_fund_flow_akshare 注释；绝不进 60s 轮询，不放南向）。
        # 北向单日净买入自 2024-08 停披露: north_net_yi 保持 null/unavailable 并写明原因，
        # 成交额替代口径另存 north_turnover_yi，绝不伪造、不补 0。
        capital: dict[str, Any] = {
            "main_net_yi": None, "main_net_pct": None,
            "main_net_source": None, "main_net_caliber": None,
            "north_net_yi": None, "north_available": False,
            "north_status": "unavailable",
            "north_reason": "2024-08-19 起交易所停止披露北向单日净买入额（接口返回 0/null），净买入口径不可得，故标 null 不补 0",
            "north_turnover_yi": None,
            "south_net_yi": None, "hsgt_turnover_yi": None,
        }
        try:
            capital, attempts, lat = call_with_retry(
                "fund_flow", lambda: adapters.fetch_fund_flow_akshare(), retries=0, backoff=backoff, breaker=breaker, sleep_fn=sleep
            )
            main_ok = capital.get("main_net_yi") is not None
            north_to_ok = capital.get("north_turnover_yi") is not None
            cap_src = str(capital.get("main_source") or "akshare.stock_fund_flow_market_em")
            if main_ok:
                provenance["a_share.capital"] = _prov(cap_src, "ok", attempts, lat)
            else:
                cap_reason = next(
                    (c.get("reason") for c in (capital.get("main_degrade_chain") or []) if c.get("reason")),
                    "main flow unavailable",
                )
                if north_to_ok:
                    # main_net_yi is no longer displayed in the UI; keep provenance honest
                    # without flagging the whole issue partial while north turnover is available.
                    to_src = str(capital.get("north_turnover_source") or "eastmoney.datacenter.north_turnover")
                    provenance["a_share.capital"] = _prov(
                        to_src, "fallback", attempts, lat, reason=f"main flow unavailable: {cap_reason}"
                    )
                else:
                    provenance["a_share.capital"] = _prov(cap_src, "unavailable", attempts, lat, reason=str(cap_reason))
            logger.emit(
                stage="fetch", event="capital", provider=cap_src, attempt=attempts, duration_ms=lat,
                counts={"main_net_yi": capital.get("main_net_yi"), "north_status": capital.get("north_status"),
                        "north_turnover_yi": capital.get("north_turnover_yi")},
            )
        except Exception as exc:
            provenance["a_share.capital"] = _prov("tencent.market_snapshot+eastmoney.push2his+akshare+efinance", "unavailable", 1, 0, reason=str(exc))
            logger.emit(level="WARN", stage="fetch", event="capital_fail", provider="fund_flow", outcome="error", message=str(exc))

        # 6. News (CLS primary -> Eastmoney fallback; failure degrades without blocking)
        raw_news: list[dict[str, Any]] = []
        news_status = "unavailable"
        news_chain: list[tuple[str, Any]] = []
        if hasattr(adapters, "fetch_news_multi"):
            news_chain.append(("news_multi", lambda: adapters.fetch_news_multi(300)))
        news_chain.append(("cls", lambda: adapters.fetch_news_cls()))
        news_chain.append(("em_news", lambda: adapters.fetch_news_em()))
        for prov_name, fn in news_chain:
            try:
                raw_news, attempts, lat = call_with_retry(
                    prov_name, fn, retries=1, backoff=backoff, breaker=breaker, sleep_fn=sleep
                )
                news_status = "fallback" if prov_name == "em_news" else "ok"
                _label = {
                    "news_multi": "news_cn.collect_news",
                    "cls": "akshare.stock_news_global_cls",
                    "em_news": "akshare.stock_news_global_em",
                }[prov_name]
                provenance["news.flash"] = _prov(_label, news_status, attempts, lat)
                if prov_name == "news_multi":
                    _attach_sub_provenance(provenance["news.flash"], adapters, "news")
                logger.emit(stage="fetch", event="news", provider=prov_name, attempt=attempts, duration_ms=lat, counts={"raw": len(raw_news)})
                break
            except Exception as exc:
                logger.emit(level="WARN", stage="fetch", event="news_fail", provider=prov_name, outcome="error", message=str(exc))
        if not raw_news:
            provenance["news.flash"] = _prov("none", "unavailable", 0, 0, reason="news providers failed")

        # 6b. Company announcements (CNINFO + EM notices) merged as company news rows
        if hasattr(adapters, "fetch_announcements_multi"):
            try:
                ann_rows = adapters.fetch_announcements_multi(date_str)
                if ann_rows:
                    raw_news.extend(ann_rows)
                    provenance["news.company"] = _prov("cninfo+em_notice", "ok", 1, 0)
                    _attach_sub_provenance(provenance["news.company"], adapters, "announcements")
                    logger.emit(stage="fetch", event="announcements", provider="cninfo+em", counts={"announcements": len(ann_rows)})
                else:
                    ann_sub = (getattr(adapters, "LAST_SUB_PROVENANCE", None) or {}).get("announcements")
                    if isinstance(ann_sub, dict) and ann_sub:
                        provenance["news.company"] = _prov("cninfo+em_notice", "unavailable", 1, 0, reason="no announcements returned")
                        provenance["news.company"]["sub_sources"] = dict(ann_sub)
            except Exception as exc:
                provenance["news.company"] = _prov("cninfo+em_notice", "unavailable", 1, 0, reason=str(exc))
                _attach_sub_provenance(provenance["news.company"], adapters, "announcements")
                logger.emit(level="WARN", stage="fetch", event="announcements_fail", provider="cninfo+em", outcome="error", message=str(exc))

        cleaned_news, dropped_dups = dedupe_and_clean_news(raw_news, max_items=max(len(raw_news), 300))
        news_cfg = ((cfg.get("sources") or {}).get("news") or {})
        finance_gate = bool(news_cfg.get("finance_gate", True))
        keep_sources = news_cfg.get("finance_whitelist") or None
        dropped_nonfinance = 0
        dropped_out_of_window = 0
        win_from_dt = _parse_iso_dt(win_from)
        win_to_dt = _parse_iso_dt(win_to)
        news_by_cat: dict[str, list[dict[str, Any]]] = {c: [] for c in NEWS_CATEGORIES}
        wl_cfg = cfg.get("watchlist") or {}
        for item in cleaned_news:
            forced_cat = item.get("_force_cat")
            # Strict issue-window filter: timed rows must fall inside
            # [window.from, window.to]. Day-level rows without a real clock time
            # (announcements / list pages stamped T00:00) are kept when their
            # calendar date overlaps the window's dates (morning spans prev_td
            # 15:00 -> issue_date 08:15, single spans prev_td 15:00 -> 18:00),
            # instead of a bare "issue date" check. Original time field is kept.
            pa = str(item.get("published_at") or "")
            day_level = len(pa) == 10 or "T00:00" in pa
            if day_level:
                try:
                    row_day = date.fromisoformat(pa[:10])
                except ValueError:
                    dropped_out_of_window += 1
                    continue
                if win_from_dt is None or win_to_dt is None or not (win_from_dt.date() <= row_day <= win_to_dt.date()):
                    dropped_out_of_window += 1
                    continue
            else:
                dt = _parse_iso_dt(pa)
                if dt is None or win_from_dt is None or win_to_dt is None or not (win_from_dt <= dt <= win_to_dt):
                    dropped_out_of_window += 1
                    continue
            # Curated company filings (announcements) are always finance; only gate
            # unforced flash/generic rows. Gate drops non-finance social/political noise.
            if finance_gate and not forced_cat and not is_finance_relevant(
                item.get("title", ""), item.get("raw") or "", item.get("source", ""),
                keep_sources=keep_sources,
            ):
                dropped_nonfinance += 1
                continue
            cat = forced_cat or classify_news(item["title"], item.get("raw") or "")
            item.pop("_force_cat", None)
            item["date_offset"] = _compute_date_offset(item.get("published_at", ""), date_str)
            item["tags"] = match_watchlist_tags(f"{item['title']} {item.get('raw') or ''}", wl_cfg)
            item["note"] = None
            item["importance"] = 1 if cat == "policy" else (2 if item["tags"] else 3)
            news_by_cat[cat].append(item)

        if finance_gate:
            gate_prov = _prov("is_finance_relevant", "ok", 1, 0)
            gate_prov["dropped_nonfinance"] = dropped_nonfinance
            provenance["news.finance_gate"] = gate_prov
            logger.emit(stage="fetch", event="news_finance_gate", outcome="ok",
                        counts={"cleaned": len(cleaned_news), "dropped_nonfinance": dropped_nonfinance})
        if dropped_out_of_window:
            logger.emit(stage="fetch", event="news_window_filter", outcome="ok",
                        counts={"dropped_out_of_window": dropped_out_of_window})

        news_counts = {c: len(news_by_cat[c]) for c in NEWS_CATEGORIES}
        news_counts["total"] = sum(news_counts.values())
        news_obj_status = "ok" if news_counts["total"] > 0 and news_status == "ok" else ("partial" if news_counts["total"] > 0 else "degraded")

        # 7. Overseas (yfinance primary -> akshare global fallback)
        us_obj: dict[str, Any] | None = None
        jpkr_obj: dict[str, Any] | None = None
        ov_cfg = ((cfg.get("sources") or {}).get("overseas") or {}).get("symbols")
        ov_chain: list[tuple[str, str, Any]] = []
        if hasattr(adapters, "fetch_overseas_multi_chain"):
            ov_chain.append(("multi_source", "overseas_multi", lambda: adapters.fetch_overseas_multi_chain(ov_cfg)))
        ov_chain.append(("yfinance", "yfinance", lambda: adapters.fetch_overseas_yfinance(ov_cfg)))
        if hasattr(adapters, "fetch_overseas_akshare"):
            ov_chain.append(("akshare.global", "akshare_global", lambda: adapters.fetch_overseas_akshare()))
        for prov_name, circuit_key, fn in ov_chain:
            try:
                (us_obj, jpkr_obj), attempts, lat = call_with_retry(
                    circuit_key, fn, retries=0 if prov_name in ("yfinance", "multi_source") else 1, backoff=backoff, breaker=breaker, sleep_fn=sleep
                )
                status = "ok" if prov_name in ("multi_source", "yfinance") else "fallback"
                provenance["us"] = _prov(prov_name, status if us_obj else "unavailable", attempts, lat)
                provenance["jpkr"] = _prov(prov_name, status if jpkr_obj else "unavailable", attempts, lat)
                if prov_name == "multi_source":
                    _attach_sub_provenance(provenance["us"], adapters, "overseas")
                    _attach_sub_provenance(provenance["jpkr"], adapters, "overseas")
                logger.emit(stage="fetch", event="overseas", provider=prov_name, attempt=attempts, duration_ms=lat, outcome=status, counts={"us": len((us_obj or {}).get("indices") or []), "has_jpkr": bool(jpkr_obj)})
                break
            except Exception as exc:
                logger.emit(level="WARN", stage="fetch", event="overseas_fail", provider=prov_name, outcome="error", message=str(exc))
        if us_obj is None and "us" not in provenance:
            provenance["us"] = _prov("none", "unavailable", 0, 0, reason="all overseas providers failed")
        if jpkr_obj is None and "jpkr" not in provenance:
            provenance["jpkr"] = _prov("none", "unavailable", 0, 0, reason="all overseas providers failed")

        # Check minimum viable threshold: need at least A-share indices OR (news + overseas)
        has_indices = len(indices) >= 3
        has_news = news_counts["total"] > 0
        has_overseas = bool(us_obj or jpkr_obj)
        if not (has_indices or (has_news and has_overseas) or has_news):
            logger.emit(level="ERROR", stage="fetch", event="below_threshold", outcome="hard_fail", error_code="30", message="all core datasets unavailable")
            return EXIT_HARD_FAIL, None

        # Turnover = sh (000001) + sz (399001) ONLY (no double counting).
        # 深证成指 is no longer a displayed/fetched index, so its amount comes from
        # the dedicated turnover adapter hook when the index rows lack it.
        by_code = {i["code"]: i for i in indices}
        sh_amt = by_code.get("000001", {}).get("amount_yi")
        sz_amt = by_code.get("399001", {}).get("amount_yi")
        if sh_amt is None or sz_amt is None:
            amount_fn = getattr(adapters, "fetch_turnover_amounts", None)
            if amount_fn:
                try:
                    got_amt = amount_fn()
                except Exception as exc:
                    logger.emit(level="WARN", stage="fetch", event="turnover_amounts_fail", outcome="error", message=str(exc))
                    got_amt = None
                if isinstance(got_amt, dict):
                    if sh_amt is None:
                        sh_amt = got_amt.get("sh_yi")
                    if sz_amt is None:
                        sz_amt = got_amt.get("sz_yi")
        def _pos_finite_amt(v: Any) -> bool:
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0

        total_yi = None
        if _pos_finite_amt(sh_amt) and _pos_finite_amt(sz_amt):
            _amt_sum = sh_amt + sz_amt
            if math.isfinite(_amt_sum):
                total_yi = round(_amt_sum, 1)
        turnover = {"total_yi": total_yi, "prev_yi": None, "chg_pct": None, "scope": "sh_sz"}
        # Previous trading day SH+SZ turnover: Eastmoney klines, official exchange fallback.
        # On closed days / pre-open quotes, index session_date equals cal.prev_trading_day(issue_date),
        # so shift prev_td strictly before current_session_date to avoid same-day cross-caliber diffs.
        # Any failure or remaining same-day conflict leaves prev_yi/chg_pct as None — never fake a diff.
        current_session_date: date | None = None
        for sd_raw in [by_code.get("000001", {}).get("session_date")] + [i.get("session_date") for i in indices]:
            if not sd_raw:
                continue
            try:
                current_session_date = date.fromisoformat(str(sd_raw)[:10])
                break
            except ValueError:
                continue
        orig_prev_td = cal.prev_trading_day(issue_date)
        prev_td = orig_prev_td
        shift_note: str | None = None
        if current_session_date is not None and prev_td is not None and current_session_date == prev_td:
            strict_prev = cal.prev_trading_day(current_session_date)
            if strict_prev is not None:
                shift_note = (
                    f"current turnover session_date={current_session_date.isoformat()} matched "
                    f"prev_td={prev_td.isoformat()}; shifted to {strict_prev.isoformat()}"
                )
            else:
                shift_note = (
                    f"same-day conflict: current turnover session_date={current_session_date.isoformat()} "
                    f"equals prev_td={prev_td.isoformat()} and no strictly preceding trading day available"
                )
            prev_td = strict_prev
        try:
            if current_session_date is not None and _pos_finite_amt(turnover.get("total_yi")):
                from tools.sources import turnover as _turnover_mod

                rec_fn = getattr(_turnover_mod, "record_today_turnover", None)
                if callable(rec_fn):
                    try:
                        rec_fn(
                            turnover["total_yi"],
                            sh_amt if _pos_finite_amt(sh_amt) else None,
                            sz_amt if _pos_finite_amt(sz_amt) else None,
                            session_date=current_session_date,
                            full_day=(not is_td or edition != "morning"),
                        )
                    except Exception as rec_exc:  # noqa: BLE001 - local cache write is best effort
                        logger.emit(level="WARN", stage="fetch", event="turnover_snapshot_write_fail", outcome="degraded", message=str(rec_exc)[:160])
            if prev_td is not None:
                attach_prev_turnover(turnover, prev_td)
            prev_date_raw = turnover.get("prev_date")
            stale_prev = False
            if prev_date_raw and prev_td is not None:
                raw_s = str(prev_date_raw).strip()
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_s):
                    stale_prev = True
                else:
                    try:
                        prev_d = date.fromisoformat(raw_s)
                        stale_prev = prev_d < prev_td or prev_d > issue_date
                    except ValueError:
                        stale_prev = True
            stale_current = bool(
                current_session_date is not None
                and orig_prev_td is not None
                and current_session_date < orig_prev_td
            )
            if current_session_date is not None and prev_date_raw == current_session_date.isoformat():
                conflict_reason = (
                    f"same-day cross-caliber conflict suppressed: turnover session_date="
                    f"{current_session_date.isoformat()} equals prev_date={turnover.get('prev_date')}"
                )
                turnover["prev_yi"] = None
                turnover["chg_pct"] = None
                turnover.pop("prev_date", None)
                turnover.pop("prev_source", None)
                provenance["a_share.turnover_prev"] = _prov(
                    "local_snapshot+tencent_kline+sse_szse", "unavailable", 1, 0, reason=conflict_reason
                )
            elif stale_prev or stale_current:
                reasons: list[str] = []
                if stale_current and current_session_date is not None and orig_prev_td is not None:
                    reasons.append(
                        f"stale current session_date={current_session_date.isoformat()} < prev_td={orig_prev_td.isoformat()}"
                    )
                if stale_prev:
                    reasons.append(
                        f"stale prev turnover date={prev_date_raw} < expected prev_td={prev_td.isoformat() if prev_td else 'n/a'}"
                    )
                turnover["prev_yi"] = None
                turnover["chg_pct"] = None
                turnover.pop("prev_date", None)
                turnover.pop("prev_source", None)
                provenance["a_share.turnover_prev"] = _prov(
                    "local_snapshot+tencent_kline+sse_szse", "unavailable", 1, 0, reason="; ".join(reasons)
                )
            elif turnover.get("prev_yi") is not None:
                # Use a stable chain label so cold fallback fetch vs warm local-snapshot hit
                # hash identically (upstream detail stays in cache/turnover JSON snapshots).
                turnover["prev_source"] = "local_snapshot+tencent_kline+ths_kline+sse_szse"
                provenance["a_share.turnover_prev"] = _prov(
                    turnover["prev_source"], "ok", 1, 0, reason=shift_note
                )
            else:
                provenance["a_share.turnover_prev"] = _prov(
                    "local_snapshot+tencent_kline+sse_szse", "unavailable", 1, 0,
                    reason=shift_note or f"prev turnover unavailable for {prev_td.isoformat() if prev_td else 'n/a'}",
                )
        except Exception as exc:
            provenance["a_share.turnover_prev"] = _prov("local_snapshot+tencent_kline+sse_szse", "unavailable", 1, 0, reason=str(exc))
        logger.emit(stage="fetch", event="turnover", counts={"total_yi": turnover["total_yi"], "prev_yi": turnover["prev_yi"], "chg_pct": turnover["chg_pct"]})

        # Compute money_effect_pct from breadth when missing
        if sentiment.get("money_effect_pct") is None and breadth.get("up") is not None and breadth.get("total_stocks"):
            if breadth["total_stocks"] > 0:
                sentiment["money_effect_pct"] = round(breadth["up"] / breadth["total_stocks"] * 100.0, 1)

        lead = by_code.get("000001") or (indices[0] if indices else None)
        lead_index = (
            {"code": lead["code"], "name": lead["name"], "value": lead["value"], "chg_pct": lead["chg_pct"]}
            if lead else {"code": "000001", "name": "上证指数", "value": None, "chg_pct": None}
        )

        market_session = "closed_holiday" if not is_td else ("pre_open" if edition == "morning" else "closed_after")
        overview = {
            "lead_index": lead_index,
            "turnover_total_yi": turnover["total_yi"],
            "turnover_chg_pct": turnover["chg_pct"],
            "breadth": {
                "up": breadth.get("up"),
                "down": breadth.get("down"),
                "flat": breadth.get("flat"),
                "limit_up": breadth.get("limit_up"),
                "limit_down": breadth.get("limit_down"),
            },
            "capital": {
                "main_net_yi": capital.get("main_net_yi"),
                "north_net_yi": capital.get("north_net_yi"),
                "north_status": capital.get("north_status"),
            },
            "sentiment": {
                "money_effect_pct": sentiment.get("money_effect_pct"),
                "seal_rate_pct": sentiment.get("seal_rate_pct"),
                "max_streak": sentiment.get("max_streak"),
            },
            "market_session": market_session,
        }

        mainlines = build_mainlines(cfg, sectors, news_by_cat)
        watchlist_sectors = build_watchlist_summary(cfg, sectors, mainlines, news_by_cat)
        mapping = build_mapping(us_obj, jpkr_obj)

        # Best-effort extras (concept boards, fund flow, 龙虎榜, 跌停池, 两融). Never blocks.
        try:
            extras_fn = getattr(adapters, "fetch_market_extras", None)
            if callable(extras_fn):
                ep = inspect.signature(extras_fn).parameters
                has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in ep.values())
                ekw: dict[str, Any] = {}
                if "issue_date" in ep or has_varkw:
                    ekw["issue_date"] = issue_date
                if "calendar" in ep or has_varkw:
                    ekw["calendar"] = cal
                market_extras = extras_fn(**ekw)
            else:
                market_extras = {}
        except Exception as exc:
            market_extras = {}
            logger.emit(level="WARN", stage="fetch", event="market_extras_fail", outcome="error", message=str(exc))
        extras_sub = (getattr(adapters, "LAST_SUB_PROVENANCE", None) or {}).get("market_extras")
        if isinstance(extras_sub, dict) and extras_sub:
            statuses = {v.get("status") for v in extras_sub.values() if isinstance(v, dict)}
            me_status = "ok" if "ok" in statuses else ("fallback" if "fallback" in statuses else "unavailable")
            me_entry = _prov("market_cn_extra", me_status, 1, 0)
            me_entry["sub_sources"] = dict(extras_sub)
            me_entry["best_effort"] = True
            provenance["a_share.market_extras"] = me_entry

        # Determine overall data_status
        prov_statuses = {v.get("status") for v in provenance.values() if not v.get("best_effort")}
        if "unavailable" in prov_statuses or "stale" in prov_statuses or not has_indices or news_obj_status != "ok":
            data_status = "partial"
            exit_code = EXIT_PARTIAL
        else:
            data_status = "ok"
            exit_code = EXIT_OK

        notes = [
            "两市成交额为沪深两市（上证+深证）合计，不含北交所；创业板、科创50 为所属市场子集，不参与加总。",
            "A股指数静态构建主源为腾讯 qt.gtimg.cn（含 is_stale 标志与成交额），与新浪 hq.sinajs.cn 互备，不走东财 push2。",
            "市场宽度与涨停家数主源为财联社 emotion（limit_up 采用含 ST 口径 up_num，另附 limit_up_ex_st 不含 ST 供参考）。",
            "主力净流入主源为腾讯 market_snapshot 沪深聚合（main_net_source=tencent，腾讯主力口径 ≠ 东财口径，绝不混比），低频降级参考东财 push2his fflow 等。",
            "2024-08-19 起北向资金不再披露单日净买入额，north_net_yi 标 null/unavailable 不补 0；北向成交额见 north_turnover_yi（非净买入口径，datacenter 失败时 HKEX 官方日统计兜底），资金卡不放南向。",
        ]
        if late_flag:
            notes.append("本期为补跑/非标准窗口抓取，数据截止时间以 generated_at 为准。")

        data: dict[str, Any] = {
            "meta": {
                "schema_version": "1.0",
                "issue_id": f"{date_str}.{edition}",
                "issue_date": date_str,
                "weekday": WEEKDAYS_ZH[issue_date.weekday()],
                "edition": edition,
                "slot": slot_str,
                "is_trading_day": is_td,
                "calendar_source": cal_src,
                "consecutive_closed_days": closed_days,
                "generated_at": _iso_now(),
                "timezone": "Asia/Shanghai",
                "window": {"from": win_from, "to": win_to},
                "data_status": data_status,
                "market_session": market_session,
                "label": label,
                "disclaimer": DEMO_DISCLAIMER if (label and "DEMO" in label) else DISCLAIMER_TEXT,
                "provenance": provenance,
                "notes": notes,
            },
            "overview": overview,
            "a_share": {
                "indices": indices,
                "sectors": sectors,
                "turnover": turnover,
                "breadth": breadth,
                "capital": capital,
                "sentiment": sentiment,
            },
            "watchlist_sectors": watchlist_sectors,
            "mainlines": mainlines,
            "us": us_obj,
            "jpkr": jpkr_obj,
            "mapping": mapping,
            "market_extras": market_extras,
            "overseas_extras": dict(getattr(adapters, "LAST_OVERSEAS_EXTRAS", None) or {}),
            "news": {
                **news_by_cat,
                "counts": news_counts,
                "status": news_obj_status,
                "window": {"from": win_from, "to": win_to},
                "dropped_duplicates": dropped_dups,
                "dropped_nonfinance": dropped_nonfinance,
                "dropped_out_of_window": dropped_out_of_window,
            },
            "archive": {
                "prev_issue": None,
                "next_issue": None,
                "index_ref": "archive/index.json",
            },
        }
        # 今日要闻：LLM 精评（失败显式标记 failed，页面显示失败横幅，不回退机械摘要）
        try:
            from tools.rank_news import rank_news_data

            news_rank, _rank_decisions = rank_news_data(data, cfg)
            data["news_rank"] = news_rank
            data["news_rank_ids"] = [
                str(nid)
                for item in news_rank.get("items", [])
                for nid in (item.get("ids") or [])
            ]
            logger.emit(stage="fetch", event="news_rank",
                        outcome=("ok" if news_rank.get("mode") != "failed" else "error"),
                        counts={"items": news_rank.get("count", 0), "mode": news_rank.get("mode")})
        except Exception as exc:  # noqa: BLE001 - ranking failure must never block publication
            data["news_rank"] = {
                "items": [], "generated_at": _iso_now(), "count": 0,
                "mode": "failed", "llm_available": False,
                "status": "error", "fallback_reason": "rank_error",
                "error": redact_text(str(exc), 200),
            }
            data["news_rank_ids"] = []
            logger.emit(level="WARN", stage="fetch", event="news_rank_fail", outcome="error", message=str(exc))

        data["meta"]["content_hash"] = compute_data_hash(data)

        target = out_path or (ROOT / "data" / "fetched" / date_str[:4] / date_str[5:7] / f"{date_str}-{edition}.json")
        atomic_write_json(target, data)
        run_summary = {
            "run_id": run_id,
            "issue_id": data["meta"]["issue_id"],
            "exit_code": exit_code,
            "data_status": data_status,
            "out_path": str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else target.name,
            "indices_count": len(indices),
            "sectors_count": len(sectors),
            "news_total": news_counts["total"],
            "has_us": bool(us_obj),
            "has_jpkr": bool(jpkr_obj),
        }
        if lock_dir is None:
            atomic_write_json(ROOT / ".runtime" / "runs" / f"latest-{date_str}-{edition}.json", run_summary)
        logger.emit(
            stage="done",
            event="fetch_complete",
            outcome=data_status,
            counts={"indices": len(indices), "sectors": len(sectors), "news": news_counts["total"]},
            quality=data_status,
            message=f"exit={exit_code} status={data_status}",
        )
        return exit_code, data
    finally:
        if _run_scope is not None:
            _run_scope.__exit__(None, None, None)
        lock.release()


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Fetch AI Finance Daily data")
    parser.add_argument("--date", dest="issue_date", default=datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d"))
    parser.add_argument("--slot", choices=["morning", "evening", "single"], default="evening")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--out", default=None)
    parser.add_argument("--skip-gate", action="store_true")
    parser.add_argument("--allow-late", action="store_true")
    parser.add_argument("--refresh-calendar", action="store_true")
    parser.add_argument("--echo-log", action="store_true")
    parser.add_argument("--label", default=None)
    args = parser.parse_args(argv)

    _load_dotenv()
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"ERROR config: {exc}", file=sys.stderr)
        return EXIT_ENV_FAIL

    try:
        iday = date.fromisoformat(args.issue_date)
    except ValueError:
        print(f"ERROR invalid date: {args.issue_date}", file=sys.stderr)
        return EXIT_ENV_FAIL

    try:
        cal = load_calendar(refresh=args.refresh_calendar)
        code, data = run_fetch(
            issue_date=iday,
            edition=args.slot,
            cfg=cfg,
            cal=cal,
            now=datetime.now(TZ_SHANGHAI),
            out_path=Path(args.out) if args.out else None,
            skip_gate=args.skip_gate,
            allow_late=args.allow_late,
            echo_log=args.echo_log,
            label=args.label,
        )
        if data:
            m = data["meta"]
            print(
                f"SUMMARY {m['issue_id']} exit={code} status={m['data_status']} "
                f"indices={len(data['a_share']['indices'])} sectors={len(data['a_share']['sectors'])} "
                f"news={data['news']['counts']['total']} us={bool(data['us'])} jpkr={bool(data['jpkr'])}"
            )
        else:
            print(f"SUMMARY {args.issue_date}.{args.slot} exit={code} no_file")
        return code
    except Exception as exc:
        print(f"ERROR unexpected: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN


if __name__ == "__main__":
    raise SystemExit(main())
