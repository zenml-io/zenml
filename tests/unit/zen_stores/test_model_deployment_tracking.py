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
"""Tests for model version, artifact and service tracking in SqlZenStore."""

from pathlib import Path
from typing import Iterator, Optional
from uuid import UUID, uuid4

import pytest

from zenml.enums import ExecutionStatus, ModelStages, ServiceState
from zenml.models import (
    ArtifactFilter,
    ComponentFilter,
    ModelRequest,
    ModelVersionArtifactRequest,
    ModelVersionFilter,
    ModelVersionRequest,
    ModelVersionStageTransitionFilter,
    ModelVersionUpdate,
    ProjectFilter,
    ServiceFilter,
    ServiceRequest,
    ServiceUpdate,
)
from zenml.models.v2.misc.service import ServiceType
from zenml.zen_stores.schemas import (
    ArtifactSchema,
    ArtifactVersionSchema,
    PipelineRunSchema,
    PipelineSchema,
    PipelineSnapshotSchema,
)
from zenml.zen_stores.sql_zen_store import (
    Session,
    SqlZenStore,
    SqlZenStoreConfiguration,
)


@pytest.fixture
def sql_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SqlZenStore]:
    """Create a fresh SQLite-backed SqlZenStore for tests."""
    db_dir = tmp_path / "zenml-cfg"
    db_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZENML_CONFIG_PATH", str(db_dir))
    db_path = db_dir / "test.db"
    config = SqlZenStoreConfiguration(url=f"sqlite:///{db_path}")
    store = SqlZenStore(config=config, skip_default_registrations=False)
    yield store


def _project_id(store: SqlZenStore) -> UUID:
    return (
        store.list_projects(project_filter_model=ProjectFilter()).items[0].id
    )


def _create_pipeline(store: SqlZenStore, project_id: UUID) -> UUID:
    pipeline_id = uuid4()
    with Session(store.engine) as session:
        session.add(
            PipelineSchema(
                id=pipeline_id,
                project_id=project_id,
                name=f"pipeline-{uuid4().hex[:8]}",
                run_count=0,
            )
        )
        session.commit()
    return pipeline_id


def _create_snapshot(
    store: SqlZenStore, project_id: UUID, pipeline_id: UUID
) -> UUID:
    snapshot_id = uuid4()
    with Session(store.engine) as session:
        session.add(
            PipelineSnapshotSchema(
                id=snapshot_id,
                project_id=project_id,
                pipeline_id=pipeline_id,
                pipeline_configuration="{}",
                client_environment="{}",
                run_name_template="t",
                client_version="0.0.0",
                server_version="0.0.0",
                step_count=0,
            )
        )
        session.commit()
    return snapshot_id


def _create_run(
    store: SqlZenStore,
    project_id: UUID,
    name: str,
    snapshot_id: Optional[UUID] = None,
) -> UUID:
    run_id = uuid4()
    run = PipelineRunSchema(
        id=run_id,
        project_id=project_id,
        name=name,
        orchestrator_run_id=None,
        start_time=None,
        end_time=None,
        status=ExecutionStatus.RUNNING.value,
        index=1,
        in_progress=True,
        enable_heartbeat=False,
        pipeline_id=None,
        snapshot_id=snapshot_id,
        user_id=None,
    )
    with Session(store.engine) as session:
        session.add(run)
        session.commit()
    return run_id


def _create_artifact(store: SqlZenStore, project_id: UUID) -> UUID:
    artifact_id = uuid4()
    with Session(store.engine) as session:
        session.add(
            ArtifactSchema(
                id=artifact_id,
                project_id=project_id,
                name=f"art-{uuid4().hex[:8]}",
                has_custom_name=False,
            )
        )
        session.commit()
    return artifact_id


def _create_artifact_version(
    store: SqlZenStore, project_id: UUID, artifact_id: UUID, version: str
) -> UUID:
    version_id = uuid4()
    with Session(store.engine) as session:
        session.add(
            ArtifactVersionSchema(
                id=version_id,
                project_id=project_id,
                artifact_id=artifact_id,
                version=version,
                type="DataArtifact",
                uri=f"s3://x/{version_id}",
                materializer="m",
                data_type="d",
                save_type="step_output",
            )
        )
        session.commit()
    return version_id


def _create_model(store: SqlZenStore, project_id: UUID) -> UUID:
    return store.create_model(
        ModelRequest(name=f"model-{uuid4().hex[:8]}", project=project_id)
    ).id


def _create_model_version(
    store: SqlZenStore,
    project_id: UUID,
    model_id: UUID,
    name: Optional[str] = None,
    stage: Optional[str] = None,
    producer_run_id: Optional[UUID] = None,
) -> UUID:
    return store._create_model_version(
        ModelVersionRequest(
            project=project_id, model=model_id, name=name, stage=stage
        ),
        producer_run_id=producer_run_id,
    ).id


def _service_type() -> ServiceType:
    return ServiceType(
        type="model-serving", flavor="test_flavor", name="test_name"
    )


def test_model_version_producer_run(sql_store: SqlZenStore) -> None:
    """Test that the producer run of a model version is stored."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    run_id = _create_run(sql_store, project_id, "run-1")

    numeric_id = _create_model_version(
        sql_store, project_id, model_id, producer_run_id=run_id
    )
    named_id = _create_model_version(
        sql_store, project_id, model_id, name="named", producer_run_id=run_id
    )
    manual_id = _create_model_version(sql_store, project_id, model_id)

    assert sql_store.get_model_version(numeric_id).producer_run_id == run_id
    assert sql_store.get_model_version(named_id).producer_run_id == run_id
    assert sql_store.get_model_version(manual_id).producer_run_id is None

    page = sql_store.list_model_versions(
        ModelVersionFilter(project=project_id, producer_run_id=run_id)
    )
    assert {item.id for item in page.items} == {numeric_id, named_id}


def test_model_version_producer_run_deleted(sql_store: SqlZenStore) -> None:
    """Test that deleting the producer run clears the reference."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    run_id = _create_run(sql_store, project_id, "run-1")
    version_id = _create_model_version(
        sql_store, project_id, model_id, name="named", producer_run_id=run_id
    )

    sql_store.delete_run(run_id)

    assert sql_store.get_model_version(version_id).producer_run_id is None


def test_model_version_producer_run_deleted_with_snapshot(
    sql_store: SqlZenStore,
) -> None:
    """Test that deleting the snapshot of the producer run clears the reference."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    run_ids = []
    version_ids = []
    snapshot_ids = []
    for index in range(2):
        pipeline_id = _create_pipeline(sql_store, project_id)
        snapshot_id = _create_snapshot(sql_store, project_id, pipeline_id)
        run_id = _create_run(
            sql_store, project_id, f"run-{index}", snapshot_id=snapshot_id
        )
        run_ids.append(run_id)
        version_ids.append(
            _create_model_version(
                sql_store, project_id, model_id, producer_run_id=run_id
            )
        )
        snapshot_ids.append(snapshot_id)

    sql_store.delete_snapshot(snapshot_ids[0])

    with pytest.raises(KeyError):
        sql_store.get_run(run_ids[0])
    assert sql_store.get_model_version(version_ids[0]).producer_run_id is None
    assert (
        sql_store.get_model_version(version_ids[1]).producer_run_id
        == run_ids[1]
    )


def test_model_version_producer_run_deleted_with_pipeline(
    sql_store: SqlZenStore,
) -> None:
    """Test that deleting the pipeline of the producer run clears the reference."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    run_ids = []
    version_ids = []
    pipeline_ids = []
    for index in range(2):
        pipeline_id = _create_pipeline(sql_store, project_id)
        snapshot_id = _create_snapshot(sql_store, project_id, pipeline_id)
        run_id = _create_run(
            sql_store, project_id, f"run-{index}", snapshot_id=snapshot_id
        )
        run_ids.append(run_id)
        version_ids.append(
            _create_model_version(
                sql_store, project_id, model_id, producer_run_id=run_id
            )
        )
        pipeline_ids.append(pipeline_id)

    sql_store.delete_pipeline(pipeline_ids[0])

    with pytest.raises(KeyError):
        sql_store.get_run(run_ids[0])
    assert sql_store.get_model_version(version_ids[0]).producer_run_id is None
    assert (
        sql_store.get_model_version(version_ids[1]).producer_run_id
        == run_ids[1]
    )


def test_stage_transitions(sql_store: SqlZenStore) -> None:
    """Test that stage changes are recorded as stage transitions."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    first_id = _create_model_version(sql_store, project_id, model_id)
    second_id = _create_model_version(sql_store, project_id, model_id)
    active_user_id = sql_store.get_user().id

    sql_store.update_model_version(
        first_id, ModelVersionUpdate(stage=ModelStages.PRODUCTION)
    )
    sql_store.update_model_version(
        first_id, ModelVersionUpdate(stage=ModelStages.PRODUCTION)
    )
    with pytest.raises(RuntimeError):
        sql_store.update_model_version(
            second_id, ModelVersionUpdate(stage=ModelStages.PRODUCTION)
        )
    sql_store.update_model_version(
        second_id,
        ModelVersionUpdate(stage=ModelStages.PRODUCTION, force=True),
    )

    transitions = sql_store.list_model_version_stage_transitions(
        ModelVersionStageTransitionFilter(
            project=project_id, model_id=model_id, sort_by="asc:created"
        )
    ).items
    assert [
        (
            transition.model_version_id,
            transition.from_stage,
            transition.to_stage,
            transition.replaced_model_version_id,
        )
        for transition in transitions
    ] == [
        (first_id, None, "production", None),
        (first_id, "production", "archived", None),
        (second_id, None, "production", first_id),
    ]
    assert all(
        transition.user_id == active_user_id for transition in transitions
    )

    promotions = sql_store.list_model_version_stage_transitions(
        ModelVersionStageTransitionFilter(
            project=project_id, to_stage="production"
        )
    )
    assert promotions.total == 2


def test_archiving_does_not_replace_archived_versions(
    sql_store: SqlZenStore,
) -> None:
    """Test that archiving a version ignores already archived versions."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    version_ids = [
        _create_model_version(sql_store, project_id, model_id)
        for _ in range(2)
    ]
    for version_id in version_ids:
        sql_store.update_model_version(
            version_id,
            ModelVersionUpdate(stage=ModelStages.ARCHIVED, force=True),
        )

    transitions = sql_store.list_model_version_stage_transitions(
        ModelVersionStageTransitionFilter(project=project_id)
    ).items
    assert [
        (
            transition.model_version_id,
            transition.from_stage,
            transition.to_stage,
            transition.replaced_model_version_id,
        )
        for transition in transitions
    ] == [(version_id, None, "archived", None) for version_id in version_ids]


def test_stage_transition_on_creation(sql_store: SqlZenStore) -> None:
    """Test that creating a model version with a stage records a transition."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    version_id = _create_model_version(
        sql_store, project_id, model_id, stage=ModelStages.STAGING.value
    )

    transitions = sql_store.list_model_version_stage_transitions(
        ModelVersionStageTransitionFilter(
            project=project_id, model_version_id=version_id
        )
    ).items
    assert len(transitions) == 1
    assert transitions[0].from_stage is None
    assert transitions[0].to_stage == "staging"


def test_list_artifacts_by_model_version(sql_store: SqlZenStore) -> None:
    """Test filtering artifacts by a linked model version."""
    project_id = _project_id(sql_store)
    model_id = _create_model(sql_store, project_id)
    first_version_id = _create_model_version(sql_store, project_id, model_id)
    second_version_id = _create_model_version(sql_store, project_id, model_id)

    linked_artifact_id = _create_artifact(sql_store, project_id)
    other_artifact_id = _create_artifact(sql_store, project_id)
    _create_artifact(sql_store, project_id)

    for version in ["1", "2"]:
        artifact_version_id = _create_artifact_version(
            sql_store, project_id, linked_artifact_id, version
        )
        sql_store.create_model_version_artifact_link(
            ModelVersionArtifactRequest(
                model_version=first_version_id,
                artifact_version=artifact_version_id,
            )
        )
    sql_store.create_model_version_artifact_link(
        ModelVersionArtifactRequest(
            model_version=second_version_id,
            artifact_version=_create_artifact_version(
                sql_store, project_id, other_artifact_id, "1"
            ),
        )
    )

    page = sql_store.list_artifacts(
        ArtifactFilter(project=project_id, model_version_id=first_version_id)
    )
    assert [item.id for item in page.items] == [linked_artifact_id]
    assert page.total == 1


def test_service_artifact_version(sql_store: SqlZenStore) -> None:
    """Test that a service stores the artifact version it serves."""
    project_id = _project_id(sql_store)
    artifact_id = _create_artifact(sql_store, project_id)
    artifact_version_id = _create_artifact_version(
        sql_store, project_id, artifact_id, "1"
    )

    service = sql_store.create_service(
        ServiceRequest(
            name="service",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "service"},
            artifact_version_id=artifact_version_id,
        )
    )
    sql_store.create_service(
        ServiceRequest(
            name="other-service",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "other-service"},
        )
    )

    assert service.artifact_version_id == artifact_version_id
    page = sql_store.list_services(
        ServiceFilter(
            project=project_id, artifact_version_id=artifact_version_id
        )
    )
    assert [item.id for item in page.items] == [service.id]


def test_service_model_deployer(sql_store: SqlZenStore) -> None:
    """Test that a service stores the model deployer that deployed it."""
    project_id = _project_id(sql_store)
    component_id = (
        sql_store.list_stack_components(ComponentFilter()).items[0].id
    )

    service = sql_store.create_service(
        ServiceRequest(
            name="service",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "service"},
            model_deployer_id=component_id,
        )
    )

    assert service.model_deployer_id == component_id
    assert sql_store.get_service(service.id).model_deployer_id == component_id


def test_service_previous_service(sql_store: SqlZenStore) -> None:
    """Test that a service stores the service it replaced."""
    project_id = _project_id(sql_store)
    previous_service = sql_store.create_service(
        ServiceRequest(
            name="previous",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "previous"},
        )
    )

    service = sql_store.create_service(
        ServiceRequest(
            name="service",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "service"},
            previous_service_id=previous_service.id,
        )
    )

    assert service.previous_service_id == previous_service.id
    assert (
        sql_store.get_service(service.id).previous_service_id
        == previous_service.id
    )

    sql_store.delete_service(previous_service.id)
    assert sql_store.get_service(service.id).previous_service_id is None


def test_list_services_by_state(sql_store: SqlZenStore) -> None:
    """Test that services can be filtered by state."""
    project_id = _project_id(sql_store)
    active_service = sql_store.create_service(
        ServiceRequest(
            name="active",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "active"},
            status={"state": ServiceState.ACTIVE},
        )
    )
    sql_store.create_service(
        ServiceRequest(
            name="inactive",
            project=project_id,
            service_type=_service_type(),
            config={"service_name": "inactive"},
            status={"state": ServiceState.INACTIVE},
        )
    )

    page = sql_store.list_services(
        ServiceFilter(project=project_id, state=ServiceState.ACTIVE)
    )
    assert [item.id for item in page.items] == [active_service.id]


def test_sort_services_by_state(sql_store: SqlZenStore) -> None:
    """Test that services are sorted by state and then by update time."""
    project_id = _project_id(sql_store)
    service_ids = []
    for name, state in [
        ("first", ServiceState.INACTIVE),
        ("second", ServiceState.ACTIVE),
        ("third", ServiceState.INACTIVE),
    ]:
        service = sql_store.create_service(
            ServiceRequest(
                name=name,
                project=project_id,
                service_type=_service_type(),
                config={"service_name": name},
                status={"state": state},
            )
        )
        service_ids.append(service.id)
    sql_store.update_service(service_ids[0], ServiceUpdate(labels={}))

    page = sql_store.list_services(
        ServiceFilter(project=project_id, sort_by="desc:state")
    )
    assert [item.id for item in page.items] == [
        service_ids[0],
        service_ids[2],
        service_ids[1],
    ]
