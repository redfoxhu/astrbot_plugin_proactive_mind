"""平台消息 think 的插件侧存档 / 剥离 / 还原。

AstrBot 4.30.5 把模型返回的 reasoning_content 以 ``{"type": "think", ...}``
部件存在会话 history 里。本模块在插件数据目录维护一份独立存档，按
"去掉 think 后消息的指纹 + 同指纹出现序号" 建键，所以：

* 从 DB 剥掉 think 后，存档里的正文仍能在面板「最近决策轨迹」里折叠查看；
* 点「还原数据库」再保存，就能把原来的 think 部件（含签名等字段）原样放回去；
* 文本/角色改了以后，保存流程会把存档从旧键迁到新键。

平台流水本身不读这份存档；只有插件面板读。
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from pathlib import Path
from typing import Any

STORE_FILENAME = "think_store.json"


def store_path() -> Path:
    from . import sd_tools

    return Path(sd_tools.plugin_data_dir()) / STORE_FILENAME


def _empty_store() -> dict[str, Any]:
    return {"version": 1, "conversations": {}}


def load_store() -> dict[str, Any]:
    path = store_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("conversations"), dict):
            return {"version": 1, "conversations": raw["conversations"]}
    except Exception:
        pass
    return _empty_store()


def save_store(store: dict[str, Any]) -> None:
    path = store_path()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def think_parts(msg: Any) -> list[dict[str, Any]]:
    """取出一条消息里的 think 部件（深拷贝）。"""
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    return [
        copy.deepcopy(part)
        for part in content
        if isinstance(part, dict) and str(part.get("type") or "") == "think"
    ]


def think_text(parts: list[Any] | None) -> str:
    chunks: list[str] = []
    for part in parts or []:
        if isinstance(part, dict) and str(part.get("type") or "") == "think":
            text = str(part.get("think") or "").strip()
            if text:
                chunks.append(text)
        elif isinstance(part, str) and part.strip():
            chunks.append(part.strip())
    return "\n\n".join(chunks)


def message_fingerprint(msg: Any) -> str:
    """忽略 think 部件后的消息指纹（剥离/还原前后保持不变）。"""
    if not isinstance(msg, dict):
        return "invalid"
    content = msg.get("content")
    if isinstance(content, list):
        kept: Any = [
            part
            for part in content
            if not (isinstance(part, dict) and str(part.get("type") or "") == "think")
        ]
    else:
        kept = content
    if kept in (None, "", []):
        kept = []
    payload = {
        "role": msg.get("role"),
        "content": kept,
        "tool_calls": msg.get("tool_calls"),
        "tool_call_id": msg.get("tool_call_id"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def history_keys(history: list[Any] | None) -> list[str]:
    counts: dict[str, int] = {}
    keys: list[str] = []
    for msg in history or []:
        if not isinstance(msg, dict):
            keys.append("")
            continue
        fp = message_fingerprint(msg)
        occ = counts.get(fp, 0)
        counts[fp] = occ + 1
        keys.append(f"{fp}:{occ}")
    return keys


def _entries_for(store: dict[str, Any], cid: str) -> dict[str, Any]:
    convs = store.setdefault("conversations", {})
    conv = convs.get(cid)
    if not isinstance(conv, dict) or not isinstance(conv.get("entries"), dict):
        conv = {"entries": {}}
        convs[cid] = conv
    return conv["entries"]


def sync_history(
    store: dict[str, Any], cid: str, history: list[Any] | None
) -> tuple[list[dict[str, Any]], bool]:
    """按当前 history 同步存档，返回每条消息的 think 状态。

    返回列表与 history 一一对应：``{"key", "parts", "in_db"}``。
    DB 里有 think 时以 DB 为准并更新存档；DB 没有时回退存档里的旧 think。
    存档里已不在当前 history 的条目会被剪掉。
    """
    entries = _entries_for(store, cid)
    keys = history_keys(history or [])
    new_entries: dict[str, Any] = {}
    info: list[dict[str, Any]] = []
    changed = False
    now = time.time()
    for idx, msg in enumerate(history or []):
        key = keys[idx] if idx < len(keys) else ""
        db_parts = think_parts(msg) if isinstance(msg, dict) else []
        old = entries.get(key) if key else None
        old_parts = old.get("parts") if isinstance(old, dict) else None
        if db_parts:
            parts = db_parts
            if not old_parts or old_parts != parts:
                changed = True
            new_entries[key] = {"parts": parts, "at": now}
            info.append({"key": key, "parts": parts, "in_db": True})
        elif old_parts:
            parts = old_parts
            new_entries[key] = old
            info.append({"key": key, "parts": parts, "in_db": False})
        else:
            info.append({"key": key, "parts": [], "in_db": False})
    if set(entries.keys()) != set(new_entries.keys()):
        changed = True
    store.setdefault("conversations", {})[cid] = {"entries": new_entries}
    return info, changed


def strip_think_parts(msg: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """去掉消息中的 think 部件；返回（新消息，被去掉的部件）。"""
    out = copy.deepcopy(msg)
    content = out.get("content")
    if not isinstance(content, list):
        return out, []
    removed: list[dict[str, Any]] = []
    kept: list[Any] = []
    for part in content:
        if isinstance(part, dict) and str(part.get("type") or "") == "think":
            removed.append(copy.deepcopy(part))
        else:
            kept.append(part)
    if not removed:
        return out, []
    out["content"] = kept if kept else ""
    return out, removed


def restore_think_parts(msg: dict[str, Any], parts: list[Any] | None) -> dict[str, Any]:
    """把存档里的 think 部件放回消息（已有 think 时不重复插入）。"""
    out = copy.deepcopy(msg)
    if not parts:
        return out
    if think_parts(out):
        return out
    content = out.get("content")
    restored = [copy.deepcopy(p) for p in parts if isinstance(p, dict)]
    if isinstance(content, list):
        out["content"] = restored + content
    elif isinstance(content, str):
        out["content"] = restored + ([{"type": "text", "text": content}] if content else [])
    else:
        out["content"] = restored
    return out
