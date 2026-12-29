"""Contract checks against the registered FastAPI speech and transcription routes."""

import json
from contextlib import asynccontextmanager
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.auth.dependencies import (
    AuthTransport,
    CurrentAccount,
    get_current_account,
)
from app.auth.models import ROOT_USERNAME
from app.auth.runtime import get_auth_runtime
from app.gateway import ingestion_audio
from app.routes import asr, speech_api, tts

pytestmark = pytest.mark.requires_repo_root

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
SCHEMAS = CONTRACTS / "schemas" / "http" / "v1"


def _read_schema(filename):
    return json.loads((SCHEMAS / filename).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def endpoints():
    return _read_schema("manifest.json")["endpoints"]


def _http_schema_module():
    spec = spec_from_file_location(
        "http_schema", CONTRACTS / "scripts" / "http_schema.py",
    )
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HTTP_SCHEMA = _http_schema_module()
_wire_shape = _HTTP_SCHEMA.wire_shape


@pytest.fixture(scope="module")
def validate():
    return _HTTP_SCHEMA.validate


@pytest.fixture
def app():
    app = FastAPI()
    app.include_router(asr.router)
    app.include_router(tts.router)
    app.include_router(speech_api.router)
    return app


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("asr_transcribe", "multipart/form-data"),
        ("tts_stream", "application/json"),
        ("audio_speech", "application/json"),
        ("speech_transcriptions", "multipart/form-data"),
        ("speech_synthesis", "application/json"),
    ],
)
def test_request_schema_matches_registered_route(app, endpoints, name, content_type):
    endpoint = endpoints[name]
    contract = _read_schema(endpoint["request"])
    openapi = app.openapi()
    operation = openapi["paths"][endpoint["path"]][endpoint["method"].lower()]
    content = operation["requestBody"]["content"]
    assert set(content) == {content_type}
    reference = content[content_type]["schema"]["$ref"]
    model = openapi["components"]["schemas"][reference.rsplit("/", 1)[-1]]

    assert contract["type"] == model["type"] == "object"
    assert set(contract["properties"]) == set(model["properties"])
    assert set(contract.get("required", [])) == set(model.get("required", []))
    assert contract["additionalProperties"] == model.get("additionalProperties", True)
    if content_type == "multipart/form-data":
        assert contract["x-encoding"] == content_type
    for field_name, field in model["properties"].items():
        declared = contract["properties"][field_name]
        assert _wire_shape(declared) == _wire_shape(field), field_name
        assert declared.get("default") == field.get("default"), field_name


@pytest_asyncio.fixture
async def asr_client(app):
    root = get_auth_runtime().users.create_root(
        username=ROOT_USERNAME, password_hash="unused",
    )
    account = CurrentAccount(user=root, transport=AuthTransport.API_KEY)

    async def current_account():
        return account

    app.dependency_overrides[get_current_account] = current_account
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "routes", "language", "language_check", "reasons"),
    [
        ("辨識結果", ["zh"], None, None, []),
        (
            "\ufffd亂碼", ["zh", "nan"], "nan", {"result": "nan", "ms": 7},
            ["replacement_char"],
        ),
    ],
    ids=["clean-transcript", "suspect-transcript"],
)
async def test_asr_transcribe_response(
    asr_client, endpoints, validate, monkeypatch, text, routes, language,
    language_check, reasons,
):
    audio = b"stub audio clip"

    async def effective_routes(_account, _project_id, requested):
        assert requested == routes
        return routes

    async def glossary(*_args):
        return "詞表"

    async def detect_taiwanese(*_args, **_kwargs):
        return asr.language_routes_mod.LanguageCheck("nan", "nan", 7)

    async def transcribe(path, *_args, **_kwargs):
        assert Path(path).read_bytes() == audio
        return SimpleNamespace(content=text, provider="breeze")

    async def no_usage(*_args, **_kwargs):
        pass

    monkeypatch.setattr(asr.language_routes_mod, "effective_routes", effective_routes)
    monkeypatch.setattr(asr.language_routes_mod, "detect_taiwanese", detect_taiwanese)
    monkeypatch.setattr(asr.asr_glossary_mod, "project_asr_prompt", glossary)
    monkeypatch.setattr(asr, "_check_asr_clip", lambda *_args: 0.25)
    monkeypatch.setattr(asr, "_record_transcription_usage", no_usage)
    monkeypatch.setattr(ingestion_audio, "transcribe", transcribe)

    endpoint = endpoints["asr_transcribe"]
    response = await asr_client.post(
        endpoint["path"],
        files={"file": ("clip.wav", audio, "audio/wav")},
        data={"language_routes": ",".join(routes)},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    validate(body, _read_schema(endpoint["response"]))
    assert body["text"] == ("" if reasons else text)
    assert body["language"] == language
    assert body["language_check"] == language_check
    assert body["suspect"] is bool(reasons)
    assert body["suspect_reasons"] == reasons


@pytest.mark.asyncio
@pytest.mark.parametrize("include_file", [False, True])
async def test_asr_error_detail(asr_client, endpoints, validate, include_file):
    endpoint = endpoints["asr_transcribe"]
    files = {"file": ("clip.wav", b"stub", "audio/wav")} if include_file else None
    response = await asr_client.post(
        endpoint["path"], files=files, data={"provider": "invalid-provider"},
    )
    assert response.status_code == 422, response.text
    body = response.json()
    validate(body, _read_schema(endpoint["error_response"]))
    if include_file:
        assert body["detail"] == "Invalid batch ASR provider"
    else:
        assert body["detail"][0]["loc"] == ["body", "file"]


@pytest.mark.asyncio
@pytest.mark.parametrize("response_format", ["json", "verbose_json"])
async def test_speech_transcription_response(
    asr_client, endpoints, validate, monkeypatch, response_format,
):
    @asynccontextmanager
    async def free_slot(**_):
        yield 0.0

    async def transcribe_with(*_args, **_kwargs):
        return {
            "text": "辨識結果", "duration": 0.25, "suspect": True,
            "reasons": ["low_logprob"], "avg_logprob": -1.2, "compression_ratio": 1.0,
        }

    async def no_usage(*_args, **_kwargs):
        pass

    monkeypatch.setattr(speech_api, "speech_slot", free_slot)
    monkeypatch.setattr(speech_api, "_require_asr_engine", lambda *_: None)
    monkeypatch.setattr(ingestion_audio, "transcribe_with", transcribe_with)
    monkeypatch.setattr(asr, "_check_asr_clip", lambda *_args: 0.25)
    monkeypatch.setattr(asr, "_record_transcription_usage", no_usage)
    endpoint = endpoints["speech_transcriptions"]
    response = await asr_client.post(
        endpoint["path"], headers={"X-Client": "contract"},
        data={"response_format": response_format},
        files={"file": ("a.wav", b"stub", "audio/wav")},
    )
    assert response.status_code == 200, response.text
    validate(response.json(), _read_schema(endpoint["response"]))
    assert (set(response.json()) == {"text"}) == (response_format == "json")
