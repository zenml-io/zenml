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

import os
import platform
from datetime import datetime
from uuid import uuid4

import pytest

from zenml.artifact_stores import LocalArtifactStore, LocalArtifactStoreConfig
from zenml.constants import (
    ENV_ZENML_SERVER,
    ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS,
)
from zenml.enums import StackComponentType
from zenml.exceptions import ArtifactStoreInterfaceError, IllegalOperationError


def test_local_artifact_store_attributes():
    """Tests that the basic attributes of the local artifact store are set correctly."""
    artifact_store = LocalArtifactStore(
        name="",
        id=uuid4(),
        config=LocalArtifactStoreConfig(),
        flavor="default",
        type=StackComponentType.ARTIFACT_STORE,
        user=uuid4(),
        created=datetime.now(),
        updated=datetime.now(),
    )
    assert artifact_store.type == StackComponentType.ARTIFACT_STORE
    assert artifact_store.flavor == "default"


def test_local_artifact_store_only_supports_local_paths():
    """Checks that a local artifact store can only be initialized with a local
    path."""
    with pytest.raises(ArtifactStoreInterfaceError):
        LocalArtifactStore(
            name="",
            id=uuid4(),
            config=LocalArtifactStoreConfig(path="gs://remote/path"),
            flavor="default",
            type=StackComponentType.ARTIFACT_STORE,
            user=uuid4(),
            created=datetime.now(),
            updated=datetime.now(),
        )

    with pytest.raises(ArtifactStoreInterfaceError):
        LocalArtifactStore(
            name="",
            id=uuid4(),
            config=LocalArtifactStoreConfig(path="s3://remote/path"),
            flavor="default",
            type=StackComponentType.ARTIFACT_STORE,
            user=uuid4(),
            created=datetime.now(),
            updated=datetime.now(),
        )

    with pytest.raises(ArtifactStoreInterfaceError):
        LocalArtifactStore(
            name="",
            id=uuid4(),
            config=LocalArtifactStoreConfig(path="hdfs://remote/path"),
            flavor="default",
            type=StackComponentType.ARTIFACT_STORE,
            user=uuid4(),
            created=datetime.now(),
            updated=datetime.now(),
        )

    artifact_store = LocalArtifactStore(
        name="",
        id=uuid4(),
        config=LocalArtifactStoreConfig(path=os.getcwd()),
        flavor="default",
        type=StackComponentType.ARTIFACT_STORE,
        user=uuid4(),
        created=datetime.now(),
        updated=datetime.now(),
    )
    assert artifact_store.path == os.getcwd()


def _in_memory_traversal_store(tmp_path, monkeypatch):
    working_directory = tmp_path / "cwd"
    (working_directory / "memory:").mkdir(parents=True)
    monkeypatch.chdir(working_directory)

    outside_directory = tmp_path / "outside"
    outside_directory.mkdir()
    outside_file = outside_directory / "file.txt"
    outside_file.write_text("content")

    artifact_store = LocalArtifactStore(
        name="",
        id=uuid4(),
        config=LocalArtifactStoreConfig(path=str(tmp_path / "store")),
        flavor="default",
        type=StackComponentType.ARTIFACT_STORE,
        user=uuid4(),
        created=datetime.now(),
        updated=datetime.now(),
    )
    return artifact_store, outside_file


@pytest.mark.skipif(
    platform.system() == "Windows",
    reason="Windows does not allow colons in directory names",
)
def test_rejects_in_memory_uri_traversal_without_local_file_access(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "false")

    artifact_store, outside_file = _in_memory_traversal_store(
        tmp_path, monkeypatch
    )
    directory_uri = "memory://../../outside"
    file_uri = f"{directory_uri}/file.txt"
    assert os.path.exists(file_uri)

    with pytest.raises(IllegalOperationError):
        artifact_store.open(file_uri)

    with pytest.raises(IllegalOperationError):
        artifact_store.open(file_uri.encode())

    with pytest.raises(IllegalOperationError):
        artifact_store.exists(file_uri)

    with pytest.raises(IllegalOperationError):
        artifact_store.remove(file_uri)

    with pytest.raises(IllegalOperationError):
        artifact_store.rmtree(directory_uri)

    assert outside_file.read_text() == "content"


@pytest.mark.skipif(
    platform.system() == "Windows",
    reason="Windows does not allow colons in directory names",
)
@pytest.mark.parametrize("server", [False, True])
def test_in_memory_uris_short_circuit_with_local_file_access(
    tmp_path, monkeypatch, server
):
    if server:
        monkeypatch.setenv(ENV_ZENML_SERVER, "true")
        monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "true")
    else:
        monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)

    artifact_store, _ = _in_memory_traversal_store(tmp_path, monkeypatch)
    file_uri = "memory://../../outside/file.txt"
    assert os.path.exists(file_uri)

    assert artifact_store.exists(file_uri) is True
