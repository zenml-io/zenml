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
"""Unit tests for the boxd Sandbox flavor.

The boxd client is mocked: these tests exercise the wiring around it (stream
splitting, env and label handling, snapshot/restore/fork, lifecycle) but do
not create real boxd machines. `test_boxd_sandbox_live.py` does.
"""

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

pytest.importorskip("boxd")

from boxd import OutputChunk  # noqa: E402
from boxd.errors import (  # noqa: E402
    APIStatusError,
    ConflictError,
    MachineAgentOutdatedError,
    NotFoundError,
)

from zenml.enums import StackComponentType  # noqa: E402
from zenml.integrations.boxd.flavors import (  # noqa: E402
    BoxdSandboxConfig,
    BoxdSandboxFlavor,
    BoxdSandboxSettings,
)
from zenml.integrations.boxd.sandboxes import (  # noqa: E402
    BoxdSandbox,
    BoxdSandboxProcess,
    BoxdSandboxSession,
)
from zenml.integrations.boxd.sandboxes.boxd_sandbox import (  # noqa: E402
    _split_lines,
)
from zenml.sandboxes import (  # noqa: E402
    BaseSandboxSettings,
    SandboxExecError,
    SandboxSessionClosedError,
    SandboxSnapshot,
)
from zenml.utils import secret_utils  # noqa: E402


class FakeStream:
    """Stands in for `boxd.ExecStream`.

    Yields the given chunks, then either ends with `exit_code`, raises
    `error`, or (with `block=True`) waits until `close()` is called and
    raises the error a cancelled gRPC call raises.
    """

    def __init__(
        self,
        chunks: Optional[List[Tuple[bytes, bool]]] = None,
        *,
        exit_code: Optional[int] = 0,
        error: Optional[BaseException] = None,
        block: bool = False,
        gate: Optional[threading.Event] = None,
    ) -> None:
        self._gate = gate
        self._chunks = chunks or []
        self._final_exit_code = exit_code
        self._error = error
        self._block = block
        self._released = threading.Event()
        self.exit_code: Optional[int] = None
        self.closed = False

    def iter_chunks(self) -> Iterator[OutputChunk]:
        for data, is_stderr in self._chunks:
            # Like the SDK: every chunk carries an exit code, 0 until the end.
            self.exit_code = 0
            yield OutputChunk(data, is_stderr)
        if self._gate is not None:
            self._gate.wait(5)
        if self._block:
            self._released.wait(5)
            raise APIStatusError("Locally cancelled by application!")
        if self._error is not None:
            raise self._error
        self.exit_code = self._final_exit_code

    def close(self) -> None:
        self.closed = True
        self._released.set()


def _stopped_refusal() -> ConflictError:
    """The error boxd raises for an exec on a stopped machine."""
    return ConflictError(
        "VM t-1 is stopped, so it won't be resumed automatically.",
        code="failed_precondition",
    )


def _retrying_process(
    session: BoxdSandboxSession, streams: List[FakeStream]
) -> Tuple[BoxdSandboxProcess, List[FakeStream]]:
    """A process whose successive stream opens return `streams`."""
    opened: List[FakeStream] = []

    def open_stream() -> FakeStream:
        opened.append(streams[len(opened)])
        return opened[-1]

    process = BoxdSandboxProcess(
        session, open_stream=open_stream, started_at=0.0
    )
    return process, opened


def _make_boxd_sandbox(
    *,
    config: Optional[BoxdSandboxConfig] = None,
    client: Optional[MagicMock] = None,
) -> BoxdSandbox:
    """Build a BoxdSandbox with a mocked boxd client."""
    sandbox = BoxdSandbox(
        name="test-boxd",
        id=uuid4(),
        config=config or BoxdSandboxConfig(),
        flavor="boxd",
        type=StackComponentType.SANDBOX,
        user=None,
        created=datetime.now(),
        updated=datetime.now(),
        environment={},
        secrets=[],
    )
    sandbox._boxd_client = client or MagicMock()
    return sandbox


def _machine(
    machine_id: str = "m-1",
    *,
    status: str = "running",
    labels: Optional[Dict[str, str]] = None,
) -> MagicMock:
    machine = MagicMock()
    machine.id = machine_id
    machine.status = status
    machine.labels = labels or {}
    return machine


def _make_session(
    client: Optional[MagicMock] = None,
    *,
    environment: Optional[Dict[str, str]] = None,
    sandbox: Optional[BoxdSandbox] = None,
) -> BoxdSandboxSession:
    sandbox = sandbox or _make_boxd_sandbox(client=client)
    return BoxdSandboxSession(
        "m-1",
        parent=sandbox,
        client=client or sandbox._get_client(),
        environment=environment,
        region="fra",
    )


def _process(
    stream: FakeStream, session: Optional[BoxdSandboxSession] = None
) -> BoxdSandboxProcess:
    return BoxdSandboxProcess(
        session or _make_session(), open_stream=lambda: stream, started_at=0.0
    )


class TestSplitLines:
    def test_keeps_newlines_and_remainder(self) -> None:
        assert _split_lines("a\nb\nc", "") == (["a\n", "b\n"], "c")

    def test_joins_buffer_across_chunks(self) -> None:
        assert _split_lines("rld\n", "wo") == (["world\n"], "")


class TestBoxdSandboxProcess:
    def test_splits_stdout_and_stderr(self) -> None:
        stream = FakeStream(
            [(b"out1\nout", False), (b"err1\n", True), (b"2\n", False)],
            exit_code=7,
        )
        output = _process(stream).collect()
        assert output.stdout == "out1\nout2\n"
        assert output.stderr == "err1\n"
        assert output.exit_code == 7

    def test_flushes_trailing_partial_line(self) -> None:
        output = _process(FakeStream([(b"no newline", False)])).collect()
        assert output.stdout == "no newline"

    def test_decodes_multibyte_characters_split_across_chunks(self) -> None:
        euro = "€\n".encode()
        stream = FakeStream([(euro[:2], False), (euro[2:], False)])
        assert _process(stream).collect().stdout == "€\n"

    def test_exit_code_none_while_running(self) -> None:
        stream = FakeStream([(b"started\n", False)], block=True)
        process = _process(stream)
        assert process.exit_code is None
        process.kill()
        process.wait(timeout=5)

    def test_wait_timeout_raises(self) -> None:
        stream = FakeStream(block=True)
        process = _process(stream)
        with pytest.raises(TimeoutError):
            process.wait(timeout=0.1)
        process.kill()

    def test_kill_closes_stream_and_reports_killed(self) -> None:
        stream = FakeStream([(b"started\n", False)], block=True)
        process = _process(stream)
        process.kill()
        assert stream.closed
        assert process.wait(timeout=5) == 137
        assert process.exit_code == 137

    def test_kill_after_exit_is_a_noop(self) -> None:
        stream = FakeStream([(b"done\n", False)], exit_code=0)
        process = _process(stream)
        assert process.wait(timeout=5) == 0
        process.kill()
        assert not stream.closed
        assert process.exit_code == 0

    def test_stream_error_raises_sandbox_exec_error(self) -> None:
        stream = FakeStream(error=NotFoundError("VM not found"))
        process = _process(stream)
        with pytest.raises(SandboxExecError, match="VM not found"):
            process.collect()

    def test_stream_without_exit_code_raises(self) -> None:
        process = _process(FakeStream(exit_code=None))
        with pytest.raises(SandboxExecError, match="without an exit code"):
            process.wait(timeout=5)

    def test_stopped_machine_is_started_and_command_run_once(self) -> None:
        client = MagicMock()
        client.machines.get.return_value = _machine(status="stopped")
        session = _make_session(client)
        process, opened = _retrying_process(
            session,
            [
                FakeStream(error=_stopped_refusal()),
                FakeStream([(b"hi\n", False)], exit_code=0),
            ],
        )
        output = process.collect()
        assert output.stdout == "hi\n"
        assert output.exit_code == 0
        assert len(opened) == 2
        client.machines.start.assert_called_once_with("m-1", region="fra")
        client.machines.wait_until_ready.assert_called_once()

    def test_machine_started_meanwhile_is_not_started_again(self) -> None:
        client = MagicMock()
        client.machines.get.return_value = _machine(status="running")
        session = _make_session(client)
        process, opened = _retrying_process(
            session,
            [FakeStream(error=_stopped_refusal()), FakeStream(exit_code=0)],
        )
        assert process.wait(timeout=5) == 0
        assert len(opened) == 2
        client.machines.start.assert_not_called()

    def test_refusal_on_deleted_machine_is_not_retried(self) -> None:
        client = MagicMock()
        client.machines.get.return_value = _machine(status="destroyed")
        session = _make_session(client)
        process, opened = _retrying_process(
            session, [FakeStream(error=_stopped_refusal())]
        )
        with pytest.raises(SandboxExecError, match="stopped"):
            process.wait(timeout=5)
        assert len(opened) == 1
        client.machines.start.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            ConflictError("operation aborted", code="aborted"),
            ConflictError("precondition failed", code="failed_precondition"),
            MachineAgentOutdatedError(
                "machine agent is outdated, it was stopped before",
                code="failed_precondition",
            ),
            APIStatusError("stream reset"),
        ],
    )
    def test_other_errors_are_never_retried(
        self, error: BaseException
    ) -> None:
        client = MagicMock()
        client.machines.get.return_value = _machine(status="stopped")
        session = _make_session(client)
        process, opened = _retrying_process(session, [FakeStream(error=error)])
        with pytest.raises(SandboxExecError, match="may have run"):
            process.wait(timeout=5)
        assert len(opened) == 1
        client.machines.get.assert_not_called()
        client.machines.start.assert_not_called()

    def test_refusal_after_output_is_not_retried(self) -> None:
        client = MagicMock()
        session = _make_session(client)
        process, opened = _retrying_process(
            session,
            [FakeStream([(b"x\n", False)], error=_stopped_refusal())],
        )
        with pytest.raises(SandboxExecError):
            process.wait(timeout=5)
        assert len(opened) == 1
        client.machines.start.assert_not_called()

    def test_second_refusal_is_not_retried_again(self) -> None:
        client = MagicMock()
        client.machines.get.return_value = _machine(status="stopped")
        session = _make_session(client)
        process, opened = _retrying_process(
            session,
            [
                FakeStream(error=_stopped_refusal()),
                FakeStream(error=_stopped_refusal()),
            ],
        )
        with pytest.raises(SandboxExecError):
            process.wait(timeout=5)
        assert len(opened) == 2
        client.machines.start.assert_called_once()

    def test_concurrent_refusals_start_machine_once(self) -> None:
        client = MagicMock()
        statuses = iter(["stopped", "running"])
        client.machines.get.side_effect = lambda *a, **k: _machine(
            status=next(statuses)
        )
        session = _make_session(client)
        first, _ = _retrying_process(
            session, [FakeStream(error=_stopped_refusal()), FakeStream()]
        )
        second, _ = _retrying_process(
            session, [FakeStream(error=_stopped_refusal()), FakeStream()]
        )
        assert first.wait(timeout=5) == 0
        assert second.wait(timeout=5) == 0
        client.machines.start.assert_called_once()

    def test_exit_code_raises_after_stream_error(self) -> None:
        process = _process(FakeStream(error=APIStatusError("connection lost")))
        process._done.wait(5)
        with pytest.raises(SandboxExecError, match="connection lost"):
            process.exit_code

    def test_collect_after_reading_stdout_does_not_hang(self) -> None:
        process = _process(FakeStream([(b"a\n", False)], exit_code=0))
        assert list(process.stdout()) == ["a\n"]
        output = process.collect()
        assert output.stdout == ""
        assert output.exit_code == 0

    def test_kill_after_command_ended_keeps_real_exit_code(self) -> None:
        gate = threading.Event()
        stream = FakeStream([(b"done\n", False)], exit_code=0, gate=gate)
        process = _process(stream)
        # kill() lands after the command ended but before the reader
        # thread finished.
        process._killed = True
        gate.set()
        assert process.wait(timeout=5) == 0

    def test_stdout_lines_forwarded_to_session_log(self) -> None:
        session = _make_session()
        session._emit_log = MagicMock()  # type: ignore[method-assign]
        process = _process(
            FakeStream([(b"hello\n", False), (b"oops\n", True)]), session
        )
        process.collect()
        session._emit_log.assert_any_call("hello", level=logging.INFO)
        session._emit_log.assert_any_call("oops", level=logging.ERROR)


class TestBoxdSandboxSession:
    def test_exec_merges_session_and_call_env(self) -> None:
        client = MagicMock()
        client.machines.stream_exec.return_value = FakeStream()
        session = _make_session(client, environment={"A": "1", "B": "1"})
        session.exec(["echo", "hi"], cwd="/tmp", env={"B": "2"}).wait(5)
        client.machines.stream_exec.assert_called_once_with(
            "m-1",
            command=["echo", "hi"],
            env={"A": "1", "B": "2"},
            cwd="/tmp",
            close_stdin=True,
            region="fra",
        )

    def test_exec_passes_string_command_through(self) -> None:
        client = MagicMock()
        client.machines.stream_exec.return_value = FakeStream()
        session = _make_session(client)
        session.exec("echo $HOME && ls").wait(5)
        kwargs = client.machines.stream_exec.call_args.kwargs
        assert kwargs["command"] == "echo $HOME && ls"
        assert kwargs["env"] is None

    def test_exec_launch_failure_raises_sandbox_exec_error(self) -> None:
        client = MagicMock()
        client.machines.stream_exec.side_effect = ValueError("bad env name")
        session = _make_session(client)
        with pytest.raises(SandboxExecError, match="bad env name"):
            session.exec("true")

    def test_exec_after_close_raises(self) -> None:
        session = _make_session()
        session.close()
        with pytest.raises(SandboxSessionClosedError):
            session.exec("true")

    def test_close_does_not_delete_machine(self) -> None:
        client = MagicMock()
        session = _make_session(client)
        session.close()
        client.machines.delete.assert_not_called()

    def test_destroy_deletes_machine_by_id(self) -> None:
        client = MagicMock()
        session = _make_session(client)
        session.destroy()
        client.machines.delete.assert_called_once_with("m-1", region="fra")
        assert session.closed

    def test_destroy_is_noop_when_machine_already_gone(self) -> None:
        client = MagicMock()
        client.machines.delete.side_effect = NotFoundError("VM not found")
        session = _make_session(client)
        session.destroy()
        assert session.closed

    def test_destroy_failure_keeps_handle_open(self) -> None:
        client = MagicMock()
        client.machines.delete.side_effect = APIStatusError("unavailable")
        session = _make_session(client)
        with pytest.raises(RuntimeError, match="retry destroy"):
            session.destroy()
        assert not session.closed

    def test_context_manager_destroys_when_asked(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.create.return_value = _machine("m-9")
        with sandbox.create_session(destroy_on_exit=True):
            pass
        client.machines.delete.assert_called_once_with("m-9", region=None)

    def test_create_snapshot_returns_named_snapshot(self) -> None:
        client = MagicMock()
        created = MagicMock(id="snap_1")
        created.name = "zenml-sandbox-abc"
        client.snapshots.create.return_value = created
        client.snapshots.get.return_value = MagicMock(status="ready")
        session = _make_session(client)
        snapshot = session.create_snapshot()
        name = client.snapshots.create.call_args.args[1]
        assert name.startswith("zenml-sandbox-")
        client.snapshots.create.assert_called_once_with(
            "m-1", name, region="fra"
        )
        assert snapshot.ref == "zenml-sandbox-abc"
        assert snapshot.sandbox_id == session._parent.id
        assert snapshot.metadata == {
            "snapshot_id": "snap_1",
            "machine_id": "m-1",
            "region": "fra",
        }

    def test_create_snapshot_waits_until_ready(self, mocker: Any) -> None:
        time_sleep = mocker.patch("time.sleep")
        client = MagicMock()
        created = MagicMock(id="snap_1")
        created.name = "zenml-sandbox-abc"
        client.snapshots.create.return_value = created
        client.snapshots.get.side_effect = [
            MagicMock(status="pending"),
            MagicMock(status="pending"),
            MagicMock(status="ready"),
        ]
        session = _make_session(client)
        session.create_snapshot()
        assert client.snapshots.get.call_count == 3
        client.snapshots.get.assert_called_with(
            "snap_1", org=None, region="fra"
        )
        sleeps = [c.args[0] for c in time_sleep.call_args_list]
        assert sleeps == [0.5, 1.0]

    def test_create_snapshot_raises_when_saving_fails(self) -> None:
        client = MagicMock()
        client.snapshots.create.return_value = MagicMock(id="snap_1")
        client.snapshots.get.return_value = MagicMock(status="failed")
        session = _make_session(client)
        with pytest.raises(RuntimeError, match="failed to save"):
            session.create_snapshot()

    def test_create_snapshot_times_out(self, mocker: Any) -> None:
        mocker.patch("time.sleep")
        mocker.patch(
            "zenml.integrations.boxd.sandboxes.boxd_sandbox."
            "_SNAPSHOT_READY_TIMEOUT_SECONDS",
            0.0,
        )
        client = MagicMock()
        client.snapshots.create.return_value = MagicMock(id="snap_1")
        client.snapshots.get.return_value = MagicMock(status="pending")
        session = _make_session(client)
        with pytest.raises(TimeoutError, match="not ready"):
            session.create_snapshot()

    def test_upload_of_missing_file_raises_before_calling_boxd(
        self, tmp_path: Path
    ) -> None:
        client = MagicMock()
        session = _make_session(client)
        with pytest.raises(FileNotFoundError):
            session.upload_file(str(tmp_path / "missing"), "/home/boxd/x")
        client.machines.fs.write.assert_not_called()

    def test_upload_streams_file_in_chunks(self, tmp_path: Path) -> None:
        client = MagicMock()
        written: List[bytes] = []
        client.machines.fs.write.side_effect = (
            lambda machine_id, path, data, region: written.extend(data)
        )
        local = tmp_path / "in.bin"
        local.write_bytes(b"x" * (3 * 1024 * 1024 + 5))
        session = _make_session(client)
        session.upload_file(str(local), "/home/boxd/in.bin")
        assert b"".join(written) == local.read_bytes()
        assert len(written) == 4
        assert client.machines.fs.write.call_args.args[:2] == (
            "m-1",
            "/home/boxd/in.bin",
        )

    def test_download_writes_streamed_chunks(self, tmp_path: Path) -> None:
        client = MagicMock()
        client.machines.fs.read_stream.return_value = iter([b"ab", b"cd"])
        session = _make_session(client)
        local = tmp_path / "out.bin"
        session.download_file("/home/boxd/out.bin", str(local))
        assert local.read_bytes() == b"abcd"
        client.machines.fs.read_stream.assert_called_once_with(
            "m-1", "/home/boxd/out.bin", region="fra"
        )

    def test_failed_download_leaves_no_partial_file(
        self, tmp_path: Path
    ) -> None:
        def broken() -> Iterator[bytes]:
            yield b"ab"
            raise APIStatusError("stream cut")

        client = MagicMock()
        client.machines.fs.read_stream.return_value = broken()
        session = _make_session(client)
        local = tmp_path / "out.bin"
        with pytest.raises(APIStatusError):
            session.download_file("/home/boxd/out.bin", str(local))
        assert list(tmp_path.iterdir()) == []

    def test_fork_creates_isolated_ready_fork_with_same_env(self) -> None:
        client = MagicMock()
        client.machines.fork.return_value = _machine("m-fork")
        sandbox = _make_boxd_sandbox(client=client)
        session = _make_session(
            client, environment={"A": "1"}, sandbox=sandbox
        )
        fork = session.fork()
        assert isinstance(fork, BoxdSandboxSession)
        assert fork.id == "m-fork"
        kwargs = client.machines.fork.call_args.kwargs
        assert client.machines.fork.call_args.args[0] == "m-1"
        assert kwargs["isolated"] is True
        assert kwargs["region"] == "fra"
        assert kwargs["labels"]["zenml-sandbox-component-id"] == str(
            sandbox.id
        )
        client.machines.wait_until_ready.assert_called_once()
        client.machines.stream_exec.return_value = FakeStream()
        fork.exec("true").wait(5)
        assert client.machines.stream_exec.call_args.kwargs["env"] == {
            "A": "1"
        }

    def test_fork_of_closed_session_raises(self) -> None:
        session = _make_session()
        session.close()
        with pytest.raises(SandboxSessionClosedError):
            session.fork()


class TestBoxdSandbox:
    def test_create_session_creates_isolated_labeled_machine(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine("m-new")
        sandbox = _make_boxd_sandbox(
            client=client,
            config=BoxdSandboxConfig(
                org="my-org",
                region="nyc",
                vcpu=4,
                memory="16G",
                labels={"team": "research"},
            ),
        )
        session = sandbox.create_session()
        assert session.id == "m-new"
        name = client.machines.create.call_args.args[0]
        assert name.startswith("zenml-sandbox-")
        kwargs = client.machines.create.call_args.kwargs
        assert kwargs["org"] == "my-org"
        assert kwargs["isolated"] is True
        assert kwargs["region"] == "nyc"
        assert kwargs["vcpu"] == 4
        assert kwargs["memory"] == "16G"
        assert kwargs["delete_after"] == 86400
        assert "from_snapshot" not in kwargs
        assert kwargs["labels"] == {
            "team": "research",
            "zenml-sandbox-component-id": str(sandbox.id),
        }
        client.machines.wait_until_ready.assert_called_once_with(
            "m-new", timeout=180.0, region="nyc"
        )

    def test_isolated_cannot_be_turned_off_by_settings(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine()
        sandbox = _make_boxd_sandbox(client=client)
        override = BoxdSandboxSettings.model_validate({"isolated": False})
        sandbox.create_session(override)
        assert client.machines.create.call_args.kwargs["isolated"] is True

    def test_from_snapshot_setting_boots_snapshot_without_size(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine()
        sandbox = _make_boxd_sandbox(
            client=client,
            config=BoxdSandboxConfig(from_snapshot="agent-base", vcpu=4),
        )
        sandbox.create_session()
        kwargs = client.machines.create.call_args.kwargs
        assert kwargs["from_snapshot"] == "agent-base"
        assert "vcpu" not in kwargs
        assert "memory" not in kwargs

    def test_delete_after_reaches_create(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine()
        sandbox = _make_boxd_sandbox(client=client)
        sandbox.create_session(BoxdSandboxSettings(delete_after=3600))
        assert client.machines.create.call_args.kwargs["delete_after"] == 3600

    def test_delete_after_zero_sets_no_timer(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine()
        client.machines.fork.return_value = _machine("m-fork")
        sandbox = _make_boxd_sandbox(
            client=client, config=BoxdSandboxConfig(delete_after=0)
        )
        session = sandbox.create_session()
        assert client.machines.create.call_args.kwargs["delete_after"] is None
        assert isinstance(session, BoxdSandboxSession)
        session.fork()
        # For a fork, None would copy the source's timer; 0 means none.
        assert client.machines.fork.call_args.kwargs["delete_after"] == 0

    def test_session_environment_goes_with_every_exec(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine()
        client.machines.stream_exec.side_effect = lambda *a, **k: FakeStream()
        sandbox = _make_boxd_sandbox(
            client=client,
            config=BoxdSandboxConfig(sandbox_environment={"TOKEN": "x"}),
        )
        session = sandbox.create_session()
        session.exec("true").wait(5)
        session.exec("true").wait(5)
        for call in client.machines.stream_exec.call_args_list:
            assert call.kwargs["env"] == {"TOKEN": "x"}

    def test_base_settings_override_is_accepted(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine()
        client.machines.stream_exec.return_value = FakeStream()
        sandbox = _make_boxd_sandbox(client=client)
        session = sandbox.create_session(
            BaseSandboxSettings(sandbox_environment={"K": "V"})
        )
        session.exec("true").wait(5)
        assert client.machines.stream_exec.call_args.kwargs["env"] == {
            "K": "V"
        }

    def test_machine_that_never_gets_ready_is_deleted(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine("m-slow")
        client.machines.wait_until_ready.side_effect = TimeoutError("slow")
        sandbox = _make_boxd_sandbox(client=client)
        with pytest.raises(RuntimeError, match="did not become ready"):
            sandbox.create_session()
        client.machines.delete.assert_called_once_with("m-slow", region=None)

    def test_failed_cleanup_names_the_machine(self) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine("m-slow")
        client.machines.wait_until_ready.side_effect = TimeoutError("slow")
        client.machines.delete.side_effect = APIStatusError("unavailable")
        sandbox = _make_boxd_sandbox(client=client)
        with pytest.raises(RuntimeError, match="Deleting machine 'm-slow'"):
            sandbox.create_session()

    def test_create_that_failed_after_server_created_machine_cleans_up(
        self,
    ) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.create.side_effect = ConflictError(
            "already exists", code="already_exists"
        )
        client.machines.get.return_value = _machine(
            "m-orphan",
            labels={"zenml-sandbox-component-id": str(sandbox.id)},
        )
        with pytest.raises(RuntimeError, match="'m-orphan' was deleted"):
            sandbox.create_session()
        name = client.machines.create.call_args.args[0]
        client.machines.get.assert_called_once_with(name, region=None)
        client.machines.delete.assert_called_once_with("m-orphan", region=None)

    def test_failed_create_without_machine_deletes_nothing(self) -> None:
        client = MagicMock()
        client.machines.create.side_effect = ValueError("bad size")
        client.machines.get.side_effect = NotFoundError("not found")
        sandbox = _make_boxd_sandbox(client=client)
        with pytest.raises(RuntimeError, match="No machine was left behind"):
            sandbox.create_session()
        client.machines.delete.assert_not_called()

    def test_failed_create_never_deletes_a_foreign_machine(self) -> None:
        client = MagicMock()
        client.machines.create.side_effect = ConflictError(
            "already exists", code="already_exists"
        )
        client.machines.get.return_value = _machine(
            "m-other", labels={"zenml-sandbox-component-id": str(uuid4())}
        )
        sandbox = _make_boxd_sandbox(client=client)
        with pytest.raises(RuntimeError, match="left alone"):
            sandbox.create_session()
        client.machines.delete.assert_not_called()

    def test_interrupt_while_waiting_deletes_machine_and_propagates(
        self,
    ) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine("m-new")
        client.machines.wait_until_ready.side_effect = KeyboardInterrupt
        sandbox = _make_boxd_sandbox(client=client)
        with pytest.raises(KeyboardInterrupt):
            sandbox.create_session()
        client.machines.delete.assert_called_once_with("m-new", region=None)

    def test_fork_that_never_gets_ready_is_deleted(self) -> None:
        client = MagicMock()
        client.machines.fork.return_value = _machine("m-fork")
        client.machines.wait_until_ready.side_effect = TimeoutError("slow")
        session = _make_session(client)
        with pytest.raises(RuntimeError, match="'m-fork' was deleted"):
            session.fork()
        client.machines.delete.assert_called_once_with("m-fork", region="fra")

    def test_machine_labels_carry_run_and_step_run_ids(
        self, mocker: Any
    ) -> None:
        step_context = MagicMock()
        step_context.pipeline_run.id = "run-1"
        step_context.step_run.id = "step-1"
        mocker.patch(
            "zenml.integrations.boxd.sandboxes.boxd_sandbox.StepContext.get",
            return_value=step_context,
        )
        client = MagicMock()
        client.machines.create.return_value = _machine()
        sandbox = _make_boxd_sandbox(client=client)
        sandbox.create_session()
        labels = client.machines.create.call_args.kwargs["labels"]
        assert labels["run_id"] == "run-1"
        assert labels["step_run_id"] == "step-1"

    def test_attach_returns_session_for_own_machine(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.get.return_value = _machine(
            "m-1",
            status="hibernated",
            labels={"zenml-sandbox-component-id": str(sandbox.id)},
        )
        session = sandbox.attach("m-1")
        assert session.id == "m-1"
        client.machines.start.assert_not_called()

    def test_attach_to_machine_deleted_while_starting_raises(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        labels = {"zenml-sandbox-component-id": str(sandbox.id)}
        client.machines.get.side_effect = [
            _machine(status="stopped", labels=labels),
            _machine(status="destroyed", labels=labels),
        ]
        with pytest.raises(RuntimeError, match="can no longer run"):
            sandbox.attach("m-1")
        client.machines.start.assert_not_called()

    def test_attach_wraps_start_failure(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.get.return_value = _machine(
            status="stopped",
            labels={"zenml-sandbox-component-id": str(sandbox.id)},
        )
        client.machines.start.side_effect = APIStatusError("unavailable")
        with pytest.raises(RuntimeError, match="Failed to start"):
            sandbox.attach("m-1")

    def test_attach_starts_stopped_machine(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.get.return_value = _machine(
            "m-1",
            status="stopped",
            labels={"zenml-sandbox-component-id": str(sandbox.id)},
        )
        sandbox.attach("m-1")
        client.machines.start.assert_called_once_with("m-1", region=None)
        client.machines.wait_until_ready.assert_called_once()

    def test_attach_rejects_machine_of_other_component(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.get.return_value = _machine(
            labels={"zenml-sandbox-component-id": str(uuid4())}
        )
        with pytest.raises(RuntimeError, match="not created by"):
            sandbox.attach("m-1")

    def test_attach_rejects_unlabeled_machine(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.get.return_value = _machine(labels={})
        with pytest.raises(RuntimeError, match="not created by"):
            sandbox.attach("m-1")

    def test_attach_rejects_destroyed_machine(self) -> None:
        client = MagicMock()
        sandbox = _make_boxd_sandbox(client=client)
        client.machines.get.return_value = _machine(
            status="destroyed",
            labels={"zenml-sandbox-component-id": str(sandbox.id)},
        )
        with pytest.raises(RuntimeError, match="destroyed"):
            sandbox.attach("m-1")

    def test_attach_wraps_not_found(self) -> None:
        client = MagicMock()
        client.machines.get.side_effect = NotFoundError("VM not found")
        sandbox = _make_boxd_sandbox(client=client)
        with pytest.raises(RuntimeError, match="Failed to attach"):
            sandbox.attach("m-missing")

    def test_restore_creates_machine_from_snapshot_in_its_region(
        self,
    ) -> None:
        client = MagicMock()
        client.machines.create.return_value = _machine("m-restored")
        sandbox = _make_boxd_sandbox(
            client=client, config=BoxdSandboxConfig(region="nyc", vcpu=4)
        )
        snapshot = SandboxSnapshot(
            sandbox_id=sandbox.id,
            ref="zenml-sandbox-abc",
            metadata={"region": "fra"},
        )
        session = sandbox.restore(snapshot)
        assert session.id == "m-restored"
        kwargs = client.machines.create.call_args.kwargs
        assert kwargs["from_snapshot"] == "zenml-sandbox-abc"
        assert kwargs["region"] == "fra"
        assert kwargs["isolated"] is True
        assert "vcpu" not in kwargs

    def test_restore_rejects_snapshot_of_other_component(self) -> None:
        sandbox = _make_boxd_sandbox()
        snapshot = SandboxSnapshot(sandbox_id=uuid4(), ref="x")
        with pytest.raises(ValueError, match="different sandbox"):
            sandbox.restore(snapshot)

    def test_restore_wraps_errors(self) -> None:
        client = MagicMock()
        client.machines.create.side_effect = NotFoundError("no snapshot")
        sandbox = _make_boxd_sandbox(client=client)
        snapshot = SandboxSnapshot(sandbox_id=sandbox.id, ref="gone")
        with pytest.raises(RuntimeError, match="Failed to restore"):
            sandbox.restore(snapshot)

    def test_client_uses_configured_api_key(self, mocker: Any) -> None:
        boxd_cls = mocker.patch(
            "zenml.integrations.boxd.sandboxes.boxd_sandbox.Boxd"
        )
        sandbox = _make_boxd_sandbox(
            config=BoxdSandboxConfig(api_key="secret-key")
        )
        sandbox._boxd_client = None
        assert sandbox._get_client() is sandbox._get_client()
        boxd_cls.assert_called_once_with(api_key="secret-key")

    def test_client_falls_back_to_environment(self, mocker: Any) -> None:
        boxd_cls = mocker.patch(
            "zenml.integrations.boxd.sandboxes.boxd_sandbox.Boxd"
        )
        sandbox = _make_boxd_sandbox()
        sandbox._boxd_client = None
        sandbox._get_client()
        boxd_cls.assert_called_once_with(api_key=None)


class TestBoxdSandboxFlavor:
    def test_flavor_wiring(self) -> None:
        flavor = BoxdSandboxFlavor()
        assert flavor.name == "boxd"
        assert flavor.type == StackComponentType.SANDBOX
        assert flavor.config_class is BoxdSandboxConfig
        assert flavor.implementation_class is BoxdSandbox

    def test_api_key_is_a_secret_field(self) -> None:
        field = BoxdSandboxConfig.model_fields["api_key"]
        assert secret_utils.is_secret_field(field)

    def test_settings_fields_exist_on_config(self) -> None:
        config_fields = set(BoxdSandboxConfig.model_fields)
        assert set(BoxdSandboxSettings.model_fields) <= config_fields

    def test_config_is_remote(self) -> None:
        assert BoxdSandboxConfig().is_remote is True
