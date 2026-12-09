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

from types import SimpleNamespace
from typing import Any, List, Optional
from uuid import uuid4

import pytest
import requests
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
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


FLAGGED = "?check_pro_api=true"


@pytest.mark.parametrize(
    "is_pro, knows_organization, query, pro_api_health, ready, pro_api_calls",
    [
        (False, False, FLAGGED, None, 200, 0),
        (True, True, FLAGGED, None, 200, 0),
        (True, False, "", None, 200, 0),
        (True, False, FLAGGED, 204, 200, 1),
        (True, False, FLAGGED, 503, 503, 1),
        (True, False, FLAGGED, 302, 503, 1),
        (True, False, FLAGGED, None, 503, 1),
    ],
)
def test_ready_needs_the_pro_api_only_to_learn_the_organization(
    monkeypatch: pytest.MonkeyPatch,
    is_pro: bool,
    knows_organization: bool,
    query: str,
    pro_api_health: Optional[int],
    ready: int,
    pro_api_calls: int,
) -> None:
    """Only a flagged probe of a Pro server without one needs a direct 2xx."""
    calls: List[str] = []

    def get(url: str, allow_redirects: bool = True, **kwargs: Any) -> Any:
        calls.append(url)
        if pro_api_health is None:
            raise requests.ConnectionError("unreachable")
        response = requests.Response()
        followed = pro_api_health == 302 and allow_redirects
        response.status_code = 200 if followed else pro_api_health
        return response

    for key in ("DASHBOARD_URL", "OAUTH2_CLIENT_SECRET", "OAUTH2_AUDIENCE"):
        monkeypatch.setenv(f"ZENML_SERVER_PRO_{key}", "unused")
    monkeypatch.setenv("ZENML_SERVER_PRO_API_URL", "https://api.example.com")
    monkeypatch.setenv("ZENML_SERVER_PRO_WORKSPACE_ID", str(uuid4()))
    organization_id = uuid4() if knows_organization else None
    store = SimpleNamespace(get_pro_organization_id=lambda: organization_id)
    config = SimpleNamespace(is_pro_server=is_pro)
    monkeypatch.setattr(zen_server_utils, "_zen_store", store)
    monkeypatch.setattr(zen_server_utils, "_server_config", config)
    monkeypatch.setattr(requests, "get", get)
    app = Starlette()
    app.add_middleware(
        BaseHTTPMiddleware, dispatch=middleware.health_middleware
    )

    assert TestClient(app).get(f"/ready{query}").status_code == ready
    assert calls == ["https://api.example.com/health"] * pro_api_calls
