// The package as a user installs it: `require` and `import` both work and see
// the same API, and its types check in a TypeScript project on the default
// ES2022 lib (0.4.1 — before it, CommonJS got ERR_REQUIRE_ESM and the types
// needed `lib: esnext` for Symbol.asyncDispose).
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, symlinkSync, writeFileSync, rmSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const pkgDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
let dir;

describe("package", () => {
  before(() => {
    dir = mkdtempSync(join(tmpdir(), "sistemo-pkg-"));
    mkdirSync(join(dir, "node_modules", "@sistemo"), { recursive: true });
    symlinkSync(pkgDir, join(dir, "node_modules", "@sistemo", "sdk"), "dir");
  });
  after(() => rmSync(dir, { recursive: true, force: true }));

  it("require() and import() give the same API", () => {
    writeFileSync(join(dir, "c.cjs"), `
      const s = require("@sistemo/sdk");
      const e = new s.PreviewLimitError(409, "x", "preview_limit");
      console.log(JSON.stringify({ keys: Object.keys(s).sort(), sandbox: typeof s.Sandbox,
        sub: e instanceof s.APIError && e instanceof s.SistemoError }));`);
    writeFileSync(join(dir, "m.mjs"), `
      const s = await import("@sistemo/sdk");
      console.log(JSON.stringify({ keys: Object.keys(s).filter((k) => k !== "default").sort() }));`);
    const cjs = JSON.parse(execFileSync(process.execPath, ["c.cjs"], { cwd: dir }).toString());
    const esm = JSON.parse(execFileSync(process.execPath, ["m.mjs"], { cwd: dir }).toString());
    assert.equal(cjs.sandbox, "function");
    assert.equal(cjs.sub, true);
    assert.ok(cjs.keys.length > 20, "the CommonJS build exports almost nothing");
    assert.deepEqual(cjs.keys, esm.keys);
  });

  it("the types check on the default ES2022 lib, without esnext", () => {
    writeFileSync(join(dir, "use.ts"), `
      import { Sandbox, type PreviewOptions } from "@sistemo/sdk";
      const o: PreviewOptions = { expiresIn: 60, allowCidrs: ["203.0.113.0/24"] };
      export async function f(): Promise<void> { const sb = await Sandbox.create(); await sb.preview(3000, o); }`);
    writeFileSync(join(dir, "tsconfig.json"), JSON.stringify({ compilerOptions: {
      target: "ES2022", lib: ["ES2022", "DOM"], module: "NodeNext", moduleResolution: "NodeNext",
      strict: true, noEmit: true, skipLibCheck: false }, files: ["use.ts"] }));
    const tsc = join(pkgDir, "node_modules", "typescript", "bin", "tsc");
    execFileSync(process.execPath, [tsc, "-p", dir], { cwd: dir, stdio: "pipe" });
  });

  it("package.json points every entry at a file the build makes", () => {
    const pkg = JSON.parse(readFileSync(join(pkgDir, "package.json"), "utf8"));
    const entries = [pkg.main, pkg.module, pkg.types, pkg.exports["."].import.default, pkg.exports["."].import.types,
      pkg.exports["."].require.default, pkg.exports["."].require.types];
    for (const e of entries) readFileSync(join(pkgDir, e));
    assert.equal(JSON.parse(readFileSync(join(pkgDir, "dist/cjs/package.json"), "utf8")).type, "commonjs");
  });
});
