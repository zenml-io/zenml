# `zenml_mcp` — ZenML MCP Server

This package implements the [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for ZenML. It was migrated into the core `zenml` repository to supersede the standalone [`zenml-io/mcp-zenml`](https://github.com/zenml-io/mcp-zenml) repository once released as part of `zenml`.

For end-user client setup with `zenml mcp`, run `zenml mcp --help` (the [ZenML MCP documentation](../../docs/book/user-guide/best-practices/mcp-chat-with-server.md) currently still describes the standalone `mcp-zenml` server and is being updated). For contributor invariants and coding rules, see [AGENTS.md](./AGENTS.md).

## Why this lives outside `src/zenml/`

`zenml_mcp` is packaged as a sibling top-level module alongside `zenml` and imports only the Python standard library, `mcp`, `httpx`, and `pydantic` — never anything under `zenml.`.

A hosting server that embeds these tools can run with different Pydantic or OpenTelemetry versions than ZenML core pins, so importing `zenml` (and running `zenml/__init__.py`) would fail there. Instead, `zenml_mcp` talks to a ZenML server directly over its REST API via [`client.py`](./client.py), and [`tests/unit/zenml_mcp/test_no_core_import.py`](../../tests/unit/zenml_mcp/test_no_core_import.py) enforces this boundary in CI.

## Two ways it runs

1. **Local stdio server (`zenml mcp`)**: [`src/zenml/cli/mcp.py`](../zenml/cli/mcp.py) builds a local server with `zenml_mcp.server.build_server`, using the server URL and credentials stored by `zenml login`. Pass `--read-only` to expose only read-only tools.
2. **Multi-user hosting server**: A remote host imports `TOOL_SPECS` and `CONTENT_SPECS` from [`tools.py`](./tools.py) and invokes `spec.run(ZenMLCall(...), arguments)` per request. `ZenMLCall` lets the host supply a per-caller REST client and `cache_key`, enforce `read_only`, gate sensitive writes via `sensitive_write`, redirect secret writes to a `SecretPage`, and set a per-call `deadline`.

## Quick start for contributors

Install ZenML in editable mode with the `mcp` extra (also included in the `dev` extra):

```bash
uv pip install -e '.[mcp]'
```

Run the local MCP server against the ZenML server you are logged in to (`zenml login`):

```bash
zenml mcp
# or read-only:
zenml mcp --read-only
```

Run the unit tests and quality checks:

```bash
pytest tests/unit/zenml_mcp/ tests/unit/cli/test_mcp.py
bash scripts/lint.sh src/zenml_mcp --no-yamlfix --no-zizmor
```

## Package layout

| Area | Files | Role |
| --- | --- | --- |
| Runtime & hosting | `client.py`, `call.py`, `registry.py`, `tools.py`, `server.py`, `cache.py`, `common.py`, `credentials.py` | Async REST client, per-call host policy (`ZenMLCall`), tool/content specs, local `MCPServer` wiring, process-wide caches, and credential masking/secret-page handling. |
| Domain tools | `pipelines.py`, `runs.py`, `steps.py`, `run_control.py`, `trigger.py`, `stacks.py`, `connectors.py`, `models.py`, `diagnose.py`, `feedback.py` | Dedicated tools for pipelines, runs, step logs/code, snapshots, run control, triggers, stacks, service connectors, Model Control Plane, diagnostics, and feedback. |
| Generic resource tools | `generic_tools.py`, `resource_spec.py`, `resource_catalog.py`, `resources.py`, `resource_writes.py`, `resource_actions.py` | Seven generic tools covering all cataloged ZenML resource types (describe, list, get, create, update, delete, action). |
| Views & UI assets | `views.py`, `ui/` | Interactive MCP App HTML views (`ext-apps-1.0.1` and `mcp-kit` inlined at serve time; `pipeline-runs` and `run-activity-chart` make no third-party requests, while `dag-inspector` and `stack-explorer` allow only `fonts.gstatic.com` for brand fonts with local fallbacks), prompts, and resources. |
| CLI wrapper | [`src/zenml/cli/mcp.py`](../zenml/cli/mcp.py) | `zenml mcp` command bridging `zenml login` credentials to `zenml_mcp.server`. |
| Tests | [`tests/unit/zenml_mcp/`](../../tests/unit/zenml_mcp/), [`tests/unit/cli/test_mcp.py`](../../tests/unit/cli/test_mcp.py) | Import boundary (`test_no_core_import.py`), core enum/schema parity (`test_contract.py`), host policy (`test_hosting.py`), `mcp-zenml` replay parity (`test_replay.py`), and tool tests (`test_tools.py`). |
