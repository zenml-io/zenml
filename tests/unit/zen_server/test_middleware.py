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
from typing import Any, Callable, List, Optional
from uuid import UUID, uuid4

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


FLAGGED = "check_pro_api=true"


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A Pro server without an organization, its Pro API down, time frozen."""
    server = SimpleNamespace(
        config=SimpleNamespace(is_pro_server=True),
        store=SimpleNamespace(get_pro_organization_id=lambda: None),
        pro_api_health=None,
        pro_api_calls=[],
        now=0.0,
    )

    def get(url: str, allow_redirects: bool = True, **kwargs: Any) -> Any:
        server.pro_api_calls.append(url)
        if server.pro_api_health is None:
            raise requests.ConnectionError("unreachable")
        response = requests.Response()
        followed = server.pro_api_health == 302 and allow_redirects
        response.status_code = 200 if followed else server.pro_api_health
        return response

    for key in ("DASHBOARD_URL", "OAUTH2_CLIENT_SECRET", "OAUTH2_AUDIENCE"):
        monkeypatch.setenv(f"ZENML_SERVER_PRO_{key}", "unused")
    monkeypatch.setenv("ZENML_SERVER_PRO_API_URL", "https://api.example.com")
    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_ID", str(uuid4()))
    monkeypatch.setattr(zen_server_utils, "_zen_store", server.store)
    monkeypatch.setattr(zen_server_utils, "_server_config", server.config)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(middleware, "monotonic", lambda: server.now)
    monkeypatch.setattr(middleware, "pro_api_readiness", None)
    monkeypatch.setattr(middleware, "pro_api_readiness_lock", asyncio.Lock())
    return server


def _probe_ready(query: str = FLAGGED, count: int = 1) -> List[int]:
    """Send concurrent `/ready` probes through the middleware, get statuses."""

    async def not_reached(request: Request) -> None:
        raise AssertionError("`/ready` is answered by the middleware.")

    async def probe() -> int:
        scope = {"type": "http", "method": "GET", "path": "/ready"}
        request = Request({**scope, "query_string": query.encode()})
        response = await middleware.health_middleware(request, not_reached)
        return int(response.status_code)

    async def burst() -> List[int]:
        return list(await asyncio.gather(*(probe() for _ in range(count))))

    return asyncio.run(burst())


def _database_down() -> None:
    raise RuntimeError("database down")


@pytest.mark.parametrize(
    "is_pro, read_organization, query, pro_api_health, ready, pro_api_calls",
    [
        (False, lambda: None, FLAGGED, None, 200, 0),
        (True, uuid4, FLAGGED, None, 200, 0),
        (True, lambda: None, "", None, 200, 0),
        (True, _database_down, FLAGGED, 204, 503, 0),
        (True, lambda: None, FLAGGED, 204, 200, 1),
        (True, lambda: None, FLAGGED, 503, 503, 1),
        (True, lambda: None, FLAGGED, 302, 503, 1),
        (True, lambda: None, FLAGGED, None, 503, 1),
    ],
)
def test_ready_needs_the_pro_api_only_to_learn_the_organization(
    server: SimpleNamespace,
    is_pro: bool,
    read_organization: Callable[[], Optional[UUID]],
    query: str,
    pro_api_health: Optional[int],
    ready: int,
    pro_api_calls: int,
) -> None:
    """Only a flagged probe of a Pro server without one needs a direct 2xx."""
    server.config.is_pro_server = is_pro
    server.store.get_pro_organization_id = read_organization
    server.pro_api_health = pro_api_health

    assert _probe_ready(query) == [ready]
    assert server.pro_api_calls == (
        ["https://api.example.com/health"] * pro_api_calls
    )


def test_flagged_probes_share_one_pro_api_answer_for_a_second(
    server: SimpleNamespace,
) -> None:
    """A burst makes one ZenML Pro API call; the next second makes another."""
    assert _probe_ready(count=20) == [503] * 20
    assert len(server.pro_api_calls) == 1

    server.pro_api_health = 204
    server.now += 0.9
    assert _probe_ready() == [503]
    server.now += 0.1
    assert _probe_ready() == [200]
    assert len(server.pro_api_calls) == 2
