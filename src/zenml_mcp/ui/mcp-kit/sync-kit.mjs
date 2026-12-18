#!/usr/bin/env node
// Rewrite the mcp-kit blocks inside view HTML files with the current kit.
//
//   node sync-kit.mjs path/to/view.html [more.html ...]
//   node sync-kit.mjs --check path/to/view.html   # exit 1 if a file is stale
//
// A view marks where the kit goes, once inside a <style> and once inside a <script>:
//   <style>/* mcp-kit:start */ /* mcp-kit:end */ …view CSS…</style>
//   <script>/* mcp-kit:start */ /* mcp-kit:end */ …view JS…</script>
// The block inside <style> gets mcp-kit.css; the block inside <script> gets mcp-kit.js.
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const kit = {
  style: readFileSync(join(here, "mcp-kit.css"), "utf8").trim(),
  script: readFileSync(join(here, "mcp-kit.js"), "utf8").trim(),
};
const START = "/* mcp-kit:start */";
const END = "/* mcp-kit:end */";

const args = process.argv.slice(2);
const check = args[0] === "--check";
const files = check ? args.slice(1) : args;
if (!files.length) {
  console.error("usage: node sync-kit.mjs [--check] <view.html> [...]");
  process.exit(2);
}

function sync(html, file) {
  let out = "";
  let pos = 0;
  let count = 0;
  for (;;) {
    const s = html.indexOf(START, pos);
    if (s === -1) break;
    const e = html.indexOf(END, s);
    if (e === -1) throw new Error(`${file}: ${START} without ${END}`);
    // The enclosing element decides which file goes in: the nearest opening tag before the marker.
    const before = html.slice(0, s);
    const lastStyle = before.lastIndexOf("<style");
    const lastScript = before.lastIndexOf("<script");
    if (lastStyle === -1 && lastScript === -1) throw new Error(`${file}: marker at ${s} is outside <style>/<script>`);
    const body = lastStyle > lastScript ? kit.style : kit.script;
    // A literal "</script" or "</style" inside the kit would end the element early.
    if (/<\/(script|style)/i.test(body)) throw new Error("kit contains a closing tag; refusing to inline");
    out += html.slice(pos, s) + START + "\n" + body + "\n" + END;
    pos = e + END.length;
    count++;
  }
  if (!count) throw new Error(`${file}: no ${START} markers found`);
  return out + html.slice(pos);
}

let stale = 0;
for (const file of files) {
  const html = readFileSync(file, "utf8");
  const next = sync(html, file);
  if (next === html) {
    console.log(`up to date  ${file}`);
  } else if (check) {
    console.log(`stale       ${file}`);
    stale++;
  } else {
    writeFileSync(file, next);
    console.log(`synced      ${file}`);
  }
}
process.exit(stale ? 1 : 0);
