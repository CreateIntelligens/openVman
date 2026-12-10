"""Execute Gemini Live tools within the owning project and persona."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from config import BrainSettings
from knowledge.kb_settings import memory_enabled, primary_language
from memory.embedder import encode_query_with_fallback
from memory.language_detect import TAIWANESE, detect_language
from memory.retrieval import search_records
from tools.builtin.wiki_tools import wiki_publish_available
from tools.context import (
    MEMORY_TOOLS,
    VENDOR_KNOWLEDGE_TOOLS,
    WEB_TOOLS,
    enabled_web_tools,
)


logger = logging.getLogger("brain.live.gemini_tool_execution")


class GeminiLiveToolExecutor:
    """Project-scoped tools; each call supplies its turn's user context."""

    def __init__(
        self,
        config: BrainSettings,
        *,
        relay_session_id: str,
        project_id: str,
        persona_id: str,
        vendor: bool = False,
        web_search_allowed: bool | None = None,
        locked_language: str = "",
    ) -> None:
        self.config = config
        self.relay_session_id = relay_session_id
        self.project_id = project_id
        self.persona_id = persona_id
        self.vendor = vendor
        self.web_search_allowed = web_search_allowed
        self.locked_language = locked_language

    @property
    def web_tools(self) -> set[str]:
        if not getattr(self.config, "live_gemini_tools_enabled", True):
            return set()
        return enabled_web_tools(
            self.config, allowed=self.web_search_allowed, vendor=self.vendor,
        )

    async def execute(
        self,
        function_call: dict[str, Any],
        *,
        user_message: str,
        heard_language: str | None = None,
        retrieval_language: str | None = None,
        decision_dependency_unavailable: bool = False,
    ) -> dict[str, Any]:
        name = str(function_call.get("name", "")).strip()
        call_id = str(function_call.get("id", "")).strip()
        web_tools = self.web_tools if name in WEB_TOOLS else set()
        if self.vendor and name not in VENDOR_KNOWLEDGE_TOOLS and name not in web_tools:
            return {"id": call_id, "name": name, "response": {"error": "沒有權限使用這個工具。"}}
        if name in WEB_TOOLS and name not in web_tools:
            return {"id": call_id, "name": name, "response": {"error": f"{name} 已停用"}}
        args = function_call.get("args") or {}
        if isinstance(args, str):
            args = json.loads(args)

        tool_map = {
            "search_knowledge": lambda: self.search(
                "knowledge", args, user_message, heard_language,
                retrieval_language,
            ),
            "search_memory": lambda: self.search(
                "memories", args, user_message
            ),
            "get_chat_history": lambda: asyncio.to_thread(
                self._get_chat_history, args
            ),
            "save_memory": lambda: asyncio.to_thread(
                self.save_memory, args, user_message,
                decision_dependency_unavailable,
            ),
            "search_web": lambda: asyncio.to_thread(self._search_web, args),
            "read_web_page": lambda: asyncio.to_thread(
                self._read_web_page, args
            ),
            "publish_wiki": lambda: asyncio.to_thread(
                self._publish_wiki, args
            ),
        }

        try:
            if name in MEMORY_TOOLS and not memory_enabled(self.project_id):
                raise ValueError(f"{name} 已停用")
            if name == "publish_wiki" and not wiki_publish_available(self.config):
                raise ValueError("publish_wiki 已停用")
            handler = tool_map.get(name)
            if not handler:
                raise ValueError(f"Unsupported Gemini Live tool: {name}")

            response = await handler()
        except Exception as exc:
            logger.warning("Gemini Live tool %s failed: %s", name, exc)
            response = {"error": "無法完成知識庫查詢。" if self.vendor else str(exc)}

        return {"id": call_id, "name": name, "response": response}

    async def prefetch(
        self,
        reads: list[tuple[str, dict[str, Any]]],
        *,
        timeout: float,
        **context: Any,
    ) -> dict[str, dict[str, Any]]:
        """Run read-only tools concurrently; reads still running at the budget are dropped."""
        tasks = {
            name: asyncio.create_task(self.execute(
                {"id": f"prefetch-{name}", "name": name, "args": args}, **context,
            ))
            for name, args in reads
        }
        try:
            # 使用者講完到模型開口之間全卡在這裡（search_web 可到 20 秒）；超過時限的
            # 那項不等，呼叫端會把它留在 required_reads 讓模型自己查。
            await asyncio.wait(tasks.values(), timeout=timeout)
        finally:
            for task in tasks.values():
                task.cancel()
        completed: dict[str, dict[str, Any]] = {}
        for name, task in tasks.items():
            # cancel() 之後要等下一輪事件迴圈才算 cancelled；沒做完的都算逾時。
            if not task.done() or task.cancelled():
                logger.info("Gemini Live prefetch over budget tool=%s", name)
            elif task.exception() is not None:
                completed[name] = {"error": type(task.exception()).__name__}
            else:
                completed[name] = task.result().get("response", {})
        return completed

    def save_memory(
        self, args: dict[str, Any], user_message: str,
        decision_dependency_unavailable: bool = False,
    ) -> dict[str, Any]:
        from memory.embedder import encode_text
        from memory.memory import add_memory
        from tools.builtin.memory_tools import is_explicit_memory_request

        content = str(args.get("content", "")).strip()
        if not content:
            raise ValueError("content 不可為空")
        # 文字模式早有這道檢查，Live 以前沒有，模型想存就存。
        if not is_explicit_memory_request(
            user_message, skip_decision=decision_dependency_unavailable,
        ):
            raise ValueError("只有使用者明確要求記憶時才能寫入長期記憶")
        vector = encode_text(content)
        add_memory(
            text=content,
            vector=vector,
            source="agent",
            persona_id=self.persona_id,
            project_id=self.project_id,
        )
        return {"saved": True, "content": content}

    def _get_chat_history(self, args: dict[str, Any]) -> dict[str, Any]:
        from memory.memory import list_session_messages

        session_id = str(args.get("session_id", "")).strip()
        if not session_id:
            session_id = self.relay_session_id
        try:
            max_messages = max(1, min(int(args.get("max_messages", 20)), 50))
        except (ValueError, TypeError):
            max_messages = 20
        messages = list_session_messages(
            session_id, project_id=self.project_id
        )
        recent = messages[-max_messages:]
        return {"session_id": session_id, "messages": recent}

    @staticmethod
    def _search_web(args: dict[str, Any]) -> dict[str, Any]:
        from tools.builtin.web_tools import _search_web

        return _search_web(args)

    @staticmethod
    def _read_web_page(args: dict[str, Any]) -> dict[str, Any]:
        from tools.builtin.web_tools import _read_web_page

        return _read_web_page(args)

    @staticmethod
    def _publish_wiki(args: dict[str, Any]) -> dict[str, Any]:
        from tools.builtin.wiki_tools import _publish_wiki

        return _publish_wiki(args)

    async def search(
        self,
        table: str,
        args: dict[str, Any],
        user_message: str,
        heard_language: str | None = None,
        retrieval_language: str | None = None,
    ) -> dict[str, Any]:
        # 決策失敗或沒帶時也要守住鎖定語言，不退回依使用者原話偵測。
        retrieval_language = retrieval_language or self.locked_language or None
        if retrieval_language is None:
            return await asyncio.to_thread(
                self.search_sync, table, args, user_message, heard_language,
            )
        return await asyncio.to_thread(
            self.search_sync, table, args, user_message, heard_language,
            retrieval_language,
        )

    def search_sync(
        self,
        table: str,
        args: dict[str, Any],
        user_message: str,
        heard_language: str | None = None,
        retrieval_language: str | None = None,
    ) -> dict[str, Any]:
        from tools.search_helpers import (
            build_citations,
            fused_limit,
            merge_search_results,
            normalize_query_list,
        )

        queries = normalize_query_list(args)
        fallback = (user_message or "").strip()
        if fallback and fallback not in queries:
            queries.append(fallback)
        if not queries:
            raise ValueError("queries is required")

        top_k = max(1, min(int(args.get("top_k", 3) or 3), 8))
        # Gemini 常把問題改寫成中英西多條查詢；語言要看使用者原話，不看查詢。
        # 「hi」這類短句歸專案主要語言，跟訊息標籤、回覆語言一致。
        language = retrieval_language or (
            detect_language(fallback, primary_language(self.project_id))
            if table == "knowledge" and fallback
            else None
        )
        # 聽出是台語就讓台語文件優先（沒有台語文件時 search_records 用其他語言補）。
        if retrieval_language is None and heard_language == TAIWANESE:
            language = TAIWANESE
        grouped: list[tuple[str, list[dict[str, Any]]]] = []
        embedding_versions: list[str] = []
        for query in queries:
            try:
                embedding_route = encode_query_with_fallback(
                    query,
                    project_id=self.project_id,
                    table_names=(table,),
                )
                results = search_records(
                    table,
                    embedding_route.vector,
                    top_k=top_k,
                    query_text=query,
                    query_type="vector",
                    persona_id=self.persona_id,
                    project_id=self.project_id,
                    embedding_version=embedding_route.version,
                    language=language,
                    # 鎖定語言只留該語言的知識，查不到也不改查別的語言。
                    strict_language=bool(
                        table == "knowledge" and language and self.locked_language
                    ),
                )
            except Exception as exc:
                logger.warning(
                    "Gemini Live search failed table=%s query=%r err=%s",
                    table,
                    query[:60],
                    exc,
                )
                continue
            grouped.append((query, results))
            if embedding_route.version not in embedding_versions:
                embedding_versions.append(embedding_route.version)

        merged = merge_search_results(
            grouped,
            limit=fused_limit(top_k, self.config),
        )
        return {
            "table": table,
            "queries": queries,
            "embedding_versions": embedding_versions,
            "results": merged,
            "citations": build_citations(merged),
        }


def matches_prefetched_query(
    function_call: dict[str, Any], name: str, expected: str, original_user_message: str,
) -> bool:
    """Reuse prefetched data only when the model asks for the same query."""
    args = function_call.get("args") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return False
    if not isinstance(args, dict):
        return False
    if name == "search_web":
        return str(args.get("query") or "").strip() == expected
    queries = args.get("queries")
    if isinstance(queries, str):
        normalized = [queries.strip()] if queries.strip() else []
    elif isinstance(queries, list):
        normalized = [str(query).strip() for query in queries if str(query).strip()]
    else:
        normalized = []
    return normalized == [expected] or (not normalized and original_user_message == expected)
