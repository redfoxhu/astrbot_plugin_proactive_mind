"""连发聚合（原 debounce）：把用户连发的文字/图片合成一条事件，只触发一次判断。

为什么放在 proactive_mind 而不是单开插件
----------------------------------------
它会**吞掉**原始消息再合成一条新事件送回队列，属于"消息入口"行为，与主动心智的
"用户消息 → 对话节奏记账"是同一条链路；分两个插件容易互相踩（之前就踩过：
独立插件用 ``is_wake`` 过滤，结果把私聊消息全挡了）。

关键点
------
* 私聊消息 ``event.is_wake`` 本来就是 True（WakingStage 给私聊置位），
  所以**不能**用它判断"是不是合成唤醒"；只按 ``AgentWakeupEvent`` 和
  ``raw_message["aggregated"]`` 标记区分；
* 窗口分开：纯文字用 ``text_window_seconds``，含图片用 ``image_window_seconds``；
* ``max_wait_seconds`` 兜底，避免用户一直发导致永远不回；
* 合成事件再进 pipeline 时要放行，否则会被自己再吞一次（死循环）。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.message.components import Image, Plain
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage

LOGGER_PREFIX = "[proactive_mind][aggregate]"


@dataclass
class _Bucket:
    platform_id: str
    session_id: str
    self_id: str
    type: Any
    group: Any
    sender: Any
    texts: list[str] = field(default_factory=list)
    images: list[Any] = field(default_factory=list)
    first_at: float = 0.0
    last_at: float = 0.0
    task: asyncio.Task | None = None

    def has_image(self) -> bool:
        return bool(self.images)


class AggregateMixin:
    """给 ProactiveMindPlugin 用的连发聚合实现（mixin，避免 main.py 继续膨胀）。"""

    # 由主类提供
    settings: Any
    log: Any

    def _agg_init(self) -> None:
        self._agg_buckets: dict[str, _Bucket] = {}

    # ------------------------------------------------------------------
    # 钩子
    # ------------------------------------------------------------------
    async def aggregate_user_messages(self, event: AstrMessageEvent) -> None:
        """拦截用户连发：缓冲 + 吞掉 + 到点合成一条事件。"""
        with contextlib.suppress(Exception):
            await self._agg_capture(event)

    async def _agg_capture(self, event: AstrMessageEvent) -> None:
        if not getattr(self.settings, "aggregate_enabled", True):
            return
        if isinstance(event, AgentWakeupEvent):
            return  # 我们自己投递的唤醒，不管
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return
        raw = getattr(message_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("aggregated"):
            return  # 合成事件放行
        if str(getattr(message_obj, "message_id", "") or "").startswith("agg-"):
            return
        with contextlib.suppress(Exception):
            if str(event.get_extra("proactive_mind") or ""):
                return

        sender_id = ""
        with contextlib.suppress(Exception):
            sender_id = str(event.get_sender_id() or "")
        with contextlib.suppress(Exception):
            if sender_id and sender_id == str(event.get_self_id() or ""):
                return  # 机器人自己发的

        text = str(getattr(event, "message_str", "") or "").strip()
        if text.startswith("/"):
            return  # 命令不聚合，免得延迟后失效
        images = [
            comp
            for comp in (getattr(message_obj, "message", None) or [])
            if isinstance(comp, Image)
        ]
        if not text and not images:
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return

        now = time.monotonic()
        bucket = self._agg_buckets.get(umo)
        if bucket is None:
            platform_id = ""
            with contextlib.suppress(Exception):
                platform_id = str(event.get_platform_id() or "")
            bucket = _Bucket(
                platform_id=platform_id,
                session_id=str(getattr(event, "session_id", "") or ""),
                self_id=str(getattr(message_obj, "self_id", "") or ""),
                type=getattr(message_obj, "type", None),
                group=getattr(message_obj, "group", None),
                sender=getattr(message_obj, "sender", None),
                first_at=now,
            )
            self._agg_buckets[umo] = bucket
        if text:
            bucket.texts.append(text)
        bucket.images.extend(images)
        bucket.last_at = now

        # 吞掉这条：别让它自己触发一轮回复
        with contextlib.suppress(Exception):
            event.stop_event()

        if bucket.task is not None and not bucket.task.done():
            bucket.task.cancel()
        bucket.task = asyncio.create_task(self._agg_flush_later(umo))
        self.log.debug(
            f"{LOGGER_PREFIX} 已缓存 {len(bucket.texts)} 条文本 / {len(bucket.images)} 张图（{umo}）"
        )

    # ------------------------------------------------------------------
    # 计时与提交
    # ------------------------------------------------------------------
    async def _agg_flush_later(self, umo: str) -> None:
        try:
            while True:
                bucket = self._agg_buckets.get(umo)
                if bucket is None:
                    return
                window = (
                    self.settings.image_window_seconds
                    if bucket.has_image()
                    else self.settings.text_window_seconds
                )
                deadline = bucket.last_at + window
                hard = bucket.first_at + self.settings.max_wait_seconds
                wait = min(deadline, hard) - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                    bucket = self._agg_buckets.get(umo)
                    if bucket is None:
                        return
                    window = (
                        self.settings.image_window_seconds
                        if bucket.has_image()
                        else self.settings.text_window_seconds
                    )
                    if time.monotonic() < min(
                        bucket.last_at + window,
                        bucket.first_at + self.settings.max_wait_seconds,
                    ):
                        continue  # 窗口内又来消息了，重新计时
                await self._agg_flush(umo)
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover
            self.log.error(f"{LOGGER_PREFIX} 聚合计时失败: {exc}")

    async def _agg_flush(self, umo: str) -> None:
        bucket = self._agg_buckets.pop(umo, None)
        if bucket is None:
            return
        text = "\n".join(piece for piece in bucket.texts if piece).strip()
        chain: list[Any] = [*bucket.images]
        if text:
            chain.append(Plain(text))
        if not chain:
            return

        message = AstrBotMessage()
        message.type = bucket.type
        message.self_id = bucket.self_id
        message.session_id = bucket.session_id
        message.message_id = f"agg-{uuid.uuid4().hex[:12]}"
        message.group = bucket.group
        message.sender = bucket.sender
        message.message = chain
        message.message_str = text
        message.raw_message = {"aggregated": True, "texts": bucket.texts}

        try:
            platform = self.context.get_platform_inst(bucket.platform_id)
        except Exception as exc:  # pragma: no cover
            self.log.error(f"{LOGGER_PREFIX} 拿不到平台实例 {bucket.platform_id}: {exc}")
            return
        if platform is None:
            self.log.error(f"{LOGGER_PREFIX} 平台实例不存在：{bucket.platform_id}")
            return
        try:
            event = platform.create_event(message)
            platform.commit_event(event)
            self.log.info(
                f"{LOGGER_PREFIX} 合并 {len(bucket.texts)} 条文本 + {len(bucket.images)} 张图"
                f" → 提交一条事件（{umo}）"
            )
        except Exception as exc:  # pragma: no cover
            self.log.error(f"{LOGGER_PREFIX} 提交合并事件失败: {exc}")

    async def _agg_shutdown(self) -> None:
        for bucket in list(self._agg_buckets.values()):
            if bucket.task is not None:
                bucket.task.cancel()
        self._agg_buckets.clear()
