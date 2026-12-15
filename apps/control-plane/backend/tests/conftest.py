import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Generator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from onestep_control_plane_api.auth.service import LocalAuthService
from onestep_control_plane_api.core.settings import settings
from onestep_control_plane_api.db import session as db_session_module
from onestep_control_plane_api.db.base import Base
from onestep_control_plane_api.db.session import (
    SessionLocal,
    async_connect_args,
    create_async_session_factory,
    get_db_session,
    install_checkout_cleanup,
)
from onestep_control_plane_api.main import app
from onestep_control_plane_api.ops.readiness import (
    build_default_background_task_states,
    get_expected_migration_heads,
)
from onestep_control_plane_api.workers.notification_outbox_worker import (
    NOTIFICATION_OUTBOX_WORKER_NAME,
)
from onestep_control_plane_api.workers.notification_scanner import (
    NOTIFICATION_MISSED_START_SCANNER_NAME,
)
from onestep_control_plane_api.workers.retention_worker import RETENTION_WORKER_NAME
from sqlalchemy import create_engine, event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

TEST_INGEST_TOKEN = "test-ingest-token"
TEST_WORKER_AGENT_REGISTRATION_TOKEN = "test-worker-registration-token"
TEST_HEAD_REVISION = get_expected_migration_heads()[0]


class _AiosqliteLifecycleProbe:
    """Fail the suite when an aiosqlite connection abandons its sqlite3 handle (#319).

    ``aiosqlite.Connection._connect`` catches ``BaseException``, calls
    ``stop()`` without awaiting the future it returns, and clears
    ``_connection``. ``__del__`` then returns early because it sees no
    connection, so nothing ever closes the ``sqlite3`` connection the connector
    already produced. The queued ``stop()`` runs whenever the worker thread
    reaches it — after the owning loop closed — and ``call_soon_threadsafe``
    raises ``RuntimeError: Event loop is closed``. pytest surfaces that as
    ``PytestUnhandledThreadExceptionWarning`` beside a *passing* test.

    The probe judges the one fact that decides whether that can happen: was the
    ``sqlite3.Connection`` the connector produced ever closed? It wraps the
    connector's result, so the handle is observed directly rather than inferred
    from ``stop()`` bookkeeping. ``__del__`` passes this test — it calls
    ``stop()``, whose queued function does close the handle — while a cancelled
    ``_connect`` fails it, because the handle was never assigned to the driver
    and nothing else knows about it. An earlier version judged "``stop()``
    returned a future that was never awaited" and produced exactly that false
    positive.

    Handles that are already closed are dropped at each test's teardown — a
    closed handle can never leak — so what stays referenced until session end is
    only the connections still open, which is zero on a healthy run. The verdict
    is therefore not sensitive to when the collector runs, and the probe does not
    keep the suite's ~600 closed connections alive. Cost: one wrapper closure
    and two dict entries per connection, one ``total_changes`` read per handle at
    teardown. No extra round trips, no sleeps, no polling.
    """

    def __init__(self) -> None:
        self._handles: list[object] = []
        self._owners: dict[int, str] = {}
        self._sqlite3: object | None = None
        self._test = "<none>"
        self._enabled = False

    def install(self) -> None:
        try:
            import sqlite3

            import aiosqlite.core as core
        except ImportError:  # pragma: no cover - aiosqlite is a dev/test extra
            return

        self._sqlite3 = sqlite3
        original_init = core.Connection.__init__
        probe = self

        def _init(connection: object, connector: object, *args: object, **kwargs: object):
            def recording_connector():
                handle = connector()
                # Referenced until this test's teardown, so the verdict can still
                # ask the handle whether it was closed; a closed one is dropped
                # there and never pinned.
                probe._handles.append(handle)
                probe._owners[id(handle)] = probe._test
                return handle

            original_init(connection, recording_connector, *args, **kwargs)

        core.Connection.__init__ = _init
        self._enabled = True

    def start_test(self, nodeid: str) -> None:
        self._test = nodeid

    def finish_test(self) -> None:
        """Forget the handles this test already closed.

        A closed handle cannot leak, so keeping it would only pin the object.
        What survives into the next test is a connection that was still open at
        teardown, which is exactly the set worth judging at session end.
        """

        if not self._enabled or self._sqlite3 is None:
            return
        self._handles = [
            handle
            for handle in self._handles
            if not self._is_closed(handle, self._sqlite3)
        ]

    def finish_session(self) -> None:
        """Report every sqlite3 handle that no code path ever closed.

        Closing a ``sqlite3.Connection`` is the only way to release it, and the
        driver's own ``close()`` and its ``__del__`` both end up calling it, so
        an unclosed handle is precisely the connection that will later be
        finalized by the interpreter after its worker thread has already tried
        to write into the dead loop.
        """

        if not self._enabled or self._sqlite3 is None:
            return
        abandoned: dict[str, int] = {}
        for handle in self._handles:
            if self._is_closed(handle, self._sqlite3):
                continue
            owner = self._owners[id(handle)]
            abandoned[owner] = abandoned.get(owner, 0) + 1
        self._handles = []
        self._owners = {}
        if abandoned:
            detail = "; ".join(f"{test} ({count})" for test, count in abandoned.items())
            raise AssertionError(
                "an aiosqlite connection abandoned its sqlite3 handle unclosed: "
                f"{detail}. The driver's worker thread will write into a closed event "
                "loop (RuntimeError: Event loop is closed, #319)"
            )

    @staticmethod
    def _is_closed(handle: object, sqlite3_module: object) -> bool:
        """Ask the handle whether it is closed.

        ``close`` is a read-only attribute on the immutable C type, so it cannot
        be wrapped per instance or on the class; the only signal available
        after the fact is that every operation on a closed connection raises
        ``ProgrammingError``. ``total_changes`` is used because it is the one
        read that a closed connection refuses *and* an open one answers from any
        thread — ``execute`` would also raise for the worker thread's own
        connection, which is a different error entirely.
        """

        try:
            handle.total_changes
        except sqlite3_module.ProgrammingError:
            return True
        return False


_LIFECYCLE_PROBE = _AiosqliteLifecycleProbe()


def pytest_configure(config: pytest.Config) -> None:
    import onestep_control_plane_api.db.models  # noqa: F401

    _LIFECYCLE_PROBE.install()


def pytest_runtest_setup(item: pytest.Item) -> None:
    _LIFECYCLE_PROBE.start_test(item.nodeid)


def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> None:
    _LIFECYCLE_PROBE.finish_test()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    _LIFECYCLE_PROBE.finish_session()


#: Directory holding every test database. File-backed, not ``:memory:``: see
#: ``shared_cache_sync_url`` for why the in-memory form cannot survive
#: concurrent use from the TestClient thread.
_TEST_DB_ROOT = tempfile.mkdtemp(prefix="onestep-test-db-")


def shared_cache_database_name() -> str:
    """A unique name for one test's SQLite database."""

    return f"onestep_test_{uuid.uuid4().hex}"


def _database_path(name: str) -> str:
    """Resolve a database name to a file path under the shared test root."""

    if os.path.isabs(name):
        return name
    return os.path.join(_TEST_DB_ROOT, f"{name}.db")


def shared_cache_sync_url(name: str) -> str:
    """Sync URL for one test's file-backed SQLite database.

    This used to be ``file:...?mode=memory&cache=shared``. The in-memory form
    cannot be used: with ``StaticPool`` a single DBAPI connection is shared by
    the pytest thread and the TestClient's AnyIO worker thread, and SQLAlchemy
    sessions are not thread-safe. Concurrent use of one connection corrupts
    cursor/transaction state, which surfaced in CI as rows that vanished
    between a seeded fixture and the request under test (``assert 2 == 3``,
    ``'offline' == 'online'``, ``ObjectDeletedError``). A file-backed database
    lets each thread own its own connection; ``create_test_engine`` enables WAL
    so readers and the writer stop blocking each other.
    """

    return f"sqlite+pysqlite:///{_database_path(name)}"


def shared_cache_async_url(name: str) -> str:
    """Async URL for the same file-backed database as the sync URL."""

    return f"sqlite+aiosqlite:///{_database_path(name)}"


def assert_uri_query_is_honoured(engine) -> None:
    """Guard the silent failure mode described in ``shared_cache_sync_url``.

    The database must stay file-backed. A ``:memory:`` URL would silently put
    every thread back on one shared connection, which is the flake this guard
    exists to prevent.
    """

    database = engine.url.database or ""
    assert database and database != ":memory:", (
        f"test database URL resolved to {database!r}; tests must use a file-backed "
        "SQLite database so the pytest thread and the TestClient thread do not share "
        "one DBAPI connection"
    )


def create_test_engine(name: str | None = None):
    """Sync engine over one test's file-backed database.

    ``NullPool`` gives every checkout its own connection. The pytest thread and
    the TestClient's AnyIO worker thread therefore never share one DBAPI
    connection, which SQLAlchemy sessions cannot do safely.
    """

    database_name = name or shared_cache_database_name()
    engine = create_engine(
        shared_cache_sync_url(database_name),
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection: object, _: object) -> None:
        cursor = dbapi_connection.cursor()
        # WAL lets the reader and the writer proceed concurrently instead of
        # blocking on a shared-cache table lock.
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    assert_uri_query_is_honoured(engine)
    return engine


def create_test_async_engine(name: str) -> AsyncEngine:
    """Async engine over the SAME file-backed database as the sync engine.

    ``NullPool`` is deliberate. The aiosqlite dialect defaults to ``StaticPool``
    for ``file:`` URLs, which would hold one aiosqlite connection (and its
    worker thread) across the separate event loops that each ``asyncio.run`` in
    a test creates. ``NullPool`` opens a connection per checkout inside the
    loop that uses it.
    """

    url = shared_cache_async_url(name)
    engine = create_async_engine(
        url,
        future=True,
        poolclass=NullPool,
        connect_args=async_connect_args(url),
    )
    install_checkout_cleanup(engine)

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection: object, _: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    assert_uri_query_is_honoured(engine.sync_engine)
    return engine


class AsyncTestHarness:
    """The async half of a test database: engine, factory and a checkout probe."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.engine: AsyncEngine = create_test_async_engine(name)
        self.factory: async_sessionmaker[AsyncSession] = create_async_session_factory(self.engine)
        self.open_sessions: list[AsyncSession] = []
        # Wrap the factory so every session this test opens is tracked.
        self.factory = async_sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            class_=_TrackingSession,
        )
        # ``class_`` is instantiated with the sessionmaker's kwargs, so the
        # tracker list is injected through a bound factory instead.
        self.factory = _tracking_factory(self.engine, self.open_sessions)
        self.checkouts = 0
        self.checkins = 0
        event.listen(self.engine.sync_engine, "checkout", self._on_checkout)
        event.listen(self.engine.sync_engine, "checkin", self._on_checkin)

    def _on_checkout(self, *_args: object, **_kwargs: object) -> None:
        self.checkouts += 1

    def _on_checkin(self, *_args: object, **_kwargs: object) -> None:
        self.checkins += 1

    @property
    def leaked_connections(self) -> int:
        return self.checkouts - self.checkins

    def checkedout(self) -> int:
        """Live connections held by this engine.

        ``NullPool`` and ``StaticPool`` have no ``checkedout()``, so the
        engine-level checkout/checkin counters are the authoritative probe.
        """

        checkedout = getattr(self.engine.pool, "checkedout", None)
        if callable(checkedout):
            return int(checkedout())
        return self.leaked_connections

    def session(self) -> AsyncSession:
        return self.factory()

    def release_report(self) -> str:
        """The counters a release failure needs to be locatable in one line."""

        return (
            f"open_sessions={len(self.open_sessions)}, checkedout={self.checkedout()}, "
            f"checkouts={self.checkouts}, checkins={self.checkins}"
        )

    def release_blockers(self) -> tuple[str, ...]:
        """What still says this harness has not released, if anything.

        ``open_sessions`` is the authoritative probe: a session that was opened
        and never closed stays listed no matter what the pool counters say.

        The connection counters are checked strictly, with no pending-checkin
        grace. Measured on this harness: 20 consecutive ``await session.close()``
        calls left ``checkouts - checkins`` at 0 every time, because the pool
        emits both events inside the loop during the close. A residual checkout
        therefore means a close that never completed, not one that is a tick
        late -- and tolerating one is exactly what used to hide a stranded close
        (issue #277).
        """

        blockers = []
        if self.open_sessions:
            blockers.append(f"{len(self.open_sessions)} session(s) still open")
        if self.checkedout() != 0:
            blockers.append(f"{self.checkedout()} connection(s) still checked out")
        return tuple(blockers)

    @property
    def released(self) -> bool:
        """True when nothing this harness opened is still waiting to close."""

        return not self.release_blockers()

    async def close_stragglers(self) -> list[str]:
        """Close sessions still open, from the event loop that is running now.

        Only an aiosqlite connection's own loop can close it: awaiting its
        ``close()`` from a different loop leaves the driver's worker thread
        writing into a loop that has already gone (``RuntimeError: Event loop is
        closed``, #277). Callers use this while the leaking scenario's loop is
        still alive, and report a non-empty result as a test failure rather than
        repairing it silently.
        """

        notes = []
        for session in list(self.open_sessions):
            try:
                await session.close()
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                notes.append(f"closing a leftover session failed: {exc!r}")
        return notes

    def dispose(self) -> None:
        """Report anything still open, then forget the engine.

        ``create_test_async_engine`` uses ``NullPool``, whose ``dispose()`` is a
        no-op: every connection is closed by the session that checked it out.
        This used to call ``asyncio.run(self.engine.dispose())`` anyway, which
        only created a second event loop and closed it again immediately; an
        aiosqlite worker thread finishing after that wrote its result into the
        closed loop (#277). Teardown has no loop of its own -- a session can only
        be closed in the loop that opened it -- so it proves there is nothing
        left to close, and fails the test when there is.
        """

        blockers = self.release_blockers()
        if blockers:
            raise AssertionError(
                f"async test database {self.name!r} was not released at teardown: "
                f"{'; '.join(blockers)} ({self.release_report()}). The scenario that "
                "opened the session(s) must close them inside its own event loop; "
                "teardown cannot close an aiosqlite connection from a second loop."
            )


def _tracking_factory(engine, open_sessions):
    """An async session factory whose sessions report themselves as open."""

    base = async_sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False, class_=AsyncSession
    )

    def factory() -> AsyncSession:
        session = base()
        original_close = session.close

        async def close() -> None:
            # Untrack only once the close has completed. Removing the session
            # first would make an interrupted close look released, which is the
            # blind spot that let #277 pass as green.
            await original_close()
            if session in open_sessions:
                open_sessions.remove(session)

        session.close = close  # type: ignore[method-assign]
        open_sessions.append(session)
        return session

    return factory


class _TrackingSession(AsyncSession):
    """An ``AsyncSession`` that records whether it was closed.

    ``AsyncSession.close()`` returning a connection to the pool is what fixes
    the leak, but it is also what garbage collection eventually does for free —
    so a probe based only on pool counters can miss a missing ``close()``
    entirely. Counting live sessions directly is the discriminating probe.
    """

    def __init__(self, *args: object, open_sessions: list, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._open_sessions = open_sessions
        self._open_sessions.append(self)

    async def close(self) -> None:
        if self in self._open_sessions:
            self._open_sessions.remove(self)
        await super().close()


def override_db_session(engine) -> Generator[Session, None, None]:
    with Session(engine) as session:
        yield session


@pytest.fixture()
def configure_ingest_tokens() -> Generator[None, None, None]:
    original_tokens = settings.ingest_tokens
    settings.ingest_tokens = [TEST_INGEST_TOKEN]
    yield
    settings.ingest_tokens = original_tokens


@pytest.fixture(autouse=True, scope="session")
def cleanup_test_databases() -> Generator[None, None, None]:
    """Delete every test database file once the session is over.

    Each test owns a uniquely named file, so nothing has to be torn down
    per test; the whole directory goes at the end.
    """

    yield
    shutil.rmtree(_TEST_DB_ROOT, ignore_errors=True)


@pytest.fixture()
def test_database_name() -> str:
    """One database name per test."""

    return shared_cache_database_name()


@pytest.fixture()
def test_engine(test_database_name):
    engine = create_test_engine(test_database_name)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)")
        )
        connection.execute(text("DELETE FROM alembic_version"))
        connection.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:version_num)"),
            {"version_num": TEST_HEAD_REVISION},
        )
    yield engine
    engine.dispose()


@pytest.fixture()
def async_test_engine(test_database_name) -> Generator[AsyncTestHarness, None, None]:
    """Async engine over the SAME database as the sync ``test_engine``.

    Depends on ``test_database_name`` rather than ``test_engine`` so that a test
    can take either engine alone. When both are requested, both connect to the
    same shared in-memory database, so data seeded through the synchronous
    ``db_session`` is visible to the async session and vice versa.

    The sync engine is created here as the keep-alive owner when it was not
    requested: SQLite destroys a shared in-memory database once the last
    connection to it closes, and the async engine opens connections only for the
    duration of a query.
    """

    keeper = create_test_engine(test_database_name)
    Base.metadata.create_all(keeper)
    harness = AsyncTestHarness(test_database_name)
    try:
        yield harness
    finally:
        try:
            harness.dispose()
        finally:
            keeper.dispose()


@pytest.fixture()
def async_session(async_test_engine) -> AsyncSession:
    """An ``AsyncSession`` bound to the same database as the sync fixtures.

    Not entered as a context manager: callers drive it directly and must close
    it. ``session_scope()`` is the preferred way to run a work unit.
    """

    return async_test_engine.session()


@pytest.fixture()
def async_db(test_database_name, monkeypatch) -> Generator[AsyncTestHarness, None, None]:
    """Point the process-wide async session factory at the test database.

    This is what makes ``session_scope()`` — and therefore the whole converted
    agent WS path — hit the same shared in-memory database as the synchronous
    ``db_session`` fixture. Without it, ``session_scope()`` would open a
    connection to the configured PostgreSQL URL and a WS test would fail with a
    connection error instead of exercising the conversion.

    The async factory is monkeypatched rather than the engine alone because
    ``session_scope`` resolves the factory once per call through
    ``get_async_session_factory()``, which caches into the module global.
    """

    keeper = create_test_engine(test_database_name)
    Base.metadata.create_all(keeper)
    harness = AsyncTestHarness(test_database_name)
    monkeypatch.setattr(db_session_module, "async_engine", harness.engine)
    monkeypatch.setattr(db_session_module, "AsyncSessionLocal", harness.factory)
    try:
        yield harness
    finally:
        try:
            harness.dispose()
        finally:
            keeper.dispose()


_WS_DRAIN_TIMEOUT_S = 10.0
_WS_QUIESCENT_POLL_S = 0.005
_WS_QUIESCENT_ROUNDS = 3


def _ws_wait_until_quiescent(session, *, work_units_probe=None) -> None:
    """Block until the WS handler has no work left in flight.

    The converted agent WS handler does its database work in short async work
    units, so it suspends *between* receiving a frame and finishing that frame's
    writes. Starlette's ``WebSocketTestSession.__exit__`` sends the disconnect
    and cancels the handler's scope in the same breath, so a synchronous test
    that reads the database right after the ``with`` block can observe state
    from before the last frame was processed. The previous synchronous handler
    had no such suspension point, which is why these tests never had to care.

    There is no "handler finished" signal to await: ``_run`` awaits ``app(...)``
    and then sleeps forever, so its task future only completes on cancellation.
    The probe below instead waits until both of these hold for several
    consecutive samples:

    * no work unit is checked out (the harness's connection accounting is back
      at its idle value), and
    * no frame is still queued in the test client's receive stream.

    The second half is not redundant. A frame can sit in that stream while the
    handler is still suspended *before* dequeuing it, so connection accounting
    alone reports "idle" and the scope is cancelled with the frame dropped —
    the last telemetry write of a test then never happens. Conversely, when the
    handler has already returned, nobody will ever dequeue the frames still
    queued, so an empty-buffer requirement alone would burn the whole timeout.
    That happens two ways, and both must short-circuit: the handler rejected a
    frame and closed the socket itself (a close frame is waiting on the send
    stream), or it raised and the receive stream was torn down with it.

    This is a test-harness concern only. A real client keeps the socket open,
    and the handler's work units are shielded so a real cancellation still
    commits or rolls back atomically rather than half-writing a frame.
    """

    if work_units_probe is None:
        return

    idle = work_units_probe()
    stable_rounds = 0
    deadline = time.monotonic() + _WS_DRAIN_TIMEOUT_S
    while stable_rounds < _WS_QUIESCENT_ROUNDS and time.monotonic() < deadline:
        time.sleep(_WS_QUIESCENT_POLL_S)
        if _ws_handler_finished(session):
            # Nothing will ever dequeue the remaining frames, so there is no
            # work left to drain by definition.
            return
        queued = session._receive_tx.statistics().current_buffer_used
        if queued == 0 and work_units_probe() == idle:
            stable_rounds += 1
        else:
            idle = work_units_probe()
            stable_rounds = 0


def _ws_handler_finished(session) -> bool:
    """True once the handler has returned, however it returned.

    ``WebSocketTestSession`` exposes no close code, so the observable evidence
    is indirect: either the handler closed the socket (its close frame is
    waiting on the send stream), or it raised and the receive stream lost its
    last open channel.
    """

    if session._receive_tx.statistics().open_receive_streams == 0:
        return True
    stream = session._send_rx
    if stream.statistics().current_buffer_used == 0:
        return False
    buffer = getattr(getattr(stream, "_state", None), "buffer", None)
    if not buffer:
        return False
    queued_types = [getattr(frame, "get", lambda *_: None)("type") for frame in buffer]
    return "websocket.close" in queued_types


class _DrainingWebSocketSession:
    """A WS session proxy that waits for the server on ``__exit__``.

    Why a proxy rather than an assigned ``__exit__``: ``with`` resolves
    ``__exit__`` on the *type*, so assigning it on the instance is silently
    ignored. Attribute delegation is explicit because the real session carries
    portal state a generic ``__getattr__`` must not shadow.
    """

    def __init__(self, session) -> None:
        self._session = session
        self._probe = None

    @property
    def accepted_subprotocol(self):
        return self._session.accepted_subprotocol

    @property
    def extra_headers(self):
        return self._session.extra_headers

    def send(self, message):
        return self._session.send(message)

    def send_text(self, data):
        return self._session.send_text(data)

    def send_bytes(self, data):
        return self._session.send_bytes(data)

    def send_json(self, data, mode="text"):
        return self._session.send_json(data, mode=mode)

    def receive(self):
        return self._session.receive()

    def receive_text(self):
        return self._session.receive_text()

    def receive_bytes(self):
        return self._session.receive_bytes()

    def receive_json(self, mode="text"):
        return self._session.receive_json(mode=mode)

    def close(self, code=1000, reason=None):
        return self._session.close(code, reason)

    def __enter__(self):
        # The real ``__enter__`` starts the portal and the handler task.
        self._session.__enter__()
        return self

    def __exit__(self, *args):
        # Queue the disconnect behind the frames already sent, so the handler
        # processes them in order before it sees the close.
        try:
            self._session.close(1000)
        except Exception:  # pragma: no cover - socket already gone
            pass
        _ws_wait_until_quiescent(self._session, work_units_probe=self._probe)
        return self._session.__exit__(*args)


def _patch_ws_drain(test_client: TestClient, harness) -> TestClient:
    """Make ``test_client.websocket_connect`` return draining WS sessions."""

    original_connect = test_client.websocket_connect

    def _connect(url: str, subprotocols=None, **kwargs):
        session = original_connect(url, subprotocols=subprotocols, **kwargs)
        wrapper = _DrainingWebSocketSession(session)
        wrapper._probe = harness.checkedout
        return wrapper

    test_client.websocket_connect = _connect  # type: ignore[method-assign]
    return test_client


@pytest.fixture()
def client(
    test_engine,
    async_db,
    configure_ingest_tokens,
    tmp_path,
) -> Generator[TestClient, None, None]:
    original_username = settings.console_auth_username
    original_password = settings.console_auth_password
    original_worker_registration_tokens = settings.worker_agent_registration_tokens
    original_worker_package_storage_dir = settings.worker_package_storage_dir
    settings.console_auth_username = ""
    settings.console_auth_password = ""
    settings.worker_agent_registration_tokens = [TEST_WORKER_AGENT_REGISTRATION_TOKEN]
    settings.worker_package_storage_dir = str(tmp_path / "worker-packages")
    original_connector_secret = settings.connector_secret
    settings.connector_secret = "test-connector-secret"
    from onestep_control_plane_api.api.connector_service import _reset_cipher

    _reset_cipher()

    def _override() -> Generator[Session, None, None]:
        yield from override_db_session(test_engine)

    app.dependency_overrides[get_db_session] = _override
    app.state.session_factory = lambda: Session(test_engine)
    app.state.background_task_states = build_default_background_task_states()
    for state in app.state.background_task_states.values():
        now = datetime.now(UTC)
        state.mark_started(now)
        state.mark_leader("local", when=now)
        state.mark_success(now)
    app.state.background_task_refs = {
        NOTIFICATION_MISSED_START_SCANNER_NAME: object(),
        NOTIFICATION_OUTBOX_WORKER_NAME: object(),
        RETENTION_WORKER_NAME: object(),
    }
    with TestClient(app) as test_client:
        yield _patch_ws_drain(test_client, async_db)
    app.dependency_overrides.clear()
    app.state.session_factory = SessionLocal
    app.state.background_task_states = build_default_background_task_states()
    app.state.background_task_refs = {
        NOTIFICATION_MISSED_START_SCANNER_NAME: None,
        NOTIFICATION_OUTBOX_WORKER_NAME: None,
        RETENTION_WORKER_NAME: None,
    }
    settings.console_auth_username = original_username
    settings.console_auth_password = original_password
    settings.worker_agent_registration_tokens = original_worker_registration_tokens
    settings.worker_package_storage_dir = original_worker_package_storage_dir
    settings.connector_secret = original_connector_secret
    _reset_cipher()


@pytest.fixture()
def db_session(test_engine) -> Generator[Session, None, None]:
    with Session(test_engine) as session:
        yield session


@pytest.fixture()
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_INGEST_TOKEN}"}


@pytest.fixture()
def worker_agent_registration_token() -> str:
    return TEST_WORKER_AGENT_REGISTRATION_TOKEN


def create_local_user(
    db_session: Session,
    *,
    username: str,
    password: str,
    roles: list[str] | tuple[str, ...],
):
    return LocalAuthService(db_session).create_user(
        username=username,
        password=password,
        role_names=roles,
    )


def login_local_user(
    client: TestClient,
    *,
    username: str,
    password: str,
):
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    return response
