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
"""Best-effort, non-blocking analytics for the local `zenml mcp` server.

Keyed by the connected ZenML user (matching ZenML's own client analytics and
zenml-io/mcp-zenml#119) and routed through the ZenML Analytics Server under
``SourceContextTypes.MCP``.

Events are sent only when:
- ZenML's analytics opt-in is enabled (``GlobalConfiguration().analytics_opt_in``),
- the connected ZenML server has analytics enabled (local servers follow the
  install's setting),
- debug mode (``ZENML_DEBUG``) and internal analytics disabling are not active,
  and
- legacy ``mcp-zenml`` opt-out env vars (``ZENML_MCP_DISABLE_ANALYTICS`` /
  ``ZENML_MCP_ANALYTICS_ENABLED``) have not turned MCP analytics off.
"""

import logging
import os
import queue
import threading
import time
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)
from uuid import UUID, uuid4

from zenml import __version__
from zenml.analytics import source_context
from zenml.analytics.client import format_track_event
from zenml.analytics.context import build_analytics_properties
from zenml.analytics.enums import AnalyticsEvent
from zenml.analytics.request import post as post_analytics_batch
from zenml.analytics.utils import is_analytics_disabled_internally
from zenml.config.global_config import GlobalConfiguration
from zenml.constants import (
    ENV_ZENML_DEBUG,
    ENV_ZENML_MCP_ANALYTICS_ENABLED,
    ENV_ZENML_MCP_DISABLE_ANALYTICS,
    handle_bool_env_var,
)
from zenml.enums import SourceContextTypes
from zenml.zen_stores.rest_zen_store import RestZenStore

if TYPE_CHECKING:
    from zenml_mcp.server import ToolCallEvent

logger = logging.getLogger(__name__)

_ALLOWED_SERVER_METADATA_KEYS = ("organization_id", "workspace_id")

_MAX_QUEUE_SIZE = 100
_MAX_BATCH_SIZE = 20
_MAX_STRING_LENGTH = 128
_POST_TIMEOUT_S = 2
_SHUTDOWN_JOIN_TIMEOUT_S = 2.0
_WORKER_POLL_INTERVAL_S = 0.05

_TRUTHY = frozenset({"1", "true", "yes"})
_FALSY = frozenset({"0", "false", "no"})


def _is_mcp_analytics_opted_out_by_env() -> bool:
    """Whether legacy `mcp-zenml` opt-out env vars disable MCP analytics.

    Returns:
        True if MCP analytics are explicitly disabled via environment variables.
    """
    disable_value = (
        os.environ.get(ENV_ZENML_MCP_DISABLE_ANALYTICS, "").strip().lower()
    )
    if disable_value in _TRUTHY:
        return True
    enabled_value = (
        os.environ.get(ENV_ZENML_MCP_ANALYTICS_ENABLED, "").strip().lower()
    )
    return enabled_value in _FALSY


def _bounded_str(value: Optional[str]) -> Optional[str]:
    """Return a trimmed, length-capped string, or None when empty.

    Args:
        value: Input string or None.

    Returns:
        Bounded non-empty string, or None.
    """
    if not value:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    return trimmed[:_MAX_STRING_LENGTH]


def _uuid_str(value: Optional[str]) -> Optional[str]:
    """Return canonical UUID text when `value` parses as a UUID, else None.

    Args:
        value: Candidate project identifier (UUID or name).

    Returns:
        Canonical UUID string, or None.
    """
    if not value:
        return None
    try:
        return str(UUID(value))
    except (ValueError, TypeError):
        return None


def _allowed_server_metadata(
    metadata: Optional[Mapping[str, str]],
) -> Dict[str, str]:
    """Copy only allowlisted server metadata IDs (never names or arbitrary keys).

    Args:
        metadata: Server metadata dictionary from `/info`, if any.

    Returns:
        Dictionary containing only allowlisted non-empty ID entries.
    """
    if not metadata:
        return {}
    allowed: Dict[str, str] = {}
    for key in _ALLOWED_SERVER_METADATA_KEYS:
        value = metadata.get(key)
        if value:
            allowed[key] = value
    return allowed


def _parse_user_identity(
    current_user: Mapping[str, Any],
) -> Tuple[UUID, bool, Optional[UUID]]:
    """Extract analytics identity fields from a `/current-user` JSON payload.

    Args:
        current_user: Raw JSON dictionary returned by `GET /current-user`.

    Returns:
        Tuple of ``(user_id, is_service_account, external_user_id)``.
    """
    user_id = UUID(str(current_user["id"]))
    body = current_user.get("body")
    is_service_account = (
        bool(body.get("is_service_account", False))
        if isinstance(body, Mapping)
        else False
    )
    metadata = current_user.get("metadata")
    raw_external = (
        metadata.get("external_user_id")
        if isinstance(metadata, Mapping)
        else None
    )
    external_user_id = UUID(str(raw_external)) if raw_external else None
    return user_id, is_service_account, external_user_id


def _default_sender(batch: List[str]) -> None:
    """Send a JSON batch to the ZenML Analytics Server under the MCP context.

    Args:
        batch: JSON-encoded event payloads.
    """
    token = source_context.set(SourceContextTypes.MCP)
    try:
        post_analytics_batch(batch=batch, timeout=_POST_TIMEOUT_S)
    finally:
        source_context.reset(token)


class MCPAnalyticsSession:
    """Non-blocking analytics session for one `zenml mcp` run.

    Resolves the connected ZenML user and server once at startup and delivers
    events on a daemon worker thread so analytics never block the MCP stdio
    event loop or affect tool execution.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        user_id: Optional[UUID] = None,
        base_properties: Optional[Dict[str, Any]] = None,
        sender: Optional[Callable[[List[str]], None]] = None,
        queue_size: int = _MAX_QUEUE_SIZE,
    ) -> None:
        """Initialize an analytics session.

        Args:
            enabled: Whether events should be emitted.
            user_id: Connected ZenML user ID used to key events.
            base_properties: Identity and environment properties attached to
                every event.
            sender: Callable delivering batches of JSON payloads; defaults to
                posting to the ZenML Analytics Server.
            queue_size: Maximum queued events before new events are dropped.
        """
        self._enabled = enabled and user_id is not None
        self._user_id = user_id
        self._base_properties: Dict[str, Any] = dict(base_properties or {})
        self._sender = sender or _default_sender
        self._started_at = time.monotonic()
        self._started = False
        self._closed = False

        self._stats_lock = threading.Lock()
        self._tool_call_count = 0
        self._tools_used: Set[str] = set()
        self._mcp_client_name: Optional[str] = None
        self._mcp_client_version: Optional[str] = None

        self._queue: Optional["queue.Queue[Optional[str]]"] = None
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        if self._enabled:
            self._queue = queue.Queue(maxsize=queue_size)
            self._worker = threading.Thread(
                target=self._run_worker,
                name="zenml-mcp-analytics",
                daemon=True,
            )
            self._worker.start()

    @property
    def enabled(self) -> bool:
        """Whether this session emits analytics events.

        Returns:
            True when analytics are enabled for this session.
        """
        return self._enabled

    @classmethod
    def disabled(cls) -> "MCPAnalyticsSession":
        """Create a no-op analytics session.

        Returns:
            A disabled session that starts no worker thread.
        """
        return cls(enabled=False)

    @classmethod
    def from_store(
        cls,
        store: RestZenStore,
        *,
        read_only: bool,
        project: Optional[str] = None,
        current_user: Optional[Mapping[str, Any]] = None,
        sender: Optional[Callable[[List[str]], None]] = None,
    ) -> "MCPAnalyticsSession":
        """Build a session from the connected REST store and global config.

        Best-effort: any failure while reading configuration, server info, or
        user identity returns a disabled session rather than blocking startup.

        Args:
            store: Connected ZenML REST store.
            read_only: Whether `zenml mcp` runs with `--read-only`.
            project: Selected project ID or name for the session, if any.
            current_user: Optional raw `/current-user` response already fetched
                during server startup, avoiding an extra request.
            sender: Optional batch sender override for testing.

        Returns:
            An enabled session when both local and server opt-in allow it,
            otherwise a disabled session.
        """
        if (
            is_analytics_disabled_internally()
            or handle_bool_env_var(ENV_ZENML_DEBUG, default=False)
            or _is_mcp_analytics_opted_out_by_env()
        ):
            return cls.disabled()

        try:
            gc = GlobalConfiguration()
            if not gc.analytics_opt_in:
                return cls.disabled()

            store_info = store.get_store_info()
            # zenml-io/mcp-zenml#119: respect a remote server admin turning
            # analytics off; local servers follow the install's opt-in setting.
            if not (store_info.analytics_enabled or store_info.is_local()):
                return cls.disabled()

            if current_user is not None:
                (
                    user_id,
                    is_service_account,
                    external_user_id,
                ) = _parse_user_identity(current_user)
            else:
                active_user = store.get_user()
                user_id = active_user.id
                is_service_account = active_user.is_service_account
                external_user_id = active_user.external_user_id

            properties = build_analytics_properties(
                user_id=user_id,
                client_id=gc.user_id,
                server_id=store_info.id,
                deployment_type=store_info.deployment_type,
                database_type=store_info.database_type,
                executed_by_service_account=is_service_account,
                external_user_id=external_user_id,
                server_metadata=_allowed_server_metadata(store_info.metadata),
                project_id=_uuid_str(project),
            )
            properties.update(
                {
                    "server_version": __version__,
                    "is_service_account": is_service_account,
                    "session_id": str(uuid4()),
                    "transport": "stdio",
                    "read_only": read_only,
                }
            )
            if store_info.version:
                properties["zenml_server_version"] = store_info.version

            return cls(
                enabled=True,
                user_id=user_id,
                base_properties=properties,
                sender=sender,
            )
        except Exception as error:
            logger.debug(
                "Skipping MCP analytics initialization: %s",
                type(error).__name__,
            )
            return cls.disabled()

    def record_server_started(self) -> None:
        """Emit the server startup event once."""
        if not self._enabled or self._started or self._closed:
            return
        self._started = True
        self._enqueue(
            AnalyticsEvent.MCP_SERVER_STARTED,
            {"event_success": True},
        )

    def record_tool_call(self, event: "ToolCallEvent") -> None:
        """Emit metadata for one completed tool call.

        Args:
            event: Metadata collected by `zenml_mcp.server`.
        """
        if not self._enabled or self._closed:
            return
        try:
            client_name = _bounded_str(event.client_name)
            client_version = _bounded_str(event.client_version)

            with self._stats_lock:
                self._tool_call_count += 1
                self._tools_used.add(event.tool_name)
                if client_name and not self._mcp_client_name:
                    self._mcp_client_name = client_name
                if client_version and not self._mcp_client_version:
                    self._mcp_client_version = client_version
                resolved_name = client_name or self._mcp_client_name
                resolved_version = client_version or self._mcp_client_version

            properties: Dict[str, Any] = {
                "tool_name": event.tool_name,
                "success": event.success,
                "event_success": event.success,
                "duration_ms": event.duration_ms,
            }
            if event.error_kind:
                properties["error_type"] = event.error_kind
            if event.resource_type:
                properties["resource_type"] = event.resource_type
            if event.action:
                properties["action"] = event.action
            if resolved_name:
                properties["mcp_client_name"] = resolved_name
            if resolved_version:
                properties["mcp_client_version"] = resolved_version

            self._enqueue(AnalyticsEvent.MCP_TOOL_CALLED, properties)
        except Exception:
            logger.debug("Failed to record MCP tool analytics", exc_info=True)

    def close(self, timeout: float = _SHUTDOWN_JOIN_TIMEOUT_S) -> None:
        """Emit the shutdown summary and drain queued events within `timeout`.

        Args:
            timeout: Maximum seconds to wait for the background sender thread.
        """
        if not self._enabled or self._closed:
            return
        self._closed = True
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            if self._started:
                with self._stats_lock:
                    total_calls = self._tool_call_count
                    unique_tools = len(self._tools_used)
                    client_name = self._mcp_client_name
                    client_version = self._mcp_client_version

                properties: Dict[str, Any] = {
                    "event_success": True,
                    "uptime_seconds": round(
                        time.monotonic() - self._started_at, 2
                    ),
                    "total_tool_calls": total_calls,
                    "unique_tools_used": unique_tools,
                }
                if client_name:
                    properties["mcp_client_name"] = client_name
                if client_version:
                    properties["mcp_client_version"] = client_version

                self._enqueue(
                    AnalyticsEvent.MCP_SERVER_SHUTDOWN,
                    properties,
                    allow_when_closed=True,
                    timeout=max(0.0, deadline - time.monotonic()),
                )

            self._stop_event.set()
            if self._queue is not None:
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass
            if self._worker is not None:
                self._worker.join(
                    timeout=max(0.0, deadline - time.monotonic())
                )
        except Exception:
            logger.debug("Failed to flush MCP analytics", exc_info=True)

    def _enqueue(
        self,
        event: AnalyticsEvent,
        properties: Dict[str, Any],
        *,
        allow_when_closed: bool = False,
        timeout: Optional[float] = None,
    ) -> None:
        if (
            not self._enabled
            or self._queue is None
            or self._user_id is None
            or (self._closed and not allow_when_closed)
        ):
            return
        merged = {**self._base_properties, **properties}
        payload = format_track_event(
            user_id=self._user_id,
            event=event,
            properties=merged,
        )
        try:
            if timeout is not None and timeout > 0:
                self._queue.put(payload, timeout=timeout)
            else:
                self._queue.put_nowait(payload)
        except queue.Full:
            logger.debug("Dropped MCP analytics event: queue full")

    def _run_worker(self) -> None:
        assert self._queue is not None
        while True:
            if self._stop_event.is_set():
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    return
            else:
                try:
                    item = self._queue.get(timeout=_WORKER_POLL_INTERVAL_S)
                except queue.Empty:
                    continue
            if item is None:
                return
            batch = [item]
            stop = False
            while len(batch) < _MAX_BATCH_SIZE:
                try:
                    next_item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if next_item is None:
                    stop = True
                    break
                batch.append(next_item)
            try:
                self._sender(batch)
            except Exception as error:
                logger.debug(
                    "Sending MCP analytics failed: %s", type(error).__name__
                )
            if stop:
                return
