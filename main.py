"""主动心智 Proactive Mind —— 插件入口。

三类唤醒作业（对话 / 爱好 / 临时）的统一装配：
* 状态与作业：`core/state.py`（v2，含 jobs）+ `core/jobs.py`
* 调度：`core/scheduler.py`（每类一个作业 id）
* 决策：`core/decide.py`（单上下文流水线）
* 面板 API：`core/webapi.py`

本文件只做接线：事件钩子、初始化/恢复、命令、工具注册、收尾。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import urllib.request
from collections.abc import AsyncGenerator
from datetime import timedelta
from pathlib import Path
from typing import Any

import astrbot.api.star as star
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.event.filter import PermissionType, permission_type
from astrbot.core.config.astrbot_config import AstrBotConfig

from .core import flow as flow_mod
from .core import jobs as jobs_mod
from .core import injected_memory
from .core import links
from .core import think_store
from .core.rhythm_pause import pause_remaining_seconds
from .core import timeutil, webapi
from .core import toolbox
from .core.decide import DecisionEngine
from .core.scheduler import WakeScheduler
from .core.aggregate import AggregateMixin
from .core.settings import Settings
from .core.state import StateStore
from .core.memory import write_memory
from .core.tools import (
    ProactiveRunNowTool,
    ProactiveScheduleTool,
    ProactiveStatusTool,
    ProactiveWakeTool,
)

PLUGIN_NAME = "astrbot_plugin_proactive_mind"
PLUGIN_VERSION = "0.17.0"

_BV_RE = links.BV_RE


def _extract_page_hint(text: str) -> int:
    return links.extract_page_hint(text)


def _extract_video_link(text: str) -> str:
    return links.extract_video_link(text)


def _aligned_hobby_watch(jobs: dict[str, Any]) -> str:
    """投递前把三处对齐：intent 的 BV+P、watch_url、消息里的链接必须是同一个。

    以她最新的 intent 为准（intent 里没有视频信息时才用 watch_url），
    这样"注入的材料"和"她计划要跑的那一段"不会脱钩。
    """
    hobby = jobs.get("hobby") or {}
    intent = str(hobby.get("intent") or "")
    from_intent = _extract_video_link(intent)
    watch = str(hobby.get("watch_url") or "").strip()
    if not from_intent:
        return watch
    part = _extract_page_hint(intent)
    if watch != from_intent:
        hobby["watch_url"] = from_intent
        hobby["watch_part"] = part or None
        hobby["watch_from"] = "intent"
    return from_intent


def _sync_watch_from_plan(jobs: dict[str, Any], intent: str) -> bool:
    """计划文本里写了 BV/分P 时，把目标视频同步过去（计划优先于旧设置）。"""
    hobby = jobs.get("hobby") or {}
    bv = links.extract_bv(intent or "")
    part = links.extract_page_hint(intent or "")
    if not bv and not part:
        return False
    if not bv:
        bv = links.extract_bv(str(hobby.get("watch_url") or ""))
    if not bv:
        return False
    hobby["watch_url"] = links.compose(bv, part)
    hobby["watch_part"] = part or None
    hobby["watch_from"] = "plan"
    return True


_RESCUE_FLAG = "_pmind_rescued_empty_reply"


def _message_chain(text: str) -> Any:
    """把纯文本包成 MessageChain（空回复兜底用）。"""
    from astrbot.api.message_components import Plain
    from astrbot.core.message.message_event_result import MessageChain

    return MessageChain([Plain(text)])


def _is_wakeup_event(event: Any) -> bool:
    """事件是不是 AstrBot 的唤醒事件（我们自己的唤醒都走这个类）。"""
    return type(event).__name__ == "AgentWakeupEvent"


class ProactiveMindPlugin(AggregateMixin, star.Star):
    """主动心智插件主类。"""

    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.context = context
        self.config: AstrBotConfig = config
        self.settings = Settings(config)
        self.log = logger
        self.name = PLUGIN_NAME
        self.version = PLUGIN_VERSION

        self.data_dir = Path(str(star.StarTools.get_data_dir(PLUGIN_NAME)))
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.store = StateStore(self.data_dir / "state.json", self.settings.trace_keep)
        self.scheduler = WakeScheduler(
            on_fire=self._on_wake,
            timezone_name=self.settings.timezone_name,
            logger=self.log,
        )
        self.engine: DecisionEngine | None = None
        self.page_api = webapi.PageApi(self)

        self._tasks: set[asyncio.Task] = set()
        self._debounce: dict[str, asyncio.Task] = {}
        self._auto_strip_tasks: dict[str, asyncio.Task] = {}
        self._agg_init()
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._last_state_save = 0.0
        self._last_request: dict[str, Any] = {}
        self._wake_tool_registered = False

        self._register_page_routes()
        self._ensure_third_party_patches()
        self._create_task(self._bootstrap())

    # ------------------------------------------------------------------
    # 装配
    # ------------------------------------------------------------------
    def _ensure_third_party_patches(self) -> None:
        """给第三方插件打自愈补丁（LivingMemory 记忆加"距今多久"）。

        默认关闭：这会改写第三方插件源码，属于跨插件副作用，必须由用户
        在配置里显式打开 `mind.lm_patch_enabled`。备份写到本插件自己的
        plugin_data 目录，不在第三方目录留任何文件。
        """
        wanted: list[str] = []
        if getattr(self.settings, "lm_patch_enabled", False):
            wanted.append("relative-age")
        if getattr(self.settings, "record_to_livingmemory", False):
            wanted.append("record-wake")
        if not wanted:
            return
        try:
            from .core.lm_patch import ensure_patched

            result = ensure_patched(Path(__file__).resolve().parent.parent, wanted)
            if result.get("changed"):
                self.log.info(
                    f"[proactive_mind] 已给 LivingMemory 打补丁：{', '.join(result.get('changed_paths') or [])}"
                )
            for item in result.get("failed") or []:
                self.log.debug(
                    f"[proactive_mind] LivingMemory 补丁未生效（{item.get('path')}）：{item.get('reason')}"
                )
        except Exception as exc:  # pragma: no cover - 不能影响插件加载
            self.log.warning(f"[proactive_mind] LivingMemory 补丁执行失败：{exc}")

    def _register_page_routes(self) -> None:
        for suffix, handler_name, methods, desc in webapi.ROUTES:
            handler = getattr(self.page_api, handler_name, None)
            if handler is None:
                self.log.warning(f"[proactive_mind] 面板路由处理函数缺失: {handler_name}")
                continue
            try:
                self.context.register_web_api(
                    f"/{PLUGIN_NAME}/page/{suffix}", handler, methods, desc
                )
            except Exception as exc:  # pragma: no cover
                self.log.error(f"[proactive_mind] 注册面板路由失败 {suffix}: {exc}")

    def _create_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.log.error(f"[proactive_mind] 后台任务异常: {exc}", exc_info=exc)

    async def _bootstrap(self) -> None:
        await asyncio.sleep(1)
        await self.ensure_initialized()

    async def ensure_initialized(self) -> bool:
        """加载状态、启动调度器、恢复三类作业（幂等）。"""
        async with self._init_lock:
            if self._initialized:
                return True
            try:
                self.store.trace_keep = self.settings.trace_keep
                await self.store.load()
                if self.store.last_reason:
                    self.log.info(f"[proactive_mind] 状态文件：{self.store.last_reason}")
                self.engine = DecisionEngine(
                    context=self.context,
                    settings=self.settings,
                    store=self.store,
                    scheduler=self.scheduler,
                    data_dir=self.data_dir,
                    logger=self.log,
                )
                if self.settings.enabled:
                    self.scheduler.tz = timeutil.resolve_tz(self.settings.timezone_name)
                    self.scheduler.start()
                    actions = self.scheduler.restore(
                        self.store.all_sessions(),
                        catch_up=self.settings.catch_up_missed_wakes,
            catch_up_delay_minutes=self.settings.catch_up_delay_minutes,
                        default_interval_minutes=self.settings.default_interval_minutes,
                        min_interval_minutes=self.settings.min_interval_minutes,
                        hobby_default_interval_minutes=self.settings.hobby_default_interval_minutes,
                        hobby_min_interval_minutes=self.settings.hobby_min_interval_minutes,
                    )
                    if actions:
                        self.log.info(
                            f"[proactive_mind] 已恢复 {len(actions)} 个作业: {actions}"
                        )
                    await self._restore_paused_rhythms()
                    self._auto_start_hobby()
                    if self.settings.bili_auth_enable and not getattr(self, "_bili_auth_started", False):
                        self._bili_auth_started = True
                        self._create_task(self._bili_auth_loop())
                    await self.store.save()
                    await self._drain_stale_wake_events()
                self._initialized = True
                self._register_wake_tool()
                self.log.info(
                    f"[proactive_mind] 插件就绪 v{PLUGIN_VERSION}"
                    f"（dialogue/hobby/temp，hobby 默认 {self.settings.hobby_default_interval_minutes} 分钟）"
                )
                return True
            except Exception as exc:  # noqa: BLE001
                self.log.error(f"[proactive_mind] 初始化失败: {exc}", exc_info=True)
                return False

    async def _drain_stale_wake_events(self) -> int:
        """清掉事件队列里积压的 pmind 唤醒事件（重载/补跑曾一次塞进多条）。

        只丢弃 extras 里带 pmind_wake 的 cron 事件，其他事件原样放回队列。
        """
        dropped = 0
        try:
            queue = self.context.get_event_queue()
        except Exception:
            return 0
        retained = []
        while True:
            try:
                event = queue.get_nowait()
            except Exception:
                break
            keep = True
            with contextlib.suppress(Exception):
                if event.get_platform_name() == "cron" and event.get_extra(self.PMIND_WAKE_EXTRA):
                    keep = False
            if keep:
                retained.append(event)
            else:
                dropped += 1
        for event in retained:
            with contextlib.suppress(Exception):
                queue.put_nowait(event)
        if dropped:
            self.log.warning(f"[proactive_mind] 已清掉队列里积压的 {dropped} 条唤醒事件")
        return dropped

    # ------------------------------------------------------------------
    # 会话白名单：只服务指定会话，避免在群/别人私聊里主动开口
    # ------------------------------------------------------------------
    def _looks_like_own_wake(self, text: str) -> bool:
        """按配置的 wake_prompt 判断是不是本插件投递的唤醒（用户改模板后仍能识别）。"""
        stripped = str(text or "").strip()
        if not stripped:
            return False
        template = (self.settings.wake_prompt or "").strip()
        if not template:
            return False
        prefix = template.split("{", 1)[0].strip()
        return bool(prefix) and stripped.startswith(prefix)

    def serve_sessions(self) -> list[str]:
        """配置里的服务会话列表（空 = 不限制）。"""
        raw = self.settings.serve_sessions
        if isinstance(raw, str):
            items = raw.replace("，", ",").splitlines()
        else:
            items = list(raw or [])
        result: list[str] = []
        for piece in items:
            for part in str(piece).replace("，", ",").split(","):
                value = part.strip()
                if value and value not in result:
                    result.append(value)
        return result

    def is_served(self, umo: str) -> bool:
        """这个会话是否允许主动心智介入（列表为空 → 不限制）。"""
        allow = self.serve_sessions()
        if not allow:
            return True
        return str(umo or "") in allow

    def _session_error(self, umo: str) -> dict[str, Any] | None:
        """校验会话：空 → 报错；不在白名单 → 报错。返回 None 表示可用。"""
        if not str(umo or "").strip():
            return {"ok": False, "error": "未指定会话（umo），已拒绝回退到其他会话"}
        if not self.is_served(umo):
            return {"ok": False, "error": f"会话不在服务白名单内：{umo}"}
        return None

    def _auto_start_hobby(self) -> None:
        """给已有活动的会话补一个爱好节奏起点（没有就按默认间隔排）。"""
        if not self.settings.hobby_auto_start:
            return
        now = timeutil.now(self.scheduler.tz)
        for umo, session in (self.store.all_sessions() or {}).items():
            if not isinstance(session, dict):
                continue
            if not self.is_served(umo):
                self.log.info(f"[proactive_mind] 跳过非服务会话的爱好起点：{umo}")
                continue
            jobs = jobs_mod.ensure_jobs(self.store.session(umo))
            hobby = jobs.get("hobby") or {}
            if hobby.get("cancelled") or hobby.get("next_at"):
                continue
            import random

            low = int(self.settings.hobby_min_interval_minutes)
            high = max(low + 1, int(self.settings.hobby_max_interval_minutes))
            target = now + timedelta(minutes=random.randint(low, high))
            try:
                actual = self.scheduler.set_wake(umo, target, kind=jobs_mod.KIND_HOBBY)
            except Exception as exc:  # pragma: no cover
                self.log.error(f"[proactive_mind] 爱好节奏起点创建失败 {umo}: {exc}")
                continue
            hobby["next_at"] = timeutil.iso(actual)
            self.log.info(f"[proactive_mind] 为 {umo} 建立爱好节奏起点：{timeutil.human(actual)}")

    async def initialize(self) -> None:
        """AstrBot 生命周期钩子。"""
        await self.ensure_initialized()

    def _register_wake_tool(self) -> None:
        """把调度工具交给主 Agent（pmind_wake=临时，pmind_schedule=三类都能排）。"""
        if self._wake_tool_registered or not self.settings.expose_wake_tool:
            return
        try:
            self.context.add_llm_tools(ProactiveWakeTool(plugin=self))
            self.context.add_llm_tools(ProactiveScheduleTool(plugin=self))
            self.context.add_llm_tools(ProactiveStatusTool(plugin=self))
            self.context.add_llm_tools(ProactiveRunNowTool(plugin=self))
            self._wake_tool_registered = True
            self.log.info(
                "[proactive_mind] 已向主 Agent 暴露 pmind_wake / pmind_schedule / "
                "pmind_status / pmind_run_now"
            )
        except Exception as exc:  # pragma: no cover
            self.log.error(f"[proactive_mind] 注册调度工具失败: {exc}")

        try:
            from .core.kb_tools import build_kb_tools

            for tool in build_kb_tools(self):
                self.context.add_llm_tools(tool)
            self.log.info(
                "[proactive_mind] 已暴露知识库工具: kb_list_docs, kb_upsert, kb_delete_doc"
            )
        except Exception as exc:  # pragma: no cover
            self.log.warning(f"[proactive_mind] 注册知识库工具失败：{exc}")

        try:
            from .core.sd_tools import build_sd_tools

            sd_tools = build_sd_tools(self)
            for tool in sd_tools:
                self.context.add_llm_tools(tool)
            names = [str(getattr(t, "name", "") or "") for t in sd_tools]
            self.log.info(f"[proactive_mind] 已暴露生图工具: {', '.join(n for n in names if n)}")
        except Exception as exc:  # pragma: no cover
            self.log.warning(f"[proactive_mind] 注册生图工具失败：{exc}")

    async def write_memory_text(
        self,
        umo: str,
        text: str,
        *,
        topics: list[str] | None = None,
        importance: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """给工具用：按 LivingMemory 原有格式写一条记忆。"""
        if not await self.ensure_initialized():
            return {"ok": False, "error": "not_ready"}
        return await write_memory(
            self.context,
            self.settings,
            umo=umo,
            content=text,
            topics=topics,
            reason=reason,
            importance=importance,
            log=self.log,
            event=toolbox.make_event(self.context, umo, admin=self.settings.synthetic_admin),
            data_dir=self.data_dir,
        )

    async def schedule_explicit(self, umo: str, when, note: str = "", *, created_by: str = "pmind_wake"):
        """主 Agent 通过工具安排临时作业。"""
        guard = self._session_error(umo)
        if guard is not None:
            self.log.info(f"[proactive_mind] 拒绝安排临时作业：{guard['error']}")
            return None
        if not await self.ensure_initialized() or self.engine is None:
            return None
        return self.engine.add_temp(
            umo,
            when,
            note or "到点回来看一眼",
            created_by=created_by,
        )

    # ------------------------------------------------------------------
    # 事件入口
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=1)
    async def aggregate_user_messages(self, event: AstrMessageEvent) -> None:
        """连发聚合：缓冲 + 吞掉原始消息 + 窗口到期合成一条事件（只回一次）。

        另外在这里（收到消息的第一时间，早于管线、早于回复）就处理"用户来了"：
        撤掉临近的对话唤醒、标记她进入忙碌 —— 否则要等回复送达才动手，
        倒计时会继续走，到点就把一轮唤醒插进她正在打字/生图的轮次里。
        """
        with contextlib.suppress(Exception):
            await self._note_user_activity(event)
        with contextlib.suppress(Exception):
            await self._agg_capture(event)

    async def _note_user_activity(self, event: AstrMessageEvent) -> None:
        """用户真的发了消息：撤临近唤醒 + 置忙碌标记。"""
        if _is_wakeup_event(event):
            return
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return
        raw = getattr(message_obj, "raw_message", None)
        if isinstance(raw, dict):
            if raw.get("aggregated"):
                return
            # 只认真正的消息：notice（戳一戳/群通知/离线文件）、request、meta_event 都不算用户说话
            post_type = str(raw.get("post_type") or "").strip()
            if post_type and post_type != "message":
                return
        if str(getattr(message_obj, "message_id", "") or "").startswith("agg-"):
            return
        sender_id = ""
        with contextlib.suppress(Exception):
            sender_id = str(event.get_sender_id() or "")
        with contextlib.suppress(Exception):
            if sender_id and sender_id == str(event.get_self_id() or ""):
                return
        text = str(getattr(event, "message_str", "") or "").strip()
        if text.startswith("/"):
            return
        has_image = bool(getattr(message_obj, "message", None))
        if not text and not has_image:
            return  # 空事件（通知/心跳）不算用户说话
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo or not self.is_served(umo):
            return
        if not await self.ensure_initialized():
            return
        session = self.store.session(umo)
        now = timeutil.now(self.scheduler.tz)
        session["agent_busy_at"] = timeutil.iso(now)
        self._cancel_upcoming_dialogue_wake(umo, session)
        await self._save_state()

    # 有些 provider 会把整段回答写进 reasoning、正文返回空字符串（content=''）。
    # 这时 AstrBot 不会重试，消息就静默丢了；这里用同一轮上下文再请求一次补上。
    @filter.on_llm_response(priority=-1000003)
    async def rescue_empty_reply(self, event: AstrMessageEvent, resp) -> None:
        """检测到「正文为空且无工具调用」时，用同一轮上下文重试一次并补进回复。"""
        with contextlib.suppress(Exception):
            if not self.settings.empty_reply_rescue:
                return
            if getattr(resp, "is_chunk", False):
                return
            if str(getattr(resp, "role", "") or "") != "assistant":
                return
            if getattr(resp, "tools_call_name", None):
                return
            if (resp.completion_text or "").strip():
                return
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if not umo or getattr(event, _RESCUE_FLAG, False):
                return
            req = self._last_request.get(umo)
            if req is None:
                self.log.debug("[proactive_mind] 空回复但没留下请求，无法兜底")
                return
            setattr(event, _RESCUE_FLAG, True)
            reason = (
                f"finish_reason=stop/reasoning={len(str(getattr(resp, 'reasoning_content', '') or ''))}字"
            )
            self.log.info(f"[proactive_mind] 检测到空回复（{reason}），用同一轮上下文重试：{umo}")
            text = await self._retry_empty_reply(umo, req)
            if not text:
                self.log.warning(f"[proactive_mind] 空回复兜底失败：重试仍为空（{umo}）")
                return
            resp.result_chain = _message_chain(text)
            self.log.info(
                f"[proactive_mind] 空回复兜底成功：补上 {len(text)} 字（{umo}）"
            )

    async def _retry_empty_reply(self, umo: str, req) -> str:
        """用同一轮 system_prompt/contexts 再请求一次，返回正文（失败返回空串）。"""
        provider = await self._chat_provider_for(umo)
        if provider is None:
            return ""
        attempts = max(1, int(self.settings.empty_reply_rescue_attempts))
        timeout = float(self.settings.llm_timeout_seconds)
        for attempt in range(attempts):
            try:
                resp = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=getattr(req, "prompt", None),
                        system_prompt=getattr(req, "system_prompt", "") or "",
                        contexts=list(getattr(req, "contexts", None) or []),
                        image_urls=list(getattr(req, "image_urls", None) or []),
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                self.log.warning(f"[proactive_mind] 空回复兜底第 {attempt + 1} 次超时")
                continue
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[proactive_mind] 空回复兜底第 {attempt + 1} 次失败：{exc}")
                continue
            text = str(getattr(resp, "completion_text", "") or "").strip()
            if text:
                return text
        return ""

    async def _chat_provider_for(self, umo: str):
        """取这个会话当前用的聊天 Provider（优先当前会话的，而不是决策用的）。"""
        with contextlib.suppress(Exception):
            getter = getattr(self.context, "get_current_chat_provider_id", None)
            if callable(getter):
                current_id = await getter(umo)
                manager = getattr(self.context, "provider_manager", None)
                by_id = getattr(manager, "get_provider_by_id", None) if manager else None
                if current_id and callable(by_id):
                    provider = await by_id(current_id)
                    if provider is not None:
                        return provider
        for name in ("get_using_provider_async", "get_using_provider"):
            getter = getattr(self.context, name, None)
            if not callable(getter):
                continue
            with contextlib.suppress(Exception):
                provider = getter(umo)
                if asyncio.iscoroutine(provider):
                    provider = await provider
                if provider is not None:
                    return provider
        return None

    # 记忆注入由 LivingMemory 在 OnLLMRequestEvent 里追加到 extra_user_content_parts，
    # 但它注册的优先级可能排在我们后面；用极小 priority 保证本钩子最后执行。
    @filter.on_llm_request(priority=-1000002)
    async def capture_injected_memories(self, event: AstrMessageEvent, req) -> None:
        """把这一轮最终注入的记忆抓下来（面板「最近一轮注入的记忆」）。"""
        with contextlib.suppress(Exception):
            self._sync_sd_look_tool(req)
        await self._capture_injected_memories(event, req)

    def _sync_sd_look_tool(self, req) -> None:
        """按 mind.sd_self_check 在当前请求的 ToolSet 里增删 sd_look（改开关不必重载）。

        用 ``dataclasses.replace`` 换一份 ToolSet，避免动到全局注册表影响别的会话。
        """
        func_tool = getattr(req, "func_tool", None)
        if func_tool is None:
            return
        tools = list(getattr(func_tool, "tools", None) or [])
        has = any(str(getattr(t, "name", "") or "") == "sd_look" for t in tools)
        enabled = bool(self.settings.sd_self_check)
        new_tools = None
        if not enabled and has:
            new_tools = [t for t in tools if str(getattr(t, "name", "") or "") != "sd_look"]
            self.log.info("[proactive_mind] 自检已关闭：本轮请求移除 sd_look 工具")
        elif enabled and not has:
            with contextlib.suppress(Exception):
                from .core.sd_tools import SdLookTool

                new_tools = tools + [SdLookTool(plugin=self)]
                self.log.info("[proactive_mind] 自检已开启：本轮请求补回 sd_look 工具")
        if new_tools is None:
            return
        import dataclasses

        try:
            req.func_tool = dataclasses.replace(func_tool, tools=new_tools)
        except Exception:
            func_tool.tools = new_tools

    async def _capture_injected_memories(self, event: AstrMessageEvent, req) -> None:
        """记录最近一轮被注入的记忆块（LivingMemory 的 <RAG-…Memory> 等）。"""
        with contextlib.suppress(Exception):
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if umo and req is not None:
                # 空回复兜底要用：留存这轮的请求（每会话只留最后一份）
                self._last_request[umo] = req
            if not umo or not self.is_served(umo):
                return
            if not await self.ensure_initialized():
                return
            found = injected_memory.extract_memory_blocks(req)
            session = self.store.session(umo)
            blocks = list(found.get("blocks") or [])
            # 工具循环里会有多次 LLM 请求：内容没变就不重复写盘
            signature = (
                int(found.get("count") or 0),
                int(found.get("total_chars") or 0),
                (blocks[0][:200] if blocks else ""),
            )
            previous = session.get("last_memories") or {}
            if (
                previous.get("signature") == list(signature)
                and previous.get("blocks") == blocks
            ):
                # 内容没变：不重复写盘，但最多 60 秒也要把时间戳刷新一次，
                # 否则面板会一直显示很多轮之前的抓取时间。
                last_at = str(previous.get("at") or "")
                fresh = False
                with contextlib.suppress(Exception):
                    from datetime import datetime as _dt

                    last_dt = _dt.fromisoformat(last_at)
                    fresh = (timeutil.now(self.scheduler.tz) - last_dt).total_seconds() < 60
                if fresh:
                    return
            session["last_memories"] = {
                "at": timeutil.now_iso(self.scheduler.tz),
                "count": int(found.get("count") or 0),
                "total_chars": int(found.get("total_chars") or 0),
                "sources": found.get("sources") or [],
                "blocks": blocks,
                "signature": list(signature),
            }
            await self._save_state()

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        await self.ensure_initialized()

    WAKE_HINT_MARKER = "【主动心智·延时规则】"
    PMIND_WAKE_EXTRA = "pmind_wake"

    # ------------------------------------------------------------------
    # 每轮注入（output_hint）+ 唤醒轮注入（wake_hint）
    # ------------------------------------------------------------------
    @filter.on_llm_request()
    async def inject_wake_hint(self, event: AstrMessageEvent, req) -> None:
        """给主 Agent 注入两条提示：

        * ``output_hint``：每轮都加，提醒她结尾给 `[[pmind_next:时间|话题]]`；
        * ``wake_hint``：只在 pmind **对话轮** 到点唤醒那一轮加，说明"你自己醒来"并带上上次念头；
          爱好轮/临时提醒轮不注入（它们有自己的爱好块/备注）。
        """
        if not self.settings.enabled:
            return
        parts: list[str] = []

        wake_extra = None
        with contextlib.suppress(Exception):
            wake_extra = event.get_extra(self.PMIND_WAKE_EXTRA)
        if isinstance(wake_extra, dict):
            topic = str(wake_extra.get("topic") or "").strip()
            since = str(wake_extra.get("since") or "").strip()
            kind = str(wake_extra.get("kind") or "dialogue")
            template = self.settings.wake_hint or ""
            # 只在对话轮注入：爱好轮有自己的爱好块，临时提醒轮有备注，不需要唤醒说明
            if template and kind == jobs_mod.KIND_DIALOGUE:
                rendered = template
                if topic:
                    rendered = rendered.replace("{topic}", topic)
                else:
                    # 没念头就把这一行整条去掉，避免"上次留下的念头："后面空着
                    rendered = "\n".join(
                        line for line in rendered.splitlines() if "{topic}" not in line
                    )
                rendered = rendered.replace("{since}", since or "未知")
                rendered = rendered.replace("{kind}", kind)
                parts.append(rendered.strip())

        output_hint = self.settings.output_hint or ""
        if output_hint:
            parts.append(output_hint.strip())

        # B站登录失效：这是"只在视频轮才疼"的隐性故障，交给她顺口提醒主人
        if self.settings.bili_auth_alert:
            status = self.bili_status()
            if status.get("checked_at") and not status.get("ok"):
                reason = str(status.get("error") or "登录失效")
                parts.append(
                    f"【B站登录异常】{reason}：视频插件现在只能拿 480p。"
                    "这轮顺口提一句，让主人重新扫码/更新 cookie，别自己重试到超时。"
                )

        # 爱好轮：额外注入"上一轮执行 + 爱好记忆 + 本轮要求"，让她知道这轮该干什么
        if isinstance(wake_extra, dict) and str(wake_extra.get("kind") or "") == jobs_mod.KIND_HOBBY:
            hobby_block = await self._build_hobby_block()
            if hobby_block:
                parts.insert(0, hobby_block)

        if not parts:
            return
        block = "\n\n【主动心智·输出约定】\n" + "\n".join(p for p in parts if p)
        appended = False
        with contextlib.suppress(Exception):
            container = getattr(req, "extra_user_content_parts", None)
            if isinstance(container, list):
                container.append({"type": "text", "text": block, "_no_save": True})
                appended = True
        if not appended:
            # 兜底不碰 system_prompt（那是提示词缓存前缀），改追加一条临时上下文
            with contextlib.suppress(Exception):
                contexts = getattr(req, "contexts", None)
                if isinstance(contexts, list):
                    # _no_save：临时上下文，不进库、不进历史（只对本轮模型可见）
                    contexts.append({"role": "user", "content": block, "_no_save": True})
                    appended = True

    async def _build_hobby_block(self) -> str:
        """拼「上一轮爱好 + 爱好记忆 + 本轮要求」三类信息（供爱好轮注入）。"""
        lines: list[str] = ["【主动心智·爱好轮】"]

        # ① 上一轮爱好执行情况
        last = self._last_hobby_trace()
        lines.append("")
        if last:
            started = str(last.get("started_at") or "")[5:16].replace("T", " ")
            trigger = str(last.get("trigger") or "")
            lines.append(f"■ 上一轮爱好（{started}｜{trigger} 触发）")
            steps = last.get("steps") or []
            if steps:
                for step in steps[:6]:
                    tool = str(step.get("tool") or "")
                    args = step.get("args") if isinstance(step.get("args"), dict) else {}
                    brief = ", ".join(f"{k}={v}" for k, v in list(args.items())[:3])
                    result = str(step.get("result_preview") or "").splitlines()
                    head = result[0][:90] if result else ""
                    ok = "成功" if step.get("ok") else (
                        f"失败（{step.get('error')}）" if step.get("error") else "失败"
                    )
                    lines.append(f"  执行：{tool}({brief}) → {ok}｜{head}")
            else:
                lines.append("  执行：（这轮没有调用工具）")
            if last.get("message"):
                lines.append(f"  结论：{str(last['message'])[:200]}")
            outcome = last.get("memory") or {}
            text = ""
            if isinstance(outcome, dict):
                text = str(outcome.get("result") or "")
            if text:
                lines.append(f"  记录：{text[:260]}")
        else:
            lines.append("■ 上一轮爱好：暂无记录（这是第一轮）")

        # ② 爱好记忆
        try:
            from .core import memorydb

            items, stats = await memorydb.read_hobby_memories(
                self.settings, limit=self.settings.hobby_memory_count, log=self.log
            )
        except Exception as exc:  # pragma: no cover - 只读失败不影响主流程
            items, stats = [], {"count": 0, "error": str(exc)}
        lines.append("")
        lines.append(
            f"■ 爱好记忆（最近 {stats.get('count', 0)} 条，tag={self.settings.hobby_memory_tag}）"
        )
        if items:
            lines.extend(memorydb.render_memories(items, max_chars=4000).splitlines())
        else:
            lines.append("  （暂无爱好记忆）")

        # ③ 本轮要求（面板可改，可恢复默认）
        # 面板投喂的文件：每轮爱好开始前先读
        with contextlib.suppress(Exception):
            from .core import hobby_inbox as inbox_mod
            from .core import sd_tools as sd_mod

            if self.settings.hobby_inbox_enabled:
                block = inbox_mod.prompt_block(sd_mod.plugin_data_dir())
                if block:
                    lines.append("")
                    lines.append(block)

        hint = (self.settings.hobby_hint or "").strip()
        if hint:
            lines.append("")
            lines.append(hint)
        # ④ 自查与干预入口（固定提示，不可改）
        lines.append("")
        lines.append("■ 自查入口（随时可用）")
        lines.append("・pmind_status(kind=\"hobby\")：看下一轮爱好排在什么时候、打算做什么、是否已终止")
        lines.append("・发现时间或内容不对 → pmind_schedule(kind=\"hobby\", after/at=…, intent=…) 直接改")
        lines.append('・这轮没做完、想马上接着做 → pmind_run_now(kind="hobby")（10 分钟节流）')
        lines.append(
            "・分P：视频插件只认 URL 里的 p 参数。要第几个P，就在计划里写明 P3 或直接给带 ?p=3 的链接"
            '（写"看第3个P"也会被识别）；不写就默认第 1 个P。'
        )
        return "\n".join(lines)

    def _last_hobby_trace(self) -> dict[str, Any] | None:
        """取最近一条爱好轨迹（新的在前）。"""
        with contextlib.suppress(Exception):
            for trace in self.store.traces(30):
                if str(trace.get("kind") or "") == jobs_mod.KIND_HOBBY:
                    return trace
        return None

    def _stash_pending_reply(self, event, text: str, marker: str, *, from_think: bool) -> None:
        """把"这轮她说了什么 + 标记"先存进会话，等 after_message_sent 来消费。

        为什么需要：视频插件的 clean_video_delivery 会把整条回复清空，
        消息就不会真的发出去 → after_message_sent 永不触发 → 标记丢了。
        开关 mind.reply_fallback_record 关掉时整个不启用。
        """
        with contextlib.suppress(Exception):
            if not self.settings.reply_fallback_record:
                return
            umo = str(event.unified_msg_origin or "")
            if not umo or not self.engine:
                return
            wake_extra = event.get_extra(self.PMIND_WAKE_EXTRA) or {}
            kind = str(wake_extra.get("kind") or jobs_mod.KIND_DIALOGUE)
            session = self.store.session(umo)
            session["pending_reply"] = {
                "text": str(text or "")[:600],
                "marker": str(marker or "")[:300],
                "kind": kind,
                "from_think": bool(from_think),
                "steps": self._collect_tool_steps(event),
                "at": timeutil.now_iso(self.scheduler.tz),
            }
            self._create_task(self._fallback_record(umo, kind, str(marker or "")))

    async def _fallback_record(self, umo: str, kind: str, marker: str) -> None:
        """等一会儿再检查：发送确认（after_message_sent）迟迟没来才用暂存内容补记一次。

        等待秒数可配（mind.reply_fallback_delay_seconds，默认 120）——太短的话
        工具循环或 QQ 发送慢时会抢在正常记账之前，导致同一轮被记两次。
        """
        delay = max(10, int(self.settings.reply_fallback_delay_seconds))
        await asyncio.sleep(delay)
        try:
            session = self.store.session(umo)
            pending = session.get("pending_reply") or {}
            if not pending or str(pending.get("marker") or "") != marker:
                return  # 已被正常记账消费，或被更新的一轮覆盖
            if not self.engine:
                return
            wake_id = str(session.get("last_wake_id") or "")
            if session.get("wake_recorded_id") == wake_id and wake_id:
                session["pending_reply"] = None
                await self.store.save()
                return
            rec_kind = str(pending.get("kind") or kind)
            await self.engine.record_main_agent_reply(
                umo,
                kind=rec_kind,
                text=str(pending.get("text") or ""),
                marker=str(pending.get("marker") or ""),
                note="回复被清空时的兜底记账",
                marker_from_think=bool(pending.get("from_think")),
                steps=list(pending.get("steps") or []),
            )
            session["pending_reply"] = None
            session["wake_recorded_id"] = wake_id
            self._resume_paused_rhythm(umo, by_kind=rec_kind)
            await self.store.save()
            self.log.info("[proactive_mind] 兜底记账完成（原消息未发出去）")
        except Exception as exc:  # pragma: no cover
            self.log.warning(f"[proactive_mind] 兜底记账失败 {umo}: {exc}")

    @filter.on_using_llm_tool()
    async def capture_main_agent_tool_start(self, event, tool, tool_args) -> None:
        """主 Agent 调工具前：把步骤记到 event.extra，记账时写进决策轨迹。"""
        with contextlib.suppress(Exception):
            steps = event.get_extra("pmind_tool_steps")
            if not isinstance(steps, list):
                steps = []
            steps.append(
                {
                    "tool": str(getattr(tool, "name", "") or ""),
                    "ok": None,
                    "error": None,
                    "args": self._brief_tool_args(tool_args or {}),
                    "result_preview": "",
                }
            )
            event.set_extra("pmind_tool_steps", steps[:20])

    @filter.on_llm_tool_respond()
    async def capture_main_agent_tool_result(self, event, tool, tool_args, tool_result) -> None:
        """主 Agent 工具返回后：补上成功/失败与结果预览。超时被打断时这里可能不会被调用，由记账阶段兜底标失败。"""
        with contextlib.suppress(Exception):
            steps = event.get_extra("pmind_tool_steps")
            if not isinstance(steps, list):
                steps = []
            name = str(getattr(tool, "name", "") or "")
            target = None
            for step in reversed(steps):
                if isinstance(step, dict) and step.get("tool") == name and step.get("ok") is None:
                    target = step
                    break
            if target is None:
                target = {
                    "tool": name,
                    "args": self._brief_tool_args(tool_args or {}),
                    "result_preview": "",
                }
                steps.append(target)
            text = self._tool_result_text(tool_result)
            is_error = bool(getattr(tool_result, "isError", False)) or text.lstrip().lower().startswith("error:")
            target["ok"] = not is_error
            target["error"] = text[:300] if is_error else None
            target["result_preview"] = text[:300]
            event.set_extra("pmind_tool_steps", steps[:20])

    @filter.on_llm_response(priority=100)
    async def strip_next_marker_on_response(self, event: AstrMessageEvent, resp) -> None:
        """在 LLM 原始响应上就把 ``[[pmind_next:...]]`` 抠掉。

        比只做 ``on_decorating_result`` 更早：那时候文本已经进了结果链/历史，
        一旦装饰阶段没生效（分段插件先改写、流式拼接等），标记就会连同话题被发出去。
        """
        self._log_pipeline_probe("on_llm_response", event, resp)
        if not self.settings.next_time_marker:
            return
        text = ""
        with contextlib.suppress(Exception):
            text = str(getattr(resp, "completion_text", "") or "")
        cleaned, value = timeutil.strip_next_marker(text)
        if value:
            with contextlib.suppress(Exception):
                event.set_extra("pmind_next_at", value)
            # 兜底记账：视频插件的清理钩子会把她的整条回复清空 → after_message_sent 不触发，
            # 这里先把"文本 + 标记"存下来，15 秒后如果仍没记账，就自己补一次。
            self._stash_pending_reply(event, text, value, from_think=False)
        if cleaned != text:
            if self.settings.marker_strip_stage == "llm_response":
                with contextlib.suppress(Exception):
                    resp.completion_text = cleaned
            else:
                # decorating_result 模式：正文保留标记，让 AstrBot 4.30.5+ 写入历史/平台流水的文本带标记；
                # 发送前由 on_decorating_result 的 strip_next_time_marker 再剥掉。
                self.log.debug("[proactive_mind] 标记保留在正文，待 on_decorating_result 剥离")
        if value:
            return
        # 正文里没有：读思考块（reasoning_content）兜底。
        # 推理模型常把 [[pmind_next:…]] 当"给自己的备注"写进 think，正文只写对用户说的话。
        think = ""
        with contextlib.suppress(Exception):
            think = str(getattr(resp, "reasoning_content", "") or "")
        if not think or "pmind" not in think.lower():
            return
        _, think_value = timeutil.strip_next_marker(think)
        if think_value:
            with contextlib.suppress(Exception):
                event.set_extra("pmind_next_at", think_value)
                event.set_extra("pmind_next_from_think", True)
            self._stash_pending_reply(event, text, think_value, from_think=True)
            self.log.info(
                f"[proactive_mind] 标记取自思考块：{think_value}（正文里没有）"
            )

    def _log_pipeline_probe(self, stage: str, event, resp=None) -> None:
        """诊断：她明明说了话却没发出去时，找准是哪一步把结果链丢了。"""
        with contextlib.suppress(Exception):
            chain_len = None
            text_len = None
            if resp is not None:
                with contextlib.suppress(Exception):
                    text_len = len(str(getattr(resp, "completion_text", "") or ""))
                with contextlib.suppress(Exception):
                    chain = getattr(resp, "result_chain", None)
                    chain_len = len(getattr(chain, "chain", None) or [])
            result = None
            with contextlib.suppress(Exception):
                result = event.get_result()
            ev_chain = None
            with contextlib.suppress(Exception):
                ev_chain = len(getattr(result, "chain", None) or []) if result is not None else None
            self.log.debug(
                "[proactive_mind][probe] %s | text=%s chain=%s event_result=%s event_chain=%s"
                % (stage, text_len, chain_len, "None" if result is None else "obj", ev_chain)
            )

    @filter.on_agent_done()
    async def probe_agent_done(self, event: AstrMessageEvent, *args, **kwargs) -> None:
        """诊断：agent 收尾时结果链还在不在；开了自动剥离 think 时安排收尾剥离。"""
        self._log_pipeline_probe("on_agent_done", event)
        with contextlib.suppress(Exception):
            self._schedule_auto_strip_think(
                str(getattr(event, "unified_msg_origin", "") or ""), 1.2
            )
        with contextlib.suppress(Exception):
            wake_extra = event.get_extra(self.PMIND_WAKE_EXTRA)
            umo_done = str(getattr(event, "unified_msg_origin", "") or "")
            if isinstance(wake_extra, dict) and umo_done:
                kind_done = str(wake_extra.get("kind") or "")
                if kind_done in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
                    # 保底：若这轮没有正常 after_message_sent 记账，过了宽限期也恢复暂停的节奏
                    delay_done = float(max(5, int(self.settings.provisional_grace_seconds)))
                    self._create_task(
                        self._resume_paused_after_agent(umo_done, kind_done, delay_done)
                    )

    @filter.on_decorating_result()
    async def strip_next_time_marker(self, event: AstrMessageEvent) -> None:
        """把回复里的 [[pmind_next:...]] 抠掉，并把时间存进事件 extra 供后续使用。"""
        self._log_pipeline_probe("on_decorating_result", event)
        if not self.settings.next_time_marker:
            return
        try:
            result = event.get_result()
        except Exception:
            return
        if result is None:
            # 兜底 1：结果对象可能还没挂上，直接从事件里捞文本（流式/延迟拼接的情形）
            text_now = ""
            with contextlib.suppress(Exception):
                text_now = str(event.get_message_str() or "")
            if "pmind" in text_now.lower():
                _cleaned, value = timeutil.strip_next_marker(text_now)
                if value:
                    with contextlib.suppress(Exception):
                        event.set_extra("pmind_next_at", value)
                    self.log.info(f"[proactive_mind] 标记来自事件文本（结果链为空）：{value}")
            return
        chain = getattr(result, "chain", None)
        if not isinstance(chain, list) or not chain:
            # 兜底 2：结果链为空但文本里有标记 → 解析并记住（正文里的标记抠不掉，交给后续步骤）
            text_now = ""
            with contextlib.suppress(Exception):
                text_now = str(getattr(result, "get_plain_text", lambda: "")() or "")
            if not text_now:
                with contextlib.suppress(Exception):
                    text_now = str(event.get_message_str() or "")
            if "pmind" in text_now.lower():
                _cleaned, value = timeutil.strip_next_marker(text_now)
                if value:
                    with contextlib.suppress(Exception):
                        event.set_extra("pmind_next_at", value)
                    self.log.info(f"[proactive_mind] 标记来自结果文本（链为空）：{value}")
            return
        extracted: str | None = None
        changed = False
        whole_text = ""
        for component in chain:
            if getattr(component, "type", "") != "Plain":
                continue
            text = getattr(component, "text", "") or ""
            whole_text += text
            cleaned, value = timeutil.strip_next_marker(text)
            if value:
                extracted = value
            if cleaned != text:
                try:
                    component.text = cleaned
                    changed = True
                except Exception:
                    pass
        if extracted:
            with contextlib.suppress(Exception):
                event.set_extra("pmind_next_at", extracted)
        if changed:
            # 标记单独占一行时，Plain 组件会变成空串；空串保留会导致空消息
            remaining = [
                component
                for component in chain
                if not (
                    getattr(component, "type", "") == "Plain"
                    and not (getattr(component, "text", "") or "").strip()
                )
            ]
            if remaining:
                with contextlib.suppress(Exception):
                    result.chain = remaining
            else:
                # 只剩标记、没有正文：这轮基本等于空回复，记一条日志便于排查
                self.log.warning(
                    "[proactive_mind] 回复里只有 [[pmind_next]] 标记、没有正文，本轮可能不会发出消息"
                )

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent, *_args) -> None:
        try:
            await self._handle_after_sent(event)
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"[proactive_mind] after_message_sent 处理失败: {exc}")

    # ------------------------------------------------------------------
    # 自动剥离 think（每轮完整结束后）
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_conv_history(raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str):
            try:
                value = json.loads(raw or "[]")
            except Exception:
                return []
            return value if isinstance(value, list) else []
        return []

    def _schedule_auto_strip_think(self, umo: str, delay: float = 0.5) -> None:
        """如果开启自动剥离，安排/重置本会话的收尾剥离任务（同一会话只保留一个）。"""
        if not umo or not getattr(self.settings, "auto_strip_think", False):
            return
        with contextlib.suppress(Exception):
            sessions = self.store.all_sessions() or {}
        serve = self.settings.serve_sessions or []
        if sessions:
            allowed = umo in sessions or umo in serve
        else:
            allowed = (not serve) or (umo in serve)
        if not allowed:
            return
        old = self._auto_strip_tasks.get(umo)
        if old is not None and not old.done():
            old.cancel()

        async def runner() -> None:
            try:
                await asyncio.sleep(max(0.0, float(delay)))
                await self._auto_strip_think_turn(umo)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[proactive_mind] 自动剥离 think 任务异常: {exc}")
            finally:
                with contextlib.suppress(Exception):
                    if self._auto_strip_tasks.get(umo) is asyncio.current_task():
                        self._auto_strip_tasks.pop(umo, None)

        self._auto_strip_tasks[umo] = self._create_task(runner())

    async def _auto_strip_think_turn(self, umo: str) -> None:
        """把"本轮"（最后一条 user 消息之后）的 assistant think 从平台 DB 剥掉。

        只看 think 部件，文本 / 工具调用 / tool_calls 原样保留；剥离前把 think 写进
        插件 think_store 存档，所以面板「最近决策轨迹」仍能展开查看并点还原。
        写回带 revision 检查，冲突时重试。
        """
        if not getattr(self.settings, "auto_strip_think", False):
            return
        mgr = getattr(getattr(self, "context", None), "conversation_manager", None)
        if mgr is None:
            return
        try:
            cid = await mgr.get_curr_conversation_id(umo)
        except Exception:
            return
        if not cid:
            return
        last_exc: Exception | None = None
        for _attempt in range(3):
            try:
                conv = await mgr.get_conversation(unified_msg_origin=umo, conversation_id=cid)
                if conv is None:
                    return
                history = self._parse_conv_history(getattr(conv, "history", None))
                last_user = -1
                for idx, msg in enumerate(history):
                    if isinstance(msg, dict) and str(msg.get("role") or "") == "user":
                        last_user = idx
                if last_user < 0:
                    return
                # 等本轮最后一条 assistant 回复真正落库再动手（避免只剥到工具轮、漏掉最终回复的 think）
                last_msg = history[-1] if history and isinstance(history[-1], dict) else {}
                has_final = (
                    str(last_msg.get("role") or "") == "assistant"
                    and not last_msg.get("tool_calls")
                )
                if not has_final:
                    await asyncio.sleep(0.7)
                    continue
                target_indices = [
                    idx
                    for idx in range(last_user + 1, len(history))
                    if think_store.think_parts(history[idx])
                ]
                if not target_indices:
                    return
                store = think_store.load_store()
                think_store.sync_history(store, cid, history)
                new_history = list(history)
                stripped = 0
                for idx in target_indices:
                    stripped_msg, removed = think_store.strip_think_parts(new_history[idx])
                    if removed:
                        new_history[idx] = stripped_msg
                        stripped += 1
                if not stripped:
                    return
                think_store.save_store(store)
                writer = await mgr.create_event_writer(
                    unified_msg_origin=umo,
                    conversation_id=cid,
                    expected_revision=getattr(conv, "revision", None),
                )
                await writer.save_history(new_history, origin="plugin")
                self.log.info(
                    f"[proactive_mind] 自动剥离本轮 think：{stripped} 条（{umo}）"
                )
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                await asyncio.sleep(0.6)
        if last_exc is not None:
            self.log.warning(f"[proactive_mind] 自动剥离 think 失败（重试 3 次）: {last_exc}")

    async def _handle_after_sent(self, event: AstrMessageEvent) -> None:
        platform_name = ""
        with contextlib.suppress(Exception):
            platform_name = str(event.get_platform_name() or "")
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        # 是否"我们自己投递的唤醒轮"：AstrBot 4.30 起唤醒事件打在真实平台名下
        # （platform=aiocqhttp），不再有 platform == "cron"，所以按 extras 判定。
        wake_extra = None
        with contextlib.suppress(Exception):
            wake_extra = event.get_extra(self.PMIND_WAKE_EXTRA)
        if platform_name == "cron" or isinstance(wake_extra, dict):
            # 主 Agent 对我们投递的唤醒事件作出的回复：只记账（更新 job、清话题）
            if isinstance(wake_extra, dict) and umo:
                if not await self.ensure_initialized():
                    return
                wake_id = str(wake_extra.get("wake_id") or "")
                wake_kind = str(wake_extra.get("kind") or jobs_mod.KIND_DIALOGUE)
                session_now = self.store.session(umo)
                # 只认"最近一次投递"：没有对应投递的 cron 发送（旧事件被管线重复处理）
                # 一律不记账，否则会把下次时间改早。
                anchor = session_now.get("last_delivery_at") or session_now.get("wake_pending_at")
                anchor_dt = timeutil.from_iso(anchor)
                window = int(self.settings.wake_record_window_seconds)
                now_rec = timeutil.now(self.scheduler.tz)
                in_window = (
                    anchor_dt is not None
                    and 0 <= (now_rec - anchor_dt).total_seconds() <= max(60, window)
                )
                if not in_window and not (wake_id and session_now.get("last_wake_id") == wake_id):
                    self.log.info(
                        f"[proactive_mind] 跳过记账：找不到对应的最近投递"
                        f"（anchor={anchor}，窗口 {window}s）"
                    )
                    return
                # 同一次投递只记一次账：after_message_sent 在流式回复时会按分片多次触发
                delivery_stamp = session_now.get("last_delivery_at") or session_now.get("wake_pending_at")
                if delivery_stamp and session_now.get("recorded_for_delivery") == delivery_stamp:
                    # 例外：同一次投递的"后续段"里带了新标记（工具循环后再补一句），
                    # 这时不能整条丢掉 —— 只更新 dialogue 的下次时间/话题，不重记账。
                    late_marker = None
                    # 优先看"这条回复正文"里的标记（避免用到上一条留下的旧 extra）
                    with contextlib.suppress(Exception):
                        _txt, late_marker = timeutil.strip_next_marker(self._sent_text(event))
                    if not late_marker:
                        with contextlib.suppress(Exception):
                            late_marker = event.get_extra("pmind_next_at")
                    if late_marker:
                        self.log.info(
                            f"[proactive_mind] 重复投递但带新标记，只更新节奏：{late_marker}"
                        )
                        if self.engine is not None:
                            with contextlib.suppress(Exception):
                                await self.engine.record_main_agent_reply(
                                    umo,
                                    kind=wake_kind,
                                    text=self._sent_text(event),
                                    marker=late_marker,
                                    temp_id=wake_extra.get("temp_id") or None,
                                    note="主 Agent 续段补标记（只更新节奏）",
                                    marker_from_think=bool(
                                        event.get_extra("pmind_next_from_think")
                                    ),
                                    steps=self._collect_tool_steps(event),
                                )
                        with contextlib.suppress(Exception):
                            if self._resume_paused_rhythm(umo, by_kind=wake_kind):
                                await self.store.save()
                        return
                    # 本轮没有新标记：把上上轮残留的话题清掉，别让旧话题继续冒充"下次要做的"
                    with contextlib.suppress(Exception):
                        if isinstance(wake_extra, dict) and umo:
                            if self.engine is not None:
                                session_now["jobs"]["dialogue"]["topic"] = None
                                session_now["jobs"]["dialogue"]["topic_at"] = None
                                session_now["jobs"]["dialogue"]["topic_from"] = None
                                await self._save_state()
                                self.log.info(
                                    "[proactive_mind] 本轮无标记，已清掉旧话题"
                                    f"（{umo}）"
                                )
                    with contextlib.suppress(Exception):
                        if self._resume_paused_rhythm(umo, by_kind=wake_kind):
                            await self.store.save()
                    self.log.info(
                        f"[proactive_mind] 跳过重复记账：本次投递 {delivery_stamp} 已记过"
                    )
                    return
                if delivery_stamp:
                    session_now["recorded_for_delivery"] = delivery_stamp
                if wake_id and session_now.get("last_wake_id") == wake_id:
                    if session_now.get("last_wake_recorded"):
                        with contextlib.suppress(Exception):
                            if self._resume_paused_rhythm(umo, by_kind=wake_kind):
                                await self.store.save()
                        self.log.info(
                            f"[proactive_mind] 跳过重复记账：wake_id={wake_id[:8]} 已记过"
                        )
                        return
                    session_now["last_wake_recorded"] = True
                if self.engine is not None:
                    marker = None
                    marker_from_think = False
                    with contextlib.suppress(Exception):
                        marker = event.get_extra("pmind_next_at")
                        marker_from_think = bool(event.get_extra("pmind_next_from_think"))
                    with contextlib.suppress(Exception):
                        await self.engine.record_main_agent_reply(
                            umo,
                            kind=str(wake_extra.get("kind") or jobs_mod.KIND_DIALOGUE),
                            text=self._sent_text(event),
                            marker=marker,
                            temp_id=wake_extra.get("temp_id") or None,
                            note="主 Agent 到点发言后记账",
                            marker_from_think=marker_from_think,
                            steps=self._collect_tool_steps(event),
                        )
                    # 正常记账成功：清掉兜底暂存，避免 15 秒后重复记一次
                    session_now["pending_reply"] = None
                    session_now["wake_recorded_id"] = wake_id
                    with contextlib.suppress(Exception):
                        if self._resume_paused_rhythm(umo, by_kind=wake_kind):
                            await self.store.save()
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        if not await self.ensure_initialized():
            return

        # 其他插件的定时器塞进来的 "[系统唤醒] 备注: …" 不是用户发言；
        # 我们自己投递的唤醒（无论用户把 wake_prompt 改成什么）也一律不算用户发言。
        message_str = ""
        with contextlib.suppress(Exception):
            message_str = str(getattr(event, "message_str", "") or "")
        own_wake = False
        with contextlib.suppress(Exception):
            own_wake = isinstance(event.get_extra(self.PMIND_WAKE_EXTRA), dict)
        if own_wake or flow_mod.is_system_note(message_str) or self._looks_like_own_wake(message_str):
            self._cache_bot_identity(event, self.store.session(umo))
            await self._save_state()
            return

        if not self.is_served(umo):
            # 群聊 / 非白名单会话：完全不介入（不记节奏、不排作业、不唤醒）
            return
        now = timeutil.now(self.scheduler.tz)
        session = self.store.session(umo)
        session["platform"] = platform_name or session.get("platform")
        session["last_user_message_at"] = timeutil.iso(now)
        session["silent_wake_count"] = 0
        session["user_replied_since_last_wake"] = True
        session["last_error"] = None
        session["agent_busy_at"] = timeutil.iso(now)
        self._cache_bot_identity(event, session)
        # 人已经在说话了：把临近的那次对话唤醒撤掉，别再插进来打断
        self._cancel_upcoming_dialogue_wake(umo, session)
        await self._save_state()

        if not self.settings.enabled or not self.settings.trigger_on_user_message:
            return
        mode = (self.settings.user_message_mode or "decide").strip().lower()
        next_hint = None
        with contextlib.suppress(Exception):
            next_hint = event.get_extra("pmind_next_at")
        self._schedule_user_trigger(
            umo,
            record_only=(mode == "record_only"),
            next_at_hint=next_hint,
            main_reply_text=self._sent_text(event),
            tool_steps=self._collect_tool_steps(event),
        )

    @staticmethod
    def _sent_text(event: AstrMessageEvent) -> str:
        """取刚发出去的那条回复的文本（供轨迹如实记录"是谁说的话"）。"""
        text = ""
        with contextlib.suppress(Exception):
            result = event.get_result()
            chain = getattr(result, "chain", None) or []
            parts: list[str] = []
            for component in chain:
                if getattr(component, "type", "") != "Plain":
                    continue
                piece = getattr(component, "text", "") or ""
                if piece.strip():
                    parts.append(piece)
            text = "\n".join(parts).strip()
        if not text:
            with contextlib.suppress(Exception):
                text = str(event.get_result().get_plain_text() or "").strip()
        return text[:1200]

    def _cache_bot_identity(self, event: AstrMessageEvent, session: dict[str, Any]) -> None:
        bot_id = None
        func = getattr(event, "get_self_id", None)
        if callable(func):
            with contextlib.suppress(Exception):
                bot_id = func()
        message_obj = getattr(event, "message_obj", None)
        if not bot_id and message_obj is not None:
            bot_id = getattr(message_obj, "self_id", None)
        if bot_id:
            session["bot_self_id"] = str(bot_id)
            name = None
            for source in (message_obj, event):
                for key in ("self_name", "bot_name", "bot_nickname"):
                    name = getattr(source, key, None)
                    if name:
                        break
                if name:
                    break
            if name:
                session["bot_self_name"] = str(name)

    def _cancel_upcoming_dialogue_wake(self, umo: str, session: dict[str, Any]) -> None:
        """用户说话时撤掉临近的对话唤醒。

        为什么：她在跟人聊，几分钟后再被"到点"叫一次就是重复打断；
        2026-12-03 22:41 那次，用户刚发消息，22:42 的唤醒照样触发并插进她生图那一轮。
        """
        if not self.settings.cancel_on_user_message:
            return
        window = int(self.settings.cancel_window_minutes) * 60   # 0 = 不限
        jobs = jobs_mod.ensure_jobs(session)
        if isinstance(jobs["dialogue"].get("paused"), dict):
            jobs["dialogue"]["paused"] = None
            self.log.info(
                "[proactive_mind] 收到用户消息，清掉暂停中的对话节奏倒计时（她这轮回复后会重排）"
            )
            return
        when = timeutil.from_iso(jobs["dialogue"].get("next_at"))
        if when is None:
            return
        now = timeutil.now(self.scheduler.tz)
        delta = (when - now).total_seconds()
        if delta < 0:
            return
        if window > 0 and delta > window:
            return
        jobs["dialogue"]["next_at"] = None
        session["next_wake_at"] = None
        session["wake_cancelled_at"] = timeutil.iso(now)
        self.scheduler.cancel(umo, kind=jobs_mod.KIND_DIALOGUE)
        self.log.info(
            f"[proactive_mind] 收到用户消息，清掉 {int(delta)} 秒后的对话唤醒"
            f"（{timeutil.iso(when)}，窗口 {'不限' if window == 0 else str(window // 60) + ' 分钟'}）；她这轮回复后会重排"
        )

    # ------------------------------------------------------------------
    # 对话节奏 / 爱好节奏：10 分钟内互斥的倒计时暂停与恢复
    # ------------------------------------------------------------------
    def _pause_other_rhythm(self, umo: str, kind: str, fired_when: Any = None) -> bool:
        """先触发的节奏开始执行时，暂停 10 分钟内更晚的另一条节奏。"""
        if kind not in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            return False
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        other = (
            jobs_mod.KIND_HOBBY
            if kind == jobs_mod.KIND_DIALOGUE
            else jobs_mod.KIND_DIALOGUE
        )
        other_job = jobs.get(other)
        if not isinstance(other_job, dict):
            return False
        if other_job.get("cancelled") or isinstance(other_job.get("paused"), dict):
            return False
        other_when = timeutil.from_iso(other_job.get("next_at"))
        if other_when is None:
            other_when = self.scheduler.next_run(umo, kind=other)
        if other_when is None:
            return False
        now = timeutil.now(self.scheduler.tz)
        if isinstance(fired_when, str):
            fired_when = timeutil.from_iso(fired_when)
        if fired_when is None:
            fired_when = now
        remaining = pause_remaining_seconds(fired_when, other_when, now)
        if remaining is None:
            return False
        self.scheduler.cancel(umo, kind=other)
        other_job["next_at"] = None
        other_job["paused"] = {
            "by": kind,
            "remaining_seconds": remaining,
            "scheduled_at": timeutil.iso(other_when),
            "paused_at": timeutil.iso(now),
        }
        if other == jobs_mod.KIND_DIALOGUE:
            session["next_wake_at"] = None
        self.log.info(
            f"[proactive_mind] {jobs_mod.KIND_LABELS.get(other, other)}节奏倒计时暂停："
            f"等{jobs_mod.KIND_LABELS.get(kind, kind)}轮执行完；剩余 {remaining} 秒"
            f"（原定 {timeutil.iso(other_when)}）"
        )
        return True

    def _resume_paused_rhythm(self, umo: str, *, by_kind: str | None = None) -> int:
        """执行中的节奏结束后，把暂停的倒计时按剩余秒数继续跑。"""
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        now = timeutil.now(self.scheduler.tz)
        resumed = 0
        for kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            job = jobs.get(kind)
            if not isinstance(job, dict):
                continue
            paused = job.get("paused")
            if not isinstance(paused, dict):
                continue
            if by_kind is not None and str(paused.get("by") or "") != str(by_kind):
                continue
            if job.get("cancelled"):
                job["paused"] = None
                continue
            if job.get("next_at"):
                # 暂停期间已被标记 / 工具 / 手动重新排了时间：以新时间为准
                job["paused"] = None
                continue
            try:
                remaining = max(1, int(paused.get("remaining_seconds") or 0))
            except (TypeError, ValueError):
                remaining = 1
            target = now + timedelta(seconds=remaining)
            try:
                actual = self.scheduler.set_wake(umo, target, kind=kind)
            except Exception as exc:  # pragma: no cover
                self.log.warning(
                    f"[proactive_mind] 恢复暂停的节奏失败 {umo}/{kind}: {exc}"
                )
                continue
            job["next_at"] = timeutil.iso(actual)
            job["paused"] = None
            if kind == jobs_mod.KIND_DIALOGUE:
                session["next_wake_at"] = timeutil.iso(actual)
            resumed += 1
            self.log.info(
                f"[proactive_mind] {jobs_mod.KIND_LABELS.get(kind, kind)}节奏倒计时恢复："
                f"剩余 {remaining} 秒 → {timeutil.iso(actual)}"
            )
        return resumed

    async def _resume_paused_after_agent(self, umo: str, kind: str, delay: float) -> None:
        try:
            await asyncio.sleep(max(1.0, float(delay)))
        except asyncio.CancelledError:
            raise
        if self._resume_paused_rhythm(umo, by_kind=kind):
            with contextlib.suppress(Exception):
                await self.store.save()

    async def _restore_paused_rhythms(self) -> None:
        """插件重载/重启后，把之前暂停的倒计时按剩余秒数恢复。"""
        now = timeutil.now(self.scheduler.tz)
        changed = False
        for umo, session in (self.store.all_sessions() or {}).items():
            jobs = jobs_mod.ensure_jobs(session)
            for kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
                job = jobs.get(kind)
                if not isinstance(job, dict) or not isinstance(job.get("paused"), dict):
                    continue
                paused = job["paused"]
                if job.get("cancelled") or job.get("next_at"):
                    job["paused"] = None
                    changed = True
                    continue
                try:
                    remaining = max(1, int(paused.get("remaining_seconds") or 0))
                except (TypeError, ValueError):
                    remaining = 1
                target = now + timedelta(seconds=remaining)
                try:
                    actual = self.scheduler.set_wake(umo, target, kind=kind)
                except Exception as exc:  # pragma: no cover
                    self.log.warning(
                        f"[proactive_mind] 重启后恢复暂停节奏失败 {umo}/{kind}: {exc}"
                    )
                    continue
                job["next_at"] = timeutil.iso(actual)
                job["paused"] = None
                if kind == jobs_mod.KIND_DIALOGUE:
                    session["next_wake_at"] = timeutil.iso(actual)
                changed = True
                self.log.info(
                    f"[proactive_mind] 重启后恢复暂停的"
                    f"{jobs_mod.KIND_LABELS.get(kind, kind)}节奏：剩余 {remaining} 秒"
                    f" → {timeutil.iso(actual)}"
                )
        if changed:
            with contextlib.suppress(Exception):
                await self.store.save()

    @staticmethod
    def _brief_tool_args(args: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        try:
            for key, value in (args or {}).items():
                text = str(value)
                out[str(key)] = text[:100] + ("…" if len(text) > 100 else "")
                if len(out) >= 8:
                    break
        except Exception:
            pass
        return out

    @staticmethod
    def _tool_result_text(tool_result: Any) -> str:
        if tool_result is None:
            return ""
        if isinstance(tool_result, str):
            return tool_result
        parts: list[str] = []
        content = getattr(tool_result, "content", None)
        if isinstance(content, (list, tuple)):
            for item in content:
                text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
                if text:
                    parts.append(str(text))
        return "".join(parts)

    def _collect_tool_steps(self, event) -> list[dict[str, Any]]:
        try:
            raw = event.get_extra("pmind_tool_steps")
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        steps: list[dict[str, Any]] = []
        for item in raw[:20]:
            if not isinstance(item, dict) or not item.get("tool"):
                continue
            ok = item.get("ok")
            error = item.get("error")
            if ok is None:
                ok = False
                error = error or "工具执行未返回结果（可能超时/被中断）"
            steps.append(
                {
                    "tool": str(item.get("tool")),
                    "ok": bool(ok),
                    "error": str(error)[:300] if error else None,
                    "args": item.get("args") if isinstance(item.get("args"), dict) else {},
                    "result_preview": str(item.get("result_preview") or "")[:300],
                }
            )
        return steps

    def _schedule_user_trigger(
        self,
        umo: str,
        *,
        record_only: bool = False,
        next_at_hint: Any = None,
        main_reply_text: str = "",
        tool_steps: list[dict[str, Any]] | None = None,
    ) -> None:
        existing = self._debounce.get(umo)
        if existing is not None and not existing.done():
            existing.cancel()
        # 连发合并在 capture 钩子里做完了，这里只需要等回复送达再记账
        delay = float(max(0.0, self.settings.post_reply_delay_seconds))

        async def runner() -> None:
            try:
                await asyncio.sleep(delay)
                # 用户消息周期 = 对话节奏；主 Agent 刚回复过，视为"自己说了话"。
                # record_only=True：主 Agent 的回复就是本次 job 的执行体，插件不补话。
                await self.run_cycle(
                    umo,
                    kind=jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=record_only,
                    next_at_hint=next_at_hint,
                    main_reply_text=main_reply_text,
                    tool_steps=tool_steps,
                )
                self.store.session(umo)["agent_busy_at"] = None
                await self._save_state()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.error(f"[proactive_mind] 用户消息触发的判断失败: {exc}")

        self._debounce[umo] = asyncio.create_task(runner())

    async def _on_wake(
        self, umo: str, kind: str, temp_id: str | None, *, force: bool = False
    ) -> None:
        if not self.is_served(umo):
            self.log.info(f"[proactive_mind] 忽略非服务会话的唤醒：{umo}／{kind}")
            return
        if not await self.ensure_initialized():
            return
        fired_when = None
        if kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            _session0 = self.store.session(umo)
            _jobs0 = jobs_mod.ensure_jobs(_session0)
            fired_when = timeutil.from_iso((_jobs0.get(kind) or {}).get("next_at"))
        # 对话 / 临时 / 爱好：可交给主 Agent 走完整管线（含工具循环、人格、记忆、正则）
        if kind in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_TEMP, jobs_mod.KIND_HOBBY}:
            mode = {
                jobs_mod.KIND_DIALOGUE: self.settings.dialogue_execute,
                jobs_mod.KIND_TEMP: self.settings.temp_execute,
                jobs_mod.KIND_HOBBY: self.settings.hobby_execute,
            }[kind]
            if mode == "main_agent" and await self._deliver_wake(
                umo, kind, temp_id, force=force
            ):
                return
        if kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            if self._pause_other_rhythm(umo, kind, fired_when or timeutil.now(self.scheduler.tz)):
                with contextlib.suppress(Exception):
                    await self.store.save()
        trigger = {
            jobs_mod.KIND_HOBBY: "hobby_cron",
            jobs_mod.KIND_TEMP: "temp_cron",
        }.get(kind, "dialogue_cron")
        await self.run_cycle(umo, kind=kind, trigger=trigger, temp_id=temp_id)

    async def _grace_pad(self, umo: str, stamp: str) -> None:
        """等一段宽限期：如果这段时间里她一直没回复（没记账），才补垫一个保底时间。

        这样"她给了下次时间"时保底永远不会生效——它只在真的没回应时才出现。
        """
        grace = int(self.settings.provisional_grace_seconds)
        if grace <= 0:
            return
        try:
            await asyncio.sleep(grace)
        except asyncio.CancelledError:
            raise
        if self.engine is None:
            return
        session = self.store.session(umo)
        if session.get("wake_pending_at") != stamp:
            return  # 期间她已经回复/已经有新安排
        padded = await self.engine.provisional_schedule(umo, jobs_mod.KIND_DIALOGUE)
        if padded is not None:
            session["wake_pending_at"] = None
            self.log.info(
                f"[proactive_mind] 宽限期 {grace}s 内没有回复，已补垫保底时间 "
                f"{timeutil.human(padded)}"
            )
        self._resume_paused_rhythm(umo, by_kind=jobs_mod.KIND_DIALOGUE)
        await self.store.save()

    async def _grace_hobby(self, umo: str, stamp: str) -> None:
        """爱好轮没记账的兜底：宽限期后仍没排下一轮，就按爱好区间随机排一次。"""
        grace = int(self.settings.provisional_grace_seconds)
        if grace <= 0 or self.engine is None:
            return
        try:
            await asyncio.sleep(grace)
        except asyncio.CancelledError:
            raise
        session = self.store.session(umo)
        if session.get("hobby_pending_at") != stamp:
            return
        jobs = jobs_mod.ensure_jobs(session)
        if jobs["hobby"].get("next_at"):
            return
        trace = self.store.new_trace(umo, "hobby_grace", jobs_mod.KIND_HOBBY)
        trace["reason"] = "爱好轮宽限期内没有记账，插件按爱好区间兜底排下一轮"
        self.engine._schedule_hobby(
            umo,
            None,
            trace,
            now=timeutil.now(self.scheduler.tz),
            intent=jobs["hobby"].get("intent") or "",
        )
        session["hobby_pending_at"] = None
        trace["finished_at"] = timeutil.now_iso(self.scheduler.tz)
        self.store.add_trace(trace)
        self._resume_paused_rhythm(umo, by_kind=jobs_mod.KIND_HOBBY)
        with contextlib.suppress(Exception):
            await self.store.save()
        self.log.info(
            f"[proactive_mind] 爱好轮兜底排程 {umo} → {trace.get('next_wake_at')}"
        )

    def _build_wake_event(
        self, umo: str, message_session, message: str, wake_id: str, extras: dict[str, Any]
    ):
        """按当前 AstrBot 版本构造"到点到点唤醒事件"。

        AstrBot 4.30 起 strbot.core.cron.events.CronMessageEvent 被移除，
        改成 strbot.core.platform.agent_wakeup_event.AgentWakeupEvent；
        这里两条路径都兼容，避免升级后静默投递失败。
        """
        errors: list[str] = []
        # 新版本：AgentWakeupEvent（自己构造，才能带上我们的 extras）
        try:
            from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent

            platform = self.context.get_platform_inst(message_session.platform_id)
            if platform is None:
                raise RuntimeError(f"平台适配器 {message_session.platform_id!r} 不在线")
            # admin 与 member 差别很大：shell/python 这类工具只给 admin；
            # 由本插件代主人发起时按 synthetic_admin 决定身份（默认 admin）。
            role = "admin" if self.settings.synthetic_admin else "member"
            # source 必须是 plugin：AstrBot 4.30 对 source in ("cron","background_task")
            # 的唤醒会把 emit_output 置 False —— 回复就永远不投递（也没 after_message_sent）。
            event = AgentWakeupEvent(
                context=self.context,
                session=message_session,
                platform_meta=platform.meta(),
                prompt=message,
                source="plugin",
                source_id=PLUGIN_NAME,
                role=role,
            )
            for key, value in extras.items():
                event.set_extra(key, value)
            event.is_wake = True
            event.is_at_or_wake_command = True
            return event
        except Exception as exc:  # pragma: no cover - 版本差异
            errors.append(f"AgentWakeupEvent: {exc}")
        # 旧版本：CronMessageEvent
        try:
            from astrbot.core.cron.events import CronMessageEvent

            event = CronMessageEvent(
                context=self.context,
                session=message_session,
                message=message,
                extras=extras,
                message_type=message_session.message_type,
            )
            event.role = "admin" if self.settings.synthetic_admin else "member"
            event.is_wake = True
            event.is_at_or_wake_command = True
            return event
        except Exception as exc:  # pragma: no cover - 版本差异
            errors.append(f"CronMessageEvent: {exc}")
        raise RuntimeError("；".join(errors))

    def _bili_status_path(self) -> Path:
        return Path(self.data_dir) / "bili_auth.json"

    def bili_status(self) -> dict[str, Any]:
        """读最近一次 B 站登录检查结果（面板/提示词用）。"""
        with contextlib.suppress(Exception):
            return json.loads(self._bili_status_path().read_text(encoding="utf-8"))
        return {}

    async def _bili_auth_tick(self, *, auto_refresh: bool = True) -> dict[str, Any]:
        from .core import bili_auth

        status = await bili_auth.run_once(auto_refresh=auto_refresh)
        status["interval_hours"] = int(self.settings.bili_auth_interval_hours)
        with contextlib.suppress(Exception):
            self._bili_status_path().write_text(
                json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if status.get("ok"):
            if status.get("refreshed"):
                self.log.info("[proactive_mind] B站登录已自动续期并写回 video_storyboard 配置")
        else:
            self.log.warning(
                f"[proactive_mind] B站登录不可用：{status.get('error') or '未知原因'}（只影响视频清晰度）"
            )
        return status

    async def _bili_auth_loop(self) -> None:
        await asyncio.sleep(45)
        while True:
            if self.settings.bili_auth_enable:
                with contextlib.suppress(Exception):
                    await self._bili_auth_tick()
            await asyncio.sleep(max(1, int(self.settings.bili_auth_interval_hours)) * 3600)

    async def _postpone_blocked(
        self,
        umo: str,
        kind: str,
        temp_id: str | None,
        session: dict[str, Any],
        jobs: dict[str, Any],
        seconds: int,
    ) -> None:
        """被投递闸门拦下时，把这次作业顺延一小段，别让 next_at 卡在过去。"""
        target = timeutil.now(self.scheduler.tz) + timedelta(seconds=int(seconds))
        try:
            self.scheduler.set_wake(umo, target, kind=kind, temp_id=temp_id)
        except Exception as exc:  # pragma: no cover
            self.log.warning(f"[proactive_mind] 顺延失败 {umo}/{kind}: {exc}")
            return
        iso = timeutil.iso(target)
        if kind == jobs_mod.KIND_TEMP and temp_id:
            for item in jobs.get("temp") or []:
                if item.get("id") == temp_id:
                    item["next_at"] = iso
                    break
        else:
            jobs[kind]["next_at"] = iso
            jobs[kind]["paused"] = None
            if kind == jobs_mod.KIND_DIALOGUE:
                session["next_wake_at"] = iso
        await self.store.save()

    async def _deliver_wake(
        self, umo: str, kind: str, temp_id: str | None, *, force: bool = False
    ) -> bool:
        """把"到点了"投递给主 Agent：构造 CronMessageEvent 放进事件队列。

        主 Agent 走完整 agent 管线：人格、LivingMemory 记忆召回、工具循环、正则分段。
        """
        if not self.is_served(umo):
            self.log.info(f"[proactive_mind] 跳过投递：会话不在白名单 {umo}")
            return True
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        scheduled_when = None
        if kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            scheduled_when = timeutil.from_iso((jobs.get(kind) or {}).get("next_at"))
        topic = ""
        note = ""
        link_hint = ""
        now_delivery = timeutil.now(self.scheduler.tz)
        # 去重闸门：距离上一次投递不到 guard 秒 → 认为是保底/重复 job，直接吞掉
        guard = int(self.settings.delivery_guard_seconds)
        manual_at = timeutil.from_iso(session.get("manual_wake_at"))
        manual = manual_at is not None and (now_delivery - manual_at).total_seconds() <= 180
        last_delivery = timeutil.from_iso(session.get("last_delivery_at"))
        if guard > 0 and not force and not manual and last_delivery is not None:
            elapsed = (now_delivery - last_delivery).total_seconds()
            if 0 <= elapsed < guard:
                wait = max(60, int(guard))
                self.log.info(
                    f"[proactive_mind] 跳过本次唤醒：距上次投递仅 {int(elapsed)} 秒"
                    f"（<{guard}s，疑似保底/重复 job）→ 顺延 {wait} 秒后再投递"
                )
                # 关键：不能只 return —— 否则这次作业的 next_at 会永远停在过去（看起来像"中断"）
                await self._postpone_blocked(umo, kind, temp_id, session, jobs, wait)
                return True
        if kind == jobs_mod.KIND_DIALOGUE:
            # 她上一轮还在跑（比如 sd_generate 要 60-90 秒）：别插进去，
            # 顺延一小段再来，否则醒来时正处在工具循环中，脚本会把两轮搅在一起。
            busy_at = timeutil.from_iso(session.get("agent_busy_at"))
            if not force and busy_at is not None:
                busy_age = (now_delivery - busy_at).total_seconds()
                if 0 <= busy_age < 600:
                    self.log.info(
                        f"[proactive_mind] 跳过本次唤醒：她上一轮还在跑（{int(busy_age)} 秒前）"
                        f"→ 顺延 120 秒后再投递"
                    )
                    await self._postpone_blocked(umo, kind, temp_id, session, jobs, 120)
                    return True
            # 幂等：上一轮唤醒还没被处理完（pending 未清）时不再投递，
            # 否则会一次堆进多条唤醒事件，被管线依次执行、看起来像"连续提前说话"。
            pending_iso = session.get("wake_pending_at")
            pending_dt = timeutil.from_iso(pending_iso)
            if (
                not force
                and pending_dt is not None
                and (now_delivery - pending_dt).total_seconds() < 1800
            ):
                self.log.info(
                    f"[proactive_mind] 跳过投递：上一轮唤醒（{pending_iso}）还在处理中"
                )
                return True
            topic = str(jobs["dialogue"].get("topic") or "").strip()
            now = timeutil.now(self.scheduler.tz)
            existing = timeutil.from_iso(jobs["dialogue"].get("next_at"))
            has_future = existing is not None and existing > now + timedelta(seconds=60)
            if has_future and not force:
                # 已经有未来时间（她刚给过/已排好）：这次"到点"其实是旧的保底 job 迟到触发，
                # 直接吞掉，不再唤醒主 Agent —— 否则就会"提前说话"。
                self.log.info(
                    f"[proactive_mind] 跳过本次唤醒：已有未来时间 "
                    f"{timeutil.human(existing)}（疑似旧保底 job 迟到）"
                )
                return True
            # 关键：**投递时不再垫保底**。
            # 垫了就会变成一条独立 job，随机时间可能比她给的下次时间更早，造成"提前说话"。
            # 现在改成：到点即消费 → 记一个"等待回复"标记 → 由 grace 任务在真的没有回复时才补垫。
            jobs["dialogue"]["next_at"] = None
            jobs["dialogue"]["paused"] = None
            session["next_wake_at"] = None
            session["wake_pending_at"] = timeutil.iso(now)
            if self.engine is not None and self.settings.provisional_enabled:
                self._create_task(self._grace_pad(umo, session["wake_pending_at"]))
        elif kind == jobs_mod.KIND_HOBBY:
            if jobs["hobby"].get("cancelled"):
                self.log.info(f"[proactive_mind] 跳过爱好唤醒：作业已取消 {umo}")
                return True
            # 爱好轮到点即消费；本轮她结束时要靠 [[pmind_next:…]] 重新排下一轮
            topic = str(jobs["hobby"].get("intent") or "").strip()
            link_hint = topic
            jobs["hobby"]["next_at"] = None
            jobs["hobby"]["paused"] = None
            jobs["hobby"]["last_started_at"] = timeutil.now_iso(self.scheduler.tz)
            session["hobby_pending_at"] = timeutil.iso(now_delivery)
            session["next_wake_at"] = None
            # 她这轮如果彻底没出声（模型失败/空回复），宽限期后兜底排下一轮，避免断链
            if self.engine is not None:
                self._create_task(self._grace_hobby(umo, session["hobby_pending_at"]))
        else:
            item = jobs_mod.find_temp(jobs, temp_id or "") if temp_id else None
            if item is None and jobs["temp"]:
                item = jobs_mod.sort_temp(jobs)[0]
            if item:
                temp_id = str(item.get("id") or temp_id or "")
                note = str(item.get("note") or "")
        session["last_wake_at"] = timeutil.now_iso(self.scheduler.tz)

        last_user = timeutil.from_iso(session.get("last_user_message_at"))
        now = timeutil.now(self.scheduler.tz)
        if last_user is None:
            since = "很久"
        else:
            minutes = int((now - last_user).total_seconds() // 60)
            since = f"{minutes} 分钟前" if minutes < 120 else f"{minutes // 60} 小时前"

        import uuid

        wake_id = uuid.uuid4().hex
        session["last_wake_id"] = wake_id
        session["last_wake_recorded"] = False
        try:
            from astrbot.core.platform.message_session import MessageSession

            message_session = MessageSession.from_str(umo)
            label = {
                jobs_mod.KIND_DIALOGUE: "对话节奏",
                jobs_mod.KIND_HOBBY: "爱好",
            }.get(kind, "临时提醒")
            template = self.settings.wake_prompt or "[系统唤醒] 主动心智·{label}到点"
            # 目标视频：只有爱好轮（或明确指向爱好的临时提醒）才带，
            # 否则对话/普通临时提醒会被视频插件误当成"要解析视频"。
            hobby_job = jobs.get(jobs_mod.KIND_HOBBY, {}) or {}
            watch = _aligned_hobby_watch(jobs)
            if watch and watch != str(hobby_job.get("watch_url") or "").strip():
                self.log.info(f"[proactive_mind] 目标视频按 intent 对齐 → {watch}")
            if kind == jobs_mod.KIND_HOBBY:
                link = watch or _extract_video_link(f"{topic}\n{note}\n{link_hint}")
            elif kind == jobs_mod.KIND_TEMP and any(
                key in f"{note}" for key in ("爱好", "hobby", "分P", "看番", "run_now")
            ):
                link = watch
            else:
                link = ""
            part_hint = int(hobby_job.get("watch_part") or 0)
            if link and part_hint > 1 and "?p=" not in link:
                bv = _BV_RE.search(link)
                if bv:
                    link = f"https://www.bilibili.com/video/{bv.group(0)}/?p={part_hint}"
            # 一致性硬校验：消息里的 BV+P 必须和 intent 的一致，否则重排成同一个
            intent_link = _extract_video_link(str(hobby_job.get("intent") or ""))
            if link and intent_link and link != intent_link:
                link = intent_link
                self.log.info(f"[proactive_mind] 目标视频与 intent 不一致，改用 intent 的 → {link}")
            # 按模板渲染：{label}/{kind}/{note}/{link}；模板没写占位符就按老习惯追加
            fields = {
                "label": label,
                "kind": str(kind),
                "note": note or "",
                "link": link or "",
            }
            message = template
            for key, value in fields.items():
                message = message.replace("{" + key + "}", value)
            message = message.strip()
            if note and "{note}" not in template:
                message += f"｜备注：{note}"
            if link and "{link}" not in template:
                message += f"\n目标视频：{link}"
            extras = {
                self.PMIND_WAKE_EXTRA: {
                    "kind": kind,
                    "topic": topic,
                    "since": since,
                    "note": note,
                    "temp_id": temp_id or "",
                    "wake_id": wake_id,
                }
            }
            # 允许这轮唤醒进 LivingMemory 的会话库（只记她的正文，不记唤醒提示词）。
            # 需要配合 core/lm_patch.py 的 record-wake 补丁；没打补丁时这个 extra 无效。
            if self.settings.record_to_livingmemory:
                extras["lm_record_wake"] = True
            event = self._build_wake_event(umo, message_session, message, wake_id, extras)
        except Exception as exc:  # pragma: no cover
            self.log.error(f"[proactive_mind] 构造唤醒事件失败 {umo}/{kind}: {exc}")
            return False

        try:
            queue = self.context.get_event_queue()
            await queue.put(event)
        except Exception as exc:  # pragma: no cover
            self.log.error(f"[proactive_mind] 投递唤醒事件失败 {umo}/{kind}: {exc}")
            return False
        if kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            self._pause_other_rhythm(umo, kind, scheduled_when or now_delivery)
        session["last_delivery_at"] = timeutil.iso(now_delivery)
        session["manual_wake_at"] = None
        # 立刻落盘：否则插件重载时 store.load() 会把这次投递记录回滚成旧值
        with contextlib.suppress(Exception):
            await self.store.save()
        self.log.info(
            f"[proactive_mind] 已把{kind}到点事件交给主 Agent（{umo}，topic={topic[:20]!r}）"
        )
        return True

    # ------------------------------------------------------------------
    # 决策入口
    # ------------------------------------------------------------------
    async def run_cycle(
        self,
        umo: str,
        kind: str = jobs_mod.KIND_DIALOGUE,
        *,
        trigger: str | None = None,
        temp_id: str | None = None,
        bypass_limit: bool = False,
        spoke_before: bool = False,
        record_only: bool = False,
        next_at_hint: Any = None,
        main_reply_text: str = "",
        tool_steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        if self.engine is None:
            await self.ensure_initialized()
        if self.engine is None:
            self.log.warning("[proactive_mind] 决策引擎未就绪，跳过本次决策")
            return None
        trace = await self.engine.run(
            umo,
            kind,
            trigger=trigger,
            temp_id=temp_id,
            bypass_limit=bypass_limit,
            spoke_before=spoke_before,
            record_only=record_only,
            next_at_hint=next_at_hint,
            main_reply_text=main_reply_text,
            tool_steps=tool_steps,
        )
        if not record_only and kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            if self._resume_paused_rhythm(umo, by_kind=kind):
                with contextlib.suppress(Exception):
                    await self.store.save()
        self._last_state_save = 0.0
        return trace

    # ------------------------------------------------------------------
    # 手动操作（面板/命令共用）
    # ------------------------------------------------------------------
    async def set_job_time(
        self, umo: str, kind: str, when: str, *, intent: str | None = None
    ) -> dict[str, Any]:
        guard = self._session_error(umo)
        if guard is not None:
            return guard
        if not await self.ensure_initialized() or self.engine is None:
            return {"ok": False, "error": "not_ready"}
        tz = self.scheduler.tz
        now = timeutil.now(tz)
        parsed = timeutil.parse_wake_time(when, reference=now, tz=tz)
        if parsed is None:
            return {"ok": False, "error": f"时间无法解析：{when}"}
        if parsed <= now:
            return {"ok": False, "error": "时间必须晚于现在"}
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        if kind in (jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY):
            jobs[kind]["paused"] = None
        if kind == jobs_mod.KIND_DIALOGUE:
            jobs["dialogue"]["cancelled"] = False
            if intent:
                # 对话 job 的"下轮计划"就是 topic：让她能改写，不再只认回复里的标记
                jobs["dialogue"]["topic"] = str(intent)[:120]
                jobs["dialogue"]["topic_at"] = timeutil.iso(now)
                jobs["dialogue"]["topic_from"] = "tool"
            target = self.engine._schedule_dialogue(
                umo, timeutil.iso(parsed), {"errors": [], "warnings": []}, now=now, bypass_limit=True
            )
        elif kind == jobs_mod.KIND_HOBBY:
            jobs["hobby"]["cancelled"] = False
            target = self.engine._schedule_hobby(
                umo,
                timeutil.iso(parsed),
                {"errors": [], "warnings": []},
                now=now,
                intent=intent,
                bypass_limit=True,
            )
        else:
            item = await self.schedule_explicit(umo, parsed, intent or "面板新增的临时提醒", created_by="panel")
            target = timeutil.from_iso(item["next_at"]) if item else None
        if target is None:
            return {"ok": False, "error": "安排失败"}
        await self.store.save()
        return {"ok": True, "next_at": timeutil.iso(target), "human": timeutil.human(target)}

    async def set_temp_time(self, umo: str, temp_id: str, when: str) -> dict[str, Any]:
        """改某一条临时提醒的时间（每条 temp 各有一份时间）。"""
        guard = self._session_error(umo)
        if guard is not None:
            return guard
        if not await self.ensure_initialized():
            return {"ok": False, "error": "not_ready"}
        tz = self.scheduler.tz
        now = timeutil.now(tz)
        parsed = timeutil.parse_wake_time(when, reference=now, tz=tz)
        if parsed is None:
            return {"ok": False, "error": f"时间无法解析：{when}"}
        if parsed <= now:
            return {"ok": False, "error": "时间必须晚于现在"}
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        item = jobs_mod.find_temp(jobs, temp_id)
        if item is None:
            return {"ok": False, "error": "找不到这条临时提醒（可能已经触发）"}
        try:
            actual = self.scheduler.set_wake(
                umo, parsed, kind=jobs_mod.KIND_TEMP, temp_id=temp_id
            )
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": f"重建作业失败：{exc}"}
        item["next_at"] = timeutil.iso(actual)
        item["updated_at"] = timeutil.iso(now)
        await self.store.save()
        return {"ok": True, "temp_id": temp_id, "next_at": timeutil.iso(actual), "human": timeutil.human(actual)}

    async def resolve_short_link(self, url: str) -> str:
        """把 b23.tv 短链展开成真实链接（失败就原样返回）。"""
        url = (url or "").strip()
        if not url or "b23.tv" not in url:
            return url
        def _fetch() -> str:
            req = urllib.request.Request(
                url, method="GET", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                return str(resp.geturl() or url)
        try:
            return await asyncio.to_thread(_fetch)
        except Exception as exc:  # pragma: no cover
            self.log.warning(f"[proactive_mind] 短链展开失败 {url}: {exc}")
            return url

    async def prepare_watch_url(self, raw: str, part: int = 0) -> tuple[str, int, str]:
        """把用户/她自己给的链接整理成插件能认的形态：BV + ?p=N。"""
        raw = (raw or "").strip()
        if not raw:
            return "", 0, ""
        target = await self.resolve_short_link(raw)
        bv = _BV_RE.search(target or raw)
        page = max(0, int(part or 0)) or _extract_page_hint(raw) or _extract_page_hint(target)
        note = ""
        if not bv:
            return raw, 0, "没识别出 BV 号，已按原样保存"
        if part and page != part:
            page = part
        url = f"https://www.bilibili.com/video/{bv.group(0)}/"
        if page > 1:
            url += f"?p={page}"
            note = f"已定位到 P{page}"
        elif part == 0 and page == 0:
            note = "没写分P，默认 P1"
        if target != raw and "b23.tv" in raw:
            note = (note + "；" if note else "") + "短链已展开为 BV 链接"
        return url, page, note

    async def job_status(self, kind: str = "all", umo: str = "") -> dict[str, Any]:
        """给 pmind_status 工具用：把当前作业状态写成一段人话。"""
        if not await self.ensure_initialized():
            return {"ok": False, "error": "插件未就绪"}
        guard = self._session_error(umo)
        if guard is not None:
            return guard
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        wanted = [kind] if kind in {"dialogue", "hobby"} else list(jobs_mod.KINDS)
        lines: list[str] = []
        for name in wanted:
            data = jobs.get(name) or {}
            if name == jobs_mod.KIND_TEMP:
                items = jobs_mod.sort_temp(jobs)
                if not items:
                    continue
                lines.append(f"・临时提醒 {len(items)} 条：")
                for item in items[:5]:
                    when = timeutil.from_iso(item.get("next_at"))
                    lines.append(f"    - {timeutil.human(when)}｜{item.get('note') or ''}")
                continue
            when = timeutil.from_iso(data.get("next_at"))
            label = jobs_mod.KIND_LABELS.get(name, name)
            if data.get("cancelled"):
                lines.append(f"・{label}：已终止（不会自动排程）")
                continue
            if when is None:
                lines.append(f"・{label}：未安排（你下次说话 / 手动启动后会重排）")
            else:
                lines.append(f"・{label}：下次 {timeutil.human(when)}（{timeutil.iso(when)}）")
            intent = str(data.get("intent") or data.get("topic") or "").strip()
            if intent:
                lines.append(f"    下轮计划：{intent[:400]}")
            lines.append(
                f"    已跑 {int(data.get('runs') or 0)} 轮，排程 {int(data.get('scheduled') or 0)} 次"
            )
        if not lines:
            return {"ok": True, "text": "（当前没有作业）"}
        return {"ok": True, "text": "\n".join(lines)}

    async def advance_job(
        self, umo: str, kind: str, umo_override: str = "", lead_seconds: int = 2
    ) -> dict[str, Any]:
        """把某类作业的下次时间提前到现在——之后完全按"到点触发"走，不绕过任何闸门。"""
        if not await self.ensure_initialized():
            return {"ok": False, "error": "插件未就绪"}
        if kind not in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY}:
            return {"ok": False, "error": "kind 只能是 dialogue/hobby"}
        umo = umo or umo_override
        guard = self._session_error(umo)
        if guard is not None:
            return guard
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        if jobs[kind].get("cancelled"):
            return {"ok": False, "error": "作业已终止，请先重新启动"}
        target = timeutil.now(self.scheduler.tz) + timedelta(seconds=max(1, int(lead_seconds)))
        try:
            actual = self.scheduler.set_wake(umo, target, kind=kind)
        except Exception as exc:  # pragma: no cover
            self.log.error(f"[proactive_mind] 提前触发失败 {umo}/{kind}: {exc}")
            return {"ok": False, "error": f"排程失败：{exc}"}
        jobs[kind]["next_at"] = timeutil.iso(actual)
        jobs[kind]["paused"] = None
        if kind == jobs_mod.KIND_DIALOGUE:
            session["next_wake_at"] = timeutil.iso(actual)
        session["manual_wake_at"] = timeutil.iso(timeutil.now(self.scheduler.tz))
        await self.store.save()
        label = jobs_mod.KIND_LABELS.get(kind, kind)
        self.log.info(
            f"[proactive_mind] 面板提前触发 {umo}/{kind} → {timeutil.human(actual)}（到点后按正常流程投递）"
        )
        return {
            "ok": True,
            "next_at": timeutil.iso(actual),
            "human": timeutil.human(actual),
            "text": f"已把{label}的下次时间提前到 {timeutil.human(actual)}，2 秒后按正常到点流程触发。",
        }

    async def run_job_now(self, kind: str = jobs_mod.KIND_HOBBY, umo: str = "") -> dict[str, Any]:
        """给 pmind_run_now 工具 / 面板用：马上排一次到点事件（10 分钟节流）。"""
        if not await self.ensure_initialized():
            return {"ok": False, "error": "插件未就绪", "text": "error: 插件未就绪"}
        if kind not in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY}:
            return {"ok": False, "error": "kind 只能是 dialogue/hobby", "text": "error: kind 只能是 dialogue/hobby"}
        guard = self._session_error(umo)
        if guard is not None:
            return {**guard, "text": f"error: {guard['error']}"}
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        if jobs[kind].get("cancelled"):
            return {
                "ok": False,
                "error": "作业已终止",
                "text": f"error: {jobs_mod.KIND_LABELS.get(kind, kind)}已终止，请先重新启动",
            }
        now = timeutil.now(self.scheduler.tz)
        last = timeutil.from_iso(session.get("last_run_now_at"))
        if last is not None and (now - last).total_seconds() < 600:
            wait = int(600 - (now - last).total_seconds())
            return {
                "ok": False,
                "error": "too_soon",
                "text": f"error: 刚跑过，{wait} 秒后再试（10 分钟节流）",
            }
        target = now + timedelta(seconds=5)
        try:
            actual = self.scheduler.set_wake(umo, target, kind=kind)
        except Exception as exc:  # pragma: no cover
            self.log.error(f"[proactive_mind] 立即跑一次失败 {umo}/{kind}: {exc}")
            return {"ok": False, "error": str(exc), "text": f"error: 排程失败：{exc}"}
        jobs[kind]["next_at"] = timeutil.iso(actual)
        jobs[kind]["paused"] = None
        if kind == jobs_mod.KIND_DIALOGUE:
            session["next_wake_at"] = timeutil.iso(actual)
        session["last_run_now_at"] = timeutil.iso(now)
        session["manual_wake_at"] = timeutil.iso(now)
        await self.store.save()
        label = jobs_mod.KIND_LABELS.get(kind, kind)
        self.log.info(f"[proactive_mind] 立即跑一次 {umo}/{kind} → {timeutil.iso(actual)}")
        return {
            "ok": True,
            "next_at": timeutil.iso(actual),
            "text": f"已排定：{label} 5 秒后立刻跑一次（本轮结束后触发）。",
        }
    async def cancel_job(
        self,
        umo: str,
        kind: str | None,
        temp_id: str | None = None,
        *,
        once: bool = False,
    ) -> dict[str, Any]:
        """终止 / 仅取消本次。

        - ``once=False``（默认）：**终止**，``cancelled=True``，直到手动重新启用
        - ``once=True``：只取消这一次排程（清 next_at 与话题），作业保持可用，
          用户下次发言时会自动重新排下一轮
        """
        if not await self.ensure_initialized():
            return {"ok": False, "error": "not_ready"}
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        if kind is None:
            self.scheduler.cancel(umo, kind=None)
            if not once:
                jobs["dialogue"]["cancelled"] = True
                jobs["hobby"]["cancelled"] = True
            jobs["dialogue"]["next_at"] = None
            jobs["hobby"]["next_at"] = None
            jobs["dialogue"]["paused"] = None
            jobs["hobby"]["paused"] = None
            if once:
                jobs["dialogue"]["topic"] = None
                jobs["dialogue"]["topic_at"] = None
                jobs["dialogue"]["topic_from"] = None
            jobs["temp"] = []
            session["next_wake_at"] = None
        elif kind == jobs_mod.KIND_TEMP:
            self.scheduler.cancel(umo, kind=jobs_mod.KIND_TEMP, temp_id=temp_id)
            jobs["temp"] = [
                item
                for item in jobs["temp"]
                if not (temp_id is None or item.get("id") == temp_id)
            ]
        else:
            self.scheduler.cancel(umo, kind=kind)
            if not once:
                jobs[kind]["cancelled"] = True
            jobs[kind]["next_at"] = None
            jobs[kind]["paused"] = None
            if once:
                # 只取消本次：话题一起清掉，免得视图里挂着过期话题
                jobs[kind]["topic"] = None
                jobs[kind]["topic_at"] = None
                jobs[kind]["topic_from"] = None
            if kind == jobs_mod.KIND_DIALOGUE:
                session["next_wake_at"] = None
        session["last_error"] = "skipped_once_by_user" if once else "cancelled_by_user"
        await self.store.save()
        return {"ok": True, "once": once}

    async def resume_job(self, umo: str, kind: str) -> dict[str, Any]:
        """重新启用被终止的作业（对话按用户消息节奏，爱好按爱好区间随机排一次）。"""
        guard = self._session_error(umo)
        if guard is not None:
            return guard
        if not await self.ensure_initialized() or self.engine is None:
            return {"ok": False, "error": "not_ready"}
        if kind not in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY}:
            return {"ok": False, "error": "kind 只能是 dialogue/hobby"}
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        jobs[kind]["cancelled"] = False
        jobs[kind]["paused"] = None
        session["last_error"] = None
        trace = self.store.new_trace(umo, "resume", kind)
        trace["reason"] = "用户在面板重新启用了作业"
        now = timeutil.now(self.scheduler.tz)
        if kind == jobs_mod.KIND_DIALOGUE:
            self.engine._schedule_dialogue(
                umo, None, trace, now=now, bypass_limit=True
            )
        else:
            self.engine._schedule_hobby(
                umo, None, trace, now=now, intent=jobs["hobby"].get("intent") or "",
                bypass_limit=True,
            )
        trace["finished_at"] = timeutil.now_iso(self.scheduler.tz)
        self.store.add_trace(trace)
        await self.store.save()
        return {
            "ok": True,
            "kind": kind,
            "next_at": jobs[kind].get("next_at"),
            "human": timeutil.human(timeutil.from_iso(jobs[kind].get("next_at"))),
        }

    # ------------------------------------------------------------------
    # 配置保存
    # ------------------------------------------------------------------
    async def save_settings(self) -> bool:
        saver = getattr(self.config, "save_config_async", None)
        try:
            if callable(saver):
                await saver()
                return True
            sync_saver = getattr(self.config, "save_config", None)
            if callable(sync_saver):
                await asyncio.to_thread(sync_saver)
                return True
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"[proactive_mind] 保存插件配置失败: {exc}")
        return False

    async def _save_state(self) -> None:
        import time as _time

        now = _time.monotonic()
        if now - self._last_state_save < 1.5:
            return
        self._last_state_save = now
        with contextlib.suppress(Exception):
            await self.store.save()

    # ------------------------------------------------------------------
    # 管理命令
    # ------------------------------------------------------------------
    @filter.command_group("mind")
    def mind(self):
        """主动心智管理命令组。"""
        pass

    @permission_type(PermissionType.ADMIN)
    @mind.command("status")
    async def mind_status(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看三类作业与本次决策概况。"""
        if not await self.ensure_initialized():
            yield event.plain_result("主动心智还没初始化完成，稍后再试。")
            return
        umo = event.unified_msg_origin
        session = self.store.session(umo)
        jobs = jobs_mod.ensure_jobs(session)
        now = timeutil.now(self.scheduler.tz)

        def line(kind: str) -> str:
            data = jobs.get(kind) or {}
            if kind == jobs_mod.KIND_TEMP:
                items = jobs_mod.sort_temp(jobs)
                if not items:
                    return "临时：无"
                return "临时：" + "、".join(
                    f"{timeutil.human(timeutil.from_iso(i.get('next_at')))}「{(i.get('note') or '')[:12]}」"
                    for i in items[:3]
                )
            when = timeutil.from_iso(data.get("next_at")) if data.get("next_at") else None
            state = "已取消" if data.get("cancelled") else (timeutil.human(when) if when else "未安排")
            return f"{jobs_mod.KIND_LABELS[kind]}：{state}"

        cap = self.settings.max_consecutive_wakes
        cap_text = "无限" if cap == -1 else f"{cap} 次"
        lines = [
            "【主动心智】",
            f"启用：{'是' if self.settings.enabled else '否'}　版本：{self.version}",
            f"流水：{self.settings.flow_source}（对话 {self.settings.flow_message_count} 条）"
            f"　爱好：记忆 {self.settings.hobby_memory_count} 条 + 流水 {self.settings.hobby_flow_count} 条",
            line(jobs_mod.KIND_DIALOGUE),
            line(jobs_mod.KIND_HOBBY),
            line(jobs_mod.KIND_TEMP),
            f"连续触发：{int(session.get('silent_wake_count') or 0)} / 上限 {cap_text}",
            f"记忆写入：{self.settings.memory_mode}　延后：{self.settings.wake_delay_minutes} 分钟",
        ]
        if jobs["hobby"].get("intent"):
            lines.append(f"爱好下轮计划：{str(jobs['hobby']['intent'])[:120]}")
        last_trace = self.store.traces(1)
        if last_trace:
            trace = last_trace[0]
            stats = trace.get("context_stats") or {}
            lines.append(
                f"上次决策：{trace.get('kind')}/{trace.get('trigger')} "
                f"act={trace.get('act')} 请求{stats.get('requests', '?')}次"
                f"（人格{stats.get('persona_units', '?')}/流水{stats.get('flow_units', '?')}）"
            )
        yield event.plain_result("\n".join(lines))

    @permission_type(PermissionType.ADMIN)
    @mind.command("dialogue")
    async def mind_dialogue(
        self, event: AstrMessageEvent, when: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        """设置对话节奏的下次时间：/mind dialogue +30m。"""
        if not when:
            yield event.plain_result("用法：/mind dialogue +30m")
            return
        result = await self.set_job_time(event.unified_msg_origin, jobs_mod.KIND_DIALOGUE, when)
        yield event.plain_result(
            f"对话节奏已设为：{result.get('human')}" if result.get("ok") else f"设置失败：{result.get('error')}"
        )

    @permission_type(PermissionType.ADMIN)
    @mind.command("hobby")
    async def mind_hobby(
        self, event: AstrMessageEvent, when: str = "", intent: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        """设置爱好节奏与（可选）下轮计划：/mind hobby +3h 去翻翻收藏夹。"""
        if not when:
            yield event.plain_result("用法：/mind hobby +3h [下轮想做什么]")
            return
        result = await self.set_job_time(
            event.unified_msg_origin, jobs_mod.KIND_HOBBY, when, intent=intent or None
        )
        yield event.plain_result(
            f"爱好节奏已设为：{result.get('human')}" if result.get("ok") else f"设置失败：{result.get('error')}"
        )

    @permission_type(PermissionType.ADMIN)
    @mind.command("temp")
    async def mind_temp(
        self, event: AstrMessageEvent, when: str = "", note: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        """新增临时提醒：/mind temp +10m 提醒他喝水。"""
        if not when:
            yield event.plain_result("用法：/mind temp +10m 提醒内容")
            return
        umo = event.unified_msg_origin
        tz = self.scheduler.tz
        parsed = timeutil.parse_wake_time(when, reference=timeutil.now(tz), tz=tz)
        if parsed is None:
            yield event.plain_result("时间格式无法解析。")
            return
        item = await self.schedule_explicit(umo, parsed, note or "临时提醒", created_by="command")
        if not item:
            yield event.plain_result("创建失败（可能已达临时作业上限）。")
            return
        await self.store.save()
        yield event.plain_result(f"已加临时提醒：{timeutil.human(timeutil.from_iso(item['next_at']))}")

    @permission_type(PermissionType.ADMIN)
    @mind.command("cancel")
    async def mind_cancel(
        self, event: AstrMessageEvent, target: str = "all"
    ) -> AsyncGenerator[MessageEventResult, None]:
        """取消：/mind cancel [dialogue|hobby|temp|temp:<id>|all]。"""
        umo = event.unified_msg_origin
        target = (target or "all").strip().lower()
        if target in {"all", ""}:
            await self.cancel_job(umo, None)
            yield event.plain_result("已取消该会话的全部作业（对话/爱好/临时）。")
            return
        if target.startswith("temp"):
            temp_id = target.split(":", 1)[1] if ":" in target else None
            await self.cancel_job(umo, jobs_mod.KIND_TEMP, temp_id)
            yield event.plain_result("已取消临时提醒。")
            return
        if target in {jobs_mod.KIND_DIALOGUE, jobs_mod.KIND_HOBBY}:
            await self.cancel_job(umo, target)
            yield event.plain_result(f"已取消{jobs_mod.KIND_LABELS[target]}节奏。")
            return
        yield event.plain_result("用法：/mind cancel [dialogue|hobby|temp[:id]|all]")

    @permission_type(PermissionType.ADMIN)
    @mind.command("run")
    async def mind_run(
        self, event: AstrMessageEvent, kind: str = "dialogue"
    ) -> AsyncGenerator[MessageEventResult, None]:
        """立刻跑一次：/mind run [dialogue|hobby|temp]。"""
        kind = (kind or "dialogue").strip().lower()
        if kind not in jobs_mod.KINDS:
            yield event.plain_result("用法：/mind run [dialogue|hobby|temp]")
            return
        umo = event.unified_msg_origin
        yield event.plain_result(f"开始跑一次{kind}周期，结果会写进轨迹与记忆。")
        self._create_task(self.run_cycle(umo, kind=kind, trigger="manual", bypass_limit=True))

    @permission_type(PermissionType.ADMIN)
    @mind.command("count")
    async def mind_count(
        self, event: AstrMessageEvent, action: str = "show"
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看或清零连续触发计数：/mind count reset。"""
        umo = event.unified_msg_origin
        if action.strip().lower() in {"reset", "清零", "clear"}:
            self.store.set(umo, silent_wake_count=0, last_error=None)
            await self.store.save()
            yield event.plain_result("连续触发计数已清零。")
            return
        yield event.plain_result(
            f"当前连续触发次数：{int(self.store.session(umo).get('silent_wake_count') or 0)}"
        )

    @permission_type(PermissionType.ADMIN)
    @mind.command("tools")
    async def mind_tools(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """列出模型可选的工具。"""
        from .core import toolbox

        catalog = toolbox.build_catalog(self.context, self.settings, self.log)
        hobby_catalog = toolbox.build_catalog(
            self.context, self.settings, self.log, allowed=self.settings.hobby_tool_whitelist
        )
        names = "\n".join(f"- {item['name']}" for item in catalog)
        hobby_names = "、".join(item["name"] for item in hobby_catalog) or "（空）"
        yield event.plain_result(
            f"对话/临时可用工具（{len(catalog)}）：\n{names}\n\n爱好轮工具：{hobby_names}"
        )

    @permission_type(PermissionType.ADMIN)
    @mind.command("on")
    async def mind_on(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """启用主动心智。"""
        self.settings.update({"basic.enabled": True})
        await self.save_settings()
        await self.ensure_initialized()
        yield event.plain_result("主动心智已启用。")

    @permission_type(PermissionType.ADMIN)
    @mind.command("off")
    async def mind_off(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """停用主动心智。"""
        self.settings.update({"basic.enabled": False})
        await self.save_settings()
        for umo in list(self._debounce):
            task = self._debounce.get(umo)
            if task is not None and not task.done():
                task.cancel()
        await self.cancel_job(event.unified_msg_origin, None)
        yield event.plain_result("主动心智已停用，全部作业已取消。")

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------
    async def terminate(self) -> None:
        self.log.info("[proactive_mind] 正在停止主动心智...")
        for task in list(self._debounce.values()):
            if not task.done():
                task.cancel()
        self._debounce.clear()
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        with contextlib.suppress(Exception):
            await self.scheduler.shutdown()
        with contextlib.suppress(Exception):
            await self.store.save()
        self.log.info("[proactive_mind] 主动心智已停止。")