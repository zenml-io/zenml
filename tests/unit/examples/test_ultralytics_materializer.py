"""Offline tests for the computer vision example's YOLO materializer."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zenml.io import fileio
from zenml.materializers.base_materializer import BaseMaterializer


@pytest.fixture
def materializer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> BaseMaterializer:
    """Load the example without installing Ultralytics or registering a fake model."""
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=Mock))
    monkeypatch.setattr(BaseMaterializer, "SKIP_REGISTRATION", True)
    path = (
        Path(__file__).parents[3]
        / "examples/computer_vision/materializers/ultralytics_materializer.py"
    )
    cls = runpy.run_path(str(path))["UltralyticsYOLOMaterializer"]
    return cls(uri=str(tmp_path / "artifact"))


def test_exported_weights(materializer: BaseMaterializer) -> None:
    """Copy newly exported weights before removing the temporary directory."""
    model = Mock(trainer=None, ckpt_path=None)
    model.save.side_effect = lambda path: Path(path).write_bytes(b"exported")
    materializer.save(model)
    assert (Path(materializer.uri) / "model.pt").read_bytes() == b"exported"
    assert not Path(model.save.call_args.args[0]).parent.exists()


def test_existing_checkpoint(
    materializer: BaseMaterializer, tmp_path: Path
) -> None:
    """Reuse existing weights without exporting or deleting the checkpoint."""
    checkpoint = tmp_path / "checkpoint.pt"
    checkpoint.write_bytes(b"checkpoint")
    model = Mock(trainer=None, ckpt_path=str(checkpoint))
    materializer.save(model)
    model.save.assert_not_called()
    assert (
        Path(materializer.uri) / "model.pt"
    ).read_bytes() == checkpoint.read_bytes()


def test_copy_failure(
    materializer: BaseMaterializer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Propagate copy errors and clean up temporary weights."""
    model = Mock(trainer=None, ckpt_path=None)
    model.save.side_effect = lambda path: Path(path).write_bytes(b"exported")
    monkeypatch.setattr(
        fileio, "copy", Mock(side_effect=OSError("copy failed"))
    )
    with pytest.raises(OSError, match="copy failed"):
        materializer.save(model)
    assert not Path(model.save.call_args.args[0]).parent.exists()


def test_missing_export(materializer: BaseMaterializer) -> None:
    """Keep the diagnostic when the model produces no weights."""
    model = Mock(trainer=None, ckpt_path=None)
    with pytest.raises(
        FileNotFoundError, match="Could not locate or create YOLO"
    ):
        materializer.save(model)
    assert not Path(materializer.uri).exists()
