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

Each is served with its App library and shared UI kit inlined, loads nothing
from another origin except the brand fonts from `fonts.gstatic.com`, and
forwards `workspace` (and `project` where accepted) from the call that opened
it, with every tool call accepted by this server's strict tools.
"""

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")

from tests.unit.zenml_mcp.view_host import (  # noqa: E402
    ARTIFACT,
    COMPONENT,
    RUN,
    STACK,
    STEP,
    VIEWS,
    hosted,
    needs_node,
    probed,
    served,
)
from zenml_mcp import views  # noqa: E402
from zenml_mcp.registry import ToolSpec  # noqa: E402
from zenml_mcp.tools import CONTENT_SPECS, TOOL_SPECS  # noqa: E402

# A URL the browser would load: an import, a `src` or `href`, or a CSS `url()`.
_LOADED_URL = re.compile(
    r"""(?:\bimport\b[^;\n]*?["']|\b(?:src|href)\s*=\s*["']?|url\(\s*["']?)\s*(?:https?:)?//""",
    re.IGNORECASE,
)


def _spec(name: str) -> ToolSpec:
    return next(spec for spec in TOOL_SPECS if spec.name == name)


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
def test_a_view_is_an_app_resource_that_allows_only_the_font_origin(
    uri: str,
) -> None:
    """The view is served as an MCP App whose CSP names only the font origin.

    Args:
        uri: The view's resource.
    """
    spec = next(
        s for s in CONTENT_SPECS if s.kind == "resource" and s.name == uri
    )
    assert spec.options["mime_type"] == "text/html;profile=mcp-app"
    assert spec.options["meta"] == {
        "ui": {"csp": {"resourceDomains": ["https://fonts.gstatic.com"]}}
    }


@pytest.mark.parametrize("uri", [views.DASHBOARD_UI_URI, views.CHART_UI_URI])
def test_an_older_view_still_allows_no_other_origin(uri: str) -> None:
    """The dashboard and chart views, which load no fonts, name no domain.

    Args:
        uri: The view's resource.
    """
    spec = next(
        s for s in CONTENT_SPECS if s.kind == "resource" and s.name == uri
    )
    assert spec.options["meta"] == {"ui": {"csp": {"resourceDomains": []}}}


@pytest.mark.parametrize("uri", sorted(VIEWS.values()))
def test_a_view_inlines_its_library_and_loads_nothing_from_elsewhere(
    uri: str,
) -> None:
    """The served view defines `App` itself and loads nothing but its fonts.

    Args:
        uri: The view's resource.
    """
    html = served(uri)
    assert "const { App } = (() => {" in html
    assert "window.MCPKit" in html
    assert "../mcp-kit/mcp-kit.css" not in html
    assert "../mcp-kit/mcp-kit.js" not in html
    assert "unpkg.com" not in html
    # The only loads are the kit's two font faces.
    fonts = re.findall(r"url\(https://fonts\.gstatic\.com/", html)
    assert len(_LOADED_URL.findall(html)) == len(fonts) == 2
    assert "{{EXT_APPS}}" not in html
    assert not re.search(r"\{\{\s*[A-Z_]+\s*\}\}", html)
    # The view's own source names no web address but ZenML's own (the brand
    # lockup and flavor docs open through the host) and the font origin,
    # sample data included.
    source = html.replace(views._ext_apps(), "")
    assert not re.search(
        r"https?://(?!(?:cloud|docs)\.zenml\.io\b|fonts\.gstatic\.com\b)",
        source,
    )
    if uri == views.MODEL_CONTROL_PLANE_UI_URI:
        assert "cloud.zenml.io" not in source
    assert source.count('<script type="module">') == 1


def test_the_apps_list_names_both_views() -> None:
    """`resource://zenml_server/apps` lists the new views with the old."""
    apps = json.loads(asyncio.run(views.list_apps()))["apps"]
    entries = {app["id"]: app["entry"] for app in apps}
    assert entries["zenml.dag_inspector"] == views.DAG_INSPECTOR_UI_URI
    assert entries["zenml.stack_explorer"] == views.STACK_EXPLORER_UI_URI
    assert (
        entries["zenml.model_control_plane"]
        == views.MODEL_CONTROL_PLANE_UI_URI
    )
    assert len(apps) == 5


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


def _check_calls(
    calls: list[dict[str, Any]], leaks: str, *, project: str | None = None
) -> None:
    """Check the calls a view made in a host that names the workspace late.

    The first call left before the workspace was known and was asked again
    with it; every call carries only arguments its tool takes.

    Args:
        calls: The calls, in the order the view made them.
        leaks: The argument of the opening call that only its own tools take.
        project: Expected project forwarded to project-scoped tools, if any.
    """
    first = calls[0]
    assert first["refused"] and "workspace" not in first["arguments"]
    expected_first = {**first["arguments"], "workspace": "research"}
    if project is not None and first["name"] == "zenml_list_pipeline_runs":
        expected_first["project"] = project
    assert calls[1] == {
        "name": first["name"],
        "arguments": expected_first,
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
        "model": {
            "zenml_mcp_model_control_plane_data",
            "zenml_set_model_version_stage",
        },
    }[leaks]
    assert set(named) <= allowed, named


@needs_node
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
    seen = hosted(
        views.DAG_INSPECTOR_UI_URI,
        {"workspace": "research", "run": RUN},
        probe,
        tmp_path,
    )
    calls = seen["calls"]
    _check_calls(calls, "run")
    asked = {c["name"]: c["arguments"] for c in calls}
    assert asked["zenml_get_pipeline_run"]["run"] == RUN
    assert {"step_run_id": STEP, "workspace": "research"} in [
        c["arguments"] for c in calls if c["name"] == "zenml_get_step_run"
    ]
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
    assert "a|split|train_set|0>s|train" in seen["probed"]["edges"]
    assert "a|split|test_set|0>s|train" not in seen["probed"]["edges"]


@needs_node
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
    seen = hosted(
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


@needs_node
def test_the_model_control_plane_reads_in_the_workspace_it_was_opened_in(
    tmp_path: Path,
) -> None:
    """Opened on a model, the Model Control Plane forwards workspace and loads detail.

    Args:
        tmp_path: Where the served view is written.
    """
    dep_id = "4b1f2c3d-0000-4000-8000-000000000044"
    probe = (
        "await (async () => {"
        f' await openDeployment("{dep_id}");'
        " return { model: state.data.model.name, version: state.data.version.name,"
        " drawer: state.drawer.id, lineage: deploymentCache.get(state.drawer.id).data.lineage.artifact_version.artifact };"
        " })()"
    )
    seen = hosted(
        views.MODEL_CONTROL_PLANE_UI_URI,
        {"workspace": "research", "model": "churn_model"},
        probe,
        tmp_path,
    )
    calls = seen["calls"]
    assert calls[0]["refused"] and "workspace" not in calls[0]["arguments"]
    for call in calls[1:]:
        arguments = dict(call["arguments"])
        assert arguments.pop("workspace") == "research", call
        assert not call["refused"], call
        _spec(call["name"]).arguments.model_validate(arguments)
    assert any(
        c["name"] == "zenml_mcp_model_control_plane_data"
        and c["arguments"].get("model") == "churn_model"
        for c in calls[1:]
    )
    assert any(
        c["name"] == "zenml_mcp_model_control_plane_data"
        and c["arguments"].get("deployment_id") == dep_id
        and "model" not in c["arguments"]
        for c in calls[1:]
    )
    assert not seen["refused"]
    assert seen["probed"] == {
        "model": "churn_model",
        "version": "v12",
        "drawer": dep_id,
        "lineage": "churn_xgb",
    }


@needs_node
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
    seen = hosted(uri, {"workspace": "research"}, "null", tmp_path, "--empty")
    assert seen["appCapabilities"] == {
        "availableDisplayModes": ["inline", "fullscreen"]
    }
    names = [c["name"] for c in seen["calls"]]
    assert len(names) == 3 and len(set(names)) == 1, names
    assert [c["arguments"].get("workspace") for c in seen["calls"]] == [
        None,
        "research",
        "research",
    ]
    assert not seen["refused"]


# A list of `n` items that a server cuts to `cut` an answer, as `fit_page` does.
_CUT_LIST = """
const asked = [];
const cutList = (n, cut, item) => ({ page = 1, size }) => {
  asked.push([page, size]);
  const count = Math.min(size, cut), start = (page - 1) * size;
  const items = Array.from({ length: n }, (_, i) => item(i)).slice(start, start + count);
  const answer = { items, page, total_pages: Math.ceil(n / size), total: n };
  return size > cut && start + count < n
    ? { ...answer, truncated: true, note: "cut", next: { size: cut, page: start / cut + 2 } }
    : answer;
};
"""


@needs_node
def test_the_stack_explorer_follows_a_list_cut_short(tmp_path: Path) -> None:
    """Every page is read, and only then is a component called unused.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _CUT_LIST
        + """
        const read = async (n) => {
          asked.length = 0;
          state.stackId = null;
          answers.zenml_list_stacks = cutList(n, 30, (i) => ({ id: `s${i}`, name: `stack-${i}`, components: {} }));
          await refresh({ hard: true });
          const asks = asked.map((a) => [...a]);
          await openComponent("lonely", "orchestrator", "lonely", "local");
          await showView("components");
          return { asks, stacks: state.stacks.length, truncated: state.stacksTruncated,
            notice: noticeHtml(), pane: componentsPane(), drawer: componentDrawer(state.drawer) };
        };
        answers.zenml_list_stack_components = cutList(45, 20, (i) => ({ id: `c${i}`, name: `c-${i}`, type: "orchestrator" }));
        answers.zenml_list_service_connectors = cutList(45, 20, (i) => ({ id: `k${i}`, name: `k-${i}` }));
        const whole = await read(70);
        const components = cache.components.get("all").data.items.length;
        await showView("connectors");
        const connectors = cache.connectors.get("all").data.items.length;
        return { whole, cut: await read(400), components, connectors };
        """
    )
    seen = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    whole, cut = seen["whole"], seen["cut"]
    assert whole["asks"] == [[1, 100], [2, 30], [3, 30]]
    assert (whole["stacks"], whole["truncated"]) == (70, False)
    assert (seen["components"], seen["connectors"]) == (45, 45)
    assert whole["notice"] == ""
    assert ">unused<" in whole["pane"]
    assert "No stack you can see uses this component" in whole["drawer"]

    assert (cut["stacks"], cut["truncated"]) == (300, True)
    assert "Only the first 300 of 400 are loaded" in cut["notice"]
    assert "Not in loaded stacks" in cut["pane"]
    assert "unused" not in cut["pane"]
    assert "Not in loaded stacks" in cut["drawer"]


@needs_node
def test_the_dag_inspector_follows_a_list_cut_short(tmp_path: Path) -> None:
    """An artifact past the first answer still gets its type and version.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _CUT_LIST
        + """
        const raw = answers.zenml_list_artifact_versions().items[0];
        answers.zenml_list_artifact_versions = cutList(45, 20, (i) =>
          i === 44 ? raw : { id: `x${i}`, artifact: `x${i}`, type: "ModelArtifact", producer_step_run_id: "x" });
        await refresh({ hard: true });
        await loadRunArtifacts(state.run.id);
        const node = state.graph.nodes.find((n) => n.name === "raw");
        return { asked, type: node.type, version: node.versionId };
        """
    )
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["asked"] == [[1, 200], [2, 20], [3, 20]]
    assert seen["type"] == "DataArtifact"
    assert seen["version"] == ARTIFACT


# Loads a run of `steps` whose step details are `details`, by step run ID.
_LOAD_RUN = """
const load = async (steps, details, versions = []) => {
  answers.zenml_get_pipeline_run = ({ run }) => ({ id: run, name: "r", status: "completed", steps });
  answers.zenml_get_step_run = ({ step_run_id }) => {
    if (!details[step_run_id]) throw new Error("no details");
    return { id: step_run_id, inputs: {}, outputs: {}, ...details[step_run_id] };
  };
  answers.zenml_list_artifact_versions = () => ({ items: versions, page: 1, total_pages: 1, total: versions.length });
  await refresh({ hard: true });
  const before = edges();
  await loadDetails(stepsToRead(), loadSeq);
  await Promise.all([...cache.details.values(), ...cache.runArtifacts.values()].map((e) => e.promise));
  await new Promise((resolve) => setTimeout(resolve, 5));
  return before;
};
const edges = () => state.graph.edges.map((e) => `${e.from}>${e.to}`);
const step = (name, status, upstream_steps, output_artifacts) => ({ name, step_run_id: `id-${name}`, status, upstream_steps, output_artifacts });
const ref = (id, artifact) => ({ artifact_version_id: id, artifact, version: "1", type: "ModelArtifact" });
"""


@needs_node
def test_an_ordering_only_step_is_linked_to_the_step_not_its_artifact(
    tmp_path: Path,
) -> None:
    """A step that only runs `after=` another does not read its one output.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _LOAD_RUN
        + """
        const names = Array.from({ length: 20 }, (_, i) => `after${i}`);
        await load(
          [step("train", "completed", [], ["model"]), step("use", "completed", ["train"], []),
           ...names.map((n) => step(n, "completed", ["train"], []))],
          { "id-use": { inputs: { model: [ref("v1", "model")] } }, ...Object.fromEntries(names.map((n) => [`id-${n}`, {}])) },
          [{ id: "v1", artifact: "model", type: "ModelArtifact", producer_step_run_id: "id-train" }],
        );
        return edges();
        """
    )
    edges = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert sorted(edges) == sorted(
        [
            "s|train>a|train|model|0",
            "a|train|model|0>s|use",
            *(f"s|train>s|after{i}" for i in range(20)),
        ]
    )


@needs_node
def test_outputs_of_one_name_are_separate_nodes(tmp_path: Path) -> None:
    """Each `checkpoint` a step saved is drawn, and opens its own version.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _LOAD_RUN
        + """
        await load(
          [step("train", "completed", [], ["checkpoint", "checkpoint", "checkpoint"]), step("use", "completed", ["train"], [])],
          { "id-use": { inputs: { model: [ref("v2", "checkpoint")] } } },
          ["v3", "v2", "v1"].map((id) => ({ id, artifact: "checkpoint", type: "ModelArtifact", producer_step_run_id: "id-train" })),
        );
        const nodes = state.graph.nodes.filter((n) => n.kind === "artifact");
        await openDagArtifact(nodes[2]);
        return { ids: nodes.map((n) => n.id), versions: nodes.map((n) => n.versionId), opened: state.drawer.id,
          spots: nodes.map((n) => `${n.x},${n.y}`), html: nodes.map(artifactPill).join(""), edges: edges() };
        """
    )
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["ids"] == [f"a|train|checkpoint|{i}" for i in range(3)]
    assert seen["versions"] == ["v1", "v2", "v3"]
    assert seen["opened"] == "v3"
    assert len(set(seen["spots"])) == 3
    assert "NaN" not in seen["html"] and "undefined" not in seen["html"]
    reads = [edge for edge in seen["edges"] if edge.endswith("s|use")]
    assert reads == ["a|train|checkpoint|1>s|use"]


@needs_node
def test_a_cached_step_keeps_its_artifacts(tmp_path: Path) -> None:
    """The versions a cached step reuses name the step that first made them.

    They are found by name, and from the step's details where it has any.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _LOAD_RUN
        + """
        const steps = [step("a", "cached", [], ["model"]), step("b", "cached", [], ["data"]), step("use", "completed", ["a", "b"], [])];
        const use = { inputs: { model: [ref("v1", "p::a::model")] } };
        const listed = [{ id: "v1", artifact: "p::a::model", type: "ModelArtifact", producer_step_run_id: "older" }];
        const found = () => state.graph.nodes.filter((n) => n.kind === "artifact").map((n) => [n.versionId, n.type]);
        await load(steps, { "id-use": use }, listed);
        const byName = found();
        await load(steps, { "id-use": use, "id-b": { outputs: { data: [ref("v2", "shared")] } } }, listed);
        return { byName, byDetail: found(), edges: edges() };
        """
    )
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["byName"] == [["v1", "ModelArtifact"], [None, None]]
    assert seen["byDetail"] == [
        ["v1", "ModelArtifact"],
        ["v2", "ModelArtifact"],
    ]
    assert "a|a|model|0>s|use" in seen["edges"]
    assert "s|b>s|use" in seen["edges"]


@needs_node
def test_a_failed_live_update_keeps_the_dag_and_tries_again(
    tmp_path: Path,
) -> None:
    """A live run's poll that fails warns, and the next one is still due.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const run = { ...answers.zenml_get_pipeline_run(), status: "running" };
        answers.zenml_get_pipeline_run = () => run;
        await refresh({ hard: true });
        const list = answers.zenml_list_artifact_versions;
        let listings = 0;
        answers.zenml_list_artifact_versions = () => { listings += 1; return list(); };
        answers.zenml_get_pipeline_run = () => { throw new Error("gateway down"); };
        const timer = pollTimer;
        await pollRun(state.run, loadSeq);
        renderStage();
        const failed = { warning: state.pollError?.message, fatal: state.runError, again: pollTimer !== timer,
          covered: !$("overlay").hidden, steps: state.graph.nodes.length };
        answers.zenml_get_pipeline_run = () => run;
        await pollRun(state.run, loadSeq);
        return { failed, warning: state.pollError, listings };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["failed"] == {
        "warning": "gateway down",
        "fatal": None,
        "again": True,
        "covered": False,
        "steps": 6,
    }
    assert seen["warning"] is None
    assert seen["listings"] == 1


@needs_node
def test_the_run_picker_says_when_the_runs_could_not_be_listed(
    tmp_path: Path,
) -> None:
    """A failed list is not an empty project, and picking a run ends no load.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const loading = refresh();
        await pickRun("another-run");
        await loading;
        const settled = !state.runsLoading && state.runs.length === 1;
        state.runs = [];
        answers.zenml_list_pipeline_runs = () => { throw new Error("gateway down"); };
        await refresh();
        return { settled, items: pickerItems() };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["settled"]
    assert "gateway down" in seen["items"]
    assert "No pipeline runs" not in seen["items"]


@needs_node
def test_an_artifact_is_shown_when_its_preview_fails(tmp_path: Path) -> None:
    """The artifact is read again without the preview that failed.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const asked = [];
        answers.zenml_get_artifact_version = ({ artifact_version_id, include_visualization }) => {
          asked.push(include_visualization);
          if (include_visualization) throw new Error("store unreachable");
          return { id: artifact_version_id, artifact: "raw", uri: "s3://bucket/raw", metadata: { rows: 7 }, visualization_types: ["html"] };
        };
        await openArtifactVersion("v1");
        return { asked, drawer: artifactDrawer(state.drawer) };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["asked"] == [True, False]
    assert "preview was unavailable: store unreachable" in seen["drawer"]
    assert "s3://bucket/raw" in seen["drawer"]
    assert "rows" in seen["drawer"]
    assert "err-box" not in seen["drawer"]


@needs_node
def test_a_slow_artifact_lookup_leaves_the_next_run_drawer_alone(
    tmp_path: Path,
) -> None:
    """An artifact lookup that answers after another run opened is dropped.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const settle = () => new Promise((resolve) => setTimeout(resolve, 20));
        const pill = () => state.graph.nodes.find((n) => n.kind === "artifact" && n.name === "raw");
        const run = answers.zenml_get_pipeline_run;
        answers.zenml_get_pipeline_run = (args) => ({ ...run(args), id: args.run });
        const step = answers.zenml_get_step_run;
        answers.zenml_get_step_run = (args) => ({ ...step(args), outputs: {} });
        cache.details.clear();
        cache.runArtifacts.clear();
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        const original = callTool;
        const first = state.run.id;
        callTool = async (name, args) => {
          if (name === "zenml_list_artifact_versions" && args.run === first) await gate;
          return original(name, args);
        };
        const slow = openDagArtifact(pill());
        await settle();
        await pickRun("run-b");
        await settle();
        await openDagArtifact(pill());
        await settle();
        const shown = state.drawer;
        release();
        await slow;
        await settle();
        return { run: state.run.id, kept: state.drawer === shown, id: shown.id, error: String(state.drawer.error ?? "") };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["run"] == "run-b"
    assert seen["id"] == ARTIFACT
    assert seen == {**seen, "kept": True, "error": ""}


@needs_node
@pytest.mark.parametrize(
    ("view", "body"),
    [
        (
            "zenml_open_dag_inspector",
            "return [val(fmtTime(null)), val(fmtDur(null)), val(shortId(null)), val(fmtDur(3))];",
        ),
        (
            "zenml_open_stack_explorer",
            "return [val(fmtDate(null)), val(shortId(null)), val(shortId('abc'))];",
        ),
    ],
)
def test_a_missing_value_is_a_faint_dash(
    view: str, body: str, tmp_path: Path
) -> None:
    """A value a view cannot show is a faint dash; a known value is plain text.

    Args:
        view: The tool that opens the view.
        body: The JavaScript that formats a few values.
        tmp_path: Where the served view is written.
    """
    seen = probed(view, {}, body, tmp_path)
    dash = '<span class="mcp-missing">—</span>'
    assert seen[:-1] == [dash] * (len(seen) - 1)
    assert seen[-1] in {"3.0s", "abc"}


@needs_node
def test_fit_shows_a_long_chain_whole_and_zoom_out_stops_there(
    tmp_path: Path,
) -> None:
    """A graph taller than 25% fits shrinks below 25%, and zooming out stops at the fit.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        state.graph = { ...state.graph, height: 2492 };
        fitView();
        const fit = view.k;
        zoomBy(0.5);
        const { H } = canvasSize();
        return { fits: state.graph.height * fit <= H - 86 + 0.5, fit, after: view.k };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["fits"] is True
    assert seen["fit"] < 0.25
    assert seen["after"] == seen["fit"]


@needs_node
def test_only_the_newest_overlapping_poll_writes_the_cache(
    tmp_path: Path,
) -> None:
    """An older live poll that answers last does not replace the newer answer.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const map = new Map();
        await loadOnce(map, "k", async () => "first");
        const answers = [];
        const later = (value) => new Promise((resolve) => answers.push(() => resolve(value)));
        expire(map, "k");
        const old = loadOnce(map, "k", () => later("old"));
        expire(map, "k");
        const fresh = loadOnce(map, "k", () => later("new"));
        answers[1]();
        await fresh;
        answers[0]();
        await old;
        return map.get("k").data;
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen == "new"


@needs_node
def test_a_run_status_has_its_own_mark_and_name(tmp_path: Path) -> None:
    """Stopped, skipped and unknown runs are not drawn as cached; each is named.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const of = (s) => [statusMarkOf(s), statusLabel(s)];
        return [of("cancelled"), of("stopped"), of("skipped"), of("weird_state"), of(null), of("completed")];
    """
    seen = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert seen == [
        ["stopped", "Cancelled"],
        ["stopped", "Stopped"],
        ["skipped", "Skipped"],
        ["unknown", "Weird state"],
        ["unknown", "Unknown status"],
        ["completed", "Completed"],
    ]


@needs_node
def test_the_yaml_skeleton_keeps_a_space_after_a_long_key(
    tmp_path: Path,
) -> None:
    """Copied YAML has `key: value` for any key length and parses.

    Args:
        tmp_path: Where the served view is written.
    """
    long_key = "a_very_long_configuration_field_name_beyond_the_column"
    body = f"""
        return yamlLines([
          {{ name: "{long_key}", type: "int", default: 3 }},
          {{ name: "short", type: "str", default: "x" }},
          {{ name: "token", type: "str", sensitive: true, required: true }},
        ]).map((l) => `${{l.key}}${{l.value}}${{l.comment}}`).join("\\n");
    """
    text = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert f"{long_key}: 3" in text
    yaml = pytest.importorskip("yaml")
    assert yaml.safe_load(text) == {
        long_key: 3,
        "short": "x",
        "token": "<secret>",
    }


@needs_node
def test_a_step_has_one_duration_and_short_offsets_read_in_ms(
    tmp_path: Path,
) -> None:
    """A step's node and Overview agree, from its own times; sub-second offsets are in ms.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const step = stepByName("load");
        step.duration_seconds = 0.2;
        cache.details.set(step.step_run_id, { status: "ok", promise: Promise.resolve(), data: {
          id: step.step_run_id, start_time: "2026-12-01T10:00:00.000", end_time: "2026-12-01T10:00:00.056", duration_seconds: 0.1,
        } });
        return {
          duration: fmtDur(stepDuration(step)),
          overview: stepBody({ kind: "step", step: "load", tab: "overview" }, step).includes(">56ms<"),
          offsets: [fmtOffset(0), fmtOffset(0.2), fmtOffset(75)],
        };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen == {
        "duration": "56ms",
        "overview": True,
        "offsets": ["0s", "200ms", "1m 15s"],
    }


@needs_node
def test_a_listed_run_without_a_duration_gets_one_from_its_times(
    tmp_path: Path,
) -> None:
    """The Recent runs duration comes from a run's start and end when no figure is given.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const stack = { id: "s-times" };
        const runs = [{ id: "r1", name: "timed", status: "completed", start_time: "2026-12-01T10:00:00", end_time: "2026-12-01T10:01:30" }];
        cache.runs.set(stack.id, { status: "ok", promise: Promise.resolve(runs), data: runs });
        return {
          shown: recentRuns(stack).includes(">1m 30s<"),
          seconds: [runSeconds(runs[0]), runSeconds({ duration_seconds: 12 }), runSeconds({ start_time: "2026-12-01T10:00:00" })],
        };
    """
    seen = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert seen == {"shown": True, "seconds": [90, 12, None]}


@needs_node
def test_the_log_count_matches_the_lines_shown(tmp_path: Path) -> None:
    """A step with no logs has 0 lines, not 1, and one line is singular.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        return { empty: logCount("", ""), none: logCount(null, ""), one: logCount("INFO start", ""),
          trailing: logCount("a\\nb\\n", ""), filtered: logCount("INFO a\\nERROR b", "error"),
          shown: logLinesHtml("", "") };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["empty"] == "0 lines"
    assert seen["none"] == "0 lines"
    assert seen["one"] == "1 line"
    assert seen["trailing"] == "2 lines"
    assert seen["filtered"] == "1 of 2"
    assert seen["shown"] == ""


@needs_node
def test_a_failed_refresh_keeps_the_stacks_and_says_so(
    tmp_path: Path,
) -> None:
    """A refresh that fails leaves what was read, under a visible error.

    Args:
        tmp_path: Where the served view is written.
    """
    body = f"""
        await openComponent("{COMPONENT}");
        await showView("components");
        answers.zenml_list_stacks = () => {{ throw new Error("gateway down"); }};
        await refresh({{ hard: true }});
        return {{ notice: noticeHtml(), hidden: $("notice").hidden, pane: componentsPane(),
          drawer: componentDrawer(state.drawer), runs: recentRuns(selectedStack()) }};
    """
    seen = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert "gateway down" in seen["notice"] and seen["hidden"] is False
    for part in ("pane", "drawer", "runs"):
        assert "loading-row" not in seen[part], part
    assert "s3-store" in seen["pane"]


@needs_node
def test_a_stack_whose_name_reads_as_an_option_is_set_by_id(
    tmp_path: Path,
) -> None:
    """`zenml stack set` is never given a name that starts with a hyphen.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const commands = [];
        for (const name of ["--help", "prod"]) {
          selectedStack().name = name;
          commands.push(/zenml stack set [^<]*/.exec(stackDetail())[0]);
        }
        return commands;
    """
    commands = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert commands == [f"zenml stack set {STACK}", "zenml stack set prod"]


@needs_node
def test_an_unreadable_connector_is_not_called_absent(tmp_path: Path) -> None:
    """That no connector is linked is said only when the component was read.

    Args:
        tmp_path: Where the served view is written.
    """
    body = f"""
        const item = {{ id: "{COMPONENT}", body: {{}}, metadata: {{}} }};
        const shown = [];
        for (const answer of [
          () => {{ throw new Error("gateway down"); }},
          () => ({{ item: {{ ...item, metadata: {{ connector: {{ id: "c", permission_denied: true }} }} }} }}),
          () => ({{ item }}),
        ]) {{
          cache.resource.clear();
          answers.zenml_get_resource = answer;
          await openComponent("{COMPONENT}");
          shown.push(componentDrawer(state.drawer));
        }}
        return shown;
    """
    shown = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert "load this component." in shown[0]
    assert "details could not be read" in shown[1]
    for drawer in shown[:2]:
        assert "authenticates on its own" not in drawer
    assert "authenticates on its own" in shown[2]


@needs_node
def test_the_stack_menu_lists_searches_and_opens_stacks(
    tmp_path: Path,
) -> None:
    """The stack menu lists every stack, the search filters it, a pick opens one.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const stack = selectedStack();
        state.stacks = [stack, { ...stack, id: "two", name: "staging" }];
        const all = stackOptions();
        onInput({ target: { id: "q", value: "stag" } });
        const found = stackOptions();
        onInput({ target: { id: "q", value: "nothing" } });
        const none = stackOptions();
        await selectStack("two");
        return { all, found, none, picked: state.stackId, after: stackOptions() };
    """
    seen = probed("zenml_open_stack_explorer", {}, body, tmp_path)
    assert seen["all"].count('role="option"') == 2
    assert f'data-id="{STACK}" aria-selected="true"' in seen["all"]
    assert seen["found"].count('role="option"') == 1
    assert STACK not in seen["found"]
    assert "No stack matches that search." in seen["none"]
    assert seen["picked"] == "two"
    assert 'data-id="two" aria-selected="true"' in seen["after"]


@needs_node
@pytest.mark.parametrize("view", sorted(VIEWS))
def test_copying_twice_gives_the_button_its_label_back(
    view: str, tmp_path: Path
) -> None:
    """A second click while "Copied" shows does not make it stay.

    Args:
        view: The tool that opens the view.
        tmp_path: Where the served view is written.
    """
    body = """
        const button = { innerHTML: "Copy", dataset: {}, classList: { add() {}, remove() {}, contains: () => false } };
        await copyText("x", button);
        await copyText("x", button);
        const during = button.innerHTML;
        await new Promise((resolve) => setTimeout(resolve, 1700));
        return { during, after: button.innerHTML };
    """
    seen = probed(view, {}, body, tmp_path)
    assert seen["during"].endswith("Copied")
    assert seen["after"] == "Copy"


@needs_node
def test_both_views_forward_project_only_to_project_scoped_tools(
    tmp_path: Path,
) -> None:
    """Opening either view with `project` scopes project tools without breaking strict schemas.

    Args:
        tmp_path: Where the served view is written.
    """
    dag_probe = (
        "await (async () => {"
        ' await selectStep("train");'
        ' await openDagArtifact(state.graph.nodes.find((n) => n.name === "raw"));'
        " return true; })()"
    )
    dag_seen = hosted(
        views.DAG_INSPECTOR_UI_URI,
        {"workspace": "research", "run": RUN, "project": "ml-proj"},
        dag_probe,
        tmp_path,
    )
    _check_calls(dag_seen["calls"], "run", project="ml-proj")
    dag_with_project = {
        c["name"]
        for c in dag_seen["calls"][1:]
        if c["arguments"].get("project") == "ml-proj"
    }
    assert dag_with_project == {
        "zenml_list_pipeline_runs",
        "zenml_get_pipeline_run",
        "zenml_list_artifact_versions",
    }

    stack_probe = (
        "await (async () => {"
        ' await showView("components"); await showView("connectors");'
        f' await openComponent("{COMPONENT}");'
        " return true; })()"
    )
    stack_seen = hosted(
        views.STACK_EXPLORER_UI_URI,
        {"workspace": "research", "stack": "prod", "project": "ml-proj"},
        stack_probe,
        tmp_path,
    )
    _check_calls(stack_seen["calls"], "stack", project="ml-proj")
    stack_with_project = {
        c["name"]
        for c in stack_seen["calls"][1:]
        if c["arguments"].get("project") == "ml-proj"
    }
    assert stack_with_project == {"zenml_list_pipeline_runs"}


@needs_node
def test_the_dag_run_picker_reports_truncation_and_loads_more_pages(
    tmp_path: Path,
) -> None:
    """When more than 50 runs exist, the picker says how many are loaded and loads more.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const asked = [];
        answers.zenml_list_pipeline_runs = ({ page = 1, size = 50 }) => {
          asked.push([page, size]);
          const start = (page - 1) * size;
          const items = Array.from({ length: size }, (_, i) => ({
            id: `run-${start + i + 1}`, name: `train-${start + i + 1}`,
            status: "completed", pipeline: { name: "p" }, stack: { name: "s" },
          }));
          return { items, page, total_pages: 4, total: 200 };
        };
        await refresh({ hard: true });
        state.pickerOpen = true;
        state.pickerQuery = "train-51";
        const beforeEmpty = pickerItems();
        const beforeFoot = pickerFooter();
        await loadMoreRuns();
        const afterFound = filteredRuns().map((r) => r.name);
        const afterFoot = pickerFooter();
        return { asked, beforeEmpty, beforeFoot, afterFound, afterFoot };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["asked"] == [[1, 50], [2, 50]]
    assert "No match in the 50 loaded runs (200 total)." in seen["beforeEmpty"]
    assert "Loaded 50 of 200 newest runs" in seen["beforeFoot"]
    assert "Load more" in seen["beforeFoot"]
    assert seen["afterFound"] == ["train-51"]
    assert "Loaded 100 of 200 newest runs" in seen["afterFoot"]


@needs_node
def test_large_runs_read_all_consumers_and_mark_unread_edges_lazy(
    tmp_path: Path,
) -> None:
    """More than 40 consumers all load; unread edges are marked lazy until confirmed.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const consumers = Array.from({ length: 45 }, (_, i) => ({
          name: `eval_${i}`, step_run_id: `step-eval-${i}`, status: "completed",
          upstream_steps: ["split"], output_artifacts: [],
        }));
        const bigRun = {
          id: "run-big", name: "big-run", status: "completed",
          steps: [
            { name: "split", step_run_id: "step-split", status: "completed",
              upstream_steps: [], output_artifacts: ["test_set", "train_set"] },
            ...consumers,
          ],
        };
        answers.zenml_get_pipeline_run = () => bigRun;
        answers.zenml_list_artifact_versions = () => ({
          items: [
            { id: "av-train", artifact: "train_set", type: "DataArtifact", producer_step_run_id: "step-split" },
            { id: "av-test", artifact: "test_set", type: "DataArtifact", producer_step_run_id: "step-split" },
          ],
          page: 1, total_pages: 1, total: 2,
        });
        answers.zenml_get_step_run = ({ step_run_id }) => ({
          id: step_run_id, name: step_run_id, status: "completed",
          inputs: { data: [{ artifact_version_id: "av-train", artifact: "train_set", type: "DataArtifact" }] },
          outputs: {},
        });
        clearCaches();
        state.run = bigRun;
        state.runId = bigRun.id;
        const beforeGraph = buildGraph(bigRun);
        const beforeLazy = beforeGraph.edges.filter((e) => e.to === "s|eval_44").map((e) => [e.from, Boolean(e.lazy)]);
        const toRead = stepsToRead();
        await loadDetails(toRead, loadSeq);
        const afterGraph = buildGraph(bigRun);
        const afterLast = afterGraph.edges.filter((e) => e.to === "s|eval_44").map((e) => [e.from, Boolean(e.lazy)]);
        return { beforeLazy, readCount: toRead.length, afterLast };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["readCount"] == 45
    assert set(map(tuple, seen["beforeLazy"])) == {
        ("a|split|test_set|0", True),
        ("a|split|train_set|0", True),
    }
    assert seen["afterLast"] == [["a|split|train_set|0", False]]


@needs_node
def test_html_artifact_preview_notes_that_scripts_are_off(
    tmp_path: Path,
) -> None:
    """Sandboxed HTML artifact previews tell the user that interactive reports need the dashboard.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        return visualization({
          visualization_types: ["html"],
          visualization: { type: "html", value: "<div id='root'></div><script>run()</script>" },
        });
    """
    html = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert 'sandbox=""' in html
    assert "Scripts are turned off in this preview" in html
    assert "ZenML dashboard" in html


@needs_node
def test_late_project_input_replaces_an_already_loaded_default_project_run(
    tmp_path: Path,
) -> None:
    """When `project` arrives after an unscoped load succeeded, the new project's run loads.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const byProject = {
          default: { id: "run-a", name: "proj-a-run", status: "completed", steps: [] },
          "proj-b": { id: "run-b", name: "proj-b-run", status: "completed", steps: [] },
        };
        answers.zenml_list_pipeline_runs = ({ project }) => {
          const run = byProject[project ?? "default"];
          return { items: [run], page: 1, total_pages: 1, total: 1 };
        };
        answers.zenml_get_pipeline_run = ({ run }) =>
          Object.values(byProject).find((r) => r.id === run || r.name === run);
        state.userPicked = false;
        state.runId = null;
        state.run = null;
        openedIn = { workspace: "research" };
        await refresh({ hard: true });
        const before = state.run?.id;
        hostNotify("ui/notifications/tool-input", { arguments: { workspace: "research", project: "proj-b" } });
        await new Promise((resolve) => setTimeout(resolve, 10));
        await refresh();
        return { before, after: state.run?.id, runs: state.runs.map((r) => r.id) };
    """
    seen = probed("zenml_open_dag_inspector", {}, body, tmp_path)
    assert seen == {
        "before": "run-a",
        "after": "run-b",
        "runs": ["run-b"],
    }


@needs_node
def test_load_more_skips_duplicate_pages_and_waits_for_refresh(
    tmp_path: Path,
) -> None:
    """Duplicate-only pages advance to the next page, and refresh invalidates stale pages.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const pages = {
          1: [{ id: "r1", name: "run-1", status: "completed" }],
          2: [{ id: "r1", name: "run-1", status: "completed" }],
          3: [{ id: "r2", name: "run-2", status: "completed" }],
        };
        const asked = [];
        answers.zenml_list_pipeline_runs = ({ page = 1 }) => {
          asked.push(page);
          return { items: pages[page] ?? [], page, total_pages: 3, total: 3 };
        };
        await refresh({ hard: true });
        await loadMoreRuns();
        const afterDup = { ids: state.runs.map((r) => r.id), asked: [...asked] };

        // While a refresh is in flight, loadMoreRuns must not issue a stale page call.
        asked.length = 0;
        let finishRefresh;
        answers.zenml_list_pipeline_runs = ({ page = 1 }) => new Promise((resolve) => {
          asked.push(page);
          if (page === 1) finishRefresh = () => resolve({ items: pages[1], page: 1, total_pages: 3, total: 3 });
          else resolve({ items: pages[page], page, total_pages: 3, total: 3 });
        });
        const pending = refresh();
        const nextDuringRefresh = state.runsNext;
        await loadMoreRuns();
        finishRefresh();
        await pending;
        return { afterDup, nextDuringRefresh, duringRefreshAsked: asked };
    """
    seen = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert seen["afterDup"] == {"ids": ["r1", "r2"], "asked": [1, 2, 3]}
    assert seen["nextDuringRefresh"] is None
    assert seen["duringRefreshAsked"] == [1]


@needs_node
def test_a_newer_detail_queue_stops_the_older_queue_after_its_current_batch(
    tmp_path: Path,
) -> None:
    """Starting a newer `loadDetails` run cancels remaining batches of an older one.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const make = (n) => ({
          name: `s_${n}`, step_run_id: `id-${n}`, status: "running",
          upstream_steps: [], output_artifacts: [],
        });
        const firstList = Array.from({ length: 8 }, (_, i) => make(i));
        const secondList = Array.from({ length: 4 }, (_, i) => make(8 + i));
        const fetched = [];
        answers.zenml_get_step_run = ({ step_run_id }) => new Promise((resolve) => {
          fetched.push(step_run_id);
          setTimeout(() => {
            resolve({ id: step_run_id, name: step_run_id, status: "running", inputs: {}, outputs: {} });
          }, 15);
        });
        clearCaches();
        const first = loadDetails(firstList, loadSeq);
        const second = loadDetails(secondList, loadSeq);
        await Promise.all([first, second]);
        return fetched.sort();
    """
    fetched = probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
    assert fetched == [
        "id-0",
        "id-1",
        "id-10",
        "id-11",
        "id-2",
        "id-3",
        "id-8",
        "id-9",
    ]


def test_pyproject_wheel_includes_runtime_mcp_kit_assets() -> None:
    """`pyproject.toml` must not exclude `mcp-kit.css` or `mcp-kit.js` from the wheel."""
    import fnmatch

    try:
        import tomllib
    except ModuleNotFoundError:
        tomllib = pytest.importorskip("tomli")

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[3] / "pyproject.toml").read_text(
            "utf-8"
        )
    )
    excludes = pyproject["tool"]["uv"]["build-backend"]["wheel-exclude"]
    for asset in (
        "zenml_mcp/ui/mcp-kit/mcp-kit.css",
        "zenml_mcp/ui/mcp-kit/mcp-kit.js",
    ):
        assert not any(fnmatch.fnmatch(asset, pat) for pat in excludes), (
            f"{asset} is excluded by wheel-exclude: {excludes}"
        )
