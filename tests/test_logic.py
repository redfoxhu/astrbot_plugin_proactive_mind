"""主动心智 v0.4 单元测试。

覆盖：时间/配置/状态迁移/三类作业/流水/记忆/上下文唯一性/决策流水线/调度/面板辅助。

运行：
    cd <plugin_dir>
    python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
# core/* 现在统一从 astrbot.api 取日志器，跑测试时需要 AstrBot 本体可导入。
# 实例目录结构：<instance>/core/astrbot，这里按需把它加进 sys.path；
# 找不到（例如市场版独立仓库）就跳过需要 astrbot 的用例。
import os  # noqa: E402

_ASTRBOT_CORE = os.environ.get("ASTRBOT_CORE", "")
if not _ASTRBOT_CORE:
    _candidate = PLUGIN_ROOT.parents[2] if len(PLUGIN_ROOT.parents) > 2 else None
    if _candidate is not None and (_candidate / "astrbot").is_dir():
        _ASTRBOT_CORE = str(_candidate)
if _ASTRBOT_CORE and _ASTRBOT_CORE not in sys.path:
    sys.path.insert(0, _ASTRBOT_CORE)

HAS_ASTRBOT = True
try:
    import astrbot  # noqa: F401
except Exception:  # pragma: no cover - 市场版独立仓库场景
    HAS_ASTRBOT = False

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core import context as ctx_mod  # noqa: E402
from core import decide as decide_mod  # noqa: E402
from core import delivery, echo, flow, jobs as jobs_mod, llm, memory, memorydb, timeutil  # noqa: E402
from core.settings import Settings  # noqa: E402
from core.state import StateStore  # noqa: E402

TZ = timezone(timedelta(hours=8))
UMO = "aiocqhttp:FriendMessage:1"


def make_settings(**overrides) -> Settings:
    cfg: dict = {}
    for key, value in overrides.items():
        if "." not in key:
            raise ValueError(f"配置键需要用 section.key 形式：{key}")
        section, name = key.split(".", 1)
        cfg.setdefault(section, {})[name] = value
    return Settings(cfg)


# ----------------------------------------------------------------------
# 时间
# ----------------------------------------------------------------------
class TimeutilTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 11, 18, 12, 0, tzinfo=TZ)

    def test_long_marker_is_parsed(self) -> None:
        """标记内容超过 64 字也要能解析（模型爱写长话题）。"""
        long_topic = "接着从收藏夹列表里点开子收藏夹，挑两个有料的原图看标题、用真正看懂B站视频解析，截图发给主人并锐评，别再忘标记"
        text = f"正文一句话。\n\n[[pmind_next:2026-11-20 22:10|{long_topic}]]"
        cleaned, value = timeutil.strip_next_marker(text)
        self.assertIsNotNone(value)
        self.assertNotIn("pmind_next", cleaned)
        hint, topic = timeutil.split_marker(value)
        self.assertEqual(hint, "2026-11-20 22:10")
        self.assertEqual(topic, long_topic)
        self.assertGreater(len(value), 64)

    def test_parse_compound_offsets(self) -> None:
        """模型常写 +2h30m / +2小时30分：必须能解析成 +150 分钟。"""
        now = timeutil.now(TZ)
        for raw in ("+2h30m", "2h30m", "+2小时30分", "+150m", "+2.5h"):
            self.assertIsNotNone(timeutil.parse_wake_time(raw, reference=now, tz=TZ), raw)
        minutes = (
            timeutil.parse_wake_time("+2h30m", reference=now, tz=TZ) - now
        ).total_seconds() / 60
        self.assertAlmostEqual(minutes, 150, delta=1)
        minutes2 = (
            timeutil.parse_wake_time("+1h45", reference=now, tz=TZ) - now
        ).total_seconds() / 60
        self.assertAlmostEqual(minutes2, 105, delta=1)

    def test_parse_variants(self) -> None:
        self.assertEqual(
            timeutil.parse_wake_time("+90m", reference=self.now, tz=TZ),
            self.now + timedelta(minutes=90),
        )
        self.assertEqual(
            timeutil.parse_wake_time("2h", reference=self.now, tz=TZ),
            self.now + timedelta(hours=2),
        )
        parsed = timeutil.parse_wake_time("2026-11-18T20:30:00+08:00", reference=self.now, tz=TZ)
        self.assertEqual(parsed.hour, 20)
        self.assertIsNone(timeutil.parse_wake_time("随便吧", reference=self.now, tz=TZ))

    def test_clamp(self) -> None:
        early = timeutil.clamp_wake(
            self.now + timedelta(seconds=1),
            reference=self.now,
            min_minutes=5,
            max_minutes=60,
            default_minutes=30,
        )
        self.assertEqual(early, self.now + timedelta(minutes=5))
        missing = timeutil.clamp_wake(
            None, reference=self.now, min_minutes=5, max_minutes=60, default_minutes=30
        )
        self.assertEqual(missing, self.now + timedelta(minutes=30))

    def test_explicit_target(self) -> None:
        target = timeutil.explicit_target(
            self.now + timedelta(minutes=2), now=self.now, max_minutes=1440
        )
        self.assertEqual(target, self.now + timedelta(minutes=2))
        self.assertEqual(
            timeutil.explicit_target(
                self.now + timedelta(minutes=2), now=self.now, max_minutes=1440, delay_minutes=3
            ),
            self.now + timedelta(minutes=5),
        )
        self.assertIsNone(timeutil.explicit_target(None, now=self.now, max_minutes=60))


# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------
    def test_align_hobby_watch_with_intent(self) -> None:
        """投递前：watch_url 必须和 intent 里的 BV+P 一致，否则按 intent 纠正。"""
        import re as _re
        from pathlib import Path as _P

        src = (_P(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
        start = src.index("def _aligned_hobby_watch")
        end = src.index("def _sync_watch_from_plan")
        import sys as _sys

        _sys.path.insert(0, str(_P(__file__).resolve().parent.parent))
        from core import links as _links

        ns = {"re": _re, "Any": object, "links": _links}
        # 需要 links 与两个解析函数：把相关片段一起执行
        start_bv = src.index("_BV_RE = ")
        end_plan = src.index("class ProactiveMindPlugin")
        exec(src[start_bv:end_plan], ns)  # noqa: S102
        aligned = ns["_aligned_hobby_watch"]
        jobs = {
            "hobby": {
                "intent": "跑 SG04-P1：https://www.bilibili.com/video/BV1wM4m117iP?p=1",
                "watch_url": "https://www.bilibili.com/video/BV1UZ421T7XV/?p=3",
                "watch_part": 3,
            }
        }
        got = aligned(jobs)
        # P1 不写 ?p=1（和 links.compose 的规范一致），视频插件默认就取第 1 个 P
        self.assertEqual(got, "https://www.bilibili.com/video/BV1wM4m117iP/")
        self.assertEqual(jobs["hobby"]["watch_url"], got)
        self.assertEqual(jobs["hobby"]["watch_part"], 1)
        self.assertEqual(jobs["hobby"]["watch_from"], "intent")
        # intent 没写视频时，保留原 watch_url
        jobs2 = {"hobby": {"intent": "只查台账", "watch_url": "https://www.bilibili.com/video/BV1wM4m117iP/?p=2"}}
        self.assertEqual(aligned(jobs2), "https://www.bilibili.com/video/BV1wM4m117iP/?p=2")

    def test_extract_video_link(self) -> None:
        """从文字里抠 BV / 分P / b23，供唤醒消息带链接触发视频插件。"""
        from core import links

        self.assertEqual(links.extract_video_link("看 BV14x4y1s7v7 这集"), "https://www.bilibili.com/video/BV14x4y1s7v7/")
        self.assertEqual(
            links.extract_video_link("看 BV14x4y1s7v7 的 P3"),
            "https://www.bilibili.com/video/BV14x4y1s7v7/?p=3",
        )
        self.assertEqual(
            links.extract_video_link("BV14x4y1s7v7 第3个P"),
            "https://www.bilibili.com/video/BV14x4y1s7v7/?p=3",
        )
        self.assertEqual(
            links.extract_video_link("BV14x4y1s7v7?p=4"),
            "https://www.bilibili.com/video/BV14x4y1s7v7/?p=4",
        )
        self.assertEqual(links.extract_video_link("没有链接"), "")
        self.assertEqual(links.extract_video_link("https://b23.tv/abc123"), "https://b23.tv/abc123")

    def test_tools_helper_is_defined(self) -> None:
        """tools.py 里用到的模块级 helper 必须真的存在（上次 _umo_of 漏定义害她查不了 job）。"""
        from pathlib import Path as _P

        src = (_P(__file__).resolve().parent.parent / "core" / "tools.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("def _umo_of(", src)
        self.assertIn("_umo_of(context)", src)

class SettingsTests(unittest.TestCase):
    def test_defaults(self) -> None:
        settings = Settings({})
        self.assertEqual(settings.flow_message_count, 50)
        self.assertEqual(settings.hobby_memory_count, 30)
        self.assertEqual(settings.hobby_flow_count, 20)
        self.assertEqual(settings.hobby_memory_tag, "proactive_hobby")
        self.assertEqual(settings.memory_mode, "tool")
        self.assertEqual(settings.recent_sent_hours, 6.0)
        self.assertFalse(settings.single_request)
        self.assertIn("兴趣", settings.hobby_keywords)

    def test_blacklist_builtin(self) -> None:
        settings = make_settings(**{"mind.tool_blacklist": "bilibili_read"})
        self.assertIn("future_task", settings.tool_blacklist)
        self.assertIn("send_message_to_user", settings.tool_blacklist)
        self.assertIn("bilibili_read", settings.tool_blacklist)

    def test_update_typed(self) -> None:
        raw: dict = {}
        settings = Settings(raw)
        applied = settings.update(
            {"hobby.memory_count": "12", "temp.max_jobs": 8, "unknown.key": 1}
        )
        self.assertEqual(sorted(applied), ["hobby.memory_count", "temp.max_jobs"])
        self.assertEqual(raw["hobby"]["memory_count"], 12)
        self.assertEqual(settings.temp_max_jobs, 8)

    def test_update_keeps_list_structure(self) -> None:
        """列表配置不能被 str() 成 "[]"（曾把替换规则整条弄丢）。"""
        raw: dict = {}
        settings = Settings(raw)
        rules = [{"pattern": "[，,]", "replacement": "   "}]
        settings.update({"outbound.replace_rules": rules})
        self.assertIsInstance(raw["outbound"]["replace_rules"], list)
        self.assertEqual(settings.outbound_replace_rules, rules)

        # 旧版本存成字符串 "[]" 时也要能读回来（空列表，不报错）
        raw2: dict = {"outbound": {"replace_rules": "[]"}}
        self.assertEqual(Settings(raw2).outbound_replace_rules, [])
        # 存成 "[{...}]" 的字符串也要救回来
        raw3: dict = {
            "outbound": {
                "replace_rules": "[{'pattern': '[，,]', 'replacement': '   '}]"
            }
        }
        self.assertEqual(
            Settings(raw3).outbound_replace_rules,
            [{"pattern": "[，,]", "replacement": "   "}],
        )

    def test_user_message_mode_values(self) -> None:
        self.assertEqual(
            make_settings(**{"basic.user_message_mode": "record_only"}).user_message_mode,
            "record_only",
        )
        self.assertEqual(
            make_settings(**{"basic.user_message_mode": "schedule_only"}).user_message_mode,
            "schedule_only",
        )
        # 非法值退回 decide
        self.assertEqual(
            make_settings(**{"basic.user_message_mode": "???"}).user_message_mode, "decide"
        )

    def test_single_request_flag(self) -> None:
        self.assertTrue(make_settings(**{"mind.single_request": "true"}).single_request)


# ----------------------------------------------------------------------
# 状态与迁移
# ----------------------------------------------------------------------
class StateTests(unittest.IsolatedAsyncioTestCase):
    async def test_defaults_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path, trace_keep=5)
            await store.load()
            session = store.session(UMO)
            self.assertIn("jobs", session)
            self.assertIn("dialogue", session["jobs"])
            store.set(UMO, silent_wake_count=2)
            await store.save()

            reloaded = StateStore(path, trace_keep=5)
            await reloaded.load()
            self.assertEqual(reloaded.get(UMO, "silent_wake_count"), 2)

    async def test_trace_trim_and_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json", trace_keep=5)
            await store.load()
            for index in range(8):
                trace = store.new_trace(UMO, "hobby_cron", jobs_mod.KIND_HOBBY)
                trace["reason"] = f"n{index}"
                store.add_trace(trace)
            traces = store.traces()
            self.assertEqual(len(traces), 5)
            self.assertEqual(traces[0]["kind"], jobs_mod.KIND_HOBBY)

    async def test_migrate_v1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            v1 = {
                "version": 1,
                "sessions": {
                    UMO: {
                        "next_wake_at": "2026-11-18T20:00:00+08:00",
                        "explicit_wake_at": None,
                        "pending_note": "去刷会儿视频",
                        "silent_wake_count": 3,
                    }
                },
                "traces": [],
            }
            path.write_text(json.dumps(v1, ensure_ascii=False), encoding="utf-8")
            store = StateStore(path, trace_keep=5)
            await store.load()
            session = store.session(UMO)
            self.assertEqual(session["jobs"]["dialogue"]["next_at"], "2026-11-18T20:00:00+08:00")
            self.assertEqual(session["jobs"]["hobby"]["intent"], "去刷会儿视频")
            self.assertEqual(session["jobs"]["temp"], [])
            self.assertEqual(session["silent_wake_count"], 3)
            self.assertTrue(any(Path(tmp).glob("state.json.bak-v1-*")))

    async def test_migrate_v1_explicit_to_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            v1 = {
                "version": 1,
                "sessions": {
                    UMO: {
                        "explicit_wake_at": "2026-11-18T21:00:00+08:00",
                        "pending_note": "两分钟后回复他",
                    }
                },
                "traces": [],
            }
            path.write_text(json.dumps(v1, ensure_ascii=False), encoding="utf-8")
            store = StateStore(path, trace_keep=5)
            await store.load()
            jobs = store.session(UMO)["jobs"]
            self.assertEqual(len(jobs["temp"]), 1)
            self.assertEqual(jobs["temp"][0]["note"], "两分钟后回复他")
            self.assertIsNone(jobs["dialogue"]["next_at"])


# ----------------------------------------------------------------------
# 作业模型
# ----------------------------------------------------------------------
class JobsTests(unittest.TestCase):
    def test_defaults_and_ensure(self) -> None:
        session: dict = {}
        jobs = jobs_mod.ensure_jobs(session)
        self.assertEqual(jobs["dialogue"]["next_at"], None)
        self.assertEqual(jobs["temp"], [])
        jobs["temp"] = "bad"
        jobs_mod.ensure_jobs(session)
        self.assertEqual(session["jobs"]["temp"], [])

    def test_temp_sort_and_find(self) -> None:
        jobs = jobs_mod.default_jobs()
        jobs["temp"] = [
            {"id": "b", "next_at": "2026-11-18T22:00:00+08:00"},
            {"id": "a", "next_at": "2026-11-18T21:00:00+08:00"},
        ]
        self.assertEqual([i["id"] for i in jobs_mod.sort_temp(jobs)], ["a", "b"])
        self.assertEqual(jobs_mod.find_temp(jobs, "a")["id"], "a")
        self.assertIsNone(jobs_mod.find_temp(jobs, "zzz"))

    def test_summarize_for_prompt(self) -> None:
        now = datetime(2026, 11, 18, 12, 0, tzinfo=TZ)
        jobs = jobs_mod.default_jobs()
        jobs["dialogue"]["next_at"] = "2026-11-18T14:00:00+08:00"
        jobs["hobby"]["next_at"] = "2026-11-18T18:00:00+08:00"
        jobs["hobby"]["runs"] = 2
        jobs["temp"] = [{"id": "t1", "next_at": "2026-11-18T13:00:00+08:00", "note": "x"}]
        text = jobs_mod.summarize_for_prompt(jobs, now)
        self.assertIn("对话节奏", text)
        self.assertIn("已执行 2 轮", text)
        self.assertIn("临时提醒：1 个", text)


# ----------------------------------------------------------------------
# 流水
# ----------------------------------------------------------------------
class FlowTests(unittest.TestCase):
    def test_content_and_records(self) -> None:
        self.assertEqual(
            flow.content_to_text([{"type": "text", "text": "a"}, {"type": "think", "think": "b"}]),
            "a",
        )
        items = flow.records_to_items(
            [
                {"role": "user", "content": [{"type": "text", "text": "在吗"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "在"}]},
            ]
        )
        self.assertEqual(len(items), 2)
        self.assertTrue(items[1].is_bot)

    def test_system_note_marked(self) -> None:
        rows = [
            ("user", "[系统唤醒] 备注: 回来看一眼", "w", "系统唤醒", 1794873270.0, "{}"),
            ("assistant", "哦。", "b", "Bot", 1794873271.0, '{"is_bot_message": true}'),
        ]
        items = flow.rows_to_items(rows)
        self.assertTrue(items[0].system)
        text = flow.format_flow(items, 2000)
        self.assertIn(flow.SYSTEM_LABEL, text)
        self.assertNotIn("[系统唤醒]", text)

    def test_drop_old(self) -> None:
        now_ts = 1794900000.0
        items = [
            flow.FlowItem(role="user", text="旧", ts=now_ts - 30 * 3600),
            flow.FlowItem(role="user", text="新", ts=now_ts - 60),
        ]
        kept = flow.drop_old(items, 24, now_ts=now_ts)
        self.assertEqual([i.text for i in kept], ["新"])
        self.assertEqual(len(flow.drop_old(items, 0, now_ts=now_ts)), 2)

    def test_merge_proactive_dedupe(self) -> None:
        settings = make_settings()
        session = {"last_sent_message": "我说过的话"}
        items = [flow.FlowItem(role="assistant", text="我说过的话", is_bot=True)]
        self.assertEqual(len(flow.merge_proactive(items, session, settings)), 1)
        merged = flow.merge_proactive([], session, settings)
        self.assertTrue(merged[0].proactive)

    def test_sanitize_noise(self) -> None:
        raw = "吃了吗 [MSG_ID:1]\n\n<system_reminder>now</system_reminder>"
        cleaned = flow.sanitize_text(raw)
        self.assertNotIn("MSG_ID", cleaned)
        self.assertNotIn("system_reminder", cleaned)
        self.assertIn("吃了吗", cleaned)


class LlmJsonTests(unittest.TestCase):
    def test_extract(self) -> None:
        self.assertEqual(llm.extract_json('{"a": 1}'), {"a": 1})
        raw = '前面废话 ```json\n{"act": false}\n``` 后面'
        self.assertEqual(llm.extract_json(raw), {"act": False})
        self.assertIsNone(llm.extract_json("不是 JSON"))

    def test_strip_next_marker(self) -> None:
        cleaned, value = timeutil.strip_next_marker("今晚见\n[[pmind_next:+90m]]")
        self.assertEqual(value, "+90m")
        self.assertNotIn("pmind", cleaned)
        self.assertEqual(cleaned, "今晚见")

        cleaned, value = timeutil.strip_next_marker("好的[[pmind_next: 2026-11-18T21:30:00+08:00 ]]")
        self.assertTrue(value.startswith("2026-11-18T21:30:00"))

        text = "没有标记的普通句子"
        self.assertEqual(timeutil.strip_next_marker(text), (text, None))

    def test_marker_last_wins(self) -> None:
        cleaned, value = timeutil.strip_next_marker(
            "a[[pmind_next:+10m]] b [[pmind_next:none]]"
        )
        self.assertEqual(value, "none")
        self.assertNotIn("pmind", cleaned)

    def test_split_marker_time_and_topic(self) -> None:
        self.assertEqual(timeutil.split_marker("+20m|等他授权登录B站"), ("+20m", "等他授权登录B站"))
        self.assertEqual(timeutil.split_marker("+40m｜聊刚看的视频"), ("+40m", "聊刚看的视频"))
        self.assertEqual(timeutil.split_marker("+15m"), ("+15m", ""))

    async def test_marker_with_topic_sets_time_and_topic(self) -> None:
        """[[+20m|话题]] 必须能解析出时间，并把话题存进 job（之前解析失败落到 5 分钟默认）。"""
        settings = make_settings(**{"wake.min_interval_minutes": 1, "wake.max_interval_minutes": 1440})
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    next_at_hint="+20m|等他授权登录B站",
                    main_reply_text="登录按钮点了两次。",
                )
                self.assertEqual(trace.get("next_from"), "reply_marker")
                job = h.store.session(UMO)["jobs"]["dialogue"]
                self.assertEqual(job.get("topic"), "等他授权登录B站")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 20, delta=3)


class ToolboxCatalogTests(unittest.TestCase):
    def _tools(self, count: int):
        tools = []
        for index in range(count):
            tools.append(
                SimpleNamespace(
                    name=f"tool_{index:02d}",
                    description="d" * 100,
                    parameters={"type": "object", "properties": {"q": {"type": "string"}}},
                    active=True,
                )
            )
        return tools

    def _context(self, tools):
        return SimpleNamespace(
            get_llm_tool_manager=lambda: SimpleNamespace(
                get_full_tool_set=lambda: SimpleNamespace(
                    tools=tools, get_tool=lambda name: None
                )
            )
        )

    def test_default_cap_24(self) -> None:
        from core import toolbox

        catalog = toolbox.build_catalog(self._context(self._tools(60)), make_settings(), None)
        self.assertEqual(len(catalog), 24)

    def test_unlimited_and_budget(self) -> None:
        from core import toolbox

        unlimited = make_settings(**{"mind.catalog_max_entries": 0, "mind.catalog_char_budget": 0})
        self.assertEqual(
            len(toolbox.build_catalog(self._context(self._tools(60)), unlimited, None)), 60
        )
        budgeted = make_settings(**{"mind.catalog_max_entries": 0, "mind.catalog_char_budget": 1000})
        catalog = toolbox.build_catalog(self._context(self._tools(60)), budgeted, None)
        self.assertLess(len(catalog), 60)
        self.assertGreater(len(catalog), 2)

    def test_deny_pattern_relaxed_and_configurable(self) -> None:
        from core import toolbox

        tools = self._tools(3) + [
            SimpleNamespace(name="qts_delete_message", description="", parameters={}, active=True),
            SimpleNamespace(name="qts_change_group_card", description="", parameters={}, active=True),
            SimpleNamespace(name="pmind_wake", description="", parameters={}, active=True),
        ]
        names = [item["name"] for item in toolbox.build_catalog(self._context(tools), make_settings(), None)]
        self.assertNotIn("qts_delete_message", names)
        self.assertNotIn("pmind_wake", names)
        self.assertIn("qts_change_group_card", names)  # 放宽后不再被一刀切

        strict = make_settings(**{"mind.tool_deny_pattern": "qts_"})
        strict_names = [
            item["name"] for item in toolbox.build_catalog(self._context(tools), strict, None)
        ]
        self.assertNotIn("qts_change_group_card", strict_names)

    def test_unconfigured_search_tools_are_hidden(self) -> None:
        """只有配了密钥的 web_search_* 才进目录（否则调用会返回"未配密钥"）。"""
        from core import toolbox

        tools = [
            SimpleNamespace(name="web_search_deepseek", description="", parameters={}, active=True),
            SimpleNamespace(name="web_search_bocha", description="", parameters={}, active=True),
            SimpleNamespace(name="search_memes", description="", parameters={}, active=True),
        ]
        context = self._context(tools)
        context.get_config = lambda: {
            "provider_settings": {
                "web_search": True,
                "websearch_provider": "deepseek",
                "websearch_deepseek_key": ["sk-test"],
                "websearch_bocha_key": [],
            }
        }
        names = [item["name"] for item in toolbox.build_catalog(context, make_settings(), None)]
        self.assertIn("web_search_deepseek", names)
        self.assertNotIn("web_search_bocha", names)

        # 白名单里点名了没密钥的那个，也应该被挡掉
        hobby = [
            item["name"]
            for item in toolbox.build_catalog(
                context, make_settings(), None, allowed=["web_search"]
            )
        ]
        self.assertEqual(hobby, ["web_search_deepseek"])

    def test_search_filter_no_config_means_no_filter(self) -> None:
        from core import toolbox

        tools = [
            SimpleNamespace(name="web_search_bocha", description="", parameters={}, active=True),
        ]
        names = [item["name"] for item in toolbox.build_catalog(self._context(tools), make_settings(), None)]
        self.assertIn("web_search_bocha", names)  # 拿不到配置就不瞎过滤
        from core import toolbox

        settings = make_settings(**{"mind.tool_deny_pattern": "([bad"})
        self.assertEqual(toolbox.deny_pattern(settings).pattern, toolbox.DEFAULT_DENY_PATTERN)

    def test_whitelist_prefix_and_family_dedupe(self) -> None:
        from core import toolbox

        tools = [
            SimpleNamespace(name="web_search_serpapi", description="", parameters={}, active=True),
            SimpleNamespace(name="web_search_tavily", description="", parameters={}, active=True),
            SimpleNamespace(name="search_memes", description="", parameters={}, active=True),
            SimpleNamespace(name="qts_browser_open", description="", parameters={}, active=True),
            SimpleNamespace(name="qts_browser_click", description="", parameters={}, active=True),
        ]
        hobby = [
            item["name"]
            for item in toolbox.build_catalog(
                self._context(tools),
                make_settings(),
                None,
                allowed=["web_search", "search_memes"],
            )
        ]
        self.assertIn("web_search_serpapi", hobby)
        self.assertIn("web_search_tavily", hobby)  # 白名单=点名要的，不做同族去重

        everything = [
            item["name"]
            for item in toolbox.build_catalog(self._context(tools), make_settings(), None)
        ]
        self.assertEqual(len([n for n in everything if n.startswith("web_search")]), 1)
        self.assertEqual(len([n for n in everything if "browser" in n]), 1)
        self.assertTrue(toolbox.whitelist_match("web_search_deepseek", ["web_search"]))
        self.assertTrue(toolbox.whitelist_match("bilibili_read", ["bilibili_*"]))
        self.assertFalse(toolbox.whitelist_match("qts_poke_user", ["web_search"]))


# ----------------------------------------------------------------------
# 记忆
# ----------------------------------------------------------------------
class MemoryTests(unittest.IsolatedAsyncioTestCase):
    def test_fallback_text_has_no_template(self) -> None:
        text = memory.fallback_text(
            kind=jobs_mod.KIND_HOBBY,
            thought="想看看视频",
            steps=[{"tool": "bilibili_read", "ok": True}],
            message="这视频不错",
        )
        self.assertNotIn("【主动行为", text)
        self.assertIn("bilibili_read", text)
        self.assertIn("这视频不错", text)

    async def test_reflection_mode_skips_tool(self) -> None:
        settings = make_settings(**{"memory.mode": "reflection"})
        result = await memory.write_memory(
            SimpleNamespace(), settings, umo=UMO, content="纯文本总结", topics=["x"]
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result.get("skipped"))

    async def test_tool_mode_uses_plain_text(self) -> None:
        calls: list[dict] = []

        class FakeTool:
            name = settings_tool_name = "memorize_long_term_memory"
            description = "d"
            parameters = {}
            active = True

            async def call(self, context, **kwargs):
                calls.append(kwargs)
                return '{"memorized": true, "id": 7}'

        tool = FakeTool()
        tool_set = SimpleNamespace(
            tools=[tool], get_tool=lambda name: tool if name == tool.name else None
        )
        context = SimpleNamespace(
            get_llm_tool_manager=lambda: SimpleNamespace(get_full_tool_set=lambda: tool_set)
        )
        settings = make_settings(**{"memory.mode": "tool"})
        result = await memory.write_memory(
            context, settings, umo=UMO, content="自然语言总结", topics=["proactive_hobby"]
        )
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0]["memory"], "自然语言总结")
        self.assertEqual(calls[0]["topics"], ["proactive_hobby"])


class MemoryDbTests(unittest.TestCase):
    def _make_db(self, path: Path) -> None:
        con = sqlite3.connect(str(path))
        con.execute(
            "CREATE TABLE documents (id INTEGER PRIMARY KEY, text TEXT, metadata TEXT, created_at TEXT, updated_at TEXT)"
        )
        rows = [
            ("喜欢看香锅教学", {"topics": ["proactive_hobby"], "status": "active"}, "2026-11-18 10:00:00"),
            ("最近在学剪辑", {"topics": ["兴趣", "剪辑"], "status": "active"}, "2026-11-18 09:00:00"),
            ("晚饭吃了面", {"topics": ["晚饭"], "status": "active"}, "2026-11-18 08:00:00"),
            ("被归档的爱好", {"topics": ["proactive_hobby"], "status": "archived"}, "2026-11-18 07:00:00"),
        ]
        for text, meta, created in rows:
            con.execute(
                "INSERT INTO documents (text, metadata, created_at, updated_at) VALUES (?,?,?,?)",
                (text, json.dumps(meta, ensure_ascii=False), created, created),
            )
        con.commit()
        con.close()

    def test_tag_keyword_recent_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "livingmemory.db"
            self._make_db(db)
            items = memorydb.scan(
                str(db), tag="proactive_hobby", keywords=["兴趣", "爱好"], limit=3
            )
            self.assertEqual(len(items), 3)
            self.assertEqual(items[0].via, "tag")
            self.assertEqual(items[1].via, "keyword")
            self.assertEqual(items[2].via, "recent")
            self.assertTrue(all("归档" not in item.text for item in items))

    def test_limit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "livingmemory.db"
            self._make_db(db)
            self.assertEqual(
                memorydb.scan(str(db), tag="proactive_hobby", keywords=[], limit=0), []
            )

    def test_render(self) -> None:
        items = [
            memorydb.HobbyMemory(1, "文本" * 400, ["proactive_hobby"], 0.8, "2026-11-18 10:00:00", "tag")
        ]
        text = memorydb.render_memories(items)
        self.assertIn("proactive_hobby", text)
        self.assertLessEqual(len(text), 6500)


# ----------------------------------------------------------------------
# 上下文（人格/流水唯一性 + 不回放旧话）
# ----------------------------------------------------------------------
class ContextTests(unittest.TestCase):
    def test_state_block_no_replay(self) -> None:
        settings = make_settings(**{"state.recent_sent_hours": 6})
        now = datetime(2026, 11, 18, 12, 0, tzinfo=TZ)
        session = {
            "last_sent_message": "少给我打岔…三个字，你倒是打出来",
            "last_sent_at": timeutil.iso(now - timedelta(hours=48)),
            "last_gate": {"act": False, "reason": "等他打那三个字"},
            "last_user_message_at": timeutil.iso(now - timedelta(hours=1)),
            "silent_wake_count": 2,
            "jobs": jobs_mod.default_jobs(),
        }
        block = ctx_mod.build_state_block(
            settings=settings,
            session=session,
            kind=jobs_mod.KIND_DIALOGUE,
            trigger="dialogue_cron",
            now=now,
            tz_name=str(TZ),
            flow_count=10,
        )
        self.assertNotIn("三个字", block)
        self.assertIn("内容不再回放", block)
        self.assertIn("上次我的判断：不打扰", block)

    def test_state_block_recent_replay(self) -> None:
        settings = make_settings(**{"state.recent_sent_hours": 6})
        now = datetime(2026, 11, 18, 12, 0, tzinfo=TZ)
        session = {
            "last_sent_message": "刚说的话",
            "last_sent_at": timeutil.iso(now - timedelta(minutes=30)),
            "jobs": jobs_mod.default_jobs(),
        }
        block = ctx_mod.build_state_block(
            settings=settings,
            session=session,
            kind=jobs_mod.KIND_HOBBY,
            trigger="hobby_cron",
            now=now,
            tz_name=str(TZ),
        )
        self.assertIn("刚说的话", block)
        self.assertIn("上次我的判断：无", block)

    def test_prompts_have_single_flow_and_persona(self) -> None:
        settings = make_settings()
        system = ctx_mod.build_system("人格文本", settings)
        user = ctx_mod.build_dialogue_user("状态", "流水文本", "工具")
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        joined = json.dumps(messages, ensure_ascii=False)
        self.assertEqual(joined.count("人格文本"), 1)
        self.assertEqual(joined.count("流水文本"), 1)
        self.assertIn("不复读", system)

    def test_hobby_prompt_contains_memory_instruction(self) -> None:
        settings = make_settings()
        user = ctx_mod.build_hobby_user("状态", "记忆块", "流水块", "工具块")
        self.assertIn("记忆块", user)
        self.assertIn("流水块", user)
        self.assertIn("下一轮", user)


# ----------------------------------------------------------------------
# 决策流水线
# ----------------------------------------------------------------------
class FakeScheduler:
    def __init__(self) -> None:
        self.tz = TZ
        self.jobs: dict[tuple[str, str, str | None], datetime] = {}
        self.cancelled: list[tuple[str, str, str | None]] = []
        self.order: list[str] = []
        self.started = True

    def _key(self, umo, kind, temp_id):
        return (umo, kind, temp_id)

    def set_wake(self, umo, when, *, kind=jobs_mod.KIND_DIALOGUE, temp_id=None):
        self.jobs[self._key(umo, kind, temp_id)] = when
        self.order.append(f"schedule:{kind}")
        return when

    def cancel(self, umo, *, kind=None, temp_id=None):
        if kind is None:
            for key in list(self.jobs):
                if key[0] == umo:
                    self.jobs.pop(key, None)
            return True
        self.cancelled.append((umo, kind, temp_id))
        return self.jobs.pop(self._key(umo, kind, temp_id), None) is not None

    def next_run(self, umo, *, kind=jobs_mod.KIND_DIALOGUE, temp_id=None):
        return self.jobs.get(self._key(umo, kind, temp_id))


class FakeStore(StateStore):
    def __init__(self, tmp_path) -> None:
        super().__init__(Path(tmp_path) / "state.json", trace_keep=10)


class Harness:
    """装配 DecisionEngine，替换外部依赖。"""

    def __init__(
        self,
        tmp_path,
        script,
        *,
        settings=None,
        session_override=None,
        tools=None,
        flow_items=None,
        memories=None,
        kinds_meta=None,
    ) -> None:
        self.tmp = tmp_path
        self.store = FakeStore(tmp_path)
        self.scheduler = FakeScheduler()
        self.settings = settings or make_settings()
        self.script = list(script)
        self.sent: list[str] = []
        self.echoed: list[str] = []
        self.memory_calls: list[dict] = []
        self.flow_items = flow_items if flow_items is not None else [
            flow.FlowItem(role="user", text="在吗", ts=timeutil.now(TZ).timestamp()),
            flow.FlowItem(role="assistant", text="在", ts=timeutil.now(TZ).timestamp(), is_bot=True),
        ]
        self.memories = memories or []
        self.tools = tools or []
        self.session_override = session_override or {}
        self.requests: list[list[dict]] = []
        self.context = SimpleNamespace(
            conversation_manager=None,
            persona_manager=SimpleNamespace(
                get_default_persona_v3=self._persona,
            ),
            get_llm_tool_manager=lambda: SimpleNamespace(
                get_full_tool_set=lambda: SimpleNamespace(
                    tools=self.tools,
                    get_tool=lambda name: next((t for t in self.tools if t.name == name), None),
                )
            ),
        )

    async def _persona(self, umo=None):
        return {"prompt": "测试人格", "name": "test"}

    async def _fake_chat(self, context, settings, umo, *, messages, log=None):
        self.requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        data = self.script.pop(0) if self.script else None
        return data, json.dumps(data, ensure_ascii=False) if data else "", []

    async def _fake_flow(self, context, settings, umo, log=None):
        return list(self.flow_items), "livingmemory", []

    async def _fake_memories(self, settings, log=None, limit=None):
        return list(self.memories), {"count": len(self.memories)}

    async def _fake_memory_write(self, context, settings, **kwargs):
        self.memory_calls.append(kwargs)
        self.scheduler.order.append("memory")
        return {"ok": True, "result": '{"memorized": true, "id": 99}'}

    async def _fake_send(self, context, *, umo, text, log=None, settings=None):
        self.sent.append(text)
        return {"ok": True, "segments": 1}

    async def _fake_echo(self, context, settings, *, umo, text, session=None, log=None):
        self.echoed.append(text)
        return {"platform_history": {"ok": True}, "livingmemory": {"ok": True}}

    async def __aenter__(self):
        self._patches = [
            mock.patch.object(decide_mod.llm, "chat_json_messages", self._fake_chat),
            mock.patch.object(decide_mod.flow_mod, "read_flow", self._fake_flow),
            mock.patch.object(decide_mod.memorydb, "read_hobby_memories", self._fake_memories),
            mock.patch.object(decide_mod.memory, "write_memory", self._fake_memory_write),
            mock.patch.object(decide_mod.delivery, "send_text", self._fake_send),
            mock.patch.object(decide_mod.echo, "echo_all", self._fake_echo),
        ]
        for patch in self._patches:
            patch.start()
        await self.store.load()
        if self.session_override:
            self.store.set(UMO, **self.session_override)
        self.engine = decide_mod.DecisionEngine(
            context=self.context,
            settings=self.settings,
            store=self.store,
            scheduler=self.scheduler,
            data_dir=self.tmp,
            logger=None,
        )
        return self

    async def __aexit__(self, exc_type, exc, tb):
        for patch in reversed(self._patches):
            patch.stop()
        return False


class SdSelfCheckSettingTests(unittest.TestCase):
    """mind.sd_self_check 控制她能否看见自己刚生成的图。"""

    def test_default_enabled(self) -> None:
        settings = make_settings()
        self.assertTrue(settings.sd_self_check)

    def test_can_be_disabled(self) -> None:
        settings = make_settings(**{"mind.sd_self_check": "false"})
        self.assertFalse(settings.sd_self_check)

    def test_sd_look_not_registered_when_disabled(self) -> None:
        """关掉自检时，连 sd_look 都不该注册（省识图 token）。

        sd_tools 依赖 astrbot 运行时，单测里只静态校验注册逻辑。
        """
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        self.assertIn("if _self_check_enabled(plugin):", src)
        self.assertIn("tools.append(SdLookTool(plugin=plugin))", src)
        # sd_generate 仍然无条件注册（描述按配置生成）
        self.assertIn("SdGenerateTool(plugin=plugin, description=_generate_description(plugin))", src)


class ScheduleToolTests(unittest.TestCase):
    """pmind_schedule 只排期，不再替她写记忆。"""

    def test_hobby_branch_has_no_memory_write(self) -> None:
        src = (Path(__file__).resolve().parent.parent / "core" / "tools.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("创建爱好节奏前的本轮总结", src)
        # 爱好分支仍然要把 intent 落进 job
        self.assertIn("intent=intent or summary or None", src)


    def test_cancel_runs_at_message_entry(self) -> None:
        """撤唤醒必须在"收到消息"那一刻做，而不是等回复送达。"""
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("_note_user_activity", src)
        entry = src.split("async def aggregate_user_messages", 1)[1].split("async def ", 1)[0]
        self.assertIn("_note_user_activity", entry)
        self.assertIn("_is_wakeup_event", src)

class MergeTagsTests(unittest.TestCase):
    """补模板时按标签去重，不整块拼接（2026-12-04 主人指出会重复）。"""

    def test_merge_adds_only_missing(self) -> None:
        from core import sd_tools as S

        out, added = S.merge_tags("lying on bed", "1girl, solo, loli, lying on bed")
        self.assertEqual(out, "lying on bed, 1girl, solo, loli")
        self.assertEqual(added, ["1girl", "solo", "loli"])

    def test_merge_no_duplicate_when_all_present(self) -> None:
        from core import sd_tools as S

        base = "1girl, solo, loli, petite, long blue hair, light blue hair, blue eyes"
        out, added = S.merge_tags(base, "1girl, solo, loli, petite, long blue hair, light blue hair, blue eyes")
        self.assertEqual(out, base)
        self.assertEqual(added, [])

    def test_merge_is_case_insensitive(self) -> None:
        from core import sd_tools as S

        out, added = S.merge_tags("LOLI, Blue Hair", "loli, blue hair, petite")
        self.assertEqual(added, ["petite"])
        self.assertIn("petite", out)

    def test_negative_merge(self) -> None:
        from core import sd_tools as S

        out, added = S.merge_tags("worst quality, low quality", "worst quality, huge breasts, mature female")
        self.assertEqual(added, ["huge breasts", "mature female"])
        self.assertEqual(out.count("worst quality"), 1)


class CancelOnUserMessageTests(unittest.TestCase):
    """用户说话时撤掉临近的对话唤醒，别插进她正在跑的轮次（2026-12-03 22:41 那次）。"""

    def test_settings_defaults(self) -> None:
        s = make_settings()
        self.assertTrue(s.cancel_on_user_message)
        self.assertEqual(s.cancel_window_minutes, 0)

    def test_window_clamp(self) -> None:
        self.assertEqual(make_settings(**{"wake.cancel_window_minutes": 0}).cancel_window_minutes, 0)
        self.assertEqual(make_settings(**{"wake.cancel_window_minutes": 999}).cancel_window_minutes, 120)

    def test_code_paths(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("_cancel_upcoming_dialogue_wake", src)
        self.assertIn("收到用户消息，清掉", src)
        self.assertIn('jobs["dialogue"]["next_at"] = None', src)
        self.assertIn('session["agent_busy_at"]', src)
        self.assertIn("她上一轮还在跑", src)


class SelfImageTemplateTests(unittest.TestCase):
    """她自己形象的图必须先看模板；别人/别的题材不受限。"""

    def test_looks_like_self(self) -> None:
        from core import sd_tools as S

        self.assertTrue(S.looks_like_self("潜鲸鲸躺在床上"))
        self.assertTrue(S.looks_like_self("我的形象，穿女仆装"))
        self.assertTrue(S.looks_like_self("1girl, light blue hair, whale tail shaped hair ornaments"))
        self.assertFalse(S.looks_like_self("a cat on the table, masterpiece"))
        self.assertFalse(S.looks_like_self("1girl, red hair, school uniform"))

    def test_missing_core(self) -> None:
        from core import sd_tools as S

        missing = S.self_image_missing_core("潜鲸鲸在床上", "")
        self.assertTrue(any("blue hair" in m or "fin ears" in m for m in missing))
        self.assertTrue(any("负向" in m for m in missing))
        good = (
            "1girl, solo, loli, petite, slim, long blue hair, light blue hair, blue eyes, "
            "whale tail shaped hair ornaments, small fin ears, lying on bed"
        )
        self.assertEqual(
            S.self_image_missing_core(
                good, "worst quality, huge breasts, gigantic breasts, mature female"
            ),
            [],
        )

    def test_description_mentions_template(self) -> None:
        from core import sd_tools as S

        class _Settings:
            sd_prompt_example = "1girl, solo"

        class _Plugin:
            settings = _Settings()

        desc = S._generate_description(_Plugin())
        # 描述不再抄模板细节，只留一句"会自动补齐"
        self.assertIn("自动补齐", desc)
        self.assertNotIn("形象提示词_生图模板.md", desc)

    def test_rules_come_from_settings(self) -> None:
        """判定关键词/核心正向/负向/画幅/步数/CFG 都能由用户在配置里改。"""
        from core import sd_tools as S

        class _S:
            sd_self_hint_enabled = True
            sd_self_markers = ["鲸鱼"]
            sd_self_anchor_tags = ["pink hair", "fox tail"]
            sd_self_positive = "1girl, solo, pink hair, fox tail"
            sd_self_negative = "ugly, huge breasts"
            sd_self_size = (768, 1344)
            sd_self_steps = 40
            sd_self_cfg = 7.5

        class _P:
            settings = _S()

        cfg = S._self_cfg(_P())
        self.assertEqual(cfg["markers"], ["鲸鱼"])
        self.assertEqual(cfg["size"], (768, 1344))
        self.assertEqual(cfg["steps"], 40)
        self.assertTrue(S.looks_like_self("鲸鱼趴着", cfg["markers"], cfg["anchors"]))
        self.assertTrue(S.looks_like_self("1girl, pink hair, fox tail", cfg["markers"], cfg["anchors"]))
        self.assertFalse(S.looks_like_self("a blue whale in the sea", cfg["markers"], cfg["anchors"]))

    def test_settings_properties(self) -> None:
        s = make_settings()
        self.assertTrue(s.sd_self_hint_enabled)
        self.assertIn("潜鲸鲸", s.sd_self_markers)
        self.assertEqual(s.sd_self_size, (832, 1216))
        self.assertEqual(s.sd_self_steps, 30)
        self.assertAlmostEqual(s.sd_self_cfg, 6.0)
        custom = make_settings(**{
            "mind.sd_self_size": "768x1344",
            "mind.sd_self_markers": "鲸鱼，小鲸",
            "mind.sd_self_steps": 40,
        })
        self.assertEqual(custom.sd_self_size, (768, 1344))
        self.assertEqual(custom.sd_self_markers, ["鲸鱼", "小鲸"])
        self.assertEqual(custom.sd_self_steps, 40)


class KeepExistingScheduleTests(unittest.TestCase):
    """无标记时不许用随机兜底覆盖已有的未来排期（2026-12-03 22:45 被顶掉那次）。"""

    def test_keep_existing_branch_exists(self) -> None:
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        self.assertIn('trace["next_from"] = "keep_existing"', src)
        self.assertIn("无标记，保留已有未来排期", src)
        # 保留时不再调用 _schedule_dialogue
        self.assertIn("if raw_next is not None and (reply or kind == jobs_mod.KIND_DIALOGUE):", src)

    def test_threshold_is_ten_minutes(self) -> None:
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        self.assertIn("(existing - now).total_seconds() > 600", src)


class LateMarkerTests(unittest.TestCase):
    """同一次投递的续段带标记 / 结果链为空时的兜底解析。"""

    def test_duplicate_gate_has_late_marker_branch(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("重复投递但带新标记，只更新节奏", src)
        self.assertIn("late_marker", src)
        # 只在更新节奏，不再重记账
        self.assertIn("只更新节奏", src)

    def test_decorating_has_chain_fallbacks(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("标记来自事件文本（结果链为空）", src)
        self.assertIn("标记来自结果文本（链为空）", src)

    def test_marker_text_parses_with_topic(self) -> None:
        cleaned, value = timeutil.strip_next_marker(
            "正文\n[[pmind_next:2026-12-01 23:05|他没反应就直接坐上去]]"
        )
        self.assertTrue(value)
        when, topic = timeutil.split_marker(value or "")
        self.assertEqual(when, "2026-12-01 23:05")
        self.assertEqual(topic, "他没反应就直接坐上去")
        self.assertNotIn("pmind", cleaned)


class SdHistoryTests(unittest.TestCase):
    """最近三次生图提示词 + 工作区产物：两个折叠块，顺序固定。"""

    def test_history_recorder_exists(self) -> None:
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        self.assertIn("def record_attempt(", src)
        self.assertIn("def recent_attempts(", src)
        self.assertIn("HISTORY_LIMIT", src)

    def test_state_exposes_sd_recent(self) -> None:
        src = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"sd_recent": _sd_recent(3)', src)

    def test_fold_blocks_order(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        a = html.index('id="fold-sd-history"')
        b = html.index('id="fold-workspace"')
        self.assertLess(a, b)
        # 工作区产物不再挂在每个会话卡片里
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('"<div class=\"jobrow\"><div class=\"jobtitle\">她的工作区产物', js)
        self.assertIn("function renderWorkspaceFold", js)
        self.assertIn("function renderSdHistory", js)


class PanelLayoutTests(unittest.TestCase):
    """面板布局：提示词置顶横排（1-5），全局节奏与出站左右等高。"""

    def test_hints_section_comes_first(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        hints_at = html.index("提示词（可改，可恢复默认）")
        global_at = html.index("全局节奏")
        outbound_at = html.index("出站文本处理")
        self.assertLess(hints_at, global_at)
        self.assertLess(global_at, outbound_at)

    def test_five_inputs_in_order(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        idx = [
            html.index('id="cfg-%s"' % name)
            for name in ("wake-prompt", "wake-hint", "hobby-hint", "output-hint", "sd-tool-desc")
        ]
        self.assertEqual(idx, sorted(idx))

    def test_css_has_layout_rules(self) -> None:
        css = (PLUGIN_ROOT / "pages" / "mind" / "style.css").read_text(encoding="utf-8")
        self.assertIn("repeat(5, minmax(0, 1fr))", css)
        self.assertIn("align-items: stretch", css)
        self.assertIn(".panel-row.two-col", css)


class SdPromptExampleTests(unittest.TestCase):
    """sd_generate 的整段工具说明可配置（原 sd_prompt_example 已并入 mind.sd_tool_description）。"""

    def test_default_description(self) -> None:
        from core.settings import DEFAULT_SD_TOOL_DESCRIPTION

        self.assertEqual(make_settings().sd_tool_description, DEFAULT_SD_TOOL_DESCRIPTION)
        self.assertIn("danbooru", DEFAULT_SD_TOOL_DESCRIPTION)

    def test_custom_and_fallback(self) -> None:
        s = make_settings(
            **{"mind.sd_tool_description": "  只写动作和穿搭就够了，外观会自动补  "}
        )
        self.assertEqual(s.sd_tool_description, "只写动作和穿搭就够了，外观会自动补")
        self.assertTrue(make_settings(**{"mind.sd_tool_description": "   "}).sd_tool_description)

    def test_old_key_is_gone(self) -> None:
        """sd_prompt_example 已删除：配置里不再有这个键，Settings 也没有这个属性。"""
        s = make_settings()
        self.assertFalse(hasattr(s, "sd_prompt_example"))
        self.assertNotIn("sd_prompt_example", (PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))

    def test_description_built_from_setting(self) -> None:
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        self.assertIn("def _generate_description(plugin: Any) -> str:", src)
        self.assertIn("plugin.settings.sd_tool_description", src)
        self.assertIn("SdGenerateTool(plugin=plugin, description=_generate_description(plugin))", src)

    def test_panel_has_field(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="cfg-sd-tool-desc"', html)


    def test_keys_exist_in_defaults(self) -> None:
        """patch 能写的前提是 DEFAULTS 里有这个键（Settings.update 会跳过不认识的键）。"""
        from core.settings import DEFAULTS

        mind = DEFAULTS["mind"]
        for key in (
            "sd_tool_description",
            "sd_self_hint_enabled",
            "sd_self_markers",
            "sd_self_anchor_tags",
            "sd_self_positive",
            "sd_self_negative",
            "sd_self_size",
            "sd_self_steps",
            "sd_self_cfg",
        ):
            self.assertIn(key, mind, f"{key} 不在 DEFAULTS[mind] 里，面板保存会被静默丢弃")
        self.assertNotIn("sd_prompt_example", mind)

    def test_all_marker_sites_set_from(self) -> None:
        """凡是从标记写话题的地方，都必须同时写 topic_from，否则面板来源会沿用旧值。"""
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        lines = src.splitlines()
        bad = []
        for i, line in enumerate(lines):
            if 'jobs["dialogue"]["topic"] = marker_topic' in line:
                window = "\n".join(lines[i:i + 6])
                if '"topic_from"] = "marker"' not in window:
                    bad.append(i + 1)
        self.assertEqual(bad, [], f"这些行写话题却没写 topic_from：{bad}")

class TopicSourceLabelTests(unittest.TestCase):
    """话题来源必须与实际写入者一致；上一轮没标记要把旧话题清干净（2026-12-09）。"""

    def test_hobby_merge_keeps_source_when_nothing_added(self) -> None:
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        body = src.split("def _merge_dialogue_topic", 1)[1].split("def _schedule_hobby", 1)[0]
        self.assertIn("if added or not current:", body)
        # topic_from 的赋值必须在"真的并进了内容"的条件里
        seg = body.split("if added or not current:", 1)[1].split("self.log.info", 1)[0]
        self.assertIn('dialogue["topic_from"] = "hobby_marker"', seg)

    def test_no_marker_clears_stale_topic(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("本轮无标记，已清掉旧话题", src)
        seg = src.split("本轮无标记，已清掉旧话题", 1)[0]
        self.assertIn('session_now["jobs"]["dialogue"]["topic"] = None', seg)

    def test_dialogue_marker_still_overrides_source(self) -> None:
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        self.assertIn('jobs["dialogue"]["topic_from"] = "marker"', src)


class TopicScopeTests(unittest.TestCase):
    """去重只作用于「爱好轮并进对话话题」；对话轮的标记直接整体替换（不合并、不去重）。"""

    def test_dedupe_only_in_hobby_merge(self) -> None:
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        calls = [line for line in src.splitlines() if "merge_topic_diff(" in line and "def " not in line]
        self.assertEqual(len(calls), 1, f"merge_topic_diff 只该在 _merge_dialogue_topic 里调用一次，实际：{calls}")
        # 调用点必须在 hobby 合并函数体内
        hobby_body = src.split("def _merge_dialogue_topic", 1)[1].split("def _schedule_hobby", 1)[0]
        self.assertIn("merge_topic_diff(", hobby_body)

    def test_dialogue_marker_replaces_verbatim(self) -> None:
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        hits = [line.strip() for line in src.splitlines() if 'jobs["dialogue"]["topic"] = marker_topic' in line]
        self.assertTrue(hits, "找不到对话标记写入话题的语句")
        for line in hits:
            self.assertNotIn("merge_topic_diff", line)
            self.assertNotIn("current", line)


class MergeTopicDiffTests(unittest.TestCase):
    """爱好轮话题合并：只保留不一样的分句（2026-12-08 需求）。"""

    def test_identical_keeps_old(self) -> None:
        from core.decide import merge_topic_diff

        cur = "抽的地方按他说的来，别自己加戏，收尾要问他要不要洗澡"
        merged, added, dropped = merge_topic_diff(cur, "抽的地方按他说的来")
        self.assertEqual(merged, cur)
        self.assertEqual(added, [])
        self.assertEqual(len(dropped), 1)

    def test_only_new_clause_appended(self) -> None:
        from core.decide import merge_topic_diff

        cur = "抽的地方按他说的来，别自己加戏"
        merged, added, dropped = merge_topic_diff(cur, "别自己加戏，抽的地方按他说的来，收尾顺带把手机扒走")
        self.assertEqual(added, ["收尾顺带把手机扒走"])
        self.assertEqual(len(dropped), 2)
        self.assertTrue(merged.startswith(cur))
        self.assertIn("收尾顺带把手机扒走", merged)

    def test_unrelated_appended(self) -> None:
        from core.decide import merge_topic_diff

        merged, added, _ = merge_topic_diff("先哄他睡，别让他摸手机", "明天早上问他吃了没")
        self.assertEqual(added, ["明天早上问他吃了没"])
        self.assertIn("｜", merged)

    def test_empty_current(self) -> None:
        from core.decide import merge_topic_diff

        merged, added, _ = merge_topic_diff("", "看完 SG12-P5 就写记录")
        self.assertEqual(merged, "看完 SG12-P5 就写记录")
        self.assertEqual(added, ["看完 SG12-P5 就写记录"])

    def test_threshold_controls_aggressiveness(self) -> None:
        from core.decide import merge_topic_diff

        cur = "九点二十趁他没缓过来压上去第二轮"
        loose = merge_topic_diff(cur, "九点二十压上去第二轮", threshold=0.4)[1]
        strict = merge_topic_diff(cur, "九点二十压上去第二轮", threshold=1.0)[1]
        self.assertLessEqual(len(loose), len(strict))

    def test_paraphrase_limitation(self) -> None:
        """纯改写（换一套词说同一件事）字符串法去不掉——这是已知边界，不是回归。"""
        from core.decide import merge_topic_diff

        cur = "十点四十五收场后逼他去洗澡，把手机扒走"
        merged, added, _ = merge_topic_diff(cur, "收场之后让他洗澡，再顺手把手机从手里扒走")
        self.assertTrue(added)
        self.assertIn("｜", merged)

    def test_settings_and_wiring(self) -> None:
        s = make_settings()
        self.assertAlmostEqual(s.topic_merge_similarity, 0.7)
        src = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        self.assertIn("merge_topic_diff(", src)
        self.assertIn("话题合并：新增", src)




class FlowUiStateAndClearTests(unittest.TestCase):
    """决策轨迹视图：状态持久化 / 一键清空 / 取消复原（2026-12-16）。"""

    def test_persisted_ui_prefs(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        for needle in ("loadFlowUiPrefs", "saveFlowUiPrefs", "window.localStorage", "pmind.flow.ui"):
            self.assertIn(needle, js)
        start = js.split("async function start() {", 1)[1]
        self.assertIn("loadFlowUiPrefs();", start.split("await load();", 1)[0])

    def test_clear_and_cancel(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-flow-clear"', html)
        self.assertIn('id="btn-flow-cancel"', html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        for needle in ("function clearFlowAll", "function cancelFlowEdit", "baselineItems", "markFlowDirty"):
            self.assertIn(needle, js)
        self.assertIn('clear_traces: !!view.flow.clearedTraces', js)
        css = (PLUGIN_ROOT / "pages" / "mind" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".btn-cancel", css)

    def test_backend_clear_traces(self) -> None:
        state = (PLUGIN_ROOT / "core" / "state.py").read_text(encoding="utf-8")
        self.assertIn("def clear_traces", state)
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('params.get("clear_traces")', api)
        self.assertIn("clear_traces()", api)



    def test_ui_prefs_server_side(self) -> None:
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('("flow/ui", "get_flow_ui"', api)
        self.assertIn('("flow/ui/save", "post_flow_ui"', api)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn('apiGet("flow/ui"', js)
        self.assertIn('apiPost("flow/ui/save"', js)

    def test_cancel_button_css_specificity(self) -> None:
        css = (PLUGIN_ROOT / "pages" / "mind" / "style.css").read_text(encoding="utf-8")
        self.assertIn("button.btn-cancel", css)
        self.assertIn("#1f8f4e", css)


    def test_clear_then_insert_keeps_traces_hidden(self) -> None:
        """清空+投喂后 20 秒刷新不能把 traces 冲回来；load() 不许直接改 view.traces。"""
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        seg = js.split('["平台流水", function () {', 1)[1].split("}],", 1)[0]
        self.assertNotIn("view.traces =", seg)
        body = js.split("async function loadPlatformFlow", 1)[1].split("function flowFeedHtml", 1)[0]
        self.assertIn("view.flow.dirty", body)
        self.assertIn("view.traces = traces;", body)

class PlatformFlowPanelTests(unittest.TestCase):
    """面板「最近决策轨迹」正文与平台流水同步、可增删改（2026-12-16）。"""

    def test_routes(self) -> None:
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('("dialogue/history", "get_platform_flow"', api)
        self.assertIn('("dialogue/history/save", "post_platform_flow_save"', api)

    def test_read_uses_conversation_manager(self) -> None:
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        body = api.split("async def get_platform_flow", 1)[1].split("async def post_platform_flow_save", 1)[0]
        for needle in ("get_curr_conversation_id", "get_conversation", "json.loads", "items"):
            self.assertIn(needle, body)

    def test_save_uses_event_writer(self) -> None:
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        body = api.split("async def post_platform_flow_save", 1)[1].split("    async def ", 1)[0]
        for needle in ("create_event_writer", "save_history", "expected_revision", 'origin="user"'):
            self.assertIn(needle, body)

    def test_panel_section_and_controls(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="platform-flow"', 'id="btn-flow-save"', 'id="btn-flow-reload"', 'id="flow-meta"'):
            self.assertIn(needle, html)

    def test_js_editor_and_parser(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        for needle in (
            "function parseFlowInput",
            "function loadPlatformFlow",
            "function renderPlatformFlow",
            "function savePlatformFlow",
            'apiGet("dialogue/history"',
            'apiPost("dialogue/history/save"',
            "flow-feed",
            "flow-text",
            "readAsText",
            "data-flow-act",
        ):
            self.assertIn(needle, js)



    def test_order_and_collapse_buttons(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="btn-flow-order"', 'id="btn-flow-collapse-user"', 'id="btn-flow-collapse-assistant"'):
            self.assertIn(needle, html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        for needle in ("view.ui.flowOrder", "view.ui.collapsedUser", "view.ui.collapsedAssistant", "updateFlowButtonLabels"):
            self.assertIn(needle, js)

    def test_traces_merged_inline(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('id="traces"', html)          # 独立的只读轨迹区已去掉
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function traceHtml", js)
        self.assertIn("function buildFlowNodes", js)
        self.assertNotIn("renderTraces", js)
        self.assertIn('node.kind === "trace"', js)
        self.assertIn("node.traces.map(traceHtml)", js)


    def test_is_editing_defined(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function isEditing()", js)

    def test_inline_trace_hides_duplicate_reply(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("回复（主 Agent）：", js)
        # traceHtml 里不再有「下次：」这一行
        body = js.split("function traceHtml(trace)", 1)[1].split("function tickCountdown", 1)[0]
        self.assertNotIn("下次：", body)
        self.assertNotIn("回复（主 Agent）", body)

    def test_tool_grouping_and_button(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("pendingTools", js)
        self.assertIn("view.ui.collapsedTools", js)
        self.assertIn("flow-tools", js)
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-flow-collapse-tools"', html)


    def test_tsv_input_parsing(self) -> None:
        """投喂区要能解析 conversations.db messages 的 TSV 导出（制表符+多行正文）。"""
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("conversations.db messages 的 TSV 导出", js)
        self.assertIn("tsvStarts", js)
        # 解析后插入仍走 renderPlatformFlow（按当前排序状态渲染）
        body = js.split("function flowInsertAt", 1)[1].split("function bindPlatformFlow", 1)[0]
        self.assertIn("renderPlatformFlow();", body)


    def test_tsv_user_gets_system_reminder(self) -> None:
        """TSV 解析出的 user 消息要用尾部 timestamp 合成 <system_reminder>。"""
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function flowReminderFromTs", js)
        self.assertIn("Current datetime: ", js)
        self.assertIn("(CST), Weekday: ", js)
        body = js.split("conversations.db messages 的 TSV 导出", 1)[1].split("// 2) conversations.db", 1)[0]
        self.assertIn('role === "user"', body)
        self.assertIn("flowReminderFromTs(tail[5])", body)

class SdLookGatingTests(unittest.TestCase):
    """关闭「看自己生成的图」后，sd_look 不该暴露（2026-12-15）。"""

    def test_tool_not_registered_when_disabled(self) -> None:
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        body = src.split("def build_sd_tools", 1)[1]
        self.assertIn("if _self_check_enabled(plugin):", body)
        self.assertIn("tools.append(SdLookTool(plugin=plugin))", body)

    def test_catalog_skips_sd_look_when_disabled(self) -> None:
        src = (PLUGIN_ROOT / "core" / "toolbox.py").read_text(encoding="utf-8")
        self.assertIn('if name == "sd_look" and not getattr(settings, "sd_self_check", True):', src)

    def test_disabled_message_does_not_mention_sd_look(self) -> None:
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        self.assertIn("（自检已关闭：只看得到文件路径，看不到画面内容）", src)
        self.assertNotIn("需要自己用 sd_look 看", src)

    def test_request_level_sync(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("self._sync_sd_look_tool(req)", src)
        body = src.split("def _sync_sd_look_tool", 1)[1].split("async def _capture_injected_memories", 1)[0]
        for needle in ("!= \"sd_look\"", "sd_look", "dataclasses.replace", "SdLookTool"):
            self.assertIn(needle, body)


class HobbyMergeToggleTests(unittest.TestCase):
    """爱好轮标记并进对话的开关（2026-12-14）。"""

    def _run(self, *, merging: bool, topic: str, when_iso: str, current_topic: str, current_next: str):
        from types import SimpleNamespace
        from datetime import datetime, timedelta, timezone

        from core import decide as decide_mod
        from core import jobs as jobs_mod
        from core import timeutil

        calls = []

        class _Scheduler:
            def set_wake(self, umo, when, kind=None):
                calls.append((umo, when, kind))
                return when

        settings = SimpleNamespace(
            merge_hobby_topic_into_dialogue=merging,
            merge_hobby_time_into_dialogue=True,
            topic_merge_similarity=0.7,
        )
        log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
        engine = SimpleNamespace(settings=settings, scheduler=_Scheduler(), log=log)

        now = datetime(2026, 12, 14, 22, 0, tzinfo=timezone(timedelta(hours=8)))
        when = datetime.fromisoformat(when_iso)
        jobs = jobs_mod.ensure_jobs({})
        jobs["dialogue"]["topic"] = current_topic
        jobs["dialogue"]["next_at"] = current_next
        session = {}
        out = decide_mod.DecisionEngine._merge_dialogue_topic(
            engine, jobs, topic, now, hobby_when=when, umo="u", session=session
        )
        return out, jobs, calls, session

    def test_off_replaces_topic_and_time(self) -> None:
        out, jobs, calls, session = self._run(
            merging=False, topic="新的爱好任务", when_iso="2026-12-14T23:30:00+08:00",
            current_topic="旧的对话话题", current_next="2026-12-14T22:30:00+08:00",
        )
        self.assertEqual(out, "新的爱好任务")
        self.assertEqual(jobs["dialogue"]["topic"], "新的爱好任务")
        self.assertEqual(jobs["dialogue"]["topic_from"], "hobby_marker")
        # 时间被完全覆盖（即使更晚）
        self.assertEqual(jobs["dialogue"]["next_at"], "2026-12-14T23:30:00+08:00")
        self.assertEqual(jobs["dialogue"]["time_from"], "hobby_marker")
        self.assertEqual(len(calls), 1)
        self.assertEqual(session.get("next_wake_at"), "2026-12-14T23:30:00+08:00")

    def test_on_keeps_merge_and_earlier_only(self) -> None:
        out, jobs, calls, _ = self._run(
            merging=True, topic="全新爱好任务", when_iso="2026-12-14T23:30:00+08:00",
            current_topic="旧的对话话题", current_next="2026-12-14T22:30:00+08:00",
        )
        # 合并：旧话题还在
        self.assertIn("旧的对话话题", out)
        self.assertIn("全新爱好任务", out)
        # 时间只许提前：更晚的不生效
        self.assertEqual(jobs["dialogue"]["next_at"], "2026-12-14T22:30:00+08:00")
        self.assertEqual(calls, [])

    def test_on_earlier_time_applies(self) -> None:
        out, jobs, calls, _ = self._run(
            merging=True, topic="全新爱好任务", when_iso="2026-12-14T22:10:00+08:00",
            current_topic="旧的对话话题", current_next="2026-12-14T22:30:00+08:00",
        )
        self.assertEqual(jobs["dialogue"]["next_at"], "2026-12-14T22:10:00+08:00")
        self.assertEqual(len(calls), 1)

    def test_panel_and_schema_wired(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="cfg-hobby-merge"', html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("mind.merge_hobby_topic_into_dialogue", js)
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"mind.merge_hobby_topic_into_dialogue"', api)
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        self.assertIn("merge_hobby_topic_into_dialogue", schema["mind"]["items"])


class ReplyFallbackConfigTests(unittest.TestCase):
    """回复标记兜底记账：可配置延时 + 开关（2026-12-16）。"""

    def test_defaults(self) -> None:
        from core.settings import DEFAULTS

        self.assertIn("reply_fallback_record", DEFAULTS["mind"])
        self.assertTrue(DEFAULTS["mind"]["reply_fallback_record"])
        self.assertEqual(DEFAULTS["mind"]["reply_fallback_delay_seconds"], 120)

    def test_settings_bounds(self) -> None:
        from core.settings import Settings

        class Cfg(dict):
            pass

        s = Settings(Cfg({"mind": {"reply_fallback_record": False, "reply_fallback_delay_seconds": 5}}))
        self.assertFalse(s.reply_fallback_record)
        self.assertEqual(s.reply_fallback_delay_seconds, 10)   # clamp 下限
        s2 = Settings(Cfg({"mind": {"reply_fallback_delay_seconds": 99999}}))
        self.assertEqual(s2.reply_fallback_delay_seconds, 1800)  # clamp 上限
        s3 = Settings(Cfg({"mind": {}}))
        self.assertTrue(s3.reply_fallback_record)
        self.assertEqual(s3.reply_fallback_delay_seconds, 120)

    def test_main_uses_settings(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        body = src.split("async def _fallback_record", 1)[1].split("async def ", 1)[0]
        self.assertIn("self.settings.reply_fallback_delay_seconds", body)
        self.assertNotIn("asyncio.sleep(15)", body)
        stash = src.split("def _stash_pending_reply", 1)[1].split("async def _fallback_record", 1)[0]
        self.assertIn("self.settings.reply_fallback_record", stash)

    def test_panel_and_schema(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="cfg-reply-fallback"', 'id="cfg-reply-fallback-delay"'):
            self.assertIn(needle, html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"mind.reply_fallback_record"', js)
        self.assertIn('"mind.reply_fallback_delay_seconds"', js)
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"mind.reply_fallback_delay_seconds"', api)
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        self.assertIn("reply_fallback_record", schema["mind"]["items"])
        self.assertEqual(schema["mind"]["items"]["reply_fallback_delay_seconds"]["default"], 120)


class EmptyReplyRescueTests(unittest.TestCase):
    """provider 返回空正文（全进 reasoning）时的兜底（2026-12-12）。"""

    def test_defaults(self) -> None:
        from core.settings import DEFAULTS

        self.assertIn("empty_reply_rescue", DEFAULTS["mind"])
        self.assertTrue(DEFAULTS["mind"]["empty_reply_rescue"])
        self.assertEqual(DEFAULTS["mind"]["empty_reply_rescue_attempts"], 2)

    def test_hook_registered_last(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("@filter.on_llm_response(priority=-1000003)", src)
        self.assertIn("async def rescue_empty_reply", src)
        # 每轮只兜底一次
        self.assertIn("_pmind_rescued_empty_reply", src)

    def test_guards(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        body = src.split("async def rescue_empty_reply", 1)[1].split("async def _retry_empty_reply", 1)[0]
        for needle in ("is_chunk", "tools_call_name", "completion_text", "empty_reply_rescue"):
            self.assertIn(needle, body)

    def test_retry_reuses_request(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        body = src.split("async def _retry_empty_reply", 1)[1].split("async def _chat_provider_for", 1)[0]
        for needle in ("system_prompt", "contexts", "image_urls", "text_chat", "llm_timeout_seconds"):
            self.assertIn(needle, body)
        # 请求要留存
        self.assertIn("self._last_request[umo] = req", src)

    def test_chain_restored(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("resp.result_chain = _message_chain(text)", src)
        helper = src.split("def _message_chain", 1)[1][:400]
        self.assertIn("MessageChain", helper)
        self.assertIn("Plain", helper)


class WakeRecordToLivingMemoryTests(unittest.TestCase):
    """主动唤醒进 LivingMemory 会话库：只记助手正文（2026-12-11）。"""

    def test_setting_defaults_on(self) -> None:
        from core.settings import DEFAULTS, Settings

        self.assertIn("record_to_livingmemory", DEFAULTS["wake"])
        self.assertTrue(DEFAULTS["wake"]["record_to_livingmemory"])

    def test_wake_event_gets_record_marker(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('extras["lm_record_wake"] = True', src)
        self.assertIn("self.settings.record_to_livingmemory", src)

    def test_patch_touches_both_targets(self) -> None:
        from core import lm_patch

        names = [edit["path"].as_posix() for edit in lm_patch.PATCHES["record-wake"]]
        self.assertEqual(
            names,
            ["core/astrbot_compat.py", "core/managers/conversation_manager.py"],
        )
        # 补丁要能幂等：marker 与 old 片段都存在
        for edit in lm_patch.PATCHES["record-wake"]:
            self.assertTrue(edit["marker"])
            self.assertTrue(edit["old"])
            self.assertIn(edit["marker"], edit["new"])

    def test_patch_blocks_only_user_side(self) -> None:
        from core import lm_patch

        conv = [e for e in lm_patch.PATCHES["record-wake"] if e["path"].name == "conversation_manager.py"][0]
        self.assertIn('if role == "user":', conv["new"])
        self.assertIn("跳过主动唤醒的用户侧文本", conv["new"])

    def test_patch_skips_synthetic_when_marked(self) -> None:
        from core import lm_patch

        compat = [e for e in lm_patch.PATCHES["record-wake"] if e["path"].name == "astrbot_compat.py"][0]
        self.assertIn("def wake_record_requested", compat["new"])
        self.assertIn("return False", compat["new"])


class InjectedMemoryTests(unittest.TestCase):
    """面板「最近一轮注入的记忆」：只抓记忆块，不抓平台流水（2026-12-11）。"""

    class _Req:
        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    def test_extract_from_extra_parts(self) -> None:
        from core.injected_memory import extract_memory_blocks

        req = self._Req(
            extra_user_content_parts=[
                {"type": "text", "text": "普通对话流水"},
                {"type": "text", "text": "<RAG-Faiss-Memory>记忆 #1 她说要吃西瓜</RAG-Faiss-Memory>"},
            ]
        )
        got = extract_memory_blocks(req)
        self.assertEqual(got["count"], 1)
        self.assertIn("她说要吃西瓜", got["blocks"][0])
        self.assertNotIn("普通对话流水", "".join(got["blocks"]))

    def test_extract_from_system_prompt_and_messages(self) -> None:
        from core.injected_memory import extract_memory_blocks

        req = self._Req(
            system_prompt="<memory>早期记忆 A</memory>",
            messages=[{"role": "user", "content": [{"type": "text", "text": "<RAG-Faiss-Memory>B</RAG-Faiss-Memory>"}]}],
        )
        got = extract_memory_blocks(req)
        self.assertEqual(got["count"], 2)
        self.assertEqual(sorted(got["sources"]), ["messages", "system_prompt"])

    def test_no_memory_returns_zero(self) -> None:
        from core.injected_memory import extract_memory_blocks

        got = extract_memory_blocks(self._Req(system_prompt="就只有人格和流水"))
        self.assertEqual(got["count"], 0)
        self.assertEqual(got["blocks"], [])

    def test_capture_runs_in_last_hook(self) -> None:
        """记忆注入可能排在我们后面：抓取必须放在极小 priority 的独立钩子里。"""
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("@filter.on_llm_request(priority=-1000002)", src)
        # inject_wake_hint 里不许再直接抓（那时 LivingMemory 可能还没注入）
        body = src.split("async def inject_wake_hint", 1)[1].split("@filter.on_llm_request", 1)[0]
        self.assertNotIn("await self._capture_injected_memories(event, req)", body)

    def test_render_skips_when_unchanged(self) -> None:
        """20 秒整页刷新不许把记忆区的滚动位置拽回顶部：内容没变就跳过重绘。"""
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        body = js.split("function renderMemories", 1)[1].split("function renderTemp", 1)[0]
        self.assertIn("box.dataset.signature", body)
        self.assertIn("if (box.dataset.signature === signature) return;", body)

    def test_render_reads_sessions_layer(self) -> None:
        """last_memories 在 sessions[] 里；JS 不能只看顶层（2026-12-11 的坑）。"""
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function pickLastMemories", js)
        body = js.split("function pickLastMemories", 1)[1].split("function renderMemories", 1)[0]
        self.assertIn("data.sessions", body)
        self.assertIn("last_memories", body)
        # renderMemories 必须走 pickLastMemories，而不是直接读 data.last_memories
        render_body = js.split("function renderMemories", 1)[1][:400]
        self.assertIn("pickLastMemories(data)", render_body)
        self.assertNotIn("(data && data.last_memories) || {}", render_body)

    def test_panel_and_state_wired(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="fold-memories"', html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function renderMemories", js)
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"last_memories"', api)
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("_capture_injected_memories", src)


class HobbyInboxTests(unittest.TestCase):
    """爱好投喂区：面板拖文件 → 每轮爱好先读（2026-12-07 新增）。"""

    def test_save_and_list(self) -> None:
        import base64
        import tempfile
        from core import hobby_inbox as H

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            res = H.save_file(base, "计划.md", base64.b64encode("先看 SG10-2".encode()).decode())
            self.assertTrue(res["ok"], res)
            rows = H.list_files(base)
            self.assertEqual([r["name"] for r in rows], ["计划.md"])
            self.assertIn("计划.md", H.prompt_block(base))
            self.assertTrue(H.delete_file(base, "计划.md")["ok"])
            self.assertEqual(H.list_files(base), [])

    def test_reject_bad_input(self) -> None:
        import base64
        import tempfile
        from core import hobby_inbox as H

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertFalse(H.save_file(base, "a.exe", base64.b64encode(b"MZ").decode())["ok"])
            self.assertFalse(H.save_file(base, "../../etc/passwd.md", "")["ok"])
            ok = H.save_file(base, "../逃逸.md", base64.b64encode("x".encode()).decode())
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["name"], "逃逸.md")   # 路径成分被剥掉

    def test_prompt_block_empty_when_no_files(self) -> None:
        import tempfile
        from core import hobby_inbox as H

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(H.prompt_block(Path(tmp)), "")

    def test_state_and_routes_wired(self) -> None:
        src = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn("hobby_files", src)
        self.assertIn('("hobby/upload"', src)
        self.assertIn('("hobby/file/delete"', src)
        self.assertIn("hobby.inbox_enabled", src)

    def test_hobby_block_injects_inbox(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("hobby_inbox", src)
        self.assertIn("prompt_block(", src)

    def test_temp_countdown_in_panel(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function tempCountdown", js)
        self.assertIn("temp-cd", js)
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="hobby-drop"', html)


class CountdownTickTests(unittest.TestCase):
    """面板倒计时要每秒跳（2026-12-04 反馈：20 秒才变一次）。"""

    def test_tick_uses_data_target(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn('data-role="countdown"', js)
        self.assertIn("data-target", js)
        # tick 里必须真的重算，而不是空函数
        body = js.split("function tickCountdown()", 1)[1].split("async function load", 1)[0]
        self.assertIn("humanCountdown", body)
        self.assertIn("Date.now()", body)
        self.assertNotIn("if (!nodes.length) return;\n  }", body)


class NoticeEventGuardTests(unittest.TestCase):
    """QQ 通知事件（戳一戳/群通知）不能当成"用户来了"（2026-12-04 12:38 那次被误触发）。"""

    def test_post_type_guard(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('post_type = str(raw.get("post_type") or "").strip()', src)
        self.assertIn('if post_type and post_type != "message":', src)

    def test_empty_event_skipped(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("空事件（通知/心跳）不算用户说话", src)

    def test_no_postpone_left(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("cancel_reschedule_minutes", src)
        self.assertNotIn("顺延到", src)


class PanelPatchWhitelistTests(unittest.TestCase):
    """面板上能编辑的每个键都必须在 CONFIG_PATCH_WHITELIST 里，否则保存报"没有可修改的配置项"。"""

    def test_sd_keys_whitelisted(self) -> None:
        src = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        block = src.split("CONFIG_PATCH_WHITELIST = {", 1)[1].split("}", 1)[0]
        for key in (
            "mind.sd_tool_description",
            "mind.sd_self_markers",
            "mind.sd_self_positive",
            "mind.sd_self_negative",
            "mind.sd_self_size",
            "mind.sd_self_steps",
            "mind.sd_self_cfg",
        ):
            self.assertIn(key, block, f"{key} 不在白名单里")

    def test_panel_inputs_all_whitelisted(self) -> None:
        """app.js 里 patch 的每个键都要在白名单里。"""
        import re

        src = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        block = src.split("CONFIG_PATCH_WHITELIST = {", 1)[1].split("}", 1)[0]
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        keys = set(re.findall(r'"(mind\.[a-z_0-9]+)"\s*:', js))
        missing = sorted(k for k in keys if k not in block)
        self.assertEqual(missing, [], f"面板会提交但不在白名单：{missing}")


class PanelScriptIdTests(unittest.TestCase):
    """app.js 里 getElementById 的 id 必须都存在于 index.html。

    2026-12-04 面板整页空白就是 `saveSdExample` / `cfg-sd-prompt-example` 改名后漏改导致的
    ReferenceError；这条测试专门拦这类"改名改一半"。
    """

    def test_all_ids_exist(self) -> None:
        import re

        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        ids = sorted(set(re.findall(r'getElementById\("([^"]+)"\)', js)))
        missing = [name for name in ids if f'id="{name}"' not in html]
        self.assertEqual(missing, [], f"app.js 引用了不存在的元素：{missing}")

    def test_no_stale_variable_aliases(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("SdExample", js)


class WakeHintScopeTests(unittest.TestCase):
    """wake_hint 只在对话轮注入；爱好轮/临时轮不注入。"""

    def test_dialogue_only_guard(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn(
            "if template and kind == jobs_mod.KIND_DIALOGUE:", src
        )

    def test_schema_says_dialogue_only(self) -> None:
        import json
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        hint = schema["mind"]["items"]["wake_hint"]["hint"]
        self.assertIn("对话轮", hint)
        self.assertIn("爱好轮", hint)

    def test_panel_label_mentions_dialogue_only(self) -> None:
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn("wake_hint（仅对话轮唤醒注入）", html)


class WakePromptTests(unittest.TestCase):
    """到点唤醒的 prompt 模板（mind.wake_prompt）可改，且有占位符约定。"""

    def test_default_template(self) -> None:
        self.assertEqual(make_settings().wake_prompt, "[系统唤醒] 主动心智·{label}到点")

    def test_custom_template_and_fallback(self) -> None:
        s = make_settings(**{"mind.wake_prompt": "  到点了，回来看一眼（{label}）  "})
        self.assertEqual(s.wake_prompt, "到点了，回来看一眼（{label}）")
        # 空值回退默认
        self.assertEqual(make_settings(**{"mind.wake_prompt": "   "}).wake_prompt, "[系统唤醒] 主动心智·{label}到点")

    def test_placeholders_documented_in_schema(self) -> None:
        import json
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        item = schema["mind"]["items"]["wake_prompt"]
        for token in ("{label}", "{kind}", "{note}", "{link}"):
            self.assertIn(token, item["hint"])
        self.assertIn("wake_prompt", (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8"))


class ServeSessionsTests(unittest.TestCase):
    """会话白名单：只服务指定会话，空 umo 不再回退到别的会话。"""

    def test_default_is_unrestricted(self) -> None:
        self.assertEqual(make_settings().serve_sessions, [])

    def test_parse_multiline_and_comma(self) -> None:
        s = make_settings(**{"mind.serve_sessions": "a:1\nb:2，c:3, d:4"})
        self.assertEqual(s.serve_sessions, ["a:1", "b:2", "c:3", "d:4"])

    def test_plugin_has_allowlist_helpers(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("def is_served(self, umo: str) -> bool:", src)
        self.assertIn("def _session_error(self, umo: str)", src)
        # 不许再回退到“第一个会话”
        self.assertNotIn("next(iter(self.store.all_sessions()", src)

    def test_guards_present(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("if not self.is_served(umo):", src)
        self.assertIn("_session_error(umo)", src)


class CatchUpDelayTests(unittest.TestCase):
    """补跑延迟：0-60 分钟，越界钳制。"""

    def test_default_zero(self) -> None:
        self.assertEqual(make_settings().catch_up_delay_minutes, 0)

    def test_custom_and_clamp(self) -> None:
        self.assertEqual(make_settings(**{"wake.catch_up_delay_minutes": 15}).catch_up_delay_minutes, 15)
        self.assertEqual(make_settings(**{"wake.catch_up_delay_minutes": 99}).catch_up_delay_minutes, 60)
        self.assertEqual(make_settings(**{"wake.catch_up_delay_minutes": -5}).catch_up_delay_minutes, 0)


class AggregateSettingTests(unittest.TestCase):
    """连发聚合：文字/图片双窗口 + 上限，取代旧的 debounce_seconds。"""

    def test_defaults(self) -> None:
        s = make_settings()
        self.assertTrue(s.aggregate_enabled)
        self.assertEqual(s.text_window_seconds, 3.0)
        self.assertEqual(s.image_window_seconds, 8.0)
        self.assertEqual(s.max_wait_seconds, 30.0)

    def test_custom_and_clamped(self) -> None:
        s = make_settings(**{
            "basic.text_window_seconds": 0,
            "basic.image_window_seconds": 12,
            "basic.max_wait_seconds": 45,
            "basic.aggregate_enabled": "false",
        })
        self.assertEqual(s.text_window_seconds, 0.0)
        self.assertEqual(s.image_window_seconds, 12.0)
        self.assertEqual(s.max_wait_seconds, 45.0)
        self.assertFalse(s.aggregate_enabled)

    def test_hook_defined_on_plugin_class(self) -> None:
        """钩子必须在主类里（注册器只扫类自身方法），不能只放在 mixin。"""
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("async def aggregate_user_messages", src)
        self.assertIn("filter.event_message_type(filter.EventMessageType.ALL, priority=1)", src)


@unittest.skipUnless(HAS_ASTRBOT, "需要 AstrBot 运行时可导入")
class FlowContentDecodeTests(unittest.TestCase):
    """平台流水里的序列化内容必须还原成纯文本（曾导致面板显示一堆 \\uXXXX 乱码）。"""

    def test_platform_wrapped_message_decoded(self) -> None:
        raw = '{"type": "bot", "message": [{"type": "plain", "text": "你再不动我就钻桌底"}]}'
        self.assertEqual(flow.content_to_text(raw), "你再不动我就钻桌底")

    def test_plain_text_untouched(self) -> None:
        self.assertEqual(flow.content_to_text("普通中文不该被动"), "普通中文不该被动")

    def test_simple_dict_text_key(self) -> None:
        self.assertEqual(flow.content_to_text('{"text": "简单形态"}'), "简单形态")

    def test_think_is_skipped(self) -> None:
        self.assertEqual(flow.content_to_text('{"type": "think", "text": "思考中"}'), "")

    def test_list_of_parts_joined(self) -> None:
        raw = [{"type": "plain", "text": "第一段"}, {"type": "plain", "text": "第二段"}]
        self.assertEqual(flow.content_to_text(raw), "第一段\n第二段")

    def test_records_to_items_uses_clean_text(self) -> None:
        records = [
            {"role": "assistant", "content": '{"type": "bot", "message": [{"type": "plain", "text": "我说话了"}]}'},
        ]
        items = flow.records_to_items(records)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].text, "我说话了")


class DialogueCycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_spoke_creates_dialogue_job_and_no_auto_memory(self) -> None:
        """对话周期：说了话就必须排对话作业；记忆由她自己决定，不自动写。"""
        script = [
            {
                "act": True,
                "reason": "他刚提到晚上没吃饭，问一句",
                "thought": "别太啰嗦",
                "steps": [],
                "message": "晚饭吃了没",
                "dialogue_next_at": "+90m",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="user_message", spoke_before=True)
                self.assertEqual(h.sent, ["晚饭吃了没"])
                self.assertEqual(h.memory_calls, [])
                self.assertEqual(trace["memory"].get("reason"), "model_decides")
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)
                self.assertEqual(trace["context_stats"]["requests"], 1)
                self.assertEqual(trace["context_stats"]["persona_units"], 1)
                self.assertEqual(trace["context_stats"]["flow_units"], 1)
                self.assertIn("schedule:dialogue", h.scheduler.order)

    async def test_dialogue_memory_when_model_calls_tool(self) -> None:
        """对话周期若她自己调了 memorize 工具，就记为"她写的"。"""
        settings = make_settings()
        script = [
            {
                "act": True,
                "reason": "记一下",
                "steps": [
                    {
                        "tool": settings.memory_tool_name,
                        "args": {"memory": "他今天没吃饭"},
                    }
                ],
                "message": "记得吃饭",
                "dialogue_next_at": "+60m",
            }
        ]
        tool = SimpleNamespace(name=settings.memory_tool_name, description="d", parameters={}, active=True)

        async def fake_steps(context, settings_, *, steps, log=None, event=None):
            return [{"tool": settings_.memory_tool_name, "ok": True, "result": '{"memorized": true}'}]

        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, settings=settings, tools=[tool]) as h:
                with mock.patch.object(decide_mod.toolbox, "execute_steps", fake_steps):
                    trace = await h.engine.run(
                        UMO, jobs_mod.KIND_DIALOGUE, trigger="user_message", spoke_before=True
                    )
                self.assertEqual(h.memory_calls, [])
                self.assertEqual(trace["memory"].get("by"), "model_tool")

    async def test_cron_failure_reschedules_with_default(self) -> None:
        """断网/模型失败：对话 cron 也要按随机区间留下下一次，不能变成"未安排"。"""
        settings = make_settings(
            **{"wake.min_interval_minutes": 119, "wake.max_interval_minutes": 121}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:  # 空脚本 → 模型调用失败
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(
                    timeutil.now(TZ) - timedelta(seconds=1)
                )
                session["silent_wake_count"] = 2
                trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="dialogue_cron")
                self.assertTrue(trace.get("retry_due_to_error"))
                self.assertEqual(
                    h.store.session(UMO)["silent_wake_count"], 2  # 失败不推进计数
                )
                job = h.store.session(UMO)["jobs"]["dialogue"]
                self.assertIsNotNone(job["next_at"])
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 120, delta=3)

    async def test_cron_failure_ignores_cap(self) -> None:
        """已到连续上限时，失败重试仍要留下下一次（否则断网几次就永久停摆）。"""
        settings = make_settings(**{"limit.max_consecutive_wakes": 1})
        session_override = {"silent_wake_count": 9, "user_replied_since_last_wake": False}
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings, session_override=session_override) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="dialogue_cron")
                self.assertNotEqual(trace.get("schedule_blocked"), "consecutive_limit_reached")
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)

    async def test_hobby_failure_reschedules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, []) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertTrue(trace.get("retry_due_to_error"))
                self.assertIn((UMO, jobs_mod.KIND_HOBBY, None), h.scheduler.jobs)

    async def test_cron_always_reschedules_even_without_message(self) -> None:
        """对话周期改成"触发就必须更新"：静默也要排下一次。"""
        script = [
            {
                "act": False,
                "reason": "刚聊完，先不打扰",
                "steps": [],
                "message": None,
                "memory": "",
                "dialogue_next_at": "+40m",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(
                    timeutil.now(TZ) - timedelta(seconds=1)
                )
                session["next_wake_at"] = session["jobs"]["dialogue"]["next_at"]
                trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="dialogue_cron")
                self.assertEqual(h.sent, [])
                self.assertEqual(trace.get("act"), False)
                # 到点被消费后立刻排新的（触发就必须更新）
                job = h.store.session(UMO)["jobs"]["dialogue"]
                self.assertIsNotNone(job["next_at"])
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)
                self.assertEqual(trace.get("next_from"), "model")

    async def test_record_only_marks_action_and_reply(self) -> None:
        """主 Agent 说了话：轨迹要记成 act=True / message_sent=True / message_source=main_agent。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, []) as h:
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    next_at_hint="+50m",
                    main_reply_text="（端着碗）吃你的饭，别问东问西。",
                )
                self.assertIs(trace.get("act"), True)
                self.assertIs(trace.get("message_sent"), True)
                self.assertEqual(trace.get("message_source"), "main_agent")
                self.assertIn("别问东问西", trace.get("message") or "")
                session = h.store.session(UMO)
                self.assertIn("别问东问西", session.get("last_sent_message") or "")
                self.assertIsNotNone(session.get("last_sent_at"))
                self.assertEqual(h.requests, [])

    async def test_record_only_uses_tool_time_if_agent_set_it(self) -> None:
        """她这轮自己调了 pmind_schedule(kind=dialogue)：用她定的时间，标 next_from=tool。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, []) as h:
                now = timeutil.now(TZ)
                session = h.store.session(UMO)
                session["last_user_message_at"] = timeutil.iso(now - timedelta(seconds=5))
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(now + timedelta(days=2))
                session["jobs"]["dialogue"]["updated_at"] = timeutil.iso(now - timedelta(seconds=2))
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    main_reply_text="行，明天见。",
                )
                self.assertEqual(trace.get("next_from"), "tool")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                # 两天 > 默认 max(1440m)，说明没被 clamp 改写
                self.assertGreater((scheduled - now).total_seconds(), 24 * 3600)
                self.assertEqual(h.requests, [])

    def test_dialogue_set_by_tool_detection(self) -> None:
        from core.decide import DecisionEngine

        now = timeutil.now(TZ)
        session = {"last_user_message_at": timeutil.iso(now - timedelta(seconds=3))}
        fresh = {
            "dialogue": {
                "next_at": timeutil.iso(now + timedelta(hours=2)),
                "updated_at": timeutil.iso(now - timedelta(seconds=1)),
            }
        }
        stale = {
            "dialogue": {
                "next_at": timeutil.iso(now + timedelta(hours=2)),
                "updated_at": timeutil.iso(now - timedelta(hours=5)),
            }
        }
        self.assertIsNotNone(DecisionEngine._dialogue_set_by_tool(session, fresh))
        self.assertIsNone(DecisionEngine._dialogue_set_by_tool(session, stale))

    async def test_record_only_makes_no_model_call(self) -> None:
        """A 模式：不调用模型、不发消息，只按标记/默认间隔排下一次。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, []) as h:  # 没有脚本 → 若调用模型会立刻失败
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    next_at_hint="+70m",
                )
                self.assertEqual(h.requests, [])  # 一次模型调用都没有
                self.assertEqual(h.sent, [])
                self.assertTrue(trace.get("record_only"))
                self.assertEqual(trace.get("next_from"), "reply_marker")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 70, delta=3)

    async def test_missing_marker_uses_random_range(self) -> None:
        """没给时间 → 随机兜底，落在用户设定区间内。"""
        settings = make_settings(
            **{"wake.min_interval_minutes": 60, "wake.max_interval_minutes": 61}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    main_reply_text="说完了。",
                )
                self.assertEqual(trace.get("next_from"), "random_fallback")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 60, delta=2)

    async def test_scheduling_clears_pending_marker(self) -> None:
        """一旦排定了时间，就清掉"等待回复"标记 → 宽限期任务不会再补垫。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                session = h.store.session(UMO)
                session["wake_pending_at"] = timeutil.iso(timeutil.now(TZ))
                trace = h.store.new_trace(UMO, "user_message", jobs_mod.KIND_DIALOGUE)
                h.engine._schedule_dialogue(
                    UMO, "+40m", trace, now=timeutil.now(TZ), bypass_limit=True
                )
                self.assertIsNone(h.store.session(UMO).get("wake_pending_at"))

    async def test_provisional_skips_when_future_time_exists(self) -> None:
        """只在没有未来时间时才垫：已有未来时间必须原样保留（不许提前）。"""
        settings = make_settings(
            **{"mind.provisional_enabled": True, "wake.min_interval_minutes": 1, "wake.max_interval_minutes": 10}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                session = h.store.session(UMO)
                future = timeutil.now(TZ) + timedelta(hours=2)
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(future)
                result = await h.engine.provisional_schedule(UMO, jobs_mod.KIND_DIALOGUE)
                self.assertIsNone(result)  # 不垫
                self.assertEqual(
                    h.store.session(UMO)["jobs"]["dialogue"]["next_at"],
                    timeutil.iso(future),  # 未来时间没被动过
                )
                self.assertNotIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)

    async def test_provisional_schedule_prevents_unset(self) -> None:
        """交还主 Agent 时先垫保底时间：回复没发出来也不会变"未安排"。"""
        settings = make_settings(**{"wake.min_interval_minutes": 19, "wake.max_interval_minutes": 21})
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["next_at"] = None
                target = await h.engine.provisional_schedule(UMO, jobs_mod.KIND_DIALOGUE)
                self.assertIsNotNone(target)
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)
                job = h.store.session(UMO)["jobs"]["dialogue"]
                self.assertIsNotNone(job["next_at"])
                self.assertTrue(job.get("provisional"))
                delta = (timeutil.from_iso(job["next_at"]) - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 20, delta=2)

    async def test_skip_once_keeps_job_alive_and_clears_topic(self) -> None:
        """仅取消本次：清时间与话题，但作业不终止；用户下次发言能重新排上。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(timeutil.now(TZ))
                session["jobs"]["dialogue"]["topic"] = "旧话题"
                session["jobs"]["dialogue"]["topic_at"] = timeutil.iso(timeutil.now(TZ))

                # 仅取消本次 = 撤掉排程 + 清 next_at/话题，但 cancelled 保持 False
                h.scheduler.cancel(UMO, kind=jobs_mod.KIND_DIALOGUE)
                session["jobs"]["dialogue"]["next_at"] = None
                session["jobs"]["dialogue"]["topic"] = None
                session["jobs"]["dialogue"]["topic_at"] = None

                self.assertFalse(session["jobs"]["dialogue"].get("cancelled"))
                self.assertIsNone(session["jobs"]["dialogue"].get("next_at"))
                self.assertIsNone(session["jobs"]["dialogue"].get("topic"))

                # 下一次用户发言照常排新时间（没被终止挡住）
                trace = h.store.new_trace(UMO, "user_message", jobs_mod.KIND_DIALOGUE)
                h.engine._schedule_dialogue(
                    UMO, "+30m", trace, now=timeutil.now(TZ), bypass_limit=True
                )
                self.assertIsNotNone(
                    h.store.session(UMO)["jobs"]["dialogue"].get("next_at")
                )

    async def test_topic_from_recorded_for_tool_and_marker(self) -> None:
        """话题来源要能区分标记 / 工具 / 面板（写入 topic_from）。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                # 标记路径
                trace = await h.engine.record_main_agent_reply(
                    UMO, kind=jobs_mod.KIND_DIALOGUE, text="嗯", marker="+20m|标记写的话题"
                )
                session = h.store.session(UMO)
                self.assertEqual(session["jobs"]["dialogue"].get("topic"), "标记写的话题")
                self.assertEqual(session["jobs"]["dialogue"].get("topic_from"), "marker")
                self.assertEqual(trace.get("topic_from"), "marker")

    async def test_hobby_intent_syncs_watch_part(self) -> None:
        """计划里写 P2，目标视频要跟着变成 ?p=2（否则投递还看旧的P3）。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                session = h.store.session(UMO)
                session["jobs"]["hobby"]["watch_url"] = "https://www.bilibili.com/video/BV14x4y1s7v7/?p=3"
                session["jobs"]["hobby"]["watch_part"] = 3
                target = timeutil.now(TZ) + timedelta(hours=1)
                h.engine._schedule_hobby(
                    UMO,
                    timeutil.iso(target),
                    {"errors": [], "warnings": []},
                    now=timeutil.now(TZ),
                    intent="补SG01-2：用 BV14x4y1s7v7 的第2个P",
                )
                job = h.store.session(UMO)["jobs"]["hobby"]
                self.assertEqual(job.get("watch_part"), 2)
                self.assertTrue(str(job.get("watch_url")).endswith("?p=2"))
                self.assertEqual(job.get("watch_from"), "plan")

    async def test_hobby_marker_merges_into_dialogue_topic(self) -> None:
        """爱好轮结尾的标记要把"下次要做的事"并进对话节奏的下次话题。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["topic"] = "闲聊：问他今天吃没吃"
                await h.engine.record_main_agent_reply(
                    UMO, kind=jobs_mod.KIND_HOBBY, text="这段看完了", marker="+2h|跑 SG03-1 第一段"
                )
                job = h.store.session(UMO)["jobs"]["dialogue"]
                self.assertIn("闲聊：问他今天吃没吃", str(job.get("topic")))
                self.assertIn("跑 SG03-1 第一段", str(job.get("topic")))
                self.assertEqual(job.get("topic_from"), "hobby_marker")
                # 再记一次同样的标记，不该无限叠加
                await h.engine.record_main_agent_reply(
                    UMO, kind=jobs_mod.KIND_HOBBY, text="又说一次", marker="+2h|跑 SG03-1 第一段"
                )
                again = str(h.store.session(UMO)["jobs"]["dialogue"].get("topic"))
                self.assertEqual(again.count("跑 SG03-1 第一段"), 1)

    async def test_hobby_collision_delays_only_five_minutes(self) -> None:
        """爱好与对话撞车：只把爱好这条推后 5 分钟，其它不动。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                now = timeutil.now(TZ)
                collide = now + timedelta(minutes=60)
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(collide)
                session["jobs"]["dialogue"]["topic"] = "闲聊"
                h.scheduler.set_wake(UMO, collide, kind=jobs_mod.KIND_DIALOGUE)
                # 模拟工具把爱好排在同一时刻
                session["jobs"]["hobby"]["next_at"] = timeutil.iso(collide)
                trace = await h.engine.record_main_agent_reply(
                    UMO,
                    kind=jobs_mod.KIND_HOBBY,
                    text="看完了",
                    marker="+60m|跑 SG04-P1",
                )
                hobby_next = timeutil.from_iso(h.store.session(UMO)["jobs"]["hobby"].get("next_at"))
                self.assertIsNotNone(hobby_next)
                self.assertAlmostEqual((hobby_next - collide).total_seconds() / 60, 5, delta=2)
                self.assertEqual(trace.get("collision_shift_minutes"), 5)
                self.assertEqual(trace.get("collision_with"), jobs_mod.KIND_DIALOGUE)
                self.assertIn(
                    "SG04-P1", str(h.store.session(UMO)["jobs"]["dialogue"].get("topic"))
                )

    async def test_hobby_marker_never_delays_dialogue(self) -> None:
        """B 方案：对话本来更早时，爱好标记不许把它推后。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                now = timeutil.now(TZ)
                early = now + timedelta(minutes=20)
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["next_at"] = timeutil.iso(early)
                h.scheduler.set_wake(UMO, early, kind=jobs_mod.KIND_DIALOGUE)
                await h.engine.record_main_agent_reply(
                    UMO, kind=jobs_mod.KIND_HOBBY, text="看完了", marker="+6h|跑 SG05-P1"
                )
                kept = timeutil.from_iso(h.store.session(UMO)["jobs"]["dialogue"].get("next_at"))
                self.assertIsNotNone(kept)
                self.assertAlmostEqual((kept - early).total_seconds(), 0, delta=2)

    async def test_marker_does_not_touch_tool_intent(self) -> None:
        """工具写的长计划不被标记改写；标记只进对话话题。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=make_settings()) as h:
                long_plan = (
                    "跑 SG02-5 收尾：https://www.bilibili.com/video/BV1UZ421T7XV?p=5 "
                    "步骤 1) 核对 page=5 2) 只写站得住的 3) 落台账"
                )
                now = timeutil.now(TZ)
                h.engine._schedule_hobby(
                    UMO,
                    timeutil.iso(now + timedelta(hours=2)),
                    {"errors": [], "warnings": []},
                    now=now,
                    intent=long_plan,
                )
                await h.engine.record_main_agent_reply(
                    UMO, kind=jobs_mod.KIND_HOBBY, text="看完了", marker="+3h|跑 SG02-5 收尾"
                )
                session = h.store.session(UMO)
                self.assertEqual(session["jobs"]["hobby"].get("intent"), long_plan)
                dialogue_topic = str(session["jobs"]["dialogue"].get("topic") or "")
                self.assertIn("跑 SG02-5 收尾", dialogue_topic)

    async def test_hobby_next_comes_from_tool_and_marker_updates_dialogue(self) -> None:
        """新分工：下一轮爱好由 pmind_schedule 落定；结尾标记只更新对话 job。"""
        settings = make_settings(
            **{"hobby.min_interval_minutes": 5, "hobby.max_interval_minutes": 2880}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                now = timeutil.now(TZ)
                session = h.store.session(UMO)
                # 模拟她本轮开头已经用 pmind_schedule 定好了爱好：2 小时后、跑 SG02-5
                session["jobs"]["hobby"]["next_at"] = timeutil.iso(now + timedelta(hours=2))
                session["jobs"]["hobby"]["intent"] = "跑 SG02-5（带 ?p=5 链接）"
                session["jobs"]["hobby"]["intent_from"] = "tool"
                session["hobby_pending_at"] = timeutil.iso(now)
                trace = await h.engine.record_main_agent_reply(
                    UMO,
                    kind=jobs_mod.KIND_HOBBY,
                    text="翻完收藏夹了，挑出 3 个候选。",
                    marker="+6h|晚上问问他今天看的那集怎么样",
                    note="爱好轮到点",
                )
                # 爱好：按工具给的时间，标记不许改
                self.assertEqual(trace.get("next_from"), "tool")
                session = h.store.session(UMO)
                hobby = session["jobs"]["hobby"]
                self.assertIn("SG02-5", hobby.get("intent") or "")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_HOBBY, None)]
                self.assertAlmostEqual(
                    (scheduled - now).total_seconds() / 60, 120, delta=3
                )
                # 对话：被标记排到 +6h，话题也并进来
                dialogue = session["jobs"]["dialogue"]
                self.assertAlmostEqual(
                    (timeutil.from_iso(dialogue.get("next_at")) - now).total_seconds() / 60,
                    360,
                    delta=3,
                )
                self.assertEqual(dialogue.get("time_from"), "hobby_marker")
                self.assertIn("晚上问问他", str(dialogue.get("topic")))

    async def test_hobby_round_without_marker_falls_back_in_hobby_range(self) -> None:
        """爱好轮没给时间：在爱好区间里随机，不是对话区间。"""
        settings = make_settings(
            **{"hobby.min_interval_minutes": 60, "hobby.max_interval_minutes": 61}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                trace = await h.engine.record_main_agent_reply(
                    UMO,
                    kind=jobs_mod.KIND_HOBBY,
                    text="这轮什么都没干成。",
                    marker=None,
                    note="爱好轮到点",
                )
                self.assertEqual(trace.get("next_from"), "random_fallback")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_HOBBY, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 60, delta=3)

    async def test_record_main_agent_reply_books_the_job(self) -> None:
        """主 Agent 到点发言后的记账：act/sent 如实、job 更新、话题清空。"""
        settings = make_settings(
            **{"wake.min_interval_minutes": 10, "wake.max_interval_minutes": 11}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                session = h.store.session(UMO)
                session["jobs"]["dialogue"]["topic"] = "问他睡没睡"
                trace = await h.engine.record_main_agent_reply(
                    UMO,
                    kind=jobs_mod.KIND_DIALOGUE,
                    text="（翻个身）还睁着眼呢。",
                    marker=None,
                    note="到点唤醒",
                )
                self.assertIs(trace.get("act"), True)
                self.assertIs(trace.get("message_sent"), True)
                self.assertEqual(trace.get("message_source"), "main_agent")
                self.assertEqual(trace.get("next_from"), "random_fallback")
                session = h.store.session(UMO)
                self.assertIsNone(session["jobs"]["dialogue"]["topic"])  # 话题用完即清
                self.assertIsNotNone(session["jobs"]["dialogue"]["next_at"])

    async def test_marker_none_falls_back_to_random(self) -> None:
        """none 已废弃：当作没给时间 → 在配置区间内随机兜底。"""
        settings = make_settings(
            **{"wake.min_interval_minutes": 30, "wake.max_interval_minutes": 31}
        )
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    next_at_hint="none",
                    main_reply_text="谁要主动找你。",
                )
                self.assertEqual(trace.get("next_from"), "random_fallback")
                self.assertEqual(trace.get("fallback_range"), [30, 31])
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 30, delta=2)

    async def test_record_only_suppresses_message_but_schedules(self) -> None:
        """A 模式绝不发第二条消息，也不调模型；缺时间就随机兜底。"""
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, []) as h:
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    main_reply_text="（把碗一推）吃你的。",
                )
                self.assertEqual(h.sent, [])  # 从不说第二句
                self.assertEqual(h.requests, [])  # 一次模型都不调
                self.assertEqual(trace.get("next_from"), "random_fallback")
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)

    async def test_marker_time_wins_over_model(self) -> None:
        """回复标记里的时间优先于模型自己给的 dialogue_next_at。"""
        script = [
            {
                "act": False,
                "reason": "记账",
                "steps": [],
                "message": None,
                "dialogue_next_at": "+180m",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                trace = await h.engine.run(
                    UMO,
                    jobs_mod.KIND_DIALOGUE,
                    trigger="user_message",
                    spoke_before=True,
                    record_only=True,
                    next_at_hint="+45m",
                )
                self.assertEqual(trace.get("next_from"), "reply_marker")
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_DIALOGUE, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 45, delta=3)

    async def test_tools_trigger_second_request(self) -> None:
        script = [
            {
                "act": True,
                "reason": "先看看她最近在追什么",
                "steps": [{"tool": "bilibili_read", "args": {"keyword": "香锅"}}],
                "message": "草稿",
                "memory": "看了视频",
                "dialogue_next_at": "+60m",
            },
            {"message": "刚看到你追的那部更新了", "memory": "看了视频并告诉她更新了"},
        ]
        tool = SimpleNamespace(name="bilibili_read", description="d", parameters={}, active=True)
        executed: list[dict] = []

        async def fake_steps(context, settings, *, steps, log=None, event=None):
            executed.extend(steps)
            return [{"tool": "bilibili_read", "ok": True, "result": "视频列表"}]

        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, tools=[tool]) as h:
                with mock.patch.object(decide_mod.toolbox, "execute_steps", fake_steps):
                    trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="user_message", spoke_before=True)
                self.assertEqual(executed[0]["tool"], "bilibili_read")
                self.assertEqual(h.sent, ["刚看到你追的那部更新了"])
                self.assertEqual(trace["context_stats"]["requests"], 2)
                self.assertEqual(h.memory_calls, [])

    async def test_single_request_skips_finalize(self) -> None:
        settings = make_settings(**{"mind.single_request": "true"})
        script = [
            {
                "act": True,
                "reason": "看视频",
                "steps": [{"tool": "bilibili_read", "args": {}}],
                "message": "草稿消息",
                "memory": "看了视频",
                "dialogue_next_at": "+60m",
            }
        ]
        tool = SimpleNamespace(name="bilibili_read", description="d", parameters={}, active=True)

        async def fake_steps(context, settings, *, steps, log=None, event=None):
            return [{"tool": "bilibili_read", "ok": True, "result": "x"}]

        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, settings=settings, tools=[tool]) as h:
                with mock.patch.object(decide_mod.toolbox, "execute_steps", fake_steps):
                    trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="user_message", spoke_before=True)
                self.assertEqual(trace["context_stats"]["requests"], 1)
                self.assertEqual(h.sent, ["草稿消息"])

    async def test_cap_blocks_dialogue_creation(self) -> None:
        settings = make_settings(**{"limit.max_consecutive_wakes": 1})
        session = {"silent_wake_count": 5, "user_replied_since_last_wake": False}
        script = [
            {
                "act": True,
                "reason": "想说话",
                "steps": [],
                "message": "在吗",
                "memory": "x",
                "dialogue_next_at": "+30m",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, settings=settings, session_override=session) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_DIALOGUE, trigger="dialogue_cron")
                self.assertEqual(trace["schedule_blocked"], "consecutive_limit_reached")
                self.assertNotIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)


class HobbyCycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_hobby_injects_memories_and_flow(self) -> None:
        memory_items = [
            memorydb.HobbyMemory(1, "喜欢看香锅教学", ["proactive_hobby"], 0.8, "2026-11-18 10:00:00", "tag"),
            memorydb.HobbyMemory(2, "想学剪辑", ["proactive_hobby"], 0.8, "2026-11-18 09:00:00", "tag"),
        ]
        script = [
            {
                "act": True,
                "reason": "今晚想看看香锅视频",
                "thought": "翻一下收藏",
                "steps": [],
                "message": "这个香锅视频不错",
                "memory": "这轮看了香锅教学，下一轮想找剪辑教程",
                "hobby_next_at": "+3h",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, memories=memory_items) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertEqual(trace["context_stats"]["flow_units"], 1)
                self.assertEqual(trace["memory_count"], 2)
                prompt = json.dumps(h.requests[0], ensure_ascii=False)
                self.assertIn("喜欢看香锅教学", prompt)
                self.assertIn("在吗", prompt)  # 20 条流水里带上了对话
                self.assertEqual(h.sent, ["这个香锅视频不错"])
                self.assertIn((UMO, jobs_mod.KIND_HOBBY, None), h.scheduler.jobs)
                self.assertEqual(h.store.session(UMO)["jobs"]["hobby"]["intent"][:4], "这轮看了")
                self.assertLess(h.scheduler.order.index("memory"), h.scheduler.order.index("schedule:hobby"))

    async def test_hobby_skips_memory_without_summary(self) -> None:
        """爱好轮不再强制写记忆：没给 memory 就一条都不写。"""
        script = [
            {
                "act": True,
                "reason": "看完了但没什么想法",
                "thought": "走个流程",
                "steps": [],
                "message": "第五集看完了",
                "memory": "",
                "hobby_next_at": "+6h",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertEqual(h.memory_calls, [])
                self.assertTrue(trace["memory"].get("skipped"))
                self.assertEqual(trace["memory"].get("reason"), "nothing_worth_remembering")
                self.assertNotIn("memory_text", trace)
                self.assertIn((UMO, jobs_mod.KIND_HOBBY, None), h.scheduler.jobs)

    async def test_hobby_writes_memory_when_summary_given(self) -> None:
        """她给了值得记的观后感 → 仍然要写。"""
        script = [
            {
                "act": True,
                "reason": "这集有个点挺好",
                "steps": [],
                "message": "这一集的伏笔回收了",
                "memory": "第五集 P3 伏笔回收，红莉栖那句“缺全局视野”是夸人",
                "hobby_next_at": "+6h",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertEqual(len(h.memory_calls), 1)
                self.assertIn("伏笔回收", h.memory_calls[0]["content"])
                self.assertIn("memory_text", trace)

    async def test_hobby_runs_counts_execution_not_scheduling(self) -> None:
        """runs 只在真正到期执行时 +1；手动触发/面板改时间不计数。"""
        script = [
            {
                "act": True,
                "reason": "做事",
                "steps": [],
                "message": None,
                "memory": "这轮做了点事，下轮继续",
                "hobby_next_at": "+3h",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script * 2) as h:
                await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                sessions = h.store.session(UMO)["jobs"]["hobby"]
                self.assertEqual(sessions["runs"], 1)
                self.assertEqual(sessions["scheduled"], 1)

                await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="manual", bypass_limit=True)
                sessions = h.store.session(UMO)["jobs"]["hobby"]
                self.assertEqual(sessions["runs"], 1)  # 手动不算
                self.assertEqual(sessions["scheduled"], 2)

    async def test_hobby_fallback_uses_its_range(self) -> None:
        """爱好兜底也在 hobby.min~max 之间随机（不再用固定默认间隔）。"""
        settings = make_settings(
            **{"hobby.min_interval_minutes": 119, "hobby.max_interval_minutes": 121}
        )
        script = [
            {
                "act": True,
                "reason": "自己待会儿",
                "steps": [],
                "message": None,
                "memory": "这轮什么都没做，下轮继续翻收藏夹",
                "hobby_next_at": None,
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, settings=settings) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertTrue(trace.get("schedule_fallback"))
                self.assertEqual(trace.get("fallback_range"), [119, 121])
                scheduled = h.scheduler.jobs[(UMO, jobs_mod.KIND_HOBBY, None)]
                delta = (scheduled - timeutil.now(TZ)).total_seconds() / 60
                self.assertAlmostEqual(delta, 120, delta=3)

    async def test_hobby_range_allows_zero_to_three_days(self) -> None:
        settings = make_settings(
            **{"hobby.min_interval_minutes": 0, "hobby.max_interval_minutes": 4320}
        )
        self.assertEqual(settings.hobby_min_interval_minutes, 0)
        self.assertEqual(settings.hobby_max_interval_minutes, 4320)

    async def test_hobby_silent_still_loops(self) -> None:
        script = [
            {
                "act": True,
                "reason": "只想自己待着",
                "steps": [],
                "message": None,
                "memory": "这轮没做什么，下一轮去翻翻收藏夹",
                "hobby_next_at": None,
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertEqual(h.sent, [])
                self.assertTrue(trace["schedule_fallback"])
                self.assertIn((UMO, jobs_mod.KIND_HOBBY, None), h.scheduler.jobs)

    async def test_hobby_cancelled_blocks(self) -> None:
        session = {"jobs": jobs_mod.default_jobs()}
        session["jobs"]["hobby"]["cancelled"] = True
        script = [
            {"act": True, "reason": "x", "steps": [], "message": None, "memory": "y", "hobby_next_at": "+3h"}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script, session_override={}) as h:
                h.store.session(UMO)["jobs"]["hobby"]["cancelled"] = True
                trace = await h.engine.run(UMO, jobs_mod.KIND_HOBBY, trigger="hobby_cron")
                self.assertEqual(trace["schedule_blocked"], "hobby_cancelled")


class TempCycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_temp_speaking_updates_dialogue_job(self) -> None:
        """临时提醒到点她说了话 → 对话 job 也必须更新（只要说话就更新）。"""
        script = [
            {
                "act": True,
                "reason": "两分钟到了，说一句",
                "steps": [],
                "message": "行，两分钟到了。",
                "dialogue_next_at": "+75m",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                session = h.store.session(UMO)
                session["jobs"]["temp"].append(
                    {"id": "t-2", "next_at": timeutil.iso(timeutil.now(TZ)), "note": "两分钟后说话"}
                )
                trace = await h.engine.run(
                    UMO, jobs_mod.KIND_TEMP, trigger="temp_cron", temp_id="t-2"
                )
                self.assertEqual(h.sent, ["行，两分钟到了。"])
                self.assertEqual(trace.get("next_from"), "temp_spoke")
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)
                self.assertIsNotNone(h.store.session(UMO)["jobs"]["dialogue"]["next_at"])
    async def test_temp_consumed_and_not_rescheduled(self) -> None:
        script = [
            {
                "act": True,
                "reason": "到点了，告诉他能说话了",
                "steps": [],
                "message": "时间到了",
                "memory": "两分钟禁言结束，我提醒了他",
                "dialogue_next_at": "+30m",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, script) as h:
                session = h.store.session(UMO)
                session["jobs"]["temp"].append(
                    {
                        "id": "t-1",
                        "next_at": timeutil.iso(timeutil.now(TZ) - timedelta(seconds=5)),
                        "note": "两分钟内别说话",
                        "created_by": "test",
                    }
                )
                trace = await h.engine.run(
                    UMO, jobs_mod.KIND_TEMP, trigger="temp_cron", temp_id="t-1"
                )
                self.assertEqual(session["jobs"]["temp"], [])
                self.assertEqual(h.sent, ["时间到了"])
                self.assertNotIn((UMO, jobs_mod.KIND_TEMP, "t-1"), h.scheduler.jobs)
                # 临时作业本身不重建，但"她说了话 → 对话 job 必须更新"
                self.assertIn((UMO, jobs_mod.KIND_DIALOGUE, None), h.scheduler.jobs)
                self.assertEqual(trace["temp_note"], "两分钟内别说话")


class EngineAddTempTests(unittest.IsolatedAsyncioTestCase):
    async def test_add_temp_and_limit(self) -> None:
        settings = make_settings(**{"temp.max_jobs": 1})
        with tempfile.TemporaryDirectory() as tmp:
            async with Harness(tmp, [], settings=settings) as h:
                now = timeutil.now(TZ)
                first = h.engine.add_temp(UMO, now + timedelta(minutes=2), "提醒一")
                self.assertIsNotNone(first)
                second = h.engine.add_temp(UMO, now + timedelta(minutes=3), "提醒二")
                self.assertIsNone(second)
                self.assertEqual(len(h.store.session(UMO)["jobs"]["temp"]), 1)


# ----------------------------------------------------------------------
# 调度器（真实 APScheduler）
# ----------------------------------------------------------------------
class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_kinds_and_temp_ids(self) -> None:
        from core.scheduler import WakeScheduler

        fired: list[tuple] = []

        async def on_fire(umo, kind, temp_id):
            fired.append((umo, kind, temp_id))

        scheduler = WakeScheduler(on_fire=on_fire, timezone_name="Asia/Shanghai")
        scheduler.start()
        try:
            now = timeutil.now(scheduler.tz)
            scheduler.set_wake(UMO, now + timedelta(minutes=5), kind=jobs_mod.KIND_DIALOGUE)
            scheduler.set_wake(UMO, now + timedelta(minutes=6), kind=jobs_mod.KIND_HOBBY)
            scheduler.set_wake(UMO, now + timedelta(seconds=0.4), kind=jobs_mod.KIND_TEMP, temp_id="t1")
            self.assertEqual(
                scheduler.job_id(UMO, jobs_mod.KIND_TEMP, "t1"),
                f"pmind:{UMO}:temp:t1",
            )
            for _ in range(30):
                await asyncio.sleep(0.2)
                if fired:
                    break
            self.assertEqual(fired, [(UMO, jobs_mod.KIND_TEMP, "t1")])
            self.assertTrue(scheduler.cancel(UMO, kind=jobs_mod.KIND_TEMP, temp_id="t1") is False)
            self.assertTrue(scheduler.cancel(UMO, kind=jobs_mod.KIND_DIALOGUE))
        finally:
            await scheduler.shutdown()

    async def test_restore_catch_up_with_delay(self) -> None:
        """catch_up + 延迟：过期作业延后 N 分钟，而不是立刻补跑。"""
        from core.scheduler import WakeScheduler

        async def on_fire(umo, kind, temp_id):
            return

        scheduler = WakeScheduler(on_fire=on_fire, timezone_name="Asia/Shanghai")
        scheduler.start()
        try:
            now = timeutil.now(scheduler.tz)
            jobs = jobs_mod.default_jobs()
            jobs["dialogue"]["next_at"] = timeutil.iso(now - timedelta(hours=2))
            actions = scheduler.restore(
                {UMO: {"jobs": jobs}},
                catch_up=True,
                catch_up_delay_minutes=15,
                default_interval_minutes=120,
                min_interval_minutes=5,
            )
            self.assertEqual(actions[f"{UMO}|dialogue"], "catch_up_delay:15m")
            when = scheduler.next_run(UMO, kind=jobs_mod.KIND_DIALOGUE)
            self.assertIsNotNone(when)
            delta = (when - timeutil.now(scheduler.tz)).total_seconds()
            self.assertGreater(delta, 10 * 60)
            self.assertLessEqual(delta, 16 * 60)
        finally:
            await scheduler.shutdown()

    async def test_restore_catch_up_immediate_when_delay_zero(self) -> None:
        from core.scheduler import WakeScheduler

        async def on_fire(umo, kind, temp_id):
            return

        scheduler = WakeScheduler(on_fire=on_fire, timezone_name="Asia/Shanghai")
        scheduler.start()
        try:
            now = timeutil.now(scheduler.tz)
            jobs = jobs_mod.default_jobs()
            jobs["dialogue"]["next_at"] = timeutil.iso(now - timedelta(hours=2))
            actions = scheduler.restore(
                {UMO: {"jobs": jobs}},
                catch_up=True,
                catch_up_delay_minutes=0,
                default_interval_minutes=120,
                min_interval_minutes=5,
            )
            self.assertEqual(actions[f"{UMO}|dialogue"], "catch_up")
            when = scheduler.next_run(UMO, kind=jobs_mod.KIND_DIALOGUE)
            delta = (when - timeutil.now(scheduler.tz)).total_seconds()
            self.assertLess(delta, 60)
        finally:
            await scheduler.shutdown()

    async def test_restore_three_kinds(self) -> None:
        from core.scheduler import WakeScheduler

        async def on_fire(umo, kind, temp_id):
            return

        scheduler = WakeScheduler(on_fire=on_fire, timezone_name="Asia/Shanghai")
        scheduler.start()
        try:
            now = timeutil.now(scheduler.tz)
            jobs = jobs_mod.default_jobs()
            jobs["dialogue"]["next_at"] = timeutil.iso(now + timedelta(minutes=10))
            jobs["hobby"]["next_at"] = timeutil.iso(now - timedelta(hours=1))
            jobs["temp"] = [
                {"id": "t9", "next_at": timeutil.iso(now + timedelta(minutes=20)), "note": "x"}
            ]
            actions = scheduler.restore(
                {UMO: {"jobs": jobs}},
                catch_up=False,
                default_interval_minutes=120,
                min_interval_minutes=5,
                hobby_default_interval_minutes=180,
                hobby_min_interval_minutes=30,
            )
            self.assertEqual(actions[f"{UMO}|dialogue"], "restored")
            self.assertEqual(actions[f"{UMO}|hobby"], "postponed")
            self.assertEqual(actions[f"{UMO}|temp:t9"], "restored")
            self.assertIsNotNone(scheduler.next_run(UMO, kind=jobs_mod.KIND_TEMP, temp_id="t9"))
        finally:
            await scheduler.shutdown()


# ----------------------------------------------------------------------
# 面板辅助
# ----------------------------------------------------------------------
class WebapiHelperTests(unittest.TestCase):
    def test_brief_args_truncates_long_values(self) -> None:
        """工具入参记录：长字符串截断，嵌套只留概要。"""
        from core.decide import _brief_args

        brief = _brief_args(
            {
                "url": "https://www.bilibili.com/video/BV1Pv4764Ear?" + "x" * 300,
                "wait": 3,
                "flag": True,
                "items": [1, 2, 3],
                "nested": {"a": 1},
                "none": None,
            }
        )
        self.assertTrue(brief["url"].endswith("…"))
        self.assertLessEqual(len(brief["url"]), 161)
        self.assertEqual(brief["wait"], "3")
        self.assertEqual(brief["flag"], "True")
        self.assertEqual(brief["items"], "[3 items]")
        self.assertEqual(brief["nested"], "{…}")
        self.assertEqual(brief["none"], "None")
        self.assertEqual(_brief_args(None), {})

    def test_boilerplate_reasons_not_marked_repeated(self) -> None:
        """记录模式这类套话一字不差也不算复读（没有判断信息）。"""
        from core import webapi

        plugin = SimpleNamespace(
            settings=make_settings(**{"panel.trace_similarity": 0.8}), log=None
        )
        api = webapi.PageApi(plugin)
        traces = [
            {"reason": "记录模式：主 Agent 的回复即本轮执行体（不额外调用模型、不补话）"},
            {"reason": "记录模式：她没说下次时间，按随机区间兜底"},
            {"reason": "主 Agent 到点发言后记账"},
        ]
        marked = api._mark_duplicates(traces)
        for item in marked:
            self.assertFalse(item.get("looks_repeated"), item.get("reason"))
            self.assertNotIn("reason_similarity", item)

    def test_mark_duplicates(self) -> None:
        from core import webapi

        plugin = SimpleNamespace(
            settings=make_settings(**{"panel.trace_similarity": 0.8}), log=None
        )
        api = webapi.PageApi(plugin)
        traces = [
            {"reason": "晾着他，看他打不打那三个字"},
            {"reason": "晾着他，看他打不打那三个字"},
            {"reason": "完全不同的另一件事"},
        ]
        marked = api._mark_duplicates(traces)
        self.assertTrue(marked[1]["looks_repeated"])
        self.assertFalse(marked[0].get("looks_repeated"))


class DeliveryTests(unittest.TestCase):
    def test_trim(self) -> None:
        self.assertEqual(delivery.trim_message("abc", 10), "abc")
        self.assertEqual(delivery.trim_message("abcdef", 3), "abc")

    def test_replace_comma_to_three_spaces(self) -> None:
        from core import textfx

        rules = textfx.parse_rules([{"pattern": "[，,]", "replacement": "   "}])
        self.assertEqual(
            textfx.apply_replacements("吃了吗，在干嘛,嗯", rules), "吃了吗   在干嘛   嗯"
        )

    def test_split_by_regex(self) -> None:
        from core import textfx

        segments = textfx.split_text("第一句。第二句！第三句？", r"[^。！？]+[。！？]?")
        self.assertEqual(len(segments), 3)
        self.assertTrue(segments[0].startswith("第一句"))
        # 超过上限时合并，不丢字
        merged = textfx.split_text("a。b。c。d。e。", r"[^。]+。", max_segments=2)
        self.assertEqual(len(merged), 2)
        self.assertIn("e", merged[-1])

    def test_cleanup_regex(self) -> None:
        from core import textfx

        self.assertEqual(textfx.cleanup_text("好的。", r"[。！？]"), "好的")
        self.assertEqual(textfx.cleanup_text("没有标记", ""), "没有标记")

    def test_transform_pipeline(self) -> None:
        from core import textfx

        settings = make_settings(
            **{
                "outbound.segment_enabled": "true",
                "outbound.segment_pattern": r"[^。]+。",
                "outbound.cleanup_enabled": "true",
                "outbound.cleanup_pattern": r"[。]",
                "outbound.replace_enabled": "true",
                "outbound.replace_rules": [{"pattern": "[，,]", "replacement": "   "}],
            }
        )
        segments = textfx.transform("先说一句，再说一句。最后一句。", settings)
        self.assertEqual(len(segments), 2)
        self.assertIn("   ", segments[0])  # 逗号被换成 3 个空格
        self.assertNotIn("。", segments[0])  # 句号被过滤掉

    def test_bad_regex_never_eats_text(self) -> None:
        from core import textfx

        settings = make_settings(
            **{
                "outbound.segment_enabled": "true",
                "outbound.segment_pattern": "([bad",
                "outbound.replace_enabled": "true",
                "outbound.replace_rules": [{"pattern": "([bad", "replacement": "x"}],
            }
        )
        self.assertEqual(textfx.transform("原文不动", settings), ["原文不动"])

    def test_parse_rules_text_form(self) -> None:
        from core import textfx

        rules = textfx.parse_rules("，=>   \n,=> ")
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0]["replacement"], "")


class EchoTests(unittest.IsolatedAsyncioTestCase):
    async def test_assistant_record(self) -> None:
        record = echo.build_assistant_record("你好")
        self.assertEqual(record["role"], "assistant")
        self.assertEqual(record["content"][0]["text"], "你好")


class MarkerStripStageSwitchTests(unittest.TestCase):
    """[[pmind_next]] 剥离阶段开关：on_llm_response / on_decorating_result。"""

    def test_default_and_validation(self) -> None:
        from core.settings import DEFAULTS, Settings

        self.assertEqual(DEFAULTS["basic"]["marker_strip_stage"], "decorating_result")

        class Cfg(dict):
            pass

        self.assertEqual(
            Settings(Cfg({"basic": {"marker_strip_stage": "llm_response"}})).marker_strip_stage,
            "llm_response",
        )
        self.assertEqual(
            Settings(Cfg({"basic": {"marker_strip_stage": "bogus"}})).marker_strip_stage,
            "decorating_result",
        )

    def test_hook_respects_switch(self) -> None:
        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        body = src.split("async def strip_next_marker_on_response", 1)[1].split("def _log_pipeline_probe", 1)[0]
        self.assertIn('self.settings.marker_strip_stage == "llm_response"', body)
        self.assertIn("resp.completion_text = cleaned", body)
        # 标记的 extra/stash 在任何模式都要采集
        self.assertIn('event.set_extra("pmind_next_at", value)', body)
        self.assertIn("_stash_pending_reply", body)
        # 发送前那层仍然负责剥离
        deco = src.split("async def strip_next_time_marker", 1)[1].split("async def after_message_sent", 1)[0]
        self.assertIn("component.text = cleaned", deco)

    def test_schema_webapi_and_panel(self) -> None:
        import json

        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        item = schema["basic"]["items"]["marker_strip_stage"]
        self.assertEqual(item["options"], ["decorating_result", "llm_response"])
        self.assertEqual(item["default"], "decorating_result")
        api = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"basic.marker_strip_stage"', api)
        self.assertIn('"marker_strip_stage": settings.marker_strip_stage', api)
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="cfg-marker-strip"', html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"basic.marker_strip_stage"', js)


class MainAgentToolStepsTests(unittest.TestCase):
    """主 Agent 轮次的工具步骤要写进决策轨迹（失败可见）。"""

    def test_hooks_and_plumbing(self) -> None:
        m = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("@filter.on_using_llm_tool()", m)
        self.assertIn("@filter.on_llm_tool_respond()", m)
        self.assertIn("def _collect_tool_steps(self, event)", m)
        self.assertIn("工具执行未返回结果", m)
        self.assertIn("steps=self._collect_tool_steps(event)", m)
        self.assertIn('"steps": self._collect_tool_steps(event)', m)
        self.assertIn("steps=tool_steps", m)
        self.assertIn("def _brief_tool_args", m)
        self.assertIn("def _tool_result_text", m)

    def test_trace_steps_written(self) -> None:
        d = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        self.assertIn("tool_steps: list[dict[str, Any]] | None = None", d)
        self.assertIn("steps: list[dict[str, Any]] | None = None", d)
        self.assertIn('trace["steps"] = [dict(step) for step in steps[:20]]', d)
        self.assertIn('trace["steps"] = [dict(step) for step in tool_steps[:20]]', d)
        # 记账入口要接收并传下去
        self.assertIn("steps=steps,", d)
        # 主 Agent 正常记账调用方要传 steps
        m = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('steps=list(pending.get("steps") or [])', m)


class SdCancelledRecordTests(unittest.TestCase):
    """工具被平台超时取消时，生图历史要补记失败。"""

    def test_cancel_records_failure(self) -> None:
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        self.assertIn("import asyncio", src)
        gen = src.split("class SdGenerateTool", 1)[1]
        body = gen.split("async def call(", 1)[1].split("\n    def ", 1)[0]
        self.assertIn("except asyncio.CancelledError:", body)
        self.assertIn("工具执行被平台中断", body)
        self.assertIn("record_attempt(", body)
        # base_entry 必须在 await 之前构造，取消时才有内容可记
        self.assertLess(body.find("base_entry = {"), body.find("await _post("))


class FlowPartialSyncTests(unittest.TestCase):
    """平台流水局部保存：改 text 只动 text，删消息整条带 think/工具删，未动的原样保留。"""

    def _orig(self):
        return [
            {"role": "user", "content": [{"type": "text", "text": "正文 [MSG_ID:1]"}, {"type": "text", "text": "<system_reminder>foo</system_reminder>"}]},
            {"role": "assistant", "content": [{"type": "think", "think": "THINK"}, {"type": "text", "text": "回复"}, {"type": "image", "image_url": {"url": "x"}}], "tool_calls": [{"id": "c1"}]},
            {"role": "assistant", "content": [{"type": "think", "think": "tool think"}], "tool_calls": [{"id": "c2"}]},
            {"role": "tool", "content": "工具结果", "tool_call_id": "c2"},
        ]

    def _items(self, orig):
        from core.flow_sync import message_text
        return [{"hidx": i, "role": m.get("role") or "user", "text": message_text(m.get("content"))} for i, m in enumerate(orig) if m.get("role") != "system"]

    def test_roundtrip_preserves_everything(self) -> None:
        from core.flow_sync import rebuild_history
        orig = self._orig()
        self.assertEqual(rebuild_history(orig, self._items(orig), len(orig)), orig)

    def test_text_edit_keeps_think_tools_image_and_other_parts(self) -> None:
        from core.flow_sync import rebuild_history
        orig = self._orig()
        items = self._items(orig)
        items[0]["text"] = "新正文 [MSG_ID:1]<system_reminder>foo</system_reminder>"
        items[1]["text"] = "改过[图片]"
        out = rebuild_history(orig, items, len(orig))
        # 用户消息：改到第一段正文，第二段 system_reminder 仍是独立部件
        self.assertEqual(out[0]["content"][0]["text"], "新正文 [MSG_ID:1]")
        self.assertEqual(out[0]["content"][1]["text"], "<system_reminder>foo</system_reminder>")
        parts = out[1]["content"]
        self.assertEqual([p.get("type") for p in parts], ["think", "text", "image"])
        self.assertEqual(parts[0]["think"], "THINK")
        self.assertEqual(parts[1]["text"], "改过")
        self.assertEqual(out[1]["tool_calls"], [{"id": "c1"}])

    def test_delete_removes_whole_message_with_tools(self) -> None:
        from core.flow_sync import rebuild_history
        orig = self._orig()
        items = self._items(orig)
        # 删掉助手消息 1 和工具消息 3；只留 user 0 和 think-only assistant 2
        items = [items[0], items[2]]
        out = rebuild_history(orig, items, len(orig))
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["role"], "user")
        self.assertEqual(out[1]["content"], [{"type": "think", "think": "tool think"}])
        self.assertEqual(out[1]["tool_calls"], [{"id": "c2"}])

    def test_insert_and_role_change(self) -> None:
        from core.flow_sync import rebuild_history
        orig = self._orig()
        items = self._items(orig)
        items[0]["role"] = "user"
        new = {"role": "user", "text": "插入的新消息"}
        items.insert(1, new)
        out = rebuild_history(orig, items, len(orig))
        self.assertEqual(out[1]["content"], [{"type": "text", "text": "插入的新消息"}])
        self.assertEqual(len(out), 5)
        # 改 role 不动 content
        items2 = self._items(orig)
        items2[1]["role"] = "user"
        out2 = rebuild_history(orig, items2, len(orig))
        self.assertEqual(out2[1]["role"], "user")
        self.assertEqual(out2[1]["content"], orig[1]["content"])
        self.assertEqual(out2[1].get("tool_calls"), orig[1].get("tool_calls"))

    def test_empty_text_original_and_hidden_appended(self) -> None:
        from core.flow_sync import rebuild_history
        orig = self._orig() + [
            {"role": "system", "content": "系统提示"},
            {"role": "assistant", "content": [{"type": "text", "text": "加载后追加"}]},
        ]
        items = [x for x in self._items(orig) if x["hidx"] < 4]  # 面板加载时只有前 4 条
        out = rebuild_history(orig, items, 4)
        self.assertEqual(len(out), 6)  # 4 条可见 + system + 加载后追加
        self.assertEqual(out[-2]["role"], "system")
        self.assertEqual(out[-1]["content"], [{"type": "text", "text": "加载后追加"}])
        # think-only assistant 的 text 为空也必须保留
        self.assertEqual(out[2]["content"], [{"type": "think", "think": "tool think"}])

    def test_frontend_backend_and_css(self) -> None:
        web = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn("from .flow_sync import message_text, rebuild_history", web)
        self.assertIn('"hidx": idx', web)
        self.assertIn('"history_count": len(history_list)', web)
        self.assertIn("rebuild_history(", web)
        self.assertIn("out_sources=out_sources", web)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("hidx: typeof m.hidx", js)
        self.assertIn("payload.base_count", js)
        save_body = js.split("async function savePlatformFlow", 1)[1].split("function bindPlatformFlowButtons", 1)[0]
        self.assertNotIn("items = (view.flow.items || []).filter(", save_body)
        self.assertIn("trace-kind", js)
        css = (PLUGIN_ROOT / "pages" / "mind" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".trace.trace-inline {", css)
        self.assertIn("border-left: 0", css)
        self.assertIn(".trace-kind.kind-dialogue", css)
        self.assertIn(".trace-kind.kind-hobby", css)


class ThinkArchiveAndSyncTests(unittest.TestCase):
    """平台 think 折叠块 / 剥离还原 / 自动剥离 的纯逻辑与接线检查。"""

    def _think_msg(self):
        return {
            "role": "assistant",
            "content": [
                {"type": "think", "think": "先想一下", "encrypted": "sig-1"},
                {"type": "text", "text": "正文"},
                {"type": "image", "image_url": {"url": "x"}},
            ],
            "tool_calls": [{"id": "c1"}],
        }

    def test_fingerprint_same_before_after_strip(self) -> None:
        from core.think_store import message_fingerprint, strip_think_parts
        msg = self._think_msg()
        stripped, removed = strip_think_parts(msg)
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0]["encrypted"], "sig-1")
        self.assertEqual(removed[0]["think"], "先想一下")
        self.assertEqual(message_fingerprint(msg), message_fingerprint(stripped))
        self.assertEqual(stripped["tool_calls"], msg["tool_calls"])
        self.assertEqual([p["type"] for p in stripped["content"]], ["text", "image"])

    def test_strip_restore_roundtrip(self) -> None:
        from core.think_store import restore_think_parts, strip_think_parts
        msg = self._think_msg()
        stripped, removed = strip_think_parts(msg)
        restored = restore_think_parts(stripped, removed)
        self.assertEqual(restored, msg)
        # 已有 think 时不重复插入
        self.assertEqual(restore_think_parts(restored, removed), restored)

    def test_think_only_message_becomes_empty_string(self) -> None:
        from core.think_store import strip_think_parts
        msg = {"role": "assistant", "content": [{"type": "think", "think": "t"}], "tool_calls": [{"id": "c"}]}
        stripped, removed = strip_think_parts(msg)
        self.assertEqual(len(removed), 1)
        self.assertEqual(stripped["content"], "")
        self.assertEqual(stripped["tool_calls"], [{"id": "c"}])

    def test_sync_history_keeps_archive_when_db_lost_think(self) -> None:
        from core.think_store import strip_think_parts, sync_history
        store = {"version": 1, "conversations": {}}
        msg = self._think_msg()
        history = [{"role": "user", "content": "hi"}, msg]
        info, changed = sync_history(store, "cid", history)
        self.assertTrue(info[1]["in_db"])
        archived_text = "".join(
            str(part.get("think") or "")
            for entry in store["conversations"]["cid"]["entries"].values()
            for part in (entry.get("parts") or [])
        )
        self.assertIn("先想一下", archived_text)
        stripped, _ = strip_think_parts(msg)
        history2 = [history[0], stripped]
        info2, _ = sync_history(store, "cid", history2)
        self.assertFalse(info2[1]["in_db"])
        self.assertEqual(info2[1]["parts"][0]["think"], "先想一下")
        self.assertEqual(info2[1]["parts"][0]["encrypted"], "sig-1")

    def test_rebuild_history_strip_and_restore(self) -> None:
        from core.flow_sync import rebuild_history
        from core.think_store import strip_think_parts
        msg = self._think_msg()
        orig = [{"role": "user", "content": "hi"}, msg]
        items = [
            {"hidx": 0, "role": "user", "text": "hi"},
            {"hidx": 1, "role": "assistant", "text": "正文[图片]"},
        ]
        out_sources: list[int | None] = []
        stripped_hist = rebuild_history(
            orig, items, 2, think_plan={1: True}, think_parts={1: msg["content"][:1]}, out_sources=out_sources
        )
        self.assertEqual([p["type"] for p in stripped_hist[1]["content"]], ["text", "image"])
        self.assertEqual(out_sources, [0, 1])
        self.assertEqual(stripped_hist[1]["content"][0]["text"], "正文")
        self.assertEqual(stripped_hist[1]["tool_calls"], [{"id": "c1"}])
        # restore from archived think parts
        restored = rebuild_history(
            stripped_hist, items, 2, think_plan={1: False}, think_parts={1: msg["content"][:1]}
        )
        self.assertEqual([p.get("type") for p in restored[1]["content"]][:1], ["think"])
        self.assertEqual(restored[1]["content"][0]["think"], "先想一下")
        self.assertEqual(restored[1]["content"][0]["encrypted"], "sig-1")
        self.assertEqual(restored[1]["tool_calls"], [{"id": "c1"}])

    def test_auto_strip_and_think_ui_wiring(self) -> None:
        main = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("def _schedule_auto_strip_think", main)
        self.assertIn("def _auto_strip_think_turn", main)
        self.assertIn("自动剥离本轮 think", main)
        self.assertIn("self._schedule_auto_strip_think(", main)
        settings = (PLUGIN_ROOT / "core" / "settings.py").read_text(encoding="utf-8")
        self.assertIn("def auto_strip_think", settings)
        web = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"think": think_store.think_text(parts)', web)
        self.assertIn('"think_in_db": bool(info.get("in_db"))', web)
        self.assertIn("strip_think", web)
        self.assertIn("mind.auto_strip_think", web)
        html = (PLUGIN_ROOT / "pages" / "mind" / "index.html").read_text(encoding="utf-8")
        self.assertIn("btn-flow-strip-all-think", html)
        self.assertIn("btn-flow-restore-all-think", html)
        self.assertIn("btn-flow-auto-think", html)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        for needle in ("flowThinkHtml", "flowThinkStateLabel", "setAllThinkStrip", "think_strip", "strip_think", "think-details"):
            self.assertIn(needle, js)
        self.assertNotIn("open", js.split("function flowThinkHtml", 1)[1].split("function ", 1)[1][:600])
        css = (PLUGIN_ROOT / "pages" / "mind" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".flow-think .think-text", css)
        self.assertIn("#btn-flow-auto-think.active", css)


class TraceDropSyncTests(unittest.IsolatedAsyncioTestCase):
    """删除消息时清除对应决策轨迹（含已堆积的孤儿轨迹），并持久化到 state。"""

    async def test_state_remove_traces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path, trace_keep=10)
            await store.load()
            store.add_trace({"trace_id": "aaa", "message": "回复一"})
            store.add_trace({"trace_id": "bbb", "message": "回复二"})
            store.add_trace({"trace_id": "ccc", "message": ""})
            self.assertEqual(store.remove_traces(["aaa", "ccc", "not-there"]), 2)
            self.assertEqual([x.get("trace_id") for x in store.traces()], ["bbb"])
            await store.save()
            reloaded = StateStore(path, trace_keep=10)
            await reloaded.load()
            self.assertEqual([x.get("trace_id") for x in reloaded.traces()], ["bbb"])

    def test_delete_clears_traces_and_roundtrips_drop_ids(self) -> None:
        web = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn("drop_traces", web)
        self.assertIn("remove_traces", web)
        state = (PLUGIN_ROOT / "core" / "state.py").read_text(encoding="utf-8")
        self.assertIn("def remove_traces", state)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        delete_body = js.split("""host.querySelectorAll('[data-flow-act="delete"]')""", 1)[1].split("""host.querySelectorAll('[data-flow-act="insert"]')""", 1)[0]
        self.assertIn("removedTraces", delete_body)
        self.assertIn("view.traces = (view.traces || []).filter", delete_body)
        self.assertIn("droppedTraces", delete_body)
        self.assertIn("悬空轨迹", delete_body)
        self.assertIn("hobby_grace", delete_body)
        self.assertNotIn('String(n.trace.message || "").trim()', delete_body)
        self.assertIn("payload.drop_traces", js)
        self.assertIn("view.flow.droppedTraces = [];", js)



    def test_stray_bind_next_user_message(self) -> None:
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("绑到它所在位置之后最近的一条用户消息", js)
        self.assertIn("target.traces.push(st.trace)", js)
        self.assertIn('nodes[j].kind === "msg" && nodes[j].role === "user"', js)
        self.assertIn("if (target) target.traces.push(st.trace);", js)


class SdFreeVramTests(unittest.IsolatedAsyncioTestCase):
    """生图结束后自动清空显存（unload-checkpoint）。"""

    async def test_free_vram_unloads_when_idle(self) -> None:
        from core import sd_tools as S
        calls = []

        async def fake_get(path, timeout=30):
            return True, {"progress": 0.0, "state": {"job_count": 0, "job": ""}}

        async def fake_post(path, payload=None, timeout=900):
            calls.append(path)
            return True, {}

        orig_get, orig_post = S._get, S._post
        S._get, S._post = fake_get, fake_post
        try:
            self.assertTrue(await S.free_vram())
        finally:
            S._get, S._post = orig_get, orig_post
        self.assertEqual(calls, ["/sdapi/v1/unload-checkpoint"])

    async def test_free_vram_skips_when_busy(self) -> None:
        from core import sd_tools as S
        calls = []

        async def fake_get(path, timeout=30):
            return True, {"progress": 0.5, "state": {"job_count": 1, "job": "txt2img"}}

        async def fake_post(path, payload=None, timeout=900):
            calls.append(path)
            return True, {}

        orig_get, orig_post = S._get, S._post
        S._get, S._post = fake_get, fake_post
        try:
            self.assertFalse(await S.free_vram())
        finally:
            S._get, S._post = orig_get, orig_post
        self.assertEqual(calls, [])

    def test_generate_calls_free_vram_after_post(self) -> None:
        src = (PLUGIN_ROOT / "core" / "sd_tools.py").read_text(encoding="utf-8")
        self.assertIn("async def free_vram", src)
        self.assertIn('"/sdapi/v1/unload-checkpoint"', src)
        body = src.split('ok, data = await _post("/sdapi/v1/txt2img", payload)', 1)[1].split("if not ok:", 1)[0]
        self.assertIn("await free_vram()", body)


class RhythmPauseTests(unittest.TestCase):
    """对话/爱好节奏 10 分钟内互斥：暂停后触发的倒计时，结束后恢复。"""

    def test_pause_remaining_seconds(self) -> None:
        from datetime import datetime
        from core.rhythm_pause import RHYTHM_PAUSE_GAP_SECONDS, pause_remaining_seconds
        self.assertEqual(RHYTHM_PAUSE_GAP_SECONDS, 600)
        fired = datetime(2026, 12, 23, 19, 20, 0)
        other = datetime(2026, 12, 23, 19, 25, 0)
        self.assertEqual(pause_remaining_seconds(fired, other, datetime(2026, 12, 23, 19, 20, 5)), 295)
        # 相差正好 10 分钟：不暂停（要求小于 10 分钟）
        self.assertIsNone(pause_remaining_seconds(fired, datetime(2026, 12, 23, 19, 30, 0), fired))
        # 另一条更早 / 已过点：不暂停
        self.assertIsNone(pause_remaining_seconds(fired, datetime(2026, 12, 23, 19, 15, 0), fired))
        self.assertIsNone(pause_remaining_seconds(fired, other, datetime(2026, 12, 23, 19, 26, 0)))

    def test_pause_resume_wiring(self) -> None:
        main = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("from .core.rhythm_pause import pause_remaining_seconds", main)
        self.assertIn("def _pause_other_rhythm", main)
        self.assertIn("def _resume_paused_rhythm", main)
        self.assertIn("def _restore_paused_rhythms", main)
        self.assertIn("self._pause_other_rhythm(umo, kind, scheduled_when or now_delivery)", main)
        self.assertIn("self._resume_paused_rhythm(umo, by_kind=wake_kind)", main)
        self.assertIn("self._resume_paused_rhythm(umo, by_kind=rec_kind)", main)
        self.assertIn("await self._restore_paused_rhythms()", main)
        decide = (PLUGIN_ROOT / "core" / "decide.py").read_text(encoding="utf-8")
        self.assertIn('jobs["dialogue"]["paused"] = None', decide)
        self.assertIn('jobs["hobby"]["paused"] = None', decide)
        web = (PLUGIN_ROOT / "core" / "webapi.py").read_text(encoding="utf-8")
        self.assertIn('"paused": True', web)
        self.assertIn('"paused_remaining": remaining', web)
        js = (PLUGIN_ROOT / "pages" / "mind" / "app.js").read_text(encoding="utf-8")
        self.assertIn("if (job.paused)", js)
        self.assertIn("已暂停（等", js)
        self.assertIn("var hasNext = !!job.next_at || !!job.paused;", js)


if __name__ == "__main__":
    unittest.main()
