"""openVman backend configuration."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.taigi_words import EXPERIMENTAL as EXPERIMENTAL_HANJI_VERSION

_BACKEND_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
_DEFAULT_SUPPORTED_TYPES = (
    "image/jpeg,image/png,image/webp,"
    "video/mp4,video/quicktime,"
    "audio/mpeg,audio/wav,"
    "application/pdf,"
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
    "application/vnd.openxmlformats-officedocument.presentationml.presentation,"
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


def _split_csv_values(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _service_endpoint(
    base_url: str,
    path: str,
    *,
    websocket: bool = False,
    trim_suffix: str = "",
) -> str:
    try:
        base = urlsplit(base_url.strip())
    except ValueError:
        return ""
    if base.scheme not in ("http", "https") or not base.netloc:
        return ""
    prefix = base.path.rstrip("/")
    if trim_suffix and prefix.endswith(trim_suffix):
        prefix = prefix[:-len(trim_suffix)]
    scheme = base.scheme
    if websocket:
        scheme = {"http": "ws", "https": "wss"}[scheme]
    return urlunsplit((scheme, base.netloc, prefix + path, "", ""))


class TTSRouterConfig(BaseSettings):
    """Immutable backend settings loaded from environment."""

    model_config = SettingsConfigDict(
        env_file=_BACKEND_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        populate_by_name=True,
    )

    # --- Environment ---
    env: str = "prod"
    backend_port: int = Field(default=8200, validation_alias="BACKEND_PORT")

    # --- IndexTTS (primary, voice-cloning) ---
    tts_indextts_url: str = Field(default="", validation_alias="TTS_INDEXTTS_URL")
    tts_indextts_default_character: str = Field(default="", validation_alias="TTS_INDEXTTS_DEFAULT_CHARACTER")
    # 第二台 IndexTTS（nurse24h，同一套 index-tts-vllm API）：獨立引擎 indextts-nurse，
    # 帳號或專案選了才用，不排進部署的備援鏈。留空＝沒設定、不列出。
    tts_indextts_nurse_url: str = Field(default="", validation_alias="TTS_INDEXTTS_NURSE_URL")
    tts_indextts_nurse_default_character: str = Field(
        default="hayley", validation_alias="TTS_INDEXTTS_NURSE_DEFAULT_CHARACTER",
    )
    # 台語那一輪的引擎順序（沒設專案順位時用）：第一個在跑的引擎先念，失敗照後面
    # 的順序換，聲音對應成同一個人；全部失敗才退 Edge。
    tts_taiwanese_fallback_order: str = Field(
        default="cosyvoice,voxcpm,indextts",
        validation_alias="TTS_TAIWANESE_FALLBACK_ORDER",
    )

    # --- AWS Polly ---
    tts_aws_enabled: bool = False
    tts_aws_region: str = "ap-northeast-1"
    tts_aws_access_key_id: str = ""
    tts_aws_secret_access_key: str = ""
    tts_aws_polly_voice_id: str = "Zhiyu"
    tts_aws_polly_engine: str = "neural"
    tts_aws_output_format: str = "pcm"
    tts_aws_sample_rate: int = 24000

    # --- GCP Cloud TTS ---
    tts_gcp_enabled: bool = False
    tts_gcp_project_id: str = ""
    tts_gcp_credentials_json: str = ""
    tts_gcp_voice_name: str = "cmn-TW-Standard-A"
    tts_gcp_audio_encoding: str = "LINEAR16"
    tts_gcp_sample_rate: int = 24000

    # --- Gemini TTS Console ---
    tts_gemini_url: str = Field(default="", validation_alias="TTS_GEMINI_URL")
    # Gemini 語音的部署預設路線；後台「模型供應商」存過之後以後台為準。
    # direct＝用本系統的 Gemini 金鑰直接呼叫 Google（費用算在這把金鑰），
    # relay＝經 TTS_GEMINI_URL 的轉接服務。
    tts_gemini_route: str = Field(
        default="direct", pattern="^(direct|relay)$",
        validation_alias="TTS_GEMINI_ROUTE",
    )
    tts_gemini_model: str = Field(
        default="gemini-3.8-flash-tts", validation_alias="TTS_GEMINI_MODEL",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )

    # --- VoxCPM360 (CastAgent-compatible /api/v1/tts/*) ---
    tts_voxcpm_url: str = Field(default="", validation_alias="TTS_VOXCPM_URL")
    tts_voxcpm_speed: float = Field(
        default=1.0, ge=0.5, le=2.0, validation_alias="TTS_VOXCPM_SPEED",
    )
    tts_voxcpm_api_key: str = Field(
        default="",
        validation_alias="TTS_VOXCPM_API_KEY",
    )
    tts_voxcpm_default_voice: str = Field(
        default="",
        validation_alias="TTS_VOXCPM_DEFAULT_VOICE",
    )
    # VoxCPM diffusion 去噪步數。延遲與步數幾乎線性（實測 31 字：10 步 3.2 秒、
    # 30 步 8.0 秒），而串流的首音延遲幾乎不受影響——多出來的時間全在後續段落。
    # 部署預設是 10；adapter 先前寫死 30，等於把整段合成的時間變成兩倍多。
    tts_voxcpm_inference_timesteps: int = Field(
        default=10,
        validation_alias="TTS_VOXCPM_INFERENCE_TIMESTEPS",
    )
    # 即時串流遇到 VoxCPM 滿載時要不要排隊。排隊時首音常要等 10 秒以上（2026-11-17 壓測
    # 中位數 12 秒），等滿首音逾時才換下一家，白等；reject 時沒空位就立刻回 429，直接換下一家。
    # VoxCPM360 不帶這個參數時照舊排隊，只影響我們自己。整段合成（非串流）不帶。
    tts_voxcpm_stream_queue: str = Field(
        default="reject",
        pattern="^(wait|reject)$",
        validation_alias="TTS_VOXCPM_STREAM_QUEUE",
    )
    # reject 回 429 時隔一下再試幾次。2026-11-17 實測單台 VoxCPM 每秒只消化約 2 句，重試 2 次
    # 只多保住 2～3 句、延遲卻多約 1 秒，所以預設不重試；節點變多、常「只差一點」時再調高。
    tts_voxcpm_busy_retries: int = Field(default=0, ge=0, le=10, validation_alias="TTS_VOXCPM_BUSY_RETRIES")
    tts_voxcpm_busy_retry_seconds: float = Field(
        default=0.5, ge=0, le=5, validation_alias="TTS_VOXCPM_BUSY_RETRY_SECONDS",
    )
    # 逗號分隔的 voice_id 黑名單。上游的聲音清單不是我們維護的，這裡把不想
    # 出現在選單裡的濾掉；預設排除 barbet-hung-yi-lee（另一套固定語者模型，
    # 不是 VoxCPM2 的 zero-shot 克隆，行為與其餘聲音不一致）。
    tts_voxcpm_excluded_voices: str = Field(
        default="barbet-hung-yi-lee",
        validation_alias="TTS_VOXCPM_EXCLUDED_VOICES",
    )

    # --- CosyVoice3 (CastAgent-compatible /v1/*，臺灣台語) ---
    tts_cosyvoice_url: str = Field(default="", validation_alias="TTS_COSYVOICE_URL")
    tts_cosyvoice_api_key: str = Field(
        default="",
        validation_alias="TTS_COSYVOICE_API_KEY",
    )
    tts_cosyvoice_default_voice: str = Field(
        default="",
        validation_alias="TTS_COSYVOICE_DEFAULT_VOICE",
    )
    # 逗號分隔的 voice_id 黑名單，語意同 TTS_VOXCPM_EXCLUDED_VOICES。
    tts_cosyvoice_excluded_voices: str = Field(
        default="",
        validation_alias="TTS_COSYVOICE_EXCLUDED_VOICES",
    )

    # --- TTS Text Normalization / 轉譯 API ---
    tts_hanji_convert_url: str = Field(
        default="", validation_alias="TTS_HANJI_CONVERT_URL",
    )
    tts_hanji_convert_enabled: bool = Field(
        default=True, validation_alias="TTS_HANJI_CONVERT_ENABLED",
    )
    # 開啟後在 backend 裡查詞表（app.taigi_words），不再打 CosyVoice 的 /api/convert。
    tts_hanji_local: bool = Field(default=False, validation_alias="TTS_HANJI_LOCAL")
    tts_voxcpm_hanji_version: str = Field(
        default="v6", min_length=1,
        validation_alias="TTS_VOXCPM_HANJI_VERSION",
    )
    tts_cosyvoice_hanji_version: str = Field(
        default="v1", min_length=1,
        validation_alias="TTS_COSYVOICE_HANJI_VERSION",
    )

    @field_validator("tts_voxcpm_hanji_version", "tts_cosyvoice_hanji_version")
    @classmethod
    def _no_experimental_table(cls, version: str) -> str:
        # v7 還沒驗證過，語料也只供研究：只能在內網語音 API 逐次指定，不能變成大家聽到的預設。
        if version.strip().casefold() == EXPERIMENTAL_HANJI_VERSION:
            raise ValueError(f"{version} 是實驗用詞表，不能設成預設版本")
        return version

    # --- Edge-TTS (in-process) ---
    edge_tts_enabled: bool = Field(default=True, validation_alias="TTS_EDGE_ENABLED")
    edge_tts_voice: str = Field(
        default="zh-TW-HsiaoChenNeural",
        validation_alias="TTS_EDGE_VOICE",
    )
    edge_tts_sample_rate: int = Field(default=24000, validation_alias="TTS_EDGE_SAMPLE_RATE")
    edge_tts_max_text_length: int = Field(
        default=2000,
        validation_alias="TTS_EDGE_MAX_TEXT_LENGTH",
    )
    # 微軟常改 Edge 朗讀服務的連線驗證，舊版 edge-tts 會整個被擋；定時試念一句，
    # 壞了在 /healthz 與 vman_edge_tts_up 指標上看得到。0 表示不檢查。
    edge_tts_probe_interval_seconds: int = Field(
        default=1800,
        ge=0,
        validation_alias="TTS_EDGE_PROBE_INTERVAL_SECONDS",
    )
    document_max_upload_bytes: int = Field(
        default=100 * 1024 * 1024,
        validation_alias="DOCUMENT_MAX_UPLOAD_BYTES",
    )
    avatar_assets_dir: str = Field(
        default="/data/avatar",
        validation_alias="AVATAR_ASSETS_DIR",
    )
    avatar_backgrounds_dir: str = Field(
        default="/data/backgrounds",
        validation_alias="AVATAR_BACKGROUNDS_DIR",
    )
    avatar_max_upload_bytes: int = Field(
        default=100 * 1024 * 1024,
        validation_alias="AVATAR_MAX_UPLOAD_BYTES",
    )
    avatar_background_max_upload_bytes: int = Field(
        default=25 * 1024 * 1024,
        validation_alias="AVATAR_BACKGROUND_MAX_UPLOAD_BYTES",
    )
    # 影片轉素材包的工作目錄；backend 與 avatar-pipeline 容器掛同一個 /data，
    # 路徑才能直接交給 worker。
    avatar_jobs_dir: str = Field(
        default="/data/avatar-jobs",
        validation_alias="AVATAR_JOBS_DIR",
    )
    avatar_source_max_upload_bytes: int = Field(
        default=200 * 1024 * 1024,
        validation_alias="AVATAR_SOURCE_MAX_UPLOAD_BYTES",
    )
    avatar_source_image_max_upload_bytes: int = Field(
        default=25 * 1024 * 1024,
        validation_alias="AVATAR_SOURCE_IMAGE_MAX_UPLOAD_BYTES",
    )
    avatar_source_max_duration_seconds: float = Field(
        default=60,
        gt=0,
        validation_alias="AVATAR_SOURCE_MAX_DURATION_SECONDS",
    )
    # 所有圖片上傳（背景、縮圖、視覺影格、/api/v1/uploads）共用的最長邊上限。
    upload_image_max_side_px: int = Field(
        default=8192,
        gt=0,
        validation_alias="UPLOAD_IMAGE_MAX_SIDE_PX",
    )
    document_zip_max_uncompressed_bytes: int = Field(
        default=500 * 1024 * 1024,
        validation_alias="DOCUMENT_ZIP_MAX_UNCOMPRESSED_BYTES",
    )
    document_zip_max_entries: int = Field(
        default=10_000,
        gt=0,
        validation_alias="DOCUMENT_ZIP_MAX_ENTRIES",
    )
    asr_max_upload_bytes: int = Field(
        default=25 * 1024 * 1024,
        validation_alias="ASR_MAX_UPLOAD_BYTES",
    )
    asr_max_duration_seconds: float = Field(
        default=300,
        gt=0,
        validation_alias="ASR_MAX_DURATION_SECONDS",
    )
    vision_frame_max_bytes: int = Field(
        default=10 * 1024 * 1024,
        validation_alias="VISION_FRAME_MAX_BYTES",
    )
    # 轉發給 Brain 的請求本體上限；比知識文件上限多留一點給 multipart 欄位。
    brain_proxy_max_body_bytes: int = Field(
        default=110 * 1024 * 1024,
        validation_alias="BRAIN_PROXY_MAX_BODY_BYTES",
    )
    docling_serve_url: str = Field(default="", validation_alias="DOCLING_SERVE_URL")
    docling_timeout_ms: int = Field(default=5000, validation_alias="DOCLING_TIMEOUT_MS")
    docling_api_key: str = Field(default="", validation_alias="DOCLING_API_KEY")
    docling_fallback_to_anydoc: bool = Field(
        default=True,
        validation_alias="DOCLING_FALLBACK_TO_ANYDOC",
    )
    # 圖片與 PDF 的掃描頁交給這個 Gemini 模型讀。
    document_reader_model: str = Field(
        default="gemini-3.5-flash-lite", validation_alias="DOCUMENT_READER_MODEL",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    document_reader_timeout_seconds: float = Field(
        default=60, gt=0, validation_alias="DOCUMENT_READER_TIMEOUT_SECONDS",
    )
    # 同時讀幾頁。
    document_reader_concurrency: int = Field(
        default=8, ge=1, le=32, validation_alias="DOCUMENT_READER_CONCURRENCY",
    )
    # 上傳請求要在 nginx 的 300 秒內回來：超過這個秒數就不再送下一批，整份失敗。
    document_reader_total_seconds: float = Field(
        default=200, gt=0, validation_alias="DOCUMENT_READER_TOTAL_SECONDS",
    )
    # 每一頁都是一次付費呼叫。實測一批 8 頁約 9 秒，100 頁約 2 分鐘。
    document_reader_max_pages: int = Field(
        default=100, gt=0, validation_alias="DOCUMENT_READER_MAX_PAGES",
    )
    pdf_inspector_enabled: bool = Field(
        default=True,
        validation_alias="PDF_INSPECTOR_ENABLED",
    )
    pdf_inspector_min_confidence: float = Field(
        default=0.85,
        validation_alias="PDF_INSPECTOR_MIN_CONFIDENCE",
    )
    pdf_inspector_min_markdown_chars: int = Field(
        default=10,
        validation_alias="PDF_INSPECTOR_MIN_MARKDOWN_CHARS",
    )
    pdf_repair_enabled: bool = Field(
        default=True,
        validation_alias="PDF_REPAIR_ENABLED",
    )
    pdf_repair_timeout_ms: int = Field(
        default=120000,
        validation_alias="PDF_REPAIR_TIMEOUT_MS",
    )

    # --- TTS Cache ---
    tts_cache_enabled: bool = Field(default=True, validation_alias="TTS_CACHE_ENABLED")
    # 送 TTS 前要先把數字改成讀法、轉簡體的引擎；其他引擎自己會念數字。
    tts_normalize_providers: str = Field(
        default="indextts,indextts-nurse",
        validation_alias="TTS_NORMALIZE_PROVIDERS",
    )
    tts_cache_ttl_seconds: int = Field(default=86400, validation_alias="TTS_CACHE_TTL_SECONDS")

    # --- Gateway: Temp Storage ---
    gateway_temp_dir: str = "/tmp/vman-gateway"
    gateway_temp_ttl_min: int = 30
    gateway_temp_dir_max_mb: int = 2048
    gateway_max_file_size_mb: int = 100
    # /api/v1/uploads 的影片會逐格送付費 VLM，時長與送出的影格數都要有上限。
    gateway_video_max_duration_seconds: float = Field(
        default=120,
        gt=0,
        validation_alias="GATEWAY_VIDEO_MAX_DURATION_SECONDS",
    )
    gateway_video_max_frames: int = Field(
        default=60,
        gt=0,
        validation_alias="GATEWAY_VIDEO_MAX_FRAMES",
    )
    gateway_convert_to_traditional: bool = Field(
        default=True,
        validation_alias="GATEWAY_CONVERT_TO_TRADITIONAL",
    )

    # --- Gateway: Media Processing ---
    media_processing_timeout_ms: int = 5000
    media_supported_types: str = _DEFAULT_SUPPORTED_TYPES

    # --- Gateway: Redis & Queue ---
    redis_url: str = "redis://redis:6379"
    # uvicorn process 數（docker/start-backend-container.sh 也讀這個）。大於 1 時，
    # 只存在記憶體的狀態（登入／API key 限流）改放 Redis，各 process 才算同一份。
    backend_workers: int = Field(default=1, ge=1, le=32, validation_alias="BACKEND_WORKERS")
    queue_job_timeout_ms: int = 30000

    # --- Vision LLM ---
    vision_llm_api_key: str = ""
    vision_llm_model: str = "gpt-4o"
    vision_llm_base_url: str = ""

    # --- 視覺事件改問 Clef ---
    # 攝影機每秒一幀，每個事件是一題是非題。2026-10-09 實測 33 張圖：Clef 每張 0.41 秒、
    # 抓到訪客 15/18、誤報 0/63；Gemini VLM 18/18 但每張 1.3 秒，跟不上每秒一幀，退居備援。
    # 沒設就沿用 CLEF_URL；明確設成空字串就只用 VLM。金鑰沿用 CLEF_API_KEY。
    vision_clef_url: str | None = None
    vision_clef_model: str = "clef-flash"
    # Clef 第一次收圖曾花 16 秒載入影像模組，之後 0.4 秒；逾時太短會一直斷在第一張。
    vision_clef_timeout_seconds: float = Field(default=5.0, gt=0, le=30)

    # --- ASR ---
    # "breeze" | "r2t2" | "r2t2-dev" | "openai" | "gemini-live-batch"
    # 舊名留著讀，既有部署的 .env 不必跟著改。
    asr_provider: str = Field(
        default="breeze",
        validation_alias=AliasChoices("ASR_PROVIDER", "WHISPER_PROVIDER"),
    )
    whisper_api_key: str = ""
    # OpenAI 轉錄模型。gpt-4o-mini-transcribe 不指定語言時自動判斷，中文直接出
    # 繁體、長句西語也不會被改寫成中文（2026-09-23 實測；自架三家都會）。
    asr_openai_model: str = Field(default="gpt-4o-mini-transcribe", validation_alias="ASR_OPENAI_MODEL")
    # 空字串走 OpenAI 官方端點。以前誤用 VISION_LLM_BASE_URL，設了 VLM 就會把
    # 語音送到 VLM 閘道。
    asr_openai_base_url: str = Field(default="", validation_alias="ASR_OPENAI_BASE_URL")
    # Breeze-ASR-26（MediaTek Research）：POST /transcribe，multipart ``file``。
    asr_breeze_url: str = ""
    # Confucius4-R2T2（網易有道，Qwen3-ASR-1.7B）：POST /transcribe，multipart
    # ``file`` + ``language`` + ``context``（熱詞）。輸出簡體。同一台也有 WebSocket 串流。
    # 部署接 .35（vLLM 版，對外是 asr.5gao.ai），2026-10-05 起它是主機。
    asr_r2t2_url: str = ""
    asr_r2t2_stream_url: str = ""
    asr_r2t2_secret_key: str = ""
    # R2T2 dev（部署接 .37 GB10，transformers 版）：獨立的引擎 r2t2-dev／r2t2-dev-live，
    # 帳號自己選了才用，不當其他引擎的備援；批次只等這麼久，等不到交給下一家。
    asr_r2t2_dev_url: str = ""
    asr_r2t2_dev_stream_url: str = ""
    asr_r2t2_dev_secret_key: str = ""
    asr_r2t2_dev_timeout_seconds: float = 20.0
    # 台語分流時 ASR 要等「是不是台語」的判斷才回，這是判斷的等待上限。真人 95 句
    # p50 1.9 秒、p90 2.2 秒，但有一句拖到 22.7 秒；逾時就當不是台語，照原本的 TTS。
    asr_language_check_timeout_seconds: float = 2.5

    # >>> 上游逾時、鏈期限與斷路器（TTS／ASR／Brain proxy）
    # 每個預設值的量測依據寫在 docs/specs/01_BACKEND_SPEC.md「上游逾時與斷路器」。
    # 節點預算 = base + 每字（或每秒音訊）× 長度，封頂 max；鏈期限 = 節點預算 × chain
    # factor（封頂 chain max），TTS 另外保留 Edge 的尾段，前面的站用不到。
    tts_connect_timeout_seconds: float = Field(
        default=2.0, gt=0, validation_alias="TTS_CONNECT_TIMEOUT_SECONDS",
    )
    tts_node_base_seconds: float = Field(
        default=10.0, gt=0, validation_alias="TTS_NODE_BASE_SECONDS",
    )
    tts_node_per_char_seconds: float = Field(
        default=0.1, ge=0, validation_alias="TTS_NODE_PER_CHAR_SECONDS",
    )
    tts_node_max_seconds: float = Field(
        default=120.0, gt=0, validation_alias="TTS_NODE_MAX_SECONDS",
    )
    # 管理員指定未載入的 full:: 模型時 VoxCPM 要重載 30～40 秒。
    tts_voxcpm_model_load_seconds: float = Field(
        default=45.0, ge=0, validation_alias="TTS_VOXCPM_MODEL_LOAD_SECONDS",
    )
    tts_hanji_timeout_seconds: float = Field(
        default=0.8, gt=0, validation_alias="TTS_HANJI_TIMEOUT_SECONDS",
    )
    tts_stream_first_byte_seconds: float = Field(
        default=10.0, gt=0, validation_alias="TTS_STREAM_FIRST_BYTE_SECONDS",
    )
    tts_stream_stall_seconds: float = Field(
        default=10.0, gt=0, validation_alias="TTS_STREAM_STALL_SECONDS",
    )
    tts_edge_base_seconds: float = Field(
        default=8.0, gt=0, validation_alias="TTS_EDGE_BASE_SECONDS",
    )
    tts_edge_per_char_seconds: float = Field(
        default=0.03, ge=0, validation_alias="TTS_EDGE_PER_CHAR_SECONDS",
    )
    tts_chain_factor: float = Field(
        default=1.5, ge=1, validation_alias="TTS_CHAIN_FACTOR",
    )
    tts_chain_max_seconds: float = Field(
        default=150.0, gt=0, validation_alias="TTS_CHAIN_MAX_SECONDS",
    )
    asr_connect_timeout_seconds: float = Field(
        default=2.0, gt=0, validation_alias="ASR_CONNECT_TIMEOUT_SECONDS",
    )
    asr_node_base_seconds: float = Field(
        default=8.0, gt=0, validation_alias="ASR_NODE_BASE_SECONDS",
    )
    asr_node_per_audio_second: float = Field(
        default=0.5, ge=0, validation_alias="ASR_NODE_PER_AUDIO_SECOND",
    )
    asr_node_max_seconds: float = Field(
        default=120.0, gt=0, validation_alias="ASR_NODE_MAX_SECONDS",
    )
    asr_chain_factor: float = Field(
        default=1.5, ge=1, validation_alias="ASR_CHAIN_FACTOR",
    )
    asr_chain_max_seconds: float = Field(
        default=180.0, gt=0, validation_alias="ASR_CHAIN_MAX_SECONDS",
    )
    asr_ffmpeg_base_seconds: float = Field(
        default=15.0, gt=0, validation_alias="ASR_FFMPEG_BASE_SECONDS",
    )
    asr_ffmpeg_per_audio_second: float = Field(
        default=0.2, ge=0, validation_alias="ASR_FFMPEG_PER_AUDIO_SECOND",
    )
    brain_proxy_connect_timeout_seconds: float = Field(
        default=2.0, gt=0, validation_alias="BRAIN_PROXY_CONNECT_TIMEOUT_SECONDS",
    )
    brain_proxy_read_timeout_seconds: float = Field(
        default=120.0, gt=0, validation_alias="BRAIN_PROXY_READ_TIMEOUT_SECONDS",
    )
    upstream_breaker_failures: int = Field(
        default=2, ge=1, validation_alias="UPSTREAM_BREAKER_FAILURES",
    )
    upstream_breaker_cooldown_seconds: float = Field(
        default=60.0, ge=0, validation_alias="UPSTREAM_BREAKER_COOLDOWN_SECONDS",
    )
    # 背景健康探測：每隔這麼久探一次各個 TTS／批次 ASR 節點，掛掉的節點在自動備援裡
    # 直接跳過，第一個碰到故障的使用者也不必等逾時。0 表示不探測。
    upstream_probe_interval_seconds: float = Field(
        default=10.0, ge=0, validation_alias="UPSTREAM_PROBE_INTERVAL_SECONDS",
    )
    upstream_probe_timeout_seconds: float = Field(
        default=1.5, gt=0, validation_alias="UPSTREAM_PROBE_TIMEOUT_SECONDS",
    )
    # 事件迴圈延遲：每個 worker 每 0.25 秒量一次，晚醒超過這麼久就記一筆 event_loop_lag
    # （含這段時間的 CPU，分辨是被計算還是被等待卡住）。0 表示不量。
    event_loop_lag_threshold_seconds: float = Field(
        default=0.25, ge=0, validation_alias="EVENT_LOOP_LAG_THRESHOLD_SECONDS",
    )
    # <<< 上游逾時、鏈期限與斷路器

    # --- Camera ---
    camera_snapshot_interval_sec: int = 5

    # --- API Tool ---
    api_tool_timeout_ms: int = 10000
    api_tool_max_queue: int = 10
    api_registry_path: str = "./config/api-registry.yaml"

    # --- Web Crawler ---
    crawler_timeout_ms: int = 15000
    crawler_cache_ttl_min: int = 60
    crawler_ignore_robots: bool = False
    crawler_blocked_domains: str = ""
    crawler_provider_url: str = ""

    # --- Internal ---
    brain_url: str = "http://api:8100"
    brain_chat_url: str = ""
    gateway_forward_url: str = Field(
        default="",
        validation_alias="GATEWAY_FORWARD_URL",
    )
    gateway_internal_token: str = ""

    # --- Authentication ---
    session_jwt_secret: str = Field(default="", validation_alias="SESSION_JWT_SECRET")
    auth_temporary_password_secret: str = Field(
        default="",
        repr=False,
        validation_alias="AUTH_TEMPORARY_PASSWORD_SECRET",
    )
    # 加密後台「模型供應商」頁存的所有金鑰（決策、主對話…各類共用）。
    model_provider_encryption_secret: str = Field(
        default="",
        repr=False,
        validation_alias="MODEL_PROVIDER_ENCRYPTION_SECRET",
    )
    auth_database_path: str = Field(
        default="/data/auth/accounts.db",
        validation_alias="AUTH_DATABASE_PATH",
    )
    auth_cookie_secure: bool | None = Field(
        default=None,
        validation_alias="AUTH_COOKIE_SECURE",
    )
    auth_jwt_issuer: str = Field(
        default="openvman",
        validation_alias="AUTH_JWT_ISSUER",
    )
    auth_jwt_audience: str = Field(
        default="openvman-web",
        validation_alias="AUTH_JWT_AUDIENCE",
    )
    auth_session_lifetime_seconds: int = Field(
        default=86400,
        ge=60,
        validation_alias="AUTH_SESSION_LIFETIME_SECONDS",
    )

    # --- Jev (TypeSafe System One) ---
    typesafe_api_key: str = Field(default="", repr=False, validation_alias="TYPESAFE_API_KEY")
    jev_base_url: str = Field(default="https://api.typesafe.ai", validation_alias="JEV_BASE_URL")
    # 完整網址（含路徑），例如 http://host:8890/v1/decision。沒設就跳過 Clef 主端點這一站。
    clef_url: str = Field(default="", validation_alias="CLEF_URL")
    clef_api_key: str = Field(default="", repr=False, validation_alias="CLEF_API_KEY")
    openai_api_key: str = Field(default="", repr=False, validation_alias="OPENAI_API_KEY")
    # --- 主對話 LLM（Brain 實際呼叫；這裡只是後台「模型供應商」頁的部署預設值）---
    gemini_api_key: str = Field(default="", repr=False, validation_alias="GEMINI_API_KEY")
    groq_api_key: str = Field(default="", repr=False, validation_alias="GROQ_API_KEY")
    llm_provider: str = Field(default="gemini", validation_alias="LLM_PROVIDER")
    llm_model: str = Field(default="gemini-3.5-flash-lite", validation_alias="LLM_MODEL")
    llm_fallback_chain: str = Field(default="", validation_alias="LLM_FALLBACK_CHAIN")
    # 語音打斷：規則判不出來、原本「超過 5 字就當打斷」的那一段改問 Jev。自寫 30 題規則
    # 23/30、Jev 29/30（附和、對旁人說話不再誤停），2026-10-02 改預設開。只有這段長句會
    # 多等最多 timeout；沒有 TYPESAFE_API_KEY、失敗或逾時都維持 STOP。
    jev_interrupt_enabled: bool = Field(default=True, validation_alias="JEV_INTERRUPT_ENABLED")
    jev_interrupt_timeout_seconds: float = Field(
        default=0.6, gt=0, le=5, validation_alias="JEV_INTERRUPT_TIMEOUT_SECONDS",
    )

    # 允許哪些網站的瀏覽器前端直接呼叫 API：逗號分隔的完整來源（https://a.example），
    # 或 * 表示全部；留空不開放。不允許帶 cookie，跨網域只能用 Authorization 或
    # X-Embed-Key，別的網站借不到使用者已登入的後台身分。
    cors_allowed_origins: str = Field(default="", validation_alias="CORS_ALLOWED_ORIGINS")
    # 每把帳號 API key 每分鐘最多幾個請求，超過回 429；0 表示不限。Embed key 有自己的額度。
    # 預設 300：多台機台常共用一把 key，每輪對話約 ASR、chat 各 1 次加 TTS 1～數次。
    api_key_rate_limit_per_minute: int = Field(
        default=300, ge=0, validation_alias="API_KEY_RATE_LIMIT_PER_MINUTE",
    )

    # 內網語音 API（/api/speech/v1）：批次辨識與合成加起來同時最多幾個、沒名額時排隊多久。
    # 計數放 Redis，全部 worker 共用；正式站對話不經過這裡。
    speech_api_max_concurrent: int = Field(
        default=2, ge=1, le=16, validation_alias="SPEECH_API_MAX_CONCURRENT",
    )
    speech_api_queue_seconds: float = Field(
        default=60.0, ge=0, le=120, validation_alias="SPEECH_API_QUEUE_SECONDS",
    )
    # 主機 nginx 替內網免金鑰請求補上的服務帳號。這個名字的帳號只能打 /api/speech/v1。
    speech_api_service_username: str = Field(
        default="intranet-speech", validation_alias="SPEECH_API_SERVICE_USERNAME",
    )

    # 正式帳號另計跨 IP 的失敗次數，其他兩層按來源 IP 計數。0 停用對應上限。
    # 只豁免跨來源帳號層，其餘兩層仍依來源計數。
    login_account_limit_exempt_cidrs: str = Field(
        default="", validation_alias="LOGIN_ACCOUNT_LIMIT_EXEMPT_CIDRS",
    )
    login_max_failures_per_account: int = Field(
        default=20, ge=0, validation_alias="LOGIN_MAX_FAILURES_PER_ACCOUNT",
    )
    login_max_failures_per_account_ip: int = Field(
        default=5, ge=0, validation_alias="LOGIN_MAX_FAILURES_PER_ACCOUNT_IP",
    )
    login_max_failures_per_ip: int = Field(
        default=30, ge=0, validation_alias="LOGIN_MAX_FAILURES_PER_IP",
    )
    # 各層共用滑動視窗，0 表示停用登入限流。
    login_failure_window_seconds: int = Field(
        default=300, ge=0, validation_alias="LOGIN_FAILURE_WINDOW_SECONDS",
    )

    # --- 官網虛擬人試用（backend/app/trial）---
    # 少設任何一項必填（兩把密鑰、公司介紹專案、來源網域）都視為沒開，不會半開著。
    trial_enabled: bool = Field(default=False, validation_alias="TRIAL_ENABLED")
    # 官網伺服器建立試用時帶的密鑰；只放官網伺服器端。
    trial_service_secret: str = Field(
        default="", repr=False, validation_alias="TRIAL_SERVICE_SECRET",
    )
    # Email、電話、公司名稱的雜湊密鑰。換掉它，用過的人會變成沒用過，所以不沿用會輪替的密鑰。
    trial_contact_hash_secret: str = Field(
        default="", repr=False, validation_alias="TRIAL_CONTACT_HASH_SECRET",
    )
    trial_default_project_id: str = Field(default="", validation_alias="TRIAL_DEFAULT_PROJECT_ID")
    # 逗號分隔的完整來源（https://a.example），寫進每一把試用金鑰。
    trial_allowed_origins: str = Field(default="", validation_alias="TRIAL_ALLOWED_ORIGINS")
    trial_character_id: str = Field(default="local_04", validation_alias="TRIAL_CHARACTER_ID")
    trial_tts_provider: str = Field(default="gemini-tts", validation_alias="TRIAL_TTS_PROVIDER")
    trial_tts_voice: str = Field(default="Kore", validation_alias="TRIAL_TTS_VOICE")
    trial_lifetime_hours: int = Field(
        default=72, ge=1, le=24 * 30, validation_alias="TRIAL_LIFETIME_HOURS",
    )
    trial_daily_limit: int = Field(default=100, ge=1, validation_alias="TRIAL_DAILY_LIMIT")
    trial_ip_hourly_limit: int = Field(default=5, ge=1, validation_alias="TRIAL_IP_HOURLY_LIMIT")
    trial_email_hourly_limit: int = Field(
        default=5, ge=1, validation_alias="TRIAL_EMAIL_HOURLY_LIMIT",
    )
    trial_rate_limit_per_minute: int = Field(
        default=20, ge=1, validation_alias="TRIAL_RATE_LIMIT_PER_MINUTE",
    )
    trial_daily_request_quota: int = Field(
        default=200, ge=1, validation_alias="TRIAL_DAILY_REQUEST_QUOTA",
    )
    trial_message_max_chars: int = Field(
        default=500, ge=1, validation_alias="TRIAL_MESSAGE_MAX_CHARS",
    )
    trial_upload_max_bytes: int = Field(
        default=2 * 1024 * 1024, ge=1, validation_alias="TRIAL_UPLOAD_MAX_BYTES",
    )
    trial_upload_max_attempts: int = Field(
        default=3, ge=1, validation_alias="TRIAL_UPLOAD_MAX_ATTEMPTS",
    )
    # 轉出來的文字上限；docx 是壓縮檔，2 MB 解開可以變成很多字。
    trial_document_max_chars: int = Field(
        default=300_000, ge=1, validation_alias="TRIAL_DOCUMENT_MAX_CHARS",
    )
    # Brain 切塊時每一句都要算一次 embedding，而且跟正式客戶共用同一個服務：2 MB 全是
    # 短句的檔案會佔好幾個小時，所以另外限制句數（句號、問號、驚嘆號或換行算一句）。
    trial_document_max_sentences: int = Field(
        default=10_000, ge=1, validation_alias="TRIAL_DOCUMENT_MAX_SENTENCES",
    )
    # 全部 worker 合計同時建索引的份數；跟正式客戶共用同一張 GPU。
    trial_index_concurrency: int = Field(
        default=2, ge=1, validation_alias="TRIAL_INDEX_CONCURRENCY",
    )
    # 每把金鑰每天可以送幾段錄音（臺灣時間）；0 關閉語音輸入，只留打字。
    trial_speech_daily_limit: int = Field(
        default=100, ge=0, validation_alias="TRIAL_SPEECH_DAILY_LIMIT",
    )
    trial_speech_max_seconds: int = Field(
        default=30, ge=1, le=120, validation_alias="TRIAL_SPEECH_MAX_SECONDS",
    )
    # 壓縮過的 30 秒約 0.5 MB；留到 3 MB 是讓沒壓縮的 WAV 也送得上來。
    trial_speech_max_bytes: int = Field(
        default=3 * 1024 * 1024, ge=1, validation_alias="TRIAL_SPEECH_MAX_BYTES",
    )

    # --- 888a2a Agent-to-Agent Network ---
    a2a_enabled: bool = Field(
        default=False,
        validation_alias="A2A_ENABLED",
    )
    # 不給預設 hub：A2A_ENABLED 打開時一定要明確設定 A2A_HUB_URL。
    a2a_hub_url: str = Field(
        default="",
        validation_alias="A2A_HUB_URL",
    )
    a2a_hub_key: str = Field(
        default="",
        repr=False,
        validation_alias="A2A_HUB_KEY",
    )
    a2a_allow_public_circle: bool = Field(
        default=False,
        validation_alias="A2A_ALLOW_PUBLIC_CIRCLE",
    )
    a2a_display_name: str = Field(
        default="openVman",
        validation_alias="A2A_DISPLAY_NAME",
    )
    a2a_credentials_path: str = Field(
        default="/data/a2a/credentials.json",
        validation_alias="A2A_CREDENTIALS_PATH",
    )
    a2a_credentials_encryption_key: str = Field(
        default="",
        repr=False,
        validation_alias="A2A_CREDENTIALS_ENCRYPTION_KEY",
    )
    a2a_default_project_id: str = Field(
        default="default",
        validation_alias="A2A_DEFAULT_PROJECT_ID",
    )
    # 沒指定專案時用的專案；"default" 是它的保留別名（見 app/project_ids.py）。
    default_project_id: str = Field(
        default="default",
        validation_alias="DEFAULT_PROJECT_ID",
    )
    a2a_default_persona_id: str = Field(
        default="",
        validation_alias="A2A_DEFAULT_PERSONA_ID",
    )
    a2a_leader_lease_ttl_seconds: int = Field(
        default=30,
        ge=5,
        validation_alias="A2A_LEADER_LEASE_TTL_SECONDS",
    )
    a2a_brain_timeout_seconds: float = Field(
        default=60.0,
        ge=1.0,
        le=600.0,
        validation_alias="A2A_BRAIN_TIMEOUT_SECONDS",
    )
    a2a_queue_db_path: str = Field(
        default="/data/a2a/work.db",
        validation_alias="A2A_QUEUE_DB_PATH",
    )
    a2a_queue_retention_days: int = Field(
        default=30,
        ge=1,
        validation_alias="A2A_QUEUE_RETENTION_DAYS",
    )
    a2a_max_concurrency: int = Field(
        default=4,
        ge=1,
        le=16,
        validation_alias="A2A_MAX_CONCURRENCY",
    )
    a2a_max_tasks_per_minute: int = Field(
        default=60,
        ge=1,
        validation_alias="A2A_MAX_TASKS_PER_MINUTE",
    )
    a2a_max_delegation_hops: int = Field(
        default=3,
        ge=1,
        le=10,
        validation_alias="A2A_MAX_DELEGATION_HOPS",
    )
    a2a_allow_group_broadcast: bool = Field(
        default=False,
        validation_alias="A2A_ALLOW_GROUP_BROADCAST",
    )

    @property
    def resolved_brain_chat_url(self) -> str:
        return self.brain_chat_url.strip() or self.brain_url

    @property
    def effective_asr_r2t2_stream_url(self) -> str:
        return self.asr_r2t2_stream_url.strip() or _service_endpoint(
            self.asr_r2t2_url, "/asr_stream_api_v1", websocket=True,
        )

    @property
    def effective_asr_r2t2_dev_stream_url(self) -> str:
        return self.asr_r2t2_dev_stream_url.strip() or _service_endpoint(
            self.asr_r2t2_dev_url, "/asr_stream_api_v1", websocket=True,
        )

    @property
    def effective_tts_hanji_convert_url(self) -> str:
        if not self.tts_hanji_convert_enabled:
            return ""
        return self.tts_hanji_convert_url.strip() or _service_endpoint(
            self.tts_cosyvoice_url, "/api/convert", trim_suffix="/v1",
        )

    @property
    def supported_mime_types(self) -> frozenset[str]:
        return frozenset(_split_csv_values(self.media_supported_types))

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def session_cookie_secure(self) -> bool:
        return not self.is_dev or self.auth_cookie_secure is True

    @property
    def blocked_domain_set(self) -> frozenset[str]:
        return frozenset(
            domain.lower()
            for domain in _split_csv_values(self.crawler_blocked_domains)
        )


@lru_cache(maxsize=1)
def get_tts_config() -> TTSRouterConfig:
    """Build config from environment variables (cached)."""
    return TTSRouterConfig()
