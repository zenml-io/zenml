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
    html = _served(uri)
    assert "const { App } = (() => {" in html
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
    dag_result = asyncio.run(
        views.zenml_open_dag_inspector(None, run="train-1")
    )  # type: ignore[arg-type]
    dag = dag_result.content[0].text
    for tool in (
        "zenml_get_pipeline_run",
        "zenml_get_step_run",
        "zenml_get_step_logs",
        "zenml_get_step_code",
        "zenml_get_artifact_version",
    ):
        assert tool in dag
    assert "'train-1'" in dag
    assert dag_result.structured_content is not None
    assert dag_result.structured_content["context"]["brand_url"] is None
    stack_result = asyncio.run(views.zenml_open_stack_explorer(None))  # type: ignore[arg-type]
    stack = stack_result.content[0].text
    for tool in (
        "zenml_list_stacks",
        "zenml_get_stack",
        "zenml_list_stack_components",
        "zenml_list_service_connectors",
        "zenml_list_flavors",
    ):
        assert tool in stack
    assert stack_result.structured_content is not None
    assert stack_result.structured_content["context"]["brand_url"] is None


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


def _probed(view: str, opened: dict[str, Any], body: str, folder: Path) -> Any:
    """What `body`, the body of an async function run in a view, returns.

    Args:
        view: The tool that opens the view.
        opened: The tool's arguments, besides the workspace.
        body: The JavaScript to run once the view has loaded.
        folder: Where the served view is written.

    Returns:
        The value the body returned.
    """
    probe = f"await (async () => {{ {body} }})()"
    opened = {"workspace": "research", **opened}
    return _hosted(VIEWS[view], opened, probe, folder)["probed"]


needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="needs Node.js"
)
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
    seen = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    edges = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed(view, {}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    text = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    seen = _probed("zenml_open_dag_inspector", {"run": RUN}, body, tmp_path)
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
    seen = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    commands = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    shown = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    seen = _probed("zenml_open_stack_explorer", {}, body, tmp_path)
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
    seen = _probed(view, {}, body, tmp_path)
    assert seen["during"].endswith("Copied")
    assert seen["after"] == "Copy"


def test_standalone_build_server_advertises_apps_and_gates_consistently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone server advertises Apps and keeps tools, views, and apps aligned."""
    from dataclasses import replace

    from mcp.server.apps import Apps

    from zenml_mcp import server as mcp_server
    from zenml_mcp.call import ZenMLCall
    from zenml_mcp.capabilities import (
        CapabilityRequirement,
        ServerCapabilities,
    )
    from zenml_mcp.client import BearerToken, ZenMLRestClient

    async def run() -> None:
        transport = httpx.MockTransport(_unreachable)
        async with httpx.AsyncClient(transport=transport) as http:
            client = ZenMLRestClient(
                "http://localhost:8237",
                BearerToken("token"),
                http=http,
                cache_key="local",
            )
            oss_caps = ServerCapabilities.from_server_info(
                {
                    "deployment_type": "other",
                    "version": "0.100.0",
                    "server_url": "http://localhost:8237",
                }
            )
            pro_caps = ServerCapabilities.from_server_info(
                {
                    "deployment_type": "cloud",
                    "version": "0.100.0",
                    "dashboard_url": "https://cloud.zenml.io/workspaces/ws-1",
                    "pro_dashboard_url": "https://cloud.zenml.io",
                    "enabled_features": ["model_lineage"],
                }
            )

            # Under Option 1 (capability-true gating), all 4 current apps show on OSS.
            oss_srv = mcp_server.build_server(
                ZenMLCall(client, read_only=False), capabilities=oss_caps
            )
            assert any(isinstance(ext, Apps) for ext in oss_srv._extensions)

            # Legacy initialize middleware restores Apps extension.
            class _Ctx:
                method = "initialize"

            async def _next(_ctx: Any) -> dict[str, Any]:
                return {"capabilities": {}}

            init_res = await mcp_server._advertise_apps_on_initialize(
                _Ctx(),
                _next,  # type: ignore[arg-type]
            )
            assert Apps.identifier in init_res["capabilities"]["extensions"]

            oss_tools = {t.name for t in await oss_srv.list_tools()}
            oss_resources = {
                str(r.uri) for r in await oss_srv.list_resources()
            }
            oss_apps = json.loads(
                (await oss_srv.read_resource("resource://zenml_server/apps"))[
                    0
                ].content
            )["apps"]
            assert "zenml_open_dag_inspector" in oss_tools
            assert views.DAG_INSPECTOR_UI_URI in oss_resources
            assert len(oss_apps) == 4

            # Opener result on OSS carries context with brand_url=None.
            dag_res = await views.zenml_open_dag_inspector(
                ZenMLCall(client, capabilities=oss_caps)
            )
            assert dag_res.structured_content == {
                "context": {
                    "is_pro": False,
                    "server_version": "0.100.0",
                    "features": [],
                    "access_level": "full",
                    "can_write": True,
                    "hosted": False,
                    "multi_workspace": False,
                    "dashboard_url": "http://localhost:8237",
                    "brand_url": None,
                }
            }

            # Opener result on Pro carries pro brand_url and features.
            pro_res = await views.zenml_open_dag_inspector(
                ZenMLCall(client, read_only=True, capabilities=pro_caps)
            )
            assert pro_res.structured_content == {
                "context": {
                    "is_pro": True,
                    "server_version": "0.100.0",
                    "features": ["model_lineage"],
                    "access_level": "read",
                    "can_write": False,
                    "hosted": False,
                    "multi_workspace": False,
                    "dashboard_url": "https://cloud.zenml.io/workspaces/ws-1",
                    "brand_url": "https://cloud.zenml.io",
                }
            }

            # When an app requires a Pro feature, tools/list, resources/list, and
            # resource://zenml_server/apps all gate it together using one predicate.
            req = CapabilityRequirement(
                pro_only=True,
                required_features=frozenset({"model_lineage"}),
                min_version="0.100.0",
            )
            patched_tools = tuple(
                replace(s, capability=req)
                if s.name == "zenml_open_dag_inspector"
                else s
                for s in mcp_server.TOOL_SPECS
            )
            patched_contents = tuple(
                replace(c, capability=req)
                if c.name == views.DAG_INSPECTOR_UI_URI
                else c
                for c in mcp_server.CONTENT_SPECS
            )
            patched_apps = tuple(
                replace(a, capability=req)
                if a.uri == views.DAG_INSPECTOR_UI_URI
                else a
                for a in views._APPS
            )
            monkeypatch.setattr(mcp_server, "TOOL_SPECS", patched_tools)
            monkeypatch.setattr(mcp_server, "CONTENT_SPECS", patched_contents)
            monkeypatch.setattr(views, "_APPS", patched_apps)

            gated_oss = mcp_server.build_server(
                ZenMLCall(client), capabilities=oss_caps
            )
            assert "zenml_open_dag_inspector" not in {
                t.name for t in await gated_oss.list_tools()
            }
            assert views.DAG_INSPECTOR_UI_URI not in {
                str(r.uri) for r in await gated_oss.list_resources()
            }
            oss_app_uris = {
                a["entry"]
                for a in json.loads(
                    (
                        await gated_oss.read_resource(
                            "resource://zenml_server/apps"
                        )
                    )[0].content
                )["apps"]
            }
            assert views.DAG_INSPECTOR_UI_URI not in oss_app_uris

            # Old Pro version is gated out too.
            old_pro = replace(pro_caps, server_version="0.99.0")
            gated_old = mcp_server.build_server(
                ZenMLCall(client), capabilities=old_pro
            )
            assert "zenml_open_dag_inspector" not in {
                t.name for t in await gated_old.list_tools()
            }

            # Matching Pro server exposes tool, ui:// resource, and apps entry.
            gated_pro = mcp_server.build_server(
                ZenMLCall(client), capabilities=pro_caps
            )
            assert "zenml_open_dag_inspector" in {
                t.name for t in await gated_pro.list_tools()
            }
            assert views.DAG_INSPECTOR_UI_URI in {
                str(r.uri) for r in await gated_pro.list_resources()
            }
            pro_app_uris = {
                a["entry"]
                for a in json.loads(
                    (
                        await gated_pro.read_resource(
                            "resource://zenml_server/apps"
                        )
                    )[0].content
                )["apps"]
            }
            assert views.DAG_INSPECTOR_UI_URI in pro_app_uris

    asyncio.run(run())


def test_cli_serve_passes_startup_info_capabilities_to_build_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`zenml.cli.mcp._serve` keeps `check_server` info and passes capabilities."""
    import importlib
    from types import SimpleNamespace

    cli_mcp = importlib.import_module("zenml.cli.mcp")
    from zenml_mcp import server as mcp_server

    captured: dict[str, Any] = {}

    async def fake_check_server(_client: Any) -> dict[str, Any]:
        return {
            "deployment_type": "cloud",
            "version": "0.100.0",
            "dashboard_url": "https://cloud.zenml.io/workspaces/ws-42",
            "pro_dashboard_url": "https://cloud.zenml.io",
            "enabled_features": ["schedule"],
        }

    class _DummyServer:
        async def run_stdio_async(self) -> None:
            captured["ran"] = True

    def fake_build_server(
        call: Any, *, capabilities: Any = None
    ) -> _DummyServer:
        captured["call"] = call
        captured["capabilities"] = capabilities
        return _DummyServer()

    monkeypatch.setattr(mcp_server, "check_server", fake_check_server)
    monkeypatch.setattr(mcp_server, "build_server", fake_build_server)
    monkeypatch.setattr(cli_mcp, "_verify", lambda _store: True)
    monkeypatch.setattr(cli_mcp, "_login", lambda _store: None)

    store = SimpleNamespace(url="https://ws-42.cloudinfra.zenml.io")
    asyncio.run(cli_mcp._serve(store, read_only=True, project=None))  # type: ignore[arg-type]

    assert captured["ran"] is True
    caps = captured["capabilities"]
    assert caps.is_pro is True
    assert caps.server_version == "0.100.0"
    assert caps.features == frozenset({"schedule"})
    assert caps.brand_url == "https://cloud.zenml.io"
    assert caps.dashboard_url == "https://cloud.zenml.io/workspaces/ws-42"


def test_capabilities_url_validation_and_prerelease_version_ordering() -> None:
    """`safe_http_url` refuses malformed/credentialed URLs and version checks use PEP 440."""
    from zenml_mcp.capabilities import (
        CapabilityRequirement,
        ServerCapabilities,
        safe_http_url,
    )

    for bad in (
        "",
        "javascript:alert(1)",
        "https://[bad",
        "https://:443",
        "https://example.test:bad",
        "https://user:pass@cloud.zenml.io",
        "https://cloud.zenml.io?access_token=secret",
        "https://cloud.zenml.io#frag",
    ):
        assert safe_http_url(bad) is None, bad

    assert safe_http_url("https://cloud.zenml.io/") == "https://cloud.zenml.io"
    assert safe_http_url("http://localhost:8237/") == "http://localhost:8237"

    with pytest.raises(ValueError, match="Invalid min_version"):
        CapabilityRequirement(min_version="not-a-version")

    req_final = CapabilityRequirement(min_version="0.100.0")
    assert (
        ServerCapabilities(server_version="0.100.0rc1").supports(req_final)
        is False
    )
    assert (
        ServerCapabilities(server_version="0.100.0").supports(req_final)
        is True
    )

    req_rc2 = CapabilityRequirement(min_version="0.100.0rc2")
    assert (
        ServerCapabilities(server_version="0.100.0rc1").supports(req_rc2)
        is False
    )
    assert (
        ServerCapabilities(server_version="0.100.0rc2").supports(req_rc2)
        is True
    )

    req_rc1 = CapabilityRequirement(min_version="0.100.0rc1")
    assert (
        ServerCapabilities(server_version="0.100.0rc1.dev1").supports(req_rc1)
        is False
    )

    # Unknown features on Pro emit `features: None` in the context envelope while
    # OSS emits `features: []`.
    pro_unknown = ServerCapabilities.from_server_info(
        {"deployment_type": "cloud", "version": "0.100.0"}
    )
    assert pro_unknown.features_known is False
    assert (
        pro_unknown.context_envelope(access_level="read")["features"] is None
    )
    oss = ServerCapabilities.from_server_info(
        {"deployment_type": "other", "version": "0.100.0"}
    )
    assert oss.features_known is True
    assert oss.context_envelope(access_level="full")["features"] == []
