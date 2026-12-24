#  Copyright (c) ZenML GmbH 2023. All Rights Reserved.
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

import os
from tempfile import TemporaryDirectory

import pytest
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import SQLModel

from tests.unit.test_general import _test_materializer
from zenml.materializers.pydantic_materializer import (
    LEGACY_FILENAME,
    PydanticMaterializer,
)
from zenml.utils import yaml_utils


def test_pydantic_materializer():
    """Test the pydantic materializer."""

    class MyModel(BaseModel):
        a: int = 1
        b: int = 2

    model = MyModel(a=2, b=3)

    result = _test_materializer(
        step_output_type=MyModel,
        materializer_class=PydanticMaterializer,
        step_output=model,
        expected_metadata_size=2,
    )
    assert result.a == 2
    assert result.b == 3


class AliasedModel(BaseModel):
    """Model with a default on a field that has an alias."""

    lr: float = Field(default=0.001, alias="learningRate")


class NestedAliasedModel(BaseModel):
    """Model with a nested aliased model and a required aliased field."""

    inner: AliasedModel = Field(alias="innerModel")


class SerializeByAliasModel(BaseModel):
    """Model that is dumped using its aliases."""

    model_config = ConfigDict(serialize_by_alias=True)

    lr: float = Field(default=0.001, alias="learningRate")


class SQLModelWithoutAlias(SQLModel):
    """Model with a `model_validate` that can't validate by name."""

    lr: float = 0.001


@pytest.mark.parametrize(
    "model",
    [
        AliasedModel(learningRate=0.5),
        NestedAliasedModel(innerModel=AliasedModel(learningRate=0.5)),
        SerializeByAliasModel(learningRate=0.5),
        SQLModelWithoutAlias(lr=0.5),
    ],
    ids=lambda model: type(model).__name__,
)
def test_pydantic_materializer_keeps_field_values(model):
    """Tests that field values survive a round trip, with or without alias."""
    result = _test_materializer(
        step_output_type=type(model),
        materializer_class=PydanticMaterializer,
        step_output=model,
        expected_metadata_size=2,
    )
    assert result == model


def test_pydantic_materializer_loads_legacy_double_encoded_json(clean_client):
    """Tests legacy double encoded json compatibility in `load`."""

    class MyModel(BaseModel):
        a: int
        b: str

    with TemporaryDirectory(
        dir=clean_client.active_stack.artifact_store.path
    ) as artifact_uri:
        artifact_path = os.path.join(artifact_uri, LEGACY_FILENAME)
        yaml_utils.write_json(
            artifact_path,
            MyModel(a=7, b="hello").model_dump_json(),
        )

        materializer = PydanticMaterializer(uri=artifact_uri)
        result = materializer.load(MyModel)
        assert result.a == 7
        assert result.b == "hello"


def test_pydantic_materializer_loads_legacy_json_with_aliased_fields(
    clean_client,
):
    """Tests loading a legacy artifact of a model with an aliased field."""
    model = AliasedModel(learningRate=0.5)

    with TemporaryDirectory(
        dir=clean_client.active_stack.artifact_store.path
    ) as artifact_uri:
        yaml_utils.write_json(
            os.path.join(artifact_uri, LEGACY_FILENAME),
            model.model_dump_json(),
        )

        materializer = PydanticMaterializer(uri=artifact_uri)
        assert materializer.load(AliasedModel) == model
