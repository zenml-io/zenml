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
"""Unit tests for SDK server settings updates."""

import logging

import pytest
from pytest_mock import MockerFixture

from zenml.client import Client
from zenml.models import ServerSettingsUpdate


def test_update_server_settings_warns_and_ignores_onboarding_state(
    clean_client: Client,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tests that deprecated `updated_onboarding_state` warns and is ignored.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        mocker: Fixture for spying on the store update call.
        caplog: Pytest log capture fixture.
    """
    initial_onboarding_state = clean_client.zen_store.get_onboarding_state()
    update_spy = mocker.spy(
        type(clean_client.zen_store), "update_server_settings"
    )

    with caplog.at_level(logging.WARNING, logger="zenml.client"):
        updated = clean_client.update_server_settings(
            updated_name="my-zenml-server",
            updated_enable_analytics=True,
            updated_onboarding_state={"connect_zenml": True},
        )

    assert updated.server_name == "my-zenml-server"
    assert updated.enable_analytics is True
    assert "updated_onboarding_state" in caplog.text
    assert "deprecated" in caplog.text

    update_spy.assert_called_once()
    settings_update = update_spy.call_args.args[-1]
    assert isinstance(settings_update, ServerSettingsUpdate)
    assert settings_update.server_name == "my-zenml-server"
    assert not hasattr(settings_update, "onboarding_state")
    assert (
        clean_client.zen_store.get_onboarding_state()
        == initial_onboarding_state
    )


def test_update_server_settings_without_onboarding_state_does_not_warn(
    clean_client: Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tests that omitting `updated_onboarding_state` logs no deprecation warning.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        caplog: Pytest log capture fixture.
    """
    with caplog.at_level(logging.WARNING, logger="zenml.client"):
        updated = clean_client.update_server_settings(
            updated_name="another-server",
            updated_enable_analytics=False,
        )

    assert updated.server_name == "another-server"
    assert updated.enable_analytics is False
    assert "updated_onboarding_state" not in caplog.text


def test_update_server_settings_preserves_unspecified_fields(
    clean_client: Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tests that single-field and onboarding-only updates preserve other fields.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        caplog: Pytest log capture fixture.
    """
    clean_client.update_server_settings(
        updated_name="initial-server",
        updated_logo_url="https://example.com/logo.png",
        updated_enable_analytics=False,
    )

    with caplog.at_level(logging.WARNING, logger="zenml.client"):
        after_onboarding = clean_client.update_server_settings(
            updated_onboarding_state={"connect_zenml": True},
        )

    assert after_onboarding.server_name == "initial-server"
    assert after_onboarding.logo_url == "https://example.com/logo.png"
    assert after_onboarding.enable_analytics is False
    assert "updated_onboarding_state" in caplog.text

    after_rename = clean_client.update_server_settings(
        updated_name="renamed-server",
    )
    assert after_rename.server_name == "renamed-server"
    assert after_rename.logo_url == "https://example.com/logo.png"
    assert after_rename.enable_analytics is False
