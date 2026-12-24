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
"""The DAG inspector and stack explorer views on a real DOM.

These run the views in jsdom, so the kit's in-place patching, listbox and
copy feedback behave as in a browser. jsdom is found through NODE_PATH or
JSDOM_PATH; without it these tests are skipped.
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")

from tests.unit.zenml_mcp.view_host import (  # noqa: E402
    STACK,
    VIEWS,
    hosted,
)

_LOCAL_JSDOM = Path(__file__).parent / "dom" / "node_modules" / "jsdom"


def _has_jsdom() -> bool:
    """Whether Node.js can load jsdom.

    Returns:
        True when `require("jsdom")` (or JSDOM_PATH / local dom lockfile install) resolves.
    """
    if shutil.which("node") is None:
        return False
    target = os.environ.get(
        "JSDOM_PATH",
        str(_LOCAL_JSDOM) if _LOCAL_JSDOM.exists() else "jsdom",
    )
    found = subprocess.run(
        ["node", "-e", f"require({target!r})"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return found.returncode == 0


needs_jsdom = pytest.mark.skipif(
    not _has_jsdom(),
    reason="needs Node.js and jsdom (`npm ci --prefix tests/unit/zenml_mcp/dom --ignore-scripts`)",
)

LOAD = "4b1f2c3d-0000-4000-8000-000000000011"
SPLIT = "4b1f2c3d-0000-4000-8000-000000000012"

# Three stacks, so a search can narrow the stack menu step by step.
_THREE_STACKS = """
const base = answers.zenml_get_stack();
const named = (id, name) => ({ ...base, id, name });
const three = [named(base.id, "prod"), named("s-2", "preview"), named("s-3", "staging")];
answers.zenml_list_stacks = () => ({ items: three, page: 1, total_pages: 1, total: 3 });
answers.zenml_get_stack = ({ stack }) => three.find((s) => s.id === stack || s.name === stack) ?? null;
await refresh();
"""
_SETTLE = (
    "const settle = () => new Promise((resolve) => setTimeout(resolve, 20));"
)


def _dom_probed(view: str, body: str, folder: Path) -> Any:
    """What `body`, run in a view on a real DOM, returns.

    Args:
        view: The tool that opens the view.
        body: The JavaScript to run once the view has loaded.
        folder: Where the served view is written.

    Returns:
        The value the body returned.
    """
    probe = f"await (async () => {{ {_SETTLE} {body} }})()"
    return hosted(
        VIEWS[view], {"workspace": "research"}, probe, folder, "--dom"
    )["probed"]


@needs_jsdom
def test_a_copy_button_copies_the_step_now_shown(tmp_path: Path) -> None:
    """Copying an ID, then opening another step, copies the new step's ID.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const button = () => document.querySelector('#drawer-body [aria-label="Copy step run ID"]');
        await selectStep("load");
        await settle();
        button().click();
        await settle();
        await selectStep("split");
        await settle();
        const shown = button().dataset.copy;
        button().click();
        await settle();
        return { shown, copied: clipboard };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen["shown"] == SPLIT
    assert seen["copied"] == [LOAD, SPLIT]


@needs_jsdom
def test_opening_an_artifact_from_the_drawer_moves_focus_to_its_title(
    tmp_path: Path,
) -> None:
    """A link in the drawer that opens another item leaves focus on its title.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        await selectStep("split", "io");
        await settle();
        const link = document.querySelector('#drawer-body [data-act="open-artifact"]');
        link.focus();
        link.click();
        await settle();
        return { kind: state.drawer.kind, focused: document.activeElement.id };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen == {"kind": "artifact", "focused": "drawer-title"}


@needs_jsdom
def test_the_run_picker_is_named_with_the_run_it_shows(tmp_path: Path) -> None:
    """The picker button's name is its label and the selected run.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const b = document.getElementById("picker-btn");
        return { label: b.getAttribute("aria-label"), text: b.textContent.trim(), run: state.run.name };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen["label"] is None
    assert seen["text"] == f"Pipeline run: {seen['run']}"


@needs_jsdom
def test_a_drawer_closing_behind_the_search_leaves_focus_in_it(
    tmp_path: Path,
) -> None:
    """Below 1120, a search started while the drawer exits keeps focus; else focus returns.

    Args:
        tmp_path: Where the served view is written.
    """
    orch = "4b1f2c3d-0000-4000-8000-000000000032"
    body = (
        _THREE_STACKS
        + f"""
        window.innerWidth = 728;
        const wait = () => new Promise((resolve) => setTimeout(resolve, 400));
        const row = () => document.querySelector('.mcp-row-link[data-id="{orch}"]');
        await showView("components");
        await settle();
        row().focus();
        await openComponent("{orch}", "orchestrator", "k8s", "kubernetes");
        await settle();
        document.querySelector("#drawer [data-act=close], #drawer .mcp-drawer__close")?.focus();
        closeDrawer();
        await wait();
        const back = document.activeElement === row();
        await openComponent("{orch}", "orchestrator", "k8s", "kubernetes");
        await settle();
        closeDrawer();
        const q = document.getElementById("q");
        q.focus();
        await wait();
        return {{ back, search: document.activeElement === q, closed: !state.drawer }};
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {"back": True, "search": True, "closed": True}


@needs_jsdom
def test_no_tooltip_stays_behind_for_a_closed_drawer(tmp_path: Path) -> None:
    """A tip pending or shown for the drawer's Close button goes when the drawer does.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
        const close = () => document.querySelector('#drawer [data-act="close"]');
        const hover = (node) => node.dispatchEvent(new Event("pointerover", { bubbles: true }));
        const tips = () => document.querySelectorAll(".mcp-tooltip").length;
        await selectStep("load");
        await settle();
        hover(close());
        closeDrawer();
        await wait(500);
        const pending = tips();
        await selectStep("load");
        await settle();
        hover(close());
        await wait(400);
        const shown = tips();
        closeDrawer();
        await wait(400);
        return { pending, shown, after: tips() };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen == {"pending": 0, "shown": 1, "after": 0}


@needs_jsdom
@pytest.mark.parametrize(
    "view", ["zenml_open_dag_inspector", "zenml_open_stack_explorer"]
)
def test_a_view_answers_the_host_teardown_and_links_its_logo_alike(
    view: str, tmp_path: Path
) -> None:
    """Both views answer `ui/resource-teardown` and show the same ZenML Cloud link.

    Args:
        view: The tool that opens the view.
        tmp_path: Where the served view is written.
    """
    body = """
        const logo = document.querySelector(".mcp-host-frame .mcp-brand-mark");
        const teardown = await hostRequest("ui/resource-teardown", {});
        return { teardown, tag: logo.tagName, label: logo.getAttribute("aria-label"), href: logo.getAttribute("href") };
    """
    seen = _dom_probed(view, body, tmp_path)
    assert seen == {
        "teardown": {"result": {}},
        "tag": "A",
        "label": "ZenML Cloud",
        "href": "https://cloud.zenml.io",
    }


@needs_jsdom
def test_the_live_region_is_quiet_once_stacks_and_runs_have_loaded(
    tmp_path: Path,
) -> None:
    """No "Reading recent runs…" or "Loading stacks" is left once loading ends.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        cache.runs.clear();
        await refresh();
        await settle();
        await new Promise((resolve) => setTimeout(resolve, 50));
        return document.querySelector("[data-mcp-live]")?.textContent ?? "";
    """
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == ""


@needs_jsdom
def test_the_narrow_search_closes_when_a_stack_is_picked(
    tmp_path: Path,
) -> None:
    """The narrow search gives the tabs back after a pick, a tab or its close.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _THREE_STACKS
        + """
        const tabs = () => document.getElementById("tabs");
        document.querySelector('[data-act="open-search"]').click();
        const opened = tabs().hasAttribute("data-search-open");
        const close = Boolean(document.querySelector('[data-act="close-search"]'));
        await selectStack("s-2");
        const afterPick = tabs().hasAttribute("data-search-open");
        document.querySelector('[data-act="open-search"]').click();
        document.querySelector('[data-act="close-search"]').click();
        const afterClose = tabs().hasAttribute("data-search-open");
        document.querySelector('[data-act="open-search"]').click();
        await showView("components");
        const afterTab = tabs().hasAttribute("data-search-open");
        // Moving from the field to its own close button keeps the search open.
        await showView("stacks");
        document.querySelector('[data-act="open-search"]').click();
        const q = document.getElementById("q");
        q.dispatchEvent(new FocusEvent("focusout", { bubbles: true, relatedTarget: document.querySelector('[data-act="close-search"]') }));
        const toOwnButton = tabs().hasAttribute("data-search-open");
        q.dispatchEvent(new FocusEvent("focusout", { bubbles: true, relatedTarget: document.getElementById("refresh") }));
        const toElsewhere = tabs().hasAttribute("data-search-open");
        return { opened, close, afterPick, afterClose, afterTab, toOwnButton, toElsewhere };
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {
        "opened": True,
        "close": True,
        "afterPick": False,
        "afterClose": False,
        "afterTab": False,
        "toOwnButton": True,
        "toElsewhere": False,
    }


@needs_jsdom
def test_a_narrow_stack_search_closes_the_drawer_over_the_list(
    tmp_path: Path,
) -> None:
    """Below 1120 the search and an Enter pick close the drawer that covers the list.

    Args:
        tmp_path: Where the served view is written.
    """
    orch = "4b1f2c3d-0000-4000-8000-000000000032"
    body = (
        _THREE_STACKS
        + f"""
        window.innerWidth = 728;
        const q = document.getElementById("q");
        const type = async (text) => {{
          q.focus();
          q.value = text;
          q.dispatchEvent(new Event("input", {{ bubbles: true }}));
          await settle();
        }};
        await openComponent("{orch}", "orchestrator", "k8s", "kubernetes");
        const opened = Boolean(state.drawer);
        await type("st");
        const afterTyping = Boolean(state.drawer);
        await openComponent("{orch}", "orchestrator", "k8s", "kubernetes");
        q.dispatchEvent(new KeyboardEvent("keydown", {{ key: "ArrowDown", bubbles: true }}));
        await settle();
        const reopened = Boolean(state.drawer);
        q.dispatchEvent(new KeyboardEvent("keydown", {{ key: "Enter", bubbles: true }}));
        await settle();
        return {{ opened, afterTyping, reopened, afterPick: Boolean(state.drawer), picked: state.stackId }};
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {
        "opened": True,
        "afterTyping": False,
        "reopened": True,
        "afterPick": False,
        "picked": "s-3",
    }


@needs_jsdom
def test_typing_in_the_stack_search_keeps_a_highlight_enter_can_pick(
    tmp_path: Path,
) -> None:
    """Narrowing the stack menu keeps a valid highlight, and Enter picks it.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _THREE_STACKS
        + """
        const q = document.getElementById("q");
        const type = async (text) => {
          q.focus();
          q.value = text;
          q.dispatchEvent(new Event("input", { bubbles: true }));
          await settle();
        };
        const key = async (name) => { q.dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true })); await settle(); };
        const pointed = () => {
          const id = q.getAttribute("aria-activedescendant");
          const node = id ? document.getElementById(id) : null;
          return node ? node.dataset.id : null;
        };
        await type("p");
        await key("ArrowDown");
        const first = pointed();
        await type("pr");
        const narrowed = pointed();
        await key("Enter");
        return { role: q.getAttribute("role"), first, narrowed, picked: state.stackId };
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen["role"] == "combobox"
    assert seen["first"] is not None
    assert seen["narrowed"] in {STACK, "s-2"}
    assert seen["picked"] == seen["narrowed"]


@needs_jsdom
def test_a_component_reopened_while_its_drawer_closes_is_shown(
    tmp_path: Path,
) -> None:
    """Opening a component during the drawer's exit leaves it visible.

    Args:
        tmp_path: Where the served view is written.
    """
    orch = "4b1f2c3d-0000-4000-8000-000000000032"
    body = f"""
        await openComponent("{orch}", "orchestrator", "k8s", "kubernetes");
        closeDrawer();
        await openComponent("{orch}", "orchestrator", "k8s", "kubernetes");
        await new Promise((resolve) => setTimeout(resolve, 300));
        const drawer = document.getElementById("drawer");
        return {{ hidden: drawer.hidden, state: drawer.getAttribute("data-state"), open: Boolean(state.drawer) }};
    """
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {"hidden": False, "state": None, "open": True}


@needs_jsdom
def test_a_slow_missing_stack_lookup_keeps_the_stack_picked_meanwhile(
    tmp_path: Path,
) -> None:
    """A stack the user picks during a lookup is not replaced by its answer.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _THREE_STACKS
        + """
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        const original = callTool;
        openedIn.stack = "gone";
        state.userPicked = false;
        callTool = async (name, args) => {
          if (name === "zenml_get_stack" && args.stack === "gone") { await gate; return null; }
          return original(name, args);
        };
        const refreshing = refresh();
        await settle();
        const listed = state.stacks.length;
        await selectStack("s-3");
        release();
        await refreshing;
        await settle();
        return {
          listed,
          picked: state.stackId,
          missing: state.missingStack,
          shown: document.getElementById("stack-trigger").textContent.replace("Stack:", "").trim(),
        };
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {
        "listed": 3,
        "picked": "s-3",
        "missing": None,
        "shown": "staging",
    }


@needs_jsdom
def test_the_stack_menu_closes_on_tab_and_leaves_no_aria_on_other_tabs(
    tmp_path: Path,
) -> None:
    """Tab closes the stack menu; on Components the search owns no listbox.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _THREE_STACKS
        + """
        const q = document.getElementById("q");
        q.focus();
        q.value = "s";
        q.dispatchEvent(new Event("input", { bubbles: true }));
        await settle();
        const opened = q.getAttribute("aria-expanded");
        q.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
        q.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true }));
        await settle();
        const afterTab = q.getAttribute("aria-expanded");
        q.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
        await settle();
        await showView("components");
        await settle();
        const field = document.getElementById("q");
        const owned = ["aria-expanded", "aria-activedescendant", "aria-controls"].filter((a) => field.hasAttribute(a));
        return { opened, afterTab, owned };
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {"opened": "true", "afterTab": "false", "owned": []}


@needs_jsdom
def test_a_menu_button_keeps_its_highlight_through_a_render(
    tmp_path: Path,
) -> None:
    """A menu button points at its highlighted option, also after a render.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const stack = document.getElementById("stack-trigger");
        stack.focus();
        stack.click();
        stack.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
        await settle();
        const stackPoints = Boolean(document.getElementById(stack.getAttribute("aria-activedescendant") ?? "")?.hasAttribute("data-highlighted"));
        stack.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        await showView("components");
        await settle();
        const trigger = () => document.getElementById("type-trigger");
        trigger().click();
        trigger().dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
        await settle();
        render();
        await settle();
        const id = trigger().getAttribute("aria-activedescendant");
        const option = id ? document.getElementById(id) : null;
        return {
          stackPoints,
          role: trigger().getAttribute("role"),
          expanded: trigger().getAttribute("aria-expanded"),
          highlighted: Boolean(option?.hasAttribute("data-highlighted")),
          menu: document.getElementById("type-menu").hasAttribute("aria-activedescendant"),
        };
    """
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {
        "stackPoints": True,
        "role": "combobox",
        "expanded": "true",
        "highlighted": True,
        "menu": False,
    }


@needs_jsdom
def test_an_open_menu_keeps_its_side_and_height_through_a_render(
    tmp_path: Path,
) -> None:
    """A render while the type menu is open keeps where the kit placed it.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        await showView("components");
        await settle();
        document.getElementById("type-trigger").click();
        await settle();
        const menu = () => document.getElementById("type-menu");
        // jsdom has no layout, so place the menu as the kit would above a short frame.
        menu().closest(".mcp-select").setAttribute("data-side", "top");
        menu().style.maxHeight = "120px";
        render();
        await settle();
        return { side: menu().closest(".mcp-select").getAttribute("data-side"), cap: menu().style.maxHeight, open: !menu().hidden };
    """
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen == {"side": "top", "cap": "120px", "open": True}


@needs_jsdom
def test_switching_tabs_does_not_stack_listbox_listeners(
    tmp_path: Path,
) -> None:
    """Switching tabs leaves one keydown listener of the stack menu on the search.

    Args:
        tmp_path: Where the served view is written.
    """
    body = (
        _THREE_STACKS
        + """
        const q = document.getElementById("q");
        let live = 0;
        const add = q.addEventListener.bind(q), remove = q.removeEventListener.bind(q);
        q.addEventListener = (kind, hear, options) => { if (kind === "keydown") live += 1; add(kind, hear, options); };
        q.removeEventListener = (kind, hear, options) => { if (kind === "keydown") live -= 1; remove(kind, hear, options); };
        for (let i = 0; i < 3; i += 1) { await showView("components"); await showView("stacks"); }
        await settle();
        q.focus();
        menuOf("stack-trigger").api.open();
        await settle();
        const options = [...document.querySelectorAll('#stack-menu [role="option"]')];
        const at = () => options.findIndex((o) => o.hasAttribute("data-highlighted"));
        const before = at();
        q.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
        await settle();
        return { added: live, before, after: at(), count: options.length };
    """
    )
    seen = _dom_probed("zenml_open_stack_explorer", body, tmp_path)
    assert seen["added"] == 0
    assert seen["count"] == 3
    assert seen["after"] == seen["before"] + 1


@needs_jsdom
def test_dag_arrow_keys_follow_top_to_bottom_layout(tmp_path: Path) -> None:
    """Up/Down move along edges and Left/Right move across siblings in a layer.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const focusedKey = () => document.activeElement?.closest("#nodes > [data-key]")?.dataset.key ?? null;
        const press = (key) => document.activeElement.dispatchEvent(
          new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true })
        );
        focusNode("s|load");
        const start = focusedKey();
        press("ArrowDown");
        const down = focusedKey();
        press("ArrowUp");
        const backUp = focusedKey();
        const siblings = state.graph.nodes
          .filter((n) => n.kind === "artifact" && n.producer === "split")
          .sort((a, b) => a.x - b.x)
          .map((n) => n.id);
        focusNode(siblings[0]);
        press("ArrowRight");
        const right = focusedKey();
        press("ArrowLeft");
        const left = focusedKey();
        return { start, down, backUp, siblings, right, left };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen["start"] == "s|load"
    assert seen["down"] == "a|load|raw|0"
    assert seen["backUp"] == "s|load"
    assert len(seen["siblings"]) == 2
    assert seen["right"] == seen["siblings"][1]
    assert seen["left"] == seen["siblings"][0]


@needs_jsdom
def test_dag_wheel_zooms_inline_only_with_modifier_and_always_in_fullscreen(
    tmp_path: Path,
) -> None:
    """Plain wheel events inline let the host chat scroll; ctrl/cmd or fullscreen zooms.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const canvas = document.getElementById("canvas");
        const wheel = (opts = {}) => {
          const ev = new WheelEvent("wheel", { deltaY: -80, bubbles: true, cancelable: true, ...opts });
          canvas.dispatchEvent(ev);
          return ev.defaultPrevented;
        };
        const k0 = view.k;
        const plainInline = wheel();
        const kAfterPlain = view.k;
        const ctrlInline = wheel({ ctrlKey: true });
        const kAfterCtrl = view.k;
        K.applyHostContext({ displayMode: "fullscreen" });
        updateSize();
        const kFull0 = view.k;
        const plainFull = wheel();
        const kAfterFull = view.k;
        return {
          plainInline,
          unchangedInline: kAfterPlain === k0,
          ctrlInline,
          zoomedCtrl: kAfterCtrl > k0,
          plainFull,
          zoomedFull: kAfterFull > kFull0,
        };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen == {
        "plainInline": False,
        "unchangedInline": True,
        "ctrlInline": True,
        "zoomedCtrl": True,
        "plainFull": True,
        "zoomedFull": True,
    }


@needs_jsdom
def test_dag_picker_load_more_is_reachable_by_keyboard(tmp_path: Path) -> None:
    """Tabbing out of the run search reaches Load more instead of closing the menu.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        answers.zenml_list_pipeline_runs = ({ page = 1, size = 50 }) => {
          const start = (page - 1) * size;
          const items = Array.from({ length: size }, (_, i) => ({
            id: `run-${start + i + 1}`, name: `train-${start + i + 1}`,
            status: "completed", pipeline: { name: "p" }, stack: { name: "s" },
          }));
          return { items, page, total_pages: 3, total: 150 };
        };
        await refresh({ hard: true });
        openPicker(true);
        await settle();
        const q = document.getElementById("picker-q");
        q.focus();
        q.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true }));
        const stillOpen = state.pickerOpen && !document.getElementById("picker-menu").hidden;
        const btn = document.querySelector('#picker-foot [data-act="load-more-runs"]');
        btn.focus();
        btn.click();
        await settle();
        const afterCount = state.runs.length;
        btn.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true }));
        const closedAtEnd = !state.pickerOpen && document.getElementById("picker-menu").hidden;
        return { stillOpen, hasBtn: Boolean(btn), afterCount, closedAtEnd };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen == {
        "stillOpen": True,
        "hasBtn": True,
        "afterCount": 100,
        "closedAtEnd": True,
    }


@needs_jsdom
def test_unconfirmed_edges_keep_tentative_attribute_for_pending_failed_and_selected_steps(
    tmp_path: Path,
) -> None:
    """Rendered SVG paths keep `data-tentative` on pending, failed, and selected unread steps.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const run = {
          id: "run-tent", name: "tent-run", status: "failed",
          steps: [
            { name: "split", step_run_id: "s-split", status: "completed",
              upstream_steps: [], output_artifacts: ["test_set", "train_set"] },
            { name: "fail_step", step_run_id: "s-fail", status: "failed",
              upstream_steps: ["split"], output_artifacts: [] },
            { name: "pending_step", step_run_id: null, status: null,
              upstream_steps: ["split"], output_artifacts: [] },
          ],
        };
        clearCaches();
        state.run = run;
        state.runId = run.id;
        rebuildGraph();
        renderDag();
        const attrs = (to) => {
          const el = document.querySelector(`#edges path[data-key="a|split|test_set|0>s|${to}"]`);
          return el ? { state: el.getAttribute("data-state"), tentative: el.hasAttribute("data-tentative") } : null;
        };
        const failed = attrs("fail_step");
        const pending = attrs("pending_step");
        state.sel = "s|fail_step";
        renderDag();
        const selected = attrs("fail_step");
        return { failed, pending, selected };
    """
    seen = _dom_probed("zenml_open_dag_inspector", body, tmp_path)
    assert seen == {
        "failed": {"state": "failed", "tentative": True},
        "pending": {"state": "lazy", "tentative": True},
        "selected": {"state": "selected", "tentative": True},
    }


@needs_jsdom
def test_model_control_plane_dynamic_brand_teardown_and_production_row(
    tmp_path: Path,
) -> None:
    """Brand lockup follows context.brand_url, teardown responds, and PR #1227 hides In production on prod.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const proLogo = document.getElementById("lockup");
        const proState = {
          tag: proLogo.tagName,
          href: proLogo.getAttribute("href"),
          hasInProdOnStaging: document.body.textContent.includes("In production"),
          hasHistory: Boolean(document.getElementById("h-history")),
        };
        await pickVersion("4b1f2c3d-0000-4000-8000-000000000043");
        await settle();
        const hasInProdOnProd = document.body.textContent.includes("In production");
        const teardown = await hostRequest("ui/resource-teardown", {});
        return { proState, hasInProdOnProd, teardown };
    """
    seen = _dom_probed("zenml_open_model_control_plane", body, tmp_path)
    assert seen["proState"] == {
        "tag": "A",
        "href": "https://pro.zenml.example/",
        "hasInProdOnStaging": True,
        "hasHistory": True,
    }
    assert seen["hasInProdOnProd"] is False
    assert seen["teardown"] == {"result": {}}


@needs_jsdom
def test_model_control_plane_oss_legacy_degradation_and_readonly_gating(
    tmp_path: Path,
) -> None:
    """OSS < 0.100.0 unlinks brand, hides history/lineage, falls back to flat artifacts, and gates writes.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        const orig = answers.zenml_mcp_model_control_plane_data;
        answers.zenml_mcp_model_control_plane_data = (args) => {
          const base = orig(args);
          const ctx = {
            is_pro: false, server_version: "0.98.0",
            features: { model_lineage: false, stage_transitions: false, grouped_artifacts: false, deployment_lineage: false, deployment_config_diff: false },
            access_level: "read_only", can_write: false, hosted: false, multi_workspace: false,
            dashboard_url: null, brand_url: null,
          };
          if (args.deployment_id) return { context: ctx, deployment: { ...base.deployment, lineage: null, changes: null } };
          return { ...base, context: ctx, history: [], artifacts: { ...base.artifacts, mode: "flat", groups: [] } };
        };
        await refresh({ hard: true });
        await settle();
        const logo = document.getElementById("lockup");
        const readOnly = Boolean(document.querySelector(".mc-readonly-tag"));
        const stageBtn = Boolean(document.getElementById("stage-trigger"));
        const hasHistory = Boolean(document.getElementById("h-history"));
        const hasLegacyNotice = Boolean(document.querySelector('[data-key="legacy-notice"]'));
        selectTab("artifacts");
        await settle();
        const artTable = document.querySelector(".mc-table")?.dataset.table;
        await openDeployment("4b1f2c3d-0000-4000-8000-000000000044");
        await settle();
        const hasLineage = Boolean(document.querySelector(".mc-lineage"));
        const hasChanges = Boolean(document.querySelector('[data-key="ps-changes"]'));
        return { logoTag: logo.tagName, readOnly, stageBtn, hasHistory, hasLegacyNotice, artTable, hasLineage, hasChanges };
    """
    seen = _dom_probed("zenml_open_model_control_plane", body, tmp_path)
    assert seen == {
        "logoTag": "SPAN",
        "readOnly": True,
        "stageBtn": False,
        "hasHistory": False,
        "hasLegacyNotice": True,
        "artTable": "artifacts-flat",
        "hasLineage": False,
        "hasChanges": False,
    }


@needs_jsdom
def test_model_control_plane_stage_promotion_two_step_and_safe_chat(
    tmp_path: Path,
) -> None:
    """Promoting into an occupied stage requires checkbox confirmation and chat sends only UUIDs.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        startStageChange("production");
        await settle();
        const btn = () => document.getElementById("confirm-stage-btn");
        const disabledBefore = btn().disabled;
        document.getElementById("confirm-replace-check").click();
        await settle();
        const disabledAfter = btn().disabled;
        btn().click();
        await settle();
        await sendSafeChatMessage();
        await settle();
        return {
          disabledBefore,
          disabledAfter,
          banner: state.stageBanner?.text ?? null,
          chatText: messages[0]?.content?.text ?? null,
        };
    """
    seen = _dom_probed("zenml_open_model_control_plane", body, tmp_path)
    assert seen["disabledBefore"] is True
    assert seen["disabledAfter"] is False
    assert "archived v9" in (seen["banner"] or "")
    assert "4b1f2c3d-0000-4000-8000-000000000042" in (seen["chatText"] or "")
    # Prompt-injection guard: never interpolates model/version names into chat messages.
    assert "churn_model" not in (seen["chatText"] or "")


@needs_jsdom
def test_model_control_plane_deployment_drawer_lineage_and_diff_toggle(
    tmp_path: Path,
) -> None:
    """Deployment drawer shows lineage and toggles unchanged config diff rows.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        selectTab("deployments");
        await settle();
        await openDeployment("4b1f2c3d-0000-4000-8000-000000000044");
        await settle();
        const lineageSteps = document.querySelectorAll(".mc-lineage__step").length;
        const rowsBefore = document.querySelectorAll('[data-table="config-diff"] .mcp-table-row').length;
        document.querySelector('[data-act="toggle-unchanged"]').click();
        await settle();
        const rowsAfter = document.querySelectorAll('[data-table="config-diff"] .mcp-table-row').length;
        return { lineageSteps, rowsBefore, rowsAfter };
    """
    seen = _dom_probed("zenml_open_model_control_plane", body, tmp_path)
    assert seen == {"lineageSteps": 4, "rowsBefore": 1, "rowsAfter": 2}


@needs_jsdom
def test_model_control_plane_confirm_focus_and_drawer_reverse_order(
    tmp_path: Path,
) -> None:
    """Stage confirm focuses checkbox & restores trigger; out-of-order drawer loads don't stall.

    Args:
        tmp_path: Where the served view is written.
    """
    body = """
        startStageChange("production");
        await settle();
        const focusedOnOpen = document.activeElement?.id;
        cancelStageChange();
        await settle();
        const focusedOnCancel = document.activeElement?.id;

        // Reverse-order drawer resolution: open A, then B, resolve B first, resolve A second, reopen A.
        const origCall = app.callServerTool.bind(app);
        let releaseA;
        const gateA = new Promise((r) => { releaseA = r; });
        app.callServerTool = async (req) => {
          if (req.arguments?.deployment_id === "dep-a") await gateA;
          return origCall(req);
        };
        const pA = openDeployment("dep-a");
        const pB = openDeployment("dep-b");
        await pB;
        releaseA();
        await pA;
        await openDeployment("dep-a");
        await settle();
        const statusA = deploymentCache.get("dep-a")?.status;
        return { focusedOnOpen, focusedOnCancel, statusA };
    """
    seen = _dom_probed("zenml_open_model_control_plane", body, tmp_path)
    assert seen == {
        "focusedOnOpen": "confirm-replace-check",
        "focusedOnCancel": "stage-trigger",
        "statusA": "ok",
    }
