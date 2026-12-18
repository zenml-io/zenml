#  Copyright (c) ZenML GmbH 2021. All Rights Reserved.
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

import urllib.request
from pathlib import Path
from typing import Any

import pytest

from zenml.utils import yaml_utils


def test_is_yaml_detects_yaml_extensions() -> None:
    """Test detection of YAML file extensions."""
    assert yaml_utils.is_yaml("config.yaml")
    assert yaml_utils.is_yaml("config.yml")


def test_is_yaml_returns_false_for_other_extensions() -> None:
    """Test that non-YAML extensions return ``False``."""
    assert not yaml_utils.is_yaml("config.txt")
    assert not yaml_utils.is_yaml("notyaml")


def test_validate_json_schema_value_accepts_valid_value() -> None:
    """Valid values are returned unchanged."""
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}}

    assert yaml_utils.validate_json_schema_value({"x": 1}, schema) == {"x": 1}


def test_validate_json_schema_value_rejects_mismatch() -> None:
    """Values that do not match the schema raise a ValueError."""
    schema = {"type": "integer"}

    with pytest.raises(ValueError, match="does not match"):
        yaml_utils.validate_json_schema_value("text", schema)


def test_validate_json_schema_value_resolves_internal_refs() -> None:
    """References within the schema itself still resolve."""
    schema = {
        "$defs": {"count": {"type": "integer"}},
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/count"}},
    }

    yaml_utils.validate_json_schema_value({"x": 1}, schema)
    with pytest.raises(ValueError, match="does not match"):
        yaml_utils.validate_json_schema_value({"x": "a"}, schema)


def test_validate_json_schema_value_does_not_read_file_refs(
    tmp_path: Path,
) -> None:
    """External file references are not read or echoed back."""
    secret_file = tmp_path / "secret.json"
    secret_file.write_text('{"private_key": "do-not-leak"}')
    schema = {"$ref": f"{secret_file.as_uri()}#/missing"}

    with pytest.raises(ValueError) as exc_info:
        yaml_utils.validate_json_schema_value({}, schema)

    assert "do-not-leak" not in str(exc_info.value)
    assert "cannot be resolved" in str(exc_info.value)


def test_validate_json_schema_value_does_not_fetch_http_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External HTTP references are never fetched."""

    def _fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("External reference was fetched.")

    monkeypatch.setattr(urllib.request, "urlopen", _fail)
    schema = {"$ref": "http://127.0.0.1:1/schema.json"}

    with pytest.raises(ValueError, match="cannot be resolved"):
        yaml_utils.validate_json_schema_value({}, schema)


def test_validate_json_schema_value_rejects_invalid_schema() -> None:
    """Invalid schemas raise a ValueError."""
    with pytest.raises(ValueError, match="invalid"):
        yaml_utils.validate_json_schema_value(1, {"type": 12})
