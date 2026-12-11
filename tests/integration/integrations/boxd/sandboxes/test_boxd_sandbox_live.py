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
"""Live tests for the boxd Sandbox flavor against real boxd machines.

Skipped unless `ZENML_BOXD_LIVE_TESTS=1` and `BOXD_API_KEY` are set. Every
test destroys the machines it creates. Optional settings:

- `ZENML_BOXD_TEST_REGION` (default `fra`)
- `ZENML_BOXD_TEST_ORG` (default: the API key's organization)
- `ZENML_BOXD_TEST_NAME_PREFIX` (default `zenml-live-test`)
- `ZENML_BOXD_TEST_LABELS`, extra machine labels as `key=value,key=value`
- `ZENML_BOXD_TEST_DELETE_AFTER`, the machines' `delete_after` (default 3600)
"""

import hashlib
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator
from uuid import uuid4

import pytest

pytest.importorskip("boxd")

from boxd.errors import NotFoundError  # noqa: E402

from zenml.enums import StackComponentType  # noqa: E402
from zenml.integrations.boxd.flavors import BoxdSandboxConfig  # noqa: E402
from zenml.integrations.boxd.sandboxes import (  # noqa: E402
    BoxdSandbox,
    BoxdSandboxSession,
)
from zenml.sandboxes import SandboxExecError  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("ZENML_BOXD_LIVE_TESTS") != "1"
    or not os.environ.get("BOXD_API_KEY"),
    reason="Set ZENML_BOXD_LIVE_TESTS=1 and BOXD_API_KEY to run live tests.",
)


def _test_labels() -> Dict[str, str]:
    raw = os.environ.get("ZENML_BOXD_TEST_LABELS", "")
    pairs = (item.split("=", 1) for item in raw.split(",") if "=" in item)
    return {key.strip(): value.strip() for key, value in pairs}


def _make_sandbox(**config: object) -> BoxdSandbox:
    settings: Dict[str, object] = {
        "region": os.environ.get("ZENML_BOXD_TEST_REGION", "fra"),
        "org": os.environ.get("ZENML_BOXD_TEST_ORG") or None,
        "name_prefix": os.environ.get(
            "ZENML_BOXD_TEST_NAME_PREFIX", "zenml-live-test"
        ),
        "labels": _test_labels(),
        "delete_after": int(
            os.environ.get("ZENML_BOXD_TEST_DELETE_AFTER", "3600")
        ),
    }
    settings.update(config)
    return BoxdSandbox(
        name="live-boxd",
        id=uuid4(),
        config=BoxdSandboxConfig(**settings),
        flavor="boxd",
        type=StackComponentType.SANDBOX,
        user=None,
        created=datetime.now(),
        updated=datetime.now(),
        environment={},
        secrets=[],
    )


@pytest.fixture(scope="module")
def sandbox() -> BoxdSandbox:
    return _make_sandbox(sandbox_environment={"SESSION_VAR": "from-settings"})


@pytest.fixture
def session(sandbox: BoxdSandbox) -> Iterator[BoxdSandboxSession]:
    started = time.monotonic()
    new_session = sandbox.create_session()
    print(
        f"boxd machine {new_session.id} ready in "
        f"{time.monotonic() - started:.2f}s"
    )
    assert isinstance(new_session, BoxdSandboxSession)
    yield new_session
    new_session.destroy()


def test_machine_is_isolated_and_labeled(
    sandbox: BoxdSandbox, session: BoxdSandboxSession
) -> None:
    machine = sandbox._get_client().machines.get(
        session.id, region=session._region
    )
    assert machine.networking.isolated is True
    assert machine.labels["zenml-sandbox-component-id"] == str(sandbox.id)
    for key, value in _test_labels().items():
        assert machine.labels[key] == value


def test_exec_output_exit_code_env_and_cwd(
    session: BoxdSandboxSession,
) -> None:
    output = session.exec(
        "echo out; echo err >&2; echo $SESSION_VAR $CALL_VAR; pwd; exit 3",
        cwd="/tmp",
        env={"CALL_VAR": "from-call"},
    ).collect()
    assert output.stdout == "out\nfrom-settings from-call\n/tmp\n"
    assert output.stderr == "err\n"
    assert output.exit_code == 3

    argv = session.exec(["python3", "-c", "print('a b')"]).collect()
    assert argv.stdout == "a b\n"
    assert argv.exit_code == 0


def test_streams_lines_while_running(session: BoxdSandboxSession) -> None:
    process = session.exec("for i in 1 2 3; do echo $i; sleep 1; done")
    first = next(iter(process.stdout()))
    assert first == "1\n"
    assert process.exit_code is None
    assert process.wait(timeout=30) == 0


def test_wait_timeout_and_kill(session: BoxdSandboxSession) -> None:
    process = session.exec("sleep 300")
    with pytest.raises(TimeoutError):
        process.wait(timeout=1)
    process.kill()
    assert process.wait(timeout=30) == 137
    left = session.exec("pgrep -x sleep || echo none").collect()
    assert left.stdout == "none\n"


def test_kill_leaves_other_commands_running(
    session: BoxdSandboxSession,
) -> None:
    keep = session.exec("sleep 3; echo kept")
    stop = session.exec("sleep 300")
    stop.kill()
    assert stop.wait(timeout=30) == 137
    output = keep.collect()
    assert output.stdout == "kept\n"
    assert output.exit_code == 0


def test_large_file_round_trip(
    session: BoxdSandboxSession, tmp_path: Path
) -> None:
    data = os.urandom(5 * 1024 * 1024)
    local_in = tmp_path / "in.bin"
    local_in.write_bytes(data)
    session.upload_file(str(local_in), "/home/boxd/data/in.bin")

    remote_sum = session.exec("sha256sum /home/boxd/data/in.bin").collect()
    assert remote_sum.stdout.split()[0] == hashlib.sha256(data).hexdigest()

    local_out = tmp_path / "out.bin"
    session.download_file("/home/boxd/data/in.bin", str(local_out))
    assert local_out.read_bytes() == data


def test_background_process_survives_between_execs(
    session: BoxdSandboxSession,
) -> None:
    session.exec(
        "nohup sh -c 'while true; do date +%s > /tmp/beat; sleep 1; done' "
        ">/dev/null 2>&1 &"
    ).wait(timeout=30)
    time.sleep(3)
    first = session.exec("cat /tmp/beat").collect().stdout
    time.sleep(2)
    second = session.exec("cat /tmp/beat").collect().stdout
    assert int(second) > int(first)


def test_snapshot_restore_keeps_files_and_processes(
    sandbox: BoxdSandbox, session: BoxdSandboxSession
) -> None:
    session.exec(
        "echo kept > /home/boxd/state.txt; "
        "nohup sh -c 'i=0; while true; do i=$((i+1)); echo $i > /tmp/n; "
        "sleep 1; done' >/dev/null 2>&1 &"
    ).wait(timeout=30)
    time.sleep(2)

    snapshot = session.create_snapshot()
    print(f"boxd snapshot {snapshot.ref} ({snapshot.metadata['snapshot_id']})")
    started = time.monotonic()
    restored = sandbox.restore(snapshot)
    print(
        f"boxd machine {restored.id} restored in "
        f"{time.monotonic() - started:.2f}s"
    )
    try:
        assert restored.id != session.id
        state = restored.exec(
            "cat /home/boxd/state.txt; cat /tmp/n; sleep 2; cat /tmp/n; "
            "echo $SESSION_VAR"
        ).collect()
        kept, before, after, env = state.stdout.split()
        assert kept == "kept"
        assert int(after) > int(before)
        assert env == "from-settings"
    finally:
        restored.destroy()


def test_fork_copies_running_machine(session: BoxdSandboxSession) -> None:
    session.exec("echo parent > /home/boxd/who.txt").wait(timeout=30)
    started = time.monotonic()
    fork = session.fork()
    print(
        f"boxd machine {fork.id} forked in {time.monotonic() - started:.2f}s"
    )
    try:
        fork.exec("echo fork > /home/boxd/who.txt").wait(timeout=30)
        assert fork.exec("cat /home/boxd/who.txt").collect().stdout == (
            "fork\n"
        )
        assert session.exec("cat /home/boxd/who.txt").collect().stdout == (
            "parent\n"
        )
    finally:
        fork.destroy()


def test_attach_wakes_and_starts_machine(sandbox: BoxdSandbox) -> None:
    session = sandbox.create_session()
    print(f"boxd machine {session.id} created")
    client = sandbox._get_client()
    try:
        session.exec("echo attached > /home/boxd/a.txt").wait(timeout=30)
        session.close()

        client.machines.hibernate(session.id, region=session._region)
        woken = sandbox.attach(session.id)
        assert woken.exec("cat /home/boxd/a.txt").collect().stdout == (
            "attached\n"
        )

        client.machines.stop(session.id, region=session._region)
        started = sandbox.attach(session.id)
        assert started.exec("echo up").collect().stdout == "up\n"

        client.machines.stop(session.id, region=session._region)
        restarted = started.exec("echo again").collect()
        assert restarted.stdout == "again\n"
    finally:
        try:
            client.machines.delete(session.id, region=session._region)
        except NotFoundError:
            pass

    with pytest.raises(RuntimeError, match="Failed to attach"):
        sandbox.attach(session.id)


def test_exec_on_deleted_machine_raises(sandbox: BoxdSandbox) -> None:
    session = sandbox.create_session()
    print(f"boxd machine {session.id} created")
    other_handle = BoxdSandboxSession(
        session.id,
        parent=sandbox,
        client=sandbox._get_client(),
        region=session._region,
    )
    session.destroy()
    with pytest.raises(SandboxExecError):
        other_handle.exec("true").collect()


def test_wrong_api_key_fails_clearly() -> None:
    sandbox = _make_sandbox(api_key="not-a-valid-boxd-key")
    with pytest.raises(Exception) as error:
        sandbox.create_session()
    assert "key" in str(error.value).lower()
