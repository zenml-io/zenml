// Runs a served view the way an MCP Apps host does, without a browser.
//
//   node view_host.mjs <served view .html> <tool input as JSON> [<probe>] [--empty] [--dom]
//
// The host answers `ui/initialize`, then sends the tool input and the tool
// result, in the order the MCP Apps protocol gives them, and answers each
// tool call the view makes from the sample answers below. A call that names
// no workspace is refused, as a hosted server with several workspaces
// refuses it. A probe, a JavaScript expression, is evaluated in the view's
// scope once the view has loaded. It may change `answers`, the sample answer
// of each tool, and load again; an answer that throws is a failed call. With
// `--empty`, every list is empty.
//
// With `--dom`, the page is a real DOM (jsdom, found through NODE_PATH or
// JSDOM_PATH) built from the view's markup, so the kit's in-place patching,
// listbox and copy feedback run as in a browser. `clipboard` holds every
// text the view copied. `hostRequest(method, params)` sends the view a host
// request and resolves with its answer.
//
// Prints one JSON line: every tool call (`name`, `arguments`, `refused`),
// whether the refusal's text reached the page, and the probe's value.
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const args = process.argv.slice(2);
const dom = args.includes("--dom");
let contextJson = null;
const filtered = [];
for (let i = 0; i < args.length; i += 1) {
  if (args[i] === "--dom") continue;
  if (args[i] === "--context") {
    contextJson = args[++i];
    continue;
  }
  filtered.push(args[i]);
}
const [served, input, probe, empty] = filtered;
let script = readFileSync(served, "utf8").match(
  /<script type="module">([\s\S]*?)<\/script>/,
)[1];
if (probe) script += `\nglobalThis.probe = async () => (${probe});\n`;
const REFUSAL = "Name the zenml workspace to use";

const RUN = "4b1f2c3d-0000-4000-8000-000000000001";
const LOAD = "4b1f2c3d-0000-4000-8000-000000000011";
const SPLIT = "4b1f2c3d-0000-4000-8000-000000000012";
const TRAIN = "4b1f2c3d-0000-4000-8000-000000000013";
const RAW = "4b1f2c3d-0000-4000-8000-000000000021";
const TRAIN_SET = "4b1f2c3d-0000-4000-8000-000000000022";
const TEST_SET = "4b1f2c3d-0000-4000-8000-000000000023";
const STACK = "4b1f2c3d-0000-4000-8000-000000000031";
const ORCH = "4b1f2c3d-0000-4000-8000-000000000032";
const STORE = "4b1f2c3d-0000-4000-8000-000000000033";
const version = (id, artifact, type) => ({ artifact_version_id: id, artifact, version: "1", type });
const page = (items) => ({ items, page: 1, total_pages: 1, total: items.length });
const summary = { id: RUN, name: "training-1", status: "failed", pipeline: { id: "p", name: "training" }, stack: { id: STACK, name: "prod" }, created: "2026-12-15T09:00:00" };
const stack = {
  id: STACK, name: "prod", description: null, runs_remotely: true,
  components: {
    orchestrator: [{ id: ORCH, name: "k8s", flavor: "kubernetes" }],
    artifact_store: [{ id: STORE, name: "s3-store", flavor: "s3" }],
  },
};
const ANSWERS = {
  zenml_list_pipeline_runs: () => page([summary]),
  zenml_get_pipeline_run: () => ({
    ...summary, duration_seconds: 42,
    steps: [
      { name: "load", step_run_id: LOAD, status: "completed", start_time: "2026-12-15T09:00:00", duration_seconds: 10, upstream_steps: [], output_artifacts: ["raw"] },
      { name: "split", step_run_id: SPLIT, status: "completed", start_time: "2026-12-15T09:00:10", duration_seconds: 5, upstream_steps: ["load"], output_artifacts: ["test_set", "train_set"] },
      { name: "train", step_run_id: TRAIN, status: "failed", start_time: "2026-12-15T09:00:15", duration_seconds: 27, upstream_steps: ["split"], output_artifacts: [] },
    ],
    exception: { message: "boom", user_code_line: 2, traceback: "ValueError: boom", step: "train" },
  }),
  zenml_get_step_run: ({ step_run_id }) => ({
    id: step_run_id, name: "train", status: "failed",
    inputs: { [TRAIN]: { train: [version(TRAIN_SET, "train_set", "DataArtifact")] }, [SPLIT]: { data: [version(RAW, "raw", "DataArtifact")] } }[step_run_id] ?? {},
    outputs: {}, parameters: { depth: 3 }, metadata: {},
    exception: step_run_id === TRAIN ? { message: "boom", user_code_line: 2, traceback: "ValueError: boom" } : null,
  }),
  zenml_get_step_logs: () => ({ logs: "INFO start\nERROR boom", truncated: false }),
  zenml_get_step_code: () => ({ source_code: "def train():\n    x = 1\n    raise ValueError('boom')\n", first_line: 1, total_lines: 3 }),
  zenml_list_artifact_versions: () => page([
    { id: RAW, artifact: "raw", version: "1", type: "DataArtifact", producer_step_run_id: LOAD },
    { id: TRAIN_SET, artifact: "train_set", version: "1", type: "DataArtifact", producer_step_run_id: SPLIT },
    { id: TEST_SET, artifact: "test_set", version: "1", type: "DataArtifact", producer_step_run_id: SPLIT },
  ]),
  zenml_get_artifact_version: ({ artifact_version_id }) => ({ id: artifact_version_id, artifact: "raw", version: "1", type: "DataArtifact", metadata: {}, visualization_types: [] }),
  zenml_list_stacks: () => page([stack]),
  zenml_get_stack: () => stack,
  zenml_list_stack_components: () => page([
    { id: ORCH, name: "k8s", type: "orchestrator", flavor: "kubernetes", integration: "kubernetes" },
    { id: STORE, name: "s3-store", type: "artifact_store", flavor: "s3", integration: "s3" },
  ]),
  zenml_list_service_connectors: () => page([
    { id: "c1", name: "aws", connector_type: "aws", auth_method: "iam-role", resource_types: ["s3-bucket"], resource_id: null, expires_at: null },
  ]),
  zenml_list_flavors: () => page([
    { name: "kubernetes", type: "orchestrator", config_fields: [{ name: "kubernetes_namespace", type: "string", required: false, sensitive: false, default: "zenml" }] },
  ]),
  zenml_get_resource: ({ resource_id }) => ({
    item: { id: resource_id, name: "k8s", body: { type: "orchestrator", flavor_name: "kubernetes" }, metadata: { labels: {} }, resources: {} },
    resource_type: "stack_component",
  }),
};
globalThis.answers = ANSWERS;
const answered = (name, args) => {
  try {
    return (empty === "--empty" ? null : ANSWERS[name])?.(args) ?? page([]);
  } catch (error) {
    return { error: { kind: "unavailable", message: error.message } };
  }
};

// The page: an object that accepts every call and keeps the text it is given.
const written = [];
const anything = () =>
  new Proxy(function () {}, {
    get: (target, key) =>
      key === Symbol.toPrimitive
        ? () => ""
        : key === "then"
          ? undefined
          : (target[key] ??= anything()),
    set: (target, key, value) => {
      written.push(String(value));
      target[key] = value;
      return true;
    },
    apply: () => anything(),
    construct: () => anything(),
  });

const listeners = [];
const calls = [];
const openedLinks = [];
const errors = [];
globalThis.openedLinks = openedLinks;
globalThis.hostCalls = calls;
globalThis.hostErrors = errors;
const host = {};
const toView = (data) =>
  setImmediate(() => listeners.forEach((hear) => hear({ source: host, data })));
const notify = (method, params) => toView({ jsonrpc: "2.0", method, params });
globalThis.hostNotify = notify;

// `hostRequest(method, params)` sends the view a request, as a host does
// (`ui/resource-teardown`, say), and resolves with the view's answer.
const pending = new Map();
let nextRequest = 1000;
globalThis.hostRequest = (method, params = {}) =>
  new Promise((resolve) => {
    const id = nextRequest++;
    pending.set(id, resolve);
    toView({ jsonrpc: "2.0", id, method, params });
  });

host.postMessage = (message) => {
  const answer = (result) => toView({ jsonrpc: "2.0", id: message.id, result });
  if (message.method === undefined && pending.has(message.id)) {
    pending.get(message.id)(message.error ? { error: message.error } : { result: message.result });
    pending.delete(message.id);
  } else if (message.method === "ui/initialize") {
    answer({
      protocolVersion: message.params.protocolVersion,
      hostInfo: { name: "view_host", version: "0" },
      hostCapabilities: { serverTools: {} },
      hostContext: {},
    });
  } else if (message.method === "ui/notifications/initialized") {
    notify("ui/notifications/tool-input", { arguments: JSON.parse(input) });
    const toolResult = { content: [{ type: "text", text: "opened" }] };
    if (contextJson !== null) {
      toolResult.structuredContent = { context: JSON.parse(contextJson) };
    }
    notify("ui/notifications/tool-result", toolResult);
  } else if (message.method === "ui/open-link") {
    openedLinks.push(message.params?.url);
    answer({});
  } else if (message.method === "tools/call") {
    const { name, arguments: args } = message.params;
    const refused = args.workspace == null;
    calls.push({ name, arguments: args, refused });
    const body = refused
      ? { error: { kind: "invalid_target", message: REFUSAL } }
      : answered(name, args);
    answer({
      content: [{ type: "text", text: JSON.stringify(body) }],
      structuredContent: body,
      isError: body.error != null,
    });
  } else if (message.id !== undefined) {
    answer({});
  }
};

globalThis.clipboard = [];
if (dom) {
  const require = createRequire(import.meta.url);
  const { JSDOM } = require(process.env.JSDOM_PATH ?? "jsdom");
  const markup = readFileSync(served, "utf8").replace(/<script[\s\S]*?<\/script>/g, "");
  const { window } = new JSDOM(markup, { pretendToBeVisual: true, url: "http://localhost/" });
  Object.defineProperty(window, "parent", { value: host, configurable: true });
  Object.defineProperty(window, "innerWidth", { value: 728, configurable: true, writable: true });
  const add = window.addEventListener.bind(window);
  window.addEventListener = (kind, hear, options) =>
    kind === "message" ? listeners.push(hear) : add(kind, hear, options);
  window.Element.prototype.scrollIntoView = () => {};
  Object.defineProperty(window.navigator, "clipboard", {
    value: { writeText: async (text) => { globalThis.clipboard.push(text); } },
  });
  globalThis.window = window;
  globalThis.document = window.document;
  Object.defineProperty(globalThis, "navigator", { value: window.navigator, configurable: true });
  for (const name of ["Node", "Element", "HTMLElement", "Event", "KeyboardEvent", "MouseEvent", "FocusEvent", "MutationObserver"]) {
    globalThis[name] = window[name];
  }
  globalThis.getComputedStyle = window.getComputedStyle.bind(window);
  globalThis.CSS = { escape: (text) => String(text).replace(/["\\]/g, "\\$&") };
} else {
  globalThis.window = {
    parent: host,
    innerWidth: 728,
    addEventListener: (kind, hear) => kind === "message" && listeners.push(hear),
    removeEventListener: () => {},
  };
  globalThis.document = anything();
  const elements = new Map();
  document.getElementById = (id) => {
    if (!elements.has(id)) elements.set(id, anything());
    return elements.get(id);
  };
}
globalThis.ResizeObserver = class {
  observe() {}
  disconnect() {}
};
globalThis.requestAnimationFrame = (callback) => setImmediate(callback);
console.debug = console.info = console.log = console.warn = () => {};
console.error = (...parts) => {
  const msg = parts.map((p) => String(p?.stack ?? p)).join(" ");
  if (
    msg.includes("Not implemented: HTMLCanvasElement's getContext()") ||
    msg.includes("Not implemented: HTMLCanvasElement.prototype.getContext")
  ) return;
  errors.push(msg);
};
process.on("uncaughtException", (err) => errors.push(String(err?.stack ?? err)));
process.on("unhandledRejection", (err) => errors.push(String(err?.stack ?? err)));

const folder = mkdtempSync(join(tmpdir(), "view-host-"));
writeFileSync(join(folder, "view.mjs"), script);
await import(pathToFileURL(join(folder, "view.mjs")).href);
rmSync(folder, { recursive: true });
// Every message is one turn of the event loop; let the exchange run out.
const settle = async () => {
  for (let turn = 0; turn < 400; turn += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
};
await settle();
const probed = probe ? await globalThis.probe() : null;
await settle();
const refused = dom
  ? document.body.textContent.includes(REFUSAL)
  : written.some((text) => text.includes(REFUSAL));
// Exiting before the pipe has taken a long answer would cut it.
process.stdout.write(`${JSON.stringify({ calls, openedLinks, errors, refused, probed })}\n`, () => process.exit(0));
