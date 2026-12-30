# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SQLAlchemy implementation of Entity repository."""

from asyncio import Lock
from collections.abc import Sequence
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Literal, Optional

from nhx.common.api.filter import FilterOperation
from nhx.common.entities import ALL_WORKSPACES
from nhx.core.entities.app.repository.entity import EntityRepositoryInterface
from nhx.core.entities.app.repository.exceptions import (
    EntityNotFoundError,
    EntityVersionConflictError,
    InvalidEntityDataError,
)
from nhx.core.entities.app.repository.policy import NO_OP_ENTITY_FIELD_POLICY, EntityFieldPolicy
from nhx.core.entities.app.repository.sqlalchemy.filter import SQLAlchemyFilterRepository
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from nhx.core.entities.app.repository.sqlalchemy.or_branches import split_or_branches
from nhx.core.entities.app.repository.sqlalchemy.pagination import execute_page
from nhx.core.entities.entities import Entity
from nhx.core.entities.utils.identifiers import generate_entity_id
from sqlalchemy import Select, case, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

MAX_GROUP_COUNT_ROWS = 1000
# Past this many rows (page * page_size) the per-branch queries fetch more than they save.
MAX_OR_SPLIT_WINDOW_ROWS = 1000
# More branches than this means one UNION term per branch costs more than it saves (and SQLite rejects
# compound selects past 500 terms), so the single query is kept.
MAX_OR_SPLIT_BRANCHES = 10


def _validate_json_data(data: Any) -> None:
    """Reject decoded NULs before PostgreSQL JSON text extraction can fail.

    Validate keys as well as values without modifying the caller's data or
    including potentially sensitive contents in the error message.
    """
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            if "\x00" in value:
                raise InvalidEntityDataError(
                    "Entity data must not contain the NUL character (U+0000) in JSON strings or keys"
                )
        elif isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)


def _validate_workspace_scope(
    workspace: str,
    workspaces: Sequence[str] | None,
    distinct_on: str | None,
) -> None:
    if workspaces is not None and workspace != ALL_WORKSPACES:
        raise ValueError(f"'workspaces' only applies when listing all workspaces ('{ALL_WORKSPACES}')")
    if workspaces is not None and not workspaces:
        raise ValueError("'workspaces' must contain at least one workspace")
    if distinct_on is not None and workspaces is None:
        raise ValueError("'distinct_on' requires 'workspaces' to set which workspace wins")


def _first_by_workspace_order(matching: Select[tuple[DBEntity]], workspaces: Sequence[str]) -> Select[tuple[str]]:
    workspace_rank = case({name: rank for rank, name in enumerate(dict.fromkeys(workspaces))}, value=DBEntity.workspace)
    ranked = (
        matching.with_only_columns(
            DBEntity.id,
            func.row_number()
            .over(partition_by=(DBEntity.entity_type, DBEntity.name), order_by=(workspace_rank, DBEntity.id))
            .label("rank"),
        )
        .order_by(None)
        .subquery()
    )
    return select(ranked.c.id).where(ranked.c.rank == 1)


class SQLAlchemyEntityRepository(EntityRepositoryInterface):
    """SQLAlchemy implementation of Entity repository."""

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        field_policy: EntityFieldPolicy = NO_OP_ENTITY_FIELD_POLICY,
    ):
        self.session_maker = session_maker
        self.field_policy = field_policy
        self._write_lock = Lock()

    def _is_sqlite(self, session: AsyncSession) -> bool:
        bind = session.get_bind()
        return bind.dialect.name == "sqlite"

    @asynccontextmanager
    async def _get_session(
        self, session: AsyncSession | None, *, for_write: bool = False
    ) -> AsyncIterator[AsyncSession]:
        """Get or create a database session."""
        if session is not None:
            if for_write and self._is_sqlite(session):
                async with self._write_lock:
                    yield session
            else:
                yield session
        else:
            async with self.session_maker() as new_session:
                if for_write and self._is_sqlite(new_session):
                    async with self._write_lock:
                        yield new_session
                else:
                    yield new_session

    def _get_sort_key(self, sort: str, *, dialect_name: str) -> Any:
        """Build an ORDER BY expression that preserves JSON scalar types.

        Args:
            sort: Base column or dotted data path, prefixed with '-' for descending.
            dialect_name: SQLAlchemy backend name for JSON scalar extraction.

        Returns:
            An ascending or descending SQL expression. SQLite extracts dynamically
            typed scalars; PostgreSQL compares JSONB values with its native NULL
            ordering. Base columns and other dialects retain their existing behavior.

        Raises:
            ValueError: The requested field is not a sortable scalar column or data path.
        """
        reverse = sort.startswith("-")
        sort_key = sort.removeprefix("-")

        if sort_key.startswith("data."):
            path = sort_key.split(".")[1:]
            if not all(path):
                raise ValueError(f"Invalid sort field {sort_key}")
            result = DBEntity.data
            for key in path:
                result = result[key]
            if dialect_name == "sqlite":
                # Avoid JSON_QUOTE, which would sort numbers as quoted text.
                result = result.as_string()
            elif dialect_name == "postgresql":
                # The stored JSON type has no ordering operator; JSONB preserves
                # numeric comparisons without converting the value to text.
                result = cast(result, JSONB)
            return result.desc() if reverse else result.asc()

        # Preserve existing scalar-column sorts without accepting ORM attributes,
        # relationships, or the bare JSON column (which PostgreSQL cannot order).
        if sort_key in DBEntity.__table__.columns and sort_key != "data":
            column = DBEntity.__table__.columns[sort_key]
            return column.desc() if reverse else column.asc()

        raise ValueError(f"Invalid sort field {sort_key}")

    async def _commit_snapshot(self, session: AsyncSession, entity: DBEntity) -> Entity:
        await session.flush()
        # Read generated fields while this transaction still owns the write.
        # A post-commit refresh could return another writer's version.
        await session.refresh(entity)
        snapshot = self.field_policy.project(entity.to_pydantic()).model_copy(deep=True)
        await session.commit()
        return snapshot

    async def create_entity(
        self,
        *,
        workspace: str,
        entity_type: str,
        name: str,
        data: Dict[str, Any],
        parent: str | None = None,
        project: str | None = None,
        created_by: str | None = None,
        session: AsyncSession | None = None,
    ) -> Entity:
        """Create a new entity."""
        async with self._get_session(session, for_write=True) as sess:
            entity_id = generate_entity_id(entity_type)

            stored_data = self.field_policy.create_data(data)
            _validate_json_data(stored_data)
            db_entity = DBEntity(
                id=entity_id,
                workspace=workspace,
                entity_type=entity_type,
                name=name,
                parent=parent,
                project=project,
                created_by=created_by,
                data=stored_data,
            )

            sess.add(db_entity)
            return await self._commit_snapshot(sess, db_entity)

    async def get_entity_by_id(
        self,
        *,
        entity_id: str,
        session: AsyncSession | None = None,
    ) -> Optional[Entity]:
        """Get an entity by id."""
        async with self._get_session(session) as sess:
            query = select(DBEntity).where(DBEntity.id == entity_id)
            result = await sess.execute(query)
            db_entity = result.scalar_one_or_none()
            if db_entity is None:
                return None

            return self.field_policy.project(db_entity.to_pydantic())

    async def get_entity_by_name(
        self,
        *,
        workspace: str,
        entity_type: str,
        name: str,
        parent: Optional[str] = None,
        session: AsyncSession | None = None,
    ) -> Optional[Entity]:
        """Get an entity by workspace, type, and name, optionally scoped to a parent.

        With the unique constraint on (workspace, entity_type, parent, name),
        this will return exactly one entity or None.
        """
        async with self._get_session(session) as sess:
            query = select(DBEntity).where(
                DBEntity.workspace == workspace,
                DBEntity.entity_type == entity_type,
                DBEntity.name == name,
            )
            if parent is None:
                query = query.where(DBEntity.parent.is_(None))
            else:
                query = query.where(DBEntity.parent == parent)

            result = await sess.execute(query)
            db_entity = result.scalar_one_or_none()

            if db_entity is None:
                return None

            return self.field_policy.project(db_entity.to_pydantic())

    async def list_entities(
        self,
        *,
        workspace: str,
        entity_type: str | None = None,
        page: int = 1,
        page_size: int = 100,
        sort: Optional[str] = None,
        filter_op: Optional[FilterOperation] = None,
        relationship_child_workspaces: Optional[set[str]] = None,
        workspaces: Sequence[str] | None = None,
        distinct_on: Literal["name"] | None = None,
        exclude_deleting_workspaces: bool = False,
        session: AsyncSession | None = None,
    ) -> tuple[List[Entity], int]:
        """List entities with filtering."""
        self.field_policy.validate_query(filter_op, sort)
        _validate_workspace_scope(workspace, workspaces, distinct_on)
        async with self._get_session(session) as sess:
            # Start with base query
            query = select(DBEntity)

            # Apply entity type filter if specified
            if entity_type is not None:
                query = query.where(DBEntity.entity_type == entity_type)

            # Apply workspace filtering if specified
            if workspace != ALL_WORKSPACES:
                query = query.where(DBEntity.workspace == workspace)
            # If workspace is ALL_WORKSPACES, query all workspaces (access control via filter)
            if workspaces is not None:
                query = query.where(DBEntity.workspace.in_(workspaces))

            if exclude_deleting_workspaces:
                query = query.where(
                    DBEntity.workspace.in_(select(DBWorkspace.name).where(DBWorkspace.deletion_stage.is_(None)))
                )
            scoped_query = query
            if filter_op is not None:
                filter_repo = SQLAlchemyFilterRepository(
                    DBEntity,
                    relationship_child_workspaces=relationship_child_workspaces,
                    exclude_deleting_workspaces=exclude_deleting_workspaces,
                    dialect_name=sess.get_bind().dialect.name,
                )
                query = query.where(filter_op.apply(filter_repo))

            if distinct_on is not None and workspaces is not None:
                query = select(DBEntity).where(DBEntity.id.in_(_first_by_workspace_order(query, workspaces)))

            sort_key = (
                self._get_sort_key(sort, dialect_name=sess.get_bind().dialect.name)
                if sort is not None
                else DBEntity.created_at.desc()
            )
            # OFFSET pages require a total order even when the requested values
            # are equal or missing. IDs are unique across workspaces and types.
            order_by = (sort_key, DBEntity.id.asc())
            query = query.order_by(*order_by)

            # A filter that ANDs in an `$or` cannot stop early on one index when few rows match, so
            # page each branch separately and merge (see `or_branches`).
            id_branches = None
            branches = split_or_branches(filter_op)
            if (
                branches is not None
                and distinct_on is None
                and len(branches) <= MAX_OR_SPLIT_BRANCHES
                and page * page_size <= MAX_OR_SPLIT_WINDOW_ROWS
            ):
                id_branches = [scoped_query.where(branch.apply(filter_repo)).order_by(*order_by) for branch in branches]
            db_entities, total = await execute_page(
                sess,
                query,
                model=DBEntity,
                page=page,
                page_size=page_size,
                id_branches=id_branches,
                order_by=order_by,
            )

            entities = [self.field_policy.project(entity.to_pydantic()) for entity in db_entities]

            return entities, total

    async def count_entities_by(
        self,
        *,
        workspace: str,
        entity_type: str,
        group_by: str,
        filter_op: FilterOperation | None = None,
        relationship_child_workspaces: set[str] | None = None,
        workspaces: Sequence[str] | None = None,
        distinct_on: Literal["name"] | None = None,
        exclude_deleting_workspaces: bool = False,
        session: AsyncSession | None = None,
    ) -> dict[str, int]:
        """Count filtered entities grouped by a direct string data field."""
        self.field_policy.validate_query(filter_op, group_by=group_by)
        _validate_workspace_scope(workspace, workspaces, distinct_on)
        async with self._get_session(session) as sess:
            parts = group_by.split(".")
            if len(parts) != 2 or parts[0] != "data" or not parts[1].isidentifier():
                raise ValueError(f"Field '{group_by}' is not a direct string data field")

            field = parts[1]
            raw_group_column = DBEntity.data[field]
            group_column = raw_group_column.as_string()
            if self._is_sqlite(sess):
                json_type = func.json_type(DBEntity.data, f"$.{field}")
                string_type = "text"
            else:
                json_type = func.json_typeof(raw_group_column)
                string_type = "string"

            filter_repo = SQLAlchemyFilterRepository(
                DBEntity,
                relationship_child_workspaces=relationship_child_workspaces,
                exclude_deleting_workspaces=exclude_deleting_workspaces,
                dialect_name=sess.get_bind().dialect.name,
            )
            matching = select(DBEntity).where(DBEntity.entity_type == entity_type)
            if workspace != ALL_WORKSPACES:
                matching = matching.where(DBEntity.workspace == workspace)
            if workspaces is not None:
                matching = matching.where(DBEntity.workspace.in_(workspaces))
            if exclude_deleting_workspaces:
                matching = matching.where(
                    DBEntity.workspace.in_(select(DBWorkspace.name).where(DBWorkspace.deletion_stage.is_(None)))
                )
            if filter_op is not None:
                matching = matching.where(filter_op.apply(filter_repo))
            if distinct_on is not None and workspaces is not None:
                matching = select(DBEntity).where(DBEntity.id.in_(_first_by_workspace_order(matching, workspaces)))

            query = (
                matching.with_only_columns(group_column, func.count())
                .select_from(DBEntity)
                .where(json_type == string_type)
            )

            rows = (await sess.execute(query.group_by(group_column).limit(MAX_GROUP_COUNT_ROWS + 1))).all()
            if len(rows) > MAX_GROUP_COUNT_ROWS:
                raise ValueError(
                    f"Grouped count has more than {MAX_GROUP_COUNT_ROWS} distinct values; "
                    "narrow the filter or choose a lower-cardinality field."
                )
            return {str(key): int(count) for key, count in rows}

    async def update_entity(
        self,
        *,
        entity_id: str,
        data: Dict[str, Any],
        name: str | None = None,
        project: str | None = None,
        updated_by: str | None = None,
        expected_db_version: int | None = None,
        session: AsyncSession | None = None,
    ) -> Entity:
        """Update an entity by ID, optionally changing its name."""
        async with self._get_session(session, for_write=True) as sess:
            result = await sess.execute(select(DBEntity).where(DBEntity.id == entity_id))
            existing_entity = result.scalar_one_or_none()
            if existing_entity is None:
                raise EntityNotFoundError(f"Entity with ID '{entity_id}' not found")

            if expected_db_version is not None and existing_entity.db_version != expected_db_version:
                raise EntityVersionConflictError(f"Entity {entity_id!r} was modified by another request.")

            stored_data = self.field_policy.update_data(data, existing_entity.data)
            _validate_json_data(stored_data)
            existing_entity.data = stored_data
            if name is not None:
                existing_entity.name = name
            if project is not None:
                existing_entity.project = project
            if updated_by is not None:
                existing_entity.updated_by = updated_by
            # Every successful update advances the conditional-write boundary,
            # including an otherwise unchanged payload used as a fence.
            existing_entity.db_version += 1
            try:
                return await self._commit_snapshot(sess, existing_entity)
            except StaleDataError as err:
                raise EntityVersionConflictError(
                    f"Entity with ID '{entity_id}' was modified by another request. Please refetch and retry."
                ) from err

    async def update_entity_by_name(
        self,
        *,
        workspace: str,
        entity_type: str,
        name: str,
        data: Dict[str, Any],
        new_name: str | None = None,
        parent: str | None = None,
        project: str | None = None,
        updated_by: str | None = None,
        expected_db_version: int | None = None,
        session: AsyncSession | None = None,
    ) -> Entity:
        """Update an entity by name, optionally changing its name."""
        async with self._get_session(session, for_write=True) as sess:
            query = select(DBEntity).where(
                DBEntity.workspace == workspace,
                DBEntity.entity_type == entity_type,
                DBEntity.name == name,
            )
            if parent is None:
                query = query.where(DBEntity.parent.is_(None))
            else:
                query = query.where(DBEntity.parent == parent)

            result = await sess.execute(query)
            existing_entity = result.scalar_one_or_none()
            if existing_entity is None:
                raise EntityNotFoundError(
                    f"Entity '{name}' of type '{entity_type}' not found in workspace '{workspace}'"
                )

            # Check expected_db_version atomically in the same transaction
            if expected_db_version is not None and existing_entity.db_version != expected_db_version:
                raise EntityVersionConflictError(
                    f"Entity '{name}' of type '{entity_type}' in workspace '{workspace}' was modified by another request. "
                    f"Expected version {expected_db_version}, but current version is {existing_entity.db_version}. Please refetch and retry."
                )

            stored_data = self.field_policy.update_data(data, existing_entity.data)
            _validate_json_data(stored_data)
            existing_entity.data = stored_data
            if new_name is not None:
                existing_entity.name = new_name
            if project is not None:
                existing_entity.project = project
            if updated_by is not None:
                existing_entity.updated_by = updated_by
            # Every successful update advances the conditional-write boundary,
            # including an otherwise unchanged payload used as a fence.
            existing_entity.db_version += 1
            try:
                return await self._commit_snapshot(sess, existing_entity)
            except StaleDataError as err:
                raise EntityVersionConflictError(
                    f"Entity '{name}' of type '{entity_type}' in workspace '{workspace}' was modified by another request. Please refetch and retry."
                ) from err

    async def delete_entity(
        self,
        *,
        entity_id: str,
        expected_db_version: int | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Delete an entity by ID."""
        async with self._get_session(session, for_write=True) as sess:
            result = await sess.execute(select(DBEntity).where(DBEntity.id == entity_id))
            existing_entity = result.scalar_one_or_none()
            if existing_entity is None:
                return 0

            if expected_db_version is not None and existing_entity.db_version != expected_db_version:
                raise EntityVersionConflictError(f"Entity {entity_id!r} was modified by another request.")

            try:
                await sess.delete(existing_entity)
                await sess.commit()
            except StaleDataError as err:
                await sess.rollback()
                raise EntityVersionConflictError(f"Entity {entity_id!r} was modified by another request.") from err
            return 1

    async def delete_entity_by_name(
        self,
        *,
        workspace: str,
        entity_type: str,
        name: str,
        parent: Optional[str] = None,
        expected_db_version: int | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Delete an entity by name."""
        async with self._get_session(session, for_write=True) as sess:
            query = select(DBEntity).where(
                DBEntity.workspace == workspace,
                DBEntity.entity_type == entity_type,
                DBEntity.name == name,
            )
            if parent is None:
                query = query.where(DBEntity.parent.is_(None))
            else:
                query = query.where(DBEntity.parent == parent)

            result = await sess.execute(query)
            existing_entity = result.scalar_one_or_none()
            if existing_entity is None:
                return 0

            if expected_db_version is not None and existing_entity.db_version != expected_db_version:
                raise EntityVersionConflictError(
                    f"Entity '{name}' of type '{entity_type}' in workspace '{workspace}' was modified by another request. "
                    f"Expected version {expected_db_version}, but current version is {existing_entity.db_version}. Please refetch and retry."
                )

            try:
                await sess.delete(existing_entity)
                await sess.commit()
            except StaleDataError as err:
                await sess.rollback()
                raise EntityVersionConflictError(
                    f"Entity '{name}' of type '{entity_type}' in workspace '{workspace}' was modified by another request. Please refetch and retry."
                ) from err
            return 1
