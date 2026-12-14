"""Process-restart boundary for SQL table-queue retry counters.

The shared contract tests pin the same-process sequence: retry increments the
counter, terminal fail keeps it while the row still matches ``where``, and
ack/complete clear it. This module pins what those tests cannot see: a new OS
process starts a new per-source counter even when it claims the same requeued
row from the same SQLite database.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any


CHILD = r"""
import json
import logging
import os
import sys
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text())
logging.disable(logging.CRITICAL)

from onestep import MaxAttempts, OneStepApp
from onestep_sql.sqlite import SQLiteConnector

events = []
stop_kind, _, raw_count = config["stop_on"].partition(":")
stop_count = int(raw_count)

def write_trace():
    Path(config["trace"]).write_text(json.dumps({"events": events}))

connector = SQLiteConnector(f"sqlite:///{config['db']}")
source = connector.table_queue(
    table="jobs",
    key="id",
    where="status = 0",
    claim={"status": 9},
    ack={"status": 1},
    nack={"status": 0},
    batch_size=1,
    poll_interval_s=0.01,
)
app = OneStepApp("attempt-lifetime-restart")

@app.task(
    source=source,
    retry=MaxAttempts(max_attempts=config["max_attempts"], delay_s=0),
    concurrency=1,
)
async def consume(ctx, payload):
    if config["behavior"] == "poison":
        raise RuntimeError("poison")
    return None

@app.on_event
def on_event(event):
    events.append({"kind": event.kind.value, "attempts": event.attempts})
    kind_count = sum(1 for item in events if item["kind"] == stop_kind)
    if event.kind.value != stop_kind or kind_count < stop_count:
        return
    write_trace()
    if config["hard_exit"]:
        os._exit(config["hard_exit"])
    app.request_shutdown()

app.run()
write_trace()
"""


def seed_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                status INTEGER NOT NULL,
                score INTEGER
            )
            """
        )
        connection.execute(
            "INSERT INTO jobs (id, payload, status, score) VALUES (1, 'A', 0, NULL)"
        )
        connection.commit()
    finally:
        connection.close()


def row_status(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("SELECT status FROM jobs WHERE id = 1").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        connection.close()


def run_child(
    workdir: Path,
    *,
    name: str,
    db: Path,
    behavior: str,
    max_attempts: int,
    stop_on: str,
    hard_exit: int = 0,
) -> dict[str, Any]:
    trace = workdir / f"{name}.json"
    config = workdir / f"{name}.config.json"
    config.write_text(
        json.dumps(
            {
                "db": str(db),
                "trace": str(trace),
                "behavior": behavior,
                "max_attempts": max_attempts,
                "stop_on": stop_on,
                "hard_exit": hard_exit,
            }
        )
    )
    completed = subprocess.run(
        [sys.executable, "-c", CHILD, str(config)],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == hard_exit, completed.stderr
    return json.loads(trace.read_text())


def assert_terminal_trajectory(report: dict[str, Any]) -> None:
    assert [event["kind"] for event in report["events"]] == [
        "fetched",
        "started",
        "retried",
        "fetched",
        "started",
        "retried",
        "fetched",
        "started",
        "failed",
    ]
    assert [event["attempts"] for event in report["events"]] == [
        0,
        0,
        0,
        1,
        1,
        1,
        2,
        2,
        2,
    ]


def test_process_restart_after_terminal_fail_gets_a_fresh_budget(tmp_path: Path) -> None:
    db = tmp_path / "queue.db"
    seed_database(db)

    first = run_child(
        tmp_path,
        name="first",
        db=db,
        behavior="poison",
        max_attempts=3,
        stop_on="failed:1",
        hard_exit=97,
    )
    assert_terminal_trajectory(first)
    assert row_status(db) == 0

    second = run_child(
        tmp_path,
        name="second",
        db=db,
        behavior="poison",
        max_attempts=3,
        stop_on="failed:1",
        hard_exit=97,
    )
    assert_terminal_trajectory(second)
    assert row_status(db) == 0

    final = run_child(
        tmp_path,
        name="final",
        db=db,
        behavior="succeed",
        max_attempts=1,
        stop_on="succeeded:1",
    )
    assert [event["kind"] for event in final["events"]] == [
        "fetched",
        "started",
        "succeeded",
    ]
    assert [event["attempts"] for event in final["events"]] == [0, 0, 0]
    assert row_status(db) == 1


def test_process_restart_after_retry_settlement_starts_at_zero(tmp_path: Path) -> None:
    db = tmp_path / "queue.db"
    seed_database(db)

    first = run_child(
        tmp_path,
        name="first",
        db=db,
        behavior="poison",
        max_attempts=5,
        stop_on="retried:1",
        hard_exit=98,
    )
    assert [event["kind"] for event in first["events"]] == [
        "fetched",
        "started",
        "retried",
    ]
    assert [event["attempts"] for event in first["events"]] == [0, 0, 0]
    assert row_status(db) == 0

    second = run_child(
        tmp_path,
        name="second",
        db=db,
        behavior="succeed",
        max_attempts=1,
        stop_on="succeeded:1",
    )
    assert [event["kind"] for event in second["events"]] == [
        "fetched",
        "started",
        "succeeded",
    ]
    assert [event["attempts"] for event in second["events"]] == [0, 0, 0]
    assert row_status(db) == 1
