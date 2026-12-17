"""Retired project attachments must not affect settings or image cleanup."""

import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra.project_context import resolve_project_context
from knowledge import qa_nodes
from routes.knowledge import router

_QR = "0f1e2d3c-4b5a-4968-8776-655443322110.png"
_PROJECT = "reply-links"
_LEGACY = {
    "contact_image_id": _QR,
    "catalog_url": "https://example.com/catalog.pdf",
}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, headers={"X-Internal-Token": "test-internal-token"})


@pytest.fixture
def root():
    root = resolve_project_context(_PROJECT).workspace_root
    root.mkdir(parents=True, exist_ok=True)
    (root / ".kb_settings.json").write_text(json.dumps(_LEGACY))
    return root


def test_settings_ignore_but_preserve_old_keys(client, root):
    path = root / ".kb_settings.json"
    url = "/brain/knowledge/settings"
    read = client.get(url, params={"project_id": _PROJECT})
    assert read.status_code == 200
    assert _LEGACY.keys().isdisjoint(read.json())
    assert json.loads(path.read_text()) == _LEGACY

    saved = client.put(url, json={"project_id": _PROJECT, "reply_seconds": 15})
    assert saved.status_code == 200
    assert _LEGACY.keys().isdisjoint(saved.json())
    assert json.loads(path.read_text()) == {**_LEGACY, "reply_seconds": 15}


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_project_attachment_routes_removed(client, method):
    response = client.request(
        method, "/brain/knowledge/reply-links", json=_LEGACY,
    )
    assert response.status_code == 404


def _old_image(root, name):
    images = root / "knowledge" / ".qa_images"
    images.mkdir(parents=True, exist_ok=True)
    path = images / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    old = time.time() - 3600
    os.utime(path, (old, old))
    return path


def test_cleanup_ignores_retired_project_image(root):
    image = _old_image(root, _QR)
    qa_nodes.cleanup_unused_images(_PROJECT)
    assert not image.exists()


def test_cleanup_keeps_legacy_persona_image(root):
    legacy = "22222222-3333-4444-8555-666666666666.png"
    image = _old_image(root, legacy)
    persona_dir = root / "personas" / "kiosk"
    persona_dir.mkdir(parents=True, exist_ok=True)
    (persona_dir / "SOUL.md").write_text("# Kiosk\n", encoding="utf-8")
    (persona_dir / "AVATAR.json").write_text(json.dumps({"contact_image_id": legacy}), encoding="utf-8")

    qa_nodes.cleanup_unused_images(_PROJECT)
    assert image.exists()
