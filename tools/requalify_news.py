"""Re-evaluate persisted 近期要闻 queue items with the industry-spillover rubric.

The sliding window is persisted as per-issue ``news_rank.items`` inside
``public/issues/YYYY/MM/DD/<edition>/data.json``. This module re-scores every
already-queued item through the *current* prompt + weights/threshold:

* ``S_final = round(llm_weight * S_llm + rule_weight * S_rule)`` (no watch bonus);
* items with ``S_final < score_threshold`` are dropped from that issue's
  persisted queue; kept items get their ``score`` / ``reason`` refreshed;
* ``count`` / ``status`` / ``news_rank_ids`` / ``content_hash`` stay consistent.

Any LLM failure / bad JSON / incomplete scoring aborts the whole run before a
single file is written, so a cleanup can never silently wipe the queue.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.config import load_config
from tools.lib.io_utils import atomic_write_json, compute_data_hash
from tools.lib.news_signals import rule_score
from tools.lib.recent_news import scan_issue_entries
from tools.rank_news import (
    _build_prompt,
    _clip,
    _load_env_file,
    _parse_llm_json,
    gate_item,
    http_chat,
)

LLMCaller = Callable[[str, dict[str, Any]], str]


def _issue_path(public_dir: str | Path, issue_date: str, edition: str) -> Path:
    y, m, d = issue_date.split("-")
    return Path(public_dir) / "issues" / y / m / d / edition / "data.json"


def _candidate_from_item(item: dict[str, Any], cid: int) -> dict[str, Any]:
    title = str(item.get("headline") or "")
    body = str(item.get("raw") or item.get("summary") or "")
    sources = item.get("sources")
    return {
        "cluster_id": cid,
        "title": title,
        "raw": body,
        "sources": [str(s) for s in sources] if isinstance(sources, list) else [],
        "category": str(item.get("category") or "基本面"),
    }


def _stored_rule_score(item: dict[str, Any]) -> int | None:
    raw = item.get("s_rule")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(float(raw)) or not (0 <= float(raw) <= 100):
        return None
    return int(round(float(raw)))


def _build_batches(
    candidates: list[dict[str, Any]],
    *,
    text_chars: int,
    max_prompt: int,
) -> list[tuple[list[dict[str, Any]], str]]:
    """Pack candidates into _build_prompt batches under max_prompt chars."""
    batches: list[tuple[list[dict[str, Any]], str]] = []
    i = 0
    while i < len(candidates):
        j = i + 1
        best: tuple[int, str] | None = None
        while j <= len(candidates):
            prompt = _build_prompt(candidates[i:j], text_chars=text_chars)
            if len(prompt) <= max_prompt:
                best = (j, prompt)
                j += 1
            else:
                break
        if best is not None:
            batches.append((candidates[i:best[0]], best[1]))
            i = best[0]
            continue
        tc = text_chars
        fitted = False
        while tc >= 60:
            prompt = _build_prompt([candidates[i]], text_chars=tc)
            if len(prompt) <= max_prompt:
                batches.append(([candidates[i]], prompt))
                i += 1
                fitted = True
                break
            tc //= 2
        if not fitted:
            raise RuntimeError(f"prompt_too_large for cluster_id={candidates[i].get('cluster_id')}")
    return batches


def _llm_decision(prompt: str, llm_cfg: dict[str, Any], caller: LLMCaller) -> dict[int, dict[str, Any]]:
    raw = caller(prompt, llm_cfg)
    if not raw or not str(raw).strip():
        raise RuntimeError("empty_response")
    parsed = _parse_llm_json(str(raw))
    if parsed is None:
        raise RuntimeError("bad_json")
    out: dict[int, dict[str, Any]] = {}
    for item in parsed:
        try:
            raw_cid = item.get("cluster_id")
            if type(raw_cid) is int:
                cid = raw_cid
            elif isinstance(raw_cid, float) and math.isfinite(raw_cid) and raw_cid.is_integer():
                cid = int(raw_cid)
            else:
                continue
            raw_score = item.get("score")
            if isinstance(raw_score, bool):
                continue
            score_f = float(raw_score)
            if not math.isfinite(score_f):
                continue
            score = max(0, min(100, int(round(score_f))))
        except (TypeError, ValueError, OverflowError):
            continue
        existing = out.get(cid)
        if existing is not None and int(existing["score"]) >= score:
            continue
        reason = item.get("importance_reason")
        out[cid] = {"score": score, "reason": reason if isinstance(reason, str) else ""}
    return out


def _scored_reason(reason: str, item: dict[str, Any], candidate: dict[str, Any]) -> str:
    """Return a validated LLM reason, falling back to the existing reason."""
    old = str(item.get("reason") or "")
    if not isinstance(reason, str) or not reason.strip():
        return old
    category = str(item.get("category") or "基本面")
    if category not in ("基本面", "盘面", "海外"):
        category = "基本面"
    probe = {
        "headline": str(item.get("headline") or ""),
        "summary": str(item.get("summary") or ""),
        "category": category,
        "importance_reason": reason.strip(),
        "key_numbers": [],
    }
    passed, _ = gate_item(probe, candidate)
    if not passed:
        return old
    return _clip(reason.strip(), 120)


def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int]:
    idx, item = pair
    raw_rank = item.get("rank")
    if isinstance(raw_rank, bool):
        rank = idx + 1
    elif isinstance(raw_rank, int):
        rank = raw_rank if raw_rank >= 1 else idx + 1
    elif isinstance(raw_rank, float) and math.isfinite(raw_rank) and raw_rank.is_integer() and raw_rank >= 1:
        rank = int(raw_rank)
    elif isinstance(raw_rank, str) and raw_rank.strip().isdigit():
        rank = int(raw_rank.strip())
    else:
        rank = idx + 1
    return (rank, idx)


def reevaluate_issue_data(
    data: dict[str, Any],
    *,
    cfg: dict[str, Any],
    llm_caller: LLMCaller | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(updated_data, summary)`` for one issue's persisted queue.

    Input data is never mutated. Raises on LLM/JSON/incomplete-score failure so
    callers can abort before persisting anything.
    """
    out_data = copy.deepcopy(data)
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    nr = data.get("news_rank") if isinstance(data.get("news_rank"), dict) else None
    raw_items = nr.get("items") if isinstance(nr, dict) and isinstance(nr.get("items"), list) else []
    items = [it for it in raw_items if isinstance(it, dict)]
    summary: dict[str, Any] = {
        "issue_id": meta.get("issue_id"),
        "before": len(items),
        "after": 0,
        "kept": [],
        "dropped": [],
    }
    if not items or nr is None:
        summary["after"] = len(items)
        return out_data, summary

    news_cfg = cfg.get("news_rank") or {}
    use_llm = news_cfg.get("use_llm")
    if isinstance(use_llm, str):
        llm_cfg = cfg.get(use_llm) or {}
    elif isinstance(use_llm, dict):
        llm_cfg = use_llm
    else:
        llm_cfg = cfg.get("llm") or {}
    if not isinstance(llm_cfg, dict):
        llm_cfg = {}

    candidates: list[dict[str, Any]] = []
    rule_scores: dict[int, int] = {}
    for cid, item in enumerate(items):
        cand = _candidate_from_item(item, cid)
        candidates.append(cand)
        stored = _stored_rule_score(item)
        rule_scores[cid] = stored if stored is not None else int(rule_score(cand)["score"])

    text_chars = max(60, int(news_cfg.get("llm_max_text_chars", 400)))
    max_prompt = max(500, int(news_cfg.get("llm_max_prompt_chars", 20000)))
    caller = llm_caller or http_chat
    scores: dict[int, dict[str, Any]] = {}
    for batch, prompt in _build_batches(candidates, text_chars=text_chars, max_prompt=max_prompt):
        decided = _llm_decision(prompt, llm_cfg, caller)
        for cand in batch:
            cid = int(cand["cluster_id"])
            if cid not in decided:
                raise RuntimeError(f"missing_score_for_cluster_id:{cid}")
            scores[cid] = decided[cid]

    weights = news_cfg.get("weights") or {}
    llm_w = float(weights.get("llm", 0.9))
    rule_w = float(weights.get("rule", 0.1))
    threshold = float(news_cfg.get("score_threshold", 70))

    ranked: list[tuple[int, dict[str, Any]]] = []
    decisions: list[dict[str, Any]] = []
    for cid, item in enumerate(items):
        s_llm = int(scores[cid]["score"])
        s_rule = int(rule_scores[cid])
        s_final = int(round(llm_w * s_llm + rule_w * s_rule))
        keep = s_final >= threshold
        new_reason = _scored_reason(scores[cid].get("reason", ""), item, candidates[cid])
        entry = {
            "headline": item.get("headline"),
            "s_llm": s_llm,
            "s_rule": s_rule,
            "s_final": s_final,
            "reason": new_reason,
        }
        decisions.append({**entry, "keep": keep})
        if keep:
            updated = dict(item)
            updated["score"] = s_final
            updated["reason"] = new_reason
            ranked.append((cid, updated))
    ranked.sort(key=lambda pair: _sort_key((pair[0], items[pair[0]])))
    kept_items: list[dict[str, Any]] = []
    for pos, (_cid, item) in enumerate(ranked, start=1):
        updated = dict(item)
        updated["rank"] = pos
        kept_items.append(updated)

    new_nr = dict(nr)
    new_nr["items"] = kept_items
    new_nr["count"] = len(kept_items)
    mode = str(new_nr.get("mode") or "")
    if mode == "failed":
        new_nr["status"] = "error"
    else:
        new_nr["status"] = "ok" if kept_items else "empty"
    out_data["news_rank"] = new_nr
    out_data["news_rank_ids"] = [
        str(nid) for it in kept_items for nid in (it.get("ids") or [])
    ]
    out_meta = out_data.get("meta")
    if isinstance(out_meta, dict):
        out_meta["content_hash"] = compute_data_hash(out_data)

    for entry in decisions:
        target = "kept" if entry["keep"] else "dropped"
        summary[target].append({
            "headline": entry["headline"],
            "s_llm": entry["s_llm"],
            "s_rule": entry["s_rule"],
            "s_final": entry["s_final"],
        })
    summary["after"] = len(kept_items)
    return out_data, summary


def requalify_public_queue(
    public_dir: str | Path,
    *,
    cfg: dict[str, Any],
    llm_caller: LLMCaller | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Re-evaluate every item in every persisted issue queue under ``public_dir``.

    Two-phase: evaluate all issues first; only if every issue succeeds and
    ``apply`` is True, atomically rewrite changed ``data.json`` files.
    """
    _load_env_file()
    pub = Path(public_dir)
    entries = scan_issue_entries(pub)
    pending: list[tuple[Path, dict[str, Any]]] = []
    summaries: list[dict[str, Any]] = []
    for issue_date, edition, data in entries:
        updated, summary = reevaluate_issue_data(data, cfg=cfg, llm_caller=llm_caller)
        if summary["before"] == 0:
            continue
        summaries.append(summary)
        if updated != data:
            pending.append((_issue_path(pub, issue_date, edition), updated))
    if apply:
        for path, payload in pending:
            atomic_write_json(path, payload)
    return {
        "public_dir": str(pub),
        "applied": bool(apply),
        "issues": summaries,
        "total_before": sum(s["before"] for s in summaries),
        "total_after": sum(s["after"] for s in summaries),
        "files_changed": len(pending) if apply else 0,
        "would_change": len(pending),
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Re-evaluate persisted 近期要闻 queue")
    parser.add_argument("--public", default=str(ROOT / "public"))
    parser.add_argument("--config", default=None)
    parser.add_argument("--apply", action="store_true", help="write updated issue data.json files")
    args = parser.parse_args(argv)
    cfg = load_config(args.config or (ROOT / "config.yaml"))
    report = requalify_public_queue(args.public, cfg=cfg, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
