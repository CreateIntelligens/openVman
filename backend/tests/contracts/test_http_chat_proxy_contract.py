"""The public /api/v1/chat routes, as clients see them through the backend proxy.

Brain's own contract tests stop at /brain/chat. The backend adds ``tts_text`` and
forwards SSE, so these tests run the real backend app against a stub Brain that
answers with schema-valid bodies, and validate what the client receives.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

from app.http_client import SharedAsyncClient
from tests.api.test_brain_proxy_wire import _Server
from tests.api.test_main import _authenticated_client, _load_main, _make_test_config

pytestmark = pytest.mark.requires_repo_root

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
SCHEMAS = CONTRACTS / "schemas" / "http" / "v1"
_PROJECT = "project-a"

_BRAIN_REPLY = {
    "status": "ok",
    "reply": "營業時間是週一到週五 9 點到 18 點。",
    "session_id": "session-1",
    "persona_id": "default",
    "answer_source": "knowledge",
    "knowledge_searched": True,
    "no_answer": False,
    "pii_pending": False,
    "history": [],
}
_SENTENCE = {"index": 0, "text": "營業時間是週一到週五。"}


def _schema(filename: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / filename).read_text(encoding="utf-8"))


def _validator():
    spec = spec_from_file_location("http_schema", CONTRACTS / "scripts" / "http_schema.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.validate


class _StubBrain:
    """Answers /brain/chat with JSON and /brain/chat/stream with SSE."""

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        while (await receive()).get("more_body"):
            pass
        if scope["path"].endswith("/chat/stream"):
            body = (
                f"event: sentence\ndata: {json.dumps(_SENTENCE, ensure_ascii=False)}\n\n"
                f"event: done\ndata: {json.dumps(_BRAIN_REPLY, ensure_ascii=False)}\n\n"
            ).encode()
            content_type = b"text/event-stream"
        else:
            body = json.dumps(_BRAIN_REPLY, ensure_ascii=False).encode()
            content_type = b"application/json"
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", content_type)],
        })
        await send({"type": "http.response.body", "body": body})


@pytest.fixture()
def post(monkeypatch) -> Iterator[Any]:
    from app.auth.models import ResourceType, ResourceVisibility
    from app.auth.runtime import get_auth_runtime
    import app.brain_proxy as brain_proxy

    module, _ = _load_main(monkeypatch)
    _, admin_token = _authenticated_client(module)
    runtime = get_auth_runtime()
    admin = runtime.users.get_by_username("test-admin")
    runtime.resources.register(
        resource_type=ResourceType.PROJECT, resource_id=_PROJECT,
        owner_user_id=admin.id, visibility=ResourceVisibility.PRIVATE,
    )
    with _Server(_StubBrain()) as brain_server:
        brain_url = f"http://127.0.0.1:{brain_server.port}"
        monkeypatch.setattr(
            brain_proxy, "get_tts_config",
            lambda: _make_test_config(
                brain_url=brain_url,
                resolved_brain_chat_url=brain_url,
                brain_proxy_max_body_bytes=1024 * 1024,
            ),
        )
        monkeypatch.setattr(brain_proxy, "_http", SharedAsyncClient())
        with _Server(module.app) as backend:

            def send(path: str) -> tuple[int, str, str]:
                connection = http.client.HTTPConnection("127.0.0.1", backend.port, timeout=10)
                request = {"message": "營業時間？", "session_id": "session-1", "project_id": _PROJECT}
                connection.request(
                    "POST", path, body=json.dumps(request),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {admin_token}",
                    },
                )
                response = connection.getresponse()
                result = (
                    response.status,
                    response.getheader("content-type") or "",
                    response.read().decode("utf-8"),
                )
                connection.close()
                return result

            yield send


def _events(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def test_chat_reply_through_the_proxy_matches_the_contract(post) -> None:
    status, content_type, body = post("/api/v1/chat")
    assert status == 200, body
    assert content_type.startswith("application/json")
    reply = json.loads(body)
    _validator()(reply, _schema("chat-response.schema.json"))
    # The proxy is what adds the spoken form; a renamed field would still pass
    # the open schema, so check it by name.
    assert reply["tts_text"]


def test_chat_stream_through_the_proxy_matches_the_contract(post) -> None:
    status, content_type, body = post("/api/v1/chat/stream")
    assert status == 200, body
    assert content_type.startswith("text/event-stream")
    events = _events(body)
    assert [name for name, _ in events] == ["sentence", "done"]
    validate = _validator()
    sse = json.loads((SCHEMAS / "manifest.json").read_text(encoding="utf-8"))[
        "endpoints"]["chat_stream"]["sse_events"]
    for name, data in events:
        validate(data, _schema(sse[name]))
        assert data["tts_text"], name
