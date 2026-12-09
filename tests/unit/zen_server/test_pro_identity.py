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
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

import pytest
import requests
from sqlalchemy import text

from zenml.client import Client
from zenml.exceptions import (
    AuthorizationException,
    CredentialsNotValid,
    IllegalOperationError,
)
from zenml.models import (
    APIKeyRequest,
    ServiceAccountInternalRequest,
    UserFilter,
)
from zenml.zen_server import auth, cloud_utils, zen_server_api
from zenml.zen_server import utils as zen_server_utils
from zenml.zen_server.feature_gate import zenml_cloud_feature_gate
from zenml.zen_server.jwt import JWTToken
from zenml.zen_stores.schemas import ServerSettingsSchema
from zenml.zen_stores.sql_zen_store import SqlZenStore

DASHBOARD = "https://cloud.example.com"


class StubProApi:
    """Stands in for the ZenML Pro API: sign-in, entitlement, usage."""

    def __init__(self) -> None:
        self.workspace: Optional[Dict[str, Any]] = None
        self.knows_workspace = False
        self.calls: List[Tuple[Any, ...]] = []

    def claim(self, organization_id: UUID, org: str, workspace: str) -> None:
        self.knows_workspace = True
        self.workspace = {
            "organization_id": str(organization_id),
            "organization_name": org,
            "workspace_name": workspace,
        }

    def authorize(self, url: str, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(("authorize", url, kwargs["params"]))
        if not self.knows_workspace:
            return SimpleNamespace(status_code=404, json=lambda: {})
        payload: Dict[str, Any] = {
            "user": {"id": str(uuid4()), "username": str(uuid4())}
        }
        if self.workspace is not None:
            # Like the ZenML Pro API, it answers for the requested workspace
            # unless a test sets another one.
            requested = url.removesuffix("/authorize").rsplit("/", 1)[-1]
            payload["workspace"] = {
                "workspace_id": requested,
                **self.workspace,
            }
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
        "ZENML_SERVER_PRO_ORGANIZATION_ID": "",
        "ZENML_SERVER_PRO_ORGANIZATION_NAME": "",
        "ZENML_SERVER_PRO_WORKSPACE_NAME": "",
    }.items():
        monkeypatch.setenv(key, value)

    store = clean_client.zen_store
    assert isinstance(store, SqlZenStore)
    pro_api = StubProApi()
    activate(store, monkeypatch)
    monkeypatch.setattr(zen_server_utils, "_server_config", None)
    monkeypatch.setattr(requests, "get", pro_api.authorize)
    monkeypatch.setattr(
        zenml_cloud_feature_gate, "cloud_connection", lambda: pro_api
    )
    return SimpleNamespace(
        store=store, pro_api=pro_api, workspace_id=workspace_id
    )


def sign_in() -> UUID:
    return auth.authenticate_external_user("external-token").user.id


def feature_gate_calls(pro_server: SimpleNamespace) -> List[Tuple[str, Any]]:
    """Check an entitlement and report a usage, return the calls they made."""
    pro_server.pro_api.calls.clear()
    gate = zenml_cloud_feature_gate.ZenMLCloudFeatureGateInterface()
    gate.check_entitlement("pipeline_run")
    gate.report_event("pipeline_run", resource_id=uuid4())
    return pro_server.pro_api.calls


def dashboard_redirect() -> str:
    response = asyncio.run(zen_server_api.dashboard(request=None))
    return str(response.headers["location"])


def activate(store: SqlZenStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a store the one the server uses."""
    monkeypatch.setattr(zen_server_utils, "_zen_store", store)


def another_process(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SqlZenStore:
    """A store of another process on the same database, made the active one."""
    store = SqlZenStore(
        config=pro_server.store.config, skip_default_registrations=True
    )
    activate(store, monkeypatch)
    return store


def cloud_workspace(
    workspace_id: UUID, organization_id: UUID
) -> Dict[str, Any]:
    """The workspace as the ZenML Pro API answers a status update."""
    return {
        "id": str(workspace_id),
        "name": "ws",
        "display_name": "Display ws",
        "organization": {"id": str(organization_id), "name": "org"},
    }


def start(
    monkeypatch: pytest.MonkeyPatch,
    login_status: int = 200,
    workspace: Any = None,
) -> None:
    """Send the start-up status update of a server without an organization."""

    def answer(status: int, body: Any) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    def request(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        if url == "https://api.example.com/auth/login":
            token = {"access_token": "token", "expires_in": 3600}
            return answer(login_status, token)
        assert (method, url) == (
            "PATCH",
            "https://api.example.com/workspace_status",
        )
        return answer(200, workspace)

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(cloud_utils, "_cloud_connection", None)
    cloud_utils.learn_pro_identity_from_status_update()


def local_api_key(store: SqlZenStore) -> str:
    """The API key of a new local service account in the store."""
    account = store.create_service_account(
        ServiceAccountInternalRequest(name="local-sa", active=True)
    )
    key = store.create_api_key(
        service_account_id=account.id, api_key=APIKeyRequest(name="local")
    ).key
    assert key is not None
    return key


def lose_server_settings(store: SqlZenStore) -> None:
    """Make every read of the server settings fail from now on."""
    with store.engine.begin() as connection:
        connection.execute(text("ALTER TABLE server_settings RENAME TO gone"))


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


def test_a_server_without_organization_refuses_sign_in_and_organization_scoped_work(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before a claim: no names, users refused, no organization-scoped call."""
    # Generic settings cannot publish an old organization either.
    monkeypatch.setenv("ZENML_SERVER_DASHBOARD_URL", "https://stale.example")
    stale = {
        "account_id": str(uuid4()),
        "organization_id": str(uuid4()),
        "organization_name": "stale-org",
        "workspace_name": "stale-ws",
    }
    monkeypatch.setenv(
        "ZENML_SERVER_METADATA", json.dumps({**stale, "custom": "kept"})
    )
    users_before = pro_server.store.list_users(UserFilter()).total
    info = pro_server.store.get_store_info()
    assert info.pro_workspace_id == pro_server.workspace_id
    assert info.pro_organization_id is None
    assert info.pro_organization_name is None
    assert info.pro_workspace_name is None
    assert info.metadata == {
        "workspace_id": str(pro_server.workspace_id),
        "custom": "kept",
    }
    assert info.dashboard_url == ""
    assert dashboard_redirect() == DASHBOARD

    with pytest.raises(IllegalOperationError):
        feature_gate_calls(pro_server)
    zenml_cloud_feature_gate.ZenMLCloudFeatureGateInterface().report_event(
        "pipeline_run", resource_id=uuid4()
    )
    assert pro_server.pro_api.calls == []

    with pytest.raises(AuthorizationException):
        sign_in()
    assert pro_server.pro_api.calls == [
        (
            "authorize",
            f"https://api.example.com/workspaces/{pro_server.workspace_id}"
            "/authorize",
            f"server_id={pro_server.workspace_id}",
        )
    ]
    assert pro_server.store.list_users(UserFilter()).total == users_before
    assert stored_columns(pro_server.store) == (None, None, None, None)


def test_incomplete_first_response_is_refused_and_a_retry_succeeds(
    pro_server: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """An incomplete answer creates no user; the first complete one sticks."""
    organization_id = uuid4()
    pro_server.pro_api.claim(organization_id, "org", "ws")
    users_before = pro_server.store.list_users(UserFilter()).total

    pro_server.pro_api.workspace = {
        "organization_id": str(organization_id),
        "organization_name": "org",
    }
    with caplog.at_level(logging.ERROR), pytest.raises(AuthorizationException):
        sign_in()
    assert (
        "Invalid ZenML Pro workspace identity: "
        "[(('workspace_name',), 'missing')]\n"
    ) in caplog.text
    assert pro_server.store.list_users(UserFilter()).total == users_before

    pro_server.pro_api.claim(organization_id, "org", "ws")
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


def test_a_database_restored_into_another_workspace_lends_it_no_organization(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old organization is never used; a sign-in learns the new one."""
    pro_server.pro_api.claim(uuid4(), "old-org", "old-ws")
    sign_in()

    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_ID", str(uuid4()))
    monkeypatch.setattr(zen_server_utils, "_server_config", None)
    restored = another_process(pro_server, monkeypatch)

    assert restored.get_pro_organization_id() is None
    assert restored.get_store_info().pro_organization_id is None
    with pytest.raises(IllegalOperationError):
        feature_gate_calls(pro_server)
    assert pro_server.pro_api.calls == []

    organization_id = uuid4()
    pro_server.pro_api.claim(organization_id, "org", "ws")
    sign_in()

    assert restored.get_pro_organization_id() == organization_id


def claim_another_workspace(pro_server: SimpleNamespace) -> None:
    pro_server.pro_api.claim(uuid4(), "other-org", "other-ws")
    pro_server.pro_api.workspace["workspace_id"] = str(uuid4())


def test_an_answer_for_another_workspace_or_none_is_refused_and_changes_nothing(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No user and no identity come from an answer for another workspace."""
    with pytest.raises(AuthorizationException):
        start(monkeypatch, workspace=cloud_workspace(uuid4(), uuid4()))
    assert stored_columns(pro_server.store) == (None, None, None, None)

    users_before = pro_server.store.list_users(UserFilter()).total
    claim_another_workspace(pro_server)
    with pytest.raises(AuthorizationException):
        sign_in()
    assert pro_server.store.list_users(UserFilter()).total == users_before
    assert stored_columns(pro_server.store) == (None, None, None, None)

    organization_id = uuid4()
    pro_server.pro_api.claim(organization_id, "org", "ws")
    sign_in()
    stored = stored_columns(pro_server.store)
    users_before = pro_server.store.list_users(UserFilter()).total

    claim_another_workspace(pro_server)
    with pytest.raises(AuthorizationException):
        sign_in()
    pro_server.pro_api.workspace = None
    with pytest.raises(AuthorizationException):
        sign_in()

    assert pro_server.store.list_users(UserFilter()).total == users_before
    assert stored_columns(pro_server.store) == stored
    assert pro_server.store.get_pro_organization_id() == organization_id


def test_a_changed_organization_of_the_workspace_is_stored_and_used(
    pro_server: SimpleNamespace,
) -> None:
    """The same process uses the new organization right after the sign-in."""
    pro_server.pro_api.claim(uuid4(), "org", "ws")
    sign_in()
    assert pro_server.store.get_pro_organization_id() is not None

    organization_id = uuid4()
    pro_server.pro_api.claim(organization_id, "new-org", "new-ws")
    sign_in()

    assert pro_server.store.get_pro_organization_id() == organization_id
    entitlement, usage = feature_gate_calls(pro_server)
    assert entitlement[1].startswith(f"/organizations/{organization_id}/")
    assert usage[1]["organization_id"] == str(organization_id)
    assert stored_columns(pro_server.store) == (
        pro_server.workspace_id,
        organization_id,
        "new-org",
        "new-ws",
    )


def test_a_process_keeps_its_organization_without_the_database(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process learns the organization another one stored, then keeps it."""
    worker = SqlZenStore(
        config=pro_server.store.config, skip_default_registrations=True
    )
    assert worker.get_pro_organization_id() is None

    organization_id = uuid4()
    pro_server.pro_api.claim(organization_id, "org", "ws")
    sign_in()
    assert worker.get_pro_organization_id() == organization_id

    activate(worker, monkeypatch)
    lose_server_settings(worker)
    entitlement, usage = feature_gate_calls(pro_server)
    assert entitlement[1].startswith(f"/organizations/{organization_id}/")
    assert usage[1]["organization_id"] == str(organization_id)


def test_static_pro_server_never_uses_a_learned_identity(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured organization wins, and the workspace is still checked."""
    pro_server.pro_api.claim(uuid4(), "learned-org", "learned-ws")
    sign_in()
    learned = stored_columns(pro_server.store)

    organization_id = uuid4()
    monkeypatch.setenv(
        "ZENML_SERVER_PRO_ORGANIZATION_ID", str(organization_id)
    )
    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_NAME", "static-ws")

    static = another_process(pro_server, monkeypatch)

    pro_server.pro_api.claim(uuid4(), "reported-org", "reported-ws")
    sign_in()
    claim_another_workspace(pro_server)
    with pytest.raises(AuthorizationException):
        sign_in()
    pro_server.pro_api.workspace = None
    with pytest.raises(AuthorizationException):
        sign_in()

    assert stored_columns(static) == learned
    info = static.get_store_info()
    assert info.pro_organization_id == organization_id
    assert info.metadata["organization_id"] == str(organization_id)
    assert info.dashboard_url == f"{DASHBOARD}/workspaces/static-ws"
    assert dashboard_redirect() == f"{DASHBOARD}/workspaces/static-ws"
    entitlement, usage = feature_gate_calls(pro_server)
    assert entitlement[1].startswith(f"/organizations/{organization_id}/")
    assert usage[1]["organization_id"] == str(organization_id)


def test_a_rename_back_on_another_process_reaches_every_process(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names come from the stored row, so no process shows an old one."""
    first = pro_server.store
    organization_id = uuid4()
    pro_server.pro_api.claim(organization_id, "org", "ws")
    sign_in()
    second = another_process(pro_server, monkeypatch)
    assert second.get_store_info().pro_workspace_name == "ws"

    pro_server.pro_api.claim(organization_id, "new-org", "new-ws")
    sign_in()
    assert first.get_store_info().pro_organization_name == "new-org"
    assert dashboard_redirect() == f"{DASHBOARD}/workspaces/new-ws"
    activate(first, monkeypatch)
    pro_server.pro_api.claim(organization_id, "org", "ws")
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


def test_local_credentials_are_refused_until_the_server_knows_its_organization(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored local API key or token needs an organization; static servers too."""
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

    pro_server.pro_api.claim(uuid4(), "org", "ws")
    sign_in()
    assert accepted() == [True, True]


def test_a_server_restarted_without_its_organization_learns_it_at_start(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its local API key works again without a sign-in."""
    api_key = local_api_key(pro_server.store)
    monkeypatch.setenv("ZENML_SERVER_PRO_ORGANIZATION_ID", str(uuid4()))
    another_process(pro_server, monkeypatch)
    auth.authenticate_credentials(access_token=api_key)

    monkeypatch.setenv("ZENML_SERVER_PRO_ORGANIZATION_ID", "")
    restarted = another_process(pro_server, monkeypatch)
    organization_id = uuid4()
    start(
        monkeypatch,
        workspace=cloud_workspace(pro_server.workspace_id, organization_id),
    )

    assert restarted.get_pro_organization_id() == organization_id
    assert stored_columns(restarted) == (
        pro_server.workspace_id,
        organization_id,
        "org",
        "ws",
    )
    auth.authenticate_credentials(access_token=api_key)


def test_a_server_that_learned_its_organization_refreshes_it_at_start(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename reaches it at start, without a sign-in.

    Once it knows its organization, a refusal of its credentials fails the
    start, and so does an answer that names no workspace.
    """
    organization_id = uuid4()
    workspace = cloud_workspace(pro_server.workspace_id, organization_id)
    start(monkeypatch, workspace=workspace)

    start(monkeypatch, workspace={**workspace, "name": "renamed"})

    learned = (pro_server.workspace_id, organization_id, "org", "renamed")
    assert stored_columns(pro_server.store) == learned
    with pytest.raises(cloud_utils.ProAPICredentialsRefusedError):
        start(monkeypatch, login_status=401)
    for answer in ([workspace], {**workspace, "organization": None}):
        with pytest.raises(AuthorizationException):
            start(monkeypatch, workspace=answer)
    assert stored_columns(pro_server.store) == learned


def test_an_unclaimed_server_refused_at_start_starts_without_organization(
    pro_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal of its credentials or an empty answer lets it start.

    It starts without an organization and its local credentials stay refused.
    Any other failure of the call still raises.
    """
    api_key = local_api_key(pro_server.store)
    start(monkeypatch, login_status=401)
    start(monkeypatch, workspace=None)

    assert pro_server.store.get_pro_organization_id() is None
    assert stored_columns(pro_server.store) == (None, None, None, None)
    with pytest.raises(CredentialsNotValid):
        auth.authenticate_credentials(access_token=api_key)
    with pytest.raises(RuntimeError):
        start(monkeypatch, login_status=500)
