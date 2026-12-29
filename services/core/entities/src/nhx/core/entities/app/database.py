# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Database engine and session management for Entities service."""

import asyncio
from collections.abc import Callable
from enum import StrEnum
from time import perf_counter
from weakref import WeakKeyDictionary

import aiosqlite
from nhx.core.entities.config import EntitiesConfig
from nhx.core.entities.metrics.database import create_operation_duration_histogram
from nhx.core.entities.metrics.pool import configure_pool_metrics, observe_pool_capacity
from opentelemetry.metrics import get_meter
from opentelemetry.trace import Span
from sqlalchemy import String, event, exc, select
from sqlalchemy.engine import Connection, Dialect, Engine, ExceptionContext, ExecutionContext
from sqlalchemy.ext import asyncio as sa_asyncio
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlalchemy.sql.elements import BinaryExpression
from sqlalchemy.sql.functions import count
from sqlalchemy.sql.operators import json_getitem_op
from sqlalchemy.sql.selectable import Select, SelectBase

_OPERATION_NAMES = ((SelectBase, "SELECT"), (Insert, "INSERT"), (Update, "UPDATE"), (Delete, "DELETE"))
_entities_error_handlers: WeakKeyDictionary[Dialect, Callable[[ExceptionContext], None]] = WeakKeyDictionary()


class QuerySummary(StrEnum):
    """Bounded summaries for repository queries, independent of SQL or input values."""

    ENTITY_BY_ID = "SELECT entities by ID"
    ENTITY_BY_NAME = "SELECT entities by name"
    ENTITY_PAGE = "SELECT entities page"
    ENTITY_COUNT = "SELECT entities count"
    ENTITY_GROUPED_COUNT = "SELECT entities grouped count"
    WORKSPACE_BY_NAME = "SELECT workspaces by name"
    WORKSPACE_PAGE = "SELECT workspaces page"
    WORKSPACE_COUNT = "SELECT workspaces count"


@event.listens_for(Engine, "handle_error")
def _handle_entities_database_error(context: ExceptionContext) -> None:
    # Class listeners run before the instrumentor's per-engine listener ends the SQL span.
    handler = _entities_error_handlers.get(context.dialect)
    if handler is not None:
        handler(context)


def create_async_engine_for_entities(
    config: EntitiesConfig,
    pool_pre_ping: bool | None = None,
    **kwargs,
) -> sa_asyncio.AsyncEngine:
    """Create an async SQLAlchemy engine for the entities database.

    For SQLite, this configures:
    - timeout from database_config.connect_timeout_seconds: Wait for locks (default 30s)
    - WAL mode: Enables concurrent reads during writes

    For PostgreSQL (asyncpg), this configures:
    - timeout from database_config.connect_timeout_seconds: Connection timeout (default 30s).
    - pool_size from database_config.connections_limit: connections kept open and reused. SQLAlchemy's
      default of 5 forces a burst of concurrent requests to open (and then close) overflow connections.
    - pool_recycle from database_config.pool_recycle_seconds: replace connections this long after they were
      opened. Below a proxy's idle timeout, no connection can sit idle long enough for the proxy to drop it.

    Args:
        config: Entities service configuration
        pool_pre_ping: Health-check each pooled connection on checkout. If None, uses
            database_config.pool_pre_ping (default off: a ping costs about three database round trips)
        **kwargs: Additional arguments passed to create_async_engine

    Returns:
        AsyncEngine configured for the database type
    """
    database_url = config.get_async_sqlalchemy_url()
    echo = config.database_config.echo
    connect_timeout = config.database_config.connect_timeout_seconds

    if pool_pre_ping is None:
        pool_pre_ping = config.database_config.pool_pre_ping

    engine_kwargs = {"pool_pre_ping": pool_pre_ping, "echo": echo, **kwargs}

    if "sqlite" in database_url:
        # SQLite: timeout for lock acquisition (seconds)
        engine_kwargs["connect_args"] = {"timeout": connect_timeout}
    elif "postgresql" in database_url:
        # PostgreSQL (asyncpg): connection timeout in seconds
        engine_kwargs["connect_args"] = {"timeout": connect_timeout}
        engine_kwargs.setdefault("pool_size", config.database_config.connections_limit)
        if config.database_config.pool_recycle_seconds > 0:
            engine_kwargs.setdefault("pool_recycle", config.database_config.pool_recycle_seconds)

    configure_pool_metrics(database_url, engine_kwargs)
    engine = sa_asyncio.create_async_engine(database_url, **engine_kwargs)

    if "sqlite" in database_url:
        # Enable WAL mode for better concurrent access
        # This allows readers and writers to work simultaneously
        timeout_ms = connect_timeout * 1000

        @event.listens_for(engine.sync_engine, "connect")
        def set_sqlite_pragma(dbapi_conn, connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute(f"PRAGMA busy_timeout={timeout_ms}")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
            _stop_aiosqlite_worker_once(dbapi_conn.driver_connection)

    _observe_database_operations(engine)
    observe_pool_capacity(engine.sync_engine)
    return engine


def _observe_database_operations(engine: sa_asyncio.AsyncEngine) -> None:
    """Time driver cursor executions after checkout for every caller of this engine.

    An executemany call is one observation. The OpenTelemetry SQLAlchemy
    instrumentor supplies spans and connection-pool metrics.
    """
    from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace

    by_name = select(DBEntity).where(DBEntity.workspace == "", DBEntity.entity_type == "", DBEntity.name == "")
    # Match the dialect's parameterized templates. Metrics use only the fixed labels.
    lookup_summaries = {
        template.compile(dialect=engine.dialect).string: summary
        for template, summary in (
            (select(DBEntity).where(DBEntity.id == ""), QuerySummary.ENTITY_BY_ID),
            (by_name.where(DBEntity.parent.is_(None)), QuerySummary.ENTITY_BY_NAME),
            (by_name.where(DBEntity.parent == ""), QuerySummary.ENTITY_BY_NAME),
            (select(DBWorkspace).where(DBWorkspace.name == ""), QuerySummary.WORKSPACE_BY_NAME),
        )
    }
    entity_data_column = DBEntity.__table__.c.data

    def summarize_grouped_count(statement: Select) -> QuerySummary | None:
        # SQLAlchemy has no public GROUP BY accessor. Leave the operation unlabeled if it is unavailable.
        group_by = getattr(statement, "_group_by_clauses", ())
        if len(group_by) != 1:
            return None
        group = group_by[0]
        if not isinstance(group, BinaryExpression) or group.operator is not json_getitem_op:
            return None
        columns = statement.selected_columns
        if (
            group.left.shares_lineage(entity_data_column)
            and isinstance(group.type, String)
            and len(columns) == 2
            and columns[0] is group
            and isinstance(columns[1], count)
        ):
            return QuerySummary.ENTITY_GROUPED_COUNT
        return None

    duration = create_operation_duration_histogram(get_meter(__name__))
    dialect = engine.dialect.name
    attributes = {"db.system.name": dialect if dialect in ("postgresql", "sqlite") else "other_sql"}
    started_at: WeakKeyDictionary[ExecutionContext, float] = WeakKeyDictionary()

    def record(context: ExecutionContext, error_type: str | None = None) -> None:
        started = started_at.pop(context, None)
        if started is None:
            return
        elapsed = perf_counter() - started
        labels = attributes.copy()
        for statement_class, operation in _OPERATION_NAMES:
            if isinstance(context.invoked_statement, statement_class):
                labels["db.operation.name"] = operation
                break
        summary = context.execution_options.get("entities_query_summary")
        compiled = context.compiled
        if not isinstance(summary, QuerySummary) and isinstance(context.invoked_statement, Select):
            summary = lookup_summaries.get(compiled.string) if compiled is not None else None
            if summary is None:
                summary = summarize_grouped_count(context.invoked_statement)
        if isinstance(summary, QuerySummary):
            labels["db.query.summary"] = summary.value
        if error_type is not None:
            labels["error.type"] = error_type
        duration.record(elapsed, attributes=labels)

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def before_execute(
        _connection: Connection,
        _cursor: object,
        _statement: str,
        _parameters: object,
        context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        started_at[context] = perf_counter()

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def after_execute(
        _connection: Connection,
        _cursor: object,
        _statement: str,
        _parameters: object,
        context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        record(context)

    def handle_error(context: ExceptionContext) -> None:
        execution = context.execution_context
        if execution is None:
            return
        error_type = _database_error_type(context)
        record(execution, error_type)

        # OpenTelemetry's SQLAlchemy instrumentor gives each execution its own span.
        span = getattr(execution, "_otel_span", None)
        if isinstance(span, Span) and span.is_recording():
            span.set_attribute("error.type", error_type)

    _entities_error_handlers[engine.dialect] = handle_error


def _database_error_type(context: ExceptionContext) -> str:
    if isinstance(context.original_exception, asyncio.CancelledError):
        return "cancelled"
    if isinstance(context.original_exception, TimeoutError):
        return "timeout"
    if context.is_disconnect:
        return "connection_error"
    for error_class in (exc.IntegrityError, exc.OperationalError, exc.ProgrammingError, exc.DataError):
        if isinstance(context.sqlalchemy_exception, error_class):
            return f"{error_class.__module__}.{error_class.__name__}"
    return "error"


def _stop_aiosqlite_worker_once(connection: aiosqlite.Connection) -> None:
    """Make repeat ``stop()`` calls on an aiosqlite connection no-ops.

    aiosqlite's worker thread exits after the first stop request it handles, so a second
    ``stop()`` returns a future that never resolves. SQLAlchemy can trigger exactly that when a
    connection is invalidated during shutdown: its shielded graceful ``close()`` and its
    force-close fallback each call ``stop()``, and if the force-close lands first the close task
    waits forever. ``close()`` treats a ``None`` future as already stopped.
    """
    stop = connection.stop
    stopped = False

    def stop_once() -> asyncio.Future | None:
        nonlocal stopped
        if stopped:
            return None
        stopped = True
        return stop()

    connection.stop = stop_once  # ty: ignore[invalid-assignment]
