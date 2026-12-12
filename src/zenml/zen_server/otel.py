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
import threading
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any, Callable, Generator, Optional

from zenml.constants import OTEL_LEARNED_IDENTITY_REFRESH_INTERVAL_SECONDS
from zenml.logger import add_zenml_filters, get_logger, get_logging_level

if TYPE_CHECKING:
    from fastapi import FastAPI
    from opentelemetry.sdk.resources import Resource
    from sqlalchemy import Engine

    from zenml.config.server_config import ServerConfiguration
    from zenml.models import ProWorkspaceIdentity

logger = get_logger(__name__)

_otel_configured = False
_otel_log_handler: Optional[logging.Handler] = None

# list of OTel providers, logger, tracer, meter, to shutdown on server exit.
_otel_providers: list[Any] = []

# list of callbacks to uninstrument the libraries when we shutdown OTel.
_otel_uninstrument_callbacks: list[Callable[[], None]] = []


class _LearnedIdentity:
    """Identity attributes a ZenML Pro server learned while running.

    Telemetry names the attributes held here, so sending it never reads the
    store. They change when this process learns the identity, and when it
    reads what another process of the workspace stored.
    """

    def __init__(self) -> None:
        self.attributes: dict[str, str] = {}
        self._lock = threading.Lock()
        self._started = 0
        self._published = 0
        self._stopped = threading.Event()

    def _start(self) -> int:
        """Order a new set of attributes after all the ones before it.

        Returns:
            The place of the new attributes in that order.
        """
        with self._lock:
            self._started += 1
            return self._started

    def _publish(self, started: int, metadata: dict[str, str]) -> None:
        """Replace the attributes, unless newer ones replaced them already.

        A read of the store can take long, and the lock is never held for
        it. So a read that started before this process learned a new
        identity can end after it, and is dropped here.

        Args:
            started: The place of the new attributes, from `_start`.
            metadata: Server metadata with the identity to name.
        """
        with self._lock:
            if started > self._published:
                self._published = started
                self.attributes = _get_identity_attributes(metadata)

    def learn(self, identity: "ProWorkspaceIdentity") -> None:
        """Name the identity this process just learned, without a read.

        Args:
            identity: The identity the ZenML Pro API reported.
        """
        metadata = {
            key: str(value) for key, value in identity.model_dump().items()
        }
        self._publish(self._start(), metadata)

    def read(self) -> None:
        """Name the identity the store holds.

        The attributes stay as they are while the store cannot be read.
        """
        from zenml.zen_server.utils import zen_store

        started = self._start()
        metadata: dict[str, str] = {}
        try:
            zen_store().get_pro_config().publish_identity(metadata)
        except Exception:
            logger.debug(
                "Failed to read the ZenML Pro identity for OpenTelemetry.",
                exc_info=True,
            )
            return
        self._publish(started, metadata)

    def start_reading(self) -> None:
        """Start reading the store at a fixed interval.

        Any process of the workspace can store a new identity, and every
        process names it in its own telemetry.
        """

        def read() -> None:
            with ExitStack() as stack:
                try:
                    from opentelemetry.instrumentation.utils import (
                        suppress_instrumentation,
                    )

                    # No request is behind this read, so its database spans
                    # would start traces of their own.
                    stack.enter_context(suppress_instrumentation())
                except ImportError:
                    pass
                while not self._stopped.wait(
                    OTEL_LEARNED_IDENTITY_REFRESH_INTERVAL_SECONDS
                ):
                    self.read()

        try:
            threading.Thread(
                target=read, name="zenml-otel-learned-identity", daemon=True
            ).start()
        except RuntimeError:
            logger.exception(
                "Failed to start reading the ZenML Pro identity for "
                "OpenTelemetry."
            )

    def stop_reading(self) -> None:
        """Stop reading the store at a fixed interval."""
        self._stopped.set()


# Set on a ZenML Pro server deployed without its organization, None on any
# other server.
_otel_learned_identity: Optional[_LearnedIdentity] = None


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
    global _otel_configured, _otel_learned_identity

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
        resource = _create_resource(config)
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
        _otel_learned_identity = None
        return

    # Instrument other libraries
    if app is not None:
        _instrument_fastapi_app(app=app)
    _instrument_requests()

    _otel_configured = True
    if _otel_learned_identity is not None:
        _otel_learned_identity.start_reading()

    logger.info(
        "OpenTelemetry instrumentation enabled — exporting to %s",
        config.otel_exporter_otlp_endpoint
        or "configured per-signal OTLP endpoints",
    )


def shutdown_otel() -> None:
    """Flush and shut down OpenTelemetry providers configured by ZenML."""
    global _otel_configured, _otel_log_handler, _otel_learned_identity

    # If OTel is not configured, return early.
    if (
        not _otel_configured
        and not _otel_log_handler
        and not _otel_providers
        and not _otel_uninstrument_callbacks
        and _otel_learned_identity is None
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

    # After the providers, whose last export still names the identity.
    if _otel_learned_identity is not None:
        _otel_learned_identity.stop_reading()
        _otel_learned_identity = None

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

    attributes.update(_get_identity_attributes(config.metadata))
    return attributes


def _get_identity_attributes(metadata: dict[str, str]) -> dict[str, str]:
    """Build the resource attributes that name the workspace and its owner.

    Args:
        metadata: Server metadata, with the identity the server publishes.

    Returns:
        The attributes for the identity values the metadata has.
    """
    attributes: dict[str, str] = {}
    if organization_name := metadata.get("organization_name"):
        attributes["zenml.organization.name"] = organization_name
    if organization_id := metadata.get("organization_id"):
        attributes["zenml.organization.id"] = organization_id
    if workspace_name := metadata.get("workspace_name"):
        attributes["zenml.workspace.name"] = workspace_name
    if workspace_id := metadata.get("workspace_id"):
        attributes["zenml.workspace.id"] = workspace_id

    return attributes


def publish_learned_identity(identity: "ProWorkspaceIdentity") -> None:
    """Name the ZenML Pro identity this process just learned in telemetry.

    Only a ZenML Pro server deployed without its organization names one.

    Args:
        identity: The identity the ZenML Pro API reported.
    """
    learned = _otel_learned_identity
    if learned is not None:
        learned.learn(identity)


def refresh_learned_identity() -> None:
    """Name the ZenML Pro identity the store holds in telemetry.

    Only a ZenML Pro server deployed without its organization names one.
    """
    learned = _otel_learned_identity
    if learned is not None:
        learned.read()


def _create_resource(config: "ServerConfiguration") -> "Resource":
    """Create the resource that describes this server in its telemetry.

    A ZenML Pro server deployed without its organization learns it while it
    runs. Its resource names the identity last learned or read, so every
    trace, metric and log sent after that names the organization. Sending
    telemetry never reads the store: the read logs, and those logs would be
    sent too.

    Args:
        config: The ZenML server configuration.

    Returns:
        The resource shared by all exported telemetry signals.
    """
    global _otel_learned_identity

    from opentelemetry.sdk.resources import Attributes, Resource

    resource = Resource.create(
        attributes=_get_otel_resource_attributes(config)
    )
    if not config.is_pro_server or "organization_id" in config.metadata:
        return resource

    learned = _otel_learned_identity = _LearnedIdentity()

    class LearnedIdentityResource(Resource):
        @property
        def attributes(self) -> Attributes:
            return {**super().attributes, **learned.attributes}

    return LearnedIdentityResource(resource.attributes, resource.schema_url)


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
