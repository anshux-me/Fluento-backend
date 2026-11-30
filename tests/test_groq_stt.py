"""
Unit tests for Groq STT Service and client configuration.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from groq import RateLimitError, APITimeoutError, APIError
import httpx
from app.services.groq_stt import GroqSTTService, GroqSTTError
from app.config import Settings


def test_config_groq_defaults():
    settings = Settings()
    assert settings.GROQ_STT_MODEL == "whisper-large-v3-turbo"
    assert settings.GROQ_TTS_MODEL == "canopylabs/orpheus-v1-english"
    assert settings.GROQ_REQUEST_TIMEOUT_SECONDS == 10.0


def test_validate_audio_empty():
    service = GroqSTTService()
    with pytest.raises(GroqSTTError) as exc_info:
        service.validate_audio(b"", "test.webm", "audio/webm")
    assert exc_info.value.status_code == 400
    assert "empty" in exc_info.value.message


def test_validate_audio_oversize():
    service = GroqSTTService()
    oversized = b"0" * (11 * 1024 * 1024)
    with pytest.raises(GroqSTTError) as exc_info:
        service.validate_audio(oversized, "test.webm", "audio/webm")
    assert exc_info.value.status_code == 400
    assert "exceeds maximum size" in exc_info.value.message


def test_validate_audio_invalid_content_type():
    service = GroqSTTService()
    with pytest.raises(GroqSTTError) as exc_info:
        service.validate_audio(b"dummy data", "test.txt", "text/plain")
    assert exc_info.value.status_code == 400
    assert "Unsupported audio type" in exc_info.value.message


@pytest.mark.asyncio
async def test_transcribe_success():
    mock_client = MagicMock()
    mock_transcription = MagicMock()
    mock_transcription.text = "  beautiful  "
    mock_client.audio.transcriptions.create = AsyncMock(return_value=mock_transcription)

    service = GroqSTTService(client=mock_client)
    text, duration = await service.transcribe(
        audio_bytes=b"sample audio data",
        filename="test.webm",
        content_type="audio/webm"
    )

    assert text == "beautiful"
    assert duration >= 0
    mock_client.audio.transcriptions.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_transcribe_rate_limit_mapping():
    mock_client = MagicMock()
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")
    response = httpx.Response(status_code=429, request=request)
    mock_client.audio.transcriptions.create = AsyncMock(
        side_effect=RateLimitError("Rate limit exceeded", response=response, body=None)
    )

    service = GroqSTTService(client=mock_client)
    with pytest.raises(GroqSTTError) as exc_info:
        await service.transcribe(
            audio_bytes=b"sample audio data",
            filename="test.webm",
            content_type="audio/webm"
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_transcribe_timeout_mapping():
    mock_client = MagicMock()
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")
    mock_client.audio.transcriptions.create = AsyncMock(
        side_effect=APITimeoutError(request=request)
    )

    service = GroqSTTService(client=mock_client)
    with pytest.raises(GroqSTTError) as exc_info:
        await service.transcribe(
            audio_bytes=b"sample audio data",
            filename="test.webm",
            content_type="audio/webm"
        )
    assert exc_info.value.status_code == 504
    assert exc_info.value.retryable is True
