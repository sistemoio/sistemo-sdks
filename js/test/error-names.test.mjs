// Every error class reports its own name in e.name (logs, stack traces). Audit
// run 23: a RateLimitError showed up as "APIError" because only the base class
// set a name. Walks every exported SistemoError subclass, so a new class added
// without a name fails here.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import * as sdk from "../dist/index.js";

describe("error names", () => {
  const classes = Object.entries(sdk).filter(
    ([, v]) => typeof v === "function" && (v === sdk.SistemoError || v.prototype instanceof sdk.SistemoError),
  );

  it("finds the error classes (not vacuous)", () => {
    assert.ok(classes.length >= 18, `only ${classes.length} error classes found`);
  });

  for (const [exported, cls] of classes) {
    it(`${exported} reports its own name`, () => {
      const e = cls.prototype instanceof sdk.APIError || cls === sdk.APIError
        ? new cls(429, "slow down", "rate_limited")
        : new cls("x");
      assert.equal(e.name, exported);
      assert.ok(String(e).startsWith(`${exported}:`), String(e));
      assert.ok(e instanceof sdk.SistemoError);
    });
  }
});
