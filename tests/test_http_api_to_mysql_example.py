from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from onestep import ExponentialBackoff, MaxAttempts
from onestep_sql.sqlite import SQLiteConnector

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from example.http_api_to_mysql import demo
from example.http_api_to_mysql.mock_api import MockOrdersAPI

TOKEN = "test-token"
EXPECTED_COUNT = 7


@pytest_asyncio.fixture
async def connector(tmp_path):
    connector = SQLiteConnector(str(tmp_path / "orders.db"))
    try:
        yield connector
    finally:
        await connector.close()


def _app(connector, api: MockOrdersAPI, retry):
    return demo.build_app(
        connector,
        api_base_url=api.base_url,
        api_token=TOKEN,
        retry=retry,
    )


def _assert_clean(summary) -> None:
    assert summary == {
        "rows": EXPECTED_COUNT,
        "expected": EXPECTED_COUNT,
        "missing": [],
        "extra": [],
        "mismatches": [],
    }


async def _assert_literal_rows(connector) -> None:
    rows = await demo.read_target_rows(connector)
    assert rows["ORD-1001"] == {
        "order_id": "ORD-1001",
        "customer_name": "Lin Wei",
        "amount_cents": 12990,
        "currency": "CNY",
        "ordered_at": "2026-01-05T01:15:00Z",
        "status": "paid",
        "source_updated_at": "2026-01-05T01:16:00Z",
    }
    assert rows["ORD-1003"] == {
        "order_id": "ORD-1003",
        "customer_name": "Zhao Min",
        "amount_cents": 100000,
        "currency": "CNY",
        "ordered_at": "2026-01-05T16:00:00Z",
        "status": "refunded",
        "source_updated_at": "2026-01-06T00:30:00Z",
    }
    assert rows["ORD-1004"]["customer_name"] == "Sun Li"
    assert rows["ORD-1004"]["amount_cents"] == 5
    assert rows["ORD-1002"]["currency"] == "CNY"


@pytest.mark.asyncio
async def test_scheduled_round_confirms_every_field(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    try:
        await demo.create_target_table(connector)
        app = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(app.serve(), timeout=10)

        _assert_clean(await demo.verify_target(connector, demo.expected_rows(api.orders())))
        await _assert_literal_rows(connector)
        progress = await demo.load_progress(connector)
        assert progress["done"] is True
        assert progress["confirmed"] == EXPECTED_COUNT
        assert progress["pages"] == 3
        assert progress["retries"] == 0
        assert api.requested_pages() == [1, 2, 3]
    finally:
        api.stop()


@pytest.mark.asyncio
async def test_one_429_is_retried_with_bounded_backoff(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    api.fail_once(2, 429)
    try:
        await demo.create_target_table(connector)
        app = _app(
            connector,
            api,
            ExponentialBackoff(
                max_attempts=3,
                min_delay_s=0.05,
                max_delay_s=0.1,
                jitter="none",
            ),
        )
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(app.serve(), timeout=10)
        elapsed = asyncio.get_running_loop().time() - started

        assert elapsed >= 0.05
        _assert_clean(await demo.verify_target(connector, demo.expected_rows(api.orders())))
        await _assert_literal_rows(connector)
        assert api.requests_for(2) == [429, 200]
        progress = await demo.load_progress(connector)
        assert progress["done"] is True
        assert progress["confirmed"] == EXPECTED_COUNT
        assert progress["retries"] == 1
    finally:
        api.stop()


@pytest.mark.asyncio
async def test_next_run_resumes_from_the_saved_page(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    api.fail_once(3, 503)
    try:
        await demo.create_target_table(connector)
        first = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(first.serve(), timeout=10)

        progress = await demo.load_progress(connector)
        assert progress["done"] is False
        assert progress["confirmed"] == 6
        assert progress["next_page_token"] == "p3"
        summary = await demo.verify_target(connector, demo.expected_rows(api.orders()))
        assert summary["rows"] == 6

        second = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(second.serve(), timeout=10)

        _assert_clean(await demo.verify_target(connector, demo.expected_rows(api.orders())))
        await _assert_literal_rows(connector)
        assert api.requested_pages() == [1, 2, 3, 3]
        progress = await demo.load_progress(connector)
        assert progress["done"] is True
        assert progress["confirmed"] == EXPECTED_COUNT
    finally:
        api.stop()


@pytest.mark.asyncio
async def test_lost_progress_replays_pages_without_duplicate_rows(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    try:
        await demo.create_target_table(connector)
        first = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(first.serve(), timeout=10)
        _assert_clean(await demo.verify_target(connector, demo.expected_rows(api.orders())))
        await _assert_literal_rows(connector)

        await demo.progress_state(connector).delete(demo.PROGRESS_KEY)
        second = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(second.serve(), timeout=10)

        _assert_clean(await demo.verify_target(connector, demo.expected_rows(api.orders())))
        assert api.requested_pages() == [1, 2, 3, 1, 2, 3]
        progress = await demo.load_progress(connector)
        assert progress["done"] is True
        assert progress["confirmed"] == EXPECTED_COUNT
    finally:
        api.stop()


@pytest.mark.asyncio
async def test_token_loop_fails_instead_of_requesting_forever(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    api.repeat_token_on_page = 2
    try:
        await demo.create_target_table(connector)
        app = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(app.serve(), timeout=10)

        assert api.requested_pages() == [1, 2]
        progress = await demo.load_progress(connector)
        assert progress["done"] is False
        assert progress["next_page_token"] == "p2"
        assert progress["confirmed"] == 3
        summary = await demo.verify_target(connector, demo.expected_rows(api.orders()))
        assert summary["rows"] == 6
        assert summary["missing"] == ["ORD-1007"]
    finally:
        api.stop()


@pytest.mark.asyncio
async def test_missing_next_token_is_not_reported_as_complete(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    api.omit_next_token_on_page = 2
    try:
        await demo.create_target_table(connector)
        app = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(app.serve(), timeout=10)

        assert api.requested_pages() == [1, 2]
        progress = await demo.load_progress(connector)
        assert progress["done"] is False
        assert progress["next_page_token"] == "p2"
        assert progress["confirmed"] == 3
        summary = await demo.verify_target(connector, demo.expected_rows(api.orders()))
        assert summary["rows"] == 3
    finally:
        api.stop()


@pytest.mark.asyncio
async def test_early_end_is_not_reported_as_complete(connector):
    api = MockOrdersAPI(token=TOKEN).start()
    api.end_early_on_page = 2
    try:
        await demo.create_target_table(connector)
        app = _app(connector, api, MaxAttempts(max_attempts=1))
        await asyncio.wait_for(app.serve(), timeout=10)

        assert api.requested_pages() == [1, 2]
        progress = await demo.load_progress(connector)
        assert progress["done"] is False
        assert progress["confirmed"] == 3
        summary = await demo.verify_target(connector, demo.expected_rows(api.orders()))
        assert summary["rows"] == 6
        assert summary["missing"] == ["ORD-1007"]
    finally:
        api.stop()
