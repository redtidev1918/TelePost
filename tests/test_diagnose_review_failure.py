import json
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "diagnose_review_failure.py"


def _db(tmp_path):
    db = tmp_path / "db #?.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE audit_events (id INTEGER PRIMARY KEY, ts REAL, event TEXT, "
            "review_id INTEGER, error_class TEXT, detail TEXT, pixiv_id TEXT)"
        )
    return db


def _add(db, error_class, detail, review_id=1, ts=150):
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO audit_events (ts,event,review_id,error_class,detail,pixiv_id) "
            "VALUES (?, 'review.failed', ?, ?, ?, 'PRIVATE_WORK_ID')",
            (ts, review_id, error_class, detail),
        )


def _run(db):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--review-id", "1"],
        capture_output=True, text=True, check=False,
    )


def test_recognizes_known_failure_without_exporting_raw_detail(tmp_path):
    db = _db(tmp_path)
    _add(db, "database_failed", None, ts=100)
    _add(db, "network_timeout", None, review_id=2, ts=200)
    _add(db, "telegram_send_failed", json.dumps({
        "stage": "preview_staging", "error": "Failed to get http url content",
        "sent": 0, "elapsed_wall_s": 9.9, "staging": {"retries": [{"note": "PRIVATE_NOTE"}]},
        "title": "PRIVATE_TITLE",
    }))
    run = _run(db)
    assert run.returncode == 0 and not run.stderr
    assert json.loads(run.stdout) == {
        "status": "found", "review_id": 1, "timestamp_unix": 150.0,
        "error_class": "telegram_send_failed", "stage": "preview_staging",
        "reason": "telegram_remote_url_fetch_failed", "sent_count": 0,
        "elapsed_seconds": 9.9, "recorded_retry_count": 1,
    }


def test_does_not_echo_untrusted_strings_or_nonfinite_numbers(tmp_path):
    db = _db(tmp_path)
    _add(db, "PRIVATE_CLASS", json.dumps({
        "stage": "PRIVATE_STAGE", "error": "https://example.invalid/?token=PRIVATE_TOKEN",
        "sent": "PRIVATE_NUMBER", "elapsed_wall_s": float("inf"),
        "staging": {"retries": "PRIVATE_RETRIES"},
    }))
    run = _run(db)
    assert run.returncode == 0 and not run.stderr and "PRIVATE" not in run.stdout
    result = json.loads(run.stdout)
    assert result["stage"] == result["error_class"] == result["reason"] == "unknown"
    assert result["sent_count"] is result["elapsed_seconds"] is result["recorded_retry_count"] is None


def test_missing_db_not_created_and_malformed_detail_not_echoed(tmp_path):
    missing = tmp_path / "PRIVATE_PATH"
    run = _run(missing)
    assert run.returncode == 2 and not missing.exists() and not run.stderr
    assert json.loads(run.stdout) == {"status": "diagnostic_unavailable"}
    db = _db(tmp_path)
    run = _run(db)
    assert run.returncode == 1 and json.loads(run.stdout)["status"] == "not_found"
    _add(db, "internal_error", "{PRIVATE_BAD_JSON")
    run = _run(db)
    assert run.returncode == 0 and "PRIVATE" not in run.stdout and not run.stderr
    assert json.loads(run.stdout)["stage"] == "unknown"
