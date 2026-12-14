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
"""Unit tests for the base model deployer."""

from contextlib import ExitStack
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import MagicMock, create_autospec, patch
from uuid import UUID, uuid4

import pytest

from zenml.enums import StackComponentType
from zenml.model_deployers import base_model_deployer
from zenml.model_deployers.base_model_deployer import (
    BaseModelDeployer,
    BaseModelDeployerConfig,
)
from zenml.models.v2.misc.service import ServiceType
from zenml.services import BaseService, ServiceConfig

SERVICE_TYPE = ServiceType(
    name="test", type="model-serving", flavor="test", description=""
)


def _model_deployer() -> BaseModelDeployer:
    with patch.object(BaseModelDeployer, "__abstractmethods__", set()):
        return BaseModelDeployer(  # type: ignore[abstract]
            name="test",
            id=uuid4(),
            config=BaseModelDeployerConfig(),
            flavor="test",
            type=StackComponentType.MODEL_DEPLOYER,
            user=uuid4(),
            created="2026-01-01T00:00:00",
            updated="2026-01-01T00:00:00",
        )


def _perform_deploy_model(
    id: UUID,
    config: ServiceConfig,
    timeout: int = 0,
    continuous_deployment_mode: bool = False,
) -> None:
    pass


def _perform_deploy_model_without_mode(
    id: UUID, config: ServiceConfig, timeout: int = 0
) -> None:
    pass


def _perform_deploy_model_with_kwargs(id: UUID, **kwargs: Any) -> None:
    pass


def _deploy(
    model_deployer: BaseModelDeployer,
    existing_services: List[BaseService],
    perform_deploy_model: Callable[..., Any] = _perform_deploy_model,
    **kwargs: Any,
) -> Dict[str, MagicMock]:
    mocks: Dict[str, MagicMock] = {}
    with ExitStack() as stack:
        mocks["client"] = stack.enter_context(
            patch.object(base_model_deployer, "Client")
        )
        stack.enter_context(
            patch.object(
                base_model_deployer,
                "get_model_version_id_if_exists",
                return_value=None,
            )
        )
        stack.enter_context(
            patch.object(
                base_model_deployer,
                "get_pipeline_run_id_if_in_step",
                return_value=None,
            )
        )
        stack.enter_context(
            patch.object(
                model_deployer,
                "find_model_server",
                return_value=existing_services,
            )
        )
        mocks["perform_deploy_model"] = stack.enter_context(
            patch.object(
                model_deployer,
                "perform_deploy_model",
                perform_deploy_model
                if isinstance(perform_deploy_model, MagicMock)
                else create_autospec(perform_deploy_model),
            )
        )
        mocks["delete_model_server"] = stack.enter_context(
            patch.object(model_deployer, "delete_model_server")
        )
        model_deployer.deploy_model(
            ServiceConfig(model_name="model"),
            service_type=SERVICE_TYPE,
            **kwargs,
        )
    return mocks


def test_deploy_model_without_continuous_deployment_mode():
    """Tests that a deployment creates a service without a previous one."""
    mocks = _deploy(_model_deployer(), [])

    create_service = mocks["client"].return_value.create_service
    assert create_service.call_args.kwargs["previous_service_id"] is None
    assert not mocks["perform_deploy_model"].call_args.kwargs[
        "continuous_deployment_mode"
    ]
    mocks["delete_model_server"].assert_not_called()


def test_continuous_deployment_mode_deletes_existing_service():
    """Tests that continuous deployment mode deletes the existing service first."""
    existing_service = MagicMock()
    mocks = _deploy(
        _model_deployer(),
        [existing_service],
        continuous_deployment_mode=True,
    )

    mocks["delete_model_server"].assert_called_once_with(existing_service.uuid)
    create_service = mocks["client"].return_value.create_service
    assert create_service.call_args.kwargs["previous_service_id"] is None
    assert mocks["perform_deploy_model"].call_args.kwargs[
        "continuous_deployment_mode"
    ]


def test_continuous_deployment_mode_uses_replacement_hooks():
    """Tests that the replacement hooks run before and after the deployment."""
    model_deployer = _model_deployer()
    existing_service = MagicMock(uuid=uuid4())
    calls = []

    def prepare_replacement(services: List[BaseService]) -> Optional[UUID]:
        calls.append("prepare")
        return services[0].uuid

    def perform_deploy_model(**kwargs: Any) -> MagicMock:
        calls.append("deploy")
        return MagicMock()

    def finish_replacement(services: List[BaseService]) -> None:
        assert services == [existing_service]
        calls.append("finish")

    with (
        patch.object(
            model_deployer, "prepare_replacement", prepare_replacement
        ),
        patch.object(model_deployer, "finish_replacement", finish_replacement),
    ):
        mocks = _deploy(
            model_deployer,
            [existing_service],
            perform_deploy_model=MagicMock(side_effect=perform_deploy_model),
            continuous_deployment_mode=True,
        )

    assert calls == ["prepare", "deploy", "finish"]
    mocks["delete_model_server"].assert_not_called()
    create_service = mocks["client"].return_value.create_service
    assert (
        create_service.call_args.kwargs["previous_service_id"]
        == existing_service.uuid
    )


def test_failed_deployment_does_not_finish_replacement():
    """Tests that a failed deployment does not finish the replacement."""
    model_deployer = _model_deployer()

    with (
        patch.object(
            model_deployer, "finish_replacement"
        ) as finish_replacement,
        pytest.raises(RuntimeError),
    ):
        _deploy(
            model_deployer,
            [MagicMock()],
            perform_deploy_model=MagicMock(side_effect=ValueError("failed")),
            continuous_deployment_mode=True,
        )

    finish_replacement.assert_not_called()


@pytest.mark.parametrize("continuous_deployment_mode", [False, True])
@pytest.mark.parametrize(
    "perform_deploy_model, accepts_mode",
    [
        (_perform_deploy_model, True),
        (_perform_deploy_model_without_mode, False),
        (_perform_deploy_model_with_kwargs, True),
    ],
)
def test_continuous_deployment_mode_is_passed_only_if_accepted(
    perform_deploy_model: Callable[..., Any],
    accepts_mode: bool,
    continuous_deployment_mode: bool,
):
    """Tests that deployers without the mode argument can still deploy."""
    mocks = _deploy(
        _model_deployer(),
        [],
        perform_deploy_model=perform_deploy_model,
        continuous_deployment_mode=continuous_deployment_mode,
    )

    mocks["perform_deploy_model"].assert_called_once()
    call_kwargs = mocks["perform_deploy_model"].call_args.kwargs
    if accepts_mode:
        assert (
            call_kwargs["continuous_deployment_mode"]
            is continuous_deployment_mode
        )
    else:
        assert "continuous_deployment_mode" not in call_kwargs
