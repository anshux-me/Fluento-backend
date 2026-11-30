"""
Audio router for on-demand TTS generation, Firestore caching, and streaming.
Supports both the new Base64 API endpoint and backward-compatible binary streaming.
"""

import base64
from fastapi import APIRouter, HTTPException, Response
from app.database import get_db
from app.services.groq_tts import groq_tts_service, GroqTTSError

router = APIRouter(prefix="/api/audio", tags=["Audio"])


@router.post("/{difficulty}/{word_id}")
async def get_or_generate_audio(difficulty: str, word_id: str):
    """
    Get cached audio Base64 for a word, or generate on-demand via Groq TTS and cache in Firestore.

    - **difficulty**: easy, medium, or hard
    - **word_id**: Firestore document ID in words_{difficulty} collection
    """
    diff_lower = difficulty.lower()
    if diff_lower not in ["easy", "medium", "hard"]:
        raise HTTPException(status_code=400, detail="Invalid difficulty level")

    db = get_db()
    if db is None:
        raise HTTPException(status_code=500, detail="Database client unavailable")

    collection_name = f"words_{diff_lower}"
    doc_ref = db.collection(collection_name).document(word_id)

    # 1. Fetch word document
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Word not found")

    word_data = doc.to_dict() or {}

    # 2. Cache Hit: Return existing Base64 if already saved
    if word_data.get("audio_base64"):
        return {
            "word_id": word_id,
            "difficulty": diff_lower,
            "audio_base64": word_data["audio_base64"],
            "cached": True
        }

    # 3. Cache Miss: Acquire single-flight lock for this word to prevent concurrent duplicate generation
    lock = await groq_tts_service.get_lock_for_word(f"{diff_lower}:{word_id}")
    async with lock:
        # Re-check after acquiring lock in case another request completed it
        fresh_doc = doc_ref.get()
        if fresh_doc.exists:
            fresh_data = fresh_doc.to_dict() or {}
            if fresh_data.get("audio_base64"):
                return {
                    "word_id": word_id,
                    "difficulty": diff_lower,
                    "audio_base64": fresh_data["audio_base64"],
                    "cached": True
                }

        word_text = word_data.get("word", "")
        if not word_text:
            raise HTTPException(status_code=400, detail="Word document has no 'word' text")

        try:
            # 4. Generate audio via Groq TTS asynchronously
            base64_audio, latency = await groq_tts_service.generate_speech_base64(word_text)

            # 5. Save back to Firestore for future cache hits
            doc_ref.update({"audio_base64": base64_audio})

            return {
                "word_id": word_id,
                "difficulty": diff_lower,
                "audio_base64": base64_audio,
                "cached": False,
                "generation_time": round(latency, 3)
            }
        except GroqTTSError as e:
            raise HTTPException(status_code=e.status_code, detail=e.message)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to generate or cache audio: {str(e)}"
            )


@router.get("/stream/{difficulty}/{word_id}")
async def stream_word_audio(difficulty: str, word_id: str):
    """
    Stream word audio as binary MP3. Useful for direct HTML <audio> src or legacy clients.
    """
    result = await get_or_generate_audio(difficulty, word_id)
    audio_bytes = base64.b64decode(result["audio_base64"])
    return Response(content=audio_bytes, media_type="audio/mpeg")
