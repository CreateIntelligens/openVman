"""Persist the one load test that may be open at a time (auth DB, shared by every process)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from app.auth._account_records import _user_from_row
from app.auth._repository_base import _as_utc
from app.auth.database import AuthDatabase
from app.auth.models import UserRecord

# 開放途中當掉留下的占位（還沒掛上批次）過這麼久就當作廢，不會永遠擋住下一次開放。
PLACEHOLDER_TIMEOUT = timedelta(minutes=5)


class LoadtestAlreadyOpenError(RuntimeError):
    """Another load test is still open (or being opened)."""


class LoadtestPlaceholderLostError(RuntimeError):
    """The placeholder was closed before its batch could be attached."""


@dataclass(frozen=True, slots=True)
class LoadtestSession:
    id: str
    project_id: str
    batch_id: str | None
    opened_by: str | None
    opened_at: str
    closes_at: str


@dataclass(frozen=True, slots=True)
class LoadtestAccount:
    user: UserRecord
    expires_at: str


@dataclass(frozen=True, slots=True)
class OpenLoadtest:
    session: LoadtestSession
    # 這一刻還能用的帳號：沒被停用、憑證還沒到期。一定至少一個。
    accounts: tuple[LoadtestAccount, ...]

    @property
    def user_ids(self) -> tuple[str, ...]:
        return tuple(account.user.id for account in self.accounts)


def _iso(value: datetime) -> str:
    return _as_utc(value).isoformat()


def _session_from_row(row: sqlite3.Row) -> LoadtestSession:
    return LoadtestSession(
        id=row["session_id"],
        project_id=row["session_project_id"],
        batch_id=row["session_batch_id"],
        opened_by=row["session_opened_by"],
        opened_at=row["session_opened_at"],
        closes_at=row["session_closes_at"],
    )


_SESSION_COLUMNS = """
    loadtest_sessions.id AS session_id,
    loadtest_sessions.project_id AS session_project_id,
    loadtest_sessions.batch_id AS session_batch_id,
    loadtest_sessions.opened_by AS session_opened_by,
    loadtest_sessions.opened_at AS session_opened_at,
    loadtest_sessions.closes_at AS session_closes_at
"""

# 「還能用的帳號」只在這裡定義一次：current() 照它找人，reserve() 用它的反面
# 判斷哪一場其實已經結束，兩邊才不會一個說關了、一個說還開著。
_ACCOUNT_JOINS = """
    JOIN temporary_credentials
      ON temporary_credentials.batch_id = temporary_account_batches.id
    JOIN users ON users.id = temporary_credentials.user_id
"""
_USABLE_ACCOUNT = """
    temporary_account_batches.revoked_at IS NULL
    AND users.loadtest = 1
    AND users.disabled = 0
    AND temporary_credentials.expires_at > :now
"""


class LoadtestRepository:
    def __init__(self, database: AuthDatabase) -> None:
        self.database = database

    def current(self, now: datetime) -> OpenLoadtest | None:
        """The open load test and its usable accounts; one read-only transaction."""
        with self.database.transaction() as connection:
            rows = connection.execute(
                f"""
                SELECT {_SESSION_COLUMNS},
                       users.*,
                       temporary_credentials.expires_at AS credential_expires_at
                FROM loadtest_sessions
                JOIN temporary_account_batches
                  ON temporary_account_batches.id = loadtest_sessions.batch_id
                {_ACCOUNT_JOINS}
                WHERE loadtest_sessions.closed_at IS NULL
                  AND loadtest_sessions.closes_at > :now
                  AND {_USABLE_ACCOUNT}
                ORDER BY users.id
                """,
                {"now": _iso(now)},
            ).fetchall()
        if not rows:
            return None
        return OpenLoadtest(
            session=_session_from_row(rows[0]),
            accounts=tuple(
                LoadtestAccount(
                    user=_user_from_row(row),
                    expires_at=row["credential_expires_at"],
                )
                for row in rows
            ),
        )

    def unclosed(self) -> LoadtestSession | None:
        """The row still holding the one-open slot, whatever state its batch is in."""
        with self.database.transaction() as connection:
            row = connection.execute(
                f"SELECT {_SESSION_COLUMNS} FROM loadtest_sessions WHERE closed_at IS NULL",
            ).fetchone()
        return _session_from_row(row) if row is not None else None

    def reserve(
        self,
        *,
        project_id: str,
        opened_by: str,
        now: datetime,
        closes_at: datetime,
    ) -> str:
        """Take the one-open slot with a placeholder row (no batch yet); returns its id."""
        session_id = f"loadtest_{uuid4().hex}"
        now_iso = _iso(now)
        try:
            with self.database.transaction(write=True) as connection:
                # 已經結束的那場補上 closed_at，唯一索引才放得下這一次：到期、
                # 批次被撤銷或帳號都不能用了、或占位放太久（開放途中當掉）。
                connection.execute(
                    f"""
                    UPDATE loadtest_sessions
                    SET closed_at = CASE
                        WHEN closes_at <= :now THEN closes_at ELSE :now END
                    WHERE closed_at IS NULL AND (
                        closes_at <= :now
                        OR (batch_id IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM temporary_account_batches
                            {_ACCOUNT_JOINS}
                            WHERE temporary_account_batches.id = loadtest_sessions.batch_id
                              AND {_USABLE_ACCOUNT}
                        ))
                        OR (batch_id IS NULL AND opened_at <= :stale_before)
                    )
                    """,
                    {
                        "now": now_iso,
                        "stale_before": _iso(now - PLACEHOLDER_TIMEOUT),
                    },
                )
                connection.execute(
                    """
                    INSERT INTO loadtest_sessions(
                        id, project_id, batch_id, opened_by, opened_at, closes_at
                    ) VALUES (?, ?, NULL, ?, ?, ?)
                    """,
                    (session_id, project_id, opened_by, now_iso, _iso(closes_at)),
                )
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE":
                raise LoadtestAlreadyOpenError("a load test is already open") from exc
            raise
        return session_id

    def attach_batch(self, session_id: str, batch_id: str) -> None:
        with self.database.transaction(write=True) as connection:
            updated = connection.execute(
                """
                UPDATE loadtest_sessions SET batch_id = ?
                WHERE id = ? AND batch_id IS NULL AND closed_at IS NULL
                """,
                (batch_id, session_id),
            ).rowcount
        if updated != 1:
            raise LoadtestPlaceholderLostError("the load test was closed while opening")

    def close(self, session_id: str, *, closed_by: str, now: datetime) -> None:
        with self.database.transaction(write=True) as connection:
            connection.execute(
                """
                UPDATE loadtest_sessions SET closed_at = ?, closed_by = ?
                WHERE id = ? AND closed_at IS NULL
                """,
                (_iso(now), closed_by, session_id),
            )
