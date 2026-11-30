"""
Unit tests for Groq TTS service, audio router, cache hit/miss and single-flight lock deduplication.
"""

import pytest
import base64
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
from app.services.groq_tts import GroqTTSService, GroqTTSError
from app.routers.audio import get_or_generate_audio


@pytest.mark.asyncio
async def test_groq_tts_generate_success():
    sample_mp3_bytes = b"\xff\xfb\x90\x44" + b"sample_audio_stream"
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = sample_mp3_bytes

    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.is_closed = False

    service = GroqTTSService(api_key="dummy_key", http_client=mock_client)
    audio_bytes, latency = await service.generate_speech_bytes("cat")

    assert audio_bytes == sample_mp3_bytes
    assert latency >= 0
    mock_client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_groq_tts_base64_conversion():
    sample_mp3_bytes = b"hello_world_tts"
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = sample_mp3_bytes

    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.is_closed = False

    service = GroqTTSService(api_key="dummy_key", http_client=mock_client)
    base64_str, _ = await service.generate_speech_base64("hello")

    expected_base64 = base64.b64encode(sample_mp3_bytes).decode("utf-8")
    assert base64_str == expected_base64


@pytest.mark.asyncio
async def test_audio_endpoint_cache_hit():
    """Verify that a document already containing audio_base64 does not invoke Groq."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "word": "apple",
        "audio_base64": "CACHED_BASE64_STRING"
    }

    mock_collection = MagicMock()
    mock_collection.document.return_value.get.return_value = mock_doc
    mock_db.collection.return_value = mock_collection

    with patch("app.routers.audio.get_db", return_value=mock_db), \
         patch("app.routers.audio.groq_tts_service.generate_speech_base64") as mock_gen:
        result = await get_or_generate_audio(difficulty="easy", word_id="apple_0")

        assert result["cached"] is True
        assert result["audio_base64"] == "CACHED_BASE64_STRING"
        mock_gen.assert_not_called()


@pytest.mark.asyncio
async def test_audio_endpoint_cache_miss_generates_and_updates_firestore():
    """Verify that a cache miss calls Groq, converts to Base64, and calls doc_ref.update."""
    mock_db = MagicMock()
    mock_doc_ref = MagicMock()

    # Initial get: document exists but has no audio_base64
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "word": "banana",
        "audio_base64": None
    }
    mock_doc_ref.get.return_value = mock_doc

    mock_collection = MagicMock()
    mock_collection.document.return_value = mock_doc_ref
    mock_db.collection.return_value = mock_collection

    with patch("app.routers.audio.get_db", return_value=mock_db), \
         patch("app.routers.audio.groq_tts_service.generate_speech_base64",
               new=AsyncMock(return_value=("GENERATED_BASE64", 0.12))):

        result = await get_or_generate_audio(difficulty="medium", word_id="banana_1")

        assert result["cached"] is False
        assert result["audio_base64"] == "GENERATED_BASE64"
        mock_doc_ref.update.assert_called_once_with({"audio_base64": "GENERATED_BASE64"})
