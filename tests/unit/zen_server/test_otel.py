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
"""Unit tests for ZenML server OpenTelemetry configuration and setup."""

import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from zenml.config.server_config import (
    SUPPORTED_STANDARD_OTEL_ENV_VARS,
    ServerConfiguration,
)

_INCOMING_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
# The OpenTelemetry packages ZenML installs for its server. The telemetry test
# only runs when they and the OpenTelemetry packages they pin fit together.
_SERVER_OTEL_DISTRIBUTIONS = (
    "opentelemetry-sdk",
    "opentelemetry-exporter-otlp-proto-http",
    "opentelemetry-instrumentation-fastapi",
    "opentelemetry-instrumentation-logging",
    "opentelemetry-instrumentation-requests",
    "opentelemetry-instrumentation-sqlalchemy",
)


@pytest.fixture(autouse=True)
def clean_otel_env(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None, None, None]:
    """Clear OTel env vars so config tests do not depend on local state."""
    for env_var in SUPPORTED_STANDARD_OTEL_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)
        # also delete ZENML_SERVER_ prefixed OTel env vars
        monkeypatch.delenv(f"ZENML_SERVER_{env_var}", raising=False)

    yield


def test_otel_config_derives_signal_endpoints_from_base_endpoint() -> None:
    """Server config derives OTLP/HTTP signal endpoints from the base endpoint."""
    config = ServerConfiguration(
        otel_exporter_otlp_endpoint="http://otel-collector:4318/"
    )

    assert (
        config.otel_exporter_otlp_traces_endpoint
        == "http://otel-collector:4318/v1/traces"
    )
    assert (
        config.otel_exporter_otlp_metrics_endpoint
        == "http://otel-collector:4318/v1/metrics"
    )
    assert (
        config.otel_exporter_otlp_logs_endpoint
        == "http://otel-collector:4318/v1/logs"
    )


def test_otel_config_prefers_signal_endpoint_overrides() -> None:
    """Per-signal endpoints take precedence over base endpoint derivation."""
    config = ServerConfiguration(
        otel_exporter_otlp_endpoint="http://otel-collector:4318",
        otel_exporter_otlp_traces_endpoint="http://traces/v1/traces",
        otel_exporter_otlp_metrics_endpoint="http://metrics/v1/metrics",
        otel_exporter_otlp_logs_endpoint="http://logs/v1/logs",
    )

    assert (
        config.otel_exporter_otlp_traces_endpoint == "http://traces/v1/traces"
    )
    assert (
        config.otel_exporter_otlp_metrics_endpoint
        == "http://metrics/v1/metrics"
    )
    assert config.otel_exporter_otlp_logs_endpoint == "http://logs/v1/logs"


def test_otel_config_disables_signal_endpoints() -> None:
    """Disabled OTel signals do not expose export endpoints."""
    config = ServerConfiguration(
        otel_exporter_otlp_endpoint="http://otel-collector:4318",
        otel_traces_enabled=False,
        otel_metrics_enabled=False,
        otel_logs_enabled=False,
    )

    assert config.otel_exporter_otlp_traces_endpoint is None
    assert config.otel_exporter_otlp_metrics_endpoint is None
    assert config.otel_exporter_otlp_logs_endpoint is None


def test_otel_config_reads_standard_otel_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standard OTel env vars are normalized into server config."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel:4318")
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://traces/v1/traces"
    )
    monkeypatch.setenv("OTEL_SERVICE_NAME", "custom-server")

    config = ServerConfiguration.get_server_config()

    assert config.otel_exporter_otlp_endpoint == "http://otel:4318"
    assert (
        config.otel_exporter_otlp_traces_endpoint == "http://traces/v1/traces"
    )
    assert (
        config.otel_exporter_otlp_metrics_endpoint
        == "http://otel:4318/v1/metrics"
    )
    assert config.otel_service_name == "custom-server"


def test_otel_config_prefers_zenml_prefixed_env_vars_over_standard_otel_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ZenML server prefixed env vars take precedence over standard OTel env vars."""
    # Set standard OTel env vars
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://standard:4318")
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "http://standard/v1/traces",
    )
    monkeypatch.setenv("OTEL_SERVICE_NAME", "standard-env-var-service-name")
    # Set ZenML server prefixed OTel env vars
    monkeypatch.setenv(
        "ZENML_SERVER_OTEL_EXPORTER_OTLP_ENDPOINT",
        "http://zenml:4318",
    )
    monkeypatch.setenv(
        "ZENML_SERVER_OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "http://zenml/v1/traces",
    )
    monkeypatch.setenv(
        "ZENML_SERVER_OTEL_SERVICE_NAME", "zenml-prefixed-service-name"
    )

    config = ServerConfiguration.get_server_config()

    assert config.otel_exporter_otlp_endpoint == "http://zenml:4318"
    assert (
        config.otel_exporter_otlp_traces_endpoint == "http://zenml/v1/traces"
    )
    assert config.otel_service_name == "zenml-prefixed-service-name"


def test_otel_config_ignores_empty_standard_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty standard OTel env vars do not activate server OTel export."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")

    config = ServerConfiguration.get_server_config()

    assert config.otel_exporter_otlp_endpoint is None
    assert config.otel_exporter_otlp_traces_endpoint is None


def test_server_config_does_not_import_unsupported_otel_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only OTel env vars normalized by ZenML are added to server config."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    config = ServerConfiguration.get_server_config()

    assert config.model_extra is not None
    assert "otel_exporter_otlp_protocol" not in config.model_extra


def test_otel_exports_server_telemetry(tmp_path: Path) -> None:
    """The server's OTel setup works with the installed OpenTelemetry packages.

    `configure_otel` and the instrumentation helpers log and swallow failures
    so telemetry can never take the server down. An incompatible
    OpenTelemetry release would therefore only turn telemetry off quietly, so
    this runs the real setup end to end. OTel providers can be set only once
    per process, so it runs in a fresh interpreter.

    Args:
        tmp_path: Directory for the probe's isolated configuration and report.

    Raises:
        AssertionError: If the probe doesn't finish in time.
    """
    for module in (
        "opentelemetry.exporter.otlp.proto.http",
        "opentelemetry.instrumentation.fastapi",
        "opentelemetry.instrumentation.requests",
        "opentelemetry.instrumentation.sqlalchemy",
    ):
        pytest.importorskip(module)
    unmet = _unmet_otel_requirements()
    if unmet:
        pytest.skip(
            "The installed OpenTelemetry packages don't fit together: "
            + "; ".join(unmet)
        )

    report_path = tmp_path / "report.json"
    # Inherited OTel settings such as `OTEL_SDK_DISABLED` or
    # `OTEL_PROPAGATORS` would change what the probe measures.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OTEL_", "ZENML_SERVER_OTEL_"))
    }
    env.update(
        ZENML_ANALYTICS_OPT_IN="false",
        ZENML_DEBUG="true",
        ZENML_CONFIG_PATH=str(tmp_path / "zenml"),
        ZENML_LOGGING_VERBOSITY="INFO",
    )
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), str(report_path)],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        raise AssertionError(
            f"OTel probe did not finish:\n{error.stdout!r}\n{error.stderr!r}"
        ) from error
    assert result.returncode == 0, result.stdout + result.stderr

    assert json.loads(report_path.read_text()) == {
        "status_code": 200,
        "server_route": "/items/{item_id}",
        "traced_by": [
            "opentelemetry.instrumentation.fastapi",
            "opentelemetry.instrumentation.requests",
            "opentelemetry.instrumentation.sqlalchemy",
        ],
        "exported": ["/v1/logs", "/v1/metrics", "/v1/traces"],
        "warnings": [],
    }


def _unmet_otel_requirements() -> list[str]:
    """List OpenTelemetry pins the installed server OTel packages don't meet.

    ZenML's own pins keep these packages in step, but a later install that
    leaves out the `otel` extra can still move one of them. CI's Python 3.10
    and 3.11 integration environment does: the TensorFlow integration needs
    protobuf < 5, so that install pulls `opentelemetry-proto` back to 1.27
    under the 1.45 exporter, which then can't encode logs.

    Returns:
        One description per unmet requirement.
    """
    unmet = []
    pending = [canonicalize_name(name) for name in _SERVER_OTEL_DISTRIBUTIONS]
    checked = set()
    while pending:
        name = pending.pop()
        if name in checked:
            continue
        checked.add(name)
        for line in metadata.requires(name) or []:
            requirement = Requirement(line)
            dependency = canonicalize_name(requirement.name)
            if not dependency.startswith("opentelemetry-"):
                continue
            if requirement.marker and not requirement.marker.evaluate(
                {"extra": ""}
            ):
                continue
            try:
                installed = metadata.version(dependency)
            except metadata.PackageNotFoundError:
                unmet.append(f"{name} requires {requirement}, not installed")
                continue
            if not requirement.specifier.contains(installed, prereleases=True):
                unmet.append(
                    f"{name} requires {requirement}, found {installed}"
                )
            pending.append(dependency)
    return unmet


def _probe_server_telemetry(report_path: Path) -> None:
    """Run the server's OTel setup against a local OTLP/HTTP endpoint.

    Points every signal at an in-process OTLP/HTTP sink, instruments a FastAPI
    app and a SQLAlchemy engine, and sends one request that continues an
    incoming trace and calls out with `requests` and SQLAlchemy. Writes what
    was traced and exported to `report_path`.

    Args:
        report_path: File to write the JSON report to.
    """
    import requests
    import sqlalchemy
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from zenml.zen_server import otel

    exported: set[str] = set()

    class OtlpSink(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._reply()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            exported.add(self.path)
            self._reply()

        def _reply(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    class WarningCollector(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.WARNING)
            self.messages: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.messages.append(f"{record.name}: {record.getMessage()}")

    sink = ThreadingHTTPServer(("127.0.0.1", 0), OtlpSink)
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{sink.server_port}"
    warnings = WarningCollector()
    logging.getLogger().addHandler(warnings)

    engine = sqlalchemy.create_engine("sqlite://")
    request_logger = logging.getLogger("otel_probe")
    request_logger.setLevel(logging.INFO)
    app = FastAPI()

    @app.get("/items/{item_id}")
    def read_item(item_id: str) -> dict[str, str]:
        requests.get(endpoint, timeout=10)
        with engine.connect() as connection:
            connection.execute(sqlalchemy.text("SELECT 1"))
        request_logger.info("Read item %s", item_id)
        return {"item_id": item_id}

    otel.configure_otel(
        config=ServerConfiguration(otel_exporter_otlp_endpoint=endpoint),
        app=app,
    )
    otel.instrument_sqlalchemy_engine(engine)
    tracer_provider = trace.get_tracer_provider()
    assert isinstance(tracer_provider, TracerProvider)
    spans = InMemorySpanExporter()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))

    response = TestClient(app).get(
        "/items/42",
        headers={
            "traceparent": f"00-{_INCOMING_TRACE_ID}-b7ad6b7169203331-01"
        },
    )
    otel.shutdown_otel()
    sink.shutdown()
    sink.server_close()

    request_spans = [
        span
        for span in spans.get_finished_spans()
        if span.context is not None
        and f"{span.context.trace_id:032x}" == _INCOMING_TRACE_ID
    ]
    server_routes = [
        (span.attributes or {}).get("http.route")
        for span in request_spans
        if span.kind is trace.SpanKind.SERVER
    ]
    report = {
        "status_code": response.status_code,
        "server_route": server_routes[0] if server_routes else None,
        "traced_by": sorted(
            {
                span.instrumentation_scope.name
                for span in request_spans
                if span.instrumentation_scope is not None
            }
        ),
        "exported": sorted(exported),
        "warnings": warnings.messages,
    }
    report_path.write_text(json.dumps(report))


if __name__ == "__main__":
    _probe_server_telemetry(Path(sys.argv[1]))
