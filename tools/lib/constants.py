"""Shared constants, exit codes, and standard disclaimers."""
from __future__ import annotations

from datetime import timedelta, timezone

EXIT_OK = 0
EXIT_GATE_SKIP = 10
EXIT_PARTIAL = 20
EXIT_HARD_FAIL = 30
EXIT_ENV_FAIL = 40
EXIT_VALIDATE_FAIL = 41
EXIT_LOCK_BUSY = 50
EXIT_CLOCK_WINDOW = 60
EXIT_UNKNOWN = 70

TZ_SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

DISCLAIMER_LINES = (
    "本刊内容由程序自动抓取公开信息并整理，仅供研究参考，不构成投资建议。",
    "市场有风险，投资需谨慎；任何依据本刊内容作出的决策，其风险由决策者自行承担。",
    "所有数据以交易所及官方发布为准；如与官方数据不一致，以官方为准。",
)
DISCLAIMER_TEXT = "".join(DISCLAIMER_LINES)
INLINE_DISCLAIMER = "仅供研究参考，不构成投资建议。"
DEMO_DISCLAIMER = "本页为示例假数据，仅供研究与原型演示，不构成任何投资建议。"

EDITION_SLOTS = {
    "morning": "08:15",
    "evening": "17:30",
    "single": "18:00",
}

EDITION_LABELS = {
    "morning": "早刊",
    "evening": "晚刊",
    "single": "单刊",
}

WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

A_SHARE_INDICES = (
    ("000001", "上证指数", "sh000001"),
    ("399001", "深证成指", "sz399001"),
    ("399006", "创业板指", "sz399006"),
    ("000688", "科创50", "sh000688"),
    ("899050", "北证50", "bj899050"),
)

A_SHARE_INDEX_CODES = tuple(code for code, _, _ in A_SHARE_INDICES)

US_SYMBOLS = (
    ("^GSPC", "GSPC", "标普500"),
    ("^IXIC", "IXIC", "纳斯达克"),
    ("^DJI", "DJI", "道琼斯"),
    ("^SOX", "SOX", "费城半导体"),
    ("^VIX", "VIX", "VIX"),
)

NEWS_CATEGORIES = ("policy", "macro", "company", "flash")
NEWS_CATEGORY_LABELS = {
    "policy": "政策",
    "macro": "宏观",
    "company": "公司公告",
    "flash": "快讯",
}

BLOCK_TYPES = (
    "overview",
    "watchlist",
    "mainlines",
    "markets",
    "mapping",
    "news_group",
    "archive_nav",
    "note",
)

SECTOR_ID_MAP = {
    "半导体": "semiconductor",
    "光伏": "solar",
    "创新药": "innovative_drug",
    "券商": "broker",
}
