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
from typing import Any, Dict, List, Optional
from unittest.mock import ANY, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from kubernetes import client as k8s_client
from kubernetes.client import ApiException

from zenml.enums import StackComponentType
from zenml.integrations.kubernetes.constants import (
    KUBERNETES_SECRET_TOKEN_KEY_NAME,
    ORCHESTRATOR_ANNOTATION_KEY,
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
    for name in (
        "create_job",
        "create_or_update_secret",
        "delete_secret",
        "get_pod_owner_references",
        "get_job",
    ):
        monkeypatch.setattr(
            kubernetes_orchestrator.kube_utils, name, getattr(mock, name)
        )
    mock.get_pod_owner_references.return_value = []
    monkeypatch.setattr(
        kubernetes_orchestrator.socket, "gethostname", lambda: "pod"
    )

    client = MagicMock()
    client.active_user.oidc_claims = {}
    monkeypatch.setattr(kubernetes_orchestrator, "Client", lambda: client)
    for api in ("_k8s_core_api", "_k8s_rbac_api", "_k8s_batch_api"):
        monkeypatch.setattr(KubernetesOrchestrator, api, MagicMock())
    return mock


def _submit_isolated_step(
    orchestrator: KubernetesOrchestrator,
    environment: Optional[Dict[str, str]] = None,
    step_run_id: Optional[UUID] = None,
) -> None:
    step_run_info = MagicMock()
    step_run_info.step_run_id = step_run_id or uuid4()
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
            environment=environment or {},
            allocated_resource_request=None,
        )


def _submitted_job(kube_utils: MagicMock) -> k8s_client.V1Job:
    return kube_utils.create_job.call_args.kwargs["job_manifest"]


def _container_env(kube_utils: MagicMock) -> List[Dict[str, Any]]:
    manifest = k8s_client.ApiClient().sanitize_for_serialization(
        _submitted_job(kube_utils)
    )
    return manifest["spec"]["template"]["spec"]["containers"][0]["env"]


def _job_owner() -> k8s_client.V1OwnerReference:
    return k8s_client.V1OwnerReference(
        api_version="batch/v1",
        kind="Job",
        name="orchestrator-job",
        uid="orchestrator-job-uid",
        controller=True,
        block_owner_deletion=True,
    )


def _job(annotations: Dict[str, str]) -> k8s_client.V1Job:
    return k8s_client.V1Job(
        metadata=k8s_client.V1ObjectMeta(
            name="orchestrator-job", annotations=annotations
        )
    )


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


def test_isolated_step_job_is_owned_by_orchestrator_job(
    kube_utils: MagicMock,
) -> None:
    """Deleting the orchestrator job also deletes isolated step jobs."""
    orchestrator = _orchestrator()
    kube_utils.get_pod_owner_references.return_value = [_job_owner()]
    kube_utils.get_job.return_value = _job(
        {ORCHESTRATOR_ANNOTATION_KEY: str(orchestrator.id)}
    )

    _submit_isolated_step(orchestrator)

    assert (
        kube_utils.get_pod_owner_references.call_args.kwargs["pod_name"]
        == "pod"
    )
    expected_owner = _job_owner()
    expected_owner.controller = False
    expected_owner.block_owner_deletion = False
    assert _submitted_job(kube_utils).metadata.owner_references == [
        expected_owner
    ]


@pytest.mark.parametrize(
    "pod_owners",
    [
        [],
        [
            k8s_client.V1OwnerReference(
                api_version="apps/v1",
                kind="ReplicaSet",
                name="deployment",
                uid="deployment-uid",
            )
        ],
        [_job_owner()],
    ],
    ids=["no-pod", "pod-of-replica-set", "pod-of-other-job"],
)
def test_isolated_step_job_launched_outside_orchestrator_pod_has_no_owner(
    pod_owners: List[k8s_client.V1OwnerReference],
    kube_utils: MagicMock,
) -> None:
    """Only the orchestrator job may own isolated step jobs."""
    kube_utils.get_pod_owner_references.return_value = pod_owners
    kube_utils.get_job.return_value = _job({})

    _submit_isolated_step(_orchestrator())

    assert _submitted_job(kube_utils).metadata.owner_references is None


def test_isolated_step_job_is_launched_if_owner_lookup_fails(
    kube_utils: MagicMock,
) -> None:
    """Failing to look up the owner doesn't keep the step from running."""
    kube_utils.get_pod_owner_references.side_effect = RuntimeError("403")

    _submit_isolated_step(_orchestrator())

    assert _submitted_job(kube_utils).metadata.owner_references is None


def test_isolated_step_job_owner_can_be_skipped(
    kube_utils: MagicMock,
) -> None:
    """The `skip_owner_references` option also applies to isolated steps."""
    _submit_isolated_step(_orchestrator(skip_owner_references=True))

    kube_utils.get_pod_owner_references.assert_not_called()
