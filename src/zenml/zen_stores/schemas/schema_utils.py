#  Copyright (c) ZenML GmbH 2022. All Rights Reserved.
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
"""Utility functions for SQLModel schemas."""

from typing import Any, List, Optional

from sqlalchemy import Column, ForeignKey, Index, String
from sqlalchemy.dialects.mysql import VARCHAR
from sqlmodel import Field, Relationship

from zenml.constants import IS_DEBUG_ENV

# A hex SHA-256 compared byte for byte, as MySQL collations can treat
# different digests as equal.
PAYLOAD_DIGEST_TYPE = String(64).with_variant(
    VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql", "mariadb"
)


def foreign_key_constraint_name(
    source: str, target: str, source_column: str
) -> str:
    """Defines the name of a foreign key constraint.

    For simplicity, we use the naming convention used by alembic here:
    https://alembic.sqlalchemy.org/en/latest/batch.html#dropping-unnamed-or-named-foreign-key-constraints.

    Args:
        source: Source table name.
        target: Target table name.
        source_column: Source column name.

    Returns:
        Name of the foreign key constraint.
    """
    return f"fk_{source}_{source_column}_{target}"


def build_foreign_key_field(
    source: str,
    target: str,
    source_column: str,
    target_column: str,
    ondelete: str,
    nullable: bool,
    custom_constraint_name: Optional[str] = None,
    **sa_column_kwargs: Any,
) -> Any:
    """Build a SQLModel foreign key field.

    Args:
        source: Source table name.
        target: Target table name.
        source_column: Source column name.
        target_column: Target column name.
        ondelete: On delete behavior.
        nullable: Whether the field is nullable.
        custom_constraint_name: Custom name for the foreign key constraint.
        **sa_column_kwargs: Keyword arguments for the SQLAlchemy column.

    Returns:
        SQLModel foreign key field.

    Raises:
        ValueError: If the ondelete and nullable arguments are not compatible,
            or if the foreign key constraint name is too long.
    """
    if not nullable and ondelete == "SET NULL":
        raise ValueError(
            "Cannot set ondelete to SET NULL if the field is not nullable."
        )
    constraint_name = custom_constraint_name or foreign_key_constraint_name(
        source=source,
        target=target,
        source_column=source_column,
    )
    if len(constraint_name) > 64:
        raise ValueError(
            f"Foreign key constraint name {constraint_name} is too long. "
            "The maximum length is 64 characters."
        )
    return Field(
        sa_column=Column(
            ForeignKey(
                f"{target}.{target_column}",
                name=constraint_name,
                ondelete=ondelete,
            ),
            nullable=nullable,
            **sa_column_kwargs,
        ),
    )


def build_payload_id_field() -> Any:
    """Build a SQLModel field that references an execution payload.

    The field has no foreign key: a key would need an index on each of the
    largest tables and make adding the column slow on populated databases.

    Returns:
        SQLModel field.
    """
    return Field(
        default=None, sa_column=Column(PAYLOAD_DIGEST_TYPE, nullable=True)
    )


def build_payload_relationship(payload_id: str) -> Any:
    """Build a SQLModel relationship to a referenced execution payload.

    Debug and test builds raise if a query did not load a payload that is
    read, as loading it lazily runs one more query per record.

    Args:
        payload_id: The referencing field, as `ClassName.field`.

    Returns:
        SQLModel relationship.
    """
    return Relationship(
        sa_relationship_kwargs={
            "primaryjoin": f"foreign({payload_id}) == ExecutionPayloadSchema.sha256",
            "uselist": False,
            "viewonly": True,
            "lazy": "raise_on_sql" if IS_DEBUG_ENV else "select",
        }
    )


def get_index_name(table_name: str, column_names: List[str]) -> str:
    """Get the name for an index.

    Args:
        table_name: The name of the table for which the index will be created.
        column_names: Names of the columns on which the index will be created.

    Returns:
        The index name.
    """
    columns = "_".join(column_names)
    # MySQL allows a maximum of 64 characters in identifiers
    return f"ix_{table_name}_{columns}"[:64]


def build_index(
    table_name: str, column_names: List[str], **kwargs: Any
) -> Index:
    """Build an index object.

    Args:
        table_name: The name of the table for which the index will be created.
        column_names: Names of the columns on which the index will be created.
        **kwargs: Additional keyword arguments to pass to the Index.

    Returns:
        The index.
    """
    name = get_index_name(table_name=table_name, column_names=column_names)
    return Index(name, *column_names, **kwargs)
