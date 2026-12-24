# Slice D — 手机竖屏（portrait）阅读优化 · 验证记录

范围：`templates/issue.html.j2`、`templates/archive.html.j2`、`assets/app.css`、`assets/app.js`。
桌面大报版式不变（所有新样式都在 `@media (max-width:640px)` 内；桌面仅新增非视觉的锚点滚动偏移）。

## 验证表（Orca headless，port 4180，`--no-latest` 渲染到 `_verify_shots/public_d`）

> clientWidth = 设定宽度 − 15px 经典滚动条；overflow 断言 `documentElement.scrollWidth ≤ clientWidth`。
> “console errors” 为加载后注入 `window.onerror`/`unhandledrejection` 采集器，再跑一轮交互（展开/收起/折叠、主题切换、归档搜索/筛选/清除、分页）后的捕获数。
> “min font” = 正文（p/li/dd 等）/ 次级元信息（.fine/.sec-note/.tag/.arc-meta…）两类各自的下限。

| viewport  | clientWidth | scrollWidth | overflow | console errors | min touch px | min font px (body/meta) | contrast (light / dark) | screenshot |
|-----------|-------------|-------------|----------|----------------|--------------|--------------------------|--------------------------|------------|
| 360x800   | 345         | 345         | 0        | 0              | 44           | 14 / 11                  | 4.56:1 / 5.81:1          | `_verify_shots/mobile_360x800.png` |
| 390x844   | 375         | 375         | 0        | 0              | 44           | 14 / 11                  | 4.56:1 / 5.81:1          | `_verify_shots/mobile_390x844.png` |
| 412x915   | 397         | 397         | 0        | 0              | 44           | 14 / 11                  | 4.56:1 / 5.81:1          | `_verify_shots/mobile_412x915.png` |
| 430x932   | 415         | 415         | 0        | 0              | 44           | 14 / 11                  | 4.56:1 / 5.81:1          | `_verify_shots/mobile_430x932.png` |
| 1440x900  | 1425        | 1425        | 0        | 0              | (desktop)    | 16 / 11                  | 4.56:1 / 5.81:1          | `_verify_shots/desktop_1440x900.png` |
| 390x844 dark | 375      | 375         | 0        | 0              | 44           | 14 / 11                  | 6.43:1 / 9.50:1 (up/down) | `_verify_shots/mobile_390x844_dark.png` |
| archive 390x844 | 375    | 375         | 0        | 0              | 44           | 14 / 11                  | 4.56:1 / 5.81:1          | `_verify_shots/archive_390x844.png` |

- 唯一超过 clientWidth 的元素是行情走马灯 `.ticker-track`（跑马灯动画，祖先 `.ticker-view` 已 `overflow:hidden` 裁剪），属预期，不产生页面横向滚动。
- 对比度为文字前景/背景的 WCAG 比值（浅色/深色主题取各自最小值；`--flat` 灰色仅用于涨跌条图形段，非文字）。
- 锚点不被吸顶目录遮挡：`.toc` 实测高度 44–46px，JS 写入 `--toc-h`，`html` 用 `scroll-padding-top:calc(--toc-h + 14px)`、`section`/`.watch` 用同值 `scroll-margin-top`；实测 `#global` 标题 top=120 > 目录底部 46。
- 模板测试（未改动）：`.venv/Scripts/python.exe -m pytest tests/test_render_and_archive.py tests/test_validate.py -q` → **6 passed**（含 `—（已停披露）` 字面量与新闻标题转义断言）。

## 改了什么

1. **吸顶快捷目录（竖屏）**：`.toc` 改为单行、横向可滑（隐藏滚动条），每项 `min-height:44px`，不再折两行；`--toc-h` 由 `app.js` 实时写入，配合 `scroll-padding-top`/`scroll-margin-top` 保证跳转后锚点标题不被吸顶栏盖住。
2. **宽表 → 卡片堆叠（竖屏）**：
   - A股指数表 `.idx-table`：每行变卡片，指数名/代码 + 涨跌幅药丸（红涨绿跌）在上，`点位 / 成交额` 带标签在下。
   - 美日韩表 `.gl-table`：分组标题保留，每行变卡片（品种名 + 最新值 + 涨跌药丸）；360/400 以下进一步两行排布。
   - 归档 `.arc-list/.arc-row`：每期变卡片（日期块 + 标题 + 行业标签 + 刊次按钮），分页/阅读器保持。
3. **触控与字号**：竖屏下所有可点控件（目录、主题、chip、工具按钮、折叠头、分页、刊次、搜索框、正文内链接）统一 `min-height:44px`；正文字号 ≥14px，次级/元信息 ≥11px；搜索框 `font-size:16px` 防 iOS 缩放。
4. **A股量能/资金/情绪**：`.ov-stats` 三块改为卡片（描边+圆角+浅底），涨跌分布条加高加圆角，更易读。
5. **安全区**：`theme/archive` 的 `<meta viewport>` 加 `viewport-fit=cover`；`max-width:640px` 下 `.wrap`/`.footer`/`.ticker-label` 用 `env(safe-area-inset-*)` 留边。
6. **桌面零回归**：表格、分栏、报头在 `>640px` 完全沿用原大报样式；截图 `desktop_1440x900.png` 与基线一致。

保留行为：`data-theme` 深浅切换 + `localStorage`、折叠清单、归档搜/筛/分页、内联 `<script id="report">`/`<script id="archive-data">` JSON、无外链脚本/CSS、模板空值渲染 `—`（`—（已停披露）` 保留）。
