#  Copyright (c) ZenML GmbH 2026. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at:
#
#       https://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express
#  or implied. See the License for the specific language governing
#  permissions and limitations under the License.
"""Storage of the texts of execution records as shared payloads.

Besides saving the texts of a request, this holds the operator commands that
convert the texts of existing records and delete payloads that no record uses.
`convert` and `prune` require that no other process writes to the database.
"""

import os
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Type
from uuid import UUID

import sqlalchemy as sa
from alembic.runtime.migration import MigrationContext
from pydantic import BaseModel
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.dml import Insert
from sqlmodel import Session, col, select

from zenml.logger import get_logger
from zenml.zen_stores.migrations.alembic import Alembic
from zenml.zen_stores.schemas import (
    BaseSchema,
    ExecutionPayloadSchema,
    PipelineRunSchema,
    PipelineSnapshotSchema,
    StepConfigurationSchema,
    StepRunSchema,
)

logger = get_logger(__name__)

# The eight columns that hold a text inline, each with the column that
# references its payload instead, and whether the inline column is required
# (it then holds an empty text instead of NULL once the text is a payload).
_COLUMN_PAIRS: List[Tuple[Type[BaseSchema], Any, Any, bool]] = [
    (
        PipelineSnapshotSchema,
        PipelineSnapshotSchema.pipeline_configuration,
        PipelineSnapshotSchema.pipeline_configuration_payload_id,
        True,
    ),
    (
        PipelineSnapshotSchema,
        PipelineSnapshotSchema.client_environment,
        PipelineSnapshotSchema.client_environment_payload_id,
        True,
    ),
    (
        PipelineSnapshotSchema,
        PipelineSnapshotSchema.pipeline_spec,
        PipelineSnapshotSchema.pipeline_spec_payload_id,
        False,
    ),
    (
        PipelineSnapshotSchema,
        PipelineSnapshotSchema.source_code,
        PipelineSnapshotSchema.source_code_payload_id,
        False,
    ),
    (
        StepConfigurationSchema,
        StepConfigurationSchema.config,
        StepConfigurationSchema.config_payload_id,
        True,
    ),
    (
        StepRunSchema,
        StepRunSchema.source_code,
        StepRunSchema.source_code_payload_id,
        False,
    ),
    (
        StepRunSchema,
        StepRunSchema.docstring,
        StepRunSchema.docstring_payload_id,
        False,
    ),
    (
        PipelineRunSchema,
        PipelineRunSchema.orchestrator_environment,
        PipelineRunSchema.orchestrator_environment_payload_id,
        False,
    ),
]
_BATCH_ROWS = 500
# A batch's payload insert must fit the smallest default packet of the
# supported servers (16 MiB on MariaDB), also when the texts do not compress.
_BATCH_BYTES = 8 * 1024 * 1024
# A MySQL column can use any character set; as utf8mb4 its bytes are the
# UTF-8 bytes of the text the client reads.
_UTF8_TEXT = sa.String().with_variant(
    mysql.CHAR(charset="utf8mb4"), "mysql", "mariadb"
)

_INSERT_ATTEMPTS = 3
# InnoDB "record has changed since last read" and deadlock: the insert lost to
# a concurrent writer of the same payload and succeeds when it runs again.
_LOST_CONFLICT_ERRNOS = (1020, 1213)


def save_execution_payloads(
    session: Session, texts: Iterable[Optional[str]]
) -> Dict[str, str]:
    """Save texts as execution payloads, before the records that use them.

    This commits the session. Callers run it after the checks that can reject
    a request and before its first write, so that a record is committed only
    after its texts and the payload insert holds no lock on a record. A
    request rejected later, for example by a name conflict, can leave unused
    payloads behind.

    Args:
        session: The session of the request.
        texts: The texts to save. Empty and missing texts stay inline.

    Returns:
        The payload ID of each saved text.
    """
    payload_ids = {
        text: ExecutionPayloadSchema.digest(text) for text in texts if text
    }
    if not payload_ids:
        return {}
    existing = set(
        session.exec(
            select(ExecutionPayloadSchema.sha256).where(
                col(ExecutionPayloadSchema.sha256).in_(payload_ids.values())
            )
        )
    )
    # Ends the request's reads, so that the insert reads nothing that a
    # concurrent writer can change.
    session.commit()
    missing = {
        payload_id: text
        for text, payload_id in payload_ids.items()
        if payload_id not in existing
    }
    if missing:
        # Sorted, so that writers of overlapping payloads lock them in one
        # order.
        _insert_payloads(
            session,
            [
                ExecutionPayloadSchema.from_text(missing[payload_id])
                for payload_id in sorted(missing)
            ],
        )
    return payload_ids


def _insert_payloads(
    session: Session, payloads: List[ExecutionPayloadSchema]
) -> None:
    """Insert payloads in one statement, skipping those that exist.

    Args:
        session: The session of the request.
        payloads: The payloads.

    Raises:
        OperationalError: If the insert failed for another reason than a lost
            conflict, or lost every attempt.
    """
    rows = [
        {"sha256": payload.sha256, "payload": payload.payload}
        for payload in payloads
    ]
    statement: Insert
    if session.get_bind().dialect.name == "sqlite":
        statement = (
            sqlite_insert(ExecutionPayloadSchema)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["sha256"])
        )
    else:
        insert = mysql_insert(ExecutionPayloadSchema).values(rows)
        statement = insert.on_duplicate_key_update(
            sha256=insert.inserted.sha256
        )
    for attempt in range(1, _INSERT_ATTEMPTS + 1):
        try:
            session.execute(statement)
            session.commit()
            return
        except OperationalError as error:
            session.rollback()
            errno = (
                error.orig.args[0] if error.orig and error.orig.args else None
            )
            if (
                attempt == _INSERT_ATTEMPTS
                or errno not in _LOST_CONFLICT_ERRNOS
            ):
                raise


class ExecutionPayloadError(RuntimeError):
    """An operator command failed. The message holds no text."""


class ExecutionPayloadStatus(BaseModel):
    """The texts that are still stored inline, and the stored payloads."""

    pending: Dict[str, int]
    payloads: int


def open_execution_payload_database() -> Engine:
    """Open the database of the configured SQL store for operator commands.

    Unlike opening the store, this never creates the database.

    Raises:
        ExecutionPayloadError: If the store is not a SQL database, the SQLite
            database file does not exist, or the database is not migrated to
            this release.

    Returns:
        The database engine.
    """
    from zenml.config.global_config import GlobalConfiguration
    from zenml.enums import StoreType
    from zenml.zen_stores.sql_zen_store import (
        SQLDatabaseDriver,
        SqlZenStoreConfiguration,
    )

    store_config = GlobalConfiguration().store_configuration
    if store_config.type != StoreType.SQL:
        raise ExecutionPayloadError(
            "This command needs a SQL database, not a ZenML server. Set "
            "ZENML_STORE_URL to the URL of the database."
        )
    config = SqlZenStoreConfiguration(**store_config.model_dump())
    # SQLite creates a missing database file when it connects.
    if config.driver == SQLDatabaseDriver.SQLITE and not (
        config.database and os.path.isfile(config.database)
    ):
        raise ExecutionPayloadError("The SQLite database file does not exist.")
    url, connect_args, engine_args = config.get_sqlalchemy_config()
    engine = sa.create_engine(url, connect_args=connect_args, **engine_args)
    config.configure_engine_auth(engine)
    migrated = False
    try:
        # Unlike `Alembic.current_revisions`, this never creates the version
        # table in a database that is not a ZenML database.
        with engine.connect() as connection:
            revisions = MigrationContext.configure(
                connection
            ).get_current_heads()
        migrated = set(revisions) == set(
            Alembic(engine).script_directory.get_heads()
        )
    finally:
        if not migrated:
            engine.dispose()
    if not migrated:
        raise ExecutionPayloadError(
            "The database is not migrated to this ZenML release. Upgrade it "
            "first, for example by starting the ZenML server once."
        )
    return engine


def _pending(inline: Any, reference: Any) -> Any:
    # Empty texts stay inline, as when they are written.
    return (
        col(reference).is_(None)
        & col(inline).is_not(None)
        & (sa.func.length(inline) > 0)
    )


def get_execution_payload_status(engine: Engine) -> ExecutionPayloadStatus:
    """Count the texts that are still stored inline, and the payloads.

    This only reads, so it can run while servers use the database.

    Args:
        engine: The database engine.

    Returns:
        The number of pending texts per column, and of payloads.
    """
    with Session(engine) as session:
        pending = {
            f"{schema.__tablename__}.{inline.key}": session.scalar(
                sa.select(sa.func.count())
                .select_from(schema)
                .where(_pending(inline, reference))
            )
            or 0
            for schema, inline, reference, _ in _COLUMN_PAIRS
        }
        payloads = session.scalar(
            sa.select(sa.func.count()).select_from(ExecutionPayloadSchema)
        )
    return ExecutionPayloadStatus(pending=pending, payloads=payloads or 0)


def convert_execution_payloads(engine: Engine) -> Dict[str, int]:
    """Store the inline texts of existing records as payloads.

    Each batch commits, so a stopped run continues where it stopped when it
    runs again. A batch saves its texts like a request does, then replaces
    the texts of rows with equal text in one statement each. A row whose
    text changed since it was read fails the batch, so a value written by a
    process that was not stopped is never lost.

    Args:
        engine: The database engine.

    Returns:
        The number of converted rows per column.
    """
    converted: Dict[str, int] = {}
    for schema, inline, reference, required in _COLUMN_PAIRS:
        name = f"{schema.__tablename__}.{inline.key}"
        converted[name] = 0
        after: Optional[UUID] = None
        while True:
            with Session(engine) as session:
                ids = _next_batch(session, schema, inline, reference, after)
                if not ids:
                    break
                converted[name] += _convert_batch(
                    session, schema, inline, reference, required, ids
                )
            after = ids[-1]
            logger.info("Converted %d rows of %s.", converted[name], name)
    return converted


def _next_batch(
    session: Session,
    schema: Type[BaseSchema],
    inline: Any,
    reference: Any,
    after: Optional[UUID],
) -> List[UUID]:
    """Get the IDs of the next pending rows, within the batch limits.

    Args:
        session: The database session.
        schema: The table of the column.
        inline: The inline text column.
        reference: The payload reference column.
        after: The last ID of the previous batch.

    Returns:
        The IDs, at least one if a row after `after` is pending.
    """
    query = sa.select(col(schema.id), sa.func.length(inline)).where(
        _pending(inline, reference)
    )
    if after is not None:
        query = query.where(col(schema.id) > after)
    ids: List[UUID] = []
    size = 0
    for row_id, length in session.execute(
        query.order_by(col(schema.id)).limit(_BATCH_ROWS)
    ):
        if ids and size + length > _BATCH_BYTES:
            break
        ids.append(row_id)
        size += length
    return ids


def _convert_batch(
    session: Session,
    schema: Type[BaseSchema],
    inline: Any,
    reference: Any,
    required: bool,
    ids: List[UUID],
) -> int:
    """Store the texts of some rows as payloads and reference them.

    Args:
        session: The database session.
        schema: The table of the column.
        inline: The inline text column.
        reference: The payload reference column.
        required: Whether the inline column is required.
        ids: The IDs of the rows.

    Raises:
        ExecutionPayloadError: If a row changed since it was read.

    Returns:
        The number of converted rows.
    """
    rows_by_text: Dict[str, List[UUID]] = defaultdict(list)
    for row_id, text in session.execute(
        sa.select(col(schema.id), inline).where(
            col(schema.id).in_(ids), _pending(inline, reference)
        )
    ):
        rows_by_text[text].append(row_id)
    # Commits the payloads before any row references them.
    payload_ids = save_execution_payloads(session, rows_by_text)
    for text, row_ids in rows_by_text.items():
        result = session.connection().execute(
            sa.update(schema)
            .where(
                col(schema.id).in_(row_ids),
                col(reference).is_(None),
                # Compared as bytes: a collation could equate texts that
                # differ, and then the newer one would be lost.
                sa.cast(sa.cast(inline, _UTF8_TEXT), sa.LargeBinary)
                == text.encode("utf-8"),
            )
            .values(
                {
                    reference: payload_ids[text],
                    inline: "" if required else None,
                }
            )
        )
        if result.rowcount != len(row_ids):
            session.rollback()
            raise ExecutionPayloadError(
                f"Rows of {schema.__tablename__} changed while they were "
                "converted. Stop every ZenML server and client that uses the "
                "database, then run convert again."
            )
    session.commit()
    return sum(len(row_ids) for row_ids in rows_by_text.values())


def prune_execution_payloads(engine: Engine, dry_run: bool) -> int:
    """Count or delete the payloads that no record references.

    Args:
        engine: The database engine.
        dry_run: Whether to only count them.

    Returns:
        The number of unused payloads, counted or deleted.
    """
    with Session(engine) as session:
        used: Set[str] = set()
        for schema, _, reference, _ in _COLUMN_PAIRS:
            used.update(
                session.scalars(
                    sa.select(reference)
                    .select_from(schema)
                    .where(col(reference).is_not(None))
                    .distinct()
                )
            )
        unused = [
            payload_id
            for payload_id in session.scalars(
                sa.select(col(ExecutionPayloadSchema.sha256))
            )
            if payload_id not in used
        ]
        if dry_run:
            return len(unused)
        for start in range(0, len(unused), _BATCH_ROWS):
            session.execute(
                sa.delete(ExecutionPayloadSchema).where(
                    col(ExecutionPayloadSchema.sha256).in_(
                        unused[start : start + _BATCH_ROWS]
                    )
                )
            )
            session.commit()
    return len(unused)
