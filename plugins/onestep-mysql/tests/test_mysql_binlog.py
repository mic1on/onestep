from __future__ import annotations

import asyncio
import time
from collections import deque
from types import SimpleNamespace

import pytest
from onestep_mysql import MySQLConnector, connector
from onestep_mysql.connector import _binlog_payload, _BinlogToken

from onestep.state import InMemoryCursorStore
from onestep_sql.mysql import connector as sql_connector


class FailOnceStore(InMemoryCursorStore):
    def __init__(self, initial) -> None:
        super().__init__()
        self.initial = initial
        self.save_calls = 0

    async def load(self, key):
        if self.initial is not None:
            value, self.initial = self.initial, None
            return value
        return await super().load(key)

    async def save(self, key, value):
        self.save_calls += 1
        if self.save_calls == 1:
            raise RuntimeError("state unavailable")
        await super().save(key, value)


def _binlog_rows(*entries):
    return deque(
        (
            {"id": row_id, "binlog": {"file": "mysql-bin.000001", "pos": pos}},
            _BinlogToken("mysql-bin.000001", pos, row=row, rows=rows),
        )
        for row_id, pos, row, rows in entries
    )


def test_mysql_binlog_cursor_advances_in_order() -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = InMemoryCursorStore()
        source = db.binlog(
            server_id=18491,
            schemas=("onestep",),
            tables=("orders",),
            state=state,
            state_key="orders-cdc",
        )
        first = _BinlogToken(file="mysql-bin.000001", pos=120, row=0)
        second = _BinlogToken(file="mysql-bin.000001", pos=240, row=0)
        source._track_pending(first)
        source._track_pending(second)

        await source.ack_token(second)
        assert await state.load("orders-cdc") is None

        await source.ack_token(first)
        assert await state.load("orders-cdc") == {"file": "mysql-bin.000001", "pos": 240}
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_cursor_waits_for_all_rows_in_same_event() -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = InMemoryCursorStore()
        source = db.binlog(
            server_id=18491,
            state=state,
            state_key="multi-row",
        )
        first = _BinlogToken(file="mysql-bin.000001", pos=120, row=0, rows=2)
        second = _BinlogToken(file="mysql-bin.000001", pos=120, row=1, rows=2)
        source._track_pending(first)
        source._track_pending(second)

        await source.ack_token(first)
        assert await state.load("multi-row") is None

        await source.ack_token(second)
        assert await state.load("multi-row") == {"file": "mysql-bin.000001", "pos": 120}
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_payload_shapes_update_events() -> None:
    event = SimpleNamespace(schema="onestep", table="orders", timestamp=1710000000)
    payload = _binlog_payload(
        event,
        {
            "before_values": {"id": 1, "status": "pending"},
            "after_values": {"id": 1, "status": "paid"},
        },
        "update",
        file="mysql-bin.000001",
        pos=456,
    )

    assert payload == {
        "schema": "onestep",
        "table": "orders",
        "event": "update",
        "before_values": {"id": 1, "status": "pending"},
        "values": {"id": 1, "status": "paid"},
        "binlog": {
            "file": "mysql-bin.000001",
            "pos": 456,
            "timestamp": 1710000000,
        },
    }


@pytest.mark.parametrize(
    ("action", "expected_attempts"),
    [("retry", 1), ("release_unstarted", 0)],
)
def test_mysql_binlog_retry_and_release_redeliver_without_crossing_checkpoint(
    action: str, expected_attempts: int
) -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = InMemoryCursorStore()
        await state.save("cdc", {"file": "mysql-bin.000001", "pos": 100})
        source = db.binlog(server_id=18491, state=state, state_key="cdc")
        rows = _binlog_rows((1, 120, 0, 1), (2, 240, 0, 1))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]

        first, = await source.fetch(1)
        await getattr(first, action)()
        redelivered, = await source.fetch(1)
        assert redelivered.payload["id"] == 1
        assert redelivered.envelope.attempts == expected_attempts
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 100}

        await redelivered.ack()
        second, = await source.fetch(1)
        assert second.payload["id"] == 2
        await second.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 240}
        assert await source.fetch(1) == []
        assert not source._pending
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_terminal_fail_settles_token() -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = InMemoryCursorStore()
        await state.save("cdc", {"file": "mysql-bin.000001", "pos": 100})
        source = db.binlog(server_id=18491, state=state, state_key="cdc")
        rows = _binlog_rows((1, 120, 0, 1), (2, 240, 0, 1))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]

        first, = await source.fetch(1)
        await first.fail(RuntimeError("poison record"))
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 120}

        second, = await source.fetch(1)
        await second.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 240}
        assert not source._pending
        await db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("blocking", [False, True])
def test_mysql_binlog_delayed_retry_does_not_block_later_records(monkeypatch, blocking: bool) -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = InMemoryCursorStore()
        await state.save("cdc", {"file": "mysql-bin.000001", "pos": 100})
        source = db.binlog(server_id=18491, state=state, state_key="cdc", blocking=blocking)
        rows = _binlog_rows((1, 120, 0, 1), (2, 240, 0, 1))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]

        first, = await source.fetch(1)
        now = 1000.0
        monkeypatch.setattr(connector.time, "monotonic", lambda: now)
        await first.retry(delay_s=60)
        second, = await source.fetch(1)
        assert second.payload["id"] == 2
        await second.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 100}

        now += 60
        redelivered, = await source.fetch(1)
        assert redelivered.payload["id"] == 1
        await redelivered.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 240}
        assert not source._pending
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_state_save_failure_keeps_prefix_retryable() -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = FailOnceStore({"file": "mysql-bin.000001", "pos": 100})
        source = db.binlog(server_id=18491, state=state, state_key="cdc")
        rows = _binlog_rows((1, 120, 0, 1), (2, 240, 0, 1))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]
        first, second = await source.fetch(2)

        await second.ack()
        with pytest.raises(RuntimeError, match="state unavailable"):
            await first.ack()

        assert list(source._pending) == [first._token, second._token]
        assert source._committed == _BinlogToken("mysql-bin.000001", 100)
        assert await state.load("cdc") is None

        await first.retry()
        redelivered, = await source.fetch(1)
        assert redelivered.payload["id"] == 1
        await redelivered.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 240}
        assert not source._pending
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_retry_waits_for_every_row_in_event() -> None:
    async def scenario() -> None:
        db = MySQLConnector("sqlite:///:memory:")
        state = InMemoryCursorStore()
        await state.save("cdc", {"file": "mysql-bin.000001", "pos": 100})
        source = db.binlog(server_id=18491, state=state, state_key="cdc")
        rows = _binlog_rows((1, 120, 0, 2), (2, 120, 1, 2))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]

        first, = await source.fetch(1)
        await first.retry()
        second, = await source.fetch(1)
        assert second.payload["id"] == 1
        third, = await source.fetch(1)
        assert third.payload["id"] == 2
        await third.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 100}
        await second.ack()
        assert await state.load("cdc") == {"file": "mysql-bin.000001", "pos": 120}
        await db.close()

    asyncio.run(scenario())


async def _make_bounded_source(state, monkeypatch, *, max_pending_rows=3, **options):
    db = MySQLConnector("sqlite:///:memory:")
    monkeypatch.setattr(sql_connector.time, "monotonic", lambda: 1000.0)
    await state.save("cdc", {"file": "mysql-bin.000001", "pos": 100})
    source = db.binlog(
        server_id=18491,
        state=state,
        state_key="cdc",
        max_pending_rows=max_pending_rows,
        **options,
    )
    return db, source


def test_mysql_binlog_pending_limit_stops_reading_and_delivering(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        rows = _binlog_rows(*((index, 100 + index, 0, 1) for index in range(12)))
        read_calls = 0

        def fetch_sync(limit):
            nonlocal read_calls
            read_calls += 1
            return [rows.popleft() for _ in range(min(limit, len(rows)))]

        source._fetch_sync = fetch_sync
        batch = await source.fetch(3)
        assert len(batch) == 3
        await batch[0].retry(delay_s=3600)

        for _ in range(3):
            assert await source.fetch(3) == []
            assert len(source._pending) == 3
            assert not source._ready
            assert not source._buffered
        assert read_calls == 1

        monkeypatch.setattr(sql_connector.time, "monotonic", lambda: 4600.0)
        replayed, = await source.fetch(1)
        assert replayed.payload["id"] == 0
        await replayed.ack()
        assert len(source._pending) == 2
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_due_retry_is_delivered_when_full(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        rows = _binlog_rows(*((index, 100 + index, 0, 1) for index in range(6)))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]
        batch = await source.fetch(3)
        await batch[0].retry(delay_s=10)
        assert await source.fetch(3) == []
        monkeypatch.setattr(sql_connector.time, "monotonic", lambda: 1010.0)
        replayed, = await source.fetch(1)
        assert replayed.payload["id"] == 0
        await replayed.ack()
        assert len(source._pending) == 2
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_ack_wakes_full_fetch(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        rows = _binlog_rows(*((index, 100 + index, 0, 1) for index in range(6)))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]
        batch = await source.fetch(3)
        await batch[0].retry(delay_s=3600)
        assert await source.fetch(3) == []
        delivered = await source.fetch(3)
        assert delivered == []
        fetching = asyncio.create_task(source.fetch(3))
        await asyncio.sleep(0)
        await batch[1].ack()
        blocked = await asyncio.wait_for(fetching, timeout=1)
        assert blocked == []
        assert len(source._pending) == 3
        await batch[1].ack()
        await batch[2].ack()
        await source.fetch(3)
        assert len(source._pending) == 3
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_multirow_boundary_does_not_half_checkpoint(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        rows = _binlog_rows(
            (0, 100, 0, 2),
            (1, 100, 1, 2),
            (2, 200, 0, 1),
            (3, 300, 0, 1),
        )
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]
        batch = await source.fetch(3)
        await batch[0].ack()
        assert await source.state.load("cdc") == {"file": "mysql-bin.000001", "pos": 100}
        assert len(source._pending) == 3
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_ack_keeps_acked_set_identity(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        rows = _binlog_rows(*((index, 100 + index, 0, 1) for index in range(3)))
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]
        batch = await source.fetch(3)
        acked = source._acked
        await batch[0].ack()
        assert source._acked is acked
        await batch[1].ack()
        assert source._acked is acked
        await batch[2].ack()
        assert source._acked is acked
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_ack_uses_token_identity_not_value_equality(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        first = _BinlogToken(file="mysql-bin.000001", pos=120, row=0, rows=1)
        duplicate = _BinlogToken(file="mysql-bin.000001", pos=120, row=0, rows=1)
        assert first == duplicate and first is not duplicate
        source._track_pending(first)
        source._track_pending(duplicate)

        await source.ack_token(duplicate)
        assert await source.state.load("cdc") == {"file": "mysql-bin.000001", "pos": 100}

        await source.ack_token(first)
        assert await source.state.load("cdc") == {"file": "mysql-bin.000001", "pos": 120}
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_full_window_ack_is_not_quadratic(monkeypatch) -> None:
    async def scenario() -> None:
        cap = 10_000
        db, source = await _make_bounded_source(
            InMemoryCursorStore(), monkeypatch, max_pending_rows=cap, batch_size=cap
        )
        rows = deque(
            (
                {"id": index, "binlog": {"file": "mysql-bin.000001", "pos": 100 + index}},
                _BinlogToken("mysql-bin.000001", 100 + index, row=0, rows=1),
            )
            for index in range(cap)
        )
        source._fetch_sync = lambda limit: [rows.popleft() for _ in range(min(limit, len(rows)))]
        batch = await source.fetch(cap)
        await batch[0].retry(delay_s=3600)

        started = time.perf_counter()
        for delivery in reversed(batch[1:]):
            await delivery.ack()
        elapsed = time.perf_counter() - started

        assert len(source._pending) == cap
        assert elapsed < 1.5
        await db.close()

    asyncio.run(scenario())


def test_mysql_binlog_close_clears_backpressure_state(monkeypatch) -> None:
    async def scenario() -> None:
        db, source = await _make_bounded_source(InMemoryCursorStore(), monkeypatch)
        token = _BinlogToken(file="mysql-bin.000001", pos=999, row=0, rows=1)
        source._deferred_rows = [({"id": 999}, token)]
        source._pending_full = True
        await source.close()

        assert source._deferred_rows is None
        assert source._pending_full is False
        assert not source._pending_ids
        assert not source._acked
        source._fetch_sync = lambda limit: []
        assert await source.fetch(3) == []
        await db.close()

    asyncio.run(scenario())
