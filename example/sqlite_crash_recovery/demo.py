"""SQLite incremental sync demo with an intentional crash between sink and ack.

The parent process seeds 100 immutable order events, then runs two child
processes.  The first one hard-exits immediately after the table sink returns
for order 42, which is after the target transaction committed but before the
incremental source saves its cursor.  The second process reuses the same two
database files and replays order 42 before continuing to 100.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from onestep import OneStepApp, Sink
from onestep_sql.sqlite import SQLiteConnector

EVENT_COUNT = 100
CRASH_AFTER_EVENT_ID = 42
CRASH_EXIT_CODE = 97
CHILD_TIMEOUT_S = 60
STATE_KEY = "example:sqlite-crash-recovery:orders"
CURSOR_TABLE = "onestep_cursor"
TARGET_TABLE = "orders_applied"
ATTEMPTS_TABLE = "write_attempts"
BUSINESS_COLUMNS = (
    "order_id",
    "customer",
    "sku",
    "quantity",
    "unit_price_cents",
    "currency",
    "status",
    "created_at",
)
REPO_ROOT = Path(__file__).resolve().parents[2]


class DemoFailure(RuntimeError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DemoFailure(message)


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def _read_only(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _order_rows() -> list[tuple[Any, ...]]:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows: list[tuple[Any, ...]] = []
    for order_id in range(1, EVENT_COUNT + 1):
        rows.append(
            (
                order_id,
                f"customer-{order_id:03d}",
                f"SKU-{order_id % 7}",
                (order_id % 5) + 1,
                1000 + ((order_id * 37) % 900),
                "CNY",
                ("paid", "paid", "refunded")[order_id % 3],
                (base + timedelta(minutes=order_id)).isoformat(),
            )
        )
    return rows


def _input_rows() -> list[dict[str, Any]]:
    return [dict(zip(BUSINESS_COLUMNS, row)) for row in _order_rows()]


def _seed_source(path: Path) -> None:
    connection = _connect(path)
    try:
        with connection:
            connection.execute(
                """
                CREATE TABLE orders (
                    order_id INTEGER PRIMARY KEY,
                    customer TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    unit_price_cents INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.executemany(
                """
                INSERT INTO orders (
                    order_id, customer, sku, quantity, unit_price_cents,
                    currency, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                _order_rows(),
            )
    finally:
        connection.close()


def _create_target(path: Path) -> None:
    connection = _connect(path)
    try:
        with connection:
            connection.execute(
                """
                CREATE TABLE orders_applied (
                    order_id INTEGER PRIMARY KEY,
                    customer TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    unit_price_cents INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                f"""
                CREATE TABLE {ATTEMPTS_TABLE} (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_label TEXT NOT NULL,
                    order_id INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
    finally:
        connection.close()


def _record_attempt(target_db: Path, run_label: str, order_id: int) -> None:
    connection = _connect(target_db)
    try:
        with connection:
            connection.execute(
                f"""
                INSERT INTO {ATTEMPTS_TABLE} (run_label, order_id, recorded_at)
                VALUES (?, ?, ?)
                """,
                (run_label, order_id, datetime.now(timezone.utc).isoformat()),
            )
    finally:
        connection.close()


def _write_crash_marker(path: Path, *, run_label: str, order_id: int) -> None:
    marker = {
        "reason": "sink_send_returned",
        "run_label": run_label,
        "order_id": order_id,
        "exit_code": CRASH_EXIT_CODE,
    }
    with path.open("w", encoding="utf-8") as handle:
        json.dump(marker, handle)
        handle.flush()
        os.fsync(handle.fileno())


class CrashAfterCommitSink(Sink):
    """Delegate to a real table sink, then hard-exit at the chosen event."""

    def __init__(
        self,
        inner: Sink,
        *,
        target_db: Path,
        marker_path: Path,
        run_label: str,
        crash_after: int | None,
    ) -> None:
        super().__init__(inner.name)
        self._inner = inner
        self._target_db = target_db
        self._marker_path = marker_path
        self._run_label = run_label
        self._crash_after = crash_after

    async def open(self) -> None:
        await self._inner.open()

    async def send(self, envelope: Any) -> None:
        order_id = envelope.body["order_id"]
        _record_attempt(self._target_db, self._run_label, order_id)
        await self._inner.send(envelope)
        if self._crash_after is not None and order_id == self._crash_after:
            _write_crash_marker(
                self._marker_path,
                run_label=self._run_label,
                order_id=order_id,
            )
            os._exit(CRASH_EXIT_CODE)

    async def close(self) -> None:
        await self._inner.close()


def _run_worker(
    source_db: Path,
    target_db: Path,
    marker_path: Path,
    *,
    run_label: str,
    crash_after: int | None,
) -> None:
    source_connector = SQLiteConnector(str(source_db))
    target_connector = SQLiteConnector(str(target_db))

    cursor_store = source_connector.cursor_store(table=CURSOR_TABLE)
    source = source_connector.incremental(
        table="orders",
        key="order_id",
        cursor=("order_id",),
        state=cursor_store,
        state_key=STATE_KEY,
        batch_size=1,
        poll_interval_s=0.02,
    )
    table_sink = target_connector.table_sink(
        table=TARGET_TABLE,
        mode="upsert",
        keys=("order_id",),
        update_columns=BUSINESS_COLUMNS[1:],
    )
    sink = CrashAfterCommitSink(
        table_sink,
        target_db=target_db,
        marker_path=marker_path,
        run_label=run_label,
        crash_after=crash_after,
    )
    app = OneStepApp("sqlite-crash-recovery")

    @app.on_shutdown
    async def close_connectors() -> None:
        await source_connector.close()
        await target_connector.close()

    @app.task(name="apply_order", source=source, emit=sink, concurrency=1)
    async def apply_order(ctx: Any, event: dict[str, Any]) -> dict[str, Any]:
        if event["order_id"] == EVENT_COUNT:
            ctx.app.request_shutdown()
        return {column: event[column] for column in BUSINESS_COLUMNS}

    app.run()


def _run_child(
    source_db: Path,
    target_db: Path,
    marker_path: Path,
    *,
    run_label: str,
    crash_after: int | None,
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--source-db",
        str(source_db),
        "--target-db",
        str(target_db),
        "--marker",
        str(marker_path),
        "--run-label",
        run_label,
    ]
    if crash_after is not None:
        command.extend(["--crash-after", str(crash_after)])
    try:
        return subprocess.run(
            command,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=CHILD_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DemoFailure(
            f"{run_label} child exceeded {CHILD_TIMEOUT_S}s; stdout={exc.stdout!r} stderr={exc.stderr!r}"
        ) from exc


def _child_details(completed: subprocess.CompletedProcess[str]) -> str:
    return f"returncode={completed.returncode} stdout={completed.stdout!r} stderr={completed.stderr!r}"


def _target_rows(path: Path) -> list[dict[str, Any]]:
    with _read_only(path) as connection:
        rows = connection.execute(
            f"SELECT {', '.join(BUSINESS_COLUMNS)} FROM {TARGET_TABLE} ORDER BY order_id"
        ).fetchall()
    return [dict(row) for row in rows]


def _source_rows(path: Path) -> list[dict[str, Any]]:
    with _read_only(path) as connection:
        rows = connection.execute(
            f"SELECT {', '.join(BUSINESS_COLUMNS)} FROM orders ORDER BY order_id"
        ).fetchall()
    return [dict(row) for row in rows]


def _cursor(path: Path) -> list[Any]:
    with _read_only(path) as connection:
        rows = connection.execute(
            f"SELECT cursor_value FROM {CURSOR_TABLE} WHERE cursor_key = ?",
            (STATE_KEY,),
        ).fetchall()
    _require(len(rows) == 1, f"expected exactly one cursor row for {STATE_KEY!r}, got {len(rows)}")
    return json.loads(rows[0]["cursor_value"])


def _attempts(path: Path) -> list[dict[str, Any]]:
    with _read_only(path) as connection:
        rows = connection.execute(
            f"SELECT attempt_id, run_label, order_id FROM {ATTEMPTS_TABLE} ORDER BY attempt_id"
        ).fetchall()
    return [dict(row) for row in rows]


def _verify_after_crash(
    source_db: Path,
    target_db: Path,
    marker_path: Path,
    completed: subprocess.CompletedProcess[str],
) -> dict[str, Any]:
    _require(
        completed.returncode == CRASH_EXIT_CODE,
        f"first child should exit {CRASH_EXIT_CODE}, got {_child_details(completed)}",
    )
    _require(marker_path.exists(), "first child exited without writing the crash marker")
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    _require(marker["reason"] == "sink_send_returned", f"unexpected crash reason: {marker!r}")
    _require(marker["order_id"] == CRASH_AFTER_EVENT_ID, f"unexpected crash order: {marker!r}")
    _require(
        marker["exit_code"] == completed.returncode,
        f"crash marker exit code {marker['exit_code']} does not match actual {completed.returncode}",
    )

    rows = _target_rows(target_db)
    order_ids = [row["order_id"] for row in rows]
    _require(order_ids == list(range(1, CRASH_AFTER_EVENT_ID + 1)), f"unexpected target ids after crash: {order_ids}")
    source_rows = _source_rows(source_db)
    expected_rows = _input_rows()
    _require(source_rows == expected_rows, "source events changed after seeding")
    _require(
        rows == expected_rows[:CRASH_AFTER_EVENT_ID],
        f"committed target rows 1-{CRASH_AFTER_EVENT_ID} differ from the input events",
    )
    cursor = _cursor(source_db)
    _require(cursor == [CRASH_AFTER_EVENT_ID - 1], f"expected cursor [{CRASH_AFTER_EVENT_ID - 1}] after crash, got {cursor}")
    attempts = _attempts(target_db)
    _require(len(attempts) == CRASH_AFTER_EVENT_ID, f"expected {CRASH_AFTER_EVENT_ID} attempts after crash, got {len(attempts)}")
    return {
        "target_rows": len(rows),
        "target_max_id": max(order_ids),
        "cursor": cursor,
        "attempts": len(attempts),
    }


def _verify_replay_window(target_db: Path) -> dict[str, Any]:
    attempts = _attempts(target_db)
    _require(
        len(attempts) > CRASH_AFTER_EVENT_ID,
        "second child recorded no write attempt after the crash",
    )
    next_attempt = attempts[CRASH_AFTER_EVENT_ID]
    _require(
        next_attempt["order_id"] == CRASH_AFTER_EVENT_ID,
        f"first replay attempt should be order {CRASH_AFTER_EVENT_ID}, got {next_attempt!r}",
    )
    _require(next_attempt["run_label"] == "second", f"first replay attempt is not from the second run: {next_attempt!r}")
    replay_count = sum(1 for attempt in attempts if attempt["order_id"] == CRASH_AFTER_EVENT_ID)
    _require(replay_count == 2, f"order {CRASH_AFTER_EVENT_ID} should be attempted twice, got {replay_count}")
    return {"first_replayed_order": next_attempt["order_id"], "order_42_attempts": replay_count}


def _verify_final(
    source_db: Path,
    target_db: Path,
) -> dict[str, Any]:
    expected_rows = _input_rows()
    _require(_source_rows(source_db) == expected_rows, "source events changed after seeding")
    applied_rows = _target_rows(target_db)
    _require(len(applied_rows) == EVENT_COUNT, f"expected {EVENT_COUNT} target rows, got {len(applied_rows)}")
    _require(
        len({row["order_id"] for row in applied_rows}) == EVENT_COUNT,
        "target row ids are not unique",
    )
    _require(applied_rows == expected_rows, "target rows differ from the source events")

    cursor = _cursor(source_db)
    _require(cursor == [EVENT_COUNT], f"expected final cursor [{EVENT_COUNT}], got {cursor}")

    attempts = _attempts(target_db)
    expected_attempts = EVENT_COUNT + 1
    _require(
        len(attempts) == expected_attempts,
        f"expected {expected_attempts} write attempts ({EVENT_COUNT} deliveries + 1 replay), got {len(attempts)}",
    )
    per_order: dict[int, int] = {}
    for attempt in attempts:
        per_order[attempt["order_id"]] = per_order.get(attempt["order_id"], 0) + 1
    _require(set(per_order) == set(range(1, EVENT_COUNT + 1)), f"attempted ids differ: {sorted(per_order)}")
    _require(
        all(count == 1 for order_id, count in per_order.items() if order_id != CRASH_AFTER_EVENT_ID),
        f"an order other than {CRASH_AFTER_EVENT_ID} was attempted more than once",
    )
    return {
        "target_rows": len(applied_rows),
        "unique_ids": len({row["order_id"] for row in applied_rows}),
        "cursor": cursor,
        "write_attempts": len(attempts),
        "expected_write_attempts": expected_attempts,
    }


def _run_demo() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="onestep-sqlite-crash-") as directory:
        workdir = Path(directory)
        source_db = workdir / "source.db"
        target_db = workdir / "target.db"
        marker_path = workdir / "crash.json"
        _seed_source(source_db)
        _create_target(target_db)
        print(f"[1/4] seeded {EVENT_COUNT} orders in {source_db}")

        first = _run_child(
            source_db,
            target_db,
            marker_path,
            run_label="first",
            crash_after=CRASH_AFTER_EVENT_ID,
        )
        after_crash = _verify_after_crash(source_db, target_db, marker_path, first)
        print(
            f"[2/4] first child exited {first.returncode} after committing order "
            f"{after_crash['target_max_id']}; target_rows={after_crash['target_rows']} "
            f"cursor={after_crash['cursor']} attempts={after_crash['attempts']}"
        )

        second = _run_child(
            source_db,
            target_db,
            marker_path,
            run_label="second",
            crash_after=None,
        )
        _require(second.returncode == 0, f"second child failed: {_child_details(second)}")
        replay = _verify_replay_window(target_db)
        print(
            f"[3/4] second child exited 0; first replayed order={replay['first_replayed_order']} "
            f"attempts_for_42={replay['order_42_attempts']}"
        )

        final = _verify_final(source_db, target_db)
        print(
            f"[4/4] verified target_rows={final['target_rows']} unique_ids={final['unique_ids']} "
            f"cursor={final['cursor']} write_attempts={final['write_attempts']}"
        )
        summary = {
            "status": "ok",
            "events": EVENT_COUNT,
            "crash_exit_code": CRASH_EXIT_CODE,
            "after_crash": after_crash,
            "replay": replay,
            "final": final,
        }
    summary["workdir_removed"] = not workdir.exists()
    _require(summary["workdir_removed"], f"temporary workdir was not removed: {workdir}")
    return summary


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--source-db", type=Path)
    parser.add_argument("--target-db", type=Path)
    parser.add_argument("--marker", type=Path)
    parser.add_argument("--run-label", default="worker")
    parser.add_argument("--crash-after", type=int)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.worker:
        assert args.source_db is not None
        assert args.target_db is not None
        assert args.marker is not None
        _run_worker(
            args.source_db,
            args.target_db,
            args.marker,
            run_label=args.run_label,
            crash_after=args.crash_after,
        )
        return 0
    try:
        summary = _run_demo()
    except DemoFailure as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
