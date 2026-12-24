# AI 财经日报

纯静态财经日报流水线：A 股为主、美日韩为辅，国内本机定时抓数与生成，GitHub Pages 仅做静态托管（无数据库、无服务端、无外链脚本）。

> 在线站点：**https://darkmodest.github.io/ai-finance-daily/**（GitHub Pages 仅托管静态 `public/`，无数据库、无服务端、无外链脚本）。

## 数据来源与更新机制

- **行情/指数**：AkShare、东方财富、新浪财经、腾讯行情等公开接口；失败时按数据源链路降级，缺失字段标 `—`，绝不补 0。
- **新闻**：财联社、东方财富、新浪财经、澎湃、央视等公开 RSS/接口，经财经相关性门控与标题清洗后进入日报。
- **更新机制**：数据抓取与渲染在本地/受控环境执行，工作日按早刊/晚刊生成；生成后的静态站点通过 GitHub Actions 部署 `public/` 到 GitHub Pages。仓库不保存抓取原始数据目录 `data/fetched/`。

## 页面结构（与原型及规划对齐）

严格按以下六节顺序渲染：

1. `01 盘面总览`（五大宽基指数、涨跌家数分布、量能与昨日对比、资金/情绪）
2. `02 我的关注`（置顶墨色专区：半导体、光伏、创新药、券商；正文相关处标 `★关注`）
3. `03 动态主线`（主线行业全展开、龙头、看点、编辑观察与跳转锚点）
4. `04 全量快讯清单`（政策 / 宏观 / 公司公告 / 快讯 四类折叠分组，全量保留不删减）
5. `05 美日韩市场`（美股、美债与汇率、日韩股市 + A 股板块映射参考）
6. `06 365 天归档`（关键词搜索、刊次/行业筛选、分页、上一期/下一期步进）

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
  build_archive_index.py       # 扫描磁盘生成 archive/index.json 与 365 天滚动清理
  publish.py                   # 默认 preview-only；FIN_DAILY_PUBLISH=1 才允许白名单提交
  notify.py                    # 离线卡片格式化（6/7/8 行）与脱敏检查
  lib/                         # 配置、日历 gate、日志脱敏、锁、原子写、禁词与数据校验
  sources/                     # akshare / efinance / easyquotation / cls / yfinance 适配层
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
