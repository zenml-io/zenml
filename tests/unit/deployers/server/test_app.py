#  Copyright (c) ZenML GmbH 2025. All Rights Reserved.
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
"""Unit tests for the deployment application server arguments."""

import pytest

from zenml.deployers.server.app import _create_arg_parser

ENV_VAR = "ZENML_UVICORN_RELOAD"


@pytest.mark.parametrize(
    "args, expected",
    [([], None), (["--reload"], True), (["--no-reload"], False)],
)
def test_reload_argument(monkeypatch, args, expected):
    """The local deployer passes `--reload` without a value."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert _create_arg_parser().parse_args(args).reload is expected


@pytest.mark.parametrize("value, expected", [("true", True), ("false", False)])
def test_reload_environment_variable(monkeypatch, value, expected):
    """The environment variable is parsed as a boolean."""
    monkeypatch.setenv(ENV_VAR, value)
    assert _create_arg_parser().parse_args([]).reload is expected
