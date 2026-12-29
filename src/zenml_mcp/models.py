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
"""The Model Control Plane: models, versions, history, deployments and stage changes."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Literal, TypeGuard
from urllib.parse import urlsplit, urlunsplit

from zenml_mcp import common
from zenml_mcp.call import Sensitive, ZenMLCall
from zenml_mcp.client import (
    ZenMLBadRequest,
    ZenMLNotFound,
    ZenMLRestClient,
    ZenMLRestError,
    ZenMLUnsupported,
    mask_credentials,
)
from zenml_mcp.common import (
    body_of,
    canonical_uuid,
    is_uuid,
    iso,
    meta_of,
    name_of,
    read_tool,
    ref_of,
    res_of,
    seconds_between,
    segment,
    utc_naive,
    version_at_least,
    write_tool,
)
from zenml_mcp.credentials import is_sensitive_key, redact
from zenml_mcp.registry import Tools

_STAGES = ("staging", "production", "archived")
_MODEL_LINEAGE_MIN_VERSION = (0, 100, 0)
_SAME_CHANGE_SECONDS = 5.0
_OVERVIEW_METRIC_LIMIT = 8
_BATCH_SIZE = 50
_STATE_FILTER_SCAN_SIZE = 100
_STATE_FILTER_MAX_PAGES = 10
_ARTIFACT_GROUP_PAGE_SIZE = 50
_ARTIFACT_GROUP_MAX_PAGES = 5
_DEPLOYMENT_HIDDEN_KEYS = frozenset(
    {
        "type",
        "name",
        "description",
        "pipeline_name",
        "pipeline_step_name",
        "model_name",
        "model_version",
        "service_name",
        "artifact_version_id",
        "model_deployer_id",
    }
)
# Only known-safe non-secret deployment config keys expose values; unknown
# top-level keys are shown as "[redacted]" so config diffs never leak secrets.
_SAFE_CONFIG_KEYS = frozenset(
    {
        "workers",
        "timeout",
        "port",
        "host",
        "region",
        "location",
        "instance_type",
        "machine_type",
        "replicas",
        "min_replicas",
        "max_replicas",
        "min_instances",
        "max_instances",
        "concurrency",
        "batch_size",
        "max_batch_size",
        "cpu",
        "memory",
        "gpu",
        "accelerator_type",
        "accelerator_count",
        "resources",
        "log_level",
        "image",
        "python_version",
        "framework",
        "protocol",
        "deployment_mode",
        "scale_to_zero",
        "autoscaling",
        "namespace",
        "service_account",
        "blocking",
        "http_port",
        "grpc_port",
        "model_uri",
        "bento",
        "endpoint_name",
        "flavor",
    }
)
_ENV_CONTAINER_KEYS = frozenset(
    {"env", "environment", "env_vars", "environment_variables"}
)
_SAFE_ENV_NAMES = frozenset(
    {
        "LOG_LEVEL",
        "BATCH_SIZE",
        "WORKERS",
        "PORT",
        "HOST",
        "PYTHONUNBUFFERED",
        "CUDA_VISIBLE_DEVICES",
        "OMP_NUM_THREADS",
        "UVICORN_WORKERS",
        "TZ",
    }
)
# Extended MCP-local sensitive key segments (does not alter write-refusal rules
# in `credentials.is_sensitive_key`).
_EXTRA_SENSITIVE_SEGMENTS = frozenset(
    {
        "secrets",
        "tokens",
        "passwords",
        "pass",
        "passphrase",
        "pgpassword",
        "cookie",
        "cookies",
        "auth",
        "bearer",
        "oauth",
        "jwt",
        "sas",
        "dsn",
    }
)
_EXTRA_SENSITIVE_PAIRS = frozenset(
    {
        ("api", "keys"),
        ("access", "keys"),
        ("private", "keys"),
        ("secret", "keys"),
        ("auth", "keys"),
        ("encryption", "key"),
        ("signing", "key"),
        ("account", "key"),
        ("connection", "string"),
        ("db", "pass"),
    }
)
# Character classes like [A]KIA avoid tripping static secret scanners on the
# regex literal itself while matching the exact same credential prefixes.
_SECRET_VALUE_RE = re.compile(
    r"(?:-----[B]EGIN [A-Z0-9 ]+ PRIVATE KEY-----"
    r"|\b(?:[A]KIA|ASIA)[0-9A-Z]{16}\b"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"
    r"|\bhf_[A-Za-z0-9]{10,}\b"
    r"|\bAIza[0-9A-Za-z_-]{20,}\b"
    r"|\bxox[baprs]-[0-9A-Za-z-]{10,}\b"
    r"|\b[e]yJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|(?i:AccountKey|SharedAccessSignature)\s*=\s*[^;\s\"']+"
    r"|://[^/\s@]+:[^@\s]+@)"
)
_CLI_SECRET_FLAG_RE = re.compile(
    r"(?i)(--?(?:api[-_]?key|access[-_]?key|private[-_]?key|secret|token|"
    r"password|passwd|pwd|auth|bearer|cookie|passphrase)(?:-[a-z0-9]+)?)"
    r"(\s*=\s*|\s+)(\"[^\"]*\"|'[^']*'|\S+)"
)
_CLI_FLAG_NAME_RE = re.compile(r"^--?([A-Za-z0-9][A-Za-z0-9_-]*)$")
_SERVICE_STATES = (
    "active",
    "inactive",
    "pending_startup",
    "pending_shutdown",
    "error",
    "scaled_to_zero",
)
ServiceStateLiteral = Literal[
    "active",
    "inactive",
    "pending_startup",
    "pending_shutdown",
    "error",
    "scaled_to_zero",
]


def _is_mcp_sensitive_key(key: Any) -> bool:
    """Check whether a key name looks like a credential for MCP display redaction.

    Extends `credentials.is_sensitive_key` with plural keys (`secrets`,
    `tokens`, `api_keys`), `PGPASSWORD`, `DB_PASS`, `passphrase`,
    `encryption_key`, `cookie`, and `auth`.

    Args:
        key: Candidate key name.

    Returns:
        True when the key should be redacted before leaving the server.
    """
    if is_sensitive_key(key):
        return True
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key))
    segments = [
        part for part in re.split(r"[^a-z0-9]+", spaced.lower()) if part
    ]
    if any(part in _EXTRA_SENSITIVE_SEGMENTS for part in segments):
        return True
    if any(
        part.endswith(("password", "passwd", "secret", "token"))
        for part in segments
    ):
        return True
    return any(
        pair in _EXTRA_SENSITIVE_PAIRS for pair in zip(segments, segments[1:])
    )


def _model_of(mv: dict[str, Any], asked: str) -> dict[str, Any]:
    """The version's model as {id, name}; the name or ID the caller gave fills gaps.

    Args:
        mv: The model version, as ZenML answered it.
        asked: The model name or ID the caller gave.

    Returns:
        The model's `id` and `name`.
    """
    model = body_of(mv).get("model")
    model = model if isinstance(model, dict) else {}
    return {
        "id": model.get("id") or (asked.strip() if is_uuid(asked) else None),
        "name": model.get("name") or asked.strip(),
    }


def _actor_of(entity: dict[str, Any]) -> dict[str, Any] | None:
    """User ref for a model version or stage transition, if visible.

    Args:
        entity: A ZenML response entity with `resources.user`.

    Returns:
        `{id, name, display_name}` or None.
    """
    user = res_of(entity).get("user")
    if not isinstance(user, dict) or user.get("permission_denied"):
        return None
    full_name = body_of(user).get("full_name")
    username = user.get("name")
    display = (
        full_name.strip()
        if isinstance(full_name, str) and full_name.strip()
        else username
    )
    if not display and not user.get("id"):
        return None
    return {
        "id": user.get("id"),
        "name": username,
        "display_name": display or username or "Unknown user",
    }


def _safe_url(value: Any) -> str | None:
    """Return an http(s) URL rebuilt with scheme, host, port and path only.

    Drops userinfo (`user:pass@`), query strings (`?X-Amz-Signature=...`,
    `?key=...`, `?token=...`), and fragments so signed URLs and embedded
    credentials can never leak.

    Args:
        value: Candidate URL value from a server response.

    Returns:
        Sanitized http(s) URL or None.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _safe_uri(value: Any) -> str | None:
    """Sanitize an artifact URI by removing userinfo, query, and fragment.

    Preserves `s3://bucket/path`, `gs://bucket/path`, `file:///path`, and
    plain local paths while stripping signed-URL query parameters and embedded
    credentials.

    Args:
        value: Raw artifact URI string.

    Returns:
        Sanitized URI string or None.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    if "://" in cleaned:
        try:
            parsed = urlsplit(cleaned)
        except ValueError:
            return _mask_secret_string(cleaned)
        if parsed.scheme:
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            try:
                port = parsed.port
            except ValueError:
                return _mask_secret_string(cleaned)
            netloc = f"{host}:{port}" if host and port is not None else host
            rebuilt = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
            return _mask_secret_string(rebuilt)
    return _mask_secret_string(cleaned)


def _mask_secret_string(text: str, *, _depth: int = 0) -> str:
    """Mask inline credential patterns, CLI secret flags, and nested JSON strings.

    Args:
        text: Raw string value from deployment config or metadata.
        _depth: Current JSON-decoding recursion depth (capped at 3).

    Returns:
        Masked string safe for returning to the MCP client or UI.
    """
    stripped = text.strip()
    if _depth < 3 and stripped and stripped[0] in {'"', "{", "["}:
        try:
            decoded = json.loads(stripped)
        except ValueError:
            decoded = None
        if isinstance(decoded, str) and decoded != text:
            redacted_inner = _mask_secret_string(decoded, _depth=_depth + 1)
            if redacted_inner != decoded:
                return json.dumps(redacted_inner)
        elif isinstance(decoded, (dict, list)):
            redacted_obj = _redact_deep(decoded, _depth=_depth + 1)
            if redacted_obj != decoded:
                return json.dumps(redacted_obj, sort_keys=True)
    if _SECRET_VALUE_RE.search(text):
        return "***"
    masked = _CLI_SECRET_FLAG_RE.sub(r"\1\2***", text)
    return mask_credentials(masked)


def _redact_list(items: list[Any], *, _depth: int = 0) -> list[Any]:
    """Redact a list, handling CLI `--flag secret` pairs and env-var entries.

    Args:
        items: Raw list from metadata or config.
        _depth: Current recursion depth.

    Returns:
        Redacted copy of the list.
    """
    out: list[Any] = []
    mask_next = False
    for item in items:
        if mask_next:
            out.append("***")
            mask_next = False
            continue
        if isinstance(item, str):
            flag_match = _CLI_FLAG_NAME_RE.match(item.strip())
            if flag_match and _is_mcp_sensitive_key(flag_match.group(1)):
                out.append(item)
                mask_next = True
                continue
            out.append(_mask_secret_string(item, _depth=_depth))
        else:
            out.append(_redact_deep(item, _depth=_depth))
    return out


def _redact_deep(value: Any, *, _depth: int = 0) -> Any:
    """Recursively mask sensitive keys, env-var records, CLI args, and secrets.

    Handles Kubernetes-style `{"name": "API_TOKEN", "value": "..."}` dicts by
    masking `"value"` whenever a sibling `"name"` or `"key"` is sensitive.

    Args:
        value: Arbitrary JSON-like payload.
        _depth: Current recursion depth.

    Returns:
        Deep copy with secrets replaced by `***`.
    """
    if isinstance(value, dict):
        sibling_name = value.get("name") or value.get("key")
        mask_value_field = isinstance(
            sibling_name, str
        ) and _is_mcp_sensitive_key(sibling_name)
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_mcp_sensitive_key(key_str) or (
                mask_value_field and key_str.lower() in {"value", "val"}
            ):
                out[key_str] = "***"
            else:
                out[key_str] = _redact_deep(v, _depth=_depth)
        return out
    if isinstance(value, list):
        return _redact_list(value, _depth=_depth)
    if isinstance(value, str):
        return _mask_secret_string(value, _depth=_depth)
    return value


def _format_config_scalar(value: Any) -> str:
    """Format a redacted config value as a readable single string.

    Args:
        value: Already-redacted value.

    Returns:
        Display string for the config diff / table.
    """
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def _flatten_env_container(key: str, raw_val: Any) -> dict[str, str]:
    """Flatten an env dict or Kubernetes env list safely.

    Only explicitly allowlisted non-secret env var names (like `LOG_LEVEL` or
    `BATCH_SIZE`) show their redacted value; all other env vars show only
    their name with `"***"` so free-form secrets never leak.

    Args:
        key: Container key name (e.g. `environment` or `env`).
        raw_val: Dict or list of `{name, value}` dicts.

    Returns:
        Mapping of `key.VAR_NAME` to safe display string.
    """
    out: dict[str, str] = {}
    if isinstance(raw_val, dict):
        for env_key, env_val in raw_val.items():
            name = str(env_key)
            full = f"{key}.{name}"
            if name.upper() in _SAFE_ENV_NAMES and not _is_mcp_sensitive_key(
                name
            ):
                out[full] = _format_config_scalar(_redact_deep(env_val))
            else:
                out[full] = "***"
    elif isinstance(raw_val, list):
        for idx, entry in enumerate(raw_val):
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                name = entry["name"]
                full = f"{key}.{name}"
                if (
                    name.upper() in _SAFE_ENV_NAMES
                    and not _is_mcp_sensitive_key(name)
                    and "value" in entry
                ):
                    out[full] = _format_config_scalar(
                        _redact_deep(entry["value"])
                    )
                else:
                    out[full] = "***"
            else:
                out[f"{key}[{idx}]"] = "***"
    else:
        out[key] = "***"
    return out


def _flat_safe_config(config: Any) -> dict[str, str]:
    """Flatten a service config into allowlisted, redacted `key -> display` pairs.

    Hides arbitrary unknown config values by default (`"[redacted]"`) so
    free-form deployment parameters (CLI args, custom secrets, connection
    strings, env lists) can never leak plaintext secrets while still showing
    safe operational keys and key presence in diffs.

    Args:
        config: Raw `metadata.config` from a ZenML service response.

    Returns:
        Ordered mapping of display keys to safe redacted string values.
    """
    if not isinstance(config, dict):
        return {}
    safe: dict[str, str] = {}
    for raw_key, raw_val in config.items():
        key = str(raw_key)
        lowered = key.lower()
        if key in _DEPLOYMENT_HIDDEN_KEYS:
            continue
        if _is_mcp_sensitive_key(key):
            safe[key] = "***"
            continue
        if lowered in _ENV_CONTAINER_KEYS:
            safe.update(_flatten_env_container(key, raw_val))
            continue
        if lowered not in _SAFE_CONFIG_KEYS:
            safe[key] = "[redacted]"
            continue
        if isinstance(raw_val, dict):
            for inner_key, inner_val in raw_val.items():
                inner = str(inner_key)
                full_key = f"{key}.{inner}"
                if _is_mcp_sensitive_key(inner):
                    safe[full_key] = "***"
                else:
                    safe[full_key] = _format_config_scalar(
                        _redact_deep(inner_val)
                    )
        else:
            safe[key] = _format_config_scalar(_redact_deep(raw_val))
    return safe


def _deployment_config_diff(
    previous_config: Any, current_config: Any
) -> dict[str, list[dict[str, Any]]]:
    """Compute a redacted key-by-key diff between two deployment configs.

    Both configs are allowlisted and redacted before comparison so no secret
    material or secret-equality oracle is ever exposed.

    Args:
        previous_config: Previous service's raw config dictionary.
        current_config: Current service's raw config dictionary.

    Returns:
        Dictionary with `changed` and `unchanged` row lists.
    """
    before = _flat_safe_config(previous_config)
    after = _flat_safe_config(current_config)
    keys: list[str] = list(dict.fromkeys([*after.keys(), *before.keys()]))
    changed: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    for key in keys:
        prev_val = before.get(key)
        curr_val = after.get(key)
        row = {"key": key, "previous": prev_val, "current": curr_val}
        if prev_val != curr_val:
            changed.append(row)
        else:
            unchanged.append(row)
    return {"changed": changed, "unchanged": unchanged}


def _data_type_label(data_type: Any) -> str | None:
    """Short class name of an artifact's `data_type` source.

    Args:
        data_type: Either a string or a `{module, attribute}` dict.

    Returns:
        Short class name or None.
    """
    if isinstance(data_type, dict):
        attr = data_type.get("attribute")
        mod = data_type.get("module")
        if isinstance(attr, str) and attr:
            return attr
        if isinstance(mod, str) and mod:
            return mod.rsplit(".", 1)[-1]
        return None
    if isinstance(data_type, str) and data_type:
        return data_type.rsplit(".", 1)[-1]
    return None


def _is_number(value: Any) -> TypeGuard[int | float]:
    """Whether `value` is a real JSON number (excluding bools).

    Args:
        value: Candidate metadata value.

    Returns:
        True for int/float (not bool), else False.
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _numeric_metric_deltas(
    run_metadata: dict[str, Any],
    production_metadata: dict[str, Any] | None,
    *,
    is_production: bool,
) -> list[dict[str, Any]]:
    """Top-level numeric metrics with deltas against the production version.

    Args:
        run_metadata: Redacted `run_metadata` of the selected version.
        production_metadata: Redacted `run_metadata` of the production version.
        is_production: Whether the selected version is already in production.

    Returns:
        Up to `_OVERVIEW_METRIC_LIMIT` metric summary dictionaries.
    """
    prod = (
        production_metadata
        if not is_production and isinstance(production_metadata, dict)
        else {}
    )
    rows: list[dict[str, Any]] = []
    for key, value in run_metadata.items():
        if not _is_number(value):
            continue
        prod_val = prod.get(key)
        if _is_number(prod_val):
            delta: float | None = round(float(value) - float(prod_val), 6)
            prod_num: int | float | None = prod_val
        else:
            delta = None
            prod_num = None
        rows.append(
            {
                "key": key,
                "value": value,
                "production_value": prod_num,
                "delta": delta,
            }
        )
        if len(rows) >= _OVERVIEW_METRIC_LIMIT:
            break
    return rows


def _metadata_diff(
    current_meta: dict[str, Any],
    production_meta: dict[str, Any] | None,
    *,
    production_name: str | None,
    is_production: bool,
) -> dict[str, Any] | None:
    """Compare redacted metadata keys against the production version.

    Args:
        current_meta: Redacted `run_metadata` of the selected version.
        production_meta: Redacted `run_metadata` of the production version.
        production_name: Name of the production version.
        is_production: Whether the selected version is already production.

    Returns:
        Comparison payload, or None when viewing production or none exists.
    """
    if is_production or production_meta is None:
        return None
    keys = list(dict.fromkeys([*current_meta.keys(), *production_meta.keys()]))
    rows: list[dict[str, Any]] = []
    changed_count = 0
    for key in keys:
        in_curr = key in current_meta
        in_prod = key in production_meta
        curr_val = current_meta.get(key)
        prod_val = production_meta.get(key)
        if in_curr and not in_prod:
            status = "added"
            changed_count += 1
        elif in_prod and not in_curr:
            status = "removed"
            changed_count += 1
        elif curr_val != prod_val:
            status = "changed"
            changed_count += 1
        else:
            status = "unchanged"
        delta = (
            round(float(curr_val) - float(prod_val), 6)
            if in_curr
            and in_prod
            and _is_number(curr_val)
            and _is_number(prod_val)
            else None
        )
        rows.append(
            {
                "key": key,
                "status": status,
                "current": curr_val if in_curr else None,
                "production": prod_val if in_prod else None,
                "delta": delta,
            }
        )
    return {
        "production_name": production_name,
        "changed_count": changed_count,
        "total_count": len(rows),
        "rows": rows,
    }


def _active_deployments_first(
    services: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Order active deployments ahead of inactive/other states.

    Args:
        services: Deployment summaries in server order.

    Returns:
        Reordered list preserving relative order inside each group.
    """
    return [
        *[s for s in services if s.get("state") == "active"],
        *[s for s in services if s.get("state") != "active"],
    ]


def _deployer_id_of(svc: dict[str, Any]) -> str | None:
    """Resolve the model deployer component ID from body or legacy config.

    Args:
        svc: Raw ZenML service response.

    Returns:
        Model deployer UUID string or None.
    """
    body = body_of(svc)
    deployer_id = body.get("model_deployer_id")
    if isinstance(deployer_id, str) and deployer_id:
        return deployer_id
    config = meta_of(svc).get("config")
    if isinstance(config, dict):
        fallback = config.get("model_deployer_id")
        if isinstance(fallback, str) and fallback:
            return fallback
    return None


async def _run_url_project(
    client: ZenMLRestClient,
    project_id: str,
    *,
    is_pro: bool,
    has_dashboard: bool,
) -> str:
    """Resolve the project path segment for run URLs (UUID on Pro, name on OSS).

    Matches `zenml_mcp.runs.run_url`.

    Args:
        client: Caller's REST client.
        project_id: Project UUID.
        is_pro: Whether connected server is ZenML Pro.
        has_dashboard: Whether a dashboard URL is present.

    Returns:
        Project UUID on Pro (or when no dashboard exists), else project name.
    """
    if is_pro or not has_dashboard:
        return project_id
    return await common.project_name(client, project_id)


def _run_dashboard_url(
    base_url: str | None,
    project_segment: str | None,
    run_id: str | None,
) -> str | None:
    """Build a pipeline run dashboard link when the server exposes a dashboard.

    Args:
        base_url: Validated dashboard origin, or None.
        project_segment: Project ID (Pro) or project name (OSS).
        run_id: Pipeline run ID.

    Returns:
        Full dashboard URL or None.
    """
    if not base_url or not project_segment or not run_id:
        return None
    return (
        f"{base_url}/projects/{segment(project_segment)}"
        f"/runs/{segment(run_id)}"
    )


def _deployment_dashboard_url(
    base_url: str | None,
    project_id: str | None,
    service_id: str | None,
    *,
    is_pro: bool,
) -> str | None:
    """Build a Pro model deployment dashboard link, or None on OSS.

    Args:
        base_url: Validated dashboard origin, or None.
        project_id: Project ID.
        service_id: Service ID.
        is_pro: Whether the server is ZenML Pro.

    Returns:
        Full dashboard URL or None.
    """
    if not is_pro or not base_url or not project_id or not service_id:
        return None
    return (
        f"{base_url}/projects/{segment(project_id)}"
        f"/model-deployments/{segment(service_id)}"
    )


def _model_version_dashboard_url(
    base_url: str | None,
    project_id: str | None,
    version_id: str | None,
    *,
    is_pro: bool,
) -> str | None:
    """Build a Pro model version dashboard link, or None on OSS.

    Args:
        base_url: Validated dashboard origin, or None.
        project_id: Project ID.
        version_id: Model version ID.
        is_pro: Whether the server is ZenML Pro.

    Returns:
        Full dashboard URL or None.
    """
    if not is_pro or not base_url or not project_id or not version_id:
        return None
    return (
        f"{base_url}/projects/{segment(project_id)}"
        f"/model-versions/{segment(version_id)}"
    )


def _service_summary(
    svc: dict[str, Any],
    *,
    dashboard_url: str | None,
    project_id: str | None,
    run_project_segment: str | None,
    is_pro: bool,
) -> dict[str, Any]:
    """Extract safe Model Deployment fields from a ZenML service response.

    Never exposes raw `config`, `endpoint`, `status`, or `service_source`.

    Args:
        svc: Raw service response dict.
        dashboard_url: Validated dashboard origin or None.
        project_id: Project UUID for Pro links.
        run_project_segment: Project UUID (Pro) or name (OSS) for run links.
        is_pro: Whether the connected server is ZenML Pro.

    Returns:
        Safe deployment summary dictionary.
    """
    body = body_of(svc)
    meta = meta_of(svc)
    resources = res_of(svc)
    service_type = body.get("service_type")
    service_type = service_type if isinstance(service_type, dict) else {}
    run_raw = resources.get("pipeline_run")
    run_ref: dict[str, Any] | None = None
    if isinstance(run_raw, dict):
        if run_raw.get("permission_denied"):
            run_ref = {"permission_denied": True}
        elif run_raw.get("id"):
            run_body = body_of(run_raw)
            run_ref = {
                "id": run_raw.get("id"),
                "name": run_raw.get("name"),
                "index": run_body.get("index"),
                "status": run_body.get("status"),
                "created": iso(run_body.get("created")),
                "dashboard_url": _run_dashboard_url(
                    dashboard_url, run_project_segment, run_raw.get("id")
                ),
            }
    raw_labels = body.get("labels")
    safe_labels = (
        {
            str(k): "***"
            if _is_mcp_sensitive_key(k)
            else _mask_secret_string(str(v))
            for k, v in raw_labels.items()
        }
        if isinstance(raw_labels, dict)
        else {}
    )
    svc_id = svc.get("id")
    healthcheck = meta.get("health_check_url") or meta.get("healthcheck_url")
    return {
        "id": svc_id,
        "name": svc.get("name"),
        "state": body.get("state"),
        "admin_state": meta.get("admin_state"),
        "service_type": service_type.get("type"),
        "flavor": service_type.get("flavor"),
        "service_name": service_type.get("name"),
        "prediction_url": _safe_url(meta.get("prediction_url")),
        "healthcheck_url": _safe_url(healthcheck),
        "artifact_version_id": body.get("artifact_version_id"),
        "model_deployer_id": _deployer_id_of(svc),
        "previous_service_id": body.get("previous_service_id"),
        "pipeline_run": run_ref,
        "created": iso(body.get("created")),
        "updated": iso(body.get("updated")),
        "labels": safe_labels,
        "dashboard_url": _deployment_dashboard_url(
            dashboard_url, project_id, svc_id, is_pro=is_pro
        ),
    }


def _transition_item(entry: dict[str, Any]) -> dict[str, Any]:
    """Shape a raw stage transition response entry.

    Args:
        entry: Raw ZenML `ModelVersionStageTransitionResponse`.

    Returns:
        Compact transition dictionary.
    """
    body = body_of(entry)
    return {
        "id": entry.get("id"),
        "model_id": body.get("model_id"),
        "model_version_id": body.get("model_version_id"),
        "from_stage": body.get("from_stage"),
        "to_stage": body.get("to_stage"),
        "replaced_model_version_id": body.get("replaced_model_version_id"),
        "actor": _actor_of(entry),
        "created": iso(body.get("created")),
    }


def _parse_ts_seconds(value: str | None) -> float:
    """Convert an ISO timestamp to epoch-like naive seconds for sorting.

    Args:
        value: ISO-8601 timestamp string or None.

    Returns:
        Float seconds for chronological comparisons, or 0.0 if missing/invalid.
    """
    if not value:
        return 0.0
    try:
        return utc_naive(value).timestamp()
    except ValueError:
        return 0.0


def _pair_archive_replacements(
    version_id: str, transitions: list[dict[str, Any]]
) -> dict[str, str]:
    """Pair each archive of `version_id` with the promotion that caused it.

    Matches `model-version-history.ts`: an archive and the promotion that
    replaced it are recorded within 5 seconds in the same transaction.

    Args:
        version_id: Selected model version UUID.
        transitions: Combined transitions for this version and those replacing it.

    Returns:
        Mapping of archive transition ID to the replacing model version ID.
    """
    promotions = [
        t
        for t in transitions
        if t.get("model_version_id") != version_id
        and t.get("replaced_model_version_id") == version_id
    ]
    used: set[str] = set()
    replaced_by: dict[str, str] = {}
    for own in transitions:
        if (
            own.get("model_version_id") != version_id
            or own.get("to_stage") != "archived"
        ):
            continue
        own_ts = _parse_ts_seconds(own.get("created"))
        candidates = [
            p
            for p in promotions
            if p.get("to_stage") == own.get("from_stage")
            and str(p.get("id")) not in used
            and abs(_parse_ts_seconds(p.get("created")) - own_ts)
            <= _SAME_CHANGE_SECONDS
        ]
        if not candidates:
            continue
        candidates.sort(
            key=lambda p: abs(_parse_ts_seconds(p.get("created")) - own_ts)
        )
        nearest = candidates[0]
        if nearest.get("id") and nearest.get("model_version_id"):
            used.add(str(nearest["id"]))
            replaced_by[str(own["id"])] = str(nearest["model_version_id"])
    return replaced_by


def _run_summary(
    run: dict[str, Any],
    *,
    dashboard_url: str | None,
    run_project_segment: str | None,
) -> dict[str, Any]:
    """Compact pipeline run summary for Runs tab, History, and Lineage.

    Args:
        run: Raw ZenML pipeline run response.
        dashboard_url: Validated dashboard origin or None.
        run_project_segment: Project ID (Pro) or name (OSS) for run links.

    Returns:
        Run summary dictionary.
    """
    body = body_of(run)
    meta = meta_of(run)
    res = res_of(run)
    start = iso(meta.get("start_time")) or iso(body.get("start_time"))
    end = iso(meta.get("end_time")) or iso(body.get("end_time"))
    duration = seconds_between(start, end)
    code_ref = res.get("code_reference")
    commit = (
        body_of(code_ref).get("commit")
        if isinstance(code_ref, dict)
        else body.get("commit")
    )
    run_id = run.get("id")
    return {
        "id": run_id,
        "name": run.get("name"),
        "index": body.get("index"),
        "status": body.get("status"),
        "pipeline": ref_of(res.get("pipeline")),
        "created": iso(body.get("created")),
        "start_time": start,
        "end_time": end,
        "duration_seconds": duration,
        "commit": str(commit)[:7]
        if isinstance(commit, str) and commit
        else None,
        "dashboard_url": _run_dashboard_url(
            dashboard_url, run_project_segment, run_id
        ),
    }


def _artifact_version_summary(av: dict[str, Any]) -> dict[str, Any]:
    """Extract safe artifact version fields for Artifacts tab and Lineage.

    Args:
        av: Raw ZenML artifact version response.

    Returns:
        Artifact version summary dictionary.
    """
    body = body_of(av)
    res = res_of(av)
    artifact = body.get("artifact")
    artifact_dict = artifact if isinstance(artifact, dict) else {}
    return {
        "id": av.get("id"),
        "artifact_id": artifact_dict.get("id"),
        "artifact": artifact_dict.get("name") or av.get("name"),
        "version": str(body.get("version"))
        if body.get("version") is not None
        else None,
        "type": body.get("type"),
        "data_type": _data_type_label(body.get("data_type")),
        "uri": _safe_uri(body.get("uri")),
        "has_custom_name": body.get("has_custom_name"),
        "created": iso(body.get("created")),
        "producer_step_run_id": res.get("producer_step_run_id"),
        "producer_run_id": res.get("producer_pipeline_run_id"),
    }


def _build_version_history(
    *,
    version_id: str,
    version_created: str | None,
    producer_run_id: str | None,
    deployments: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
    artifacts_by_id: dict[str, dict[str, Any]],
    runs_by_id: dict[str, dict[str, Any]],
    version_names: dict[str, str],
) -> list[dict[str, Any]]:
    """Build the unified Version History timeline, newest first.

    Follows `model-version-history.ts`: deployments, own stage transitions
    (paired with replacing promotions within 5s), artifact production rows for
    artifacts served by deployments, and the version-creation run.

    Args:
        version_id: Selected model version UUID.
        version_created: ISO timestamp when the version was created.
        producer_run_id: Pipeline run ID that created the model version.
        deployments: Deployments linked to this version.
        transitions: Stage transitions involving this version.
        artifacts_by_id: Map of artifact version ID to summary.
        runs_by_id: Map of pipeline run ID to summary.
        version_names: Map of model version ID to version name.

    Returns:
        Ordered list of timeline event dicts.
    """
    replaced_by = _pair_archive_replacements(version_id, transitions)
    served_artifact_ids = {
        str(d["artifact_version_id"])
        for d in deployments
        if d.get("artifact_version_id")
    }
    produced_rows: list[dict[str, Any]] = []
    for av_id in served_artifact_ids:
        av = artifacts_by_id.get(av_id)
        if not av or not av.get("producer_run_id"):
            continue
        run = runs_by_id.get(str(av["producer_run_id"]))
        produced_rows.append(
            {
                "kind": "produced",
                "key": f"produced-{av_id}",
                "time": run.get("created") if run else None,
                "artifact": {
                    "id": av.get("id"),
                    "name": av.get("artifact"),
                    "version": av.get("version"),
                    "type": av.get("type"),
                },
                "run": run,
            }
        )

    timed: list[dict[str, Any]] = []
    for dep in deployments:
        run_ref = dep.get("pipeline_run")
        run_id = (
            run_ref.get("id")
            if isinstance(run_ref, dict)
            and not run_ref.get("permission_denied")
            else None
        )
        timed.append(
            {
                "kind": "deployed",
                "key": f"deployed-{dep.get('id')}",
                "time": dep.get("created"),
                "deployment": {
                    "id": dep.get("id"),
                    "name": dep.get("name"),
                    "state": dep.get("state"),
                    "flavor": dep.get("flavor"),
                    "dashboard_url": dep.get("dashboard_url"),
                },
                "run": runs_by_id.get(str(run_id)) if run_id else run_ref,
            }
        )
    for tr in transitions:
        if tr.get("model_version_id") != version_id:
            continue
        if not (tr.get("to_stage") or tr.get("from_stage")):
            continue
        replaced_id = tr.get("replaced_model_version_id")
        replaced_by_id = replaced_by.get(str(tr.get("id")))
        timed.append(
            {
                "kind": "stage",
                "key": f"stage-{tr.get('id')}",
                "time": tr.get("created"),
                "from_stage": tr.get("from_stage"),
                "to_stage": tr.get("to_stage"),
                "actor": tr.get("actor"),
                "replaced_version": (
                    {
                        "id": replaced_id,
                        "name": version_names.get(str(replaced_id)),
                    }
                    if replaced_id
                    else None
                ),
                "replaced_by_version": (
                    {
                        "id": replaced_by_id,
                        "name": version_names.get(str(replaced_by_id)),
                    }
                    if replaced_by_id
                    else None
                ),
            }
        )
    for prod_row in produced_rows:
        if prod_row["time"] is not None:
            timed.append(prod_row)

    timed.sort(
        key=lambda row: _parse_ts_seconds(row.get("time")), reverse=True
    )

    first_use: dict[str, str] = {}
    for row in timed:
        if row["kind"] == "deployed":
            dep_id = row["deployment"]["id"]
            dep_obj = next(
                (d for d in deployments if d.get("id") == dep_id), None
            )
            if dep_obj and dep_obj.get("artifact_version_id"):
                first_use[str(dep_obj["artifact_version_id"])] = row["key"]

    untimed = [row for row in produced_rows if row["time"] is None]
    rows: list[dict[str, Any]] = []
    for row in timed:
        rows.append(row)
        for p in untimed:
            if first_use.get(str(p["artifact"]["id"])) == row["key"]:
                rows.append(p)

    if producer_run_id:
        rows.append(
            {
                "kind": "created",
                "key": "created",
                "time": version_created,
                "run_id": producer_run_id,
                "run": runs_by_id.get(str(producer_run_id)),
            }
        )
    return rows


async def _find_model_version(
    client: ZenMLRestClient,
    model: str,
    version: str | None,
    project: str | None,
) -> dict[str, Any]:
    """A hydrated model version scoped strictly to `model` and `project`.

    `version` is a UUID, a number ("4" or "v4"), a version name, or a stage:
    latest (the default: the newest version), staging, production or archived.
    A UUID lookup is always scoped to `model` and `project` so a version ID
    from another model or project can never be returned or mutated.

    Args:
        client: The caller's ZenML client.
        model: A model name or ID.
        version: A version UUID, number, name or stage; None means latest.
        project: A project name or ID; None means the caller's default.

    Returns:
        The hydrated model version.

    Raises:
        ZenMLNotFound: If the model, or the version asked for, doesn't exist.
    """
    wanted = (version or "latest").strip()
    lowered = wanted.lower()
    base: dict[str, Any] = {
        "project": await common.project(client, project),
        "model": model.strip(),
        "hydrate": True,
        "sort_by": "desc:number",
        "size": 1,
    }
    attempts: list[dict[str, Any]] = []
    if is_uuid(wanted):
        attempts.append({"id": wanted})
    elif lowered == "latest":
        attempts.append({})
    elif lowered in _STAGES:
        attempts.append({"stage": lowered})
    elif wanted.isdigit():
        attempts.append({"number": int(wanted)})
    else:
        attempts.append({"name": f"equals:{wanted}"})
        if re.fullmatch(r"[vV]\d+", wanted):
            attempts.append({"number": int(wanted[1:])})
    for extra in attempts:
        page = await client.get(
            "/model_versions",
            params={**base, **extra},
            what="Finding the model version",
        )
        items = page.get("items") or []
        if items:
            return items[0]
    no_model = (
        f"No model named {model!r} in this project. "
        "Check the name or id, for example with a list tool."
    )
    try:
        await common.by_name_or_id(
            client,
            "/models",
            model.strip(),
            noun="model",
            missing=no_model,
            project=base["project"],
        )
    except ZenMLNotFound:
        raise ZenMLNotFound(no_model) from None
    if lowered == "latest":
        raise ZenMLNotFound(f"Model {model!r} has no versions yet.")
    if lowered in _STAGES:
        raise ZenMLNotFound(f"No version of model {model!r} is in {lowered}.")
    raise ZenMLNotFound(f"Model {model!r} has no version {wanted!r}.")


async def _dashboard_url(
    client: ZenMLRestClient, mv: dict[str, Any]
) -> str | None:
    """ZenML Pro's page for a model version; the OSS dashboard has none.

    Args:
        client: The caller's ZenML client.
        mv: The model version.

    Returns:
        The page's URL on ZenML Pro, or None on open source.
    """
    info = await common.server_info(client)
    if not info.is_pro:
        return None
    project_id = body_of(mv).get("project_id")
    return f"{info.dashboard_url}/projects/{project_id}/model-versions/{mv.get('id')}"


async def _fetch_by_ids(
    client: ZenMLRestClient,
    route: str,
    ids: list[str],
    *,
    project_id: str,
    what: str,
    hydrate: bool = False,
) -> list[dict[str, Any]]:
    """Fetch entities by a deduplicated list of IDs in batches of `_BATCH_SIZE`.

    Swallows server/RBAC failures per batch so optional lineage lookups degrade
    gracefully instead of blocking the entire Model Control Plane view.

    Args:
        client: Caller's REST client.
        route: Collection route (for example `/runs` or `/artifact_versions`).
        ids: Entity UUID strings.
        project_id: Project scope.
        what: Request label for errors.
        hydrate: Whether to hydrate the response items.

    Returns:
        List of matching entities across all batches.
    """
    unique = sorted({i for i in ids if i})
    if not unique:
        return []
    chunks = [
        unique[i : i + _BATCH_SIZE] for i in range(0, len(unique), _BATCH_SIZE)
    ]

    async def _one(batch: list[str]) -> list[dict[str, Any]]:
        try:
            page = await client.get(
                route,
                params={
                    "project": project_id,
                    "id": f"oneof:{json.dumps(batch, separators=(',', ':'))}",
                    "size": len(batch),
                    "hydrate": hydrate,
                },
                what=what,
            )
        except ZenMLRestError:
            return []
        items = page.get("items")
        return items if isinstance(items, list) else []

    batches = await common.gather(*(_one(chunk) for chunk in chunks))
    return [item for batch in batches for item in batch]


async def _load_deployment_detail(
    call: ZenMLCall,
    *,
    deployment_id: str,
    project: str | None,
) -> dict[str, Any]:
    """Load one deployment's detail, lineage chain, and previous-service diff.

    Args:
        call: Active MCP call.
        deployment_id: Target service UUID.
        project: Optional project name or ID.

    Returns:
        Payload with `context` and `deployment`.
    """
    client = call.client
    info, project_id, svc = await common.gather(
        common.server_info(client),
        common.project(client, project),
        client.get(
            f"/services/{segment(deployment_id)}",
            params={"hydrate": True},
            what="Reading model deployment",
        ),
    )
    has_lineage = version_at_least(info.version, _MODEL_LINEAGE_MIN_VERSION)
    features = {
        "model_lineage": has_lineage,
        "stage_transitions": has_lineage,
        "grouped_artifacts": has_lineage,
        "deployment_lineage": has_lineage,
        "deployment_config_diff": has_lineage,
    }
    ctx = common.app_context(call, info, features=features)
    dash = ctx["dashboard_url"]
    svc_project_id = str(body_of(svc).get("project_id") or project_id)
    run_proj_seg = await _run_url_project(
        client,
        svc_project_id,
        is_pro=info.is_pro,
        has_dashboard=bool(dash),
    )
    summary = _service_summary(
        svc,
        dashboard_url=dash,
        project_id=svc_project_id,
        run_project_segment=run_proj_seg,
        is_pro=info.is_pro,
    )
    raw_config = meta_of(svc).get("config")
    safe_config = [
        {"key": k, "value": v}
        for k, v in _flat_safe_config(raw_config).items()
    ]

    lineage: dict[str, Any] | None = None
    changes: dict[str, Any] | None = None
    if has_lineage:
        artifact_version_id = summary.get("artifact_version_id")
        previous_service_id = summary.get("previous_service_id")

        async def _get_av() -> dict[str, Any] | None:
            if not artifact_version_id:
                return None
            try:
                return await client.get(
                    f"/artifact_versions/{segment(artifact_version_id)}",
                    params={"hydrate": False},
                    what="Reading deployed artifact version",
                )
            except ZenMLRestError:
                return None

        async def _get_prev() -> dict[str, Any] | None:
            if not previous_service_id:
                return None
            try:
                return await client.get(
                    f"/services/{segment(previous_service_id)}",
                    params={"hydrate": True},
                    what="Reading previous deployment",
                )
            except ZenMLRestError:
                return None

        av_raw, prev_raw = await common.gather(_get_av(), _get_prev())
        av_summary = _artifact_version_summary(av_raw) if av_raw else None
        deploying_ref = summary.get("pipeline_run")
        deploying_id = (
            deploying_ref.get("id")
            if isinstance(deploying_ref, dict)
            and not deploying_ref.get("permission_denied")
            else None
        )
        producer_run_id = (
            av_summary.get("producer_run_id") if av_summary else None
        )
        run_ids = [str(rid) for rid in (producer_run_id, deploying_id) if rid]
        runs = await _fetch_by_ids(
            client,
            "/runs",
            run_ids,
            project_id=svc_project_id,
            what="Reading deployment lineage runs",
            hydrate=True,
        )
        runs_by_id = {
            str(r["id"]): _run_summary(
                r, dashboard_url=dash, run_project_segment=run_proj_seg
            )
            for r in runs
            if r.get("id")
        }
        lineage = {
            "producer_run": (
                runs_by_id.get(str(producer_run_id))
                if producer_run_id
                else None
            ),
            "artifact_version": av_summary,
            "deploying_run": (
                runs_by_id.get(str(deploying_id))
                if deploying_id
                else deploying_ref
            ),
            "service": {
                "id": summary["id"],
                "name": summary["name"],
                "state": summary["state"],
                "flavor": summary["flavor"],
            },
        }
        if prev_raw is not None:
            prev_body = body_of(prev_raw)
            diff = _deployment_config_diff(
                meta_of(prev_raw).get("config"), raw_config
            )
            changes = {
                "previous": {
                    "id": prev_raw.get("id"),
                    "name": prev_raw.get("name"),
                    "created": iso(prev_body.get("created")),
                },
                "current": {
                    "id": summary["id"],
                    "name": summary["name"],
                    "created": summary["created"],
                },
                **diff,
            }

    return {
        "context": ctx,
        "deployment": {
            **summary,
            "config": safe_config,
            "lineage": lineage,
            "changes": changes,
        },
    }


def _version_rail_item(mv: dict[str, Any]) -> dict[str, Any]:
    """Compact model version item for the version switcher/rail.

    Args:
        mv: Raw ZenML model version response.

    Returns:
        Compact version dictionary.
    """
    body = body_of(mv)
    return {
        "id": mv.get("id"),
        "name": mv.get("name"),
        "number": body.get("number"),
        "stage": body.get("stage"),
        "producer_run_id": body.get("producer_run_id"),
        "created": iso(body.get("created")),
        "updated": iso(body.get("updated")),
        "tags": [t.get("name") for t in res_of(mv).get("tags") or []],
    }


def register(tools: Tools) -> None:
    """Register the Model Control Plane tools.

    Args:
        tools: The registry the tools are added to.
    """

    @read_tool(tools, "List models")
    async def zenml_list_models(
        call: ZenMLCall,
        project: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> dict[str, Any]:
        """List models in the Model Control Plane with their latest version."""  # noqa: DOC101, DOC103, DOC201
        return await common.list_page(
            call.client,
            "/models",
            page=page,
            size=size,
            what="Listing models",
            item=lambda m: {
                "id": m.get("id"),
                "name": m.get("name"),
                "latest_version": res_of(m).get("latest_version_name"),
                "latest_version_id": res_of(m).get("latest_version_id"),
                "tags": [t.get("name") for t in res_of(m).get("tags") or []],
            },
            project=project,
            sort_by="desc:latest_version",
        )

    @read_tool(tools, "List model versions")
    async def zenml_list_model_versions(
        call: ZenMLCall,
        model: str,
        stage: Literal["staging", "production", "archived"] | None = None,
        project: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> dict[str, Any]:
        """List versions of a model, newest first, with stage and tags.

        `model` is a model name or ID; `stage` optionally filters to
        staging, production, or archived.
        """  # noqa: DOC101, DOC103, DOC201
        filters: dict[str, Any] = {
            "project": project,
            "model": model.strip(),
            "sort_by": "desc:number",
            "hydrate": False,
        }
        if stage is not None:
            filters["stage"] = stage
        return await common.list_page(
            call.client,
            "/model_versions",
            page=page,
            size=size,
            what="Listing model versions",
            item=_version_rail_item,
            **filters,
        )

    @read_tool(tools, "Get a model version")
    async def zenml_get_model_version(
        call: ZenMLCall,
        model: str,
        version: str | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Get a model version: stage (staging, production…), logged metrics and the runs and artifacts linked to it.

        `model` is a model name or ID; `version` is a version number or name,
        or a stage such as latest, staging, production or archived, defaulting
        to the latest version.
        """  # noqa: DOC101, DOC103, DOC201
        client = call.client
        mv = await _find_model_version(client, model, version, project)
        artifacts, runs = await common.gather(
            client.get(
                "/model_version_artifacts",
                params={"model_version_id": mv["id"], "size": 50},
                what="Listing linked artifacts",
            ),
            client.get(
                "/model_version_pipeline_runs",
                params={
                    "model_version_id": mv["id"],
                    "size": 10,
                    "sort_by": "desc:created",
                },
                what="Listing linked runs",
            ),
        )
        return {
            "id": mv.get("id"),
            "model": name_of(body_of(mv).get("model")),
            "version": mv.get("name"),
            "number": body_of(mv).get("number"),
            "stage": body_of(mv).get("stage"),
            "description": meta_of(mv).get("description"),
            "metrics": redact(meta_of(mv).get("run_metadata")),
            "artifacts": [
                {
                    "artifact_version_id": (
                        body_of(link).get("artifact_version") or {}
                    ).get("id"),
                    "artifact": name_of(
                        body_of(body_of(link).get("artifact_version")).get(
                            "artifact"
                        )
                    ),
                    "type": body_of(body_of(link).get("artifact_version")).get(
                        "type"
                    ),
                }
                for link in artifacts.get("items", [])
            ],
            "runs": [
                ref_of(body_of(link).get("pipeline_run"))
                for link in runs.get("items", [])
            ],
        }

    @read_tool(tools, "List model version stage transitions")
    async def zenml_list_model_version_stage_transitions(
        call: ZenMLCall,
        model: str,
        version: str | None = None,
        project: str | None = None,
        page: int = 1,
        size: int = 50,
    ) -> dict[str, Any]:
        """List stage transitions for a model or one model version.

        Gracefully returns `supported: false` on ZenML servers older than
        0.100.0 that do not expose `/api/v1/model_version_stage_transitions`.
        """  # noqa: DOC101, DOC103, DOC201, DOC501, DOC503
        common.check_page(page, size)
        client = call.client
        info, project_id = await common.gather(
            common.server_info(client),
            common.project(client, project),
        )
        if not version_at_least(info.version, _MODEL_LINEAGE_MIN_VERSION):
            return {
                "supported": False,
                "server_version": info.version,
                "items": [],
                "page": page,
                "total_pages": 0,
                "total": 0,
                "note": "Stage transition history requires ZenML server 0.100.0 or newer.",
            }
        params: dict[str, Any] = {
            "project": project_id,
            "sort_by": "desc:created",
            "page": page,
            "size": size,
            "hydrate": False,
        }
        if version is not None:
            mv = await _find_model_version(client, model, version, project_id)
            params["model_version_id"] = mv["id"]
        else:
            model_obj = await common.by_name_or_id(
                client,
                "/models",
                model.strip(),
                noun="model",
                missing=f"No model named {model!r} in this project.",
                project=project_id,
            )
            params["model_id"] = model_obj["id"]
        try:
            data = await client.get(
                "/model_version_stage_transitions",
                params=params,
                what="Listing model version stage transitions",
            )
        except (ZenMLNotFound, ZenMLUnsupported) as error:
            if isinstance(error, ZenMLUnsupported) or error.route_missing:
                return {
                    "supported": False,
                    "server_version": info.version,
                    "items": [],
                    "page": page,
                    "total_pages": 0,
                    "total": 0,
                    "note": "Stage transition history is not available on this ZenML server.",
                }
            raise
        items = [_transition_item(entry) for entry in data.get("items") or []]
        return {
            "supported": True,
            "server_version": info.version,
            **common.fit_page(
                common.page_of(data, items), page=page, size=size
            ),
        }

    @read_tool(tools, "List model deployments")
    async def zenml_list_model_deployments(
        call: ZenMLCall,
        model: str | None = None,
        version: str | None = None,
        state: ServiceStateLiteral | None = None,
        project: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> dict[str, Any]:
        """List model deployments (services) with safe endpoint URLs and lineage IDs.

        Active deployments are sorted first. Credentials and raw service
        configurations are omitted.
        """  # noqa: DOC101, DOC103, DOC201, DOC501, DOC503
        common.check_page(page, size)
        client = call.client
        info, project_id = await common.gather(
            common.server_info(client),
            common.project(client, project),
        )
        has_lineage = version_at_least(
            info.version, _MODEL_LINEAGE_MIN_VERSION
        )
        params: dict[str, Any] = {
            "project": project_id,
            "sort_by": "desc:created",
            "page": page,
            "size": size,
            "hydrate": True,
        }
        if model is not None:
            mv = await _find_model_version(client, model, version, project_id)
            params["model_version_id"] = mv["id"]
        elif version is not None:
            raise ZenMLBadRequest(
                "Pass `model` alongside `version` to filter deployments."
            )
        server_filtered_state = state is not None and has_lineage
        data: dict[str, Any] | None = None
        if state is None or server_filtered_state:
            request_params = (
                {**params, "state": state} if server_filtered_state else params
            )
            try:
                data = await client.get(
                    "/services",
                    params=request_params,
                    what="Listing model deployments",
                )
            except ZenMLBadRequest:
                if state is not None:
                    # Older servers may reject `state`; fall through to local scan.
                    server_filtered_state = False
                else:
                    data = await client.get(
                        "/services",
                        params={**params, "hydrate": False},
                        what="Listing model deployments",
                    )

        ctx = common.app_context(call, info)
        dash = ctx["dashboard_url"]
        run_proj_seg = await _run_url_project(
            client,
            project_id,
            is_pro=info.is_pro,
            has_dashboard=bool(dash),
        )

        if state is not None and not server_filtered_state:
            scan_base = {
                k: v
                for k, v in params.items()
                if k not in {"state", "page", "size"}
            }
            scan_base["size"] = _STATE_FILTER_SCAN_SIZE
            use_hydrate = True
            raw_services: list[dict[str, Any]] = []
            scan_truncated = False
            for scan_page in range(1, _STATE_FILTER_MAX_PAGES + 1):
                scan_params = {
                    **scan_base,
                    "page": scan_page,
                    "hydrate": use_hydrate,
                }
                try:
                    scan_data = await client.get(
                        "/services",
                        params=scan_params,
                        what="Listing model deployments",
                    )
                except ZenMLBadRequest:
                    if not use_hydrate:
                        raise
                    use_hydrate = False
                    scan_data = await client.get(
                        "/services",
                        params={**scan_params, "hydrate": False},
                        what="Listing model deployments",
                    )
                page_entries = scan_data.get("items")
                if isinstance(page_entries, list):
                    raw_services.extend(page_entries)
                total_scan_pages = scan_data.get("total_pages")
                if isinstance(total_scan_pages, int):
                    if scan_page >= total_scan_pages:
                        break
                    if scan_page == _STATE_FILTER_MAX_PAGES:
                        scan_truncated = True
                        break
                elif (
                    not page_entries
                    or len(page_entries) < _STATE_FILTER_SCAN_SIZE
                ):
                    break
            matched = [
                item
                for svc in raw_services
                if (
                    item := _service_summary(
                        svc,
                        dashboard_url=dash,
                        project_id=project_id,
                        run_project_segment=run_proj_seg,
                        is_pro=info.is_pro,
                    )
                ).get("state")
                == state
            ]
            matched = _active_deployments_first(matched)
            total = len(matched)
            total_pages = math.ceil(total / size) if total else 0
            start = (page - 1) * size
            page_items = matched[start : start + size]
            result = common.fit_page(
                common.page_of(
                    {
                        "index": page,
                        "total": total,
                        "total_pages": total_pages,
                    },
                    page_items,
                ),
                page=page,
                size=size,
            )
            if scan_truncated and not result.get("truncated"):
                result["truncated"] = True
                result["note"] = (
                    "State filtering scanned the newest "
                    f"{len(raw_services)} deployments; older matches may exist."
                )
            return result

        assert data is not None
        items = [
            _service_summary(
                svc,
                dashboard_url=dash,
                project_id=project_id,
                run_project_segment=run_proj_seg,
                is_pro=info.is_pro,
            )
            for svc in data.get("items") or []
        ]
        items = _active_deployments_first(items)
        return common.fit_page(
            common.page_of(data, items), page=page, size=size
        )

    @read_tool(
        tools,
        "Load Model Control Plane data",
        meta={"ui": {"visibility": ["app"]}},
    )
    async def zenml_mcp_model_control_plane_data(
        call: ZenMLCall,
        model: str | None = None,
        version: str | None = None,
        deployment_id: str | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        """App-only loader for the Model Control Plane MCP App view.

        When `deployment_id` is given, returns that deployment's detail,
        lineage chain, and redacted config diff against `previous_service_id`.
        Otherwise loads the model switcher, version rail, merged model card,
        metric deltas vs production, unified Version History, grouped or flat
        artifacts, linked runs, deployments, and metadata diff.
        """  # noqa: DOC101, DOC103, DOC201
        if deployment_id is not None:
            return await _load_deployment_detail(
                call, deployment_id=deployment_id, project=project
            )

        client = call.client
        info, project_id = await common.gather(
            common.server_info(client),
            common.project(client, project),
        )
        has_lineage = version_at_least(
            info.version, _MODEL_LINEAGE_MIN_VERSION
        )
        has_stage_transitions = has_lineage
        has_grouped_artifacts = has_lineage

        models_page = await client.get(
            "/models",
            params={
                "project": project_id,
                "sort_by": "desc:latest_version",
                "size": 50,
                "hydrate": False,
            },
            what="Listing models",
        )
        raw_models = list(models_page.get("items") or [])
        model_list = [
            {
                "id": m.get("id"),
                "name": m.get("name"),
                "latest_version": res_of(m).get("latest_version_name"),
                "latest_version_id": res_of(m).get("latest_version_id"),
                "tags": [t.get("name") for t in res_of(m).get("tags") or []],
            }
            for m in raw_models
        ]

        selected_model_entry: dict[str, Any] | None = None
        if model:
            wanted_model = model.strip()
            selected_model_entry = next(
                (
                    m
                    for m in model_list
                    if m.get("id") == wanted_model
                    or m.get("name") == wanted_model
                ),
                None,
            )
            if selected_model_entry is None:
                found = await common.by_name_or_id(
                    client,
                    "/models",
                    wanted_model,
                    noun="model",
                    missing=f"No model named {wanted_model!r} in this project.",
                    project=project_id,
                )
                selected_model_entry = {
                    "id": found.get("id"),
                    "name": found.get("name"),
                    "latest_version": res_of(found).get("latest_version_name"),
                    "latest_version_id": res_of(found).get(
                        "latest_version_id"
                    ),
                    "tags": [
                        t.get("name") for t in res_of(found).get("tags") or []
                    ],
                }
                model_list = [selected_model_entry, *model_list]
        elif model_list:
            selected_model_entry = model_list[0]

        def _make_context() -> dict[str, Any]:
            return common.app_context(
                call,
                info,
                features={
                    "model_lineage": has_lineage,
                    "stage_transitions": has_stage_transitions,
                    "grouped_artifacts": has_grouped_artifacts,
                    "deployment_lineage": has_lineage,
                    "deployment_config_diff": has_lineage,
                },
            )

        if selected_model_entry is None:
            return {
                "context": _make_context(),
                "project": project_id,
                "models": [],
                "models_total": models_page.get("total", 0),
                "model": None,
                "versions": [],
                "versions_total": 0,
                "version": None,
                "production_version": None,
                "is_production": False,
                "metrics": [],
                "total_metadata_keys": 0,
                "history": [],
                "artifacts": {
                    "mode": "grouped" if has_grouped_artifacts else "flat",
                    "groups": [],
                    "items": [],
                    "total": 0,
                },
                "runs": [],
                "deployments": [],
                "metadata": {},
                "metadata_diff": None,
                "section_errors": {},
                "truncated": {},
            }

        model_id = str(selected_model_entry["id"])
        (
            hydrated_model,
            versions_page,
            prod_page,
            staging_page,
        ) = await common.gather(
            client.get(
                f"/models/{segment(model_id)}",
                params={"hydrate": True},
                what="Reading model details",
            ),
            client.get(
                "/model_versions",
                params={
                    "project": project_id,
                    "model": model_id,
                    "sort_by": "desc:number",
                    "size": 30,
                    "hydrate": False,
                },
                what="Listing model versions",
            ),
            client.get(
                "/model_versions",
                params={
                    "project": project_id,
                    "model": model_id,
                    "stage": "production",
                    "size": 1,
                    "hydrate": False,
                },
                what="Finding production model version",
            ),
            client.get(
                "/model_versions",
                params={
                    "project": project_id,
                    "model": model_id,
                    "stage": "staging",
                    "size": 1,
                    "hydrate": False,
                },
                what="Finding staging model version",
            ),
        )

        rail_raw = list(versions_page.get("items") or [])
        seen_ids = {str(v.get("id")) for v in rail_raw if v.get("id")}
        prod_raw = (prod_page.get("items") or [None])[0]
        staging_raw = (staging_page.get("items") or [None])[0]
        for pinned in (prod_raw, staging_raw):
            if pinned and str(pinned.get("id")) not in seen_ids:
                rail_raw.append(pinned)
                seen_ids.add(str(pinned.get("id")))

        model_meta = meta_of(hydrated_model)
        model_body = body_of(hydrated_model)
        model_card = {
            "id": hydrated_model.get("id"),
            "name": hydrated_model.get("name"),
            "description": model_meta.get("description"),
            "audience": model_meta.get("audience"),
            "use_cases": model_meta.get("use_cases"),
            "limitations": model_meta.get("limitations"),
            "trade_offs": model_meta.get("trade_offs"),
            "ethics": model_meta.get("ethics"),
            "license": model_meta.get("license"),
            "tags": [
                t.get("name") for t in res_of(hydrated_model).get("tags") or []
            ],
            "created": iso(model_body.get("created")),
            "updated": iso(model_body.get("updated")),
        }

        if not rail_raw and not version:
            return {
                "context": _make_context(),
                "project": project_id,
                "models": model_list,
                "models_total": models_page.get("total", len(model_list)),
                "model": model_card,
                "versions": [],
                "versions_total": versions_page.get("total", 0),
                "version": None,
                "production_version": None,
                "is_production": False,
                "metrics": [],
                "total_metadata_keys": 0,
                "history": [],
                "artifacts": {
                    "mode": "grouped" if has_grouped_artifacts else "flat",
                    "groups": [],
                    "items": [],
                    "total": 0,
                },
                "runs": [],
                "deployments": [],
                "metadata": {},
                "metadata_diff": None,
                "section_errors": {},
                "truncated": {},
            }

        rail_page_count = len(versions_page.get("items") or [])
        versions_total = versions_page.get("total")
        rail_complete = (
            isinstance(versions_total, int)
            and versions_total <= rail_page_count
        ) or (versions_total is None and rail_page_count < 30)

        chosen_mv: dict[str, Any] | None = None
        if version:
            wanted_v = version.strip()
            lowered_v = wanted_v.lower()
            if lowered_v == "latest":
                chosen_mv = rail_raw[0] if rail_raw else None
            elif lowered_v == "production":
                chosen_mv = prod_raw
            elif lowered_v == "staging":
                chosen_mv = staging_raw
            elif lowered_v == "archived":
                chosen_mv = next(
                    (
                        v
                        for v in rail_raw
                        if body_of(v).get("stage") == "archived"
                    ),
                    None,
                )
            elif is_uuid(wanted_v):
                chosen_mv = next(
                    (v for v in rail_raw if v.get("id") == wanted_v), None
                )
            elif wanted_v.isdigit():
                chosen_mv = next(
                    (
                        v
                        for v in rail_raw
                        if body_of(v).get("number") == int(wanted_v)
                    ),
                    None,
                )
            else:
                chosen_mv = next(
                    (v for v in rail_raw if v.get("name") == wanted_v), None
                )
                if (
                    chosen_mv is None
                    and rail_complete
                    and re.fullmatch(r"[vV]\d+", wanted_v)
                ):
                    target_number = int(wanted_v[1:])
                    chosen_mv = next(
                        (
                            v
                            for v in rail_raw
                            if body_of(v).get("number") == target_number
                        ),
                        None,
                    )
            if chosen_mv is None:
                chosen_mv = await _find_model_version(
                    client, model_id, wanted_v, project_id
                )
                if str(chosen_mv.get("id")) not in seen_ids:
                    rail_raw.append(chosen_mv)
                    seen_ids.add(str(chosen_mv.get("id")))
        else:
            chosen_mv = rail_raw[0]

        mv_id = str(chosen_mv["id"])
        prod_id = (
            str(prod_raw["id"]) if prod_raw and prod_raw.get("id") else None
        )
        need_prod_detail = prod_id is not None and prod_id != mv_id

        async def _get_mv(target_id: str) -> dict[str, Any]:
            return await client.get(
                f"/model_versions/{segment(target_id)}",
                params={"hydrate": True},
                what="Reading model version details",
            )

        async def _maybe_prod_detail() -> dict[str, Any] | None:
            if not need_prod_detail or prod_id is None:
                return None
            try:
                return await _get_mv(prod_id)
            except ZenMLRestError:
                return None

        mv_full, prod_full = await common.gather(
            _get_mv(mv_id),
            _maybe_prod_detail(),
        )
        mv_body = body_of(mv_full)
        mv_meta = meta_of(mv_full)
        mv_project_id = str(mv_body.get("project_id") or project_id)
        section_errors: dict[str, str] = {}
        truncated: dict[str, bool] = {}

        async def _get_services() -> list[dict[str, Any]]:
            # Hydrate services even on < 0.100.0 so endpoint URLs remain visible.
            try:
                resp = await client.get(
                    "/services",
                    params={
                        "project": mv_project_id,
                        "model_version_id": mv_id,
                        "sort_by": "desc:created",
                        "size": 50,
                        "hydrate": True,
                    },
                    what="Listing linked model deployments",
                )
            except ZenMLBadRequest:
                try:
                    resp = await client.get(
                        "/services",
                        params={
                            "project": mv_project_id,
                            "model_version_id": mv_id,
                            "sort_by": "desc:created",
                            "size": 50,
                            "hydrate": False,
                        },
                        what="Listing linked model deployments",
                    )
                except ZenMLRestError as err:
                    section_errors["deployments"] = err.message
                    return []
            except ZenMLRestError as err:
                section_errors["deployments"] = err.message
                return []
            items = resp.get("items")
            result = items if isinstance(items, list) else []
            if (resp.get("total") or 0) > len(result):
                truncated["deployments"] = True
            return result

        async def _get_transitions() -> tuple[list[dict[str, Any]], bool]:
            if not has_lineage:
                return [], False
            try:
                own, replaced = await common.gather(
                    client.get(
                        "/model_version_stage_transitions",
                        params={
                            "project": mv_project_id,
                            "model_version_id": mv_id,
                            "sort_by": "desc:created",
                            "size": 50,
                            "hydrate": False,
                        },
                        what="Listing stage transitions",
                    ),
                    client.get(
                        "/model_version_stage_transitions",
                        params={
                            "project": mv_project_id,
                            "replaced_model_version_id": mv_id,
                            "sort_by": "desc:created",
                            "size": 50,
                            "hydrate": False,
                        },
                        what="Listing replacing stage transitions",
                    ),
                )
            except (ZenMLNotFound, ZenMLUnsupported, ZenMLBadRequest):
                return [], False
            except ZenMLRestError as err:
                section_errors["history"] = err.message
                return [], True
            if (own.get("total") or 0) > len(own.get("items") or []) or (
                replaced.get("total") or 0
            ) > len(replaced.get("items") or []):
                truncated["history"] = True
            combined: dict[str, dict[str, Any]] = {}
            for entry in [
                *(own.get("items") or []),
                *(replaced.get("items") or []),
            ]:
                if entry.get("id"):
                    combined[str(entry["id"])] = _transition_item(entry)
            return list(combined.values()), True

        async def _get_artifact_links() -> list[dict[str, Any]]:
            try:
                resp = await client.get(
                    "/model_version_artifacts",
                    params={"model_version_id": mv_id, "size": 100},
                    what="Listing linked artifacts",
                )
            except ZenMLRestError as err:
                section_errors["artifacts"] = err.message
                return []
            items = resp.get("items")
            result = items if isinstance(items, list) else []
            if (resp.get("total") or 0) > len(result):
                truncated["artifacts"] = True
            return result

        async def _get_artifact_groups() -> tuple[list[dict[str, Any]], bool]:
            if not has_lineage:
                return [], False
            collected: list[dict[str, Any]] = []
            for group_page in range(1, _ARTIFACT_GROUP_MAX_PAGES + 1):
                params: dict[str, Any] = {
                    "project": mv_project_id,
                    "model_version_id": mv_id,
                    "sort_by": "desc:latest_version",
                    "size": _ARTIFACT_GROUP_PAGE_SIZE,
                    "hydrate": True,
                }
                if group_page > 1:
                    params["page"] = group_page
                try:
                    resp = await client.get(
                        "/artifacts",
                        params=params,
                        what="Listing grouped artifacts",
                    )
                except (ZenMLNotFound, ZenMLUnsupported, ZenMLBadRequest):
                    if group_page == 1:
                        return [], False
                    truncated["artifacts"] = True
                    break
                except ZenMLRestError:
                    if group_page > 1:
                        truncated["artifacts"] = True
                    return collected, True
                items = resp.get("items")
                page_items = items if isinstance(items, list) else []
                collected.extend(page_items)
                total_pages = resp.get("total_pages")
                total_groups = resp.get("total")
                if isinstance(total_pages, int):
                    if group_page >= total_pages:
                        break
                    if group_page == _ARTIFACT_GROUP_MAX_PAGES:
                        truncated["artifacts"] = True
                        break
                elif isinstance(total_groups, int):
                    if len(collected) >= total_groups or not page_items:
                        break
                    if group_page == _ARTIFACT_GROUP_MAX_PAGES:
                        truncated["artifacts"] = True
                        break
                elif len(page_items) < _ARTIFACT_GROUP_PAGE_SIZE:
                    break
            return collected, True

        async def _get_run_links() -> list[dict[str, Any]]:
            try:
                resp = await client.get(
                    "/model_version_pipeline_runs",
                    params={
                        "model_version_id": mv_id,
                        "size": 30,
                        "sort_by": "desc:created",
                    },
                    what="Listing linked pipeline runs",
                )
            except ZenMLRestError as err:
                section_errors["runs"] = err.message
                return []
            items = resp.get("items")
            result = items if isinstance(items, list) else []
            if (resp.get("total") or 0) > len(result):
                truncated["runs"] = True
            return result

        (
            services_raw,
            (transitions, transitions_ok),
            artifact_links_raw,
            (artifact_groups_raw, grouped_ok),
            run_links_raw,
        ) = await common.gather(
            _get_services(),
            _get_transitions(),
            _get_artifact_links(),
            _get_artifact_groups(),
            _get_run_links(),
        )
        has_stage_transitions = transitions_ok
        has_grouped_artifacts = grouped_ok

        ctx = _make_context()
        dash = ctx["dashboard_url"]
        run_proj_seg = await _run_url_project(
            client,
            mv_project_id,
            is_pro=info.is_pro,
            has_dashboard=bool(dash),
        )

        deployments = _active_deployments_first(
            [
                _service_summary(
                    svc,
                    dashboard_url=dash,
                    project_id=mv_project_id,
                    run_project_segment=run_proj_seg,
                    is_pro=info.is_pro,
                )
                for svc in services_raw
            ]
        )

        # Collect linked artifacts; real `/model_version_artifacts` links omit
        # `resources.producer_pipeline_run_id`, so re-fetch any served artifact
        # versions missing producer resources.
        artifacts_by_id: dict[str, dict[str, Any]] = {}
        flat_artifacts: list[dict[str, Any]] = []
        for link in artifact_links_raw:
            av = body_of(link).get("artifact_version")
            if not isinstance(av, dict) or not av.get("id"):
                continue
            item = _artifact_version_summary(av)
            artifacts_by_id[str(av["id"])] = item
            flat_artifacts.append(item)

        served_needing_lineage = [
            str(d["artifact_version_id"])
            for d in deployments
            if d.get("artifact_version_id")
            and (
                str(d["artifact_version_id"]) not in artifacts_by_id
                or not artifacts_by_id[str(d["artifact_version_id"])].get(
                    "producer_run_id"
                )
            )
        ]
        if has_lineage and served_needing_lineage:
            extra_avs = await _fetch_by_ids(
                client,
                "/artifact_versions",
                served_needing_lineage,
                project_id=mv_project_id,
                what="Reading served artifact versions",
            )
            for av in extra_avs:
                if av.get("id"):
                    av_id = str(av["id"])
                    enriched = _artifact_version_summary(av)
                    artifacts_by_id[av_id] = enriched
                    for idx, existing in enumerate(flat_artifacts):
                        if str(existing.get("id")) == av_id:
                            flat_artifacts[idx] = enriched

        # Hydrate pipeline runs (`hydrate=True`) so start/end times and durations populate.
        linked_run_ids: list[str] = []
        linked_runs_fallback: dict[str, dict[str, Any]] = {}
        for link in run_links_raw:
            pr = body_of(link).get("pipeline_run")
            if (
                isinstance(pr, dict)
                and pr.get("id")
                and not pr.get("permission_denied")
            ):
                rid = str(pr["id"])
                linked_run_ids.append(rid)
                linked_runs_fallback[rid] = _run_summary(
                    pr, dashboard_url=dash, run_project_segment=run_proj_seg
                )

        lineage_run_ids: list[str] = list(linked_run_ids)
        producer_run_id = mv_body.get("producer_run_id")
        if producer_run_id:
            lineage_run_ids.append(str(producer_run_id))
        for dep in deployments:
            pr_ref = dep.get("pipeline_run")
            if (
                isinstance(pr_ref, dict)
                and pr_ref.get("id")
                and not pr_ref.get("permission_denied")
            ):
                lineage_run_ids.append(str(pr_ref["id"]))
        for av in artifacts_by_id.values():
            if av.get("producer_run_id"):
                lineage_run_ids.append(str(av["producer_run_id"]))

        fetched_runs = await _fetch_by_ids(
            client,
            "/runs",
            lineage_run_ids,
            project_id=mv_project_id,
            what="Reading linked and lineage runs",
            hydrate=True,
        )
        runs_by_id: dict[str, dict[str, Any]] = {**linked_runs_fallback}
        for run_raw in fetched_runs:
            if run_raw.get("id"):
                runs_by_id[str(run_raw["id"])] = _run_summary(
                    run_raw,
                    dashboard_url=dash,
                    run_project_segment=run_proj_seg,
                )

        runs = [runs_by_id[rid] for rid in linked_run_ids if rid in runs_by_id]

        deployed_by_av: dict[str, list[dict[str, Any]]] = {}
        for dep in deployments:
            dep_av_id = dep.get("artifact_version_id")
            if dep_av_id:
                deployed_by_av.setdefault(str(dep_av_id), []).append(
                    {
                        "id": dep["id"],
                        "name": dep["name"],
                        "state": dep["state"],
                    }
                )
            if has_lineage:
                av_item = (
                    artifacts_by_id.get(str(dep_av_id)) if dep_av_id else None
                )
                pr_id = av_item.get("producer_run_id") if av_item else None
                dep_run_ref = dep.get("pipeline_run")
                dep_run_id = (
                    dep_run_ref.get("id")
                    if isinstance(dep_run_ref, dict)
                    and not dep_run_ref.get("permission_denied")
                    else None
                )
                dep["lineage_preview"] = {
                    "producer_run": runs_by_id.get(str(pr_id))
                    if pr_id
                    else None,
                    "artifact_version": av_item,
                    "deploying_run": runs_by_id.get(str(dep_run_id))
                    if dep_run_id
                    else dep_run_ref,
                }

        for item in flat_artifacts:
            item["deployed_to"] = deployed_by_av.get(str(item["id"]), [])
            if item.get("producer_run_id"):
                item["producer_run"] = runs_by_id.get(
                    str(item["producer_run_id"])
                )

        artifact_groups: list[dict[str, Any]] = []
        if has_grouped_artifacts:
            by_artifact_id: dict[str, list[dict[str, Any]]] = {}
            by_artifact_name: dict[str, list[dict[str, Any]]] = {}
            for item in flat_artifacts:
                if item.get("artifact_id"):
                    by_artifact_id.setdefault(
                        str(item["artifact_id"]), []
                    ).append(item)
                elif item.get("artifact"):
                    by_artifact_name.setdefault(
                        str(item["artifact"]), []
                    ).append(item)
            grouped_av_ids: set[str] = set()
            for grp in artifact_groups_raw:
                gid = str(grp.get("id") or "")
                gname = grp.get("name")
                gbody = body_of(grp)
                gmeta = meta_of(grp)
                gres = res_of(grp)
                versions_in_group = by_artifact_id.get(
                    gid
                ) or by_artifact_name.get(str(gname or ""), [])
                for v_item in versions_in_group:
                    if v_item.get("id"):
                        grouped_av_ids.add(str(v_item["id"]))
                has_custom = gmeta.get("has_custom_name")
                if has_custom is None:
                    has_custom = gbody.get("has_custom_name", True)
                artifact_groups.append(
                    {
                        "id": gid or None,
                        "name": gname,
                        "type": gbody.get("type")
                        or (
                            versions_in_group[0].get("type")
                            if versions_in_group
                            else None
                        ),
                        "has_custom_name": bool(has_custom),
                        "latest_version": gres.get("latest_version_name"),
                        "version_count": len(versions_in_group),
                        "versions": versions_in_group,
                    }
                )
            ungrouped_artifacts = [
                item
                for item in flat_artifacts
                if str(item.get("id") or "") not in grouped_av_ids
            ]
            if ungrouped_artifacts:
                grouped_fallback: dict[str, list[dict[str, Any]]] = {}
                for item in ungrouped_artifacts:
                    key = str(
                        item.get("artifact_id")
                        or item.get("artifact")
                        or item.get("id")
                    )
                    grouped_fallback.setdefault(key, []).append(item)
                for gversions in grouped_fallback.values():
                    artifact_groups.append(
                        {
                            "id": gversions[0].get("artifact_id"),
                            "name": gversions[0].get("artifact")
                            or gversions[0].get("id"),
                            "type": gversions[0].get("type"),
                            "has_custom_name": bool(
                                gversions[0].get("has_custom_name", True)
                            ),
                            "latest_version": gversions[0].get("version"),
                            "version_count": len(gversions),
                            "versions": gversions,
                        }
                    )

        version_names: dict[str, str] = {
            str(v["id"]): str(v.get("name") or f"v{body_of(v).get('number')}")
            for v in rail_raw
            if v.get("id")
        }
        other_version_ids = sorted(
            {
                str(vid)
                for tr in transitions
                for vid in (
                    tr.get("model_version_id"),
                    tr.get("replaced_model_version_id"),
                )
                if vid and str(vid) not in version_names
            }
        )
        if other_version_ids:
            extra_versions = await _fetch_by_ids(
                client,
                "/model_versions",
                other_version_ids,
                project_id=mv_project_id,
                what="Reading referenced model versions",
            )
            for v in extra_versions:
                if v.get("id"):
                    version_names[str(v["id"])] = str(
                        v.get("name") or f"v{body_of(v).get('number')}"
                    )

        history = (
            _build_version_history(
                version_id=mv_id,
                version_created=iso(mv_body.get("created")),
                producer_run_id=str(producer_run_id)
                if producer_run_id
                else None,
                deployments=deployments,
                transitions=transitions,
                artifacts_by_id=artifacts_by_id,
                runs_by_id=runs_by_id,
                version_names=version_names,
            )
            if has_stage_transitions or has_lineage
            else []
        )

        raw_meta = mv_meta.get("run_metadata")
        safe_metadata = (
            _redact_deep(raw_meta) if isinstance(raw_meta, dict) else {}
        )
        is_production = bool(
            mv_body.get("stage") == "production"
            or (prod_id is not None and prod_id == mv_id)
        )
        prod_raw_meta = (
            meta_of(prod_full).get("run_metadata")
            if prod_full is not None
            else None
        )
        safe_prod_metadata = (
            _redact_deep(prod_raw_meta)
            if isinstance(prod_raw_meta, dict)
            else None
        )
        prod_summary = (
            {
                "id": prod_raw.get("id"),
                "name": prod_raw.get("name"),
                "number": body_of(prod_raw).get("number"),
                "stage": body_of(prod_raw).get("stage"),
            }
            if prod_raw
            else None
        )
        metrics = _numeric_metric_deltas(
            safe_metadata, safe_prod_metadata, is_production=is_production
        )
        meta_diff = _metadata_diff(
            safe_metadata,
            safe_prod_metadata,
            production_name=prod_summary["name"] if prod_summary else None,
            is_production=is_production,
        )

        version_detail = {
            "id": mv_id,
            "name": mv_full.get("name"),
            "number": mv_body.get("number"),
            "stage": mv_body.get("stage"),
            "description": mv_meta.get("description"),
            "author": _actor_of(mv_full),
            "created": iso(mv_body.get("created")),
            "updated": iso(mv_body.get("updated")),
            "tags": [t.get("name") for t in res_of(mv_full).get("tags") or []],
            "producer_run_id": str(producer_run_id)
            if producer_run_id
            else None,
            "dashboard_url": _model_version_dashboard_url(
                dash, mv_project_id, mv_id, is_pro=info.is_pro
            ),
        }

        return {
            "context": ctx,
            "project": mv_project_id,
            "models": model_list,
            "models_total": models_page.get("total", len(model_list)),
            "model": model_card,
            "versions": [_version_rail_item(v) for v in rail_raw],
            "versions_total": versions_page.get("total", len(rail_raw)),
            "version": version_detail,
            "production_version": prod_summary,
            "is_production": is_production,
            "metrics": metrics,
            "total_metadata_keys": len(safe_metadata),
            "history": history,
            "artifacts": {
                "mode": "grouped" if has_grouped_artifacts else "flat",
                "groups": artifact_groups,
                "items": flat_artifacts,
                "total": len(flat_artifacts),
            },
            "runs": runs,
            "deployments": deployments,
            "metadata": safe_metadata,
            "metadata_diff": meta_diff,
            "section_errors": section_errors,
            "truncated": truncated,
        }

    @write_tool(
        tools,
        "Change a model version's stage",
        destructive=True,
        sensitive=Sensitive("Changing a model version's stage"),
    )
    async def zenml_set_model_version_stage(
        call: ZenMLCall,
        model: str,
        version: str,
        stage: Literal["staging", "production", "archived"],
        force: bool = False,
        expected_holder_id: str | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Move a model version to the staging, production or archived stage.

        Only do this when the user asked for it. A model has at most one
        version in staging and one in production: if another version holds
        the target stage, the call fails and names it; `force=true` replaces
        it, and ZenML archives the version that held the stage. Pass
        `expected_holder_id` alongside `force=true` when the caller confirmed
        replacing a specific version so a concurrent promotion is never
        archived silently. `model` is a model name or ID; `version` is a
        version UUID, number, name, or stage such as latest or staging.
        """  # noqa: DOC101, DOC103, DOC201, DOC501, DOC503
        if expected_holder_id is not None and not canonical_uuid(
            expected_holder_id
        ):
            raise ZenMLBadRequest(
                "expected_holder_id must be a valid model version UUID."
            )
        client = call.client
        mv = await _find_model_version(client, model, version, project)
        body = body_of(mv)
        model_ref = _model_of(mv, model)
        current = body.get("stage")
        outcome: dict[str, Any] = {
            "outcome": "unchanged",
            "id": mv.get("id"),
            "model": model_ref["name"],
            "version": mv.get("name"),
            "stage": stage,
            "previous_stage": current,
            "archived": None,
            "dashboard_url": await _dashboard_url(client, mv),
        }
        if current == stage:
            return outcome
        holder = None
        if stage != "archived":
            page = await client.get(
                "/model_versions",
                params={
                    "project": body.get("project_id"),
                    "model": model_ref["id"] or model_ref["name"],
                    "stage": stage,
                    "size": 1,
                },
                what=f"Finding the version in {stage}",
            )
            others = [
                v for v in page.get("items") or [] if v.get("id") != mv["id"]
            ]
            holder = others[0] if others else None
            if expected_holder_id is not None:
                actual_id = str(holder.get("id")) if holder else None
                if actual_id != canonical_uuid(expected_holder_id):
                    actual_desc = (
                        f"version {holder.get('name')} ({actual_id})"
                        if holder
                        else "no version"
                    )
                    raise ZenMLBadRequest(
                        f"The {stage} stage holder changed since confirmation: "
                        f"{actual_desc} now holds {stage}. Refresh and confirm again."
                    )
            if holder and not force:
                raise ZenMLBadRequest(
                    f"{model_ref['name']} version {holder.get('name')} is in {stage}. "
                    f"Moving version {mv.get('name')} there archives version "
                    f"{holder.get('name')}; call again with force=true once the "
                    "user has agreed to replace it."
                )
        updated = await client.write(
            "PUT",
            f"/model_versions/{segment(mv['id'])}",
            json={
                "stage": stage,
                "force": holder is not None or stage == "archived",
            },
            what=f"Moving {model_ref['name']} version {mv.get('name')} to {stage}",
        )
        new_stage = (
            body_of(updated).get("stage")
            if isinstance(updated, dict)
            else None
        ) or stage
        outcome.update(
            {
                "outcome": "stage_changed",
                "stage": new_stage,
                "archived": {
                    "id": holder.get("id"),
                    "version": holder.get("name"),
                }
                if holder
                else None,
            }
        )
        return outcome
