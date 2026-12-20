// sb.desktop against a local mock of the desktop routes.
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { execFileSync, spawnSync } from "node:child_process";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import * as sdk from "../dist/index.js";

const PNG = Buffer.from("\x89PNG-fake", "latin1");
const PNG64 = PNG.toString("base64");
let st;
const reset = () => { st = { calls: [], failAt: null, status: null, starting: 0, control: null }; };
reset();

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
    if (req.url === "/v1/machines" && req.method === "POST") return send(201, { id: "m1", state: "running", memory_mb: body.memory_mb });
    if (req.url === "/v1/machines/m1" && req.method === "GET") return send(200, { id: "m1", state: "running" });
    if (/^\/v1\/machines\/m1\/(stop|start)$/.test(req.url) && req.method === "POST") {
      return send(200, { id: "m1", state: req.url.endsWith("stop") ? "stopped" : "running" });
    }
    if (req.url.startsWith("/v1/machines/m1/desktop")) {
      if (req.method === "GET" && st.starting > 0) {
        st.starting--;
        return send(409, { code: "desktop_not_running", detail: "starting" });
      }
      if (st.status) return send(st.status[0], st.status[1]);
      if (req.url.endsWith("/links")) {
        const port = body.mode === "view" ? 6080 : 6081;
        return send(201, { id: "abcdefghijklmnop", port, host: `${port}-abcdefghijklmnop.sistemo.run`, state: "active", purpose: `desktop_${body.mode}`, url: `https://${port}-abcdefghijklmnop.sistemo.run/#sp=tok`, token: "tok" });
      }
      if (req.url.endsWith("/control")) return send(204);
      const acts = body.actions ?? [];
      let cursor = { x: 0, y: 0 };
      for (const a of acts) if ("x" in a) cursor = { x: a.x, y: a.y };
      const r = { running: true, width: 1280, height: 800, cursor, executed: acts.length, error: null, screenshot: null, control: st.control };
      if (st.failAt !== null && st.failAt < acts.length) {
        r.executed = st.failAt;
        r.error = { action: st.failAt, message: `action ${st.failAt}: X connection lost` };
      } else if (body.screenshot) {
        r.screenshot = { format: body.screenshot, width: 1280, height: 800, data: PNG64 };
      }
      return send(200, r);
    }
    send(404, { code: "not_found", detail: "no route" });
  });
});

const desktopCalls = () => st.calls.filter((c) => c[1].includes("/desktop"));

describe("desktop", () => {
  let client, sb;
  before(() => new Promise((r) => server.listen(0, "127.0.0.1", r)));
  after(() => { server.closeAllConnections(); server.close(); });
  beforeEach(async () => {
    reset();
    client = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}`, retryBackoffMs: 1 });
    sb = await sdk.Sandbox.connect("m1", { client });
    sb.desktop.ready = true; // the readiness wait has its own tests
  });

  it("act sends the batch and returns the result", async () => {
    const r = await sb.desktop.act([{ type: "click", x: 5, y: 6 }, { type: "key", keys: "Return" }],
      { screenshot: "png", region: [0, 0, 640, 400] });
    const [method, url, body] = desktopCalls().at(-1);
    assert.deepEqual([method, url], ["POST", "/v1/machines/m1/desktop/actions"]);
    assert.deepEqual(body, { actions: [{ type: "click", x: 5, y: 6 }, { type: "key", keys: "Return" }],
      screenshot: "png", region: [0, 0, 640, 400] });
    assert.deepEqual([r.executed, r.cursor, r.error], [2, { x: 5, y: 6 }, null]);
    assert.deepEqual(Buffer.from(r.screenshot.data), PNG);
    assert.equal(r.screenshot.base64, PNG64);
  });

  it("a failed action is a result, not an exception", async () => {
    st.failAt = 1;
    const r = await sb.desktop.act([{ type: "move", x: 1, y: 1 }, { type: "type", text: "x" }]);
    assert.deepEqual([r.executed, r.error.action], [1, 1]);
  });

  it("is never retried", async () => {
    st.status = [503, { code: "unavailable", detail: "could not confirm the actions ran" }];
    await assert.rejects(sb.desktop.act([{ type: "click" }]), sdk.APIError);
    assert.equal(desktopCalls().length, 1, "a desktop call was sent twice");
  });

  it("maps errors", async () => {
    st.status = [501, { code: "not_implemented", detail: "this machine has no desktop" }];
    await assert.rejects(sb.desktop.status(), sdk.NoDesktopError);
    st.status = [409, { code: "desktop_not_running", detail: "start it" }];
    await assert.rejects(sb.desktop.act([]), sdk.DesktopNotRunningError);
    await assert.rejects(sb.desktop.act({ type: "click" }), sdk.InvalidArgumentError);
  });

  it("helpers", async () => {
    assert.deepEqual(Buffer.from((await sb.desktop.screenshot()).data), PNG);
    await sb.desktop.click(10, 20, { modifiers: ["shift"] });
    assert.deepEqual(desktopCalls().at(-1)[2].actions,
      [{ type: "click", button: "left", count: 1, x: 10, y: 20, modifiers: ["shift"] }]);
    await sb.desktop.key("ctrl+Enter");
    assert.deepEqual(desktopCalls().at(-1)[2].actions, [{ type: "key", keys: "ctrl+Return", repeat: 1 }]);
    await sb.desktop.scroll(-3);
    assert.deepEqual(desktopCalls().at(-1)[2].actions, [{ type: "scroll", dy: -3 }]);
    st.failAt = 0;
    await assert.rejects(sb.desktop.type("hello"), (e) => e instanceof sdk.DesktopActionError && e.result.error.action === 0);
  });

  it("open quotes the url", async () => {
    const seen = [];
    sb.run = async (script) => { seen.push(script); return { exitCode: 0, stderr: "" }; };
    // The desktop holds the sandbox's run through a closure, so swap that.
    const d = new sdk.SandboxDesktop(client, () => "m1", (s) => sb.run(s));
    await d.open("https://example.com/?a=1&b=$(id);rm -rf /'x");
    assert.ok(seen[0].includes(`'https://example.com/?a=1&b=$(id);rm -rf /'\\''x'`), seen[0]);
  });

  it("anthropic: a toolset turn", async () => {
    const blocks = [
      { type: "tool_use", id: "t1", name: "left_click", toolset_name: "computer", input: { coordinate: [5, 6] } },
      { type: "tool_use", id: "t2", name: "type", toolset_name: "computer", input: { text: "hi" } },
      { type: "tool_use", id: "t3", name: "key", toolset_name: "computer", input: { text: "ctrl+Enter" } },
      { type: "tool_use", id: "t4", name: "screenshot", toolset_name: "computer", input: {} },
      { type: "tool_use", id: "t5", name: "cursor_position", toolset_name: "computer", input: {} },
      { type: "tool_use", id: "other", name: "bash", input: { command: "ls" }, toolset_name: "shell" },
    ];
    const out = await sb.desktop.anthropic(blocks);
    assert.deepEqual(out.map((r) => r.tool_use_id), ["t1", "t2", "t3", "t4", "t5"]);
    assert.ok(out.every((r) => r.toolset_name === "computer"));
    assert.equal(out[3].content[0].source.data, PNG64);
    assert.equal(out[4].content[0].text, "X=0, Y=0");
    const calls = desktopCalls();
    assert.equal(calls.length, 2, "one call up to the screenshot, one for the rest");
    assert.deepEqual(calls[0][2].actions, [
      { type: "click", button: "left", count: 1, x: 5, y: 6 },
      { type: "type", text: "hi" },
      { type: "key", keys: "ctrl+Return" },
    ]);
    assert.equal(calls[0][2].screenshot, "png");
  });

  it("anthropic: stops at the first failure and answers every block", async () => {
    st.failAt = 1;
    const out = await sb.desktop.anthropic([
      { id: "a", name: "mouse_move", toolset_name: "computer", input: { coordinate: [1, 1] } },
      { id: "b", name: "type", toolset_name: "computer", input: { text: "x" } },
      { id: "c", name: "key", toolset_name: "computer", input: { text: "Return" } },
      { id: "d", name: "screenshot", toolset_name: "computer", input: {} },
    ]);
    assert.deepEqual(out.map((r) => r.tool_use_id), ["a", "b", "c", "d"]);
    assert.equal(out[0].is_error, undefined);
    assert.equal(out[1].is_error, true);
    assert.match(out[1].content[0].text, /X connection lost/);
    for (const r of out.slice(2)) {
      assert.equal(r.is_error, true);
      assert.match(r.content[0].text, /Not executed/);
    }
  });

  it("anthropic: skips everything but computer calls", async () => {
    const out = await sb.desktop.anthropic([
      { type: "thinking", thinking: "" },
      { type: "text", text: "Clicking the button." },
      { type: "tool_use", id: "mine", name: "lookup", input: { q: "x" } },
      { type: "tool_use", id: "t1", name: "left_click", toolset_name: "computer", input: { coordinate: [1, 2] } },
    ]);
    assert.deepEqual(out.map((r) => r.tool_use_id), ["t1"]);
    assert.equal(out[0].is_error, undefined);
    assert.deepEqual(desktopCalls().at(-1)[2].actions, [{ type: "click", button: "left", count: 1, x: 1, y: 2 }]);
  });

  it("anthropic: keeps each call within the limits", async (t) => {
    const slept = [];
    const real = sdk.SandboxDesktop.sleep;
    sdk.SandboxDesktop.sleep = async (ms) => { slept.push(ms); };
    t.after(() => { sdk.SandboxDesktop.sleep = real; });
    const cu = (id, name, input) => ({ type: "tool_use", id, name, toolset_name: "computer", input });
    const out = await sb.desktop.anthropic([
      cu("w0", "type", { text: "é".repeat(6000) }),                       // 12,000 bytes: two type actions
      ...Array.from({ length: 49 }, (_, i) => cu(`m${i}`, "mouse_move", { coordinate: [i, i] })), // a second call
      cu("w1", "wait", { duration: 30 }),                                 // waited here, never sent
      cu("e", "type", { text: "" }),                                      // nothing to type
      cu("h", "hold_key", { text: "shift", duration: 60 }),               // over the desktop's limit
    ]);
    const calls = desktopCalls();
    assert.deepEqual(calls.map((c) => c[2].actions.length), [50, 1]);
    assert.deepEqual(calls[0][2].actions.slice(0, 2).map((a) => Buffer.byteLength(a.text)), [10000, 2000]);
    assert.deepEqual(slept, [30000]);
    assert.ok(!calls.some((c) => c[2].actions.some((a) => a.type === "wait")));
    assert.deepEqual(out.map((r) => r.is_error ?? false), [...Array(52).fill(false), true]);
    assert.match(out.at(-1).content[0].text, /10 seconds/);
  });

  it("anthropic: the single computer tool", async () => {
    const out = await sb.desktop.anthropic([
      { id: "x", name: "computer", input: { action: "scroll", coordinate: [3, 4], scroll_direction: "up", scroll_amount: 2 } },
      { id: "y", name: "computer", input: { action: "zoom", region: [0, 0, 100, 50] } },
    ]);
    const call = desktopCalls().at(-1)[2];
    assert.deepEqual(call.actions, [{ type: "scroll", x: 3, y: 4, dy: -2 }]);
    assert.deepEqual(call.region, [0, 0, 100, 50]);
    assert.equal(out[0].toolset_name, undefined);
    assert.equal(out[1].content[0].type, "image");
  });

  it("openai: a computer_call", async () => {
    const out = await sb.desktop.openai({ type: "computer_call", call_id: "c1", actions: [
      { type: "click", button: "left", x: 10, y: 20, keys: ["CTRL"] },
      { type: "keypress", keys: ["CTRL", "A"] },
      { type: "scroll", x: 5, y: 5, scroll_x: 0, scroll_y: -250 },
      { type: "type", text: "hi" },
      { type: "screenshot" },
    ] });
    assert.deepEqual(desktopCalls().at(-1)[2].actions, [
      { type: "click", button: "left", x: 10, y: 20, modifiers: ["ctrl"] },
      { type: "key", keys: "ctrl+a" },
      { type: "scroll", x: 5, y: 5, dy: -2 },
      { type: "type", text: "hi" },
    ]);
    assert.equal(out.type, "computer_call_output");
    assert.equal(out.call_id, "c1");
    assert.deepEqual(out.output, { type: "computer_screenshot", image_url: "data:image/png;base64," + PNG64, detail: "original" });
  });

  it("open without a desktop throws and runs nothing", async () => {
    const ran = [];
    const d = new sdk.SandboxDesktop(client, () => "m1", async (x) => { ran.push(x); return { exitCode: 0, stderr: "" }; });
    st.status = [501, { code: "not_implemented", detail: "this machine has no desktop" }];
    await assert.rejects(d.open("https://example.com"), sdk.NoDesktopError);
    assert.deepEqual(ran, []);
  });

  it("the open script reports a browser that cannot start", { skip: process.platform !== "linux" }, async () => {
    let script;
    const d = new sdk.SandboxDesktop(client, () => "m1", async (x) => { script = x; return { exitCode: 0, stderr: "" }; });
    await d.open("https://example.com/");
    const runWith = (body) => {
      const dir = mkdtempSync(join(tmpdir(), "sistemo-open-"));
      try {
        writeFileSync(join(dir, "chromium-desktop"), `#!/bin/sh\n${body}\n`);
        chmodSync(join(dir, "chromium-desktop"), 0o755);
        return spawnSync("sh", ["-c", script], { env: { ...process.env, PATH: `${dir}:${process.env.PATH}` }, encoding: "utf8", timeout: 10_000 });
      } finally { rmSync(dir, { recursive: true, force: true }); }
    };
    const bad = runWith('echo "sandbox failed to start" >&2; exit 3');
    assert.equal(bad.status, 3);
    assert.match(bad.stderr, /sandbox failed to start/);
    assert.equal(runWith("exit 0").status, 0); // handed the URL to the open browser
    assert.equal(runWith("sleep 3").status, 0); // started and still running
  });

  it("open can reuse the tab", async () => {
    let ran = [];
    let focus = 0;
    const d = new sdk.SandboxDesktop(client, () => "m1", async (x) => {
      ran.push(x);
      return { exitCode: x.includes("windowactivate") ? focus : 0, stdout: "640 89\n", stderr: "" };
    });
    await d.open("https://example.com/a", { newTab: false });
    assert.equal(ran.length, 1);
    // ⚠ A click on the address bar, never ctrl+l: the page sees a shortcut first,
    // and the start of the URL was typed into it.
    assert.deepEqual(desktopCalls().at(-1)[2].actions, [
      { type: "click", x: 640, y: 89 }, { type: "key", keys: "ctrl+a" }, { type: "type", text: "https://example.com/a" },
      { type: "key", keys: "Delete" }, { type: "key", keys: "Return" },
    ]);
    st.failAt = 1;
    await assert.rejects(d.open("https://example.com/a", { newTab: false }), sdk.DesktopActionError);
    st.failAt = null;
    ran = [];
    focus = 1; // no browser open yet: start one
    const n = desktopCalls().length;
    await d.open("https://example.com/a", { newTab: false });
    assert.ok(ran[1].includes("setsid chromium-desktop 'https://example.com/a'"), ran[1]);
    assert.equal(desktopCalls().length, n);
  });

  it("a browser that cannot start says so", async () => {
    const d = new sdk.SandboxDesktop(client, () => "m1", async () => ({ exitCode: 3, stdout: "", stderr: "no sandbox\n" }));
    await assert.rejects(d.open("https://example.com"), { name: "DesktopActionError", message: "the browser did not start: no sandbox" });
  });

  it("a failed screenshot is an error to the model", async () => {
    const real = sb.desktop.act.bind(sb.desktop);
    sb.desktop.act = () => real([{ type: "wait", duration_ms: 1 }]);
    const out = await sb.desktop.anthropic([
      { type: "tool_use", id: "t1", name: "zoom", toolset_name: "computer", input: { region: [0, 0, 9000, 10] } },
      { type: "tool_use", id: "t2", name: "left_click", toolset_name: "computer", input: { coordinate: [5, 6] } }]);
    assert.deepEqual(out.map((r) => r.is_error), [true, true]);
    assert.equal(out[0].content[0].text, "no screenshot was returned");
  });

  it("status is not running while the desktop starts", async () => {
    st.starting = 1;
    assert.equal((await sb.desktop.status()).running, false); // threw DesktopNotRunningError in 0.5.1
    assert.equal((await sb.desktop.status()).running, true);
  });

  it("a clone lets the API choose the memory", async () => {
    for (const o of [{ snapshotId: "s" }, { rootVolumeId: "v" }]) {
      await sdk.Sandbox.create({ client, ...o });
      assert.ok(!("memory_mb" in st.calls.at(-1)[2]));
    }
    await sdk.Sandbox.create({ client, snapshotId: "s", memoryMb: 512 });
    assert.equal(st.calls.at(-1)[2].memory_mb, 512);
  });

  it("both SDKs run the same address bar script", () => {
    const root = new URL("../..", import.meta.url).pathname;
    const js = readFileSync(join(root, "js/src/index.ts"), "utf8").match(/ADDRESS_BAR_SCRIPT = String\.raw`([^`]+)`/)[1];
    const py = readFileSync(join(root, "python/sistemo/desktop.py"), "utf8").match(/_ADDRESS_BAR_SCRIPT = r"""([\s\S]+?)"""/)[1];
    assert.equal(js, py);
  });

  it("boot waits for the desktop again", async () => {
    await sb.stop();
    await sb.boot();
    st.starting = 2;
    const n = desktopCalls().length;
    await sb.desktop.click(1, 1);
    assert.deepEqual(desktopCalls().slice(n).map((c) => c[0]), ["GET", "GET", "GET", "POST"]);
  });

  it("DesktopAction refuses what the API refuses", () => {
    const root = new URL("..", import.meta.url).pathname;
    const dir = mkdtempSync(join(root, "test", "types-"));
    try {
      writeFileSync(join(dir, "t.ts"), `import type { DesktopAction } from "../../dist/index.js";
export const ok: DesktopAction[] = [{ type: "drag", path: [[1, 2], [3, 4]], modifiers: ["shift"] }, { type: "mouse_down", button: "right" }];
// @ts-expect-error drag takes no button
export const a: DesktopAction = { type: "drag", path: [[1, 2], [3, 4]], button: "left" };
// @ts-expect-error mouse_down takes no x
export const b: DesktopAction = { type: "mouse_down", x: 1 };
// @ts-expect-error mouse_up takes no y
export const c: DesktopAction = { type: "mouse_up", y: 1 };
`);
      execFileSync(join(root, "node_modules/.bin/tsc"),
        ["--noEmit", "--strict", "--skipLibCheck", "--target", "ES2022", "--module", "ESNext", "--moduleResolution", "Bundler", join(dir, "t.ts")],
        { encoding: "utf8" });
    } finally { rmSync(dir, { recursive: true, force: true }); }
  });

  it("the first action waits for a desktop that is still starting", async () => {
    const s2 = await sdk.Sandbox.connect("m1", { client });
    st.starting = 3;
    await s2.desktop.click(1, 2);
    assert.deepEqual(desktopCalls().map((c) => c[0]), ["GET", "GET", "GET", "GET", "POST"]);
    st.status = [409, { code: "desktop_not_running", detail: "stopped" }];
    const n = desktopCalls().length;
    await assert.rejects(s2.desktop.click(1, 2), sdk.DesktopNotRunningError);
    assert.equal(desktopCalls().length - n, 1, "it waited again");
  });

  it("the wait gives up and the action reports", async () => {
    const s2 = await sdk.Sandbox.connect("m1", { client });
    s2.desktop.readyTimeoutMs = 300;
    st.status = [409, { code: "desktop_not_running", detail: "stopped" }];
    await assert.rejects(s2.desktop.click(1, 2), sdk.DesktopNotRunningError);
  });

  it("links for a person", async () => {
    const view = await sb.desktop.watch();
    assert.deepEqual(desktopCalls().at(-1), ["POST", "/v1/machines/m1/desktop/links", { mode: "view", expires_in: 3600 }]);
    assert.equal(view.purpose, "desktop_view");
    assert.deepEqual([view.port, view.url], [6080, "https://6080-abcdefghijklmnop.sistemo.run/#sp=tok"]);
    assert.ok(!JSON.stringify(view).includes("tok"));
    assert.equal((await sb.desktop.allowControl(600)).port, 6081);
    assert.deepEqual(desktopCalls().at(-1)[2], { mode: "control", expires_in: 600 });
    await sb.desktop.endControl();
    assert.deepEqual(desktopCalls().at(-1).slice(0, 2), ["DELETE", "/v1/machines/m1/desktop/control"]);
    const n = desktopCalls().length;
    for (const bad of [59, 3601, 900.5, "900"]) await assert.rejects(sb.desktop.allowControl(bad), sdk.InvalidArgumentError);
    await assert.rejects(sb.desktop.watch(86401), sdk.InvalidArgumentError);
    assert.equal(desktopCalls().length, n, "a refused lifetime was sent");
    st.status = [503, { code: "unavailable", detail: "could not confirm" }];
    await assert.rejects(sb.desktop.allowControl(), sdk.APIError);
    assert.equal(desktopCalls().length, n + 1, "a link was asked for twice");
  });

  it("a person has control", async () => {
    st.control = { active: true, until: "2026-12-19T14:32:00Z" };
    assert.deepEqual((await sb.desktop.status()).control, st.control);
    st.status = [429, { code: "desktop_taken_over", detail: "a person has control" }];
    const c = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${server.address().port}`, rateLimitWaitMs: 0 });
    const s2 = await sdk.Sandbox.connect("m1", { client: c });
    s2.desktop.ready = true;
    await assert.rejects(s2.desktop.click(1, 1), (e) => e instanceof sdk.DesktopTakenOverError && e instanceof sdk.RateLimitError);
    st.status = [501, { code: "not_implemented", detail: "taking control is not available on this account yet" }];
    await assert.rejects(s2.desktop.allowControl(), (e) => e instanceof sdk.NoDesktopError && /this account/.test(e.message));
  });

  it("a desktop sandbox defaults to 2 GB", async () => {
    for (const [opts, want] of [[{ stack: "desktop" }, 2048], [{}, 1024], [{ stack: "desktop", memoryMb: 4096 }, 4096]]) {
      reset();
      await sdk.Sandbox.create({ client, ...opts });
      const create = st.calls.filter((c) => c[0] === "POST" && c[1] === "/v1/machines").at(-1);
      assert.equal(create[2].memory_mb, want, JSON.stringify(opts));
    }
  });
});

describe("a dead connection", () => {
  it("a read moves to a new one; a write waits the whole timeout", async () => {
    let silentMs = 0;
    const seen = [];
    const srv = http.createServer((req, res) => {
      req.resume();
      seen.push(req.method);
      const wait = silentMs;
      silentMs = 0;
      setTimeout(() => { res.writeHead(200, { "Content-Type": "application/json" }); res.end("{}"); }, wait).unref();
    });
    await new Promise((r) => srv.listen(0, "127.0.0.1", r));
    try {
      const c = new sdk.Client({ apiKey: "k", baseUrl: `http://127.0.0.1:${srv.address().port}`, retryBackoffMs: 1 });
      assert.equal(c.answerStartsWithinMs, 45_000);
      c.answerStartsWithinMs = 200;
      silentMs = 4000;
      const t = Date.now();
      await c.request("GET", "/v1/a");
      assert.ok(Date.now() - t < 3000, "the read waited for the dead connection");
      assert.deepEqual(seen, ["GET", "GET"]);
      silentMs = 800;
      await c.request("POST", "/v1/x", {}, { idempotencyKey: "k" });
      assert.deepEqual(seen, ["GET", "GET", "POST"]);
    } finally { srv.closeAllConnections(); srv.close(); }
  });
});
