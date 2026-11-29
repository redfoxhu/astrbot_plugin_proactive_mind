"""知识库读写工具：让她自己把台账/要点重新传进 AstrBot 知识库。

背景
----
平台只给了她只读的 ``astr_kb_search``；写入入口在 WebUI（要登录）。于是每次
"把两份重新传进「命运石之门」知识库"都得求你手动点。

这里补三个工具，直接走进程内的 ``context.kb_manager``（不需要账号密码）：

* ``kb_list_docs``   —— 看某个知识库里有哪些文档、多少 chunk
* ``kb_upsert``      —— 把本地文件传进知识库；同名文档先删再传（replace），可自动建库
* ``kb_delete_doc``  —— 按文档名或 id 删掉

失败一律返回 ``error: …`` 字符串，不抛异常。
"""

from __future__ import annotations

from dataclasses import field
from pathlib import Path
from typing import Any

from pydantic.dataclasses import dataclass

from astrbot.api import logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

DEFAULT_KB = "命运石之门"
CHUNK_SIZE = 512
CHUNK_OVERLAP = 50
MAX_BYTES = 8 * 1024 * 1024


def _manager(plugin: Any):
    """拿到进程内的知识库管理器。"""
    context = getattr(plugin, "context", None)
    manager = getattr(context, "kb_manager", None)
    if manager is None:
        raise RuntimeError("当前 AstrBot 没有可用的知识库管理器")
    return manager


async def _resolve_kb(plugin: Any, kb_name: str):
    manager = _manager(plugin)
    helper = await manager.get_kb_by_name(kb_name)
    return manager, helper


def _default_embedding_id() -> str:
    """找一个可用的 embedding provider（建库时必须给）。"""
    try:
        import json

        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        cfg_path = Path(str(get_astrbot_data_path())) / "cmd_config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        for item in cfg.get("provider") or []:
            if item.get("provider_type") == "embedding" or "embedding" in str(item.get("type", "")):
                return str(item.get("id"))
        for item in cfg.get("provider_embedding_settings") or []:
            if item.get("id"):
                return str(item["id"])
    except Exception:
        pass
    return "openai_embedding"


def _guess_type(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    return suffix or "txt"


def _doc_fields(doc: Any) -> dict[str, Any]:
    return {
        "doc_id": getattr(doc, "doc_id", None) or getattr(doc, "id", ""),
        "name": getattr(doc, "doc_name", None) or getattr(doc, "name", ""),
        "chunks": getattr(doc, "chunk_count", None),
        "size": getattr(doc, "file_size", None),
        "created_at": str(getattr(doc, "created_at", "") or ""),
    }


@dataclass
class KbListDocsTool(FunctionTool[AstrAgentContext]):
    """看知识库里有哪些文档。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "kb_list_docs"
    description: str = "列出某个 AstrBot 知识库里的文档（名字、chunk 数、更新时间）。"
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "kb_name": {"type": "string", "description": f"知识库名字，默认 {DEFAULT_KB}"},
            },
            "required": [],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        kb_name: str = DEFAULT_KB,
        **_: Any,
    ) -> ToolExecResult:
        try:
            _, helper = await _resolve_kb(self.plugin, kb_name)
            if helper is None:
                return f"error: 没有名为「{kb_name}」的知识库"
            docs = await helper.list_documents(limit=200)
            if not docs:
                return f"「{kb_name}」目前没有文档。"
            lines = [
                f"{item['name']}（{item['chunks'] or '?'} chunk，{item['created_at'][:16]}）"
                for item in (_doc_fields(doc) for doc in docs)
            ]
            total = await helper.count_documents()
            return f"「{kb_name}」共 {total} 篇：\n" + "\n".join(lines)
        except Exception as exc:
            return f"error: 列不出文档：{type(exc).__name__}: {exc}"


@dataclass
class KbUpsertTool(FunctionTool[AstrAgentContext]):
    """把本地文件传进知识库（同名先删后传）。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "kb_upsert"
    description: str = (
        "把本地文件（.md/.txt/.pdf/.docx 等）上传进 AstrBot 知识库，并完成切块与向量化。"
        "默认同名文档会被替换（先删再传），适合「台账/要点更新后重传」。"
        "知识库不存在时可以自动创建（create_missing）。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "本地文件绝对路径"},
                "kb_name": {"type": "string", "description": f"知识库名字，默认 {DEFAULT_KB}"},
                "replace": {"type": "boolean", "description": "同名文档是否先删再传，默认 true"},
                "create_missing": {"type": "boolean", "description": "知识库不存在时是否自动创建，默认 false"},
                "embedding_provider_id": {"type": "string", "description": "建库时用的 embedding 提供商 id，留空自动找"},
            },
            "required": ["file"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        file: str = "",
        kb_name: str = DEFAULT_KB,
        replace: bool = True,
        create_missing: bool = False,
        embedding_provider_id: str = "",
        **_: Any,
    ) -> ToolExecResult:
        path = Path(str(file)).expanduser()
        if not path.is_file():
            return f"error: 文件不存在：{file}"
        size = path.stat().st_size
        if size > MAX_BYTES:
            return f"error: 文件太大（{size / 1048576:.1f} MB > 8 MB），请先精简"
        try:
            manager, helper = await _resolve_kb(self.plugin, kb_name)
            created = False
            if helper is None:
                if not create_missing:
                    return f"error: 没有名为「{kb_name}」的知识库（可设 create_missing=true 自动建库）"
                helper = await manager.create_kb(
                    kb_name=kb_name,
                    description="由 kb_upsert 自动创建",
                    emoji="📚",
                    embedding_provider_id=embedding_provider_id or _default_embedding_id(),
                    chunk_size=CHUNK_SIZE,
                    chunk_overlap=CHUNK_OVERLAP,
                )
                created = True
                if helper is None:
                    return f"error: 建库成功但实例化失败：{kb_name}"

            removed = []
            if replace:
                existing = await helper.list_documents(limit=200, search=path.stem)
                for doc in existing:
                    info = _doc_fields(doc)
                    if str(info["name"]).startswith(path.stem):
                        await helper.delete_document(str(info["doc_id"]))
                        removed.append(info["name"])

            content = path.read_bytes()
            doc = await helper.upload_document(
                file_name=path.name,
                file_content=content,
                file_type=_guess_type(path),
                chunk_size=CHUNK_SIZE,
                chunk_overlap=CHUNK_OVERLAP,
            )
            info = _doc_fields(doc)
            logger.info(
                f"[proactive_mind] kb_upsert 完成：{kb_name}/{path.name} "
                f"chunks={info.get('chunks')} 替换={removed}"
            )
            parts = [f"已上传「{path.name}」到知识库「{kb_name}」"]
            if created:
                parts.append("（新建了该知识库）")
            if removed:
                parts.append(f"，替换掉同名旧文档：{'、'.join(removed)}")
            parts.append(f"。chunk 数 {info.get('chunks') or '处理中'}")
            return "".join(parts)
        except Exception as exc:
            return f"error: 上传失败：{type(exc).__name__}: {exc}"


@dataclass
class KbDeleteDocTool(FunctionTool[AstrAgentContext]):
    """删掉知识库里的某个文档。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None
    name: str = "kb_delete_doc"
    description: str = "从知识库里删掉某个文档（按文档名或 doc_id）。"
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "kb_name": {"type": "string", "description": f"知识库名字，默认 {DEFAULT_KB}"},
                "doc_name": {"type": "string", "description": "文档名（可部分匹配）"},
                "doc_id": {"type": "string", "description": "或者直接给 doc_id"},
            },
            "required": [],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        kb_name: str = DEFAULT_KB,
        doc_name: str = "",
        doc_id: str = "",
        **_: Any,
    ) -> ToolExecResult:
        if not doc_name and not doc_id:
            return "error: 需要 doc_name 或 doc_id"
        try:
            _, helper = await _resolve_kb(self.plugin, kb_name)
            if helper is None:
                return f"error: 没有名为「{kb_name}」的知识库"
            removed = []
            if doc_id:
                await helper.delete_document(doc_id)
                removed.append(doc_id)
            else:
                docs = await helper.list_documents(limit=200, search=doc_name)
                for doc in docs:
                    info = _doc_fields(doc)
                    if doc_name in str(info["name"]) or str(info["name"]) in doc_name:
                        await helper.delete_document(str(info["doc_id"]))
                        removed.append(info["name"])
            if not removed:
                return f"没有找到匹配「{doc_name or doc_id}」的文档"
            return "已删除：" + "、".join(removed)
        except Exception as exc:
            return f"error: 删除失败：{type(exc).__name__}: {exc}"


def build_kb_tools(plugin: Any) -> list[Any]:
    return [
        KbListDocsTool(plugin=plugin),
        KbUpsertTool(plugin=plugin),
        KbDeleteDocTool(plugin=plugin),
    ]
