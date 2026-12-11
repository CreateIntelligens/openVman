import json
from copy import deepcopy
from pathlib import Path

import pytest

from check_http_compat import check_compatibility


def sample_contracts():
    schema = {
        "type": "object",
        "properties": {
            "first": {"type": "string", "enum": ["a", "b"]},
            "second": {"type": "string"},
        },
        "required": ["first"],
        "additionalProperties": True,
    }
    return {
        "manifest.json": {
            "protocol": "openvman-http",
            "version": "1.0.0",
            "endpoints": {"chat": {
                "method": "POST",
                "path": "/chat",
                "request": "request.json",
                "response": "response.json",
                "sse_events": {"done": "response.json"},
            }},
        },
        "request.json": deepcopy(schema),
        "response.json": schema,
    }


def write_contracts(directory: Path, documents):
    directory.mkdir()
    for filename, content in documents.items():
        (directory / filename).write_text(json.dumps(content), encoding="utf-8")

    def read(filename):
        return json.loads((directory / filename).read_text(encoding="utf-8"))

    return read


@pytest.fixture
def contracts(tmp_path):
    current = sample_contracts()
    read_base = write_contracts(tmp_path / "base", current)

    def check():
        read_current = write_contracts(tmp_path / "current", current)
        return check_compatibility(read_base, read_current)

    return current, check


@pytest.mark.parametrize("section, change, diagnostic", [
    (
        "request", lambda schema: schema["required"].append("second"),
        "second: request property became required",
    ),
    (
        "request", lambda schema: schema["properties"].pop("second"),
        "second: property removed",
    ),
    (
        "request", lambda schema: schema["properties"]["second"].update(type="boolean"),
        "second: type changed",
    ),
    (
        "request", lambda schema: schema["properties"]["first"]["enum"].remove("b"),
        "first: enum narrowed",
    ),
    (
        "response", lambda schema: schema["properties"].pop("second"),
        "second: property removed",
    ),
    (
        "response", lambda schema: schema["required"].remove("first"),
        "first: required response property is no longer required",
    ),
    (
        "response",
        lambda schema: schema["properties"]["first"].update(type=["string", "null"]),
        "first: type changed",
    ),
    (
        "response", lambda schema: schema["properties"]["first"]["enum"].remove("b"),
        "first: enum narrowed",
    ),
    (
        "request", lambda schema: schema["properties"]["second"].update(maxLength=10),
        "second: maxLength tightened",
    ),
    (
        "request", lambda schema: schema["properties"]["second"].update(minLength=1),
        "second: minLength tightened",
    ),
    (
        "request", lambda schema: schema.update(additionalProperties=False),
        "request: request no longer accepts additional properties",
    ),
    (
        "response", lambda schema: schema["properties"]["second"].pop("type"),
        "second: type changed",
    ),
], ids=[
    "request-required", "request-property", "request-type", "request-enum",
    "response-property", "response-required", "response-type", "response-enum",
    "request-max-length", "request-min-length",
    "request-closed", "response-any-type",
])
def test_incompatible_schema_change(contracts, section, change, diagnostic):
    current, check = contracts
    change(current[f"{section}.json"])
    compatible, messages = check()
    assert not compatible
    assert any(
        f"POST /chat {section}.{diagnostic}" in message
        or f"POST /chat {diagnostic}" in message
        for message in messages
    ), messages


def test_removing_required_response_property_reports_both_changes(contracts):
    current, check = contracts
    schema = current["response.json"]
    schema["properties"].pop("first")
    schema["required"].clear()
    compatible, messages = check()
    assert not compatible
    assert "POST /chat response.first: property removed" in messages
    assert any("response.first: required response property" in message for message in messages)


def test_cannot_add_new_required_request_property(contracts):
    current, check = contracts
    request = current["request.json"]
    request["properties"]["third"] = {"type": "string"}
    request["required"].append("third")
    compatible, messages = check()
    assert not compatible
    assert "POST /chat request.third: request property became required" in messages


def test_cannot_remove_sse_event(contracts):
    current, check = contracts
    current["manifest.json"]["endpoints"]["chat"]["sse_events"].pop("done")
    assert check() == (False, ["POST /chat SSE event 'done': removed"])


@pytest.mark.parametrize("update", [None, {"path": "/new"}, {"method": "GET"}])
def test_endpoint_must_keep_its_method_and_path(contracts, update):
    current, check = contracts
    endpoints = current["manifest.json"]["endpoints"]
    if update is None:
        endpoints.pop("chat")
    else:
        endpoints["chat"].update(update)
    assert check() == (False, ["POST /chat: endpoint removed"])


@pytest.mark.parametrize("section, change", [
    ("request", lambda schema: schema["properties"].update(third={"type": "string"})),
    ("response", lambda schema: schema["properties"].update(third={"type": "string"})),
    ("request", lambda schema: schema["properties"]["first"]["enum"].append("c")),
    ("response", lambda schema: schema["properties"]["first"]["enum"].append("c")),
    ("response", lambda schema: schema["properties"]["first"].update(description="New description")),
    ("request", lambda schema: schema["properties"]["second"].update(type=["string", "null"])),
    ("response", lambda schema: schema["properties"]["second"].update(type="string", maxLength=10)),
    ("response", lambda schema: schema.update(additionalProperties=False)),
], ids=[
    "optional-request", "new-response", "wider-request-enum", "wider-response-enum", "description",
    "wider-request-type", "response-limit", "closed-response",
])
def test_compatible_schema_change(contracts, section, change):
    current, check = contracts
    change(current[f"{section}.json"])
    assert check()[0]


def test_can_add_endpoint(contracts):
    current, check = contracts
    current["manifest.json"]["endpoints"]["tts"] = {
        "method": "POST", "path": "/tts", "request": "request.json",
    }
    assert check()[0]


def test_can_add_sse_event(contracts):
    current, check = contracts
    current["manifest.json"]["endpoints"]["chat"]["sse_events"]["sentence"] = "response.json"
    assert check()[0]


def test_major_bump_allows_breakage(contracts):
    current, check = contracts
    current["manifest.json"].update(version="2.0.0", endpoints={})
    compatible, messages = check()
    assert compatible
    assert any("Update the integration documentation" in message for message in messages)
    assert "POST /chat: endpoint removed" in messages


def test_minor_bump_does_not_allow_breakage(contracts):
    current, check = contracts
    current["manifest.json"].update(version="1.1.0", endpoints={})
    assert check() == (False, ["POST /chat: endpoint removed"])


def test_first_release_without_base_schemas(tmp_path):
    read_base = write_contracts(tmp_path / "base", {})
    read_current = write_contracts(tmp_path / "current", sample_contracts())
    compatible, messages = check_compatibility(read_base, read_current)
    assert compatible
    assert any("Base has no HTTP manifest" in message for message in messages)


@pytest.mark.parametrize("old_limit, new_limit, compatible", [
    ({"maximum": 5}, {"maximum": 10}, True),
    ({"maximum": 5}, {}, True),
    ({"maximum": 10}, {"maximum": 5}, False),
    ({"minimum": 1}, {"minimum": 0}, True),
    ({"minimum": 0}, {"minimum": 1}, False),
])
def test_request_limits_may_relax_but_not_tighten(tmp_path, old_limit, new_limit, compatible):
    base, current = sample_contracts(), sample_contracts()
    base["request.json"]["properties"]["count"] = {"type": "integer", **old_limit}
    current["request.json"]["properties"]["count"] = {"type": "integer", **new_limit}
    read_base = write_contracts(tmp_path / "base", base)
    read_current = write_contracts(tmp_path / "current", current)
    assert check_compatibility(read_base, read_current)[0] is compatible


def test_unresolvable_base_commit_fails():
    from check_http_compat import _git_reader

    with pytest.raises(ValueError, match="could not be resolved"):
        _git_reader("f" * 40)


def test_missing_base_ref(tmp_path):
    read_current = write_contracts(tmp_path / "current", sample_contracts())
    assert check_compatibility(None, read_current)[0]


def test_missing_referenced_schema_is_an_error(tmp_path):
    base = sample_contracts()
    base.pop("request.json")
    read_base = write_contracts(tmp_path / "base", base)
    read_current = write_contracts(tmp_path / "current", sample_contracts())
    with pytest.raises(FileNotFoundError, match="request.json"):
        check_compatibility(read_base, read_current)


def test_nested_array_property_removal(tmp_path):
    base = sample_contracts()
    base["response.json"]["properties"]["images"] = {
        "type": "array",
        "items": {"type": "object", "properties": {"url": {"type": "string"}}},
    }
    current = deepcopy(base)
    current["response.json"]["properties"]["images"]["items"]["properties"].pop("url")
    read_base = write_contracts(tmp_path / "base", base)
    read_current = write_contracts(tmp_path / "current", current)
    compatible, messages = check_compatibility(read_base, read_current)
    assert not compatible
    assert "POST /chat response.images[].url: property removed" in messages


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
@pytest.mark.parametrize("breaks", [False, True])
def test_union_branches_compare_without_regard_to_order(tmp_path, keyword, breaks):
    base = sample_contracts()
    base["request.json"]["properties"]["first"] = {
        keyword: [{"type": "string", "enum": ["a", "b"]}, {"type": "null"}],
    }
    current = deepcopy(base)
    variants = current["request.json"]["properties"]["first"][keyword]
    variants[0]["enum"] = ["a"] if breaks else ["a", "b", "c"]
    variants.reverse()
    read_base = write_contracts(tmp_path / "base", base)
    read_current = write_contracts(tmp_path / "current", current)
    compatible, messages = check_compatibility(read_base, read_current)
    assert compatible is not breaks
    if breaks:
        assert f"POST /chat request.first: {keyword} alternatives changed incompatibly" in messages
