"""Live trial responses and the registered request models match the published contract."""

from __future__ import annotations

import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from app.trial.errors import _ERRORS
from app.trial.routes import CreateTrialRequest
from tests.trial.test_trial import (  # noqa: F401 - fixtures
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


def test_create_request_matches_the_model():
    tools = _tools()
    contract, model = _schema("trial-create-request"), CreateTrialRequest.model_json_schema()
    assert contract["required"] == model["required"]
    assert contract["additionalProperties"] is model["additionalProperties"] is False
    for name, field in model["properties"].items():
        assert tools.wire_shape(contract["properties"][name]) == tools.wire_shape(field), name


def test_every_error_code_is_documented():
    described = _schema("trial-error")["properties"]["code"]["description"]
    # 對話端點才會回的代碼寫在串接文件，不屬於這三個端點。
    assert [c for c in _ERRORS if c not in described] == ["MESSAGE_TOO_LONG"]
