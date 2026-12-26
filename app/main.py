"""
Fluento Backend - Main Application

An AI-powered language learning API with:
- Pronunciation practice (Whisper STT + Phonemizer)
- Spelling from audio (Coqui TTS)
- Gamification (XP, levels, streaks, badges)
- Firestore database
"""

import traceback
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import init_firebase
from app.services.word_service import word_service
from app.services.groq_client import close_groq_client
from app.services.groq_tts import groq_tts_service
from app.routers import words, pronunciation, spelling, users, audio


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan events for startup and shutdown.
    Keep startup fast and non-blocking: never scan full Firestore collections here.
    """
    print("=" * 50)
    print("Starting Fluento Backend...")
    print("=" * 50)
    
    # Initialize Firebase (lazy imports, guarded against duplicate retries)
    print("\n[1/4] Initializing Firebase...")
    try:
        init_firebase()
    except Exception as e:
        print(f"Warning: Firebase initialization error: {e}")
        print(traceback.format_exc())
    
    # Load local word dataset only (deferred lazy load if absent)
    print("\n[2/4] Checking local word dataset...")
    word_service.try_load_local_words()
    
    # Startup Groq diagnostics (reads settings loaded from env/.env; no secret values logged)
    print("\n[3/4] Checking Groq STT/TTS configuration...")
    print(
        "Groq env diagnostics: "
        f"GROQ_API_KEY_SET={bool(settings.GROQ_API_KEY)}, "
        f"GROQ_STT_MODEL={settings.GROQ_STT_MODEL}, "
        f"GROQ_TTS_MODEL={settings.GROQ_TTS_MODEL}, "
        f"GROQ_TTS_VOICE={settings.GROQ_TTS_VOICE}"
    )
    if not (settings.GROQ_API_KEY and settings.GROQ_STT_MODEL):
        print("Warning: Groq STT not configured (missing GROQ_API_KEY or GROQ_STT_MODEL)")
    
    print("\n[4/4] Checking Groq TTS readiness...")
    if not (settings.GROQ_API_KEY and settings.GROQ_TTS_MODEL and settings.GROQ_TTS_VOICE):
        print("Warning: Groq TTS not configured (missing GROQ_API_KEY, GROQ_TTS_MODEL, or GROQ_TTS_VOICE)")
    
    print("\n" + "=" * 50)
    print("Fluento Backend Ready!")
    print("=" * 50)
    
    yield
    
    # Cleanup on shutdown
    print("Shutting down Fluento Backend...")
    await groq_tts_service.close()
    await close_groq_client()


# Create FastAPI app
app = FastAPI(
    title="Fluento API",
    description="AI-powered language learning API with pronunciation practice and spelling games",
    version="1.0.0",
    lifespan=lifespan
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(words.router)
app.include_router(pronunciation.router)
app.include_router(spelling.router)
app.include_router(users.router)
app.include_router(audio.router)


@app.get("/")
async def root():
    """Health check endpoint."""
    return {
        "name": settings.APP_NAME,
        "status": "healthy",
        "version": "1.0.0"
    }


@app.get("/health")
async def health():
    """Detailed health check (never triggers database or dataset loading)."""
    groq_stt_ready = bool(settings.GROQ_API_KEY and settings.GROQ_STT_MODEL)
    groq_tts_ready = bool(settings.GROQ_API_KEY and settings.GROQ_TTS_MODEL and settings.GROQ_TTS_VOICE)
    return {
        "status": "healthy",
        "services": {
            "words": word_service._loaded,
            "stt": groq_stt_ready,
            "tts": groq_tts_ready,
            "whisper": groq_stt_ready,
        },
        "word_count": word_service.get_loaded_word_count()
    }
