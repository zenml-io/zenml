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
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from zenml.enums import ExecutionStatus
from zenml.orchestrators import cache_utils, step_run_utils


def _make_factory(monkeypatch, step_config):
    project_id = uuid4()
    project_accesses = 0

    class DummyClient:
        @property
        def active_project(self):
            nonlocal project_accesses
            project_accesses += 1
            return SimpleNamespace(id=project_id)

    client_instance = DummyClient()
    monkeypatch.setattr(step_run_utils, "Client", lambda: client_instance)
    monkeypatch.setattr(
        step_run_utils.input_utils,
        "resolve_step_inputs",
        lambda **kwargs: {},
    )
    monkeypatch.setattr(
        step_run_utils.cache_utils,
        "generate_cache_key",
        lambda **kwargs: "cache-key-1",
    )

    snapshot = SimpleNamespace(
        is_dynamic=False,
        pipeline_configuration=SimpleNamespace(
            enable_cache=True,
            steps_to_skip=set(),
            skip_successful_steps=False,
            get_invocation_input_overrides=lambda **kwargs: {},
        ),
        step_configurations={"step_a": step_config},
    )
    pipeline_run = SimpleNamespace(id=uuid4(), original_run=None)
    stack = SimpleNamespace(artifact_store=SimpleNamespace(id=uuid4()))

    factory = step_run_utils.StepRunRequestFactory(
        snapshot=snapshot,
        pipeline_run=pipeline_run,
        stack=stack,
    )
    return factory, project_id, lambda: project_accesses


def _make_step_config():
    return SimpleNamespace(
        available_input_keys=set(),
        config=SimpleNamespace(
            name="step_a",
            enable_cache=True,
            cache_policy=SimpleNamespace(expires_after=None),
            parameters={},
            step_operator=None,
        ),
        spec=SimpleNamespace(
            invocation_id="step_a",
            inputs={},
            upstream_steps=[],
        ),
    )


def test_populate_request_skips_source_load_on_cache_miss(monkeypatch):
    """Tests that source loading is skipped on cache miss when requested."""
    step_config = _make_step_config()
    factory, project_id, get_project_accesses = _make_factory(
        monkeypatch, step_config
    )

    source_calls = 0

    def fake_get_source(step):
        nonlocal source_calls
        source_calls += 1
        return "doc", "src"

    monkeypatch.setattr(
        factory, "_get_docstring_and_source_code", fake_get_source
    )

    seen_project_ids = []

    def fake_get_cached_step_run(cache_key, project_id=None):
        seen_project_ids.append(project_id)
        return None

    monkeypatch.setattr(
        step_run_utils.cache_utils,
        "get_cached_step_run",
        fake_get_cached_step_run,
    )

    req_miss = factory.create_request("step_a")
    factory.populate_request(req_miss, skip_source_on_cache_miss=True)
    assert req_miss.status == ExecutionStatus.RUNNING
    assert source_calls == 0
    assert seen_project_ids == [project_id]
    assert get_project_accesses() == 1

    # Default behavior (used during actual step launch) still loads source.
    req_launch = factory.create_request("step_a")
    factory.populate_request(req_launch)
    assert source_calls == 1
    assert req_launch.docstring == "doc"
    assert req_launch.source_code == "src"
    assert get_project_accesses() == 1


def test_populate_request_loads_source_on_cache_hit(monkeypatch):
    """Tests that source loading still runs when a cached step run is found."""
    step_config = _make_step_config()
    factory, _, _ = _make_factory(monkeypatch, step_config)

    source_calls = 0

    def fake_get_source(step):
        nonlocal source_calls
        source_calls += 1
        return None, None

    monkeypatch.setattr(
        factory, "_get_docstring_and_source_code", fake_get_source
    )

    cached_run = MagicMock(
        id=uuid4(),
        inputs={},
        outputs={},
        cache_expires_at=None,
        source_code="cached-src",
        docstring="cached-doc",
    )
    monkeypatch.setattr(
        step_run_utils.cache_utils,
        "get_cached_step_run",
        lambda cache_key, project_id=None: cached_run,
    )

    req_hit = factory.create_request("step_a")
    factory.populate_request(req_hit, skip_source_on_cache_miss=True)
    assert req_hit.status == ExecutionStatus.CACHED
    assert source_calls == 1
    assert req_hit.source_code == "cached-src"
    assert req_hit.docstring == "cached-doc"


def test_prune_snapshot_preserves_upstream_step_order(monkeypatch):
    """Tests that cached steps are pruned while preserving upstream order."""
    monkeypatch.setattr(
        step_run_utils,
        "create_cached_step_runs",
        lambda **kwargs: {"s1", "s3"},
    )

    step_s1 = SimpleNamespace(spec=SimpleNamespace(upstream_steps=[]))
    step_s2 = SimpleNamespace(spec=SimpleNamespace(upstream_steps=["s1"]))
    step_s3 = SimpleNamespace(spec=SimpleNamespace(upstream_steps=["s1"]))
    step_s4 = SimpleNamespace(
        spec=SimpleNamespace(upstream_steps=["s0", "s1", "s2", "s3", "s5"])
    )

    snapshot = SimpleNamespace(
        step_configurations={
            "s1": step_s1,
            "s2": step_s2,
            "s3": step_s3,
            "s4": step_s4,
        }
    )

    still_needed = cache_utils.create_cached_step_runs_and_prune_snapshot(
        snapshot=snapshot,
        pipeline_run=MagicMock(),
        stack=MagicMock(),
    )

    assert still_needed is True
    assert set(snapshot.step_configurations.keys()) == {"s2", "s4"}
    assert step_s2.spec.upstream_steps == []
    assert step_s4.spec.upstream_steps == ["s0", "s2", "s5"]
