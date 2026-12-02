"""SQLite-backed session store with inflight guard and dedup."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from config import get_settings
from infra.datetime_utils import normalize_iso_timestamp, utc_now_iso
from infra.file_lock import file_lock
from memory.language_detect import (
    LANGUAGES,
    detect_language,
    refine_language_in_background,
)
from personas.personas import normalize_persona_id


_to_simplified: Any = None


_SCHEMA_VERSION = 1


def search_fold(text: str | None) -> str:
    """Normalize text for history search: Simplified Chinese, lower case."""
    global _to_simplified
    if _to_simplified is None:
        import opencc

        _to_simplified = opencc.OpenCC("t2s")
    return _to_simplified.convert(text or "").lower()


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _decode_metadata(raw: str | None) -> dict[str, Any] | None:
    """Decode a stored metadata JSON blob; return None if empty or invalid."""
    if raw is None or raw == "":
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(value, dict):
        return value
    return None


def _validate_persona_match(existing_raw: str | None, expected: str) -> None:
    """Raise if a session's persona doesn't match the expected one."""
    existing = normalize_persona_id(str(existing_raw or "default"))
    if existing != normalize_persona_id(expected):
        raise ValueError("session_id 已綁定其他 persona")


def _local_date_to_utc_iso(
    date_str: str | None,
    *,
    end_of_day: bool = False,
) -> str | None:
    """把前端傳來的本地時間邊界轉成 UTC ISO 字串。

    純日期 (YYYY-MM-DD) 會補成當天的起訖秒；帶時間的值則尊重使用者指定的
    時分秒，只在省略秒數時補滿邊界，讓區間篩選可以精確到秒。
    """
    if not date_str:
        return None

    value = date_str.strip().replace("T", " ")
    boundary_time = "23:59:59" if end_of_day else "00:00:00"
    if " " not in value:
        value = f"{value} {boundary_time}"
    elif value.count(":") == 1:
        value = f"{value}:{'59' if end_of_day else '00'}"

    try:
        local_datetime = datetime.strptime(
            value,
            "%Y-%m-%d %H:%M:%S",
        ).replace(tzinfo=ZoneInfo("Asia/Taipei"))
    except ValueError:
        return None
    return local_datetime.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(slots=True)
class SessionMessage:
    role: str
    content: str
    created_at: str
    metadata: dict[str, Any] | None = None


@dataclass(slots=True)
class SessionState:
    session_id: str
    persona_id: str
    created_at: str
    updated_at: str
    messages: list[SessionMessage]


class InflightError(RuntimeError):
    """Raised when a session already has an in-flight generation."""


class DuplicateMessageError(RuntimeError):
    """Raised when a duplicate message is submitted within the dedup window."""


_DEDUP_WINDOW_SECONDS = 5.0


def _message_language(
    role: str, content: str, language: str | None, default_language: str,
) -> tuple[str | None, str | None]:
    """Return (language to store, language the caller supplied)."""
    # 呼叫端（例如 ASR 聽出是台語）給了語言就直接用，不再規則判斷、不問 Jev。
    given = language if role == "user" and language in LANGUAGES else None
    # default_language 是專案主要語言：「hi」這類判斷不出來的短句歸它。
    if given or role != "user":
        return given, given
    return detect_language(content, default_language), None


def _insert_message_locked(
    conn: sqlite3.Connection, session_id: str, role: str, content: str,
    now: str, metadata: dict[str, Any] | None, language: str | None,
) -> int:
    encoded = json.dumps(metadata, ensure_ascii=False) if metadata else None
    cursor = conn.execute(
        "INSERT INTO messages(session_id, role, content, created_at, metadata, language) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (session_id, role, content, now, encoded, language),
    )
    message_id = int(cursor.lastrowid or 0)
    # 開啟者只在這筆紀錄第一次建立時跟著 sessions 帶過來；之後誰續接都不改。
    conn.execute(
        "INSERT OR IGNORE INTO conversations(session_id, persona_id, created_at, updated_at, owner) "
        "SELECT session_id, persona_id, created_at, updated_at, owner FROM sessions WHERE session_id = ?",
        (session_id,),
    )
    conn.execute(
        "UPDATE conversations SET updated_at = ? WHERE session_id = ?", (now, session_id),
    )
    # 沿用 messages 的 id：之後更新語言或 metadata 才對得到同一則。
    conn.execute(
        "INSERT INTO conversation_messages"
        "(id, session_id, role, content, created_at, metadata, language) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (message_id, session_id, role, content, now, encoded, language),
    )
    return message_id


def _prune_messages_locked(conn: sqlite3.Connection, session_id: str) -> None:
    """Keep only the newest messages of a session, like the history window."""
    conn.execute(
        "DELETE FROM messages WHERE session_id = ? AND id NOT IN "
        "(SELECT id FROM messages WHERE session_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?)",
        (session_id, session_id, max(get_settings().max_session_rounds * 2, 20)),
    )


def _read_messages(
    conn: sqlite3.Connection,
    session_table: str,
    message_table: str,
    session_id: str,
    persona_id: str | None,
) -> list[dict[str, str]]:
    # Validate session exists and persona matches, but don't create
    row = conn.execute(
        f"SELECT persona_id FROM {session_table} WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return []
    if persona_id is not None:
        _validate_persona_match(row[0], persona_id)
    rows = conn.execute(
        f"""
        SELECT role, content, created_at, metadata
        FROM {message_table}
        WHERE session_id = ?
        ORDER BY created_at ASC, id ASC
        """,
        (session_id,),
    ).fetchall()
    return [
        asdict(
            SessionMessage(
                role=row[0],
                content=row[1],
                created_at=normalize_iso_timestamp(row[2]),
                metadata=_decode_metadata(row[3]),
            )
        )
        for row in rows
    ]


class SessionStore:
    """Persist chat sessions in SQLite so they survive process restarts.

    Provides three concurrency guards for WebSocket sessions:

    * **Inflight guard** — ``acquire_inflight`` / ``release_inflight`` ensure
      only one generation runs per session at a time.
    * **Dedup window** — ``check_dedup`` rejects identical messages submitted
      within a short time window.
    * **Interrupt-safe reset** — ``interrupt_session`` releases the inflight
      lock and clears pending state so the session can accept new input.
    """

    def __init__(self, db_path: str | None = None) -> None:
        cfg = get_settings()
        self._db_path = Path(db_path or cfg.session_db_resolved_path).expanduser()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        with file_lock(self._db_path):
            self._init_db()

        # Inflight guard: per-session lock (session_id → threading.Lock)
        self._inflight_locks: dict[str, threading.Lock] = {}
        self._inflight_meta_lock = Lock()

        # Dedup window: session_id → (message_hash, monotonic_timestamp)
        self._dedup_cache: dict[str, tuple[int, float]] = {}
        self._dedup_lock = Lock()

    def get_or_create_session(
        self,
        session_id: str,
        persona_id: str = "default",
        owner: str = "",
    ) -> SessionState:
        """*owner* is the caller (``user:<id>``…), recorded only if this call creates the session."""
        with self._lock:
            self._prune_expired_sessions_locked()
            now = utc_now_iso()
            persona_key = normalize_persona_id(persona_id)
            with self._connect() as conn:
                self._ensure_session_persona_locked(
                    conn, session_id, persona_key, now, owner=owner,
                )
                conn.commit()
                return self._load_session_locked(conn, session_id)

    def append_message(
        self,
        session_id: str,
        persona_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        language: str | None = None,
        default_language: str = "zh",
        owner: str = "",
    ) -> tuple[SessionState, int]:
        """*owner* is recorded only if this call (re)creates the live row, as in get_or_create_session."""
        now = utc_now_iso()
        persona_key = normalize_persona_id(persona_id)
        language, given_language = _message_language(
            role, content, language, default_language,
        )

        with self._lock:
            self._prune_expired_sessions_locked()
            with self._connect() as conn:
                self._ensure_session_persona_locked(
                    conn, session_id, persona_key, now, owner=owner,
                )
                message_id = _insert_message_locked(
                    conn, session_id, role, content, now, metadata, language,
                )
                _prune_messages_locked(conn, session_id)
                conn.commit()
                state = self._load_session_locked(conn, session_id)
        if language is not None and given_language is None:
            refine_language_in_background(
                content,
                language,
                lambda refined: self.update_message_language(message_id, refined),
            )
        return state, message_id

    def list_user_messages_without_language(self) -> list[tuple[int, str]]:
        """Rows written before messages.language existed (for one-off backfill)."""
        with self._lock:
            with self._connect() as conn:
                return [
                    (int(row[0]), str(row[1]))
                    for row in conn.execute(
                        "SELECT id, content FROM conversation_messages WHERE role = 'user' AND language IS NULL ORDER BY id",
                    ).fetchall()
                ]

    def register_chat_turn(
        self, session_id: str, persona_id: str, owner: str,
        turn_id: str, revision: int,
    ) -> bool:
        """Advance a pending turn without allowing reordered requests to win."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 回合登記常是這段對話的第一個寫入：開啟者要在這裡就記上。
            self._ensure_session_persona_locked(
                conn, session_id, normalize_persona_id(persona_id), owner=owner,
            )
            row = conn.execute(
                "SELECT revision, accepted FROM chat_turns "
                "WHERE session_id = ? AND owner = ? AND turn_id = ?",
                (session_id, owner, turn_id),
            ).fetchone()
            if row and (revision <= row[0] or row[1]):
                return False
            conn.execute(
                "INSERT INTO chat_turns "
                "(session_id, owner, turn_id, revision) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(session_id, owner, turn_id) DO UPDATE SET "
                "revision = excluded.revision, payload = NULL",
                (session_id, owner, turn_id, revision),
            )
            # Keep receipts bounded like history. Late generation results whose
            # receipt has expired cannot stage or accept their response.
            conn.execute(
                "DELETE FROM chat_turns WHERE session_id = ? AND rowid NOT IN "
                "(SELECT rowid FROM chat_turns WHERE session_id = ? "
                "ORDER BY rowid DESC LIMIT ?)",
                (session_id, session_id,
                 max(get_settings().max_session_rounds * 2, 20)),
            )
            return True

    def stage_chat_turn(
        self, session_id: str, owner: str, turn_id: str,
        revision: int, payload: dict[str, Any],
    ) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE chat_turns SET payload = ? "
                "WHERE session_id = ? AND owner = ? AND turn_id = ? "
                "AND revision = ? AND accepted = 0",
                (json.dumps(payload, ensure_ascii=False), session_id,
                 owner, turn_id, revision),
            )
            return cursor.rowcount == 1

    def accept_chat_turn(
        self, session_id: str, persona_id: str, owner: str,
        turn_id: str, revision: int, default_language: str = "zh",
    ) -> tuple[dict[str, Any], tuple[int, int] | None] | None:
        """Check revision and persist both messages in one cross-worker transaction.

        An accepted response cannot be merged later. A repeated acknowledgement
        returns the payload without duplicating history or memory side effects.
        """
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revision, payload, accepted FROM chat_turns "
                "WHERE session_id = ? AND owner = ? AND turn_id = ?",
                (session_id, owner, turn_id),
            ).fetchone()
            if not row or row[0] != revision or not row[1]:
                return None
            payload = json.loads(row[1])
            if normalize_persona_id(
                payload["context"]["persona_id"]
            ) != normalize_persona_id(persona_id):
                return None
            if row[2]:
                return payload, None
            now = utc_now_iso()
            self._ensure_session_persona_locked(
                conn, session_id, normalize_persona_id(persona_id), now, owner=owner,
            )
            context = payload["context"]
            speech_language = context["request_context"].get(
                "metadata", {},
            ).get("speech_language")
            input_language = context.get("input_language")
            user_language, given_language = _message_language(
                "user", context["user_message"],
                input_language if isinstance(input_language, str) else
                speech_language if isinstance(speech_language, str) else None,
                default_language,
            )
            assistant_meta = {
                key: value
                for key, value in payload["response"]["history"][-1].items()
                if key not in {"role", "content"}
            }
            ids = [
                _insert_message_locked(
                    conn, session_id, "user", context["user_message"], now,
                    None, user_language,
                ),
                _insert_message_locked(
                    conn, session_id, "assistant", payload["response"]["reply"],
                    now, assistant_meta or None, None,
                ),
            ]
            _prune_messages_locked(conn, session_id)
            conn.execute(
                "UPDATE chat_turns SET accepted = 1 WHERE session_id = ? "
                "AND owner = ? AND turn_id = ?",
                (session_id, owner, turn_id),
            )
        if given_language is None and user_language is not None:
            refine_language_in_background(
                context["user_message"], user_language,
                lambda refined: self.update_message_language(ids[0], refined),
            )
        return payload, (ids[0], ids[1])

    def update_message_language(self, message_id: int, language: str) -> None:
        with self._lock:
            with self._connect() as conn:
                for table in ("messages", "conversation_messages"):
                    conn.execute(
                        f"UPDATE {table} SET language = ? WHERE id = ?",
                        (language, message_id),
                    )
                conn.commit()

    def update_message_metadata(
        self, message_id: int, metadata: dict[str, Any]
    ) -> None:
        """Merge ``metadata`` into the existing message metadata."""
        if message_id <= 0 or not metadata:
            return
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT metadata FROM conversation_messages WHERE id = ?",
                    (message_id,),
                ).fetchone()
                if row is None:
                    return
                existing = json.loads(row[0]) if row[0] else {}
                existing.update(metadata)
                encoded = json.dumps(existing, ensure_ascii=False)
                for table in ("messages", "conversation_messages"):
                    conn.execute(
                        f"UPDATE {table} SET metadata = ? WHERE id = ?",
                        (encoded, message_id),
                    )
                conn.commit()

    def list_messages(
        self,
        session_id: str,
        persona_id: str | None = None,
    ) -> list[dict[str, str]]:
        """Live context for prompts: pruned by age and capped by rounds."""
        with self._lock:
            self._prune_expired_sessions_locked()
            with self._connect() as conn:
                return _read_messages(conn, "sessions", "messages", session_id, persona_id)

    def list_conversation_messages(
        self,
        session_id: str,
        persona_id: str | None = None,
    ) -> list[dict[str, str]]:
        """The full record for history views and exports; never expires."""
        with self._lock:
            with self._connect() as conn:
                return _read_messages(
                    conn, "conversations", "conversation_messages", session_id, persona_id,
                )

    def snapshot_sessions(self) -> list[dict[str, Any]]:
        """Read backup summaries and messages from one SQLite snapshot.

        Backup reads must not run the chat history's expiry cleanup. One SELECT
        also keeps message counts and contents consistent with concurrent writes.
        """
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT s.session_id, s.persona_id, s.created_at, s.updated_at,
                           m.role, m.content, m.created_at, m.metadata, m.language
                    FROM conversations s
                    JOIN conversation_messages m ON m.session_id = s.session_id
                    ORDER BY s.updated_at DESC, s.session_id,
                             m.created_at ASC, m.id ASC
                    """
                ).fetchall()

        sessions: dict[str, dict[str, Any]] = {}
        for row in rows:
            session = sessions.setdefault(row[0], {
                "session_id": row[0],
                "persona_id": row[1],
                "created_at": normalize_iso_timestamp(row[2]),
                "updated_at": normalize_iso_timestamp(row[3]),
                "message_count": 0,
                "last_message_preview": "",
                "language": detect_language(""),
                "messages": [],
            })
            session["messages"].append(asdict(SessionMessage(
                role=row[4],
                content=row[5],
                created_at=normalize_iso_timestamp(row[6]),
                metadata=_decode_metadata(row[7]),
            )))
            session["message_count"] += 1
            session["last_message_preview"] = (row[5] or "")[:120]
            if row[4] == "user":
                session["language"] = row[8] or detect_language(row[5] or "")
        return list(sessions.values())

    def get_session_updated_at(
        self,
        session_id: str,
        persona_id: str | None = None,
    ) -> str | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT persona_id, updated_at
                    FROM sessions
                    WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
                if row is None:
                    return None
                if persona_id is not None:
                    _validate_persona_match(row[0], persona_id)
                return normalize_iso_timestamp(row[1])

    def list_sessions(
        self,
        persona_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        search: str | None = None,
        language: str | None = None,
    ) -> list[dict[str, object]]:
        """List sessions that have at least one message, matching optional filters.

        ``language`` 以最後一則使用者訊息判斷（見 memory.language_detect），
        使用者中途換語言時以最新的為準。
        """
        utc_from = _local_date_to_utc_iso(date_from)
        utc_to = _local_date_to_utc_iso(date_to, end_of_day=True)
        search_text = search.strip() if search else ""

        with self._lock:
            with self._connect() as conn:
                base_sql = """
                    SELECT
                        s.session_id,
                        s.persona_id,
                        s.created_at,
                        s.updated_at,
                        (SELECT COUNT(*) FROM conversation_messages m WHERE m.session_id = s.session_id) AS message_count,
                        (SELECT m.content FROM conversation_messages m WHERE m.session_id = s.session_id ORDER BY m.created_at DESC, m.id DESC LIMIT 1) AS last_message_preview,
                        (SELECT m.content FROM conversation_messages m WHERE m.session_id = s.session_id AND m.role = 'user' ORDER BY m.created_at DESC, m.id DESC LIMIT 1) AS last_user_message,
                        (SELECT m.language FROM conversation_messages m WHERE m.session_id = s.session_id AND m.role = 'user' ORDER BY m.created_at DESC, m.id DESC LIMIT 1) AS last_user_language
                    FROM conversations s
                    WHERE EXISTS (SELECT 1 FROM conversation_messages m WHERE m.session_id = s.session_id)
                """
                params: list[Any] = []
                if persona_id:
                    base_sql += " AND s.persona_id = ?"
                    params.append(normalize_persona_id(persona_id))

                if utc_from:
                    base_sql += " AND s.created_at >= ?"
                    params.append(utc_from)

                if utc_to:
                    base_sql += " AND s.created_at <= ?"
                    params.append(utc_to)

                # 空白分開的每個詞都要在這個 session 出現（不限同一則、不管順序），
                # 兩邊都轉成簡體小寫再比，繁簡與「污／汙」「後台／後臺」這類異體字互通。
                for term in search_text.split():
                    base_sql += """ AND EXISTS (
                        SELECT 1 FROM conversation_messages m
                        WHERE m.session_id = s.session_id
                          AND search_fold(m.content) LIKE ? ESCAPE '\\'
                    )"""
                    params.append(f"%{_escape_like(search_fold(term))}%")

                base_sql += " ORDER BY s.updated_at DESC"

                sessions = [
                    {
                        "session_id": row[0],
                        "persona_id": row[1],
                        "created_at": normalize_iso_timestamp(row[2]),
                        "updated_at": normalize_iso_timestamp(row[3]),
                        "message_count": row[4],
                        "last_message_preview": (row[5] or "")[:120],
                        "language": row[7] or detect_language(row[6] or ""),
                    }
                    for row in conn.execute(base_sql, params).fetchall()
                ]
        if language:
            sessions = [s for s in sessions if s["language"] == language]
        return sessions

    def delete_session(self, session_id: str) -> bool:
        """Delete a session everywhere: live state and the record (CASCADE)."""
        with self._lock:
            with self._connect() as conn:
                deleted = False
                for table in ("sessions", "conversations"):
                    cursor = conn.execute(
                        f"DELETE FROM {table} WHERE session_id = ?",
                        (session_id,),
                    )
                    deleted = cursor.rowcount > 0 or deleted
                conn.commit()
        if deleted:
            self._cleanup_session_memory(session_id)
        return deleted

    def delete_owned_by(self, owners: Iterable[str]) -> list[str]:
        """Delete every conversation started by one of *owners* in one transaction; returns the ids.

        以對話紀錄的開啟者為準；sessions 那一列只在還沒有對話紀錄時才算數（開了沒講話）。
        即時狀態那一列若已被別人用同一個 id 重建（開啟者不同且不是 NULL），整個 id 都不碰：
        不能因為紀錄是自己的就刪掉別人正在用的對話。選與刪在同一個寫入交易裡，
        中間不會有人插進來改開啟者。
        """
        wanted = sorted({owner.strip() for owner in owners if owner and owner.strip()})
        if not wanted:
            return []
        marks = ",".join("?" for _ in wanted)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session_ids = [
                str(row[0])
                for row in conn.execute(
                    f"""
                    WITH owned(session_id) AS (
                        SELECT session_id FROM conversations WHERE owner IN ({marks})
                        UNION
                        SELECT session_id FROM sessions WHERE owner IN ({marks})
                          AND NOT EXISTS (SELECT 1 FROM conversations c
                                          WHERE c.session_id = sessions.session_id)
                    )
                    SELECT session_id FROM owned
                    WHERE NOT EXISTS (
                        SELECT 1 FROM sessions s
                        WHERE s.session_id = owned.session_id
                          AND s.owner IS NOT NULL AND s.owner NOT IN ({marks})
                    )
                    ORDER BY session_id
                    """,
                    (*wanted, *wanted, *wanted),
                ).fetchall()
            ]
            # messages、chat_turns、conversation_messages 靠外鍵 CASCADE 一起刪
            # （_connect 開了 foreign_keys）。
            for table in ("sessions", "conversations"):
                conn.executemany(
                    f"DELETE FROM {table} WHERE session_id = ?",
                    [(session_id,) for session_id in session_ids],
                )
        for session_id in session_ids:
            self._cleanup_session_memory(session_id)
        return session_ids

    # ------------------------------------------------------------------
    # Inflight guard
    # ------------------------------------------------------------------

    def acquire_inflight(self, session_id: str) -> None:
        """Mark a session as having an active generation.

        Raises ``InflightError`` if the session already has one running.
        This is non-blocking — it fails immediately rather than waiting.
        """
        lock = self._get_inflight_lock(session_id)
        acquired = lock.acquire(blocking=False)
        if not acquired:
            raise InflightError(f"session {session_id} 已有進行中的回應，請稍候")

    def release_inflight(self, session_id: str) -> None:
        """Release the inflight lock for a session.

        Safe to call even if not currently held (e.g. after interrupt).
        """
        lock = self._get_inflight_lock(session_id)
        try:
            lock.release()
        except RuntimeError:
            pass  # already released

    def _get_inflight_lock(self, session_id: str) -> threading.Lock:
        with self._inflight_meta_lock:
            if session_id not in self._inflight_locks:
                self._inflight_locks[session_id] = threading.Lock()
            return self._inflight_locks[session_id]

    # ------------------------------------------------------------------
    # Dedup window
    # ------------------------------------------------------------------

    def check_dedup(self, session_id: str, text: str) -> None:
        """Reject duplicate messages within the dedup window.

        Raises ``DuplicateMessageError`` if the same text was submitted
        to this session within the last ``_DEDUP_WINDOW_SECONDS`` seconds.
        """
        msg_hash = hash(text)
        now = monotonic()

        with self._dedup_lock:
            prev = self._dedup_cache.get(session_id)
            if prev is not None:
                prev_hash, prev_time = prev
                if prev_hash == msg_hash and (now - prev_time) < _DEDUP_WINDOW_SECONDS:
                    raise DuplicateMessageError(f"session {session_id} 重複訊息已忽略")
            self._dedup_cache[session_id] = (msg_hash, now)

    # ------------------------------------------------------------------
    # Interrupt-safe reset
    # ------------------------------------------------------------------

    def interrupt_session(self, session_id: str) -> None:
        """Reset a session to accept new input after an interrupt.

        Releases the inflight lock and clears the dedup cache entry so
        the interrupted text can be resubmitted immediately.
        """
        self.release_inflight(session_id)
        with self._dedup_lock:
            self._dedup_cache.pop(session_id, None)

    def set_recall_disabled(self, session_id: str, disabled: bool) -> None:
        """Persist the per-session recall toggle."""
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE sessions SET recall_disabled = ? WHERE session_id = ?",
                    (1 if disabled else 0, session_id),
                )
                conn.commit()

    def is_recall_disabled(self, session_id: str) -> bool:
        """Check whether auto recall is disabled for *session_id*."""
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT recall_disabled FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                return bool(row and row[0])

    def _cleanup_session_memory(self, session_id: str) -> None:
        """Remove in-memory state for a deleted/expired session."""
        with self._inflight_meta_lock:
            self._inflight_locks.pop(session_id, None)
        with self._dedup_lock:
            self._dedup_cache.pop(session_id, None)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    persona_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "persona_id" not in columns:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "recall_disabled" not in columns:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN recall_disabled INTEGER NOT NULL DEFAULT 0"
                )
            # 開啟者（user:<id>、api_key:<id>…）；這欄加上之前的對話一律留 NULL。
            if "owner" not in columns:
                conn.execute("ALTER TABLE sessions ADD COLUMN owner TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
                )
                """
            )
            message_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()
            }
            if "metadata" not in message_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN metadata TEXT")
            # 只有使用者訊息有值；舊訊息留 NULL，列表時再用規則補算。
            if "language" not in message_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN language TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_session_created_at ON messages(session_id, created_at, id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_turns (
                    session_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    payload TEXT,
                    accepted INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(session_id, owner, turn_id),
                    FOREIGN KEY(session_id) REFERENCES sessions(session_id)
                        ON DELETE CASCADE
                )
                """
            )
            # 對話紀錄與進行中的狀態分開：上面的表給模型當上下文，會到期、有輪數上限；
            # 這兩張是後台查詢、匯出與備份的來源，只有明確刪除才會消失。
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    session_id TEXT PRIMARY KEY,
                    persona_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    metadata TEXT,
                    language TEXT,
                    FOREIGN KEY(session_id) REFERENCES conversations(session_id)
                        ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_messages_session_created_at "
                "ON conversation_messages(session_id, created_at, id)"
            )
            conversation_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()
            }
            if "owner" not in conversation_columns:
                conn.execute("ALTER TABLE conversations ADD COLUMN owner TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations(owner)"
            )
            conn.commit()
            self._backfill_conversations_once(conn)

    @staticmethod
    def _backfill_conversations_once(conn: sqlite3.Connection) -> None:
        """Copy existing rows into the record, before any cleanup can remove them."""
        if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO conversations(session_id, persona_id, created_at, updated_at) "
            "SELECT session_id, persona_id, created_at, updated_at FROM sessions s "
            "WHERE EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.session_id)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO conversation_messages"
            "(id, session_id, role, content, created_at, metadata, language) "
            "SELECT id, session_id, role, content, created_at, metadata, language FROM messages"
        )
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        # 一批人同時講完時，16 個 worker 的寫入會排隊搶鎖；SQLite 的等待不保證先來先拿，
        # 5 秒時排在後面的寫入會被餓到失敗（2026-11-17 實測同時 128 輪約 4% 失敗，
        # 改 30 秒後 0 失敗、最久等約 1.3 秒）。每筆寫入都很短，寧可多等不要丟對話。
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.create_function("search_fold", 1, search_fold, deterministic=True)
        return conn

    def _load_session_locked(
        self, conn: sqlite3.Connection, session_id: str
    ) -> SessionState:
        """Load a session that is known to exist (called after _ensure_session_persona_locked)."""
        row = conn.execute(
            "SELECT session_id, persona_id, created_at, updated_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()

        messages = [
            SessionMessage(
                role=msg[0],
                content=msg[1],
                created_at=msg[2],
                metadata=_decode_metadata(msg[3]),
            )
            for msg in conn.execute(
                "SELECT role, content, created_at, metadata FROM messages WHERE session_id = ? ORDER BY created_at ASC, id ASC",
                (session_id,),
            ).fetchall()
        ]
        return SessionState(
            session_id=row[0],
            persona_id=normalize_persona_id(str(row[1] or "default")),
            created_at=normalize_iso_timestamp(row[2]),
            updated_at=normalize_iso_timestamp(row[3]),
            messages=messages,
        )

    def _ensure_session_persona_locked(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        persona_id: str,
        now: str | None = None,
        *,
        owner: str = "",
    ) -> None:
        timestamp = now or utc_now_iso()
        # Claim the session before reading its persona. A SELECT then INSERT
        # races when separate workers see the same new session simultaneously.
        # 開啟者只在真的建立這一列時寫入；已存在的對話不會因為別人續接就換主人，
        # 否則壓測帳號帶著舊 session_id 進來，關閉時會把別人的對話一起刪掉。
        conn.execute(
            "INSERT OR IGNORE INTO sessions"
            "(session_id, persona_id, created_at, updated_at, owner) VALUES (?, ?, ?, ?, ?)",
            (session_id, persona_id, timestamp, timestamp, owner or None),
        )
        row = conn.execute(
            "SELECT persona_id FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        _validate_persona_match(row[0], persona_id)
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (timestamp, session_id),
        )

    def _prune_expired_sessions_locked(self) -> None:
        cfg = get_settings()
        expiry = datetime.now(UTC) - timedelta(minutes=cfg.max_session_ttl_minutes)
        with self._connect() as conn:
            # Collect session IDs to prune before deleting
            expired_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT session_id FROM sessions WHERE updated_at < ?",
                    (expiry.isoformat(timespec="seconds"),),
                ).fetchall()
            ]
            empty_cutoff = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(
                timespec="seconds"
            )
            empty_ids = [
                row[0]
                for row in conn.execute(
                    """
                    SELECT session_id FROM sessions
                    WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = sessions.session_id)
                      AND updated_at < ?
                    """,
                    (empty_cutoff,),
                ).fetchall()
            ]
            pruned_ids = set(expired_ids) | set(empty_ids)
            if expired_ids:
                conn.execute(
                    "DELETE FROM sessions WHERE updated_at < ?",
                    (expiry.isoformat(timespec="seconds"),),
                )
            if empty_ids:
                conn.execute(
                    """
                    DELETE FROM sessions
                    WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = sessions.session_id)
                      AND updated_at < ?
                    """,
                    (empty_cutoff,),
                )
            conn.commit()
        # Clean up in-memory state outside the DB lock
        for sid in pruned_ids:
            self._cleanup_session_memory(sid)
