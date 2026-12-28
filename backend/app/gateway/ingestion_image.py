"""Image ingestion — the deployment's own Vision LLM if one is on, otherwise Gemini."""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from app.config import get_tts_config
from app.gateway.ingestion import IngestionResult
from app.gateway.page_reader import read_image

logger = logging.getLogger("gateway.ingestion_image")

_VISION_PROMPT = (
    "請用繁體中文詳細描述這張圖片的內容，"
    "包括文字、物件、場景、顏色等重要資訊。"
)


def _read_image_base64(file_path: str) -> tuple[str, str]:
    """Read image file and return (base64_data, mime_type)."""
    data = Path(file_path).read_bytes()
    b64 = base64.b64encode(data).decode("utf-8")
    mime, _ = mimetypes.guess_type(file_path)
    return b64, mime or "image/jpeg"


async def _describe_with_vision(file_path: str, trace_id: str, cfg: Any = None) -> str:
    """Call Vision LLM API for image description."""
    from app.gateway.vlm_client import get_vlm_client, resolve_vlm_route

    route = resolve_vlm_route(cfg)
    client = get_vlm_client(cfg)
    if client is None:
        return ""

    b64_data, mime_type = _read_image_base64(file_path)
    response = await client.chat.completions.create(
        model=route.model,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _VISION_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime_type};base64,{b64_data}",
                        },
                    },
                ],
            }
        ],
        max_tokens=256,
    )
    return response.choices[0].message.content or ""


async def describe(file_path: str, trace_id: str, project_id: str = "") -> IngestionResult:
    """Describe an image: the deployment's own VLM if one is on, otherwise Gemini.

    Returns IngestionResult with content_type="image_description".
    """
    cfg = get_tts_config()

    try:
        content = await _describe_with_vision(file_path, trace_id, cfg)
        # 沒開 VLM 時這裡是空字串；空白不算讀到，要繼續往下找。
        if content.strip():
            logger.info("vision_llm_ok trace_id=%s chars=%d", trace_id, len(content))
            return IngestionResult(content_type="image_description", content=content)
    except Exception as exc:
        logger.warning("vision_llm_failed trace_id=%s err=%s", trace_id, exc)

    try:
        content = await asyncio.to_thread(
            read_image, file_path, trace_id=trace_id, cfg=cfg, project_id=project_id,
        )
        return IngestionResult(content_type="image_description", content=content)
    except Exception as exc:
        logger.warning("image_read_failed trace_id=%s err=%s", trace_id, exc)

    # Graceful degradation
    logger.error("image_ingestion_failed trace_id=%s", trace_id)
    return IngestionResult(
        content_type="image_description",
        content="（圖片描述服務暫時無法使用）",
    )
