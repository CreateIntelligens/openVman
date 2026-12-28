"""Engines removed from the code must not linger in grants or saved choices."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app import system_resources
from app.auth.account_access_repository import AccountAccessRepository
from app.auth.database import AuthDatabase
from app.auth.models import AccountRole, ResourceType
from app.auth.passwords import hash_password
from app.auth.project_policy_repository import ProjectPolicyRepository
from app.auth.resource_repository import ResourceRepository
from app.auth.settings_repository import (
    ASR_USER_CHOICES_KEY,
    SystemSettingsRepository,
)
from app.auth.settings_routes import get_my_asr_provider
from app.auth.user_repository import UserRepository

_NOW = "2026-09-01T00:00:00Z"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    database = AuthDatabase(tmp_path / "auth" / "accounts.db")
    database.initialize()
    users = UserRepository(database)
    root = users.create_root(username="ai360", password_hash=hash_password("root-password"))
    admin = users.create(
        username="admin-user",
        password_hash=hash_password("admin-password"),
        role=AccountRole.ADMIN,
        created_by=root.id,
    )
    user = users.create(
        username="plain-user",
        password_hash=hash_password("user-password"),
        role=AccountRole.USER,
        created_by=root.id,
    )
    runtime = SimpleNamespace(
        resources=ResourceRepository(database),
        account_access=AccountAccessRepository(database),
    )
    monkeypatch.setattr(
        "app.auth.settings_routes.get_tts_config",
        lambda: SimpleNamespace(asr_provider="breeze"),
    )
    return SimpleNamespace(
        database=database, runtime=runtime, root=root, admin=admin, user=user,
    )


def _seed_retired_engine(env, engine="xiaomi") -> None:
    """模擬升級前的資料庫：退役引擎已註冊、授權給帳號、被設成偏好與 admin 範圍。"""
    env.runtime.resources.upsert_system_resource(
        resource_type=ResourceType.ASR_ENGINE, resource_id=engine,
    )
    with env.database.transaction(write=True) as connection:
        for grantee in (env.user.id, env.admin.id):
            connection.execute(
                """
                INSERT INTO resource_grants (
                    grantee_user_id, resource_type, resource_id, granted_by, created_at
                ) VALUES (?, 'asr_engine', ?, ?, ?)
                """,
                (grantee, engine, env.root.id, _NOW),
            )
        connection.execute(
            "INSERT INTO admin_resource_scopes VALUES (?, 'asr_engine', ?, ?, ?)",
            (env.admin.id, engine, env.root.id, _NOW),
        )
    env.runtime.account_access.set_asr_provider(env.user.id, engine)


def _count(env, table: str, engine: str) -> int:
    with env.database.transaction() as connection:
        return connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE resource_id = ?", (engine,)
        ).fetchone()[0]


@pytest.mark.parametrize("engine", ["xiaomi", "sensevoice"])
def test_sync_drops_retired_engine_with_its_grants_and_choices(env, engine):
    _seed_retired_engine(env, engine)

    system_resources.sync_asr_engines(env.runtime)

    registered = {
        record.resource_id
        for record in env.runtime.resources.list_by_type(ResourceType.ASR_ENGINE)
    }
    assert engine not in registered
    assert registered == set(system_resources.ASR_ENGINE_LABELS)
    assert _count(env, "resource_grants", engine) == 0
    assert _count(env, "admin_resource_scopes", engine) == 0
    assert env.runtime.account_access.get_asr_provider(env.user.id) == ""


def test_choices_naming_live_engines_survive(env):
    env.runtime.account_access.set_asr_provider(env.user.id, "r2t2")
    env.runtime.account_access.set_asr_provider(env.admin.id, "gemini-live")

    system_resources.sync_asr_engines(env.runtime)

    assert env.runtime.account_access.get_asr_provider(env.user.id) == "r2t2"
    assert env.runtime.account_access.get_asr_provider(env.admin.id) == "gemini-live"


def test_profile_reads_as_unset_after_cleanup(env):
    """清掉之後前台讀到的是「沒選過」，不會拿著一個已不存在的引擎去存而被 422。"""
    _seed_retired_engine(env)

    system_resources.sync_asr_engines(env.runtime)
    profile = get_my_asr_provider(
        account=SimpleNamespace(user=env.user), runtime=env.runtime,
    )

    assert profile.value == ""
    assert profile.effective == "breeze"
    assert "xiaomi" not in profile.allowed


@pytest.mark.parametrize("only_retired", [False, True])
def test_old_asr_settings_keep_live_choices_and_restrictions(env, only_retired):
    env.runtime.resources.upsert_system_resource(
        resource_type=ResourceType.PROJECT, resource_id="p1",
    )
    choices = "sensevoice" if only_retired else "breeze,sensevoice,r2t2"
    engines = '["sensevoice"]' if only_retired else '["r2t2","sensevoice","breeze"]'
    with env.database.transaction(write=True) as db:
        db.execute(
            "INSERT INTO system_settings(key, value, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (ASR_USER_CHOICES_KEY, choices, env.root.id, _NOW),
        )
        db.execute(
            """INSERT INTO project_policies(
                project_id, allowed_asr_engines_json, asr_engine_order_json,
                default_asr_engine, taiwanese_asr_engine, updated_at
            ) VALUES ('p1', ?, ?, 'sensevoice', 'sensevoice', ?)""",
            (engines, engines, _NOW),
        )

    system_resources.sync_asr_engines(env.runtime)
    settings = SystemSettingsRepository(env.database)
    expected = [] if only_retired else ["breeze", "r2t2"]
    assert settings.get_many(ASR_USER_CHOICES_KEY) == expected
    assert settings.all()[ASR_USER_CHOICES_KEY] == ",".join(expected)
    policy = ProjectPolicyRepository(env.database).get("p1")
    assert policy.default_asr_engine is None
    assert policy.taiwanese_asr_engine is None
    # 順位清成空的就等於改走部署的備援鏈，錄音會送到專案沒選過的服務。
    assert policy.asr_engine_order == (tuple(reversed(expected)) or ("sensevoice",))
    assert policy.narrow_asr({"breeze", "r2t2", "openai"}) == set(expected)
    if not only_retired:
        assert policy.allowed_asr_engines == ("r2t2", "breeze")


def test_retired_deployment_provider_is_skipped(tmp_path):
    from app.config import TTSRouterConfig
    from app.gateway.ingestion_audio import _resolve_chain

    env_file = tmp_path / ".env"
    env_file.write_text(
        "ASR_PROVIDER=sensevoice\nASR_SENSEVOICE_URL=http://retired.test\n"
        "ASR_BREEZE_URL=http://breeze.test\n",
        encoding="utf-8",
    )
    cfg = TTSRouterConfig(_env_file=str(env_file))
    assert cfg.asr_provider == "sensevoice"
    assert not hasattr(cfg, "asr_sensevoice_url")
    assert _resolve_chain(cfg)[0] == "breeze"
