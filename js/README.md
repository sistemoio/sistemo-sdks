# @sistemo/sdk (JavaScript / TypeScript)

Run AI agents and untrusted code in **real isolated Firecracker microVMs**

```bash
npm install @sistemo/sdk
```

Requires Node 18+ (uses the global `fetch`). Zero runtime dependencies. Works with
`import` and with `require` (0.4.1 and later).

## Quickstart (< 10 lines)

First, get an API key from the dashboard (**Dashboard → API Keys**) and export it:

```bash
export SISTEMO_API_KEY=sk_live_xxxxxxxx
```

Then save this as `hello.mjs` — it is a source file, not something to paste at a shell
prompt. The `.mjs` extension matters: the snippet uses `import` and top-level
`await`, so a plain `.js` file needs `"type": "module"` in your `package.json`.

```js
// hello.mjs
import { Sandbox } from "@sistemo/sdk";

const sb = await Sandbox.create();                  // reads SISTEMO_API_KEY
const res = await sb.run("node -e 'console.log(2 + 2)'");
console.log(res.stdout, res.exitCode);              // "4\n" 0
await sb.close();
```

Then run it:

```bash
node hello.mjs
```

## Configuration

| | |
|---|---|
| `SISTEMO_API_KEY` | your key (`sk_live_…`). Required. |
| `SISTEMO_BASE_URL` | override the API URL (default `https://api.sistemo.io`). |

Or pass them explicitly: `Sandbox.create({ apiKey: "sk_live_…", baseUrl: "https://…" })`.

## API

```ts
const sb = await Sandbox.create({ vcpus: 1, memoryMb: 1024, stack: "base" });
const res = await sb.run("echo hi && uname -a");     // -> { exitCode, stdout, stderr, truncated, requestId, lost, ok } (default 120s, max 24h)
await sb.run("node app.js", 120, { env: { FOO: "bar" }, cwd: "/tmp" });
await sb.run("node app.js", { timeout: 30, env: { FOO: "bar" }, cwd: "/tmp" });
await sb.close();                                    // destroy
```

A **read** API key can list resources but cannot create sandboxes or run code — use a **full** key with the SDK.

## Errors

```ts
import {
  APIError,
  AuthError,
  InsufficientBalanceError,
  QuotaExceededError,
  TooManyExecsError,
} from "@sistemo/sdk";

try {
  const sb = await Sandbox.create();
  await sb.run("...");
} catch (e) {
  // Check QuotaExceededError FIRST — it and AuthError both arrive as 403, but
  // they need opposite handling: an auth failure never succeeds on retry, a
  // quota refusal does once you free the resource it names.
  if (e instanceof QuotaExceededError) { console.log(e.detail); }
  else if (e instanceof InsufficientBalanceError) { /* 402 — top up; freeing machines does not help */ }
  else if (e instanceof TooManyExecsError) { /* 409 — this machine already has 16 commands running; wait */ }
  else if (e instanceof AuthError) { /* 401/403 — key invalid or read-only */ }
  else if (e instanceof APIError) { console.log(e.status, e.detail, e.code, e.requestId, e.retryable, e.docUrl); }
}
```

`QuotaExceededError` means an account limit was reached; `detail` names which
dimension bound and how much is in use. `client.getQuotas()` is
`GET /v1/quotas`: `tier`, `quotas` (used and limit per dimension), and
`per_machine`. `InsufficientBalanceError` is HTTP 402 (top up); it is
not a quota refusal and not an auth failure.

Every request sends `X-Request-Id`. Quote `e.requestId` when you contact support.
On `429`, the client honours `Retry-After` (capped at 60 s) from version 0.1.3.
From 0.3.3 every call waits out a `429` for up to `rateLimitWaitMs` (default 120 s),
exec starts and snapshots included, because a `429` means nothing was done. A
`Retry-After` longer than the wait left (a daily limit) throws
`RateLimitError` at once. Pass `rateLimitWaitMs: 0` to throw on the first `429`.
`e.retryable` and `e.docUrl` come from the API body when it sent them.

Apache-2.0.

## List machines and volumes

Lists are keyset-paginated. `listVolumes()` / `listMachines()` return
`{ volumes|machines, nextCursor }` (`null` means the last page). Walk every
page with `iterVolumes()` / `iterMachines()`. Machines can be filtered by state and
by the metadata they were created with, for example to close what an earlier run
left behind:

```ts
for await (const m of new Client().iterMachines({ state: "running", metadata: { job: "42" } })) {
  await (await Sandbox.connect(m.id)).close();
}
```

```ts
import { Client } from "@sistemo/sdk";

const c = new Client();
const page = await c.listVolumes();               // page.volumes[0].id, page.nextCursor
const next = await c.listVolumes({ cursor: page.nextCursor ?? undefined, limit: 50 });
for await (const vol of c.iterVolumes()) {
  console.log(vol.id);
}
```

## Power, wait, snapshots, images

`stop()` powers the machine off (`POST /v1/machines/{id}/stop`). `boot()`
powers it back on (`POST /v1/machines/{id}/start`). `boot()` is not
`start()`: `start(script)` runs a command inside the guest.

`connect()` is one GET and does not wait. `wait(timeoutMs)` polls
`GET /v1/machines/{id}` until `running`. `timeoutMs` is required.
A machine that is `stopped`, `stopping`, `error`, `destroyed`, or
`destroying` fails immediately — waiting will not start it; call `boot()`
for a stopped machine. Past the deadline the error is `MachineTimeout`.
Create already returns a running machine.

```ts
import { Client, Sandbox } from "@sistemo/sdk";

const sb = await Sandbox.connect(machineId);
await sb.stop();
await sb.boot();
await sb.wait(30_000);

const snap = await sb.createSnapshot("before", { wait: true });  // POST /v1/machines/{id}/snapshots
const page = await sb.listSnapshots();             // { snapshots, nextCursor }
await sb.restoreSnapshot(snap.id);                 // POST /v1/snapshots/{id}/restore
await sb.deleteSnapshot(snap.id);                  // DELETE /v1/snapshots/{id}

for (const image of await new Client().listImages()) {  // GET /v1/images
  console.log(image.name);                         // pass as stack when creating
}
```

`rootVolumeId` on the instance is the disk the machine boots from. Keep it
before `close(true)`: `Sandbox.create({ rootVolumeId })` boots it again.

### On the free plan: keep a machine

Without a card, machines run for a limited time each day. When it ends they are deleted with
their disk, except the one you keep; that one is stopped, and starts again the next day. Data
volumes always stay.

```ts
import { DailyLimitError, Sandbox } from "@sistemo/sdk";

const sb = await Sandbox.create();  // deleted when the time ends: sb.ephemeral is true
await sb.keep();                    // not any more; create({ ephemeral: false }) keeps it from the start

try {
  await (await Sandbox.connect(machineId)).boot();
} catch (e) {
  if (e instanceof DailyLimitError) console.log(e.detail, e.retryAfter);  // seconds until the next day (UTC)
}
```

`(await new Client().getQuotas()).daily` has when the time ends. `keep()` does not stop `close()`,
or the end of an `await using` block, from deleting the machine.

`await using` calls `close()` on Node 24 and later. A close error is
swallowed, matching Python `with`, so it cannot mask the error from the
block:

```js
{
  await using sb = await Sandbox.create();
  await sb.run("uname -a");
}
```

On Node 18–22 the method is there (`sb[Symbol.asyncDispose]()`), but the
`await using` syntax does not parse. Call `close()` in `finally`.

## Long-running commands

`sb.run()` starts a guest job and waits for it on your machine (default **120
seconds**, maximum 24 hours). Each poll is a short request, so a proxy never
holds a connection for the whole command. Pass a longer timeout for installs
and builds:

```ts
const sb = await Sandbox.create();
try {
  const r = await sb.run("npm ci && npm run build", {
    timeout: 3600,
    onStdout: (text) => process.stdout.write(text),   // output as it runs
  });
  console.log(r.exitCode);
} finally {
  await sb.close();
}
```

`sb.start()` returns the handle without waiting, when you want to stream,
cancel, or reconnect:

```ts
const sb = await Sandbox.create();
try {
  const job = await sb.start("npm ci && npm run build", 3600);

  for await (const chunk of job.stream()) process.stdout.write(chunk);

  await job.wait();
  console.log(job.state, job.exitCode);
} finally {
  await sb.close();
}
```

The handle outlives the process that created it. Reconnect with
`Sandbox.connect(machineId)` (one GET; it does not provision a new microVM
and it does not wait for `running` — call `sb.wait(timeoutMs)` first if the
machine may still be starting), then
`sb.job(execId)` or `sb.jobs()` / `sb.iterJobs()`. `jobs()` is a real array
plus `nextCursor`; the guest keeps at most 64, so the default page holds them
all.

```ts
const sb = await Sandbox.connect(machineId);  // GET /v1/machines/{id}
const job = await sb.job(execId);
await job.wait();
```

### Three things worth knowing

**`exitCode` is `null` until it is known** — and `null` forever if the job is
`lost`. It is never `0` as a placeholder, because a zero would read as success.
Branch on `state`, or use `job.ok`.

**`lost` is not `failed`.** `failed` means the command ran and returned non-zero.
`lost` means the machine could not account for it — neither that it ran nor that
it did not. Do not retry blindly and do not assume completion.
If the machine stops while `run()` / `wait()` is polling, the result is
`lost: true` (not a thrown 409). `start()` on a machine that is already
stopped throws `MachineNotRunningError`.

**A failed `start()` may still have started something.** On
`ExecStartUnconfirmed` the command may be running; the error carries the handle:

```ts
let job;
try {
  job = await sb.start("./deploy.sh");
} catch (e) {
  if (!(e instanceof ExecStartUnconfirmed)) throw e;
  job = await sb.job(e.execId);   // find out what actually happened
}
await job.wait();
```

You mint `execId` (a UUID is generated if you omit it). Re-sending the same id
throws `APIError` 409 `exec_id_in_use` and nothing runs — look the first one up
with `job()`. If start throws
`ExecStartUnconfirmed`, poll that id — do not start again.

The 17th concurrent command is `TooManyExecsError` (`too_many_execs`): wait for
one to finish; a new id does not help. `POST /execs` is never retried on HTTP
5xx or a dropped connection. A `429` is waited out: it was refused before
anything ran. A dropped start is recovered by
GET of the minted id (404 is retried for a few seconds — the API can 404 while
still accepting the POST). If that GET also fails, `ExecStartUnconfirmed` carries it.

## Locked network and secrets

By default a machine has the open internet. `network: "locked"` refuses every
outbound connection except HTTP and HTTPS (ports 80 and 443) to the hosts in
`allow`. An entry is an exact host (`pypi.org`) or one leading `*.`
(`*.pythonhosted.org`, which matches subdomains but not the name itself).
A locked machine with an empty `allow` has no public outbound at all.

```ts
const sb = await Sandbox.create({ network: "locked", allow: ["pypi.org", "*.pythonhosted.org"] });
await sb.run("pip install requests");               // allowed
await sb.run("curl -sS https://example.com");       // refused

await sb.setNetwork("locked", ["api.example.com"]); // replaces the WHOLE list
[sb.network, sb.allow];                             // -> ["locked", ["api.example.com"]]

const log = await sb.egress({ action: "blocked", limit: 50 }); // newest first
for (const e of log.activity) console.log(e.at, e.action, e.host);
log.complete; // false when rows may be missing; an empty list means
              // "no outbound calls" only when this is true
```

A refused plain-HTTP call gets `403` with `{"code": "egress_domain_not_allowed"}`;
a refused HTTPS call has its connection closed. A running machine changes
policy in place; a stopped one gets it at its next start.

`setNetwork` is a full replace, so the SDK retries it on a dropped connection or a
5xx/429. If it still fails, `sb.network` / `sb.allow` keep the old policy even
though the host may already have the new one — send the same call again; it
converges. A machine created from a kept root disk of a locked machine must
say `network` explicitly (`network: "locked"` or `"open"`) — the API refuses an implicit one.

**Secrets** are created and rotated in the dashboard; their values are
write-only and no API call ever returns one. The SDK binds them by name, and
each bound secret reaches the machine's commands as an environment variable of
the same name:

```ts
const sb = await Sandbox.create({ secrets: ["API_TOKEN"] });
await sb.run('curl -sS -H "Authorization: Bearer $API_TOKEN" https://api.example.com/v1/orders');

await sb.secrets.bind("STRIPE_KEY");      // -> ["API_TOKEN", "STRIPE_KEY"]
await sb.secrets.unbind("API_TOKEN");     // -> ["STRIPE_KEY"]
sb.secrets.names;                         // names only

await new Client().listSecrets();         // name, custody, hosts, bound_machines — never a value
```

**Box or proxy.** A **box** secret's variable holds the value. A **proxy**
secret's variable holds a placeholder (`sist_ph_…`): the real value is added
only on HTTPS to the secret's hosts, in the place it was created for (a bearer
token, basic auth, a header or a query parameter), so code on the machine can
use it but never read it. A proxy secret needs a locked machine with its hosts
in `allow`. Do not set `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`
or `NODE_EXTRA_CA_CERTS` in a command's env there — the server sets them so
HTTPS clients trust the machine's own certificate authority. See
[Proxy secrets](https://docs.sistemo.io/cloud/proxy-secrets/).

⚠ A bound box secret is readable by anything that runs on that machine — keep the
machine's code and its network policy as tight as the secret is sensitive.
Binding changes the NEXT command; one already running keeps its environment.
At most 16 per machine. Passing `env` with the same name as a bound secret is
a `400`, never a silent override. Every bind and unbind is in the Activity feed
(names only).

## Files

`sb.files` reads and writes files in a **running** sandbox. A relative path
starts at `/root`; every transfer is checked with SHA-256.

```ts
await sb.files.write("/work/in.csv", "a,b\n1,2\n");    // string or Uint8Array; parents are created
await sb.run("python3 /work/job.py");
const text = await sb.files.read("/work/report.txt");
const data = await sb.files.read("/work/out.parquet", { format: "bytes" });

await sb.files.write("/work/lock", "", { ifAbsent: true }); // PreconditionFailedError if it exists
for await (const f of sb.files.iter("/work", { depth: 2 })) console.log(f.path, f.size, f.mode);
```

| | |
|---|---|
| `read`, `write`, `readFiles`, `writeFiles` | small and medium files, in memory |
| `upload`, `download` | local files of any size, streamed, with progress, cancel and resume (Node, Bun, Deno) |
| `uploadDir`, `downloadDir` | whole directories (needs `tar` locally) |
| `list`, `iter`, `getInfo`, `exists` | look around |
| `makeDir`, `rename`, `remove`, `chmod` | change things |
| `downloadUrl`, `uploadUrl` | one file, once, without an API key |

```ts
const opts = { onProgress: (sent: number, total: number) => console.log(sent, total) };
await sb.files.upload("big.tar", "/work/big.tar", opts).catch((e) => {
  if (!(e instanceof TransferError)) throw e;         // network, or an aborted signal
  return sb.files.upload("big.tar", "/work/big.tar", { ...opts, resume: e });
});

await sb.files.uploadDir("./src", "/work/src");
await sb.files.downloadDir("/work/out", "./out");     // ./out must not exist; links are refused

for (const r of await sb.files.writeFiles([{ path: "/work/a", data: "1" }])) if (!r.ok) console.log(r.path, r.code);

const link = await sb.files.downloadUrl("/work/out.parquet"); // one GET, 15 minutes
```

A missing file throws `FileNotFoundError`. A write appears complete or not at
all, and is retried safely; `remove` is never retried. `read` of text that is not
UTF-8 throws `FileEncodingError` (the decoder error is `cause`) instead of
replacing bytes. Read that file with `{ format: "bytes" }`.

## Preview links

`sb.preview(port)` gives a private, expiring HTTPS link to a port inside a
**running** sandbox — to look at a web app an agent just built. Your app may
listen on `localhost` or `0.0.0.0`.

```ts
await sb.run("cd /work/app && nohup npm run dev -- --port 3000 >/tmp/dev.log 2>&1 &");
const link = await sb.preview(3000, { expiresIn: 3600 }); // 60 s to 24 h, default 1 h
console.log(link.url); // open in a new tab: https://3000-<id>.sistemo.run/#sp=<token>
link.token;            // programs: send it as the X-Sistemo-Preview-Token header to https://<link.host>/

await sb.previews.list();   // newest first; never a token
await sb.previews.revoke(link);
await sb.previews.revokeAll();
```

- The token is shown **once**, in the link `preview()` returns (and is not printed by `console.log` or `JSON.stringify`), and opens HTTP to
  that one port — nothing else in the sandbox. In `url` it sits after `#`, which a
  browser never sends to a server.
- A link stops working when it expires, when you revoke it, and when the sandbox
  stops. A restarted sandbox needs a new link.
- A sandbox may have 20 open links, on at most 5 ports (`PreviewLimitError`).
- ⚠ **Your app sees every visitor as `127.0.0.1`.** Turn off anything that trusts
  localhost — a debug console, an admin page without a login — before you share a
  link.
- `{ public: true }` needs no token. It is for paid accounts:
  `PublicPreviewRequiresPaymentError` otherwise (not an `AuthError` — your key is
  fine), `PublicPreviewUnavailableError` while public links are not offered.
- `allowCidrs` limits who may open a link: up to 20 CIDRs or single addresses, IPv4
  or IPv6 (`sb.preview(3000, { allowCidrs: ["203.0.113.0/24"] })`). A visitor from anywhere else is
  refused (403) even with the token.
- Open a link in a tab, not an iframe.

## Desktop

A `desktop` sandbox has a screen (1280x800), a mouse, a keyboard and Chromium.
`sb.desktop` drives it. One call runs a batch of actions in order and can take one
screenshot at the end, so one turn of an agent is one request.

```ts
const sb = await Sandbox.create({ stack: "desktop" });   // 2 GB by default for this image
await sb.desktop.open("https://example.com");
await sb.desktop.click(640, 400);
await sb.desktop.type("hello");
await sb.desktop.key("ctrl+Return");
const shot = await sb.desktop.screenshot();               // shot.data: Uint8Array, shot.base64

const r = await sb.desktop.act(
  [{ type: "click", x: 640, y: 400 }, { type: "type", text: "hi" }],
  { screenshot: "png" },
);
r.error;   // null, or which action failed; nothing after it ran
```

Actions: `click`, `move`, `drag`, `mouse_down`, `mouse_up`, `scroll`, `type`, `key`,
`hold_key`, `wait`. Up to 50 per call.

- A failed action does not throw from `act()`: the result's `error` names it. The
  helpers (`click`, `type`, ...) throw `DesktopActionError`.
- ⚠ A desktop call is never sent twice: a repeated click is a second click. If a
  call fails without an answer, take a screenshot and look before repeating it.
- `NoDesktopError`: the sandbox has no desktop. `DesktopNotRunningError`: it was
  stopped; `sb.run("systemctl start sistemo-desktop")` starts it again.

### A person watches, or helps

```ts
const view = await sb.desktop.watch();          // a private link to the screen, view only
const link = await sb.desktop.allowControl();   // the link's holder gets the mouse and keyboard, 15 min
console.log(link.url);                          // send it to the person; opens in a browser
(await sb.desktop.status()).control;            // { active, until }
await sb.desktop.endControl();                  // take it back
```

While a person has control your actions wait for the hand-back (`rateLimitWaitMs`, 120 s by
default), then raise `DesktopTakenOverError`; screenshots still work. Control also ends
when its time is up, when nobody opens the link for 10 minutes, or 2 minutes after the
person disconnects. ⚠ Whoever has a link
sees everything on the screen, and your agent's screenshots show what the person does.

### With a model's computer-use tool

```ts
// Claude: the turn's tool_use blocks in, tool_result blocks out (other tools' blocks are skipped).
const results = await sb.desktop.anthropic(response.content);

// OpenAI: one computer_call in, its computer_call_output (with a screenshot) out.
const output = await sb.desktop.openai(computerCall);
```

The Claude adapter runs a turn's actions in as few calls as its screenshots allow.
After a failed action every later block answers "Not executed".

## Changelog

### Unreleased

- Calls that are safe to repeat are also repeated when the network in front of the API loses the connection (HTTP 520 to 524): a file part, a read, a delete, a create. A command is never started twice.

### 0.9.0

- Free plan: `Sandbox.create({ ephemeral: false })` and `sb.keep()` keep a machine when the daily running time ends; `sb.ephemeral` says whether it will be deleted.
- `DailyLimitError` (a `RateLimitError`): today's running time is used. `retryAfter` is the time until the next day.

### 0.8.0

- `createSnapshot(name, { wait: true })` resolves once the snapshot is ready to restore or to create a machine from.
- `sb.run(script, { onStdout })`, and `onStderr`: output while the command runs.
- `Sandbox.create({ volumes: [vol.id] })` attaches data volumes before the first boot.
- `listMachines({ state: "running", metadata: { job: "42" } })`, and the same on `iterMachines`.
- `Client.getMachine(id)` and `Client.getSnapshot(id)`.

### 0.7.1

- `Sandbox.create(...)` throws when the machine could not be created. When a retry found the failed machine of the first try, it returned that one, and every call on it then failed with `machine_not_running`. Create a new one; the error has the failed machine's id in `body.id`, for support.

### 0.7.0

- Files over 4 MiB are sent over up to 8 connections at once, so a program far from the API uploads several times faster. `write`, `upload` and `uploadDir` do it, and nothing in your code changes. It needs a sandbox created, or stopped and started, after this release's agent update; an older one gets its parts one by one, as before. Up to 32 MiB of the file is in memory meanwhile.

### 0.6.1

- A preview link has `purpose`: `"desktop_view"` or `"desktop_control"` for a desktop link, else `null`.

### 0.6.0

- `sb.desktop` `watch()`, `allowControl()` and `endControl()`: private links for a person to see a desktop, or to use its mouse and keyboard for a while. `status().control` says whether someone has control. New error: `DesktopTakenOverError` (a `RateLimitError`).

### 0.5.2

- `sb.desktop.open(url, { newTab: false })` always loads the whole URL. On a busy page the start of it could go into the page instead, and the rest to a search engine.
- `sb.desktop.status()` returns `running` `false` while the desktop is still starting, instead of throwing `DesktopNotRunningError`.
- A read whose connection has gone silent (a network that changed, a VPN) is sent again on a new one after 45 s, not after the whole timeout (120 s). Writes are unchanged.
- A sandbox made from a snapshot or a kept disk gets its image's memory, 2 GB for a desktop, unless you pass `memoryMb`.
- `sb.desktop.anthropic()` answers an error when a screenshot fails. It answered "OK" with no picture.
- `NoDesktopError` no longer repeats its message, and a browser that cannot start says why.

### 0.5.1

- `sb.desktop.open()` on a sandbox without a desktop throws `NoDesktopError`, like every other helper, and it throws `DesktopActionError` when the browser cannot start. Both used to report success.
- After `sb.stop()` and `sb.boot()`, the first desktop action waits for the desktop again.
- `sb.desktop.open(url, { newTab: false })` loads the page in the tab on screen instead of a new one; every tab keeps its memory.
- `DesktopAction` no longer allows `button` on `drag`, or `x`/`y` on `mouse_down` and `mouse_up`: the API refuses them. TypeScript code that set them now fails to compile instead of at run time.

### 0.5.0

- `sb.desktop` drives the screen of a `desktop` sandbox: `act()` runs a batch of mouse and keyboard actions and can end with a screenshot; `click`, `type`, `key`, `scroll`, `drag`, `screenshot`, `open` and others make one call each. `anthropic()` and `openai()` run a model's computer-use calls and return its tool results. New errors: `NoDesktopError`, `DesktopNotRunningError`, `DesktopActionError`.
- `Sandbox.create({ stack: "desktop" })` asks for 2 GB of memory unless you pass `memoryMb`.

### 0.4.1

- The package works with `require()` as well as `import` (a CommonJS build beside the ESM one); before, CommonJS projects got `ERR_REQUIRE_ESM`.
- `sb.preview()` refuses an unknown option with `InvalidArgumentError` instead of ignoring it: `{ expires_in: 60 }` used to make a one-hour link. **Behaviour change:** a misspelt option now throws.
- The types no longer need `lib: esnext` in your `tsconfig.json`: they bring the `Symbol.asyncDispose` declaration they use.
- `retryAfter` on an error is the API's `Retry-After` as sent; it was capped at 60, so a limit that resets in an hour read as a minute. The SDK still never sleeps more than 60 s on one retry.

### 0.4.0

- `sb.preview(port, { expiresIn, public, allowCidrs })` returns a private, expiring HTTPS link to a port of a running sandbox; `sb.previews.list()`, `revoke()` and `revokeAll()` manage them. New errors: `PreviewLimitError`, `PublicPreviewRequiresPaymentError`, `PublicPreviewUnavailableError`. Preview links must be available on your account.

### 0.3.4

- No change to the SDK itself. The package is now published from its release workflow with npm trusted publishing and provenance, so no long-lived npm token exists.

### 0.3.3

- Every call waits out a `429` after `Retry-After` for up to `rateLimitWaitMs`, also an exec start, `createSnapshot`, a create from a snapshot, `stop`, `secrets.bind` and file calls. A `429` means the API did nothing, so sending it again is always safe. Before, only creates, GETs, DELETEs and calls with an idempotency key waited, and the others threw `RateLimitError` at once under load.
- A `429` whose `Retry-After` is longer than the wait left throws at once instead of waiting for nothing.
- `Sandbox.create({ snapshotId })` creates a machine from a snapshot.
- `run` and `start` take `{ timeout, env, cwd }` as the second argument (`start` also takes `execId` there). A timeout that is not a whole number of seconds is refused before anything is sent.
- A text `read` of bytes that are not UTF-8 throws `FileEncodingError`. Nothing is replaced.

### 0.3.2

- `downloadUrl(path, { ifSha256 })`: the URL delivers exactly that content or fails.
- `downloadDir` checks every path in the archive before unpacking, whatever `tar` is installed, and removes the new directory if unpacking fails.

### 0.3.1

- Command output (`output()`, `logs()`, `stream()` and `run()`) is read 1 MiB per request instead of 64 KiB, so a large output takes far fewer requests.
- `downloadUrl` and `uploadUrl` also take `{ expiresIn: seconds }`, like the other file options. A plain number still works.

### 0.3.0

- New: `sb.files` — `read`, `write`, `list`, `getInfo`, `exists`, `makeDir`, `rename`, `remove` and `chmod` for files in a running sandbox, with SHA-256 checks and `ifAbsent` / `ifSha256` conditions.
- New: `upload` / `download` (streamed, with progress, cancel and resume), `uploadDir` / `downloadDir`, `writeFiles` / `readFiles`, and single-use `downloadUrl` / `uploadUrl`.
- `run()` and `wait()` on a command recheck after 0.1 s, then 0.2, 0.4 and so on up to `pollIntervalMs` (1 s). A command that finishes in milliseconds no longer waits up to a second for its result; long-running commands are still checked once per `pollIntervalMs`.
- Rate-limit waits default to 120 seconds (`rateLimitWaitMs`, default 120000; was 60). A burst of 100 creates against the 1/s machine limit queues for about 80 seconds, so with the old default one create in a 10-way burst could still raise `RateLimitError`. Pass a smaller value to fail faster.
- Every error reports its own class in `e.name`: a rate-limit error is `RateLimitError`, not `APIError`, in logs and stack traces. `instanceof` checks are unchanged.

### 0.2.8

- `start(..., { execId })` with an id you chose: if the connection drops before the API answers, it now throws `ExecStartUnconfirmed` carrying that id. It used to look the id up and could return an earlier job that had used the same id, as if it were this command. Poll the id (`sb.job(e.execId)`) to find out what happened. `run()` and `start()` without an id are unchanged: the id they generate cannot belong to anything else, so they still look it up.
- `execId: ""` throws `InvalidArgumentError` instead of being sent.
- `Job.wait` and output following time out on a monotonic clock, so a system clock change cannot end or extend a wait.

### 0.2.7

- A `409 exec_id_in_use` for an id the SDK generated itself (you did not pass one) now returns that command's job instead of raising. A fresh id cannot belong to anyone else, so the 409 means this same start reached the machine twice; the command is running. An id you choose still raises on reuse, as in 0.2.5.
- Arguments refused before sending (an empty or over-long `idempotencyKey`, an id of `""`, `.` or `..`, an unknown `network`) throw `InvalidArgumentError`, the same name as in Python. It extends `SistemoError`, so existing `catch` blocks still see it.
- Security: `console.log(client)`, `console.log(sandbox)`, `util.inspect(…)` and `JSON.stringify(client)` no longer print your API key. It was a TypeScript `private` field, which is not hidden at runtime; it is now a real private field. Upgrade if you log SDK objects.
- A `502`, `504` or other proxy error (an HTML or empty body, not the API's JSON error) on `start()` / `run()` is no longer reported as a failure. The command may have started before the reply was lost, so `run()` now looks the job up by the id it generated and waits on it, as it does after a dropped connection, and never sends the command again. With an `execId` you chose, `start()` throws `ExecStartUnconfirmed` carrying that id. An error from the API itself (`no_host_available`, …) is still thrown as before.
- An id refused before sending (`""`, `.`, `..`) on `start()` now throws `InvalidArgumentError`; it was reported as `ExecStartUnconfirmed`, "the command may be running", although nothing was sent.

### 0.2.6

- A `429` no longer uses up `maxRetries`. A call that is safe to retry (a create, a GET, a DELETE, a POST with an idempotency key) waits out rate limits after `Retry-After` for up to `rateLimitWaitMs` (default 60000), so a burst of creates (say 10 at once against the 1/s machine limit) completes instead of raising after three tries. `maxRetries=0` still disables every retry.
- Security: every id you pass (machine, volume, snapshot, exec) is sent as one URL path segment. Before, an id such as `../machines/<id>` or `x?y#z` was put into the path as it was, and `fetch` resolves `..` — so an id taken from untrusted input could make a call such as `deleteVolume()` reach a different route with your API key. `""`, `.` and `..` now throw `SistemoError`. Upgrade if your code passes ids that come from your own users.

### 0.2.5

- `start()` with an `execId` that is already in use throws `APIError` 409 `exec_id_in_use`. It returned the earlier job instead, so the new command silently never ran.
- Retries honour `Retry-After` on a `503` as well as a `429`; the API sends it on every retryable `503`.

### 0.2.4

- `Sandbox.close()` keeps trying until the machine is deleted — through rate limits (honouring `Retry-After`), dropped connections and a machine still mid-transition — for up to `timeoutMs` (default `CLOSE_TIMEOUT_MS`, 120 s), whatever `maxRetries` says. A machine already gone counts as closed. Tearing many machines down at once no longer leaves some running and billed.
- `await using` that could not delete its machine now reports it (`process.emitWarning`, or `console.warn` outside Node) instead of failing silently.

### 0.2.3

- `ExecResult.oomKilled` and `Job.oomKilled`: true when the machine ran out of memory and the kernel killed the command (usually exit code 137). The API has reported it; the SDK dropped it.
- An `idempotencyKey` longer than 255 printable ASCII characters is refused before anything is sent (`SistemoError`). A long one was refused by proxies first — HTML at 8 KiB, and a CDN 520 past ~16 KiB that the client retried.

### 0.2.2

- A 429's `Retry-After` is spread over up to half as long again, so many callers refused at once (parallel creates) do not all retry in the same instant.
- `setNetwork` / create refuse a `network` other than `"open"` or `"locked"` with that message, before anything is sent.

### 0.2.1

- `setNetwork` is retried on a dropped connection or a 5xx/429 (a full replace is safe to repeat).
- A bare string for `allow` is a `TypeError` (it was split into characters), and `allow` without `network: "locked"` is refused before anything is sent.
- `SecretInfo` declares the proxy fields `presentation`, `method` and `path_prefix`; `sb.secrets.names` returns a copy.
- Docs: box vs proxy secrets, and the CA variables not to override.

### 0.2.0

- Locked networks: `Sandbox.create({ network: "locked", allow: [...] })`, `sb.setNetwork(network, allow)` and `sb.egress({ action, limit })`. `sb.network` and `sb.allow` are read back from every machine response. A create without these options sends exactly what 0.1.x sent, so the open default is unchanged.
- Secrets by name: `Sandbox.create({ secrets: [...] })`, `sb.secrets.bind(...)` / `unbind(...)` / `names`, and `Client.listSecrets()`. Values are never returned.

### 0.1.8

- `Sandbox.stop()` powers a machine off (`POST /v1/machines/{id}/stop`). `Sandbox.boot()` powers it on (`POST /v1/machines/{id}/start`). `start()` still starts a command.
- `Sandbox.wait(timeoutMs)` polls until `running`. The deadline is required. `connect()` does not wait. `stopped`, `stopping`, `error`, `destroyed`, and `destroying` fail immediately. `MachineTimeout` is only the deadline.
- Snapshot create, list, restore, and delete. Lists use `nextCursor`.
- `Client.listImages()` returns the catalog from `GET /v1/images`.
- `Client.getQuotas()` returns the body of `GET /v1/quotas`.
- `rootVolumeId` is stored on the instance after create and connect.
- `[Symbol.asyncDispose]` calls `close()` and swallows a close error, so `await using` matches Python `with`. The syntax needs Node 24 or later.

### 0.1.7

- GET of a minted `execId` after a dropped start retries 404 for a few seconds. The API can 404 for 0.2–0.5 s while still accepting the POST; a single GET treated that as "nothing started" while the command ran to completion.

### 0.1.6

- A dropped `start()` / `run()` is recovered by GET of the minted `execId`, never by re-POSTing. If GET also fails, `ExecStartUnconfirmed` still carries the id.
- After a command has already succeeded, unread output is empty stdout — not `lost: true`. `run()` now reads `lost` after fetching output, matching Python.

### 0.1.5

- `TooManyExecsError` for the 17th concurrent `run()` / `start()`.
- `ProcessLimitError`, `DiskFullError`, `OutOfMemoryError`, `MachineNotRunningError`.
- `run()` / `wait()` return `lost: true` when the machine stops mid-wait.
- `POST /execs` is never retried, including dropped connections.

### 0.1.4

- Abort kept through the response body (no 300 s hang).
- GET retries after a dropped connection; invalid JSON is `SistemoError`.
- `retryable` / `docUrl` on `APIError`; `InsufficientBalanceError` for HTTP 402.
- Pagination helpers (`nextCursor`, `iter*`); `Sandbox.connect()`; `ExecResult.lost` / `ok`.
