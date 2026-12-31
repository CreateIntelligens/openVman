"""Manage explicit read grants, account defaults, and ASR provider preferences."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping

from ._account_access_rules import (
    _normalize_account_access,
    _persist_account_access,
    ensure_vendor_target_within_scope,
)
from ._account_records import (
    _append_auth_audit,
    _defaults_from_row,
    _grant_from_row,
    _user_from_row,
)
from ._repository_base import now_iso
from .database import AuthDatabase
from .models import (
    AccountDefaultsRecord,
    AccountType,
    ProjectWritePermissions,
    ResourceGrantRecord,
    ResourceType,
)
from .policy import ensure_can_manage_account
from .repository_errors import (
    InvalidResourceGrantError,
    RepositoryError,
    UserNotFoundError,
)


class AccountAccessRepository:
    """Manage explicit read grants and defaults for any scoped account."""

    def __init__(self, database: AuthDatabase) -> None:
        self.database = database

    def replace(
        self,
        *,
        user_id: str,
        granted_by: str,
        grants: Iterable[tuple[ResourceType, str]] | None = None,
        defaults: tuple[str, ...] | None = None,
        admin_portal_access: bool = False,
        kiosk: bool | None = None,
        ai_cleanup_access: bool | None = None,
        mouth_engine_access: bool | None = None,
        project_permissions: Mapping[str, ProjectWritePermissions] | None = None,
        web_search_access: bool | None = None,
    ) -> tuple[tuple[ResourceGrantRecord, ...], AccountDefaultsRecord | None]:
        if (grants is None) != (defaults is None):
            raise InvalidResourceGrantError(
                "account grants and defaults must be provided together"
            )
        normalized_access = (
            _normalize_account_access(grants, defaults)
            if grants is not None and defaults is not None
            else None
        )
        now = now_iso()
        with self.database.transaction(write=True) as connection:
            actor = connection.execute(
                "SELECT * FROM users WHERE id = ?",
                (granted_by,),
            ).fetchone()
            if actor is None:
                raise UserNotFoundError("administrator account does not exist")

            target = connection.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if target is None:
                raise UserNotFoundError("account does not exist")
            actor_record = _user_from_row(actor)
            target_record = _user_from_row(target)
            ensure_can_manage_account(actor_record, target_record)
            ensure_vendor_target_within_scope(connection, actor_record, target_record)
            if target["account_type"] != AccountType.FORMAL.value:
                raise InvalidResourceGrantError(
                    "temporary account grants are managed by their batch"
                )

            metadata: dict[str, bool] = {}
            portal_update = None
            if normalized_access is not None:
                normalized_grants, normalized_defaults = normalized_access
                _persist_account_access(
                    connection,
                    user_id=user_id,
                    granted_by=granted_by,
                    normalized_grants=normalized_grants,
                    normalized_defaults=normalized_defaults,
                    now=now,
                    clear_existing=True,
                    project_permissions=project_permissions,
                    legacy_project_edit=admin_portal_access,
                )
                portal_update = admin_portal_access
                metadata["admin_portal_access"] = admin_portal_access

            connection.execute(
                """
                UPDATE users
                SET admin_portal_access = COALESCE(?, admin_portal_access),
                    token_version = token_version + CASE
                        WHEN admin_portal_access != ? THEN 1 ELSE 0 END,
                    kiosk = COALESCE(?, kiosk),
                    ai_cleanup_access = COALESCE(?, ai_cleanup_access),
                    mouth_engine_access = COALESCE(?, mouth_engine_access),
                    web_search_access = COALESCE(?, web_search_access),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    portal_update,
                    portal_update,
                    kiosk,
                    ai_cleanup_access,
                    mouth_engine_access,
                    web_search_access,
                    now,
                    user_id,
                ),
            )
            if kiosk is not None:
                metadata["kiosk"] = kiosk
            if ai_cleanup_access is not None:
                metadata["ai_cleanup_access"] = ai_cleanup_access
            if mouth_engine_access is not None:
                metadata["mouth_engine_access"] = mouth_engine_access
            if web_search_access is not None:
                metadata["web_search_access"] = web_search_access
            _append_auth_audit(
                connection,
                action="account_access_updated",
                actor_user_id=granted_by,
                target_user_id=user_id,
                metadata=metadata,
                now=now,
            )

        updated_defaults = self.get_defaults(user_id)
        if normalized_access is not None and updated_defaults is None:
            raise RepositoryError(
                "updated account defaults could not be reloaded"
            )
        return self.list_grants(user_id), updated_defaults

    def get_defaults(self, user_id: str) -> AccountDefaultsRecord | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM account_defaults WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return _defaults_from_row(row) if row is not None else None

    def get_asr_provider(self, user_id: str) -> str:
        """Return this account's ASR choice, or "" when it never picked one.

        沒有 account_defaults 資料列的帳號（例如還沒設過預設）回空字串，
        跟「選過但清空」的語意一致：都沿用全站設定。
        """
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT asr_provider FROM account_defaults WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return str(row["asr_provider"]) if row is not None else ""

    def set_asr_provider(self, user_id: str, provider: str) -> None:
        """Store this account's ASR choice; "" clears it.

        帳號可能還沒有 account_defaults 資料列，所以用 upsert；其餘欄位留白
        由既有的預設流程填。
        """
        with self.database.transaction(write=True) as connection:
            connection.execute(
                """
                INSERT INTO account_defaults(
                    user_id, project_id, character_id,
                    voice_provider, voice_id, asr_provider
                )
                VALUES (?, '', '', '', '', ?)
                ON CONFLICT(user_id) DO UPDATE SET asr_provider = excluded.asr_provider
                """,
                (user_id, provider),
            )

    def clear_asr_providers_except(self, known: Iterable[str]) -> int:
        """Reset choices naming an engine this build no longer has; return how many."""
        engines = sorted(set(known))
        placeholders = ",".join("?" for _ in engines) or "''"
        with self.database.transaction(write=True) as connection:
            return connection.execute(
                f"""
                UPDATE account_defaults SET asr_provider = ''
                WHERE asr_provider != '' AND asr_provider NOT IN ({placeholders})
                """,
                engines,
            ).rowcount

    def get_preferences(self, user_id: str) -> dict[str, str]:
        """Return this account's saved front-end settings; {} when none."""
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT preferences_json FROM account_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return {}
        try:
            stored = json.loads(row["preferences_json"])
        except ValueError:
            return {}
        return stored if isinstance(stored, dict) else {}

    def merge_preferences(self, user_id: str, patch: dict[str, str]) -> dict[str, str]:
        """Merge ``patch`` into the saved settings and return the result.

        前台每次只送使用者這次按套用改到的欄位，所以是合併不是整份覆蓋；
        讀改寫在同一個交易裡，兩台裝置同時存不會互相吃掉對方的欄位。
        """
        with self.database.transaction(write=True) as connection:
            row = connection.execute(
                "SELECT preferences_json FROM account_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            try:
                current = json.loads(row["preferences_json"]) if row is not None else {}
            except ValueError:
                current = {}
            merged = {**(current if isinstance(current, dict) else {}), **patch}
            connection.execute(
                """
                INSERT INTO account_preferences(user_id, preferences_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    preferences_json = excluded.preferences_json,
                    updated_at = excluded.updated_at
                """,
                (user_id, json.dumps(merged, ensure_ascii=False), now_iso()),
            )
        return merged

    def list_grants(self, user_id: str) -> tuple[ResourceGrantRecord, ...]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT * FROM resource_grants
                WHERE grantee_user_id = ?
                ORDER BY resource_type, resource_id
                """,
                (user_id,),
            ).fetchall()
        return tuple(_grant_from_row(row) for row in rows)
