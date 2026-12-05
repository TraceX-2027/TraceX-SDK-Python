from __future__ import annotations

from pathlib import Path
import sqlite3

from tracex.buffer import DEFAULT_MAX_OFFLINE_RECORDS, SQLiteBuffer, default_sqlite_path


def test_sqlite_buffer_creates_schema_and_enforces_fifo_cap(tmp_path: Path) -> None:
    db_file = tmp_path / "crashes.sqlite3"
    buf = SQLiteBuffer(db_path=str(db_file), max_records=DEFAULT_MAX_OFFLINE_RECORDS)

    for idx in range(1, 106):
        buf.enqueue({"event_seq": idx, "error_message": f"error-{idx}"})

    assert buf.count() == 100
    records = buf.peek_batch(limit=100)
    assert len(records) == 100
    assert records[0].payload["event_seq"] == 6
    assert records[-1].payload["event_seq"] == 105

    deleted = buf.delete_ids([records[0].id, records[1].id])
    assert deleted == 2
    assert buf.count() == 98
    buf.close()


def test_sqlite_buffer_persists_across_reopen_and_cleans_corrupt_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "persistent.sqlite3"
    buf1 = SQLiteBuffer(db_path=str(db_file), max_records=10)
    buf1.enqueue({"project_key": "proj_1", "exception_type": "ValueError"})
    buf1.enqueue({"project_key": "proj_1", "exception_type": "KeyError"})
    buf1.close()

    raw_conn = sqlite3.connect(str(db_file))
    with raw_conn:
        raw_conn.execute(
            "INSERT INTO offline_crashes (payload_json, created_at) VALUES (?, ?)",
            ("{corrupt-json", "2026-12-01T00:00:00Z"),
        )
    raw_conn.close()

    buf2 = SQLiteBuffer(db_path=str(db_file), max_records=10)
    assert buf2.count() == 3
    batch = buf2.peek_batch(limit=10)
    assert [r.payload["exception_type"] for r in batch] == ["ValueError", "KeyError"]
    assert buf2.count() == 2
    buf2.clear()
    assert buf2.count() == 0
    buf2.close()


def test_sqlite_buffer_post_close_is_safe_and_project_paths_isolated() -> None:
    path_a = default_sqlite_path("project_alpha")
    path_b = default_sqlite_path("project_beta")
    assert path_a != path_b

    buf = SQLiteBuffer(db_path=":memory:")
    buf.close()
    assert buf.is_closed is True
    assert buf.enqueue({"id": 1}) == 0
    assert buf.peek_batch() == []
    assert buf.delete_ids([1]) == 0
    assert buf.count() == 0
