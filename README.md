# AI 财经日报

纯静态财经日报流水线：A 股为主、美日韩为辅，国内本机定时抓数与生成，GitHub Pages 仅做静态托管（无数据库、无服务端、无外链脚本）。

> 在线站点：**https://darkmodest.github.io/ai-finance-daily/**（GitHub Pages 仅托管静态 `public/`，无数据库、无服务端、无外链脚本）。

## 数据来源与更新机制

- **行情/指数**：静态构建 A股指数主源为腾讯 `qt.gtimg.cn`（含 `is_stale` 与成交额），新浪 `hq.sinajs.cn`（带 `Referer`）互备，不走东财 `push2`；失败时按数据源链路降级，缺失字段标 `—`，绝不补 0。
- **市场宽度与涨跌停**：静态构建主源为财联社 `emotion`（`limit_up` 用含 ST 的 `up_num`，另附 `limit_up_ex_st` 不含 ST 参考），备胎 `limit_pool_cls` / 腾讯快照聚合 → 乐咕乐股冷备。
- **昨日成交额与同期对比**：当日分时累计曲线与收盘全天总额落盘到本地 `cache/turnover/`（gitignored），次日稳态 0 次昨日上游请求；仅冷启动/昨日快照缺失或中断时走 `tencent_kline` / `ths_kline` / 交易所官方 `sse_szse` 兜底一次并落盘（绕开 `push2his`）。
- **东财熔断分域**：`push2` / `push2his` / `push2ex` / `datacenter` 各自独立熔断，单个子域 502/429 不再连坐其它子域。VPS `quote.service` 独立适配与参考补丁见 `deploy/quote_service/`（`quote.service` 源码不在仓内，待 `#168` 合并后按 README 部署）。
- **海外行情**：优先 `overseas_multi` 多源链（Yahoo/Stooq/新浪/腾讯/push2 直连等）与 `yfinance` / `akshare.global` 兜底；配置符号仅含美股宽基（`^GSPC`/`^IXIC`/`^DJI`/`^SOX`）、美债 10Y `^TNX`、美元指数 `DX-Y.NYB`、日经 `^N225`、韩国 KOSPI `^KS11`，不配置 `^TYX`/`^IRX`/`^KQ11`（无对应口径源时如实标 `null`/`—`，不编造）。
- **资金口径**：资金卡展示「北向成交额」（标注「成交额（非净买入）」，东财 `datacenter` 失败时 HKEX 官方日统计兜底）与主力资金净额（主源腾讯 `market_snapshot()` 沪深聚合 `main_net_source="tencent"`，腾讯口径 ≠ 东财口径，绝不混比；低频降级 `tencent.market_snapshot → push2his fflow → akshare → efinance`，绝不进 60s 实时轮询），不放南向资金净买入字段。
- **新闻**：财联社、东方财富、新浪财经、金十数据、巨潮/交易所公告、澎湃、央视等公开 RSS/接口，经财经相关性门控、去重与时间窗过滤后进入日报。
- **大模型（近期要闻）**：全站唯一 LLM 为 SenseNova **`sensenova-6.9-flash`**（`provider: openai_compatible`，`base_url: https://token.sensenova.cn/v1`），通过环境变量 **`SENSENOVA_API_KEY`** 提供密钥（支持运行时读取 gitignored `.env`，真实环境变量优先），`llm.timeout_sec: 60`（单次读超时）、`llm.connect_timeout_sec: 10`（每次请求前 TCP+TLS 握手探活超时，链路挂死时快速失败并重试）与 `llm.total_budget_sec: 150`（整个 `http_chat` 调用墙钟预算）。`news_rank` 通过 `use_llm: llm` 复用该全局配置，不单独配置模型；筛选阈值 `score_threshold: 70`、`min_items: 0`、`max_items: 10`，权重 `llm: 0.9 / rule: 0.1 / a_share_bonus: 0`。提示词按 0–40 / 41–69 / 70–84 / 85–100 四档「产业外溢影响力」打分（不看股票简称或标签；候选 payload 不喂 `rule_score`），只有行业/产业链级与全市场级事件够格入选。原 `rule_fallback` 机械兜底与 `a6api` 网关均已移除：LLM 未配置、缺 key、超时、HTTP 错误或坏 JSON 时，`news_rank` 返回 `mode="failed"`、`status="error"`、`items=[]`、`llm_available=false`，页面顶部与 `02 近期要闻` 区块显式渲染 `LLM 生成失败` 告警横幅（`role="alert"`）并注明「本期未更新」，**绝不降级生成规则兜底摘要**；若历史窗口已有要闻则照常保留展示，若历史也为空只显示失败告警不显示空态。
- **更新机制**：数据抓取与渲染在本地/受控环境执行，工作日按早刊/晚刊生成；生成后的静态站点通过 GitHub Actions 部署 `public/` 到 GitHub Pages。仓库不保存抓取原始数据目录 `data/fetched/`。

## 页面结构（与模板 `templates/issue.html.j2` 对齐）

严格按以下七节顺序渲染（节号与 `h2` 标题取自模板）：

1. `01 盘面总览`（五大宽基指数、涨跌家数分布、量能与昨日对比、资金/情绪）
2. `02 近期要闻`（LLM 辅助筛选的近期要闻卡片，卡片仅标 `MM/DD` 日期：渲染时按期从最早到当前正序回放 `public/issues/**/data.json` 的 `news_rank` 条目，同页按期次 `morning → single → evening`、`rank` 升序入队首，超过 10 条队尾出列；跨期按标准化 URL、标准化标题、轻量文本相似度去重，命中重复直接跳过并保留旧文案与原位置，局部 `news.id` 不参与跨期去重。聚合为纯视图层，不改写 `data.json` / `latest.json` / schema；单期 LLM 失败时保留顶部与区块内告警横幅并继续展示历史留存要闻）
3. `03 我的关注`（置顶墨色专区：半导体、光伏、创新药、券商；正文相关处标 `★关注`）
4. `04 动态主线行业`（主线行业全展开、龙头、看点与跳转锚点）
5. `05 全量快讯清单`（政策 / 宏观 / 公司公告 / 快讯 四类折叠分组，全量保留不删减）
6. `06 美日韩`（美股、美债收益率与汇率、日韩股市 + A 股板块映射参考）
7. `07 365 天归档`（关键词搜索、刊次/行业筛选、分页、上一期/下一期步进）

## 环境要求与依赖

- **推荐 Python 3.12.x**（本机若默认 `python` 为 3.14.x，建议通过 `uv venv --python 3.12 .venv` 创建隔离虚拟环境，避免部分三方金融数据依赖在新版 Python 下的兼容性问题）。
- 依赖锁文件：`requirements.txt`（运行依赖）、`requirements-dev.txt`（含 pytest）、`requirements.lock`（含 SHA-256 哈希锁）。
- 安装示例（使用 `uv`）：
  ```bash
  uv venv --python 3.12 .venv
  uv pip install --python .venv/Scripts/python.exe --require-hashes -r requirements.lock
  uv pip install --python .venv/Scripts/python.exe -r requirements-dev.txt
  ```
- 运行时直接依赖：`requests`、`PyYAML`、`Jinja2`、`jsonschema`、`akshare`、`efinance`、`easyquotation`、`yfinance`（均为 MIT / BSD / Apache-2.0 许可，无 GPL/AGPL）。
- 开发依赖：`pytest`。

## 目录结构

```text
.github/workflows/pages.yml    # 仅托管 public/，无 schedule/Python/pip/secrets
config.yaml                    # 站点、关注板块、主线白名单、调度与源配置
config/holidays_cn.json        # 交易日历离线兜底
schemas/                       # data.schema.json / report.schema.json (2020-12)
prompts/                       # morning.md / evening.md / single.md
templates/ & assets/           # Jinja2 模板与零外链静态资源
tools/
  preflight.py                 # 环境、目录、配置与时钟检查
  fetch.py                     # 抓数编排、gate、重试退避熔断、原子落盘
  validate.py                  # A/B 组 schema、数字回查零容差、禁词与渲染门禁
  render.py                    # 静态站点渲染（内联 report.json，file:// 可开）
  rank_news.py                 # 近期要闻筛选（唯一 LLM：SenseNova；失败显式告警，无规则文案兜底）
  requalify_news.py            # 旧队列复评清洗（新标尺重打分，<70 剔除，≥70 保留并更新分数/理由）
  build_archive_index.py       # 扫描磁盘生成 archive/index.json 与 365 天滚动清理
  publish.py                   # 默认 preview-only；FIN_DAILY_PUBLISH=1 才允许白名单提交
  notify.py                    # 离线卡片格式化（行数受 card_lines 约束）与脱敏检查
  lib/                         # 配置、日历 gate、日志脱敏、锁、原子写、禁词与数据校验
  sources/                     # akshare / efinance(仅资金流兜底) / easyquotation / news_cn / overseas_multi 适配层
data/fetched/                  # 抓取数据事实层（本地生成）
content/issues/                # 报告展示层 JSON（本地生成）
public/                        # Pages 托管产物根（含 .nojekyll）
tests/                         # pytest 单测、故障注入与离线夹具
```

## 退出码约定（`tools/fetch.py` / `tools/validate.py`）

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功（`quality=ok`） |
| `10` | gate 正常跳过（非本期/休市规则跳过，不发通知） |
| `20` | 部分降级（仍达到可用门槛，缺失字段标 `null`/`unavailable`，绝不补 0） |
| `30` | 硬失败 / 日历不可用 / 低于最低门槛 |
| `40` | 环境、配置、依赖或网络出口不合格 |
| `41` | 数据或报告校验失败 |
| `50` | 文件锁冲突（已有活跃任务） |
| `60` | 时钟或启动窗口越界 |
| `70` | 未预期异常 |

## 常用命令（本地预览，不推送）

```bash
# 1. 环境预检（离线）
.venv/Scripts/python.exe tools/preflight.py --offline

# 2. 运行全部单元测试
.venv/Scripts/python.exe -m pytest -q

# 3. 抓数（默认受 gate 约束；本地冒烟可加 --skip-gate --allow-late）
.venv/Scripts/python.exe tools/fetch.py --slot evening --date 2026-12-24 --skip-gate

# 4. 校验、渲染与归档索引重建
.venv/Scripts/python.exe tools/render.py --data data/fetched/2026/12/2026-12-24-evening.json
.venv/Scripts/python.exe tools/validate.py --site public

# 5. 默认 preview-only（未设 FIN_DAILY_PUBLISH=1 时严禁 commit/push）
.venv/Scripts/python.exe tools/publish.py --date 2026-12-24 --slot evening

# 6. 本地 HTTP 预览
.venv/Scripts/python.exe -m http.server 4173 --directory public
```

## 部署（GitHub Pages）

- 触发：推送 `main` 且变更 `public/**`，或手动 `workflow_dispatch`。
- 流程：`.github/workflows/pages.yml` 使用 `actions/configure-pages` → `actions/upload-pages-artifact`（`path: public`）→ `actions/deploy-pages`，以 `public/` 作为站点根。
- 权限：`contents: read`、`pages: write`、`id-token: write`；无 secrets、无 Python、无抓数步骤。

## 免责声明

本刊内容由程序自动抓取公开信息并整理，仅供研究参考，不构成投资建议。市场有风险，投资需谨慎；任何依据本刊内容作出的决策，其风险由决策者自行承担。所有数据以交易所及官方发布为准；如与官方数据不一致，以官方为准。

## License

MIT License. 详见 `LICENSE`。
