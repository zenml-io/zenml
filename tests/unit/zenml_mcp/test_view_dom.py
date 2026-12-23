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

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")

from tests.unit.zenml_mcp.test_new_views import (  # noqa: E402
    STACK,
    VIEWS,
    _hosted,
)


def _has_jsdom() -> bool:
    """Whether Node.js can load jsdom.

    Returns:
        True when `require("jsdom")` (or JSDOM_PATH) resolves.
    """
    if shutil.which("node") is None:
        return False
    target = os.environ.get("JSDOM_PATH", "jsdom")
    found = subprocess.run(
        ["node", "-e", f"require({target!r})"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return found.returncode == 0


needs_jsdom = pytest.mark.skipif(
    not _has_jsdom(), reason="needs Node.js and jsdom"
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


def _dom_probed(
    view: str,
    body: str,
    folder: Path,
    *,
    context: dict[str, Any] | None = None,
) -> Any:
    """What `body`, run in a view on a real DOM, returns.

    Args:
        view: The tool that opens the view.
        body: The JavaScript to run once the view has loaded.
        folder: Where the served view is written.
        context: Optional `structuredContent.context` delivered on tool-result.

    Returns:
        The value the body returned.
    """
    probe = f"await (async () => {{ {_SETTLE} {body} }})()"
    folder.mkdir(parents=True, exist_ok=True)
    extra = ["--context", json.dumps(context)] if context is not None else []
    return _hosted(
        VIEWS[view], {"workspace": "research"}, probe, folder, "--dom", *extra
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
    seen = _dom_probed(
        view,
        body,
        tmp_path,
        context={"is_pro": True, "brand_url": "https://cloud.zenml.io"},
    )
    assert seen == {
        "teardown": {"result": {}},
        "tag": "A",
        "label": "ZenML Cloud",
        "href": "https://cloud.zenml.io/",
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
@pytest.mark.parametrize(
    ("view", "brand_id"),
    [
        ("zenml_open_dag_inspector", "brand"),
        ("zenml_open_stack_explorer", "lockup"),
    ],
)
def test_brand_lockup_unlinked_on_oss_and_linked_on_pro(
    view: str, brand_id: str, tmp_path: Path
) -> None:
    """Brand lockup links out only with a valid http(s) brand_url from context."""
    body = f"""
        const el = document.getElementById({brand_id!r});
        el.click();
        await settle();
        return {{
            href: el.getAttribute("href"),
            role: el.getAttribute("role"),
            label: el.getAttribute("aria-label"),
            links: openedLinks,
        }};
    """
    oss = _dom_probed(
        view,
        body,
        tmp_path / "oss",
        context={
            "is_pro": False,
            "server_version": "0.100.0",
            "features": [],
            "access_level": "full",
            "can_write": True,
            "hosted": False,
            "multi_workspace": False,
            "dashboard_url": "http://localhost:8237",
            "brand_url": None,
        },
    )
    assert oss == {
        "href": None,
        "role": "img",
        "label": "ZenML",
        "links": [],
    }

    bad = _dom_probed(
        view,
        body,
        tmp_path / "bad",
        context={
            "is_pro": True,
            "brand_url": "javascript:alert(1)",
        },
    )
    assert bad["href"] is None
    assert bad["role"] == "img"
    assert bad["links"] == []

    pro = _dom_probed(
        view,
        body,
        tmp_path / "pro",
        context={
            "is_pro": True,
            "server_version": "0.100.0",
            "features": ["model_lineage"],
            "access_level": "read",
            "can_write": False,
            "hosted": True,
            "multi_workspace": True,
            "dashboard_url": "https://cloud.zenml.io/workspaces/ws-1",
            "brand_url": "https://cloud.zenml.io",
        },
    )
    assert pro == {
        "href": "https://cloud.zenml.io/",
        "role": None,
        "label": "ZenML Cloud",
        "links": ["https://cloud.zenml.io/"],
    }


@needs_jsdom
@pytest.mark.parametrize(
    "view", ["zenml_open_dag_inspector", "zenml_open_stack_explorer"]
)
def test_context_result_loads_data_with_zero_js_errors(
    view: str, tmp_path: Path
) -> None:
    """Delivering `structuredContent.context` refreshes data cleanly without JS errors."""
    body = """
        return {
            errors: hostErrors,
            calls: hostCalls.filter((c) => !c.refused).map((c) => c.name),
            loaded: Boolean(state.run || state.stacks?.length),
            kitDirect: K.readContext({ hosted: true, is_pro: true, brand_url: "https://pro.example.com" }),
            credUrl: K.httpUrl("https://user:pass@cloud.zenml.io"),
            hasFeatureProUnknown: K.hasFeature(K.readContext({ is_pro: true, features: null }), "model_lineage"),
            hasFeatureProKnownYes: K.hasFeature(K.readContext({ is_pro: true, features: ["model_lineage"] }), "model_lineage"),
            hasFeatureProKnownNo: K.hasFeature(K.readContext({ is_pro: true, features: [] }), "model_lineage"),
            hasFeatureOss: K.hasFeature(K.readContext({ is_pro: false, features: [] }), "model_lineage"),
            hasFeatureUnknownServer: K.hasFeature(K.readContext({ is_pro: null, features: null }), "model_lineage"),
        };
    """
    seen = _dom_probed(
        view,
        body,
        tmp_path,
        context={
            "is_pro": True,
            "server_version": "0.100.0",
            "features": ["model_lineage"],
            "access_level": "read",
            "can_write": False,
            "hosted": True,
            "multi_workspace": True,
            "dashboard_url": "https://cloud.zenml.io/workspaces/ws-1",
            "brand_url": "https://cloud.zenml.io",
        },
    )
    assert seen["errors"] == []
    assert seen["loaded"] is True
    assert len(seen["calls"]) >= 1
    assert seen["credUrl"] is None
    assert seen["kitDirect"]["brand_url"] == "https://pro.example.com/"
    assert seen["kitDirect"]["hosted"] is True
    assert seen["hasFeatureProUnknown"] is True
    assert seen["hasFeatureProKnownYes"] is True
    assert seen["hasFeatureProKnownNo"] is False
    assert seen["hasFeatureOss"] is False
    assert seen["hasFeatureUnknownServer"] is False


@needs_jsdom
@pytest.mark.parametrize(
    ("view", "brand_id"),
    [
        ("zenml_open_dag_inspector", "brand"),
        ("zenml_open_stack_explorer", "lockup"),
    ],
)
def test_workspace_switch_clears_stale_context_caches_and_omitted_workspace(
    view: str, brand_id: str, tmp_path: Path
) -> None:
    """Switching workspaces (including omitting `workspace`) clears stale state and links."""
    body = f"""
        const el = document.getElementById({brand_id!r});
        const initialHref = el.getAttribute("href");
        // Switch from `research` to `staging` without context in the next result.
        hostNotify("ui/notifications/tool-input", {{ arguments: {{ workspace: "staging" }} }});
        await settle();
        const clearedHref = el.getAttribute("href");
        const clearedCtx = state.context;
        hostNotify("ui/notifications/tool-result", {{ content: [{{ type: "text", text: "opened" }}] }});
        await settle();
        const stagingCalls = hostCalls.filter((c) => c.arguments.workspace === "staging").length;

        // Now switch to an omitted-workspace open ({{}}); obsolete `staging` must not keep forwarding.
        const beforeOmit = hostCalls.length;
        hostNotify("ui/notifications/tool-input", {{ arguments: {{}} }});
        await settle();
        hostNotify("ui/notifications/tool-result", {{ content: [{{ type: "text", text: "opened" }}] }});
        await settle();
        const afterOmit = hostCalls.slice(beforeOmit);
        return {{
            errors: hostErrors,
            initialHref,
            clearedHref,
            clearedCtx,
            stagingCalls,
            omittedForwardedWorkspace: afterOmit.some((c) => "workspace" in c.arguments),
        }};
    """
    seen = _dom_probed(
        view,
        body,
        tmp_path,
        context={
            "is_pro": True,
            "brand_url": "https://cloud.zenml.io",
            "dashboard_url": "https://cloud.zenml.io/workspaces/ws-1",
        },
    )
    assert seen["errors"] == []
    assert seen["initialHref"] == "https://cloud.zenml.io/"
    assert seen["clearedHref"] is None
    assert seen["clearedCtx"] is None
    assert seen["stagingCalls"] >= 1
    assert seen["omittedForwardedWorkspace"] is False
