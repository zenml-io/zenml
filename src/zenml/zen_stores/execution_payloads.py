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
"""Storage of the texts of execution records as shared payloads."""

from typing import Dict, Iterable, List, Optional

from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.dml import Insert
from sqlmodel import Session, col, select

from zenml.zen_stores.schemas import ExecutionPayloadSchema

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
