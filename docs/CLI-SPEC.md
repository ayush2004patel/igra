# IGRA CLI Specification

**Sources of truth:** `PRD.md` (what/why), `ARCHITECTURE.md` (how), `DATA-MODEL.md` (data shapes).
**Rule for this document:** every command, flag, output field, and exit code below must trace back to something already established in those three documents. Every `TBD` from the first draft is now resolved or explicitly deferred (§13).

> **Implementation status:** this document describes the approved v0.1.1 behavior. Parts of it are not implemented yet. [`REMEDIATION.md`](REMEDIATION.md) records which ticket delivers each part and its progress.

---

## 1. CLI Design Principles

| Principle | Behavior | Source |
|---|---|---|
| Safe by default | Destructive operations require deliberate action | PRD §9 |
| Local-first | No network calls, no telemetry | PRD §9 / ARCHITECTURE §14 |
| Inspectable | Snapshots can be understood without restoring them | PRD §4 / ARCHITECTURE §9 |
| Non-destructive on failure | Target database is untouched unless replacement stage completes | ARCHITECTURE §11 |
| Predictable | Same snapshot state produces the same command output | PRD §13 |

---

## 2. Command Overview

| Command | Purpose | Modifies DB? | Modifies Snapshots? | Source |
|---|---|---:|---:|---|
| `igra init` | Initialize IGRA in a project (create `.igra/`, configure connection) | No | No | PRD §6 |
| `igra status` | Show connectivity and basic database info | No | No | PRD §7 / DATA-MODEL §9 |
| `igra snapshot create <name>` | Capture current DB state as a named snapshot | No | Yes (creates) | PRD §7 / ARCHITECTURE §4,§6,§7,§8 |
| `igra snapshot list` | List stored snapshots | No | No | PRD §7 |
| `igra snapshot show <name>` | Inspect a snapshot's metadata | No | No | PRD §7 / DATA-MODEL §3 |
| `igra snapshot diff <a> <b>` | Compare two snapshots | No | No | PRD §7 / ARCHITECTURE §9 / DATA-MODEL §7 |
| `igra snapshot restore <name>` | Restore DB to a snapshot's state | Yes | No | PRD §7 / ARCHITECTURE §10,§11 / DATA-MODEL §8 |
| `igra snapshot delete <name>` | Delete a stored snapshot | No | Yes (removes) | PRD §7 |

```
igra
├── init
├── status
└── snapshot
    ├── create <name>
    ├── list
    ├── show <name>
    ├── diff <snapshot-a> <snapshot-b>
    ├── restore <name>
    └── delete <name>
```
This tree matches the command concept already specified in PRD §6 exactly — no commands added or removed here.

---

## 3. Global CLI Behavior

| Aspect | Behavior | Status |
|---|---|---|
| `--help` | Available on root and every subcommand | Standard, not previously specified — included as baseline CLI convention |
| `--version` | Prints IGRA version | Standard, not previously specified — included as baseline CLI convention |
| Confirmation prompts | Required before any destructive operation (`restore`, `delete`) | PRD §9. A yes/no prompt that defaults to no. Declining prints a message, changes nothing and exits `0` |
| Non-interactive/CI use | `--yes` / `-y` on `restore` and `delete` skips the prompt. It never skips checks or warnings | Resolved |
| Verbosity flag | None | Deferred past MVP |
| Output format | Human-readable only | `--json` deferred past MVP (ROADMAP §7) |
| Config location | Where connection configuration is read from (`.igra/` per ARCHITECTURE §5) | Established: lives under `.igra/` in the project directory |
| Password | `IGRA_DB_PASSWORD`, or a prompt when run interactively. Never stored or printed | Established |
| Snapshot names | Validated before anything else happens (ARCHITECTURE §5.1). An invalid or unsafe name exits `2` and changes nothing | Resolved |
| Conflicting operations | Fail immediately with exit `1` (ARCHITECTURE §5.3) | Resolved |
| Not initialized | Every command except `init` exits `3` and points to `igra init` | Resolved |

New behavior must be added to this document before it is implemented.

---

## 4. Exit Codes

| Code | Meaning | Source |
|---:|---|---|
| `0` | Success | Baseline |
| `1` | Operation failed at a defined stage (e.g. `pg_dump` failed, restore validation failed), the named snapshot does not exist, or another IGRA operation conflicts | ARCHITECTURE §13 (per-stage failures) |
| `2` | Invalid CLI usage: bad arguments or flags, invalid or unsafe snapshot name or path, name already in use, project already initialized | Baseline |
| `3` | Database connection or configuration error, including a target database that does not exist | PRD §7 (`status`), ARCHITECTURE §13 |
| `4` | Snapshot integrity failure: the snapshot exists, but its checksum does not match or a required file is missing or corrupted | ARCHITECTURE §8,§10 |
| `5` | Unexpected/internal error, or a restore whose outcome could not be verified (`unknown`) | Baseline |

The restore-specific mapping is in §11. Expected failures never show a traceback. Ctrl-C exits `130`, the shell convention.

---

## 5. `igra init`

**Syntax:**
```bash
igra init [--host <host>] [--port <port>] [--dbname <name>] [--user <user>]
```

**Behavior (per PRD §7, feature 1):** configures IGRA for a PostgreSQL development database and creates the `.igra/` directory structure defined in ARCHITECTURE §5.

| Detail | Status |
|---|---|
| Connection input method | Flags. Any value not given is prompted for, with defaults `localhost` and `5432` for host and port |
| Already initialized (`.igra/config.toml` exists) | Rejected with exit `2`; the configuration is not changed |
| Connection check | None; use `igra status` |

**Exit codes used:** `0`, `2`, `3`

---

## 6. `igra status`

**Syntax:**
```bash
igra status
```

**Output fields** — exactly the `StatusResult` structure from DATA-MODEL §9, no additions:

| Field | Description |
|---|---|
| `connected` | Whether IGRA could connect |
| `database_name` | Target database name |
| `postgres_server_version` | Connected server's version |
| `snapshot_count` | Number of snapshots stored locally |

**Exit codes used:** `0` (connected), `3` (cannot connect)

---

## 7. `igra snapshot create <name>`

**Syntax:**
```bash
igra snapshot create <name>
```

**Behavior (per ARCHITECTURE §4, §6, §7, §8):** runs `pg_dump -Fc` against the source database, writes `dump.pgcustom`, generates `metadata.json` (per DATA-MODEL §3–4), and writes `checksum.sha256` (per DATA-MODEL §5). The dump and row counts share one database snapshot (ARCHITECTURE §7.1).

| Condition | Result | Source |
|---|---|---|
| Name does not already exist | Snapshot created | PRD §7 |
| Name already exists | Rejected with exit `2`; the existing snapshot is unchanged. There is no overwrite option | PRD §9 |
| Invalid name | Rejected with exit `2` | ARCHITECTURE §5.1 |
| Source database unreachable | Capture aborts with exit `3`, no partial snapshot written | ARCHITECTURE §13 |
| `pg_dump` fails mid-capture | Exit `1`, partial dump discarded | ARCHITECTURE §13 |
| Schema changes during capture, or tables cannot be locked in time | Exit `1`, capture discarded, user asked to retry | ARCHITECTURE §7.1 |
| Interrupted | Exit `130`, no snapshot appears and the name stays free | ARCHITECTURE §5.2 |

**Exit codes used:** `0`, `1`, `2`, `3`

---

## 8. `igra snapshot list`

**Syntax:**
```bash
igra snapshot list
```

**Output:** one row per stored snapshot, sorted by name, drawn from `SnapshotMetadata` (DATA-MODEL §3). The columns are `Name`, `Created` and `Size (bytes)`. A snapshot with unreadable metadata is still listed and marked as such. With no snapshots, a message says so.

**Exit codes used:** `0`, `3`

---

## 9. `igra snapshot show <name>`

**Syntax:**
```bash
igra snapshot show <name>
```

**Output:** the full `SnapshotMetadata` structure (DATA-MODEL §3), including nested `TableInfo` entries (DATA-MODEL §4).

| Constraint | Source |
|---|---|
| Must not unnecessarily expose sensitive data | PRD §7 (feature 5), ARCHITECTURE §14 |
| Does not display row-level data content | ARCHITECTURE §6 (dump treated as opaque except TOC and restore) |

**Exit codes used:** `0`, `1` (snapshot not found), `2` (invalid or unsafe name), `3` (not initialized), `4` (metadata missing or corrupted)

---

## 10. `igra snapshot diff <snapshot-a> <snapshot-b>`

**Syntax:**
```bash
igra snapshot diff <snapshot-a> <snapshot-b>
```

**Output:** the `DiffResult` structure (DATA-MODEL §7) — `SchemaDiff` (added/removed/common objects) and `RowCountDiff` (per-table deltas). No row-level value differences are computed or displayed, per PRD §7 and ARCHITECTURE §9, and the output says so.

Changed definitions, such as a column type or a function body, are reported only once the 3.2a prototype is approved and ticket 3.2 is done. Until then the output must say that definitions are not compared.

If the snapshots were made by different `pg_dump` versions, a warning is shown.

**Exit codes used:** `0` (diff computed successfully, whether or not differences exist), `1` (a named snapshot does not exist, or conflicting operation), `2` (invalid or unsafe name), `3` (not initialized), `4` (snapshot files missing or corrupted)

**Limitation in v0.1.1:** only added or removed tables, views, sequences, indexes, primary keys and unique constraints, and row counts, are reported. Other objects (such as functions, triggers, foreign keys, check constraints, types and materialized views) and changed definitions are not, so "No differences found" does not mean that the snapshots are identical. Tickets 3.1 and 3.2 address this.

---

## 11. `igra snapshot restore <name>`

**Syntax:**
```bash
igra snapshot restore <name> [--yes]
```

**Behavior:** executes the staged restore workflow exactly as defined in ARCHITECTURE §10–11 — checksum verification → scratch database restore → validation → protected replacement. The target's current database settings and permissions are kept (ARCHITECTURE §10.2). Result is reportable as the `RestoreResult` structure (DATA-MODEL §8).

**Explicit constraint carried over from ARCHITECTURE §11:** this command must **never** be described or implemented as atomic. Output must make clear which stage the operation reached.

| Stage reached | `target_database_state` | Exit code |
|---|---|---|
| Snapshot not found | `untouched` | `1` |
| Invalid or unsafe snapshot name or path | `untouched` | `2` |
| Server unreachable or target database missing before the restore starts | `untouched` | `3` |
| Another IGRA operation conflicts, or the database lock was lost before the swap | `untouched` | `1` |
| Checksum failed, or snapshot files missing or corrupted, including a dump that changed during the restore | `untouched` | `4` |
| Scratch restore failed | `untouched` | `1` |
| Validation failed | `untouched` | `1` |
| Target settings could not be copied | `untouched` | `1` |
| Replacement failed before commit | `untouched` | `1` |
| Replacement committed, including when a later step gives a warning | `replaced` | `0` |
| Connection lost during commit, state then verified | `untouched` or `replaced` | `1` or `0` |
| Connection lost during commit, state could not be verified | `unknown` | `5` |
| Interrupted before commit | `untouched` | `130` |

**Requirements:** the role must be allowed to connect to the target database, and the database must have a free connection slot (ARCHITECTURE §5.3). Otherwise the command exits `3` and nothing has changed.

**Confirmation requirement:** must prompt for explicit confirmation before proceeding, per PRD §9. The prompt names the target database and the snapshot. `--yes` skips it. The snapshot's existence and the version check come first, so the user is never asked to confirm a restore that cannot start.

**Output requirements:**

| Case | Output includes |
|---|---|
| Success | The previous database's name, and how to remove it |
| Failure | The stage reached, the underlying error, and the target's state |
| Scratch database could not be dropped | Its name |
| `unknown` | The databases involved and how to check which one is current |

---

## 12. `igra snapshot delete <name>`

**Syntax:**
```bash
igra snapshot delete <name> [--yes]
```

**Behavior (per PRD §7, feature 8):** removes the snapshot directory. Must not modify the active/target database — this is an explicit PRD constraint, not an assumption.

| Detail | Status |
|---|---|
| Confirmation required before delete | Yes. Deletion cannot be undone, so it counts as destructive (PRD §9). `--yes` skips the prompt |
| Scope of deletion | Only the named snapshot directory, after the containment checks in ARCHITECTURE §5.1 |

**Exit codes used:** `0`, `1` (snapshot not found, or conflicting operation), `2` (invalid or unsafe name), `3` (not initialized)

---

## 13. Explicitly Deferred

These are not part of the MVP and must not be implemented without an approved change to this document:

- `--json` or other machine-readable output
- Verbosity flags
- Overwriting an existing snapshot
- A non-zero `diff` exit code when differences exist
- Automatic removal of previous databases kept by `restore`
- Waiting for a conflicting operation instead of failing

---

## 14. Consistency Check

Every command, field, and constraint above was cross-referenced against:

- `PRD.md` §6–9 (MVP scope, features, workflow, safety)
- `ARCHITECTURE.md` §4–13 (engine behavior, storage, restore safety, error handling)
- `DATA-MODEL.md` §2–9 (entity shapes)

The v1.1 decisions were approved as part of the remediation plan and are recorded in `REMEDIATION.md`.
