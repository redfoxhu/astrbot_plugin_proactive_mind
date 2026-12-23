"""插件自定义页面的 Web API（v2：三类作业）。

返回体统一为 ``{"status": "ok", "data": ...}`` / ``{"status": "error", "message": ...}``。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import difflib
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import think_store
from .flow_sync import message_text, rebuild_history
from . import flow as flow_mod
from . import jobs as jobs_mod
from . import hobby_inbox as inbox_mod
from . import links
from . import llm, timeutil, toolbox
from .settings import DEFAULT_SD_TOOL_DESCRIPTION  # noqa: F401
from .settings import DEFAULTS

from astrbot.api import logger as _logger

PLUGIN_NAME_FALLBACK = "astrbot_plugin_proactive_mind"

CONFIG_PATCH_WHITELIST = {
    "basic.enabled",
    "basic.trigger_on_user_message",
    "basic.user_message_mode",
    "outbound.segment_enabled",
    "outbound.segment_pattern",
    "outbound.segment_max",
    "outbound.segment_interval",
    "outbound.cleanup_enabled",
    "outbound.cleanup_pattern",
    "outbound.replace_enabled",
    "outbound.replace_rules",
    "flow.flow_source",
    "flow.flow_message_count",
    "flow.follow_livingmemory_window",
    "flow.flow_max_age_hours",
    "wake.wake_delay_minutes",
    "wake.min_interval_minutes",
    "wake.max_interval_minutes",
    "hobby.memory_count",
    "hobby.flow_count",
    "hobby.min_interval_minutes",
    "hobby.max_interval_minutes",
    "temp.max_jobs",
    "limit.max_consecutive_wakes",
    "limit.count_only_when_message_sent",
    "mind.dialogue_execute",
    "mind.temp_execute",
    "mind.hobby_execute",
    "mind.wake_prompt",
    "mind.sd_tool_description",
    "mind.topic_merge_similarity",
    "basic.marker_strip_stage",
    "mind.merge_hobby_topic_into_dialogue",
    "mind.merge_hobby_time_into_dialogue",
    "mind.empty_reply_rescue",
    "mind.empty_reply_rescue_attempts",
    "mind.reply_fallback_record",
    "mind.reply_fallback_delay_seconds",
    "mind.auto_strip_think",
    "hobby.inbox_enabled",
    "mind.sd_self_hint_enabled",
    "mind.sd_self_markers",
    "mind.sd_self_anchor_tags",
    "mind.sd_self_positive",
    "mind.sd_self_negative",
    "mind.sd_self_size",
    "mind.sd_self_steps",
    "mind.sd_self_cfg",
    "mind.output_hint",
    "mind.synthetic_admin",
    "mind.wake_hint",
    "mind.hobby_hint",
    "mind.single_request",
    "mind.max_tool_calls",
    "mind.catalog_max_entries",
    "mind.catalog_char_budget",
    "mind.tool_deny_pattern",
    "mind.tool_whitelist",
    "mind.tool_blacklist",
    "memory.mode",
    "memory.importance",
    "echo.persist_proactive_to_platform_history",
    "echo.persist_proactive_to_livingmemory",
    "echo.dedupe_echo_in_flow",
    "panel.stale_hours",
}


def ok(data: Any = None) -> dict[str, Any]:
    return {"status": "ok", "data": data if data is not None else {}}


def fail(message: str, code: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": "error", "message": message}
    if code:
        payload["code"] = code
    return payload


async def _read_payload() -> dict[str, Any]:
    payload: dict[str, Any] = {}
    try:
        from astrbot.api.web import request

        query = getattr(request, "query", None)
        if query is not None:
            try:
                payload.update({str(k): v for k, v in dict(query).items()})
            except Exception:
                pass
        if str(getattr(request, "method", "")).upper() in {"POST", "PUT", "PATCH"}:
            body = await request.json(default={})
            if isinstance(body, dict):
                payload.update(body)
    except Exception as exc:  # pragma: no cover
        _logger.debug(f"[proactive_mind] 读取请求体失败: {exc}")
    return payload


_BOILERPLATE_REASONS = (
    "记录模式",
    "主 Agent 到点发言后记账",
    "插件已关闭",
    "模型调用失败",
    "临时提醒",
    "她没说下次时间",
)




def _hobby_inbox_base() -> Path:
    from .sd_tools import plugin_data_dir

    return plugin_data_dir()


def _hobby_files() -> list[dict[str, Any]]:
    """爱好文件区列表（失败就返回空，别把面板整块搞挂）。"""
    try:
        return inbox_mod.list_files(_hobby_inbox_base())
    except Exception:  # pragma: no cover
        return []


def _sd_recent(limit: int = 3) -> list[dict[str, Any]]:
    """最近几次生图尝试（含失败），读插件数据目录里的 sd_history.json。"""
    try:
        from . import sd_tools

        return sd_tools.recent_attempts(limit)
    except Exception:
        return []

def _is_boilerplate_reason(reason: str) -> bool:
    """结构性套话（不含判断信息）不参与"复读"比对。"""
    text = reason.strip()
    return any(text.startswith(prefix) for prefix in _BOILERPLATE_REASONS)


class PageApi:
    """面板 API 实现。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    @property
    def log(self) -> Any:
        return getattr(self.plugin, "log", _logger)

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    async def get_state(self) -> dict[str, Any]:
        try:
            return ok(await self._build_payload())
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"[proactive_mind] 面板状态读取失败: {exc}", exc_info=True)
            return fail(f"读取状态失败: {exc}")

    async def get_traces(self) -> dict[str, Any]:
        try:
            params = await _read_payload()
            limit = params.get("limit")
            try:
                limit_int = int(limit) if limit else 20
            except (TypeError, ValueError):
                limit_int = 20
            store = getattr(self.plugin, "store", None)
            traces = store.traces(limit_int) if store is not None else []
            return ok({"traces": self._mark_duplicates(traces)})
        except Exception as exc:  # noqa: BLE001
            return fail(f"读取轨迹失败: {exc}")

    async def get_tools(self) -> dict[str, Any]:
        try:
            settings = self.plugin.settings
            catalog = toolbox.build_catalog(self.plugin.context, settings, self.log)
            hobby = toolbox.build_catalog(
                self.plugin.context, settings, self.log, allowed=settings.hobby_tool_whitelist
            )
            return ok(
                {
                    "tools": catalog,
                    "count": len(catalog),
                    "hobby_tools": [item["name"] for item in hobby],
                }
            )
        except Exception as exc:  # noqa: BLE001
            return fail(f"读取工具失败: {exc}")

    # ------------------------------------------------------------------
    # 决策轨迹视图偏好（排序 / 折叠状态，服务端保存，跨刷新/设备一致）
    # ------------------------------------------------------------------
    def _flow_ui_defaults(self) -> dict[str, Any]:
        return {
            "flowOrder": "asc",
            "collapsedUser": False,
            "collapsedAssistant": False,
            "collapsedTools": False,
        }

    async def get_flow_ui(self) -> dict[str, Any]:
        try:
            params = await _read_payload()
            umo = str(params.get("umo") or "").strip() or self._platform_default_umo()
            prefs = dict(self._flow_ui_defaults())
            if umo:
                session = self.plugin.store.session(umo)
                stored = session.get("flow_ui")
                if isinstance(stored, dict):
                    if stored.get("flowOrder") in ("asc", "desc"):
                        prefs["flowOrder"] = stored["flowOrder"]
                    for key in ("collapsedUser", "collapsedAssistant", "collapsedTools"):
                        prefs[key] = bool(stored.get(key, False))
            return ok({"umo": umo, "prefs": prefs})
        except Exception as exc:  # noqa: BLE001
            return fail(f"读取视图偏好失败: {exc}")

    async def post_flow_ui(self) -> dict[str, Any]:
        try:
            params = await _read_payload()
            umo = str(params.get("umo") or "").strip() or self._platform_default_umo()
            if not umo:
                return fail("没有可用会话")
            prefs = self._flow_ui_defaults()
            order = str(params.get("flowOrder") or "").strip()
            if order in ("asc", "desc"):
                prefs["flowOrder"] = order
            for key in ("collapsedUser", "collapsedAssistant", "collapsedTools"):
                if key in params:
                    value = params.get(key)
                    prefs[key] = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
            session = self.plugin.store.session(umo)
            session["flow_ui"] = prefs
            await self.plugin.store.save()
            return ok({"umo": umo, "prefs": prefs})
        except Exception as exc:  # noqa: BLE001
            return fail(f"保存视图偏好失败: {exc}")

    # ------------------------------------------------------------------
    # 平台流水（只读/可写）——面板「最近决策轨迹」用
    # ------------------------------------------------------------------
    def _platform_default_umo(self) -> str:
        store = getattr(self.plugin, "store", None)
        try:
            sessions = list((store.all_sessions() or {}).keys()) if store is not None else []
        except Exception:
            sessions = []
        if not sessions:
            return ""
        served = list(getattr(self.plugin.settings, "serve_sessions", []) or [])
        for umo in sessions:
            if umo in served:
                return umo
        return sessions[0]

    def _conv_manager(self):
        return getattr(getattr(self.plugin, "context", None), "conversation_manager", None)

    @staticmethod
    def _message_text(content: Any) -> str:
        return message_text(content)

    async def get_platform_flow(self) -> dict[str, Any]:
        """读当前会话的平台流水（AstrBot 当前对话的 OpenAI 格式消息）。"""
        try:
            params = await _read_payload()
            umo = str(params.get("umo") or "").strip() or self._platform_default_umo()
            if not umo:
                return fail("没有可用会话")
            mgr = self._conv_manager()
            if mgr is None:
                return fail("平台没有 conversation_manager")
            cid = await mgr.get_curr_conversation_id(umo)
            if not cid:
                return ok({"umo": umo, "cid": None, "title": None, "items": [], "count": 0})
            conv = await mgr.get_conversation(unified_msg_origin=umo, conversation_id=cid)
            if conv is None:
                return ok({"umo": umo, "cid": cid, "title": None, "items": [], "count": 0})
            history = conv.history
            if isinstance(history, str):
                try:
                    history = json.loads(history or "[]")
                except Exception as _exc:
                    self.log.warning(f"[proactive_mind] 平台流水 JSON 解析失败: {_exc}")
                    history = []
            items: list[dict[str, Any]] = []
            history_list = history or []
            store = think_store.load_store()
            think_info, store_changed = think_store.sync_history(store, cid, history_list)
            if store_changed:
                think_store.save_store(store)
            for idx, message in enumerate(history_list):
                if not isinstance(message, dict):
                    continue
                role = str(message.get("role") or "user")
                if role in ("system",):
                    continue
                info = think_info[idx] if idx < len(think_info) else {}
                parts = info.get("parts") or []
                items.append(
                    {
                        "hidx": idx,
                        "role": role,
                        "text": self._message_text(message.get("content")),
                        "think": think_store.think_text(parts) if parts else "",
                        "think_in_db": bool(info.get("in_db")),
                    }
                )
            return ok(
                {
                    "umo": umo,
                    "cid": cid,
                    "title": getattr(conv, "title", None),
                    "items": items,
                    "count": len(items),
                    "history_count": len(history_list),
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"[proactive_mind] 读取平台流水失败: {exc}", exc_info=True)
            return fail(f"读取平台流水失败: {exc}")

    async def post_platform_flow_save(self) -> dict[str, Any]:
        """保存面板对平台流水的修改：未改动的消息原样保留（含 think/工具），只改 text/role、删除或新增相应条目。"""
        try:
            params = await _read_payload()
            umo = str(params.get("umo") or "").strip() or self._platform_default_umo()
            if not umo:
                return fail("没有可用会话")
            raw_items = params.get("messages")
            if not isinstance(raw_items, list):
                return fail("messages 必须是数组")
            mgr = self._conv_manager()
            if mgr is None:
                return fail("平台没有 conversation_manager")
            cid = str(params.get("cid") or "").strip() or (await mgr.get_curr_conversation_id(umo))
            if not cid:
                return fail("当前会话没有对话 id")
            conv = await mgr.get_conversation(unified_msg_origin=umo, conversation_id=cid)
            if conv is None:
                return fail("对话不存在")
            original_history: list[Any] = []
            raw_history = conv.history
            if isinstance(raw_history, str):
                with contextlib.suppress(Exception):
                    original_history = json.loads(raw_history or "[]") or []
            elif isinstance(raw_history, list):
                original_history = raw_history
            base_count = params.get("base_count")
            if isinstance(base_count, bool) or not isinstance(base_count, int):
                base_count = None

            # think 存档：以 DB 为准同步（含当前已存的 think），按面板标记剥离/还原
            store = think_store.load_store()
            orig_info, _ = think_store.sync_history(store, cid, original_history)
            orig_parts = {
                idx: info["parts"]
                for idx, info in enumerate(orig_info)
                if info.get("parts")
            }
            think_plan: dict[int, bool] = {}
            for item in raw_items:
                if not isinstance(item, dict) or "strip_think" not in item:
                    continue
                raw_hidx = item.get("hidx")
                if isinstance(raw_hidx, bool) or raw_hidx is None:
                    continue
                try:
                    hidx = int(raw_hidx)
                except (TypeError, ValueError):
                    continue
                if not (0 <= hidx < len(original_history)):
                    continue
                value = item.get("strip_think")
                if isinstance(value, str):
                    value = value.strip().lower() in ("1", "true", "yes", "on")
                think_plan[hidx] = bool(value)

            out_sources: list[int | None] = []
            history = rebuild_history(
                original_history,
                raw_items,
                base_count,
                think_plan=think_plan,
                think_parts=orig_parts,
                out_sources=out_sources,
            )

            # 重建 think 存档：保留的消息继续可还原；改文本/改角色后迁到新键
            new_entries: dict[str, Any] = {}
            new_keys = think_store.history_keys(history)
            now_ts = time.time()
            for idx, message in enumerate(history):
                parts = think_store.think_parts(message)
                if not parts:
                    src_hidx = out_sources[idx] if idx < len(out_sources) else None
                    if src_hidx is not None:
                        parts = orig_parts.get(src_hidx) or []
                if parts:
                    new_entries[new_keys[idx]] = {"parts": parts, "at": now_ts}
            store.setdefault("conversations", {})[cid] = {"entries": new_entries}
            think_store.save_store(store)
            writer = await mgr.create_event_writer(
                unified_msg_origin=umo,
                conversation_id=cid,
                expected_revision=getattr(conv, "revision", None),
            )
            await writer.save_history(history, origin="user")
            cleared_traces = 0
            removed_traces = 0
            plugin_store = getattr(self.plugin, "store", None)
            if params.get("clear_traces"):
                if plugin_store is not None and hasattr(plugin_store, "clear_traces"):
                    cleared_traces = int(plugin_store.clear_traces() or 0)
                    with contextlib.suppress(Exception):
                        await plugin_store.save()
            drop_ids = params.get("drop_traces")
            if isinstance(drop_ids, list) and plugin_store is not None and hasattr(plugin_store, "remove_traces"):
                cleaned_ids = [str(x).strip() for x in drop_ids if str(x or "").strip()]
                if cleaned_ids:
                    removed_traces = int(plugin_store.remove_traces(cleaned_ids) or 0)
                    if removed_traces:
                        with contextlib.suppress(Exception):
                            await plugin_store.save()
            self.log.info(
                f"[proactive_mind] 面板已改写平台流水：{umo} / {cid}，{len(history)} 条"
                + (f"；清空决策轨迹 {cleared_traces} 条" if params.get("clear_traces") else "")
                + (f"；随删除消息清掉决策轨迹 {removed_traces} 条" if removed_traces else "")
            )
            return ok(
                {
                    "umo": umo,
                    "cid": cid,
                    "count": len(history),
                    "cleared_traces": cleared_traces,
                    "dropped_traces": removed_traces,
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"[proactive_mind] 保存平台流水失败: {exc}", exc_info=True)
            return fail(f"保存平台流水失败: {exc}")

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    async def post_dialogue_set(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        when = params.get("wake_at") or params.get("when")
        if not umo or not when:
            return fail("缺少 umo 或 wake_at")
        result = await self.plugin.set_job_time(umo, jobs_mod.KIND_DIALOGUE, str(when))
        return ok(result) if result.get("ok") else fail(str(result.get("error")))

    async def post_hobby_set(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        when = params.get("wake_at") or params.get("when")
        if not umo or not when:
            return fail("缺少 umo 或 wake_at")
        intent = params.get("intent")
        result = await self.plugin.set_job_time(
            umo, jobs_mod.KIND_HOBBY, str(when), intent=str(intent) if intent else None
        )
        return ok(result) if result.get("ok") else fail(str(result.get("error")))

    async def post_hobby_watch(self) -> dict[str, Any]:
        """面板设置爱好轮的目标视频：链接（可短链）+ 第几个P。"""
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        raw_url = str(params.get("url") or params.get("watch_url") or "").strip()
        part_raw = str(params.get("part") or "").strip()
        if not umo:
            return fail("缺少 umo")
        part = 0
        if part_raw:
            try:
                part = max(0, min(999, int(part_raw)))
            except ValueError:
                return fail("分P 要是数字")
        url, part_out, note = await self.plugin.prepare_watch_url(raw_url, part)
        session = self.plugin.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        jobs["hobby"]["watch_url"] = url or None
        jobs["hobby"]["watch_part"] = part_out or None
        jobs["hobby"]["watch_at"] = timeutil.now_iso() if url else None
        jobs["hobby"]["watch_from"] = "panel" if url else None
        await self.plugin.store.save()
        return ok({"umo": umo, "watch_url": url, "part": part_out, "note": note})

    async def post_hobby_upload(self) -> dict[str, Any]:
        """面板拖入文件：base64 JSON 上传，落进 hobby_inbox/。"""
        params = await _read_payload()
        result = inbox_mod.save_file(
            _hobby_inbox_base(),
            str(params.get("name") or ""),
            str(params.get("data") or ""),
        )
        if not result.get("ok"):
            return fail(str(result.get("error") or "上传失败"))
        return ok({"files": _hobby_files(), **result})

    async def post_hobby_file_delete(self) -> dict[str, Any]:
        params = await _read_payload()
        result = inbox_mod.delete_file(_hobby_inbox_base(), str(params.get("name") or ""))
        if not result.get("ok"):
            return fail(str(result.get("error") or "删除失败"))
        return ok({"files": _hobby_files(), **result})

    async def post_hobby_intent(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        intent = str(params.get("intent") or "").strip()
        if not umo:
            return fail("缺少 umo")
        session = self.plugin.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        jobs["hobby"]["intent"] = intent[:600] or None
        jobs["hobby"]["intent_at"] = timeutil.now_iso()
        jobs["hobby"]["intent_from"] = "panel" if intent else None
        if intent:
            bv = links.extract_bv(intent)
            part = links.extract_page_hint(intent)
            if bv:
                jobs["hobby"]["watch_url"] = links.compose(bv, part)
                jobs["hobby"]["watch_part"] = part or None
                jobs["hobby"]["watch_at"] = timeutil.now_iso()
                jobs["hobby"]["watch_from"] = "plan"
        await self.plugin.store.save()
        return ok({"umo": umo, "intent": jobs["hobby"]["intent"]})

    async def post_temp_add(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        when = params.get("wake_at") or params.get("when")
        note = str(params.get("note") or "临时提醒")
        if not umo or not when:
            return fail("缺少 umo 或 wake_at")
        tz = self.plugin.scheduler.tz
        parsed = timeutil.parse_wake_time(str(when), reference=timeutil.now(tz), tz=tz)
        if parsed is None:
            return fail(f"时间无法解析：{when}")
        item = await self.plugin.schedule_explicit(umo, parsed, note, created_by="panel")
        if not item:
            return fail("创建失败（可能已达临时作业上限）")
        await self.plugin.store.save()
        return ok(item)

    async def post_temp_set(self) -> dict[str, Any]:
        """改某一条临时提醒的时间。"""
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        temp_id = str(params.get("temp_id") or "").strip()
        when = params.get("wake_at") or params.get("when")
        if not umo or not temp_id or not when:
            return fail("缺少 umo / temp_id / wake_at")
        result = await self.plugin.set_temp_time(umo, temp_id, str(when))
        return ok(result) if result.get("ok") else fail(str(result.get("error")))

    async def post_temp_cancel(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        temp_id = str(params.get("temp_id") or "").strip() or None
        if not umo:
            return fail("缺少 umo")
        await self.plugin.cancel_job(umo, jobs_mod.KIND_TEMP, temp_id)
        return ok({"umo": umo, "cancelled": temp_id or "all"})

    async def post_cancel(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        kind = str(params.get("kind") or "all").strip().lower()
        once = bool(params.get("once"))
        if not umo:
            return fail("缺少 umo")
        target = None if kind in {"all", ""} else kind
        if target is not None and target not in jobs_mod.KINDS:
            return fail("kind 只能是 dialogue/hobby/temp/all")
        await self.plugin.cancel_job(umo, target, once=once)
        return ok({"umo": umo, "cancelled": kind or "all", "once": once})

    async def post_resume(self) -> dict[str, Any]:
        """重新启用被终止的作业。"""
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        kind = str(params.get("kind") or jobs_mod.KIND_DIALOGUE).strip().lower()
        if not umo:
            return fail("缺少 umo")
        if kind not in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY}:
            return fail("kind 只能是 dialogue/hobby")
        result = await self.plugin.resume_job(umo, kind)
        return ok(result) if result.get("ok") else fail(str(result.get("error")))

    async def post_dialogue_topic(self) -> dict[str, Any]:
        """面板直接改写对话的『下次话题』。

        默认来源记为 panel；也接受 ``from=marker|tool|hobby_marker``，
        用于修正历史条目的来源标注（例如把误标成爱好轮合并的改回标记）。
        """
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        topic = str(params.get("topic") or "").strip()
        source = str(params.get("from") or "panel").strip()
        if source not in {"panel", "marker", "tool", "hobby_marker"}:
            source = "panel"
        if not umo:
            return fail("缺少 umo")
        store = self.plugin.store
        session = store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        jobs["dialogue"]["topic"] = topic[:120] or None
        jobs["dialogue"]["topic_at"] = timeutil.now_iso() if topic else None
        jobs["dialogue"]["topic_from"] = source if topic else None
        await store.save()
        return ok({"umo": umo, "topic": jobs["dialogue"]["topic"], "from": jobs["dialogue"]["topic_from"]})

    async def post_bili_parse(self) -> dict[str, Any]:
        """干跑：只看粘贴内容能解析出哪些字段（不写配置、不联网）。"""
        from . import bili_auth

        params = await _read_payload()
        raw = str(params.get("cookie") or params.get("raw") or "")
        report = bili_auth.parse_report(raw)
        return ok(report)

    async def post_bili_cookies(self) -> dict[str, Any]:
        """面板保存 B 站 cookie：可整条粘贴，也可逐字段填。"""
        from . import bili_auth

        params = await _read_payload()
        pasted = str(params.get("cookie") or params.get("raw") or "").strip()
        values: dict[str, str] = {}
        if pasted:
            values.update(bili_auth.parse_cookie_string(pasted))
        for name in bili_auth.FIELDS:
            value = str(params.get(name) or "").strip()
            if value:
                values[name] = value
        if not values:
            return fail("没有可写入的字段（粘贴整条 Cookie 或逐项填写）")
        saved = bili_auth.write_fields(
            values, enabled=bool(getattr(self.plugin.settings, "bili_sync_video_plugin", False))
        )
        status = await self.plugin._bili_auth_tick()  # noqa: SLF001
        return ok(
            {
                "saved": saved,
                "written": {name: bili_auth.mask(val) for name, val in values.items()},
                "status": status,
            }
        )

    async def post_bili_check(self) -> dict[str, Any]:
        """手动触发一次 B 站登录检查/续期。"""
        if getattr(self.plugin, "engine", None) is None:
            return fail("插件尚未就绪", code="not_ready")
        status = await self.plugin._bili_auth_tick()  # noqa: SLF001
        return ok(status)

    async def post_run_now(self) -> dict[str, Any]:
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        kind = str(params.get("kind") or jobs_mod.KIND_DIALOGUE).strip().lower()
        if not umo:
            return fail("缺少 umo")
        if kind not in jobs_mod.KINDS:
            return fail("kind 只能是 dialogue/hobby/temp")
        if getattr(self.plugin, "engine", None) is None:
            return fail("插件尚未就绪", code="not_ready")
        # "提前触发"= 把下次时间改到现在，之后完全按到点流程走（不绕过去重/幂等闸门）
        if kind in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY}:
            result = await self.plugin.advance_job(umo, kind)
            if not result.get("ok"):
                return fail(str(result.get("error") or "提前触发失败"))
            return ok(result)
        asyncio.create_task(
            self.plugin._on_wake(umo, kind, None)  # noqa: SLF001 - 临时提醒仍然直接触发
        )
        return ok({"umo": umo, "kind": kind, "started": True})

    async def post_outbound_preview(self) -> dict[str, Any]:
        """预览出站三件套的效果（不改任何状态）。"""
        params = await _read_payload()
        text = str(params.get("text") or "").strip()
        if not text:
            return fail("缺少 text")
        from . import textfx

        segments = textfx.transform(text, self.plugin.settings, log=self.log)
        return ok({"input": text, "segments": segments, "count": len(segments)})

    async def post_count_reset(self) -> dict[str, Any]:
        """清零计数：默认清"连续触发次数"；``what=hobby_runs`` 清爱好轮数。"""
        params = await _read_payload()
        umo = str(params.get("umo") or "").strip()
        if not umo:
            return fail("缺少 umo")
        what = str(params.get("what") or "wake").strip().lower()
        store = self.plugin.store
        session = store.session(umo)
        if what in {"hobby_runs", "hobby", "runs"}:
            jobs = jobs_mod.ensure_jobs(session)
            jobs["hobby"]["runs"] = 0
            jobs["hobby"]["scheduled"] = 0
            await store.save()
            return ok({"umo": umo, "hobby_runs": 0, "scheduled": 0})
        if what == "all":
            jobs = jobs_mod.ensure_jobs(session)
            jobs["hobby"]["runs"] = 0
            jobs["hobby"]["scheduled"] = 0
            store.set(umo, silent_wake_count=0, last_error=None)
            await store.save()
            return ok({"umo": umo, "silent_wake_count": 0, "hobby_runs": 0})
        store.set(umo, silent_wake_count=0, last_error=None)
        await store.save()
        return ok({"umo": umo, "silent_wake_count": 0})

    async def post_config_patch(self) -> dict[str, Any]:
        params = await _read_payload()
        patch = params.get("patch")
        if not isinstance(patch, dict):
            patch = {
                key: value
                for key, value in params.items()
                if isinstance(key, str) and "." in key
            }
        filtered = {k: v for k, v in (patch or {}).items() if k in CONFIG_PATCH_WHITELIST}
        if not filtered:
            return fail("没有可修改的配置项")
        applied = self.plugin.settings.update(filtered)
        saved = await self.plugin.save_settings()
        return ok({"applied": applied, "saved": saved})

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _mark_duplicates(self, traces: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """给"疑似复读"打标（与相邻一条 reason 相似度 ≥ 阈值）。

        只比"有信息量"的理由：记录模式/主 Agent 记账这类结构性套话天然一字不差，
        拿来比对必然 100% 相似，标成复读纯属噪音，直接跳过。
        """
        threshold = float(self.plugin.settings.trace_similarity)
        result: list[dict[str, Any]] = []
        previous = ""
        for trace in traces:  # 新的在前
            reason = str(trace.get("reason") or "")
            item = dict(trace)
            if (
                previous
                and reason
                and not _is_boilerplate_reason(reason)
                and not _is_boilerplate_reason(previous)
            ):
                ratio = difflib.SequenceMatcher(None, previous, reason).ratio()
                item["reason_similarity"] = round(ratio, 3)
                item["looks_repeated"] = ratio >= threshold
            previous = reason or previous
            result.append(item)
        return result

    async def _last_conversation_line(self, umo: str) -> dict[str, Any] | None:
        """最近一条真实对话（不是插件自己的主动消息）。"""
        plugin = flow_mod.find_livingmemory(self.plugin.settings, self.log)
        manager = getattr(getattr(plugin, "initializer", None), "conversation_manager", None)
        getter = getattr(manager, "get_messages", None)
        if callable(getter):
            try:
                messages = await getter(umo, limit=1)
            except Exception:
                messages = []
            if messages:
                message = messages[-1]
                return {
                    "role": str(getattr(message, "role", "")),
                    "sender": getattr(message, "sender_name", None),
                    "text": flow_mod.content_to_text(getattr(message, "content", ""))[:160],
                    "at": timeutil.iso(
                        datetime.fromtimestamp(float(getattr(message, "timestamp", 0) or 0))
                    )
                    if getattr(message, "timestamp", None)
                    else None,
                }
        items, _source, _warn = await flow_mod.read_flow(
            self.plugin.context, self.plugin.settings, umo, self.log
        )
        if items:
            last = items[-1]
            return {"role": last.role, "sender": last.sender, "text": last.text[:160], "at": None}
        return None

    async def _build_payload(self) -> dict[str, Any]:
        plugin = self.plugin
        settings = plugin.settings
        store = plugin.store
        scheduler = plugin.scheduler
        settings_defaults = DEFAULTS
        tz = scheduler.tz
        now = timeutil.now(tz)

        livingmemory_plugin = flow_mod.find_livingmemory(settings, self.log)
        window, window_source = flow_mod.livingmemory_window(livingmemory_plugin, settings)
        catalog = toolbox.build_catalog(plugin.context, settings, self.log)
        provider_label = await self._provider_label()

        sessions: list[dict[str, Any]] = []
        for umo, session in (store.all_sessions() or {}).items():
            jobs = jobs_mod.ensure_jobs(session)
            dialogue = jobs.get("dialogue") or {}
            hobby = jobs.get("hobby") or {}
            temps = jobs_mod.sort_temp(jobs)

            def job_view(data: dict[str, Any], kind: str) -> dict[str, Any]:
                paused = data.get("paused") if isinstance(data.get("paused"), dict) else None
                if paused:
                    try:
                        remaining = max(0, int(paused.get("remaining_seconds") or 0))
                    except (TypeError, ValueError):
                        remaining = 0
                    return {
                        "next_at": None,
                        "human": "已暂停",
                        "countdown": remaining,
                        "cancelled": bool(data.get("cancelled")),
                        "paused": True,
                        "paused_by": str(paused.get("by") or ""),
                        "paused_remaining": remaining,
                        "paused_scheduled_at": paused.get("scheduled_at"),
                        "paused_at": paused.get("paused_at"),
                    }
                when = timeutil.from_iso(data.get("next_at")) if data.get("next_at") else None
                live = scheduler.next_run(umo, kind=kind)
                if live is not None:
                    when = live
                elif when is not None and when <= now:
                    # 已到点但没有存活作业（例如静默后按规则不重排）：按"未安排"显示，
                    # 避免面板一直停在"还有 0 秒"。
                    when = None
                return {
                    "next_at": timeutil.iso(when),
                    "human": timeutil.human(when),
                    "countdown": None if when is None else max(0, int((when - now).total_seconds())),
                    "cancelled": bool(data.get("cancelled")),
                    "paused": False,
                }

            last_sent_at = timeutil.from_iso(session.get("last_sent_at"))
            age_hours = (
                (now - last_sent_at).total_seconds() / 3600 if last_sent_at is not None else None
            )
            sessions.append(
                {
                    "umo": umo,
                    "platform": session.get("platform") or (umo.split(":", 1)[0] if ":" in umo else None),
                    "dialogue": {
                        **job_view(dialogue, jobs_mod.KIND_DIALOGUE),
                        "topic": dialogue.get("topic"),
                        "topic_at": dialogue.get("topic_at"),
                        "topic_from": dialogue.get("topic_from"),
                        "provisional": bool(dialogue.get("provisional")),
                        "last_spoke_at": dialogue.get("last_spoke_at"),
                    },
                    "hobby": {
                        **job_view(hobby, jobs_mod.KIND_HOBBY),
                        "intent": hobby.get("intent"),
                        "intent_at": hobby.get("intent_at"),
                        "intent_from": hobby.get("intent_from"),
                        "watch_url": hobby.get("watch_url"),
                        "watch_part": hobby.get("watch_part"),
                        "watch_from": hobby.get("watch_from"),
                        "runs": int(hobby.get("runs") or 0),
                        "scheduled": int(hobby.get("scheduled") or 0),
                    },
                    "temp": [
                        {
                            "id": item.get("id"),
                            "next_at": item.get("next_at"),
                            "human": timeutil.human(timeutil.from_iso(item.get("next_at"))),
                            "note": item.get("note"),
                            "created_by": item.get("created_by"),
                        }
                        for item in temps
                    ],
                    "silent_wake_count": int(session.get("silent_wake_count") or 0),
                    "last_user_message_at": session.get("last_user_message_at"),
                    "last_error": session.get("last_error"),
                    "last_sent": {
                        "message": session.get("last_sent_message"),
                        "at": session.get("last_sent_at"),
                        "human": timeutil.human(last_sent_at),
                        "age_hours": round(age_hours, 1) if age_hours is not None else None,
                        "stale": bool(age_hours is not None and age_hours >= settings.stale_hours),
                    },
                    "last_dialogue": await self._last_conversation_line(umo),
                    "last_memories": session.get("last_memories") or {},
                    "last_echo": session.get("last_echo") or {},
                    "hobby_last": self._hobby_last_view(store),
                    "hobby_memories": await self._hobby_memory_view(settings),
                    "workspace": self._workspace_view(umo),
                    "bili_auth": self.plugin.bili_status(),
                    "bili_cookies": self._bili_cookie_view(),
                }
            )

        return {
            "plugin": {
                "name": PLUGIN_NAME_FALLBACK,
                "version": getattr(plugin, "version", "0.5.0"),
                "enabled": settings.enabled,
                "ready": getattr(plugin, "engine", None) is not None,
                "server_time": timeutil.iso(now),
                "server_time_human": timeutil.human(now),
                "timezone": str(tz),
                "stale_hours": settings.stale_hours,
            },
            "runtime": {
                "provider": provider_label,
                "tool_count": len(catalog),
                "tools": [item["name"] for item in catalog],
                "livingmemory": livingmemory_plugin is not None,
                "window": window,
                "window_source": window_source,
                "flow_source": settings.flow_source,
                "scheduler_running": bool(getattr(scheduler, "started", False)),
            },
            "settings": {
                "wake_delay_minutes": settings.wake_delay_minutes,
                "default_interval_minutes": settings.default_interval_minutes,
                "min_interval_minutes": settings.min_interval_minutes,
                "max_interval_minutes": settings.max_interval_minutes,
                "hobby_default_interval_minutes": settings.hobby_default_interval_minutes,
                "hobby_min_interval_minutes": settings.hobby_min_interval_minutes,
                "hobby_max_interval_minutes": settings.hobby_max_interval_minutes,
                "hobby_memory_count": settings.hobby_memory_count,
                "hobby_flow_count": settings.hobby_flow_count,
                "max_consecutive_wakes": settings.max_consecutive_wakes,
                "single_request": settings.single_request,
                "memory_mode": settings.memory_mode,
                "stale_hours": settings.stale_hours,
                "flow_max_age_hours": settings.flow_max_age_hours,
                "user_message_mode": settings.user_message_mode,
                "next_time_marker": settings.next_time_marker,
                "marker_strip_stage": settings.marker_strip_stage,
                "catalog_max_entries": settings.catalog_max_entries,
                "catalog_char_budget": settings.catalog_char_budget,
                "temp_max_jobs": settings.temp_max_jobs,
                "user_message_mode_raw": settings.user_message_mode,
                "dialogue_execute": settings.dialogue_execute,
                "temp_execute": settings.temp_execute,
                "hobby_execute": settings.hobby_execute,
                "provisional_enabled": settings.provisional_enabled,
                "synthetic_admin": settings.synthetic_admin,
                "wake_prompt": settings.wake_prompt,
                "sd_tool_description": settings.sd_tool_description,
                "merge_hobby_topic_into_dialogue": settings.merge_hobby_topic_into_dialogue,
                "reply_fallback_record": settings.reply_fallback_record,
                "reply_fallback_delay_seconds": settings.reply_fallback_delay_seconds,
        "auto_strip_think": settings.auto_strip_think,
                "merge_hobby_time_into_dialogue": settings.merge_hobby_time_into_dialogue,
                "output_hint": settings.output_hint,
                "wake_hint": settings.wake_hint,
                "hobby_hint": settings.hobby_hint,
                "random_min_minutes": settings.min_interval_minutes,
                "random_max_minutes": settings.max_interval_minutes,
            },
            "outbound": {
                "replace_enabled": settings.outbound_replace_enabled,
                "replace_rules": settings.outbound_replace_rules,
                "segment_enabled": settings.outbound_segment_enabled,
                "segment_pattern": settings.outbound_segment_pattern,
                "segment_max": settings.outbound_segment_max,
                "segment_interval": settings.outbound_segment_interval,
                "cleanup_enabled": settings.outbound_cleanup_enabled,
                "cleanup_pattern": settings.outbound_cleanup_pattern,
            },
            "hobby_files": _hobby_files(),
            "hint_defaults": {
                "sd_tool_description": str(
                    (settings_defaults.get("mind") or {}).get("sd_tool_description", "")
                    or DEFAULT_SD_TOOL_DESCRIPTION
                ),
                "wake_prompt": str(
                    (settings_defaults.get("mind") or {}).get(
                        "wake_prompt", "[系统唤醒] 主动心智·{label}到点"
                    )
                ),
                "output_hint": str(
                    (settings_defaults.get("mind") or {}).get("output_hint", "")
                ),
                "wake_hint": str(
                    (settings_defaults.get("mind") or {}).get("wake_hint", "")
                ),
                "hobby_hint": str(
                    (settings_defaults.get("mind") or {}).get("hobby_hint", "")
                ),
            },
            "sd_recent": _sd_recent(3),
            "sessions": sessions,
            "traces": self._mark_duplicates(store.traces(20)),
        }

    def _bili_cookie_view(self) -> dict[str, Any]:
        """面板展示用：当前配置里的 B站 cookie（原样返回，仅面板可见）。"""
        from . import bili_auth

        config = bili_auth.read_config()
        view: dict[str, Any] = {"path": str(bili_auth.config_path()), "exists": bool(config)}
        for name in bili_auth.FIELDS:
            value = str(config.get(name) or "")
            view[name] = value
            view[name + "_len"] = len(value)
        return view

    def _workspace_view(self, umo: str, limit: int = 40) -> dict[str, Any]:
        """列出该会话工作区里她生成的文件（只读，供面板查看）。"""
        view: dict[str, Any] = {"path": None, "exists": False, "files": [], "total_mb": 0.0}
        root = None
        with contextlib.suppress(Exception):
            from astrbot.core.utils.astrbot_path import get_astrbot_workspaces_path
            from astrbot.core.workspace import normalize_umo_for_workspace

            root = Path(get_astrbot_workspaces_path()) / normalize_umo_for_workspace(umo)
        if root is None:
            return view
        view["path"] = str(root)
        if not root.is_dir():
            return view
        view["exists"] = True
        files: list[dict[str, Any]] = []
        total = 0
        with contextlib.suppress(Exception):
            for item in root.rglob("*"):
                if not item.is_file():
                    continue
                with contextlib.suppress(OSError):
                    size = item.stat().st_size
                    total += size
                    files.append(
                        {
                            "name": str(item.relative_to(root)).replace("\\", "/"),
                            "kb": round(size / 1024, 1),
                            "mtime": time.strftime(
                                "%m-%d %H:%M", time.localtime(item.stat().st_mtime)
                            ),
                        }
                    )
        files.sort(key=lambda f: f["mtime"], reverse=True)
        view["files"] = files[:limit]
        view["count"] = len(files)
        view["total_mb"] = round(total / 1024 / 1024, 1)
        return view

    def _hobby_last_view(self, store) -> dict[str, Any] | None:
        """最近一条爱好轨迹（供面板展示"上一轮爱好"）。"""
        for trace in store.traces(40):
            if str(trace.get("kind") or "") != jobs_mod.KIND_HOBBY:
                continue
            steps = []
            for step in (trace.get("steps") or [])[:6]:
                args = step.get("args") if isinstance(step.get("args"), dict) else {}
                steps.append(
                    {
                        "tool": step.get("tool"),
                        "ok": bool(step.get("ok")),
                        "error": step.get("error"),
                        "args": args,
                        "result": str(step.get("result_preview") or "")[:160],
                    }
                )
            memory = trace.get("memory")
            memory_text = ""
            if isinstance(memory, dict):
                memory_text = str(memory.get("result") or "")
            return {
                "at": trace.get("started_at"),
                "human": timeutil.human(timeutil.from_iso(trace.get("started_at"))),
                "trigger": trace.get("trigger"),
                "reason": str(trace.get("reason") or "")[:160],
                "message": str(trace.get("message") or "")[:300],
                "memory": memory_text[:1200],
                "steps": steps,
            }
        return None

    async def _hobby_memory_view(self, settings) -> list[dict[str, Any]]:
        """爱好记忆（最近 N 条），带 60 秒缓存，避免每次刷新都扫库。"""
        cache = getattr(self, "_hobby_mem_cache", None)
        now = time.time()
        if cache and now - cache[0] < 60:
            return cache[1]
        items: list[Any] = []
        with contextlib.suppress(Exception):
            from . import memorydb

            items, _stats = await memorydb.read_hobby_memories(
                settings, limit=settings.hobby_memory_count, log=self.log
            )
        view = [
            {
                "at": item.created_at,
                "text": item.text,
                "via": item.via,
                "topics": item.topics[:4],
            }
            for item in items
        ]
        self._hobby_mem_cache = (now, view)
        return view

    async def _provider_label(self) -> str:
        try:
            provider = await llm.resolve_provider(
                self.plugin.context, self.plugin.settings, "", self.log
            )
        except Exception:
            return "（未知）"
        if provider is None:
            return "（未配置）"
        provider_id = ""
        try:
            provider_id = str(getattr(provider.meta(), "id", "") or "")
        except Exception:
            provider_id = ""
        try:
            model = str(provider.get_model() or "")
        except Exception:
            model = ""
        parts = [part for part in (provider_id, model) if part]
        return " / ".join(parts) if parts else "（已连接）"



ROUTES: tuple[tuple[str, str, list[str], str], ...] = (
    ("state", "get_state", ["GET"], "proactive-mind state"),
    ("traces", "get_traces", ["GET"], "proactive-mind decision traces"),
    ("dialogue/history", "get_platform_flow", ["GET"], "proactive-mind platform conversation history"),
    ("dialogue/history/save", "post_platform_flow_save", ["POST"], "proactive-mind replace platform conversation history"),
    ("flow/ui", "get_flow_ui", ["GET"], "proactive-mind flow view ui prefs"),
    ("flow/ui/save", "post_flow_ui", ["POST"], "proactive-mind save flow view ui prefs"),
    ("tools", "get_tools", ["GET"], "proactive-mind available tools"),
    ("dialogue/set", "post_dialogue_set", ["POST"], "proactive-mind set dialogue time"),
    ("hobby/set", "post_hobby_set", ["POST"], "proactive-mind set hobby time"),
    ("hobby/intent", "post_hobby_intent", ["POST"], "proactive-mind set hobby intent"),
    ("hobby/watch", "post_hobby_watch", ["POST"], "proactive-mind set hobby watch url"),
    ("hobby/upload", "post_hobby_upload", ["POST"], "proactive-mind upload hobby inbox file"),
    ("hobby/file/delete", "post_hobby_file_delete", ["POST"], "proactive-mind delete hobby inbox file"),
    ("temp/add", "post_temp_add", ["POST"], "proactive-mind add temp job"),
    ("temp/set", "post_temp_set", ["POST"], "proactive-mind update temp job time"),
    ("temp/cancel", "post_temp_cancel", ["POST"], "proactive-mind cancel temp job"),
    ("cancel", "post_cancel", ["POST"], "proactive-mind cancel jobs"),
    ("resume", "post_resume", ["POST"], "proactive-mind resume cancelled job"),
    ("dialogue/topic", "post_dialogue_topic", ["POST"], "proactive-mind set dialogue topic"),
    ("bili/check", "post_bili_check", ["POST"], "proactive-mind bilibili login check"),
    ("bili/cookies", "post_bili_cookies", ["POST"], "proactive-mind save bilibili cookies"),
    ("bili/parse", "post_bili_parse", ["POST"], "proactive-mind parse bilibili cookie paste"),
    ("run-now", "post_run_now", ["POST"], "proactive-mind run a cycle now"),
    ("outbound/preview", "post_outbound_preview", ["POST"], "proactive-mind preview outbound regex"),
    ("count/reset", "post_count_reset", ["POST"], "proactive-mind reset counter"),
    ("config/patch", "post_config_patch", ["POST"], "proactive-mind patch config"),
)