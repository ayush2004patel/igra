# IGRA — Architecture Document

**Companion to:** `PRD.md` (product source of truth — defines WHAT and WHY).
**This document defines HOW.**
**Status:** v1.1 — MVP architecture, updated for the v0.1.1 remediation

> **Implementation status:** this document describes the approved v0.1.1 behavior. Parts of it are not implemented yet. [`REMEDIATION.md`](REMEDIATION.md) records which ticket delivers each part and its progress.

---

## 1. Architecture Overview

IGRA is a layered CLI application. Each layer has a single responsibility, and PostgreSQL-specific logic is isolated behind an adapter so the core engine never depends on database-specific detail.

```
                    IGRA CLI
                       │
                       ▼
                Command Layer
                       │
                       ▼
                  State Engine
             ┌─────────┼─────────┐
             ▼         ▼         ▼
          Capture     Diff     Restore
             │         │         │
             └─────────┼─────────┘
                       ▼
             PostgreSQL Adapter
                       │
                       ▼
                  PostgreSQL
```

> **Design decision:** IGRA is **not** a thin wrapper around `pg_dump`/`pg_restore`. Those are used as underlying PostgreSQL primitives. IGRA's actual product is the layer built on top of them: named states, metadata, integrity verification, inspection, comparison, and safe restoration. This distinction governs every decision in this document.

---

## 2. Core Components

| Component | Responsibility |
|---|---|
| CLI | Parses user input, dispatches to Command Layer |
| Command Layer | Translates a CLI command into a State Engine operation; owns user-facing confirmation flows |
| State Engine | Orchestrates capture, diff, and restore; contains no PostgreSQL-specific code |
| Capture | Produces a snapshot from the current database state |
| Diff | Compares two snapshots without requiring a restore |
| Restore | Rebuilds a database from a snapshot, with validation before replacing live data |
| PostgreSQL Adapter | The only component that talks to PostgreSQL directly (via `pg_dump`, `pg_restore`, and SQL queries) |
| Snapshot Storage | Reads/writes snapshot directories on local disk |

---

## 3. Command → State Engine → Adapter Flow

```
igra snapshot create clean-state
        │
        ▼
Command Layer  ──validates args, confirms if needed──▶  State Engine
        │
        ▼
   Capture module
        │
        ▼
PostgreSQL Adapter ──▶ pg_dump -Fc ──▶ dump.pgcustom
        │
        ▼
Snapshot Storage ──▶ writes metadata.json + checksum.sha256
```

Every command follows the same shape: **Command Layer → State Engine → (Capture | Diff | Restore) → PostgreSQL Adapter → Snapshot Storage**. No layer skips ahead — the Command Layer never talks to the adapter directly, and the adapter never writes snapshot files itself (`pg_dump` writes the archive to the path it is given).

---

## 4. Snapshot Engine

The snapshot engine has three operations, all built on the same underlying primitive (a custom-format `pg_dump` archive) but using different parts of it:

| Operation | Primitive used | Touches live/target DB? |
|---|---|---|
| Capture | `pg_dump -Fc` | Reads source DB only |
| Diff | Archive table-of-contents + stored metadata | No DB connection required |
| Restore | `pg_restore` into a scratch DB, then validated replacement | Reads scratch DB, then replaces target |

---

## 5. Snapshot Storage Structure

```
.igra/
├── config.toml                # connection settings, never a password
├── lock                       # project lock file, always empty (§5.3)
└── snapshots/
    └── <snapshot-name>/
        ├── dump.pgcustom      # pg_dump custom-format archive (schema + data)
        ├── metadata.json      # snapshot identity, DB info, integrity info
        └── checksum.sha256    # checksum of dump.pgcustom
```

| File | Purpose |
|---|---|
| `dump.pgcustom` | The actual captured state — schema and data, in PostgreSQL's custom archive format |
| `metadata.json` | Everything IGRA needs to `list`, `show`, and `diff` without opening the dump |
| `checksum.sha256` | Verified before any restore is attempted |

`.igra/` lives inside the project directory by default and stores data **only locally** — no snapshot content leaves the machine.

### 5.1 Path containment

Snapshot names come from the user and become directory names, so they are never trusted as paths.

| Rule | Detail |
|---|---|
| New names | 1–100 characters: ASCII letters, digits, `.`, `_`, `-`, starting with a letter or digit |
| Existing names | A snapshot made by an earlier version may have another name, but only if it is a single path component. Empty names, `.`, `..`, absolute paths and names containing a path separator are always rejected |
| Location | The snapshot directory must be a direct child of `.igra/snapshots` |
| Symbolic links | Refused for `.igra`, `config.toml`, `lock`, `snapshots`, the snapshot directory and the files inside it, for reading and writing |
| Hard links | Cannot be told apart from ordinary files, so they are made harmless instead: IGRA only writes to files it has just created, and deleting a snapshot removes names, never the content of a file linked elsewhere |
| Moved directories | An operation keeps using the directory it opened. A capture whose directory was moved or replaced fails, and a deletion refuses a directory other than the one it checked |
| Deletion | The location and link checks are repeated immediately before anything is removed |

A rejected name changes nothing on disk or in any database.

### 5.2 Creation and permissions

- A snapshot is built in a hidden temporary directory under `.igra/snapshots` and renamed into place only when all three files are complete. An interrupted capture therefore never appears as a snapshot and never blocks its name.
- Hidden temporary directories are ignored by every command. `create` removes leftovers while it holds the exclusive project lock.
- Directories are created with mode `0700` and files with `0600`, whatever the umask. Permissions of existing snapshots are not changed silently; `chmod -R go-rwx .igra` corrects them.

### 5.3 Concurrent IGRA operations

| Lock | Protects | `create` | `delete` | `restore` | `diff` |
|---|---|---|---|---|---|
| **Project lock:** operating-system lock (`flock`) on `.igra/lock` | Snapshot files in this project | Exclusive | Exclusive | Shared | Shared |
| **Database lock:** PostgreSQL advisory lock inside the target database | The target database, across all projects | Shared | — | Exclusive | — |

`init`, `status`, `list` and `show` take no lock.

**Rules**

- Locks are taken after confirmation, always in the same order: project lock, then database lock. They are released in reverse order, on success, failure and Ctrl-C.
- A lock is never waited for. A conflict fails immediately with exit `1`, and nothing has changed. Together with the fixed order, this rules out deadlocks between IGRA operations.
- If IGRA is killed, the operating system and PostgreSQL release the locks. Child processes do not inherit the project lock.

**Project lock file**

- It follows the rules in §5.1: opened without following links, refused if it is a link or not a regular file. It is only created or opened for reading, never written, so a hard link to another file is harmless.
- After locking, IGRA checks that `.igra/lock` is still the file it locked. IGRA never deletes the file.

**Database lock**

- It is taken inside the target database. PostgreSQL therefore identifies the database, whatever host name, socket or role was used to connect.
- It lasts exactly as long as its session. `create` uses the connection it already has; `restore` keeps one open for the whole operation.
- Ownership is checked again before the result of a capture is accepted and before the swap begins. A session cannot lose the lock and regain it unnoticed, so a successful check covers the whole time since the lock was taken.
- A lock in the `postgres` maintenance database was rejected: it would require `create` to have access it does not need today.

**Permissions**

| Command | Needed for coordination |
|---|---|
| `create` | Nothing new |
| `restore` | `CONNECT` on the target database and one free connection slot. Without them it exits `3` before changing anything |

**Lost network connections**

The lock session asks the server to give up on a lost connection after about 60 seconds: TCP keepalives cover an idle connection, and `tcp_user_timeout` covers one with unacknowledged data. It also turns off PostgreSQL's idle-session timeouts for itself.

| Limitation | Effect |
|---|---|
| The server's platform or version lacks one of these settings (`tcp_user_timeout` needs PostgreSQL 12 and a platform such as Linux) | The server's own defaults apply, and release can take from minutes to hours |
| IGRA's own side uses the same limits, where the client platform supports them | Elsewhere IGRA may take longer to notice the lost connection. It then fails at its next ownership check |
| Unix socket connections | The settings do not apply and are not needed |

An operation that connects at the moment of a swap waits for it, and can then fail with exit `3` and PostgreSQL's message that the database was "just dropped or renamed". Nothing has changed, and running it again works.

**Unsupported environments**

- Proxies that share sessions between clients, such as PgBouncer in transaction or statement mode. Connect directly.
- Network filesystems for the project directory, where file locks may be unreliable or refused.
- Capturing from a replica while restoring its primary. They do not share locks.
- Other tools. These locks coordinate IGRA operations only.
- Native Windows (§15.1).

Deleting `.igra/lock` by hand while an operation runs removes the protection for that project.

---

## 6. `pg_dump` Custom-Format Integration

IGRA calls `pg_dump` with **custom format** (`-Fc`), not plain SQL and not filesystem/volume snapshots.

| Property | Why it matters to IGRA |
|---|---|
| Compressed | Keeps snapshot size reasonable for typical dev databases |
| Portable | Not tied to source machine, filesystem, or container runtime |
| Selective-restore capable | Enables inspection/validation without a full restore |
| Has an inspectable table of contents | This is what makes schema-level `diff` possible without restoring anything (see §9) |

Filesystem-level snapshotting (e.g. volume/filesystem snapshots) was considered and rejected for MVP — it would tie IGRA to a specific host/storage setup, which conflicts with the local-first, dependency-light principle in the PRD.

---

## 7. Metadata Generation

Captured at snapshot time, alongside the dump, using lightweight queries (not full data reads):

| Field | Source |
|---|---|
| Snapshot name, id, created-at | Command Layer / State Engine |
| Source database name | Adapter connection info |
| PostgreSQL server version | `SHOW server_version` or equivalent |
| `pg_dump` tool version | Adapter, at capture time |
| Per-table row counts | One `COUNT(*)` per table, in the same database snapshot as the dump (§7.1) |
| Dump file size | Filesystem, after dump completes |

This metadata is what powers `snapshot list`, `snapshot show`, and the row-count portion of `snapshot diff` — all without needing to open or restore the archive.

### 7.1 Capture consistency

The dump and the row counts must describe the same moment, or the snapshot can fail validation on every restore.

1. List the tables, then open a `REPEATABLE READ`, read-only transaction and lock them in `ACCESS SHARE` mode, with a time limit. The locks are taken before the transaction's snapshot, so a `TRUNCATE` or table rewrite cannot slip in between.
2. Export the transaction's snapshot and check that the table list still matches the locked tables.
3. Run `pg_dump --snapshot=<exported snapshot>` and count rows in the same transaction.
4. Compare the schema catalogs from before and after the dump, by row count and transaction IDs. This catches changes to objects that table locks do not cover, such as functions and views. Temporary objects and materialized view refreshes are ignored.

Ordinary reads and writes continue during a capture. Concurrent DDL is never captured silently:

| Event | Result |
|---|---|
| Tables cannot be locked within the time limit | Capture fails, no snapshot written |
| The schema changed during capture | Capture is discarded and the user is asked to retry |
| DDL is attempted on a locked table | It waits for the capture to finish |

`pg_dump` also limits how long it waits for a lock. Otherwise a schema change that waits for the capture could block `pg_dump`, and both would wait forever.

---

## 8. Checksum / Integrity Verification

- A SHA-256 checksum of `dump.pgcustom` is computed immediately after capture and stored in `checksum.sha256`.
- Before **any** restore, IGRA recomputes the checksum and compares it. A mismatch aborts the restore before touching any database.
- This protects against partial writes, disk corruption, and accidental manual edits to the dump.
- The checksum covers `dump.pgcustom` only. Unreadable or invalid metadata is reported as an integrity failure, but a well-formed manual edit to `metadata.json` is not detected by the checksum.

### 8.1 Threat boundary

The checksum detects accidents. It is not a signature.

| Situation | Protection |
|---|---|
| The dump is damaged or edited before a restore | Checksum mismatch, target untouched |
| The dump file is replaced during a restore | The restore keeps using the open file it verified |
| The dump file is edited in place after it was verified | The checksum is verified again after `pg_restore` finishes and before the swap. An edit that is undone before that check is not detected |
| Another user edits the files | Prevented by file permissions (§5.2) |
| Someone with write access to the snapshot changes both the dump and its checksum | **Not protected.** They have the same access as the user running IGRA |
| A snapshot comes from an untrusted source | **Not protected.** Restoring runs SQL from the archive with the connecting role's privileges. Only restore snapshots you trust |

---

## 9. Diff Engine

Two levels of comparison, both restore-free:

```
Snapshot A                    Snapshot B
    │                              │
    ▼                              ▼
metadata.json               metadata.json
    │                              │
    └──────────► row-count delta per table ◄──────────┘

dump.pgcustom (A)                          dump.pgcustom (B)
    │                                              │
    ▼                                              ▼
pg_restore -l (table of contents)     pg_restore -l (table of contents)
    │                                              │
    └──────────► schema-level diff ◄───────────────┘
```

| Diff level | Method | MVP status |
|---|---|---|
| Schema objects added or removed (tables, views, materialized views, indexes, constraints including foreign keys, sequences, functions, triggers, types) | Compare archive contents, without a database | In scope |
| Changed definitions of objects present in both (for example columns or function bodies) | Compare the definitions `pg_restore --schema-only` produces from each archive, without a database | In scope, **subject to the 3.2a prototype** |
| Row counts per table | Compare stored `metadata.json` | In scope |
| Row-level data differences (actual value changes) | Would require restoring both snapshots and comparing data | **Out of scope for MVP** — matches PRD's explicit statement that a universal row-level diff is not promised |

`diff` output states that row values are not compared, so "no differences" is never read as "identical data". Definition text can vary between `pg_dump` versions, so `diff` warns when the two snapshots were made by different versions. Definition comparison is not implemented until the prototype's results have been reviewed and approved.

---

## 10. Restore Workflow

**Decision:** replacement uses two `ALTER DATABASE ... RENAME` statements in a single transaction (§10.1). The sequence below is the whole staged process.

```
0. Check the snapshot and target exist; warn about version
   mismatch (§15); ask for confirmation; then take the locks
   (§5.3), so an unanswered prompt never blocks other operations
        │
        ▼
1. Verify checksum of dump.pgcustom
        │
        ▼
2. Create a scratch database
   (from template0, with the target's encoding and collation)
        │
        ▼
3. pg_restore into the scratch database
        │
        ▼
4. Validate the scratch database
   (tables present, row counts consistent with metadata.json)
        │
   ┌────┴─────┐
   ▼          ▼
 FAILS      PASSES
   │          │
   ▼          ▼
 Drop        5. Copy the target's current settings and
 scratch        permissions to the scratch database (§10.2)
 DB.            │
 Target         ▼
 untouched.  6. Swap the databases in one transaction (§10.1)
                │
                ▼
             7. Report the outcome (§11.1) and the name of
                the kept previous database
```

### 10.1 Replacement mechanism

```
Connection A (to another database)        Connection B (holds IGRA's database lock)
──────────────────────────────────        ─────────────────────────────────────────
BEGIN
ALTER DATABASE target RENAME TO previous  wait until A holds PostgreSQL's lock
  (takes PostgreSQL's lock on the         confirm IGRA's database lock  (1)
   database, which blocks new             terminate all other sessions
   connections, then waits for            when none is left: confirm    (2)
   the remaining sessions)                release IGRA's lock, last
ALTER DATABASE scratch RENAME TO target
COMMIT, only if (1) and (2) succeeded
```

**Lock handoff.** Terminating the target's sessions would also end the session that holds IGRA's database lock (§5.3). The order above hands protection over without a gap:

| Interval | Protected by |
|---|---|
| Until A holds PostgreSQL's lock on the database | IGRA's database lock |
| From then until confirmation (2) | Both |
| From confirmation (2) until commit | PostgreSQL's lock. No session is left in the target, and none can connect |

One confirmation would not be enough: it says nothing about the time after it. Confirmation (2) happens in the same session as (1), when it is the only session left, and a session holds its lock without interruption as long as it lives. The lock was therefore held from the start of the restore until nobody else could use the target. If either confirmation fails or never happens, including when the rename completes before IGRA has confirmed anything, the transaction is rolled back and the target is untouched.

| Property | Why |
|---|---|
| Both renames in one transaction | If either fails, PostgreSQL rolls back both and the target keeps its name |
| Sessions terminated while the rename waits | Terminating first and renaming afterwards loses to clients that reconnect quickly |
| Connections are not disabled with `ALLOW_CONNECTIONS false` | That must be committed separately, so a crash could leave the target unreachable |
| The wait is limited | A session IGRA may not terminate, such as a superuser's, makes the restore fail with the target untouched |

Prototyped on PostgreSQL 14 with reconnecting clients and competing captures and restores: no conflict in 376 swaps, each taking at most 0.14 s. Releasing the lock before the rename caused 289 conflicts in 110 swaps. The implementation is tested with both confirmations failing in turn, and with reconnecting clients and captures competing with repeated restores.

The previous database is kept as `<target>_prev_<timestamp>_<suffix>`, with the target part shortened so the whole name fits PostgreSQL's 63-byte limit. IGRA reports the name and how to remove it, and never deletes it automatically.

### 10.2 Settings and permissions

Restore returns the database's *contents* to the snapshot. It keeps the target's *current* database-level configuration, so a restore never silently undoes a permission change.

| Kept from the target | When applied |
|---|---|
| Encoding, collation, character type, locale provider, tablespace | When the scratch database is created |
| Owner, privileges, connection limit, comment, per-database and per-role-in-database settings | After validation, in the swap's transaction |

Settings are applied after validation because some of them, such as a read-only default, would otherwise block the restore itself. IGRA reads them back and compares them, and compares again once the target is locked, so a permission revoked meanwhile is not lost. If any of them cannot be read, applied or confirmed, the restore stops and the target is untouched. For example, only a superuser can restore a database with a superuser-only setting. Who granted a privilege is not kept; the owner becomes the grantor.

Ownership and privileges of objects *inside* the database come from the snapshot. If the connecting role cannot assign an owner, the restore fails with the role named; ownership is never dropped silently.

---

## 11. Restore Safety Model

IGRA does **not** describe restore as atomic. Only the final swap is a single transaction; the operation as a whole is a **staged, validated restore with a protected replacement step**:

| Stage | Guarantee |
|---|---|
| Checksum verification | Restore does not begin against a corrupted or tampered archive |
| Scratch-database restore | The target/live database is never modified during this stage |
| Validation | The restored scratch database is checked for structural sanity before it is allowed to replace anything |
| Protected replacement | The target database is only replaced after validation passes and its settings have been copied. Both renames commit together or not at all (§10.1) |
| Failure handling | On failure at any stage before replacement, the target database is left untouched; the scratch database is cleaned up. If cleanup fails, the leftover database is named |
| Interruption (Ctrl-C) | Treated as a failure at the current stage, with the same guarantees |

This model is intentionally conservative: **if IGRA cannot guarantee safety at a given stage, it stops before the target database is touched**, rather than proceeding on an assumption.

### 11.1 Swap outcomes

| Outcome | How it is known | Reported state | What IGRA does |
|---|---|---|---|
| Failure before commit | PostgreSQL returned an error, or `COMMIT` was never sent | `untouched` | The transaction rolls back; drop the scratch database |
| Successful commit | PostgreSQL confirmed the commit | `replaced` | The restore succeeded. Any later problem is a warning and does not change the result |
| Ambiguous commit | The connection was lost after `COMMIT` was sent and before it was confirmed | Verified first, see below | Nothing is dropped until the outcome is known |

To resolve an ambiguous commit, IGRA reconnects for a limited time and then:

1. Checks the status of the swap's transaction by its transaction ID. While it is still in progress, IGRA keeps waiting; a lost connection does not mean the server has stopped working on it.
2. Compares database OIDs. The target name belongs either to the original database (`untouched`) or to the scratch database (`replaced`).

If both checks agree, that state is reported. If the server cannot be reached in time, or the checks disagree, the state is `unknown`. `unknown` is used in no other case. IGRA then deletes nothing and prints the database names involved and how to inspect them.

---

## 12. PostgreSQL Adapter Abstraction

The State Engine (Capture, Diff, Restore) contains **no PostgreSQL-specific code**. All database interaction goes through the PostgreSQL Adapter.

```
State Engine
     │
     ▼
Adapter Interface   (database-agnostic contract)
     │
     ▼
PostgreSQL Adapter  (only implementation in MVP)
     │
     ▼
PostgreSQL
```

| Boundary | Rule |
|---|---|
| State Engine → Adapter Interface | State Engine calls generic operations (capture state, restore state, get metadata) — never PostgreSQL-specific commands directly |
| Adapter Interface → PostgreSQL Adapter | The only concrete implementation in MVP; owns all `pg_dump`/`pg_restore`/SQL calls |

This boundary exists so a future adapter (e.g. MariaDB) could be added without changing Capture, Diff, or Restore logic — that is a future extension point, not MVP work.

The current code does not meet this boundary: several engine modules import the PostgreSQL adapter or `psycopg` directly. Ticket 4.1 adds the one interface described here, without a plugin system or a second adapter.

---

## 13. Error Handling

| Failure point | Behavior |
|---|---|
| Cannot connect to source database | Capture aborts, clear error, no partial snapshot written |
| `pg_dump` fails mid-capture | Partial dump file is discarded, not left as a misleadingly "complete" snapshot |
| Schema changes during capture, or tables cannot be locked | Capture is discarded, user asked to retry (§7.1) |
| Capture is interrupted | Nothing appears as a snapshot (§5.2) |
| Another IGRA operation conflicts | Fails immediately, nothing changed (§5.3) |
| The database lock is lost during a capture | Capture is discarded |
| The database lock is lost during a restore | Restore stops before the swap commits, target untouched |
| Invalid or unsafe snapshot name or path | Rejected, nothing changed (§5.1) |
| Named snapshot does not exist | Reported, nothing changed |
| Snapshot metadata or checksum file missing or invalid | Reported as an integrity failure, no traceback |
| Checksum mismatch before restore | Restore aborts before any database is touched |
| Scratch database restore fails | Scratch database is dropped, target database untouched |
| Scratch database fails validation | Scratch database is dropped, target database untouched, reason reported |
| Target settings cannot be copied | Scratch database is dropped, target database untouched, setting named |
| Replacement step fails | One of the three outcomes in §11.1 |

Errors include the underlying PostgreSQL message. They never include the password.

---

## 14. Security / Privacy Boundaries

| Boundary | Rule |
|---|---|
| Data location | Snapshot data stays on local disk under `.igra/` — never transmitted externally |
| Credentials | Database connection credentials are never written into snapshot files or shown in output |
| File access | Snapshot files are readable only by their owner (§5.2) |
| Telemetry | None. IGRA does not phone home |
| Sensitive data in snapshots | Snapshots contain real captured data by nature of the tool; IGRA does not currently redact or anonymize — this is a known MVP limitation (see §16), not a silent gap |
| Metadata exposure | `metadata.json` and `snapshot show` are designed to avoid unnecessarily exposing full data values while still being useful for inspection |

---

## 15. Portability & PostgreSQL Version Compatibility

- Custom-format dumps are inherently portable across machines and operating systems — this is a property of the format itself, not something IGRA has to build.
- **Major-version compatibility is not guaranteed in reverse.** `pg_restore` generally supports restoring into an equal-or-newer PostgreSQL major version, not older.
- `metadata.json` records the source server's PostgreSQL version so IGRA can warn before attempting a restore likely to fail due to a version mismatch.
- The warning appears before confirmation when the target server's major version is older than the snapshot's, including with `--yes`. It does not block the restore: an incompatible archive fails in the scratch database, with the target untouched.
- `pg_dump` cannot dump a server with a newer major version than its own. The installed client tools must be at least as new as the server.
- Supported servers are the major versions officially maintained by the PostgreSQL project at release time, limited to those that pass compatibility testing (ticket 4.2).

### 15.1 Platforms

- Linux and macOS are supported. On Windows, use WSL or Docker; native Windows support is deferred.
- The Docker image is an optional way to package IGRA. Docker is never a runtime dependency.

---

## 16. MVP Limitations

Stated explicitly, not left implicit:

- No parallel dump/restore — large databases will be slower than a production-grade backup tool.
- No incremental or delta snapshots — every capture is a full logical dump.
- No row-level data diffing — only schema-level and row-count-level comparison.
- No anonymization or PII redaction — snapshots contain real data as captured.
- Optimized for typical dev/test database sizes, not production-scale databases.
- Restore as a whole is not atomic; only the final swap is a single transaction (§10–11).
- Restore disconnects every client of the target database during the swap.
- Each restore keeps the previous database, which uses disk space until the user removes it.
- Logical replication slots and subscriptions belonging to the target are not handled.
- Concurrent DDL can make a capture fail and need a retry (§7.1).

---

## 17. Future Extension Points

Architecture decisions made now that are intended to make these easier later — none are MVP work:

| Future capability | Enabled by |
|---|---|
| Additional database adapters (e.g. MariaDB) | Adapter Interface boundary (§12) |
| Row-level data diffing | Diff Engine already isolated from Capture/Restore (§9) |
| Incremental/delta snapshots | Snapshot Storage structure is self-contained per snapshot (§5), allowing a future delta format alongside the current full-dump format |
| State sharing between developers | Snapshot directories are already self-contained and portable (§15) |
| Parallel dump/restore for larger databases | Isolated inside the PostgreSQL Adapter (§12) — would not require State Engine changes |

These are explicitly out of scope for MVP and must not be implemented until moved into an active roadmap milestone.
