// createSnapshot({ wait: true }), getMachine and getSnapshot against a local mock.
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import * as sdk from "../dist/index.js";

let calls = [];
let states = []; // the snapshot's state in each answer; the last one stays

const server = http.createServer((req, res) => {
  req.resume().on("end", () => {
    calls.push(`${req.method} ${req.url}`);
    const send = (status, b) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(b)); };
    if (req.url === "/v1/machines/m1") return send(200, { id: "m1", name: "box", state: "running" });
    if (["/v1/machines/m1/snapshots", "/v1/snapshots/s1"].includes(req.url)) {
      return send(200, { id: "s1", state: states.length > 1 ? states.shift() : states[0] });
    }
    send(404, { code: "not_found", detail: "no" });
  });
});

describe("snapshots", () => {
  let client;
  before(() => new Promise((r) => server.listen(0, "127.0.0.1", r)));
  after(() => { server.closeAllConnections(); server.close(); });
  const box = async (...s) => {
    client = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}` });
    const sb = await sdk.Sandbox.connect("m1", { client });
    [calls, states] = [[], s];
    return sb;
  };

  it("is one request without wait", async () => {
    assert.equal((await (await box("creating")).createSnapshot("a")).state, "creating");
    assert.deepEqual(calls, ["POST /v1/machines/m1/snapshots"]);
  });
  it("polls until ready", async () => {
    assert.equal((await (await box("creating", "creating", "ready")).createSnapshot("a", { wait: true })).state, "ready");
    assert.deepEqual(calls, ["POST /v1/machines/m1/snapshots", "GET /v1/snapshots/s1", "GET /v1/snapshots/s1"]);
  });
  it("asks nothing more when already ready", async () => {
    await (await box("ready")).createSnapshot("a", { wait: true });
    assert.equal(calls.length, 1);
  });
  it("rejects on a failed snapshot and at the deadline", async () => {
    await assert.rejects((await box("creating", "error")).createSnapshot("a", { wait: true }), /s1 is error/);
    await assert.rejects((await box("creating")).createSnapshot("a", { wait: true, timeoutMs: 300 }), /s1 is still being created/);
  });
  it("gets one machine and one snapshot", async () => {
    await box("ready");
    assert.equal((await client.getMachine("m1")).name, "box");
    assert.equal((await client.getSnapshot("s1")).id, "s1");
    await assert.rejects(client.getMachine("other"), sdk.NotFoundError);
  });
});
