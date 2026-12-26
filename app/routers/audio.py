"""
Audio router for on-demand TTS generation, Firestore caching, and streaming.
Supports both the new Base64 API endpoint and backward-compatible binary streaming.
"""

import asyncio
import base64
from fastapi import APIRouter, HTTPException, Response
from app.database import get_db
from app.services.audio_storage import audio_storage, build_audio_object_path
from app.services.groq_tts import groq_tts_service, GroqTTSError

router = APIRouter(prefix="/api/audio", tags=["Audio"])


async def _load_cached_audio_base64(word_data: dict) -> str | None:
    """Resolve cached audio from Firebase Storage first, then legacy audio_base64."""
    storage_path = word_data.get("audio_storage_path")
    if storage_path and audio_storage.is_configured():
        audio_bytes = await asyncio.to_thread(audio_storage.download_audio, storage_path)
        if audio_bytes:
            return base64.b64encode(audio_bytes).decode("utf-8")
    return word_data.get("audio_base64") or None


@router.post("/{difficulty}/{word_id}")
async def get_or_generate_audio(difficulty: str, word_id: str):
    """
    Get cached audio Base64 for a word, or generate on-demand via Groq TTS.
    Uses Firebase Storage when FIREBASE_STORAGE_BUCKET is configured, falling
    back to legacy Firestore audio_base64 for backward compatibility.
    """
    diff_lower = difficulty.lower()
    if diff_lower not in ["easy", "medium", "hard"]:
        raise HTTPException(status_code=400, detail="Invalid difficulty level")

    db = await asyncio.to_thread(get_db)
    if db is None:
        raise HTTPException(status_code=500, detail="Database client unavailable")

    collection_name = f"words_{diff_lower}"
    doc_ref = db.collection(collection_name).document(word_id)

    # 1. Fetch word document off the event loop
    doc = await asyncio.to_thread(doc_ref.get)
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Word not found")

    word_data = doc.to_dict() or {}

    # 2. Cache Hit: Return existing audio from object storage or legacy Base64
    cached_b64 = await _load_cached_audio_base64(word_data)
    if cached_b64:
        return {
            "word_id": word_id,
            "difficulty": diff_lower,
            "audio_base64": cached_b64,
            "cached": True,
        }

    # 3. Cache Miss: Ref-counted single-flight lock (cleaned up automatically on exit)
    async with groq_tts_service.acquire_flight_lock(f"{diff_lower}:{word_id}"):
        fresh_doc = await asyncio.to_thread(doc_ref.get)
        if fresh_doc.exists:
            fresh_data = fresh_doc.to_dict() or {}
            cached_b64 = await _load_cached_audio_base64(fresh_data)
            if cached_b64:
                return {
                    "word_id": word_id,
                    "difficulty": diff_lower,
                    "audio_base64": cached_b64,
                    "cached": True,
                }

        word_text = word_data.get("word", "")
        if not word_text:
            raise HTTPException(status_code=400, detail="Word document has no 'word' text")

        try:
            # 4. Generate audio via Groq TTS asynchronously
            base64_audio, latency = await groq_tts_service.generate_speech_base64(word_text)

            # 5. Persist to Firebase Storage if configured; otherwise legacy Firestore field
            if audio_storage.is_configured():
                audio_bytes = base64.b64decode(base64_audio)
                object_path = build_audio_object_path(diff_lower, word_id)
                stored_path, storage_url = await asyncio.to_thread(
                    audio_storage.upload_audio, object_path, audio_bytes, "audio/mpeg"
                )
                await asyncio.to_thread(
                    doc_ref.update,
                    {"audio_storage_path": stored_path, "audio_url": storage_url},
                )
            else:
                await asyncio.to_thread(doc_ref.update, {"audio_base64": base64_audio})

            return {
                "word_id": word_id,
                "difficulty": diff_lower,
                "audio_base64": base64_audio,
                "cached": False,
                "generation_time": round(latency, 3),
            }
        except GroqTTSError as e:
            raise HTTPException(status_code=e.status_code, detail=e.message)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to generate or cache audio: {str(e)}",
            )


@router.get("/stream/{difficulty}/{word_id}")
async def stream_word_audio(difficulty: str, word_id: str):
    """
    Stream word audio as binary MP3. Useful for direct HTML <audio> src or legacy clients.
    """
    result = await get_or_generate_audio(difficulty, word_id)
    audio_bytes = base64.b64decode(result["audio_base64"])
    return Response(content=audio_bytes, media_type="audio/mpeg")
