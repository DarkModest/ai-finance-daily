# Slice B — `tools/sources/market_cn_extra.py` verification

Module: company announcements · FULL industry+concept board coverage · fund-flow /
sentiment extras · news→sector linkage. Live-probed against akshare 1.20.94 on
**2026-12-24** (Asia/Shanghai). Python 3.12.13 (`F:\git-repo\ai-finance-daily\.venv`).

> Eastmoney `push2` quote servers were IP rate-limited during this run
> (`Push2RateLimitError`: "东方财富 push2 行情服务器断开了连接 … 当前 IP 被临时限流").
> EM industry/concept **board** endpoints are therefore recorded as 受限; full
> coverage is delivered by the THS/Shenwan path instead. No data was faked or
> back-filled with zeros.

## Probed akshare functions

| akshare function | result | rows | role in module |
|---|---|---|---|
| `stock_board_industry_name_ths` | 通 | 90 | industry name→code map |
| `stock_board_industry_summary_ths` | 通 | 90 | **industry primary** (chg/up/down/turnover/leader) |
| `stock_board_industry_name_em` | 受限 | — | industry secondary (push2 IP 限流) |
| `index_spot_sw` | 通 | 124 | **industry supplementary** (Shenwan; chg computed from 最新价/昨收盘) |
| `stock_board_concept_name_em` | 受限 | — | concept primary (push2 IP 限流) |
| `stock_board_concept_name_ths` | 通 | 375 | concept name→code map |
| `stock_fund_flow_concept_ths` (`即时`) | 通 | 387 | **concept fallback** (chg/leader metrics) |
| `stock_board_concept_summary_ths` | 通 | 50 | probed (driver events, no chg — not used) |
| `stock_zh_a_disclosure_report_cninfo` | 通 | per-stock | **announcements: CNINFO** (per-company; sampled 5 large caps, 3-day look-back) |
| `stock_notice_report` (`全部`) | 通 | 1218 | **announcements: market-wide EM** |
| `stock_fund_flow_industry_ths` (`即时` / `3日排行`) | 通 | 90 / 90 | **industry fund flow** |
| `stock_fund_flow_sector_rank_em` | 受限 | — | probed alternative (push2, not used) |
| `stock_lhb_detail_em` | 通 | 391 | **龙虎榜 (LHB)** |
| `stock_zt_pool_dtgc_em` | 通 | 12 (今日) | **跌停股池** (only last 30 trading days) |
| `stock_margin_sse` | 通 | 5 days | **两融 SSE** |
| `stock_margin_szse` | 空/受限 | 0 | SZSE today empty ("Length mismatch … 0 elements") — tolerated |

## Coverage numbers (live)

- **行业板块 (industry) — 164 boards** (union, deduped by name):
  THS summary **89** + Shenwan **75** new (124 SW indices, 49 name-overlaps dropped).
  → far above the >20 requirement; **NOT** truncated to 20.
- **概念板块 (concept) — 374 boards** (THS fund-flow fallback; EM concept 受限).
- **公告 (announcements) — 1,218 items** for 2026-12-24:
  EM market-wide **1,218** + CNINFO **3** (sampled symbols, 3-day window).
- **资金/龙虎榜/跌停/两融** (`fetch_fund_extras`):
  - 行业资金流 `industry_flow`: **90**
  - 龙虎榜 `lhb`: **391**
  - 跌停股池 `dt_pool`: **12**
  - 两融 `margin`: SSE **5 天** 通；SZSE 当日空（受限，已容忍）

All sources fetched independently — one blocked/failed source never aborts the
others, and each is recorded in `provenance[name]` as
`{"status","count","reason","latency_ms"}` with status ∈ {ok, fallback, unavailable, blocked}.

## Honest limitations

- EM push2 board endpoints 受限 this run → industry/concept metrics come from
  THS (industry: full metrics) and THS concept fund-flow (concept: chg + leader,
  but `up_count`/`down_count`/`turnover_yi` are `None` for the concept fallback).
- Upstream announcement feeds expose **date only** (no intraday clock), so
  `time` is `"00:00"` and `published_at` is `<date>T00:00:00+08:00`.
- CNINFO is a **per-stock** API; the module samples representative symbols
  (overridable via `fetch_announcements(..., cninfo_symbols=...)`) while the EM
  notice feed provides whole-market coverage.

## Tests (fully offline)

`tests/test_market_cn_extra.py` monkeypatches every akshare call (fake
DataFrames / fake failure), no network:

1. full industry list not truncated — 40-row fake → `>=40`;
2. announcement item shape + `time` `HH:MM` + `published_at` `+08:00` format;
3. `build_news_sector_links` matches watchlist keyword/alias;
4. `fetch_fund_extras` tolerates one sub-source raising (returns others, no raise).

```
.venv/Scripts/python.exe -m pytest tests/test_market_cn_extra.py -q
4 passed in 0.42s
```
