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
"""Tests for the Kubernetes sandbox."""

import json
import queue
import socket
import ssl
import struct
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
    TypeVar,
)
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from kubernetes import client as k8s_client
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import ws_client
from websocket import (
    ABNF,
    STATUS_NORMAL,
    WebSocket,
    WebSocketBadStatusException,
)

from zenml.integrations.kubernetes import kube_utils
from zenml.integrations.kubernetes.flavors import (
    KubernetesSandboxOwner,
    KubernetesSandboxSettings,
)
from zenml.integrations.kubernetes.sandboxes import kubernetes_sandbox
from zenml.integrations.kubernetes.sandboxes.kubernetes_sandbox import (
    KubernetesSandbox,
    KubernetesSandboxProcess,
    KubernetesSandboxSession,
)
from zenml.sandboxes.process import SandboxExecError


def _build_script(
    command,
    cwd: Optional[str] = None,
    env=None,
) -> str:
    shell_command = KubernetesSandboxSession._build_shell_command(
        command, cwd, env
    )
    assert shell_command[:2] == ["/bin/sh", "-c"]
    return shell_command[2]


def test_build_shell_command_quotes_list_commands() -> None:
    """Test that list commands are quoted argv-style."""
    assert _build_script(["echo", "hello world"]) == "echo 'hello world'"


def test_build_shell_command_passes_string_commands_through() -> None:
    """Test that string commands are passed through unmodified."""
    assert _build_script("echo $HOME && ls") == "echo $HOME && ls"


def test_build_shell_command_cwd_uses_brace_group() -> None:
    """Test that the cwd guard wraps the whole command in a brace group."""
    assert _build_script("ls", cwd="/work") == "cd /work && { ls\n}"


def test_build_shell_command_cwd_guard_covers_raw_separators() -> None:
    """Test that raw `;` commands stay inside the cwd guard."""
    assert _build_script("a; b", cwd="/work") == "cd /work && { a; b\n}"


def test_build_shell_command_cwd_guard_survives_trailing_comment() -> None:
    """Test that a trailing comment does not swallow the group close."""
    assert (
        _build_script("ls # comment", cwd="/work")
        == "cd /work && { ls # comment\n}"
    )


def test_build_shell_command_prefixes_env_exports() -> None:
    """Test that env vars are prepended as export statements."""
    assert (
        _build_script("env", env={"FOO": "bar baz"})
        == "export FOO='bar baz'; env"
    )


def test_build_shell_command_env_inside_cwd_guard() -> None:
    """Test that env exports are placed inside the cwd guard."""
    assert (
        _build_script("env", cwd="/work", env={"FOO": "bar baz"})
        == "cd /work && { export FOO='bar baz'; env\n}"
    )


def test_build_shell_command_rejects_invalid_env_keys() -> None:
    """Test that non-identifier env keys raise instead of being injected."""
    with pytest.raises(ValueError, match="Invalid environment variable"):
        _build_script("x", env={"A; whoami #": "v"})


def test_split_lines_with_buffer_keeps_trailing_partial_line() -> None:
    """Test that incomplete trailing lines are kept in the buffer."""
    lines, buffer = kubernetes_sandbox._split_lines_with_buffer(
        chunk="a\nb\nc", buffer=""
    )
    assert lines == ["a\n", "b\n"]
    assert buffer == "c"

    lines, buffer = kubernetes_sandbox._split_lines_with_buffer(
        chunk="d\n", buffer=buffer
    )
    assert lines == ["cd\n"]
    assert buffer == ""


def _exec_websocket_client(websocket: WebSocket) -> ws_client.WSClient:
    """Exec websocket client of the Kubernetes client around a websocket."""
    with patch.object(ws_client, "create_websocket", return_value=websocket):
        return ws_client.WSClient(
            k8s_client.Configuration(), "wss://unused", None, True
        )


def _closed_websocket_client() -> ws_client.WSClient:
    """Exec websocket client whose stream is already closed."""
    websocket_client = _exec_websocket_client(WebSocket())
    websocket_client.close()
    return websocket_client


def test_enqueue_line_drops_oldest_past_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the stream queues drop the oldest lines past the cap."""
    monkeypatch.setattr(kubernetes_sandbox, "_STREAM_BUFFER_MAX_LINES", 3)
    process = KubernetesSandboxProcess(
        session=MagicMock(),
        websocket_client=_closed_websocket_client(),
        started_at=0.0,
    )

    q: "queue.Queue[object]" = queue.Queue()
    for i in range(5):
        process._enqueue_line(q, f"line-{i}\n")

    assert [q.get_nowait() for _ in range(q.qsize())] == [
        "line-2\n",
        "line-3\n",
        "line-4\n",
    ]


def _session_pod(
    session_id: str,
    component_id: str,
    phase: str = "Running",
) -> k8s_client.V1Pod:
    return k8s_client.V1Pod(
        metadata=k8s_client.V1ObjectMeta(
            name=f"zenml-sandbox-{session_id}",
            labels={
                "zenml-sandbox-id": kube_utils.sanitize_label_value(
                    session_id
                ),
                "zenml-sandbox-component-id": (
                    kube_utils.sanitize_label_value(component_id)
                ),
            },
        ),
        status=k8s_client.V1PodStatus(phase=phase),
    )


def _make_sandbox(pods: List[k8s_client.V1Pod]) -> MagicMock:
    sandbox = MagicMock()
    sandbox.id = uuid4()
    sandbox.config.kubernetes_namespace = "zenml"
    sandbox.config.api_request_timeout = None
    sandbox.config.max_api_retries = 3
    sandbox.core_api.list_namespaced_pod.return_value = k8s_client.V1PodList(
        items=pods
    )
    return sandbox


def test_attach_returns_session_for_running_pod() -> None:
    """Test that attach returns a session handle for a running pod."""
    sandbox = _make_sandbox([])
    sandbox.core_api.list_namespaced_pod.return_value = k8s_client.V1PodList(
        items=[_session_pod("k8s-abc", str(sandbox.id))]
    )

    session = KubernetesSandbox.attach(sandbox, "k8s-abc")

    assert isinstance(session, KubernetesSandboxSession)
    assert session.id == "k8s-abc"
    assert session._pod_name == "zenml-sandbox-k8s-abc"
    assert session._namespace == "zenml"


def test_attach_fails_without_pod() -> None:
    """Test that attach fails when no pod exists for the session."""
    sandbox = _make_sandbox([])

    with pytest.raises(RuntimeError, match="No sandbox pod found"):
        KubernetesSandbox.attach(sandbox, "k8s-abc")


def test_attach_fails_for_other_component() -> None:
    """Test that attach rejects pods of a different sandbox component."""
    sandbox = _make_sandbox([_session_pod("k8s-abc", str(uuid4()))])

    with pytest.raises(RuntimeError, match="different sandbox component"):
        KubernetesSandbox.attach(sandbox, "k8s-abc")


def test_attach_fails_for_non_running_pod() -> None:
    """Test that attach rejects pods that are not running."""
    sandbox = _make_sandbox([])
    sandbox.core_api.list_namespaced_pod.return_value = k8s_client.V1PodList(
        items=[_session_pod("k8s-abc", str(sandbox.id), phase="Pending")]
    )

    with pytest.raises(RuntimeError, match="is not running"):
        KubernetesSandbox.attach(sandbox, "k8s-abc")


def _make_session(
    sandbox: Optional[MagicMock] = None,
) -> KubernetesSandboxSession:
    if sandbox is None:
        sandbox = _make_sandbox([])
        sandbox.connector_has_expired.return_value = False
        sandbox.build_kube_client.side_effect = lambda: MagicMock()

    return KubernetesSandboxSession(
        id="k8s-abc",
        pod_name="zenml-sandbox-k8s-abc",
        namespace="zenml",
        parent=sandbox,
    )


def test_sessions_do_not_share_api_clients() -> None:
    """Test that each session builds its own private API client."""
    sandbox = _make_sandbox([])
    sandbox.connector_has_expired.return_value = False
    sandbox.build_kube_client.side_effect = lambda: MagicMock()
    first = _make_session(sandbox)
    second = _make_session(sandbox)

    assert (
        first._get_core_api().api_client
        is not second._get_core_api().api_client
    )


def test_session_caches_api_client_until_connector_expires() -> None:
    """Test that the session client is rebuilt once the connector expires."""
    session = _make_session()
    sandbox = session._parent

    core_api = session._get_core_api()
    assert session._get_core_api() is core_api

    sandbox.connector_has_expired.return_value = True
    assert session._get_core_api() is not core_api


def test_upload_file_rejects_oversized_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that uploads larger than the upload limit are rejected."""
    monkeypatch.setattr(kubernetes_sandbox, "_FILE_UPLOAD_MAX_BYTES", 4)
    local_file = tmp_path / "payload.bin"
    local_file.write_bytes(b"12345")
    session = _make_session()

    with pytest.raises(ValueError, match="upload limit"):
        session._upload_file(str(local_file), "/remote/payload.bin")


_T = TypeVar("_T")


@pytest.fixture(scope="module")
def tls_contexts(
    tmp_path_factory: pytest.TempPathFactory,
) -> Tuple[ssl.SSLContext, ssl.SSLContext]:
    """Server and client TLS contexts sharing a throwaway certificate."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )

    directory = tmp_path_factory.mktemp("tls")
    cert_file = directory / "cert.pem"
    key_file = directory / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_file, key_file)
    client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_context.load_verify_locations(cert_file)
    return server_context, client_context


@pytest.fixture
def exec_stream(
    tls_contexts: Tuple[ssl.SSLContext, ssl.SSLContext],
) -> Iterator[Tuple[ssl.SSLSocket, ws_client.WSClient]]:
    """An API server socket and an exec websocket client connected over TLS."""
    server_context, client_context = tls_contexts
    server_raw, client_raw = socket.socketpair()
    with ThreadPoolExecutor(max_workers=1) as pool:
        server_handshake = pool.submit(
            server_context.wrap_socket, server_raw, server_side=True
        )
        client = client_context.wrap_socket(
            client_raw, server_hostname="localhost"
        )
        server = server_handshake.result(timeout=10)
    server.settimeout(10)

    websocket = WebSocket()
    websocket.sock = client
    websocket.connected = True
    yield server, _exec_websocket_client(websocket)

    server.close()
    client.close()


def _server_frame(opcode: int, payload: bytes) -> bytes:
    """Encode an unmasked websocket frame, as servers send them."""
    # Positional: websocket-client 1.0 renamed the `mask` argument.
    return ABNF(1, 0, 0, 0, opcode, 0, payload).format()


def _channel_frame(channel: int, data: str) -> bytes:
    """Encode an exec channel frame."""
    return _server_frame(ABNF.OPCODE_BINARY, bytes([channel]) + data.encode())


def _send_exec_stream(
    server: ssl.SSLSocket,
    output_frames: List[bytes],
    exit_code: int = 0,
    one_record: bool = True,
) -> None:
    """Send exec output followed by the status and close that end a stream.

    The frames go out in one TLS record, or one record at a time with pauses.
    """
    if exit_code == 0:
        status: Dict[str, Any] = {"metadata": {}, "status": "Success"}
    else:
        status = {
            "metadata": {},
            "status": "Failure",
            "reason": "NonZeroExitCode",
            "details": {
                "causes": [{"reason": "ExitCode", "message": str(exit_code)}]
            },
        }
    frames = [
        *output_frames,
        _channel_frame(ws_client.ERROR_CHANNEL, json.dumps(status)),
        _server_frame(ABNF.OPCODE_CLOSE, struct.pack("!H", STATUS_NORMAL)),
    ]
    if one_record:
        server.sendall(b"".join(frames))
        return

    def send_separately() -> None:
        for frame in frames:
            time.sleep(0.02)
            server.sendall(frame)

    threading.Thread(target=send_separately, daemon=True).start()


def _call_with_timeout(function: Callable[[], _T], timeout: float = 10) -> _T:
    """Call a function in a daemon thread so that a hang fails the test."""
    future: "Future[_T]" = Future()

    def run() -> None:
        try:
            future.set_result(function())
        except BaseException as e:  # noqa: BLE001
            future.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    try:
        return future.result(timeout=timeout)
    except FuturesTimeoutError:
        pytest.fail(f"Exec stream did not finish within {timeout} seconds.")


def _passthrough_session() -> MagicMock:
    session = MagicMock()
    session._wrap_stream.side_effect = lambda stream, log_level: stream
    return session


@pytest.mark.parametrize("exit_code", [0, 3])
@pytest.mark.parametrize(
    "one_record",
    [True, False],
    ids=["one-tls-record", "separate-tls-records"],
)
def test_exec_collects_output_however_frames_are_packed(
    exec_stream: Tuple[ssl.SSLSocket, ws_client.WSClient],
    monkeypatch: pytest.MonkeyPatch,
    one_record: bool,
    exit_code: int,
) -> None:
    """Test that exec output, exit code and close arrive in any TLS framing.

    Proxies such as the GKE DNS-based control plane endpoint send the last
    frames of a stream in one TLS record. The frames after the first then
    sit decrypted in the TLS buffer, invisible to polling the socket.
    """
    monkeypatch.setattr(kubernetes_sandbox, "_STREAM_POLL_INTERVAL", 0.01)
    server, websocket_client = exec_stream
    process = KubernetesSandboxProcess(
        session=_passthrough_session(),
        websocket_client=websocket_client,
        started_at=0.0,
    )

    _send_exec_stream(
        server,
        [
            _channel_frame(ws_client.STDOUT_CHANNEL, "line 1\nline "),
            _channel_frame(ws_client.STDERR_CHANNEL, "warning\n"),
            _channel_frame(ws_client.STDOUT_CHANNEL, "2\n"),
        ],
        exit_code=exit_code,
        one_record=one_record,
    )
    output = _call_with_timeout(process.collect)

    assert output.stdout == "line 1\nline 2\n"
    assert output.stderr == "warning\n"
    assert output.exit_code == exit_code
    # The client answers the close frame, so the server can end the stream.
    assert server.recv(1)[0] & 0x0F == ABNF.OPCODE_CLOSE


def test_collect_exec_output_joins_chunks(
    exec_stream: Tuple[ssl.SSLSocket, ws_client.WSClient],
) -> None:
    """Test that file transfer output chunks are joined into the stdout."""
    server, websocket_client = exec_stream
    _send_exec_stream(
        server,
        [
            _channel_frame(ws_client.STDOUT_CHANNEL, "abc"),
            _channel_frame(ws_client.STDOUT_CHANNEL, "def"),
        ],
    )

    output = _call_with_timeout(
        lambda: KubernetesSandboxSession._collect_exec_output(websocket_client)
    )

    assert output == "abcdef"


def test_collect_exec_output_raises_on_failure(
    exec_stream: Tuple[ssl.SSLSocket, ws_client.WSClient],
) -> None:
    """Test that a failed file transfer raises with the command's stderr."""
    server, websocket_client = exec_stream
    _send_exec_stream(
        server,
        [
            _channel_frame(
                ws_client.STDERR_CHANNEL, "base64: /missing: No such file\n"
            )
        ],
        exit_code=1,
    )

    with pytest.raises(SandboxExecError, match="No such file"):
        _call_with_timeout(
            lambda: KubernetesSandboxSession._collect_exec_output(
                websocket_client
            )
        )


def test_exec_stream_reader_stops_on_closed_stream() -> None:
    """Test that a stream closed before it is read yields nothing."""
    reader = kubernetes_sandbox._ExecStreamReader(_closed_websocket_client())

    assert list(reader.iter_chunks()) == []
    assert reader.exit_code is None


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        ('{"metadata": {}, "status": "Success"}', 0),
        (
            '{"status": "Failure", "details": {"causes": '
            '[{"reason": "ExitCode", "message": "42"}]}}',
            42,
        ),
        ('{"status": "Failure", "reason": "InternalError"}', None),
        ("not json", None),
        ("", None),
    ],
)
def test_exec_stream_reader_exit_code(
    status: str, exit_code: Optional[int]
) -> None:
    """Test reading the exit code from the exec status."""
    reader = kubernetes_sandbox._ExecStreamReader(_closed_websocket_client())
    reader._status = status

    assert reader.exit_code == exit_code


def _handshake_error(cause: BaseException) -> ApiException:
    """Build the error the Kubernetes client raises for a failed handshake."""
    error = ApiException(status=0, reason=str(cause))
    error.__context__ = cause
    return error


def _bad_status(status_code: int) -> WebSocketBadStatusException:
    # A format string, because websocket-client < 1.0 interpolates the status
    # into the message itself.
    return WebSocketBadStatusException("Handshake status %d %s", status_code)


@pytest.fixture
def sleep(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the retry backoff sleep with a mock."""
    sleep = MagicMock()
    monkeypatch.setattr(kubernetes_sandbox.time, "sleep", sleep)
    return sleep


@pytest.mark.parametrize(
    "cause",
    [_bad_status(503), ConnectionRefusedError("refused")],
    ids=["unavailable", "connection-refused"],
)
def test_open_exec_stream_retries_transient_handshake_failures(
    cause: BaseException,
    sleep: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that transient exec handshake failures are retried with backoff."""
    websocket_client = MagicMock()
    stream = MagicMock(
        side_effect=[
            _handshake_error(cause),
            _handshake_error(cause),
            websocket_client,
        ]
    )
    monkeypatch.setattr(kubernetes_sandbox, "k8s_stream", stream)

    assert _make_session()._open_exec_stream(["true"]) is websocket_client
    first_delay, second_delay = (call.args[0] for call in sleep.call_args_list)
    assert 0.5 <= first_delay <= 1.0
    assert 1.0 <= second_delay <= 2.0


@pytest.mark.parametrize(
    "error, calls",
    [
        (_handshake_error(_bad_status(503)), 4),
        (_handshake_error(_bad_status(504)), 1),
        (_handshake_error(_bad_status(403)), 1),
        (RuntimeError("unexpected"), 1),
    ],
    ids=["retries-exhausted", "gateway-timeout", "forbidden", "unknown"],
)
def test_open_exec_stream_raises_once_retries_do_not_apply(
    error: Exception,
    calls: int,
    sleep: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that exec handshakes fail when retries are exhausted or unsafe."""
    stream = MagicMock(side_effect=error)
    monkeypatch.setattr(kubernetes_sandbox, "k8s_stream", stream)

    with pytest.raises(SandboxExecError, match="failed to launch"):
        _make_session()._open_exec_stream(["true"])

    assert stream.call_count == calls
    assert sleep.call_count == calls - 1


_STEP_POD_NAME = "step-pod"
_STEP_JOB_REFERENCE = k8s_client.V1OwnerReference(
    api_version="batch/v1",
    kind="Job",
    name="step-job",
    uid="job-uid",
    controller=True,
)


def _step_pod(
    owner_references: Optional[List[k8s_client.V1OwnerReference]] = None,
) -> k8s_client.V1Pod:
    return k8s_client.V1Pod(
        metadata=k8s_client.V1ObjectMeta(
            name=_STEP_POD_NAME,
            uid="pod-uid",
            owner_references=owner_references,
        )
    )


@pytest.fixture
def step_pod_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend to run inside the step pod."""
    monkeypatch.setattr(
        kubernetes_sandbox.socket, "gethostname", lambda: _STEP_POD_NAME
    )


def _resolve_owner_references(
    owner: KubernetesSandboxOwner,
    step_pod: Optional[k8s_client.V1Pod],
    monkeypatch: pytest.MonkeyPatch,
) -> Optional[List[k8s_client.V1OwnerReference]]:
    get_pod = MagicMock(return_value=step_pod)
    monkeypatch.setattr(kube_utils, "get_pod", get_pod)
    references = KubernetesSandbox._resolve_owner_references(
        _make_sandbox([]),
        KubernetesSandboxSettings(owner=owner),
    )
    if owner != KubernetesSandboxOwner.NONE:
        assert get_pod.call_args.kwargs["pod_name"] == _STEP_POD_NAME
        assert get_pod.call_args.kwargs["namespace"] == "zenml"
    return references


def test_no_owner_skips_step_pod_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that unowned sessions do not look up the step pod."""
    get_pod = MagicMock()
    monkeypatch.setattr(kube_utils, "get_pod", get_pod)

    assert (
        KubernetesSandbox._resolve_owner_references(
            _make_sandbox([]), KubernetesSandboxSettings()
        )
        is None
    )
    get_pod.assert_not_called()


@pytest.mark.usefixtures("step_pod_hostname")
def test_pod_owner_references_step_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the pod owner references the pod running the step."""
    (reference,) = _resolve_owner_references(
        KubernetesSandboxOwner.POD,
        _step_pod([_STEP_JOB_REFERENCE]),
        monkeypatch,
    )

    assert (
        reference.api_version,
        reference.kind,
        reference.name,
        reference.uid,
    ) == ("v1", "Pod", _STEP_POD_NAME, "pod-uid")
    assert reference.controller is False
    assert reference.block_owner_deletion is False


@pytest.mark.usefixtures("step_pod_hostname")
def test_job_owner_references_job_of_step_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the job owner references the Job owning the step pod."""
    (reference,) = _resolve_owner_references(
        KubernetesSandboxOwner.JOB,
        _step_pod([_STEP_JOB_REFERENCE]),
        monkeypatch,
    )

    assert (
        reference.api_version,
        reference.kind,
        reference.name,
        reference.uid,
    ) == ("batch/v1", "Job", "step-job", "job-uid")
    # The Job controls the step pod, but must not claim the sandbox pod.
    assert reference.controller is False
    assert reference.block_owner_deletion is False
    assert _STEP_JOB_REFERENCE.controller is True


@pytest.mark.usefixtures("step_pod_hostname")
def test_job_owner_requires_step_pod_owned_by_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the job owner fails for step pods without a Job."""
    with pytest.raises(RuntimeError, match="not owned by a Job"):
        _resolve_owner_references(
            KubernetesSandboxOwner.JOB, _step_pod(), monkeypatch
        )


@pytest.mark.usefixtures("step_pod_hostname")
def test_owner_requires_step_pod_in_sandbox_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that owners fail if the step pod is not in the namespace."""
    with pytest.raises(RuntimeError, match="was not found in the sandbox"):
        _resolve_owner_references(
            KubernetesSandboxOwner.POD, None, monkeypatch
        )


@pytest.mark.usefixtures("step_pod_hostname")
def test_create_session_sets_owner_references_on_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the session pod is created with its owner reference."""
    sandbox = _make_sandbox([])
    sandbox.resolve_settings.return_value = KubernetesSandboxSettings(
        owner=KubernetesSandboxOwner.JOB
    )
    sandbox._resolve_session_environment.return_value = {}
    sandbox._resolve_owner_references.side_effect = lambda settings: (
        KubernetesSandbox._resolve_owner_references(sandbox, settings)
    )
    monkeypatch.setattr(
        kube_utils,
        "get_pod",
        MagicMock(return_value=_step_pod([_STEP_JOB_REFERENCE])),
    )
    create_pod = MagicMock()
    monkeypatch.setattr(kube_utils, "create_pod", create_pod)
    monkeypatch.setattr(kube_utils, "wait_pod", MagicMock())

    session = KubernetesSandbox.create_session(sandbox)

    manifest = create_pod.call_args.kwargs["pod_manifest"]
    assert [
        (reference.kind, reference.name)
        for reference in manifest.metadata.owner_references
    ] == [("Job", "step-job")]
    assert isinstance(session, KubernetesSandboxSession)
    assert session._pod_name == manifest.metadata.name
