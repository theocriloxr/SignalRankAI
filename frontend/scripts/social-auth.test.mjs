import test from "node:test";
import assert from "node:assert/strict";
import { mfaTokenFromHash, socialErrorMessage, socialStartUrl } from "../src/lib/social-auth.ts";

test("start URL carries intent, consent and a local return path", () => {
  assert.equal(socialStartUrl("google", { mode: "login", returnTo: "/app/signals" }),
    "/api/v1/platform/auth/oauth/google/start?intent=login&next=%2Fapp%2Fsignals");
  const register = new URL(socialStartUrl("apple", { mode: "register", returnTo: "/app", marketing: true }), "https://x");
  assert.equal(register.searchParams.get("consent"), "1");
  assert.equal(register.searchParams.get("marketing"), "1");
  assert.equal(socialStartUrl("../x", { mode: "login", returnTo: "/app" }).includes("/oauth/..%2Fx/"), true);
});

test("error codes read as plain sentences, unknown ones get a generic line", () => {
  assert.match(socialErrorMessage("consent_required"), /Tick the agreements/);
  assert.match(socialErrorMessage("<script>"), /couldn't finish signing you in/);
  assert.equal(socialErrorMessage(null), "");
});

test("MFA challenge only accepted from a well-formed fragment", () => {
  assert.equal(mfaTokenFromHash("#mfa=abcdefghijklmnop_-1"), "abcdefghijklmnop_-1");
  for (const bad of ["", "#mfa=short", "#mfa=<img src=x>abcdefghijklmnop", "#other=abcdefghijklmnopqrs"]) assert.equal(mfaTokenFromHash(bad), "");
});
