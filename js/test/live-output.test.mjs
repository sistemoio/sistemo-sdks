// run({ onStdout }), Sandbox.create({ volumes }) and the machine list's filters, on a local mock.
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import * as sdk from "../dist/index.js";

let st;
const server = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (c) => (raw += c)).on("end", () => {
    const u = new URL(req.url, "http://x");
    st.calls.push([req.method, u, raw ? JSON.parse(raw) : {}]);
    const send = (status, b) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(b)); };
    const job = { exec_id: "e1", machine_id: "m1", state: "running" };
    if (u.pathname === "/v1/machines") {
      return send(200, req.method === "GET" ? { machines: [{ id: "m1" }], next_cursor: null } : { id: "m1", state: "running" });
    }
    if (u.pathname.endsWith("/output")) {
      if (++st.outputs > st.goneAfter) return send(409, { code: "machine_not_running", detail: "stopped" });
      const data = (st.pages[u.searchParams.get("stream")] ?? []).shift();
      const buf = Buffer.from(data ?? "");
      return send(200, { data: buf.toString("base64"), next_offset: Number(u.searchParams.get("offset")) + buf.length, eof: data === undefined });
    }
    if (req.method === "DELETE") { st.cancelled = true; return send(200, { ...job, state: "cancelled" }); }
    if (req.method === "GET") return send(200, { ...job, state: "succeeded", exit_code: 0 });
    send(202, job);
  });
});

describe("live output, volumes and filters", () => {
  let client;
  before(() => new Promise((r) => server.listen(0, "127.0.0.1", r)));
  after(() => { server.closeAllConnections(); server.close(); });
  beforeEach(() => {
    st = { calls: [], pages: {}, goneAfter: Infinity, outputs: 0, cancelled: false };
    client = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}`, maxRetries: 0 });
  });
  const box = () => sdk.Sandbox.create({ client });

  it("pieces arrive in order and the result has everything", async () => {
    const euro = Buffer.from("€");
    st.pages = { stdout: [Buffer.concat([Buffer.from("a"), euro.subarray(0, 1)]), "", Buffer.concat([euro.subarray(1), Buffer.from("b\n")])], stderr: ["", "warn"] };
    const got = [];
    const r = await (await box()).run("x", { onStdout: (t) => got.push(["out", t]), onStderr: (t) => got.push(["err", t]) });
    assert.deepEqual(got, [["out", "a"], ["err", "warn"], ["out", "€b\n"]]);
    assert.deepEqual([r.stdout, r.stderr, r.exitCode, r.ok], ["a€b\n", "warn", 0, true]);
  });
  it("one callback, and the other stream is still in the result; also as the third argument", async () => {
    for (const args of [(cb) => [{ timeout: 5, onStdout: cb }], (cb) => [5, { onStdout: cb }]]) {
      st.pages = { stdout: ["out"], stderr: ["err"] };
      const got = [];
      const r = await (await box()).run("x", ...args((t) => got.push(t)));
      assert.deepEqual([got, r.stdout, r.stderr], [["out"], "out", "err"]);
      assert.deepEqual(Object.keys(st.calls.find(([m, u]) => m === "POST" && u.pathname.endsWith("/execs"))[2]).sort(), ["exec_id", "script", "timeout_sec"]);
    }
  });
  it("waits for an async callback before the next piece", async () => {
    st.pages = { stdout: ["1", "2"] };
    const got = [];
    await (await box()).run("x", { onStdout: async (t) => { got.push(`<${t}`); await new Promise((r) => setTimeout(r, 20)); got.push(`${t}>`); } });
    assert.deepEqual(got, ["<1", "1>", "<2", "2>"]);
  });
  it("shows a cut last character", async () => {
    st.pages = { stdout: [Buffer.from([97, 0xe2])] };
    const got = [];
    const r = await (await box()).run("x", { onStdout: (t) => got.push(t) });
    assert.deepEqual([got.join(""), r.stdout], ["a\ufffd", "a\ufffd"]);
  });
  it("a callback that throws cancels the command, sync or async", async () => {
    for (const onStdout of [() => { throw new Error("mine"); }, async () => { throw new Error("mine"); }]) {
      st.cancelled = false;
      st.pages = { stdout: ["one", "two"] };
      await assert.rejects((await box()).run("x", { onStdout }), /mine/);
      assert.equal(st.cancelled, true);
    }
  });
  it("a machine that goes away is lost, with what was heard", async () => {
    st.pages = { stdout: ["one", "", "two"] };
    st.goneAfter = 2;
    const got = [];
    const r = await (await box()).run("x", { onStdout: (t) => got.push(t) });
    assert.deepEqual([got, r.stdout, r.lost, r.ok], [["one"], "one", true, false]);
  });
  it("without callbacks nothing changes", async () => {
    st.pages = { stdout: ["out"] };
    const sb = await box();
    st.calls = [];
    await sb.run("x");
    assert.deepEqual(st.calls.map(([m, u]) => `${m} ${u.pathname.endsWith("/output") ? "output" : "exec"}`), ["POST exec", "GET exec", "GET output", "GET output", "GET output"]);
  });
  it("sends volumes in order, and only when given", async () => {
    await sdk.Sandbox.create({ client, volumes: ["v1", "v2"] });
    await box();
    await sdk.Sandbox.create({ client, volumes: [] });
    assert.deepEqual(st.calls.map(([, , b]) => b.volumes), [["v1", "v2"], undefined, undefined]);
    await assert.rejects(sdk.Sandbox.create({ client, volumes: "v1" }), TypeError);
    assert.equal(st.calls.length, 3);
  });
  it("sends the filters, also while iterating", async () => {
    const f = { state: "running", metadata: { job: "a&b=1", empty: "" }, limit: 5 };
    await client.listMachines(f);
    for await (const _ of client.iterMachines(f));
    await client.listMachines();
    const q = st.calls.map(([, u]) => Object.fromEntries([...u.searchParams].sort()));
    const want = { limit: "5", "metadata[empty]": "", "metadata[job]": "a&b=1", state: "running" };
    assert.deepEqual(q, [want, want, {}]);
  });
  it("refuses a filter that could never match", async () => {
    await assert.rejects(client.listMachines({ metadata: { job: 42 } }), sdk.InvalidArgumentError);
    assert.equal(st.calls.length, 0);
  });
});
