"""Offline checks for the computer vision example's detection metrics."""

import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest


@pytest.mark.parametrize(
    "ap50, ap75, cat_ap", [(1.0, 0.0, 1.0), (0.8, 0.4, 0.9), (-1, -1, -1)]
)
def test_detection_map(
    monkeypatch: pytest.MonkeyPatch, ap50: float, ap75: float, cat_ap: float
) -> None:
    """Read threshold-specific COCO scores and distinguish zero from no data."""
    fo = MagicMock()
    monkeypatch.setitem(sys.modules, "fiftyone", fo)
    monkeypatch.setitem(sys.modules, "fiftyone.zoo", fo.zoo)
    monkeypatch.setitem(sys.modules, "ultralytics", MagicMock())
    path = (
        Path(__file__).resolve().parents[3]
        / "examples/computer_vision/annotators/fiftyone_annotator.py"
    )
    annotator = runpy.run_path(str(path))["FiftyOneAnnotator"]()
    dataset = fo.load_dataset.return_value
    results = []
    for score in (ap50, ap75):
        result = Mock(classes=["cat"])
        result.metrics.return_value = {"precision": 0.5}
        result.mAP.return_value = score
        result.report.return_value = {
            "cat": {"precision": 0.5},
            "accuracy": 0.5,
        }
        results.append(result)
    results[0].mAP.side_effect = [ap50, cat_ap]
    dataset.evaluate_detections.side_effect = results
    metrics = annotator.evaluate_predictions("demo", "pred_v1", "truth")

    assert metrics["mAP_50"] == (None if ap50 < 0 else ap50)
    assert metrics["mAP_75"] == (None if ap75 < 0 else ap75)
    assert metrics["class_metrics"]["cat"]["mAP"] == (
        None if cat_ap < 0 else cat_ap
    )
    assert metrics["class_metrics"]["cat"]["precision"] == 0.5
    assert metrics["eval_keys"] == ["eval_pred_v1_50", "eval_pred_v1_75"]
    results[0].mAP.assert_called_with(classes=["cat"])
    calls = dataset.evaluate_detections.call_args_list
    assert len(calls) == 2
    for call, iou in zip(calls, (0.5, 0.75)):
        assert call.args == ("pred_v1",)
        assert call.kwargs["gt_field"] == "truth"
        assert call.kwargs["compute_mAP"]
        assert call.kwargs["method"] == "coco"
        assert call.kwargs["iou"] == iou
        assert call.kwargs["iou_threshs"] == [iou]
