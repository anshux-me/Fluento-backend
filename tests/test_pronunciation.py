"""
Integration tests for /pronunciation/evaluate route.
Verifies file validation, Groq STT integration, and phoneme scoring response compatibility.
"""

import pytest
import io
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from app.main import app
from app.services.groq_stt import GroqSTTError

client = TestClient(app)


def test_pronunciation_missing_target_word():
    files = {"audio_file": ("test.webm", b"dummy audio content", "audio/webm")}
    data = {"target_word": "   "}
    response = client.post("/pronunciation/evaluate", files=files, data=data)
    assert response.status_code == 400
    assert "Target word cannot be empty" in response.json()["detail"]


def test_pronunciation_invalid_content_type():
    files = {"audio_file": ("test.txt", b"not audio data", "text/plain")}
    data = {"target_word": "hello"}
    response = client.post("/pronunciation/evaluate", files=files, data=data)
    assert response.status_code == 400
    assert "Invalid file type" in response.json()["detail"]


def test_pronunciation_empty_file():
    files = {"audio_file": ("test.webm", b"", "audio/webm")}
    data = {"target_word": "hello"}
    response = client.post("/pronunciation/evaluate", files=files, data=data)
    assert response.status_code == 400
    assert "Audio file is empty" in response.json()["detail"]


def test_pronunciation_evaluate_success():
    files = {"audio_file": ("test.webm", b"valid audio bytes", "audio/webm")}
    data = {"target_word": "beautiful"}

    mock_scoring = {
        "score": 95,
        "target_phonemes": "bjuːtɪfəl",
        "recognized_phonemes": "bjuːtɪfəl",
        "feedback": "Excellent pronunciation!"
    }

    with patch("app.routers.pronunciation.groq_stt_service.transcribe",
               new=AsyncMock(return_value=("beautiful", 0.35))), \
         patch("app.routers.pronunciation.scoring_service.calculate_pronunciation_score",
               return_value=mock_scoring):

        response = client.post("/pronunciation/evaluate", files=files, data=data)

        assert response.status_code == 200
        json_data = response.json()
        assert json_data["recognized_text"] == "beautiful"
        assert json_data["target_word"] == "beautiful"
        assert json_data["score"] == 95
        assert json_data["target_phonemes"] == "bjuːtɪfəl"
        assert json_data["feedback"] == "Excellent pronunciation!"


def test_pronunciation_evaluate_groq_rate_limit():
    files = {"audio_file": ("test.webm", b"valid audio bytes", "audio/webm")}
    data = {"target_word": "beautiful"}

    with patch("app.routers.pronunciation.groq_stt_service.transcribe",
               new=AsyncMock(side_effect=GroqSTTError("Rate limit reached", status_code=429))):

        response = client.post("/pronunciation/evaluate", files=files, data=data)
        assert response.status_code == 429
        assert "Rate limit" in response.json()["detail"]
