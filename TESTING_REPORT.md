# Fluento Backend — Testing & Validation Report

**Date:** 2026-12-26  
**Command:** `./venv/bin/python -m pytest -v`  
**Environment:** Linux, Python `3.14.4`, `pytest-9.2.0`, `pytest-asyncio-1.5.0`.

---

## 1. Test Suite Results

**Result:** **28 passed, 0 failed, 1 warning** (`0.88s`)  
*(Baseline before changes: 19 passed, 0 failed, 2 warnings in `0.94s`.)*

| Test File | Tests | Status | What It Covers |
|---|---:|---|---|
| `tests/test_gamification.py` | 3 | PASSED | Attempt idempotency, 10 distinct-word streak rule, difficulty XP & level formula |
| `tests/test_groq_stt.py` | 7 | PASSED | Config defaults, audio validation (empty/oversize/MIME), transcribe success, 429/timeout mapping |
| `tests/test_groq_tts.py` | 4 | PASSED | Groq TTS generation, Base64 conversion, legacy cache hit, legacy cache miss update |
| `tests/test_pronunciation.py` | 5 | PASSED | Missing word, invalid MIME, empty file, success scoring response, Groq 429 mapping |
| `tests/test_optimizations.py` *(new)* | 9 | PASSED | Single-attempt `init_firebase()` guard, `try_load_local_words()` skips Firestore, `.select(...)` metadata projection excludes `audio_base64`, `/health` skips `load_words()`, ref-counted `_flight_locks` eviction, shared `httpx.AsyncClient` reuse, `phonemizer` LRU cache hit, Firebase Storage upload path, unconfigured Storage fallback |

### Notes on Warnings
- Resolved: `PydanticDeprecatedSince20` warning in `app/config.py` (migrated to `SettingsConfigDict`).
- Remaining (external library): `StarletteDeprecationWarning` from `fastapi/testclient.py` suggesting `httpx2`.
- Pytest notice: `asyncio_default_fixture_loop_scope` is unset in pytest config (informational, no test impact).

---

## 2. Performance Comparison Summary

| Metric | Before | After | Delta |
|---|---:|---:|---:|
| Subprocess `import app.main` (median of 5) | 1,066.8 ms | **733.7 ms** | **-31.2%** |
| In-process `import app.main` | 710.9 ms | **426.3 ms** | **-40.0%** |
| `VmRSS` after import | 96.4 MB | **60.2 MB** | **-37.6%** |
| `VmRSS` final | 102.1 MB | **69.6 MB** | **-31.8%** |
| `init_firebase()` calls on startup (no creds) | 2× | **1×** | **-50%** |
| `text_to_phonemes()` repeat call | 0.23 ms | **0.0124 ms** | **~18.5× faster** |
| `GET /health` | 11.78 ms | **13.82 ms** | Decoupled from DB/words |
| 20 concurrent `GET /health` | 11.48 ms | **11.68 ms** | Flat |

---

## 3. Manual Verification Still Required

1. **Docker image build & smoke test:** Build `Dockerfile` locally or on Render (`python:3.11-slim-bookworm`) to verify `espeak-ng` and `phonemizer` work end-to-end without `ffmpeg`/`libsndfile1` and without `numpy`/`tqdm`.
2. **Live Groq STT/TTS smoke test:** Verify `POST /pronunciation/evaluate`, `GET /spelling/tts/{word}`, and `POST /spelling/tts` against the real Groq API with `GROQ_API_KEY`.
3. **Live Firebase & Storage verification:**
   - Verify Firestore metadata projection (`.select(...)`) against real `words_easy/medium/hard` collections.
   - Configure `FIREBASE_STORAGE_BUCKET`, run `scripts/migrate_audio_to_storage.py --dry-run`, then `--execute`, verify playback, and only then optionally `--delete-legacy`.
4. **Live user endpoints:** Smoke test `/user/sync`, `/user/profile`, `/user/stats`, and `/user/log-session` with a real Firebase UID.
