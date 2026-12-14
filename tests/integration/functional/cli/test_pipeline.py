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
"""Test zenml pipeline CLI commands."""

import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from tests.cli_runner_utils import cli_runner
from zenml import log_metadata
from zenml.cli.cli import cli
from zenml.client import Client
from zenml.config import DockerSettings
from zenml.config.build_configuration import BuildConfiguration
from zenml.config.pipeline_run_configuration import PipelineRunConfiguration
from zenml.config.retry_config import StepRetryConfig
from zenml.models import (
    Page,
    PipelineBuildBase,
    PipelineBuildRequest,
)
from zenml.pipelines import pipeline
from zenml.stack import Stack
from zenml.steps import step
from zenml.utils.pipeline_docker_image_builder import (
    PipelineDockerImageBuilder,
)


def test_pipeline_list(clean_client_with_run):
    """Test that zenml pipeline list does not fail."""
    runner = cli_runner()
    list_command = cli.commands["pipeline"].commands["list"]
    result = runner.invoke(list_command)
    assert result.exit_code == 0


def test_pipeline_delete(clean_client_with_run: Client):
    """Test that zenml pipeline delete works as expected."""
    existing_pipelines = clean_client_with_run.list_pipelines()
    assert len(existing_pipelines) == 1
    pipeline_name = existing_pipelines[0].name
    runner = cli_runner()
    delete_command = cli.commands["pipeline"].commands["delete"]
    result = runner.invoke(delete_command, [pipeline_name, "-y"])
    assert result.exit_code == 0

    # Ensure the specific pipeline no longer exists
    with pytest.raises(KeyError):
        clean_client_with_run.get_pipeline(name_id_or_prefix=pipeline_name)

    # Ensure there are no other pipelines after deletion
    updated_pipelines = clean_client_with_run.list_pipelines()
    assert len(updated_pipelines) == 0

    # Ensure pipeline deletion cascades pipeline runs and snapshots
    updated_snapshots = clean_client_with_run.list_snapshots(named_only=False)
    assert len(updated_snapshots) == 0
    updated_runs = clean_client_with_run.list_pipeline_runs()
    assert len(updated_runs) == 0


def test_pipeline_run_list(clean_client_with_run):
    """Test that zenml pipeline runs list does not fail."""
    runner = cli_runner()
    list_command = cli.commands["pipeline"].commands["runs"].commands["list"]
    result = runner.invoke(list_command)
    assert result.exit_code == 0


def test_pipeline_run_list_returns_newest_first(clean_client_with_run: Client):
    """Test that pipeline runs are listed newest-first by default."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    pipeline_id = pipeline_instance.register().id

    # Create two runs
    assert (
        runner.invoke(run_command, [pipeline_instance_source]).exit_code == 0
    )
    assert (
        runner.invoke(run_command, [pipeline_instance_source]).exit_code == 0
    )

    # List only the most recent run through the real CLI entrypoint. The
    # in-process Click runner can miss output that intentionally bypasses
    # redirected stdout to keep command output pipeable for users.
    result = subprocess.run(
        [
            "zenml",
            "pipeline",
            "runs",
            "list",
            "--pipeline_id",
            str(pipeline_id),
            "--size",
            "1",
            "--columns",
            "name",
        ],
        capture_output=True,
        env={**os.environ, "ZENML_DISABLE_PAGER": "1"},
        text=True,
    )
    assert result.returncode == 0

    newest_run = Client().list_pipeline_runs(pipeline_id=pipeline_id)[0]
    assert newest_run.name in result.stdout


def test_pipeline_run_delete(clean_client_with_run):
    """Test that zenml pipeline runs delete works as expected."""
    existing_runs = clean_client_with_run.list_pipeline_runs()
    assert len(existing_runs) == 1
    run_name = existing_runs[0].name
    runner = cli_runner()
    delete_command = (
        cli.commands["pipeline"].commands["runs"].commands["delete"]
    )
    result = runner.invoke(delete_command, [run_name, "-y"])
    assert result.exit_code == 0
    with pytest.raises(KeyError):
        clean_client_with_run.get_pipeline_run(run_name)
    existing_runs = clean_client_with_run.list_pipeline_runs()
    assert len(existing_runs) == 0


def test_pipeline_schedule_list(clean_client_with_scheduled_run):
    """Test that `zenml pipeline schedules list` does not fail."""
    runner = cli_runner()
    list_command = (
        cli.commands["pipeline"].commands["schedule"].commands["list"]
    )
    result = runner.invoke(list_command)
    assert result.exit_code == 0


def test_pipeline_schedule_delete(clean_client_with_scheduled_run):
    """Test that `zenml pipeline schedules delete` works as expected."""

    existing_schedules = clean_client_with_scheduled_run.list_schedules()
    assert len(existing_schedules) == 1
    schedule_name = existing_schedules[0].name
    runner = cli_runner()
    delete_command = (
        cli.commands["pipeline"].commands["schedule"].commands["delete"]
    )
    result = runner.invoke(delete_command, [schedule_name, "-y"])
    assert result.exit_code == 0
    assert clean_client_with_scheduled_run.get_schedule(
        schedule_name, is_archived=True
    ).is_archived
    existing_schedules = clean_client_with_scheduled_run.list_schedules(
        active=False, is_archived=True
    )
    assert len(existing_schedules) == 1

    assert existing_schedules.items[0].name.startswith(schedule_name)
    assert existing_schedules.items[0].name != schedule_name

    existing_schedules = clean_client_with_scheduled_run.list_schedules()
    assert len(existing_schedules) == 0


@step
def s() -> None:
    pass


@pipeline
def pipeline_instance():
    s()


# Use the step module here as the pipeline decorator does not create a class
# in the target module
pipeline_instance_source = f"{s.__module__}.pipeline_instance"


def test_pipeline_registration_without_repo(clean_client):
    """Tests that the register command outside a repo works."""
    runner = cli_runner()
    register_command = cli.commands["pipeline"].commands["register"]

    result = runner.invoke(register_command, [pipeline_instance_source])
    assert result.exit_code == 0


def test_pipeline_registration_with_repo(clean_client: "Client"):
    """Tests the register command inside a repo."""
    runner = cli_runner()
    register_command = cli.commands["pipeline"].commands["register"]

    # Invalid source string
    result = runner.invoke(register_command, ["INVALID_SOURCE"])
    assert result.exit_code == 1

    # Invalid module
    result = runner.invoke(
        register_command, ["invalid_module.pipeline_instance"]
    )
    assert result.exit_code == 1

    # Not a pipeline instance
    result = runner.invoke(
        register_command, [f"{pipeline_instance.__module__}.step_instace"]
    )
    assert result.exit_code == 1

    # Correct source
    result = runner.invoke(register_command, [pipeline_instance_source])
    assert result.exit_code == 0
    assert clean_client.list_pipelines(name="pipeline_instance").total == 1


def test_pipeline_build_without_repo(clean_client):
    """Tests that the build command outside a repo works."""
    runner = cli_runner()
    build_command = cli.commands["pipeline"].commands["build"]

    result = runner.invoke(build_command, [pipeline_instance_source])
    assert result.exit_code == 0


def test_pipeline_build_with_invalid_pipeline_source__fails(
    clean_client: "Client",
):
    """Tests that the build command fails if the pipeline source is invalid."""
    runner = cli_runner()
    build_command = cli.commands["pipeline"].commands["build"]

    # name of unregistered pipeline
    assert (
        runner.invoke(build_command, ["nonexistent_module.pipeline"]).exit_code
        == 1
    )


def test_pipeline_build_writes_output_file(
    clean_client: "Client", mocker, tmp_path
):
    """Tests that the build command writes the build to the given output
    path if given."""
    build_config = BuildConfiguration(key="key", settings=DockerSettings())
    mocker.patch.object(
        Stack, "get_docker_builds", return_value=[build_config]
    )
    mocker.patch.object(
        PipelineDockerImageBuilder,
        "build_docker_image",
        return_value=("image_name", "", ""),
    )

    runner = cli_runner()
    build_command = cli.commands["pipeline"].commands["build"]

    output_path = str(tmp_path / "output.yaml")
    result = runner.invoke(
        build_command, [pipeline_instance_source, "--output", output_path]
    )
    assert result.exit_code == 0

    build_output = PipelineBuildBase.from_yaml(output_path)
    assert build_output.is_local is True
    assert len(build_output.images) == 1
    assert build_output.images["key"].image == "image_name"


def test_pipeline_build_doesnt_write_output_file_if_no_build_needed(
    clean_client: "Client", mocker, tmp_path
):
    """Tests that the build command doesn't write to the given output path
    if no build was needed for the pipeline."""
    mocker.patch.object(Stack, "get_docker_builds", return_value=[])

    runner = cli_runner()
    build_command = cli.commands["pipeline"].commands["build"]

    output_path = tmp_path / "output.yaml"
    result = runner.invoke(
        build_command, [pipeline_instance_source, "--output", str(output_path)]
    )
    assert result.exit_code == 0
    assert not output_path.exists()


def test_pipeline_build_with_config_file(
    clean_client: "Client", mocker, tmp_path
):
    """Tests that the build command works with a config file."""
    mock_get_docker_builds = mocker.patch.object(
        Stack, "get_docker_builds", return_value=[]
    )

    runner = cli_runner()
    build_command = cli.commands["pipeline"].commands["build"]

    config_path = tmp_path / "config.yaml"
    config = PipelineRunConfiguration(
        settings={"docker": DockerSettings(parent_image="custom_parent_image")}
    )
    config_path.write_text(config.yaml())

    result = runner.invoke(
        build_command, [pipeline_instance_source, "--config", str(config_path)]
    )
    assert result.exit_code == 0

    _, call_kwargs = mock_get_docker_builds.call_args
    assert (
        call_kwargs["snapshot"]
        .pipeline_configuration.settings["docker"]
        .parent_image
        == "custom_parent_image"
    )


def test_pipeline_build_with_different_stack(clean_client: "Client", mocker):
    """Tests that the build command works with a different stack."""
    build_config = BuildConfiguration(key="key", settings=DockerSettings())
    mocker.patch.object(
        Stack, "get_docker_builds", return_value=[build_config]
    )
    mocker.patch.object(
        PipelineDockerImageBuilder,
        "build_docker_image",
        return_value=("image_name", "", ""),
    )

    components = {
        key: components[0].id
        for key, components in Client().active_stack_model.components.items()
    }
    new_stack = Client().create_stack(name="new", components=components)

    runner = cli_runner()
    build_command = cli.commands["pipeline"].commands["build"]

    pipeline_id = pipeline_instance.register().id

    result = runner.invoke(
        build_command, [pipeline_instance_source, "--stack", str(new_stack.id)]
    )
    assert result.exit_code == 0

    builds = Client().list_builds(pipeline_id=pipeline_id)
    assert len(builds) == 1
    assert builds[0].stack.id == new_stack.id


def test_pipeline_run_without_repo(clean_client):
    """Tests that the run command outside a repo works."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    result = runner.invoke(run_command, [pipeline_instance_source])
    assert result.exit_code == 0


def test_pipeline_run_with_wrong_source_fails(clean_client: "Client"):
    """Tests that the run command fails if the pipeline source is invalid."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]
    # name of unregistered pipeline
    assert (
        runner.invoke(run_command, ["nonexistent_module.pipeline"]).exit_code
        == 1
    )


def test_pipeline_run_with_config_file(clean_client: "Client", tmp_path):
    """Tests that the run command works with a run config file."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    pipeline_id = pipeline_instance.register().id

    config_path = tmp_path / "config.yaml"
    run_config = PipelineRunConfiguration(run_name="custom_run_name")
    config_path.write_text(run_config.yaml())

    result = runner.invoke(
        run_command, [pipeline_instance_source, "--config", str(config_path)]
    )
    assert result.exit_code == 0

    runs = Client().list_pipeline_runs(pipeline_id=pipeline_id)
    assert len(runs) == 1
    assert runs[0].name == "custom_run_name"


def test_pipeline_run_with_different_stack(clean_client: "Client"):
    """Tests that the run command works with a different stack."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    pipeline_id = pipeline_instance.register().id

    components = {
        key: components[0].id
        for key, components in Client().active_stack_model.components.items()
    }
    new_stack = Client().create_stack(name="new", components=components)

    result = runner.invoke(
        run_command, [pipeline_instance_source, "--stack", str(new_stack.id)]
    )
    assert result.exit_code == 0

    runs = Client().list_pipeline_runs(pipeline_id=pipeline_id)
    assert len(runs) == 1
    assert runs[0].stack.id == new_stack.id


def test_pipeline_run_with_invalid_build_id_fails(clean_client: "Client"):
    """Tests that the run command with an invalid build id fails."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    pipeline_instance.register().id

    result = runner.invoke(
        run_command, [pipeline_instance_source, "--build", "not_a_build_id"]
    )
    assert result.exit_code == 1

    # not a registered build ID
    result = runner.invoke(
        run_command, [pipeline_instance_source, "--build", str(uuid4())]
    )
    assert result.exit_code == 1


def test_pipeline_run_with_custom_build_id(clean_client: "Client"):
    """Tests that the run command works with a custom build id."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    pipeline_id = pipeline_instance.register().id

    request = PipelineBuildRequest(
        user=Client().active_user.id,
        project=Client().active_project.id,
        is_local=True,
        contains_code=True,
        images={},
    )
    build = Client().zen_store.create_build(request)

    result = runner.invoke(
        run_command, [pipeline_instance_source, "--build", str(build.id)]
    )
    assert result.exit_code == 0

    runs = Client().list_pipeline_runs(pipeline_id=pipeline_id)
    assert len(runs) == 1
    assert runs[0].build.id == build.id


def test_pipeline_run_with_custom_build_file(clean_client: "Client", tmp_path):
    """Tests that the run command works with a custom build file."""
    runner = cli_runner()
    run_command = cli.commands["pipeline"].commands["run"]

    pipeline_id = pipeline_instance.register().id

    build_path = tmp_path / "build.yaml"
    build = PipelineBuildBase(
        is_local=True,
        contains_code=True,
        images={"my_key": {"image": "image_name"}},
    )
    build_path.write_text(build.yaml())

    result = runner.invoke(
        run_command, [pipeline_instance_source, "--build", str(build_path)]
    )
    assert result.exit_code == 0

    runs = Client().list_pipeline_runs(pipeline_id=pipeline_id)
    assert len(runs) == 1
    assert runs[0].build.images == build.images
    assert runs[0].build.is_local == build.is_local


def test_pipeline_build_list(clean_client: "Client"):
    """Test that `zenml pipeline builds list` does not fail."""
    runner = cli_runner()
    list_command = cli.commands["pipeline"].commands["builds"].commands["list"]
    assert runner.invoke(list_command).exit_code == 0

    request = PipelineBuildRequest(
        user=clean_client.active_user.id,
        project=clean_client.active_project.id,
        images={},
        is_local=False,
        contains_code=True,
    )
    clean_client.zen_store.create_build(request)

    assert runner.invoke(list_command).exit_code == 0


def test_pipeline_build_delete(clean_client: "Client"):
    """Test that `zenml pipeline builds delete` works as expected."""
    request = PipelineBuildRequest(
        user=clean_client.active_user.id,
        project=clean_client.active_project.id,
        images={},
        is_local=False,
        contains_code=True,
    )
    build_id = clean_client.zen_store.create_build(request).id

    runner = cli_runner()
    delete_command = (
        cli.commands["pipeline"].commands["builds"].commands["delete"]
    )
    result = runner.invoke(delete_command, [str(build_id), "-y"])
    assert result.exit_code == 0

    with pytest.raises(KeyError):
        clean_client.get_build(str(build_id))

    # this now fails because the build doesn't exist anymore
    assert runner.invoke(delete_command, [str(build_id), "-y"]).exit_code == 1


def test_pipeline_snapshot_delete(clean_client: "Client", mocker):
    """Test that `zenml pipeline snapshots delete` works as expected."""
    snapshot_id = pipeline_instance.create_snapshot(name="test_snapshot").id
    trigger_lookup = mocker.patch.object(Client, "list_snapshot_triggers")
    runner = cli_runner()
    delete_command = (
        cli.commands["pipeline"].commands["snapshot"].commands["delete"]
    )
    result = runner.invoke(delete_command, [str(snapshot_id), "-y"])
    assert result.exit_code == 0
    trigger_lookup.assert_not_called()
    with pytest.raises(KeyError):
        clean_client.get_snapshot(str(snapshot_id))


def test_pipeline_snapshot_delete_warns_about_attached_triggers(
    clean_client: "Client", mocker
):
    """Test that snapshot deletion warns about attached triggers."""
    snapshot = pipeline_instance.create_snapshot(name="attached_snapshot")
    active_trigger = clean_client.create_schedule_trigger(
        name="active-trigger",
        active=True,
        cron_expression="* * * * *",
    )
    inactive_trigger = clean_client.create_schedule_trigger(
        name="inactive-trigger",
        active=False,
        cron_expression="* * * * *",
    )
    trigger_page = Page(
        index=1,
        max_size=20,
        total_pages=1,
        total=2,
        items=[active_trigger, inactive_trigger],
    )
    trigger_lookup = mocker.patch.object(
        Client,
        "list_snapshot_triggers",
        return_value=trigger_page,
    )
    delete_snapshot = mocker.patch.object(Client, "delete_snapshot")

    runner = cli_runner()
    delete_command = (
        cli.commands["pipeline"].commands["snapshot"].commands["delete"]
    )
    result = runner.invoke(delete_command, [str(snapshot.id)], input="n\n")

    assert result.exit_code == 0
    assert "active-trigger" in result.output
    assert "inactive-trigger" in result.output
    assert "remove these trigger attachments" in " ".join(
        result.output.split()
    )
    trigger_lookup.assert_called_once_with(
        snapshot_id=snapshot.id,
        project=snapshot.project_id,
        hydrate=False,
    )
    delete_snapshot.assert_not_called()

    trigger_lookup.reset_mock()
    result = runner.invoke(delete_command, [snapshot.name], input="y\n")

    assert result.exit_code == 0
    trigger_lookup.assert_called_once_with(
        snapshot_id=snapshot.id,
        project=snapshot.project_id,
        hydrate=False,
    )
    delete_snapshot.assert_called_once_with(
        name_id_or_prefix=snapshot.id,
    )


@step(enable_cache=False)
def _describe_compare_train_step(lr: float, seed: int = 7) -> float:
    loss = round(lr * 2.5, 4)
    log_metadata(metadata={"loss": loss})
    return loss


@step(enable_cache=False)
def _describe_compare_eval_step(loss: float) -> float:
    accuracy = round(1.0 - loss, 4)
    log_metadata(metadata={"accuracy": accuracy})
    return accuracy


@pipeline
def _describe_compare_pipeline(lr: float = 0.1, seed: int = 7) -> None:
    loss = _describe_compare_train_step(lr=lr, seed=seed)
    _describe_compare_eval_step(loss=loss)


def test_pipeline_run_describe_and_compare(clean_client: Client) -> None:
    """Test `zenml pipeline runs describe` and `compare` end-to-end."""
    run1 = _describe_compare_pipeline.with_options(tags=["baseline"])(
        lr=0.1, seed=7
    )
    run2 = _describe_compare_pipeline.with_options(tags=["tuned"])(
        lr=0.02, seed=7
    )

    zenml_bin = str(Path(sys.executable).parent / "zenml")
    env = {
        **os.environ,
        "ZENML_DISABLE_PAGER": "1",
        "NO_COLOR": "1",
    }

    # 1. `describe -o json` returns structured run, step metadata, and artifact URIs.
    desc_json_res = subprocess.run(
        [
            zenml_bin,
            "pipeline",
            "runs",
            "describe",
            str(run1.id),
            "-o",
            "json",
        ],
        capture_output=True,
        env=env,
        text=True,
    )
    assert desc_json_res.returncode == 0, desc_json_res.stderr
    desc_payload = json.loads(desc_json_res.stdout)
    assert desc_payload["id"] == str(run1.id)
    assert desc_payload["status"] == "completed"
    assert desc_payload["tags"] == ["baseline"]
    assert desc_payload["parameters"] == {"lr": 0.1, "seed": 7}
    assert len(desc_payload["steps"]) == 2
    step_by_name = {s["name"]: s for s in desc_payload["steps"]}
    assert step_by_name["_describe_compare_train_step"]["run_metadata"][
        "loss"
    ] == pytest.approx(0.25)
    assert step_by_name["_describe_compare_eval_step"]["run_metadata"][
        "accuracy"
    ] == pytest.approx(0.75)
    train_outputs = step_by_name["_describe_compare_train_step"]["outputs"]
    assert train_outputs
    first_artifact = next(iter(train_outputs.values()))[0]
    assert first_artifact["id"]
    assert first_artifact["uri"]

    # 2. `describe -o table` emits table content to stdout (pipeable).
    desc_table_res = subprocess.run(
        [zenml_bin, "pipeline", "runs", "describe", run1.name, "-o", "table"],
        capture_output=True,
        env=env,
        text=True,
    )
    assert desc_table_res.returncode == 0, desc_table_res.stderr
    assert run1.name in desc_table_res.stdout
    assert "_describe_compare_train_step" in desc_table_res.stdout
    assert "_describe_compare_eval_step" in desc_table_res.stdout

    # 3. `compare <run1> <run2> --metrics accuracy,[/missing] -o json` diffs
    # params (deduplicating forwarded step params), filters metrics, and
    # survives markup-like unmatched metric names without crashing.
    cmp_json_res = subprocess.run(
        [
            zenml_bin,
            "pipeline",
            "runs",
            "compare",
            str(run1.id),
            str(run2.id),
            "--metrics",
            "accuracy,[/missing]",
            "-o",
            "json",
        ],
        capture_output=True,
        env=env,
        text=True,
    )
    assert cmp_json_res.returncode == 0, cmp_json_res.stderr
    cmp_payload = json.loads(cmp_json_res.stdout)
    assert [r["id"] for r in cmp_payload["runs"]] == [
        str(run1.id),
        str(run2.id),
    ]
    assert cmp_payload["differing_parameter_keys"] == ["lr"]
    assert cmp_payload["parameter_keys"] == ["lr"]
    assert cmp_payload["metric_keys"] == [
        "_describe_compare_eval_step::accuracy"
    ]
    assert cmp_payload["runs"][0]["metrics"][
        "_describe_compare_eval_step::accuracy"
    ] == pytest.approx(0.75)
    assert cmp_payload["runs"][1]["metrics"][
        "_describe_compare_eval_step::accuracy"
    ] == pytest.approx(0.95)

    # 4. `compare --pipeline <name> --last 2 -o csv` emits tidy chronological rows.
    cmp_csv_res = subprocess.run(
        [
            zenml_bin,
            "pipeline",
            "runs",
            "compare",
            "--pipeline",
            "_describe_compare_pipeline",
            "--last",
            "2",
            "-o",
            "csv",
        ],
        capture_output=True,
        env=env,
        text=True,
    )
    assert cmp_csv_res.returncode == 0, cmp_csv_res.stderr
    csv_rows = list(csv.DictReader(io.StringIO(cmp_csv_res.stdout)))
    assert len(csv_rows) == 2
    assert [row["id"] for row in csv_rows] == [str(run1.id), str(run2.id)]
    assert float(csv_rows[0]["param.lr"]) == pytest.approx(0.1)
    assert float(csv_rows[1]["param.lr"]) == pytest.approx(0.02)
    assert float(
        csv_rows[1]["metric._describe_compare_eval_step::accuracy"]
    ) == pytest.approx(0.95)

    # 5. `compare --pipeline <name> --last 2 -o table` emits table to stdout.
    cmp_table_res = subprocess.run(
        [
            zenml_bin,
            "pipeline",
            "runs",
            "compare",
            "--pipeline",
            "_describe_compare_pipeline",
            "--last",
            "2",
            "-o",
            "table",
        ],
        capture_output=True,
        env=env,
        text=True,
    )
    assert cmp_table_res.returncode == 0, cmp_table_res.stderr
    assert str(run1.id)[:8] in cmp_table_res.stdout
    assert str(run2.id)[:8] in cmp_table_res.stdout
    assert "param lr" in cmp_table_res.stdout
    assert "0.75" in cmp_table_res.stdout
    assert "0.95" in cmp_table_res.stdout


_RETRY_TEST_ATTEMPTS = {"count": 0}


@step(
    enable_cache=False,
    retry=StepRetryConfig(max_retries=1, delay=0, backoff=1),
)
def _flaky_describe_step() -> int:
    _RETRY_TEST_ATTEMPTS["count"] += 1
    if _RETRY_TEST_ATTEMPTS["count"] == 1:
        log_metadata(metadata={"stale_attempt_metric": 999})
        raise RuntimeError("transient failure on attempt 1")
    log_metadata(metadata={"final_metric": 42})
    return 42


@pipeline
def _flaky_describe_pipeline() -> None:
    _flaky_describe_step()


def test_pipeline_run_describe_excludes_retried_step_attempts(
    clean_client: Client,
) -> None:
    """Verify `describe` excludes failed retried step attempts and metadata."""
    _RETRY_TEST_ATTEMPTS["count"] = 0
    run = _flaky_describe_pipeline()

    zenml_bin = str(Path(sys.executable).parent / "zenml")
    env = {
        **os.environ,
        "ZENML_DISABLE_PAGER": "1",
        "NO_COLOR": "1",
    }
    res = subprocess.run(
        [zenml_bin, "pipeline", "runs", "describe", str(run.id), "-o", "json"],
        capture_output=True,
        env=env,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert len(payload["steps"]) == 1
    step_meta = payload["steps"][0]["run_metadata"]
    assert step_meta == {"final_metric": 42}
    assert "stale_attempt_metric" not in step_meta
