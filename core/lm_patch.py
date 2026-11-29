"""给 LivingMemory 的记忆注入加"距今多久"（幂等 + 备份 + 自愈）。

问题
----
LivingMemory 默认只在每条记忆头上写绝对时间（``2026-11-26 09:22``），
模型经常懒得做减法，于是把"昨天看的第五集"当成"现在正在看"。

做法
----
在 ``core/utils/formatting.py`` 里，把时间字符串后面补一段相对时间：

    2026-11-26 09:22（1 天前）
    2026-11-27 10:07（不到 1 小时前）

配合自定义的 ``memory_injection_header.txt``（已写入 plugin_data 的 prompts/），
模型就能明确区分"笔记里的过去"和"这一轮的材料"。

升级安全性
----------
``formatting.py`` 属于第三方插件，升级会覆盖 → 本模块在插件加载时自愈重打补丁，
写入失败只报警不动文件，并留 ``formatting.py.bak-pmind-<ts>`` 可回滚。
"""

from __future__ import annotations

import contextlib
import time
from pathlib import Path

MARKER = "# [pmind-patch:relative-age]"
PLUGIN_DIR = "astrbot_plugin_livingmemory"
TARGET = Path("core") / "utils" / "formatting.py"

OLD = '''            time_str = ""
            if timestamp:
                try:
                    dt = datetime.fromtimestamp(validate_timestamp(timestamp))
                    time_str = dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass
'''

NEW = '''            time_str = ""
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


def _data_root() -> Path:
    """插件自己的数据目录（备份只写这里，不污染第三方插件目录）。"""
    with contextlib.suppress(Exception):
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_proactive_mind" / "lm_patch_backups"
    return Path("data") / "plugin_data" / "astrbot_plugin_proactive_mind" / "lm_patch_backups"


def backup_dir() -> Path:
    target = _data_root()
    target.mkdir(parents=True, exist_ok=True)
    return target


def apply_patch(path: Path) -> dict:
    if not path.is_file():
        return {"ok": False, "changed": False, "reason": f"找不到文件：{path}"}
    text = path.read_text(encoding="utf-8")
    if MARKER in text:
        return {"ok": True, "changed": False, "reason": "already patched"}
    if OLD not in text:
        return {"ok": False, "changed": False, "reason": "找不到目标片段（插件版本变了）"}
    backup = backup_dir() / f"{path.name}.bak-pmind-{time.strftime('%Y%m%d%H%M%S')}"
    backup.write_text(text, encoding="utf-8")
    path.write_text(text.replace(OLD, NEW, 1), encoding="utf-8")
    return {"ok": True, "changed": True, "reason": "patched", "backup": str(backup)}


def ensure_patched(plugins_root: Path) -> dict:
    path = Path(plugins_root) / PLUGIN_DIR / TARGET
    result = apply_patch(path)
    result["path"] = str(path)
    return result


def revert(plugins_root: Path) -> dict:
    path = Path(plugins_root) / PLUGIN_DIR / TARGET
    backups = sorted(backup_dir().glob(path.name + ".bak-pmind-*"), reverse=True)
    if not backups:
        return {"ok": False, "reason": "没有备份"}
    path.write_text(backups[0].read_text(encoding="utf-8"), encoding="utf-8")
    return {"ok": True, "restored_from": str(backups[0])}


if __name__ == "__main__":  # python lm_patch.py <plugins_root>
    import sys

    if len(sys.argv) > 1:
        root = Path(sys.argv[1])
    else:
        root = None
        with contextlib.suppress(Exception):
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_path

            root = Path(get_astrbot_plugin_path())
        if root is None:
            root = Path("data") / "plugins"
    print(revert(root) if "--revert" in sys.argv else ensure_patched(root))
