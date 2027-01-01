# IGRA — v0.1.1 Remediation Plan

**Purpose:** make the existing MVP safe, reliable and ready to release. No new product features.
**Source of truth for:** ticket scope, order, decisions and progress. Behavior is specified in `ARCHITECTURE.md`, `DATA-MODEL.md`, `CLI-SPEC.md` and `TESTING.md`.
**Baseline reviewed:** commit `af8d20b` (v0.1.0 plus Docker support and docs).

---

## 1. Current Status

| Ticket | Title | Size | Depends on | Status |
|---|---|---|---|---|
| 0.1 | Isolate the integration tests | M | — | **Done**, approved |
| 0.2 | Settle the specifications | S | — | **Done**, approved |
| 1.1 | Contain snapshot paths | S | 0.1, 0.2 | **Done**, approved |
| 1.4 | Prevent conflicting operations | M | 1.1 | **Done**, approved |
| 1.2 | Transactional swap and lock handoff | M | 1.4 | **Done**, approved |
| 1.3 | Accurate outcomes and cleanup | M | 1.2 | **Done**, approved |
| 2.1 | Consistent capture | M | 1.4 | **Done**, approved |
| 2.2 | Preserve database settings | L | 1.3 | **Done**, approved |
| 2.3 | Useful restore output | S | 1.3 | **Done** in part with 1.3; rest deferred to a future release |
| 2.4 | All-or-nothing snapshot creation | S | 1.1, 2.1 | **Done**, approved |
| 2.5 | Private snapshot files | S | 2.4 | **Done**, approved |
| 2.6 | Safe identifiers and passwords | S | 1.2 | **Done**, approved |
| 2.7 | Version warning | S | 0.2 | Deferred to a future release |
| 3.1 | Complete object detection | M | 0.1 | Deferred to a future release |
| 3.2a | Definition comparison prototype | S | 3.1 | Deferred to a future release |
| 3.2 | Report changed definitions | M | 3.2a approved | Deferred to a future release |
| 3.3 | Exit codes and corrupt files | S | 1.3 | **Done** in part with 1.3; rest deferred to a future release |
| 4.1 | Minimal adapter boundary | M | Milestones 1–3 | Deferred to a future release |
| 4.2 | CI coverage and lock file | S | 0.1 | Deferred to a future release |
| 4.3 | Documentation and safety audit | S | all fixes | **Done** for the v0.1.1 scope |
| 4.4 | Package and release v0.1.1 | S | everything above | GitHub release prepared, needs approval; PyPI deferred to a future release |

The v0.1.1 scope is closed (D25). Deferred tickets are not required for this release; only a release-blocking issue reopens it.

---

## 2. Working Rules

- One ticket at a time. Stop for review after each one.
- Start each bug fix with a test that fails because of the bug.
- Run the relevant tests, then the full suite.
- Keep existing working behavior, unless a specification listed above changes it.
- No scope beyond the original MVP, no unnecessary refactoring.
- Never run destructive tests against an existing PostgreSQL server. The suite enforces this (`tests/pg_server.py`); new tests must take their connection from its fixtures and never hardcode one.
- Do not commit, push, merge or publish without separate approval.

---

## 3. Decisions

| # | Decision | Specified in |
|---|---|---|
| D1 | Restore reports `unknown` only when the actual state cannot be verified | ARCHITECTURE §11.1, DATA-MODEL §8 |
| D2 | Restore keeps the target database's current settings and permissions | ARCHITECTURE §10.2 |
| D3 | The project stays IGRA and the command stays `igra`. The PyPI distribution name is chosen in Milestone 4 | — |
| D4 | v0.1.0 is marked as a pre-release with a safety warning. Done | ROADMAP §8 |
| D5 | Both renames happen in one transaction, while a second connection terminates clients | ARCHITECTURE §10.1 |
| D6 | Failures before commit, after commit and during an ambiguous commit are handled separately | ARCHITECTURE §11.1 |
| D7 | Conflicting IGRA operations fail immediately, using a project lock and database-level coordination that covers both capture and restore | ARCHITECTURE §5.3 |
| D8 | Snapshot paths are contained and symbolic links are refused | ARCHITECTURE §5.1 |
| D9 | DDL during capture leads to a consistent snapshot or a clean failure, never a silent mismatch | ARCHITECTURE §7.1 |
| D10 | Tests verify that a server is disposable before using it | TESTING §3 |
| D11 | Definition comparison is prototyped and approved before it is implemented | ARCHITECTURE §9 |
| D12 | `unknown` exits `5`; a verified failure before commit exits `1` | CLI-SPEC §4, §11 |
| D13 | A snapshot that does not exist exits `1`; an invalid or unsafe name exits `2`; an existing snapshot with missing or corrupted required files exits `4` | CLI-SPEC §4 |
| D14 | `restore` exits `3` if the server or target is unavailable at the start | CLI-SPEC §11 |
| D15 | Database-level coordination is prototyped first and adds no permission requirement without a design review | ARCHITECTURE §5.3 |
| D16 | New snapshot names use ASCII letters, digits, `.`, `_`, `-`, up to 100 characters, starting with a letter or digit. Existing contained names keep working | ARCHITECTURE §5.1 |
| D17 | Linux and macOS are supported, with WSL or Docker on Windows. Native Windows support is deferred | ARCHITECTURE §15.1 |
| D18 | Officially maintained PostgreSQL versions are targeted, subject to compatibility testing | ARCHITECTURE §15 |
| D19 | Docker is optional packaging, not a runtime dependency | ARCHITECTURE §15.1, PRD §10 |
| D20 | The database lock is an advisory lock inside the target database, and the project lock is an operating-system lock on `.igra/lock` | ARCHITECTURE §5.3 |
| D21 | `restore` may require `CONNECT` on the target and one free connection slot. `create` gets no new requirement | ARCHITECTURE §5.3 |
| D22 | A lock is released about 60 seconds after the network is lost, where the server supports it | ARCHITECTURE §5.3 |
| D23 | The handoff leaves no unprotected interval and never relies on a single confirmation | ARCHITECTURE §10.1 |
| D24 | Tickets 1.4 and 1.2 are one safety change. 1.4 is not merged or released without 1.2 | §6 |
| D25 | v0.1.1 is limited to the essential safety fixes. `diff` keeps its limits, which are documented; macOS, PostgreSQL versions other than 14 and 16, and PyPI are deferred | §6, README |

---

## 4. Findings

| Finding | Severity | Ticket |
|---|---|---|
| `delete ../..`, `delete .` and absolute paths delete files outside the named snapshot; `create` can write outside | Critical | 1.1 |
| A failure between the two renames leaves no database under the target name | Critical | 1.2, 1.3 |
| Restore often fails while clients reconnect, leaks the scratch database and reports `unknown` | High | 1.2, 1.3 |
| Restore resets grants, connection limit, settings, comment, encoding and collation | High | 2.2 |
| `diff` reports "No differences found" for changed columns, functions, triggers, foreign keys, types and materialized views | High | 3.1, 3.2 |
| A write between the dump and the row count makes a snapshot impossible to restore | High | 2.1 |
| `pip install igra` installs an unrelated package | High | 4.4 |
| Restore fails when object owners cannot be assigned, and hides the error | Medium | 2.3 |
| Previous databases accumulate without being mentioned | Medium | 2.3 |
| Ctrl-C during `create` leaves a broken snapshot that blocks its name | Medium | 2.4 |
| Dump files are created readable by other users, depending on the umask | Medium | 2.5 |
| Passwords with spaces or quotes, table names with `"`, and 63-character database names fail | Medium | 2.6 |
| No version-mismatch warning | Medium | 2.7 |
| Exit codes differ from the specification; corrupt metadata causes tracebacks | Medium | 3.3 |
| Engine modules bypass the adapter boundary | Medium | 4.1 |
| `uv.lock` is an empty stub for the wrong Python version; no type-check in CI | Medium | 4.2 |
| A dump edited in place after its checksum was verified is restored and reported as successful | Medium | 1.3 |
| Required safety tests missing | Release blocker | 1.2, 1.3, 4.3 |
| The suite could run against a developer's real server | Critical (tests) | 0.1 |

---

## 5. Tickets

### Milestone 0 — Safe foundation

**0.1 Isolate the integration tests — done**
- **Result:** the suite starts a private cluster on a free port, or uses a server explicitly marked as disposable. With a decoy server on port 5432, the old suite made 201 connections to it and the new one made none.
- **Remaining:** the updated workflow has not run on GitHub yet.

**0.2 Settle the specifications — done**
- **Scope:** documentation only. Resolve every `TBD`, record the decisions in §3 and save this plan.
- **Done when:** no `TBD` is open, deferred items are listed, and the documents agree with each other.

### Milestone 1 — Critical data safety

**1.1 Contain snapshot paths — done**
- **Scope:** ARCHITECTURE §5.1 in `storage.py`, with errors mapped in `cli.py`.
- **Done when:** every unsafe name or link exits `2` and changes nothing; older contained names can still be listed, shown, compared, restored and deleted.
- **Tests:** TESTING §7, path containment, symbolic links, hard links and filesystem races.
- **Implementation:** `files.py` opens each directory without following links, and all later access goes through that open directory. Restore gives `pg_restore` the same open file whose checksum it verified.
- **Left to later tickets:** a snapshot that does not exist still exits `3` (3.3).

**1.4 Prevent conflicting operations**
- **Scope:** both locks in ARCHITECTURE §5.3, and the ownership checks in `create` and `restore`. The handoff during the swap belongs to 1.2.
- **Implementation:** `locks.py` holds the project lock, and `database_lock` in the adapter the database lock.
- **Done when:** every conflicting pair, including capture and restore from different projects, fails immediately with a clear message, and a killed process leaves no lock behind.
- **Tests:** TESTING §7, concurrent operations.

**1.2 Transactional swap and lock handoff**
- **Scope:** ARCHITECTURE §10.1, including the lock handoff. The previous database is still kept.
- **Implementation:** `swap_databases` and `DatabaseLock.hand_over` in the adapter.
- **Done when:** any failure before commit leaves the original database under its own name, restore succeeds with 8 reconnecting clients, and no other IGRA operation ever overlaps the swap.
- **Tests:** TESTING §7, lock handoff, swap before commit and reconnecting clients.

**1.3 Accurate outcomes and cleanup**
- **Scope:** ARCHITECTURE §11.1, and scratch cleanup after failures and Ctrl-C. Also verify the checksum again after `pg_restore` and before the swap (ARCHITECTURE §8.1).
- **Done when:** the reported state always matches the server, `unknown` appears only when verification is impossible, and a leftover scratch database is named.
- **Tests:** TESTING §7, swap after commit, ambiguous commit, interruption, and validation failure through `restore`.

### Milestone 2 — Reliable capture and restore

**2.1 Consistent capture**
- **Scope:** ARCHITECTURE §7.1. Prototype the table locks and schema comparison first and report the result; only `pg_dump --snapshot` has been verified so far.
- **Done when:** writes during capture never make a snapshot unrestorable, and DDL never produces a mismatched one.
- **Tests:** TESTING §7, concurrent writes and concurrent DDL.

**2.2 Preserve database settings**
- **Scope:** ARCHITECTURE §10.2.
- **Done when:** every listed item is identical before and after a restore; if one cannot be applied, the target is untouched.
- **Tests:** TESTING §7, settings preserved, including a `LATIN1`/`C` database, a revoked public `CONNECT` and a read-only default.

**2.3 Useful restore output**
- **Scope:** the output requirements in CLI-SPEC §11, and `failure_reason` in DATA-MODEL §8.
- **Done when:** an ownership failure names the role, success names the previous database, and the password never appears.
- **Tests:** ownership failure, validation mismatch, success, and TESTING §7, secrets.

**2.4 All-or-nothing snapshot creation**
- **Scope:** the temporary directory and rename in ARCHITECTURE §5.2.
- **Done when:** an interrupted `create` never appears in `list` and never blocks the name.
- **Tests:** Ctrl-C and failure at each step; leftovers from a killed process; name collisions still exit `2`.

**2.5 Private snapshot files**
- **Scope:** the permissions in ARCHITECTURE §5.2. Document how to fix existing snapshots.
- **Done when:** directories are `0700` and files `0600` under any umask.
- **Tests:** umask `000` and `002`.

**2.6 Safe identifiers and passwords**
- **Scope:** connection parameters instead of a built string, `psycopg` identifier quoting, and shortened previous-database names.
- **Done when:** passwords with spaces and quotes, quoted table names and 63-byte database names all work.
- **Tests:** those cases, multibyte names, and two restores in the same second.

**2.7 Version warning**
- **Scope:** the warning in ARCHITECTURE §15.
- **Done when:** it appears before confirmation and with `--yes`, and does not block.
- **Tests:** older, equal, newer and unreadable versions.

### Milestone 3 — Correct diff and CLI behavior

**3.1 Complete object detection**
- **Scope:** added and removed objects of every type in ARCHITECTURE §9, including names with spaces.
- **Done when:** each is reported correctly, and the output states what is not compared.
- **Tests:** one addition and one removal per type; identical snapshots.

**3.2a Definition comparison prototype**
- **Scope:** a throwaway experiment outside the product code, comparing `pg_restore --schema-only` output.
- **Answers:** can objects be matched reliably for every type, including overloaded functions and unusual names? Does output differ for identical schemas, or between `pg_dump` versions? Does it work with existing snapshots?
- **Done when:** the results and a recommendation have been reviewed.

**3.2 Report changed definitions**
- **Scope:** as approved after 3.2a.
- **Done when:** column and function-body changes are reported, and identical schemas are not.
- **Tests:** column added, dropped and retyped; function and view edited; different `pg_dump` versions.

**3.3 Exit codes and corrupt files**
- **Scope:** the exit codes in CLI-SPEC §4–12, and checking that a snapshot exists before asking for confirmation.
- **Done when:** every documented exit code has a test, and expected failures show no traceback.
- **Tests:** missing, invalid and truncated files, for each command that reads them.

### Milestone 4 — Release readiness

**4.1 Minimal adapter boundary**
- **Scope:** one interface for the existing operations, and `diff`'s `pg_restore` call moved into the adapter. No plugin system.
- **Done when:** only the adapter imports `psycopg` or runs PostgreSQL tools, with no change in behavior.
- **Tests:** the full suite and an import check.

**4.2 CI coverage and lock file**
- **Scope:** regenerate `uv.lock`, add type-checking, and test Python 3.12 and 3.13 on the oldest and newest supported PostgreSQL versions. Add a macOS job that runs the full suite, in particular the project lock, path containment and lock-session settings.
- **Done when:** every job passes from a clean checkout.
- **Tests:** the CI run.

**4.3 Documentation and safety audit**
- **Scope:** correct the README's safety claims, title and install steps, state supported versions, and remove the implementation-status notes once they no longer apply.
- **Done when:** every row in TESTING §7 links to a passing test, and the quickstart works for someone new to the project.
- **Tests:** run the quickstart on a disposable server.

**4.4 Package and release v0.1.1**
- **Scope:** choose the distribution name (D3), then TestPyPI, then release. Publishing needs its own approval.
- **Done when:** the full workflow passes from a clean install of the wheel and from the Docker image.
- **Tests:** `init` → `create` → change → `create` → `diff` → `restore`.

---

## 6. Release Gates for v0.1.1

- No critical finding in §4 is open. Every other open finding is a deferred ticket (D25) and, where users are affected, a known limitation in the README.
- Tickets 1.4 and 1.2 are both done. They are merged together, never 1.4 alone.
- Every test required by TESTING §7 for a finished ticket exists and passes.
- CI passes.
- A clean install has been tested.
- Publishing has been approved.

---

## 7. Open Questions

| # | Question | Needed by |
|---|---|---|
| Q6 | Is definition comparison reliable enough to ship? Answered by 3.2a | 3.2 |
