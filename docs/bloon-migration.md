# bloon Migration to Valt

**Date:** 2026-04-02
**Status:** Implemented. Success Criteria verified 2026-10-19 against the bloon
client with task content sync; see that section for amendments.

---

## Current State

bloon stores tasks in a SQLite database (`bloon.db`) synced across machines via Dropbox symlinks. This works but is fragile:

- Dropbox sync can corrupt SQLite (concurrent writes from multiple machines)
- No real-time sync (Dropbox has variable lag)
- No search across tasks from other machines
- No API for remote access (e.g., from mobile)
- No audit trail of changes

---

## Target State

bloon uses Valt's API for cloud sync:

```
bloon cloud setup              # one-time: authenticate with Valt
bloon cloud push               # push local task changes to Valt
bloon cloud pull               # pull remote changes to local
bloon cloud status             # show sync health
bloon cloud search <query>     # search tasks across all devices
```

Under the hood, bloon serializes tasks as Valt entries:
- `producer`: "bloon"
- `kind`: "task"
- `source_id`: the task's UUID. (Originally the friendly ID; changed because
  two offline machines can mint the same friendly ID for different tasks.)
- `schema_version`: 1 (incremented when bloon's task schema changes)
- `content`: JSON-serialized task (title, status, priority, done_when, etc.)
- `metadata`: `{"project": "bloon", "status": "open", "priority": 3}`

---

## Sync State Machine

Each task on a given device is in one of these states:

| State | Meaning | Transition |
|-------|---------|------------|
| `clean` | Local matches server | Push/pull changes nothing |
| `dirty_local` | Local edit not yet pushed | Push moves to `clean` |
| `dirty_remote` | Server has newer version (discovered on pull) | Pull applies, moves to `clean` |
| `conflict` | Both local and remote changed since last sync | LWW resolves (server wins), moves to `clean` |
| `deleted_local` | Locally deleted, not yet pushed | Push tombstone, moves to `clean` |
| `deleted_remote` | Server sent tombstone on pull | Apply local delete, moves to `clean` |
| `needs_full_resync` | Cursor is stale (missed tombstone window) | Pull with cursor=0, rebuild local state |

**Conflict resolution (v1):** Server wins (last-write-wins by server receive order). If a pull returns a newer version of a task that was also edited locally, the remote version overwrites the local. This is acceptable for bloon's typical single-user, sequential-edit pattern. If needed later, the client could prompt the user on conflict.

---

## Migration Steps

### 1. Valt account setup
- Sign up at valt.example.com (or self-hosted instance)
- Create API key
- `bloon cloud setup` stores server URL + API key in bloon config dir

### 2. Initial sync
- `bloon cloud push` serializes ALL tasks from bloon.db as entries and pushes to Valt
- Each task gets `producer="bloon"`, `source_id` matching its bloon ID
- Idempotent: re-running push with unchanged tasks is a no-op (content_hash match)
- After initial push, bloon stores the returned `change_seq` as its sync cursor

### 3. Ongoing sync
- **Auto-push:** After each `bloon edit`, `bloon add`, `bloon done`: push changed tasks if cloud is configured. On failure, queue for retry (max 3 retries with exponential backoff).
- **Pull on startup:** `bloon cloud pull` fetches changes since last cursor. Apply remote updates to local DB. Advance cursor after successful processing.
- **Deletes:** When a task is deleted locally (`bloon delete`), push a tombstone (`is_deleted=true`). When a tombstone is received on pull, delete the local task.

### 4. Dropbox removal
- Once cloud sync is verified stable (1-2 weeks), remove Dropbox symlink
- bloon.db stays local (SQLite is the working copy)
- Valt is the sync/backup layer, not the primary data store

---

## Edge Cases

### Offline edits from multiple devices
Two devices edit the same task while offline, then both push.
- Device A pushes first: server accepts, assigns change_seq N.
- Device B pushes second: server overwrites (LWW), assigns change_seq N+1.
- Device A pulls: gets Device B's version at seq N+1. Device A's edit is lost.
- Acceptable for v1 (single user, sequential edits are the norm).

### Failed auto-push
- Push fails (network error, server down): queue the push for retry.
- Store pending pushes in a local queue table in bloon.db.
- Retry on next bloon command invocation or explicit `bloon cloud push`.
- Max 3 retries with exponential backoff. After that, warn the user.

### Pull applies over unpushed local edits
- Before pulling, check for dirty_local tasks.
- If a pulled entry conflicts with a dirty_local task: server version wins, local edit is discarded with a warning to the user.
- Alternative (v2): prompt user to choose which version to keep.

### Stale cursor (missed tombstone window)
- If `bloon cloud pull` returns an error indicating the cursor is too old (all tombstones have been purged), the client must full-resync: cursor=0, pull everything, rebuild local state.
- bloon detects this via an explicit error code from the server.

### Schema evolution
- When bloon adds new fields to its task model (e.g., adding `tags`), it increments `schema_version` on pushed entries.
- Old entries with `schema_version=1` are still valid; bloon applies defaults for missing fields on deserialize.
- The server does not validate content structure. Schema compatibility is the client's responsibility.

### Corrupted local state
- If bloon.db is corrupted or lost, `bloon cloud pull` with cursor=0 rebuilds from server.
- This is the "Dropbox replacement" guarantee: server is the authoritative backup.

---

## bloon Code Changes Needed

1. **New `cloud` command group** in bloon CLI
2. **Config storage** for Valt server URL + API key (in bloon config dir, `~/.config/bloon/cloud.json`)
3. **Serializer** to convert bloon Task objects to Valt entry format (producer, kind, source_id, content, metadata, schema_version)
4. **Deserializer** to convert Valt entries back to bloon Tasks (handle schema_version differences)
5. **Sync cursor tracking** stored in bloon.db (table: `cloud_state`, columns: `key`, `value`)
6. **Push queue** for failed pushes (table: `cloud_push_queue`, columns: `task_id`, `retries`, `next_retry_at`)
7. **Auto-push hook** after write operations (configurable, off by default initially)

---

## Entry Schema for Tasks

```json
{
  "producer": "bloon",
  "kind": "task",
  "source_id": "bl-42",
  "schema_version": 1,
  "content": "{\"id\": \"bl-42\", \"title\": \"Fix search indexing\", \"status\": \"open\", \"priority\": 3, \"project\": \"bloon\", \"created_at\": \"2026-03-15T10:00:00Z\", \"done_when\": [\"FTS index on tags column\", \"Search under 100ms\"]}",
  "metadata": {
    "project": "bloon",
    "status": "open",
    "priority": 3,
    "parent_id": "bl-40"
  }
}
```

The `metadata` fields enable server-side filtering without parsing `content`. Search queries match against `content` via FTS.

## Content kinds

Task rows are not the whole database. Comments, references, links, move
aliases, attachment links and attachment bytes travel as their own kinds under
the same producer: `comment`, `ref`, `link`, `alias`, `task_attachment`,
`attachment` and `attachment_chunk`. Entries are unique per
`(producer, source_id)` regardless of kind, so each content `source_id` is
prefixed with its kind (`comment:<uuid>`, `attachment:<sha256>`, ...). The
client documents the details in bloon's `docs/cloud-sync.md`.

Server impact: none required. Kinds are free-form, `source_id` stays under 255
characters, and attachment bytes are hex encoded and chunked so each entry
stays under the 1 MB content limit. Hex is chosen because the search trigger
builds a `tsvector` over every entry's content: base64 would yield thousands of
junk lexemes per blob and can exceed Postgres' 1 MB `tsvector` limit, while a
hex run is one over-long token that Postgres skips.

Optional server follow-ups, not blocking:

- Skip `search_vector` for `attachment` and `attachment_chunk` entries, which
  are never useful search results.
- The push handler recomputes tenant usage with a `SUM(octet_length(content))`
  over every live entry on each push. With attachment bytes stored, that scan
  grows with the blob volume; an incremental counter would keep pushes flat.

---

## Success Criteria

Verified 2026-10-19 against the bloon client's content-sync change. Evidence is
bloon's test suite (`tests/test_cloud_content_sync.py` runs the real client
against an in-process server with this server's upsert, tombstone and paging
rules). Amendments are marked.

- [x] `bloon cloud push` successfully pushes all tasks to Valt. It also pushes
  queued content, paced to the push rate limit.
- [x] `bloon cloud pull` on a fresh machine restores all tasks, and since the
  content kinds landed, their comments, references, links, aliases and
  attachments.
- [ ] ~~`bloon cloud search "keyword"` returns matching tasks~~ **Dropped from
  this migration.** The bloon CLI never shipped a `cloud search` command; local
  `bloon search` covers the use. Server-side search remains available to other
  clients.
- [x] Round-trip fidelity: push from machine A, pull to machine B, all fields
  match. **Amended:** "all fields" means every synced table (tasks, comments,
  refs, links, aliases, attachment links, attachment bytes) compares equal.
  Known exception: five task-row columns (`session_id`, `session_source`,
  `state_reason`, `expectations`, `started_at`) are not yet in the task
  serializer; bloon's `sync_registry.py` lists them as a gap and a test fails
  once they travel, so the list cannot go stale. Tables that are machine-local
  by decision (projects, activity log, sessions, work log, queue, focus) are
  listed there with reasons.
- [x] Incremental sync: only changed tasks are transferred after initial push.
  Task rows by `updated_at` watermark, content by a trigger-maintained outbox.
- [x] Tombstone sync: deleted tasks propagate correctly, and so do deleted
  comments, refs, links, attachment links and aliases. Content of a deleted
  task is removed by the task tombstone on every peer.
- [x] Auto-push: edits are pushed when cloud is configured. **Amended:** at the
  end of the command that made them, not "within seconds" by a background
  process; bloon has no daemon. Large attachments and backlogs over 100 rows
  wait for the paced manual push.
- [x] Failed push retry: pushes are retried on the next invocation with
  exponential backoff. **Amended:** there is no queue table; pending work is
  derived from the watermark and the outbox.
- [x] Full resync: cursor=0 pull rebuilds local state from server, including
  content.
- [x] Schema evolution: new bloon fields handled gracefully with old entries.
  Task payloads are read with defaults for missing fields; content entries
  carry `schema_version` 1 and unknown kinds are never requested by older
  clients (they filter on `kind=task`).
- [x] Dropbox symlink can be removed without data loss, **once every machine
  has run `bloon cloud pull` and `bloon cloud backfill`** with a content-sync
  client. Until then each machine's comments and attachments exist only on
  that machine. Machine-local exceptions by decision: the tables above, and
  external attachment files over `BLOON_SYNC_MAX_ATTACHMENT_BYTES` (64 MiB by
  default), which peers see as missing.
