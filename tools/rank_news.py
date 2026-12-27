"""LLM-assisted, rule-bounded ranking of the daily "今日要闻" (must-read) block.

Pipeline (see prompts/rank_news.md):

1. ``news_signals`` drops procedural filings / soft ads and clusters events.
2. Candidate clusters are scored by ``S_rule`` (0-100, stdlib only).
3. When a global LLM is configured **and** a key is present, each candidate gets a
   structured 0-100 score + rewritten fields via an OpenAI-compatible
   ``/v1/chat/completions`` call (SenseNova ``sensenova-6.9-flash``).
4. ``S_final = 0.75*S_llm + 0.25*S_rule + (A股关注板块 +3)``.
5. A strict verifier gate re-checks every ``key_numbers`` digit against the
   original event text and scans banned promo words; a failing item is dropped.
6. A diversity quota picks 2-10 items; fewer than ``min_items`` yields an **empty
   list** (the front end shows "今日无重大基本面要闻") rather than a wrong item.

LLM failure / timeout / bad JSON / empty content / missing key yields an explicit
``mode: "failed"`` block with ``items: []`` and ``llm_available: false`` (the front
end renders a visible failure banner; never mechanical ``rule_fallback`` text).
No third-party dependency is added: HTTP uses urllib.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from tools.lib.logger import redact_text
from tools.lib.news_signals import (
    current_market_metrics,
    cluster_events,
    detect_market_anomalies,
    is_procedural,
    is_soft_ad,
    rule_score,
)

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

# Some OpenAI-compatible gateways reject urllib's default User-Agent
# ("Python-urllib/x.y") at their upstream with 502 "access forbidden".
_HTTP_USER_AGENT = "ai-finance-daily/1.0"

# Transient gateway drops (SSL EOF / 502 / timeouts) are retried a few times;
# auth/client errors (4xx) surface immediately so a bad key never silently retries.
_LLM_MAX_ATTEMPTS = 3
_LLM_RETRY_BACKOFF_SEC = (2, 5)


_DOTENV_LOADED = False


def _load_env_file(path: Path | None = None) -> None:
    """Populate ``os.environ`` from a repo-root ``.env`` (stdlib only).

    The global LLM config (``config.yaml``) only names the secret via
    ``api_key_env``; the actual key lives in gitignored ``.env`` at runtime.
    Existing process env always wins, so real env vars and tests are never
    clobbered.
    """
    global _DOTENV_LOADED
    if _DOTENV_LOADED:
        return
    _DOTENV_LOADED = True
    env_path = Path(path) if path else (Path(__file__).resolve().parents[1] / ".env")
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)
_BANNED_WORDS: tuple[str, ...] = (
    "荐股", "必涨", "翻倍", "目标价", "抄底", "稳赚", "稳赚不赔", "买入评级",
    "强烈推荐", "保证收益", "包赚", "牛股", "暴富", "涨停板推荐", "翻倍股",
)
_CATEGORIES = ("基本面", "盘面", "海外")
_OVERSEAS_MARKERS = ("美联储", "FOMC", "美股", "纳斯达克", "道琼斯", "标普500", "标普",
                     "关税", "出口管制", "制裁", "欧央行", "日本央行", "非农", "美债")
_A_SHARE_MARKERS = ("A股", "沪深", "创业板", "科创板", "上市公司", "板块", "个股", "涨停")
_OVERSEAS_S_RE = re.compile(r"(美联储.*(超预期|意外|紧急|大幅加息|大幅降息)|FOMC.*(超预期|意外)|"
                            r"关税.*(重大|加征|落地|升级)|出口管制|制裁.*(重大|升级))")

LLMCaller = Callable[[str, dict[str, Any]], str]


# ---------------------------------------------------------------------------
# LLM transport (stdlib urllib, OpenAI-compatible)
# ---------------------------------------------------------------------------
def _endpoint(base_url: str) -> str:
    base = str(base_url or "").rstrip("/")
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def http_chat(prompt: str, llm_cfg: dict[str, Any]) -> str:
    """Call an OpenAI-compatible chat endpoint. Raises on any failure."""
    _load_env_file()
    api_key_env = str(llm_cfg.get("api_key_env") or "")
    api_key = os.environ.get(api_key_env) if api_key_env else None
    if not api_key:
        raise RuntimeError(f"missing_api_key:{api_key_env}")
    body = {
        "model": llm_cfg.get("model"),
        "temperature": float(llm_cfg.get("temperature", 0.2)),
        "messages": [
            {"role": "system", "content": "你是严谨的中文财经编辑，只输出合法 JSON，不臆造任何数字。"},
            {"role": "user", "content": prompt},
        ],
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _endpoint(str(llm_cfg.get("base_url") or "")),
        data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}",
                 "User-Agent": _HTTP_USER_AGENT},
        method="POST",
    )
    timeout = float(llm_cfg.get("timeout_sec", 30))
    last_exc: Exception | None = None
    for attempt in range(_LLM_MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - config-controlled URL
                payload = json.loads(resp.read().decode("utf-8"))
            content = payload["choices"][0]["message"].get("content")
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("empty_content")
            return content
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if (exc.code < 500 and exc.code != 429) or attempt >= _LLM_MAX_ATTEMPTS - 1:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt >= _LLM_MAX_ATTEMPTS - 1:
                raise
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RuntimeError("bad_response") from exc
        time.sleep(_LLM_RETRY_BACKOFF_SEC[min(attempt, len(_LLM_RETRY_BACKOFF_SEC) - 1)])
    if last_exc is not None:  # pragma: no cover - defensive
        raise last_exc
    raise RuntimeError("llm_request_failed")


# ---------------------------------------------------------------------------
# Candidate construction
# ---------------------------------------------------------------------------
def _looks_overseas(blob: str) -> bool:
    if not any(m in blob for m in _OVERSEAS_MARKERS):
        return False
    return not any(m in blob for m in _A_SHARE_MARKERS)


def build_candidates(
    data: dict[str, Any],
    *,
    history: list[dict[str, Any]] | None = None,
    min_samples: int = 20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(candidate_clusters, dropped_rows)``.

    ``dropped_rows`` records the procedural / soft-ad rows removed before
    clustering so the decision log can explain the precision filter.
    """
    news = data.get("news") or {}
    rows: list[dict[str, Any]] = []
    for cat in ("policy", "macro", "company", "flash"):
        for item in news.get(cat) or []:
            if not isinstance(item, dict) or not item.get("title"):
                continue
            row = dict(item)
            row["_cat"] = cat
            rows.append(row)

    dropped: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for row in rows:
        if is_soft_ad(row):
            dropped.append({"id": row.get("id"), "title": row.get("title"),
                            "reason": "软文/推广特征词"})
            continue
        proc, reason = is_procedural(row)
        if proc:
            dropped.append({"id": row.get("id"), "title": row.get("title"), "reason": reason})
            continue
        kept.append(row)

    clusters = cluster_events(kept)
    candidates: list[dict[str, Any]] = []
    for c in clusters:
        blob = f"{c.get('title', '')} {c.get('raw', '')}"
        if _looks_overseas(blob):
            c["category"] = "海外"
        rs = rule_score(c)
        c["s_rule"] = rs["score"]
        c["rule_parts"] = rs
        candidates.append(c)

    for anomaly in detect_market_anomalies(
        current_market_metrics(data), history, min_samples=min_samples
    ):
        anomaly["s_rule"] = int(anomaly.get("score_hint", 60))
        anomaly["rule_parts"] = {"score": anomaly["s_rule"], "event_label": "盘面异动"}
        candidates.append(anomaly)

    candidates.sort(key=lambda c: (-int(c["s_rule"]), str(c.get("published_at") or ""), str(c.get("title") or "")))
    for idx, c in enumerate(candidates):
        c["cluster_id"] = idx
    return candidates, dropped


# ---------------------------------------------------------------------------
# LLM prompt + response parsing
# ---------------------------------------------------------------------------
_ITEM_SCHEMA_HINT = (
    '返回 JSON：{"items":[{"cluster_id":编号,"score":0-100整数,"category":"基本面|盘面|海外",'
    '"scope":"市场|行业|公司|海外","direction":"利好|利空|中性","affected_sectors":["板块"],'
    '"headline":"≤24字标题","summary":"1-2句、≤80字摘要，只保留最核心事实","key_numbers":["原文中逐字出现的数字"],'
    '"importance_reason":"入选理由"}]}。所有数字必须在该事件的原文中逐字出现；'
    "禁止荐股、必涨、翻倍、目标价、抄底、稳赚等违规表述；单方表态保留主语。"
)


def _build_prompt(candidates: list[dict[str, Any]], *, text_chars: int = 600) -> str:
    payload = []
    for c in candidates:
        payload.append({
            "cluster_id": c["cluster_id"],
            "title": c.get("title"),
            "text": (c.get("raw") or "")[: max(0, int(text_chars))],
            "source": "、".join(c.get("sources") or []),
            "rule_score": c.get("s_rule"),
            "category_hint": c.get("category"),
        })
    return (
        "你在为一个全自动、无人复核的A股财经日报挑选『今日要闻』。要闻边界：政策/资金入市制度/"
        "行业基本面/重大公司事件，外加重大盘面异动与海外大类；海外与A股同池打分，A股仅略加权，"
        "海外只有S级（美联储超预期/重大关税管制）才可进头条。宁可少选也不选错，判断不了就不要选。\n"
        "对每个候选事件给出0-100的重要性评分与改写字段。" + _ITEM_SCHEMA_HINT + "\n\n"
        "候选事件：\n" + json.dumps(payload, ensure_ascii=False)
    )


def _parse_llm_json(text: str) -> list[dict[str, Any]] | None:
    if not text:
        return None
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        # Best-effort: grab the outermost {...} block.
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except (ValueError, TypeError):
            return None
    if isinstance(obj, dict):
        items = obj.get("items")
        if isinstance(items, list):
            return [i for i in items if isinstance(i, dict)]
        return None
    if isinstance(obj, list):
        return [i for i in obj if isinstance(i, dict)]
    return None


# ---------------------------------------------------------------------------
# Failure classification + structured logging
# ---------------------------------------------------------------------------
def _classify_llm_error(exc: BaseException) -> str:
    """Map a swallowed LLM exception to a stable ``fallback_reason`` token.

    Tokens: ``missing_api_key`` / ``http_<code>`` / ``timeout`` /
    ``empty_response`` / ``bad_json`` / ``prompt_too_large`` / ``llm_error``.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    msg = str(exc)
    if msg.startswith("missing_api_key"):
        return "missing_api_key"
    if msg == "empty_content":
        return "empty_response"
    if msg == "bad_response":
        return "bad_json"
    reason = getattr(exc, "reason", None)
    if (
        isinstance(exc, TimeoutError)
        or isinstance(reason, TimeoutError)
        or "timed out" in msg.lower()
        or "timeout" in msg.lower()
    ):
        return "timeout"
    return "llm_error"


def _sanitize_error_detail(exc: BaseException | str, llm_cfg: dict[str, Any]) -> str:
    """Redacted, single-line error detail (never leaks the API key or stacktrace)."""
    text = str(exc)
    api_key_env = str(llm_cfg.get("api_key_env") or "")
    secret = os.environ.get(api_key_env) if api_key_env else None
    if secret and len(secret) >= 4:
        text = text.replace(secret, "[REDACTED]")
    text = redact_text(text, 240)
    return re.sub(r"\s+", " ", text).strip()[:200]


def _llm_unavailable_reason(llm_cfg: dict[str, Any]) -> str:
    """Reason the LLM pass did not even start (config vs missing key)."""
    if not llm_cfg or not llm_cfg.get("base_url") or not llm_cfg.get("model"):
        return "llm_not_configured"
    api_key_env = str(llm_cfg.get("api_key_env") or "")
    if not api_key_env or not os.environ.get(api_key_env):
        return "missing_api_key"
    return "llm_not_configured"


def _log_llm_failure(reason: str, *, llm_available: bool, candidates: int) -> None:
    """Emit one structured WARN line so an LLM failure is never silent."""
    record = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "level": "WARN",
        "event": "news_rank_llm_failed",
        "message": reason,
        "reason": reason,
        "mode": "failed",
        "llm_available": bool(llm_available),
        "candidates": int(candidates),
    }
    try:
        sys.stderr.write(json.dumps(record, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:  # pragma: no cover - logging must never break ranking
        pass


# ---------------------------------------------------------------------------
# Gate + fusion helpers
# ---------------------------------------------------------------------------
def _source_numbers(cluster: dict[str, Any]) -> set[str]:
    text = f"{cluster.get('title', '')} {cluster.get('raw', '')}"
    return set(_NUM_RE.findall(text))


def gate_item(item: dict[str, Any], cluster: dict[str, Any]) -> tuple[bool, str]:
    """Strict verifier gate. Returns ``(passed, reason)``."""
    headline = str(item.get("headline") or "")
    summary = str(item.get("summary") or "")
    if not headline or not summary:
        return False, "缺少标题或摘要"
    blob = headline + " " + summary
    for w in _BANNED_WORDS:
        if w in blob:
            return False, f"命中禁词:{w}"
    if str(item.get("category")) not in _CATEGORIES:
        return False, "类别非法"
    source_text = f"{cluster.get('title', '')} {cluster.get('raw', '')}"
    source_nums = _source_numbers(cluster)
    key_numbers = item.get("key_numbers") or []
    if not isinstance(key_numbers, list):
        return False, "key_numbers 非列表"
    for kn in key_numbers:
        for tok in _NUM_RE.findall(str(kn)):
            if tok not in source_nums and tok not in source_text:
                return False, f"数字未在原文出现:{tok}"
    for tok in _NUM_RE.findall(summary):
        if tok not in source_nums and tok not in source_text:
            return False, f"摘要数字无法核实:{tok}"
    return True, ""


def _watch_bonus(cluster: dict[str, Any], sectors: list[str], alias_map: dict[str, list[str]]) -> bool:
    text = f"{cluster.get('title', '')} {cluster.get('raw', '')}"
    for sec in sectors:
        aliases = [sec] + list(alias_map.get(sec) or [])
        if any(a and a in text for a in aliases):
            return True
    return False


def _company_key(cluster: dict[str, Any]) -> str:
    codes = cluster.get("codes") or []
    if codes:
        return f"code:{codes[0]}"
    names = cluster.get("names") or []
    if names:
        return f"name:{names[0]}"
    return f"cluster:{cluster.get('cluster_id')}"


def _clip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:n]


_LEADING_BRACKET_RE = re.compile(r"^(?:[【\[][^】\]]{0,40}[】\]]\s*)+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?])|\n+")
_SUMMARY_MAX_LEN = 90


def _headline_for(title: Any, limit: int = 24) -> str:
    """Cleaned title clipped to ``limit``; prefer a separator boundary over a raw cut."""
    text = _clean_title(title)
    if len(text) <= limit:
        return text
    for sep in (" ", "｜", "：", ":", "，", ",", "、", "！", "!", "？", "?"):
        idx = text.rfind(sep, 0, limit)
        if idx >= 8:
            return text[:idx].strip()
    return text[:limit].strip()


def _clean_title(title: Any) -> str:
    """Strip leading source brackets ``【】``/``[]`` and stray separators."""
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    text = _LEADING_BRACKET_RE.sub("", text)
    return text.strip(" ：:，,。、·-—")


def _compose_summary(text: str, max_len: int = _SUMMARY_MAX_LEN) -> str:
    """Join the first 1-2 whole sentences (never a mid-sentence hard cut)."""
    body = str(text or "").strip()
    if not body:
        return ""
    sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(body) if s and s.strip()]
    out = ""
    for s in sents:
        if not out:
            out = s
        elif len(out) + len(s) <= max_len:
            out += s
        else:
            break
        if len(out) >= max_len:
            break
    out = out or sents[0]
    if len(out) > max_len:
        # Only fall back to a cut when even a single sentence overflows.
        out = out[:max_len].rstrip("，,、。；; ") + "…"
    return out.strip()


def _is_overseas_s_level(item: dict[str, Any], cluster: dict[str, Any]) -> bool:
    blob = f"{cluster.get('title', '')} {cluster.get('raw', '')} {item.get('headline', '')} {item.get('summary', '')}"
    return bool(_OVERSEAS_S_RE.search(blob))


# ---------------------------------------------------------------------------
# Diversity selection
# ---------------------------------------------------------------------------
def select_items(
    scored: list[dict[str, Any]],
    *,
    cfg: dict[str, Any],
    sectors: list[str],
    alias_map: dict[str, list[str]],
    threshold_override: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Greedy diversity selection under quotas. Returns ``(selected, decisions)``."""
    news_cfg = cfg.get("news_rank") or {}
    threshold = float(news_cfg.get("score_threshold", 65))
    if threshold_override is not None:
        threshold = float(threshold_override)
    min_items = int(news_cfg.get("min_items", 2))
    max_items = int(news_cfg.get("max_items", 10))
    quota = news_cfg.get("quota") or {}
    per_industry = int(quota.get("per_industry", 2))
    per_category = int(quota.get("per_category", 3))
    per_company = int(quota.get("per_company", 1))
    weights = news_cfg.get("weights") or {}
    llm_w = float(weights.get("llm", 0.75))
    rule_w = float(weights.get("rule", 0.25))
    bonus = int(weights.get("a_share_bonus", 3))

    decisions: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for entry in scored:
        cluster = entry["cluster"]
        item = entry["item"]
        s_llm = entry.get("s_llm")
        s_rule = int(cluster.get("s_rule", 0))
        category = str(item.get("category") or cluster.get("category") or "基本面")
        is_overseas = category == "海外"
        watch = (not is_overseas) and _watch_bonus(cluster, sectors, alias_map)
        if s_llm is None:
            s_final = s_rule
        else:
            s_final = llm_w * float(s_llm) + rule_w * s_rule + (bonus if watch else 0)
        s_final = int(round(s_final))
        entry["s_final"] = s_final
        entry["watch_bonus"] = watch
        entry["category"] = category

        if s_final < threshold:
            decisions.append(_decision(entry, "rejected", f"低于阈值 {threshold}"))
            continue
        if is_overseas and not _is_overseas_s_level(item, cluster):
            decisions.append(_decision(entry, "rejected", "海外非S级，不进头条"))
            continue
        pending.append(entry)

    pending.sort(key=lambda e: (-e["s_final"], e["cluster"]["cluster_id"]))
    cat_count: dict[str, int] = {}
    ind_count: dict[str, int] = {}
    comp_count: dict[str, int] = {}
    selected: list[dict[str, Any]] = []
    for entry in pending:
        if len(selected) >= max_items:
            decisions.append(_decision(entry, "rejected", "超出条数上限"))
            continue
        category = entry["category"]
        if cat_count.get(category, 0) >= per_category:
            decisions.append(_decision(entry, "rejected", f"类别 {category} 超配额"))
            continue
        secs = list(entry["item"].get("affected_sectors") or [])
        if any(ind_count.get(s, 0) >= per_industry for s in secs):
            decisions.append(_decision(entry, "rejected", "行业超配额"))
            continue
        comp = _company_key(entry["cluster"])
        if comp_count.get(comp, 0) >= per_company:
            decisions.append(_decision(entry, "rejected", "单公司超配额"))
            continue
        selected.append(entry)
        cat_count[category] = cat_count.get(category, 0) + 1
        for s in secs:
            ind_count[s] = ind_count.get(s, 0) + 1
        comp_count[comp] = comp_count.get(comp, 0) + 1
        decisions.append(_decision(entry, "selected", "入选"))

    if len(selected) < min_items:
        for entry in selected:
            for d in decisions:
                if d["cluster_id"] == entry["cluster"]["cluster_id"] and d["decision"] == "selected":
                    d["decision"] = "rejected"
                    d["reason"] = f"入选不足 {min_items} 条，整块置空"
        return [], decisions
    return selected, decisions


def _decision(entry: dict[str, Any], decision: str, reason: str) -> dict[str, Any]:
    cluster = entry["cluster"]
    return {
        "cluster_id": cluster.get("cluster_id"),
        "ids": list(cluster.get("ids") or []),
        "title": _clip(cluster.get("title"), 60),
        "category": entry.get("category") or cluster.get("category"),
        "s_rule": int(cluster.get("s_rule", 0)),
        "s_llm": entry.get("s_llm"),
        "s_final": entry.get("s_final"),
        "decision": decision,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Decision log
# ---------------------------------------------------------------------------
def _write_decision_log(
    data: dict[str, Any],
    *,
    decisions: list[dict[str, Any]],
    dropped: list[dict[str, Any]],
    mode: str,
    llm_available: bool,
    log_dir: Path,
    keep: int,
    fallback_reason: str | None = None,
) -> Path | None:
    meta = data.get("meta") or {}
    issue_date = str(meta.get("issue_date") or datetime.now().strftime("%Y-%m-%d"))
    slot = str(meta.get("edition") or meta.get("slot") or "evening")
    # Guard against Windows alternate-data-stream footguns (slot may be "17:30").
    slot = re.sub(r"[^0-9A-Za-z_-]", "_", slot)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    target = log_dir / f"{issue_date}_{slot}.json"
    payload = {
        "issue_id": meta.get("issue_id"),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": mode,
        "llm_available": llm_available,
        "fallback_reason": fallback_reason,
        "dropped_procedural": dropped,
        "candidates": decisions,
    }
    try:
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return None
    # Keep only the newest ``keep`` logs (by filename date ordering).
    try:
        logs = sorted(log_dir.glob("*.json"))
        for old in logs[:-keep] if keep > 0 else []:
            old.unlink(missing_ok=True)
    except OSError:
        pass
    return target


# ---------------------------------------------------------------------------
# Market history loader
# ---------------------------------------------------------------------------
def load_market_history(
    root: Path,
    *,
    exclude_issue_id: str | None = None,
    limit_days: int = 90,
) -> list[dict[str, Any]]:
    """Read trailing fetched issues and extract the four anomaly metrics."""
    fetched = Path(root) / "data" / "fetched"
    if not fetched.is_dir():
        return []
    files = sorted(fetched.glob("*/*/*-*-*.json"))
    metrics: list[dict[str, Any]] = []
    for path in files[-limit_days:]:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        meta = doc.get("meta") or {}
        if exclude_issue_id and meta.get("issue_id") == exclude_issue_id:
            continue
        metrics.append(current_market_metrics(doc))
    return metrics


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def rank_news_data(
    data: dict[str, Any],
    cfg: dict[str, Any],
    *,
    llm_caller: LLMCaller | None = None,
    history: list[dict[str, Any]] | None = None,
    write_log: bool = True,
    log_dir: Path | None = None,
    root: Path | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return ``(news_rank_object, decisions)`` and optionally write the log."""
    _load_env_file()
    news_cfg = cfg.get("news_rank") or {}
    generated_at = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    empty = {"items": [], "generated_at": generated_at, "count": 0}

    if not news_cfg.get("enabled", True):
        empty["status"] = "disabled"
        return empty, []

    root = Path(root) if root else Path(__file__).resolve().parents[1]
    if history is None:
        meta = data.get("meta") or {}
        history = load_market_history(root, exclude_issue_id=meta.get("issue_id"))

    candidates, dropped = build_candidates(data, history=history)

    llm_cfg: dict[str, Any] = {}
    use_llm = news_cfg.get("use_llm")
    if isinstance(use_llm, str):
        llm_cfg = cfg.get(use_llm) or {}
    elif isinstance(use_llm, dict):
        llm_cfg = use_llm
    llm_available = bool(
        llm_cfg
        and llm_cfg.get("base_url")
        and llm_cfg.get("model")
        and os.environ.get(str(llm_cfg.get("api_key_env") or ""))
    )

    sectors = list((cfg.get("watchlist") or {}).get("sectors") or [])
    alias_map = (cfg.get("watchlist") or {}).get("alias") or {}

    # --- LLM scoring pass (no mechanical fallback: any LLM failure is explicit) ---
    llm_items: dict[int, dict[str, Any]] = {}
    mode = "failed"
    llm_usable = False
    fallback_reason: str | None = None
    error_detail: str | None = None
    if not llm_available:
        fallback_reason = _llm_unavailable_reason(llm_cfg)
        error_detail = fallback_reason
    elif not candidates:
        # No rankable candidates is a genuine empty pool, not an LLM failure.
        mode = "empty"
    else:
        max_cand = max(1, int(news_cfg.get("llm_max_candidates", 16)))
        text_chars = max(60, int(news_cfg.get("llm_max_text_chars", 400)))
        max_prompt = max(500, int(news_cfg.get("llm_max_prompt_chars", 20000)))
        strong = [c for c in candidates if int(c.get("s_rule", 0)) >= 30] or candidates
        top = strong[:max_cand]
        prompt = _build_prompt(top, text_chars=text_chars)
        # Hard guard: shrink the candidate pool until the prompt fits the budget.
        while len(prompt) > max_prompt and len(top) > 1:
            top = top[: len(top) - 1]
            prompt = _build_prompt(top, text_chars=text_chars)
        if len(prompt) > max_prompt:
            fallback_reason = "prompt_too_large"
            error_detail = "prompt exceeds llm_max_prompt_chars budget"
        else:
            caller = llm_caller or http_chat
            try:
                raw = caller(prompt, llm_cfg)
                if not raw or not str(raw).strip():
                    fallback_reason = "empty_response"
                    error_detail = "LLM returned empty content"
                else:
                    parsed = _parse_llm_json(str(raw))
                    if parsed is None:
                        fallback_reason = "bad_json"
                        error_detail = "LLM output is not valid JSON"
                    else:
                        by_id = {int(c["cluster_id"]): c for c in top}
                        for item in parsed:
                            try:
                                cid = int(item.get("cluster_id"))
                            except (TypeError, ValueError):
                                continue
                            cluster = by_id.get(cid)
                            if cluster is None:
                                continue
                            try:
                                score = int(round(float(item.get("score"))))
                            except (TypeError, ValueError):
                                continue
                            item = dict(item)
                            item["score"] = max(0, min(100, score))
                            llm_items[cid] = item
                        if llm_items or not parsed:
                            llm_usable = True
                            mode = "llm"
                        else:
                            fallback_reason = "bad_json"
                            error_detail = "LLM items had no valid cluster_id/score"
            except Exception as exc:  # noqa: BLE001 - record failure explicitly, never block issue
                fallback_reason = _classify_llm_error(exc)
                error_detail = _sanitize_error_detail(exc, llm_cfg)
                llm_usable = False
                llm_items = {}

    if mode == "failed":
        _log_llm_failure(fallback_reason or "llm_error",
                         llm_available=llm_available, candidates=len(candidates))

    # --- Build scored entries (LLM items only; never mechanical fallback items) ---
    scored: list[dict[str, Any]] = []
    if mode == "llm":
        for cluster in candidates:
            cid = cluster["cluster_id"]
            if cid not in llm_items:
                continue  # LLM only scored a bounded top; skip the rest
            item = dict(llm_items[cid])
            passed, _reason = gate_item(item, cluster)
            if not passed:
                # 门禁不过：直接剔除该条（不降级复活）。
                continue
            item.setdefault("affected_sectors", [])
            scored.append({"cluster": cluster, "item": item, "s_llm": item.get("score")})

    selected: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    if mode == "llm":
        selected, decisions = select_items(
            scored,
            cfg=cfg,
            sectors=sectors,
            alias_map=alias_map,
            threshold_override=None,
        )

    # Emit front-end items.
    items_out: list[dict[str, Any]] = []
    for idx, entry in enumerate(selected, start=1):
        cluster = entry["cluster"]
        item = entry["item"]
        items_out.append({
            "rank": idx,
            "category": entry["category"],
            "headline": _headline_for(item.get("headline"), 24),
            "summary": _compose_summary(item.get("summary"), 100) or _clip(item.get("summary"), 300),
            "reason": _clip(item.get("importance_reason"), 120),
            "score": int(entry["s_final"]),
            "ids": list(cluster.get("ids") or []),
            "sectors": list(item.get("affected_sectors") or []),
            "sources": list(cluster.get("sources") or []),
            "direction": item.get("direction"),
            "key_numbers": list(item.get("key_numbers") or []),
        })

    failed = mode == "failed"
    news_rank = {
        "items": items_out,
        "generated_at": generated_at,
        "count": len(items_out),
        "mode": mode,
        "llm_available": bool(mode == "llm" or (mode == "empty" and llm_available)),
        "status": "error" if failed else ("ok" if items_out else "empty"),
        # Audit trail: which LLM produced the 要闻 (for verification/debugging).
        "model": llm_cfg.get("model"),
        "provider": llm_cfg.get("provider"),
        "base_url": llm_cfg.get("base_url"),
    }
    if fallback_reason:
        news_rank["fallback_reason"] = fallback_reason
    if error_detail:
        news_rank["error"] = error_detail

    if write_log:
        keep = int(news_cfg.get("decision_log_keep", 30))
        dir_ = Path(log_dir) if log_dir else (root / "data" / "rank_log")
        _write_decision_log(data, decisions=decisions, dropped=dropped,
                            mode=mode, llm_available=llm_available,
                            fallback_reason=fallback_reason,
                            log_dir=dir_, keep=keep)
    return news_rank, decisions


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI: rank an already-fetched data JSON and print the block."""
    import argparse
    import sys

    from tools.lib.config import load_config

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Rank 今日要闻 for a fetched data.json")
    parser.add_argument("--data", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--no-log", action="store_true")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[1]
    cfg = load_config(args.config or (root / "config.yaml"))
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    news_rank, decisions = rank_news_data(data, cfg, write_log=not args.no_log)
    print(json.dumps(news_rank, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
