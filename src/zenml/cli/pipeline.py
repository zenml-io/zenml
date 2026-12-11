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
"""CLI functionality to interact with pipelines."""

import json
import os
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple, Union, cast
from uuid import UUID

import click
from rich.markup import escape as rich_escape

from zenml.cli import pipeline_run_display
from zenml.cli import utils as cli_utils
from zenml.cli.cli import TagGroup, cli
from zenml.cli.utils import OutputFormat, fetch_snapshot, list_options
from zenml.client import Client
from zenml.console import console
from zenml.deployers.base_deployer import BaseDeployer
from zenml.enums import (
    CliCategories,
    ExecutionStatus,
    RunWaitConditionResolution,
    RunWaitConditionStatus,
)
from zenml.logger import get_logger
from zenml.models import (
    PipelineBuildBase,
    PipelineBuildFilter,
    PipelineFilter,
    PipelineRunFilter,
    PipelineRunUpdate,
    PipelineSnapshotFilter,
    PipelineSnapshotResponse,
    RunWaitConditionFilter,
    RunWaitConditionResponse,
    ScheduleFilter,
)
from zenml.pipelines.pipeline_definition import Pipeline
from zenml.utils import run_utils, source_utils, uuid_utils
from zenml.utils.dashboard_utils import get_deployment_url, get_run_url
from zenml.utils.json_utils import parse_value_for_schema
from zenml.utils.time_utils import utc_now
from zenml.utils.yaml_utils import write_yaml

logger = get_logger(__name__)


def _confirm_snapshot_removal(
    client: Client,
    snapshot: PipelineSnapshotResponse,
) -> bool:
    """Confirm deletion of an existing snapshot.

    Args:
        client: The client used to look up attached triggers.
        snapshot: The snapshot that will be removed.

    Returns:
        Whether the user confirmed the operation.
    """
    attached_triggers = client.list_snapshot_triggers(
        snapshot_id=snapshot.id,
        project=snapshot.project_id,
        hydrate=False,
    )
    snapshot_display_name = snapshot.name or str(snapshot.id)

    if not attached_triggers.total:
        return cli_utils.confirmation(
            "Are you sure you want to delete snapshot "
            f"`{snapshot_display_name}`?"
        )

    trigger_lines = [
        f"  - `{trigger.name}` ({trigger.type.value}, "
        f"{'active' if trigger.active else 'inactive'})"
        for trigger in attached_triggers
    ]
    remaining_trigger_count = attached_triggers.total - attached_triggers.size
    if remaining_trigger_count:
        trigger_lines.append(f"  - ... and {remaining_trigger_count} more")

    confirmation_message = (
        f"Snapshot `{snapshot_display_name}` is attached to the following "
        "triggers:\n\n"
        + "\n".join(trigger_lines)
        + "\n\nThe snapshot will be removed when you delete it, which "
        "will also remove these trigger attachments. Are you sure you want "
        "to continue?"
    )
    return cli_utils.confirmation(confirmation_message)


def _import_pipeline(source: str) -> Pipeline:
    """Import a pipeline.

    Args:
        source: The pipeline source.

    Returns:
        The pipeline.
    """
    try:
        pipeline_instance = source_utils.load(source)
    except ModuleNotFoundError as e:
        source_root = source_utils.get_source_root()
        cli_utils.error(
            f"Unable to import module `{e.name}`. Make sure the source path is "
            f"relative to your source root `{source_root}`."
        )
    except AttributeError as e:
        cli_utils.error("Unable to load attribute from module: " + str(e))

    if not isinstance(pipeline_instance, Pipeline):
        cli_utils.error(
            f"The given source path `{source}` does not resolve to a pipeline "
            "object."
        )

    return pipeline_instance


@cli.group(cls=TagGroup, tag=CliCategories.MANAGEMENT_TOOLS)
def pipeline() -> None:
    """Interact with pipelines, runs and schedules."""


@pipeline.command(
    "register",
    help="Register a pipeline instance. The SOURCE argument needs to be an "
    "importable source path resolving to a ZenML pipeline instance, e.g. "
    "`my_module.my_pipeline_instance`.",
)
@click.argument("source")
@click.option(
    "--parameters",
    "-p",
    "parameters_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to JSON file containing parameters for the pipeline function.",
)
def register_pipeline(
    source: str, parameters_path: Optional[str] = None
) -> None:
    """Register a pipeline.

    Args:
        source: Importable source resolving to a pipeline instance.
        parameters_path: Path to pipeline parameters file.
    """
    if "." not in source:
        cli_utils.error(
            f"The given source path `{source}` is invalid. Make sure it looks "
            "like `some.module.name_of_pipeline_instance_variable` and "
            "resolves to a pipeline object."
        )

    if not Client().root:
        cli_utils.warning(
            "You're running the `zenml pipeline register` command without a "
            "ZenML repository. Your current working directory will be used "
            "as the source root relative to which the `source` argument is "
            "expected. To silence this warning, run `zenml init` at your "
            "source code root."
        )

    pipeline_instance = _import_pipeline(source=source)

    parameters: Dict[str, Any] = {}
    if parameters_path:
        with open(parameters_path, "r") as f:
            parameters = json.load(f)

    try:
        pipeline_instance.prepare(**parameters)
    except ValueError:
        cli_utils.error(
            "Pipeline preparation failed. This is most likely due to your "
            "pipeline entrypoint function requiring arguments that were not "
            "provided. Please provide a JSON file with the parameters for "
            f"your pipeline like this: `zenml pipeline register {source} "
            "--parameters=<PATH_TO_JSON>`."
        )

    pipeline_instance.register()


@pipeline.command(
    "build",
    help="Build Docker images for a pipeline. The SOURCE argument needs to be "
    " an importable source path resolving to a ZenML pipeline instance, e.g. "
    "`my_module.my_pipeline_instance`.",
)
@click.argument("source")
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to configuration file for the build.",
)
@click.option(
    "--stack",
    "-s",
    "stack_name_or_id",
    type=str,
    required=False,
    help="Name or ID of the stack to use for the build.",
)
@click.option(
    "--output",
    "-o",
    "output_path",
    type=click.Path(exists=False, dir_okay=False),
    required=False,
    help="Output path for the build information.",
)
def build_pipeline(
    source: str,
    config_path: Optional[str] = None,
    stack_name_or_id: Optional[str] = None,
    output_path: Optional[str] = None,
) -> None:
    """Build Docker images for a pipeline.

    Args:
        source: Importable source resolving to a pipeline instance.
        config_path: Path to pipeline configuration file.
        stack_name_or_id: Name or ID of the stack for which the images should
            be built.
        output_path: Optional file path to write the output to.
    """
    if not Client().root:
        cli_utils.warning(
            "You're running the `zenml pipeline build` command without a "
            "ZenML repository. Your current working directory will be used "
            "as the source root relative to which the registered step classes "
            "will be resolved. To silence this warning, run `zenml init` at "
            "your source code root."
        )

    with cli_utils.temporary_active_stack(stack_name_or_id=stack_name_or_id):
        pipeline_instance = _import_pipeline(source=source)

        pipeline_instance = pipeline_instance.with_options(
            config_path=config_path
        )
        build = pipeline_instance.build()

    if build:
        cli_utils.declare(f"Created pipeline build `{build.id}`.")

        if output_path:
            cli_utils.declare(
                f"Writing pipeline build output to `{output_path}`."
            )
            write_yaml(output_path, build.to_yaml())
    else:
        cli_utils.declare("No docker builds required.")


@pipeline.command(
    "run",
    help="Run a pipeline. The SOURCE argument needs to be an "
    "importable source path resolving to a ZenML pipeline instance, e.g. "
    "`my_module.my_pipeline_instance`.",
)
@click.argument("source")
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to configuration file for the run.",
)
@click.option(
    "--stack",
    "-s",
    "stack_name_or_id",
    type=str,
    required=False,
    help="Name or ID of the stack to run on.",
)
@click.option(
    "--build",
    "-b",
    "build_path_or_id",
    type=str,
    required=False,
    help="ID or path of the build to use.",
)
@click.option(
    "--prevent-build-reuse",
    is_flag=True,
    default=False,
    required=False,
    help="Prevent automatic build reusing.",
)
def run_pipeline(
    source: str,
    config_path: Optional[str] = None,
    stack_name_or_id: Optional[str] = None,
    build_path_or_id: Optional[str] = None,
    prevent_build_reuse: bool = False,
) -> None:
    """Run a pipeline.

    Args:
        source: Importable source resolving to a pipeline instance.
        config_path: Path to pipeline configuration file.
        stack_name_or_id: Name or ID of the stack on which the pipeline should
            run.
        build_path_or_id: ID of file path of the build to use for the pipeline
            run.
        prevent_build_reuse: If True, prevents automatic reusing of previous
            builds.
    """
    if not Client().root:
        cli_utils.warning(
            "You're running the `zenml pipeline run` command without a "
            "ZenML repository. Your current working directory will be used "
            "as the source root relative to which the registered step classes "
            "will be resolved. To silence this warning, run `zenml init` at "
            "your source code root."
        )

    with cli_utils.temporary_active_stack(stack_name_or_id=stack_name_or_id):
        pipeline_instance = _import_pipeline(source=source)

        build: Union[str, PipelineBuildBase, None] = None
        if build_path_or_id:
            if uuid_utils.is_valid_uuid(build_path_or_id):
                build = build_path_or_id
            elif os.path.exists(build_path_or_id):
                build = PipelineBuildBase.from_yaml(build_path_or_id)
            else:
                cli_utils.error(
                    f"The specified build {build_path_or_id} is not a valid UUID "
                    "or file path."
                )

        pipeline_instance = pipeline_instance.with_options(
            config_path=config_path,
            build=build,
            prevent_build_reuse=prevent_build_reuse,
        )
        pipeline_instance()


@pipeline.command(
    "deploy",
    help="Deploy a pipeline. The SOURCE argument needs to be an "
    "importable source path resolving to a ZenML pipeline instance, e.g. "
    "`my_module.my_pipeline_instance`.",
)
@click.argument("source")
@click.option(
    "--name",
    "-n",
    "deployment_name",
    type=str,
    required=False,
    help="The name of the deployment resulted from deploying the pipeline. If "
    "not provided, the name of the pipeline will be used. If an existing "
    "deployment with the same name already exists, an error will be raised, "
    "unless the --update or --overtake flag is used.",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to configuration file for the deployment.",
)
@click.option(
    "--stack",
    "-s",
    "stack_name_or_id",
    type=str,
    required=False,
    help="Name or ID of the stack to deploy on.",
)
@click.option(
    "--build",
    "-b",
    "build_path_or_id",
    type=str,
    required=False,
    help="ID or path of the build to use.",
)
@click.option(
    "--prevent-build-reuse",
    is_flag=True,
    default=False,
    required=False,
    help="Prevent automatic build reusing.",
)
@click.option(
    "--update",
    "-u",
    "update",
    is_flag=True,
    default=False,
    required=False,
    help="Update the deployment with the same name if it already exists.",
)
@click.option(
    "--overtake",
    "-o",
    "overtake",
    is_flag=True,
    default=False,
    required=False,
    help="Update the deployment with the same name if it already "
    "exists, even if it is owned by a different user.",
)
@click.option(
    "--attach",
    "-a",
    "attach",
    is_flag=True,
    default=False,
    required=False,
    help="Attach to the deployment logs.",
)
@click.option(
    "--timeout",
    "-t",
    "timeout",
    type=int,
    required=False,
    default=None,
    help="Maximum time in seconds to wait for the pipeline to be deployed.",
)
def deploy_pipeline(
    source: str,
    deployment_name: Optional[str] = None,
    config_path: Optional[str] = None,
    stack_name_or_id: Optional[str] = None,
    build_path_or_id: Optional[str] = None,
    prevent_build_reuse: bool = False,
    update: bool = False,
    overtake: bool = False,
    attach: bool = False,
    timeout: Optional[int] = None,
) -> None:
    """Deploy a pipeline for online inference.

    Args:
        source: Importable source resolving to a pipeline instance.
        deployment_name: Name of the deployment used to deploy the pipeline on.
        config_path: Path to pipeline configuration file.
        stack_name_or_id: Name or ID of the stack on which the pipeline should
            be deployed.
        build_path_or_id: ID of file path of the build to use for the pipeline
            deployment.
        prevent_build_reuse: If True, prevents automatic reusing of previous
            builds.
        update: If True, update the deployment with the same name if it
            already exists.
        overtake: If True, update the deployment with the same name if
            it already exists, even if it is owned by a different user.
        attach: If True, attach to the deployment logs.
        timeout: The maximum time in seconds to wait for the pipeline to be
            deployed.
    """
    if not Client().root:
        cli_utils.warning(
            "You're running the `zenml pipeline deploy` command without a "
            "ZenML repository. Your current working directory will be used "
            "as the source root relative to which the registered step classes "
            "will be resolved. To silence this warning, run `zenml init` at "
            "your source code root."
        )

    with cli_utils.temporary_active_stack(stack_name_or_id=stack_name_or_id):
        pipeline_instance = _import_pipeline(source=source)

        build: Union[str, PipelineBuildBase, None] = None
        if build_path_or_id:
            if uuid_utils.is_valid_uuid(build_path_or_id):
                build = build_path_or_id
            elif os.path.exists(build_path_or_id):
                build = PipelineBuildBase.from_yaml(build_path_or_id)
            else:
                cli_utils.error(
                    f"The specified build {build_path_or_id} is not a valid UUID "
                    "or file path."
                )

        pipeline_instance = pipeline_instance.with_options(
            config_path=config_path,
            build=build,
            prevent_build_reuse=prevent_build_reuse,
        )
        if not deployment_name:
            deployment_name = pipeline_instance.name
        client = Client()
        try:
            deployment = client.get_deployment(deployment_name)
        except KeyError:
            pass
        else:
            if (
                deployment.user
                and deployment.user.id != client.active_user.id
                and not overtake
            ):
                confirmation = cli_utils.confirmation(
                    f"Deployment with name '{deployment_name}' already exists "
                    f"and is owned by a different user '{deployment.user.name}'."
                    "\nDo you want to continue and update the existing deployment "
                    "(hint: use the --overtake flag to skip this check) ?"
                )
                if not confirmation:
                    cli_utils.declare("Deployment canceled.")
                    return
            elif not update and not overtake:
                confirmation = cli_utils.confirmation(
                    f"Deployment with name '{deployment_name}' already exists.\n"
                    "Do you want to continue and update the existing "
                    "deployment "
                    "(hint: use the --update flag to skip this check) ?"
                )
                if not confirmation:
                    cli_utils.declare("Deployment canceled.")
                    return

        deployment = pipeline_instance.deploy(
            deployment_name=deployment_name, timeout=timeout
        )

        cli_utils.pretty_print_deployment(deployment, show_secret=False)

        dashboard_url = get_deployment_url(deployment)
        if dashboard_url:
            cli_utils.declare(
                f"\nView in the ZenML UI: [link]{dashboard_url}[/link]",
                soft_wrap=True,
            )

        if attach:
            deployer = BaseDeployer.get_active_deployer()
            for log in deployer.get_deployment_logs(
                deployment_name_or_id=deployment.id,
                follow=True,
            ):
                print(log)


@pipeline.command(
    "create-run-template",
    help="Create a run template for a pipeline. The SOURCE argument needs to "
    "be an importable source path resolving to a ZenML pipeline instance, e.g. "
    "`my_module.my_pipeline_instance`.",
)
@click.argument("source")
@click.option(
    "--name",
    "-n",
    type=str,
    required=True,
    help="Name for the template",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to configuration file for the build.",
)
@click.option(
    "--stack",
    "-s",
    "stack_name_or_id",
    type=str,
    required=False,
    help="Name or ID of the stack to use for the build.",
)
def create_run_template(
    source: str,
    name: str,
    config_path: Optional[str] = None,
    stack_name_or_id: Optional[str] = None,
) -> None:
    """DEPRECATED: Create a run template for a pipeline.

    Args:
        source: Importable source resolving to a pipeline instance.
        name: Name of the run template.
        config_path: Path to pipeline configuration file.
        stack_name_or_id: Name or ID of the stack for which the template should
            be created.
    """
    cli_utils.warning(
        "The `zenml pipeline create-run-template` command is deprecated and "
        "will be removed in a future version. Please use `zenml pipeline "
        "snapshot create` instead."
    )
    if not Client().root:
        cli_utils.warning(
            "You're running the `zenml pipeline create-run-template` command "
            "without a ZenML repository. Your current working directory will "
            "be used as the source root relative to which the registered step "
            "classes will be resolved. To silence this warning, run `zenml "
            "init` at your source code root."
        )

    with cli_utils.temporary_active_stack(stack_name_or_id=stack_name_or_id):
        pipeline_instance = _import_pipeline(source=source)

        pipeline_instance = pipeline_instance.with_options(
            config_path=config_path
        )
        template = pipeline_instance.create_run_template(name=name)

    cli_utils.declare(f"Created run template `{template.id}`.")


@pipeline.command("list", help="List all registered pipelines.")
@list_options(
    PipelineFilter,
    default_columns=["id", "name", "user", "latest_run_status", "created"],
)
def list_pipelines(
    columns: str, output_format: OutputFormat, **kwargs: Any
) -> None:
    """List all registered pipelines.

    Args:
        columns: Columns to display in output.
        output_format: Format for output (table/json/yaml/csv/tsv).
        **kwargs: Keyword arguments to filter pipelines.
    """
    client = Client()
    with console.status("Listing pipelines...\n"):
        pipelines = client.list_pipelines(**kwargs)

    cli_utils.print_page(
        pipelines,
        columns,
        output_format,
        empty_message="No pipelines found for this filter.",
    )


@pipeline.command("delete")
@click.argument("pipeline_name_or_id", type=str, required=True)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Don't ask for confirmation.",
)
def delete_pipeline(
    pipeline_name_or_id: str,
    yes: bool = False,
) -> None:
    """Delete a pipeline.

    Args:
        pipeline_name_or_id: The name or ID of the pipeline to delete.
        yes: If set, don't ask for confirmation.
    """
    if not yes:
        confirmation = cli_utils.confirmation(
            f"Are you sure you want to delete pipeline "
            f"`{pipeline_name_or_id}`? This will delete all "
            "runs and snapshots of this pipeline."
        )
        if not confirmation:
            cli_utils.declare("Pipeline deletion canceled.")
            return

    try:
        Client().delete_pipeline(
            name_id_or_prefix=pipeline_name_or_id,
        )
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Deleted pipeline `{pipeline_name_or_id}`.")


@pipeline.group()
def schedule() -> None:
    """Commands for pipeline run schedules."""


@schedule.command("list", help="List all pipeline schedules.")
@list_options(
    ScheduleFilter,
    default_columns=[
        "id",
        "name",
        "pipeline",
        "cron_expression",
        "active",
        "is_archived",
    ],
)
@click.option(
    "--is-archived",
    help="Hide archived, show archived or show both archived and non-archived.",
    type=click.Choice(["true", "false", "both"], case_sensitive=False),
    default="false",
)
def list_schedules(
    columns: str, output_format: OutputFormat, is_archived: str, **kwargs: Any
) -> None:
    """List all pipeline schedules.

    Args:
        columns: Columns to display in output.
        output_format: Format for output (table/json/yaml/csv/tsv).
        is_archived: Flag to filter or not by archived state.
        **kwargs: Keyword arguments to filter schedules.
    """
    if is_archived.lower() == "true":
        kwargs["is_archived"] = True
    elif is_archived.lower() == "false":
        kwargs["is_archived"] = False
    else:
        kwargs["is_archived"] = None

    schedules = Client().list_schedules(**kwargs)
    cli_utils.print_page(
        schedules,
        columns,
        output_format,
        row_formatter=cli_utils.generate_schedule_row,
        empty_message="No schedules found for this filter.",
    )


@schedule.command("update", help="Update a pipeline schedule.")
@click.argument("schedule_name_or_id", type=str, required=True)
@click.option(
    "--cron-expression",
    "-c",
    type=str,
    required=False,
    help="The cron expression to update the schedule with.",
)
def update_schedule(
    schedule_name_or_id: str,
    cron_expression: str | None = None,
) -> None:
    """Update a pipeline schedule.

    Args:
        schedule_name_or_id: The name or ID of the schedule to update.
        cron_expression: The cron expression to update the schedule with.
    """
    options = [
        cron_expression,
    ]

    if not any(options):
        cli_utils.declare("No schedule update requested.")
        return

    try:
        Client().update_schedule(
            name_id_or_prefix=schedule_name_or_id,
            cron_expression=cron_expression,
        )
    except Exception as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Updated schedule '{schedule_name_or_id}'.")


@schedule.command("activate", help="Activate a pipeline schedule.")
@click.argument("schedule_name_or_id", type=str, required=True)
def activate_schedule(schedule_name_or_id: str) -> None:
    """Activate a pipeline schedule.

    Args:
        schedule_name_or_id: The name or ID of the schedule to delete.
    """
    try:
        Client().update_schedule(
            name_id_or_prefix=schedule_name_or_id, active=True
        )
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Activated schedule '{schedule_name_or_id}'.")


@schedule.command("deactivate", help="Deactivate a pipeline schedule.")
@click.argument("schedule_name_or_id", type=str, required=True)
def deactivate_schedule(schedule_name_or_id: str) -> None:
    """Activate a pipeline schedule.

    Args:
        schedule_name_or_id: The name or ID of the schedule to delete.
    """
    try:
        Client().update_schedule(
            name_id_or_prefix=schedule_name_or_id, active=False
        )
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Deactivated schedule '{schedule_name_or_id}'.")


@schedule.command("delete", help="Delete a pipeline schedule.")
@click.argument("schedule_name_or_id", type=str, required=True)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Don't ask for confirmation.",
)
@click.option("--hard", "-h", is_flag=True, help="Hard delete the schedule")
def delete_schedule(
    schedule_name_or_id: str, yes: bool = False, hard: bool = False
) -> None:
    """Delete a pipeline schedule.

    Args:
        schedule_name_or_id: The name or ID of the schedule to delete.
        yes: If set, don't ask for confirmation.
        hard: If set will trigger hard deletion of the schedule instead of archiving.
    """
    if not yes:
        if not hard:
            confirmation = cli_utils.confirmation(
                f"Are you sure you want to delete schedule "
                f"`{schedule_name_or_id}`?"
            )
        else:
            confirmation = cli_utils.confirmation(
                f"Are you sure you want to hard delete schedule "
                f"`{schedule_name_or_id}`? Any historical data or references "
                f"to this schedule will be lost."
            )
        if not confirmation:
            cli_utils.declare("Schedule deletion canceled.")
            return

    try:
        Client().delete_schedule(
            name_id_or_prefix=schedule_name_or_id, soft=not hard
        )
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Deleted schedule '{schedule_name_or_id}'.")


@pipeline.group()
def runs() -> None:
    """Commands for pipeline runs."""


@runs.command("list", help="List all registered pipeline runs.")
@list_options(
    PipelineRunFilter,
    default_columns=[
        "id",
        "index",
        "run_name",
        "pipeline",
        "status",
        "stack",
        "owner",
    ],
)
def list_pipeline_runs(
    columns: str, output_format: OutputFormat, **kwargs: Any
) -> None:
    """List all registered pipeline runs for the filter.

    Args:
        columns: Columns to display in output.
        output_format: Format for output (table/json/yaml/csv/tsv).
        **kwargs: Keyword arguments to filter pipeline runs.
    """
    client = Client()
    try:
        with console.status("Listing pipeline runs...\n"):
            pipeline_runs = client.list_pipeline_runs(**kwargs)
    except KeyError as err:
        cli_utils.exception(err)
        return

    cli_utils.print_page(
        pipeline_runs,
        columns,
        output_format,
        cli_utils.generate_pipeline_run_row,
        empty_message="No pipeline runs found for this filter.",
    )


@runs.command(
    "describe",
    help="Describe a pipeline run, including parameters, steps, metadata, "
    "and output artifacts.",
)
@click.argument("run_name_or_id", type=str, required=True)
@click.option(
    "--output",
    "-o",
    "output_format",
    type=click.Choice(["table", "json", "yaml"], case_sensitive=False),
    default=None,
    help="Output format (table, json, yaml). Uses ZENML_DEFAULT_OUTPUT if "
    "set, otherwise defaults to 'table'.",
)
def describe_pipeline_run(
    run_name_or_id: str,
    output_format: Optional[str] = None,
) -> None:
    """Describe a single pipeline run.

    Args:
        run_name_or_id: Name, ID, or prefix of the pipeline run to describe.
        output_format: Output format (`table`, `json`, or `yaml`).
    """
    describe_format = pipeline_run_display.resolve_describe_format(
        output_format
    )
    client = Client()
    try:
        with console.status(
            f"Describing pipeline run '{rich_escape(run_name_or_id)}'..."
        ):
            run = client.get_pipeline_run(
                name_id_or_prefix=run_name_or_id,
                hydrate=True,
            )
            steps_by_run = pipeline_run_display.fetch_steps_for_runs(
                client=client,
                runs=[run],
            )
    except (KeyError, ValueError) as err:
        cli_utils.exception(err)

    description = pipeline_run_display.build_run_description(
        run=run,
        steps=steps_by_run.get(run.id, []),
        dashboard_url=get_run_url(run),
    )
    pipeline_run_display.render_run_description(
        description=description,
        output_format=describe_format,
    )


@runs.command(
    "compare",
    help="Compare parameters and metrics across multiple pipeline runs.",
)
@click.argument("runs_or_ids", nargs=-1, type=str)
@click.option(
    "--pipeline",
    "-p",
    "pipeline_name_or_id",
    type=str,
    required=False,
    default=None,
    help="Pipeline name or ID whose recent runs should be compared.",
)
@click.option(
    "--last",
    "-n",
    "last_n",
    type=click.IntRange(min=2, max=pipeline_run_display.MAX_COMPARE_LAST_N),
    required=False,
    default=None,
    help="Number of recent runs to compare (requires --pipeline; defaults to 5).",
)
@click.option(
    "--status",
    type=click.Choice(
        [s.value for s in ExecutionStatus], case_sensitive=False
    ),
    required=False,
    default=None,
    help="Filter recent runs by execution status (requires --pipeline).",
)
@click.option(
    "--metrics",
    "-m",
    "metrics",
    type=str,
    multiple=True,
    help="Metadata keys to compare (comma-separated or repeated). Accepts "
    "bare/nested keys (e.g. `accuracy`, `evaluation_metrics.accuracy`) or "
    "step-qualified keys (e.g. `evaluate::accuracy`). When omitted, only "
    "numeric and boolean metadata keys are auto-selected; use `--metrics` to "
    "include strings or other values.",
)
@click.option(
    "--all-params",
    is_flag=True,
    default=False,
    help="Show all parameters, including those identical across runs.",
)
@click.option(
    "--output",
    "-o",
    "output_format",
    type=click.Choice(
        ["table", "json", "yaml", "csv", "tsv"], case_sensitive=False
    ),
    default=None,
    help="Output format (table, json, yaml, csv, tsv). Uses "
    "ZENML_DEFAULT_OUTPUT if set, otherwise defaults to 'table'.",
)
def compare_pipeline_runs(
    runs_or_ids: Tuple[str, ...],
    pipeline_name_or_id: Optional[str] = None,
    last_n: Optional[int] = None,
    status: Optional[str] = None,
    metrics: Tuple[str, ...] = (),
    all_params: bool = False,
    output_format: Optional[str] = None,
) -> None:
    """Compare parameters and metadata metrics across multiple pipeline runs.

    Args:
        runs_or_ids: Explicit run names, IDs, or prefixes to compare.
        pipeline_name_or_id: Pipeline name or ID when selecting recent runs.
        last_n: Number of recent runs to compare for `--pipeline`.
        status: Optional execution status filter when using `--pipeline`.
        metrics: Optional metadata keys to include in the comparison.
        all_params: If True, include parameters that are identical across runs.
        output_format: Output format (`table`, `json`, `yaml`, `csv`, or `tsv`).
    """
    pipeline_run_display.validate_compare_arguments(
        runs_or_ids=runs_or_ids,
        pipeline_name_or_id=pipeline_name_or_id,
        last_n=last_n,
        status=status,
    )
    resolved_format: OutputFormat = cast(
        OutputFormat,
        output_format
        if output_format is not None
        else cli_utils.get_default_output_format(),
    )
    metric_filters = pipeline_run_display.parse_metric_filters(metrics)

    client = Client()
    try:
        with console.status("Fetching pipeline runs for comparison..."):
            resolved_runs = pipeline_run_display.resolve_runs_for_comparison(
                client=client,
                runs_or_ids=runs_or_ids,
                pipeline_name_or_id=pipeline_name_or_id,
                last_n=last_n,
                status=status,
            )
            steps_by_run = pipeline_run_display.fetch_steps_for_runs(
                client=client,
                runs=resolved_runs,
            )
    except (KeyError, ValueError) as err:
        cli_utils.exception(err)

    comparison, unmatched_metrics = pipeline_run_display.build_run_comparison(
        runs=resolved_runs,
        steps_by_run=steps_by_run,
        metric_filters=metric_filters or None,
        include_all_params=all_params,
    )
    if unmatched_metrics:
        escaped_unmatched = ", ".join(
            rich_escape(metric) for metric in unmatched_metrics
        )
        cli_utils.warning(
            f"Requested metric(s) not found in the compared runs: "
            f"{escaped_unmatched}"
        )

    pipeline_run_display.render_run_comparison(
        comparison=comparison,
        output_format=resolved_format,
        include_all_params=all_params,
    )


@runs.group(name="wait-conditions")
def run_wait_conditions() -> None:
    """Commands for run wait conditions."""


@run_wait_conditions.command("list")
@list_options(
    RunWaitConditionFilter,
    default_columns=[
        "id",
        "name",
        "type",
        "status",
        "created",
    ],
)
def list_run_wait_conditions(
    columns: str,
    output_format: OutputFormat,
    **kwargs: Any,
) -> None:
    """List run wait conditions.

    Args:
        columns: Columns to display.
        output_format: Format for output.
        **kwargs: Additional wait condition filters.
    """
    client = Client()
    try:
        with console.status("Listing wait conditions...\n"):
            conditions = client.list_run_wait_conditions(**kwargs)
    except KeyError as err:
        cli_utils.exception(err)

    cli_utils.print_page(
        conditions,
        columns,
        output_format,
        empty_message="No wait conditions found.",
    )


@run_wait_conditions.command("resolve")
@click.argument("wait_condition_id", type=str, required=False)
@click.option(
    "--resolution",
    type=click.Choice([r.value for r in RunWaitConditionResolution]),
    required=False,
    help="Condition resolution.",
)
@click.option(
    "--result",
    type=str,
    required=False,
    help="Optional JSON result for the condition.",
)
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    default=False,
    help="Interactively review and resolve pending wait conditions.",
)
@click.option(
    "--run",
    "-r",
    "run_name_or_id",
    type=str,
    required=False,
    help="Optional run name/ID to scope interactive resolution.",
)
def resolve_wait_condition(
    wait_condition_id: Optional[str] = None,
    resolution: Optional[str] = None,
    result: Optional[str] = None,
    interactive: bool = False,
    run_name_or_id: Optional[str] = None,
) -> None:
    """Resolve run wait conditions.

    Args:
        wait_condition_id: Optional wait condition ID to resolve or review.
        resolution: Optional resolution semantic value.
        result: Optional JSON value with result.
        interactive: Whether to interactively review pending wait conditions.
        run_name_or_id: Optional run name or ID to scope interactive resolution.
    """
    if interactive:
        if resolution is not None or result is not None:
            cli_utils.error(
                "`--interactive` cannot be used with `--resolution` or "
                "`--result`."
            )
        _interactive_resolve_wait_conditions(
            wait_condition_id=wait_condition_id,
            run_name_or_id=run_name_or_id,
        )
        return

    if wait_condition_id is None:
        cli_utils.error(
            "Argument `WAIT_CONDITION_ID` is required in non-interactive mode."
        )
    if resolution is None:
        cli_utils.error(
            "Option `--resolution` is required in non-interactive mode."
        )

    resolution_enum = RunWaitConditionResolution(resolution)
    if (
        resolution_enum == RunWaitConditionResolution.ABORT
        and result is not None
    ):
        cli_utils.error("`--result` cannot be used with `--resolution abort`.")

    result_value: Optional[Any] = None
    if result:
        try:
            result_value = json.loads(result)
        except json.JSONDecodeError as e:
            cli_utils.error(f"Invalid JSON for `--result`: {e}")

    try:
        condition_id = UUID(wait_condition_id)
    except ValueError:
        cli_utils.error(f"Invalid wait condition ID: `{wait_condition_id}`.")

    try:
        Client().resolve_run_wait_condition(
            run_wait_condition_id=condition_id,
            resolution=resolution_enum,
            result=result_value,
        )
    except KeyError as err:
        cli_utils.exception(err)

    cli_utils.declare(
        f"Resolved wait condition `{wait_condition_id}` with resolution "
        f"`{resolution_enum.value}`."
    )


def _interactive_resolve_wait_conditions(
    wait_condition_id: Optional[str] = None,
    run_name_or_id: Optional[str] = None,
) -> None:
    """Interactively resolve pending wait conditions.

    Args:
        wait_condition_id: Optional wait condition ID to review.
        run_name_or_id: Optional run name or ID to narrow the resolution scope.
    """
    client = Client()
    skipped_condition_ids: set[UUID] = set()

    def _resolve_single_condition_interactively(
        condition: "RunWaitConditionResponse",
        idx: int,
        total: int,
    ) -> str:
        """Interactively handle a single wait condition.

        Args:
            condition: The wait condition to resolve.
            idx: The 1-based position of the condition in the current batch.
            total: The total number of conditions in the current batch.

        Returns:
            One of `resolved`, `skipped`, or `quit`.
        """
        run_name = condition.run.name
        run_id = condition.run.id

        click.echo("")
        click.echo(f"[{idx}/{total}] Run `{run_name}` ({run_id})")
        click.echo(f"Condition `{condition.id}` name={condition.name}")
        click.echo(
            f"Type: {condition.type.value} | Status: {condition.status}"
        )

        if condition.question:
            click.echo("\nQuestion:")
            click.echo(condition.question)

        expected_schema = condition.data_schema
        if expected_schema is not None:
            click.echo("\nExpected JSON schema:")
            click.echo(json.dumps(expected_schema, indent=2, sort_keys=True))

        while True:
            action = (
                click.prompt(
                    "\nAction [c=continue, a=abort, s=skip, q=quit]",
                    type=str,
                    default="c",
                )
                .strip()
                .lower()
            )
            if action not in {"c", "a", "s", "q"}:
                click.echo("invalid action", err=True)
                continue

            if action == "q":
                return "quit"
            if action == "s":
                return "skipped"

            resolution = (
                RunWaitConditionResolution.CONTINUE
                if action == "c"
                else RunWaitConditionResolution.ABORT
            )

            result: Optional[Any] = None
            if (
                resolution == RunWaitConditionResolution.CONTINUE
                and expected_schema is not None
            ):
                while True:
                    raw_value = click.prompt(
                        "JSON value for `result` (empty for null)",
                        type=str,
                        default="",
                        show_default=False,
                    )
                    if raw_value == "":
                        result = None
                        break
                    try:
                        result = parse_value_for_schema(
                            raw_value, expected_schema
                        )
                        break
                    except ValueError as e:
                        click.echo(f"Invalid input: {e}", err=True)

            try:
                client.resolve_run_wait_condition(
                    run_wait_condition_id=condition.id,
                    resolution=resolution,
                    result=result,
                )
                cli_utils.declare(
                    f"Resolved wait condition `{condition.id}` with resolution "
                    f"`{resolution.value}`."
                )
                return "resolved"
            except Exception as e:
                click.echo(f"Failed to resolve wait condition: {e}", err=True)

    if wait_condition_id is not None:
        try:
            condition = client.zen_store.get_run_wait_condition(
                UUID(wait_condition_id), hydrate=True
            )
        except ValueError:
            cli_utils.error(
                f"Invalid wait condition ID: `{wait_condition_id}`."
            )
        if condition.status != RunWaitConditionStatus.PENDING:
            cli_utils.error(
                f"Wait condition `{wait_condition_id}` is currently "
                f"`{condition.status.value}`, not `pending`."
            )
        _resolve_single_condition_interactively(
            condition=condition,
            idx=1,
            total=1,
        )
        return
    else:
        while True:
            page = 1
            conditions = []
            while True:
                page_result = client.list_run_wait_conditions(
                    project=client.active_project.id,
                    pipeline_run=run_name_or_id,
                    status=RunWaitConditionStatus.PENDING.value,
                    sort_by="asc:created",
                    page=page,
                    size=20,
                    hydrate=True,
                )
                conditions = [
                    condition
                    for condition in page_result.items
                    if condition.id not in skipped_condition_ids
                ]
                if conditions or page >= page_result.total_pages:
                    break
                page += 1

            if not conditions:
                if skipped_condition_ids:
                    cli_utils.declare(
                        "No additional pending wait conditions found."
                    )
                elif run_name_or_id:
                    cli_utils.declare(
                        f"No pending wait conditions found for run "
                        f"`{run_name_or_id}`."
                    )
                else:
                    cli_utils.declare("No pending wait conditions found.")
                return

            for idx, condition in enumerate(conditions, start=1):
                result = _resolve_single_condition_interactively(
                    condition=condition,
                    idx=idx,
                    total=len(conditions),
                )
                if result == "quit":
                    return
                if result == "skipped":
                    skipped_condition_ids.add(condition.id)


@runs.command("stop")
@click.argument("run_name_or_id", type=str, required=True)
@click.option(
    "--graceful",
    "-g",
    is_flag=True,
    default=False,
    help="Use graceful shutdown (default is False).",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    default=False,
    help="Don't ask for confirmation.",
)
def stop_pipeline_run(
    run_name_or_id: str,
    graceful: bool = False,
    yes: bool = False,
) -> None:
    """Stop a running pipeline.

    Args:
        run_name_or_id: The name or ID of the pipeline run to stop.
        graceful: If True, uses graceful shutdown. If False, forces immediate termination.
        yes: If set, don't ask for confirmation.
    """
    # Ask for confirmation to stop run.
    if not yes:
        action = "gracefully stop" if graceful else "force stop"
        confirmation = cli_utils.confirmation(
            f"Are you sure you want to {action} pipeline run `{run_name_or_id}`?"
        )
        if not confirmation:
            cli_utils.declare("Not stopping the pipeline run.")
            return

    # Stop run.
    try:
        run = Client().get_pipeline_run(name_id_or_prefix=run_name_or_id)
        run_utils.stop_run(run=run, graceful=graceful)
        action = "Gracefully stopped" if graceful else "Force stopped"
        cli_utils.declare(f"{action} pipeline run '{run.name}'.")
    except NotImplementedError:
        cli_utils.error(
            "The orchestrator used for this pipeline run does not support "
            f"{'gracefully' if graceful else 'forcefully'} stopping runs."
        )
    except Exception as e:
        cli_utils.error(f"Failed to stop pipeline run: {e}")


@runs.command("resume")
@click.argument("run_name_or_id", type=str, required=True)
def resume_pipeline_run(run_name_or_id: str) -> None:
    """Resume a pipeline run.

    Args:
        run_name_or_id: The name or ID of the pipeline run to resume.

    Raises:
        Exception: If resuming the pipeline run fails.
    """
    try:
        client = Client()
        run = client.get_pipeline_run(
            name_id_or_prefix=run_name_or_id,
            hydrate=True,
        )

        if run.root_run_id:
            cli_utils.error(
                "Cannot resume a child run. Resume the parent run instead: "
                f"`zenml pipeline runs resume {run.root_run_id}`"
            )

        if run.status != ExecutionStatus.PAUSED:
            cli_utils.error("Cannot resume a run that is not paused.")

        if run.active_wait_condition:
            cli_utils.error(
                "Cannot resume a run that has an active wait condition. "
                "Please resolve it before resuming the run:\n"
                "`zenml pipeline runs wait-conditions resolve "
                f"--run {run.id} --interactive`"
            )

        snapshot = run.snapshot
        if snapshot is None:
            cli_utils.error(
                "Unable to resume run because the snapshot is missing."
            )

        if not snapshot.stack:
            cli_utils.error(
                "Unable to resume run because the stack is missing."
            )

        client.zen_store.update_run(
            run_id=run.id,
            run_update=PipelineRunUpdate(
                status=ExecutionStatus.RESUMING,
                status_reason="Manual resume requested by user.",
            ),
        )
        try:
            with cli_utils.temporary_active_stack(
                stack_name_or_id=snapshot.stack.id
            ) as stack:
                stack.orchestrator.resume_run(
                    snapshot=snapshot, run=run, stack=stack
                )
        except Exception:
            client.zen_store.update_run(
                run_id=run.id,
                run_update=PipelineRunUpdate(
                    status=ExecutionStatus.PAUSED,
                    status_reason="Manual resume failed.",
                ),
            )
            raise
    except Exception as e:
        cli_utils.error(f"Failed to resume pipeline run: {e}")


@runs.command("retry")
@click.argument("run_name_or_id", type=str, required=True)
def retry_pipeline_run(run_name_or_id: str) -> None:
    """Retry a pipeline run by restarting its orchestrator run.

    Args:
        run_name_or_id: The name or ID of the pipeline run to retry.

    Raises:
        RuntimeError: If retrying the run fails.
        Exception: If retrying the pipeline run fails.
    """
    try:
        client = Client()
        run = client.get_pipeline_run(
            name_id_or_prefix=run_name_or_id,
            hydrate=True,
        )

        if run.status != ExecutionStatus.FAILED:
            cli_utils.error("Cannot retry a run that is not failed.")

        snapshot = run.snapshot
        if snapshot is None:
            cli_utils.error(
                "Unable to retry run because the snapshot is missing."
            )

        if not snapshot.stack:
            cli_utils.error(
                "Unable to retry run because the stack is missing."
            )

        if snapshot.runnable:
            try:
                client.zen_store.retry_run(run_id=run.id)
            except NotImplementedError:
                # The store cannot start runs, so the client restarts it.
                pass
            else:
                cli_utils.declare(
                    f"Retrying pipeline run `{run.name}` from the server."
                )
                return

        client.zen_store.update_run(
            run_id=run.id,
            run_update=PipelineRunUpdate(
                status=ExecutionStatus.RESUMING,
                status_reason="Manual retry requested by user.",
            ),
        )

        try:
            with cli_utils.temporary_active_stack(
                stack_name_or_id=snapshot.stack.id
            ) as stack:
                stack.orchestrator.resume_run(
                    snapshot=snapshot, run=run, stack=stack
                )
        except Exception as e:
            try:
                client.zen_store.update_run(
                    run_id=run.id,
                    run_update=PipelineRunUpdate(
                        status=ExecutionStatus.FAILED,
                        status_reason="Retry submission failed.",
                    ),
                )
            except Exception as rollback_error:
                raise RuntimeError(
                    "Retry submission failed and the run status could not be "
                    f"rolled back: {rollback_error}"
                ) from e

            raise
    except Exception as e:
        cli_utils.error(f"Failed to retry pipeline run: {e}")


@runs.command("delete")
@click.argument("run_name_or_id", type=str, required=True)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Don't ask for confirmation.",
)
def delete_pipeline_run(
    run_name_or_id: str,
    yes: bool = False,
) -> None:
    """Delete a pipeline run.

    Args:
        run_name_or_id: The name or ID of the pipeline run to delete.
        yes: If set, don't ask for confirmation.
    """
    # Ask for confirmation to delete run.
    if not yes:
        confirmation = cli_utils.confirmation(
            f"Are you sure you want to delete pipeline run `{run_name_or_id}`?"
        )
        if not confirmation:
            cli_utils.declare("Pipeline run deletion canceled.")
            return

    # Delete run.
    try:
        Client().delete_pipeline_run(
            name_id_or_prefix=run_name_or_id,
        )
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Deleted pipeline run '{run_name_or_id}'.")


@runs.command("refresh")
@click.argument("run_name_or_id", type=str, required=True)
@click.option(
    "--include-steps",
    is_flag=True,
    default=False,
    help="Also refresh the status of individual steps.",
)
def refresh_pipeline_run(
    run_name_or_id: str, include_steps: bool = False
) -> None:
    """Refresh the status of a pipeline run.

    Args:
        run_name_or_id: The name or ID of the pipeline run to refresh.
        include_steps: If True, also refresh the status of individual steps.
    """
    try:
        # Fetch and update the run
        run = Client().get_pipeline_run(name_id_or_prefix=run_name_or_id)
        run_utils.refresh_run_status(
            run=run, include_step_updates=include_steps
        )

    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(
            f"Refreshed the status of pipeline run '{run.name}'."
        )


@pipeline.group()
def builds() -> None:
    """Commands for pipeline builds."""


@builds.command("list", help="List all pipeline builds.")
@list_options(
    PipelineBuildFilter,
    default_columns=[
        "id",
        "pipeline",
        "stack",
        "zenml_version",
        "python_version",
        "checksum",
        "is_local",
    ],
)
def list_pipeline_builds(
    columns: str, output_format: OutputFormat, **kwargs: Any
) -> None:
    """List all pipeline builds for the filter.

    Args:
        columns: Columns to display in output.
        output_format: Format for output (table/json/yaml/csv/tsv).
        **kwargs: Keyword arguments to filter pipeline builds.
    """
    client = Client()
    try:
        with console.status("Listing pipeline builds...\n"):
            pipeline_builds = client.list_builds(hydrate=True, **kwargs)
    except KeyError as err:
        cli_utils.exception(err)
        return

    cli_utils.print_page(
        pipeline_builds,
        columns,
        output_format,
        empty_message="No pipeline builds found for this filter.",
    )


@builds.command("delete")
@click.argument("build_id", type=str, required=True)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Don't ask for confirmation.",
)
def delete_pipeline_build(
    build_id: str,
    yes: bool = False,
) -> None:
    """Delete a pipeline build.

    Args:
        build_id: The ID of the pipeline build to delete.
        yes: If set, don't ask for confirmation.
    """
    if not yes:
        confirmation = cli_utils.confirmation(
            f"Are you sure you want to delete pipeline build `{build_id}`?"
        )
        if not confirmation:
            cli_utils.declare("Pipeline build deletion canceled.")
            return

    try:
        Client().delete_build(build_id)
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Deleted pipeline build '{build_id}'.")


@pipeline.group()
def snapshot() -> None:
    """Commands for pipeline snapshots."""


@snapshot.command("create", help="Create a snapshot of a pipeline.")
@click.argument("source")
@click.option(
    "--name",
    "-n",
    type=str,
    required=True,
    help="The name of the snapshot.",
)
@click.option(
    "--description",
    "-d",
    type=str,
    required=False,
    help="The description of the snapshot.",
)
@click.option(
    "--replace",
    "-r",
    is_flag=True,
    required=False,
    help="Whether to replace the existing snapshot with the same name. "
    "The superseded snapshot is deleted unless something still references "
    "it, in which case it is archived (kept without a name).",
)
@click.option(
    "--tags",
    "-t",
    type=str,
    required=False,
    multiple=True,
    help="The tags to add to the snapshot.",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to configuration file for the snapshot.",
)
@click.option(
    "--stack",
    "-s",
    "stack_name_or_id",
    type=str,
    required=False,
    help="Name or ID of the stack to use for the snapshot.",
)
def create_pipeline_snapshot(
    source: str,
    name: str,
    description: Optional[str] = None,
    replace: Optional[bool] = None,
    tags: Optional[List[str]] = None,
    config_path: Optional[str] = None,
    stack_name_or_id: Optional[str] = None,
) -> None:
    """Create a snapshot of a pipeline.

    Args:
        source: Importable source resolving to a pipeline instance.
        name: Name of the snapshot.
        description: Description of the snapshot.
        tags: Tags to add to the snapshot.
        replace: Whether to replace the existing snapshot with the same name.
        config_path: Path to configuration file for the snapshot.
        stack_name_or_id: Name or ID of the stack for which the snapshot
            should be created.
    """
    if not Client().root:
        cli_utils.warning(
            "You're running the `zenml pipeline snapshot create` command "
            "without a ZenML repository. Your current working directory will "
            "be used as the source root relative to which the registered step "
            "classes will be resolved. To silence this warning, run `zenml "
            "init` at your source code root."
        )

    with cli_utils.temporary_active_stack(stack_name_or_id=stack_name_or_id):
        pipeline_instance = _import_pipeline(source=source)

        pipeline_instance = pipeline_instance.with_options(
            config_path=config_path
        )
        snapshot = pipeline_instance.create_snapshot(
            name=name,
            description=description,
            replace=replace,
            tags=tags,
        )

    cli_utils.declare(f"Created pipeline snapshot `{snapshot.name}`.")

    options = []

    if snapshot.runnable:
        options.append(
            "* run this snapshot from the dashboard or by calling "
            f"`zenml pipeline snapshot run {snapshot.id}`"
        )
    if snapshot.deployable:
        options.append(
            "* deploy this snapshot by calling "
            f"`zenml pipeline snapshot deploy {snapshot.id}`"
        )

    if options:
        cli_utils.declare("You can now:")
        cli_utils.declare("\n".join(options))


@snapshot.command("run", help="Run a snapshot.")
@click.argument("snapshot_name_or_id")
@click.option(
    "--pipeline",
    "-p",
    "pipeline_name_or_id",
    type=str,
    required=False,
    help="The name or ID of the pipeline.",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    required=False,
    help="Path to configuration file for the run.",
)
def run_snapshot(
    snapshot_name_or_id: str,
    pipeline_name_or_id: Optional[str] = None,
    config_path: Optional[str] = None,
) -> None:
    """Run a snapshot.

    Args:
        snapshot_name_or_id: The name or ID of the snapshot to run.
        pipeline_name_or_id: The name or ID of the pipeline.
        config_path: Path to configuration file for the run.
    """
    snapshot = fetch_snapshot(snapshot_name_or_id, pipeline_name_or_id)
    try:
        run = Client().trigger_pipeline(
            snapshot_name_or_id=snapshot.id,
            config_path=config_path,
        )
        cli_utils.declare(f"Started snapshot run `{run.id}`.")
    except Exception as e:
        cli_utils.error(f"Failed to run snapshot: {e}")


@snapshot.command("deploy", help="Deploy a snapshot.")
@click.argument("snapshot_name_or_id")
@click.option(
    "--pipeline",
    "-p",
    "pipeline_name_or_id",
    type=str,
    required=False,
    help="The name or ID of the pipeline.",
)
@click.option(
    "--deployment",
    "-d",
    "deployment_name_or_id",
    type=str,
    required=False,
    help="The name or ID of the deployment to use for the pipeline. If "
    "not provided, the name of the snapshot or pipeline will be used. If an "
    "existing deployment with the same name already exists, an error will be "
    "raised, unless the --update or --overtake flag is used.",
)
@click.option(
    "--update",
    "-u",
    "update",
    is_flag=True,
    default=False,
    required=False,
    help="Update the deployment with the same name if it already exists.",
)
@click.option(
    "--overtake",
    "-o",
    "overtake",
    is_flag=True,
    default=False,
    required=False,
    help="Update the deployment with the same name if it already "
    "exists, even if it is owned by a different user.",
)
@click.option(
    "--timeout",
    "-t",
    "timeout",
    type=int,
    required=False,
    default=None,
    help="Maximum time in seconds to wait for the snapshot to be deployed.",
)
def deploy_snapshot(
    snapshot_name_or_id: str,
    pipeline_name_or_id: Optional[str] = None,
    deployment_name_or_id: Optional[str] = None,
    update: bool = False,
    overtake: bool = False,
    timeout: Optional[int] = None,
) -> None:
    """Deploy a pipeline for online inference.

    Args:
        snapshot_name_or_id: The name or ID of the snapshot to deploy.
        pipeline_name_or_id: The name or ID of the pipeline.
        deployment_name_or_id: Name or ID of the deployment to use for the
            pipeline.
        update: If True, update the deployment with the same name if it
            already exists.
        overtake: If True, update the deployment with the same name if
            it already exists, even if it is owned by a different user.
        timeout: The maximum time in seconds to wait for the pipeline to be
            deployed.
    """
    snapshot = fetch_snapshot(snapshot_name_or_id, pipeline_name_or_id)

    if not deployment_name_or_id:
        deployment_name_or_id = snapshot.name or snapshot.pipeline.name

    if not deployment_name_or_id:
        cli_utils.error(
            "No deployment name or ID provided. Please provide a deployment name or ID."
        )

    client = Client()
    try:
        deployment = client.get_deployment(deployment_name_or_id)
    except KeyError:
        pass
    else:
        if (
            deployment.user
            and deployment.user.id != client.active_user.id
            and not overtake
        ):
            confirmation = cli_utils.confirmation(
                f"Deployment with name or ID '{deployment_name_or_id}' is "
                f"owned by a different user '{deployment.user.name}'.\nDo you "
                "want to continue and provision it "
                "(hint: use the --overtake flag to skip this check)?"
            )
            if not confirmation:
                cli_utils.declare("Deployment provisioning canceled.")
                return

        elif (
            not update
            and not overtake
            and not uuid_utils.is_valid_uuid(deployment_name_or_id)
        ):
            confirmation = cli_utils.confirmation(
                f"Deployment with name or ID '{deployment_name_or_id}' already "
                "exists.\n"
                "Do you want to continue and update the existing "
                "deployment "
                "(hint: use the --update flag to skip this check) ?"
            )
            if not confirmation:
                cli_utils.declare("Deployment canceled.")
                return

    with console.status(
        f"Provisioning deployment '{deployment_name_or_id}'...\n"
    ):
        try:
            deployment = Client().provision_deployment(
                name_id_or_prefix=deployment_name_or_id,
                snapshot_id=snapshot.id,
                timeout=timeout,
            )
        except KeyError as e:
            cli_utils.exception(e)
        else:
            cli_utils.declare(
                f"Provisioned deployment '{deployment_name_or_id}'."
            )
            cli_utils.pretty_print_deployment(deployment, show_secret=True)

            dashboard_url = get_deployment_url(deployment)
            if dashboard_url:
                cli_utils.declare(
                    f"\nView in the ZenML UI: [link]{dashboard_url}[/link]",
                    soft_wrap=True,
                )


@snapshot.command("list", help="List pipeline snapshots.")
@list_options(
    PipelineSnapshotFilter,
    default_columns=[
        "id",
        "name",
        "pipeline",
        "is_dynamic",
        "runnable",
        "deployable",
    ],
)
def list_pipeline_snapshots(
    columns: str, output_format: OutputFormat, **kwargs: Any
) -> None:
    """List all pipeline snapshots for the filter.

    Args:
        columns: Columns to display in output.
        output_format: Format for output (table/json/yaml/csv/tsv).
        **kwargs: Keyword arguments to filter pipeline snapshots.
    """
    # The helper returns default values for all filter fields even if not
    # explicitly provided by the user. But we only want to show named snapshots
    # by default in the CLI, so we need to explicitly set it to True in this
    # case.
    if kwargs.get("named_only") is None:
        kwargs["named_only"] = True

    client = Client()
    try:
        with console.status("Listing pipeline snapshots...\n"):
            pipeline_snapshots = client.list_snapshots(**kwargs)
    except KeyError as err:
        cli_utils.exception(err)
        return

    cli_utils.print_page(
        pipeline_snapshots,
        columns,
        output_format,
        empty_message="No pipeline snapshots found for this filter.",
    )


@snapshot.command("delete", help="Delete a pipeline snapshot.")
@click.argument("snapshot_name_or_id", type=str, required=True)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Don't ask for confirmation.",
)
def delete_pipeline_snapshot(
    snapshot_name_or_id: str, yes: bool = False
) -> None:
    """Delete a pipeline snapshot.

    Args:
        snapshot_name_or_id: The name or ID of the snapshot to delete.
        yes: If set, don't ask for confirmation.
    """
    client = Client()
    snapshot_to_delete: Union[str, UUID] = snapshot_name_or_id
    if not yes:
        try:
            snapshot_model = client.get_snapshot(
                snapshot_name_or_id,
                hydrate=False,
            )
        except KeyError as e:
            cli_utils.exception(e)
            return

        if not _confirm_snapshot_removal(
            client=client,
            snapshot=snapshot_model,
        ):
            cli_utils.declare("Snapshot deletion canceled.")
            return
        snapshot_to_delete = snapshot_model.id

    try:
        client.delete_snapshot(name_id_or_prefix=snapshot_to_delete)
    except KeyError as e:
        cli_utils.exception(e)
    else:
        cli_utils.declare(f"Deleted snapshot '{snapshot_name_or_id}'.")


@snapshot.command(
    "prune",
    help=(
        "Delete unused snapshots older than a given age. A snapshot is "
        "unused if it has no name and no pipeline run, deployment, schedule, "
        "run template, trigger, or derived snapshot references it."
    ),
)
@click.option(
    "--older-than-days",
    type=click.IntRange(min=1),
    required=True,
    help="Only delete snapshots older than this many days.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Only report how many snapshots would be deleted.",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Don't ask for confirmation.",
)
def prune_pipeline_snapshots(
    older_than_days: int, dry_run: bool = False, yes: bool = False
) -> None:
    """Delete unused snapshots older than a given age.

    Args:
        older_than_days: Only delete snapshots older than this many days.
        dry_run: If set, only report how many snapshots would be deleted.
        yes: If set, don't ask for confirmation.
    """
    client = Client()
    older_than = utc_now() - timedelta(days=older_than_days)

    if dry_run or not yes:
        eligible = client.prune_snapshots(older_than=older_than).snapshot_count
        if not eligible:
            cli_utils.declare(
                f"No unused snapshots older than {older_than_days} days found."
            )
            return

        found = (
            f"Found {eligible} unused snapshot(s) older than "
            f"{older_than_days} days"
        )
        if dry_run:
            cli_utils.declare(f"{found} that can be deleted.")
            return

        if not cli_utils.confirmation(f"{found}. Do you want to delete them?"):
            cli_utils.declare("Snapshot pruning canceled.")
            return

    result = client.prune_snapshots(older_than=older_than, apply=True)
    if result.task_id:
        cli_utils.declare(
            "The server is deleting the snapshots in the background. Search "
            f"the server logs for task ID `{result.task_id}` to follow the "
            "progress."
        )
    else:
        cli_utils.declare(f"Deleted {result.snapshot_count} snapshot(s).")
