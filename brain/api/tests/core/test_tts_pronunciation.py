from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import tts_pronunciation
from internal_routes import chat_router
from knowledge.workspace import is_indexable_document


@pytest.fixture
def document(monkeypatch, tmp_path):
    def resolve(project_id):
        return SimpleNamespace(workspace_root=tmp_path / project_id)

    monkeypatch.setattr("infra.project_context.resolve_project_context", resolve)
    path = tmp_path / "p" / tts_pronunciation.PRONUNCIATION_FILENAME
    path.parent.mkdir()
    return path


def test_parses_valid_lines_and_keeps_last_pronunciation(document):
    document.write_text(
        "  # 說明 = 略過\n\n沒等號\n = 空詞\n空讀音 = \n"
        "醫|院 = pīnn-īnn\n醫｛院 = pīnn-īnn\n病院 = {pīnn-īnn}\n"
        "病院 = pīnn｜īnn\n 哺乳室 =  tshī-ling-sik \n醫院= i-īnn\n"
        " 哺乳室=tshi7-ling-sik\n",
        encoding="utf-8-sig",
    )
    assert tts_pronunciation.pronunciation_entries("p") == [
        ("哺乳室", "tshi7-ling-sik"), ("醫院", "i-īnn"),
    ]
    assert not is_indexable_document(document, "p", root=document.parent)


def test_limit_counts_valid_rows_before_deduplicating(document):
    content = "# 說明\n" + "\n".join(f"詞{i} = a" for i in range(499))
    document.write_text(content + "\n略過\n詞0 = b\n最後 = c\n", encoding="utf-8")
    entries = dict(tts_pronunciation.pronunciation_entries("p"))
    assert len(entries) == 499
    assert entries["詞0"] == "b"
    assert "詞498" in entries
    assert "最後" not in entries


def test_unreadable_file_is_ignored(document):
    document.write_bytes(b"\xff")
    assert tts_pronunciation.load_pronunciation("p") == ([], "")


def test_file_outside_workspace_is_ignored(document):
    target = document.parent.parent / "other.md"
    target.write_text("詞 = a", encoding="utf-8")
    document.symlink_to(target)
    assert tts_pronunciation.load_pronunciation("p") == ([], "")


def test_internal_endpoint_auth_and_file_version(document):
    app = FastAPI()
    app.include_router(chat_router)
    route = "/brain/internal/tts-pronunciation"
    params = {"project_id": "p"}
    headers = {"X-Internal-Token": "test-internal-token"}
    initial = "哺乳室 = tshī-ling-sik\r\n".encode()
    with TestClient(app) as client:
        assert client.get(route, params=params).status_code == 403
        assert client.get(route, params=params, headers=headers).json() == {
            "entries": [], "version": "",
        }
        document.write_bytes(initial)
        first = client.get(route, params=params, headers=headers).json()
        assert first == {
            "entries": [{"word": "哺乳室", "lomaji": "tshī-ling-sik"}],
            "version": sha256(initial).hexdigest()[:12],
        }
        updated = initial + "# 補充說明\n".encode()
        document.write_bytes(updated)
        second = client.get(route, params=params, headers=headers).json()
        assert second == {**first, "version": sha256(updated).hexdigest()[:12]}


def test_spoken_parses_entries_and_ignores_index(monkeypatch, tmp_path):
    def resolve(project_id):
        return SimpleNamespace(workspace_root=tmp_path / project_id)

    monkeypatch.setattr("infra.project_context.resolve_project_context", resolve)
    root = tmp_path / "p"
    root.mkdir()
    path = root / tts_pronunciation.SPOKEN_FILENAME
    path.write_text(
        "# 說明\nEVAK = Evak\nEUSR = E U S R\nEVAK = Ee-vak\n",
        encoding="utf-8-sig",
    )
    assert tts_pronunciation.spoken_entries("p") == [
        ("EVAK", "Ee-vak"),
        ("EUSR", "E U S R"),
    ]
    assert not is_indexable_document(path, "p", root=root)


def test_spoken_symlink_outside_workspace_and_internal_endpoint(monkeypatch, tmp_path):
    def resolve(project_id):
        return SimpleNamespace(workspace_root=tmp_path / project_id)

    monkeypatch.setattr("infra.project_context.resolve_project_context", resolve)
    root = tmp_path / "p"
    root.mkdir()
    path = root / tts_pronunciation.SPOKEN_FILENAME
    outside = tmp_path / "outside.md"
    outside.write_text("EVAK = Evak\n", encoding="utf-8")
    path.symlink_to(outside)
    assert tts_pronunciation.load_spoken("p") == ([], "")
    path.unlink()

    app = FastAPI()
    app.include_router(chat_router)
    route = "/brain/internal/tts-spoken"
    params = {"project_id": "p"}
    headers = {"X-Internal-Token": "test-internal-token"}
    initial = "EVAK = Evak\r\nEUSR = E U S R\r\n".encode()
    with TestClient(app) as client:
        assert client.get(route, params=params).status_code == 403
        assert client.get(route, params=params, headers=headers).json() == {
            "entries": [], "version": "",
        }
        path.write_bytes(initial)
        first = client.get(route, params=params, headers=headers).json()
        assert first == {
            "entries": [
                {"source": "EVAK", "spoken": "Evak"},
                {"source": "EUSR", "spoken": "E U S R"},
            ],
            "version": sha256(initial).hexdigest()[:12],
        }


def test_spoken_rejects_markup_characters(monkeypatch, tmp_path):
    def resolve(project_id):
        return SimpleNamespace(workspace_root=tmp_path / project_id)

    monkeypatch.setattr("infra.project_context.resolve_project_context", resolve)
    root = tmp_path / "p"
    root.mkdir()
    (root / tts_pronunciation.SPOKEN_FILENAME).write_text(
        "A = {字|音}\n{B} = ok\nC = D｜E\nEUS = E U S\n", encoding="utf-8",
    )
    # 念法若帶 {字|音}，會被當成台語發音標記；key 帶標記字元也一併略過。
    assert tts_pronunciation.spoken_entries("p") == [("EUS", "E U S")]
