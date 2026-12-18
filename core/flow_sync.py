"""平台流水的局部同步。

面板的「最近决策轨迹」把每条消息压成纯文本（跳过 think、图片显示为 [图片]）。
保存时不能整份用纯文本覆盖，否则会丢掉 think / 图片 / tool_calls / tool_call_id。
这里按 ``hidx``（原 history 下标）把面板条目映射回原始消息：
- 没改的条目：原样保留（整个 dict 复制）；
- 只改了 role：只改 role，内容不动；
- 改了 text：用 diff 把新文本映射回原来的 text 部件，其余部件（think/图片/…）不动；
- 面板里没有的原条目：视为被删除（整条消息连同 think/tools 一起去掉）；
- 没有 hidx 的条目：新插入的消息，只带一个 text 部件；
- 另外保留面板看不见的系统消息，以及面板加载之后新追加的消息（base_count 之后）。
"""

from __future__ import annotations

import copy
import difflib
from typing import Any

_TEXT_KINDS = {"text", "input_text", "plain", "output_text"}
_IMAGE_KINDS = {"image", "image_url", "input_image"}

def message_text(content: Any) -> str:
    """把一条消息的 content 压成面板显示的纯文本（与原来的 _message_text 相同）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for piece in content:
            if isinstance(piece, str):
                parts.append(piece)
                continue
            if not isinstance(piece, dict):
                continue
            kind = str(piece.get("type") or "")
            if kind in _TEXT_KINDS:
                parts.append(str(piece.get("text") or ""))
            elif kind in _IMAGE_KINDS:
                parts.append("[图片]")
            elif kind == "think":
                continue
            else:
                text = piece.get("text")
                if text:
                    parts.append(str(text))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def _is_editable_part(part: Any) -> bool:
    if isinstance(part, str):
        return True
    if not isinstance(part, dict):
        return False
    kind = str(part.get("type") or "")
    if kind in _TEXT_KINDS:
        return True
    if kind == "think" or kind in _IMAGE_KINDS:
        return False
    return part.get("text") is not None


def _set_text(content: Any, new_text: str) -> Any:
    """只替换 text 部件，保留 think / 图片等其余部件。"""
    if isinstance(content, str):
        return new_text
    if content is None:
        return [{"type": "text", "text": new_text}] if new_text else None
    if not isinstance(content, list):
        return content

    editable: list[tuple[int, str]] = []
    old_chars: list[str] = []
    owners: list[int | None] = []

    def add_chunk(text: str, owner: int | None) -> None:
        for ch in text:
            old_chars.append(ch)
            owners.append(owner)

    for idx, part in enumerate(content):
        if isinstance(part, str):
            editable.append((idx, "str"))
            add_chunk(part, len(editable) - 1)
        elif isinstance(part, dict):
            kind = str(part.get("type") or "")
            if kind == "think":
                continue
            if kind in _IMAGE_KINDS:
                add_chunk("[图片]", None)
                continue
            if _is_editable_part(part):
                editable.append((idx, "dict"))
                add_chunk(str(part.get("text") or ""), len(editable) - 1)

    old_full = "".join(old_chars)
    if old_full == new_text:
        return content
    if not editable:
        if new_text:
            content.append({"type": "text", "text": new_text})
        return content

    bufs: list[list[str]] = [[] for _ in editable]

    def owner_at(pos: int) -> int | None:
        if 0 <= pos < len(owners):
            return owners[pos]
        return None

    sm = difflib.SequenceMatcher(None, old_full, new_text, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for off in range(i2 - i1):
                own = owners[i1 + off]
                if own is not None:
                    bufs[own].append(new_text[j1 + off])
        elif j2 > j1:
            own = owner_at(i1)
            if own is None:
                for k in range(i1, i2):
                    if owners[k] is not None:
                        own = owners[k]
                        break
            if own is None:
                for k in range(i1 - 1, -1, -1):
                    if owners[k] is not None:
                        own = owners[k]
                        break
            if own is None:
                own = 0
            bufs[own].append(new_text[j1:j2])

    remove: set[int] = set()
    for e_i, (part_idx, kind) in enumerate(editable):
        new_val = "".join(bufs[e_i])
        if kind == "str":
            content[part_idx] = new_val
        else:
            content[part_idx]["text"] = new_val
        if not new_val:
            remove.add(part_idx)
    if remove:
        content = [part for idx, part in enumerate(content) if idx not in remove]
    if not content:
        return ""
    return content


def _valid_hidx(item: dict[str, Any], n: int) -> int | None:
    raw = item.get("hidx")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and 0 <= raw < n:
        return raw
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        value = int(raw.strip())
        if 0 <= value < n:
            return value
    return None


def rebuild_history(
    original: list[Any] | None,
    items: list[Any] | None,
    base_count: int | None = None,
) -> list[dict[str, Any]]:
    """根据面板发来的条目重建 history，只改动面板里实际改过的部分。"""
    original = list(original or [])
    n = len(original)

    parsed: list[tuple[int | None, str, str]] = []
    sent_ids: set[int] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip() or "user"
        if role not in ("user", "assistant", "tool"):
            continue
        raw_text = item.get("text") if item.get("text") is not None else item.get("content")
        text = "" if raw_text is None else str(raw_text)
        hidx = _valid_hidx(item, n)
        if hidx is not None and isinstance(original[hidx], dict):
            sent_ids.add(hidx)
            parsed.append((hidx, role, text))
        elif text.strip():
            parsed.append((None, role, text))

    # 面板看不到的原消息要保留：系统消息、非 dict、以及加载之后新追加的（index >= base_count）
    hidden: list[int] = []
    for idx, msg in enumerate(original):
        if idx in sent_ids:
            continue
        role = str(msg.get("role")) if isinstance(msg, dict) else ""
        if not isinstance(msg, dict) or role == "system":
            hidden.append(idx)
        elif isinstance(base_count, int) and not isinstance(base_count, bool) and base_count >= 0 and idx >= base_count:
            hidden.append(idx)

    out: list[dict[str, Any]] = []
    di = 0

    def flush_before(anchor: int) -> None:
        nonlocal di
        while di < len(hidden) and hidden[di] < anchor:
            out.append(copy.deepcopy(original[hidden[di]]))
            di += 1

    for hidx, role, text in parsed:
        if hidx is not None:
            flush_before(hidx)
            src = copy.deepcopy(original[hidx])
            if role != str(src.get("role") or "user"):
                src["role"] = role
            old_text = message_text(src.get("content"))
            if text != old_text:
                src["content"] = _set_text(src.get("content"), text)
            out.append(src)
        else:
            out.append({"role": role, "content": [{"type": "text", "text": text}]})

    while di < len(hidden):
        out.append(copy.deepcopy(original[hidden[di]]))
        di += 1
    return out
