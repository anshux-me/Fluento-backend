"""
Unit and API tests for indexed, on-demand Firestore word retrieval.
Verifies zero full collection scans, bounded retries, empty collections,
error handling (no fallback scan), count caching, and API contract preservation.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.word_service import WORD_METADATA_FIELDS, WordService, WordServiceError


def make_mock_firestore(counts=None, docs_by_col=None, counts_error=None, query_error=None):
    """Build a mock Firestore client supporting metadata/word_counts and indexed queries."""
    counts = counts if counts is not None else {"easy": 10, "medium": 20, "hard": 30, "total": 60}
    docs_by_col = docs_by_col if docs_by_col is not None else {}

    mock_db = MagicMock()
    collections = {}

    def get_collection(name):
        if name in collections:
            return collections[name]

        col = MagicMock()
        if name == "metadata":
            meta_doc = MagicMock()
            meta_doc.exists = True
            meta_doc.to_dict.return_value = counts
            meta_ref = MagicMock()
            if counts_error is not None:
                meta_ref.get.side_effect = counts_error
            else:
                meta_ref.get.return_value = meta_doc
            col.document.return_value = meta_ref
        else:
            def where_fn(field, op, value):
                assert field == "index"
                assert op == "=="
                q = MagicMock()

                def select_fn(fields):
                    assert list(fields) == list(WORD_METADATA_FIELDS)
                    assert "audio_base64" not in fields
                    s = MagicMock()

                    def limit_fn(n):
                        assert n == 1
                        lim = MagicMock()
                        if query_error is not None:
                            lim.stream.side_effect = query_error
                        else:
                            doc_data = docs_by_col.get(name, {}).get(value)
                            if doc_data is None:
                                lim.stream.return_value = []
                            else:
                                d = MagicMock()
                                d.to_dict.return_value = doc_data
                                lim.stream.return_value = [d]
                        return lim

                    s.limit.side_effect = limit_fn
                    return s

                q.select.side_effect = select_fn
                return q

            col.where.side_effect = where_fn

        collections[name] = col
        return col

    mock_db.collection.side_effect = get_collection
    return mock_db, collections


def test_single_indexed_query_fetches_one_word_and_no_full_scan():
    docs = {
        "words_easy": {
            i: {
                "word": f"easy_{i}",
                "pos": "n",
                "difficulty": "Easy",
                "definitions": [f"def {i}"],
                "examples": [f"ex {i}"],
                "synonyms": [f"syn {i}"],
            }
            for i in range(10)
        }
    }
    mock_db, collections = make_mock_firestore(docs_by_col=docs)
    svc = WordService(max_retries=5)

    with patch("app.database.get_db", return_value=mock_db):
        word = svc.get_random_word(difficulty="easy")
        assert word is not None
        assert word["word"].startswith("easy_")
        assert word["difficulty"] == "Easy"
        assert set(word.keys()) == {"word", "pos", "difficulty", "definition", "examples", "synonyms"}

        col = collections["words_easy"]
        col.stream.assert_not_called()
        assert col.where.call_count == 1
        # metadata/word_counts read once
        assert collections["metadata"].document.call_count == 1


@pytest.mark.parametrize("difficulty", ["easy", "medium", "hard"])
def test_random_selection_works_for_all_difficulties(difficulty):
    col_name = f"words_{difficulty}"
    docs = {
        col_name: {
            i: {
                "word": f"{difficulty}_{i}",
                "pos": "n",
                "difficulty": difficulty.title(),
                "definitions": ["meaning"],
                "examples": [],
                "synonyms": [],
            }
            for i in range(30)
        }
    }
    mock_db, collections = make_mock_firestore(docs_by_col=docs)
    svc = WordService()

    with patch("app.database.get_db", return_value=mock_db):
        word = svc.get_random_word(difficulty=difficulty)
        assert word is not None
        assert word["word"].startswith(f"{difficulty}_")
        assert word["difficulty"] == difficulty.title()
        collections[col_name].stream.assert_not_called()


def test_missing_indices_trigger_bounded_retries_and_succeed():
    # Only index 3 exists in words_easy
    docs = {
        "words_easy": {
            3: {
                "word": "found_word",
                "pos": "n",
                "difficulty": "Easy",
                "definitions": ["exists"],
                "examples": [],
                "synonyms": [],
            }
        }
    }
    mock_db, collections = make_mock_firestore(counts={"easy": 10, "medium": 0, "hard": 0, "total": 10}, docs_by_col=docs)
    svc = WordService(max_retries=5)

    with patch("app.database.get_db", return_value=mock_db), \
         patch("app.services.word_service.random.randint", side_effect=[0, 1, 3]):
        word = svc.get_random_word(difficulty="easy")
        assert word is not None
        assert word["word"] == "found_word"
        assert collections["words_easy"].where.call_count == 3


def test_missing_indices_stop_at_max_retries():
    mock_db, collections = make_mock_firestore(counts={"easy": 100, "medium": 0, "hard": 0, "total": 100}, docs_by_col={})
    svc = WordService(max_retries=4)

    with patch("app.database.get_db", return_value=mock_db):
        word = svc.get_random_word(difficulty="easy")
        assert word is None
        assert collections["words_easy"].where.call_count == 4
        collections["words_easy"].stream.assert_not_called()


def test_empty_collection_returns_none_without_querying_words():
    mock_db, collections = make_mock_firestore(counts={"easy": 0, "medium": 0, "hard": 0, "total": 0})
    svc = WordService()

    with patch("app.database.get_db", return_value=mock_db):
        assert svc.get_random_word(difficulty="easy") is None
        assert svc.get_random_word(difficulty=None) is None
        assert "words_easy" not in collections


def test_firestore_error_raises_without_full_scan_fallback():
    mock_db, collections = make_mock_firestore(query_error=RuntimeError("429 Quota exceeded"))
    svc = WordService()

    with patch("app.database.get_db", return_value=mock_db):
        with pytest.raises(WordServiceError) as exc_info:
            svc.get_random_word(difficulty="easy")
        assert exc_info.value.status_code == 503
        assert "Quota exceeded" in exc_info.value.message
        collections["words_easy"].stream.assert_not_called()


def test_word_counts_are_cached():
    mock_db, collections = make_mock_firestore()
    svc = WordService(counts_ttl_seconds=3600.0)

    with patch("app.database.get_db", return_value=mock_db):
        assert svc.get_word_count("easy") == 10
        assert svc.get_word_count("medium") == 20
        assert svc.get_word_count("hard") == 30
        assert svc.get_word_count() == 60
        assert collections["metadata"].document.call_count == 1


def test_words_api_contract_and_503_on_firestore_error():
    client = TestClient(app)
    sample_word = {
        "word": "eloquent",
        "pos": "a",
        "difficulty": "Hard",
        "definition": "fluent or persuasive",
        "examples": ["An eloquent speaker"],
        "synonyms": ["articulate"],
    }

    with patch("app.routers.words.word_service.get_random_word", return_value=sample_word):
        resp = client.get("/word/pronunciation/hard")
        assert resp.status_code == 200
        assert resp.json() == sample_word

    with patch("app.routers.words.word_service.get_random_word", side_effect=WordServiceError("Quota exceeded", status_code=503)):
        resp = client.get("/word/pronunciation/hard")
        assert resp.status_code == 503
        assert "Quota exceeded" in resp.json()["detail"]

    with patch("app.routers.words.word_service.get_word_count", return_value=117659):
        resp = client.get("/word/count")
        assert resp.status_code == 200
        assert resp.json() == {"count": 117659, "difficulty": None}
