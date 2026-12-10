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
"""Helpers for describing and comparing pipeline runs in the CLI."""

import io
import json
import math
import os
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from typing import (
    Any,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    cast,
)
from uuid import UUID

from rich import box
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from zenml.cli import utils as cli_utils
from zenml.cli.utils import OutputFormat
from zenml.client import Client
from zenml.console import zenml_custom_theme
from zenml.constants import (
    ENV_ZENML_CLI_COLUMN_WIDTH,
    PAGE_SIZE_MAXIMUM,
    handle_int_env_var,
)
from zenml.enums import ExecutionStatus
from zenml.models import PipelineRunResponse, StepRunResponse, UserResponse
from zenml.utils import pagination_utils

DescribeOutputFormat = Literal["table", "json", "yaml"]
PathTuple = Tuple[str, ...]
MetricIdentity = Tuple[Optional[str], PathTuple]

MAX_COMPARE_LAST_N = 100
_STEP_BATCH_SIZE = 20
_STEP_PAGE_SIZE = 100
_MAX_TABLE_CELL_LEN = 80
_WIDE_COMPARE_RUN_THRESHOLD = 8
_MISSING = object()
_NON_FINITE_FLOAT_TOKENS = frozenset({"NaN", "Infinity", "-Infinity"})


def resolve_describe_format(
    output_format: Optional[str],
) -> DescribeOutputFormat:
    """Resolve the output format for `zenml pipeline runs describe`.

    Args:
        output_format: Explicit CLI `-o/--output` value, or None to use
            `ZENML_DEFAULT_OUTPUT`.

    Returns:
        Validated format (`table`, `json`, or `yaml`).
    """
    resolved = (
        output_format
        if output_format is not None
        else cli_utils.get_default_output_format()
    )
    if resolved not in {"table", "json", "yaml"}:
        cli_utils.warning(
            f"Output format '{rich_escape(resolved)}' is not supported for "
            "`zenml pipeline runs describe`; falling back to 'table'."
        )
        return "table"
    return cast(DescribeOutputFormat, resolved)


def validate_compare_arguments(
    runs_or_ids: Sequence[str],
    pipeline_name_or_id: Optional[str],
    last_n: Optional[int],
    status: Optional[str],
) -> None:
    """Validate mutually exclusive run-selection options for `compare`.

    Args:
        runs_or_ids: Positional run names, IDs, or prefixes.
        pipeline_name_or_id: Optional `--pipeline` value.
        last_n: Optional `--last` count.
        status: Optional `--status` filter.
    """
    has_explicit_runs = len(runs_or_ids) > 0
    has_pipeline_selectors = (
        pipeline_name_or_id is not None
        or last_n is not None
        or status is not None
    )

    if has_explicit_runs and has_pipeline_selectors:
        cli_utils.error(
            "Cannot combine explicit run arguments with `--pipeline`, "
            "`--last`, or `--status`."
        )
    if pipeline_name_or_id is not None and not pipeline_name_or_id.strip():
        cli_utils.error("Option `--pipeline` must not be empty.")
    if not has_explicit_runs and pipeline_name_or_id is None:
        if last_n is not None or status is not None:
            cli_utils.error("`--last` and `--status` require `--pipeline`.")
        cli_utils.error(
            "Specify at least two runs to compare, or use "
            "`--pipeline <name> [--last N]`."
        )
    if has_explicit_runs and len(runs_or_ids) < 2:
        cli_utils.error("At least two pipeline runs are required to compare.")


def resolve_runs_for_comparison(
    client: Client,
    runs_or_ids: Sequence[str],
    pipeline_name_or_id: Optional[str],
    last_n: Optional[int],
    status: Optional[str],
) -> List[PipelineRunResponse]:
    """Fetch and validate the hydrated pipeline runs to compare.

    Args:
        client: Active ZenML client.
        runs_or_ids: Explicit run names, IDs, or prefixes.
        pipeline_name_or_id: Pipeline name, ID, or prefix when selecting
            recent runs.
        last_n: Number of recent runs to fetch (defaults to 5).
        status: Optional execution status filter when using `--pipeline`.

    Returns:
        List of at least two hydrated pipeline runs in display order.
    """
    resolved_runs: List[PipelineRunResponse] = []
    if runs_or_ids:
        seen_ids: set[UUID] = set()
        for run_ref in runs_or_ids:
            run = client.get_pipeline_run(
                name_id_or_prefix=run_ref,
                hydrate=True,
            )
            if run.id not in seen_ids:
                seen_ids.add(run.id)
                resolved_runs.append(run)
        if len(resolved_runs) < 2:
            cli_utils.error(
                "At least two distinct pipeline runs are required to compare."
            )
        return resolved_runs

    assert pipeline_name_or_id is not None
    resolved_runs = fetch_recent_runs_for_pipeline(
        client=client,
        pipeline_name_or_id=pipeline_name_or_id.strip(),
        last_n=last_n if last_n is not None else 5,
        status=status,
    )
    if len(resolved_runs) < 2:
        cli_utils.error(
            f"Found {len(resolved_runs)} run(s) for pipeline "
            f"'{rich_escape(pipeline_name_or_id)}'; at least 2 runs are "
            "required to compare."
        )
    return resolved_runs


def fetch_steps_for_runs(
    client: Client,
    runs: Sequence[PipelineRunResponse],
) -> Dict[UUID, List[StepRunResponse]]:
    """Fetch hydrated non-retried steps for one or more pipeline runs.

    Uses batched `list_run_steps(..., hydrate=True, exclude_retried=True)`
    queries instead of `run.steps` to avoid per-step N+1 hydration calls.

    Args:
        client: Active ZenML client.
        runs: Pipeline runs whose steps should be fetched.

    Returns:
        Mapping from pipeline run ID to its sorted list of step runs.
    """
    steps_by_run: Dict[UUID, List[StepRunResponse]] = {
        run.id: [] for run in runs
    }
    if not runs:
        return steps_by_run

    runs_by_project: Dict[UUID, List[UUID]] = defaultdict(list)
    for run in runs:
        runs_by_project[run.project_id].append(run.id)

    page_size = min(_STEP_PAGE_SIZE, PAGE_SIZE_MAXIMUM)
    for project_id, run_ids in runs_by_project.items():
        for offset in range(0, len(run_ids), _STEP_BATCH_SIZE):
            batch = run_ids[offset : offset + _STEP_BATCH_SIZE]
            run_filter: Any = (
                batch[0]
                if len(batch) == 1
                else "oneof:" + json.dumps([str(run_id) for run_id in batch])
            )
            batch_steps = pagination_utils.depaginate(
                client.list_run_steps,
                size=page_size,
                pipeline_run_id=run_filter,
                project=project_id,
                exclude_retried=True,
                hydrate=True,
            )
            for step in batch_steps:
                if step.pipeline_run_id in steps_by_run:
                    steps_by_run[step.pipeline_run_id].append(step)

    for step_list in steps_by_run.values():
        step_list.sort(key=_step_sort_key)

    return steps_by_run


def fetch_recent_runs_for_pipeline(
    client: Client,
    pipeline_name_or_id: str,
    last_n: int,
    status: Optional[str] = None,
) -> List[PipelineRunResponse]:
    """Fetch the most recent runs of a single pipeline in chronological order.

    Resolves the pipeline first so invalid names fail clearly and filter
    operators in the argument cannot match runs across unrelated pipelines.

    Args:
        client: Active ZenML client.
        pipeline_name_or_id: Pipeline name, ID, or prefix.
        last_n: Maximum number of recent runs to return.
        status: Optional execution status filter.

    Returns:
        List of hydrated pipeline runs ordered oldest to newest.
    """
    pipeline_model = client.get_pipeline(
        name_id_or_prefix=pipeline_name_or_id,
        hydrate=False,
    )
    collected: List[PipelineRunResponse] = []
    page_size = min(last_n, PAGE_SIZE_MAXIMUM)
    page_index = 1

    while len(collected) < last_n:
        page = client.list_pipeline_runs(
            pipeline_id=pipeline_model.id,
            status=status,
            sort_by="desc:created",
            page=page_index,
            size=page_size,
            hydrate=True,
        )
        collected.extend(page.items)
        if page_index >= page.total_pages or not page.items:
            break
        page_index += 1

    selected = collected[:last_n]
    selected.reverse()
    return selected


def build_run_description(
    run: PipelineRunResponse,
    steps: Sequence[StepRunResponse],
    dashboard_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a structured description dictionary for a single pipeline run.

    Args:
        run: Hydrated pipeline run response.
        steps: Hydrated non-retried steps belonging to the run.
        dashboard_url: Optional dashboard URL for the run.

    Returns:
        JSON-serializable dictionary describing the run and its steps.
    """
    sorted_steps = sorted(steps, key=_step_sort_key)
    duration_seconds = _compute_duration_seconds(run.start_time, run.end_time)

    exception_data: Optional[Dict[str, Any]] = None
    if run.exception_info is not None:
        exception_data = {
            "source": run.exception_info.source,
            "message": run.exception_info.message,
            "traceback": run.exception_info.traceback,
        }

    step_entries: List[Dict[str, Any]] = []
    for step in sorted_steps:
        outputs_data: Dict[str, List[Dict[str, Any]]] = {}
        for output_name, artifacts in step.outputs.items():
            output_list: List[Dict[str, Any]] = []
            for artifact in artifacts:
                if artifact.permission_denied:
                    output_list.append(
                        {
                            "id": str(artifact.id),
                            "name": None,
                            "version": None,
                            "type": None,
                            "uri": None,
                            "permission_denied": True,
                        }
                    )
                else:
                    output_list.append(
                        {
                            "id": str(artifact.id),
                            "name": artifact.artifact.name,
                            "version": artifact.version,
                            "type": str(artifact.type.value),
                            "uri": artifact.uri,
                        }
                    )
            outputs_data[output_name] = output_list

        step_exception: Optional[Dict[str, Any]] = None
        if step.exception_info is not None:
            step_exception = {
                "source": step.exception_info.source,
                "message": step.exception_info.message,
                "traceback": step.exception_info.traceback,
            }

        step_entries.append(
            {
                "name": step.name,
                "status": str(step.status.value),
                "cached": step.status == ExecutionStatus.CACHED,
                "start_time": _format_iso(step.start_time),
                "end_time": _format_iso(step.end_time),
                "duration_seconds": _compute_duration_seconds(
                    step.start_time, step.end_time
                ),
                "parameters": _normalize_value(step.config.parameters or {}),
                "run_metadata": _normalize_value(step.run_metadata or {}),
                "outputs": outputs_data,
                "exception_info": step_exception,
            }
        )

    description: Dict[str, Any] = {
        "id": str(run.id),
        "name": run.name,
        "index": run.index,
        "pipeline": run.pipeline.name if run.pipeline else None,
        "status": str(run.status.value),
        "status_reason": run.get_body().status_reason,
        "stack": run.stack.name if run.stack else None,
        "owner": _get_owner_name(run.user),
        "start_time": _format_iso(run.start_time),
        "end_time": _format_iso(run.end_time),
        "duration_seconds": duration_seconds,
        "tags": sorted(tag.name for tag in run.tags),
        "parameters": _normalize_value(run.config.parameters or {}),
        "run_metadata": _normalize_value(run.run_metadata or {}),
        "exception_info": exception_data,
        "steps": step_entries,
    }
    if dashboard_url:
        description["dashboard_url"] = dashboard_url

    return description


def parse_metric_filters(metric_options: Sequence[str]) -> List[str]:
    """Parse repeated and/or comma-separated `--metrics` CLI options.

    Args:
        metric_options: Raw option values from Click.

    Returns:
        Deduplicated list of metric selectors preserving input order.
    """
    parsed: List[str] = []
    seen: set[str] = set()
    for raw in metric_options:
        for token in raw.split(","):
            cleaned = token.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                parsed.append(cleaned)
    return parsed


def build_run_comparison(
    runs: Sequence[PipelineRunResponse],
    steps_by_run: Mapping[UUID, Sequence[StepRunResponse]],
    metric_filters: Optional[Sequence[str]] = None,
    include_all_params: bool = False,
) -> Tuple[Dict[str, Any], List[str]]:
    """Build a structured comparison payload across multiple pipeline runs.

    Collects pipeline-level parameters (`run.config.parameters`) and step-level
    parameters (`step.config.parameters`, prefixed with `<step_name>.`),
    flattening nested dicts with dot notation and omitting redundant step
    copies that mirror a pipeline parameter identically across all compared
    runs. Collects both run-level metadata (`<key>`) and step-level metadata
    (`<step_name>::<key>`), flattening nested metadata dicts with dot notation
    as well. Collision-safe keys are allocated once across all compared runs so
    each column consistently represents the same parameter or metadata source.

    Args:
        runs: Hydrated pipeline runs in display order.
        steps_by_run: Mapping from run ID to its hydrated non-retried steps.
        metric_filters: Optional list of bare, nested, or `step::key` metric
            selectors. When omitted or empty, numeric and boolean metadata keys
            are included automatically (leaving strings and other types to
            explicit `--metrics` selection).
        include_all_params: If True, include unchanged parameters alongside
            differing parameters.

    Returns:
        Tuple of `(comparison_payload, unmatched_metric_filters)`.
    """
    per_run_pipeline_params: List[Dict[PathTuple, Any]] = []
    per_run_step_params: List[List[Tuple[str, Dict[PathTuple, Any]]]] = []
    per_run_run_metadata: List[Dict[PathTuple, Any]] = []
    per_run_step_metadata: List[List[Tuple[str, Dict[PathTuple, Any]]]] = []

    for run in runs:
        steps = sorted(steps_by_run.get(run.id, ()), key=_step_sort_key)
        pipeline_params, step_params = _extract_run_parameters(run, steps)
        run_meta, step_meta = _extract_run_metadata(run, steps)
        per_run_pipeline_params.append(pipeline_params)
        per_run_step_params.append(step_params)
        per_run_run_metadata.append(run_meta)
        per_run_step_metadata.append(step_meta)

    per_run_params, all_param_keys = _merge_comparison_parameters(
        per_run_pipeline_params=per_run_pipeline_params,
        per_run_step_params=per_run_step_params,
    )
    per_run_metadata, all_meta_keys, meta_identities = (
        _merge_comparison_metadata(
            per_run_run_metadata=per_run_run_metadata,
            per_run_step_metadata=per_run_step_metadata,
        )
    )

    differing_param_keys = [
        key
        for key in all_param_keys
        if _values_differ([p.get(key, _MISSING) for p in per_run_params])
    ]
    selected_param_keys = (
        all_param_keys if include_all_params else differing_param_keys
    )

    selected_metric_keys, unmatched_filters = _select_metric_keys(
        all_meta_keys=all_meta_keys,
        meta_identities=meta_identities,
        per_run_metadata=per_run_metadata,
        metric_filters=metric_filters,
    )

    run_entries: List[Dict[str, Any]] = []
    for run, params, metadata in zip(runs, per_run_params, per_run_metadata):
        run_entries.append(
            {
                "id": str(run.id),
                "name": run.name,
                "index": run.index,
                "pipeline": run.pipeline.name if run.pipeline else None,
                "status": str(run.status.value),
                "stack": run.stack.name if run.stack else None,
                "start_time": _format_iso(run.start_time),
                "end_time": _format_iso(run.end_time),
                "duration_seconds": _compute_duration_seconds(
                    run.start_time, run.end_time
                ),
                "tags": sorted(tag.name for tag in run.tags),
                "parameters": {
                    key: params[key]
                    for key in selected_param_keys
                    if key in params
                },
                "metrics": {
                    key: metadata[key]
                    for key in selected_metric_keys
                    if key in metadata
                },
            }
        )

    payload: Dict[str, Any] = {
        "runs": run_entries,
        "parameter_keys": selected_param_keys,
        "differing_parameter_keys": differing_param_keys,
        "metric_keys": selected_metric_keys,
    }
    return payload, unmatched_filters


def build_comparison_flat_rows(
    comparison: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """Convert a comparison payload into one tidy row per run for CSV/TSV.

    Parameter columns are prefixed with `param.` and metric columns with
    `metric.` so user keys such as `name` or `status` cannot overwrite run
    summary columns.

    Args:
        comparison: Comparison payload produced by `build_run_comparison`.

    Returns:
        List of flat dictionaries, one per run, sharing identical column keys.
    """
    param_keys: Sequence[str] = comparison["parameter_keys"]
    metric_keys: Sequence[str] = comparison["metric_keys"]
    rows: List[Dict[str, Any]] = []

    for run_entry in comparison["runs"]:
        row: Dict[str, Any] = {
            "id": run_entry["id"],
            "name": run_entry["name"],
            "index": run_entry["index"],
            "pipeline": run_entry["pipeline"] or "",
            "status": run_entry["status"],
            "stack": run_entry["stack"] or "",
            "start_time": run_entry["start_time"] or "",
            "end_time": run_entry["end_time"] or "",
            "duration_seconds": (
                run_entry["duration_seconds"]
                if run_entry["duration_seconds"] is not None
                else ""
            ),
            "tags": ",".join(run_entry["tags"]),
        }
        for key in param_keys:
            row[f"param.{key}"] = _format_delimited_cell(
                run_entry["parameters"].get(key, _MISSING)
            )
        for key in metric_keys:
            row[f"metric.{key}"] = _format_delimited_cell(
                run_entry["metrics"].get(key, _MISSING)
            )
        rows.append(row)

    return rows


def render_run_description(
    description: Mapping[str, Any],
    output_format: DescribeOutputFormat,
) -> None:
    """Render a pipeline run description in the requested CLI output format.

    Args:
        description: Structured run description from `build_run_description`.
        output_format: Target output format (`table`, `json`, or `yaml`).
    """
    if output_format != "table":
        cli_utils.handle_output_single(dict(description), output_format)
        return

    renderables: List[Any] = []

    summary_table = Table(
        box=box.ROUNDED,
        title="Pipeline Run",
        show_header=True,
        show_lines=False,
    )
    summary_table.add_column("FIELD", style="bold")
    summary_table.add_column("VALUE", overflow="fold")

    summary_rows: List[Tuple[str, str]] = [
        ("Name", rich_escape(str(description["name"]))),
        ("ID", rich_escape(str(description["id"]))),
        ("Index", str(description["index"])),
        ("Pipeline", rich_escape(str(description["pipeline"] or "N/A"))),
        ("Status", _format_status_badge(str(description["status"]))),
    ]
    if description.get("status_reason"):
        summary_rows.append(
            ("Status Reason", rich_escape(str(description["status_reason"])))
        )
    summary_rows.extend(
        [
            ("Stack", rich_escape(str(description["stack"] or "[DELETED]"))),
            ("Owner", rich_escape(str(description["owner"] or "N/A"))),
            ("Start Time", rich_escape(str(description["start_time"] or "—"))),
            ("End Time", rich_escape(str(description["end_time"] or "—"))),
            (
                "Duration",
                _format_duration_human(description.get("duration_seconds")),
            ),
            (
                "Tags",
                rich_escape(", ".join(description["tags"]))
                if description["tags"]
                else "—",
            ),
        ]
    )

    for label, value in summary_rows:
        summary_table.add_row(label, value)
    renderables.append(summary_table)

    parameters: Mapping[str, Any] = description.get("parameters") or {}
    if parameters:
        param_table = Table(
            box=box.ROUNDED,
            title="Pipeline Parameters",
            show_header=True,
        )
        param_table.add_column("PARAMETER", style="bold")
        param_table.add_column("VALUE", overflow="fold")
        for key, value in _flatten_mapping(parameters).items():
            param_table.add_row(
                rich_escape(key),
                rich_escape(_format_table_value(value)),
            )
        renderables.append(param_table)

    run_metadata: Mapping[str, Any] = description.get("run_metadata") or {}
    if run_metadata:
        meta_table = Table(
            box=box.ROUNDED,
            title="Run Metadata",
            show_header=True,
        )
        meta_table.add_column("KEY", style="bold")
        meta_table.add_column("VALUE", overflow="fold")
        for key, value in run_metadata.items():
            meta_table.add_row(
                rich_escape(str(key)),
                rich_escape(_format_table_value(value)),
            )
        renderables.append(meta_table)

    steps: Sequence[Mapping[str, Any]] = description.get("steps") or ()
    if steps:
        steps_table = Table(
            box=box.ROUNDED,
            title=f"Steps ({len(steps)})",
            show_header=True,
            show_lines=True,
        )
        steps_table.add_column("STEP", style="bold")
        steps_table.add_column("STATUS")
        steps_table.add_column("DURATION", justify="right")
        steps_table.add_column("PARAMETERS", overflow="fold")
        steps_table.add_column("METADATA", overflow="fold")
        steps_table.add_column("OUTPUTS", overflow="fold")

        for step in steps:
            status_text = _format_status_badge(str(step["status"]))
            step_exc = step.get("exception_info")
            if step_exc:
                exc_detail = step_exc.get("message") or step_exc.get("source")
                if exc_detail:
                    status_text += (
                        f"\n[red]{rich_escape(_truncate(str(exc_detail)))}"
                        "[/red]"
                    )

            step_params = _format_kv_lines(
                _flatten_mapping(step.get("parameters") or {})
            )
            step_meta = _format_kv_lines(step.get("run_metadata") or {})
            step_outputs = _format_step_outputs(step.get("outputs") or {})

            steps_table.add_row(
                rich_escape(str(step["name"])),
                status_text,
                _format_duration_human(step.get("duration_seconds")),
                step_params,
                step_meta,
                step_outputs,
            )
        renderables.append(steps_table)

    _emit_rich_renderables(renderables)

    exception_info = description.get("exception_info")
    if exception_info:
        exc_summary = exception_info.get("message") or exception_info.get(
            "source"
        )
        if exc_summary:
            cli_utils.warning(
                f"Run exception: {rich_escape(str(exc_summary))}"
            )

    if not steps:
        cli_utils.declare("No steps recorded for this pipeline run.")

    dashboard_url = description.get("dashboard_url")
    if dashboard_url:
        cli_utils.print_model_url(str(dashboard_url))


def render_run_comparison(
    comparison: Mapping[str, Any],
    output_format: OutputFormat,
    include_all_params: bool = False,
) -> None:
    """Render a pipeline run comparison in the requested CLI output format.

    Args:
        comparison: Structured comparison payload from `build_run_comparison`.
        output_format: Target output format (`table`, `json`, `yaml`, `csv`,
            or `tsv`).
        include_all_params: Whether unchanged parameters were requested.
    """
    if output_format in {"json", "yaml"}:
        cli_utils.handle_output_single(dict(comparison), output_format)
        return

    if output_format in {"csv", "tsv"}:
        rows = build_comparison_flat_rows(comparison)
        cli_utils.handle_output(
            data=rows,
            page=None,
            columns="",
            output_format=output_format,
        )
        return

    runs: Sequence[Mapping[str, Any]] = comparison["runs"]
    if len(runs) > _WIDE_COMPARE_RUN_THRESHOLD:
        cli_utils.declare(
            f"Comparing {len(runs)} runs in table mode may wrap on narrow "
            "terminals. Use `-o csv` or `-o json` for full wide comparisons."
        )

    table = Table(
        box=box.ROUNDED,
        title=f"Pipeline Run Comparison ({len(runs)} runs)",
        show_header=True,
        show_lines=False,
    )
    table.add_column("FIELD", style="bold", no_wrap=True)
    for run in runs:
        short_id = str(run["id"])[:8]
        header = f"#{run['index']}\n{short_id}"
        table.add_column(header, overflow="fold")

    table.add_row(
        "run_name",
        *[rich_escape(str(run["name"])) for run in runs],
    )
    distinct_pipelines = {run["pipeline"] for run in runs}
    if len(distinct_pipelines) > 1:
        table.add_row(
            "pipeline",
            *[rich_escape(str(run["pipeline"] or "N/A")) for run in runs],
        )
    table.add_row(
        "status",
        *[_format_status_badge(str(run["status"])) for run in runs],
    )
    table.add_row(
        "duration",
        *[_format_duration_human(run.get("duration_seconds")) for run in runs],
    )
    if any(run["tags"] for run in runs):
        table.add_row(
            "tags",
            *[
                rich_escape(", ".join(run["tags"])) if run["tags"] else "—"
                for run in runs
            ],
        )

    param_keys: Sequence[str] = comparison["parameter_keys"]
    table.add_section()
    if param_keys:
        for key in param_keys:
            table.add_row(
                f"[cyan]param[/cyan] {rich_escape(key)}",
                *[
                    rich_escape(
                        _format_table_value(
                            run["parameters"].get(key, _MISSING)
                        )
                    )
                    for run in runs
                ],
            )
    else:
        empty_label = (
            "(no parameters recorded)"
            if include_all_params
            else "(no differing parameters; use --all-params to show all)"
        )
        table.add_row(f"[dim]{empty_label}[/dim]", *["" for _ in runs])

    metric_keys: Sequence[str] = comparison["metric_keys"]
    table.add_section()
    if metric_keys:
        for key in metric_keys:
            table.add_row(
                f"[green]metric[/green] {rich_escape(key)}",
                *[
                    rich_escape(
                        _format_table_value(run["metrics"].get(key, _MISSING))
                    )
                    for run in runs
                ],
            )
    else:
        table.add_row("[dim](no metrics recorded)[/dim]", *["" for _ in runs])

    _emit_rich_renderables([table])


def _emit_rich_renderables(renderables: Sequence[Any]) -> None:
    """Render Rich objects to stdout via `clean_output` so piping works.

    Because `zenml_cli` redirects `sys.stdout` to `sys.stderr` at startup,
    printing directly to the shared Rich console sends tables to stderr.
    Rendering into a buffer and writing through `clean_output` preserves
    stdout piping and file redirection while disabling ANSI colors off-TTY.

    Args:
        renderables: Rich renderable objects to print.
    """
    from zenml_cli import clean_output, is_terminal_output

    use_color = is_terminal_output() and not os.getenv("NO_COLOR")
    columns_env = handle_int_env_var(ENV_ZENML_CLI_COLUMN_WIDTH, default=0)
    if columns_env > 0:
        width = columns_env
    else:
        term_width = shutil.get_terminal_size(fallback=(120, 24)).columns
        width = max(80, min(term_width, 200))

    buffer = io.StringIO()
    output_console = Console(
        file=buffer,
        theme=zenml_custom_theme,
        width=width,
        force_terminal=use_color,
        no_color=not use_color,
    )
    for renderable in renderables:
        output_console.print(renderable)

    rendered = buffer.getvalue()
    if rendered:
        clean_output(rendered)


def _as_naive_utc(value: datetime) -> datetime:
    """Convert an aware or naive datetime to naive UTC for consistent math.

    Args:
        value: Datetime to normalize.

    Returns:
        Naive UTC datetime.
    """
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _step_sort_key(step: StepRunResponse) -> Tuple[datetime, str]:
    """Build a deterministic sort key for steps within a run.

    Args:
        step: Step run response.

    Returns:
        Tuple of normalized UTC timestamp and step name.
    """
    return (_as_naive_utc(step.start_time or step.created), step.name)


def _compute_duration_seconds(
    start_time: Optional[datetime],
    end_time: Optional[datetime],
) -> Optional[float]:
    """Compute elapsed seconds between two optional datetimes safely.

    Args:
        start_time: Start timestamp.
        end_time: End timestamp.

    Returns:
        Elapsed seconds rounded to 3 decimals, or None if incomplete.
    """
    if start_time is None or end_time is None:
        return None
    delta = (
        _as_naive_utc(end_time) - _as_naive_utc(start_time)
    ).total_seconds()
    return round(max(delta, 0.0), 3)


def _format_iso(value: Optional[datetime]) -> Optional[str]:
    """Format an optional datetime as an ISO-8601 string.

    Args:
        value: Datetime to format.

    Returns:
        ISO-8601 string or None.
    """
    return value.isoformat() if value is not None else None


def _get_owner_name(user: Optional[UserResponse]) -> Optional[str]:
    """Return a displayable owner name from an optional user model.

    Args:
        user: Optional user response.

    Returns:
        Username or None.
    """
    return user.name if user is not None else None


def _normalize_value(value: Any) -> Any:
    """Recursively convert ZenML metadata values into strict JSON-safe types.

    Non-finite floats (`NaN`, `Infinity`, `-Infinity`) are converted to
    standard string tokens so JSON output remains valid for strict parsers
    such as `jq` while staying distinct from `null`.

    Args:
        value: Arbitrary metadata or parameter value.

    Returns:
        Normalized Python value (str, int, float, bool, list, dict, or None).
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, str):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    if isinstance(value, set):
        normalized_items = [_normalize_value(item) for item in value]
        return sorted(normalized_items, key=lambda item: str(item))
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _allocate_unique_key(used_keys: set[str], preferred: str) -> str:
    """Allocate a unique key name without silently colliding with existing ones.

    Args:
        used_keys: Set of already-allocated keys (updated in place).
        preferred: Preferred display key name.

    Returns:
        `preferred` if unused, otherwise `preferred (2)`, `preferred (3)`, etc.
    """
    if preferred not in used_keys:
        used_keys.add(preferred)
        return preferred
    suffix = 2
    candidate = f"{preferred} ({suffix})"
    while candidate in used_keys:
        suffix += 1
        candidate = f"{preferred} ({suffix})"
    used_keys.add(candidate)
    return candidate


def _flatten_to_paths(
    mapping: Mapping[str, Any],
    prefix: PathTuple = (),
) -> Dict[PathTuple, Any]:
    """Flatten nested dictionaries into structured key-path tuples.

    Empty nested dictionaries are preserved as `{}` rather than dropped, and
    preserving key paths as tuples keeps literal dotted keys distinct from
    nested paths across compared runs.

    Args:
        mapping: Dictionary to flatten.
        prefix: Optional parent path tuple.

    Returns:
        Mapping from key-path tuple to leaf value.
    """
    flattened: Dict[PathTuple, Any] = {}
    for key, value in mapping.items():
        path = (*prefix, str(key))
        if isinstance(value, Mapping) and value:
            flattened.update(_flatten_to_paths(value, prefix=path))
        else:
            flattened[path] = value
    return flattened


def _flatten_mapping(
    mapping: Mapping[str, Any],
) -> Dict[str, Any]:
    """Flatten nested dictionaries using dot-separated display keys.

    Empty nested dictionaries are preserved as `{}` rather than dropped,
    and literal dotted keys that collide with nested paths are disambiguated
    rather than silently overwritten.

    Args:
        mapping: Dictionary to flatten.

    Returns:
        Flattened dictionary with collision-free string keys.
    """
    flattened: Dict[str, Any] = {}
    used_keys: set[str] = set()
    for path, value in _flatten_to_paths(mapping).items():
        display_key = _allocate_unique_key(used_keys, ".".join(path))
        flattened[display_key] = value
    return flattened


def _extract_run_parameters(
    run: PipelineRunResponse,
    steps: Sequence[StepRunResponse],
) -> Tuple[Dict[PathTuple, Any], List[Tuple[str, Dict[PathTuple, Any]]]]:
    """Extract path-flattened pipeline and per-step parameters for one run.

    Args:
        run: Hydrated pipeline run.
        steps: Sorted hydrated steps of the run.

    Returns:
        Tuple of `(pipeline_params, [(step_name, step_params), ...])`.
    """
    pipeline_params: Dict[PathTuple, Any] = {}
    raw_pipeline_params = _normalize_value(run.config.parameters or {})
    if isinstance(raw_pipeline_params, dict):
        pipeline_params = _flatten_to_paths(raw_pipeline_params)

    step_params: List[Tuple[str, Dict[PathTuple, Any]]] = []
    for step in steps:
        raw_step_params = _normalize_value(step.config.parameters or {})
        if isinstance(raw_step_params, dict) and raw_step_params:
            step_params.append((step.name, _flatten_to_paths(raw_step_params)))

    return pipeline_params, step_params


def _extract_run_metadata(
    run: PipelineRunResponse,
    steps: Sequence[StepRunResponse],
) -> Tuple[Dict[PathTuple, Any], List[Tuple[str, Dict[PathTuple, Any]]]]:
    """Extract path-flattened run-level and per-step metadata for one run.

    Args:
        run: Hydrated pipeline run.
        steps: Sorted hydrated steps of the run.

    Returns:
        Tuple of `(run_metadata, [(step_name, step_metadata), ...])`.
    """
    run_meta: Dict[PathTuple, Any] = {}
    raw_run_meta = _normalize_value(run.run_metadata or {})
    if isinstance(raw_run_meta, dict):
        run_meta = _flatten_to_paths(raw_run_meta)

    step_meta: List[Tuple[str, Dict[PathTuple, Any]]] = []
    for step in steps:
        raw_step_meta = _normalize_value(step.run_metadata or {})
        if isinstance(raw_step_meta, dict) and raw_step_meta:
            step_meta.append((step.name, _flatten_to_paths(raw_step_meta)))

    return run_meta, step_meta


def _merge_comparison_parameters(
    per_run_pipeline_params: Sequence[Dict[PathTuple, Any]],
    per_run_step_params: Sequence[Sequence[Tuple[str, Dict[PathTuple, Any]]]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Merge pipeline and step parameters while dropping forwarded duplicates.

    When a pipeline forwards a parameter verbatim to a step (for example
    `train(lr=lr)`), ZenML stores `lr` on both `run.config.parameters` and
    `step.config.parameters`. If `<step>.<key>` matches the pipeline parameter
    `<key>` across every compared run, omit the duplicate step entry; keep it
    whenever the step transforms or defines the parameter independently.
    Collision-safe keys are allocated once across all compared runs so a
    collision present in only one run never splits or mixes columns.

    Args:
        per_run_pipeline_params: Path-flattened pipeline parameters per run.
        per_run_step_params: Per-step path-flattened parameters per run.

    Returns:
        Tuple of `(merged_params_per_run, ordered_all_param_keys)`.
    """
    all_pipe_paths: List[PathTuple] = []
    seen_pipe_paths: set[PathTuple] = set()
    for pipe_params in per_run_pipeline_params:
        for path in pipe_params:
            if path not in seen_pipe_paths:
                seen_pipe_paths.add(path)
                all_pipe_paths.append(path)

    step_key_pairs: List[Tuple[str, PathTuple]] = []
    seen_pairs: set[Tuple[str, PathTuple]] = set()
    per_run_step_lookup: List[Dict[Tuple[str, PathTuple], Any]] = []

    for step_list in per_run_step_params:
        lookup: Dict[Tuple[str, PathTuple], Any] = {}
        for step_name, params in step_list:
            for path, value in params.items():
                pair = (step_name, path)
                lookup[pair] = value
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    step_key_pairs.append(pair)
        per_run_step_lookup.append(lookup)

    kept_step_pairs: List[Tuple[str, PathTuple]] = []
    for step_name, path in step_key_pairs:
        if path in seen_pipe_paths and all(
            _values_equal(
                lookup.get((step_name, path), _MISSING),
                pipe_params.get(path, _MISSING),
            )
            for lookup, pipe_params in zip(
                per_run_step_lookup, per_run_pipeline_params
            )
        ):
            continue
        kept_step_pairs.append((step_name, path))

    used_keys: set[str] = set()
    pipe_key_map: Dict[PathTuple, str] = {
        path: _allocate_unique_key(used_keys, ".".join(path))
        for path in all_pipe_paths
    }
    step_key_map: Dict[Tuple[str, PathTuple], str] = {}
    for step_name, path in kept_step_pairs:
        dotted = ".".join(path)
        preferred = f"{step_name}.{dotted}"
        if preferred in used_keys:
            preferred = f"step:{step_name}.{dotted}"
        step_key_map[(step_name, path)] = _allocate_unique_key(
            used_keys, preferred
        )

    all_keys = [pipe_key_map[p] for p in all_pipe_paths] + [
        step_key_map[pair] for pair in kept_step_pairs
    ]

    merged_per_run: List[Dict[str, Any]] = []
    for pipe_params, lookup in zip(
        per_run_pipeline_params, per_run_step_lookup
    ):
        merged: Dict[str, Any] = {
            pipe_key_map[path]: value for path, value in pipe_params.items()
        }
        for pair in kept_step_pairs:
            if pair in lookup:
                merged[step_key_map[pair]] = lookup[pair]
        merged_per_run.append(merged)

    return merged_per_run, all_keys


def _merge_comparison_metadata(
    per_run_run_metadata: Sequence[Dict[PathTuple, Any]],
    per_run_step_metadata: Sequence[
        Sequence[Tuple[str, Dict[PathTuple, Any]]]
    ],
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, MetricIdentity]]:
    """Merge run-level and step-level metadata consistently across runs.

    Nested metadata dictionaries are flattened with dot notation, and step
    metadata keys use ZenML's `<step_name>::<key>` convention. Keys are
    allocated once across the entire comparison so a collision present in only
    some runs never mixes run-level and step-level values. When a run-level key
    literally matches a step-qualified `<step_name>::<key>` present in the
    comparison, the step key keeps `<step_name>::<key>` and the run-level key
    is prefixed with `run:`.

    Args:
        per_run_run_metadata: Path-flattened run-level metadata per run.
        per_run_step_metadata: Per-step path-flattened metadata per run.

    Returns:
        Tuple of `(merged_metadata_per_run, ordered_all_meta_keys,
        display_key_to_identity)`.
    """
    all_run_paths: List[PathTuple] = []
    seen_run_paths: set[PathTuple] = set()
    for run_meta in per_run_run_metadata:
        for path in run_meta:
            if path not in seen_run_paths:
                seen_run_paths.add(path)
                all_run_paths.append(path)

    all_step_pairs: List[Tuple[str, PathTuple]] = []
    seen_step_pairs: set[Tuple[str, PathTuple]] = set()
    per_run_step_lookup: List[Dict[Tuple[str, PathTuple], Any]] = []
    for step_list in per_run_step_metadata:
        lookup: Dict[Tuple[str, PathTuple], Any] = {}
        for step_name, meta in step_list:
            for path, value in meta.items():
                pair = (step_name, path)
                lookup[pair] = value
                if pair not in seen_step_pairs:
                    seen_step_pairs.add(pair)
                    all_step_pairs.append(pair)
        per_run_step_lookup.append(lookup)

    # Reserve step-qualified display names first so `<step>::<metric>` always
    # points to that step's metric even if a run-level key literally matches.
    used_keys: set[str] = set()
    step_key_map: Dict[Tuple[str, PathTuple], str] = {}
    for step_name, path in all_step_pairs:
        preferred = f"{step_name}::{'.'.join(path)}"
        step_key_map[(step_name, path)] = _allocate_unique_key(
            used_keys, preferred
        )

    run_key_map: Dict[PathTuple, str] = {}
    for path in all_run_paths:
        preferred = ".".join(path)
        if preferred in used_keys:
            preferred = f"run:{preferred}"
        run_key_map[path] = _allocate_unique_key(used_keys, preferred)

    all_keys: List[str] = []
    identities: Dict[str, MetricIdentity] = {}
    for path in all_run_paths:
        key = run_key_map[path]
        all_keys.append(key)
        identities[key] = (None, path)
    for step_name, path in all_step_pairs:
        key = step_key_map[(step_name, path)]
        all_keys.append(key)
        identities[key] = (step_name, path)

    merged_per_run: List[Dict[str, Any]] = []
    for run_meta, lookup in zip(per_run_run_metadata, per_run_step_lookup):
        merged: Dict[str, Any] = {
            run_key_map[path]: value for path, value in run_meta.items()
        }
        for pair, value in lookup.items():
            merged[step_key_map[pair]] = value
        merged_per_run.append(merged)

    return merged_per_run, all_keys, identities


def _values_equal(left: Any, right: Any) -> bool:
    """Compare two normalized values without treating bools as ints.

    Args:
        left: First value (may be `_MISSING`).
        right: Second value (may be `_MISSING`).

    Returns:
        True if both values are equivalent, False otherwise.
    """
    if left is _MISSING or right is _MISSING:
        return left is right
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, float) and isinstance(right, float):
        if math.isnan(left) and math.isnan(right):
            return True
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_values_equal(a, b) for a, b in zip(left, right))
    return bool(left == right)


def _values_differ(values: Sequence[Any]) -> bool:
    """Return True if not all values in a sequence are equal.

    Args:
        values: Values across runs (missing entries represented by `_MISSING`).

    Returns:
        True when at least two values differ.
    """
    if len(values) < 2:
        return False
    first = values[0]
    return any(not _values_equal(first, other) for other in values[1:])


def _is_auto_scalar_metric(value: Any) -> bool:
    """Check whether a metadata value fits in auto-selected comparison metrics.

    Only numeric values (including normalized non-finite float tokens) and
    booleans are auto-selected so orchestrator/tracker string metadata (such as
    run IDs and URLs) does not clutter comparisons on remote stacks.

    Args:
        value: Normalized metadata value.

    Returns:
        True for numbers, booleans, and non-finite float string tokens.
    """
    if isinstance(value, (bool, int, float)):
        return True
    return isinstance(value, str) and value in _NON_FINITE_FLOAT_TOKENS


def _match_metric_selector(
    selector: str,
    all_meta_keys: Sequence[str],
    meta_identities: Mapping[str, MetricIdentity],
) -> List[str]:
    """Resolve a `--metrics` selector against discovered metadata keys.

    Supports exact canonical keys (`train::evaluation_metrics.accuracy`),
    nested dict prefixes (`train::evaluation_metrics` or `evaluation_metrics`),
    step-qualified selectors (`train::accuracy`), and bare leaf or dotted names
    (`accuracy`, `evaluation_metrics.accuracy`).

    Args:
        selector: User-provided metric selector.
        all_meta_keys: All discovered canonical metadata keys across runs.
        meta_identities: Mapping from canonical key to `(step_name, path)`.

    Returns:
        Matching canonical metadata keys in discovery order.
    """
    if "::" in selector:
        target_step, target_metric = selector.split("::", 1)
        direct_matches: List[str] = []
        suffix_matches: List[str] = []
        for key in all_meta_keys:
            step_name, path = meta_identities[key]
            dotted = ".".join(path)
            if (
                key == selector
                or key.startswith(f"{selector}.")
                or (
                    step_name == target_step
                    and (
                        dotted == target_metric
                        or dotted.startswith(f"{target_metric}.")
                    )
                )
            ):
                direct_matches.append(key)
            elif step_name == target_step and dotted.endswith(
                f".{target_metric}"
            ):
                suffix_matches.append(key)
        return direct_matches or suffix_matches

    matches: List[str] = []
    for key in all_meta_keys:
        _, path = meta_identities[key]
        dotted = ".".join(path)
        if (
            key == selector
            or dotted == selector
            or dotted.endswith(f".{selector}")
            or dotted.startswith(f"{selector}.")
        ):
            matches.append(key)
    return matches


def _select_metric_keys(
    all_meta_keys: Sequence[str],
    meta_identities: Mapping[str, MetricIdentity],
    per_run_metadata: Sequence[Mapping[str, Any]],
    metric_filters: Optional[Sequence[str]],
) -> Tuple[List[str], List[str]]:
    """Select metadata keys to include in a run comparison.

    Args:
        all_meta_keys: All discovered canonical metadata keys across runs.
        meta_identities: Mapping from canonical key to `(step_name, path)`.
        per_run_metadata: Per-run metadata dictionaries.
        metric_filters: Optional requested bare, nested, or qualified keys.

    Returns:
        Tuple of `(selected_keys, unmatched_filters)`.
    """
    if metric_filters:
        selected: List[str] = []
        seen: set[str] = set()
        unmatched: List[str] = []

        for selector in metric_filters:
            matches = _match_metric_selector(
                selector=selector,
                all_meta_keys=all_meta_keys,
                meta_identities=meta_identities,
            )
            if not matches:
                unmatched.append(selector)
                continue
            for key in matches:
                if key not in seen:
                    seen.add(key)
                    selected.append(key)

        return selected, unmatched

    auto_keys: List[str] = []
    for key in all_meta_keys:
        present_values = [
            meta[key] for meta in per_run_metadata if key in meta
        ]
        if present_values and all(
            _is_auto_scalar_metric(v) for v in present_values
        ):
            auto_keys.append(key)

    return auto_keys, []


def _format_duration_human(seconds: Optional[float]) -> str:
    """Format duration in seconds into a compact human-readable string.

    Args:
        seconds: Elapsed seconds, or None.

    Returns:
        Formatted string such as `1.25s`, `2m 14s`, `1h 04m 12s`, or `—`.
    """
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.2f}s"
    total_seconds = int(round(seconds))
    minutes, rem_seconds = divmod(total_seconds, 60)
    if minutes < 60:
        return f"{minutes}m {rem_seconds:02d}s"
    hours, rem_minutes = divmod(minutes, 60)
    return f"{hours}h {rem_minutes:02d}m {rem_seconds:02d}s"


def _format_status_badge(status_value: str) -> str:
    """Format an execution status string with its Rich emoji badge.

    Args:
        status_value: ExecutionStatus string value.

    Returns:
        Rich-formatted status string.
    """
    try:
        emoji = cli_utils.get_execution_status_emoji(
            ExecutionStatus(status_value)
        )
        return f"{emoji} {rich_escape(status_value)}"
    except ValueError:
        return rich_escape(status_value)


def _truncate(text: str, max_len: int = _MAX_TABLE_CELL_LEN) -> str:
    """Truncate a plain string for compact table display.

    Args:
        text: Input string.
        max_len: Maximum display length.

    Returns:
        Original string or truncated string ending in `…`.
    """
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def _format_table_value(value: Any) -> str:
    """Format a value for display inside a Rich table cell.

    Args:
        value: Normalized value or `_MISSING`.

    Returns:
        Compact plain string representation (not yet Rich-escaped).
    """
    if value is _MISSING:
        return "—"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return f"{value:.6g}"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, separators=(",", ":"), sort_keys=True)
    else:
        text = str(value)
    return _truncate(text)


def _format_delimited_cell(value: Any) -> Any:
    """Format a value for CSV/TSV output.

    Args:
        value: Normalized value or `_MISSING`.

    Returns:
        Scalar cell value or compact JSON string for nested containers.
    """
    if value is _MISSING or value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    return value


def _format_kv_lines(mapping: Mapping[str, Any]) -> str:
    """Format a key/value mapping as Rich-escaped lines for a table cell.

    Args:
        mapping: Dictionary of keys and values.

    Returns:
        Newline-joined `key: value` lines, or `—` when empty.
    """
    if not mapping:
        return "—"
    return "\n".join(
        f"{rich_escape(str(k))}: {rich_escape(_format_table_value(v))}"
        for k, v in mapping.items()
    )


def _format_step_outputs(
    outputs: Mapping[str, Sequence[Mapping[str, Any]]],
) -> str:
    """Format step output artifacts as readable lines for a Rich table cell.

    Args:
        outputs: Output mapping from `build_run_description`.

    Returns:
        Newline-joined output descriptions showing name, short ID, and URI.
    """
    if not outputs:
        return "—"
    lines: List[str] = []
    for output_name, artifacts in outputs.items():
        for artifact in artifacts:
            short_id = str(artifact["id"])[:8]
            if artifact.get("permission_denied"):
                lines.append(
                    f"{rich_escape(output_name)} ({short_id}): "
                    "[dim]permission denied[/dim]"
                )
            else:
                uri = str(artifact["uri"])
                lines.append(
                    f"{rich_escape(output_name)} ({short_id}): "
                    f"{rich_escape(uri)}"
                )
    return "\n".join(lines) if lines else "—"
