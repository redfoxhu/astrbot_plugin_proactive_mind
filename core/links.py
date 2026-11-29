"""B 站链接相关的小工具（插件与主流程共用）。

为什么单独放一个模块：唤醒消息要把 BV/分P 写进正文才能触发
``astrbot_plugin_video_storyboard`` 这类消息钩子插件，而那个插件只认 URL 里的
``?p=N``；主流程（投递唤醒）和引擎（记计划）都要用同一套解析规则。
"""

from __future__ import annotations

import re

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")


def extract_page_hint(text: str) -> int:
    """从文字里猜要看的第几个分P（``?p=3`` / ``P3`` / ``第3个P``）。"""
    if not text:
        return 0
    m = re.search(r"[?&]p=(\d{1,3})", text) or re.search(r"page\s*[=＝]\s*(\d{1,3})", text, re.I)
    if m:
        return max(0, int(m.group(1)))
    m = re.search(r"第\s*(\d{1,3})\s*个?\s*[PpＰ]", text)
    if m:
        return max(0, int(m.group(1)))
    m = re.search(r"(?<![A-Za-z0-9])[PpＰ]\s*(\d{1,3})(?!\d)", text)
    if m:
        return max(0, int(m.group(1)))
    return 0


def extract_bv(text: str) -> str:
    """取文本里第一个 BV 号。"""
    m = BV_RE.search(text or "")
    return m.group(0) if m else ""


def compose(bv: str, part: int = 0) -> str:
    """拼成插件认识的链接形态（part>1 时带 ``?p=N``）。"""
    if not bv:
        return ""
    url = f"https://www.bilibili.com/video/{bv}/"
    return f"{url}?p={int(part)}" if part and int(part) > 1 else url


def extract_video_link(text: str) -> str:
    """从文字里抠出目标视频链接；BV 优先，其次 b23 短链 / 完整链接。"""
    if not text:
        return ""
    bv = extract_bv(text)
    if bv:
        page = extract_page_hint(text.replace(bv, " "))
        return compose(bv, page)
    short = re.search(r"https?://b23\.tv/[0-9A-Za-z]+", text)
    if short:
        return short.group(0)
    full = re.search(r"https?://(?:www\.)?bilibili\.com/video/[^\s）)]+", text)
    return full.group(0) if full else ""
