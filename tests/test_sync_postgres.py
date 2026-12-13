"""Opt-in HTTP round trips against PostgreSQL. Set VALT_TEST_DATABASE_URL to a disposable local PostgreSQL.

Each test drives the served app over HTTP against a freshly migrated
database: real registration, sessions, API keys, push, pull, status and
search, with no mocked queries.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from tests.test_maintenance_postgres import postgres as postgres
from valt.server.config import get_settings
from valt.server.database import get_api_key_session_factory, get_db
from valt.server.models import ApiKey, SyncIdempotency, Tenant, User

PASSWORD = "example-password"
PUSH = "/api/v1/sync/push"
PULL = "/api/v1/sync/pull"
STATUS = "/api/v1/sync/status"
SEARCH = "/api/v1/search"


@dataclass
class Account:
    email: str
    tenant_id: str
    schema: str
    key_id: str
    headers: dict[str, str]


@pytest.fixture
async def served(postgres, app, client):
    """The served app bound to the migrated database, and its session factory."""
    sessions, _ = postgres

    async def get_session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_api_key_session_factory] = lambda: sessions
    return client, sessions


async def _register(client: AsyncClient, sessions, email: str) -> Account:
    """Register an account and create an API key for it over HTTP."""
    registered = await client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert registered.status_code == 201, registered.text
    token = registered.json()["access_token"]
    created = await client.post(
        "/api/v1/auth/api-keys", json={"name": "Example key"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert created.status_code == 201, created.text
    key = created.json()
    async with sessions() as db:
        tenant = (
            await db.execute(select(Tenant).join(User, User.id == Tenant.owner_id).where(User.email == email))
        ).scalar_one()
    return Account(
        email=email,
        tenant_id=tenant.id,
        schema=tenant.schema_name,
        key_id=key["key_id"],
        headers={"Authorization": f"Bearer {key['full_key']}"},
    )


@pytest.fixture
async def account(served) -> Account:
    client, sessions = served
    return await _register(client, sessions, "user@example.com")


def _entry(source_id: str, content: str = "example content", **fields: object) -> dict[str, object]:
    return {"producer": "example", "kind": "note", "source_id": source_id, "content": content, **fields}


def _counts(created: int = 0, updated: int = 0, skipped: int = 0, deleted: int = 0) -> dict[str, int]:
    return {"created": created, "updated": updated, "skipped": skipped, "deleted": deleted}


async def _push(client: AsyncClient, account: Account, *entries: dict[str, object], **extra: object) -> dict:
    response = await client.post(PUSH, json={"entries": list(entries), **extra}, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _pull(client: AsyncClient, account: Account, **params: object) -> dict:
    response = await client.get(PULL, params=params, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _pull_all(client: AsyncClient, account: Account, **params: object) -> dict[str, dict]:
    """Every entry after the cursor, keyed by source_id."""
    entries: dict[str, dict] = {}
    cursor = params.pop("cursor", 0)
    while True:
        page = await _pull(client, account, cursor=cursor, limit=1000, **params)
        entries.update({entry["source_id"]: entry for entry in page["entries"]})
        cursor = page["next_cursor"]
        if not page["has_more"]:
            return entries


async def _status(client: AsyncClient, account: Account) -> dict:
    response = await client.get(STATUS, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _search(client: AsyncClient, account: Account, **params: object) -> dict:
    response = await client.get(SEARCH, params=params, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# Registration, login and API keys
# ---------------------------------------------------------------------------


async def test_registration_login_and_api_key_round_trip(served, monkeypatch) -> None:
    client, sessions = served
    monkeypatch.setenv("REGISTRATION_ENABLED", "false")
    get_settings.cache_clear()

    first = await client.post("/api/v1/auth/register", json={"email": "User@Example.com", "password": PASSWORD})
    assert first.status_code == 201, first.text
    assert first.json()["token_type"] == "bearer"
    assert "valt_session" in first.cookies

    closed = await client.post("/api/v1/auth/register", json={"email": "second@example.com", "password": PASSWORD})
    assert closed.status_code == 403
    assert closed.json()["detail"] == "Registration is currently disabled"
    async with sessions() as db:
        assert list(await db.scalars(select(User.email))) == ["user@example.com"]
        tenant = (await db.scalars(select(Tenant))).one()
        assert await db.scalar(select(func.to_regnamespace(tenant.schema_name))) is not None

    wrong = await client.post("/api/v1/auth/login", json={"email": "user@example.com", "password": "wrong-password"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == "Invalid email or password"
    login = await client.post("/api/v1/auth/login", json={"email": "USER@example.com", "password": PASSWORD})
    assert login.status_code == 200, login.text
    session = {"Authorization": f"Bearer {login.json()['access_token']}"}

    created = await client.post("/api/v1/auth/api-keys", json={"name": "Example key"}, headers=session)
    assert created.status_code == 201, created.text
    assert created.headers["Cache-Control"] == "no-store"
    key = created.json()
    assert key["name"] == "Example key"
    assert key["last_used_at"] is None
    assert key["full_key"].startswith(f"vlt_{key['key_id']}_")

    listed = await client.get("/api/v1/auth/api-keys", headers=session)
    assert listed.status_code == 200
    assert [(item["id"], item["key_id"], item["name"]) for item in listed.json()] == [
        (key["id"], key["key_id"], "Example key")
    ]
    assert "full_key" not in listed.json()[0]

    api_headers = {"Authorization": f"Bearer {key['full_key']}"}
    status = await client.get(STATUS, headers=api_headers)
    assert status.status_code == 200, status.text
    assert status.json() == {
        "total_entries": 0,
        "entries_by_producer": {},
        "entries_by_kind": {},
        "highest_change_seq": 0,
    }
    async with sessions() as db:
        stored = (await db.scalars(select(ApiKey))).one()
        assert stored.tenant_id == tenant.id
        assert stored.last_used_at is not None

    forged = {"Authorization": f"Bearer vlt_{key['key_id']}_wrongsecret"}
    assert (await client.get(STATUS, headers=forged)).status_code == 401
    # A session token is not an API key.
    assert (await client.get(STATUS, headers=session)).status_code == 401


async def test_concurrent_first_registrations_create_one_account(served, monkeypatch) -> None:
    client, sessions = served
    monkeypatch.setenv("REGISTRATION_ENABLED", "false")
    get_settings.cache_clear()

    emails = [f"user{i}@example.com" for i in range(4)]
    responses = await asyncio.gather(
        *(client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD}) for email in emails)
    )
    assert sorted(response.status_code for response in responses) == [201, 403, 403, 403]
    (winner,) = [email for email, response in zip(emails, responses, strict=True) if response.status_code == 201]
    async with sessions() as db:
        assert list(await db.scalars(select(User.email))) == [winner]
        assert await db.scalar(select(func.count()).select_from(Tenant)) == 1


# ---------------------------------------------------------------------------
# Push
# ---------------------------------------------------------------------------


async def test_push_entry_lifecycle(served, account) -> None:
    client, _ = served

    assert await _push(client, account, _entry("pd-1", metadata={"done": False, "count": 1}), _entry("pd-2")) == (
        _counts(created=2)
    )
    pulled = await _pull(client, account)
    assert pulled["has_more"] is False
    first, second = pulled["entries"]
    assert (first["source_id"], first["version"], first["metadata"]) == ("pd-1", 1, {"done": False, "count": 1})
    assert (second["source_id"], second["metadata"]) == ("pd-2", None)
    assert first["change_seq"] < second["change_seq"] == pulled["next_cursor"]
    cursor = pulled["next_cursor"]

    # Same content, kind and metadata (1.0 equals 1 in JSONB): nothing to store.
    unchanged = _entry("pd-1", metadata={"count": 1.0, "done": False})
    assert await _push(client, account, unchanged, _entry("pd-2")) == _counts(skipped=2)
    assert (await _pull(client, account, cursor=cursor))["entries"] == []

    # false and 0 are different JSON values.
    assert await _push(client, account, _entry("pd-1", metadata={"done": 0, "count": 1})) == _counts(updated=1)
    (changed,) = (await _pull(client, account, cursor=cursor))["entries"]
    assert changed["metadata"] == {"done": 0, "count": 1}
    assert changed["version"] == 2
    assert changed["id"] == first["id"]
    assert changed["created_at"] == first["created_at"]
    assert changed["change_seq"] > cursor
    cursor = changed["change_seq"]

    assert await _push(client, account, _entry("pd-1", "edited content", metadata={"done": 0, "count": 1})) == (
        _counts(updated=1)
    )
    (edited,) = (await _pull(client, account, cursor=cursor))["entries"]
    assert (edited["content"], edited["version"]) == ("edited content", 3)
    cursor = edited["change_seq"]

    assert await _push(
        client, account, _entry("pd-1", "edited content", kind="task", metadata={"done": 0, "count": 1})
    ) == (_counts(updated=1))
    (rekinded,) = (await _pull(client, account, cursor=cursor))["entries"]
    assert (rekinded["kind"], rekinded["version"], rekinded["id"]) == ("task", 4, first["id"])
    cursor = rekinded["change_seq"]

    tombstone = _entry("pd-2", "", is_deleted=True)
    assert await _push(client, account, tombstone) == _counts(deleted=1)
    (deleted,) = (await _pull(client, account, cursor=cursor))["entries"]
    assert (deleted["is_deleted"], deleted["version"], deleted["content"]) == (True, 2, "example content")
    cursor = deleted["change_seq"]
    assert await _push(client, account, tombstone) == _counts(skipped=1)
    assert (await _pull(client, account, cursor=cursor))["entries"] == []
    assert (await _status(client, account))["total_entries"] == 1

    # A live push with the original content brings the tombstoned row back.
    assert await _push(client, account, _entry("pd-2")) == _counts(updated=1)
    (resurrected,) = (await _pull(client, account, cursor=cursor))["entries"]
    assert (resurrected["is_deleted"], resurrected["version"], resurrected["id"]) == (False, 3, second["id"])
    assert resurrected["content"] == "example content"

    final = await _pull(client, account)
    assert [(e["source_id"], e["kind"], e["is_deleted"]) for e in final["entries"]] == [
        ("pd-1", "task", False),
        ("pd-2", "note", False),
    ]
    assert final["next_cursor"] == resurrected["change_seq"]
    assert (await _status(client, account))["total_entries"] == 2


async def test_push_idempotent_replay_and_conflict(served, account) -> None:
    client, sessions = served
    body = {"entries": [_entry("pd-1")], "idempotency_key": "example-request"}

    first = await client.post(PUSH, json=body, headers=account.headers)
    assert first.status_code == 200, first.text
    assert first.json() == _counts(created=1)

    assert await _push(client, account, _entry("pd-1", "edited content")) == _counts(updated=1)
    (edited,) = (await _pull(client, account))["entries"]

    # The replay returns the stored response and does not reapply the batch.
    replay = await client.post(PUSH, json=body, headers=account.headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == _counts(created=1)
    replay = await client.post(
        PUSH, json={"entries": body["entries"]}, headers={**account.headers, "Idempotency-Key": "example-request"}
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == _counts(created=1)
    assert (await _pull(client, account))["entries"] == [edited]

    conflict = await client.post(
        PUSH, json={**body, "entries": [_entry("pd-1", "other content")]}, headers=account.headers
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "Idempotency key reused with different request body"
    assert (await _pull(client, account))["entries"] == [edited]

    async with sessions() as db:
        record = (await db.scalars(select(SyncIdempotency))).one()
        assert (record.tenant_id, record.key_id) == (account.tenant_id, account.key_id)
        assert record.response_json == _counts(created=1)


async def test_failed_push_rolls_back_fully(served, account, app) -> None:
    from valt.server.main import build_asgi_app

    client, sessions = served
    assert await _push(client, account, _entry("pd-1")) == _counts(created=1)
    before = await _pull(client, account)
    before_status = await _status(client, account)

    async with sessions.begin() as db:
        await db.execute(
            text(
                "CREATE FUNCTION public.example_reject() RETURNS trigger AS $$ BEGIN "
                "IF NEW.source_id = 'pd-fail' THEN RAISE EXCEPTION 'example failure'; END IF; "
                "RETURN NEW; END $$ LANGUAGE plpgsql"
            )
        )
        await db.execute(
            text(
                f"CREATE TRIGGER example_reject BEFORE INSERT OR UPDATE ON {account.schema}.entries "
                "FOR EACH ROW EXECUTE FUNCTION public.example_reject()"
            )
        )

    # The failing entry comes last, after an update and an insert have run.
    body = {
        "entries": [_entry("pd-1", "edited content"), _entry("pd-2"), _entry("pd-fail")],
        "idempotency_key": "example-request",
    }
    transport = ASGITransport(app=build_asgi_app(app), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as failing:
        response = await failing.post(PUSH, json=body, headers=account.headers)
    assert response.status_code == 500

    assert await _pull(client, account) == before
    assert await _status(client, account) == before_status
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(SyncIdempotency)) == 0
        count = await db.scalar(text(f"SELECT COUNT(*) FROM {account.schema}.entries"))
        assert count == 1

    async with sessions.begin() as db:
        await db.execute(text(f"DROP TRIGGER example_reject ON {account.schema}.entries"))
    # The key was never recorded, so the retry applies the batch.
    retry = await client.post(PUSH, json=body, headers=account.headers)
    assert retry.status_code == 200, retry.text
    assert retry.json() == _counts(created=2, updated=1)
    entries = await _pull_all(client, account)
    assert {source_id: entry["content"] for source_id, entry in entries.items()} == {
        "pd-1": "edited content",
        "pd-2": "example content",
        "pd-fail": "example content",
    }


# ---------------------------------------------------------------------------
# Pull
# ---------------------------------------------------------------------------


async def test_pull_paginates_with_cursor(served, account) -> None:
    client, _ = served
    total = 250
    pushed = [_entry(f"pd-{i}", f"content {i}") for i in range(total)]
    assert await _push(client, account, *pushed) == _counts(created=total)

    pages = []
    cursor = 0
    while True:
        page = await _pull(client, account, cursor=cursor)
        pages.append(page)
        if page["entries"]:
            assert page["next_cursor"] == page["entries"][-1]["change_seq"]
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert [len(page["entries"]) for page in pages] == [100, 100, 50]
    assert [page["has_more"] for page in pages] == [True, True, False]
    entries = [entry for page in pages for entry in page["entries"]]
    seqs = [entry["change_seq"] for entry in entries]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == total
    assert [entry["source_id"] for entry in entries] == [entry["source_id"] for entry in pushed]

    # A page that ends exactly at the last entry reports no more.
    exact = await _pull(client, account, cursor=pages[1]["next_cursor"], limit=50)
    assert (len(exact["entries"]), exact["has_more"], exact["next_cursor"]) == (50, False, seqs[-1])
    short = await _pull(client, account, cursor=pages[1]["next_cursor"], limit=49)
    assert (len(short["entries"]), short["has_more"], short["next_cursor"]) == (49, True, seqs[-2])

    # Pulling at the end returns nothing and keeps the cursor.
    end = await _pull(client, account, cursor=cursor)
    assert end == {"entries": [], "next_cursor": cursor, "has_more": False}

    # Later changes arrive after the cursor in change order.
    assert await _push(client, account, _entry("pd-7", "edited"), _entry("pd-3", "", is_deleted=True)) == _counts(
        updated=1, deleted=1
    )
    later = await _pull(client, account, cursor=cursor)
    assert [(entry["source_id"], entry["is_deleted"]) for entry in later["entries"]] == [
        ("pd-7", False),
        ("pd-3", True),
    ]
    assert later["has_more"] is False
    assert later["next_cursor"] > cursor


async def test_pull_detects_rewound_cursor_and_resyncs(served, account) -> None:
    client, sessions = served
    await _push(client, account, _entry("pd-1"), _entry("pd-2", "", is_deleted=True))
    before = await _pull(client, account)
    await _push(client, account, _entry("pd-3"))
    saved_cursor = (await _pull(client, account))["next_cursor"]
    assert saved_cursor > before["next_cursor"]

    # Recreate the rows and sequence state of the earlier backup.
    async with sessions() as db:
        await db.execute(text(f"DELETE FROM {account.schema}.entries WHERE source_id = 'pd-3'"))
        await db.execute(text(f"ALTER SEQUENCE {account.schema}.change_seq RESTART WITH {before['next_cursor'] + 1}"))
        await db.commit()

    for filters in ({}, {"producers": "example", "kinds": "note"}):
        response = await client.get(PULL, params={"cursor": saved_cursor, **filters}, headers=account.headers)
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "stale_cursor"
        assert await _pull(client, account, cursor=0, **filters) == before

    # A filter with no matches still accepts a cursor within the tenant's range.
    filtered = await _pull(client, account, cursor=before["next_cursor"], producers="missing")
    assert filtered == {"entries": [], "next_cursor": before["next_cursor"], "has_more": False}


async def test_pull_filters_by_producer_and_kind(served, account) -> None:
    client, _ = served
    entries = [
        _entry(f"pd-{producer}-{kind}-{i}", producer=producer, kind=kind)
        for producer in ("example", "second", "third")
        for kind in ("note", "task")
        for i in range(2)
    ]
    assert await _push(client, account, *entries) == _counts(created=12)

    def pairs(page: dict) -> set[tuple[str, str]]:
        return {(entry["producer"], entry["kind"]) for entry in page["entries"]}

    second = await _pull(client, account, producers="second")
    assert len(second["entries"]) == 4
    assert pairs(second) == {("second", "note"), ("second", "task")}
    tasks = await _pull(client, account, kinds="task")
    assert len(tasks["entries"]) == 6
    assert pairs(tasks) == {("example", "task"), ("second", "task"), ("third", "task")}
    both = await _pull(client, account, producers=" example , third ", kinds="note")
    assert len(both["entries"]) == 4
    assert pairs(both) == {("example", "note"), ("third", "note")}
    assert (await _pull(client, account, producers="missing"))["entries"] == []

    # Filtered pages advance the cursor over matching rows only.
    first = await _pull(client, account, kinds="note", limit=4)
    assert (len(first["entries"]), first["has_more"]) == (4, True)
    rest = await _pull(client, account, kinds="note", limit=4, cursor=first["next_cursor"])
    assert (len(rest["entries"]), rest["has_more"]) == (2, False)
    assert [e["source_id"] for e in first["entries"] + rest["entries"]] == [
        e["source_id"] for e in entries if e["kind"] == "note"
    ]


# ---------------------------------------------------------------------------
# Status and search
# ---------------------------------------------------------------------------


async def test_status_counts_live_entries(served, account) -> None:
    client, _ = served
    assert await _push(
        client,
        account,
        _entry("pd-1"),
        _entry("pd-2", kind="task"),
        _entry("pd-3", producer="second", kind="task"),
        _entry("pd-4", producer="second"),
    ) == _counts(created=4)
    assert await _push(client, account, _entry("pd-4", "", producer="second", is_deleted=True)) == _counts(deleted=1)
    highest = (await _pull(client, account))["next_cursor"]

    assert await _status(client, account) == {
        "total_entries": 3,
        "entries_by_producer": {"example": 2, "second": 1},
        "entries_by_kind": {"note": 1, "task": 2},
        "highest_change_seq": highest,
    }


async def test_search_full_text(served, account) -> None:
    client, _ = served
    assert await _push(
        client,
        account,
        _entry("pd-1", "Planting apples in the orchard", metadata={"tag": "example"}),
        _entry("pd-2", "An apple a day", kind="task"),
        _entry("pd-3", "Pears and plums", producer="second"),
        _entry("pd-4", "Apple pie recipe", producer="second"),
        _entry("pd-5", "Deleted apple notes"),
    ) == _counts(created=5)
    assert await _push(client, account, _entry("pd-5", "", is_deleted=True)) == _counts(deleted=1)

    found = await _search(client, account, q="apple")
    assert found["total"] == 3
    assert {result["source_id"] for result in found["results"]} == {"pd-1", "pd-2", "pd-4"}
    by_id = {result["source_id"]: result for result in found["results"]}
    assert by_id["pd-1"]["metadata"] == {"tag": "example"}
    assert by_id["pd-1"]["content"] == "Planting apples in the orchard"
    assert "<b>apples</b>" in by_id["pd-1"]["headline"]
    assert by_id["pd-2"]["metadata"] is None

    limited = await _search(client, account, q="apple", limit=1)
    assert (len(limited["results"]), limited["total"]) == (1, 3)
    produced = await _search(client, account, q="apple", producers="second")
    assert [(r["source_id"], r["producer"]) for r in produced["results"]] == [("pd-4", "second")]
    assert produced["total"] == 1
    kinded = await _search(client, account, q="apple", kinds="task")
    assert [r["source_id"] for r in kinded["results"]] == ["pd-2"]
    # Every query term must match.
    both_terms = await _search(client, account, q="plums pears")
    assert [(r["source_id"], r["content"]) for r in both_terms["results"]] == [("pd-3", "Pears and plums")]
    assert (await _search(client, account, q="plums apple"))["total"] == 0
    assert await _search(client, account, q="banana") == {"results": [], "total": 0}

    # Search follows edits.
    assert await _push(client, account, _entry("pd-3", "Bananas only", producer="second")) == _counts(updated=1)
    assert (await _search(client, account, q="pears"))["total"] == 0
    assert [r["source_id"] for r in (await _search(client, account, q="banana"))["results"]] == ["pd-3"]


# ---------------------------------------------------------------------------
# Tenant isolation
# ---------------------------------------------------------------------------


async def test_tenants_are_isolated(served) -> None:
    client, sessions = served
    one = await _register(client, sessions, "user@example.com")
    two = await _register(client, sessions, "second@example.com")
    assert one.schema != two.schema

    shared = "example-request"
    assert await _push(client, one, _entry("pd-1", "first tenant apple"), idempotency_key=shared) == _counts(created=1)
    # Same identity and idempotency key in another tenant: independent, no 409.
    assert await _push(client, two, _entry("pd-1", "second tenant pear"), idempotency_key=shared) == _counts(created=1)
    assert await _push(client, two, _entry("pd-2", "second tenant only")) == _counts(created=1)

    one_entries = await _pull_all(client, one)
    two_entries = await _pull_all(client, two)
    assert {k: v["content"] for k, v in one_entries.items()} == {"pd-1": "first tenant apple"}
    assert {k: v["content"] for k, v in two_entries.items()} == {
        "pd-1": "second tenant pear",
        "pd-2": "second tenant only",
    }
    assert one_entries["pd-1"]["id"] != two_entries["pd-1"]["id"]
    assert (await _status(client, one))["total_entries"] == 1
    assert (await _status(client, two))["total_entries"] == 2
    assert (await _search(client, one, q="pear"))["total"] == 0
    assert (await _search(client, two, q="apple"))["total"] == 0
    assert [r["source_id"] for r in (await _search(client, two, q="pear"))["results"]] == ["pd-1"]

    # Deleting and editing in one tenant leaves the other untouched.
    assert await _push(client, two, _entry("pd-1", "", is_deleted=True)) == _counts(deleted=1)
    assert await _push(client, two, _entry("pd-2", "edited")) == _counts(updated=1)
    assert await _pull_all(client, one) == one_entries
    assert (await _status(client, one))["total_entries"] == 1

    # Each tenant's change sequence is its own.
    assert (await _status(client, one))["highest_change_seq"] == one_entries["pd-1"]["change_seq"]

    async with sessions() as db:
        records = list(await db.execute(select(SyncIdempotency.tenant_id, SyncIdempotency.key_id)))
    assert sorted(records) == sorted([(one.tenant_id, one.key_id), (two.tenant_id, two.key_id)])


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


async def test_concurrent_pushes_to_one_source_id(served, account) -> None:
    client, _ = served
    contents = [f"version {i}" for i in range(5)]
    responses = await asyncio.gather(
        *(
            client.post(PUSH, json={"entries": [_entry("pd-1", content)]}, headers=account.headers)
            for content in contents
        )
    )
    assert [response.status_code for response in responses] == [200] * len(contents)
    results = [response.json() for response in responses]
    assert sum(result["created"] for result in results) == 1
    assert sum(result["updated"] for result in results) == len(contents) - 1
    assert sum(result["skipped"] + result["deleted"] for result in results) == 0

    (entry,) = (await _pull(client, account))["entries"]
    assert entry["version"] == len(contents)
    assert entry["content"] in contents
    async with served[1]() as db:
        stored = (await db.execute(text(f"SELECT content, content_hash FROM {account.schema}.entries"))).one()
    assert stored.content_hash == hashlib.sha256(stored.content.encode()).hexdigest()


async def test_concurrent_retries_share_one_idempotency_key(served, account) -> None:
    client, sessions = served
    body = {"entries": [_entry("pd-1"), _entry("pd-2")], "idempotency_key": "example-request"}
    responses = await asyncio.gather(*(client.post(PUSH, json=body, headers=account.headers) for _ in range(5)))
    assert [(response.status_code, response.json()) for response in responses] == [(200, _counts(created=2))] * 5

    entries = (await _pull(client, account))["entries"]
    assert [(entry["source_id"], entry["version"]) for entry in entries] == [("pd-1", 1), ("pd-2", 1)]
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(SyncIdempotency)) == 1

    # Different bodies racing on one fresh key: one applies, the rest conflict.
    bodies = [{"entries": [_entry("pd-3", f"content {i}")], "idempotency_key": "example-race"} for i in range(4)]
    raced = await asyncio.gather(*(client.post(PUSH, json=b, headers=account.headers) for b in bodies))
    assert sorted(response.status_code for response in raced) == [200, 409, 409, 409]
    (winner,) = [i for i, response in enumerate(raced) if response.status_code == 200]
    assert raced[winner].json() == _counts(created=1)
    entries = await _pull_all(client, account)
    assert (entries["pd-3"]["content"], entries["pd-3"]["version"]) == (f"content {winner}", 1)
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(SyncIdempotency)) == 2
