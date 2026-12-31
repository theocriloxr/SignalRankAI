// 21 Dec 2026: canonicals were relative and /robots.txt, /sitemap.xml answered 200 with HTML.
import test from "node:test";
import assert from "node:assert/strict";
import robots from "../src/app/robots.ts";
import sitemap from "../src/app/sitemap.ts";
import { siteOrigin, DEFAULT_SITE_ORIGIN } from "../src/lib/site-url.ts";
import { isUnknownPagePath } from "../src/lib/known-routes.ts";

test("site origin accepts only a clean https origin", () => {
  assert.equal(siteOrigin(""), DEFAULT_SITE_ORIGIN);
  assert.equal(siteOrigin("https://example.com/"), "https://example.com");
  assert.equal(siteOrigin("http://example.com"), DEFAULT_SITE_ORIGIN);
  assert.equal(siteOrigin("https://u:p@example.com"), DEFAULT_SITE_ORIGIN);
  assert.equal(siteOrigin("https://example.com/path"), DEFAULT_SITE_ORIGIN);
});

test("robots keeps accounts and the API out and points at the sitemap", () => {
  const r = robots();
  for (const path of ["/app", "/api/", "/login"]) assert.ok(r.rules.disallow.includes(path), path);
  assert.equal(r.sitemap, `${siteOrigin()}/sitemap.xml`);
});

test("sitemap lists only real public pages, absolute and unique", () => {
  const urls = sitemap().map(e => e.url);
  assert.equal(new Set(urls).size, urls.length);
  assert.ok(urls.includes(`${siteOrigin()}/`) && urls.includes(`${siteOrigin()}/pricing`));
  for (const url of urls) {
    assert.ok(url.startsWith(`${siteOrigin()}/`), url);
    const path = url.slice(siteOrigin().length);
    assert.ok(!path.startsWith("/app") && !path.startsWith("/login"), path);
    if (!["/terms", "/privacy", "/cookies", "/billing-policy", "/risk-disclosure", "/accessibility"].includes(path)) {
      assert.equal(isUnknownPagePath(path), false, path);
    }
  }
});

test("metadata routes are not treated as unknown pages", () => {
  for (const path of ["/robots.txt", "/sitemap.xml", "/opengraph-image"]) assert.equal(isUnknownPagePath(path), false, path);
});

test("security.txt follows RFC 9116", async () => {
  const { securityTxt } = await import("../src/lib/security-txt.ts");
  const body = securityTxt("https://www.signalrank.criloxsolutions.com", new Date("2026-12-22T00:00:00Z"));
  assert.match(body, /^Contact: mailto:/m);
  assert.match(body, /^Expires: 2027-06-20T00:00:00\.000Z$/m);
  assert.match(body, /^Canonical: https:\/\/www\.signalrank\.criloxsolutions\.com\/\.well-known\/security\.txt$/m);
});
