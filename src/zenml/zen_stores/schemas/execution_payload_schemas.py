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
"""SQLModel implementation of the execution payload table."""

import hashlib
import zlib
from typing import Optional, TypeVar

from sqlalchemy import Column, LargeBinary
from sqlalchemy.dialects.mysql import LONGBLOB
from sqlmodel import Field, SQLModel

from zenml.zen_stores.schemas.schema_utils import PAYLOAD_DIGEST_TYPE

InlineText = TypeVar("InlineText", str, Optional[str])


class ExecutionPayloadSchema(SQLModel, table=True):
    """SQL Model for a text of execution records, stored once per content.

    Snapshots, step configurations, runs and step runs repeat the same
    configurations, environments and source code. Each distinct text is
    stored here once, compressed, and the records reference it by digest.
    Rows are never updated, so writers of the same text can share one.
    """

    __tablename__ = "execution_payload"

    sha256: str = Field(
        sa_column=Column(PAYLOAD_DIGEST_TYPE, primary_key=True, nullable=False)
    )
    payload: bytes = Field(
        sa_column=Column(
            LargeBinary().with_variant(LONGBLOB, "mysql", "mariadb"),
            nullable=False,
        )
    )

    @staticmethod
    def digest(text: str) -> str:
        """Get the digest that identifies a text.

        Args:
            text: The text.

        Returns:
            The hex SHA-256 of the UTF-8 text.
        """
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @classmethod
    def from_text(cls, text: str) -> "ExecutionPayloadSchema":
        """Create a payload from a text.

        Args:
            text: The text.

        Returns:
            The payload.
        """
        return cls(
            sha256=cls.digest(text),
            payload=zlib.compress(text.encode("utf-8")),
        )

    def to_text(self) -> str:
        """Get the text of the payload.

        Returns:
            The text.
        """
        return zlib.decompress(self.payload).decode("utf-8")

    @staticmethod
    def resolve(
        inline_text: InlineText,
        payload_id: Optional[str],
        payload: Optional["ExecutionPayloadSchema"],
    ) -> InlineText:
        """Get the text of a record that is stored inline or as a payload.

        Args:
            inline_text: The text stored in the record.
            payload_id: The digest the record references.
            payload: The referenced payload.

        Raises:
            RuntimeError: If the record references a missing payload.

        Returns:
            The text.
        """
        if payload_id is None:
            return inline_text
        if payload is None:
            raise RuntimeError(f"Missing execution payload `{payload_id}`.")
        return payload.to_text()
