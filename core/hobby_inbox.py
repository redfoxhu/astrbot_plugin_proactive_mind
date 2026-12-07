"""爱好轮「投喂文件」区：面板拖进来的文件先落盘，每轮爱好开始前再读。

目录：plugin_data/astrbot_plugin_proactive_mind/hobby_inbox/
    ├─ 追番计划.md
    ├─ polish.py
    └─ …

约定：
* 只接受白名单后缀（文本/脚本/数据），二进制一律拒；
* 单文件上限 2 MB（走面板 base64 传输，别塞大文件）；
* 文件名去掉路径分隔符，禁止 .. 越界。
"""

from __future__ import annotations

import base64
import binascii
import time
from pathlib import Path
from typing import Any

ALLOWED_SUFFIXES = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".csv", ".log",
    ".py", ".ps1", ".sh", ".bat", ".cmd", ".js", ".ts", ".lua", ".sql",
    ".html", ".htm", ".css", ".ini", ".toml", ".cfg", ".xml",
}
MAX_BYTES = 2 * 1024 * 1024  # 2 MB


def inbox_dir(base: Path) -> Path:
    """爱好文件区目录（不存在就建）。"""
    target = Path(base) / "hobby_inbox"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _safe_name(name: str) -> str:
    """去掉路径成分与危险字符，只留文件名。"""
    text = str(name or "").strip().replace("\\", "/").split("/")[-1]
    text = text.replace("\x00", "").strip().lstrip(".")
    return text[:120]


def list_files(base: Path) -> list[dict[str, Any]]:
    """列出文件区内容（按修改时间倒序）。"""
    root = inbox_dir(base)
    rows: list[dict[str, Any]] = []
    for path in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not path.is_file():
            continue
        stat = path.stat()
        rows.append(
            {
                "name": path.name,
                "size": int(stat.st_size),
                "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
                "path": str(path),
            }
        )
    return rows


def save_file(base: Path, name: str, data: str) -> dict[str, Any]:
    """保存一个文件。

    Args:
        base: 插件数据目录。
        name: 原始文件名（会被清洗）。
        data: 文件内容，支持 ``data:...;base64,xxxx`` 形式或纯 base64。

    Returns:
        ``{"ok": bool, ...}``；失败时带 ``error``。
    """
    filename = _safe_name(name)
    if not filename:
        return {"ok": False, "error": "文件名为空"}
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        return {"ok": False, "error": f"不支持的文件类型：{suffix or '（无后缀）'}"}
    raw_text = str(data or "").strip()
    if not raw_text:
        return {"ok": False, "error": "文件内容为空"}
    if "," in raw_text and raw_text.lower().startswith("data:"):
        raw_text = raw_text.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw_text, validate=False)
    except (binascii.Error, ValueError):
        return {"ok": False, "error": "内容不是合法的 base64"}
    if not blob:
        return {"ok": False, "error": "文件内容为空"}
    if len(blob) > MAX_BYTES:
        return {"ok": False, "error": f"文件太大（>{MAX_BYTES // 1024 // 1024} MB）"}
    target = inbox_dir(base) / filename
    try:
        target.write_bytes(blob)
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}"}
    return {"ok": True, "name": filename, "size": len(blob), "path": str(target)}


def delete_file(base: Path, name: str) -> dict[str, Any]:
    """删除文件区里的一个文件。"""
    filename = _safe_name(name)
    if not filename:
        return {"ok": False, "error": "文件名为空"}
    target = inbox_dir(base) / filename
    if not target.is_file():
        return {"ok": False, "error": "文件不存在"}
    try:
        target.unlink()
    except OSError as exc:
        return {"ok": False, "error": f"删除失败：{exc}"}
    return {"ok": True, "name": filename}


def prompt_block(base: Path, *, limit: int = 12) -> str:
    """给爱好轮用的提示块：先读这些文件。

    没有文件时返回空串（不占提示词）。
    """
    rows = list_files(base)
    if not rows:
        return ""
    lines = ["■ 本轮第一步：先读主人放进来的文件（按顺序读完再动手）"]
    for index, row in enumerate(rows[:limit], 1):
        size_kb = max(1, round(row["size"] / 1024))
        lines.append(f"  {index}) {row['path']}（{size_kb} KB）")
    if len(rows) > limit:
        lines.append(f"  …另外还有 {len(rows) - limit} 个，用目录列表工具自己看")
    lines.append(
        "  读法：文本/md/json 直接用文件读取工具读全文；脚本（.py/.ps1/.sh 等）先读内容确认作用，"
        "需要执行再用 python/shell 工具跑，别跳过读就执行；读完这些文件再决定本轮做什么。"
    )
    return "\n".join(lines)
