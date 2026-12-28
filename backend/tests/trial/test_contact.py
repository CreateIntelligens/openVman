"""The code that gives the website a visitor's contact details back."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from app.auth.runtime import get_auth_runtime
from app.trial import contact as contacts
from app.trial import service
from app.trial.contact import Contact
from app.trial.errors import TrialError
from app.trial.identity import normalize_name
from cryptography.exceptions import InvalidTag

from tests.trial.test_trial import (  # noqa: F401 - fixtures
    _SECRET,
    _bearer,
    _code,
    _create,
    _key,
    _sql,
    _upload,
    _wait,
    brain,
    client,
    configure,
    start,
)

_URL = "/api/v1/trials/contact"
_AUTH = {"Authorization": f"Bearer {_SECRET}"}
_NAME = "王小明"


def _read(client, code, **kwargs):  # noqa: F811
    response = client.post(_URL, headers=_AUTH, **(kwargs or {"json": {"code": code}}))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"contact"}
    return response.json()["contact"]


def _issue(client, n=1, **overrides) -> str:  # noqa: F811
    created = _create(client, n, **{"name": _NAME, **overrides})
    assert created.status_code in {200, 201}, created.text
    return created.json()["contact_code"]


def _rows() -> int:
    with sqlite3.connect(get_auth_runtime().database.path) as connection:
        return connection.execute("SELECT COUNT(*) FROM trial_contacts").fetchone()[0]


def _past() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()


def _purge() -> int:
    return get_auth_runtime().trials.purge_contacts(datetime.now(timezone.utc))


def _delete(client, trial_id: str) -> str:  # noqa: F811
    return client.post(
        "/api/v1/trial-projects/delete", headers=_bearer("admin"), json={"trial_ids": [trial_id]},
    ).json()["results"][0]["result"]


def test_the_code_gives_back_what_the_visitor_typed_as_often_as_asked(client):  # noqa: F811
    code = _issue(client, name=f" {_NAME} ", email="User1@Example.com", phone="+886 912-000-001")
    expected = {
        "name": _NAME, "phone": "+886 912-000-001", "email": "User1@Example.com",
        "company": "範例公司",
    }
    assert _read(client, code) == expected
    assert _read(client, code) == expected


def test_a_caller_that_sends_no_name_still_works(client):  # noqa: F811
    created = _create(client)
    assert created.status_code == 201
    assert _read(client, created.json()["contact_code"])["name"] == ""


@pytest.mark.parametrize("name", ["王\n小明", "王\u202e小明", "王" * 101])
def test_a_bad_name_is_refused_before_anything_is_made(client, brain, name):  # noqa: F811
    assert _code(_create(client, name=name)) == (400, "INVALID_INPUT")
    assert brain.projects == {}


def test_rare_characters_in_a_name_are_kept():
    assert normalize_name("\ue001𠮷") == "\ue001𠮷"
    with pytest.raises(TrialError):
        normalize_name("a\x00")


def test_wrong_codes_and_broken_requests_all_look_the_same(client):  # noqa: F811
    code = _issue(client)
    for wrong in (contacts.new_code(), code[:-1], code + "A", code + "\n", "", "代碼" * 16):
        assert _read(client, wrong) is None
    for body in (b"", b"{", b"[]", b'{"code": 1}', b'{"code": null}', b"\xff", b"x" * 20_000):
        assert _read(client, None, content=body) is None


def test_the_service_secret_is_required(client, monkeypatch):  # noqa: F811
    code = _issue(client)
    looked_up = []
    monkeypatch.setattr(service, "read_contact", lambda *_: looked_up.append(1))
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {_SECRET}"}):
        refused = client.post(_URL, headers=headers, json={"code": code})
        assert _code(refused) == (401, "SERVICE_UNAUTHORIZED")
    assert looked_up == []


def test_a_visitors_key_cannot_read_contacts(client):  # noqa: F811
    created = _create(client)
    code = created.json()["contact_code"]
    refused = client.post(_URL, headers={**_key(created), **_AUTH}, json={"code": code})
    assert refused.status_code in {401, 403}


def test_too_many_requests_are_refused(client):  # noqa: F811
    for _ in range(120):
        _read(client, "x")
    refused = client.post(_URL, headers=_AUTH, json={"code": "x"})
    assert _code(refused) == (429, "RATE_LIMITED")
    assert 1 <= int(refused.headers["retry-after"]) <= 60


def test_coming_back_replaces_the_code_and_the_details(client):  # noqa: F811
    first = _issue(client)
    second = _issue(client, name="王大明")
    assert first != second
    assert _read(client, first) is None
    assert _read(client, second)["name"] == "王大明"
    assert _rows() == 1


def test_a_double_submit_leaves_exactly_one_working_code(client):  # noqa: F811
    with ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(lambda _: _issue(client), range(4)))
    assert len(set(codes)) == 4
    assert sum(_read(client, code) is not None for code in codes) == 1


def test_an_expired_code_reads_nothing_and_is_deleted(client):  # noqa: F811
    code, other = _issue(client), _issue(client, 2)
    _sql("UPDATE trial_sessions SET expires_at = ? WHERE id = (SELECT MIN(id) FROM trial_sessions)",
         _past())
    # 只改試用的到期時間：兩邊任何一個過了都不能讀。
    assert [_read(client, c) is None for c in (code, other)].count(True) == 1
    assert _purge() == 1
    _sql("UPDATE trial_contacts SET expires_at = ?", _past())
    assert _read(client, code) is None and _read(client, other) is None
    assert _purge() == 1
    assert _rows() == 0 and _purge() == 0


def test_contacts_that_ended_while_the_service_was_down_are_deleted_at_startup(client):  # noqa: F811
    _issue(client)
    _sql("UPDATE trial_contacts SET expires_at = ?", _past())

    async def start_and_stop() -> None:
        task = asyncio.create_task(service.purge_contacts_loop(get_auth_runtime(), 3600))
        for _ in range(200):
            if _rows() == 0:
                break
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(start_and_stop())
    assert _rows() == 0


def test_the_cleanup_survives_a_failure(client, monkeypatch):  # noqa: F811
    calls = []

    def purge(_now):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return 0

    runtime = get_auth_runtime()
    monkeypatch.setattr(type(runtime.trials), "purge_contacts", lambda _self, now: purge(now))

    async def run() -> None:
        task = asyncio.create_task(service.purge_contacts_loop(runtime, 0.01))
        for _ in range(200):
            if len(calls) > 1:
                break
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(run())
    assert len(calls) > 1


def test_deleting_the_trial_deletes_the_contact_even_when_brain_fails(client, brain):  # noqa: F811
    created = _create(client, name=_NAME).json()
    brain.fail = {("DELETE", "projects")}
    assert _delete(client, created["trial_id"]) == "failed"
    assert _rows() == 0
    assert _read(client, created["contact_code"]) is None


def test_deleting_on_the_project_page_deletes_the_contact(client, brain):  # noqa: F811
    code = _issue(client)
    project = next(iter(brain.projects))
    assert client.request(
        "DELETE", "/api/v1/projects", headers=_bearer("ai360"), json={"project_id": project},
    ).status_code == 200
    assert _read(client, code) is None
    assert _rows() == 0


def test_a_disabled_key_ends_the_contact(client):  # noqa: F811
    code = _issue(client)
    _sql("UPDATE embed_keys SET disabled = 1")
    assert _read(client, code) is None
    assert _purge() == 1


def test_a_disabled_key_cannot_store_details_again(client):  # noqa: F811
    _issue(client)
    _sql("UPDATE embed_keys SET disabled = 1")
    _purge()
    assert _code(_create(client, name=_NAME)) == (410, "TRIAL_EXPIRED")
    assert _rows() == 0


def test_a_contact_that_cannot_be_stored_undoes_the_whole_creation(client, brain):  # noqa: F811
    _sql("CREATE TRIGGER broken BEFORE INSERT ON trial_contacts "
         "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    assert _code(_create(client, name=_NAME)) == (503, "TRIAL_UNAVAILABLE")
    assert brain.projects == {}
    with sqlite3.connect(get_auth_runtime().database.path) as connection:
        for table in ("trial_sessions", "embed_keys"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    _sql("DROP TRIGGER broken")
    assert _create(client, name=_NAME).status_code == 201


def test_wrong_guesses_do_not_lock_out_the_website_on_the_same_address(client):  # noqa: F811
    code = _issue(client)
    guesses = [client.post(_URL, json={"code": code}) for _ in range(21)]
    assert _code(guesses[0]) == (401, "SERVICE_UNAUTHORIZED")
    assert _code(guesses[-1]) == (429, "RATE_LIMITED")
    assert _read(client, code)["name"] == _NAME
    assert _create(client, 2).status_code == 201


def test_undoing_a_creation_removes_the_contact(client):  # noqa: F811
    runtime = get_auth_runtime()
    for n, removed in ((1, True), (2, False)):
        trial_id = _create(client, n, name=_NAME).json()["trial_id"]
        runtime.trials.abandon(trial_id, project_removed=removed)
        assert _rows() == 0


def test_a_failed_creation_leaves_no_contact(client, brain):  # noqa: F811
    brain.fail = {("POST", "projects")}
    assert _create(client, name=_NAME).status_code == 503
    assert _rows() == 0


def test_the_contact_stays_readable_through_an_upload(client, brain):  # noqa: F811
    created = _create(client, name=_NAME)
    key = _key(created)
    brain.fail = {("POST", "knowledge/reindex")}
    _upload(client, key, "note.md", "# 標題\n內容".encode())
    _wait(client, key, "failed")
    assert _read(client, created.json()["contact_code"])["name"] == _NAME


def test_closing_trials_keeps_issued_codes_readable(client):  # noqa: F811
    code = _issue(client)
    client.put("/api/v1/trial-projects/settings", headers=_bearer("admin"), json={"open": False})
    assert _read(client, code)["name"] == _NAME


def test_neither_files_nor_logs_hold_the_contact_or_the_code(client, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    details = {"name": _NAME, "email": "secret.person@example.com", "phone": "0987-654-321"}
    codes = [_issue(client, **details), _issue(client, **details)]
    _read(client, codes[1])
    _create(client, **{**details, "name": "壞\n名字"})
    client.post(_URL, headers=_AUTH, json={"code": codes[1], "extra": 1})
    path = get_auth_runtime().database.path
    files = [item for item in path.parent.iterdir() if item.name.startswith(path.name)]
    assert any(item.name.endswith("-wal") for item in files)
    stored = b"".join(item.read_bytes() for item in files)
    assert b"trial_contacts" in stored
    for secret in (*details.values(), "0987654321", *codes):
        assert secret.encode() not in stored
        assert secret not in caplog.text


def test_a_sealed_contact_only_opens_for_its_own_trial_and_code():
    code = contacts.new_code()
    sealed = contacts.seal(code, "trl_a", Contact("n", "p", "e", "c"))
    assert contacts.unseal(code, "trl_a", sealed) == Contact("n", "p", "e", "c")
    with pytest.raises(InvalidTag):
        contacts.unseal(code, "trl_b", sealed)
    with pytest.raises(InvalidTag):
        contacts.unseal(contacts.new_code(), "trl_a", sealed)
    assert "n" not in repr(Contact("n", "p", "e", "c")).removeprefix("Contact")


def test_a_swapped_ciphertext_reads_as_nothing(client):  # noqa: F811
    code = _issue(client)
    _sql("UPDATE trial_contacts SET ciphertext = x'00112233445566778899aabbccddeeff00'")
    assert _read(client, code) is None
