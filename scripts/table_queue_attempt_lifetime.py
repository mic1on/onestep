#!/usr/bin/env python3
"""Reproduce SQL table-queue retry-counter lifetime on a temporary SQLite DB.

The experiment uses the real ``OneStepApp`` runtime and the real
``onestep_sql.sqlite`` table-queue source. It never edits the source's retry
map directly; counters are observed through the public attempt number carried
by each delivery and through the source's post-run map.

Run it against the workspace checkout (Python 3.11)::

    PYTHONPATH=src:plugins/onestep-sql/src \
        python scripts/table_queue_attempt_lifetime.py --report /tmp/workspace.json

Run it against the published packages from a neutral working directory::

    python /path/to/onestep/scripts/table_queue_attempt_lifetime.py \
        --report /tmp/published.json

The report records the interpreter, distribution versions, and the actual
``onestep`` / ``onestep_sql`` module paths, so a local checkout cannot silently
stand in for a published wheel. Every child process has a bounded timeout and
the temporary database directory is removed unless ``--keep`` is passed.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

TABLE_SQL = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    status INTEGER NOT NULL,
    score INTEGER
)
"""


def seed_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(TABLE_SQL)
        connection.execute(
            "INSERT INTO jobs (id, payload, status, score) VALUES (1, 'A', 0, NULL)"
        )
        connection.commit()
    finally:
        connection.close()


def read_row(path: Path) -> dict[str, Any] | None:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT id, payload, status, score FROM jobs WHERE id = 1"
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        connection.close()


def table_columns(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[1] for row in connection.execute("PRAGMA table_info(jobs)")]
    finally:
        connection.close()


def write_json(path: Path, payload: Any) -> None:
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_stop(value: str | None) -> tuple[str | None, int]:
    if value is None:
        return None, 0
    kind, _, raw_count = value.partition(":")
    return kind, int(raw_count)


async def fetch_and_release(source: Any) -> list[int]:
    deliveries = await source.fetch(1)
    attempts = [delivery.envelope.attempts for delivery in deliveries]
    for delivery in deliveries:
        await delivery.release_unstarted()
    return attempts


def run_child(config_path: Path) -> None:
    logging.disable(logging.CRITICAL)

    from onestep import MaxAttempts, OneStepApp
    from onestep_sql.sqlite import SQLiteConnector

    config = read_json(config_path)
    db_path = Path(config["db"])
    trace_path = Path(config["trace"])
    behavior = config["behavior"]
    max_attempts = int(config["max_attempts"])
    nack_status = int(config["nack_status"])
    stop_on = config["stop_on"]
    if not stop_on:
        raise ValueError("child requires a bounded stop_on")
    stop_kind, stop_count = parse_stop(stop_on)
    hard_exit = int(config["hard_exit"])

    events: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    stopped = False
    app: OneStepApp

    def record(kind: str, attempts: int) -> None:
        nonlocal stopped
        row = read_row(db_path)
        events.append(
            {
                "kind": kind,
                "attempts": attempts,
                "row_status": row["status"] if row is not None else None,
            }
        )
        counts[kind] = counts.get(kind, 0) + 1
        if stopped or stop_kind is None:
            return
        if kind != stop_kind or counts[kind] < stop_count:
            return
        stopped = True
        write_json(
            trace_path,
            {"events": events, "row": read_row(db_path), "partial": True},
        )
        if hard_exit:
            os._exit(hard_exit)
        app.request_shutdown()

    connector = SQLiteConnector(f"sqlite:///{db_path}")
    options = dict(
        table="jobs",
        key="id",
        where="status = 0",
        claim={"status": 9},
        ack={"status": 1},
        nack={"status": nack_status},
        batch_size=1,
        poll_interval_s=0.01,
    )
    source = connector.table_queue(**options)
    app = OneStepApp("table-queue-attempt-lifetime")

    @app.task(
        source=source,
        retry=MaxAttempts(max_attempts=max_attempts, delay_s=0),
        concurrency=1,
    )
    async def consume(ctx, payload):
        attempt = ctx.current.attempts
        if behavior == "poison":
            raise RuntimeError("permanent poison row")
        if behavior == "fail-twice-then-succeed" and attempt < 2:
            raise RuntimeError(f"recoverable failure at attempt {attempt}")
        if behavior == "complete-after-retry":
            if attempt == 0:
                raise RuntimeError("recoverable failure at attempt 0")
            await ctx.complete({"score": 5})
        return None

    @app.on_event
    def on_event(event) -> None:
        record(event.kind.value, event.attempts)

    app.run()

    report: dict[str, Any] = {
        "events": events,
        "row": read_row(db_path),
        "local_retry_attempts": {
            str(key): value for key, value in source._retry_attempts.items()
        },
        "partial": False,
    }

    async def finish() -> None:
        if config.get("fresh_source_fetch"):
            fresh = connector.table_queue(**options)
            report["fresh_source_fetch_attempts"] = await fetch_and_release(fresh)
        if config.get("post_fetch"):
            report["post_fetch_attempts"] = await fetch_and_release(source)
        await connector.close()

    asyncio.run(finish())
    write_json(trace_path, report)


def run_child_process(
    workdir: Path,
    name: str,
    config: dict[str, Any],
    timeout_s: float,
) -> tuple[int, dict[str, Any]]:
    config_path = workdir / f"{name}.config.json"
    trace_path = workdir / f"{name}.trace.json"
    config = {**config, "trace": str(trace_path)}
    write_json(config_path, config)
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "child",
        "--config",
        str(config_path),
    ]
    try:
        process = subprocess.run(
            command,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"child {name!r} exceeded {timeout_s}s; "
            f"stdout={exc.stdout!r} stderr={exc.stderr!r}"
        ) from exc
    expected = int(config.get("hard_exit", 0))
    if process.returncode != expected:
        raise RuntimeError(
            f"child {name!r} exited {process.returncode}, expected {expected}; "
            f"stdout={process.stdout!r} stderr={process.stderr!r}"
        )
    return process.returncode, read_json(trace_path)


def trajectory(report: dict[str, Any]) -> list[str]:
    return [
        f"{event['kind']}@{event['attempts']}" for event in report["events"]
    ]


def expect(label: str, observed: Any, expected: Any) -> Any:
    if observed != expected:
        raise AssertionError(f"{label}: observed {observed!r}, expected {expected!r}")
    return observed


def environment() -> dict[str, Any]:
    import onestep
    import onestep_sql
    import onestep_sql.sqlite

    def distribution_version(name: str) -> str | None:
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            return None

    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "onestep_distribution": distribution_version("onestep"),
        "onestep_version": onestep.__version__,
        "onestep_file": str(Path(onestep.__file__).resolve()),
        "onestep_sql_distribution": distribution_version("onestep-sql"),
        "onestep_sql_version": onestep_sql.sqlite.__version__,
        "onestep_sql_file": str(Path(onestep_sql.__file__).resolve()),
    }


def run_experiment(workdir: Path, timeout_s: float) -> dict[str, Any]:
    def at(kind: str, attempt: int) -> str:
        return f"{kind}@{attempt}"

    terminal_trajectory = [
        at("fetched", 0),
        at("started", 0),
        at("retried", 0),
        at("fetched", 1),
        at("started", 1),
        at("retried", 1),
        at("fetched", 2),
        at("started", 2),
        at("failed", 2),
        at("fetched", 2),
        at("started", 2),
        at("failed", 2),
    ]
    restart_terminal_trajectory = [
        at("fetched", 0),
        at("started", 0),
        at("retried", 0),
        at("fetched", 1),
        at("started", 1),
        at("retried", 1),
        at("fetched", 2),
        at("started", 2),
        at("failed", 2),
    ]
    retry_settled_trajectory = [
        at("fetched", 0),
        at("started", 0),
        at("retried", 0),
    ]
    success_trajectory = [at("fetched", 0), at("started", 0), at("succeeded", 0)]
    recoverable_trajectory = [
        at("fetched", 0),
        at("started", 0),
        at("retried", 0),
        at("fetched", 1),
        at("started", 1),
        at("retried", 1),
        at("fetched", 2),
        at("started", 2),
        at("succeeded", 2),
    ]
    complete_trajectory = [
        at("fetched", 0),
        at("started", 0),
        at("retried", 0),
        at("fetched", 1),
        at("started", 1),
        at("succeeded", 1),
    ]
    ineligible_trajectory = [
        at("fetched", 0),
        at("started", 0),
        at("failed", 0),
    ]

    def config(db: Path, behavior: str, max_attempts: int, **extra: Any) -> dict[str, Any]:
        return {
            "db": str(db),
            "behavior": behavior,
            "max_attempts": max_attempts,
            "nack_status": 0,
            "stop_on": None,
            "hard_exit": 0,
            "post_fetch": False,
            "fresh_source_fetch": False,
            **extra,
        }

    scenarios: dict[str, Any] = {}

    # 1. Same source instance: retry twice, fail terminally, reclaim the row,
    #    and fail again at the retained exhausted count. A fresh source instance
    #    sees the same row at zero; the original source still sees two.
    db = workdir / "terminal-reclaim.db"
    seed_db(db)
    _, report = run_child_process(
        workdir,
        "terminal-reclaim",
        config(
            db,
            "poison",
            3,
            stop_on="failed:2",
            post_fetch=True,
            fresh_source_fetch=True,
        ),
        timeout_s,
    )
    scenarios["same_process_terminal_reclaim"] = {
        "trajectory": expect(
            "same-process trajectory", trajectory(report), terminal_trajectory
        ),
        "events": report["events"],
        "row_after": report["row"],
        "local_retry_attempts": report["local_retry_attempts"],
        "fresh_source_fetch_attempts": report["fresh_source_fetch_attempts"],
        "post_fetch_attempts": report["post_fetch_attempts"],
    }
    expect("terminal row status", report["row"]["status"], 0)
    expect("terminal local count", report["local_retry_attempts"], {"1": 2})
    expect("fresh source attempts", report["fresh_source_fetch_attempts"], [0])
    expect("original source re-claim attempts", report["post_fetch_attempts"], [2])

    # 2. Recoverable failures then success: ack clears the local count and the
    #    acknowledged row is not fetched again.
    db = workdir / "recoverable.db"
    seed_db(db)
    _, report = run_child_process(
        workdir,
        "recoverable",
        config(
            db,
            "fail-twice-then-succeed",
            4,
            stop_on="succeeded:1",
            post_fetch=True,
        ),
        timeout_s,
    )
    scenarios["recoverable_then_ack"] = {
        "trajectory": expect(
            "recoverable trajectory", trajectory(report), recoverable_trajectory
        ),
        "events": report["events"],
        "row_after": report["row"],
        "local_retry_attempts": report["local_retry_attempts"],
        "post_fetch_attempts": report["post_fetch_attempts"],
    }
    expect("acked row status", report["row"]["status"], 1)
    expect("acked local count", report["local_retry_attempts"], {})
    expect("acked row not reclaimed", report["post_fetch_attempts"], [])

    # 3. complete() writes business values and the ack in one transaction and
    #    clears the local count just like ack().
    db = workdir / "complete.db"
    seed_db(db)
    _, report = run_child_process(
        workdir,
        "complete",
        config(
            db,
            "complete-after-retry",
            3,
            stop_on="succeeded:1",
            post_fetch=True,
        ),
        timeout_s,
    )
    scenarios["retry_then_complete"] = {
        "trajectory": expect(
            "complete trajectory", trajectory(report), complete_trajectory
        ),
        "events": report["events"],
        "row_after": report["row"],
        "local_retry_attempts": report["local_retry_attempts"],
        "post_fetch_attempts": report["post_fetch_attempts"],
    }
    expect("completed row status", report["row"]["status"], 1)
    expect("completed row score", report["row"]["score"], 5)
    expect("completed local count", report["local_retry_attempts"], {})
    expect("completed row not reclaimed", report["post_fetch_attempts"], [])

    # 4. Exhaust the budget, hard-exit after settlement, and restart from the
    #    same database. The second process gets the full budget again.
    db = workdir / "restart-terminal.db"
    seed_db(db)
    exit_code, first = run_child_process(
        workdir,
        "restart-terminal-1",
        config(db, "poison", 3, stop_on="failed:1", hard_exit=97),
        timeout_s,
    )
    expect("first process exit", exit_code, 97)
    expect(
        "first process trajectory",
        trajectory(first),
        restart_terminal_trajectory,
    )
    expect("first process row", read_row(db)["status"], 0)

    exit_code, second = run_child_process(
        workdir,
        "restart-terminal-2",
        config(db, "poison", 3, stop_on="failed:1", hard_exit=97),
        timeout_s,
    )
    expect("second process exit", exit_code, 97)
    expect(
        "second process trajectory",
        trajectory(second),
        restart_terminal_trajectory,
    )
    expect("second process row", read_row(db)["status"], 0)

    _, final = run_child_process(
        workdir,
        "restart-terminal-final",
        config(db, "succeed", 1, stop_on="succeeded:1", post_fetch=True),
        timeout_s,
    )
    scenarios["process_restart_after_terminal_fail"] = {
        "first_process": trajectory(first),
        "second_process": trajectory(second),
        "final_process": trajectory(final),
        "first_process_events": first["events"],
        "second_process_events": second["events"],
        "final_process_events": final["events"],
        "final_row": final["row"],
        "final_local_retry_attempts": final["local_retry_attempts"],
        "final_post_fetch_attempts": final["post_fetch_attempts"],
    }
    expect("first restart attempt", first["events"][0]["attempts"], 0)
    expect("second restart attempt", second["events"][0]["attempts"], 0)
    expect("final restart attempt", final["events"][0]["attempts"], 0)
    expect("final row status", final["row"]["status"], 1)
    expect("final local count", final["local_retry_attempts"], {})
    expect("final row not reclaimed", final["post_fetch_attempts"], [])

    # 5. Hard-exit after retry() has already applied nack. The requeued row
    #    survives in the database, but the local count does not.
    db = workdir / "restart-retry.db"
    seed_db(db)
    exit_code, first = run_child_process(
        workdir,
        "restart-retry-1",
        config(db, "poison", 5, stop_on="retried:1", hard_exit=98),
        timeout_s,
    )
    expect("retry process exit", exit_code, 98)
    expect("retry process trajectory", trajectory(first), retry_settled_trajectory)
    expect("retry process row", read_row(db)["status"], 0)

    _, second = run_child_process(
        workdir,
        "restart-retry-2",
        config(db, "succeed", 1, stop_on="succeeded:1", post_fetch=True),
        timeout_s,
    )
    scenarios["process_restart_after_retry"] = {
        "first_process": trajectory(first),
        "second_process": trajectory(second),
        "first_process_events": first["events"],
        "second_process_events": second["events"],
        "second_row": second["row"],
        "second_local_retry_attempts": second["local_retry_attempts"],
        "second_post_fetch_attempts": second["post_fetch_attempts"],
    }
    expect("retry restart attempt", second["events"][0]["attempts"], 0)
    expect("retry restart row", second["row"]["status"], 1)
    expect("retry restart count", second["local_retry_attempts"], {})
    expect("retry restart not reclaimed", second["post_fetch_attempts"], [])

    # 6. A terminal fail whose nack makes the row ineligible is not reclaimed,
    #    and its local count is dropped.
    db = workdir / "ineligible.db"
    seed_db(db)
    _, report = run_child_process(
        workdir,
        "ineligible",
        config(
            db,
            "poison",
            1,
            stop_on="failed:1",
            post_fetch=True,
            nack_status=-1,
        ),
        timeout_s,
    )
    scenarios["terminal_fail_ineligible"] = {
        "trajectory": expect(
            "ineligible trajectory", trajectory(report), ineligible_trajectory
        ),
        "events": report["events"],
        "row_after": report["row"],
        "local_retry_attempts": report["local_retry_attempts"],
        "post_fetch_attempts": report["post_fetch_attempts"],
    }
    expect("ineligible row status", report["row"]["status"], -1)
    expect("ineligible local count", report["local_retry_attempts"], {})
    expect("ineligible row not reclaimed", report["post_fetch_attempts"], [])

    return {
        "environment": environment(),
        "table_columns": table_columns(workdir / "terminal-reclaim.db"),
        "scenarios": scenarios,
        "findings": {
            "attempts_column_in_table": "attempts"
            in table_columns(workdir / "terminal-reclaim.db"),
            "same_process_budget": "0 -> 1 -> 2, then terminal fail",
            "new_source_instance_starts_at_zero": True,
            "new_process_starts_at_zero": True,
            "terminal_fail_keeps_exhausted_count_while_eligible": True,
            "terminal_fail_drops_count_when_ineligible": True,
            "ack_clears_count": True,
            "complete_clears_count": True,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("run", "child"), default="run")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    if args.command == "child":
        if args.config is None:
            parser.error("child mode requires --config")
        run_child(args.config)
        return 0

    workdir = Path(tempfile.mkdtemp(prefix="onestep-table-queue-attempts-"))
    try:
        report = run_experiment(workdir, args.timeout)
        report["workdir"] = str(workdir) if args.keep else "<removed>"
        if args.report is not None:
            write_json(args.report, report)
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    finally:
        if not args.keep:
            import shutil

            shutil.rmtree(workdir)


if __name__ == "__main__":
    raise SystemExit(main())
