// sb.preview() and sb.previews against a local mock of the preview routes.
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import * as sdk from "../dist/index.js";

const TOKEN = "tok_" + "x".repeat(40);
let st;
const reset = () => { st = { calls: [], answer: null, creates: 0 }; };
reset();

const link = (token = true) => ({
  id: "abcdefghijklmnop", machine_id: "m1", port: 3000, public: false,
  host: "3000-abcdefghijklmnop.sistemo.run", state: "active",
  expires_at: "2026-12-14T10:00:00Z", created_at: "2026-12-14T09:00:00Z",
  revoked_at: null, revoked_reason: null, requests: 3, bytes: 1200,
  ...(token ? { url: `https://3000-abcdefghijklmnop.sistemo.run/#sp=${TOKEN}`, token: TOKEN } : {}),
});

const server = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (c) => (raw += c));
  req.on("end", () => {
    const body = raw ? JSON.parse(raw) : {};
    st.calls.push([req.method, req.url, body]);
    const send = (status, b) => {
      const out = b === undefined ? "" : JSON.stringify(b);
      res.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(out) });
      res.end(out);
    };
    if (req.url === "/v1/machines/m1" && req.method === "GET") return send(200, { id: "m1", state: "running" });
    if (req.url.startsWith("/v1/machines/m1/previews")) {
      if (req.method === "POST") {
        st.creates++;
        if (st.answer) return send(st.answer[0], st.answer[1]);
        return send(201, { ...link(), ...(body.allow_cidrs ? { allow_cidrs: body.allow_cidrs } : {}) });
      }
      if (req.method === "GET") return send(200, { previews: [link(false)], next_cursor: "c2" });
      if (req.method === "DELETE") return send(204);
    }
    send(404, { code: "not_found", detail: "no route" });
  });
});

describe("previews", () => {
  let sb;
  before(() => new Promise((r) => server.listen(0, "127.0.0.1", r)));
  after(() => { server.closeAllConnections(); server.close(); });
  beforeEach(async () => {
    reset();
    const client = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}`, retryBackoffMs: 1 });
    sb = await sdk.Sandbox.connect("m1", { client });
  });

  it("creates with port, lifetime and public", async () => {
    const p = await sb.preview(3000, { expiresIn: 600 });
    const [method, url, body] = st.calls.at(-1);
    assert.deepEqual([method, url], ["POST", "/v1/machines/m1/previews"]);
    assert.deepEqual(body, { port: 3000, expires_in: 600, public: false });
    assert.equal(p.token, TOKEN);
    assert.equal(p.purpose, null); // only a desktop link has one
    assert.ok(p.url.endsWith("#sp=" + TOKEN));
    assert.equal(p.host, "3000-abcdefghijklmnop.sistemo.run");
  });

  it("never prints the token (JSON or inspect)", async () => {
    const p = await sb.preview(3000);
    assert.ok(!JSON.stringify(p).includes(TOKEN));
    const { inspect } = await import("node:util");
    assert.ok(!inspect(p).includes(TOKEN));
  });

  it("lists without tokens, with a cursor", async () => {
    const page = await sb.previews.list({ limit: 10 });
    assert.equal(page.length, 1);
    assert.equal(page[0].token, undefined);
    assert.equal(page[0].url, undefined);
    assert.equal(page.nextCursor, "c2");
    assert.equal(st.calls.at(-1)[1], "/v1/machines/m1/previews?limit=10");
  });

  it("revokes one and all", async () => {
    const p = await sb.preview(3000);
    await sb.previews.revoke(p);
    assert.deepEqual(st.calls.at(-1).slice(0, 2), ["DELETE", "/v1/machines/m1/previews/abcdefghijklmnop"]);
    await sb.previews.revokeAll();
    assert.deepEqual(st.calls.at(-1).slice(0, 2), ["DELETE", "/v1/machines/m1/previews"]);
  });

  it("public on a free account is its own error, not an AuthError", async () => {
    st.answer = [403, { code: "public_preview_requires_payment", detail: "pay" }];
    await assert.rejects(sb.preview(3000, { public: true }), (e) =>
      e instanceof sdk.PublicPreviewRequiresPaymentError && !(e instanceof sdk.AuthError) && e instanceof sdk.APIError);
    st.answer = [403, { code: "public_preview_unavailable", detail: "not yet" }];
    await assert.rejects(sb.preview(3000, { public: true }), (e) =>
      e instanceof sdk.PublicPreviewUnavailableError && !(e instanceof sdk.AuthError));
    st.answer = [403, { code: "forbidden", detail: "read key" }];
    await assert.rejects(sb.preview(3000), sdk.AuthError);
  });

  it("the limit is its own error", async () => {
    st.answer = [409, { code: "preview_limit", detail: "20" }];
    await assert.rejects(sb.preview(3000), sdk.PreviewLimitError);
  });

  it("a failed create is not retried", async () => {
    st.answer = [502, { code: "internal_error", detail: "x" }];
    await assert.rejects(sb.preview(3000), sdk.APIError);
    assert.equal(st.creates, 1);
  });

  it("checks arguments before sending", async () => {
    for (const bad of [0, 65536, "3000", 3000.5, true]) {
      await assert.rejects(sb.preview(bad), sdk.InvalidArgumentError);
    }
    for (const bad of [59, 86401]) {
      await assert.rejects(sb.preview(3000, { expiresIn: bad }), sdk.InvalidArgumentError);
    }
    assert.ok(!st.calls.some((c) => c[0] === "POST"));
  });

  it("sends allowCidrs only when given, and checks it first", async () => {
    let p = await sb.preview(3000, { allowCidrs: ["203.0.113.0/24", "2001:db8::1"] });
    assert.deepEqual(st.calls.at(-1)[2].allow_cidrs, ["203.0.113.0/24", "2001:db8::1"]);
    assert.deepEqual(p.allowCidrs, ["203.0.113.0/24", "2001:db8::1"]);
    p = await sb.preview(3000, { allowCidrs: [] });
    assert.equal("allow_cidrs" in st.calls.at(-1)[2], false);
    assert.deepEqual(p.allowCidrs, []);
    const n = st.calls.length;
    for (const bad of ["203.0.113.0/24", [""], [null], ["10.0.0.0/8", 7], Array.from({ length: 21 }, (_, i) => `10.0.0.${i}`)]) {
      await assert.rejects(sb.preview(3000, { allowCidrs: bad }), sdk.InvalidArgumentError, JSON.stringify(bad));
    }
    assert.equal(st.calls.length, n);
  });

  it("refuses an unknown option instead of ignoring it", async () => {
    for (const bad of [{ expires_in: 60 }, { allow_cidrs: ["203.0.113.0/24"] }, { expiresIn: 60, publik: true }]) {
      await assert.rejects(sb.preview(3000, bad), (e) => e instanceof sdk.InvalidArgumentError &&
        e.message.includes("unknown preview option"), JSON.stringify(bad));
    }
    assert.ok(!st.calls.some((c) => c[0] === "POST"), "a refused option must not reach the API");
    await sb.preview(3000, { expiresIn: 60, public: false, allowCidrs: [] });
    assert.equal(st.calls.filter((c) => c[0] === "POST").length, 1);
  });

  it("has no getHost: a bare host name opens nothing without the token", () => {
    assert.equal(sb.getHost, undefined);
  });
});
