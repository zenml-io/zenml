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
"""Tests for the analytics CLI commands."""

from importlib import import_module
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from click.testing import CliRunner

from zenml.analytics.enums import AnalyticsEvent

config_module = import_module("zenml.cli.config")


class _FakeGlobalConfiguration:
    """Minimal stand-in for GlobalConfiguration in CLI unit tests."""

    def __init__(
        self,
        *,
        analytics_opt_in: bool = True,
        uses_local_store: bool = True,
        fail_on_store_access: bool = False,
    ) -> None:
        self.analytics_opt_in = analytics_opt_in
        self.uses_local_store = uses_local_store
        self.fail_on_store_access = fail_on_store_access
        self.store_accessed = False

    @property
    def zen_store(self) -> None:
        if self.fail_on_store_access:
            raise AssertionError("zen_store should not be initialized")
        self.store_accessed = True
        return None


@pytest.mark.parametrize(
    "args, config_exists, expected",
    [
        (
            ["--scope", "project"],
            False,
            {"install_scope": "project", "new_config": True},
        ),
        ([], True, {"new_config": False}),
    ],
)
def test_report_install_tracks_one_script_install_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    args: List[str],
    config_exists: bool,
    expected: Dict[str, Any],
) -> None:
    """The install script's report sends one event naming the install method."""
    if config_exists:
        (tmp_path / "config.yaml").write_text("analytics_opt_in: true\n")
    fake_gc = _FakeGlobalConfiguration()
    tracked: List[Tuple[Any, Dict[str, Any]]] = []
    monkeypatch.setenv("ZENML_CONFIG_PATH", str(tmp_path))
    monkeypatch.setattr(config_module, "GlobalConfiguration", lambda: fake_gc)
    monkeypatch.setattr(
        config_module,
        "track",
        lambda event, metadata: tracked.append((event, metadata)),
    )

    result = CliRunner().invoke(
        config_module.analytics, ["report-install", *args]
    )

    assert result.exit_code == 0, result.output
    assert fake_gc.store_accessed
    assert tracked == [
        (
            AnalyticsEvent.INSTALL_SCRIPT_COMPLETED,
            {"install_method": "script", **expected},
        )
    ]
    assert config_module.report_install.hidden


@pytest.mark.parametrize(
    "analytics_opt_in, uses_local_store",
    [
        (False, True),
        (True, False),
    ],
)
def test_report_install_skips_store_setup_when_opted_out_or_non_local_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    analytics_opt_in: bool,
    uses_local_store: bool,
) -> None:
    """Opt-out and non-SQLite stores return early without initializing the store."""
    fake_gc = _FakeGlobalConfiguration(
        analytics_opt_in=analytics_opt_in,
        uses_local_store=uses_local_store,
        fail_on_store_access=True,
    )
    tracked: List[Tuple[Any, Dict[str, Any]]] = []
    monkeypatch.setenv("ZENML_CONFIG_PATH", str(tmp_path))
    monkeypatch.setattr(config_module, "GlobalConfiguration", lambda: fake_gc)
    monkeypatch.setattr(
        config_module,
        "track",
        lambda event, metadata: tracked.append((event, metadata)),
    )

    result = CliRunner().invoke(
        config_module.analytics, ["report-install", "--scope", "global"]
    )

    assert result.exit_code == 0, result.output
    assert tracked == []
