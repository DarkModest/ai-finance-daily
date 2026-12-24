# Slice A — A股新闻/快讯/政策 多源适配器 验证记录

- 模块：`tools/sources/news_cn.py`
- 测试：`tests/test_news_cn.py`（全离线，monkeypatch 假数据源，无网络）
- 环境：`F:\git-repo\ai-finance-daily\.venv\Scripts\python.exe`（Python 3.12.13，akshare 1.20.94）
- 探测时间：2026-12-24 14:0x（Asia/Shanghai），均为匿名访问，无登录/无验证码/无代理。

## 公共 API（供编排层 import）

```python
NEWS_SOURCES: list[tuple[str, Callable[[], list[dict]]]]
def collect_news(max_total: int = 300) -> tuple[list[dict], dict[str, dict]]
item = {"title": str>=6, "source": str, "published_at": "%Y-%m-%dT%H:%M:%S+08:00",
        "time": "HH:MM", "url": str|None, "raw": str|None}
provenance[name] = {"status": "ok"|"fallback"|"unavailable"|"blocked",
                    "count": int, "reason": str|None, "latency_ms": int}
```

`collect_news` 对每个源单独 try/except（一个源失败不影响其它），按**归一化标题去重（保序保留首条）**，并做**按源均衡配额**后再按 `max_total` 截断，避免单一高量产源把政策源挤出结果。

## 实测：全量 collect_news()

`TOTAL 300 条，耗时约 5.5s，归一化标题重复 0 条`。最终入榜条数（按源）：财联社 73 / 东方财富 20 / 新浪财经 20 / 同花顺 13 / 金十 11 / 第一财经 10 / 澎湃 8 / 中国证券网 19 / 中国证券报 20 / 央行 15 / 证监会 17 / 财政部 20 / 统计局 20 / 发改委 20 / 央视新闻联播 14。

## 逐源探测结果

状态口径：**通** = 返回≥1条实时数据并已纳入；**兜底** = 主路径失败用备用路径；**跳过** = 0 条或静态不可解析而未纳入；**受限/blocked** = 登录/验证码/403/连接失败/JS 渲染而无法匿名直取。

### 已纳入（NEWS_SOURCES 中的 15 个源）

| 源 | 入口 | 状态 | 实测条数 | 说明 / latency |
|---|---|---|---|---|
| 财联社电报 | 直连 `cls.cn/v1/roll/get_roll_list`（分页） | 通 | 120 | 见下「CLS 提升条数」；~2.5s（6页×0.3s间隔） |
| 东方财富快讯 | akshare `stock_news_global_em` | 通 | 200 | 标题/摘要/发布时间/链接齐全；~0.45s |
| 新浪财经 7x24 | 直连 `zhibo.sina.com.cn/api/zhibo/feed` page_size=100 | 通 | 100 | 比 akshare(20条) 量更大；~0.16s |
| 同花顺快讯 | akshare `stock_news_global_ths` | 通 | 20 | ~0.08s |
| 金十数据快讯 | 直连 `flash-api.jin10.com/get_flash_list`（x-app-id 头） | 通 | 16 | 标题多空，用正文首句派生标题；~0.09s |
| 第一财经 | 直连 `yicai.com/api/ajax/getlistbycid?cid=48` | 通 | 10 | JSON `NewsTitle/CreateDate/url`；~0.12s |
| 澎湃新闻 | HTML 首页 `<a>` 抽取 `/newsDetail*` | 通 | 9 | 仅日期精度（href 无时钟）；~0.52s |
| 中国证券网（上证报） | HTML `cnstock.com` `/commonDetail`、`/topicDetail` | 通 | 19 | ~0.19s |
| 中国证券报 | HTML `cs.com.cn` `/detail_`、`htmlInfo` | 通 | 30 | ~0.04s |
| 央行 | HTML `pbc.gov.cn/.../113469/index.html`（`/113469/` 过滤） | 通 | 15 | ~0.08s |
| 证监会 | HTML `csrc.gov.cn/csrc/c100028/common_list.shtml` | 通 | 17 | ~0.12s |
| 财政部 | HTML `mof.gov.cn/.../caizhengxinwen/`（`t2026`/`/202612/`过滤） | 通 | 25 | ~0.05s |
| 统计局 | HTML `stats.gov.cn/sj/zxfb/` | 通 | 23 | 列表内重复锚点已按标题去重；~0.21s |
| 发改委 | HTML `ndrc.gov.cn/xwdt/xwfb/` | 通 | 25 | ~0.05s |
| 央视新闻联播 | akshare `alternative_news_cctv(date)` | 通（含兜底） | 14 | 当日 0 条自动回退前一日；~0.8s |

> 政府/券商 HTML 列表页本身不带时钟，其条目 `time` 记为 `00:00`、`published_at` 取 href 中的 `YYYYMMDD`（无则当日）——**只反映日期精度，不臆造时刻**。

### 已探测但未纳入

| 源 | 入口 | 状态 | 条数 | 原因 |
|---|---|---|---|---|
| 华尔街见闻 | `api-one.wallstcn.com` / 首页 | 受限(blocked) | 0 | API `ConnectionError`（网络不可达）；首页 JS 渲染无可解析锚点 |
| 界面新闻 | `jiemian.com` 首页 | 跳过 | — | 首页可解析到文章标题，但非结构化快讯、`a.jiemian.com` ajax 端点 404；本切片未纳入 |
| 证券时报 | `stcn.com/article/list/kx.html` | 跳过 | 0 | HTTP200 但静态 HTML 仅页脚锚点，正文 JS 渲染 |
| 证券日报 | `zqrb.cn` | 跳过 | 0 | HTTP200 但锚点为 JS 模板占位 |
| 格隆汇 | `gelonghui.com/api/live/list` | 跳过 | 0 | HTTP404 |
| 国务院（最新政策） | `gov.cn/zhengce/zuixin/` | 跳过 | 0 | HTTP200 但列表由 JS 模板（`listArrP[i].TITLE`）渲染，静态无标题 |
| 工信部 | `miit.gov.cn` API/列表 | 受限 | 0 | `getArticleList` API 404；列表页 JS 渲染无可解析锚点 |

## CLS（财联社）提升条数与去重

- akshare `stock_news_global_cls` 固定 `rn=20` 只返回最新 20 条。本模块**直连同一端点**并复刻其签名：
  `params={app, category, last_time, os:web, refresh_type:1, rn:20, sv:8.4.6}`，
  `sign = md5( sha1( urlencode(params) ).hexdigest() )`。
- **分页游标**：以上一批的最小 `ctime` 减 1 作为下一批 `last_time`，连续请求 6 页（每页 20，间隔 0.3s），并用 `id` 去重 → 实测 120 条不同电报（间断测试同样得 120 distinct）。
- 标题：优先 `title`；为空时从 `content` 提取 `【...】` 首标题或首句，并剥掉「财联社X月X日电，」式电头。
- 采集后由 `collect_news` 再做**标题归一化去重**（空白/中英标点/括号去除后取前 80 字，保序保留首条），全量 300 条内重复标题计数为 0。

## 测试

```
.venv/Scripts/python.exe -m pytest tests/test_news_cn.py -q
7 passed in 0.01s
```

覆盖：多源合并、单源失败不中断且被记录、重复标题去重（保留首条）、`max_total` 截断、item 结构与时间格式、短标题丢弃、注册表形状。全部离线（monkeypatch `NEWS_SOURCES`，无网络）。
