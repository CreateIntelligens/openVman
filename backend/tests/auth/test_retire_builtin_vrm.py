"""Upgrading from schema 25 leaves no mascot data behind (26, then 32)."""

from __future__ import annotations

from pathlib import Path

from app.auth.database import AuthDatabase
from app.auth.models import AccountRole
from app.auth.user_repository import UserRepository

RETIRED = ("qqman", "vrm-sample")


def _upgrade_from_25(tmp_path: Path):
    database = AuthDatabase(tmp_path / "accounts.db")
    database.initialize()
    users = UserRepository(database)
    user = users.create(username="kiosk", password_hash="hash", role=AccountRole.USER)
    keeper = users.create(username="keeper", password_hash="hash", role=AccountRole.USER)
    # 模擬升級前：帳號有這些 VRM 的授權、預設指到要拿掉的那個，遷移紀錄停在 25。
    with database.transaction(write=True) as connection:
        for mascot_id in (*RETIRED, "haru-live2d"):
            connection.execute(
                """INSERT INTO resources (
                    resource_type, resource_id, visibility, created_at
                ) VALUES ('avatar_mascot', ?, 'system_public', CURRENT_TIMESTAMP)""",
                (mascot_id,),
            )
        for mascot_id in ("qqman", "haru-live2d"):
            connection.execute(
                """
                INSERT INTO resource_grants (
                    grantee_user_id, resource_type, resource_id, granted_by, created_at
                ) VALUES (?, 'avatar_mascot', ?, NULL, '2026-10-22T00:00:00+00:00')
                """,
                (user.id, mascot_id),
            )
        for account, mascot_id in ((user, "qqman"), (keeper, "haru-live2d")):
            connection.execute(
                """
                INSERT INTO account_defaults(
                    user_id, project_id, character_id, voice_provider, voice_id, mascot_id
                ) VALUES (?, 'proj', 'char', 'edge-tts', 'voice', ?)
                ON CONFLICT(user_id) DO UPDATE SET mascot_id = excluded.mascot_id
                """,
                (account.id, mascot_id),
            )
        connection.execute("DELETE FROM schema_migrations WHERE version = 26")
    database.initialize()
    return database, user, keeper


def test_mascot_resources_and_their_grants_are_removed(tmp_path: Path):
    database, user, _keeper = _upgrade_from_25(tmp_path)

    with database.transaction() as connection:
        mascots = {
            row["resource_id"]
            for row in connection.execute(
                "SELECT resource_id FROM resources WHERE resource_type = 'avatar_mascot'"
            )
        }
        grants = {
            row["resource_id"]
            for row in connection.execute(
                "SELECT resource_id FROM resource_grants WHERE grantee_user_id = ?",
                (user.id,),
            )
        }

    assert mascots == set()
    assert grants == set()


def test_mascot_defaults_are_cleared(tmp_path: Path):
    database, user, keeper = _upgrade_from_25(tmp_path)

    with database.transaction() as connection:
        defaults = {
            row["user_id"]: row["mascot_id"]
            for row in connection.execute("SELECT user_id, mascot_id FROM account_defaults")
        }
        applied = [
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations")
        ]

    assert defaults[user.id] == ""
    assert defaults[keeper.id] == ""
    assert applied.count(26) == 1
