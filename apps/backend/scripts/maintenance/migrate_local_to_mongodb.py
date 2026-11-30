"""
Safe, Idempotent Migration Utility: Local JSON Storage -> MongoDB / Atlas

Reads the local persistent collections from Config.DEFAULT_DATA_DIR / Config.DATABASE_NAME
(e.g., apps/backend/data/storage/office_hrm/*.json) using bson.json_util and copies missing
documents (matched by _id) into the live MongoDB database configured in .env (MONGODB_URI).

Usage:
  python scripts/maintenance/migrate_local_to_mongodb.py             # Dry-run (default)
  python scripts/maintenance/migrate_local_to_mongodb.py --apply     # Insert missing docs into MongoDB
"""

import argparse
import sys
from pathlib import Path

from bson import json_util
from pymongo import MongoClient

# Ensure apps/backend root is on sys.path
BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import Config  # noqa: E402
from database.connection import mask_mongo_uri  # noqa: E402
from database.indexes import setup_indexes  # noqa: E402


def build_mongo_client(uri: str) -> MongoClient:
    is_srv = str(uri).startswith("mongodb+srv://")
    timeout_ms = 10000 if is_srv else 3000
    kwargs = {
        "serverSelectionTimeoutMS": timeout_ms,
        "connectTimeoutMS": timeout_ms,
    }
    if is_srv or "tls=true" in str(uri).lower() or "ssl=true" in str(uri).lower():
        try:
            import certifi
            kwargs["tlsCAFile"] = certifi.where()
        except ImportError:
            pass
    client = MongoClient(uri, **kwargs)
    client.admin.command("ping")
    return client


def migrate_collections(apply_changes: bool = False) -> int:
    source_dir = Path(Config.get_storage_path_details(Config.DATABASE_NAME)["resolved_db_dir"])
    if not source_dir.exists():
        print(f"[ERROR] Source storage directory does not exist: {source_dir}")
        return 1

    uri = Config.MONGODB_URI
    safe_uri = mask_mongo_uri(uri)
    print(f"[INFO] Source JSON dir : {source_dir}")
    print(f"[INFO] Target MongoDB  : {safe_uri} (db={Config.DATABASE_NAME})")
    print(f"[INFO] Mode            : {'APPLY' if apply_changes else 'DRY-RUN (no writes)'}")

    try:
        client = build_mongo_client(uri)
    except Exception as exc:
        print(f"[ERROR] Could not connect to MongoDB at '{safe_uri}': {exc}")
        return 1

    try:
        db = client[Config.DATABASE_NAME]
        if apply_changes:
            setup_indexes(db)

        json_files = sorted(source_dir.glob("*.json"))
        total_local = 0
        total_to_insert = 0
        total_inserted = 0

        for json_file in json_files:
            col_name = json_file.stem
            raw_text = json_file.read_text(encoding="utf-8").strip()
            docs = json_util.loads(raw_text) if raw_text else []
            if not isinstance(docs, list):
                continue

            total_local += len(docs)
            col = db[col_name]
            existing_count = col.count_documents({})

            missing_docs = []
            for doc in docs:
                doc_id = doc.get("_id")
                if doc_id is not None and col.find_one({"_id": doc_id}, {"_id": 1}) is not None:
                    continue
                missing_docs.append(doc)

            total_to_insert += len(missing_docs)
            if apply_changes and missing_docs:
                res = col.insert_many(missing_docs, ordered=False)
                inserted_here = len(res.inserted_ids)
                total_inserted += inserted_here
                print(
                    f"  [MIGRATED] {col_name:24} local={len(docs):3} remote_before={existing_count:3} inserted={inserted_here:3}"
                )
            else:
                print(
                    f"  [CHECK]    {col_name:24} local={len(docs):3} remote={existing_count:3} pending_insert={len(missing_docs):3}"
                )

        print(
            f"[SUMMARY] collections={len(json_files)} local_docs={total_local} "
            f"pending_insert={total_to_insert} inserted={total_inserted}"
        )
        return 0
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate local HRMS JSON storage into MongoDB.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write missing local documents to MongoDB (default runs a read-only dry-run).",
    )
    args = parser.parse_args()
    return migrate_collections(apply_changes=args.apply)


if __name__ == "__main__":
    raise SystemExit(main())

