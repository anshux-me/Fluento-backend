"""
Groq STT Service for high-speed speech-to-text inference.
Uses Groq Cloud Whisper API (whisper-large-v3-turbo).
"""

import io
import time
from typing import Optional, Tuple
from groq import AsyncGroq, APIError, RateLimitError, APITimeoutError
from app.config import settings
from app.services.groq_client import get_async_groq_client


class GroqSTTError(Exception):
    """Base exception for Groq STT operations."""
    def __init__(self, message: str, status_code: int = 500, retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retryable = retryable


class GroqSTTService:
    """Service for transcribing audio via Groq Whisper API."""

    def __init__(self, client: Optional[AsyncGroq] = None, model: Optional[str] = None):
        self._client = client
        self._model = model or settings.GROQ_STT_MODEL

    def _get_client(self) -> AsyncGroq:
        if self._client is not None:
            return self._client
        return get_async_groq_client()

    def validate_audio(self, audio_bytes: bytes, filename: str, content_type: Optional[str] = None) -> None:
        """
        Validate audio upload against size and format constraints.
        """
        if not audio_bytes or len(audio_bytes) == 0:
            raise GroqSTTError("Audio file is empty", status_code=400)

        max_size = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
        if len(audio_bytes) > max_size:
            raise GroqSTTError(
                f"Audio file exceeds maximum size of {settings.MAX_UPLOAD_SIZE_MB}MB",
                status_code=400
            )

        # Check content type if provided
        if content_type:
            ct = content_type.lower()
            if not any(allowed in ct for allowed in ["audio", "webm", "wav", "mp3", "mpeg", "ogg"]):
                raise GroqSTTError(
                    f"Unsupported audio type: {content_type}. Allowed: WebM, WAV, MP3, OGG",
                    status_code=400
                )

    async def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "audio.webm",
        content_type: Optional[str] = None,
        language: str = "en",
        prompt: Optional[str] = None,
    ) -> Tuple[str, float]:
        """
        Transcribe audio bytes using Groq Whisper.

        Args:
            audio_bytes: Raw audio bytes (in memory, not written to disk).
            filename: Original or default filename with extension (e.g. recording.webm).
            content_type: Uploaded MIME type.
            language: Expected language (default: 'en').
            prompt: Optional context prompt to improve vocabulary recognition.

        Returns:
            Tuple of (transcribed_text, provider_duration_seconds)
        """
        self.validate_audio(audio_bytes, filename, content_type)

        client = self._get_client()
        # Pass audio directly in-memory as a tuple (filename, bytes) to avoid disk writes
        file_payload = (filename, io.BytesIO(audio_bytes), content_type or "audio/webm")

        start_time = time.perf_counter()
        try:
            params = {
                "file": file_payload,
                "model": self._model,
                "language": language,
                "response_format": "json",
                "temperature": 0.0,
            }
            if prompt:
                params["prompt"] = prompt

            transcription = await client.audio.transcriptions.create(**params)
            duration = time.perf_counter() - start_time
            recognized_text = (transcription.text or "").strip()
            return recognized_text, duration

        except RateLimitError as e:
            raise GroqSTTError(
                "Speech recognition service rate limit reached. Please try again shortly.",
                status_code=429,
                retryable=True
            ) from e
        except APITimeoutError as e:
            raise GroqSTTError(
                "Speech recognition request timed out. Please try again.",
                status_code=504,
                retryable=True
            ) from e
        except APIError as e:
            raise GroqSTTError(
                f"Groq speech recognition error: {e.message}",
                status_code=502,
                retryable=False
            ) from e
        except Exception as e:
            raise GroqSTTError(
                f"Unexpected error during transcription: {str(e)}",
                status_code=500,
                retryable=False
            ) from e


# Singleton service
groq_stt_service = GroqSTTService()
