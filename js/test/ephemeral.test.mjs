// The free plan's daily time: ephemeral machines, keep(), and the daily limit.
import assert from "node:assert/strict";
import http from "node:http";
import { after, before, beforeEach, test } from "node:test";
import { Client, DailyLimitError, QuotaExceededError, RateLimitError, Sandbox } from "../dist/index.js";

let server, client;
let calls = [];
let answers = []; // [status, body, headers], used before the default answer

before(async () => {
  server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (d) => (raw += d));
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : undefined;
      calls.push({ method: req.method, path: req.url, body });
      const [status, out, headers] = answers.shift() ?? [
        req.method === "POST" ? 201 : 200, { id: "m1", state: "running", ephemeral: body?.ephemeral ?? true }, {},
      ];
      res.writeHead(status, { "Content-Type": "application/json", ...headers });
      res.end(JSON.stringify(out));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  client = new Client({ apiKey: "sk_test", baseUrl: `http://127.0.0.1:${server.address().port}` });
});
after(() => { server.closeAllConnections?.(); server.close(); });
beforeEach(() => { calls = []; answers = []; });

test("omitted is not sent: an older API refuses a field it does not know", async () => {
  const sb = await Sandbox.create({ client });
  assert.ok(!("ephemeral" in calls[0].body));
  assert.equal(sb.ephemeral, true); // what the API answered
});

test("both values are sent, and only a boolean", async () => {
  for (const value of [true, false]) {
    calls = [];
    assert.equal((await Sandbox.create({ client, ephemeral: value })).ephemeral, value);
    assert.equal(calls[0].body.ephemeral, value);
  }
  calls = [];
  for (const bad of ["false", 0, null]) await assert.rejects(Sandbox.create({ client, ephemeral: bad }), TypeError);
  assert.equal(calls.length, 0);
});

test("keep, retried when an answer is lost", async () => {
  const sb = await Sandbox.create({ client });
  answers = [[503, { code: "unavailable", detail: "busy" }, { "Retry-After": "0" }]];
  assert.equal(await sb.keep(), sb);
  const patches = calls.filter((c) => c.method === "PATCH");
  assert.equal(patches.length, 2);
  assert.deepEqual(patches[1], { method: "PATCH", path: "/v1/machines/m1", body: { ephemeral: false } });
  assert.equal(sb.ephemeral, false);
});

test("a second kept machine is a quota error, and nothing changed", async () => {
  const sb = await Sandbox.create({ client });
  answers = [[403, { code: "quota_exceeded", detail: "the free plan keeps 1" }, {}]];
  await assert.rejects(sb.keep(), QuotaExceededError);
  assert.equal(sb.ephemeral, true);
});

test("an older API, and connect", async () => {
  answers = [[201, { id: "m1", state: "running" }, {}]];
  assert.equal((await Sandbox.create({ client })).ephemeral, false);
  assert.equal((await Sandbox.connect("m1", { client })).ephemeral, true);
});

test("the daily limit is thrown at once", async () => {
  const used = () => [[429, { code: "daily_limit", detail: "again at 2026-12-31 00:00 UTC", retryable: true }, { "Retry-After": "28800" }]];
  const sb = await Sandbox.create({ client });
  for (const call of [() => Sandbox.create({ client }), () => sb.boot()]) {
    answers = used();
    const began = Date.now();
    await assert.rejects(call(), (e) => {
      assert.ok(e instanceof DailyLimitError && e instanceof RateLimitError);
      assert.equal(e.name, "DailyLimitError");
      assert.equal(e.retryAfter, 28800);
      return true;
    });
    assert.ok(Date.now() - began < 2000);
  }
});
