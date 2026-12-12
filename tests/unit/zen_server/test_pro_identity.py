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
"""A Pro server deployed without an organization learns it from ZenML Pro."""

import asyncio
import hashlib
import hmac
import json
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import requests
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import (
    BatchLogRecordProcessor,
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from sqlalchemy import event
from sqlmodel import Session, select

from zenml.client import Client
from zenml.constants import ENV_ZENML_SERVER
from zenml.exceptions import (
    AuthorizationException,
    CredentialsNotValid,
    IllegalOperationError,
)
from zenml.models import (
    APIKeyRequest,
    ServiceAccountInternalRequest,
    UserFilter,
    WebhookRequest,
)
from zenml.webhooks.providers.custom import (
    CUSTOM_EVENT_HEADER,
    CUSTOM_SIGNATURE_HEADER,
)
from zenml.zen_server import auth, cloud_utils, otel, zen_server_api
from zenml.zen_server import utils as zen_server_utils
from zenml.zen_server.feature_gate.zenml_cloud_feature_gate import (
    ZenMLCloudFeatureGateInterface,
)
from zenml.zen_server.jwt import JWTToken
from zenml.zen_server.routers import webhook_endpoints
from zenml.zen_stores import sql_zen_store
from zenml.zen_stores.schemas import ServerSettingsSchema
from zenml.zen_stores.sql_zen_store import SqlZenStore

API = "https://api.example.com"
DASHBOARD = "https://cloud.example.com"
NOTHING_STORED = (None, None, None, None)


class ProWorkspace:
    """A Pro workspace: its server processes on one real database.

    It answers their HTTP calls to the ZenML Pro API. Until `claim` it has no
    organization: the API refuses its server's credentials and reports none.
    Its sign-in route answers with `authorize_status`.
    """

    def __init__(self, database: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.database, self.monkeypatch = database, monkeypatch
        self.id = uuid4()
        self.login_status = 401
        self.authorize_status = 200
        self.sign_in_answer: Optional[Dict[str, Any]] = None
        self.status_answer: Any = None
        self.calls: List[Tuple[str, str, Any]] = []
        self.store = self.new_process()

    def claim(
        self, organization_id: UUID, org: str = "org", name: str = "ws"
    ) -> None:
        """Report the workspace with an organization, at sign-in and start."""
        organization = {"id": str(organization_id), "name": org}
        dates = {"created": "2026-01-01T00:00", "updated": "2026-01-01T00:00"}
        self.login_status = 200
        self.sign_in_answer = {
            "workspace_id": str(self.id),
            "workspace_name": name,
            "organization_id": str(organization_id),
            "organization_name": org,
        }
        self.status_answer = {
            "id": str(self.id),
            "name": name,
            "organization": {**organization, **dates},
            "desired_state": "available",
            "state_reason": "",
            "status": "available",
            "zenml_service": {"configuration": None},
        }

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        path = url.removeprefix(API)
        self.calls.append((method.upper(), path, kwargs.get("json")))
        response = requests.Response()
        response.status_code = 200
        body: Any = {}
        if path == "/auth/login":
            response.status_code = self.login_status
            body = {"access_token": "token", "expires_in": 3600}
        elif path == "/workspace_status":
            body = self.status_answer
        elif path.endswith("/authorize"):
            response.status_code = self.authorize_status
            user = {"id": str(uuid4()), "username": str(uuid4())}
            body = {"user": user, "workspace": self.sign_in_answer}
        response._content = json.dumps(body).encode()
        return response

    def new_process(self) -> SqlZenStore:
        """Make a new server process on the database the active one."""
        store = SqlZenStore(
            config=self.database, skip_default_registrations=True
        )
        self.monkeypatch.setattr(zen_server_utils, "_zen_store", store)
        self.monkeypatch.setattr(zen_server_utils, "_server_config", None)
        self.monkeypatch.setattr(cloud_utils, "_cloud_connection", None)
        return store

    def start(self) -> SqlZenStore:
        """Run the real start-up of a new server process, until it serves."""
        store = self.new_process()
        asyncio.run(zen_server_api.lifespan(zen_server_api.app).__aenter__())
        return store


@pytest.fixture
def workspace(
    clean_client: Client, monkeypatch: pytest.MonkeyPatch
) -> ProWorkspace:
    """A Pro workspace whose server is deployed without an organization.

    Only the server's HTTP calls and its start-up steps unrelated to ZenML
    Pro are replaced.
    """
    workspace = ProWorkspace(clean_client.zen_store.config, monkeypatch)
    for key, value in {
        "DEPLOYMENT_TYPE": "cloud",
        "JWT_SECRET_KEY": "one-secret-shared-by-every-process",
        "PRO_API_URL": API,
        "PRO_DASHBOARD_URL": DASHBOARD,
        "PRO_OAUTH2_CLIENT_SECRET": "secret",
        "PRO_OAUTH2_AUDIENCE": "audience",
        "PRO_WORKSPACE_ID": str(workspace.id),
        "PRO_ORGANIZATION_ID": "",
    }.items():
        monkeypatch.setenv(f"ZENML_SERVER_{key}", value)
    monkeypatch.setattr(requests.Session, "request", workspace.request)
    connectors = zen_server_api.service_connector_registry
    monkeypatch.setattr(connectors, "initialized", True)
    monkeypatch.setattr(otel, "_otel_learned_identity", None)
    for name, step in list(vars(zen_server_api).items()):
        if name.startswith(("initialize_", "register_", "start_event_loop")):
            stub = AsyncMock() if asyncio.iscoroutinefunction(step) else Mock()
            monkeypatch.setattr(zen_server_api, name, stub)
    return workspace


def sign_in() -> None:
    auth.authenticate_external_user("external-token")


def stored_identity(store: SqlZenStore) -> Tuple[Any, ...]:
    with Session(store.engine) as session:
        row = session.exec(select(ServerSettingsSchema)).one()
        return (
            row.pro_workspace_id,
            row.pro_organization_id,
            row.pro_organization_name,
            row.pro_workspace_name,
        )


def local_credentials(store: SqlZenStore) -> Tuple[str, str]:
    """Make a local service account and return its API key and a token."""
    account = store.create_service_account(
        ServiceAccountInternalRequest(name="local-sa", active=True)
    )
    api_key = store.create_api_key(
        service_account_id=account.id, api_key=APIKeyRequest(name="local")
    ).key
    return str(api_key), JWTToken(user_id=account.id).encode()


def accepted(credential: str) -> bool:
    try:
        auth.authenticate_credentials(access_token=credential)
    except CredentialsNotValid:
        return False
    return True


def webhook_delivery(store: SqlZenStore) -> Dict[str, Any]:
    """Make a webhook and return a delivery signed with its secret."""
    webhook = store.create_webhook(
        WebhookRequest(
            name="hook",
            webhook_type="custom",
            project=store.get_project("default").id,
            secret="signing-secret",
        )
    )
    body = b"{}"
    signature = hmac.new(b"signing-secret", body, hashlib.sha256).hexdigest()
    headers = {
        CUSTOM_SIGNATURE_HEADER: f"sha256={signature}",
        CUSTOM_EVENT_HEADER: "ready",
    }
    return dict(
        webhook_type="custom",
        webhook_id=webhook.id,
        body=body,
        headers=headers,
    )


def delivered(delivery: Dict[str, Any]) -> bool:
    try:
        webhook_endpoints._receive_webhook_event(**delivery)
    except CredentialsNotValid:
        return False
    return True


def test_start_with_refused_credentials_runs_without_organization(
    workspace: ProWorkspace,
) -> None:
    """Local credentials wait for a sign-in; another login failure stops it."""
    credentials = local_credentials(workspace.store)
    workspace.login_status = 500
    with pytest.raises(RuntimeError):
        workspace.start()

    workspace.login_status = 401
    store = workspace.start()
    assert stored_identity(store) == NOTHING_STORED
    assert store.get_store_info().dashboard_url == ""
    assert [accepted(c) for c in credentials] == [False, False]

    workspace.claim(uuid4())
    sign_in()
    assert [accepted(c) for c in credentials] == [True, True]


def test_start_without_organization_learns_it_from_the_status_answer(
    workspace: ProWorkspace,
) -> None:
    """Local credentials then work with no sign-in; a 401 now fails a start."""
    credentials = local_credentials(workspace.store)
    organization_id = uuid4()
    workspace.claim(organization_id)
    learned = (workspace.id, organization_id, "org", "ws")
    assert stored_identity(workspace.start()) == learned
    assert [accepted(c) for c in credentials] == [True, True]

    workspace.claim(organization_id, "new-org", "new-ws")
    assert stored_identity(workspace.start())[2:] == ("new-org", "new-ws")

    workspace.login_status = 401
    with pytest.raises(cloud_utils.ProAPICredentialsRefusedError):
        workspace.start()


def spoiled(answer: Any, change: Optional[Dict[str, Any]]) -> Any:
    """The answer with some fields changed, or a null answer."""
    return change and {**answer, **change}


@pytest.mark.parametrize(
    "change",
    [None, {"organization": None}, {"id": str(uuid4())}],
    ids=["null", "invalid", "another workspace"],
)
def test_start_fails_on_a_status_answer_that_is_not_this_workspace(
    workspace: ProWorkspace, change: Optional[Dict[str, Any]]
) -> None:
    """Nothing is stored from a null, invalid or foreign answer."""
    workspace.claim(uuid4())
    workspace.status_answer = spoiled(workspace.status_answer, change)

    with pytest.raises(AuthorizationException):
        workspace.start()
    assert stored_identity(workspace.store) == NOTHING_STORED


def test_organization_in_the_environment_is_never_replaced_by_a_learned_one(
    workspace: ProWorkspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It only sends its status at start, yet checks the workspace at sign-in."""
    workspace.claim(uuid4(), "learned-org", "learned-ws")
    sign_in()
    learned = stored_identity(workspace.store)

    organization_id = uuid4()
    monkeypatch.setenv(
        "ZENML_SERVER_PRO_ORGANIZATION_ID", str(organization_id)
    )
    workspace.claim(uuid4(), "reported-org", "reported-ws")
    workspace.status_answer = None
    store = workspace.start()
    sign_in()
    assert ("PATCH", "/workspace_status", None) in workspace.calls
    assert store.get_pro_organization_id() == organization_id
    assert stored_identity(store) == learned

    workspace.sign_in_answer["workspace_id"] = str(uuid4())
    with pytest.raises(AuthorizationException):
        sign_in()


def test_no_server_signs_in_to_an_api_without_the_sign_in_route(
    workspace: ProWorkspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 refuses the sign-in, and the server asks no other route."""
    workspace.claim(uuid4())
    sign_in()
    workspace.authorize_status = 404
    sign_in_route = f"/workspaces/{workspace.id}/authorize"

    workspace.calls.clear()
    with pytest.raises(AuthorizationException):
        sign_in()
    assert [path for _, path, _ in workspace.calls] == [sign_in_route]

    monkeypatch.setenv("ZENML_SERVER_PRO_ORGANIZATION_ID", str(uuid4()))
    workspace.new_process()
    workspace.calls.clear()
    with pytest.raises(AuthorizationException):
        sign_in()
    assert [path for _, path, _ in workspace.calls] == [sign_in_route]


@pytest.mark.parametrize(
    "change, logged",
    [
        (None, "('workspace',)"),
        (
            {"organization_id": "not-a-uuid"},
            "('workspace', 'organization_id')",
        ),
        ({"workspace_id": str(uuid4())}, "instead of this server's workspace"),
    ],
    ids=["null", "invalid", "another workspace"],
)
def test_sign_in_that_does_not_name_this_workspace_changes_nothing(
    workspace: ProWorkspace,
    change: Optional[Dict[str, Any]],
    logged: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is refused before a user or an identity is stored.

    The log names what was wrong with the answer, and no invalid value.
    """
    store = workspace.store
    users = store.list_users(UserFilter()).total
    workspace.claim(uuid4())
    workspace.sign_in_answer = spoiled(workspace.sign_in_answer, change)
    with pytest.raises(AuthorizationException):
        sign_in()
    assert stored_identity(store) == NOTHING_STORED
    assert logged in caplog.text
    assert "not-a-uuid" not in caplog.text

    workspace.claim(uuid4())
    sign_in()
    learned = stored_identity(store)
    workspace.claim(uuid4())
    workspace.sign_in_answer = spoiled(workspace.sign_in_answer, change)
    with pytest.raises(AuthorizationException):
        sign_in()
    assert stored_identity(store) == learned
    assert store.list_users(UserFilter()).total == users + 1


def test_every_process_sees_a_learned_or_changed_identity_at_once(
    workspace: ProWorkspace,
) -> None:
    """No process keeps a copy: each reads what another one stored."""
    first, second = workspace.store, workspace.new_process()
    assert first.get_pro_organization_id() is None
    assert second.get_pro_organization_id() is None

    organization_id = uuid4()
    workspace.claim(organization_id)
    sign_in()
    assert first.get_pro_organization_id() == organization_id
    assert second.get_pro_organization_id() == organization_id

    organization_id = uuid4()
    workspace.claim(organization_id, "new-org", "new-ws")
    workspace.start()
    for store in (first, second):
        info = store.get_store_info()
        assert store.get_pro_organization_id() == organization_id
        assert info.pro_organization_name == "new-org"
        assert info.dashboard_url == f"{DASHBOARD}/workspaces/new-ws"


def test_telemetry_names_the_organization_once_the_server_learns_it(
    workspace: ProWorkspace,
) -> None:
    """Each signal names the identity read last, so needs no restart."""
    resource = otel._create_resource(zen_server_utils.server_config())
    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    metrics = InMemoryMetricReader()
    tracers = TracerProvider(resource=resource)
    tracers.add_span_processor(SimpleSpanProcessor(spans))
    loggers = LoggerProvider(resource=resource)
    loggers.add_log_record_processor(SimpleLogRecordProcessor(logs))
    meters = MeterProvider(resource=resource, metric_readers=[metrics])

    tracers.get_tracer("test").start_span("request").end()
    loggers.get_logger("test").emit(body="request")
    meters.get_meter("test").create_counter("requests").add(1)

    def sent() -> List[Dict[str, Any]]:
        metric_data = metrics.get_metrics_data()
        assert metric_data is not None
        return [
            {
                key: value
                for key, value in signal.resource.attributes.items()
                if key.startswith(("zenml.", "service.name"))
            }
            for signal in (
                spans.get_finished_spans()[0],
                logs.get_finished_logs()[0],
                metric_data.resource_metrics[0],
            )
        ]

    deployed = {
        "service.name": "zenml-server",
        "zenml.workspace.id": str(workspace.id),
    }
    assert sent() == [deployed] * 3

    organization_id = uuid4()
    for org, learn in (("org", sign_in), ("renamed-org", workspace.start)):
        workspace.claim(organization_id, org)
        learn()
        learned = {
            "zenml.workspace.name": "ws",
            "zenml.organization.id": str(organization_id),
            "zenml.organization.name": org,
        }
        assert sent() == [{**deployed, **learned}] * 3


def eventually(condition: Callable[[], bool]) -> bool:
    """Whether the condition comes true within ten seconds."""
    deadline = time.monotonic() + 10
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


@contextmanager
def sql_statements(store: SqlZenStore) -> Iterator[List[str]]:
    """The SQL statements the store's engine runs meanwhile."""
    statements: List[str] = []

    def record(*execution: Any) -> None:
        statements.append(execution[2])

    event.listen(store.engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(store.engine, "before_cursor_execute", record)


def test_telemetry_names_an_organization_another_process_learned(
    workspace: ProWorkspace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A process reads the stored identity at its start, then on a timer."""
    monkeypatch.setenv("ZENML_SERVER_OTEL_EXPORTER_OTLP_ENDPOINT", API)
    other, organization_id = workspace.store, uuid4()

    def learn(org: str) -> None:
        workspace.claim(organization_id, org)
        other.learn_pro_identity(
            cloud_utils.validate_pro_workspace_identity(
                workspace.sign_in_answer
            )
        )

    def organization_name(resource: Any) -> Any:
        return resource.attributes.get("zenml.organization.name")

    resource = otel._create_resource(zen_server_utils.server_config())
    learn("org")
    # The start marks the process as a server. A console log written while
    # it is marked keeps the server layout for every later test.
    with (
        monkeypatch.context() as server,
        caplog.at_level("ERROR", logger="zenml"),
    ):
        server.setenv(ENV_ZENML_SERVER, "true")
        zen_server_utils.initialize_zen_store()
    assert organization_name(resource) == "org"

    # The real set-up, which starts the timer, without the three exporters.
    signal = Mock(return_value=True)
    for step in ("traces", "metrics", "logs"):
        monkeypatch.setattr(otel, f"_configure_{step}", signal)
    monkeypatch.setattr(otel, "_instrument_requests", Mock())
    interval = "OTEL_LEARNED_IDENTITY_REFRESH_INTERVAL_SECONDS"
    monkeypatch.setattr(otel, interval, 0.01)
    otel.configure_otel(zen_server_utils.server_config())
    try:
        resource = signal.call_args.kwargs["resource"]
        learn("renamed-org")
        assert eventually(lambda: organization_name(resource) == "renamed-org")
    finally:
        otel.shutdown_otel()
        for thread in threading.enumerate():
            if thread.name == "zenml-otel-learned-identity":
                thread.join(timeout=10)


def test_sign_in_never_waits_for_a_read_and_its_identity_is_the_newer_one(
    workspace: ProWorkspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that started before a sign-in and ends after it is dropped."""
    resource = otel._create_resource(zen_server_utils.server_config())
    organization_id = uuid4()
    workspace.claim(organization_id, "org")
    sign_in()
    read, signed_in = SqlZenStore.get_pro_config, []

    def read_during_which_the_organization_is_renamed(store: Any) -> Any:
        stored_before = read(store)
        if not signed_in:
            signed_in.append(False)
            workspace.claim(organization_id, "renamed-org")
            request = threading.Thread(target=sign_in, daemon=True)
            request.start()
            request.join(timeout=10)
            signed_in[0] = not request.is_alive()
        return stored_before

    monkeypatch.setattr(
        SqlZenStore,
        "get_pro_config",
        read_during_which_the_organization_is_renamed,
    )
    otel.refresh_learned_identity()

    assert signed_in == [True]
    assert resource.attributes["zenml.organization.name"] == "renamed-org"


def test_sign_in_reads_no_settings_for_telemetry(
    workspace: ProWorkspace,
) -> None:
    """Telemetry takes the identity the sign-in validated, with no read."""
    workspace.claim(uuid4())
    sign_in()
    with sql_statements(workspace.store) as without_telemetry:
        sign_in()
    otel._create_resource(zen_server_utils.server_config())
    with sql_statements(workspace.store) as with_telemetry:
        sign_in()

    def on_settings(statements: List[str]) -> List[str]:
        return [s for s in statements if "server_settings" in s]

    assert on_settings(without_telemetry)
    assert on_settings(with_telemetry) == on_settings(without_telemetry)


def test_sending_a_log_reads_no_identity_so_sending_comes_to_an_end(
    workspace: ProWorkspace, caplog: pytest.LogCaptureFixture
) -> None:
    """A read while sending logs twice, and those logs would be sent too."""
    exporters = pytest.importorskip(
        "opentelemetry.exporter.otlp.proto.http._log_exporter"
    )
    handlers = pytest.importorskip(
        "opentelemetry.instrumentation.logging.handler"
    )
    resource = otel._create_resource(zen_server_utils.server_config())
    workspace.claim(uuid4())
    sign_in()
    loggers = LoggerProvider(resource=resource)
    loggers.add_log_record_processor(
        BatchLogRecordProcessor(
            exporters.OTLPLogExporter(endpoint=f"{API}/v1/logs"),
            schedule_delay_millis=100,
        )
    )
    handler = handlers.LoggingHandler(
        level=logging.DEBUG, logger_provider=loggers
    )
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger=sql_zen_store.__name__)
    flushed: List[bool] = []
    workspace.calls.clear()
    logging.getLogger().addHandler(handler)
    try:
        with sql_statements(workspace.store) as statements:
            logging.getLogger("application").debug("request")
            flush = threading.Thread(
                target=lambda: flushed.append(loggers.force_flush()),
                daemon=True,
            )
            flush.start()
            flush.join(timeout=10)
            flushed_in_time = list(flushed)
            sent = [path for _, path, _ in workspace.calls]
    finally:
        logging.getLogger().removeHandler(handler)
        loggers.shutdown()

    assert flushed_in_time == [True]
    assert sent == ["/v1/logs"]
    assert statements == []


def test_database_restored_into_another_workspace_lends_no_organization(
    workspace: ProWorkspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other workspace has no organization until it learns its own."""
    credentials = local_credentials(workspace.store)
    delivery = webhook_delivery(workspace.store)
    workspace.claim(uuid4(), "old-org", "old-ws")
    sign_in()
    assert [accepted(c) for c in credentials] == [True, True]
    assert delivered(delivery)

    workspace.id, organization_id = uuid4(), uuid4()
    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_ID", str(workspace.id))
    restored = workspace.new_process()
    assert restored.get_pro_organization_id() is None
    assert [accepted(c) for c in credentials] == [False, False]
    assert not delivered(delivery)

    workspace.claim(organization_id)
    sign_in()
    assert stored_identity(restored)[:2] == (workspace.id, organization_id)
    assert delivered(delivery)


def test_feature_gate_refuses_entitlement_and_skips_usage_without_organization(
    workspace: ProWorkspace,
) -> None:
    """It makes no call to ZenML Pro, then uses the learned organization."""
    gate = ZenMLCloudFeatureGateInterface()
    with pytest.raises(IllegalOperationError):
        gate.check_entitlement("pipeline_run")
    gate.report_event("pipeline_run", resource_id=uuid4())
    assert workspace.calls == []

    organization_id = uuid4()
    workspace.claim(organization_id)
    sign_in()
    gate.check_entitlement("pipeline_run")
    gate.report_event("pipeline_run", resource_id=uuid4())
    entitlement, usage = workspace.calls[-2:]
    assert entitlement[1] == (
        f"/organizations/{organization_id}/entitlement/pipeline_run"
    )
    assert usage[2]["organization_id"] == str(organization_id)
    assert usage[2]["metadata"]["workspace_id"] == str(workspace.id)
