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
"""Unit tests for the Model Control Plane MCP tools, context envelope, and security."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

pytest.importorskip("mcp")

from tests.unit.zenml_mcp.replay import connected  # noqa: E402
from zenml_mcp import common, models  # noqa: E402
from zenml_mcp.call import ZenMLCall  # noqa: E402
from zenml_mcp.client import ZenMLAuth, ZenMLRestClient  # noqa: E402
from zenml_mcp.tools import TOOL_SPECS  # noqa: E402

PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
MODEL_ID = "11111111-1111-4111-8111-111111111101"
MV_STAGING_ID = "22222222-2222-4222-8222-222222222212"
MV_PROD_ID = "22222222-2222-4222-8222-222222222209"
RUN_TRAIN_ID = "33333333-3333-4333-8333-333333333301"
RUN_DEPLOY_ID = "33333333-3333-4333-8333-333333333302"
SVC_ACTIVE_ID = "44444444-4444-4444-8444-444444444401"
SVC_PREV_ID = "44444444-4444-4444-8444-444444444400"
AV_MODEL_ID = "55555555-5555-4555-8555-555555555501"
ART_ID = "66666666-6666-4666-8666-666666666601"
DEPLOYER_ID = "77777777-7777-4777-8777-777777777701"


def _page(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "items": items,
        "index": 1,
        "max_size": max(len(items), 1),
        "total_pages": 1 if items else 0,
        "total": len(items),
    }


def _spec(name: str) -> Any:
    return next(s for s in TOOL_SPECS if s.name == name)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.100.0", True),
        ("0.100.0rc1", True),
        ("0.101.2.dev0", True),
        ("1.0.0", True),
        ("v0.100.0", True),
        ("0.99.9", False),
        ("0.98.0", False),
        ("", False),
        (None, False),
        ("unknown", False),
    ],
)
def test_version_at_least(version: str | None, expected: bool) -> None:
    """Server version parsing gates 0.100.0 features accurately."""
    assert common.version_at_least(version, (0, 100, 0)) is expected


def test_app_context_never_hardcodes_cloud_and_respects_oss_and_readonly() -> (
    None
):
    """Context derives brand_url and dashboard_url from ServerInfo only."""
    client = ZenMLRestClient(
        "https://oss.internal:8237",
        ZenMLAuth(),
        http=httpx.AsyncClient(),
        cache_key="test",
    )
    oss_no_dash = common.ServerInfo(
        url="https://oss.internal:8237",
        version="0.98.0",
        is_pro=False,
        dashboard_url="https://oss.internal:8237",
        workspace=None,
        organization=None,
        explicit_dashboard_url=None,
    )
    ctx_oss = common.app_context(
        ZenMLCall(client, read_only=True),
        oss_no_dash,
        features={"model_lineage": False},
    )
    assert ctx_oss == {
        "is_pro": False,
        "server_version": "0.98.0",
        "features": {"model_lineage": False},
        "access_level": "read_only",
        "can_write": False,
        "hosted": False,
        "multi_workspace": False,
        "dashboard_url": None,
        "brand_url": None,
    }

    pro_info = common.ServerInfo(
        url="https://api.custom-pro.example",
        version="0.100.0",
        is_pro=True,
        dashboard_url="https://app.custom-pro.example",
        workspace="ml-prod",
        organization="acme",
        explicit_dashboard_url="https://app.custom-pro.example",
    )
    ctx_pro = common.app_context(
        ZenMLCall(client, read_only=False, hosted=True, multi_workspace=True),
        pro_info,
        features={"model_lineage": True},
    )
    assert ctx_pro["is_pro"] is True
    assert ctx_pro["can_write"] is True
    assert ctx_pro["access_level"] == "read_write"
    assert ctx_pro["hosted"] is True
    assert ctx_pro["multi_workspace"] is True
    assert ctx_pro["dashboard_url"] == "https://app.custom-pro.example"
    assert ctx_pro["brand_url"] == "https://app.custom-pro.example"
    assert "cloud.zenml.io" not in json.dumps(ctx_pro)


def test_deployment_config_diff_redacts_secrets_before_diffing() -> None:
    """Secrets and token patterns are masked prior to computing config diffs."""
    aws_key_old = "AK" + "IA1234567890ABCDEF"
    aws_key_new = "AK" + "IA9999999999ABCDEF"
    pem_header = "-----BEG" + "IN RSA PRIVATE KEY-----"
    pem_footer = "-----END RSA PRIVATE KEY-----"
    prev_cfg = {
        "name": "internal-hidden",
        "model_deployer_id": DEPLOYER_ID,
        "workers": 2,
        "api_token": "super-secret-old",
        "environment": {
            "LOG_LEVEL": "INFO",
            "AWS_SECRET_ACCESS_KEY": aws_key_old,
            "PRIVATE_KEY": f"{pem_header}\nabc\n{pem_footer}",
            "CUSTOM_VAR": "Bearer old_secret_jwt_value",
        },
    }
    curr_cfg = {
        "name": "internal-hidden-2",
        "model_deployer_id": DEPLOYER_ID,
        "workers": 4,
        "api_token": "super-secret-new",
        "environment": {
            "LOG_LEVEL": "DEBUG",
            "AWS_SECRET_ACCESS_KEY": aws_key_new,
            "PRIVATE_KEY": f"{pem_header}\nxyz\n{pem_footer}",
            "CUSTOM_VAR": "sk-proj-1234567890abcdefghijklmnop",
            "BATCH_SIZE": 32,
        },
    }
    diff = models._deployment_config_diff(prev_cfg, curr_cfg)
    raw = json.dumps(diff)
    for leaked in (
        "super-secret-old",
        "super-secret-new",
        aws_key_old,
        aws_key_new,
        pem_header,
        "old_secret_jwt_value",
        "sk-proj-1234567890abcdefghijklmnop",
    ):
        assert leaked not in raw
    # Hidden ZenML bookkeeping keys are excluded.
    all_keys = {r["key"] for r in diff["changed"] + diff["unchanged"]}
    assert "name" not in all_keys
    assert "model_deployer_id" not in all_keys
    changed_by_key = {r["key"]: r for r in diff["changed"]}
    assert changed_by_key["workers"] == {
        "key": "workers",
        "previous": "2",
        "current": "4",
    }
    assert changed_by_key["environment.LOG_LEVEL"] == {
        "key": "environment.LOG_LEVEL",
        "previous": "INFO",
        "current": "DEBUG",
    }
    assert changed_by_key["environment.BATCH_SIZE"] == {
        "key": "environment.BATCH_SIZE",
        "previous": None,
        "current": "32",
    }
    # Sensitive keys redact identically on both sides so no secret-equality oracle leaks.
    unchanged_keys = {r["key"] for r in diff["unchanged"]}
    assert "api_token" in unchanged_keys
    assert "environment.AWS_SECRET_ACCESS_KEY" in unchanged_keys


def _mock_zenml_handler(
    *,
    server_version: str = "0.100.0",
    is_pro: bool = True,
    dashboard_url: str | None = "https://pro.acme.example",
    route_404_transitions: bool = False,
) -> Any:
    """Build an httpx mock handler covering all Model Control Plane endpoints."""
    mv_staging = {
        "id": MV_STAGING_ID,
        "name": "v12",
        "body": {
            "project_id": PROJECT_ID,
            "number": 12,
            "stage": "staging",
            "producer_run_id": RUN_TRAIN_ID,
            "created": "2026-12-22T10:00:00",
            "updated": "2026-12-22T12:00:00",
            "model": {"id": MODEL_ID, "name": "churn_model"},
        },
        "metadata": {
            "description": "Candidate v12",
            "run_metadata": {
                "auc": 0.916,
                "f1": 0.842,
                "flag": True,
                "api_token": "secret-should-redact",
            },
        },
        "resources": {
            "tags": [{"name": "rc"}],
            "user": {
                "id": "u1",
                "name": "alex",
                "body": {"full_name": "Alex Rivera"},
            },
        },
    }
    mv_prod = {
        "id": MV_PROD_ID,
        "name": "v9",
        "body": {
            "project_id": PROJECT_ID,
            "number": 9,
            "stage": "production",
            "producer_run_id": RUN_TRAIN_ID,
            "created": "2026-12-15T10:00:00",
            "updated": "2026-12-16T10:00:00",
            "model": {"id": MODEL_ID, "name": "churn_model"},
        },
        "metadata": {
            "description": "Prod baseline",
            "run_metadata": {"auc": 0.892, "f1": 0.829, "flag": False},
        },
        "resources": {"tags": [{"name": "ga"}]},
    }
    model_obj = {
        "id": MODEL_ID,
        "name": "churn_model",
        "body": {
            "project_id": PROJECT_ID,
            "created": "2026-11-01T00:00:00",
            "updated": "2026-12-22T12:00:00",
        },
        "metadata": {
            "description": "Predicts customer churn.",
            "audience": "Retention team",
            "use_cases": "Weekly risk scoring",
            "limitations": "Needs 14d telemetry",
            "trade_offs": "Precision over recall",
            "ethics": "No PII",
            "license": "Apache-2.0",
        },
        "resources": {
            "tags": [{"name": "xgboost"}],
            "latest_version_name": "v12",
            "latest_version_id": MV_STAGING_ID,
        },
    }
    svc_active = {
        "id": SVC_ACTIVE_ID,
        "name": "churn-bentoml-live",
        "body": {
            "project_id": PROJECT_ID,
            "state": "active",
            "service_type": {"type": "model-deployment", "flavor": "bentoml"},
            "artifact_version_id": AV_MODEL_ID,
            "model_deployer_id": DEPLOYER_ID,
            "previous_service_id": SVC_PREV_ID,
            "created": "2026-12-22T11:30:00",
            "updated": "2026-12-22T11:35:00",
            "labels": {"env": "staging", "secret_label": "leak-me"},
        },
        "metadata": {
            "admin_state": "active",
            "prediction_url": "https://user:pass@serving.example/predict?X-Amz-Signature=secret&token=abc#frag",
            "health_check_url": "https://serving.example/healthz?key=secret",
            "config": {
                "workers": 4,
                "api_key": "top-secret-key",
                "environment": {
                    "LOG_LEVEL": "INFO",
                    "SECRET_KEY": "env-secret",
                },
            },
            "status": {"raw_secret": "never-expose"},
        },
        "resources": {
            "pipeline_run": {
                "id": RUN_DEPLOY_ID,
                "name": "deploy-42",
                "body": {
                    "index": 42,
                    "status": "completed",
                    "created": "2026-12-22T11:25:00",
                },
            }
        },
    }
    svc_inactive = {
        "id": SVC_PREV_ID,
        "name": "churn-bentoml-prev",
        "body": {
            "project_id": PROJECT_ID,
            "state": "inactive",
            "service_type": {"type": "model-deployment", "flavor": "bentoml"},
            "artifact_version_id": AV_MODEL_ID,
            "model_deployer_id": DEPLOYER_ID,
            "previous_service_id": None,
            "created": "2026-12-20T10:00:00",
            "updated": "2026-12-22T11:30:00",
            "labels": {"env": "staging"},
        },
        "metadata": {
            "admin_state": "inactive",
            "prediction_url": "https://serving.example/v11/predict",
            "config": {
                "workers": 2,
                "api_key": "old-secret-key",
                "environment": {"LOG_LEVEL": "WARN"},
            },
        },
        "resources": {},
    }
    av_model = {
        "id": AV_MODEL_ID,
        "name": "12",
        "body": {
            "artifact": {"id": ART_ID, "name": "churn_xgb"},
            "version": "12",
            "type": "ModelArtifact",
            "data_type": {
                "module": "xgboost.sklearn",
                "attribute": "XGBClassifier",
            },
            "uri": "s3://bucket/churn/v12/model.ubj",
            "has_custom_name": True,
            "created": "2026-12-22T10:05:00",
        },
        "resources": {
            "producer_pipeline_run_id": RUN_TRAIN_ID,
            "producer_step_run_id": "step-1",
        },
    }
    run_train = {
        "id": RUN_TRAIN_ID,
        "name": "train-118",
        "body": {
            "index": 118,
            "status": "completed",
            "created": "2026-12-22T09:55:00",
        },
        "metadata": {
            "start_time": "2026-12-22T09:55:00",
            "end_time": "2026-12-22T10:05:00",
        },
        "resources": {
            "pipeline": {"id": "p1", "name": "churn_training"},
            "code_reference": {"body": {"commit": "a91f4c2deadbeef"}},
        },
    }
    run_deploy = {
        "id": RUN_DEPLOY_ID,
        "name": "deploy-42",
        "body": {
            "index": 42,
            "status": "completed",
            "created": "2026-12-22T11:25:00",
        },
        "metadata": {
            "start_time": "2026-12-22T11:25:00",
            "end_time": "2026-12-22T11:26:30",
        },
        "resources": {
            "pipeline": {"id": "p2", "name": "churn_deploy"},
            "code_reference": {"body": {"commit": "a91f4c2deadbeef"}},
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == "/api/v1/info":
            return httpx.Response(
                200,
                json={
                    "version": server_version,
                    "deployment_type": "cloud" if is_pro else "local",
                    "dashboard_url": dashboard_url,
                },
            )
        if path == "/api/v1/current-user":
            return httpx.Response(
                200,
                json={
                    "id": "u1",
                    "name": "alex",
                    "body": {"default_project_id": PROJECT_ID},
                },
            )
        if path == f"/api/v1/projects/{PROJECT_ID}":
            return httpx.Response(
                200, json={"id": PROJECT_ID, "name": "default"}
            )
        if path == "/api/v1/models":
            return httpx.Response(200, json=_page([model_obj]))
        if path == f"/api/v1/models/{MODEL_ID}":
            return httpx.Response(200, json=model_obj)
        if path == "/api/v1/model_versions":
            stage = params.get("stage")
            if params.get("id"):
                wanted_id = params["id"]
                wanted_model = params.get("model")
                matches = [
                    v
                    for v in (mv_staging, mv_prod)
                    if v["id"] == wanted_id
                    and (
                        wanted_model is None
                        or wanted_model in {MODEL_ID, "churn_model"}
                    )
                ]
                return httpx.Response(200, json=_page(matches))
            if stage == "production":
                return httpx.Response(200, json=_page([mv_prod]))
            if stage == "staging":
                return httpx.Response(200, json=_page([mv_staging]))
            return httpx.Response(200, json=_page([mv_staging, mv_prod]))
        if path == f"/api/v1/model_versions/{MV_STAGING_ID}":
            return httpx.Response(200, json=mv_staging)
        if path == f"/api/v1/model_versions/{MV_PROD_ID}":
            return httpx.Response(200, json=mv_prod)
        if path == "/api/v1/model_version_stage_transitions":
            if route_404_transitions:
                return httpx.Response(404, json={"detail": "Not Found"})
            if params.get("replaced_model_version_id"):
                return httpx.Response(200, json=_page([]))
            return httpx.Response(
                200,
                json=_page(
                    [
                        {
                            "id": "tr-1",
                            "body": {
                                "model_id": MODEL_ID,
                                "model_version_id": MV_STAGING_ID,
                                "from_stage": None,
                                "to_stage": "staging",
                                "replaced_model_version_id": MV_PROD_ID,
                                "created": "2026-12-22T11:00:00",
                            },
                            "resources": {
                                "user": {
                                    "id": "u1",
                                    "name": "alex",
                                    "body": {"full_name": "Alex Rivera"},
                                }
                            },
                        }
                    ]
                ),
            )
        if path == "/api/v1/services":
            # Return inactive first so we prove active-first sorting works.
            return httpx.Response(200, json=_page([svc_inactive, svc_active]))
        if path == f"/api/v1/services/{SVC_ACTIVE_ID}":
            return httpx.Response(200, json=svc_active)
        if path == f"/api/v1/services/{SVC_PREV_ID}":
            return httpx.Response(200, json=svc_inactive)
        if path == "/api/v1/model_version_artifacts":
            # Real ZenML links omit `resources.producer_pipeline_run_id`!
            av_unlinked = {
                "id": av_model["id"],
                "name": av_model["name"],
                "body": av_model["body"],
            }
            return httpx.Response(
                200,
                json=_page(
                    [
                        {
                            "id": "link-1",
                            "body": {"artifact_version": av_unlinked},
                        }
                    ]
                ),
            )
        if path == "/api/v1/artifact_versions":
            return httpx.Response(200, json=_page([av_model]))
        if path == "/api/v1/artifacts":
            return httpx.Response(
                200,
                json=_page(
                    [
                        {
                            "id": ART_ID,
                            "name": "churn_xgb",
                            "body": {"type": "ModelArtifact"},
                            "metadata": {"has_custom_name": True},
                            "resources": {"latest_version_name": "12"},
                        }
                    ]
                ),
            )
        if path == f"/api/v1/artifact_versions/{AV_MODEL_ID}":
            return httpx.Response(200, json=av_model)
        if path == "/api/v1/model_version_pipeline_runs":
            return httpx.Response(
                200,
                json=_page(
                    [
                        {"id": "rl-1", "body": {"pipeline_run": run_deploy}},
                        {"id": "rl-2", "body": {"pipeline_run": run_train}},
                    ]
                ),
            )
        if path == "/api/v1/runs":
            hydrated = params.get("hydrate", "false").lower() == "true"
            if hydrated:
                return httpx.Response(200, json=_page([run_deploy, run_train]))
            return httpx.Response(
                200,
                json=_page(
                    [
                        {
                            k: v
                            for k, v in run_deploy.items()
                            if k != "metadata"
                        },
                        {
                            k: v
                            for k, v in run_train.items()
                            if k != "metadata"
                        },
                    ]
                ),
            )
        return httpx.Response(404, json={"detail": f"Unhandled {path}"})

    return handler


def test_app_only_loader_meta_and_full_pro_snapshot() -> None:
    """App-only loader uses visibility=['app'] and builds rich 0.100.0 data."""
    spec = _spec("zenml_mcp_model_control_plane_data")
    assert spec.meta == {"ui": {"visibility": ["app"]}}
    assert spec.annotations.read_only_hint is True

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        async with connected(_mock_zenml_handler()) as mcp:
            main = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data", {}
            )
            detail = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data",
                {"deployment_id": SVC_ACTIVE_ID},
            )
            return main.structured_content, detail.structured_content  # type: ignore[return-value]

    main, detail = asyncio.run(run())
    assert main["context"]["is_pro"] is True
    assert main["context"]["brand_url"] == "https://pro.acme.example"
    assert main["context"]["features"]["stage_transitions"] is True
    assert main["context"]["features"]["grouped_artifacts"] is True
    assert main["is_production"] is False
    assert main["production_version"]["name"] == "v9"

    # Numeric metrics exclude bools (`flag`) and compute delta vs production.
    metric_keys = [m["key"] for m in main["metrics"]]
    assert metric_keys == ["auc", "f1"]
    assert main["metrics"][0]["delta"] == pytest.approx(0.024)
    assert main["metadata"]["api_token"] == "***"
    assert "secret-should-redact" not in json.dumps(main)

    # Unified Version History includes deployed, stage, produced, and created.
    kinds = {row["kind"] for row in main["history"]}
    assert kinds == {"deployed", "stage", "produced", "created"}

    # Deployments sorted active-first, credentials masked in URLs and labels.
    assert [d["id"] for d in main["deployments"]] == [
        SVC_ACTIVE_ID,
        SVC_PREV_ID,
    ]
    assert "user:pass" not in (main["deployments"][0]["prediction_url"] or "")
    assert "leak-me" not in json.dumps(main["deployments"])
    assert "never-expose" not in json.dumps(main["deployments"])

    # Grouped artifacts enabled on 0.100.0.
    assert main["artifacts"]["mode"] == "grouped"
    assert main["artifacts"]["groups"][0]["name"] == "churn_xgb"

    # Deployment detail has lineage chain and redacted previous-service diff.
    dep = detail["deployment"]
    assert dep["lineage"]["producer_run"]["id"] == RUN_TRAIN_ID
    assert dep["lineage"]["artifact_version"]["id"] == AV_MODEL_ID
    assert dep["lineage"]["deploying_run"]["id"] == RUN_DEPLOY_ID
    assert dep["changes"]["previous"]["id"] == SVC_PREV_ID
    assert "top-secret-key" not in json.dumps(dep)
    assert "old-secret-key" not in json.dumps(dep)


def test_oss_legacy_server_gracefully_degrades_and_hides_lineage() -> None:
    """Servers < 0.100.0 hide lineage/history/grouped artifacts and OSS brand URLs."""
    requested_paths: list[str] = []
    base = _mock_zenml_handler(
        server_version="0.98.0", is_pro=False, dashboard_url=None
    )

    def tracking(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return base(request)

    async def run() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        async with connected(tracking, read_only=True) as mcp:
            opened = await mcp.call_tool("zenml_open_model_control_plane", {})
            main = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data", {}
            )
            transitions = await mcp.call_tool(
                "zenml_list_model_version_stage_transitions",
                {"model": "churn_model"},
            )
            return (
                opened.structured_content,  # type: ignore[arg-type]
                main.structured_content,  # type: ignore[arg-type]
                transitions.structured_content,  # type: ignore[arg-type]
            )

    opened, main, transitions = asyncio.run(run())
    assert "/api/v1/model_version_stage_transitions" not in requested_paths
    assert opened["context"]["is_pro"] is False
    assert opened["context"]["brand_url"] is None
    assert opened["context"]["dashboard_url"] is None
    assert opened["context"]["can_write"] is False
    assert opened["context"]["access_level"] == "read_only"
    assert main["context"]["features"]["model_lineage"] is False
    assert main["context"]["features"]["stage_transitions"] is False
    assert main["context"]["features"]["grouped_artifacts"] is False
    assert main["history"] == []
    assert main["artifacts"]["mode"] == "flat"
    assert transitions["supported"] is False
    assert transitions["items"] == []


def test_open_model_control_plane_returns_fallback_text_and_context() -> None:
    """Non-Apps hosts get fallback tool names while Apps hosts get context."""

    async def run() -> Any:
        async with connected(_mock_zenml_handler()) as mcp:
            return await mcp.call_tool(
                "zenml_open_model_control_plane",
                {"model": "churn_model", "version": "production"},
            )

    result = asyncio.run(run())
    text = result.content[0].text
    for tool_name in (
        "zenml_list_models",
        "zenml_list_model_versions",
        "zenml_get_model_version",
        "zenml_list_model_version_stage_transitions",
        "zenml_list_model_deployments",
        "zenml_set_model_version_stage",
    ):
        assert tool_name in text
    assert result.structured_content["context"]["brand_url"] == (
        "https://pro.acme.example"
    )
    assert result.structured_content["model"] == "churn_model"
    assert result.structured_content["version"] == "production"


def test_strict_arguments_reject_unknown_fields_on_new_tools() -> None:
    """Every new Model Control Plane tool enforces extra='forbid'."""
    for name in (
        "zenml_list_model_versions",
        "zenml_list_model_version_stage_transitions",
        "zenml_list_model_deployments",
        "zenml_mcp_model_control_plane_data",
        "zenml_open_model_control_plane",
    ):
        with pytest.raises(ValidationError):
            _spec(name).arguments.model_validate({"unknown_arg": 123})


def test_stage_transitions_404_degrades_gracefully() -> None:
    """Even if a server reports 0.100.0, a missing transitions route degrades cleanly."""

    async def run() -> dict[str, Any]:
        async with connected(
            _mock_zenml_handler(route_404_transitions=True)
        ) as mcp:
            res = await mcp.call_tool(
                "zenml_list_model_version_stage_transitions",
                {"model": "churn_model"},
            )
            return res.structured_content  # type: ignore[return-value]

    res = asyncio.run(run())
    assert res["supported"] is False
    assert res["items"] == []


def test_production_version_view_hides_diff_and_marks_is_production() -> None:
    """Viewing the production version marks is_production=True with no diff."""

    async def run() -> dict[str, Any]:
        async with connected(_mock_zenml_handler()) as mcp:
            res = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data",
                {"model": MODEL_ID, "version": "production"},
            )
            return res.structured_content  # type: ignore[return-value]

    res = asyncio.run(run())
    assert res["is_production"] is True
    assert res["metadata_diff"] is None
    assert all(m["delta"] is None for m in res["metrics"])


def test_secret_redaction_blocks_env_lists_cli_args_double_json_and_signed_urls() -> (
    None
):
    """Config allowlisting, deep metadata redaction, and URL stripping leak zero secrets."""
    double_json = json.dumps(json.dumps({"password": "double-json-secret"}))
    planted_config = {
        "workers": 4,
        "env": [
            {"name": "LOG_LEVEL", "value": "INFO"},
            {"name": "API_TOKEN", "value": "k8s-env-secret"},
            {"name": "CUSTOM_KEY", "value": "hf_1234567890abcdef1234"},
        ],
        "extra_args": ["--api-key", "cli-arg-secret"],
        "secrets": {"openai": "sk-proj-1234567890abcdefghij"},
        "PGPASSWORD": "pg-secret-password",
        "DB_PASS": "db-pass-secret",
        "passphrase": "my-passphrase-secret",
        "encryption_key": "enc-key-secret",
        "cookie": "session=cookie-secret",
        "custom_blob": double_json,
        "conn": "DefaultEndpointsProtocol=https;AccountKey=azure-acct-secret;EndpointSuffix=core.windows.net",
    }
    flat = models._flat_safe_config(planted_config)
    assert flat["workers"] == "4"
    assert flat["env.LOG_LEVEL"] == "INFO"
    assert flat["env.API_TOKEN"] == "***"
    assert flat["env.CUSTOM_KEY"] == "***"
    assert flat["extra_args"] == "[redacted]"
    dumped_cfg = json.dumps(flat)

    planted_meta = {
        "env_list": [{"name": "API_TOKEN", "value": "meta-env-secret"}],
        "tokens": ["tok-plural-secret"],
        "api_keys": ["apikey-plural-secret"],
        "cli_list": ["--api-key", "meta-cli-secret"],
        "cli_str": "serve --token meta-inline-token",
        "double_json": double_json,
        "hf": "hf_1234567890abcdef1234",
        "azure": "AccountKey=meta-azure-secret;",
        "PGPASSWORD": "meta-pg-password",
        "passphrase": "meta-passphrase",
    }
    redacted_meta = models._redact_deep(planted_meta)
    dumped_meta = json.dumps(redacted_meta)

    for leaked in (
        "k8s-env-secret",
        "hf_1234567890abcdef1234",
        "cli-arg-secret",
        "sk-proj-1234567890abcdefghij",
        "pg-secret-password",
        "db-pass-secret",
        "my-passphrase-secret",
        "enc-key-secret",
        "cookie-secret",
        "double-json-secret",
        "azure-acct-secret",
        "meta-env-secret",
        "tok-plural-secret",
        "apikey-plural-secret",
        "meta-cli-secret",
        "meta-inline-token",
        "meta-azure-secret",
        "meta-pg-password",
        "meta-passphrase",
    ):
        assert leaked not in dumped_cfg
        assert leaked not in dumped_meta

    # Signed URLs and embedded credentials are stripped completely; malformed userinfo fails closed.
    assert (
        models._safe_url(
            "https://user:pass@serving.example:8443/v1/predict?X-Amz-Signature=sig&key=k#frag"
        )
        == "https://serving.example:8443/v1/predict"
    )
    assert (
        models._safe_url(
            "https://user:ab/secret@serving.example:8443/v1/predict?X-Amz-Signature=sig"
        )
        is None
    )
    assert (
        models._safe_uri(
            "s3://user:pass@my-bucket/models/v12/model.ubj?X-Amz-Signature=sig#frag"
        )
        == "s3://my-bucket/models/v12/model.ubj"
    )


def test_version_uuid_respects_model_scope_and_expected_holder_id() -> None:
    """UUID lookup never crosses models and expected_holder_id blocks stale replacement."""
    puts: list[str] = []
    base = _mock_zenml_handler()

    def tracking(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(request.url.path)
        return base(request)

    async def run() -> tuple[Any, Any]:
        async with connected(tracking) as mcp:
            wrong_model = await mcp.call_tool(
                "zenml_set_model_version_stage",
                {
                    "model": "other_model",
                    "version": MV_STAGING_ID,
                    "stage": "production",
                    "force": True,
                },
            )
            stale_holder = await mcp.call_tool(
                "zenml_set_model_version_stage",
                {
                    "model": MODEL_ID,
                    "version": MV_STAGING_ID,
                    "stage": "production",
                    "force": True,
                    "expected_holder_id": "99999999-9999-4999-8999-999999999999",
                },
            )
            return wrong_model, stale_holder

    wrong_model, stale_holder = asyncio.run(run())
    assert wrong_model.is_error is True
    assert stale_holder.is_error is True
    assert "changed since confirmation" in stale_holder.content[0].text
    assert puts == []


def test_pro_vs_oss_run_urls_and_readonly_fallback_text() -> None:
    """Pro run links use project UUID; OSS uses project name; read-only omits stage write tool."""

    async def run_pro() -> dict[str, Any]:
        async with connected(
            _mock_zenml_handler(
                is_pro=True, dashboard_url="https://pro.acme.example"
            ),
            server_url="https://pro-api.acme.example",
        ) as mcp:
            res = await mcp.call_tool("zenml_mcp_model_control_plane_data", {})
            return res.structured_content  # type: ignore[return-value]

    async def run_oss_ro() -> tuple[dict[str, Any], str]:
        async with connected(
            _mock_zenml_handler(
                is_pro=False, dashboard_url="http://localhost:8237"
            ),
            read_only=True,
            server_url="http://localhost:8237",
        ) as mcp:
            opened = await mcp.call_tool("zenml_open_model_control_plane", {})
            data = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data", {}
            )
            return data.structured_content, opened.content[0].text  # type: ignore[return-value]

    pro_data = asyncio.run(run_pro())
    assert (
        pro_data["runs"][0]["dashboard_url"]
        == f"https://pro.acme.example/projects/{PROJECT_ID}/runs/{RUN_DEPLOY_ID}"
    )
    assert pro_data["runs"][0]["duration_seconds"] == pytest.approx(90.0)

    oss_data, ro_text = asyncio.run(run_oss_ro())
    assert (
        oss_data["runs"][0]["dashboard_url"]
        == f"http://localhost:8237/projects/default/runs/{RUN_DEPLOY_ID}"
    )
    assert "zenml_set_model_version_stage" not in ro_text


def test_archive_replacement_pairing_within_five_seconds() -> None:
    """Archive transition pairs with the promotion that replaced it within 5s."""
    transitions = [
        {
            "id": "tr-archive",
            "model_version_id": MV_PROD_ID,
            "from_stage": "production",
            "to_stage": "archived",
            "replaced_model_version_id": None,
            "created": "2026-12-22T12:00:00",
        },
        {
            "id": "tr-promote",
            "model_version_id": MV_STAGING_ID,
            "from_stage": "staging",
            "to_stage": "production",
            "replaced_model_version_id": MV_PROD_ID,
            "created": "2026-12-22T12:00:01",
        },
    ]
    paired = models._pair_archive_replacements(MV_PROD_ID, transitions)
    assert paired == {"tr-archive": MV_STAGING_ID}


def test_list_model_deployments_local_state_filter_scans_all_pages() -> None:
    """Local state filtering scans beyond page 1 and preserves pagination."""
    base = _mock_zenml_handler(server_version="0.98.0", is_pro=False)
    pages_requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/services":
            page_num = request.url.params.get("page", "1")
            pages_requested.append(page_num)
            if page_num == "1":
                items = [
                    {
                        "id": f"44444444-4444-4444-8444-44444444440{i}",
                        "name": f"inactive-{i}",
                        "body": {
                            "state": "inactive",
                            "service_type": {
                                "type": "model-deployment",
                                "flavor": "bentoml",
                            },
                            "created": f"2026-12-20T0{i}:00:00",
                        },
                        "metadata": {},
                        "resources": {},
                    }
                    for i in (1, 2)
                ]
            else:
                items = [
                    {
                        "id": SVC_ACTIVE_ID,
                        "name": "older-active",
                        "body": {
                            "state": "active",
                            "service_type": {
                                "type": "model-deployment",
                                "flavor": "bentoml",
                            },
                            "created": "2026-12-19T00:00:00",
                        },
                        "metadata": {},
                        "resources": {},
                    }
                ]
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "index": int(page_num),
                    "max_size": 2,
                    "total_pages": 2,
                    "total": 3,
                },
            )
        return base(request)

    async def run() -> dict[str, Any]:
        async with connected(handler) as mcp:
            res = await mcp.call_tool(
                "zenml_list_model_deployments",
                {"state": "active", "page": 1, "size": 2},
            )
            return res.structured_content  # type: ignore[return-value]

    out = asyncio.run(run())
    assert pages_requested == ["1", "2"]
    assert [item["id"] for item in out["items"]] == [SVC_ACTIVE_ID]
    assert out["total"] == 1
    assert out["total_pages"] == 1


def test_model_control_plane_preserves_artifact_groups_across_pages_and_ungrouped() -> (
    None
):
    """Grouped mode fetches subsequent `/artifacts` pages and supplements missing items."""
    base = _mock_zenml_handler()
    art_pages: list[str] = []
    art_a = "66666666-6666-4666-8666-666666666611"
    art_b = "66666666-6666-4666-8666-666666666612"
    art_c = "66666666-6666-4666-8666-666666666613"

    def _av_link(av_id: str, art_id: str, name: str) -> dict[str, Any]:
        return {
            "id": f"link-{av_id}",
            "body": {
                "artifact_version": {
                    "id": av_id,
                    "name": "1",
                    "body": {
                        "version": "1",
                        "type": "ModelArtifact",
                        "uri": f"s3://bucket/{name}",
                        "data_type": {"attribute": "XGBClassifier"},
                        "artifact": {"id": art_id, "name": name},
                    },
                    "metadata": {},
                    "resources": {},
                }
            },
        }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/artifacts":
            page_num = request.url.params.get("page", "1")
            art_pages.append(page_num)
            item = (
                {
                    "id": art_a,
                    "name": "artifact_a",
                    "body": {"type": "ModelArtifact"},
                    "metadata": {"has_custom_name": True},
                    "resources": {"latest_version_name": "1"},
                }
                if page_num == "1"
                else {
                    "id": art_b,
                    "name": "artifact_b",
                    "body": {"type": "ModelArtifact"},
                    "metadata": {"has_custom_name": True},
                    "resources": {"latest_version_name": "1"},
                }
            )
            return httpx.Response(
                200,
                json={
                    "items": [item],
                    "index": int(page_num),
                    "max_size": 1,
                    "total_pages": 2,
                    "total": 2,
                },
            )
        if request.url.path == "/api/v1/model_version_artifacts":
            return httpx.Response(
                200,
                json=_page(
                    [
                        _av_link(
                            "55555555-5555-4555-8555-555555555511",
                            art_a,
                            "artifact_a",
                        ),
                        _av_link(
                            "55555555-5555-4555-8555-555555555512",
                            art_b,
                            "artifact_b",
                        ),
                        _av_link(
                            "55555555-5555-4555-8555-555555555513",
                            art_c,
                            "artifact_c",
                        ),
                    ]
                ),
            )
        return base(request)

    async def run() -> dict[str, Any]:
        async with connected(handler) as mcp:
            res = await mcp.call_tool("zenml_mcp_model_control_plane_data", {})
            return res.structured_content  # type: ignore[return-value]

    out = asyncio.run(run())
    assert art_pages == ["1", "2"]
    assert out["artifacts"]["mode"] == "grouped"
    group_names = [g["name"] for g in out["artifacts"]["groups"]]
    assert group_names == ["artifact_a", "artifact_b", "artifact_c"]


def test_model_control_plane_resolves_exact_version_name_before_numeric_alias() -> (
    None
):
    """Exact version name `v4` beats a newer version whose number happens to be 4."""
    base = _mock_zenml_handler()
    mv_num4_id = "22222222-2222-4222-8222-222222222204"
    mv_named_v4_id = "22222222-2222-4222-8222-222222222202"
    mv_num4 = {
        "id": mv_num4_id,
        "name": "4",
        "body": {
            "number": 4,
            "stage": None,
            "created": "2026-12-22T10:00:00",
            "updated": "2026-12-22T10:00:00",
        },
        "metadata": {},
        "resources": {"model": {"id": MODEL_ID, "name": "churn_model"}},
    }
    mv_named_v4 = {
        "id": mv_named_v4_id,
        "name": "v4",
        "body": {
            "number": 2,
            "stage": "staging",
            "created": "2026-12-20T10:00:00",
            "updated": "2026-12-20T10:00:00",
        },
        "metadata": {},
        "resources": {"model": {"id": MODEL_ID, "name": "churn_model"}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/model_versions":
            stage = request.url.params.get("stage")
            if stage == "production":
                return httpx.Response(200, json=_page([]))
            if stage == "staging":
                return httpx.Response(200, json=_page([mv_named_v4]))
            return httpx.Response(200, json=_page([mv_num4, mv_named_v4]))
        if request.url.path == f"/api/v1/model_versions/{mv_named_v4_id}":
            return httpx.Response(200, json=mv_named_v4)
        if request.url.path == f"/api/v1/model_versions/{mv_num4_id}":
            return httpx.Response(200, json=mv_num4)
        return base(request)

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        async with connected(handler) as mcp:
            exact = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data",
                {"model": "churn_model", "version": "v4"},
            )
            numeric = await mcp.call_tool(
                "zenml_mcp_model_control_plane_data",
                {"model": "churn_model", "version": "4"},
            )
            return exact.structured_content, numeric.structured_content  # type: ignore[return-value]

    exact_data, numeric_data = asyncio.run(run())
    assert exact_data["version"]["id"] == mv_named_v4_id
    assert exact_data["version"]["name"] == "v4"
    assert exact_data["version"]["number"] == 2
    assert numeric_data["version"]["id"] == mv_num4_id
    assert numeric_data["version"]["number"] == 4
