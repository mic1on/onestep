# onestep-sql

Canonical, unified MySQL **and** PostgreSQL connector plugin for
[onestep](https://github.com/mic1on/onestep).

This package merges the previously separate `onestep-mysql` and
`onestep-postgres` distributions behind a single entry point and a single
namespace (`onestep_sql`). It is introduced incrementally per
[the consolidation design](../../docs/superpowers/specs/2026-08-20-onestep-sql-consolidation-design.md)
(tracking issue #133).

## Status

**Phase 3 — canonical distribution; legacy packages are thin forwarding shims.**

* `onestep-sql[mysql]`, `[postgres]`, `[sqlite]`, and `[all]` build, discover
  their resources, and pass their suites.
* `onestep_sql.mysql` and `onestep_sql.postgres` carry the canonical
  implementations; shared SQL behaviour lives once in `onestep_sql._shared`.
* The root `onestep` extras (`mysql`, `postgres`, `sql`, `all`, `dev`,
  `integration`) resolve through `onestep-sql`.
* The legacy `onestep-mysql` / `onestep-postgres` distributions remain
  available as thin forwarding shims without their own resource entry points;
  existing `pip install onestep-mysql` and `from onestep_mysql import ...`
  imports keep working unchanged.
* All existing YAML resource type names, catalog roles, fields, defaults, and
  connector boundaries are unchanged; the MySQL-only `mysql_execution_source`
  grows the MySQL + PostgreSQL family to 15 types (21 including the six
  `sqlite_*` types).
* MySQL tracked execution is available: `MySQLExecutionBackend`,
  `MySQLExecutionSource`, and the `mysql_execution_source` YAML type mirror the
  PostgreSQL tracked-execution capability on MySQL 8.0.16+. See
  `docs/broker/mysql-execution.md`.

## Install

```bash
pip install "onestep-sql[all]"      # MySQL + PostgreSQL
pip install "onestep-sql[mysql]"    # MySQL only
pip install "onestep-sql[postgres]" # PostgreSQL only
```

## Usage

The package registers all 21 YAML resource types (the 15 MySQL and PostgreSQL
types plus six `sqlite_*` types) through a single entry point
(`sql` in the `onestep.resources` group). No import is required to use the
types in a YAML pipeline — onestep discovers them automatically.

For programmatic access to the connector classes:

```python
from onestep_sql.mysql import MySQLConnector, BinlogSource
from onestep_sql.mysql import MySQLExecutionBackend, MySQLExecutionSource
from onestep_sql.postgres import PostgresConnector, PostgresExecutionSource
```

## What is NOT changing

* The existing YAML type names (`mysql_*`, `postgres_*`) and their catalog
  roles, fields, defaults, and connector boundaries are unchanged.
  `mysql_execution_source` is the one deliberate addition (MySQL-only).
* `mysql_binlog` stays MySQL-only; `postgres_execution_source` stays
  PostgreSQL-only, and `mysql_execution_source` stays MySQL-only. Tracked
  execution is implemented once per backend and never shared across them: each
  backend's execution source only accepts that backend's connector.
* See the design doc for the full non-goals and the phased rollout plan.

## MySQL tracked execution

`onestep-sql[mysql]==0.4.0` ships the MySQL tracked-execution backend:
`MySQLConnector.execution_backend()`, `MySQLExecutionBackend`,
`MySQLExecutionSource`, `MySQLExecutionDelivery`, and the
`mysql_execution_source` YAML resource type. The `ExecutionClient` API, state
machine, statuses, and lease semantics are identical to the PostgreSQL backend —
business code switches backends by changing only the line that constructs the
backend.

The backend requires MySQL 8.0.16+, pins its sessions to UTC and
`READ COMMITTED`, normalizes timezone-aware datetimes to UTC at the write
boundary, and serializes concurrent `auto_create` with `GET_LOCK`. Like the
PostgreSQL backend it provides at-least-once semantics and cooperative
cancellation only; external side effects must stay idempotent on
`execution_id`, and `result()` neither polls nor waits. Full deployment guide:
`docs/broker/mysql-execution.md`.

Batch table-sink semantics, temporary-table permission requirements and
packet-size handling are documented in
[SQL batch correctness](../../docs/guide/sql-batch-correctness.md).

Table-queue sources keep zero-based retry counts by row key within the source
instance. `retry()` increments the count before applying the configured `nack` update;
`release_unstarted()` applies `nack` without incrementing it. A successful `ack()` or
`complete()` clears the count. Terminal `fail()` still applies the user-configured
`nack`: if that row still matches `where`, later claims retain the exhausted count and
continue taking the failure/DLQ path on failure rather than restarting the retry budget. Rows
made ineligible by failure (or deleted) have their local count removed.

A new source instance/process starts at zero, and another worker has its own local
count; this is a local retry budget, not durable cross-worker execution state. Use tracked
execution for persistent attempts and leases. Table-queue `claim`/`ack`/`nack` SQL and
the separate incremental/tracked-execution retry protocols are unchanged.

Regression coverage: `tests/contract/test_table_queue_attempt_lifetime.py` pins the
process-restart boundary. `scripts/table_queue_attempt_lifetime.py` is a reproducible
SQLite experiment that records the attempt trajectory, row state, local count, and the
actual `onestep` / `onestep-sql` module paths; run it against an installed release from a
neutral working directory to prove which package supplied the result.
