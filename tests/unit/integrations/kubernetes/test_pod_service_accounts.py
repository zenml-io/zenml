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
"""Tests for the service account and privileged mode of Kubernetes pods.

Isolated steps of dynamic pipelines run in step pods, so they must follow the
same rules as the step pods of static pipelines. The orchestrator pod needs
Kubernetes API access and keeps its own service account.
"""

from datetime import datetime
from typing import List, Optional
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from kubernetes import client as k8s_client

from zenml.enums import StackComponentType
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


def _orchestrator() -> KubernetesOrchestrator:
    return KubernetesOrchestrator(
        name="",
        id=uuid4(),
        config=KubernetesOrchestratorConfig(),
        flavor="kubernetes",
        type=StackComponentType.ORCHESTRATOR,
        user=uuid4(),
        created=datetime.now(),
        updated=datetime.now(),
    )


@pytest.fixture
def submitted_jobs(monkeypatch: pytest.MonkeyPatch) -> List[k8s_client.V1Job]:
    """Records the jobs submitted to a mocked Kubernetes API.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The list that the submitted job manifests are appended to.
    """
    jobs: List[k8s_client.V1Job] = []
    client = MagicMock()
    client.active_user.oidc_claims = {}
    client.active_user.id = uuid4()
    monkeypatch.setattr(kubernetes_orchestrator, "Client", lambda: client)
    monkeypatch.setattr(
        kubernetes_orchestrator.kube_utils,
        "create_job",
        lambda **kwargs: jobs.append(kwargs["job_manifest"]),
    )
    for api in ("_k8s_core_api", "_k8s_rbac_api", "_k8s_batch_api"):
        monkeypatch.setattr(KubernetesOrchestrator, api, MagicMock())
    return jobs


@pytest.fixture
def create_edit_service_account(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Mocks the creation of the default orchestrator service account.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The mock that replaces the service account creation.
    """
    mock = MagicMock()
    monkeypatch.setattr(
        kubernetes_orchestrator.kube_utils,
        "create_edit_service_account",
        mock,
    )
    return mock


def _submit_isolated_step(
    settings: KubernetesOrchestratorSettings,
    submitted_jobs: List[k8s_client.V1Job],
) -> k8s_client.V1PodSpec:
    step_run_info = MagicMock()
    step_run_info.pipeline_step_name = "trainer"
    step_run_info.pipeline.name = "training"
    step_run_info.run_id = uuid4()
    step_run_info.get_image.return_value = "image"

    with (
        patch.object(
            KubernetesOrchestrator, "get_settings", return_value=settings
        ),
        patch.object(
            kubernetes_orchestrator.orchestrator_utils,
            "get_step_entrypoint_command",
            return_value=(["python"], ["-m", "step"]),
        ),
    ):
        _orchestrator().submit_isolated_step_with_allocation(
            step_run_info=step_run_info,
            environment={},
            allocated_resource_request=None,
        )

    (job,) = submitted_jobs
    return job.spec.template.spec


def _submit_dynamic_pipeline(
    settings: KubernetesOrchestratorSettings,
    submitted_jobs: List[k8s_client.V1Job],
) -> k8s_client.V1PodSpec:
    snapshot = MagicMock()
    snapshot.id = uuid4()
    snapshot.schedule = None
    snapshot.pipeline_configuration.name = "training"

    with (
        patch.object(
            KubernetesOrchestrator, "get_settings", return_value=settings
        ),
        patch.object(
            KubernetesOrchestrator, "get_image", return_value="image"
        ),
    ):
        _orchestrator().submit_dynamic_pipeline(
            snapshot=snapshot,
            stack=MagicMock(),
            environment={},
            placeholder_run=None,
        )

    (job,) = submitted_jobs
    return job.spec.template.spec


@pytest.mark.parametrize(
    ("settings", "expected_service_account"),
    [
        (
            KubernetesOrchestratorSettings(
                service_account_name="orchestrator-sa",
                step_pod_service_account_name="step-sa",
            ),
            "step-sa",
        ),
        (
            KubernetesOrchestratorSettings(
                step_pod_service_account_name="step-sa"
            ),
            "step-sa",
        ),
        (
            KubernetesOrchestratorSettings(
                service_account_name="orchestrator-sa"
            ),
            "orchestrator-sa",
        ),
        (KubernetesOrchestratorSettings(), None),
    ],
)
def test_resolved_step_pod_service_account_name(
    settings: KubernetesOrchestratorSettings,
    expected_service_account: Optional[str],
) -> None:
    """Step pods fall back to service_account_name, then to the namespace default."""
    assert (
        settings.resolved_step_pod_service_account_name
        == expected_service_account
    )


@pytest.mark.parametrize(
    ("settings", "expected_service_account"),
    [
        (
            KubernetesOrchestratorSettings(
                service_account_name="orchestrator-sa",
                step_pod_service_account_name="step-sa",
            ),
            "step-sa",
        ),
        (KubernetesOrchestratorSettings(), None),
    ],
)
def test_isolated_step_pod_uses_step_pod_service_account(
    settings: KubernetesOrchestratorSettings,
    expected_service_account: Optional[str],
    submitted_jobs: List[k8s_client.V1Job],
    create_edit_service_account: MagicMock,
) -> None:
    """Isolated step pods don't use the orchestrator pod's service account."""
    pod_spec = _submit_isolated_step(settings, submitted_jobs)

    assert pod_spec.service_account_name == expected_service_account
    create_edit_service_account.assert_not_called()


@pytest.mark.parametrize("privileged", [True, False])
def test_isolated_step_pod_uses_privileged_setting(
    privileged: bool,
    submitted_jobs: List[k8s_client.V1Job],
) -> None:
    """Isolated step pods run in privileged mode if configured."""
    pod_spec = _submit_isolated_step(
        KubernetesOrchestratorSettings(privileged=privileged), submitted_jobs
    )

    assert pod_spec.containers[0].security_context.privileged is privileged


def test_orchestrator_pod_ignores_step_pod_settings(
    submitted_jobs: List[k8s_client.V1Job],
    create_edit_service_account: MagicMock,
) -> None:
    """The orchestrator pod doesn't use the settings meant for step pods."""
    pod_spec = _submit_dynamic_pipeline(
        KubernetesOrchestratorSettings(
            service_account_name="orchestrator-sa",
            step_pod_service_account_name="step-sa",
            privileged=True,
            synchronous=False,
        ),
        submitted_jobs,
    )

    assert pod_spec.service_account_name == "orchestrator-sa"
    assert pod_spec.containers[0].security_context.privileged is False
    create_edit_service_account.assert_not_called()


def test_orchestrator_pod_gets_edit_service_account_by_default(
    submitted_jobs: List[k8s_client.V1Job],
    create_edit_service_account: MagicMock,
) -> None:
    """Without a configured service account, one with edit rights is used."""
    pod_spec = _submit_dynamic_pipeline(
        KubernetesOrchestratorSettings(
            step_pod_service_account_name="step-sa", synchronous=False
        ),
        submitted_jobs,
    )

    assert pod_spec.service_account_name == "zenml-service-account"
    create_edit_service_account.assert_called_once()
