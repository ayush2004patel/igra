# Changelog

## 0.1.1 (unreleased)

Safety release. Do not use 0.1.0.

**Restore**
- Replaces the database in a single transaction. A failure can no longer leave it without its name.
- Works while other clients keep reconnecting.
- Keeps the database's owner, permissions, connection limit, comment, settings, encoding and locale.
- Reports what happened accurately, even if the connection is lost during the swap.
- Removes temporary databases after failures and Ctrl-C.
- Prints the name of the previous database, which is kept.
- Works with client tools from PostgreSQL 17 or later on older servers.

**Snapshots**
- Dump and row counts describe the same moment, so writes during `create` no longer make a snapshot unusable.
- An interrupted `create` leaves nothing behind.
- Files are readable by their owner only.
- Snapshot names can no longer lead outside IGRA's folder, and symbolic links are refused.

**General**
- Conflicting operations are refused, within a project and across projects.
- Special characters work in passwords, database names and table names.

**Changed behavior**
- `restore` needs permission to connect to the database and one free connection.
- `restore` exits with `4` for a damaged snapshot, `5` if the outcome is unknown and `130` after Ctrl-C.

**Known limitations** are listed in the README. In particular, `diff` does not detect changed definitions, or added and removed functions, triggers, foreign keys, types and some other objects.

## 0.1.0 (2026-08-29)

First pre-release.
