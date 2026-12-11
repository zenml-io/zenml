---
description: Running agent code in boxd machines.
---

# boxd Sandbox

[boxd](https://boxd.sh?ref=zenml) runs cloud VMs ("machines"): full Ubuntu 24.04 computers with a persistent disk. The boxd Sandbox flavor runs each [Sandbox](README.md) session in its own boxd machine, so an agent inside a step can `exec()` commands, stream output, move files, and come back to the same machine later. Snapshots and forks capture the whole machine, memory and running processes included, not only the filesystem.

### When to use it

Use the boxd Sandbox flavor when:

- Your agent needs a full Linux machine (systemd, Docker, a real kernel) rather than a container.
- You want a snapshot to bring back running processes, such as a dev server or a REPL, and not only files.
- You want to fork a running session to try several approaches from the same state.
- Sessions sit idle between agent turns: an idle machine hibernates on its own and wakes on the next command, with its memory intact.

### How to deploy it

1. Sign up at [boxd.sh](https://boxd.sh?ref=zenml) and create an API key in the boxd console, or with the boxd CLI:
   ```bash
   boxd auth keys create zenml
   ```
2. Install the ZenML boxd integration:
   ```bash
   zenml integration install boxd
   ```

### How to register the component

Store the API key in a ZenML secret and reference it from the component:

```bash
zenml secret create boxd --api_key=<YOUR_BOXD_API_KEY>

zenml sandbox register my-boxd-sandbox \
    --flavor=boxd \
    --api_key={{boxd.api_key}} \
    --region=fra
```

If you leave out `api_key`, the boxd SDK reads the `BOXD_API_KEY` environment variable of the step process.

Component-level `--env` and ZenML-stored `--secret` values are injected into your **step process** environment (where your agent framework runs), not into the sandbox machine. See the [Environment Variables docs](https://docs.zenml.io/concepts/environment-variables#configuring-environment-variables-on-stack-components). Env vars for code running *inside* the sandbox go through the `sandbox_environment` setting instead.

Then attach it to your stack:

```bash
zenml stack update --sandbox my-boxd-sandbox
```

### Settings reference

`BoxdSandboxSettings` (override on individual `@step` decorations):

| Field | Purpose |
|---|---|
| `sandbox_environment` | Env vars set for every command run in the session. |
| `from_snapshot` | Name of a boxd snapshot to boot new sessions from, for example a machine with your toolchain installed. Without it, sessions boot the default boxd image (Ubuntu 24.04 with Python, Node.js and Docker). |
| `vcpu` | vCPUs for a new machine: 1, 2, 4 or 8, with 4 GiB of memory per vCPU. Your organization's default size when unset. |
| `memory` | Memory for a new machine, matching the vCPU count, e.g. `"8G"`. |
| `region` | boxd region, e.g. `"fra"` or `"nyc"`. |
| `delete_after` | Lifetime of a machine in seconds: boxd deletes it this long after it is created, whatever it is doing. Defaults to `86400` (1 day) as a safety net for sessions that are never destroyed. `0` keeps the machine until `destroy()`. |
| `labels` | Extra labels for the machines, on top of the component, run and step run labels ZenML sets. |

`BoxdSandboxConfig` additionally holds the component-level fields set at registration time: `api_key`, `org` (defaults to the API key's organization) and `name_prefix` for the machines and snapshots the component creates (default `zenml-sandbox`).

Example:

```python
from zenml import step
from zenml.integrations.boxd.flavors import BoxdSandboxSettings

@step(
    settings={
        "sandbox.boxd": BoxdSandboxSettings(vcpu=4, memory="16G"),
    },
)
def agent_step(...): ...
```

Sandbox stdout/stderr automatically lands on the active step under a dedicated `sandbox:<session_id>` log source. See the [base sandbox docs](README.md#sandbox-logs) for the format.

### Using it from a step

```python
from zenml import step
from zenml.client import Client


@step
def agent_step(prompt: str) -> str:
    sandbox = Client().active_stack.sandbox
    session = sandbox.create_session()
    try:
        process = session.exec(["python3", "-c", "print(2 + 2)"])
        out = "".join(process.stdout())
        process.wait()
        return out
    finally:
        session.destroy()
```

A string command runs as a `/bin/sh -c` command line, so pipes, `&&` and `$VAR` work. A list is quoted argument by argument. Commands run as the user `boxd` with passwordless `sudo`, starting in `/home/boxd`.

The default image uses Ubuntu's system Python, which refuses a plain `pip install` outside a virtual environment. Set `sandbox_environment={"PIP_BREAK_SYSTEM_PACKAGES": "1"}` to let `pip install` put packages in the user's site directory, use `uv` (installed), or boot sessions `from_snapshot` with your packages already installed.

Call `session.destroy()` when you're done: it deletes the machine. `with sandbox.create_session(destroy_on_exit=True) as session:` does the same when the block ends. `session.close()` (and a plain `with sandbox.create_session() as session:` block) only releases the handle, so you can `attach()` to the machine later. A machine that is kept but idle hibernates on its own after a while, so it stops using CPU and memory, and the next command wakes it. The `delete_after` timer deletes it in the end.

### Snapshots, restore, and fork

boxd snapshots capture the machine's disk **and memory**. A session restored from a snapshot starts with the same files and with the processes that were running when the snapshot was taken.

```python
from zenml import load_artifact, save_artifact

snap = session.create_snapshot()              # SandboxSnapshot
save_artifact(snap, name="agent_checkpoint")

# later, possibly in a different pipeline run:
snap = load_artifact("agent_checkpoint")
session = stack.sandbox.restore(snap)         # a new machine from the snapshot
```

`create_snapshot()` returns once the snapshot can be restored; the original session keeps running. ZenML does not delete snapshots: remove the ones you no longer need in the boxd console.

`fork()` is specific to the boxd flavor. It copies a running session's machine, memory and processes included, into a new session, so an agent can try several paths from the same point:

```python
from zenml.integrations.boxd.sandboxes import BoxdSandboxSession

assert isinstance(session, BoxdSandboxSession)
branch = session.fork()
try:
    branch.exec("rm -rf build && make").wait()
finally:
    branch.destroy()
```

### Attach

`sandbox.attach(session_id)` opens a new handle on a machine that one of this component's sessions created. A hibernated machine wakes on the first command; a stopped machine is started first. Attaching to a machine created by another sandbox component, or to one that was deleted, raises an error. `attach()` looks in the component's `region`, so attach from a step with the same `region` setting as the one that created the session.

### Caveats

- Sandbox machines are always created **isolated**: they are not on your boxd organization's private network and hold no boxd credentials. They can reach the internet.
- `sandbox_environment` values are sent with every command and are **readable by code running in the session**. Treat them as visible to the agent.
- `process.kill()` stops the command's process group. Processes that leave the group, such as ones started with `setsid`, keep running, and so do other commands in the session. A killed command reports exit code `137`.
- `restore()` and `fork()` return a **new** session with a new id. Use `attach()` with a persisted session id if you need the same machine across runs.
- A session's machine is kept until `destroy()` or its `delete_after` timer. Machines created by this component carry the label `zenml-sandbox-component-id`, so you can find them in the boxd console.
