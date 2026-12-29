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
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

"""Unit tests for the MLflow model registry."""

from datetime import datetime
from typing import List, Optional
from unittest.mock import MagicMock, patch

from mlflow.entities.model_registry import ModelVersion as MLflowModelVersion

from zenml.integrations.mlflow.model_registries.mlflow_model_registry import (
    MLFlowModelRegistry,
)
from zenml.model_registries.base_model_registry import ModelVersionStage


def test_register_model_version_without_mlflow_stage() -> None:
    """Register an MLflow model version that does not have a legacy stage."""
    mlflow_model_version = MLflowModelVersion(
        name="catalog.schema.model",
        version="1",
        creation_timestamp=1,
        current_stage=None,
        source="models:/catalog.schema.model/1",
    )
    mlflow_client = MagicMock()
    mlflow_client.create_model_version.return_value = mlflow_model_version
    model_registry = object.__new__(MLFlowModelRegistry)
    model_registry._client = mlflow_client

    with (
        patch.object(model_registry, "get_model"),
        patch(
            "zenml.integrations.mlflow.model_registries."
            "mlflow_model_registry.get_model_info",
            side_effect=OSError,
        ),
    ):
        registered_model_version = model_registry.register_model_version(
            name="catalog.schema.model",
            model_source_uri="models:/catalog.schema.model/1",
        )

    assert registered_model_version.stage == ModelVersionStage.NONE


def _list_versions_created_between(
    created_after: Optional[datetime] = None,
    created_before: Optional[datetime] = None,
) -> List[str]:
    """List the versions of a model with one version per day of Jan 10-12."""
    mlflow_model_versions = [
        MLflowModelVersion(
            name="model",
            version=str(day - 9),
            # MLflow stores creation timestamps in milliseconds.
            creation_timestamp=int(datetime(2026, 1, day).timestamp() * 1000),
            current_stage="None",
            source=f"models:/model/{day - 9}",
        )
        for day in (10, 11, 12)
    ]
    mlflow_client = MagicMock()
    mlflow_client.search_model_versions.return_value = mlflow_model_versions
    model_registry = object.__new__(MLFlowModelRegistry)
    model_registry._client = mlflow_client

    with patch(
        "zenml.integrations.mlflow.model_registries."
        "mlflow_model_registry.get_model_info",
        side_effect=OSError,
    ):
        model_versions = model_registry.list_model_versions(
            name="model",
            created_after=created_after,
            created_before=created_before,
        )

    return [model_version.version for model_version in model_versions]


def test_list_model_versions_created_after() -> None:
    """Only versions created at or after `created_after` are listed."""
    assert _list_versions_created_between(
        created_after=datetime(2026, 1, 11)
    ) == ["2", "3"]


def test_list_model_versions_created_before() -> None:
    """Only versions created at or before `created_before` are listed."""
    assert _list_versions_created_between(
        created_before=datetime(2026, 1, 11)
    ) == ["1", "2"]


def test_list_model_versions_created_between() -> None:
    """Both bounds together select the versions inside the window."""
    assert _list_versions_created_between(
        created_after=datetime(2026, 1, 10, 12),
        created_before=datetime(2026, 1, 11, 12),
    ) == ["2"]


def _list_versions_in_stage(
    stage: ModelVersionStage, mlflow_3x: bool = True
) -> List[str]:
    """List the versions of a model promoted by legacy stage or by alias."""
    mlflow_model_versions = [
        MLflowModelVersion(
            name="model",
            version="1",
            creation_timestamp=1,
            current_stage="Production",
            source="models:/model/1",
        ),
        MLflowModelVersion(
            name="model",
            version="2",
            creation_timestamp=2,
            current_stage="None",
            source="models:/model/2",
            aliases=["champion"],
        ),
        # Unity Catalog omits the legacy stage.
        MLflowModelVersion(
            name="model",
            version="3",
            creation_timestamp=3,
            current_stage=None,
            source="models:/model/3",
            aliases=["staging"],
        ),
        MLflowModelVersion(
            name="model",
            version="4",
            creation_timestamp=4,
            current_stage=None,
            source="models:/model/4",
        ),
    ]
    mlflow_client = MagicMock()
    mlflow_client.search_model_versions.return_value = mlflow_model_versions
    model_registry = object.__new__(MLFlowModelRegistry)
    model_registry._client = mlflow_client

    module = "zenml.integrations.mlflow.model_registries.mlflow_model_registry"
    with (
        patch(f"{module}.get_model_info", side_effect=OSError),
        patch(f"{module}.is_mlflow_3x", return_value=mlflow_3x),
    ):
        model_versions = model_registry.list_model_versions(
            name="model", stage=stage
        )

    return [model_version.version for model_version in model_versions]


def test_list_model_versions_stage_matches_alias() -> None:
    """A version promoted with an alias in MLflow 3.x is in that stage."""
    assert _list_versions_in_stage(ModelVersionStage.PRODUCTION) == ["1", "2"]
    assert _list_versions_in_stage(ModelVersionStage.STAGING) == ["3"]


def test_list_model_versions_stage_without_mlflow_stage() -> None:
    """Versions without a legacy stage are filtered instead of raising."""
    assert _list_versions_in_stage(ModelVersionStage.ARCHIVED) == []
    assert _list_versions_in_stage(ModelVersionStage.NONE) == ["4"]


def test_list_model_versions_stage_ignores_aliases_before_mlflow_3() -> None:
    """MLflow 2.x stages come only from the legacy stage field."""
    assert _list_versions_in_stage(
        ModelVersionStage.PRODUCTION, mlflow_3x=False
    ) == ["1"]
