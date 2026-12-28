"""Live trial responses and the registered request models match the published contract."""

from __future__ import annotations

import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from app.trial import routes
from app.trial.errors import _ERRORS
from app.trial.routes import CreateTrialRequest, TrialContactRequest
from tests.trial.test_trial import (  # noqa: F401 - fixtures
    _SECRET,
    _create,
    _key,
    _upload,
    _wait,
    brain,
    client,
    configure,
    start,
)

pytestmark = pytest.mark.requires_repo_root

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
SCHEMAS = CONTRACTS / "schemas" / "http" / "v1"


def _schema(name: str) -> dict:
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def _tools():
    spec = spec_from_file_location("http_schema", CONTRACTS / "scripts" / "http_schema.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_responses_follow_the_contract(client, brain):  # noqa: F811
    validate = _tools().validate
    created = _create(client)
    validate(created.json(), _schema("trial-create-response"))
    key = _key(created)
    brain.fail = {("POST", "knowledge/reindex")}
    # CI 沒裝轉 Word 的套件；契約只看回應格式，用 .md 就夠。
    accepted = _upload(client, key, "note.md", "# 標題\n內容".encode())
    validate(accepted.json(), _schema("trial-document-response"))
    validate(_wait(client, key, "failed"), _schema("trial-status-response"))
    validate(_upload(client, key, "a.pdf", b"x").json(), _schema("trial-error"))


def test_speech_follows_the_contract(client, brain, monkeypatch):  # noqa: F811
    # CI 沒有 ffmpeg 與辨識引擎；契約只看回應格式。
    async def clip(*_args, **_kwargs):
        return Path("speech.wav"), 1.0

    async def heard(*_args, **_kwargs):
        return {"text": "你好", "provider": "breeze", "elapsed_seconds": 0.1}

    monkeypatch.setattr(routes, "write_clip", clip)
    monkeypatch.setattr(routes, "transcribe_routed", heard)
    key = _key(_create(client))
    answer = client.post("/api/v1/trial/speech", headers=key, files={"file": ("a.webm", b"x")})
    assert answer.status_code == 200
    _tools().validate(answer.json(), _schema("trial-speech-response"))
    refused = client.post("/api/v1/trial/speech", headers=key)
    assert refused.status_code == 400
    _tools().validate(refused.json(), _schema("trial-error"))


def test_contact_follows_the_contract(client):  # noqa: F811
    headers = {"Authorization": f"Bearer {_SECRET}"}
    code = _create(client, name="王小明").json()["contact_code"]
    for value in (code, "wrong"):
        answer = client.post("/api/v1/trials/contact", headers=headers, json={"code": value})
        assert (answer.json()["contact"] is None) is (value == "wrong")
        _tools().validate(answer.json(), _schema("trial-contact-response"))
    refused = client.post("/api/v1/trials/contact", json={"code": code})
    _tools().validate(refused.json(), _schema("trial-error"))


@pytest.mark.parametrize(("name", "request_model"), [
    ("trial-create-request", CreateTrialRequest),
    ("trial-contact-request", TrialContactRequest),
])
def test_requests_match_the_models(name, request_model):
    tools = _tools()
    contract, model = _schema(name), request_model.model_json_schema()
    assert contract["required"] == model["required"]
    assert contract["additionalProperties"] is model["additionalProperties"] is False
    for prop, field in model["properties"].items():
        assert tools.wire_shape(contract["properties"][prop]) == tools.wire_shape(field), prop


def test_every_error_code_is_documented():
    described = _schema("trial-error")["properties"]["code"]["description"]
    # 對話端點才會回的代碼寫在串接文件，不屬於試用端點。
    assert [c for c in _ERRORS if c not in described] == ["MESSAGE_TOO_LONG"]
