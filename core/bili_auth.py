"""B 站登录态守护：检查 / 自动续期 cookie，并把结果写回 `video_storyboard` 的配置。

为什么要这个模块
----------------
``astrbot_plugin_video_storyboard`` 只读配置里的 ``sessdata``；一旦过期，B 站按游客
处理，最高只给 480p（哪怕设置里写的是 720p）。手动换 cookie 太麻烦，所以这里做：

* 每 N 小时检查一次登录态；
* 失效且有 ``ac_time_value``（refresh_token）时自动续期；
* 续期后把新的 5 个 cookie 字段写回那个插件的配置文件；
* 结果落盘成 status 文件，面板可看、也能在下一轮唤醒里提醒主人。

不改对方插件一行代码。
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any

CONFIG_NAME = "astrbot_plugin_video_storyboard_config.json"
FIELDS = ("sessdata", "bili_jct", "buvid3", "dedeuserid", "ac_time_value")


def config_path(override: str = "") -> Path:
    """定位 video_storyboard 的配置文件。

    依次尝试：设置里指定 → AstrBot 配置目录 → 从插件文件位置往上找 ``data/config``。
    （最后这条保证在任何工作目录下都能找对实例的数据目录。）
    """
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate
    with contextlib.suppress(Exception):
        from astrbot.core.utils.astrbot_path import get_astrbot_config_path

        candidate = Path(get_astrbot_config_path()) / CONFIG_NAME
        if candidate.is_file():
            return candidate
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "data" / "config" / CONFIG_NAME
        if candidate.is_file():
            return candidate
        candidate = parent / "config" / CONFIG_NAME
        if candidate.is_file():
            return candidate
    with contextlib.suppress(Exception):
        from astrbot.core.utils.astrbot_path import get_astrbot_config_path

        return Path(get_astrbot_config_path()) / CONFIG_NAME
    return Path("data") / "config" / CONFIG_NAME


def read_config(override: str = "") -> dict[str, Any]:
    path = config_path(override)
    if not path.is_file():
        return {}
    with contextlib.suppress(Exception):
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return {}


def _backup_dir() -> Path:
    """本插件的数据目录：跨插件写入前的备份只放这里。"""
    base = None
    with contextlib.suppress(Exception):
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        base = Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_proactive_mind" / "bili_backups"
    if base is None:
        base = Path("data") / "plugin_data" / "astrbot_plugin_proactive_mind" / "bili_backups"
    base.mkdir(parents=True, exist_ok=True)
    return base


def write_fields(
    values: dict[str, Any],
    override: str = "",
    *,
    enabled: bool = False,
) -> bool:
    """把 cookie 字段写回 video_storyboard 的配置文件。

    默认 **不写**（enabled=False）：写别人插件的配置属于跨插件副作用，
    必须由用户在配置里显式打开 ``bili_sync_video_plugin``。
    备份文件写进本插件自己的 plugin_data，不在第三方目录留痕。
    """
    if not enabled:
        return False
    path = config_path(override)
    if not path.is_file():
        return False
    data = read_config(override)
    if not data:
        return False
    changed = False
    for key, value in values.items():
        if value and data.get(key) != value:
            data[key] = value
            changed = True
    if not changed:
        return False
    with contextlib.suppress(Exception):
        target_dir = _backup_dir()
        backup = target_dir / f"{path.name}.bak-bili-{time.strftime('%Y%m%d%H%M%S')}"
        backup.write_text(path.read_text(encoding="utf-8-sig"), encoding="utf-8")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return True



def parse_cookie_string(raw: str) -> dict[str, str]:
    """解析用户粘贴的 Cookie，兼容多种复制格式：

    * `a=b; c=d`（浏览器 Cookie 头）
    * 多行、Tab 分隔（DevTools → Application → Cookies 表格整行复制）
    * `Cookie:` 前缀、全角分号、JSON
    * 「名字一行、值一行」的粘贴
    """
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").replace("；", ";").strip()
    if not text:
        return {}
    found: dict[str, str] = {}
    canonical = {name.lower(): name for name in FIELDS}
    if text.startswith("{"):
        with contextlib.suppress(Exception):
            data = json.loads(text)
            if isinstance(data, dict):
                lowered = {str(k).strip().lower(): v for k, v in data.items()}
                for name in FIELDS:
                    value = lowered.get(name.lower())
                    if value:
                        found[name] = str(value).strip().strip('"')
                return found
    text = re.sub(r"^\s*(?:cookie|set-cookie)\s*:\s*", "", text, flags=re.I)
    tokens = [tok.strip() for tok in re.split(r"[;\n\t]+", text) if tok.strip()]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if "=" in token:
            key, _, value = token.partition("=")
            name = canonical.get(key.strip().strip('"').lower())
            value = value.strip().strip('"')
            if name and value:
                found[name] = value
            index += 1
            continue
        name = canonical.get(token.strip().strip('"').lower())
        if name and index + 1 < len(tokens):
            nxt = tokens[index + 1].strip().strip('"')
            # DevTools 表格里紧跟的是值；若带 = 说明不是值，跳过
            if nxt and "=" not in nxt:
                found[name] = nxt
                index += 2
                continue
        index += 1
    return found


def parse_report(raw: str) -> dict[str, Any]:
    """给面板做“先看解析结果”的干跑：哪些认得、哪些没认出来。"""
    text = (raw or "").strip()
    parsed = parse_cookie_string(text)
    return {
        "raw_length": len(text),
        "fields": {name: mask(parsed.get(name, "")) for name in FIELDS},
        "recognized": [name for name in FIELDS if parsed.get(name)],
        "missing": [name for name in FIELDS if not parsed.get(name)],
        "has_cookie_prefix": bool(re.match(r"^\s*(?:cookie|set-cookie)\s*:", text, re.I)),
        "has_tabs": "\t" in text,
        "has_newlines": "\n" in text,
    }


def mask(value: str) -> str:
    """面板展示用：只留头尾几位。"""
    text = str(value or "")
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}…{text[-4:]}"


def missing_fields(config: dict[str, Any]) -> list[str]:
    return [name for name in FIELDS if not str(config.get(name) or "").strip()]


def _credential(config: dict[str, Any]):
    from bilibili_api import Credential

    return Credential(
        sessdata=str(config.get("sessdata") or "") or None,
        bili_jct=str(config.get("bili_jct") or "") or None,
        buvid3=str(config.get("buvid3") or "") or None,
        dedeuserid=str(config.get("dedeuserid") or "") or None,
        ac_time_value=str(config.get("ac_time_value") or "") or None,
    )


def _cookie_snapshot(config: dict[str, Any], cred) -> dict[str, str]:
    return {
        "sessdata": str(getattr(cred, "sessdata", "") or config.get("sessdata") or ""),
        "bili_jct": str(getattr(cred, "bili_jct", "") or config.get("bili_jct") or ""),
        "buvid3": str(getattr(cred, "buvid3", "") or config.get("buvid3") or ""),
        "dedeuserid": str(getattr(cred, "dedeuserid", "") or config.get("dedeuserid") or ""),
        "ac_time_value": str(
            getattr(cred, "ac_time_value", "") or config.get("ac_time_value") or ""
        ),
    }



async def _nav_probe(cred) -> dict[str, Any]:
    """直接问 nav 接口“这个 cookie 是谁”，用来区分“失效”和“贴错账号”。"""
    try:
        from bilibili_api.utils.network import HEADERS, get_client

        client = get_client()
        resp = await client.request(
            method="GET",
            url="https://api.bilibili.com/x/web-interface/nav",
            cookies=cred.get_cookies(),
            headers=HEADERS.copy(),
        )
        data = (resp.json() or {}).get("data") or {}
        return {
            "is_login": bool(data.get("isLogin")),
            "uname": str(data.get("uname") or ""),
            "mid": data.get("mid"),
            "code": (resp.json() or {}).get("code"),
        }
    except Exception as exc:  # pragma: no cover - 网络异常
        return {"is_login": False, "uname": "", "error": f"{type(exc).__name__}: {exc}"}


async def check_login(config: dict[str, Any]) -> dict[str, Any]:
    """只看登录态（不刷新）。"""
    result: dict[str, Any] = {"ok": False, "code": None, "uname": "", "error": ""}
    missing = missing_fields(config)
    result["missing"] = missing
    if not str(config.get("sessdata") or "").strip():
        result["error"] = "没有配置 sessdata"
        return result
    try:
        cred = _credential(config)
        result["ok"] = bool(await cred.check_valid())
        if not result["ok"]:
            result["code"] = -101
            nav = await _nav_probe(cred)
            result["nav"] = nav
            if nav.get("is_login"):
                result["error"] = f"cookie 可用但 check_valid 判否（账号 {nav.get('uname')}）"
            else:
                result["error"] = "账号未登录（cookie 失效）"
    except Exception as exc:  # pragma: no cover - 网络异常
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


async def refresh_login(config: dict[str, Any]) -> dict[str, Any]:
    """用 refresh_token 续期；成功则返回新的 cookie 字段。"""
    result: dict[str, Any] = {"ok": False, "cookies": {}, "error": ""}
    if not str(config.get("ac_time_value") or "").strip():
        result["error"] = "缺少 ac_time_value（refresh_token），无法自动续期"
        return result
    try:
        cred = _credential(config)
        try:
            need = await cred.check_refresh()
        except Exception:
            need = True
        if not need:
            result["ok"] = True
            result["cookies"] = _cookie_snapshot(config, cred)
            result["error"] = ""
            return result
        await cred.refresh()
        result["ok"] = True
        result["cookies"] = _cookie_snapshot(config, cred)
    except IndexError:
        # bilibili_api 用正则从 passport 页面抓 refresh_csrf，页面结构变了就会 IndexError
        result["error"] = "续期接口异常（bilibili_api 抓不到 refresh_csrf，上游页面结构变化），请重新贴一次 cookie"
    except Exception as exc:  # pragma: no cover - 网络/风控
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


async def run_once(
    *, auto_refresh: bool = True, override: str = "", sync_enabled: bool = False
) -> dict[str, Any]:
    """检查 → 必要时续期 → 写回配置，返回一份可展示的 status。"""
    config = read_config(override)
    status: dict[str, Any] = {
        "ok": False,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "config": str(config_path(override)),
        "config_exists": bool(config),
        "missing": missing_fields(config) if config else list(FIELDS),
        "refreshed": False,
        "error": "",
        "uname": "",
    }
    if not config:
        status["error"] = "找不到 video_storyboard 的配置文件"
        return status
    check = await check_login(config)
    status["ok"] = bool(check.get("ok"))
    status["error"] = str(check.get("error") or "")
    if status["ok"]:
        return status
    if not auto_refresh:
        return status
    refreshed = await refresh_login(config)
    if refreshed.get("ok") and refreshed.get("cookies") and write_fields(
            refreshed["cookies"], override, enabled=sync_enabled
        ):
        status["refreshed"] = True
        status["ok"] = True
        status["error"] = ""
        status["refreshed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        return status
    status["check_failed"] = True
    status["refresh_attempted"] = True
    if refreshed.get("ok") and refreshed.get("cookies"):
        status["error"] = "续期成功但写回配置失败（文件不可写？）"
    elif refreshed.get("error"):
        status["refresh_error"] = refreshed["error"]
        status["error"] = f"账号未登录（cookie 失效）；自动续期也没成功：{refreshed['error']}"
    else:
        status["error"] = "账号未登录（cookie 失效），且没有可用的 refresh_token"
    return status
