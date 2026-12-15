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
"""This server's own views: the run DAG inspector and the stack explorer.

Each is served with its App library inlined, loads nothing from another
origin, and sends only the `workspace` of the call that opened it with the
tool calls it makes, each of which this server's strict tools accept.
"""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("mcp")

from tests.unit.zenml_mcp.replay import connected  # noqa: E402
from zenml_mcp import views  # noqa: E402
from zenml_mcp.registry import ToolSpec  # noqa: E402
from zenml_mcp.tools import CONTENT_SPECS, TOOL_SPECS  # noqa: E402

VIEWS = {
    "zenml_open_dag_inspector": views.DAG_INSPECTOR_UI_URI,
    "zenml_open_stack_explorer": views.STACK_EXPLORER_UI_URI,
}
VIEW_HOST = Path(__file__).with_name("view_host.mjs")
# A URL the browser would load: an import, a `src` or `href`, or a CSS `url()`.
_LOADED_URL = re.compile(
    r"""(?:\bimport\b[^;\n]*?["']|\b(?:src|href)\s*=\s*["']?|url\(\s*["']?)\s*(?:https?:)?//""",
    re.IGNORECASE,
)
RUN = "4b1f2c3d-0000-4000-8000-000000000001"
STEP = "4b1f2c3d-0000-4000-8000-000000000013"
ARTIFACT = "4b1f2c3d-0000-4000-8000-000000000021"
STACK = "4b1f2c3d-0000-4000-8000-000000000031"
COMPONENT = "4b1f2c3d-0000-4000-8000-000000000032"


def _spec(name: str) -> ToolSpec:
    return next(spec for spec in TOOL_SPECS if spec.name == name)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("unreachable")


def _served(uri: str) -> str:
    async def read() -> str:
        async with connected(_unreachable) as mcp:
            view = await mcp.read_resource(uri)
            return view.contents[0].text  # type: ignore[union-attr]

    return asyncio.run(read())


@pytest.mark.parametrize("name", sorted(VIEWS))
def test_a_view_tool_reads_nothing_and_names_its_view(name: str) -> None:
    """The tool that opens a view is a read and points at the view.

    Args:
        name: The tool.
    """
    spec = _spec(name)
    assert spec.annotations.read_only_hint is True
    assert spec.annotations.destructive_hint is False
    assert spec.meta == {"ui": {"resourceUri": VIEWS[name]}}


@pytest.mark.parametrize("uri", sorted(VIEWS.values()))
def test_a_view_is_an_app_resource_that_allows_no_other_origin(
    uri: str,
) -> None:
    """The view is served as an MCP App whose CSP names no domain.

    Args:
        uri: The view's resource.
    """
    spec = next(
        s for s in CONTENT_SPECS if s.kind == "resource" and s.name == uri
    )
    assert spec.options["mime_type"] == "text/html;profile=mcp-app"
    assert spec.options["meta"] == {"ui": {"csp": {"resourceDomains": []}}}


@pytest.mark.parametrize("uri", sorted(VIEWS.values()))
def test_a_view_inlines_its_library_and_loads_nothing_from_elsewhere(
    uri: str,
) -> None:
    """The served view defines `App` itself and names no URL it would load.

    Args:
        uri: The view's resource.
    """
    html = _served(uri)
    assert "const { App } = (() => {" in html
    assert "unpkg.com" not in html
    assert not _LOADED_URL.search(html), _LOADED_URL.search(html)
    assert "{{EXT_APPS}}" not in html
    assert not re.search(r"\{\{\s*[A-Z_]+\s*\}\}", html)
    # The view's own source names no web address at all, sample data included.
    source = html.replace(views._ext_apps(), "")
    assert not re.search(r"https?://", source)
    assert source.count('<script type="module">') == 1


def test_the_apps_list_names_both_views() -> None:
    """`resource://zenml_server/apps` lists the new views with the old."""
    apps = json.loads(asyncio.run(views.list_apps()))["apps"]
    entries = {app["id"]: app["entry"] for app in apps}
    assert entries["zenml.dag_inspector"] == views.DAG_INSPECTOR_UI_URI
    assert entries["zenml.stack_explorer"] == views.STACK_EXPLORER_UI_URI
    assert len(apps) == 4


def test_a_view_tool_answers_with_the_tools_to_use_without_it() -> None:
    """A host that can't show the view is told which tools read the same."""
    dag = asyncio.run(views.zenml_open_dag_inspector(None, run="train-1"))  # type: ignore[arg-type]
    for tool in (
        "zenml_get_pipeline_run",
        "zenml_get_step_run",
        "zenml_get_step_logs",
        "zenml_get_step_code",
        "zenml_get_artifact_version",
    ):
        assert tool in dag
    assert "'train-1'" in dag
    stack = asyncio.run(views.zenml_open_stack_explorer(None))  # type: ignore[arg-type]
    for tool in (
        "zenml_list_stacks",
        "zenml_get_stack",
        "zenml_list_stack_components",
        "zenml_list_service_connectors",
        "zenml_list_flavors",
    ):
        assert tool in stack


def _hosted(
    uri: str,
    opened: dict[str, Any],
    probe: str,
    folder: Path,
    *flags: str,
) -> dict[str, Any]:
    served = folder / "view.html"
    served.write_text(_served(uri))
    out = subprocess.run(
        [
            "node",
            str(VIEW_HOST),
            str(served),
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


def _check_calls(calls: list[dict[str, Any]], leaks: str) -> None:
    """Check the calls a view made in a host that names the workspace late.

    The first call left before the workspace was known and was asked again
    with it; every call carries only arguments its tool takes.

    Args:
        calls: The calls, in the order the view made them.
        leaks: The argument of the opening call that only its own tools take.
    """
    first = calls[0]
    assert first["refused"] and "workspace" not in first["arguments"]
    assert calls[1] == {
        "name": first["name"],
        "arguments": {**first["arguments"], "workspace": "research"},
        "refused": False,
    }
    for call in calls[1:]:
        arguments = dict(call["arguments"])
        assert arguments.pop("workspace") == "research", call
        assert not call["refused"], call
        _spec(call["name"]).arguments.model_validate(arguments)
    named = [c["name"] for c in calls if leaks in c["arguments"]]
    allowed = {
        "run": {"zenml_get_pipeline_run", "zenml_list_artifact_versions"},
        "stack": {"zenml_list_pipeline_runs", "zenml_get_stack"},
    }[leaks]
    assert set(named) <= allowed, named


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_dag_inspector_reads_in_the_workspace_it_was_opened_in(
    tmp_path: Path,
) -> None:
    """Opened on a run, the inspector reads in that call's workspace.

    It reads the run, a step's details, logs and code, and an artifact.

    Args:
        tmp_path: Where the served view is written.
    """
    probe = (
        "await (async () => {"
        ' await selectStep("train"); await showTab("logs"); await showTab("code");'
        ' await openDagArtifact(state.graph.nodes.find((n) => n.name === "raw"));'
        " return { run: state.run.id, artifact: state.drawer.id,"
        " edges: state.graph.edges.map((e) => `${e.from}>${e.to}`) };"
        " })()"
    )
    seen = _hosted(
        views.DAG_INSPECTOR_UI_URI,
        {"workspace": "research", "run": RUN},
        probe,
        tmp_path,
    )
    calls = seen["calls"]
    _check_calls(calls, "run")
    asked = {c["name"]: c["arguments"] for c in calls}
    assert asked["zenml_get_pipeline_run"]["run"] == RUN
    assert asked["zenml_get_step_run"] == {
        "step_run_id": STEP,
        "workspace": "research",
    }
    assert asked["zenml_get_step_logs"]["step_run_id"] == STEP
    assert asked["zenml_get_step_code"]["step_run_id"] == STEP
    assert asked["zenml_get_artifact_version"] == {
        "artifact_version_id": ARTIFACT,
        "include_visualization": True,
        "workspace": "research",
    }
    assert not seen["refused"]
    assert seen["probed"]["run"] == RUN
    assert seen["probed"]["artifact"] == ARTIFACT
    # The failed step reads only `train_set`, so `test_set` is a leaf.
    assert "a|split|train_set>s|train" in seen["probed"]["edges"]
    assert "a|split|test_set>s|train" not in seen["probed"]["edges"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_stack_explorer_reads_in_the_workspace_it_was_opened_in(
    tmp_path: Path,
) -> None:
    """Opened on a stack, the explorer reads in that call's workspace.

    It reads the stack's runs, every component and connector, and one
    component with its flavor's schema.

    Args:
        tmp_path: Where the served view is written.
    """
    probe = (
        "await (async () => {"
        ' await showView("components"); await showView("connectors");'
        f' await openComponent("{COMPONENT}");'
        " return { stack: state.stackId, drawer: state.drawer };"
        " })()"
    )
    seen = _hosted(
        views.STACK_EXPLORER_UI_URI,
        {"workspace": "research", "stack": "prod"},
        probe,
        tmp_path,
    )
    calls = seen["calls"]
    _check_calls(calls, "stack")
    asked = {c["name"]: c["arguments"] for c in calls}
    assert asked["zenml_list_pipeline_runs"]["stack"] == STACK
    assert asked["zenml_get_resource"] == {
        "resource_type": "stack_component",
        "resource_id": COMPONENT,
        "component_type": "orchestrator",
        "hydrate": True,
        "workspace": "research",
    }
    assert asked["zenml_list_flavors"] == {
        "component_type": "orchestrator",
        "name": "kubernetes",
        "include_config": True,
        "workspace": "research",
    }
    assert {
        "zenml_list_stack_components",
        "zenml_list_service_connectors",
    } <= set(asked)
    assert not seen["refused"]
    assert seen["probed"]["stack"] == STACK
    assert seen["probed"]["drawer"]["flavor"] == "kubernetes"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
@pytest.mark.parametrize("uri", sorted(VIEWS.values()))
def test_a_view_opened_on_nothing_makes_one_read_per_load(
    uri: str, tmp_path: Path
) -> None:
    """With nothing to show, each load is one list call.

    The first is refused before the workspace arrives and asked again with
    it; the tool result starts the third.

    Args:
        uri: The view's resource.
        tmp_path: Where the served view is written.
    """
    seen = _hosted(uri, {"workspace": "research"}, "null", tmp_path, "--empty")
    names = [c["name"] for c in seen["calls"]]
    assert len(names) == 3 and len(set(names)) == 1, names
    assert [c["arguments"].get("workspace") for c in seen["calls"]] == [
        None,
        "research",
        "research",
    ]
    assert not seen["refused"]
