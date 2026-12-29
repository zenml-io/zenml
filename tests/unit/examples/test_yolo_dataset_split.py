"""Offline checks for the computer vision example's YOLO export."""

import runpy
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest


@pytest.fixture
def annotator(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Load the example with lightweight stand-ins for the vision packages."""
    fo = MagicMock()
    monkeypatch.setitem(sys.modules, "fiftyone", fo)
    monkeypatch.setitem(sys.modules, "fiftyone.zoo", fo.zoo)
    monkeypatch.setitem(sys.modules, "ultralytics", MagicMock())
    fo.ViewField.return_value.is_in.side_effect = lambda paths: paths
    path = (
        Path(__file__).resolve().parents[3]
        / "examples/computer_vision/annotators/fiftyone_annotator.py"
    )
    return runpy.run_path(str(path))["FiftyOneAnnotator"]()


@pytest.mark.parametrize("size, held_out", [(2, 1), (5, 1), (50, 10)])
def test_yolo_splits(
    annotator: Any, tmp_path: Path, size: int, held_out: int
) -> None:
    """Export every image to exactly one split, independently of input order."""
    paths = [f"{i}.jpg" for i in range(size)]
    paths.append(paths[0])
    dataset = Mock()
    annotator.get_dataset = Mock(return_value=dataset)
    exports: dict[str, set[str]] = {}

    def view(selected: list[str]) -> Mock:
        def export(
            *, split: str, classes: list[str], **kwargs: object
        ) -> None:
            assert classes == ["cat", "dog"]
            exports[split] = set(selected)

        return Mock(export=export)

    dataset.match.side_effect = view
    dataset.export = view(paths).export
    dataset.values.return_value = paths
    annotator.export_to_yolo_format(
        "demo", tmp_path / "export", ["cat", "dog"]
    )
    dataset.values.assert_called_once_with("filepath")
    assert exports["train"].isdisjoint(exports["val"])
    assert exports["train"] | exports["val"] == set(paths)
    assert len(exports["val"]) == held_out

    first = exports.copy()
    paths.reverse()
    exports.clear()
    annotator.export_to_yolo_format(
        "demo", tmp_path / "export", ["cat", "dog"]
    )
    assert exports == first


@pytest.mark.parametrize("paths", [[], ["a.jpg"], ["a.jpg", "a.jpg"]])
def test_too_few_images(
    annotator: Any, tmp_path: Path, paths: list[str]
) -> None:
    """Reject an impossible split before clearing an existing export."""
    dataset = Mock()
    dataset.values.return_value = paths
    annotator.get_dataset = Mock(return_value=dataset)
    previous = tmp_path / "dataset.yaml"
    previous.touch()
    with pytest.raises(ValueError, match="at least two distinct"):
        annotator.export_to_yolo_format("demo", tmp_path)
    assert previous.exists()
