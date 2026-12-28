# quote.service 适配模块（纯标准库，未自动部署）

## 为什么有这个目录

生产 VPS 的 `/home/findaily/quote/app.py`（systemd `quote.service`）不在本仓库里，且当前任务要求 **不能修改/重启 VPS**，必须等 `#168` 合并后由 owner/deployer 手动部署。这里放的是可 review 的适配模块、参考改版和部署说明。

所有 Python 文件只依赖标准库，可直接放在 `/home/findaily/quote/` 下由 `/usr/bin/python3` 运行；不会导入 `requests`、`pandas`、`akshare` 或仓库 `tools.*`。

## 文件

- `quote_adapter.py`：纯标准库适配层
  - `get_breadth(force_refresh=False, now=None, market_open=None)`：市场宽度 11 键契约
  - `get_turnover(now=None, today_amount_yuan=None, ...)`：今日累计成交额 + 昨日同期/全天对比
  - `record_turnover_point(...)` / `load_yest_snapshot(...)` / `get_yesterday_curve(...)`：本地日快照读写
  - `fetch_watch_fund_flow(code)`：关注股资金流（按需调用，**不在 60 秒轮询里**）
  - `market_status(dt)` / `prev_trading_day(day)`：开闭市与上一交易日判断
- `app_patched_reference.py`：参考改版 `app.py`，展示接入方式；**仅作 review 参考，不会自动部署**
- `.gitignore`：忽略 `deploy/quote_service/cache/`，本地缓存不污染 git
- `../../tests/test_ds_opt_quote_service.py`：离线单测（monkeypatch 网络函数，零真实网络）

## 后续部署步骤（等 `#168` 合并后由 owner/deployer 执行）

以下命令只是文档说明，本分支未对 VPS 执行任何操作：

1. 先对比线上文件与参考改版，**不要直接覆盖**。线上 `app.py` 可能已在 2026-12-25 本地快照之后发生改动（例如指数列表、字段或日志）：
   ```bash
   diff -u /home/findaily/quote/app.py app_patched_reference.py
   ```
   参考改版的 `INDEX_LIST` 使用当前仓库 5 个展示指数（`sh000001, sh000680, sz399006, sh000688, bj899050`），同时保留 `sz399001` 在抓取代码里供沪深成交额合计使用（会作为额外 `items` 返回，前端按 code 匹配，无害）。若线上列表/字段不同，先手工合并差异。
2. 复制适配模块：
   ```bash
   sudo cp quote_adapter.py /home/findaily/quote/quote_adapter.py
   ```
3. 备份线上 `app.py` 后再应用改动：
   ```bash
   sudo cp /home/findaily/quote/app.py /home/findaily/quote/app.py.bak-$(date +%s)
   # 按 diff 结果把参考改动合入 /home/findaily/quote/app.py
   ```
4. 可选：先跑离线自检（不联网）：
   ```bash
   cd /home/findaily/quote && python3 app.py --selftest
   ```
5. 重启服务：
   ```bash
   sudo systemctl restart quote.service
   sudo systemctl status quote.service --no-pager
   curl -s http://127.0.0.1:8791/quote
   ```

## `/quote` 新增 `breadth` 契约（恰好 11 键）

```json
"breadth": {
  "ts": "2026-12-28T11:30:00+08:00",
  "src": "cls",
  "stale": false,
  "up": 2532,
  "flat": 204,
  "down": 2839,
  "limit_up": 45,
  "limit_down": 39,
  "limit_up_ex_st": 41,
  "paused": 10,
  "total": 5575
}
```

- `ts`：ISO-8601 字符串（上海时区 `+08:00`），为数据抓取/快照时间。
- `src`：`"cls"`（主源财联社情绪）、`"cls_pool"`（涨跌停池 + 上一份快照的涨跌平家数合并）、`"legulegu"`（冷备 HTML）、`"none"`（从未成功抓取）。
- `stale` 规则：
  - 主源/冷备本轮抓取成功：`false`。
  - 本轮上游失败、返回 last-good 缓存：`true`（保留原 `ts`/`src`/数值）。
  - `cls_pool` 回退：涨跌平来自旧快照或为 `None`，固定 `stale=true`。
  - 从未成功抓取：`src="none"`、`stale=true`、数值全为 `null`。
  - 闭市（盘前/午休/盘后/周末/节假日）：**零上游请求**，直接原样返回最后一份快照（含其原 `ts` 与 `stale`，不伪造新鲜时间）。
- 字段映射（主源 `https://x-quote.cls.cn/v2/quote/a/stock/emotion`）：
  - `up` ← `up_down_dis.rise_num`
  - `down` ← `fall_num`，`flat` ← `flat_num`
  - `limit_up` ← `up_num`（**含 ST**）
  - `limit_up_ex_st` ← `int(up_ratio_num)`（**不含 ST**）
  - `limit_down` ← `down_num`，`paused` ← `suspend_num`
  - `total` = `up + flat + down`
  - 上游缺失字段保持 `null`，**绝不填假 0**；核心字段非法时抛错并走回退链。
- 回退顺序（仅开市）：
  1. 财联社情绪主源
  2. 财联社涨跌停池 `up_down_analysis`（`up_pool`/`down_pool`，`limit_up_ex_st` 统计 `is_st != 1` 的行）+ 上一份 last-good 的 `up/flat/down/paused`（没有则 `null`）
  3. legulegu `market-activity` HTML（纯标准库正则 + `HTMLParser`，核心缺失/验证码抛错）
  4. 全部失败：last-good 置 `stale=true`；没有 last-good 则全 `null`
- 缓存节流：`get_breadth` 自身按 `QUOTE_BREADTH_INTERVAL`（默认 60 秒）节流，同一周期内多次调用最多打一次上游。

## `/quote` `turnover` 契约

```json
"turnover": {
  "today_yi": 600.0,
  "yest_same_yi": 500.0,
  "yest_full_yi": 12000.0,
  "prev_yi": 12000.0,
  "prev_date": "2026-12-25",
  "chg_pct": 20.0,
  "asof": "10:00"
}
```

- 单位亿元，保留 1 位小数；`prev_yi` 与 `yest_full_yi` 相同。
- 今日累计：新浪 `hq.sinajs.cn/list=sh000001,sz399001` 第 10 个字段（下标 `[9]`，单位元）之和；参考改版复用同一批新浪行情响应，不再额外请求。开市时每次成功观测都会把 `HH:MM -> 累计元` 合并写入本地当日文件；`HH:MM >= "15:00"` 或显式 `full_day=True` 标记全天完成。
- 昨日同期：在昨日 `cum_yuan` 中取 `<= asof` 的最大分钟；`chg_pct = round((today_yuan / yest_same_yuan - 1) * 100, 2)`。
- 昨日同期不可用时：`yest_same_yi = null`；若昨日全天可用则 `chg_pct = round((today_yuan / yest_full_yuan - 1) * 100, 2)`（前端按 `prev_date` 展示前交易日对比），绝不对 0/缺失值计算。
- 昨日全天：仅当快照 `full_day=true` 且 `total_yuan > 0` 时提供。

### 本地缓存文件

默认目录 `QUOTE_CACHE_DIR`，未设置时为 `quote_adapter.py` 同级的 `cache/turnover/`（生产即 `/home/findaily/quote/cache/turnover/`）。

- `<cache>/YYYY-MM-DD.json`：当日累计曲线快照，原子写入（`.tmp` + `os.replace`）：
  ```json
  {
    "date": "2026-12-25",
    "cum_yuan": {"09:30": 10000000000.0, "10:00": 50000000000.0, "15:00": 1200000000000.0},
    "sh_yuan": 600000000000.0,
    "sz_yuan": 600000000000.0,
    "total_yuan": 1200000000000.0,
    "full_day": true,
    "source": "sina",
    "updated_at": "2026-12-25T15:00:00+08:00"
  }
  ```
  单位统一为 **元** 保存原始精度，返回 `/quote` 时才换算为亿元并四舍五入 1 位小数。
- `<cache>/fallback_attempts.json`：昨日外部回退尝试标记，记录 `{"<prev_day>": {"attempted_for": "YYYY-MM-DD", "result": "...", "ts": "..."}}`。

### 昨日快照有效性判定与外部回退（稳态 0 次昨日请求）

- 完整快照判定：`date` 匹配、`full_day=true`、`total_yuan > 0`、`cum_yuan` 至少含 1 个有效正数分钟点。
- 稳态：完整快照存在时只读本地文件，**0 次昨日外部请求**（即使适配器进程重启，文件仍在，仍为 0）。
- 外部回退仅在这些情况触发（且仅开市）：冷启动无快照、昨日中断（缺 `full_day` 或全天总额）、快照损坏/曲线缺失。每个自然日对同一 `prev_day` **最多尝试一次**（内存 + 磁盘 `fallback_attempts.json` 双重守卫，失败后不会在后续 60 秒轮询里反复打上游）。
- 回退来源（完全不使用 `push2his` / 东财分时）：
  1. 腾讯分时 `web.ifzq.gtimg.cn/appstock/app/day/query?code=sh000001` + `sz399001`（2 次 GET）：取 `data[code]["data"]` 中 `date == prev_day` 的分钟行，第 4 个 token 为累计成交额（元），合并沪深曲线并写本地快照；若最后分钟 `< 15:00`（昨日中断），尝试用日 K 补齐全天总额。
  2. 腾讯日 K `web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param=sh000001,day,,,10,` + `sz399001`：`item[8]` 单位为万元，`×10000` 转为元；只补全天总额，`cum_yuan` 留空，`yest_same_yi` 保持 `null` 而不是造假。
  3. 均失败：记录 `result="failed"`，继续使用已有部分本地快照（若有）或返回 `null` 字段。

## 闭市零上游保证

- `market_status(dt)` 按 `Asia/Shanghai`：周一至周五 `09:30–11:30`、`13:00–15:00`（含端点）为开市；周末与 `holidays.json` 休市日为闭市。
- `quote_adapter.get_breadth` / `get_turnover` 在闭市时（或调用方传 `market_open=False`）直接返回最后快照 / 仅读本地文件，**不发起任何 HTTP 请求**（包括不触发昨日外部回退）。
- `app_patched_reference.poll_once` 在 `resolve_status` 判为闭市时完全不调用 `fetch_once`，只更新 `market_open/session` 并复用内存里的 `items/breadth/turnover`；开 -> 闭切换时只用已抓到的最后成交额把当日 `full_day` 快照落盘一次，不请求上游。
- 测试覆盖：周六、午休、盘前、盘后、节假日，网络函数全部替换为「调用即断言失败」，断言 0 次调用且 last-good 原样保留。

## 60 秒轮询上游请求预算

- 开市每轮：1 次新浪批量行情（`sh000001` + 5 展示指数 + `sz399001` + watch 股票；失败回退 1 次腾讯 `qt.gtimg.cn`）+ 至多 1 次财联社情绪（`QUOTE_BREADTH_INTERVAL=60` 节流）。
- 昨日分时/日 K 只在冷启动/中断当天最多 1 轮（2~4 次 GET），之后当天不再请求。
- **不做**：`push2his` 分时/资金流、腾讯全市场 35 页榜单扫描、每轮关注股资金流请求。
- `fetch_watch_fund_flow(code)` 为独立按需函数（腾讯 `hsfundtab` 主源，按 5 日日期 + 主力净额对账才挂四档；失败回退新浪 `MoneyFlow.ssl_qsfx_zjlrqs`，新浪无四档返回 `null`），默认不接入 60 秒轮询，由后续独立接口/手动触发调用。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `QUOTE_CACHE_DIR` | `<adapter 目录>/cache/turnover` | 本地成交额快照目录 |
| `QUOTE_BREADTH_INTERVAL` | `60` | `get_breadth` 上游最小间隔（秒） |
| `QUOTE_UPSTREAM_TIMEOUT` / `UPSTREAM_TIMEOUT` | `8` | 适配层/参考 app 上游超时（秒） |
| `QUOTE_HTTP_RETRIES` | `2` | 429/5xx/超时的有界重试次数（指数退避） |
| `QUOTE_HOLIDAY_FILE` / `HOLIDAY_FILE` | `<adapter 目录>/holidays.json` | 休市日文件（扁平列表 / `{"holidays":[]}` / `{"years":{...}}`） |
| `INTERVAL` | `60` | 参考 app 轮询间隔（秒） |
| `QUOTE_HOST` / `QUOTE_PORT` | `127.0.0.1` / `8791` | 监听地址 |
| `WATCH_FILE` | `<app 目录>/watch.json` | 关注股列表 |
| `FORCE_MARKET` | `auto` | `auto`/`closed`/`open` 测试开关 |
| `FORCE_MARKET_FILE` | 空 | 每轮从文件读取强制模式 |
