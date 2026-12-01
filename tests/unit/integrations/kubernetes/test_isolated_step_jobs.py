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
"""Tests for the Kubernetes jobs of isolated steps in dynamic pipelines.

The orchestrator pod launches isolated steps in their own jobs, which must
behave like the step jobs of static pipelines.
"""

from datetime import datetime
from typing import Any, Dict, List
from unittest.mock import ANY, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from kubernetes import client as k8s_client
from kubernetes.client import ApiException

from zenml.enums import StackComponentType
from zenml.integrations.kubernetes.constants import (
    KUBERNETES_SECRET_TOKEN_KEY_NAME,
)
from zenml.integrations.kubernetes.flavors.kubernetes_orchestrator_flavor import (
    KubernetesOrchestratorConfig,
    KubernetesOrchestratorSettings,
)
from zenml.integrations.kubernetes.orchestrators import (
    kubernetes_orchestrator,
)
from zenml.integrations.kubernetes.orchestrators.kubernetes_orchestrator import (
    KubernetesOrchestrator,
)


def _orchestrator(**config: Any) -> KubernetesOrchestrator:
    return KubernetesOrchestrator(
        name="",
        id=uuid4(),
        config=KubernetesOrchestratorConfig(**config),
        flavor="kubernetes",
        type=StackComponentType.ORCHESTRATOR,
        user=uuid4(),
        created=datetime.now(),
        updated=datetime.now(),
    )


@pytest.fixture
def kube_utils(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Mocks the Kubernetes API calls of the orchestrator.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A mock whose attributes replace the used `kube_utils` functions.
    """
    mock = MagicMock()
    for name in ("create_job", "create_or_update_secret", "delete_secret"):
        monkeypatch.setattr(
            kubernetes_orchestrator.kube_utils, name, getattr(mock, name)
        )

    client = MagicMock()
    client.active_user.oidc_claims = {}
    monkeypatch.setattr(kubernetes_orchestrator, "Client", lambda: client)
    for api in ("_k8s_core_api", "_k8s_rbac_api", "_k8s_batch_api"):
        monkeypatch.setattr(KubernetesOrchestrator, api, MagicMock())
    return mock


def _submit_isolated_step(
    orchestrator: KubernetesOrchestrator,
    environment: Dict[str, str],
    step_run_id: UUID,
) -> None:
    step_run_info = MagicMock()
    step_run_info.step_run_id = step_run_id
    step_run_info.pipeline_step_name = "trainer"
    step_run_info.pipeline.name = "training"
    step_run_info.get_image.return_value = "image"

    with (
        patch.object(
            KubernetesOrchestrator,
            "get_settings",
            return_value=KubernetesOrchestratorSettings(),
        ),
        patch.object(
            kubernetes_orchestrator.orchestrator_utils,
            "get_step_entrypoint_command",
            return_value=(["python"], ["-m", "step"]),
        ),
    ):
        orchestrator.submit_isolated_step_with_allocation(
            step_run_info=step_run_info,
            environment=environment,
            allocated_resource_request=None,
        )


def _container_env(kube_utils: MagicMock) -> List[Dict[str, Any]]:
    job = kube_utils.create_job.call_args.kwargs["job_manifest"]
    manifest = k8s_client.ApiClient().sanitize_for_serialization(job)
    return manifest["spec"]["template"]["spec"]["containers"][0]["env"]


def test_isolated_step_token_is_passed_as_secret(
    kube_utils: MagicMock,
) -> None:
    """The step token isn't readable in the job spec of an isolated step."""
    step_run_id = uuid4()
    secret_name = f"zenml-step-token-{step_run_id}"

    _submit_isolated_step(
        _orchestrator(pass_zenml_token_as_secret=True),
        environment={"ZENML_STORE_API_TOKEN": "step-token"},
        step_run_id=step_run_id,
    )

    kube_utils.create_or_update_secret.assert_called_once_with(
        core_api=ANY,
        namespace=ANY,
        secret_name=secret_name,
        data={KUBERNETES_SECRET_TOKEN_KEY_NAME: "step-token"},
    )

    token_vars = [
        var
        for var in _container_env(kube_utils)
        if var["name"] == "ZENML_STORE_API_TOKEN"
    ]
    assert token_vars == [
        {
            "name": "ZENML_STORE_API_TOKEN",
            "valueFrom": {
                "secretKeyRef": {
                    "name": secret_name,
                    "key": KUBERNETES_SECRET_TOKEN_KEY_NAME,
                }
            },
        }
    ]


def test_isolated_step_token_is_passed_as_env_var_by_default(
    kube_utils: MagicMock,
) -> None:
    """Without the secret option, the step token is a plain env variable."""
    _submit_isolated_step(
        _orchestrator(),
        environment={"ZENML_STORE_API_TOKEN": "step-token"},
        step_run_id=uuid4(),
    )

    kube_utils.create_or_update_secret.assert_not_called()
    assert {
        "name": "ZENML_STORE_API_TOKEN",
        "value": "step-token",
    } in _container_env(kube_utils)


def test_isolated_step_token_secret_is_deleted_if_job_creation_fails(
    kube_utils: MagicMock,
) -> None:
    """A step job that can't be created doesn't leave its secret behind."""
    step_run_id = uuid4()
    kube_utils.create_job.side_effect = ApiException(status=500)

    with pytest.raises(ApiException):
        _submit_isolated_step(
            _orchestrator(pass_zenml_token_as_secret=True),
            environment={"ZENML_STORE_API_TOKEN": "step-token"},
            step_run_id=step_run_id,
        )

    kube_utils.delete_secret.assert_called_once_with(
        core_api=ANY,
        namespace=ANY,
        secret_name=f"zenml-step-token-{step_run_id}",
    )


def test_cleanup_isolated_step_deletes_token_secret(
    kube_utils: MagicMock,
) -> None:
    """The secret of an isolated step is deleted once the step finished."""
    step_run = MagicMock(id=uuid4())

    _orchestrator(pass_zenml_token_as_secret=True).cleanup_isolated_step(
        step_run
    )

    kube_utils.delete_secret.assert_called_once_with(
        core_api=ANY,
        namespace=ANY,
        secret_name=f"zenml-step-token-{step_run.id}",
    )


def test_cleanup_isolated_step_ignores_deleted_token_secret(
    kube_utils: MagicMock,
) -> None:
    """Cleaning up a step whose secret is already gone doesn't fail."""
    kube_utils.delete_secret.side_effect = ApiException(status=404)

    _orchestrator(pass_zenml_token_as_secret=True).cleanup_isolated_step(
        MagicMock(id=uuid4())
    )


def test_cleanup_isolated_step_without_token_secret(
    kube_utils: MagicMock,
) -> None:
    """Without the secret option, there is no secret to clean up."""
    _orchestrator().cleanup_isolated_step(MagicMock(id=uuid4()))

    kube_utils.delete_secret.assert_not_called()
