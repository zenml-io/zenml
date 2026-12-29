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
"""boxd sandbox flavor implementation."""

import codecs
import logging
import os
import queue
import threading
import time
from threading import Lock
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Protocol,
    Tuple,
    Type,
    Union,
    cast,
)
from uuid import uuid4

from boxd import Boxd
from boxd.errors import (
    ConflictError,
    MachineAgentOutdatedError,
    NotFoundError,
)

from zenml.config.base_settings import BaseSettings
from zenml.integrations.boxd.flavors import (
    BoxdSandboxConfig,
    BoxdSandboxSettings,
)
from zenml.logger import get_logger
from zenml.sandboxes import (
    BaseSandbox,
    BaseSandboxSettings,
    SandboxExecError,
    SandboxProcess,
    SandboxSession,
    SandboxSnapshot,
)
from zenml.steps.step_context import StepContext

if TYPE_CHECKING:
    from boxd import OutputChunk
    from boxd.models import Machine

logger = get_logger(__name__)

_COMPONENT_ID_LABEL = "zenml-sandbox-component-id"
_RUN_ID_LABEL = "run_id"
_STEP_RUN_ID_LABEL = "step_run_id"

# Upper bound for a new machine to boot and answer its first command.
_READY_TIMEOUT_SECONDS = 180.0

# Upper bound for a new snapshot to be saved and restorable.
_SNAPSHOT_READY_TIMEOUT_SECONDS = 600.0
_SNAPSHOT_POLL_INTERVAL_SECONDS = 0.5
_SNAPSHOT_MAX_POLL_INTERVAL_SECONDS = 5.0

# Exit code reported for a command stopped with `kill()`: the remote
# process group is terminated, as a shell reports for SIGKILL.
_KILLED_EXIT_CODE = 137

# Machine states in which a session can no longer run commands.
_GONE_STATES = {"destroyed", "failed"}

_STREAM_END = object()

# Lines buffered per stream before the oldest undrained ones are dropped.
_STREAM_BUFFER_MAX_LINES = 100_000

# Bytes per chunk when streaming files to and from a machine.
_FILE_CHUNK_BYTES = 1024 * 1024


class _ExecStream(Protocol):
    """The part of the boxd SDK's `ExecStream` that a process uses."""

    @property
    def exit_code(self) -> Optional[int]:
        """Exit code of the command, set once the stream is exhausted."""

    def iter_chunks(self) -> Iterator["OutputChunk"]:
        """Iterate the command's output, tagged with its stream.

        Returns:
            An iterator over output chunks.
        """

    def close(self) -> None:
        """Cancel the call, terminating the command's process group."""


def _is_stopped_machine_refusal(error: BaseException) -> bool:
    """Whether an exec error is boxd refusing a command on a stopped machine.

    boxd answers an exec on a stopped machine with a failed-precondition
    conflict before the command starts. Other conflicts, such as an outdated
    machine agent, must not be mistaken for it.

    Args:
        error: The error raised by the exec stream.

    Returns:
        Whether the error is the stopped-machine refusal.
    """
    return (
        isinstance(error, ConflictError)
        and not isinstance(error, MachineAgentOutdatedError)
        and error.code == "failed_precondition"
        and "stopped" in str(error)
    )


def _exec_failure_message(error: BaseException) -> str:
    """Message for a command whose exec stream failed.

    Args:
        error: The error the exec stream ended with.

    Returns:
        The message.
    """
    return (
        f"boxd exec failed ({type(error).__name__}): {error}. If the command "
        "had started, it may have run in part or in full."
    )


def _split_lines(text: str, buffer: str) -> Tuple[List[str], str]:
    """Split decoded output into complete lines and a trailing remainder.

    Args:
        text: Newly decoded output.
        buffer: Incomplete line left over from earlier output.

    Returns:
        The complete lines (each with its trailing newline) and the new
        remainder.
    """
    lines = (buffer + text).split("\n")
    remainder = lines.pop()
    return [line + "\n" for line in lines], remainder


class BoxdSandboxProcess(SandboxProcess):
    """Handle to a command running in a boxd sandbox machine.

    A background thread reads the command's output stream and splits it into
    separate stdout and stderr line queues, so both can be consumed
    independently and the stream never stalls on an unread pipe.
    """

    def __init__(
        self,
        session: "BoxdSandboxSession",
        open_stream: Callable[[], _ExecStream],
        started_at: float,
    ) -> None:
        """Start the command and the thread that reads its output.

        Args:
            session: The owning sandbox session.
            open_stream: Opens the exec stream that runs the command. Called
                again once if the machine was stopped and had to be started.
            started_at: The wall-clock time the process started.
        """
        super().__init__(session=session, started_at=started_at)
        self._boxd_session = session
        self._open_stream = open_stream
        self._lock = Lock()
        self._killed = False
        self._exit_code: Optional[int] = None
        self._error: Optional[BaseException] = None
        self._overflow_warned = False
        self._stdout_queue: "queue.Queue[object]" = queue.Queue()
        self._stderr_queue: "queue.Queue[object]" = queue.Queue()
        self._done = threading.Event()
        self._stream = open_stream()
        self._drain_thread = threading.Thread(
            target=self._drain,
            name=f"boxd-sandbox-process-{session.id}",
            daemon=True,
        )
        self._drain_thread.start()

    def _enqueue_line(self, q: "queue.Queue[object]", line: str) -> None:
        """Enqueue a stream line, dropping the oldest lines past the cap.

        Args:
            q: Target stream queue.
            line: Stream line to enqueue.
        """
        while q.qsize() >= _STREAM_BUFFER_MAX_LINES:
            try:
                q.get_nowait()
            except queue.Empty:
                break

            if not self._overflow_warned:
                self._overflow_warned = True
                logger.warning(
                    "boxd sandbox exec output exceeded the %d-line buffer, "
                    "oldest undrained lines are being dropped. Drain "
                    "process.stdout()/stderr() (or use collect()) to keep "
                    "full output.",
                    _STREAM_BUFFER_MAX_LINES,
                )

        q.put(line)

    def _restart_stream(self) -> bool:
        """Start the stopped machine and run the command again.

        Returns:
            Whether a new stream was opened. False if the process was killed
            while the machine was starting, or if the machine turned out not
            to be stopped.
        """
        if not self._boxd_session._start_machine_if_stopped():
            return False
        with self._lock:
            if self._killed:
                return False
            self._stream = self._open_stream()
            return True

    def _drain(self) -> None:
        """Read the exec stream and feed the stdout and stderr queues.

        Raises:
            Exception: Any exec stream error that is not a first refusal on
                a stopped machine. Caught here and reported by `wait()`.
        """
        decoders = {
            False: codecs.getincrementaldecoder("utf-8")(errors="replace"),
            True: codecs.getincrementaldecoder("utf-8")(errors="replace"),
        }
        buffers = {False: "", True: ""}
        queues = {False: self._stdout_queue, True: self._stderr_queue}
        received_output = False
        restarted = False
        try:
            while True:
                try:
                    for chunk in self._stream.iter_chunks():
                        received_output = True
                        text = decoders[chunk.is_stderr].decode(chunk.data)
                        lines, buffers[chunk.is_stderr] = _split_lines(
                            text, buffers[chunk.is_stderr]
                        )
                        for line in lines:
                            self._enqueue_line(queues[chunk.is_stderr], line)
                    break
                except Exception as e:
                    # boxd refuses a command on a stopped machine before it
                    # starts, so starting the machine and running it again
                    # cannot run it twice. Anything else may have run.
                    if (
                        received_output
                        or restarted
                        or self._killed
                        or not _is_stopped_machine_refusal(e)
                    ):
                        raise
                    restarted = True
                    if not self._restart_stream():
                        raise
            exit_code = self._stream.exit_code
            if exit_code is not None:
                self._exit_code = exit_code
            elif self._killed:
                self._exit_code = _KILLED_EXIT_CODE
            else:
                self._error = SandboxExecError(
                    "The boxd exec stream ended without an exit code."
                )
        except Exception as e:
            if self._killed:
                self._exit_code = _KILLED_EXIT_CODE
            else:
                logger.debug("boxd sandbox exec stream failed: %s", e)
                self._error = e
        finally:
            for is_stderr, decoder in decoders.items():
                rest = buffers[is_stderr] + decoder.decode(b"", final=True)
                if rest:
                    self._enqueue_line(queues[is_stderr], rest)
            self._stdout_queue.put(_STREAM_END)
            self._stderr_queue.put(_STREAM_END)
            self._done.set()

    @staticmethod
    def _iter_queue(q: "queue.Queue[object]") -> Iterator[str]:
        """Iterate queue items until the end sentinel is reached.

        The sentinel is put back, so a later reader of the same stream (for
        example `collect()` after `stdout()`) ends instead of blocking.

        Args:
            q: Queue of stream line items.

        Yields:
            Stream lines.
        """
        while True:
            item = q.get()
            if item is _STREAM_END:
                q.put(_STREAM_END)
                break
            yield cast(str, item)

    def stdout(self) -> Iterator[str]:
        """Stdout line iterator.

        Returns:
            Stdout line iterator.
        """
        return self._session._wrap_stream(
            self._iter_queue(self._stdout_queue), log_level=logging.INFO
        )

    def stderr(self) -> Iterator[str]:
        """Stderr line iterator.

        Returns:
            Stderr line iterator.
        """
        return self._session._wrap_stream(
            self._iter_queue(self._stderr_queue), log_level=logging.ERROR
        )

    def wait(self, timeout: Optional[float] = None) -> int:
        """Wait for the command to exit.

        Args:
            timeout: Maximum seconds to wait.

        Raises:
            TimeoutError: If the command is still running after `timeout`
                seconds.
            SandboxExecError: If the command could not be run or its output
                stream failed.

        Returns:
            The exit code.
        """
        if not self._done.wait(timeout):
            raise TimeoutError(
                f"boxd command did not exit within {timeout} seconds."
            )
        if self._error is not None:
            raise SandboxExecError(
                _exec_failure_message(self._error)
            ) from self._error
        assert self._exit_code is not None
        return self._exit_code

    def kill(self) -> None:
        """Stop the command.

        Closes the exec stream, which terminates the command's whole process
        group in the machine. Other commands in the session keep running.
        """
        with self._lock:
            if self._done.is_set():
                return
            self._killed = True
            stream = self._stream
        try:
            stream.close()
        except Exception as e:
            logger.warning(
                "boxd sandbox kill() failed: %s. The command may still be "
                "running.",
                e,
                exc_info=True,
            )

    @property
    def exit_code(self) -> Optional[int]:
        """Exit code, or `None` if the command is still running.

        Raises:
            SandboxExecError: If the command could not be run or its output
                stream failed, so it has no exit code.

        Returns:
            The exit code or `None`.
        """
        if not self._done.is_set():
            return None
        if self._error is not None:
            raise SandboxExecError(
                _exec_failure_message(self._error)
            ) from self._error
        return self._exit_code


class BoxdSandboxSession(SandboxSession):
    """A sandbox session backed by one boxd machine."""

    def __init__(
        self,
        machine_id: str,
        *,
        parent: "BoxdSandbox",
        client: Boxd,
        environment: Optional[Dict[str, str]] = None,
        region: Optional[str] = None,
        destroy_on_exit: bool = False,
    ) -> None:
        """Initialize the session.

        Args:
            machine_id: ID of the running boxd machine. Also the session id.
            parent: The owning boxd sandbox component.
            client: boxd client used to reach the machine.
            environment: Session environment, set for every command.
            region: boxd region of the machine.
            destroy_on_exit: Whether to destroy the sandbox session when the
                session context manager exits.
        """
        self._client = client
        self._environment = dict(environment or {})
        self._region = region
        self._boxd_parent = parent
        # Serializes starting the machine between concurrent commands.
        self._start_lock = Lock()
        super().__init__(
            id=machine_id,
            parent=parent,
            destroy_on_exit=destroy_on_exit,
        )

    def _start_machine_if_stopped(self) -> bool:
        """Start the session's machine if it is stopped, and wait for it.

        Concurrent commands that all found the machine stopped start it only
        once: the others find it starting or running and just wait.

        Returns:
            Whether the machine is ready to run commands. False if it was
            deleted or failed.
        """
        with self._start_lock:
            status = self._client.machines.get(
                self.id, region=self._region
            ).status
            if status in _GONE_STATES:
                return False
            if status == "stopped":
                logger.info(
                    "Starting stopped boxd sandbox machine `%s`.", self.id
                )
                self._client.machines.start(self.id, region=self._region)
            self._client.machines.wait_until_ready(
                self.id, timeout=_READY_TIMEOUT_SECONDS, region=self._region
            )
            return True

    def _exec(
        self,
        command: Union[str, List[str]],
        *,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> SandboxProcess:
        """Start a command in the machine.

        Args:
            command: Command to run. A string runs as a `/bin/sh -c` command
                line; a list is quoted argv-style.
            cwd: Working directory inside the machine.
            env: Per-exec env vars, on top of the session environment.

        Returns:
            A `BoxdSandboxProcess` for the running command.

        Raises:
            SandboxExecError: If the command could not be started.
        """
        self._log_command(command)
        exec_env = {**self._environment, **(env or {})}

        def open_stream() -> _ExecStream:
            stream: _ExecStream = self._client.machines.stream_exec(
                self.id,
                command=command,
                env=exec_env or None,
                cwd=cwd,
                close_stdin=True,
                region=self._region,
            )
            return stream

        started_at = time.time()
        try:
            return BoxdSandboxProcess(
                self, open_stream=open_stream, started_at=started_at
            )
        except Exception as e:
            raise SandboxExecError(
                f"boxd exec failed to launch ({type(e).__name__}): {e}"
            ) from e

    def _create_snapshot(self) -> SandboxSnapshot:
        """Snapshot the machine's disk and memory.

        The machine keeps running. A session restored from the snapshot
        starts with the same files, and with the processes that were running
        when the snapshot was taken.

        Returns:
            A `SandboxSnapshot` whose `ref` is the boxd snapshot name.
        """
        name = self._boxd_parent._new_resource_name()
        snapshot = self._client.snapshots.create(
            self.id, name, region=self._region
        )
        self._wait_for_snapshot(snapshot.id)
        return SandboxSnapshot(
            sandbox_id=self._parent.id,
            ref=snapshot.name,
            metadata={
                "snapshot_id": snapshot.id,
                "machine_id": self.id,
                "region": self._region,
            },
        )

    def _wait_for_snapshot(self, snapshot_id: str) -> None:
        """Wait until a new snapshot can be restored.

        Args:
            snapshot_id: ID of the snapshot.

        Raises:
            RuntimeError: If boxd reports that saving the snapshot failed.
            TimeoutError: If the snapshot is not ready in time.
        """
        deadline = time.monotonic() + _SNAPSHOT_READY_TIMEOUT_SECONDS
        interval = _SNAPSHOT_POLL_INTERVAL_SECONDS
        while True:
            snapshot = self._client.snapshots.get(
                snapshot_id,
                org=self._boxd_parent.config.org,
                region=self._region,
            )
            if snapshot.status == "ready":
                return
            if snapshot.status == "failed":
                raise RuntimeError(
                    f"boxd failed to save snapshot '{snapshot.name}'."
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"boxd snapshot '{snapshot.name}' was not ready within "
                    f"{_SNAPSHOT_READY_TIMEOUT_SECONDS:.0f} seconds (status "
                    f"'{snapshot.status}')."
                )
            time.sleep(interval)
            interval = min(interval * 2, _SNAPSHOT_MAX_POLL_INTERVAL_SECONDS)

    def fork(self, destroy_on_exit: bool = False) -> "BoxdSandboxSession":
        """Fork the machine into a new session.

        The fork is a live copy of this session's machine: its files, its
        memory and its running processes. Both sessions run on independently
        from then on.

        Args:
            destroy_on_exit: Whether to destroy the forked session when its
                context manager exits.

        Returns:
            A new session for the forked machine.
        """
        self._ensure_open()
        return self._boxd_parent._fork_session(
            self, destroy_on_exit=destroy_on_exit
        )

    def _upload_file(self, local_path: str, remote_path: str) -> None:
        """Stream a local file into the machine.

        Missing parent directories of `remote_path` are created.

        Args:
            local_path: Path to the file on the caller's machine.
            remote_path: Destination path inside the machine.
        """
        # Opened before the call, so a missing local file raises a plain
        # FileNotFoundError instead of failing inside the request stream.
        with open(local_path, "rb") as f:

            def chunks() -> Iterator[bytes]:
                while chunk := f.read(_FILE_CHUNK_BYTES):
                    yield chunk

            self._client.machines.fs.write(
                self.id, remote_path, chunks(), region=self._region
            )

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Stream a file from the machine to local storage.

        Args:
            remote_path: Source path inside the machine.
            local_path: Destination path on the caller's machine.
        """
        partial_path = f"{local_path}.partial"
        try:
            with open(partial_path, "wb") as f:
                for chunk in self._client.machines.fs.read_stream(
                    self.id, remote_path, region=self._region
                ):
                    f.write(chunk)
            os.replace(partial_path, local_path)
        finally:
            if os.path.exists(partial_path):
                os.remove(partial_path)

    def _close(self) -> None:
        """No-op: the machine keeps running until destroy() is called.

        An idle machine hibernates on its own, keeping its disk and memory.
        """

    def _destroy(self) -> None:
        """Delete the machine.

        A machine that is already gone is a successful no-op. Otherwise a
        failure propagates before the base `destroy()` closes the handle, so
        destroy() can be retried.

        Raises:
            RuntimeError: If boxd fails to delete the machine.
        """
        try:
            self._client.machines.delete(self.id, region=self._region)
        except NotFoundError:
            return
        except Exception as e:
            raise RuntimeError(
                f"Failed to delete boxd sandbox machine '{self.id}': {e}. "
                "It keeps its disk until it is deleted; retry destroy()."
            ) from e


class BoxdSandbox(BaseSandbox):
    """Sandbox flavor backed by boxd machines."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the boxd sandbox component.

        Args:
            *args: Forwarded to `StackComponent`.
            **kwargs: Forwarded to `StackComponent`.
        """
        super().__init__(*args, **kwargs)
        # Built lazily and shared by all sessions. The lock guards the build
        # against concurrent create_session calls.
        self._boxd_client: Optional[Boxd] = None
        self._boxd_client_lock = Lock()

    @property
    def config(self) -> BoxdSandboxConfig:
        """Typed config.

        Returns:
            The component's boxd-specific config.
        """
        return cast(BoxdSandboxConfig, self._config)

    @property
    def settings_class(self) -> Optional[Type["BaseSettings"]]:
        """Settings class.

        Returns:
            `BoxdSandboxSettings`.
        """
        return BoxdSandboxSettings

    def _get_client(self) -> Boxd:
        """Return the boxd client for this component.

        Returns:
            The cached boxd client.
        """
        if self._boxd_client is not None:
            return self._boxd_client
        with self._boxd_client_lock:
            if self._boxd_client is None:
                self._boxd_client = Boxd(api_key=self.config.api_key or None)
            return self._boxd_client

    def _new_resource_name(self) -> str:
        """Return a unique name for a new machine or snapshot.

        Returns:
            The name.
        """
        return f"{self.config.name_prefix}-{uuid4().hex[:12]}"

    def _machine_labels(self, settings: BoxdSandboxSettings) -> Dict[str, str]:
        """Labels for a new machine: user labels plus ZenML's own.

        Args:
            settings: The resolved sandbox settings.

        Returns:
            The machine labels.
        """
        labels = dict(settings.labels)
        labels[_COMPONENT_ID_LABEL] = str(self.id)
        if step_context := StepContext.get():
            labels[_RUN_ID_LABEL] = str(step_context.pipeline_run.id)
            labels[_STEP_RUN_ID_LABEL] = str(step_context.step_run.id)
        return labels

    def _provision(
        self,
        region: Optional[str],
        launch: Callable[[str], "Machine"],
    ) -> "Machine":
        """Create a machine under a new name and wait until it is ready.

        If anything fails after the call that creates the machine was sent,
        including a create the server carried out before the call failed and
        an interrupt during the wait, the machine is deleted: no session was
        handed out for it, so nothing else would ever clean it up.

        Args:
            region: boxd region of the machine.
            launch: Creates the machine with the given name.

        Returns:
            The ready machine.

        Raises:
            RuntimeError: If the machine could not be created or did not
                become ready.
            BaseException: An interrupt during setup, re-raised after the
                machine was deleted.
        """
        name = self._new_resource_name()
        machine: Optional["Machine"] = None
        try:
            machine = launch(name)
            self._get_client().machines.wait_until_ready(
                machine.id, timeout=_READY_TIMEOUT_SECONDS, region=region
            )
            return machine
        except BaseException as e:
            cleanup = self._delete_unready_machine(
                name, machine.id if machine else None, region
            )
            if not isinstance(e, Exception):
                raise
            raise RuntimeError(
                f"boxd sandbox machine '{machine.id if machine else name}' "
                f"could not be created or did not become ready "
                f"({type(e).__name__}): {e}. {cleanup}"
            ) from e

    def _delete_unready_machine(
        self, name: str, machine_id: Optional[str], region: Optional[str]
    ) -> str:
        """Delete a machine this component just failed to set up.

        Args:
            name: The name the machine was created with.
            machine_id: The machine id, if the create call returned one.
            region: boxd region of the machine.

        Returns:
            What happened to the machine, for the error message.
        """
        client = self._get_client()
        if machine_id is None:
            try:
                found = client.machines.get(name, region=region)
            except NotFoundError:
                return "No machine was left behind."
            except Exception:
                logger.debug(
                    "Failed to look up boxd machine `%s`.", name, exc_info=True
                )
                return f"Check the boxd console for a machine named '{name}'."
            if found.labels.get(_COMPONENT_ID_LABEL) != str(self.id):
                return (
                    f"A machine named '{name}' exists but was not created "
                    "by this component; it was left alone."
                )
            machine_id = found.id
        try:
            client.machines.delete(machine_id, region=region)
        except Exception:
            logger.debug(
                "Failed to delete boxd machine `%s`.",
                machine_id,
                exc_info=True,
            )
            return (
                f"Deleting machine '{machine_id}' failed; delete it from the "
                "boxd console."
            )
        return f"Machine '{machine_id}' was deleted."

    def _create_machine(
        self,
        settings: BoxdSandboxSettings,
        *,
        from_snapshot: Optional[str],
        region: Optional[str],
    ) -> "Machine":
        """Create a machine for a new session and wait until it is ready.

        Args:
            settings: The resolved sandbox settings.
            from_snapshot: Snapshot name to boot from, if any.
            region: boxd region to create the machine in.

        Returns:
            The ready machine.
        """
        kwargs: Dict[str, Any] = {
            "org": self.config.org,
            # Sandboxes run untrusted code: an isolated machine is not on the
            # organization's private network and holds no boxd credentials.
            "isolated": True,
            "labels": self._machine_labels(settings),
            "delete_after": settings.delete_after or None,
            "region": region,
        }
        if from_snapshot:
            kwargs["from_snapshot"] = from_snapshot
        else:
            kwargs["vcpu"] = settings.vcpu
            kwargs["memory"] = settings.memory
        client = self._get_client()
        return self._provision(
            region, lambda name: client.machines.create(name, **kwargs)
        )

    def create_session(
        self,
        settings: Optional[BaseSandboxSettings] = None,
        destroy_on_exit: bool = False,
    ) -> SandboxSession:
        """Create a new boxd machine and open a session on it.

        Args:
            settings: Optional per-call settings overrides.
            destroy_on_exit: Whether to destroy the sandbox session when the
                session context manager exits.

        Returns:
            A `BoxdSandboxSession` for the new machine.
        """
        settings = cast(BoxdSandboxSettings, self.resolve_settings(settings))
        machine = self._create_machine(
            settings,
            from_snapshot=settings.from_snapshot,
            region=settings.region,
        )
        return BoxdSandboxSession(
            machine.id,
            parent=self,
            client=self._get_client(),
            environment=self._resolve_session_environment(settings),
            region=settings.region,
            destroy_on_exit=destroy_on_exit,
        )

    def attach(self, session_id: str) -> SandboxSession:
        """Open a new session handle on an existing sandbox machine.

        A hibernated machine wakes on its first command; a stopped machine
        is started.

        Args:
            session_id: The boxd machine id of the session.

        Returns:
            A `BoxdSandboxSession` for the machine.

        Raises:
            RuntimeError: If the machine does not exist, was not created by
                this component, or can no longer run commands.
        """
        settings = cast(BoxdSandboxSettings, self.resolve_settings(None))
        client = self._get_client()
        try:
            machine = client.machines.get(session_id, region=settings.region)
        except Exception as e:
            raise RuntimeError(
                f"Failed to attach to boxd sandbox machine '{session_id}' "
                f"({type(e).__name__}): {e}"
            ) from e
        if machine.labels.get(_COMPONENT_ID_LABEL) != str(self.id):
            raise RuntimeError(
                f"boxd machine '{session_id}' was not created by sandbox "
                f"component '{self.name}'."
            )
        if machine.status in _GONE_STATES:
            raise RuntimeError(
                f"boxd sandbox machine '{session_id}' is {machine.status}; "
                "create a new session instead."
            )
        session = BoxdSandboxSession(
            machine.id,
            parent=self,
            client=client,
            environment=self._resolve_session_environment(settings),
            region=settings.region,
        )
        if machine.status == "stopped":
            try:
                ready = session._start_machine_if_stopped()
            except Exception as e:
                raise RuntimeError(
                    f"Failed to start boxd sandbox machine '{session_id}' "
                    f"({type(e).__name__}): {e}"
                ) from e
            if not ready:
                raise RuntimeError(
                    f"boxd sandbox machine '{session_id}' can no longer run "
                    "commands; create a new session instead."
                )
        return session

    def restore(self, snapshot: SandboxSnapshot) -> SandboxSession:
        """Create a new session from a snapshot.

        Args:
            snapshot: A `SandboxSnapshot` created by a session of this
                component.

        Returns:
            A new `BoxdSandboxSession` on a machine restored from the
            snapshot, with its files, memory and running processes.

        Raises:
            RuntimeError: If boxd cannot restore the snapshot.
        """
        self._validate_snapshot(snapshot)
        settings = cast(BoxdSandboxSettings, self.resolve_settings(None))
        region = snapshot.metadata.get("region") or settings.region
        try:
            machine = self._create_machine(
                settings, from_snapshot=snapshot.ref, region=region
            )
        except Exception as e:
            raise RuntimeError(
                f"Failed to restore boxd sandbox from snapshot "
                f"'{snapshot.ref}' ({type(e).__name__}): {e}"
            ) from e
        return BoxdSandboxSession(
            machine.id,
            parent=self,
            client=self._get_client(),
            environment=self._resolve_session_environment(settings),
            region=region,
        )

    def _fork_session(
        self, session: BoxdSandboxSession, *, destroy_on_exit: bool
    ) -> BoxdSandboxSession:
        """Fork a session's machine and open a session on the fork.

        Args:
            session: The session to fork.
            destroy_on_exit: Whether to destroy the forked session when its
                context manager exits.

        Returns:
            A session for the forked machine.
        """
        settings = cast(BoxdSandboxSettings, self.resolve_settings(None))
        region = session._region
        client = self._get_client()
        machine = self._provision(
            region,
            lambda name: client.machines.fork(
                session.id,
                name,
                isolated=True,
                labels=self._machine_labels(settings),
                # 0 gives the fork no timer; None would copy the source's.
                delete_after=settings.delete_after,
                region=region,
            ),
        )
        return BoxdSandboxSession(
            machine.id,
            parent=self,
            client=self._get_client(),
            environment=session._environment,
            region=region,
            destroy_on_exit=destroy_on_exit,
        )
