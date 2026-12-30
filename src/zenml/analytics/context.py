#  Copyright (c) ZenML GmbH 2023. All Rights Reserved.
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
"""The analytics module of ZenML.

This module is based on the 'analytics-python' package created by Segment.
The base functionalities are adapted to work with the ZenML analytics server.
"""

import locale
from types import TracebackType
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type, Union
from uuid import UUID

from zenml import __version__
from zenml.analytics.client import default_client
from zenml.analytics.utils import is_analytics_disabled_internally
from zenml.constants import (
    ENV_ZENML_SERVER,
    handle_bool_env_var,
)
from zenml.environment import Environment, get_environment
from zenml.logger import get_logger
from zenml.utils.time_utils import utc_now_tz_aware

if TYPE_CHECKING:
    from zenml.analytics.enums import AnalyticsEvent
    from zenml.models import (
        ServerDatabaseType,
        ServerDeploymentType,
    )

Json = Union[Dict[str, Any], List[Any], str, int, float, bool, None]

logger = get_logger(__name__)


def build_analytics_properties(
    *,
    user_id: UUID,
    client_id: Optional[UUID],
    server_id: Optional[UUID],
    deployment_type: Any,
    database_type: Any,
    executed_by_service_account: Optional[bool],
    external_user_id: Optional[UUID] = None,
    external_server_id: Optional[UUID] = None,
    server_metadata: Optional[Dict[str, str]] = None,
    project_id: Optional[Union[UUID, str]] = None,
    properties: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build standard analytics properties shared by core and MCP events.

    Args:
        user_id: The active ZenML user ID.
        client_id: The local client ID, or None when running on a server.
        server_id: The connected ZenML server ID.
        deployment_type: The server deployment type.
        database_type: The server database type.
        executed_by_service_account: Whether the active user is a service
            account.
        external_user_id: External user ID, if any.
        external_server_id: External server ID, if any.
        server_metadata: Server metadata key-value pairs to merge, if any.
        project_id: Active project ID, if any.
        properties: Existing event-specific properties to merge with.

    Returns:
        Merged analytics properties with UUID values converted to strings.
    """
    result: Dict[str, Any] = dict(properties) if properties is not None else {}
    result.update(Environment.get_system_info())
    result.update(
        {
            "environment": get_environment(),
            "python_version": Environment.python_version(),
            "version": __version__,
            "client_id": str(client_id),
            "user_id": str(user_id),
            "server_id": str(server_id),
            "deployment_type": str(deployment_type),
            "database_type": str(database_type),
            "executed_by_service_account": executed_by_service_account,
        }
    )

    try:
        # Timezone as tzdata
        tz = utc_now_tz_aware().astimezone().tzname()
        if tz is not None:
            result.update({"timezone": tz})

        # Language code such as "en_DE"
        language_code, _ = locale.getlocale()
        if language_code is not None:
            result.update({"locale": language_code})
    except Exception:
        pass

    if external_user_id:
        result["external_user_id"] = external_user_id

    if external_server_id:
        result["external_server_id"] = external_server_id

    if server_metadata:
        result.update(server_metadata)

    if project_id:
        result.setdefault("project_id", str(project_id))

    for k, v in result.items():
        if isinstance(v, UUID):
            result[k] = str(v)

    return result


class AnalyticsContext:
    """Client class for ZenML Analytics v2."""

    def __init__(self) -> None:
        """Initialization.

        Use this as a context manager to ensure that analytics are initialized
        properly, only tracked when configured to do so and that any errors
        are handled gracefully.
        """
        self.analytics_opt_in: bool = False

        self.user_id: Optional[UUID] = None
        self.external_user_id: Optional[UUID] = None
        self.executed_by_service_account: Optional[bool] = None
        self.client_id: Optional[UUID] = None
        self.server_id: Optional[UUID] = None
        self.external_server_id: Optional[UUID] = None
        self.server_metadata: Optional[Dict[str, str]] = None

        self.database_type: Optional["ServerDatabaseType"] = None
        self.deployment_type: Optional["ServerDeploymentType"] = None

    def __enter__(self) -> "AnalyticsContext":
        """Enter analytics context manager.

        Returns:
            The analytics context.
        """
        if is_analytics_disabled_internally():
            self.analytics_opt_in = False
            return self

        # Fetch the analytics opt-in setting
        from zenml.config.global_config import GlobalConfiguration

        try:
            gc = GlobalConfiguration()

            if not gc.is_initialized:
                # If the global configuration is not initialized, using the
                # zen store can lead to multiple initialization issues, because
                # the analytics are triggered during the initialization of the
                # zen store.
                return self

            store_info = gc.zen_store.get_store_info()

            # For local ZenML servers, we always use the client's analytics
            # opt-in configuration.
            if self.in_server and not store_info.is_local():
                self.analytics_opt_in = store_info.analytics_enabled
            else:
                self.analytics_opt_in = gc.analytics_opt_in

            if not self.analytics_opt_in:
                return self

            # Fetch the `user_id`
            if self.in_server:
                from zenml.zen_server.utils import (
                    get_auth_context,
                    server_config,
                )

                # If the code is running on the server, use the auth context.
                auth_context = get_auth_context()
                if auth_context is not None:
                    self.user_id = auth_context.user.id
                    self.executed_by_service_account = (
                        auth_context.user.is_service_account
                    )
                    self.external_user_id = auth_context.user.external_user_id

                self.external_server_id = server_config().external_server_id
                self.project_id = None
            else:
                from zenml.client import Client

                # If the code is running on the client, use the default user.
                active_user = gc.zen_store.get_user()
                self.user_id = active_user.id
                self.executed_by_service_account = (
                    active_user.is_service_account
                )
                self.external_user_id = active_user.external_user_id
                self.project_id = Client().active_project.id

            # Fetch the `client_id`
            if self.in_server:
                # If the code is running on the server, there is no client id.
                self.client_id = None
            else:
                # If the code is running on the client, attach the client id.
                self.client_id = gc.user_id

            self.server_id = store_info.id
            self.deployment_type = store_info.deployment_type
            self.database_type = store_info.database_type
            self.server_metadata = store_info.metadata
        except Exception as e:
            self.analytics_opt_in = False
            logger.debug(f"Analytics initialization failed: {e}")

        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> bool:
        """Exit context manager.

        Args:
            exc_type: Exception type.
            exc_val: Exception value.
            exc_tb: Exception traceback.

        Returns:
            True.
        """
        if exc_val is not None:
            logger.debug(f"Sending telemetry data failed: {exc_val}")

        return True

    @property
    def in_server(self) -> bool:
        """Flag to check whether the code is running in a ZenML server.

        Returns:
            True if running in a server, False otherwise.
        """
        return handle_bool_env_var(ENV_ZENML_SERVER)

    def identify(self, traits: Optional[Dict[str, Any]] = None) -> bool:
        """Identify the user through segment.

        Args:
            traits: Traits of the user.

        Returns:
            True if tracking information was sent, False otherwise.
        """
        success = False
        if self.analytics_opt_in and self.user_id is not None:
            success, _ = default_client.identify(
                user_id=self.user_id,
                traits=traits,
            )

        return success

    def alias(self, user_id: UUID, previous_id: UUID) -> bool:
        """Alias user IDs.

        Args:
            user_id: The user ID.
            previous_id: Previous ID for the alias.

        Returns:
            True if alias information was sent, False otherwise.
        """
        success = False
        if self.analytics_opt_in:
            success, _ = default_client.alias(
                user_id=user_id,
                previous_id=previous_id,
            )

        return success

    def group(
        self,
        group_id: UUID,
        traits: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Group the user.

        Args:
            group_id: Group ID.
            traits: Traits of the group.

        Returns:
            True if tracking information was sent, False otherwise.
        """
        success = False
        if self.analytics_opt_in and self.user_id is not None:
            success, _ = default_client.group(
                user_id=self.user_id,
                group_id=group_id,
                traits=traits or {},
            )

        return success

    def track(
        self,
        event: "Union[AnalyticsEvent, str]",
        properties: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Track an event.

        Args:
            event: Event to track. Can be an AnalyticsEvent enum member
                or an arbitrary string for downstream consumers that
                define their own event names.
            properties: Event properties.

        Returns:
            True if tracking information was sent, False otherwise.
        """
        from zenml.analytics.enums import AnalyticsEvent

        if properties is None:
            properties = {}

        event_value = (
            event.value if isinstance(event, AnalyticsEvent) else event
        )
        if (
            not self.analytics_opt_in
            and event_value
            not in {
                AnalyticsEvent.OPT_OUT_ANALYTICS.value,
                AnalyticsEvent.OPT_IN_ANALYTICS.value,
            }
            or self.user_id is None
        ):
            return False

        properties = build_analytics_properties(
            user_id=self.user_id,
            client_id=self.client_id,
            server_id=self.server_id,
            deployment_type=self.deployment_type,
            database_type=self.database_type,
            executed_by_service_account=self.executed_by_service_account,
            external_user_id=self.external_user_id,
            external_server_id=self.external_server_id,
            server_metadata=self.server_metadata,
            project_id=self.project_id,
            properties=properties,
        )

        success, _ = default_client.track(
            user_id=self.user_id,
            event=event,
            properties=properties,
        )

        logger.debug(
            f"Sending analytics: User: {self.user_id}, Event: {event}, "
            f"Metadata: {properties}"
        )

        return success
