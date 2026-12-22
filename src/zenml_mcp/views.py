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
"""mcp-zenml's views, the tools that open them, its prompts and its resources.

Ported from mcp-zenml's `server/zenml_server.py` and `server/ui/` (commit
3de0643). The HTML files under `ui/` are upstream's, byte for byte. Upstream's
views import their App library from unpkg; this server inlines the same
published build, `ui/ext-apps-1.0.1/app-with-deps.js`, so a view loads nothing
from another origin. The views call tools by upstream's names; the one this
server names differently is renamed. A view sends the arguments of the call
that opened it with each of its own tool calls, so a host whose view tools
take an argument, such as the server to read, has every call read the same.

The run DAG inspector and the stack explorer are this server's own views, not
upstream's. Their HTML calls this server's tools by name, marks where the
App library goes with `_EXT_APPS_PLACEHOLDER`, and links `mcp-kit.css` and
`mcp-kit.js` so local `?demo=1` previews work against the raw file while
serving them inlines the App library and shared kit. They forward `workspace`
to every tool call and `project` only to the tools that accept it, since
every tool refuses an argument it does not take.
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent

from zenml_mcp import common
from zenml_mcp.call import ZenMLCall
from zenml_mcp.client import ZenMLBadRequest, ZenMLRestError
from zenml_mcp.common import (
    ZENML_READ,
    app_context,
    default_project_id,
    version_at_least,
)
from zenml_mcp.registry import Tools
from zenml_mcp.resources import catalog, projected

_UI_ROOT = Path(__file__).resolve().parent / "ui"
DASHBOARD_UI_URI = "ui://zenml/apps/pipeline-runs/index.html"
CHART_UI_URI = "ui://zenml/apps/run-activity-chart/index.html"
DAG_INSPECTOR_UI_URI = "ui://zenml/apps/dag-inspector/index.html"
STACK_EXPLORER_UI_URI = "ui://zenml/apps/stack-explorer/index.html"
MODEL_CONTROL_PLANE_UI_URI = "ui://zenml/apps/model-control-plane/index.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
_EXT_APPS_IMPORT = (
    'import { App } from "https://unpkg.com/@modelcontextprotocol/ext-apps@1.0.1/'
    'app-with-deps";'
)
# Where this server's own views take the App library and shared UI kit.
_EXT_APPS_PLACEHOLDER = "/* {{EXT_APPS}} */"
_KIT_CSS_TAG = '<link rel="stylesheet" href="../mcp-kit/mcp-kit.css">'
_KIT_JS_TAG = '<script src="../mcp-kit/mcp-kit.js"></script>'
# Upstream's tool names that this server spells differently.
_STEP_LOGS = re.compile(r"(?<!\w)get_step_logs(?!\w)")
# The views recognize upstream's error envelope; this server's names its
# `kind` where upstream has `tool` and `type`, so a refusal shows as an error.
_ERROR_FIELDS = (
    (
        "typeof data.error.tool ===",
        "typeof (data.error.tool ?? data.error.kind) ===",
    ),
    (
        "typeof data.error.type ===",
        "typeof (data.error.type ?? data.error.kind) ===",
    ),
)
# The step log tool returns the newest 200 entries unless asked for more, so the
# run dashboard asks for them by number and shows the note of a cut answer.
_BOUNDED_LOGS = (
    (
        'callServerToolSafe("get_step_logs", { step_run_id: stepId })',
        'callServerToolSafe("get_step_logs", { step_run_id: stepId, tail: 200 })',
    ),
    (
        'const text = data.logs.map(e => e.message ?? JSON.stringify(e)).join("\\n");',
        "const text = [\n"
        "          ...data.logs.map(e => e.message ?? JSON.stringify(e)),\n"
        '          ...(data.note ? ["", data.note] : []),\n'
        '        ].join("\\n");',
    ),
)
# A list answer too large for one tool result is cut, and its `next` holds the
# size and page of the call that reads on. The views count the items of the
# pages they ask for, so each of their list calls follows `next` until its page
# is whole, or until the list's `total` ends it: ZenML refuses a page past the
# last item.
_LIST_PAGE = r"""    /** Page `args.page` of `args.size` items, read on through cut answers. */
    async function listPage(args) {
      const size = args.size;
      let next = { size, page: args.page ?? 1 };
      let first;
      const items = [];
      while (items.length < size) {
        const data = await callServerToolSafe("zenml_list_resources", {
          ...args,
          ...next,
        });
        if (!Array.isArray(data?.items)) return data;
        first ??= data;
        items.push(...data.items);
        if (data.next) {
          next = { size: data.next.size, page: data.next.page };
        } else if (
          data.items.length === next.size &&
          next.page * next.size < data.total
        ) {
          next = { size: next.size, page: next.page + 1 };
        } else {
          break;
        }
      }
      const { note, truncated, next: _, ...whole } = first;
      return { ...whole, items: items.slice(0, size) };
    }

"""
# The run chart reads pages of 100 until one comes back short. With exactly a
# multiple of 100 runs, it stops at the list's total instead, as ZenML refuses
# a page past the last item.
_CHART_PAGES = (
    (
        "        if (data.items.length < pageSize) break;\n",
        "        if (data.items.length < pageSize) break;\n"
        "        if (page * pageSize >= data.total) break;\n",
    ),
)
_ENVELOPE_CHECK = (
    "    /** Check if a parsed result is a structured error envelope. */"
)
_WHOLE_PAGES = (
    ('callServerToolSafe("zenml_list_resources", ', "listPage("),
    (_ENVELOPE_CHECK, _LIST_PAGE + _ENVELOPE_CHECK),
)
# The host hands a view the arguments of the tool call that opened it, but only
# after the view's first fetch has left. If that call is refused, it is asked
# again with them, or its refusal would stay on screen over the runs that
# follow.
_IN_WORKSPACE = (
    (
        "app.callServerTool({ name: toolName, arguments: args })",
        "callOpenedIn(toolName, args)",
    ),
    (
        "    app.ontoolresult = () => {",
        "    let openedIn = {};\n"
        "    app.ontoolinput = (input) => {\n"
        "      const opened = input?.arguments ?? {};\n"
        "      const changed = JSON.stringify(opened) !== JSON.stringify(openedIn);\n"
        "      if (Object.keys(opened).length && changed) {\n"
        "        openedIn = { ...opened };\n"
        "      }\n"
        "    };\n"
        "    async function callOpenedIn(name, args) {\n"
        "      const sent = openedIn;\n"
        "      const result = await app.callServerTool({\n"
        "        name,\n"
        "        arguments: { ...args, ...sent },\n"
        "      });\n"
        "      const again = result.isError && sent !== openedIn;\n"
        "      return again ? callOpenedIn(name, args) : result;\n"
        "    }\n\n"
        "    app.ontoolresult = () => {",
    ),
)
RECENT_RUNS_URI = (
    "resource://zenml_server/most_recent_runs?run_count={run_count}"
)
# A larger `run_count` is answered with this many runs.
RECENT_RUNS_MAX = 100
# Upstream allows unpkg here; the inlined library needs no other origin.
_VIEW_META: dict[str, Any] = {"ui": {"csp": {"resourceDomains": []}}}
# The shared kit loads its brand fonts from Google Fonts; a host that refuses
# the origin falls back to local faces with the same metrics.
FONT_ORIGIN = "https://fonts.gstatic.com"
_KIT_VIEW_META: dict[str, Any] = {
    "ui": {"csp": {"resourceDomains": [FONT_ORIGIN]}}
}


@cache
def _ext_apps() -> str:
    """The App class of ext-apps 1.0.1, defined where upstream imports it.

    Returns:
        JavaScript that defines `App` from the inlined bundle.
    """
    bundle = (_UI_ROOT / "ext-apps-1.0.1" / "app-with-deps.js").read_text(
        "utf-8"
    )
    body, exports = bundle.rsplit("export{", 1)
    local = next(
        name.removesuffix(" as App")
        for name in exports.rstrip().removesuffix("};").split(",")
        if name.endswith(" as App")
    )
    return f"const {{ App }} = (() => {{\n{body}\nreturn {{ App: {local} }};\n}})();"


@cache
def _view(name: str) -> str:
    html = (_UI_ROOT / name / "index.html").read_text("utf-8")
    logs = _BOUNDED_LOGS if name == "pipeline-runs" else ()
    chart = _CHART_PAGES if name == "run-activity-chart" else ()
    for upstream, here in (
        *_ERROR_FIELDS,
        *logs,
        *chart,
        *_WHOLE_PAGES,
        *_IN_WORKSPACE,
    ):
        if upstream not in html:
            raise LookupError(
                f"upstream's {name} view no longer has {upstream!r}"
            )
        html = html.replace(upstream, here)
    return _STEP_LOGS.sub("zenml_get_step_log_entries", html).replace(
        _EXT_APPS_IMPORT, _ext_apps()
    )


@cache
def _mcp_kit_css() -> str:
    """The shared MCP UI kit stylesheet.

    Returns:
        The contents of `mcp-kit.css`.

    Raises:
        ValueError: When the stylesheet contains a closing style tag.
    """
    css = (_UI_ROOT / "mcp-kit" / "mcp-kit.css").read_text("utf-8").strip()
    if "</style" in css.lower():
        raise ValueError("mcp-kit.css contains a closing style tag")
    return css


@cache
def _mcp_kit_js() -> str:
    """The shared MCP UI kit script.

    Returns:
        The contents of `mcp-kit.js`.

    Raises:
        ValueError: When the script contains a closing script tag.
    """
    js = (_UI_ROOT / "mcp-kit" / "mcp-kit.js").read_text("utf-8").strip()
    if "</script" in js.lower():
        raise ValueError("mcp-kit.js contains a closing script tag")
    return js


@cache
def _native_view(name: str) -> str:
    """One of this server's own views, with the App library and kit inlined.

    Args:
        name: The view's folder under `ui/`.

    Returns:
        The view's HTML.

    Raises:
        LookupError: When the view does not mark exactly one place for the
            App library and each kit asset.
    """
    html = (_UI_ROOT / name / "index.html").read_text("utf-8")
    if html.count(_EXT_APPS_PLACEHOLDER) != 1:
        raise LookupError(
            f"the {name} view must mark one place for the App library"
        )
    if html.count(_KIT_CSS_TAG) != 1:
        raise LookupError(
            f"the {name} view must link {_KIT_CSS_TAG!r} exactly once"
        )
    if html.count(_KIT_JS_TAG) != 1:
        raise LookupError(
            f"the {name} view must include {_KIT_JS_TAG!r} exactly once"
        )
    html = html.replace(
        _KIT_CSS_TAG, f"<style>\n{_mcp_kit_css()}\n</style>", 1
    )
    html = html.replace(_KIT_JS_TAG, "", 1)
    return html.replace(
        _EXT_APPS_PLACEHOLDER, f"{_ext_apps()}\n{_mcp_kit_js()}", 1
    )


async def stack_components_analysis() -> str:
    """Analyze the stacks in the ZenML workspace."""  # noqa: DOC201
    return (
        "Please generate a comprehensive report or dashboard on our ZenML stack components, "
        "showing which ones are most frequently used across our pipelines. "
        "Include information about version compatibility issues and performance variations."
    )


async def recent_runs_analysis() -> str:
    """Analyze the recent runs in the ZenML workspace."""  # noqa: DOC201
    return (
        "Please generate a comprehensive report or dashboard on our recent runs, "
        "showing which pipelines are most frequently run and which ones are most frequently failed."
        " Include information about the status of the runs, the duration, and the stack components used."
    )


async def pipeline_runs_dashboard_ui() -> str:
    """ZenML MCP App: Pipeline Run Dashboard (HTML entrypoint)."""  # noqa: DOC201
    return _view("pipeline-runs")


async def run_activity_chart_ui() -> str:
    """ZenML MCP App: Run Activity Chart (HTML entrypoint)."""  # noqa: DOC201
    return _view("run-activity-chart")


async def dag_inspector_ui() -> str:
    """ZenML MCP App: Run DAG Inspector (HTML entrypoint)."""  # noqa: DOC201
    return _native_view("dag-inspector")


async def stack_explorer_ui() -> str:
    """ZenML MCP App: Stack Explorer (HTML entrypoint)."""  # noqa: DOC201
    return _native_view("stack-explorer")


async def model_control_plane_ui() -> str:
    """ZenML MCP App: Model Control Plane (HTML entrypoint)."""  # noqa: DOC201
    return _native_view("model-control-plane")


async def list_apps() -> str:
    """List available MCP Apps provided by this server."""  # noqa: DOC201
    return json.dumps(
        {
            "apps": [
                {
                    "id": "zenml.pipeline_runs_dashboard",
                    "title": "Pipeline Run Dashboard",
                    "description": "Interactive dashboard showing recent pipeline runs with status, steps, and logs.",
                    "entry": DASHBOARD_UI_URI,
                },
                {
                    "id": "zenml.run_activity_chart",
                    "title": "Run Activity Chart",
                    "description": "Interactive bar chart showing pipeline run activity over the last 30 days with status breakdown.",
                    "entry": CHART_UI_URI,
                },
                {
                    "id": "zenml.dag_inspector",
                    "title": "Run DAG Inspector",
                    "description": "Interactive DAG and timeline of one pipeline run, with step details, logs, code and artifact previews.",
                    "entry": DAG_INSPECTOR_UI_URI,
                },
                {
                    "id": "zenml.stack_explorer",
                    "title": "Stack Explorer",
                    "description": "Interactive explorer of stacks, their components, flavor configuration schemas and service connectors.",
                    "entry": STACK_EXPLORER_UI_URI,
                },
                {
                    "id": "zenml.model_control_plane",
                    "title": "Model Control Plane",
                    "description": "Interactive Model Control Plane showing models, versions, stage transitions, metric deltas, artifacts, runs and model deployments.",
                    "entry": MODEL_CONTROL_PLANE_UI_URI,
                },
            ]
        }
    )


async def zenml_open_pipeline_run_dashboard(call: ZenMLCall) -> str:
    """Open an interactive dashboard of recent ZenML pipeline runs.

    The dashboard shows pipeline runs with status indicators, expandable step
    details, filtering, and drill-down into step logs — all in an interactive UI.
    The dashboard fetches its own data dynamically.
    """  # noqa: DOC101, DOC103, DOC201
    return (
        "Requested the ZenML pipeline runs dashboard. An MCP Apps-capable host "
        "can render it and load current data. If no interactive view appears, "
        "use zenml_list_resources for pipeline_run and run_step resources, then "
        "use zenml_get_step_log_entries for a selected step."
    )


async def zenml_open_run_activity_chart(call: ZenMLCall) -> str:
    """Open an interactive chart showing pipeline run activity over the last 30 days.

    Shows a bar chart with daily run counts, hover tooltips, and status
    breakdown (completed in green, failed in red, other in amber).
    """  # noqa: DOC101, DOC103, DOC201
    return (
        "Requested the ZenML pipeline run activity chart. An MCP Apps-capable "
        "host can render it and load current data. If no interactive view appears, "
        "use zenml_list_resources for pipeline_run resources with a descending "
        "created-time sort."
    )


async def zenml_open_dag_inspector(
    call: ZenMLCall, run: str | None = None, project: str | None = None
) -> str:
    """Open an interactive inspector of one pipeline run's DAG.

    `run` is a run ID or name; without it the inspector opens the newest run
    and lists the others in a run picker. `project` is the project name or ID
    to list runs and look up run names in (defaults to the active project).
    It draws the run's steps and the artifacts between them as a graph or a
    timeline, and on a click shows a step's details, inputs and outputs, logs
    and code, or an artifact's metadata and preview. The inspector fetches its
    own data.
    """  # noqa: DOC101, DOC103, DOC201
    which = f"run {run!r}" if run else "the newest pipeline run"
    scope = f" in project {project!r}" if project else ""
    return (
        f"Requested the ZenML run DAG inspector for {which}{scope}. An MCP "
        "Apps-capable host can render it and load current data. If no "
        "interactive view appears, use zenml_get_pipeline_run for the run's "
        "steps and failure, zenml_get_step_run, zenml_get_step_logs and "
        "zenml_get_step_code for a step, and zenml_get_artifact_version for "
        "an artifact."
    )


async def zenml_open_stack_explorer(
    call: ZenMLCall, stack: str | None = None, project: str | None = None
) -> str:
    """Open an interactive explorer of stacks, stack components and service connectors.

    `stack` is a stack name or ID to show first; without it the explorer
    shows the first stack. `project` is the project name or ID to list recent
    runs in (defaults to the active project). It lists each stack's
    components, opens a component's flavor configuration schema
    (configuration values stay hidden), and lists the recent runs on a stack
    and the service connectors. The explorer fetches its own data.
    """  # noqa: DOC101, DOC103, DOC201
    which = f"stack {stack!r}" if stack else "the stacks"
    scope = f" in project {project!r}" if project else ""
    return (
        f"Requested the ZenML stack explorer for {which}{scope}. An MCP "
        "Apps-capable host can render it and load current data. If no "
        "interactive view appears, use zenml_list_stacks and zenml_get_stack for stacks, "
        "zenml_list_stack_components for components, zenml_list_flavors with "
        "include_config for a flavor's configuration fields, and "
        "zenml_list_service_connectors for service connectors."
    )


async def zenml_open_model_control_plane(
    call: ZenMLCall,
    model: str | None = None,
    version: str | None = None,
    project: str | None = None,
) -> CallToolResult:
    """Open an interactive Model Control Plane view for models, versions and deployments.

    `model` is a model name or ID to show first; `version` is a version
    number, name, ID, or stage (latest, staging, production, archived).
    Without arguments it opens the latest version of the most recently updated
    model. The view loads models, version history, metric deltas vs production,
    artifacts, linked runs, deployments with lineage and redacted config diff,
    and gated stage promotion controls.
    """  # noqa: DOC101, DOC103, DOC201
    target = (
        f"model {model!r} version {version!r}"
        if model and version
        else f"model {model!r}"
        if model
        else "the Model Control Plane"
    )
    fallback_tools = [
        "zenml_list_models",
        "zenml_list_model_versions",
        "zenml_get_model_version",
        "zenml_list_model_version_stage_transitions",
        "zenml_list_model_deployments",
    ]
    if call is None or not call.read_only:
        fallback_tools.append("zenml_set_model_version_stage")
    tool_list = ", ".join(fallback_tools[:-1]) + f", and {fallback_tools[-1]}"
    text = (
        f"Requested the ZenML Model Control Plane for {target}. An MCP "
        "Apps-capable host can render it and load current data. If no "
        f"interactive view appears, use {tool_list}."
    )
    info = None
    if call is not None:
        try:
            info = await common.server_info(call.client)
        except ZenMLRestError:
            info = None
    has_lineage = (
        version_at_least(info.version, (0, 100, 0))
        if info is not None
        else False
    )
    features = {
        "model_lineage": has_lineage,
        "stage_transitions": has_lineage,
        "grouped_artifacts": has_lineage,
        "deployment_lineage": has_lineage,
        "deployment_config_diff": has_lineage,
    }
    ctx = (
        app_context(call, info, features=features)
        if call is not None
        else {
            "is_pro": False,
            "server_version": None,
            "features": features,
            "access_level": "read_only",
            "can_write": False,
            "hosted": False,
            "multi_workspace": False,
            "dashboard_url": None,
            "brand_url": None,
        }
    )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={
            "context": ctx,
            "model": model,
            "version": version,
            "project": project,
        },
    )


async def most_recent_runs(call: ZenMLCall, run_count: int = 10) -> str:
    """Returns the ten most recent runs in the ZenML workspace.

    Args:
        call: The read's call.
        run_count: The number of runs to return, at most 100

    Returns:
        The runs' page, as JSON.

    Raises:
        ZenMLBadRequest: When `run_count` is below 1.
    """
    if run_count < 1:
        raise ZenMLBadRequest("run_count must be at least 1")
    client = call.client
    page = await client.get(
        "/runs",
        params={
            "sort_by": "desc:created",
            "page": 1,
            "size": min(run_count, RECENT_RUNS_MAX),
            "logical_operator": "and",
            "project": await default_project_id(client),
            "hydrate": False,
            "include_full_metadata": False,
        },
        what="Listing the most recent pipeline runs",
    )
    items = projected(page.get("items", []), resource_type="pipeline_run")
    return json.dumps({**page, "items": items})


def register(tools: Tools) -> None:
    """Register the views, the tools that open them, prompts and resources.

    Args:
        tools: Where they are registered.
    """

    async def zenml_resource_catalog(call: ZenMLCall) -> str:
        """Return the bounded generic-resource catalog without detailed schemas."""  # noqa: DOC101, DOC103, DOC201
        return json.dumps(catalog(read_only=call.read_only))

    async def zenml_resource_operation_schema(
        call: ZenMLCall, resource_type: str, operation: str
    ) -> str:
        """Return one bounded generic-resource operation schema."""  # noqa: DOC101, DOC103, DOC201
        return json.dumps(
            catalog(resource_type, operation, read_only=call.read_only)
        )

    for uri, read in (
        ("resource://zenml_server/resources", zenml_resource_catalog),
        (
            "resource://zenml_server/resource-schemas/{resource_type}/{operation}",
            zenml_resource_operation_schema,
        ),
        ("resource://zenml_server/apps", list_apps),
    ):
        tools.resource(uri, mime_type="application/json")(read)
    for uri, read, meta in (
        (DASHBOARD_UI_URI, pipeline_runs_dashboard_ui, _VIEW_META),
        (CHART_UI_URI, run_activity_chart_ui, _VIEW_META),
        (DAG_INSPECTOR_UI_URI, dag_inspector_ui, _KIT_VIEW_META),
        (STACK_EXPLORER_UI_URI, stack_explorer_ui, _KIT_VIEW_META),
        (MODEL_CONTROL_PLANE_UI_URI, model_control_plane_ui, _KIT_VIEW_META),
    ):
        tools.resource(uri, mime_type=APP_MIME_TYPE, meta=meta)(read)
    tools.resource(RECENT_RUNS_URI)(most_recent_runs)
    for name, prompt in (
        ("zenml_stack_components_analysis", stack_components_analysis),
        ("zenml_recent_runs_analysis", recent_runs_analysis),
    ):
        tools.prompt(name)(prompt)
    for uri, opens in (
        (DASHBOARD_UI_URI, zenml_open_pipeline_run_dashboard),
        (CHART_UI_URI, zenml_open_run_activity_chart),
        (DAG_INSPECTOR_UI_URI, zenml_open_dag_inspector),
        (STACK_EXPLORER_UI_URI, zenml_open_stack_explorer),
        (MODEL_CONTROL_PLANE_UI_URI, zenml_open_model_control_plane),
    ):
        tools.tool(
            annotations=ZENML_READ,
            meta={"ui": {"resourceUri": uri}},
        )(opens)
