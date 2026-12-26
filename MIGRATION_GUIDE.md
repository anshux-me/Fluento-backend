# Audio Storage Migration & Deployment Guide

> **Status:** The storage abstraction (`app/services/audio_storage.py`) and migration script (`scripts/migrate_audio_to_storage.py`) are implemented and unit-tested. **The live migration has NOT been run** because no Firebase credentials or `FIREBASE_STORAGE_BUCKET` are configured in this local environment.

Until `FIREBASE_STORAGE_BUCKET` is set, the backend automatically operates in **backward-compatible legacy mode** (reading/writing `audio_base64` on Firestore word docs), while `word_service` already excludes `audio_base64` via `.select(...)` metadata projection so startup memory stays bounded.

---

## 1. Firebase Storage Setup

1. Open the **Firebase Console** → **Storage** → **Get started**.
2. Create or note your default bucket name (typically `<project-id>.appspot.com` or `<project-id>.firebasestorage.app`).
3. Ensure the service account used by `FIREBASE_CREDENTIALS_JSON` / `firebase-credentials.json` has permission to read and write objects in that bucket (e.g., **Storage Object Admin** / `roles/storage.objectAdmin`).
4. (Optional) Add a lifecycle rule or CORS policy if the frontend ever loads audio directly via signed/public URLs. Currently the backend streams audio via `/api/audio/{difficulty}/{word_id}` and `/api/audio/stream/{difficulty}/{word_id}`.

---

## 2. Required Environment Variables

Add to `.env` (local) and **Render Dashboard → Environment** (production):

```env
FIREBASE_STORAGE_BUCKET=<your-project-id>.appspot.com
```

Existing variables remain unchanged:

- `FIREBASE_CREDENTIALS_JSON` (preferred on Render) or `FIREBASE_CREDENTIALS_PATH`
- `GROQ_API_KEY`
- `GROQ_STT_MODEL` (default: `whisper-large-v3-turbo`)
- `GROQ_TTS_MODEL` (default: `canopylabs/orpheus-v1-english`)
- `GROQ_TTS_VOICE` (default: `en-US-Standard-A`)
- `CORS_ORIGINS`
- `DATA_DIR` (default: `/app/data`)

---

## 3. Running the Migration

The script is idempotent, verifies uploaded object sizes before updating Firestore, and **keeps `audio_base64` untouched unless `--delete-legacy` is explicitly passed**.

```bash
# Step 1: Preview (read-only, no uploads or Firestore writes)
python scripts/migrate_audio_to_storage.py --dry-run

# Step 2: Upload MP3s to Firebase Storage, verify size, and store references in Firestore
# (Legacy audio_base64 fields are retained for safe rollback.)
python scripts/migrate_audio_to_storage.py --execute

# Step 3: Verify audio playback via API in staging/production
#   POST /api/audio/easy/<word_id>
#   GET  /api/audio/stream/easy/<word_id>

# Step 4 (ONLY after full verification): Remove legacy audio_base64 fields to shrink Firestore docs
python scripts/migrate_audio_to_storage.py --execute --delete-legacy
```

Each migrated document receives:
- `audio_storage_path`: e.g. `tts/easy/apple_0.mp3`
- `audio_url`: e.g. `gs://<bucket>/tts/easy/apple_0.mp3`

---

## 4. Rollback Procedure

- **Before Step 4 (`--delete-legacy`):** Simply unset `FIREBASE_STORAGE_BUCKET` in Render and redeploy. The backend immediately falls back to the retained `audio_base64` fields with zero data loss.
- **After Step 4:** Re-enable `FIREBASE_STORAGE_BUCKET` to continue serving from Storage. If needed, any missing audio is automatically regenerated on demand via Groq TTS on the next cache miss.

---

## 5. Render Deployment Notes

- `render.yaml` remains on `plan: starter` (always-on, no idle sleep).
- `Dockerfile` installs only `espeak-ng` (removed unused `ffmpeg` and `libsndfile1`) and drops unused `numpy`/`tqdm` from `requirements.txt`.
- `/health` now responds immediately without loading the dictionary or connecting to Firestore.
- **Optional further improvement:** Bundle a compact metadata-only `data/words.json` into the image so even the first `/word/*` request avoids a Firestore metadata query.
