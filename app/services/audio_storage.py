"""
Object storage abstraction for synthesized TTS audio files.

Supports Firebase Storage when FIREBASE_STORAGE_BUCKET is configured so
Firestore word documents store only lightweight references instead of Base64
MP3 blobs. When not configured, the audio router gracefully falls back to
legacy inline audio_base64 storage.
"""

from abc import ABC, abstractmethod
from typing import Optional, Tuple

from app.config import settings
from app.database import init_firebase


class AudioStorageBackend(ABC):
    """Interface for storing and retrieving TTS audio bytes."""

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if this storage backend is ready for use."""

    @abstractmethod
    def upload_audio(
        self, object_path: str, audio_bytes: bytes, content_type: str = "audio/mpeg"
    ) -> Tuple[str, str]:
        """Upload audio bytes and return (object_path, public_or_storage_url)."""

    @abstractmethod
    def download_audio(self, object_path: str) -> Optional[bytes]:
        """Download audio bytes for object_path, or None if not found."""


class FirebaseAudioStorage(AudioStorageBackend):
    """Firebase Storage implementation using lazy firebase_admin.storage imports."""

    def __init__(self, bucket_name: Optional[str] = None):
        self._bucket_name = bucket_name

    @property
    def bucket_name(self) -> str:
        return (self._bucket_name if self._bucket_name is not None else settings.FIREBASE_STORAGE_BUCKET).strip()

    def is_configured(self) -> bool:
        return bool(self.bucket_name)

    def _get_bucket(self):
        if not self.is_configured():
            raise RuntimeError("FIREBASE_STORAGE_BUCKET is not configured")
        init_firebase()
        from firebase_admin import storage

        return storage.bucket(self.bucket_name)

    def upload_audio(
        self, object_path: str, audio_bytes: bytes, content_type: str = "audio/mpeg"
    ) -> Tuple[str, str]:
        bucket = self._get_bucket()
        blob = bucket.blob(object_path)
        blob.upload_from_string(audio_bytes, content_type=content_type)
        # Verify upload metadata before returning reference to Firestore
        blob.reload()
        if blob.size is None or blob.size != len(audio_bytes):
            raise RuntimeError(
                f"Upload verification failed for '{object_path}': "
                f"expected {len(audio_bytes)} bytes, got {blob.size}"
            )
        url = f"gs://{self.bucket_name}/{object_path}"
        return object_path, url

    def download_audio(self, object_path: str) -> Optional[bytes]:
        bucket = self._get_bucket()
        blob = bucket.blob(object_path)
        if not blob.exists():
            return None
        return blob.download_as_bytes()


def build_audio_object_path(difficulty: str, word_id: str) -> str:
    """Return canonical object storage path for a word's MP3 audio."""
    return f"tts/{difficulty.lower()}/{word_id}.mp3"


audio_storage = FirebaseAudioStorage()
