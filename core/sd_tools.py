"""让她自己生图：直接调 Stable Diffusion WebUI 的 HTTP API。

为什么不走 astrbot_plugin_SDGen：那个插件只注册了 `/sd` 系列**用户命令**，
没有 `add_llm_tools`，主 Agent 根本调不到。这里补一层工具：

* ``sd_check``    —— 看 WebUI 是否在跑、当前模型、默认尺寸
* ``sd_generate`` —— 文生图，存到工作区 ``sd/`` 下，返回文件路径
* ``sd_models``   —— 列出可用 checkpoint（方便她换模型）

默认参数针对 SDXL 系二次元模型：832×1216 / 24 步 / CFG 6 / Euler a；
实际使用 WebUI 当前加载的 checkpoint，不在代码里绑定具体模型。
失败一律返回 ``error: …``，不抛异常。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import time
from dataclasses import field
from pathlib import Path
from typing import Any

import aiohttp
from pydantic.dataclasses import dataclass

from astrbot.api import logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

WEBUI = os.environ.get("SD_WEBUI_URL", "http://127.0.0.1:7860")
DEFAULT_POSITIVE = (
    "masterpiece, best quality, amazing quality, very aesthetic, absurdres"
)
DEFAULT_NEGATIVE = (
    "worst quality, low quality, bad anatomy, bad hands, extra digits, fewer digits, "
    "watermark, signature, text, censored, mosaic censoring, bar censor, deformed, "
    "mutated, extra limbs, blurry"
)
DEFAULT_SIZE = (832, 1216)
PLUGIN_NAME = "astrbot_plugin_proactive_mind"


def plugin_data_dir() -> Path:
    """插件数据目录：data/plugin_data/astrbot_plugin_proactive_mind/（不存在就建）。"""
    base: Path | None = None
    with contextlib.suppress(Exception):
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        base = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
    if base is None:
        base = Path("data") / "plugin_data" / PLUGIN_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base


def _output_dir() -> Path:
    """出图落盘目录：统一放在插件自己的 data/plugin_data/<插件名>/sd 下。

    可用环境变量 SD_OUTPUT_DIR 覆盖（用户自选路径），但默认绝不写到 AstrBot
    数据目录之外，也不写死任何本机绝对路径。
    """
    import os

    override = (os.environ.get("SD_OUTPUT_DIR") or "").strip()
    if override:
        target = Path(override)
    else:
        base: Path | None = None
        with contextlib.suppress(Exception):
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            base = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        if base is None:
            base = Path("data") / "plugin_data" / PLUGIN_NAME
        target = base / "sd"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _vision_provider_id(context: Any) -> str:
    """取 AstrBot 配的看图模型（provider_settings.default_image_caption_provider_id）。"""
    import os

    override = os.environ.get("SD_VISION_PROVIDER", "").strip()
    if override:
        return override
    try:
        cfg = context.get_config() if hasattr(context, "get_config") else None
    except Exception:
        cfg = None
    try:
        if cfg is None:
            if hasattr(context, "get_config") and callable(context.get_config):
                cfg = context.get_config()
    except Exception:
        cfg = None
    try:
        settings = (cfg or {}).get("provider_settings") or {}
        provider = str(settings.get("default_image_caption_provider_id") or "").strip()
        if provider:
            return provider
    except Exception:
        pass
    return "deepseek/deepseek-flash"


async def _describe_image(plugin: Any, path: Path, question: str = "") -> str:
    """把图片喂给多模态模型，拿回文字描述（这样她才"看得见"自己出的图）。"""
    context = getattr(plugin, "context", None)
    if context is None:
        return ""
    provider = _vision_provider_id(context)
    prompt = question.strip() or (
        "客观描述这张图：人物外貌（发色、肤色、体型）、是否穿着衣物、姿态、场景、画风；"
        "顺带指出明显瑕疵（多余手指、肢体错位、模糊）。不要评价、不要揣测作者意图。"
    )
    try:
        resp = await context.llm_generate(
            chat_provider_id=provider,
            prompt=prompt,
            image_urls=[str(path)],
            system_prompt="你是图像检查器，只做客观描述，输出中文，不超过 180 字。",
        )
        return str(getattr(resp, "completion_text", "") or "").strip()
    except Exception as exc:  # pragma: no cover
        logger.warning(f"[proactive_mind] 看图失败：{exc}")
        return ""


def _self_check_enabled(plugin: Any) -> bool:
    """读 mind.sd_self_check；拿不到设置时默认开启。"""
    try:
        settings = getattr(plugin, "settings", None)
        return bool(getattr(settings, "sd_self_check", True))
    except Exception:
        return True


async def _post(path: str, payload: dict[str, Any] | None = None, timeout: int = 900):
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.post(WEBUI + path, json=payload or {}) as resp:
                body = await resp.text()
                if resp.status != 200:
                    return False, f"HTTP {resp.status}: {body[:300]}"
                return True, json.loads(body)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


async def _get(path: str, timeout: int = 30):
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(WEBUI + path) as resp:
                if resp.status != 200:
                    return False, f"HTTP {resp.status}"
                return True, await resp.json()
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


async def free_vram() -> bool:
    """生图结束后清空显存：把模型权重退回 CPU 并释放 CUDA 缓存。

    使用 WebUI 自带的 ``/sdapi/v1/unload-checkpoint``（内部 send_model_to_cpu + torch_gc）。
    先看 ``/sdapi/v1/progress``：WebUI 还有排队/在跑的任务就跳过，避免打断页面上的并发生成。
    当前启动参数是 ``--medvram-sdxl``（lowvram 生效），下一次生图时 WebUI 会按需把权重搬回 GPU。
    """
    ok, prog = await _get("/sdapi/v1/progress", timeout=10)
    if not ok or not isinstance(prog, dict):
        return False
    state = prog.get("state") or {}
    with contextlib.suppress(Exception):
        if int(state.get("job_count") or 0) > 0:
            return False
    with contextlib.suppress(Exception):
        if str(state.get("job") or "").strip():
            return False
    ok2, data2 = await _post("/sdapi/v1/unload-checkpoint", {}, timeout=60)
    if ok2:
        logger.info("[proactive_mind] 生图后已清空显存（unload-checkpoint + torch_gc）")
        return True
    logger.debug(f"[proactive_mind] 生图后清空显存失败：{data2}")
    return False


@dataclass
class SdCheckTool(FunctionTool[AstrAgentContext]):
    """看生图服务状态。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "sd_check"
    description: str = "检查本地 Stable Diffusion WebUI 是否可用，并返回当前模型与默认出图尺寸。"
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **_: Any) -> ToolExecResult:
        ok, opts = await _get("/sdapi/v1/options")
        if not ok:
            return f"error: 生图服务没起来（{WEBUI}）：{opts}。需要先在 WebUI 里带 --api 启动。"
        return (
            f"生图服务可用：{WEBUI}｜当前模型 {opts.get('sd_model_checkpoint')}"
            f"｜默认 {DEFAULT_SIZE[0]}×{DEFAULT_SIZE[1]}"
        )


@dataclass
class SdModelsTool(FunctionTool[AstrAgentContext]):
    """列出可用模型。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "sd_models"
    description: str = "列出 WebUI 里可用的 Stable Diffusion 模型（checkpoint）标题。"
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **_: Any) -> ToolExecResult:
        ok, data = await _get("/sdapi/v1/sd-models")
        if not ok:
            return f"error: 取不到模型列表：{data}"
        titles = [str(item.get("title")) for item in data or []][:20]
        return "可用模型：" + "；".join(titles)


@dataclass
class SdGenerateTool(FunctionTool[AstrAgentContext]):
    """文生图。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "sd_generate"
    description: str = ""
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "正面提示词（英文标签，逗号分隔）"},
                "negative_prompt": {"type": "string", "description": "负面提示词，留空用默认"},
                "width": {"type": "integer", "description": f"宽，默认 {DEFAULT_SIZE[0]}"},
                "height": {"type": "integer", "description": f"高，默认 {DEFAULT_SIZE[1]}"},
                "steps": {"type": "integer", "description": "步数，默认 24"},
                "cfg": {"type": "number", "description": "CFG，默认 6"},
                "sampler": {"type": "string", "description": "采样器，默认 Euler a"},
                "seed": {"type": "integer", "description": "随机种子，-1 表示随机"},
            },
            "required": ["prompt"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        prompt: str = "",
        negative_prompt: str = "",
        width: int = 0,
        height: int = 0,
        steps: int = 0,
        cfg: float = 0.0,
        sampler: str = "",
        seed: int = -1,
        **_: Any,
    ) -> ToolExecResult:
        if not prompt.strip():
            return "error: prompt 不能为空"
        # 她自己形象：判定 + 补齐全部来自配置（mind.sd_self_*）
        cfg_self = _self_cfg(self.plugin)
        template_fixed = ""
        is_self = bool(cfg_self["enabled"]) and looks_like_self(
            prompt, cfg_self["markers"], cfg_self["anchors"]
        )
        if is_self:
            # 按标签去重合并：她已写过的标签不重复加，只补缺的
            prompt, added_pos = merge_tags(prompt.strip(), str(cfg_self["positive"]))
            negative_prompt, added_neg = merge_tags(
                negative_prompt.strip(), str(cfg_self["negative"])
            )
            if added_pos or added_neg:
                template_fixed = "、".join(added_pos + [f"负向 {n}" for n in added_neg])
                logger.info(
                    f"[proactive_mind] sd_generate 按形象配置补齐"
                    f"（正向 +{len(added_pos)} / 负向 +{len(added_neg)}）：{template_fixed[:160]}"
                )
        # 画她自己时，画幅/步数/CFG 没显式给就用配置里的
        self_size = tuple(cfg_self["size"]) if isinstance(cfg_self["size"], (list, tuple)) else DEFAULT_SIZE
        payload = {
            "prompt": f"{prompt.strip()}, {DEFAULT_POSITIVE}",
            "negative_prompt": negative_prompt.strip() or DEFAULT_NEGATIVE,
            "width": int(width or (self_size[0] if is_self else DEFAULT_SIZE[0])),
            "height": int(height or (self_size[1] if is_self else DEFAULT_SIZE[1])),
            "steps": int(steps or (int(cfg_self["steps"]) if is_self else 24)),
            "cfg_scale": float(cfg or (float(cfg_self["cfg"]) if is_self else 6.0)),
            "sampler_name": sampler or "Euler a",
            "seed": int(seed if seed is not None else -1),
            "batch_size": 1,
            "n_iter": 1,
        }
        started = time.time()
        base_entry = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "prompt": prompt.strip(),
            "negative_prompt": payload["negative_prompt"],
            "width": payload["width"],
            "height": payload["height"],
            "steps": payload["steps"],
            "cfg": payload["cfg_scale"],
            "sampler": payload["sampler_name"],
            "seed": payload["seed"],
        }
        try:
            ok, data = await _post("/sdapi/v1/txt2img", payload)
        except asyncio.CancelledError:
            # 平台工具执行超时（如 AstrBot 的 tool_call_timeout）会取消本协程；
            # 这里补记一条失败，面板“最近三次生图提示词（含失败）”才看得到这次尝试。
            record_attempt(
                {
                    **base_entry,
                    "ok": False,
                    "error": "工具执行被平台中断（可能超过工具超时，如 120 秒）",
                }
            )
            raise
        # 生图结束后自动清显存（成功 / HTTP 报错都尝试；取消时不阻塞清理）
        with contextlib.suppress(Exception):
            await free_vram()
        if not ok:
            record_attempt({**base_entry, "ok": False, "error": str(data)[:300]})
            return f"error: 出图失败：{data}"
        images = data.get("images") or []
        if not images:
            return "error: 服务没有返回图片"
        target = _output_dir() / f"sd_{time.strftime('%Y%m%d-%H%M%S')}.png"
        try:
            target.write_bytes(base64.b64decode(images[0].split(",", 1)[-1]))
        except Exception as exc:
            return f"error: 存图失败：{exc}"
        info = {}
        try:
            info = json.loads(data.get("info") or "{}")
        except Exception:
            pass
        logger.info(f"[proactive_mind] sd_generate 完成：{target} seed={info.get('seed')}")
        if template_fixed:
            logger.info(f"[proactive_mind] 这张是她的形象，已按模板补齐：{template_fixed}")
        record_attempt(
            {
                **base_entry,
                "ok": True,
                "seed": info.get("seed") if info.get("seed") is not None else payload["seed"],
                "path": str(target),
                "elapsed": round(time.time() - started, 1),
            }
        )

        # 自己把图发出去（工具返回值只是文本，图片必须走事件发送）
        sent = await _send_image(context, target)
        # 用多模态模型回读一眼（可在面板/配置里关掉 mind.sd_self_check）
        look = ""
        if _self_check_enabled(self.plugin):
            look = await _describe_image(self.plugin, target)
        else:
            look = "（自检已关闭：只看得到文件路径，看不到画面内容）"
        head = (
            f"出图完成（{time.time() - started:.0f}s，seed={info.get('seed')}）：{target}"
            + ("（已直接发给主人）" if sent else "（发送失败，只拿到文件路径）")
        )
        if look:
            head += (
                f"\\n【画面自检】{look}"
                if not look.startswith("（自检已关闭")
                else f"\\n{look}"
            )
        return head


async def _send_image(context: Any, path: Path) -> bool:
    """尝试通过当前会话把图片发给用户。"""
    event = None
    for attr in ("context", "event"):
        try:
            inner = getattr(getattr(context, attr, None), "event", None)
            if inner is not None:
                event = inner
                break
        except Exception:
            continue
    if event is None:
        return False
    try:
        from astrbot.core.message.components import Image
        from astrbot.core.message.message_event_result import MessageChain

        chain = MessageChain([Image.fromFileSystem(str(path))])
        await event.send(chain)
        return True
    except Exception as exc:  # pragma: no cover - 平台差异
        logger.warning(f"[proactive_mind] sd_generate 发图失败：{exc}")
        return False


@dataclass
class SdLookTool(FunctionTool[AstrAgentContext]):
    """让多模态模型看一眼某张图。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "sd_look"
    description: str = (
        "把本地图片交给看图模型，返回客观描述（人物外貌/是否穿衣/姿态/场景/瑕疵）。"
        "自己刚生成的图想确认效果、或想看清主人发的图时用。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "图片绝对路径"},
                "question": {"type": "string", "description": "想问的具体问题，留空则做整体描述"},
            },
            "required": ["image_path"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        image_path: str = "",
        question: str = "",
        **_: Any,
    ) -> ToolExecResult:
        path = Path(str(image_path or "").strip())
        if not path.is_file():
            return f"error: 图片不存在：{image_path}"
        text = await _describe_image(self.plugin, path, question)
        if not text:
            return "error: 看图失败（没有视觉模型或调用出错）"
        return text


HISTORY_LIMIT = 50


def _history_path() -> Path:
    """生图历史（最近若干次，含失败）：落在插件数据目录下。"""
    base = _output_dir().parent
    return base / "sd_history.json"


def record_attempt(entry: dict[str, Any]) -> None:
    """记录一次生图尝试（成功/失败都记），供面板展示最近三次提示词。"""
    try:
        path = _history_path()
        items: list[dict[str, Any]] = []
        if path.is_file():
            with contextlib.suppress(Exception):
                items = json.loads(path.read_text(encoding="utf-8")) or []
        if not isinstance(items, list):
            items = []
        items.append(entry)
        items = items[-HISTORY_LIMIT:]
        path.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:  # pragma: no cover - 记录失败不影响出图
        logger.warning(f"[proactive_mind] 生图历史写入失败：{exc}")


def recent_attempts(limit: int = 3) -> list[dict[str, Any]]:
    """读取最近 N 次生图尝试（新的在前）。"""
    try:
        path = _history_path()
        if not path.is_file():
            return []
        items = json.loads(path.read_text(encoding="utf-8")) or []
        if not isinstance(items, list):
            return []
        return list(reversed(items[-limit:]))
    except Exception:
        return []


# 她自己形象相关全部可在插件配置里改（mind.sd_self_*）；下面是兜底默认值
SELF_MARKERS_DEFAULT = (
    "潜鲸鲸", "鲸鱼娘", "鲸娘", "我自己", "我的形象", "我本人", "老婆的样子",
)
SELF_ANCHOR_TAGS_DEFAULT = ("blue hair", "light blue hair", "whale", "fin ears", "hair ornament")
SELF_CORE_TAGS_DEFAULT = (
    "1girl, solo, loli, petite, slim, cute round face, long blue hair, light blue hair, "
    "blue eyes, whale tail shaped hair ornaments, small fin ears, soft blush, "
    "half-closed eyes, looking at viewer, soft lighting, pastel colors, cinematic"
)
SELF_NEGATIVE_DEFAULT = (
    "worst quality, low quality, bad anatomy, bad hands, fused fingers, extra fingers, "
    "tongue out, watermark, text, censorship, mosaic censoring, bar censor, "
    "tall, mature female, muscular, huge breasts, gigantic breasts, aged, black hair, red eyes"
)


def _self_cfg(plugin: Any) -> dict[str, Any]:
    """从插件配置读"她自己形象"的一套规则（读不到就用默认值）。"""
    cfg: dict[str, Any] = {
        "enabled": True,
        "markers": list(SELF_MARKERS_DEFAULT),
        "anchors": list(SELF_ANCHOR_TAGS_DEFAULT),
        "positive": SELF_CORE_TAGS_DEFAULT,
        "negative": SELF_NEGATIVE_DEFAULT,
        "size": (832, 1216),
        "steps": 30,
        "cfg": 6.0,
    }
    getter = getattr(plugin, "settings", None)
    if getter is None:
        return cfg
    for key, attr in (
        ("enabled", "sd_self_hint_enabled"),
        ("markers", "sd_self_markers"),
        ("anchors", "sd_self_anchor_tags"),
        ("positive", "sd_self_positive"),
        ("negative", "sd_self_negative"),
        ("size", "sd_self_size"),
        ("steps", "sd_self_steps"),
        ("cfg", "sd_self_cfg"),
    ):
        with contextlib.suppress(Exception):
            value = getattr(plugin.settings, attr)
            if value:
                cfg[key] = value
    return cfg


def merge_tags(base: str, extra: str) -> tuple[str, list[str]]:
    """把 extra 里的标签按"去重"合并进 base。

    Returns:
        ``(合并后的文本, 真正新增的标签列表)``；已存在的标签不重复添加。
    """
    text = str(base or "").strip().rstrip(",")
    have = {piece.strip().lower() for piece in text.split(",") if piece.strip()}
    added: list[str] = []
    for piece in str(extra or "").split(","):
        tag = piece.strip()
        if not tag:
            continue
        key = tag.lower()
        if key in have:
            continue
        have.add(key)
        added.append(tag)
    if not added:
        return text, []
    return f"{text}, {', '.join(added)}" if text else ", ".join(added), added


def looks_like_self(prompt: str, markers: Any = None, anchors: Any = None) -> bool:
    """prompt 里是否在画"她自己"。

    * 命中名字/自称（潜鲸鲸、鲸鱼娘、我自己…）→ 是；
    * 外观锚点命中 2 个及以上 → 是。（关键词都可在配置里改）
    """
    text = str(prompt or "").lower()
    if not text:
        return False
    marker_list = list(markers) if markers else list(SELF_MARKERS_DEFAULT)
    anchor_list = list(anchors) if anchors else list(SELF_ANCHOR_TAGS_DEFAULT)
    if any(str(m).lower() in text for m in marker_list):
        return True
    return sum(1 for tag in anchor_list if str(tag).lower() in text) >= 2


def self_image_missing_core(
    prompt: str, negative: str, positive: Any = None, negative_text: Any = None
) -> list[str]:
    """返回"她自己那张图"缺的东西（空列表表示模板已被满足）。"""
    text = str(prompt or "").lower()
    core = str(positive or SELF_CORE_TAGS_DEFAULT).lower()
    neg_required = str(negative_text or SELF_NEGATIVE_DEFAULT).lower()
    missing = []
    for tag in core.split(","):
        piece = tag.strip()
        if not piece or len(piece) < 4:
            continue
        # 只校验关键身份锚点，不逐条比对形容词
        if piece in {"1girl", "solo"}:
            if piece not in text:
                missing.append(piece)
        elif piece in {"loli", "petite", "slim", "long blue hair", "light blue hair",
                       "blue eyes", "small fin ears"} and piece not in text:
            missing.append(piece)
    neg = str(negative or "").lower()
    for tag in ("huge breasts", "gigantic breasts", "mature female"):
        if tag in neg_required and tag not in neg:
            missing.append(f"负向缺 {tag}")
    return missing


def _generate_description(plugin: Any) -> str:
    """sd_generate 的工具描述：整段由用户在配置里写（mind.sd_tool_description）。"""
    with contextlib.suppress(Exception):
        text = str(plugin.settings.sd_tool_description or "").strip()
        if text:
            return text
    from .settings import DEFAULT_SD_TOOL_DESCRIPTION

    return DEFAULT_SD_TOOL_DESCRIPTION


def build_sd_tools(plugin: Any) -> list[Any]:
    """按开关决定要不要暴露看图工具（关掉 mind.sd_self_check 时连 sd_look 一起不注册，
    省掉工具 schema 与识图 token）。"""
    tools: list[Any] = [
        SdCheckTool(plugin=plugin),
        SdModelsTool(plugin=plugin),
        SdGenerateTool(plugin=plugin, description=_generate_description(plugin)),
    ]
    if _self_check_enabled(plugin):
        tools.append(SdLookTool(plugin=plugin))
    return tools
