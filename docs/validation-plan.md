# Valt Validation Plan

**Date:** 2026-04-03
**Status:** Pre-release gate
**Covers:** vl-65 (local Docker validation) and customer readiness

---

## Purpose

Before any customer (starting with bloon) integrates with Valt, every path a customer would take must be validated against the real running server. Mocked unit tests prove the code is internally consistent. This plan proves the product works.

---

## Customer Journeys

### Journey 1: New User Onboarding (Happy Path)

A developer discovers Valt and wants to add cloud sync to their CLI tool.

| Step | Action | Expected Outcome |
|------|--------|-----------------|
| 1 | Visit valt.example.com, sign up | Registration succeeds, gets JWT |
| 2 | Create API key in dashboard | Gets `vlt_<key_id>_<secret>`, shown once |
| 3 | `pip install valt` | Installs SDK + CLI, no server deps pulled |
| 4 | `valt init` | Prompts for URL + key, validates both, writes config |
| 5 | First push (3 entries) | `created: 3`, entries visible in status |
| 6 | `valt status` | Shows 3 entries, correct producer/kind breakdown |
| 7 | `valt pull` | Returns the 3 entries with correct fields |
| 8 | `valt search "keyword"` | Finds matching entry with highlighted headline |
| 9 | Update an entry, push again | `updated: 1, skipped: 2` |
| 10 | Push same data again | `skipped: 3` (content-addressed dedup) |

### Journey 2: Second Device Sync

The same developer sets up a second machine.

| Step | Action | Expected Outcome |
|------|--------|-----------------|
| 1 | Install valt on device 2 | Same `pip install valt` |
| 2 | `valt init` with same API key | Validates and connects |
| 3 | `valt pull` from cursor 0 | Gets all entries from device 1 |
| 4 | Push new entry from device 2 | `created: 1` |
| 5 | Pull from device 1 | Gets the new entry from device 2 |

### Journey 3: SDK Integration (bloon pattern)

A CLI tool imports the SDK as a library.

| Step | Action | Expected Outcome |
|------|--------|-----------------|
| 1 | `from valt.client import Valt, Entry` | Import works, no server deps |
| 2 | `client = Valt(api_key=..., base_url=...)` | Client created |
| 3 | `client.sync.push(entries=[Entry(...)])` | Returns PushResponse with counts |
| 4 | `client.sync.pull(cursor=0)` | Returns PullResponse with entries |
| 5 | `for page in client.sync.iter_pull(...)` | Paginated iteration works |
| 6 | `client.sync.status()` | Returns SyncStatus with typed DeviceInfo |
| 7 | `client.search.query("term")` | Returns SearchResponse with SearchHit |
| 8 | `client.health()` | Returns version |

### Journey 4: Error Recovery

Things go wrong. The tool should handle them gracefully.

| Step | Action | Expected Outcome |
|------|--------|-----------------|
| 1 | Request with invalid API key | `ValtAuthError` (401), `retryable=False` |
| 2 | Request with expired/revoked key | `ValtAuthError` (401) |
| 3 | Push exceeding plan limit | `ValtPlanLimitError` (402) with limit/current/max |
| 4 | Push with missing required field | `ValtValidationError` (422) with field details |
| 5 | Push duplicate idempotency key, different body | `ValtConflictError` (409) |
| 6 | Rate limited request | `ValtRateLimitError` (429) with retry_after |
| 7 | Server down | `ValtConnectionError`, `retryable=True` |
| 8 | No config file | `ValtError` with friendly message |
| 9 | Malformed config JSON | `ValtError` with parse error |
| 10 | Missing api_key in config | `ValtError` with validation message |

### Journey 5: Data Lifecycle

Entries have a full lifecycle.

| Step | Action | Expected Outcome |
|------|--------|-----------------|
| 1 | Push entry | Created, visible in pull and search |
| 2 | Update entry (same producer+source_id, new content) | Updated, old content replaced |
| 3 | Soft-delete entry (is_deleted=true) | Deleted count incremented |
| 4 | Pull includes tombstone | `is_deleted=true` visible in pull |
| 5 | Status count decreases | Deleted entry excluded from count |
| 6 | Search excludes deleted | Tombstoned entry not in search results |

### Journey 6: Multi-Producer Isolation

Multiple tools share one Valt account.

| Step | Action | Expected Outcome |
|------|--------|-----------------|
| 1 | Push entries with producer="bloon" | Created |
| 2 | Push entries with producer="gcal" | Created |
| 3 | Pull with producer filter "bloon" | Only bloon entries returned |
| 4 | Search with producer filter "gcal" | Only gcal results |
| 5 | Status shows both producers | Breakdown by producer in status |

---

## Validation Levels

### Level 1: Unit Tests (already done, 142 passing)
- Mocked httpx responses
- Exception hierarchy
- Config loading/saving
- Cursor store
- CLI command rendering

### Level 2: Docker Stack Smoke Test (vl-65)
- Docker build succeeds
- Postgres healthy, migrations run
- Health endpoint responds
- Auth flow: register, login, create API key
- Sync: push, pull, status, search
- Interactive QA script: `/tmp/run-valt-stack-qa.sh`

### Level 3: SDK-vs-Server Integration (new)
- Real SDK client hitting real FastAPI+Postgres
- Covers Journey 1, 3, 4, 5, 6
- Runs as part of CI (ASGITransport, no Docker needed)

### Level 4: Cross-Device Validation
- Two separate SDK clients, same API key
- Push from client A, pull from client B
- Covers Journey 2
- Requires Docker (two processes against same server)

### Level 5: Soak Test (pre-production)
- Sustained push/pull cycles over hours
- Verify no connection leaks, cursor drift, or data corruption
- Measure latency under load

---

## Pass Criteria for bloon Integration

All of the following must be true before bloon's cloud commands are built:

- [ ] Level 2 complete: Docker stack QA script passes
- [ ] Level 3 complete: SDK integration tests in CI
- [ ] Journeys 1, 3, 4, 5 validated against real server
- [ ] Dockerfile builds cleanly with split pyproject.toml
- [ ] No known P0 or P1 bugs in sync or auth paths
