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
"""Execution records with inline, mixed and referenced texts."""

import hashlib
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Type
from unittest.mock import PropertyMock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from click.testing import CliRunner
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from tests.harness import harness
from tests.harness.deployment.base import (
    MARIADB_ROOT_PASSWORD,
    MYSQL_DEFAULT_PASSWORD,
    MYSQL_DEFAULT_PORT,
)
from tests.harness.deployment.client_mariadb import (
    ClientMariaDBTestDeployment,
)
from tests.harness.deployment.client_mysql import ClientMySQLTestDeployment
from tests.harness.deployment.server_docker_mariadb import (
    ServerDockerComposeMariaDBTestDeployment,
)
from tests.harness.deployment.server_docker_mysql import (
    ServerDockerComposeMySQLTestDeployment,
)
from zenml.config.pipeline_configurations import PipelineConfiguration
from zenml.config.pipeline_spec import PipelineSpec
from zenml.config.source import Source, SourceType
from zenml.config.step_configurations import Step, StepConfiguration, StepSpec
from zenml.enums import ExecutionStatus, StoreType
from zenml.exceptions import EntityExistsError
from zenml.models import (
    PipelineRequest,
    PipelineRunFilter,
    PipelineRunRequest,
    PipelineRunUpdate,
    PipelineSnapshotFilter,
    PipelineSnapshotRequest,
    PipelineSnapshotUpdate,
    RunTemplateFilter,
    RunTemplateRequest,
    RunTemplateUpdate,
    StackFilter,
    StepRunFilter,
    StepRunRequest,
    StepRunUpdate,
)
from zenml.utils.time_utils import utc_now
from zenml.zen_stores import execution_payloads
from zenml.zen_stores.execution_payloads import (
    ExecutionPayloadError,
    convert_execution_payloads,
    get_execution_payload_status,
    prune_execution_payloads,
    save_execution_payloads,
)
from zenml.zen_stores.schemas import (
    BaseSchema,
    ExecutionPayloadSchema,
    PipelineRunSchema,
    PipelineSnapshotSchema,
    StepConfigurationSchema,
    StepRunSchema,
)
from zenml.zen_stores.sql_zen_store import (
    SqlZenStore,
    SqlZenStoreConfiguration,
)

FIELDS: List[Tuple[Type[BaseSchema], str]] = [
    (PipelineSnapshotSchema, "pipeline_configuration"),
    (PipelineSnapshotSchema, "client_environment"),
    (PipelineSnapshotSchema, "pipeline_spec"),
    (PipelineSnapshotSchema, "source_code"),
    (StepConfigurationSchema, "config"),
    (StepRunSchema, "source_code"),
    (StepRunSchema, "docstring"),
    (PipelineRunSchema, "orchestrator_environment"),
]
SOURCE = "def s():\n    return 'é'\n" * 64
SECRET = "do-not-log-this-text"


def _deployment_database_url() -> Optional[str]:
    """The MySQL or MariaDB server of the test deployment, if it has one."""
    deployment = harness.TestHarness().active_deployment
    if isinstance(deployment, ClientMySQLTestDeployment):
        container, password = deployment.container, MYSQL_DEFAULT_PASSWORD
    elif isinstance(deployment, ServerDockerComposeMySQLTestDeployment):
        container, password = (
            deployment.mysql_container,
            MYSQL_DEFAULT_PASSWORD,
        )
    elif isinstance(deployment, ClientMariaDBTestDeployment):
        container, password = deployment.container, MARIADB_ROOT_PASSWORD
    elif isinstance(deployment, ServerDockerComposeMariaDBTestDeployment):
        container, password = (
            deployment.mariadb_container,
            MARIADB_ROOT_PASSWORD,
        )
    else:
        return None
    assert container is not None
    port = container.ports[f"{MYSQL_DEFAULT_PORT}/tcp"][0]["HostPort"]
    return f"mysql://root:{password}@127.0.0.1:{port}"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SqlZenStore]:
    """SQL store on a fresh database, with the setting off.

    If the test deployment runs a MySQL or MariaDB server, each test gets a
    new database there instead of a SQLite file, so that the database
    environments of CI cover these tests. Setting
    `ZENML_TEST_PAYLOAD_MYSQL_URL` (`mysql://user:password@host:port`) picks
    another server. The database is dropped after the test, because a local
    server outlives the test run.
    """
    server = (
        os.environ.get("ZENML_TEST_PAYLOAD_MYSQL_URL")
        or _deployment_database_url()
    )
    url = (
        f"{server.rstrip('/')}/payloads_{os.urandom(6).hex()}"
        if server
        else f"sqlite:///{tmp_path / 'db.db'}"
    )
    store = SqlZenStore(config=SqlZenStoreConfiguration(url=url))
    yield store
    if server:
        with store.engine.connect() as connection:
            connection.execute(
                sa.text(f"DROP DATABASE `{store.config.database}`")
            )
    store.engine.dispose()


def _step(name: str) -> Step:
    config = StepConfiguration(name=name, substitutions={"key": name})
    return Step(
        spec=StepSpec(
            source=Source(
                module="flow", attribute=name, type=SourceType.INTERNAL
            ),
            invocation_id=name,
            upstream_steps=[],
        ),
        config=config,
        step_config_overrides=config,
    )


def _step_request(
    store: SqlZenStore, run_id: UUID, name: str, dynamic: bool = False
) -> StepRunRequest:
    return StepRunRequest(
        name=name,
        project=store.get_project("default").id,
        pipeline_run_id=run_id,
        status=ExecutionStatus.COMPLETED,
        start_time=utc_now(),
        source_code=SOURCE,
        docstring=f"{name} docstring",
        dynamic_config=_step(name) if dynamic else None,
    )


def _snapshot_request(
    store: SqlZenStore, name: str
) -> PipelineSnapshotRequest:
    project = store.get_project("default").id
    return PipelineSnapshotRequest(
        name=name,
        project=project,
        pipeline=store.create_pipeline(
            PipelineRequest(name=name, project=project)
        ).id,
        stack=store.list_stacks(StackFilter()).items[0].id,
        run_name_template="r",
        pipeline_configuration=PipelineConfiguration(name="p"),
        client_environment={"client": name},
        source_code=SOURCE,
        step_configurations={"a": _step("a"), "b": _step("b")},
        pipeline_spec=PipelineSpec(steps=[_step("a").spec, _step("b").spec]),
    )


def _create_records(store: SqlZenStore, prefix: str = "") -> Dict[str, Any]:
    """Create a static and a dynamic run with one step each, and a template."""
    request = _snapshot_request(store, f"{prefix}static")
    responses: Dict[str, Any] = {"static": store.create_snapshot(request)}
    responses["dynamic"] = store.create_snapshot(
        _snapshot_request(store, f"{prefix}dynamic").model_copy(
            update={
                "is_dynamic": True,
                "step_configurations": {},
                "pipeline_spec": None,
            }
        )
    )
    for name in ("static", "dynamic"):
        responses[f"{name}-run"] = store.get_or_create_run(
            PipelineRunRequest(
                name=f"{prefix}{name}",
                project=request.project,
                snapshot=responses[name].id,
                orchestrator_run_id=f"{prefix}{name}",
                status=ExecutionStatus.RUNNING,
                orchestrator_environment={"orchestrator": name},
            )
        )[0]
        responses[f"{name}-step"] = store.create_run_step(
            _step_request(
                store, responses[f"{name}-run"].id, "a", name == "dynamic"
            )
        )
    with patch(
        "zenml.zen_stores.template_utils.validate_snapshot_is_templatable"
    ):
        responses["template"] = store.create_run_template(
            RunTemplateRequest(
                project=request.project,
                name=f"{prefix}template",
                source_snapshot_id=responses["static"].id,
                hidden=True,
            )
        )
    return responses


def _read(store: SqlZenStore, ids: Dict[str, UUID]) -> Dict[str, Any]:
    """Read every record through every public read."""
    reads: Dict[str, Any] = {}
    for hydrate in (True, False):
        for name in ("static", "dynamic"):
            reads[f"snapshot {name} {hydrate}"] = store.get_snapshot(
                ids[name], hydrate=hydrate
            )
            reads[f"run {name} {hydrate}"] = store.get_run(
                ids[f"{name}-run"], hydrate=hydrate
            )
            reads[f"step {name} {hydrate}"] = store.get_run_step(
                ids[f"{name}-step"], hydrate=hydrate
            )
        reads[f"template {hydrate}"] = store.get_run_template(
            ids["template"], hydrate=hydrate
        )
        for name, list_method, filter_model in (
            ("snapshots", store.list_snapshots, PipelineSnapshotFilter),
            ("runs", store.list_runs, PipelineRunFilter),
            ("steps", store.list_run_steps, StepRunFilter),
            ("templates", store.list_run_templates, RunTemplateFilter),
        ):
            reads[f"{name} {hydrate}"] = list_method(
                filter_model(project="default"), hydrate=hydrate
            )
    for name in ("static", "dynamic"):
        reads[f"dag {name}"] = store.get_pipeline_run_dag(ids[f"{name}-run"])
    reads["one step"] = store.get_snapshot(
        ids["static"], step_configuration_filter=["b"]
    )
    return {name: value.model_dump() for name, value in reads.items()}


def _reference(store: SqlZenStore, fields: List[Tuple[Any, str]]) -> None:
    """Replace the inline texts of all rows with references."""
    with Session(store.engine) as session:
        for schema, field in fields:
            table = schema.__table__
            inline, payload_id = table.c[field], table.c[f"{field}_payload_id"]
            for row_id, text in session.execute(
                sa.select(table.c.id, inline).where(inline.is_not(None))
            ).all():
                payload = ExecutionPayloadSchema.from_text(text)
                session.merge(payload)
                session.execute(
                    table.update()
                    .where(table.c.id == row_id)
                    .values(
                        {
                            inline: None if inline.nullable else "",
                            payload_id: payload.sha256,
                        }
                    )
                )
        session.commit()


def _payload_rows(store: SqlZenStore) -> int:
    with Session(store.engine) as session:
        return session.scalar(
            sa.select(sa.func.count()).select_from(ExecutionPayloadSchema)
        )


def _references(store: SqlZenStore) -> Tuple[int, int, int]:
    """Count references, dangling references and inline texts."""
    counts = [0, 0, 0]
    with Session(store.engine) as session:
        for schema, field in FIELDS:
            table = schema.__table__
            payload_id = table.c[f"{field}_payload_id"]
            for text, reference, stored in session.execute(
                sa.select(
                    table.c[field],
                    payload_id,
                    ExecutionPayloadSchema.sha256,
                ).outerjoin(
                    ExecutionPayloadSchema.__table__,
                    ExecutionPayloadSchema.sha256 == payload_id,
                )
            ).all():
                counts[0] += reference is not None
                counts[1] += reference is not None and stored is None
                counts[2] += bool(text)
    return counts[0], counts[1], counts[2]


def test_inline_mixed_and_referenced_records_read_alike(
    store: SqlZenStore,
) -> None:
    """Every read returns the same for inline, mixed and referenced rows."""
    ids = {name: r.id for name, r in _create_records(store).items()}
    assert _payload_rows(store) == 0
    expected = _read(store, ids)

    for fields in (FIELDS[::2], FIELDS[1::2]):
        _reference(store, fields)
        assert _read(store, ids) == expected
    assert _references(store)[1:] == (0, 0)


def test_writes_with_payloads_enabled(store: SqlZenStore) -> None:
    """Writes store references whose responses equal later reads."""
    store.config.execution_payloads_enabled = True
    created = _create_records(store)
    ids = {name: r.id for name, r in created.items()}
    placeholder, _ = store.get_or_create_run(
        PipelineRunRequest(
            name="placeholder",
            project=store.get_project("default").id,
            snapshot=ids["static"],
            status=ExecutionStatus.INITIALIZING,
            orchestrator_environment={"before": 1},
        )
    )
    replaced, _ = store.get_or_create_run(
        PipelineRunRequest(
            name="placeholder",
            project=store.get_project("default").id,
            snapshot=ids["static"],
            orchestrator_run_id="replaced",
            status=ExecutionStatus.RUNNING,
            orchestrator_environment={"after": 2},
        )
    )
    assert replaced.id == placeholder.id
    assert replaced.orchestrator_environment == {"after": 2}
    assert _references(store) == (17, 0, 0)

    reads = _read(store, ids)
    assert created["static"] == store.get_snapshot(ids["static"])
    assert created["dynamic-step"] == store.get_run_step(ids["dynamic-step"])
    assert created["template"] == store.get_run_template(ids["template"])
    assert (
        created["static-run"].metadata
        == store.get_run(ids["static-run"]).metadata
    )
    assert store.get_run(replaced.id) == replaced
    for name, response in {
        "snapshot static True": store.update_snapshot(
            ids["static"], PipelineSnapshotUpdate()
        ),
        "run static True": store.update_run(
            ids["static-run"], PipelineRunUpdate()
        ),
        "step dynamic True": store.update_run_step(
            ids["dynamic-step"], StepRunUpdate()
        ),
        "template True": store.update_run_template(
            ids["template"], RunTemplateUpdate()
        ),
    }.items():
        assert response.model_dump()["metadata"] == reads[name]["metadata"]
    # Status changes load the snapshot before the response is refreshed.
    running = store.create_run_step(
        _step_request(store, replaced.id, "b").model_copy(
            update={"status": ExecutionStatus.RUNNING}
        )
    )
    step = store.update_run_step(
        running.id, StepRunUpdate(status=ExecutionStatus.COMPLETED)
    )
    assert step == store.get_run_step(running.id)
    run = store.update_run(
        ids["static-run"], PipelineRunUpdate(status=ExecutionStatus.FAILED)
    )
    assert run == store.get_run(ids["static-run"])

    store.config.execution_payloads_enabled = False
    payloads, references = _payload_rows(store), _references(store)[0]
    _create_records(store, prefix="off-")
    assert _payload_rows(store) == payloads
    assert _references(store)[:2] == (references, 0)
    assert _read(store, ids)["step dynamic True"]["metadata"]["source_code"]


def test_status_updates_read_payloads_of_a_snapshot_in_the_session(
    store: SqlZenStore,
) -> None:
    """A status update responds when its session still holds the snapshot.

    Whether the snapshot that the status update loads is still in the
    session when the response is refreshed depends on garbage collection, so
    the test keeps it alive.
    """
    store.config.execution_payloads_enabled = True
    ids = {name: r.id for name, r in _create_records(store).items()}
    running = store.create_run_step(
        _step_request(store, ids["static-run"], "b").model_copy(
            update={"status": ExecutionStatus.RUNNING}
        )
    )
    kept = []
    update_status = PipelineRunSchema.update_status

    def keep_snapshot(
        run: PipelineRunSchema, *args: Any, **kwargs: Any
    ) -> Any:
        kept.append(run.snapshot)
        return update_status(run, *args, **kwargs)

    with patch.object(PipelineRunSchema, "update_status", keep_snapshot):
        step = store.update_run_step(
            running.id, StepRunUpdate(status=ExecutionStatus.COMPLETED)
        )
        run = store.update_run(
            ids["dynamic-run"],
            PipelineRunUpdate(status=ExecutionStatus.FAILED),
        )
    assert len(kept) == 2
    assert step == store.get_run_step(running.id)
    assert run == store.get_run(ids["dynamic-run"])


def test_failed_writes_leave_no_dangling_reference(
    store: SqlZenStore,
) -> None:
    """A rejected or interrupted write leaves unused payloads only."""
    store.config.execution_payloads_enabled = True
    created = _create_records(store)
    snapshots = store.list_snapshots(PipelineSnapshotFilter()).total

    with pytest.raises(EntityExistsError):
        store.create_snapshot(
            _snapshot_request(store, "static").model_copy(
                update={
                    "pipeline": created["static"].pipeline.id,
                    "source_code": f"{SOURCE} {SECRET}",
                }
            )
        )
    with pytest.raises(EntityExistsError):
        store.create_run_step(
            _step_request(store, created["dynamic-run"].id, "a", True)
        )
    with (
        patch.object(
            SqlZenStore,
            "_create_or_reuse_code_reference",
            side_effect=RuntimeError("stopped between the two commits"),
        ),
        pytest.raises(RuntimeError),
    ):
        store.create_snapshot(
            _snapshot_request(store, "interrupted").model_copy(
                update={"client_environment": {"client": SECRET}}
            )
        )

    assert store.list_snapshots(PipelineSnapshotFilter()).total == snapshots
    assert _references(store)[1] == 0
    with Session(store.engine) as session:
        stored = session.exec(sa.select(ExecutionPayloadSchema)).all()
    texts = [row[0].to_text() for row in stored]
    assert any(SECRET in text for text in texts)


def test_run_environment_falls_back_inline(store: SqlZenStore) -> None:
    """A failed environment save keeps the run inline and logs no text."""
    store.config.execution_payloads_enabled = True
    snapshot = store.create_snapshot(_snapshot_request(store, "static"))
    error = OperationalError(
        f"INSERT {SECRET}", {"payload": SECRET}, Exception(1205, SECRET)
    )
    with (
        patch(
            "zenml.zen_stores.sql_zen_store.save_execution_payloads",
            side_effect=error,
        ),
        patch("zenml.zen_stores.sql_zen_store.logger.warning") as warning,
    ):
        run, created = store.get_or_create_run(
            PipelineRunRequest(
                name="inline",
                project=snapshot.project_id,
                snapshot=snapshot.id,
                orchestrator_run_id="inline",
                status=ExecutionStatus.RUNNING,
                orchestrator_environment={"env": SECRET},
            )
        )

    assert created and run.orchestrator_environment == {"env": SECRET}
    message = warning.call_args.args[0] % warning.call_args.args[1:]
    assert "Exception 1205" in message
    assert SECRET not in message


def test_rejected_run_request_saves_nothing(store: SqlZenStore) -> None:
    """A run request that the creation hook rejects writes no run or text."""
    store.config.execution_payloads_enabled = True
    snapshot = store.create_snapshot(_snapshot_request(store, "static"))
    placeholder, _ = store.get_or_create_run(
        PipelineRunRequest(
            name="placeholder",
            project=snapshot.project_id,
            snapshot=snapshot.id,
            status=ExecutionStatus.INITIALIZING,
            orchestrator_environment={"before": 1},
        )
    )
    payloads = _payload_rows(store)

    def reject() -> None:
        raise PermissionError("rejected")

    for name, update in (
        # Replaces the placeholder.
        ("placeholder", {"orchestrator_run_id": "replace"}),
        # Creates a run.
        ("new", {"status": ExecutionStatus.INITIALIZING}),
    ):
        request = PipelineRunRequest(
            name=name,
            project=snapshot.project_id,
            snapshot=snapshot.id,
            status=ExecutionStatus.RUNNING,
            orchestrator_environment={"env": f"{name} {SECRET}"},
        ).model_copy(update=update)
        with pytest.raises(PermissionError):
            store.get_or_create_run(request, pre_creation_hook=reject)

    assert _payload_rows(store) == payloads
    assert store.list_runs(PipelineRunFilter()).total == 1
    assert store.get_run(placeholder.id).status == ExecutionStatus.INITIALIZING


def test_writers_waiting_on_a_rolled_back_insert_store_the_text_once(
    store: SqlZenStore,
) -> None:
    """Writers waiting on another insert of their text all get one payload.

    Concurrent first writers of a text find no payload and then wait on the
    insert of the first. When it rolls back, the waiters can deadlock.
    """
    if store.engine.dialect.name == "sqlite":
        pytest.skip("A held SQLite write transaction locks the database.")
    text = f"{SOURCE} first write"
    payload_id = hashlib.sha256(text.encode("utf-8")).hexdigest()
    results: List[Any] = []

    def write() -> None:
        with Session(store.engine) as session:
            try:
                results.append(save_execution_payloads(session, [text]))
            except Exception as error:
                results.append(error)

    writers = [threading.Thread(target=write, daemon=True) for _ in range(4)]
    waiting = sa.text(
        "SELECT COUNT(*) FROM information_schema.processlist "
        "WHERE db = DATABASE() AND info LIKE 'INSERT INTO execution_payload%'"
    )
    with store.engine.connect() as holder, store.engine.connect() as monitor:
        holder.execute(
            sa.insert(ExecutionPayloadSchema).values(
                sha256=payload_id, payload=b"held"
            )
        )
        for writer in writers:
            writer.start()
        while all(writer.is_alive() for writer in writers) and (
            monitor.scalar(waiting) < len(writers)
        ):
            pass
        holder.rollback()
    for writer in writers:
        writer.join(timeout=120)

    assert not any(writer.is_alive() for writer in writers)
    assert results == [{text: payload_id}] * len(writers)
    with Session(store.engine) as session:
        stored = session.exec(sa.select(ExecutionPayloadSchema)).all()
    assert [(row[0].sha256, row[0].to_text()) for row in stored] == [
        (payload_id, text)
    ]


def test_missing_payload_raises(store: SqlZenStore) -> None:
    """A read of a reference whose payload is gone raises."""
    store.config.execution_payloads_enabled = True
    snapshot = store.create_snapshot(_snapshot_request(store, "static"))
    with Session(store.engine) as session:
        session.execute(sa.delete(ExecutionPayloadSchema))
        session.commit()

    with pytest.raises(RuntimeError, match="Missing execution payload"):
        store.get_snapshot(snapshot.id)


def _placeholder(store: SqlZenStore, name: str) -> UUID:
    """Create a placeholder run on a snapshot of its own."""
    return store.get_or_create_run(
        PipelineRunRequest(
            name=name,
            project=store.get_project("default").id,
            snapshot=store.create_snapshot(_snapshot_request(store, name)).id,
            status=ExecutionStatus.INITIALIZING,
            orchestrator_environment={"before": name},
        )
    )[0].id


def _replace_placeholder(store: SqlZenStore, run_id: UUID) -> None:
    """Write a new run environment, like a running orchestrator does."""
    name = store.get_run(run_id).name
    store.get_or_create_run(
        PipelineRunRequest(
            name=name,
            project=store.get_project("default").id,
            snapshot=store.get_run(run_id).snapshot.id,
            orchestrator_run_id=name,
            status=ExecutionStatus.RUNNING,
            orchestrator_environment={"after": name},
        )
    )


def _pending(store: SqlZenStore) -> int:
    return sum(get_execution_payload_status(store.engine).pending.values())


def test_convert_keeps_reads_and_leaves_nothing_pending(
    store: SqlZenStore,
) -> None:
    """Convert keeps every response and compresses each new text once."""
    ids = {name: r.id for name, r in _create_records(store).items()}
    _reference(store, FIELDS[::2])
    _create_records(store, prefix="copy-")
    expected = _read(store, ids)
    payloads = _payload_rows(store)

    with patch.object(
        ExecutionPayloadSchema,
        "from_text",
        side_effect=ExecutionPayloadSchema.from_text,
    ) as from_text:
        converted = convert_execution_payloads(store.engine)

    assert sum(converted.values()) > from_text.call_count
    assert _payload_rows(store) == payloads + from_text.call_count
    assert _read(store, ids) == expected
    assert _pending(store) == 0
    assert _references(store)[1:] == (0, 0)


def test_interrupted_convert_continues(
    store: SqlZenStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A convert stopped after a batch finishes when it runs again."""
    ids = {name: r.id for name, r in _create_records(store).items()}
    expected = _read(store, ids)
    pending = _pending(store)
    monkeypatch.setattr(execution_payloads, "_BATCH_ROWS", 1)
    save = execution_payloads.save_execution_payloads
    calls: List[int] = []

    def save_then_stop(session: Session, texts: Any) -> Dict[str, str]:
        calls.append(1)
        if len(calls) > 1:
            raise KeyboardInterrupt
        return save(session, texts)

    with (
        patch.object(
            execution_payloads,
            "save_execution_payloads",
            side_effect=save_then_stop,
        ),
        pytest.raises(KeyboardInterrupt),
    ):
        convert_execution_payloads(store.engine)

    assert _pending(store) == pending - 1
    assert _read(store, ids) == expected
    convert_execution_payloads(store.engine)
    assert _pending(store) == 0
    assert _read(store, ids) == expected


def test_live_writer_keeps_its_value(store: SqlZenStore) -> None:
    """A text written during or after a convert batch is never lost."""
    during = _placeholder(store, "during")
    after = _placeholder(store, "after")
    save = execution_payloads.save_execution_payloads

    def save_while_writing(session: Session, texts: Any) -> Dict[str, str]:
        if '{"before": "during"}' in texts:
            _replace_placeholder(store, during)
        return save(session, texts)

    with (
        patch.object(
            execution_payloads,
            "save_execution_payloads",
            side_effect=save_while_writing,
        ),
        pytest.raises(ExecutionPayloadError),
    ):
        convert_execution_payloads(store.engine)
    assert store.get_run(during).orchestrator_environment == {
        "after": "during"
    }

    convert_execution_payloads(store.engine)
    _replace_placeholder(store, after)
    assert store.get_run(after).orchestrator_environment == {"after": "after"}
    assert store.get_run(during).orchestrator_environment == {
        "after": "during"
    }
    assert _pending(store) == 1


def test_prune_deletes_only_unused_payloads(store: SqlZenStore) -> None:
    """A dry run deletes nothing, and prune keeps every used payload."""
    store.config.execution_payloads_enabled = True
    ids = {name: r.id for name, r in _create_records(store).items()}
    expected = _read(store, ids)
    with Session(store.engine) as session:
        save_execution_payloads(session, ["unused 1", "unused 2"])
    payloads = _payload_rows(store)

    assert prune_execution_payloads(store.engine, dry_run=True) == 2
    assert _payload_rows(store) == payloads
    assert prune_execution_payloads(store.engine, dry_run=False) == 2
    assert _payload_rows(store) == payloads - 2
    assert _references(store)[1] == 0
    assert _read(store, ids) == expected


def test_cli_prints_counts_and_no_text(store: SqlZenStore) -> None:
    """The commands print counts, and an unexpected error by type only."""
    from zenml.cli.cli import cli

    _create_records(store)
    runner = CliRunner()
    group = cli.commands["execution-payloads"]
    with patch.object(
        execution_payloads,
        "open_execution_payload_database",
        return_value=store.engine,
    ):
        outputs = [
            runner.invoke(group, command)
            for command in (["status"], ["convert"], ["prune", "--dry-run"])
        ]
        with patch.object(
            execution_payloads,
            "convert_execution_payloads",
            side_effect=OperationalError(SECRET, {}, Exception(SECRET)),
        ):
            failed = runner.invoke(group, ["convert"])

    assert [result.exit_code for result in outputs] == [0, 0, 0]
    assert "step_run.source_code: 2 pending" in outputs[0].output
    assert "step_run.source_code: 2 converted" in outputs[1].output
    assert "0 unused payloads would be deleted." in outputs[2].output
    assert failed.exit_code == 1
    assert "OperationalError" in failed.output
    texts = ("def s():", SECRET, "a docstring", '"client"')
    for result in (*outputs, failed):
        assert not any(text in result.output for text in texts)


def test_commands_create_no_database(tmp_path: Path) -> None:
    """The commands refuse a missing SQLite database instead of creating it."""
    from zenml.cli.cli import cli
    from zenml.config.global_config import GlobalConfiguration
    from zenml.config.store_config import StoreConfiguration

    for path in (tmp_path / "zenml.db", tmp_path / "missing" / "zenml.db"):
        with patch.object(
            GlobalConfiguration,
            "store_configuration",
            new_callable=PropertyMock,
            return_value=StoreConfiguration(
                type=StoreType.SQL, url=f"sqlite:///{path}"
            ),
        ):
            result = CliRunner().invoke(
                cli.commands["execution-payloads"], ["status"]
            )

        assert result.exit_code == 1
        assert "does not exist" in result.output
    assert list(tmp_path.iterdir()) == []
