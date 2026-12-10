"""从一次 LLM 请求里抽出"被注入的记忆块"（面板「最近一轮注入的记忆」用）。

刻意不依赖 astrbot：只做纯文本扫描，方便单测。

支持的标记：
* LivingMemory —— ``<RAG-Faiss-Memory>…</RAG-Faiss-Memory>``（也可能是 ``<RAG-xxx-Memory>``）；
* 其它常见写法 —— ``<memory>…</memory>`` / ``<memories>…</memories>``。

只取"记忆块"本身，平台对话流水（普通 user/assistant 文本）不会被算进来。
"""

from __future__ import annotations

import re
from typing import Any

MEMORY_BLOCK_PATTERNS = (
    re.compile(r"<RAG-[A-Za-z0-9_\-]*Memory>(.*?)</RAG-[A-Za-z0-9_\-]*Memory>", re.S),
    re.compile(r"<memory>(.*?)</memory>", re.S | re.I),
    re.compile(r"<memories>(.*?)</memories>", re.S | re.I),
)

MAX_BLOCK_CHARS = 6000
MAX_BLOCKS = 6


def texts_from_req(req: Any) -> list[tuple[str, str]]:
    """把请求里可能装记忆文本的位置都翻一遍，返回 ``[(来源, 文本)]``。"""
    out: list[tuple[str, str]] = []

    def add(source: str, value: Any) -> None:
        if isinstance(value, str) and value.strip():
            out.append((source, value))

    add("system_prompt", getattr(req, "system_prompt", None))
    add("prompt", getattr(req, "prompt", None))

    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list):
        for item in parts:
            if isinstance(item, dict):
                add("extra_user_content_parts", item.get("text"))
            else:
                add("extra_user_content_parts", getattr(item, "text", None))

    for attr in ("contexts", "messages", "conversation"):
        items = getattr(req, attr, None)
        if not isinstance(items, list):
            continue
        for item in items:
            content = item.get("content") if isinstance(item, dict) else getattr(item, "content", None)
            if isinstance(content, str):
                add(attr, content)
            elif isinstance(content, list):
                for piece in content:
                    if isinstance(piece, dict):
                        add(attr, piece.get("text"))
                    else:
                        add(attr, getattr(piece, "text", None))
    return out


def extract_memory_blocks(req: Any) -> dict[str, Any]:
    """抽出这份请求里的记忆块。

    Returns:
        ``{"count": 块数, "blocks": [文本…], "sources": [命中的位置…], "total_chars": 总字符}``
    """
    blocks: list[str] = []
    sources: list[str] = []
    for source, text in texts_from_req(req):
        for pattern in MEMORY_BLOCK_PATTERNS:
            for match in pattern.finditer(text):
                body = str(match.group(1) or "").strip()
                if not body:
                    continue
                blocks.append(body[:MAX_BLOCK_CHARS])
                if source not in sources:
                    sources.append(source)
    return {
        "count": len(blocks),
        "blocks": blocks[:MAX_BLOCKS],
        "sources": sources,
        "total_chars": sum(len(block) for block in blocks),
    }
