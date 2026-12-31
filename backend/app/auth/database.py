"""SQLite connection setup and idempotent auth schema migrations."""

from __future__ import annotations

import atexit
import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .models import ROOT_USERNAME
from .schema_migrations import (
    _MOUTH_ENGINE_ACCESS_MIGRATION_NAME,
    _MOUTH_ENGINE_ACCESS_SCHEMA_VERSION,
    _ACCOUNT_ASR_PROVIDER_SCHEMA_VERSION,
    _ADMIN_PORTAL_ACCESS_MIGRATION_NAME,
    _ADMIN_PORTAL_ACCESS_SCHEMA_VERSION,
    _ASR_ENGINE_RESOURCE_MIGRATION_NAME,
    _ASR_ENGINE_RESOURCE_SCHEMA_VERSION,
    _ASR_ENGINE_RESOURCES_TABLE,
    _KIOSK_MIGRATION_NAME,
    _KIOSK_SCHEMA_VERSION,
    _AI_CLEANUP_ACCESS_MIGRATION_NAME,
    _AI_CLEANUP_ACCESS_SCHEMA_VERSION,
    _LAST_LOGIN_MIGRATION_NAME,
    _LAST_LOGIN_SCHEMA_VERSION,
    _LOADTEST_CLEANUP_MIGRATION_NAME,
    _LOADTEST_CLEANUP_SCHEMA_VERSION,
    _LOADTEST_MIGRATION_NAME,
    _LOADTEST_SCHEMA_VERSION,
    _LOADTEST_STATEMENTS,
    _MIGRATIONS,
    _PROJECT_RESOURCE_ASSIGNMENTS_TABLE,
    _PROJECT_RESOURCE_SCOPE_MIGRATION_NAME,
    _PROJECT_RESOURCE_SCOPE_RESOURCES_TABLE,
    _PROJECT_ENGINE_ORDER_MIGRATION_NAME,
    _PROJECT_ENGINE_ORDER_SCHEMA_VERSION,
    _PROJECT_RESOURCE_SCOPE_SCHEMA_VERSION,
    _RETIRE_MASCOTS_SCHEMA_VERSION,
    _RETIRE_MASCOTS_STATEMENTS,
    _ROOT_ACCOUNT_MIGRATION_NAME,
    _ROOT_ACCOUNT_SCHEMA_VERSION,
    _TEMPORARY_USERNAME_MIGRATION_NAME,
    _TEMPORARY_USERNAME_SCHEMA_VERSION,
    _TRIAL_CONTACT_MIGRATION_NAME,
    _TRIAL_CONTACT_SCHEMA_VERSION,
    _TRIAL_CONTACT_STATEMENTS,
    _TRIAL_MIGRATION_NAME,
    _TRIAL_SCHEMA_VERSION,
    _TRIAL_STATEMENTS,
    _WEB_SEARCH_ACCESS_MIGRATION_NAME,
    _WEB_SEARCH_ACCESS_SCHEMA_VERSION,
)

_BUSY_TIMEOUT_MS = 5000


class AuthDatabase:
    """Open short-lived SQLite connections with consistent safety pragmas."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._keeper: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return self._open()

    def _keep_wal_open(self) -> None:
        # 最後一條連線關閉時，SQLite 會做 checkpoint、拿整個資料庫檔的獨佔鎖並 fsync；虛擬硬碟
        # 偶爾要一秒多，期間每個 worker 在 event loop 上讀 auth 都得等（11/24、11/26 全部 worker
        # 同時卡 1～2 秒）。每個 process 留一條不做事的連線，WAL 就不會被反覆拆掉；一般的
        # checkpoint 仍由寫入時自動進行，不擋讀取。只在 transaction() 開：initialize() 要先用
        # connect() 切成 WAL，有別的連線開著時 SQLite 不肯切。
        if self._keeper is None:
            self._keeper = self._open(check_same_thread=False)
            # 一般腳本結束時靠這個收尾；uvicorn worker 與 arq 不會跑 atexit，由各自的關機流程呼叫 close()。
            atexit.register(self.close)

    def close(self) -> None:
        """Write the WAL back into the database file and drop the kept connection.

        停服務時不這樣做，`-wal` 會留著；之後照文件拿備份蓋掉主檔，下次開啟時舊的 WAL 會被
        重播回去，還原等於白做。
        """
        keeper, self._keeper = self._keeper, None
        if keeper is None:
            return
        try:
            keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        finally:
            keeper.close()

    def _open(self, *, check_same_thread: bool = True) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=check_same_thread,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        # WAL 下 NORMAL 不會讓資料庫損毀，只有主機斷電時可能少最後幾筆；FULL 每次 commit
        # 都要 fsync，虛擬硬碟偶爾一次就要好幾秒，期間寫入鎖一直被佔著。
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._keep_wal_open()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """Apply the current schema exactly once while remaining rerunnable.

        Backend 開多個 process 時每個都會跑一次；幾個重建資料表的 migration 先查
        再上鎖，同時跑會互撞。用資料庫旁的鎖檔讓各 process 依序跑，後來的看到
        已經做過就跳過。
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(self.path.name + ".init.lock"), "a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                self._initialize_locked()
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _initialize_locked(self) -> None:
        connection = self.connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
        finally:
            connection.close()

        with self.transaction(write=True) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    details_json TEXT NOT NULL
                )
                """
            )
            applied_versions = {
                int(row["version"])
                for row in connection.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            for version, name, statements in _MIGRATIONS:
                if version in applied_versions:
                    continue
                for index, statement in enumerate(statements):
                    if version == 10:
                        credential_columns = {
                            row["name"]
                            for row in connection.execute(
                                "PRAGMA table_info(temporary_credentials)"
                            ).fetchall()
                        }
                        if "password_ciphertext" in credential_columns:
                            continue
                    if version == 2 and index == 0:
                        user_columns = {
                            row["name"]
                            for row in connection.execute(
                                "PRAGMA table_info(users)"
                            ).fetchall()
                        }
                        if "account_type" in user_columns:
                            continue
                    if version == 3:
                        defaults_columns = {
                            row["name"]
                            for row in connection.execute(
                                "PRAGMA table_info(account_defaults)"
                            ).fetchall()
                        }
                        if index == 0 and "mascot_id" in defaults_columns:
                            continue
                        if index == 1 and "background_id" in defaults_columns:
                            continue
                    if version == _ACCOUNT_ASR_PROVIDER_SCHEMA_VERSION:
                        # 全新資料庫的基礎 schema 已經含這個欄位，重加會炸。
                        defaults_columns = {
                            row["name"]
                            for row in connection.execute(
                                "PRAGMA table_info(account_defaults)"
                            ).fetchall()
                        }
                        if "asr_provider" in defaults_columns:
                            continue
                    connection.execute(statement)
                connection.execute(
                    """
                    INSERT INTO schema_migrations(version, details_json)
                    VALUES (?, ?)
                    """,
                    (
                        version,
                        json.dumps({"name": name}, separators=(",", ":")),
                    ),
                )

        self._migrate_root_account_schema()
        self._migrate_asr_engine_resource_type()
        self._redact_temporary_usernames()
        self._add_admin_portal_access()
        self._add_kiosk_flag()
        self._add_last_login_at()
        self._migrate_project_resource_scope()
        self._add_project_engine_order()
        self._add_ai_cleanup_access()
        self._add_vendor_access()
        self._add_web_search_access()
        self._add_loadtest()
        self._add_loadtest_cleanup()
        self._retire_mascots()
        self._add_trials()
        self._add_trial_contacts()
        self._add_mouth_engine_access()

    def _add_mouth_engine_access(self) -> None:
        """Add the per-account mouth engine switch, off for every existing account (schema 35)."""
        with self.transaction(write=True) as connection:
            if connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_MOUTH_ENGINE_ACCESS_SCHEMA_VERSION,),
            ).fetchone():
                return
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
            if "mouth_engine_access" not in columns:
                connection.execute(
                    "ALTER TABLE users ADD COLUMN mouth_engine_access "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (mouth_engine_access IN (0, 1))"
                )
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _MOUTH_ENGINE_ACCESS_SCHEMA_VERSION,
                    json.dumps({"name": _MOUTH_ENGINE_ACCESS_MIGRATION_NAME}, separators=(",", ":")),
                ),
            )

    def _add_trial_contacts(self) -> None:
        with self.transaction(write=True) as connection:
            for statement in _TRIAL_CONTACT_STATEMENTS:
                connection.execute(statement)
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _TRIAL_CONTACT_SCHEMA_VERSION,
                    json.dumps({"name": _TRIAL_CONTACT_MIGRATION_NAME}, separators=(",", ":")),
                ),
            )

    def _add_trials(self) -> None:
        """Add trial sessions plus the expiry and kind of an embed key (schema 33)."""
        with self.transaction(write=True) as connection:
            if connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_TRIAL_SCHEMA_VERSION,),
            ).fetchone():
                return
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(embed_keys)").fetchall()
            }
            if "expires_at" not in columns:
                connection.execute("ALTER TABLE embed_keys ADD COLUMN expires_at TEXT")
            if "kind" not in columns:
                connection.execute(
                    "ALTER TABLE embed_keys ADD COLUMN kind TEXT NOT NULL DEFAULT 'standard' "
                    "CHECK (kind IN ('standard', 'trial'))"
                )
            for statement in _TRIAL_STATEMENTS:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _TRIAL_SCHEMA_VERSION,
                    json.dumps({"name": _TRIAL_MIGRATION_NAME}, separators=(",", ":")),
                ),
            )

    def _retire_mascots(self) -> None:
        # 專案指派表與政策欄位在 _MIGRATIONS 之後才由 schema 23 補齊。
        # 每次啟動都清，不靠版本號跳過：回退到舊版會再寫入小助理資料，
        # 留著的話 ResourceType 解析失敗，帳號清單整頁 500。
        with self.transaction(write=True) as connection:
            for statement in _RETIRE_MASCOTS_STATEMENTS:
                connection.execute(statement)
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, details_json) "
                "VALUES (?, ?)",
                (_RETIRE_MASCOTS_SCHEMA_VERSION, json.dumps({"name": "retire_mascots"})),
            )

    def _add_loadtest_cleanup(self) -> None:
        """Add loadtest_sessions.cleared_at and account_ids (schema 31)."""
        with self.transaction(write=True) as connection:
            # 欄位逐一補、不看版本號：開發機可能已經套過只有 cleared_at 的第 31 版。
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(loadtest_sessions)"
                ).fetchall()
            }
            for column in ("cleared_at", "account_ids"):
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE loadtest_sessions ADD COLUMN {column} TEXT"
                    )
            if connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_LOADTEST_CLEANUP_SCHEMA_VERSION,),
            ).fetchone():
                return
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _LOADTEST_CLEANUP_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _LOADTEST_CLEANUP_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )

    def _add_loadtest(self) -> None:
        """Add users.loadtest and the load test table after the ROOT rebuild of users (schema 30)."""
        with self.transaction(write=True) as connection:
            if connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_LOADTEST_SCHEMA_VERSION,),
            ).fetchone():
                return
            user_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "loadtest" not in user_columns:
                connection.execute(
                    """
                    ALTER TABLE users
                    ADD COLUMN loadtest INTEGER NOT NULL DEFAULT 0
                    CHECK (loadtest IN (0, 1))
                    """
                )
            for statement in _LOADTEST_STATEMENTS:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _LOADTEST_SCHEMA_VERSION,
                    json.dumps({"name": _LOADTEST_MIGRATION_NAME}, separators=(",", ":")),
                ),
            )

    def _add_web_search_access(self) -> None:
        with self.transaction(write=True) as connection:
            if connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_WEB_SEARCH_ACCESS_SCHEMA_VERSION,),
            ).fetchone():
                return
            for table in ("users", "embed_keys"):
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN web_search_access "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (web_search_access IN (0, 1))"
                )
            connection.execute(
                "UPDATE users SET web_search_access = 1 "
                "WHERE vendor_name IS NULL OR trim(vendor_name) = ''"
            )
            connection.execute("UPDATE embed_keys SET web_search_access = 1")
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _WEB_SEARCH_ACCESS_SCHEMA_VERSION,
                    json.dumps({"name": _WEB_SEARCH_ACCESS_MIGRATION_NAME}),
                ),
            )

    def _add_vendor_access(self) -> None:
        with self.transaction(write=True) as connection:
            if connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 28"
            ).fetchone():
                return
            connection.execute("ALTER TABLE users ADD COLUMN vendor_name TEXT")
            connection.execute(
                """
                ALTER TABLE users ADD COLUMN account_management_access
                INTEGER NOT NULL DEFAULT 0 CHECK (account_management_access IN (0, 1))
                """
            )
            connection.execute("ALTER TABLE resources ADD COLUMN vendor_name TEXT")
            for column in ("edit_knowledge", "edit_settings", "project_writes_explicit"):
                connection.execute(
                    f"ALTER TABLE resource_grants ADD COLUMN {column} "
                    f"INTEGER NOT NULL DEFAULT 0 CHECK ({column} IN (0, 1))"
                )
            connection.execute(
                """
                UPDATE resource_grants SET edit_knowledge = 1, edit_settings = 1
                WHERE resource_type = 'project' AND grantee_user_id IN (
                    SELECT id FROM users WHERE admin_portal_access = 1
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (28, ?)",
                (json.dumps({"name": "vendor_access"}),),
            )

    def _add_ai_cleanup_access(self) -> None:
        """Add the per-account 「AI 整理排版」 flag, off for every existing account (schema 27)."""
        with self.transaction(write=True) as connection:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_AI_CLEANUP_ACCESS_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return
            user_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "ai_cleanup_access" not in user_columns:
                connection.execute(
                    """
                    ALTER TABLE users
                    ADD COLUMN ai_cleanup_access INTEGER NOT NULL DEFAULT 0
                    CHECK (ai_cleanup_access IN (0, 1))
                    """
                )
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _AI_CLEANUP_ACCESS_SCHEMA_VERSION,
                    json.dumps({"name": _AI_CLEANUP_ACCESS_MIGRATION_NAME}, separators=(",", ":")),
                ),
            )

    def _add_project_engine_order(self) -> None:
        """Add the per-project TTS / batch ASR engine order columns (schema 25)."""
        with self.transaction(write=True) as connection:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_PROJECT_ENGINE_ORDER_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return
            policy_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(project_policies)").fetchall()
            }
            for column in ("tts_engine_order_json", "asr_engine_order_json"):
                if column not in policy_columns:
                    connection.execute(
                        f"ALTER TABLE project_policies ADD COLUMN {column} TEXT NOT NULL DEFAULT '[]'"
                    )
            connection.execute(
                """
                INSERT INTO schema_migrations(version, details_json)
                VALUES (?, ?)
                """,
                (
                    _PROJECT_ENGINE_ORDER_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _PROJECT_ENGINE_ORDER_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )

    def _migrate_project_resource_scope(self) -> None:
        """Allow visibility='project' on resources and add per-project resources and assignments."""
        connection = self.connect()
        try:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_PROJECT_RESOURCE_SCOPE_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return

            existing = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'resources'"
            ).fetchone()
            if existing is None:
                return

            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(resources)").fetchall()
            }
            needs_rebuild = "owner_project_id" not in columns or "'project'" not in existing["sql"]

            if needs_rebuild:
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(_PROJECT_RESOURCE_SCOPE_RESOURCES_TABLE)
                connection.execute(
                    """
                    INSERT INTO resources_rebuilt(
                        resource_type, resource_id, owner_user_id, visibility,
                        created_at, metadata_json, owner_project_id
                    )
                    SELECT resource_type, resource_id, owner_user_id, visibility,
                           created_at, metadata_json, NULL
                    FROM resources
                    """
                )
                connection.execute("DROP TABLE resources")
                connection.execute("ALTER TABLE resources_rebuilt RENAME TO resources")
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_resources_owner_visibility_type
                    ON resources(owner_user_id, visibility, resource_type)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_resources_owner_project
                    ON resources(owner_project_id, resource_type)
                    """
                )
                connection.commit()
                connection.execute("PRAGMA foreign_keys = ON")
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise RuntimeError(
                        f"foreign key violations after rebuilding resources: {violations}"
                    )
            else:
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_resources_owner_project
                    ON resources(owner_project_id, resource_type)
                    """
                )
                connection.commit()

            with self.transaction(write=True) as tx_conn:
                policy_columns = {
                    row["name"]
                    for row in tx_conn.execute("PRAGMA table_info(project_policies)").fetchall()
                }
                if "allowed_characters_json" not in policy_columns:
                    tx_conn.execute(
                        "ALTER TABLE project_policies ADD COLUMN allowed_characters_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "default_character_id" not in policy_columns:
                    tx_conn.execute(
                        "ALTER TABLE project_policies ADD COLUMN default_character_id TEXT"
                    )
                if "allowed_backgrounds_json" not in policy_columns:
                    tx_conn.execute(
                        "ALTER TABLE project_policies ADD COLUMN allowed_backgrounds_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "default_background_id" not in policy_columns:
                    tx_conn.execute(
                        "ALTER TABLE project_policies ADD COLUMN default_background_id TEXT"
                    )
                if "allowed_mascots_json" not in policy_columns:
                    tx_conn.execute(
                        "ALTER TABLE project_policies ADD COLUMN allowed_mascots_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "default_mascot_id" not in policy_columns:
                    tx_conn.execute(
                        "ALTER TABLE project_policies ADD COLUMN default_mascot_id TEXT"
                    )

                tx_conn.execute(_PROJECT_RESOURCE_ASSIGNMENTS_TABLE)
                tx_conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_project_resource_assignments_project
                    ON project_resource_assignments(project_id, resource_type)
                    """
                )
                tx_conn.execute(
                    """
                    INSERT INTO schema_migrations(version, details_json)
                    VALUES (?, ?)
                    """,
                    (
                        _PROJECT_RESOURCE_SCOPE_SCHEMA_VERSION,
                        json.dumps(
                            {"name": _PROJECT_RESOURCE_SCOPE_MIGRATION_NAME},
                            separators=(",", ":"),
                        ),
                    ),
                )
        finally:
            connection.close()

    def _add_last_login_at(self) -> None:
        """Add the nullable last-login timestamp after the ROOT rebuild of users.

        跟 kiosk 一樣不能放進 _MIGRATIONS：ROOT 遷移重建 users 時會丟掉它。
        """
        with self.transaction(write=True) as connection:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_LAST_LOGIN_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return
            user_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "last_login_at" not in user_columns:
                connection.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT")
            connection.execute(
                """
                INSERT INTO schema_migrations(version, details_json)
                VALUES (?, ?)
                """,
                (
                    _LAST_LOGIN_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _LAST_LOGIN_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )

    def _add_kiosk_flag(self) -> None:
        """Add the default-off kiosk flag after the ROOT rebuild of users.

        不能放進 _MIGRATIONS：全新資料庫會先跑完那串，再由 ROOT 遷移重建
        users 表，重建時沒帶的欄位會整個消失。
        """
        with self.transaction(write=True) as connection:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_KIOSK_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return
            user_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "kiosk" not in user_columns:
                connection.execute(
                    """
                    ALTER TABLE users
                    ADD COLUMN kiosk INTEGER NOT NULL DEFAULT 0
                    CHECK (kiosk IN (0, 1))
                    """
                )
            connection.execute(
                """
                INSERT INTO schema_migrations(version, details_json)
                VALUES (?, ?)
                """,
                (
                    _KIOSK_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _KIOSK_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )

    def _add_admin_portal_access(self) -> None:
        """Add the default-deny portal capability after rebuilding users."""
        with self.transaction(write=True) as connection:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_ADMIN_PORTAL_ACCESS_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return
            user_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "admin_portal_access" not in user_columns:
                connection.execute(
                    """
                    ALTER TABLE users
                    ADD COLUMN admin_portal_access INTEGER NOT NULL DEFAULT 0
                    CHECK (admin_portal_access IN (0, 1))
                    """
                )
            connection.execute(
                """
                INSERT INTO schema_migrations(version, details_json)
                VALUES (?, ?)
                """,
                (
                    _ADMIN_PORTAL_ACCESS_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _ADMIN_PORTAL_ACCESS_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )

    def _redact_temporary_usernames(self) -> None:
        """Remove legacy credential locators from audit-visible usernames."""
        with self.transaction(write=True) as connection:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_TEMPORARY_USERNAME_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return
            connection.execute(
                """
                UPDATE users
                SET username = 'tmp-' || substr(id, 5),
                    username_normalized = 'tmp-' || substr(id, 5),
                    updated_at = ?
                WHERE account_type = 'temporary'
                  AND EXISTS (
                      SELECT 1 FROM temporary_credentials
                      WHERE temporary_credentials.user_id = users.id
                        -- username_normalized 是小寫化的，locator 保留原始
                        -- 大小寫，直接比對永遠不成立。
                        AND lower(temporary_credentials.code_locator) =
                            users.username_normalized
                  )
                """,
                (datetime.now(timezone.utc).isoformat(),),
            )
            connection.execute(
                """
                INSERT INTO schema_migrations(version, details_json)
                VALUES (?, ?)
                """,
                (
                    _TEMPORARY_USERNAME_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _TEMPORARY_USERNAME_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )

    def _migrate_asr_engine_resource_type(self) -> None:
        """Widen the resources CHECK so ASR engines can be granted per account.

        SQLite 不能 ALTER 既有的 CHECK，只能重建表。而 resource_grants 與
        admin_resource_scopes 都有外鍵指向它：DROP TABLE 會把授權整批
        CASCADE 掉（實測線上副本掉光全部 920 筆）。

        PRAGMA foreign_keys 在交易中無效，所以必須跟 ROOT 那次遷移一樣，
        在 BEGIN 之前關閉外鍵、提交後再打開並驗證。
        """
        connection = self.connect()
        try:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_ASR_ENGINE_RESOURCE_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return

            existing = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'resources'"
            ).fetchone()
            if existing is None:
                return
            if "asr_engine" in existing["sql"]:
                # 全新資料庫的基礎 schema 已經允許，只要記錄版本。
                connection.execute(
                    "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                    (
                        _ASR_ENGINE_RESOURCE_SCHEMA_VERSION,
                        json.dumps(
                            {"name": _ASR_ENGINE_RESOURCE_MIGRATION_NAME},
                            separators=(",", ":"),
                        ),
                    ),
                )
                connection.commit()
                return

            grants_before = int(
                connection.execute("SELECT COUNT(*) FROM resource_grants").fetchone()[0]
            )
            resources_before = int(
                connection.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
            )

            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(_ASR_ENGINE_RESOURCES_TABLE)
            connection.execute(
                """
                INSERT INTO resources_rebuilt(
                    resource_type, resource_id, owner_user_id, visibility,
                    created_at, metadata_json
                )
                SELECT resource_type, resource_id, owner_user_id, visibility,
                       created_at, metadata_json
                FROM resources
                """
            )
            connection.execute("DROP TABLE resources")
            connection.execute("ALTER TABLE resources_rebuilt RENAME TO resources")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_resources_owner_visibility_type
                ON resources(owner_user_id, visibility, resource_type)
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations(version, details_json) VALUES (?, ?)",
                (
                    _ASR_ENGINE_RESOURCE_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _ASR_ENGINE_RESOURCE_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )
            connection.commit()
            connection.execute("PRAGMA foreign_keys = ON")

            # 授權掉光是這次遷移最實際的風險，明確驗證而不是只看外鍵。
            grants_after = int(
                connection.execute("SELECT COUNT(*) FROM resource_grants").fetchone()[0]
            )
            resources_after = int(
                connection.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
            )
            if grants_after != grants_before or resources_after != resources_before:
                raise RuntimeError(
                    "asr_engine migration lost rows: "
                    f"grants {grants_before}->{grants_after}, "
                    f"resources {resources_before}->{resources_after}"
                )
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError("asr_engine migration left invalid foreign keys")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _migrate_root_account_schema(self) -> None:
        """Rebuild users outside FK enforcement, then verify every reference."""
        connection = self.connect()
        try:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (_ROOT_ACCOUNT_SCHEMA_VERSION,),
            ).fetchone()
            if applied is not None:
                return

            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            self._apply_root_account_schema(connection)
            connection.execute(
                """
                INSERT INTO schema_migrations(version, details_json)
                VALUES (?, ?)
                """,
                (
                    _ROOT_ACCOUNT_SCHEMA_VERSION,
                    json.dumps(
                        {"name": _ROOT_ACCOUNT_MIGRATION_NAME},
                        separators=(",", ":"),
                    ),
                ),
            )
            connection.commit()
            connection.execute("PRAGMA foreign_keys = ON")
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError("auth migration left invalid foreign keys")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _apply_root_account_schema(connection: sqlite3.Connection) -> None:
        roots = connection.execute(
            "SELECT id, username_normalized, account_type FROM users WHERE role = 'root'"
        ).fetchall()
        if len(roots) > 1 or (
            roots
            and (
                roots[0]["username_normalized"] != ROOT_USERNAME
                or roots[0]["account_type"] != "formal"
            )
        ):
            raise RuntimeError("conflicting ROOT account state")

        root_named = connection.execute(
            "SELECT role, account_type FROM users WHERE username_normalized = ?",
            (ROOT_USERNAME,),
        ).fetchone()
        if root_named is not None and root_named["account_type"] != "formal":
            raise RuntimeError(
                f"{ROOT_USERNAME} must be a formal account before ROOT migration"
            )
        if roots and root_named is None:
            raise RuntimeError(f"ROOT identity must be {ROOT_USERNAME}")

        before_count = int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        now = datetime.now(timezone.utc).isoformat()
        connection.execute(
            """
            CREATE TABLE users_root_migration (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                username_normalized TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('root', 'admin', 'user')),
                disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
                token_version INTEGER NOT NULL DEFAULT 0 CHECK (token_version >= 0),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                created_by TEXT REFERENCES users(id) ON DELETE SET NULL,
                account_type TEXT NOT NULL DEFAULT 'formal'
                    CHECK (account_type IN ('formal', 'temporary'))
            )
            """
        )
        connection.execute(
            """
            INSERT INTO users_root_migration(
                id, username, username_normalized, password_hash, role,
                disabled, token_version, created_at, updated_at, created_by,
                account_type
            )
            SELECT
                id,
                username,
                username_normalized,
                password_hash,
                CASE WHEN username_normalized = ? THEN 'root' ELSE role END,
                disabled,
                token_version + CASE
                    WHEN username_normalized = ? AND role != 'root' THEN 1
                    ELSE 0
                END,
                created_at,
                CASE
                    WHEN username_normalized = ? AND role != 'root' THEN ?
                    ELSE updated_at
                END,
                created_by,
                account_type
            FROM users
            """,
            (ROOT_USERNAME, ROOT_USERNAME, ROOT_USERNAME, now),
        )
        connection.execute("DROP TABLE users")
        connection.execute("ALTER TABLE users_root_migration RENAME TO users")
        connection.execute(
            "CREATE INDEX idx_users_role_disabled ON users(role, disabled)"
        )
        connection.execute(
            """
            CREATE INDEX idx_users_account_type_disabled
            ON users(account_type, disabled)
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX ux_users_single_root
            ON users(role) WHERE role = 'root'
            """
        )
        connection.execute(
            """
            CREATE TABLE auth_audit_events (
                id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                actor_user_id TEXT,
                target_user_id TEXT,
                created_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX idx_auth_audit_created
            ON auth_audit_events(created_at, id)
            """
        )

        after_count = int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        if after_count != before_count:
            raise RuntimeError("auth migration changed the account row count")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("auth migration would violate foreign keys")
