/**
 * Async exec tests for @sistemo/sdk against a mock control plane.
 * Run: npm test
 */

import { createServer } from "node:http";
import { after, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  APIError,
  AsyncExecUnsupportedError,
  InvalidArgumentError,
  ExecStartUnconfirmed,
  GoneError,
  JobTimeout,
  NotFoundError,
  Sandbox,
  startLookup,
} from "../dist/index.js";

const scene = {};

function jobRec(state = "running", exitCode = null, extra = {}) {
  return {
    exec_id: "11111111-2222-3333-4444-555555555555",
    machine_id: "m1",
    state,
    exit_code: exitCode,
    stdout_bytes: 0,
    stderr_bytes: 0,
    truncated: false,
    ...extra,
  };
}

function page(offset, bytes, eof = false) {
  return {
    stream: "stdout",
    offset,
    next_offset: offset + bytes.length,
    data: Buffer.from(bytes).toString("base64"),
    eof,
  };
}

let server, baseUrl;

before(async () => {
  server = createServer((req, res) => {
    const url = new URL(req.url, "http://x");
    const send = (status, body) => {
      const raw = JSON.stringify(body);
      res.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(raw) });
      res.end(raw);
    };
    let bodyChunks = [];
    req.on("data", (c) => bodyChunks.push(c));
    req.on("end", () => {
      if (req.method === "POST" && url.pathname.endsWith("/execs")) {
        let parsed = {};
        try { parsed = JSON.parse(Buffer.concat(bodyChunks).toString() || "{}"); } catch { /* ignore */ }
        (scene.starts ??= []).push(parsed.exec_id);
        (scene.startBodies ??= []).push(parsed);
        if (scene.startDrop) {
          // The POST arrived and the reply is lost: close without answering.
          return req.socket.destroy();
        }
        if (scene.startRaw) {
          // A proxy's answer: not JSON, not the API's error shape.
          const [status, raw] = scene.startRaw;
          res.writeHead(status, { "content-type": "text/html", "content-length": Buffer.byteLength(raw) });
          return res.end(raw);
        }
        if (scene.startStatus) return send(scene.startStatus, scene.startBody ?? {});
        return send(202, { ...scene.job, exec_id: parsed.exec_id ?? scene.job.exec_id });
      }
      if (req.method === "POST") return send(201, { id: "m1", state: "running" });
      if (req.method === "DELETE") return send(200, scene.cancelled ?? scene.job);
      if (url.pathname.endsWith("/output")) {
        const offset = Number(url.searchParams.get("offset") ?? 0);
        (scene.limits ??= []).push(url.searchParams.get("limit"));
        const found = (scene.pages ?? []).find((p) => p.offset === offset);
        return send(200, found ?? { stream: "stdout", offset, next_offset: offset, data: "", eof: true });
      }
      if (url.pathname.endsWith("/execs")) return send(200, { execs: [scene.job] });
      (scene.gets ??= []).push(url.pathname);
      return send(200, scene.getJob ?? scene.job);
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});

after(() => server.close());
beforeEach(() => {
  for (const k of Object.keys(scene)) delete scene[k];
  scene.job = jobRec();
  startLookup.ms = 0;
  startLookup.intervalMs = 0;
});

// A real Sandbox via the documented entry point, so the test exercises the
// same construction path a user gets.
async function newSandbox() {
  return await Sandbox.create({ apiKey: "sk_live_test", baseUrl });
}

describe("the exit-code contract", () => {
  it("a running job has no exit code — null, never 0", async () => {
    const sb = await newSandbox();
    const j = await sb.job("x");
    assert.equal(j.exitCode, null);
    assert.equal(j.done, false);
    assert.equal(j.ok, false);
  });

  it("lost is not failed, and is never ok", async () => {
    scene.job = jobRec("lost");
    const sb = await newSandbox();
    const j = await sb.job("x");
    assert.equal(j.done, true);
    assert.equal(j.lost, true);
    assert.equal(j.exitCode, null);
    assert.equal(j.ok, false, "a lost job must never report ok — we do not know that it worked");
  });

  it("run() lost is not a minus-one exit", async () => {
    scene.job = jobRec("lost");
    scene.pages = [page(0, Buffer.alloc(0), true)];
    const sb = await newSandbox();
    const r = await sb.run("whatever");
    assert.equal(r.lost, true);
    assert.equal(r.exitCode, -1);
    assert.equal(r.exitCode === -1 && r.lost, true);
  });

  it("run() genuine minus-one is not lost", async () => {
    scene.job = jobRec("failed", -1);
    scene.pages = [page(0, Buffer.alloc(0), true)];
    const sb = await newSandbox();
    const r = await sb.run("whatever");
    assert.equal(r.lost, false);
    assert.equal(r.exitCode, -1);
  });

  it("oom_killed reaches the job and run()", async () => {
    scene.job = jobRec("failed", 137, { oom_killed: true });
    scene.pages = [page(0, Buffer.alloc(0), true)];
    const sb = await newSandbox();
    assert.equal((await sb.job("x")).oomKilled, true);
    const r = await sb.run("whatever");
    assert.equal(r.oomKilled, true);
    assert.equal(r.exitCode, 137);
    scene.job = jobRec("failed", 137);
    assert.equal((await sb.run("whatever")).oomKilled, false, "a plain 137 is not an OOM kill");
  });

  it("a failed job is done but not ok", async () => {
    scene.job = jobRec("failed", 7);
    const sb = await newSandbox();
    const j = await sb.job("x");
    assert.equal(j.done, true);
    assert.equal(j.ok, false);
    assert.equal(j.exitCode, 7);
  });

  it("a succeeded job is ok", async () => {
    scene.job = jobRec("succeeded", 0);
    const sb = await newSandbox();
    assert.equal((await sb.job("x")).ok, true);
  });
});

describe("streaming", () => {
  it("decodes a multi-byte character split across two pages", async () => {
    // '€' is three bytes; splitting it is rare enough to survive testing and
    // common enough to corrupt real logs.
    const euro = Buffer.from("€", "utf8");
    scene.pages = [
      page(0, Buffer.concat([Buffer.from("cost: "), euro.subarray(0, 1)])),
      page(7, Buffer.concat([euro.subarray(1), Buffer.from("9\n")]), true),
    ];
    scene.job = jobRec("succeeded", 0);
    const sb = await newSandbox();
    const j = await sb.job("x");
    let out = "";
    for await (const c of j.stream({ pollIntervalMs: 0 })) out += c;
    assert.equal(out, "cost: €9\n");
  });

  it("an empty page from a running job is not the end", async () => {
    scene.pages = [
      page(0, Buffer.from("start\n")),
      { stream: "stdout", offset: 6, next_offset: 6, data: "", eof: false },
    ];
    scene.job = jobRec("running");
    const sb = await newSandbox();
    const j = await sb.job("x");
    let out = "";
    await assert.rejects(
      async () => {
        for await (const c of j.stream({ pollIntervalMs: 5, timeoutMs: 200 })) out += c;
      },
      JobTimeout,
    );
    assert.equal(out, "start\n", "the stream must not stop on an empty page");
  });

  it("binary output survives the round trip", async () => {
    const raw = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x00, 0xff, 0xfe]);
    scene.pages = [page(0, raw, true)];
    scene.job = jobRec("succeeded", 0);
    const sb = await newSandbox();
    const j = await sb.job("x");
    const parts = [];
    for await (const c of j.streamBytes({ pollIntervalMs: 0 })) parts.push(Buffer.from(c));
    assert.deepEqual(Buffer.concat(parts), raw);
  });

  it("is read in the largest pages the API gives", async () => {
    scene.pages = [page(0, Buffer.from("x"), true)];
    scene.job = jobRec("succeeded", 0);
    const sb = await newSandbox();
    const j = await sb.job("x");
    assert.equal(Buffer.from(await j.output()).toString(), "x");
    for await (const _ of j.streamBytes({ pollIntervalMs: 0 }));
    assert.deepEqual([...new Set(scene.limits)], ["1048576"]);
  });
});

describe("start semantics", () => {
  it("mints an exec_id — without it a lost start response is unrecoverable", async () => {
    const sb = await newSandbox();
    const job = await sb.start("echo hi");
    const ids = (scene.starts ?? []).filter(Boolean);
    assert.ok(ids.length, "start() sent no exec_id");
    assert.equal(job.id, ids[0]);
  });

  // ⚠ Audit AF2 (0.2.4): a reused execId returned the OLD job and the new
  // command never ran. The POST is sent once, so a 409 means the caller reused it.
  for (const code of ["exec_id_in_use", "conflict", undefined]) {
    it(`a reused execId (${code}) throws, never the old job`, async () => {
      scene.startStatus = 409;
      scene.startBody = { code, detail: "exec_id already exists" };
      scene.job = jobRec("running");
      const sb = await newSandbox();
      await assert.rejects(
        () => sb.start("echo B", 120, { execId: scene.job.exec_id }),
        (err) => err instanceof APIError && err.status === 409,
      );
      assert.equal((scene.gets ?? []).length, 0, "must not look the old job up");
      assert.equal((scene.starts ?? []).length, 1);
    });
  }

  it("a 409 on an id the SDK minted is that job, not an error", async () => {
    scene.startStatus = 409;
    scene.startBody = { code: "exec_id_in_use", detail: "exec_id already exists" };
    scene.job = jobRec("running");
    const sb = await newSandbox();
    const job = await sb.start("echo hi");
    assert.equal(job.state, "running");
    assert.ok((scene.gets ?? []).length > 0, "must look the job up");
    assert.equal((scene.starts ?? []).length, 1, "must never re-POST");
  });

  for (const [code, name] of [
    ["too_many_execs", "TooManyExecsError"],
    ["machine_process_limit", "ProcessLimitError"],
    ["machine_disk_full", "DiskFullError"],
    ["machine_out_of_memory", "OutOfMemoryError"],
    ["machine_not_running", "MachineNotRunningError"],
  ]) {
    it(`${code} is not recovered by GET`, async () => {
      const errors = await import("../dist/index.js");
      scene.startStatus = 409;
      scene.startBody = { code, detail: "x" };
      scene.job = jobRec("running");
      const sb = await newSandbox();
      await assert.rejects(() => sb.start("echo hi"), (err) => {
        assert.ok(err instanceof errors[name], `${code} should be ${name}`);
        assert.equal(err.code, code);
        return true;
      });
      assert.equal((scene.gets ?? []).length, 0);
    });
  }

  it("start sends env only when set", async () => {
    scene.job = jobRec("running");
    const sb = await newSandbox();
    await sb.start("echo hi", 120, { env: { FOO: "bar" } });
    assert.deepEqual(scene.startBodies[0].env, { FOO: "bar" });
    assert.equal(scene.startBodies[0].cwd, undefined);
  });

  it("run() polls the minted id when start is unconfirmed", async () => {
    scene.startStatus = 503;
    scene.startBody = {
      error: "could not confirm the command started",
      code: "unavailable",
      exec_id: "server-said-this",
    };
    scene.job = jobRec("succeeded", 0);
    scene.pages = [page(0, Buffer.from("ok\n"), true)];
    const sb = await newSandbox();
    const r = await sb.run("echo hi");
    assert.equal(r.exitCode, 0);
    assert.equal(r.stdout, "ok\n");
    assert.equal((scene.starts ?? []).length, 1);
  });

  it("an unconfirmed start keeps the exec id", async () => {
    scene.startStatus = 503;
    scene.startBody = {
      error: "could not confirm the command started",
      code: "unavailable",
      exec_id: "abc-123",
    };
    const sb = await newSandbox();
    await assert.rejects(
      () => sb.start("./deploy.sh"),
      (e) => {
        assert.ok(e instanceof ExecStartUnconfirmed);
        assert.equal(e.execId, "abc-123");
        return true;
      },
    );
  });

  // ⚠ A 502/504 from the edge after the guest accepted the command is not an
  // answer about the command. run() used to throw a plain APIError and the id it
  // minted was lost, so a caller retrying run() ran the script twice.
  for (const status of [502, 504, 520, 524]) {
    it(`a proxy ${status} on start is looked up by the minted id, never re-POSTed`, async () => {
      scene.startRaw = [status, "<html><body>Bad gateway</body></html>"];
      scene.job = jobRec("succeeded", 0);
      scene.pages = [page(0, Buffer.from("ok\n"), true)];
      const sb = await newSandbox();
      const r = await sb.run("echo hi");
      assert.equal(r.exitCode, 0);
      assert.equal(r.stdout, "ok\n");
      assert.ok((scene.gets ?? []).length > 0, "must look the minted id up");
      assert.equal((scene.starts ?? []).length, 1, "must never re-POST");
    });
  }

  it("a proxy 5xx on a caller-chosen id says it may be running, with the id", async () => {
    scene.startRaw = [502, "<html>Bad gateway</html>"];
    const sb = await newSandbox();
    await assert.rejects(
      () => sb.start("./deploy.sh", 120, { execId: "my-id-1" }),
      (e) => {
        assert.ok(e instanceof ExecStartUnconfirmed);
        assert.equal(e.execId, "my-id-1");
        return true;
      },
    );
    assert.equal((scene.gets ?? []).length, 0);
    assert.equal((scene.starts ?? []).length, 1);
  });

  it("the API's own 5xx is an answer, not looked up (counter-guard)", async () => {
    for (const [status, body] of [
      [503, { code: "no_host_available", detail: "no host" }],
      [500, { code: "internal_error", detail: "boom" }],
    ]) {
      for (const k of ["gets", "starts"]) delete scene[k];
      scene.startStatus = status;
      scene.startBody = body;
      const sb = await newSandbox();
      await assert.rejects(() => sb.start("x"), (e) => !(e instanceof ExecStartUnconfirmed));
      assert.equal((scene.gets ?? []).length, 0, `${status}: an API answer must not be looked up`);
    }
  });

  // ⚠ A caller-chosen id may already name an older job. After a dropped start
  // the SDK looked it up and returned the OLD finished job as this command.
  it("a lost start with a caller-chosen id never returns an older job", async () => {
    scene.startDrop = true;
    scene.job = jobRec("succeeded", 0, { exec_id: "caller-chosen-1" });
    const sb = await newSandbox();
    await assert.rejects(
      () => sb.start("echo NEW", 120, { execId: "caller-chosen-1" }),
      (e) => {
        assert.ok(e instanceof ExecStartUnconfirmed, `got ${e?.constructor?.name}`);
        assert.equal(e.execId, "caller-chosen-1");
        return true;
      },
    );
    assert.equal((scene.gets ?? []).length, 0, "must not look a caller-chosen id up");
    assert.equal((scene.starts ?? []).length, 1);
  });

  it("a lost start with a minted id is looked up (counter-guard)", async () => {
    scene.startDrop = true;
    scene.job = jobRec("succeeded", 0);
    scene.pages = [page(0, Buffer.from("ok\n"), true)];
    const sb = await newSandbox();
    const r = await sb.run("echo hi");
    assert.equal(r.exitCode, 0);
    assert.ok((scene.gets ?? []).length > 0);
  });

  it("an empty execId is refused before sending", async () => {
    const sb = await newSandbox();
    await assert.rejects(() => sb.start("x", 120, { execId: "" }), InvalidArgumentError);
    assert.equal((scene.starts ?? []).length, 0);
  });

  it("a refused id is an InvalidArgumentError, never 'may be running'", async () => {
    const sb = await newSandbox();
    sb.id = "..";
    await assert.rejects(() => sb.start("x"), (e) => {
      assert.ok(e instanceof InvalidArgumentError, `got ${e?.constructor?.name}`);
      assert.ok(!(e instanceof ExecStartUnconfirmed));
      return true;
    });
    assert.equal((scene.starts ?? []).length, 0);
  });

  it("a plain 503 is NOT an unconfirmed start", async () => {
    // ⚠ Only a 503 that NAMES an exec means "it may be running". Dressing up
    // an ordinary "no host available" as a possibly-running command would send
    // callers hunting for a job that was never created.
    scene.startStatus = 503;
    scene.startBody = { detail: "no host available", code: "no_host_available" };
    const sb = await newSandbox();
    await assert.rejects(
      () => sb.start("x"),
      (e) => {
        assert.ok(!(e instanceof ExecStartUnconfirmed), "a plain 503 was reported as an unconfirmed start");
        return true;
      },
    );
  });

  it("an old image is reported as unsupported, not as a retryable fault", async () => {
    scene.startStatus = 501;
    scene.startBody = { detail: "async exec is not available on this guest agent" };
    const sb = await newSandbox();
    await assert.rejects(() => sb.start("x"), AsyncExecUnsupportedError);
  });

  it("reaped output is gone, not missing", async () => {
    scene.startStatus = 410;
    scene.startBody = { detail: "output no longer retained", code: "gone" };
    const sb = await newSandbox();
    await assert.rejects(
      () => sb.start("x"),
      (e) => e instanceof GoneError && !(e instanceof NotFoundError),
    );
  });
});

describe("waiting", () => {
  it("polls before sleeping — a fast command must not wait a full interval", async () => {
    scene.job = jobRec("running");
    scene.getJob = jobRec("succeeded", 0);
    const sb = await newSandbox();
    const j = await sb.start("echo hi");
    assert.equal(j.state, "running");
    const t0 = Date.now();
    await j.wait({ pollIntervalMs: 3000 });
    assert.equal(j.state, "succeeded");
    assert.ok(Date.now() - t0 < 1000, "wait() slept before the first poll");
  });

  it("rechecks fast, then backs off — a command finishing just after the first check costs ~0.1 s, not an interval", async () => {
    scene.job = jobRec("running");
    const sb = await newSandbox();
    const j = await sb.job("x");
    const states = ["running", "running", "succeeded"];
    let calls = 0;
    j.refresh = async () => {
      j.state = states[Math.min(calls++, states.length - 1)];
      return j;
    };
    const t0 = Date.now();
    await j.wait({ pollIntervalMs: 3000 });
    const took = Date.now() - t0;
    assert.equal(j.state, "succeeded");
    // 100 + 200 ms of backoff; the old fixed interval would have slept 6 s.
    assert.ok(took >= 250 && took < 1000, `took ${took}ms`);
  });

  it("returns immediately when already terminal", async () => {
    scene.job = jobRec("succeeded", 0);
    const sb = await newSandbox();
    const j = await sb.job("x");
    assert.equal((await j.wait({ timeoutMs: 10 })).state, "succeeded");
  });

  it("a wait timeout does not stop the job", async () => {
    scene.job = jobRec("running");
    const sb = await newSandbox();
    const j = await sb.job("x");
    await assert.rejects(
      () => j.wait({ timeoutMs: 150, pollIntervalMs: 25 }),
      (e) => e instanceof JobTimeout && /still running/.test(e.message),
    );
  });
});
