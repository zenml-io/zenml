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
"""Unit tests for pipeline run describe and compare CLI helpers."""

import csv
import io
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

import click
import pytest
import yaml
from click.testing import CliRunner

from zenml.cli import pipeline_run_display
from zenml.cli import utils as cli_utils
from zenml.cli.cli import cli
from zenml.enums import ArtifactType, ExecutionStatus
from zenml.metadata.metadata_types import DType, Path, StorageSize, Uri


def _make_artifact(
    name: str = "model",
    version: str = "1",
    uri: str = "s3://bucket/artifacts/model",
    artifact_type: ArtifactType = ArtifactType.MODEL,
    permission_denied: bool = False,
) -> Any:
    if permission_denied:

        class _DeniedArtifact:
            def __init__(self) -> None:
                self.id = uuid4()
                self.permission_denied = True

            @property
            def artifact(self) -> Any:
                raise RuntimeError("permission denied")

            @property
            def uri(self) -> Any:
                raise RuntimeError("permission denied")

        return _DeniedArtifact()

    return SimpleNamespace(
        id=uuid4(),
        permission_denied=False,
        artifact=SimpleNamespace(name=name),
        version=version,
        type=artifact_type,
        uri=uri,
    )


def _make_step(
    pipeline_run_id: UUID,
    name: str,
    status: ExecutionStatus = ExecutionStatus.COMPLETED,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    parameters: Optional[Dict[str, Any]] = None,
    run_metadata: Optional[Dict[str, Any]] = None,
    outputs: Optional[Dict[str, List[Any]]] = None,
    original_step_run_id: Optional[UUID] = None,
    exception_info: Optional[SimpleNamespace] = None,
) -> SimpleNamespace:
    created = start_time or datetime(2026, 1, 1, 12, 0, 0)
    return SimpleNamespace(
        id=uuid4(),
        pipeline_run_id=pipeline_run_id,
        name=name,
        status=status,
        created=created,
        start_time=start_time,
        end_time=end_time,
        original_step_run_id=original_step_run_id,
        config=SimpleNamespace(parameters=parameters or {}),
        run_metadata=run_metadata or {},
        outputs=outputs or {},
        exception_info=exception_info,
    )


def _make_run(
    name: str = "exp_pipeline-2026_01_01-12_00_00",
    index: int = 1,
    pipeline_name: str = "exp_pipeline",
    status: ExecutionStatus = ExecutionStatus.COMPLETED,
    status_reason: Optional[str] = None,
    stack_name: Optional[str] = "default",
    owner_name: Optional[str] = "alice",
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    tags: Optional[List[str]] = None,
    parameters: Optional[Dict[str, Any]] = None,
    run_metadata: Optional[Dict[str, Any]] = None,
    exception_info: Optional[SimpleNamespace] = None,
    project_id: Optional[UUID] = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        project_id=project_id or uuid4(),
        name=name,
        index=index,
        pipeline=SimpleNamespace(name=pipeline_name)
        if pipeline_name
        else None,
        status=status,
        get_body=lambda: SimpleNamespace(status_reason=status_reason),
        stack=SimpleNamespace(name=stack_name) if stack_name else None,
        user=SimpleNamespace(name=owner_name) if owner_name else None,
        start_time=start_time,
        end_time=end_time,
        tags=[SimpleNamespace(name=tag) for tag in (tags or [])],
        config=SimpleNamespace(parameters=parameters or {}),
        run_metadata=run_metadata or {},
        exception_info=exception_info,
    )


def test_build_run_description_complete_ordered_and_strict_json() -> None:
    run = _make_run(
        name="train_pipe-001",
        index=4,
        status=ExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 12, 0, 0),
        end_time=datetime(2026, 1, 1, 12, 0, 15, tzinfo=timezone.utc),
        tags=["zeta", "alpha"],
        parameters={"lr": 0.001, "nested": {"batch_size": 32}},
        run_metadata={
            "uri": Uri("s3://bucket/run"),
            "size": StorageSize(2048),
            "labels": {"b", "a"},
            "diverged": float("nan"),
            "huge": float("inf"),
            "neg_huge": float("-inf"),
        },
    )
    eval_step = _make_step(
        pipeline_run_id=run.id,
        name="evaluate",
        status=ExecutionStatus.SKIPPED,
        start_time=datetime(2026, 1, 1, 12, 0, 10),
        end_time=datetime(2026, 1, 1, 12, 0, 15),
        run_metadata={"accuracy": 0.92, "dtype": DType("float32")},
        original_step_run_id=uuid4(),
    )
    artifact = _make_artifact(
        name="trained_model", version="2", uri="s3://bucket/model/2"
    )
    denied_artifact = _make_artifact(permission_denied=True)
    train_step = _make_step(
        pipeline_run_id=run.id,
        name="train",
        status=ExecutionStatus.CACHED,
        start_time=datetime(2026, 1, 1, 12, 0, 0),
        end_time=datetime(2026, 1, 1, 12, 0, 10),
        parameters={"epochs": 10},
        run_metadata={"path": Path("/data/train.csv")},
        outputs={"model": [artifact], "restricted": [denied_artifact]},
        original_step_run_id=uuid4(),
    )

    desc = pipeline_run_display.build_run_description(
        run=run,  # type: ignore[arg-type]
        steps=[eval_step, train_step],  # type: ignore[list-item]
        dashboard_url="https://dashboard.example/runs/1",
    )

    assert desc["id"] == str(run.id)
    assert desc["index"] == 4
    assert desc["duration_seconds"] == 15.0
    assert desc["tags"] == ["alpha", "zeta"]
    assert desc["run_metadata"] == {
        "uri": "s3://bucket/run",
        "size": 2048,
        "labels": ["a", "b"],
        "diverged": "NaN",
        "huge": "Infinity",
        "neg_huge": "-Infinity",
    }
    assert desc["dashboard_url"] == "https://dashboard.example/runs/1"

    assert [s["name"] for s in desc["steps"]] == ["train", "evaluate"]
    assert desc["steps"][0]["cached"] is True
    assert desc["steps"][0]["outputs"]["model"] == [
        {
            "id": str(artifact.id),
            "name": "trained_model",
            "version": "2",
            "type": ArtifactType.MODEL.value,
            "uri": "s3://bucket/model/2",
        }
    ]
    assert desc["steps"][0]["outputs"]["restricted"] == [
        {
            "id": str(denied_artifact.id),
            "name": None,
            "version": None,
            "type": None,
            "uri": None,
            "permission_denied": True,
        }
    ]
    # Replayed skipped steps have original_step_run_id set but are NOT cached.
    assert desc["steps"][1]["status"] == "skipped"
    assert desc["steps"][1]["cached"] is False
    assert desc["steps"][1]["run_metadata"] == {
        "accuracy": 0.92,
        "dtype": "float32",
    }
    # Strict JSON serialization must reject bare NaN/Infinity tokens.
    strict_json = json.dumps(desc, allow_nan=False)
    assert json.loads(strict_json)["run_metadata"]["diverged"] == "NaN"


def test_build_run_comparison_diffs_deduplicates_and_matches_metrics() -> None:
    run1 = _make_run(
        name="exp-1",
        index=1,
        parameters={"lr": 0.01, "seed": 42, "opt": {"beta": 0.9}},
        run_metadata={"run_note": "baseline", "blob": {"a": 1}},
    )
    run2 = _make_run(
        name="exp-2",
        index=2,
        parameters={"lr": 0.001, "seed": 42, "opt": {"beta": 0.95}},
        run_metadata={"run_note": "tuned", "blob": {"a": 2}},
    )
    steps1 = [
        _make_step(
            run1.id,
            "train",
            start_time=datetime(2026, 1, 1, 12, 0, 0),
            # `lr` mirrors pipeline param verbatim -> deduplicated;
            # `scaled_lr` differs -> kept; `flag` differs bool vs int -> kept.
            parameters={
                "lr": 0.01,
                "scaled_lr": 0.02,
                "epochs": 5,
                "flag": True,
            },
            run_metadata={"loss": 0.45},
        ),
        _make_step(
            run1.id,
            "evaluate",
            start_time=datetime(2026, 1, 1, 12, 1, 0),
            run_metadata={"accuracy": 0.81, "loss": 0.50},
        ),
    ]
    steps2 = [
        _make_step(
            run2.id,
            "train",
            start_time=datetime(2026, 1, 1, 13, 0, 0),
            parameters={
                "lr": 0.001,
                "scaled_lr": 0.004,
                "epochs": 5,
                "flag": 1,
            },
            run_metadata={"loss": 0.22},
        ),
        _make_step(
            run2.id,
            "evaluate",
            start_time=datetime(2026, 1, 1, 13, 1, 0),
            run_metadata={"accuracy": 0.91, "loss": 0.25},
        ),
    ]

    comparison, unmatched = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
    )

    assert unmatched == []
    assert comparison["parameter_keys"] == [
        "lr",
        "opt.beta",
        "train.scaled_lr",
        "train.flag",
    ]
    assert comparison["differing_parameter_keys"] == [
        "lr",
        "opt.beta",
        "train.scaled_lr",
        "train.flag",
    ]
    assert comparison["metric_keys"] == [
        "blob.a",
        "train::loss",
        "evaluate::accuracy",
        "evaluate::loss",
    ]
    assert comparison["runs"][0]["metrics"]["blob.a"] == 1
    assert comparison["runs"][1]["metrics"]["blob.a"] == 2

    # Bare metric matches both steps that logged `loss`; explicit filter also
    # opts into string metadata (`run_note`); unmatched is reported.
    filtered, unmatched = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
        metric_filters=[
            "accuracy",
            "loss",
            "train::loss",
            "run_note",
            "does_not_exist",
        ],
        include_all_params=True,
    )
    assert unmatched == ["does_not_exist"]
    assert filtered["metric_keys"] == [
        "evaluate::accuracy",
        "train::loss",
        "evaluate::loss",
        "run_note",
    ]
    assert filtered["runs"][0]["metrics"]["run_note"] == "baseline"
    assert "seed" in filtered["parameter_keys"]
    assert "train.epochs" in filtered["parameter_keys"]
    assert "train.lr" not in filtered["parameter_keys"]


def test_build_run_comparison_handles_key_collisions_and_nan() -> None:
    run1 = _make_run(
        name="r1",
        index=1,
        parameters={
            "a": None,
            "b": float("nan"),
            "cfg": {"x.y": 1, "x": {"y": 10}},
        },
        run_metadata={"eval::acc": 0.5},
    )
    run2 = _make_run(
        name="r2",
        index=2,
        parameters={
            "b": float("nan"),
            "cfg": {"x.y": 2, "x": {"y": 10}},
        },
        run_metadata={"eval::acc": 0.6},
    )
    steps1 = [_make_step(run1.id, "eval", run_metadata={"acc": 0.8})]
    steps2 = [_make_step(run2.id, "eval", run_metadata={"acc": 0.9})]

    comparison, _ = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
    )
    # `a` differs (None vs missing); `b` is NaN in both (equal);
    # literal `cfg.x.y` change is preserved instead of overwritten by nested `cfg.x.y`.
    assert comparison["differing_parameter_keys"] == ["a", "cfg.x.y"]
    # Both run-level `eval::acc` and step-level `eval::acc` survive collision.
    assert comparison["metric_keys"] == ["run:eval::acc", "eval::acc"]
    assert json.loads(json.dumps(comparison, allow_nan=False))


def test_build_run_comparison_flattens_nested_metadata_and_skips_strings() -> (
    None
):
    run1 = _make_run(
        name="remote-1",
        index=1,
        run_metadata={
            "orchestrator_run_id": "k8s-job-111",
            "orchestrator_url": Uri("https://k8s.example/jobs/111"),
        },
    )
    run2 = _make_run(
        name="remote-2",
        index=2,
        run_metadata={
            "orchestrator_run_id": "k8s-job-222",
            "orchestrator_url": Uri("https://k8s.example/jobs/222"),
        },
    )
    steps1 = [
        _make_step(
            run1.id,
            "train",
            run_metadata={
                "evaluation_metrics": {
                    "accuracy": 0.85,
                    "f1": 0.80,
                    "label": "baseline",
                },
                "converged": True,
                "loss": 0.25,
                "mlflow_run_id": "mlflow-aaa",
                "experiment_tracker_url": Uri("https://mlflow.example/aaa"),
            },
        )
    ]
    steps2 = [
        _make_step(
            run2.id,
            "train",
            run_metadata={
                "evaluation_metrics": {
                    "accuracy": 0.92,
                    "f1": 0.89,
                    "label": "tuned",
                },
                "converged": False,
                "loss": float("nan"),
                "mlflow_run_id": "mlflow-bbb",
                "experiment_tracker_url": Uri("https://mlflow.example/bbb"),
            },
        )
    ]

    comparison, unmatched = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
    )
    assert unmatched == []
    # Only numbers, bools, and non-finite float tokens are auto-selected;
    # orchestrator/tracker strings and nested string labels are omitted.
    assert comparison["metric_keys"] == [
        "train::evaluation_metrics.accuracy",
        "train::evaluation_metrics.f1",
        "train::converged",
        "train::loss",
    ]
    assert comparison["runs"][0]["metrics"][
        "train::evaluation_metrics.accuracy"
    ] == pytest.approx(0.85)
    assert comparison["runs"][1]["metrics"]["train::loss"] == "NaN"

    # Bare leaf selector, dotted selector, group prefix, and explicit strings.
    for selector in (
        "accuracy",
        "evaluation_metrics.accuracy",
        "train::evaluation_metrics.accuracy",
        "train::accuracy",
    ):
        filtered, unmatched = pipeline_run_display.build_run_comparison(
            runs=[run1, run2],  # type: ignore[list-item]
            steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
            metric_filters=[selector],
        )
        assert unmatched == []
        assert filtered["metric_keys"] == [
            "train::evaluation_metrics.accuracy"
        ]

    group_filtered, unmatched = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
        metric_filters=["evaluation_metrics", "orchestrator_run_id"],
    )
    assert unmatched == []
    assert group_filtered["metric_keys"] == [
        "train::evaluation_metrics.accuracy",
        "train::evaluation_metrics.f1",
        "train::evaluation_metrics.label",
        "orchestrator_run_id",
    ]
    assert (
        group_filtered["runs"][0]["metrics"]["orchestrator_run_id"]
        == "k8s-job-111"
    )


def test_build_run_comparison_asymmetric_key_collisions_stay_consistent() -> (
    None
):
    run1 = _make_run(
        name="r1",
        index=1,
        parameters={
            "train": {"lr": 0.1},
            "cfg": {"x.y": 1, "x": {"y": 10}},
        },
        run_metadata={"eval::accuracy": 0.5},
    )
    run2 = _make_run(
        name="r2",
        index=2,
        parameters={"cfg": {"x": {"y": 20}}},
        run_metadata={},
    )
    steps1 = [
        _make_step(run1.id, "train", parameters={"lr": 0.2}),
        _make_step(run1.id, "eval", run_metadata={"accuracy": 0.8}),
    ]
    steps2 = [
        _make_step(run2.id, "train", parameters={"lr": 0.1}),
        _make_step(run2.id, "eval", run_metadata={"accuracy": 0.9}),
    ]

    comparison, unmatched = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
    )
    assert unmatched == []
    # Pipeline `train.lr` and step `step:train.lr` stay separate across runs.
    assert comparison["differing_parameter_keys"] == [
        "train.lr",
        "cfg.x.y",
        "cfg.x.y (2)",
        "step:train.lr",
    ]
    assert comparison["runs"][0]["parameters"]["train.lr"] == 0.1
    assert "train.lr" not in comparison["runs"][1]["parameters"]
    assert comparison["runs"][0]["parameters"]["step:train.lr"] == 0.2
    assert comparison["runs"][1]["parameters"]["step:train.lr"] == 0.1
    assert comparison["runs"][0]["parameters"]["cfg.x.y (2)"] == 10
    assert comparison["runs"][1]["parameters"]["cfg.x.y (2)"] == 20

    # Run-level `eval::accuracy` never mixes with step-level `eval::accuracy`.
    assert comparison["metric_keys"] == [
        "run:eval::accuracy",
        "eval::accuracy",
    ]
    assert comparison["runs"][0]["metrics"]["run:eval::accuracy"] == 0.5
    assert "run:eval::accuracy" not in comparison["runs"][1]["metrics"]
    assert comparison["runs"][0]["metrics"]["eval::accuracy"] == 0.8
    assert comparison["runs"][1]["metrics"]["eval::accuracy"] == 0.9

    selected, unmatched = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: steps1, run2.id: steps2},  # type: ignore[dict-item]
        metric_filters=["eval::accuracy"],
    )
    assert unmatched == []
    assert selected["metric_keys"] == ["eval::accuracy"]
    assert selected["runs"][0]["metrics"]["eval::accuracy"] == 0.8
    assert selected["runs"][1]["metrics"]["eval::accuracy"] == 0.9


def test_build_comparison_flat_rows_avoids_column_collisions() -> None:
    run1 = _make_run(
        name="r1",
        index=1,
        status=ExecutionStatus.COMPLETED,
        parameters={"status": "override_param"},
        run_metadata={
            "name": "metric_name",
            "nested": {"x": 1},
            "scores": [1, 2],
        },
    )
    run2 = _make_run(
        name="r2",
        index=2,
        status=ExecutionStatus.FAILED,
        parameters={"status": "other_param"},
        run_metadata={"name": "metric_name_2"},
    )

    comparison, _ = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: [], run2.id: []},
        metric_filters=["name", "nested", "scores"],
    )
    rows = pipeline_run_display.build_comparison_flat_rows(comparison)

    assert len(rows) == 2
    assert rows[0]["status"] == "completed"
    assert rows[0]["param.status"] == "override_param"
    assert rows[0]["name"] == "r1"
    assert rows[0]["metric.name"] == "metric_name"
    assert rows[0]["metric.nested.x"] == 1
    assert rows[1]["metric.nested.x"] == ""
    assert rows[0]["metric.scores"] == "[1,2]"
    assert rows[1]["metric.scores"] == ""


def test_fetch_steps_for_runs_batches_paginates_and_hydrates() -> None:
    project_id = uuid4()
    run1 = _make_run(name="r1", index=1, project_id=project_id)
    run2 = _make_run(name="r2", index=2, project_id=project_id)
    step1 = _make_step(run1.id, "s1")
    step2 = _make_step(run2.id, "s2")

    calls: List[Dict[str, Any]] = []

    def fake_list_run_steps(**kwargs: Any) -> Any:
        calls.append(kwargs)
        page_num = kwargs.get("page", 1)
        return SimpleNamespace(
            index=page_num,
            max_size=kwargs.get("size", 100),
            total_pages=2,
            total=2,
            items=[step1] if page_num == 1 else [step2],
        )

    fake_client = SimpleNamespace(list_run_steps=fake_list_run_steps)
    result = pipeline_run_display.fetch_steps_for_runs(
        client=fake_client,  # type: ignore[arg-type]
        runs=[run1, run2],  # type: ignore[list-item]
    )

    assert len(calls) == 2
    for call in calls:
        assert call["hydrate"] is True
        assert call["exclude_retried"] is True
        assert call["size"] == 100
        assert call["project"] == project_id
        assert call["pipeline_run_id"].startswith("oneof:")
    assert result[run1.id] == [step1]
    assert result[run2.id] == [step2]

    # Single run uses direct UUID rather than `oneof:`.
    calls.clear()
    pipeline_run_display.fetch_steps_for_runs(
        client=fake_client,  # type: ignore[arg-type]
        runs=[run1],  # type: ignore[list-item]
    )
    assert calls[0]["pipeline_run_id"] == run1.id


def test_fetch_recent_runs_resolves_pipeline_id_first() -> None:
    pipeline_id = uuid4()
    run1 = _make_run(name="r1", index=1)
    run2 = _make_run(name="r2", index=2)
    get_calls: List[Dict[str, Any]] = []
    list_calls: List[Dict[str, Any]] = []

    def fake_get_pipeline(**kwargs: Any) -> Any:
        get_calls.append(kwargs)
        return SimpleNamespace(id=pipeline_id, name="my_pipe")

    def fake_list_pipeline_runs(**kwargs: Any) -> Any:
        list_calls.append(kwargs)
        return SimpleNamespace(
            index=1,
            total_pages=1,
            items=[run2, run1],
        )

    fake_client = SimpleNamespace(
        get_pipeline=fake_get_pipeline,
        list_pipeline_runs=fake_list_pipeline_runs,
    )
    runs = pipeline_run_display.fetch_recent_runs_for_pipeline(
        client=fake_client,  # type: ignore[arg-type]
        pipeline_name_or_id="my_pipe",
        last_n=2,
        status="completed",
    )

    assert get_calls == [{"name_id_or_prefix": "my_pipe", "hydrate": False}]
    assert list_calls[0]["pipeline_id"] == pipeline_id
    assert list_calls[0]["status"] == "completed"
    # Reversed into chronological order (oldest -> newest).
    assert runs == [run1, run2]


def test_render_tables_emit_to_clean_output_and_escape_markup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_stdout: List[str] = []
    captured_warnings: List[str] = []
    monkeypatch.setattr(
        "zenml_cli.clean_output", lambda text: captured_stdout.append(text)
    )
    monkeypatch.setattr("zenml_cli.is_terminal_output", lambda: False)
    monkeypatch.setattr(
        cli_utils, "warning", lambda msg: captured_warnings.append(msg)
    )

    run1 = _make_run(
        name="run-[red]one[/red]",
        index=1,
        status=ExecutionStatus.FAILED,
        parameters={"layers": [64, 128], "tag": "[bold]v1"},
        run_metadata={"note": "[0.1, 0.2]"},
        exception_info=SimpleNamespace(
            source="ValueError",
            message="bad mount [/mnt/data]",
            traceback="...",
        ),
    )
    step1 = _make_step(
        run1.id,
        "train",
        status=ExecutionStatus.FAILED,
        outputs={"restricted": [_make_artifact(permission_denied=True)]},
        exception_info=SimpleNamespace(
            source="RuntimeError",
            message="step crashed [/tmp/out]",
            traceback="...",
        ),
    )
    run2 = _make_run(
        name="run-two",
        index=2,
        parameters={"layers": [128, 256], "tag": "v2"},
        run_metadata={"note": "[0.3, 0.4]"},
    )

    desc = pipeline_run_display.build_run_description(
        run=run1,  # type: ignore[arg-type]
        steps=[step1],  # type: ignore[list-item]
    )
    pipeline_run_display.render_run_description(desc, output_format="table")
    rendered_desc = captured_stdout[-1]
    assert "run-[red]one[/red]" in rendered_desc
    assert "[64,128]" in rendered_desc
    assert "[bold]v1" in rendered_desc
    assert "step crashed [/tmp/out]" in rendered_desc
    assert "permission denied" in rendered_desc
    # Exception warning must be escaped before passing to Rich markup warning.
    assert any(r"\[/mnt/data]" in w for w in captured_warnings)

    comparison, _ = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: [step1], run2.id: []},  # type: ignore[dict-item]
        metric_filters=["note"],
    )
    pipeline_run_display.render_run_comparison(
        comparison, output_format="table"
    )
    rendered_cmp = captured_stdout[-1]
    assert "[64,128]" in rendered_cmp
    assert "[0.1, 0.2]" in rendered_cmp


def test_render_structured_formats_emit_valid_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: List[str] = []
    monkeypatch.setattr(
        "zenml_cli.clean_output", lambda text: captured.append(text)
    )
    monkeypatch.setenv("NO_COLOR", "1")

    run1 = _make_run(name="r1", index=1, parameters={"lr": 0.01})
    run2 = _make_run(name="r2", index=2, parameters={"lr": 0.001})
    step1 = _make_step(run1.id, "eval", run_metadata={"acc": 0.85})
    step2 = _make_step(run2.id, "eval", run_metadata={"acc": 0.92})

    desc = pipeline_run_display.build_run_description(
        run=run1,  # type: ignore[arg-type]
        steps=[step1],  # type: ignore[list-item]
    )
    pipeline_run_display.render_run_description(desc, output_format="json")
    assert json.loads(captured[-1])["name"] == "r1"

    pipeline_run_display.render_run_description(desc, output_format="yaml")
    assert yaml.safe_load(captured[-1])["name"] == "r1"

    comparison, _ = pipeline_run_display.build_run_comparison(
        runs=[run1, run2],  # type: ignore[list-item]
        steps_by_run={run1.id: [step1], run2.id: [step2]},  # type: ignore[dict-item]
    )
    pipeline_run_display.render_run_comparison(
        comparison, output_format="json"
    )
    parsed_json = json.loads(captured[-1])
    assert len(parsed_json["runs"]) == 2
    assert parsed_json["metric_keys"] == ["eval::acc"]

    pipeline_run_display.render_run_comparison(comparison, output_format="csv")
    csv_rows = list(csv.DictReader(io.StringIO(captured[-1])))
    assert len(csv_rows) == 2
    assert csv_rows[0]["param.lr"] == "0.01"
    assert csv_rows[1]["metric.eval::acc"] == "0.92"


def test_compare_cli_argument_validation() -> None:
    runner = CliRunner()
    compare_cmd = cli.commands["pipeline"].commands["runs"].commands["compare"]

    res_empty = runner.invoke(compare_cmd, [])
    assert res_empty.exit_code == 1
    assert "Specify at least two runs to compare" in res_empty.output

    res_single = runner.invoke(compare_cmd, ["only_one_run"])
    assert res_single.exit_code == 1
    assert "At least two pipeline runs are required" in res_single.output

    res_conflict = runner.invoke(
        compare_cmd, ["run1", "run2", "--pipeline", "my_pipe"]
    )
    assert res_conflict.exit_code == 1
    assert "Cannot combine explicit run arguments" in res_conflict.output

    res_empty_pipe = runner.invoke(compare_cmd, ["--pipeline", "   "])
    assert res_empty_pipe.exit_code == 1
    assert "must not be empty" in res_empty_pipe.output

    res_last_no_pipe = runner.invoke(compare_cmd, ["--last", "3"])
    assert res_last_no_pipe.exit_code == 1
    assert "require `--pipeline`" in res_last_no_pipe.output

    res_bad_last = runner.invoke(
        compare_cmd, ["--pipeline", "my_pipe", "--last", "1"]
    )
    assert res_bad_last.exit_code == 2

    res_too_large_last = runner.invoke(
        compare_cmd, ["--pipeline", "my_pipe", "--last", "1000"]
    )
    assert res_too_large_last.exit_code == 2


def test_resolve_runs_rejects_duplicate_single_run() -> None:
    run = _make_run(name="same_run", index=1)
    fake_client = SimpleNamespace(get_pipeline_run=lambda **kwargs: run)
    with pytest.raises(
        click.ClickException, match="At least two distinct pipeline runs"
    ):
        pipeline_run_display.resolve_runs_for_comparison(
            client=fake_client,  # type: ignore[arg-type]
            runs_or_ids=["same_run", str(run.id)],
            pipeline_name_or_id=None,
            last_n=None,
            status=None,
        )


def test_parse_metric_filters_handles_commas_and_repeats() -> None:
    assert pipeline_run_display.parse_metric_filters(
        ["accuracy, loss", "eval::f1", "accuracy", " , "]
    ) == ["accuracy", "loss", "eval::f1"]


def test_resolve_describe_format_falls_back_when_default_is_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: List[str] = []
    monkeypatch.setattr(cli_utils, "get_default_output_format", lambda: "csv")
    monkeypatch.setattr(cli_utils, "warning", lambda msg: warnings.append(msg))

    assert pipeline_run_display.resolve_describe_format(None) == "table"
    assert any("falling back to 'table'" in w for w in warnings)
    assert pipeline_run_display.resolve_describe_format("json") == "json"
