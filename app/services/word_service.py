"""
Word service for on-demand indexed Firestore retrieval and optional local JSON loading.

Eliminates full Firestore collection scans by reading counts from
`metadata/word_counts` (cached) and fetching individual documents using their
per-collection `index` field with `where("index", "==", idx)` + `limit(1)`.
"""

import json
import random
import threading
import time
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional

from app.config import settings

# Only project word metadata fields so cached audio_base64 blobs are never downloaded
WORD_METADATA_FIELDS = ("word", "pos", "difficulty", "definitions", "examples", "synonyms")
DIFFICULTIES = ("easy", "medium", "hard")
WORD_COUNTS_CACHE_TTL_SECONDS = 3600.0
MAX_INDEX_RETRIES = 5


class WordServiceError(Exception):
    """Raised when Firestore word retrieval fails (e.g., quota exhausted or unavailable)."""

    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class WordService:
    """Service for managing word metadata without full Firestore collection scans."""

    def __init__(
        self,
        max_retries: int = MAX_INDEX_RETRIES,
        counts_ttl_seconds: float = WORD_COUNTS_CACHE_TTL_SECONDS,
    ):
        # Local JSON dataset cache (populated only when an explicit local file exists
        # or in offline mock mode when no Firebase credentials are configured).
        self.words: List[dict] = []
        self.words_by_difficulty: Dict[str, List[dict]] = {d: [] for d in DIFFICULTIES}
        self._loaded = False
        self._load_lock = threading.Lock()

        # Cached metadata/word_counts document from Firestore
        self._counts_cache: Optional[Dict[str, int]] = None
        self._counts_cached_at: float = 0.0
        self._counts_lock = threading.Lock()

        # Daily word cache: {"date": date_obj, "words": [...]}
        self._daily_cache: dict = {"date": None, "words": []}
        self._max_retries = max_retries
        self._counts_ttl_seconds = counts_ttl_seconds

    def _find_local_words_file(self, words_file: Optional[Path] = None) -> Optional[Path]:
        """Return the first existing local JSON dataset path, or None."""
        candidates = (
            [words_file]
            if words_file is not None
            else [
                settings.DATA_DIR / "words.json",
                settings.BASE_DIR / "wordnet_full.json",
            ]
        )
        for path in candidates:
            if path is not None and path.exists():
                return path
        return None

    def try_load_local_words(self, words_file: Optional[Path] = None) -> bool:
        """Load only from a local JSON file if present (never accesses Firestore on startup)."""
        if self._loaded:
            return True
        local_path = self._find_local_words_file(words_file)
        if local_path is None:
            print("No local word JSON found; using indexed on-demand Firestore word lookup")
            return False
        self.load_words(words_file=local_path)
        return self._loaded

    def _index_words(self, words: List[dict]) -> None:
        """Populate in-memory words and difficulty buckets from a local dataset."""
        by_diff: Dict[str, List[dict]] = {d: [] for d in DIFFICULTIES}
        for word in words:
            difficulty = word.get("difficulty", "Medium").lower()
            if difficulty in by_diff:
                by_diff[difficulty].append(word)
        self.words = words
        self.words_by_difficulty = by_diff

    def load_words(self, words_file: Optional[Path] = None) -> None:
        """
        Load words from an explicit local JSON file if present.
        Never performs a full Firestore collection scan.
        """
        if self._loaded:
            return

        with self._load_lock:
            if self._loaded:
                return

            local_path = self._find_local_words_file(words_file)
            if local_path is not None:
                with open(local_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                self._index_words(loaded)
                print(f"Loaded {len(self.words)} words from {local_path}:")
                for diff, words in self.words_by_difficulty.items():
                    print(f"  {diff}: {len(words)} words")
                self._loaded = True
                return

            # Offline fallback ONLY when Firebase credentials are not configured
            from app.database import get_db

            if get_db() is None:
                print("Warning: Local word dataset not found and Firebase unavailable; using sample words")
                self._create_sample_words()
                self._loaded = True

    def _create_sample_words(self) -> None:
        """Create sample words for offline local dev/testing when no DB or JSON exists."""
        sample_words = [
            {"word": "cat", "pos": "n", "difficulty": "Easy", "definitions": ["a small domesticated carnivorous mammal"], "examples": ["The cat sat on the mat"], "synonyms": ["feline", "kitty"]},
            {"word": "dog", "pos": "n", "difficulty": "Easy", "definitions": ["a domesticated carnivorous mammal"], "examples": ["The dog barked loudly"], "synonyms": ["canine", "hound"]},
            {"word": "happy", "pos": "a", "difficulty": "Easy", "definitions": ["feeling or showing pleasure"], "examples": ["She was happy to see him"], "synonyms": ["joyful", "cheerful"]},
            {"word": "beautiful", "pos": "a", "difficulty": "Medium", "definitions": ["pleasing the senses or mind aesthetically"], "examples": ["A beautiful sunset"], "synonyms": ["gorgeous", "stunning"]},
            {"word": "eloquent", "pos": "a", "difficulty": "Hard", "definitions": ["fluent or persuasive in speaking or writing"], "examples": ["An eloquent speaker"], "synonyms": ["articulate", "expressive"]},
            {"word": "ephemeral", "pos": "a", "difficulty": "Hard", "definitions": ["lasting for a very short time"], "examples": ["Ephemeral pleasures"], "synonyms": ["transient", "fleeting"]},
            {"word": "ubiquitous", "pos": "a", "difficulty": "Hard", "definitions": ["present, appearing, or found everywhere"], "examples": ["Smartphones are now ubiquitous"], "synonyms": ["omnipresent", "pervasive"]},
            {"word": "run", "pos": "v", "difficulty": "Easy", "definitions": ["move at a speed faster than a walk"], "examples": ["He ran to catch the bus"], "synonyms": ["sprint", "dash"]},
            {"word": "comprehend", "pos": "v", "difficulty": "Medium", "definitions": ["grasp mentally; understand"], "examples": ["I cannot comprehend his motives"], "synonyms": ["understand", "grasp"]},
            {"word": "ameliorate", "pos": "v", "difficulty": "Hard", "definitions": ["make something bad or unsatisfactory better"], "examples": ["Steps to ameliorate the situation"], "synonyms": ["improve", "enhance"]},
        ]
        self._index_words(sample_words)

    def _get_firestore_counts(self, force_refresh: bool = False) -> Dict[str, int]:
        """Read and cache `metadata/word_counts` (1 Firestore read per TTL window)."""
        now = time.monotonic()
        with self._counts_lock:
            if (
                not force_refresh
                and self._counts_cache is not None
                and (now - self._counts_cached_at) < self._counts_ttl_seconds
            ):
                return self._counts_cache

            from app.database import get_db

            db = get_db()
            if db is None:
                raise WordServiceError("Firestore client is unavailable", status_code=503)

            try:
                doc = db.collection("metadata").document("word_counts").get()
            except Exception as exc:
                raise WordServiceError(
                    f"Failed to read word counts from Firestore: {exc}",
                    status_code=503,
                ) from exc

            if not doc.exists:
                raise WordServiceError(
                    "Firestore metadata/word_counts document not found",
                    status_code=503,
                )

            data = doc.to_dict() or {}
            counts = {
                "easy": max(0, int(data.get("easy", 0))),
                "medium": max(0, int(data.get("medium", 0))),
                "hard": max(0, int(data.get("hard", 0))),
            }
            counts["total"] = max(0, int(data.get("total", sum(counts.values()))))

            self._counts_cache = counts
            self._counts_cached_at = now
            return counts

    def _fetch_word_by_index(self, difficulty: str, index: int) -> Optional[dict]:
        """
        Fetch a single word metadata document from `words_{difficulty}` by its `index` field.
        Never scans the entire collection and excludes `audio_base64`.
        """
        from app.database import get_db

        db = get_db()
        if db is None:
            raise WordServiceError("Firestore client is unavailable", status_code=503)

        collection_name = f"words_{difficulty}"
        try:
            query = (
                db.collection(collection_name)
                .where("index", "==", index)
                .select(list(WORD_METADATA_FIELDS))
                .limit(1)
            )
            docs = list(query.stream())
        except Exception as exc:
            raise WordServiceError(
                f"Failed to query '{collection_name}' for index {index}: {exc}",
                status_code=503,
            ) from exc

        if not docs:
            return None
        return docs[0].to_dict() or None

    def _fetch_random_indexed_word(
        self,
        difficulty: str,
        rng: Optional[random.Random] = None,
        exclude_words: Optional[set] = None,
    ) -> Optional[dict]:
        """Select a random word from `words_{difficulty}` using bounded index retries."""
        counts = self._get_firestore_counts()
        count = counts.get(difficulty, 0)
        if count <= 0:
            return None

        generator = rng or random
        tried_indices: set = set()
        attempts = min(self._max_retries, count)

        for _ in range(attempts):
            idx = generator.randint(0, count - 1)
            if idx in tried_indices:
                # Pick next untried index deterministically to avoid wasting retries
                remaining = [i for i in range(max(0, idx - 5), min(count, idx + 6)) if i not in tried_indices]
                if not remaining:
                    continue
                idx = generator.choice(remaining)
            tried_indices.add(idx)

            word_data = self._fetch_word_by_index(difficulty, idx)
            if not word_data:
                continue

            word_text = word_data.get("word", "")
            if exclude_words and word_text in exclude_words:
                continue

            return word_data

        return None

    @staticmethod
    def _format_word(word_data: dict) -> dict:
        """Format a raw word document into the WordResponse schema dict."""
        definitions = word_data.get("definitions", [])
        return {
            "word": word_data.get("word", ""),
            "pos": word_data.get("pos", ""),
            "difficulty": word_data.get("difficulty", "Medium"),
            "definition": definitions[0] if definitions else "",
            "examples": word_data.get("examples", []),
            "synonyms": word_data.get("synonyms", []),
        }

    def get_random_word(self, difficulty: str = None, mode: str = "pronunciation") -> Optional[dict]:
        """Get a random word, optionally filtered by difficulty."""
        # Prefer explicit local JSON dataset (or offline sample fallback) if already loaded
        if self._loaded:
            if difficulty:
                diff_lower = difficulty.lower()
                words = self.words_by_difficulty.get(diff_lower, [])
                if not words:
                    words = self.words
            else:
                words = self.words
            if not words:
                return None
            return self._format_word(random.choice(words))

        # Check if we should use offline sample words (no Firebase creds configured)
        from app.database import get_db

        if get_db() is None:
            self.load_words()
            if not self.words:
                return None
            return self.get_random_word(difficulty=difficulty, mode=mode)

        # Production path: 1 indexed read per attempt (0 full-collection scans)
        if difficulty:
            diff_lower = difficulty.lower()
            if diff_lower not in DIFFICULTIES:
                return None
            word_data = self._fetch_random_indexed_word(diff_lower)
        else:
            counts = self._get_firestore_counts()
            available = [d for d in DIFFICULTIES if counts.get(d, 0) > 0]
            if not available:
                return None
            diff_lower = random.choice(available)
            word_data = self._fetch_random_indexed_word(diff_lower)

        if not word_data:
            return None
        return self._format_word(word_data)

    def get_loaded_word_count(self) -> int:
        """Return cached/loaded word count without performing any Firestore or disk I/O."""
        if self._loaded:
            return len(self.words)
        if self._counts_cache is not None:
            return self._counts_cache.get("total", 0)
        return 0

    def get_word_count(self, difficulty: str = None) -> int:
        """Get the word count from local dataset or cached `metadata/word_counts`."""
        if self._loaded:
            if difficulty:
                return len(self.words_by_difficulty.get(difficulty.lower(), []))
            return len(self.words)

        from app.database import get_db

        if get_db() is None:
            self.load_words()
            return self.get_word_count(difficulty=difficulty)

        counts = self._get_firestore_counts()
        if difficulty:
            return counts.get(difficulty.lower(), 0)
        return counts.get("total", 0)

    def get_daily_words(self) -> List[dict]:
        """
        Get the 5 words of the day (2 easy, 2 medium, 1 hard).
        Same words are returned for the entire day (cached in memory).
        """
        today = date.today()
        if self._daily_cache["date"] == today and self._daily_cache["words"]:
            return self._daily_cache["words"]

        rng = random.Random(today.toordinal())
        daily_words: List[dict] = []

        if self._loaded:
            for diff, qty in (("easy", 2), ("medium", 2), ("hard", 1)):
                pool = self.words_by_difficulty.get(diff, [])
                if len(pool) >= qty:
                    daily_words.extend(rng.sample(pool, qty))
                else:
                    daily_words.extend(pool[:qty])
        else:
            from app.database import get_db

            if get_db() is None:
                self.load_words()
                return self.get_daily_words()

            seen: set = set()
            for diff, qty in (("easy", 2), ("medium", 2), ("hard", 1)):
                for _ in range(qty):
                    word_data = self._fetch_random_indexed_word(diff, rng=rng, exclude_words=seen)
                    if word_data:
                        seen.add(word_data.get("word", ""))
                        daily_words.append(word_data)

        formatted_words = [
            {
                "word": word_data.get("word", ""),
                "meaning": word_data.get("definitions", [""])[0] if word_data.get("definitions") else "",
                "difficulty": word_data.get("difficulty", "Medium"),
            }
            for word_data in daily_words
        ]

        if formatted_words:
            self._daily_cache = {"date": today, "words": formatted_words}

        return formatted_words


# Singleton instance
word_service = WordService()
