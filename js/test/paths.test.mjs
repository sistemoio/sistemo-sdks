// An id passed to the SDK must stay ONE path segment. Before 0.2.6 the ids
// were interpolated raw, and fetch resolves "..": deleteVolume("../machines/X")
// sent DELETE /v1/machines/X, and "x?y#z" cut the path short.
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { Client, Sandbox, SistemoError, seg } from "../dist/index.js";

describe("seg", () => {
  it("keeps /, ? and # inside one segment", () => {
    assert.equal(seg("../machines/x"), "..%2Fmachines%2Fx");
    assert.equal(seg("x?y=1#z"), "x%3Fy%3D1%23z");
  });
  it("refuses the dot segments and empty", () => {
    for (const bad of ["", ".", ".."]) assert.throws(() => seg(bad), SistemoError);
  });
});

describe("a hostile id reaches the server as one segment", () => {
  const seen = [];
  let server;
  let base;
  before(async () => {
    server = createServer((req, res) => {
      seen.push(`${req.method} ${req.url}`);
      res.writeHead(404, { "content-type": "application/json" });
      res.end(JSON.stringify({ code: "not_found", detail: "no such thing" }));
    });
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    base = `http://127.0.0.1:${server.address().port}`;
  });
  after(() => server.close());

  it("deleteVolume and connect", async () => {
    const c = new Client({ apiKey: "sk_live_test", baseUrl: base, maxRetries: 0 });
    await assert.rejects(c.deleteVolume("../machines/victim"));
    await assert.rejects(Sandbox.connect("x?y=1#z", { client: c }));
    assert.deepEqual(seen, ["DELETE /v1/volumes/..%2Fmachines%2Fvictim", "GET /v1/machines/x%3Fy%3D1%23z"]);
  });
});

describe("every API path encodes what it interpolates", () => {
  const src = readFileSync(new URL("../src/index.ts", import.meta.url), "utf8");
  const lines = src
    .split("\n")
    .filter((l) => !/^\s*(\*|\/\/)/.test(l)) // skip comments
    .filter((l) => l.includes("`/v1/") && l.includes("${"));
  it("finds the paths (a scan of nothing proves nothing)", () => {
    assert.ok(lines.length >= 20, `only ${lines.length} paths found`);
  });
  it("wraps every value in seg(), except the query-string suffixes", () => {
    const raw = lines.flatMap((l) =>
      [...l.matchAll(/\$\{([^}]*)\}/g)]
        .map((m) => m[1])
        .filter((e) => !e.startsWith("seg(") && !/^(q|qs)\b/.test(e) && !e.startsWith("qs ?"))
        .map((e) => `${l.trim()}  →  \${${e}}`),
    );
    assert.deepEqual(raw, []);
  });
});
