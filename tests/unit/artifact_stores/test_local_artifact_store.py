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
from pathlib import Path
from uuid import uuid4

import pytest
from pytest_mock import MockerFixture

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
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "true")

    artifact_store, outside_file = _in_memory_traversal_store(
        tmp_path, monkeypatch
    )
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "false")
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
def test_in_memory_uris_are_client_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: bool
) -> None:
    """The SDK keeps its in-memory shortcut, even opted-in servers enforce roots."""
    if server:
        monkeypatch.setenv(ENV_ZENML_SERVER, "true")
        monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "true")
    else:
        monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)

    artifact_store, _ = _in_memory_traversal_store(tmp_path, monkeypatch)
    file_uri = "memory://../../outside/file.txt"
    assert os.path.exists(file_uri)

    if server:
        with pytest.raises(FileNotFoundError):
            artifact_store.exists(file_uri)
    else:
        assert artifact_store.exists(file_uri) is True


@pytest.mark.parametrize(
    "root", ["memory://folder", "s3:", "custom://store", "file:///data"]
)
def test_local_root_rejects_uri_schemes(root: str) -> None:
    """Reject scheme-like root names before filesystem initialization."""
    with pytest.raises(ArtifactStoreInterfaceError):
        LocalArtifactStoreConfig(path=root)


@pytest.mark.parametrize("allow_local", [None, "false"])
def test_server_rejects_local_store_before_initialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    allow_local: str | None,
) -> None:
    """Reject construction before accessing the root, while permitting config models."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    if allow_local is None:
        monkeypatch.delenv(
            ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, raising=False
        )
    else:
        monkeypatch.setenv(
            ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, allow_local
        )
    root = tmp_path / "store"
    config = LocalArtifactStoreConfig(path=str(root))
    assert config.model_dump()["path"] == str(root)
    path_property = mocker.patch.object(
        LocalArtifactStore,
        "path",
        new_callable=mocker.PropertyMock,
        side_effect=AssertionError("The root must not be accessed."),
    )
    with pytest.raises(IllegalOperationError, match="cannot be instantiated"):
        LocalArtifactStore(
            name="fixture",
            id=uuid4(),
            config=config,
            flavor="local",
            type=StackComponentType.ARTIFACT_STORE,
            user=uuid4(),
            created=datetime.now(),
            updated=datetime.now(),
        )
    path_property.assert_not_called()
    assert not root.exists()


def test_cached_server_local_store_denies_io_before_path_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local backend must deny every operation even with URI-like arguments."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "true")
    store, outside = _in_memory_traversal_store(tmp_path, monkeypatch)
    monkeypatch.delenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, raising=False)
    assert not Path(store.path).exists()
    uri = "s3://example/object"
    for operation in (
        lambda: store.exists(uri),
        lambda: store.open(path=uri.encode()),
        lambda: store.makedirs(store.path),
        lambda: store.stat(str(outside)),
        lambda: store.copyfile(uri, str(outside)),
        lambda: store.rename(str(outside), uri),
        lambda: store.rmtree(uri),
        lambda: store.walk(uri),
        lambda: store.glob(uri),
    ):
        with pytest.raises(IllegalOperationError):
            operation()
    assert outside.read_text() == "content"
    assert not Path(store.path).exists()


def test_server_checks_both_local_paths_and_cached_store_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allow legitimate opt-in access and confine it to the store directory."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "true")
    store, outside = _in_memory_traversal_store(tmp_path, monkeypatch)
    root = Path(store.path)
    store.makedirs(str(root))
    inside = root / "inside"
    with store.open(str(inside), "w") as stream:
        stream.write("inside")
    assert store.exists(str(inside))
    link = root / "link"
    link.symlink_to(outside.parent, target_is_directory=True)
    with pytest.raises(IllegalOperationError, match="Wildcard"):
        store.glob(str(root / "*" / outside.name))
    with pytest.raises(FileNotFoundError):
        store.exists(outside)
    for path in (
        root.with_name("store-other"),
        link / outside.name,
        root / ".." / "outside",
    ):
        with pytest.raises(FileNotFoundError):
            store.open(str(path), "w")
        with pytest.raises(FileNotFoundError):
            store.rename(src=str(inside), dst=str(path))
        with pytest.raises(FileNotFoundError):
            store.copyfile(str(inside), str(path))
    assert outside.read_text() == "content"
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, "false")
    with pytest.raises(IllegalOperationError):
        store.open(str(inside))
