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
"""A Pro server deployed without an organization learns it at sign-in."""

import asyncio
import json
import logging
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

import pytest
import requests
from fastapi import Request
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from zenml.client import Client
from zenml.config.server_config import ServerConfiguration
from zenml.exceptions import (
    AuthorizationException,
    CredentialsNotValid,
    IllegalOperationError,
)
from zenml.models import (
    APIKeyRequest,
    ExternalUserModel,
    ServerProIdentity,
    ServiceAccountInternalRequest,
    UserFilter,
)
from zenml.zen_server import auth, middleware, zen_server_api
from zenml.zen_server import utils as server_utils
from zenml.zen_server.feature_gate import zenml_cloud_feature_gate
from zenml.zen_server.jwt import JWTToken
from zenml.zen_stores.schemas import ServerSettingsSchema
from zenml.zen_stores.sql_zen_store import SqlZenStore

DASHBOARD = "https://cloud.example.com"


class StubControlPlane:
    """Stands in for the ZenML Pro API: health, sign-in, entitlement, usage."""

    def __init__(self) -> None:
        self.workspace: Optional[Dict[str, Any]] = None
        self.knows_workspace = False
        self.reachable = True
        self.calls: List[Tuple[str, Any]] = []

    def requests_get(self, url: str, **kwargs: Any) -> SimpleNamespace:
        if url.endswith("/health"):
            self.calls.append(("health", url))
            if not self.reachable:
                raise requests.ConnectionError("unreachable")
            return SimpleNamespace(status_code=200, ok=True)
        return self.authorize_server(url, **kwargs)

    def claim(self, organization_id: UUID, org: str, workspace: str) -> None:
        self.knows_workspace = True
        self.workspace = {
            "organization_id": str(organization_id),
            "organization_name": org,
            "workspace_name": workspace,
        }

    def authorize_server(self, url: str, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(("authorize_server", kwargs["params"]))
        if not self.knows_workspace:
            return SimpleNamespace(status_code=404, json=lambda: {})
        payload: Dict[str, Any] = {
            "id": str(uuid4()),
            "username": str(uuid4()),
        }
        if self.workspace is not None:
            payload["workspace"] = self.workspace
        return SimpleNamespace(status_code=200, json=lambda: payload)

    def get(self, endpoint: str, params: Any) -> SimpleNamespace:
        self.calls.append(("get", endpoint))
        return SimpleNamespace(status_code=200, json=lambda: {})

    def post(self, endpoint: str, data: Any = None) -> SimpleNamespace:
        self.calls.append(("post", data))
        return SimpleNamespace(status_code=200, json=lambda: {})


@pytest.fixture
def pro_server(
    clean_client: Client, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """A Pro server on a real SQL store, deployed without an organization."""
    workspace_id = uuid4()
    for key, value in {
        "ZENML_SERVER_DEPLOYMENT_TYPE": "cloud",
        "ZENML_SERVER_PRO_API_URL": "https://api.example.com",
        "ZENML_SERVER_PRO_DASHBOARD_URL": DASHBOARD,
        "ZENML_SERVER_PRO_OAUTH2_CLIENT_SECRET": "secret",
        "ZENML_SERVER_PRO_OAUTH2_AUDIENCE": "audience",
        "ZENML_SERVER_PRO_WORKSPACE_ID": str(workspace_id),
        "ZENML_SERVER_PRO_IDENTITY_FROM_CONTROL_PLANE": "true",
        "ZENML_SERVER_PRO_ORGANIZATION_ID": "",
        "ZENML_SERVER_PRO_ORGANIZATION_NAME": "",
        "ZENML_SERVER_PRO_WORKSPACE_NAME": "",
    }.items():
        monkeypatch.setenv(key, value)

    store = clean_client.zen_store
    assert isinstance(store, SqlZenStore)
    control_plane = StubControlPlane()
    for module in (auth, server_utils):
        monkeypatch.setattr(module, "zen_store", lambda: store)
    for module in (auth, middleware, zen_server_api):
        monkeypatch.setattr(
            module, "server_config", ServerConfiguration.get_server_config
        )
    monkeypatch.setattr(requests, "get", control_plane.requests_get)
    monkeypatch.setattr(
        zenml_cloud_feature_gate, "cloud_connection", lambda: control_plane
    )
    return SimpleNamespace(
        store=store, control_plane=control_plane, workspace_id=workspace_id
    )


def sign_in() -> UUID:
    return auth.authenticate_external_user("external-token").user.id


def feature_gate_calls(pro_server: SimpleNamespace) -> List[Tuple[str, Any]]:
    """Check an entitlement and report a usage, return the calls they made."""
    pro_server.control_plane.calls.clear()
    gate = zenml_cloud_feature_gate.ZenMLCloudFeatureGateInterface()
    gate.check_entitlement("pipeline_run")
    gate.report_event("pipeline_run", resource_id=uuid4())
    return pro_server.control_plane.calls


def dashboard_redirect() -> str:
    response = asyncio.run(zen_server_api.dashboard(request=None))
    return str(response.headers["location"])


def readiness(query: str = "") -> int:
    """Probe `/ready` through the middleware that answers it."""

    async def not_reached(request: Request) -> None:
        raise AssertionError("`/ready` is answered by the middleware.")

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/ready",
            "query_string": query.encode(),
            "headers": [],
        }
    )
    response = asyncio.run(
        middleware.skip_health_middleware(request, not_reached)
    )
    return int(response.status_code)


def activate(store: SqlZenStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a store the one the server uses."""
    for module in (auth, server_utils):
        monkeypatch.setattr(module, "zen_store", lambda: store)


def another_process(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SqlZenStore:
    """A store of another process on the same database, made the active one."""
    store = SqlZenStore(
        config=pro_server.store.config, skip_default_registrations=True
    )
    activate(store, monkeypatch)
    return store


def settings_reads(store: SqlZenStore) -> List[str]:
    """Record every statement on the server settings table from now on."""
    statements: List[str] = []
    event.listen(
        store.engine,
        "before_cursor_execute",
        lambda conn, cursor, statement, *args: (
            statements.append(statement)
            if "server_settings" in statement
            else None
        ),
    )
    return statements


def stored_columns(store: SqlZenStore) -> Tuple[Any, ...]:
    from sqlmodel import Session, select

    with Session(store.engine) as session:
        row = session.exec(select(ServerSettingsSchema)).one()
        return (
            row.pro_workspace_id,
            row.pro_organization_id,
            row.pro_organization_name,
            row.pro_workspace_name,
        )


def test_unowned_server_refuses_sign_in_and_organization_scoped_work(
    pro_server: SimpleNamespace,
) -> None:
    """Before a claim: no names, users refused, no organization-scoped call."""
    users_before = pro_server.store.list_users(UserFilter()).total
    info = pro_server.store.get_store_info()
    assert info.pro_workspace_id == pro_server.workspace_id
    assert info.pro_organization_id is None
    assert info.pro_organization_name is None
    assert info.pro_workspace_name is None
    assert "organization_id" not in info.metadata
    assert info.dashboard_url == ""
    assert dashboard_redirect() == DASHBOARD

    with pytest.raises(IllegalOperationError):
        feature_gate_calls(pro_server)
    assert pro_server.control_plane.calls == []

    with pytest.raises(AuthorizationException):
        sign_in()
    assert pro_server.control_plane.calls == [
        ("authorize_server", f"server_id={pro_server.workspace_id}")
    ]
    assert pro_server.store.list_users(UserFilter()).total == users_before
    assert stored_columns(pro_server.store) == (None, None, None, None)


def test_incomplete_first_response_is_refused_and_a_retry_succeeds(
    pro_server: SimpleNamespace,
) -> None:
    """No user exists without an organization; the first complete one sticks."""
    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    users_before = pro_server.store.list_users(UserFilter()).total

    pro_server.control_plane.workspace = None
    with pytest.raises(AuthorizationException):
        sign_in()
    pro_server.control_plane.workspace = {
        "organization_id": str(organization_id),
        "organization_name": "org",
    }
    with pytest.raises(AuthorizationException):
        sign_in()
    assert pro_server.store.list_users(UserFilter()).total == users_before

    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()

    info = pro_server.store.get_store_info()
    assert info.pro_organization_id == organization_id
    assert info.pro_organization_name == "org"
    assert info.pro_workspace_name == "ws"
    assert info.metadata["organization_id"] == str(organization_id)
    assert info.dashboard_url == f"{DASHBOARD}/workspaces/ws"
    assert dashboard_redirect() == f"{DASHBOARD}/workspaces/ws"
    entitlement, usage = feature_gate_calls(pro_server)
    assert entitlement == (
        "get",
        f"/organizations/{organization_id}/entitlement/pipeline_run",
    )
    assert usage[1]["organization_id"] == str(organization_id)
    assert usage[1]["metadata"]["workspace_id"] == str(pro_server.workspace_id)


def test_concurrent_first_sign_ins_converge_on_one_owner(
    pro_server: SimpleNamespace,
) -> None:
    """Every concurrent first sign-in succeeds and one identity is stored."""
    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")

    with ThreadPoolExecutor(max_workers=8) as executor:
        users = list(executor.map(lambda _: sign_in(), range(8)))

    assert len(set(users)) == 8
    assert stored_columns(pro_server.store) == (
        pro_server.workspace_id,
        organization_id,
        "org",
        "ws",
    )


def test_another_process_reads_the_stored_identity_before_any_sign_in(
    pro_server: SimpleNamespace,
) -> None:
    """A restarted server or a worker knows the owner without a sign-in."""
    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()

    script = (
        "from zenml.zen_server.utils import (\n"
        "    initialize_zen_store,\n"
        "    pro_config_with_names,\n"
        ")\n"
        "initialize_zen_store()\n"
        "config = pro_config_with_names()\n"
        "print(config.organization_id, config.workspace_name)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.splitlines()[-1].split() == [
        str(organization_id),
        "ws",
    ]


def test_a_rename_refreshes_the_names(pro_server: SimpleNamespace) -> None:
    """Later authorized responses refresh the names of the same owner."""
    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()

    pro_server.control_plane.claim(organization_id, "new-org", "new-ws")
    sign_in()

    info = pro_server.store.get_store_info()
    assert info.pro_organization_name == "new-org"
    assert info.pro_workspace_name == "new-ws"
    assert dashboard_redirect() == f"{DASHBOARD}/workspaces/new-ws"


def test_a_database_restored_into_another_workspace_lends_it_no_owner(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old workspace's owner is never used; a sign-in learns the new one."""
    pro_server.control_plane.claim(uuid4(), "old-org", "old-ws")
    sign_in()

    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_ID", str(uuid4()))
    restored = another_process(pro_server, monkeypatch)

    assert server_utils.pro_config().organization_id is None
    assert restored.get_store_info().pro_organization_id is None
    with pytest.raises(IllegalOperationError):
        feature_gate_calls(pro_server)
    assert pro_server.control_plane.calls == []

    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()

    assert server_utils.pro_config().organization_id == organization_id


def test_a_conflicting_organization_is_refused_and_changes_nothing(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace never moves to another organization: the owner stays."""
    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()
    stored = stored_columns(pro_server.store)

    pro_server.control_plane.claim(uuid4(), "other", "ws")
    with pytest.raises(AuthorizationException):
        sign_in()
    another_process(pro_server, monkeypatch)
    with pytest.raises(AuthorizationException):
        sign_in()

    # An incomplete response cannot hide a different organization.
    pro_server.control_plane.claim(uuid4(), "", "ws")
    with pytest.raises(AuthorizationException):
        sign_in()

    assert stored_columns(pro_server.store) == stored
    assert server_utils.pro_config().organization_id == organization_id


def test_an_owned_process_reads_its_identity_from_memory(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unowned processes re-read the stored row; owned ones stop reading it."""
    worker = SqlZenStore(
        config=pro_server.store.config, skip_default_registrations=True
    )
    assert worker.get_pro_config().organization_id is None

    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()

    assert worker.get_pro_config().organization_id == organization_id
    reads = settings_reads(worker)
    for _ in range(5):
        assert worker.get_pro_config().organization_id == organization_id
    monkeypatch.setattr(server_utils, "zen_store", lambda: worker)
    feature_gate_calls(pro_server)
    assert reads == []


def test_static_pro_server_never_uses_a_learned_identity(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured organization takes the path it took before."""
    organization_id = uuid4()
    monkeypatch.setenv(
        "ZENML_SERVER_PRO_ORGANIZATION_ID", str(organization_id)
    )
    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_NAME", "static-ws")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("A static Pro server read its stored identity.")

    monkeypatch.setattr(ServerSettingsSchema, "get_pro_identity", fail)

    pro_server.control_plane.claim(uuid4(), "reported-org", "reported-ws")
    sign_in()
    pro_server.control_plane.workspace = None
    sign_in()
    pro_server.control_plane.workspace = {"organization_id": "not-a-uuid"}
    sign_in()

    assert stored_columns(pro_server.store) == (None, None, None, None)
    info = pro_server.store.get_store_info()
    assert info.pro_organization_id == organization_id
    assert info.metadata["organization_id"] == str(organization_id)
    assert info.dashboard_url == f"{DASHBOARD}/workspaces/static-ws"
    assert dashboard_redirect() == f"{DASHBOARD}/workspaces/static-ws"
    pro_server.control_plane.reachable = False
    assert readiness("check_control_plane=true") == 200
    entitlement, usage = feature_gate_calls(pro_server)
    assert entitlement[1].startswith(f"/organizations/{organization_id}/")
    assert usage[1]["organization_id"] == str(organization_id)


def test_pro_server_without_organization_or_opt_in_fails_at_start(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a deployment that opts in may leave out its organization."""
    monkeypatch.setenv("ZENML_SERVER_PRO_IDENTITY_FROM_CONTROL_PLANE", "")

    with pytest.raises(ValidationError) as error:
        ServerConfiguration.get_server_config()

    assert error.value.errors()[0]["loc"] == ("organization_id",)
    assert error.value.errors()[0]["type"] == "missing"


def test_only_a_control_plane_readiness_probe_of_an_unowned_server_calls_it(
    pro_server: SimpleNamespace,
) -> None:
    """Bare `/ready` stays local; the flagged probe checks until a claim."""
    control_plane = pro_server.control_plane
    check = "check_control_plane=true"
    control_plane.reachable = False

    assert readiness() == 200
    assert control_plane.calls == []

    assert readiness(check) == 503
    control_plane.reachable = True
    assert readiness(check) == 200
    assert [call for call, _ in control_plane.calls] == ["health", "health"]

    control_plane.claim(uuid4(), "org", "ws")
    sign_in()
    control_plane.calls.clear()
    control_plane.reachable = False
    assert readiness(check) == 200
    assert readiness() == 200
    assert control_plane.calls == []


def test_a_read_that_raced_the_first_sign_in_keeps_the_learned_owner(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that found no owner never evicts the one a sign-in stored."""
    store = pro_server.store
    read_stored = store._read_pro_identity
    found_no_owner = threading.Event()
    resume = threading.Event()

    def paused_read(workspace_id: UUID) -> Any:
        identity = read_stored(workspace_id)
        if threading.current_thread().name == "unowned-read":
            found_no_owner.set()
            resume.wait(timeout=30)
        return identity

    monkeypatch.setattr(store, "_read_pro_identity", paused_read)
    results: List[Any] = []
    reader = threading.Thread(
        target=lambda: results.append(store.get_pro_config()),
        name="unowned-read",
    )
    reader.start()
    assert found_no_owner.wait(timeout=30)

    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()
    resume.set()
    reader.join(timeout=30)

    assert results[0].organization_id is None
    reads = settings_reads(store)
    assert store.get_pro_config().organization_id == organization_id
    assert reads == []


def test_a_rename_back_on_another_process_reaches_every_process(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names come from the stored row, so no process shows an old one."""
    first = pro_server.store
    organization_id = uuid4()
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()
    second = another_process(pro_server, monkeypatch)
    assert second.get_store_info().pro_workspace_name == "ws"

    pro_server.control_plane.claim(organization_id, "new-org", "new-ws")
    sign_in()
    activate(first, monkeypatch)
    pro_server.control_plane.claim(organization_id, "org", "ws")
    sign_in()

    fresh = SqlZenStore(config=first.config, skip_default_registrations=True)
    for store in (first, second, fresh):
        info = store.get_store_info()
        assert (info.pro_organization_name, info.pro_workspace_name) == (
            "org",
            "ws",
        )
        activate(store, monkeypatch)
        assert dashboard_redirect() == f"{DASHBOARD}/workspaces/ws"


def test_local_credentials_are_refused_until_a_lazy_server_has_an_owner(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored local API key or token needs an owner; static servers too."""
    account = pro_server.store.create_service_account(
        ServiceAccountInternalRequest(name="legacy-sa", active=True)
    )
    api_key = pro_server.store.create_api_key(
        service_account_id=account.id,
        api_key=APIKeyRequest(name="legacy-key"),
    ).key
    assert api_key is not None
    token = JWTToken(user_id=account.id).encode()

    def accepted() -> List[bool]:
        results = []
        for credential in (api_key, token):
            try:
                auth.authenticate_credentials(access_token=credential)
            except CredentialsNotValid:
                results.append(False)
            else:
                results.append(True)
        return results

    monkeypatch.setenv("ZENML_SERVER_PRO_ORGANIZATION_ID", str(uuid4()))
    another_process(pro_server, monkeypatch)
    assert accepted() == [True, True]

    monkeypatch.setenv("ZENML_SERVER_PRO_ORGANIZATION_ID", "")
    another_process(pro_server, monkeypatch)
    assert accepted() == [False, False]

    pro_server.control_plane.claim(uuid4(), "org", "ws")
    sign_in()
    assert accepted() == [True, True]


def test_a_database_error_makes_the_control_plane_probe_unready(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flagged probe answers 503, not an unhandled error."""

    def database_gone(workspace_id: UUID) -> None:
        raise OperationalError("SELECT", {}, Exception("server has gone away"))

    monkeypatch.setattr(pro_server.store, "_read_pro_identity", database_gone)

    assert readiness("check_control_plane=true") == 503


def test_only_a_direct_2xx_health_answer_makes_an_unowned_server_ready(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redirect or a 304 from the ZenML Pro API is not healthy."""

    def health(status: int, after_redirect: Optional[int] = None) -> Any:
        def get(url: str, allow_redirects: bool = True, **kwargs: Any) -> Any:
            response = requests.Response()
            response.status_code = status
            if after_redirect is not None and allow_redirects:
                response.status_code = after_redirect
            return response

        return get

    for get, expected in [
        (health(200), 200),
        (health(204), 200),
        (health(503), 503),
        (health(304), 503),
        (health(302, after_redirect=200), 503),
    ]:
        monkeypatch.setattr(requests, "get", get)
        assert readiness("check_control_plane=true") == expected


def test_unowned_server_drops_generic_org_metadata_and_dashboard_url(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generic env vars cannot publish an old owner before a claim."""
    monkeypatch.setenv("ZENML_SERVER_DASHBOARD_URL", "https://stale.example")
    monkeypatch.setenv(
        "ZENML_SERVER_METADATA",
        json.dumps(
            {
                "account_id": str(uuid4()),
                "organization_id": str(uuid4()),
                "organization_name": "stale-org",
                "workspace_name": "stale-ws",
                "custom": "kept",
            }
        ),
    )

    info = pro_server.store.get_store_info()
    assert info.dashboard_url == ""
    assert info.metadata == {
        "workspace_id": str(pro_server.workspace_id),
        "custom": "kept",
    }


def test_learn_pro_identity_refreshes_updated_and_heals_half_written_row(
    pro_server: SimpleNamespace,
) -> None:
    """Learning or renaming bumps updated, and a half-written row heals."""
    old = datetime.utcnow() - timedelta(days=1)
    with pro_server.store.engine.begin() as connection:
        connection.execute(
            ServerSettingsSchema.__table__.update().values(
                pro_workspace_id=pro_server.workspace_id,
                pro_organization_id=None,
                updated=old,
            )
        )

    organization_id = uuid4()
    pro_server.store.learn_pro_identity(
        ServerProIdentity(
            organization_id=organization_id,
            organization_name="org-a",
            workspace_name="ws-a",
        )
    )
    after_learn = pro_server.store.get_server_settings().updated
    assert after_learn > old

    with pro_server.store.engine.begin() as connection:
        connection.execute(
            ServerSettingsSchema.__table__.update().values(updated=old)
        )
    pro_server.store.learn_pro_identity(
        ServerProIdentity(
            organization_id=organization_id,
            organization_name="org-b",
            workspace_name="ws-b",
        )
    )
    assert pro_server.store.get_server_settings().updated > old


def test_malformed_workspace_identity_logs_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ignoring an incomplete workspace payload leaves a warning in logs."""
    with caplog.at_level(logging.WARNING):
        user = ExternalUserModel.model_validate(
            {
                "id": str(uuid4()),
                "username": "tester",
                "workspace": {"organization_id": "not-a-uuid"},
            }
        )

    assert user.workspace is None
    assert "incomplete workspace identity" in caplog.text
