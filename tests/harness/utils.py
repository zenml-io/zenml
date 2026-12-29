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

"""Pytest test harness utilities.

This module contains utility functions that connect the pytest tests to the
ZenML test framework. Most of these functions can be used to create fixtures
that are used in the tests.
"""

import logging
import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Generator, List, Optional, Tuple

import pytest

from tests.harness.environment import TestEnvironment
from tests.harness.harness import TestHarness
from zenml.client import Client
from zenml.config.global_config import GlobalConfiguration
from zenml.constants import (
    DEFAULT_PROJECT_NAME,
    ENV_ZENML_CONFIG_PATH,
    ENV_ZENML_DEBUG,
    ENV_ZENML_DISABLE_DATABASE_MIGRATION,
    ENV_ZENML_STORE_PREFIX,
)
from zenml.login.credentials_store import CredentialsStore
from zenml.stack.stack import Stack
from zenml.zen_stores.sql_zen_store import (
    SQLDatabaseDriver,
    SqlZenStore,
    SqlZenStoreConfiguration,
)

_SQLITE_TEMPLATE_DB: Optional[Path] = None


def get_sqlite_template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a session-cached, normally initialized SQLite database file.

    Builds one SQLite database via standard ``SqlZenStore`` startup (schema
    creation, Alembic revision stamping, and default registrations) once per
    pytest process so isolated tests can clone it in milliseconds via file copy
    instead of repeating initialization on every test.

    Args:
        tmp_path_factory: A pytest fixture that provides a temporary directory.

    Returns:
        Path to the immutable template SQLite database file.
    """
    global _SQLITE_TEMPLATE_DB
    if _SQLITE_TEMPLATE_DB is not None and _SQLITE_TEMPLATE_DB.exists():
        return _SQLITE_TEMPLATE_DB

    template_dir = tmp_path_factory.mktemp("pytest-sqlite-template")
    db_path = template_dir / "zenml.db"

    orig_config_path = os.getenv(ENV_ZENML_CONFIG_PATH)
    orig_disable_migration = os.getenv(ENV_ZENML_DISABLE_DATABASE_MIGRATION)
    try:
        os.environ[ENV_ZENML_CONFIG_PATH] = str(template_dir)
        os.environ.pop(ENV_ZENML_DISABLE_DATABASE_MIGRATION, None)
        config = SqlZenStoreConfiguration(url=f"sqlite:///{db_path}")
        store = SqlZenStore(config=config, skip_default_registrations=False)
        try:
            _ = store.get_store_info()
        finally:
            store.engine.dispose()
    finally:
        if orig_config_path is not None:
            os.environ[ENV_ZENML_CONFIG_PATH] = orig_config_path
        else:
            os.environ.pop(ENV_ZENML_CONFIG_PATH, None)
        if orig_disable_migration is not None:
            os.environ[ENV_ZENML_DISABLE_DATABASE_MIGRATION] = (
                orig_disable_migration
            )
        else:
            os.environ.pop(ENV_ZENML_DISABLE_DATABASE_MIGRATION, None)

    _SQLITE_TEMPLATE_DB = db_path
    return db_path


def cleanup_folder(path: str) -> None:
    """Deletes a folder and all its contents in a way that works on Windows.

    Args:
        path: The path to the folder to delete.
    """
    if sys.platform == "win32":
        try:
            shutil.rmtree(path)
        except PermissionError:
            # Windows does not have the concept of unlinking a file and deleting
            #  once all processes that are accessing the resource are done
            #  instead windows tries to delete immediately and fails with a
            #  PermissionError: [WinError 32] The process cannot access the
            #  file because it is being used by another process
            logging.debug(
                "Skipping deletion of temp dir at teardown, due to "
                "Windows Permission error"
            )
    else:
        shutil.rmtree(path)


@contextmanager
def environment_session(
    environment_name: Optional[str] = None,
    deployment_name: Optional[str] = None,
    requirements_names: List[str] = [],
    no_provision: bool = False,
    no_teardown: bool = False,
    no_deprovision: bool = False,
) -> Generator[Tuple[TestEnvironment, Client], None, None]:
    """Context manager to provision and use a test environment.

    Use this context manager to provision and use a test environment and
    optionally deprovision and tear it down on exit.

    Args:
        environment_name: The name of the environment to use. If one is not
            provided, an ad-hoc environment will be used.
        deployment_name: Name of the deployment to use. Ignored if an
            environment name is specified.
        requirements_names: List of global test requirements names to use.
            Ignored if an environment name is specified.
        no_provision: Whether to skip environment provisioning (assumes
            environment is already running).
        no_teardown: Whether to skip environment teardown on exit. If the
            environment is already running on entry, it will not be torn down.
        no_deprovision: Whether to skip environment deprovisioning on exit.
            If the environment is already provisioned on entry, it will not be
            deprovisioned on exit.

    Yields:
        The active environment and a client connected with it.
    """
    # set env variables
    os.environ[ENV_ZENML_DEBUG] = "true"
    os.environ["ZENML_ANALYTICS_OPT_IN"] = "false"

    # original working directory
    orig_cwd = os.getcwd()

    harness = TestHarness()

    environment = harness.set_environment(
        environment_name=environment_name,
        deployment_name=deployment_name,
        requirements_names=requirements_names,
    )

    if no_provision:
        logging.info("Skipping environment provisioning")
        session = environment.deployment.connect()
    else:
        # Provision the environment (bring up the deployment, if local, and
        # register the stacks according to the environment's configuration)
        session = environment.setup(
            teardown=not no_teardown,
            deprovision=not no_deprovision,
        )

    with session as client:
        # A client with a new configuration only picks a project by itself
        # when the server has exactly one. In CI several test lanes share one
        # server, each with a configuration of its own, and the other lanes
        # create projects (see `clean_project_session`), so whether that
        # works would depend on which lane reaches the server first.
        client.set_active_project(DEFAULT_PROJECT_NAME)
        logging.info(
            f"Test session is using environment '{environment.config.name}' "
            f"running at '{client.zen_store.url}'."
        )

        yield environment, client

    # change working directory back to base path
    os.chdir(orig_cwd)


@contextmanager
def clean_repo_session(
    tmp_path_factory: pytest.TempPathFactory,
    repo_path: Optional[str] = None,
    cleanup: bool = True,
) -> Generator[Client, None, None]:
    """Context manager to initialize and use a separate ZenML repository.

    Args:
        tmp_path_factory: A pytest fixture that provides a temporary directory.
        repo_path: The path where to initialize the repository. If one is not
            provided, a repository will be initialized in a temporary directory.
        cleanup: Whether to clean up the repository on exit.

    Yields:
        A ZenML client connected to the repository.
    """
    # original working directory
    orig_cwd = os.getcwd()

    if repo_path is None:
        # change the working directory to a fresh temp path
        dst_path = tmp_path_factory.mktemp("pytest-zenml-repo")
        cleanup = False
    else:
        dst_path = Path(repo_path)

    os.chdir(str(dst_path))

    client = Client()
    orig_root = client.root

    client.initialize(dst_path)
    client.activate_root(dst_path)

    logging.info(f"Tests are running in clean repository: '{dst_path}'")

    yield client

    # remove all traces, and change working directory back to base path
    os.chdir(orig_cwd)
    client.activate_root(orig_root)
    if cleanup:
        cleanup_folder(str(dst_path))


@contextmanager
def clean_project_session(
    tmp_path_factory: pytest.TempPathFactory,
    clean_repo: bool = False,
) -> Generator[Client, None, None]:
    """Context manager to create, activate and use a separate ZenML project.

    Args:
        tmp_path_factory: A pytest fixture that provides a temporary directory.
        clean_repo: Whether to create and use a clean repository for the
            project.

    Yields:
        A ZenML client configured to use the project.
    """
    from zenml.utils.string_utils import random_str

    client = Client()
    original_project = client.active_project.id

    project_name = f"pytest_{random_str(8).lower()}"
    client.create_project(name=project_name, description="pytest test project")

    if clean_repo:
        with clean_repo_session(tmp_path_factory) as repo_client:
            repo_client.set_active_project(project_name)

            logging.info(f"Tests are running in project: '{project_name}'")
            yield repo_client
    else:
        client.set_active_project(project_name)

        logging.info(f"Tests are running in project: '{project_name}'")
        yield client

    # change the active project back to what it was
    client.set_active_project(original_project)
    client.delete_project(project_name)


@contextmanager
def clean_default_client_session(
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[Client, None, None]:
    """Context manager to initialize and use a clean local default ZenML client.

    This context manager creates a clean ZenML client with its own global
    configuration and local database.

    Args:
        tmp_path_factory: A pytest fixture that provides a temporary directory.

    Yields:
        A clean ZenML client.
    """
    # save the current global configuration and client singleton instances
    # to restore them later, then reset them
    orig_cwd = os.getcwd()
    original_config = GlobalConfiguration.get_instance()
    original_client = Client.get_instance()
    orig_config_path = os.getenv(ENV_ZENML_CONFIG_PATH)
    original_credentials = CredentialsStore.get_instance()

    use_sqlite_template = not any(
        key.startswith(ENV_ZENML_STORE_PREFIX) for key in os.environ
    )
    template_db = (
        get_sqlite_template_db(tmp_path_factory)
        if use_sqlite_template
        else None
    )

    CredentialsStore.reset_instance()
    GlobalConfiguration._reset_instance()
    Client._reset_instance()

    # change the working directory to a fresh temp path
    tmp_path = tmp_path_factory.mktemp("pytest-clean-client")
    os.chdir(tmp_path)

    os.environ[ENV_ZENML_CONFIG_PATH] = str(tmp_path / "zenml")
    os.environ["ZENML_ANALYTICS_OPT_IN"] = "false"

    # initialize the global config client and store at the new path
    gc = GlobalConfiguration()
    gc.analytics_opt_in = False
    client = Client()

    store_cfg = gc.store_configuration
    if (
        template_db is not None
        and isinstance(store_cfg, SqlZenStoreConfiguration)
        and store_cfg.driver == SQLDatabaseDriver.SQLITE
        and store_cfg.database
        and not os.path.exists(store_cfg.database)
    ):
        db_target = Path(store_cfg.database)
        db_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(template_db, db_target)
        orig_disable_migration = os.getenv(
            ENV_ZENML_DISABLE_DATABASE_MIGRATION
        )
        os.environ[ENV_ZENML_DISABLE_DATABASE_MIGRATION] = "true"
        try:
            store = client.zen_store
        finally:
            if orig_disable_migration is not None:
                os.environ[ENV_ZENML_DISABLE_DATABASE_MIGRATION] = (
                    orig_disable_migration
                )
            else:
                os.environ.pop(ENV_ZENML_DISABLE_DATABASE_MIGRATION, None)
    else:
        store = client.zen_store

    logging.info(f"Tests are running in clean environment: {tmp_path}")

    try:
        yield client
    finally:
        if isinstance(store, SqlZenStore):
            store.engine.dispose()

        # restore the global configuration path
        if orig_config_path:
            os.environ[ENV_ZENML_CONFIG_PATH] = orig_config_path
        else:
            os.environ.pop(ENV_ZENML_CONFIG_PATH, None)

        # restore the global configuration, the client and the credentials store
        GlobalConfiguration._reset_instance(original_config)
        Client._reset_instance(original_client)
        CredentialsStore.reset_instance(original_credentials)

        # remove all traces, and change working directory back to base path
        os.chdir(orig_cwd)
        cleanup_folder(str(tmp_path))


def check_test_requirements(
    request: pytest.FixtureRequest,
    environment: Optional[TestEnvironment] = None,
    client: Optional["Client"] = None,
) -> bool:
    """Utility function to check test-level requirements for the current test module.

    If the test requirements are not met, the test is skipped.

    Args:
        request: A pytest fixture request.
        environment: An optional environment providing requirements.
            If not supplied, the active environment will be used.
        client: An optional ZenML client already connected to the
            environment, to be reused. If not provided, a new client will be
            created and configured to connect to the environment.

    Returns:
        True if the test requirements are met, False otherwise.
    """
    harness = TestHarness()
    result, msg = harness.check_requirements(
        module=request.module,
        environment=environment,
        client=client,
    )
    if not result:
        pytest.skip(reason=f"Requirements not met: {msg}")

    return result


@contextmanager
def setup_test_stack_session(
    request: pytest.FixtureRequest,
    tmp_path_factory: Optional[pytest.TempPathFactory] = None,
    environment: Optional[TestEnvironment] = None,
    client: Optional["Client"] = None,
    clean_repo: bool = False,
    check_requirements: bool = True,
    no_cleanup: bool = False,
) -> Generator[Stack, None, None]:
    """Context manager to configure a stack adapted to the requirements of the current test module.

    Args:
        request: A pytest fixture request.
        tmp_path_factory: A pytest fixture that provides a temporary directory.
            This is required if `clean_repo` is True.
        environment: An optional environment to be used to setup the stack.
            If not supplied, the active environment will be used.
        client: An optional ZenML client already connected to the
            environment, to be reused. If not provided, a new client will be
            created and configured to connect to the environment.
        clean_repo: Whether to create and use a clean repository for the
            session.
        check_requirements: Whether to check the test requirements before
            setting up the stack.
        no_cleanup: Whether to skip cleaning up the test stack on exit.

    Yields:
        An active ZenML stack matching the requirements of the test module.

    Raises:
        ValueError: If `tmp_path_factory` is not provided when `clean_repo`
            is True.
    """
    harness = TestHarness()

    if check_requirements:
        check_test_requirements(
            request, environment=environment, client=client
        )

    if clean_repo:
        if not tmp_path_factory:
            raise ValueError(
                "tmp_path_factory is required if clean_repo is True."
            )
        with clean_repo_session(tmp_path_factory) as repo_client:
            with harness.setup_test_stack(
                module=request.module,
                environment=environment,
                client=repo_client,
                cleanup=not no_cleanup,
            ) as stack:
                yield stack
    else:
        with harness.setup_test_stack(
            module=request.module,
            environment=environment,
            client=client,
            cleanup=not no_cleanup,
        ) as stack:
            yield stack
