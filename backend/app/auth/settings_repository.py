"""Operator-editable settings that override environment defaults."""

from __future__ import annotations

import sqlite3

from ._repository_base import now_iso, write_transaction
from .database import AuthDatabase
from .repository_errors import RepositoryError


class UnknownSettingError(RepositoryError):
    """The key is not one this build knows how to apply."""


class InvalidSettingValueError(RepositoryError):
    """The value is outside the allowed set for this key."""


# key → 允許的值。白名單而不是自由字串：這些設定會直接改變每個使用者的
# 行為，打錯一個字就沒人能選引擎，而且要到下一次有人講話才發現。

# 瀏覽器內建的 Web Speech API。它跟其他幾個不同類：辨識在使用者的裝置上
# 發生，音檔不會送到後端，所以 _TRANSCRIBERS 裡沒有對應的函式，也不參與
# 伺服器端的 fallback chain。後端存它只是記住使用者的偏好。
BROWSER_ASR_PROVIDER = "browser"

# 串流辨識：前台經 /api/v1/asr/stream 邊錄邊送，跟 browser
# 一樣不進 transcribe() 的 fallback chain，後端存它只是記住偏好與授權。
GEMINI_STREAM_ASR_PROVIDER = "gemini-live"
R2T2_STREAM_ASR_PROVIDER = "r2t2-live"
R2T2_DEV_STREAM_ASR_PROVIDER = "r2t2-dev-live"
STREAM_ASR_PROVIDERS = frozenset({
    GEMINI_STREAM_ASR_PROVIDER, R2T2_STREAM_ASR_PROVIDER, R2T2_DEV_STREAM_ASR_PROVIDER,
})

# 伺服器端引擎：音檔會送上來，走 transcribe() 與 fallback chain。
SERVER_ASR_PROVIDERS = frozenset({
    "breeze", "r2t2", "r2t2-dev", "openai", "gemini-live-batch",
})

# 能指定給台語分流的批次引擎：Gemini 聽不懂台語。
TAIWANESE_ASR_PROVIDERS = SERVER_ASR_PROVIDERS - {"gemini-live-batch"}

# 使用者可以在聊天室選哪些引擎，由管理者決定（例如 openai 會把語音送到
# 外部服務，不一定想開放給每個人）。空集合代表不開放使用者自選。
ASR_USER_CHOICES_KEY = "asr_user_choices"

# Gemini 語音走哪條路：direct＝用本系統的 Gemini 金鑰直接呼叫 Google，
# relay＝經 TTS_GEMINI_URL 的轉接服務。沒存過就照部署的 TTS_GEMINI_ROUTE。
TTS_GEMINI_ROUTE_KEY = "tts_gemini_route"
TTS_GEMINI_ROUTE_DIRECT = "direct"
TTS_GEMINI_ROUTE_RELAY = "relay"
TTS_GEMINI_ROUTES = frozenset({TTS_GEMINI_ROUTE_DIRECT, TTS_GEMINI_ROUTE_RELAY})

# 官網試用的總開關。沒存過就是開；部署沒設好（TRIAL_ENABLED 等）時這裡開著也沒用。
TRIAL_OPEN_KEY = "trial_open"
TRIAL_OPEN = "on"
TRIAL_CLOSED = "off"

ASR_PROVIDERS = SERVER_ASR_PROVIDERS | STREAM_ASR_PROVIDERS | {BROWSER_ASR_PROVIDER}
_ALLOWED_VALUES: dict[str, frozenset[str]] = {
    ASR_USER_CHOICES_KEY: ASR_PROVIDERS,
    TTS_GEMINI_ROUTE_KEY: TTS_GEMINI_ROUTES,
    TRIAL_OPEN_KEY: frozenset({TRIAL_OPEN, TRIAL_CLOSED}),
}


def _stored_value(row: sqlite3.Row) -> str:
    value = row["value"]
    if row["key"] == ASR_USER_CHOICES_KEY:
        # 全部退役仍是明確的空清單，不能回退到部署預設。
        return ",".join(v for v in value.split(",") if v in ASR_PROVIDERS)
    return value


class SystemSettingsRepository:
    """Read and write the settings an administrator may change at runtime."""

    def __init__(self, database: AuthDatabase) -> None:
        self.database = database

    def get(self, key: str) -> str | None:
        """Return the stored override, or None to fall back to the environment."""
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT key, value FROM system_settings WHERE key = ?",
                (key,),
            ).fetchone()
        return _stored_value(row) if row is not None else None

    def all(self) -> dict[str, str]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT key, value FROM system_settings"
            ).fetchall()
        return {row["key"]: _stored_value(row) for row in rows}

    def allowed_values(self, key: str) -> frozenset[str]:
        try:
            return _ALLOWED_VALUES[key]
        except KeyError as exc:
            raise UnknownSettingError(f"unknown setting: {key}") from exc

    def set(
        self,
        key: str,
        value: str,
        *,
        actor_id: str,
        connection: sqlite3.Connection | None = None,
    ) -> str:
        """Store an override after checking it against the key's allowed set.

        Pass *connection* to write inside the caller's transaction.
        """
        allowed = self.allowed_values(key)
        if value not in allowed:
            raise InvalidSettingValueError(
                f"{key} must be one of: {', '.join(sorted(allowed))}"
            )
        now = now_iso()
        with write_transaction(self.database, connection) as connection:
            connection.execute(
                """
                INSERT INTO system_settings(key, value, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (key, value, actor_id, now),
            )
            _append_settings_audit(
                connection, key=key, value=value, actor_id=actor_id, now=now,
            )
        return value

    def set_many(
        self, key: str, values: list[str], *, actor_id: str,
    ) -> list[str]:
        """Store a set-valued setting as a sorted, comma-separated string.

        沿用同一張表與同一條稽核路徑，不另外開一張表：這裡要存的只是「哪些
        選項開放」，一個字串就夠。排序後再存，讀回來的順序才穩定。
        """
        allowed = self.allowed_values(key)
        unknown = sorted(set(values) - allowed)
        if unknown:
            raise InvalidSettingValueError(
                f"{key} contains unknown values: {', '.join(unknown)}"
            )
        joined = ",".join(sorted(set(values)))
        now = now_iso()
        with self.database.transaction(write=True) as connection:
            connection.execute(
                """
                INSERT INTO system_settings(key, value, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (key, joined, actor_id, now),
            )
            _append_settings_audit(
                connection, key=key, value=joined, actor_id=actor_id, now=now,
            )
        return sorted(set(values))

    def get_many(self, key: str) -> list[str] | None:
        """Read a set-valued setting, or None when no override is stored.

        空字串是有意義的值（管理者關閉了所有選項），不能跟「沒設定過」混為
        一談——後者要回退到預設，前者不能。
        """
        stored = self.get(key)
        if stored is None:
            return None
        return [item for item in stored.split(",") if item]

    def clear(self, key: str, *, actor_id: str) -> None:
        """Drop the override so the environment default applies again."""
        self.allowed_values(key)
        now = now_iso()
        with self.database.transaction(write=True) as connection:
            connection.execute("DELETE FROM system_settings WHERE key = ?", (key,))
            _append_settings_audit(
                connection, key=key, value="", actor_id=actor_id, now=now,
            )


def _append_settings_audit(
    connection: sqlite3.Connection,
    *,
    key: str,
    value: str,
    actor_id: str,
    now: str,
) -> None:
    import json
    from uuid import uuid4

    connection.execute(
        """
        INSERT INTO auth_audit_events(
            id, action, actor_user_id, target_user_id, created_at, metadata_json
        ) VALUES (?, ?, ?, NULL, ?, ?)
        """,
        (
            f"aud_{uuid4().hex}",
            "system_setting_updated",
            actor_id,
            now,
            json.dumps({"key": key, "value": value}, ensure_ascii=False),
        ),
    )


__all__ = [
    "ASR_USER_CHOICES_KEY",
    "BROWSER_ASR_PROVIDER",
    "ASR_PROVIDERS",
    "SERVER_ASR_PROVIDERS",
    "TAIWANESE_ASR_PROVIDERS",
    "STREAM_ASR_PROVIDERS",
    "TTS_GEMINI_ROUTES",
    "TTS_GEMINI_ROUTE_DIRECT",
    "TTS_GEMINI_ROUTE_KEY",
    "TTS_GEMINI_ROUTE_RELAY",
    "InvalidSettingValueError",
    "SystemSettingsRepository",
    "UnknownSettingError",
]
