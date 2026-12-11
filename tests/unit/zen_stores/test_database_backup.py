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
"""Tests for the SQLAlchemy database backup engines."""

from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from zenml.zen_stores.migrations.backup.sqlalchemy import (
    DBCloneDatabaseBackupEngine,
    FileDatabaseBackupEngine,
    InMemoryDatabaseBackupEngine,
)
from zenml.zen_stores.sql_zen_store import SqlZenStoreConfiguration


def _create(path: Path, metadata: sa.MetaData) -> sa.Engine:
    engine = sa.create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        # Lets another connection write while a backup reads.
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        metadata.create_all(connection)
    return engine


def _backed_up_rows(
    engine: sa.Engine, table: sa.Table, clone: bool
) -> list[tuple[Any, ...]]:
    """Back up a database and return the rows of a table in stored order."""
    if clone:
        copy = sa.create_engine(f"{engine.url}-copy")
        DBCloneDatabaseBackupEngine._copy_database(engine, copy)
        with copy.connect() as connection:
            query = sa.select(table).order_by(sa.text("rowid"))
            return [tuple(row) for row in connection.execute(query)]
    backup = InMemoryDatabaseBackupEngine(
        SqlZenStoreConfiguration(url=str(engine.url))
    )
    backup.backup_database()
    return [
        tuple(row.values())
        for chunk in backup.load_database_data()
        if chunk["table"] == table.name
        for row in chunk.get("data", [])
    ]


def test_dump_file_keeps_binary_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only binary values that are not UTF-8 are stored in a new form."""
    table = sa.Table(
        "t",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("value", sa.LargeBinary),
    )
    values = ["é".encode(), b'{"__zenml_base64__": "AA"}', None, b"\x1f\x8b"]
    engine = _create(tmp_path / "a.db", table.metadata)
    with engine.begin() as connection:
        for value in values:
            connection.execute(table.insert().values(value=value))
    backup = FileDatabaseBackupEngine(
        SqlZenStoreConfiguration(url=str(engine.url))
    )
    # SQLite files are copied, so the JSON dump is called directly.
    with open(tmp_path / "dump.json", "w") as dump_file:
        backup.backup_database_to_storage(dump_file=dump_file)

    with open(tmp_path / "dump.json") as dump_file:
        chunks = list(backup.load_database_data(dump_file=dump_file))
    stored = [row["value"] for chunk in chunks[1:] for row in chunk["data"]]
    assert len(chunks) == 1 + len(values)  # One row at a time.
    # Earlier releases can restore these.
    assert stored[:3] == ["é", '{"__zenml_base64__": "AA"}', None]

    monkeypatch.setattr(
        backup, "create_database", lambda drop: table.drop(engine)
    )
    with open(tmp_path / "dump.json") as dump_file:
        backup.restore_database_from_storage(dump_file=dump_file)
    with engine.connect() as connection:
        query = sa.select(table.c.value).order_by(table.c.id)
        assert connection.scalars(query).all() == values


@pytest.mark.parametrize("clone", [True, False])
def test_backup_reads_one_snapshot(tmp_path: Path, clone: bool) -> None:
    """Rows written while a backup runs are in none of its tables."""
    metadata = sa.MetaData()
    first, second = (
        sa.Table(name, metadata, sa.Column("id", sa.Integer, primary_key=True))
        for name in ("first", "second")
    )
    engine = _create(tmp_path / "a.db", metadata)
    with engine.begin() as connection:
        connection.execute(first.insert().values(id=1))
        connection.execute(second.insert().values(id=1))
    written: list[bool] = []

    def write(*args: Any) -> None:
        if args[2].startswith("SELECT second.id") and not written:
            written.append(True)
            with engine.begin() as connection:
                connection.execute(second.insert().values(id=2))

    sa.event.listen(sa.Engine, "before_cursor_execute", write)
    try:
        rows = _backed_up_rows(engine, second, clone)
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", write)
    assert written and rows == [(1,)]


@pytest.mark.parametrize("clone", [True, False])
def test_backup_copies_composite_keys_in_order(
    tmp_path: Path, clone: bool
) -> None:
    """Every row of a table with a composite key is copied once, in order."""
    table = sa.Table(
        "t",
        sa.MetaData(),
        sa.Column("a", sa.Integer, primary_key=True),
        sa.Column("b", sa.Integer, primary_key=True),
        sa.Column("created", sa.Integer),
    )
    rows = [(a, b, -(a // 3)) for a in range(13) for b in range(19)]
    engine = _create(tmp_path / "a.db", table.metadata)
    with engine.begin() as connection:
        for row in reversed(rows):
            connection.execute(table.insert().values(row))

    saved = _backed_up_rows(engine, table, clone)
    # A clone copies the oldest rows first, its tables can refer to themselves.
    assert saved == (sorted(rows, key=lambda r: (r[2], *r)) if clone else rows)
