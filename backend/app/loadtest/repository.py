"""Persist the one load test that may be open at a time (auth DB, shared by every process)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from app.auth.database import AuthDatabase


class LoadtestAlreadyOpenError(RuntimeError):
    """Another load test is still open."""


@dataclass(frozen=True, slots=True)
class LoadtestSession:
    id: str
    project_id: str
    batch_id: str
    user_ids: tuple[str, ...]
    opened_by: str | None
    opened_at: str
    closes_at: str


def _session_from_row(row: sqlite3.Row) -> LoadtestSession:
    return LoadtestSession(
        id=row["id"],
        project_id=row["project_id"],
        batch_id=row["batch_id"],
        user_ids=tuple(json.loads(row["user_ids_json"])),
        opened_by=row["opened_by"],
        opened_at=row["opened_at"],
        closes_at=row["closes_at"],
    )


def _close_expired(connection: sqlite3.Connection, now: datetime) -> None:
    # 到期的那筆補上 closed_at，唯一索引才放得下下一次開放。
    connection.execute(
        """
        UPDATE loadtest_sessions SET closed_at = closes_at
        WHERE closed_at IS NULL AND closes_at <= ?
        """,
        (now.isoformat(),),
    )


class LoadtestRepository:
    def __init__(self, database: AuthDatabase) -> None:
        self.database = database

    def current(self, now: datetime) -> LoadtestSession | None:
        """The open, unexpired load test; read-only so a crowd of joins never writes."""
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM loadtest_sessions
                WHERE closed_at IS NULL AND closes_at > ?
                """,
                (now.isoformat(),),
            ).fetchone()
        return _session_from_row(row) if row is not None else None

    def open(
        self,
        *,
        project_id: str,
        batch_id: str,
        user_ids: tuple[str, ...],
        opened_by: str,
        now: datetime,
        closes_at: datetime,
    ) -> LoadtestSession:
        session_id = f"loadtest_{uuid4().hex}"
        try:
            with self.database.transaction(write=True) as connection:
                _close_expired(connection, now)
                connection.execute(
                    """
                    INSERT INTO loadtest_sessions(
                        id, project_id, batch_id, user_ids_json,
                        opened_by, opened_at, closes_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id, project_id, batch_id, json.dumps(list(user_ids)),
                        opened_by, now.isoformat(), closes_at.isoformat(),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise LoadtestAlreadyOpenError("a load test is already open") from exc
        return LoadtestSession(
            id=session_id,
            project_id=project_id,
            batch_id=batch_id,
            user_ids=user_ids,
            opened_by=opened_by,
            opened_at=now.isoformat(),
            closes_at=closes_at.isoformat(),
        )

    def close(self, session_id: str, *, closed_by: str, now: datetime) -> None:
        with self.database.transaction(write=True) as connection:
            connection.execute(
                """
                UPDATE loadtest_sessions SET closed_at = ?, closed_by = ?
                WHERE id = ? AND closed_at IS NULL
                """,
                (now.isoformat(), closed_by, session_id),
            )
