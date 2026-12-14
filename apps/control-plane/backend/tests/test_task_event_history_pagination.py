"""Paging for the merged runtime-event / control-command task history.

``build_task_event_history_items`` used to load every matching row from both
sources, merge and sort them in Python, then slice a page out. It now pages in
SQL. These tests pin two things the rewrite can silently break:

* the executed SQL really carries ``LIMIT`` / ``OFFSET`` (no unbounded row
  materialization comes back), and
* the new implementation returns exactly what the old one did, page by page.

The reference implementation below is the old algorithm kept verbatim in the
test so the equivalence check has something to compare against.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from onestep_control_plane_api.api.query_support import (
    TASK_EVENT_HISTORY_COMMAND_KINDS,
    TASK_EVENT_HISTORY_RUNTIME_KINDS,
    build_task_command_history_item,
    build_task_event_history_items,
    build_task_runtime_history_item,
)
from onestep_control_plane_api.db.models import (
    AgentCommand,
    Instance,
    Service,
    TaskDefinition,
    TaskEvent,
)
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

TASK_NAME = "sync_users"
OTHER_TASK_NAME = "other_task"


def reference_history_items(
    db: Session,
    *,
    service_id,
    task_name: str,
    lookback_started_at: datetime,
    kinds: list[str],
    limit: int,
    offset: int,
):
    """The pre-#270 algorithm: load everything, filter, sort and slice in Python."""

    selected_kinds = set(kinds)
    runtime_kinds = selected_kinds.intersection(TASK_EVENT_HISTORY_RUNTIME_KINDS)
    command_kinds = selected_kinds.intersection(TASK_EVENT_HISTORY_COMMAND_KINDS)

    runtime_events = []
    if not selected_kinds or runtime_kinds:
        runtime_filters = [
            TaskEvent.service_id == service_id,
            TaskEvent.task_name == task_name,
            TaskEvent.occurred_at >= lookback_started_at,
        ]
        if runtime_kinds:
            runtime_filters.append(TaskEvent.kind.in_(runtime_kinds))
        runtime_events = db.scalars(select(TaskEvent).where(*runtime_filters)).all()

    command_time = func.coalesce(
        AgentCommand.finished_at,
        AgentCommand.acked_at,
        AgentCommand.dispatched_at,
        AgentCommand.created_at,
    )
    commands = []
    if not selected_kinds or command_kinds:
        command_filters = [
            AgentCommand.service_id == service_id,
            AgentCommand.kind.in_(command_kinds or TASK_EVENT_HISTORY_COMMAND_KINDS),
            command_time >= lookback_started_at,
        ]
        commands = db.scalars(select(AgentCommand).where(*command_filters)).all()

    history_items = [build_task_runtime_history_item(item) for item in runtime_events]
    for command in commands:
        if command.args_json.get("task_name") != task_name:
            continue
        history_items.append(build_task_command_history_item(command, task_name=task_name))

    history_items.sort(key=lambda item: (item.occurred_at, item.id), reverse=True)
    total = len(history_items)
    return history_items[offset : offset + limit], total


def seed_service(db: Session, *, name: str, environment: str) -> Service:
    service = Service(
        name=name,
        environment=environment,
        latest_deployment_version="1.0.0",
    )
    db.add(service)
    db.flush()
    return service


def seed_instance(db: Session, service: Service) -> Instance:
    instance = Instance(
        service=service,
        instance_id=uuid4(),
        node_name="vm-history",
        hostname="vm-history",
        pid=1,
        deployment_version="1.0.0",
        onestep_version="1.0.0",
        python_version="3.11.14",
        started_at=datetime(2026, 3, 8, 17, 29, 50, tzinfo=UTC),
        status="ok",
    )
    db.add(instance)
    db.flush()
    return instance


def seed_event(
    db: Session,
    service: Service,
    instance: Instance,
    *,
    event_id: str,
    occurred_at: datetime,
    kind: str = "succeeded",
    task_name: str = TASK_NAME,
) -> TaskEvent:
    task_event = TaskEvent(
        event_id=event_id,
        service=service,
        instance_id=instance.instance_id,
        task_name=task_name,
        kind=kind,
        occurred_at=occurred_at,
        received_at=occurred_at,
        created_at=occurred_at,
        meta_json={},
    )
    db.add(task_event)
    db.flush()
    return task_event


def seed_command(
    db: Session,
    service: Service,
    instance: Instance,
    *,
    command_id: str,
    occurred_at: datetime,
    kind: str = "pause_task",
    args_json: dict[str, object],
) -> AgentCommand:
    command = AgentCommand(
        command_id=command_id,
        service=service,
        instance_id=instance.instance_id,
        kind=kind,
        args_json=args_json,
        timeout_s=15,
        status="succeeded",
        created_at=occurred_at,
        updated_at=occurred_at,
        finished_at=occurred_at,
    )
    db.add(command)
    db.flush()
    return command


@pytest.fixture()
def history_dataset(db_session: Session) -> tuple[Service, datetime]:
    """A history where the interesting cases all appear in one ordering."""

    base = datetime(2026, 3, 9, 12, 0, 0, tzinfo=UTC)
    service = seed_service(db_session, name="billing-sync", environment="prod")
    instance = seed_instance(db_session, service)
    db_session.add(
        TaskDefinition(
            service=service,
            task_name=TASK_NAME,
            source_name="interval:3600s",
            source_kind="interval",
        )
    )
    db_session.flush()

    # Two runtime events share second 5 and two share second 10; the commands at
    # 5/10/20 land on the same instants, so the cross-source tie-break is
    # exercised on every page size.
    for event_id, seconds, kind in (
        ("evt_a_started", 0, "started"),
        ("evt_b_failed", 5, "failed"),
        ("evt_c_succeeded", 5, "succeeded"),
        ("evt_d_retried", 10, "retried"),
        ("evt_e_succeeded", 10, "succeeded"),
        ("evt_f_dead_lettered", 20, "dead_lettered"),
    ):
        seed_event(
            db_session,
            service,
            instance,
            event_id=event_id,
            occurred_at=base + timedelta(seconds=seconds),
            kind=kind,
        )
    # Outside the lookback window.
    seed_event(
        db_session,
        service,
        instance,
        event_id="evt_ancient",
        occurred_at=base - timedelta(minutes=30),
    )
    # Same instant as two runtime events, but another task.
    seed_event(
        db_session,
        service,
        instance,
        event_id="evt_other_task",
        occurred_at=base + timedelta(seconds=10),
        task_name=OTHER_TASK_NAME,
    )

    for command_id, seconds, kind, args in (
        ("cmd_a_pause", 5, "pause_task", {"task_name": TASK_NAME}),
        ("cmd_b_resume", 10, "resume_task", {"task_name": TASK_NAME}),
        ("cmd_c_run_once", 20, "run_task_once", {"task_name": TASK_NAME}),
        # Matches the time window but not the task: excluded from the page and
        # from `total` alike.
        ("cmd_other_task", 15, "pause_task", {"task_name": OTHER_TASK_NAME}),
        # Not a history command kind at all.
        ("cmd_service_restart", 30, "restart", {}),
        # A command with no task_name in args at all.
        ("cmd_no_task_name", 18, "pause_task", {}),
    ):
        seed_command(
            db_session,
            service,
            instance,
            command_id=command_id,
            occurred_at=base + timedelta(seconds=seconds),
            kind=kind,
            args_json=args,
        )
    db_session.commit()
    return service, base - timedelta(minutes=15)


def test_pagination_matches_the_python_side_reference_page_by_page(
    db_session: Session,
    history_dataset: tuple[Service, datetime],
) -> None:
    service, lookback_started_at = history_dataset

    tested_rows = 0
    for kinds in (
        [],
        ["succeeded"],
        ["started", "pause_task"],
        ["run_task_once"],
        ["failed"],
        ["restart_task"],
    ):
        reference_items, reference_total = reference_history_items(
            db_session,
            service_id=service.id,
            task_name=TASK_NAME,
            lookback_started_at=lookback_started_at,
            kinds=kinds,
            limit=10_000,
            offset=0,
        )
        assert reference_total == len(reference_items)
        tested_rows += reference_total
        for limit in (1, 2, 3, 20):
            for offset in range(0, reference_total + 3):
                expected_page, expected_total = reference_history_items(
                    db_session,
                    service_id=service.id,
                    task_name=TASK_NAME,
                    lookback_started_at=lookback_started_at,
                    kinds=kinds,
                    limit=limit,
                    offset=offset,
                )
                items, total = build_task_event_history_items(
                    db_session,
                    service_id=service.id,
                    task_name=TASK_NAME,
                    lookback_started_at=lookback_started_at,
                    kinds=kinds,
                    limit=limit,
                    offset=offset,
                )
                assert total == reference_total
                assert expected_total == reference_total
                assert [item.model_dump() for item in items] == [
                    item.model_dump() for item in expected_page
                ], f"kinds={kinds} limit={limit} offset={offset}"
    assert tested_rows > 9, "the fixture must exercise more than one kind filter"


def test_history_orders_runtime_before_command_at_the_same_instant(
    db_session: Session,
    history_dataset: tuple[Service, datetime],
) -> None:
    service, lookback_started_at = history_dataset

    items, total = build_task_event_history_items(
        db_session,
        service_id=service.id,
        task_name=TASK_NAME,
        lookback_started_at=lookback_started_at,
        kinds=[],
        limit=20,
        offset=0,
    )

    assert total == 9
    assert [item.id for item in items] == [
        "runtime:evt_f_dead_lettered",
        "command:cmd_c_run_once",
        "runtime:evt_e_succeeded",
        "runtime:evt_d_retried",
        "command:cmd_b_resume",
        "runtime:evt_c_succeeded",
        "runtime:evt_b_failed",
        "command:cmd_a_pause",
        "runtime:evt_a_started",
    ]


def test_history_total_ignores_commands_for_other_tasks(
    db_session: Session,
    history_dataset: tuple[Service, datetime],
) -> None:
    service, lookback_started_at = history_dataset

    _, total = build_task_event_history_items(
        db_session,
        service_id=service.id,
        task_name=TASK_NAME,
        lookback_started_at=lookback_started_at,
        kinds=[],
        limit=20,
        offset=0,
    )
    other_task_items, other_task_total = build_task_event_history_items(
        db_session,
        service_id=service.id,
        task_name=OTHER_TASK_NAME,
        lookback_started_at=lookback_started_at,
        kinds=[],
        limit=20,
        offset=0,
    )

    assert total == 9
    assert other_task_total == 2
    assert [item.id for item in other_task_items] == [
        "command:cmd_other_task",
        "runtime:evt_other_task",
    ]


def test_history_offset_past_the_end_returns_an_empty_page(
    db_session: Session,
    history_dataset: tuple[Service, datetime],
) -> None:
    service, lookback_started_at = history_dataset

    items, total = build_task_event_history_items(
        db_session,
        service_id=service.id,
        task_name=TASK_NAME,
        lookback_started_at=lookback_started_at,
        kinds=[],
        limit=20,
        offset=50,
    )

    assert items == []
    assert total == 9


def _task_event_history_statements(
    engine, run: Callable[[], object]
) -> tuple[list[str], list[str]]:
    """Capture every statement executed while ``run()`` is called."""

    captured: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        captured.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    history_statements = [
        statement
        for statement in captured
        if "FROM task_events" in statement or "FROM agent_commands" in statement
    ]
    return captured, history_statements


def _is_bounded_history_statement(statement: str) -> bool:
    """True when a statement touching the history sources cannot return every row.

    The three legal shapes are the paged key query (``LIMIT``), the row
    re-fetch for that page (``IN``), and the count (``COUNT(*)``). The
    pre-#270 shape — a plain ``SELECT ... FROM task_events WHERE ...`` — is none
    of them.
    """

    normalized = " ".join(statement.split()).upper()
    return "LIMIT" in normalized or " IN (" in normalized or normalized.startswith("SELECT COUNT(")


def test_bounded_history_statement_predicate_rejects_the_old_full_table_read() -> None:
    old_runtime_read = (
        "SELECT task_events.id, task_events.event_id, task_events.occurred_at "
        "FROM task_events WHERE task_events.service_id = ? AND task_events.task_name = ?"
    )

    assert not _is_bounded_history_statement(old_runtime_read)
    assert _is_bounded_history_statement(
        "SELECT anon.occurred_at, anon.sort_id FROM ("
        "SELECT task_events.occurred_at AS occurred_at FROM task_events "
        "UNION ALL SELECT agent_commands.created_at AS occurred_at FROM agent_commands"
        ") AS anon ORDER BY anon.occurred_at DESC LIMIT ? OFFSET ?"
    )
    assert _is_bounded_history_statement(
        "SELECT task_events.id FROM task_events WHERE task_events.event_id IN (?, ?)"
    )
    assert _is_bounded_history_statement(
        "SELECT count(*) AS count_1 FROM task_events WHERE task_events.service_id = ?"
    )


def test_history_sql_pages_in_the_database_instead_of_loading_every_row(
    db_session: Session,
    history_dataset: tuple[Service, datetime],
) -> None:
    service, lookback_started_at = history_dataset
    engine = db_session.get_bind()

    _, history_statements = _task_event_history_statements(
        engine,
        lambda: build_task_event_history_items(
            db_session,
            service_id=service.id,
            task_name=TASK_NAME,
            lookback_started_at=lookback_started_at,
            kinds=[],
            limit=20,
            offset=1,
        ),
    )

    normalized = [" ".join(statement.split()).upper() for statement in history_statements]
    paged = [statement for statement in normalized if "LIMIT" in statement]
    assert paged, "the history query must carry LIMIT"
    assert any("OFFSET" in statement for statement in paged), "the history query must carry OFFSET"
    assert any("UNION ALL" in statement for statement in paged), (
        "both sources must be paged through one merged, ordered key set"
    )

    for statement in normalized:
        assert _is_bounded_history_statement(statement), (
            f"unbounded history row materialization is back: {statement}"
        )
