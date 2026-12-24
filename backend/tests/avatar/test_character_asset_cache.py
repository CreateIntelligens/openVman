"""人物檔案可以留在瀏覽器，但每次使用前都要重新檢查權限。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth.models import ResourceVisibility
from app.auth.runtime import get_auth_runtime
from app.routes import static_assets

URL = "/static/characters/char-1/01.webm"
VIDEO = b"video" * 1000


@pytest.fixture
def served(tmp_path, monkeypatch):
    video = tmp_path / "char-1" / "01.webm"
    video.parent.mkdir()
    video.write_bytes(VIDEO)
    access = SimpleNamespace(visibility=ResourceVisibility.PROJECT, denied=False)

    def check(*_args):
        if access.denied:
            raise HTTPException(status_code=403)
        return SimpleNamespace(visibility=access.visibility)

    monkeypatch.setattr(static_assets, "_check_resource_access", check)
    monkeypatch.setattr(
        static_assets, "get_tts_config",
        lambda: SimpleNamespace(avatar_assets_dir=str(tmp_path)),
    )
    app = FastAPI()
    app.include_router(static_assets.router)
    app.dependency_overrides[get_auth_runtime] = lambda: None
    app.dependency_overrides[static_assets._get_optional_current_account] = lambda: None
    return SimpleNamespace(client=TestClient(app), access=access, video=video)


def test_unchanged_private_file_is_not_sent_again(served):
    first = served.client.get(URL)
    assert first.content == VIDEO
    assert first.headers["cache-control"] == "private, no-cache"

    again = served.client.get(URL, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["cache-control"] == "private, no-cache"
    assert again.headers["etag"] == first.headers["etag"]


def test_revoked_access_wins_over_a_matching_etag(served):
    etag = served.client.get(URL).headers["etag"]
    served.access.denied = True
    assert served.client.get(URL, headers={"If-None-Match": etag}).status_code == 403


def test_replaced_file_is_sent_in_full(served):
    etag = served.client.get(URL).headers["etag"]
    served.video.write_bytes(b"new character")
    response = served.client.get(URL, headers={"If-None-Match": etag})
    assert response.status_code == 200
    assert response.content == b"new character"


def test_seeking_still_gets_the_requested_range(served):
    etag = served.client.get(URL).headers["etag"]
    ranged = served.client.get(URL, headers={"Range": "bytes=0-4", "If-Range": etag})
    assert ranged.status_code == 206
    assert ranged.content == b"video"


def test_public_characters_keep_their_shared_cache_time(served):
    served.access.visibility = ResourceVisibility.SYSTEM_PUBLIC
    assert served.client.get(URL).headers["cache-control"] == "public, max-age=3600"
