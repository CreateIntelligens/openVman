"""The website trial end to end inside Backend, with an in-memory Brain."""

from __future__ import annotations

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import brain_proxy
from app.auth.embed import get_daily_counter, get_rate_limiter
from app.auth.embed_key_routes import router as embed_key_router
from app.auth.middleware import FailClosedAuthMiddleware
from app.auth.models import AccountRole, ResourceType, ResourceVisibility
from app.auth.runtime import get_auth_runtime
from app.config import get_tts_config
from app.project_body_limit import ProjectBodyLimitMiddleware
from app.project_routes import router as project_router
from app.trial import brain as trial_brain
from app.trial import service
from app.trial.routes import admin_router, public_router

_SECRET = "service-secret-for-trial-tests-0123456789"
_SITE = "https://www.example.com"
_DEFAULT = "company-intro"
_DOC = (Path(__file__).with_name("fixtures") / "sample.docx").read_bytes()


class FakeBrain:
    def __init__(self) -> None:
        self.projects: dict[str, dict] = {}
        self.requests: list[tuple[str, str, httpx.Request]] = []
        self.fail: set[tuple[str, str]] = set()
        self.on_reindex = None
        self.on_upload = None
        self._next = 0

    def seen(self, method: str, path: str) -> list[httpx.Request]:
        return [r for m, p, r in self.requests if (m, p) == (method, path)]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        method, path = request.method, request.url.path.removeprefix("/brain/")
        self.requests.append((method, path, request))
        if (method, path) in self.fail:
            return httpx.Response(500, json={"detail": "boom"})
        is_json = "json" in request.headers.get("content-type", "")
        body = json.loads(request.content) if is_json and request.content else {}
        if (method, path) == ("POST", "projects"):
            self._next += 1
            project_id = f"proj-{self._next}"
            self.projects[project_id] = {"label": body["label"], "document": None}
            return httpx.Response(200, json={"project_id": project_id, "label": body["label"]})
        if (method, path) == ("GET", "projects"):
            return httpx.Response(200, json={"projects": [
                {"project_id": key, "label": value["label"]}
                for key, value in self.projects.items()
            ]})
        if method == "GET" and path.startswith("projects/"):
            known = path.removeprefix("projects/") in self.projects
            return httpx.Response(200 if known else 400, json={"detail": "專案不存在"})
        if (method, path) == ("DELETE", "projects"):
            self.projects.pop(body["project_id"])
            return httpx.Response(200, json={"status": "ok"})
        if (method, path) == ("GET", "personas/guardrails"):
            return httpx.Response(200, json={"content": "# 保護規則", "template": "T"})
        if (method, path) == ("PUT", "knowledge/document"):
            self.projects[body["project_id"]]["guardrails"] = body["content"]
            return httpx.Response(200, json={"status": "ok"})
        if (method, path) == ("POST", "knowledge/upload"):
            if self.on_upload:
                await self.on_upload()
            return httpx.Response(200, json={"status": "ok"})
        if (method, path) == ("POST", "knowledge/reindex"):
            if self.on_reindex:
                self.on_reindex()
            return httpx.Response(200, json={"status": "ok", "chunk_count": 3})
        return httpx.Response(200, json={"reply": "好的"})


@pytest.fixture()
def brain(monkeypatch) -> FakeBrain:
    fake = FakeBrain()

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(fake))

    monkeypatch.setattr(trial_brain._http, "get", client)
    monkeypatch.setattr(brain_proxy._http, "get", client)
    return fake


@pytest.fixture()
def configure(monkeypatch):
    def apply(**overrides: str) -> None:
        for name, value in {
            "TRIAL_ENABLED": "true",
            "TRIAL_SERVICE_SECRET": _SECRET,
            "TRIAL_CONTACT_HASH_SECRET": "hash-secret-for-trial-tests-0123456789ab",
            "TRIAL_DEFAULT_PROJECT_ID": _DEFAULT,
            "TRIAL_ALLOWED_ORIGINS": _SITE,
            "TRIAL_IP_HOURLY_LIMIT": "1000",
            **overrides,
        }.items():
            monkeypatch.setenv(name, value)
        get_tts_config.cache_clear()
        get_auth_runtime.cache_clear()

    return apply


@pytest.fixture()
def start(brain, configure):
    """Build the app; call it again with settings to restart with them."""
    clients: list[TestClient] = []

    def run(**overrides: str) -> TestClient:
        configure(**overrides)
        runtime = get_auth_runtime()
        if runtime.users.get_by_username("ai360") is None:
            root = runtime.users.create_root(username="ai360", password_hash="x")
            runtime.users.create(
                username="admin", password_hash="x", role=AccountRole.ADMIN, created_by=root.id,
            )
            runtime.users.create(
                username="member", password_hash="x", role=AccountRole.USER, created_by=root.id,
            )
            runtime.resources.register(
                resource_type=ResourceType.PROJECT, resource_id=_DEFAULT, owner_user_id=None,
                visibility=ResourceVisibility.SYSTEM_PUBLIC,
            )
        get_rate_limiter().reset()
        get_daily_counter().reset()
        app = FastAPI()
        app.add_middleware(ProjectBodyLimitMiddleware)
        app.add_middleware(FailClosedAuthMiddleware)
        for router in (
            public_router, admin_router, embed_key_router, project_router, brain_proxy.router,
        ):
            app.include_router(router)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield run
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture()
def client(start) -> TestClient:
    return start()


def _create(client: TestClient, n: int = 1, *, secret: str = _SECRET, **overrides):
    return client.post("/api/v1/trials", headers={"Authorization": f"Bearer {secret}"}, json={
        "company": "範例公司", "email": f"user{n}@example.com", "phone": f"09120000{n:02d}",
        "client_ip": "203.0.113.5", **overrides,
    })


def _key(created) -> dict[str, str]:
    assert created.status_code in {200, 201}, created.text
    return {"X-Embed-Key": created.json()["embed_key"], "Origin": _SITE}


def _upload(client: TestClient, key: dict[str, str], name="介紹.docx", content=_DOC):
    return client.post("/api/v1/trial/document", headers=key, files={"file": (name, content)})


def _wait(client: TestClient, key: dict[str, str], state: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        body = client.get("/api/v1/trial", headers=key).json()
        if body.get("state") == state:
            return body
        time.sleep(0.05)
    raise AssertionError(f"never became {state}: {body}")


def _chat(client: TestClient, key: dict[str, str], message="你好", **extra):
    return client.post("/api/v1/chat", headers=key, json={"message": message, **extra})


def _bearer(username: str) -> dict[str, str]:
    runtime = get_auth_runtime()
    return {"Authorization": f"Bearer {runtime.tokens.issue(runtime.users.get_by_username(username))}"}


def _sql(statement: str, *params) -> None:
    with sqlite3.connect(get_auth_runtime().database.path) as connection:
        connection.execute(statement, params)


def _code(response) -> tuple[int, str]:
    assert set(response.json()) == {"code", "detail"}, response.text
    return response.status_code, response.json()["code"]


# ── 建立 ──────────────────────────────────────────────────

def test_create_returns_a_working_key_bound_to_the_company_project(client, brain):
    created = _create(client)
    assert created.status_code == 201
    body = created.json()
    assert body["resumed"] is False and body["state"] == "default"
    assert body["character_id"] == "local_04"
    assert body["upload"] == {
        "allowed": True, "max_bytes": 2097152, "extensions": [".doc", ".docx", ".md"],
    }
    assert body["expires_at"].endswith("+08:00")
    assert brain.projects["proj-1"]["label"] == "範例公司test"
    assert "官網試用規則" in brain.projects["proj-1"]["guardrails"]
    assert "不提官方 LINE" in brain.projects["proj-1"]["guardrails"]

    assert _chat(client, _key(created)).status_code == 200
    sent = brain.seen("POST", "chat")[-1]
    assert sent.headers["X-OpenVMan-Project-ID"] == _DEFAULT
    assert sent.headers["X-OpenVMan-Vendor"] == "1"
    assert sent.headers["X-OpenVMan-Web-Search"] == "0"


def test_raw_contact_details_never_reach_the_database(client):
    _create(client)
    runtime = get_auth_runtime()
    with sqlite3.connect(runtime.database.path) as connection:
        dump = "\n".join(connection.iterdump())
    assert "user1@example.com" not in dump
    assert "0912000001" not in dump


def test_same_company_gets_date_and_running_number(client, brain):
    for n in (1, 2, 3):
        assert _create(client, n).status_code == 201
    day = datetime.now(timezone(timedelta(hours=8))).strftime("%m%d")
    assert [item["label"] for item in brain.projects.values()] == [
        "範例公司test", f"範例公司test_{day}_2", f"範例公司test_{day}_3",
    ]


def test_double_submit_makes_one_project(client, brain):
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: _create(client), range(4)))
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 201]
    assert len({r.json()["embed_key"] for r in responses}) == 1
    assert len(brain.projects) == 1


def test_same_company_at_the_same_moment_gets_distinct_names(client, brain):
    with ThreadPoolExecutor(5) as pool:
        responses = list(pool.map(lambda n: _create(client, n), range(1, 6)))
    assert [r.status_code for r in responses] == [201] * 5
    assert len({item["label"] for item in brain.projects.values()}) == 5


def test_same_person_resumes_and_partial_matches_are_refused(client):
    first = _create(client, 1)
    again = _create(client, 1, email="USER1@example.com", phone="+886-912-000-001")
    assert again.status_code == 200 and again.json()["resumed"] is True
    assert again.json()["embed_key"] == first.json()["embed_key"]
    assert _code(_create(client, 1, phone="0999999999")) == (409, "CONTACT_ALREADY_USED")
    assert _code(_create(client, 1, email="new@example.com")) == (409, "CONTACT_ALREADY_USED")
    _create(client, 2)
    crossed = _create(client, 1, phone="0912000002")
    assert _code(crossed) == (409, "CONTACT_ALREADY_USED")


@pytest.mark.parametrize("overrides", [
    {"email": "nope"}, {"phone": "abc"}, {"company": " "}, {"client_ip": "x"},
    {"extra": 1}, {"company": None},
])
def test_bad_input(client, brain, overrides):
    assert _code(_create(client, 1, **overrides)) == (400, "INVALID_INPUT")
    assert not brain.projects


def test_service_secret_is_required(client, brain):
    assert _code(_create(client, secret="wrong")) == (401, "SERVICE_UNAUTHORIZED")
    assert _code(client.post("/api/v1/trials", json={})) == (401, "SERVICE_UNAUTHORIZED")
    for _ in range(18):
        _create(client, secret="wrong")
    assert _code(_create(client, secret="wrong")) == (429, "RATE_LIMITED")
    assert not brain.projects


def test_create_limits(start):
    client = start(TRIAL_IP_HOURLY_LIMIT="2")
    _create(client, 1), _create(client, 2)
    limited = _create(client, 3)
    assert _code(limited) == (429, "RATE_LIMITED")
    assert int(limited.headers["Retry-After"]) > 0
    assert _create(client, 3, client_ip="203.0.113.6").status_code == 201


def test_daily_limit(start):
    client = start(TRIAL_DAILY_LIMIT="1")
    assert _create(client, 1).status_code == 201
    assert _code(_create(client, 2)) == (503, "TRIAL_CLOSED")
    assert _create(client, 1).status_code == 200


@pytest.mark.parametrize("missing", [
    {"TRIAL_ENABLED": "false"}, {"TRIAL_CONTACT_HASH_SECRET": "short"},
    {"TRIAL_DEFAULT_PROJECT_ID": ""}, {"TRIAL_ALLOWED_ORIGINS": "https://*.example.com"},
])
def test_half_configured_means_closed(start, missing):
    assert _code(_create(start(**missing))) == (503, "TRIAL_CLOSED")


def test_an_empty_service_secret_never_authenticates(start):
    client = start(TRIAL_SERVICE_SECRET="")
    assert _code(_create(client, secret="")) == (401, "SERVICE_UNAUTHORIZED")


@pytest.mark.parametrize("step", [
    ("POST", "projects"), ("GET", "personas/guardrails"), ("PUT", "knowledge/document"),
])
def test_failed_creation_takes_everything_back(client, brain, step):
    brain.fail = {step}
    assert _code(_create(client)) == (503, "TRIAL_UNAVAILABLE")
    assert not brain.projects
    runtime = get_auth_runtime()
    assert runtime.trials.list_all(service.now_utc()) == []
    assert runtime.embed_keys.list_all() == []
    brain.fail = set()
    assert _create(client).status_code == 201


def test_creation_that_fails_right_after_activation_can_be_retried(client, monkeypatch):
    trials = get_auth_runtime().trials.__class__
    real = trials.activate

    def activate_then_fail(self, *args):
        real(self, *args)
        raise TimeoutError("too late")

    monkeypatch.setattr(trials, "activate", activate_then_fail)
    assert _code(_create(client)) == (503, "TRIAL_UNAVAILABLE")
    monkeypatch.setattr(trials, "activate", real)
    again = _create(client)
    assert again.status_code == 201
    assert client.get("/api/v1/trial", headers=_key(again)).status_code == 200


def test_the_voice_stays_fixed_whatever_language_the_page_names(client, monkeypatch):
    import asyncio

    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.embed import embed_user_record
    from app.routes import tts

    monkeypatch.setenv("TTS_INDEXTTS_URL", "http://indextts.invalid")
    runtime = get_auth_runtime()
    runtime.resources.register(
        resource_type=ResourceType.CUSTOM_VOICE, resource_id="Kore", owner_user_id=None,
        visibility=ResourceVisibility.SYSTEM_PUBLIC, metadata={"provider": "gemini-tts"},
    )
    record = runtime.embed_keys.get(_key(_create(client))["X-Embed-Key"])
    current = CurrentAccount(
        user=embed_user_record(record), transport=AuthTransport.EMBED_KEY, embed_key=record,
    )
    get_tts_config.cache_clear()
    monkeypatch.setattr(tts, "_switch_voice", lambda *_, **__: ("indextts", "someone-else"))
    for language in ("", "zh", "en", "nan"):
        plan = asyncio.run(tts.plan_tts_voice(
            current, runtime, project_id=_DEFAULT, policy=None, is_root=False,
            requested_provider="", requested_voice="", language=language,
            language_routes=["nan"],
        ))
        assert (plan.provider, plan.voice) == ("gemini-tts", "Kore"), language


def test_a_project_that_cannot_be_removed_stays_on_the_cleanup_list(client, brain):
    brain.fail = {("PUT", "knowledge/document"), ("DELETE", "projects")}
    assert _create(client).status_code == 503
    listed = client.get("/api/v1/trial-projects", headers=_bearer("admin")).json()["trials"]
    assert [(t["state"], t["project_id"]) for t in listed] == [("cleanup", "proj-1")]
    brain.fail = set()
    # 聯絡方式已釋放，本人可以重填；殘留的專案由後台刪掉。
    assert _create(client).status_code == 201
    result = client.post(
        "/api/v1/trial-projects/delete", headers=_bearer("admin"),
        json={"trial_ids": [listed[0]["trial_id"]]},
    ).json()["results"]
    assert result[0]["result"] == "deleted"
    assert list(brain.projects) == ["proj-2"]


def test_cleanup_never_deletes_a_project_by_its_name(client, brain):
    brain.fail = {("POST", "projects")}
    brain.projects["proj-other"] = {"label": "範例公司test"}
    assert _create(client).status_code == 503
    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    brain.fail = set()
    _create(client)
    _sql("UPDATE trial_sessions SET state = 'creating', project_id = NULL, created_at = ?", old)
    listed = client.get("/api/v1/trial-projects", headers=_bearer("admin")).json()["trials"]
    client.post("/api/v1/trial-projects/delete", headers=_bearer("admin"), json={
        "trial_ids": [item["trial_id"] for item in listed],
    })
    assert "proj-other" in brain.projects


def test_a_creation_that_died_does_not_lock_the_visitor_out(client):
    _create(client)
    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    _sql("UPDATE trial_sessions SET state = 'creating', key_id = NULL, created_at = ?", old)
    assert _create(client).status_code == 201


# ── 上傳 ──────────────────────────────────────────────────

def test_upload_switches_the_same_key_to_the_visitors_project(client, brain):
    key = _key(_create(client))
    accepted = _upload(client, key)
    assert (accepted.status_code, accepted.json()) == (202, {"state": "processing"})
    body = _wait(client, key, "ready")
    assert body["upload"]["allowed"] is False
    assert body["upload"]["filename"] == "介紹.docx"
    assert "藍鯨 5521".encode() in brain.seen("POST", "knowledge/upload")[0].content
    _chat(client, key)
    assert brain.seen("POST", "chat")[-1].headers["X-OpenVMan-Project-ID"] == "proj-1"
    assert _code(_upload(client, key)) == (409, "ALREADY_UPLOADED")


def test_the_key_stays_on_the_company_project_until_indexing_is_done(client, brain):
    key = _key(_create(client))
    during: list = []

    def check() -> None:
        runtime = get_auth_runtime()
        during.append(runtime.embed_keys.get(key["X-Embed-Key"]).project_id)
        during.append(runtime.trials.by_key(key["X-Embed-Key"], service.now_utc()).state)

    brain.on_reindex = check
    _upload(client, key)
    _wait(client, key, "ready")
    assert during == [_DEFAULT, "processing"]


def test_simultaneous_uploads_only_take_one_slot(client):
    key = _key(_create(client))
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: _upload(client, key), range(4)))
    assert sorted(r.status_code for r in responses) == [202, 409, 409, 409]


@pytest.mark.parametrize(("name", "content", "expected"), [
    ("a.md", b"x" * (2 * 1024 * 1024 + 1), (413, "FILE_TOO_LARGE")),
    ("a.md", b"x" * (3 * 1024 * 1024), (413, "FILE_TOO_LARGE")),
    ("a.pdf", b"%PDF-1.7", (415, "UNSUPPORTED_FILE")),
    ("a.docx", b"MZ fake", (415, "UNSUPPORTED_FILE")),
    ("a.md", b"   ", (422, "NO_TEXT")),
])
def test_refused_files_do_not_use_up_the_upload(client, name, content, expected):
    key = _key(_create(client))
    assert _code(_upload(client, key, name, content)) == expected
    body = client.get("/api/v1/trial", headers=key).json()
    assert body["state"] == "default" and body["upload"]["allowed"] is True


def test_upload_needs_exactly_one_file(client):
    key = _key(_create(client))
    two = client.post("/api/v1/trial/document", headers=key, files=[
        ("file", ("a.md", b"text")), ("file", ("b.md", b"text")),
    ])
    assert _code(two) == (400, "INVALID_INPUT")
    none = client.post("/api/v1/trial/document", headers=key, data={"file": "text"})
    assert _code(none) == (400, "INVALID_INPUT")


def test_indexing_failure_can_be_retried_three_times(client, brain):
    key = _key(_create(client))
    brain.fail = {("POST", "knowledge/reindex")}
    for attempt in (1, 2, 3):
        assert _upload(client, key).status_code == 202
        body = _wait(client, key, "failed")
        assert body["upload"]["error_code"] == "PROCESSING_FAILED"
        assert body["upload"]["error"]
        assert body["upload"]["allowed"] is (attempt < 3)
    brain.fail = set()
    assert _code(_upload(client, key)) == (409, "UPLOAD_ATTEMPTS_EXCEEDED")
    assert _chat(client, key).status_code == 200
    assert brain.seen("POST", "chat")[-1].headers["X-OpenVMan-Project-ID"] == _DEFAULT


def test_retry_after_a_failure_succeeds(client, brain):
    key = _key(_create(client))
    brain.fail = {("POST", "knowledge/upload")}
    _upload(client, key)
    _wait(client, key, "failed")
    brain.fail = set()
    assert _upload(client, key, "note.md", "# 重傳\n內容".encode()).status_code == 202
    assert _wait(client, key, "ready")["upload"]["filename"] == "note.md"


def test_an_upload_whose_process_died_becomes_retryable(client):
    created = _create(client)
    key = _key(created)
    trials = get_auth_runtime().trials
    past = service.now_utc() - timedelta(minutes=2)
    token = trials.begin_upload(
        created.json()["trial_id"], filename="a.md", now=past, max_attempts=3,
    )
    body = client.get("/api/v1/trial", headers=key).json()
    assert body["state"] == "failed" and body["upload"]["allowed"] is True
    # 當掉的那次後來又醒過來，也不能把結果寫進去。
    assert trials.finish_upload(created.json()["trial_id"], token) is False


def test_an_upload_that_lost_its_lease_never_writes(client, brain, monkeypatch):
    # 舊的上傳停頓太久、名額已退還：醒來後不能再把舊文件寫進專案。
    monkeypatch.setattr(service, "UPLOAD_LEASE", timedelta(seconds=0.4))
    key = _key(_create(client))
    trials = get_auth_runtime().trials
    monkeypatch.setattr(trials.__class__, "start_indexing", lambda *_, **__: False)
    assert _upload(client, key).status_code == 202
    # 直接寫成「名額已退還」：只改租約時間的話，背景續約可能剛好先把它延回來。
    _sql(
        "UPDATE trial_sessions SET state = 'failed', upload_token = NULL, "
        "upload_lease_until = NULL, upload_error = 'PROCESSING_FAILED'"
    )
    assert _wait(client, key, "failed")["upload"]["allowed"] is True
    deadline = time.monotonic() + 5
    while service._running and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not service._running
    assert not brain.seen("POST", "knowledge/upload")


def test_deleting_on_the_project_page_wins_over_a_late_upload(client, brain):
    key = _key(_create(client))
    trials = get_auth_runtime().trials
    late: list = []
    real = trials.begin_upload

    def delete_first(*args, **kwargs):
        late.append(client.request(
            "DELETE", "/api/v1/projects", headers=_bearer("ai360"),
            json={"project_id": "proj-1"},
        ).status_code)
        return real(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(trials.__class__, "begin_upload", lambda _self, *a, **k: delete_first(*a, **k))
        answer = _upload(client, key)
    assert late == [200]
    assert _code(answer) == (410, "TRIAL_EXPIRED")
    assert not brain.seen("POST", "knowledge/upload")


def test_indexing_places_are_shared(client):
    trials = get_auth_runtime().trials
    now = service.now_utc()
    tokens = {}
    for n in (1, 2, 3):
        trial_id = _create(client, n).json()["trial_id"]
        tokens[trial_id] = trials.begin_upload(trial_id, filename="a.md", now=now, max_attempts=3)
    taken = [trials.start_indexing(i, t, limit=2, now=now) for i, t in tokens.items()]
    assert taken == [True, True, False]


# ── 金鑰的界線 ─────────────────────────────────────────────

def test_expiry_stops_everything(client):
    key = _key(_create(client))
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    _sql("UPDATE embed_keys SET expires_at = ?", past)
    _sql("UPDATE trial_sessions SET expires_at = ?", past)
    assert _code(client.get("/api/v1/trial", headers=key)) == (410, "TRIAL_EXPIRED")
    assert _code(_upload(client, key)) == (410, "TRIAL_EXPIRED")
    # SDK 只認得 401／403 是金鑰問題。
    assert _chat(client, key).status_code == 401
    assert _code(_create(client)) == (410, "TRIAL_EXPIRED")


def test_origin_and_unknown_keys(client):
    key = _key(_create(client))
    other = {**key, "Origin": "https://evil.example"}
    refused = client.get("/api/v1/trial", headers=other)
    assert _code(refused) == (403, "ORIGIN_NOT_ALLOWED")
    assert "access-control-allow-origin" not in refused.headers
    assert _code(client.get(
        "/api/v1/trial", headers={**key, "X-Embed-Key": "ovk_nope"},
    )) == (401, "INVALID_KEY")
    assert _code(client.get("/api/v1/trial")) == (401, "INVALID_KEY")
    ok = client.get("/api/v1/trial", headers=key)
    assert ok.headers["access-control-allow-origin"] == _SITE


def test_preflight_covers_the_upload_route(client):
    _create(client)
    answer = client.options("/api/v1/trial/document", headers={
        "Origin": _SITE, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-embed-key",
    })
    assert answer.status_code == 204
    assert answer.headers["access-control-allow-origin"] == _SITE


def test_preflight_still_works_after_every_key_expired(client):
    key = _key(_create(client))
    _sql("UPDATE embed_keys SET expires_at = '2000-01-01T00:00:00+00:00'")
    answer = client.options("/api/v1/trial", headers={
        "Origin": _SITE, "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "x-embed-key",
    })
    assert answer.status_code == 204
    expired = client.get("/api/v1/trial", headers=key)
    assert expired.headers["access-control-allow-origin"] == _SITE


def test_trial_keys_cannot_be_changed_on_the_embed_key_page(client):
    path = "/api/v1/embed-keys/" + _key(_create(client))["X-Embed-Key"]
    patch = client.patch(path, headers=_bearer("ai360"), json={"daily_request_quota": 99999})
    assert patch.status_code == 404
    assert client.delete(path, headers=_bearer("ai360")).status_code == 404


def test_one_visitor_cannot_name_another_project(client):
    first, second = _key(_create(client, 1)), _key(_create(client, 2))
    _upload(client, first)
    _wait(client, first, "ready")
    assert _chat(client, second, project_id="proj-1").status_code == 403
    assert _chat(client, first, project_id=_DEFAULT).status_code == 403
    assert client.get(
        "/api/v1/personas/greeting?project_id=proj-1", headers=second,
    ).status_code == 403


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/v1/knowledge/base/documents"), ("GET", "/api/v1/sessions"),
    ("GET", "/api/v1/chat/history"), ("GET", "/api/v1/trial-projects"),
    ("POST", "/api/v1/trial-projects/delete"), ("DELETE", "/api/v1/projects"),
])
def test_a_trial_key_reaches_nothing_else(client, method, path):
    assert client.request(method, path, headers=_key(_create(client))).status_code == 403


def test_the_configured_character_loads_before_and_after_the_switch(start, tmp_path):
    from app.routes import public_characters, static_assets

    for name in ("local_04", "local_05"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "meta.json").write_text('{"label": "x"}')
        (folder / "01.webm").write_bytes(b"video")
        (folder / "combined_data.json.gz").write_bytes(b"data")
    client = start(AVATAR_ASSETS_DIR=str(tmp_path))
    public_characters.reset_store()
    # 正式站的人物是某個專案專屬，不是全域公開。
    for name in ("local_04", "local_05"):
        get_auth_runtime().resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER, resource_id=name, owner_user_id=None,
            visibility=ResourceVisibility.PROJECT, owner_project_id=_DEFAULT + "-other",
        )
    app = FastAPI()
    app.add_middleware(FailClosedAuthMiddleware)
    app.include_router(public_characters.router)
    app.include_router(static_assets.router)
    assets = TestClient(app)
    key = _key(_create(client))

    def loads() -> list[int]:
        return [
            assets.get(f"/static/characters/{name}/01.webm", headers=key).status_code
            for name in ("local_04", "local_05")
        ]

    assert loads() == [200, 403]
    _upload(client, key)
    _wait(client, key, "ready")
    assert loads() == [200, 403]
    listed = assets.get("/api/v1/characters", headers=key).json()["characters"]
    assert [item["char_id"] for item in listed] == ["local_04"]
    public_characters.reset_store()


def test_ordinary_embed_keys_cannot_use_trial_routes(client, brain):
    record = get_auth_runtime().embed_keys.create(
        label="", project_id=_DEFAULT, allowed_origins=[_SITE],
    )
    key = {"X-Embed-Key": record.key_id, "Origin": _SITE}
    assert _code(client.get("/api/v1/trial", headers=key)) == (403, "NOT_A_TRIAL")
    # 一般金鑰不受試用的字數限制，也不套廠商模式。
    assert _chat(client, key, "長" * 501).status_code == 200
    assert "X-OpenVMan-Vendor" not in brain.seen("POST", "chat")[-1].headers


def test_message_limits(client, brain):
    key = _key(_create(client))
    assert _chat(client, key, "長" * 500).status_code == 200
    before = len(brain.requests)
    assert _code(_chat(client, key, "長" * 501)) == (400, "MESSAGE_TOO_LONG")
    assert _code(_chat(client, key, persona_id="y" * 20_000)) == (400, "MESSAGE_TOO_LONG")
    assert _code(_chat(client, key, {"content": "長" * 600})) == (400, "INVALID_INPUT")
    assert len(brain.requests) == before


def _sent_chat(brain) -> dict:
    return json.loads(brain.seen("POST", "chat")[-1].content)


def test_only_known_chat_fields_reach_brain(client, brain):
    key = _key(_create(client))
    _chat(
        client, key, "你好", mode="deep", decision_debug=True, persona_id="default",
        language="zh", metadata={"original_user_message": "長" * 4000},
        turn_id="t", turn_revision=1,
    )
    assert set(_sent_chat(brain)) == {
        "message", "session_id", "project_id", "persona_id", "language",
    }


def test_visitors_cannot_open_each_others_conversation(client, brain):
    first, second = _key(_create(client, 1)), _key(_create(client, 2))
    _chat(client, first, session_id="shared")
    mine = _sent_chat(brain)["session_id"]
    _chat(client, first, session_id=mine)
    assert _sent_chat(brain)["session_id"] == mine
    for attempt in ("shared", mine):
        _chat(client, second, session_id=attempt)
        assert _sent_chat(brain)["session_id"] != mine
    _chat(client, first)
    assert _sent_chat(brain)["session_id"].startswith(mine.removesuffix("shared"))
    assert _code(_chat(client, first, session_id="x" * 64)) == (400, "INVALID_INPUT")


def test_status_polling_does_not_spend_the_chat_quota(start):
    client = start(TRIAL_RATE_LIMIT_PER_MINUTE="2")
    key = _key(_create(client))
    for _ in range(10):
        assert client.get("/api/v1/trial", headers=key).status_code == 200
    assert [_chat(client, key).status_code for _ in range(3)] == [200, 200, 429]


def test_status_polling_has_its_own_limit(client):
    key = _key(_create(client))
    codes = [client.get("/api/v1/trial", headers=key).status_code for _ in range(61)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}


# ── 後台 ──────────────────────────────────────────────────

def test_switching_trials_off_stops_issued_keys_at_once(client):
    key = _key(_create(client))
    off = client.put(
        "/api/v1/trial-projects/settings", headers=_bearer("admin"), json={"open": False},
    )
    assert off.json() == {"open": False}
    assert _code(_chat(client, key)) == (503, "TRIAL_CLOSED")
    assert _code(client.get("/api/v1/trial", headers=key)) == (503, "TRIAL_CLOSED")
    assert _code(_create(client, 2)) == (503, "TRIAL_CLOSED")
    client.put("/api/v1/trial-projects/settings", headers=_bearer("admin"), json={"open": True})
    assert _chat(client, key).status_code == 200


def test_batch_delete_removes_project_and_key_but_remembers_the_person(client, brain):
    created = _create(client)
    key = _key(created)
    _upload(client, key)
    _wait(client, key, "ready")
    deleted = client.post("/api/v1/trial-projects/delete", headers=_bearer("admin"), json={
        "trial_ids": [created.json()["trial_id"], "trl_missing"],
    }).json()["results"]
    assert [item["result"] for item in deleted] == ["deleted", "not_found"]
    assert not brain.projects
    runtime = get_auth_runtime()
    assert runtime.resources.get(ResourceType.PROJECT, "proj-1") is None
    assert _chat(client, key).status_code == 401
    assert _code(client.get("/api/v1/trial", headers=key)) == (401, "INVALID_KEY")
    assert _code(_create(client)) == (410, "TRIAL_EXPIRED")
    assert client.get("/api/v1/trial-projects", headers=_bearer("admin")).json()["trials"] == []
    with sqlite3.connect(runtime.database.path) as connection:
        assert connection.execute("SELECT company FROM trial_sessions").fetchone() == (None,)


def test_failed_delete_keeps_the_trial_listed_and_the_key_off(client, brain):
    created = _create(client)
    brain.fail = {("DELETE", "projects")}
    payload = {"trial_ids": [created.json()["trial_id"]]}
    url = "/api/v1/trial-projects/delete"
    first = client.post(url, headers=_bearer("admin"), json=payload).json()["results"]
    assert first[0]["result"] == "failed"
    assert _chat(client, _key(created)).status_code == 401
    brain.fail = set()
    again = client.post(url, headers=_bearer("admin"), json=payload).json()["results"]
    assert again[0]["result"] == "deleted"


def test_a_trial_being_processed_cannot_be_deleted(client):
    created = _create(client)
    get_auth_runtime().trials.begin_upload(
        created.json()["trial_id"], filename="a.md", now=service.now_utc(), max_attempts=3,
    )
    busy = client.post("/api/v1/trial-projects/delete", headers=_bearer("admin"), json={
        "trial_ids": [created.json()["trial_id"]],
    }).json()["results"]
    assert busy[0]["result"] == "busy"
    single = client.request(
        "DELETE", "/api/v1/projects", headers=_bearer("ai360"), json={"project_id": "proj-1"},
    )
    assert single.status_code == 409


def test_deleting_on_the_project_page_also_ends_the_trial(client):
    key = _key(_create(client))
    _upload(client, key)
    _wait(client, key, "ready")
    removed = client.request(
        "DELETE", "/api/v1/projects", headers=_bearer("ai360"), json={"project_id": "proj-1"},
    )
    assert removed.status_code == 200
    assert _chat(client, key).status_code == 401


def test_lists_mark_trial_projects_and_hide_trial_keys(client, brain):
    _create(client)
    brain.projects[_DEFAULT] = {"label": "公司介紹"}
    projects = client.get("/api/v1/projects", headers=_bearer("ai360")).json()["projects"]
    assert {p["project_id"]: p.get("trial") for p in projects} == {_DEFAULT: None, "proj-1": True}
    keys = client.get("/api/v1/embed-keys", headers=_bearer("ai360")).json()["embed_keys"]
    assert keys == []


def test_admin_routes_need_an_administrator(client):
    assert client.get("/api/v1/trial-projects").status_code == 401
    assert client.get("/api/v1/trial-projects", headers=_bearer("member")).status_code == 403
    secret = {"Authorization": f"Bearer {_SECRET}"}
    assert client.get("/api/v1/trial-projects", headers=secret).status_code == 401
