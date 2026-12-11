"""Validate JSON instances with the subset of JSON Schema used by HTTP contracts."""

from __future__ import annotations

import json
import math
from typing import Any

_ANNOTATIONS = {
    "$id", "$schema", "default", "description", "format", "title",
    "x-contract-version", "x-encoding",
}
_KEYWORDS = _ANNOTATIONS | {
    "type", "properties", "required", "additionalProperties", "enum", "const",
    "items", "minimum", "maximum", "minLength", "maxLength", "anyOf", "oneOf",
}
_TYPES = {
    "object", "array", "string", "boolean", "null", "number", "integer",
}


# 只影響說明或依 FastAPI／Pydantic 版本而異的欄位，比對線上格式時略過。
# contentMediaType：FastAPI 0.13x 起替 UploadFile 加上，舊版沒有。
_PRESENTATION = {"title", "description", "default", "contentMediaType"}


_TYPE_KEYWORDS = (
    ({"string"}, ("minLength", "maxLength")),
    ({"integer", "number"}, ("minimum", "maximum")),
    ({"array"}, ("items",)),
)


def wire_shape(schema: dict[str, Any]) -> dict[str, Any]:
    """Normalize a JSON Schema so a contract and an OpenAPI/Pydantic schema compare equal.

    ``type: [a, b]`` 與 ``anyOf`` 的兩種寫法視為相同，分支與 enum 不計順序。
    """
    shape = {key: value for key, value in schema.items() if key not in _PRESENTATION}
    if isinstance(shape.get("type"), list):
        branches = {kind: {"type": kind} for kind in shape.pop("type")}
        # 限制只作用在對應型別，Pydantic 會把它們寫進該分支。
        for kinds, keywords in _TYPE_KEYWORDS:
            for kind in kinds & branches.keys():
                branches[kind].update(
                    {key: shape[key] for key in keywords if key in shape}
                )
            if kinds & branches.keys():
                for key in keywords:
                    shape.pop(key, None)
        shape["anyOf"] = list(branches.values())
    if "anyOf" in shape:
        shape["anyOf"] = sorted(
            (wire_shape(branch) for branch in shape["anyOf"]),
            key=lambda branch: json.dumps(branch, sort_keys=True),
        )
        if len(shape["anyOf"]) == 1:
            shape.update(shape.pop("anyOf")[0])
    if "items" in shape:
        shape["items"] = wire_shape(shape["items"])
    if "enum" in shape:
        shape["enum"] = sorted(shape["enum"], key=json.dumps)
    return shape


def check_schema(schema: dict[str, Any], path: str = "$") -> None:
    """Reject unsupported keywords even in branches an instance never visits."""
    if not isinstance(schema, dict):
        raise ValueError(f"{path}: expected a schema object")
    unsupported = schema.keys() - _KEYWORDS
    if unsupported:
        raise ValueError(f"{path}: unsupported schema keywords: {sorted(unsupported)}")
    declared = schema.get("type", [])
    types = declared if isinstance(declared, list) else [declared]
    if unknown := set(types) - _TYPES:
        raise ValueError(f"{path}: unsupported schema types: {sorted(unknown)}")
    for name, child in schema.get("properties", {}).items():
        check_schema(child, f"{path}.properties.{name}")
    if "items" in schema:
        check_schema(schema["items"], f"{path}.items")
    extra = schema.get("additionalProperties", True)
    if not isinstance(extra, bool):
        check_schema(extra, f"{path}.additionalProperties")
    for key in ("anyOf", "oneOf"):
        for index, child in enumerate(schema.get(key, [])):
            check_schema(child, f"{path}.{key}[{index}]")


def validate(instance: Any, schema: dict[str, Any]) -> None:
    """Raise ValueError with a JSON path when an instance or schema is invalid."""
    check_schema(schema)
    _validate(instance, schema, "$")


def _is_number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _has_type(instance: Any, kind: str) -> bool:
    if kind == "number":
        return _is_number(instance)
    if kind == "integer":
        return type(instance) is int or (
            type(instance) is float and instance.is_integer()
        )
    return type(instance) is {
        "object": dict, "array": list, "string": str, "boolean": bool,
        "null": type(None),
    }[kind]


def _json_equal(left: Any, right: Any) -> bool:
    # Python's equality conflates booleans with the numbers 0 and 1.
    if _is_number(left) and _is_number(right):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_equal(value, right[key]) for key, value in left.items()
        )
    return left == right


def _matches(instance: Any, schema: dict[str, Any], path: str) -> bool:
    try:
        _validate(instance, schema, path)
    except ValueError:
        return False
    return True


def _validate_object(instance: dict, schema: dict[str, Any], path: str) -> None:
    missing = set(schema.get("required", [])) - instance.keys()
    if missing:
        raise ValueError(f"{path}: missing required properties {sorted(missing)}")
    properties = schema.get("properties", {})
    extra = schema.get("additionalProperties", True)
    for name, value in instance.items():
        child_path = f"{path}.{name}"
        if name in properties:
            _validate(value, properties[name], child_path)
        elif extra is False:
            raise ValueError(f"{child_path}: additional property")
        elif isinstance(extra, dict):
            _validate(value, extra, child_path)


def _validate(instance: Any, schema: dict[str, Any], path: str) -> None:
    declared = schema.get("type")
    if declared is not None:
        types = declared if isinstance(declared, list) else [declared]
        if not any(_has_type(instance, kind) for kind in types):
            raise ValueError(f"{path}: expected type {declared}")
    if "enum" in schema and not any(
        _json_equal(instance, value) for value in schema["enum"]
    ):
        raise ValueError(f"{path}: value outside enum")
    if "const" in schema and not _json_equal(instance, schema["const"]):
        raise ValueError(f"{path}: value differs from const")
    if "anyOf" in schema and not any(
        _matches(instance, child, path) for child in schema["anyOf"]
    ):
        raise ValueError(f"{path}: no anyOf branch matched")
    if "oneOf" in schema and sum(
        _matches(instance, child, path) for child in schema["oneOf"]
    ) != 1:
        raise ValueError(f"{path}: expected exactly one matching oneOf branch")
    if isinstance(instance, dict):
        _validate_object(instance, schema, path)
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            _validate(item, schema["items"], f"{path}[{index}]")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            raise ValueError(f"{path}: shorter than minLength")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            raise ValueError(f"{path}: longer than maxLength")
    if _is_number(instance):
        if "minimum" in schema and instance < schema["minimum"]:
            raise ValueError(f"{path}: less than minimum")
        if "maximum" in schema and instance > schema["maximum"]:
            raise ValueError(f"{path}: greater than maximum")
