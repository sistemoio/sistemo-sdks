/** sb.files against a local mock of the file routes. */
import { spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createServer } from "node:http";
import { after, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import * as sdk from "../dist/index.js";

const PAGE = 1000;
const sha = (b) => createHash("sha256").update(b).digest("hex");
let st;
const reset = () => {
  st = { files: new Map(), parts: new Map(), puts: [], deletes: 0, fail: [], changing: false, corrupt: false, headers: true, version: 0, gone: false, batches: [], dirs: new Set(), missing: undefined, room: 4 << 20 };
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
  if (req.method === "PUT" && st.missing && q.path.startsWith(st.missing)) return err(404, "file_not_found");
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
    st.files.delete(q.path);
    return send(204);
  }
  if (route === "/batch") {
    const { ops } = JSON.parse(body);
    st.batches.push(ops);
    let room = st.room;
    return send(200, { results: ops.map((op) => {
      const r = { path: op.path, ok: true, attempted: true };
      if (op.op === "write" && st.missing && op.path.startsWith(st.missing)) return { ...r, ok: false, code: "file_not_found" };
      if (op.op === "write") { st.files.set(op.path, Buffer.from(op.data, "base64")); return r; }
      const d = st.files.get(op.path);
      if (!d) return { ...r, ok: false, code: "file_not_found" };
      if (d.length > room) return { ...r, ok: false, code: "file_too_large" };
      room -= d.length;
      return d.length ? { ...r, data: d.toString("base64") } : r;
    }) });
  }
  if (route === "/url") { const b = JSON.parse(body); st.expiresIn = b.expires_in; st.ifSha256 = b.if_sha256; return send(200, { url: `http://x/${b.op}${b.path}` }); }
  const dir = (p) => ({ path: p, name: p, type: "dir", size: 0, mode: "0755", owner: "root", group: "root", mtime: "x" });
  if (route === "/mkdir") {
    const p = JSON.parse(body).path;
    if (st.files.has(p) || p === "/d") return err(409, "file_exists");
    st.dirs.add(p);
    st.missing = undefined;
    return send(200, dir(p));
  }
  if (route === "/stat" && st.dirs.has(q.path)) return send(200, dir(q.path));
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
    "X-File-Truncated": String(off + PAGE < d.length), "X-File-Size": String(d.length), "X-File-Version": `v${st.version}`,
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
      assert.equal((await f.write("/w/a b&c=é%+", data)).size, n);
      assert.deepEqual(new Uint8Array(await f.read("/w/a b&c=é%+", { format: "bytes" })), data);
    }
    assert.equal(st.puts[0].type, "application/octet-stream");
    await f.write("/t", "﻿héé");
    assert.equal(await f.read("/t"), "﻿héé");
    assert.equal(Buffer.from(await f.read("/t", { format: "bytes" })).toString(), "﻿héé");
  });

  it("splits a large write and marks only the last part final", async () => {
    const old = sdk.fileTransfer.partBytes;
    sdk.fileTransfer.partBytes = 100;
    try { await f.write("/big", new Uint8Array(250)); } finally { sdk.fileTransfer.partBytes = old; }
    assert.deepEqual(st.puts.map((p) => [p.offset, p.n, p.final]), [["0", 100, undefined], ["100", 100, undefined], ["200", 50, "true"]]);
    assert.equal(new Set(st.puts.map((p) => p.upload_id)).size, 1);
  });

  it("repeats a write whose answer was lost, with the same upload_id", async () => {
    st.fail = [[503, "unavailable"]];
    await f.write("/a", new Uint8Array(3));
    assert.equal(st.puts.length, 2);
    assert.deepEqual(st.puts[0], st.puts[1]);
  });

  it("never retries remove", async () => {
    st.fail = [[503, "unavailable"]];
    await assert.rejects(f.remove("/a"), sdk.APIError);
    assert.equal(st.deletes, 1);
    await f.remove("/a");
  });

  // 0.3.3: a text read of bytes that are not UTF-8 threw the decoder's TypeError,
  // which no `instanceof SistemoError` check catches.
  it("a non-UTF-8 text read throws FileEncodingError, and bytes still read", async () => {
    const raw = Buffer.from([0x66, 0xff, 0xfe, 0x6f]);
    st.files.set("/bin", raw);
    await assert.rejects(f.read("/bin"), (e) => {
      assert.ok(e instanceof sdk.FileEncodingError, `got ${e?.constructor?.name}`);
      assert.ok(e instanceof sdk.SistemoError);
      assert.match(e.message, /\/bin.*not UTF-8/);
      assert.ok(e.cause instanceof TypeError, "the decoder's error is kept as cause");
      return true;
    });
    assert.deepEqual(Buffer.from(await f.read("/bin", { format: "bytes" })), raw);
  });

  // Counter-guard: valid UTF-8 (a BOM included) is still text, never this error.
  it("valid UTF-8 text is not mistaken for an encoding error", async () => {
    st.files.set("/ok", Buffer.from("\ufeffhé €", "utf8"));
    assert.equal(await f.read("/ok"), "\ufeffhé €");
  });

  it("reports corruption both ways", async () => {
    st.files.set("/a", Buffer.from("abc"));
    st.corrupt = true;
    await assert.rejects(f.read("/a", { format: "bytes" }), sdk.FileIntegrityError);
    await assert.rejects(f.write("/b", new Uint8Array(3)), sdk.FileIntegrityError);
    st.corrupt = false;
    await assert.rejects(f.read("/a", { format: "bytes", expectedSha256: "0".repeat(64) }), sdk.FileIntegrityError);
    await f.read("/a", { format: "bytes", expectedSha256: sha("abc").toUpperCase() });
  });

  it("never mixes two versions, and needs the headers", async () => {
    st.files.set("/a", Buffer.alloc(2 * PAGE));
    st.changing = true;
    await assert.rejects(f.read("/a", { format: "bytes" }), sdk.FileChangedError);
    st.changing = false;
    st.headers = false;
    await assert.rejects(f.read("/a", { format: "bytes" }), /headers are missing/);
  });

  it("maps errors by code", async () => {
    await assert.rejects(f.read("/nope", { format: "bytes" }), (e) => e instanceof sdk.FileNotFoundError && e instanceof sdk.NotFoundError && e.status === 404);
    await assert.rejects(f.makeDir("/d"), sdk.FileExistsError);
    st.files.set("/a", Buffer.alloc(0));
    await assert.rejects(f.write("/a", new Uint8Array(1), { ifAbsent: true }), sdk.PreconditionFailedError);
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

  const tmp = () => { const d = mkdtempSync(join(tmpdir(), "files-test-")); dirs.push(d); return d; };
  const dirs = [];
  after(() => dirs.forEach((d) => rmSync(d, { recursive: true, force: true })));
  const smallParts = async (fn) => {
    const old = sdk.fileTransfer.partBytes;
    sdk.fileTransfer.partBytes = 100;
    try { return await fn(); } finally { sdk.fileTransfer.partBytes = old; }
  };

  it("streams uploads and downloads with progress", () => smallParts(async () => {
    const d = tmp();
    for (const n of [0, 100, 2501]) {
      const data = randomBytes(n);
      writeFileSync(join(d, "src"), data);
      let last;
      assert.equal((await f.upload(join(d, "src"), "/a", { onProgress: (s, t) => { last = [s, t]; } })).size, n);
      assert.deepEqual(last, [n, n]);
      assert.equal(await f.download("/a", join(d, "dst")), sha(data));
      assert.ok(readFileSync(join(d, "dst")).equals(data));
    }
    assert.deepEqual(readdirSync(d).sort(), ["dst", "src"]);
  }));

  it("resumes a stopped upload where it was", () => smallParts(async () => {
    const src = join(tmp(), "src");
    const data = randomBytes(450);
    writeFileSync(src, data);
    const ac = new AbortController();
    const stopped = await f.upload(src, "/a", { signal: ac.signal, onProgress: (s) => { if (s === 200) ac.abort(); } }).catch((e) => e);
    assert.ok(stopped instanceof sdk.TransferCancelled);
    assert.equal(stopped.offset, 200);
    assert.equal(st.files.has("/a"), false);
    st.puts.length = 0;
    st.fail = [[503, "unavailable"], [503, "unavailable"], [503, "unavailable"]];
    const again = await f.upload(src, "/a", { resume: stopped }).catch((e) => e);
    assert.ok(again instanceof sdk.TransferError && again.cause instanceof sdk.APIError);
    assert.equal((await f.upload(src, "/a", { resume: again })).sha256, sha(data));
    assert.ok(st.files.get("/a").equals(data));
    assert.deepEqual([...new Set(st.puts.map((p) => p.offset))], ["200", "300", "400"]);
    assert.equal(new Set(st.puts.map((p) => p.upload_id)).size, 1);
    st.fail = [[409, "machine_disk_full"]];
    await assert.rejects(f.upload(src, "/b"), sdk.DiskFullError); // an answer, not an interruption
  }));

  it("leaves the old local file when a download fails", async () => {
    const d = tmp();
    const dst = join(d, "dst");
    writeFileSync(dst, "old");
    st.files.set("/a", Buffer.alloc(3 * PAGE));
    st.changing = true;
    await assert.rejects(f.download("/a", dst), sdk.FileChangedError);
    st.changing = false;
    await assert.rejects(f.download("/a", dst, { expectedSha256: "0".repeat(64) }), sdk.FileIntegrityError);
    const ac = new AbortController();
    await assert.rejects(f.download("/a", dst, { signal: ac.signal, onProgress: () => ac.abort() }), sdk.TransferCancelled);
    assert.equal(readFileSync(dst, "utf8"), "old");
    assert.deepEqual(readdirSync(d), ["dst"]);
  });

  it("splits batches and loses nothing", async () => {
    const w = await f.writeFiles(Array.from({ length: 250 }, (_, i) => ({ path: `/${i}`, data: Uint8Array.of(i) })));
    assert.ok(w.length === 250 && w.every((r) => r.ok));
    assert.deepEqual(st.batches.map((b) => b.length), [100, 100, 50]);
    await f.writeFiles([{ path: "/big", data: new Uint8Array(3 << 20).fill(200) }]);
    const got = await f.readFiles([...Array.from({ length: 250 }, (_, i) => `/${i}`), "/none", "/big"]);
    got.slice(0, 250).forEach((r, i) => assert.deepEqual(r.data, Uint8Array.of(i)));
    assert.equal(got[250].code, "file_not_found");
    assert.ok(got[251].data.length === 3 << 20 && got[251].data.every((b) => b === 200));
    st.room = 10;
    for (let i = 0; i < 4; i++) st.files.set(`/r${i}`, Buffer.alloc(6));
    st.files.set("/huge", Buffer.alloc(11));
    assert.deepEqual((await f.readFiles(["/r0", "/r1", "/huge", "/r2", "/r3"])).map((r) => r.ok), [true, true, false, true, true]);
    assert.deepEqual([await f.writeFiles([]), await f.readFiles([])], [[], []]);
    await assert.rejects(f.writeFiles([{ path: "/x", data: new Uint8Array((4 << 20) + 1) }]), sdk.InvalidArgumentError);
  });

  // The sandbox's tar, run here on the mock's files under root.
  const withTar = (root, override) => new sdk.SandboxFiles(
    new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}` }), () => "m1",
    async (script) => {
      if (override) { st.files.set(script.split(" ")[2], override); return { exitCode: 0, stdout: "", stderr: "", lost: false }; }
      for (const [p, d] of st.files) if (p.startsWith("/var/tmp/")) writeFileSync(p.replace("/var/tmp", root), d);
      const r = spawnSync("sh", ["-c", script.replaceAll("/var/tmp/", root + "/")], { encoding: "utf8" });
      for (const n of readdirSync(root)) if (n.startsWith(".sistemo-")) { st.files.set("/var/tmp/" + n, readFileSync(join(root, n))); rmSync(join(root, n)); }
      return { exitCode: r.status, stdout: r.stdout, stderr: r.stderr, lost: false };
    });

  it("round-trips a directory and leaves no archive behind", async () => {
    const [src, root, dst] = [tmp(), tmp(), tmp()];
    mkdirSync(join(src, "sub dir"));
    writeFileSync(join(src, "sub dir/é 'q'"), Buffer.from([0, 255]));
    const t = withTar(root);
    const there = join(root, "it's here");
    await t.uploadDir(src, there);
    await t.downloadDir(there, join(dst, "out"));
    assert.deepEqual(readFileSync(join(dst, "out/sub dir/é 'q'")), Buffer.from([0, 255]));
    assert.deepEqual([...st.files.keys()].filter((p) => p.startsWith("/var/tmp/")), []);
    await assert.rejects(t.downloadDir(root + "/nope", join(dst, "x")), /tar in the sandbox failed/);
    await assert.rejects(t.downloadDir(there, join(dst, "out")), /EEXIST/);
  });

  it("refuses a hostile archive and writes nothing outside", async () => {
    const make = (cmd) => { const d = tmp(); const r = spawnSync("sh", ["-c", cmd], { cwd: d }); assert.equal(r.status, 0, String(r.stderr)); return readFileSync(join(d, "a.tgz")); };
    for (const [name, cmd] of Object.entries({
      "link out": "ln -s ../.. esc && tar -czf a.tgz esc",
      "hard link": "touch x && ln x y && tar -czf a.tgz x y",
      fifo: "mkfifo p && tar -czf a.tgz p",
      "dot dot": "mkdir s && touch evil && cd s && tar -P -czf ../a.tgz ../evil",
      "dot dot inside": "mkdir -p s/t && touch evil && cd s && tar -P -czf ../a.tgz ./t/../../evil",
      absolute: "touch evil && tar -P -czf a.tgz $PWD/evil",
      "our own shape, with a hard link": "mkdir s && touch s/x && ln s/x s/y && tar -czf a.tgz -C s .",
    })) {
      const base = tmp();
      mkdirSync(join(base, "a"));
      await assert.rejects(withTar("", make(cmd)).downloadDir("/d", join(base, "a/b")), sdk.SistemoError, name);
      assert.ok(!existsSync(join(base, "evil")) && !existsSync(join(base, "a/evil")), name);
      assert.ok(!existsSync(join(base, "a/b")), `${name}: refused before unpacking`);
    }
  });

  it("refuses an archive bomb before writing anything", async () => {
    const base = tmp();
    const r = spawnSync("sh", ["-c", "head -c 67108864 /dev/zero > z && tar -czf a.tgz z"], { cwd: base });
    assert.equal(r.status, 0);
    const bomb = readFileSync(join(base, "a.tgz"));
    const out = join(tmp(), "out");
    await assert.rejects(withTar("", bomb).downloadDir("/d", out, { maxBytes: 32 << 20 }), /more than/);
    await assert.rejects(withTar("", Buffer.from("not a tar")).downloadDir("/d", out), sdk.SistemoError);
    await assert.rejects(withTar("", bomb.subarray(0, bomb.length - 100)).downloadDir("/d", out), sdk.SistemoError);
    assert.ok(!existsSync(out));
  });

  it("creates missing parents", async () => {
    st.missing = "/new/";
    await f.write("/new/deep/a", "1");
    assert.deepEqual([...st.dirs], ["/new/deep"]);
    st.missing = "/many/";
    const r = await f.writeFiles([{ path: "/ok", data: "é" }, { path: "/many/a", data: "a" }, { path: "/many/b", data: "b" }]);
    assert.deepEqual(r.map((x) => [x.path, x.ok]), [["/ok", true], ["/many/a", true], ["/many/b", true]]);
    st.missing = "/up/";
    const src = join(tmp(), "s");
    writeFileSync(src, "x");
    await f.upload(src, "/up/s");
    st.missing = "r";
    await assert.rejects(f.write("relative", ""), sdk.FileNotFoundError); // nothing to create: the error stands
  });

  it("makeDir tells a new directory, an old one and a file apart", async () => {
    assert.equal(await f.makeDir("/x/y"), true);
    assert.equal(await f.makeDir("/x/y"), false);
    st.files.set("/file", Buffer.alloc(0));
    await assert.rejects(f.makeDir("/file"), sdk.FileExistsError);
  });

  it("never repairs text", async () => {
    await f.write("/bin", Uint8Array.of(255, 0));
    await assert.rejects(f.read("/bin"), (e) => {
      assert.ok(e instanceof sdk.FileEncodingError);
      assert.ok(e instanceof sdk.SistemoError);
      assert.equal(e.name, "FileEncodingError");
      assert.match(String(e), /^FileEncodingError: \/bin is not UTF-8 text/);
      assert.ok(e.cause instanceof TypeError);
      return true;
    });
    assert.deepEqual(new Uint8Array(await f.read("/bin", { format: "bytes" })), Uint8Array.of(255, 0));
    await f.write("/ok", "hé");
    assert.equal(await f.read("/ok"), "hé");
    await assert.rejects(f.read("/bin", { format: "stream" }), sdk.InvalidArgumentError);
  });

  it("makes signed URLs", async () => {
    assert.equal(await f.downloadUrl("/a"), "http://x/download/a");
    assert.equal(st.expiresIn, 900);
    assert.equal(await f.uploadUrl("/a", 5), "http://x/upload/a");
    assert.equal(st.expiresIn, 5);
    await f.downloadUrl("/a", { expiresIn: 7 });
    assert.equal(st.expiresIn, 7);
    assert.equal(st.ifSha256, undefined);
    await f.downloadUrl("/a", { ifSha256: "ab" });
    assert.deepEqual([st.ifSha256, st.expiresIn], ["ab", 900]);
    await f.uploadUrl("/a", {});
    assert.equal(st.expiresIn, 900);
  });

  it("refuses bad arguments before sending anything", async () => {
    await assert.rejects(f.write("/a", 5), sdk.InvalidArgumentError);
    await assert.rejects(f.write("/a", new Uint8Array(1), { ifSha256: "" }), sdk.InvalidArgumentError);
    await assert.rejects(f.write("/\udcff", new Uint8Array(1)), sdk.InvalidArgumentError);
    assert.equal(st.puts.length, 0);
  });
});
