"""
Unit tests for gamification, progress tracking, streaks, and idempotency.
"""

import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from app.database import update_user_stats, check_for_badges


def create_mock_user_doc(stats=None, badges=None, processed_attempts=None):
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "stats": stats or {
            "total_xp": 100,
            "level": 1,
            "streak": 0,
            "pronunciation_sessions": 2,
            "spelling_sessions": 1,
            "today_distinct_words": [],
            "last_practice_date_str": None,
            "streak_qualified_today": False
        },
        "badges": badges or [],
        "processed_attempts": processed_attempts or []
    }
    return mock_doc


def test_idempotent_attempt_submission():
    """Verify that submitting the same attempt_id does not award duplicate XP."""
    mock_db = MagicMock()
    mock_doc_ref = MagicMock()
    mock_doc = create_mock_user_doc(
        stats={"total_xp": 250, "level": 1, "streak": 2, "today_distinct_words": ["cat"]},
        processed_attempts=["attempt_xyz_123"]
    )
    mock_doc_ref.get.return_value = mock_doc
    mock_db.collection.return_value.document.return_value = mock_doc_ref

    with patch("app.database.get_db", return_value=mock_db):
        res = update_user_stats(
            firebase_uid="user123",
            xp_earned=20,
            mode="spelling",
            attempt_id="attempt_xyz_123"
        )

        assert res["xp_earned"] == 0
        assert res["total_xp"] == 250
        assert res["message"] == "Attempt already processed"
        mock_doc_ref.update.assert_not_called()


def test_streak_requires_10_distinct_words():
    """Verify that streak increments only after 10 distinct words are practiced."""
    mock_db = MagicMock()
    mock_doc_ref = MagicMock()
    
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # User has practiced 9 distinct words today
    initial_words = [f"word_{i}" for i in range(9)]
    mock_doc = create_mock_user_doc(
        stats={
            "total_xp": 200,
            "level": 1,
            "streak": 1,
            "today_distinct_words": initial_words,
            "last_practice_date_str": now_str,
            "streak_qualified_today": False
        }
    )
    mock_doc_ref.get.return_value = mock_doc
    mock_db.collection.return_value.document.return_value = mock_doc_ref

    with patch("app.database.get_db", return_value=mock_db):
        # 1. Practicing a repeated word should NOT qualify the streak (still 9 words)
        res_repeat = update_user_stats(
            firebase_uid="user123",
            xp_earned=10,
            mode="spelling",
            word="word_0"
        )
        assert res_repeat["distinct_words_today"] == 9
        assert res_repeat["streak"] == 1  # Streak hasn't incremented

        # 2. Practicing the 10th distinct word SHOULD qualify the streak
        res_10th = update_user_stats(
            firebase_uid="user123",
            xp_earned=10,
            mode="pronunciation",
            word="word_10"
        )
        assert res_10th["distinct_words_today"] == 10
        assert res_10th["streak"] == 2  # Streak incremented!


def test_xp_by_difficulty_and_level_formula():
    """Verify Easy=10, Medium=20, Hard=30 and level = floor(total_xp / 500) + 1."""
    mock_db = MagicMock()
    mock_doc_ref = MagicMock()
    mock_doc = create_mock_user_doc(stats={"total_xp": 490, "level": 1, "streak": 0})
    mock_doc_ref.get.return_value = mock_doc
    mock_db.collection.return_value.document.return_value = mock_doc_ref

    with patch("app.database.get_db", return_value=mock_db):
        # Medium = 20 XP => 490 + 20 = 510 XP => Level 2
        res = update_user_stats(
            firebase_uid="user123",
            xp_earned=0,
            mode="pronunciation",
            difficulty="medium",
            word="fluent"
        )
        assert res["xp_earned"] == 20
        assert res["total_xp"] == 510
        assert res["level"] == 2
