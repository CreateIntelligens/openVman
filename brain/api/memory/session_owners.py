"""Delete the conversations a given set of callers started (load test cleanup)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable


def delete_owned_locked(conn: sqlite3.Connection, owners: Iterable[str]) -> list[str]:
    """Select and delete, in one write transaction, the session ids *owners* started.

    The caller holds the store lock and commits by leaving the connection's context.

    以對話紀錄的開啟者為準；sessions 那一列只在還沒有對話紀錄時才算數（開了沒講話）。
    即時狀態那一列若已被別人用同一個 id 重建（開啟者不同且不是 NULL），整個 id 都不碰：
    不能因為紀錄是自己的就刪掉別人正在用的對話。選與刪在同一個寫入交易裡，
    中間不會有人插進來改開啟者。
    """
    wanted = sorted({owner.strip() for owner in owners if owner and owner.strip()})
    if not wanted:
        return []
    marks = ",".join("?" for _ in wanted)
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
    return session_ids
