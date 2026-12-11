#!/usr/bin/env python3
"""Check public HTTP contracts against the schemas at a Git ref."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = Path("contracts/schemas/http/v1")
MANIFEST = "manifest.json"
JSONReader = Callable[[str], dict[str, Any]]


def _schemas(
    endpoint: dict[str, Any], read_schema: JSONReader,
) -> dict[str, dict[str, Any]]:
    schemas = {
        role: read_schema(endpoint[role])
        for role in ("request", "response", "error_response")
        if role in endpoint
    }
    schemas.update({
        f"SSE event {event!r}": read_schema(filename)
        for event, filename in endpoint.get("sse_events", {}).items()
    })
    return schemas


def _endpoints(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    endpoints = {}
    for endpoint in manifest["endpoints"].values():
        name = f"{endpoint['method']} {endpoint['path']}"
        if name in endpoints:
            raise ValueError(f"Duplicate HTTP endpoint {name}")
        endpoints[name] = endpoint
    return endpoints


def _major(version: str) -> int:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"Invalid HTTP contract version {version!r}")
    return int(version.split(".")[0])


def _types(schema: dict[str, Any]) -> frozenset[str]:
    types = schema.get("type", [])
    return frozenset([types] if isinstance(types, str) else types)


def _value_key(value: Any) -> Any:
    # JSON booleans are distinct from numbers, even though True == 1 in Python.
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, dict):
        return ("object", tuple(
            (key, _value_key(item)) for key, item in sorted(value.items())
        ))
    if isinstance(value, list):
        return ("array", tuple(map(_value_key, value)))
    return ("scalar", value)


def _enum_values(schema: dict[str, Any]) -> list[Any] | None:
    if "const" in schema:
        return [schema["const"]]
    return schema.get("enum")


def _request_tightening(
    old: dict[str, Any], new: dict[str, Any], location: str,
) -> list[str]:
    """Limits a request schema adds or tightens reject values clients already send."""
    changes = []
    for keyword, tighter in (
        ("maxLength", lambda was, now: now < was),
        ("maximum", lambda was, now: now < was),
        ("minLength", lambda was, now: now > was),
        ("minimum", lambda was, now: now > was),
    ):
        if keyword in new and (keyword not in old or tighter(old[keyword], new[keyword])):
            changes.append(
                f"{location}: {keyword} tightened from {old.get(keyword)!r} to {new[keyword]!r}"
            )
    if old.get("additionalProperties", True) is not False and (
        new.get("additionalProperties", True) is False
    ):
        changes.append(f"{location}: request no longer accepts additional properties")
    return changes


def _schema_changes(
    old: dict[str, Any], new: dict[str, Any], location: str, *, request: bool,
) -> list[str]:
    changes = []
    old_types, new_types = _types(old), _types(new)
    # 沒有 type 代表任何型別。請求只能放寬（舊用戶端送的值仍收），回應只能收窄
    # （舊用戶端看得懂的值仍在範圍內）。
    accepted, offered = (old_types, new_types) if request else (new_types, old_types)
    if old_types != new_types and offered and (not accepted or not accepted <= offered):
        changes.append(
            f"{location}: type changed from {old.get('type')!r} to {new.get('type')!r}"
        )
    if request:
        changes.extend(_request_tightening(old, new, location))

    old_enum, new_enum = _enum_values(old), _enum_values(new)
    if new_enum is not None and (
        old_enum is None or not set(map(_value_key, old_enum)).issubset(
            map(_value_key, new_enum),
        )
    ):
        changes.append(f"{location}: enum narrowed from {old_enum!r} to {new_enum!r}")

    old_required = set(old.get("required", []))
    new_required = set(new.get("required", []))
    if request:
        changes.extend(
            f"{location}.{name}: request property became required"
            for name in sorted(new_required - old_required)
        )
    else:
        changes.extend(
            f"{location}.{name}: required response property is no longer required"
            for name in sorted(old_required - new_required)
        )

    new_properties = new.get("properties", {})
    for name, old_property in old.get("properties", {}).items():
        property_location = f"{location}.{name}"
        if name not in new_properties:
            changes.append(f"{property_location}: property removed")
            continue
        changes.extend(_schema_changes(
            old_property, new_properties[name], property_location, request=request,
        ))

    if "items" in old or "items" in new:
        changes.extend(_schema_changes(
            old.get("items", {}), new.get("items", {}), f"{location}[]", request=request,
        ))

    for keyword in ("anyOf", "oneOf"):
        old_variants, new_variants = old.get(keyword, []), new.get(keyword, [])
        if old_variants == new_variants:
            continue
        # Branch order has no meaning. Match compatible branches in both sets
        # so inserting or dropping a different wire type still requires a bump.
        matches = {
            (i, j)
            for i, old_variant in enumerate(old_variants)
            for j, new_variant in enumerate(new_variants)
            if not _schema_changes(
                old_variant, new_variant, location, request=request,
            )
        }
        if (
            len({i for i, _ in matches}) != len(old_variants)
            or len({j for _, j in matches}) != len(new_variants)
        ):
            changes.append(f"{location}: {keyword} alternatives changed incompatibly")

    return changes


def check_compatibility(
    read_base: JSONReader | None, read_current: JSONReader,
) -> tuple[bool, list[str]]:
    """Return the compatibility verdict and its diagnostics."""
    if read_base is None:
        return True, ["Base ref is unavailable. Skipping HTTP schema comparison."]
    try:
        base_manifest = read_base(MANIFEST)
    except FileNotFoundError:
        return True, ["Base has no HTTP manifest. Skipping HTTP schema comparison."]

    current_manifest = read_current(MANIFEST)
    base_version, current_version = base_manifest["version"], current_manifest["version"]
    bumped = _major(current_version) > _major(base_version)
    current_endpoints = _endpoints(current_manifest)
    changes = []
    for name, old_endpoint in _endpoints(base_manifest).items():
        if name not in current_endpoints:
            changes.append(f"{name}: endpoint removed")
            continue
        old_schemas = _schemas(old_endpoint, read_base)
        new_schemas = _schemas(current_endpoints[name], read_current)
        for role, old_schema in old_schemas.items():
            location = f"{name} {role}"
            if role not in new_schemas:
                changes.append(f"{location}: removed")
                continue
            changes.extend(_schema_changes(
                old_schema, new_schemas[role], location, request=(role == "request"),
            ))

    if bumped:
        return True, [
            f"HTTP contract major version increased ({base_version} → {current_version}). "
            "Update the integration documentation and migration instructions.",
            *changes,
        ]
    if changes:
        return False, changes
    return True, ["HTTP contracts are compatible with the base."]


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=check, capture_output=True,
        text=True, encoding="utf-8",
    )


def _git_reader(base: str) -> JSONReader | None:
    if not base or set(base) == {"0"}:
        return None
    resolved = _git(
        "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}",
        check=False,
    )
    if resolved.returncode == 1:
        # 找不到基準（例如 force push 蓋掉了舊 commit）時不能直接放行，否則
        # 不相容的變更會在沒有比對的情況下進 main。
        raise ValueError(f"Base ref {base!r} could not be resolved")
    resolved.check_returncode()
    commit = resolved.stdout.strip()

    def read(name: str) -> dict[str, Any]:
        path = (SCHEMAS / name).as_posix()
        if name == MANIFEST and not _git("ls-tree", commit, "--", path).stdout:
            raise FileNotFoundError(path)
        return json.loads(_git("show", f"{commit}:{path}").stdout)

    return read


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Git ref containing the old schemas.")
    args = parser.parse_args()

    def read_current(name: str) -> dict[str, Any]:
        return json.loads((ROOT / SCHEMAS / name).read_text(encoding="utf-8"))

    try:
        compatible, messages = check_compatibility(_git_reader(args.base), read_current)
    except subprocess.CalledProcessError as error:
        print(f"Could not read base HTTP contracts: {error.stderr.strip()}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Could not read HTTP contracts: {error}", file=sys.stderr)
        return 1

    if not compatible:
        print("Incompatible HTTP contract changes:", file=sys.stderr)
    for message in messages:
        print(message, file=sys.stdout if compatible else sys.stderr)
    return 0 if compatible else 1


if __name__ == "__main__":
    raise SystemExit(main())
