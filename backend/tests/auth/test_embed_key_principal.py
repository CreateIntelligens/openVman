"""Every scenario of the `embed-key-principal` spec.

The embed key is a public identifier, so each gate — origin, allowlist,
project binding, character restriction, rate limit, quota, CORS — is asserted
against a live app rather than against the helpers in isolation.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from tests.api.test_main import _authenticated_client, _load_main  # noqa: E402

ALLOWED_ORIGIN = "https://partner.example"
OTHER_ORIGIN = "https://evil.example"


def _register_character(runtime, char_id: str) -> None:
    from app.auth.models import ResourceType, ResourceVisibility

    try:
        runtime.resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER,
            resource_id=char_id,
            owner_user_id=None,
            visibility=ResourceVisibility.SYSTEM_PUBLIC,
        )
    except Exception:
        pass


@pytest.fixture
def embed_env(monkeypatch, tmp_path):
    """An app plus one enabled key bound to the `default` project."""
    module, _ = _load_main(monkeypatch)
    # 預設設定會把素材目錄指到 /data，測試環境沒有寫入權限。
    assets_dir = tmp_path / "characters"
    assets_dir.mkdir(parents=True, exist_ok=True)
    base_config = module.get_tts_config()
    monkeypatch.setattr(
        module,
        "get_tts_config",
        lambda: types.SimpleNamespace(
            **{**vars(base_config), "avatar_assets_dir": str(assets_dir)}
        ),
    )

    import app.routes.public_characters as public_characters

    monkeypatch.setattr(
        public_characters,
        "get_tts_config",
        module.get_tts_config,
    )
    public_characters.reset_store()

    # 建立 admin 會順便註冊 default 專案與 hayley 音色資源。
    _authenticated_client(module)

    from app.auth.embed import get_daily_counter, get_rate_limiter
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    _register_character(runtime, "aria")
    _register_character(runtime, "secret")
    get_rate_limiter().reset()
    get_daily_counter().reset()

    key = runtime.embed_keys.create(
        label="Partner site",
        project_id="default",
        allowed_origins=[ALLOWED_ORIGIN],
        default_character_id="aria",
        default_tts_provider="indextts",
        default_tts_voice="hayley",
    )
    client = TestClient(module.app, raise_server_exceptions=False)
    return module, client, key, runtime


def _headers(key_id: str, origin: str = ALLOWED_ORIGIN) -> dict[str, str]:
    return {"X-Embed-Key": key_id, "Origin": origin}


# --- Requirement: Embed key authenticates as a restricted principal ---------


def test_valid_key_on_allowlisted_route_runs_as_embed_principal(embed_env):
    module, client, key, _runtime = embed_env
    seen: dict[str, object] = {}

    async def _fake_proxy(request, path, *, current, project_id=None):
        from fastapi.responses import JSONResponse

        seen["path"] = path
        seen["account_type"] = current.user.account_type.value
        seen["transport"] = current.transport.value
        seen["project_id"] = request.state.resolved_project_id
        seen["key_id"] = current.embed_key.key_id
        return JSONResponse(content={"reply": "hi"})

    module.brain_proxy_router.routes  # 確保 router 已掛載
    import app.brain_proxy as brain_proxy

    original = brain_proxy.proxy_to_brain
    brain_proxy.proxy_to_brain = _fake_proxy
    try:
        response = client.post(
            "/api/v1/chat",
            json={"message": "hello"},
            headers=_headers(key.key_id),
        )
    finally:
        brain_proxy.proxy_to_brain = original

    assert response.status_code == 200
    assert seen["account_type"] == "embed"
    assert seen["transport"] == "embed_key"
    assert seen["project_id"] == "default"
    assert seen["key_id"] == key.key_id


def test_unknown_key_is_unauthorized(embed_env):
    _module, client, _key, _runtime = embed_env

    response = client.get(
        "/api/v1/characters",
        headers=_headers("ovk_does_not_exist"),
    )

    assert response.status_code == 401


def test_disabled_key_is_unauthorized(embed_env):
    _module, client, key, runtime = embed_env
    runtime.embed_keys.update(key.key_id, disabled=True)

    response = client.get("/api/v1/characters", headers=_headers(key.key_id))

    assert response.status_code == 401


def test_embed_key_takes_precedence_over_a_session_cookie(embed_env):
    module, _client, key, runtime = embed_env
    authenticated, _token = _authenticated_client(module)

    # 帶著有效 cookie 與 bearer，再加上 embed key：主體必須是 embed key。
    response = authenticated.get(
        "/api/v1/users",
        headers=_headers(key.key_id),
    )

    # /api/v1/users 不在允許清單內，403 證明是 embed 主體在被裁決，
    # 而不是 cookie 的 admin 身分（那會回 200）。
    assert response.status_code == 403


# --- Requirement: Route allowlist for embed principals ---------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/sessions"),
        ("GET", "/api/v1/knowledge/documents"),
        ("GET", "/api/v1/users"),
        ("GET", "/static/backgrounds/some-background/image.png"),
        ("POST", "/api/v1/projects"),
        ("GET", "/api/v1/usage/summary"),
    ],
)
def test_denied_paths_are_forbidden(embed_env, method, path):
    _module, client, key, _runtime = embed_env

    response = client.request(method, path, headers=_headers(key.key_id))

    assert response.status_code == 403


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/characters"),
        ("GET", "/api/v1/tts/providers"),
    ],
)
def test_allowlisted_read_paths_reach_their_handler(embed_env, method, path):
    _module, client, key, _runtime = embed_env

    response = client.request(method, path, headers=_headers(key.key_id))

    assert response.status_code == 200


def test_project_override_is_rejected(embed_env):
    _module, client, key, _runtime = embed_env

    response = client.post(
        "/api/v1/chat",
        json={"message": "hello", "project_id": "another-project"},
        headers=_headers(key.key_id),
    )

    assert response.status_code == 403


def test_matching_project_id_is_accepted(embed_env):
    """金鑰自己的 project_id 明寫在 body 裡不算覆寫。"""
    module, client, key, _runtime = embed_env
    import app.brain_proxy as brain_proxy

    async def _fake_proxy(request, path, *, current, project_id=None):
        from fastapi.responses import JSONResponse

        return JSONResponse(content={"reply": "ok"})

    original = brain_proxy.proxy_to_brain
    brain_proxy.proxy_to_brain = _fake_proxy
    try:
        response = client.post(
            "/api/v1/chat",
            json={"message": "hello", "project_id": "default"},
            headers=_headers(key.key_id),
        )
    finally:
        brain_proxy.proxy_to_brain = original

    assert response.status_code == 200


def test_character_restriction_blocks_other_characters(embed_env):
    _module, client, key, _runtime = embed_env

    denied = client.get(
        "/static/characters/secret/01.webm",
        headers=_headers(key.key_id),
    )

    assert denied.status_code == 403


def test_allowed_character_passes_the_middleware_gate(embed_env):
    _module, client, key, _runtime = embed_env

    allowed = client.get(
        "/static/characters/aria/01.webm",
        headers=_headers(key.key_id),
    )

    # 檔案不存在所以是 404；重點是沒有被 403 擋在 middleware。
    assert allowed.status_code == 404


def test_additional_allowed_character_ids_are_honoured(embed_env):
    _module, client, key, runtime = embed_env
    runtime.embed_keys.update(key.key_id, allowed_character_ids=["secret"])

    response = client.get(
        "/static/characters/secret/01.webm",
        headers=_headers(key.key_id),
    )

    assert response.status_code == 404


# --- Requirement: Origin allowlist ----------------------------------------


def test_missing_origin_is_forbidden(embed_env):
    _module, client, key, _runtime = embed_env

    response = client.get(
        "/api/v1/characters",
        headers={"X-Embed-Key": key.key_id},
    )

    assert response.status_code == 403


def test_unlisted_origin_is_forbidden_without_cors_headers(embed_env):
    _module, client, key, _runtime = embed_env

    response = client.get(
        "/api/v1/characters",
        headers=_headers(key.key_id, OTHER_ORIGIN),
    )

    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers


# --- Requirement: Rate limit and daily quota ------------------------------


def test_per_minute_limit_returns_429_with_retry_after(embed_env):
    _module, client, key, runtime = embed_env
    runtime.embed_keys.update(key.key_id, rate_limit_per_minute=2)

    first = client.get("/api/v1/characters", headers=_headers(key.key_id))
    second = client.get("/api/v1/characters", headers=_headers(key.key_id))
    third = client.get("/api/v1/characters", headers=_headers(key.key_id))

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    assert int(third.headers["Retry-After"]) >= 1


def test_daily_quota_returns_429_and_still_touches_last_used(embed_env):
    _module, client, key, runtime = embed_env
    runtime.embed_keys.update(key.key_id, daily_request_quota=1)

    first = client.get("/api/v1/characters", headers=_headers(key.key_id))
    second = client.get("/api/v1/characters", headers=_headers(key.key_id))

    assert first.status_code == 200
    assert second.status_code == 429
    assert int(second.headers["Retry-After"]) >= 1
    from app.auth.embed import get_bookkeeper

    assert get_bookkeeper().drain(timeout=5)
    assert runtime.embed_keys.get(key.key_id).last_used_at is not None
    assert runtime.embed_keys.requests_today(key.key_id) == 2


# --- Requirement: CORS only for embed principals --------------------------


def test_preflight_returns_204_with_cors_headers(embed_env):
    _module, client, _key, _runtime = embed_env

    # 瀏覽器的 preflight 不帶自訂標頭，只能靠 Origin 對照金鑰白名單
    response = client.options(
        "/api/v1/chat",
        headers={
            "Origin": ALLOWED_ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-embed-key",
        },
    )

    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN
    assert response.headers["Vary"] == "Origin"
    assert "X-Embed-Key" in response.headers["Access-Control-Allow-Headers"]
    assert "POST" in response.headers["Access-Control-Allow-Methods"]
    assert "access-control-allow-credentials" not in response.headers


def test_preflight_on_a_denied_path_is_forbidden(embed_env):
    _module, client, key, _runtime = embed_env

    response = client.options(
        "/api/v1/users",
        headers={
            "X-Embed-Key": key.key_id,
            "Origin": ALLOWED_ORIGIN,
            "Access-Control-Request-Method": "GET",
        },
    )

    assert response.status_code == 403


def test_preflight_from_unlisted_origin_gets_no_cors(embed_env):
    _module, client, _key, _runtime = embed_env

    response = client.options(
        "/api/v1/chat",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-embed-key",
        },
    )

    assert response.status_code != 204
    assert "access-control-allow-origin" not in response.headers


def test_preflight_on_a_non_allowlisted_path_is_not_cors_approved(embed_env):
    _module, client, _key, _runtime = embed_env

    response = client.options(
        "/api/v1/users",
        headers={"Origin": ALLOWED_ORIGIN, "Access-Control-Request-Method": "GET"},
    )

    assert "access-control-allow-origin" not in response.headers


def test_embed_errors_carry_cors_headers_for_allowed_origins(embed_env):
    _module, client, key, runtime = embed_env
    runtime.embed_keys.update(key.key_id, rate_limit_per_minute=1)

    client.get("/api/v1/characters", headers=_headers(key.key_id))
    limited = client.get("/api/v1/characters", headers=_headers(key.key_id))
    assert limited.status_code == 429
    assert limited.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN

    runtime.embed_keys.update(key.key_id, disabled=True)
    disabled = client.get("/api/v1/characters", headers=_headers(key.key_id))
    assert disabled.status_code == 401
    assert disabled.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN

    unknown = client.get("/api/v1/characters", headers=_headers("ovk_unknown"))
    assert unknown.status_code == 401
    assert unknown.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN


def test_embed_response_carries_cors_headers(embed_env):
    _module, client, key, _runtime = embed_env

    response = client.get("/api/v1/characters", headers=_headers(key.key_id))

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN


def test_session_request_gets_no_cors_headers(embed_env):
    module, _client, _key, _runtime = embed_env
    authenticated, _token = _authenticated_client(module)

    response = authenticated.get(
        "/api/v1/characters",
        headers={"Origin": OTHER_ORIGIN},
    )

    assert "access-control-allow-origin" not in response.headers


# --- Requirement: Usage attribution for embed keys ------------------------


def test_trusted_upstream_headers_carry_the_principal(embed_env):
    _module, _client, key, _runtime = embed_env

    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.embed import embed_user_record
    from app.brain_proxy import _trusted_upstream_headers

    class _Request:
        headers = {"content-type": "application/json"}
        state = type("S", (), {})()

    current = CurrentAccount(
        user=embed_user_record(key),
        transport=AuthTransport.EMBED_KEY,
        embed_key=key,
    )
    headers = _trusted_upstream_headers(
        _Request(),
        current=current,
        project_id="default",
    )

    assert headers["X-Principal-Type"] == "embed_key"
    assert headers["X-Principal-Id"] == key.key_id
    assert headers["X-OpenVMan-Project-ID"] == "default"


def test_client_supplied_principal_headers_are_stripped(embed_env):
    _module, _client, key, _runtime = embed_env

    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.embed import embed_user_record
    from app.brain_proxy import _trusted_upstream_headers

    class _Request:
        headers = {
            "x-principal-type": "user",
            "x-principal-id": "root",
            "content-type": "application/json",
        }
        state = type("S", (), {})()

    current = CurrentAccount(
        user=embed_user_record(key),
        transport=AuthTransport.EMBED_KEY,
        embed_key=key,
    )
    headers = _trusted_upstream_headers(_Request(), current=current, project_id="default")

    assert headers["X-Principal-Type"] == "embed_key"
    assert headers["X-Principal-Id"] == key.key_id


def test_session_principal_headers_identify_the_account(embed_env):
    module, _client, _key, _runtime = embed_env
    _authenticated_client(module)

    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.runtime import get_auth_runtime
    from app.brain_proxy import _trusted_upstream_headers

    user = get_auth_runtime().users.get_by_username("test-admin")

    class _Request:
        headers = {"content-type": "application/json"}
        state = type("S", (), {})()

    current = CurrentAccount(user=user, transport=AuthTransport.COOKIE)
    headers = _trusted_upstream_headers(_Request(), current=current, project_id="default")

    assert headers["X-Principal-Type"] == "user"
    assert headers["X-Principal-Id"] == user.id


def test_character_list_shows_the_key_projects_own_characters(embed_env, tmp_path):
    # 2026-10-16 人物全部改成專案專屬後，公開清單對 SDK 是空的；帶 Embed key 的網站
    # 要看得到自己專案的人物，別的專案的人物與金鑰沒允許的仍不列。
    from app.auth.models import ResourceType, ResourceVisibility

    _module, client, key, runtime = embed_env
    for char_id, owner in (("proj-own", "default"), ("proj-other", "other"), ("proj-extra", "default")):
        char_dir = tmp_path / "characters" / char_id
        char_dir.mkdir(parents=True, exist_ok=True)
        (char_dir / "01.webm").write_bytes(b"webm")
        (char_dir / "combined_data.json.gz").write_bytes(b"\x1f\x8bdata")
        runtime.resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER,
            resource_id=char_id,
            owner_user_id=None,
            visibility=ResourceVisibility.PROJECT,
            owner_project_id=owner,
        )
    runtime.embed_keys.update(key.key_id, allowed_character_ids=["proj-own", "proj-other"])

    anonymous = client.get("/api/v1/characters").json()["characters"]
    embedded = client.get("/api/v1/characters", headers=_headers(key.key_id)).json()["characters"]

    assert [c["char_id"] for c in anonymous] == []
    assert [c["char_id"] for c in embedded] == ["proj-own"]


def test_character_list_hides_public_characters_the_key_cannot_load(embed_env, tmp_path):
    # 全域公開人物不在金鑰白名單時，素材路徑回 403；清單也不能列出它。
    from app.auth.models import ResourceType, ResourceVisibility

    _module, client, key, runtime = embed_env
    for char_id, visibility, owner in (
        ("public-allowed", ResourceVisibility.SYSTEM_PUBLIC, None),
        ("public-other", ResourceVisibility.SYSTEM_PUBLIC, None),
        ("proj-own", ResourceVisibility.PROJECT, "default"),
    ):
        char_dir = tmp_path / "characters" / char_id
        char_dir.mkdir(parents=True, exist_ok=True)
        (char_dir / "01.webm").write_bytes(b"webm")
        (char_dir / "combined_data.json.gz").write_bytes(b"\x1f\x8bdata")
        runtime.resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER,
            resource_id=char_id,
            owner_user_id=None,
            visibility=visibility,
            owner_project_id=owner,
        )
    runtime.embed_keys.update(key.key_id, allowed_character_ids=["public-allowed", "proj-own"])

    anonymous = client.get("/api/v1/characters").json()["characters"]
    embedded = client.get("/api/v1/characters", headers=_headers(key.key_id)).json()["characters"]
    blocked = client.get("/static/characters/public-other/01.webm", headers=_headers(key.key_id))

    assert sorted(c["char_id"] for c in anonymous) == ["public-allowed", "public-other"]
    assert sorted(c["char_id"] for c in embedded) == ["proj-own", "public-allowed"]
    assert blocked.status_code == 403


def _capture_brain_project(monkeypatch):
    """Record the requests the proxy really sends to Brain, after its own checks."""
    import httpx

    import app.brain_proxy as brain_proxy
    seen: list[tuple[str | None, str | None]] = []

    class _Client:
        def build_request(self, method, url, **kwargs):
            return httpx.Request(method, url, headers=kwargs.get("headers"), content=kwargs.get("content"), params=kwargs.get("params"))

        async def send(self, request, **_kwargs):
            seen.append((request.url.params.get("project_id"), request.headers.get("X-OpenVMan-Project-ID")))
            return httpx.Response(200, json={"language": "en", "text": "Hello", "voice": None}, request=request)

    monkeypatch.setattr(brain_proxy._http, "get", lambda: _Client())
    return seen

def test_embed_key_reads_its_own_projects_greeting(embed_env, monkeypatch):
    _module, client, key, _runtime = embed_env
    seen = _capture_brain_project(monkeypatch)

    without = client.get("/api/v1/personas/greeting?language=en", headers=_headers(key.key_id))
    matching = client.get("/api/v1/personas/greeting?language=en&project_id=default", headers=_headers(key.key_id))

    assert (without.status_code, matching.status_code) == (200, 200)
    # 沒帶專案時代理也要把金鑰綁定的專案寫進網址與標頭，Brain 才不會退回別的專案。
    assert len(seen) == 2
    assert {query for query, _ in seen} == {header for _, header in seen} == {seen[0][1]}
    assert seen[0][1]


def test_embed_key_cannot_read_another_projects_greeting(embed_env, monkeypatch):
    _module, client, key, _runtime = embed_env
    seen = _capture_brain_project(monkeypatch)

    response = client.get("/api/v1/personas/greeting?language=en&project_id=another-project", headers=_headers(key.key_id))

    assert response.status_code == 403
    assert seen == []


def test_embed_key_still_cannot_change_persona_settings(embed_env):
    _module, client, key, _runtime = embed_env

    for method, path in (("PUT", "/api/v1/personas/language-settings"), ("PUT", "/api/v1/personas/label"), ("GET", "/api/v1/knowledge/reply-links"), ("PUT", "/api/v1/knowledge/reply-links"), ("GET", "/api/v1/personas/language-settings")):
        assert client.request(method, path, json={}, headers=_headers(key.key_id)).status_code == 403


# --- Quick Q&A is readable for the key's own project -----------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/knowledge/qa/nodes",
        "/api/v1/knowledge/qa/nodes/node-1/merged",
        "/api/v1/knowledge/qa/images/abc123.png",
    ],
)
def test_embed_key_reads_its_own_projects_quick_qa(embed_env, monkeypatch, path):
    _module, client, key, _runtime = embed_env
    seen = _capture_brain_project(monkeypatch)

    response = client.get(path, headers=_headers(key.key_id))

    assert response.status_code == 200
    # 沒帶專案也一樣：代理把金鑰綁定的專案寫進網址與標頭，Brain 不會退回 default 以外的專案。
    assert len(seen) == 1
    query_project, header_project = seen[0]
    assert query_project == header_project and query_project


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/knowledge/qa/nodes?project_id=another-project",
        "/api/v1/knowledge/qa/nodes/node-1/merged?project_id=another-project",
        "/api/v1/knowledge/qa/images/abc123.png?project_id=another-project",
    ],
)
def test_embed_key_cannot_read_another_projects_quick_qa(embed_env, monkeypatch, path):
    _module, client, key, _runtime = embed_env
    seen = _capture_brain_project(monkeypatch)

    response = client.get(path, headers=_headers(key.key_id))

    assert response.status_code == 403
    assert seen == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        # 同一條路徑的寫入仍擋。
        ("PUT", "/api/v1/knowledge/qa/nodes/node-1/merged"),
        ("DELETE", "/api/v1/knowledge/qa/images/abc123.png"),
        ("POST", "/api/v1/knowledge/qa/nodes"),
        ("POST", "/api/v1/knowledge/qa/images"),
        # 只開快速問答顯示要用的，其餘 QA 讀取（題庫原文、匯出、同步狀態）不開。
        ("GET", "/api/v1/knowledge/qa"),
        ("GET", "/api/v1/knowledge/qa/questions"),
        ("GET", "/api/v1/knowledge/qa/export"),
        ("GET", "/api/v1/knowledge/qa/sync-status"),
        ("GET", "/api/v1/knowledge/qa/nodes/node-1"),
        ("GET", "/api/v1/knowledge/qa/nodes/node-1/merged/extra"),
        ("GET", "/api/v1/knowledge/qa/images/a/b.png"),
    ],
)
def test_embed_key_quick_qa_access_stays_read_only(embed_env, monkeypatch, method, path):
    _module, client, key, _runtime = embed_env
    seen = _capture_brain_project(monkeypatch)

    response = client.request(method, path, json={}, headers=_headers(key.key_id))

    assert response.status_code in {403, 404}
    assert seen == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/knowledge/qa/images/..",
        "/api/v1/knowledge/qa/nodes/../merged",
        "/api/v1/knowledge/qa/nodes/./merged",
    ],
)
def test_embed_allowlist_rejects_dot_segments(path):
    from app.auth.embed import is_allowlisted, is_preflight_target

    assert not is_allowlisted("GET", path)
    assert not is_preflight_target(path)


def test_quick_qa_preflight_is_cors_approved(embed_env):
    _module, client, _key, _runtime = embed_env

    for path in (
        "/api/v1/knowledge/qa/nodes",
        "/api/v1/knowledge/qa/nodes/node-1/merged",
        "/api/v1/knowledge/qa/images/abc123.png",
    ):
        response = client.options(
            path,
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Embed-Key",
            },
        )
        assert response.status_code == 204, path
        assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
