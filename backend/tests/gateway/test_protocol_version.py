from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.gateway.protocol_version import (
    PROTOCOL_VERSION,
    protocol_version_compatible,
)

MANIFEST = Path(__file__).resolve().parents[3] / "contracts" / "schemas" / "v1" / "manifest.json"


def test_backend_protocol_version_matches_contract_manifest():
    assert PROTOCOL_VERSION == json.loads(MANIFEST.read_text())["version"]


@pytest.mark.parametrize(
    ("client_version", "compatible"),
    [
        ("1.0.0", True),
        ("1.4.2", True),
        (None, True),
        ("", True),
        ("2.0.0", False),
        ("0.9.0", False),
        ("1.0", False),
        ("v1.0.0", False),
        (1, False),
    ],
)
def test_same_major_is_compatible(client_version, compatible):
    assert protocol_version_compatible(client_version) is compatible
