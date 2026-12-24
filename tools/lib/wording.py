"""Banned phrases, exclamation marks, emoji, and wording gate."""
from __future__ import annotations

import re

BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("transition_filler", re.compile(r"(值得关注的是|需要注意的是|需要指出的是|值得一提的是|不难看出|由此可见|众所周知|总体来看|综合来看|综上所述|总而言之|总的来说|换言之)")),
    ("background_padding", re.compile(r"(在当前背景下|在此背景下|在当前市场环境下|近年来|随着.{0,12}的推进|随着.{0,12}的不断深化|新一轮)")),
    ("parallel_inflation", re.compile(r"(不仅.{0,20}而且|既.{0,16}又|一方面.{0,24}另一方面|无论.{0,16}还是)")),
    ("prediction_advice", re.compile(r"(或将迎来|有望迎来|或将受益|有望受益|值得期待|未来可期|或将带动|建议关注|建议逢低|可布局|配置价值凸显|震荡上行|慢牛|主升浪|保证收益|稳赚|包赚|抄作业)")),
    ("degree_hype", re.compile(r"(重磅|史诗级|炸裂|暴涨|暴跌|大爆发|极度|极为|显著|明显|大幅|充分体现|深刻|强劲动力|巨大空间)")),
    ("buzzword_verb", re.compile(r"(赋能|抓手|闭环|生态位|护城河|彰显|助力|注入动力|释放红利|提供有力佐证|形成共振)")),
    ("anonymous_source", re.compile(r"(据悉|据了解|业内人士表示|分析人士认为|市场人士指出|传闻|据传)")),
    ("listicle_title", re.compile(r"(三重利好|四大逻辑|\d+\s*大信号|三句话看懂)")),
    ("exclamation", re.compile(r"！")),
    ("emoji", re.compile(r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF]")),
)


def check_wording(text: str, *, allow_star: bool = True) -> list[dict[str, str]]:
    """Return list of wording violations found in text."""
    if not text:
        return []
    scan = text.replace("★", "") if allow_star else text
    hits: list[dict[str, str]] = []
    for category, pattern in BANNED_PATTERNS:
        for match in pattern.finditer(scan):
            hits.append({"category": category, "match": match.group(0)})
    return hits


def is_question_title(title: str) -> bool:
    return bool(re.search(r"([?？]$|为何|意味着什么|凭什么)", title or ""))
