# sistemo (Python)

Run AI agents and untrusted code in **real isolated Firecracker microVMs**

```bash
pip install sistemo
```

On Debian, Ubuntu and Fedora the system Python is marked *externally managed*
(PEP 668), so that call is refused with `error: externally-managed-environment`.
Install into a virtual environment instead — this is about your OS, not this
package:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install sistemo
```

## Quickstart (< 10 lines)

First, get an API key from the dashboard (**Dashboard → API Keys**) and export it:

```bash
export SISTEMO_API_KEY=sk_live_xxxxxxxx
```

Then save this as `hello.py` — it is a Python file, not something to paste at a shell
prompt:

```python
# hello.py
from sistemo import Sandbox

with Sandbox() as sb:                       # reads SISTEMO_API_KEY
    result = sb.run("python3 -c 'print(2 + 2)'")
    print(result.stdout, result.exit_code)  # "4\n" 0
```

Then run it:

```bash
python3 hello.py
```

## Configuration

| | |
|---|---|
| `SISTEMO_API_KEY` | your key (`sk_live_…`). Required. |
| `SISTEMO_BASE_URL` | override the API URL (default `https://api.sistemo.io`). |

Or pass them explicitly: `Sandbox(api_key="sk_live_…", base_url="https://…")`.

## API

```python
sb = Sandbox(vcpus=1, memory_mb=1024, stack="base")  # provisions a microVM
res = sb.run("echo hi && uname -a")                        # -> ExecResult (default 120s, max 24h)
res.stdout, res.stderr, res.exit_code, res.ok, res.truncated, res.request_id, res.lost
sb.run("python3 app.py", env={"FOO": "bar"}, cwd="/tmp")   # env/cwd omitted unless set
sb.close()                                                 # destroy (or use `with`)
```

A **read** API key can list resources but cannot create sandboxes or run code — use a **full** key with the SDK.

## Errors

```python
from sistemo import (
    APIError,
    AuthError,
    InsufficientBalanceError,
    QuotaExceededError,
    TooManyExecsError,
)

try:
    with Sandbox() as sb:
        sb.run("...")
except QuotaExceededError as e:
    # An account limit was reached. `detail` names which one and how much is in
    # use. Retrying SUCCEEDS once you free that resource — stop or destroy a
    # machine, delete a volume — or once the limit is raised.
    print(e.detail)
except InsufficientBalanceError as e:
    # Prepaid wallet cannot cover this. Top up; freeing machines does not help.
    print(e.detail)
except TooManyExecsError:
    ...          # 409 — this machine already has 16 commands running; wait
except AuthError:
    ...          # 401/403 — key missing/invalid/revoked, or read-only key
except APIError as e:
    print(e.status, e.detail, e.code, e.request_id, e.retryable, e.doc_url)
```

Both `QuotaExceededError` and `AuthError` arrive as HTTP 403, so **catch
`QuotaExceededError` first** — it is a subclass of `APIError`, not of `AuthError`,
precisely because the two need opposite handling: an auth failure never succeeds
on retry, a quota refusal does once you free something. `Client.get_quotas()`
is `GET /v1/quotas`: `tier`, `quotas` (used and limit per dimension), and
`per_machine`. `InsufficientBalanceError` is HTTP 402
(top up); it is not a quota refusal and not an auth failure.

Every request sends `X-Request-Id`. Quote `e.request_id` when you contact support.
On `429`, the client honours `Retry-After` (capped at 60 s) from version 0.1.3.
From 0.3.3 every call waits out a `429` for up to `rate_limit_wait` (default 120 s),
exec starts and snapshots included, because a `429` means nothing was done. A
`Retry-After` longer than the wait left (a daily limit) raises
`RateLimitError` at once. Pass `rate_limit_wait=0` to raise on the first `429`.
`e.retryable` and `e.doc_url` come from the API body when it sent them (`None` if it did not).

Zero runtime dependencies (Python stdlib only). Apache-2.0.

## List machines and volumes

Lists are keyset-paginated. `list_volumes()` / `list_machines()` return a
`Page` (a list with `next_cursor`; `None` means the last page). Index it like a
list; walk every page with `iter_volumes()` / `iter_machines()`. Machines can be
filtered by state and by the metadata they were created with, for example to
close what an earlier run left behind:

```python
for m in Client().iter_machines(state="running", metadata={"job": "42"}):
    Sandbox.connect(m["id"]).close()
```

```python
from sistemo import Client

c = Client()
page = c.list_volumes()          # page[0]["id"], page.next_cursor
page = c.list_volumes(cursor=page.next_cursor, limit=50)
for vol in c.iter_volumes():
    print(vol["id"])
```

## Power, wait, snapshots, images

`stop()` powers the machine off (`POST /v1/machines/{id}/stop`). `boot()`
powers it back on (`POST /v1/machines/{id}/start`). `boot()` is not
`start()`: `start(script)` runs a command inside the guest.

`connect()` is one GET and does not wait. `wait(timeout)` polls
`GET /v1/machines/{id}` until `running`. `timeout` is required (seconds).
A machine that is `stopped`, `stopping`, `error`, `destroyed`, or
`destroying` fails immediately — waiting will not start it; call `boot()`
for a stopped machine. Past the deadline the error is `MachineTimeout`.
Create already returns a running machine.

```python
from sistemo import Client, Sandbox

sb = Sandbox.connect(machine_id)
sb.stop()
sb.boot()
sb.wait(30)

snap = sb.create_snapshot("before", wait=True)  # POST /v1/machines/{id}/snapshots
for s in sb.list_snapshots():            # Page, same next_cursor contract
    print(s["id"])
sb.restore_snapshot(snap["id"])          # POST /v1/snapshots/{id}/restore
sb.delete_snapshot(snap["id"])           # DELETE /v1/snapshots/{id}

for image in Client().list_images():     # GET /v1/images
    print(image["name"])                 # pass as stack= when creating
```

`root_volume_id` on the instance is the disk the machine boots from. Keep it
before `close(preserve_storage=True)`: `Sandbox(root_volume_id=...)` boots it again.

### On the free plan: keep a machine

Without a card, machines run for a limited time each day. When it ends they are deleted with
their disk, except the one you keep; that one is stopped, and starts again the next day. Data
volumes always stay.

```python
from sistemo import DailyLimitError, Sandbox

sb = Sandbox()                      # deleted when the time ends: sb.ephemeral is True
sb.keep()                           # not any more; Sandbox(ephemeral=False) keeps it from the start

try:
    Sandbox.connect(machine_id).boot()
except DailyLimitError as e:        # today's time is used
    print(e.detail, e.retry_after)  # seconds until the next day (UTC)
```

`Client().get_quotas()["daily"]` has when the time ends. `keep()` does not stop `close()`, or the
end of a `with` block, from deleting the machine.

## Long-running commands

`sb.run()` starts a guest job and waits for it on your machine (default **120
seconds**, maximum 24 hours). Each poll is a short request, so a proxy never
holds a connection for the whole command. Pass a longer `timeout` for installs
and builds:

```python
with Sandbox() as sb:
    r = sb.run("pip install numpy", timeout=180)
    sb.run("make test", timeout=600, on_stdout=lambda t: print(t, end=""))  # output as it runs
```

`sb.start()` returns the handle without waiting, when you want to stream,
cancel, or reconnect:

```python
from sistemo import Sandbox

with Sandbox() as sb:
    job = sb.start("npm ci && npm run build", timeout=3600)

    for chunk in job.stream():        # output as it is produced
        print(chunk, end="")

    result = job.wait()
    print(result.state, result.exit_code)
```

The handle outlives the process that created it. Reconnect with
`Sandbox.connect(machine_id)` (one GET; it does not provision a new microVM
and it does not wait for `running` — call `sb.wait(timeout)` first if the
machine may still be starting), then
`sb.job(exec_id)` or `sb.jobs()` / `sb.iter_jobs()`. `jobs()` returns a `Page`
(a list with `next_cursor`); the guest keeps at most 64, so the default page
holds them all.

```python
sb = Sandbox.connect(machine_id)   # GET /v1/machines/{id}
job = sb.job(exec_id)
print(job.wait().exit_code)
```

### Three things worth knowing

**`exit_code` is `None` until it is known** — and `None` forever if the job is
`lost`. It is never `0` as a placeholder, because a zero would read as success.
Branch on `state`, or use `job.ok`.

**`lost` is not `failed`.** `failed` means the command ran and returned non-zero.
`lost` means the machine could not account for it — we can say neither that it
ran nor that it did not. Do not retry blindly and do not assume completion.
If the machine stops while `run()` / `wait()` is polling, the result is
`lost=True` (not a raised 409). `start()` on a machine that is already
stopped raises `MachineNotRunningError`.

**A failed `start()` may still have started something.** If it raises
`ExecStartUnconfirmed`, the command may be running; the exception carries the
handle:

```python
from sistemo import ExecStartUnconfirmed

try:
    job = sb.start("./deploy.sh")
except ExecStartUnconfirmed as e:
    job = sb.job(e.exec_id)     # find out what actually happened
    job.wait()
```

You mint `exec_id` (a UUID is generated if you omit it). Re-sending the same id
raises `APIError` 409 `exec_id_in_use` and nothing runs — look the first one up
with `job()`. If start raises
`ExecStartUnconfirmed`, poll that id — do not start again.

The 17th concurrent command is `TooManyExecsError` (`too_many_execs`): wait for
one to finish; a new id does not help. `POST /execs` is never retried on HTTP
5xx or a dropped connection. A `429` is waited out: it was refused before
anything ran. A dropped start is recovered by
GET of the minted id (404 is retried for a few seconds — the API can 404 while
still accepting the POST). If that GET also fails, `ExecStartUnconfirmed` carries it.

## Locked network and secrets

By default a machine has the open internet. `network="locked"` refuses every
outbound connection except HTTP and HTTPS (ports 80 and 443) to the hosts in
`allow`. An entry is an exact host (`pypi.org`) or one leading `*.`
(`*.pythonhosted.org`, which matches subdomains but not the name itself).
A locked machine with an empty `allow` has no public outbound at all.

```python
sb = Sandbox(network="locked", allow=["pypi.org", "*.pythonhosted.org"])
sb.run("pip install requests")                      # allowed
sb.run("curl -sS https://example.com")              # refused

sb.set_network("locked", ["api.example.com"])       # replaces the WHOLE list
sb.network, sb.allow                                # -> "locked", ["api.example.com"]

log = sb.egress(action="blocked", limit=50)         # newest first
for e in log["activity"]:
    print(e["at"], e["action"], e["host"])
log["complete"]   # False when rows may be missing; an empty list means
                  # "no outbound calls" only when this is True
```

A refused plain-HTTP call gets `403` with `{"code": "egress_domain_not_allowed"}`;
a refused HTTPS call has its connection closed. A running machine changes
policy in place; a stopped one gets it at its next start.

`set_network` is a full replace, so the SDK retries it on a dropped connection or a
5xx/429. If it still fails, `sb.network` / `sb.allow` keep the old policy even
though the host may already have the new one — send the same call again; it
converges. A machine created from a kept root disk of a locked machine must
say `network` explicitly (`network="locked"` or `"open"`) — the API refuses an implicit one.

**Secrets** are created and rotated in the dashboard; their values are
write-only and no API call ever returns one. The SDK binds them by name, and
each bound secret reaches the machine's commands as an environment variable of
the same name:

```python
sb = Sandbox(secrets=["API_TOKEN"])
sb.run('curl -sS -H "Authorization: Bearer $API_TOKEN" https://api.example.com/v1/orders')

sb.secrets.bind("STRIPE_KEY")       # -> ["API_TOKEN", "STRIPE_KEY"]
sb.secrets.unbind("API_TOKEN")      # -> ["STRIPE_KEY"]
list(sb.secrets)                    # names only

Client().list_secrets()             # names, custody, hosts, bound_machines — never a value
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
At most 16 per machine. Passing `env=` with the same name as a bound secret is
a `400`, never a silent override. Every bind and unbind is in the Activity feed
(names only).

## Files

`sb.files` reads and writes files in a **running** sandbox. A relative path
starts at `/root`; every transfer is checked with SHA-256.

```python
sb.files.write("/work/in.csv", "a,b\n1,2\n")          # str or bytes; parents are created
sb.run("python3 /work/job.py")
text = sb.files.read("/work/report.txt")
data = sb.files.read("/work/out.parquet", format="bytes")

sb.files.write("/work/lock", "", if_absent=True)      # PreconditionFailedError if it exists
for f in sb.files.iter("/work", depth=2):
    print(f.path, f.size, f.mode)
```

| | |
|---|---|
| `read`, `write`, `read_files`, `write_files` | small and medium files, in memory |
| `upload`, `download` | local files of any size, streamed, with progress, cancel and resume |
| `upload_dir`, `download_dir` | whole directories |
| `list`, `iter`, `get_info`, `exists` | look around |
| `make_dir`, `rename`, `remove`, `chmod` | change things |
| `download_url`, `upload_url` | one file, once, without an API key |

```python
try:
    sb.files.upload("big.tar", "/work/big.tar", on_progress=lambda sent, total: print(sent, total))
except sistemo.TransferError as stopped:              # network, or a cancel event
    sb.files.upload("big.tar", "/work/big.tar", resume=stopped)

sb.files.upload_dir("./src", "/work/src")
sb.files.download_dir("/work/out", "./out")           # unpacked safely

for r in sb.files.write_files([{"path": "/work/a", "data": "1"}, {"path": "/work/b", "data": b"2"}]):
    if not r.ok:
        print(r.path, r.code)                         # one result per file

link = sb.files.download_url("/work/out.parquet")     # one GET, 15 minutes
```

A missing file raises an error that is also Python's own `FileNotFoundError`. A
write appears complete or not at all, and is retried safely; `remove` is never
retried. `read` of text that is not UTF-8 raises instead of replacing bytes.

## Preview links

`sb.preview(port)` gives a private, expiring HTTPS link to a port inside a
**running** sandbox — to look at a web app an agent just built. Your app may
listen on `localhost` or `0.0.0.0`.

```python
sb.run("cd /work/app && nohup npm run dev -- --port 3000 >/tmp/dev.log 2>&1 &")
link = sb.preview(3000, expires_in=3600)   # 60 s to 24 h, default 1 h
print(link.url)        # open in a new tab: https://3000-<id>.sistemo.run/#sp=<token>
link.token             # programs: send it as the X-Sistemo-Preview-Token header to https://<link.host>/

sb.previews.list()     # newest first; never a token
sb.previews.revoke(link)
sb.previews.revoke_all()
```

- The token is shown **once**, in the link `preview()` returns, and opens HTTP to
  that one port — nothing else in the sandbox. In `url` it sits after `#`, which a
  browser never sends to a server.
- `repr(link)` and `str(link)` never show the token or the URL that carries it. ⚠ `dataclasses.asdict(link)`
  does: it serializes every field, the token included. Keep its output out of logs.
- A link stops working when it expires, when you revoke it, and when the sandbox
  stops. A restarted sandbox needs a new link.
- A sandbox may have 20 open links, on at most 5 ports (`PreviewLimitError`).
- ⚠ **Your app sees every visitor as `127.0.0.1`.** Turn off anything that trusts
  localhost — a debug console, an admin page without a login — before you share a
  link.
- `public=True` needs no token. It is for paid accounts:
  `PublicPreviewRequiresPaymentError` otherwise (not an `AuthError` — your key is
  fine), `PublicPreviewUnavailableError` while public links are not offered.
- `allow_cidrs` limits who may open a link: up to 20 CIDRs or single addresses, IPv4
  or IPv6 (`sb.preview(3000, allow_cidrs=["203.0.113.0/24"])`). A visitor from anywhere else is
  refused (403) even with the token.
- Open a link in a tab, not an iframe.

## Desktop

A `desktop` sandbox has a screen (1280x800), a mouse, a keyboard and Chromium.
`sb.desktop` drives it. One call runs a batch of actions in order and can take one
screenshot at the end, so one turn of an agent is one request.

```python
with Sandbox(stack="desktop") as sb:          # 2 GB by default for this image
    sb.desktop.open("https://example.com")
    sb.desktop.click(640, 400)
    sb.desktop.type("hello")
    sb.desktop.key("ctrl+Return")
    sb.desktop.screenshot().save("screen.png")

    r = sb.desktop.act(
        [{"type": "click", "x": 640, "y": 400}, {"type": "type", "text": "hi"}],
        screenshot="png",
    )
    r.error        # None, or which action failed; nothing after it ran
```

Actions: `click`, `move`, `drag`, `mouse_down`, `mouse_up`, `scroll`, `type`, `key`,
`hold_key`, `wait`. Up to 50 per call.

- A failed action does not raise from `act()`: the result's `error` names it. The
  helpers (`click`, `type`, ...) raise `DesktopActionError`.
- ⚠ A desktop call is never sent twice: a repeated click is a second click. If a
  call fails without an answer, take a screenshot and look before repeating it.
- `NoDesktopError`: the sandbox has no desktop. `DesktopNotRunningError`: it was
  stopped; `sb.run("systemctl start sistemo-desktop")` starts it again.

### A person watches, or helps

```python
link = sb.desktop.watch()                  # a private link to the screen, view only
link = sb.desktop.allow_control()          # the link's holder gets the mouse and keyboard, 15 min
print(link.url)                            # send it to the person; opens in a browser
sb.desktop.status().control                # active, until
sb.desktop.end_control()                   # take it back
```

While a person has control your actions wait for the hand-back (`rate_limit_wait`, 120 s by
default), then raise `DesktopTakenOverError`; screenshots still work. Control also ends
when its time is up, when nobody opens the link for 10 minutes, or 2 minutes after the
person disconnects. ⚠ Whoever has a link
sees everything on the screen, and your agent's screenshots show what the person does.

### With a model's computer-use tool

```python
# Claude: the turn's tool_use blocks in, tool_result blocks out (other tools' blocks are skipped).
results = sb.desktop.anthropic(response.content)

# OpenAI: one computer_call in, its computer_call_output (with a screenshot) out.
output = sb.desktop.openai(computer_call)
```

The Claude adapter runs a turn's actions in as few calls as its screenshots allow.
After a failed action every later block answers "Not executed".

## Changelog

### Unreleased

- Calls that are safe to repeat are also repeated when the network in front of the API loses the connection (HTTP 520 to 524): a file part, a read, a delete, a create. A command is never started twice.

### 0.9.0

- Free plan: `Sandbox(ephemeral=False)` and `sb.keep()` keep a machine when the daily running time ends; `sb.ephemeral` says whether it will be deleted.
- `DailyLimitError` (a `RateLimitError`): today's running time is used. `retry_after` is the time until the next day.

### 0.8.0

- `create_snapshot(name, wait=True)` returns once the snapshot is ready to restore or to create a machine from.
- `sb.run(script, on_stdout=print)`, and `on_stderr`: output while the command runs.
- `Sandbox(volumes=[vol["id"]])` attaches data volumes before the first boot.
- `list_machines(state="running", metadata={"job": "42"})`, and the same on `iter_machines`.
- `Client.get_machine(id)` and `Client.get_snapshot(id)`.

### 0.7.1

- `Sandbox(...)` raises when the machine could not be created. When a retry found the failed machine of the first try, it returned that one, and every call on it then failed with `machine_not_running`. Create a new one; the error has the failed machine's id in `body["id"]`, for support.

### 0.7.0

- Files over 4 MiB are sent over up to 8 connections at once, so a program far from the API uploads several times faster. `write`, `upload` and `upload_dir` do it, and nothing in your code changes. It needs a sandbox created, or stopped and started, after this release's agent update; an older one gets its parts one by one, as before. Up to 32 MiB of the file is in memory meanwhile.

### 0.6.1

- A preview link has `purpose`: `"desktop_view"` or `"desktop_control"` for a desktop link, else `None`.
- `Sandbox(...)` and `Sandbox.connect(...)` take `rate_limit_wait`: how many seconds a call waits out a `429`, a person's control of the desktop included. Before, it could only be set on a `Client`.

### 0.6.0

- `sb.desktop` `watch()`, `allow_control()` and `end_control()`: private links for a person to see a desktop, or to use its mouse and keyboard for a while. `status().control` says whether someone has control. New error: `DesktopTakenOverError` (a `RateLimitError`).

### 0.5.2

- `sb.desktop.open(url, new_tab=False)` always loads the whole URL. On a busy page the start of it could go into the page instead, and the rest to a search engine.
- `sb.desktop.status()` returns `running` `False` while the desktop is still starting, instead of raising `DesktopNotRunningError`.
- A read whose connection has gone silent (a network that changed, a VPN) is sent again on a new one after 45 s, not after the whole timeout (120 s). Writes are unchanged.
- A sandbox made from a snapshot or a kept disk gets its image's memory, 2 GB for a desktop, unless you pass `memory_mb`.
- `sb.desktop.anthropic()` answers an error when a screenshot fails. It answered "OK" with no picture.
- `NoDesktopError` no longer repeats its message, and a browser that cannot start says why.

### 0.5.1

- `sb.desktop.open()` on a sandbox without a desktop raises `NoDesktopError`, like every other helper, and it raises `DesktopActionError` when the browser cannot start. Both used to report success.
- After `sb.stop()` and `sb.boot()`, the first desktop action waits for the desktop again.
- `sb.desktop.open(url, new_tab=False)` loads the page in the tab on screen instead of a new one; every tab keeps its memory.

### 0.5.0

- `sb.desktop` drives the screen of a `desktop` sandbox: `act()` runs a batch of mouse and keyboard actions and can end with a screenshot; `click`, `type`, `key`, `scroll`, `drag`, `screenshot`, `open` and others make one call each. `anthropic()` and `openai()` run a model's computer-use calls and return its tool results. New errors: `NoDesktopError`, `DesktopNotRunningError`, `DesktopActionError`.
- `Sandbox(stack="desktop")` asks for 2 GB of memory unless you pass `memory_mb`.

### 0.4.1

- `files.read(path)` on a file that is not UTF-8 raises `FileEncodingError`, the JS SDK's name for it. It is still a `UnicodeDecodeError` (and a `ValueError`), so existing `except` clauses keep working.
- `files.download_dir` leaves nothing behind when it refuses an archive: every member is checked before anything is written, and a directory the call created is removed if unpacking fails part-way.
- `retry_after` on an error is the API's `Retry-After` as sent; it was capped at 60, so a limit that resets in an hour read as a minute. The SDK still never sleeps more than 60 s on one retry.
- The README notes that `dataclasses.asdict(link)` includes a preview link's token.

### 0.4.0

- `sb.preview(port, expires_in=..., public=..., allow_cidrs=...)` returns a private, expiring HTTPS link to a port of a running sandbox; `sb.previews.list()`, `revoke()` and `revoke_all()` manage them. New errors: `PreviewLimitError`, `PublicPreviewRequiresPaymentError`, `PublicPreviewUnavailableError`. Preview links must be available on your account.

### 0.3.4

- No change to the SDK itself. Released alongside the JavaScript SDK 0.3.4 so both keep the same version.

### 0.3.3

- Every call waits out a `429` after `Retry-After` for up to `rate_limit_wait`, also an exec start, `create_snapshot`, a create from a snapshot, `stop`, `secrets.bind` and file calls. A `429` means the API did nothing, so sending it again is always safe. Before, only creates, GETs, DELETEs and calls with an idempotency key waited, and the others raised `RateLimitError` at once under load.
- A `429` whose `Retry-After` is longer than the wait left raises at once instead of waiting for nothing.
- `Sandbox(snapshot_id=...)` creates a machine from a snapshot.

### 0.3.2

- `download_url(..., if_sha256=...)`: the URL delivers exactly that content or fails.
- The API key is sent only to the API's own host, port and scheme, also when a redirect is followed.

### 0.3.1

- Command output (`output()`, `logs()`, `stream()` and `run()`) is read 1 MiB per request instead of 64 KiB, so a large output takes far fewer requests.
- Behind an `HTTPS_PROXY`, the connection is kept between requests, as it already was without a proxy.
- Fix: `sb.files.remove` (and any call with `max_retries=0`) could be sent twice if the connection dropped before the answer. The second one reported `FileNotFoundError` for a file that had been removed. It is now sent once; a lost answer raises a connection error, so check with `exists`.

### 0.3.0

- New: `sb.files` — `read`, `write`, `list`, `get_info`, `exists`, `make_dir`, `rename`, `remove` and `chmod` for files in a running sandbox, with SHA-256 checks and `if_absent` / `if_sha256` conditions.
- New: `upload` / `download` (streamed, with progress, cancel and resume), `upload_dir` / `download_dir`, `write_files` / `read_files`, and single-use `download_url` / `upload_url`.
- `machine_disk_full` is also exported as `MachineDiskFullError` and `NotEnoughSpaceError`.
- Requests reuse one kept-alive connection per thread instead of opening a new one each time, which saved about 0.25 s on every call after the first (measured: 0.34 s → 0.09 s per request). `sb.run()` makes three or more calls, so commands return noticeably sooner. A configured HTTP(S) proxy is still honoured. A command start is never sent twice: after a dropped connection it is not retried. `Client` can be closed with `close()` or used as `with Client() as c:`.
- `run()` and `wait()` on a command recheck after 0.1 s, then 0.2, 0.4 and so on up to `poll_interval` (1 s). A command that finishes in milliseconds no longer waits up to a second for its result; long-running commands are still checked once per `poll_interval`.
- Rate-limit waits default to 120 seconds (`rate_limit_wait=`, seconds, default 120; was 60). A burst of 100 creates against the 1/s machine limit queues for about 80 seconds, so with the old default one create in a 10-way burst could still raise `RateLimitError`. Pass a smaller value to fail faster.

### 0.2.8

- `start(exec_id=...)` with an id you chose: if the connection drops before the API answers, it now raises `ExecStartUnconfirmed` carrying that id. It used to look the id up and could return an earlier job that had used the same id, as if it were this command. Poll the id (`sb.job(e.exec_id)`) to find out what happened. `run()` and `start()` without an id are unchanged: the id they generate cannot belong to anything else, so they still look it up.
- `exec_id=""` raises `InvalidArgumentError` instead of being treated as "generate one".
- `Sandbox.connect("")` raises `InvalidArgumentError` (a `SistemoError`, as before).

### 0.2.7

- A `409 exec_id_in_use` for an id the SDK generated itself (you did not pass one) now returns that command's job instead of raising. A fresh id cannot belong to anyone else, so the 409 means this same start reached the machine twice; the command is running. An id you choose still raises on reuse, as in 0.2.5.
- `timeout=` now bounds the whole request, including reading the response body. It was applied to each socket read, so a server sending its body slowly could hold a call far longer (a 2-second timeout took 7.8 seconds against one byte every 0.6 s). The JS SDK already behaved this way.
- A `502`, `504` or other proxy error (an HTML or empty body, not the API's JSON error) on `start()` / `run()` is no longer reported as a failure. The command may have started before the reply was lost, so `run()` now looks the job up by the id it generated and waits on it, as it does after a dropped connection, and never sends the command again. With an `exec_id` you chose, `start()` raises `ExecStartUnconfirmed` carrying that id. An error from the API itself (`no_host_available`, …) is still raised as before.
- An id refused before sending (`""`, `.`, `..`) on `start()` now raises `InvalidArgumentError`; it was reported as `ExecStartUnconfirmed`, "the command may be running", although nothing was sent.

### 0.2.6

- A `429` no longer uses up `max_retries`. A call that is safe to retry (a create, a GET, a DELETE, a POST with an idempotency key) waits out rate limits after `Retry-After` for up to `rate_limit_wait=` (seconds, default 60), so a burst of creates (say 10 at once against the 1/s machine limit) completes instead of raising after three tries. `max_retries=0` still disables every retry.
- Security: every id you pass (machine, volume, snapshot, exec) is sent as one URL path segment. Before, an id was put into the path as it was, so a `?` or `#` in an id taken from untrusted input cut the path short and changed the request. `""`, `.` and `..` now raise `InvalidArgumentError`. Upgrade if your code passes ids that come from your own users.

### 0.2.5

- `start()` with an `exec_id` that is already in use raises `APIError` 409 `exec_id_in_use`. It returned the earlier job instead, so the new command silently never ran.
- Retries honour `Retry-After` on a `503` as well as a `429`; the API sends it on every retryable `503`.
- `Sandbox(idempotency_key="")` raises `InvalidArgumentError`, as `Client` already did; it was replaced by a generated key.

### 0.2.4

- `Sandbox.close()` keeps trying until the machine is deleted — through rate limits (honouring `Retry-After`), dropped connections and a machine still mid-transition — for up to `timeout` seconds (default `CLOSE_TIMEOUT`, 120), whatever `max_retries` says. A machine already gone counts as closed. Tearing many machines down at once no longer leaves some running and billed.
- A `with Sandbox()` block that could not delete its machine now emits a `RuntimeWarning` naming it, instead of failing silently.
- `idempotency_key=""` is refused (it was silently dropped), and `allow="pypi.org"` raises `InvalidArgumentError` (still a `TypeError` too).

### 0.2.3

- `ExecResult.oom_killed` and `Job.oom_killed`: true when the machine ran out of memory and the kernel killed the command (usually exit code 137). The API has reported it; the SDK dropped it.
- An `idempotency_key` longer than 255 printable ASCII characters is refused before anything is sent (`InvalidArgumentError` (a `SistemoError` and a `ValueError`)). A long one was refused by proxies first — HTML at 8 KiB, and a CDN 520 past ~16 KiB that the client retried.
- Client-side refusals (a bad `network`, `allow` without `"locked"`, a bad key) raise `InvalidArgumentError`, which is also a `ValueError` as before — so they are catchable as `SistemoError`, like the JS SDK.

### 0.2.2

- A 429's `Retry-After` is spread over up to half as long again, so many callers refused at once (parallel creates) do not all retry in the same instant.
- `set_network` / create refuse a `network` other than `"open"` or `"locked"` with that message, before anything is sent.

### 0.2.1

- `set_network` is retried on a dropped connection or a 5xx/429 (a full replace is safe to repeat).
- A bare string for `allow` is a `TypeError` (it was split into characters), and `allow` without `network="locked"` is refused before anything is sent.
- Docs: box vs proxy secrets, and the CA variables not to override.

### 0.2.0

- Locked networks: `Sandbox(network="locked", allow=[...])`, `sb.set_network(network, allow)` and `sb.egress(action=, limit=)`. `sb.network` and `sb.allow` are read back from every machine response. A create without these arguments sends exactly what 0.1.x sent, so the open default is unchanged.
- Secrets by name: `Sandbox(secrets=[...])`, `sb.secrets.bind(...)` / `unbind(...)` / `names`, and `Client.list_secrets()`. Values are never returned.

### 0.1.8

- `Sandbox.stop()` powers a machine off (`POST /v1/machines/{id}/stop`). `Sandbox.boot()` powers it on (`POST /v1/machines/{id}/start`). `start()` still starts a command.
- `Sandbox.wait(timeout)` polls until `running`. The deadline is required. `connect()` does not wait. `stopped`, `stopping`, `error`, `destroyed`, and `destroying` fail immediately. `MachineTimeout` is only the deadline.
- Snapshot create, list, restore, and delete. Lists use `next_cursor`.
- `Client.list_images()` returns the catalog from `GET /v1/images`.
- `Client.get_quotas()` returns the body of `GET /v1/quotas`.

### 0.1.7

- GET of a minted `exec_id` after a dropped start retries 404 for a few seconds. The API can 404 for 0.2–0.5 s while still accepting the POST; a single GET treated that as "nothing started" while the command ran to completion.

### 0.1.6

- A dropped `start()` / `run()` is recovered by GET of the minted `exec_id`, never by re-POSTing. If GET also fails, `ExecStartUnconfirmed` still carries the id.
- After a command has already succeeded, unread output is empty stdout — not `lost=True`.

### 0.1.5

- `TooManyExecsError` for the 17th concurrent `run()` / `start()`.
- `ProcessLimitError`, `DiskFullError`, `OutOfMemoryError`, `MachineNotRunningError`.
- `run()` / `wait()` return `lost=True` when the machine stops mid-wait.
- `POST /execs` is never retried, including dropped connections.

### 0.1.4

- Abort kept through the response body (JS no longer hangs 300 s).
- GET retries after a dropped connection; raw stdlib errors wrapped.
- Non-object 2xx JSON is `SistemoError`.
- `retryable` / `doc_url` on `APIError`; `InsufficientBalanceError` for HTTP 402.
- Pagination helpers (`Page`, `iter_*`, JS `nextCursor`); `Sandbox.connect()`; `ExecResult.lost`.
