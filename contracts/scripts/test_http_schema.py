"""Checks for each validation keyword used by the HTTP contracts."""

import pytest

from http_schema import validate


@pytest.mark.parametrize(
    ("schema", "valid", "invalid", "message"),
    [
        ({"type": "integer"}, 1, True, "expected type"),
        ({"type": "number"}, 1.5, "1.5", "expected type"),
        ({"type": ["string", "null"]}, None, 3, "expected type"),
        (
            {"properties": {"text": {"type": "string"}}},
            {"text": "hello"}, {"text": None}, r"\$.text",
        ),
        ({"required": ["text"]}, {"text": ""}, {}, "missing required"),
        (
            {"properties": {"text": {}}, "additionalProperties": False},
            {"text": ""}, {"text": "", "extra": 1}, "additional property",
        ),
        (
            {"additionalProperties": {"type": "string"}},
            {"extra": "value"}, {"extra": 1}, r"\$.extra",
        ),
        ({"enum": [1, "yes"]}, "yes", True, "outside enum"),
        ({"const": True}, True, 1, "differs from const"),
        ({"items": {"type": "integer"}}, [1], [None], r"\$\[0\]"),
        ({"minimum": 1}, 1, 0, "minimum"),
        ({"maximum": 2}, 2, 3, "maximum"),
        ({"minLength": 1}, "字", "", "minLength"),
        ({"maxLength": 1}, "字", "文字", "maxLength"),
        (
            {"anyOf": [{"type": "string"}, {"type": "null"}]}, None, 1, "anyOf",
        ),
        (
            {"oneOf": [{"type": "integer"}, {"type": "number"}]}, 1.5, 1, "oneOf",
        ),
    ],
)
def test_validate_keywords(schema, valid, invalid, message):
    validate(valid, schema)
    with pytest.raises(ValueError, match=message):
        validate(invalid, schema)


def test_open_response_accepts_unknown_fields():
    validate({"future": ["value"]}, {"type": "object", "additionalProperties": True})


@pytest.mark.parametrize(
    "schema",
    [
        {"properties": {"absent": {"unsupported": True}}},
        {"items": {"unsupported": True}},
        {"additionalProperties": {"unsupported": True}},
        {"anyOf": [{}, {"unsupported": True}]},
        {"oneOf": [{}, {"unsupported": True}]},
    ],
)
def test_unsupported_keywords_fail_even_in_unused_schemas(schema):
    with pytest.raises(ValueError, match="unsupported schema keywords"):
        validate({}, schema)


def _copy_v1(tmp_path):
    import shutil
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "schemas" / "http" / "v1"
    target = tmp_path / "v1"
    shutil.copytree(source, target)
    return target


def test_generated_declarations_need_matching_versions(tmp_path):
    import json

    from generate_http_contracts import render

    schemas = _copy_v1(tmp_path)
    assert render(schemas)

    manifest = json.loads((schemas / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = "2.0.0"
    (schemas / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match directory v1"):
        render(schemas)


def test_every_schema_names_the_manifest_major(tmp_path):
    import json

    from generate_http_contracts import render

    schemas = _copy_v1(tmp_path)
    path = schemas / "chat-request.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    schema["x-contract-version"] = "2.0.0"
    path.write_text(json.dumps(schema), encoding="utf-8")
    with pytest.raises(ValueError, match="x-contract-version"):
        render(schemas)


def test_wire_shape_ignores_framework_presentation_keywords():
    from http_schema import wire_shape

    # FastAPI 0.13x 起替 UploadFile 加 contentMediaType；新舊版都要比得過。
    newer = {"type": "string", "format": "binary", "contentMediaType": "application/octet-stream"}
    older = {"type": "string", "format": "binary"}
    assert wire_shape(newer) == wire_shape(older)


def test_wire_shape_moves_limits_into_their_type_branch():
    from http_schema import wire_shape

    contract = {"type": ["string", "null"], "minLength": 1, "maxLength": 128}
    pydantic = {"anyOf": [{"type": "string", "minLength": 1, "maxLength": 128}, {"type": "null"}]}
    assert wire_shape(contract) == wire_shape(pydantic)
    assert wire_shape(contract) != wire_shape({**contract, "maxLength": 64})
