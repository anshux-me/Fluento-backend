"""
Regression tests for startup, Firebase init guard, Firestore projection,
lock eviction, shared HTTP client, phonemizer cache, and audio storage.
"""

import asyncio
import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.database as database
from app.main import app
from app.routers.audio import get_or_generate_audio
from app.services.audio_storage import FirebaseAudioStorage
from app.services.groq_client import get_shared_http_client, close_groq_client
from app.services.groq_tts import GroqTTSService
from app.services.scoring_service import _cached_phonemize, scoring_service
from app.services.word_service import WORD_METADATA_FIELDS, WordService


def test_init_firebase_runs_at_most_once_without_creds(monkeypatch):
    monkeypatch.setattr(database, "_firebase_app", None)
    monkeypatch.setattr(database, "_db", None)
    monkeypatch.setattr(database, "_init_attempted", False)
    monkeypatch.setattr(database, "has_firebase_credentials", lambda: False)

    assert database.init_firebase() is None
    assert database._init_attempted is True
    # Calling get_db() afterwards must NOT call init_firebase() again
    with patch.object(database, "init_firebase") as mock_init:
        assert database.get_db() is None
        mock_init.assert_not_called()


def test_try_load_local_words_does_not_access_firestore():
    svc = WordService()
    with patch.object(svc, "_find_local_words_file", return_value=None), \
         patch("app.database.get_db") as mock_get_db:
        assert svc.try_load_local_words() is False
        assert svc._loaded is False
        mock_get_db.assert_not_called()


def test_indexed_word_fetch_uses_metadata_projection():
    svc = WordService()
    mock_doc = MagicMock()
    mock_doc.to_dict.return_value = {
        "word": "eloquent",
        "pos": "a",
        "difficulty": "Hard",
        "definitions": ["fluent or persuasive"],
        "examples": [],
        "synonyms": [],
    }
    mock_limit = MagicMock()
    mock_limit.stream.return_value = [mock_doc]
    mock_select = MagicMock()
    mock_select.limit.return_value = mock_limit
    mock_where = MagicMock()
    mock_where.select.return_value = mock_select
    mock_collection = MagicMock()
    mock_collection.where.return_value = mock_where
    mock_db = MagicMock()
    mock_db.collection.return_value = mock_collection

    with patch("app.database.get_db", return_value=mock_db):
        res = svc._fetch_word_by_index("hard", 42)
        assert res["word"] == "eloquent"
        mock_collection.where.assert_called_once_with("index", "==", 42)
        mock_where.select.assert_called_once_with(list(WORD_METADATA_FIELDS))
        mock_select.limit.assert_called_once_with(1)
        mock_collection.stream.assert_not_called()
        assert "audio_base64" not in WORD_METADATA_FIELDS


def test_health_does_not_trigger_word_loading():
    client = TestClient(app)
    with patch("app.main.word_service.load_words") as mock_load:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "healthy"
        mock_load.assert_not_called()


@pytest.mark.asyncio
async def test_flight_lock_evicts_after_release():
    service = GroqTTSService(api_key="dummy")
    async with service.acquire_flight_lock("easy:cat_0"):
        assert "easy:cat_0" in service._flight_locks
    assert "easy:cat_0" not in service._flight_locks


@pytest.mark.asyncio
async def test_groq_tts_reuses_shared_http_client():
    await close_groq_client()
    shared = get_shared_http_client()
    service = GroqTTSService(api_key="dummy")
    assert service._get_client() is shared
    await close_groq_client()


def test_phonemizer_cache_hits():
    _cached_phonemize.cache_clear()
    first = scoring_service.text_to_phonemes("pronunciation")
    second = scoring_service.text_to_phonemes("pronunciation")
    assert first == second
    info = _cached_phonemize.cache_info()
    assert info.hits >= 1


@pytest.mark.asyncio
async def test_audio_uses_firebase_storage_when_configured():
    raw_mp3 = b"fake-mp3-bytes"
    b64_mp3 = base64.b64encode(raw_mp3).decode("utf-8")

    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {"word": "apple"}
    mock_doc_ref = MagicMock()
    mock_doc_ref.get.return_value = mock_doc
    mock_db = MagicMock()
    mock_db.collection.return_value.document.return_value = mock_doc_ref

    mock_storage = MagicMock()
    mock_storage.is_configured.return_value = True
    mock_storage.upload_audio.return_value = ("tts/easy/apple_0.mp3", "gs://test-bucket/tts/easy/apple_0.mp3")

    with patch("app.routers.audio.get_db", return_value=mock_db), \
         patch("app.routers.audio.audio_storage", mock_storage), \
         patch("app.routers.audio.groq_tts_service.generate_speech_base64",
               new=AsyncMock(return_value=(b64_mp3, 0.1))):
        res = await get_or_generate_audio(difficulty="easy", word_id="apple_0")
        assert res["cached"] is False
        assert res["audio_base64"] == b64_mp3
        mock_storage.upload_audio.assert_called_once_with(
            "tts/easy/apple_0.mp3", raw_mp3, "audio/mpeg"
        )
        mock_doc_ref.update.assert_called_once_with({
            "audio_storage_path": "tts/easy/apple_0.mp3",
            "audio_url": "gs://test-bucket/tts/easy/apple_0.mp3",
        })


def test_firebase_audio_storage_unconfigured():
    storage = FirebaseAudioStorage(bucket_name="")
    assert storage.is_configured() is False
