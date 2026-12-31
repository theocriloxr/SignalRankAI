import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { isUnknownPagePath, coreEditorialSlugs, workspaceSections } from "../src/lib/known-routes.ts";

test("unknown addresses are answered as 404 before streaming starts", () => {
  for (const path of ["/nothing-here", "/.env", "/x.php", "/wp-login.php", "/pricing/extra", "/app/nothing", "/app/signals/a/b"]) {
    assert.equal(isUnknownPagePath(path), true, path);
  }
  for (const path of ["/", "/pricing", "/faq", "/login", "/track-record", "/app", "/app/signals", "/app/signals/abc123",
    "/app/Settings", "/manifest.webmanifest", "/sw.js", "/brand/icon.svg", "/api/v1/platform/me", "/.well-known/security.txt"]) {
    assert.equal(isUnknownPagePath(path), false, path);
  }
});

test("the route inventory matches the pages that exist", () => {
  const slugPage = readFileSync(new URL("../src/app/[slug]/page.tsx", import.meta.url), "utf8");
  const pagesBlock = slugPage.slice(slugPage.indexOf("...additionalPublicPages"), slugPage.indexOf("export const dynamicParams"));
  const defined = [...pagesBlock.matchAll(/^  ([a-z-]+): \{/gm)].map(match => match[1]);
  assert.deepEqual([...defined].sort(), [...coreEditorialSlugs].sort());
  const workspace = readFileSync(new URL("../src/app/app/[...slug]/page.tsx", import.meta.url), "utf8");
  const set = workspace.slice(workspace.indexOf("new Set(["), workspace.indexOf("]);"));
  const sections = [...set.matchAll(/"([a-z]+)"/g)].map(match => match[1]);
  assert.deepEqual([...sections].sort(), [...workspaceSections].sort());
});
