"""Validate the public chat wire format against Brain's real HTTP handlers."""

import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from core import chat_service
from core.pipeline import RouteDecision
from infra.project_context import resolve_project_context
from memory import memory
from memory.session_store import SessionStore
from memory.language_detect import LANGUAGES
from protocol.schemas import LOCKABLE_LANGUAGES, ChatRequest
from routes import chat as chat_routes

CONTRACTS = Path(__file__).resolve().parents[4] / "contracts"
SCHEMA_ROOT = CONTRACTS / "schemas" / "http" / "v1"
IMAGE = {"image_id": "pump.jpg", "url": "https://example.com/catalogue"}


def _http_schema():
    spec = spec_from_file_location(
        "http_schema", CONTRACTS / "scripts" / "http_schema.py"
    )
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def contracts():
    validator = _http_schema()
    endpoints = json.loads(
        (SCHEMA_ROOT / "manifest.json").read_text(encoding="utf-8")
    )["endpoints"]
    return validator.validate, endpoints


def _schema(filename):
    return json.loads((SCHEMA_ROOT / filename).read_text(encoding="utf-8"))


@pytest_asyncio.fixture
async def chat_client(tmp_path, monkeypatch):
    store = SessionStore(str(tmp_path / "sessions.db"))
    root = resolve_project_context("default").workspace_root
    root.mkdir(parents=True, exist_ok=True)
    (root / ".kb_settings.json").write_text(json.dumps({
        "memory_enabled": False,
        "contact_image_id": "0f1e2d3c-4b5a-4968-8776-655443322110.png",
        "catalog_url": "https://example.com/old-catalog",
    }))
    monkeypatch.setattr(memory, "get_session_store", lambda _: store)
    monkeypatch.setattr(
        "memory.session_store.refine_language_in_background", lambda *args: None
    )
    monkeypatch.setattr(chat_service, "_scan_user_pii", lambda *args: None)
    monkeypatch.setattr(
        chat_service, "_patch_message_pii_metadata", lambda *args: None
    )
    monkeypatch.setattr(
        chat_routes, "record_generation_failure", lambda *args: None
    )
    monkeypatch.setenv("CHAT_REFERENCE_MEDIA_DECISION_ENABLED", "false")

    # Keep the response builder, session writes, staging, and vendor projection
    # real while bypassing prompt preparation and external model calls.
    def prepare(request, payload):
        store.get_or_create_session(payload.session_id, payload.persona_id)
        return chat_service.GenerationContext(
            trace_id="trace-1",
            persona_id=payload.persona_id,
            project_id=payload.project_id,
            session_id=payload.session_id,
            route=RouteDecision("direct", True, True),
            user_message=payload.message,
            request_context={"metadata": payload.metadata},
            prompt_messages=[],
            prior_messages=store.list_messages(payload.session_id),
        )

    monkeypatch.setattr(chat_routes, "_prepare_chat_context", prepare)
    app = FastAPI()
    app.include_router(chat_routes.router)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={
            "X-Internal-Token": "test-internal-token",
            "X-Principal-Id": "user-1",
        },
    ) as client:
        yield client, store


def _events(body):
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        yield fields["event"], json.loads(fields["data"])


def test_chat_request_fields_match_model(contracts):
    _, endpoints = contracts
    schema = _schema(endpoints["chat"]["request"])
    assert schema == _schema(endpoints["chat_stream"]["request"])
    assert set(schema["properties"]) == set(ChatRequest.model_fields)
    assert set(schema["required"]) == {
        name for name, field in ChatRequest.model_fields.items() if field.is_required()
    }
    assert schema["additionalProperties"] == (
        ChatRequest.model_config.get("extra") != "forbid"
    )


# 這兩個欄位的允許值由 field_validator 檢查，Pydantic 的 JSON Schema 看不到。
_VALIDATED_ENUMS = {"preferred_language": LANGUAGES, "language": LOCKABLE_LANGUAGES}


def test_chat_request_field_shapes_match_model(contracts):
    _, endpoints = contracts
    wire_shape = _http_schema().wire_shape
    contract = _schema(endpoints["chat"]["request"])["properties"]
    model = ChatRequest.model_json_schema()
    assert "$defs" not in model, "nested models need $ref resolution here"
    for name, field in model["properties"].items():
        declared = dict(contract[name])
        if name in _VALIDATED_ENUMS:
            assert set(declared.pop("enum")) - {None} == set(_VALIDATED_ENUMS[name]), name
        assert wire_shape(declared) == wire_shape(field), name
        assert declared.get("default") == field.get("default"), name


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["chat", "chat_stream"])
async def test_invalid_chat_request_returns_http_detail(
    contracts, chat_client, endpoint
):
    validate, endpoints = contracts
    client, _ = chat_client
    contract = endpoints[endpoint]
    path = "/brain" + contract["path"].removeprefix("/api/v1")
    response = await client.post(path, json={})
    assert response.status_code == 422
    validate(response.json(), _schema(contract["error_response"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor", [False, True], ids=["ordinary", "vendor"])
@pytest.mark.parametrize(
    "scenario", ["answer", "no_answer", "media", "qa", "staged_turn", "generation_error"]
)
async def test_http_chat_contract(
    contracts, chat_client, monkeypatch, vendor, scenario
):
    validate, endpoints = contracts
    client, store = chat_client
    request = {"message": "請介紹這款泵浦。", "project_id": "default"}
    reply = "這款使用沉水馬達。可參考型錄。"
    tool_steps = []
    expected = {"status": "ok", "no_answer": False, "answer_source": "none"}
    if scenario == "no_answer":
        reply = "資料中沒有提到。"
        tool_steps = [{"name": "search_knowledge", "result": {"citations": []}}]
        expected["no_answer"] = True
    elif scenario in ("media", "qa"):
        tool_steps = [
            {
                "name": "search_knowledge",
                "result": {"citations": [{"uri": "pump.md", **IMAGE}]},
            }
        ]
        monkeypatch.setattr(chat_service, "qa_image_kind", lambda *args: "image")
        expected.update(IMAGE, image_kind="image", answer_source="knowledge")
        if scenario == "qa":
            monkeypatch.setattr(
                "knowledge.doc_meta.load_doc_meta",
                lambda _: {"pump.md": {"source_type": "qa"}},
            )
            expected["answer_source"] = "qa"
    elif scenario == "staged_turn":
        request.update(turn_id="turn-1", turn_revision=1)
        expected.update(turn_id="turn-1", turn_revision=1, requires_accept=True)

    def generate(context, text_listener=None):
        if text_listener is not None:
            text_listener.attempt_started()
            text_listener.text_delta(reply)
        if scenario == "generation_error":
            raise RuntimeError("all generation providers failed")
        return SimpleNamespace(reply=reply, tool_steps=tool_steps)

    monkeypatch.setattr(chat_routes, "execute_generation", generate)
    headers = {"X-OpenVMan-Vendor": "1"} if vendor else {}
    chat_request = {**request, "session_id": "chat"}
    stream_request = {**request, "session_id": "stream"}
    validate(chat_request, _schema(endpoints["chat"]["request"]))
    validate(stream_request, _schema(endpoints["chat_stream"]["request"]))
    plain = await client.post("/brain/chat", json=chat_request, headers=headers)
    stream = await client.post(
        "/brain/chat/stream", json=stream_request, headers=headers
    )

    assert stream.status_code == 200
    assert stream.headers["content-type"].split(";")[0] == "text/event-stream"
    frames = list(_events(stream.text))
    assert frames
    event_schemas = endpoints["chat_stream"]["sse_events"]
    for name, data in frames:
        validate(data, _schema(event_schemas[name]))
    assert [name for name, _ in frames[:-1]] == ["sentence"] * (len(frames) - 1)
    terminal, data = frames[-1]
    if scenario == "generation_error":
        assert terminal == "error"
        assert data["status"] == plain.status_code == 502
        assert isinstance(data["detail"], str if vendor else dict)
        if not vendor:
            assert data["detail"]["error_code"] == "LLM_OVERLOAD"
        validate(plain.json(), _schema(endpoints["chat"]["error_response"]))
        return

    assert terminal == "done"
    assert "".join(sentence["text"] for _, sentence in frames[:-1]) == reply
    assert plain.status_code == 200
    plain_body = plain.json()
    validate(plain_body, _schema(endpoints["chat"]["response"]))
    expected.update(reply=reply, knowledge_searched=bool(tool_steps))
    for body, session_id in ((plain_body, "chat"), (data, "stream")):
        retired = {"contact_image_id", "contact_image_kind", "catalog_url"}
        assert retired.isdisjoint(body)
        if scenario == "no_answer":
            assert {"image_id", "image_kind", "url"}.isdisjoint(body)
        assert body["session_id"] == session_id
        assert {key: body[key] for key in expected} == expected
        assert ("trace_id" in body) == (not vendor)
        if scenario == "staged_turn":
            assert not store.list_messages(session_id)
