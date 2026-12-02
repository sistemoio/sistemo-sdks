/** sb.files against a local mock of the file routes. */
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { after, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import * as sdk from "../dist/index.js";

const PAGE = 1000;
const sha = (b) => createHash("sha256").update(b).digest("hex");
let st;
const reset = () => {
  st = { files: new Map(), parts: new Map(), puts: [], deletes: 0, fail: [], changing: false, corrupt: false, headers: true, version: 0, gone: false };
};
const info = (p, withSha) => ({
  path: p, name: p.split("/").pop(), type: "file", size: st.files.get(p).length, mode: "0644",
  owner: "root", group: "root", mtime: "2026-12-02T00:00:00Z", ...(withSha ? { sha256: sha(st.files.get(p)) } : {}),
});

const server = createServer(async (req, res) => {
  const bufs = [];
  for await (const c of req) bufs.push(c);
  const body = Buffer.concat(bufs);
  const u = new URL(req.url, "http://x");
  const q = Object.fromEntries(u.searchParams);
  const send = (status, b = "", headers = {}) => {
    res.writeHead(status, headers);
    res.end(Buffer.isBuffer(b) || typeof b === "string" ? b : JSON.stringify(b));
  };
  const err = (status, code) => send(status, { code, detail: code });
  if (u.pathname === "/v1/machines/m1") return send(200, { id: "m1", state: "running" });
  if (st.gone) return err(404, "not_found");
  const route = u.pathname.split("/files")[1];
  if (req.method === "PUT") {
    st.puts.push({ ...q, n: body.length, type: req.headers["content-type"] });
    const data = Buffer.concat([(st.parts.get(q.upload_id) ?? Buffer.alloc(0)).subarray(0, Number(q.offset)), body]);
    st.parts.set(q.upload_id, data);
    if (q.if_absent && st.files.has(q.path)) return err(412, "precondition_failed");
    if (q.final) st.files.set(q.path, st.corrupt ? Buffer.from("corrupt") : data);
    if (st.fail.length) return err(...st.fail.shift());
    return send(200, { upload_id: q.upload_id, next_offset: data.length, file: q.final ? info(q.path, true) : null });
  }
  if (req.method === "DELETE") {
    st.deletes++;
    if (st.fail.length) return err(...st.fail.shift());
    return send(204);
  }
  if (req.method === "POST") return err(409, "file_exists");
  if (route === "") {
    const names = [...st.files.keys()].sort();
    const start = Number(q.cursor ?? 0);
    return send(200, { entries: names.slice(start, start + 2).map((n) => info(n)), next_cursor: start + 2 < names.length ? String(start + 2) : null });
  }
  if (!st.files.has(q.path)) return err(404, "file_not_found");
  if (route === "/stat") return send(200, info(q.path));
  if (st.changing) st.version++;
  const d = st.files.get(q.path);
  const off = Number(q.offset ?? 0);
  const chunk = d.subarray(off, off + PAGE);
  send(200, chunk, st.headers ? {
    "X-File-Truncated": String(off + PAGE < d.length), "X-File-Version": `v${st.version}`,
    "X-Chunk-SHA256": st.corrupt ? "0".repeat(64) : sha(chunk),
  } : {});
});

describe("files", () => {
  let f;
  before(() => new Promise((r) => server.listen(0, "127.0.0.1", r)));
  after(() => { server.closeAllConnections(); server.close(); });
  beforeEach(async () => {
    reset();
    const client = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}`, retryBackoffMs: 1 });
    f = (await sdk.Sandbox.connect("m1", { client })).files;
  });

  it("round-trips bytes exactly", async () => {
    for (const n of [0, 1, PAGE, PAGE + 1, 5 * PAGE]) {
      const data = Uint8Array.from({ length: n }, (_, i) => i % 256);
      assert.equal((await f.writeBytes("/w/a b&c=é%+", data)).size, n);
      assert.deepEqual(new Uint8Array(await f.readBytes("/w/a b&c=é%+")), data);
    }
    assert.equal(st.puts[0].type, "application/octet-stream");
    await f.write("/t", "﻿héé");
    assert.equal(await f.read("/t"), "﻿héé");
    assert.equal(Buffer.from(await f.read("/t", { format: "bytes" })).toString(), "﻿héé");
  });

  it("splits a large write and marks only the last part final", async () => {
    const old = sdk.fileTransfer.partBytes;
    sdk.fileTransfer.partBytes = 100;
    try { await f.writeBytes("/big", new Uint8Array(250)); } finally { sdk.fileTransfer.partBytes = old; }
    assert.deepEqual(st.puts.map((p) => [p.offset, p.n, p.final]), [["0", 100, undefined], ["100", 100, undefined], ["200", 50, "true"]]);
    assert.equal(new Set(st.puts.map((p) => p.upload_id)).size, 1);
  });

  it("repeats a write whose answer was lost, with the same upload_id", async () => {
    st.fail = [[503, "unavailable"]];
    await f.writeBytes("/a", new Uint8Array(3));
    assert.equal(st.puts.length, 2);
    assert.deepEqual(st.puts[0], st.puts[1]);
  });

  it("never retries remove", async () => {
    st.fail = [[503, "unavailable"]];
    await assert.rejects(f.remove("/a"), sdk.APIError);
    assert.equal(st.deletes, 1);
    await f.remove("/a");
  });

  it("reports corruption both ways", async () => {
    st.files.set("/a", Buffer.from("abc"));
    st.corrupt = true;
    await assert.rejects(f.readBytes("/a"), sdk.FileIntegrityError);
    await assert.rejects(f.writeBytes("/b", new Uint8Array(3)), sdk.FileIntegrityError);
    st.corrupt = false;
    await assert.rejects(f.readBytes("/a", { expectedSha256: "0".repeat(64) }), sdk.FileIntegrityError);
    await f.readBytes("/a", { expectedSha256: sha("abc").toUpperCase() });
  });

  it("never mixes two versions, and needs the headers", async () => {
    st.files.set("/a", Buffer.alloc(2 * PAGE));
    st.changing = true;
    await assert.rejects(f.readBytes("/a"), sdk.FileChangedError);
    st.changing = false;
    st.headers = false;
    await assert.rejects(f.readBytes("/a"), /headers are missing/);
  });

  it("maps errors by code", async () => {
    await assert.rejects(f.readBytes("/nope"), (e) => e instanceof sdk.FileNotFoundError && e instanceof sdk.NotFoundError && e.status === 404);
    await assert.rejects(f.mkdir("/d"), sdk.FileExistsError);
    st.files.set("/a", Buffer.alloc(0));
    await assert.rejects(f.writeBytes("/a", new Uint8Array(1), { ifAbsent: true }), sdk.PreconditionFailedError);
  });

  it("exists() is false only for a missing file", async () => {
    st.files.set("/a", Buffer.alloc(0));
    assert.equal(await f.exists("/a"), true);
    assert.equal(await f.exists("/b"), false);
    st.gone = true;
    await assert.rejects(f.exists("/a"), sdk.NotFoundError);
  });

  it("pages a listing", async () => {
    for (let i = 0; i < 5; i++) st.files.set(`/${i}`, Buffer.alloc(0));
    assert.equal((await f.list("/")).nextCursor, "2");
    const all = [];
    for await (const e of f.iter("/")) all.push(e.path);
    assert.deepEqual(all, ["/0", "/1", "/2", "/3", "/4"]);
  });

  it("refuses bad arguments before sending anything", async () => {
    await assert.rejects(f.writeBytes("/a", "text"), sdk.InvalidArgumentError);
    await assert.rejects(f.writeBytes("/a", new Uint8Array(1), { ifSha256: "" }), sdk.InvalidArgumentError);
    await assert.rejects(f.writeBytes("/\udcff", new Uint8Array(1)), sdk.InvalidArgumentError);
    assert.equal(st.puts.length, 0);
  });
});
