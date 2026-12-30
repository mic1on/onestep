"""Database engines and sessions for the control plane.

Two APIs live side by side in this module.

Synchronous (legacy, still supported)
    ``engine``, ``SessionLocal``, ``get_db_session`` and ``init_db``. These keep
    serving the existing HTTP routers and background workers unchanged.

Native async (the supported path for new database work)
    ``async_engine``, ``AsyncSessionLocal``, ``get_async_session`` and
    ``session_scope``. They are backed by SQLAlchemy's asyncio extension, which
    bridges through greenlet internally. No synchronous database call is wrapped
    in ``asyncio.to_thread``; that is explicitly not the mechanism used here.

Database support range
    ===============================================  ========================================
    URL                                              Status
    ===============================================  ========================================
    ``postgresql+psycopg://``                        Supported. Production path (psycopg3 async).
    ``postgresql://``, ``postgresql+psycopg2://``    Mapped to ``postgresql+psycopg``.
    ``sqlite+aiosqlite://``                          Supported. Test path.
    ``sqlite://``, ``sqlite+pysqlite://``            Mapped to ``sqlite+aiosqlite``.
    anything else (``mysql+*``, ``mariadb+*``, ...)  Not supported. Raises
                                                     ``UnsupportedAsyncDatabaseError``.
    ===============================================  ========================================

    MySQL is not supported because no async MySQL driver is a project
    dependency. ``aiosqlite`` ships in the ``test`` and ``dev`` extras only, so
    the async engine works in development and CI while the production image
    (``uv sync --frozen --no-dev``) keeps just the PostgreSQL async driver. An
    unsupported dialect raises instead of silently degrading to the synchronous
    engine.

    ``async_engine`` and ``AsyncSessionLocal`` are created on first use rather
    than at import time. Importing this module therefore never requires an async
    driver, so a deployment that configures a URL outside the async support
    range can keep running the synchronous stack; it fails with an explicit
    error only when async access is actually requested. Once created, both are
    cached as ordinary module attributes and can be monkeypatched like any
    other module global.

Transaction convention
    One ``AsyncSession`` per database work unit, managed by ``session_scope``:

    1. Exactly one session per work unit. An ``AsyncSession`` is not
       concurrency-safe, so it is never shared across concurrent tasks.
    2. Transactions stay short. Do not hold a transaction open across a network
       send/receive or any ``await`` that is not part of the database work unit.
    3. Commit on success, roll back on exception, always release the session.
       ``AsyncSession.close()`` also returns the pooled connection when the
       enclosing task is cancelled.
    4. Return plain data (dataclasses, dicts, tuples, primitives) from a work
       unit rather than ORM instances whose attribute access would trigger
       implicit IO after the transaction closed.
    5. Transaction ownership stays with the work unit. Lower-level helpers must
       not commit on their own; they accept the caller's session instead.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, TypeVar

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool, _ConnectionRecord

from onestep_control_plane_api.core.settings import settings
from onestep_control_plane_api.db.base import Base

logger = logging.getLogger("onestep_control_plane_api.db.session")

_T = TypeVar("_T")

#: Async dialects this project supports. PostgreSQL through psycopg3 is the
#: production path; sqlite+aiosqlite is the test path.
SUPPORTED_ASYNC_DIALECTS: frozenset[str] = frozenset({"postgresql+psycopg", "sqlite+aiosqlite"})

#: Synchronous URL spellings used elsewhere in the project, mapped to the async
#: driver this project depends on. These are upgrades to async, never a fallback
#: to synchronous access.
_SYNC_DIALECT_TO_ASYNC: dict[str, str] = {
    "postgresql": "postgresql+psycopg",
    "postgresql+psycopg2": "postgresql+psycopg",
    "sqlite": "sqlite+aiosqlite",
    "sqlite+pysqlite": "sqlite+aiosqlite",
}

_LAZY_ASYNC_NAMES = ("async_engine", "AsyncSessionLocal")

#: Metric label for the process-wide synchronous engine's pool. A pool name is
#: a Prometheus label, so it must be a small constant (see the bounded-label
#: contract in :mod:`onestep_control_plane_api.ops.observability`).
SYNC_POOL_METRIC_NAME = "default"

if TYPE_CHECKING:
    # Resolved on first use by ``get_async_engine`` / ``get_async_session_factory``
    # and exposed through the module-level ``__getattr__`` below. These
    # declarations keep both names statically typed for callers and checkers.
    async_engine: AsyncEngine
    AsyncSessionLocal: async_sessionmaker[AsyncSession]


class UnsupportedAsyncDatabaseError(RuntimeError):
    """The configured database URL has no supported asynchronous driver."""


def resolve_async_database_url(database_url: str) -> str:
    """Return the async driver URL for ``database_url``.

    Supported async dialects pass through unchanged, the project's synchronous
    URL spellings are mapped to their async driver, and anything else raises
    :class:`UnsupportedAsyncDatabaseError` so that an unsupported database can
    never silently fall back to synchronous access.
    """

    try:
        url = sa.engine.make_url(database_url)
    except sa.exc.ArgumentError as exc:
        raise UnsupportedAsyncDatabaseError(
            f"Could not parse {database_url!r} as a SQLAlchemy database URL: {exc}"
        ) from exc

    if url.drivername in SUPPORTED_ASYNC_DIALECTS:
        return url.render_as_string(hide_password=False)

    mapped_drivername = _SYNC_DIALECT_TO_ASYNC.get(url.drivername)
    if mapped_drivername is not None:
        return url.set(drivername=mapped_drivername).render_as_string(hide_password=False)

    supported = ", ".join(sorted(SUPPORTED_ASYNC_DIALECTS))
    raise UnsupportedAsyncDatabaseError(
        f"Unsupported async database dialect {url.drivername!r}. Supported async dialects: "
        f"{supported} (PostgreSQL through psycopg3 async for production, sqlite+aiosqlite for "
        f"tests). MySQL is not supported because no async MySQL driver is a project dependency. "
        f"The async engine never falls back to synchronous database access."
    )


def _instrument_sync_engine(engine: Engine) -> bool:
    """Attach pool-checkout instrumentation to a synchronous engine.

    Idempotent, and deliberately tolerant: instrumentation is observation only,
    so a failure here must never block engine creation or application startup.
    Mirrors the defensive style of the scanner's ``_instrument_async_engine``.

    The :mod:`onestep_control_plane_api.ops.observability` import is deferred to
    call time only as a layering nicety (``db`` is a lower layer than ``ops``),
    not for cycle safety: since #216 the ops import cycle is gone -- the
    ``ops/__init__`` lazy re-exports and the deferred workers imports in
    ``ops.readiness`` mean importing observability from here can no longer trip
    a half-initialized ``ops`` package, no matter which module is imported
    first. The call therefore runs unconditionally (also for the module-level
    ``engine`` created during this module's own import), and
    :func:`ensure_sync_engine_instrumented` remains as the idempotent entry
    point the lifespan and the ``/metrics`` exporter call.
    """

    try:
        from onestep_control_plane_api.ops.observability import instrument_engine

        return instrument_engine(engine, name=SYNC_POOL_METRIC_NAME)
    except Exception:
        logger.warning(
            "could not attach pool instrumentation to the synchronous engine",
            exc_info=True,
        )
        return False


def ensure_sync_engine_instrumented() -> bool:
    """Idempotently instrument the module-level synchronous engine.

    Called from the app lifespan and the ``/metrics`` exporter. Since #216 the
    import-time ``engine = create_engine_from_url(...)`` is instrumented by the
    factory itself (the ops import cycle that forced the old import-time skip
    gate is gone), so this is belt-and-braces: it stays as a single idempotent
    seam for callers that hold no reference to ``engine`` and as a safety net
    if the factory call ever fails.
    """

    return _instrument_sync_engine(engine)


def create_engine_from_url(database_url: str) -> Engine:
    is_sqlite = database_url.startswith("sqlite")
    connect_args = {"check_same_thread": False} if is_sqlite else {}
    engine = sa.create_engine(
        database_url,
        connect_args=connect_args,
        future=True,
        pool_pre_ping=not is_sqlite,
    )

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection: object, _: object) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    _instrument_sync_engine(engine)

    return engine


async def _connect_aiosqlite_uninterrupted(*args: Any, **kwargs: Any) -> Any:
    """Open an aiosqlite connection that a cancellation cannot abandon.

    A work unit's *first* statement is its pool checkout, and on this driver
    the checkout is where the connection is actually created: a worker thread
    starts and ``Connection._connect`` awaits the ``sqlite3`` connector inside
    it. That coroutine's ``except BaseException`` branch calls ``stop()``
    without awaiting the future it returns, then clears ``_connection`` — so
    ``__del__`` returns early because it sees no connection, and nothing ever
    closes the driver's ``sqlite3`` connection. The queued ``stop()`` completes
    whenever the worker thread reaches it, usually after the owning loop has
    closed, and ``call_soon_threadsafe`` raises ``RuntimeError: Event loop is
    closed`` (#319).

    Measured on the two paths that hit it — the notification scanner's scan
    work unit and the worker-agent disconnect cleanup — the abandoned
    connection's only ``stop()`` call has this stack::

        .../aiosqlite/core.py:170 in _connect
            self.stop()

    so the window is the checkout, not ``close()``. ``close()`` is safe on its
    own: its ``finally`` runs ``stop()`` and awaits it, and a cancellation that
    lands on that await is turned into an exception by ``_execute`` before the
    ``finally`` runs. Widening ``close()`` by 300 ms on the test path produces
    no abandoned connection at all.

    The connect therefore runs to completion in its own task via
    :func:`_complete_uninterrupted`, and a cancellation that arrives mid-connect
    closes the connection in the loop that opened it before being re-raised. The
    caller still observes a cancelled checkout; it just no longer strands a
    driver thread.

    Installed as the dialect's ``async_creator_fn``, so it covers every
    connection on the SQLite path and nothing else: PostgreSQL's psycopg3 driver
    owns its own cancellation contract.
    """

    # Imported here, not at module scope: ``aiosqlite`` ships in the test/dev
    # extras, so a PostgreSQL deployment must not need it to import this module.
    import aiosqlite

    connection = aiosqlite.connect(*args, **kwargs)
    # The dialect sets this when it creates the connection itself; a custom
    # creator owns it, or the worker thread keeps the process alive.
    connection._thread.daemon = True

    try:
        await _complete_uninterrupted(connection.__aenter__())
    except asyncio.CancelledError:
        # The connect completed anyway, so the driver owns a live connection
        # and a running thread. Close it here, in the loop that opened it,
        # before reporting the cancellation.
        await _complete_uninterrupted(connection.close())
        raise
    return connection


def async_connect_args(async_url: str) -> dict[str, Any]:
    """Driver arguments for ``create_async_engine``.

    Only the SQLite test path needs one: its driver's connect is the one place
    a cancellation can abandon a live connection (#319). PostgreSQL keeps the
    driver's own defaults.

    Exported because the test harness builds its own engines (``NullPool`` over
    a file-backed database) rather than going through
    :func:`create_async_engine_from_url`. A harness engine that skipped this
    would exercise a driver configuration production never uses, and would
    reproduce the leak the fix exists to prevent.
    """

    if async_url.startswith("sqlite+aiosqlite"):
        return {"async_creator_fn": _connect_aiosqlite_uninterrupted}
    return {}


def _create_connection_record(pool: Any) -> Any:
    """Construct one pool record, closing its connection if construction fails.

    ``__new__`` first so the half-built record is reachable if ``__init__``
    raises: that is the only handle on a connection whose checkout was cut
    short, and ``_ConnectionRecord.checkout`` never gets it back.
    """

    record = _ConnectionRecord.__new__(_ConnectionRecord)
    try:
        _ConnectionRecord.__init__(record, pool)
    except BaseException:
        abandoned = record.dbapi_connection
        if abandoned is not None:
            record.dbapi_connection = None
            _close_abandoned_connection(pool, abandoned)
        raise
    return record


def _install_checkout_cleanup_on_pool(pool: Any) -> None:
    """Install the failed-checkout cleanup hook on one pool instance."""

    if getattr(pool, "_onestep_checkout_cleanup", False):
        return

    if isinstance(pool, StaticPool):

        def _static_pool_do_get() -> Any:
            record = pool.__dict__.get("connection")
            if record is None:
                record = _create_connection_record(pool)
                pool.__dict__["connection"] = record
            if record._is_hard_or_soft_invalidated():
                del pool.__dict__["connection"]
                record = _create_connection_record(pool)
                pool.__dict__["connection"] = record
            return record

        pool._do_get = _static_pool_do_get
    else:

        def _create_connection() -> Any:
            return _create_connection_record(pool)

        pool._create_connection = _create_connection

    pool._onestep_checkout_cleanup = True


def _reinstall_checkout_cleanup_on_dispose(sync_engine: Engine) -> None:
    """Restore the checkout cleanup hook after ``Engine.dispose()``.

    SQLAlchemy 2.0.48's ``Engine.dispose()`` replaces the pool via
    ``pool.recreate()``, which returns a fresh stock pool without the instance
    overrides installed on the old one. ``engine_disposed`` fires after that
    replacement is assigned, so reinstalling here keeps the cleanup invariant
    across engine reuse. The module-level function also lets
    :func:`install_checkout_cleanup` detect it with ``event.contains`` and avoid
    duplicate listener registrations.
    """

    _install_checkout_cleanup_on_pool(sync_engine.pool)


def install_checkout_cleanup(engine: AsyncEngine) -> bool:
    """Close a connection whose pool checkout failed before it was registered.

    ``_ConnectionRecord.__connect`` assigns the connection *before* it runs the
    ``connect`` event listeners::

        self.dbapi_connection = connection = pool._invoke_creator(self)
        ...
        pool.dispatch.connect..._exec_w_sync_on_first_run(
            self.dbapi_connection, self)

    On this dialect those listeners perform database round trips — the
    project's ``PRAGMA foreign_keys=ON`` and the pysqlite dialect's
    ``regexp``/``floor`` ``create_function`` calls — and each is an
    ``await_only`` inside the greenlet, so each is a cancellation point.
    ``_ConnectionRecord.checkout`` calls ``pool._do_get()`` *outside* its
    ``try``, so a cancellation there escapes with no record to check in,
    invalidate or finalize: the connection that was already created is dropped
    to the garbage collector. Its worker thread later writes ``stop()``'s result
    into the loop ``asyncio.run`` has closed, and pytest reports
    ``RuntimeError: Event loop is closed`` beside a *passing* test (#319).

    The captured traceback, reproduced locally under load::

        pool/base.py:674  in __init__       self.__connect()
        pool/base.py:914  in __connect      )._exec_w_sync_on_first_run(...)
        dialects/sqlite/pysqlite.py:543     dbapi_connection.create_function(
        dialects/sqlite/aiosqlite.py:292    self.await_(...)
        aiosqlite/core.py:160 in _execute   return await future
        asyncio.exceptions.CancelledError

    and at that point the record already held the connection.

    This closes such a connection in the loop that opened it, so the pool keeps
    the one invariant that makes the driver safe: a connection it created is
    either registered in a record or closed. A successful construction returns
    the ordinary ``_ConnectionRecord`` with unchanged semantics; only a failed
    construction takes the cleanup path.

    Only the aiosqlite path installs this. Its ``connect`` listeners do IO
    because SQLAlchemy has to emulate ``regexp``/``floor`` through
    ``create_function``; PostgreSQL's psycopg3 ``on_connect`` only registers a
    notice handler, so it has no cancellation point after the connection is
    assigned and keeps the stock pool untouched.

    ``_ConnectionRecord`` is private SQLAlchemy API, used here deliberately:
    observing the record is the only way to reach a connection whose checkout
    raised. On SQLAlchemy 2.0.48, ``Pool._create_connection`` is the record
    construction point for ``QueuePool`` and ``NullPool``, but it is not a
    universal seam: ``StaticPool`` overrides ``_create_connection`` to raise
    ``NotImplementedError`` and its memoized ``connection`` property constructs
    ``_ConnectionRecord(self)`` directly. The supported in-memory SQLite URL
    (``sqlite+aiosqlite:///:memory:``) selects ``StaticPool``, so this function
    also replaces that pool instance's ``_do_get`` — the path
    ``Pool.connect()``/``engine.connect()`` uses — with the same safe
    construction order. It mirrors ``StaticPool._do_get``, including the
    ``_is_hard_or_soft_invalidated()`` refresh, but memoizes a record in
    ``pool.__dict__["connection"]`` only after construction succeeds. A failed
    half-built record is never cached, and the next checkout opens a fresh
    connection.

    ``Engine.dispose()`` also replaces the pool: on SQLAlchemy 2.0.48 it calls
    ``pool.recreate()``, which returns a fresh stock ``StaticPool``,
    ``QueuePool`` or ``NullPool`` with none of the instance overrides above.
    This function therefore also registers a module-level ``engine_disposed``
    listener on ``engine.sync_engine`` (idempotently, via ``event.contains``).
    That event fires after the replacement pool is assigned, so the listener
    reinstalls the hook on it and a disposed-then-reused SQLite engine keeps
    the cleanup invariant. The listener is attached only to engines that call
    this function, which is the SQLite path; PostgreSQL never registers it and
    its pool remains untouched.

    The private names, construction paths and ``engine_disposed`` timing above
    match SQLAlchemy 2.0.48, the version locked by
    ``apps/control-plane/uv.lock``. A future SQLAlchemy release that moves
    ``_do_get``, ``_ConnectionRecord``, the ``connection`` cache or the dispose
    event would bypass this hook, so the file-backed, ``StaticPool`` and
    dispose/reuse regression tests are the upgrade guard.
    """

    sync_engine = engine.sync_engine
    if not event.contains(
        sync_engine, "engine_disposed", _reinstall_checkout_cleanup_on_dispose
    ):
        event.listen(sync_engine, "engine_disposed", _reinstall_checkout_cleanup_on_dispose)
    _install_checkout_cleanup_on_pool(sync_engine.pool)
    return True


def _close_abandoned_connection(pool: Any, connection: Any) -> None:
    """Close one connection the pool had already opened, never raising.

    The caller is already unwinding an exception — usually a cancellation — so a
    failure here must not replace it. ``terminate=True`` is deliberate: the
    connection never reached the pool's reset-on-return, so its transaction
    state is unknown, and the dialect's terminate path is the one that closes
    gracefully while still handling a cancellation that lands on the close
    itself.
    """

    try:
        pool._close_connection(connection, terminate=True)
    except BaseException:
        logger.warning(
            "could not close a connection abandoned by a failed checkout",
            exc_info=True,
        )


def create_async_engine_from_url(database_url: str) -> AsyncEngine:
    """Create an :class:`AsyncEngine` for a supported async database URL."""

    async_url = resolve_async_database_url(database_url)
    is_sqlite = async_url.startswith("sqlite")

    try:
        created = create_async_engine(
            async_url,
            future=True,
            pool_pre_ping=not is_sqlite,
            connect_args=async_connect_args(async_url),
        )
    except ModuleNotFoundError as exc:
        raise UnsupportedAsyncDatabaseError(
            f"The async database driver for {async_url!r} is not installed: {exc}. "
            f"PostgreSQL async needs the 'psycopg[binary]' dependency; sqlite+aiosqlite needs "
            f"the 'aiosqlite' dependency, which ships in the 'test' and 'dev' extras."
        ) from exc

    if is_sqlite:
        install_checkout_cleanup(created)

        @event.listens_for(created.sync_engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection: object, _: object) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return created


def create_async_session_factory(bind: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build the project's async session factory for ``bind``.

    ``autoflush`` is disabled so that flushing is an explicit decision inside a
    work unit, and ``expire_on_commit`` is disabled so committed values stay
    readable without a second round trip after the transaction closed.
    """

    return async_sessionmaker(
        bind=bind,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )


engine = create_engine_from_url(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def get_async_engine() -> AsyncEngine:
    """Return the process-wide :class:`AsyncEngine`, creating it on first use.

    Raises :class:`UnsupportedAsyncDatabaseError` when the configured URL has no
    supported async driver. The result is cached as the module attribute
    ``async_engine`` so later lookups and monkeypatching behave normally.
    """

    cached = globals().get("async_engine")
    if cached is not None:
        return cached  # type: ignore[no-any-return]

    created = create_async_engine_from_url(settings.database_url)
    globals()["async_engine"] = created
    return created


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the process-wide async session factory, creating it on first use."""

    cached = globals().get("AsyncSessionLocal")
    if cached is not None:
        return cached  # type: ignore[no-any-return]

    created = create_async_session_factory(get_async_engine())
    globals()["AsyncSessionLocal"] = created
    return created


def __getattr__(name: str) -> object:
    if name == "async_engine":
        return get_async_engine()
    if name == "AsyncSessionLocal":
        return get_async_session_factory()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY_ASYNC_NAMES})


def init_db(bind: Engine | None = None) -> None:
    import onestep_control_plane_api.db.models  # noqa: F401

    Base.metadata.create_all(bind or engine)


def get_db_session() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


async def _complete_uninterrupted(step: Awaitable[_T]) -> _T:
    """Run a database step to completion, then report cancellation.

    ``AsyncSession.commit()`` and ``close()`` are not atomic with respect to
    cancellation. SQLAlchemy awaits the driver inside a greenlet, so a
    ``CancelledError`` can land on any database round trip — including the
    reset-on-return rollback that a checkin performs, both when a commit closes
    its transaction and when ``close()`` releases the connection. When it does,
    ``sqlalchemy.pool._finalize_fairy`` terminates the connection and re-raises
    (a ``CancelledError`` is a ``BaseException``, not an ``Exception``) *before*
    it emits the pool's ``checkin`` event: the connection is gone while its
    checkout is never returned, so a real pool loses a slot for good, and on the
    aiosqlite test path the driver's worker thread is left writing into an event
    loop that has already closed (``RuntimeError: Event loop is closed``, #277).

    The step therefore runs in its own task, shielded from the caller's
    cancellation, and this coroutine keeps waiting for it; the cancellation is
    re-raised afterwards, so a cancelled work unit still reports cancellation.
    A commit is the point of no return — it may already be durable server-side —
    so finishing it and then reporting the cancellation is also the only honest
    outcome. Measured cost on the SQLite test path: about +40 us per finishing
    step on top of ~840 us per work unit (one extra task and scheduling step); a
    PostgreSQL work unit is a network round trip, where that is noise.

    ``session_scope`` uses this for its finishing step. It also covers the
    other database round trip that cannot be cut in half: opening the
    connection itself, where a cancellation that lands mid-connect makes the
    aiosqlite driver drop a live connection (see
    :func:`_connect_aiosqlite_uninterrupted`, #319). No other step needs it —
    ``close()`` is already atomic against cancellation, measured, which is why
    this covers the connect and the work unit's finishing step only.
    """

    task = asyncio.ensure_future(step)
    interrupted = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                # The step itself was cancelled, not just this await.
                raise
            interrupted = True
            if task.done():
                # It finished in the same loop iteration the cancellation
                # arrived; surface its outcome instead of losing it.
                result = task.result()
                break
    if interrupted:
        raise asyncio.CancelledError
    return result


async def _commit_and_close(session: AsyncSession) -> None:
    """Commit the work unit, release its connection, and clean up on failure."""

    try:
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    finally:
        await session.close()


async def _rollback_and_close(session: AsyncSession) -> None:
    """Discard the work unit's writes, then release its connection."""

    try:
        await session.rollback()
    finally:
        await session.close()


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Run one database work unit on a single short-lived ``AsyncSession``.

    Commits when the block finishes, rolls back when it raises, and always
    closes the session so the pooled connection is released even when the
    enclosing task is cancelled. Finishing the work unit is itself protected
    from cancellation (see :func:`_complete_uninterrupted`). See the module
    docstring for the full transaction convention.
    """

    session = get_async_session_factory()()
    try:
        yield session
    except BaseException:
        await _complete_uninterrupted(_rollback_and_close(session))
        raise
    else:
        await _complete_uninterrupted(_commit_and_close(session))


async def get_async_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency exposing one request-scoped async session.

    Mirrors :func:`session_scope`: commit on success, rollback on exception and
    always close, with the finishing step protected from cancellation (see
    :func:`_complete_uninterrupted`). Handlers that need several statements in
    one atomic work unit should use :func:`session_scope` directly.
    """

    session = get_async_session_factory()()
    try:
        yield session
    except BaseException:
        await _complete_uninterrupted(_rollback_and_close(session))
        raise
    else:
        await _complete_uninterrupted(_commit_and_close(session))
