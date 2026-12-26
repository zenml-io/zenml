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

import sys
from string import ascii_lowercase
from typing import Any, Tuple
from unittest import mock
from unittest.mock import ANY
from uuid import uuid4

import pytest
from typing_extensions import Annotated

from zenml.config.compiler import Compiler
from zenml.config.pipeline_configurations import PipelineConfiguration
from zenml.config.source import Source
from zenml.config.step_configurations import Step, StepConfiguration
from zenml.enums import ExecutionStatus, SorterOps
from zenml.models import Page, PipelineRequest
from zenml.orchestrators import cache_utils
from zenml.pipelines.pipeline_definition import Pipeline
from zenml.steps import step
from zenml.steps.base_step import BaseStep
from zenml.steps.step_invocation import StepInvocation


def _compile_step(step: BaseStep) -> Step:
    from zenml.client import Client

    pipeline = Pipeline(name="test_pipeline", entrypoint=lambda: None)
    invocation = StepInvocation(
        id="",
        step=step,
        input_artifacts={},
        external_artifacts={},
        model_artifacts_or_metadata={},
        client_lazy_loaders={},
        parameters={},
        default_parameters={},
        upstream_steps=set(),
        pipeline=pipeline,
    )

    pipeline._configuration = PipelineConfiguration(name="")

    compiler = Compiler()
    return compiler._compile_step_invocation(
        invocation=invocation,
        stack=Client().active_stack,
        step_config=None,
        pipeline=pipeline,
    )


@step
def _cache_test_step() -> Tuple[
    Annotated[str, "output_1"], Annotated[str, "output_2"]
]:
    return "Hello World", 42


@pytest.fixture
def generate_cache_key_kwargs(
    local_artifact_store, sample_step_run_input_response
):
    """Returns a dictionary of inputs for the cache key generation."""
    return {
        "step": _compile_step(_cache_test_step),
        "input_artifacts": {"input_1": [sample_step_run_input_response]},
        "artifact_store": local_artifact_store,
        "project_id": uuid4(),
    }


def test_generate_cache_key_is_deterministic(generate_cache_key_kwargs):
    """Check that the cache key does not change if the inputs are the same."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 == key_2


def test_generate_cache_key_considers_project_id(generate_cache_key_kwargs):
    """Check that the cache key changes if the project ID changes."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["project_id"] = uuid4()
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_artifact_store_id(
    generate_cache_key_kwargs,
):
    """Check that the cache key changes if the artifact store ID changes."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["artifact_store"].id = uuid4()
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_artifact_store_path(
    generate_cache_key_kwargs, mocker
):
    """Check that the cache key changes if the artifact store path changes."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    mock_path = mock.PropertyMock(return_value="new/path")
    mocker.patch.object(
        type(generate_cache_key_kwargs["artifact_store"]),
        "path",
        new_callable=mock_path,
    )
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_step_source(generate_cache_key_kwargs):
    """Check that the cache key changes if the step source changes."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["step"].spec.model_config["frozen"] = False
    generate_cache_key_kwargs["step"].spec.source = Source.from_import_path(
        "some.new.source"
    )
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_step_parameters(
    generate_cache_key_kwargs,
):
    """Check that the cache key changes if the step parameters change."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["step"].config.model_config["frozen"] = False
    generate_cache_key_kwargs["step"].config.parameters = {"new_param": 42}
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


@pytest.fixture(params=["static", "dynamic"])
def cache_key_for_parameter(request, generate_cache_key_kwargs):
    """Returns a function that generates the cache key for a parameter value.

    Static pipelines compute the key from the stored step configuration,
    dynamic pipelines from the one in memory.
    """
    step_ = generate_cache_key_kwargs["step"]

    def _cache_key_for_parameter(value: Any) -> str:
        config = step_.config.model_copy(
            update={"parameters": {"param": value}}
        )
        if request.param == "static":
            config = StepConfiguration.model_validate_json(
                config.model_dump_json()
            )
        kwargs = {
            **generate_cache_key_kwargs,
            "step": step_.model_copy(update={"config": config}),
        }
        return cache_utils.generate_cache_key(**kwargs)

    return _cache_key_for_parameter


def test_generate_cache_key_does_not_depend_on_set_order(
    cache_key_for_parameter,
):
    """Check that equal sets as step parameters lead to the same cache key."""
    letters = set(ascii_lowercase)
    # A set does not shrink, so this equal set iterates in another order
    numbers = {str(i) for i in range(1000)}
    reordered = letters | numbers
    reordered -= numbers
    assert reordered == letters and list(reordered) != list(letters)

    key = cache_key_for_parameter({"nested": [letters]})
    assert key == cache_key_for_parameter({"nested": [reordered]})
    assert key != cache_key_for_parameter({"nested": [letters - {"a"}]})


def test_generate_cache_key_is_unchanged_for_sets_of_numbers(
    cache_key_for_parameter,
):
    """Check that sets of numbers keep the cache key of previous versions."""
    years = {2023, 2024, 2025}
    assert list(years) != sorted(years)

    # Previous versions hashed the text of the set, or of the stored list
    assert cache_key_for_parameter(years) in (
        cache_key_for_parameter(str(years)),
        cache_key_for_parameter(str(list(years))),
    )


def test_generate_cache_key_considers_input_artifact_ids(
    generate_cache_key_kwargs,
):
    """Check that the cache key changes if the input artifacts change."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["input_artifacts"]["input_1"][0].id = uuid4()
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_input_artifact_content_hash(
    generate_cache_key_kwargs,
):
    """Check that the cache key changes if the input artifacts change."""
    generate_cache_key_kwargs["input_artifacts"]["input_1"][
        0
    ].body.content_hash = "old_content_hash"
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["input_artifacts"]["input_1"][
        0
    ].body.content_hash = "new_content_hash"
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_file_dependencies(
    generate_cache_key_kwargs,
    clean_client_with_repo,
):
    """Check that the cache key changes if the file dependencies change."""
    with open("file_dependency.txt", "w") as f:
        f.write("before")
    generate_cache_key_kwargs["step"].config.cache_policy.file_dependencies = [
        "file_dependency.txt"
    ]
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)

    with open("file_dependency.txt", "w") as f:
        f.write("after")
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_source_dependencies(
    generate_cache_key_kwargs,
    clean_client_with_repo,
):
    """Check that the cache key changes if the source dependencies change."""
    module_name = str(uuid4())
    with open(f"{module_name}.py", "w") as f:
        f.write("def f():\n  return 1")
    generate_cache_key_kwargs[
        "step"
    ].config.cache_policy.source_dependencies = [
        Source.from_import_path(f"{module_name}.f")
    ]
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    del sys.modules[module_name]
    with open(f"{module_name}.py", "w") as f:
        f.write("def f():\n  return 1 # comment")
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2
    del sys.modules[module_name]


def test_generate_cache_key_considers_cache_func(
    generate_cache_key_kwargs,
    clean_client_with_repo,
):
    """Check that the cache key changes if the cache func changes."""
    module_name = str(uuid4())
    with open(f"{module_name}.py", "w") as f:
        f.write("def f():\n  return 'before'")
    generate_cache_key_kwargs[
        "step"
    ].config.cache_policy.cache_func = Source.from_import_path(
        f"{module_name}.f"
    )
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)

    del sys.modules[module_name]
    with open(f"{module_name}.py", "w") as f:
        f.write("def f():\n  return 'after'")
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2
    del sys.modules[module_name]


def test_generate_cache_key_considers_output_artifacts(
    generate_cache_key_kwargs,
):
    """Check that the cache key changes if the output artifacts change."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["step"].config.model_config["frozen"] = False
    generate_cache_key_kwargs["step"].config.outputs.pop("output_1")
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_generate_cache_key_considers_caching_parameters(
    generate_cache_key_kwargs,
):
    """Check that the cache key changes if the caching parameters change."""
    key_1 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    generate_cache_key_kwargs["step"].config.model_config["frozen"] = False
    generate_cache_key_kwargs["step"].config.caching_parameters = {
        "Aria hates caching": False
    }
    key_2 = cache_utils.generate_cache_key(**generate_cache_key_kwargs)
    assert key_1 != key_2


def test_fetching_cached_step_run_queries_cache_candidates(
    mocker, create_step_run
):
    """Tests fetching a cached step run."""
    mock_list_run_steps = mocker.patch(
        "zenml.client.Client.list_run_steps",
        return_value=Page(
            index=1,
            max_size=1,
            total_pages=1,
            total=0,
            items=[],
        ),
    )

    assert cache_utils.get_cached_step_run(cache_key="cache_key") is None

    cache_candidate = create_step_run()

    mock_list_run_steps = mocker.patch(
        "zenml.client.Client.list_run_steps",
        return_value=Page(
            index=1,
            max_size=1,
            total_pages=1,
            total=1,
            items=[cache_candidate],
        ),
    )

    cached_step = cache_utils.get_cached_step_run(cache_key="cache_key")
    assert cached_step == cache_candidate
    mock_list_run_steps.assert_called_with(
        project=ANY,
        cache_key="cache_key",
        cache_expired=False,
        status=ExecutionStatus.COMPLETED,
        sort_by=f"{SorterOps.DESCENDING}:created",
        size=1,
        hydrate=True,
    )


def test_fetching_cached_step_run_uses_latest_candidate(
    clean_client,
    sample_pipeline_snapshot_request_model,
    sample_pipeline_run_request_model,
    sample_step_request_model,
):
    """Tests that the latest step run with the same cache key is used for
    caching."""
    pipeline = clean_client.zen_store.create_pipeline(
        PipelineRequest(
            name="sample_pipeline",
            project=clean_client.active_project.id,
        )
    )
    sample_step_request_model.cache_key = "cache_key"
    sample_step_request_model.project = clean_client.active_project.id
    sample_pipeline_snapshot_request_model.project = (
        clean_client.active_project.id
    )
    sample_pipeline_snapshot_request_model.stack = clean_client.active_stack.id
    sample_pipeline_snapshot_request_model.pipeline = pipeline.id
    sample_pipeline_run_request_model.project = clean_client.active_project.id

    sample_step = Step.model_validate(
        {
            "spec": {
                "source": "module.step_class",
                "upstream_steps": [],
                "inputs": {},
            },
            "config": {"name": "sample_step"},
        }
    )
    sample_pipeline_snapshot_request_model.step_configurations = {
        "sample_step": sample_step
    }

    # Create a pipeline snapshot, pipeline run and step run
    snapshot_response = clean_client.zen_store.create_snapshot(
        sample_pipeline_snapshot_request_model
    )
    sample_pipeline_run_request_model.snapshot = snapshot_response.id

    run, created = clean_client.zen_store.get_or_create_run(
        sample_pipeline_run_request_model
    )

    assert created

    sample_step_request_model.pipeline_run_id = run.id

    response_1 = clean_client.zen_store.create_run_step(
        sample_step_request_model
    )

    # Create another snapshot, pipeline run and step run, with the same cache key
    snapshot_response = clean_client.zen_store.create_snapshot(
        sample_pipeline_snapshot_request_model
    )
    sample_pipeline_run_request_model.snapshot = snapshot_response.id

    sample_pipeline_run_request_model.name = "new_run_name"
    new_run, created = clean_client.zen_store.get_or_create_run(
        sample_pipeline_run_request_model
    )
    assert created

    sample_step_request_model.pipeline_run_id = new_run.id

    response_2 = clean_client.zen_store.create_run_step(
        sample_step_request_model
    )

    # The second step run was created after the first one
    assert response_2.created > response_1.created

    cached_step = cache_utils.get_cached_step_run(cache_key="cache_key")
    assert cached_step == response_2
