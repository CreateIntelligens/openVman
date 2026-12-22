"""A project deleted and created again under the same name gets the same ID, not the old state."""

from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path

import pytest

import infra.db as db
import infra.project_context as project_context
from infra.project_admin import create_project, delete_project

_LABEL = "同名專案"


class _FolderDB:
    """Tables are folders on disk, so deleting the project really removes them."""

    def __init__(self, path: str) -> None:
        self._root = Path(path)

    def table_names(self) -> list[str]:
        return [item.name for item in self._root.glob("*")]

    def create_table(self, name: str, data) -> None:
        (self._root / name.replace("/", "_")).mkdir(parents=True)


@pytest.fixture(autouse=True)
def data_root(monkeypatch, tmp_path):
    monkeypatch.setattr(project_context, "_DATA_ROOT", tmp_path)
    monkeypatch.setitem(sys.modules, "lancedb", types.SimpleNamespace(connect=_FolderDB))
    monkeypatch.setattr(db, "encode_text", lambda *_args, **_kwargs: [0.0, 1.0])
    monkeypatch.setattr(db, "_tables_ready", set())
    project_context.reset_caches()
    yield tmp_path
    project_context.reset_caches()


def _context(project_id: str):
    return project_context.resolve_project_context(project_id)


def test_another_process_can_talk_to_the_recreated_project():
    project_id = create_project(_LABEL)["project_id"]
    # 對話服務先用過舊專案，之後的刪除與重建都發生在別的 process。
    old = project_context.get_project_session_store(_context(project_id))
    old.append_message("s1", "default", "user", "舊對話")
    shutil.rmtree(_context(project_id).project_root)
    assert create_project(_LABEL)["project_id"] == project_id

    store = project_context.get_project_session_store(_context(project_id))
    state = store.get_or_create_session("s1")
    assert state.messages == []
    # 沒有再重建時沿用同一個，不必每題重開。
    assert project_context.get_project_session_store(_context(project_id)) is store


def test_vector_tables_are_created_again():
    project_id = create_project(_LABEL)["project_id"]
    before = project_context.get_project_db(_context(project_id))
    names = set(before.table_names())
    assert names
    delete_project(project_id)
    create_project(_LABEL)

    after = project_context.get_project_db(_context(project_id))
    assert after is not before
    assert set(after.table_names()) == names


def test_projects_without_a_label_keep_their_cached_connections(data_root):
    (data_root / "legacy").mkdir()
    context = _context("legacy")
    store = project_context.get_project_session_store(context)
    assert project_context.project_generation(context) is None
    assert project_context.get_project_session_store(context) is store
    assert project_context.get_project_db(context) is project_context.get_project_db(context)
