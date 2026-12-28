"""Read safe operational metadata for one failed review; never print payloads."""
import argparse
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path

_ERROR_CLASSES = (
    "telegram_send_failed", "network_timeout", "rate_limited", "database_failed",
    "duplicate", "media_decode_budget_exceeded", "media_processing_failed",
    "idempotency_conflict", "remote_5xx", "remote_4xx", "internal_error",
)
_STAGES = ("preview_staging", "control_message")


def _known(value, allowed):
    return next((item for item in allowed if item == value), "unknown")


def _number(value, maximum):
    if type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value):
        return value
    return None


def inspect_failure(db: Path, review_id: int) -> dict:
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT ts, error_class, detail FROM audit_events "
            "WHERE review_id = ? AND event = 'review.failed' "
            "ORDER BY ts DESC, id DESC LIMIT 1",
            (review_id,),
        ).fetchone()
    if row is None:
        return {"status": "not_found", "review_id": review_id}
    ts, error_class, detail = row
    try:
        data = json.loads(detail) if isinstance(detail, str) and len(detail) <= 16384 else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        data = {}
    staging = data.get("staging")
    retries = staging.get("retries") if isinstance(staging, dict) else None
    error = data.get("error")
    reason = "unknown"
    if error_class == "telegram_send_failed" and isinstance(error, str):
        if error.strip().rstrip(".").casefold() == "failed to get http url content":
            reason = "telegram_remote_url_fetch_failed"
    return {
        "status": "found",
        "review_id": review_id,
        "timestamp_unix": _number(ts, 253402300799),
        "error_class": _known(error_class, _ERROR_CLASSES),
        "stage": _known(data.get("stage"), _STAGES),
        "reason": reason,
        "sent_count": _number(data.get("sent"), 1_000_000)
        if type(data.get("sent")) is int else None,
        "elapsed_seconds": _number(data.get("elapsed_wall_s"), 86400),
        "recorded_retry_count": min(len(retries), 10) if isinstance(retries, list) else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--review-id", type=int, required=True)
    args = parser.parse_args()
    if not 0 < args.review_id <= 2**63 - 1:
        parser.error("review ID must be a positive SQLite integer")
    try:
        result = inspect_failure(args.db, args.review_id)
    except (sqlite3.Error, ValueError, OSError, RuntimeError):
        print(json.dumps({"status": "diagnostic_unavailable"}))
        return 2
    print(json.dumps(result, allow_nan=False))
    return 0 if result["status"] == "found" else 1


if __name__ == "__main__":
    raise SystemExit(main())
