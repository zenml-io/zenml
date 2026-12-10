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
"""OpenTelemetry instrumentation for ZenML.

Activates only when a base or per-signal OTLP/HTTP endpoint is configured in
``ServerConfiguration``. Without it the server runs with zero OTel overhead.

Instrumentation is configured programmatically because OTel's automatic
instrumentation is incompatible with uvicorn's reload and multi-worker modes.

More details:

* `--reload` mode is incompatible: Uvicorn's `--reload` development mode spawns child processes in a way that breaks
       auto-instrumentation. For development, you may need to disable `--reload` or use manual instrumentation.

* Multiple workers (`--workers N`) is incompatible: Similar to `--reload`, running Uvicorn with multiple workers in production
       via the `--workers` flag also causes issues with the auto-instrumentation agent.

Ref:
 - https://oneuptime.com/blog/post/2026-02-06-troubleshoot-fastapi-uvicorn-reload/view
 - https://github.com/open-telemetry/opentelemetry-python-contrib/issues/385

"""

import logging
from contextlib import contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Generator,
    Iterable,
    Optional,
)

from zenml.logger import add_zenml_filters, get_logger, get_logging_level

if TYPE_CHECKING:
    from fastapi import FastAPI
    from opentelemetry.metrics import CallbackOptions, Meter, Observation
    from opentelemetry.sdk.resources import Resource
    from sqlalchemy import Engine

    from zenml.config.server_config import ServerConfiguration

logger = get_logger(__name__)

_otel_configured = False
_otel_log_handler: Optional[logging.Handler] = None

# list of OTel providers, logger, tracer, meter, to shutdown on server exit.
_otel_providers: list[Any] = []

# list of callbacks to uninstrument the libraries when we shutdown OTel.
_otel_uninstrument_callbacks: list[Callable[[], None]] = []


def configure_otel(
    config: Optional["ServerConfiguration"] = None,
    app: Optional["FastAPI"] = None,
) -> None:
    """Set up OpenTelemetry tracing, metrics, and log export.

    Reads OTel settings from ``ServerConfiguration`` (which in turn reads
    ``ZENML_SERVER_OTEL_*`` and compatible standard OTel environment
    variables). If no OTLP endpoint is configured the function returns
    immediately so the server runs without OTel overhead.

    Args:
        config: Server configuration containing the OTel settings. If omitted,
            the configuration is loaded from the environment.
        app: Optional FastAPI application instance to instrument.
    """
    global _otel_configured

    if _otel_configured:
        logger.debug("OpenTelemetry instrumentation already configured.")
        return

    if config is None:
        from zenml.config.server_config import ServerConfiguration

        config = ServerConfiguration.get_server_config()

    # If no signal has an effective endpoint, then return early.
    if not any(
        [
            config.otel_exporter_otlp_traces_endpoint,
            config.otel_exporter_otlp_metrics_endpoint,
            config.otel_exporter_otlp_logs_endpoint,
        ]
    ):
        return

    try:
        from opentelemetry.sdk.resources import Resource

        resource = Resource.create(
            attributes=_get_otel_resource_attributes(config)
        )
    except ImportError:
        logger.debug(
            "OpenTelemetry SDK packages not installed — skipping "
            "instrumentation. Install the [otel] extra to enable."
        )
        return

    traces_configured = _configure_traces(
        endpoint=config.otel_exporter_otlp_traces_endpoint,
        resource=resource,
    )
    metrics_configured = _configure_metrics(
        endpoint=config.otel_exporter_otlp_metrics_endpoint,
        resource=resource,
    )
    if metrics_configured and config.is_pro_server:
        from opentelemetry import metrics

        _report_pro_identity(meter=metrics.get_meter(__name__))
    logs_configured = _configure_logs(
        endpoint=config.otel_exporter_otlp_logs_endpoint,
        resource=resource,
    )

    # If all the signals were enabled but none of the exports were configured, then warn.
    if not any([traces_configured, metrics_configured, logs_configured]):
        logger.warning(
            "OpenTelemetry endpoint is configured, but no telemetry signals "
            "could be initialized. Install the [otel] extra to enable."
        )
        return

    # Instrument other libraries
    if app is not None:
        _instrument_fastapi_app(app=app)
    _instrument_requests()

    _otel_configured = True

    logger.info(
        "OpenTelemetry instrumentation enabled — exporting to %s",
        config.otel_exporter_otlp_endpoint
        or "configured per-signal OTLP endpoints",
    )


def shutdown_otel() -> None:
    """Flush and shut down OpenTelemetry providers configured by ZenML."""
    global _otel_configured, _otel_log_handler

    # If OTel is not configured, return early.
    if (
        not _otel_configured
        and not _otel_log_handler
        and not _otel_providers
        and not _otel_uninstrument_callbacks
    ):
        return

    # Undo instrumentation in reverse registration order so dependent
    # instrumentation (if any) is removed before the lower-level providers it uses.
    for uninstrument in reversed(_otel_uninstrument_callbacks):
        try:
            uninstrument()
        except Exception:
            logger.exception(
                "Failed to uninstrument OpenTelemetry library cleanly."
            )
    # Empty the list of uninstrument callbacks.
    _otel_uninstrument_callbacks.clear()

    # Remove the OTel log handler from the root logger.
    if _otel_log_handler:
        root_logger = logging.getLogger()
        root_logger.removeHandler(_otel_log_handler)
        _otel_log_handler.close()
        _otel_log_handler = None

    # Shut down the OTel providers.
    for provider in reversed(_otel_providers):
        try:
            provider.shutdown()
        except Exception:
            logger.exception(
                "Failed to shut down OpenTelemetry provider cleanly."
            )
    # Empty the list of OTel providers.
    _otel_providers.clear()

    _otel_configured = False


@contextmanager
def otel_span(name: str) -> Generator[None, None, None]:
    """Create an OTel span when tracing is configured.

    Args:
        name: Name of the span.

    Yields:
        Control to the instrumented operation.
    """
    if not _otel_configured:
        yield
        return

    try:
        from opentelemetry import trace
    except ImportError:
        yield
        return

    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span(name):
        yield


def _get_otel_resource_attributes(
    config: "ServerConfiguration",
) -> dict[str, str]:
    """Build OpenTelemetry resource attributes for the ZenML server.

    Args:
        config: The ZenML server configuration.

    Returns:
        Resource attributes shared by all exported telemetry signals.
    """
    from zenml import __version__

    attributes: dict[str, str] = {
        "service.name": config.otel_service_name,
        "service.version": __version__,
        "deployment.environment.name": str(config.deployment_type),
    }

    metadata = config.metadata
    if organization_name := metadata.get("organization_name"):
        attributes["zenml.organization.name"] = organization_name
    if organization_id := metadata.get("organization_id"):
        attributes["zenml.organization.id"] = organization_id
    if workspace_name := metadata.get("workspace_name"):
        attributes["zenml.workspace.name"] = workspace_name
    if workspace_id := metadata.get("workspace_id"):
        attributes["zenml.workspace.id"] = workspace_id

    return attributes


def _configure_traces(endpoint: Optional[str], resource: "Resource") -> bool:
    """Configure OpenTelemetry trace export.

    Args:
        endpoint: OTLP/HTTP trace endpoint.
        resource: Resource attributes shared by all telemetry signals.

    Returns:
        True if trace export was configured, otherwise False.
    """
    if not endpoint:
        logger.debug("OpenTelemetry trace export is disabled.")
        return False

    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
        )
        trace.set_tracer_provider(tracer_provider)
        _otel_providers.append(tracer_provider)
        return True
    except Exception:
        logger.exception("Failed to configure OpenTelemetry trace export.")
        return False


def _configure_metrics(endpoint: Optional[str], resource: "Resource") -> bool:
    """Configure OpenTelemetry metric export.

    Args:
        endpoint: OTLP/HTTP metric endpoint.
        resource: Resource attributes shared by all telemetry signals.

    Returns:
        True if metric export was configured, otherwise False.
    """
    if not endpoint:
        logger.debug("OpenTelemetry metric export is disabled.")
        return False

    try:
        from opentelemetry import metrics
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import (
            PeriodicExportingMetricReader,
        )

        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=endpoint)
        )
        meter_provider = MeterProvider(
            resource=resource, metric_readers=[reader]
        )
        metrics.set_meter_provider(meter_provider)
        _otel_providers.append(meter_provider)
        return True
    except Exception:
        logger.exception("Failed to configure OpenTelemetry metric export.")
        return False


def _report_pro_identity(meter: "Meter") -> None:
    """Report the server's ZenML Pro identity as a metric.

    The resource attributes are fixed when the process starts, and a server
    deployed without its organization learns it after that. The metric is
    read at every export, so it carries the identity the server knows then.

    Args:
        meter: The meter to create the metric with.
    """
    try:
        meter.create_observable_gauge(
            name="zenml.workspace.info",
            callbacks=[_observe_pro_identity],
            description="The ZenML Pro organization and names of this "
            "workspace.",
        )
    except Exception:
        logger.exception(
            "Failed to report the ZenML Pro identity as a metric."
        )


def _observe_pro_identity(
    options: "CallbackOptions",
) -> Iterable["Observation"]:
    """Read the ZenML Pro identity the server knows now.

    Args:
        options: The options of the metric reader that asks.

    Returns:
        One observation with the workspace, its organization and their
        names, or none while the server does not know its organization.
    """
    from opentelemetry.metrics import Observation

    from zenml.zen_server.utils import zen_store

    try:
        pro_config = zen_store().get_pro_config()
    except Exception as e:
        logger.debug(f"Could not read the ZenML Pro identity: {e}")
        return []
    if pro_config.organization_id is None:
        return []
    return [
        Observation(
            1,
            {
                "zenml.workspace.id": str(pro_config.workspace_id),
                "zenml.workspace.name": pro_config.workspace_name or "",
                "zenml.organization.id": str(pro_config.organization_id),
                "zenml.organization.name": pro_config.organization_name or "",
            },
        )
    ]


def _configure_logs(
    endpoint: Optional[str],
    resource: "Resource",
) -> bool:
    """Configure OpenTelemetry log export.

    Args:
        endpoint: OTLP/HTTP log endpoint.
        resource: Resource attributes shared by all telemetry signals.

    Returns:
        True if log export was configured, otherwise False.
    """
    global _otel_log_handler

    if not endpoint:
        logger.debug("OpenTelemetry log export is disabled.")
        return False

    try:
        from opentelemetry._logs import set_logger_provider
        from opentelemetry.exporter.otlp.proto.http._log_exporter import (
            OTLPLogExporter,
        )
        from opentelemetry.instrumentation.logging.handler import (
            LoggingHandler,
        )
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint))
        )
        set_logger_provider(logger_provider)

        otel_handler = LoggingHandler(
            level=get_logging_level().value,
            logger_provider=logger_provider,
            log_code_attributes=True,
        )
        # Attach the ZenML filters that add structlog contextvars
        # and step name to the log record to the OTel handler.
        add_zenml_filters(otel_handler)

        # Attach the OTel handler to the root logger.
        # init_logging() attaches ZenML's console and log-storage handlers to
        # the root logger, and server startup configures uvicorn to propagate
        # there too. Attach OTel to the same logger so one logging pipeline
        # exports ZenML, uvicorn, and third-party records with the same filters.
        root_logger = logging.getLogger()
        root_logger.addHandler(otel_handler)

        _otel_log_handler = otel_handler
        _otel_providers.append(logger_provider)
        return True
    except Exception:
        logger.exception("Failed to configure OpenTelemetry log export.")
        return False


def _instrument_fastapi_app(app: "FastAPI") -> None:
    """Instrument a FastAPI application when OTel packages are present.

    Args:
        app: FastAPI application instance to instrument.
    """
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        # Exclude low-level ASGI send/receive event spans; the main request
        # span is enough for normal API tracing, and these add noise.
        # Ref: https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/fastapi/fastapi.html#request-response-hooks
        FastAPIInstrumentor.instrument_app(
            app,
            exclude_spans=["send", "receive"],
        )
        _otel_uninstrument_callbacks.append(
            lambda: FastAPIInstrumentor.uninstrument_app(app)
        )
    except ImportError:
        logger.debug(
            "OpenTelemetry FastAPI instrumentation package not installed. "
            "Install `opentelemetry-instrumentation-fastapi`."
        )


def _instrument_requests() -> None:
    """Instrument requests when OTel packages are present."""
    try:
        from opentelemetry.instrumentation.requests import RequestsInstrumentor

        requests_instrumentor = RequestsInstrumentor()
        requests_instrumentor.instrument()
        _otel_uninstrument_callbacks.append(requests_instrumentor.uninstrument)
    except ImportError:
        logger.debug(
            "OpenTelemetry requests instrumentation package not installed. "
            "Install `opentelemetry-instrumentation-requests`."
        )


def instrument_sqlalchemy_engine(engine: "Engine") -> None:
    """Instrument a SQLAlchemy engine when OTel is configured.

    Args:
        engine: SQLAlchemy engine to instrument.
    """
    if not _otel_configured:
        return

    try:
        from opentelemetry.instrumentation.sqlalchemy import (
            SQLAlchemyInstrumentor,
        )

        sqlalchemy_instrumentor = SQLAlchemyInstrumentor()
        sqlalchemy_instrumentor.instrument(engine=engine)
        _otel_uninstrument_callbacks.append(
            sqlalchemy_instrumentor.uninstrument
        )
    except ImportError:
        logger.debug(
            "OpenTelemetry SQLAlchemy instrumentation package not installed. "
            "Install `opentelemetry-instrumentation-sqlalchemy`."
        )
    except Exception:
        logger.exception("Failed to instrument SQLAlchemy with OpenTelemetry.")
