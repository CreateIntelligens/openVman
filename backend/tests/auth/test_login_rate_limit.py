"""Login failures are counted across entry points with independent limits."""

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import routes
from app.auth.attempt_limiter import FailedAttemptLimiter
from app.auth.models import AccountRole, ResourceType, ResourceVisibility
from app.auth.passwords import hash_password
from app.auth.runtime import build_auth_runtime, get_auth_runtime
from app.auth.temporary_accounts_repository import TemporaryCredentialCreate
from app.config import TTSRouterConfig

_PASSWORD = "correct-password"
_WRONG_PASSWORD = "wrong-password"
_LOGIN = "/api/v1/auth/login"
_ADMIN_LOGIN = "/api/v1/auth/admin-login"
_TEMPORARY_LOGIN = "/api/v1/auth/temporary-login"
_ADMIN_TEMPORARY_LOGIN = "/api/v1/auth/admin-temporary-login"


@pytest.fixture()
def clock():
    return [0.0]


@pytest.fixture()
def make_client(tmp_path, monkeypatch, clock):
    def make():
        config = TTSRouterConfig(
            _env_file=None,
            env="dev",
            auth_database_path=str(tmp_path / "accounts.db"),
            backend_workers=1,
        )
        runtime = build_auth_runtime(config)

        for limiter in (
            runtime.login_attempts_by_account,
            runtime.login_attempts_by_account_ip,
            runtime.login_attempts_by_ip,
        ):
            if limiter is not None:
                assert isinstance(limiter, FailedAttemptLimiter)
                monkeypatch.setattr(limiter, "_clock", lambda: clock[0])

        app = FastAPI()
        app.include_router(routes.auth_router)
        app.dependency_overrides[get_auth_runtime] = lambda: runtime
        return TestClient(app), runtime

    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP", "2")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "3")
    monkeypatch.setenv("LOGIN_FAILURE_WINDOW_SECONDS", "10")
    return make


@pytest.fixture()
def verified_passwords(monkeypatch):
    hashes = []

    def verify(password, password_hash):
        hashes.append(password_hash)
        return password == _PASSWORD

    monkeypatch.setattr(routes, "verify_password", verify)
    return hashes


def _login(client, username, *, password=_WRONG_PASSWORD, path=_LOGIN):
    return client.post(path, json={"username": username, "password": password})


def _client_from_ip(client, index):
    return TestClient(client.app, client=(f"198.51.100.{index}", 50000))


def test_account_limit_applies_to_unknown_users_and_both_portals(
    make_client,
    clock,
    verified_passwords,
):
    client, _ = make_client()
    assert _login(client, " Missing ").status_code == 401
    assert _login(client, "MISSING", path=_ADMIN_LOGIN).status_code == 401

    response = _login(client, "missing")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert verified_passwords == [routes._DUMMY_PASSWORD_HASH] * 2
    assert _login(client, "other").status_code == 401

    clock[0] = 10.0
    assert _login(client, "missing").status_code == 401


def test_account_limit_uses_same_username_normalization_as_lookup(
    make_client,
    verified_passwords,
):
    client, runtime = make_client()
    account = runtime.users.create(
        username="Straße",
        password_hash="stored-hash",
        role=AccountRole.USER,
    )

    assert _login(client, "Straße").status_code == 401
    assert _login(client, " ＳＴＲＡＳＳＥ ").status_code == 401
    assert _login(client, "strasse").status_code == 429
    assert verified_passwords == [account.password_hash, account.password_hash]


def test_ip_limit_counts_failures_across_accounts(make_client, verified_passwords):
    client, _ = make_client()
    for username in ("first", "second", "third"):
        assert _login(client, username).status_code == 401
    response = _login(client, "fourth")
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert len(verified_passwords) == 3


def test_success_clears_the_account_ip_limit_and_keeps_the_ip_limit(
    make_client,
    monkeypatch,
    verified_passwords,
):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "4")
    client, runtime = make_client()
    runtime.users.create(
        username="login-user",
        password_hash="stored-hash",
        role=AccountRole.USER,
    )

    assert _login(client, "login-user").status_code == 401
    success = _login(client, "login-user", password=_PASSWORD)
    assert success.status_code == 200
    assert success.cookies.get("openvman_session") == success.json()["token"]
    for _ in range(2):
        assert _login(client, "login-user").status_code == 401
    assert _login(client, "login-user").status_code == 429
    assert _login(client, "other").status_code == 401
    assert _login(client, "different").status_code == 429


def test_retry_after_uses_later_expiry_when_both_limits_apply(
    make_client,
    monkeypatch,
    clock,
    verified_passwords,
):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP", "1")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "2")
    client, _ = make_client()
    assert _login(client, "first").status_code == 401
    clock[0] = 3.0
    assert _login(client, "second").status_code == 401

    first = _login(client, "first")
    second = _login(client, "second")
    assert first.status_code == second.status_code == 429
    assert first.headers["Retry-After"] == "7"
    assert second.headers["Retry-After"] == "10"


@pytest.mark.parametrize(
    ("disabled", "account_layer", "ip_layer"),
    [
        (("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP",), False, True),
        (("LOGIN_MAX_FAILURES_PER_IP",), True, False),
        (
            ("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP", "LOGIN_MAX_FAILURES_PER_IP"),
            False,
            False,
        ),
        (("LOGIN_FAILURE_WINDOW_SECONDS",), False, False),
    ],
)
def test_zero_disables_only_the_configured_limits(
    disabled,
    account_layer,
    ip_layer,
    make_client,
    monkeypatch,
    verified_passwords,
):
    for name in disabled:
        monkeypatch.setenv(name, "0")
    client, runtime = make_client()
    assert (runtime.login_attempts_by_account_ip is not None) is account_layer
    assert (runtime.login_attempts_by_ip is not None) is ip_layer
    if "LOGIN_FAILURE_WINDOW_SECONDS" in disabled:
        assert runtime.login_attempts_by_account is None

    allowed_attempts = min(2 if account_layer else 8, 3 if ip_layer else 8)
    for _ in range(allowed_attempts):
        assert _login(client, "same-user").status_code == 401
    expected = 429 if account_layer or ip_layer else 401
    assert _login(client, "same-user").status_code == expected


def test_admin_portal_denial_does_not_count_as_failure(make_client, verified_passwords):
    client, runtime = make_client()
    runtime.users.create(
        username="front-end-only",
        password_hash="stored-hash",
        role=AccountRole.USER,
    )
    for _ in range(4):
        response = _login(
            client,
            "front-end-only",
            password=_PASSWORD,
            path=_ADMIN_LOGIN,
        )
        assert response.status_code == 403

    assert _login(client, "front-end-only", password=_PASSWORD).status_code == 200


@pytest.mark.parametrize(
    ("loadtest", "activate_at", "detail"),
    [
        (True, None, "Invalid credentials"),
        (False, datetime(2000, 1, 1, tzinfo=timezone.utc), "此批次已過期或被撤銷"),
    ],
)
def test_temporary_401_responses_count_in_both_portals(
    make_client,
    loadtest,
    activate_at,
    detail,
):
    client, runtime = make_client()
    passwords = _temporary_batch(runtime, loadtest, activate_at)
    for path, password in zip(
        (_TEMPORARY_LOGIN, _ADMIN_TEMPORARY_LOGIN),
        [passwords[0]] * 2,
        strict=True,
    ):
        response = client.post(path, json={"password": password})
        assert response.status_code == 401
        assert response.json() == {"detail": detail}
    assert (
        client.post(_TEMPORARY_LOGIN, json={"password": passwords[0]}).status_code
        == 429
    )


def test_formal_username_temporary_does_not_share_the_temporary_login_limit(
    make_client,
    verified_passwords,
):
    client, runtime = make_client()
    runtime.users.create(
        username="temporary",
        password_hash="stored-hash",
        role=AccountRole.USER,
    )
    for _ in range(2):
        assert (
            client.post(
                _TEMPORARY_LOGIN,
                json={"password": _WRONG_PASSWORD},
            ).status_code
            == 401
        )
    assert _login(client, "temporary", password=_PASSWORD).status_code == 200
    assert (
        client.post(
            _TEMPORARY_LOGIN,
            json={"password": _WRONG_PASSWORD},
        ).status_code
        == 429
    )


def test_formal_account_limit_applies_across_ips(
    make_client,
    monkeypatch,
    clock,
    verified_passwords,
):
    monkeypatch.delenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", raising=False)
    client, runtime = make_client()
    runtime.users.create(
        username="login-user",
        password_hash="stored-hash",
        role=AccountRole.ADMIN,
    )
    for index in range(1, 26):
        peer = _client_from_ip(client, index)
        path = _LOGIN if index % 2 else _ADMIN_LOGIN
        response = _login(peer, "login-user", path=path)
        if index <= 20:
            assert response.status_code == 401
        else:
            assert response.status_code == 429
            assert response.headers["Retry-After"] == "10"

    other_ip = _client_from_ip(client, 26)
    assert _login(other_ip, "login-user", password=_PASSWORD).status_code == 429
    assert verified_passwords == ["stored-hash"] * 20

    clock[0] = 10.0
    assert _login(other_ip, "login-user", password=_PASSWORD).status_code == 200


def test_retry_after_includes_the_formal_account_limit(
    make_client,
    monkeypatch,
    clock,
    verified_passwords,
):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", "1")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "1")
    client, _ = make_client()
    assert _login(client, "other-user").status_code == 401

    clock[0] = 3.0
    assert _login(_client_from_ip(client, 1), "login-user").status_code == 401
    blocked = _login(client, "login-user")
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "10"
    assert len(verified_passwords) == 2


def test_temporary_login_has_no_global_account_limit(
    make_client,
    monkeypatch,
    verified_passwords,
):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", "20")
    client, _ = make_client()
    for index in range(1, 26):
        peer = _client_from_ip(client, index)
        path = _TEMPORARY_LOGIN if index % 2 else _ADMIN_TEMPORARY_LOGIN
        assert peer.post(path, json={"password": _WRONG_PASSWORD}).status_code == 401
    assert len(verified_passwords) == 25


def test_success_resets_the_formal_account_limit_across_ips(
    make_client,
    monkeypatch,
    verified_passwords,
):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", "2")
    client, runtime = make_client()
    runtime.users.create(
        username="login-user",
        password_hash="stored-hash",
        role=AccountRole.USER,
    )

    assert _login(_client_from_ip(client, 1), "login-user").status_code == 401
    success = _login(_client_from_ip(client, 2), "login-user", password=_PASSWORD)
    assert success.status_code == 200
    assert _login(_client_from_ip(client, 3), "login-user").status_code == 401
    assert _login(_client_from_ip(client, 4), "login-user").status_code == 401
    assert _login(_client_from_ip(client, 5), "login-user").status_code == 429


def test_zero_disables_the_formal_account_limit_only(
    make_client,
    monkeypatch,
    verified_passwords,
):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", "0")
    client, runtime = make_client()
    assert runtime.login_attempts_by_account is None
    for index in range(1, 26):
        assert _login(_client_from_ip(client, index), "login-user").status_code == 401

    same_ip = _client_from_ip(client, 25)
    assert _login(same_ip, "login-user").status_code == 401
    assert _login(same_ip, "login-user").status_code == 429


def test_concurrent_reservations(make_client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from time import sleep

    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP", "5")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "30")
    client, _ = make_client()
    ready = Barrier(40)
    calls = []

    def verify(*args):
        calls.append(1)
        sleep(0.2)
        return False

    def submit(_):
        ready.wait(timeout=15)
        return _login(client, "example").status_code

    monkeypatch.setattr(routes, "verify_password", verify)
    with ThreadPoolExecutor(40) as pool:
        results = list(pool.map(submit, range(40)))
    assert len(calls) == 5
    assert results.count(401) == 5
    assert results.count(429) == 35


@pytest.mark.parametrize(
    "path,body",
    [
        (_LOGIN, {"username": "a" * 151, "password": "x"}),
        (_LOGIN, {"username": "a", "password": "x" * 1025}),
        (_TEMPORARY_LOGIN, {"password": "x" * 1025}),
    ],
)
def test_login_size(make_client, verified_passwords, path, body):
    client, _ = make_client()
    assert client.post(path, json=body).status_code == 422
    assert not verified_passwords


def test_hash_key(make_client, verified_passwords):
    from hashlib import sha256

    client, runtime = make_client()
    _login(client, "Example")
    key = "formal:" + sha256(b"example").hexdigest()[:32]
    assert list(runtime.login_attempts_by_account._failures) == [key]


def test_exempt_only_global(make_client, monkeypatch, verified_passwords):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", "1")
    monkeypatch.setenv(
        "LOGIN_ACCOUNT_LIMIT_EXEMPT_CIDRS", "10.0.0.0/8, 198.51.100.2/32"
    )
    client, _ = make_client()
    assert _login(client, "one").status_code == 401
    assert _login(_client_from_ip(client, 1), "one").status_code == 429
    office = _client_from_ip(client, 2)
    assert [_login(office, "one").status_code for _ in range(3)] == [401, 401, 429]
    assert _login(office, "two").status_code == 401
    assert _login(office, "three").status_code == 429


def test_ipv6_prefix(make_client, verified_passwords):
    client, _ = make_client()

    def login_at(i):
        return _login(TestClient(client.app, client=(f"2001:db8:1:2::{i}", 1)), "x")

    assert [login_at(i).status_code for i in range(3)] == [401, 401, 429]


def test_attempt_cleanup_on_error(make_client, monkeypatch):
    client, runtime = make_client()

    def error(*args):
        raise RuntimeError("test")

    monkeypatch.setattr(routes, "verify_password", error)
    with pytest.raises(RuntimeError):
        _login(client, "one")
    assert runtime.login_throttle
    assert not runtime.login_attempts_by_account._failures
    assert not runtime.login_attempts_by_account_ip._failures
    assert not runtime.login_attempts_by_ip._failures


def _temporary_batch(runtime, loadtest=False, activate_at=None):
    creator = runtime.users.create(
        username="creator",
        password_hash="stored-hash",
        role=AccountRole.ADMIN,
    )
    grants = [
        (ResourceType.PROJECT, "test-project"),
        (ResourceType.AVATAR_CHARACTER, "test-character"),
        (ResourceType.CUSTOM_VOICE, "test-voice"),
    ]
    for resource_type, resource_id in grants:
        runtime.resources.register(
            resource_type=resource_type,
            resource_id=resource_id,
            owner_user_id=creator.id,
            visibility=ResourceVisibility.PRIVATE,
        )
    passwords = [f"{index:012d}ABCDEFGH" for index in range(5)]
    runtime.temporary_accounts.create_batch(
        created_by=creator.id,
        credentials=[
            TemporaryCredentialCreate(password[:12], hash_password(password))
            for password in passwords
        ],
        grants=grants,
        defaults=("test-project", "test-character", "indextts", "test-voice"),
        duration_seconds=60,
        admin_portal_access=True,
        loadtest=loadtest,
        activate_at=activate_at,
    )
    return passwords


def test_temporary_locator_isolation(make_client, monkeypatch):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP", "5")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "30")
    client, runtime = make_client()
    a, b, *_ = _temporary_batch(runtime)

    def login(password):
        return client.post(_TEMPORARY_LOGIN, json={"password": password}).status_code

    for _ in range(5):
        assert login(a[:12] + "XXXXXXXX") == 401
    assert login(a) == 429
    assert login(b) == 200
    assert login(a) == 429
