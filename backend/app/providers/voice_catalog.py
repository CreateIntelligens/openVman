"""Voice lists and the admin provider menu, adapted from each TTS provider.

Each provider publishes its voices in its own shape; this module turns them
into plain voice ids (plus labels where the provider has them) for the admin
provider menu and the resource registry. The module owns the HTTP client for
those lookups; the app lifespan closes it.
"""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Any

from app.engine_availability import is_engine_available
from app.http_client import SharedAsyncClient
from app.providers.cosyvoice_adapter import (
    COSYVOICE_DEFAULT_VOICE,
    COSYVOICE_PROVIDER_NAME,
)
from app.providers.gemini_tts_adapter import (
    GEMINI_DEFAULT_VOICE,
    GEMINI_PREBUILT_VOICES,
    GEMINI_PROVIDER_NAME,
    gemini_tts_route_usable,
)
from app.providers.indextts_adapter import (
    INDEXTTS_NURSE_PROVIDER_NAME,
    INDEXTTS_NURSE_VOICE_PREFIX,
    indextts_nurse_default_character,
    indextts_nurse_url,
    indextts_nurse_voice_id,
)
from app.providers.voxcpm_adapter import (
    VOXCPM_DEFAULT_VOICE,
    VOXCPM_MODEL_ID,
    VOXCPM_PROVIDER_NAME,
)

logger = logging.getLogger("backend")

TTS_PROVIDER_TIMEOUT_SECONDS = 5
_INTERNAL_TOKEN_HEADER = "X-Internal-Token"
_http = SharedAsyncClient()

INDEXTTS_NURSE_LABEL = "IndexTTS（nurse24h）"

PROVIDER_NAMES = {
    "aws": "AWS Polly",
    "aws-polly": "AWS Polly",
    "edge-tts": "Edge TTS",
    "gcp": "GCP TTS",
    "gcp-tts": "GCP TTS",
    GEMINI_PROVIDER_NAME: "Gemini TTS",
    "indextts": "IndexTTS",
    INDEXTTS_NURSE_PROVIDER_NAME: INDEXTTS_NURSE_LABEL,
    VOXCPM_PROVIDER_NAME: "VoxCPM",
    COSYVOICE_PROVIDER_NAME: "CosyVoice",
}

EDGE_TTS_VOICES = (
    "zh-TW-HsiaoChenNeural",
    "zh-TW-YunJheNeural",
    "zh-CN-XiaoyiNeural",
)

EDGE_TTS_VOICE_LABELS = {
    "zh-TW-HsiaoChenNeural": "曉臻 (Edge-TTS)",
    "zh-TW-YunJheNeural": "雲哲 (Edge-TTS)",
    "zh-CN-XiaoyiNeural": "曉伊 (Edge-TTS)",
}

# 同一位錄音者在各引擎的聲音 ID 都不一樣（CosyVoice 的 young-female-02、VoxCPM 的
# voxcpm2-cosy-young-female-02、IndexTTS 的 hayley），上游的名稱也不一定標出是誰，
# 同事在選單上認不出來。ID 是上游定的不能改，顯示名稱統一冠上錄音者。
VOXCPM_COSY_PREFIX = "voxcpm2-cosy-"
VOICE_SPEAKERS = {
    "young-female-02": "Hayley",
    "hayley": "Hayley",
}


def voice_display_label(voice_id: str, upstream_label: str = "") -> str:
    """選單上顯示的聲音名稱：有登記錄音者就以名字開頭，其餘沿用上游名稱。"""
    bare_id = voice_id.removeprefix(INDEXTTS_NURSE_VOICE_PREFIX)
    label = upstream_label.strip() or bare_id
    speaker = VOICE_SPEAKERS.get(bare_id.removeprefix(VOXCPM_COSY_PREFIX))
    if not speaker:
        return label
    if label == bare_id or label == speaker:
        return speaker
    # 登錄時已經換過的名稱再讀一次也要原樣回來。
    if label.startswith(f"{speaker} · "):
        return label
    rest = label.replace(f"{speaker}・", "").replace(f"・{speaker}", "").replace(speaker, "")
    rest = rest.replace("（）", "").strip()
    return f"{speaker} · {rest}" if rest else speaker


def voice_items(voices: list[str], labels: dict[str, str]) -> list[dict[str, str]]:
    """``voices`` 依序配上顯示名稱，給選單用；``voices`` 欄位仍是純 ID 清單。"""
    return [
        {"id": voice_id, "label": voice_display_label(voice_id, labels.get(voice_id, ""))}
        for voice_id in voices
    ]


async def fetch_provider_voices(
    base_url: str,
    voices_path: str,
    provider_name: str,
    *,
    headers: dict[str, str] | None = None,
) -> list[str]:
    voices_url = f"{base_url.rstrip('/')}{voices_path}"
    try:
        if headers is None:
            response = await _http.get().get(
                voices_url,
                timeout=TTS_PROVIDER_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
        else:
            response = await _http.get().get(
                voices_url,
                timeout=TTS_PROVIDER_TIMEOUT_SECONDS,
                headers=headers,
                follow_redirects=True,
            )
        response.raise_for_status()
        return extract_voice_names(response.json())
    except Exception as exc:
        logger.warning("failed to fetch %s voices from %s: %s", provider_name, voices_url, exc)
        return []


async def fetch_indextts_voices(base_url: str, internal_token: str) -> list[str]:
    return await fetch_provider_voices(
        base_url,
        "/audio/voices",
        "indextts",
        headers={_INTERNAL_TOKEN_HEADER: internal_token},
    )


async def fetch_indextts_nurse_voices(base_url: str) -> list[str]:
    """nurse 那台的上游聲音名稱（未加前綴）；它沒有驗證，不送內部 token。"""
    return await fetch_provider_voices(
        base_url, "/audio/voices", INDEXTTS_NURSE_PROVIDER_NAME,
    )


def excluded_voices(cfg: Any, config_attr: str) -> frozenset[str]:
    """voice_id 黑名單：上游清單不是我們維護的，這裡濾掉不想露出的聲音。"""
    raw = getattr(cfg, config_attr, "") or ""
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


async def fetch_castvoice_voices(
    voices_url: str,
    provider: str,
    excluded: frozenset[str],
    *,
    headers: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """回傳 CastAgent 相容 /voices 端點的 ``(voice_id, label)`` 清單。

    這類端點用 ``voice_id``＋中文 ``label``，與其他 provider 的 ``name`` 欄位
    不同，故不走 extract_voice_names；label 留下來給 admin 選單。
    """
    # headers 只在有值時才傳：VoxCPM360 的 /voices 不需要驗證，多送一個空
    # dict 只是噪音。
    extra = {"headers": headers} if headers else {}
    try:
        response = await _http.get().get(
            voices_url,
            timeout=TTS_PROVIDER_TIMEOUT_SECONDS,
            follow_redirects=True,
            **extra,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        logger.warning(
            "failed to fetch %s voices from %s: %s", provider, voices_url, exc,
        )
        return []

    voice_entries = payload.get("voices") if isinstance(payload, dict) else None
    if not isinstance(voice_entries, list):
        return []

    voices: list[tuple[str, str]] = []
    for entry in voice_entries:
        if not isinstance(entry, dict):
            continue
        voice_id = entry.get("voice_id")
        if not isinstance(voice_id, str) or not voice_id:
            continue
        if voice_id in excluded:
            continue
        label = entry.get("label")
        display_label = label if isinstance(label, str) and label else voice_id
        voices.append((voice_id, display_label))
    return voices


async def fetch_voxcpm_voices(
    base_url: str,
    excluded: frozenset[str],
) -> list[tuple[str, str]]:
    return await fetch_castvoice_voices(
        f"{base_url.rstrip('/')}/api/v1/tts/voices",
        "voxcpm",
        excluded,
    )


async def fetch_voxcpm_models(base_url: str, api_key: str) -> list[dict[str, Any]]:
    """VoxCPM ``/api/v1/catalog`` 裡 voxcpm2 引擎可選的模型（完整 checkpoint 與 LoRA）。"""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = await _http.get().get(
            f"{base_url.rstrip('/')}/api/v1/catalog",
            timeout=TTS_PROVIDER_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers=headers,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        logger.warning("failed to fetch voxcpm models from %s: %s", base_url, exc)
        return []
    engines = payload.get("engines") if isinstance(payload, dict) else None
    models: list[dict[str, Any]] = []
    for engine in engines if isinstance(engines, list) else []:
        if not isinstance(engine, dict) or engine.get("id") != "voxcpm2":
            continue
        for entry in engine.get("models") or []:
            if not isinstance(entry, dict):
                continue
            model_id = entry.get("id")
            if not isinstance(model_id, str) or not VOXCPM_MODEL_ID.fullmatch(model_id):
                continue
            label = entry.get("label")
            # 「<目錄> / latest」是訓練目錄，載入的是最後一個 epoch，名字看不出版本，容易選錯；
            # 比較 epoch 請用各自展開的扁平項目（例如 lora::vh387-orig-ep15）。
            if isinstance(label, str) and label.rstrip().endswith("/ latest"):
                continue
            models.append({
                "id": model_id,
                "label": label if isinstance(label, str) and label else model_id,
                "kind": entry.get("kind") if isinstance(entry.get("kind"), str) else "",
                "loaded": entry.get("loaded") is True,
            })
    return models


async def fetch_cosyvoice_voices(
    base_url: str,
    api_key: str,
    excluded: frozenset[str],
) -> list[tuple[str, str]]:
    """CosyVoice 的 /voices 需要 Bearer token（VoxCPM360 的不用）。"""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return await fetch_castvoice_voices(
        f"{base_url.rstrip('/')}/voices",
        COSYVOICE_PROVIDER_NAME,
        excluded,
        headers=headers,
    )


_LIVE_VOICES_SECONDS = 60.0
_live_voices: dict[str, tuple[float, frozenset[str]]] = {}


async def _live_voice_ids(provider: str, cfg: Any) -> frozenset[str]:
    """Voices the engine offers right now; empty when it cannot say."""
    cached = _live_voices.get(provider)
    if cached is not None and monotonic() - cached[0] < _LIVE_VOICES_SECONDS:
        return cached[1]
    if provider == VOXCPM_PROVIDER_NAME and cfg.tts_voxcpm_url:
        voices = await fetch_voxcpm_voices(cfg.tts_voxcpm_url, frozenset())
    elif provider == COSYVOICE_PROVIDER_NAME and cfg.tts_cosyvoice_url:
        voices = await fetch_cosyvoice_voices(
            cfg.tts_cosyvoice_url, cfg.tts_cosyvoice_api_key, frozenset(),
        )
    else:
        return frozenset()
    # 查不到也記著：引擎掛掉時，不要每次開選單都等一次逾時。
    live = frozenset(voice_id for voice_id, _ in voices)
    _live_voices[provider] = (monotonic(), live)
    return live


async def hide_missing_voices(
    providers: list[dict[str, Any]], cfg: Any,
) -> list[dict[str, Any]]:
    """Leave out registered voices the engine no longer has.

    登錄只增不減：上游拿掉的聲音還留在選單，選了會合成失敗，默默換成 Edge 的華語。
    這裡只是不列出來，不刪登錄與授權，上游把聲音加回來就會再出現。
    """
    live = await asyncio.gather(*(_live_voice_ids(p["id"], cfg) for p in providers))
    shown = []
    for provider, available in zip(providers, live, strict=True):
        voices = [voice for voice in provider["voices"] if voice in available]
        # 查不到清單，或一個都對不上（多半是上游換了編號）：照原樣列，不要整個引擎消失。
        if voices and len(voices) < len(provider["voices"]):
            provider = {
                **provider,
                "voices": voices,
                "voice_items": [i for i in provider["voice_items"] if i["id"] in available],
                "default_voice": (
                    provider["default_voice"]
                    if provider["default_voice"] in available else voices[0]
                ),
            }
        shown.append(provider)
    return shown


def extract_voice_names(payload: object) -> list[str]:
    if isinstance(payload, dict):
        voices = payload.get("voices")
        candidates = voices if isinstance(voices, list) else payload.keys()
    elif isinstance(payload, list):
        candidates = payload
    else:
        return []

    names: list[str] = []
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            names.append(candidate)
        elif isinstance(candidate, dict):
            name = candidate.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def prepend_default_voice(voices: list[str], default_voice: str) -> list[str]:
    if not default_voice or default_voice in voices:
        return voices
    return [default_voice, *voices]


async def build_tts_provider_catalog(cfg: Any) -> list[dict]:
    """Every configured provider and its voices, for unrestricted admins."""
    providers: list[dict] = [
        {"id": "auto", "name": "自動", "default_voice": "", "voices": []},
    ]

    if cfg.tts_indextts_url:
        # 探測 IndexTTS 健康狀態：抓不到 voices（容器掛掉/不可達）就不顯示，
        # 避免選單列出一個會 502 的 provider。auto 仍由 backend fallback 處理。
        fetched_voices = await fetch_indextts_voices(
            cfg.tts_indextts_url,
            cfg.gateway_internal_token,
        )
        if fetched_voices:
            indextts_voices = prepend_default_voice(
                fetched_voices,
                cfg.tts_indextts_default_character,
            )
            providers.append({
                "id": "indextts",
                "name": "IndexTTS",
                "default_voice": cfg.tts_indextts_default_character,
                "voices": indextts_voices,
                "voice_items": voice_items(indextts_voices, {}),
            })

    nurse_url = indextts_nurse_url(cfg)
    if nurse_url:
        # 同 IndexTTS：抓不到 voices 就不列。聲音 ID 加上引擎前綴，跟 .35 同名的
        # hayley 才不會撞在一起；送上游前由授權解析換回原名稱。
        fetched_voices = await fetch_indextts_nurse_voices(nurse_url)
        if fetched_voices:
            default_voice = indextts_nurse_voice_id(indextts_nurse_default_character(cfg))
            nurse_voices = prepend_default_voice(
                [indextts_nurse_voice_id(name) for name in fetched_voices],
                default_voice,
            )
            providers.append({
                "id": INDEXTTS_NURSE_PROVIDER_NAME,
                "name": INDEXTTS_NURSE_LABEL,
                "default_voice": default_voice,
                "voices": nurse_voices,
                "voice_items": voice_items(nurse_voices, {}),
            })

    if cfg.tts_voxcpm_url:
        # 同 IndexTTS：抓不到 voices 就不列，避免選單出現會 502 的 provider。
        voxcpm_labels = dict(await fetch_voxcpm_voices(
            cfg.tts_voxcpm_url,
            excluded_voices(cfg, "tts_voxcpm_excluded_voices"),
        ))
        if voxcpm_labels:
            default_voice = cfg.tts_voxcpm_default_voice or VOXCPM_DEFAULT_VOICE
            voxcpm_voices = prepend_default_voice(list(voxcpm_labels), default_voice)
            providers.append({
                "id": VOXCPM_PROVIDER_NAME,
                "name": "VoxCPM",
                "default_voice": default_voice,
                "voices": voxcpm_voices,
                "voice_items": voice_items(voxcpm_voices, voxcpm_labels),
            })

    if cfg.tts_cosyvoice_url:
        # 同 IndexTTS：抓不到 voices 就不列，避免選單出現會 502 的 provider。
        cosyvoice_labels = dict(await fetch_cosyvoice_voices(
            cfg.tts_cosyvoice_url,
            cfg.tts_cosyvoice_api_key,
            excluded_voices(cfg, "tts_cosyvoice_excluded_voices"),
        ))
        if cosyvoice_labels:
            default_voice = (
                cfg.tts_cosyvoice_default_voice or COSYVOICE_DEFAULT_VOICE
            )
            cosyvoice_voices = prepend_default_voice(list(cosyvoice_labels), default_voice)
            providers.append({
                "id": COSYVOICE_PROVIDER_NAME,
                "name": "CosyVoice",
                "default_voice": default_voice,
                "voices": cosyvoice_voices,
                "voice_items": voice_items(cosyvoice_voices, cosyvoice_labels),
            })

    if cfg.tts_gcp_enabled:
        providers.append({
            "id": "gcp",
            "name": "GCP TTS",
            "default_voice": cfg.tts_gcp_voice_name,
            "voices": [cfg.tts_gcp_voice_name],
        })

    if cfg.tts_aws_enabled:
        providers.append({
            "id": "aws",
            "name": "AWS Polly",
            "default_voice": cfg.tts_aws_polly_voice_id,
            "voices": [cfg.tts_aws_polly_voice_id],
        })

    # 跟 adapter 同一條規則：目前選的路線跑不動，就不列出來讓人選了之後才失敗。
    if gemini_tts_route_usable(cfg):
        providers.append({
            "id": GEMINI_PROVIDER_NAME,
            "name": "Gemini TTS",
            "default_voice": GEMINI_DEFAULT_VOICE,
            "voices": prepend_default_voice(
                list(GEMINI_PREBUILT_VOICES),
                GEMINI_DEFAULT_VOICE,
            ),
        })

    if cfg.edge_tts_enabled:
        voices = list(EDGE_TTS_VOICES)
        if cfg.edge_tts_voice not in voices:
            voices.insert(0, cfg.edge_tts_voice)
        providers.append({
            "id": "edge-tts",
            "name": "Edge TTS",
            "default_voice": cfg.edge_tts_voice,
            "voices": voices,
            "voice_items": voice_items(voices, EDGE_TTS_VOICE_LABELS),
        })

    for provider in providers:
        provider["available"] = is_engine_available("tts", str(provider["id"]))

    return providers
