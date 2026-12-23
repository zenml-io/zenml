# mcp-kit

Shared UI kit for the MCP App views: the Kitaru experiment view, the ZenML DAG inspector and the ZenML stack explorer. Plain CSS and vanilla JS, no build step, no dependencies. Source of truth for values: Hashi tokens and the Paper boards K1–K4 (plus SE9–SE20, E7–E15, D8–D25) on page `02 · MCP apps redesign`.

| File | What it is |
|---|---|
| `mcp-kit.css` | Tokens (light, dark), base layer, every component and state, container breakpoints, motion, reduced motion. Every selector is scoped under `.mcp-app`. |
| `mcp-kit.js` | `window.MCPKit`: theme, size reporting, icons, keyed list updates, listbox/tabs keyboard, disclosure, copy, links, shared context (`readContext`, `hasFeature`, `applyBrand`), tooltips. |
| `kit.html` | Test page: every component in every state, light and dark side by side (K1/K2, K3/K4, then the gap boards). Serve the folder and open it. |
| `sync-kit.mjs` | Copies the kit into a view's HTML between marker comments. |

## Inlining into a view

MCP App resources are single HTML documents, and hosts block external loads unless the resource declares them in `_meta.ui.csp`. Inline the kit:

```html
<style>
/* mcp-kit:start */ /* mcp-kit:end */
/* view CSS below */
</style>
…
<script>
/* mcp-kit:start */ /* mcp-kit:end */
// view JS below
</script>
```

```sh
node sync-kit.mjs path/to/experiment_view.html        # rewrite the blocks
node sync-kit.mjs --check path/to/experiment_view.html  # exit 1 when stale (CI)
```

The block inside `<style>` receives `mcp-kit.css`, the block inside `<script>` receives `mcp-kit.js`. Re-running is idempotent. Never edit between the markers in a view; fix the kit and re-sync.

Root element:

```html
<body>
  <div class="mcp-app" data-mcp-app data-brand="kitaru"> … </div>
</body>
```

`.mcp-app` is the scope and the `mcp` size container (`container: mcp / inline-size`), so breakpoints follow the iframe width, not the viewport.

## Host bridge

The kit never talks to the host itself; it takes a `send` / `opener` callback.

```js
const K = window.MCPKit;
// Kitaru (hand-written request()/notify()):
K.applyHostContext(result.hostContext);                  // after ui/initialize
// on ui/notifications/host-context-changed: K.applyHostContext(params)
K.reportSize(root, (height) => notify("ui/notifications/size-changed", { height }));
K.bindLinks(root, (url) => request("ui/open-link", { url }));

// ZenML (ext-apps App class at /* {{EXT_APPS}} */):
app.onhostcontextchanged = (ctx) => K.applyHostContext(ctx);
K.reportSize(root, (height) => app.sendSizeChanged({ height }));  // or keep autoResize and skip this
K.bindLinks(root, (url) => app.openLink({ url }));
```

`applyHostContext` sets `data-theme` (light/dark) and `data-display-mode` on `.mcp-app`. It deliberately ignores host CSS variables and fonts so both views keep Hashi values. Without a host theme, `prefers-color-scheme` applies.

## Naming

- Blocks: `.mcp-<component>`; parts: `.mcp-<component>__<part>`.
- Variants and states are attributes, never modifier classes: `data-variant`, `data-size`, `data-tone`, `data-status`, `data-state`, plus ARIA (`aria-selected`, `aria-expanded`, `aria-pressed`, `aria-busy`, `aria-disabled`, `aria-current`).
- Text utilities: `.text-label`, `.text-body`, `.text-title`, `.text-h20`, `.text-micro`, `.text-label-mono`, `.text-body-mono`, `.tabular`, `.truncate`. Utilities win over component type.
- Mono rule: mono sits 1px under its sans slot (11 in a 12 slot, 13 in a 14 slot). `.mcp-mono` does this inline inside sans text.
- Components read role variables (`--mcp-sel`, `--mcp-tab-line`, `--mcp-trigger-ground`, …) that the theme blocks set; components never test `data-theme` themselves.

## Components

Frame: McpHostFrame (`data-size=inline|fullscreen`, `data-panel-layout=side`, pickers optional, `.mcp-host-frame__content[aria-busy=true]` dims while refreshing), McpBrandMark (lockup links out; mark), McpSection, McpSectionHead, McpTitlePicker.

Controls: McpButton (primary, secondary, outline, ghost; sm, xs), McpIconButton (ghost, outline; `data-role=refresh` + `aria-busy` spins), McpCopyButton, McpSegmented (radiogroup), McpTabs (page, panel; count badge; disabled; optional `.mcp-tabs__indicator` glide), McpSelect / McpSelectTrigger (placeholder via `data-placeholder`) / McpSelectMenu (`__search` header, `__empty`, `__loading`; `data-float` overlays) / McpSelectOption, McpSearchField, McpLink (`.mcp-link`, mono via `data-font=mono`), McpTooltip (`MCPKit.tooltips`).

Data: McpTable (header, row, cell, footer; expandable rows with `__detail > __detail-body` (the header lane is a `columnheader` with a `sr-only` label so cells line up for screen readers, and `__detail` comes after the data cells; values in cells cut to one line, in details they wrap); `data-scroll` + `--mcp-max-h`; `.mcp-table-empty`; skeleton rows `data-skeleton` with bars in column lanes; `data-media` cells with a two-line `__stack` and a status mark aligned to the title line), McpFactRow / `.mcp-drawer__facts`, McpPanelSection (body needs `__body > __inner`), McpDrawer (step, panel; back link `.mcp-drawer__back`; title can mix sans and `.mcp-mono`), McpLinkRow (I/O and "Waits for" rows), McpSchemaField (required/sensitive as McpTag), McpRunCard (progress optional), McpChip, McpTag (neutral, warning, destructive), McpCountBadge, McpStatusPill, McpStatusDot, McpStatusLane, McpStatusMark (status, tile, warn), McpStatusText, McpOverride, McpVerdict, McpDelta, McpEmptyNote, McpMissing.

States: McpStateBanner (loading, empty, error; rich body with `.mcp-code-inline`), McpNotice (neutral, info, destructive; one-line, page), McpSkeleton (line, block, table, `.mcp-skeleton-facts`).

Charts: McpPassFailTally, McpProportionalBar, McpShareBar, McpSplitBar, McpMiniBars, McpDotStrip (good, bad, neutral), McpLegendItem, McpLegendPopover.

Run graph: McpDagStep (completed, failed, running strip, cached, skipped, queued, pending dashed, warn, dimmed, selected), McpDagEdge (failed, running dash flow, lazy, selected, dimmed; `MCPKit.edgePath` draws the rounded elbows), McpArtifactPill and McpArtifactTypeMark (seven types plus unknown), McpTimeline (header with even or value-placed ticks via `MCPKit.timelineTicks`, `__range` end slot, `data-grid` lines; rows with bars, skipped and "Not started" notes, hover, focus, selected, `data-last`), McpRunMeta.

Code: McpCodeBlock (line numbers, error and warn lines, `<mark>` filter matches, fade, copy), McpLogViewer, McpCommandBox, McpViz (caption head) with McpCsv and McpMarkdown bodies.

## Breakpoints

- `≥ 1120` container width: drawers sit beside the content (`data-panel-layout=side`).
- `< 1120`: the drawer replaces the content area. In the experiment view the replay detail is the inline expanded drill-down (E4) below 1120 and the 440px side panel (E11) at 1120 and up; there is no full-width replay drawer.
- `< 640`: narrow rules (secondary table columns hide via `data-priority=secondary`, `--mcp-cols-narrow`, tabs scroll, search collapses to an icon button).

## Fonts

The kit loads Rethink Sans (400–600) and JetBrains Mono (400–500) from `https://fonts.gstatic.com`, so a view that wants them declares `_meta.ui.csp.resourceDomains: ["https://fonts.gstatic.com"]` on its resource. Where the host refuses the origin, `"Rethink Sans Fallback"` and `"JetBrains Mono Fallback"` (local Arial and Menlo with the brand metrics) take over without changing line heights.
