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
import atexit
import json
import os
import random
import time
import uuid
from contextlib import ExitStack as does_not_raise
from datetime import datetime, timedelta
from string import ascii_lowercase
from threading import Thread
from typing import Dict, List, Optional, Tuple, Union
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from tests.integration.functional.utils import sample_name
from tests.integration.functional.zen_stores.utils import (
    CodeRepositoryContext,
    ComponentContext,
    CrudTestConfig,
    LoginContext,
    ModelContext,
    PipelineRunContext,
    SecretContext,
    ServiceAccountContext,
    ServiceConnectorContext,
    ServiceConnectorTypeContext,
    StackContext,
    UserContext,
    list_of_entities,
)
from tests.unit.pipelines.test_build_utils import (
    StubLocalRepositoryContext,
)
from zenml import Model, Tag, add_tags, log_metadata, pipeline, step
from zenml.client import Client
from zenml.code_repositories import BaseCodeRepository
from zenml.config.pipeline_configurations import PipelineConfiguration
from zenml.config.source import Source, SourceType
from zenml.config.step_configurations import Step, StepConfiguration, StepSpec
from zenml.constants import (
    ACTIVATE,
    DEACTIVATE,
    DEFAULT_PROJECT_NAME,
    DEFAULT_STACK_AND_COMPONENT_NAME,
    DEFAULT_USERNAME,
    USERS,
)
from zenml.enums import (
    ArtifactSaveType,
    ArtifactType,
    ColorVariants,
    CuratedVisualizationSize,
    ExecutionStatus,
    MetadataResourceTypes,
    ModelStages,
    RunWaitConditionLeaseMode,
    RunWaitConditionResolution,
    RunWaitConditionStatus,
    RunWaitConditionType,
    StackComponentType,
    StoreType,
    TaggableResourceTypes,
    VisualizationResourceTypes,
    VisualizationType,
)
from zenml.exceptions import (
    AuthorizationException,
    EntityExistsError,
    IllegalOperationError,
)
from zenml.metadata.metadata_types import MetadataTypeEnum
from zenml.models import (
    APIKey,
    APIKeyFilter,
    APIKeyRequest,
    APIKeyRotateRequest,
    APIKeyUpdate,
    ArtifactRequest,
    ArtifactVersionFilter,
    ArtifactVersionRequest,
    ArtifactVersionResponse,
    ArtifactVisualizationRequest,
    ComponentFilter,
    ComponentRequest,
    ComponentUpdate,
    CuratedVisualizationRequest,
    CuratedVisualizationUpdate,
    DeploymentRequest,
    ModelFilter,
    ModelRequest,
    ModelUpdate,
    ModelVersionArtifactFilter,
    ModelVersionArtifactRequest,
    ModelVersionFilter,
    ModelVersionPipelineRunFilter,
    ModelVersionPipelineRunRequest,
    ModelVersionRequest,
    ModelVersionUpdate,
    PipelineRequest,
    PipelineRunFilter,
    PipelineRunRequest,
    PipelineRunResponse,
    PipelineRunUpdate,
    PipelineSnapshotRequest,
    ProjectFilter,
    ProjectRequest,
    ProjectUpdate,
    RunMetadataRequest,
    RunMetadataResource,
    RunWaitConditionLeaseUpdate,
    RunWaitConditionRequest,
    RunWaitConditionResolveRequest,
    ScheduleRequest,
    ServiceAccountFilter,
    ServiceAccountRequest,
    ServiceAccountUpdate,
    ServiceConnectorConfiguration,
    ServiceConnectorFilter,
    ServiceConnectorUpdate,
    StackFilter,
    StackRequest,
    StackUpdate,
    StepRunFilter,
    StepRunRequest,
    StepRunResponse,
    StepRunUpdate,
    TagResourceRequest,
    UserFilter,
    UserRequest,
    UserResponse,
    UserUpdate,
)
from zenml.utils import code_repository_utils, source_utils
from zenml.utils.enum_utils import StrEnum
from zenml.utils.time_utils import utc_now
from zenml.zen_stores.rest_zen_store import RestZenStore
from zenml.zen_stores.sql_zen_store import SqlZenStore

_ORIGINAL_INITIALIZE_DATABASE = SqlZenStore._initialize_database


def _patched_initialize_database(self):
    try:
        _ORIGINAL_INITIALIZE_DATABASE(self)
    except (OperationalError, ProgrammingError) as error:
        message = str(error).lower()
        if (
            "no such column: stack.environment" in message
            or "unknown column 'stack.environment'" in message
        ):
            self.migrate_database()
            _ORIGINAL_INITIALIZE_DATABASE(self)
        else:
            raise


SqlZenStore._initialize_database = _patched_initialize_database


def _count_statements(store: SqlZenStore, call) -> int:
    """Run `call` and return how many SQL statements it sent to the store."""
    statements = []

    def capture_statement(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    event.listen(store.engine, "before_cursor_execute", capture_statement)
    try:
        call()
    finally:
        event.remove(store.engine, "before_cursor_execute", capture_statement)
    return len(statements)


def _restore_sql_zen_store_initialize_database() -> None:
    SqlZenStore._initialize_database = _ORIGINAL_INITIALIZE_DATABASE


atexit.register(_restore_sql_zen_store_initialize_database)

DEFAULT_NAME = "default"

# .--------------.
# | GENERIC CRUD |
# '--------------'


@pytest.mark.parametrize(
    "crud_test_config",
    list_of_entities,
    ids=[e.entity_name for e in list_of_entities],
)
def test_basic_crud_for_entity(crud_test_config: CrudTestConfig):
    """Tests the basic crud operations for a given entity."""

    zs = Client().zen_store

    if not isinstance(zs, tuple(crud_test_config.supported_zen_stores)):
        pytest.skip(
            f"Test only applies to "
            f"{[c.__name__ for c in crud_test_config.supported_zen_stores]}"
        )

    # Test the creation
    created_entity = crud_test_config.create()

    # Test that the create method returns a hydrated model, if applicable
    if hasattr(created_entity, "metadata"):
        assert created_entity.metadata is not None

    # Test the list method
    entities_list = crud_test_config.list_method(
        crud_test_config.filter_model(id=created_entity.id)
    )
    assert entities_list.total == 1
    entity = entities_list.items[0]
    assert entity == created_entity

    # Test that the list method returns a non-hydrated model, if applicable
    if hasattr(entity, "metadata"):
        assert entity.metadata is None

        # Try to hydrate the entity
        entity.get_metadata()
        assert entity.metadata is not None

        # Test that the list method has a `hydrate` argument
        entities_list = crud_test_config.list_method(
            crud_test_config.filter_model(id=created_entity.id),
            hydrate=True,
        )
        assert entities_list.total == 1
        entity = entities_list.items[0]
        assert entity.metadata is not None

    # Test filtering by name if applicable
    if "name" in created_entity.model_fields and created_entity.name:
        entities_list = crud_test_config.list_method(
            crud_test_config.filter_model(name=created_entity.name)
        )
        assert entities_list.total == 1
        entity = entities_list.items[0]
        assert entity == created_entity

    # Test the get method
    entity = crud_test_config.get_method(created_entity.id)
    assert entity == created_entity

    # Test that the get method returns a hydrated model, if applicable
    if hasattr(entity, "metadata"):
        assert entity.metadata is not None

        # Test that the get method has a `hydrate` argument
        unhydrated_entity = crud_test_config.get_method(
            created_entity.id, hydrate=False
        )
        assert unhydrated_entity.metadata is None

        # Try to hydrate the entity
        unhydrated_entity.get_metadata()
        assert unhydrated_entity.metadata is not None

    # Test the update method if applicable
    if crud_test_config.update_model:
        updated_entity = crud_test_config.update()
        # Ids should remain the same
        assert updated_entity.id == created_entity.id
        # Something in the Model should have changed
        assert (
            updated_entity.model_dump_json()
            != created_entity.model_dump_json()
        )

        # Test that the update method returns a hydrated model, if applicable
        if hasattr(updated_entity, "metadata"):
            assert updated_entity.metadata is not None

    # Test the delete method
    crud_test_config.delete()
    with pytest.raises(KeyError):
        crud_test_config.get_method(created_entity.id)
    entities_list = crud_test_config.list_method(
        crud_test_config.filter_model(id=created_entity.id)
    )
    assert entities_list.total == 0

    # Cleanup
    crud_test_config.cleanup()


def test_project_metadata_crud():
    """Tests project metadata persistence and update semantics."""
    zen_store = Client().zen_store
    project_metadata = {
        "kitaru": {
            "version": 1,
            "catalog": {
                "models": [
                    {"name": "classifier", "tags": ["production", "v1"]}
                ]
            },
        },
        "other": {"enabled": True},
    }
    project = zen_store.create_project(
        ProjectRequest(
            name=sample_name("project_metadata"),
            project_metadata=project_metadata,
        )
    )

    try:
        assert project.metadata is not None
        assert project.project_metadata == project_metadata

        unhydrated_project = zen_store.get_project(project.id, hydrate=False)
        assert unhydrated_project.metadata is None
        assert unhydrated_project.project_metadata == project_metadata
        assert unhydrated_project.metadata is not None

        updated_project = zen_store.update_project(
            project.id, ProjectUpdate(description="Updated description")
        )
        assert updated_project.project_metadata == project_metadata

        replacement = {
            "kitaru": {
                "version": 2,
                "catalog": {"models": [{"name": "regressor"}]},
            }
        }
        updated_project = zen_store.update_project(
            project.id, ProjectUpdate(project_metadata=replacement)
        )
        assert updated_project.project_metadata == replacement

        updated_project = zen_store.update_project(
            project.id, ProjectUpdate(project_metadata={})
        )
        assert updated_project.project_metadata == {}
    finally:
        zen_store.delete_project(project.id)


@pytest.mark.parametrize(
    "crud_test_config",
    list_of_entities,
    ids=[e.entity_name for e in list_of_entities],
)
def test_create_entity_twice_fails(crud_test_config: CrudTestConfig):
    """Tests getting a non-existent entity by id."""
    zs = Client().zen_store

    if not isinstance(zs, tuple(crud_test_config.supported_zen_stores)):
        pytest.skip(
            f"Test only applies to "
            f"{[c.__name__ for c in crud_test_config.supported_zen_stores]}"
        )

    entity_name = crud_test_config.entity_name
    if entity_name in {"build", "snapshot"}:
        pytest.skip(f"Duplicates of {entity_name} are allowed.")

    # First creation is successful
    crud_test_config.create()

    # Second one fails
    with pytest.raises(EntityExistsError):
        crud_test_config.create()

    # Cleanup
    crud_test_config.cleanup()


@pytest.mark.parametrize(
    "crud_test_config",
    list_of_entities,
    ids=[e.entity_name for e in list_of_entities],
)
def test_get_nonexistent_entity_fails(crud_test_config: CrudTestConfig):
    """Tests getting a non-existent entity by id."""
    zs = Client().zen_store

    if not isinstance(zs, tuple(crud_test_config.supported_zen_stores)):
        pytest.skip(
            f"Test only applies to "
            f"{[c.__name__ for c in crud_test_config.supported_zen_stores]}"
        )

    with pytest.raises(KeyError):
        crud_test_config.get_method(uuid.uuid4())


@pytest.mark.parametrize(
    "crud_test_config",
    list_of_entities,
    ids=[e.entity_name for e in list_of_entities],
)
def test_updating_nonexisting_entity_raises_error(
    crud_test_config: CrudTestConfig,
):
    """Tests updating a nonexistent entity raises an error."""
    zs = Client().zen_store

    if not isinstance(zs, tuple(crud_test_config.supported_zen_stores)):
        pytest.skip(
            f"Test only applies to "
            f"{[c.__name__ for c in crud_test_config.supported_zen_stores]}"
        )

    if crud_test_config.update_model:
        # Update the created entity
        update_model = crud_test_config.update_model
        with pytest.raises(KeyError):
            crud_test_config.update_method(uuid.uuid4(), update_model)
    else:
        pytest.skip(
            "For entities that do not support updates, this test is not run."
        )


@pytest.mark.parametrize(
    "crud_test_config",
    list_of_entities,
    ids=[e.entity_name for e in list_of_entities],
)
def test_deleting_nonexistent_entity_raises_error(
    crud_test_config: CrudTestConfig,
):
    """Tests deleting a nonexistent resource raises an error."""
    zs = Client().zen_store

    if not isinstance(zs, tuple(crud_test_config.supported_zen_stores)):
        pytest.skip(
            f"Test only applies to "
            f"{[c.__name__ for c in crud_test_config.supported_zen_stores]}"
        )

    with pytest.raises(KeyError):
        crud_test_config.delete_method(uuid.uuid4())


# .----------.
# | PROJECTS |
# '----------'


def test_only_one_default_project_present():
    """Tests that one and only one default project is present."""
    client = Client()
    assert (
        len(client.zen_store.list_projects(ProjectFilter(name="default"))) == 1
    )


def test_updating_default_project_fails():
    """Tests updating the default project."""
    client = Client()

    default_project = client.zen_store.get_project(DEFAULT_PROJECT_NAME)
    assert default_project.name == DEFAULT_PROJECT_NAME
    project_update = ProjectUpdate(
        name="aria_project",
        description="Aria has taken possession of this project.",
    )
    with pytest.raises(IllegalOperationError):
        client.zen_store.update_project(
            project_id=default_project.id,
            project_update=project_update,
        )


def test_deleting_default_project_fails():
    """Tests deleting the default project."""
    client = Client()
    with pytest.raises(IllegalOperationError):
        client.zen_store.delete_project(DEFAULT_NAME)


#  .------.
# | USERS |
# '-------'


class TestAdminUser:
    default_pwd = "".join(random.choices(ascii_lowercase, k=10))

    def test_creation_as_admin_and_non_admin(self):
        """Tests creating a user as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        with UserContext(login=True, is_admin=False):
            zen_store: RestZenStore = Client().zen_store
            # this is not allowed for non-admin users
            with pytest.raises(IllegalOperationError):
                zen_store.create_user(
                    UserRequest(
                        name=sample_name("test_user"),
                        password=self.default_pwd,
                        is_admin=False,
                    )
                )

    def test_secret_operations_require_admin_without_rbac(self):
        """Tests secret backup and restore require admin without RBAC."""
        if not isinstance(Client().zen_store, RestZenStore):
            pytest.skip("Secret operations admin checks run over REST.")

        with UserContext(
            password=self.default_pwd, login=True, is_admin=False
        ):
            zen_store: RestZenStore = Client().zen_store

            with pytest.raises(IllegalOperationError):
                zen_store.backup_secrets()

            with pytest.raises(IllegalOperationError):
                zen_store.restore_secrets()

    def test_listing_users(self):
        """Tests listing users as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            zen_store: RestZenStore = Client().zen_store
            users = zen_store.list_users(UserFilter())
            assert users.total >= 2

            # this is limited to self only for non-admin users
            with LoginContext(
                user_name=test_user.name, password=self.default_pwd
            ):
                zen_store = Client().zen_store
                users = zen_store.list_users(UserFilter())
                assert users.total == 1

    def test_get_users(self):
        """Tests getting users as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            zen_store: RestZenStore = Client().zen_store

            user = zen_store.get_user(test_user.name)
            assert user.id == test_user.id

            # this is not allowed for non-admin users
            with LoginContext(
                user_name=test_user.name, password=self.default_pwd
            ):
                zen_store = Client().zen_store
                with pytest.raises(IllegalOperationError):
                    zen_store.get_user(DEFAULT_USERNAME)

    def test_update_users(self):
        """Tests updating users as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            zen_store: RestZenStore = Client().zen_store

            user = zen_store.update_user(
                test_user.id,
                UserUpdate(full_name="foo@bar.ai"),
            )
            assert user.full_name == "foo@bar.ai"

            with UserContext(login=True, is_admin=False):
                zen_store = Client().zen_store

                # this is not allowed for non-admin users
                with pytest.raises(IllegalOperationError):
                    zen_store.update_user(
                        test_user.id,
                        UserUpdate(full_name="bar@foo.io"),
                    )

            # user is allowed to update itself
            with LoginContext(
                user_name=test_user.name, password=self.default_pwd
            ):
                zen_store = Client().zen_store
                user = zen_store.update_user(
                    test_user.id,
                    UserUpdate(full_name="bar@foo.io"),
                )

                assert user.full_name == "bar@foo.io"

    def test_deactivate_users(self):
        """Tests deactivating users as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        zen_store: RestZenStore = Client().zen_store
        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            with UserContext(is_admin=False) as test_user2:
                # this is not allowed for non-admin users
                with LoginContext(
                    user_name=test_user.name, password=self.default_pwd
                ):
                    new_zen_store: RestZenStore = Client().zen_store
                    with pytest.raises(IllegalOperationError):
                        new_zen_store.put(
                            f"{USERS}/{str(test_user2.id)}{DEACTIVATE}"
                        )

                response_body = zen_store.put(
                    f"{USERS}/{str(test_user2.id)}{DEACTIVATE}",
                )
                deactivated_user = UserResponse.model_validate(response_body)
                assert deactivated_user.name == test_user2.name

    def test_delete_users(self):
        """Tests deleting users as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        zen_store: RestZenStore = Client().zen_store
        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            with UserContext(is_admin=False) as test_user2:
                # this is not allowed for non-admin users
                with LoginContext(
                    user_name=test_user.name, password=self.default_pwd
                ):
                    new_zen_store: RestZenStore = Client().zen_store
                    with pytest.raises(IllegalOperationError):
                        new_zen_store.delete_user(test_user2.id)

            zen_store.delete_user(test_user.id)

    def test_update_self_via_normal_endpoint(self):
        """Tests updating self in admin and non-admin setting."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        zen_store: RestZenStore = Client().zen_store
        default_user = zen_store.get_user(DEFAULT_USERNAME)
        with pytest.raises(IllegalOperationError):
            # cannot update admin status for default user
            zen_store.update_user(
                default_user.id,
                UserUpdate(name=default_user.name, is_admin=False),
            )
        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            # this is not allowed for non-admin users
            with LoginContext(
                user_name=test_user.name, password=self.default_pwd
            ):
                new_zen_store: RestZenStore = Client().zen_store
                with pytest.raises(IllegalOperationError):
                    new_zen_store.update_user(
                        test_user.id,
                        UserUpdate(
                            name=test_user.name,
                            is_admin=True,
                        ),
                    )

        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            zen_store.update_user(
                test_user.id,
                UserUpdate(name=test_user.name, is_admin=True),
            )
            with LoginContext(
                user_name=test_user.name, password=self.default_pwd
            ):
                new_zen_store: RestZenStore = Client().zen_store
                with pytest.raises(IllegalOperationError):
                    new_zen_store.update_user(
                        test_user.id,
                        UserUpdate(
                            name=test_user.name,
                            is_admin=False,
                        ),
                    )

    def test_update_self_via_current_user_endpoint(self):
        """Tests updating self in admin and non-admin setting."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        zen_store: RestZenStore = Client().zen_store
        default_user = zen_store.get_user(DEFAULT_USERNAME)
        assert default_user.is_admin
        zen_store.put(
            "/current-user",
            body=UserUpdate(name=default_user.name, full_name="Axl"),
        )
        default_user = zen_store.get_user(DEFAULT_USERNAME)
        assert default_user.full_name == "Axl"
        assert default_user.is_admin  # admin status is not changed

        with UserContext(
            password=self.default_pwd, is_admin=False
        ) as test_user:
            with LoginContext(
                user_name=test_user.name, password=self.default_pwd
            ):
                new_zen_store: RestZenStore = Client().zen_store
                assert not test_user.is_admin
                new_zen_store.put(
                    "/current-user",
                    body=UserUpdate(
                        name=test_user.name,
                        full_name="Axl",
                    ),
                )
                user = zen_store.get_user(test_user.id)
                assert not user.is_admin
                assert user.full_name == "Axl"

                # self update does not change admin status
                new_zen_store.put(
                    "/current-user",
                    body=UserUpdate(
                        name=test_user.name,
                        is_admin=True,
                    ),
                )
                user = zen_store.get_user(test_user.id)
                assert not user.is_admin

                new_password = "new-password"
                new_zen_store.put(
                    "/current-user",
                    body=UserUpdate(
                        name=test_user.name,
                        old_password=self.default_pwd,
                        password=new_password,
                    ),
                )

                with pytest.raises(AuthorizationException):
                    new_zen_store.get_user()

            with pytest.raises(AuthorizationException):
                with LoginContext(
                    user_name=test_user.name, password=self.default_pwd
                ):
                    Client().zen_store.get_user()

            with LoginContext(user_name=test_user.name, password=new_password):
                new_zen_store = Client().zen_store
                assert new_zen_store.get_user().id == test_user.id

    def test_service_account_mutations_require_admin_without_rbac(self):
        """Tests service account mutations as an admin and as a non-admin."""
        if Client().zen_store.type == StoreType.SQL:
            pytest.skip("SQL ZenStore does not support admin users.")

        zen_store: RestZenStore = Client().zen_store
        service_account = zen_store.create_service_account(
            ServiceAccountRequest(
                name=sample_name("admin_only_service_account"),
                active=True,
            )
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=APIKeyRequest(name=sample_name("admin_only_api_key")),
        )

        try:
            with UserContext(
                password=self.default_pwd, is_admin=False
            ) as test_user:
                with LoginContext(
                    user_name=test_user.name, password=self.default_pwd
                ):
                    non_admin_store: RestZenStore = Client().zen_store

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.create_service_account(
                            ServiceAccountRequest(
                                name=sample_name("denied_service_account"),
                                active=True,
                            )
                        )

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.update_service_account(
                            service_account_name_or_id=service_account.id,
                            service_account_update=ServiceAccountUpdate(
                                description="Non-admin update should fail.",
                            ),
                        )

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.delete_service_account(
                            service_account.id
                        )

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.create_api_key(
                            service_account_id=service_account.id,
                            api_key=APIKeyRequest(
                                name=sample_name("denied_api_key")
                            ),
                        )

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.update_api_key(
                            service_account_id=service_account.id,
                            api_key_name_or_id=api_key.id,
                            api_key_update=APIKeyUpdate(
                                description="Non-admin update should fail.",
                            ),
                        )

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.rotate_api_key(
                            service_account_id=service_account.id,
                            api_key_name_or_id=api_key.id,
                            rotate_request=APIKeyRotateRequest(),
                        )

                    with pytest.raises(IllegalOperationError):
                        non_admin_store.delete_api_key(
                            service_account_id=service_account.id,
                            api_key_name_or_id=api_key.id,
                        )
        finally:
            try:
                zen_store.delete_api_key(
                    service_account_id=service_account.id,
                    api_key_name_or_id=api_key.id,
                )
            except KeyError:
                pass

            try:
                zen_store.delete_service_account(service_account.id)
            except (KeyError, IllegalOperationError):
                pass


def test_active_user():
    """Tests the active user can be queried with .get_user()."""
    zen_store = Client().zen_store
    active_user = zen_store.get_user()
    assert active_user is not None
    # The SQL zen_store only supports the default user as active user
    if zen_store.type == StoreType.SQL:
        assert active_user.name == DEFAULT_USERNAME
    else:
        # TODO: Implement this
        assert True


def test_creating_user_with_existing_name_fails():
    """Tests creating a user with an existing username fails."""
    zen_store = Client().zen_store

    with UserContext() as existing_user:
        with pytest.raises(EntityExistsError):
            zen_store.create_user(
                UserRequest(
                    name=existing_user.name,
                    password="password",
                    is_admin=False,
                )
            )

    with ServiceAccountContext() as existing_service_account:
        with does_not_raise():
            user = zen_store.create_user(
                UserRequest(
                    name=existing_service_account.name,
                    password="password",
                    is_admin=False,
                )
            )
            # clean up
            zen_store.delete_user(user.id)


def test_creating_users_in_parallel_do_not_duplicate_fails(
    clean_client: "Client",
):
    """Tests creating a user with an existing username fails in parallel mode."""

    def silent_create_user(user_request: UserRequest):
        """This function attempts to create a user and silently passes
        if a duplicate user exists. This is used to simulate race
        conditions in parallel user creation.
        """
        try:
            clean_client.zen_store.create_user(user_request)
        except (EntityExistsError, IntegrityError):
            pass

    user_name = "test_user"
    password = "P@ssw0rd"
    count = 100

    threads: List[Thread] = []
    for _ in range(count):
        t = Thread(
            target=silent_create_user,
            args=(
                UserRequest(name=user_name, password=password, is_admin=False),
            ),
        )
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    users = clean_client.zen_store.list_users(
        user_filter_model=UserFilter(name=user_name)
    )
    assert users.total == 1


def test_creating_service_accounts_in_parallel_do_not_duplicate_fails(
    clean_client: "Client",
):
    """Tests creating a user with an existing username fails in parallel mode."""

    def silent_create_service_account(
        service_account_request: ServiceAccountRequest,
    ):
        """This function attempts to create a service account and silently
        passes if a duplicate user exists. This is used to simulate race
        conditions in parallel user creation.
        """
        try:
            clean_client.zen_store.create_service_account(
                service_account_request
            )
        except (EntityExistsError, IntegrityError):
            pass

    user_name = "test_user"
    count = 100

    threads: List[Thread] = []
    for _ in range(count):
        t = Thread(
            target=silent_create_service_account,
            args=(ServiceAccountRequest(name=user_name, active=True),),
        )
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    service_accounts = clean_client.zen_store.list_service_accounts(
        filter_model=ServiceAccountFilter(name=user_name)
    )
    assert service_accounts.total == 1


def test_get_user():
    """Tests getting a user account."""
    zen_store = Client().zen_store
    with UserContext() as user_account:
        user = zen_store.get_user(user_account.name)
        assert user.id == user_account.id
        assert user.name == user_account.name
        assert user.active is True
        assert user.email == user_account.email
        assert user.is_service_account is False
        assert user.full_name == user_account.full_name
        assert user.email_opted_in == user_account.email_opted_in

        # Get a user account as a service account by ID is not possible
        with pytest.raises(KeyError):
            zen_store.get_service_account(user_account.id)

        # Get a user account as a service account by name is not possible
        with pytest.raises(KeyError):
            zen_store.get_service_account(user_account.name)

        with ServiceAccountContext(name=user_account.name) as service_account:
            # Get the service account as a user account by ID is allowed
            # for backwards compatibility
            user = zen_store.get_user(service_account.id)
            assert user.id == service_account.id
            assert user.name == service_account.name
            assert user.is_service_account is True

            # Getting the user by name returns the user, not the service account
            user = zen_store.get_user(user_account.name)
            assert user.id == user_account.id
            assert user.name == user_account.name
            assert user.is_service_account is False


def test_delete_user_with_resources_fails():
    """Tests deleting a user with resources fails."""
    zen_store = Client().zen_store

    if Client().zen_store.type == StoreType.SQL:
        pytest.skip("SQL ZenStore does not support switching users.")

    with UserContext(delete=False, login=True) as user:
        component_context = ComponentContext(
            c_type=StackComponentType.ORCHESTRATOR,
            flavor="local",
            config={},
            delete=False,
        )
        with component_context as orchestrator:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_user(user.id)

    component_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_user(user.id)

    with UserContext(delete=False, login=True) as user:
        orchestrator_context = ComponentContext(
            c_type=StackComponentType.ORCHESTRATOR,
            flavor="local",
            config={},
            delete=False,
        )
        artifact_store_context = ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE,
            flavor="local",
            config={},
            delete=False,
        )

        with orchestrator_context as orchestrator:
            # We only use the context as a shortcut to create the resource
            pass
        with artifact_store_context as artifact_store:
            # We only use the context as a shortcut to create the resource
            pass

        components = {
            StackComponentType.ORCHESTRATOR: [orchestrator.id],
            StackComponentType.ARTIFACT_STORE: [artifact_store.id],
        }
        stack_context = StackContext(components=components, delete=False)
        with stack_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_user(user.id)

    stack_context.cleanup()
    artifact_store_context.cleanup()
    orchestrator_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_user(user.id)

    with UserContext(delete=False, login=True) as user:
        secret_context = SecretContext(delete=False)
        with secret_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_user(user.id)

    secret_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_user(user.id)

    with UserContext(delete=False, login=True) as user:
        code_repo_context = CodeRepositoryContext(delete=False)
        with code_repo_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_user(user.id)

    code_repo_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_user(user.id)

    with UserContext(delete=False, login=True) as user:
        service_connector_context = ServiceConnectorContext(
            connector_type="cat'o'matic",
            auth_method="paw-print",
            resource_types=["cat"],
            resource_id="aria",
            configuration={
                "language": "meow",
                "foods": "tuna",
            },
            delete=False,
        )
        with service_connector_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_user(user.id)

    service_connector_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_user(user.id)

    with UserContext(delete=False, login=True) as user:
        model_context = ModelContext(create_version=True, delete=False)
        with model_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_user(user.id)

    model_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_user(user.id)


def test_updating_user_with_existing_name_fails():
    """Tests updating a user with an existing account name fails."""
    zen_store = Client().zen_store

    with UserContext() as user:
        with UserContext() as existing_user:
            with pytest.raises(EntityExistsError):
                zen_store.update_user(
                    user_id=user.id,
                    user_update=UserUpdate(name=existing_user.name),
                )

        with ServiceAccountContext() as existing_service_account:
            with does_not_raise():
                zen_store.update_user(
                    user_id=user.id,
                    user_update=UserUpdate(name=existing_service_account.name),
                )


def test_create_user_no_password():
    """Tests that creating a user without a password needs to be activated."""
    client = Client()
    store = client.zen_store

    if store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support user activation")

    with UserContext(inactive=True) as user:
        assert not user.active
        assert user.activation_token is not None

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password=""):
                pass

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password="password"):
                pass

        with pytest.raises(AuthorizationException):
            response_body = store.put(
                f"{USERS}/{str(user.id)}{ACTIVATE}",
                body=UserUpdate(password="password", is_admin=user.is_admin),
            )

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password="password"):
                pass

        response_body = store.put(
            f"{USERS}/{str(user.id)}{ACTIVATE}",
            body=UserUpdate(
                password="password",
                activation_token=user.activation_token,
                is_admin=user.is_admin,
            ),
        )
        activated_user = UserResponse.model_validate(response_body)
        assert activated_user.active
        assert activated_user.name == user.name
        assert activated_user.id == user.id

        with LoginContext(user_name=user.name, password="password"):
            new_store = Client().zen_store
            assert new_store.get_user().id == user.id


def test_reactivate_user():
    """Tests that reactivating a user with a new password works."""
    client = Client()
    store = client.zen_store

    if store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support user activation")

    with UserContext(password="password") as user:
        assert user.active
        assert user.activation_token is None

        with LoginContext(user_name=user.name, password="password"):
            new_store = Client().zen_store
            assert new_store.get_user().id == user.id

        response_body = store.put(
            f"{USERS}/{str(user.id)}{DEACTIVATE}",
        )
        deactivated_user = UserResponse.model_validate(response_body)
        assert not deactivated_user.active
        assert deactivated_user.activation_token is not None

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password="password"):
                pass

        with pytest.raises(AuthorizationException):
            response_body = store.put(
                f"{USERS}/{str(user.id)}{ACTIVATE}",
                body=UserUpdate(
                    password="newpassword", is_admin=user.is_admin
                ),
            )

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password="password"):
                pass

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password="newpassword"):
                pass

        response_body = store.put(
            f"{USERS}/{str(user.id)}{ACTIVATE}",
            body=UserUpdate(
                password="newpassword",
                activation_token=deactivated_user.activation_token,
                is_admin=user.is_admin,
            ),
        )
        activated_user = UserResponse.model_validate(response_body)
        assert activated_user.active
        assert activated_user.name == user.name
        assert activated_user.id == user.id

        with pytest.raises(AuthorizationException):
            with LoginContext(user_name=user.name, password="password"):
                pass

        with LoginContext(user_name=user.name, password="newpassword"):
            new_store = Client().zen_store
            assert new_store.get_user().id == user.id


#  .-----------------.
# | SERVICE ACCOUNTS |
# '------------------'


def test_create_service_account():
    """Tests creating a service account."""
    zen_store = Client().zen_store
    with ServiceAccountContext() as service_account:
        account = zen_store.get_service_account(service_account.name)
        assert account.id == service_account.id
        assert account.name == service_account.name
        assert account.active is True

        account = zen_store.get_service_account(service_account.id)
        assert account.id == service_account.id
        assert account.name == service_account.name
        assert account.active is True


def test_delete_service_account():
    """Tests deleting a service account."""
    zen_store = Client().zen_store
    with ServiceAccountContext() as service_account:
        # delete by name
        zen_store.delete_service_account(service_account.name)

        with pytest.raises(KeyError):
            zen_store.get_service_account(service_account.name)

        with pytest.raises(KeyError):
            zen_store.get_service_account(service_account.id)

    with ServiceAccountContext() as service_account:
        # delete by ID
        zen_store.delete_service_account(service_account.id)

        with pytest.raises(KeyError):
            zen_store.get_service_account(service_account.name)

        with pytest.raises(KeyError):
            zen_store.get_service_account(service_account.id)


def test_delete_service_account_with_resources_fails():
    """Tests deleting a service account with resources fails."""
    zen_store = Client().zen_store

    if Client().zen_store.type == StoreType.SQL:
        pytest.skip("SQL ZenStore does not support switching users.")

    with ServiceAccountContext(delete=False, login=True) as service_account:
        component_context = ComponentContext(
            c_type=StackComponentType.ORCHESTRATOR,
            flavor="local",
            config={},
            delete=False,
        )
        with component_context as orchestrator:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_service_account(service_account.id)

    component_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_service_account(service_account.id)

    with ServiceAccountContext(delete=False, login=True) as service_account:
        orchestrator_context = ComponentContext(
            c_type=StackComponentType.ORCHESTRATOR,
            flavor="local",
            config={},
            delete=False,
        )
        artifact_store_context = ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE,
            flavor="local",
            config={},
            delete=False,
        )

        with orchestrator_context as orchestrator:
            # We only use the context as a shortcut to create the resource
            pass
        with artifact_store_context as artifact_store:
            # We only use the context as a shortcut to create the resource
            pass

        components = {
            StackComponentType.ORCHESTRATOR: [orchestrator.id],
            StackComponentType.ARTIFACT_STORE: [artifact_store.id],
        }
        stack_context = StackContext(components=components, delete=False)
        with stack_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_service_account(service_account.id)

    stack_context.cleanup()
    artifact_store_context.cleanup()
    orchestrator_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_service_account(service_account.id)

    with ServiceAccountContext(delete=False, login=True) as service_account:
        secret_context = SecretContext(delete=False)
        with secret_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_service_account(service_account.id)

    secret_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_service_account(service_account.id)

    with ServiceAccountContext(delete=False, login=True) as service_account:
        code_repo_context = CodeRepositoryContext(delete=False)
        with code_repo_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_service_account(service_account.id)

    code_repo_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_service_account(service_account.id)

    with ServiceAccountContext(delete=False, login=True) as service_account:
        service_connector_context = ServiceConnectorContext(
            connector_type="cat'o'matic",
            auth_method="paw-print",
            resource_types=["cat"],
            resource_id="aria",
            configuration={
                "language": "meow",
                "foods": "tuna",
            },
            delete=False,
        )
        with service_connector_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_service_account(service_account.id)

    service_connector_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_service_account(service_account.id)

    with ServiceAccountContext(delete=False, login=True) as service_account:
        model_context = ModelContext(create_version=True, delete=False)
        with model_context:
            # We only use the context as a shortcut to create the resource
            pass

    # Can't delete because owned resources exist
    with pytest.raises(IllegalOperationError):
        zen_store.delete_service_account(service_account.id)

    model_context.cleanup()

    # Can delete because owned resources have been removed
    with does_not_raise():
        zen_store.delete_service_account(service_account.id)


def test_create_service_account_used_name_fails():
    """Tests creating a service account name with a name that is already used."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as existing_service_account:
        with pytest.raises(EntityExistsError):
            zen_store.create_service_account(
                ServiceAccountRequest(
                    name=existing_service_account.name,
                    active=True,
                )
            )

    with UserContext() as existing_user:
        # Can create a service account with the same name as a user account
        with does_not_raise():
            account = zen_store.create_service_account(
                ServiceAccountRequest(
                    name=existing_user.name,
                    active=True,
                )
            )
            # clean up
            zen_store.delete_service_account(account.id)


def test_get_service_account():
    """Tests getting a service account."""
    zen_store = Client().zen_store
    with ServiceAccountContext() as service_account:
        account = zen_store.get_service_account(service_account.name)
        assert account.id == service_account.id
        assert account.name == service_account.name
        assert account.active is True
        assert account.description == service_account.description

        # Get a service account as a user account by ID is allowed
        # for backwards compatibility
        user = zen_store.get_user(service_account.id)
        assert user.id == service_account.id
        assert user.name == service_account.name
        assert user.active is True
        assert user.activation_token is None
        assert user.email is None
        assert user.is_service_account is True
        assert user.full_name == ""
        assert user.email_opted_in is False

        # Get a service account as a user account by name
        with pytest.raises(KeyError):
            user = zen_store.get_user(service_account.name)

        with UserContext(user_name=service_account.name) as existing_user:
            # Get the service account as a user account by ID is allowed
            # for backwards compatibility
            user = zen_store.get_user(service_account.id)
            assert user.id == service_account.id
            assert user.name == service_account.name
            assert user.is_service_account is True

            # Getting the user by name returns the user, not the service account
            user = zen_store.get_user(service_account.name)
            assert user.id == existing_user.id
            assert user.name == service_account.name
            assert user.is_service_account is False


def test_list_service_accounts():
    """Tests listing service accounts."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account_one:
        accounts = zen_store.list_service_accounts(
            # TODO: we use a large size to get all accounts in one page, but
            #  the correct way to do this is to fetch all pages
            ServiceAccountFilter(size=1000)
        ).items
        assert service_account_one.id in [account.id for account in accounts]

        accounts = zen_store.list_service_accounts(
            ServiceAccountFilter(
                name=service_account_one.name,
            )
        ).items
        assert service_account_one.id in [account.id for account in accounts]

        accounts = zen_store.list_service_accounts(
            ServiceAccountFilter(
                id=service_account_one.id,
            )
        ).items
        assert service_account_one.id in [account.id for account in accounts]

        with ServiceAccountContext() as service_account_two:
            accounts = zen_store.list_service_accounts(
                # TODO: we use a large size to get all accounts in one page, but
                #  the correct way to do this is to fetch all pages
                ServiceAccountFilter(size=1000)
            ).items
            assert service_account_one.id in [
                account.id for account in accounts
            ]
            assert service_account_two.id in [
                account.id for account in accounts
            ]

            accounts = zen_store.list_service_accounts(
                ServiceAccountFilter(
                    name=service_account_one.name,
                )
            ).items
            assert len(accounts) == 1
            assert service_account_one.id in [
                account.id for account in accounts
            ]

            accounts = zen_store.list_service_accounts(
                ServiceAccountFilter(
                    name=service_account_two.name,
                )
            ).items
            assert len(accounts) == 1
            assert service_account_two.id in [
                account.id for account in accounts
            ]

            accounts = zen_store.list_service_accounts(
                ServiceAccountFilter(
                    active=True,
                    size=1000,
                )
            ).items
            assert service_account_one.id in [
                account.id for account in accounts
            ]
            assert service_account_two.id in [
                account.id for account in accounts
            ]

            with UserContext() as user:
                accounts = zen_store.list_service_accounts(
                    # TODO: we use a large size to get all accounts in one page,
                    # but the correct way to do this is to fetch all pages
                    ServiceAccountFilter(size=1000)
                ).items
                assert user.id not in [account.id for account in accounts]


def test_update_service_account_name():
    """Tests updating a service account name."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        account_name = service_account.name
        new_account_name = sample_name("aria")

        # Update by name
        updated_account = zen_store.update_service_account(
            service_account_name_or_id=account_name,
            service_account_update=ServiceAccountUpdate(
                name=new_account_name,
            ),
        )
        assert updated_account.id == service_account.id
        assert updated_account.name == new_account_name
        assert updated_account.active is True
        assert updated_account.description == service_account.description

        account = zen_store.get_service_account(service_account.id)
        assert account.id == service_account.id
        assert account.name == new_account_name
        assert account.active is True
        assert updated_account.description == service_account.description

        account = zen_store.get_service_account(new_account_name)
        assert account.id == service_account.id
        assert account.name == new_account_name
        assert account.active is True
        assert updated_account.description == service_account.description

        with pytest.raises(KeyError):
            zen_store.get_service_account(account_name)

        account_name = new_account_name
        new_account_name = sample_name("aria")

        # Update by ID
        updated_account = zen_store.update_service_account(
            service_account_name_or_id=service_account.id,
            service_account_update=ServiceAccountUpdate(
                name=new_account_name,
            ),
        )
        assert updated_account.id == service_account.id
        assert updated_account.name == new_account_name
        assert updated_account.active is True
        assert updated_account.description == service_account.description

        account = zen_store.get_service_account(service_account.id)
        assert account.id == service_account.id
        assert account.name == new_account_name
        assert account.active is True
        assert updated_account.description == service_account.description

        account = zen_store.get_service_account(new_account_name)
        assert account.id == service_account.id

        with pytest.raises(KeyError):
            zen_store.get_service_account(account_name)


def test_update_service_account_used_name_fails():
    """Tests updating a service account name to a name that is already used."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        with ServiceAccountContext() as existing_service_account:
            # Update by name
            with pytest.raises(EntityExistsError):
                zen_store.update_service_account(
                    service_account_name_or_id=service_account.name,
                    service_account_update=ServiceAccountUpdate(
                        name=existing_service_account.name,
                    ),
                )

            account = zen_store.get_service_account(service_account.id)
            assert account.name == service_account.name

            # Update by ID
            with pytest.raises(EntityExistsError):
                zen_store.update_service_account(
                    service_account_name_or_id=service_account.id,
                    service_account_update=ServiceAccountUpdate(
                        name=existing_service_account.name,
                    ),
                )

            account = zen_store.get_service_account(service_account.id)
            assert account.name == service_account.name

        with UserContext() as existing_user:
            # Update works if the name is the same as a user account
            with does_not_raise():
                zen_store.update_service_account(
                    service_account_name_or_id=service_account.id,
                    service_account_update=ServiceAccountUpdate(
                        name=existing_user.name,
                    ),
                )


def test_deactivate_service_account():
    """Tests deactivating a service account."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        account_name = service_account.name

        account = zen_store.get_service_account(service_account.id)
        assert account.active is True

        # Update by name
        updated_account = zen_store.update_service_account(
            service_account_name_or_id=account_name,
            service_account_update=ServiceAccountUpdate(
                active=False,
            ),
        )
        assert updated_account.id == service_account.id
        assert updated_account.active is False

        account = zen_store.get_service_account(service_account.id)
        assert account.id == service_account.id
        assert account.active is False

        # Update by ID
        updated_account = zen_store.update_service_account(
            service_account_name_or_id=service_account.id,
            service_account_update=ServiceAccountUpdate(
                active=True,
            ),
        )
        assert updated_account.id == service_account.id
        assert updated_account.active is True

        account = zen_store.get_service_account(service_account.id)
        assert account.id == service_account.id
        assert account.active is True


def test_update_service_account_description():
    """Tests updating a service account description."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        new_description = "Axl has taken possession of this account."

        updated_account = zen_store.update_service_account(
            service_account_name_or_id=service_account.id,
            service_account_update=ServiceAccountUpdate(
                description=new_description,
            ),
        )
        assert updated_account.id == service_account.id
        assert updated_account.name == service_account.name
        assert updated_account.active is True
        assert updated_account.description == new_description

        account = zen_store.get_service_account(service_account.id)
        assert account.id == service_account.id
        assert account.name == service_account.name
        assert account.active is True
        assert updated_account.description == new_description


# .----------.
# | API KEYS |
# '----------'


def test_create_api_key():
    """Tests creating a service account."""
    zen_store = Client().zen_store
    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        new_api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        assert new_api_key.name == api_key_request.name
        assert new_api_key.description == api_key_request.description
        assert new_api_key.service_account.id == service_account.id
        assert new_api_key.key is not None
        assert new_api_key.active is True
        assert new_api_key.last_login is None
        assert new_api_key.last_rotated is None

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.id,
        )
        assert api_key.id == new_api_key.id
        assert api_key.name == api_key_request.name
        assert api_key.description == api_key_request.description
        assert api_key.service_account.id == service_account.id
        assert api_key.key is None

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.name,
        )
        assert api_key.id == new_api_key.id
        assert api_key.name == api_key_request.name


def test_delete_api_key():
    """Tests deleting an API key."""
    zen_store = Client().zen_store
    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        new_api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.id,
        )
        assert api_key.id == new_api_key.id
        assert api_key.name == api_key_request.name

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.name,
        )
        assert api_key.id == new_api_key.id
        assert api_key.name == api_key_request.name

        # delete by name
        zen_store.delete_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.name,
        )

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=new_api_key.id,
            )

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key_request.name,
            )

        with pytest.raises(KeyError):
            zen_store.delete_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=new_api_key.name,
            )

        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        new_api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.id,
        )
        assert api_key.id == new_api_key.id
        assert api_key.name == api_key_request.name

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.name,
        )
        assert api_key.id == new_api_key.id
        assert api_key.name == api_key_request.name

        # delete by ID
        zen_store.delete_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_api_key.id,
        )

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=new_api_key.id,
            )

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key_request.name,
            )

        with pytest.raises(KeyError):
            zen_store.delete_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=new_api_key.id,
            )


def test_create_api_key_used_name_fails():
    """Tests creating an API key with a name that is already used."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        with pytest.raises(EntityExistsError):
            zen_store.create_api_key(
                service_account_id=service_account.id,
                api_key=api_key_request,
            )


def test_list_api_keys():
    """Tests listing API keys."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        api_key_one = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(),
        ).items
        assert len(keys) == 1
        assert api_key_one.id in [key.id for key in keys]

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(
                name=api_key_one.name,
            ),
        ).items
        assert len(keys) == 1
        assert api_key_one.id in [key.id for key in keys]

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(
                id=api_key_one.id,
            ),
        ).items
        assert len(keys) == 1
        assert api_key_one.id in [key.id for key in keys]

        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key_two = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(),
        ).items
        assert len(keys) == 2
        assert api_key_one.id in [key.id for key in keys]
        assert api_key_two.id in [key.id for key in keys]

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(
                name=api_key_one.name,
            ),
        ).items
        assert len(keys) == 1
        assert api_key_one.id in [key.id for key in keys]

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(
                name=api_key_two.name,
            ),
        ).items
        assert len(keys) == 1
        assert api_key_two.id in [key.id for key in keys]

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(
                id=api_key_one.id,
            ),
        ).items
        assert len(keys) == 1
        assert api_key_one.id in [key.id for key in keys]

        keys = zen_store.list_api_keys(
            service_account_id=service_account.id,
            filter_model=APIKeyFilter(
                id=api_key_two.id,
            ),
        ).items
        assert len(keys) == 1
        assert api_key_two.id in [key.id for key in keys]


def test_update_key_name():
    """Tests updating an API key name."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        # Update by name
        new_key_name = "aria"
        updated_key = zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key_request.name,
            api_key_update=APIKeyUpdate(
                name=new_key_name,
            ),
        )
        assert updated_key.id == api_key.id
        assert updated_key.name == new_key_name
        assert updated_key.active is True
        assert updated_key.description == api_key.description

        key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_key_name,
        )
        assert key.id == api_key.id
        assert key.name == new_key_name

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.name,
            )

        # Update by ID
        new_new_key_name = "blupus"
        updated_key = zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            api_key_update=APIKeyUpdate(
                name=new_new_key_name,
            ),
        )
        assert updated_key.id == api_key.id
        assert updated_key.name == new_new_key_name
        assert updated_key.active is True
        assert updated_key.description == api_key.description

        key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=new_new_key_name,
        )
        assert key.id == api_key.id
        assert key.name == new_new_key_name

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.name,
            )

        with pytest.raises(KeyError):
            zen_store.get_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=new_key_name,
            )


def test_update_api_key_used_name_fails():
    """Tests updating an API key name to a name that is already used."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        other_api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=other_api_key_request,
        )

        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        # Update by name
        with pytest.raises(EntityExistsError):
            zen_store.update_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key_request.name,
                api_key_update=APIKeyUpdate(
                    name=other_api_key_request.name,
                ),
            )

        # Update by ID
        with pytest.raises(EntityExistsError):
            zen_store.update_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.id,
                api_key_update=APIKeyUpdate(
                    name=other_api_key_request.name,
                ),
            )


def test_deactivate_api_key():
    """Tests deactivating an API key."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
        )
        assert key.id == api_key.id
        assert key.name == api_key_request.name
        assert key.active is True

        # Update by name
        updated_key = zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key_request.name,
            api_key_update=APIKeyUpdate(
                active=False,
            ),
        )
        assert updated_key.id == api_key.id
        assert updated_key.name == api_key.name
        assert updated_key.active is False
        assert updated_key.description == api_key.description

        # Update by ID
        updated_key = zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            api_key_update=APIKeyUpdate(
                active=True,
            ),
        )
        assert updated_key.id == api_key.id
        assert updated_key.name == api_key.name
        assert updated_key.active is True
        assert updated_key.description == api_key.description


def test_update_api_key_description():
    """Tests updating an API key description."""
    zen_store = Client().zen_store

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        new_description = "Axl has taken possession of this API key."

        updated_key = zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            api_key_update=APIKeyUpdate(
                description=new_description,
            ),
        )
        assert updated_key.id == api_key.id
        assert updated_key.name == api_key.name
        assert updated_key.active is True
        assert updated_key.description == new_description

        key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
        )
        assert key.id == api_key.id
        assert key.name == api_key.name
        assert key.active is True
        assert key.description == new_description


def test_rotate_api_key():
    """Tests rotating a service account."""
    zen_store = Client().zen_store
    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="axl",
            description="Axl's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        assert api_key.name == api_key_request.name
        assert api_key.key is not None
        assert api_key.active is True
        assert api_key.last_login is None
        assert api_key.last_rotated is None

        rotated_api_key = zen_store.rotate_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            rotate_request=APIKeyRotateRequest(),
        )

        assert rotated_api_key.name == api_key_request.name
        assert rotated_api_key.key is not None
        assert rotated_api_key.key != api_key.key
        assert rotated_api_key.active is True
        assert rotated_api_key.last_login is None
        assert rotated_api_key.last_rotated is not None


def test_login_api_key():
    """Tests logging in with an API key."""
    zen_store = Client().zen_store
    if zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support API keys login")

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        forged_api_key = APIKey(id=api_key.id, key="").encode()
        with pytest.raises(AuthorizationException):
            with LoginContext(api_key=forged_api_key):
                Client().zen_store.get_user()

        api_key = zen_store.get_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
        )
        assert api_key.last_login is not None
        assert api_key.last_rotated is None


def test_login_inactive_api_key():
    """Tests logging in with an inactive API key."""
    zen_store = Client().zen_store
    if zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support API keys login")

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            api_key_update=APIKeyUpdate(
                active=False,
            ),
        )

        with pytest.raises(AuthorizationException):
            with LoginContext(api_key=api_key.key):
                pass

        zen_store.update_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            api_key_update=APIKeyUpdate(
                active=True,
            ),
        )

        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        # Test deactivation while logged in
        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store

            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

            with pytest.raises(IllegalOperationError):
                new_zen_store.update_api_key(
                    service_account_id=service_account.id,
                    api_key_name_or_id=api_key.id,
                    api_key_update=APIKeyUpdate(
                        active=False,
                    ),
                )

            zen_store.update_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.id,
                api_key_update=APIKeyUpdate(
                    active=False,
                ),
            )

            with pytest.raises(AuthorizationException):
                new_zen_store.get_user()

            # NOTE: use the old store to update the key, since the new store
            # is no longer authorized
            zen_store.update_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.id,
                api_key_update=APIKeyUpdate(
                    active=True,
                ),
            )

            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id


def test_login_inactive_service_account():
    """Tests logging in with an inactive service account."""
    zen_store = Client().zen_store
    if zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support API keys login")

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        zen_store.update_service_account(
            service_account_name_or_id=service_account.id,
            service_account_update=ServiceAccountUpdate(
                active=False,
            ),
        )

        with pytest.raises(AuthorizationException):
            with LoginContext(api_key=api_key.key):
                pass

        zen_store.update_service_account(
            service_account_name_or_id=service_account.id,
            service_account_update=ServiceAccountUpdate(
                active=True,
            ),
        )

        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        # Test deactivation while logged in
        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store

            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

            with pytest.raises(IllegalOperationError):
                new_zen_store.update_service_account(
                    service_account_name_or_id=service_account.id,
                    service_account_update=ServiceAccountUpdate(
                        active=False,
                    ),
                )

            zen_store.update_service_account(
                service_account_name_or_id=service_account.id,
                service_account_update=ServiceAccountUpdate(
                    active=False,
                ),
            )

            with pytest.raises(AuthorizationException):
                new_zen_store.get_user()

            # NOTE: use the old store to update the key, since the new store
            # is no longer authorized
            zen_store.update_service_account(
                service_account_name_or_id=service_account.id,
                service_account_update=ServiceAccountUpdate(
                    active=True,
                ),
            )

            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id


def test_login_deleted_api_key():
    """Tests logging in with a deleted key."""
    zen_store = Client().zen_store
    if zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support API keys login")

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        zen_store.delete_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
        )

        with pytest.raises(AuthorizationException):
            with LoginContext(api_key=api_key.key):
                pass

        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        # Test deletion while logged in
        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store

            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

            with pytest.raises(IllegalOperationError):
                new_zen_store.delete_api_key(
                    service_account_id=service_account.id,
                    api_key_name_or_id=api_key.id,
                )

            zen_store.delete_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.id,
            )

            with pytest.raises(AuthorizationException):
                new_zen_store.get_user()

            # NOTE: use the old store to re-add the key, since the new store
            # is no longer authorized
            zen_store.create_api_key(
                service_account_id=service_account.id,
                api_key=api_key_request,
            )

            with pytest.raises(AuthorizationException):
                new_zen_store.get_user()


def test_login_rotate_api_key():
    """Tests logging in with a rotated API key."""
    zen_store = Client().zen_store
    if zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support API keys login")

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )

        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        rotated_api_key = zen_store.rotate_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            rotate_request=APIKeyRotateRequest(),
        )

        with pytest.raises(AuthorizationException):
            with LoginContext(api_key=api_key.key):
                pass

        with LoginContext(api_key=rotated_api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        # Test rotation while logged in
        with LoginContext(api_key=rotated_api_key.key):
            new_zen_store = Client().zen_store

            with pytest.raises(IllegalOperationError):
                new_zen_store.rotate_api_key(
                    service_account_id=service_account.id,
                    api_key_name_or_id=api_key.id,
                    rotate_request=APIKeyRotateRequest(),
                )

            zen_store.rotate_api_key(
                service_account_id=service_account.id,
                api_key_name_or_id=api_key.id,
                rotate_request=APIKeyRotateRequest(),
            )

            with pytest.raises(AuthorizationException):
                new_zen_store.get_user()


def test_login_rotate_api_key_retain_period():
    """Tests logging in with a rotated API key with a retain period."""
    zen_store = Client().zen_store
    if zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support API keys login")

    with ServiceAccountContext() as service_account:
        api_key_request = APIKeyRequest(
            name="aria",
            description="Aria's API key",
        )
        api_key = zen_store.create_api_key(
            service_account_id=service_account.id,
            api_key=api_key_request,
        )
        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        rotated_api_key = zen_store.rotate_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            rotate_request=APIKeyRotateRequest(retain_period_minutes=1),
        )

        with LoginContext(api_key=api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        with LoginContext(api_key=rotated_api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        re_rotated_api_key = zen_store.rotate_api_key(
            service_account_id=service_account.id,
            api_key_name_or_id=api_key.id,
            rotate_request=APIKeyRotateRequest(retain_period_minutes=1),
        )

        with LoginContext(api_key=re_rotated_api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        with LoginContext(api_key=rotated_api_key.key):
            new_zen_store = Client().zen_store
            active_user = new_zen_store.get_user()
            assert active_user.id == service_account.id

        with pytest.raises(AuthorizationException):
            with LoginContext(api_key=api_key.key):
                pass


# .------------------.
# | Stack components |
# '------------------'


def test_update_default_stack_component_fails():
    """Tests that updating default stack components fails."""
    client = Client()
    store = client.zen_store
    default_artifact_store = store.list_stack_components(
        ComponentFilter(
            type=StackComponentType.ARTIFACT_STORE,
            name=DEFAULT_STACK_AND_COMPONENT_NAME,
        )
    )[0]

    default_orchestrator = store.list_stack_components(
        ComponentFilter(
            type=StackComponentType.ORCHESTRATOR,
            name=DEFAULT_STACK_AND_COMPONENT_NAME,
        )
    )[0]

    default_deployer = store.list_stack_components(
        ComponentFilter(
            type=StackComponentType.DEPLOYER,
            name=DEFAULT_STACK_AND_COMPONENT_NAME,
        )
    )[0]

    component_update = ComponentUpdate(name="aria")
    with pytest.raises(IllegalOperationError):
        store.update_stack_component(
            component_id=default_orchestrator.id,
            component_update=component_update,
        )

    default_orchestrator.name = "axl"
    with pytest.raises(IllegalOperationError):
        store.update_stack_component(
            component_id=default_artifact_store.id,
            component_update=component_update,
        )

    default_deployer.name = "blupus"
    with pytest.raises(IllegalOperationError):
        store.update_stack_component(
            component_id=default_deployer.id,
            component_update=component_update,
        )


def test_delete_default_stack_component_fails():
    """Tests that deleting default stack components is prohibited."""
    client = Client()
    store = client.zen_store
    default_artifact_store = store.list_stack_components(
        ComponentFilter(
            type=StackComponentType.ARTIFACT_STORE,
            name=DEFAULT_STACK_AND_COMPONENT_NAME,
        )
    )[0]

    default_orchestrator = store.list_stack_components(
        ComponentFilter(
            type=StackComponentType.ORCHESTRATOR,
            name=DEFAULT_STACK_AND_COMPONENT_NAME,
        )
    )[0]

    default_deployer = store.list_stack_components(
        ComponentFilter(
            type=StackComponentType.DEPLOYER,
            name=DEFAULT_STACK_AND_COMPONENT_NAME,
        )
    )[0]

    with pytest.raises(IllegalOperationError):
        store.delete_stack_component(default_artifact_store.id)

    with pytest.raises(IllegalOperationError):
        store.delete_stack_component(default_orchestrator.id)

    with pytest.raises(IllegalOperationError):
        store.delete_stack_component(default_deployer.id)


def test_count_stack_components():
    """Tests that the count stack_component command returns the correct amount."""
    client = Client()
    store = client.zen_store
    if not isinstance(store, SqlZenStore):
        pytest.skip("Test only applies to SQL store")
    filter_model = ComponentFilter()
    count_before = store.list_stack_components(filter_model).total

    assert store.count_stack_components(filter_model) == count_before

    with ComponentContext(
        StackComponentType.ARTIFACT_STORE, config={}, flavor="local"
    ):
        assert store.count_stack_components(filter_model) == count_before + 1


def test_stack_component_create_fails_with_invalid_name():
    """Tests that creating a stack component with an invalid name fails."""
    client = Client()
    store = client.zen_store
    with pytest.raises(ValueError):
        store.create_stack_component(
            ComponentRequest(
                name="I will fail\n",
                type=StackComponentType.ORCHESTRATOR,
                configuration={},
                flavor="local",
            )
        )


# .-------------------------.
# | Stack component flavors |
# '-------------------------'

# .--------.
# | STACKS |
# '--------'


def test_updating_default_stack_fails():
    """Tests that updating the default stack is prohibited."""
    client = Client()

    default_stack = client.get_stack(DEFAULT_STACK_AND_COMPONENT_NAME)
    assert default_stack.name == DEFAULT_STACK_AND_COMPONENT_NAME
    stack_update = StackUpdate(name="axls_stack")
    with pytest.raises(IllegalOperationError):
        client.zen_store.update_stack(
            stack_id=default_stack.id, stack_update=stack_update
        )


def test_deleting_default_stack_fails():
    """Tests that deleting the default stack is prohibited."""
    client = Client()

    default_stack = client.get_stack(DEFAULT_STACK_AND_COMPONENT_NAME)
    with pytest.raises(IllegalOperationError):
        client.zen_store.delete_stack(default_stack.id)


def test_get_stack_fails_with_nonexistent_stack_id():
    """Tests getting stack fails with nonexistent stack id."""
    client = Client()
    store = client.zen_store

    with pytest.raises(KeyError):
        store.get_stack(uuid.uuid4())


def test_filter_stack_succeeds():
    """Tests getting stack."""
    client = Client()
    store = client.zen_store

    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR, flavor="local", config={}
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE, flavor="local", config={}
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            with StackContext(components=components) as stack:
                returned_stacks = store.list_stacks(
                    StackFilter(name=stack.name)
                )
                assert returned_stacks


def test_crud_on_stack_succeeds():
    """Tests getting stack."""
    client = Client()
    store = client.zen_store

    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR, flavor="local", config={}
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE, flavor="local", config={}
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            stack_name = sample_name("arias_stack")
            new_stack = StackRequest(
                name=stack_name,
                components=components,
            )
            created_stack = store.create_stack(stack=new_stack)

            stacks = store.list_stacks(StackFilter(name=stack_name))
            assert len(stacks) == 1

            with does_not_raise():
                stack = store.get_stack(created_stack.id)
                assert stack is not None

            # Update
            stack_update = StackUpdate(name="axls_stack")
            store.update_stack(stack_id=stack.id, stack_update=stack_update)

            stacks = store.list_stacks(StackFilter(name="axls_stack"))
            assert len(stacks) == 1
            stacks = store.list_stacks(StackFilter(name=stack_name))
            assert len(stacks) == 0

            # Cleanup
            store.delete_stack(created_stack.id)
            with pytest.raises(KeyError):
                store.get_stack(created_stack.id)


def test_name_uniqueness_checks_on_stack_crud():
    client = Client()
    store: RestZenStore = client.zen_store

    if not isinstance(store, RestZenStore):
        pytest.skip("Uniqueness name checks should run e2e via REST")

    default_stack = store._get_default_stack()

    components = {
        key: [value[0].id]
        for key, value in default_stack.components.items()
        if value
    }

    stack_name = sample_name("zen")

    store.create_stack(
        stack=StackRequest(
            name=stack_name,
            components=components,
        )
    )

    # creation with another stack's name (case sensitive) fails.

    with pytest.raises(EntityExistsError):
        store.create_stack(
            StackRequest(
                name=stack_name.upper(),
                components=components,
            )
        )

    second_stack_name = sample_name("zen")
    second_stack = store.create_stack(
        stack=StackRequest(
            name=second_stack_name,
            components=components,
        )
    )

    # update to another stack's name (case sensitive) fails

    with pytest.raises(EntityExistsError):
        store.update_stack(
            stack_id=second_stack.id,
            stack_update=StackUpdate(name=stack_name.upper()),
        )

    # update to self stack's name (case sensitive) succeeds

    assert (
        store.update_stack(
            stack_id=second_stack.id,
            stack_update=StackUpdate(name=second_stack_name.upper()),
        ).name
        == second_stack_name.upper()
    )


def test_register_stack_fails_with_invalid_name():
    """Tests registering stack fails with invalid name."""
    client = Client()
    store = client.zen_store
    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR, flavor="local", config={}
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE, flavor="local", config={}
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            with pytest.raises(ValueError):
                store.create_stack(
                    StackRequest(
                        name="I will fail\n",
                        components=components,
                    )
                )


def test_updating_nonexistent_stack_fails():
    """Tests updating nonexistent stack fails."""
    client = Client()
    store = client.zen_store

    stack_update = StackUpdate(name="axls_stack")
    nonexistent_id = uuid.uuid4()
    with pytest.raises(KeyError):
        store.update_stack(stack_id=nonexistent_id, stack_update=stack_update)
    with pytest.raises(KeyError):
        store.get_stack(nonexistent_id)


def test_deleting_nonexistent_stack_fails():
    """Tests deleting nonexistent stack fails."""
    client = Client()
    store = client.zen_store
    non_existent_stack_id = uuid.uuid4()
    with pytest.raises(KeyError):
        store.delete_stack(non_existent_stack_id)


def test_deleting_a_stack_succeeds():
    """Tests deleting stack."""
    client = Client()
    store = client.zen_store

    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR, flavor="local", config={}
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE, flavor="local", config={}
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            with StackContext(components=components) as stack:
                store.delete_stack(stack.id)
                with pytest.raises(KeyError):
                    store.get_stack(stack.id)


def test_deleting_a_stack_recursively_succeeds():
    """Tests deleting stack recursively."""
    client = Client()
    store = client.zen_store

    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR, flavor="local", config={}
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE, flavor="local", config={}
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            with StackContext(components=components) as stack:
                client.delete_stack(stack.id, recursive=True)
                with pytest.raises(KeyError):
                    store.get_stack(stack.id)
                with pytest.raises(KeyError):
                    store.get_stack_component(orchestrator.id)
                with pytest.raises(KeyError):
                    store.get_stack_component(artifact_store.id)


def test_deleting_a_stack_recursively_with_some_stack_components_present_in_another_stack_succeeds():
    """Tests deleting stack recursively."""
    client = Client()
    store = client.zen_store

    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR, flavor="local", config={}
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE, flavor="local", config={}
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            with StackContext(components=components) as stack:
                with ComponentContext(
                    c_type=StackComponentType.IMAGE_BUILDER,
                    flavor="local",
                    config={},
                ) as image_builder:
                    components = {
                        StackComponentType.ORCHESTRATOR: [orchestrator.id],
                        StackComponentType.ARTIFACT_STORE: [artifact_store.id],
                        StackComponentType.IMAGE_BUILDER: [image_builder.id],
                    }
                    with StackContext(components=components) as stack:
                        client.delete_stack(stack.id, recursive=True)
                        with pytest.raises(KeyError):
                            store.get_stack(stack.id)
                        with pytest.raises(KeyError):
                            store.get_stack_component(image_builder.id)


def test_stacks_are_accessible_by_other_users():
    """Tests accessing stack on rest zen stores."""
    client = Client()
    store = client.zen_store
    if store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support stack scoping")

    with ComponentContext(
        c_type=StackComponentType.ORCHESTRATOR,
        flavor="local",
        config={},
    ) as orchestrator:
        with ComponentContext(
            c_type=StackComponentType.ARTIFACT_STORE,
            flavor="local",
            config={},
        ) as artifact_store:
            components = {
                StackComponentType.ORCHESTRATOR: [orchestrator.id],
                StackComponentType.ARTIFACT_STORE: [artifact_store.id],
            }
            with StackContext(
                components=components,
            ) as stack:
                with UserContext(login=True):
                    #  Client() needs to be instantiated here with the new
                    #  logged-in user
                    filtered_stacks = Client().zen_store.list_stacks(
                        StackFilter(name=stack.name)
                    )
                    assert len(filtered_stacks) == 1


# .-----------.
# | Pipelines |
# '-----------'

# .----------------.
# | Pipeline runs  |
# '----------------'


def test_list_runs_is_ordered():
    """Tests listing runs returns ordered runs."""
    client = Client()
    store = client.zen_store

    num_pipelines_before = store.list_runs(PipelineRunFilter()).total

    num_runs = 5
    with PipelineRunContext(num_runs):
        pipelines = store.list_runs(PipelineRunFilter()).items
        assert (
            store.list_runs(PipelineRunFilter()).total
            == num_pipelines_before + num_runs
        )
        assert all(
            pipelines[i].created <= pipelines[i + 1].created
            for i in range(len(pipelines) - 1)
        )


def test_count_runs():
    """Tests that the count runs command returns the correct amount."""
    client = Client()
    store = client.zen_store
    if not isinstance(store, SqlZenStore):
        pytest.skip("Test only applies to SQL store")
    active_project = client.active_project
    filter_model = PipelineRunFilter(project=active_project.id)
    num_runs = store.list_runs(filter_model).total

    # At baseline this should be the same
    assert store.count_runs(filter_model) == num_runs

    with PipelineRunContext(5):
        assert (
            store.count_runs(filter_model)
            == store.list_runs(
                PipelineRunFilter(project=active_project.id)
            ).total
        )
        assert store.count_runs(filter_model) == num_runs + 5


def test_filter_runs_by_code_repo(mocker):
    """Tests filtering runs by code repository id."""
    mocker.patch.object(
        source_utils, "get_source_root", return_value=os.getcwd()
    )
    store = Client().zen_store

    with CodeRepositoryContext() as repo:
        clean_local_context = StubLocalRepositoryContext(
            code_repository=BaseCodeRepository.from_model(repo),
            root=os.getcwd(),
            commit="commit",
        )
        mocker.patch.object(
            code_repository_utils,
            "find_active_code_repository",
            return_value=clean_local_context,
        )

        with PipelineRunContext(1):
            filter_model = PipelineRunFilter(code_repository_id=uuid.uuid4())
            assert store.list_runs(filter_model).total == 0

            filter_model = PipelineRunFilter(code_repository_id=repo.id)
            assert store.list_runs(filter_model).total == 1


def test_deleting_run_deletes_steps():
    """Tests deleting run deletes its steps."""
    client = Client()
    store = client.zen_store
    with PipelineRunContext(num_runs=1) as runs:
        run_id = runs[0].id
        filter_model = StepRunFilter(pipeline_run_id=run_id)
        assert store.list_run_steps(filter_model).total == 2
        store.delete_run(run_id)
        assert store.list_run_steps(filter_model).total == 0


@step
def step_to_log_metadata(metadata: Union[str, int, bool]) -> int:
    log_metadata(metadata={"blupus": metadata}, infer_artifact=True)
    return 42


@pipeline(
    name="aria",
    model=Model(name="axl"),
    tags=["cats", "squirrels"],
    enable_cache=False,
)
def pipeline_to_log_metadata(metadata):
    step_to_log_metadata(metadata)


def test_filters_with_oneof_tags_and_run_metadata(clean_client):
    store = clean_client.zen_store

    metadata_values = [3, 25, 100, "random_string", True]

    runs = []
    for v in metadata_values:
        runs.append(pipeline_to_log_metadata(v))

    # Test oneof: name filtering
    runs_filter = PipelineRunFilter(
        name=f"oneof:{json.dumps([r.name for r in runs[:2]])}"
    )
    runs = store.list_runs(runs_filter_model=runs_filter)
    assert len(runs) == 2  # The first two runs

    # Test oneof: UUID filtering
    runs_filter = PipelineRunFilter(
        id=f"oneof:{json.dumps([str(r.id) for r in runs[:2]])}"
    )
    runs = store.list_runs(runs_filter_model=runs_filter)
    assert len(runs) == 2  # The first two runs

    # Test oneof: tags filtering
    runs_filter = PipelineRunFilter(tags='oneof:["cats", "dogs"]')
    runs = store.list_runs(runs_filter_model=runs_filter)
    assert len(runs) == len(metadata_values)  # All runs

    runs_filter = PipelineRunFilter(tags='oneof:["dogs"]')
    runs = store.list_runs(runs_filter_model=runs_filter)
    assert len(runs) == 0  # No runs

    # Test oneof: run_metadata filtering
    artifact_version_filter = ArtifactVersionFilter(
        run_metadata=["blupus:startswith:r"]
    )
    artifact_versions = store.list_artifact_versions(
        artifact_version_filter_model=artifact_version_filter
    )
    assert len(artifact_versions) == 1  # The run with "random_string"

    artifact_version_filter = ArtifactVersionFilter(
        run_metadata=["blupus:random_string"]
    )
    artifact_versions = store.list_artifact_versions(
        artifact_version_filter_model=artifact_version_filter
    )
    assert len(artifact_versions) == 1  # The run with "random_string"

    # Test oneof: formatting
    with pytest.raises(ValidationError):
        PipelineRunFilter(name="oneof:random_value")


def test_run_metadata_filtering(clean_client):
    store = clean_client.zen_store

    metadata_values = [3, 25, 100, "random_string", True]

    for v in metadata_values:
        pipeline_to_log_metadata(v)

    # Test run metadata filtering with string value
    av_filter = ArtifactVersionFilter(run_metadata=["blupus:random_string"])
    avs = store.list_artifact_versions(artifact_version_filter_model=av_filter)
    assert len(avs.items) == 1

    # Test run metadata filtering with boolean value
    av_filter = ArtifactVersionFilter(run_metadata=["blupus:true"])
    avs = store.list_artifact_versions(artifact_version_filter_model=av_filter)
    assert len(avs.items) == 1

    # Test run metadata filtering with int value
    av_filter = ArtifactVersionFilter(run_metadata=["blupus:3"])
    avs = store.list_artifact_versions(artifact_version_filter_model=av_filter)
    assert len(avs.items) == 1

    # Test run metadata filtering for a non-existent key
    av_filter = ArtifactVersionFilter(run_metadata=["non-existent:3"])
    avs = store.list_artifact_versions(artifact_version_filter_model=av_filter)
    assert len(avs.items) == 0

    # Test run metadata filtering with non-existent value
    av_filter = ArtifactVersionFilter(run_metadata=["blupus:non-existent"])
    avs = store.list_artifact_versions(artifact_version_filter_model=av_filter)
    assert len(avs.items) == 0

    # Test run metadata filtering with operator value
    av_filter = ArtifactVersionFilter(run_metadata=["blupus:lt:30"])
    avs = store.list_artifact_versions(artifact_version_filter_model=av_filter)
    assert len(avs.items) == 2  # The run with 3 and 25

    for av in avs.items:
        assert isinstance(av.run_metadata["blupus"], int)
        assert av.run_metadata["blupus"] < 30


def _create_dynamic_pipeline_run(
    clean_client: "Client",
) -> PipelineRunResponse:
    store = clean_client.zen_store
    project_id = clean_client.active_project.id

    pipeline_model = store.create_pipeline(
        PipelineRequest(
            name=sample_name("dynamic-pipeline"),
            project=project_id,
        )
    )

    step_name = sample_name("dynamic-step")
    snapshot = store.create_snapshot(
        PipelineSnapshotRequest(
            project=project_id,
            run_name_template=sample_name("dynamic-run"),
            pipeline_configuration=PipelineConfiguration(
                name=sample_name("dynamic-config")
            ),
            pipeline=pipeline_model.id,
            stack=clean_client.active_stack.id,
            client_version="0.1.0",
            server_version="0.1.0",
            step_configurations={
                step_name: Step(
                    spec=StepSpec(
                        source=Source(
                            module="acme.dynamic_step",
                            type=SourceType.INTERNAL,
                        ),
                        upstream_steps=[],
                    ),
                    config=StepConfiguration(name=step_name),
                )
            },
            is_dynamic=True,
        )
    )

    run, _ = store.get_or_create_run(
        PipelineRunRequest(
            project=project_id,
            id=uuid4(),
            name=sample_name("dynamic-run"),
            snapshot=snapshot.id,
            status=ExecutionStatus.RUNNING,
        )
    )
    return run


def test_finalize_wait_condition_lease_pauses_run_if_wait_condition_pending(
    clean_client: "Client",
):
    store = clean_client.zen_store
    run = _create_dynamic_pipeline_run(clean_client)
    condition = store.create_run_wait_condition(
        RunWaitConditionRequest(
            project=clean_client.active_project.id,
            run=run.id,
            name=sample_name("wait-condition"),
            type=RunWaitConditionType.EXTERNAL_INPUT,
        )
    )

    status = store.update_run_wait_condition_lease(
        run_wait_condition_id=condition.id,
        lease_update=RunWaitConditionLeaseUpdate(
            poller_instance_id="poller-1",
            poller_lease_expires_at=datetime.utcnow(),
            mode=RunWaitConditionLeaseMode.FINALIZE,
        ),
    )

    assert status == RunWaitConditionStatus.PENDING
    updated_run = store.get_run(run.id)
    updated_condition = store.get_run_wait_condition(condition.id)
    assert updated_run.status == ExecutionStatus.PAUSED
    assert updated_condition.status == RunWaitConditionStatus.PENDING
    assert updated_condition.poller_instance_id is None


def test_finalize_wait_condition_does_not_resume_run_from_server(
    clean_client: "Client",
):
    store = clean_client.zen_store
    run = _create_dynamic_pipeline_run(clean_client)
    condition = store.create_run_wait_condition(
        RunWaitConditionRequest(
            project=clean_client.active_project.id,
            run=run.id,
            name=sample_name("wait-condition"),
            type=RunWaitConditionType.EXTERNAL_INPUT,
        )
    )

    store.update_run_wait_condition_lease(
        run_wait_condition_id=condition.id,
        lease_update=RunWaitConditionLeaseUpdate(
            poller_instance_id="poller-1",
            poller_lease_expires_at=datetime.utcnow() + timedelta(minutes=1),
        ),
    )
    with patch.object(
        store,
        "_attempt_resume_run_from_server",
        autospec=False,
    ) as resume_mock:
        store.resolve_run_wait_condition(
            run_wait_condition_id=condition.id,
            resolve_request=RunWaitConditionResolveRequest(
                resolution=RunWaitConditionResolution.CONTINUE,
            ),
        )

        status = store.update_run_wait_condition_lease(
            run_wait_condition_id=condition.id,
            lease_update=RunWaitConditionLeaseUpdate(
                poller_instance_id="poller-1",
                poller_lease_expires_at=datetime.utcnow(),
                mode=RunWaitConditionLeaseMode.FINALIZE,
            ),
        )

    assert status == RunWaitConditionStatus.RESOLVED
    resume_mock.assert_not_called()


def test_abandon_wait_condition_lease_pauses_run_if_wait_condition_pending(
    clean_client: "Client",
):
    store = clean_client.zen_store
    run = _create_dynamic_pipeline_run(clean_client)
    condition = store.create_run_wait_condition(
        RunWaitConditionRequest(
            project=clean_client.active_project.id,
            run=run.id,
            name=sample_name("wait-condition"),
            type=RunWaitConditionType.EXTERNAL_INPUT,
        )
    )

    status = store.update_run_wait_condition_lease(
        run_wait_condition_id=condition.id,
        lease_update=RunWaitConditionLeaseUpdate(
            poller_instance_id="poller-1",
            poller_lease_expires_at=datetime.utcnow(),
            mode=RunWaitConditionLeaseMode.ABANDON,
        ),
    )

    assert status == RunWaitConditionStatus.PENDING
    updated_run = store.get_run(run.id)
    assert updated_run.status == ExecutionStatus.PAUSED


def test_abandon_wait_condition_lease_attempts_resume_for_resolved_run(
    clean_client: "Client",
):
    store = clean_client.zen_store
    run = _create_dynamic_pipeline_run(clean_client)
    condition = store.create_run_wait_condition(
        RunWaitConditionRequest(
            project=clean_client.active_project.id,
            run=run.id,
            name=sample_name("wait-condition"),
            type=RunWaitConditionType.EXTERNAL_INPUT,
        )
    )

    store.update_run_wait_condition_lease(
        run_wait_condition_id=condition.id,
        lease_update=RunWaitConditionLeaseUpdate(
            poller_instance_id="poller-1",
            poller_lease_expires_at=datetime.utcnow() + timedelta(minutes=1),
        ),
    )
    store.resolve_run_wait_condition(
        run_wait_condition_id=condition.id,
        resolve_request=RunWaitConditionResolveRequest(
            resolution=RunWaitConditionResolution.CONTINUE,
        ),
    )

    with patch.object(
        store,
        "_attempt_resume_run_from_server",
        autospec=False,
    ) as resume_mock:
        status = store.update_run_wait_condition_lease(
            run_wait_condition_id=condition.id,
            lease_update=RunWaitConditionLeaseUpdate(
                poller_instance_id="poller-1",
                poller_lease_expires_at=datetime.utcnow(),
                mode=RunWaitConditionLeaseMode.ABANDON,
            ),
        )

    assert status == RunWaitConditionStatus.RESOLVED
    resume_mock.assert_called_once_with(run_id=run.id)


def test_create_wait_condition_is_idempotent_while_pending(
    clean_client: "Client",
):
    store = clean_client.zen_store
    run = _create_dynamic_pipeline_run(clean_client)
    request = RunWaitConditionRequest(
        project=clean_client.active_project.id,
        run=run.id,
        name=sample_name("wait-condition"),
        type=RunWaitConditionType.EXTERNAL_INPUT,
        question="Need approval?",
        metadata={"owner": "alice"},
    )

    first_condition = store.create_run_wait_condition(request)
    second_condition = store.create_run_wait_condition(request)

    assert second_condition.id == first_condition.id
    assert second_condition.status == RunWaitConditionStatus.PENDING
    assert second_condition.run_metadata == first_condition.run_metadata
    assert second_condition.run_metadata == {"owner": "alice"}


def test_resolve_wait_condition_rejects_result_without_schema(
    clean_client: "Client",
):
    store = clean_client.zen_store
    run = _create_dynamic_pipeline_run(clean_client)
    condition = store.create_run_wait_condition(
        RunWaitConditionRequest(
            project=clean_client.active_project.id,
            run=run.id,
            name=sample_name("wait-condition"),
            type=RunWaitConditionType.EXTERNAL_INPUT,
        )
    )

    with pytest.raises(
        IllegalOperationError,
    ):
        store.resolve_run_wait_condition(
            run_wait_condition_id=condition.id,
            resolve_request=RunWaitConditionResolveRequest(
                resolution=RunWaitConditionResolution.CONTINUE,
                result="value",
            ),
        )


# .--------------------.
# | Pipeline run steps |
# '--------------------'


def test_get_run_step_outputs_succeeds():
    """Tests getting run step outputs."""
    client = Client()
    store = client.zen_store

    with PipelineRunContext(1):
        steps = store.list_run_steps(StepRunFilter(name="step_2"))

        for step_item in steps.items:
            run_step_outputs = store.get_run_step(step_item.id).outputs
            assert len(run_step_outputs) == 1


def test_get_run_step_inputs_succeeds():
    """Tests getting run step inputs."""
    client = Client()
    store = client.zen_store

    with PipelineRunContext(1):
        steps = store.list_run_steps(StepRunFilter(name="step_2"))
        for step_item in steps.items:
            run_step_inputs = store.get_run_step(step_item.id).inputs
            assert len(run_step_inputs) == 1


@pytest.mark.parametrize(
    "start_time",
    [utc_now() - timedelta(hours=1), None],
    ids=["started_run", "run_without_start_time"],
)
def test_step_substitutions_agree_with_and_without_metadata(
    start_time: Optional[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Responses with and without metadata carry the same substitutions.

    A run without a start time resolves `{date}` and `{time}` with the
    current time on every read, so the reads run on a later, frozen clock.
    """
    client = Client()
    store = client.zen_store
    step_name = sample_name("step")
    pipeline_model = store.create_pipeline(
        PipelineRequest(
            name=sample_name("pipeline"), project=client.active_project.id
        )
    )
    snapshot = store.create_snapshot(
        PipelineSnapshotRequest(
            project=client.active_project.id,
            run_name_template=sample_name("run"),
            pipeline_configuration=PipelineConfiguration(
                name=sample_name("pipeline"), substitutions={"team": "ml"}
            ),
            stack=client.active_stack.id,
            pipeline=pipeline_model.id,
            client_version="0.1.0",
            server_version="0.1.0",
            step_configurations={
                step_name: Step(
                    spec=StepSpec(
                        invocation_id=step_name,
                        source=Source(
                            module="acme.foo", type=SourceType.INTERNAL
                        ),
                        upstream_steps=[],
                    ),
                    config=StepConfiguration(name=step_name),
                    step_config_overrides=StepConfiguration(name=step_name),
                )
            },
        )
    )
    run, _ = store.get_or_create_run(
        PipelineRunRequest(
            project=client.active_project.id,
            name=sample_name("run"),
            snapshot=snapshot.id,
            status=ExecutionStatus.RUNNING,
            start_time=start_time,
        )
    )
    step_run = store.create_run_step(
        StepRunRequest(
            project=client.active_project.id,
            name=step_name,
            status=ExecutionStatus.RUNNING,
            pipeline_run_id=run.id,
            start_time=utc_now(),
        )
    )

    read_time = utc_now() + timedelta(days=1)
    monkeypatch.setattr(
        "zenml.config.pipeline_configurations.utc_now", lambda: read_time
    )
    without_metadata = store.get_run_step(step_run.id, hydrate=False)
    with_metadata = store.get_run_step(step_run.id, hydrate=True)

    assert without_metadata.substitutions["team"] == "ml"
    assert (
        without_metadata.substitutions
        == with_metadata.substitutions
        == with_metadata.config.substitutions
    )


# .-----------.
# | Artifacts |
# '-----------'


def test_list_unused_artifacts():
    """Tests listing with `unused=True` only returns unused artifacts."""
    client = Client()
    store = client.zen_store

    num_artifact_versions_before = store.list_artifact_versions(
        ArtifactVersionFilter()
    ).total
    num_unused_artifact_versions_before = store.list_artifact_versions(
        ArtifactVersionFilter(only_unused=True)
    ).total
    num_runs = 1
    with PipelineRunContext(num_runs):
        artifact_versions = store.list_artifact_versions(
            ArtifactVersionFilter()
        )
        assert (
            artifact_versions.total
            == num_artifact_versions_before + num_runs * 2
        )

        artifact_versions = store.list_artifact_versions(
            ArtifactVersionFilter(only_unused=True)
        )
        assert artifact_versions.total == num_unused_artifact_versions_before


def test_list_custom_named_artifacts():
    """Tests listing with `has_custom_name=True` only returns custom named artifacts with proper filtering."""
    client = Client()
    store = client.zen_store

    num_artifact_versions_before = store.list_artifact_versions(
        ArtifactVersionFilter()
    ).total
    num_matching_named_before = store.list_artifact_versions(
        ArtifactVersionFilter(
            has_custom_name=True, artifact="contains:test_step_output"
        )
    ).total
    num_runs = 1

    with PipelineRunContext(num_runs):
        artifact_versions = store.list_artifact_versions(
            ArtifactVersionFilter()
        )
        assert (
            artifact_versions.total
            == num_artifact_versions_before + num_runs * 2
        )

        artifact_versions = store.list_artifact_versions(
            ArtifactVersionFilter(
                has_custom_name=True, artifact="contains:test_step_output"
            )
        )
        assert (
            artifact_versions.total - num_matching_named_before == num_runs * 2
        )


def test_artifacts_are_not_deleted_with_run(clean_client: "Client"):
    """Tests listing with `unused=True` only returns unused artifacts."""
    store = clean_client.zen_store

    num_artifact_versions_before = store.list_artifact_versions(
        ArtifactVersionFilter()
    ).total
    num_runs = 1
    with PipelineRunContext(num_runs):
        artifacts = store.list_artifact_versions(ArtifactVersionFilter())
        assert artifacts.total == num_artifact_versions_before + num_runs * 2

        # Cleanup
        pipelines = store.list_runs(PipelineRunFilter()).items
        for p in pipelines:
            store.delete_run(p.id)

        artifacts = store.list_artifact_versions(ArtifactVersionFilter())
        assert artifacts.total == num_artifact_versions_before + num_runs * 2


def test_artifact_create_fails_with_invalid_name(clean_client: "Client"):
    """Tests that artifact creation fails with an invalid name."""
    store = clean_client.zen_store
    with pytest.raises(Exception):
        store.create_artifact(
            ArtifactRequest(
                name="I will fail\n",
                project=clean_client.active_project.id,
            ),
        )


def test_artifact_fetch_works_with_invalid_name(clean_client: "Client"):
    """Tests that artifact fetch works even with an invalid name.

    This test is only needed to ensure that legacy entities with illegal names
    would still work fine.
    """
    store = clean_client.zen_store
    ar = ArtifactRequest(
        name="I should fail\n But hacky `validate_name` protects me from it",
        project=clean_client.active_project.id,
    )
    with patch(
        "zenml.zen_stores.sql_zen_store.validate_name", return_value=None
    ):
        response = store.create_artifact(ar)

    fetched = store.get_artifact(response.id)
    assert (
        fetched.name
        == "I should fail\n But hacky `validate_name` protects me from it"
    )

    store.delete_artifact(response.id)


# .---------.
# | Logs    |
# '---------'


def test_logs_are_recorded_properly(clean_client):
    """Tests if logs are stored in the artifact store."""
    from zenml.utils.logging_utils import search_logs_by_source

    client = Client()

    run_context = PipelineRunContext(1)
    with run_context:
        steps = run_context.steps
        step1_logs = search_logs_by_source(steps[0].log_collection, "step")
        client.active_stack.log_store.flush(blocking=True)
        step1_logs_content = client.active_stack.log_store.fetch(
            step1_logs, limit=100
        )

        # Step 1 has the word log! Defined in PipelineRunContext
        assert any(
            "log" in record.message for record in step1_logs_content.items
        )


def test_logs_dont_exist_when_disabled(clean_client):
    """Tests that logs don't exist when disabled."""
    from zenml.utils.logging_utils import search_logs_by_source

    client = Client()
    store = client.zen_store

    with PipelineRunContext(num_runs=2, enable_step_logs=False):
        steps = store.list_run_steps(StepRunFilter())
        step1_logs = steps[0].log_collection
        step2_logs = steps[1].log_collection
        assert search_logs_by_source(step1_logs, "step") is None
        assert search_logs_by_source(step2_logs, "step") is None


# .--------------------.
# | Service Connectors |
# '--------------------'


def test_connector_with_no_secrets():
    """Tests a connector with no secrets."""
    client = Client()
    store = client.zen_store

    config = {
        "language": "meow",
        "foods": "tuna",
    }
    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("cat")
    resource_type_two = sample_name("feline")
    resource_id = sample_name("aria")
    auth_method = "paw-print"
    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ):
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method=auth_method,
            resource_types=[resource_type_one],
            resource_id=resource_id,
            configuration=config,
        ) as connector:
            assert connector.id is not None
            assert connector.type == connector_type
            assert connector.auth_method == auth_method
            assert connector.resource_types == [resource_type_one]
            assert connector.resource_id == resource_id
            assert connector.configuration.non_secrets == config
            assert len(connector.configuration.secrets) == 0

            registered_connector = store.get_service_connector(
                connector.id, expand_secrets=True
            )

            assert registered_connector.id == connector.id
            assert registered_connector.name == connector.name
            assert registered_connector.type == connector.type
            assert registered_connector.auth_method == connector.auth_method
            assert (
                registered_connector.resource_types == connector.resource_types
            )
            assert registered_connector.configuration.non_secrets == config
            assert len(registered_connector.configuration.secrets) == 0


def test_connector_with_secrets():
    """Tests a connector with secrets."""
    client = Client()
    store = client.zen_store

    config = {
        "language": "meow",
        "foods": "tuna",
    }
    secrets = {
        "hiding_place": "thatsformetoknowandyouneverfindout",
        "dreams": "notyourbusiness",
    }
    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("cat")
    resource_type_two = sample_name("feline")
    resource_id = sample_name("blupus")
    auth_method = "paw-print"
    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ):
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method=auth_method,
            resource_types=[resource_type_one],
            resource_id=resource_id,
            configuration=config,
            secrets=secrets,
        ) as connector:
            assert connector.id is not None
            assert connector.type == connector_type
            assert connector.auth_method == auth_method
            assert connector.resource_types == [resource_type_one]
            assert connector.resource_id == resource_id
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets

            registered_connector = store.get_service_connector(
                connector.id, expand_secrets=True
            )

            assert registered_connector.id == connector.id
            assert registered_connector.name == connector.name
            assert registered_connector.type == connector.type
            assert registered_connector.auth_method == connector.auth_method
            assert (
                registered_connector.resource_types == connector.resource_types
            )
            assert registered_connector.configuration.non_secrets == config
            assert registered_connector.configuration.plain_secrets == secrets


def test_connector_with_no_config_no_secrets():
    """Tests that a connector with no config and no secrets is possible."""
    client = Client()
    store = client.zen_store

    with ServiceConnectorContext(
        connector_type="cat'o'matic",
        auth_method="whiskers",
        resource_types=["spacecat"],
        resource_id="axl",
    ) as connector:
        assert connector.id is not None
        assert connector.type == "cat'o'matic"
        assert connector.auth_method == "whiskers"
        assert connector.resource_types == ["spacecat"]
        assert connector.resource_id == "axl"
        assert len(connector.configuration) == 0
        assert len(connector.configuration.non_secrets) == 0
        assert len(connector.configuration.secrets) == 0

        registered_connector = store.get_service_connector(
            connector.id, expand_secrets=True
        )

        assert registered_connector.id == connector.id
        assert registered_connector.name == connector.name
        assert registered_connector.type == connector.type
        assert registered_connector.auth_method == connector.auth_method
        assert registered_connector.resource_types == connector.resource_types
        assert len(registered_connector.configuration) == 0
        assert len(registered_connector.configuration.non_secrets) == 0
        assert len(registered_connector.configuration.secrets) == 0


def test_connector_with_labels():
    """Tests that a connector with labels is possible."""
    client = Client()
    store = client.zen_store

    config = {
        "language": "meow",
        "foods": "tuna",
    }
    secrets = {
        "hiding_place": "thatsformetoknowandyouneverfindout",
        "dreams": "notyourbusiness",
    }
    labels = {
        "whereabouts": "unknown",
        "age": "eternal",
    }
    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("cat")
    resource_type_two = sample_name("feline")
    resource_id = sample_name("aria")
    auth_method = "tail-print"
    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ):
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method=auth_method,
            resource_types=[resource_type_one],
            resource_id=resource_id,
            configuration=config,
            secrets=secrets,
            labels=labels,
        ) as connector:
            assert connector.id is not None
            assert connector.type == connector_type
            assert connector.auth_method == auth_method
            assert connector.resource_types == [resource_type_one]
            assert connector.resource_id == resource_id
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets
            assert connector.labels == labels

            registered_connector = store.get_service_connector(
                connector.id, expand_secrets=True
            )

            assert registered_connector.id == connector.id
            assert registered_connector.name == connector.name
            assert registered_connector.type == connector.type
            assert registered_connector.auth_method == connector.auth_method
            assert (
                registered_connector.resource_types == connector.resource_types
            )
            assert registered_connector.configuration.non_secrets == config
            assert registered_connector.configuration.plain_secrets == secrets
            assert registered_connector.labels == labels


def test_connector_secret_share_lifespan():
    """Tests that a connector's secret shares its lifespan."""
    client = Client()
    store = client.zen_store

    config = {
        "language": "meow",
        "foods": "tuna",
    }
    secrets = {
        "hiding_place": "thatsformetoknowandyouneverfindout",
        "dreams": "notyourbusiness",
    }
    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("cat")
    resource_type_two = sample_name("feline")
    resource_id = sample_name("blupus")
    auth_method = "paw-print"
    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ):
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method=auth_method,
            resource_types=[resource_type_one],
            resource_id=resource_id,
            configuration=config,
            secrets=secrets,
        ) as connector:
            assert connector.id is not None
            assert connector.type == connector_type
            assert connector.auth_method == auth_method
            assert connector.resource_types == [resource_type_one]
            assert connector.resource_id == resource_id
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets

            store.delete_service_connector(connector.id)

            with pytest.raises(KeyError):
                store.get_service_connector(connector.id)


def test_connector_name_reuse_for_same_user_fails():
    """Tests that a connector's name cannot be re-used for the same user."""

    with ServiceConnectorContext(
        connector_type="cat'o'matic",
        auth_method="paw-print",
        resource_types=["cat"],
    ) as connector_one:
        with pytest.raises(EntityExistsError):
            with ServiceConnectorContext(
                name=connector_one.name,
                connector_type="cat'o'matic",
                auth_method="paw-print",
                resource_types=["cat"],
            ):
                pass


def test_connector_name_reuse_for_different_user_fails():
    """Tests that a connector's name cannot be re-used by another user."""
    if Client().zen_store.type == StoreType.SQL:
        pytest.skip("SQL Zen Stores do not support user switching.")

    with ServiceConnectorContext(
        connector_type="cat'o'matic",
        auth_method="paw-print",
        resource_types=["cat"],
    ) as connector_one:
        with UserContext(login=True):
            #  Client() needs to be instantiated here with the new
            #  logged-in user
            other_client = Client()

            with pytest.raises(EntityExistsError):
                with ServiceConnectorContext(
                    name=connector_one.name,
                    connector_type="cat'o'matic",
                    auth_method="paw-print",
                    resource_types=["cat"],
                    client=other_client,
                ):
                    pass


def test_connector_list():
    """Tests connector listing and filtering."""
    client = Client()
    store = client.zen_store

    config1 = {
        "language": "meow",
        "foods": "tuna",
    }
    secrets1 = {
        "hiding_place": "thatsformetoknowandyouneverfindout",
        "dreams": "notyourbusiness",
    }
    labels1 = {
        "whereabouts": "unknown",
        "age": "eternal",
    }
    config2 = {
        "language": "beast",
        "foods": "everything",
    }
    secrets2 = {
        "hiding_place": "someplaceyouwillneverfindme",
        "dreams": "milkandmiceandeverythingnice",
    }
    labels2 = {
        "whereabouts": "everywhere",
        "weight": "ethereal",
    }
    config3 = {
        "language": "mousespeech",
        "foods": "cheese",
    }
    secrets3 = {
        "hiding_place": "underthebed",
        "dreams": "cheesecheesecheese",
    }
    labels3 = {
        "whereabouts": "unknown",
        "nick": "rodent",
    }

    with ServiceConnectorContext(
        connector_type="cat'o'matic",
        auth_method="paw-print",
        resource_types=["cat"],
        resource_id="aria",
        configuration=config1,
        secrets=secrets1,
        labels=labels1,
    ) as aria_connector:
        with ServiceConnectorContext(
            connector_type="tail'o'matic",
            auth_method="tail-print",
            resource_types=["cat", "mouse"],
            configuration=config2,
            secrets=secrets2,
            labels=labels2,
        ) as multi_connector:
            with ServiceConnectorContext(
                connector_type="tail'o'matic",
                auth_method="tail-print",
                resource_types=["mouse"],
                resource_id="bartholomew",
                configuration=config3,
                secrets=secrets3,
                labels=labels3,
            ) as rodent_connector:
                # List all connectors
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter()
                ).items
                assert len(connectors) >= 3
                assert aria_connector in connectors
                assert multi_connector in connectors
                assert rodent_connector in connectors

                # Filter by name
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(name=aria_connector.name)
                ).items
                assert len(connectors) == 1
                assert aria_connector.id == connectors[0].id

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(name=multi_connector.name)
                ).items
                assert len(connectors) == 1
                assert multi_connector.id == connectors[0].id

                # Filter by connector type
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(connector_type="cat'o'matic")
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id in [c.id for c in connectors]
                assert multi_connector.id not in [c.id for c in connectors]
                assert rodent_connector.id not in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(connector_type="tail'o'matic")
                ).items
                assert len(connectors) >= 2
                assert aria_connector.id not in [c.id for c in connectors]
                assert multi_connector.id in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                # Filter by auth method
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(auth_method="paw-print")
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id in [c.id for c in connectors]
                assert multi_connector.id not in [c.id for c in connectors]
                assert rodent_connector.id not in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(auth_method="tail-print")
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id not in [c.id for c in connectors]
                assert multi_connector.id in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                # Filter by resource type
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(resource_type="cat")
                ).items
                assert len(connectors) >= 2
                assert aria_connector.id in [c.id for c in connectors]
                assert multi_connector.id in [c.id for c in connectors]
                assert rodent_connector.id not in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(resource_type="mouse")
                ).items
                assert len(connectors) >= 2
                assert aria_connector.id not in [c.id for c in connectors]
                assert multi_connector.id in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                # Filter by resource id
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(
                        resource_type="cat",
                        resource_id="aria",
                    )
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id in [c.id for c in connectors]
                assert multi_connector.id not in [c.id for c in connectors]
                assert rodent_connector.id not in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(
                        resource_type="mouse",
                        resource_id="bartholomew",
                    )
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id not in [c.id for c in connectors]
                assert multi_connector.id not in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                # Filter by labels
                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(labels={"whereabouts": "unknown"})
                ).items
                assert len(connectors) >= 2
                assert aria_connector.id in [c.id for c in connectors]
                assert multi_connector.id not in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(labels={"whereabouts": None})
                ).items
                assert len(connectors) >= 3
                assert aria_connector.id in [c.id for c in connectors]
                assert multi_connector.id in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(
                        labels={"nick": "rodent", "whereabouts": "unknown"}
                    )
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id not in [c.id for c in connectors]
                assert multi_connector.id not in [c.id for c in connectors]
                assert rodent_connector.id in [c.id for c in connectors]

                connectors = store.list_service_connectors(
                    ServiceConnectorFilter(
                        labels={"weight": None, "whereabouts": None}
                    )
                ).items
                assert len(connectors) >= 1
                assert aria_connector.id not in [c.id for c in connectors]
                assert multi_connector.id in [c.id for c in connectors]
                assert rodent_connector.id not in [c.id for c in connectors]


def _update_connector_and_test(
    new_name: Optional[str] = None,
    new_connector_type: Optional[str] = None,
    new_auth_method: Optional[str] = None,
    new_resource_types: Optional[List[str]] = None,
    new_resource_id_or_not: Optional[Tuple[Optional[str]]] = None,
    new_config: Optional[Dict[str, str]] = None,
    new_secrets: Optional[Dict[str, str]] = None,
    new_expires_at: Optional[datetime] = None,
    new_expiration_seconds_or_not: Optional[Tuple[Optional[int]]] = None,
    new_labels: Optional[Dict[str, str]] = None,
):
    """Helper function to update a connector and test that the update was successful."""
    client = Client()
    store = client.zen_store

    config = {
        "language": "meow",
        "foods": "tuna",
    }
    secrets = {
        "hiding_place": "thatsformetoknowandyouneverfindout",
        "dreams": "notyourbusiness",
    }
    labels = {
        "whereabouts": "unknown",
        "age": "eternal",
    }
    now = datetime.utcnow()

    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("cat")
    resource_type_two = sample_name("feline")
    resource_id = sample_name("blupus")
    auth_method = "paw-print"
    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ):
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method=auth_method,
            resource_types=[resource_type_one],
            resource_id=resource_id,
            configuration=config,
            secrets=secrets,
            expires_at=now,
            expiration_seconds=60,
            labels=labels,
        ) as connector:
            assert connector.id is not None
            assert connector.type == connector_type
            assert connector.auth_method == auth_method
            assert connector.resource_types == [resource_type_one]
            assert connector.resource_id == resource_id
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets
            assert connector.labels == labels

            # Update the connector
            # NOTE: we need to pass the `resource_id` and `expiration_seconds`
            # fields in the update model, otherwise the update will remove them
            # from the connector.
            new_resource_id = (
                new_resource_id_or_not[0]
                if new_resource_id_or_not
                else connector.resource_id
            )
            new_expiration_seconds = (
                new_expiration_seconds_or_not[0]
                if new_expiration_seconds_or_not
                else connector.expiration_seconds
            )
            if new_config is not None or new_secrets is not None:
                new_sc_config = ServiceConnectorConfiguration(
                    **new_config or {}
                )
                if new_secrets:
                    new_sc_config.add_secrets(new_secrets)
            else:
                new_sc_config = None

            updated_service_connector = store.update_service_connector(
                connector.id,
                update=ServiceConnectorUpdate(
                    name=new_name,
                    connector_type=new_connector_type,
                    auth_method=new_auth_method,
                    resource_types=new_resource_types,
                    resource_id=new_resource_id,
                    configuration=new_sc_config,
                    expires_at=new_expires_at,
                    expiration_seconds=new_expiration_seconds,
                    labels=new_labels,
                ),
            )

            assert updated_service_connector.id == connector.id
            assert updated_service_connector.name == new_name or connector.name
            assert (
                updated_service_connector.type == new_connector_type
                or connector.type
            )
            assert (
                updated_service_connector.auth_method == new_auth_method
                or connector.auth_method
            )
            assert (
                updated_service_connector.resource_types == new_resource_types
                or connector.resource_types
            )
            assert updated_service_connector.resource_id == new_resource_id

            # the `configuration` field represents a full
            # valid configuration update, not just a partial update. If it is
            # set (i.e. not None) in the update, its values will replace the
            # existing configuration values.
            if new_config is not None or new_secrets is not None:
                assert updated_service_connector.configuration.non_secrets == (
                    new_config or {}
                )
                assert (
                    updated_service_connector.configuration.plain_secrets
                    == (new_secrets or {})
                )
            else:
                assert (
                    updated_service_connector.configuration.non_secrets
                    == connector.configuration.non_secrets
                )
                assert (
                    updated_service_connector.configuration.plain_secrets
                    == connector.configuration.plain_secrets
                )

            # Check that the connector has been updated
            registered_connector = store.get_service_connector(
                connector.id, expand_secrets=True
            )

            assert registered_connector.id == connector.id
            assert registered_connector.name == new_name or connector.name
            assert (
                registered_connector.type == new_connector_type
                or connector.type
            )
            assert (
                registered_connector.auth_method == new_auth_method
                or connector.auth_method
            )
            assert (
                registered_connector.resource_types == new_resource_types
                or connector.resource_types
            )
            assert registered_connector.resource_id == new_resource_id

            # the `configuration` field represents a full
            # valid configuration update, not just a partial update. If it is
            # set (i.e. not None) in the update, its values will replace the
            # existing configuration values.

            if new_config is not None or new_secrets is not None:
                assert registered_connector.configuration.non_secrets == (
                    new_config or {}
                )
                assert registered_connector.configuration.plain_secrets == (
                    new_secrets or {}
                )
            else:
                assert (
                    registered_connector.configuration.non_secrets
                    == connector.configuration.non_secrets
                )
                assert (
                    registered_connector.configuration.plain_secrets
                    == connector.configuration.plain_secrets
                )


def test_connector_update_name():
    """Tests that a connector's name can be updated."""
    _update_connector_and_test(
        new_name="axl-incognito",
    )


def test_connector_update_resource_types():
    """Tests that a connector's resource types can be updated."""
    _update_connector_and_test(new_resource_types=["cat", "dog"])


def test_connector_update_resource_id():
    """Tests that a connector's resource ID can be updated or removed."""
    _update_connector_and_test(new_resource_id_or_not=("axl",))
    _update_connector_and_test(new_resource_id_or_not=(None,))


def test_connector_update_auth_method():
    """Tests that a connector's auth method can be updated."""
    _update_connector_and_test(
        new_auth_method="tail-print",
    )


def test_connector_update_config():
    """Tests that a connector's configuration and secrets can be updated."""

    new_config = {
        "language": "purr",
        "chase": "own-tail",
    }
    new_secrets = {
        "hiding_place": "anotherplaceyouwillneverfindme",
        "dreams": "firebreathingdragon",
    }

    _update_connector_and_test(
        new_config=new_config,
    )
    _update_connector_and_test(
        new_secrets=new_secrets,
    )
    _update_connector_and_test(
        new_config=new_config,
        new_secrets=new_secrets,
    )
    _update_connector_and_test(
        new_config={},
    )
    _update_connector_and_test(
        new_secrets={},
    )


def test_connector_update_expiration():
    """Tests that a connector's expiration period can be updated or removed."""
    _update_connector_and_test(new_expiration_seconds_or_not=(90,))
    _update_connector_and_test(new_expiration_seconds_or_not=(None,))


def test_connector_update_expires_at():
    """Tests that a connector's expiration date can be updated."""
    _update_connector_and_test(new_expires_at=datetime.now())


def test_connector_update_labels():
    """Tests that a connector's labels can be updated."""
    labels = {
        "whereabouts": "everywhere",
        "form": "fluid",
    }
    _update_connector_and_test(new_labels=labels)
    _update_connector_and_test(new_labels={})


def test_connector_name_update_fails_if_exists():
    """Tests that a connector's name cannot be updated to an existing name."""

    client = Client()
    store = client.zen_store

    with ServiceConnectorContext(
        connector_type="cat'o'matic",
        auth_method="paw-print",
        resource_types=["cat"],
    ) as connector_one:
        with ServiceConnectorContext(
            connector_type="cat'o'matic",
            auth_method="paw-print",
            resource_types=["cat"],
        ) as connector_two:
            with pytest.raises(EntityExistsError):
                store.update_service_connector(
                    connector_one.id,
                    update=ServiceConnectorUpdate(name=connector_two.name),
                )


# .-------------------------.
# | Service Connector Types |
# '-------------------------'


def test_connector_type_register():
    """Tests that a connector type can be registered locally."""

    client = Client()
    store = client.zen_store

    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("scratch")
    resource_type_two = sample_name("purr")

    with pytest.raises(KeyError):
        store.get_service_connector_type(connector_type)
    assert (
        store.list_service_connector_types(connector_type=connector_type) == []
    )
    assert (
        store.list_service_connector_types(resource_type=resource_type_one)
        == []
    )
    assert (
        store.list_service_connector_types(resource_type=resource_type_two)
        == []
    )

    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ) as connector_type_spec:
        assert (
            store.get_service_connector_type(connector_type)
            == connector_type_spec
        )
        assert store.list_service_connector_types(
            resource_type=resource_type_one
        ) == [connector_type_spec]
        assert store.list_service_connector_types(
            resource_type=resource_type_two
        ) == [connector_type_spec]


def test_connector_validation():
    """Tests that a connector type is used to validate a connector."""

    client = Client()
    store = client.zen_store

    if store.type != StoreType.SQL:
        pytest.skip("Only applicable to SQL store")

    connector_type = sample_name("cat'o'matic")
    resource_type_one = sample_name("scratch")
    resource_type_two = sample_name("purr")

    with ServiceConnectorTypeContext(
        connector_type=connector_type,
        resource_type_one=resource_type_one,
        resource_type_two=resource_type_two,
    ):
        # All attributes
        config = {
            "color": "pink",
            "name": "aria",
        }
        secrets = {
            "hiding_spot": "thatsformetoknowandyouneverfindout",
            "secret_word": "meowmeowmeow",
        }
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method="voice-print",
            resource_types=[resource_type_one, resource_type_two],
            configuration=config,
            secrets=secrets,
        ) as connector:
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets

        # Only required attributes
        config = {
            "name": "aria",
        }
        secrets = {
            "secret_word": "meowmeowmeow",
        }
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method="voice-print",
            resource_types=[resource_type_one, resource_type_two],
            configuration=config,
            secrets=secrets,
        ) as connector:
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets

        # Missing required configuration attribute
        config = {}
        secrets = {
            "secret_word": "meowmeowmeow",
        }
        with pytest.raises(ValueError):
            with ServiceConnectorContext(
                connector_type=connector_type,
                auth_method="voice-print",
                resource_types=[resource_type_one, resource_type_two],
                configuration=config,
                secrets=secrets,
            ):
                pass

        # Missing required secret attribute
        config = {
            "name": "aria",
        }
        secrets = {}
        with pytest.raises(ValueError):
            with ServiceConnectorContext(
                connector_type=connector_type,
                auth_method="voice-print",
                resource_types=[resource_type_one, resource_type_two],
                configuration=config,
                secrets=secrets,
            ):
                pass

        # All attributes mashed together
        config = {
            "color": "pink",
            "name": "aria",
        }
        secrets = {
            "hiding_spot": "thatsformetoknowandyouneverfindout",
            "secret_word": "meowmeowmeow",
        }
        full_config = config.copy()
        full_config.update(secrets)
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method="voice-print",
            resource_types=[resource_type_one, resource_type_two],
            configuration=full_config,
        ) as connector:
            assert connector.configuration.non_secrets == config
            assert connector.configuration.plain_secrets == secrets

        # Different auth method
        with pytest.raises(ValueError):
            with ServiceConnectorContext(
                connector_type=connector_type,
                auth_method="claw-marks",
                resource_types=[resource_type_one, resource_type_two],
                configuration=config,
                secrets=secrets,
            ):
                pass

        # Wrong auth method
        with pytest.raises(ValueError):
            with ServiceConnectorContext(
                connector_type=connector_type,
                auth_method="retina-scan",
                resource_types=[resource_type_one, resource_type_two],
                configuration=config,
                secrets=secrets,
            ):
                pass

        # Single type
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method="voice-print",
            resource_types=[resource_type_one],
            configuration=config,
            secrets=secrets,
        ):
            pass

        # Wrong resource type
        with pytest.raises(ValueError):
            with ServiceConnectorContext(
                connector_type=connector_type,
                auth_method="voice-print",
                resource_types=["purr"],
                configuration=config,
                secrets=secrets,
            ):
                pass

        # Single instance
        with ServiceConnectorContext(
            connector_type=connector_type,
            auth_method="voice-print",
            resource_types=[resource_type_one],
            resource_id="aria",
            configuration=config,
            secrets=secrets,
        ):
            pass


#################
# Models
#################
class TestModel:
    def test_latest_version_properly_fetched(self):
        """Test that latest version can be properly fetched."""
        with ModelContext() as created_model:
            zs = Client().zen_store
            assert zs.get_model(created_model.id).latest_version_name is None
            assert zs.get_model(created_model.id).latest_version_id is None
            for name in ["great one", "yet another one"]:
                mv = zs.create_model_version(
                    ModelVersionRequest(
                        project=created_model.project_id,
                        model=created_model.id,
                        name=name,
                    )
                )
                assert (
                    zs.get_model(created_model.id).latest_version_name
                    == mv.name
                )
                assert (
                    zs.get_model(created_model.id).latest_version_id == mv.id
                )
                time.sleep(1)  # thanks to MySQL again!

    def test_update_name(self, clean_client: "Client"):
        """Test that update name works, if model version exists."""
        with ModelContext() as model_:
            zs = clean_client.zen_store
            model = zs.get_model(model_.id)
            assert model.name == model_.name

            zs.update_model(
                model_id=model_.id,
                model_update=ModelUpdate(
                    name="and yet another one",
                ),
            )
            model = zs.get_model(model_.id)
            assert model.name == "and yet another one"

    def test_list_by_tag(self, clean_client: "Client"):
        """Test that listing works with tag filters."""
        with ModelContext():
            zs = clean_client.zen_store

            ms = zs.list_models(model_filter_model=ModelFilter(tags=[""]))
            assert len(ms) == 0

            ms = zs.list_models(model_filter_model=ModelFilter(tags=["foo"]))
            assert len(ms) == 1

            ms = zs.list_models(model_filter_model=ModelFilter(tags=["bar"]))
            assert len(ms) == 1

            ms = zs.list_models(
                model_filter_model=ModelFilter(tags=["non_existent_tag"])
            )
            assert len(ms) == 0

    def test_create_fails_with_invalid_name(self):
        """Test that creation fails with invalid name."""
        c = Client()
        zs = c.zen_store
        with pytest.raises(ValueError):
            zs.create_model(
                ModelRequest(
                    project=c.active_project.id,
                    name="I will fail\n",
                )
            )


class TestModelVersion:
    def test_create_pass(self):
        """Test that vanilla creation pass."""
        with ModelContext() as model:
            zs = Client().zen_store
            zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )

    def test_create_fail_with_invalid_name(self):
        """Test that creation fails with invalid name."""
        with ModelContext() as model:
            zs = Client().zen_store
            with pytest.raises(ValueError):
                zs.create_model_version(
                    ModelVersionRequest(
                        project=model.project_id,
                        model=model.id,
                        name="I will fail\n",
                    )
                )

    def test_create_duplicated(self):
        """Test that duplicated creation fails."""
        with ModelContext() as model:
            zs = Client().zen_store
            zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            with pytest.raises(EntityExistsError):
                zs.create_model_version(
                    ModelVersionRequest(
                        project=model.project_id,
                        model=model.id,
                        name="great one",
                    )
                )

    def test_create_no_model(self):
        """Test that model relation in DB works."""
        with ModelContext() as model:
            zs = Client().zen_store
            with pytest.raises(KeyError):
                zs.create_model_version(
                    ModelVersionRequest(
                        project=model.project_id,
                        model=uuid4(),
                        name="great one",
                    )
                )

    def test_get_not_found(self):
        """Test that get fails if not found."""
        with ModelContext():
            zs = Client().zen_store
            with pytest.raises(KeyError):
                zs.get_model_version(
                    model_version_id=uuid4(),
                )

    def test_get_found(self):
        """Test that get works, if model version exists."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            mv2 = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    model=model.id, name="great one"
                ),
            ).items[0]
            assert mv1.id == mv2.id

    def test_list_empty(self):
        """Test list without any versions."""
        with ModelContext() as model:
            zs = Client().zen_store
            mvs = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    model=model.id,
                ),
            )
            assert len(mvs) == 0

    def test_list_not_empty(self):
        """Test list with some versions."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            mv2 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="and yet another one",
                )
            )
            mvs = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    model=model.id,
                ),
            )
            assert len(mvs) == 2
            assert mv1 in mvs
            assert mv2 in mvs

    def test_list_by_tags(self, clean_client: "Client"):
        """Test list using tag filter."""
        with ModelContext() as model:
            mv1 = clean_client.zen_store.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                    tags=["tag1", "tag2"],
                )
            )
            mv2 = clean_client.zen_store.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="and yet another one",
                    tags=["tag3", "tag2"],
                )
            )
            mvs = clean_client.zen_store.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    tags="tag1",
                    model=model.id,
                ),
            )
            assert len(mvs) == 1
            assert mv1 in mvs

            mvs = clean_client.zen_store.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    tags="tag2",
                    model=model.id,
                ),
            )
            assert len(mvs) == 2
            assert mv1 in mvs
            assert mv2 in mvs

            mvs = clean_client.zen_store.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    tags="tag3",
                    model=model.id,
                ),
            )
            assert len(mvs) == 1
            assert mv2 in mvs

            mvs = clean_client.zen_store.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    tags="ngon_existent_tag",
                    model=model.id,
                ),
            )
            assert len(mvs) == 0

    def test_delete_not_found(self):
        """Test that delete fails if not found."""
        with ModelContext():
            zs = Client().zen_store
            with pytest.raises(KeyError):
                zs.delete_model_version(
                    model_version_id=uuid4(),
                )

    def test_delete_found(self):
        """Test that delete works, if model version exists."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            zs.delete_model_version(
                model_version_id=mv.id,
            )
            mvl = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    name="great one",
                    model=model.id,
                ),
            ).items
            assert len(mvl) == 0

    def test_update_not_found(self):
        """Test that update fails if not found."""
        with ModelContext():
            zs = Client().zen_store
            with pytest.raises(KeyError):
                zs.update_model_version(
                    model_version_id=uuid4(),
                    model_version_update_model=ModelVersionUpdate(
                        stage="staging",
                        force=False,
                    ),
                )

    def test_update_not_forced(self):
        """Test that update fails if not forced on existing stage version."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            mv2 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="yet another one",
                )
            )
            zs.update_model_version(
                model_version_id=mv1.id,
                model_version_update_model=ModelVersionUpdate(
                    stage="staging",
                    force=False,
                ),
            )
            mv2 = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    stage="staging",
                    model=model.id,
                ),
            ).items[0]
            assert mv1.id == mv2.id
            mv3 = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    stage=ModelStages.STAGING,
                    model=model.id,
                ),
            ).items[0]
            assert mv1.id == mv3.id

    def test_update_name_and_description(self, clean_client: "Client"):
        """Test that update name works, if model version exists."""
        with ModelContext() as model:
            zs = clean_client.zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                    description="this is great",
                )
            )
            mv = zs.get_model_version(mv1.id)
            assert mv.name == "great one"
            assert mv.description == "this is great"

            zs.update_model_version(
                model_version_id=mv1.id,
                model_version_update_model=ModelVersionUpdate(
                    name="and yet another one",
                    description="this is great and better",
                ),
            )
            mv = zs.get_model_version(mv1.id)
            assert mv.name == "and yet another one"
            assert mv.description == "this is great and better"

    def test_in_stage_not_found(self):
        """Test that get in stage fails if not found."""
        with ModelContext() as model:
            zs = Client().zen_store
            zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )

            mvl = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    stage=ModelStages.STAGING,
                    model=model.id,
                ),
            ).items

            assert len(mvl) == 0

    def test_latest_found(self):
        """Test that get latest works, if model version exists."""
        with ModelContext() as model:
            zs = Client().zen_store
            zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            time.sleep(1)  # thanks to MySQL way of storing datetimes
            latest = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="yet another one",
                )
            )
            found_latest = Client().get_model_version(
                model_name_or_id=model.id
            )
            assert latest.id == found_latest.id

    def test_update_forced(self):
        """Test that update works, if model version in stage exists and force=True."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            mv2 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="yet another one",
                )
            )
            zs.update_model_version(
                model_version_id=mv1.id,
                model_version_update_model=ModelVersionUpdate(
                    stage="staging",
                    force=False,
                ),
            )
            assert (
                zs.get_model_version(
                    model_version_id=mv1.id,
                ).stage
                == "staging"
            )
            zs.update_model_version(
                model_version_id=mv2.id,
                model_version_update_model=ModelVersionUpdate(
                    stage="staging",
                    force=True,
                    name="I changed that...",
                ),
            )

            assert (
                zs.get_model_version(
                    model_version_id=mv1.id,
                ).stage
                == "archived"
            )
            assert (
                zs.get_model_version(
                    model_version_id=mv2.id,
                ).stage
                == "staging"
            )
            assert (
                zs.get_model_version(
                    model_version_id=mv2.id,
                ).name
                == "I changed that..."
            )

    def test_update_public_interface(self):
        """Test that update works via public interface."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                )
            )

            assert mv1.stage is None
            mv1.set_stage("staging")
            assert (
                zs.get_model_version(
                    model_version_id=mv1.id,
                ).stage
                == "staging"
            )

            assert (
                zs.get_model_version(
                    model_version_id=mv1.id,
                ).name
                == "1"
            )

    def test_update_public_interface_bad_stage(self):
        """Test that update fails via public interface on bad stage value."""
        with ModelContext() as model:
            zs = Client().zen_store
            mv1 = zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )

            with pytest.raises(ValueError):
                mv1.set_stage("my_super_stage")

    def test_model_bad_stage(self):
        """Test that update fails on bad stage value."""
        with pytest.raises(ValueError):
            ModelVersionUpdate(stage="my_super_stage")

    def test_model_ok_stage(self):
        """Test that update works on valid stage value."""
        mvum = ModelVersionUpdate(stage="staging")
        assert mvum.stage == "staging"

    def test_increments_version_number(self):
        """Test that increment version number works on sequential insertions."""
        with ModelContext() as model:
            zs = Client().zen_store
            zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great one",
                )
            )
            time.sleep(1)  # thanks MySQL again!
            zs.create_model_version(
                ModelVersionRequest(
                    project=model.project_id,
                    model=model.id,
                    name="great second",
                )
            )

            model_versions = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    model=model.id,
                ),
            )
            assert len(model_versions) == 2
            assert model_versions[0].name == "great one"
            assert model_versions[1].name == "great second"
            assert model_versions[0].number == 1
            assert model_versions[1].number == 2

    def test_get_found_by_number(self):
        """Test that get works by integer version number."""
        with ModelContext(create_version=True) as model_version:
            zs = Client().zen_store
            found = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    number=1,
                    model=model_version.model.id,
                ),
            ).items[0]
            assert found.id == model_version.id
            assert found.number == 1
            assert found.name == model_version.name

    def test_get_not_found_by_number(self):
        """Test that get fails by integer version number, if not found and by string version number, cause treated as name."""
        with ModelContext(create_version=True) as model_version:
            zs = Client().zen_store

            found = zs.list_model_versions(
                model_version_filter_model=ModelVersionFilter(
                    number=2,
                    model=model_version.model.id,
                ),
            ).items

            assert len(found) == 0


class TestModelVersionArtifactLinks:
    def test_link_create_pass(self):
        with ModelContext(True, create_artifacts=1) as (
            model_version,
            artifacts,
        ):
            zs = Client().zen_store
            zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[0].id,
                )
            )

    def test_link_create_versioned(self):
        with ModelContext(True, create_artifacts=2) as (
            model_version,
            artifacts,
        ):
            zs = Client().zen_store
            al1 = zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[0].id,
                )
            )
            assert al1.artifact_version.id == artifacts[0].id
            al2 = zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[1].id,
                )
            )
            assert al2.artifact_version.id == artifacts[1].id

    def test_link_create_duplicated_by_id(self):
        """Assert that creating a link with the same artifact returns the same link."""
        with ModelContext(True, create_artifacts=1) as (
            model_version,
            artifacts,
        ):
            zs = Client().zen_store
            link1 = zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[0].id,
                )
            )

            link2 = zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[0].id,
                )
            )

            assert link1.id == link2.id

    def test_link_create_single_version_of_same_output_name_from_different_steps(
        self,
    ):
        with ModelContext(True, create_artifacts=2) as (
            model_version,
            artifacts,
        ):
            zs = Client().zen_store
            zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[0].id,
                )
            )
            zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[1].id,
                )
            )

            links = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(links) == 2

    def test_link_delete_found(self):
        with ModelContext(True, create_artifacts=1) as (
            model_version,
            artifacts,
        ):
            zs = Client().zen_store
            link = zs.create_model_version_artifact_link(
                ModelVersionArtifactRequest(
                    model_version=model_version.id,
                    artifact_version=artifacts[0].id,
                )
            )
            zs.delete_model_version_artifact_link(
                model_version_id=model_version.id,
                model_version_artifact_link_name_or_id=link.id,
            )
            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0

    def test_link_delete_all(self):
        with ModelContext(True, create_artifacts=2) as (
            model_version,
            artifacts,
        ):
            zs = Client().zen_store
            for artifact in artifacts:
                zs.create_model_version_artifact_link(
                    ModelVersionArtifactRequest(
                        model_version=model_version.id,
                        artifact_version=artifact.id,
                    )
                )
            zs.delete_all_model_version_artifact_links(
                model_version_id=model_version.id,
            )
            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0

    def test_link_delete_not_found(self):
        with ModelContext(True) as model_version:
            zs = Client().zen_store
            with pytest.raises(KeyError):
                zs.delete_model_version_artifact_link(
                    model_version_id=model_version.id,
                    model_version_artifact_link_name_or_id="link",
                )

    def test_link_list_empty(self):
        with ModelContext(True) as model_version:
            zs = Client().zen_store
            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0

    def test_link_list_populated(self):
        with ModelContext(
            True,
            create_artifacts=4,
            artifact_types=[
                ArtifactType.DATA,
                ArtifactType.MODEL,
                ArtifactType.SERVICE,
                ArtifactType.DATA,
            ],
        ) as (
            model_version,
            artifacts,
        ):
            client = Client()
            zs = client.zen_store
            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0
            for artifact in artifacts:
                zs.create_model_version_artifact_link(
                    ModelVersionArtifactRequest(
                        model_version=model_version.id,
                        artifact_version=artifact.id,
                    )
                )
            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == len(artifacts)

            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id, only_data_artifacts=True
                ),
            )
            assert len(mvls) == 2

            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id,
                    only_model_artifacts=True,
                ),
            )
            assert len(mvls) == 1

            mvls = zs.list_model_version_artifact_links(
                model_version_artifact_link_filter_model=ModelVersionArtifactFilter(
                    model_version_id=model_version.id,
                    only_deployment_artifacts=True,
                ),
            )
            assert len(mvls) == 1

            mv = zs.get_model_version(
                model_version_id=model_version.id,
            )

            assert len(mv.model_artifact_ids) == 1
            assert len(mv.data_artifact_ids) == 2
            assert len(mv.deployment_artifact_ids) == 1

            assert isinstance(
                mv.get_model_artifact(artifacts[1].name),
                ArtifactVersionResponse,
            )
            assert isinstance(
                mv.get_data_artifact(artifacts[0].name),
                ArtifactVersionResponse,
            )
            assert isinstance(
                mv.get_deployment_artifact(artifacts[2].name),
                ArtifactVersionResponse,
            )
            assert (
                mv.model_artifacts[artifacts[1].name]["1"].id
                == artifacts[1].id
            )
            assert (
                mv.get_model_artifact(artifacts[1].name, "1")
                == mv.model_artifacts[artifacts[1].name]["1"]
            )
            assert (
                mv.get_deployment_artifact(artifacts[2].name, "1")
                == mv.deployment_artifacts[artifacts[2].name]["1"]
            )

    def test_link_list_query_count_does_not_grow_with_links(self):
        """Listing links loads their artifact versions with the links."""
        counts = []
        for count in (1, 4):
            with ModelContext(True, create_artifacts=count) as (
                model_version,
                artifacts,
            ):
                zs = Client().zen_store
                if not isinstance(zs, SqlZenStore):
                    pytest.skip("Counts statements of the local SQL store.")
                for artifact in artifacts:
                    zs.create_model_version_artifact_link(
                        ModelVersionArtifactRequest(
                            model_version=model_version.id,
                            artifact_version=artifact.id,
                        )
                    )
                filter_model = ModelVersionArtifactFilter(
                    model_version_id=model_version.id
                )
                counts.append(
                    _count_statements(
                        zs,
                        lambda: zs.list_model_version_artifact_links(
                            filter_model
                        ),
                    )
                )
        assert counts[0] == counts[1]


class TestModelVersionPipelineRunLinks:
    def test_link_create_pass(self):
        with ModelContext(True, create_prs=1) as (
            model_version,
            prs,
        ):
            zs = Client().zen_store
            zs.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version.id,
                    pipeline_run=prs[0].id,
                )
            )

    def test_link_create_duplicated(self):
        """Assert that creating a link with the same run returns the same link."""
        with ModelContext(True, create_prs=1) as (
            model_version,
            prs,
        ):
            zs = Client().zen_store
            link_1 = zs.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version.id,
                    pipeline_run=prs[0].id,
                )
            )
            link_2 = zs.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version.id,
                    pipeline_run=prs[0].id,
                )
            )
            assert link_1.id == link_2.id

    def test_linked_pipeline_run_fetching(self):
        """Test that model version pipeline run links can be fetched using
        the list_pipeline_runs method.
        """
        with ModelContext(True, create_prs=2) as (
            model_version,
            prs,
        ):
            zs = Client().zen_store
            zs.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version.id,
                    pipeline_run=prs[0].id,
                )
            )
            zs.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version.id,
                    pipeline_run=prs[1].id,
                )
            )

            assert (
                Client()
                .list_pipeline_runs(
                    linked_to_model_version_id=model_version.id
                )
                .total
                == 2
            )

    def test_link_delete_found(self):
        with ModelContext(True, create_prs=1) as (
            model_version,
            prs,
        ):
            zs = Client().zen_store
            link = zs.create_model_version_pipeline_run_link(
                ModelVersionPipelineRunRequest(
                    model_version=model_version.id,
                    pipeline_run=prs[0].id,
                )
            )
            zs.delete_model_version_pipeline_run_link(
                model_version.id,
                link.id,
            )
            mvls = zs.list_model_version_pipeline_run_links(
                model_version_pipeline_run_link_filter_model=ModelVersionPipelineRunFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0

    def test_link_delete_not_found(self):
        with ModelContext(True) as model_version:
            zs = Client().zen_store
            with pytest.raises(KeyError):
                zs.delete_model_version_pipeline_run_link(
                    model_version.id, "link"
                )

    def test_link_list_empty(self):
        with ModelContext(True) as model_version:
            zs = Client().zen_store
            mvls = zs.list_model_version_pipeline_run_links(
                model_version_pipeline_run_link_filter_model=ModelVersionPipelineRunFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0

    def test_link_list_populated(self):
        with ModelContext(True, create_prs=2) as (
            model_version,
            prs,
        ):
            zs = Client().zen_store
            mvls = zs.list_model_version_pipeline_run_links(
                model_version_pipeline_run_link_filter_model=ModelVersionPipelineRunFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 0
            for pr in prs:
                zs.create_model_version_pipeline_run_link(
                    ModelVersionPipelineRunRequest(
                        model_version=model_version.id,
                        pipeline_run=pr.id,
                    )
                )
            mvls = zs.list_model_version_pipeline_run_links(
                model_version_pipeline_run_link_filter_model=ModelVersionPipelineRunFilter(
                    model_version_id=model_version.id
                ),
            )
            assert len(mvls) == 2

            mv = zs.get_model_version(
                model_version_id=model_version.id,
            )

            assert len(mv.pipeline_run_ids) == 2

            assert isinstance(
                mv.pipeline_runs[prs[0].name],
                PipelineRunResponse,
            )
            assert isinstance(
                mv.pipeline_runs[prs[1].name],
                PipelineRunResponse,
            )

            assert mv.pipeline_runs[prs[0].name].id == prs[0].id
            assert mv.pipeline_runs[prs[1].name].id == prs[1].id

    def test_link_list_query_count_does_not_grow_with_links(self):
        """Listing links loads their pipeline runs with the links."""
        counts = []
        for count in (1, 4):
            with ModelContext(True, create_prs=count) as (model_version, prs):
                zs = Client().zen_store
                if not isinstance(zs, SqlZenStore):
                    pytest.skip("Counts statements of the local SQL store.")
                for pr in prs:
                    zs.create_model_version_pipeline_run_link(
                        ModelVersionPipelineRunRequest(
                            model_version=model_version.id,
                            pipeline_run=pr.id,
                        )
                    )
                filter_model = ModelVersionPipelineRunFilter(
                    model_version_id=model_version.id
                )
                counts.append(
                    _count_statements(
                        zs,
                        lambda: zs.list_model_version_pipeline_run_links(
                            filter_model
                        ),
                    )
                )
        assert counts[0] == counts[1]


class TestTag:
    def test_create_pass(self, clean_client: "Client"):
        """Tests that tag creation passes."""
        tag = clean_client.create_tag(name="foo")
        assert tag.name == "foo"
        assert tag.color is not None
        tag = clean_client.create_tag(name="bar", color="yellow")
        assert tag.name == "bar"
        assert tag.color == ColorVariants.YELLOW.name.lower()
        with pytest.raises(TypeError):
            clean_client.create_tag(color="yellow")

    def test_create_bad_input(self, clean_client: "Client"):
        """Tests that tag creation fails without a name."""
        with pytest.raises(TypeError):
            clean_client.create_tag(color="yellow")

    def test_create_fails_with_invalid_name(self, clean_client: "Client"):
        """Tests that tag creation fails with invalid name."""
        with pytest.raises(ValueError):
            clean_client.create_tag(name="I will fail\n")

    def test_create_duplicate(self, clean_client: "Client"):
        """Tests that tag creation fails on duplicate."""
        clean_client.create_tag(name="foo")
        with pytest.raises(EntityExistsError):
            clean_client.create_tag(name="foo", color="yellow")

    def test_get_tag_found(self, clean_client: "Client"):
        """Tests that tag get pass if found."""
        clean_client.create_tag(name="foo")
        tag = clean_client.get_tag("foo")
        assert tag.name == "foo"
        assert tag.color is not None

    def test_get_tag_not_found(self, clean_client: "Client"):
        """Tests that tag get fails if not found."""
        with pytest.raises(KeyError):
            clean_client.get_tag("foo")

    def test_list_tags(self, clean_client: "Client"):
        """Tests various list scenarios."""
        tags = clean_client.list_tags()
        assert len(tags) == 0
        clean_client.create_tag(name="foo", color="red")
        clean_client.create_tag(name="bar", color="green")

        tags = clean_client.list_tags()
        assert len(tags) == 2
        assert {t.name for t in tags} == {"foo", "bar"}
        assert {t.color for t in tags} == {"red", "green"}

        tags = clean_client.list_tags(name="foo")
        assert len(tags) == 1
        assert tags[0].name == "foo"
        assert tags[0].color == "red"

        tags = clean_client.list_tags(color="green")
        assert len(tags) == 1
        assert tags[0].name == "bar"
        assert tags[0].color == "green"

    def test_update_tag(self, clean_client: "Client"):
        """Tests various update scenarios."""
        clean_client.create_tag(name="foo", color="red")
        tag = clean_client.create_tag(name="bar", color="green")

        clean_client.update_tag("foo", name="foo2")
        assert clean_client.get_tag("foo2").color == "red"

        clean_client.update_tag(tag.id, color="yellow")
        assert clean_client.get_tag(tag.id).color == "yellow"
        assert clean_client.get_tag("bar").color == "yellow"


class TestTagResource:
    def test_create_tag_resource_pass(self, clean_client: "Client"):
        """Tests creating tag<>resource mapping pass."""
        tag = clean_client.create_tag(name="foo", color="red")
        model = clean_client.create_model(name="bar")
        mapping = clean_client.zen_store.create_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )
        assert isinstance(mapping.tag_id, UUID)
        assert isinstance(mapping.resource_id, UUID)

    def test_create_tag_resource_pass_on_duplicate(
        self, clean_client: "Client"
    ):
        """Tests creating tag<>resource mapping fails on duplicate."""
        tag = clean_client.create_tag(name="foo", color="red")
        model = clean_client.create_model(name="bar")
        mapping = clean_client.zen_store.create_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )

        # Creating a duplicate tag resource should not raise an error
        clean_client.zen_store.create_tag_resource(
            TagResourceRequest(
                tag_id=mapping.tag_id,
                resource_id=mapping.resource_id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )

    def test_batch_create_tag_resource_pass(self, clean_client: "Client"):
        """Tests batch creating tag<>resource mapping pass."""
        tag1 = clean_client.create_tag(name="foo1", color="red")
        tag2 = clean_client.create_tag(name="foo2", color="green")
        model1 = clean_client.create_model(name="bar1")
        model2 = clean_client.create_model(name="bar2")
        clean_client.zen_store.batch_create_tag_resource(
            [
                TagResourceRequest(
                    tag_id=tag1.id,
                    resource_id=model1.id,
                    resource_type=TaggableResourceTypes.MODEL,
                ),
                TagResourceRequest(
                    tag_id=tag2.id,
                    resource_id=model2.id,
                    resource_type=TaggableResourceTypes.MODEL,
                ),
            ]
        )

    def test_batch_create_tag_resource_resolves_resources_in_bulk(
        self, clean_client: "Client"
    ):
        """Tests batch tag resource creation resolves resources in bulk."""
        if clean_client.zen_store.type != StoreType.SQL:
            pytest.skip("Only SQL Zen Stores support tagging resources")

        tag1 = clean_client.create_tag(name="foo1", color="red")
        tag2 = clean_client.create_tag(name="foo2", color="green")
        model1 = clean_client.create_model(name="bar1")
        model2 = clean_client.create_model(name="bar2")

        with patch.object(
            clean_client.zen_store,
            "_get_schema_by_id",
            side_effect=AssertionError(
                "Batch tag resource creation should not resolve resources "
                "with individual get calls."
            ),
        ):
            clean_client.zen_store.batch_create_tag_resource(
                [
                    TagResourceRequest(
                        tag_id=tag1.id,
                        resource_id=model1.id,
                        resource_type=TaggableResourceTypes.MODEL,
                    ),
                    TagResourceRequest(
                        tag_id=tag2.id,
                        resource_id=model2.id,
                        resource_type=TaggableResourceTypes.MODEL,
                    ),
                ]
            )

    def test_delete_tag_resource_pass(self, clean_client: "Client"):
        """Tests deleting tag<>resource mapping pass."""
        if clean_client.zen_store.type != StoreType.SQL:
            pytest.skip("Only SQL Zen Stores support tagging resources")
        tag = clean_client.create_tag(name="foo", color="red")
        model = clean_client.create_model(name="bar")

        clean_client.zen_store.create_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )
        clean_client.zen_store.delete_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )

    def test_delete_tag_resource_pass_on_non_existing(
        self, clean_client: "Client"
    ):
        """Tests deleting tag<>resource mapping pass on non-existing resource."""
        tag = clean_client.create_tag(name="foo", color="red")
        model = clean_client.create_model(name="bar")

        clean_client.zen_store.delete_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )
        # Removing a non-existing tag resource should not raise an error
        clean_client.zen_store.delete_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )

    def test_batch_delete_tag_resource_pass(self, clean_client: "Client"):
        """Tests batch deleting tag<>resource mapping pass."""
        tag1 = clean_client.create_tag(name="foo1", color="red")
        tag2 = clean_client.create_tag(name="foo2", color="green")
        model1 = clean_client.create_model(name="bar1")
        model2 = clean_client.create_model(name="bar2")
        clean_client.zen_store.batch_create_tag_resource(
            [
                TagResourceRequest(
                    tag_id=tag1.id,
                    resource_id=model1.id,
                    resource_type=TaggableResourceTypes.MODEL,
                ),
                TagResourceRequest(
                    tag_id=tag2.id,
                    resource_id=model2.id,
                    resource_type=TaggableResourceTypes.MODEL,
                ),
            ]
        )
        clean_client.zen_store.batch_delete_tag_resource(
            [
                TagResourceRequest(
                    tag_id=tag1.id,
                    resource_id=model1.id,
                    resource_type=TaggableResourceTypes.MODEL,
                ),
                TagResourceRequest(
                    tag_id=tag2.id,
                    resource_id=model2.id,
                    resource_type=TaggableResourceTypes.MODEL,
                ),
            ]
        )

    def test_delete_tag_resource_mismatch(self, clean_client: "Client"):
        """Tests deleting tag<>resource mapping pass."""

        class MockTaggableResourceTypes(StrEnum):
            APPLE = "apple"

        tag = clean_client.create_tag(name="foo", color="red")
        model = clean_client.create_model(name="bar")
        clean_client.zen_store.create_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )
        with pytest.raises(ValueError):
            clean_client.zen_store.delete_tag_resource(
                TagResourceRequest(
                    tag_id=tag.id,
                    resource_id=model.id,
                    resource_type=MockTaggableResourceTypes.APPLE,
                )
            )

    def test_cascade_deletion(self, clean_client: "Client"):
        """Test that link is deleted on tag deletion."""
        tag = clean_client.create_tag(
            name="test_cascade_deletion", color="red"
        )
        model = clean_client.create_model(name="bar")

        clean_client.zen_store.create_tag_resource(
            TagResourceRequest(
                tag_id=tag.id,
                resource_id=model.id,
                resource_type=TaggableResourceTypes.MODEL,
            )
        )

        clean_client.delete_tag(tag.id)
        updated_model = clean_client.get_model(model.id)
        assert tag.name not in [t.names for t in updated_model.tags]


class TestRunMetadata:
    @pytest.mark.parametrize(
        argnames="type_",
        argvalues=MetadataResourceTypes,
        ids=MetadataResourceTypes.values(),
    )
    def test_metadata_full_cycle_with_cascade_deletion(
        self,
        type_: MetadataResourceTypes,
    ):
        client = Client()

        sc = client.zen_store.create_stack_component(
            ComponentRequest(
                name=sample_name("foo"),
                type=StackComponentType.ORCHESTRATOR,
                flavor="local",
                configuration={},
            )
        )

        pipeline_model = client.zen_store.create_pipeline(
            PipelineRequest(
                name=sample_name("pipeline"),
                project=client.active_project.id,
            )
        )

        if type_ == MetadataResourceTypes.ARTIFACT_VERSION:
            artifact = client.zen_store.create_artifact(
                ArtifactRequest(
                    name=sample_name("foo"),
                    has_custom_name=True,
                    project=client.active_project.id,
                )
            )
            resource = client.zen_store.create_artifact_version(
                ArtifactVersionRequest(
                    artifact_id=artifact.id,
                    project=client.active_project.id,
                    version="1",
                    type=ArtifactType.DATA,
                    uri=sample_name("foo"),
                    materializer=Source(
                        module="acme.foo", type=SourceType.INTERNAL
                    ),
                    data_type=Source(
                        module="acme.foo", type=SourceType.INTERNAL
                    ),
                    save_type=ArtifactSaveType.STEP_OUTPUT,
                )
            )
        elif type_ == MetadataResourceTypes.MODEL_VERSION:
            from zenml import Model

            model_name = sample_name("foo")
            resource = Model(name=model_name)._get_or_create_model_version()

        elif (
            type_ == MetadataResourceTypes.PIPELINE_RUN
            or type_ == MetadataResourceTypes.STEP_RUN
        ):
            step_name = sample_name("foo")
            snapshot = client.zen_store.create_snapshot(
                PipelineSnapshotRequest(
                    project=client.active_project.id,
                    run_name_template=sample_name("foo"),
                    pipeline_configuration=PipelineConfiguration(
                        name=sample_name("foo")
                    ),
                    stack=client.active_stack.id,
                    pipeline=pipeline_model.id,
                    client_version="0.1.0",
                    server_version="0.1.0",
                    step_configurations={
                        step_name: Step(
                            spec=StepSpec(
                                source=Source(
                                    module="acme.foo",
                                    type=SourceType.INTERNAL,
                                ),
                                upstream_steps=[],
                            ),
                            config=StepConfiguration(name=step_name),
                        )
                    },
                    is_dynamic=False,
                )
            )
            pr, _ = client.zen_store.get_or_create_run(
                PipelineRunRequest(
                    project=client.active_project.id,
                    id=uuid4(),
                    name=sample_name("foo"),
                    snapshot=snapshot.id,
                    status=ExecutionStatus.RUNNING,
                )
            )
            sr = client.zen_store.create_run_step(
                StepRunRequest(
                    project=client.active_project.id,
                    name=step_name,
                    status=ExecutionStatus.RUNNING,
                    pipeline_run_id=pr.id,
                    start_time=datetime.now(),
                )
            )
            resource = (
                pr if type_ == MetadataResourceTypes.PIPELINE_RUN else sr
            )

        elif type_ == MetadataResourceTypes.SCHEDULE:
            step_name = sample_name("foo")
            resource = client.zen_store.create_schedule(
                ScheduleRequest(
                    name="foo",
                    cron_expression="*/5 * * * *",
                    project=client.active_project.id,
                    orchestrator_id=client.active_stack.orchestrator.id,
                    active=False,
                    pipeline_id=pipeline_model.id,
                )
            )
            snapshot = client.zen_store.create_snapshot(
                PipelineSnapshotRequest(
                    project=client.active_project.id,
                    run_name_template=sample_name("foo"),
                    pipeline_configuration=PipelineConfiguration(
                        name=sample_name("foo")
                    ),
                    pipeline=pipeline_model.id,
                    stack=client.active_stack.id,
                    client_version="0.1.0",
                    server_version="0.1.0",
                    step_configurations={
                        step_name: Step(
                            spec=StepSpec(
                                source=Source(
                                    module="acme.foo",
                                    type=SourceType.INTERNAL,
                                ),
                                upstream_steps=[],
                            ),
                            config=StepConfiguration(name=step_name),
                        )
                    },
                    schedule=resource.id,
                    is_dynamic=False,
                )
            )
        elif type_ == MetadataResourceTypes.WAIT_CONDITION:
            snapshot = client.zen_store.create_snapshot(
                PipelineSnapshotRequest(
                    project=client.active_project.id,
                    run_name_template=sample_name("foo"),
                    pipeline_configuration=PipelineConfiguration(
                        name=sample_name("foo")
                    ),
                    stack=client.active_stack.id,
                    pipeline=pipeline_model.id,
                    client_version="0.1.0",
                    server_version="0.1.0",
                    step_configurations={},
                    is_dynamic=True,
                )
            )
            pr, _ = client.zen_store.get_or_create_run(
                PipelineRunRequest(
                    project=client.active_project.id,
                    id=uuid4(),
                    name=sample_name("foo"),
                    snapshot=snapshot.id,
                    status=ExecutionStatus.RUNNING,
                )
            )
            resource = client.zen_store.create_run_wait_condition(
                RunWaitConditionRequest(
                    project=client.active_project.id,
                    run=pr.id,
                    name=sample_name("wait-condition"),
                    type=RunWaitConditionType.EXTERNAL_INPUT,
                )
            )
        else:
            raise ValueError("Unknown/untested MetadataResourceType.")

        client.zen_store.create_run_metadata(
            RunMetadataRequest(
                project=client.active_project.id,
                resources=[RunMetadataResource(id=resource.id, type=type_)],
                values={"foo": "bar"},
                types={"foo": MetadataTypeEnum.STRING},
                stack_component_id=sc.id
                if type_ == MetadataResourceTypes.PIPELINE_RUN
                or type_ == MetadataResourceTypes.STEP_RUN
                else None,
            )
        )
        if type_ == MetadataResourceTypes.PIPELINE_RUN:
            rm = client.zen_store.get_run(resource.id, True).run_metadata
            assert rm["foo"] == "bar"

        elif type_ == MetadataResourceTypes.STEP_RUN:
            rm = client.zen_store.get_run_step(resource.id, True).run_metadata
            assert rm["foo"] == "bar"

        elif type_ == MetadataResourceTypes.SCHEDULE:
            rm = client.zen_store.get_schedule(resource.id, True).run_metadata
            assert rm["foo"] == "bar"

        if type_ == MetadataResourceTypes.ARTIFACT_VERSION:
            client.zen_store.delete_artifact_version(resource.id)
            client.zen_store.delete_artifact(artifact.id)
        elif type_ == MetadataResourceTypes.MODEL_VERSION:
            client.zen_store.delete_model(resource.model.id)
        elif (
            type_ == MetadataResourceTypes.PIPELINE_RUN
            or type_ == MetadataResourceTypes.STEP_RUN
        ):
            client.zen_store.delete_run(pr.id)
            client.zen_store.delete_snapshot(snapshot.id)
        elif type_ == MetadataResourceTypes.SCHEDULE:
            client.zen_store.delete_snapshot(snapshot.id)
            client.zen_store.delete_schedule(resource.id)

        client.zen_store.delete_pipeline(pipeline_model.id)
        client.zen_store.delete_stack_component(sc.id)


@pytest.mark.parametrize(
    "step_status, expected_run_status",
    [
        (ExecutionStatus.RUNNING, ExecutionStatus.RUNNING),
        (ExecutionStatus.COMPLETED, ExecutionStatus.COMPLETED),
        (ExecutionStatus.CACHED, ExecutionStatus.COMPLETED),
        (ExecutionStatus.FAILED, ExecutionStatus.FAILED),
    ],
)
def test_updating_the_pipeline_run_status(
    step_status, expected_run_status, clean_client
):
    """Tests updating the status of a pipeline run."""
    project_id = clean_client.active_project.id
    pipeline_model = clean_client.zen_store.create_pipeline(
        PipelineRequest(
            name=sample_name("pipeline"),
            project=project_id,
        )
    )
    step_name = sample_name("step")
    snapshot = clean_client.zen_store.create_snapshot(
        PipelineSnapshotRequest(
            project=project_id,
            run_name_template=sample_name("run"),
            pipeline_configuration=PipelineConfiguration(
                name=sample_name("pipeline-config")
            ),
            pipeline=pipeline_model.id,
            stack=clean_client.active_stack.id,
            client_version="0.1.0",
            server_version="0.1.0",
            step_configurations={
                step_name: Step(
                    spec=StepSpec(
                        source=Source(
                            module="some.step", type=SourceType.INTERNAL
                        ),
                        upstream_steps=[],
                    ),
                    config=StepConfiguration(name=step_name),
                )
            },
            is_dynamic=False,
        )
    )

    pipeline_run, _ = clean_client.zen_store.get_or_create_run(
        PipelineRunRequest(
            project=project_id,
            id=uuid4(),
            name=sample_name("run"),
            snapshot=snapshot.id,
            status=ExecutionStatus.RUNNING,
        )
    )
    step_run = clean_client.zen_store.create_run_step(
        StepRunRequest(
            project=project_id,
            name=step_name,
            status=ExecutionStatus.RUNNING,
            pipeline_run_id=pipeline_run.id,
            start_time=datetime.now(),
        )
    )

    clean_client.zen_store.update_run_step(
        step_run_id=step_run.id,
        step_run_update=StepRunUpdate(status=step_status),
    )
    run_status = clean_client.get_pipeline_run(pipeline_run.id).status
    assert run_status == expected_run_status


def _create_running_static_run(
    client: Client, num_steps: int
) -> Tuple[PipelineRunResponse, List[StepRunResponse]]:
    """Creates a running static run with running steps.

    Args:
        client: The client to use.
        num_steps: The number of steps in the pipeline.

    Returns:
        The pipeline run and its step runs.
    """
    project_id = client.active_project.id
    pipeline_model = client.zen_store.create_pipeline(
        PipelineRequest(name=sample_name("pipeline"), project=project_id)
    )
    step_names = [sample_name("step") for _ in range(num_steps)]
    snapshot = client.zen_store.create_snapshot(
        PipelineSnapshotRequest(
            project=project_id,
            run_name_template=sample_name("run"),
            pipeline_configuration=PipelineConfiguration(
                name=sample_name("pipeline-config"),
            ),
            pipeline=pipeline_model.id,
            stack=client.active_stack.id,
            client_version="0.1.0",
            server_version="0.1.0",
            step_configurations={
                step_name: Step(
                    spec=StepSpec(
                        source=Source(
                            module="some.step", type=SourceType.INTERNAL
                        ),
                        upstream_steps=[],
                    ),
                    config=StepConfiguration(name=step_name),
                )
                for step_name in step_names
            },
            is_dynamic=False,
        )
    )

    pipeline_run, _ = client.zen_store.get_or_create_run(
        PipelineRunRequest(
            project=project_id,
            id=uuid4(),
            name=sample_name("run"),
            snapshot=snapshot.id,
            status=ExecutionStatus.RUNNING,
        )
    )
    step_runs = [
        client.zen_store.create_run_step(
            StepRunRequest(
                project=project_id,
                name=step_name,
                status=ExecutionStatus.RUNNING,
                pipeline_run_id=pipeline_run.id,
                start_time=datetime.now(),
            )
        )
        for step_name in step_names
    ]
    return pipeline_run, step_runs


@pytest.mark.parametrize(
    "step_statuses",
    [
        # Re-deriving the run status from these steps yields `completed`.
        [ExecutionStatus.CANCELLED],
        # Re-deriving the run status from these steps yields `failed`.
        [ExecutionStatus.COMPLETED, ExecutionStatus.FAILED],
    ],
    ids=["cancelled", "completed-and-failed"],
)
def test_updating_step_of_stopped_run_keeps_its_status(
    step_statuses, clean_client
):
    """Tests updating cache metadata of a step in a stopped pipeline run."""
    pipeline_run, step_runs = _create_running_static_run(
        clean_client, num_steps=len(step_statuses)
    )

    clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(status=ExecutionStatus.STOPPING),
    )
    for step_run, step_status in zip(step_runs, step_statuses):
        clean_client.zen_store.update_run_step(
            step_run_id=step_run.id,
            step_run_update=StepRunUpdate(status=step_status),
        )
    assert (
        clean_client.get_pipeline_run(pipeline_run.id).status
        == ExecutionStatus.STOPPED
    )

    cache_expires_at = datetime.now() - timedelta(days=1)
    updated_step_run = clean_client.update_step_run(
        step_run_id=step_runs[0].id,
        cache_expires_at=cache_expires_at,
    )

    assert updated_step_run.cache_expires_at == cache_expires_at
    assert (
        clean_client.get_pipeline_run(pipeline_run.id).status
        == ExecutionStatus.STOPPED
    )


def test_updating_step_cache_expiration_leaves_run_untouched(clean_client):
    """Tests that a step update which can't affect the run skips updating it."""
    pipeline_run, (step_run,) = _create_running_static_run(
        clean_client, num_steps=1
    )
    run_before_update = clean_client.get_pipeline_run(pipeline_run.id)

    clean_client.update_step_run(
        step_run_id=step_run.id,
        cache_expires_at=datetime.now() + timedelta(days=1),
    )

    run = clean_client.get_pipeline_run(pipeline_run.id)
    assert run.updated == run_before_update.updated


def test_running_status_does_not_undo_stop_of_static_run(clean_client):
    """Tests that a refresh reporting running keeps a static run stopping."""
    pipeline_run, step_runs = _create_running_static_run(
        clean_client, num_steps=2
    )
    clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(
            status=ExecutionStatus.STOPPING,
            status_reason="Manual stop requested.",
        ),
    )

    run = clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(status=ExecutionStatus.RUNNING),
    )
    assert run.status == ExecutionStatus.STOPPING
    assert run.get_body().status_reason == "Manual stop requested."

    for step_run in step_runs:
        clean_client.zen_store.update_run_step(
            step_run_id=step_run.id,
            step_run_update=StepRunUpdate(status=ExecutionStatus.STOPPED),
        )
    assert (
        clean_client.get_pipeline_run(pipeline_run.id).status
        == ExecutionStatus.STOPPED
    )


def test_running_status_does_not_undo_stop_of_dynamic_run(clean_client):
    """Tests that a refresh reporting running keeps a dynamic run stopping."""
    pipeline_run = _create_dynamic_pipeline_run(clean_client)
    clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(status=ExecutionStatus.STOPPING),
    )

    run = clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(status=ExecutionStatus.RUNNING),
    )
    assert run.status == ExecutionStatus.STOPPING

    run = clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(status=ExecutionStatus.STOPPED),
    )
    assert run.status == ExecutionStatus.STOPPED


def test_stopped_status_stops_static_run_with_running_steps(clean_client):
    """Tests that a refresh reporting stopped stops a static run.

    The steps of a run whose job is gone might never report a final status,
    so they must not keep the run running or stopping.
    """
    pipeline_run, step_runs = _create_running_static_run(
        clean_client, num_steps=2
    )
    clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(
            status=ExecutionStatus.STOPPING,
            status_reason="Manual stop requested.",
        ),
    )

    run = clean_client.zen_store.update_run(
        run_id=pipeline_run.id,
        run_update=PipelineRunUpdate(status=ExecutionStatus.STOPPED),
    )
    assert run.status == ExecutionStatus.STOPPED
    assert run.get_body().status_reason == "Manual stop requested."
    assert not run.in_progress
    assert run.end_time is not None

    clean_client.zen_store.update_run_step(
        step_run_id=step_runs[0].id,
        step_run_update=StepRunUpdate(status=ExecutionStatus.STOPPED),
    )
    assert (
        clean_client.get_pipeline_run(pipeline_run.id).status
        == ExecutionStatus.STOPPED
    )


@step
def produce_artifact() -> int:
    """Produces an artifact and tags it."""
    add_tags(tags=["tag2"], infer_artifact=True)
    return 42


@pipeline(tags=["tag3", Tag(name="tag4", cascade=True)])
def tag_filter_test_pipeline():
    """Pipeline that produces an artifact and tags it."""
    _ = produce_artifact()


def test_tag_filter_with_resource_type(clean_client: "Client"):
    """Tests that tags can be filtered by resource type."""
    # Create some tags to use
    _ = clean_client.create_tag(name="tag1", color="red")

    # Run the pipeline
    tag_filter_test_pipeline()

    # Test filtering tags by pipeline run resource type
    tags = clean_client.list_tags(
        resource_type=TaggableResourceTypes.PIPELINE_RUN
    )
    assert len(tags) == 2
    assert {t.name for t in tags} == {"tag3", "tag4"}

    # Test filtering tags by artifact version resource type
    tags = clean_client.list_tags(
        resource_type=TaggableResourceTypes.ARTIFACT_VERSION
    )
    assert len(tags) == 2
    assert {t.name for t in tags} == {"tag2", "tag4"}

    # Test default behavior (no resource type filter)
    tags = clean_client.list_tags()
    assert len(tags) == 4
    assert {t.name for t in tags} == {"tag1", "tag2", "tag3", "tag4"}

    # Test combining resource type filter with name filter
    tags = clean_client.list_tags(
        resource_type=TaggableResourceTypes.ARTIFACT_VERSION, name="tag2"
    )
    assert len(tags) == 1
    assert tags[0].name == "tag2"

    # Test filtering for a resource type that doesn't have tags
    tags = clean_client.list_tags(resource_type=TaggableResourceTypes.MODEL)
    assert len(tags) == 0


class TestCuratedVisualizations:
    """Test curated visualizations."""

    def test_curated_visualizations_across_resources(self):
        """Test creating, listing, updating, and deleting curated visualizations.

        Each curated visualization is linked to exactly one resource. This test
        creates separate visualizations for each supported resource type:

        - **Deployments** (VisualizationResourceTypes.DEPLOYMENT)
        - **Models** (VisualizationResourceTypes.MODEL)
        - **Pipelines** (VisualizationResourceTypes.PIPELINE)
        - **Pipeline Runs** (VisualizationResourceTypes.PIPELINE_RUN)
        - **Pipeline Snapshots** (VisualizationResourceTypes.PIPELINE_SNAPSHOT)
        - **Projects** (VisualizationResourceTypes.PROJECT)
        """
        client = Client()
        project_id = client.active_project.id

        resource_configs = [
            {
                "resource_type": VisualizationResourceTypes.PIPELINE,
                "resource_id": None,
            },
            {
                "resource_type": VisualizationResourceTypes.MODEL,
                "resource_id": None,
            },
            {
                "resource_type": VisualizationResourceTypes.PIPELINE_RUN,
                "resource_id": None,
            },
            {
                "resource_type": VisualizationResourceTypes.PIPELINE_SNAPSHOT,
                "resource_id": None,
            },
            {
                "resource_type": VisualizationResourceTypes.DEPLOYMENT,
                "resource_id": None,
            },
            {
                "resource_type": VisualizationResourceTypes.PROJECT,
                "resource_id": None,
            },
        ]

        def create_artifact_version():
            artifact = client.zen_store.create_artifact(
                ArtifactRequest(
                    name=sample_name("artifact"),
                    project=project_id,
                    has_custom_name=True,
                )
            )
            artifact_version = client.zen_store.create_artifact_version(
                ArtifactVersionRequest(
                    artifact_id=artifact.id,
                    project=project_id,
                    version="1",
                    type=ArtifactType.DATA,
                    uri=sample_name("artifact_uri"),
                    materializer=Source(
                        module="acme.foo", type=SourceType.INTERNAL
                    ),
                    data_type=Source(
                        module="acme.foo", type=SourceType.INTERNAL
                    ),
                    save_type=ArtifactSaveType.STEP_OUTPUT,
                    visualizations=[
                        ArtifactVisualizationRequest(
                            type=VisualizationType.HTML,
                            uri=f"s3://visualizations/{config['resource_type'].value}_{index}.html",
                        )
                        for index, config in enumerate(resource_configs)
                    ],
                )
            )

            return artifact, artifact_version

        artifact, artifact_version = create_artifact_version()

        pipeline_model = client.zen_store.create_pipeline(
            PipelineRequest(
                name=sample_name("pipeline"),
                project=project_id,
            )
        )

        step_name = sample_name("step")
        snapshot = client.zen_store.create_snapshot(
            PipelineSnapshotRequest(
                project=project_id,
                run_name_template=sample_name("run"),
                pipeline_configuration=PipelineConfiguration(
                    name=sample_name("pipeline-config")
                ),
                pipeline=pipeline_model.id,
                stack=client.active_stack.id,
                client_version="0.1.0",
                server_version="0.1.0",
                step_configurations={
                    step_name: Step(
                        spec=StepSpec(
                            source=Source(
                                module="acme.step", type=SourceType.INTERNAL
                            ),
                            upstream_steps=[],
                        ),
                        config=StepConfiguration(name=step_name),
                    )
                },
                is_dynamic=False,
            )
        )

        pipeline_run, _ = client.zen_store.get_or_create_run(
            PipelineRunRequest(
                project=project_id,
                id=uuid4(),
                name=sample_name("run"),
                snapshot=snapshot.id,
                status=ExecutionStatus.RUNNING,
            )
        )
        model = client.zen_store.create_model(
            ModelRequest(
                project=project_id,
                name=sample_name("model"),
            )
        )

        deployer = client.zen_store.create_stack_component(
            ComponentRequest(
                name=sample_name("foo"),
                type=StackComponentType.DEPLOYER,
                flavor="docker",
                configuration={},
            )
        )

        # Create a deployment
        deployment = client.zen_store.create_deployment(
            DeploymentRequest(
                project=project_id,
                name=sample_name("deployment"),
                snapshot_id=snapshot.id,
                deployer_id=deployer.id,
            )
        )

        def create_visualizations(artifact_version):
            visualizations = {}
            artifact_visualizations = artifact_version.visualizations or []
            for artifact_viz, config in zip(
                artifact_visualizations, resource_configs
            ):
                resource_type = config["resource_type"]
                resource_id = config["resource_id"]
                viz = client.zen_store.create_curated_visualization(
                    CuratedVisualizationRequest(
                        project=project_id,
                        artifact_visualization_id=artifact_viz.id,
                        resource_id=resource_id,
                        resource_type=resource_type,
                        display_name=f"{resource_type.value} visualization",
                    )
                )
                hydrated = client.zen_store.get_curated_visualization(
                    visualization_id=viz.id,
                    hydrate=True,
                )
                assert hydrated.resource_id == resource_id
                assert hydrated.resource_type == resource_type
                assert (
                    hydrated.layout_size == CuratedVisualizationSize.FULL_WIDTH
                )
                visualizations[resource_type] = viz
            return visualizations

        try:
            resource_configs[0]["resource_id"] = pipeline_model.id
            resource_configs[1]["resource_id"] = model.id
            resource_configs[2]["resource_id"] = pipeline_run.id
            resource_configs[3]["resource_id"] = snapshot.id
            resource_configs[4]["resource_id"] = deployment.id
            resource_configs[5]["resource_id"] = project_id

            visualizations = create_visualizations(artifact_version)

            loaded = client.zen_store.get_curated_visualization(
                visualizations[VisualizationResourceTypes.PIPELINE].id,
                hydrate=True,
            )
            assert (
                loaded.display_name
                == f"{VisualizationResourceTypes.PIPELINE.value} visualization"
            )
            assert loaded.layout_size == CuratedVisualizationSize.FULL_WIDTH
            assert loaded.resource_id == pipeline_model.id
            assert loaded.resource_type == VisualizationResourceTypes.PIPELINE

            # Test duplicate creation - same artifact visualization + resource should fail
            with pytest.raises(EntityExistsError):
                client.zen_store.create_curated_visualization(
                    CuratedVisualizationRequest(
                        project=project_id,
                        artifact_visualization_id=loaded.artifact_visualization_id,
                        resource_id=pipeline_model.id,
                        resource_type=VisualizationResourceTypes.PIPELINE,
                    )
                )

            # Test update
            updated = client.zen_store.update_curated_visualization(
                visualization_id=visualizations[
                    VisualizationResourceTypes.MODEL
                ].id,
                visualization_update=CuratedVisualizationUpdate(
                    display_name="Updated",
                    display_order=5,
                    layout_size=CuratedVisualizationSize.HALF_WIDTH,
                ),
            )
            assert updated.display_name == "Updated"
            assert updated.display_order == 5
            assert updated.layout_size == CuratedVisualizationSize.HALF_WIDTH

            # Delete all visualizations
            for viz in visualizations.values():
                client.zen_store.delete_curated_visualization(viz.id)

            for viz in visualizations.values():
                with pytest.raises(KeyError):
                    client.zen_store.get_curated_visualization(viz.id)

            visualizations = create_visualizations(artifact_version)

            # Clean up artifact
            client.zen_store.delete_artifact(artifact.id)

            # Check that all visualizations have been auto-deleted
            for viz in visualizations.values():
                with pytest.raises(KeyError):
                    client.zen_store.get_curated_visualization(viz.id)

            artifact, artifact_version = create_artifact_version()
            visualizations = create_visualizations(artifact_version)

            # Clean up deployment
            client.zen_store.delete_deployment(deployment.id)

            with pytest.raises(KeyError):
                client.zen_store.get_curated_visualization(
                    visualizations[VisualizationResourceTypes.DEPLOYMENT].id
                )

            # Clean up pipeline run
            client.zen_store.delete_run(pipeline_run.id)
            with pytest.raises(KeyError):
                client.zen_store.get_curated_visualization(
                    visualizations[VisualizationResourceTypes.PIPELINE_RUN].id
                )

            # Clean up model
            client.zen_store.delete_model(model.id)
            with pytest.raises(KeyError):
                client.zen_store.get_curated_visualization(
                    visualizations[VisualizationResourceTypes.MODEL].id
                )

            # Clean up snapshot
            client.zen_store.delete_snapshot(snapshot.id)
            with pytest.raises(KeyError):
                client.zen_store.get_curated_visualization(
                    visualizations[
                        VisualizationResourceTypes.PIPELINE_SNAPSHOT
                    ].id
                )

            # Clean up pipeline
            client.zen_store.delete_pipeline(pipeline_model.id)
            with pytest.raises(KeyError):
                client.zen_store.get_curated_visualization(
                    visualizations[VisualizationResourceTypes.PIPELINE].id
                )

        finally:
            # Clean up deployment
            try:
                client.zen_store.delete_deployment(deployment.id)
            except KeyError:
                pass

            # Clean up pipeline run
            try:
                client.zen_store.delete_run(pipeline_run.id)
            except KeyError:
                pass

            # Clean up model
            try:
                client.zen_store.delete_model(model.id)
            except KeyError:
                pass

            # Clean up snapshot
            try:
                client.zen_store.delete_snapshot(snapshot.id)
            except KeyError:
                pass

            # Clean up pipeline
            try:
                client.zen_store.delete_pipeline(pipeline_model.id)
            except KeyError:
                pass

            # Clean up deployer
            try:
                client.zen_store.delete_stack_component(deployer.id)
            except KeyError:
                pass

            # Clean up artifact
            try:
                client.zen_store.delete_artifact(artifact.id)
            except KeyError:
                pass

    def test_curated_visualizations_project_only(self):
        """Test project-level curated visualizations with single resource."""

        client = Client()
        project = client.active_project

        artifact = client.zen_store.create_artifact(
            ArtifactRequest(
                name=sample_name("artifact"),
                project=project.id,
                has_custom_name=True,
            )
        )
        artifact_version = client.zen_store.create_artifact_version(
            ArtifactVersionRequest(
                artifact_id=artifact.id,
                project=project.id,
                version="1",
                type=ArtifactType.DATA,
                uri=sample_name("artifact_uri"),
                materializer=Source(
                    module="acme.foo", type=SourceType.INTERNAL
                ),
                data_type=Source(module="acme.foo", type=SourceType.INTERNAL),
                save_type=ArtifactSaveType.STEP_OUTPUT,
                visualizations=[
                    ArtifactVisualizationRequest(
                        type=VisualizationType.HTML,
                        uri="s3://visualizations/project.html",
                    )
                ],
            )
        )

        artifact_visualization = (artifact_version.visualizations or [])[0]

        visualization = client.create_curated_visualization(
            artifact_visualization_id=artifact_visualization.id,
            resource_id=project.id,
            resource_type=VisualizationResourceTypes.PROJECT,
            project_id=project.id,
            display_name="Project visualization",
        )

        hydrated_visualization = client.zen_store.get_curated_visualization(
            visualization.id, hydrate=True
        )
        assert hydrated_visualization.resource_id == project.id
        assert (
            hydrated_visualization.resource_type
            == VisualizationResourceTypes.PROJECT
        )
        assert hydrated_visualization.display_name == "Project visualization"

        client.delete_curated_visualization(visualization.id)
        with pytest.raises(KeyError):
            client.zen_store.get_curated_visualization(visualization.id)

        client.delete_artifact_version(artifact_version.id)
        client.delete_artifact(artifact.id)
