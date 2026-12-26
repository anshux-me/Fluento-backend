"""
Pronunciation router for evaluating spoken words.
Uses Groq Whisper (whisper-large-v3-turbo) for ultra-low latency transcription
and phoneme comparison for pronunciation scoring.
Zero user audio bytes are persisted to disk.
"""

import asyncio
from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from app.models.schemas import PronunciationEvaluateResponse
from app.services.groq_stt import groq_stt_service, GroqSTTError
from app.services.scoring_service import scoring_service
from app.services.whisper_service import whisper_service
from app.config import settings

router = APIRouter(prefix="/pronunciation", tags=["Pronunciation"])


@router.post("/evaluate", response_model=PronunciationEvaluateResponse)
async def evaluate_pronunciation(
    audio_file: UploadFile = File(..., description="Audio file of pronunciation"),
    target_word: str = Form(..., description="The target word to match")
):
    """
    Evaluate pronunciation of a word.
    
    - **audio_file**: Audio recording (WAV, WebM, MP3, OGG)
    - **target_word**: The word the user was trying to pronounce
    
    Returns recognized text, phoneme comparison, score (0-100), and feedback.
    """
    if not target_word or not target_word.strip():
        raise HTTPException(
            status_code=400,
            detail="Target word cannot be empty"
        )
    
    target_clean = target_word.strip()

    # Validate file type
    content_type = audio_file.content_type or ""
    if not any(t in content_type.lower() for t in ["audio", "webm", "wav", "mp3", "mpeg", "ogg"]):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type: {content_type}. Allowed: audio/wav, audio/webm, audio/mp3, audio/ogg"
        )
    
    # Read audio content in-memory (never written to disk)
    audio_content = await audio_file.read()
    
    # Check file size
    max_size = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(audio_content) == 0:
        raise HTTPException(
            status_code=400,
            detail="Audio file is empty"
        )
    if len(audio_content) > max_size:
        raise HTTPException(
            status_code=400,
            detail=f"File too large. Maximum size: {settings.MAX_UPLOAD_SIZE_MB}MB"
        )
    
    filename = audio_file.filename or "recording.webm"
    
    recognized_text = ""
    # Primary: Transcribe using Groq STT (in-memory)
    try:
        recognized_text, _ = await groq_stt_service.transcribe(
            audio_bytes=audio_content,
            filename=filename,
            content_type=content_type,
            prompt=f"The speaker is practicing the English word '{target_clean}'."
        )
    except GroqSTTError as e:
        # Check if local fallback is available if Groq fails
        if whisper_service._loaded:
            suffix = "." + filename.split(".")[-1] if "." in filename else ".webm"
            try:
                recognized_text = whisper_service.transcribe_bytes(audio_content, suffix=suffix)
            except Exception:
                raise HTTPException(status_code=e.status_code, detail=e.message)
        else:
            raise HTTPException(status_code=e.status_code, detail=e.message)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error transcribing audio: {str(e)}"
        )

    try:
        # Calculate score off the event loop (lazy phonemizer init + CPU work)
        result = await asyncio.to_thread(
            scoring_service.calculate_pronunciation_score,
            recognized_text=recognized_text,
            target_word=target_clean,
        )
        
        return PronunciationEvaluateResponse(
            recognized_text=recognized_text,
            target_word=target_clean,
            score=result["score"],
            target_phonemes=result["target_phonemes"],
            recognized_phonemes=result["recognized_phonemes"],
            feedback=result["feedback"]
        )
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error calculating pronunciation score: {str(e)}"
        )
