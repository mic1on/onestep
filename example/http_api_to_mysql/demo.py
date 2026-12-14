"""Scheduled HTTP API -> MySQL pipeline built from existing OneStep APIs.

The demo starts a loopback-only paginated API, pulls a fixed order snapshot
one page at a time, upserts each page with ``table_sink``, and saves progress
only after that page's write has committed. It stops after one scheduled run.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

import sqlalchemy as sa
from onestep import (
    Envelope,
    ExponentialBackoff,
    HttpFetcher,
    IntervalSource,
    OneStepApp,
    ScopedState,
    TaskEventKind,
)
from onestep.retry import RetryPolicy
from onestep_sql.mysql import MySQLConnector
from onestep_sql.sqlite import SQLiteConnector

from example.http_api_to_mysql.mock_api import MockOrdersAPI

APP_NAME = "http-api-to-mysql-demo"
TASK_NAME = "sync_orders"
PROGRESS_KEY = "progress"
TARGET_TABLE = "orders_demo"
STATE_TABLE = "onestep_state"
MAX_PAGES_PER_RUN = 100
API_TOKEN_ENV = "ONESTEP_DEMO_API_TOKEN"
MYSQL_DSN_ENV = "ONESTEP_DEMO_MYSQL_DSN"
FAIL_PAGE_ENV = "ONESTEP_DEMO_API_429_PAGE"
TARGET_COLUMNS = (
    "order_id",
    "customer_name",
    "amount_cents",
    "currency",
    "ordered_at",
    "status",
    "source_updated_at",
)


def progress_state(connector: Any) -> ScopedState:
    return ScopedState(
        connector.state_store(table=STATE_TABLE),
        f"{APP_NAME}:{TASK_NAME}",
    )


async def load_progress(connector: Any) -> dict[str, Any] | None:
    return await progress_state(connector).get(PROGRESS_KEY)


def expected_rows(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for order in orders:
        amount = Decimal(str(order["amount"]["value"])) * 100
        cents = int(amount.to_integral_value())
        if amount != cents:
            raise ValueError(f"order {order['order_id']!r} amount is not a whole number of cents")
        rows.append(
            {
                "order_id": order["order_id"],
                "customer_name": " ".join(order["customer"]["name"].split()),
                "amount_cents": cents,
                "currency": str(order["amount"]["currency"]).upper(),
                "ordered_at": _utc_iso(order["created_at"]),
                "status": str(order["status"]).strip().lower(),
                "source_updated_at": _utc_iso(order["updated_at"]),
            }
        )
    return rows


def _utc_iso(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


async def create_target_table(connector: Any) -> None:
    metadata = sa.MetaData()
    sa.Table(
        TARGET_TABLE,
        metadata,
        sa.Column("order_id", sa.String(32), primary_key=True),
        sa.Column("customer_name", sa.String(128), nullable=False),
        sa.Column("amount_cents", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("ordered_at", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("source_updated_at", sa.String(32), nullable=False),
    )
    async with connector.engine.begin() as conn:
        await conn.run_sync(metadata.create_all)


def build_app(
    connector: Any,
    *,
    api_base_url: str,
    api_token: str,
    retry: RetryPolicy | None = None,
) -> OneStepApp:
    app = OneStepApp(APP_NAME, state=connector.state_store(table=STATE_TABLE))
    fetcher = HttpFetcher(
        "orders_api",
        url=f"{api_base_url}/v1/orders",
        headers={"Authorization": f"Bearer {api_token}"},
        timeout_s=5.0,
    )
    sink = connector.table_sink(
        table=TARGET_TABLE,
        mode="upsert",
        keys=("order_id",),
        update_columns=(
            "customer_name",
            "amount_cents",
            "currency",
            "ordered_at",
            "status",
            "source_updated_at",
        ),
    )
    app.register_resource("orders_api", fetcher)
    app.register_resource("orders_sink", sink)

    @app.task(
        name=TASK_NAME,
        description="Pull one page at a time, upsert it, then save progress.",
        source=IntervalSource.every(
            seconds=3600,
            immediate=True,
            overlap="skip",
            payload={"trigger": "scheduled"},
        ),
        concurrency=1,
        retry=retry
        or ExponentialBackoff(
            max_attempts=4,
            min_delay_s=0.2,
            max_delay_s=1.0,
            jitter="none",
        ),
        timeout_s=30.0,
    )
    async def sync_orders(ctx: Any, item: Any) -> None:
        await _sync_pages(ctx, fetcher, sink)

    @app.on_event
    def stop_after_terminal_event(event: Any) -> None:
        if event.task == TASK_NAME and event.kind in (
            TaskEventKind.SUCCEEDED,
            TaskEventKind.FAILED,
        ):
            app.request_shutdown()

    return app


async def _sync_pages(ctx: Any, fetcher: HttpFetcher, sink: Any) -> None:
    progress = await ctx.state.get(PROGRESS_KEY)
    if progress is None:
        progress = {
            "next_page_token": None,
            "confirmed": 0,
            "pages": 0,
            "total": None,
            "seen_tokens": [],
            "done": False,
            "retries": 0,
        }
    if progress["done"]:
        print(f"progress: already complete confirmed={progress['confirmed']} pending=0")
        return

    seen = set(progress["seen_tokens"])
    pages_this_run = 0
    while True:
        token = progress["next_page_token"]
        params = {"page_token": token} if token else None
        payload = await fetcher.fetch(params)
        items, next_token, total = _validate_page(payload)
        if progress["total"] is None:
            progress["total"] = total
        elif progress["total"] != total:
            raise RuntimeError(
                f"snapshot total changed from {progress['total']} to {total}; "
                "the API must expose a stable snapshot"
            )

        rows = expected_rows(items)
        if rows:
            await sink.send(Envelope(body=rows))
        progress["confirmed"] += len(rows)
        progress["pages"] += 1
        pages_this_run += 1
        print(
            f"page={progress['pages']} fetched={len(rows)} "
            f"confirmed={progress['confirmed']}/{total} "
            f"next={next_token or 'END'}"
        )

        if next_token is None:
            if progress["confirmed"] != total:
                raise RuntimeError(
                    f"pagination ended at {progress['confirmed']}/{total}; "
                    "refusing to mark the snapshot complete"
                )
            progress["done"] = True
            progress["next_page_token"] = None
            progress["retries"] = ctx.current.attempts
            await ctx.state.set(PROGRESS_KEY, progress)
            print(
                f"progress: done confirmed={progress['confirmed']} "
                f"pages={progress['pages']} retries={progress['retries']} pending=0"
            )
            return
        if not isinstance(next_token, str) or not next_token.strip():
            raise RuntimeError(f"invalid next_page_token {next_token!r}")
        if next_token == token or next_token in seen:
            raise RuntimeError(
                f"pagination token loop detected at {next_token!r}; refusing to continue"
            )
        if pages_this_run >= MAX_PAGES_PER_RUN:
            raise RuntimeError(
                f"page limit {MAX_PAGES_PER_RUN} reached; refusing to continue"
            )
        seen.add(next_token)
        progress["next_page_token"] = next_token
        progress["seen_tokens"] = sorted(seen)
        progress["retries"] = ctx.current.attempts
        await ctx.state.set(PROGRESS_KEY, progress)


def _validate_page(payload: Any) -> tuple[list[dict[str, Any]], str | None, int]:
    if not isinstance(payload, Mapping):
        raise RuntimeError(f"orders response must be an object, got {type(payload).__name__}")
    missing = [key for key in ("items", "next_page_token", "total") if key not in payload]
    if missing:
        raise RuntimeError(f"orders response is missing {', '.join(missing)}")
    items = payload["items"]
    if not isinstance(items, list) or not all(isinstance(item, Mapping) for item in items):
        raise RuntimeError("orders response 'items' must be a list of objects")
    next_token = payload["next_page_token"]
    if next_token is not None and not isinstance(next_token, str):
        raise RuntimeError("orders response 'next_page_token' must be a string or null")
    total = payload["total"]
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise RuntimeError("orders response 'total' must be a non-negative integer")
    return [dict(item) for item in items], next_token, total


async def verify_target(
    connector: Any,
    expected: list[dict[str, Any]],
) -> dict[str, Any]:
    actual = await read_target_rows(connector)

    wanted = {row["order_id"]: row for row in expected}
    missing = sorted(set(wanted) - set(actual))
    extra = sorted(set(actual) - set(wanted))
    mismatches: list[dict[str, Any]] = []
    for order_id in sorted(set(wanted) & set(actual)):
        for column in TARGET_COLUMNS:
            if wanted[order_id][column] != actual[order_id][column]:
                mismatches.append(
                    {
                        "order_id": order_id,
                        "column": column,
                        "expected": wanted[order_id][column],
                        "actual": actual[order_id][column],
                    }
                )
    summary = {
        "rows": len(actual),
        "expected": len(wanted),
        "missing": missing,
        "extra": extra,
        "mismatches": mismatches,
    }
    print(
        f"target: rows={summary['rows']} expected={summary['expected']} "
        f"missing={len(missing)} extra={len(extra)} field_mismatches={len(mismatches)}"
    )
    for mismatch in mismatches:
        print(
            f"  mismatch {mismatch['order_id']}.{mismatch['column']}: "
            f"expected={mismatch['expected']!r} actual={mismatch['actual']!r}"
        )
    return summary


async def read_target_rows(connector: Any) -> dict[str, dict[str, Any]]:
    async with connector.engine.connect() as conn:
        result = await conn.execute(
            sa.text(f"SELECT {', '.join(TARGET_COLUMNS)} FROM {TARGET_TABLE}")
        )
        return {row["order_id"]: dict(row) for row in result.mappings()}


async def run_once(
    connector: Any,
    api: MockOrdersAPI,
    *,
    api_token: str,
    retry: RetryPolicy | None = None,
) -> dict[str, Any]:
    await create_target_table(connector)
    app = build_app(
        connector,
        api_base_url=api.base_url,
        api_token=api_token,
        retry=retry,
    )
    await app.serve()
    return await verify_target(connector, expected_rows(api.orders()))


def _open_connector() -> tuple[Any, str, Any]:
    mysql_dsn = os.environ.get(MYSQL_DSN_ENV)
    if mysql_dsn:
        return MySQLConnector(mysql_dsn), "mysql", None
    tmpdir = tempfile.mkdtemp(prefix="onestep-http-mysql-demo-")
    path = os.path.join(tmpdir, "orders.db")
    return SQLiteConnector(path), f"sqlite {path}", tmpdir


def main() -> int:
    api_token = os.environ.get(API_TOKEN_ENV, "local-demo-token")
    api = MockOrdersAPI(token=api_token).start()
    fail_page = os.environ.get(FAIL_PAGE_ENV)
    if fail_page:
        api.fail_once(int(fail_page), 429)

    connector, target_label, tmpdir = _open_connector()
    print(f"mock API: {api.base_url} (loopback only)")
    print(f"target: {target_label}")
    print(f"auth: Authorization from {API_TOKEN_ENV}")
    if fail_page:
        print(f"fault injection: page {fail_page} returns 429 once")

    async def _run() -> dict[str, Any]:
        try:
            summary = await run_once(connector, api, api_token=api_token)
            progress = await load_progress(connector)
            print(
                f"progress: {progress}"
                if progress is not None
                else "progress: missing"
            )
            return summary
        finally:
            await connector.close()

    try:
        summary = asyncio.run(_run())
    finally:
        api.stop()
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return 0 if not summary["missing"] and not summary["extra"] and not summary["mismatches"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
