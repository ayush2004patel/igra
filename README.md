
> [!IMPORTANT]
> **Early release for development and test databases.** Do not use v0.1.0: it can delete files outside IGRA's folder and lose the database's name after a failed restore. Read the [known limitations](#known-limitations) before you start.

IGRA is **not** a backup tool. It's a developer workflow layer on top of PostgreSQL's own primitives — for capturing, naming, comparing, and safely returning to database states while you work.

---

## Features

- **Safe, staged restore** — every restore verifies checksums, restores into a scratch database, and validates structural integrity *before* ever touching your real database. On failure, your database is untouched.
- **Basic diffing** — see added and removed tables, views, sequences and indexes, and row-count changes, without restoring. Many other changes are not detected; see [known limitations](#known-limitations).
- **Local-first** — no cloud accounts, no telemetry, no data leaves your machine.
- **Safe by default** — destructive operations always require confirmation.

---

## Installation

Requires Python 3.12+ and PostgreSQL client tools (`pg_dump`, `pg_restore`) on your `PATH`.

IGRA is not on PyPI. **Do not run `pip install igra`: that installs an unrelated package.** Install it from the source instead:

```bash
git clone https://github.com/ayush2004patel/igra.git
pip install ./igra
```

Use `pg_dump` and `pg_restore` from the same PostgreSQL version as your server, or a newer one. Tested on Linux with PostgreSQL 14 and 16. macOS and other PostgreSQL versions are expected to work but have not been tested.

### Docker

```bash
docker build -t igra:0.1.1 .
```

Run it with `--network host` (to reach a PostgreSQL server on your machine) and a volume mount (so snapshots persist between runs):

```bash
docker run --rm --network host --user "$(id -u):$(id -g)" -v "$(pwd):/workspace" igra:0.1.1 init \
  --host localhost --port 5432 --dbname myapp_dev --user myapp

docker run --rm --network host --user "$(id -u):$(id -g)" -v "$(pwd):/workspace" \
  -e IGRA_DB_PASSWORD=your-password \
  igra:0.1.1 snapshot create clean-state
```

Since `.igra/` is written into the mounted `/workspace`, snapshots persist on your host filesystem across container runs. `--user` makes them belong to you; snapshot files are readable by their owner only.

---

## Quickstart

```bash
# Initialize IGRA for your project's database
igra init --host localhost --port 5432 --dbname myapp_dev --user myapp

# Set your database password (never stored on disk)
export IGRA_DB_PASSWORD=your-password

# Check connectivity
igra status

# Capture a snapshot before making risky changes
igra snapshot create clean-state

# ... develop, run migrations, break things ...

# See which tables and row counts changed
igra snapshot create after-changes
igra snapshot diff clean-state after-changes

# Safely restore to the known-good state
igra snapshot restore clean-state

# List all available snapshots
igra snapshot list
```

---

## Commands

| Command | Description |
|---|---|
| `igra init` | Configure IGRA for a PostgreSQL database |
| `igra status` | Check connectivity and see snapshot count |
| `igra snapshot create <name>` | Capture the current database state |
| `igra snapshot list` | List all stored snapshots |
| `igra snapshot show <name>` | Inspect a snapshot's metadata |
| `igra snapshot diff <a> <b>` | Compare two snapshots |
| `igra snapshot restore <name>` | Restore the database to a snapshot's state |
| `igra snapshot delete <name>` | Delete a stored snapshot |

---

## How restore safety works

Restore is a **staged, validated process** — never described or implemented as atomic:

1. Verify the snapshot's checksum
2. Restore into a disposable scratch database (your real database is untouched at this point)
3. Validate the scratch database's structure against the snapshot's recorded metadata
4. Only if validation passes: copy your database's current settings and permissions, disconnect its sessions, and swap it with the validated scratch database in one transaction

If any step fails, your database is left exactly as it was. If the connection is lost at the very moment of the swap, IGRA checks the outcome, and says so if it cannot. The previous database is kept under a new name, which IGRA prints; remove it when you no longer need it. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full design.

---

## Known limitations

- **`diff` detects only some changes:** added or removed tables, views, sequences, indexes, primary keys and unique constraints, and different row counts. It does not report:
  - functions, triggers, foreign keys, check constraints, types, materialized views, schemas or extensions, even when they are added or removed
  - changed definitions, such as a new column or an edited view
  - changed data with the same row count

  "No differences found" does not mean that two snapshots are identical.
- **Validation compares tables and row counts**, not the contents of every row.
- **Restore needs** the right to connect to the database, to create databases, and membership of the role that owns it. If the database has a setting that only a superuser may change, such as `log_statement` or a custom one like `app.name`, only a superuser can restore it; otherwise the restore stops with your database unchanged.
- **Previous databases are never removed automatically**, so disk use grows with every restore.
- **A schema change during `create`** makes it fail with a request to try again. Ordinary reads and writes continue.
- **Connect directly to PostgreSQL**, not through PgBouncer in transaction or statement mode.
- **A command that starts while a restore is swapping the database** can fail with "just been dropped or renamed". Nothing has changed; run it again.
- **Some exit codes differ from the [CLI specification](docs/CLI-SPEC.md).** For example, a missing snapshot gives `3` instead of `1`.
- **Only restore snapshots you trust.** Restoring runs the SQL inside them.
- **Snapshots made by v0.1.0** may be readable by other users. To fix that, run `chmod -R go-rwx .igra`.

---

## Development install

```bash
git clone https://github.com/ayush2004patel/igra.git
cd igra
python3.13 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### Running tests

Tests run against a real PostgreSQL database (not mocks) — see [`docs/TESTING.md`](docs/TESTING.md).

```bash
# Requires the PostgreSQL server programs (initdb, pg_ctl) to be installed.
# The tests start their own temporary server, not one you already run.

pytest tests/ -v
ruff check src/ tests/
```

---

## Documentation

Full spec-driven planning documentation is in [`docs/`](docs/):

- [`PRD.md`](docs/PRD.md) — what IGRA is and why
- [`ARCHITECTURE.md`](docs/ARCHITECTURE.md) — how it works
- [`DATA-MODEL.md`](docs/DATA-MODEL.md) — internal data contracts
- [`CLI-SPEC.md`](docs/CLI-SPEC.md) — exact CLI behavior
- [`ROADMAP.md`](docs/ROADMAP.md) — development milestones
- [`TESTING.md`](docs/TESTING.md) — test strategy
- [`REMEDIATION.md`](docs/REMEDIATION.md) — v0.1.1 decisions, progress and deferred work

## Status

IGRA is in active development. Current scope is PostgreSQL only. The project is being developed locally with a focus on safe database state management and reproducible development workflows — see [`docs/PRD.md`](docs/PRD.md) for MVP boundaries and future direction.

## License

MIT
