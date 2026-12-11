"""给第三方插件 LivingMemory 打自愈补丁（幂等 + 备份 + 可回滚）。

两个补丁，各自独立开关：

1. ``relative-age``（配置项 ``mind.lm_patch_enabled``）
   在 ``core/utils/formatting.py`` 里给记忆时间补"距今多久"，避免把旧笔记当现状：

       2026-11-26 09:22（1 天前）

2. ``record-wake``（配置项 ``wake.record_to_livingmemory``）
   LivingMemory 默认把「框架唤醒事件」整体拒收（``is_synthetic_wakeup_event``），
   于是她主动触发的 job 一条都不进 ``conversations.db``。这个补丁做两件事：

   * ``core/astrbot_compat.py``：事件带 ``lm_record_wake`` extra 时不算"合成唤醒"，
     助手正文因此能正常入库（记忆反思钩子不再跳过）；
   * ``core/managers/conversation_manager.py``：这类事件的 **user 侧文本一律不写**，
     只记她说的正文，不把唤醒提示词当成人话记进去。

升级安全性
----------
两个补丁都在第三方插件加载时自愈重打；写入失败只报警不动文件，
备份留在本插件自己的 plugin_data 下（``lm_patch_backups/``），可 ``--revert`` 回滚。
"""

from __future__ import annotations

import contextlib
import time
from pathlib import Path

PLUGIN_DIR = "astrbot_plugin_livingmemory"

# ---------------------------------------------------------------------------
# 补丁 1：记忆时间补"距今多久"
# ---------------------------------------------------------------------------

MARKER_AGE = "# [pmind-patch:relative-age]"

AGE_FILE = Path("core") / "utils" / "formatting.py"

AGE_OLD = '''            time_str = ""
            if timestamp:
                try:
                    dt = datetime.fromtimestamp(validate_timestamp(timestamp))
                    time_str = dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass
'''

AGE_NEW = '''            time_str = ""
            if timestamp:
                try:
                    dt = datetime.fromtimestamp(validate_timestamp(timestamp))
                    time_str = dt.strftime("%Y-%m-%d %H:%M")
                    # [pmind-patch:relative-age] 补"距今多久"，避免把旧笔记当现状
                    try:
                        delta = datetime.now() - dt
                        seconds = delta.total_seconds()
                        if seconds >= 86400:
                            time_str += f"（{int(seconds // 86400)} 天前）"
                        elif seconds >= 3600:
                            time_str += f"（{int(seconds // 3600)} 小时前）"
                        else:
                            time_str += "（不到 1 小时前）"
                    except Exception:
                        pass
                except Exception:
                    pass
'''

# ---------------------------------------------------------------------------
# 补丁 2：主动唤醒允许入库（只记助手正文）
# ---------------------------------------------------------------------------

MARKER_RECORD = "# [pmind-patch:record-wake]"
MARKER_RECORD_USER = "# [pmind-patch:record-wake-user]"

COMPAT_FILE = Path("core") / "astrbot_compat.py"

COMPAT_OLD = '''def is_synthetic_wakeup_event(event: Any) -> bool:
    """Return True for framework-synthesized wakeup/cron events, not user turns."""
    platform = ('''

COMPAT_NEW = '''def wake_record_requested(event: Any) -> bool:
    """# [pmind-patch:record-wake] 主动心智的唤醒是否要求写入会话库（只记助手正文）。"""
    _get_extra = getattr(event, "get_extra", None)
    if not callable(_get_extra):
        return False
    try:
        return bool(_get_extra("lm_record_wake"))
    except Exception:
        return False


def is_synthetic_wakeup_event(event: Any) -> bool:
    """Return True for framework-synthesized wakeup/cron events, not user turns."""
    # [pmind-patch:record-wake] 被主动心智打了标记的唤醒不算"合成事件"，允许入库
    if wake_record_requested(event):
        return False
    platform = ('''

CONV_FILE = Path("core") / "managers" / "conversation_manager.py"

CONV_OLD = '''        if is_synthetic_wakeup_event(event):
            logger.debug(
                f"[add_message_from_event] 跳过合成唤醒事件消息: "'''

CONV_NEW = '''        # [pmind-patch:record-wake-user] 主动唤醒只记她的正文：用户侧（唤醒提示词）一律不写
        if role == "user":
            try:
                from ..astrbot_compat import wake_record_requested

                _wake_marked = wake_record_requested(event)
            except Exception:
                _wake_marked = False
            if _wake_marked:
                logger.debug(
                    f"[add_message_from_event] 跳过主动唤醒的用户侧文本: "
                    f"session={session_id}"
                )
                return None

        if is_synthetic_wakeup_event(event):
            logger.debug(
                f"[add_message_from_event] 跳过合成唤醒事件消息: "'''

PATCHES: dict[str, list[dict]] = {
    "relative-age": [
        {"path": AGE_FILE, "marker": MARKER_AGE, "old": AGE_OLD, "new": AGE_NEW},
    ],
    "record-wake": [
        {"path": COMPAT_FILE, "marker": MARKER_RECORD, "old": COMPAT_OLD, "new": COMPAT_NEW},
        {"path": CONV_FILE, "marker": MARKER_RECORD_USER, "old": CONV_OLD, "new": CONV_NEW},
    ],
}


def _data_root() -> Path:
    """插件自己的数据目录（备份只写这里，不污染第三方插件目录）。"""
    with contextlib.suppress(Exception):
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return (
            Path(get_astrbot_plugin_data_path())
            / "astrbot_plugin_proactive_mind"
            / "lm_patch_backups"
        )
    return Path("data") / "plugin_data" / "astrbot_plugin_proactive_mind" / "lm_patch_backups"


def backup_dir() -> Path:
    target = _data_root()
    target.mkdir(parents=True, exist_ok=True)
    return target


def apply_patch(path: Path, marker: str, old: str, new: str) -> dict:
    if not path.is_file():
        return {"ok": False, "changed": False, "reason": f"找不到文件：{path}"}
    text = path.read_text(encoding="utf-8")
    if marker in text:
        return {"ok": True, "changed": False, "reason": "already patched", "path": str(path)}
    if old not in text:
        return {
            "ok": False,
            "changed": False,
            "reason": "找不到目标片段（插件版本变了）",
            "path": str(path),
        }
    backup = backup_dir() / f"{path.name}.bak-pmind-{time.strftime('%Y%m%d%H%M%S')}"
    backup.write_text(text, encoding="utf-8")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return {
        "ok": True,
        "changed": True,
        "reason": "patched",
        "path": str(path),
        "backup": str(backup),
    }


def apply_named(plugins_root: Path, name: str) -> list[dict]:
    edits = PATCHES.get(name) or []
    base = Path(plugins_root) / PLUGIN_DIR
    return [apply_patch(base / edit["path"], edit["marker"], edit["old"], edit["new"]) for edit in edits]


def ensure_patched(plugins_root: Path, names: list[str] | tuple[str, ...] | None = None) -> dict:
    """按需打补丁；``names`` 省略时打全部。返回逐条结果。"""
    wanted = list(names) if names is not None else list(PATCHES.keys())
    results: dict[str, list[dict]] = {}
    for name in wanted:
        if name not in PATCHES:
            results[name] = [{"ok": False, "changed": False, "reason": f"未知补丁：{name}"}]
            continue
        results[name] = apply_named(plugins_root, name)
    changed = [r for items in results.values() for r in items if r.get("changed")]
    failed = [r for items in results.values() for r in items if not r.get("ok")]
    return {
        "ok": not failed,
        "changed": bool(changed),
        "results": results,
        "changed_paths": [r.get("path") for r in changed],
        "failed": failed,
    }


def revert(plugins_root: Path, names: list[str] | tuple[str, ...] | None = None) -> dict:
    """按备份回滚（只回滚能匹配到的最近一份备份）。"""
    wanted = list(names) if names is not None else list(PATCHES.keys())
    base = Path(plugins_root) / PLUGIN_DIR
    restored: list[str] = []
    missing: list[str] = []
    for name in wanted:
        for edit in PATCHES.get(name) or []:
            path = base / edit["path"]
            backups = sorted(backup_dir().glob(path.name + ".bak-pmind-*"), reverse=True)
            if not backups:
                missing.append(str(path))
                continue
            path.write_text(backups[0].read_text(encoding="utf-8"), encoding="utf-8")
            restored.append(str(path))
    return {"ok": bool(restored), "restored": restored, "missing": missing}


if __name__ == "__main__":  # python lm_patch.py <plugins_root> [--name record-wake] [--revert]
    import sys

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        root = Path(args[0])
    else:
        root = None
        with contextlib.suppress(Exception):
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_path

            root = Path(get_astrbot_plugin_path())
        if root is None:
            root = Path("data") / "plugins"

    names = None
    for arg in sys.argv[1:]:
        if arg.startswith("--name="):
            names = [arg.split("=", 1)[1]]
    print(revert(root, names) if "--revert" in sys.argv else ensure_patched(root, names))
