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
"""Operator commands that store the texts of existing records as payloads.

They print counts only: the texts can hold secrets, and so can the messages
of database errors, which is why an unexpected error prints its type only.
"""

from typing import Any, Callable, TypeVar

import click

from zenml.cli import utils as cli_utils
from zenml.cli.cli import TagGroup, cli
from zenml.enums import CliCategories

T = TypeVar("T")


@cli.group(
    "execution-payloads",
    cls=TagGroup,
    tag=CliCategories.MANAGEMENT_TOOLS,
    hidden=True,
)
def execution_payloads() -> None:
    """Store the texts of existing execution records as shared payloads."""


def _run(command: Callable[[Any], T]) -> T:
    """Run a command on the database of the configured SQL store.

    Args:
        command: The command, called with the database engine.

    Returns:
        The result of the command.
    """
    from zenml.zen_stores.execution_payloads import (
        ExecutionPayloadError,
        open_execution_payload_database,
    )

    try:
        engine = open_execution_payload_database()
        # Built from the URL fields, so the user and password are never shown.
        url = engine.url
        port = f":{url.port}" if url.port else ""
        cli_utils.declare(
            f"Database: {url.get_backend_name()}://{url.host or ''}{port}"
            f"/{url.database or ''}"
        )
        try:
            return command(engine)
        finally:
            engine.dispose()
    except ExecutionPayloadError as e:
        cli_utils.error(str(e))
    except Exception as e:
        cli_utils.error(f"The command failed with {type(e).__name__}.")


@execution_payloads.command("status")
def execution_payloads_status() -> None:
    """Count the texts still stored inline, and the payloads.

    This only reads, so it can run while servers use the database.
    """
    from zenml.zen_stores.execution_payloads import (
        get_execution_payload_status,
    )

    result = _run(get_execution_payload_status)
    for column, count in result.pending.items():
        cli_utils.declare(f"{column}: {count} pending")
    cli_utils.declare(f"payloads: {result.payloads}")


@execution_payloads.command("convert")
def execution_payloads_convert() -> None:
    """Store the inline texts of existing records as payloads.

    Every ZenML server and client that uses the database must be stopped.
    """
    from zenml.zen_stores.execution_payloads import convert_execution_payloads

    converted = _run(convert_execution_payloads)
    for column, count in converted.items():
        cli_utils.declare(f"{column}: {count} converted")


@execution_payloads.command("prune")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Only count the payloads that no record uses.",
)
def execution_payloads_prune(dry_run: bool) -> None:
    """Delete the payloads that no record uses.

    Every ZenML server and client that uses the database must be stopped.

    Args:
        dry_run: Whether to only count them.
    """
    from zenml.zen_stores.execution_payloads import prune_execution_payloads

    count = _run(lambda engine: prune_execution_payloads(engine, dry_run))
    if dry_run:
        cli_utils.declare(f"{count} unused payloads would be deleted.")
    else:
        cli_utils.declare(f"{count} unused payloads deleted.")
