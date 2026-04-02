# bloon Migration to Valt

**Date:** 2026-04-02
**Status:** Planning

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
- `kind`: "task"
- `source_id`: bloon task ID (e.g., "bl-42")
- `content`: JSON-serialized task (title, status, priority, done_when, etc.)
- `metadata`: `{"project": "bloon", "status": "open", "priority": 3}`

---

## Migration Steps

### 1. Valt account setup
- Sign up at valt.example.com (or self-hosted instance)
- Create API key
- `bloon cloud setup` stores server URL + API key in bloon config

### 2. Initial sync
- `bloon cloud push` serializes all tasks from bloon.db as entries and pushes to Valt
- Each task gets a `source_id` matching its bloon ID for idempotent sync
- Subsequent pushes only send changed tasks (based on updated_at comparison)

### 3. Ongoing sync
- After each `bloon edit`, `bloon add`, `bloon done`: auto-push if cloud is configured
- On startup or `bloon cloud pull`: fetch changes since last cursor
- Conflict resolution: last-write-wins (sufficient for single-user, bloon's typical case)

### 4. Dropbox removal
- Once cloud sync is verified stable, remove Dropbox symlink
- bloon.db stays local (SQLite is the working copy)
- Valt is the sync/backup layer, not the primary store

---

## bloon Code Changes Needed

1. **New `cloud` command group** in bloon CLI
2. **Config storage** for Valt server URL + API key (in bloon config dir)
3. **Serializer** to convert bloon Task objects to Valt entry format
4. **Deserializer** to convert Valt entries back to bloon Tasks
5. **Sync cursor tracking** to know where we left off
6. **Auto-push hook** (optional) after write operations

---

## Entry Schema for Tasks

```json
{
  "kind": "task",
  "source_id": "bl-42",
  "content": "{\"id\": \"bl-42\", \"title\": \"Fix search indexing\", \"status\": \"open\", \"priority\": 3, \"project\": \"bloon\", \"created_at\": \"2026-03-15T10:00:00Z\", \"done_when\": [\"FTS index on tags column\", \"Search under 100ms\"]}",
  "metadata": {
    "project": "bloon",
    "status": "open",
    "priority": 3,
    "parent_id": "bl-40"
  }
}
```

The `metadata` fields enable server-side filtering without parsing `content`. For example, `GET /api/v1/sync/pull?kinds=task` gets all tasks, and search queries match against `content`.

---

## Success Criteria

- [ ] `bloon cloud push` successfully pushes all tasks to Valt
- [ ] `bloon cloud pull` on a fresh machine restores all tasks
- [ ] `bloon cloud search "keyword"` returns matching tasks
- [ ] Round-trip fidelity: push from machine A, pull to machine B, all fields match
- [ ] Incremental sync: only changed tasks are transferred after initial push
- [ ] Auto-push: edits are pushed within seconds when cloud is configured
- [ ] Dropbox symlink can be removed without data loss
