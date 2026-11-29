#  Copyright (c) ZenML GmbH 2022. All Rights Reserved.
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
"""SQL Zen Store implementation."""

from contextlib import contextmanager, nullcontext

from zenml.dispatcher import EventDispatcher, PipelineRunStatusUpdate
from zenml.models.v2.core.step_run import StepHeartbeatResponse
from zenml.utils.pydantic_utils import before_validator_handler
from zenml.zen_stores.migrations.backup.base import BaseDatabaseBackupEngine
from zenml.zen_stores.resource_pools.store_interface import (
    ResourcePoolsSQLStoreInterface,
)

try:
    import sqlalchemy  # noqa
except ImportError:
    raise ImportError(
        "It seems like you've installed the `zenml` package without the "
        "`local` extra, but are trying to use ZenML with a local database.\n"
        "* If you want to use ZenML in a local setup, please install "
        "`zenml[local]` instead, e.g. using `pip install 'zenml[local]'`\n"
        "* If you want to connect to a server, run `zenml login`"
    ) from None

import base64
import gzip
import hashlib
import inspect
import json
import logging
import math
import os
import random
import re
import secrets
import sys
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Collection,
    ContextManager,
    Dict,
    ForwardRef,
    Iterator,
    List,
    Literal,
    NoReturn,
    Optional,
    Sequence,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
    get_origin,
    overload,
)
from uuid import UUID

from packaging import version
from pydantic import (
    ConfigDict,
    Field,
    SerializeAsAny,
    field_validator,
    model_validator,
)
from pymysql.constants import ER
from sqlalchemy import (
    QueuePool,
    Table,
    event,
    func,
    text,
    update,
)
from sqlalchemy.dialects.mysql.base import MySQLDialect
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import ArgumentError, IntegrityError, OperationalError
from sqlalchemy.orm import (
    Mapped,
    aliased,
    load_only,
    noload,
    selectinload,
)
from sqlalchemy.orm.attributes import instance_state
from sqlalchemy.sql.base import ExecutableOption
from sqlalchemy.util import immutabledict
from sqlmodel import Session as SqlModelSession

# Important to note: The select function of SQLModel works slightly differently
# from the select function of sqlalchemy. If you input only one entity on the
# select function of SQLModel, it automatically maps it to a SelectOfScalar.
# As a result, it will not return a tuple as a result, but the first entity in
# the tuple. While this is convenient in most cases, in unique cases like using
# the "add_columns" functionality, one might encounter unexpected results.
from sqlmodel import (
    SQLModel,
    and_,
    col,
    create_engine,
    delete,
    desc,
    or_,
    select,
)
from sqlmodel.sql.expression import Select, SelectOfScalar

from zenml.analytics import track
from zenml.analytics.context import AnalyticsContext
from zenml.analytics.enums import AnalyticsEvent
from zenml.analytics.utils import (
    analytics_disabler,
    track_decorator,
    track_handler,
)
from zenml.config.global_config import GlobalConfiguration
from zenml.config.pipeline_configurations import PipelineConfiguration
from zenml.config.pipeline_run_configuration import (
    PipelineRunConfiguration,
    ReplayRunConfiguration,
)
from zenml.config.secrets_store_config import SecretsStoreConfiguration
from zenml.config.server_config import ServerConfiguration
from zenml.config.source import Source
from zenml.config.step_configurations import StepConfiguration, StepSpec
from zenml.config.store_config import StoreConfiguration
from zenml.constants import (
    DEFAULT_PASSWORD,
    DEFAULT_STACK_AND_COMPONENT_NAME,
    DEFAULT_USERNAME,
    ENV_ZENML_DEFAULT_USER_NAME,
    ENV_ZENML_DEFAULT_USER_PASSWORD,
    ENV_ZENML_DISABLE_DATABASE_MIGRATION,
    ENV_ZENML_SERVER,
    FINISHED_ONBOARDING_SURVEY_KEY,
    MAX_RETRIES_FOR_PAYLOAD_CREATION,
    MAX_RETRIES_FOR_VERSIONED_ENTITY_CREATION,
    MEDIUMBLOB_MAX_LENGTH,
    SQL_STORE_BACKUP_DIRECTORY_NAME,
    TEXT_FIELD_MAX_LENGTH,
    handle_bool_env_var,
    is_false_string_value,
    is_true_string_value,
)
from zenml.enums import (
    ArtifactSaveType,
    AuthScheme,
    DatabaseBackupStrategy,
    DeploymentStatus,
    ExecutionMode,
    ExecutionStatus,
    LoggingLevels,
    MetadataResourceTypes,
    ModelStages,
    OnboardingStep,
    ResourceRequestReclaimTolerance,
    ResourceRequestRuntimeState,
    ResourceRequestStatus,
    RunWaitConditionLeaseMode,
    RunWaitConditionResolution,
    RunWaitConditionStatus,
    SecretResourceTypes,
    SecretsStoreType,
    SQLDatabaseAuthMode,
    StackComponentType,
    StackDeploymentProvider,
    StepRunInputArtifactType,
    StepRuntime,
    StoreType,
    TaggableResourceTypes,
    TriggerType,
    VisualizationResourceTypes,
)
from zenml.exceptions import (
    ApiTransactionResultTooLargeError,
    AuthorizationException,
    BackupSecretsStoreNotConfiguredError,
    EntityCreationError,
    EntityExistsError,
    IllegalOperationError,
    SecretsStoreNotConfiguredError,
)
from zenml.io import fileio
from zenml.logger import ZenMLConsoleHandler, get_logger, get_logging_level
from zenml.metadata.metadata_types import get_metadata_type
from zenml.models import (
    TRIGGER_RETURN_TYPE_UNION,
    APIKeyFilter,
    APIKeyInternalResponse,
    APIKeyInternalUpdate,
    APIKeyRequest,
    APIKeyResponse,
    APIKeyRotateRequest,
    APIKeyUpdate,
    ApiTransactionRequest,
    ApiTransactionResponse,
    ApiTransactionUpdate,
    ArtifactFilter,
    ArtifactRequest,
    ArtifactResponse,
    ArtifactUpdate,
    ArtifactVersionFilter,
    ArtifactVersionRequest,
    ArtifactVersionResponse,
    ArtifactVersionUpdate,
    ArtifactVisualizationResponse,
    BaseFilter,
    BaseIdentifiedResponse,
    BaseRequest,
    BaseResponse,
    BaseUpdate,
    CodeReferenceRequest,
    CodeReferenceResponse,
    CodeRepositoryFilter,
    CodeRepositoryRequest,
    CodeRepositoryResponse,
    CodeRepositoryUpdate,
    ComponentFilter,
    ComponentRequest,
    ComponentResponse,
    ComponentUpdate,
    CuratedVisualizationRequest,
    CuratedVisualizationResponse,
    CuratedVisualizationUpdate,
    DefaultComponentRequest,
    DefaultStackRequest,
    DeployedStack,
    DeploymentFilter,
    DeploymentRequest,
    DeploymentResponse,
    DeploymentUpdate,
    FlavorFilter,
    FlavorRequest,
    FlavorResponse,
    FlavorUpdate,
    HookInvocationFilter,
    HookInvocationRequest,
    HookInvocationResponse,
    LogsRequest,
    LogsResponse,
    LogsUpdate,
    ModelFilter,
    ModelRequest,
    ModelResponse,
    ModelUpdate,
    ModelVersionArtifactFilter,
    ModelVersionArtifactRequest,
    ModelVersionArtifactResponse,
    ModelVersionFilter,
    ModelVersionPipelineRunFilter,
    ModelVersionPipelineRunRequest,
    ModelVersionPipelineRunResponse,
    ModelVersionRequest,
    ModelVersionResponse,
    ModelVersionUpdate,
    OAuthDeviceFilter,
    OAuthDeviceInternalRequest,
    OAuthDeviceInternalResponse,
    OAuthDeviceInternalUpdate,
    OAuthDeviceResponse,
    OAuthDeviceUpdate,
    Page,
    PipelineBuildFilter,
    PipelineBuildRequest,
    PipelineBuildResponse,
    PipelineFilter,
    PipelineRequest,
    PipelineResponse,
    PipelineRunDAG,
    PipelineRunFilter,
    PipelineRunRequest,
    PipelineRunResponse,
    PipelineRunUpdate,
    PipelineSnapshotFilter,
    PipelineSnapshotPruneRequest,
    PipelineSnapshotPruneResponse,
    PipelineSnapshotRequest,
    PipelineSnapshotResponse,
    PipelineSnapshotRunRequest,
    PipelineSnapshotUpdate,
    PipelineUpdate,
    PlatformEventTriggerResponse,
    ProjectFilter,
    ProjectRequest,
    ProjectResponse,
    ProjectScopedFilter,
    ProjectScopedRequest,
    ProjectUpdate,
    ResourceRequestFilter,
    ResourceRequestRequest,
    ResourceRequestResponse,
    RunMetadataRequest,
    RunMetadataResource,
    RunStatisticsRequest,
    RunStatisticsResponse,
    RunTemplateFilter,
    RunTemplateRequest,
    RunTemplateResponse,
    RunTemplateUpdate,
    RunWaitConditionFilter,
    RunWaitConditionLeaseUpdate,
    RunWaitConditionRequest,
    RunWaitConditionResolveRequest,
    RunWaitConditionResponse,
    ScheduleFilter,
    ScheduleRequest,
    ScheduleResponse,
    ScheduleUpdate,
    SecretFilter,
    SecretRequest,
    SecretResponse,
    SecretUpdate,
    ServerActivationRequest,
    ServerDatabaseType,
    ServerModel,
    ServerSettingsResponse,
    ServerSettingsUpdate,
    ServiceAccountFilter,
    ServiceAccountInternalRequest,
    ServiceAccountRequest,
    ServiceAccountResponse,
    ServiceAccountUpdate,
    ServiceConnectorConfiguration,
    ServiceConnectorFilter,
    ServiceConnectorRequest,
    ServiceConnectorResourcesModel,
    ServiceConnectorResponse,
    ServiceConnectorTypeModel,
    ServiceConnectorUpdate,
    ServiceFilter,
    ServiceRequest,
    ServiceResponse,
    ServiceUpdate,
    StackDeploymentConfig,
    StackDeploymentInfo,
    StackFilter,
    StackRequest,
    StackResponse,
    StackUpdate,
    StepRunFilter,
    StepRunRequest,
    StepRunResponse,
    StepRunUpdate,
    StreamBatchRequest,
    TagFilter,
    TagRequest,
    TagResourceRequest,
    TagResourceResponse,
    TagResponse,
    TagUpdate,
    TriggerDispatchStatusCode,
    TriggerFilter,
    TriggerRequest,
    TriggerSnapshotDispatchState,
    TriggerUpdate,
    UserAuthModel,
    UserFilter,
    UserRequest,
    UserResponse,
    UserScopedRequest,
    UserUpdate,
    WebhookCreateResponse,
    WebhookEventStatsUpdate,
    WebhookFilter,
    WebhookRequest,
    WebhookResponse,
    WebhookRotateSecretRequest,
    WebhookSecretResponse,
    WebhookTriggerRequest,
    WebhookUpdate,
)
from zenml.models.v2.core.resource_request import (
    ResourceRequestRenewalRequest,
)
from zenml.service_connectors.service_connector_registry import (
    service_connector_registry,
)
from zenml.stack.flavor_registry import FlavorRegistry
from zenml.stack_deployments.utils import get_stack_deployment_class
from zenml.utils import source_utils, tag_utils, uuid_utils, yaml_utils
from zenml.utils.enum_utils import StrEnum
from zenml.utils.networking_utils import (
    replace_localhost_with_internal_hostname,
)
from zenml.utils.secret_utils import PlainSerializedSecretStr
from zenml.utils.string_utils import (
    format_name_template,
    random_str,
    validate_name,
)
from zenml.utils.time_utils import utc_now
from zenml.webhooks.intake import WebhookIntakeConfig
from zenml.zen_stores import template_utils
from zenml.zen_stores.base_zen_store import (
    BaseZenStore,
)
from zenml.zen_stores.dag.dag_generator import (
    DAGGeneratorHelper,
)
from zenml.zen_stores.dag.models import (
    DAGStepView,
)
from zenml.zen_stores.dag.utils import (
    load_input_artifact_rows,
    load_output_artifact_rows,
    load_step_run_metadata,
    sort_dag_steps,
)
from zenml.zen_stores.migrations.alembic import (
    Alembic,
)
from zenml.zen_stores.payload_backfill import (
    BACKFILL_BATCH_SIZE,
    BACKFILL_FLUSH_BYTES,
    BACKFILL_GATE_SETTLE_SECONDS,
    BACKFILL_MAX_PASSES,
    BACKFILL_ORDER,
    BACKFILL_PAUSE_SECONDS,
    BACKFILL_READ_SIZE,
    BACKFILL_SLOW_BATCH_SECONDS,
    OPTIMIZE_LOCK_WAIT_SECONDS,
    BackfillResult,
    BackfillRowUpdate,
    BackfillTableReport,
    BackfillTableResult,
    OptimizedTable,
    PayloadRowSchema,
    build_backfill_update,
    get_missing_control_values,
    select_backfill_batch,
    select_backfill_report,
    select_backfill_rows,
)
from zenml.zen_stores.schemas import (
    APIKeySchema,
    ApiTransactionResultSchema,
    ApiTransactionSchema,
    ArtifactSchema,
    ArtifactVersionSchema,
    BaseSchema,
    CodeReferenceSchema,
    CodeRepositorySchema,
    CuratedVisualizationSchema,
    DeploymentSchema,
    ExecutionPayloadSchema,
    FlavorSchema,
    HookInvocationOutputArtifactSchema,
    HookInvocationSchema,
    ModelSchema,
    ModelVersionArtifactSchema,
    ModelVersionPipelineRunSchema,
    ModelVersionSchema,
    NamedSchema,
    OAuthDeviceSchema,
    PipelineBuildSchema,
    PipelineRunOutputSchema,
    PipelineRunSchema,
    PipelineSchema,
    PipelineSnapshotSchema,
    ProjectSchema,
    RunMetadataResourceSchema,
    RunMetadataSchema,
    RunTemplateSchema,
    RunWaitConditionSchema,
    ScheduleSchema,
    SecretResourceSchema,
    SecretSchema,
    ServerSettingsSchema,
    ServiceConnectorSchema,
    StackComponentSchema,
    StackCompositionSchema,
    StackSchema,
    StepConfigurationSchema,
    StepRunInputArtifactSchema,
    StepRunOutputArtifactSchema,
    StepRunParentsSchema,
    StepRunSchema,
    TagResourceSchema,
    TagSchema,
    TriggerSchema,
    TriggerSnapshotSchema,
    UserSchema,
    WebhookEventPayloadSchema,
    WebhookSchema,
    WebhookStatsSchema,
)
from zenml.zen_stores.schemas.artifact_visualization_schemas import (
    ArtifactVisualizationSchema,
)
from zenml.zen_stores.schemas.execution_payload_schemas import (
    PayloadValue,
    get_inline_payload_values,
    reference_payloads,
)
from zenml.zen_stores.schemas.logs_schemas import LogsSchema
from zenml.zen_stores.schemas.service_schemas import ServiceSchema
from zenml.zen_stores.schemas.trigger_assoc import TriggerExecutionSchema
from zenml.zen_stores.schemas.utils import (
    get_resource_type_name,
    jl_arg,
)
from zenml.zen_stores.secrets_stores.base_secrets_store import BaseSecretsStore
from zenml.zen_stores.secrets_stores.sql_secrets_store import (
    SqlSecretsStoreConfiguration,
)

if TYPE_CHECKING:
    from concurrent.futures import Future

    from sqlalchemy.sql.elements import ColumnElement

    from zenml.config import ResourceSettings
    from zenml.metadata.metadata_types import MetadataType, MetadataTypeEnum
    from zenml.models.v2.core.triggers import (
        TriggerExecutionInfo,
        UnScopedTriggerFilter,
    )
AnyNamedSchema = TypeVar("AnyNamedSchema", bound=NamedSchema)
AnySchema = TypeVar("AnySchema", bound=BaseSchema)

AnyResponse = TypeVar("AnyResponse", bound=BaseResponse)  # type: ignore[type-arg]  # noqa: F821
AnyIdentifiedResponse = TypeVar(
    "AnyIdentifiedResponse",
    bound=BaseIdentifiedResponse,  # type: ignore[type-arg]  # noqa: F821
)

# Enable SQL compilation caching to remove the https://sqlalche.me/e/14/cprf
# warning
SelectOfScalar.inherit_cache = True
Select.inherit_cache = True

logger = get_logger(__name__)

_WEBHOOK_SECRET_VALUE_KEY = "secret"


ZENML_SQLITE_DB_FILENAME = "zenml.db"


def exponential_backoff_with_jitter(
    attempt: int, base_duration: float = 0.05
) -> float:
    """Exponential backoff with jitter.

    Implemented the `Full jitter` algorithm described in
    https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/

    Args:
        attempt: The backoff attempt.
        base_duration: The backoff base duration.

    Returns:
        The backoff duration.
    """
    exponential_backoff = base_duration * 1.5**attempt
    return random.SystemRandom().uniform(0, exponential_backoff)


class Session(SqlModelSession):
    """Session subclass that automatically tracks duration and calling context."""

    def _get_metrics(self) -> Dict[str, Any]:
        """Get the metrics for the session.

        Returns:
            The metrics for the session.
        """
        # Get SQLAlchemy connection pool info
        assert isinstance(self.bind, Engine)
        assert isinstance(self.bind.pool, QueuePool)
        checked_out_connections = self.bind.pool.checkedout()
        available_connections = self.bind.pool.checkedin()
        overflow = self.bind.pool.overflow()

        return {
            "active_connections": checked_out_connections,
            "idle_connections": available_connections,
            "overflow_connections": overflow,
        }

    def _get_log_metrics(self) -> Dict[str, Any]:
        """Get SQL and system metrics for debug logs.

        Returns:
            The metrics for SQL session debug logs.
        """
        metrics = self._get_metrics()

        if handle_bool_env_var(ENV_ZENML_SERVER):
            from zenml.zen_server.utils import get_system_metrics

            metrics.update(get_system_metrics())

        return metrics

    def __enter__(self) -> "Session":
        """Enter the context manager.

        Returns:
            The SqlModel session.
        """
        if logger.isEnabledFor(logging.DEBUG):
            # Look up the stack to find the SQLZenStore method
            for frame in inspect.stack():
                if "self" in frame.frame.f_locals:
                    instance = frame.frame.f_locals["self"]
                    if isinstance(instance, SqlZenStore):
                        self.caller_method = (
                            f"{instance.__class__.__name__}.{frame.function}"
                        )
                        break
            else:
                self.caller_method = "unknown"

            logger.debug(
                "sql.session.started",
                extra={
                    "caller": self.caller_method,
                    **self._get_log_metrics(),
                },
            )

            self.start_time = time.time()

        return super().__enter__()

    def __exit__(
        self,
        exc_type: Optional[Any],
        exc_val: Optional[Any],
        exc_tb: Optional[Any],
    ) -> None:
        """Exit the context manager.

        Args:
            exc_type: The exception type.
            exc_val: The exception value.
            exc_tb: The exception traceback.
        """
        if logger.isEnabledFor(logging.DEBUG):
            duration_ms = round((time.time() - self.start_time) * 1000, 2)

            logger.debug(
                "sql.session.completed",
                extra={
                    "caller": self.caller_method,
                    "duration_ms": duration_ms,
                    "error": exc_type is not None,
                    **self._get_log_metrics(),
                },
            )

        super().__exit__(exc_type, exc_val, exc_tb)


class SQLDatabaseDriver(StrEnum):
    """SQL database drivers supported by the SQL ZenML store."""

    MYSQL = "mysql"
    SQLITE = "sqlite"


class SqlZenStoreConfiguration(StoreConfiguration):
    """SQL ZenML store configuration.

    Attributes:
        type: The type of the store.
        auth_mode: The database authentication mode.
        aws_region: The AWS region used to generate RDS IAM authentication
            tokens.
        aws_rds_iam_role_arn: Optional web-identity role used only for RDS IAM
            authentication.
        aws_rds_iam_max_wait_seconds: Maximum total time a connection attempt
            spends waiting for newly created IAM roles and policies to
            propagate.
        secrets_store: The configuration of the secrets store to use.
            This defaults to a SQL secrets store that extends the SQL ZenML
            store.
        backup_secrets_store: The configuration of a backup secrets store to
            use in addition to the primary one as an intermediate step during
            the migration to a new secrets store.
        driver: The SQL database driver.
        database: database name. If not already present on the server, it will
            be created automatically on first access.
        username: The database username.
        password: The database password.
        ssl: Whether to use SSL.
        ssl_ca: Optional certificate authority certificate.
        ssl_cert: client certificate. Required for SSL enabled
            authentication if client certificates are used.
        ssl_key: client certificate private key. Required for SSL
            enabled if client certificates are used.
        ssl_verify_server_cert: set to verify the identity of the server
            against the provided server certificate.
        pool_size: The maximum number of connections to keep in the SQLAlchemy
            pool.
        max_overflow: The maximum number of connections to allow in the
            SQLAlchemy pool in addition to the pool_size.
        pool_pre_ping: Enable emitting a test statement on the SQL connection
            at the start of each connection pool checkout, to test that the
            database connection is still viable.
    """

    type: StoreType = StoreType.SQL

    secrets_store: Optional[SerializeAsAny[SecretsStoreConfiguration]] = None
    backup_secrets_store: Optional[
        SerializeAsAny[SecretsStoreConfiguration]
    ] = None

    driver: Optional[SQLDatabaseDriver] = None
    database: Optional[str] = None
    username: Optional[PlainSerializedSecretStr] = None
    password: Optional[PlainSerializedSecretStr] = None
    auth_mode: SQLDatabaseAuthMode = SQLDatabaseAuthMode.PASSWORD
    aws_region: Optional[str] = None
    aws_rds_iam_role_arn: Optional[str] = None
    aws_rds_iam_max_wait_seconds: float = Field(default=30.0, ge=0.0)
    ssl: bool = False
    ssl_ca: Optional[PlainSerializedSecretStr] = None
    ssl_cert: Optional[PlainSerializedSecretStr] = None
    ssl_key: Optional[PlainSerializedSecretStr] = None
    ssl_verify_server_cert: bool = False
    pool_size: int = 20
    max_overflow: int = 20
    pool_pre_ping: bool = True

    backup_strategy: DatabaseBackupStrategy = DatabaseBackupStrategy.IN_MEMORY
    custom_backup_engine: Optional[str] = None
    custom_backup_engine_config: Optional[Dict[str, Any]] = None
    # database backup directory
    backup_directory: str = Field(
        default_factory=lambda: os.path.join(
            GlobalConfiguration().config_directory,
            SQL_STORE_BACKUP_DIRECTORY_NAME,
        )
    )
    backup_database: Optional[str] = None

    mydumper_threads: Optional[int] = None
    mydumper_compress: Optional[bool] = None
    mydumper_extra_args: Optional[List[str]] = None
    myloader_threads: Optional[int] = None
    myloader_extra_args: Optional[List[str]] = None

    @field_validator("secrets_store")
    @classmethod
    def validate_secrets_store(
        cls, secrets_store: Optional[SecretsStoreConfiguration]
    ) -> SecretsStoreConfiguration:
        """Ensures that the secrets store is initialized with a default SQL secrets store.

        Args:
            secrets_store: The secrets store config to be validated.

        Returns:
            The validated secrets store config.
        """
        if secrets_store is None:
            secrets_store = SqlSecretsStoreConfiguration()

        return secrets_store

    @model_validator(mode="after")
    def _validate_backup_strategy(self) -> "SqlZenStoreConfiguration":
        """Validate the backup strategy.

        Returns:
            The model attribute values.

        Raises:
            ValueError: If the backup database name is not set when the backup
                database is requested.
        """
        if (
            self.backup_strategy == DatabaseBackupStrategy.DATABASE
            and not self.backup_database
        ):
            raise ValueError(
                "The `backup_database` attribute must also be set if the "
                "backup strategy is set to use a backup database."
            )

        if (
            self.backup_strategy == DatabaseBackupStrategy.CUSTOM
            and not self.custom_backup_engine
        ):
            raise ValueError(
                "The `custom_backup_engine` attribute must also be set if the "
                "backup strategy is set to use a custom backup engine."
            )

        return self

    @model_validator(mode="before")
    @classmethod
    @before_validator_handler
    def validate_json_args(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate the secrets store configuration.

        Args:
            data: The values of the store configuration.

        Returns:
            The values of the store configuration.

        Raises:
            ValueError: if a JSON attribute value cannot be decoded.
        """
        for attr in [
            "custom_backup_engine_config",
            "mydumper_extra_args",
            "myloader_extra_args",
        ]:
            value = data.get(attr)
            if isinstance(value, str):
                try:
                    data[attr] = json.loads(value)
                except json.JSONDecodeError:
                    raise ValueError(
                        f"The value set to the {attr} attribute is not a valid "
                        "JSON string."
                    )

        return data

    @model_validator(mode="after")
    def _validate_url(self) -> "SqlZenStoreConfiguration":
        """Validate the SQL URL.

        The validator also moves the MySQL username, password and database
        parameters from the URL into the other configuration arguments, if they
        are present in the URL.

        Returns:
            The validated values.

        Raises:
            ValueError: If the URL is invalid or the SQL driver is not
                supported.
        """
        if self.url is None:
            return self

        # When running inside a container, if the URL uses localhost, the
        # target service will not be available. We try to replace localhost
        # with one of the special Docker or K3D internal hostnames.
        url = replace_localhost_with_internal_hostname(self.url)

        try:
            sql_url = make_url(url)
        except ArgumentError as e:
            raise ValueError(
                "Invalid SQL URL `%s`: %s. The URL must be in the format "
                "`driver://[[username:password@]hostname:port]/database["
                "?<extra-args>]`.",
                url,
                str(e),
            )

        if sql_url.drivername not in SQLDatabaseDriver.values():
            raise ValueError(
                "Invalid SQL driver value `%s`: The driver must be one of: %s.",
                url,
                ", ".join(SQLDatabaseDriver.values()),
            )
        self.driver = SQLDatabaseDriver(sql_url.drivername)
        if sql_url.drivername == SQLDatabaseDriver.SQLITE:
            if (
                sql_url.username
                or sql_url.password
                or sql_url.query
                or sql_url.database is None
            ):
                raise ValueError(
                    "Invalid SQLite URL `%s`: The URL must be in the "
                    "format `sqlite:///path/to/database.db`.",
                    url,
                )
            if self.username or self.password:
                raise ValueError(
                    "Invalid SQLite configuration: The username and password "
                    "must not be set",
                    url,
                )
            self.database = sql_url.database
        elif sql_url.drivername == SQLDatabaseDriver.MYSQL:
            if sql_url.username:
                self.username = PlainSerializedSecretStr(sql_url.username)
                sql_url = sql_url._replace(username=None)
            if sql_url.password:
                self.password = PlainSerializedSecretStr(sql_url.password)
                sql_url = sql_url._replace(password=None)
            if sql_url.database:
                self.database = sql_url.database
                sql_url = sql_url._replace(database=None)
            if sql_url.query:

                def _get_query_result(
                    result: Union[str, Tuple[str, ...]],
                ) -> Optional[str]:
                    """Returns the only or the first result of a query.

                    Args:
                        result: The result of the query.

                    Returns:
                        The only or the first result, None otherwise.
                    """
                    if isinstance(result, str):
                        return result
                    elif isinstance(result, tuple) and len(result) > 0:
                        return result[0]
                    else:
                        return None

                for k, v in sql_url.query.items():
                    if k == "ssl":
                        if r := _get_query_result(v):
                            self.ssl = is_true_string_value(r)
                    elif k == "ssl_ca":
                        if r := _get_query_result(v):
                            self.ssl_ca = PlainSerializedSecretStr(r)
                            self.ssl = True
                    elif k == "ssl_cert":
                        if r := _get_query_result(v):
                            self.ssl_cert = PlainSerializedSecretStr(r)
                            self.ssl = True
                    elif k == "ssl_key":
                        if r := _get_query_result(v):
                            self.ssl_key = PlainSerializedSecretStr(r)
                            self.ssl = True
                    elif k == "ssl_verify_server_cert":
                        if r := _get_query_result(v):
                            if is_true_string_value(r):
                                self.ssl_verify_server_cert = True
                            elif is_false_string_value(r):
                                self.ssl_verify_server_cert = False
                    else:
                        raise ValueError(
                            "Invalid MySQL URL query parameter `%s`: The "
                            "parameter must be one of: ssl, ssl_ca, ssl_cert, "
                            "ssl_key, or ssl_verify_server_cert.",
                            k,
                        )
                sql_url = sql_url._replace(query=immutabledict())

            database = self.database
            password_missing = (
                self.auth_mode == SQLDatabaseAuthMode.PASSWORD
                and not self.password
            )
            if not self.username or password_missing or not database:
                password_requirement = (
                    ", password"
                    if self.auth_mode == SQLDatabaseAuthMode.PASSWORD
                    else ""
                )
                raise ValueError(
                    f"Invalid MySQL configuration: The username"
                    f"{password_requirement} and database must be set in the "
                    "URL or as configuration attributes"
                )

            regexp = r"^[^\\/?%*:|\"<>.-]{1,64}$"
            match = re.match(regexp, database)
            if not match:
                raise ValueError(
                    f"The database name does not conform to the required "
                    f"format "
                    f"rules ({regexp}): {database}"
                )

            if self.auth_mode == SQLDatabaseAuthMode.AWS_RDS_IAM and (
                self.ssl_ca or self.ssl_cert or self.ssl_key
            ):
                raise ValueError(
                    "AWS RDS IAM authentication uses the operating system "
                    "trust store and does not accept `ssl_ca`, `ssl_cert`, "
                    "or `ssl_key`."
                )

            # Save the certificates in a secure location on disk
            secret_folder = Path(
                GlobalConfiguration().local_stores_path,
                "certificates",
            )
            for key in ["ssl_key", "ssl_ca", "ssl_cert"]:
                content = getattr(self, key)
                if content and not os.path.isfile(content.get_secret_value()):
                    fileio.makedirs(str(secret_folder))
                    file_path = Path(secret_folder, f"{key}.pem")
                    with os.fdopen(
                        os.open(
                            file_path, flags=os.O_RDWR | os.O_CREAT, mode=0o600
                        ),
                        "w",
                    ) as f:
                        f.write(content.get_secret_value())
                    # Keep the field a secret string: every reader calls
                    # `get_secret_value()` on it, and `validate_assignment` is
                    # off so a plain `str` here would survive validation and
                    # only fail later, when the engine is built.
                    setattr(
                        self, key, PlainSerializedSecretStr(str(file_path))
                    )

        self.url = str(sql_url)
        return self

    @model_validator(mode="after")
    def _validate_authentication(self) -> "SqlZenStoreConfiguration":
        """Validate database authentication settings.

        Returns:
            The validated configuration.

        Raises:
            ValueError: If RDS IAM authentication is configured unsafely.
        """
        if self.auth_mode != SQLDatabaseAuthMode.AWS_RDS_IAM:
            return self

        if self.driver != SQLDatabaseDriver.MYSQL:
            raise ValueError(
                "AWS RDS IAM authentication is supported only for MySQL."
            )
        if self.password is not None:
            raise ValueError(
                "The `password` attribute must not be set when `auth_mode` is "
                "`aws_rds_iam`."
            )
        if not self.aws_region:
            raise ValueError(
                "The `aws_region` attribute must be set when `auth_mode` is "
                "`aws_rds_iam`."
            )
        if not self.ssl or not self.ssl_verify_server_cert:
            raise ValueError(
                "AWS RDS IAM authentication requires `ssl=true`, "
                "and `ssl_verify_server_cert=true`."
            )
        return self

    def configure_engine_auth(self, engine: Engine) -> None:
        """Configure per-connection authentication for an SQLAlchemy engine.

        Args:
            engine: The engine whose connections should use this configuration.
        """
        if self.auth_mode != SQLDatabaseAuthMode.AWS_RDS_IAM:
            return

        from zenml.zen_stores.rds_iam import (
            configure_rds_iam_authentication,
        )

        assert self.aws_region is not None
        configure_rds_iam_authentication(
            engine,
            self.aws_region,
            role_arn=self.aws_rds_iam_role_arn,
            max_wait_seconds=self.aws_rds_iam_max_wait_seconds,
        )

    @staticmethod
    def get_local_url(path: str) -> str:
        """Get a local SQL url for a given local path.

        Args:
            path: The path to the local sqlite file.

        Returns:
            The local SQL url for the given path.
        """
        return f"sqlite:///{path}/{ZENML_SQLITE_DB_FILENAME}"

    @classmethod
    def supports_url_scheme(cls, url: str) -> bool:
        """Check if a URL scheme is supported by this store.

        Args:
            url: The URL to check.

        Returns:
            True if the URL scheme is supported, False otherwise.
        """
        return make_url(url).drivername in SQLDatabaseDriver.values()

    def get_sqlalchemy_config(
        self,
        database: Optional[str] = None,
    ) -> Tuple[URL, Dict[str, Any], Dict[str, Any]]:
        """Get the SQLAlchemy engine configuration for the SQL ZenML store.

        Args:
            database: Custom database name to use. If not set, the database name
                from the configuration will be used.

        Returns:
            The URL and connection arguments for the SQLAlchemy engine.

        Raises:
            NotImplementedError: If the SQL driver is not supported.
        """
        sql_url = make_url(self.url)
        sqlalchemy_connect_args: Dict[str, Any] = {}
        engine_args = {}
        if sql_url.drivername == SQLDatabaseDriver.SQLITE:
            assert self.database is not None
            sqlalchemy_connect_args = {
                # Needed for sqlite to avoid the error:
                #   sqlite3.ProgrammingError: SQLite objects created in a
                #   thread can only be used in that same thread.
                "check_same_thread": False,
                # How long a connection waits for the database write lock
                # before raising `sqlite3.OperationalError: database is
                # locked`. The sqlite3 default of 5 seconds is routinely
                # exceeded when concurrent steps (e.g. mapped steps of a
                # dynamic pipeline) publish artifacts against a local store
                # at the same time.
                "timeout": 60,
            }
        elif sql_url.drivername == SQLDatabaseDriver.MYSQL:
            # all these are guaranteed by our root validator
            assert self.database is not None
            assert self.username is not None
            if self.auth_mode == SQLDatabaseAuthMode.PASSWORD:
                assert self.password is not None
            assert sql_url.host is not None

            if not database:
                database = self.database

            engine_args = {
                "pool_size": self.pool_size,
                "max_overflow": self.max_overflow,
                "pool_pre_ping": self.pool_pre_ping,
            }

            sql_url = sql_url._replace(
                drivername="mysql+pymysql",
                username=self.username.get_secret_value(),
                password=(
                    self.password.get_secret_value()
                    if self.password is not None
                    else None
                ),
                database=database,
            )

            if self.ssl:
                if self.auth_mode == SQLDatabaseAuthMode.AWS_RDS_IAM:
                    from zenml.zen_stores.rds_iam import (
                        create_verified_ssl_context,
                    )

                    sqlalchemy_connect_args["ssl"] = (
                        create_verified_ssl_context()
                    )
                else:
                    sqlalchemy_ssl_args: Dict[str, Any] = {"ssl": True}
                    for key in ["ssl_key", "ssl_ca", "ssl_cert"]:
                        ssl_setting = getattr(self, key)
                        if not ssl_setting:
                            continue
                        if not os.path.isfile(ssl_setting.get_secret_value()):
                            logger.warning(
                                f"Database SSL setting `{key}` is not a file. "
                            )
                        sqlalchemy_ssl_args[key.removeprefix("ssl_")] = (
                            ssl_setting.get_secret_value()
                        )
                    sqlalchemy_ssl_args["check_hostname"] = (
                        self.ssl_verify_server_cert
                    )
                    sqlalchemy_connect_args["ssl"] = sqlalchemy_ssl_args
        else:
            raise NotImplementedError(
                f"SQL driver `{sql_url.drivername}` is not supported."
            )

        return sql_url, sqlalchemy_connect_args, engine_args

    model_config = ConfigDict(
        # Don't validate attributes when assigning them. This is necessary
        # because the certificate attributes can be expanded to the contents
        # of the certificate files.
        validate_assignment=False,
        # Forbid extra attributes set in the class.
        extra="ignore",
    )


# Foreign keys that keep a snapshot alive. `step_configuration` also points
# at snapshots but is data owned by them rather than a reference, so it is
# deliberately absent. Deleting a snapshot cascades to its pipeline run and step
# run, so an omission here silently destroys run history.
SNAPSHOT_OWNER_COLUMNS = (
    PipelineRunSchema.snapshot_id,
    StepRunSchema.snapshot_id,
    DeploymentSchema.snapshot_id,
    RunTemplateSchema.source_snapshot_id,
    TriggerSnapshotSchema.snapshot_id,
)


class SqlZenStore(BaseZenStore):
    """Store Implementation that uses SQL database backend.

    Attributes:
        config: The configuration of the SQL ZenML store.
        skip_migrations: Whether to skip migrations when initializing the store.
        TYPE: The type of the store.
        CONFIG_TYPE: The type of the store configuration.
        _engine: The SQLAlchemy engine.
    """

    config: SqlZenStoreConfiguration
    skip_migrations: bool = False
    TYPE: ClassVar[StoreType] = StoreType.SQL
    CONFIG_TYPE: ClassVar[Type[StoreConfiguration]] = SqlZenStoreConfiguration

    _engine: Optional[Engine] = None
    _db_backup_engine: Optional[BaseDatabaseBackupEngine] = None
    _alembic: Optional[Alembic] = None
    _secrets_store: Optional[BaseSecretsStore] = None
    _backup_secrets_store: Optional[BaseSecretsStore] = None
    _should_send_user_enriched_events: bool = False
    _cached_onboarding_state: Optional[Set[str]] = None
    _default_user: Optional[UserResponse] = None
    _resource_pools: Optional[ResourcePoolsSQLStoreInterface] = None

    @property
    def secrets_store(self) -> "BaseSecretsStore":
        """The secrets store associated with this store.

        Returns:
            The secrets store associated with this store.

        Raises:
            SecretsStoreNotConfiguredError: If no secrets store is configured.
        """
        if self._secrets_store is None:
            raise SecretsStoreNotConfiguredError(
                "No secrets store is configured. Please configure a secrets "
                "store to create and manage ZenML secrets."
            )

        return self._secrets_store

    @property
    def backup_secrets_store(self) -> Optional["BaseSecretsStore"]:
        """The backup secrets store associated with this store.

        Returns:
            The backup secrets store associated with this store.
        """
        return self._backup_secrets_store

    @property
    def resource_pools_enabled(self) -> bool:
        """Whether the resource pools functionality is enabled.

        Returns:
            True if the resource pools functionality is enabled, False otherwise.
        """
        return self._resource_pools is not None

    @property
    def resource_pools(self) -> ResourcePoolsSQLStoreInterface:
        """The resource pools store associated with this store.

        Returns:
            The resource pools store associated with this store.

        Raises:
            NotImplementedError: If the resource pool functionality is not
                enabled
        """
        if not self._resource_pools:
            raise NotImplementedError(
                "Resource pool functionality is not enabled"
            )
        return self._resource_pools

    @resource_pools.setter
    def resource_pools(
        self, resource_pools: ResourcePoolsSQLStoreInterface
    ) -> None:
        """Set the resource pools store.

        Args:
            resource_pools: The resource pools store to set.
        """
        self._resource_pools = resource_pools

    @property
    def engine(self) -> Engine:
        """The SQLAlchemy engine.

        Returns:
            The SQLAlchemy engine.

        Raises:
            ValueError: If the store is not initialized.
        """
        if not self._engine:
            raise ValueError("Store not initialized")
        return self._engine

    @property
    def db_backup_engine(self) -> BaseDatabaseBackupEngine:
        """The database backup engine.

        Returns:
            The database backup engine.

        Raises:
            ValueError: If the database backup engine is not initialized.
        """
        if not self._db_backup_engine:
            raise ValueError("Database backup engine not initialized")
        return self._db_backup_engine

    @property
    def alembic(self) -> Alembic:
        """The Alembic wrapper.

        Returns:
            The Alembic wrapper.

        Raises:
            ValueError: If the store is not initialized.
        """
        if not self._alembic:
            raise ValueError("Store not initialized")
        return self._alembic

    def get_session(self) -> Session:
        """Get a new session for the SQL ZenML store.

        Returns:
            A new session for the SQL ZenML store.
        """
        return Session(self.engine)

    def _send_user_enriched_events_if_necessary(self) -> None:
        """Send user enriched event for all existing users."""
        if not self._should_send_user_enriched_events:
            return

        logger.debug("Sending user enriched events for legacy users.")
        self._should_send_user_enriched_events = False

        server_config = ServerConfiguration.get_server_config()

        if server_config.is_pro_server:
            # Do not send events for Pro workspaces where the event comes from
            # the Pro API
            return

        query = select(UserSchema).where(
            UserSchema.is_service_account.is_(False)  # type: ignore[attr-defined]
        )

        with Session(self.engine) as session:
            users = session.exec(query).unique().all()

            for user_orm in users:
                user_model = user_orm.to_model(
                    include_metadata=True, include_private=True
                )

                if not user_model.email:
                    continue

                if (
                    FINISHED_ONBOARDING_SURVEY_KEY
                    not in user_model.user_metadata
                ):
                    continue

                analytics_metadata = {
                    **user_model.user_metadata,
                    "email": user_model.email,
                    "newsletter": user_model.email_opted_in,
                    "name": user_model.name,
                    "full_name": user_model.full_name,
                }
                with AnalyticsContext() as context:
                    context.user_id = user_model.id

                    context.track(
                        event=AnalyticsEvent.USER_ENRICHED,
                        properties=analytics_metadata,
                    )

    @staticmethod
    def _query_requires_distinct(
        query: Union[Select[Any], SelectOfScalar[Any]],
    ) -> bool:
        """Whether the query might require a DISTINCT clause.

        We treat this in a pretty conservative way. Any query that isn't a pure
        select(...) without any potential joins requires a DISTINCT clause.

        Args:
            query: The query to inspect.

        Returns:
            Whether the query might require a DISTINCT clause.
        """
        from_clauses = query.get_final_froms()
        return not (
            len(from_clauses) == 1 and isinstance(from_clauses[0], Table)
        )

    @classmethod
    def filter_and_paginate(
        cls,
        session: Session,
        query: Union[Select[Any], SelectOfScalar[Any]],
        table: Type[AnySchema],
        filter_model: BaseFilter,
        custom_schema_to_model_conversion: Optional[
            Callable[..., AnyResponse]
        ] = None,
        custom_fetch: Optional[
            Callable[
                [
                    Session,
                    Union[Select[Any], SelectOfScalar[Any]],
                    BaseFilter,
                ],
                Sequence[Any],
            ]
        ] = None,
        hydrate: bool = False,
        apply_query_options_from_schema: bool = False,
        query_options_kwargs: Optional[Dict[str, Any]] = None,
    ) -> Page[AnyResponse]:
        """Given a query, return a Page instance with a list of filtered Models.

        Args:
            session: The SQLModel Session
            query: The query to execute
            table: The table to select from
            filter_model: The filter to use, including pagination and sorting
            custom_schema_to_model_conversion: Callable to convert the schema
                into a model. This is used if the Model contains additional
                data that is not explicitly stored as a field or relationship
                on the model.
            custom_fetch: Custom callable to use to fetch items from the
                database for a given query. This is used if the items fetched
                from the database need to be processed differently (e.g. to
                perform additional filtering). The callable should take a
                `Session`, a `Select` query and a `BaseFilterModel` filter as
                arguments and return a `List` of items.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.
            apply_query_options_from_schema: Flag deciding whether to apply
                query options defined on the schema.
            query_options_kwargs: Extra keyword arguments forwarded to the
                schema's `get_query_options`.

        Returns:
            The Domain Model representation of the DB resource

        Raises:
            ValueError: if the filtered page number is out of bounds.
            RuntimeError: if the schema does not have a `to_model` method.
        """
        query = filter_model.apply_filter(query=query, table=table)

        query_requires_distinct = cls._query_requires_distinct(query)

        # Get the total amount of items in the database for a given query.
        # Sorting is not applied here since it's irrelevant for counting.
        custom_fetch_result: Optional[Sequence[Any]] = None
        if custom_fetch:
            fetch_query = (
                query.distinct() if query_requires_distinct else query
            )
            custom_fetch_result = custom_fetch(
                session, fetch_query, filter_model
            )
            total = len(custom_fetch_result)
        else:
            # For counting, we only need the IDs. Selecting only the ID column
            # dramatically improves performance when the query involves JOINs
            # and many columns.
            count_query = query.with_only_columns(col(table.id)).options(
                noload("*")
            )
            if query_requires_distinct:
                count_query = count_query.distinct()
            result = session.scalar(
                select(func.count()).select_from(count_query.subquery())
            )

            if result:
                total = result
            else:
                total = 0

        # Get the total amount of pages in the database for a given query
        if total == 0:
            total_pages = 1
        else:
            total_pages = math.ceil(total / filter_model.size)

        if filter_model.page > total_pages:
            raise ValueError(
                f"Invalid page {filter_model.page}. The requested page size is "
                f"{filter_model.size} and there are a total of {total} items "
                f"for this query. The maximum page value therefore is "
                f"{total_pages}."
            )

        # Get a page of the actual data
        item_schemas: Sequence[AnySchema]
        if custom_fetch:
            assert custom_fetch_result is not None
            item_schemas = custom_fetch_result
            # select the items in the current page
            item_schemas = item_schemas[
                filter_model.offset : filter_model.offset + filter_model.size
            ]
        else:
            query = filter_model.apply_sorting(query=query, table=table)

            query_options = table.get_query_options(
                include_metadata=hydrate,
                include_resources=True,
                many=True,
                **(query_options_kwargs or {}),
            )
            if apply_query_options_from_schema and query_options:
                query = query.options(*query_options)

            # Check for DISTINCT after sorting and query options are applied so
            # the check sees every join in the final query, including the ones
            # added by sorting on a related column and by eager loaders.
            if cls._query_requires_distinct(query):
                query = query.distinct()

            query_result = session.exec(
                query.limit(filter_model.size).offset(filter_model.offset)
            )
            item_schemas = query_result.all()

        # Convert this page of items from schemas to models.
        items: List[AnyResponse] = []
        for schema in item_schemas:
            # If a custom conversion function is provided, use it.
            if custom_schema_to_model_conversion:
                items.append(custom_schema_to_model_conversion(schema))
                continue
            # Otherwise, try to use the `to_model` method of the schema.
            to_model = getattr(schema, "to_model", None)
            if callable(to_model):
                items.append(
                    to_model(include_metadata=hydrate, include_resources=True)
                )
                continue
            # If neither of the above work, raise an error.
            raise RuntimeError(
                f"Cannot convert schema `{schema.__class__.__name__}` to model "
                "since it does not have a `to_model` method."
            )

        return Page[Any](
            total=total,
            total_pages=total_pages,
            items=items,
            index=filter_model.page,
            max_size=filter_model.size,
        )

    # ====================================
    # ZenML Store interface implementation
    # ====================================

    # --------------------------------
    # Initialization and configuration
    # --------------------------------

    def _run_migrations(self) -> None:
        if self.skip_migrations or handle_bool_env_var(
            ENV_ZENML_DISABLE_DATABASE_MIGRATION
        ):
            logger.debug("Skipping database migration.")
        else:
            self.migrate_database()

    def _initialize(self) -> None:
        """Initialize the SQL store."""
        logger.debug("Initializing SqlZenStore at %s", self.config.url)

        url, connect_args, engine_args = self.config.get_sqlalchemy_config()
        self._engine = create_engine(
            url=url, connect_args=connect_args, **engine_args
        )
        self.config.configure_engine_auth(self._engine)

        # Instrument the SQLAlchemy engine if ZenML Server is running.
        # This env var is set during Server Helm deployment.
        # Refer: helm/templates/_environment.tpl
        if os.environ.get("ZENML_SERVER", "").lower() == "true":
            from zenml.zen_server.otel import instrument_sqlalchemy_engine

            instrument_sqlalchemy_engine(self._engine)

        self._db_backup_engine = self.initialize_database_backup_engine()

        # SQLite: As long as the parent directory exists, SQLAlchemy will
        # automatically create the database.
        if (
            self.config.driver == SQLDatabaseDriver.SQLITE
            and self.config.database
            and not fileio.exists(self.config.database)
        ):
            fileio.makedirs(os.path.dirname(self.config.database))

        # MySQL: We might need to create the database manually.
        # To do so, we create a new engine that connects to the `mysql` database
        # and then create the desired database.
        # See https://stackoverflow.com/a/8977109
        if (
            self.config.driver == SQLDatabaseDriver.MYSQL
            and self.config.database
        ):
            if not self.db_backup_engine.database_exists():
                self.db_backup_engine.create_database()

        self._alembic = Alembic(self.engine)

        self._run_migrations()

        if self.config.driver == SQLDatabaseDriver.SQLITE:
            # Enable foreign key checks at the SQLite database level, but only
            # after any migration has been done.
            @event.listens_for(self._engine, "connect")
            def _(dbapi_connection: Any, connection_record: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            # Discard existing connections created without the foreign key
            # checks enabled
            self._engine.dispose()

        secrets_store_config = self.config.secrets_store

        # Initialize the secrets store
        if (
            secrets_store_config
            and secrets_store_config.type != SecretsStoreType.NONE
        ):
            secrets_store_class = BaseSecretsStore.get_store_class(
                secrets_store_config
            )
            self._secrets_store = secrets_store_class(
                zen_store=self,
                config=secrets_store_config,
            )
            # Update the config with the actual secrets store config
            # to reflect the default values in the saved configuration
            self.config.secrets_store = self._secrets_store.config

        backup_secrets_store_config = self.config.backup_secrets_store

        # Initialize the backup secrets store, if configured
        if (
            backup_secrets_store_config
            and backup_secrets_store_config.type != SecretsStoreType.NONE
        ):
            secrets_store_class = BaseSecretsStore.get_store_class(
                backup_secrets_store_config
            )
            self._backup_secrets_store = secrets_store_class(
                zen_store=self,
                config=backup_secrets_store_config,
            )
            # Update the config with the actual secrets store config
            # to reflect the default values in the saved configuration
            self.config.backup_secrets_store = (
                self._backup_secrets_store.config
            )

    def _initialize_database(self) -> None:
        """Initialize the database if not already initialized."""
        if self._default_project_enabled:
            # Make sure the default project exists
            self._get_or_create_default_project()
        # Make sure the default stack exists
        self._get_or_create_default_stack()
        # Make sure the server is activated and the default user exists, if
        # applicable
        self._auto_activate_server()

        # Send user enriched events that we missed due to a bug in 0.57.0
        self._send_user_enriched_events_if_necessary()

    def initialize_database_backup_engine(
        self,
        strategy: Optional[DatabaseBackupStrategy] = None,
        location: Optional[str] = None,
    ) -> BaseDatabaseBackupEngine:
        """Initialize the database backup engine.

        Args:
            strategy: Backup strategy to use. If not set, the backup
                strategy from the store configuration will be used.
            location: Custom target location to backup the database to. If not
                set, the configured backup location will be used. Depending on
                the backup strategy, this can be a file path or a database name.

        Returns:
            The initialized database backup engine.

        Raises:
            ValueError: If the backup strategy or arguments are invalid.
        """
        strategy = strategy or self.config.backup_strategy

        backup_engine_class: Type[BaseDatabaseBackupEngine]

        if (
            strategy == DatabaseBackupStrategy.DUMP_FILE
            or self.config.driver == SQLDatabaseDriver.SQLITE
        ):
            from zenml.zen_stores.migrations.backup.sqlalchemy import (
                FileDatabaseBackupEngine,
            )

            backup_engine_class = FileDatabaseBackupEngine

        elif strategy == DatabaseBackupStrategy.DATABASE:
            from zenml.zen_stores.migrations.backup.sqlalchemy import (
                DBCloneDatabaseBackupEngine,
            )

            backup_engine_class = DBCloneDatabaseBackupEngine

        elif strategy == DatabaseBackupStrategy.IN_MEMORY:
            from zenml.zen_stores.migrations.backup.sqlalchemy import (
                InMemoryDatabaseBackupEngine,
            )

            backup_engine_class = InMemoryDatabaseBackupEngine

        elif strategy == DatabaseBackupStrategy.MYDUMPER:
            from zenml.zen_stores.migrations.backup.mydumper import (
                MyDumperDatabaseBackupEngine,
            )

            backup_engine_class = MyDumperDatabaseBackupEngine
        elif strategy == DatabaseBackupStrategy.DISABLED:
            from zenml.zen_stores.migrations.backup.base import (
                DisabledDatabaseBackupEngine,
            )

            backup_engine_class = DisabledDatabaseBackupEngine
        elif strategy == DatabaseBackupStrategy.CUSTOM:
            custom_backup_engine = self.config.custom_backup_engine
            if custom_backup_engine is None:
                raise ValueError("Custom backup engine not set.")

            try:
                backup_engine_class = source_utils.load(custom_backup_engine)
            except Exception as e:
                raise ValueError(
                    f"Failed to load custom backup engine `{custom_backup_engine}`"
                ) from e
        else:
            raise ValueError(f"Invalid backup strategy: {strategy}.")

        return backup_engine_class(
            config=self.config,
            location=location,
        )

    def migrate_database(self) -> None:
        """Migrate the database to the head as defined by the python package.

        Raises:
            RuntimeError: If the database exists and is not empty but has never
                been migrated with alembic before.
        """
        alembic_logger = logging.getLogger("alembic")

        # remove all existing handlers
        while len(alembic_logger.handlers):
            alembic_logger.removeHandler(alembic_logger.handlers[0])

        logging_level = get_logging_level()

        # suppress alembic info logging if the zenml logging level is not debug
        if logging_level == LoggingLevels.DEBUG:
            alembic_logger.setLevel(logging.DEBUG)
        else:
            alembic_logger.setLevel(logging.WARNING)

        alembic_logger.addHandler(ZenMLConsoleHandler())

        # We need to account for 3 distinct cases here:
        # 1. the database is completely empty (not initialized)
        # 2. the database is not empty and has been migrated with alembic before
        # 3. the database is not empty, but has never been migrated with alembic
        #   before (i.e. was created with SQLModel back when alembic wasn't
        #   used). We don't support this direct upgrade case anymore.
        current_revisions = self.alembic.current_revisions()
        head_revisions = self.alembic.head_revisions()
        if len(current_revisions) >= 1:
            # Case 2: the database has been migrated with alembic before. Just
            # upgrade to the latest revision.
            if len(current_revisions) > 1:
                logger.warning(
                    "The ZenML database has more than one migration head "
                    "revision. This is not expected and might indicate a "
                    "database migration problem. Please raise an issue on "
                    "GitHub if you encounter this."
                )

            logger.debug("Current revisions: %s", current_revisions)
            logger.debug("Head revisions: %s", head_revisions)

            # If the current revision and head revision don't match, a database
            # migration that changes the database structure or contents may
            # actually be performed, in which case we enable the backup
            # functionality. We only enable the backup functionality if the
            # database will actually be changed, to avoid the overhead for
            # unnecessary backups.
            backup_enabled = (
                self.config.backup_strategy != DatabaseBackupStrategy.DISABLED
                and set(current_revisions) != set(head_revisions)
            )

            backup_context: ContextManager[None] = nullcontext()
            if backup_enabled:
                backup_context = (
                    self.db_backup_engine.backup_database_context()
                )

            with backup_context:
                try:
                    self.alembic.upgrade()
                except Exception as e:
                    raise RuntimeError(
                        f"The database migration failed: {str(e)}"
                    ) from e

        elif self.alembic.db_is_empty():
            # Case 1: the database is empty. We can just create the
            # tables from scratch with from SQLModel. After tables are
            # created we put an alembic revision to latest and initialize
            # the settings table with needed info.
            logger.info("Creating database tables")
            with self.engine.begin() as conn:
                SQLModel.metadata.create_all(conn)
            with Session(self.engine) as session:
                server_config = ServerConfiguration.get_server_config()

                # Initialize the settings
                id_ = (
                    server_config.external_server_id
                    or GlobalConfiguration().user_id
                )
                session.add(
                    ServerSettingsSchema(
                        id=id_,
                        server_name=server_config.server_name,
                        # We always initialize the server as inactive and decide
                        # whether to activate it later in `_initialize_database`
                        active=False,
                        enable_analytics=GlobalConfiguration().analytics_opt_in,
                        display_announcements=server_config.display_announcements,
                        display_updates=server_config.display_updates,
                        logo_url=None,
                        onboarding_state=None,
                    )
                )
                session.commit()
            self.alembic.stamp("head")
        else:
            # Case 3: the database is not empty, but has never been
            # migrated with alembic before. We don't support this direct
            # upgrade case anymore. The user needs to run a two-step
            # upgrade.
            raise RuntimeError(
                "The ZenML database has never been migrated with alembic "
                "before. This can happen if you are performing a direct "
                "upgrade from a really old version of ZenML. This direct "
                "upgrade path is not supported anymore. Please upgrade "
                "your ZenML installation first to 0.54.0 or an earlier "
                "version and then to the latest version."
            )

        # If an alembic migration took place, all non-custom flavors are purged
        #  and the FlavorRegistry recreates all in-built and integration
        #  flavors in the db.
        revisions_afterwards = self.alembic.current_revisions()

        if current_revisions != revisions_afterwards:
            try:
                if current_revisions and version.parse(
                    current_revisions[0]
                ) < version.parse("0.57.1"):
                    # We want to send the missing user enriched events for users
                    # which were created pre 0.57.1 and only on one upgrade
                    self._should_send_user_enriched_events = True
            except version.InvalidVersion:
                # This can happen if the database is not currently
                # stamped with an official ZenML version (e.g. in
                # development environments).
                pass

            self._sync_flavors()

    def _sync_flavors(self) -> None:
        """Purge all in-built and integration flavors from the DB and sync."""
        FlavorRegistry().register_flavors(store=self)

    def get_store_info(self, force_refresh: bool = False) -> ServerModel:
        """Get information about the store.

        Args:
            force_refresh: Ignored, the information is always fresh.

        Returns:
            Information about the store.
        """
        model = super().get_store_info()
        sql_url = make_url(self.config.url)
        model.database_type = ServerDatabaseType(sql_url.drivername)
        settings = self.get_server_settings(hydrate=True)
        # Fetch the deployment ID from the database and use it to replace
        # the one fetched from the global configuration
        model.id = settings.server_id
        model.name = settings.server_name
        model.active = settings.active
        model.last_user_activity = settings.last_user_activity
        model.analytics_enabled = settings.enable_analytics
        return model

    def get_deployment_id(self) -> UUID:
        """Get the ID of the deployment.

        Returns:
            The ID of the deployment.

        Raises:
            KeyError: If the deployment ID could not be loaded from the
                database.
        """
        # Fetch the deployment ID from the database
        with Session(self.engine) as session:
            identity = session.exec(select(ServerSettingsSchema)).first()

            if identity is None:
                raise KeyError(
                    "The deployment ID could not be loaded from the database."
                )
            return identity.id

    # -------------------- Server Settings --------------------

    def _get_server_settings(self, session: Session) -> ServerSettingsSchema:
        """Get the server settings or fail.

        Args:
            session: SQLAlchemy session to use.

        Returns:
            The settings table.

        Raises:
            RuntimeError: If the settings table is not found.
        """
        settings = session.exec(select(ServerSettingsSchema)).first()

        if settings is None:
            raise RuntimeError("The server settings have not been initialized")

        return settings

    def get_server_settings(
        self, hydrate: bool = True
    ) -> ServerSettingsResponse:
        """Get the server settings.

        Args:
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The server settings.
        """
        with Session(self.engine) as session:
            settings = self._get_server_settings(session=session)
            return settings.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def update_server_settings(
        self, settings_update: ServerSettingsUpdate
    ) -> ServerSettingsResponse:
        """Update the server settings.

        Args:
            settings_update: The server settings update.

        Returns:
            The updated server settings.
        """
        with Session(self.engine) as session:
            settings = self._get_server_settings(session=session)

            analytics_metadata = settings_update.model_dump(
                include={
                    "enable_analytics",
                    "display_announcements",
                    "display_updates",
                },
                exclude_none=True,
            )
            # Filter to only include the values that changed in this update
            analytics_metadata = {
                key: value
                for key, value in analytics_metadata.items()
                if getattr(settings, key) != value
            }

            track(
                event=AnalyticsEvent.SERVER_SETTINGS_UPDATED,
                metadata=analytics_metadata,
            )

            settings.update(settings_update)
            session.add(settings)
            session.commit()
            session.refresh(settings)

            return settings.to_model(
                include_metadata=True, include_resources=True
            )

    def _update_last_user_activity_timestamp(
        self, last_user_activity: datetime
    ) -> None:
        """Update the last user activity timestamp.

        Args:
            last_user_activity: The timestamp of latest user activity
                traced by server instance.
        """
        with Session(self.engine) as session:
            settings = self._get_server_settings(session=session)

            if last_user_activity < settings.last_user_activity.replace(
                tzinfo=None
            ):
                return

            settings.last_user_activity = last_user_activity
            # `updated` kept intentionally unchanged here
            session.add(settings)
            session.commit()
            session.refresh(settings)

    def get_onboarding_state(self) -> List[str]:
        """Get the server onboarding state.

        Returns:
            The server onboarding state.
        """
        with Session(self.engine) as session:
            settings = self._get_server_settings(session=session)
            if settings.onboarding_state:
                self._cached_onboarding_state = set(
                    json.loads(settings.onboarding_state)
                )
                return list(self._cached_onboarding_state)
            else:
                return []

    def _update_onboarding_state(
        self, completed_steps: Set[str], session: Session
    ) -> None:
        """Update the server onboarding state.

        Args:
            completed_steps: Newly completed onboarding steps.
            session: DB session.
        """
        if self._cached_onboarding_state and completed_steps.issubset(
            self._cached_onboarding_state
        ):
            # All the onboarding steps are already completed, no need to query
            # the DB
            return

        settings = self._get_server_settings(session=session)
        settings.update_onboarding_state(completed_steps=completed_steps)
        session.add(settings)
        session.commit()
        session.refresh(settings)

        assert settings.onboarding_state
        self._cached_onboarding_state = set(
            json.loads(settings.onboarding_state)
        )

    def update_onboarding_state(self, completed_steps: Set[str]) -> None:
        """Update the server onboarding state.

        Args:
            completed_steps: Newly completed onboarding steps.
        """
        with Session(self.engine) as session:
            self._update_onboarding_state(
                completed_steps=completed_steps, session=session
            )

    def activate_server(
        self, request: ServerActivationRequest
    ) -> Optional[UserResponse]:
        """Activate the server and optionally create the default admin user.

        Args:
            request: The server activation request.

        Returns:
            The default admin user that was created, if any.

        Raises:
            IllegalOperationError: If the server is already active.
        """
        with Session(self.engine) as session:
            settings = self._get_server_settings(session=session)

            if settings.active:
                # The server can only be activated once
                raise IllegalOperationError("The server is already active.")

            settings.update(request)
            settings.active = True
            session.add(settings)
            session.commit()

        # Update the server settings to reflect the activation
        self.update_server_settings(request)

        if request.admin_username and request.admin_password is not None:
            # Create the default admin user
            return self.create_user(
                UserRequest(
                    name=request.admin_username,
                    active=True,
                    password=request.admin_password,
                    is_admin=True,
                )
            )

        return None

    def _auto_activate_server(self) -> None:
        """Automatically activate the server if needed."""
        settings = self.get_server_settings()

        if settings.active:
            # Activation only happens once
            return

        if not self._activate_server_at_initialization():
            # The server is not configured to be activated automatically
            return

        # Activate the server
        request = ServerActivationRequest()
        if self._create_default_user_on_db_init():
            # Create the default admin user too, if needed

            request.admin_username = os.getenv(
                ENV_ZENML_DEFAULT_USER_NAME, DEFAULT_USERNAME
            )
            request.admin_password = os.getenv(
                ENV_ZENML_DEFAULT_USER_PASSWORD, DEFAULT_PASSWORD
            )

        self.activate_server(request)

    # ------------------------- API Keys -------------------------

    def _get_api_key(
        self,
        service_account_id: UUID,
        api_key_name_or_id: Union[str, UUID],
        session: Session,
    ) -> APIKeySchema:
        """Helper method to fetch an API key by name or ID.

        Args:
            service_account_id: The ID of the service account for which to
                fetch the API key.
            api_key_name_or_id: The name or ID of the API key to get.
            session: The database session to use for the query.

        Returns:
            The requested API key.

        Raises:
            KeyError: if the name or ID does not identify an API key that is
                configured for the given service account.
        """
        # Fetch the service account, to make sure it exists
        service_account = self._get_account_schema(
            service_account_id, session=session, service_account=True
        )

        if uuid_utils.is_valid_uuid(api_key_name_or_id):
            filter_params = APIKeySchema.id == uuid_utils.to_uuid(
                api_key_name_or_id
            )
        else:
            filter_params = APIKeySchema.name == api_key_name_or_id

        api_key = session.exec(
            select(APIKeySchema)
            .where(filter_params)
            .where(APIKeySchema.service_account_id == service_account.id)
        ).first()

        if api_key is None:
            raise KeyError(
                f"An API key with ID or name '{api_key_name_or_id}' is not "
                f"configured for service account with ID "
                f"'{service_account_id}'."
            )
        return api_key

    def create_api_key(
        self, service_account_id: UUID, api_key: APIKeyRequest
    ) -> APIKeyResponse:
        """Create a new API key for a service account.

        Args:
            service_account_id: The ID of the service account for which to
                create the API key.
            api_key: The API key to create.

        Returns:
            The created API key.

        Raises:
            EntityExistsError: If an API key with the same name is already
                configured for the same service account.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=api_key, session=session)

            # Fetch the service account
            service_account = self._get_account_schema(
                service_account_id, session=session, service_account=True
            )

            # Check if a key with the same name already exists for the same
            # service account
            try:
                self._get_api_key(
                    service_account_id=service_account.id,
                    api_key_name_or_id=api_key.name,
                    session=session,
                )
                raise EntityExistsError(
                    f"Unable to register API key with name '{api_key.name}': "
                    "Found an existing API key with the same name configured "
                    f"for the same '{service_account.name}' service account."
                )
            except KeyError:
                pass

            new_api_key, key_value = APIKeySchema.from_request(
                service_account_id=service_account.id,
                request=api_key,
            )
            session.add(new_api_key)
            session.commit()

            api_key_model = new_api_key.to_model(
                include_metadata=True, include_resources=True
            )
            api_key_model.set_key(key_value)
            return api_key_model

    def get_api_key(
        self,
        service_account_id: UUID,
        api_key_name_or_id: Union[str, UUID],
        hydrate: bool = True,
    ) -> APIKeyResponse:
        """Get an API key for a service account.

        Args:
            service_account_id: The ID of the service account for which to fetch
                the API key.
            api_key_name_or_id: The name or ID of the API key to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The API key with the given ID.
        """
        with Session(self.engine) as session:
            api_key = self._get_api_key(
                service_account_id=service_account_id,
                api_key_name_or_id=api_key_name_or_id,
                session=session,
            )
            return api_key.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def get_internal_api_key(
        self, api_key_id: UUID, hydrate: bool = True
    ) -> APIKeyInternalResponse:
        """Get internal details for an API key by its unique ID.

        Args:
            api_key_id: The ID of the API key to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The internal details for the API key with the given ID.

        Raises:
            KeyError: if the API key doesn't exist.
        """
        with Session(self.engine) as session:
            api_key = session.exec(
                select(APIKeySchema).where(APIKeySchema.id == api_key_id)
            ).first()
            if api_key is None:
                raise KeyError(f"API key with ID {api_key_id} not found.")
            return api_key.to_internal_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_api_keys(
        self,
        service_account_id: UUID,
        filter_model: APIKeyFilter,
        hydrate: bool = False,
    ) -> Page[APIKeyResponse]:
        """List all API keys for a service account matching the given filter criteria.

        Args:
            service_account_id: The ID of the service account for which to list
                the API keys.
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all API keys matching the filter criteria.
        """
        with Session(self.engine) as session:
            # Fetch the service account
            service_account = self._get_account_schema(
                service_account_id, session=session, service_account=True
            )

            filter_model.set_service_account(service_account.id)
            query = select(APIKeySchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=APIKeySchema,
                filter_model=filter_model,
                hydrate=hydrate,
            )

    def update_api_key(
        self,
        service_account_id: UUID,
        api_key_name_or_id: Union[str, UUID],
        api_key_update: APIKeyUpdate,
    ) -> APIKeyResponse:
        """Update an API key for a service account.

        Args:
            service_account_id: The ID of the service account for which to update
                the API key.
            api_key_name_or_id: The name or ID of the API key to update.
            api_key_update: The update request on the API key.

        Returns:
            The updated API key.

        Raises:
            EntityExistsError: if the API key update would result in a name
                conflict with an existing API key for the same service account.
        """
        with Session(self.engine) as session:
            api_key = self._get_api_key(
                service_account_id=service_account_id,
                api_key_name_or_id=api_key_name_or_id,
                session=session,
            )

            if api_key_update.name and api_key.name != api_key_update.name:
                # Check if a key with the new name already exists for the same
                # service account
                try:
                    self._get_api_key(
                        service_account_id=service_account_id,
                        api_key_name_or_id=api_key_update.name,
                        session=session,
                    )

                    raise EntityExistsError(
                        f"Unable to update API key with name "
                        f"'{api_key_update.name}': Found an existing API key "
                        "with the same name configured for the same "
                        f"'{api_key.service_account.name}' service account."
                    )
                except KeyError:
                    pass

            api_key.update(update=api_key_update)
            session.add(api_key)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(api_key)
            return api_key.to_model(
                include_metadata=True, include_resources=True
            )

    def update_internal_api_key(
        self, api_key_id: UUID, api_key_update: APIKeyInternalUpdate
    ) -> APIKeyResponse:
        """Update an API key with internal details.

        Args:
            api_key_id: The ID of the API key.
            api_key_update: The update request on the API key.

        Returns:
            The updated API key.

        Raises:
            KeyError: if the API key doesn't exist.
        """
        with Session(self.engine) as session:
            api_key = session.exec(
                select(APIKeySchema).where(APIKeySchema.id == api_key_id)
            ).first()

            if not api_key:
                raise KeyError(f"API key with ID {api_key_id} not found.")

            api_key.internal_update(update=api_key_update)
            session.add(api_key)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(api_key)
            return api_key.to_model(
                include_metadata=True, include_resources=True
            )

    def rotate_api_key(
        self,
        service_account_id: UUID,
        api_key_name_or_id: Union[str, UUID],
        rotate_request: APIKeyRotateRequest,
    ) -> APIKeyResponse:
        """Rotate an API key for a service account.

        Args:
            service_account_id: The ID of the service account for which to
                rotate the API key.
            api_key_name_or_id: The name or ID of the API key to rotate.
            rotate_request: The rotate request on the API key.

        Returns:
            The updated API key.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=rotate_request, session=session
            )

            api_key = self._get_api_key(
                service_account_id=service_account_id,
                api_key_name_or_id=api_key_name_or_id,
                session=session,
            )

            _, new_key = api_key.rotate(rotate_request)
            session.add(api_key)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(api_key)
            api_key_model = api_key.to_model()
            api_key_model.set_key(new_key)

            return api_key_model

    def delete_api_key(
        self,
        service_account_id: UUID,
        api_key_name_or_id: Union[str, UUID],
    ) -> None:
        """Delete an API key for a service account.

        Args:
            service_account_id: The ID of the service account for which to
                delete the API key.
            api_key_name_or_id: The name or ID of the API key to delete.
        """
        with Session(self.engine) as session:
            api_key = self._get_api_key(
                service_account_id=service_account_id,
                api_key_name_or_id=api_key_name_or_id,
                session=session,
            )

            session.delete(api_key)
            session.commit()

    # -------------------- API Transactions --------------------

    def _get_api_transaction(
        self,
        api_transaction_id: UUID,
        session: Session,
        method: Optional[str] = None,
        url: Optional[str] = None,
    ) -> ApiTransactionSchema:
        """Retrieve or create a new API transaction.

        Args:
            api_transaction_id: The ID of the API transaction to retrieve.
            session: The session to use for the query.
            method: The HTTP method of the API transaction.
            url: The URL of the API transaction.

        Returns:
            The API transaction.

        Raises:
            KeyError: If the API transaction does not exist.
            EntityExistsError: If the API transaction exists but is not owned by
                the current user.
        """
        api_transaction_schema = session.exec(
            select(ApiTransactionSchema).where(
                ApiTransactionSchema.id == api_transaction_id
            )
        ).first()

        if not api_transaction_schema:
            raise KeyError(
                f"API transaction with ID {api_transaction_id} not found."
            )

        # As a security measure, we don't allow users to access other users'
        # API transactions.
        if (
            api_transaction_schema.user_id
            != self._get_active_user(session=session).id
        ):
            raise EntityExistsError(
                f"Unable to create API transaction with ID "
                f"{api_transaction_id}: A transaction with "
                "the same ID already exists for a different user."
            )

        # As another security measure, we don't allow the same transaction
        # ID to be used with different method or URL.
        if (
            method is not None
            and api_transaction_schema.method != method
            or url is not None
            and api_transaction_schema.url != url
        ):
            raise EntityExistsError(
                f"Unable to get API transaction with ID "
                f"{api_transaction_id}: A transaction with "
                "the same ID already exists with a different method or URL."
            )

        return api_transaction_schema

    def cleanup_expired_api_transactions(
        self,
        batch_size: int,
    ) -> int:
        """Delete a bounded batch of completed API transactions that expired.

        Args:
            batch_size: Maximum number of expired transactions to delete.

        Returns:
            The number of deleted API transactions.
        """
        with Session(self.engine) as session:
            expired_transaction_ids = (
                select(ApiTransactionSchema.id)
                .where(
                    col(ApiTransactionSchema.completed),
                    col(ApiTransactionSchema.expired) < utc_now(),
                )
                .order_by(
                    col(ApiTransactionSchema.expired),
                    col(ApiTransactionSchema.id),
                )
                .limit(batch_size)
                .subquery()
            )

            # Keep cleanup as a short parent-table DELETE. The existing
            # ON DELETE CASCADE foreign key removes result rows in the same
            # statement, and avoiding SELECT FOR UPDATE keeps this maintenance
            # task from competing with request-path transaction inserts.
            result = session.execute(
                delete(ApiTransactionSchema).where(
                    col(ApiTransactionSchema.id).in_(
                        select(expired_transaction_ids.c.id)
                    )
                )
            )

            session.commit()
            return max(result.rowcount or 0, 0)  # type: ignore[attr-defined]

    def get_or_create_api_transaction(
        self, api_transaction: ApiTransactionRequest
    ) -> Tuple[ApiTransactionResponse, bool]:
        """Retrieve or create a new API transaction.

        Args:
            api_transaction: The API transaction to retrieve or create.

        Returns:
            The API transaction and a boolean indicating whether the transaction
            was created.

        Raises:
            KeyError: If the API transaction cannot be retrieved after a
                concurrent create conflict.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=api_transaction, session=session
            )

            created = False
            for retry in range(2):
                api_transaction_schema = ApiTransactionSchema.from_request(
                    api_transaction
                )
                session.add(api_transaction_schema)
                try:
                    session.commit()
                    created = True
                    break
                except IntegrityError:
                    # We have to rollback the failed session first in order to
                    # continue using it.
                    session.rollback()
                    try:
                        api_transaction_schema = self._get_api_transaction(
                            api_transaction_id=api_transaction_schema.id,
                            method=api_transaction.method,
                            url=api_transaction.url,
                            session=session,
                        )
                    except KeyError:
                        if retry == 0:
                            continue
                        raise

                    break

            return (
                api_transaction_schema.to_model(
                    include_metadata=True, include_resources=True
                ),
                created,
            )

    def get_api_transaction_result(
        self, api_transaction_id: UUID
    ) -> Optional[str]:
        """Get the result of an API transaction.

        Args:
            api_transaction_id: The ID of the API transaction to get the result for.

        Returns:
            The result of the API transaction.
        """
        with Session(self.engine) as session:
            result_schema = session.exec(
                select(ApiTransactionResultSchema).where(
                    ApiTransactionResultSchema.id == api_transaction_id
                )
            ).first()
            if result_schema is not None:
                data = result_schema.result
                return gzip.decompress(data).decode("utf-8")
            return None

    def finalize_api_transaction(
        self,
        api_transaction_id: UUID,
        api_transaction_update: ApiTransactionUpdate,
    ) -> None:
        """Finalize an API transaction.

        Args:
            api_transaction_id: The ID of the API transaction to update.
            api_transaction_update: The update to be applied to the API transaction.

        Raises:
            ApiTransactionResultTooLargeError: If the compressed result is too
                large to store.
            KeyError: If the API transaction is not found.
        """
        with Session(self.engine) as session:
            updated = utc_now()
            expired = updated + timedelta(
                seconds=api_transaction_update.cache_time
            )

            result_value = api_transaction_update.get_result()
            if result_value is not None:
                payload = result_value.encode("utf-8")
                payload = gzip.compress(payload)
                if len(payload) > MEDIUMBLOB_MAX_LENGTH:
                    raise ApiTransactionResultTooLargeError(
                        "Compressed result for API transaction "
                        f"{api_transaction_id} is {len(payload)} bytes, which "
                        "exceeds the maximum supported size of "
                        f"{MEDIUMBLOB_MAX_LENGTH} bytes."
                    )
                result_schema = ApiTransactionResultSchema(
                    id=api_transaction_id,
                    result=payload,
                )
                session.add(result_schema)
                session.flush()

            result = session.execute(
                update(ApiTransactionSchema)
                .where(col(ApiTransactionSchema.id) == api_transaction_id)
                .values(
                    completed=True,
                    updated=updated,
                    expired=expired,
                )
            )

            if result.rowcount == 0:  # type: ignore[attr-defined]
                # The result is also rolled back
                raise KeyError(
                    f"API transaction with ID {api_transaction_id} not found."
                )

            session.commit()

    def delete_api_transaction(self, api_transaction_id: UUID) -> None:
        """Delete an API transaction.

        Args:
            api_transaction_id: The ID of the API transaction to delete.
        """
        with Session(self.engine) as session:
            session.execute(
                delete(ApiTransactionSchema).where(
                    col(ApiTransactionSchema.id) == api_transaction_id
                )
            )
            session.commit()

    # -------------------- Services --------------------

    @staticmethod
    def _fail_if_service_with_config_exists(
        service_request: ServiceRequest, session: Session
    ) -> None:
        """Raise an exception if a service with same name/config exists.

        Args:
            service_request: The service to check for.
            session: The database session to use for the query.

        Raises:
            EntityExistsError: If a service with the given name and
                type already exists.
        """
        # Check if service with the same domain key (name, config, project)
        # already exists
        existing_domain_service = session.exec(
            select(ServiceSchema).where(
                ServiceSchema.config
                == base64.b64encode(
                    json.dumps(
                        service_request.config,
                        sort_keys=False,
                    ).encode("utf-8")
                )
            )
        ).first()

        if existing_domain_service:
            raise EntityExistsError(
                f"Unable to create service '{service_request.name}' with the "
                "given configuration: A service with the same configuration "
                "already exists."
            )

    def create_service(self, service: ServiceRequest) -> ServiceResponse:
        """Create a new service.

        Args:
            service: The service to create.

        Returns:
            The newly created service.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=service, session=session)
            # Check if a service with the given name already exists
            self._fail_if_service_with_config_exists(
                service_request=service,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=service,
                reference_schema=PipelineRunSchema,
                reference_id=service.pipeline_run_id,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=service,
                reference_schema=ModelVersionSchema,
                reference_id=service.model_version_id,
                session=session,
            )

            service_schema = ServiceSchema.from_request(service)
            logger.debug("Creating service: %s", service_schema)
            session.add(service_schema)
            session.commit()

            return service_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def get_service(
        self, service_id: UUID, hydrate: bool = True
    ) -> ServiceResponse:
        """Get a service.

        Args:
            service_id: The ID of the service to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The service.
        """
        with Session(self.engine) as session:
            service = self._get_schema_by_id(
                resource_id=service_id,
                schema_class=ServiceSchema,
                session=session,
            )
            return service.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_services(
        self, filter_model: ServiceFilter, hydrate: bool = False
    ) -> Page[ServiceResponse]:
        """List all services matching the given filter criteria.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all services matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=filter_model,
                session=session,
            )
            query = select(ServiceSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ServiceSchema,
                filter_model=filter_model,
                hydrate=hydrate,
            )

    def update_service(
        self, service_id: UUID, update: ServiceUpdate
    ) -> ServiceResponse:
        """Update a service.

        Args:
            service_id: The ID of the service to update.
            update: The update to be applied to the service.

        Returns:
            The updated service.
        """
        with Session(self.engine) as session:
            existing_service = self._get_schema_by_id(
                resource_id=service_id,
                schema_class=ServiceSchema,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=existing_service,
                reference_schema=ModelVersionSchema,
                reference_id=update.model_version_id,
                session=session,
            )

            # Update the schema itself.
            existing_service.update(update=update)
            logger.debug("Updated service: %s", existing_service)
            session.add(existing_service)
            session.commit()
            session.refresh(existing_service)
            return existing_service.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_service(self, service_id: UUID) -> None:
        """Delete a service.

        Args:
            service_id: The ID of the service to delete.
        """
        with Session(self.engine) as session:
            existing_service = self._get_schema_by_id(
                resource_id=service_id,
                schema_class=ServiceSchema,
                session=session,
            )

            # Delete the service
            session.delete(existing_service)
            session.commit()

    # -------------------- Artifacts --------------------

    def create_artifact(self, artifact: ArtifactRequest) -> ArtifactResponse:
        """Creates a new artifact.

        Args:
            artifact: The artifact to create.

        Returns:
            The newly created artifact.
        """
        validate_name(artifact)
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=artifact, session=session)

            # Check if an artifact with the given name already exists
            self._verify_name_uniqueness(
                resource=artifact,
                schema=ArtifactSchema,
                session=session,
            )

            # Create the artifact.
            artifact_schema = ArtifactSchema.from_request(artifact)

            session.add(artifact_schema)
            session.commit()

            # Save tags of the artifact.
            self._attach_tags_to_resources(
                tags=artifact.tags,
                resources=artifact_schema,
                session=session,
            )
            session.refresh(artifact_schema)

            return artifact_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def get_artifact(
        self, artifact_id: UUID, hydrate: bool = True
    ) -> ArtifactResponse:
        """Gets an artifact.

        Args:
            artifact_id: The ID of the artifact to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The artifact.
        """
        with Session(self.engine) as session:
            artifact = self._get_schema_by_id(
                resource_id=artifact_id,
                schema_class=ArtifactSchema,
                session=session,
            )
            return artifact.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_artifacts(
        self, filter_model: ArtifactFilter, hydrate: bool = False
    ) -> Page[ArtifactResponse]:
        """List all artifacts matching the given filter criteria.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all artifacts matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=filter_model,
                session=session,
            )
            query = select(ArtifactSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ArtifactSchema,
                filter_model=filter_model,
                hydrate=hydrate,
            )

    def update_artifact(
        self, artifact_id: UUID, artifact_update: ArtifactUpdate
    ) -> ArtifactResponse:
        """Updates an artifact.

        Args:
            artifact_id: The ID of the artifact to update.
            artifact_update: The update to be applied to the artifact.

        Returns:
            The updated artifact.
        """
        with Session(self.engine) as session:
            existing_artifact = self._get_schema_by_id(
                resource_id=artifact_id,
                schema_class=ArtifactSchema,
                session=session,
            )

            self._verify_name_uniqueness(
                resource=artifact_update,
                schema=existing_artifact,
                session=session,
            )

            # Update the schema itself.
            existing_artifact.update(artifact_update=artifact_update)
            session.add(existing_artifact)
            session.commit()
            session.refresh(existing_artifact)

            # Handle tag updates.
            self._attach_tags_to_resources(
                tags=artifact_update.add_tags,
                resources=existing_artifact,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=artifact_update.remove_tags,
                resources=existing_artifact,
                session=session,
            )
            session.refresh(existing_artifact)
            return existing_artifact.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_artifact(self, artifact_id: UUID) -> None:
        """Deletes an artifact.

        Args:
            artifact_id: The ID of the artifact to delete.
        """
        with Session(self.engine) as session:
            existing_artifact = self._get_schema_by_id(
                resource_id=artifact_id,
                schema_class=ArtifactSchema,
                session=session,
            )
            session.delete(existing_artifact)
            session.commit()

    # -------------------- Artifact Versions --------------------

    def _get_or_create_artifact_for_name(
        self,
        name: str,
        project_id: UUID,
        has_custom_name: bool,
        session: Session,
    ) -> ArtifactSchema:
        """Get or create an artifact with a specific name.

        Args:
            name: The artifact name.
            project_id: The project ID.
            has_custom_name: Whether the artifact has a custom name.
            session: DB session.

        Returns:
            Schema of the artifact.
        """
        artifact_query = (
            select(ArtifactSchema)
            .where(ArtifactSchema.name == name)
            .where(ArtifactSchema.project_id == project_id)
        )
        artifact = session.exec(artifact_query).first()

        if artifact is None:
            try:
                artifact_request = ArtifactRequest(
                    name=name,
                    project=project_id,
                    has_custom_name=has_custom_name,
                )
                self._set_request_user_id(
                    request_model=artifact_request, session=session
                )
                artifact = ArtifactSchema.from_request(artifact_request)
                session.add(artifact)
                session.commit()
                session.refresh(artifact)
            except IntegrityError:
                # We have to rollback the failed session first in order to
                # continue using it
                session.rollback()
                # We failed to create the artifact due to the unique constraint
                # for artifact names -> The artifact was already created, we can
                # just fetch it from the DB now
                artifact = session.exec(artifact_query).one()

        if artifact.has_custom_name is False and has_custom_name:
            # If a new version with custom name was created for an artifact
            # that previously had no custom name, we update it.
            artifact.has_custom_name = True
            session.commit()
            session.refresh(artifact)

        return artifact

    def _get_next_numeric_version_for_artifact(
        self, session: Session, artifact_id: UUID
    ) -> int:
        """Get the next numeric version for an artifact.

        Args:
            session: DB session.
            artifact_id: ID of the artifact for which to get the next numeric
                version.

        Returns:
            The next numeric version.
        """
        current_max_version = session.exec(
            select(func.max(ArtifactVersionSchema.version_number)).where(
                ArtifactVersionSchema.artifact_id == artifact_id
            )
        ).first()

        if current_max_version is None:
            return 1
        else:
            return int(current_max_version) + 1

    def create_artifact_version(
        self, artifact_version: ArtifactVersionRequest
    ) -> ArtifactVersionResponse:
        """Create an artifact version.

        Args:
            artifact_version: The artifact version to create.

        Raises:
            EntityExistsError: If an artifact version with the same name
                already exists.
            EntityCreationError: If the artifact version creation failed.

        Returns:
            The created artifact version.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=artifact_version, session=session
            )

            self._get_reference_schema_by_id(
                resource=artifact_version,
                reference_schema=StackComponentSchema,
                reference_id=artifact_version.artifact_store_id,
                session=session,
                reference_type="artifact store",
            )

            if artifact_name := artifact_version.artifact_name:
                artifact_schema = self._get_or_create_artifact_for_name(
                    name=artifact_name,
                    project_id=artifact_version.project,
                    has_custom_name=artifact_version.has_custom_name,
                    session=session,
                )
                artifact_version.artifact_id = artifact_schema.id

            assert artifact_version.artifact_id

            artifact_version_schema: Optional[ArtifactVersionSchema] = None

            if artifact_version.version is None:
                # No explicit version in the request -> We will try to
                # auto-increment the numeric version of the artifact version
                remaining_tries = MAX_RETRIES_FOR_VERSIONED_ENTITY_CREATION
                while remaining_tries > 0:
                    remaining_tries -= 1
                    try:
                        artifact_version.version = str(
                            self._get_next_numeric_version_for_artifact(
                                session=session,
                                artifact_id=artifact_version.artifact_id,
                            )
                        )

                        artifact_version_schema = (
                            ArtifactVersionSchema.from_request(
                                artifact_version
                            )
                        )
                        session.add(artifact_version_schema)
                        session.commit()
                    except IntegrityError:
                        # We have to rollback the failed session first in order
                        # to continue using it
                        session.rollback()
                        if remaining_tries == 0:
                            raise EntityCreationError(
                                f"Failed to create version for artifact "
                                f"{artifact_schema.name}. This is most likely "
                                "caused by multiple parallel requests that try "
                                "to create versions for this artifact in the "
                                "database."
                            )
                        else:
                            attempt = (
                                MAX_RETRIES_FOR_VERSIONED_ENTITY_CREATION
                                - remaining_tries
                            )
                            sleep_duration = exponential_backoff_with_jitter(
                                attempt=attempt
                            )

                            logger.debug(
                                "Failed to create artifact version %s "
                                "(version %s) due to an integrity error. "
                                "Retrying in %f seconds.",
                                artifact_schema.name,
                                artifact_version.version,
                                sleep_duration,
                            )
                            time.sleep(sleep_duration)
                    else:
                        break
            else:
                # An explicit version was specified for the artifact version.
                # We don't do any incrementing and fail immediately if the
                # version already exists.
                try:
                    artifact_version_schema = (
                        ArtifactVersionSchema.from_request(artifact_version)
                    )
                    session.add(artifact_version_schema)
                    session.commit()
                except IntegrityError:
                    # We have to rollback the failed session first in order
                    # to continue using it
                    session.rollback()
                    raise EntityExistsError(
                        f"Unable to create artifact version "
                        f"{artifact_schema.name} (version "
                        f"{artifact_version.version}): An artifact with the "
                        "same name and version already exists."
                    )

            assert artifact_version_schema is not None

            # Save visualizations of the artifact
            if artifact_version.visualizations:
                for vis in artifact_version.visualizations:
                    vis_schema = ArtifactVisualizationSchema.from_model(
                        artifact_visualization_request=vis,
                        artifact_version_id=artifact_version_schema.id,
                    )
                    session.add(vis_schema)
                session.commit()

            # Save tags of the artifact
            self._attach_tags_to_resources(
                tags=artifact_version.tags,
                resources=artifact_version_schema,
                session=session,
            )

            # Save metadata of the artifact
            if artifact_version.metadata:
                values: Dict[str, "MetadataType"] = {}
                types: Dict[str, "MetadataTypeEnum"] = {}
                for key, value in artifact_version.metadata.items():
                    # Skip metadata that is too large to be stored in the DB.
                    if len(json.dumps(value)) > TEXT_FIELD_MAX_LENGTH:
                        logger.warning(
                            f"Metadata value for key '{key}' is too large to be "
                            "stored in the database. Skipping."
                        )
                        continue
                    # Skip metadata that is not of a supported type.
                    try:
                        metadata_type = get_metadata_type(value)
                    except ValueError as e:
                        logger.warning(
                            f"Metadata value for key '{key}' is not of a "
                            f"supported type. Skipping. Full error: {e}"
                        )
                        continue
                    values[key] = value
                    types[key] = metadata_type
                self.create_run_metadata(
                    RunMetadataRequest(
                        project=artifact_version.project,
                        resources=[
                            RunMetadataResource(
                                id=artifact_version_schema.id,
                                type=MetadataResourceTypes.ARTIFACT_VERSION,
                            )
                        ],
                        values=values,
                        types=types,
                    )
                )

            session.commit()
            session.refresh(artifact_version_schema)

            return artifact_version_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def batch_create_artifact_versions(
        self, artifact_versions: List[ArtifactVersionRequest]
    ) -> List[ArtifactVersionResponse]:
        """Creates a batch of artifact versions.

        Args:
            artifact_versions: The artifact versions to create.

        Returns:
            The created artifact versions.
        """
        return [
            self.create_artifact_version(artifact_version)
            for artifact_version in artifact_versions
        ]

    def get_artifact_version(
        self, artifact_version_id: UUID, hydrate: bool = True
    ) -> ArtifactVersionResponse:
        """Gets an artifact version.

        Args:
            artifact_version_id: The ID of the artifact version to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The artifact version.
        """
        with Session(self.engine) as session:
            artifact_version = self._get_schema_by_id(
                resource_id=artifact_version_id,
                schema_class=ArtifactVersionSchema,
                session=session,
            )
            return artifact_version.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_artifact_versions(
        self,
        artifact_version_filter_model: ArtifactVersionFilter,
        hydrate: bool = False,
    ) -> Page[ArtifactVersionResponse]:
        """List all artifact versions matching the given filter criteria.

        Args:
            artifact_version_filter_model: All filter parameters including
                pagination params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all artifact versions matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=artifact_version_filter_model,
                session=session,
            )
            query = select(ArtifactVersionSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ArtifactVersionSchema,
                filter_model=artifact_version_filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    def update_artifact_version(
        self,
        artifact_version_id: UUID,
        artifact_version_update: ArtifactVersionUpdate,
    ) -> ArtifactVersionResponse:
        """Updates an artifact version.

        Args:
            artifact_version_id: The ID of the artifact version to update.
            artifact_version_update: The update to be applied to the artifact
                version.

        Returns:
            The updated artifact version.
        """
        with Session(self.engine) as session:
            existing_artifact_version = self._get_schema_by_id(
                resource_id=artifact_version_id,
                schema_class=ArtifactVersionSchema,
                session=session,
            )

            # Update the schema itself.
            existing_artifact_version.update(
                artifact_version_update=artifact_version_update
            )
            session.add(existing_artifact_version)
            session.commit()
            session.refresh(existing_artifact_version)

            # Handle tag updates.
            self._attach_tags_to_resources(
                tags=artifact_version_update.add_tags,
                resources=existing_artifact_version,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=artifact_version_update.remove_tags,
                resources=existing_artifact_version,
                session=session,
            )

            session.refresh(existing_artifact_version)
            return existing_artifact_version.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_artifact_version(self, artifact_version_id: UUID) -> None:
        """Deletes an artifact version.

        Args:
            artifact_version_id: The ID of the artifact version to delete.
        """
        with Session(self.engine) as session:
            artifact_version = self._get_schema_by_id(
                resource_id=artifact_version_id,
                schema_class=ArtifactVersionSchema,
                session=session,
            )
            session.delete(artifact_version)
            session.commit()

    def prune_artifact_versions(
        self,
        project_name_or_id: Union[str, UUID],
        only_versions: bool = True,
    ) -> None:
        """Prunes unused artifact versions and their artifacts.

        Args:
            project_name_or_id: The project name or ID to prune artifact
                versions for.
            only_versions: Only delete artifact versions, keeping artifacts
        """
        with Session(self.engine) as session:
            project_id = self._get_schema_by_name_or_id(
                object_name_or_id=project_name_or_id,
                schema_class=ProjectSchema,
                session=session,
            ).id

            unused_artifact_versions = [
                a[0]
                for a in session.execute(
                    select(ArtifactVersionSchema.id).where(
                        and_(
                            col(ArtifactVersionSchema.id).notin_(
                                select(StepRunOutputArtifactSchema.artifact_id)
                            ),
                            col(ArtifactVersionSchema.id).notin_(
                                select(StepRunInputArtifactSchema.artifact_id)
                            ),
                            col(ArtifactVersionSchema.id).notin_(
                                select(PipelineRunOutputSchema.artifact_id)
                            ),
                            col(ArtifactVersionSchema.id).notin_(
                                select(
                                    HookInvocationOutputArtifactSchema.artifact_version_id
                                )
                            ),
                            col(ArtifactVersionSchema.project_id)
                            == project_id,
                        )
                    )
                ).fetchall()
            ]
            session.execute(
                delete(ArtifactVersionSchema).where(
                    col(ArtifactVersionSchema.id).in_(
                        unused_artifact_versions
                    ),
                )
            )
            if not only_versions:
                unused_artifacts = [
                    a[0]
                    for a in session.execute(
                        select(ArtifactSchema.id).where(
                            col(ArtifactSchema.id).notin_(
                                select(ArtifactVersionSchema.artifact_id)
                            )
                        )
                    ).fetchall()
                ]
                session.execute(
                    delete(ArtifactSchema).where(
                        col(ArtifactSchema.id).in_(unused_artifacts)
                    )
                )
            session.commit()

    # ------------------------ Artifact Visualizations ------------------------

    def get_artifact_visualization(
        self, artifact_visualization_id: UUID, hydrate: bool = True
    ) -> ArtifactVisualizationResponse:
        """Gets an artifact visualization.

        Args:
            artifact_visualization_id: The ID of the artifact visualization to
                get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The artifact visualization.
        """
        with Session(self.engine) as session:
            artifact_visualization = self._get_schema_by_id(
                resource_id=artifact_visualization_id,
                schema_class=ArtifactVisualizationSchema,
                session=session,
            )
            return artifact_visualization.to_model(
                include_metadata=hydrate, include_resources=True
            )

    # ------------------------ Code References ------------------------

    def get_code_reference(
        self, code_reference_id: UUID, hydrate: bool = True
    ) -> CodeReferenceResponse:
        """Gets a code reference.

        Args:
            code_reference_id: The ID of the code reference to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The code reference.
        """
        with Session(self.engine) as session:
            code_reference = self._get_schema_by_id(
                resource_id=code_reference_id,
                schema_class=CodeReferenceSchema,
                session=session,
            )
            return code_reference.to_model(
                include_metadata=hydrate, include_resources=True
            )

    # --------------------------- Code Repositories ---------------------------

    @track_decorator(AnalyticsEvent.REGISTERED_CODE_REPOSITORY)
    def create_code_repository(
        self, code_repository: CodeRepositoryRequest
    ) -> CodeRepositoryResponse:
        """Creates a new code repository.

        Args:
            code_repository: Code repository to be created.

        Returns:
            The newly created code repository.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=code_repository, session=session
            )

            self._verify_name_uniqueness(
                resource=code_repository,
                schema=CodeRepositorySchema,
                session=session,
            )

            new_repo = CodeRepositorySchema.from_request(code_repository)
            session.add(new_repo)
            session.commit()
            session.refresh(new_repo)

            return new_repo.to_model(
                include_metadata=True, include_resources=True
            )

    def get_code_repository(
        self, code_repository_id: UUID, hydrate: bool = True
    ) -> CodeRepositoryResponse:
        """Gets a specific code repository.

        Args:
            code_repository_id: The ID of the code repository to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The requested code repository, if it was found.
        """
        with Session(self.engine) as session:
            repo = self._get_schema_by_id(
                resource_id=code_repository_id,
                schema_class=CodeRepositorySchema,
                session=session,
            )

            return repo.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_code_repositories(
        self,
        filter_model: CodeRepositoryFilter,
        hydrate: bool = False,
    ) -> Page[CodeRepositoryResponse]:
        """List all code repositories.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all code repositories.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=filter_model,
                session=session,
            )
            query = select(CodeRepositorySchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=CodeRepositorySchema,
                filter_model=filter_model,
                hydrate=hydrate,
            )

    def update_code_repository(
        self, code_repository_id: UUID, update: CodeRepositoryUpdate
    ) -> CodeRepositoryResponse:
        """Updates an existing code repository.

        Args:
            code_repository_id: The ID of the code repository to update.
            update: The update to be applied to the code repository.

        Returns:
            The updated code repository.
        """
        with Session(self.engine) as session:
            existing_repo = self._get_schema_by_id(
                resource_id=code_repository_id,
                schema_class=CodeRepositorySchema,
                session=session,
            )

            self._verify_name_uniqueness(
                resource=update,
                schema=existing_repo,
                session=session,
            )

            existing_repo.update(update)

            session.add(existing_repo)
            session.commit()

            return existing_repo.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_code_repository(self, code_repository_id: UUID) -> None:
        """Deletes a code repository.

        Args:
            code_repository_id: The ID of the code repository to delete.
        """
        with Session(self.engine) as session:
            existing_repo = self._get_schema_by_id(
                resource_id=code_repository_id,
                schema_class=CodeRepositorySchema,
                session=session,
            )

            session.delete(existing_repo)
            session.commit()

    # ----------------------------- Components -----------------------------

    @track_decorator(AnalyticsEvent.REGISTERED_STACK_COMPONENT)
    def create_stack_component(
        self,
        component: ComponentRequest,
    ) -> ComponentResponse:
        """Create a stack component.

        Args:
            component: The stack component to create.

        Returns:
            The created stack component.
        """
        validate_name(component)
        with Session(self.engine) as session:
            if isinstance(component, DefaultComponentRequest):
                # Set the user to None for default components
                component.user = None
            else:
                self._set_request_user_id(
                    request_model=component, session=session
                )

            self._fail_if_component_with_name_type_exists(
                name=component.name,
                component_type=component.type,
                session=session,
            )

            is_default_stack_component = (
                component.name == DEFAULT_STACK_AND_COMPONENT_NAME
                and component.type
                in {
                    StackComponentType.ORCHESTRATOR,
                    StackComponentType.DEPLOYER,
                    StackComponentType.ARTIFACT_STORE,
                }
            )
            # We have to skip the validation of the default components
            # as it creates a loop of initialization.
            if not is_default_stack_component:
                from zenml.stack.utils import validate_stack_component_config

                validate_stack_component_config(
                    configuration_dict=component.configuration,
                    flavor=component.flavor,
                    component_type=component.type,
                    zen_store=self,
                    validate_custom_flavors=False,
                )

            service_connector = self._get_reference_schema_by_id(
                resource=component,
                reference_schema=ServiceConnectorSchema,
                reference_id=component.connector,
                session=session,
            )

            # warn about skypilot regions, if needed
            # TODO: this sooo does not belong here!
            if component.flavor in {"vm_gcp", "vm_azure"}:
                stack_deployment_class = get_stack_deployment_class(
                    StackDeploymentProvider.GCP
                    if component.flavor == "vm_gcp"
                    else StackDeploymentProvider.AZURE
                )
                skypilot_regions = (
                    stack_deployment_class.skypilot_default_regions().values()
                )
                if (
                    component.configuration.get("region", None)
                    and component.configuration["region"]
                    not in skypilot_regions
                ):
                    logger.warning(
                        f"Region `{component.configuration['region']}` is "
                        "not enabled in Skypilot by default. Supported regions "
                        f"by default are: {skypilot_regions}. Check the "
                        "Skypilot documentation to learn how to enable "
                        "regions rather than default ones. (If you have "
                        "already extended your configuration - "
                        "simply ignore this warning)"
                    )

            # Create the component
            new_component = StackComponentSchema.from_request(
                request=component, service_connector=service_connector
            )

            self._link_secrets_to_resource(
                resource=new_component,
                secrets=component.secrets,
                session=session,
            )

            session.add(new_component)
            session.commit()
            session.refresh(new_component)

            return new_component.to_model(
                include_metadata=True, include_resources=True
            )

    def get_stack_component(
        self, component_id: UUID, hydrate: bool = True
    ) -> ComponentResponse:
        """Get a stack component by ID.

        Args:
            component_id: The ID of the stack component to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The stack component.
        """
        with Session(self.engine) as session:
            stack_component = self._get_schema_by_id(
                resource_id=component_id,
                schema_class=StackComponentSchema,
                session=session,
            )

            return stack_component.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_stack_components(
        self,
        component_filter_model: ComponentFilter,
        hydrate: bool = False,
    ) -> Page[ComponentResponse]:
        """List all stack components matching the given filter criteria.

        Args:
            component_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all stack components matching the filter criteria.
        """
        with Session(self.engine) as session:
            query = select(StackComponentSchema)
            paged_components: Page[ComponentResponse] = (
                self.filter_and_paginate(
                    session=session,
                    query=query,
                    table=StackComponentSchema,
                    filter_model=component_filter_model,
                    hydrate=hydrate,
                )
            )
            return paged_components

    def update_stack_component(
        self, component_id: UUID, component_update: ComponentUpdate
    ) -> ComponentResponse:
        """Update an existing stack component.

        Args:
            component_id: The ID of the stack component to update.
            component_update: The update to be applied to the stack component.

        Returns:
            The updated stack component.

        Raises:
            IllegalOperationError: if the stack component is a default stack
                component.
        """
        with Session(self.engine) as session:
            existing_component = self._get_schema_by_id(
                resource_id=component_id,
                schema_class=StackComponentSchema,
                session=session,
            )

            if component_update.configuration is not None:
                from zenml.stack.utils import validate_stack_component_config

                validate_stack_component_config(
                    configuration_dict=component_update.configuration,
                    flavor=existing_component.flavor,
                    component_type=StackComponentType(existing_component.type),
                    zen_store=self,
                    validate_custom_flavors=False,
                )

            if (
                existing_component.name == DEFAULT_STACK_AND_COMPONENT_NAME
                and existing_component.type
                in [
                    StackComponentType.ORCHESTRATOR,
                    StackComponentType.DEPLOYER,
                    StackComponentType.ARTIFACT_STORE,
                ]
            ):
                raise IllegalOperationError(
                    f"The default {existing_component.type} cannot be modified."
                )

            # In case of a renaming update, make sure no component of the same
            # type already exists with that name
            if component_update.name:
                if existing_component.name != component_update.name:
                    self._fail_if_component_with_name_type_exists(
                        name=component_update.name,
                        component_type=StackComponentType(
                            existing_component.type
                        ),
                        session=session,
                    )

            existing_component.update(component_update=component_update)

            if component_update.connector:
                service_connector = self._get_reference_schema_by_id(
                    resource=existing_component,
                    reference_schema=ServiceConnectorSchema,
                    reference_id=component_update.connector,
                    session=session,
                )

                existing_component.connector = service_connector
                existing_component.connector_resource_id = (
                    component_update.connector_resource_id
                )
            else:
                existing_component.connector = None
                existing_component.connector_resource_id = None

            self._link_secrets_to_resource(
                resource=existing_component,
                secrets=component_update.add_secrets,
                session=session,
            )
            self._unlink_secrets_from_resource(
                resource=existing_component,
                secrets=component_update.remove_secrets,
                session=session,
            )

            session.add(existing_component)
            session.commit()
            session.refresh(existing_component)

            return existing_component.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_stack_component(self, component_id: UUID) -> None:
        """Delete a stack component.

        Args:
            component_id: The id of the stack component to delete.

        Raises:
            IllegalOperationError: if the stack component is part of one or
                more stacks, or if it's a default stack component.
        """
        with Session(self.engine) as session:
            stack_component = self._get_schema_by_id(
                resource_id=component_id,
                schema_class=StackComponentSchema,
                session=session,
            )

            if (
                stack_component.name == DEFAULT_STACK_AND_COMPONENT_NAME
                and stack_component.type
                in [
                    StackComponentType.ORCHESTRATOR,
                    StackComponentType.DEPLOYER,
                    StackComponentType.ARTIFACT_STORE,
                ]
            ):
                raise IllegalOperationError(
                    f"The default {stack_component.type} cannot be deleted."
                )

            if stack_component.type == StackComponentType.DEPLOYER:
                deployments = session.exec(
                    select(DeploymentSchema)
                    .where(DeploymentSchema.deployer_id == stack_component.id)
                    .where(DeploymentSchema.status != DeploymentStatus.ABSENT)
                ).all()

                if len(deployments) > 0:
                    raise IllegalOperationError(
                        f"The {stack_component.name} deployer stack component "
                        f"cannot be deleted because there are still "
                        f"{len(deployments)} deployments being managed by it "
                        f"and this would result in orphaned resources."
                        f"Please deprovision or delete the deployments first."
                    )

            if len(stack_component.stacks) > 0:
                raise IllegalOperationError(
                    f"Stack Component `{stack_component.name}` of type "
                    f"`{stack_component.type} cannot be "
                    f"deleted as it is part of "
                    f"{len(stack_component.stacks)} stacks. "
                    f"Before deleting this stack "
                    f"component, make sure to remove it "
                    f"from all stacks."
                )

            session.delete(stack_component)
            session.commit()

    def count_stack_components(
        self, filter_model: Optional[ComponentFilter] = None
    ) -> int:
        """Count all components.

        Args:
            filter_model: The filter model to use for counting components.

        Returns:
            The number of components.
        """
        return self._count_entity(
            schema=StackComponentSchema, filter_model=filter_model
        )

    @staticmethod
    def _fail_if_component_with_name_type_exists(
        name: str,
        component_type: StackComponentType,
        session: Session,
    ) -> None:
        """Raise an exception if a component with same name/type exists.

        Args:
            name: The name of the component
            component_type: The type of the component
            session: The Session

        Raises:
            EntityExistsError: If a component with the given name and
                type already exists.
        """
        # Check if component with the same domain key (name, type) already
        # exists
        existing_domain_component = session.exec(
            select(StackComponentSchema)
            .where(StackComponentSchema.name == name)
            .where(StackComponentSchema.type == component_type)
        ).first()
        if existing_domain_component is not None:
            raise EntityExistsError(
                f"Unable to register '{component_type}' component "
                f"with name '{name}': Found an existing "
                f"component with the same name and type."
            )

    # -------------------- Resource Requests -------------

    def get_resource_request(
        self, resource_request_id: UUID, hydrate: bool = True
    ) -> ResourceRequestResponse:
        """Get a resource request by ID.

        Args:
            resource_request_id: The ID of the resource request to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The resource request.
        """
        return self.resource_pools.get_resource_request(
            resource_request_id, hydrate=hydrate
        )

    def list_resource_requests(
        self, filter_model: ResourceRequestFilter, hydrate: bool = False
    ) -> Page[ResourceRequestResponse]:
        """List all resource requests matching the given filter criteria.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all resource requests matching the filter criteria.
        """
        self.set_filter_project_id(filter_model)
        return self.resource_pools.list_resource_requests(
            filter_model, hydrate=hydrate
        )

    def release_resource_request(
        self,
        resource_request_id: UUID,
    ) -> ResourceRequestResponse:
        """Release a resource request on behalf of its owner.

        Args:
            resource_request_id: The ID of the resource request to release.

        Returns:
            The released resource request.
        """
        return self.resource_pools.release_resource_request(
            resource_request_id,
        )

    def renew_resource_request(
        self,
        resource_request_id: UUID,
        renewal_request: ResourceRequestRenewalRequest,
    ) -> ResourceRequestResponse:
        """Renew a resource request lease.

        Args:
            resource_request_id: The ID of the resource request to renew.
            renewal_request: The renewed lease expiration timestamp.

        Returns:
            The renewed resource request.
        """
        return self.resource_pools.renew_resource_request(
            resource_request_id,
            renewal_request,
        )

    # -------------------------- Devices -------------------------

    def create_authorized_device(
        self, device: OAuthDeviceInternalRequest
    ) -> OAuthDeviceInternalResponse:
        """Creates a new OAuth 2.0 authorized device.

        Args:
            device: The device to be created.

        Returns:
            The newly created device.

        Raises:
            EntityExistsError: If a device for the same client ID already
                exists.
        """
        with Session(self.engine) as session:
            existing_device = session.exec(
                select(OAuthDeviceSchema).where(
                    # We search for a device with the same client ID
                    # because the client ID is the one that is used to
                    # identify the device
                    OAuthDeviceSchema.client_id == device.client_id
                )
            ).first()
            if existing_device is not None:
                raise EntityExistsError(
                    f"Unable to create device with client ID "
                    f"'{device.client_id}': A device with this client ID "
                    "already exists."
                )

            (
                new_device,
                user_code,
                device_code,
            ) = OAuthDeviceSchema.from_request(device)
            session.add(new_device)
            session.commit()
            session.refresh(new_device)

            device_model = new_device.to_internal_model(
                include_metadata=True, include_resources=True
            )
            # Replace the hashed user code with the original user code
            device_model.user_code = user_code
            # Replace the hashed device code with the original device code
            device_model.device_code = device_code

            return device_model

    def get_authorized_device(
        self, device_id: UUID, hydrate: bool = True
    ) -> OAuthDeviceResponse:
        """Gets a specific OAuth 2.0 authorized device.

        Args:
            device_id: The ID of the device to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The requested device, if it was found.
        """
        with Session(self.engine) as session:
            device = self._get_schema_by_id(
                resource_id=device_id,
                schema_class=OAuthDeviceSchema,
                session=session,
                resource_type="authorized device",
            )

            return device.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def get_internal_authorized_device(
        self,
        device_id: Optional[UUID] = None,
        client_id: Optional[UUID] = None,
        hydrate: bool = True,
    ) -> OAuthDeviceInternalResponse:
        """Gets a specific OAuth 2.0 authorized device for internal use.

        Args:
            client_id: The client ID of the device to get.
            device_id: The ID of the device to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The requested device, if it was found.

        Raises:
            KeyError: If no device with the given client ID exists.
            ValueError: If neither device ID nor client ID are provided.
        """
        with Session(self.engine) as session:
            if device_id is not None:
                device = session.exec(
                    select(OAuthDeviceSchema).where(
                        OAuthDeviceSchema.id == device_id
                    )
                ).first()
            elif client_id is not None:
                device = session.exec(
                    select(OAuthDeviceSchema).where(
                        OAuthDeviceSchema.client_id == client_id
                    )
                ).first()
            else:
                raise ValueError(
                    "Either device ID or client ID must be provided."
                )
            if device is None:
                raise KeyError(
                    f"Unable to get device with client ID {client_id}: No "
                    "device with this client ID found."
                )

            return device.to_internal_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_authorized_devices(
        self,
        filter_model: OAuthDeviceFilter,
        hydrate: bool = False,
    ) -> Page[OAuthDeviceResponse]:
        """List all OAuth 2.0 authorized devices for a user.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all matching OAuth 2.0 authorized devices.
        """
        with Session(self.engine) as session:
            query = select(OAuthDeviceSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=OAuthDeviceSchema,
                filter_model=filter_model,
                hydrate=hydrate,
            )

    def update_authorized_device(
        self, device_id: UUID, update: OAuthDeviceUpdate
    ) -> OAuthDeviceResponse:
        """Updates an existing OAuth 2.0 authorized device for internal use.

        Args:
            device_id: The ID of the device to update.
            update: The update to be applied to the device.

        Returns:
            The updated OAuth 2.0 authorized device.
        """
        with Session(self.engine) as session:
            existing_device = self._get_schema_by_id(
                resource_id=device_id,
                schema_class=OAuthDeviceSchema,
                session=session,
                resource_type="authorized device",
            )

            existing_device.update(update)

            session.add(existing_device)
            session.commit()

            return existing_device.to_model(
                include_metadata=True, include_resources=True
            )

    def update_internal_authorized_device(
        self, device_id: UUID, update: OAuthDeviceInternalUpdate
    ) -> OAuthDeviceInternalResponse:
        """Updates an existing OAuth 2.0 authorized device.

        Args:
            device_id: The ID of the device to update.
            update: The update to be applied to the device.

        Returns:
            The updated OAuth 2.0 authorized device.
        """
        with Session(self.engine) as session:
            existing_device = self._get_schema_by_id(
                resource_id=device_id,
                schema_class=OAuthDeviceSchema,
                session=session,
                resource_type="authorized device",
            )

            (
                _,
                user_code,
                device_code,
            ) = existing_device.internal_update(update)

            session.add(existing_device)
            session.commit()

            device_model = existing_device.to_internal_model(
                include_metadata=True, include_resources=True
            )
            if user_code:
                # Replace the hashed user code with the original user code
                device_model.user_code = user_code

            if device_code:
                # Replace the hashed device code with the original device code
                device_model.device_code = device_code

            return device_model

    def delete_authorized_device(self, device_id: UUID) -> None:
        """Deletes an OAuth 2.0 authorized device.

        Args:
            device_id: The ID of the device to delete.
        """
        with Session(self.engine) as session:
            existing_device = self._get_schema_by_id(
                resource_id=device_id,
                schema_class=OAuthDeviceSchema,
                session=session,
                resource_type="authorized device",
            )

            session.delete(existing_device)
            session.commit()

    def delete_expired_authorized_devices(self) -> None:
        """Deletes all expired OAuth 2.0 authorized devices."""
        with Session(self.engine) as session:
            expired_devices = session.exec(
                select(OAuthDeviceSchema).where(OAuthDeviceSchema.user is None)
            ).all()
            for device in expired_devices:
                # Delete devices that have expired
                if (
                    device.expires is not None
                    and device.expires < utc_now()
                    and device.user_id is None
                ):
                    session.delete(device)
            session.commit()

    # ----------------------------- Flavors -----------------------------

    @track_decorator(AnalyticsEvent.CREATED_FLAVOR)
    def create_flavor(self, flavor: FlavorRequest) -> FlavorResponse:
        """Creates a new stack component flavor.

        Args:
            flavor: The stack component flavor to create.

        Returns:
            The newly created flavor.

        Raises:
            EntityExistsError: If a flavor with the same name and type
                is already owned by this user.
            ValueError: In case the config_schema string exceeds the max length.
        """
        with Session(self.engine) as session:
            if flavor.is_custom is False:
                # Set the user to None for built-in flavors
                flavor.user = None
            else:
                self._set_request_user_id(
                    request_model=flavor, session=session
                )
            # Check if flavor with the same domain key (name, type) already
            # exists
            existing_flavor = session.exec(
                select(FlavorSchema)
                .where(FlavorSchema.name == flavor.name)
                .where(FlavorSchema.type == flavor.type)
            ).first()

            if existing_flavor is not None:
                raise EntityExistsError(
                    f"Unable to register '{flavor.type.value}' flavor "
                    f"with name '{flavor.name}' and type '{flavor.type}': "
                    "Found an existing flavor with the same name and type."
                )

            config_schema = json.dumps(flavor.config_schema)

            if len(config_schema) > TEXT_FIELD_MAX_LENGTH:
                raise ValueError(
                    "Json representation of configuration schema"
                    "exceeds max length."
                )

            else:
                new_flavor = FlavorSchema(
                    name=flavor.name,
                    type=flavor.type,
                    source=flavor.source,
                    config_schema=config_schema,
                    integration=flavor.integration,
                    connector_type=flavor.connector_type,
                    connector_resource_type=flavor.connector_resource_type,
                    connector_resource_id_attr=flavor.connector_resource_id_attr,
                    user_id=flavor.user,
                    logo_url=flavor.logo_url,
                    docs_url=flavor.docs_url,
                    sdk_docs_url=flavor.sdk_docs_url,
                    is_custom=flavor.is_custom,
                )
                session.add(new_flavor)
                session.commit()

                return new_flavor.to_model(
                    include_metadata=True, include_resources=True
                )

    def get_flavor(
        self, flavor_id: UUID, hydrate: bool = True
    ) -> FlavorResponse:
        """Get a flavor by ID.

        Args:
            flavor_id: The ID of the flavor to fetch.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The stack component flavor.
        """
        with Session(self.engine) as session:
            flavor_in_db = self._get_schema_by_id(
                resource_id=flavor_id,
                schema_class=FlavorSchema,
                session=session,
            )
            return flavor_in_db.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_flavors(
        self,
        flavor_filter_model: FlavorFilter,
        hydrate: bool = False,
    ) -> Page[FlavorResponse]:
        """List all stack component flavors matching the given filter criteria.

        Args:
            flavor_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            List of all the stack component flavors matching the given criteria.
        """
        with Session(self.engine) as session:
            query = select(FlavorSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=FlavorSchema,
                filter_model=flavor_filter_model,
                hydrate=hydrate,
            )

    def update_flavor(
        self, flavor_id: UUID, flavor_update: FlavorUpdate
    ) -> FlavorResponse:
        """Updates an existing user.

        Args:
            flavor_id: The id of the flavor to update.
            flavor_update: The update to be applied to the flavor.

        Returns:
            The updated flavor.

        Raises:
            EntityExistsError: If a flavor with the same name and type already
                exists.
        """
        with Session(self.engine) as session:
            existing_flavor = self._get_schema_by_id(
                resource_id=flavor_id,
                schema_class=FlavorSchema,
                session=session,
            )

            # Check if flavor with the new domain key (name, type) already
            # exists
            if (
                flavor_update.name
                and flavor_update.name != existing_flavor.name
                or flavor_update.type
                and flavor_update.type != existing_flavor.type
            ):
                other_flavor = session.exec(
                    select(FlavorSchema)
                    .where(
                        FlavorSchema.name
                        == (flavor_update.name or existing_flavor.name)
                    )
                    .where(
                        FlavorSchema.type
                        == (flavor_update.type or existing_flavor.type)
                    )
                ).first()

                if other_flavor is not None:
                    raise EntityExistsError(
                        f"Unable to update '{existing_flavor.type}' flavor "
                        f"with name '{existing_flavor.name}': Found an existing "
                        f"flavor with the same name and type."
                    )

            existing_flavor.update(flavor_update=flavor_update)
            session.add(existing_flavor)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(existing_flavor)
            return existing_flavor.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_flavor(self, flavor_id: UUID) -> None:
        """Delete a flavor.

        Args:
            flavor_id: The id of the flavor to delete.

        Raises:
            IllegalOperationError: if the flavor is used by a stack component.
        """
        with Session(self.engine) as session:
            flavor_in_db = self._get_schema_by_id(
                resource_id=flavor_id,
                schema_class=FlavorSchema,
                session=session,
            )
            components_of_flavor = session.exec(
                select(StackComponentSchema).where(
                    StackComponentSchema.flavor == flavor_in_db.name
                )
            ).all()
            if len(components_of_flavor) > 0:
                raise IllegalOperationError(
                    f"Stack Component `{flavor_in_db.name}` of type "
                    f"`{flavor_in_db.type} cannot be "
                    f"deleted as it is used by "
                    f"{len(components_of_flavor)} "
                    f"components. Before deleting this "
                    f"flavor, make sure to delete all "
                    f"associated components."
                )
            else:
                session.delete(flavor_in_db)
                session.commit()

    # ------------------------ Logs ------------------------
    def get_logs(self, logs_id: UUID, hydrate: bool = True) -> LogsResponse:
        """Gets logs with the given ID.

        Args:
            logs_id: The ID of the logs to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The logs.
        """
        with Session(self.engine) as session:
            logs = self._get_schema_by_id(
                resource_id=logs_id,
                schema_class=LogsSchema,
                session=session,
            )
            return logs.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def _create_logs(
        self, logs: LogsRequest, session: Session, verify: bool = True
    ) -> LogsSchema:
        """Create a logs entry.

        Args:
            logs: The logs entry to create.
            session: The session to use.
            verify: Whether to verify the existence of the referenced schemas.

        Returns:
            The created logs entry.
        """
        if logs.artifact_store_id:
            self._get_reference_schema_by_id(
                resource=logs,
                reference_schema=StackComponentSchema,
                reference_id=logs.artifact_store_id,
                session=session,
            )
        if logs.log_store_id:
            self._get_reference_schema_by_id(
                resource=logs,
                reference_schema=StackComponentSchema,
                reference_id=logs.log_store_id,
                session=session,
            )
        if verify and logs.pipeline_run_id:
            self._get_reference_schema_by_id(
                resource=logs,
                reference_schema=PipelineRunSchema,
                reference_id=logs.pipeline_run_id,
                session=session,
            )
        if verify and logs.step_run_id:
            self._get_reference_schema_by_id(
                resource=logs,
                reference_schema=StepRunSchema,
                reference_id=logs.step_run_id,
                session=session,
            )
        log_entry = LogsSchema.from_request(logs)

        session.add(log_entry)
        session.commit()
        session.refresh(log_entry)
        return log_entry

    def create_logs(self, logs: LogsRequest) -> LogsResponse:
        """Create a logs entry.

        Args:
            logs: The logs entry to create.

        Returns:
            The created logs entry.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=logs, session=session)
            log_schema = self._create_logs(logs, session)
            return log_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def _update_logs(
        self,
        logs_schema: LogsSchema,
        logs_update: LogsUpdate,
        session: Session,
    ) -> LogsSchema:
        """Update a logs entry.

        Args:
            logs_schema: The logs entry to update.
            logs_update: The update to be applied to the logs entry.
            session: The session to use.

        Returns:
            The updated logs entry.

        Raises:
            IllegalOperationError: If the log entry is already associated
                with a different entity.
        """
        if (
            logs_schema.pipeline_run_id is not None
            or logs_schema.step_run_id is not None
        ):
            if (
                logs_schema.pipeline_run_id != logs_update.pipeline_run_id
                or logs_schema.step_run_id != logs_update.step_run_id
            ):
                raise IllegalOperationError(
                    "The logs entry is already associated with a different entity."
                )

        if logs_update.pipeline_run_id:
            self._get_reference_schema_by_id(
                resource=logs_schema,
                reference_schema=PipelineRunSchema,
                reference_id=logs_update.pipeline_run_id,
                session=session,
            )
            logs_schema.pipeline_run_id = logs_update.pipeline_run_id

        if logs_update.step_run_id:
            self._get_reference_schema_by_id(
                resource=logs_schema,
                reference_schema=StepRunSchema,
                reference_id=logs_update.step_run_id,
                session=session,
            )
            logs_schema.step_run_id = logs_update.step_run_id

        session.add(logs_schema)
        session.commit()
        session.refresh(logs_schema)
        return logs_schema

    def update_logs(
        self, logs_id: UUID, logs_update: LogsUpdate
    ) -> LogsResponse:
        """Update an existing logs entry.

        Args:
            logs_id: The ID of the logs entry to update.
            logs_update: Update to be applied to the logs entry.

        Returns:
            The updated logs entry.
        """
        with Session(self.engine) as session:
            logs_schema = self._get_schema_by_id(
                resource_id=logs_id,
                schema_class=LogsSchema,
                session=session,
            )
            logs_schema = self._update_logs(logs_schema, logs_update, session)
            return logs_schema.to_model(
                include_metadata=True, include_resources=True
            )

    # ----------------------------- Pipelines -----------------------------

    @track_decorator(AnalyticsEvent.CREATE_PIPELINE)
    def create_pipeline(
        self,
        pipeline: PipelineRequest,
    ) -> PipelineResponse:
        """Creates a new pipeline.

        Args:
            pipeline: The pipeline to create.

        Returns:
            The newly created pipeline.

        Raises:
            EntityExistsError: If an identical pipeline already exists.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=pipeline, session=session)

            new_pipeline = PipelineSchema.from_request(pipeline)

            session.add(new_pipeline)
            try:
                session.commit()
            except IntegrityError:
                # We have to rollback the failed session first in order
                # to continue using it
                session.rollback()
                raise EntityExistsError(
                    f"Unable to create pipeline in project "
                    f"'{pipeline.project}': A pipeline with the name "
                    f"{pipeline.name} already exists."
                )
            session.refresh(new_pipeline)

            self._attach_tags_to_resources(
                tags=pipeline.tags,
                resources=new_pipeline,
                session=session,
            )

            session.refresh(new_pipeline)

            return new_pipeline.to_model(
                include_metadata=True, include_resources=True
            )

    def get_pipeline(
        self, pipeline_id: UUID, hydrate: bool = True
    ) -> PipelineResponse:
        """Get a pipeline with a given ID.

        Args:
            pipeline_id: ID of the pipeline.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The pipeline.
        """
        with Session(self.engine) as session:
            # Check if pipeline with the given ID exists
            pipeline = self._get_schema_by_id(
                resource_id=pipeline_id,
                schema_class=PipelineSchema,
                session=session,
            )
            return pipeline.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_pipelines(
        self,
        pipeline_filter_model: PipelineFilter,
        hydrate: bool = False,
    ) -> Page[PipelineResponse]:
        """List all pipelines matching the given filter criteria.

        Args:
            pipeline_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all pipelines matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=pipeline_filter_model,
                session=session,
            )
            query = select(PipelineSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=PipelineSchema,
                filter_model=pipeline_filter_model,
                hydrate=hydrate,
            )

    def count_pipelines(self, filter_model: PipelineFilter) -> int:
        """Count all pipelines.

        Args:
            filter_model: The filter model to use for counting pipelines.

        Returns:
            The number of pipelines.
        """
        return self._count_entity(
            schema=PipelineSchema, filter_model=filter_model
        )

    def update_pipeline(
        self,
        pipeline_id: UUID,
        pipeline_update: PipelineUpdate,
    ) -> PipelineResponse:
        """Updates a pipeline.

        Args:
            pipeline_id: The ID of the pipeline to be updated.
            pipeline_update: The update to be applied.

        Returns:
            The updated pipeline.
        """
        with Session(self.engine) as session:
            # Check if pipeline with the given ID exists
            existing_pipeline = self._get_schema_by_id(
                resource_id=pipeline_id,
                schema_class=PipelineSchema,
                session=session,
            )

            existing_pipeline.update(pipeline_update)
            session.add(existing_pipeline)
            session.commit()
            session.refresh(existing_pipeline)

            self._attach_tags_to_resources(
                tags=pipeline_update.add_tags,
                resources=existing_pipeline,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=pipeline_update.remove_tags,
                resources=existing_pipeline,
                session=session,
            )
            session.refresh(existing_pipeline)

            return existing_pipeline.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_pipeline(self, pipeline_id: UUID) -> None:
        """Deletes a pipeline.

        Args:
            pipeline_id: The ID of the pipeline to delete.
        """
        with Session(self.engine) as session:
            # Check if pipeline with the given ID exists
            pipeline = self._get_schema_by_id(
                resource_id=pipeline_id,
                schema_class=PipelineSchema,
                session=session,
            )

            session.delete(pipeline)
            session.commit()

    # --------------------------- Pipeline Builds ---------------------------

    def create_build(
        self,
        build: PipelineBuildRequest,
    ) -> PipelineBuildResponse:
        """Creates a new build.

        Args:
            build: The build to create.

        Returns:
            The newly created build.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=build, session=session)
            self._get_reference_schema_by_id(
                resource=build,
                reference_schema=StackSchema,
                reference_id=build.stack,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=build,
                reference_schema=PipelineSchema,
                reference_id=build.pipeline,
                session=session,
            )

            new_build = PipelineBuildSchema.from_request(build)
            session.add(new_build)
            session.commit()
            session.refresh(new_build)

            return new_build.to_model(
                include_metadata=True, include_resources=True
            )

    def get_build(
        self, build_id: UUID, hydrate: bool = True
    ) -> PipelineBuildResponse:
        """Get a build with a given ID.

        Args:
            build_id: ID of the build.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The build.
        """
        with Session(self.engine) as session:
            # Check if build with the given ID exists
            build = self._get_schema_by_id(
                resource_id=build_id,
                schema_class=PipelineBuildSchema,
                session=session,
            )
            return build.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_builds(
        self,
        build_filter_model: PipelineBuildFilter,
        hydrate: bool = False,
    ) -> Page[PipelineBuildResponse]:
        """List all builds matching the given filter criteria.

        Args:
            build_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all builds matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=build_filter_model,
                session=session,
            )
            query = select(PipelineBuildSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=PipelineBuildSchema,
                filter_model=build_filter_model,
                hydrate=hydrate,
            )

    def delete_build(self, build_id: UUID) -> None:
        """Deletes a build.

        Args:
            build_id: The ID of the build to delete.
        """
        with Session(self.engine) as session:
            # Check if build with the given ID exists
            build = self._get_schema_by_id(
                resource_id=build_id,
                schema_class=PipelineBuildSchema,
                session=session,
            )

            session.delete(build)
            session.commit()

    # -------------------------- Execution payloads --------------------------

    @staticmethod
    def _reload_for_response(session: Session, schema: AnySchema) -> AnySchema:
        """Reload a row with the payloads its hydrated response reads.

        Payload relationships never load lazily, and committing a write
        expires the row, so responses read the row again with the metadata
        options of its schema, which load the payloads. Resources still load
        lazily: in profiling, loading them eagerly here cost more than the
        queries it saved.

        Args:
            session: The session holding the row.
            schema: The row.

        Returns:
            The reloaded row.
        """
        # The identity key, unlike `schema.id`, reads no expired attribute,
        # which would load the row once more.
        identity = instance_state(schema).identity
        row_id = identity[0] if identity else schema.id
        # Refreshes attributes loaded since the commit, which a plain select
        # would keep, so that the payload relationships get their loaders.
        return session.exec(
            select(type(schema))
            .where(col(type(schema).id) == row_id)
            .options(*schema.get_query_options(include_metadata=True))
            .execution_options(populate_existing=True)
        ).one()

    @staticmethod
    def _is_deadlock(error: OperationalError) -> bool:
        """Whether the database rolled back a transaction to end a deadlock.

        Args:
            error: The error of the transaction.

        Returns:
            Whether it is MySQL or MariaDB error 1213.
        """
        return error.orig is not None and error.orig.args[:1] == (
            ER.LOCK_DEADLOCK,
        )

    def _payload_references_enabled(self) -> bool:
        """Whether new rows reference their payloads instead of holding them.

        Read on every write rather than cached, so that a process starts
        referencing payloads as soon as the backfill turns this on.

        Returns:
            Whether payload references are enabled.
        """
        with Session(self.engine) as session:
            enabled = session.exec(
                select(ServerSettingsSchema.payload_references_enabled)
            ).first()
        return bool(enabled)

    def _store_payloads(self, values: Collection[PayloadValue]) -> None:
        """Store each distinct payload value once.

        Each missing value is inserted and committed in a short transaction of
        its own, before the transaction that writes the rows referencing it.
        So this must run while the caller's session holds no transaction,
        which also keeps a request to one pooled connection at a time.
        Inserting into the transaction of the referencing rows instead failed
        with error 1020 on MariaDB 12.3 in concurrency tests, since that
        transaction always reads first. It would also hold the lock on a new
        value until that transaction commits, so that every concurrent writer
        of the value waits for the whole transaction. After the existence
        check, ON DUPLICATE KEY UPDATE would do no more than a plain INSERT
        whose duplicate-key error is caught.

        Args:
            values: The payload values.
        """
        values_by_sha256 = {value.sha256: value for value in values}
        if not values_by_sha256:
            return
        with Session(self.engine) as session:
            # Most values are stored already, and the probe only sends their
            # hashes.
            stored = session.exec(
                select(ExecutionPayloadSchema.sha256).where(
                    col(ExecutionPayloadSchema.sha256).in_(
                        list(values_by_sha256)
                    )
                )
            ).all()
            # MariaDB 12.3 enables `innodb_snapshot_isolation` by default.
            # With it, an insert that meets a row committed after an earlier
            # read of its transaction fails with error 1020 instead of a
            # duplicate-key error. So no insert shares a transaction with
            # the probe.
            session.commit()
            # Sorted, as in the measured write shape: concurrent writers of
            # several shared values then reach them in the same order.
            for sha256 in sorted(values_by_sha256.keys() - set(stored)):
                self._insert_payload(session, values_by_sha256[sha256])

    def _insert_payload(self, session: Session, value: PayloadValue) -> None:
        """Insert a payload value, unless a concurrent writer stores it first.

        This is a plain INSERT because INSERT IGNORE would store a truncated
        value without an error.

        Args:
            session: The session of the payload rows. It must hold no
                transaction, see `_store_payloads`.
            value: The payload value.

        Raises:
            OperationalError: If the database fails for another reason than a
                deadlock.
            EntityCreationError: If every attempt ended in a deadlock.
        """
        for attempt in range(MAX_RETRIES_FOR_PAYLOAD_CREATION):
            session.add(
                ExecutionPayloadSchema(
                    sha256=value.sha256, size=value.size, value=value.text
                )
            )
            try:
                session.commit()
                return
            except IntegrityError:
                # The duplicate key is only reported once the other writer of
                # the value committed. If it rolls back, this insert succeeds.
                session.rollback()
                return
            except OperationalError as error:
                session.rollback()
                # Waiters on a value whose first writer rolled back can
                # deadlock among themselves (MySQL error 1213).
                if not self._is_deadlock(error):
                    raise
                logger.warning(
                    "A deadlock rolled back the insert of `execution_payload` "
                    "%s (attempt %d of %d).",
                    value.sha256[:12],
                    attempt + 1,
                    MAX_RETRIES_FOR_PAYLOAD_CREATION,
                )
                time.sleep(exponential_backoff_with_jitter(attempt))
        raise EntityCreationError(
            f"Failed to store the execution payload {value.sha256[:12]} of "
            f"{value.size} bytes after {MAX_RETRIES_FOR_PAYLOAD_CREATION} "
            "attempts."
        )

    def _store_new_payloads(
        self, values: Collection[PayloadValue]
    ) -> Optional[Set[str]]:
        """Store the payloads of new rows, if payload references are enabled.

        Must run while the caller's session holds no transaction (see
        `_store_payloads`).

        Args:
            values: The payload values of the new rows.

        Returns:
            The IDs of the stored payloads, which are the SHA-256 of their
            values, or None while payload references are disabled and new
            rows keep their payloads inline.
        """
        if not values or not self._payload_references_enabled():
            return None
        self._store_payloads(values)
        return {value.sha256 for value in values}

    def get_payload_backfill_report(self) -> List[BackfillTableReport]:
        """Report what the payload backfill still has to update, without writing.

        Each table is read in full, in a transaction of its own.

        Returns:
            The report of each table, in backfill order.
        """
        reports = []
        for schema in BACKFILL_ORDER:
            with Session(self.engine) as session:
                pending_rows, *inline_bytes = session.execute(
                    select_backfill_report(schema)
                ).one()
            reports.append(
                BackfillTableReport(
                    table=schema.__tablename__,
                    pending_rows=pending_rows,
                    inline_bytes={
                        column.name: int(size or 0)
                        for column, size in zip(
                            schema.PAYLOAD_COLUMNS, inline_bytes
                        )
                    },
                )
            )
        return reports

    def backfill_payloads(
        self,
        batch_size: int = BACKFILL_BATCH_SIZE,
        pause_seconds: float = BACKFILL_PAUSE_SECONDS,
        gate_settle_seconds: float = BACKFILL_GATE_SETTLE_SECONDS,
        stop: Optional[threading.Event] = None,
    ) -> BackfillResult:
        """Store the inline payloads of existing rows in the payload table.

        See `zenml.zen_stores.payload_backfill`. Every server and every other
        process that opens the database must run a release that reads payload
        references: releases before execution payloads cannot. First turns
        payload references on, so that rows written from now on do not need
        the backfill, and waits for the requests that read the setting as off
        just before. Passes over every table then repeat until one finds
        nothing to update, which is then recorded. A pass moves to the next
        table only once every row of the current one has its control columns,
        and a row that fails stops the backfill.

        Args:
            batch_size: The rows each batch reads, whether they need an update
                or not, so that a batch never scans a whole table.
            pause_seconds: How long to wait after each batch that updated
                rows, to spare the database.
            gate_settle_seconds: How long to wait after turning payload
                references on, before the first pass.
            stop: Set to stop the run after the current batch, without
                recording completion.

        What the run did to each table is logged when it returns, and when an
        error stops it.

        Returns:
            What the run did, and whether it completed.

        Raises:
            ValueError: If the batch size is not positive, or a duration is
                negative.
            RuntimeError: If the database fails for another reason than a
                deadlock.
        """
        if batch_size < 1:
            raise ValueError("The backfill batch size must be 1 or more.")
        if pause_seconds < 0 or gate_settle_seconds < 0:
            raise ValueError("The backfill durations cannot be negative.")
        stop = stop or threading.Event()
        result = BackfillResult(
            tables=[
                BackfillTableResult(table=schema.__tablename__)
                for schema in BACKFILL_ORDER
            ]
        )
        try:
            self._enable_payload_references()
            if gate_settle_seconds:
                logger.info(
                    "Waiting %.0f seconds for requests that started before "
                    "payload references were turned on.",
                    gate_settle_seconds,
                )
                stop.wait(gate_settle_seconds)
            for number in range(1, BACKFILL_MAX_PASSES + 1):
                logger.info(
                    "Backfill pass %d of at most %d.",
                    number,
                    BACKFILL_MAX_PASSES,
                )
                changed_rows = result.changed_rows
                if not self._backfill_pass(
                    batch_size, pause_seconds, result, stop
                ):
                    return result
                if result.changed_rows == changed_rows:
                    self._record_payload_backfill_completion()
                    result.completed = True
                    return result
        except OperationalError as e:
            raise RuntimeError(f"The database failed: {e}") from e
        finally:
            result.log_summary()
        return result

    def _backfill_pass(
        self,
        batch_size: int,
        pause_seconds: float,
        result: BackfillResult,
        stop: threading.Event,
    ) -> bool:
        """Pass over the tables in backfill order.

        Moves to the next table only once every row of the current one has
        its control columns.

        Args:
            batch_size: The rows each batch reads.
            pause_seconds: How long to wait after each batch that updated rows.
            result: The result of the run, updated in place.
            stop: Set to stop after the current batch.

        Returns:
            False if rows failed or the run was stopped, which stops the
            backfill: a pass cut short must not count as one that found
            nothing to update.
        """
        for schema, table in zip(BACKFILL_ORDER, result.tables):
            lacking = self._backfill_table(
                schema, batch_size, pause_seconds, table, stop
            )
            if stop.is_set():
                return False
            if table.failed_rows:
                logger.error(
                    "Backfill stopped: %d rows of `%s` failed. Fix or delete "
                    "them, then run the backfill again:\n%s",
                    len(table.failed_rows),
                    table.table,
                    "\n".join(
                        f"  {row_id}: {reason}"
                        for row_id, reason in table.failed_rows.items()
                    ),
                )
                return False
            if lacking:
                logger.warning(
                    "%d rows of `%s` could not be updated and still lack "
                    "control columns: the next pass retries them before "
                    "moving on.",
                    lacking,
                    table.table,
                )
                break
        return True

    def _record_payload_backfill_completion(self) -> None:
        """Record that the payload backfill found nothing left to update."""
        with Session(self.engine) as session:
            self._get_server_settings(
                session
            ).payload_backfill_completed = utc_now()
            session.commit()

    def _enable_payload_references(self) -> None:
        """Turn on payload references for new rows.

        Also clears the completion of an earlier run: a run that starts has
        not completed, so that one that fails or stops is continued, and the
        tables are not rebuilt in the meantime.
        """
        with Session(self.engine) as session:
            settings = self._get_server_settings(session)
            settings.payload_references_enabled = True
            settings.payload_backfill_completed = None
            session.add(settings)
            session.commit()
        logger.info("Payload references are turned on for new rows.")

    def optimize_payload_tables(self) -> List[OptimizedTable]:
        """Rebuild the payload tables to release the space of moved payloads.

        MySQL and MariaDB keep the pages that moved payloads freed inside
        each table, for new rows; only a rebuild returns them to the file
        system. `OPTIMIZE TABLE` rebuilds an InnoDB table online, blocking
        writes only briefly at its start and end, and needs free disk space
        about the size of the table. It fails instead of waiting longer than
        `OPTIMIZE_LOCK_WAIT_SECONDS` for transactions that use the table.
        SQLite databases are left as they are.

        Returns:
            The size of each table before and after, in backfill order; empty
            on SQLite.

        Raises:
            RuntimeError: If the database reports an error for a table,
                such as a lock wait timeout.
        """
        dialect = self.engine.dialect
        if not isinstance(dialect, MySQLDialect):
            return []
        size_query = text(
            "SELECT DATA_LENGTH + INDEX_LENGTH FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table"
        )
        tables = []
        with self.engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            connection.execute(
                text(
                    "SET SESSION lock_wait_timeout = "
                    f"{OPTIMIZE_LOCK_WAIT_SECONDS}"
                )
            )
            if not dialect.is_mariadb and (
                dialect.server_version_info or (0,)
            ) >= (8,):
                # MySQL 8 otherwise reports sizes cached for up to a day;
                # MySQL 5.7 has no such cache, nor this variable.
                connection.execute(
                    text("SET SESSION information_schema_stats_expiry = 0")
                )
            for schema in BACKFILL_ORDER:
                table = schema.__tablename__
                before = connection.execute(size_query, {"table": table})
                bytes_before = int(before.scalar_one())
                started = time.monotonic()
                messages = connection.execute(
                    text(f"OPTIMIZE TABLE `{table}`")
                ).all()
                # MySQL reports a lock wait timeout as `Error`, other
                # failures as `error`.
                errors = [
                    row[3] for row in messages if row[2].lower() == "error"
                ]
                if errors:
                    raise RuntimeError(
                        f"Optimizing `{table}` failed: {'; '.join(errors)}"
                    )
                after = connection.execute(size_query, {"table": table})
                tables.append(
                    OptimizedTable(
                        table=table,
                        bytes_before=bytes_before,
                        bytes_after=int(after.scalar_one()),
                        seconds=time.monotonic() - started,
                    )
                )
        return tables

    def get_payload_backfill_completion(self) -> Optional[datetime]:
        """Get when the payload backfill last found nothing left to update.

        Returns:
            The completion time, or None if the backfill has not completed.
        """
        with Session(self.engine) as session:
            return self._get_server_settings(
                session
            ).payload_backfill_completed

    def get_execution_payloads_added(self) -> Optional[datetime]:
        """Get when this database got execution payloads.

        Returns:
            When the migration that added them ran, or when the database was
            created if it already had them.
        """
        with Session(self.engine) as session:
            return self._get_server_settings(session).execution_payloads_added

    @contextmanager
    def payload_backfill_lock(self) -> Iterator[bool]:
        """Hold the payload backfill lock of this database, if it is free.

        The backfill stays correct when two run at once; the lock only keeps
        its load to one runner. On MySQL and MariaDB, it is a named lock held
        by a connection of its own, which the database releases if that
        connection ends, so a crashed holder leaves nothing behind. A SQLite
        database has a single server, which always gets it.

        Yields:
            Whether this process holds the lock.
        """
        if not isinstance(self.engine.dialect, MySQLDialect):
            yield True
            return
        with self.engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            # The connection idles while the backfill runs on others, for
            # hours on a large database. The server would otherwise close it
            # after `wait_timeout` (8 hours by default) and release the lock.
            connection.execute(text("SET SESSION wait_timeout = 31536000"))
            database = connection.execute(select(func.database())).scalar()
            # Named locks are server-wide, so the name includes the
            # database's, hashed to fit the 64 characters a name may have.
            digest = hashlib.sha256(str(database).encode()).hexdigest()
            name = f"zenml_payload_backfill_{digest[:32]}"
            acquired = (
                connection.execute(select(func.get_lock(name, 0))).scalar()
                == 1
            )
            try:
                yield acquired
            finally:
                if acquired:
                    try:
                        connection.execute(select(func.release_lock(name)))
                    except OperationalError as e:
                        logger.warning(
                            "The connection holding the payload backfill "
                            "lock ended before the backfill did, which "
                            "released the lock early: %s",
                            e,
                        )

    def _backfill_table(
        self,
        schema: Type[PayloadRowSchema],
        batch_size: int,
        pause_seconds: float,
        result: BackfillTableResult,
        stop: threading.Event,
    ) -> int:
        """Pass over a table in batches and update the rows that need it.

        Args:
            schema: The table.
            batch_size: The rows each batch reads.
            pause_seconds: How long to wait after each batch that updated rows.
            result: The result of the table, updated in place.
            stop: Set to stop after the current batch.

        Returns:
            The rows that still lack control columns because their update was
            skipped.
        """
        lacking = 0
        after_id: Optional[UUID] = None
        while not stop.is_set():
            started = time.monotonic()
            with Session(self.engine) as session:
                batch = session.execute(
                    select_backfill_batch(schema, after_id, batch_size)
                ).all()
            if not batch:
                return lacking
            after_id = batch[-1][0]
            pending = [
                (row_id, lacks_control_columns)
                for row_id, is_pending, lacks_control_columns in batch
                if is_pending
            ]
            if pending:
                lacking += self._backfill_rows(schema, pending, result)
                seconds = time.monotonic() - started
                result.add_batch(seconds)
                if seconds > BACKFILL_SLOW_BATCH_SECONDS:
                    logger.warning(
                        "A backfill batch of `%s` took %.0f seconds, which "
                        "can mean the database is under load or the batch "
                        "waited on locks.",
                        result.table,
                        seconds,
                    )
                logger.info(
                    "Backfill of `%s`: %d rows updated, %d skipped, %d bytes "
                    "moved, %s.",
                    result.table,
                    result.rows_updated,
                    result.rows_skipped,
                    result.bytes_moved,
                    result.running_summary,
                )
                stop.wait(pause_seconds)
        return lacking

    def _backfill_rows(
        self,
        schema: Type[PayloadRowSchema],
        pending: List[Tuple[UUID, bool]],
        result: BackfillTableResult,
    ) -> int:
        """Store the inline payloads of rows and fill their control columns.

        Reads the rows, ends the read, stores their payloads, which needs no
        open transaction (see `_store_payloads`), and only then updates the
        rows that still hold what was read. Rows are read a few at a time and
        updated once their inline payloads reach `BACKFILL_FLUSH_BYTES`, so
        that large rows do not add up in memory.

        Args:
            schema: The table of the rows.
            pending: The rows to update, and whether each lacks control
                columns.
            result: The result of the table, updated in place.

        Returns:
            The rows that still lack control columns because their update was
            skipped.
        """
        lacking = 0
        updates: List[BackfillRowUpdate] = []
        inline_bytes = 0
        for start in range(0, len(pending), BACKFILL_READ_SIZE):
            read = self._read_backfill_updates(
                schema, pending[start : start + BACKFILL_READ_SIZE], result
            )
            updates.extend(read)
            inline_bytes += sum(
                value.size
                for row_update in read
                for value in row_update.inline_values.values()
            )
            last = start + BACKFILL_READ_SIZE >= len(pending)
            if updates and (last or inline_bytes >= BACKFILL_FLUSH_BYTES):
                self._store_payloads(
                    [
                        value
                        for row_update in updates
                        for value in row_update.inline_values.values()
                    ]
                )
                lacking += self._apply_backfill_updates(
                    schema, updates, result
                )
                updates, inline_bytes = [], 0
        return lacking

    def _read_backfill_updates(
        self,
        schema: Type[PayloadRowSchema],
        pending: List[Tuple[UUID, bool]],
        result: BackfillTableResult,
    ) -> List[BackfillRowUpdate]:
        """Read rows and compute what the backfill updates in each.

        Args:
            schema: The table of the rows.
            pending: The rows to read, and whether each lacks control columns.
            result: The result of the table; rows whose control columns
                cannot be computed are recorded as failed.

        Returns:
            The updates of the rows that still need one.
        """
        updates = []
        with Session(self.engine) as session:
            # Only step runs read their parents to compute missing control
            # columns; the rows of other tables are read in one query.
            id_groups: Dict[bool, List[UUID]] = {True: [], False: []}
            for row_id, lacks_control_columns in pending:
                load_parents = schema is StepRunSchema and bool(
                    lacks_control_columns
                )
                id_groups[load_parents].append(row_id)
            rows: List[PayloadRowSchema] = []
            for load_parents, row_ids in id_groups.items():
                if row_ids:
                    rows.extend(
                        session.exec(
                            select_backfill_rows(schema, row_ids, load_parents)
                        ).all()
                    )
            for row in rows:
                try:
                    control_values = get_missing_control_values(row)
                except (ValueError, KeyError, RuntimeError) as e:
                    result.failed_rows[row.id] = f"{type(e).__name__}: {e}"
                    continue
                inline_values = {
                    column: value
                    for column in schema.PAYLOAD_COLUMNS
                    if (value := column.get_inline_value(row)) is not None
                }
                # Updated since the scan, such as by another backfill.
                if control_values or inline_values:
                    updates.append(
                        BackfillRowUpdate(
                            row_id=row.id,
                            control_values=control_values,
                            inline_values=inline_values,
                        )
                    )
        return updates

    def _apply_backfill_updates(
        self,
        schema: Type[PayloadRowSchema],
        updates: List[BackfillRowUpdate],
        result: BackfillTableResult,
    ) -> int:
        """Update the rows that still hold what was read, in one transaction.

        Args:
            schema: The table of the rows.
            updates: The updates of the rows, whose inline values are stored
                already.
            result: The result of the table, updated in place.

        Returns:
            The rows that still lack control columns because their update was
            skipped.

        Raises:
            OperationalError: If the database fails for another reason than a
                deadlock.
        """
        lacking = 0
        updated = 0
        moved = 0
        try:
            with Session(self.engine) as session:
                for row_update in updates:
                    statement = build_backfill_update(schema, row_update)
                    if session.execute(statement).rowcount:  # type: ignore[attr-defined]
                        updated += 1
                        moved += sum(
                            value.size
                            for value in row_update.inline_values.values()
                        )
                    elif row_update.control_values:
                        lacking += 1
                session.commit()
        except OperationalError as error:
            # A transaction of the server updating several rows of this
            # table in another order (MySQL error 1213). The stored payloads
            # are reused when the next pass retries the rows.
            if not self._is_deadlock(error):
                raise
            logger.warning(
                "A batch of `%s` was rolled back by a deadlock; the next "
                "pass retries its %d rows.",
                result.table,
                len(updates),
            )
            updated, moved = 0, 0
            lacking = sum(
                bool(row_update.control_values) for row_update in updates
            )
        result.rows_updated += updated
        result.rows_skipped += len(updates) - updated
        result.bytes_moved += moved
        return lacking

    # -------------------------- Pipeline Snapshots --------------------------

    @staticmethod
    def _create_or_reuse_code_reference(
        session: Session,
        project_id: UUID,
        code_reference: Optional["CodeReferenceRequest"],
    ) -> Optional[UUID]:
        """Creates or reuses a code reference.

        Args:
            session: The database session to use.
            project_id: ID of the project in which the code reference
                should be.
            code_reference: Request of the reference to create.

        Returns:
            The code reference ID.
        """
        if not code_reference:
            return None

        existing_reference = session.exec(
            select(CodeReferenceSchema)
            .where(CodeReferenceSchema.project_id == project_id)
            .where(
                CodeReferenceSchema.code_repository_id
                == code_reference.code_repository
            )
            .where(CodeReferenceSchema.commit == code_reference.commit)
            .where(
                CodeReferenceSchema.subdirectory == code_reference.subdirectory
            )
        ).first()
        if existing_reference is not None:
            return existing_reference.id

        new_reference = CodeReferenceSchema.from_request(
            code_reference, project_id=project_id
        )

        session.add(new_reference)
        return new_reference.id

    def _snapshot_exists(
        self,
        pipeline_id: UUID,
        name: str,
    ) -> bool:
        """Check if a snapshot with a certain name exists.

        This always opens its own session so that it can be used to inspect
        committed state after a failed transaction was rolled back.

        Args:
            pipeline_id: The pipeline ID of the snapshot.
            name: The name of the snapshot.

        Returns:
            If a snapshot with the given arguments exists.
        """
        query = select(PipelineSnapshotSchema.id).where(
            col(PipelineSnapshotSchema.pipeline_id) == pipeline_id,
            col(PipelineSnapshotSchema.name) == name,
        )

        with Session(self.engine) as session:
            return session.exec(query).first() is not None

    def _drop_snapshot_trigger_assoc(
        self,
        snapshot_id: UUID,
        session: Session,
    ) -> None:
        """Drops any trigger associations linked to a snapshot.

        Args:
            snapshot_id: The ID of the snapshot (to be deleted or un-named).
            session: SQLAlchemy session
        """
        linked_snapshot_ids = session.exec(
            select(PipelineSnapshotSchema.id).where(
                PipelineSnapshotSchema.source_snapshot_id == snapshot_id
            )
        ).all()

        # Remove the attached trigger snapshots

        if not linked_snapshot_ids:
            return

        session.execute(
            delete(TriggerSnapshotSchema).where(
                col(TriggerSnapshotSchema.snapshot_id).in_(linked_snapshot_ids)
            )
        )

    @staticmethod
    def _snapshot_is_referenced() -> "ColumnElement[bool]":
        """Build a SQL condition matching referenced snapshots.

        Returns:
            A SQL condition matching snapshots that must be retained.
        """
        # `source_snapshot_id` deliberately has no foreign key (it would form
        # a cycle), so it cannot be part of `SNAPSHOT_OWNER_COLUMNS`.
        derived_snapshot = aliased(PipelineSnapshotSchema)
        referencing_columns = (
            *SNAPSHOT_OWNER_COLUMNS,
            derived_snapshot.source_snapshot_id,
        )
        return or_(
            col(PipelineSnapshotSchema.schedule_id).is_not(None),
            col(PipelineSnapshotSchema.template_id).is_not(None),
            *(
                select(column)
                .where(column == PipelineSnapshotSchema.id)
                .exists()
                for column in referencing_columns
            ),
        )

    @staticmethod
    def _delete_snapshots(
        session: Session,
        snapshot_ids: Sequence[UUID],
    ) -> None:
        """Delete snapshots together with everything they own.

        Step configurations and trigger associations are removed by database
        cascades. Tag and curated visualization links are polymorphic and have
        no foreign key, so they have to be deleted explicitly.

        Callers must establish first that the snapshots are unreferenced:
        deleting one cascades to all pipeline runs and step runs pointing at it.

        Args:
            session: SQLAlchemy session.
            snapshot_ids: IDs of the snapshots to delete.
        """
        if not snapshot_ids:
            return

        session.execute(
            delete(TagResourceSchema).where(
                col(TagResourceSchema.resource_id).in_(snapshot_ids),
                col(TagResourceSchema.resource_type)
                == TaggableResourceTypes.PIPELINE_SNAPSHOT.value,
            )
        )
        session.execute(
            delete(CuratedVisualizationSchema).where(
                col(CuratedVisualizationSchema.resource_id).in_(snapshot_ids),
                col(CuratedVisualizationSchema.resource_type)
                == VisualizationResourceTypes.PIPELINE_SNAPSHOT.value,
            )
        )
        session.execute(
            delete(PipelineSnapshotSchema).where(
                col(PipelineSnapshotSchema.id).in_(snapshot_ids)
            )
        )

    def prune_snapshots(
        self,
        prune_request: PipelineSnapshotPruneRequest,
        batch_size: int = 250,
    ) -> PipelineSnapshotPruneResponse:
        """Counts or deletes old anonymous snapshots that nothing references.

        Args:
            prune_request: Which snapshots to prune and whether to delete
                them or only count them.
            batch_size: Maximum number of snapshots deleted per transaction.

        Returns:
            The number of deleted or, for a dry run, eligible snapshots.
        """
        eligible = (
            col(PipelineSnapshotSchema.project_id) == prune_request.project,
            col(PipelineSnapshotSchema.name).is_(None),
            col(PipelineSnapshotSchema.created) < prune_request.older_than,
            ~self._snapshot_is_referenced(),
        )

        if not prune_request.apply:
            with Session(self.engine) as session:
                count = session.exec(
                    select(func.count())
                    .select_from(PipelineSnapshotSchema)
                    .where(*eligible)
                ).one()
            return PipelineSnapshotPruneResponse(snapshot_count=count)

        deleted_count = 0
        while True:
            # Each batch re-evaluates the reachability rule, so a snapshot
            # that only became unreferenced because the previous batch deleted
            # the snapshots derived from it is collected by a later batch.
            with Session(self.engine) as session:
                candidate_ids = session.exec(
                    select(PipelineSnapshotSchema.id)
                    .where(*eligible)
                    .limit(batch_size)
                ).all()
                if not candidate_ids:
                    return PipelineSnapshotPruneResponse(
                        snapshot_count=deleted_count
                    )

                # Lock the candidates by primary key rather than the scan
                # itself, so the locks stay bounded to one batch. Concurrent
                # inserts referencing a locked snapshot wait and then fail
                # their foreign key check instead of being cascaded away.
                snapshot_ids = session.exec(
                    select(PipelineSnapshotSchema.id)
                    .where(
                        col(PipelineSnapshotSchema.id).in_(candidate_ids),
                        *eligible,
                    )
                    .with_for_update()
                ).all()
                self._delete_snapshots(
                    session=session, snapshot_ids=snapshot_ids
                )
                session.commit()

            deleted_count += len(snapshot_ids)

    def _snapshot_name_taken(
        self, snapshot: PipelineSnapshotRequest, name: Optional[str]
    ) -> bool:
        """Check if a snapshot request names a snapshot that it doesn't replace.

        Args:
            snapshot: The snapshot request.
            name: The name of the new snapshot, if it has one.

        Returns:
            If another snapshot of the pipeline has the name and the request
            doesn't replace it.
        """
        return bool(
            name
            and not snapshot.replace
            and self._snapshot_exists(pipeline_id=snapshot.pipeline, name=name)
        )

    def _release_snapshot_name(
        self,
        session: Session,
        pipeline_id: UUID,
        name: str,
        exclude_snapshot_id: Optional[UUID] = None,
    ) -> None:
        """Free a snapshot name so that another snapshot can take it.

        The snapshot currently holding the name is deleted when nothing
        references it, and otherwise kept without a name so that run history
        and other consumers stay intact.

        Args:
            session: SQLAlchemy session.
            pipeline_id: The pipeline ID of the snapshot.
            name: The name to free.
            exclude_snapshot_id: Snapshot that is allowed to keep the name.
        """
        existing = session.exec(
            select(
                PipelineSnapshotSchema.id,
                self._snapshot_is_referenced().label("is_referenced"),
            )
            .where(
                col(PipelineSnapshotSchema.pipeline_id) == pipeline_id,
                col(PipelineSnapshotSchema.name) == name,
            )
            .with_for_update()
        ).first()

        if existing is None or existing[0] == exclude_snapshot_id:
            return

        existing_id, is_referenced = existing
        if is_referenced:
            session.execute(
                update(PipelineSnapshotSchema)
                .where(col(PipelineSnapshotSchema.id) == existing_id)
                .values(name=None)
            )
            self._drop_snapshot_trigger_assoc(
                snapshot_id=existing_id,
                session=session,
            )
        else:
            self._delete_snapshots(session=session, snapshot_ids=[existing_id])

    def create_snapshot(
        self,
        snapshot: PipelineSnapshotRequest,
    ) -> PipelineSnapshotResponse:
        """Creates a new snapshot.

        Args:
            snapshot: The snapshot to create.

        Raises:
            EntityExistsError: If a snapshot with the same name already
                exists for the same pipeline.
            RuntimeError: If the snapshot creation fails.

        Returns:
            The newly created snapshot.
        """
        # Serialize before opening the session so that a serialization failure
        # never reaches the database and the transaction only holds DB work.
        serialized_step_configurations = [
            (
                step_name,
                step_configuration.model_dump_json(exclude={"config"}),
                json.dumps(step_configuration.spec.upstream_steps),
            )
            for step_name, step_configuration in snapshot.step_configurations.items()
        ]
        new_snapshot = PipelineSnapshotSchema.from_request(
            snapshot, code_reference_id=None
        )
        step_configurations = [
            StepConfigurationSchema(
                index=index,
                name=step_name,
                # Don't include the merged config in the step configurations,
                # we reconstruct it in the `to_model` method using the pipeline
                # configuration.
                config=serialized_configuration,
                upstream_steps=upstream_steps,
                snapshot_id=new_snapshot.id,
            )
            for index, (
                step_name,
                serialized_configuration,
                upstream_steps,
            ) in enumerate(serialized_step_configurations)
        ]

        with Session(self.engine) as session:
            self._set_request_user_id(request_model=snapshot, session=session)
            # The schema was built before the active user was looked up.
            new_snapshot.user_id = snapshot.user
            self._get_reference_schema_by_id(
                resource=snapshot,
                reference_schema=StackSchema,
                reference_id=snapshot.stack,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=snapshot,
                reference_schema=PipelineSchema,
                reference_id=snapshot.pipeline,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=snapshot,
                reference_schema=PipelineBuildSchema,
                reference_id=snapshot.build,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=snapshot,
                reference_schema=ScheduleSchema,
                reference_id=snapshot.schedule,
                session=session,
            )

            if snapshot.code_reference:
                self._get_reference_schema_by_id(
                    resource=snapshot,
                    reference_schema=CodeRepositorySchema,
                    reference_id=snapshot.code_reference.code_repository,
                    session=session,
                )

            self._get_reference_schema_by_id(
                resource=snapshot,
                reference_schema=RunTemplateSchema,
                reference_id=snapshot.template,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=snapshot,
                reference_schema=PipelineSnapshotSchema,
                reference_id=snapshot.source_snapshot,
                session=session,
            )

            if isinstance(snapshot.name, str):
                validate_name(snapshot)

            # Ends the read transaction first, see `_store_payloads`.
            session.commit()
            # Checked before storing payloads, so that a request that fails
            # these checks stores none. A snapshot that takes the name
            # concurrently is only detected by the commit below.
            name_taken_message = (
                f"Snapshot with name `{new_snapshot.name}` already exists "
                f"for pipeline `{snapshot.pipeline}`. If you want to replace "
                "the existing snapshot, set the `replace` flag to `True`."
            )
            if self._snapshot_name_taken(snapshot, name=new_snapshot.name):
                raise EntityExistsError(name_taken_message)
            payload_ids = self._store_new_payloads(
                get_inline_payload_values(new_snapshot, *step_configurations)
            )
            reference_payloads(payload_ids, new_snapshot, *step_configurations)

            if isinstance(snapshot.name, str) and snapshot.replace:
                self._release_snapshot_name(
                    session=session,
                    pipeline_id=snapshot.pipeline,
                    name=snapshot.name,
                )

            new_snapshot.code_reference_id = (
                self._create_or_reuse_code_reference(
                    session=session,
                    project_id=snapshot.project,
                    code_reference=snapshot.code_reference,
                )
            )

            session.add(new_snapshot)
            session.add_all(step_configurations)

            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                if self._snapshot_name_taken(snapshot, name=new_snapshot.name):
                    raise EntityExistsError(name_taken_message)
                raise RuntimeError("Snapshot creation failed.") from e

            self._attach_tags_to_resources(
                tags=snapshot.tags,
                resources=new_snapshot,
                session=session,
            )
            new_snapshot = self._reload_for_response(session, new_snapshot)

            return new_snapshot.to_model(
                include_metadata=True, include_resources=True
            )

    def get_snapshot(
        self,
        snapshot_id: UUID,
        hydrate: bool = True,
        step_configuration_filter: Optional[List[str]] = None,
        include_config_schema: Optional[bool] = None,
    ) -> PipelineSnapshotResponse:
        """Get a snapshot with a given ID.

        Args:
            snapshot_id: ID of the snapshot.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.
            step_configuration_filter: List of step configurations to include in
                the response. If not given, all step configurations will be
                included.
            include_config_schema: Whether to include the config schema in the
                response.

        Returns:
            The snapshot.
        """
        with Session(self.engine) as session:
            snapshot = self._get_schema_by_id(
                resource_id=snapshot_id,
                schema_class=PipelineSnapshotSchema,
                session=session,
                query_options=PipelineSnapshotSchema.get_query_options(
                    include_metadata=hydrate, include_resources=True
                ),
            )

            return snapshot.to_model(
                include_metadata=hydrate,
                include_resources=True,
                step_configuration_filter=step_configuration_filter,
                include_config_schema=include_config_schema,
            )

    def list_snapshots(
        self,
        snapshot_filter_model: PipelineSnapshotFilter,
        hydrate: bool = False,
    ) -> Page[PipelineSnapshotResponse]:
        """List all snapshots matching the given filter criteria.

        Args:
            snapshot_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all snapshots matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=snapshot_filter_model,
                session=session,
            )
            query = select(PipelineSnapshotSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=PipelineSnapshotSchema,
                filter_model=snapshot_filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    def update_snapshot(
        self,
        snapshot_id: UUID,
        snapshot_update: PipelineSnapshotUpdate,
    ) -> PipelineSnapshotResponse:
        """Update a snapshot.

        Args:
            snapshot_id: The ID of the snapshot to update.
            snapshot_update: The update to apply.

        Raises:
            EntityExistsError: If a snapshot with the same version already
                exists for the same pipeline.
            RuntimeError: If the snapshot update fails.

        Returns:
            The updated snapshot.
        """
        with Session(self.engine) as session:
            snapshot = self._get_schema_by_id(
                resource_id=snapshot_id,
                schema_class=PipelineSnapshotSchema,
                session=session,
            )

            if isinstance(snapshot_update.name, str):
                validate_name(snapshot_update)

                if snapshot_update.replace:
                    self._release_snapshot_name(
                        session=session,
                        pipeline_id=snapshot.pipeline_id,
                        name=snapshot_update.name,
                        exclude_snapshot_id=snapshot.id,
                    )

            snapshot.update(snapshot_update)

            try:
                session.add(snapshot)
                session.commit()
            except IntegrityError as e:
                session.rollback()
                if snapshot.name and self._snapshot_exists(
                    pipeline_id=snapshot.pipeline_id,
                    name=snapshot.name,
                ):
                    raise EntityExistsError(
                        f"Snapshot with name `{snapshot.name}` already exists "
                        f"for pipeline {snapshot.pipeline_id}. If you want to "
                        "replace the existing snapshot, set the `replace` flag "
                        "to `True`."
                    )
                else:
                    raise RuntimeError("Snapshot update failed.") from e

            self._attach_tags_to_resources(
                tags=snapshot_update.add_tags,
                resources=snapshot,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=snapshot_update.remove_tags,
                resources=snapshot,
                session=session,
            )

            if snapshot.name is None:
                self._drop_snapshot_trigger_assoc(
                    snapshot_id=snapshot.id,
                    session=session,
                )
                session.commit()

            snapshot = self._reload_for_response(session, snapshot)
            return snapshot.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_snapshot(self, snapshot_id: UUID) -> None:
        """Deletes a snapshot.

        Args:
            snapshot_id: The ID of the snapshot to delete.
        """
        with Session(self.engine) as session:
            snapshot = self._get_schema_by_id(
                resource_id=snapshot_id,
                schema_class=PipelineSnapshotSchema,
                session=session,
            )

            session.delete(snapshot)

            # We set the reference of all snapshots to this snapshot to null
            # manually as we can't have a foreign key there to avoid a cycle
            snapshots = session.exec(
                select(PipelineSnapshotSchema).where(
                    PipelineSnapshotSchema.source_snapshot_id == snapshot_id
                )
            ).all()

            for snapshot in snapshots:
                snapshot.source_snapshot_id = None
                session.add(snapshot)

            # Remove the attached trigger snapshots

            session.execute(
                delete(TriggerSnapshotSchema).where(
                    col(TriggerSnapshotSchema.snapshot_id).in_(
                        [s.id for s in snapshots]
                    )
                )
            )

            session.commit()

    def run_snapshot(
        self,
        snapshot_id: UUID,
        run_request: PipelineSnapshotRunRequest,
    ) -> NoReturn:
        """Run a snapshot.

        Args:
            snapshot_id: The ID of the snapshot to run.
            run_request: Configuration for the run.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            "Running a snapshot is not possible with a local store."
        )

    def replay_run(
        self,
        run_id: UUID,
        run_configuration: ReplayRunConfiguration,
    ) -> NoReturn:
        """Replay a pipeline run.

        Args:
            run_id: The ID of the pipeline run to replay.
            run_configuration: Replay configuration.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            "Replaying a pipeline run is not possible with a local store."
        )

    def publish_run_events(
        self,
        pipeline_run_id: UUID,
        batch: StreamBatchRequest,
    ) -> NoReturn:
        """Publish a batch of live events to a pipeline run's stream.

        Args:
            pipeline_run_id: The ID of the run the events belong to.
            batch: The batch of events to publish.

        Raises:
            NotImplementedError: Always — the local store has no broker.
        """
        raise NotImplementedError(
            "Publishing live events is not possible with a local store."
        )

    # -------------------- Deployments --------------------

    @track_decorator(AnalyticsEvent.CREATE_DEPLOYMENT)
    def create_deployment(
        self, deployment: DeploymentRequest
    ) -> DeploymentResponse:
        """Create a new deployment.

        Args:
            deployment: The deployment to create.

        Returns:
            The newly created deployment.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=deployment, session=session
            )
            self._verify_name_uniqueness(
                resource=deployment,
                schema=DeploymentSchema,
                session=session,
            )
            self._get_reference_schema_by_id(
                resource=deployment,
                reference_schema=PipelineSnapshotSchema,
                reference_id=deployment.snapshot_id,
                session=session,
            )
            self._get_reference_schema_by_id(
                resource=deployment,
                reference_schema=StackComponentSchema,
                reference_id=deployment.deployer_id,
                session=session,
                reference_type="deployer",
            )
            deployment_schema = DeploymentSchema.from_request(deployment)
            session.add(deployment_schema)
            session.commit()

            self._attach_tags_to_resources(
                tags=deployment.tags,
                resources=deployment_schema,
                session=session,
            )

            session.refresh(deployment_schema)

            # Track deployment and mark onboarding as completed
            self._update_onboarding_state(
                completed_steps={
                    OnboardingStep.PIPELINE_DEPLOYED,
                    OnboardingStep.OSS_ONBOARDING_COMPLETED,
                    OnboardingStep.PRO_ONBOARDING_COMPLETED,
                },
                session=session,
            )

            return deployment_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def get_deployment(
        self, deployment_id: UUID, hydrate: bool = True
    ) -> DeploymentResponse:
        """Get a deployment with a given ID.

        Args:
            deployment_id: ID of the deployment.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The deployment.
        """
        with Session(self.engine) as session:
            deployment = self._get_schema_by_id(
                resource_id=deployment_id,
                schema_class=DeploymentSchema,
                session=session,
            )
            return deployment.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_deployments(
        self,
        deployment_filter_model: DeploymentFilter,
        hydrate: bool = False,
    ) -> Page[DeploymentResponse]:
        """List all deployments matching the given filter criteria.

        Args:
            deployment_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all deployments matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=deployment_filter_model,
                session=session,
            )
            query = select(DeploymentSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=DeploymentSchema,
                filter_model=deployment_filter_model,
                hydrate=hydrate,
            )

    def update_deployment(
        self,
        deployment_id: UUID,
        deployment_update: DeploymentUpdate,
    ) -> DeploymentResponse:
        """Update a deployment.

        Args:
            deployment_id: The ID of the deployment to update.
            deployment_update: The update to apply.

        Returns:
            The updated deployment.
        """
        with Session(self.engine) as session:
            deployment = self._get_schema_by_id(
                resource_id=deployment_id,
                schema_class=DeploymentSchema,
                session=session,
            )

            self._verify_name_uniqueness(
                resource=deployment_update,
                schema=deployment,
                session=session,
            )
            self._get_reference_schema_by_id(
                resource=deployment,
                reference_schema=PipelineSnapshotSchema,
                reference_id=deployment_update.snapshot_id,
                session=session,
            )

            deployment.update(deployment_update)
            session.add(deployment)
            session.commit()

            self._attach_tags_to_resources(
                tags=deployment_update.add_tags,
                resources=deployment,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=deployment_update.remove_tags,
                resources=deployment,
                session=session,
            )

            session.refresh(deployment)

            return deployment.to_model(
                include_metadata=True, include_resources=True
            )

    @track_decorator(AnalyticsEvent.DELETE_DEPLOYMENT)
    def delete_deployment(self, deployment_id: UUID) -> None:
        """Delete a deployment.

        Args:
            deployment_id: The ID of the deployment to delete.
        """
        with Session(self.engine) as session:
            deployment = self._get_schema_by_id(
                resource_id=deployment_id,
                schema_class=DeploymentSchema,
                session=session,
            )

            session.delete(deployment)
            session.commit()

        # -------------------- Curated visualizations --------------------

    def _assert_curated_visualization_duplicate(
        self,
        session: Session,
        *,
        artifact_visualization_id: UUID,
        resource_id: UUID,
        resource_type: VisualizationResourceTypes,
    ) -> None:
        """Ensure a curated visualization link does not already exist.

        Args:
            session: The database session.
            artifact_visualization_id: The ID of the artifact visualization.
            resource_id: The ID of the resource.
            resource_type: The type of the resource.

        Raises:
            EntityExistsError: If a curated visualization link already exists.
        """
        existing = session.exec(
            select(CuratedVisualizationSchema)
            .where(
                CuratedVisualizationSchema.artifact_visualization_id
                == artifact_visualization_id
            )
            .where(CuratedVisualizationSchema.resource_id == resource_id)
            .where(
                CuratedVisualizationSchema.resource_type == resource_type.value
            )
        ).first()
        if existing is not None:
            raise EntityExistsError(
                "A curated visualization for this resource already exists "
                "for the specified artifact visualization."
            )

    def _assert_curated_visualization_display_order_unique(
        self,
        session: Session,
        *,
        resource_id: UUID,
        resource_type: VisualizationResourceTypes,
        display_order: Optional[int],
        exclude_visualization_id: Optional[UUID] = None,
    ) -> None:
        """Ensure curated visualizations per resource use unique display orders.

        Args:
            session: The database session.
            resource_id: The ID of the resource.
            resource_type: The type of the resource.
            display_order: The display order to check.
            exclude_visualization_id: The ID of the visualization to exclude.

        Raises:
            EntityExistsError: If a curated visualization for this resource already uses the display order.
        """
        if display_order is None:
            return

        statement = (
            select(CuratedVisualizationSchema)
            .where(CuratedVisualizationSchema.resource_id == resource_id)
            .where(
                CuratedVisualizationSchema.resource_type == resource_type.value
            )
            .where(CuratedVisualizationSchema.display_order == display_order)
        )
        if exclude_visualization_id is not None:
            statement = statement.where(
                CuratedVisualizationSchema.id != exclude_visualization_id
            )

        existing = session.exec(statement).first()
        if existing is not None:
            raise EntityExistsError(
                "A curated visualization for this resource already uses the "
                f"display order '{display_order}'. Please choose a different value."
            )

    def create_curated_visualization(
        self, visualization: CuratedVisualizationRequest
    ) -> CuratedVisualizationResponse:
        """Persist a curated visualization link.

        Args:
            visualization: The curated visualization to create.

        Returns:
            The created curated visualization.

        Raises:
            IllegalOperationError: If the curated visualization does not target the same project as the artifact visualization.
            ValueError: If the resource type is invalid.
            KeyError: If the resource is not found.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=visualization, session=session
            )

            artifact_visualization: ArtifactVisualizationSchema = (
                self._get_reference_schema_by_id(
                    resource=visualization,
                    reference_schema=ArtifactVisualizationSchema,
                    reference_id=visualization.artifact_visualization_id,
                    session=session,
                )
            )

            artifact_version = artifact_visualization.artifact_version
            project_id = artifact_version.project_id

            if visualization.project != project_id:
                raise IllegalOperationError(
                    "Curated visualizations must target the same project as "
                    "the artifact visualization."
                )
            project_id = visualization.project

            resource_schema_map: Dict[
                VisualizationResourceTypes, Type[BaseSchema]
            ] = {
                VisualizationResourceTypes.DEPLOYMENT: DeploymentSchema,
                VisualizationResourceTypes.MODEL: ModelSchema,
                VisualizationResourceTypes.PIPELINE: PipelineSchema,
                VisualizationResourceTypes.PIPELINE_RUN: PipelineRunSchema,
                VisualizationResourceTypes.PIPELINE_SNAPSHOT: PipelineSnapshotSchema,
                VisualizationResourceTypes.PROJECT: ProjectSchema,
            }

            if visualization.resource_type not in resource_schema_map:
                raise ValueError(
                    f"Invalid resource type: {visualization.resource_type}"
                )

            schema_class = resource_schema_map[visualization.resource_type]
            resource_schema = session.exec(
                select(schema_class).where(
                    schema_class.id == visualization.resource_id
                )
            ).first()

            if not resource_schema:
                raise KeyError(
                    f"Resource of type '{visualization.resource_type.value}' "
                    f"with ID {visualization.resource_id} not found."
                )

            if hasattr(resource_schema, "project_id"):
                resource_project_id = resource_schema.project_id
                if resource_project_id and resource_project_id != project_id:
                    raise IllegalOperationError(
                        f"Resource {visualization.resource_type.value} with ID "
                        f"{visualization.resource_id} belongs to a different project than "
                        f"the curated visualization (project ID: {project_id})."
                    )

            self._assert_curated_visualization_duplicate(
                session=session,
                artifact_visualization_id=visualization.artifact_visualization_id,
                resource_id=visualization.resource_id,
                resource_type=visualization.resource_type,
            )
            if visualization.display_order is not None:
                self._assert_curated_visualization_display_order_unique(
                    session=session,
                    resource_id=visualization.resource_id,
                    resource_type=visualization.resource_type,
                    display_order=visualization.display_order,
                )

            schema = CuratedVisualizationSchema.from_request(visualization)

            session.add(schema)
            session.commit()
            session.refresh(schema)

            return schema.to_model(
                include_metadata=True,
                include_resources=True,
            )

    def get_curated_visualization(
        self, visualization_id: UUID, hydrate: bool = True
    ) -> CuratedVisualizationResponse:
        """Fetch a curated visualization by ID.

        Args:
            visualization_id: The ID of the curated visualization to fetch.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The curated visualization with the given ID.
        """
        with Session(self.engine) as session:
            schema: CuratedVisualizationSchema = self._get_schema_by_id(
                resource_id=visualization_id,
                schema_class=CuratedVisualizationSchema,
                session=session,
            )
            return schema.to_model(
                include_metadata=hydrate,
                include_resources=hydrate,
            )

    def update_curated_visualization(
        self,
        visualization_id: UUID,
        visualization_update: CuratedVisualizationUpdate,
    ) -> CuratedVisualizationResponse:
        """Update mutable fields on a curated visualization.

        Args:
            visualization_id: The ID of the curated visualization to update.
            visualization_update: The update to apply to the curated visualization.

        Returns:
            The updated curated visualization.
        """
        with Session(self.engine) as session:
            schema = self._get_schema_by_id(
                resource_id=visualization_id,
                schema_class=CuratedVisualizationSchema,
                session=session,
            )
            update_fields = visualization_update.model_dump(exclude_unset=True)
            if "display_order" in update_fields:
                new_display_order = update_fields["display_order"]
                if new_display_order is not None:
                    self._assert_curated_visualization_display_order_unique(
                        session=session,
                        resource_id=schema.resource_id,
                        resource_type=VisualizationResourceTypes(
                            schema.resource_type
                        ),
                        display_order=new_display_order,
                        exclude_visualization_id=visualization_id,
                    )
                # Explicit None clears the display order, so uniqueness validation is skipped.

            schema.update(visualization_update)
            session.add(schema)
            session.commit()
            session.refresh(schema)

            return schema.to_model(
                include_metadata=True,
                include_resources=True,
            )

    def delete_curated_visualization(self, visualization_id: UUID) -> None:
        """Delete a curated visualization.

        Args:
            visualization_id: The ID of the curated visualization to delete.
        """
        with Session(self.engine) as session:
            schema = self._get_schema_by_id(
                resource_id=visualization_id,
                schema_class=CuratedVisualizationSchema,
                session=session,
            )
            session.delete(schema)
            session.commit()

    # -------------------- Run templates --------------------

    @track_decorator(AnalyticsEvent.CREATED_RUN_TEMPLATE)
    def create_run_template(
        self,
        template: RunTemplateRequest,
    ) -> RunTemplateResponse:
        """Create a new run template.

        Args:
            template: The template to create.

        Returns:
            The newly created template.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=template, session=session)

            self._verify_name_uniqueness(
                resource=template,
                schema=RunTemplateSchema,
                session=session,
            )

            snapshot = self._get_reference_schema_by_id(
                resource=template,
                reference_schema=PipelineSnapshotSchema,
                reference_id=template.source_snapshot_id,
                session=session,
            )

            template_utils.validate_snapshot_is_templatable(snapshot)

            template_schema = RunTemplateSchema.from_request(request=template)

            if not template.hidden:
                # Also update the name and description of the underlying
                # snapshot
                snapshot.name = template.name
                snapshot.description = template.description
                session.add(snapshot)

            session.add(template_schema)
            session.commit()
            session.refresh(template_schema)

            self._attach_tags_to_resources(
                tags=template.tags,
                resources=template_schema,
                session=session,
            )

            template_schema = self._reload_for_response(
                session, template_schema
            )

            return template_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def get_run_template(
        self, template_id: UUID, hydrate: bool = True
    ) -> RunTemplateResponse:
        """Get a run template with a given ID.

        Args:
            template_id: ID of the template.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The template.
        """
        with Session(self.engine) as session:
            template = self._get_schema_by_id(
                resource_id=template_id,
                schema_class=RunTemplateSchema,
                session=session,
                query_options=RunTemplateSchema.get_query_options(
                    include_metadata=hydrate, include_resources=True
                ),
            )
            return template.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_run_templates(
        self,
        template_filter_model: RunTemplateFilter,
        hydrate: bool = False,
    ) -> Page[RunTemplateResponse]:
        """List all run templates matching the given filter criteria.

        Args:
            template_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all templates matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=template_filter_model,
                session=session,
            )
            query = select(RunTemplateSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=RunTemplateSchema,
                filter_model=template_filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    def update_run_template(
        self,
        template_id: UUID,
        template_update: RunTemplateUpdate,
    ) -> RunTemplateResponse:
        """Updates a run template.

        Args:
            template_id: The ID of the template to update.
            template_update: The update to apply.

        Returns:
            The updated template.
        """
        with Session(self.engine) as session:
            template = self._get_schema_by_id(
                resource_id=template_id,
                schema_class=RunTemplateSchema,
                session=session,
            )

            template.update(template_update)
            session.add(template)
            session.commit()
            session.refresh(template)

            self._attach_tags_to_resources(
                tags=template_update.add_tags,
                resources=template,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=template_update.remove_tags,
                resources=template,
                session=session,
            )

            template = self._reload_for_response(session, template)

            return template.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_run_template(self, template_id: UUID) -> None:
        """Delete a run template.

        Args:
            template_id: The ID of the template to delete.
        """
        with Session(self.engine) as session:
            template = self._get_schema_by_id(
                resource_id=template_id,
                schema_class=RunTemplateSchema,
                session=session,
            )

            session.delete(template)
            # We set the reference of all snapshots to this template to null
            # manually as we can't have a foreign key there to avoid a cycle
            snapshots = session.exec(
                select(PipelineSnapshotSchema).where(
                    PipelineSnapshotSchema.template_id == template_id
                )
            ).all()
            for snapshot in snapshots:
                snapshot.template_id = None
                session.add(snapshot)

            session.commit()

    def run_template(
        self,
        template_id: UUID,
        run_configuration: Optional[PipelineRunConfiguration] = None,
    ) -> NoReturn:
        """Run a template.

        Args:
            template_id: The ID of the template to run.
            run_configuration: Configuration for the run.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            "Running a template is not possible with a local store."
        )

    # ----------------------------- Pipeline runs -----------------------------

    def get_pipeline_run_dag(
        self,
        pipeline_run_id: UUID,
        include_step_metadata: Optional[List[str]] = None,
    ) -> PipelineRunDAG:
        """Get the DAG of a pipeline run.

        Args:
            pipeline_run_id: The ID of the pipeline run.
            include_step_metadata: Run metadata keys for which to include the
                values in the step nodes.

        Returns:
            The DAG of the pipeline run.
        """
        helper = DAGGeneratorHelper()
        with Session(self.engine) as session:
            run = self._get_schema_by_id(
                resource_id=pipeline_run_id,
                schema_class=PipelineRunSchema,
                session=session,
                query_options=[
                    load_only(
                        jl_arg(PipelineRunSchema.status),
                        jl_arg(PipelineRunSchema.created),
                        jl_arg(PipelineRunSchema.start_time),
                    ),
                    selectinload(jl_arg(PipelineRunSchema.snapshot)).load_only(
                        jl_arg(PipelineSnapshotSchema.pipeline_configuration),
                        jl_arg(
                            PipelineSnapshotSchema.pipeline_configuration_payload_id
                        ),
                        jl_arg(PipelineSnapshotSchema.is_dynamic),
                    ),
                    selectinload(
                        jl_arg(PipelineRunSchema.snapshot)
                    ).selectinload(
                        jl_arg(
                            PipelineSnapshotSchema.pipeline_configuration_payload
                        )
                    ),
                    selectinload(jl_arg(PipelineRunSchema.snapshot))
                    .selectinload(
                        jl_arg(PipelineSnapshotSchema.step_configurations)
                    )
                    .options(*StepConfigurationSchema.load_payloads()),
                    selectinload(
                        jl_arg(PipelineRunSchema.step_runs)
                    ).load_only(
                        jl_arg(StepRunSchema.name),
                        jl_arg(StepRunSchema.status),
                        jl_arg(StepRunSchema.start_time),
                        jl_arg(StepRunSchema.end_time),
                    ),
                    selectinload(jl_arg(PipelineRunSchema.step_runs))
                    .selectinload(jl_arg(StepRunSchema.dynamic_config))
                    .options(*StepConfigurationSchema.load_payloads()),
                    selectinload(jl_arg(PipelineRunSchema.wait_conditions)),
                    selectinload(jl_arg(PipelineRunSchema.step_runs))
                    .selectinload(jl_arg(StepRunSchema.triggered_runs))
                    .load_only(
                        jl_arg(PipelineRunSchema.id),
                        jl_arg(PipelineRunSchema.name),
                        jl_arg(PipelineRunSchema.start_time),
                        jl_arg(PipelineRunSchema.end_time),
                        jl_arg(PipelineRunSchema.status),
                        jl_arg(PipelineRunSchema.index),
                    ),
                    selectinload(
                        jl_arg(PipelineRunSchema.child_runs)
                    ).load_only(
                        jl_arg(PipelineRunSchema.id),
                        jl_arg(PipelineRunSchema.name),
                        jl_arg(PipelineRunSchema.start_time),
                        jl_arg(PipelineRunSchema.end_time),
                        jl_arg(PipelineRunSchema.status),
                    ),
                ],
            )
            assert run.snapshot is not None
            snapshot = run.snapshot
            for condition in run.wait_conditions:
                node_metadata: Dict[str, Any] = {
                    "status": condition.status,
                    "type": condition.type,
                    "created_at": condition.created.isoformat(),
                }
                if condition.resolution:
                    node_metadata["resolution"] = condition.resolution
                if condition.question:
                    node_metadata["question"] = condition.question
                if condition.resolved_at:
                    node_metadata["resolved_at"] = (
                        condition.resolved_at.isoformat()
                    )

                helper.add_wait_condition_node(
                    node_id=helper.get_wait_condition_node_id(condition.name),
                    id=condition.id,
                    name=condition.name,
                    **node_metadata,
                )

            step_runs = {
                step.name: step
                for step in run.step_runs
                if step.status != ExecutionStatus.RETRIED.value
            }

            pipeline_configuration = snapshot.get_pipeline_configuration()
            pipeline_configuration.finalize_substitutions(
                start_time=run.substitution_time, inplace=True
            )

            if snapshot.is_dynamic:
                # Ignore static config templates for dynamic pipeline DAGs
                steps = {
                    name: DAGStepView.from_dict(
                        json.loads(step_run.dynamic_config.resolved_config),  # type: ignore[union-attr]
                        substitutions=pipeline_configuration.substitutions,
                    )
                    for name, step_run in step_runs.items()
                }
            else:
                steps = {
                    config_table.name: DAGStepView.from_dict(
                        json.loads(config_table.resolved_config),
                        substitutions=pipeline_configuration.substitutions,
                    )
                    for config_table in snapshot.step_configurations
                }

            input_artifact_rows = {}
            output_artifact_rows = {}
            step_metadata: Dict[UUID, Dict[str, "MetadataType"]] = {}
            if step_runs:
                input_artifact_rows = load_input_artifact_rows(
                    session=session, pipeline_run_id=pipeline_run_id
                )
                output_artifact_rows = load_output_artifact_rows(
                    session=session, pipeline_run_id=pipeline_run_id
                )
                if include_step_metadata:
                    step_metadata = load_step_run_metadata(
                        session=session,
                        pipeline_run_id=pipeline_run_id,
                        metadata_keys=include_step_metadata,
                    )

            regular_output_artifact_nodes: Dict[
                str, Dict[str, PipelineRunDAG.Node]
            ] = defaultdict(dict)
            input_artifact_nodes_by_id: Dict[UUID, List[str]] = defaultdict(
                list
            )

            def _get_regular_output_artifact_node(
                step_name: str, output_name: str
            ) -> PipelineRunDAG.Node:
                substituted_output_name = format_name_template(
                    output_name,
                    substitutions=steps[step_name].config.substitutions,
                )
                return regular_output_artifact_nodes[step_name][
                    substituted_output_name
                ]

            for step_name, step in sort_dag_steps(steps):
                upstream_steps = set(step.spec.upstream_steps)

                step_id = None
                metadata: Dict[str, Any] = {}

                if step.config.step_type:
                    metadata["type"] = step.config.step_type.value

                if group_info := step.config.group:
                    metadata["group"] = group_info.model_dump(mode="json")

                step_run = step_runs.get(step_name)
                if step_run:
                    step_id = step_run.id
                    metadata["status"] = step_run.status

                    if step_run.start_time:
                        metadata["start_time"] = (
                            step_run.start_time.isoformat()
                        )

                        if step_run.end_time:
                            metadata["duration"] = (
                                step_run.end_time - step_run.start_time
                            ).total_seconds()

                    if extra_metadata := step_metadata.get(step_run.id):
                        metadata["run_metadata"] = extra_metadata

                step_node = helper.add_step_node(
                    node_id=helper.get_step_node_id(name=step_name),
                    id=step_id,
                    name=step_name,
                    **metadata,
                )

                if step_run:
                    for input in input_artifact_rows.get(step_run.id, []):
                        input_type = StepRunInputArtifactType(input.type)

                        if input_type == StepRunInputArtifactType.STEP_OUTPUT:
                            # This is a regular input artifact, so it is
                            # guaranteed that an upstream step already ran and
                            # produced the artifact.
                            input_config = step.spec.normalized_inputs[
                                input.name
                            ][input.input_index or 0]
                            artifact_node = _get_regular_output_artifact_node(
                                input_config.step_name,
                                input_config.output_name,
                            )

                            # If the upstream step and the current step are
                            # already connected via a regular artifact, we
                            # don't add a direct edge between the two.
                            try:
                                upstream_steps.remove(input_config.step_name)
                            except KeyError:
                                pass
                        else:
                            # This is not a regular input artifact, but a
                            # dynamic (loaded inside the step), external or
                            # lazy-loaded artifact. It might be that this was
                            # produced by another step in this pipeline, but
                            # we want to display them as separate nodes in the
                            # DAG. We can therefore always create a new node
                            # here.
                            is_manual_load = (
                                input.type == StepRunInputArtifactType.MANUAL
                            )
                            artifact_node = helper.add_artifact_node(
                                node_id=helper.get_artifact_node_id(
                                    # For manual loads, the name might not be
                                    # unique, so we use the artifact ID instead.
                                    # We don't need to keep the name consistent
                                    # with placeholder nodes as they don't exist
                                    # for manual loads.
                                    name=str(input.artifact_id)
                                    if is_manual_load
                                    else input.name,
                                    step_name=step_name,
                                    io_type=input.type,
                                    is_input=True,
                                ),
                                id=input.artifact_id,
                                name=input.name,
                                type=input.artifact_type,
                                data_type=Source.model_validate_json(
                                    input.artifact_data_type
                                ).import_path,
                                save_type=input.artifact_save_type,
                            )

                        helper.add_edge(
                            source=artifact_node.node_id,
                            target=step_node.node_id,
                            input_name=input.name,
                            type=input_type.value,
                            index=input.input_index,
                            chunk_index=input.chunk_index,
                            chunk_size=input.chunk_size,
                        )
                        input_artifact_nodes_by_id[input.artifact_id].append(
                            artifact_node.node_id
                        )

                    for output in output_artifact_rows.get(step_run.id, []):
                        # There is a very rare case where a node in the DAG
                        # already exists for an output artifact. This can happen
                        # when there are two steps that have no direct
                        # dependency and can therefore run at the same time, and
                        # one of them is producing an artifact that is then lazy
                        # or dynamically loaded by the other step. We do not
                        # want to merge these and instead display them
                        # separately in the DAG, but if that should ever change
                        # this would be the place to merge them.
                        is_manual_save = (
                            output.artifact_save_type
                            == ArtifactSaveType.MANUAL
                        )
                        artifact_node = helper.add_artifact_node(
                            node_id=helper.get_artifact_node_id(
                                # For manual saves, the name might not be
                                # unique, so we use the artifact ID instead.
                                # We don't need to keep the name consistent
                                # with placeholder nodes as they don't exist
                                # for manual saves.
                                name=str(output.artifact_id)
                                if is_manual_save
                                else output.name,
                                step_name=step_name,
                                io_type=output.artifact_save_type,
                                is_input=False,
                            ),
                            id=output.artifact_id,
                            name=output.name,
                            type=output.artifact_type,
                            data_type=Source.model_validate_json(
                                output.artifact_data_type
                            ).import_path,
                            save_type=output.artifact_save_type,
                        )

                        helper.add_edge(
                            source=step_node.node_id,
                            target=artifact_node.node_id,
                            output_name=output.name,
                            type=output.artifact_save_type,
                        )
                        if (
                            output.artifact_save_type
                            == ArtifactSaveType.STEP_OUTPUT
                        ):
                            regular_output_artifact_nodes[step_name][
                                output.name
                            ] = artifact_node

                    for output_name in step.config.outputs.keys():
                        # If the step failed or is still running, we do not have
                        # its regular outputs. So we populate the DAG with the
                        # outputs from the config instead.
                        substituted_output_name = format_name_template(
                            output_name,
                            substitutions=step.config.substitutions,
                        )
                        if (
                            substituted_output_name
                            in regular_output_artifact_nodes[step_name]
                        ):
                            # If the real output already exists we can skip
                            # adding a new node for it.
                            continue

                        artifact_node = helper.add_artifact_node(
                            node_id=helper.get_artifact_node_id(
                                name=substituted_output_name,
                                step_name=step_name,
                                io_type=ArtifactSaveType.STEP_OUTPUT.value,
                                is_input=False,
                            ),
                            name=substituted_output_name,
                        )
                        helper.add_edge(
                            source=step_node.node_id,
                            target=artifact_node.node_id,
                            output_name=output_name,
                            type=ArtifactSaveType.STEP_OUTPUT.value,
                        )
                        regular_output_artifact_nodes[step_name][
                            substituted_output_name
                        ] = artifact_node

                    for triggered_run in step_run.triggered_runs:
                        triggered_run_metadata: Dict[str, Any] = {
                            "status": triggered_run.status,
                            "index": triggered_run.index,
                        }

                        if triggered_run.start_time:
                            triggered_run_metadata["start_time"] = (
                                triggered_run.start_time.isoformat()
                            )

                            if triggered_run.end_time:
                                triggered_run_metadata["duration"] = (
                                    triggered_run.end_time
                                    - triggered_run.start_time
                                ).total_seconds()

                        triggered_run_node = helper.add_triggered_run_node(
                            node_id=helper.get_triggered_run_node_id(
                                name=triggered_run.name
                            ),
                            id=triggered_run.id,
                            name=triggered_run.name,
                            **triggered_run_metadata,
                        )
                        helper.add_edge(
                            source=step_node.node_id,
                            target=triggered_run_node.node_id,
                        )
                else:
                    for (
                        input_name,
                        input_configs,
                    ) in step.spec.normalized_inputs.items():
                        for input_config in input_configs:
                            # This node should always exist, as the step
                            # configurations are sorted and therefore all
                            # upstream steps should have been processed already.
                            artifact_node = _get_regular_output_artifact_node(
                                input_config.step_name,
                                input_config.output_name,
                            )

                            helper.add_edge(
                                source=artifact_node.node_id,
                                target=step_node.node_id,
                                input_name=input_name,
                                type=StepRunInputArtifactType.STEP_OUTPUT.value,
                                chunk_index=input_config.chunk_index,
                                chunk_size=input_config.chunk_size,
                            )
                            # If the upstream step and the current step are
                            # already connected via a regular artifact, we
                            # don't add a direct edge between the two.
                            try:
                                upstream_steps.remove(input_config.step_name)
                            except KeyError:
                                pass

                    for input_name in step.config.client_lazy_loaders.keys():
                        artifact_node = helper.add_artifact_node(
                            node_id=helper.get_artifact_node_id(
                                name=input_name,
                                step_name=step_name,
                                io_type=StepRunInputArtifactType.LAZY_LOADED.value,
                                is_input=True,
                            ),
                            name=input_name,
                        )
                        helper.add_edge(
                            source=artifact_node.node_id,
                            target=step_node.node_id,
                            input_name=input_name,
                            type=StepRunInputArtifactType.LAZY_LOADED.value,
                        )

                    for (
                        input_name
                    ) in step.config.model_artifacts_or_metadata.keys():
                        artifact_node = helper.add_artifact_node(
                            node_id=helper.get_artifact_node_id(
                                name=input_name,
                                step_name=step_name,
                                io_type=StepRunInputArtifactType.LAZY_LOADED.value,
                                is_input=True,
                            ),
                            name=input_name,
                        )
                        helper.add_edge(
                            source=artifact_node.node_id,
                            target=step_node.node_id,
                            input_name=input_name,
                            type=StepRunInputArtifactType.LAZY_LOADED.value,
                        )

                    for (
                        input_name
                    ) in step.config.external_input_artifacts.keys():
                        artifact_node = helper.add_artifact_node(
                            node_id=helper.get_artifact_node_id(
                                name=input_name,
                                step_name=step_name,
                                io_type=StepRunInputArtifactType.EXTERNAL.value,
                                is_input=True,
                            ),
                            name=input_name,
                        )
                        helper.add_edge(
                            source=artifact_node.node_id,
                            target=step_node.node_id,
                            input_name=input_name,
                            type=StepRunInputArtifactType.EXTERNAL.value,
                        )

                    for output_name in step.config.outputs.keys():
                        substituted_output_name = format_name_template(
                            output_name,
                            substitutions=step.config.substitutions,
                        )
                        artifact_node = helper.add_artifact_node(
                            node_id=helper.get_artifact_node_id(
                                name=substituted_output_name,
                                step_name=step_name,
                                io_type=ArtifactSaveType.STEP_OUTPUT.value,
                                is_input=False,
                            ),
                            name=substituted_output_name,
                        )
                        helper.add_edge(
                            source=step_node.node_id,
                            target=artifact_node.node_id,
                            output_name=output_name,
                            type=ArtifactSaveType.STEP_OUTPUT.value,
                        )
                        regular_output_artifact_nodes[step_name][
                            substituted_output_name
                        ] = artifact_node

                for upstream_step_name in upstream_steps:
                    upstream_node = helper.get_step_node_by_name(
                        upstream_step_name
                    )
                    helper.add_edge(
                        source=upstream_node.node_id,
                        target=step_node.node_id,
                    )

            for child_run in run.child_runs:
                child_run_metadata: Dict[str, Any] = {
                    "status": child_run.status,
                }
                if child_run.start_time:
                    child_run_metadata["start_time"] = (
                        child_run.start_time.isoformat()
                    )
                    if child_run.end_time:
                        child_run_metadata["end_time"] = (
                            child_run.end_time.isoformat()
                        )
                        child_run_metadata["duration"] = (
                            child_run.end_time - child_run.start_time
                        ).total_seconds()

                helper.add_child_run_node(
                    node_id=helper.get_child_run_node_id(child_run.name),
                    id=child_run.id,
                    name=child_run.name,
                    **child_run_metadata,
                )
                # TODO: maybe include nodes for outputs and connect via edges?

        return helper.finalize_dag(
            pipeline_run_id=pipeline_run_id, status=ExecutionStatus(run.status)
        )

    def _get_duplicate_run_name_error_message(
        self, pipeline_run_name: str
    ) -> str:
        """Generate a user-friendly error message for duplicate pipeline run names.

        Args:
            pipeline_run_name: The name of the pipeline run that already exists.

        Returns:
            A formatted error message with helpful suggestions.
        """
        return (
            f"Pipeline run name '{pipeline_run_name}' already exists in this project. "
            f"Each pipeline run must have a unique name.\n\n"
            f"To fix this, you can:\n"
            f"1. Use a different run name\n"
            f'2. Use a dynamic run name with placeholders like: "{pipeline_run_name}_{{date}}_{{time}}"\n'
            f"3. Remove the run name from your configuration to auto-generate unique names\n\n"
            f"For more information on run naming, see: https://docs.zenml.io/concepts/steps_and_pipelines/yaml_configuration#run-name"
        )

    def _get_next_run_index(self, pipeline_id: UUID, session: Session) -> int:
        """Get the next run index for a pipeline.

        Args:
            pipeline_id: The ID of the pipeline to get the next run index for.
            session: SQLAlchemy session.

        Returns:
            The next run index for the pipeline.
        """
        # Commit before acquiring the exclusive lock on the pipeline
        session.commit()
        session.execute(
            update(PipelineSchema)
            .where(col(PipelineSchema.id) == pipeline_id)
            .values(run_count=col(PipelineSchema.run_count) + 1)
        )
        index = session.exec(
            select(PipelineSchema.run_count).where(
                col(PipelineSchema.id) == pipeline_id
            )
        ).one()
        session.commit()
        return index

    def _get_run_references(
        self, pipeline_run: PipelineRunRequest, session: Session
    ) -> Tuple[PipelineSnapshotSchema, Optional[UUID]]:
        """Fetch the snapshot of a run request and check its other references.

        Args:
            pipeline_run: The pipeline run request.
            session: SQLAlchemy session.

        Returns:
            The snapshot of the run, and the root run ID if the run has a
            parent run.
        """
        snapshot = self._get_reference_schema_by_id(
            resource=pipeline_run,
            reference_schema=PipelineSnapshotSchema,
            reference_id=pipeline_run.snapshot,
            session=session,
        )

        if pipeline_run.original_run_id:
            self._get_reference_schema_by_id(
                resource=pipeline_run,
                reference_schema=PipelineRunSchema,
                reference_id=pipeline_run.original_run_id,
                session=session,
                reference_type="original run",
            )

        root_run_id: Optional[UUID] = None
        if pipeline_run.parent_run_id:
            parent_run = self._get_reference_schema_by_id(
                resource=pipeline_run,
                reference_schema=PipelineRunSchema,
                reference_id=pipeline_run.parent_run_id,
                session=session,
                reference_type="parent run",
            )
            root_run_id = parent_run.root_run_id or parent_run.id

        return snapshot, root_run_id

    def _create_run(
        self,
        pipeline_run: PipelineRunRequest,
        snapshot: PipelineSnapshotSchema,
        root_run_id: Optional[UUID],
        orchestrator_environment: str,
        session: Session,
        payload_ids: Optional[Set[str]],
    ) -> PipelineRunResponse:
        """Creates a pipeline run.

        Args:
            pipeline_run: The pipeline run to create.
            snapshot: The snapshot of the run.
            root_run_id: The root run ID, if the run has a parent run.
            orchestrator_environment: The serialized orchestrator environment
                of the run.
            session: SQLAlchemy session.
            payload_ids: The stored payloads of the run, or None while payload
                references are disabled.

        Returns:
            The created pipeline run.

        Raises:
            EntityExistsError: If a run with the same name already exists or
                a log entry with the same source already exists within the
                scope of the same pipeline run.
            KeyError: If the run requires a model version that doesn't exist and
                can not be created.
        """
        self._set_request_user_id(request_model=pipeline_run, session=session)

        index = self._get_next_run_index(
            pipeline_id=snapshot.pipeline_id, session=session
        )

        new_run = PipelineRunSchema.from_request(
            pipeline_run,
            orchestrator_environment=orchestrator_environment,
            pipeline_id=snapshot.pipeline_id,
            index=index,
            enable_heartbeat=snapshot.get_enable_heartbeat(),
            root_run_id=root_run_id,
        )
        reference_payloads(payload_ids, new_run)

        session.add(new_run)

        try:
            session.commit()
        except IntegrityError:
            # We have to rollback the failed session first in order to
            # continue using it
            session.rollback()

            # This can fail if the name is taken by a different run
            self._verify_name_uniqueness(
                resource=pipeline_run,
                schema=PipelineRunSchema,
                session=session,
            )

            # ... or if the snapshot_id and orchestrator_run_id are used
            # by an existing run
            raise EntityExistsError(
                "Unable to create pipeline run: A pipeline run with "
                "the same snapshot_id and orchestrator_run_id "
                "already exists."
            )

        if pipeline_run.logs is not None:
            if isinstance(pipeline_run.logs, UUID):
                logs = self._get_reference_schema_by_id(
                    resource=pipeline_run,
                    reference_schema=LogsSchema,
                    reference_id=pipeline_run.logs,
                    session=session,
                )
                self._update_logs(
                    logs_schema=logs,
                    logs_update=LogsUpdate(pipeline_run_id=new_run.id),
                    session=session,
                )
            else:
                logs_request = pipeline_run.logs
                # We create a new logs request here because we need to make sure
                # that the source and the run id are properly set.
                self._create_logs(
                    logs=LogsRequest(
                        id=logs_request.id,
                        uri=logs_request.uri,
                        # If we are sending a pipeline run request with a logs request
                        # object, we need to tie it to the same user and project.
                        project=pipeline_run.project,
                        user=pipeline_run.user,
                        # TODO: Remove fallback when not supporting
                        # clients <0.84.0 anymore
                        source=logs_request.source or "client",
                        artifact_store_id=logs_request.artifact_store_id,
                        log_store_id=logs_request.log_store_id,
                        pipeline_run_id=new_run.id,
                    ),
                    session=session,
                    verify=False,
                )

        # The commits expired the snapshot, and the backfill may have moved
        # its configuration since, so this reads the current reference. Its
        # payload never loads lazily.
        if snapshot.pipeline_configuration_payload_id:
            session.refresh(
                snapshot, attribute_names=["pipeline_configuration_payload"]
            )
        try:
            model_version_id = self._get_or_create_model_version_for_run(
                new_run, config=new_run.get_pipeline_configuration()
            )
        except KeyError as e:
            session.delete(new_run)
            session.commit()
            raise e

        if model_version_id:
            new_run.model_version_id = model_version_id
            session.add(new_run)
            session.commit()

            self.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version_id, pipeline_run=new_run.id
                )
            )
            session.refresh(new_run)

        self._attach_tags_to_resources(
            tags=pipeline_run.tags,
            resources=new_run,
            session=session,
        )

        new_run = self._reload_for_response(session, new_run)

        return new_run.to_model(include_metadata=True, include_resources=True)

    def get_run(
        self,
        run_id: UUID,
        hydrate: bool = True,
        include_full_metadata: bool = False,
        include_python_packages: bool = False,
    ) -> PipelineRunResponse:
        """Gets a pipeline run.

        Args:
            run_id: The ID of the pipeline run to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.
            include_full_metadata: Flag deciding whether to include the
                full metadata in the response.
            include_python_packages: Flag deciding whether to include the
                python packages in the response.

        Returns:
            The pipeline run.
        """
        with Session(self.engine) as session:
            run = self._get_schema_by_id(
                resource_id=run_id,
                schema_class=PipelineRunSchema,
                session=session,
                query_options=PipelineRunSchema.get_query_options(
                    include_metadata=hydrate,
                    include_resources=True,
                    include_full_metadata=include_full_metadata,
                ),
            )
            return run.to_model(
                include_metadata=hydrate,
                include_resources=True,
                include_python_packages=include_python_packages,
                include_full_metadata=include_full_metadata,
            )

    def get_run_status(self, run_id: UUID) -> ExecutionStatus:
        """Gets the status of a pipeline run.

        Args:
            run_id: The ID of the pipeline run to get.

        Returns:
            The status of the pipeline run.
        """
        with Session(self.engine) as session:
            run = self._get_schema_by_id(
                resource_id=run_id,
                schema_class=PipelineRunSchema,
                session=session,
            )
            return ExecutionStatus(run.status)

    def _check_if_run_in_progress(
        self, run_id: UUID
    ) -> Tuple[bool, Optional[datetime]]:
        """Check if a pipeline run is in progress.

        Args:
            run_id: The ID of the pipeline run to check.

        Returns:
            A tuple containing the in_progress flag and the end time
            of the pipeline run.
        """
        with Session(self.engine) as session:
            run = self._get_schema_by_id(
                resource_id=run_id,
                schema_class=PipelineRunSchema,
                session=session,
            )
            return run.in_progress, run.end_time

    def _replace_placeholder_run(
        self,
        pipeline_run: PipelineRunRequest,
        orchestrator_environment: str,
        session: Session,
        payload_ids: Optional[Set[str]],
    ) -> PipelineRunResponse:
        """Replace a placeholder run with the requested pipeline run.

        Args:
            pipeline_run: Pipeline run request.
            orchestrator_environment: The serialized orchestrator environment
                of the run.
            session: SQLAlchemy session.
            payload_ids: The stored payloads of the run, or None while payload
                references are disabled.

        Raises:
            KeyError: If no placeholder run exists.

        Returns:
            The run model.
        """
        run_schema = session.exec(
            select(PipelineRunSchema)
            # The following line locks the row in the DB, so anyone else
            # calling `SELECT ... FOR UPDATE` will wait until the first
            # transaction to do so finishes. After the first transaction
            # finishes, the subsequent queries will not be able to find a
            # placeholder run anymore, as we already updated the
            # status.
            # Note: Due to our unique index on snapshot_id and
            # orchestrator_run_id, this only locks a single row. If you're
            # modifying this WHERE clause, make sure to test/adjust so this
            # does not lock multiple rows or even the complete table.
            .with_for_update()
            .where(PipelineRunSchema.snapshot_id == pipeline_run.snapshot)
            .where(
                or_(
                    PipelineRunSchema.orchestrator_run_id
                    == pipeline_run.orchestrator_run_id,
                    col(PipelineRunSchema.orchestrator_run_id).is_(None),
                )
            )
            .where(
                or_(
                    PipelineRunSchema.status
                    == ExecutionStatus.INITIALIZING.value,
                    PipelineRunSchema.status
                    == ExecutionStatus.PROVISIONING.value,
                )
            )
            # In very rare cases, there can be multiple placeholder runs for
            # the same snapshot. By ordering by the orchestrator_run_id, we
            # make sure that we use the placeholder run with the matching
            # orchestrator_run_id if it exists, before falling back to the
            # placeholder run without any orchestrator_run_id provided.
            # Note: This works because both SQLite and MySQL consider NULLs
            # to be lower than any other value. If we add support for other
            # databases (e.g. PostgreSQL, which considers NULLs to be greater
            # than any other value), we need to potentially adjust this.
            .order_by(desc(PipelineRunSchema.orchestrator_run_id))
        ).first()

        if not run_schema:
            raise KeyError("No placeholder run found.")

        run_schema.update_placeholder(pipeline_run, orchestrator_environment)
        reference_payloads(payload_ids, run_schema)

        session.add(run_schema)
        session.commit()

        self._attach_tags_to_resources(
            tags=pipeline_run.tags,
            resources=run_schema,
            session=session,
        )

        run_schema = self._reload_for_response(session, run_schema)

        return run_schema.to_model(
            include_metadata=True, include_resources=True
        )

    def _get_run_by_orchestrator_run_id(
        self, orchestrator_run_id: str, snapshot_id: UUID, session: Session
    ) -> PipelineRunResponse:
        """Get a pipeline run based on snapshot and orchestrator run ID.

        Args:
            orchestrator_run_id: The orchestrator run ID.
            snapshot_id: The snapshot ID.
            session: SQLAlchemy session.

        Raises:
            KeyError: If no run exists for the snapshot and orchestrator run
                ID.

        Returns:
            The pipeline run.
        """
        run_schema = session.exec(
            select(PipelineRunSchema)
            .where(PipelineRunSchema.snapshot_id == snapshot_id)
            .where(
                PipelineRunSchema.orchestrator_run_id == orchestrator_run_id
            )
            .where(
                and_(
                    PipelineRunSchema.status
                    != ExecutionStatus.INITIALIZING.value,
                    PipelineRunSchema.status
                    != ExecutionStatus.PROVISIONING.value,
                )
            )
            # Every step launch of a run ends here, so the lookup loads what
            # the hydrated response reads instead of reading the run twice.
            # Refreshes rows the session already holds, as
            # `_reload_for_response` does.
            .options(
                *PipelineRunSchema.get_query_options(include_metadata=True)
            )
            .execution_options(populate_existing=True)
        ).first()

        if not run_schema:
            raise KeyError(
                f"Unable to get run for orchestrator run ID "
                f"{orchestrator_run_id} and snapshot ID {snapshot_id}."
            )

        return run_schema.to_model(
            include_metadata=True, include_resources=True
        )

    def get_or_create_run(
        self,
        pipeline_run: PipelineRunRequest,
        pre_creation_hook: Optional[Callable[[], None]] = None,
    ) -> Tuple[PipelineRunResponse, bool]:
        """Gets or creates a pipeline run.

        If a run with the same ID or name already exists, it is returned.
        Otherwise, a new run is created.

        Args:
            pipeline_run: The pipeline run to get or create.
            pre_creation_hook: Optional function to run before creating the
                pipeline run.

        Raises:
            EntityExistsError: If a run with the same name already exists.
            KeyError: If the snapshot of the run was deleted during the
                request.

        Returns:
            The pipeline run, and a boolean indicating whether the run was
            created or not.
        """
        with Session(self.engine) as session:
            if pipeline_run.orchestrator_run_id:
                try:
                    # We first try the most likely case that the run was already
                    # created by a previous step in the same pipeline run.
                    return (
                        self._get_run_by_orchestrator_run_id(
                            orchestrator_run_id=pipeline_run.orchestrator_run_id,
                            snapshot_id=pipeline_run.snapshot,
                            session=session,
                        ),
                        False,
                    )
                except KeyError:
                    pass

            # Before anything is written, so that a caller who may not create
            # the run neither stores payloads nor takes the lock below.
            if pre_creation_hook:
                pre_creation_hook()

            # Checked before storing payloads, so that a request with a
            # missing reference stores none.
            snapshot, root_run_id = self._get_run_references(
                pipeline_run, session=session
            )
            # Ends the read transaction first, see `_store_payloads`.
            session.commit()
            orchestrator_environment = (
                PipelineRunSchema.serialize_orchestrator_environment(
                    pipeline_run
                )
            )
            payload_ids = self._store_new_payloads(
                [PayloadValue(text=orchestrator_environment)]
            )

            # Acquire exclusive lock on the snapshot to prevent deadlocks
            # during insertion
            locked_snapshot_id = session.exec(
                select(PipelineSnapshotSchema.id)
                .with_for_update()
                .where(PipelineSnapshotSchema.id == pipeline_run.snapshot)
            ).first()
            # The snapshot was looked up before the lock, so it may have been
            # deleted since.
            if locked_snapshot_id is None:
                raise KeyError(
                    f"Unable to create pipeline run: snapshot "
                    f"{pipeline_run.snapshot} no longer exists."
                )

            if not pipeline_run.is_placeholder_request:
                # Only run this if the request is not a placeholder run itself,
                # as we don't want to replace a placeholder run with another
                # placeholder run.
                try:
                    return (
                        self._replace_placeholder_run(
                            pipeline_run=pipeline_run,
                            orchestrator_environment=orchestrator_environment,
                            session=session,
                            payload_ids=payload_ids,
                        ),
                        True,
                    )
                except KeyError:
                    # We were not able to find/replace a placeholder run. This could
                    # be due to one of the following three reasons:
                    # (1) There never was a placeholder run for the snapshot. This
                    #     is the case if the user ran the pipeline on a schedule.
                    # (2) There was a placeholder run, but a previous pipeline run
                    #     already used it. This is the case if users rerun a
                    #     pipeline run e.g. from the orchestrator UI, as they will
                    #     use the same snapshot_id with a new orchestrator_run_id.
                    # (3) A step of the same pipeline run already replaced the
                    #     placeholder run.
                    pass

            try:
                # We now try to create a new run. The following will happen in
                # the three cases described above:
                # (1) The behavior depends on whether we're the first step of
                #     the pipeline run that's trying to create the run. If yes,
                #     the `self._create_run(...)` call will succeed. If no, a
                #     run with the same snapshot_id and orchestrator_run_id
                #     already exists and the `self._create_run(...)` call will
                #     fail due to the unique constraint on those columns.
                # (2) Same as (1).
                # (3) A step of the same pipeline run replaced the placeholder
                #     run, which now contains the snapshot_id and
                #     orchestrator_run_id of the run that we're trying to
                #     create.
                #     -> The `self._create_run(...)` call will fail due to the
                #     unique constraint on those columns.
                return (
                    self._create_run(
                        pipeline_run,
                        snapshot=snapshot,
                        root_run_id=root_run_id,
                        orchestrator_environment=orchestrator_environment,
                        session=session,
                        payload_ids=payload_ids,
                    ),
                    True,
                )
            except EntityExistsError as create_error:
                if not pipeline_run.orchestrator_run_id:
                    # No orchestrator_run_id means this is likely a name conflict.
                    # Provide a user-friendly error message for duplicate run names.
                    improved_message = (
                        self._get_duplicate_run_name_error_message(
                            pipeline_run.name
                        )
                    )
                    raise EntityExistsError(improved_message) from create_error
                # Creating the run failed because
                # - a run with the same snapshot_id and orchestrator_run_id
                #   exists. We now fetch and return that run.
                # - a run with the same name already exists. This could be
                #   either a different run (in which case we want to fail) or a
                #   run created by a step of the same pipeline run (in which
                #   case we want to return it).
                try:
                    return (
                        self._get_run_by_orchestrator_run_id(
                            orchestrator_run_id=pipeline_run.orchestrator_run_id,
                            snapshot_id=pipeline_run.snapshot,
                            session=session,
                        ),
                        False,
                    )
                except KeyError:
                    # We should only get here if the run creation failed because
                    # of a name conflict. Provide a user-friendly error message
                    # for duplicate run names.
                    improved_message = (
                        self._get_duplicate_run_name_error_message(
                            pipeline_run.name
                        )
                    )
                    raise EntityExistsError(improved_message) from create_error

    def list_runs(
        self,
        runs_filter_model: PipelineRunFilter,
        hydrate: bool = False,
        include_full_metadata: bool = False,
    ) -> Page[PipelineRunResponse]:
        """List all pipeline runs matching the given filter criteria.

        Args:
            runs_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.
            include_full_metadata: If True, include metadata of all steps in
                the response.

        Returns:
            A list of all pipeline runs matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=runs_filter_model,
                session=session,
            )
            query = select(PipelineRunSchema)

            return self.filter_and_paginate(
                session=session,
                query=query,
                table=PipelineRunSchema,
                filter_model=runs_filter_model,
                hydrate=hydrate,
                custom_schema_to_model_conversion=lambda schema: (
                    schema.to_model(
                        include_metadata=hydrate,
                        include_resources=True,
                        include_full_metadata=include_full_metadata,
                    )
                ),
                apply_query_options_from_schema=True,
                query_options_kwargs={
                    "include_full_metadata": include_full_metadata
                },
            )

    def update_run(
        self, run_id: UUID, run_update: PipelineRunUpdate
    ) -> PipelineRunResponse:
        """Updates a pipeline run.

        Args:
            run_id: The ID of the pipeline run to update.
            run_update: The update to be applied to the pipeline run.

        Returns:
            The updated pipeline run.

        Raises:
            IllegalOperationError: If the orchestrator run id is being updated
                on a non-placeholder run or if the orchestrator run id is
                already set and is different from the new orchestrator run id.
        """
        with Session(self.engine) as session:
            # Check if pipeline run with the given ID exists
            existing_run = self._get_schema_by_id(
                resource_id=run_id,
                schema_class=PipelineRunSchema,
                session=session,
            )

            if run_update.status is not None:
                self._update_pipeline_run_status(
                    pipeline_run_id=run_id,
                    session=session,
                    requested_status=run_update.status,
                    status_reason=run_update.status_reason,
                )

            if run_update.orchestrator_run_id:
                if not existing_run.is_placeholder_run():
                    raise IllegalOperationError(
                        "Cannot update the orchestrator run id of a pipeline "
                        "run that is not a placeholder run."
                    )

                if (
                    existing_run.orchestrator_run_id
                    and existing_run.orchestrator_run_id
                    != run_update.orchestrator_run_id
                ):
                    raise IllegalOperationError(
                        "Pipeline run already has a different orchestrator run "
                        f"id. Existing: {existing_run.orchestrator_run_id}, "
                        f"New: {run_update.orchestrator_run_id}"
                    )

            if run_update.outputs is not None:
                # Validate that every referenced artifact version exists and
                # belongs to the same project as the run before mutating
                # `pipeline_run_output`. This prevents cross-project info
                # disclosure via run outputs (a caller with UPDATE on the run
                # could otherwise pin arbitrary artifact IDs by guessing
                # them).
                for artifact_id in set(run_update.outputs.values()):
                    self._get_reference_schema_by_id(
                        resource=existing_run,
                        reference_schema=ArtifactVersionSchema,
                        reference_id=artifact_id,
                        session=session,
                        reference_type="output artifact version",
                    )

            existing_run.update(run_update=run_update)
            session.add(existing_run)
            if run_update.outputs is not None:
                session.execute(
                    delete(PipelineRunOutputSchema).where(
                        col(PipelineRunOutputSchema.pipeline_run_id) == run_id
                    )
                )
                for index, (name, artifact_id) in enumerate(
                    run_update.outputs.items()
                ):
                    session.add(
                        PipelineRunOutputSchema(
                            pipeline_run_id=run_id,
                            name=name,
                            output_index=index,
                            artifact_id=artifact_id,
                        )
                    )
            session.commit()
            session.refresh(existing_run)

            if run_update.add_logs:
                for log_request in run_update.add_logs:
                    self._create_logs(
                        logs=LogsRequest(
                            id=log_request.id,
                            uri=log_request.uri,
                            # If we are sending a pipeline run request with a logs request
                            # object, we need to tie it to the same user and project.
                            project=existing_run.project_id,
                            user=existing_run.user_id,
                            # TODO: Remove fallback when not supporting
                            # clients <0.84.0 anymore
                            source=log_request.source or "orchestrator",
                            pipeline_run_id=existing_run.id,
                            artifact_store_id=log_request.artifact_store_id,
                            log_store_id=log_request.log_store_id,
                        ),
                        session=session,
                        verify=False,
                    )

            self._attach_tags_to_resources(
                tags=run_update.add_tags,
                resources=existing_run,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=run_update.remove_tags,
                resources=existing_run,
                session=session,
            )

            existing_run = self._reload_for_response(session, existing_run)

            return existing_run.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_run(self, run_id: UUID) -> None:
        """Deletes a pipeline run.

        Args:
            run_id: The ID of the pipeline run to delete.
        """
        with Session(self.engine) as session:
            # Check if pipeline run with the given ID exists
            existing_run = self._get_schema_by_id(
                resource_id=run_id,
                schema_class=PipelineRunSchema,
                session=session,
            )

            # Delete the pipeline run
            session.delete(existing_run)
            session.commit()

    def count_runs(self, filter_model: PipelineRunFilter) -> int:
        """Count all pipeline runs.

        Args:
            filter_model: The filter model to filter the runs.

        Returns:
            The number of pipeline runs.
        """
        return self._count_entity(
            schema=PipelineRunSchema, filter_model=filter_model
        )

    def get_run_statistics(
        self, request: RunStatisticsRequest
    ) -> RunStatisticsResponse:
        """Compute grouped statistics over pipeline runs.

        Args:
            request: Statistics request.

        Returns:
            Grouped statistics.
        """
        from zenml.zen_stores.sql_run_statistics import (
            compute_run_statistics,
        )

        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=request.filter,
                session=session,
            )
            return compute_run_statistics(
                session=session, request=request, driver=self.config.driver
            )

    def disable_run_heartbeat(self, run_id: UUID) -> None:
        """Disables heartbeat for pipeline and all its running steps.

        Args:
            run_id: The id of the pipeline run.
        """
        with Session(self.engine) as session:
            existing_run = self._get_schema_by_id(
                resource_id=run_id,
                schema_class=PipelineRunSchema,
                session=session,
            )

            existing_run.enable_heartbeat = False
            session.commit()

            # set heartbeat threshold to null for all created steps

            stmt = (
                update(StepRunSchema)
                .where(col(StepRunSchema.pipeline_run_id) == run_id)
                .values(heartbeat_threshold=None)
            )

            session.execute(stmt)
            session.commit()

    # ---------------------------- Wait conditions ----------------------------

    def create_run_wait_condition(
        self, run_wait_condition: RunWaitConditionRequest
    ) -> RunWaitConditionResponse:
        """Create a run wait condition.

        Args:
            run_wait_condition: Wait condition creation payload.

        Raises:
            IllegalOperationError: If the parent run is not dynamic.
            EntityExistsError: If a non-idempotent duplicate name exists.

        Returns:
            The created or idempotently reused wait condition.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=run_wait_condition,
                session=session,
            )
            session.exec(
                select(PipelineRunSchema.id)
                .with_for_update()
                .where(PipelineRunSchema.id == run_wait_condition.run)
            ).one()
            run_schema = self._get_reference_schema_by_id(
                resource=run_wait_condition,
                reference_schema=PipelineRunSchema,
                reference_id=run_wait_condition.run,
                session=session,
            )
            if not run_schema.snapshot or not run_schema.snapshot.is_dynamic:
                raise IllegalOperationError(
                    "Wait conditions are only supported for dynamic pipelines."
                )

            existing_schema = session.exec(
                select(RunWaitConditionSchema).where(
                    col(RunWaitConditionSchema.run_id)
                    == run_wait_condition.run,
                    col(RunWaitConditionSchema.name)
                    == run_wait_condition.name,
                )
            ).one_or_none()
            if existing_schema is not None:
                if not self._is_idempotent_wait_condition_create(
                    existing_schema=existing_schema,
                    request=run_wait_condition,
                ):
                    raise EntityExistsError(
                        "A run wait condition with this name already exists "
                        "for the run, but with different configuration."
                    )

                return existing_schema.to_model(
                    include_metadata=True,
                    include_resources=True,
                )

            existing_pending_schema = self._get_pending_wait_condition_schema(
                run_id=run_wait_condition.run,
                session=session,
            )
            if existing_pending_schema is not None:
                raise IllegalOperationError(
                    "Only one pending wait condition is allowed per run. "
                    "Resolve the existing pending wait condition before "
                    "creating a new one."
                )

            schema = RunWaitConditionSchema.from_request(run_wait_condition)
            session.add(schema)
            session.commit()
            session.refresh(schema)

            if run_wait_condition.metadata:
                values: Dict[str, "MetadataType"] = {}
                types: Dict[str, "MetadataTypeEnum"] = {}
                for key, value in run_wait_condition.metadata.items():
                    if len(json.dumps(value)) > TEXT_FIELD_MAX_LENGTH:
                        logger.warning(
                            f"Metadata value for key '{key}' is too large to be "
                            "stored in the database. Skipping."
                        )
                        continue
                    try:
                        metadata_type = get_metadata_type(value)
                    except ValueError as e:
                        logger.warning(
                            f"Metadata value for key '{key}' is not of a "
                            f"supported type. Skipping. Full error: {e}"
                        )
                        continue
                    values[key] = value
                    types[key] = metadata_type
                self.create_run_metadata(
                    RunMetadataRequest(
                        project=run_wait_condition.project,
                        resources=[
                            RunMetadataResource(
                                id=schema.id,
                                type=MetadataResourceTypes.WAIT_CONDITION,
                            )
                        ],
                        values=values,
                        types=types,
                    )
                )

                session.refresh(schema)

            return schema.to_model(
                include_metadata=True,
                include_resources=True,
            )

    def get_run_wait_condition(
        self, run_wait_condition_id: UUID, hydrate: bool = True
    ) -> RunWaitConditionResponse:
        """Get a run wait condition.

        Args:
            run_wait_condition_id: Wait condition ID.
            hydrate: Whether metadata/resources should be hydrated.

        Returns:
            The requested wait condition.
        """
        with Session(self.engine) as session:
            schema = self._get_schema_by_id(
                resource_id=run_wait_condition_id,
                schema_class=RunWaitConditionSchema,
                session=session,
                query_options=RunWaitConditionSchema.get_query_options(
                    include_metadata=hydrate,
                    include_resources=True,
                ),
            )
            return schema.to_model(
                include_metadata=hydrate,
                include_resources=True,
            )

    def list_run_wait_conditions(
        self,
        run_wait_condition_filter_model: RunWaitConditionFilter,
        hydrate: bool = False,
    ) -> Page[RunWaitConditionResponse]:
        """List run wait conditions.

        Args:
            run_wait_condition_filter_model: Wait condition filter model.
            hydrate: Whether metadata/resources should be hydrated.

        Returns:
            A page of wait conditions.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=run_wait_condition_filter_model,
                session=session,
            )
            query = select(RunWaitConditionSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=RunWaitConditionSchema,
                filter_model=run_wait_condition_filter_model,
                hydrate=hydrate,
            )

    def resolve_run_wait_condition(
        self,
        run_wait_condition_id: UUID,
        resolve_request: RunWaitConditionResolveRequest,
    ) -> RunWaitConditionResponse:
        """Resolve a run wait condition.

        Args:
            run_wait_condition_id: Wait condition ID.
            resolve_request: Resolution payload.

        Raises:
            KeyError: If the wait condition is not found.
            IllegalOperationError: If the wait condition has already been
                resolved.

        Returns:
            The resolved wait condition.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=resolve_request, session=session
            )
            now = utc_now()
            schema = session.exec(
                select(RunWaitConditionSchema)
                .with_for_update()
                .where(RunWaitConditionSchema.id == run_wait_condition_id)
            ).one_or_none()
            if schema is None:
                raise KeyError(
                    f"Run wait condition with ID `{run_wait_condition_id}` not found."
                )
            active_lease_exists = bool(
                schema.poller_lease_expires_at
                and schema.poller_lease_expires_at > now
            )
            if schema.status != RunWaitConditionStatus.PENDING.value:
                raise IllegalOperationError(
                    "Wait condition has already been resolved."
                )

            validated_result = self._validate_wait_condition_result(
                wait_condition=schema,
                resolution=resolve_request.resolution,
                result=resolve_request.result,
            )

            schema.status = RunWaitConditionStatus.RESOLVED.value
            schema.resolution = resolve_request.resolution.value
            schema.result_json = (
                json.dumps(validated_result)
                if validated_result is not None
                else None
            )
            schema.resolved_at = now
            schema.resolved_by_user_id = resolve_request.user
            schema.updated = now
            session.add(schema)
            # Commit the update and release the lock. If a lease update happens
            # now, they already get the updated schema with resolved status.
            session.commit()
            updated_schema = self._get_schema_by_id(
                resource_id=run_wait_condition_id,
                schema_class=RunWaitConditionSchema,
                session=session,
                query_options=RunWaitConditionSchema.get_query_options(
                    include_metadata=True, include_resources=True
                ),
            )
            resolved_model = updated_schema.to_model(
                include_metadata=True,
                include_resources=True,
            )
            root_run_id = (
                updated_schema.run.root_run_id or updated_schema.run_id
            )

        if resolved_model.resolution == RunWaitConditionResolution.CONTINUE:
            # There is a possibility that the instance holding the lease
            # crashes before it can release the lease, in which case the
            # run will be stuck in a paused state. Some reconciliation loop
            # that tries to resume paused runs without pending wait
            # conditions would solve this, but we don't implement this for
            # now.
            if not active_lease_exists:
                self._attempt_resume_run_from_server(run_id=root_run_id)
        elif resolved_model.resolution == RunWaitConditionResolution.ABORT:
            with Session(self.engine) as session:
                self._update_pipeline_run_status(
                    pipeline_run_id=resolved_model.run.id,
                    session=session,
                    requested_status=ExecutionStatus.STOPPED,
                    status_reason="Wait condition was aborted.",
                )

        return resolved_model

    def update_run_wait_condition_lease(
        self,
        run_wait_condition_id: UUID,
        lease_update: RunWaitConditionLeaseUpdate,
    ) -> RunWaitConditionStatus:
        """Update a run wait condition polling lease.

        Args:
            run_wait_condition_id: Wait condition ID.
            lease_update: Lease refresh payload.

        Raises:
            KeyError: If the wait condition is not found.

        Returns:
            The current wait condition status.
        """
        with Session(self.engine) as session:
            schema = session.exec(
                select(RunWaitConditionSchema)
                .with_for_update()
                .where(RunWaitConditionSchema.id == run_wait_condition_id)
            ).one_or_none()
            if schema is None:
                raise KeyError(
                    f"Run wait condition with ID `{run_wait_condition_id}` not found."
                )

            now = utc_now()
            schema.last_polled_at = now
            schema.updated = now

            current_status = RunWaitConditionStatus(schema.status)

            # We don't verify leases instances here yet, but could be added in
            # the future.
            if lease_update.mode == RunWaitConditionLeaseMode.REFRESH:
                if current_status != RunWaitConditionStatus.PENDING:
                    return current_status

                schema.poller_instance_id = lease_update.poller_instance_id
                schema.poller_lease_expires_at = (
                    lease_update.poller_lease_expires_at
                )
            else:  # FINALIZE/ABANDON
                schema.poller_instance_id = None
                schema.poller_lease_expires_at = now

                if current_status == RunWaitConditionStatus.PENDING:
                    self._update_pipeline_run_status_no_commit(
                        pipeline_run_id=schema.run_id,
                        session=session,
                        requested_status=ExecutionStatus.PAUSED,
                        status_reason="Waiting for input.",
                    )

            session.add(schema)
            session.commit()

            resolution = schema.resolution
            run_id = schema.run_id
            root_run_id = schema.run.root_run_id or run_id

        if (
            lease_update.mode == RunWaitConditionLeaseMode.ABANDON
            and resolution == RunWaitConditionResolution.CONTINUE.value
        ):
            # The poller abandons the lease, and won't continue the run
            # even if the condition has been resolved. So we try to resume
            # the run from the server.

            # First, move the run to paused so resuming works
            # (running -> resuming status transition is not allowed)
            with Session(self.engine) as session:
                self._update_pipeline_run_status_no_commit(
                    pipeline_run_id=run_id,
                    session=session,
                    requested_status=ExecutionStatus.PAUSED,
                )
                session.commit()
            # Then, attempt to resume the run from the server.
            # TODO: There is a race condition because the runner will
            # publish a failed run status at some point.

            self._attempt_resume_run_from_server(run_id=root_run_id)

        return current_status

    def _attempt_resume_run_from_server(
        self,
        run_id: UUID,
    ) -> None:
        """Attempt to resume a run from the server.

        Args:
            run_id: Pipeline run ID.

        Raises:
            IllegalOperationError: If not running in a server.
        """
        try:
            if not handle_bool_env_var(ENV_ZENML_SERVER):
                raise IllegalOperationError(
                    "Resuming runs is only possible when running in a server"
                )
            with Session(self.engine) as session:
                self._update_pipeline_run_status_no_commit(
                    pipeline_run_id=run_id,
                    session=session,
                    requested_status=ExecutionStatus.RESUMING,
                    status_reason="Automatically resuming run from server.",
                )
                session.commit()

            from zenml.zen_server.pipeline_execution.utils import resume_run

            run = self.get_run(run_id)

            future = resume_run(run=run)

            def _reset_status_if_failed(future: "Future[None]") -> None:
                if future.exception() is None and not future.cancelled():
                    return

                with Session(self.engine) as session:
                    self._update_pipeline_run_status_no_commit(
                        run_id,
                        session=session,
                        requested_status=ExecutionStatus.PAUSED,
                        status_reason="Waiting for manual resume.",
                    )
                    session.commit()

            future.add_done_callback(_reset_status_if_failed)

        except Exception:
            with Session(self.engine) as session:
                self._update_pipeline_run_status_no_commit(
                    pipeline_run_id=run_id,
                    session=session,
                    requested_status=ExecutionStatus.PAUSED,
                    status_reason="Waiting for manual resume.",
                )
                session.commit()

    @staticmethod
    def _get_pending_wait_condition_schema(
        run_id: UUID,
        session: Session,
    ) -> Optional["RunWaitConditionSchema"]:
        """Get the pending wait condition for a run, if one exists.

        Args:
            run_id: Pipeline run ID.
            session: Database session.

        Returns:
            The pending wait condition schema for the run, if one exists.
        """
        return session.exec(
            select(RunWaitConditionSchema).where(
                col(RunWaitConditionSchema.run_id) == run_id,
                col(RunWaitConditionSchema.status)
                == RunWaitConditionStatus.PENDING.value,
            )
        ).one_or_none()

    @staticmethod
    def _is_idempotent_wait_condition_create(
        existing_schema: "RunWaitConditionSchema",
        request: RunWaitConditionRequest,
    ) -> bool:
        """Check whether a duplicate wait-condition create is idempotent.

        Args:
            existing_schema: Existing wait condition schema row.
            request: Incoming wait condition create request.

        Returns:
            Whether the request exactly matches the existing condition.
        """
        return (
            existing_schema.type == request.type.value
            and existing_schema.question == request.question
            and (
                json.loads(existing_schema.data_schema_json)
                if existing_schema.data_schema_json
                else None
            )
            == request.data_schema
        )

    @staticmethod
    def _validate_wait_condition_result(
        wait_condition: "RunWaitConditionSchema",
        resolution: RunWaitConditionResolution,
        result: Optional[Any],
    ) -> Optional[Any]:
        """Validate wait-condition result against optional expected schema.

        Args:
            wait_condition: Wait condition schema.
            resolution: Resolution semantic for resolved conditions.
            result: Optional result payload supplied during resolution.

        Raises:
            IllegalOperationError: If a result is supplied for a wait
                condition without a schema.

        Returns:
            Validated result payload.
        """
        if resolution != RunWaitConditionResolution.CONTINUE:
            return None

        if not wait_condition.data_schema_json:
            if result is not None:
                raise IllegalOperationError(
                    "Wait conditions without a schema do not accept a result."
                )
            return None

        schema = json.loads(wait_condition.data_schema_json)
        return yaml_utils.validate_json_schema_value(
            value=result,
            schema=schema,
            fail_if_library_missing=False,
        )

    # ----------------------------- Run Metadata -----------------------------

    def create_run_metadata(self, run_metadata: RunMetadataRequest) -> None:
        """Creates run metadata.

        Args:
            run_metadata: The run metadata to create.

        Returns:
            The created run metadata.

        Raises:
            RuntimeError: If the resource type is not supported.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=run_metadata, session=session
            )

            self._get_reference_schema_by_id(
                resource=run_metadata,
                reference_schema=StackComponentSchema,
                reference_id=run_metadata.stack_component_id,
                session=session,
            )

            for resource in run_metadata.resources:
                reference_schema: Type[BaseSchema]
                if resource.type == MetadataResourceTypes.PIPELINE_RUN:
                    reference_schema = PipelineRunSchema
                elif resource.type == MetadataResourceTypes.STEP_RUN:
                    reference_schema = StepRunSchema
                elif resource.type == MetadataResourceTypes.ARTIFACT_VERSION:
                    reference_schema = ArtifactVersionSchema
                elif resource.type == MetadataResourceTypes.MODEL_VERSION:
                    reference_schema = ModelVersionSchema
                elif resource.type == MetadataResourceTypes.SCHEDULE:
                    reference_schema = ScheduleSchema
                elif resource.type == MetadataResourceTypes.WAIT_CONDITION:
                    reference_schema = RunWaitConditionSchema
                else:
                    raise RuntimeError(
                        f"Unknown resource type: {resource.type}"
                    )

                self._get_reference_schema_by_id(
                    resource=run_metadata,
                    reference_schema=reference_schema,
                    reference_id=resource.id,
                    session=session,
                )

            if run_metadata.resources:
                from zenml.utils.json_utils import pydantic_encoder

                for key, value in run_metadata.values.items():
                    type_ = run_metadata.types[key]

                    run_metadata_schema = RunMetadataSchema(
                        project_id=run_metadata.project,
                        user_id=run_metadata.user,
                        stack_component_id=run_metadata.stack_component_id,
                        key=key,
                        value=json.dumps(value, default=pydantic_encoder),
                        type=type_,
                        publisher_step_id=run_metadata.publisher_step_id,
                    )

                    session.add(run_metadata_schema)
                    session.commit()

                    for resource in run_metadata.resources:
                        rm_resource_link = RunMetadataResourceSchema(
                            resource_id=resource.id,
                            resource_type=resource.type.value,
                            run_metadata_id=run_metadata_schema.id,
                        )
                        session.add(rm_resource_link)
                        session.commit()
        return None

    # -------------------- Webhooks ---------------------

    def _create_webhook_secret(self, secret: str, session: Session) -> UUID:
        """Create an internal secret containing a webhook signing secret.

        Args:
            secret: The signing secret value.
            session: The active database session.

        Returns:
            The internal secret ID.
        """
        return self._create_secret_schema(
            SecretRequest(
                user=self._get_active_user(session=session).id,
                name=f"webhook-{uuid.uuid4().hex}",
                private=False,
                values={_WEBHOOK_SECRET_VALUE_KEY: secret},
            ),
            session=session,
            internal=True,
        ).id

    def create_webhook(self, webhook: WebhookRequest) -> WebhookCreateResponse:
        """Create a webhook and its internal signing secret.

        Args:
            webhook: The webhook creation request.

        Returns:
            The created webhook and any generated signing secret.
        """  # noqa: DOC501, DOC503
        generated_secret = webhook.secret is None
        if webhook.secret is None:
            secret = secrets.token_urlsafe(32)
        else:
            secret = webhook.secret.get_secret_value()
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=webhook, session=session)
            self._verify_name_uniqueness(
                resource=webhook,
                schema=WebhookSchema,
                session=session,
            )
            secret_id = self._create_webhook_secret(
                secret=secret,
                session=session,
            )
            try:
                schema = WebhookSchema.from_request(
                    request=webhook, secret_id=secret_id
                )
                stats_schema = WebhookStatsSchema(webhook_id=schema.id)
                session.add(schema)
                session.add(stats_schema)
                session.commit()
            except Exception:
                session.rollback()
                self._delete_secret_schema(
                    secret_id=secret_id, session=session
                )
                raise
            return WebhookCreateResponse(
                **schema.to_model(
                    include_metadata=True, include_resources=True
                ).model_dump(),
                secret=(
                    PlainSerializedSecretStr(secret)
                    if generated_secret
                    else None
                ),
            )

    def get_webhook(
        self, webhook_id: UUID, hydrate: bool = True
    ) -> WebhookResponse:
        """Get a webhook.

        Args:
            webhook_id: The webhook ID.
            hydrate: Whether to include intake statistics.

        Returns:
            The webhook.
        """
        with Session(self.engine) as session:
            query_options = WebhookSchema.get_query_options(
                include_metadata=hydrate, include_resources=True
            )
            schema = self._get_schema_by_id(
                resource_id=webhook_id,
                schema_class=WebhookSchema,
                session=session,
                query_options=query_options,
            )
            return schema.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_webhooks(
        self,
        filter_model: WebhookFilter,
        hydrate: bool = False,
    ) -> Page[WebhookResponse]:
        """List webhooks in the active project.

        Args:
            filter_model: The webhook filters.
            hydrate: Whether to include intake statistics.

        Returns:
            A page of webhooks.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=filter_model, session=session
            )
            return self.filter_and_paginate(
                session=session,
                query=select(WebhookSchema),
                table=WebhookSchema,
                filter_model=filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    def update_webhook(
        self,
        webhook_id: UUID,
        update: WebhookUpdate,
    ) -> WebhookResponse:
        """Update a webhook.

        Args:
            webhook_id: The webhook ID.
            update: The webhook update.

        Returns:
            The updated webhook.
        """
        with Session(self.engine) as session:
            schema = self._get_schema_by_id(
                resource_id=webhook_id,
                schema_class=WebhookSchema,
                session=session,
            )
            self._verify_name_uniqueness(
                resource=update, schema=schema, session=session
            )
            schema.update(update)
            session.add(schema)
            session.commit()
            return schema.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_webhook(self, webhook_id: UUID) -> None:
        """Delete a webhook after clearing references from archived triggers.

        Args:
            webhook_id: The webhook ID.

        Raises:
            IllegalOperationError: If a live trigger references the webhook.
        """
        with Session(self.engine) as session:
            schema = self._get_schema_by_id(
                resource_id=webhook_id,
                schema_class=WebhookSchema,
                session=session,
            )
            secret_id = schema.secret_id
            live_trigger_id = session.exec(
                select(TriggerSchema.id)
                .where(col(TriggerSchema.webhook_id) == webhook_id)
                .where(col(TriggerSchema.is_archived).is_(False))
                .limit(1)
            ).first()
            if live_trigger_id is not None:
                raise IllegalOperationError(
                    "The webhook can not be deleted while non-archived "
                    "triggers reference it."
                )
            session.exec(
                update(TriggerSchema)
                .where(col(TriggerSchema.webhook_id) == webhook_id)
                .values(
                    webhook_id=None,
                    updated=utc_now(),
                )
            )
            session.delete(schema)
            session.commit()
            self._delete_secret_schema(secret_id=secret_id, session=session)

    def rotate_webhook_secret(
        self,
        webhook_id: UUID,
        request: WebhookRotateSecretRequest,
    ) -> WebhookSecretResponse:
        """Replace the active webhook signing secret.

        Args:
            webhook_id: The webhook ID.
            request: The secret rotation request.

        Returns:
            The newly active signing secret.
        """
        with Session(self.engine) as session:
            schema = self._get_schema_by_id(
                resource_id=webhook_id,
                schema_class=WebhookSchema,
                session=session,
            )
            secret = (
                request.secret.get_secret_value()
                if request.secret is not None
                else secrets.token_urlsafe(32)
            )
            self._update_secret_values(
                secret_id=schema.secret_id,
                values={_WEBHOOK_SECRET_VALUE_KEY: secret},
                overwrite=True,
            )
            schema.updated = utc_now()
            session.add(schema)
            session.commit()
        return WebhookSecretResponse(secret=PlainSerializedSecretStr(secret))

    def get_webhook_intake_config(
        self,
        webhook_id: UUID,
        expected_webhook_type: str,
    ) -> WebhookIntakeConfig:
        """Get the internal configuration required for webhook intake.

        Args:
            webhook_id: The webhook ID.
            expected_webhook_type: The provider type encoded in the endpoint.

        Returns:
            The provider type, active state, project ID, and signing secret.

        Raises:
            KeyError: If the webhook does not exist or its provider type does
                not match the endpoint.
        """
        with Session(self.engine) as session:
            config = session.exec(
                select(
                    WebhookSchema.webhook_type,
                    WebhookSchema.active,
                    WebhookSchema.secret_id,
                    WebhookSchema.project_id,
                ).where(col(WebhookSchema.id) == webhook_id)
            ).first()
        if config is None:
            raise KeyError(f"Webhook {webhook_id} not found.")
        webhook_type, active, secret_id, project_id = config
        if webhook_type != expected_webhook_type:
            raise KeyError(f"Webhook {webhook_id} not found.")
        secret = self._get_secret_values(secret_id)[_WEBHOOK_SECRET_VALUE_KEY]
        return WebhookIntakeConfig(
            webhook_type=webhook_type,
            active=active,
            project_id=project_id,
            secret=secret,
        )

    def record_webhook_event(
        self, webhook_id: UUID, update: WebhookEventStatsUpdate
    ) -> None:
        """Record a webhook intake outcome.

        Args:
            webhook_id: The webhook ID.
            update: The terminal intake outcome.

        Raises:
            KeyError: If the webhook no longer exists.
        """
        now = utc_now()
        values: Dict[str, Any] = {
            "received_count": (WebhookStatsSchema.received_count + 1),
            "last_received_at": now,
        }
        if update.accepted:
            values["accepted_count"] = WebhookStatsSchema.accepted_count + 1
            values["last_accepted_at"] = now
        elif update.auth_failed:
            values["auth_failed_count"] = (
                WebhookStatsSchema.auth_failed_count + 1
            )
        elif update.invalid_payload:
            values["invalid_payload_count"] = (
                WebhookStatsSchema.invalid_payload_count + 1
            )
        if update.error_summary is not None:
            values["last_error_at"] = now
            values["last_error_summary"] = update.error_summary

        with Session(self.engine) as session:
            result = session.exec(
                sqlalchemy.update(WebhookStatsSchema)
                .where(col(WebhookStatsSchema.webhook_id) == webhook_id)
                .values(**values)
            )
            if result.rowcount == 0:
                raise KeyError(f"Webhook {webhook_id} not found.")
            session.commit()

    def store_raw_webhook_event(
        self,
        webhook_id: UUID,
        delivery_id: str,
        body: Dict[str, Any],
    ) -> None:
        """Idempotently retain the raw body for a consumed webhook event.

        The first writer wins when concurrent consumers try to retain the same
        delivery.

        Args:
            webhook_id: The webhook ID.
            delivery_id: The provider or ZenML delivery ID.
            body: The parsed top-level JSON request body.

        Raises:
            IntegrityError: If persistence fails for a reason other than an
                existing delivery.
        """
        payload = gzip.compress(
            json.dumps({"body": body}, separators=(",", ":")).encode("utf-8")
        )
        schema = WebhookEventPayloadSchema(
            webhook_id=webhook_id,
            delivery_id=delivery_id,
            payload=payload,
        )
        with Session(self.engine) as session:
            session.add(schema)
            try:
                session.commit()
            except IntegrityError as error:
                session.rollback()
                existing = session.exec(
                    select(WebhookEventPayloadSchema).where(
                        col(WebhookEventPayloadSchema.webhook_id)
                        == webhook_id,
                        col(WebhookEventPayloadSchema.delivery_id)
                        == delivery_id,
                    )
                ).first()
                if existing is None:
                    raise error

    def get_raw_webhook_event(
        self,
        webhook_id: UUID,
        delivery_id: str,
    ) -> Dict[str, Any]:
        """Get a retained raw webhook event payload.

        Args:
            webhook_id: The webhook ID.
            delivery_id: The provider or ZenML delivery ID.

        Returns:
            The extensible raw webhook event payload.

        Raises:
            KeyError: If no payload exists.
            ValueError: If the stored payload is invalid.
        """
        with Session(self.engine) as session:
            schema = session.exec(
                select(WebhookEventPayloadSchema).where(
                    col(WebhookEventPayloadSchema.webhook_id) == webhook_id,
                    col(WebhookEventPayloadSchema.delivery_id) == delivery_id,
                )
            ).first()
        if schema is None:
            raise KeyError(
                f"Raw webhook event {webhook_id}/{delivery_id} not found."
            )
        payload = json.loads(gzip.decompress(schema.payload).decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(
            payload.get("body"), dict
        ):
            raise ValueError("Invalid stored raw webhook event payload.")
        return payload

    # -------------------- Triggers ---------------------

    def _verify_webhook_trigger_association(
        self,
        *,
        webhook_id: UUID,
        project_id: UUID,
        session: Session,
    ) -> None:
        """Verify that a webhook belongs to the trigger project.

        Args:
            webhook_id: The webhook to associate.
            project_id: The trigger project.
            session: The active database session.

        Raises:
            KeyError: If the webhook does not belong to the trigger project.
        """
        webhook = self._get_schema_by_id(
            resource_id=webhook_id,
            schema_class=WebhookSchema,
            session=session,
        )
        if webhook.project_id != project_id:
            raise KeyError(f"Webhook {webhook_id} not found.")

    @track_decorator(AnalyticsEvent.CREATED_TRIGGER)
    def create_trigger(
        self, trigger: TriggerRequest
    ) -> TRIGGER_RETURN_TYPE_UNION:
        """Creates a new trigger.

        Args:
            trigger: The trigger to create.

        Returns:
            The created trigger.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=trigger, session=session)
            if isinstance(trigger, WebhookTriggerRequest):
                self._verify_webhook_trigger_association(
                    webhook_id=trigger.webhook_id,
                    project_id=trigger.project,
                    session=session,
                )
            self._verify_name_uniqueness(
                resource=trigger,
                schema=TriggerSchema,
                session=session,
            )
            new_trigger = TriggerSchema.from_request(trigger_request=trigger)
            session.add(new_trigger)
            session.commit()
            return new_trigger.to_model(
                include_metadata=True, include_resources=True
            )

    def get_trigger(
        self, trigger_id: UUID, hydrate: bool = True
    ) -> TRIGGER_RETURN_TYPE_UNION:
        """Retrieves a trigger.

        Args:
            trigger_id: The ID of the trigger.
            hydrate: Flag deciding whether to hydrate the output model(s)

        Returns:
            The trigger.
        """
        with Session(self.engine) as session:
            # Check if trigger with the given ID exists
            trigger = self._get_schema_by_id(
                resource_id=trigger_id,
                schema_class=TriggerSchema,
                session=session,
                query_options=TriggerSchema.get_query_options(
                    include_metadata=hydrate, include_resources=True
                ),
            )
            return trigger.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_triggers_unscoped(
        self,
        triggers_filter_model: "UnScopedTriggerFilter",
        hydrate: bool = False,
    ) -> Page[TRIGGER_RETURN_TYPE_UNION]:
        """List triggers across projects.

        Args:
            triggers_filter_model: An unscoped trigger filter instance.
            hydrate: Flag deciding whether to hydrate the output model(s)

        Returns:
            A list of triggers matching the filter criteria.
        """
        with Session(self.engine) as session:
            query = select(TriggerSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=TriggerSchema,
                filter_model=triggers_filter_model,
                hydrate=hydrate,
            )

    def list_triggers(
        self,
        triggers_filter_model: TriggerFilter,
        hydrate: bool = False,
    ) -> Page[TRIGGER_RETURN_TYPE_UNION]:
        """List all triggers.

        Args:
            triggers_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of triggers matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=triggers_filter_model,
                session=session,
            )
            query = select(TriggerSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=TriggerSchema,
                filter_model=triggers_filter_model,
                hydrate=hydrate,
            )

    def update_trigger(
        self, trigger_id: UUID, trigger_update: TriggerUpdate
    ) -> TRIGGER_RETURN_TYPE_UNION:
        """Updates a trigger.

        Args:
            trigger_id: The ID of the trigger to update.
            trigger_update: The update to be applied to the trigger.

        Returns:
            The updated trigger.

        Raises:
            IllegalOperationError: If archived scheduled is updated.
        """
        with Session(self.engine) as session:
            # Check if trigger with the given ID exists
            existing_trigger = self._get_schema_by_id(
                resource_id=trigger_id,
                schema_class=TriggerSchema,
                session=session,
            )

            if existing_trigger.is_archived:
                raise IllegalOperationError(
                    "Archived triggers can not be updated."
                )

            if existing_trigger.type != trigger_update.type.value:
                raise IllegalOperationError(
                    "A trigger can not be updated with a different trigger "
                    "type."
                )

            self._verify_name_uniqueness(
                resource=trigger_update,
                schema=existing_trigger,
                session=session,
            )

            # Update the trigger.
            existing_trigger = existing_trigger.update(trigger_update)
            session.add(existing_trigger)
            session.commit()
            return existing_trigger.to_model(
                include_metadata=True, include_resources=True
            )

    @track_decorator(event=AnalyticsEvent.DELETED_TRIGGER)
    def delete_trigger(self, trigger_id: UUID, soft: bool = True) -> None:
        """Deletes a trigger.

        Args:
            trigger_id: The ID of the trigger.
            soft: Flag deciding whether to soft delete the trigger.

        Raises:
            IllegalOperationError: On archival if trigger is already archived.
        """
        with Session(self.engine) as session:
            # Check if trigger with the given ID exists
            trigger = self._get_schema_by_id(
                resource_id=trigger_id,
                schema_class=TriggerSchema,
                session=session,
            )

            if not soft:
                # Hard delete the schedule
                session.delete(trigger)
            else:
                if trigger.is_archived:
                    raise IllegalOperationError(
                        f"Trigger {trigger_id} is already archived."
                    )
                # Soft deletion - set is_archived
                trigger.is_archived = True
                trigger.active = False
                # Renames to name_(hash) to enable re-using the name.
                trigger.name = f"{trigger.name}_({str(uuid.uuid4())[:8]})"
                session.add(trigger)

                # archival does not cascade - need to delete associations
                session.exec(
                    delete(TriggerSnapshotSchema).where(
                        col(TriggerSnapshotSchema.trigger_id) == trigger_id
                    )
                )

            session.commit()

    def attach_trigger_to_snapshot(
        self,
        trigger_id: UUID,
        snapshot_id: UUID,
        run_configuration: PipelineRunConfiguration | None = None,
        allow_replace: bool = False,
    ) -> None:
        """Attaches (links) a trigger to a snapshot.

        Args:
            trigger_id: The ID of the trigger.
            snapshot_id: The ID of the snapshot.
            run_configuration: The configuration applied to subsequent runs.
            allow_replace: Allow replacement if attachment already exists.

        Raises:
            IllegalOperationError: if the trigger is archived.
            KeyError: If associated entities do not exist.
        """
        with Session(self.engine) as session:
            snapshot = session.get(PipelineSnapshotSchema, snapshot_id)

            if not snapshot:
                raise KeyError(f"Snapshot {snapshot_id} doesn't exist.")

            trigger = session.get(TriggerSchema, trigger_id)

            if not trigger:
                raise KeyError(f"Trigger {trigger_id} doesn't exist.")

            if trigger.project_id != snapshot.project_id:
                raise KeyError(f"Snapshot {snapshot_id} doesn't exist.")

            if not snapshot.is_runnable:
                raise IllegalOperationError(
                    f"Can not attach trigger {trigger_id} to non-runnable snapshot {snapshot_id}"
                )

            if trigger.is_archived:
                raise IllegalOperationError(
                    f"Can not attach snapshot {snapshot_id} to archived trigger {trigger_id}."
                )

            new_assoc = TriggerSnapshotSchema(
                trigger_id=trigger_id,
                snapshot_id=snapshot_id,
            )

            session.add(new_assoc)
            session.commit()

    def detach_trigger_from_snapshot(
        self, trigger_id: UUID, snapshot_id: UUID
    ) -> None:
        """Detaches (unlinks) a trigger from a snapshot.

        Args:
            trigger_id: The ID of the trigger.
            snapshot_id: The ID of the snapshot.

        Raises:
            KeyError: if the entities don't exist.
        """
        with Session(self.engine) as session:
            trigger = self._get_schema_by_id(
                resource_id=trigger_id,
                schema_class=TriggerSchema,
                session=session,
            )

            tbd = [
                snapshot.id
                for snapshot in trigger.snapshots
                if snapshot_id in {snapshot.id, snapshot.source_snapshot_id}
            ]

            if not tbd:
                raise KeyError(
                    f"Snapshot {snapshot_id} is not attached to trigger {trigger_id}"
                )

            for sid in tbd:
                assoc = session.get(TriggerSnapshotSchema, (trigger_id, sid))
                session.delete(assoc)

            session.commit()

    @staticmethod
    def _get_trigger_snapshot_association(
        trigger_id: UUID,
        snapshot_id: UUID,
        session: Session,
    ) -> TriggerSnapshotSchema:
        """Fetch trigger-snapshot association or raise a consistent error.

        Args:
            trigger_id: Trigger ID.
            snapshot_id: Snapshot ID.
            session: Active SQLModel session.

        Returns:
            The trigger-snapshot association row.

        Raises:
            KeyError: If the association row does not exist.
        """
        association = session.get(
            TriggerSnapshotSchema, (trigger_id, snapshot_id)
        )
        if association is None:
            raise KeyError(
                f"No trigger_snapshot link for trigger {trigger_id} "
                f"and snapshot {snapshot_id}."
            )
        return association

    def update_trigger_snapshot_dispatch_state(
        self,
        trigger_id: UUID,
        snapshot_id: UUID,
        state: TriggerSnapshotDispatchState,
    ) -> None:
        """Persist dispatch visibility JSON on the trigger_snapshot row.

        Args:
            trigger_id: Trigger ID.
            snapshot_id: Snapshot ID.
            state: Structured dispatch outcome.
        """
        with Session(self.engine) as session:
            self._get_schema_by_id(
                resource_id=trigger_id,
                schema_class=TriggerSchema,
                session=session,
            )
            row = self._get_trigger_snapshot_association(
                trigger_id=trigger_id,
                snapshot_id=snapshot_id,
                session=session,
            )

            previous_state = row.parsed_dispatch_state
            final_state = state
            if previous_state is not None:
                previous_state.apply_new_state(new_state=state)
                final_state = previous_state
            elif final_state.last_status_at is None:
                final_state.last_status_at = utc_now()

            raw = final_state.model_dump_json()

            row.dispatch_state = raw
            session.add(row)
            session.commit()

    def clear_trigger_dispatch_error(
        self,
        trigger_id: UUID,
        snapshot_id: UUID | None = None,
    ) -> None:
        """Clear dispatch errors for one or all trigger snapshot associations.

        Args:
            trigger_id: Trigger ID.
            snapshot_id: Optional display/source snapshot ID.

        Raises:
            KeyError: If the snapshot is not attached to the trigger.
        """
        with Session(self.engine) as session:
            trigger = self._get_schema_by_id(
                resource_id=trigger_id,
                schema_class=TriggerSchema,
                session=session,
            )

            if snapshot_id is None:
                executable_snapshot_ids = [
                    snapshot.id for snapshot in trigger.snapshots
                ]
            else:
                executable_snapshot_ids = [
                    snapshot.id
                    for snapshot in trigger.snapshots
                    if snapshot.source_snapshot_id == snapshot_id
                ]
                if not executable_snapshot_ids:
                    raise KeyError(
                        f"Snapshot {snapshot_id} is not attached to trigger "
                        f"{trigger_id}"
                    )

            for executable_snapshot_id in executable_snapshot_ids:
                row = self._get_trigger_snapshot_association(
                    trigger_id=trigger_id,
                    snapshot_id=executable_snapshot_id,
                    session=session,
                )
                state = row.parsed_dispatch_state
                if state is None:
                    continue

                if state.last_status == TriggerDispatchStatusCode.ERROR:
                    row.dispatch_state = None
                else:
                    state.clear_error_details()
                    row.dispatch_state = state.model_dump_json()
                session.add(row)

            session.commit()

    def create_trigger_execution(
        self,
        trigger_id: UUID,
        pipeline_run_id: UUID,
        info: "TriggerExecutionInfo | None" = None,
    ) -> None:
        """Creates a trigger execution object.

        Comment: Useful to associate triggers & runs.

        Args:
            trigger_id: The ID of the trigger.
            pipeline_run_id: The ID of the pipeline run.
            info: Additional information about the trigger execution (e.g. upstream run id).

        Raises:
            KeyError: if the entities don't exist.
            IllegalOperationError: if the trigger is archived.
        """
        with Session(self.engine) as session:
            run = session.get(PipelineRunSchema, pipeline_run_id)

            if not run:
                raise KeyError(
                    f"Pipeline run {pipeline_run_id} doesn't exist."
                )

            trigger = session.get(TriggerSchema, trigger_id)

            if not trigger:
                raise KeyError(f"Trigger {trigger_id} doesn't exist.")

            if trigger.is_archived:
                raise IllegalOperationError(
                    f"Can not create trigger execution for archived trigger {trigger_id}."
                )

            new_assoc = TriggerExecutionSchema(
                trigger_id=trigger_id,
                pipeline_run_id=pipeline_run_id,
                info=info.model_dump_json() if info is not None else None,
            )

            session.add(new_assoc)
            session.commit()

    def match_event_to_triggers(
        self,
        project_id: UUID,
        conditions: list[dict[str, str]],
    ) -> list[PlatformEventTriggerResponse]:
        """Matches incoming events against platform-event triggers.

        Custom utility, existing only in SqlZenStore.

        Args:
            project_id: The ID of the project.
            conditions: A list of conditional dictionaries.
                For example, {"source_entity": pipeline:<ID>, "target_events": "run_completed"}.

        Returns:
            A list of PlatformEventTriggerResponse objects matching the conditions.
        """
        if not conditions:
            return []

        with Session(self.engine) as session:
            trigger_filters = [
                and_(
                    TriggerSchema.source_entity == condition["source_entity"],
                    col(TriggerSchema.target_events).like(
                        f"%{condition['target_events']}%"
                    ),
                )
                for condition in conditions
            ]

            stmt = select(TriggerSchema).where(
                col(TriggerSchema.type) == TriggerType.PLATFORM_EVENT.value,
                col(TriggerSchema.project_id) == project_id,
                col(TriggerSchema.is_archived).is_(False),
                col(TriggerSchema.active).is_(True),
                or_(*trigger_filters),
            )

            return [
                row.to_model(include_metadata=True, include_resources=True)  # type: ignore[misc]
                for row in session.exec(stmt).all()
            ]

    def get_run_count_by_trigger_snapshot(
        self, trigger_id: UUID, snapshot_id: UUID | None = None
    ) -> dict[UUID, int]:
        """Calculates the number of runs for trigger/snapshot pair.

        Note: This should take into account multiple attachments of the
        same source snapshot.

        Args:
            trigger_id: The ID of the trigger.
            snapshot_id: The ID of the snapshot. If not specified will return counts for all trigger snapshots.

        Returns:
            A dictionary where keys are {trigger_id}_{snapshot_id} pairs and values their run counts.
        """
        with Session(self.engine) as session:
            stmt = (
                select(
                    TriggerExecutionSchema.trigger_id,
                    PipelineSnapshotSchema.source_snapshot_id,
                    func.count().label("run_count"),
                )
                .select_from(TriggerExecutionSchema)
                .join(
                    PipelineRunSchema,
                    col(PipelineRunSchema.id)
                    == TriggerExecutionSchema.pipeline_run_id,
                )
                .join(
                    PipelineSnapshotSchema,
                    col(PipelineSnapshotSchema.id)
                    == PipelineRunSchema.snapshot_id,
                )
                .where(
                    TriggerExecutionSchema.trigger_id == trigger_id,
                    col(PipelineSnapshotSchema.source_snapshot_id).isnot(None),
                )
            )

            if snapshot_id:
                stmt = stmt.where(
                    PipelineSnapshotSchema.source_snapshot_id == snapshot_id,
                )

            stmt = stmt.group_by(
                col(TriggerExecutionSchema.trigger_id),
                col(PipelineSnapshotSchema.source_snapshot_id),
            )

            return {
                row[1]: row[2]
                for row in session.exec(stmt).all()
                if row[1] is not None
            }

    # ----------------------------- Schedules -----------------------------

    def create_schedule(self, schedule: ScheduleRequest) -> ScheduleResponse:
        """Creates a new schedule.

        Args:
            schedule: The schedule to create.

        Returns:
            The newly created schedule.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=schedule, session=session)

            self._verify_name_uniqueness(
                resource=schedule,
                schema=ScheduleSchema,
                session=session,
            )

            self._get_reference_schema_by_id(
                resource=schedule,
                reference_schema=StackComponentSchema,
                reference_id=schedule.orchestrator_id,
                session=session,
                reference_type="orchestrator",
            )

            self._get_reference_schema_by_id(
                resource=schedule,
                reference_schema=PipelineSchema,
                reference_id=schedule.pipeline_id,
                session=session,
            )

            new_schedule = ScheduleSchema.from_request(schedule)
            session.add(new_schedule)
            session.commit()
            return new_schedule.to_model(
                include_metadata=True, include_resources=True
            )

    def get_schedule(
        self, schedule_id: UUID, hydrate: bool = True
    ) -> ScheduleResponse:
        """Get a schedule with a given ID.

        Args:
            schedule_id: ID of the schedule.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The schedule.
        """
        with Session(self.engine) as session:
            # Check if schedule with the given ID exists
            schedule = self._get_schema_by_id(
                resource_id=schedule_id,
                schema_class=ScheduleSchema,
                session=session,
            )
            return schedule.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_schedules(
        self,
        schedule_filter_model: ScheduleFilter,
        hydrate: bool = False,
    ) -> Page[ScheduleResponse]:
        """List all schedules.

        Args:
            schedule_filter_model: All filter parameters including pagination
                params
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of schedules.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=schedule_filter_model,
                session=session,
            )
            query = select(ScheduleSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ScheduleSchema,
                filter_model=schedule_filter_model,
                hydrate=hydrate,
            )

    def update_schedule(
        self,
        schedule_id: UUID,
        schedule_update: ScheduleUpdate,
    ) -> ScheduleResponse:
        """Updates a schedule.

        Args:
            schedule_id: The ID of the schedule to be updated.
            schedule_update: The update to be applied.

        Returns:
            The updated schedule.

        Raises:
            IllegalOperationError: If the update cannot be applied (e.g. schedule is archived).
        """
        with Session(self.engine) as session:
            # Check if schedule with the given ID exists
            existing_schedule = self._get_schema_by_id(
                resource_id=schedule_id,
                schema_class=ScheduleSchema,
                session=session,
            )

            if existing_schedule.is_archived:
                raise IllegalOperationError(
                    "Archived schedules can not be updated."
                )

            self._verify_name_uniqueness(
                resource=schedule_update,
                schema=existing_schedule,
                session=session,
            )

            # Update the schedule
            existing_schedule = existing_schedule.update(schedule_update)
            session.add(existing_schedule)
            session.commit()
            return existing_schedule.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_schedule(self, schedule_id: UUID, soft: bool = False) -> None:
        """Deletes a schedule.

        Args:
            schedule_id: The ID of the schedule to delete.
            soft: Soft deletion will archive the schedule.
        """
        with Session(self.engine) as session:
            # Check if schedule with the given ID exists
            schedule = self._get_schema_by_id(
                resource_id=schedule_id,
                schema_class=ScheduleSchema,
                session=session,
            )

            if not soft:
                # Hard delete the schedule
                session.delete(schedule)
            else:
                # Soft deletion - set is_archived
                schedule.is_archived = True
                schedule.active = False
                schedule.name = f"{schedule.name}_{uuid.uuid4()}"
                session.add(schedule)

            session.commit()

    # ------------------------- Secrets -------------------------

    def _check_sql_secret_scope(
        self,
        session: Session,
        secret_name: str,
        private: bool,
        user: UUID,
        exclude_secret_id: Optional[UUID] = None,
    ) -> Tuple[bool, str]:
        """Checks if a secret with the given name already exists with the given private status.

        This method enforces the following private status rules:

        - a user cannot own two private secrets with the same name
        - two public secrets cannot have the same name

        Args:
            session: The SQLAlchemy session.
            secret_name: The name of the secret.
            private: The private status of the secret.
            user: The ID of the user to which the secret belongs.
            exclude_secret_id: The ID of a secret to exclude from the check
                (used e.g. during an update to exclude the existing secret).

        Returns:
            True if a secret with the given name already exists with the given
            private status, False otherwise, and an error message.
        """
        scope_filter = (
            select(SecretSchema)
            .where(SecretSchema.name == secret_name)
            .where(SecretSchema.private == private)
        )

        if private:
            scope_filter = scope_filter.where(SecretSchema.user_id == user)
        if exclude_secret_id is not None:
            scope_filter = scope_filter.where(
                SecretSchema.id != exclude_secret_id
            )

        existing_secret = session.exec(scope_filter).first()

        if existing_secret is not None:
            existing_secret_model = existing_secret.to_model(
                include_metadata=True
            )

            private_status = "private" if private else "public"
            msg = (
                f"Found an existing {private_status} secret with the "
                f"same '{secret_name}' name"
            )
            if private:
                assert existing_secret_model.user
                msg += (
                    f" for the same '{existing_secret_model.user.name}' user"
                )

            return True, msg

        return False, ""

    def _set_secret_values(
        self, secret_id: UUID, values: Dict[str, str], backup: bool = True
    ) -> None:
        """Sets the values of a secret in the configured secrets store.

        Args:
            secret_id: The ID of the secret to set the values of.
            values: The values to set.
            backup: Whether to back up the values in the backup secrets store,
                if configured.

        Raises:
            Exception: If the secret values cannot be stored.
        """  # noqa: DOC502

        def do_backup() -> bool:
            """Backs up the values of a secret in the configured backup secrets store.

            Returns:
                True if the backup succeeded, False otherwise.
            """
            if not backup or not self.backup_secrets_store:
                return False
            logger.info(
                f"Storing secret {secret_id} in the backup secrets store. "
            )
            try:
                self._backup_secret_values(secret_id=secret_id, values=values)
            except Exception:
                logger.exception(
                    f"Failed to store secret values for secret with ID "
                    f"{secret_id} in the backup secrets store. "
                )
                return False
            return True

        try:
            self.secrets_store.store_secret_values(
                secret_id=secret_id, secret_values=values
            )
        except Exception:
            logger.exception(
                f"Failed to store secret values for secret with ID "
                f"{secret_id} in the primary secrets store. "
            )
            if not do_backup():
                raise
        else:
            do_backup()

    def _backup_secret_values(
        self, secret_id: UUID, values: Dict[str, str]
    ) -> None:
        """Backs up the values of a secret in the configured backup secrets store.

        Args:
            secret_id: The ID of the secret the values of which to backup.
            values: The values to back up.
        """
        if self.backup_secrets_store:
            # We attempt either an update or a create operation depending on
            # whether the secret values are already stored in the backup
            # secrets store. This is to account for any inconsistencies in the
            # backup secrets store without impairing the backup functionality.
            try:
                self.backup_secrets_store.get_secret_values(
                    secret_id=secret_id,
                )
            except KeyError:
                self.backup_secrets_store.store_secret_values(
                    secret_id=secret_id, secret_values=values
                )
            else:
                self.backup_secrets_store.update_secret_values(
                    secret_id=secret_id, secret_values=values
                )

    def _get_secret_values(
        self, secret_id: UUID, use_backup: bool = True
    ) -> Dict[str, str]:
        """Gets the values of a secret from the configured secrets store.

        Args:
            secret_id: The ID of the secret to get the values of.
            use_backup: Whether to use the backup secrets store if the primary
                secrets store fails to retrieve the values and if a backup
                secrets store is configured.

        Returns:
            The values of the secret.

        Raises:
            Exception: If the secret values cannot be retrieved.
        """  # noqa: DOC502
        try:
            return self.secrets_store.get_secret_values(
                secret_id=secret_id,
            )
        except Exception as e:
            if use_backup and self.backup_secrets_store:
                logger.exception(
                    f"Failed to get secret values for secret with ID "
                    f"{secret_id} from the primary secrets store. "
                    f"Trying to get them from the backup secrets store. "
                )
                try:
                    backup_values = self._get_backup_secret_values(
                        secret_id=secret_id
                    )
                    if isinstance(e, KeyError):
                        # Attempt to automatically restore the values in the
                        # primary secrets store if the backup secrets store
                        # succeeds in retrieving them and if the values are
                        # missing in the primary secrets store.
                        try:
                            self.secrets_store.store_secret_values(
                                secret_id=secret_id,
                                secret_values=backup_values,
                            )
                        except Exception:
                            logger.exception(
                                f"Failed to restore secret values for secret "
                                f"with ID {secret_id} in the primary secrets "
                                "store. "
                            )
                    return backup_values
                except Exception:
                    logger.exception(
                        f"Failed to get secret values for secret with ID "
                        f"{secret_id} from the backup secrets store. "
                    )
            raise

    def _get_backup_secret_values(self, secret_id: UUID) -> Dict[str, str]:
        """Gets the backup values of a secret from the configured backup secrets store.

        Args:
            secret_id: The ID of the secret to get the values of.

        Returns:
            The backup values of the secret.

        Raises:
            KeyError: If no backup secrets store is configured.
        """
        if self.backup_secrets_store:
            return self.backup_secrets_store.get_secret_values(
                secret_id=secret_id,
            )
        raise KeyError(
            f"Unable to get backup secret values for secret with ID "
            f"{secret_id}: No backup secrets store is configured."
        )

    def _update_secret_values(
        self,
        secret_id: UUID,
        values: Dict[str, Optional[str]],
        overwrite: bool = False,
        backup: bool = True,
    ) -> Dict[str, str]:
        """Updates the values of a secret in the configured secrets store.

        This method will update the existing values with the new values
        and drop `None` values.

        Args:
            secret_id: The ID of the secret to set the values of.
            values: The updated values to set.
            overwrite: Whether to overwrite the existing values with the new
                values. If set to False, the new values will be merged with the
                existing values.
            backup: Whether to back up the updated values in the backup secrets
                store, if configured.

        Returns:
            The updated values.

        Raises:
            Exception: If the secret values cannot be updated.
        """  # noqa: DOC502
        try:
            existing_values = self._get_secret_values(
                secret_id=secret_id, use_backup=backup
            )
        except KeyError:
            logger.error(
                f"Unable to update secret values for secret with ID "
                f"{secret_id}: No secret with this ID found in the secrets "
                f"store back-end. Creating a new secret instead."
            )
            # If no secret values are yet stored in the secrets store,
            # we simply treat this as a create operation. This is to account
            # for cases in which secrets are manually deleted in the secrets
            # store backend or when the secrets store backend is reconfigured to
            # a different account, provider, region etc. without migrating
            # the actual existing secrets themselves.
            new_values: Dict[str, str] = {
                k: v for k, v in values.items() if v is not None
            }
            self._set_secret_values(
                secret_id=secret_id, values=new_values, backup=backup
            )
            return new_values

        if overwrite:
            existing_values = {
                k: v for k, v in values.items() if v is not None
            }
        else:
            for k, v in values.items():
                if v is not None:
                    existing_values[k] = v
                # Drop values removed in the update
                if v is None and k in existing_values:
                    del existing_values[k]

        def do_backup() -> bool:
            """Backs up the values of a secret in the configured backup secrets store.

            Returns:
                True if the backup succeeded, False otherwise.
            """
            if not backup or not self.backup_secrets_store:
                return False
            logger.info(
                f"Storing secret {secret_id} in the backup secrets store. "
            )
            try:
                self._backup_secret_values(
                    secret_id=secret_id, values=existing_values
                )
            except Exception:
                logger.exception(
                    f"Failed to store secret values for secret with ID "
                    f"{secret_id} in the backup secrets store. "
                )
                return False
            return True

        try:
            self.secrets_store.update_secret_values(
                secret_id=secret_id, secret_values=existing_values
            )
        except Exception:
            logger.exception(
                f"Failed to update secret values for secret with ID "
                f"{secret_id} in the primary secrets store. "
            )
            if not do_backup():
                raise
        else:
            do_backup()

        return existing_values

    def _delete_secret_values(
        self,
        secret_id: UUID,
        delete_backup: bool = True,
    ) -> None:
        """Deletes the values of a secret in the configured secrets store.

        Args:
            secret_id: The ID of the secret for which to delete the values.
            delete_backup: Whether to delete the backup values of the secret
                from the backup secrets store, if configured.

        Raises:
            Exception: If the secret values cannot be deleted.
        """  # noqa: DOC502

        def do_delete_backup() -> bool:
            """Deletes the backup values of a secret in the configured backup secrets store.

            Returns:
                True if the backup deletion succeeded, False otherwise.
            """
            if not delete_backup or not self.backup_secrets_store:
                return False

            logger.info(
                f"Deleting secret {secret_id} from the backup secrets store."
            )
            try:
                self._delete_backup_secret_values(secret_id=secret_id)
            except KeyError:
                # If the secret doesn't exist in the backup secrets store, we
                # consider this a success.
                return True
            except Exception:
                logger.exception(
                    f"Failed to delete secret values for secret with ID "
                    f"{secret_id} from the backup secrets store. "
                )
                return False

            return True

        try:
            self.secrets_store.delete_secret_values(secret_id=secret_id)
        except KeyError:
            # If the secret doesn't exist in the primary secrets store, we
            # consider this a success.
            do_delete_backup()
        except Exception:
            logger.exception(
                f"Failed to delete secret values for secret with ID "
                f"{secret_id} from the primary secrets store. "
            )
            if not do_delete_backup():
                raise
        else:
            do_delete_backup()

    def _delete_backup_secret_values(
        self,
        secret_id: UUID,
    ) -> None:
        """Deletes the backup values of a secret in the configured backup secrets store.

        Args:
            secret_id: The ID of the secret for which to delete the backup values.
        """
        if self.backup_secrets_store:
            self.backup_secrets_store.delete_secret_values(secret_id=secret_id)

    def _get_visible_secret_schema(
        self,
        secret_name_or_id: Union[str, UUID],
        session: Session,
    ) -> SecretSchema:
        """Get a non-internal secret schema visible to the active user.

        Args:
            secret_name_or_id: The name or ID of the secret to fetch.
            session: The database session to use.

        Returns:
            The secret schema.

        Raises:
            KeyError: If the secret does not exist, is internal, or is private
                and not owned by the current user.
        """
        secret_schema = self._get_schema_by_name_or_id(
            secret_name_or_id, schema_class=SecretSchema, session=session
        )
        if (
            secret_schema.internal
            or secret_schema.private
            and secret_schema.user.id != self._get_active_user(session).id
        ):
            raise KeyError(
                f"Secret with name or ID {secret_name_or_id} not found "
                "or is private and not owned by the current user."
            )

        return secret_schema

    def _link_secrets_to_resource(
        self,
        secrets: Optional[Sequence[Union[str, UUID]]],
        resource: BaseSchema,
        session: Session,
    ) -> None:
        """Links multiple secrets to multiple resources.

        Args:
            secrets: The list of secrets to link.
            resource: The resource to link the secrets to.
            session: The database session to use.
        """
        if secrets is None:
            return

        resource_types = {
            StackComponentSchema: SecretResourceTypes.STACK_COMPONENT,
            StackSchema: SecretResourceTypes.STACK,
        }

        for secret in secrets:
            if isinstance(secret, str):
                try:
                    secret = UUID(secret)
                except ValueError:
                    # Not a valid UUID string, proceed normally
                    pass

            secret_schema = self._get_visible_secret_schema(
                secret, session=session
            )
            resource_type = resource_types[type(resource)]
            secret_resource = SecretResourceSchema(
                resource_id=resource.id,
                resource_type=resource_type,
                secret_id=secret_schema.id,
            )
            session.add(secret_resource)

            try:
                session.commit()
            except IntegrityError:
                # The secret resource already exists, so we rollback the session
                # and do nothing.
                session.rollback()
                pass

    def _unlink_secrets_from_resource(
        self,
        secrets: Optional[Sequence[Union[str, UUID]]],
        resource: BaseSchema,
        session: Session,
    ) -> None:
        """Unlinks multiple secrets from a resource.

        Args:
            secrets: The list of secrets to unlink.
            resource: The resource to unlink the secrets from.
            session: The database session to use.
        """
        if secrets is None:
            return

        resource_types = {
            StackComponentSchema: SecretResourceTypes.STACK_COMPONENT,
            StackSchema: SecretResourceTypes.STACK,
        }

        for secret in secrets:
            if isinstance(secret, str):
                try:
                    secret = UUID(secret)
                except ValueError:
                    # Not a valid UUID string, proceed normally
                    pass

            secret_schema = self._get_visible_secret_schema(
                secret, session=session
            )
            resource_type = resource_types[type(resource)]

            query = delete(SecretResourceSchema).where(
                col(SecretResourceSchema.resource_id) == resource.id,
                col(SecretResourceSchema.resource_type) == resource_type.value,
                col(SecretResourceSchema.secret_id) == secret_schema.id,
            )
            session.execute(query)

    def _create_secret_schema(
        self, secret: SecretRequest, session: Session, internal: bool = False
    ) -> SecretSchema:
        """Creates a new secret schema.

        Args:
            secret: The secret to create.
            session: The session to use.
            internal: Whether the secret is internal.

        Returns:
            The newly created secret schema.
        """  # noqa: DOC501
        new_secret = SecretSchema.from_request(
            secret,
            internal=internal,
        )
        session.add(new_secret)
        session.commit()

        try:
            # Set the secret values in the configured secrets store
            self._set_secret_values(
                secret_id=new_secret.id, values=secret.secret_values
            )
        except:
            # If setting the secret values fails, delete the secret from the
            # database.
            session.delete(new_secret)
            session.commit()
            raise

        return new_secret

    @track_decorator(AnalyticsEvent.CREATED_SECRET)
    def create_secret(self, secret: SecretRequest) -> SecretResponse:
        """Creates a new secret.

        The new secret is also validated against the scoping rules enforced in
        the secrets store:

        - a user cannot own two private secrets with the same name
        - two public secrets cannot have the same name

        Args:
            secret: The secret to create.

        Returns:
            The newly created secret.

        Raises:
            EntityExistsError: If a secret with the same name already exists in
                the same scope.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=secret, session=session)
            assert secret.user is not None
            # Check if a secret with the same name already exists in the same
            # scope.
            secret_exists, msg = self._check_sql_secret_scope(
                session=session,
                secret_name=secret.name,
                private=secret.private,
                user=secret.user,
            )
            if secret_exists:
                raise EntityExistsError(msg)

            new_secret = self._create_secret_schema(
                secret=secret,
                session=session,
            )

            secret_model = new_secret.to_model(
                include_metadata=True, include_resources=True
            )

            secret_model.set_secrets(secret.secret_values)
            return secret_model

    def get_secret(
        self, secret_id: UUID, hydrate: bool = True
    ) -> SecretResponse:
        """Get a secret by ID.

        Args:
            secret_id: The ID of the secret to fetch.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The secret.
        """
        with Session(self.engine) as session:
            secret_in_db = self._get_visible_secret_schema(
                secret_id, session=session
            )
            secret_model = secret_in_db.to_model(
                include_metadata=hydrate, include_resources=True
            )

        secret_model.set_secrets(self._get_secret_values(secret_id=secret_id))

        return secret_model

    def get_secret_by_name_or_id(
        self,
        secret_name_or_id: Union[str, UUID],
        include_secret_values: bool = False,
    ) -> SecretResponse:
        """Get a non-internal secret by name or ID.

        Private secrets are only accessible to their owner. Internal secrets
        are not returned by this method.

        Args:
            secret_name_or_id: The name or ID of the secret to fetch.
            include_secret_values: Whether to include the secret values in the
                response.

        Returns:
            The secret.
        """
        with Session(self.engine) as session:
            secret_in_db = self._get_visible_secret_schema(
                secret_name_or_id, session=session
            )
            secret_model = secret_in_db.to_model(
                include_metadata=True, include_resources=True
            )
            secret_id = secret_in_db.id

        if include_secret_values:
            secret_model.set_secrets(
                self._get_secret_values(secret_id=secret_id)
            )

        return secret_model

    def list_secrets(
        self, secret_filter_model: SecretFilter, hydrate: bool = False
    ) -> Page[SecretResponse]:
        """List all secrets matching the given filter criteria.

        Note that returned secrets do not include any secret values. To fetch
        the secret values, use `get_secret`.

        Args:
            secret_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all secrets matching the filter criteria, with pagination
            information and sorted according to the filter criteria. The
            returned secrets do not include any secret values, only metadata. To
            fetch the secret values, use `get_secret` individually with each
            secret.
        """
        with Session(self.engine) as session:
            # Filter all secrets according to their private status and the active
            # user
            secret_filter_model.set_scope_user(
                self._get_active_user(session).id
            )
            query = select(SecretSchema)
            # Don't return internal secrets
            query = query.where(
                col(SecretSchema.internal).is_(False),
            )
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=SecretSchema,
                filter_model=secret_filter_model,
                hydrate=hydrate,
            )

    def update_secret(
        self, secret_id: UUID, secret_update: SecretUpdate
    ) -> SecretResponse:
        """Updates a secret.

        Secret values that are specified as `None` in the update that are
        present in the existing secret are removed from the existing secret.
        Values that are present in both secrets are overwritten. All other
        values in both the existing secret and the update are kept (merged).

        If the update includes a change of name or scope, the scoping rules
        enforced in the secrets store are used to validate the update:

        - a user cannot own two private secrets with the same name
        - two public secrets cannot have the same name

        Args:
            secret_id: The ID of the secret to be updated.
            secret_update: The update to be applied.

        Returns:
            The updated secret.

        Raises:
            EntityExistsError: If a secret with the same name already exists in
                the same scope.
            IllegalOperationError: if the secret is private and the current user
                is not the owner of the secret.
        """
        with Session(self.engine) as session:
            existing_secret = self._get_visible_secret_schema(
                secret_id, session=session
            )
            active_user = self._get_active_user(session)

            if (
                secret_update.private is not None
                and existing_secret.user.id != active_user.id
            ):
                raise IllegalOperationError(
                    "Only the user who created the secret is allowed to update "
                    "its private status."
                )

            # A change in name or scope requires a check of the scoping rules.
            if (
                secret_update.name is not None
                and existing_secret.name != secret_update.name
                or secret_update.private is not None
                and existing_secret.private != secret_update.private
            ):
                secret_exists, msg = self._check_sql_secret_scope(
                    session=session,
                    secret_name=secret_update.name or existing_secret.name,
                    private=secret_update.private
                    if secret_update.private is not None
                    else existing_secret.private,
                    user=existing_secret.user.id,
                    exclude_secret_id=secret_id,
                )

                if secret_exists:
                    raise EntityExistsError(msg)

            existing_secret.update(
                secret_update=secret_update,
            )
            session.add(existing_secret)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(existing_secret)
            secret_model = existing_secret.to_model(
                include_metadata=True, include_resources=True
            )

        if secret_update.values is not None:
            # Update the secret values in the configured secrets store
            updated_values = self._update_secret_values(
                secret_id=secret_id,
                values=secret_update.get_secret_values_update(),
            )
            secret_model.set_secrets(updated_values)
        else:
            secret_model.set_secrets(self._get_secret_values(secret_id))

        return secret_model

    def _delete_secret_schema(self, secret_id: UUID, session: Session) -> None:
        """Deletes a secret schema.

        Args:
            secret_id: The ID of the secret to delete.
            session: The session to use.
        """
        # Delete the secret values in the configured secrets store
        try:
            self._delete_secret_values(secret_id=secret_id)
        except KeyError:
            # If the secret values don't exist in the secrets store, we don't
            # need to raise an error.
            pass

        secret_in_db = session.exec(
            select(SecretSchema).where(SecretSchema.id == secret_id)
        ).one()
        session.delete(secret_in_db)
        session.commit()

    def delete_secret(self, secret_id: UUID) -> None:
        """Delete a secret.

        Args:
            secret_id: The id of the secret to delete.
        """
        with Session(self.engine) as session:
            self._get_visible_secret_schema(secret_id, session=session)
            self._delete_secret_schema(secret_id=secret_id, session=session)

    def backup_secrets(
        self, ignore_errors: bool = True, delete_secrets: bool = False
    ) -> None:
        """Backs up all secrets to the configured backup secrets store.

        Args:
            ignore_errors: Whether to ignore individual errors during the backup
                process and attempt to backup all secrets.
            delete_secrets: Whether to delete the secrets that have been
                successfully backed up from the primary secrets store. Setting
                this flag effectively moves all secrets from the primary secrets
                store to the backup secrets store.

        Raises:
            BackupSecretsStoreNotConfiguredError: if no backup secrets store is
                configured.
            Exception: If a secret backup operation fails and
                ignore_errors is False.
        """  # noqa: DOC502
        if not self.backup_secrets_store:
            raise BackupSecretsStoreNotConfiguredError(
                "Unable to backup secrets: No backup secrets store is "
                "configured."
            )

        with Session(self.engine) as session:
            secrets_in_db = session.exec(select(SecretSchema)).all()

        for secret in secrets_in_db:
            try:
                values = self._get_secret_values(
                    secret_id=secret.id, use_backup=False
                )
            except Exception:
                logger.exception(
                    f"Failed to get secret values for secret with ID "
                    f"{secret.id}."
                )
                if ignore_errors:
                    continue
                raise

            try:
                self._backup_secret_values(secret_id=secret.id, values=values)
            except Exception:
                logger.exception(
                    f"Failed to backup secret with ID {secret.id}. "
                )
                if ignore_errors:
                    continue
                raise

            if delete_secrets:
                try:
                    self._delete_secret_values(
                        secret_id=secret.id, delete_backup=False
                    )
                except Exception:
                    logger.exception(
                        f"Failed to delete secret with ID {secret.id} from the "
                        f"primary secrets store after backing it up to the "
                        f"backup secrets store."
                    )
                    if ignore_errors:
                        continue
                    raise

    def restore_secrets(
        self, ignore_errors: bool = False, delete_secrets: bool = False
    ) -> None:
        """Restore all secrets from the configured backup secrets store.

        Args:
            ignore_errors: Whether to ignore individual errors during the
                restore process and attempt to restore all secrets.
            delete_secrets: Whether to delete the secrets that have been
                successfully restored from the backup secrets store. Setting
                this flag effectively moves all secrets from the backup secrets
                store to the primary secrets store.

        Raises:
            BackupSecretsStoreNotConfiguredError: if no backup secrets store is
                configured.
            Exception: If a secret restore operation fails and
                ignore_errors is False.
        """  # noqa: DOC502
        if not self.backup_secrets_store:
            raise BackupSecretsStoreNotConfiguredError(
                "Unable to restore secrets: No backup secrets store is "
                "configured."
            )

        with Session(self.engine) as session:
            secrets_in_db = session.exec(select(SecretSchema)).all()

        for secret in secrets_in_db:
            try:
                values = self._get_backup_secret_values(secret_id=secret.id)
            except Exception:
                logger.exception(
                    f"Failed to get backup secret values for secret with ID "
                    f"{secret.id}."
                )
                if ignore_errors:
                    continue
                raise

            try:
                self._update_secret_values(
                    secret_id=secret.id,
                    values=cast(Dict[str, Optional[str]], values),
                    overwrite=True,
                    backup=False,
                )
            except Exception:
                logger.exception(
                    f"Failed to restore secret with ID {secret.id}. "
                )
                if ignore_errors:
                    continue
                raise

            if delete_secrets:
                try:
                    self._delete_backup_secret_values(secret_id=secret.id)
                except Exception:
                    logger.exception(
                        f"Failed to delete backup secret with ID {secret.id} "
                        f"from the backup secrets store after restoring it to "
                        f"the primary secrets store."
                    )
                    if ignore_errors:
                        continue
                    raise

    # ------------------------- Service Accounts -------------------------

    @track_decorator(AnalyticsEvent.CREATED_SERVICE_ACCOUNT)
    def create_service_account(
        self,
        service_account: Union[
            ServiceAccountRequest, ServiceAccountInternalRequest
        ],
    ) -> ServiceAccountResponse:
        """Creates a new service account.

        Args:
            service_account: Service account to be created.

        Returns:
            The newly created service account.

        Raises:
            EntityExistsError: If a user or service account with the given name
                already exists.
        """
        with Session(self.engine) as session:
            # Check if a service account with the given name already
            # exists
            err_msg = (
                f"Unable to create service account with name "
                f"'{service_account.name}': Found existing service "
                "account with this name."
            )
            try:
                self._get_account_schema(
                    service_account.name, session=session, service_account=True
                )
                raise EntityExistsError(err_msg)
            except KeyError:
                pass

            # Create the service account
            new_account = UserSchema.from_service_account_request(
                service_account
            )
            session.add(new_account)
            # on commit an IntegrityError may arise we let it bubble up
            session.commit()

            return new_account.to_service_account_model(
                include_metadata=True, include_resources=True
            )

    def get_service_account(
        self,
        service_account_name_or_id: Union[str, UUID],
        hydrate: bool = True,
    ) -> ServiceAccountResponse:
        """Gets a specific service account.

        Raises a KeyError in case a service account with that id does not exist.

        Args:
            service_account_name_or_id: The name or ID of the service account to
                get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The requested service account, if it was found.
        """
        with Session(self.engine) as session:
            account = self._get_account_schema(
                service_account_name_or_id,
                session=session,
                service_account=True,
            )

            return account.to_service_account_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_service_accounts(
        self,
        filter_model: ServiceAccountFilter,
        hydrate: bool = False,
    ) -> Page[ServiceAccountResponse]:
        """List all service accounts.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of filtered service accounts.
        """
        with Session(self.engine) as session:
            query = select(UserSchema)
            paged_service_accounts: Page[ServiceAccountResponse] = (
                self.filter_and_paginate(
                    session=session,
                    query=query,
                    table=UserSchema,
                    filter_model=filter_model,
                    custom_schema_to_model_conversion=lambda user: (
                        user.to_service_account_model(
                            include_metadata=hydrate, include_resources=True
                        )
                    ),
                    hydrate=hydrate,
                )
            )
            return paged_service_accounts

    def update_service_account(
        self,
        service_account_name_or_id: Union[str, UUID],
        service_account_update: ServiceAccountUpdate,
    ) -> ServiceAccountResponse:
        """Updates an existing service account.

        Args:
            service_account_name_or_id: The name or the ID of the service
                account to update.
            service_account_update: The update to be applied to the service
                account.

        Returns:
            The updated service account.

        Raises:
            EntityExistsError: If a user or service account with the given name
                already exists.
        """
        with Session(self.engine) as session:
            existing_service_account = self._get_account_schema(
                service_account_name_or_id,
                session=session,
                service_account=True,
            )

            if (
                service_account_update.name is not None
                and service_account_update.name
                != existing_service_account.name
            ):
                try:
                    self._get_account_schema(
                        service_account_update.name,
                        session=session,
                        service_account=True,
                    )
                    raise EntityExistsError(
                        f"Unable to update service account with name "
                        f"'{service_account_update.name}': Found an existing "
                        "service account with this name."
                    )
                except KeyError:
                    pass

            existing_service_account.update_service_account(
                service_account_update=service_account_update
            )
            session.add(existing_service_account)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(existing_service_account)
            return existing_service_account.to_service_account_model(
                include_metadata=True, include_resources=True
            )

    def delete_service_account(
        self,
        service_account_name_or_id: Union[str, UUID],
    ) -> None:
        """Delete a service account.

        Args:
            service_account_name_or_id: The name or the ID of the service
                account to delete.

        Raises:
            IllegalOperationError: if the service account has already been used
                to create other resources.
        """
        with Session(self.engine) as session:
            service_account = self._get_account_schema(
                service_account_name_or_id,
                session=session,
                service_account=True,
            )
            # Check if the service account has any resources associated with it
            # and raise an error if it does.
            if self._account_owns_resources(service_account, session=session):
                raise IllegalOperationError(
                    "The service account has already been used to create "
                    "other resources that it now owns and therefore cannot be "
                    "deleted. Please delete all resources owned by the service "
                    "account or consider deactivating it instead."
                )

            session.delete(service_account)
            session.commit()

    # --------------------------- Service Connectors ---------------------------

    @track_decorator(AnalyticsEvent.CREATED_SERVICE_CONNECTOR)
    def create_service_connector(
        self, service_connector: ServiceConnectorRequest
    ) -> ServiceConnectorResponse:
        """Creates a new service connector.

        Args:
            service_connector: Service connector to be created.

        Returns:
            The newly created service connector.

        Raises:
            Exception: If anything goes wrong during the creation of the
                service connector.
        """
        # If the connector type is locally available, we validate the request
        # against the connector type schema before storing it in the database
        if service_connector_registry.is_registered(service_connector.type):
            connector_type = (
                service_connector_registry.get_service_connector_type(
                    service_connector.type
                )
            )
            service_connector.validate_and_configure_resources(
                connector_type=connector_type,
                resource_types=service_connector.resource_types,
                resource_id=service_connector.resource_id,
                configuration=service_connector.configuration,
            )

        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=service_connector, session=session
            )
            assert service_connector.user is not None

            self._verify_name_uniqueness(
                resource=service_connector,
                schema=ServiceConnectorSchema,
                session=session,
            )

            # Create the secret
            secret_id = self._create_connector_secret(
                connector_name=service_connector.name,
                secrets=service_connector.configuration.secrets,
                session=session,
            )
            try:
                # Create the service connector
                new_service_connector = ServiceConnectorSchema.from_request(
                    service_connector,
                    secret_id=secret_id,
                )

                session.add(new_service_connector)
                session.commit()

                session.refresh(new_service_connector)
            except Exception:
                # Delete the secret if it was created
                if secret_id:
                    try:
                        self.delete_secret(secret_id)
                    except Exception:
                        # Ignore any errors that occur while deleting the
                        # secret
                        pass

                raise

            connector = new_service_connector.to_model(
                include_metadata=True, include_resources=True
            )
            if new_service_connector.secret_id:
                secrets = self._get_secret_values(
                    secret_id=new_service_connector.secret_id
                )
                connector.add_secrets(secrets)
            self._populate_connector_type(connector)

            return connector

    def get_service_connector(
        self,
        service_connector_id: UUID,
        hydrate: bool = True,
        expand_secrets: bool = False,
    ) -> ServiceConnectorResponse:
        """Gets a specific service connector.

        Args:
            service_connector_id: The ID of the service connector to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.
            expand_secrets: Flag deciding whether to include the secrets in the
                output model.

        Returns:
            The requested service connector, if it was found.
        """
        with Session(self.engine) as session:
            service_connector = self._get_schema_by_id(
                resource_id=service_connector_id,
                schema_class=ServiceConnectorSchema,
                session=session,
            )

            connector = service_connector.to_model(
                include_metadata=hydrate, include_resources=True
            )
            self._populate_connector_type(connector)

            if expand_secrets and service_connector.secret_id:
                secrets = self._get_secret_values(
                    secret_id=service_connector.secret_id
                )
                connector.add_secrets(secrets)

            return connector

    def list_service_connectors(
        self,
        filter_model: ServiceConnectorFilter,
        hydrate: bool = False,
        expand_secrets: bool = False,
    ) -> Page[ServiceConnectorResponse]:
        """List all service connectors.

        Args:
            filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.
            expand_secrets: Flag deciding whether to include the secrets in the
                output models.

        Returns:
            A page of all service connectors.
        """

        def fetch_connectors(
            session: Session,
            query: Union[
                Select[ServiceConnectorSchema],
                SelectOfScalar[ServiceConnectorSchema],
            ],
            filter_model: BaseFilter,
        ) -> Sequence[ServiceConnectorSchema]:
            """Custom fetch function for connector filtering and pagination.

            Applies resource type and label filters to the query.

            Args:
                session: The database session.
                query: The query to filter.
                filter_model: The filter model.

            Returns:
                The filtered and paginated results.
            """
            assert isinstance(filter_model, ServiceConnectorFilter)
            items = self._list_filtered_service_connectors(
                session=session, query=query, filter_model=filter_model
            )

            return items

        def to_model_and_expand_secrets(
            schema: ServiceConnectorSchema,
        ) -> ServiceConnectorResponse:
            """Convert a service connector schema to a model and expand the secrets.

            Args:
                schema: The service connector schema to convert.

            Returns:
                The converted service connector model.
            """
            model = schema.to_model(
                include_metadata=hydrate, include_resources=True
            )

            if expand_secrets and schema.secret_id:
                secrets = self._get_secret_values(secret_id=schema.secret_id)
                model.add_secrets(secrets)

            return model

        with Session(self.engine) as session:
            query = select(ServiceConnectorSchema)
            paged_connectors: Page[ServiceConnectorResponse] = (
                self.filter_and_paginate(
                    session=session,
                    query=query,
                    table=ServiceConnectorSchema,
                    filter_model=filter_model,
                    custom_fetch=fetch_connectors,
                    custom_schema_to_model_conversion=to_model_and_expand_secrets,
                    hydrate=hydrate,
                )
            )

            self._populate_connector_type(*paged_connectors.items)

            return paged_connectors

    def update_service_connector(
        self, service_connector_id: UUID, update: ServiceConnectorUpdate
    ) -> ServiceConnectorResponse:
        """Updates an existing service connector.

        The update model contains the fields to be updated. If a field value is
        set to None in the model, the field is not updated, but there are
        special rules concerning some fields:

        * the `configuration` field represents a full valid configuration
        update, not just a partial update. If it is set (i.e. not None) in the
        update, its values will replace the existing configuration values.
        * the `resource_id` field value is also a full replacement value: if set
        to `None`, the resource ID is removed from the service connector.
        * the `expiration_seconds` field value is also a full replacement value:
        if set to `None`, the expiration is removed from the service connector.
        * the `labels` field is also a full labels update: if set (i.e. not
        `None`), all existing labels are removed and replaced by the new labels
        in the update.

        Args:
            service_connector_id: The ID of the service connector to update.
            update: The update to be applied to the service connector.

        Returns:
            The updated service connector.

        Raises:
            IllegalOperationError: If the service connector is referenced by
                one or more stack components and the update would change the
                connector type, resource type or resource ID.
        """
        with Session(self.engine) as session:
            existing_connector = self._get_schema_by_id(
                resource_id=service_connector_id,
                schema_class=ServiceConnectorSchema,
                session=session,
            )

            # In case of a renaming update, make sure no service connector uses
            # that name already
            self._verify_name_uniqueness(
                resource=update,
                schema=existing_connector,
                session=session,
            )

            existing_connector_model = existing_connector.to_model(
                include_metadata=True
            )

            if len(existing_connector.components):
                # If the service connector is already used in one or more
                # stack components, the update is no longer allowed to change
                # the service connector's authentication method, connector type,
                # resource type, or resource ID
                if (
                    update.connector_type
                    and update.type != existing_connector_model.connector_type
                ):
                    raise IllegalOperationError(
                        "The service type of a service connector that is "
                        "already actively used in one or more stack components "
                        "cannot be changed."
                    )

                if (
                    update.auth_method
                    and update.auth_method
                    != existing_connector_model.auth_method
                ):
                    raise IllegalOperationError(
                        "The authentication method of a service connector that "
                        "is already actively used in one or more stack "
                        "components cannot be changed."
                    )

                if (
                    update.resource_types
                    and update.resource_types
                    != existing_connector_model.resource_types
                ):
                    raise IllegalOperationError(
                        "The resource type of a service connector that is "
                        "already actively used in one or more stack components "
                        "cannot be changed."
                    )

                # The resource ID field cannot be used as a partial update: if
                # set to None, the existing resource ID is also removed
                if update.resource_id != existing_connector_model.resource_id:
                    raise IllegalOperationError(
                        "The resource ID of a service connector that is "
                        "already actively used in one or more stack components "
                        "cannot be changed."
                    )

            # If the connector type is locally available, we validate the update
            # against the connector type schema before storing it in the
            # database
            if service_connector_registry.is_registered(
                existing_connector.connector_type
            ):
                connector_type = (
                    service_connector_registry.get_service_connector_type(
                        existing_connector.connector_type
                    )
                )
                # We need the auth method to be set to be able to validate the
                # configuration
                update.auth_method = (
                    update.auth_method or existing_connector_model.auth_method
                )
                # Validate the configuration update. If the configuration is
                # set, it is validated against the connector type schema and
                # replaces the existing configuration values
                update.validate_and_configure_resources(
                    connector_type=connector_type,
                    resource_types=update.resource_types,
                    resource_id=update.resource_id,
                    configuration=update.configuration,
                )

            secret_id = existing_connector.secret_id
            if update.configuration is not None:
                # Update secret
                secret_id = self._update_connector_secret(
                    connector_name=existing_connector.name,
                    existing_secret_id=existing_connector.secret_id,
                    secrets=update.configuration.secrets,
                    session=session,
                )

            existing_connector.update(
                connector_update=update, secret_id=secret_id
            )
            session.add(existing_connector)
            session.commit()

            connector = existing_connector.to_model(
                include_metadata=True, include_resources=True
            )
            if secret_id:
                secrets = self._get_secret_values(secret_id=secret_id)
                connector.add_secrets(secrets)

            self._populate_connector_type(connector)
            return connector

    def delete_service_connector(self, service_connector_id: UUID) -> None:
        """Deletes a service connector.

        Args:
            service_connector_id: The ID of the service connector to delete.

        Raises:
            IllegalOperationError: If the service connector is still referenced
                by one or more stack components.
        """
        with Session(self.engine) as session:
            service_connector = self._get_schema_by_id(
                resource_id=service_connector_id,
                schema_class=ServiceConnectorSchema,
                session=session,
            )

            if len(service_connector.components) > 0:
                raise IllegalOperationError(
                    f"Service connector with ID {service_connector_id} "
                    f"cannot be deleted as it is still referenced by "
                    f"{len(service_connector.components)} "
                    "stack components. Before deleting this service "
                    "connector, make sure to remove it from all stack "
                    "components."
                )
            else:
                session.delete(service_connector)

            if service_connector.secret_id:
                try:
                    self._delete_secret_schema(
                        secret_id=service_connector.secret_id,
                        session=session,
                    )
                except KeyError:
                    # If the secret doesn't exist anymore, we can ignore
                    # this error
                    pass

            session.commit()

    def _create_connector_secret(
        self,
        connector_name: str,
        secrets: Dict[str, PlainSerializedSecretStr],
        session: Session,
    ) -> Optional[UUID]:
        """Creates a new secret to store the service connector secret credentials.

        Args:
            connector_name: The name of the service connector for which to
                create a secret.
            secrets: The secret credentials to store.
            session: The session to use.

        Returns:
            The ID of the newly created secret or None, if the service connector
            does not contain any secret credentials.
        """
        if not secrets:
            return None

        # Generate a unique name for the secret
        # Replace all non-alphanumeric characters with a dash because
        # the secret name must be a valid DNS subdomain name in some
        # secrets stores
        connector_name = re.sub(r"[^a-zA-Z0-9-]", "-", connector_name)
        # Generate unique names using a random suffix until we find a name
        # that is not already in use
        while True:
            secret_name = f"connector-{connector_name}-{random_str(4)}".lower()
            existing_secrets = session.exec(
                select(SecretSchema).where(
                    SecretSchema.name == secret_name,
                )
            ).all()
            if not existing_secrets:
                try:
                    return self._create_secret_schema(
                        SecretRequest(
                            user=self._get_active_user(session=session).id,
                            name=secret_name,
                            private=False,
                            values=secrets,
                        ),
                        session=session,
                        # Hide service connector secrets from the user
                        internal=True,
                    ).id
                except KeyError:
                    # The secret already exists, try again
                    continue

    @staticmethod
    def _populate_connector_type(
        *service_connectors: ServiceConnectorResponse,
    ) -> None:
        """Populates the connector type of the given service connectors.

        If the connector type is not locally available, the connector type
        field is left as is.

        Args:
            service_connectors: The service connectors to populate.
        """
        for service_connector in service_connectors:
            if not service_connector_registry.is_registered(
                service_connector.type
            ):
                continue
            service_connector.set_connector_type(
                service_connector_registry.get_service_connector_type(
                    service_connector.type
                )
            )

    @staticmethod
    def _list_filtered_service_connectors(
        session: Session,
        query: Union[
            Select[ServiceConnectorSchema],
            SelectOfScalar[ServiceConnectorSchema],
        ],
        filter_model: ServiceConnectorFilter,
    ) -> Sequence[ServiceConnectorSchema]:
        """Refine a service connector query.

        Applies resource type and label filters to the query.

        Args:
            session: The database session.
            query: The query to filter.
            filter_model: The filter model.

        Returns:
            The filtered list of service connectors.
        """
        items: Sequence[ServiceConnectorSchema] = session.exec(query).all()

        # filter out items that don't match the resource type
        if filter_model.resource_type:
            items = [
                item
                for item in items
                if filter_model.resource_type in item.resource_types_list
            ]

        # filter out items that don't match the labels
        if filter_model.labels:
            items = [
                item for item in items if item.has_labels(filter_model.labels)
            ]

        return items

    def _update_connector_secret(
        self,
        connector_name: str,
        existing_secret_id: Optional[UUID],
        secrets: Dict[str, PlainSerializedSecretStr],
        session: Session,
    ) -> Optional[UUID]:
        """Updates the secret for a service connector.

        Args:
            connector_name: The name of the service connector for which to
                update a secret.
            existing_secret_id: The ID of the existing secret to update, if one
                exists.
            secrets: The secrets to store.
            session: The session to use.

        Returns:
            The ID of the updated secret or None, if the new service connector
            does not contain any secret credentials.
        """
        # If the new service connector does not contain any secret credentials,
        # return None
        if not secrets:
            if existing_secret_id:
                try:
                    self.delete_secret(existing_secret_id)
                except KeyError:
                    # Ignore if the secret no longer exists
                    pass
            return None

        if not existing_secret_id:
            # A secret does not exist yet, create a new one
            return self._create_connector_secret(
                connector_name=connector_name,
                secrets=secrets,
                session=session,
            )

        # Update the existing secret - we only need to update the values
        self._update_secret_values(
            secret_id=existing_secret_id,
            values={k: v.get_secret_value() for k, v in secrets.items()},
            overwrite=True,
        )
        return existing_secret_id

    def verify_service_connector_config(
        self,
        service_connector: ServiceConnectorRequest,
        list_resources: bool = True,
    ) -> ServiceConnectorResourcesModel:
        """Verifies if a service connector configuration has access to resources.

        Args:
            service_connector: The service connector configuration to verify.
            list_resources: If True, the list of all resources accessible
                through the service connector is returned.

        Returns:
            The list of resources that the service connector configuration has
            access to.
        """
        connector_instance = service_connector_registry.instantiate_connector(
            model=service_connector
        )
        return connector_instance.verify(list_resources=list_resources)

    def verify_service_connector(
        self,
        service_connector_id: UUID,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
        list_resources: bool = True,
    ) -> ServiceConnectorResourcesModel:
        """Verifies if a service connector instance has access to one or more resources.

        Args:
            service_connector_id: The ID of the service connector to verify.
            resource_type: The type of resource to verify access to.
            resource_id: The ID of the resource to verify access to.
            list_resources: If True, the list of all resources accessible
                through the service connector and matching the supplied resource
                type and ID are returned.

        Returns:
            The list of resources that the service connector has access to,
            scoped to the supplied resource type and ID, if provided.
        """
        connector = self.get_service_connector(
            service_connector_id, expand_secrets=True
        )

        connector_instance = service_connector_registry.instantiate_connector(
            model=connector
        )

        return connector_instance.verify(
            resource_type=resource_type,
            resource_id=resource_id,
            list_resources=list_resources,
        )

    def get_service_connector_client(
        self,
        service_connector_id: UUID,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
    ) -> ServiceConnectorResponse:
        """Get a service connector client for a service connector and given resource.

        Args:
            service_connector_id: The ID of the base service connector to use.
            resource_type: The type of resource to get a client for.
            resource_id: The ID of the resource to get a client for.

        Returns:
            A service connector client that can be used to access the given
            resource.
        """
        connector = self.get_service_connector(
            service_connector_id, expand_secrets=True
        )

        connector_instance = service_connector_registry.instantiate_connector(
            model=connector
        )

        # Fetch the connector client
        connector_client = connector_instance.get_connector_client(
            resource_type=resource_type,
            resource_id=resource_id,
        )

        # Return the model for the connector client
        connector = connector_client.to_response_model(
            user=connector.user,
            description=connector.description,
            labels=connector.labels,
        )

        self._populate_connector_type(connector)

        return connector

    def list_service_connector_resources(
        self,
        filter_model: ServiceConnectorFilter,
    ) -> List[ServiceConnectorResourcesModel]:
        """List resources that can be accessed by service connectors.

        Args:
            filter_model: Optional filter model to use when fetching service
                connectors.

        Returns:
            The matching list of resources that available service
            connectors have access to.
        """
        # We process the resource_id filter separately, if set, because
        # this is not a simple string comparison, but specific to every
        # connector type.
        resource_id = filter_model.resource_id
        filter_model.resource_id = None

        service_connectors = self.list_service_connectors(
            filter_model=filter_model
        ).items

        resource_list: List[ServiceConnectorResourcesModel] = []

        for connector in service_connectors:
            if not service_connector_registry.is_registered(connector.type):
                # For connectors that we can instantiate, i.e. those that have a
                # connector type available locally, we return complete
                # information about the resources that they have access to.
                #
                # For those that are not locally available, we only return
                # rudimentary information extracted from the connector model
                # without actively trying to discover the resources that they
                # have access to.

                if resource_id and connector.resource_id != resource_id:
                    # If an explicit resource ID is required, the connector
                    # has to be configured with it.
                    continue

                resources = (
                    ServiceConnectorResourcesModel.from_connector_model(
                        connector,
                        resource_type=filter_model.resource_type,
                    )
                )
                for r in resources.resources:
                    if not r.resource_ids:
                        r.error = (
                            f"The service '{connector.type}' connector type is "
                            "not available."
                        )

            else:
                try:
                    connector_instance = (
                        service_connector_registry.instantiate_connector(
                            model=connector
                        )
                    )

                    resources = connector_instance.verify(
                        resource_type=filter_model.resource_type,
                        resource_id=resource_id,
                        list_resources=True,
                    )
                except (ValueError, AuthorizationException) as e:
                    error = (
                        f"Failed to fetch {filter_model.resource_type or 'available'} "
                        f"resources from service connector {connector.name}/"
                        f"{connector.id}: {e}"
                    )
                    # Log an exception if debug logging is enabled
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.exception(error)
                    else:
                        logger.error(error)
                    continue

            resource_list.append(resources)

        return resource_list

    def list_service_connector_types(
        self,
        connector_type: Optional[str] = None,
        resource_type: Optional[str] = None,
        auth_method: Optional[str] = None,
    ) -> List[ServiceConnectorTypeModel]:
        """Get a list of service connector types.

        Args:
            connector_type: Filter by connector type.
            resource_type: Filter by resource type.
            auth_method: Filter by authentication method.

        Returns:
            List of service connector types.
        """
        return service_connector_registry.list_service_connector_types(
            connector_type=connector_type,
            resource_type=resource_type,
            auth_method=auth_method,
        )

    def get_service_connector_type(
        self,
        connector_type: str,
    ) -> ServiceConnectorTypeModel:
        """Returns the requested service connector type.

        Args:
            connector_type: the service connector type identifier.

        Returns:
            The requested service connector type.
        """
        return service_connector_registry.get_service_connector_type(
            connector_type
        )

    # ----------------------------- Stacks -----------------------------

    @track_decorator(AnalyticsEvent.REGISTERED_STACK)
    def create_stack(self, stack: StackRequest) -> StackResponse:
        """Register a full stack.

        Args:
            stack: The full stack configuration.

        Returns:
            The registered stack.

        Raises:
            ValueError: If the full stack creation fails, due to the corrupted
                input.
            Exception: If the full stack creation fails, due to unforeseen
                errors.
        """
        with Session(self.engine) as session:
            if isinstance(stack, DefaultStackRequest):
                # Set the user to None for default stacks
                stack.user = None
            else:
                self._set_request_user_id(request_model=stack, session=session)

            # For clean-up purposes, each created entity is tracked here
            service_connectors_created_ids: List[UUID] = []
            components_created_ids: List[UUID] = []

            try:
                # Validate the name of the new stack
                validate_name(stack)

                if stack.labels is None:
                    stack.labels = {}

                # Service Connectors
                service_connectors: List[ServiceConnectorResponse] = []

                orchestrator_components = stack.components[
                    StackComponentType.ORCHESTRATOR
                ]
                for orchestrator_component in orchestrator_components:
                    if isinstance(orchestrator_component, UUID):
                        orchestrator = self.get_stack_component(
                            orchestrator_component,
                            hydrate=False,
                        )
                        need_to_generate_permanent_tokens = (
                            orchestrator.flavor_name.startswith("vm_")
                        )
                    else:
                        need_to_generate_permanent_tokens = (
                            orchestrator_component.flavor.startswith("vm_")
                        )

                for connector_id_or_info in stack.service_connectors:
                    # Fetch an existing service connector
                    if isinstance(connector_id_or_info, UUID):
                        existing_service_connector = (
                            self.get_service_connector(
                                connector_id_or_info, expand_secrets=True
                            )
                        )
                        if need_to_generate_permanent_tokens:
                            if (
                                existing_service_connector.configuration.get(
                                    "generate_temporary_tokens", None
                                )
                                is not False
                            ):
                                connector_config = existing_service_connector.configuration.plain
                                connector_config[
                                    "generate_temporary_tokens"
                                ] = False
                                self.update_service_connector(
                                    existing_service_connector.id,
                                    ServiceConnectorUpdate(
                                        configuration=ServiceConnectorConfiguration(
                                            **connector_config
                                        )
                                    ),
                                )
                        service_connectors.append(
                            self.get_service_connector(
                                connector_id_or_info, expand_secrets=True
                            )
                        )
                    # Create a new service connector
                    else:
                        connector_name = stack.name
                        connector_config = connector_id_or_info.configuration
                        connector_config[
                            "generate_temporary_tokens"
                        ] = not need_to_generate_permanent_tokens

                        while True:
                            try:
                                service_connector_request = ServiceConnectorRequest(
                                    name=connector_name,
                                    connector_type=connector_id_or_info.type,
                                    auth_method=connector_id_or_info.auth_method,
                                    configuration=ServiceConnectorConfiguration(
                                        **connector_config
                                    ),
                                    labels={
                                        k: str(v)
                                        for k, v in stack.labels.items()
                                    },
                                )
                                service_connector_response = self.create_service_connector(
                                    service_connector=service_connector_request
                                )
                                service_connectors.append(
                                    service_connector_response
                                )
                                service_connectors_created_ids.append(
                                    service_connector_response.id
                                )
                                break
                            except EntityExistsError:
                                connector_name = (
                                    f"{stack.name}-{random_str(4)}".lower()
                                )
                                continue

                # Stack Components
                components_mapping: Dict[StackComponentType, List[UUID]] = (
                    defaultdict(list)
                )
                for (
                    component_type,
                    components,
                ) in stack.components.items():
                    for component_info in components:
                        # Fetch an existing component
                        if isinstance(component_info, UUID):
                            component = self.get_stack_component(
                                component_id=component_info
                            )
                        # Create a new component
                        else:
                            flavor_list = self.list_flavors(
                                flavor_filter_model=FlavorFilter(
                                    name=component_info.flavor,
                                    type=component_type,
                                )
                            )
                            if not len(flavor_list):
                                raise ValueError(
                                    f"Flavor '{component_info.flavor}' not found "
                                    f"for component type '{component_type}'."
                                )

                            flavor_model = flavor_list[0]

                            component_name = stack.name
                            while True:
                                try:
                                    component_request = ComponentRequest(
                                        name=component_name,
                                        type=component_type,
                                        flavor=component_info.flavor,
                                        configuration=component_info.configuration,
                                        labels=stack.labels,
                                    )
                                    component = self.create_stack_component(
                                        component=component_request
                                    )
                                    components_created_ids.append(component.id)
                                    break
                                except EntityExistsError:
                                    component_name = (
                                        f"{stack.name}-{random_str(4)}".lower()
                                    )
                                    continue

                            if (
                                component_info.service_connector_index
                                is not None
                            ):
                                service_connector = service_connectors[
                                    component_info.service_connector_index
                                ]

                                requirements = (
                                    flavor_model.connector_requirements
                                )

                                if not requirements:
                                    raise ValueError(
                                        f"The '{flavor_model.name}' implementation "
                                        "does not support using a service "
                                        "connector to connect to resources."
                                    )

                                if component_info.service_connector_resource_id:
                                    resource_id = component_info.service_connector_resource_id
                                else:
                                    resource_id = None
                                    resource_type = requirements.resource_type
                                    if (
                                        requirements.resource_id_attr
                                        is not None
                                    ):
                                        resource_id = (
                                            component_info.configuration.get(
                                                requirements.resource_id_attr
                                            )
                                        )

                                satisfied, msg = requirements.is_satisfied_by(
                                    connector=service_connector,
                                    component=component,
                                )

                                if not satisfied:
                                    raise ValueError(
                                        "Please pick a connector that is "
                                        "compatible with the component flavor and "
                                        "try again.."
                                    )

                                if not resource_id:
                                    if service_connector.resource_id:
                                        resource_id = (
                                            service_connector.resource_id
                                        )
                                    elif service_connector.supports_instances:
                                        raise ValueError(
                                            f"Multiple {resource_type} resources "
                                            "are available for the selected "
                                            "connector. Please use a `resource_id` "
                                            "to configure a "
                                            f"{resource_type} resource."
                                        )

                                component_update = ComponentUpdate(
                                    connector=service_connector.id,
                                    connector_resource_id=resource_id,
                                )
                                self.update_stack_component(
                                    component_id=component.id,
                                    component_update=component_update,
                                )

                        components_mapping[component_type].append(component.id)

                # Stack
                self._verify_name_uniqueness(
                    resource=stack,
                    schema=StackSchema,
                    session=session,
                )

                component_ids = (
                    [
                        component_id
                        for list_of_component_ids in components_mapping.values()
                        for component_id in list_of_component_ids
                    ]
                    if stack.components is not None
                    else []
                )
                filters = [
                    (StackComponentSchema.id == component_id)
                    for component_id in component_ids
                ]

                defined_components = session.exec(
                    select(StackComponentSchema).where(or_(*filters))
                ).all()
                new_stack_schema = StackSchema.from_request(request=stack)
                session.add(new_stack_schema)
                session.flush()

                self._add_stack_compositions(
                    stack_id=new_stack_schema.id,
                    component_ids_by_type=components_mapping,
                    session=session,
                )

                self._link_secrets_to_resource(
                    resource=new_stack_schema,
                    secrets=stack.secrets,
                    session=session,
                )
                session.commit()
                session.refresh(new_stack_schema)

                for defined_component in defined_components:
                    if (
                        defined_component.type
                        == StackComponentType.ORCHESTRATOR
                    ):
                        if defined_component.flavor not in {
                            "local",
                            "local_docker",
                        }:
                            self._update_onboarding_state(
                                completed_steps={
                                    OnboardingStep.STACK_WITH_REMOTE_ORCHESTRATOR_CREATED
                                },
                                session=session,
                            )
                    if (
                        defined_component.type
                        == StackComponentType.ARTIFACT_STORE
                    ):
                        if defined_component.flavor != "local":
                            self._update_onboarding_state(
                                completed_steps={
                                    OnboardingStep.STACK_WITH_REMOTE_ARTIFACT_STORE_CREATED
                                },
                                session=session,
                            )

                return new_stack_schema.to_model(
                    include_metadata=True, include_resources=True
                )

            except Exception:
                for component_id in components_created_ids:
                    self.delete_stack_component(component_id=component_id)
                for service_connector_id in service_connectors_created_ids:
                    self.delete_service_connector(
                        service_connector_id=service_connector_id
                    )
                logger.error(
                    "Stack creation has failed. Cleaned up the entities "
                    "that are created in the process."
                )
                raise

    def _add_stack_compositions(
        self,
        stack_id: UUID,
        component_ids_by_type: Dict[StackComponentType, List[UUID]],
        session: Session,
    ) -> None:
        """Create and persist stack composition rows for a stack.

        Args:
            stack_id: The ID of the stack the compositions belong to.
            component_ids_by_type: Ordered component IDs grouped by type. The
                first component ID of each type becomes the default.
            session: The session in which to persist the rows.
        """
        for component_type, component_ids in component_ids_by_type.items():
            default_component_id = component_ids[0] if component_ids else None

            for component_id in component_ids:
                session.add(
                    StackCompositionSchema(
                        stack_id=stack_id,
                        component_id=component_id,
                        default_for_type=(
                            component_type.value
                            if component_id == default_component_id
                            else None
                        ),
                    )
                )

    def get_stack(self, stack_id: UUID, hydrate: bool = True) -> StackResponse:
        """Get a stack by its unique ID.

        Args:
            stack_id: The ID of the stack to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The stack with the given ID.
        """
        with Session(self.engine) as session:
            stack = self._get_schema_by_id(
                resource_id=stack_id,
                schema_class=StackSchema,
                session=session,
            )
            return stack.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_stacks(
        self,
        stack_filter_model: StackFilter,
        hydrate: bool = False,
    ) -> Page[StackResponse]:
        """List all stacks matching the given filter criteria.

        Args:
            stack_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all stacks matching the filter criteria.
        """
        with Session(self.engine) as session:
            query = select(StackSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=StackSchema,
                filter_model=stack_filter_model,
                hydrate=hydrate,
            )

    @track_decorator(AnalyticsEvent.UPDATED_STACK)
    def update_stack(
        self, stack_id: UUID, stack_update: StackUpdate
    ) -> StackResponse:
        """Update a stack.

        Args:
            stack_id: The ID of the stack update.
            stack_update: The update request on the stack.

        Returns:
            The updated stack.

        Raises:
            IllegalOperationError: if the stack is a default stack.
        """
        with Session(self.engine) as session:
            existing_stack = self._get_schema_by_id(
                resource_id=stack_id,
                schema_class=StackSchema,
                session=session,
            )
            if existing_stack.name == DEFAULT_STACK_AND_COMPONENT_NAME:
                raise IllegalOperationError(
                    "The default stack cannot be modified."
                )
            # In case of a renaming update, make sure no stack already exists
            # with that name
            self._verify_name_uniqueness(
                resource=stack_update,
                schema=existing_stack,
                session=session,
            )

            existing_stack.update(stack_update=stack_update)

            if stack_update.components is not None:
                component_ids_by_type: Dict[StackComponentType, List[UUID]] = (
                    defaultdict(list)
                )

                for (
                    component_type,
                    list_of_component_ids,
                ) in stack_update.components.items():
                    for component_id in list_of_component_ids:
                        self._get_reference_schema_by_id(
                            resource=existing_stack,
                            reference_schema=StackComponentSchema,
                            reference_id=component_id,
                            session=session,
                            reference_type=f"{str(component_type)} stack component",
                        )
                    component_ids_by_type[component_type] = list(
                        list_of_component_ids
                    )

                session.execute(
                    delete(StackCompositionSchema).where(
                        col(StackCompositionSchema.stack_id)
                        == existing_stack.id
                    )
                )

                self._add_stack_compositions(
                    stack_id=existing_stack.id,
                    component_ids_by_type=component_ids_by_type,
                    session=session,
                )

            self._link_secrets_to_resource(
                resource=existing_stack,
                secrets=stack_update.add_secrets,
                session=session,
            )
            self._unlink_secrets_from_resource(
                resource=existing_stack,
                secrets=stack_update.remove_secrets,
                session=session,
            )

            session.add(existing_stack)
            session.commit()
            session.refresh(existing_stack)

            return existing_stack.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_stack(self, stack_id: UUID) -> None:
        """Delete a stack.

        Args:
            stack_id: The ID of the stack to delete.

        Raises:
            IllegalOperationError: if the stack is a default stack.
        """
        with Session(self.engine) as session:
            stack = self._get_schema_by_id(
                resource_id=stack_id,
                schema_class=StackSchema,
                session=session,
            )
            if stack.name == DEFAULT_STACK_AND_COMPONENT_NAME:
                raise IllegalOperationError(
                    "The default stack cannot be deleted."
                )
            session.delete(stack)
            session.commit()

    def count_stacks(self, filter_model: Optional[StackFilter]) -> int:
        """Count all stacks.

        Args:
            filter_model: The filter model to filter the stacks.

        Returns:
            The number of stacks.
        """
        return self._count_entity(
            schema=StackSchema, filter_model=filter_model
        )

    def _create_default_stack(
        self,
    ) -> StackResponse:
        """Create the default stack components and stack.

        The default stack contains a local orchestrator and a local artifact
        store.

        Returns:
            The model of the created default stack.
        """
        with analytics_disabler():
            logger.info("Creating default stack...")
            orchestrator = self.create_stack_component(
                # Use `DefaultComponentRequest` instead of
                # `ComponentRequest` here to force the `create_stack_component`
                # call to use `None` for the user, meaning the orchestrator
                # is owned by the server, which for RBAC indicates that
                # everyone can read it
                component=DefaultComponentRequest(
                    name=DEFAULT_STACK_AND_COMPONENT_NAME,
                    type=StackComponentType.ORCHESTRATOR,
                    flavor="local",
                    configuration={},
                ),
            )

            deployer = self.create_stack_component(
                # Use `DefaultComponentRequest` instead of
                # `ComponentRequest` here to force the `create_stack_component`
                # call to use `None` for the user, meaning the orchestrator
                # is owned by the server, which for RBAC indicates that
                # everyone can read it
                component=DefaultComponentRequest(
                    name=DEFAULT_STACK_AND_COMPONENT_NAME,
                    type=StackComponentType.DEPLOYER,
                    flavor="local",
                    configuration={},
                ),
            )

            artifact_store = self.create_stack_component(
                # Use `DefaultComponentRequest` instead of
                # `ComponentRequest` here to force the `create_stack_component`
                # call to use `None` for the user, meaning the artifact store
                # is owned by the server, which for RBAC indicates that everyone
                # can read it
                component=DefaultComponentRequest(
                    name=DEFAULT_STACK_AND_COMPONENT_NAME,
                    type=StackComponentType.ARTIFACT_STORE,
                    flavor="local",
                    configuration={},
                ),
            )

            components = {
                c.type: [c.id]
                for c in [orchestrator, deployer, artifact_store]
            }

            # Use `DefaultStackRequest` instead of `StackRequest` here to force
            # the `create_stack` call to use `None` for the user, meaning the
            # stack is owned by the server, which for RBAC indicates that
            # everyone can read it
            stack = DefaultStackRequest(
                name=DEFAULT_STACK_AND_COMPONENT_NAME,
                components=components,
            )
            return self.create_stack(stack=stack)

    def _get_or_create_default_stack(
        self,
    ) -> StackResponse:
        """Get or create the default stack if it doesn't exist.

        Returns:
            The default stack.
        """
        try:
            return self._get_default_stack()
        except KeyError:
            return self._create_default_stack()

    # ---------------- Stack deployments-----------------

    def get_stack_deployment_info(
        self,
        provider: StackDeploymentProvider,
    ) -> StackDeploymentInfo:
        """Get information about a stack deployment provider.

        Args:
            provider: The stack deployment provider.

        Returns:
            Information about the stack deployment provider.

        Raises:
            NotImplementedError: Stack deployments are not supported by the
                local ZenML deployment.
        """
        raise NotImplementedError(
            "Stack deployments are not supported by local ZenML deployments."
        )

    def get_stack_deployment_config(
        self,
        provider: StackDeploymentProvider,
        stack_name: str,
        location: Optional[str] = None,
    ) -> StackDeploymentConfig:
        """Return the cloud provider console URL and configuration needed to deploy the ZenML stack.

        Args:
            provider: The stack deployment provider.
            stack_name: The name of the stack.
            location: The location where the stack should be deployed.

        Returns:
            The stack deployment configuration.

        Raises:
            NotImplementedError: Stack deployments are not supported by the
                local ZenML deployment.
        """
        raise NotImplementedError(
            "Stack deployments are not supported by local ZenML deployments."
        )

    def get_stack_deployment_stack(
        self,
        provider: StackDeploymentProvider,
        stack_name: str,
        location: Optional[str] = None,
        date_start: Optional[datetime] = None,
    ) -> Optional[DeployedStack]:
        """Return a matching ZenML stack that was deployed and registered.

        Args:
            provider: The stack deployment provider.
            stack_name: The name of the stack.
            location: The location where the stack should be deployed.
            date_start: The date when the deployment started.

        Returns:
            The deployed stack or None if no matching stack was found.

        Raises:
            NotImplementedError: Stack deployments are not supported by the
                local ZenML deployment.
        """
        raise NotImplementedError(
            "Stack deployments are not supported by local ZenML deployments."
        )

    @staticmethod
    def _validate_reclaim_tolerance_for_resource_request(
        resource_settings: "ResourceSettings",
        runtime: StepRuntime,
        heartbeat_enabled: bool,
        step_name: str,
    ) -> None:
        """Validate that reclaim tolerance matches runtime capabilities.

        Args:
            resource_settings: Resource settings from the step configuration.
            runtime: Resolved dynamic step runtime.
            heartbeat_enabled: Whether heartbeat is enabled for the step run.
            step_name: Step name used in error messages.

        Raises:
            IllegalOperationError: If the reclaim tolerance cannot be honored.
        """
        reclaim_tolerance = resource_settings.effective_reclaim_tolerance(
            runtime
        )
        if reclaim_tolerance == ResourceRequestReclaimTolerance.NONE:
            return

        if (
            resource_settings.reclaim_tolerance_explicitly_set
            and runtime == StepRuntime.INLINE
        ):
            raise IllegalOperationError(
                f"Step `{step_name}` is configured with reclaim tolerance "
                f"`{resource_settings.reclaim_tolerance}` but will run inline. "
                "Inline dynamic steps are not reclaimable. Configure the step "
                "to run isolated or set reclaim tolerance to `none`."
            )

        if (
            resource_settings.reclaim_tolerance_explicitly_set
            and not heartbeat_enabled
        ):
            raise IllegalOperationError(
                f"Step `{step_name}` is configured with reclaim tolerance "
                f"`{reclaim_tolerance}` but heartbeat is disabled. Enable "
                "heartbeat or set reclaim tolerance to `none`."
            )

    def _renew_step_resource_request_from_heartbeat(
        self,
        session: Session,
        step_run: StepRunSchema,
        heartbeat_liveness_timeout_seconds: int | None = None,
    ) -> ExecutionStatus:
        """Renew the step resource request lease during heartbeat.

        Args:
            session: Active database session.
            step_run: Step run schema receiving the heartbeat.
            heartbeat_liveness_timeout_seconds: Optional number of seconds the
                server should wait for another heartbeat before considering the
                heartbeat client dead.

        Returns:
            The status that should be returned to the heartbeat caller.
        """
        step_status = ExecutionStatus(step_run.status)
        if (
            not self.resource_pools_enabled
            or step_run.resource_request_id is None
            or step_run.heartbeat_threshold is None
        ):
            return step_status

        if heartbeat_liveness_timeout_seconds is None:
            lease_duration = timedelta(minutes=step_run.heartbeat_threshold)
        else:
            lease_duration = timedelta(
                seconds=heartbeat_liveness_timeout_seconds
            )

        try:
            request = self.resource_pools.renew_resource_request(
                step_run.resource_request_id,
                ResourceRequestRenewalRequest(
                    lease_expires_at=utc_now() + lease_duration,
                    runtime_state=ResourceRequestRuntimeState.RUNNING,
                ),
            )
        except KeyError:
            logger.warning(
                "Resource request `%s` for step `%s` no longer exists. "
                "Cancelling the step run.",
                step_run.resource_request_id,
                step_run.name,
            )
            request_status = ResourceRequestStatus.CANCELLED
        except Exception as e:
            logger.warning(
                "Failed to renew resource request `%s` for step `%s`: %s",
                step_run.resource_request_id,
                step_run.name,
                e,
            )
            return step_status
        else:
            request_status = request.status

        if request_status in {
            ResourceRequestStatus.PREEMPTING,
            ResourceRequestStatus.PREEMPTED,
            ResourceRequestStatus.CANCELLED,
            ResourceRequestStatus.REJECTED,
            ResourceRequestStatus.RELEASED,
            ResourceRequestStatus.EXPIRED,
        }:
            if not step_status.is_finished:
                step_run.status = ExecutionStatus.CANCELLING.value
                session.add(step_run)
                session.commit()
            return ExecutionStatus.CANCELLING

        return step_status

    # ----------------------------- Step runs -----------------------------

    def create_run_step(self, step_run: StepRunRequest) -> StepRunResponse:
        """Creates a step run.

        Args:
            step_run: The step run to create.

        Returns:
            The created step run.

        Raises:
            EntityExistsError: If the step run already exists or a log entry
                with the same source already exists within the scope of the
                same step.
            IllegalOperationError: If the pipeline run is stopped or stopping.
        """
        self._verify_step_status_transition(
            current_status=None, new_status=step_run.status
        )

        with Session(self.engine) as session:
            self._set_request_user_id(request_model=step_run, session=session)

            # Check if the pipeline run exists
            run = self._get_reference_schema_by_id(
                resource=step_run,
                reference_schema=PipelineRunSchema,
                reference_id=step_run.pipeline_run_id,
                session=session,
            )

            # Validate pipeline status before creating step
            if run.status in [
                ExecutionStatus.STOPPING,
                ExecutionStatus.STOPPED,
            ]:
                raise IllegalOperationError(
                    f"Cannot create step '{step_run.name}' for pipeline in "
                    f"{run.status} state. Pipeline run ID: {step_run.pipeline_run_id}"
                )

            if run.status == ExecutionStatus.FAILED:
                execution_mode = run.get_execution_mode()

                if execution_mode != ExecutionMode.CONTINUE_ON_FAILURE:
                    raise IllegalOperationError(
                        f"Cannot create step '{step_run.name}' for the run '{run.name}' "
                        "because the run is in a FAILED state and the execution "
                        f"mode is {execution_mode}."
                    )

            self._get_reference_schema_by_id(
                resource=step_run,
                reference_schema=StepRunSchema,
                reference_id=step_run.original_step_run_id,
                session=session,
                reference_type="original step run",
            )
            if run.snapshot and run.snapshot.pipeline_configuration_payload_id:
                # The payload relationship never loads lazily.
                session.refresh(
                    run.snapshot,
                    attribute_names=["pipeline_configuration_payload"],
                )
            pipeline_configuration = run.get_pipeline_configuration()
            step_config = (
                step_run.dynamic_config
                or run.get_step_configuration(
                    step_name=step_run.name,
                    pipeline_configuration=pipeline_configuration,
                )
            )
            dynamic_configuration: Optional[StepConfigurationSchema] = None
            resolved_step_config = step_config
            if step_run.dynamic_config:
                if not run.snapshot or not run.snapshot.is_dynamic:
                    raise IllegalOperationError(
                        "Dynamic step configurations are not allowed for "
                        "static pipelines."
                    )

                dynamic_configuration = StepConfigurationSchema(
                    index=0,
                    name=step_run.name,
                    # Don't include the merged config in the step
                    # configurations, we reconstruct it in the `to_model` method
                    # using the pipeline configuration.
                    config=step_run.dynamic_config.model_dump_json(
                        exclude={"config"}
                    ),
                )
                # Resolved like reads resolve it, so that the values copied
                # below match what reads would compute. Before its payload is
                # referenced, so that this reads the inline value.
                resolved_step_config = dynamic_configuration.to_step(
                    pipeline_configuration,
                    exclude_hook_sources=run.snapshot.is_dynamic,
                )
            resource_runtime: Optional[StepRuntime] = None
            resource_request_heartbeat_enabled: Optional[bool] = None
            if (
                self.resource_pools_enabled
                and step_run.status
                in {
                    ExecutionStatus.INITIALIZING,
                    ExecutionStatus.PROVISIONING,
                    ExecutionStatus.RUNNING,
                }
                and step_run.resource_requester
            ):
                resource_settings = step_config.config.resource_settings
                resource_runtime = (
                    step_run.resource_request_runtime or StepRuntime.ISOLATED
                )
                resource_request_heartbeat_enabled = (
                    step_config.spec.enable_heartbeat and run.enable_heartbeat
                )
                self._validate_reclaim_tolerance_for_resource_request(
                    resource_settings=resource_settings,
                    runtime=resource_runtime,
                    heartbeat_enabled=resource_request_heartbeat_enabled,
                    step_name=step_run.name,
                )

            # Release the read locks of the previous two queries before we
            # try to acquire more exclusive locks
            session.commit()
            # While the session holds no transaction, see `_store_payloads`.
            payload_ids = self._store_new_payloads(
                [
                    PayloadValue(text=text)
                    for text in (step_run.source_code, step_run.docstring)
                    if text is not None
                ]
                + (
                    get_inline_payload_values(dynamic_configuration)
                    if dynamic_configuration
                    else []
                )
            )

            # Acquire exclusive lock on the snapshot and run to prevent
            # deadlocks during insertion
            assert run.snapshot_id
            session.exec(
                select(PipelineSnapshotSchema.id)
                .with_for_update()
                .where(PipelineSnapshotSchema.id == run.snapshot_id)
            )
            session.exec(
                select(PipelineRunSchema.id)
                .with_for_update()
                .where(PipelineRunSchema.id == step_run.pipeline_run_id)
            )

            existing_step_runs = session.exec(
                select(StepRunSchema)
                .options(
                    load_only(
                        jl_arg(StepRunSchema.status),
                        jl_arg(StepRunSchema.model_version_id),
                    )
                )
                .where(
                    col(StepRunSchema.pipeline_run_id)
                    == step_run.pipeline_run_id
                )
                .where(col(StepRunSchema.name) == step_run.name)
                .order_by(desc(StepRunSchema.version))
            ).all()

            if any(
                ExecutionStatus(sr.status).is_successful
                for sr in existing_step_runs
            ):
                # This step already completed successfully
                raise EntityExistsError(
                    f"Unable to create step `{step_run.name}`: A successful "
                    f"step with this name already exists in the pipeline run "
                    f"with ID '{step_run.pipeline_run_id}'."
                )

            retry_config = step_config.config.retry
            max_retries = retry_config.max_retries if retry_config else 0

            if len(existing_step_runs) > max_retries:
                raise EntityExistsError(
                    f"Unable to create step `{step_run.name}`: The step has "
                    f"exceeded the maximum number of retries."
                )

            if existing_step_runs:
                # Update all existing step runs to retried.
                # TODO: Once we have the health check, this should probably also
                # cancel the existing step runs in case they're still running?
                session.execute(
                    update(StepRunSchema)
                    .where(
                        col(StepRunSchema.pipeline_run_id)
                        == step_run.pipeline_run_id
                    )
                    .where(col(StepRunSchema.name) == step_run.name)
                    .values(
                        status=ExecutionStatus.RETRIED.value,
                        end_time=func.coalesce(
                            StepRunSchema.end_time,
                            func.now(),
                        ),
                    )
                )

            is_retriable = len(existing_step_runs) < max_retries
            if is_retriable and step_run.status == ExecutionStatus.FAILED:
                # This step will be retried by the orchestrator, so we
                # set its status accordingly.
                step_run.status = ExecutionStatus.RETRYING

            step_schema = StepRunSchema.from_request(
                step_run,
                snapshot_id=run.snapshot_id,
                version=len(existing_step_runs) + 1,
                # TODO: This isn't actually guaranteed to be correct, how
                # do we handle these cases? E.g. if the step on kubernetes
                # is retried during startup, it will not actually create X
                # step runs. Or if it doesn't reach the point in code where
                # the step run is created.
                is_retriable=is_retriable,
            )

            # cached top-level heartbeat config property (for fast validation).
            step_schema.heartbeat_threshold = (
                step_config.config.heartbeat_healthy_threshold
                if step_config.spec.enable_heartbeat and run.enable_heartbeat
                else None
            )

            reference_payloads(payload_ids, step_schema)
            session.add(step_schema)
            if dynamic_configuration:
                dynamic_configuration.step_run_id = step_schema.id
                reference_payloads(payload_ids, dynamic_configuration)
                session.add(dynamic_configuration)

            step_schema.sqlmodel_update(
                StepRunSchema.get_control_values(resolved_step_config)
            )

            try:
                session.commit()
            except IntegrityError:
                raise EntityExistsError(
                    f"Unable to create step `{step_run.name}`: A step with "
                    f"this name already exists in the pipeline run with ID "
                    f"'{step_run.pipeline_run_id}'."
                )

            # Add logs entry for the step
            if step_run.logs is not None:
                if isinstance(step_run.logs, UUID):
                    logs_schema = self._get_reference_schema_by_id(
                        resource=step_run,
                        reference_schema=LogsSchema,
                        reference_id=step_run.logs,
                        session=session,
                    )
                    self._update_logs(
                        logs_schema=logs_schema,
                        logs_update=LogsUpdate(step_run_id=step_schema.id),
                        session=session,
                    )
                else:
                    logs_request = step_run.logs
                    # We create a new logs request here because we need to make sure
                    # that the source, the run id and the step id are properly set.
                    self._create_logs(
                        logs=LogsRequest(
                            id=logs_request.id,
                            uri=logs_request.uri,
                            # If we are sending a step run request with a logs request
                            # object, we need to tie it to the same user and project.
                            project=step_run.project,
                            user=step_run.user,
                            # TODO: Remove fallback when not supporting
                            # clients <0.93.0 anymore
                            source=logs_request.source or "step",
                            artifact_store_id=logs_request.artifact_store_id,
                            log_store_id=logs_request.log_store_id,
                            step_run_id=step_schema.id,
                        ),
                        session=session,
                        verify=False,
                    )

            # If cached, attach metadata of the original step
            if (
                step_run.status
                in {ExecutionStatus.CACHED, ExecutionStatus.SKIPPED}
                and step_run.original_step_run_id is not None
            ):
                original_metadata_links = session.exec(
                    select(RunMetadataResourceSchema)
                    .where(
                        RunMetadataResourceSchema.run_metadata_id
                        == RunMetadataSchema.id
                    )
                    .where(
                        RunMetadataResourceSchema.resource_id
                        == step_run.original_step_run_id
                    )
                    .where(
                        RunMetadataResourceSchema.resource_type
                        == MetadataResourceTypes.STEP_RUN
                    )
                    .where(
                        RunMetadataSchema.publisher_step_id
                        == step_run.original_step_run_id
                    )
                ).all()

                # Create new links in a batch
                new_links = [
                    RunMetadataResourceSchema(
                        resource_id=step_schema.id,
                        resource_type=link.resource_type,
                        run_metadata_id=link.run_metadata_id,
                    )
                    for link in original_metadata_links
                ]

                if new_links:
                    session.add_all(new_links)
                    session.commit()
                    session.refresh(step_schema, ["run_metadata"])

            if step_run.status in {
                ExecutionStatus.CACHED,
                ExecutionStatus.SKIPPED,
            }:
                from zenml.utils.tag_utils import Tag

                cascading_tags = [
                    tag
                    for tag in pipeline_configuration.tags or []
                    if isinstance(tag, Tag) and tag.cascade
                ]

                if cascading_tags:
                    output_artifact_ids = [
                        id for ids in step_run.outputs.values() for id in ids
                    ]
                    output_artifacts = list(
                        session.exec(
                            select(ArtifactVersionSchema).where(
                                col(ArtifactVersionSchema.id).in_(
                                    output_artifact_ids
                                )
                            )
                        ).all()
                    )
                    self._attach_tags_to_resources(
                        cascading_tags,
                        resources=output_artifacts,
                        session=session,
                    )

            session.commit()

            for upstream_step in step_config.spec.upstream_steps:
                self._set_run_step_parent_step(
                    child_step_run=step_schema,
                    parent_step_name=upstream_step,
                    session=session,
                )

            # Save input artifact IDs into the database.
            for input_name, artifact_version_ids in step_run.inputs.items():
                for i, artifact_version_id in enumerate(artifact_version_ids):
                    index = None
                    chunk_index = None
                    chunk_size = None

                    if step_run.original_step_run_id:
                        # This is a cached step run, for which the input
                        # artifacts might include manually loaded artifacts
                        # which can not be inferred from the step config. In
                        # this case, we check the input type of the artifact
                        # for the original step run.
                        input_artifact = self._get_step_run_input_artifact_from_cached_step_run(
                            input_name=input_name,
                            artifact_version_id=artifact_version_id,
                            cached_step_run_id=step_run.original_step_run_id,
                            session=session,
                        )
                        input_type = StepRunInputArtifactType(
                            input_artifact.type
                        )
                        index = input_artifact.input_index
                        chunk_index = input_artifact.chunk_index
                        chunk_size = input_artifact.chunk_size
                    else:
                        # This is a non-cached step run, which means all input
                        # artifacts we receive at creation time are inputs that
                        # are defined in the step config.
                        input_overrides = set(
                            pipeline_configuration.get_invocation_input_overrides(
                                invocation_id=step_run.name,
                                step_name=step_config.config.name,
                            )
                        )
                        input_type = self._get_step_run_input_type_from_config(
                            input_name=input_name,
                            step_config=step_config.config,
                            step_spec=step_config.spec,
                            input_overrides=input_overrides,
                        )

                        if input_type == StepRunInputArtifactType.STEP_OUTPUT:
                            index = i
                            input_spec = step_config.spec.normalized_inputs[
                                input_name
                            ][i]
                            chunk_index = input_spec.chunk_index
                            chunk_size = input_spec.chunk_size

                    self._set_run_step_input_artifact(
                        step_run=step_schema,
                        artifact_version_id=artifact_version_id,
                        name=input_name,
                        input_type=input_type,
                        session=session,
                        index=index,
                        chunk_index=chunk_index,
                        chunk_size=chunk_size,
                    )

            # Save output artifact IDs into the database.
            for name, artifact_version_ids in step_run.outputs.items():
                for artifact_version_id in artifact_version_ids:
                    self._set_run_step_output_artifact(
                        step_run=step_schema,
                        artifact_version_id=artifact_version_id,
                        name=name,
                        session=session,
                    )

            session.commit()

            if step_run.status != ExecutionStatus.RUNNING:
                self._update_pipeline_run_status(
                    pipeline_run_id=step_run.pipeline_run_id, session=session
                )

            session.commit()
            session.refresh(
                step_schema, ["input_artifacts", "output_artifacts"]
            )

            if existing_step_runs:
                model_version_id = existing_step_runs[-1].model_version_id
            else:
                model_version_id = self._get_or_create_model_version_for_run(
                    step_schema, config=resolved_step_config.config
                )

            if model_version_id:
                step_schema.model_version_id = model_version_id
                session.add(step_schema)
                session.commit()

                self.create_model_version_pipeline_run_link(
                    ModelVersionPipelineRunRequest(
                        model_version=model_version_id,
                        pipeline_run=step_schema.pipeline_run_id,
                    )
                )
                session.refresh(step_schema)

            created_resource_request: ResourceRequestResponse | None = None
            if (
                self.resource_pools_enabled
                and step_schema.status
                in {
                    ExecutionStatus.INITIALIZING,
                    ExecutionStatus.PROVISIONING,
                    ExecutionStatus.RUNNING,
                }
                and step_run.resource_requester
            ):
                resource_settings = step_config.config.resource_settings
                resource_runtime = (
                    resource_runtime
                    or step_run.resource_request_runtime
                    or StepRuntime.ISOLATED
                )
                heartbeat_enabled = (
                    resource_request_heartbeat_enabled
                    if resource_request_heartbeat_enabled is not None
                    else step_schema.heartbeat_threshold is not None
                )
                demands = resource_settings.merged_resource_demands()

                if demands:
                    lease_expires_at = None
                    if (
                        resource_runtime == StepRuntime.ISOLATED
                        and heartbeat_enabled
                        and step_schema.heartbeat_threshold is not None
                    ):
                        lease_expires_at = utc_now() + timedelta(
                            minutes=step_schema.heartbeat_threshold
                        )

                    request = self.resource_pools.create_resource_request(
                        session,
                        ResourceRequestRequest(
                            user=step_run.user,
                            component_ids=[step_run.resource_requester],
                            step_run_id=step_schema.id,
                            demands=demands,
                            reclaim_tolerance=resource_settings.effective_reclaim_tolerance(
                                resource_runtime
                            ),
                            lease_expires_at=lease_expires_at,
                            allocation_wait_timeout_seconds=(
                                resource_settings.allocation_wait_timeout_seconds
                            ),
                        ),
                    )
                    if (
                        request.status
                        != ResourceRequestStatus.NO_MATCHING_POOL
                    ):
                        step_schema.resource_request_id = request.id
                        created_resource_request = request
                        if request.status != ResourceRequestStatus.ALLOCATED:
                            step_schema.status = ExecutionStatus.QUEUED.value
                        session.add(step_schema)
                        session.commit()

            step_schema = self._reload_for_response(session, step_schema)
            step_run_response = step_schema.to_model(
                include_metadata=True,
                include_resources=True,
                pipeline_configuration=pipeline_configuration,
            )
            if (
                created_resource_request is not None
                and step_run_response.resources is not None
            ):
                step_run_response.resources.resource_request = (
                    created_resource_request
                )
            return step_run_response

    def get_run_step(
        self, step_run_id: UUID, hydrate: bool = True
    ) -> StepRunResponse:
        """Get a step run by ID.

        Args:
            step_run_id: The ID of the step run to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The step run.
        """
        with Session(self.engine) as session:
            step_run = self._get_schema_by_id(
                resource_id=step_run_id,
                schema_class=StepRunSchema,
                session=session,
                query_options=StepRunSchema.get_query_options(
                    include_metadata=hydrate, include_resources=True
                ),
            )
            return step_run.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_run_steps(
        self,
        step_run_filter_model: StepRunFilter,
        hydrate: bool = False,
    ) -> Page[StepRunResponse]:
        """List all step runs matching the given filter criteria.

        Args:
            step_run_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all step runs matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=step_run_filter_model,
                session=session,
            )
            query = select(StepRunSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=StepRunSchema,
                filter_model=step_run_filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    # -------------------- Hook invocations --------------------

    def create_hook_invocation(
        self, hook_invocation: HookInvocationRequest
    ) -> HookInvocationResponse:
        """Create a hook invocation.

        Args:
            hook_invocation: The hook invocation to create.

        Returns:
            The created hook invocation.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=hook_invocation, session=session
            )

            # Check that the pipeline run exists.
            self._get_reference_schema_by_id(
                resource=hook_invocation,
                reference_schema=PipelineRunSchema,
                reference_id=hook_invocation.pipeline_run_id,
                session=session,
            )
            # Check that the step run exists (if set).
            self._get_reference_schema_by_id(
                resource=hook_invocation,
                reference_schema=StepRunSchema,
                reference_id=hook_invocation.step_run_id,
                session=session,
                reference_type="step run",
            )

            hook_invocation_schema = HookInvocationSchema.from_request(
                hook_invocation
            )
            session.add(hook_invocation_schema)
            session.flush()

            for (
                output_name,
                artifact_version_ids,
            ) in hook_invocation.outputs.items():
                for artifact_version_id in artifact_version_ids:
                    self._set_hook_invocation_output_artifact(
                        hook_invocation=hook_invocation_schema,
                        artifact_version_id=artifact_version_id,
                        name=output_name,
                        session=session,
                    )

            if hook_invocation.logs_id is not None:
                logs_schema = session.get(LogsSchema, hook_invocation.logs_id)
                if logs_schema is not None:
                    logs_schema.hook_invocation_id = hook_invocation_schema.id
                    session.add(logs_schema)

            session.commit()
            session.refresh(hook_invocation_schema)
            return hook_invocation_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def get_hook_invocation(
        self, hook_invocation_id: UUID, hydrate: bool = True
    ) -> HookInvocationResponse:
        """Get a hook invocation by ID.

        Args:
            hook_invocation_id: The ID of the hook invocation to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The hook invocation.
        """
        with Session(self.engine) as session:
            hook_invocation = self._get_schema_by_id(
                resource_id=hook_invocation_id,
                schema_class=HookInvocationSchema,
                session=session,
                query_options=HookInvocationSchema.get_query_options(
                    include_metadata=hydrate, include_resources=True
                ),
            )
            return hook_invocation.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_hook_invocations(
        self,
        hook_invocation_filter_model: HookInvocationFilter,
        hydrate: bool = False,
    ) -> Page[HookInvocationResponse]:
        """List all hook invocations matching the given filter criteria.

        Args:
            hook_invocation_filter_model: All filter parameters including
                pagination params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all hook invocations matching the filter criteria.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=hook_invocation_filter_model,
                session=session,
            )
            query = select(HookInvocationSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=HookInvocationSchema,
                filter_model=hook_invocation_filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    def delete_hook_invocation(self, hook_invocation_id: UUID) -> None:
        """Delete a hook invocation.

        Args:
            hook_invocation_id: The ID of the hook invocation to delete.
        """
        with Session(self.engine) as session:
            hook_invocation = self._get_schema_by_id(
                resource_id=hook_invocation_id,
                schema_class=HookInvocationSchema,
                session=session,
            )
            # Deleting the hook invocation cascades to its output artifact
            # links, but leaves the linked artifact versions in place.
            session.delete(hook_invocation)
            session.commit()

    def _set_hook_invocation_output_artifact(
        self,
        hook_invocation: HookInvocationSchema,
        artifact_version_id: UUID,
        name: str,
        session: Session,
    ) -> None:
        """Links an artifact version as an output of a hook invocation.

        Args:
            hook_invocation: The hook invocation.
            artifact_version_id: The ID of the artifact version.
            name: The name of the output in the hook invocation.
            session: The database session to use.
        """
        # Check if the artifact version exists.
        self._get_reference_schema_by_id(
            resource=hook_invocation,
            reference_schema=ArtifactVersionSchema,
            reference_id=artifact_version_id,
            session=session,
            reference_type="output artifact",
        )

        # No need to check for an existing link. The hook invocation is created
        # with a fresh ID in the same transaction, so no link can pre-exist, and
        # the composite primary key prevents duplicates. If we ever allow
        # updating the outputs of hook invocations, we'll need to add a check
        # here.
        session.add(
            HookInvocationOutputArtifactSchema(
                hook_invocation_id=hook_invocation.id,
                artifact_version_id=artifact_version_id,
                name=name,
            )
        )

    def update_step_heartbeat(
        self,
        step_run_id: UUID,
        heartbeat_liveness_timeout_seconds: int | None = None,
    ) -> StepHeartbeatResponse:
        """Updates a step run heartbeat value.

        Lightweight function for fast updates as heartbeats may be received at bulk.

        Args:
            step_run_id: ID of the step run.
            heartbeat_liveness_timeout_seconds: Optional number of seconds the
                server should wait for another heartbeat before considering the
                heartbeat client dead.

        Returns:
            Step heartbeat response (minimal info, id, status & latest_heartbeat).
        """
        with Session(self.engine) as session:
            existing_step_run = self._get_schema_by_id(
                resource_id=step_run_id,
                schema_class=StepRunSchema,
                session=session,
            )

            existing_step_run.latest_heartbeat = datetime.now(timezone.utc)

            session.commit()
            session.refresh(existing_step_run)
            heartbeat_status = (
                self._renew_step_resource_request_from_heartbeat(
                    session=session,
                    step_run=existing_step_run,
                    heartbeat_liveness_timeout_seconds=(
                        heartbeat_liveness_timeout_seconds
                    ),
                )
            )

            return StepHeartbeatResponse(
                id=existing_step_run.id,
                status=heartbeat_status,
                latest_heartbeat=existing_step_run.latest_heartbeat,
                heartbeat_enabled=existing_step_run.heartbeat_threshold
                is not None,
            )

    def validate_and_update_heartbeat(
        self,
        step_run_id: UUID,
        token_run_id: UUID | None = None,
        token_schedule_id: UUID | None = None,
        heartbeat_liveness_timeout_seconds: int | None = None,
    ) -> StepHeartbeatResponse:
        """Updates & Validates a step run heartbeat value.

        Lightweight function for fast updates as heartbeats may be received at bulk.

        Args:
            step_run_id: ID of the step run.
            token_run_id: Pipeline run id of the auth context
            token_schedule_id: Schedule id of the auth context
            heartbeat_liveness_timeout_seconds: Optional number of seconds the
                server should wait for another heartbeat before considering the
                heartbeat client dead.

        Returns:
            Step heartbeat response (minimal info, id, status & latest_heartbeat).

        Raises:
            AuthorizationException: If token identifiers do not much step information.
            IllegalOperationError: If update heartbeat is called for a finished step.
        """
        with Session(self.engine) as session:
            step_run = self._get_schema_by_id(
                resource_id=step_run_id,
                schema_class=StepRunSchema,
                session=session,
            )

            if ExecutionStatus(step_run.status).is_finished:
                raise IllegalOperationError(
                    "Can not update heartbeat for finished steps."
                )

            run = self._get_schema_by_id(
                resource_id=step_run.pipeline_run_id,
                schema_class=PipelineRunSchema,
                session=session,
            )

            if token_run_id:
                if step_run.pipeline_run_id != token_run_id:
                    raise AuthorizationException(
                        f"Authentication token provided is invalid for step: {step_run_id}"
                    )
            elif token_schedule_id:
                if not (run.schedule_id == token_schedule_id):
                    raise AuthorizationException(
                        f"Authentication token provided is invalid for step: {step_run_id}"
                    )
            else:
                # un-scoped token. Soon to-be-deprecated, we will ignore validation temporarily.
                pass

            latest_heartbeat = datetime.now(timezone.utc)
            step_run.latest_heartbeat = latest_heartbeat
            session.commit()
            heartbeat_status = (
                self._renew_step_resource_request_from_heartbeat(
                    session=session,
                    step_run=step_run,
                    heartbeat_liveness_timeout_seconds=(
                        heartbeat_liveness_timeout_seconds
                    ),
                )
            )

            return StepHeartbeatResponse(
                id=step_run_id,
                status=heartbeat_status,
                latest_heartbeat=latest_heartbeat,
                heartbeat_enabled=step_run.heartbeat_threshold is not None,
                pipeline_run_status=ExecutionStatus(run.status),
            )

    def update_run_step(
        self,
        step_run_id: UUID,
        step_run_update: StepRunUpdate,
    ) -> StepRunResponse:
        """Updates a step run.

        Args:
            step_run_id: The ID of the step to update.
            step_run_update: The update to be applied to the step.

        Returns:
            The updated step run.
        """
        with Session(self.engine) as session:
            # Check if the step exists
            existing_step_run = self._get_schema_by_id(
                resource_id=step_run_id,
                schema_class=StepRunSchema,
                session=session,
            )

            if step_run_update.status:
                self._verify_step_status_transition(
                    current_status=ExecutionStatus(existing_step_run.status),
                    new_status=step_run_update.status,
                )

            if step_run_update.status in {
                ExecutionStatus.FAILED,
                ExecutionStatus.CANCELLED,
            }:
                # A step that is already `RETRYING` only fails again when the
                # orchestrator decided not to retry it after all, so that
                # failure is final.
                can_retry = (
                    existing_step_run.is_retriable
                    and existing_step_run.status
                    != ExecutionStatus.RETRYING.value
                )

                if can_retry:
                    run_status = ExecutionStatus(
                        session.exec(
                            select(PipelineRunSchema.status).where(
                                PipelineRunSchema.id
                                == existing_step_run.pipeline_run_id
                            )
                        ).one()
                    )
                    if run_status in {
                        ExecutionStatus.STOPPING,
                        ExecutionStatus.STOPPED,
                    }:
                        # The run is stopping, which prevents any step retries.
                        can_retry = False

                if can_retry:
                    # This step will be retried by the orchestrator, so we
                    # set its status accordingly.
                    step_run_update.status = ExecutionStatus.RETRYING

            # If the step is stopping and fails, we need to set its status to stopped.
            if (
                existing_step_run.status == ExecutionStatus.STOPPING.value
                and step_run_update.status == ExecutionStatus.FAILED
            ):
                step_run_update.status = ExecutionStatus.STOPPED

            # Update the step
            existing_step_run.update(step_run_update)
            session.add(existing_step_run)

            # Update the artifacts.
            for name, artifact_version_ids in step_run_update.outputs.items():
                for artifact_version_id in artifact_version_ids:
                    self._set_run_step_output_artifact(
                        step_run=existing_step_run,
                        artifact_version_id=artifact_version_id,
                        name=name,
                        session=session,
                    )

            # Update loaded artifacts.
            for (
                artifact_name,
                artifact_version_id,
            ) in step_run_update.loaded_artifact_versions.items():
                self._set_run_step_input_artifact(
                    step_run=existing_step_run,
                    artifact_version_id=artifact_version_id,
                    name=artifact_name,
                    input_type=StepRunInputArtifactType.MANUAL,
                    session=session,
                )
            session.commit()
            session.refresh(existing_step_run)

            execution_status = ExecutionStatus(existing_step_run.status)
            if (
                execution_status.is_finished
                or execution_status == ExecutionStatus.RETRYING
            ) and self.resource_pools_enabled:
                self.resource_pools.release_step_run_resources(
                    session, existing_step_run.id
                )

            if PipelineRunSchema.step_run_update_affects_status(
                step_run_update
            ):
                self._update_pipeline_run_status(
                    pipeline_run_id=existing_step_run.pipeline_run_id,
                    session=session,
                )

            # Add logs if specified
            if step_run_update.add_logs:
                for log_request in step_run_update.add_logs:
                    self._create_logs(
                        logs=LogsRequest(
                            id=log_request.id,
                            uri=log_request.uri,
                            # If we are sending a pipeline run request with a logs request
                            # object, we need to tie it to the same user and project.
                            project=existing_step_run.project_id,
                            user=existing_step_run.user_id,
                            # TODO: Remove fallback when not supporting
                            # clients <0.93.0 anymore
                            source=log_request.source or "step",
                            step_run_id=existing_step_run.id,
                            artifact_store_id=log_request.artifact_store_id,
                            log_store_id=log_request.log_store_id,
                        ),
                        session=session,
                        verify=False,
                    )

            existing_step_run = self._reload_for_response(
                session, existing_step_run
            )
            return existing_step_run.to_model(
                include_metadata=True, include_resources=True
            )

    def _get_step_run_input_artifact_from_cached_step_run(
        self,
        input_name: str,
        artifact_version_id: UUID,
        cached_step_run_id: UUID,
        session: Session,
    ) -> StepRunInputArtifactSchema:
        """Get the input artifact schema from a cached step run.

        Args:
            input_name: The name of the input artifact.
            artifact_version_id: The ID of the artifact version.
            cached_step_run_id: The ID of the cached step run.
            session: The database session to use.

        Raises:
            RuntimeError: If no input artifact is found for the given input
                name and artifact version ID.

        Returns:
            The input artifact schema.
        """
        query = (
            select(StepRunInputArtifactSchema)
            .where(StepRunInputArtifactSchema.name == input_name)
            .where(
                StepRunInputArtifactSchema.artifact_id == artifact_version_id
            )
            .where(StepRunInputArtifactSchema.step_id == cached_step_run_id)
        )
        result = session.exec(query).first()
        if result is None:
            raise RuntimeError(
                f"No input artifact found for input name `{input_name}`, "
                f"artifact version `{artifact_version_id}` and step run "
                f"`{cached_step_run_id}`."
            )
        return result

    def _get_step_run_input_type_from_config(
        self,
        input_name: str,
        step_config: StepConfiguration,
        step_spec: StepSpec,
        input_overrides: Set[str],
    ) -> StepRunInputArtifactType:
        """Get the input type of an artifact.

        Args:
            input_name: The name of the input artifact.
            step_config: The step config.
            step_spec: The step spec.
            input_overrides: The input overrides.

        Returns:
            The input type of the artifact.
        """
        if input_name in input_overrides:
            return StepRunInputArtifactType.OVERRIDE
        elif input_name in step_spec.normalized_inputs:
            return StepRunInputArtifactType.STEP_OUTPUT
        elif input_name in step_config.external_input_artifacts:
            return StepRunInputArtifactType.EXTERNAL
        elif (
            input_name in step_config.model_artifacts_or_metadata
            or input_name in step_config.client_lazy_loaders
        ):
            return StepRunInputArtifactType.LAZY_LOADED
        else:
            return StepRunInputArtifactType.MANUAL

    def _set_run_step_parent_step(
        self,
        child_step_run: StepRunSchema,
        parent_step_name: str,
        session: Session,
    ) -> None:
        """Sets the parent step run for a step run.

        Args:
            child_step_run: The child step run to set the parent for.
            parent_step_name: The name of the parent step run to set a child for.
            session: The database session to use.

        Raises:
            RuntimeError: If the parent step run is not found.
        """
        parent_step_run = session.exec(
            select(StepRunSchema)
            .where(StepRunSchema.name == parent_step_name)
            .where(
                StepRunSchema.pipeline_run_id == child_step_run.pipeline_run_id
            )
        ).first()
        if parent_step_run is None:
            raise RuntimeError(
                f"Parent step run `{parent_step_name}` not found for step run "
                f"`{child_step_run.name}`."
            )

        # Check if the parent step is already set.
        assignment = session.exec(
            select(StepRunParentsSchema)
            .where(StepRunParentsSchema.child_id == child_step_run.id)
            .where(StepRunParentsSchema.parent_id == parent_step_run.id)
        ).first()
        if assignment is not None:
            return

        # Save the parent step assignment in the database.
        assignment = StepRunParentsSchema(
            child_id=child_step_run.id, parent_id=parent_step_run.id
        )
        session.add(assignment)

    def _set_run_step_input_artifact(
        self,
        step_run: StepRunSchema,
        artifact_version_id: UUID,
        name: str,
        input_type: StepRunInputArtifactType,
        session: Session,
        index: Optional[int] = None,
        chunk_index: Optional[int] = None,
        chunk_size: Optional[int] = None,
    ) -> None:
        """Sets an artifact as an input of a step run.

        Args:
            step_run: The step run.
            artifact_version_id: The ID of the artifact.
            name: The name of the input in the step run.
            input_type: In which way the artifact was loaded in the step.
            session: The database session to use.
            index: The index of the input in the step run.
            chunk_index: The chunk index if this input only refers to a chunk
                of a larger artifact.
            chunk_size: The size of the chunk if this input only refers to
                a chunk of a larger artifact.
        """
        # Check if the artifact exists.
        self._get_reference_schema_by_id(
            resource=step_run,
            reference_schema=ArtifactVersionSchema,
            reference_id=artifact_version_id,
            session=session,
            reference_type="input artifact",
        )

        if input_type == StepRunInputArtifactType.MANUAL:
            # For manual inputs, we don't store if they were loaded multiple
            # times
            assignment = session.exec(
                select(StepRunInputArtifactSchema)
                .where(StepRunInputArtifactSchema.step_id == step_run.id)
                .where(
                    StepRunInputArtifactSchema.artifact_id
                    == artifact_version_id
                )
                .where(StepRunInputArtifactSchema.name == name)
            ).first()
            if assignment is not None:
                return

        assignment = StepRunInputArtifactSchema(
            step_id=step_run.id,
            artifact_id=artifact_version_id,
            name=name,
            type=input_type.value,
            input_index=index or 0,
            chunk_index=chunk_index,
            chunk_size=chunk_size,
        )
        session.add(assignment)

    def _set_run_step_output_artifact(
        self,
        step_run: StepRunSchema,
        artifact_version_id: UUID,
        name: str,
        session: Session,
    ) -> None:
        """Sets an artifact as an output of a step run.

        Args:
            step_run: The step run.
            artifact_version_id: The ID of the artifact version.
            name: The name of the output in the step run.
            session: The database session to use.
        """
        # Check if the artifact exists.
        self._get_reference_schema_by_id(
            resource=step_run,
            reference_schema=ArtifactVersionSchema,
            reference_id=artifact_version_id,
            session=session,
            reference_type="output artifact",
        )

        # Check if the output is already set.
        assignment = session.exec(
            select(StepRunOutputArtifactSchema)
            .where(StepRunOutputArtifactSchema.step_id == step_run.id)
            .where(
                StepRunOutputArtifactSchema.artifact_id == artifact_version_id
            )
        ).first()
        if assignment is not None:
            return

        # Save the output assignment in the database.
        assignment = StepRunOutputArtifactSchema(
            step_id=step_run.id,
            artifact_id=artifact_version_id,
            name=name,
        )
        session.add(assignment)

    def _update_pipeline_run_status_no_commit(
        self,
        pipeline_run_id: UUID,
        session: Session,
        requested_status: Optional[ExecutionStatus] = None,
        status_reason: Optional[str] = None,
    ) -> Tuple[bool, PipelineRunSchema, ExecutionStatus]:
        """Update a pipeline run status without committing the transaction.

        Args:
            pipeline_run_id: The ID of the pipeline run to update.
            session: The database session to use.
            requested_status: The requested status of the pipeline run.
            status_reason: The reason for the status of the pipeline run.

        Returns:
            A tuple containing whether the schema was updated, the updated
            pipeline run schema and the previous status.
        """
        pipeline_run = session.exec(
            select(PipelineRunSchema).where(
                PipelineRunSchema.id == pipeline_run_id
            )
        ).one()
        previous_status = ExecutionStatus(pipeline_run.status)
        did_update = pipeline_run.update_status(
            requested_status=requested_status, status_reason=status_reason
        )
        session.add(pipeline_run)
        return did_update, pipeline_run, previous_status

    def _update_pipeline_run_status(
        self,
        pipeline_run_id: UUID,
        session: Session,
        requested_status: Optional[ExecutionStatus] = None,
        status_reason: Optional[str] = None,
    ) -> None:
        """Updates the status of a pipeline run.

        Args:
            pipeline_run_id: The ID of the pipeline run to update.
            session: The database session to use.
            requested_status: The requested status of the pipeline run.
            status_reason: The reason for the status of the pipeline run.
        """
        # Make sure we start with a fresh transaction before locking the
        # pipeline run
        session.commit()
        did_update, pipeline_run, previous_status = (
            self._update_pipeline_run_status_no_commit(
                pipeline_run_id=pipeline_run_id,
                session=session,
                requested_status=requested_status,
                status_reason=status_reason,
            )
        )

        # Commit to release the lock on the pipeline run.
        session.commit()
        if not did_update:
            return

        new_status = ExecutionStatus(pipeline_run.status)

        if new_status != previous_status:
            dispatcher = EventDispatcher()
            if dispatcher.has_handlers():
                # Only convert to model if there are handlers to notify
                dispatcher.dispatch_event(
                    PipelineRunStatusUpdate(
                        run=pipeline_run.to_model(
                            include_metadata=False, include_resources=False
                        ),
                        previous_status=previous_status,
                    )
                )

        if new_status.is_finished and pipeline_run.end_time:
            if pipeline_run.start_time:
                duration_time = pipeline_run.end_time - pipeline_run.start_time
                duration_seconds = duration_time.total_seconds()
                start_time_str = pipeline_run.start_time.strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                )
            else:
                start_time_str = None
                duration_seconds = None

            assert pipeline_run.snapshot
            stack = pipeline_run.snapshot.stack
            assert stack
            stack_metadata = {
                str(component.type): component.flavor
                for component in stack.components
            }
            with track_handler(
                AnalyticsEvent.RUN_PIPELINE_ENDED
            ) as analytics_handler:
                analytics_handler.metadata = {
                    "project_id": pipeline_run.project_id,
                    "pipeline_run_id": pipeline_run_id,
                    "source_snapshot_id": pipeline_run.snapshot.source_snapshot_id,
                    "status": new_status,
                    "num_steps": pipeline_run.snapshot.step_count,
                    "start_time": start_time_str,
                    "end_time": pipeline_run.end_time.strftime(
                        "%Y-%m-%dT%H:%M:%S.%fZ"
                    ),
                    "duration_seconds": duration_seconds,
                    "dynamic": pipeline_run.snapshot.is_dynamic,
                    "trigger_execution": pipeline_run.trigger is not None,
                    **stack_metadata,
                }

            completed_onboarding_steps: Set[str] = {
                OnboardingStep.PIPELINE_RUN,
            }
            if stack_metadata["orchestrator"] not in {
                "local",
                "local_docker",
            }:
                completed_onboarding_steps.update(
                    {
                        OnboardingStep.PIPELINE_RUN_WITH_REMOTE_ORCHESTRATOR,
                    }
                )
            if stack_metadata["artifact_store"] != "local":
                completed_onboarding_steps.update(
                    {
                        OnboardingStep.PIPELINE_RUN_WITH_REMOTE_ARTIFACT_STORE,
                    }
                )

            self._update_onboarding_state(
                completed_steps=completed_onboarding_steps, session=session
            )

    def _verify_step_status_transition(
        self,
        current_status: Optional[ExecutionStatus],
        new_status: ExecutionStatus,
    ) -> None:
        """Verify the transition of the status of a step.

        This method should only be used to verify user-provided statuses.

        Args:
            current_status: The current status of the step run.
            new_status: The new status of the step run.

        Raises:
            IllegalOperationError: If the status transition is invalid.
        """
        if new_status in {
            ExecutionStatus.RETRYING,
            ExecutionStatus.RETRIED,
            ExecutionStatus.CANCELLING,
            ExecutionStatus.QUEUED,
        }:
            raise IllegalOperationError(
                f"Execution status `{new_status}` cannot be set manually."
            )

        if not current_status:
            return

        if current_status.is_finished:
            raise IllegalOperationError(
                "The status of finished steps can not be updated."
            )

        if current_status == ExecutionStatus.STOPPING:
            if new_status not in {
                ExecutionStatus.STOPPED,
                ExecutionStatus.FAILED,
            }:
                raise IllegalOperationError(
                    "Stopping steps can not be transitioned to status "
                    f"`{new_status}`."
                )

        if current_status == ExecutionStatus.CANCELLING:
            if new_status not in {
                ExecutionStatus.CANCELLED,
                ExecutionStatus.FAILED,
            }:
                raise IllegalOperationError(
                    "Cancelling steps can not be transitioned to status "
                    f"`{new_status}`"
                )

    # ----------------------------- Users -----------------------------

    @classmethod
    @lru_cache(maxsize=1)
    def _get_resource_references(
        cls,
    ) -> List[Tuple[Type[SQLModel], str]]:
        """Get a list of all other table columns that reference the user table.

        Given that this list doesn't change at runtime, we cache it.

        Returns:
            A list of all other table columns that reference the user table
            as a list of tuples of the form
            (<sqlmodel-schema-class>, <attribute-name>).
        """
        from zenml.zen_stores import schemas as zenml_schemas

        # Get a list of attributes that represent relationships to other
        # resources
        resource_attrs = [
            attr
            for attr in UserSchema.__sqlmodel_relationships__.keys()
            if not attr.startswith("_")
            and attr
            not in
            # These are not resources owned by the user or  are resources that
            # are deleted automatically when the user is deleted.
            ["api_keys", "auth_devices"]
        ]

        # This next part is crucial in preserving scalability: we don't fetch
        # the values of the relationship attributes, because this would
        # potentially load a huge amount of data into memory through
        # lazy-loading. Instead, we use a DB query to count resources
        # associated with the user for each individual resource attribute.

        # To create this query, we need a list of all tables and their foreign
        # keys that point to the user table.
        foreign_keys: List[Tuple[Type[SQLModel], str]] = []
        for resource_attr in resource_attrs:
            # Extract the target schema from the annotation
            annotation = UserSchema.__annotations__[resource_attr]
            if get_origin(annotation) == Mapped:  # type: ignore[comparison-overlap]
                annotation = annotation.__args__[0]

            # The annotation must be of the form
            # `typing.List[ForwardRef('<schema-class>')]`
            # We need to recover the schema class from the ForwardRef
            assert annotation._name == "List"
            assert annotation.__args__
            schema_ref = annotation.__args__[0]
            assert isinstance(schema_ref, ForwardRef)
            # We pass the zenml_schemas module as the globals dict to
            # _evaluate, because this is where the schema classes are
            # defined
            if sys.version_info >= (3, 12, 4):
                target_schema = schema_ref._evaluate(
                    vars(zenml_schemas), {}, recursive_guard=frozenset()
                )
            else:
                target_schema = schema_ref._evaluate(  # type: ignore[unused-ignore, call-arg, call-overload]
                    vars(zenml_schemas),
                    {},
                    frozenset(),  # type: ignore[unused-ignore, arg-type]
                )
            assert target_schema is not None
            assert issubclass(target_schema, SQLModel)

            # Next, we need to identify the foreign key attribute in the
            # target table
            table = UserSchema.metadata.tables[target_schema.__tablename__]
            foreign_key_attr = None
            for fk in table.foreign_keys:
                if fk.column.table.name != UserSchema.__tablename__:
                    continue
                if fk.column.name != "id":
                    continue
                assert fk.parent is not None
                foreign_key_attr = fk.parent.name
                break

            assert foreign_key_attr is not None

            foreign_keys.append((target_schema, foreign_key_attr))

        return foreign_keys

    def _account_owns_resources(
        self, account: UserSchema, session: Session
    ) -> bool:
        """Check if the account owns any resources.

        Args:
            account: The account to check.
            session: The database session to use for the query.

        Returns:
            Whether the account owns any resources.
        """
        # Get a list of all other table columns that reference the user table
        resource_attrs = self._get_resource_references()
        for schema, resource_attr in resource_attrs:
            # Check if the user owns any resources of this type
            count = (
                session.query(func.count())
                .select_from(schema)
                .where(getattr(schema, resource_attr) == account.id)
                .scalar()
            )

            if count > 0:
                logger.debug(
                    f"User {account.name} owns {count} resources of type "
                    f"{schema.__tablename__}"
                )
                return True

        return False

    def _get_default_user(self, session: Session) -> UserResponse:
        """Get the default user.

        Args:
            session: The database session to use for the query.

        Returns:
            The default user schema.
        """
        if self._default_user is None:
            default_username = os.getenv(
                ENV_ZENML_DEFAULT_USER_NAME, DEFAULT_USERNAME
            )

            self._default_user = self._get_account_schema(
                account_name_or_id=default_username,
                session=session,
                service_account=False,
            ).to_model(include_metadata=True, include_resources=True)

        return self._default_user

    def _get_active_user(
        self,
        session: Session,
    ) -> UserResponse:
        """Get the active user.

        Depending on context, this is:

        - the user that is currently authenticated, when running in the ZenML
        server
        - the default admin user, when running in the ZenML client connected
        directly to a database

        Args:
            session: The DB session to use to use for queries.

        Returns:
            The active user.

        Raises:
            RuntimeError: If no active user is found.
        """
        if handle_bool_env_var(ENV_ZENML_SERVER):
            # Running inside server
            from zenml.zen_server.utils import get_auth_context

            # If the code is running on the server, use the auth context.
            auth_context = get_auth_context()
            if auth_context is None:
                raise RuntimeError("No active user found.")

            user = auth_context.user
        else:
            user = self._get_default_user(session)

        return user

    def create_user(self, user: UserRequest) -> UserResponse:
        """Creates a new user.

        Args:
            user: User to be created.

        Returns:
            The newly created user.

        Raises:
            EntityExistsError: If a user or service account with the given name
                already exists.
        """
        with Session(self.engine) as session:
            # Check if a user account with the given name already exists
            err_msg = (
                f"Unable to create user with name '{user.name}': "
                f"Found an existing user account with this name."
            )
            try:
                self._get_account_schema(
                    user.name,
                    session=session,
                    # Filter out service accounts
                    service_account=False,
                )
                raise EntityExistsError(err_msg)
            except KeyError:
                pass

            # Create the user
            new_user = UserSchema.from_user_request(user)
            session.add(new_user)
            # on commit an IntegrityError may arise we let it bubble up
            session.commit()

            server_info = self.get_store_info()
            with AnalyticsContext() as context:
                context.user_id = new_user.id

                context.group(
                    group_id=server_info.id,
                    traits={
                        "server_id": server_info.id,
                        "version": server_info.version,
                        "deployment_type": str(server_info.deployment_type),
                        "database_type": str(server_info.database_type),
                    },
                )

            return new_user.to_model(
                include_metadata=True, include_resources=True
            )

    def get_user(
        self,
        user_name_or_id: Optional[Union[str, UUID]] = None,
        include_private: bool = False,
        hydrate: bool = True,
    ) -> UserResponse:
        """Gets a specific user, when no id is specified the active user is returned.

        Raises a KeyError in case a user with that name or id does not exist.

        For backwards-compatibility reasons, this method can also be called
        to fetch service accounts by their ID.

        Args:
            user_name_or_id: The name or ID of the user to get.
            include_private: Whether to include private user information
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The requested user, if it was found.

        Raises:
            KeyError: If the user does not exist.
        """  # noqa: DOC502
        with Session(self.engine) as session:
            if user_name_or_id is None:
                user_name_or_id = self._get_active_user(session=session).id

            # If a UUID is passed, we also allow fetching service accounts
            # with that ID.
            service_account: Optional[bool] = False
            if uuid_utils.is_valid_uuid(user_name_or_id):
                service_account = None
            user = self._get_account_schema(
                user_name_or_id,
                session=session,
                service_account=service_account,
            )

            return user.to_model(
                include_private=include_private,
                include_metadata=hydrate,
                include_resources=True,
            )

    def get_auth_user(
        self, user_name_or_id: Union[str, UUID]
    ) -> UserAuthModel:
        """Gets the auth model to a specific user.

        Args:
            user_name_or_id: The name or ID of the user to get.

        Returns:
            The requested user, if it was found.
        """
        with Session(self.engine) as session:
            user = self._get_account_schema(
                user_name_or_id, session=session, service_account=False
            )
            return UserAuthModel(
                id=user.id,
                name=user.name,
                full_name=user.full_name,
                email_opted_in=user.email_opted_in,
                active=user.active,
                created=user.created,
                updated=user.updated,
                password=user.password,
                activation_token=user.activation_token,
                is_service_account=False,
            )

    def list_users(
        self,
        user_filter_model: UserFilter,
        hydrate: bool = False,
    ) -> Page[UserResponse]:
        """List all users.

        Args:
            user_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all users.
        """
        with Session(self.engine) as session:
            query = select(UserSchema)
            paged_user: Page[UserResponse] = self.filter_and_paginate(
                session=session,
                query=query,
                table=UserSchema,
                filter_model=user_filter_model,
                hydrate=hydrate,
            )
            return paged_user

    def update_user(
        self, user_id: UUID, user_update: UserUpdate
    ) -> UserResponse:
        """Updates an existing user.

        Args:
            user_id: The id of the user to update.
            user_update: The update to be applied to the user.

        Returns:
            The updated user.

        Raises:
            IllegalOperationError: If the request tries to update the username
                for the default user account.
            EntityExistsError: If the request tries to update the username to
                a name that is already taken by another user or service account.
        """
        with Session(self.engine) as session:
            existing_user = self._get_account_schema(
                user_id, session=session, service_account=False
            )

            if (
                existing_user.is_admin is True
                and user_update.is_admin is False
            ):
                # There must be at least one admin account configured
                admin_accounts_count = session.scalar(
                    select(func.count(UserSchema.id)).where(  # type: ignore[arg-type]
                        UserSchema.is_admin == True  # noqa: E712
                    )
                )
                if admin_accounts_count == 1:
                    raise IllegalOperationError(
                        "There has to be at least one admin account configured "
                        "on your system at all times. This is the only admin "
                        "account and therefore it cannot be demoted to a "
                        "regular user account."
                    )

            if (
                user_update.name is not None
                and user_update.name != existing_user.name
            ):
                try:
                    self._get_account_schema(
                        user_update.name,
                        session=session,
                        service_account=False,
                    )
                    raise EntityExistsError(
                        f"Unable to update user account with name "
                        f"'{user_update.name}': Found an existing user "
                        "account with this name."
                    )
                except KeyError:
                    pass

            user_model = existing_user.to_model(include_metadata=True)
            survey_finished_before = (
                FINISHED_ONBOARDING_SURVEY_KEY in user_model.user_metadata
            )

            existing_user.update_user(user_update=user_update)
            session.add(existing_user)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(existing_user)
            updated_user = existing_user.to_model(
                include_metadata=True, include_resources=True
            )

            survey_finished_after = (
                FINISHED_ONBOARDING_SURVEY_KEY in updated_user.user_metadata
            )

            if not survey_finished_before and survey_finished_after:
                analytics_metadata = {
                    **updated_user.user_metadata,
                    # We need to get the email from the DB model as it is not
                    # included in the model that's returned from this method
                    "email": existing_user.email,
                    "newsletter": existing_user.email_opted_in,
                    "name": updated_user.name,
                    "full_name": updated_user.full_name,
                }
                with AnalyticsContext() as context:
                    # This method can be called from the `/users/activate`
                    # endpoint in which the auth context is not set
                    # -> We need to manually set the user ID in that case,
                    # otherwise the event will not be sent
                    if context.user_id is None:
                        context.user_id = updated_user.id

                    context.track(
                        event=AnalyticsEvent.USER_ENRICHED,
                        properties=analytics_metadata,
                    )

            return updated_user

    def delete_user(self, user_name_or_id: Union[str, UUID]) -> None:
        """Deletes a user.

        Args:
            user_name_or_id: The name or the ID of the user to delete.

        Raises:
            IllegalOperationError: If the user is the default user account or
                if the user already owns resources.
        """
        with Session(self.engine) as session:
            user = self._get_account_schema(
                user_name_or_id, session=session, service_account=False
            )
            if user.is_admin:
                # Don't allow the last admin to be deleted
                admin_accounts_count = session.scalar(
                    select(func.count(UserSchema.id)).where(  # type: ignore[arg-type]
                        UserSchema.is_admin == True  # noqa: E712
                    )
                )
                if admin_accounts_count == 1:
                    raise IllegalOperationError(
                        "There has to be at least one admin account configured "
                        "on your system. This is the only admin account and "
                        "therefore it cannot be deleted."
                    )
            if self._account_owns_resources(user, session=session):
                raise IllegalOperationError(
                    "The user account has already been used to create "
                    "other resources that it now owns and therefore cannot be "
                    "deleted. Please delete all resources owned by the user "
                    "account or consider deactivating it instead."
                )

            session.delete(user)
            session.commit()

    def _create_default_user_on_db_init(self) -> bool:
        """Check if the default user should be created on database initialization.

        We create a default admin user account with an empty password when the
        database is initialized in the following cases:

        * local ZenML client deployments: the client is not connected to a ZenML
        server, but uses the database directly.
        * server deployments that set the `auto_activate` server
        setting explicitly to `True`. This includes:
            * local ZenML server deployments: the server is deployed locally
            with `zenml login --local`
            * local ZenML docker deployments: the server is deployed locally
            with `zenml login --local --docker`

        For all other cases, or if the external authentication scheme is used,
        no default admin user is created. The user must activate the server and
        create a default admin user account the first time they visit the
        dashboard.

        Returns:
            Whether the default user should be created on database
            initialization.
        """
        if handle_bool_env_var(ENV_ZENML_SERVER):
            # Running inside server
            from zenml.zen_server.utils import server_config

            config = server_config()

            if config.auth_scheme == AuthScheme.EXTERNAL:
                # Running inside server with external auth
                return False

            if config.auto_activate:
                return True

        else:
            # Running inside client
            return True

        return False

    def _activate_server_at_initialization(self) -> bool:
        """Check if the server should be activated on database initialization.

        We activate the server when the database is initialized in the following
        cases:

        * all the cases in which the default user account is also automatically
        created on initialization (see `_create_default_user_on_db_init`)
        * when the authentication scheme is set to external

        Returns:
            Whether the server should be activated on database initialization.
        """
        if self._create_default_user_on_db_init():
            return True

        if handle_bool_env_var(ENV_ZENML_SERVER):
            # Running inside server
            from zenml.zen_server.utils import server_config

            config = server_config()

            if config.auth_scheme == AuthScheme.EXTERNAL:
                return True

        return False

    # ----------------------------- Projects -----------------------------

    @track_decorator(AnalyticsEvent.CREATED_PROJECT)
    def create_project(self, project: ProjectRequest) -> ProjectResponse:
        """Creates a new project.

        Args:
            project: The project to create.

        Returns:
            The newly created project.
        """
        with Session(self.engine) as session:
            # Check if project with the given name already exists
            self._verify_name_uniqueness(
                resource=project,
                schema=ProjectSchema,
                session=session,
            )

            # Create the project
            new_project = ProjectSchema.from_request(project)
            session.add(new_project)
            session.commit()

            # Explicitly refresh the new_project schema
            session.refresh(new_project)

            project_model = new_project.to_model(
                include_metadata=True, include_resources=True
            )

            self._update_onboarding_state(
                completed_steps={OnboardingStep.PROJECT_CREATED},
                session=session,
            )

        return project_model

    def get_project(
        self, project_name_or_id: Union[str, UUID], hydrate: bool = True
    ) -> ProjectResponse:
        """Get an existing project by name or ID.

        Args:
            project_name_or_id: Name or ID of the project to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The requested project if one was found.
        """
        with Session(self.engine) as session:
            project = self._get_schema_by_name_or_id(
                object_name_or_id=project_name_or_id,
                schema_class=ProjectSchema,
                session=session,
            )
        return project.to_model(
            include_metadata=hydrate, include_resources=True
        )

    def list_projects(
        self,
        project_filter_model: ProjectFilter,
        hydrate: bool = False,
    ) -> Page[ProjectResponse]:
        """List all projects matching the given filter criteria.

        Args:
            project_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A list of all projects matching the filter criteria.
        """
        with Session(self.engine) as session:
            query = select(ProjectSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ProjectSchema,
                filter_model=project_filter_model,
                hydrate=hydrate,
            )

    def update_project(
        self, project_id: UUID, project_update: ProjectUpdate
    ) -> ProjectResponse:
        """Update an existing project.

        Args:
            project_id: The ID of the project to be updated.
            project_update: The update to be applied to the project.

        Returns:
            The updated project.

        Raises:
            IllegalOperationError: If the request tries to update the name of
                the default project.
        """
        with Session(self.engine) as session:
            existing_project = self._get_schema_by_id(
                resource_id=project_id,
                schema_class=ProjectSchema,
                session=session,
            )
            if (
                self._default_project_enabled
                and existing_project.name == self._default_project_name
                and "name" in project_update.model_fields_set
                and project_update.name != existing_project.name
            ):
                raise IllegalOperationError(
                    "The name of the default project cannot be changed."
                )

            self._verify_name_uniqueness(
                resource=project_update,
                schema=existing_project,
                session=session,
            )

            # Update the project
            existing_project.update(project_update=project_update)
            session.add(existing_project)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(existing_project)
            return existing_project.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_project(self, project_name_or_id: Union[str, UUID]) -> None:
        """Deletes a project.

        Args:
            project_name_or_id: Name or ID of the project to delete.

        Raises:
            IllegalOperationError: If the project is the default project.
        """
        with Session(self.engine) as session:
            # Check if project with the given name exists
            project = self._get_schema_by_name_or_id(
                object_name_or_id=project_name_or_id,
                schema_class=ProjectSchema,
                session=session,
            )
            if (
                self._default_project_enabled
                and project.name == self._default_project_name
            ):
                raise IllegalOperationError(
                    "The default project cannot be deleted."
                )

            webhook_secret_ids = session.exec(
                select(WebhookSchema.secret_id).where(
                    WebhookSchema.project_id == project.id
                )
            ).all()
            session.delete(project)
            session.commit()
            for secret_id in webhook_secret_ids:
                self._delete_secret_schema(
                    secret_id=secret_id, session=session
                )

    def count_projects(
        self, filter_model: Optional[ProjectFilter] = None
    ) -> int:
        """Count all projects.

        Args:
            filter_model: The filter model to use for counting projects.

        Returns:
            The number of projects.
        """
        return self._count_entity(
            schema=ProjectSchema, filter_model=filter_model
        )

    def set_filter_project_id(
        self,
        filter_model: ProjectScopedFilter,
        project_name_or_id: Optional[Union[UUID, str]] = None,
    ) -> None:
        """Set the project ID on a filter model.

        Args:
            filter_model: The filter model to set the project ID on.
            project_name_or_id: The project to set the scope for. If not
                provided, the project scope is determined from the request
                project filter or the default project, in that order.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=filter_model,
                session=session,
                project_name_or_id=project_name_or_id,
            )

    def _get_or_create_default_project(self) -> ProjectResponse:
        """Get or create the default project if it doesn't exist.

        Returns:
            The default project.
        """
        default_project_name = self._default_project_name

        try:
            return self.get_project(default_project_name)
        except KeyError:
            logger.info(
                f"Creating default project '{default_project_name}' ..."
            )
            return self.create_project(
                ProjectRequest(name=default_project_name)
            )

    @property
    def _default_project_enabled(self) -> bool:
        """Check if the default project is enabled.

        When running in a Pro ZenML server, the default project is not enabled.

        Returns:
            True if the default project is enabled, False otherwise.
        """
        default_project_enabled = True
        if ENV_ZENML_SERVER in os.environ:
            from zenml.config.server_config import ServerConfiguration

            if ServerConfiguration.get_server_config().is_pro_server:
                default_project_enabled = False

        return default_project_enabled

    # =======================
    # Internal helper methods
    # =======================

    def _count_entity(
        self,
        schema: Type[BaseSchema],
        filter_model: Optional[BaseFilter] = None,
    ) -> int:
        """Return count of a given entity.

        Args:
            schema: Schema of the Entity
            filter_model: The filter model to filter the entity table.

        Returns:
            Count of the entity as integer.
        """
        with Session(self.engine) as session:
            query = select(func.count(schema.id))  # type: ignore[arg-type]

            if filter_model:
                if isinstance(filter_model, ProjectScopedFilter):
                    self._set_filter_project_id(
                        filter_model=filter_model,
                        session=session,
                        project_name_or_id=filter_model.project,
                    )
                query = filter_model.apply_filter(query=query, table=schema)

            entity_count = session.scalar(query)

        return int(entity_count) if entity_count else 0

    def entity_exists(
        self, entity_id: UUID, schema_class: Type[AnySchema]
    ) -> bool:
        """Check whether an entity exists in the database.

        Args:
            entity_id: The ID of the entity to check.
            schema_class: The schema class.

        Returns:
            If the entity exists.
        """
        with Session(self.engine) as session:
            schema = session.exec(
                select(schema_class.id).where(schema_class.id == entity_id)
            ).first()

            return False if schema is None else True

    def get_entity_by_id(
        self, entity_id: UUID, schema_class: Type[AnySchema]
    ) -> Optional[AnyIdentifiedResponse]:
        """Get an entity by ID.

        Args:
            entity_id: The ID of the entity to get.
            schema_class: The schema class.

        Raises:
            RuntimeError: If the schema to model conversion failed.

        Returns:
            The entity if it exists, None otherwise
        """
        with Session(self.engine) as session:
            schema = session.exec(
                select(schema_class).where(schema_class.id == entity_id)
            ).first()

            if not schema:
                return None

            to_model = getattr(schema, "to_model", None)
            if callable(to_model):
                # Without metadata, which permission checks never read.
                return cast(
                    AnyIdentifiedResponse,
                    to_model(include_metadata=False, include_resources=True),
                )
            else:
                raise RuntimeError("Unable to convert schema to model.")

    @staticmethod
    def _get_schema_by_id(
        resource_id: UUID,
        schema_class: Type[AnySchema],
        session: Session,
        resource_type: Optional[str] = None,
        project_id: Optional[UUID] = None,
        query_options: Optional[Sequence[ExecutableOption]] = None,
    ) -> AnySchema:
        """Query a schema by its 'id' field.

        Args:
            resource_id: The ID of the resource to query.
            schema_class: The schema class to query. E.g., `StackSchema`.
            session: The database session to use.
            resource_type: Optional name of the resource type to use in error
                messages. If not provided, the type name will be inferred
                from the schema class.
            project_id: Optional ID of a project to filter by.
            query_options: Optional list of query options to apply to the query.

        Returns:
            The schema object.

        Raises:
            KeyError: if the object couldn't be found.
            RuntimeError: if the schema is not project-scoped but the
                project ID is provided.
        """
        resource_type = resource_type or get_resource_type_name(schema_class)
        error_msg = (
            f"Unable to get {resource_type} with ID "
            f"'{resource_id}': No {resource_type} with this ID found"
        )
        resource_id = uuid_utils.to_uuid(resource_id)
        query = select(schema_class).where(schema_class.id == resource_id)
        if project_id:
            error_msg += f" in project `{str(project_id)}`"
            if not hasattr(schema_class, "project_id"):
                raise RuntimeError(
                    f"Schema {schema_class.__name__} is not project-scoped."
                )
            project_id = uuid_utils.to_uuid(project_id)

            query = query.where(schema_class.project_id == project_id)  # type: ignore[attr-defined]

        if query_options:
            query = query.options(*query_options)

        schema = session.exec(query).first()

        if schema is None:
            raise KeyError(error_msg)
        return schema

    @staticmethod
    def _get_schema_by_name_or_id(
        object_name_or_id: Union[str, UUID],
        schema_class: Type[AnyNamedSchema],
        session: Session,
        project_name_or_id: Optional[Union[UUID, str]] = None,
    ) -> AnyNamedSchema:
        """Query a schema by its 'name' or 'id' field.

        Args:
            object_name_or_id: The name or ID of the object to query.
            schema_class: The schema class to query. E.g., `ProjectSchema`.
            session: The database session to use.
            project_name_or_id: The name or ID of the project to filter by.
                Required if the resource is project-scoped and the
                object_name_or_id is not a UUID.

        Returns:
            The schema object.

        Raises:
            KeyError: if the object couldn't be found.
        """
        schema_name = get_resource_type_name(schema_class)
        if uuid_utils.is_valid_uuid(object_name_or_id):
            object_name_or_id = uuid_utils.to_uuid(object_name_or_id)
            filter_params = schema_class.id == object_name_or_id
            error_msg = (
                f"Unable to get {schema_name} with name or ID "
                f"'{object_name_or_id}': No {schema_name} with this ID found"
            )
        else:
            filter_params = schema_class.name == object_name_or_id
            error_msg = (
                f"Unable to get {schema_name} with name or ID "
                f"'{object_name_or_id}': '{object_name_or_id}' is not a valid "
                f" UUID and no {schema_name} with this name exists"
            )

        query = select(schema_class).where(filter_params)
        if project_name_or_id and hasattr(schema_class, "project_id"):
            if uuid_utils.is_valid_uuid(project_name_or_id):
                project_name_or_id = uuid_utils.to_uuid(project_name_or_id)
                query = query.where(
                    schema_class.project_id == project_name_or_id  # type: ignore[attr-defined]
                )
            else:
                # Join the project table to get the project name
                query = query.join(ProjectSchema).where(
                    ProjectSchema.name == project_name_or_id
                )
            error_msg += f" in project `{project_name_or_id}`."
        else:
            error_msg += "."

        schema = session.exec(query).first()

        if schema is None:
            raise KeyError(error_msg)
        return schema

    @overload
    def _get_reference_schema_by_id(
        self,
        session: Session,
        resource: Union[BaseRequest, BaseSchema],
        reference_schema: Type[AnySchema],
        reference_id: UUID,
        reference_type: Optional[str] = None,
    ) -> AnySchema: ...

    @overload
    def _get_reference_schema_by_id(
        self,
        session: Session,
        resource: Union[BaseRequest, BaseSchema],
        reference_schema: Type[AnySchema],
        reference_id: None,
        reference_type: Optional[str] = None,
    ) -> None: ...

    def _get_reference_schema_by_id(
        self,
        session: Session,
        resource: Union[BaseRequest, BaseSchema],
        reference_schema: Type[AnySchema],
        reference_id: Optional[UUID] = None,
        reference_type: Optional[str] = None,
    ) -> Optional[AnySchema]:
        """Fetch a referenced resource and verify scope relationship rules.

        This helper function is used for two things:
        1. Fetch a referenced resource from the database.
        2. Enforce the scope relationship rules established between any main
        resource and its references:
            a) a project-scoped resource (e.g. pipeline run) may reference
            another project-scoped resource (e.g. pipeline) if it is within
            the same project.
            b) a project-scoped resource (e.g. pipeline run) may reference a
            global-scoped resource (e.g. stack).
            c) a global-scoped resource (e.g. stack) may never reference a
            project-scoped resource (e.g. pipeline).
            d) a global-scoped resource (e.g. stack) may reference another
            global-scoped resource (e.g. component).

        Args:
            session: The session to use to perform the verification.
            resource: The main entity. This can be a request model, passed
                during resource creation or a response model, passed during
                resource updates.
            reference_schema: The schema of the referenced entity.
            reference_id: The ID of the referenced entity. If not provided, the
                function will return immediately with a None value.
            reference_type: The type name of the referenced resource to use in
                error messages. If not provided, the type name will be inferred
                from the schema class.

        Returns:
            The referenced resource.

        Raises:
            RuntimeError: If the schema has no project_id attribute.
            KeyError: If the referenced resource is not found.
        """
        if reference_id is None:
            return None

        # Create a resource type name out of the model name
        resource_type = type(resource).__name__
        # Remove the "Response" and "Request" suffix
        resource_type = resource_type.removesuffix("Response").removesuffix(
            "Request"
        )
        # Split into words
        resource_type = re.sub(r"(?<!^)(?=[A-Z])", " ", resource_type).lower()

        reference_type = reference_type or get_resource_type_name(
            reference_schema
        )

        operation: str = "created"
        if isinstance(resource, BaseSchema):
            operation = "updated"

        resource_project_id: Optional[UUID] = None
        resource_project_name: Optional[str] = None
        if isinstance(resource, ProjectScopedRequest):
            resource_project_id = resource.project
            resource_project_name = str(resource.project)
        elif isinstance(resource, BaseSchema):
            resource_project_id = getattr(resource, "project_id", None)
            resource_project = getattr(resource, "project", None)
            if resource_project:
                assert isinstance(resource_project, ProjectSchema)
                resource_project_name = resource_project.name

        error_msg = (
            f"The {reference_type} with ID {str(reference_id)} referenced by "
            f"the {resource_type} being {operation} was not found"
        )

        reference_is_project_scoped = hasattr(reference_schema, "project_id")

        # There's one particular case that should never happen: if a global
        # resource (e.g. a stack) references a project-scoped resource
        # (e.g. a pipeline), this is a design error.
        if resource_project_id is None and reference_is_project_scoped:
            raise RuntimeError(
                f"A global resource {resource_type} cannot reference a "
                f"project-scoped resource {reference_type}. This is a "
                "design error."
            )

        # Filter the reference by project if the resource itself is
        # project-scoped and the reference is project-scoped.
        reference_project_filter = (
            resource_project_id if reference_is_project_scoped else None
        )
        try:
            return self._get_schema_by_id(
                resource_id=reference_id,
                schema_class=reference_schema,
                session=session,
                project_id=reference_project_filter,
                resource_type=reference_type,
            )
        except KeyError:
            if reference_project_filter:
                error_msg += f" in the '{resource_project_name}' project"

            raise KeyError(error_msg)

    def _set_request_user_id(
        self,
        request_model: BaseRequest,
        session: Session,
    ) -> None:
        """Set the user ID on a request model to the active user.

        Args:
            request_model: The request model to set the user ID on.
            session: The DB session to use for queries.
        """
        if not isinstance(request_model, UserScopedRequest):
            # If the request model is not a UserScopedRequest, we don't need to
            # set the user ID.
            return

        request_model.user = self._get_active_user(session).id

    def _set_filter_project_id(
        self,
        filter_model: ProjectScopedFilter,
        session: Session,
        project_name_or_id: Optional[Union[UUID, str]] = None,
    ) -> None:
        """Set the project ID on a filter model.

        Args:
            filter_model: The filter model to set the project ID on.
            session: The DB session to use for queries.
            project_name_or_id: The project to set the scope for. If not
                provided, the project scope is determined from the request
                project filter or the default project, in that order.

        Raises:
            ValueError: If the project scope is missing from the filter.
        """
        if project_name_or_id:
            project = self._get_schema_by_name_or_id(
                object_name_or_id=project_name_or_id,
                schema_class=ProjectSchema,
                session=session,
            )
            project_id = project.id
        elif filter_model.project:
            project = self._get_schema_by_name_or_id(
                object_name_or_id=filter_model.project,
                schema_class=ProjectSchema,
                session=session,
            )
            project_id = project.id
        elif self._default_project_enabled:
            # Use the default project as a last resort.
            try:
                project = self._get_schema_by_name_or_id(
                    object_name_or_id=self._default_project_name,
                    schema_class=ProjectSchema,
                    session=session,
                )
                project_id = project.id
            except KeyError:
                raise ValueError("Project scope missing from the filter")
        else:
            raise ValueError("Project scope missing from the filter")

        filter_model.project = project_id

    def _verify_name_uniqueness(
        self,
        resource: Union[BaseRequest, BaseUpdate],
        schema: Union[Type[AnyNamedSchema], AnyNamedSchema],
        session: Session,
    ) -> None:
        """Check the name uniqueness constraint for a given entity.

        This method can be used to verify the name uniqueness constraint for
        a given entity during creation and during subsequent updates:

        * during creation, by providing a request and a schema class.
        * during updates, by providing an update and the schema object
        of the existing entity being updated

        The scope in which the name uniqueness is verified depends on the
        entity type: for global resources (e.g. stack, service-connector), the
        name must be globally unique, while for project-scoped resources (e.g.
        pipeline, artifact, etc.), the name must be unique within the
        project.

        Args:
            resource: The resource to verify the name uniqueness for. This can
                be a request model used during a resource creation or an update
                model used during a resource update.
            schema: The schema for the resource. For a created resource, this
                will be the schema class, while for an updated resource, this
                will be the existing schema object being updated.
            session: The session to use to verify the name of.

        Raises:
            RuntimeError: If the arguments are invalid.
            EntityExistsError: If the name is not unique.
        """
        # If the model type doesn't have a `name` attribute, we can't verify
        # the name uniqueness.
        if not hasattr(resource, "name"):
            raise RuntimeError(
                f"Model {type(resource)} does not represent a named entity."
            )
        name = getattr(resource, "name")

        if isinstance(schema, BaseSchema):
            schema_class = type(schema)
        else:
            schema_class = schema

        if not hasattr(schema_class, "name"):
            raise RuntimeError(f"Schema {schema_class.__name__} has no name.")

        operation: Literal["create", "update"] = "create"
        if isinstance(resource, BaseRequest):
            # Create operation
            if isinstance(resource, ProjectScopedRequest):
                project_id = resource.project
            else:
                project_id = None
        else:
            # Update operation
            if name is None:
                # If the name is not set - i.e. the name is not actually updated
                # during an update - we don't need to verify the name
                # uniqueness.
                return
            if not isinstance(schema, BaseSchema):
                raise RuntimeError(
                    "An existing schema instance must be provided for update "
                    "operations."
                )
            existing_name = getattr(schema, "name", None)
            if existing_name == name:
                # If the name is not being changed during an update, we don't
                # need to verify the name uniqueness.
                return
            project_id = getattr(schema, "project_id", None)
            operation = "update"

        query = select(schema_class).where(schema_class.name == name)

        # Exclude from existing name checks the update target itself.
        if isinstance(resource, BaseUpdate) and isinstance(
            schema, NamedSchema
        ):
            query = query.where(schema_class.id != schema.id)

        # We "detect" if the entity is project-scoped by looking at the
        # project_id attribute.
        if project_id:
            if not hasattr(schema_class, "project_id") or not hasattr(
                schema_class, "project"
            ):
                raise RuntimeError(
                    f"Model {type(resource)} is project-scoped, but "
                    f"schema {schema_class.__name__} has no "
                    "project_id and project attributes."
                )
            query = query.where(schema_class.project_id == project_id)  # type: ignore[attr-defined]

        existing_entry = session.exec(query).first()
        if existing_entry is not None:
            resource_name = get_resource_type_name(schema_class)
            if project_id:
                scope = f" in the '{existing_entry.project.name}' project"  # type: ignore[attr-defined]
            else:
                scope = ""
            raise EntityExistsError(
                f"Unable to {operation} the requested {resource_name} with name "
                f"'{name}': Found another existing {resource_name} with the same "
                f"name{scope}."
            )

    def _get_account_schema(
        self,
        account_name_or_id: Union[str, UUID],
        session: Session,
        service_account: Optional[bool] = None,
    ) -> UserSchema:
        """Gets a user account or a service account schema by name or ID.

        This helper method is used to fetch both user accounts and service
        accounts by name or ID. It is required because in the DB, user accounts
        and service accounts are stored using the same UserSchema to make
        it easier to implement resource ownership.

        Args:
            account_name_or_id: The name or ID of the account to get.
            session: The database session to use.
            service_account: Whether to get a service account or a user
                account. If None, both are considered with a priority for
                user accounts if both exist (e.g. with the same name).

        Returns:
            The account schema.

        Raises:
            KeyError: If no account with the given name or ID exists.
        """
        account_type = ""
        query = select(UserSchema)
        if uuid_utils.is_valid_uuid(account_name_or_id):
            query = query.where(
                UserSchema.id == uuid_utils.to_uuid(account_name_or_id)
            )
        else:
            query = query.where(UserSchema.name == account_name_or_id)
        if service_account is not None:
            if service_account is True:
                account_type = "service "
            elif service_account is False:
                account_type = "user "
            query = query.where(
                UserSchema.is_service_account == service_account  # noqa: E712
            )
        error_msg = (
            f"No {account_type}account with the '{account_name_or_id}' name "
            "or ID was found"
        )

        results = session.exec(query).all()

        if len(results) == 0:
            raise KeyError(error_msg)

        if len(results) == 1:
            return results[0]

        # We could have two results if a service account and a user account
        # have the same name. In that case, we return the user account.
        for result in results:
            if not result.is_service_account:
                return result

        raise KeyError(error_msg)

    # ----------------------------- Models -----------------------------

    @track_decorator(AnalyticsEvent.CREATED_MODEL)
    def create_model(self, model: ModelRequest) -> ModelResponse:
        """Creates a new model.

        Args:
            model: the Model to be created.

        Returns:
            The newly created model.

        Raises:
            EntityExistsError: If a model with the given name already exists.
        """
        validate_name(model)
        with Session(self.engine) as session:
            self._set_request_user_id(request_model=model, session=session)

            self._verify_name_uniqueness(
                resource=model,
                schema=ModelSchema,
                session=session,
            )

            model_schema = ModelSchema.from_request(model)
            session.add(model_schema)

            try:
                session.commit()
            except IntegrityError:
                # We have to rollback the failed session first in order
                # to continue using it
                session.rollback()
                raise EntityExistsError(
                    f"Unable to create model {model.name}: "
                    "A model with this name already exists."
                )

            self._attach_tags_to_resources(
                tags=model.tags,
                resources=model_schema,
                session=session,
            )

            session.refresh(model_schema)

            return model_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def get_model(
        self,
        model_id: UUID,
        hydrate: bool = True,
    ) -> ModelResponse:
        """Get an existing model.

        Args:
            model_id: id of the model to be retrieved.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The model of interest.
        """
        with Session(self.engine) as session:
            model = self._get_schema_by_id(
                resource_id=model_id,
                schema_class=ModelSchema,
                session=session,
            )
            return model.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def get_model_by_name_or_id(
        self,
        model_name_or_id: Union[str, UUID],
        project: UUID,
        hydrate: bool = True,
    ) -> ModelResponse:
        """Get a model by name or ID.

        Args:
            model_name_or_id: The name or ID of the model to get.
            project: The project ID of the model to get.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The model.
        """
        with Session(self.engine) as session:
            model = self._get_schema_by_name_or_id(
                object_name_or_id=model_name_or_id,
                schema_class=ModelSchema,
                session=session,
                project_name_or_id=project,
            )

            return model.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_models(
        self,
        model_filter_model: ModelFilter,
        hydrate: bool = False,
    ) -> Page[ModelResponse]:
        """Get all models by filter.

        Args:
            model_filter_model: All filter parameters including pagination
                params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all models.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=model_filter_model,
                session=session,
            )
            query = select(ModelSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ModelSchema,
                filter_model=model_filter_model,
                hydrate=hydrate,
            )

    def delete_model(self, model_id: UUID) -> None:
        """Deletes a model.

        Args:
            model_id: id of the model to be deleted.
        """
        with Session(self.engine) as session:
            model = self._get_schema_by_id(
                resource_id=model_id,
                schema_class=ModelSchema,
                session=session,
            )

            session.delete(model)
            session.commit()

    def update_model(
        self,
        model_id: UUID,
        model_update: ModelUpdate,
    ) -> ModelResponse:
        """Updates an existing model.

        Args:
            model_id: UUID of the model to be updated.
            model_update: the Model to be updated.

        Raises:
            KeyError: specified ID not found.

        Returns:
            The updated model.
        """
        with Session(self.engine) as session:
            existing_model = session.exec(
                select(ModelSchema).where(ModelSchema.id == model_id)
            ).first()

            if not existing_model:
                raise KeyError(f"Model with ID {model_id} not found.")

            self._verify_name_uniqueness(
                resource=model_update,
                schema=existing_model,
                session=session,
            )

            existing_model.update(model_update=model_update)

            session.add(existing_model)
            session.commit()

            # Refresh the Model that was just created
            session.refresh(existing_model)

            self._attach_tags_to_resources(
                tags=model_update.add_tags,
                resources=existing_model,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=model_update.remove_tags,
                resources=existing_model,
                session=session,
            )

            session.refresh(existing_model)

            return existing_model.to_model(
                include_metadata=True, include_resources=True
            )

    # ----------------------------- Model Versions -----------------------------

    def _get_or_create_model(
        self, model_request: ModelRequest
    ) -> Tuple[bool, ModelResponse]:
        """Get or create a model.

        Args:
            model_request: The model request.

        Returns:
            A boolean whether the model was created or not, and the model.
        """
        try:
            return True, self.create_model(model_request)
        except EntityExistsError:
            return False, self.get_model_by_name_or_id(
                model_name_or_id=model_request.name,
                project=model_request.project,
            )

    def _get_next_numeric_version_for_model(
        self, session: Session, model_id: UUID
    ) -> int:
        """Get the next numeric version for a model.

        Args:
            session: DB session.
            model_id: ID of the model for which to get the next numeric
                version.

        Returns:
            The next numeric version.
        """
        current_max_version = session.exec(
            select(func.max(ModelVersionSchema.number)).where(
                ModelVersionSchema.model_id == model_id
            )
        ).first()

        if current_max_version is None:
            return 1
        else:
            return int(current_max_version) + 1

    def _model_version_exists(
        self,
        session: Session,
        model_id: UUID,
        version: Optional[str] = None,
        producer_run_id: Optional[UUID] = None,
    ) -> bool:
        """Check if a model version with a certain version exists.

        Args:
            session: SQLAlchemy session.
            model_id: The model ID of the version.
            version: The version name.
            producer_run_id: The producer run ID. If given, checks if a numeric
                version for the producer run exists.

        Returns:
            If a model version for the given arguments exists.
        """
        query = select(ModelVersionSchema.id).where(
            ModelVersionSchema.model_id == model_id
        )

        if version:
            query = query.where(ModelVersionSchema.name == version)

        if producer_run_id:
            query = query.where(
                ModelVersionSchema.producer_run_id_if_numeric
                == producer_run_id,
            )

        with Session(self.engine) as session:
            return session.exec(query).first() is not None

    def _get_model_version(
        self,
        model_id: UUID,
        version_name: Optional[str] = None,
        producer_run_id: Optional[UUID] = None,
    ) -> ModelVersionResponse:
        """Get a model version.

        Args:
            model_id: The ID of the model.
            version_name: The name of the model version.
            producer_run_id: The ID of the producer pipeline run. If this is
                set, only numeric versions created as part of the pipeline run
                will be returned.

        Raises:
            ValueError: If no version name or producer run ID was provided.
            KeyError: If no model version was found.

        Returns:
            The model version.
        """
        query = select(ModelVersionSchema).where(
            ModelVersionSchema.model_id == model_id
        )

        if version_name:
            if version_name.isnumeric():
                query = query.where(
                    ModelVersionSchema.number == int(version_name)
                )
                error_text = (
                    f"No version with number {version_name} found "
                    f"for model {model_id}."
                )
            elif version_name in ModelStages.values():
                if version_name == ModelStages.LATEST:
                    query = query.order_by(
                        desc(col(ModelVersionSchema.number))
                    ).limit(1)
                else:
                    query = query.where(
                        ModelVersionSchema.stage == version_name
                    )
                error_text = (
                    f"No {version_name} stage version found for "
                    f"model {model_id}."
                )
            else:
                query = query.where(ModelVersionSchema.name == version_name)
                error_text = (
                    f"No {version_name} version found for model {model_id}."
                )

        elif producer_run_id:
            query = query.where(
                ModelVersionSchema.producer_run_id_if_numeric
                == producer_run_id,
            )
            error_text = (
                f"No numeric model version found for model {model_id} "
                f"and producer run {producer_run_id}."
            )
        else:
            raise ValueError(
                "Version name or producer run id need to be specified."
            )

        with Session(self.engine) as session:
            schema = session.exec(query).one_or_none()

            if not schema:
                raise KeyError(error_text)

            return schema.to_model(
                include_metadata=True, include_resources=True
            )

    def _get_or_create_model_version(
        self,
        model_version_request: ModelVersionRequest,
        producer_run_id: Optional[UUID] = None,
    ) -> Tuple[bool, ModelVersionResponse]:
        """Get or create a model version.

        Args:
            model_version_request: The model version request.
            producer_run_id: ID of the producer pipeline run.

        Raises:
            EntityCreationError: If the model version creation failed.

        Returns:
            A boolean whether the model version was created or not, and the
            model version.
        """
        try:
            model_version = self._create_model_version(
                model_version=model_version_request,
                producer_run_id=producer_run_id,
            )
            track(
                event=AnalyticsEvent.CREATED_MODEL_VERSION,
                metadata={"project_id": model_version.project_id},
            )
            return True, model_version
        except EntityCreationError:
            # Need to explicitly re-raise this here as otherwise the catching
            # of the RuntimeError would include this
            raise
        except RuntimeError:
            return False, self._get_model_version(
                model_id=model_version_request.model,
                producer_run_id=producer_run_id,
            )
        except EntityExistsError:
            return False, self._get_model_version(
                model_id=model_version_request.model,
                version_name=model_version_request.name,
            )

    def _get_or_create_model_version_for_run(
        self,
        pipeline_or_step_run: Union[PipelineRunSchema, StepRunSchema],
        config: Union[PipelineConfiguration, StepConfiguration],
    ) -> Optional[UUID]:
        """Get or create a model version for a pipeline or step run.

        Args:
            pipeline_or_step_run: The pipeline or step run for which to create
                the model version.
            config: The resolved configuration of the pipeline or step run.

        Returns:
            The model version.
        """
        if isinstance(pipeline_or_step_run, PipelineRunSchema):
            producer_run_id = pipeline_or_step_run.id
        else:
            producer_run_id = pipeline_or_step_run.pipeline_run_id

        configured_model = config.model
        substitutions = config.substitutions
        if not configured_model:
            return None

        model_request = ModelRequest(
            name=format_name_template(
                configured_model.name, substitutions=substitutions
            ),
            license=configured_model.license,
            description=configured_model.description,
            audience=configured_model.audience,
            use_cases=configured_model.use_cases,
            limitations=configured_model.limitations,
            trade_offs=configured_model.trade_offs,
            ethics=configured_model.ethics,
            save_models_to_registry=configured_model.save_models_to_registry,
            user=pipeline_or_step_run.user_id,
            project=pipeline_or_step_run.project_id,
        )

        _, model_response = self._get_or_create_model(
            model_request=model_request
        )

        version_name = None
        if configured_model.version is not None:
            version_name = format_name_template(
                str(configured_model.version), substitutions=substitutions
            )

            # If the model version was specified to be a numeric version or
            # stage we don't try to create it (which will fail because it is not
            # allowed) but try to fetch it immediately
            if (
                version_name.isnumeric()
                or version_name in ModelStages.values()
            ):
                return self._get_model_version(
                    model_id=model_response.id, version_name=version_name
                ).id

        model_version_request = ModelVersionRequest(
            model=model_response.id,
            name=version_name,
            description=configured_model.description,
            tags=configured_model.tags,
            user=pipeline_or_step_run.user_id,
            project=pipeline_or_step_run.project_id,
        )

        _, model_version_response = self._get_or_create_model_version(
            model_version_request=model_version_request,
            producer_run_id=producer_run_id,
        )
        return model_version_response.id

    def _create_model_version(
        self,
        model_version: ModelVersionRequest,
        producer_run_id: Optional[UUID] = None,
    ) -> ModelVersionResponse:
        """Creates a new model version.

        Args:
            model_version: the Model Version to be created.
            producer_run_id: ID of the pipeline run that produced this model
                version.

        Returns:
            The newly created model version.

        Raises:
            ValueError: If the requested version name is invalid.
            EntityExistsError: If a model version with the given name already
                exists.
            EntityCreationError: If the model version creation failed.
            RuntimeError: If an auto-incremented model version already exists
                for the producer run.
        """
        has_custom_name = False
        if model_version.name:
            has_custom_name = True
            validate_name(model_version)

            if model_version.name.isnumeric():
                raise ValueError(
                    "Can't create model version with custom numeric model "
                    "version name."
                )

            if str(model_version.name).lower() in ModelStages.values():
                raise ValueError(
                    "Can't create model version with a name that is used as a "
                    f"model version stage ({ModelStages.values()})."
                )

        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=model_version, session=session
            )
            model = self._get_reference_schema_by_id(
                resource=model_version,
                reference_schema=ModelSchema,
                reference_id=model_version.model,
                session=session,
            )
            assert model is not None

            model_version_schema: Optional[ModelVersionSchema] = None

            remaining_tries = MAX_RETRIES_FOR_VERSIONED_ENTITY_CREATION
            while remaining_tries > 0:
                remaining_tries -= 1
                try:
                    model_version_number = (
                        self._get_next_numeric_version_for_model(
                            session=session,
                            model_id=model.id,
                        )
                    )
                    if not has_custom_name:
                        model_version.name = str(model_version_number)

                    model_version_schema = ModelVersionSchema.from_request(
                        model_version,
                        model_version_number=model_version_number,
                        producer_run_id=producer_run_id,
                    )
                    session.add(model_version_schema)
                    session.commit()
                    break
                except IntegrityError:
                    # We have to rollback the failed session first in order to
                    # continue using it
                    session.rollback()
                    if has_custom_name and self._model_version_exists(
                        model_id=model.id,
                        version=cast(str, model_version.name),
                        session=session,
                    ):
                        # We failed not because of a version number conflict,
                        # but because the user requested a version name that
                        # is already taken -> We don't retry anymore but fail
                        # immediately.
                        raise EntityExistsError(
                            f"Unable to create model version "
                            f"{model.name} (version "
                            f"{model_version.name}): A model with the "
                            "same name and version already exists."
                        )
                    elif producer_run_id and self._model_version_exists(
                        model_id=model.id,
                        producer_run_id=producer_run_id,
                        session=session,
                    ):
                        raise RuntimeError(
                            "Auto-incremented model version already exists for "
                            f"producer run {producer_run_id}."
                        )
                    elif remaining_tries == 0:
                        raise EntityCreationError(
                            f"Failed to create version for model "
                            f"{model.name}. This is most likely "
                            "caused by multiple parallel requests that try "
                            "to create versions for this model in the "
                            "database."
                        )
                    else:
                        attempt = (
                            MAX_RETRIES_FOR_VERSIONED_ENTITY_CREATION
                            - remaining_tries
                        )
                        sleep_duration = exponential_backoff_with_jitter(
                            attempt=attempt
                        )
                        logger.debug(
                            "Failed to create model version %s "
                            "due to an integrity error. "
                            "Retrying in %f seconds.",
                            model.name,
                            sleep_duration,
                        )
                        time.sleep(sleep_duration)

            assert model_version_schema is not None
            self._attach_tags_to_resources(
                tags=model_version.tags,
                resources=model_version_schema,
                session=session,
            )
            session.refresh(model_version_schema)
            return self.get_model_version(model_version_schema.id)

    @track_decorator(AnalyticsEvent.CREATED_MODEL_VERSION)
    def create_model_version(
        self, model_version: ModelVersionRequest
    ) -> ModelVersionResponse:
        """Creates a new model version.

        Args:
            model_version: the Model Version to be created.

        Returns:
            The newly created model version.
        """
        return self._create_model_version(model_version=model_version)

    def get_model_version(
        self, model_version_id: UUID, hydrate: bool = True
    ) -> ModelVersionResponse:
        """Get an existing model version.

        Args:
            model_version_id: name, id, stage or number of the model version to
                be retrieved. If skipped - latest is retrieved.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The model version of interest.
        """
        with Session(self.engine) as session:
            model_version = self._get_schema_by_id(
                resource_id=model_version_id,
                schema_class=ModelVersionSchema,
                session=session,
                query_options=ModelVersionSchema.get_query_options(
                    include_metadata=hydrate, include_resources=True
                ),
            )

            return model_version.to_model(
                include_metadata=hydrate, include_resources=True
            )

    def list_model_versions(
        self,
        model_version_filter_model: ModelVersionFilter,
        hydrate: bool = False,
    ) -> Page[ModelVersionResponse]:
        """Get all model versions by filter.

        Args:
            model_version_filter_model: All filter parameters including
                pagination params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all model versions.
        """
        with Session(self.engine) as session:
            self._set_filter_project_id(
                filter_model=model_version_filter_model,
                session=session,
            )
            query = select(ModelVersionSchema)

            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ModelVersionSchema,
                filter_model=model_version_filter_model,
                hydrate=hydrate,
                apply_query_options_from_schema=True,
            )

    def delete_model_version(
        self,
        model_version_id: UUID,
    ) -> None:
        """Deletes a model version.

        Args:
            model_version_id: name or id of the model version to be deleted.

        Raises:
            KeyError: specified ID or name not found.
        """
        with Session(self.engine) as session:
            query = select(ModelVersionSchema).where(
                ModelVersionSchema.id == model_version_id
            )
            model_version = session.exec(query).first()
            if model_version is None:
                raise KeyError(
                    "Unable to delete model version with id "
                    f"`{model_version_id}`: "
                    "No model version with this id found."
                )
            session.delete(model_version)
            session.commit()

    def update_model_version(
        self,
        model_version_id: UUID,
        model_version_update_model: ModelVersionUpdate,
    ) -> ModelVersionResponse:
        """Get all model versions by filter.

        Args:
            model_version_id: The ID of model version to be updated.
            model_version_update_model: The model version to be updated.

        Returns:
            An updated model version.

        Raises:
            KeyError: If the model version not found
            RuntimeError: If there is a model version with target stage,
                but `force` flag is off
        """
        with Session(self.engine) as session:
            existing_model_version = session.exec(
                select(ModelVersionSchema).where(
                    ModelVersionSchema.id == model_version_id
                )
            ).first()

            if not existing_model_version:
                raise KeyError(f"Model version {model_version_id} not found.")

            stage = None
            if (stage_ := model_version_update_model.stage) is not None:
                stage = getattr(stage_, "value", stage_)

                existing_model_version_in_target_stage = session.exec(
                    select(ModelVersionSchema)
                    .where(
                        ModelVersionSchema.model_id
                        == existing_model_version.model_id
                    )
                    .where(ModelVersionSchema.stage == stage)
                ).first()

                if (
                    existing_model_version_in_target_stage is not None
                    and existing_model_version_in_target_stage.id
                    != existing_model_version.id
                ):
                    if not model_version_update_model.force:
                        raise RuntimeError(
                            f"Model version {existing_model_version_in_target_stage.name} is "
                            f"in {stage}, but `force` flag is False."
                        )
                    else:
                        existing_model_version_in_target_stage.update(
                            target_stage=ModelStages.ARCHIVED.value
                        )
                        session.add(existing_model_version_in_target_stage)

                        logger.info(
                            f"Model version {existing_model_version_in_target_stage.name} has been set to {ModelStages.ARCHIVED.value}."
                        )

            existing_model_version.update(
                target_stage=stage,
                target_name=model_version_update_model.name,
                target_description=model_version_update_model.description,
            )
            session.add(existing_model_version)
            session.commit()
            session.refresh(existing_model_version)

            self._attach_tags_to_resources(
                tags=model_version_update_model.add_tags,
                resources=existing_model_version,
                session=session,
            )
            self._detach_tags_from_resources(
                tags=model_version_update_model.remove_tags,
                resources=existing_model_version,
                session=session,
            )
            session.refresh(existing_model_version)
            return existing_model_version.to_model(
                include_metadata=True, include_resources=True
            )

    # ------------------------ Model Versions Artifacts ------------------------

    def create_model_version_artifact_link(
        self, model_version_artifact_link: ModelVersionArtifactRequest
    ) -> ModelVersionArtifactResponse:
        """Creates a new model version link.

        Args:
            model_version_artifact_link: the Model Version to Artifact Link
                to be created.

        Returns:
            The newly created model version to artifact link.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=model_version_artifact_link, session=session
            )

            # If the link already exists, return it
            existing_model_version_artifact_link = session.exec(
                select(ModelVersionArtifactSchema)
                .where(
                    ModelVersionArtifactSchema.model_version_id
                    == model_version_artifact_link.model_version
                )
                .where(
                    ModelVersionArtifactSchema.artifact_version_id
                    == model_version_artifact_link.artifact_version,
                )
            ).first()
            if existing_model_version_artifact_link is not None:
                return existing_model_version_artifact_link.to_model()

            model_version_artifact_link_schema = (
                ModelVersionArtifactSchema.from_request(
                    model_version_artifact_request=model_version_artifact_link,
                )
            )
            session.add(model_version_artifact_link_schema)
            session.commit()
            return model_version_artifact_link_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def list_model_version_artifact_links(
        self,
        model_version_artifact_link_filter_model: ModelVersionArtifactFilter,
        hydrate: bool = False,
    ) -> Page[ModelVersionArtifactResponse]:
        """Get all model version to artifact links by filter.

        Args:
            model_version_artifact_link_filter_model: All filter parameters
                including pagination params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all model version to artifact links.
        """
        with Session(self.engine) as session:
            query = select(ModelVersionArtifactSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ModelVersionArtifactSchema,
                filter_model=model_version_artifact_link_filter_model,
                hydrate=hydrate,
            )

    def delete_model_version_artifact_link(
        self,
        model_version_id: UUID,
        model_version_artifact_link_name_or_id: Union[str, UUID],
    ) -> None:
        """Deletes a model version to artifact link.

        Args:
            model_version_id: ID of the model version containing the link.
            model_version_artifact_link_name_or_id: name or ID of the model
                version to artifact link to be deleted.

        Raises:
            KeyError: specified ID or name not found.
        """
        with Session(self.engine) as session:
            model_version = self.get_model_version(model_version_id)
            query = select(ModelVersionArtifactSchema).where(
                ModelVersionArtifactSchema.model_version_id == model_version.id
            )
            if uuid_utils.is_valid_uuid(
                model_version_artifact_link_name_or_id
            ):
                query = query.where(
                    ModelVersionArtifactSchema.id
                    == uuid_utils.to_uuid(
                        model_version_artifact_link_name_or_id
                    )
                )
            else:
                query = (
                    query.where(
                        ModelVersionArtifactSchema.artifact_version_id
                        == ArtifactVersionSchema.id
                    )
                    .where(
                        ArtifactVersionSchema.artifact_id == ArtifactSchema.id
                    )
                    .where(
                        ArtifactSchema.name
                        == model_version_artifact_link_name_or_id
                    )
                )

            model_version_artifact_link = session.exec(query).first()
            if model_version_artifact_link is None:
                raise KeyError(
                    f"Unable to delete model version link with name or ID "
                    f"`{model_version_artifact_link_name_or_id}`: "
                    f"No model version link with this name found."
                )

            session.delete(model_version_artifact_link)
            session.commit()

    def delete_all_model_version_artifact_links(
        self,
        model_version_id: UUID,
        only_links: bool = True,
    ) -> None:
        """Deletes all model version to artifact links.

        Args:
            model_version_id: ID of the model version containing the link.
            only_links: Whether to only delete the link to the artifact.
        """
        with Session(self.engine) as session:
            if not only_links:
                artifact_version_ids = session.execute(
                    select(
                        ModelVersionArtifactSchema.artifact_version_id
                    ).where(
                        ModelVersionArtifactSchema.model_version_id
                        == model_version_id
                    )
                ).fetchall()
                session.execute(
                    delete(ArtifactVersionSchema).where(
                        col(ArtifactVersionSchema.id).in_(
                            [a[0] for a in artifact_version_ids]
                        )
                    ),
                )
            session.execute(
                delete(ModelVersionArtifactSchema).where(
                    ModelVersionArtifactSchema.model_version_id  # type: ignore[arg-type]
                    == model_version_id
                )
            )

            session.commit()

    # ---------------------- Model Versions Pipeline Runs ----------------------

    def create_model_version_pipeline_run_link(
        self,
        model_version_pipeline_run_link: ModelVersionPipelineRunRequest,
    ) -> ModelVersionPipelineRunResponse:
        """Creates a new model version to pipeline run link.

        Args:
            model_version_pipeline_run_link: the Model Version to Pipeline Run
                Link to be created.

        Returns:
            - If Model Version to Pipeline Run Link already exists - returns
                the existing link.
            - Otherwise, returns the newly created model version to pipeline
                run link.
        """
        with Session(self.engine) as session:
            self._set_request_user_id(
                request_model=model_version_pipeline_run_link, session=session
            )

            # If the link already exists, return it
            existing_model_version_pipeline_run_link = session.exec(
                select(ModelVersionPipelineRunSchema)
                .where(
                    ModelVersionPipelineRunSchema.model_version_id
                    == model_version_pipeline_run_link.model_version
                )
                .where(
                    ModelVersionPipelineRunSchema.pipeline_run_id
                    == model_version_pipeline_run_link.pipeline_run,
                )
            ).first()
            if existing_model_version_pipeline_run_link is not None:
                return existing_model_version_pipeline_run_link.to_model()

            # Otherwise, create a new link
            model_version_pipeline_run_link_schema = (
                ModelVersionPipelineRunSchema.from_request(
                    model_version_pipeline_run_link
                )
            )
            session.add(model_version_pipeline_run_link_schema)
            session.commit()
            return model_version_pipeline_run_link_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def list_model_version_pipeline_run_links(
        self,
        model_version_pipeline_run_link_filter_model: ModelVersionPipelineRunFilter,
        hydrate: bool = False,
    ) -> Page[ModelVersionPipelineRunResponse]:
        """Get all model version to pipeline run links by filter.

        Args:
            model_version_pipeline_run_link_filter_model: All filter parameters
                including pagination params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all model version to pipeline run links.
        """
        query = select(ModelVersionPipelineRunSchema)
        with Session(self.engine) as session:
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=ModelVersionPipelineRunSchema,
                filter_model=model_version_pipeline_run_link_filter_model,
                hydrate=hydrate,
            )

    def delete_model_version_pipeline_run_link(
        self,
        model_version_id: UUID,
        model_version_pipeline_run_link_name_or_id: Union[str, UUID],
    ) -> None:
        """Deletes a model version to pipeline run link.

        Args:
            model_version_id: name or ID of the model version containing the
                link.
            model_version_pipeline_run_link_name_or_id: name or ID of the model
                version to pipeline run link to be deleted.

        Raises:
            KeyError: specified ID not found.
        """
        with Session(self.engine) as session:
            model_version = self.get_model_version(
                model_version_id=model_version_id
            )
            query = select(ModelVersionPipelineRunSchema).where(
                ModelVersionPipelineRunSchema.model_version_id
                == model_version.id
            )
            if uuid_utils.is_valid_uuid(
                model_version_pipeline_run_link_name_or_id
            ):
                query = query.where(
                    ModelVersionPipelineRunSchema.id
                    == uuid_utils.to_uuid(
                        model_version_pipeline_run_link_name_or_id
                    )
                )
            else:
                query = query.where(
                    ModelVersionPipelineRunSchema.pipeline_run_id
                    == PipelineRunSchema.id
                ).where(
                    PipelineRunSchema.name
                    == model_version_pipeline_run_link_name_or_id
                )

            model_version_pipeline_run_link = session.exec(query).first()
            if model_version_pipeline_run_link is None:
                raise KeyError(
                    f"Unable to delete model version link with name "
                    f"`{model_version_pipeline_run_link_name_or_id}`: "
                    f"No model version link with this name found."
                )

            session.delete(model_version_pipeline_run_link)
            session.commit()

    # ---------------------------------- Tags ----------------------------------

    @staticmethod
    def _get_taggable_resource_type(
        resource: BaseSchema,
    ) -> TaggableResourceTypes:
        """Get the taggable resource type for a given resource.

        Args:
            resource: The resource to get the taggable resource type for.

        Returns:
            The taggable resource type for the given resource.

        Raises:
            ValueError: If the resource type is not taggable.
        """
        resource_types: Dict[Type[BaseSchema], TaggableResourceTypes] = {
            ArtifactSchema: TaggableResourceTypes.ARTIFACT,
            ArtifactVersionSchema: TaggableResourceTypes.ARTIFACT_VERSION,
            ModelSchema: TaggableResourceTypes.MODEL,
            ModelVersionSchema: TaggableResourceTypes.MODEL_VERSION,
            PipelineSchema: TaggableResourceTypes.PIPELINE,
            PipelineRunSchema: TaggableResourceTypes.PIPELINE_RUN,
            RunTemplateSchema: TaggableResourceTypes.RUN_TEMPLATE,
            PipelineSnapshotSchema: TaggableResourceTypes.PIPELINE_SNAPSHOT,
            DeploymentSchema: TaggableResourceTypes.DEPLOYMENT,
        }
        if type(resource) not in resource_types:
            raise ValueError(
                f"Resource type {type(resource)} is not taggable."
            )

        return resource_types[type(resource)]

    @staticmethod
    def _get_schema_from_resource_type(
        resource_type: TaggableResourceTypes,
    ) -> Any:
        """Get the schema for a resource type.

        Args:
            resource_type: The type of the resource.

        Returns:
            The schema for the resource type.
        """
        from zenml.zen_stores.schemas import (
            ArtifactSchema,
            ArtifactVersionSchema,
            ModelSchema,
            ModelVersionSchema,
            PipelineRunSchema,
            PipelineSchema,
            PipelineSnapshotSchema,
            RunTemplateSchema,
        )

        resource_type_to_schema_mapping: Dict[
            TaggableResourceTypes, Type[BaseSchema]
        ] = {
            TaggableResourceTypes.ARTIFACT: ArtifactSchema,
            TaggableResourceTypes.ARTIFACT_VERSION: ArtifactVersionSchema,
            TaggableResourceTypes.MODEL: ModelSchema,
            TaggableResourceTypes.MODEL_VERSION: ModelVersionSchema,
            TaggableResourceTypes.PIPELINE: PipelineSchema,
            TaggableResourceTypes.PIPELINE_RUN: PipelineRunSchema,
            TaggableResourceTypes.RUN_TEMPLATE: RunTemplateSchema,
            TaggableResourceTypes.PIPELINE_SNAPSHOT: PipelineSnapshotSchema,
            TaggableResourceTypes.DEPLOYMENT: DeploymentSchema,
        }

        return resource_type_to_schema_mapping[resource_type]

    def _get_resources_from_tag_resources(
        self,
        tag_resources: List[TagResourceRequest],
        session: Session,
    ) -> List[BaseSchema]:
        """Get resources referenced by tag resource requests in bulk.

        Args:
            tag_resources: The tag resource requests.
            session: The database session to use.

        Returns:
            The resources referenced by the tag resource requests.

        Raises:
            KeyError: If a referenced resource does not exist.
        """
        resource_ids_by_type: Dict[TaggableResourceTypes, Set[UUID]] = (
            defaultdict(set)
        )
        for tag_resource in tag_resources:
            resource_ids_by_type[tag_resource.resource_type].add(
                tag_resource.resource_id
            )

        resources_by_key: Dict[
            Tuple[TaggableResourceTypes, UUID], BaseSchema
        ] = {}
        for resource_type, resource_ids in resource_ids_by_type.items():
            schema_class = self._get_schema_from_resource_type(resource_type)
            query = select(schema_class).where(
                col(schema_class.id).in_(resource_ids)
            )
            resources = session.exec(query).all()
            for resource in resources:
                resources_by_key[(resource_type, resource.id)] = resource

        resolved_resources: List[BaseSchema] = []
        for tag_resource in tag_resources:
            key = (tag_resource.resource_type, tag_resource.resource_id)
            try:
                resolved_resources.append(resources_by_key[key])
            except KeyError:
                raise KeyError(
                    f"{tag_resource.resource_type.value} with ID "
                    f"`{tag_resource.resource_id}` not found."
                )

        return resolved_resources

    def get_resources_from_tag_resources(
        self,
        tag_resources: List[TagResourceRequest],
    ) -> List[Any]:
        """Get resource models referenced by tag resource requests in bulk.

        Args:
            tag_resources: The tag resource requests.

        Returns:
            The resource models referenced by the tag resource requests.
        """
        with Session(self.engine) as session:
            resources = self._get_resources_from_tag_resources(
                tag_resources=tag_resources, session=session
            )
            return [resource.to_model() for resource in resources]

    def _get_tag_schema(
        self,
        tag_name_or_id: Union[str, UUID],
        session: Session,
    ) -> TagSchema:
        """Gets a tag schema by name or ID.

        This is a helper method that is used in various places to find a tag
        by its name or ID.

        Args:
            tag_name_or_id: The name or ID of the tag to get.
            session: The database session to use.

        Returns:
            The tag schema.
        """
        return self._get_schema_by_name_or_id(
            object_name_or_id=tag_name_or_id,
            schema_class=TagSchema,
            session=session,
        )

    def _attach_tags_to_resources(
        self,
        tags: Optional[Sequence[Union[str, tag_utils.Tag]]],
        resources: Union[BaseSchema, Sequence[BaseSchema]],
        session: Session,
    ) -> None:
        """Attaches multiple tags to multiple resources.

        Args:
            tags: The list of tags to attach.
            resources: The list of resources to attach the tags to.
            session: The database session to use.

        Raises:
            ValueError: If a tag exists but doesn't match the same exclusive
                setting.
        """
        if tags is None:
            return

        tag_schemas = []
        for tag in tags:
            # Check if the tag is a string that can be converted to a UUID
            if isinstance(tag, str):
                try:
                    tag_uuid = UUID(tag)
                except ValueError:
                    # Not a valid UUID string, proceed normally
                    pass
                else:
                    tag_schema = self._get_schema_by_id(
                        resource_id=tag_uuid,
                        schema_class=TagSchema,
                        session=session,
                    )
                    tag_schemas.append(tag_schema)
                    continue

            try:
                if isinstance(tag, tag_utils.Tag):
                    tag_request = tag.to_request()
                else:
                    tag_request = TagRequest(name=tag)

                tag_schemas.append(
                    self._create_tag_schema(
                        tag=tag_request,
                        session=session,
                    )
                )
            except EntityExistsError:
                if isinstance(tag, tag_utils.Tag):
                    tag_schema = self._get_tag_schema(tag.name, session)
                    if bool(tag.exclusive) != tag_schema.exclusive:
                        raise ValueError(
                            f"Tag `{tag_schema.name}` has been defined as "
                            f"{'an exclusive' if tag_schema.exclusive else 'a non-exclusive'} "
                            "tag. Please update it before attaching it to resources."
                        )
                else:
                    tag_schema = self._get_tag_schema(tag, session)

                tag_schemas.append(tag_schema)

        resources = (
            [resources] if isinstance(resources, BaseSchema) else resources
        )

        tag_resources: List[
            Tuple[TagSchema, TaggableResourceTypes, BaseSchema]
        ] = []

        for resource in resources:
            resource_type = self._get_taggable_resource_type(resource=resource)
            for tag_schema in tag_schemas:
                tag_resources.append((tag_schema, resource_type, resource))

        self._create_tag_resource_schemas(
            tag_resources=tag_resources, session=session
        )

    def _detach_tags_from_resources(
        self,
        tags: Optional[Sequence[Union[str, UUID, tag_utils.Tag]]],
        resources: Union[BaseSchema, List[BaseSchema]],
        session: Session,
    ) -> None:
        """Detaches multiple tags from multiple resources.

        Args:
            tags: The list of tags to detach.
            resources: The list of resources to detach the tags from.
            session: The database session to use.
        """
        if tags is None:
            return

        tag_schemas = []
        for tag in tags:
            try:
                if isinstance(tag, tag_utils.Tag):
                    tag_schemas.append(self._get_tag_schema(tag.name, session))
                else:
                    tag_schemas.append(
                        self._get_tag_schema(
                            tag_name_or_id=tag, session=session
                        )
                    )
            except KeyError:
                continue

        resources = (
            [resources] if isinstance(resources, BaseSchema) else resources
        )

        tag_resources = []

        for tag_schema in tag_schemas:
            for resource in resources:
                resource_type = self._get_taggable_resource_type(
                    resource=resource
                )
                tag_resources.append(
                    TagResourceRequest(
                        tag_id=tag_schema.id,
                        resource_id=resource.id,
                        resource_type=resource_type,
                    )
                )

        self._delete_tag_resource_schemas(
            tag_resources=tag_resources, session=session
        )

    def _create_tag_schema(
        self, tag: TagRequest, session: Session
    ) -> TagSchema:
        """Creates a new tag schema.

        Args:
            session: The database session to use.
            tag: the tag to be created.

        Returns:
            The newly created tag schema.

        Raises:
            EntityExistsError: If a tag with the same name
                already exists.
        """
        validate_name(tag)
        self._set_request_user_id(request_model=tag, session=session)

        tag_schema = TagSchema.from_request(tag)
        session.add(tag_schema)

        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise EntityExistsError(
                f"Tag with name `{tag.name}` already exists."
            )
        return tag_schema

    @track_decorator(AnalyticsEvent.CREATED_TAG)
    def create_tag(self, tag: TagRequest) -> TagResponse:
        """Creates a new tag.

        Args:
            tag: the tag to be created.

        Returns:
            The newly created tag.
        """
        with Session(self.engine) as session:
            tag_schema = self._create_tag_schema(tag=tag, session=session)
            return tag_schema.to_model(
                include_metadata=True, include_resources=True
            )

    def delete_tag(
        self,
        tag_id: UUID,
    ) -> None:
        """Deletes a tag.

        Args:
            tag_id: id of the tag to delete.
        """
        with Session(self.engine) as session:
            tag = self._get_schema_by_id(
                resource_id=tag_id,
                schema_class=TagSchema,
                session=session,
            )
            session.delete(tag)
            session.commit()

    def get_tag(
        self,
        tag_id: UUID,
        hydrate: bool = True,
    ) -> TagResponse:
        """Get an existing tag.

        Args:
            tag_id: id of the tag to be retrieved.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            The tag of interest.
        """
        with Session(self.engine) as session:
            return self._get_schema_by_id(
                resource_id=tag_id,
                schema_class=TagSchema,
                session=session,
            ).to_model(include_metadata=hydrate, include_resources=True)

    def list_tags(
        self,
        tag_filter_model: TagFilter,
        hydrate: bool = False,
    ) -> Page[TagResponse]:
        """Get all tags by filter.

        Args:
            tag_filter_model: All filter parameters including pagination params.
            hydrate: Flag deciding whether to hydrate the output model(s)
                by including metadata fields in the response.

        Returns:
            A page of all tags.
        """
        with Session(self.engine) as session:
            query = select(TagSchema)
            return self.filter_and_paginate(
                session=session,
                query=query,
                table=TagSchema,
                filter_model=tag_filter_model,
                hydrate=hydrate,
            )

    def update_tag(
        self,
        tag_id: UUID,
        tag_update_model: TagUpdate,
    ) -> TagResponse:
        """Update tag.

        Args:
            tag_id: id of the tag to be updated.
            tag_update_model: Tag to use for the update.

        Returns:
            An updated tag.

        Raises:
            ValueError: If the tag can not be converted to an exclusive tag due
                to it being associated to multiple entities.
        """
        with Session(self.engine) as session:
            tag = self._get_schema_by_id(
                resource_id=tag_id,
                schema_class=TagSchema,
                session=session,
            )
            self._verify_name_uniqueness(
                resource=tag_update_model,
                schema=tag,
                session=session,
            )

            if tag_update_model.exclusive is True:
                error_messages = []

                # Define allowed resource types for exclusive tags
                allowed_resource_types = [
                    TaggableResourceTypes.PIPELINE_RUN.value,
                    TaggableResourceTypes.ARTIFACT_VERSION.value,
                    TaggableResourceTypes.RUN_TEMPLATE.value,
                    TaggableResourceTypes.PIPELINE_SNAPSHOT.value,
                ]

                # Check if tag is associated with any non-allowed resource types
                non_allowed_resources_query = (
                    select(TagResourceSchema.resource_type)
                    .where(
                        TagResourceSchema.tag_id == tag.id,
                        TagResourceSchema.resource_type.not_in(  # type: ignore[attr-defined]
                            allowed_resource_types
                        ),
                    )
                    .distinct()
                )

                non_allowed_resources = session.exec(
                    non_allowed_resources_query
                ).all()
                if non_allowed_resources:
                    error_message = (
                        f"The tag `{tag.name}` cannot be made "
                        "exclusive because it is associated with "
                        "non-allowed resource types: "
                        f"{', '.join(non_allowed_resources)}. "
                        "Exclusive tags can only be applied "
                        "to pipeline runs, artifact versions, "
                        "and run templates."
                    )
                    error_messages.append(error_message)

                for resource_type, resource_id, scope_id in [
                    (
                        TaggableResourceTypes.PIPELINE_RUN,
                        PipelineRunSchema.id,
                        PipelineRunSchema.pipeline_id,
                    ),
                    (
                        TaggableResourceTypes.ARTIFACT_VERSION,
                        ArtifactVersionSchema.id,
                        ArtifactVersionSchema.artifact_id,
                    ),
                    (
                        TaggableResourceTypes.RUN_TEMPLATE,
                        RunTemplateSchema.id,
                        None,  # Special case - will be handled differently
                    ),
                    (
                        TaggableResourceTypes.PIPELINE_SNAPSHOT,
                        PipelineSnapshotSchema.id,
                        PipelineSnapshotSchema.pipeline_id,
                    ),
                ]:
                    # Special handling for run templates as they don't have direct pipeline_id
                    if resource_type == TaggableResourceTypes.RUN_TEMPLATE:
                        query = (
                            select(
                                PipelineSnapshotSchema.pipeline_id,
                                func.count().label("count"),
                            )
                            .select_from(RunTemplateSchema)
                            .join(
                                TagResourceSchema,
                                and_(
                                    TagResourceSchema.resource_id
                                    == RunTemplateSchema.id,
                                    TagResourceSchema.resource_type
                                    == "run_template",
                                ),
                            )
                            .join(
                                PipelineSnapshotSchema,
                                RunTemplateSchema.source_snapshot_id  # type: ignore[arg-type]
                                == PipelineSnapshotSchema.id,
                            )
                            .where(TagResourceSchema.tag_id == tag.id)
                            .group_by(PipelineSnapshotSchema.pipeline_id)  # type: ignore[arg-type]
                        )

                        results = session.exec(query).all()
                        conflicts = [k for k, v in results if v > 1]
                        if conflicts:
                            error_message = (
                                f"The tag `{tag.name}` is associated with multiple entries of "
                                f"`{resource_type.value}`s that share the same pipeline_id"
                            )
                            error_message += f": {conflicts}"
                            error_messages.append(error_message)
                    else:
                        check, error = self._exclusive_check_for_existing_tags(
                            tag=tag,
                            session=session,
                            resource_type=resource_type,
                            resource_id_column=resource_id,
                            scope_id_column=scope_id,
                        )
                        if check is False:
                            error_messages.append(error)

                if error_messages:
                    raise ValueError(
                        "\n".join(error_messages)
                        + "\nYou can only convert a tag into an exclusive tag "
                        "if the conflicts mentioned above are resolved."
                    )

            tag.update(update=tag_update_model)
            session.add(tag)
            session.commit()

            # Refresh the tag that was just created
            session.refresh(tag)
            return tag.to_model(include_metadata=True, include_resources=True)

    @staticmethod
    def _exclusive_check_for_existing_tags(
        tag: TagSchema,
        session: Session,
        resource_type: TaggableResourceTypes,
        resource_id_column: Any,
        scope_id_column: Any,
    ) -> Tuple[bool, str]:
        query = (
            select(scope_id_column, func.count().label("count"))
            .join(
                TagResourceSchema,
                and_(
                    TagResourceSchema.resource_id == resource_id_column,
                    TagResourceSchema.resource_type == resource_type,
                ),
            )
            .where(TagResourceSchema.tag_id == tag.id)
            .group_by(scope_id_column)
        )
        results = session.exec(query).all()
        conflicts = [k for k, v in results if v > 1]
        if conflicts:
            error_message = (
                f"The tag `{tag.name}` is associated with multiple entries of "
                f"`{resource_type.value}`s"
            )

            if resource_id_column != scope_id_column:
                error_message += (
                    f" that share the same `{scope_id_column.name}`s"
                )
            error_message += f": {conflicts}"
            return False, error_message

        return True, ""

    def _get_tag_resource_schema(
        self,
        tag_resource: TagResourceRequest,
        session: Session,
    ) -> TagResourceSchema:
        """Gets a tag model schema.

        Args:
            tag_resource: The tag resource to get.
            session: The database session to use.

        Returns:
            The tag resource schema.

        Raises:
            KeyError: if a relationship between the tag and the resource does
                not exist.
        """
        schema = session.exec(
            select(TagResourceSchema).where(
                TagResourceSchema.tag_id == tag_resource.tag_id,
                TagResourceSchema.resource_id == tag_resource.resource_id,
                TagResourceSchema.resource_type
                == tag_resource.resource_type.value,
            )
        ).first()
        if schema is None:
            raise KeyError(
                f"Tag `{tag_resource.tag_id}` is not currently assigned to "
                f"{tag_resource.resource_type.value} with ID "
                f"`{tag_resource.resource_id}`."
            )
        return schema

    def _create_tag_resource_schemas(
        self,
        tag_resources: List[
            Tuple[TagSchema, TaggableResourceTypes, BaseSchema]
        ],
        session: Session,
    ) -> List[TagResourceSchema]:
        """Creates a set of tag resource relationships.

        Args:
            tag_resources: the tag resource relationships to be created.
            session: The database session to use.

        Returns:
            The newly created tag resource relationships.

        Raises:
            ValueError: If an exclusive tag is being attached
                to multiple resources of the same type within the same scope.
            EntityExistsError: If a tag resource already exists.
        """
        max_retries = 10

        for _ in range(max_retries):
            tag_resource_schemas = []
            tag_resources_to_create: Set[
                Tuple[UUID, UUID, TaggableResourceTypes]
            ] = set()

            for tag_schema, resource_type, resource in tag_resources:
                if (
                    tag_schema.id,
                    resource.id,
                    resource_type,
                ) in tag_resources_to_create:
                    continue
                try:
                    existing_schema = self._get_tag_resource_schema(
                        tag_resource=TagResourceRequest(
                            tag_id=tag_schema.id,
                            resource_id=resource.id,
                            resource_type=resource_type,
                        ),
                        session=session,
                    )
                except KeyError:
                    pass
                else:
                    logger.debug(
                        f"Tag `{tag_schema.name}` is already assigned to "
                        f"{resource_type.value} with ID: `{resource.id}`."
                    )
                    tag_resource_schemas.append(existing_schema)
                    continue

                tag_resource_schema = TagResourceSchema.from_request(
                    TagResourceRequest(
                        tag_id=tag_schema.id,
                        resource_id=resource.id,
                        resource_type=resource_type,
                    )
                )
                session.add(tag_resource_schema)
                tag_resource_schemas.append(tag_resource_schema)

                # If the tag is an exclusive tag, apply the check and attach/detach accordingly
                if tag_schema.exclusive:
                    scope_ids: Dict[
                        TaggableResourceTypes, List[Union[UUID, int]]
                    ] = defaultdict(list)
                    detach_resources: List[TagResourceRequest] = []

                    if isinstance(resource, PipelineRunSchema):
                        if resource.pipeline_id:
                            scope_ids[
                                TaggableResourceTypes.PIPELINE_RUN
                            ].append(resource.pipeline_id)

                            other_runs_with_same_tag = self.list_runs(
                                PipelineRunFilter(
                                    id=f"notequals:{resource.id}",
                                    project=resource.project.id,
                                    pipeline_id=resource.pipeline_id,
                                    tags=[tag_schema.name],
                                )
                            )
                            if other_runs_with_same_tag.items:
                                detach_resources.append(
                                    TagResourceRequest(
                                        tag_id=tag_schema.id,
                                        resource_id=other_runs_with_same_tag.items[
                                            0
                                        ].id,
                                        resource_type=TaggableResourceTypes.PIPELINE_RUN,
                                    )
                                )
                    elif isinstance(resource, ArtifactVersionSchema):
                        if resource.artifact_id:
                            scope_ids[
                                TaggableResourceTypes.ARTIFACT_VERSION
                            ].append(resource.artifact_id)

                            other_versions_with_same_tag = (
                                self.list_artifact_versions(
                                    ArtifactVersionFilter(
                                        id=f"notequals:{resource.id}",
                                        project=resource.project.id,
                                        artifact_id=resource.artifact_id,
                                        tags=[tag_schema.name],
                                    )
                                )
                            )
                            if other_versions_with_same_tag.items:
                                detach_resources.append(
                                    TagResourceRequest(
                                        tag_id=tag_schema.id,
                                        resource_id=other_versions_with_same_tag.items[
                                            0
                                        ].id,
                                        resource_type=TaggableResourceTypes.ARTIFACT_VERSION,
                                    )
                                )
                    elif isinstance(resource, RunTemplateSchema):
                        scope_id = None
                        if resource.source_snapshot:
                            if resource.source_snapshot.pipeline_id:
                                scope_id = resource.source_snapshot.pipeline_id
                                scope_ids[
                                    TaggableResourceTypes.RUN_TEMPLATE
                                ].append(scope_id)

                                older_templates = self.list_run_templates(
                                    RunTemplateFilter(
                                        id=f"notequals:{resource.id}",
                                        project=resource.project.id,
                                        pipeline_id=scope_id,
                                        tags=[tag_schema.name],
                                    )
                                )
                                if older_templates.items:
                                    detach_resources.append(
                                        TagResourceRequest(
                                            tag_id=tag_schema.id,
                                            resource_id=older_templates.items[
                                                0
                                            ].id,
                                            resource_type=TaggableResourceTypes.RUN_TEMPLATE,
                                        )
                                    )
                    elif isinstance(resource, PipelineSnapshotSchema):
                        scope_id = resource.pipeline_id
                        scope_ids[
                            TaggableResourceTypes.PIPELINE_SNAPSHOT
                        ].append(scope_id)

                        # TODO: This is very inefficient, we should use a
                        # better query
                        older_snapshots = self.list_snapshots(
                            PipelineSnapshotFilter(
                                id=f"notequals:{resource.id}",
                                project=resource.project.id,
                                pipeline=scope_id,
                                tags=[tag_schema.name],
                            )
                        )
                        if older_snapshots.items:
                            detach_resources.append(
                                TagResourceRequest(
                                    tag_id=tag_schema.id,
                                    resource_id=older_snapshots.items[0].id,
                                    resource_type=TaggableResourceTypes.PIPELINE_SNAPSHOT,
                                )
                            )
                    elif isinstance(resource, DeploymentSchema):
                        if not resource.snapshot:
                            continue
                        scope_id = resource.snapshot.pipeline_id
                        scope_ids[TaggableResourceTypes.DEPLOYMENT].append(
                            scope_id
                        )

                        # TODO: This is very inefficient, we should use a
                        # better query
                        older_deployments = self.list_deployments(
                            DeploymentFilter(
                                id=f"notequals:{resource.id}",
                                project=resource.project.id,
                                pipeline=scope_id,
                                tags=[tag_schema.name],
                            )
                        )
                        if older_deployments.items:
                            detach_resources.append(
                                TagResourceRequest(
                                    tag_id=tag_schema.id,
                                    resource_id=older_deployments.items[0].id,
                                    resource_type=TaggableResourceTypes.DEPLOYMENT,
                                )
                            )
                    else:
                        raise ValueError(
                            "Can not attach exclusive tag to resource of type "
                            f"{resource_type.value} with ID: `{resource.id}`. "
                            "Exclusive tag functionality only works for "
                            "pipeline runs, pipeline snapshots, pipeline "
                            "deployments and artifact versions"
                        )

                    # Check for duplicate IDs in any of the scope_ids list
                    for resource_type, id_list in scope_ids.items():
                        if len(id_list) != len(set(id_list)):
                            raise ValueError(
                                f"You are trying to attach an exclusive tag to "
                                f"multiple {resource_type.value}s within the "
                                "same scope. This is not allowed."
                            )

                    if detach_resources:
                        self._delete_tag_resource_schemas(
                            tag_resources=detach_resources,
                            session=session,
                            # Don't commit the session here, because we want
                            # to have one big mega-transaction.
                            commit=False,
                        )

                tag_resources_to_create.add(
                    (tag_schema.id, resource.id, resource_type)
                )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                continue
            else:
                break
        else:
            raise EntityExistsError(
                f"Failed to create tag resources after {max_retries} retries. "
                "Some of the tag resources already exist. Please try again later."
            )
        return tag_resource_schemas

    def create_tag_resource(
        self, tag_resource: TagResourceRequest
    ) -> TagResourceResponse:
        """Creates a new tag resource relationship.

        Args:
            tag_resource: the tag resource relationship to be created.

        Returns:
            The newly created tag resource relationship.
        """
        return self.batch_create_tag_resource(tag_resources=[tag_resource])[0]

    def _batch_create_tag_resource(
        self,
        tag_resources: List[TagResourceRequest],
        resolved_resources: List[BaseSchema],
        session: Session,
    ) -> List[TagResourceResponse]:
        """Create a batch of tag resource relationships.

        Args:
            tag_resources: The tag resource relationships to be created.
            resolved_resources: The resources referenced by the tag resource
                requests.
            session: The database session to use.

        Returns:
            The newly created tag resource relationships.
        """
        resources: List[
            Tuple[TagSchema, TaggableResourceTypes, BaseSchema]
        ] = []
        for tag_resource, resource in zip(tag_resources, resolved_resources):
            tag_schema = self._get_tag_schema(
                tag_name_or_id=tag_resource.tag_id,
                session=session,
            )
            resources.append(
                (
                    tag_schema,
                    tag_resource.resource_type,
                    resource,
                )
            )

        return [
            r.to_model()
            for r in self._create_tag_resource_schemas(
                tag_resources=resources, session=session
            )
        ]

    def batch_create_tag_resource(
        self, tag_resources: List[TagResourceRequest]
    ) -> List[TagResourceResponse]:
        """Create a batch of tag resource relationships.

        Args:
            tag_resources: The tag resource relationships to be created.

        Returns:
            The newly created tag resource relationships.
        """
        with Session(self.engine) as session:
            resolved_resources = self._get_resources_from_tag_resources(
                tag_resources=tag_resources, session=session
            )
            return self._batch_create_tag_resource(
                tag_resources=tag_resources,
                resolved_resources=resolved_resources,
                session=session,
            )

    def _delete_tag_resource_schemas(
        self,
        tag_resources: List[TagResourceRequest],
        session: Session,
        commit: bool = True,
    ) -> None:
        """Deletes a set of tag resource relationships.

        Args:
            tag_resources: The set of tag resource relationships to delete.
            session: The database session to use.
            commit: Whether to commit the session after deleting the tag
                resource relationships.
        """
        for tag_resource in tag_resources:
            try:
                tag_resource_schema = self._get_tag_resource_schema(
                    tag_resource=tag_resource,
                    session=session,
                )
            except KeyError:
                logger.warning(
                    f"Tag `{tag_resource.tag_id}` is not currently assigned to "
                    f"{tag_resource.resource_type.value} with ID "
                    f"`{tag_resource.resource_id}`."
                )
                continue
            else:
                session.delete(tag_resource_schema)

        if commit:
            session.commit()

    def delete_tag_resource(
        self,
        tag_resource: TagResourceRequest,
    ) -> None:
        """Deletes a tag resource relationship.

        Args:
            tag_resource: The tag resource relationship to delete.
        """
        self.batch_delete_tag_resource(tag_resources=[tag_resource])

    def batch_delete_tag_resource(
        self, tag_resources: List[TagResourceRequest]
    ) -> None:
        """Delete a batch of tag resource relationships.

        Args:
            tag_resources: The tag resource relationships to be deleted.
        """
        with Session(self.engine) as session:
            self._delete_tag_resource_schemas(
                tag_resources=tag_resources,
                session=session,
            )
