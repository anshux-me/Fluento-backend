# Fluento Backend Startup Performance Audit

**Repository:** `/home/anshu/Documents/project/Fluento-backend`  
**Audit Date:** 2026-12-26  
**Scope:** Strictly read-only investigation and profiling. No source code was modified.  
**Local Profiling Environment:** Python `3.14.4` (`./venv/bin/python`), no `firebase-credentials.json`, no `data/words.json`, no `wordnet_full.json`. (`Dockerfile` targets `python:3.11-slim-bookworm`.)

---

## 1. Executive Summary

A common assumption before inspecting this repository is that **Faster-Whisper** and **Coqui TTS / gTTS** dominate startup time. **Code inspection disproves that assumption.** In commit `6eae45b` (*"Modernize Fluento backend: Groq STT/TTS, on-demand caching, and streak logic"*), the backend migrated STT and TTS to **Groq Cloud APIs**. Neither `faster-whisper`, `Coqui TTS`, nor `gTTS` is in `requirements.txt`, installed in `venv`, or loaded during startup.

**Local Python import and FastAPI initialization are already fast** (measured at **~0.8–1.1 s** wall time and **96.5 MB** RSS in mock mode without credentials or word files).

The **real root causes** of slow production startup, growing memory pressure, and degraded responsiveness are:

1. **CRITICAL — Full synchronous Firestore collection scans during `lifespan` startup (`app/services/word_service.py`)**: Because neither `data/words.json` nor `wordnet_full.json` exists in the repository or Docker image, `word_service.load_words()` always falls through to `_load_words_from_firestore()`, synchronously streaming **every document** from `words_easy`, `words_medium`, and `words_hard` (plus a fallback scan of `words`) before FastAPI becomes ready and passes Render's `/health` check.
2. **CRITICAL — Unprojected Firestore reads pull cached Base64 MP3 audio into RAM at startup (`app/routers/audio.py` + `app/services/word_service.py`)**: `audio.py` writes `audio_base64` directly into the `words_{difficulty}/{word_id}` documents. `_load_words_from_firestore()` does **not** use `.select(...)` field projection, so every cached TTS audio file permanently bloats future cold-start network downloads and resident memory—creating an escalating startup delay and OOM risk on Render Starter (512 MB RAM).
3. **HIGH — Eager top-level `firebase_admin` / `google.cloud.firestore` imports (`app/database.py`)**: Measured at **316.7 ms** cumulative import time (**36.7%** of `app.main`) and **+40.7 MB RSS**, paid before the server can even respond to `/` or `/health`.
4. **HIGH — Synchronous blocking Firestore gRPC calls inside `async def` routes (`app/database.py`, `app/routers/users.py`, `app/routers/audio.py`)**: Every user and audio request blocks the single-worker Uvicorn event loop. Worse, `audio.py` holds an `asyncio.Lock` across synchronous `doc_ref.get()` and `doc_ref.update()` calls.
5. **MEDIUM — Duplicate `init_firebase()` calls on failure, eager `phonemizer` import (`+42.3 ms`, `+152.1 ms` first-call latency), unbounded lock map in `groq_tts.py`, and leftover ML dependencies/system packages (`numpy`, `tqdm`, `ffmpeg`, `libsndfile1`)**.

---

## 2. Startup Lifecycle

Exact execution order when Render runs `uvicorn app.main:app --host 0.0.0.0 --port 8000` (`Dockerfile:46`):

1. **Python interpreter boot** — Measured: **18.8 ms** (median of 5), **9.2 MB** `VmRSS`.
2. **Import `app.main`** — Measured total wall time: **1,099.6 ms** median of 3 (range `1,010.1–1,117.4 ms`; single-run import-time trace `863.3 ms` self-reported by `-X importtime`):
   - `fastapi` (including `pydantic`, `starlette`, `openapi.models`) — **327.3–357.5 ms**, **+34.0 MB RSS** (`9.2 → 43.2 MB`).
   - `app.config` (`pydantic_settings`) — **49.2–52.1 ms**; executes `mkdir(parents=True, exist_ok=True)` on `DATA_DIR`, `AUDIO_CACHE_DIR`, and `MODELS_DIR` at import time (`app/config.py:66-68`).
   - `app.database` (`firebase_admin`, `google.cloud.firestore`, `grpcio`, `requests`, `cryptography`) — **316.7 ms**, **+40.7 MB RSS** (`43.2 → 83.9 MB`).
   - `app.services.word_service` — **0.7 ms** (empty singleton; no data loaded yet).
   - `app.services.whisper_service` — **0.3 ms** (unused at startup; `faster_whisper` is lazy-imported inside `load_model()`).
   - `app.services.tts_service` — **0.3 ms** (unused at startup; `gtts` is lazy-imported inside `load_model()`/`generate_audio()`).
   - `app.services.groq_client` (`groq` + `httpx`) — **39.1 ms** (`groq` **38.9 ms**, `httpx` **32.6 ms** combined with prior imports), **+2.2 MB RSS**.
   - `app.services.groq_tts` — **0.3 ms** (client created lazily on first request).
   - `app.routers.words` — **27.1 ms** (mostly Pydantic schema/router registration).
   - `app.routers.pronunciation` — **57.3 ms**, dominated by `app.services.scoring_service` (**54.2 ms**):
     - `phonemizer` (**42.3 ms**), which pulls in `joblib` (**30.9 ms**), `multiprocessing`, and `pydoc`.
     - `Levenshtein` (**11.7 ms**), which pulls in `rapidfuzz` (**10.9 ms**).
     - Combined **+6.0 MB RSS**.
   - `app.routers.spelling` — **2.6 ms**.
   - `app.routers.users` — **4.6 ms**.
   - `app.routers.audio` — **2.1 ms**.
   - Final `VmRSS` after `import app.main`: **96.5 MB**.
3. **Create FastAPI app & register middleware/routers** (`app/main.py:76-101`).
4. **Execute `lifespan(app)` startup** (`app/main.py:27-68`) — *Measured in mock mode (no creds/no word files): **0.4 ms**. In production with Firestore credentials, this blocks on network I/O:*
   - **[1/4] `init_firebase()`** (`app/main.py:40`): Parses `FIREBASE_CREDENTIALS_JSON` (or reads `FIREBASE_CREDENTIALS_PATH`), calls `firebase_admin.initialize_app(cred)` and `firestore.client()`.
   - **[2/4] `word_service.load_words()`** (`app/main.py:47`): Checks `data/words.json` (missing) → checks `wordnet_full.json` (missing) → calls `_load_words_from_firestore()`, which **synchronously streams all documents** from `words_easy`, `words_medium`, and `words_hard` (falling back to `words` if empty, then sample words if Firestore fails).
   - **[3/4] Groq STT env diagnostics** (`app/main.py:51-60`): Logs `os.getenv(...)` values (note: misses `.env` entries loaded only by `pydantic_settings`).
   - **[4/4] Groq TTS readiness check** (`app/main.py:62-64`): Checks `settings.GROQ_API_KEY`, `settings.GROQ_TTS_MODEL`, `settings.GROQ_TTS_VOICE`.
5. **Uvicorn begins serving requests** — Render's `healthCheckPath: /health` (`render.yaml:36`) can only succeed after Step 4 completes.
6. **First pronunciation request** — Triggers lazy initialization of `AsyncGroq`/`httpx.AsyncClient` and the first `phonemizer.phonemize()` call (**152.11 ms** measured first call; **0.22–0.34 ms** subsequent calls; **+4.6 MB RSS** → **101.1 MB** total).

---

## 3. Root Cause Analysis

### RC-1: Full Synchronous Firestore Collection Scans at Startup
- **File path:** `app/services/word_service.py` (called from `app/main.py:47`)
- **Function / section:** `WordService.load_words()` (L28–62), `WordService._load_words_from_firestore()` (L64–110)
- **Problem:** Neither `data/words.json` nor `wordnet_full.json` exists in the repo, parent directory, or Docker image. Consequently, `load_words()` always executes `_load_words_from_firestore()`, which calls `list(db.collection(collection_name).stream())` sequentially for `words_easy`, `words_medium`, and `words_hard` (plus `words` if empty).
- **Why it causes delays:** Every cold start blocks `lifespan` on 3 sequential network-bound full-collection scans over gRPC before Uvicorn marks the app healthy. Latency scales linearly with dataset size and document payload size.
- **Severity:** **Critical**
- **Evidence:**
  - Verified on disk: `data/words.json exists: False`, `wordnet_full.json exists: False`, no `wordnet*` in parent directory.
  - Code lines `app/services/word_service.py:76-84` iterate all documents synchronously with `.stream()` and materialize them into `loaded_words` and `by_diff`.
  - Git history (`29dc8bb`) confirms Firestore word loading was explicitly added as the production dataset path.
  - *Note:* Production Firestore latency was **not measured** directly because no `firebase-credentials.json` or `FIREBASE_CREDENTIALS_JSON` exists locally.

### RC-2: Unprojected Word Reads Pull `audio_base64` Payloads into Startup RAM
- **File path:** `app/routers/audio.py` (L72) and `app/services/word_service.py` (L78–84)
- **Function / section:** `get_or_generate_audio()` (`audio.py:72`) and `_load_words_from_firestore()` (`word_service.py:78-84`)
- **Problem:** `audio.py` caches synthesized MP3 audio as Base64 strings directly on the `words_{difficulty}/{word_id}` Firestore documents (`doc_ref.update({"audio_base64": base64_audio})`). `_load_words_from_firestore()` fetches full documents with no `.select(...)` field projection.
- **Why it causes delays:** As users play more words, Firestore word documents accumulate tens of kilobytes of Base64 audio each. On every subsequent restart, `_load_words_from_firestore()` downloads **all cached audio across the entire corpus** into memory and holds it permanently in `self.words` even though `word_service` never uses `audio_base64`. This causes progressively slower startups and threatens OOM on Render Starter (512 MB RAM).
- **Severity:** **Critical**
- **Evidence:**
  - `app/routers/audio.py:30-31, 72`: updates `words_{diff_lower}/{word_id}` with `{"audio_base64": base64_audio}`.
  - `app/services/word_service.py:78`: `db.collection(collection_name).stream()` has no `.select([...])` projection.
  - `app/services/word_service.py:146-155, 211-216`: `WordService` only ever reads `word`, `pos`, `difficulty`, `definitions`, `examples`, and `synonyms`.

### RC-3: Eager Top-Level `firebase_admin` and `firestore` Imports
- **File path:** `app/database.py` (L6–7), imported by `app/main.py` (L18)
- **Function / section:** Module-level imports
- **Problem:** Importing `firebase_admin` and `google.cloud.firestore` loads gRPC, Protobuf, `google.auth`, `requests`, and `cryptography` unconditionally before FastAPI can serve even `/` or `/health`.
- **Why it causes delays:** Adds **316.7 ms** (36.7% of `app.main` import time) and **+40.7 MB RSS** directly to process boot.
- **Severity:** **High**
- **Evidence (Measured):**
  - `python -X importtime`: `app.database` = **316.7 ms** (`firebase_admin.firestore` = **185.9 ms**, `google.cloud.firestore` = **152.2 ms**, `firebase_admin` = **130.4 ms**).
  - `/proc/self/status` `VmRSS`: jumped from **43.2 MB** to **83.9 MB** (**+40.7 MB**) immediately upon importing `firebase_admin` + `firestore`.

### RC-4: Synchronous Blocking Firestore Calls Inside `async def` Routes
- **File path:** `app/database.py` (L79–354), `app/routers/users.py` (L25–166), `app/routers/audio.py` (L14–98)
- **Function / section:** All route handlers in `users.py` and `audio.py`
- **Problem:** `firebase_admin.firestore.client()` is a synchronous gRPC client. Every route calling it is declared `async def`, which runs directly on Uvicorn's main event loop instead of FastAPI's worker threadpool.
- **Why it causes delays:** Any Firestore round trip freezes **all** concurrent requests (including `/health`, word lookups, and in-flight Groq API calls) until gRPC returns. In `audio.py:51-72`, `doc_ref.get()` and `doc_ref.update()` even execute synchronously *while holding an `asyncio.Lock`*. In `users.py:146-166`, `POST /user/log-session` chains 3 sequential blocking Firestore RPCs (`get` + `update` + `add`).
- **Severity:** **High**
- **Evidence:** Code inspection of `app/routers/users.py`, `app/routers/audio.py`, and `app/database.py`.

### RC-5: Duplicate `init_firebase()` Attempts When Initialization Fails
- **File path:** `app/database.py` (L20–74), `app/main.py` (L40, L47)
- **Function / section:** `init_firebase()` and `get_db()`
- **Problem:** If `init_firebase()` fails or finds no credentials, `_firebase_app` and `_db` remain `None`. There is no `_init_attempted` guard.
- **Why it causes delays:** Immediately after `[1/4] Initializing Firebase...` fails, `[2/4] Loading word dataset...` calls `get_db()` → `init_firebase()` a second time. Thereafter, **every** API call invoking `get_db()` retries credential parsing and `initialize_app()`.
- **Severity:** **Medium**
- **Evidence (Measured):** Running `lifespan(app)` locally printed the `"Warning: No Firebase credentials found"` banner **twice** during a single startup (once in `[1/4]`, once in `[2/4]`).

### RC-6: Eager `phonemizer` Import and First-Call Espeak Initialization
- **File path:** `app/services/scoring_service.py` (L6–8, L18–26, L43–50), imported by `app/routers/pronunciation.py` (L11)
- **Function / section:** Module-level imports, `ScoringService._get_backend()` (dead code), `ScoringService.text_to_phonemes()`
- **Problem:** `phonemizer` pulls in `joblib` (and transitively `multiprocessing` and `pydoc`) eagerly at import time. Additionally, `text_to_phonemes()` invokes `phonemize()` without reusing `_get_backend()` (which is never called anywhere), and runs synchronously inside `async def evaluate_pronunciation`.
- **Why it causes delays:** **42.3 ms** import overhead (`joblib` alone is **30.9 ms**), **+6.0 MB RSS** (with `Levenshtein`/`rapidfuzz`), and **152.11 ms** latency on the very first pronunciation evaluation.
- **Severity:** **Medium**
- **Evidence (Measured):**
  - `python -X importtime`: `app.services.scoring_service` = **54.2 ms**, `phonemizer` = **42.3 ms**, `joblib` = **30.9 ms**, `Levenshtein` = **11.7 ms**.
  - First `text_to_phonemes('pronunciation')` call: **152.11 ms** (`+4.6 MB RSS`); calls #2–#4: **0.34 ms**, **0.23 ms**, **0.22 ms**.
  - `calculate_spelling_score('pronounciation', 'pronunciation')`: **2.02 ms** (negligible).

### RC-7: Unbounded In-Memory Lock Dictionary & Duplicate `httpx.AsyncClient` Pools
- **File path:** `app/services/groq_tts.py` (L37–53) and `app/services/groq_client.py` (L25–35)
- **Function / section:** `GroqTTSService.get_lock_for_word()`, `get_async_groq_client()`
- **Problem:** `_flight_locks: Dict[str, asyncio.Lock]` inserts a new lock for every unique `difficulty:word_id` and never evicts it. Separately, `groq_client.py` and `groq_tts.py` each create and maintain their own `httpx.AsyncClient` connection pool (`max_connections=50`, `max_keepalive_connections=20` each).
- **Why it causes delays / resource waste:** Slow memory growth over long uptimes on Render Starter; doubled connection-pool and TLS-handshake overhead to `api.groq.com`.
- **Severity:** **Medium**
- **Evidence:** Code inspection of `app/services/groq_tts.py:37-53` and `app/services/groq_client.py:25-35`.

### RC-8: Bloated Dependencies, System Packages, and Environment Drift
- **File path:** `requirements.txt`, `Dockerfile` (L12–16), `app/main.py` (L20–21), `app/routers/spelling.py` (L66)
- **Problem:**
  - `requirements.txt` still installs unused legacy packages **`numpy==1.26.3`** and **`tqdm==4.66.1`**.
  - `Dockerfile` installs **`ffmpeg`** and **`libsndfile1`** even though `groq_stt.py` sends raw bytes directly in-memory to Groq; only `espeak-ng` is needed for `phonemizer`.
  - `app/main.py:20-21` imports unused `whisper_service` and `tts_service` (only `0.3 ms` each today, but misleading dead coupling).
  - `POST /spelling/tts` (`spelling.py:66`) still calls legacy `tts_service.get_audio_path()` instead of `groq_tts_service`, which fails on Render where `gTTS` is absent.
  - `app/main.py:53-56` logs `os.getenv(...)` instead of `settings.*`, causing misleading `GROQ_API_KEY_SET=False` diagnostics when configured via `.env`.
  - Version drift: `requirements.txt` pins 2024 releases (`fastapi==0.109.0`, `firebase-admin==6.4.0`, `pydantic==2.5.3`) while local `venv` runs Python `3.14.4` with much newer versions (`fastapi==0.165.0`, `firebase-admin==7.8.0`, `pydantic==2.14.4`).
- **Why it causes delays:** Larger Docker image size, slower Render build/pull/cold-start extraction times, and latent runtime bugs.
- **Severity:** **Low–Medium**
- **Evidence:** Direct inspection of `requirements.txt`, `Dockerfile`, `app/main.py`, `app/routers/spelling.py`, and `pip list`.

### RC-9: `/health` Endpoint Coupled to `word_service.get_word_count()`
- **File path:** `app/main.py` (L113–126) and `app/services/word_service.py` (L157–164)
- **Problem:** `/health` calls `word_service.get_word_count()`, which calls `self.load_words()` if `self._loaded` is `False`.
- **Why it matters:** If word loading is moved out of `lifespan` (e.g., to lazy loading or background loading), `/health` would immediately trigger the synchronous Firestore scan unless decoupled to read `len(self.words)` directly.
- **Severity:** **Low** (becomes **Critical** if lazy loading is added without changing `/health`).
- **Evidence:** `app/main.py:125` → `app/services/word_service.py:159-160`.

---

## 4. Performance Bottleneck Table

| Rank | Bottleneck | Location | Impact Type | Measured / Estimated | Severity |
|---|---|---|---|---|---|
| 1 | Full synchronous Firestore collection scans (`words_easy/medium/hard`) on startup | `word_service.py:64-110` | Startup & `/health` blocking | **Estimated: seconds to tens of seconds** (depends on corpus size & RTT; not measured locally — no creds) | **Critical** |
| 2 | Unprojected Firestore reads downloading cached `audio_base64` into RAM | `audio.py:72`, `word_service.py:78` | Growing startup time & OOM risk | **Estimated: grows linearly with cached TTS count** (tens of MB+ over time) | **Critical** |
| 3 | Eager `firebase_admin` + `google.cloud.firestore` import | `app/database.py:6-7` | Process boot time & RSS | **Measured: 316.7 ms**, **+40.7 MB RSS** | **High** |
| 4 | Synchronous Firestore gRPC calls inside `async def` routes (+ inside `asyncio.Lock`) | `database.py`, `users.py`, `audio.py` | Event-loop blocking / request latency | **Estimated: 50–300 ms+ per blocking RPC** stalling concurrent requests | **High** |
| 5 | `fastapi` + `pydantic` import overhead | `app/main.py:14` | Process boot time & RSS | **Measured: 327.3–357.5 ms**, **+34.0 MB RSS** (baseline framework cost) | **Medium** (fixed) |
| 6 | Duplicate `init_firebase()` calls on missing/failed creds | `database.py:20-74` | Repeated startup/request overhead | **Measured: 2× invocation** on local startup | **Medium** |
| 7 | Eager `phonemizer` (`joblib`) import + first-call espeak init | `scoring_service.py:6,43` | Boot time & 1st pronunciation call | **Measured: 42.3 ms import**, **152.11 ms 1st call** (`0.22–0.34 ms` after), **+10.6 MB RSS** total | **Medium** |
| 8 | Unbounded `_flight_locks` map & duplicate `httpx.AsyncClient` pools | `groq_tts.py`, `groq_client.py` | Long-run memory & TLS overhead | **Estimated: minor per word, unbounded over uptime** | **Medium** |
| 9 | Unused `numpy`, `tqdm`, `ffmpeg`, `libsndfile1` in image | `requirements.txt`, `Dockerfile` | Docker build/pull/cold-start size | **Estimated: ~100–200+ MB image bloat** | **Low–Medium** |
| 10 | Unused `whisper_service` / `tts_service` imports & `os.getenv` diagnostics | `app/main.py:20-21,53-56` | Dead coupling / misleading logs | **Measured: 0.6 ms total** | **Low** |

---

## 5. Recommended Optimisations

Evaluated specifically for Fluento on Render Starter (512 MB RAM, single container):

| Solution | Suitability | What It Solves & How It Works in Fluento | Est. Impact | Memory / Complexity / Drawbacks |
|---|---|---|---|---|
| **1. Decouple `audio_base64` from word docs (or add `.select(...)` projection)** | **Strongly Recommended** | Separate cached TTS into a dedicated `audio_cache/{difficulty}_{word_id}` collection (or add `.select(["word","pos","difficulty","definitions","examples","synonyms"])` in `_load_words_from_firestore()` immediately). | Prevents unbounded startup slowdown & OOM growth. | Lower RAM over time; low complexity (`.select()` is 1 line); separating collection is cleaner long term. |
| **2. Bundle compact `words.json` (or remove full-corpus startup scan)** | **Strongly Recommended** | Either commit/generate a lightweight word index JSON in the Docker image (no `audio_base64`, just metadata) *or* query Firestore by random `index` field (`upload_words_to_firestore.py:88` already stores `"index": i`!). | Cuts startup network I/O from **seconds–tens of seconds → <100 ms** (local JSON) or **0 ms** (on-demand indexed query). | Local JSON uses modest static RAM (~5–25 MB for typical WordNet subsets); eliminates startup Firestore outage dependency. |
| **3. Non-blocking Firestore access (`def` routes or `AsyncClient`)** | **Strongly Recommended** | Convert blocking route handlers in `users.py` and `audio.py` from `async def` to `def` (quick win using FastAPI threadpool), or migrate `database.py` to `google.cloud.firestore.AsyncClient` so `audio.py` doesn't block the event loop while holding `asyncio.Lock`. | Eliminates event-loop stalls across concurrent users and `/health`. | Neutral memory; `def` conversion is trivial (wait: `audio.py` mixes `await groq_tts_service...` so it needs `asyncio.to_thread()` or `AsyncClient`). |
| **4. Lazy loading of `firebase_admin` / `phonemizer` / `whisper`** | **Recommended (selective)** | Lazy-import `firebase_admin` inside `init_firebase()` and `phonemizer` inside `text_to_phonemes()`. Keep `word_service` fast via local JSON/background task. Guard `init_firebase()` with `_init_attempted = True`. Remove dead `whisper_service`/`tts_service` imports from `main.py`. | Saves **~360 ms** import time and **~46 MB** initial RSS before first DB/scoring call. | Shifts first-request cost to that request unless warmed; low complexity. |
| **5. FastAPI `lifespan` cleanup + background preloading** | **Recommended** | Keep `lifespan` fast so `/health` passes immediately. Fix `/health` so `word_service.get_word_count()` never triggers `load_words()`. If Firestore word loading remains, run it in a background task (`asyncio.create_task(asyncio.to_thread(...))`) and report readiness separately. | Unblocks Render health check and port binding immediately. | Requests arriving before background load finishes need graceful handling (503 or fallback query). |
| **6. Singleton & shared `httpx.AsyncClient` + bounded lock cleanup** | **Recommended** | Reuse `groq_client.py`'s `httpx.AsyncClient` inside `groq_tts.py`, and delete entries from `_flight_locks` when no waiters remain (reference-counted or `pop` in `finally`). | Eliminates duplicate connection pools and slow memory leak. | Slight RAM reduction; low complexity. |
| **7. `functools.lru_cache` for `text_to_phonemes()` & daily words** | **Recommended (minor)** | `@lru_cache(maxsize=2048)` on `text_to_phonemes()` avoids repeated espeak calls for common target words (daily words already have a date cache in `word_service.py`). | Shaves ~0.2–0.3 ms per repeat word (minor win). | Negligible RAM (<1 MB); trivial 1-line addition. |
| **8. Optimize Docker image & `requirements.txt`** | **Recommended** | Remove unused `numpy` and `tqdm` from `requirements.txt`; remove `ffmpeg` and `libsndfile1` from `Dockerfile` (verify no audio transcoding is needed — `groq_stt.py` uploads raw bytes). Pin Python version consistently between dev and prod. | Smaller container image, faster Render builds and cold container pulls. | Zero runtime RAM overhead; low risk after quick smoke test. |
| **9. Redis caching** | **Not Justified** | Adds paid infrastructure, network hops, and ops overhead. Fluento runs a single container on Render Starter; in-memory caching + Firestore `audio_cache` collection is sufficient. | Minimal vs. added latency/cost. | Reject for current scale. |
| **10. Splitting AI into microservices** | **Not Justified** | Local AI models (Whisper/Coqui) were *already* offloaded to Groq Cloud API. Splitting a ~100 MB FastAPI app into multiple services would add network latency and deployment cost with no benefit. | Negative (adds latency & cost). | Reject. |
| **11. Cron job / scheduled health checks** | **Conditionally useful (see §6)** | Does **not** optimize startup; only prevents idle spin-down on Render *Free* tier. | See §6. | Does not solve RC-1 through RC-9. |

---

## 6. Cron Job Feasibility

It is important to separate **cold-start prevention** from **actual startup optimization**:

- **What a cron job / ping *does*:** Periodically hitting `GET /health` every 10–14 minutes prevents Render's **Free tier** from spinning down the container after 15 minutes of inactivity.
- **What a cron job *does NOT* do:** It does **nothing** to speed up actual process startup, deploys, container restarts, crashes, scaling events, or memory growth from `audio_base64`.
- **Render plan reality check:** `render.yaml:8` already sets `plan: starter`, which is an **always-on** paid Render instance (it does not sleep due to inactivity). Therefore, **a keep-alive cron job is unnecessary on the current `render.yaml` configuration.**
- **Bottom line:** Fix the actual startup bottlenecks (RC-1, RC-2, RC-3, RC-4) first. Only consider an external uptime ping if you intentionally downgrade to Render's Free tier.

---

## 7. Proposed Optimised Architecture

```text
Client (Vercel Frontend)
   │
   ▼
FastAPI (Uvicorn, 1 worker, Render Starter 512 MB)
   ├── / & /health ────────► Instant O(1) readiness response (never triggers DB/dataset load)
   ├── /word/* ────────────► Pre-packaged compact words.json (no audio_base64)
   │                          OR indexed Firestore query (no full-collection scan)
   ├── /pronunciation/* ───► Shared httpx.AsyncClient ─► Groq STT API (whisper-large-v3-turbo)
   │                          └─► Lazy-initialized ScoringService + lru_cache(phonemes)
   ├── /spelling/* ────────► Levenshtein scoring (in-memory)
   │                          └─► Groq TTS via shared client (fix POST /spelling/tts)
   ├── /api/audio/* ───────► Separate Firestore collection: audio_cache/{diff}_{word_id}
   │                          └─► AsyncClient / asyncio.to_thread + self-cleaning flight locks
   └── /user/* ────────────► Lazy-initialized Firestore AsyncClient (or asyncio.to_thread)
                              └─► Single-attempt _init_attempted guard
```

Key architectural principles:
- **Fast, predictable boot:** Zero full-collection Firestore scans in `lifespan`.
- **Bounded memory:** `audio_base64` never resides inside the in-memory word corpus.
- **Non-blocking event loop:** All Firestore I/O runs via `AsyncClient` or `asyncio.to_thread()`.
- **Single cloud HTTP pool:** `groq_client` and `groq_tts` share one `httpx.AsyncClient`.

---

## 8. Implementation Roadmap

### Phase 1: Quick Wins (Low risk, minimal code change)
1. Add `.select(["word", "pos", "difficulty", "definitions", "examples", "synonyms"])` in `word_service._load_words_from_firestore()` to immediately stop downloading `audio_base64` on startup.
2. Add `_init_attempted` guard in `app/database.py` so `init_firebase()` never retries repeatedly on failure.
3. Decouple `/health` from `word_service.load_words()` (read `len(word_service.words)` directly).
4. Remove unused `whisper_service` / `tts_service` imports from `app/main.py`, fix `os.getenv(...)` diagnostics to read `settings.*`, and route `POST /spelling/tts` to `groq_tts_service`.
5. Remove unused `numpy` and `tqdm` from `requirements.txt`, and drop `ffmpeg` / `libsndfile1` from `Dockerfile` (after verifying no local transcoding is needed).

### Phase 2: Core Performance Improvements
1. Eliminate full-collection Firestore scans on startup by either bundling a compact `words.json` in the image or querying random words by the existing Firestore `index` field.
2. Make Firestore operations non-blocking (`asyncio.to_thread()` or `google.cloud.firestore.AsyncClient`) across `users.py` and `audio.py` (especially inside `audio.py`'s `asyncio.Lock`).
3. Lazy-import `firebase_admin` inside `init_firebase()` and `phonemizer` inside `text_to_phonemes()` (remove unused `_get_backend()`). Add `@lru_cache(maxsize=2048)` to `text_to_phonemes()`.
4. Share a single `httpx.AsyncClient` between `groq_client.py` and `groq_tts.py`, and evict unused entries from `_flight_locks`.

### Phase 3: Architectural Improvements
1. Move cached TTS audio out of `words_{difficulty}/{word_id}` into a dedicated `audio_cache` collection (or object storage/CDN if audio volume grows significantly).
2. Align Python version and pinned dependency versions between local development (`3.14.4`) and `Dockerfile` (`3.11-slim-bookworm`) so profiling and production behavior match.
3. Consider adding structured startup timing logs (`time.perf_counter()`) inside `lifespan` to measure real Render cold-start durations before and after each phase.

---

## 9. Expected Results

All **measured** figures come from local profiling on Python `3.14.4` in mock mode (no Firestore credentials, no word JSON). Production **estimates** are clearly labeled.

| Metric | Current (Measured Local) | Current (Est. Production) | Target After Phases 1–2 (Estimated) |
|---|---|---|---|
| Bare Python + `import app.main` | **1,099.6 ms** median | ~1.2–2.0 s (Render CPU) | **~500–700 ms** (with lazy Firebase + phonemizer) |
| `lifespan` startup (Firestore word load) | **0.4 ms** (mock mode only) | **Seconds to tens of seconds** (full scan of 3 collections + `audio_base64`) | **<100 ms** (local compact JSON) or **0 ms** (on-demand indexed query) |
| Peak RSS after startup | **96.5 MB** (no words loaded) | **150–400+ MB** (grows with cached `audio_base64`) | **~60–120 MB flat** (bounded; no audio in RAM) |
| First pronunciation `phonemize()` call | **152.11 ms** (subsequent: **0.22–0.34 ms**) | ~150–300 ms | ~150–300 ms first call, **<0.05 ms** cached repeat words |
| Event-loop stalls under concurrent users | N/A (single-call test) | **50–300 ms+ per Firestore RPC** | **~0 ms** (non-blocking I/O) |
| Docker image size | Not built locally | Larger due to `ffmpeg`, `libsndfile1`, `numpy`, `tqdm` | **~100–200 MB smaller** |

---

## Top 5 Most Important Changes to Implement First

1. **Add Firestore field projection (`.select(...)`) in `word_service._load_words_from_firestore()`** to immediately stop downloading cached `audio_base64` payloads on startup (and plan moving audio to a separate `audio_cache` collection in Phase 3).
2. **Eliminate the full-collection Firestore scan during `lifespan` startup** by bundling a compact `data/words.json` or querying words on demand using the existing `index` field.
3. **Stop blocking the FastAPI event loop with synchronous Firestore calls** in `users.py` and `audio.py` (using `asyncio.to_thread()` or `AsyncClient`), especially inside `audio.py`'s `asyncio.Lock`.
4. **Guard `init_firebase()` with `_init_attempted` and decouple `/health` from `word_service.load_words()`**, while fixing `POST /spelling/tts` and `os.getenv` diagnostics in `app/main.py`.
5. **Clean up Docker/dependency bloat and share one `httpx.AsyncClient`** (remove `numpy`, `tqdm`, `ffmpeg`, `libsndfile1`; remove dead `whisper_service`/`tts_service` imports in `app/main.py`; evict unused locks in `groq_tts.py`).
