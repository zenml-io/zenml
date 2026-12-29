"""Offline version checks for the computer vision inference example."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import zenml
import zenml.client


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
def test_detection_reports_loaded_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warm: bool
) -> None:
    """A newer artifact must not change the version of a model in memory."""
    example = Path(__file__).resolve().parents[3] / "examples/computer_vision"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=Mock))
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace(Image=Mock()))
    cv2 = Mock()
    cv2.imencode.return_value = (True, b"image")
    monkeypatch.setitem(sys.modules, "cv2", cv2)

    result = Mock(orig_shape=(1, 1), boxes=[])
    model = Mock(return_value=[result])
    version = "1" if warm else "2"
    artifact = Mock(version=version)
    artifact.load.return_value = model
    client = Mock()
    client.get_artifact_version.return_value = artifact
    monkeypatch.setattr(zenml.client, "Client", lambda: client)
    state = None
    if warm:
        init_model = runpy.run_path(str(example / "pipelines/hooks.py"))[
            "init_model"
        ]
        state = init_model()
        client.get_artifact_version.return_value = Mock(version="2")

    context = SimpleNamespace(pipeline_state=state)
    monkeypatch.setattr(zenml, "get_step_context", lambda: context)
    detect = runpy.run_path(str(example / "steps/inference.py"))[
        "run_detection"
    ]
    image = tmp_path / "input.jpg"
    image.touch()
    output, _ = detect.entrypoint(str(image))

    model.assert_called_once()
    assert output["model_version"] == version
    client.get_artifact_version.assert_called_once_with(
        name_id_or_prefix="yolo-model"
    )
