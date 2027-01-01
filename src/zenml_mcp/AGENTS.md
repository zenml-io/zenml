# ZenML MCP Agent Guidelines

This file applies to changes in `src/zenml_mcp/` and below. For the local
`zenml mcp` CLI wrapper (`src/zenml/cli/mcp.py`), also read
`src/zenml/cli/AGENTS.md`.

## Critical Import Boundary

`zenml_mcp` may only import the Python standard library, `mcp`, `httpx`,
`pydantic`, and `pydantic_core`. Never import `zenml` or anything under
`zenml.*` anywhere in this package.

Why: hosting servers install `zenml_mcp` alongside different Pydantic and
OpenTelemetry versions than ZenML core pins. Importing anything under `zenml.`
executes `zenml/__init__.py` and breaks those hosts.

`tests/unit/zenml_mcp/test_no_core_import.py` checks the no-core-import rule by
importing every module and building every tool's argument model in a fresh
interpreter and asserting that neither `zenml` nor any `zenml.*` module was
loaded. It does not check the third-party import allowlist.

Because `zenml_mcp` cannot import `zenml`, it carries copies of ZenML enums,
SDK run-configuration defaults, REST routes, local flavor lists, and
trigger-update semantics. Keep those copies aligned when ZenML core changes;
`tests/unit/zenml_mcp/test_contract.py` imports core and fails on drift.

## Package Layout

- **Core runtime and host integration**:
  - `client.py` — per-call async REST client (`ZenMLRestClient`) and auth.
  - `call.py` — `ZenMLCall`, `Asked`, `SecretPage`, `Sensitive`, and
    `ask_if_sensitive`.
  - `registry.py` — `ToolSpec`, `ContentSpec`, `Tools`, and `error_result`.
  - `tools.py` — ordered `TOOL_SPECS` and `CONTENT_SPECS` registered by hosts
    and the local server.
  - `server.py` — local `MCPServer` builder (`build_server`) and start-up check
    (`check_server`).
  - `cache.py` and `common.py` — process-wide caches, shared targeting,
    annotations, and response shapes.
- **Domain tool modules**: `pipelines.py`, `runs.py`, `steps.py`,
  `run_control.py`, `trigger.py`, `stacks.py`, `connectors.py`, `models.py`,
  `diagnose.py`, `feedback.py`.
- **Generic resource tools**: `generic_tools.py`, `resource_spec.py`,
  `resource_catalog.py`, `resources.py`, `resource_writes.py`,
  `resource_actions.py`.
- **Views, prompts, resources, and UI assets**: `views.py` and `ui/`. The
  `pipeline-runs` and `run-activity-chart` views mirror upstream `mcp-zenml`;
  `views.py` inlines `ui/ext-apps-1.0.1/app-with-deps.js` so those two views
  load nothing from external origins (`resourceDomains: []`), and rewrites
  upstream tool and error names to match `zenml_mcp`. The `dag-inspector` and
  `stack-explorer` views are this package's own: they call `zenml_mcp` tools
  by name, mark the library's place with `/* {{EXT_APPS}} */`, and link
  `ui/mcp-kit/mcp-kit.css` and `ui/mcp-kit/mcp-kit.js` so local `?demo=1`
  previews work directly while `_native_view()` inlines both at serve time.
  Those two views declare `resourceDomains: ["https://fonts.gstatic.com"]` so
  hosts allow the Hashi brand fonts (falling back to metric-matched local
  fonts if refused) and make no other external requests. They forward
  `workspace` to every tool call and `project` only to project-scoped tools,
  because every tool refuses unknown arguments.
  `tests/unit/zenml_mcp/test_native_views.py` and `test_view_dom.py` run them
  in Node against a mock host (`view_host.mjs` / `view_host.py`) and check
  each call's arguments against its tool's model. Each has a `?demo=1`
  preview with sample data.

## Invariants to Preserve

- **Host-imported symbols**: External hosting servers import `TOOL_SPECS` and
  `CONTENT_SPECS` (`tools.py`), `ZenMLCall` and `Asked` (`call.py`), `ToolSpec`
  and `ContentSpec` (`registry.py`), and `ZenMLRestClient`, `ZenMLAuth`,
  `ZenMLAuthError`, `ZenMLRestError`, and `ZenMLUnavailable` (`client.py`).
  Renaming or breaking these passes CI here and breaks hosts on their next
  `zenml` upgrade; treat them as a stable host-facing API.
- **Tool listing order (`tools.py`)**: Registration order in `tools.py` is the
  exact `tools/list` order clients see. Place new tools deliberately; modules
  whose tools sit in multiple positions split registration into separate
  `register*` functions.
- **Strict arguments and safe error logs**: Both `ToolSpec.arguments` and
  `server.py:_refuse_unknown_arguments` set `extra="forbid"` and
  `hide_input_in_errors=True` so misspelled filters fail loudly without echoing
  sensitive inputs. Never log raw exception messages in `server.py`; `_frames`
  logs frames and exception types only because messages can quote server
  responses containing credentials.
- **Credentials and secret writes (`credentials.py`)**: Keep credentials out of
  tool arguments and answers. Any write carrying secrets must declare
  `secret_fields` in `resource_catalog.py` and `secret_writes` on its
  `ToolSpec` so hosts providing a `SecretPage` redirect the user to that page
  instead of passing secrets through the model.
- **Sensitive writes and read-only mode**: Writes that start, resume, stop, or
  arm runs, or change a model version's stage must declare `Sensitive(...)` (on
  `ToolSpec` for dedicated tools, or on the catalog entry for generic writes)
  so `ask_if_sensitive` gates them uniformly. Set
  `ToolAnnotations(read_only_hint=True, ...)` accurately; both `build_server`
  and `ToolSpec.run` rely on `read_only_hint is True` to enforce read-only
  mode.
- **Per-caller cache isolation**: Process-wide caches in `cache.py` and
  `common.py` must stay keyed by server URL and `client.cache_key` so
  multi-user hosts never leak facts across callers.
- **MCP SDK version cap**: `pyproject.toml` caps `mcp>=2.3.0,<2.4.0` because
  `registry.py` and `server.py` touch MCP SDK internals (`func_metadata`,
  `_tool_manager`). Re-check both files when bumping `mcp`.

## Testing and Quality Checks

Install the optional extra (included in `dev`): `uv pip install -e '.[mcp]'`.
The unit suite uses `pytest.importorskip("mcp")` and skips when `mcp` is not
installed; `tests/unit/zenml_mcp/conftest.py` resets process-wide caches before
each test.

- Full package suite: `pytest tests/unit/zenml_mcp/`
- Local CLI wrapper: `pytest tests/unit/cli/test_mcp.py`
- Key suites to run and extend when changing behavior:
  - `test_no_core_import.py` — zero `zenml.*` imports.
  - `test_contract.py` — parity between `zenml_mcp` copies and ZenML core.
  - `test_hosting.py` — host policies (`SecretPage`, `sensitive_write`,
    `read_only`, `cache_key`, start-up retry).
  - `test_replay.py` — golden fixture parity against `mcp-zenml` recordings.
  - `test_tools.py` — tool behavior and edge cases.
- Format and lint:
  - `bash scripts/format.sh src/zenml_mcp --no-yamlfix`
  - `bash scripts/lint.sh src/zenml_mcp --no-yamlfix --no-zizmor`
