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
"""Tests for path-based security decisions in the ZenML server middleware."""

import asyncio
from types import SimpleNamespace
from typing import Any, List
from uuid import uuid4

import pytest
import requests
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from zenml.zen_server import middleware
from zenml.zen_server import utils as zen_server_utils
from zenml.zen_server.middleware import RestrictFileUploadsMiddleware

MULTIPART_HEADERS = {"content-type": "multipart/form-data; boundary=x"}
PRO_API_CHECK = "check_pro_api=true"


@pytest.fixture
def pro_server_without_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """A Pro server without an organization, its Pro API down, time frozen."""
    for key, value in {
        "ZENML_SERVER_PRO_API_URL": "https://api.example.com",
        "ZENML_SERVER_PRO_DASHBOARD_URL": "https://cloud.example.com",
        "ZENML_SERVER_PRO_OAUTH2_CLIENT_SECRET": "secret",
        "ZENML_SERVER_PRO_OAUTH2_AUDIENCE": "audience",
        "ZENML_SERVER_PRO_WORKSPACE_ID": str(uuid4()),
    }.items():
        monkeypatch.setenv(key, value)
    server = SimpleNamespace(
        config=SimpleNamespace(is_pro_server=True),
        store=SimpleNamespace(get_pro_organization_id=lambda: None),
        health_status=None,
        health_calls=0,
        now=0.0,
    )

    def get(url: str, allow_redirects: bool = True, **kwargs: Any) -> Any:
        assert url == "https://api.example.com/health"
        assert kwargs["timeout"]
        server.health_calls += 1
        if server.health_status is None:
            raise requests.ConnectionError("unreachable")
        response = requests.Response()
        response.status_code = server.health_status
        if server.health_status == 302 and allow_redirects:
            response.status_code = 200
        return response

    monkeypatch.setattr(zen_server_utils, "_server_config", server.config)
    monkeypatch.setattr(zen_server_utils, "_zen_store", server.store)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(middleware, "monotonic", lambda: server.now)
    monkeypatch.setattr(middleware, "pro_api_readiness", None)
    monkeypatch.setattr(middleware, "pro_api_readiness_lock", asyncio.Lock())
    return server


def _probe_ready(query: str = PRO_API_CHECK, count: int = 1) -> List[int]:
    """Send concurrent `/ready` probes through the middleware, get statuses."""

    async def not_reached(request: Request) -> None:
        raise AssertionError("`/ready` is answered by the middleware.")

    async def probe() -> int:
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/ready",
                "query_string": query.encode(),
                "headers": [],
            }
        )
        response = await middleware.health_middleware(request, not_reached)
        return int(response.status_code)

    async def burst() -> List[int]:
        return list(await asyncio.gather(*(probe() for _ in range(count))))

    return asyncio.run(burst())


def test_only_a_flagged_probe_of_a_pro_server_without_organization_calls_the_pro_api(
    pro_server_without_organization: SimpleNamespace,
) -> None:
    """Bare `/ready` and servers that need no Pro API stay ready, locally."""
    server = pro_server_without_organization
    assert _probe_ready(query="") == [200]

    server.config.is_pro_server = False
    assert _probe_ready() == [200]

    server.now += 1
    server.config.is_pro_server = True
    server.store.get_pro_organization_id = uuid4
    assert _probe_ready() == [200]
    assert server.health_calls == 0

    def database_down() -> None:
        raise RuntimeError("database down")

    server.now += 1
    server.store.get_pro_organization_id = database_down
    assert _probe_ready() == [503]
    assert server.health_calls == 0


@pytest.mark.parametrize(
    "health_status, ready_status",
    [(204, 200), (503, 503), (304, 503), (302, 503), (None, 503)],
)
def test_a_pro_server_without_organization_is_ready_on_a_direct_2xx_answer_only(
    pro_server_without_organization: SimpleNamespace,
    health_status: int,
    ready_status: int,
) -> None:
    """A redirect, a 304, an error or no answer from the Pro API is a 503."""
    pro_server_without_organization.health_status = health_status

    assert _probe_ready() == [ready_status]


def test_a_burst_of_flagged_probes_makes_one_pro_api_call_per_second(
    pro_server_without_organization: SimpleNamespace,
) -> None:
    """Probes share the last answer for a second, then check again."""
    server = pro_server_without_organization
    assert _probe_ready(count=20) == [503] * 20
    assert server.health_calls == 1

    server.health_status = 200
    server.now += 0.9
    assert _probe_ready() == [503]
    assert server.health_calls == 1

    server.now += 0.1
    assert _probe_ready() == [200]
    assert server.health_calls == 2


def _build_upload_app() -> Starlette:
    """Build a minimal app guarded by the upload-restriction middleware.

    Returns:
        A Starlette app that only allows multipart uploads on ``/allowed``.
    """

    async def upload(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("reached upload handler")

    app = Starlette(
        routes=[
            Route("/allowed", upload, methods=["POST"]),
            Route("/blocked", upload, methods=["POST"]),
        ]
    )
    app.add_middleware(
        RestrictFileUploadsMiddleware, allowed_paths={"/allowed"}
    )
    return app


def test_upload_allowed_on_allowlisted_path():
    """Multipart uploads are permitted on an allowlisted path."""
    client = TestClient(_build_upload_app())

    response = client.post("/allowed", headers=MULTIPART_HEADERS)

    assert response.status_code == 200


def test_upload_blocked_on_non_allowlisted_path():
    """Multipart uploads are rejected on a path outside the allowlist."""
    client = TestClient(_build_upload_app())

    response = client.post("/blocked", headers=MULTIPART_HEADERS)

    assert response.status_code == 403


def test_upload_block_survives_host_header_poisoning():
    """Regression test for CVE-2026-48710 / GHSA-86qp-5c8j-p5mr.

    A malformed ``Host`` header makes Starlette reconstruct ``request.url.path``
    so that it differs from the path the router actually dispatched to. Here the
    header is crafted so ``request.url.path`` reconstructs to the allowlisted
    ``/allowed`` while routing still serves ``/blocked``. The upload restriction
    must hold, because it now keys off the raw ASGI scope path rather than the
    poisonable reconstructed URL.
    """
    client = TestClient(_build_upload_app())

    response = client.post(
        "/blocked",
        headers={**MULTIPART_HEADERS, "host": "evil.example.com/allowed?x="},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "File uploads are not allowed on this endpoint."
    )
