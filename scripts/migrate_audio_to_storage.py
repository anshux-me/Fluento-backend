"""
Idempotent migration script: move legacy Firestore `audio_base64` fields to Firebase Storage.

Usage:
    # Preview what would be migrated (safe, read-only):
    python scripts/migrate_audio_to_storage.py --dry-run

    # Execute upload + verification + Firestore reference update (keeps audio_base64):
    python scripts/migrate_audio_to_storage.py --execute

    # Only after manual verification, optionally remove legacy audio_base64 fields:
    python scripts/migrate_audio_to_storage.py --execute --delete-legacy
"""

import argparse
import base64
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.database import get_db
from app.services.audio_storage import FirebaseAudioStorage, build_audio_object_path

COLLECTIONS = ("words_easy", "words_medium", "words_hard")


def migrate(execute: bool = False, delete_legacy: bool = False) -> None:
    db = get_db()
    if db is None:
        print("Error: Firestore client unavailable. Configure Firebase credentials first.")
        sys.exit(1)

    storage = FirebaseAudioStorage()
    if execute and not storage.is_configured():
        print("Error: FIREBASE_STORAGE_BUCKET is not set. Aborting --execute migration.")
        sys.exit(1)

    from google.cloud.firestore_v1 import DELETE_FIELD

    stats = {"scanned": 0, "migrated": 0, "skipped_already_migrated": 0, "skipped_no_audio": 0, "errors": 0}

    for collection_name in COLLECTIONS:
        difficulty = collection_name.removeprefix("words_")
        docs = db.collection(collection_name).select(["word", "audio_base64", "audio_storage_path"]).stream()

        for doc in docs:
            stats["scanned"] += 1
            data = doc.to_dict() or {}
            b64 = data.get("audio_base64")
            existing_path = data.get("audio_storage_path")

            if not b64:
                stats["skipped_no_audio"] += 1
                continue
            if existing_path and not delete_legacy:
                stats["skipped_already_migrated"] += 1
                continue

            object_path = build_audio_object_path(difficulty, doc.id)
            if not execute:
                print(f"[DRY-RUN] Would migrate {collection_name}/{doc.id} -> {object_path}")
                stats["migrated"] += 1
                continue

            try:
                audio_bytes = base64.b64decode(b64)
                stored_path, storage_url = storage.upload_audio(object_path, audio_bytes, "audio/mpeg")
                update_payload = {
                    "audio_storage_path": stored_path,
                    "audio_url": storage_url,
                }
                if delete_legacy:
                    update_payload["audio_base64"] = DELETE_FIELD
                doc.reference.update(update_payload)
                print(f"[OK] {collection_name}/{doc.id} -> {storage_url} ({len(audio_bytes)} bytes)")
                stats["migrated"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"[ERROR] {collection_name}/{doc.id}: {exc}")

    print("\nMigration summary:", stats)


def main():
    parser = argparse.ArgumentParser(description="Migrate Firestore audio_base64 fields to Firebase Storage")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview migration without writing (default)")
    mode.add_argument("--execute", action="store_true", help="Upload audio and update Firestore references")
    parser.add_argument(
        "--delete-legacy",
        action="store_true",
        help="Remove legacy audio_base64 field after verifying upload (use only after verification)",
    )
    args = parser.parse_args()
    migrate(execute=args.execute, delete_legacy=args.delete_legacy)


if __name__ == "__main__":
    main()
