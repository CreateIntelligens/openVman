import json
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from memory.thresholds import SimilarityThresholds, thresholds_for

API_INTERNAL_PORT = 8100
GEMMA_DIMENSIONS = 768


@dataclass(frozen=True, slots=True)
class EmbeddingBackend:
    """Resolved embedding backend contract for one version alias."""

    version: str
    provider: str
    model: str
    api_key: str
    base_url: str
    dimensions: int | None


class BrainSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent.parent / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # === 環境 ===
    env: str = "dev"  # dev | prod
    brain_role: Literal["admin", "chat"] = "admin"
    brain_workers: int = Field(default=1, ge=1, le=64)
    # 0 retains Python's executor default; benchmark before increasing it.
    brain_thread_pool_size: int = Field(default=0, ge=0, le=512)
    brain_coordination_dir: str = ""

    @model_validator(mode="after")
    def validate_role_workers(self) -> "BrainSettings":
        if self.brain_role == "admin" and self.brain_workers != 1:
            raise ValueError("admin role requires BRAIN_WORKERS=1")
        return self

    # 沒帶 project_id 的請求落在哪個專案；"default" 是它的保留別名。
    default_project_id: str = Field(default="default", validation_alias="DEFAULT_PROJECT_ID")

    # === LLM 設定 ===
    llm_provider: str = "gemini"
    llm_api_key: str = ""
    llm_api_keys: str = ""
    llm_model: str = "gemini-3.5-flash-lite"
    llm_fallback_model: str = ""
    llm_base_url: str = ""
    llm_temperature: float = 0.3
    # 串流回應要求最後一個 chunk 附帶 usage（OpenAI 相容 stream_options）。
    llm_stream_include_usage: bool = True
    llm_key_cooldown_seconds: int = 60
    llm_key_long_cooldown_seconds: int = 300
    llm_fallback_chain: str = ""
    llm_max_fallback_hops: int = 4
    llm_disable_model_discovery: bool = False
    # 單一 hop 最長多久：聊天回合以外的非串流呼叫（建圖譜、摘要）照這個等完整回應；
    # 串流的 hop 從送出到最後一個 chunk 也不超過它（防止慢慢滴的串流）。
    llm_request_timeout_seconds: float = 20.0
    # --- 回答路徑逾時（docs/specs/03_BRAIN_SPEC.md「回答路徑逾時」）---
    # 連不上就換下一站；正常建連線在 0.3 秒內。
    llm_connect_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    # 串流的 socket 讀取逾時：第一個 chunk 前算 timeout_first_token，之後兩個 chunk 間隔
    # 超過算 timeout_stall（httpx 一個請求只有一個讀取逾時，兩者共用）。flash-lite 首字
    # 約 1.1–1.4 秒，7 秒是 5 倍餘裕。
    llm_first_token_timeout_seconds: float = Field(default=7.0, gt=0, le=60)
    # 聊天回合內的非串流 hop（強制工具那一輪、/chat 不帶工具的單輪）等整段回應的上限。
    llm_nonstream_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # 聊天回合內每一次 LLM 呼叫，跨所有 hop 到拿到回應的總預算；用完就不再換站，
    # 直接走原本的失敗路徑（502 LLM_OVERLOAD），使用者不必等每一站各自逾時。
    llm_first_token_budget_seconds: float = Field(default=15.0, gt=0, le=120)
    prompt_system_char_budget: int = 100000
    prompt_total_char_budget: int = 150000
    prompt_context_char_budget: int = 20000
    prompt_history_char_budget: int = 15000
    prompt_history_summary_char_budget: int = 5000
    prompt_soul_char_budget: int = 20000
    prompt_memory_char_budget: int = 20000
    prompt_agents_char_budget: int = 10000
    prompt_tools_char_budget: int = 10000
    prompt_identity_char_budget: int = 3000
    prompt_learnings_char_budget: int = 8000
    prompt_errors_char_budget: int = 5000
    live_gemini_model: str = "gemini-3.8-live"
    live_gemini_system_instruction: str = ""
    live_gemini_output_audio_transcription: bool = True
    live_gemini_tools_enabled: bool = True
    live_gemini_thinking_level: str = ""
    live_gemini_context_compression: bool = True
    # 逗號分隔；空字串表示不指定（Gemini 預設回簡體）。
    live_gemini_transcription_languages: str = "zh-TW"
    # 知識庫有台語文件的專案，Live 會把轉錄成中文字的句子另送這個模型聽是不是台語。
    # 13 句（台語 8、華英西 5）：3.5-flash-lite 台語 8/8、西語誤判 1，p50 1.4 s；3.5-flash 漏 1 句台語、2.3 s。
    live_audio_language_id_model: str = "gemini-3.5-flash-lite"
    # 打開時，聽台語前先問 Gemini Decisions（約 0.4 s），有把握就直接回，
    # 沒把握才等上面那個模型（約 1.8 s）。兩個同時送出，關掉就完全照舊。
    audio_language_decision_enabled: bool = False
    audio_language_decision_model: str = "gemini-decision-1"
    audio_language_decision_timeout_seconds: float = Field(default=2.0, gt=0, le=10)
    # 文字回合的預取（search_knowledge／web／memory）在送給模型前做完，這段時間使用者
    # 只能乾等；search_web 最長約 20 秒。知識庫查詢通常 1 秒內回來，超過的那項改由模型自己查。
    live_gemini_prefetch_timeout_seconds: float = Field(default=1.0, gt=0, le=10)

    # === Embedding 設定 ===
    # EmbeddingGemma 2（2026-10 取代 BGE-M3，scripts/experiments/embeddinggemma2/）。版本機制保留：
    # 換模型時新版本寫進另一組資料表，建好前查詢退回有索引的版本。
    embedding_active_version: str = "gemma"
    embedding_version_order: str = "gemma"
    embedding_service_url: str = ""
    embedding_service_token: str = ""
    embedding_service_timeout: float = 30.0
    embedding_service_chunk_size: int = 32
    embedding_service_max_retries: int = 3
    embedding_service_retry_base_delay: float = 0.25
    embedding_service_retry_max_delay: float = 8.0
    # 查詢時的 embedding（使用者那一句）：GPU 上單句幾十毫秒，等不起建索引那套 30 秒×3 次。
    # 每次嘗試 2 秒、最多重試 1 次；建索引、記憶整理照上面的長設定。
    embedding_query_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    embedding_query_max_retries: int = Field(default=1, ge=0, le=3)
    embedding_query_cache_size: int = Field(default=1024, ge=0, le=16384)
    embedding_write_identity: str = ""
    embedding_identity_aliases: str = ""
    embedding_gemma_model: str = "google/embeddinggemma-2"
    embedding_gemma_revision: str = "914f7f89142e33e77833254d9c9b90c3cef7303b"
    lancedb_path: str = "/data/projects/default/lancedb"
    knowledge_index_state_path: str = "/data/knowledge_index_state.json"
    chunk_char_limit: int = 500
    chunk_overlap_ratio: float = 0.15
    # 向量門檻（檢索、去重、記憶合併、夢境整理、語意切段）一律是 cosine 相似度，
    # 每個 embedding 版本一組，寫在 memory/thresholds.py。要調整時填 JSON，
    # 依版本覆寫部分欄位，例如 {"gemma": {"retrieval": 0.68}}。
    embedding_thresholds: str = ""

    # === 記憶設定 ===
    short_term_memory_rounds: int = 20
    rag_knowledge_top_k: int = 5
    rag_memory_top_k: int = 3
    rag_rerank_candidate_multiplier: int = 4
    rag_rrf_k: int = 60
    rag_query_expansion_enabled: bool = False
    rag_query_expansion_max_terms: int = 3
    rag_query_expansion_model: str = ""
    max_session_rounds: int = 100
    # 只管進行中的 session 能接話多久；對話紀錄另存，不受這個期限影響。
    max_session_ttl_minutes: int = 30 * 24 * 60
    session_db_path: str = "/data/projects/default/sessions.db"
    memory_maintenance_interval_seconds: int = 300
    memory_decay_rate_per_day: float = 0.005
    memory_importance_weight: float = 0.03

    # === Auto Recall 設定 ===
    auto_recall_enabled: bool = True
    auto_recall_query_mode: str = "message"  # message | recent | full
    auto_recall_recent_user_turns: int = 3
    auto_recall_recent_user_chars: int = 300
    auto_recall_max_summary_chars: int = 500
    auto_recall_timeout_ms: int = 3000
    auto_recall_cache_ttl_ms: int = 15000
    auto_recall_max_cache_entries: int = 1000
    auto_recall_use_llm_summarizer: bool = True
    # 有 TYPESAFE_API_KEY 時先用 Jev 篩相關記憶並條列，省掉摘要那次 LLM 呼叫；
    # Jev 失敗才退回 LLM 摘要。
    auto_recall_use_jev_filter: bool = True
    auto_recall_llm_model: str = ""

    # === Privacy Filter 設定 ===
    # 預設關：只偵測、只寫稽核與後台提醒，又占用 Clef；需要的部署再打開。
    privacy_filter_enabled: bool = False
    # 使用者每句話背景問 Clef 有沒有個資；實測每句約 0.85 秒，逾時就當沒掃。
    privacy_clef_timeout_seconds: float = 3.0
    # /chat 的 no_answer：知識庫有引用時再問決策鏈「回覆是不是在說查不到」，每輪多約 0.1–0.2 秒。
    no_answer_judge_enabled: bool = True
    no_answer_judge_timeout_seconds: float = Field(default=0.8, gt=0, le=5)
    # 同時在掃的上限，滿了就跳過這句，不跟每輪決策搶 Clef。
    privacy_max_inflight: int = 2
    privacy_filter_cache_size: int = 512
    privacy_filter_block_categories: str = "secret"

    # === 歸檔設定 ===
    errors_rotation_max_lines: int = 200
    transcript_retention_days: int = 30

    # === Dreaming 設定 ===
    dreaming_enabled: bool = False
    dreaming_cron: str = "0 3 * * *"
    dreaming_timezone: str = "Asia/Taipei"
    dreaming_lookback_days: int = 7
    dreaming_min_score: float = 0.80
    dreaming_min_recall_count: int = 3
    dreaming_min_unique_queries: int = 3
    dreaming_candidate_limit: int = 100

    # === 對話備份（VH-389）===
    # 每天在 session_backup_hour 點（台北時間）把所有專案的對話依語言匯出成檔案，
    # 只留最近 session_backup_keep 份。空的 session_backup_dir 表示 /data/backups/sessions。
    session_backup_enabled: bool = True
    session_backup_hour: int = Field(default=3, ge=0, le=23)
    session_backup_keep: int = Field(default=30, ge=1)
    session_backup_dir: str = ""

    # === Agent 設定 ===
    agent_loop_max_rounds: int = 6
    tool_call_timeout_seconds: int = 30
    # 整個聊天回合（準備、檢索、工具輪）的預算：用完就不再開下一輪工具，改用已拿到的
    # 工具結果直接作答（ToolPhaseError 的既有退路）；工具逾時也不會超過剩下的預算。
    chat_turn_budget_seconds: float = Field(default=30.0, gt=0, le=600)
    # search_knowledge（含伺服器先查的那一次）的上限：查詢多條時超過就不再查下一條、
    # 也略過圖譜擴展，帶已查到的回答；整個工具逾時則這輪不帶知識庫作答。
    knowledge_search_timeout_seconds: float = Field(default=6.0, gt=0, le=60)
    # 圖譜鄰居擴展的預算（逐個鄰居檢查），超過就只用直接命中的段落。
    knowledge_graph_timeout_seconds: float = Field(default=1.0, gt=0, le=10)
    tool_document_char_limit: int = 4000
    # e.g. "gemini-2.0-flash-lite" for faster forced tool calls
    forced_tool_model_override: str = ""
    forced_tool_max_tokens: int = 400
    # 一般使用者回合的第一次 LLM 呼叫強制走 search_knowledge，避免模型憑記憶亂答。
    chat_force_knowledge_search: bool = True
    # 強制查完知識庫後的回合不再提供 search_knowledge（避免重複翻書），
    # 但 search_web、wiki、技能等其他工具照常；問天氣這類題目仍能上網查。
    chat_answer_pass_excludes_knowledge_search: bool = True
    # 伺服器先用使用者原句（加上一句問題）查好知識庫再叫 LLM，
    # 省掉只為了產生 search_knowledge 呼叫的那一次（約 1.2 秒）。
    chat_prefetch_knowledge_search: bool = True
    # 有知識庫的專案一律先查，不再由每輪決策的 needs_knowledge 決定要不要查：Clef 實測
    # 12 句醫院問題只有 1 句高信心為是，「骨科早上的門診是幾點」還判成否（答題時沒有知識庫）；
    # 不確定帶原本要多一次只為了產生 search_knowledge 呼叫的 LLM 呼叫（約 1.2 秒），
    # 先查只花約 0.3 秒檢索。關掉就回到決策判定：是→先查、不確定→強制工具那一輪、否→不查。
    # 只在 chat_prefetch_knowledge_search 開啟時有效。
    chat_prefetch_knowledge_always: bool = True

    # Per-turn typed decisions use the shared Brain provider chain. Group switches
    # allow operational rollback without changing provider configuration.
    turn_decisions_enabled: bool = Field(default=True, validation_alias="TURN_DECISIONS_ENABLED")
    turn_decisions_retrieval_enabled: bool = Field(default=True, validation_alias="TURN_DECISIONS_RETRIEVAL_ENABLED")
    turn_decisions_language_enabled: bool = Field(default=True, validation_alias="TURN_DECISIONS_LANGUAGE_ENABLED")
    turn_decisions_tone_enabled: bool = Field(default=True, validation_alias="TURN_DECISIONS_TONE_ENABLED")
    turn_decisions_previous_picture_enabled: bool = Field(default=True, validation_alias="TURN_DECISIONS_PREVIOUS_PICTURE_ENABLED")
    turn_decisions_timeout_seconds: float = Field(default=2.0, gt=0, le=10, validation_alias="TURN_DECISIONS_TIMEOUT_SECONDS")
    # Clef（本機 llama.cpp）整批 5 題約 0.39～0.52 秒（隨歷史長度），0.4 秒會在帶歷史時逾時。
    # Clef 單次約 450～800 ms（約每 1,000 tokens 0.5 秒，跟其他決策同時跑會再慢），0.6 秒時
    # 2026-10-13 有六成逾時轉 Jev：逾時要先等滿 0.6 秒再加 Jev 約 0.35 秒，比讓 Clef 跑完還慢。
    # 調到 0.8；Clef 真的掛掉時有斷路器（core/provider_health）連續失敗兩次就先跳過 60 秒。
    turn_decisions_hop_timeout_seconds: float = Field(default=0.8, gt=0, le=5, validation_alias="TURN_DECISIONS_HOP_TIMEOUT_SECONDS")
    turn_decisions_noul_positive_threshold: float = Field(default=0.7, ge=0, le=1, validation_alias="TURN_DECISIONS_NOUL_POSITIVE_THRESHOLD")
    turn_decisions_noul_negative_threshold: float = Field(default=0.1, ge=0, le=1, validation_alias="TURN_DECISIONS_NOUL_NEGATIVE_THRESHOLD")
    turn_decisions_choice_confidence_threshold: float = Field(default=0.8, ge=0.5, le=1, validation_alias="TURN_DECISIONS_CHOICE_CONFIDENCE_THRESHOLD")
    turn_decisions_choice_margin_threshold: float = Field(default=0.2, ge=0, le=1, validation_alias="TURN_DECISIONS_CHOICE_MARGIN_THRESHOLD")
    # 回答附圖改由決策鏈從前 5 筆附圖檢索結果選最能回答的一筆（或都不選）；關閉、逾時、失敗時
    # 照原本顯示距離最近那筆。Clef 沒把握時仍會硬選，選對的信心多在 0.6 以上（2026-10-12）。
    chat_reference_media_decision_enabled: bool = Field(default=True, validation_alias="CHAT_REFERENCE_MEDIA_DECISION_ENABLED")
    chat_reference_media_timeout_seconds: float = Field(default=1.0, gt=0, le=5, validation_alias="CHAT_REFERENCE_MEDIA_TIMEOUT_SECONDS")
    chat_reference_media_min_confidence: float = Field(default=0.6, ge=0, le=1, validation_alias="CHAT_REFERENCE_MEDIA_MIN_CONFIDENCE")

    @model_validator(mode="after")
    def validate_turn_decision_thresholds(self) -> "BrainSettings":
        if self.turn_decisions_noul_negative_threshold >= self.turn_decisions_noul_positive_threshold:
            raise ValueError("turn decision negative threshold must be below positive threshold")
        return self

    # Jev（TypeSafe System One）：外部 API。舊名 JEV_SHADOW_BASE_URL 照讀。
    jev_base_url: str = Field(
        default="https://api.typesafe.ai",
        validation_alias=AliasChoices("JEV_BASE_URL", "JEV_SHADOW_BASE_URL"),
    )
    typesafe_api_key: str = ""
    # save_memory 授權改由 Jev 判斷；沒設 key 或呼叫失敗時退回關鍵字規則。
    jev_memory_gate_enabled: bool = True
    # 使用者訊息存進去時先用規則判語言，再在背景問 Jev 校正（36 句測試 Jev 36/36、
    # 規則 33/36，見 scripts/experiments/lang-detect）。關掉就只用規則。
    jev_language_enabled: bool = True
    jev_gate_timeout_seconds: float = Field(default=2.0, gt=0, le=10)
    # 串流辨識的定稿跟最後暫定字幕不同時，問 Jev 送哪一個（memory/asr_judge.py）。
    # 使用者在等這句送出，逾時就照定稿；Jev p50 約 0.3 秒。
    asr_final_judge_enabled: bool = True
    asr_final_judge_timeout_seconds: float = Field(default=1.0, gt=0, le=5)
    # 第一輪平行查完後，最多再允許幾輪追加工具（例如補查一次網路或讀一頁），
    # 之後不帶工具只能作答；避免模型一輪一查拖到七、八次呼叫。
    chat_max_followup_tool_rounds: int = 1
    # 多條查詢（AI 改寫 + 原句）RRF 融合後最多餵給模型幾個片段；
    # 若只依單一查詢的 top_k 截斷，多查詢等於白查。
    knowledge_search_merge_limit: int = 5

    # === Web Search ===
    gateway_base_url: str = "http://backend:8200"
    redis_url: str = ""
    # Optional complete override. When empty, the canonical TWO_MD_BASE_URLS
    # order is used unless legacy primary/fallback variables are configured.
    url2md_base_urls: str = ""
    url2md_primary_url: str = ""
    url2md_fallback_urls: str = ""
    url2md_search_enabled: bool = True
    url2md_read_enabled: bool = True
    web_search_max_chars: int = 3000
    web_search_max_results: int = 8
    # 逗號分隔的網域黑名單，子網域一併排除；例如 zh.wikipedia.org
    web_search_blocked_domains: str = ""
    # read_web_page 一次最多帶幾個網址：2md /v1/batch 讓多頁併成一個請求，
    # 但頁數越多上游越慢，且整批共用一個逾時，所以設上限。
    web_read_max_urls: int = 5
    # 整條 fallback 鏈的總預算（秒）。逾時是「每台」計算的，三台加起來會遠超過
    # 一次對話能等的時間，所以要有一個全域上限：預算用完就不再試下一台。
    url2md_total_budget_s: float = 20.0
    url2md_max_attempts: int = 3
    url2md_retry_base_delay_s: float = 0.25
    url2md_retry_max_delay_s: float = 2.0
    # 某台連續失敗後暫時跳過的秒數。沒有這個，每個請求都要為同一台掛掉的主機
    # 重新付一次逾時代價。
    url2md_circuit_cooldown_s: float = 60.0
    url2md_coordination_enabled: bool = True
    url2md_coordination_redis_url: str = ""
    url2md_coordination_namespace: str = "brain:url2md"
    url2md_half_open_lease_s: float = 5.0

    # === Wiki 發布（publish_wiki）===
    # 預設關閉且不帶網址：開了模型就能把對話內容發到外部站台，要明確設定
    # WIKI_PUBLISH_ENABLED=true 與 WIKI_API_BASE_URL 才提供這個工具。
    wiki_api_base_url: str = ""
    wiki_publish_enabled: bool = False
    wiki_publish_max_chars: int = 100000
    wiki_publish_timeout_seconds: float = 30.0

    # === 備用 Provider Keys ===
    gemini_api_key: str = ""
    groq_api_key: str = ""
    openai_api_key: str = ""
    voyage_api_key: str = ""

    # === 安全設定 ===
    gateway_internal_token: str = ""
    max_input_length: int = 500
    qa_image_max_bytes: int = 10 * 1024 * 1024
    qa_image_max_side_px: int = Field(default=8192, gt=0, validation_alias="QA_IMAGE_MAX_SIDE_PX")
    # Backend 已先擋一次；Brain 自己也要有上限，內部呼叫端才不能塞無限大的檔。
    knowledge_upload_max_bytes: int = Field(
        default=100 * 1024 * 1024,
        validation_alias="KNOWLEDGE_UPLOAD_MAX_BYTES",
    )
    enable_content_filter: bool = True
    # 每個呼叫者（每把 API key、Embed key、每個帳號）每分鐘上限。一把 Embed key 常由整群
    # kiosk 共用，90 只夠約 15 台；1,200 約為每秒 20 題，夠 100 台以上。
    request_rate_limit_per_minute: int = 1200
    block_prompt_injection: bool = True
    allowed_channels: str = "web,api,kiosk,admin,system"

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def lancedb_resolved_path(self) -> str:
        """展開 ~ 為完整路徑"""
        return str(Path(self.lancedb_path).expanduser())

    @property
    def session_db_resolved_path(self) -> str:
        """展開 session db 路徑。"""
        return str(Path(self.session_db_path).expanduser())

    @property
    def knowledge_index_state_resolved_path(self) -> str:
        """展開知識索引狀態檔路徑。"""
        return str(Path(self.knowledge_index_state_path).expanduser())

    @property
    def resolved_embedding_active_version(self) -> str:
        return self._normalize_embedding_version(self.embedding_active_version)

    @property
    def resolved_embedding_version_order(self) -> list[str]:
        active = self.resolved_embedding_active_version
        ordered = [active]
        for raw_entry in self.embedding_version_order.split(","):
            version = self._normalize_embedding_version(raw_entry)
            if version not in ordered:
                ordered.append(version)
        return ordered

    @property
    def resolved_embedding_identity_aliases(self) -> dict[str, str]:
        """Return explicit legacy alias to document-identity mappings."""
        aliases = {
            "gemma": self._embedding_identity(
                "gemma",
                self.embedding_gemma_model,
                GEMMA_DIMENSIONS,
                "document",
                self.embedding_gemma_revision,
            ),
        }
        raw = self.embedding_identity_aliases.strip()
        if not raw:
            return aliases
        try:
            overrides = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("EMBEDDING_IDENTITY_ALIASES 必須是 JSON object") from exc
        if not isinstance(overrides, dict):
            raise ValueError("EMBEDDING_IDENTITY_ALIASES 必須是 JSON object")
        for alias, identity in overrides.items():
            normalized_alias = self._normalize_embedding_version(str(alias))
            normalized_identity = str(identity).strip()
            self._validate_embedding_identity(normalized_identity)
            aliases[normalized_alias] = normalized_identity
        return aliases

    @property
    def resolved_embedding_write_identity(self) -> str:
        identity = self.embedding_write_identity.strip()
        if identity:
            self._validate_embedding_identity(identity)
            return identity
        return self.resolved_embedding_identity_aliases[
            self.resolved_embedding_active_version
        ]

    def similarity_thresholds(self, version_or_identity: str | None = None) -> SimilarityThresholds:
        """Cosine thresholds for the embedding version that produced the vectors at hand.

        查詢可能退回另一個版本的索引（切換模型、新版本還沒重建完），門檻要跟著
        實際查的那個版本，不是跟著設定的 active 版本。
        """
        return thresholds_for(
            version_or_identity or self.resolved_embedding_active_version,
            self.embedding_thresholds,
        )

    @property
    def resolved_embedding_query_identities(self) -> list[str]:
        aliases = self.resolved_embedding_identity_aliases
        return [
            self._identity_with_semantics(aliases[version], "query")
            for version in self.resolved_embedding_version_order
        ]

    def resolve_embedding_identity(
        self,
        value: str,
        *,
        input_semantics: str = "document",
    ) -> str:
        normalized = value.strip()
        if normalized.lower() in self.resolved_embedding_identity_aliases:
            normalized = self.resolved_embedding_identity_aliases[normalized.lower()]
        self._validate_embedding_identity(normalized)
        return self._identity_with_semantics(normalized, input_semantics)

    @property
    def resolved_embedding_service_url(self) -> str:
        if self.embedding_service_url.strip():
            return self.embedding_service_url.strip()
        return "http://embedding:8009"

    @property
    def is_embedding_service_external(self) -> bool:
        return bool(self.embedding_service_url.strip())

    @cached_property
    def resolved_privacy_filter_block_categories(self) -> list[str]:
        return [
            item.strip()
            for item in self.privacy_filter_block_categories.split(",")
            if item.strip()
        ]

    @property
    def resolved_llm_api_keys(self) -> list[str]:
        """Combine raw LLM_API_KEYS pool, legacy LLM_API_KEY, and provider-specific key."""
        keys = [k.strip() for k in self.llm_api_keys.split(",") if k.strip()]
        if self.llm_api_key.strip():
            keys.append(self.llm_api_key.strip())

        if not keys:
            if specific_key := self.resolve_api_key_for_provider(self.llm_provider):
                keys.append(specific_key)

        return list(dict.fromkeys(keys))

    @property
    def resolved_llm_models(self) -> list[str]:
        """Return the primary and fallback models without duplicates."""
        models = [self.llm_model.strip()]
        fallback = self.llm_fallback_model.strip()
        if fallback and fallback not in models:
            models.append(fallback)
        return [model for model in models if model]

    @property
    def resolved_fallback_chain(self) -> list[tuple[str, str]]:
        """Parse LLM_FALLBACK_CHAIN into (provider, model) pairs.
        Format: ``provider:model,provider:model,...``
        """
        raw_chain = self.llm_fallback_chain.strip()
        if not raw_chain:
            return [(self.llm_provider, model) for model in self.resolved_llm_models]

        pairs: list[tuple[str, str]] = []
        for entry in raw_chain.split(","):
            if ":" in entry:
                provider, model = entry.split(":", 1)
                if provider.strip() and model.strip():
                    pairs.append((provider.strip(), model.strip()))

        return pairs or [(self.llm_provider, self.llm_model)]

    _BASE_URL_DEFAULTS: dict[str, str] = {
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "groq": "https://api.groq.com/openai/v1",
    }

    @property
    def resolved_llm_base_url(self) -> str:
        """Provide a sane default base URL per provider."""
        if self.llm_base_url:
            return self.llm_base_url
        return self._BASE_URL_DEFAULTS.get(self.llm_provider, "")

    def resolve_base_url_for_provider(self, provider: str) -> str:
        """Return the base URL for a given provider name."""
        if self.llm_base_url and provider == self.llm_provider:
            return self.llm_base_url
        return self._BASE_URL_DEFAULTS.get(provider, "")

    def resolve_api_key_for_provider(self, provider: str) -> str:
        """Return the first API key available for a given provider."""
        key_map = {
            "gemini": self.gemini_api_key,
            "groq": self.groq_api_key,
            "openai": self.openai_api_key,
            "voyage": self.voyage_api_key,
        }
        if key := key_map.get(provider):
            return key

        if provider == self.llm_provider:
            # Check llm_api_keys pool first
            for k in self.llm_api_keys.split(","):
                if stripped := k.strip():
                    return stripped
            return self.llm_api_key.strip()

        return ""

    @property
    def resolved_allowed_channels(self) -> list[str]:
        return [
            channel.strip()
            for channel in self.allowed_channels.split(",")
            if channel.strip()
        ]

    def resolve_embedding_backend(
        self,
        version: str | None = None,
    ) -> EmbeddingBackend:
        resolved_version = self._normalize_embedding_version(
            version or self.embedding_active_version
        )
        model, dimensions = self.embedding_gemma_model, GEMMA_DIMENSIONS
        return EmbeddingBackend(
            version=resolved_version,
            provider=resolved_version,
            model=model,
            api_key=self.embedding_service_token,
            base_url=self.resolved_embedding_service_url,
            dimensions=dimensions,
        )

    def _normalize_embedding_dimensions(self, value: int) -> int | None:
        return value if value > 0 else None

    def _normalize_embedding_version(self, value: str | None) -> str:
        normalized = (value or "").strip().lower()
        if normalized in {"gemma"}:
            return normalized
        raise ValueError(f"embedding version 不支援: {value}")

    @staticmethod
    def _embedding_identity(
        provider: str,
        model: str,
        dimensions: int,
        semantics: str,
        revision: str,
    ) -> str:
        return (
            f"{provider}:{model}:{dimensions}:float32:l2:"
            f"{semantics}:{revision}"
        )

    @staticmethod
    def _validate_embedding_identity(identity: str) -> None:
        parts = identity.split(":")
        if len(parts) != 7 or not all(parts):
            raise ValueError(f"embedding identity 格式不合法: {identity!r}")
        try:
            dimensions = int(parts[2])
        except ValueError as exc:
            raise ValueError(f"embedding identity 維度不合法: {identity!r}") from exc
        if dimensions <= 0:
            raise ValueError(f"embedding identity 維度不合法: {identity!r}")

    @classmethod
    def _identity_with_semantics(cls, identity: str, semantics: str) -> str:
        cls._validate_embedding_identity(identity)
        if semantics not in {"document", "query", "symmetric"}:
            raise ValueError(f"embedding input semantics 不支援: {semantics}")
        parts = identity.split(":")
        parts[5] = semantics
        return ":".join(parts)


_settings: BrainSettings | None = None


def get_settings() -> BrainSettings:
    """Singleton 取得設定實例"""
    global _settings
    if _settings is None:
        _settings = BrainSettings()
    return _settings
