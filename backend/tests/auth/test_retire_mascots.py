"""Upgrade a populated pre-32 account database without changing its layout."""

from app.auth.database import AuthDatabase
from app.auth.models import AccountRole
from app.auth.user_repository import UserRepository


def test_retire_mascots_preserves_other_resources(tmp_path):
    db = AuthDatabase(tmp_path / "accounts.db")
    db.initialize()
    user = UserRepository(db).create(
        username="operator", password_hash="hash", role=AccountRole.ADMIN
    )
    with db.transaction(write=True) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 32")
        conn.execute(
            """INSERT INTO resources (
                resource_type, resource_id, visibility, created_at
            ) VALUES ('project', 'p', 'system_public', CURRENT_TIMESTAMP)"""
        )
        for kind in ("avatar_mascot", "avatar_character"):
            conn.execute(
                """INSERT INTO resources (
                    resource_type, resource_id, visibility, created_at
                ) VALUES (?, 'same', 'system_public', CURRENT_TIMESTAMP)""",
                (kind,),
            )
            conn.execute(
                """INSERT INTO resource_grants (
                    grantee_user_id, resource_type, resource_id, created_at
                ) VALUES (?, ?, 'same', CURRENT_TIMESTAMP)""",
                (user.id, kind),
            )
            conn.execute(
                """INSERT INTO admin_resource_scopes (
                    admin_user_id, resource_type, resource_id, created_at
                ) VALUES (?, ?, 'same', CURRENT_TIMESTAMP)""",
                (user.id, kind),
            )
            conn.execute(
                """INSERT INTO project_resource_assignments (
                    project_id, resource_type, resource_id, assigned_at
                ) VALUES ('p', ?, 'same', CURRENT_TIMESTAMP)""",
                (kind,),
            )
        conn.execute(
            """INSERT INTO account_defaults (
                user_id, project_id, character_id, voice_provider, voice_id,
                mascot_id, background_id
            ) VALUES (?, 'p', 'same', 'tts', 'v', 'same', 'dark')""",
            (user.id,),
        )
        conn.execute(
            """INSERT INTO project_policies (
                project_id, default_character_id, default_mascot_id,
                allowed_mascots_json, updated_at
            ) VALUES ('p', 'same', 'same', '["same"]', CURRENT_TIMESTAMP)"""
        )

    db.initialize()
    db.initialize()
    with db.transaction() as conn:
        for table in (
            "resources", "resource_grants", "admin_resource_scopes",
            "project_resource_assignments",
        ):
            rows = conn.execute(
                f"SELECT resource_type FROM {table} WHERE resource_id = 'same'"
            )
            assert [row[0] for row in rows] == ["avatar_character"]
        assert tuple(conn.execute(
            """SELECT mascot_id, character_id, background_id
               FROM account_defaults WHERE user_id = ?""", (user.id,)
        ).fetchone()) == ("", "same", "dark")
        assert tuple(conn.execute(
            """SELECT default_mascot_id, allowed_mascots_json,
                      default_character_id FROM project_policies
               WHERE project_id = 'p'"""
        ).fetchone()) == (None, "[]", "same")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_rows_written_by_a_rolled_back_release_are_cleared_again(tmp_path):
    # 回退到舊版會重新登記 Haru；第 32 版已記過，升回來仍要清掉，不然帳號清單 500。
    db = AuthDatabase(tmp_path / "accounts.db")
    db.initialize()
    with db.transaction(write=True) as conn:
        conn.execute(
            """INSERT INTO resources (
                resource_type, resource_id, visibility, created_at
            ) VALUES ('avatar_mascot', 'haru-live2d', 'system_public',
                      CURRENT_TIMESTAMP)"""
        )

    db.initialize()

    with db.transaction() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM resources WHERE resource_type = 'avatar_mascot'"
        ).fetchone()[0] == 0
