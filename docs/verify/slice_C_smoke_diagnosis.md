# Slice C — 海外行情多源适配 + owner 侧 exit=20 冒烟诊断

> **【过期 / 历史存档说明（2026-12-28 全仓审查 `R-P2-32` 标注）】**
> 本文记录的是 **2026-12-24 14:1x（Asia/Shanghai）、历史提交 `ba79ff0`** 时的一次性冒烟与多源诊断结果，**不是当前流水线现状描述**。
> 后续代码已发生以下关键变化，文中与之冲突的结论均已过期：
> - 全站 LLM 已切换为唯一的 **SenseNova `sensenova-6.9-flash`**（环境变量 `SENSENOVA_API_KEY`，`timeout_sec: 60`），`rule_fallback` 与 `a6api` 均已移除；LLM 失败时返回 `mode="failed"` 并由页面显式展示失败横幅，**不存在机械/规则摘要兜底**。
> - A 股**指数侧已移除 `efinance`**（仅主力资金净流入兜底 `_main_flow_efinance()` 有意保留 `efinance`）；海外源链、板块全行业抓取（不再固定截断 20 条）、多源新闻与 `push2` 熔断/降级策略均已演进，文中 §7 的链路顺序与行号（如 `fetch.py` 522–528）为当时快照。
> - 当前页面固定为 **7 节**（新增 `02 近期要闻`），资金卡**不展示南向资金**（仅北向成交额/成交额非净买入）；`config.yaml` 海外符号不含 `^TYX`/`^IRX`/`^KQ11`。
> 下文保留的终端输出与失败数字是真实历史证据，未做篡改；引用其中的链路或状态结论时请以当前代码与 `README.md` 为准。

- 仓库：`F:\git-repo\ai-finance-daily`（历史采集时 git main，HEAD `ba79ff0`；非当前分支 HEAD）
- 解释器：`F:\git-repo\ai-finance-daily\.venv\Scripts\python.exe`（Python 3.12.13）
- 依赖：akshare 1.20.94 · yfinance 1.9.0 · pandas 3.1.2 · requests 2.34.2
- 采集环境时间：2026-12-24 14:1x（Asia/Shanghai）
- 本切片只读 `tools/fetch.py` / `tools/preflight.py` / `tools/lib/calendar_gate.py`，未改动；未运行完整 `tools/fetch.py`（避免共享 `data/` 与锁）。所有旁证均为独立 `curl` / `python -c` 直连复现。

---

## 1. 真实运行摘要（本次 owner 冒烟，来自 `.runtime/runs/latest-2026-12-24-evening.json`）

> 【历史存档】以下为 2026-12-24 14:1x 冒烟输出快照，不能代表当前运行的 `indices/sectors/news/jpkr/data_status` 表现。

```
exit_code=20  data_status=partial
indices=5  sectors=20  news=14  has_us=true  has_jpkr=false
```

即：A 股指数 5 条、板块 20 条（封顶）、新闻 14 条、美股拿到了、**日韩（jpkr）为空**、整体判为 `partial` → 退出码 20。

---

## 2. 出口 IP / 代理可达性

环境变量：

```
BILLION_CONTEXT_PROXY=http://127.0.0.1:18787
BILLION_CONTEXT_NATIVE=pi
（未设置 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY）
```

出口 IP 探测：

```
$ curl -s -m 10 https://api.ipify.org          -> code=000 size=0  (无响应/不可达)
$ curl -s -m 10 https://ifconfig.me            -> code=000 size=0  (无响应/不可达)
$ python -c "socket.gethostbyname('query1.finance.yahoo.com')" -> 69.147.80.15  (DNS 正常)
```

结论：**DNS 正常，但并非全通网络**。部分海外主机（ipify / ifconfig.me）直连被丢包；而另一些国内财经主机（`push2.eastmoney.com`、`qt.gtimg.cn`、带 Referer 的 `hq.sinajs.cn`）可达。这是一个「半可达 / 按域名放行」的出口，而不是统一代理。日志中 `overall proxy` 并未生效指向境外，导致 yfinance / Yahoo / Stooq 类境外源普遍失败。

---

## 3. yfinance 429 复现（单次短调用）

```
$ .venv/Scripts/python.exe -X utf8 -c "import yfinance as yf; \
    yf.download(['^GSPC'], period='5d', interval='1d', progress=False, threads=False, timeout=8)"
1 Failed download:
['^GSPC']: YFRateLimitError('Too Many Requests. Rate limited. Try after a while.')
OK rows 0
```

真实冒烟日志同源证据（`.runtime/logs/2026-12-24/evening-*.jsonl`）：

```
overseas_fail | yfinance  | error    | yfinance returned empty dataframe
overseas      | akshare.global | fallback |
fetch_complete|           | partial  | exit=20 status=partial
```

即 `yfinance` 对全部 11 个符号 429（`YFRateLimitError`），`fetch_overseas_yfinance` 抛 `EmptyDataError`，随后 `akshare.global` 兜底只给美股 → `jpkr=null`。

> 本切片新增的 `fetch_overseas_multi_chain` 已被 `tools/fetch.py` 的 `ov_chain` 首选（`prov_name="multi_source"`，见第 8 节），可在 yfinance 429 前用 sina/tencent/push2 拿到日韩。

---

## 4. 东财 push2 连通性（关键差异）

**直连 HTTP 可用**（裸接口，非 akshare 封装）：

```
$ curl -s -m 8 "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=100.DJIA,100.NDX,100.SPX"
{"rc":0,...,"data":{"total":4,"diff":[{"f2":50106.46,"f3":0.65,...,"f14":"道琼斯"}, ...]}}
```

**但 akshare 封装被限流**：

```
$ .venv/Scripts/python.exe -c "import akshare as ak; ak.index_global_spot_em()"
EXC Push2RateLimitError 东方财富 push2 行情服务器断开了连接，通常是短时间内请求过多，
当前 IP 被临时限流。首次限流一般约 5 分钟后恢复，反复触发后可能需要 40 分钟以上；
等待期间不要重复调用东方财富的行情接口，否则会延长限流。
```

结论：**东财「直连 push2 HTTP 端点」可达且可用；akshare 库的 `index_global_spot_em` 走另一轮询/被限流**。这正是把 `push2 直连` 放在 `akshare` 链步骤内部、先于 akshare 库函数尝试的原因（第 7 节实现）。

---

## 5. Windows 控制台 GBK 乱码复现

默认 `sys.stdout.encoding = gbk`：

```
$ .venv/Scripts/python.exe -c "import sys;print(sys.stdout.encoding)"
gbk

$ .venv/Scripts/python.exe -c "print('中文测试')" | xxd
00000000: d6d0 cec4 b2e2 cad4 0d0a        # GBK 字节，非 UTF-8
```

加 `PYTHONUTF8=1`（或 `-X utf8`）后为 UTF-8：

```
$ PYTHONUTF8=1 .venv/Scripts/python.exe -c "import sys;print(sys.stdout.encoding)"
utf-8
$ PYTHONUTF8=1 .venv/Scripts/python.exe -c "print('中文测试')" | xxd
00000000: e4b8 ade6 9687 e6b5 8be8 af95 0d0a   # UTF-8 字节
```

`PYTHONIOENCODING=gbk` 与默认等价（仍是 GBK 字节）。
所以「乱码」的实质：默认 stdout 以 GBK 编码输出，当字节被以 UTF-8 解读（管道/日志采集/CI/前端读取）时即出现 `锟斤拷`/`????`。**建议全程 `PYTHONUTF8=1` 或 `-X utf8` 运行采集与测试**（本切片所有脚本均以 `-X utf8` 运行）。

---

## 6. .venv 路径依赖

- 解释器固定在 `F:\git-repo\ai-finance-daily\.venv\Scripts\python.exe`（3.12.13）。
- 系统 Python 是 3.14（`...Python314`），**没有** akshare/yfinance，直接用它跑会 ImportError 或版本不兼容。
- 所有命令都 `cd F:/git-repo/ai-finance-daily` 且用 `.venv/Scripts/python.exe`；文件一律 UTF-8。
- 迁移/换机时须整份 `.venv`（或按 `requirements.lock` 重建），不能混用系统解释器。

---

## 7. fetch 链路 / gate 规则 / 为何 exit=20

> 【部分过期 · 历史存档】§7.1 的源链顺序（如「A 股指数 akshare spot → efinance → easyquotation」「板块截断到 20 条」「新闻 CLS 主 → 东财 em_news 兜底」）与行号引用（`fetch.py` 522–528）反映 `ba79ff0` 时期实现；指数侧 `efinance` 后续已移除，板块全行业与多源新闻链路亦已调整。§7.2 日历 gate 原则仅作当时参考，具体以 `tools/lib/calendar_gate.py` 当前代码为准。

### 7.1 `tools/fetch.py::run_fetch` 顶层链路（按阶段）

1. **锁**：`FileLock(.runtime/locks/<date>-<slot>.lock)`，忙 → `EXIT_LOCK_BUSY=50`；陈旧锁回收。
2. **Gate**（`resolve_gate`，见 7.2）：不允许 → 直接返回 `EXIT_GATE_SKIP=10` / `EXIT_CLOCK_WINDOW=60` / `EXIT_HARD_FAIL=30`。
3. **A 股指数**：akshare spot → efinance → easyquotation → akshare daily（首个成功，记 `ok`/`fallback`）。
4. **板块**：`akshare.stock_board_industry_summary_ths`（当前被截断到 20 条）。
5. **涨跌家数 / 情绪 / 资金**：akshare，各自 `try` 降级为 `unavailable`，**不补 0**。
6. **新闻**：CLS 主 → 东财 `em_news` 兜底；6b 另有 CNINFO+EM 公告并入 company 类。
7. **海外**：`multi_source`（本切片新增，首选）→ `yfinance` → `akshare.global` 兜底；首个成功 `break`。
8. **最低可行阈值**：`has_indices(len>=3) or (has_news and has_overseas) or has_news`，否则 `EXIT_HARD_FAIL=30`。
9. **组装** `overview / a_share / watchlist / mainlines / us / jpkr / mapping / news`，写原子 JSON。

**退出码判定（关键）**（`tools/fetch.py` 522–528 行）：

```python
prov_statuses = {v.get("status") for v in provenance.values()}
if "unavailable" in prov_statuses or "stale" in prov_statuses or not has_indices or news_obj_status != "ok":
    data_status = "partial"; exit_code = EXIT_PARTIAL   # 20
else:
    data_status = "ok"; exit_code = EXIT_OK              # 0
```

即：**只要 provenance 里出现任意 `unavailable`（或索引不足 3、或新闻非 ok），整体就是 `partial` → exit 20。**

### 7.2 `tools/lib/calendar_gate.py::resolve_gate` 规则

- 日历未覆盖 `issue_date` 或 `issue_date+1` → `EXIT_HARD_FAIL=30`。
- `morning`/`evening`：非交易日 → `EXIT_GATE_SKIP=10`。
- `single`（周末单刊）：仅当「当天休市且次日开市」才放行，否则 `10`。
- 时间窗：早于档期 ≤`early_wait_sec(120)` 原地等待；早太多 → `EXIT_CLOCK_WINDOW=60`；晚于档期超 `late_grace_min(15)` 且无 `--allow-late` → `60`。
- 通过 → `EXIT_OK=0` 并给出 `window_from/to`、`is_trading_day`、`consecutive_closed_days`。

### 7.3 为什么 owner 冒烟得到 exit=20 partial（根因链）

1. `yfinance` 全符号 429 → `fetch_overseas_yfinance` 抛 `EmptyDataError`（`jpkr=null`）。
2. `akshare.global` 兜底仅补到美股（US 3 指数），**日韩仍为空**。
3. → `provenance["jpkr"].status = "unavailable"`。
4. 同时板块只有 20 条（封顶）、新闻仅 14 条（`news_status` 未达 `ok`，多为 `partial`）。
5. 由 7.1 判定：`"unavailable" in prov_statuses` 成立 → `data_status="partial"`、`exit=20`。

**一句话根因：境外源（yfinance）被 429 限流 + akshare 兜底覆盖不到日韩，导致 `jpkr` 不可用，叠加板块/新闻未达 ok，使整体判 `partial` 并返回 20。** 本切片的 `overseas_multi` 通过 sina/tencent/push2 直连补齐日韩后，可让 `jpkr` 从 `unavailable` 变为可用（见第 8 节实测）。

---

## 8. 本切片实测：6 条源链实际可用性（逐组）

> 【历史存档】本节网络实测结果与 `provenance` 样本为 2026-12-24 出口网络与源端限流状态下的观测；各源端点可用性随时间与出口 IP 变化，且后续海外新鲜度/熔断逻辑已更新（如美债 10Y 通过 `TNX` 多源获取，`^TYX`/`^IRX`/`^KQ11` 不在当前配置符号内）。

`tools/sources/overseas_multi.py` 按序尝试：Yahoo chart → Stooq → sina → tencent → akshare/push2 → yfinance，逐符号「首个成功即用」。以下为本次真实网络实测（`-X utf8`）：

| 步骤 | 主机 / 端点 | 结果 | 证据 |
|---|---|---|---|
| 1 yahoo | `query1.finance.yahoo.com/v8/finance/chart/...` | **不可用** | HTTP `403`，返回 Yahoo 错误页（sad-panda HTML） |
| 2 stooq | `stooq.com/q/l/?s=...&e=csv` | **不可用** | 所有符号返回通用 404 HTML（`Date,` 表头缺失）；requests 富连接直接 `Max retries exceeded` |
| 3 sina | `hq.sinajs.cn`（Referer finance.sina.com.cn） | **可用** | `gb_$dji/$ixic/$inx/$sox`、`int_nikkei`、`fx_susdjpy/susdkrw/susdcny`、`hf_GC/hf_CL`、`gb_nvda...` 全部拿到（GBK 解码） |
| 4 tencent | `qt.gtimg.cn` | **部分可用** | `usDJI/usIXIC/usINX/usVIX/usNVDA...` 可用；`usSOX/usTNX` 空 |
| 5 akshare/push2 | `push2.eastmoney.com` 直连 + akshare 库 | **部分可用** | 直连可取 `100.SPX/NDX/DJIA/N225/KS11/UDI`、`101.GC00Y`；akshare 库 `index_global_spot_em` 抛 `Push2RateLimitError` |
| 6 yfinance | `yfinance` | **不可用** | 全符号 `YFRateLimitError` 429 |

**provenance（实测，一次完整调用）**：

```
yahoo     unavailable  count=0   yahoo HTTP 403 (blocked/rate-limited)
stooq     unavailable  count=0   stooq: non-CSV response (blocked)
sina      fallback     count=20  (首选成功源已失效 → 记为 fallback)
tencent   fallback     count=1   (补 VIX)
akshare   fallback     count=2   (补 美元指数 DXY + 韩国KOSPI)
yfinance  unavailable  count=0   YFRateLimitError 429
```

**实测产出（`fetch_overseas_multi()` 直调）**：

- `us_obj.indices` = `GSPC, IXIC, DJI, SOX, VIX`（5 条）；`bond_fx.dxy≈106.2`，`us10y=null`（TNX/TYX/IRX 无源，如实置空）。
- `jpkr_obj` = `nikkei225≈44946.6 / kospi≈5262 / usdjpy≈161.85 / usdkrw≈1335.6` —— **基线中为 null 的日韩，现已补齐**。
- `extras.leaders` = 10 条美股（NVDA…TSM）；`commodities` = 黄金+原油；`fx` = 美元/日元、/韩元、/人民币。
- 日韩个股 leaders、KOSDAQ(KQ11)、美债收益率：本次无可用源，如实标 `unavailable` / `null`，**未编造、未补 0**。

**经 `tools/fetch.py` 实际调用的入口** `adapters.fetch_overseas_multi_chain(ov_cfg)` 实测（约 28s）：

```
us: ['GSPC','IXIC','DJI','SOX','VIX']
jpkr: {'nikkei225':44946.64,'kospi':5262.37,'usdjpy':161.85,'usdkrw':1335.6}
leaders: 10  commod: 2
```

---

## 9. 交付物

- 适配器：`tools/sources/overseas_multi.py`
  - 公开 API：`fetch_overseas_multi(symbols_cfg=None) -> (us_obj, jpkr_obj, extras, provenance)`（形状与 slice-C 契约一致）。
  - 任一符号失败不抛；全部失败才抛 `RuntimeError`；所有失败均写入 `provenance`（`ok`/`fallback`/`unavailable` + `count/reason/latency_ms`）。
  - 各源函数 `_fetch_<source>` 可被离线 monkeypatch。
- 测试：`tests/test_overseas_multi.py`（全离线，6 例全绿）
  - 覆盖：首源 429 → 次源兜底；us/jpkr/extras 形状稳定；部分符号失败不抛、不补 0；provenance 区分 `ok` vs `fallback`；全失败才抛；cfg 过滤。
  - 末行：`6 passed in 0.05s`

> 说明：`tools/fetch.py` 已在 `ov_chain` 首选 `multi_source`（`adapters.fetch_overseas_multi_chain`），本切片无需改动 `fetch.py`；`docs/verify/` 目录本切片自建。
