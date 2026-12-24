import logging
from time import monotonic
from typing import Any

from config import get_settings
from core.turn_budget import number_setting
from knowledge.kb_settings import load_kb_settings, memory_enabled, primary_language
from knowledge.qa_tapped import tapped_record
from memory.language_detect import detect_language, route_language
from safety.observability import record_node_attempt
from safety.vendor_access import vendor_workspace_path
from tools.context import (
    active_persona_id,
    active_project_id,
    active_retrieval_language,
    active_retrieval_language_strict,
    active_speech_language,
    active_user_message,
    active_vendor_chat,
    mode_settings,
)
from tools.search_helpers import (
    DEFAULT_MERGE_LIMIT,
    build_citations,
    fused_limit,
    merge_search_results,
    normalize_query_list,
)

logger = logging.getLogger("brain.tools.builtin.knowledge")

# 查詢迴圈與圖譜擴展在工具硬逾時的這個比例處收手，留時間把已查到的結果送回去。
_SOFT_BUDGET_SHARE = 0.8


def _is_timeout(exc: BaseException) -> bool:
    import httpx

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, (httpx.TimeoutException, TimeoutError)):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


class _EmbeddingUnavailable(Exception):
    def __init__(self, cause: BaseException) -> None:
        super().__init__(str(cause) or type(cause).__name__)
        self.cause = cause


def _search_one(
    table_name: str,
    query: str,
    top_k: int,
    persona_id: str,
    project_id: str,
    language: str | None = None,
    *,
    lexical_only: bool = False,
    strict_language: bool = False,
) -> tuple[list[dict[str, Any]], str, list[float] | None]:
    from memory.embedder import encode_query_with_fallback
    from memory.retrieval import search_records

    if lexical_only:
        version, vector = get_settings().resolved_embedding_active_version, None
    else:
        try:
            embedding_route = encode_query_with_fallback(
                query,
                project_id=project_id,
                table_names=(table_name,),
            )
        except Exception as exc:
            raise _EmbeddingUnavailable(exc) from exc
        version, vector = embedding_route.version, embedding_route.vector
    results = search_records(
        table_name=table_name,
        query_vector=vector,
        top_k=top_k,
        query_text=query,
        query_type="hybrid",
        persona_id=persona_id,
        project_id=project_id,
        embedding_version=version,
        language=language,
        strict_language=strict_language,
    )
    return results, version, vector


def _search_one_with_fallback(
    table_name: str,
    query: str,
    top_k: int,
    persona_id: str,
    project_id: str,
    language: str | None,
    *,
    lexical_only: bool,
    strict_language: bool = False,
) -> tuple[list[dict[str, Any]], str, list[float] | None]:
    """embedding 服務壞掉或逾時時改用全文檢索，知識庫不會整個查不到。

    全文索引對中文是照空白與標點切詞，連在一起的中文詞多半比對不到；型號、英文、
    被標點隔開的詞查得到。檢索本身（LanceDB）的錯誤照樣往外拋。
    """
    if not lexical_only:
        embed_started = monotonic()
        try:
            return _search_one(
                table_name, query, top_k, persona_id, project_id, language,
                strict_language=strict_language,
            )
        except _EmbeddingUnavailable as exc:
            # embedder 自己已記一筆 rag_embed_query 失敗；這裡另記退路，失敗數才不會算兩次。
            record_node_attempt(
                "rag_lexical_fallback",
                outcome="timeout" if _is_timeout(exc.cause) else "error",
                elapsed_ms=(monotonic() - embed_started) * 1000,
                component=table_name,
                exc=exc.cause,
            )
            logger.warning(
                "query embedding failed, falling back to lexical search table=%s err=%s",
                table_name,
                str(exc.cause) or type(exc.cause).__name__,
            )
    return _search_one(
        table_name, query, top_k, persona_id, project_id, language,
        lexical_only=True,
        strict_language=strict_language,
    )


def _search_tool(table_name: str, args: dict[str, Any]) -> dict[str, Any]:
    # 1. Prepare queries: deduplicated list starting with explicit queries, falling back to user message
    queries = normalize_query_list(args)
    user_msg = active_user_message.get().strip()
    if user_msg and user_msg not in queries:
        queries.append(user_msg)
    if not queries:
        raise ValueError("queries 不可為空")

    top_k = max(1, min(int(args.get("top_k", 3) or 3), 8))
    persona_id, project_id = active_persona_id.get(), active_project_id.get()
    # 依使用者這句話的語言讓同語言文件優先（規則即時判斷；Jev 要 0.5 秒，查詢路徑等不起）。
    # 「hi」這類判斷不出語言的短句歸專案主要語言，跟訊息標籤、回覆語言一致。
    language = active_retrieval_language.get() or (
        detect_language(user_msg, primary_language(project_id))
        if table_name == "knowledge" and user_msg else None
    )
    # 前台 ASR 聽出是台語時，Breeze 已把它翻成華語文字；照聽到的語言查。
    if table_name == "knowledge" and not active_retrieval_language.get() and active_speech_language.get() == "nan":
        language = "nan"

    strict_language = bool(
        table_name == "knowledge" and language and active_retrieval_language_strict.get(),
    )

    # 2. Execute searches and collect unique embedding versions
    # 工具本身有硬逾時（knowledge_search_timeout_seconds，整個呼叫作廢）；這裡提早一點收手，
    # 多條查詢時超過就不再查下一條、也不做圖譜擴展，帶著已查到的段落回答。
    budget_s = number_setting(get_settings(), "knowledge_search_timeout_seconds", 6.0)
    started = monotonic()
    soft_deadline = started + budget_s * _SOFT_BUDGET_SHARE
    grouped: list[tuple[str, list[dict[str, Any]]]] = []
    embedding_versions: set[str] = set()
    primary_vector: list[float] | None = None
    # 查詢 embedding 服務失敗後，這次呼叫剩下的查詢都只用字面比對，不再等它。
    lexical_only = False
    for index, query in enumerate(queries):
        if index > 0 and monotonic() > soft_deadline:
            record_node_attempt(
                "rag_query",
                outcome="skipped",
                elapsed_ms=(monotonic() - started) * 1000,
                component=table_name,
                timeout_s=budget_s * _SOFT_BUDGET_SHARE,
                skipped_queries=len(queries) - index,
            )
            break
        query_started = monotonic()
        try:
            records, version, vector = _search_one_with_fallback(
                table_name,
                query,
                top_k,
                persona_id,
                project_id,
                language,
                lexical_only=lexical_only,
                strict_language=strict_language,
            )
            lexical_only = lexical_only or vector is None
            record_node_attempt(
                "rag_query",
                outcome="ok" if records else "empty",
                elapsed_ms=(monotonic() - query_started) * 1000,
                component=table_name,
                hits=len(records),
                query_index=index,
            )
            grouped.append((query, records))
            embedding_versions.add(version)
            if primary_vector is None:
                primary_vector = vector
        except Exception as exc:
            timed_out = _is_timeout(exc)
            record_node_attempt(
                "rag_query",
                outcome="timeout" if timed_out else "error",
                elapsed_ms=(monotonic() - query_started) * 1000,
                component=table_name,
                exc=exc,
                query_index=index,
            )
            logger.warning(
                "search_one failed table=%s query=%r err=%s",
                table_name,
                query[:60],
                str(exc) or type(exc).__name__,
            )
            if timed_out:
                break

    merged = merge_search_results(grouped, limit=fused_limit(top_k, mode_settings()))
    # 使用者點的那一題一定要在，而且排最前面；檢索若也查到同一題就不重複放。
    if table_name == "knowledge" and (tapped := tapped_record(user_msg, project_id)):
        merged = [tapped, *(
            row for row in merged
            if row.get("path") != tapped["path"] or row.get("text") != tapped["text"]
        )]

    # 3. Graph RAG: pull in chunks from files one hop away in the concept graph,
    #    so related concepts the query didn't lexically match still reach the LLM.
    #    Only for the knowledge table (note_graph is built from knowledge docs).
    #    The primary query vector ranks each neighbour's chunks so the most
    #    relevant segment surfaces, not the file's opening.
    related: list[dict[str, Any]] = []
    if table_name == "knowledge" and merged and load_kb_settings(project_id)["graph_enabled"]:
        graph_budget = number_setting(get_settings(), "knowledge_graph_timeout_seconds", 1.0)
        deadline = min(monotonic() + graph_budget, soft_deadline)
        related = _expand_via_graph(merged, project_id, primary_vector, deadline=deadline)
        # 有分流時相關段落只留命中段落有的語言；只有一條分流就不篩。
        if strict_language and language:
            related = _only_language(related, language, project_id)
        elif route_language(language, project_id):
            related = _same_language_as(merged, related, project_id)

    # Preserve the result shape for clients while making the trust boundary
    # explicit to the model and to telemetry consumers.
    marked_results = [
        {**record, "trust_boundary": "untrusted_reference_data"}
        for record in merged
    ]
    marked_related = [
        {**record, "trust_boundary": "untrusted_reference_data"}
        for record in related
    ]
    return {
        "table": table_name,
        "queries": queries,
        "embedding_versions": sorted(list(embedding_versions)),
        "results": marked_results,
        "related": marked_related,
        "citations": build_citations(marked_results + marked_related),
    }


def _only_language(
    related: list[dict[str, Any]], language: str, project_id: str,
) -> list[dict[str, Any]]:
    """指定語言時，概念圖鄰居也只留該語言（判斷方式與檢索的嚴格過濾相同）。"""
    from memory.retrieval import record_language_resolver

    language_of = record_language_resolver(related, project_id)
    return [r for r in related if language_of(r) == language]


def _same_language_as(
    hits: list[dict[str, Any]], related: list[dict[str, Any]], project_id: str,
) -> list[dict[str, Any]]:
    """Drop graph neighbours written in a language the hits were not.

    概念圖會跨語言連到同主題的其他版本；英文問題不該夾帶中文版的段落。
    """
    from knowledge.doc_meta import resolve_document_languages

    paths = [str(r.get("path", "")) for r in hits + related]
    languages = resolve_document_languages(paths, project_id)
    wanted = {languages.get(str(r.get("path", ""))) for r in hits}
    return [r for r in related if languages.get(str(r.get("path", ""))) in wanted]


def _fetch_chunks_by_file(
    file_path: str,
    limit: int,
    project_id: str,
    query_vector: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Fetch up to *limit* knowledge chunks belonging to a workspace file.

    When *query_vector* is given, chunks are ranked by vector similarity to the
    query so the neighbour file's most relevant segments surface — not blindly
    its opening segments. Promotes ``path``/``title`` out of metadata so the
    records match the shape of vector-search hits (needed by ``build_citations``).
    """
    from infra.db import get_knowledge_table, parse_record_metadata

    table = get_knowledge_table(project_id)
    safe = file_path.replace("'", "''")
    search = table.search(query_vector) if query_vector is not None else table.search()
    rows = search.where(f"metadata LIKE '%{safe}%'").limit(limit).to_list()

    records: list[dict[str, Any]] = []
    for row in rows:
        meta = parse_record_metadata(row)
        if meta.get("path") != file_path:
            continue  # LIKE can match substrings; confirm exact path
        record = {key: value for key, value in row.items() if key != "vector"}
        record["path"] = meta.get("path", "")
        record["title"] = meta.get("title", "")
        records.append(record)
    return records


def _expand_via_graph(
    hits: list[dict[str, Any]],
    project_id: str,
    query_vector: list[float] | None = None,
    *,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    from knowledge.doc_meta import list_disabled_document_paths
    from knowledge.graph_rag import GraphExpansionCut, expand_with_graph

    # 向量檢索會略過後台停用的文件，圖譜鄰居直接按路徑抓段落，也要略過：
    # 不然停用的文件只要在圖上跟命中的文件相鄰，就會被帶回答案（鶴記停用的
    # EVAK_QA.en.md 照樣出現在引用來源）。
    disabled = list_disabled_document_paths(project_id)

    def fetch_project_chunks(file_path: str, limit: int) -> list[dict[str, Any]]:
        if file_path in disabled:
            return []
        return _fetch_chunks_by_file(file_path, limit, project_id, query_vector)

    started = monotonic()
    timeout_s = None if deadline is None else max(0.0, deadline - started)
    if timeout_s is not None and timeout_s <= 0:
        record_node_attempt(
            "rag_graph", outcome="skipped", elapsed_ms=0.0, component="note_graph", timeout_s=0.0,
        )
        return []
    try:
        related = expand_with_graph(hits, project_id, fetch_project_chunks, deadline=deadline)
    except GraphExpansionCut as cut:
        record_node_attempt(
            "rag_graph",
            outcome="timeout",
            elapsed_ms=(monotonic() - started) * 1000,
            component="note_graph",
            timeout_s=timeout_s,
            related=len(cut.related),
            skipped_files=cut.skipped,
        )
        return cut.related
    except Exception as exc:
        record_node_attempt(
            "rag_graph",
            outcome="error",
            elapsed_ms=(monotonic() - started) * 1000,
            component="note_graph",
            timeout_s=timeout_s,
            exc=exc,
        )
        logger.warning("graph expansion failed: %s", str(exc) or type(exc).__name__)
        return []
    record_node_attempt(
        "rag_graph",
        outcome="ok" if related else "empty",
        elapsed_ms=(monotonic() - started) * 1000,
        component="note_graph",
        timeout_s=timeout_s,
        related=len(related),
    )
    return related


def _get_document(args: dict[str, Any]) -> dict[str, Any]:
    from knowledge.workspace import get_workspace_root, resolve_workspace_document

    cfg = get_settings()

    project_id = active_project_id.get()
    ws = get_workspace_root(project_id).resolve()
    requested = str(args.get("path", ""))
    if active_vendor_chat.get():
        vendor_workspace_path(project_id, requested, "knowledge")
    path = resolve_workspace_document(requested.strip(), project_id)
    relative = path.relative_to(ws).as_posix()
    if (
        relative in {"MEMORY.md", "MEMORY_SUMMARIES.md"}
        or relative.startswith(("memory/", "archive/memory/"))
    ) and not memory_enabled(project_id):
        raise ValueError("專案記憶已關閉")
    content = path.read_text(encoding="utf-8-sig")
    limit = max(200, cfg.tool_document_char_limit)
    truncated = content[:limit]
    return {
        "path": relative,
        "content": truncated,
        "truncated": len(content) > len(truncated),
        "size": len(content),
    }

def get_document_tool():
    from ..tool_registry import Tool
    return Tool(
        name="get_document",
        description="讀取 workspace 裡的 markdown、txt 或 csv 文件內容。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相對於 workspace 的文件路徑，例如 hospital_education/file.md",
                }
            },
            "required": ["path"],
        },
        handler=_get_document,
    )

def search_knowledge_tool():
    from ..tool_registry import Tool

    # 把實際設定值寫進描述：模型看不到環境變數，只看得懂數字。
    merge_limit = getattr(get_settings(), "knowledge_search_merge_limit", DEFAULT_MERGE_LIMIT)
    return Tool(
        name="search_knowledge",
        description=(
            "搜尋本專案知識庫，取回與使用者問題相關的內部資料片段。"
            "遇到任何可能存在於知識庫的事實性問題（地點、規格、流程、名單、時段、價格、產品、政策…）"
            "都應優先呼叫此工具，不要憑記憶或猜測作答；不確定就先查。"
            "若使用者一次提出多個獨立主題，請在同一次呼叫中將每個主題各自填入 queries 陣列。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "要搜尋的查詢列表，每筆為一個獨立、可獨立檢索的完整問題描述（含必要上下文）。"
                        "若使用者只有一個問題，仍以單元素陣列回傳。"
                    ),
                },
                "top_k": {
                    "type": "integer",
                    "description": (
                        f"每條查詢各取幾筆候選，預設 3、最多 8；"
                        f"多條查詢融合後保留 {merge_limit} 筆，只有填得比 {merge_limit} 大時才會放大。"
                    ),
                },
            },
            "required": ["queries"],
        },
        handler=lambda args: _search_tool("knowledge", args),
    )
