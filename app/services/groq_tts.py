"""
Groq TTS Service with async non-blocking HTTP and single-flight lock deduplication.
"""

import asyncio
import base64
import time
from contextlib import asynccontextmanager
from typing import Optional, Tuple, Dict
import httpx
from app.config import settings
from app.services.groq_client import get_shared_http_client


class GroqTTSError(Exception):
    """Exception raised for errors in Groq TTS."""
    def __init__(self, message: str, status_code: int = 500, retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retryable = retryable


class GroqTTSService:
    """Service for generating speech from text via Groq TTS API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        voice: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None
    ):
        self._api_key = api_key or settings.GROQ_API_KEY
        self._model = model or settings.GROQ_TTS_MODEL
        self._voice = voice or settings.GROQ_TTS_VOICE
        self._client = http_client
        self._owns_client = http_client is not None
        # Ref-counted single-flight lock map: entries are evicted when waiters reach 0
        self._flight_locks: Dict[str, Tuple[asyncio.Lock, int]] = {}
        self._global_lock = asyncio.Lock()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None and not self._client.is_closed:
            return self._client
        # Reuse the shared pooled HTTP client from groq_client to avoid duplicate pools
        return get_shared_http_client()

    async def get_lock_for_word(self, word_key: str) -> asyncio.Lock:
        """Get or create an asyncio.Lock for a specific word key (prefer acquire_flight_lock)."""
        async with self._global_lock:
            entry = self._flight_locks.get(word_key)
            if entry is None:
                lock = asyncio.Lock()
                self._flight_locks[word_key] = (lock, 1)
                return lock
            return entry[0]

    @asynccontextmanager
    async def acquire_flight_lock(self, word_key: str):
        """Acquire a per-word lock and remove it from memory once no coroutines hold/wait on it."""
        async with self._global_lock:
            entry = self._flight_locks.get(word_key)
            if entry is None:
                lock = asyncio.Lock()
                self._flight_locks[word_key] = (lock, 1)
            else:
                lock, count = entry
                self._flight_locks[word_key] = (lock, count + 1)

        try:
            async with lock:
                yield
        finally:
            async with self._global_lock:
                current = self._flight_locks.get(word_key)
                if current is not None:
                    cur_lock, count = current
                    if count <= 1:
                        self._flight_locks.pop(word_key, None)
                    else:
                        self._flight_locks[word_key] = (cur_lock, count - 1)

    async def generate_speech_bytes(
        self,
        text: str,
        voice: Optional[str] = None,
        model: Optional[str] = None
    ) -> Tuple[bytes, float]:
        """
        Generate MP3 audio bytes using Groq TTS API asynchronously.

        Args:
            text: Text or word to synthesize
            voice: Voice ID override
            model: Model override

        Returns:
            Tuple of (audio_bytes, latency_seconds)
        """
        if not text or not text.strip():
            raise GroqTTSError("Input text cannot be empty", status_code=400)

        api_key = self._api_key or settings.GROQ_API_KEY
        if not api_key:
            raise GroqTTSError(
                "GROQ_API_KEY is not configured",
                status_code=500
            )

        client = self._get_client()
        url = "https://api.groq.com/openai/v1/audio/speech"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        payload = {
            "input": text.strip(),
            "model": model or self._model,
            "voice": voice or self._voice
        }

        start_time = time.perf_counter()
        try:
            response = await client.post(url, headers=headers, json=payload)
            duration = time.perf_counter() - start_time

            if response.status_code == 200:
                return response.content, duration
            elif response.status_code == 429:
                raise GroqTTSError(
                    "Groq TTS rate limit reached. Please try again shortly.",
                    status_code=429,
                    retryable=True
                )
            elif response.status_code in (502, 503, 504):
                raise GroqTTSError(
                    f"Groq TTS service unavailable (Status {response.status_code})",
                    status_code=502,
                    retryable=True
                )
            else:
                err_detail = response.text
                raise GroqTTSError(
                    f"Failed to generate TTS from Groq: {err_detail}",
                    status_code=response.status_code
                )

        except httpx.TimeoutException as e:
            raise GroqTTSError(
                "Groq TTS request timed out",
                status_code=504,
                retryable=True
            ) from e
        except httpx.RequestError as e:
            raise GroqTTSError(
                f"Network error contacting Groq TTS: {str(e)}",
                status_code=502,
                retryable=True
            ) from e

    async def generate_speech_base64(
        self,
        text: str,
        voice: Optional[str] = None,
        model: Optional[str] = None
    ) -> Tuple[str, float]:
        """Generate audio and return as Base64 string."""
        audio_bytes, duration = await self.generate_speech_bytes(text, voice, model)
        base64_str = base64.b64encode(audio_bytes).decode("utf-8")
        return base64_str, duration

    async def close(self):
        """Close owned HTTP client (shared pool is closed by close_groq_client)."""
        if self._owns_client and self._client is not None and not self._client.is_closed:
            await self._client.aclose()


# Singleton instance
groq_tts_service = GroqTTSService()
