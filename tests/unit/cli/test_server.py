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
"""Tests for server CLI commands."""

from importlib import import_module
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

server_module = import_module("zenml.cli.server")


def test_show_passes_local_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """`zenml server show --local` shows the local server's dashboard."""
    show = MagicMock()
    monkeypatch.setattr(server_module.zenml, "show", show)

    result = CliRunner().invoke(server_module.show, ["--local"])

    assert result.exit_code == 0, result.output
    show.assert_called_once_with(local=True, ngrok_token=None)
