"""Tests for image ingestion."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.gateway.ingestion_image import describe


@pytest.fixture
def _fake_image(tmp_path):
    """Create a minimal valid PNG file."""
    import struct
    import zlib

    def _make_png() -> bytes:
        sig = b"\x89PNG\r\n\x1a\n"
        ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
        ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
        ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
        raw = b"\x00\xff\x00\x00"
        compressed = zlib.compress(raw)
        idat_crc = zlib.crc32(b"IDAT" + compressed) & 0xFFFFFFFF
        idat = struct.pack(">I", len(compressed)) + b"IDAT" + compressed + struct.pack(">I", idat_crc)
        iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
        iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
        return sig + ihdr + idat + iend

    path = tmp_path / "test.png"
    path.write_bytes(_make_png())
    return str(path)


def _make_mock_openai_client(content: str) -> MagicMock:
    mock_response = MagicMock()
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message.content = content

    mock_client = AsyncMock()
    mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
    return mock_client


def _vision_cfg(*, api_key: str = "test-key", base_url: str = "") -> MagicMock:
    return MagicMock(
        vision_llm_api_key=api_key,
        vision_llm_model="gpt-4o",
        vision_llm_base_url=base_url,
    )


class TestDescribeWithVision:
    @pytest.mark.asyncio
    async def test_vision_llm_success(self, _fake_image):
        mock_client = _make_mock_openai_client("這是一張測試圖片")

        # 沒有 base_url 且非本地模型時 VLM 路由視為 disabled，必須給外部 URL
        with (
            patch(
                "app.gateway.ingestion_image.get_tts_config",
                return_value=_vision_cfg(base_url="https://api.openai.com/v1"),
            ),
            patch("app.gateway.vlm_client.AsyncOpenAI", return_value=mock_client),
        ):
            from app.gateway.vlm_client import _client_cache
            _client_cache.clear()
            result = await describe(_fake_image, "trace-1")

        assert result.content_type == "image_description"
        assert result.content == "這是一張測試圖片"
        assert mock_client.chat.completions.create.call_args.kwargs["max_tokens"] == 256

    @pytest.mark.asyncio
    async def test_vision_llm_with_base_url(self, _fake_image):
        mock_client = _make_mock_openai_client("描述結果")

        with (
            patch("app.gateway.ingestion_image.get_tts_config", return_value=_vision_cfg(base_url="https://custom.api.com/v1")),
            patch("app.gateway.vlm_client.AsyncOpenAI", return_value=mock_client) as mock_cls,
        ):
            from app.gateway.vlm_client import _client_cache
            _client_cache.clear()
            result = await describe(_fake_image, "trace-2")

        mock_cls.assert_called_once_with(
            api_key="test-key",
            base_url="https://custom.api.com/v1",
        )
        assert result.content == "描述結果"


class TestReaderFallback:
    @pytest.mark.asyncio
    async def test_a_disabled_vlm_is_not_a_blank_description(self, _fake_image):
        """compose 一律填 VISION_LLM_API_KEY；VLM 沒開時曾把空字串當成讀到了。"""
        with (
            patch("app.gateway.ingestion_image.get_tts_config", return_value=_vision_cfg()),
            patch("app.gateway.ingestion_image.read_image", return_value="銘牌 AB-123") as reader,
        ):
            result = await describe(_fake_image, "trace-3", "p1")

        assert reader.call_args.kwargs["project_id"] == "p1"
        assert result.content == "銘牌 AB-123"

    @pytest.mark.asyncio
    async def test_reader_takes_over_when_the_vlm_fails(self, _fake_image):
        with (
            patch("app.gateway.ingestion_image.get_tts_config", return_value=_vision_cfg()),
            patch("app.gateway.ingestion_image._describe_with_vision", new_callable=AsyncMock, side_effect=RuntimeError("API error")),
            patch("app.gateway.ingestion_image.read_image", return_value="fallback"),
        ):
            result = await describe(_fake_image, "trace-4")

        assert result.content == "fallback"

    @pytest.mark.asyncio
    async def test_all_fail_returns_fallback_message(self, _fake_image):
        with (
            patch("app.gateway.ingestion_image.get_tts_config", return_value=_vision_cfg(api_key="")),
            patch("app.gateway.ingestion_image.read_image", side_effect=RuntimeError("no reader")),
        ):
            result = await describe(_fake_image, "trace-5")

        assert result.content_type == "image_description"
        assert "無法使用" in result.content
