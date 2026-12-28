// Every image has a fixed size and an explicit loading choice (28 Dec 2026): headers load eagerly,
// the footer and anything else below the fold load lazily, and nothing shifts the layout on load.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";

const ROOT = new URL("../src/", import.meta.url).pathname;
const ABOVE_FOLD = new Set(["components/PublicNav.tsx", "components/AuthFrame.tsx", "components/AppShell.tsx"]);

function files(dir) {
  return readdirSync(dir).flatMap(name => {
    const path = join(dir, name);
    return statSync(path).isDirectory() ? files(path) : /\.tsx$/.test(name) ? [path] : [];
  });
}

test("every page image has width, height and a deliberate loading mode", () => {
  let seen = 0;
  for (const path of files(ROOT)) {
    const rel = path.slice(ROOT.length);
    if (rel.includes("opengraph-image")) continue; // rendered to a PNG on the server, not on a page
    for (const tag of readFileSync(path, "utf8").match(/<(Image|img)\b[^>]*>/g) || []) {
      seen += 1;
      assert.match(tag, /\bwidth=/, `${rel}: ${tag} needs width`);
      assert.match(tag, /\bheight=/, `${rel}: ${tag} needs height`);
      const mode = (tag.match(/loading="(eager|lazy)"/) || [])[1];
      assert.ok(mode, `${rel}: ${tag} needs loading="eager" or loading="lazy"`);
      assert.equal(mode, ABOVE_FOLD.has(rel) ? "eager" : "lazy", `${rel}: wrong loading mode`);
    }
  }
  assert.ok(seen >= 4);
});
