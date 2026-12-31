"""Provider adapter contract and shared data types for TTS routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from app.tts_pronunciation import PronunciationTable


@dataclass(frozen=True, slots=True)
class SynthesizeRequest:
    """Input for any TTS provider adapter."""

    text: str
    locale: str = "zh-TW"
    sample_rate: int = 24000
    voice_hint: str = ""
    #: 帳本歸屬欄位（user_id、principal_type、project_id…）。由呼叫端填入，
    #: 留空表示合成不記名（例如預熱）。只有 VoxCPM 會用 project_id 取讀音表。
    usage_scope: dict[str, Any] = field(default_factory=dict)
    #: 只有 VoxCPM 看：指定 catalog 裡的模型（``full::…``、``lora::…``），空字串沿用目前載入的。
    model_id: str = ""
    #: 這一站最多能用的秒數，由 service 依鏈期限分配；0 表示 adapter 用自己的節點預算。
    timeout_seconds: float = 0.0
    #: 整段音檔的快取鍵與 VoxCPM 必須使用同一份讀音表。
    pronunciation: PronunciationTable | None = None
    #: text 已經是要念的台語用字，台語引擎不要再查一次詞表。
    taiwanese_ready: bool = False


@dataclass(frozen=True, slots=True)
class NormalizedTTSResult:
    """Unified result shape returned by every provider adapter."""

    audio_bytes: bytes
    content_type: str
    sample_rate: int
    provider: str
    route_kind: str  # "node" | "provider"
    route_target: str
    latency_ms: float
    raw_metadata: dict[str, Any] = field(default_factory=dict)


class ProviderAdapter(Protocol):
    """Contract that every TTS cloud provider adapter must satisfy."""

    @property
    def provider_name(self) -> str: ...

    @property
    def enabled(self) -> bool: ...

    def synthesize(self, request: SynthesizeRequest) -> NormalizedTTSResult: ...
