import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { optimistic, UNCONFIRMED } from "../src/lib/optimistic.ts";

function harness(send) {
  const log = [];
  return { log, run: () => optimistic({
    apply: () => log.push("apply"), rollback: () => log.push("rollback"), send,
    onFailure: m => log.push(`fail:${m}`), onSuccess: () => log.push("success"),
  }) };
}

test("applies before the request finishes and keeps the change on success", async () => {
  let release;
  const h = harness(() => new Promise(r => { release = r; }));
  const pending = h.run();
  assert.deepEqual(h.log, ["apply"]); // the screen changed while the request is still in flight
  release({ ok: true });
  assert.equal(await pending, true);
  assert.deepEqual(h.log, ["apply", "success"]);
});

test("rolls back with the server's message when it refuses", async () => {
  const h = harness(async () => ({ ok: false, message: "That didn't save." }));
  assert.equal(await h.run(), false);
  assert.deepEqual(h.log, ["apply", "rollback", "fail:That didn't save."]);
});

test("rolls back when the network fails", async () => {
  const h = harness(async () => { throw new Error("offline"); });
  await h.run();
  assert.deepEqual(h.log, ["apply", "rollback", `fail:${UNCONFIRMED}`]);
});

test("the low-stakes edits use it; money and security flows do not", () => {
  const src = p => readFileSync(new URL(`../src/components/${p}`, import.meta.url), "utf8");
  for (const f of ["NotificationPreferences.tsx", "NotificationCenter.tsx", "WatchlistsView.tsx", "AlertRules.tsx", "TradingPreferences.tsx"])
    assert.match(src(f), /optimistic\(/, f);
  for (const f of ["BillingCenter.tsx", "BrokerAccounts.tsx", "AccountSecurity.tsx", "OwnerControls.tsx", "DemoBrokerConnection.tsx"])
    assert.doesNotMatch(src(f), /optimistic\(/, f);
});
