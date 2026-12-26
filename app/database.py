"""
Firestore database integration for LinguaAI.
Handles connection and provides helper functions for user data.
"""

import json
import os
from datetime import datetime, timezone
from typing import Optional

from app.config import settings


# Lazy singleton Firebase Admin SDK state
_firebase_app = None
_db = None
_init_attempted = False


def has_firebase_credentials() -> bool:
    """Return True if inline JSON credentials or a credentials file exist."""
    return bool(os.getenv("FIREBASE_CREDENTIALS_JSON")) or os.path.exists(
        settings.FIREBASE_CREDENTIALS_PATH
    )


def init_firebase():
    """Initialize Firebase Admin SDK once (lazy imports, guarded against retries)."""
    global _firebase_app, _db, _init_attempted

    if _firebase_app is not None and _db is not None:
        return _db
    if _init_attempted:
        return _db

    _init_attempted = True

    if not has_firebase_credentials():
        print("Warning: No Firebase credentials found")
        print("Set FIREBASE_CREDENTIALS_JSON env var or provide firebase-credentials.json file")
        print("Running in mock mode - no data will be persisted")
        return None

    import firebase_admin
    from firebase_admin import credentials, firestore

    # Reuse existing default app if already initialized elsewhere
    if firebase_admin._apps:
        _firebase_app = firebase_admin.get_app()
        _db = firestore.client()
        return _db

    cred = None

    # Option 1: Inline JSON credentials (preferred for cloud deployments)
    cred_json = os.getenv("FIREBASE_CREDENTIALS_JSON")
    if cred_json:
        try:
            cred_dict = json.loads(cred_json)
            cred = credentials.Certificate(cred_dict)
            print("Using inline Firebase credentials from environment variable")
        except Exception as e:
            print(f"Warning: Could not parse FIREBASE_CREDENTIALS_JSON: {e}")

    # Option 2: Credentials file path
    if cred is None:
        cred_path = settings.FIREBASE_CREDENTIALS_PATH
        if os.path.exists(cred_path):
            try:
                cred = credentials.Certificate(cred_path)
                print(f"Using Firebase credentials from file: {cred_path}")
            except Exception as e:
                print(f"Warning: Could not load credentials file: {e}")

    if cred is None:
        print("Warning: No valid Firebase credentials found")
        print("Running in mock mode - no data will be persisted")
        return None

    try:
        _firebase_app = firebase_admin.initialize_app(cred)
        _db = firestore.client()
        print("Firebase initialized successfully")
        return _db
    except Exception as e:
        print(f"Warning: Could not initialize Firebase: {e}")
        print("Running in mock mode - no data will be persisted")
        return None


def get_db():
    """Get Firestore database client, initializing at most once."""
    global _db
    if _db is None and not _init_attempted:
        init_firebase()
    return _db


# ============== User Operations ==============

def get_user(firebase_uid: str) -> Optional[dict]:
    """Get user by Firebase UID."""
    db = get_db()
    if db is None:
        return None
    
    doc = db.collection("users").document(firebase_uid).get()
    if doc.exists:
        return {"id": doc.id, **doc.to_dict()}
    return None


def create_user(firebase_uid: str, email: str, display_name: str = None) -> dict:
    """Create a new user with initial stats."""
    db = get_db()
    if db is None:
        return {"id": firebase_uid, "email": email, "display_name": display_name}
    
    now = datetime.now(timezone.utc)
    
    user_data = {
        "email": email,
        "display_name": display_name or email.split("@")[0],
        "created_at": now,
        "updated_at": now,
        "stats": {
            "total_xp": 0,
            "level": 1,
            "streak": 0,
            "last_practice_date": None,
            "pronunciation_sessions": 0,
            "spelling_sessions": 0,
            "best_pronunciation_score": 0,
            "best_spelling_score": 0,
        },
        "badges": [],
    }
    
    db.collection("users").document(firebase_uid).set(user_data)
    return {"id": firebase_uid, **user_data}


def get_or_create_user(firebase_uid: str, email: str, display_name: str = None) -> dict:
    """Get existing user or create new one."""
    user = get_user(firebase_uid)
    if user:
        return user
    return create_user(firebase_uid, email, display_name)


def update_user_stats(
    firebase_uid: str,
    xp_earned: int,
    mode: str,
    word: Optional[str] = None,
    difficulty: Optional[str] = None,
    attempt_id: Optional[str] = None
) -> dict:
    """
    Update user stats after a practice session.
    Enforces product constraints:
    - Daily streak requires >= 10 distinct words practiced combined across modes.
    - Repeating the same word does not increase distinct-word count.
    - Attempt idempotency: duplicate attempt_id does not award XP or increment counts twice.
    - Level formula: floor(total_xp / 500) + 1.
    """
    db = get_db()
    if db is None:
        return {"error": "Database not available"}
    
    user_ref = db.collection("users").document(firebase_uid)
    user_doc = user_ref.get()
    
    if not user_doc.exists:
        return {"error": "User not found"}
    
    user_data = user_doc.to_dict()
    stats = user_data.get("stats", {})
    processed_attempts = user_data.get("processed_attempts", [])
    
    # 1. Idempotency Check
    if attempt_id and attempt_id in processed_attempts:
        return {
            "total_xp": stats.get("total_xp", 0),
            "level": stats.get("level", 1),
            "streak": stats.get("streak", 0),
            "badges": user_data.get("badges", []),
            "xp_earned": 0,
            "distinct_words_today": len(stats.get("today_distinct_words", [])),
            "message": "Attempt already processed"
        }
    
    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    
    # 2. Daily Distinct Words Tracking
    last_practice_date_str = stats.get("last_practice_date_str")
    today_distinct_words = stats.get("today_distinct_words", [])
    
    # Reset today's distinct words if this is a new calendar day
    if last_practice_date_str != today_str:
        today_distinct_words = []
    
    word_normalized = word.lower().strip() if word else None
    is_new_word_today = False
    if word_normalized and word_normalized not in today_distinct_words:
        today_distinct_words.append(word_normalized)
        is_new_word_today = True

    # 3. Calculate XP to award based on difficulty or explicit amount
    # If difficulty is provided (Easy: 10, Medium: 20, Hard: 30)
    actual_xp = xp_earned
    if difficulty:
        diff_lower = difficulty.lower()
        if diff_lower == "easy":
            actual_xp = 10
        elif diff_lower == "medium":
            actual_xp = 20
        elif diff_lower == "hard":
            actual_xp = 30
    
    new_total_xp = stats.get("total_xp", 0) + actual_xp
    new_level = (new_total_xp // 500) + 1
    
    # 4. Streak Calculation
    # A day qualifies for streak only when >= 10 distinct words have been completed
    current_streak = stats.get("streak", 0)
    streak_qualified_today = stats.get("streak_qualified_today", False)
    
    # Check if this new attempt crosses the 10 distinct words threshold
    qualifies_now = len(today_distinct_words) >= 10
    
    if last_practice_date_str != today_str:
        # It's a new day: check consecutive day progression
        streak_qualified_today = False
        if last_practice_date_str:
            try:
                last_date = datetime.strptime(last_practice_date_str, "%Y-%m-%d").date()
                days_diff = (now.date() - last_date).days
                if days_diff > 1:
                    current_streak = 0  # Streak broken
            except Exception:
                pass
    
    if qualifies_now and not streak_qualified_today:
        current_streak += 1
        streak_qualified_today = True
    
    # 5. Session and aggregate counts
    if mode == "pronunciation":
        stats["pronunciation_sessions"] = stats.get("pronunciation_sessions", 0) + 1
    elif mode == "spelling":
        stats["spelling_sessions"] = stats.get("spelling_sessions", 0) + 1
    
    stats["total_xp"] = new_total_xp
    stats["level"] = new_level
    stats["streak"] = current_streak
    stats["last_practice_date"] = now
    stats["last_practice_date_str"] = today_str
    stats["today_distinct_words"] = today_distinct_words
    stats["streak_qualified_today"] = streak_qualified_today
    
    # Track attempt ID for idempotency (capped at last 500)
    if attempt_id:
        processed_attempts.append(attempt_id)
        if len(processed_attempts) > 500:
            processed_attempts = processed_attempts[-500:]
    
    # 6. Check for new badges
    badges = user_data.get("badges", [])
    new_badges = check_for_badges(stats, badges)
    
    user_ref.update({
        "stats": stats,
        "badges": new_badges,
        "processed_attempts": processed_attempts,
        "updated_at": now,
    })
    
    return {
        "total_xp": new_total_xp,
        "level": new_level,
        "streak": current_streak,
        "badges": new_badges,
        "xp_earned": actual_xp,
        "distinct_words_today": len(today_distinct_words),
    }


def update_best_score(firebase_uid: str, mode: str, score: int):
    """Update best score if new score is higher."""
    db = get_db()
    if db is None:
        return
    
    user_ref = db.collection("users").document(firebase_uid)
    user_doc = user_ref.get()
    
    if not user_doc.exists:
        return
    
    user_data = user_doc.to_dict()
    stats = user_data.get("stats", {})
    
    field = f"best_{mode}_score"
    current_best = stats.get(field, 0)
    
    if score > current_best:
        stats[field] = score
        user_ref.update({"stats": stats})


def check_for_badges(stats: dict, current_badges: list) -> list:
    """Check if user has earned any new badges."""
    badges = current_badges.copy()
    
    total_sessions = stats.get("pronunciation_sessions", 0) + stats.get("spelling_sessions", 0)
    
    badge_conditions = [
        # Immediate/Beginner badges
        ("first_session", total_sessions >= 1, "🎯 First Session", "Completed your first practice!"),
        ("getting_started", stats.get("total_xp", 0) >= 10, "🚀 Getting Started", "Earned 10 XP"),
        ("first_steps", stats.get("total_xp", 0) >= 100, "👣 First Steps", "Earned 100 XP"),
        ("xp_500", stats.get("total_xp", 0) >= 500, "⭐ XP Hunter", "Earned 500 XP"),
        
        # Session badges
        ("five_sessions", total_sessions >= 5, "🎮 Dedicated", "Completed 5 sessions"),
        ("ten_sessions", total_sessions >= 10, "🔥 On Fire", "Completed 10 sessions"),
        ("century", total_sessions >= 100, "💯 Century", "Completed 100 sessions"),
        
        # Streak badges
        ("streak_3", stats.get("streak", 0) >= 3, "📅 3 Day Streak", "3 day practice streak"),
        ("streak_week", stats.get("streak", 0) >= 7, "🗓️ Week Warrior", "7 day streak"),
        ("streak_month", stats.get("streak", 0) >= 30, "📆 Monthly Master", "30 day streak"),
        
        # Level badges
        ("level_2", stats.get("level", 1) >= 2, "🌱 Level 2", "Reached level 2"),
        ("level_5", stats.get("level", 1) >= 5, "🌟 Rising Star", "Reached level 5"),
        ("level_10", stats.get("level", 1) >= 10, "👑 Expert", "Reached level 10"),
        
        # Mode-specific badges
        ("pronunciation_first", stats.get("pronunciation_sessions", 0) >= 1, "🎤 Voice Activated", "First pronunciation practice"),
        ("spelling_first", stats.get("spelling_sessions", 0) >= 1, "📝 Wordsmith", "First spelling practice"),
        ("perfect_pronunciation", stats.get("best_pronunciation_score", 0) >= 100, "🏆 Perfect Pronunciation", "100% pronunciation score"),
        ("perfect_spelling", stats.get("best_spelling_score", 0) >= 100, "🏅 Spelling Bee", "100% spelling score"),
    ]
    
    for badge_id, condition, name, description in badge_conditions:
        if condition and badge_id not in [b.get("id") for b in badges]:
            badges.append({
                "id": badge_id,
                "name": name,
                "description": description,
                "earned_at": datetime.now(timezone.utc),
            })
    
    return badges


# ============== Practice Session Logging ==============

def log_practice_session(firebase_uid: str, mode: str, word: str, score: int, details: dict = None):
    """Log a practice session for analytics."""
    db = get_db()
    if db is None:
        return
    
    session_data = {
        "user_id": firebase_uid,
        "mode": mode,
        "word": word,
        "score": score,
        "details": details or {},
        "created_at": datetime.now(timezone.utc),
    }
    
    db.collection("practice_sessions").add(session_data)
