"""Trial sessions in the auth DB, shared by every Backend process.

同一人判斷、命名流水號、每日總量與上傳名額都在一個寫入交易裡決定：Backend 開多個
process，先查再寫一定會有兩個請求同時通過。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from app.auth._repository_base import _as_utc
from app.auth.database import AuthDatabase
from app.auth.embed_keys_repository import TAIPEI_TZ, taipei_day

from .contact import SealedContact
from .errors import TrialError

# 建立流程本身限時 60 秒；過這麼久還在 creating 就是途中當掉，聯絡方式要放出來。
CREATING_TIMEOUT = timedelta(minutes=3)
# 聯絡資料能不能讀，看的是試用本身還能不能用，不只看到期時間。
_USABLE_TRIAL = """
    SELECT 1 FROM trial_sessions AS trial JOIN embed_keys AS key ON key.key_id = trial.key_id
    WHERE trial.id = contact.trial_id AND trial.expires_at > :now AND key.disabled = 0
      AND trial.state IN ('default', 'processing', 'ready', 'failed')
"""
# 處理中的工作每隔幾秒續約；停這麼久代表那個 process 已經不在，名額要退還。
UPLOAD_LEASE = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class TrialSession:
    id: str
    state: str
    company: str | None
    project_name: str | None
    project_id: str | None
    key_id: str | None
    upload_attempts: int
    upload_filename: str | None
    upload_error: str | None
    created_at: str
    expires_at: str
    deleted_at: str | None

    def is_expired(self, now: datetime) -> bool:
        return _as_utc(datetime.fromisoformat(self.expires_at)) <= _as_utc(now)

    def upload_allowed(self, max_attempts: int) -> bool:
        return self.state in {"default", "failed"} and self.upload_attempts < max_attempts


@dataclass(frozen=True, slots=True)
class Reservation:
    """What a create request turned out to be: a new row, or this person's live trial."""

    trial: TrialSession
    outcome: str  # "new"、"resume"、"in_progress"


def _iso(value: datetime) -> str:
    return _as_utc(value).isoformat()


def _from_row(row: sqlite3.Row) -> TrialSession:
    return TrialSession(**{name: row[name] for name in TrialSession.__slots__})


def _get(connection: sqlite3.Connection, trial_id: str) -> TrialSession:
    row = connection.execute(
        "SELECT * FROM trial_sessions WHERE id = ?", (trial_id,),
    ).fetchone()
    if row is None:
        raise LookupError(trial_id)
    return _from_row(row)


def _put_contact(connection: sqlite3.Connection, trial_id: str, sealed: SealedContact) -> bool:
    """Store the contact if the trial can still be used, replacing the one before."""
    return connection.execute(
        f"""
        INSERT INTO trial_contacts(trial_id, code_hash, nonce, ciphertext, expires_at)
        SELECT contact.trial_id, :code_hash, :nonce, :ciphertext, contact.expires_at
        FROM (SELECT id AS trial_id, expires_at FROM trial_sessions WHERE id = :trial_id)
             AS contact
        WHERE EXISTS ({_USABLE_TRIAL})
        ON CONFLICT(trial_id) DO UPDATE SET
            code_hash = excluded.code_hash, nonce = excluded.nonce,
            ciphertext = excluded.ciphertext, expires_at = excluded.expires_at
        """,
        {
            "trial_id": trial_id, "code_hash": sealed.code_hash, "nonce": sealed.nonce,
            "ciphertext": sealed.ciphertext, "now": _iso(datetime.now(TAIPEI_TZ)),
        },
    ).rowcount == 1


def _drop_contact(connection: sqlite3.Connection, trial_id: str) -> None:
    connection.execute("DELETE FROM trial_contacts WHERE trial_id = ?", (trial_id,))


def _release(connection: sqlite3.Connection, trial_id: str) -> None:
    connection.execute(
        """
        UPDATE trial_sessions SET state = 'cleanup', email_hash = NULL, phone_hash = NULL
        WHERE id = ? AND state IN ('creating', 'default')
        """,
        (trial_id,),
    )
    _drop_contact(connection, trial_id)


def _fail_dead_uploads(connection: sqlite3.Connection, now: datetime) -> None:
    connection.execute(
        """
        UPDATE trial_sessions
        SET state = 'failed', upload_error = 'PROCESSING_FAILED', upload_token = NULL,
            upload_indexing = 0, upload_lease_until = NULL
        WHERE state = 'processing' AND upload_lease_until <= ?
        """,
        (_iso(now),),
    )


class TrialRepository:
    def __init__(self, database: AuthDatabase) -> None:
        self.database = database

    # ── 建立 ──────────────────────────────────────────────

    def reserve(
        self,
        *,
        company: str,
        company_hash: str,
        email_hash: str,
        phone_hash: str,
        now: datetime,
        lifetime: timedelta,
        daily_limit: int,
    ) -> Reservation:
        """Decide who this is and, for a new visitor, take the contact and a unique name."""
        with self.database.transaction(write=True) as connection:
            rows = connection.execute(
                "SELECT * FROM trial_sessions WHERE email_hash = ? OR phone_hash = ?",
                (email_hash, phone_hash),
            ).fetchall()
            abandoned = _iso(now - CREATING_TIMEOUT)
            live = []
            for row in rows:
                if row["state"] == "creating" and row["created_at"] <= abandoned:
                    _release(connection, row["id"])
                else:
                    live.append(row)
            if live:
                return self._existing(live, email_hash, phone_hash, now)

            day = taipei_day(now)
            used = connection.execute(
                "SELECT COUNT(*) FROM trial_sessions WHERE created_day = ?", (day,),
            ).fetchone()[0]
            if used >= daily_limit:
                raise TrialError("TRIAL_CLOSED", "今天的試用名額已經用完，請明天再來。")

            sequence = connection.execute(
                "SELECT COALESCE(MAX(company_seq), 0) + 1 FROM trial_sessions "
                "WHERE company_hash = ?",
                (company_hash,),
            ).fetchone()[0]
            name = f"{company}test"
            if sequence > 1:
                name += f"_{now.astimezone(TAIPEI_TZ):%m%d}_{sequence}"
            trial_id = f"trl_{uuid4().hex}"
            connection.execute(
                """
                INSERT INTO trial_sessions(
                    id, state, company, company_hash, company_seq, project_name,
                    email_hash, phone_hash, created_day, created_at, expires_at
                ) VALUES (?, 'creating', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trial_id, company, company_hash, sequence, name, email_hash,
                    phone_hash, day, _iso(now), _iso(now + lifetime),
                ),
            )
            return Reservation(_get(connection, trial_id), "new")

    @staticmethod
    def _existing(
        rows: Sequence[sqlite3.Row], email_hash: str, phone_hash: str, now: datetime,
    ) -> Reservation:
        row = rows[0]
        if len(rows) > 1 or row["email_hash"] != email_hash or row["phone_hash"] != phone_hash:
            raise TrialError("CONTACT_ALREADY_USED")
        trial = _from_row(row)
        if trial.state == "creating":
            return Reservation(trial, "in_progress")
        if trial.state in {"cleanup", "deleted"} or trial.is_expired(now):
            raise TrialError("TRIAL_EXPIRED")
        return Reservation(trial, "resume")

    def attach_project(self, trial_id: str, project_id: str) -> bool:
        """Remember the project as soon as it exists, so a crash leaves it cleanable."""
        with self.database.transaction(write=True) as connection:
            return connection.execute(
                "UPDATE trial_sessions SET project_id = ? WHERE id = ? "
                "AND state IN ('creating', 'cleanup')",
                (project_id, trial_id),
            ).rowcount == 1

    def activate(self, trial_id: str, key_id: str, sealed: SealedContact) -> bool:
        """Open the trial and store its contact together: a caller without a code has no trial."""
        with self.database.transaction(write=True) as connection:
            opened = connection.execute(
                "UPDATE trial_sessions SET state = 'default', key_id = ? "
                "WHERE id = ? AND state = 'creating'",
                (key_id, trial_id),
            ).rowcount == 1
            if opened and not _put_contact(connection, trial_id, sealed):
                raise RuntimeError(f"the new trial is not usable trial_id={trial_id}")
            return opened

    def abandon(self, trial_id: str, *, project_removed: bool) -> None:
        """Release the contact after a failed creation; keep the row while a project remains.

        也收 default：啟用那一步可能剛寫進去就逾時，金鑰已經收回，這一列留著的話本人
        重填只會一直拿到失效的金鑰。
        """
        with self.database.transaction(write=True) as connection:
            if project_removed:
                connection.execute(
                    "DELETE FROM trial_sessions WHERE id = ? "
                    "AND state IN ('creating', 'cleanup', 'default')",
                    (trial_id,),
                )
            else:
                _release(connection, trial_id)

    # ── 聯絡資料 ──────────────────────────────────────────

    def save_contact(self, trial_id: str, sealed: SealedContact) -> bool:
        """Keep one sealed contact per trial; the code given out before stops working."""
        with self.database.transaction(write=True) as connection:
            return _put_contact(connection, trial_id, sealed)

    def find_contact(self, code_hash: str, now: datetime) -> tuple[str, SealedContact] | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM trial_contacts AS contact WHERE code_hash = :code_hash "
                f"AND expires_at > :now AND EXISTS ({_USABLE_TRIAL})",
                {"code_hash": code_hash, "now": _iso(now)},
            ).fetchone()
        if row is None:
            return None
        return row["trial_id"], SealedContact(row["code_hash"], row["nonce"], row["ciphertext"])

    def purge_contacts(self, now: datetime) -> int:
        """Delete every contact that can no longer be read."""
        gone = f"expires_at <= :now OR NOT EXISTS ({_USABLE_TRIAL})"
        params = {"now": _iso(now)}
        with self.database.transaction() as connection:
            # 平常沒有東西要刪：每個 process 定時都來看，不必每次佔寫入鎖。
            if connection.execute(
                f"SELECT 1 FROM trial_contacts AS contact WHERE {gone} LIMIT 1", params,
            ).fetchone() is None:
                return 0
        with self.database.transaction(write=True) as connection:
            return connection.execute(
                f"DELETE FROM trial_contacts AS contact WHERE {gone}", params,
            ).rowcount

    # ── 查詢 ──────────────────────────────────────────────

    def get(self, trial_id: str) -> TrialSession | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM trial_sessions WHERE id = ?", (trial_id,),
            ).fetchone()
        return _from_row(row) if row is not None else None

    def by_key(self, key_id: str, now: datetime) -> TrialSession | None:
        """The trial behind a key; an upload whose process died is failed first."""
        query = "SELECT * FROM trial_sessions WHERE key_id = ?"
        with self.database.transaction() as connection:
            row = connection.execute(query, (key_id,)).fetchone()
        if row is None:
            return None
        # 前端每 3 秒查一次：沒有要改的就不佔寫入鎖。
        if row["state"] == "processing" and row["upload_lease_until"] <= _iso(now):
            with self.database.transaction(write=True) as connection:
                _fail_dead_uploads(connection, now)
                row = connection.execute(query, (key_id,)).fetchone()
        return _from_row(row)

    def list_all(self, now: datetime) -> list[TrialSession]:
        """Every trial that still has something to show or clean, newest first."""
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT * FROM trial_sessions
                WHERE state <> 'deleted' AND NOT (state = 'creating' AND created_at > ?)
                ORDER BY created_at DESC, id
                """,
                (_iso(now - CREATING_TIMEOUT),),
            ).fetchall()
        return [_from_row(row) for row in rows]

    def project_ids(self) -> frozenset[str]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT project_id FROM trial_sessions WHERE project_id IS NOT NULL",
            ).fetchall()
        return frozenset(row["project_id"] for row in rows)

    def created_on(self, day: str) -> int:
        with self.database.transaction() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM trial_sessions WHERE created_day = ?", (day,),
            ).fetchone()[0]

    # ── 上傳 ──────────────────────────────────────────────

    def begin_upload(
        self, trial_id: str, *, filename: str, now: datetime, max_attempts: int,
    ) -> str:
        """Take the one upload slot; returns the token every later step must present."""
        token = uuid4().hex
        with self.database.transaction(write=True) as connection:
            _fail_dead_uploads(connection, now)
            taken = connection.execute(
                """
                UPDATE trial_sessions
                SET state = 'processing', upload_attempts = upload_attempts + 1,
                    upload_token = ?, upload_indexing = 0, upload_lease_until = ?,
                    upload_filename = ?, upload_error = NULL
                WHERE id = ? AND state IN ('default', 'failed')
                  AND upload_attempts < ? AND expires_at > ?
                """,
                (token, _iso(now + UPLOAD_LEASE), filename, trial_id, max_attempts, _iso(now)),
            ).rowcount
            trial = _get(connection, trial_id)
        if not taken:
            raise upload_refusal(trial, now, max_attempts)
        return token

    def renew_upload(self, trial_id: str, token: str, now: datetime) -> bool:
        """Extend the lease; False means this attempt was given up and must stop."""
        with self.database.transaction(write=True) as connection:
            return connection.execute(
                "UPDATE trial_sessions SET upload_lease_until = ? "
                "WHERE id = ? AND upload_token = ? AND state = 'processing'",
                (_iso(now + UPLOAD_LEASE), trial_id, token),
            ).rowcount == 1

    def start_indexing(self, trial_id: str, token: str, *, limit: int, now: datetime) -> bool:
        """Take one of the shared indexing places (all processes together)."""
        with self.database.transaction(write=True) as connection:
            _fail_dead_uploads(connection, now)
            if connection.execute(
                "SELECT 1 FROM trial_sessions WHERE id = ? AND upload_token = ?",
                (trial_id, token),
            ).fetchone() is None:
                raise LookupError("this upload attempt was given up")
            return connection.execute(
                """
                UPDATE trial_sessions SET upload_indexing = 1
                WHERE id = ? AND upload_token = ? AND state = 'processing'
                  AND (SELECT COUNT(*) FROM trial_sessions
                       WHERE state = 'processing' AND upload_indexing = 1) < ?
                """,
                (trial_id, token, limit),
            ).rowcount == 1

    def finish_upload(self, trial_id: str, token: str) -> bool:
        """Mark the document ready and point the key at the visitor's own project, together."""
        with self.database.transaction(write=True) as connection:
            done = connection.execute(
                """
                UPDATE trial_sessions
                SET state = 'ready', upload_token = NULL, upload_indexing = 0,
                    upload_lease_until = NULL, upload_error = NULL
                WHERE id = ? AND upload_token = ? AND state = 'processing'
                  AND project_id IS NOT NULL
                """,
                (trial_id, token),
            ).rowcount
            if not done:
                return False
            moved = connection.execute(
                """
                UPDATE embed_keys SET updated_at = ?, project_id =
                    (SELECT project_id FROM trial_sessions WHERE id = ?)
                WHERE key_id = (SELECT key_id FROM trial_sessions WHERE id = ?)
                  AND kind = 'trial'
                """,
                (_iso(datetime.now(TAIPEI_TZ)), trial_id, trial_id),
            ).rowcount
            if moved != 1:
                # 例外會讓整個交易回滾：不能標成完成、回答卻還是公司介紹。
                raise RuntimeError(f"trial key is missing trial_id={trial_id}")
        return True

    def fail_upload(self, trial_id: str, token: str, code: str) -> None:
        with self.database.transaction(write=True) as connection:
            connection.execute(
                """
                UPDATE trial_sessions
                SET state = 'failed', upload_error = ?, upload_token = NULL,
                    upload_indexing = 0, upload_lease_until = NULL
                WHERE id = ? AND upload_token = ? AND state = 'processing'
                """,
                (code, trial_id, token),
            )

    # ── 刪除 ──────────────────────────────────────────────

    def begin_delete(self, trial_id: str, now: datetime) -> TrialSession | None:
        """Stop the key and any later upload; None while something is still writing.

        上傳處理中就刪，Brain 會在刪掉之後又把專案目錄建回來；先擋住，等它做完或失敗再刪。
        """
        with self.database.transaction(write=True) as connection:
            _fail_dead_uploads(connection, now)
            stopped = connection.execute(
                """
                UPDATE trial_sessions SET state = 'cleanup'
                WHERE id = ? AND state NOT IN ('processing', 'deleted')
                  AND NOT (state = 'creating' AND created_at > ?)
                """,
                (trial_id, _iso(now - CREATING_TIMEOUT)),
            ).rowcount
            if not stopped:
                return None
            _drop_contact(connection, trial_id)
            connection.execute(
                "UPDATE embed_keys SET disabled = 1 WHERE key_id = "
                "(SELECT key_id FROM trial_sessions WHERE id = ?)",
                (trial_id,),
            )
            return _get(connection, trial_id)

    def id_for_project(self, project_id: str) -> str | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT id FROM trial_sessions WHERE project_id = ?", (project_id,),
            ).fetchone()
        return row["id"] if row is not None else None

    def mark_deleted(self, trial_id: str, now: datetime) -> bool:
        """Drop the names and the file name, keep the hashes: no second try for this person."""
        with self.database.transaction(write=True) as connection:
            row = connection.execute(
                "SELECT key_id FROM trial_sessions WHERE id = ? AND state <> 'deleted'",
                (trial_id,),
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                "UPDATE embed_keys SET disabled = 1 WHERE key_id = ?", (row["key_id"],),
            )
            connection.execute(
                """
                UPDATE trial_sessions
                SET state = 'deleted', company = NULL, project_name = NULL, project_id = NULL,
                    upload_filename = NULL, upload_error = NULL, upload_token = NULL,
                    upload_indexing = 0, upload_lease_until = NULL, deleted_at = ?
                WHERE id = ?
                """,
                (_iso(now), trial_id),
            )
            _drop_contact(connection, trial_id)
        return True


def upload_refusal(trial: TrialSession, now: datetime, max_attempts: int) -> TrialError:
    if trial.is_expired(now) or trial.state in {"cleanup", "deleted"}:
        return TrialError("TRIAL_EXPIRED")
    if trial.state == "processing":
        return TrialError("UPLOAD_IN_PROGRESS")
    if trial.state == "failed" and trial.upload_attempts >= max_attempts:
        return TrialError("UPLOAD_ATTEMPTS_EXCEEDED")
    return TrialError("ALREADY_UPLOADED")
