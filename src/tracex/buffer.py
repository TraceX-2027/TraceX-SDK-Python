from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any, Dict, List, Optional

DEFAULT_MAX_OFFLINE_RECORDS = 100


def default_sqlite_path(project_key: str = "default") -> str:
    base_dir = Path(tempfile.gettempdir()) / "tracex_sdk"
    base_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(project_key.encode("utf-8")).hexdigest()[:12]
    return str(base_dir / f"offline_crashes_{digest}.sqlite3")


@dataclass(frozen=True)
class StoredCrashRecord:
    id: int
    payload: Dict[str, Any]
    created_at: str


class SQLiteBuffer:
    """Thread-safe local SQLite FIFO spooler capped at 100 crash records."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        max_records: int = DEFAULT_MAX_OFFLINE_RECORDS,
        project_key: str = "default",
    ) -> None:
        if max_records <= 0:
            raise ValueError("max_records must be positive")
        self.db_path = db_path or default_sqlite_path(project_key)
        self.max_records = max_records
        self._lock = threading.RLock()
        self._closed = False

        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)

        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def _init_schema(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            with self._conn:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS offline_crashes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )

    def enqueue(self, payload: Dict[str, Any]) -> int:
        try:
            serialized = json.dumps(payload, separators=(",", ":"), default=str)
        except Exception:
            return 0
        created_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            if self._closed:
                return 0
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        "INSERT INTO offline_crashes (payload_json, created_at) VALUES (?, ?)",
                        (serialized, created_at),
                    )
                    row_id = int(cursor.lastrowid or 0)
                    self._enforce_fifo_cap()
                    return row_id
            except sqlite3.Error:
                return 0

    def _enforce_fifo_cap(self) -> None:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM offline_crashes").fetchone()
        total = int(row["cnt"]) if row is not None else 0
        overflow = total - self.max_records
        if overflow > 0:
            self._conn.execute(
                """
                DELETE FROM offline_crashes
                WHERE id IN (
                    SELECT id FROM offline_crashes
                    ORDER BY id ASC
                    LIMIT ?
                )
                """,
                (overflow,),
            )

    def peek_batch(self, limit: int = 50) -> List[StoredCrashRecord]:
        if limit <= 0:
            return []
        with self._lock:
            if self._closed:
                return []
            while True:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT id, payload_json, created_at
                        FROM offline_crashes
                        ORDER BY id ASC
                        LIMIT ?
                        """,
                        (limit,),
                    ).fetchall()
                except sqlite3.Error:
                    return []

                if not rows:
                    return []

                records: List[StoredCrashRecord] = []
                corrupt_ids: List[int] = []
                for row in rows:
                    row_id = int(row["id"])
                    try:
                        parsed = json.loads(str(row["payload_json"]))
                        if isinstance(parsed, dict):
                            records.append(
                                StoredCrashRecord(
                                    id=row_id,
                                    payload=parsed,
                                    created_at=str(row["created_at"]),
                                )
                            )
                        else:
                            corrupt_ids.append(row_id)
                    except (ValueError, TypeError):
                        corrupt_ids.append(row_id)

                if corrupt_ids and self.delete_ids(corrupt_ids) <= 0:
                    return records
                if records or not corrupt_ids:
                    return records

    def delete_ids(self, record_ids: List[int]) -> int:
        if not record_ids:
            return 0
        placeholders = ",".join("?" for _ in record_ids)
        with self._lock:
            if self._closed:
                return 0
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        f"DELETE FROM offline_crashes WHERE id IN ({placeholders})",
                        tuple(record_ids),
                    )
                    return int(cursor.rowcount)
            except sqlite3.Error:
                return 0

    def count(self) -> int:
        with self._lock:
            if self._closed:
                return 0
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM offline_crashes").fetchone()
                return int(row["cnt"]) if row is not None else 0
            except sqlite3.Error:
                return 0

    def clear(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                with self._conn:
                    self._conn.execute("DELETE FROM offline_crashes")
            except sqlite3.Error:
                pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except sqlite3.Error:
                pass