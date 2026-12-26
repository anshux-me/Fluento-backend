# Fluento Backend — Performance Optimization Report

**Repository:** `/home/anshu/Documents/project/Fluento-backend`  
**Date:** 2026-12-26  
**Local Environment:** Python `3.14.4` (`./venv/bin/python`), mock mode (no `firebase-credentials.json`, no `data/words.json`, no `wordnet_full.json`).

---

## 1. Identified Bottlenecks & Root Causes

1. **Full synchronous Firestore collection scans at startup (`app/services/word_service.py`)**: With no local JSON dataset present in the repository or Docker image, `lifespan` called `word_service.load_words()`, synchronously streaming all documents of `words_easy`, `words_medium`, and `words_hard` (plus fallback `words`) before FastAPI became ready.
2. **Unprojected Firestore reads downloading cached `audio_base64` (`app/routers/audio.py`, `app/services/word_service.py`)**: `audio.py` wrote Base64 MP3 audio directly into `words_{difficulty}/{word_id}` documents, while `_load_words_from_firestore()` read full documents without `.select(...)` field projection.
3. **Eager `firebase_admin` / `google.cloud.firestore` imports (`app/database.py`)**: Loaded gRPC/Protobuf/`google.auth`/`cryptography` unconditionally at import time (`316.7 ms`, `+40.7 MB RSS`).
4. **Duplicate `init_firebase()` retries (`app/database.py`)**: When credentials were missing or invalid, `_firebase_app` and `_db` remained `None`, causing `get_db()` to retry initialization on startup and every request.
5. **Synchronous Firestore gRPC calls inside `async def` routes (`app/routers/users.py`, `app/routers/audio.py`, `app/routers/words.py`)**: Blocked Uvicorn's single-worker event loop, including while holding `asyncio.Lock` in `audio.py`.
6. **Eager `phonemizer` import & uncached IPA conversion (`app/services/scoring_service.py`)**: Pulled in `joblib`/`multiprocessing`/`pydoc` at import time (`42.3 ms`), included dead `_get_backend()` code, and recomputed phonemes on every call.
7. **Duplicate `httpx.AsyncClient` pools & unbounded `_flight_locks` (`app/services/groq_client.py`, `app/services/groq_tts.py`)**: Two separate pools targeting Groq API and a lock map that never evicted keys.
8. **Unused dependencies/system packages & minor bugs (`requirements.txt`, `Dockerfile`, `app/main.py`, `app/routers/spelling.py`)**: Unused `numpy`, `tqdm`, `ffmpeg`, `libsndfile1`; dead top-level `whisper_service`/`tts_service` imports; `os.getenv(...)` diagnostics missing `.env` values; `POST /spelling/tts` calling legacy `tts_service` instead of `groq_tts_service`.

---

## 2. Changes Implemented

| Phase | File(s) | Summary of Changes |
|---|---|---|
| **Phase 1: Startup, Firebase & Health** | `app/database.py`, `app/services/word_service.py`, `app/main.py`, `app/routers/words.py` | Lazy-imported `firebase_admin`/`firestore` inside `init_firebase()` with `_init_attempted` guard and `firebase_admin._apps` reuse. Added `try_load_local_words()` for `lifespan` (never scans Firestore on startup). Added `threading.Lock` and `WORD_METADATA_FIELDS` `.select(...)` projection in `_load_words_from_firestore()` to exclude `audio_base64`. Added `get_loaded_word_count()` so `/health` never triggers loading. Removed dead `whisper_service`/`tts_service` imports from `main.py` and switched diagnostics to `settings.*`. |
| **Phase 2: Audio Storage & Migration** | `app/services/audio_storage.py`, `app/config.py`, `app/routers/audio.py`, `scripts/migrate_audio_to_storage.py` | Added `AudioStorageBackend` and `FirebaseAudioStorage` (lazy `firebase_admin.storage` import, upload byte-size verification). Added optional `FIREBASE_STORAGE_BUCKET` setting and upgraded `Config` to `SettingsConfigDict`. Updated `audio.py` to prefer `audio_storage_path` and fall back to legacy `audio_base64` when Storage isn't configured. Added idempotent migration CLI script (`--dry-run` default, `--execute`, optional `--delete-legacy`). |
| **Phase 3: Non-blocking Firestore** | `app/routers/users.py`, `app/routers/audio.py`, `app/routers/words.py` | Wrapped synchronous Firestore and word-loading calls in `asyncio.to_thread()` so event loop is never stalled (including inside `audio.py`'s per-word lock). Ran `update_best_score` and `log_practice_session` concurrently via `asyncio.gather()` in `POST /user/log-session`. |
| **Phase 4: AI Service Optimization** | `app/services/scoring_service.py`, `app/routers/pronunciation.py`, `app/services/groq_client.py`, `app/services/groq_tts.py` | Lazy-imported `phonemizer` inside `@lru_cache(maxsize=2048)` `_cached_phonemize(cleaned_text, language)` and removed dead `_get_backend()`. Offloaded scoring to `asyncio.to_thread()` in `pronunciation.py`. Shared a single pooled `httpx.AsyncClient` between `groq_client.py` and `groq_tts.py`. Replaced unbounded `_flight_locks` with ref-counted `acquire_flight_lock()` that evicts entries on release. |
| **Phase 5: Cleanup & Deployment** | `requirements.txt`, `Dockerfile`, `app/routers/spelling.py` | Removed unused `numpy` and `tqdm` from `requirements.txt`. Removed `ffmpeg` and `libsndfile1` from `Dockerfile` (kept `espeak-ng`). Updated `POST /spelling/tts` to use `groq_tts_service` first with legacy fallback. |

---

## 3. Before-and-After Benchmarks (Measured Locally)

All values below were **measured** on Python `3.14.4` in mock mode (no Firestore credentials, no local word JSON). Production Firestore latency was **not measured** locally.

| Metric | Before | After | Change |
|---|---:|---:|---:|
| Subprocess `import app.main` (median of 5) | 1,066.8 ms | **733.7 ms** | **-333.1 ms (-31.2%)** |
| In-process `import app.main` | 710.9 ms | **426.3 ms** | **-284.6 ms (-40.0%)** |
| `VmRSS` after `import app.main` | 96.4 MB | **60.2 MB** | **-36.2 MB (-37.6%)** |
| `VmRSS` after lifespan + requests + phonemize | 102.1 MB | **69.6 MB** | **-32.5 MB (-31.8%)** |
| `lifespan` startup (mock mode) | 0.2 ms | **0.1 ms** | No Firestore scan attempted |
| `init_firebase()` invocations on startup (no creds) | 2× | **1×** | Duplicate retry eliminated |
| `GET /health` | 11.78 ms | **13.82 ms** | Independent of DB/dataset |
| 20 concurrent `GET /health` | 11.48 ms | **11.68 ms** | Flat |
| `GET /word/daily` (cold) | 1.06 ms | **3.63 ms** | Deferred off startup via `to_thread()` |
| `GET /word/daily` (warm cached) | 0.59 ms | **1.08 ms** | Cached in memory |
| `POST /spelling/evaluate` | 1.16 ms | **1.22 ms** | Unchanged |
| `text_to_phonemes()` first call | 32.44 ms (pre-imported) | **93.15 ms** (includes lazy import) | Moved off boot path |
| `text_to_phonemes()` repeat call | 0.23 ms | **0.0124 ms** | **~18.5× faster** (`lru_cache`) |
| Groq `.env` diagnostics | `GROQ_API_KEY_SET=False` | **`GROQ_API_KEY_SET=True`** | Fixed |

---

## 4. Remaining Performance Considerations

- **Live Firestore migration not yet executed:** Because `FIREBASE_STORAGE_BUCKET` and Firebase credentials are not configured in this local environment, existing `audio_base64` records in production Firestore have not been migrated yet. Follow `MIGRATION_GUIDE.md` once configured.
- **First word request in production (when no `data/words.json` is bundled):** Now runs lazily on the first `/word/*` request with `.select(...)` metadata projection and inside `asyncio.to_thread()` so startup and `/health` are never blocked. For instant first-request word latency as well, bundle a compact `data/words.json` (metadata only, no audio) into the Docker image or switch to indexed random Firestore queries using the existing `index` field.
- **Python version drift:** Local `venv` runs Python `3.14.4` while `Dockerfile` uses `python:3.11-slim-bookworm`. Aligning them will ensure consistent benchmarks and dependency behavior.
