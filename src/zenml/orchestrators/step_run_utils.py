#  Copyright (c) ZenML GmbH 2024. All Rights Reserved.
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
"""Utilities for creating step runs."""

import json
from datetime import timedelta
from typing import Dict, List, Optional, Set, Tuple
from uuid import UUID, uuid4

import requests

from zenml.client import Client
from zenml.config.step_configurations import Step
from zenml.constants import (
    CODE_HASH_PARAMETER_NAME,
    ENV_ZENML_STEP_RUNS_FETCH_MAX_CHUNK_LENGTH,
    TEXT_FIELD_MAX_LENGTH,
    handle_int_env_var,
)
from zenml.enums import ExecutionStatus
from zenml.logger import get_logger
from zenml.model.utils import link_artifact_version_to_model_version
from zenml.models import (
    ArtifactVersionResponse,
    ModelVersionResponse,
    PipelineRunResponse,
    PipelineSnapshotResponse,
    StepRunRequest,
    StepRunResponse,
)
from zenml.orchestrators import cache_utils, input_utils, utils
from zenml.stack import Stack
from zenml.utils import pagination_utils
from zenml.utils.time_utils import utc_now

logger = get_logger(__name__)


class StepRunRequestFactory:
    """Helper class to create step run requests."""

    def __init__(
        self,
        snapshot: "PipelineSnapshotResponse",
        pipeline_run: "PipelineRunResponse",
        stack: "Stack",
    ) -> None:
        """Initialize the object.

        Args:
            snapshot: The snapshot for which to create step run requests.
            pipeline_run: The pipeline run for which to create step run
                requests.
            stack: The stack on which the pipeline run is happening.
        """
        from zenml.execution.context import ExecutionContext

        self.snapshot = snapshot
        self.pipeline_run = pipeline_run
        self.stack = stack
        self._client = Client()
        self._project_id = self._client.active_project.id
        self._original_step_run_cache: Dict[
            str, Optional["StepRunResponse"]
        ] = {}
        self._step_runs: Dict[str, "StepRunResponse"] = {}
        if execution_context := ExecutionContext.get():
            self._step_runs = execution_context.step_runs

    def _get_original_step_run(
        self, invocation_id: str
    ) -> Optional["StepRunResponse"]:
        """Get the original step run for a replayed invocation.

        Args:
            invocation_id: The invocation ID to look up.

        Returns:
            The corresponding step run from the original pipeline run, if it
            exists.
        """
        if invocation_id in self._original_step_run_cache:
            return self._original_step_run_cache[invocation_id]

        if not self.pipeline_run.original_run:
            return None

        step_runs = self._client.list_run_steps(
            pipeline_run_id=self.pipeline_run.original_run.id,
            name=invocation_id,
            size=1,
            hydrate=True,
            exclude_retried=True,
        )
        original_step_run = step_runs[0] if step_runs else None
        self._original_step_run_cache[invocation_id] = original_step_run
        return original_step_run

    def should_skip_step(self, invocation_id: str, step: "Step") -> bool:
        """Check whether a step should be skipped.

        Args:
            invocation_id: The invocation ID to check.
            step: The step configuration.

        Returns:
            Whether the step should be skipped.
        """
        if invocation_id in self.snapshot.pipeline_configuration.steps_to_skip:
            return True

        if not self.snapshot.pipeline_configuration.skip_successful_steps:
            return False

        if self._get_input_overrides(
            invocation_id,
            step=step,
            warn_on_invalid_keys=False,
            include_step_defaults=False,
        ):
            logger.warning(
                "Step `%s` should be skipped, but there are input overrides "
                "configured. The step will be executed.",
                invocation_id,
            )
            return False

        try:
            original_step_run = self._get_original_step_run(invocation_id)
        except Exception as e:
            logger.warning(
                "Failed to fetch original step run `%s` while trying to skip "
                "successful steps: %s. The step will be executed.",
                invocation_id,
                str(e),
            )
            return False

        return bool(
            original_step_run and original_step_run.status.is_successful
        )

    def has_caching_enabled(self, invocation_id: str) -> bool:
        """Check if the step has caching enabled.

        Args:
            invocation_id: The invocation ID for which to check if caching is
                enabled.

        Returns:
            Whether the step has caching enabled.
        """
        step = self.snapshot.step_configurations[invocation_id]
        return utils.is_setting_enabled(
            is_enabled_on_step=step.config.enable_cache,
            is_enabled_on_pipeline=self.snapshot.pipeline_configuration.enable_cache,
        )

    def create_request(
        self, invocation_id: str, dynamic_config: Optional[Step] = None
    ) -> StepRunRequest:
        """Create a step run request.

        This will only create a request with basic information and will not yet
        compute information like the cache key and inputs. This is separated
        into a different method `populate_request(...)` that might raise
        exceptions while trying to compute this information.

        Args:
            invocation_id: The invocation ID for which to create the request.
            dynamic_config: The dynamic configuration for the step.

        Returns:
            The step run request.
        """
        return StepRunRequest(
            name=invocation_id,
            pipeline_run_id=self.pipeline_run.id,
            status=ExecutionStatus.RUNNING,
            start_time=utc_now(),
            project=self._project_id,
            dynamic_config=dynamic_config,
        )

    def record_step_run(self, step_run: "StepRunResponse") -> None:
        """Record a finished step run for reuse during input resolution.

        Args:
            step_run: The step run to record.
        """
        if not step_run.status.is_successful:
            return

        self._step_runs[step_run.name] = step_run

    def populate_request(
        self,
        request: StepRunRequest,
        skip_source_on_cache_miss: bool = False,
    ) -> None:
        """Populate a step run request with additional information.

        Args:
            request: The request to populate.
            skip_source_on_cache_miss: Whether to skip loading step source and
                docstring (and dynamic runtime lookup) if the step is not
                cached. Useful during pre-execution cache resolution where
                non-cached requests are discarded.
        """
        step = (
            request.dynamic_config
            or self.snapshot.step_configurations[request.name]
        )

        if self.should_skip_step(request.name, step=step):
            self._populate_skipped_step(request)
            return

        input_overrides = self._get_input_overrides(request.name, step=step)

        input_artifacts = input_utils.resolve_step_inputs(
            step=step,
            pipeline_run=self.pipeline_run,
            step_runs=self._step_runs,
            input_overrides=input_overrides,
        )

        request.inputs = {
            name: [artifact.id for artifact in artifacts]
            for name, artifacts in input_artifacts.items()
        }

        cache_key = cache_utils.generate_cache_key(
            step=step,
            input_artifacts=input_artifacts,
            artifact_store=self.stack.artifact_store,
            project_id=self._project_id,
        )
        request.cache_key = cache_key

        if step.config.cache_policy.expires_after:
            request.cache_expires_at = request.start_time + timedelta(
                seconds=step.config.cache_policy.expires_after
            )

        request.code_hash = step.config.parameters.get(
            CODE_HASH_PARAMETER_NAME
        )

        cache_enabled = utils.is_setting_enabled(
            is_enabled_on_step=step.config.enable_cache,
            is_enabled_on_pipeline=self.snapshot.pipeline_configuration.enable_cache,
        )

        cached_step_run: Optional[StepRunResponse] = None
        if cache_enabled:
            if cached_step_run := cache_utils.get_cached_step_run(
                cache_key=cache_key,
                project_id=self._project_id,
            ):
                request.inputs = {
                    input_name: [artifact.id for artifact in artifacts]
                    for input_name, artifacts in cached_step_run.inputs.items()
                }

                request.original_step_run_id = cached_step_run.id
                request.outputs = {
                    output_name: [artifact.id for artifact in artifacts]
                    for output_name, artifacts in cached_step_run.outputs.items()
                }

                request.status = ExecutionStatus.CACHED
                request.end_time = request.start_time

                # Cached step runs themselves are not valid candidates for
                # caching, but just in case we set the cache expiration time to
                # the time when the cached step run expires.
                request.cache_expires_at = cached_step_run.cache_expires_at

        if (
            skip_source_on_cache_miss
            and request.status != ExecutionStatus.CACHED
        ):
            return

        (
            docstring,
            source_code,
        ) = self._get_docstring_and_source_code(step=step)

        request.docstring = docstring
        request.source_code = source_code

        if cached_step_run is not None:
            # As a last resort, we try to reuse the docstring/source code
            # from the cached step run. This is part of the cache key
            # computation, so it must be identical to the one we would have
            # computed ourselves.
            if request.source_code is None:
                request.source_code = cached_step_run.source_code
            if request.docstring is None:
                request.docstring = cached_step_run.docstring

        if (
            request.status != ExecutionStatus.CACHED
            and self.snapshot.is_dynamic
        ):
            from zenml.execution.pipeline.dynamic.compilation import (
                get_step_runtime,
            )

            request.resource_request_runtime, _ = get_step_runtime(
                step_config=step.config,
                pipeline_docker_settings=(
                    self.snapshot.pipeline_configuration.docker_settings
                ),
                orchestrator=self.stack.orchestrator,
            )
            if step.config.step_operator:
                assert self.stack.step_operator
                request.resource_requester = self.stack.step_operator.id
            else:
                request.resource_requester = self.stack.orchestrator.id

    def _populate_skipped_step(
        self,
        request: StepRunRequest,
    ) -> None:
        """Populate a skipped step run request.

        Args:
            request: The request to populate.

        Raises:
            RuntimeError: If the pipeline run is not a replayed run, if no
                step run is found for the step in the original run, or if
                the step wasn't successfully completed in the original run.
        """
        if not self.pipeline_run.original_run:
            raise RuntimeError(
                "Unable to populate skipped step run request because the "
                "pipeline run is not a replayed run."
            )

        original_step_run = self._get_original_step_run(request.name)
        if not original_step_run:
            raise RuntimeError(
                f"No step run found for step `{request.name}` in original run "
                f"`{self.pipeline_run.original_run.id}`."
            )
        if not original_step_run.status.is_successful:
            raise RuntimeError(
                f"Step `{request.name}` cannot be skipped because it wasn't "
                "successfully completed in the original run."
            )

        request.status = ExecutionStatus.SKIPPED
        request.original_step_run_id = original_step_run.id
        request.end_time = request.start_time

        request.inputs = {
            input_name: [artifact.id for artifact in artifacts]
            for input_name, artifacts in original_step_run.inputs.items()
        }
        request.outputs = {
            output_name: [artifact.id for artifact in artifacts]
            for output_name, artifacts in original_step_run.outputs.items()
        }

        # Skipped step runs themselves are not valid candidates for
        # caching, but just in case we set the cache to expire immediately.
        request.cache_key = str(uuid4())
        request.cache_expires_at = request.start_time

        request.code_hash = original_step_run.code_hash
        request.source_code = original_step_run.source_code
        request.docstring = original_step_run.docstring

    def _get_docstring_and_source_code(
        self, step: "Step"
    ) -> Tuple[Optional[str], Optional[str]]:
        """Get the docstring and source code for the step.

        Args:
            step: The step for which to get the docstring and source code.

        Returns:
            The docstring and source code of the step.
        """
        try:
            return self._get_docstring_and_source_code_from_step_instance(
                step=step
            )
        except ImportError:
            pass

        # Failed to import the step instance, this is most likely because this
        # code is running on the server as part of a template execution.
        # We now try to fetch the docstring/source code from a step run of the
        # snapshot that was used to create the template
        return self._try_to_get_docstring_and_source_code_from_template(
            invocation_id=step.spec.invocation_id
        )

    @staticmethod
    def _get_docstring_and_source_code_from_step_instance(
        step: "Step",
    ) -> Tuple[Optional[str], str]:
        """Get the docstring and source code of a step.

        Args:
            step: The step configuration.

        Returns:
            The docstring and source code of a step.
        """
        from zenml.steps.base_step import BaseStep

        step_instance = BaseStep.load_from_source(step.spec.source)

        docstring = step_instance.docstring
        if docstring and len(docstring) > TEXT_FIELD_MAX_LENGTH:
            docstring = docstring[: (TEXT_FIELD_MAX_LENGTH - 3)] + "..."

        source_code = step_instance.source_code
        if source_code and len(source_code) > TEXT_FIELD_MAX_LENGTH:
            source_code = source_code[: (TEXT_FIELD_MAX_LENGTH - 3)] + "..."

        return docstring, source_code

    def _try_to_get_docstring_and_source_code_from_template(
        self, invocation_id: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Try to get the docstring and source code via a potential template.

        Args:
            invocation_id: The step invocation ID for which to get the
                docstring and source code.

        Returns:
            The docstring and source code of the step.
        """
        if template_id := self.pipeline_run.template_id:
            template = Client().get_run_template(template_id)
            if (
                snapshot_id := template.source_snapshot.id
                if template.source_snapshot
                else None
            ):
                steps = Client().list_run_steps(
                    snapshot_id=snapshot_id,
                    name=invocation_id,
                    size=1,
                    hydrate=True,
                )

                if len(steps) > 0:
                    step = steps[0]
                    return step.docstring, step.source_code

        return None, None

    def _get_input_overrides(
        self,
        invocation_id: str,
        step: "Step",
        warn_on_invalid_keys: bool = True,
        include_step_defaults: bool = True,
    ) -> Dict[str, "UUID"]:
        """Get input overrides for a step.

        Args:
            invocation_id: The invocation ID to look up.
            step: The step configuration.
            warn_on_invalid_keys: Whether to log a warning for overrides that
                reference inputs not available on the step.
            include_step_defaults: Whether to include the step-wide default
                overrides.

        Returns:
            The input overrides for the step.
        """
        overrides = self.snapshot.pipeline_configuration.get_invocation_input_overrides(
            invocation_id=invocation_id,
            step_name=step.config.name,
            include_step_defaults=include_step_defaults,
        )

        available_input_keys = step.available_input_keys
        invalid_keys = overrides.keys() - available_input_keys
        if invalid_keys and warn_on_invalid_keys:
            logger.warning(
                "Ignoring invalid input overrides for step `%s`: %s",
                invocation_id,
                invalid_keys,
            )

        return {
            key: value
            for key, value in overrides.items()
            if key in available_input_keys
        }


def find_cacheable_invocation_candidates(
    snapshot: "PipelineSnapshotResponse",
    finished_invocations: Set[str],
) -> Set[str]:
    """Find invocations that can potentially be cached.

    Args:
        snapshot: The pipeline snapshot containing the invocations.
        finished_invocations: A set of invocations that are already finished.

    Returns:
        The set of invocations that can potentially be cached.
    """
    invocations = set()
    for invocation_id, step in snapshot.step_configurations.items():
        if invocation_id in finished_invocations:
            continue

        cache_enabled = utils.is_setting_enabled(
            is_enabled_on_step=step.config.enable_cache,
            is_enabled_on_pipeline=snapshot.pipeline_configuration.enable_cache,
        )

        if not cache_enabled:
            continue

        if set(step.spec.upstream_steps) - finished_invocations:
            continue

        invocations.add(invocation_id)

    return invocations


def create_cached_step_runs(
    snapshot: "PipelineSnapshotResponse",
    pipeline_run: PipelineRunResponse,
    stack: "Stack",
) -> Set[str]:
    """Create all cached step runs for a pipeline run.

    Args:
        snapshot: The snapshot of the pipeline run.
        pipeline_run: The pipeline run for which to create the step runs.
        stack: The stack on which the pipeline run is happening.

    Returns:
        The invocation IDs of the created step runs.
    """
    cached_invocations: Set[str] = set()
    visited_invocations: Set[str] = set()
    request_factory = StepRunRequestFactory(
        snapshot=snapshot, pipeline_run=pipeline_run, stack=stack
    )

    while (
        cache_candidates := find_cacheable_invocation_candidates(
            snapshot=snapshot,
            finished_invocations=cached_invocations,
        )
        # We've already checked these invocations and were not able to cache
        # them -> no need to check them again
        - visited_invocations
    ):
        for invocation_id in cache_candidates:
            visited_invocations.add(invocation_id)

            try:
                step_run_request = request_factory.create_request(
                    invocation_id
                )
                request_factory.populate_request(
                    step_run_request, skip_source_on_cache_miss=True
                )
            except Exception as e:
                # We failed to create/populate the step run. This might be due
                # to some input resolution error, or an error importing the step
                # source (there might be some missing dependencies). We just
                # treat the step as not cached and let the orchestrator try
                # again in a potentially different environment.
                logger.debug(
                    "Failed preparing step run `%s`: %s", invocation_id, str(e)
                )
                continue

            if step_run_request.status != ExecutionStatus.CACHED:
                # If we're not able to cache the step run, the orchestrator
                # will run the step later which will create the step run
                # -> We don't need to do anything here
                continue

            step_run = publish_cached_step_run(
                step_run_request, pipeline_run=pipeline_run
            )

            # Record the newly created step run to avoid fetching it again later
            # when downstream steps need it for input resolution.
            request_factory.record_step_run(step_run)

            logger.info("Using cached version of step `%s`.", invocation_id)
            cached_invocations.add(invocation_id)

    return cached_invocations


def log_model_version_dashboard_url(
    model_version: ModelVersionResponse,
) -> None:
    """Log the dashboard URL for a model version.

    If the current server is not a ZenML Pro workspace, a fallback message is
    logged instead.

    Args:
        model_version: The model version for which to log the dashboard URL.
    """
    from zenml.utils.dashboard_utils import get_model_version_url

    if model_version_url := get_model_version_url(model_version):
        logger.info(
            "Dashboard URL for Model Version `%s (%s)`:\n%s",
            model_version.model.name,
            model_version.name,
            model_version_url,
        )
    else:
        logger.info(
            "Models can be viewed in the dashboard using ZenML Pro. Sign up "
            "for a free trial at https://www.zenml.io/pro/"
        )


def link_output_artifacts_to_model_version(
    artifacts: Dict[str, List[ArtifactVersionResponse]],
    model_version: ModelVersionResponse,
) -> None:
    """Link the outputs of a step run to a model version.

    Args:
        artifacts: The step output artifacts.
        model_version: The model version to link.
    """
    for output_artifacts in artifacts.values():
        for output_artifact in output_artifacts:
            link_artifact_version_to_model_version(
                artifact_version=output_artifact,
                model_version=model_version,
            )


def publish_cached_step_run(
    request: "StepRunRequest", pipeline_run: "PipelineRunResponse"
) -> "StepRunResponse":
    """Create a cached step run and link to model version and tags.

    Args:
        request: The request for the step run.
        pipeline_run: The pipeline run of the step.

    Returns:
        The createdstep run.
    """
    step_run = Client().zen_store.create_run_step(request)

    if model_version := step_run.model_version or pipeline_run.model_version:
        link_output_artifacts_to_model_version(
            artifacts=step_run.outputs,
            model_version=model_version,
        )

    return step_run


def fetch_step_runs_by_names(
    step_run_names: List[str], pipeline_run: "PipelineRunResponse"
) -> Dict[str, "StepRunResponse"]:
    """Fetch step runs by names.

    Args:
        step_run_names: The names of the step runs to fetch.
        pipeline_run: The pipeline run of the step runs.

    Returns:
        A dictionary of step runs by name.
    """

    def _fetch_chunk_with_retry(
        chunk: List[str],
    ) -> Dict[str, "StepRunResponse"]:
        if not chunk:
            return {}
        try:
            return {
                run_step.name: run_step
                for run_step in pagination_utils.depaginate(
                    Client().list_run_steps,
                    pipeline_run_id=pipeline_run.id,
                    project=pipeline_run.project_id,
                    name="oneof:" + json.dumps(chunk),
                )
            }
        except requests.exceptions.HTTPError as e:
            if e.response is None or e.response.status_code != 414:
                raise

            if len(chunk) == 1:
                raise RuntimeError(
                    "Failed to fetch step run because the request URI is too "
                    "large even for a single step name."
                ) from e

            midpoint = len(chunk) // 2
            logger.debug(
                "Failed fetching %d step runs with HTTP 414. Reducing chunk "
                "size and retrying.",
                len(chunk),
            )

            left_step_runs = _fetch_chunk_with_retry(chunk=chunk[:midpoint])
            right_step_runs = _fetch_chunk_with_retry(chunk=chunk[midpoint:])

            left_step_runs.update(right_step_runs)
            return left_step_runs

    step_runs = {}

    chunks = []
    current_chunk = []
    current_length = 0
    max_chunk_length = handle_int_env_var(
        ENV_ZENML_STEP_RUNS_FETCH_MAX_CHUNK_LENGTH, default=5000
    )

    for step_name in step_run_names:
        current_chunk.append(step_name)
        current_length += len(step_name) + 5  # 5 is for the JSON encoding

        if current_length > max_chunk_length:
            chunks.append(current_chunk)
            current_chunk = []
            current_length = 0

    if current_chunk:
        chunks.append(current_chunk)

    for chunk in chunks:
        step_runs.update(_fetch_chunk_with_retry(chunk=chunk))

    return step_runs
