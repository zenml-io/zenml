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
"""Shared Node.js host runner for the native MCP App view tests."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.unit.zenml_mcp.replay import connected
from zenml_mcp import views

VIEWS = {
    "zenml_open_dag_inspector": views.DAG_INSPECTOR_UI_URI,
    "zenml_open_stack_explorer": views.STACK_EXPLORER_UI_URI,
    "zenml_open_model_control_plane": views.MODEL_CONTROL_PLANE_UI_URI,
}
VIEW_HOST = Path(__file__).with_name("view_host.mjs")
RUN = "4b1f2c3d-0000-4000-8000-000000000001"
STEP = "4b1f2c3d-0000-4000-8000-000000000013"
ARTIFACT = "4b1f2c3d-0000-4000-8000-000000000021"
STACK = "4b1f2c3d-0000-4000-8000-000000000031"
COMPONENT = "4b1f2c3d-0000-4000-8000-000000000032"

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="needs Node.js"
)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("unreachable")


def served(uri: str) -> str:
    """Read a served MCP view HTML document from an unconnected server.

    Args:
        uri: The view's resource URI.

    Returns:
        The rendered view HTML.
    """

    async def read() -> str:
        async with connected(_unreachable) as mcp:
            view = await mcp.read_resource(uri)
            return view.contents[0].text  # type: ignore[union-attr]

    return asyncio.run(read())


def hosted(
    uri: str,
    opened: dict[str, Any],
    probe: str,
    folder: Path,
    *flags: str,
) -> dict[str, Any]:
    """Run a served view inside `view_host.mjs` and return the observed JSON.

    Args:
        uri: The view's resource URI.
        opened: The opening tool arguments delivered via `tool-input`.
        probe: JavaScript expression evaluated once the view settles.
        folder: Temporary directory to write the served HTML into.
        *flags: Optional flags passed to `view_host.mjs` (e.g. `--dom`, `--empty`).

    Returns:
        The JSON payload printed by `view_host.mjs`.
    """
    view_file = folder / "view.html"
    view_file.write_text(served(uri))
    out = subprocess.run(
        [
            "node",
            str(VIEW_HOST),
            str(view_file),
            json.dumps(opened),
            probe,
            *flags,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    seen: dict[str, Any] = json.loads(out.stdout)
    return seen


def probed(view: str, opened: dict[str, Any], body: str, folder: Path) -> Any:
    """Run an async JS snippet inside a hosted view and return its result.

    Args:
        view: The tool name that opens the view.
        opened: Opening tool arguments besides `workspace`.
        body: Body of an async function evaluated after initial load.
        folder: Temporary directory for the served HTML.

    Returns:
        The JSON-decoded return value of `body`.
    """
    probe = f"await (async () => {{ {body} }})()"
    return hosted(
        VIEWS[view], {"workspace": "research", **opened}, probe, folder
    )["probed"]
