"""Conversations remember who started them, so a load test can delete only its own."""

from __future__ import annotations

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from memory.session_store import SessionStore
from protocol.message_envelope import _principal
from safety.internal_auth import principal_key

LOADTEST = "user:loadtest-1"
REAL = "user:real-1"


def _store(tmp_path) -> SessionStore:
    return SessionStore(db_path=str(tmp_path / "sessions.db"))


def _owner_of(store: SessionStore, session_id: str) -> tuple[str | None, str | None]:
    with sqlite3.connect(store._db_path) as conn:
        session = conn.execute(
            "SELECT owner FROM sessions WHERE session_id = ?", (session_id,),
        ).fetchone()
        conversation = conn.execute(
            "SELECT owner FROM conversations WHERE session_id = ?", (session_id,),
        ).fetchone()
    return (session[0] if session else None, conversation[0] if conversation else None)


def test_owner_is_recorded_on_create_and_carried_to_the_record(tmp_path):
    store = _store(tmp_path)
    store.get_or_create_session("s1", "default", owner=LOADTEST)
    store.append_message("s1", "default", "user", "hello")

    assert _owner_of(store, "s1") == (LOADTEST, LOADTEST)
    assert store.delete_owned_by([REAL]) == []
    assert store.delete_owned_by([LOADTEST]) == ["s1"]
    assert _owner_of(store, "s1") == (None, None)
    assert store.list_conversation_messages("s1") == []


def test_resuming_someone_elses_session_does_not_take_it_over(tmp_path):
    store = _store(tmp_path)
    store.append_message("legacy", "default", "user", "written before owners existed")
    store.get_or_create_session("real", "default", owner=REAL)
    store.append_message("real", "default", "user", "mine")

    # 壓測帳號帶著這兩個 id 續接
    for session_id in ("legacy", "real"):
        store.get_or_create_session(session_id, "default", owner=LOADTEST)
        store.append_message(session_id, "default", "user", "load test turn")

    assert _owner_of(store, "legacy") == (None, None)
    assert _owner_of(store, "real") == (REAL, REAL)
    assert store.delete_owned_by([LOADTEST]) == []


def test_record_owner_wins_after_the_live_row_expired_and_was_recreated(tmp_path):
    store = _store(tmp_path)
    store.get_or_create_session("s1", "default", owner=REAL)
    store.append_message("s1", "default", "user", "real conversation")
    with sqlite3.connect(store._db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE session_id = 's1'")  # TTL 清掉即時狀態
    store.get_or_create_session("s1", "default", owner=LOADTEST)
    store.append_message("s1", "default", "user", "load test turn")

    assert _owner_of(store, "s1") == (LOADTEST, REAL)
    assert store.delete_owned_by([LOADTEST]) == []
    assert _owner_of(store, "s1") == (LOADTEST, REAL)


def test_a_session_without_messages_still_counts(tmp_path):
    store = _store(tmp_path)
    store.get_or_create_session("quiet", "default", owner=LOADTEST)

    assert _owner_of(store, "quiet") == (LOADTEST, None)
    assert store.delete_owned_by([LOADTEST]) == ["quiet"]
    assert _owner_of(store, "quiet") == (None, None)


def test_empty_owners_never_match_legacy_rows(tmp_path):
    store = _store(tmp_path)
    store.append_message("legacy", "default", "user", "no owner")
    store.get_or_create_session("anon", "default", owner="")
    store.append_message("anon", "default", "user", "no owner either")

    assert store.delete_owned_by([]) == []
    assert store.delete_owned_by(["", "  "]) == []
    assert {row["session_id"] for row in store.list_sessions()} == {"legacy", "anon"}


def test_delete_skips_an_id_whose_live_row_someone_else_recreated(tmp_path):
    store = _store(tmp_path)
    store.get_or_create_session("s1", "default", owner=LOADTEST)
    store.append_message("s1", "default", "user", "load test turn")
    with sqlite3.connect(store._db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE session_id = 's1'")  # TTL 清掉即時狀態
    # 別人帶著同一個 id 回來，即時狀態變成他的；對話紀錄還是壓測帳號開的。
    store.get_or_create_session("s1", "default", owner=REAL)
    store.append_message("s1", "default", "user", "real turn")

    assert _owner_of(store, "s1") == (REAL, LOADTEST)
    assert store.delete_owned_by([LOADTEST]) == []
    assert _owner_of(store, "s1") == (REAL, LOADTEST)
    assert len(store.list_conversation_messages("s1")) == 2


def test_delete_takes_an_owned_record_whose_live_row_has_no_owner(tmp_path):
    store = _store(tmp_path)
    store.get_or_create_session("s1", "default", owner=LOADTEST)
    store.append_message("s1", "default", "user", "load test turn")
    with sqlite3.connect(store._db_path) as conn:
        conn.execute("UPDATE sessions SET owner = NULL WHERE session_id = 's1'")

    assert store.delete_owned_by([LOADTEST]) == ["s1"]
    assert _owner_of(store, "s1") == (None, None)
    assert store.list_messages("s1") == []


def test_a_pruned_live_row_is_recreated_with_the_owner_passed_on_append(tmp_path):
    store = _store(tmp_path)
    store.get_or_create_session("live", "default", owner=LOADTEST)
    with sqlite3.connect(store._db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE session_id = 'live'")  # 空的 5 分鐘後被清

    store.append_message("live", "default", "user", "first words", owner=LOADTEST)
    # 已經有主人的列不會被後來的寫入改掉。
    store.append_message("live", "default", "assistant", "reply", owner=REAL)

    assert _owner_of(store, "live") == (LOADTEST, LOADTEST)
    assert store.delete_owned_by([LOADTEST]) == ["live"]


def test_chat_turn_registration_records_the_owner(tmp_path):
    store = _store(tmp_path)
    assert store.register_chat_turn("t1", "default", LOADTEST, "turn-1", 1)
    store.get_or_create_session("t1", "default", owner=REAL)

    assert _owner_of(store, "t1")[0] == LOADTEST


def test_live_writes_carry_the_owner(monkeypatch):
    import asyncio

    import internal_routes
    from live.gemini_context import LiveSessionContext
    from live.gemini_transcripts import GeminiLiveTranscripts
    from memory import memory

    saved: list[str] = []
    monkeypatch.setattr(
        memory, "append_session_message", lambda *a, **kw: saved.append(kw["owner"]),
    )
    monkeypatch.setattr(
        internal_routes, "append_session_message", lambda *a, **kw: saved.append(kw["owner"]),
    )
    context = LiveSessionContext(
        relay_session_id="relay", session_id="live", persona_id="default",
        project_id="p1", user_id="loadtest-1", role="user",
        principal_type="user", principal_id="loadtest-1", config=None,
    )
    transcripts = GeminiLiveTranscripts(context, audio_language_id=False)
    asyncio.run(transcripts._save_input_transcription("hi", "zh"))
    transcripts.add_reply_text("hello")
    asyncio.run(transcripts.save_assistant_reply())
    internal_routes._save_user_message(
        {
            "session_id": "live",
            "args": {
                "persona_id": "default", "project_id": "p1",
                "principal_type": "user", "principal_id": "loadtest-1",
            },
        },
        "typed",
    )

    assert saved == [LOADTEST, LOADTEST, LOADTEST]


def test_existing_database_gains_the_owner_columns(tmp_path):
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL "
            "DEFAULT 'default', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE conversations (session_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL "
            "DEFAULT 'default', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO conversations VALUES ('old', 'default', '2026-01-01', '2026-01-01')"
        )
    store = SessionStore(db_path=str(path))

    assert _owner_of(store, "old") == (None, None)
    store.get_or_create_session("new", "default", owner=LOADTEST)
    store.append_message("new", "default", "user", "hi")
    assert store.delete_owned_by([LOADTEST]) == ["new"]
    assert _owner_of(store, "old") == (None, None)
    with sqlite3.connect(store._db_path) as conn:
        assert conn.execute("SELECT session_id FROM conversations").fetchall() == [("old",)]


def test_text_and_live_paths_write_the_same_owner_string():
    class _Request:
        headers = {
            "x-principal-type": "user",
            "x-principal-id": "loadtest-1",
            "x-openvman-user-id": "loadtest-1",
        }

    live_args = {"principal_type": "user", "principal_id": "loadtest-1", "user_id": "loadtest-1"}
    assert _principal(_Request()) == LOADTEST
    assert principal_key(
        live_args["principal_type"], live_args["principal_id"], live_args["user_id"],
    ) == LOADTEST
    # Backend 沒帶 principal 標頭時退回使用者 id，型別當 user。
    assert principal_key("", "", "loadtest-1") == LOADTEST
    assert principal_key("", "", "") == ""


def _client(store: SessionStore, monkeypatch, data_root) -> TestClient:
    from infra import project_context
    from internal_routes import router
    from memory import memory

    monkeypatch.setattr(project_context, "_DATA_ROOT", data_root)
    monkeypatch.setattr(memory, "get_session_store", lambda project_id="default": store)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _headers() -> dict[str, str]:
    from config import get_settings

    return {"X-Internal-Token": get_settings().gateway_internal_token}


def test_delete_owned_endpoint_removes_only_the_listed_owners(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.get_or_create_session("lt", "default", owner=LOADTEST)
    store.append_message("lt", "default", "user", "load test")
    store.get_or_create_session("real", "default", owner=REAL)
    store.append_message("real", "default", "user", "real")
    store.append_message("legacy", "default", "user", "legacy")
    (tmp_path / "projects" / "p1").mkdir(parents=True)

    with _client(store, monkeypatch, tmp_path / "projects") as client:
        response = client.post(
            "/brain/internal/conversations/delete-owned",
            json={"project_id": "p1", "owners": [LOADTEST, "user:other"]},
            headers=_headers(),
        )

    assert response.status_code == 200
    assert response.json() == {"project_id": "p1", "deleted": 1}
    remaining = {row["session_id"] for row in store.list_sessions()}
    assert remaining == {"real", "legacy"}


def test_delete_owned_endpoint_rejects_unsafe_input(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.append_message("legacy", "default", "user", "legacy")

    with _client(store, monkeypatch, tmp_path / "projects") as client:
        no_token = client.post(
            "/brain/internal/conversations/delete-owned",
            json={"project_id": "p1", "owners": [LOADTEST]},
        )
        bad = [
            client.post(
                "/brain/internal/conversations/delete-owned",
                json=body,
                headers=_headers(),
            ).status_code
            for body in (
                {"project_id": "p1", "owners": []},
                {"project_id": "p1", "owners": [""]},
                {"project_id": "p1", "owners": ["user:"]},
                {"project_id": "p1", "owners": [":id"]},
                {"project_id": "", "owners": [LOADTEST]},
            )
        ]

    assert no_token.status_code in {401, 403}
    assert bad == [422] * 5
    assert {row["session_id"] for row in store.list_sessions()} == {"legacy"}


def test_delete_owned_endpoint_leaves_a_deleted_project_alone(tmp_path, monkeypatch):
    from memory import memory

    data_root = tmp_path / "projects"
    data_root.mkdir()
    store = _store(tmp_path)
    client = _client(store, monkeypatch, data_root)

    def _no_store(project_id="default"):
        raise AssertionError("must not open a store for a deleted project")

    monkeypatch.setattr(memory, "get_session_store", _no_store)
    with client:
        response = client.post(
            "/brain/internal/conversations/delete-owned",
            json={"project_id": "gone", "owners": [LOADTEST]},
            headers=_headers(),
        )

    assert response.status_code == 200
    assert response.json() == {"project_id": "gone", "deleted": 0}
    assert not (data_root / "gone").exists()
