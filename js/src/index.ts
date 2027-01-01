/// <reference lib="esnext.disposable" preserve="true" />
/**
 * Sistemo — run AI agents and untrusted code in real isolated microVMs.
 *
 * ```ts
 * import { Sandbox } from "@sistemo/sdk";
 *
 * const sb = await Sandbox.create();              // reads SISTEMO_API_KEY
 * const res = await sb.run("python3 -c 'print(2 + 2)'");
 * console.log(res.stdout, res.exitCode);
 * await sb.close();
 * ```
 */

const DEFAULT_BASE_URL = "https://api.sistemo.io";

// Sent on every request from non-browser runtimes (Node/Bun/Deno). A real
// User-Agent is required: the API refuses generic library UAs with a 403.
// Browsers ignore attempts to set User-Agent and send their own, so this is a
// no-op there.
const USER_AGENT = "@sistemo/sdk/0.9.0";

/**
 * How long a read that answers JSON waits for its answer to START before it is
 * sent again on a new connection. The API answers these within 30 s or with an
 * error, so a longer silence is a dead connection: a network that changed under
 * an open one (a VPN, a laptop that moved, a NAT that forgot it) drops its
 * packets without closing it, and a status poll then hung for the whole
 * `timeoutMs`, two minutes, while a new connection would have worked at once.
 */
const ANSWER_STARTS_WITHIN_MS = 45_000;

/** One page of command output: the most the API gives in one answer. */
const OUTPUT_PAGE = 1 << 20;

/**
 * After a POST /execs whose ACK was lost, GET of the minted id retries 404
 * for this long. The API can 404 for 0.2–0.5 s while still accepting the
 * request; a single GET treated that as "nothing started" while the command
 * finished.
 *
 * Never re-POST — even with the same id — once the request body may have
 * left this process. The minted execId is the handle we already hold: GET it.
 * Tests set both to 0 so a genuine miss stays fast.
 */
export const startLookup = { ms: 3000, intervalMs: 200 };

// 520 to 524 are the network in front of the API: it lost its connection, or got no answer in time.
const RETRY_STATUSES = new Set([408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524]);

export class SistemoError extends Error {}

/**
 * An argument this SDK refused before sending anything (an empty or over-long
 * idempotency key, an id of "", "." or "..", an unknown network mode). The same
 * name as Python's `InvalidArgumentError`; it is a {@link SistemoError}, so
 * existing `catch` blocks still see it.
 */
export class InvalidArgumentError extends SistemoError {
  constructor(message: string) {
    super(message);
  }
}

/**
 * One URL path segment for an id the caller passed in.
 *
 * An id is interpolated into a path like `/v1/volumes/${id}`. Unencoded, an id
 * of "../machines/<uuid>" or "x?y#z" changes which route the request reaches —
 * fetch resolves ".." before sending. encodeURIComponent keeps "/", "?" and "#"
 * inside the segment; ".", ".." and "" are refused because encoding leaves them
 * meaningful.
 */
export function seg(value: string): string {
  const text = String(value);
  if (text === "" || text === "." || text === "..") {
    throw new InvalidArgumentError(`invalid id: ${JSON.stringify(text)}`);
  }
  return encodeURIComponent(text);
}

export class APIError extends SistemoError {
  readonly status: number;
  readonly detail: string;
  readonly code?: string;
  /**
   * The parsed response body, when there was one.
   *
   * Some errors carry a field the caller genuinely needs — a failed `start()`
   * returns the `exec_id` of a command that may well be running, and throwing
   * that away would leave it unaddressable.
   */
  readonly body: Record<string, unknown>;
  /**
   * Seconds from `Retry-After`, as the API sent it (0.4.1: it was capped at 60,
   * so an hour read as a minute). The SDK never sleeps more than 60 s on one retry.
   */
  readonly retryAfter?: number;
  /**
   * Whether sending the identical request again later can succeed without
   * changing anything (from the API; `undefined` when it did not say).
   */
  readonly retryable?: boolean;
  /** The docs entry for `code` — what it means and what to do. */
  readonly docUrl?: string;
  private readonly explicitRequestId?: string;
  constructor(
    status: number,
    detail: string,
    code?: string,
    body?: Record<string, unknown>,
    extra?: { retryAfter?: number; requestId?: string },
  ) {
    super(`[${status}] ${detail}${code ? ` (${code})` : ""}`);
    this.status = status;
    this.detail = detail;
    this.code = code;
    this.body = body ?? {};
    this.retryAfter = extra?.retryAfter;
    this.explicitRequestId = extra?.requestId;
    this.retryable = typeof this.body.retryable === "boolean" ? this.body.retryable : undefined;
    this.docUrl = typeof this.body.doc_url === "string" && this.body.doc_url ? this.body.doc_url : undefined;
  }
  get requestId(): string | undefined {
    if (this.explicitRequestId) return this.explicitRequestId;
    const v = this.body.request_id;
    return typeof v === "string" ? v : undefined;
  }
}

/** 401/403 — key missing, invalid, revoked, or a read-only key on a mutation. */
export class AuthError extends APIError {}
/**
 * 403 `quota_exceeded` — this request would exceed an account limit.
 *
 * Deliberately NOT an `AuthError`, even though both arrive as 403. They need
 * opposite handling, and conflating them sends callers to the wrong place:
 *
 * - `AuthError` — the credential cannot do this. Retrying never helps.
 * - `QuotaExceededError` — the credential is fine and the request is valid.
 *   **Retrying succeeds once the resource is freed** (stop or destroy a machine,
 *   delete a volume) or the limit is raised.
 *
 * `detail` names the dimension that bound and how much is in use; `GET /v1/quotas`
 * reports every limit alongside current usage. A message mentioning "fleet limit"
 * is a fleet-wide ceiling rather than your plan, which topping up will not lift.
 */
export class QuotaExceededError extends APIError {}

/**
 * 402 `insufficient_balance` — the prepaid wallet cannot cover this.
 *
 * Distinct from `QuotaExceededError` (free a resource and retry) and from
 * `AuthError` (the key is fine). Top up; freeing machines does not help.
 * Anything that creates ongoing cost — a machine create or start, a volume, a
 * snapshot — is refused this way.
 */
export class InsufficientBalanceError extends APIError {}

/** 404 — resource not found (or not yours). */
/**
 * 403 `public_preview_requires_payment` — public preview links (no token needed)
 * are for paid accounts. Top up once, or create a private link.
 *
 * Deliberately NOT an {@link AuthError}: the key works, and a private link with
 * the same call succeeds.
 */
export class PublicPreviewRequiresPaymentError extends APIError {}

/** 403 `public_preview_unavailable` — public preview links are not offered yet. Not an {@link AuthError}. */
export class PublicPreviewUnavailableError extends APIError {}

/**
 * 409 `preview_limit` — the sandbox has its most open preview links (20), or
 * links on its most ports (5). Revoke one with `sb.previews.revoke(...)`.
 */
export class PreviewLimitError extends APIError {}

/**
 * 409 `desktop_not_running` — the sandbox's desktop is not running. A desktop
 * sandbox starts it at boot; one stopped by hand is started again with
 * `sb.run("systemctl start sistemo-desktop")`.
 */
export class DesktopNotRunningError extends APIError {}

/** 501 from a desktop call — this sandbox has no desktop. Create it with `stack: "desktop"`. */
export class NoDesktopError extends APIError {}

/** A desktop helper's action failed on the machine; `result.error` says which. */
export class DesktopActionError extends SistemoError {
  readonly result: DesktopResult;
  constructor(result: DesktopResult, message?: string) {
    super(message ?? (result.error ? `action ${result.error.action} failed: ${result.error.message}` : "a desktop action failed"));
    this.result = result;
  }
}

export class NotFoundError extends APIError {}
/** 429 — rate limited. */
export class RateLimitError extends APIError {}

/**
 * 429 `desktop_taken_over` — a person has control of the desktop, so nothing
 * ran. Thrown after waiting `rateLimitWaitMs` for them to hand it back (120 s by
 * default). `sb.desktop.screenshot()` works meanwhile.
 */
export class DesktopTakenOverError extends RateLimitError {}

/**
 * 429 `daily_limit` — the free plan's running time for today is used, so no machine can
 * be created or started. `retryAfter` is the seconds until it can (the next day in UTC);
 * the message has the time. Not waited out.
 */
export class DailyLimitError extends RateLimitError {}

/**
 * 410 — it existed and is no longer retained.
 *
 * Deliberately NOT a `NotFoundError`. Telling a caller their job never existed,
 * when in fact its record or output aged out, invites them to re-run work that
 * already ran.
 */
export class GoneError extends APIError {}

/**
 * 501 — this machine's image predates async exec.
 *
 * **Do not retry.** The in-guest agent is baked into the image, so the answer
 * cannot change until the image is rebuilt (or the agent is updated in place).
 * Deliberately distinct from a 502/503, which mean "ask again".
 */
export class AsyncExecUnsupportedError extends APIError {}

/**
 * 503 — we could not confirm the command started, and it **may be running**.
 *
 * This is not a failure. The most dangerous thing a caller can do here is treat
 * it as one and start the command again. `execId` is the handle:
 *
 * ```ts
 * try {
 *   job = await sb.start("./deploy.sh");
 * } catch (e) {
 *   if (e instanceof ExecStartUnconfirmed) job = await sb.job(e.execId);
 * }
 * ```
 */
export class ExecStartUnconfirmed extends APIError {
  get execId(): string {
    return String(this.body.exec_id ?? "");
  }
}

/**
 * 409 `too_many_execs` — this machine already has 16 commands running.
 *
 * Wait for one to finish. Minting a new `execId` does not help; that is a
 * plain `APIError` with `exec_id_in_use`, which means "this id is taken".
 */
export class TooManyExecsError extends APIError {}

/** 409 `machine_process_limit` — the guest's process cap is full. */
export class ProcessLimitError extends APIError {}

/** 409 `machine_disk_full` — the guest has no space left to start this. */
export class DiskFullError extends APIError {}

/** 409 `machine_out_of_memory` — the guest refused this for lack of RAM. */
export class OutOfMemoryError extends APIError {}

/**
 * 409 `machine_not_running` — the machine is stopped or destroyed.
 *
 * Raised by `start()`. `wait()` / `run()` on a job that was already started
 * map this to `lost` instead: the command may have run, and we can no longer
 * say.
 */
export class MachineNotRunningError extends APIError {}

/**
 * `Sandbox.wait()` reached its deadline before the machine was running.
 *
 * The machine is unchanged. This is the caller's deadline, not a failure
 * reported by the API.
 */
export class MachineTimeout extends SistemoError {}

/** States that will not become running by polling. */
const WAIT_FAIL = new Set(["stopped", "stopping", "error", "destroyed", "destroying"]);

/** The machine (or its job record) is gone — we cannot say what ran. */
function jobUnaccountable(e: unknown): boolean {
  return (
    e instanceof MachineNotRunningError ||
    e instanceof NotFoundError ||
    e instanceof GoneError
  );
}

/**
 * 404 `file_not_found` — nothing at that path in the sandbox. A missing machine
 * is a plain {@link NotFoundError}.
 */
export class FileNotFoundError extends NotFoundError {}
/** 409 `file_exists`. */
export class FileExistsError extends APIError {}
/** 409 `is_directory`. */
export class IsADirectoryError extends APIError {}
/** 409 `not_directory`. */
export class NotADirectoryError extends APIError {}
/** 413 `file_too_large` — a file may be at most 5 GiB. */
export class FileTooLargeError extends APIError {}
/** 412 — `ifAbsent` or `ifSha256` did not hold. Nothing was changed. */
export class PreconditionFailedError extends APIError {}
/** The bytes do not match their SHA-256. */
export class FileIntegrityError extends SistemoError {}
/** A text read of a file that is not UTF-8. Read it with `"bytes"` instead; `cause` is the decoder's error. */
export class FileEncodingError extends SistemoError {}
/**
 * An upload stopped part way. Nothing at the target path has changed. Pass this
 * error as `resume` to {@link SandboxFiles.upload} to go on from where it stopped,
 * within an hour. `cause` says why it stopped.
 */
export class TransferError extends SistemoError {
  constructor(message: string, readonly uploadId = "", readonly offset = 0, options?: { cause?: unknown }) {
    super(message);
    (this as { cause?: unknown }).cause = options?.cause;
  }
}
/** The `signal` was aborted during a transfer. */
export class TransferCancelled extends TransferError {}
/** The file kept changing while it was being read. */
export class FileChangedError extends SistemoError {}

// By `code`: these share their status with unrelated errors. Null prototype, so
// a code like "constructor" finds nothing.
const FILE_ERRORS: Record<string, typeof APIError | undefined> = Object.assign(Object.create(null), {
  file_not_found: FileNotFoundError,
  file_exists: FileExistsError,
  is_directory: IsADirectoryError,
  not_directory: NotADirectoryError,
  file_too_large: FileTooLargeError,
  precondition_failed: PreconditionFailedError,
});

function apiError(
  status: number,
  detail: string,
  code?: string,
  body?: Record<string, unknown>,
  extra?: { retryAfter?: number; requestId?: string },
): APIError {
  const fileError = code ? FILE_ERRORS[code] : undefined;
  if (fileError) return new fileError(status, detail, code, body, extra);
  // 403 is two different things, told apart by `code` — never by the status.
  if (status === 403 && code === "quota_exceeded") return new QuotaExceededError(status, detail, code, body, extra);
  if (status === 403 && code === "public_preview_requires_payment") {
    return new PublicPreviewRequiresPaymentError(status, detail, code, body, extra);
  }
  if (status === 403 && code === "public_preview_unavailable") {
    return new PublicPreviewUnavailableError(status, detail, code, body, extra);
  }
  if (status === 402) return new InsufficientBalanceError(status, detail, code, body, extra);
  if (status === 401 || status === 403) return new AuthError(status, detail, code, body, extra);
  if (status === 404) return new NotFoundError(status, detail, code, body, extra);
  if (status === 410) return new GoneError(status, detail, code, body, extra);
  if (status === 429 && code === "desktop_taken_over") return new DesktopTakenOverError(status, detail, code, body, extra);
  if (status === 429 && code === "daily_limit") return new DailyLimitError(status, detail, code, body, extra);
  if (status === 429) return new RateLimitError(status, detail, code, body, extra);
  if (status === 409) {
    if (code === "too_many_execs") return new TooManyExecsError(status, detail, code, body, extra);
    if (code === "machine_process_limit") return new ProcessLimitError(status, detail, code, body, extra);
    if (code === "machine_disk_full") return new DiskFullError(status, detail, code, body, extra);
    if (code === "machine_out_of_memory") return new OutOfMemoryError(status, detail, code, body, extra);
    if (code === "machine_not_running") return new MachineNotRunningError(status, detail, code, body, extra);
    if (code === "preview_limit") return new PreviewLimitError(status, detail, code, body, extra);
    if (code === "desktop_not_running") return new DesktopNotRunningError(status, detail, code, body, extra);
    // exec_id_in_use / conflict: a plain APIError — nothing started.
  }
  if (status === 501) return new AsyncExecUnsupportedError(status, detail, code, body, extra);
  // ⚠ Only a 503 that NAMES an exec is the unconfirmed-start case. A plain 503
  // (no host available, say) is an ordinary retryable error and must not be
  // dressed up as a command that might be running.
  if (status === 503 && body && body.exec_id) return new ExecStartUnconfirmed(status, detail, code, body, extra);
  return new APIError(status, detail, code, body, extra);
}

function newIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

/**
 * A 5xx whose body is not the API's JSON error: a proxy's answer, not the
 * API's. The API answers every error with a JSON object carrying `code` and
 * `detail`; a proxy or the edge answers with HTML or nothing.
 */
function fromTheEdge(e: APIError): boolean {
  const apiBody = Boolean(e.code) || Boolean(e.body && typeof e.body.detail === "string" && e.body.detail);
  return e.status >= 500 && e.status !== 501 && !apiBody && !(e instanceof ExecStartUnconfirmed);
}

/** The first recheck of a running job (ms); later waits double up to the poll interval. */
const FIRST_RECHECK_MS = 100;

function sleep(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms));
}

/** How long {@link Sandbox.close} keeps trying to delete a machine, in ms. */
export const CLOSE_TIMEOUT_MS = 120_000;

/**
 * Whether a refused delete succeeds if close() waits and asks again: a rate
 * limit or a server-side hiccup, or a machine still mid-transition (409
 * invalid_state_transition — already being deleted, or still starting).
 */
function closeShouldWait(e: APIError): boolean {
  if (RETRY_STATUSES.has(e.status)) return true;
  return e.status === 409 && e.code === "invalid_state_transition";
}

/** Monotonic ms. `Date.now()` can jump; the 404-retry deadline must not. */
function monotonicMs(): number {
  const p = (globalThis as { performance?: { now?: () => number } }).performance;
  return typeof p?.now === "function" ? p.now() : Date.now();
}

/** Append `limit` / `cursor` when set. The API names the query `cursor`. */
function withQuery(path: string, opts?: { cursor?: string; limit?: number } & MachineFilter): string {
  if (!opts) return path;
  const q = new URLSearchParams();
  if (opts.cursor) q.set("cursor", opts.cursor);
  if (opts.limit != null) q.set("limit", String(opts.limit));
  if (opts.state) q.set("state", opts.state);
  for (const [k, v] of Object.entries(opts.metadata ?? {})) {
    // ⚠ The API compares text only, so a number would match nothing: refused here,
    // or an empty list would read as "no such machine".
    if (typeof v !== "string") {
      throw new InvalidArgumentError(`a metadata filter compares text: pass ${k} as a string (got ${JSON.stringify(v)})`);
    }
    q.set(`metadata[${k}]`, v);
  }
  const s = q.toString();
  return s ? `${path}?${s}` : path;
}

const RETRY_AFTER_CAP_SEC = 60;

/** Options for {@link Sandbox.run} / {@link Sandbox.start} given as the second argument. */
export interface RunOptions {
  /** Seconds, a whole number from 1 to 86400 (default 120). */
  timeout?: number;
  env?: Record<string, string>;
  cwd?: string;
}

/** Live output for {@link Sandbox.run}: called with each new piece of text while the command runs. */
export interface OutputCallbacks {
  /** May be async: the next piece waits for it. If it throws, the command is cancelled and `run` rejects with that error. */
  onStdout?: (text: string) => unknown;
  onStderr?: (text: string) => unknown;
}

/** Which machines to list. */
export interface MachineFilter {
  /** Only machines in this state, like `"running"`. */
  state?: string;
  /** Only machines created with all of these values, compared as text (up to 10). */
  metadata?: Record<string, string>;
}

/**
 * A number of seconds, or `{ timeout, env, cwd }`.
 * A timeout that is not a whole number of seconds is refused before sending.
 */
function runArgs<O extends object>(t: number | (RunOptions & O) | undefined, opts: O): [number, O] {
  let timeout = t;
  if (t !== null && typeof t === "object") {
    const { timeout: sec, ...rest } = t as RunOptions & O;
    timeout = sec ?? 120;
    opts = { ...opts, ...rest } as O;
  }
  if (timeout === undefined) timeout = 120;
  if (typeof timeout !== "number" || !Number.isInteger(timeout)) {
    throw new InvalidArgumentError(`timeout must be a whole number of seconds, not ${JSON.stringify(timeout)}`);
  }
  return [timeout, opts];
}

/** Seconds from a Retry-After header (delta-seconds or HTTP-date), capped at `cap` (60). */
export function parseRetryAfter(
  value: string | null | undefined,
  cap: number = RETRY_AFTER_CAP_SEC,
): number | undefined {
  if (value == null || value === "") return undefined;
  const text = String(value).trim();
  if (/^-?\d+$/.test(text)) {
    const secs = Number(text);
    if (!Number.isFinite(secs) || secs < 0) return undefined;
    return Math.min(secs, cap);
  }
  const ms = Date.parse(text);
  if (Number.isNaN(ms)) return undefined;
  const delay = (ms - Date.now()) / 1000;
  if (delay < 0) return 0;
  return Math.min(delay, cap);
}

/** @internal The uncapped Retry-After of each API error, so a 429 that asks for hours is not waited on. */
const retryAfterFull = new WeakMap<APIError, number>();

/** Milliseconds to wait before the next attempt. Tests pass `rand` so they do not sleep. */
export function retryDelayMs(
  attempt: number,
  backoffMs: number,
  maxBackoffMs: number,
  err?: { status: number; retryAfter?: number },
  rand: () => number = Math.random,
): number {
  const base = Math.min(maxBackoffMs, backoffMs * 2 ** attempt);
  let delay = base * (0.5 + rand());
  // Retry-After is honoured on a 503 as well as a 429: the API sends it on every
  // retryable 503 (a busy host, an unconfirmed answer).
  if (err?.status === 429 || err?.status === 503) {
    if (err.retryAfter == null) {
      if (err.status === 429) delay = Math.max(delay, base);
    } else {
      // Spread over up to half as long again as Retry-After, so callers refused
      // by the same limit do not all return in the same instant.
      const spread = err.retryAfter * 1000 * (1 + 0.5 * rand());
      delay = Math.min(Math.max(delay, spread), RETRY_AFTER_CAP_SEC * 1000);
    }
  }
  return delay;
}

export interface ClientOptions {
  apiKey?: string;
  baseUrl?: string;
  /** Per-request timeout in ms (default 120000 — create blocks until boot). */
  timeoutMs?: number;
  /** Extra attempts after the first (default 2 → up to 3 tries). */
  maxRetries?: number;
  /** Base backoff in ms (default 400). */
  retryBackoffMs?: number;
  /** Cap on backoff in ms (default 8000). */
  retryMaxBackoffMs?: number;
  /**
   * How long a call keeps waiting out 429s (after Retry-After) before throwing
   * RateLimitError, in ms (default 120000). Every call waits, an exec start
   * included: a 429 means nothing was done. 429s do not use up `maxRetries`.
   * `0` throws on the first 429.
   */
  rateLimitWaitMs?: number;
}

export interface RequestOptions {
  headers?: Record<string, string>;
  /** Enables safe HTTP retries for mutating methods. */
  idempotencyKey?: string;
  /** Override client maxRetries for this call. */
  maxRetries?: number;
  /** @internal Send these bytes as the body instead of JSON. */
  rawBody?: Uint8Array;
  /** @internal Resolve to a {@link RawResponse} instead of parsed JSON. */
  wantRaw?: boolean;
  /** @internal Override rateLimitWaitMs for this call (close() waits itself). */
  rateLimitWaitMs?: number;
}

/** @internal */
interface RawResponse {
  headers: Headers;
  data: Uint8Array;
}

/** Low-level API client. Most users want {@link Sandbox} instead. */
export class Client {
  readonly baseUrl: string;
  lastRequestId?: string;
  // ⚠ A real private field (#), not TypeScript's `private`, which is only a
  // compile-time check: `console.log(client)`, `util.inspect(sandbox)` and
  // `JSON.stringify(client)` all printed the full key into logs.
  readonly #apiKey: string;
  private readonly timeoutMs: number;
  private readonly answerStartsWithinMs: number = ANSWER_STARTS_WITHIN_MS;
  private readonly maxRetries: number;
  private readonly retryBackoffMs: number;
  private readonly retryMaxBackoffMs: number;
  private readonly rateLimitWaitMs: number;

  constructor(opts: ClientOptions = {}) {
    const g = globalThis as { process?: { env?: Record<string, string | undefined> } };
    const env = g.process?.env ?? {};
    const apiKey = opts.apiKey ?? env.SISTEMO_API_KEY;
    if (!apiKey) {
      throw new SistemoError(
        "no API key — pass { apiKey } or set the SISTEMO_API_KEY environment variable",
      );
    }
    this.#apiKey = apiKey;
    this.baseUrl = (opts.baseUrl ?? env.SISTEMO_BASE_URL ?? DEFAULT_BASE_URL).replace(/\/$/, "");
    this.timeoutMs = opts.timeoutMs ?? 120_000;
    this.maxRetries = opts.maxRetries ?? 2;
    this.retryBackoffMs = opts.retryBackoffMs ?? 400;
    this.retryMaxBackoffMs = opts.retryMaxBackoffMs ?? 8_000;
    this.rateLimitWaitMs = Math.max(0, opts.rateLimitWaitMs ?? 120_000);
  }

  /**
   * @internal The wait before retry `attempt`, by this client's backoff settings
   * (used by {@link Sandbox.close}).
   */
  retryDelayFor(attempt: number, err?: { status: number; retryAfter?: number }): number {
    return retryDelayMs(attempt, this.retryBackoffMs, this.retryMaxBackoffMs, err);
  }

  async request<T>(
    method: string,
    path: string,
    body?: unknown,
    opts: RequestOptions = {},
  ): Promise<T> {
    checkIdempotencyKey(opts.idempotencyKey);
    const retries = opts.maxRetries ?? this.maxRetries;
    const methodU = method.toUpperCase();
    const headers = { ...(opts.headers ?? {}) };
    let reqId: string | undefined;
    for (const [k, v] of Object.entries(headers)) {
      if (k.toLowerCase() === "x-request-id" && v) {
        reqId = v;
        break;
      }
    }
    if (!reqId) {
      reqId = newIdempotencyKey();
      headers["X-Request-Id"] = reqId;
    }
    this.lastRequestId = reqId;
    const next = { ...opts, headers };

    // ⚠ A 429 does not spend maxRetries. It means "nothing was done, come back
    // after Retry-After", and a burst (10 creates at once against the 1/s
    // machine bucket) needs more than two tries to drain: three attempts are
    // not enough.
    // ⚠ And it is waited out on EVERY call, whatever the method, key or
    // maxRetries: the API refused before doing anything, so sending the same
    // request again cannot do anything twice. Throwing it from exec starts,
    // snapshots and secret binds made every caller write the same retry loop,
    // and under load most did not. A Retry-After beyond what is left of the
    // wait (a daily transfer limit) throws at once.
    let attempt = 0;
    let limited = 0;
    let limitDeadline: number | undefined;
    for (;;) {
      try {
        return await this.once<T>(methodU, path, body, next);
      } catch (e) {
        if (e instanceof APIError && e.status === 429) {
          const now = monotonicMs();
          limitDeadline ??= now + Math.max(0, opts.rateLimitWaitMs ?? this.rateLimitWaitMs);
          const delay = this.retryDelayFor(Math.min(limited, 4), e);
          const asked = (retryAfterFull.get(e) ?? 0) * 1000;
          if (now + Math.max(delay, asked) > limitDeadline) throw e;
          limited++;
          await sleep(delay);
          continue;
        }
        const safe =
          retries > 0 &&
          (e instanceof APIError
            ? this.shouldRetryHttp(methodU, e.status, opts.idempotencyKey)
            : e instanceof SistemoError && this.retrySafe(methodU, opts.idempotencyKey));
        if (!safe) throw e;
        if (attempt >= retries) throw e;
        await this.backoff(attempt, e instanceof APIError ? e : undefined);
        attempt++;
      }
    }
  }

  private async once<T>(
    method: string,
    path: string,
    body: unknown | undefined,
    opts: RequestOptions,
  ): Promise<T> {
    const controller = new AbortController();
    const started = monotonicMs();
    // Only a read that is retried when it fails gets the short limit.
    const firstByte = method === "GET" && !opts.wantRaw && opts.maxRetries !== 0
      ? Math.min(this.timeoutMs, this.answerStartsWithinMs) : this.timeoutMs;
    let timer = setTimeout(() => controller.abort(), firstByte);
    let res: Response;
    let text = "";
    let data: Uint8Array | undefined;
    try {
      const headers: Record<string, string> = {
        Authorization: `Bearer ${this.#apiKey}`,
        Accept: "application/json",
        "User-Agent": USER_AGENT,
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...(opts.rawBody ? { "Content-Type": "application/octet-stream" } : {}),
        ...(opts.headers ?? {}),
      };
      if (opts.idempotencyKey) {
        headers["Idempotency-Key"] = opts.idempotencyKey;
      }
      res = await fetch(this.baseUrl + path, {
        method,
        headers,
        body: opts.rawBody ? (opts.rawBody as BodyInit) : body !== undefined ? JSON.stringify(body) : undefined,
        signal: controller.signal,
      });
      clearTimeout(timer);
      timer = setTimeout(() => controller.abort(), Math.max(1, started + this.timeoutMs - monotonicMs()));
      // ⚠ Keep the abort live through the body read. Clearing it when fetch()
      // resolves (headers only) left a hung body waiting on Node's default
      // undici bodyTimeout — 300 s. That is the slow-response hang.
      if (opts.wantRaw && res.ok) data = new Uint8Array(await res.arrayBuffer());
      else text = await res.text();
    } catch (e) {
      throw new SistemoError(`connection error: ${(e as Error).message}`);
    } finally {
      clearTimeout(timer);
    }
    if (!res.ok) {
      let detail = "request failed";
      let code: string | undefined;
      let body: Record<string, unknown> | undefined;
      try {
        const parsed = JSON.parse(text);
        // Some errors use `error` rather than `detail` (an unconfirmed exec
        // start is the live example), so fall back rather than reporting
        // "request failed" over a message that was right there.
        detail = parsed.detail ?? parsed.error ?? detail;
        code = parsed.code;
        if (parsed && typeof parsed === "object") body = parsed as Record<string, unknown>;
      } catch {
        /* non-JSON error body */
      }
      // As sent (0.4.1): retryDelayMs caps each sleep at a minute itself.
      const retryAfter = parseRetryAfter(res.headers.get("Retry-After"), Infinity);
      let requestId: string | undefined;
      if (body && typeof body.request_id === "string") requestId = body.request_id;
      if (!requestId) requestId = res.headers.get("X-Request-Id") ?? this.lastRequestId;
      const err = apiError(res.status, detail, code, body, { retryAfter, requestId: requestId ?? undefined });
      const full = parseRetryAfter(res.headers.get("Retry-After"), Infinity);
      if (full !== undefined) retryAfterFull.set(err, full);
      throw err;
    }
    if (data) return { headers: res.headers, data } as T;
    // ⚠ JSON.parse after a 2xx used to sit outside the fetch try/catch, so a
    // proxy HTML 200 leaked SyntaxError — not a SistemoError, and GET did not
    // retry. A 200 whose body is `null` or an array is the same class of lie:
    // this API's 2xx bodies are objects.
    let parsed: unknown;
    try {
      parsed = text ? JSON.parse(text) : {};
    } catch (e) {
      throw new SistemoError(`invalid JSON response: ${(e as Error).message}`);
    }
    if (parsed == null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new SistemoError("invalid JSON response: expected an object");
    }
    return parsed as T;
  }

  /**
   * Whether replaying this call cannot start a second side effect.
   *
   * ⚠ POST /execs has no Idempotency-Key. A dropped connection after the guest
   * accepted the start would re-run the script if we retried.
   */
  private retrySafe(method: string, idempotencyKey?: string): boolean {
    if (method === "GET" || method === "HEAD" || method === "OPTIONS" || method === "DELETE" || method === "PUT") {
      // PUT's one use is a file part, which the API never writes twice.
      return true;
    }
    return Boolean(idempotencyKey);
  }

  private shouldRetryHttp(
    method: string,
    status: number,
    idempotencyKey?: string,
  ): boolean {
    if (!RETRY_STATUSES.has(status)) return false;
    return this.retrySafe(method, idempotencyKey);
  }

  private async backoff(attempt: number, err?: APIError): Promise<void> {
    await sleep(
      retryDelayMs(attempt, this.retryBackoffMs, this.retryMaxBackoffMs, err),
    );
  }

  // --- volumes (incl. detachable root volumes) ---------------------------

  /**
   * List the account's volumes (root and data).
   *
   * `nextCursor` is `null` on the last page; pass it back as `{ cursor }` for
   * the next one. Walk every page with {@link iterVolumes}.
   */
  async listVolumes(opts?: { cursor?: string; limit?: number }): Promise<{
    volumes: Volume[];
    nextCursor: string | null;
  }> {
    const out = await this.request<{ volumes?: Volume[] | null; next_cursor?: string | null }>(
      "GET",
      withQuery("/v1/volumes", opts),
    );
    return { volumes: out.volumes ?? [], nextCursor: out.next_cursor ?? null };
  }

  /** Yield every volume, following `nextCursor` until the last page. */
  async *iterVolumes(opts?: { limit?: number }): AsyncGenerator<Volume> {
    yield* this.iterPages((cursor) => this.listVolumes({ cursor, limit: opts?.limit }), (p) => p.volumes);
  }

  /**
   * List the account's machines, all or those that match `state` and `metadata`.
   * Same paging contract as {@link listVolumes}.
   */
  async listMachines(opts?: { cursor?: string; limit?: number } & MachineFilter): Promise<{
    machines: Machine[];
    nextCursor: string | null;
  }> {
    const out = await this.request<{ machines?: Machine[] | null; next_cursor?: string | null }>(
      "GET",
      withQuery("/v1/machines", opts),
    );
    return { machines: out.machines ?? [], nextCursor: out.next_cursor ?? null };
  }

  /**
   * One machine (`GET /v1/machines/{id}`), as {@link listMachines} returns it.
   * To work with it, use `Sandbox.connect(id)` instead.
   */
  getMachine(machineId: string): Promise<Machine> {
    return this.request("GET", `/v1/machines/${seg(machineId)}`);
  }

  /** One snapshot (`GET /v1/snapshots/{id}`), as {@link listSnapshots} returns it. */
  getSnapshot(snapshotId: string): Promise<Snapshot> {
    return this.request("GET", `/v1/snapshots/${seg(snapshotId)}`);
  }

  /** Yield every machine, following `nextCursor` until the last page. */
  async *iterMachines(opts?: { limit?: number } & MachineFilter): AsyncGenerator<Machine> {
    yield* this.iterPages((cursor) => this.listMachines({ ...opts, cursor }), (p) => p.machines);
  }

  private async *iterPages<T, P extends { nextCursor: string | null }>(
    fetch: (cursor?: string) => Promise<P>,
    items: (page: P) => T[],
  ): AsyncGenerator<T> {
    let cursor: string | undefined;
    for (;;) {
      const page = await fetch(cursor);
      for (const item of items(page)) yield item;
      const nxt = page.nextCursor;
      if (!nxt || nxt === cursor) return;
      cursor = nxt;
    }
  }

  /** Create a standalone data volume. */
  createVolume(name: string, sizeGb: number): Promise<Volume> {
    return this.request(
      "POST",
      "/v1/volumes",
      { name, size_gb: sizeGb },
      { idempotencyKey: newIdempotencyKey() },
    );
  }

  /** Attach a volume (root or data) to a STOPPED machine. */
  attachVolume(machineId: string, volumeId: string): Promise<{ status: string }> {
    return this.request(
      "POST",
      `/v1/machines/${seg(machineId)}/volume/attach`,
      { volume_id: volumeId },
      { idempotencyKey: newIdempotencyKey() },
    );
  }

  /**
   * Detach a volume from a STOPPED machine. A detached root volume's disk is
   * preserved and can be re-attached or booted onto a new sandbox.
   */
  detachVolume(machineId: string, volumeId: string): Promise<{ status: string }> {
    return this.request(
      "POST",
      `/v1/machines/${seg(machineId)}/volume/detach`,
      { volume_id: volumeId },
      { idempotencyKey: newIdempotencyKey() },
    );
  }

  /** Delete a detached volume. */
  deleteVolume(volumeId: string): Promise<{ status: string }> {
    return this.request("DELETE", `/v1/volumes/${seg(volumeId)}`);
  }

  /**
   * Account limits and current usage (`GET /v1/quotas`).
   *
   * The body is returned as the API sent it (`tier`, `quotas`, `per_machine`).
   * Unknown fields are kept.
   */
  getQuotas(): Promise<Quotas> {
    return this.request("GET", "/v1/quotas");
  }

  /**
   * The image catalog (`GET /v1/images`).
   *
   * Each item is one catalog image. Pass its `name` as `stack` when creating
   * a sandbox. An empty catalog is `[]`, never null.
   */
  async listImages(): Promise<Image[]> {
    const out = await this.request<{ images?: Image[] | null }>("GET", "/v1/images");
    return out.images ?? [];
  }

  /**
   * The account's secrets — names, custody, hosts, bound-machine counts
   * (`GET /v1/secrets`). Never a value; secrets are created in the dashboard.
   */
  async listSecrets(): Promise<SecretInfo[]> {
    const rec = await this.request<{ secrets?: SecretInfo[] | null }>("GET", "/v1/secrets");
    return rec?.secrets ?? [];
  }

  /** List the account's snapshots. Same paging contract as {@link listVolumes}. */
  async listSnapshots(opts?: { cursor?: string; limit?: number }): Promise<{
    snapshots: Snapshot[];
    nextCursor: string | null;
  }> {
    const out = await this.request<{ snapshots?: Snapshot[] | null; next_cursor?: string | null }>(
      "GET",
      withQuery("/v1/snapshots", opts),
    );
    return { snapshots: out.snapshots ?? [], nextCursor: out.next_cursor ?? null };
  }

  /** Yield every snapshot, following `nextCursor` until the last page. */
  async *iterSnapshots(opts?: { limit?: number }): AsyncGenerator<Snapshot> {
    yield* this.iterPages(
      (cursor) => this.listSnapshots({ cursor, limit: opts?.limit }),
      (p) => p.snapshots,
    );
  }

  /** Roll a volume back to this snapshot (`POST /v1/snapshots/{id}/restore`). */
  restoreSnapshot(snapshotId: string): Promise<Snapshot> {
    return this.request("POST", `/v1/snapshots/${seg(snapshotId)}/restore`);
  }

  /** Delete a snapshot (`DELETE /v1/snapshots/{id}`). */
  deleteSnapshot(snapshotId: string): Promise<{ status: string }> {
    return this.request("DELETE", `/v1/snapshots/${seg(snapshotId)}`);
  }
}

export interface Volume {
  id: string;
  name: string;
  size_gb: number;
  role: string;
  state: string;
  machine_id?: string;
}

export interface Machine {
  id: string;
  name?: string;
  state: string;
  vcpus?: number;
  memory_mb?: number;
  rootfs_size_gb?: number;
  stack?: string;
  root_volume_id?: string;
}

export interface QuotaDimension {
  name: string;
  used: number;
  limit: number;
  description?: string;
}

/** Body of `GET /v1/quotas`. Extra fields the API adds are kept at runtime. */
export interface Quotas {
  tier?: string;
  quotas?: QuotaDimension[];
  per_machine?: { vcpus?: number; memory_mb?: number };
}

/** One catalog image from `GET /v1/images`. `name` is the create `stack`. */
export interface Image {
  name: string;
  template_id?: string;
  revision?: string;
  display_name?: string;
  description?: string;
  is_default?: boolean;
  status?: string;
}

export interface Snapshot {
  id: string;
  name?: string;
  state?: string;
  machine_id?: string | null;
  origin_volume_id?: string | null;
}

/** One page of `jobs()`. A real array plus `nextCursor`. */
export type JobPage = Job[] & { nextCursor: string | null };

export interface ExecResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  truncated?: boolean;
  requestId?: string;
  /** True only for a command that finished and exited 0. A lost command is never ok. */
  ok?: boolean;
  /**
   * The machine could not account for this command.
   *
   * ⚠ When true, `exitCode` is a PLACEHOLDER (-1) and means nothing — we can
   * say neither that the command ran nor that it did not. Without this flag a
   * machine that died mid-command is indistinguishable from a command that
   * genuinely exited -1.
   */
  lost?: boolean;
  /**
   * The machine ran out of memory and the kernel killed this command (or
   * something it started) — usually exit code 137. Give it more memory, or make
   * it use less; re-running as-is will likely hit the same wall.
   */
  oomKilled?: boolean;
}

export interface SandboxOptions extends ClientOptions {
  client?: Client;
  name?: string;
  vcpus?: number;
  memoryMb?: number;
  rootfsSizeGb?: number;
  stack?: string;
  metadata?: Record<string, unknown>;
  /** Boot from an existing (detached/preserved) root volume instead of a fresh
   * template clone. Size/stack come from the volume. */
  rootVolumeId?: string;
  /** Create the machine from a snapshot's disk (a clone; the snapshot stays).
   * Cannot be combined with {@link rootVolumeId}. */
  snapshotId?: string;
  /** Optional fixed Idempotency-Key for create (default: random UUID). */
  idempotencyKey?: string;
  /**
   * `"locked"` limits outbound traffic to the hosts in {@link allow} (HTTP and
   * HTTPS only; an empty list means no outbound access). Omit for the default
   * open network.
   */
  network?: "open" | "locked";
  /** Host names a locked machine may reach — exact, or with one leading `*.`. */
  allow?: string[];
  /**
   * Secret names to bind; each becomes an env var of that name in this
   * machine's commands. A **box** secret's variable holds the value (code on
   * the machine can read it). A **proxy** secret's holds a `sist_ph_…`
   * placeholder — the value is added only on HTTPS to the secret's hosts, so it
   * needs `network: "locked"` with those hosts in `allow`. On such a machine do
   * not set SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE or
   * NODE_EXTRA_CA_CERTS in a command's env: the server sets them so HTTPS
   * clients trust the machine's own CA.
   */
  secrets?: string[];
  /**
   * Existing data volumes (their ids, up to 4) to attach before the first boot:
   * the first is `/dev/vdb`, the next `/dev/vdc`. The machine is placed where they
   * are, so they must be detached and on one host (a 409 otherwise). They are
   * already formatted: `mkdir -p /data && mount /dev/vdb /data`. They stay when the
   * sandbox is closed; end writes with `sync`.
   */
  volumes?: string[];
  /**
   * For the free plan, whose machines run for a limited time each day. `true`, the default
   * there, deletes the machine and its disk when the time ends; data volumes stay. `false`
   * keeps it: it is stopped, and can be started the next day. The free plan keeps one machine
   * (`QuotaExceededError` for a second). No effect on a paid account. See also `keep()`.
   */
  ephemeral?: boolean;
}

/** One row of a locked machine's egress log. */
export interface EgressEvent {
  host: string;
  action: "allowed" | "blocked";
  at: string;
}

/** A locked machine's egress log. `complete` is false when rows may be missing. */
export interface EgressLog {
  activity: EgressEvent[];
  complete: boolean;
}

/** A stored secret as the API shows it — never a value. */
export interface SecretInfo {
  name: string;
  custody: "box" | "proxy" | string;
  hosts: string[];
  /** Proxy only: where the request carries the placeholder — bearer, basic, header:<Name> or query:<param>. */
  presentation?: string;
  /** Proxy only: the value is added only for this HTTP method. */
  method?: string;
  /** Proxy only: the value is added only for paths at or below this one. */
  path_prefix?: string;
  /** Live (not destroyed) machines it is bound to. */
  bound_machines: number;
  created_at: string;
  updated_at: string;
}

type MachineRecord = {
  id?: string;
  state?: string;
  root_volume_id?: string;
  network?: string;
  allow?: string[];
  secrets?: string[];
  ephemeral?: boolean;
};

/** One file, directory or link in a sandbox. */
export interface FileInfo {
  path: string;
  name: string;
  type: "file" | "dir" | "symlink" | "other";
  size: number;
  /** Octal text, like "0644". */
  mode: string;
  owner: string;
  group: string;
  /** RFC 3339. */
  mtime: string;
  symlink_target?: string;
  /** Set after a write. */
  sha256?: string;
  /** Changes whenever the file does. */
  version?: string;
}

export interface WriteFileOptions {
  /** Refuse to replace anything. */
  ifAbsent?: boolean;
  /** Replace only a file with this SHA-256. */
  ifSha256?: string;
  /** Octal text, like "0755". */
  mode?: string;
}

export interface UploadOptions extends WriteFileOptions {
  onProgress?: (sent: number, total: number) => void;
  signal?: AbortSignal;
  /** The error a stopped upload threw: go on from there. */
  resume?: TransferError;
}

export interface DownloadOptions {
  expectedSha256?: string;
  /** Starts over if the file in the sandbox changes. */
  onProgress?: (received: number, total: number) => void;
  signal?: AbortSignal;
}

/** One file's outcome in {@link SandboxFiles.writeFiles} or {@link SandboxFiles.readFiles}. */
export interface BatchResult {
  path: string;
  ok: boolean;
  /** False when the sandbox stopped answering before this file was tried. */
  attempted: boolean;
  /** The API's error code, when not `ok`. */
  code?: string;
  detail?: string;
  sha256?: string;
  /** A read's content. */
  data?: Uint8Array;
}

// The API's limits for one batch.
const BATCH_OPS = 100;
const BATCH_BYTES = 4 << 20;

/** The file changed between two pages of a read. */
class FileChangedMidRead extends Error {}

function toBase64(data: Uint8Array): string {
  let s = "";
  for (let i = 0; i < data.length; i += 0x8000) s += String.fromCharCode(...data.subarray(i, i + 0x8000));
  return btoa(s);
}

function fromBase64(text: string): Uint8Array {
  return Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
}

// Node's modules, only for the methods that touch local files. The name is a
// variable so that bundlers for the browser do not try to resolve it.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
async function nodeModule(name: string): Promise<any> {
  try {
    return await import(name);
  } catch {
    throw new SistemoError("local files need Node, Bun or Deno — use write and read here");
  }
}

// What downloadDir unpacks at most: the archive comes from code nobody vouches for,
// and a few MB of gzip can hold terabytes of zeros.
const DIR_BYTES = 5 * 2 ** 30;
const DIR_ENTRIES = 100_000;

/** The directory part of a path, "" when there is none to create. */
function parentOf(path: string): string {
  const p = path.replace(/\/+$/, "");
  return p.slice(0, Math.max(0, p.lastIndexOf("/")));
}

const shQuote = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`;

/**
 * Size of one PUT, and how often a read starts over when the file changes
 * underneath it. Tests make the part small.
 *
 * A file with more than `parallelFrom` left to send asks whether its parts may go
 * at once. ⚠ Each connection then starts with `minPart` and grows only with the
 * speed it measured: eight large parts sharing a slow line would each outlast the
 * request timeout, where one at a time would not. `window` is how far past the
 * first missing byte parts are sent.
 */
export const fileTransfer = {
  partBytes: 8 << 20, readTries: 3,
  parallelFrom: 4 << 20, minPart: 1 << 20, maxPart: 4 << 20, partMs: 4_000, window: 64 << 20, backOffMs: 5_000,
  // Connections beyond each upload's own, for the whole process. An account may
  // have 16 transfers at once, so a program that already runs many uploads must
  // not multiply them.
  extraConnections: 7,
};

type FilePart = { start: number; data: Uint8Array };
type PutPart = (
  offset: number, data: Uint8Array, final: boolean, opts?: { rateLimitWaitMs?: number },
) => Promise<{ file: FileInfo | null; parallel?: boolean }>;

/** A refusal that holds for the whole upload, rather than an interruption. */
const isRefusal = (e: unknown) => e instanceof APIError && e.status >= 400 && e.status < 500 && e.status !== 429;

/**
 * One upload: sends the bytes from `acked` to `total`, then the final request.
 * `read` returns the next n bytes of the source and is never called twice at once.
 */
class FileUpload {
  private next: number; // the first byte nobody has taken
  private sent: number; // bytes answered, in any order
  private reported: number;
  private readonly ahead = new Map<number, number>(); // answered past a missing part: start -> end
  private again: FilePart[] = []; // parts a helper gave back
  private stopped = false;
  private failed = false;
  private error: unknown;
  private reading: Promise<unknown> = Promise.resolve();
  private wakers: (() => void)[] = [];

  constructor(
    private readonly put: PutPart,
    private readonly read: (offset: number, n: number) => Promise<Uint8Array>,
    /** Where a resumed upload can go on. */
    public acked: number,
    private readonly total: number,
    private readonly check: (acked: number) => void = () => {},
    private readonly onProgress?: (sent: number, total: number) => void,
  ) {
    this.next = this.sent = this.reported = acked;
  }

  /** Resolves to the answer of the final request. */
  async run(): Promise<{ file: FileInfo | null }> {
    if (this.total - this.acked > fileTransfer.parallelFrom) {
      this.check(this.acked);
      // An empty part opens the upload, and its answer says whether the sandbox
      // takes the others in any order. One with an older agent does not.
      if ((await this.put(this.acked, new Uint8Array(0), false)).parallel === true) {
        await this.atOnce();
        return this.put(this.total, new Uint8Array(0), true);
      }
    }
    for (;;) {
      this.check(this.acked);
      const data = await this.read(this.acked, Math.min(fileTransfer.partBytes, this.total - this.acked));
      const final = this.acked + data.length === this.total;
      const out = await this.put(this.acked, data, final);
      this.acked += data.length;
      this.onProgress?.(this.acked, this.total);
      if (final) return out;
    }
  }

  private wake() {
    const w = this.wakers;
    this.wakers = [];
    for (const f of w) f();
  }

  private wait(ms?: number): Promise<void> {
    return new Promise((resolve) => {
      const t = ms === undefined ? undefined : setTimeout(resolve, ms);
      this.wakers.push(() => { clearTimeout(t); resolve(); });
    });
  }

  private async atOnce(): Promise<void> {
    const helpers: Promise<void>[] = [];
    try {
      while (helpers.length < Math.ceil((this.total - this.acked) / fileTransfer.minPart) - 1 && fileTransfer.extraConnections > 0) {
        fileTransfer.extraConnections--;
        helpers.push(this.help().finally(() => { fileTransfer.extraConnections++; }));
      }
      let size = fileTransfer.minPart;
      for (;;) {
        this.check(this.acked);
        if (this.sent > this.reported) this.onProgress?.((this.reported = this.sent), this.total);
        const part = await this.pick(size);
        if (this.failed) throw this.error;
        if (this.acked === this.total) break;
        if (part) size = await this.send(part);
        else await this.wait(500); // the helpers have the rest
      }
      if (this.sent > this.reported) this.onProgress?.((this.reported = this.sent), this.total);
    } finally {
      this.stopped = true;
      this.wake();
      await this.reading; // the caller closes the file next
    }
  }

  private async help(): Promise<void> {
    let size = fileTransfer.minPart;
    for (;;) {
      const part = await this.pick(size);
      if (!part) {
        if (this.stopped || this.failed || this.next === this.total) return;
        await this.wait();
        continue;
      }
      try {
        size = await this.send(part, { rateLimitWaitMs: 0 });
      } catch (e) {
        // The part goes back, whatever went wrong. The upload's own loop sends it,
        // waits and retries as always, and throws if it is refused there too.
        this.again.push(part);
        this.wake();
        if (!(e instanceof APIError) || e.status !== 429) return;
        const until = monotonicMs() + fileTransfer.backOffMs;
        while (!this.stopped && monotonicMs() < until) await this.wait(until - monotonicMs());
      }
    }
  }

  private fail(e: unknown) {
    if (!this.failed) [this.failed, this.error] = [true, e];
    this.wake();
  }

  /** The next part to send, or undefined when there is none to take now. */
  private async pick(size: number): Promise<FilePart | undefined> {
    // The source is read in order, one reader at a time.
    const turn = this.reading.then(async () => {
      if (this.stopped || this.failed) return undefined;
      if (this.again.length) {
        this.again.sort((a, b) => a.start - b.start);
        return this.again.shift();
      }
      const start = this.next;
      if (start === this.total || start >= this.acked + fileTransfer.window) return undefined;
      const data = await this.read(start, Math.min(size, this.total - start));
      this.next += data.length;
      return { start, data };
    }).catch((e) => { this.fail(e); return undefined; });
    this.reading = turn;
    return turn;
  }

  /** Sends a part; resolves to the size this connection's next one should have. */
  private async send({ start, data }: FilePart, opts?: { rateLimitWaitMs?: number }): Promise<number> {
    const began = monotonicMs();
    await this.put(start, data, false, opts);
    this.sent += data.length;
    this.ahead.set(start, start + data.length);
    for (let end; (end = this.ahead.get(this.acked)) !== undefined; ) {
      this.ahead.delete(this.acked);
      this.acked = end;
    }
    this.wake();
    const grown = Math.floor((data.length / Math.max(monotonicMs() - began, 1)) * fileTransfer.partMs);
    return Math.max(fileTransfer.minPart, Math.min(fileTransfer.maxPart, grown));
  }
}

async function sha256Hex(data: Uint8Array): Promise<string> {
  let subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    // Node 18 has no global crypto. The name is a variable so that bundlers for
    // the browser, which has one, do not try to resolve it.
    const mod = "node:crypto";
    subtle = ((await import(mod)) as { webcrypto: Crypto }).webcrypto.subtle;
  }
  const digest = new Uint8Array(await subtle.digest("SHA-256", data as BufferSource));
  return Array.from(digest, (b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * Files in a **running** sandbox — `sb.files`.
 *
 * ```ts
 * await sb.files.write("/work/in.csv", "a,b\n1,2\n");
 * await sb.run("python3 /work/job.py");
 * const data = await sb.files.read("/work/out.parquet", { format: "bytes" });
 * ```
 *
 * A relative path starts at `/root`. Every transfer is checked with SHA-256. On a
 * stopped sandbox each call throws {@link MachineNotRunningError}.
 */
export class SandboxFiles {
  /** @internal */
  constructor(
    private readonly client: Client,
    private readonly id: () => string,
    private readonly run?: (script: string, timeout: number) => Promise<ExecResult>,
  ) {}

  private url(suffix: string, query: Record<string, string | number | boolean | undefined> = {}): string {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      // ⚠ A lone surrogate would be sent as U+FFFD: a different file.
      if (typeof v === "string" && /[\ud800-\udfff]/u.test(v)) throw new InvalidArgumentError(`${k} must be valid text`);
      if (v !== undefined && v !== false) q.set(k, String(v));
    }
    const s = q.toString();
    const base = `/v1/machines/${seg(this.id())}/files` + suffix;
    return s ? `${base}?${s}` : base;
  }

  /**
   * Write a file: text (as UTF-8) or bytes. It appears complete or not at all.
   * Missing parent directories are created. `ifAbsent` and `ifSha256` throw
   * {@link PreconditionFailedError} when they do not hold.
   */
  async write(path: string, data: string | Uint8Array, opts: WriteFileOptions = {}): Promise<FileInfo> {
    const bytes = typeof data === "string" ? new TextEncoder().encode(data) : data;
    if (!(bytes instanceof Uint8Array)) throw new InvalidArgumentError("data must be a string or a Uint8Array");
    if (opts.ifSha256 === "") {
      // An empty value would reach the API as "no precondition".
      throw new InvalidArgumentError("ifSha256 must not be empty — omit it to write unconditionally");
    }
    return this.withParents(path, () => this.writeBytes(path, bytes, opts));
  }

  /** Run write; if the directory is missing, create it and run it once more. */
  private async withParents<T>(path: string, write: () => Promise<T>): Promise<T> {
    try {
      return await write();
    } catch (e) {
      const parent = parentOf(path);
      if (!(e instanceof FileNotFoundError) || !parent) throw e;
      await this.mkdir(parent);
    }
    return write();
  }

  private async writeBytes(path: string, data: Uint8Array, opts: WriteFileOptions): Promise<FileInfo> {
    const read = async (pos: number, n: number) => data.subarray(pos, pos + n);
    const out = await new FileUpload(this.putter(path, newIdempotencyKey(), opts), read, 0, data.length).run();
    if (!out.file || out.file.sha256 !== (await sha256Hex(data))) {
      throw new FileIntegrityError(`${path}: the file written does not have the hash of the data sent`);
    }
    return out.file;
  }

  private putter(path: string, uploadId: string, opts: WriteFileOptions): PutPart {
    // Safe to retry: the same bytes at the same offset of the same upload_id
    // are never written twice.
    return (offset, data, final, extra) => this.client.request("PUT", this.url("/content", {
      path, upload_id: uploadId, offset, final,
      if_absent: opts.ifAbsent, if_sha256: opts.ifSha256, mode: opts.mode,
    }), undefined, { ...extra, rawBody: data });
  }

  /**
   * Read a whole file into memory, as UTF-8 text or with `{ format: "bytes" }`.
   * Text that is not UTF-8 throws; nothing is replaced. A file that changes while it is read is read
   * again from the start; one that keeps changing throws
   * {@link FileChangedError} rather than returning a mix of two versions.
   */
  read(path: string, opts?: { format?: "text"; expectedSha256?: string }): Promise<string>;
  read(path: string, opts: { format: "bytes"; expectedSha256?: string }): Promise<Uint8Array>;
  async read(path: string, opts: { format?: "text" | "bytes"; expectedSha256?: string } = {}): Promise<string | Uint8Array> {
    const format = opts.format ?? "text";
    if (format !== "text" && format !== "bytes") throw new InvalidArgumentError('format must be "text" or "bytes"');
    for (let i = 0; i < fileTransfer.readTries; i++) {
      const parts: Uint8Array[] = [];
      let size = 0;
      try {
        for await (const { data } of this.chunks(path)) {
          parts.push(data);
          size += data.length;
        }
      } catch (e) {
        if (e instanceof FileChangedMidRead) continue;
        throw e;
      }
      const out = new Uint8Array(size);
      let at = 0;
      for (const c of parts) {
        out.set(c, at);
        at += c.length;
      }
      if (opts.expectedSha256 !== undefined && (await sha256Hex(out)) !== opts.expectedSha256.toLowerCase()) {
        throw new FileIntegrityError(`${path} does not have the expected sha256`);
      }
      if (format === "bytes") return out;
      try {
        return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(out);
      } catch (e) {
        throw new FileEncodingError(`${path} is not UTF-8 text; read it with "bytes"`, { cause: e });
      }
    }
    throw new FileChangedError(`${path} kept changing while it was read`);
  }

  /** Verified bytes and the file's size; throws FileChangedMidRead if it changes. */
  private async *chunks(path: string): AsyncGenerator<{ data: Uint8Array; total: number }> {
    let offset = 0;
    let version: string | null | undefined;
    for (;;) {
      const { headers, data } = await this.client.request<RawResponse>(
        "GET", this.url("/content", { path, offset }), undefined, { wantRaw: true },
      );
      const truncated = headers.get("X-File-Truncated");
      const sum = headers.get("X-Chunk-SHA256");
      // ⚠ Without these headers it cannot be known whether the file ends here.
      if ((truncated !== "true" && truncated !== "false") || !sum) {
        throw new SistemoError("invalid file response: headers are missing");
      }
      if ((await sha256Hex(data)) !== sum) {
        throw new FileIntegrityError(`${path}: the bytes received do not match their sha256`);
      }
      const v = headers.get("X-File-Version");
      if (version !== undefined && v !== version) throw new FileChangedMidRead();
      version = v;
      offset += data.length;
      yield { data, total: Number(headers.get("X-File-Size") ?? 0) };
      if (truncated === "false") return;
      if (data.length === 0) throw new SistemoError("invalid file response: more bytes announced but none sent");
    }
  }

  // --- local files, streamed (Node, Bun, Deno) ---

  /**
   * Upload a local file of any size (up to 5 GiB) without loading it.
   *
   * Its parts go over up to 8 connections at once when the sandbox's agent takes
   * them that way (up to 32 MiB in memory), and one by one otherwise.
   *
   * When the transfer stops — the network, or `signal` — it throws
   * {@link TransferError}; pass that back as `resume` to go on from there.
   * Refusals (a failed condition, a full disk) throw as usual.
   */
  async upload(localPath: string, path: string, opts: UploadOptions = {}): Promise<FileInfo> {
    if (opts.ifSha256 === "") throw new InvalidArgumentError("ifSha256 must not be empty — omit it to write unconditionally");
    return this.withParents(path, () => this.uploadOnce(localPath, path, opts));
  }

  private async uploadOnce(localPath: string, path: string, opts: UploadOptions): Promise<FileInfo> {
    const { open } = await nodeModule("node:fs/promises");
    const { createHash } = await nodeModule("node:crypto");
    const uploadId = opts.resume?.uploadId ?? newIdempotencyKey();
    const offset = opts.resume?.offset ?? 0;
    const hash = createHash("sha256");
    const f = await open(localPath, "r");
    try {
      const total: number = (await f.stat()).size;
      if (offset > total) throw new InvalidArgumentError("the local file is now shorter than what was already sent");
      const readAt = async (pos: number, n: number): Promise<Uint8Array> => {
        const buf = new Uint8Array(n);
        for (let got = 0; got < n; ) {
          const { bytesRead } = await f.read(buf, got, n - got, pos + got);
          if (bytesRead === 0) throw new InvalidArgumentError("the local file changed while it was being read");
          got += bytesRead;
        }
        return buf;
      };
      // The part already sent still counts in the hash.
      for (let pos = 0; pos < offset; pos += 1 << 20) hash.update(await readAt(pos, Math.min(1 << 20, offset - pos)));
      const up = new FileUpload(
        this.putter(path, uploadId, opts),
        async (pos, n) => {
          const part = await readAt(pos, n);
          hash.update(part);
          return part;
        },
        offset, total,
        (acked) => {
          if (opts.signal?.aborted) {
            throw new TransferCancelled(`upload of ${path} cancelled at ${acked} of ${total} bytes`, uploadId, acked);
          }
        },
        opts.onProgress,
      );
      let out: { file: FileInfo | null };
      try {
        out = await up.run();
      } catch (e) {
        // A refusal is an answer; anything else left the upload where it was, and
        // it can go on.
        if (e instanceof InvalidArgumentError || e instanceof TransferCancelled || !(e instanceof SistemoError) || isRefusal(e)) throw e;
        throw new TransferError(`upload of ${path} stopped at ${up.acked} of ${total} bytes: ${e.message}`, uploadId, up.acked, { cause: e });
      }
      if (!out.file || out.file.sha256 !== hash.digest("hex")) {
        throw new FileIntegrityError(`${path}: the file written does not have the hash of the data sent`);
      }
      return out.file;
    } finally {
      await f.close();
    }
  }

  /**
   * Download a file of any size without loading it; resolves to its SHA-256. The
   * local file appears complete or not at all.
   */
  async download(path: string, localPath: string, opts: DownloadOptions = {}): Promise<string> {
    const fs = await nodeModule("node:fs/promises");
    const { createHash } = await nodeModule("node:crypto");
    const tmp = `${localPath}.sistemo-part-${newIdempotencyKey()}`;
    const f = await fs.open(tmp, "wx");
    try {
      let digest: string | undefined;
      try {
        for (let i = 0; i < fileTransfer.readTries && digest === undefined; i++) {
          await f.truncate(0);
          const hash = createHash("sha256");
          let got = 0;
          try {
            for await (const { data, total } of this.chunks(path)) {
              if (opts.signal?.aborted) throw new TransferCancelled(`download of ${path} cancelled`);
              for (let n = 0; n < data.length; ) n += (await f.write(data, n, data.length - n, got + n)).bytesWritten;
              hash.update(data);
              got += data.length;
              opts.onProgress?.(got, total);
            }
            digest = hash.digest("hex") as string;
          } catch (e) {
            if (!(e instanceof FileChangedMidRead)) throw e;
          }
        }
      } finally {
        await f.close();
      }
      if (digest === undefined) throw new FileChangedError(`${path} kept changing while it was read`);
      if (opts.expectedSha256 !== undefined && digest !== opts.expectedSha256.toLowerCase()) {
        throw new FileIntegrityError(`${path} does not have the expected sha256`);
      }
      await fs.rename(tmp, localPath);
      return digest;
    } catch (e) {
      await fs.rm(tmp, { force: true });
      throw e;
    }
  }

  // --- many small files ---

  private async batch(ops: { op: "write" | "read"; path: string; data?: string }[]): Promise<BatchResult[]> {
    const { results } = await this.client.request<{ results?: (Omit<BatchResult, "data"> & { data?: string })[] }>(
      "POST", this.url("/batch"), { ops },
    );
    if (!Array.isArray(results) || results.length !== ops.length) {
      throw new SistemoError("invalid batch response: not one result per file");
    }
    return results.map((r, i) => ({ ...r, data: r.ok && ops[i]!.op === "read" ? fromBase64(r.data ?? "") : undefined }));
  }

  /**
   * Write many small files in few requests; one result per file, in order. Not a
   * transaction: check each `ok`. Missing parent directories are created. A file
   * over 4 MiB needs {@link write} or {@link upload}.
   */
  async writeFiles(files: { path: string; data: string | Uint8Array }[]): Promise<BatchResult[]> {
    const items = files.map((f) => ({ path: f.path, data: typeof f.data === "string" ? new TextEncoder().encode(f.data) : f.data }));
    for (const f of items) {
      if (f.data.length > BATCH_BYTES) throw new InvalidArgumentError(`${f.path} is over 4 MiB — use write or upload`);
    }
    const results = await this.writeBatches(items);
    const missing = results.flatMap((r, i) => (r.code === "file_not_found" ? [i] : []));
    if (missing.length) {
      for (const parent of new Set(missing.map((i) => parentOf(items[i]!.path)).filter(Boolean))) {
        // Something in the way: the second try reports it per file.
        await this.mkdir(parent).catch((e) => {
          if (!(e instanceof FileExistsError || e instanceof NotADirectoryError)) throw e;
        });
      }
      const again = await this.writeBatches(missing.map((i) => items[i]!));
      missing.forEach((i, n) => { results[i] = again[n]!; });
    }
    return results;
  }

  private async writeBatches(files: { path: string; data: Uint8Array }[]): Promise<BatchResult[]> {
    const results: BatchResult[] = [];
    let ops: { op: "write"; path: string; data: string }[] = [];
    let size = 0;
    for (const { path, data } of files) {
      if (ops.length && (ops.length === BATCH_OPS || size + data.length > BATCH_BYTES)) {
        results.push(...(await this.batch(ops)));
        ops = [];
        size = 0;
      }
      ops.push({ op: "write", path, data: toBase64(data) });
      size += data.length;
    }
    if (ops.length) results.push(...(await this.batch(ops)));
    return results;
  }

  /**
   * Read many small files in few requests; one result per file, in order. A file
   * too large for a batch comes back with code `file_too_large`.
   */
  async readFiles(paths: string[]): Promise<BatchResult[]> {
    const results: BatchResult[] = [];
    let left = [...paths];
    while (left.length) {
      const page = await this.batch(left.slice(0, BATCH_OPS).map((path) => ({ op: "read" as const, path })));
      // A file that only lacked room is asked for again in the next batch. The
      // first of a batch had all the room there is, so this ends.
      const full = page.findIndex((r, i) => i > 0 && r.code === "file_too_large");
      const keep = full < 0 ? page.length : full;
      results.push(...page.slice(0, keep));
      left = left.slice(keep);
    }
    return results;
  }

  // --- directories (Node, Bun, Deno, with `tar` installed) ---

  private async remoteTar(script: string, timeout: number): Promise<void> {
    if (!this.run) throw new SistemoError("directories need a Sandbox");
    const r = await this.run(script, timeout);
    if (r.lost || r.exitCode !== 0) {
      throw new SistemoError(`tar in the sandbox failed (exit ${r.exitCode}): ${r.stderr.trim().slice(-500)}`);
    }
  }

  private async localTar(args: string[]): Promise<void> {
    const { execFile } = await nodeModule("node:child_process");
    await new Promise<void>((resolve, reject) =>
      execFile("tar", args, (err: Error | null, _out: string, stderr: string) =>
        err ? reject(new SistemoError(`tar failed: ${String(stderr || err.message).trim().slice(-500)}`)) : resolve()),
    );
  }

  private async withArchive<T>(fn: (local: string, remote: string) => Promise<T>): Promise<T> {
    const fs = await nodeModule("node:fs/promises");
    const os = await nodeModule("node:os");
    const { join } = await nodeModule("node:path");
    const dir: string = await fs.mkdtemp(join(os.tmpdir(), "sistemo-"));
    const remote = `/var/tmp/.sistemo-${newIdempotencyKey()}.tar.gz`;
    try {
      return await fn(join(dir, "a.tar.gz"), remote);
    } finally {
      await fs.rm(dir, { recursive: true, force: true });
      // Already gone, or the sandbox is; it is in /var/tmp either way.
      await this.remove(remote).catch(() => {});
    }
  }

  /**
   * Upload a directory's contents into `path` (created if missing). Existing files
   * are overwritten, others are left alone.
   */
  async uploadDir(localDir: string, path: string, opts: { timeout?: number } = {}): Promise<void> {
    await this.withArchive(async (local, remote) => {
      await this.localTar(["-czf", local, "-C", localDir, "."]);
      await this.upload(local, remote);
      const dest = shQuote(path);
      await this.remoteTar(`mkdir -p -- ${dest} && tar -xzf ${remote} --no-same-owner -C ${dest}`, opts.timeout ?? 3600);
    });
  }

  /**
   * Download a directory's contents into `localDir`; resolves to the archive's
   * SHA-256.
   *
   * ⚠ The archive comes from the sandbox. It is unpacked into a NEW directory, and
   * refused if it holds anything but files and directories, so a link in it cannot
   * redirect a write. One holding more than `maxBytes` (5 GiB) or 100,000 entries
   * is refused before anything is written. `localDir` must not exist yet.
   */
  async downloadDir(path: string, localDir: string, opts: { timeout?: number; maxBytes?: number } = {}): Promise<string> {
    const fs = await nodeModule("node:fs/promises");
    return this.withArchive(async (local, remote) => {
      await this.remoteTar(`tar -czf ${remote} -C ${shQuote(path)} .`, opts.timeout ?? 3600);
      const digest = await this.download(remote, local);
      const maxBytes = opts.maxBytes ?? DIR_BYTES;
      // Counted on the decompressed tar itself, not on sizes it claims.
      const { createGunzip } = await nodeModule("node:zlib");
      const { createReadStream } = await nodeModule("node:fs");
      const { pipeline } = await nodeModule("node:stream/promises");
      let unpacked = 0;
      try {
        await pipeline(createReadStream(local), createGunzip(), async (chunks: AsyncIterable<Uint8Array>) => {
          for await (const c of chunks) {
            unpacked += c.length;
            if (unpacked > maxBytes) throw new Error();
          }
        });
      } catch (e) {
        const why = unpacked > maxBytes ? `more than ${maxBytes} bytes` : (e as Error).message;
        throw new SistemoError(`refused to unpack the sandbox's archive: ${why}`);
      }
      const { execFile } = await nodeModule("node:child_process");
      const list = (flags: string): Promise<string> => new Promise((resolve, reject) =>
        execFile("tar", [flags, local], { maxBuffer: 256 << 20, env: { LC_ALL: "C", PATH: (globalThis as { process?: { env?: Record<string, string> } }).process?.env?.PATH } },
          (err: Error | null, out: string) => (err ? reject(new SistemoError(`the sandbox's archive is unreadable: ${err.message}`)) : resolve(out))),
      );
      const names = (await list("-tzf")).split(/\r?\n/).slice(0, -1);
      const lines = (await list("-tvzf")).split(/\r?\n/).slice(0, -1);
      if (names.length > DIR_ENTRIES) {
        throw new SistemoError(`refused to unpack the sandbox's archive: more than ${DIR_ENTRIES} entries`);
      }
      // Our own archives hold "./" names only. Checked here because `tar` differs per system.
      const out = names.find((n) => !/^\.(\/|$)/.test(n) || n.split(/[\\/]/).includes(".."));
      if (out !== undefined) throw new SistemoError(`refused to unpack the sandbox's archive: it names a path outside it (${out.slice(0, 200)})`);
      // The first column is the type: "-" a file, "d" a directory. A line that does not
      // end in the entry's own name ends in a link's target (bsdtar shows a hard link as a file).
      const odd = lines.length !== names.length ? "unreadable" : lines.find((l, i) => !/^[-d]/.test(l) || !l.endsWith(" " + names[i]));
      if (odd) throw new SistemoError(`refused to unpack the sandbox's archive: it holds a link or a special file (${odd.slice(0, 200)})`);
      await fs.mkdir(localDir, { recursive: false });
      try {
        await this.localTar(["-xzf", local, "--no-same-owner", "-C", localDir]);
      } catch (e) {
        await fs.rm(localDir, { recursive: true, force: true }); // created above, so all of it is ours
        throw e;
      }
      return digest;
    });
  }

  /** Describe a path. A symbolic link is described itself, not its target. */
  getInfo(path: string): Promise<FileInfo> {
    return this.client.request("GET", this.url("/stat", { path }));
  }

  /** Whether anything is at `path`. False only for a missing file: a missing sandbox still throws. */
  async exists(path: string): Promise<boolean> {
    try {
      await this.getInfo(path);
      return true;
    } catch (e) {
      if (e instanceof FileNotFoundError || e instanceof NotADirectoryError) return false;
      throw e;
    }
  }

  /** One page (up to 1000) of a directory, in name order. {@link iter} walks them all. */
  async list(
    path: string,
    opts: { depth?: number; limit?: number; cursor?: string } = {},
  ): Promise<{ entries: FileInfo[]; nextCursor: string | null }> {
    const out = await this.client.request<{ entries?: FileInfo[] | null; next_cursor?: string | null }>(
      "GET", this.url("", { path, depth: opts.depth, limit: opts.limit, cursor: opts.cursor }),
    );
    return { entries: out.entries ?? [], nextCursor: out.next_cursor || null };
  }

  /** Yield every entry of a directory, following every page. */
  async *iter(path: string, opts: { depth?: number } = {}): AsyncGenerator<FileInfo> {
    let cursor: string | undefined;
    for (;;) {
      const page = await this.list(path, { ...opts, cursor });
      yield* page.entries;
      if (!page.nextCursor || page.nextCursor === cursor) return;
      cursor = page.nextCursor;
    }
  }

  /**
   * Create a directory and its parents. False if it already exists. A file at that
   * path throws {@link FileExistsError}.
   */
  async makeDir(path: string, opts: { mode?: string } = {}): Promise<boolean> {
    const existed = await this.exists(path);
    await this.mkdir(path, opts.mode); // also when it exists: this is what tells a file from a directory
    return !existed;
  }

  private async mkdir(path: string, mode?: string): Promise<void> {
    await this.client.request("POST", this.url("/mkdir"), { path, parents: true, mode });
  }

  /**
   * Remove a file, or a directory with everything in it.
   *
   * ⚠ Never retried: if the answer was lost, a second try could remove a file
   * created at that path since.
   */
  async remove(path: string, opts: { recursive?: boolean } = {}): Promise<void> {
    await this.client.request("DELETE", this.url("", { path, recursive: opts.recursive }), undefined, { maxRetries: 0 });
  }

  /** Move a file or directory. Both paths must be on the same disk. */
  rename(from: string, to: string, opts: { overwrite?: boolean } = {}): Promise<FileInfo> {
    return this.client.request("POST", this.url("/rename"), { from, to, overwrite: opts.overwrite ?? false });
  }

  /** Change mode (octal text), owner or group. */
  chmod(path: string, change: { mode?: string; owner?: string; group?: string }): Promise<FileInfo> {
    return this.client.request("POST", this.url("/chmod"), { path, mode: change.mode, owner: change.owner, group: change.group });
  }

  // --- signed URLs ---

  private async signed(path: string, op: string, expiresIn: number | { expiresIn?: number; ifSha256?: string }): Promise<string> {
    const opts = typeof expiresIn === "object" ? expiresIn : { expiresIn };
    const { url } = await this.client.request<{ url?: string }>("POST", this.url("/url"), {
      path, op, expires_in: opts.expiresIn ?? 900, if_sha256: opts.ifSha256,
    });
    if (!url) throw new SistemoError("invalid response: no url");
    return url;
  }

  /**
   * A URL that downloads this one file with a plain GET and no API key. It works
   * once, for `expiresIn` seconds (at most 3600; also as `{ expiresIn }`), while the sandbox keeps running.
   * Whoever has it can use it, and a program that previews links may spend it. It
   * also ends when the API key that made it is revoked.
   *
   * With `ifSha256` the URL delivers exactly that content or fails, even if
   * something in the sandbox replaces the file first.
   */
  downloadUrl(path: string, expiresIn: number | { expiresIn?: number; ifSha256?: string } = 900): Promise<string> {
    return this.signed(path, "download", expiresIn);
  }

  /** Like {@link downloadUrl}, for one PUT of up to 32 MiB to `path`. */
  uploadUrl(path: string, expiresIn: number | { expiresIn?: number } = 900): Promise<string> {
    return this.signed(path, "upload", expiresIn);
  }
}

/**
 * The secrets bound to a machine — by NAME; values are never readable.
 * Changes apply to the machine's next command. Secrets are created and
 * rotated in the dashboard.
 */
/**
 * A preview link: `https://<port>-<id>.sistemo.run`.
 *
 * `url` and `token` are set only on the link {@link Sandbox.preview} returned —
 * the API shows a token once, and never in a list. Open `url` in a browser (a new
 * tab; the token is in the `#fragment`, which is never sent to a server).
 * Programs send `token` as the `X-Sistemo-Preview-Token` header to
 * `https://<host>/`.
 */
export interface Preview {
  id: string;
  port: number;
  host: string;
  public: boolean;
  /** `"active"`, `"expired"` or `"revoked"`. */
  state: string;
  expiresAt: string;
  createdAt: string;
  revokedAt: string | null;
  /** `"user"`, `"machine_stopped"`, `"abuse"` or `"account"`. */
  revokedReason: string | null;
  requests: number;
  bytes: number;
  /** Visitor addresses allowed, as networks. Empty: any address. */
  allowCidrs: string[];
  /** `"desktop_view"` or `"desktop_control"` for a desktop link, else null. */
  purpose: string | null;
  url?: string;
  token?: string;
  warning?: string;
}

export interface PreviewOptions {
  /** Seconds until the link stops working: 60–86400, default 3600. */
  expiresIn?: number;
  /** No token needed. Paid accounts only ({@link PublicPreviewRequiresPaymentError} otherwise). */
  public?: boolean;
  /**
   * Only visitors from these addresses get through: up to 20 CIDRs or single
   * addresses, IPv4 or IPv6 (`["203.0.113.0/24", "2001:db8::/48"]`). Anyone
   * else is refused (403) even with the token.
   */
  allowCidrs?: string[];
}

const PREVIEW_OPTION_KEYS = ["expiresIn", "public", "allowCidrs"];

export type PreviewPage = Preview[] & { nextCursor: string | null };

interface PreviewRecord {
  id: string;
  port: number;
  host: string;
  public: boolean;
  state: string;
  expires_at: string;
  created_at: string;
  revoked_at: string | null;
  revoked_reason: string | null;
  requests?: number;
  bytes?: number;
  allow_cidrs?: string[];
  purpose?: string | null;
  url?: string;
  token?: string;
  warning?: string;
}

function toPreview(r: PreviewRecord): Preview {
  const p: Preview = {
    id: r.id, port: r.port, host: r.host, public: !!r.public, state: r.state,
    expiresAt: r.expires_at, createdAt: r.created_at, revokedAt: r.revoked_at ?? null,
    revokedReason: r.revoked_reason ?? null, requests: r.requests ?? 0, bytes: r.bytes ?? 0,
    allowCidrs: [...(r.allow_cidrs ?? [])],
    purpose: r.purpose ?? null,
  };
  if (r.warning) p.warning = r.warning;
  // ⚠ Non-enumerable: console.log and JSON.stringify of a link must not print the
  // token or the URL that carries it — they end up in logs.
  if (r.url) Object.defineProperty(p, "url", { value: r.url, enumerable: false });
  if (r.token) Object.defineProperty(p, "token", { value: r.token, enumerable: false });
  return p;
}

function checkPort(port: unknown): number {
  if (typeof port !== "number" || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new InvalidArgumentError(`port must be an integer from 1 to 65535 (got ${JSON.stringify(port)})`);
  }
  return port;
}

/** The preview links of one sandbox. Every link is revoked when it stops. */
export class SandboxPreviews {
  /** @internal */
  constructor(private readonly client: Client, private readonly id: () => string) {}

  /** The machine's links, newest first — active, expired and revoked. Never a token. */
  async list(opts: { limit?: number; cursor?: string } = {}): Promise<PreviewPage> {
    const q: string[] = [];
    if (opts.limit !== undefined) q.push(`limit=${Math.trunc(opts.limit)}`);
    if (opts.cursor) q.push(`cursor=${encodeURIComponent(opts.cursor)}`);
    const rec = await this.client.request<{ previews?: PreviewRecord[]; next_cursor?: string | null }>(
      "GET", `/v1/machines/${seg(this.id())}/previews${q.length ? "?" + q.join("&") : ""}`,
    );
    const page = (rec?.previews ?? []).map(toPreview) as PreviewPage;
    page.nextCursor = rec?.next_cursor ?? null;
    return page;
  }

  /** Revoke one link (an id or a {@link Preview}). It stops working within seconds, open connections included. */
  async revoke(link: string | Preview): Promise<void> {
    const id = typeof link === "string" ? link : link.id;
    await this.client.request("DELETE", `/v1/machines/${seg(this.id())}/previews/${seg(id)}`);
  }

  /** Revoke every link of this sandbox. */
  async revokeAll(): Promise<void> {
    await this.client.request("DELETE", `/v1/machines/${seg(this.id())}/previews`);
  }
}

// ── Desktop ──────────────────────────────────────────────────────────────

/** One action of a desktop call, in the API's own shape (see the docs). */
export type DesktopAction =
  | { type: "click"; x?: number; y?: number; button?: "left" | "right" | "middle"; count?: number; modifiers?: string[] }
  | { type: "move"; x: number; y: number }
  | { type: "drag"; path: number[][]; modifiers?: string[] }
  | { type: "mouse_down" | "mouse_up"; button?: "left" | "right" | "middle" }
  | { type: "scroll"; dx?: number; dy?: number; x?: number; y?: number; modifiers?: string[] }
  | { type: "type"; text: string }
  | { type: "key"; keys: string; repeat?: number }
  | { type: "hold_key"; keys: string; duration_ms: number }
  | { type: "wait"; duration_ms: number };

export interface Screenshot {
  format: "png" | "jpeg";
  width: number;
  height: number;
  data: Uint8Array;
  /** The image as base64, for a model's image block. */
  base64: string;
}

export interface DesktopActionFailure {
  /** 0-based index of the action that failed. Nothing after it ran. */
  action: number;
  message: string;
}

/** The answer to one desktop call. `error` is null when every action ran. */
export interface DesktopResult {
  running: boolean;
  width: number;
  height: number;
  cursor: { x: number; y: number };
  executed: number;
  error: DesktopActionFailure | null;
  screenshot: Screenshot | null;
  /** Whether a person has the mouse and keyboard, until when at most. null: nobody can take control of this desktop. */
  control: { active: boolean; until: string | null } | null;
}

function toDesktopResult(d: Record<string, unknown>): DesktopResult {
  const cur = (d.cursor ?? {}) as Record<string, unknown>;
  const err = d.error as Record<string, unknown> | null | undefined;
  const shot = d.screenshot as Record<string, unknown> | null | undefined;
  const ctl = d.control as Record<string, unknown> | null | undefined;
  const b64 = shot ? String(shot.data ?? "") : "";
  return {
    running: Boolean(d.running),
    width: Number(d.width ?? 0),
    height: Number(d.height ?? 0),
    cursor: { x: Number(cur.x ?? 0), y: Number(cur.y ?? 0) },
    executed: Number(d.executed ?? 0),
    error: err ? { action: Number(err.action ?? 0), message: String(err.message ?? "") } : null,
    screenshot: shot
      ? {
          format: String(shot.format ?? "") as "png" | "jpeg",
          width: Number(shot.width ?? 0),
          height: Number(shot.height ?? 0),
          data: fromBase64(b64),
          base64: b64,
        }
      : null,
    control: ctl ? { active: Boolean(ctl.active), until: typeof ctl.until === "string" ? ctl.until : null } : null,
  };
}

// OpenAI and Anthropic key names → X key names the machine understands.
const KEY_NAMES: Record<string, string> = {
  enter: "Return", return: "Return", esc: "Escape", escape: "Escape",
  backspace: "BackSpace", tab: "Tab", space: "space", delete: "Delete", del: "Delete",
  up: "Up", down: "Down", left: "Left", right: "Right",
  arrowup: "Up", arrowdown: "Down", arrowleft: "Left", arrowright: "Right",
  home: "Home", end: "End", pageup: "Page_Up", pagedown: "Page_Down",
  ctrl: "ctrl", control: "ctrl", alt: "alt", option: "alt", shift: "shift",
  cmd: "super", command: "super", meta: "super", super: "super", win: "super",
};

function xKey(name: string): string {
  return Object.prototype.hasOwnProperty.call(KEY_NAMES, name.toLowerCase()) ? KEY_NAMES[name.toLowerCase()] : name;
}

/** "ctrl+Enter" / "CTRL+A" → "ctrl+Return" / "ctrl+a". */
function xKeys(combo: string): string {
  let out = combo.split("+").map(xKey);
  // A single letter keeps its case only on its own ("A" types A); in a combo a
  // modifier does the shifting.
  if (out.length > 1) out = out.map((p) => (p.length === 1 ? p.toLowerCase() : p));
  return out.join("+");
}

function xMods(text: unknown): string[] {
  return typeof text === "string" && text ? text.split("+").map(xKey) : [];
}

/** An Anthropic `tool_result` block. */
export interface AnthropicToolResult {
  type: "tool_result";
  tool_use_id: string;
  toolset_name?: "computer";
  is_error?: boolean;
  content: Array<
    | { type: "text"; text: string }
    | { type: "image"; source: { type: "base64"; media_type: "image/png"; data: string } }
  >;
}

/** An OpenAI `computer_call_output` item. */
export interface OpenAIComputerCallOutput {
  type: "computer_call_output";
  call_id: unknown;
  output: { type: "computer_screenshot"; image_url: string; detail: "original" };
}

interface PlannedBlock {
  id: string;
  name: string;
  toolset: boolean;
  kind: "" | "act" | "shot" | "error" | "sleep";
  actions: DesktopAction[];
  region: number[] | null;
  message?: string;
  seconds?: number;
}

const MAX_ACTIONS = 50; // per call (the API's limit)
const MAX_TEXT_BYTES = 10000; // per type action
const MAX_WAIT_MS = 10000; // per wait or hold_key

/** Split text into pieces of at most MAX_TEXT_BYTES UTF-8 bytes, never inside a character. */
function textChunks(text: string): string[] {
  const enc = new TextEncoder();
  const out: string[] = [];
  let cur = "";
  let size = 0;
  for (const ch of text) {
    const n = enc.encode(ch).length;
    if (size + n > MAX_TEXT_BYTES) {
      out.push(cur);
      cur = "";
      size = 0;
    }
    cur += ch;
    size += n;
  }
  if (cur) out.push(cur);
  return out;
}


const NOT_EXECUTED = "Not executed: an earlier computer action in this turn failed.";

/**
 * The desktop of one sandbox — `sb.desktop`. One call is one turn of an agent
 * doing computer use: a batch of mouse and keyboard actions, run in order, then
 * optionally one screenshot.
 *
 * ```ts
 * const sb = await Sandbox.create({ stack: "desktop" });
 * await sb.desktop.click(640, 400);
 * await sb.desktop.type("hello");
 * const r = await sb.desktop.act([{ type: "key", keys: "Return" }], { screenshot: "png" });
 * ```
 */
export class SandboxDesktop {
  /** @internal How `anthropic()` waits out a `wait` call; tests replace it. */
  static sleep: (ms: number) => Promise<void> = (ms) => sleep(ms);
  /** How long the first action waits for a desktop that is still starting (it is up ~1.5 s after the machine). */
  readyTimeoutMs = 30_000;
  private ready = false;

  /** @internal */
  constructor(
    private readonly client: Client,
    private readonly id: () => string,
    private readonly runScript: (script: string) => Promise<ExecResult>,
  ) {}

  /**
   * Run `actions` in order, then take one screenshot if `screenshot` is "png"
   * or "jpeg" (`region` = [x0, y0, x1, y1] for part of the screen).
   *
   * An action that fails does NOT throw: the result's `error` names it and
   * nothing after it ran. ⚠ Never retried automatically: a repeated click is a
   * second click. If the call fails without an answer, take a screenshot
   * before repeating it.
   */
  async act(
    actions: DesktopAction[],
    opts: { screenshot?: "png" | "jpeg"; region?: number[] } = {},
  ): Promise<DesktopResult> {
    if (!Array.isArray(actions)) {
      throw new InvalidArgumentError("actions must be an array of actions, not one action");
    }
    await this.waitReady();
    const body: Record<string, unknown> = { actions };
    if (opts.screenshot) body.screenshot = opts.screenshot;
    if (opts.region !== undefined) body.region = opts.region;
    const rec = await noDesktop(() =>
      this.client.request<Record<string, unknown>>(
        "POST", `/v1/machines/${seg(this.id())}/desktop/actions`, body, { maxRetries: 0 },
      ),
    );
    return toDesktopResult(rec);
  }

  /**
   * Before the first action: wait for the desktop to come up. A new desktop
   * machine is running a moment before its desktop is. Waits once; after the
   * desktop has been seen running, `DesktopNotRunningError` means someone
   * stopped it, and is thrown at once.
   */
  private async waitReady(): Promise<void> {
    if (this.ready) return;
    const deadline = Date.now() + this.readyTimeoutMs;
    for (;;) {
      try {
        if ((await this.status()).running) break;
      } catch (e) {
        if (e instanceof NoDesktopError) throw e; // nothing to wait for; open() would otherwise "succeed"
        break; // any other answer: the action reports it
      }
      if (Date.now() >= deadline) break;
      await sleep(250);
    }
    this.ready = true;
  }

  /**
   * Whether the desktop runs, its size and the pointer. `running` is false while
   * a new machine's desktop is still starting (a few seconds) and when the
   * desktop was stopped. The other calls wait for a starting desktop by themselves.
   */
  async status(): Promise<DesktopResult> {
    try {
      const rec = await noDesktop(() =>
        this.client.request<Record<string, unknown>>("GET", `/v1/machines/${seg(this.id())}/desktop`),
      );
      return toDesktopResult(rec);
    } catch (e) {
      if (!(e instanceof DesktopNotRunningError)) throw e;
      return { running: false, width: 0, height: 0, cursor: { x: 0, y: 0 }, executed: 0, error: null, screenshot: null, control: null };
    }
  }

  /**
   * A private link for a person to see the screen: open `link.url` in a browser.
   * View only: the machine ignores the mouse and keyboard of it.
   *
   * ⚠ Whoever has the link sees everything on the screen.
   */
  watch(expiresIn = 3600): Promise<Preview> {
    return this.link("view", expiresIn, 86400);
  }

  /**
   * Let a person use the mouse and keyboard, through the private link this
   * returns, for at most `expiresIn` seconds (an hour at most).
   *
   * Your own actions pause at once: they wait for the hand-back
   * (`rateLimitWaitMs`, 120 s by default), then throw `DesktopTakenOverError`.
   * Screenshots still work, and show what the person does. It ends with
   * `endControl()`, when the time is up, when nobody opens the link for 10
   * minutes, or 2 minutes after the person disconnects.
   */
  allowControl(expiresIn = 900): Promise<Preview> {
    return this.link("control", expiresIn, 3600);
  }

  /** Take the desktop back. The control links stop working. Succeeds when nobody has control. */
  async endControl(): Promise<void> {
    await noDesktop(() => this.client.request("DELETE", `/v1/machines/${seg(this.id())}/desktop/control`));
  }

  private async link(mode: "view" | "control", expiresIn: number, most: number): Promise<Preview> {
    if (!Number.isInteger(expiresIn) || expiresIn < 60 || expiresIn > most) {
      throw new InvalidArgumentError(`expiresIn must be 60 to ${most} seconds (got ${String(expiresIn)})`);
    }
    await this.waitReady();
    // ⚠ Not retried, as for sb.preview(): a second link would be one nobody holds
    // the token of.
    return toPreview(await noDesktop(() => this.client.request<PreviewRecord>(
      "POST", `/v1/machines/${seg(this.id())}/desktop/links`, { mode, expires_in: expiresIn }, { maxRetries: 0 },
    )));
  }

  private async one(action: DesktopAction): Promise<DesktopResult> {
    const r = await this.act([action]);
    if (r.error) throw new DesktopActionError(r);
    return r;
  }

  /** The screen (or `region` of it) as PNG or JPEG. */
  async screenshot(format: "png" | "jpeg" = "png", opts: { region?: number[] } = {}): Promise<Screenshot> {
    const r = await this.act([], { screenshot: format, region: opts.region });
    if (!r.screenshot) throw new DesktopActionError(r);
    return r.screenshot;
  }

  /** Click at (x, y), or where the pointer is. */
  async click(
    x?: number,
    y?: number,
    opts: { button?: "left" | "right" | "middle"; count?: number; modifiers?: string[] } = {},
  ): Promise<DesktopResult> {
    const a: DesktopAction = { type: "click", button: opts.button ?? "left", count: opts.count ?? 1 };
    if (x !== undefined || y !== undefined) Object.assign(a, { x, y });
    if (opts.modifiers?.length) a.modifiers = opts.modifiers;
    return this.one(a);
  }

  doubleClick(x?: number, y?: number): Promise<DesktopResult> {
    return this.click(x, y, { count: 2 });
  }

  rightClick(x?: number, y?: number): Promise<DesktopResult> {
    return this.click(x, y, { button: "right" });
  }

  move(x: number, y: number): Promise<DesktopResult> {
    return this.one({ type: "move", x, y });
  }

  /** Press at the first point, move through the rest, release. */
  drag(path: number[][]): Promise<DesktopResult> {
    return this.one({ type: "drag", path: path.map((p) => [...p]) });
  }

  /** Scroll by wheel clicks: `dy` > 0 is down. */
  scroll(dy = 3, dx = 0, at: { x?: number; y?: number } = {}): Promise<DesktopResult> {
    const a: DesktopAction = { type: "scroll" };
    if (dy) a.dy = dy;
    if (dx) a.dx = dx;
    if (at.x !== undefined || at.y !== undefined) Object.assign(a, { x: at.x, y: at.y });
    return this.one(a);
  }

  /** Type `text` exactly as written. */
  type(text: string): Promise<DesktopResult> {
    return this.one({ type: "type", text });
  }

  /** Press a key or a combination: "Return", "ctrl+l". */
  key(keys: string, repeat = 1): Promise<DesktopResult> {
    return this.one({ type: "key", keys: xKeys(keys), repeat });
  }

  wait(seconds: number): Promise<DesktopResult> {
    return this.one({ type: "wait", duration_ms: Math.max(1, Math.trunc(seconds * 1000)) });
  }

  /**
   * Open `url` in the desktop's browser, in a new tab.
   *
   * `newTab: false` loads it in the tab on screen instead: every tab keeps its
   * memory, so a long run on a small machine should reuse one. It starts the
   * browser if none is open.
   */
  async open(url: string, opts: { newTab?: boolean } = {}): Promise<void> {
    if (typeof url !== "string" || !url || url.includes("\n")) {
      throw new InvalidArgumentError("url must be a non-empty single-line string");
    }
    await this.waitReady();
    const bar = opts.newTab === false ? await this.addressBar() : null;
    if (bar) {
      // Delete drops what the address bar completed from its history; without it
      // "/a" opened "/a/long/path".
      const done = await this.act([
        { type: "click", x: bar[0], y: bar[1] }, { type: "key", keys: "ctrl+a" }, { type: "type", text: url },
        { type: "key", keys: "Delete" }, { type: "key", keys: "Return" },
      ]);
      if (done.error) throw new DesktopActionError(done);
      return;
    }
    const r = await this.runScript(openScript(url));
    if (r.exitCode !== 0) {
      const why = r.stderr.trim() || `exit code ${r.exitCode}`;
      throw new DesktopActionError({
        running: true, width: 0, height: 0, cursor: { x: 0, y: 0 }, executed: 0,
        error: { action: 0, message: why }, screenshot: null, control: null,
      }, `the browser did not start: ${why}`);
    }
  }

  private async addressBar(): Promise<[number, number] | null> {
    const r = await this.runScript(ADDRESS_BAR_SCRIPT);
    const parts = r.exitCode === 0 ? r.stdout.trim().split(/\s+/) : [];
    return parts.length === 2 ? [Number(parts[0]), Number(parts[1])] : null;
  }

  /**
   * Run Claude's computer-use calls from one turn; return their tool results,
   * one per computer block, in block order.
   *
   * `toolUses` are the turn's `tool_use` blocks of the `computer_toolset_20260801`
   * toolset (name = the member, e.g. `left_click`) or of the single `computer`
   * tool (`input.action`). Other tools' blocks are skipped — answer those
   * yourself. They run in order, in as few calls as screenshots allow; after a
   * failure every later block answers "Not executed", as the toolset requires.
   */
  async anthropic(toolUses: Iterable<unknown>): Promise<AnthropicToolResult[]> {
    const blocks = [...toolUses].map(planBlock).filter((b) => b.kind !== "");
    const answers = new Map<string, AnthropicToolResult>();
    let pending: PlannedBlock[] = [];
    let actions: DesktopAction[] = [];
    let failed = false;

    const flush = async (shot: PlannedBlock | null) => {
      if (!actions.length && !shot && pending.every((b) => b.name !== "cursor_position")) {
        for (const b of pending) answers.set(b.id, toolResult(b, { text: "OK" })); // e.g. an empty `type`
        pending = [];
        return;
      }
      const r = await this.act(actions, shot ? { screenshot: "png", region: shot.region ?? undefined } : {});
      let done = 0;
      for (const b of pending) {
        const n = b.actions.length;
        if (r.error && done + n > r.executed) {
          answers.set(b.id, toolResult(b, { error: r.error.message }));
          failed = true;
          break;
        }
        answers.set(b.id, toolResult(b, { text: b.name === "cursor_position" ? `X=${r.cursor.x}, Y=${r.cursor.y}` : "OK" }));
        done += n;
      }
      if (!failed && shot && !r.screenshot) { // it used to answer "OK", with no picture
        answers.set(shot.id, toolResult(shot, { error: r.error?.message ?? "no screenshot was returned" }));
        failed = true;
      } else if (!failed && shot) answers.set(shot.id, toolResult(shot, { image: r.screenshot }));
      pending = [];
      actions = [];
    };

    for (const b of blocks) {
      if (failed) break;
      if (b.kind === "error") {
        if (pending.length) await flush(null); // the blocks before it still run
        if (!failed) {
          answers.set(b.id, toolResult(b, { error: b.message ?? "unsupported" }));
          failed = true;
        }
      } else if (b.kind === "shot") {
        await flush(b);
      } else if (b.kind === "sleep") {
        // Waiting needs nothing from the screen: run what came before, then wait
        // here, so a long wait never counts against a call.
        if (pending.length) await flush(null);
        if (!failed) {
          await SandboxDesktop.sleep((b.seconds ?? 1) * 1000);
          answers.set(b.id, toolResult(b, { text: "OK" }));
        }
      } else {
        if (pending.length && actions.length + b.actions.length > MAX_ACTIONS) {
          await flush(null);
          if (failed) break;
        }
        pending.push(b);
        actions.push(...b.actions);
      }
    }
    if (pending.length && !failed) await flush(null);
    return blocks.map((b) => answers.get(b.id) ?? toolResult(b, { error: NOT_EXECUTED }));
  }

  /**
   * Run an OpenAI `computer_call` (its `actions` list) and return the
   * `computer_call_output` with the screenshot taken after them.
   *
   * ⚠ Pending safety checks are yours to handle before calling this.
   */
  async openai(computerCall: unknown): Promise<OpenAIComputerCallOutput> {
    const call = (computerCall ?? {}) as Record<string, unknown>;
    const acts = Array.isArray(call.actions) ? call.actions : call.action ? [call.action] : [];
    const batch = acts
      .map((a) => openaiAction((a ?? {}) as Record<string, unknown>))
      .filter((a): a is DesktopAction => a !== null);
    const r = await this.act(batch, { screenshot: "png" });
    if (r.error || !r.screenshot) throw new DesktopActionError(r);
    return {
      type: "computer_call_output",
      call_id: call.call_id,
      output: { type: "computer_screenshot", image_url: "data:image/png;base64," + r.screenshot.base64, detail: "original" },
    };
  }
}

/**
 * Brings a browser window to the front and prints the middle of its address bar
 * ("x y" on the screen); exit 1 when no window has one.
 *
 * ⚠ open() CLICKS the address bar; it does not press ctrl+l. Chromium offers a
 * shortcut to the page first, so text typed right after ctrl+l went into the page
 * until the page had declined it: the start of the URL was lost, and the rest was
 * sent to a search engine. Measured on a real machine against a page that keeps
 * its thread busy: ctrl+l 3 of 20 right, ctrl+l and a 0.3 s wait 4 of 20, a click
 * 20 of 20. A click on the browser's own controls never passes through the page.
 *
 * 62 is the address bar's centre below the window's top. Pop-ups (role "pop-up")
 * and full-screen windows have no such bar, and a click there would land in the
 * page: they are skipped, and open() then uses a new tab.
 */
const ADDRESS_BAR_SCRIPT = String.raw`for id in $(desktop-run xdotool search --onlyvisible --class chromium 2>/dev/null | tac); do
  p=$(desktop-run xprop -id "$id" WM_WINDOW_ROLE _NET_WM_STATE 2>/dev/null)
  case "$p" in
    *FULLSCREEN*) continue ;;
    *'"browser"'*) ;;
    *) continue ;;
  esac
  desktop-run xdotool windowactivate --sync "$id" || exit 1
  desktop-run xwininfo -id "$id" | awk '/Absolute upper-left X/{x=$NF} /Absolute upper-left Y/{y=$NF} /Width:/{w=$NF}
    END{if (w == "") exit 1; print x + int(w / 2), y + 62}'
  exit
done
exit 1
`;

/**
 * Starts the browser in the background and watches it for a second: a browser
 * that cannot start exits within that time, and its exit status and last output
 * are the answer. One still running has started; one that exits 0 handed the
 * URL to the browser already open. A finished child stays a zombie until waited
 * on, so "gone" is read from /proc, not `kill -0`.
 */
function openScript(url: string): string {
  return `log=$(mktemp)
setsid chromium-desktop ${shQuote(url)} >"$log" 2>&1 </dev/null &
pid=$!
i=0
while [ $i -lt 10 ]; do
  st=$(cut -d' ' -f3 /proc/$pid/stat 2>/dev/null)
  if [ -z "$st" ] || [ "$st" = Z ]; then
    wait $pid; rc=$?
    [ $rc -eq 0 ] || tail -c 1000 "$log" >&2
    rm -f "$log"; exit $rc
  fi
  sleep 0.1; i=$((i+1))
done
rm -f "$log"
`;
}

async function noDesktop<T>(f: () => Promise<T>): Promise<T> {
  try {
    return await f();
  } catch (e) {
    if (e instanceof APIError && e.status === 501) {
      throw new NoDesktopError(e.status, e.detail, e.code, e.body, { requestId: e.requestId });
    }
    throw e;
  }
}

function xy(c: unknown): { x?: number; y?: number } {
  return Array.isArray(c) && c.length >= 2 ? { x: Math.trunc(Number(c[0])), y: Math.trunc(Number(c[1])) } : {};
}

const SCROLL: Record<string, [number, number]> = { up: [0, -1], down: [0, 1], left: [-1, 0], right: [1, 0] };
const CLICKS: Record<string, ["left" | "right" | "middle", number]> = {
  left_click: ["left", 1], right_click: ["right", 1], middle_click: ["middle", 1],
  double_click: ["left", 2], triple_click: ["left", 3],
};

/** One Anthropic tool_use block → what to run, or kind "" to skip it. */
function planBlock(raw: unknown): PlannedBlock {
  const b = (raw ?? {}) as Record<string, unknown>;
  let name = typeof b.name === "string" ? b.name : "";
  const inp: Record<string, unknown> = { ...((b.input ?? {}) as Record<string, unknown>) };
  // Only computer calls: a toolset member carries toolset_name "computer"; the
  // single tool is named "computer". Text, thinking and your own tools' blocks
  // are skipped.
  const toolset = b.toolset_name === "computer";
  if ((b.type !== undefined && b.type !== "tool_use") || (!toolset && name !== "computer")) {
    return { id: "", name, toolset, kind: "", actions: [], region: null };
  }
  if (!toolset) {
    name = typeof inp.action === "string" ? inp.action : "";
    delete inp.action;
  }
  const out: PlannedBlock = { id: String(b.id ?? ""), name, toolset, kind: "act", actions: [], region: null };
  const mods = name.endsWith("click") || name === "scroll" || name === "left_click_drag" ? xMods(inp.text) : [];
  const m = mods.length ? { modifiers: mods } : {};
  const ms = (v: unknown) => Math.trunc(Number(v || 1) * 1000);
  if (name === "screenshot") {
    out.kind = "shot";
  } else if (name === "zoom") {
    out.kind = "shot";
    out.region = Array.isArray(inp.region) ? inp.region.map((v) => Math.trunc(Number(v))) : [];
  } else if (name in CLICKS) {
    const [button, count] = CLICKS[name];
    out.actions = [{ type: "click", button, count, ...xy(inp.coordinate), ...m }];
  } else if (name === "left_click_drag") {
    const p = (c: unknown) => (Array.isArray(c) ? c.map(Number) : []);
    out.actions = [{ type: "drag", path: [p(inp.start_coordinate), p(inp.coordinate)], ...m }];
  } else if (name === "mouse_move") {
    out.actions = [{ type: "move", ...xy(inp.coordinate) } as DesktopAction];
  } else if (name === "left_mouse_down" || name === "left_mouse_up") {
    out.actions = [{ type: name.endsWith("down") ? "mouse_down" : "mouse_up", button: "left" }];
  } else if (name === "scroll") {
    const [dx, dy] = SCROLL[String(inp.scroll_direction ?? "down")] ?? [0, 1];
    const n = Math.trunc(Number(inp.scroll_amount || 3));
    const a: DesktopAction = { type: "scroll", ...xy(inp.coordinate), ...m };
    if (dx) a.dx = dx * n;
    if (dy) a.dy = dy * n;
    out.actions = [a];
  } else if (name === "type") {
    out.actions = textChunks(String(inp.text ?? "")).map((text) => ({ type: "type", text }) as DesktopAction);
    if (out.actions.length > MAX_ACTIONS) {
      out.kind = "error";
      out.actions = [];
      out.message = `text over ${MAX_ACTIONS * MAX_TEXT_BYTES} bytes is too long to type at once`;
    }
  } else if (name === "key") {
    const a: DesktopAction = { type: "key", keys: xKeys(String(inp.text ?? "")) };
    if (inp.repeat) a.repeat = Math.trunc(Number(inp.repeat));
    out.actions = [a];
  } else if (name === "hold_key") {
    const d = Math.max(1, ms(inp.duration));
    if (d > MAX_WAIT_MS) {
      out.kind = "error";
      out.message = `hold_key is limited to ${MAX_WAIT_MS / 1000} seconds on this desktop`;
    } else {
      out.actions = [{ type: "hold_key", keys: xKeys(String(inp.text ?? "")), duration_ms: d }];
    }
  } else if (name === "wait") {
    out.kind = "sleep";
    out.seconds = Math.min(300, Math.max(0, Number(inp.duration ?? 1) || 0));
  } else if (name === "cursor_position") {
    out.actions = [];
  } else {
    out.kind = "error";
    out.message = `unsupported computer action ${JSON.stringify(name)}`;
  }
  return out;
}

function toolResult(
  b: PlannedBlock,
  r: { text?: string; image?: Screenshot | null; error?: string },
): AnthropicToolResult {
  const out: AnthropicToolResult = { type: "tool_result", tool_use_id: b.id, content: [] };
  if (b.toolset) out.toolset_name = "computer";
  if (r.error !== undefined) {
    out.is_error = true;
    out.content = [{ type: "text", text: r.error }];
  } else if (r.image) {
    out.content = [{ type: "image", source: { type: "base64", media_type: "image/png", data: r.image.base64 } }];
  } else {
    out.content = [{ type: "text", text: r.text || "OK" }];
  }
  return out;
}

function openaiAction(a: Record<string, unknown>): DesktopAction | null {
  const t = a.type;
  const keys = Array.isArray(a.keys) ? a.keys.map(String) : [];
  const mods = ["click", "double_click", "drag", "move", "scroll"].includes(String(t)) ? keys.map(xKey) : [];
  const m = mods.length ? { modifiers: mods } : {};
  const pos = a.x != null && a.y != null ? { x: Math.trunc(Number(a.x)), y: Math.trunc(Number(a.y)) } : {};
  const button = ({ wheel: "middle", left: "left", right: "right" } as const)[String(a.button ?? "left") as "left"] ?? "left";
  switch (t) {
    case "click":
      return { type: "click", button, ...pos, ...m };
    case "double_click":
      return { type: "click", count: 2, ...pos, ...m };
    case "move":
      return { type: "move", ...pos } as DesktopAction;
    case "drag": {
      const pts = (Array.isArray(a.path) ? a.path : []).map((p) =>
        Array.isArray(p)
          ? [Math.trunc(Number(p[0])), Math.trunc(Number(p[1]))]
          : [Math.trunc(Number((p as Record<string, unknown>).x)), Math.trunc(Number((p as Record<string, unknown>).y))],
      );
      return { type: "drag", path: pts, ...m };
    }
    case "scroll": {
      // OpenAI scrolls in pixels; the desktop scrolls in wheel clicks (~100 px).
      const clicks = (px: unknown) => {
        const v = Math.trunc(Number(px || 0));
        return v === 0 ? 0 : Math.max(1, Math.floor(Math.abs(v) / 100)) * Math.sign(v);
      };
      const s: DesktopAction = { type: "scroll", ...pos, ...m };
      if (clicks(a.scroll_y)) s.dy = clicks(a.scroll_y);
      if (clicks(a.scroll_x)) s.dx = clicks(a.scroll_x);
      return s.dx !== undefined || s.dy !== undefined ? s : null;
    }
    case "keypress":
      return keys.length ? { type: "key", keys: xKeys(keys.join("+")) } : null;
    case "type":
      return { type: "type", text: String(a.text ?? "") };
    case "wait":
      return { type: "wait", duration_ms: 1000 };
    default:
      return null; // screenshot: taken after the batch anyway
  }
}

export class SandboxSecrets {
  /** @internal */
  _names: string[] = [];
  /** The bound names, as last read from the API (a copy — changing it changes nothing). */
  get names(): string[] {
    return [...this._names];
  }
  /** @internal */
  constructor(private readonly set: (bind: string[], unbind: string[]) => Promise<void>) {}

  /** Bind secrets by name; resolves to the names now bound. */
  async bind(...names: string[]): Promise<string[]> {
    await this.set(names, []);
    return this.names;
  }

  /** Unbind secrets by name; resolves to the names now bound. */
  async unbind(...names: string[]): Promise<string[]> {
    await this.set([], names);
    return this.names;
  }
}

// The API refuses an Idempotency-Key over 255 printable ASCII characters. A longer
// one never reaches it: proxies answer an HTML 400 from 8 KiB and a CDN 520 from
// ~16 KiB — a 5xx this client would RETRY although it can never succeed.
const MAX_IDEMPOTENCY_KEY_LEN = 255;

function checkIdempotencyKey(key: string | undefined): void {
  if (key === undefined) return;
  if (key.length === 0 || key.length > MAX_IDEMPOTENCY_KEY_LEN || !/^[!-~]+$/.test(key)) {
    throw new InvalidArgumentError(
      `idempotencyKey must be 1-${MAX_IDEMPOTENCY_KEY_LEN} printable ASCII characters with no spaces (got ${key.length}) — a UUID is ideal`,
    );
  }
}

/** Refuse locally what the API would refuse, before anything is sent. */
function checkNetworkArgs(network: string | undefined, allow: unknown): void {
  if (network !== undefined && network !== "open" && network !== "locked") {
    throw new InvalidArgumentError(`network must be "open" or "locked" (got ${JSON.stringify(network)})`);
  }
  if (typeof allow === "string") {
    // A bare string would be spread into single characters.
    throw new TypeError('allow must be an array of host names, e.g. ["pypi.org"]');
  }
  if (Array.isArray(allow) && allow.length > 0 && network !== "locked") {
    throw new InvalidArgumentError('allow only applies when network is "locked"');
  }
}

/** An isolated microVM you can run code in. Create with {@link Sandbox.create}. */
export class Sandbox {
  readonly id: string;
  state: string;
  /**
   * The root volume this sandbox was created from, or the one a later read
   * reported. Empty when neither is known.
   *
   * ⚠ An API from before 2026-12-19 does not send `root_volume_id`. The value kept
   * here is the option passed to {@link create}, until a response names one.
   */
  rootVolumeId: string;
  /** Outbound policy: `"open"` or `"locked"`. */
  network = "open";
  /** A locked machine's allow-list. */
  allow: string[] = [];
  /** Deleted when the free plan's daily time ends. Always false on a paid account. */
  ephemeral = false;
  /** Secrets bound to this machine (names). */
  readonly secrets: SandboxSecrets;
  /** Read and write files in this sandbox while it runs. */
  readonly files: SandboxFiles;
  /** The preview links of this sandbox. */
  readonly previews: SandboxPreviews;
  /** The desktop of a `desktop` sandbox: actions, screenshots, computer-use adapters. */
  readonly desktop: SandboxDesktop;
  private readonly client: Client;

  private constructor(client: Client, id: string, state: string, rootVolumeId = "") {
    this.client = client;
    this.id = id;
    this.state = state;
    this.rootVolumeId = rootVolumeId;
    this.files = new SandboxFiles(client, () => this.id, (script, timeout) => this.run(script, timeout));
    this.previews = new SandboxPreviews(client, () => this.id);
    this.desktop = new SandboxDesktop(client, () => this.id, (script) => this.run(script));
    this.secrets = new SandboxSecrets(async (bind, unbind) => {
      this.applyMachine(
        await this.client.request<MachineRecord>("POST", `/v1/machines/${seg(this.id)}/secrets`, { bind, unbind }),
      );
    });
  }

  /** Provision a new microVM (resolves once it has booted). */
  static async create(opts: SandboxOptions = {}): Promise<Sandbox> {
    const client = opts.client ?? new Client(opts);
    const body: Record<string, unknown> = {
      name: opts.name ?? "",
      vcpus: opts.vcpus ?? 1,
      rootfs_size_gb: opts.rootfsSizeGb ?? 10,
      stack: opts.stack ?? "base",
      metadata: opts.metadata ?? {},
    };
    // The desktop's measured floor is 2 GB; every other image keeps 1 GB. Only the
    // API knows which image a snapshot or a kept disk holds, so it picks there.
    // Until 0.5.2 this sent 1 GB, and a desktop's clone ran short of memory.
    if (opts.memoryMb !== undefined) body.memory_mb = opts.memoryMb;
    else if (!opts.snapshotId && !opts.rootVolumeId) body.memory_mb = opts.stack === "desktop" ? 2048 : 1024;
    if (opts.rootVolumeId) body.root_volume_id = opts.rootVolumeId;
    if (opts.snapshotId) body.snapshot_id = opts.snapshotId;
    checkNetworkArgs(opts.network, opts.allow);
    // ⚠ Sent only when given: a create without them is exactly what 0.1.x
    // sent, so the open default stays the server's default.
    if (opts.network !== undefined) body.network = opts.network;
    if (opts.allow !== undefined) body.allow = [...opts.allow];
    if (opts.secrets && opts.secrets.length) body.secrets = [...opts.secrets];
    if (typeof opts.volumes === "string") {
      // A bare string would be spread into single characters.
      throw new TypeError("volumes must be an array of volume ids, e.g. [vol.id]");
    }
    if (opts.volumes && opts.volumes.length) body.volumes = [...opts.volumes];
    if (opts.ephemeral !== undefined) {
      if (typeof opts.ephemeral !== "boolean") throw new TypeError("ephemeral must be true or false");
      body.ephemeral = opts.ephemeral;
    }
    const key = opts.idempotencyKey ?? newIdempotencyKey();
    const machine = await client.request<MachineRecord>(
      "POST",
      "/v1/machines",
      body,
      { idempotencyKey: key },
    );
    if (!machine?.id) {
      throw new APIError(
        502,
        "create machine response missing id — refusing to continue",
        "invalid_create_response",
      );
    }
    if (machine.state === "error") {
      // ⚠ A create that failed half way keeps its idempotency key, so the retry is
      // answered 201 with that same failed machine. It never runs anything.
      const body = machine as Record<string, unknown>;
      throw new APIError(
        502,
        `machine ${machine.id} could not be created and is in the error state. Nothing runs on it: create a new one, and quote this id if you contact support`,
        String(body.error_code || "create_failed"),
        body,
      );
    }
    // An API from before 2026-12-19 does not send root_volume_id: keep the option's.
    const rootVolumeId = opts.rootVolumeId || machine.root_volume_id || "";
    const sb = new Sandbox(client, machine.id, machine.state ?? "", rootVolumeId);
    sb.applyMachine(machine);
    return sb;
  }

  /**
   * Re-attach to an existing machine — after a crash, or from a stored id.
   *
   * One `GET /v1/machines/{id}`. Does **not** provision a new microVM and
   * does **not** wait for `running`. A machine that is still starting is
   * returned as-is; call {@link wait} before {@link run}. A missing machine
   * is {@link NotFoundError}.
   */
  static async connect(id: string, opts: SandboxOptions = {}): Promise<Sandbox> {
    if (!id) {
      throw new InvalidArgumentError("machine id is required");
    }
    const client = opts.client ?? new Client(opts);
    const machine = await client.request<MachineRecord>("GET", `/v1/machines/${seg(id)}`);
    if (!machine?.id) {
      throw new APIError(
        502,
        "machine response missing id — refusing to continue",
        "invalid_machine_response",
      );
    }
    const sb = new Sandbox(
      client,
      machine.id,
      machine.state ?? "",
      machine.root_volume_id ? String(machine.root_volume_id) : "",
    );
    sb.applyMachine(machine);
    return sb;
  }

  /**
   * Run a shell command/script inside the sandbox and return its output.
   *
   * This is start + wait on a guest job (`POST /execs`). Default timeout 120s,
   * ceiling 24 hours. A proxy never holds the connection for the whole command.
   * HTTP 5xx and dropped connections on start are not retried; a 429 is waited
   * out, since it was refused before anything ran. A dropped
   * start is recovered by GET of the minted id (404 is retried for a few
   * seconds — the API can 404 while still accepting the POST). If the machine
   * stops while waiting, this returns `lost: true` rather than throwing 409.
   */
  /**
   * A private, expiring HTTPS link to `port` inside this running sandbox.
   *
   * Your app may listen on `localhost` or `0.0.0.0`. Open `link.url` in a browser
   * (a new tab, not an iframe); programs send `link.token` as the
   * `X-Sistemo-Preview-Token` header to `https://${link.host}/`. The token is
   * shown once. The link is revoked when the sandbox stops.
   *
   * ⚠ Your app sees every visitor as `127.0.0.1`: turn off anything that trusts
   * localhost (a debug console, an admin page without a login) before sharing.
   */
  async preview(port: number, opts: PreviewOptions = {}): Promise<Preview> {
    checkPort(port);
    // ⚠ Unknown keys are refused, not ignored (0.4.1): `{ expires_in: 60 }` from
    // plain JS used to make a one-hour link, and a misspelt `allowCidrs` an open
    // one — a typo must not widen a link's exposure. TypeScript callers already
    // get this from the type.
    const unknown = Object.keys(opts ?? {}).filter((k) => !PREVIEW_OPTION_KEYS.includes(k));
    if (unknown.length > 0) {
      throw new InvalidArgumentError(
        `unknown preview option ${unknown.map((k) => JSON.stringify(k)).join(", ")} — use ${PREVIEW_OPTION_KEYS.join(", ")}`);
    }
    const expiresIn = opts.expiresIn ?? 3600;
    if (typeof expiresIn !== "number" || !Number.isInteger(expiresIn) || expiresIn < 60 || expiresIn > 86400) {
      throw new InvalidArgumentError(`expiresIn must be 60 to 86400 seconds (got ${JSON.stringify(opts.expiresIn)})`);
    }
    const body: Record<string, unknown> = { port, expires_in: expiresIn, public: !!opts.public };
    if (opts.allowCidrs !== undefined) {
      // ⚠ A bare string would be "iterable" in spirit only: refuse it, never split it.
      if (!Array.isArray(opts.allowCidrs) || !opts.allowCidrs.every((c) => typeof c === "string" && c.trim() !== "")) {
        throw new InvalidArgumentError(`allowCidrs must be an array of CIDRs or addresses (got ${JSON.stringify(opts.allowCidrs)})`);
      }
      if (opts.allowCidrs.length > 20) {
        throw new InvalidArgumentError(`allowCidrs may hold at most 20 entries (got ${opts.allowCidrs.length})`);
      }
      // Sent only when given: the body without it is exactly the 0.4.0 one.
      if (opts.allowCidrs.length > 0) body.allow_cidrs = [...opts.allowCidrs];
    }
    // ⚠ Never retried: a create is not idempotent, and a retried one would make
    // a second link whose token nobody ever saw.
    const rec = await this.client.request<PreviewRecord>(
      "POST", `/v1/machines/${seg(this.id)}/previews`, body, { maxRetries: 0 },
    );
    return toPreview(rec);
  }

  async run(
    script: string,
    timeoutSec: number | (RunOptions & OutputCallbacks) = 120,
    opts: { env?: Record<string, string>; cwd?: string } & OutputCallbacks = {},
  ): Promise<ExecResult> {
    [timeoutSec, opts] = runArgs(timeoutSec, opts);
    const { onStdout, onStderr, ...start } = opts;
    const execId = newIdempotencyKey();
    let job: Job;
    try {
      job = await this.startWith(script, timeoutSec, { execId, ...start }, true);
    } catch (e) {
      if (e instanceof ExecStartUnconfirmed) {
        try {
          job = await this.job(execId);
        } catch {
          throw e;
        }
      } else {
        throw e;
      }
    }
    const followed = await job.follow({ stdout: onStdout, stderr: onStderr });
    await job.wait();
    const dec = new TextDecoder("utf-8");
    // ⚠ -1 is a placeholder for "unknown", not a real status. `lost` is what
    // carries that fact; exitCode alone cannot, because -1 is also a status a
    // real command can exit with. Read output BEFORE snapshotting `lost`:
    // output() may still mark the job lost, and capturing first made JS report
    // ok with empty stdout while Python reported lost.
    const stdout = followed.stdout ?? dec.decode(await job.output("stdout"));
    const stderr = followed.stderr ?? dec.decode(await job.output("stderr"));
    const exitCode = job.exitCode ?? -1;
    const lost = job.lost;
    return {
      exitCode,
      stdout,
      stderr,
      truncated: job.truncated,
      requestId: job.requestId,
      lost,
      oomKilled: job.oomKilled,
      ok: exitCode === 0 && !lost,
    };
  }

  /**
   * Start a command and return a handle without waiting.
   *
   * {@link run} is start + wait — use this to stream, cancel, or reconnect.
   * Same guest job, same timeout ceiling (24 hours).
   *
   * ⚠ You mint `execId` (a UUID is generated if you omit it). If the start
   * response is lost, poll that id rather than starting again. Re-sending the
   * same id throws {@link APIError} 409 `exec_id_in_use` — nothing runs; use
   * {@link job} to look the first one up. `too_many_execs` is
   * {@link TooManyExecsError}: wait for a command to finish.
   *
   * ⚠ On {@link ExecStartUnconfirmed} the command **may be running**. The error
   * carries `execId`; poll it with {@link job} rather than starting over. A
   * dropped connection on POST is recovered the same way: GET that id (404
   * retried briefly), never re-POST.
   */
  async start(
    script: string,
    timeoutSec: number | (RunOptions & { execId?: string }) = 120,
    opts: { execId?: string; env?: Record<string, string>; cwd?: string } = {},
  ): Promise<Job> {
    [timeoutSec, opts] = runArgs(timeoutSec, opts);
    if (opts.execId === "") {
      // "" used to be sent as-is here and to mean "mint one" in Python. Neither is a
      // choice anyone makes on purpose: refuse it, before anything is sent.
      throw new InvalidArgumentError("execId must not be empty — omit it to have one generated");
    }
    return this.startWith(script, timeoutSec, opts, opts.execId === undefined);
  }

  /** @internal start(), knowing whether this SDK minted the id. */
  private async startWith(
    script: string,
    timeoutSec: number,
    opts: { execId?: string; env?: Record<string, string>; cwd?: string },
    minted: boolean,
  ): Promise<Job> {
    const execId = opts.execId ?? newIdempotencyKey();
    const body: Record<string, unknown> = { exec_id: execId, script, timeout_sec: timeoutSec };
    if (opts.env && Object.keys(opts.env).length) body.env = opts.env;
    if (opts.cwd) body.cwd = opts.cwd;
    try {
      const rec = await this.client.request<JobRecord>(
        "POST",
        `/v1/machines/${seg(this.id)}/execs`,
        body,
        { maxRetries: 0 },
      );
      return new Job(this.client, this.id, rec);
    } catch (e) {
      // Every definite answer stands — a 409 included. ⚠ exec_id_in_use is NOT
      // "already started, here it is": the POST is sent once, never retried, so a
      // 409 for this id means the CALLER reused it, and handing back that old job
      // silently dropped the new command (0.2.4). A lost start is the branch below.
      // ⚠ An id this SDK minted (a fresh UUID nobody else holds) is different: a
      // 409 for it can only be this very start, already accepted on a path that
      // delivered the request twice. That job is ours — look it up.
      if (minted && e instanceof APIError && e.status === 409 && e.code === "exec_id_in_use") {
        return this.jobAfterUnconfirmedStart(execId, e);
      }
      // ⚠ A 5xx whose body is not the API's JSON error came from something
      // between us and the API — a proxy or the edge (502, 504, 520-524). It is
      // not an answer about the command: the guest may have started it before
      // the reply was lost. Treat it like a dropped connection. A coded 5xx
      // (no_host_available, …) is the API's own definite answer and still
      // throws; 501 means the guest cannot run async commands at all.
      if (e instanceof APIError && fromTheEdge(e)) {
        if (minted) return this.jobAfterUnconfirmedStart(execId, e);
        throw new ExecStartUnconfirmed(
          e.status,
          "no answer from the API while starting; the command may be running",
          undefined,
          { exec_id: execId },
          { requestId: e.requestId },
        );
      }
      // ⚠ An argument refusal means nothing was sent — never "may be running".
      if (e instanceof SistemoError && !(e instanceof APIError) && !(e instanceof InvalidArgumentError)) {
        // ⚠ Only for an id THIS SDK minted. A caller-chosen id may already name an
        // older job (a reused id): looking it up returned that job as if it were
        // this start, and a command that may never have run was reported done.
        if (!minted) {
          throw new ExecStartUnconfirmed(
            503,
            "connection dropped while starting; the command may be running",
            undefined,
            { exec_id: execId },
            { requestId: this.client.lastRequestId },
          );
        }
        return this.jobAfterUnconfirmedStart(execId, e);
      }
      throw e;
    }
  }

  /**
   * GET the minted id after a POST whose outcome we cannot trust.
   *
   * Found → that job. 404 is retried for a few seconds (the API can 404 while
   * still accepting the POST). After that, 404 → the original error (nothing
   * started). Any other GET failure → {@link ExecStartUnconfirmed} so the
   * caller has the handle. Never re-POST — even with the same id — because
   * the body may already be in flight.
   */
  private async jobAfterUnconfirmedStart(execId: string, original: unknown): Promise<Job> {
    const postRid =
      (original instanceof APIError ? original.requestId : undefined) ?? this.client.lastRequestId;
    const deadline = monotonicMs() + startLookup.ms;
    for (;;) {
      try {
        const rec = await this.client.request<JobRecord>(
          "GET",
          `/v1/machines/${seg(this.id)}/execs/${seg(execId)}`,
        );
        return new Job(this.client, this.id, rec);
      } catch (inner) {
        if (inner instanceof NotFoundError) {
          const remaining = deadline - monotonicMs();
          if (remaining <= 0) throw original;
          await sleep(Math.min(startLookup.intervalMs, remaining));
          continue;
        }
        throw new ExecStartUnconfirmed(
          503,
          "connection dropped while starting; the command may be running",
          undefined,
          { exec_id: execId },
          postRid ? { requestId: postRid } : undefined,
        );
      }
    }
  }

  /** Re-attach to a job by id — after a crash, or after an unconfirmed start. */
  async job(execId: string): Promise<Job> {
    const rec = await this.client.request<JobRecord>(
      "GET",
      `/v1/machines/${seg(this.id)}/execs/${seg(execId)}`,
    );
    return new Job(this.client, this.id, rec);
  }

  /**
   * List this sandbox's async jobs, newest first.
   *
   * A list with `nextCursor` (`null` on the last page), so `jobs[0]` and
   * `for (const j of jobs)` keep working. The guest keeps at most 64, so the
   * default page holds them all. Walk every page with {@link iterJobs}.
   */
  async jobs(limit = 100, opts?: { cursor?: string }): Promise<JobPage> {
    const out = await this.client.request<{ execs?: JobRecord[] | null; next_cursor?: string | null }>(
      "GET",
      withQuery(`/v1/machines/${seg(this.id)}/execs`, { cursor: opts?.cursor, limit }),
    );
    const jobs = (out.execs ?? []).map((r) => new Job(this.client, this.id, r)) as JobPage;
    jobs.nextCursor = out.next_cursor ?? null;
    return jobs;
  }

  /** Yield every job on this sandbox, following `nextCursor`. */
  async *iterJobs(opts?: { limit?: number }): AsyncGenerator<Job> {
    let cursor: string | undefined;
    for (;;) {
      const page = await this.jobs(opts?.limit ?? 100, { cursor });
      for (const job of page) yield job;
      const nxt = page.nextCursor;
      if (!nxt || nxt === cursor) return;
      cursor = nxt;
    }
  }

  /**
   * Destroy the sandbox (and its disk unless `preserveStorage`).
   *
   * Keeps trying until the machine is deleted — through rate limits (honouring
   * `Retry-After`), dropped connections and a machine still mid-transition — for
   * up to `timeoutMs` (default {@link CLOSE_TIMEOUT_MS}, 120 s), whatever the
   * client's `maxRetries`. A machine that is already gone counts as closed. It
   * throws only when it truly could not delete in time, or the API refused for a
   * reason waiting cannot fix (e.g. the machine has snapshots).
   *
   * ⚠ Not the client's ordinary 2 retries: tearing down many machines in parallel
   * needs more, and a machine that is not deleted keeps running and is billed.
   */
  async close(preserveStorage = false, opts: { timeoutMs?: number } = {}): Promise<void> {
    const q = preserveStorage ? "?preserve_storage=true" : "";
    const path = `/v1/machines/${seg(this.id)}${q}`;
    const deadline = monotonicMs() + Math.max(0, opts.timeoutMs ?? CLOSE_TIMEOUT_MS);
    for (let attempt = 0; ; attempt++) {
      let apiErr: APIError | undefined;
      try {
        // ⚠ rateLimitWaitMs 0: this loop waits out 429s itself, against close()'s
        // own deadline. Waiting inside request() too would ignore it.
        await this.client.request("DELETE", path, undefined, { maxRetries: 0, rateLimitWaitMs: 0 });
        return;
      } catch (e) {
        if (e instanceof NotFoundError) return; // already deleted
        if (e instanceof APIError) {
          if (!closeShouldWait(e)) throw e;
          apiErr = e;
        } else if (!(e instanceof SistemoError)) {
          throw e;
        }
        const delay = this.client.retryDelayFor(attempt, apiErr);
        if (monotonicMs() + delay > deadline) throw e;
        await sleep(delay);
      }
    }
  }

  /**
   * `await using` calls {@link close}. A failure there never masks the error
   * from the block — but it is reported, never swallowed: a bare catch used to
   * leave a billed machine with no trace in the program.
   */
  async [Symbol.asyncDispose](): Promise<void> {
    try {
      await this.close();
    } catch (e) {
      const msg = `sistemo: could not delete machine ${this.id} (${(e as Error)?.message ?? e}); it is still running and billed — call close() again or delete it in the dashboard`;
      const proc = (globalThis as { process?: { emitWarning?: (m: string) => void } }).process;
      if (typeof proc?.emitWarning === "function") proc.emitWarning(msg);
      else console.warn(msg);
    }
  }

  private applyMachine(rec: MachineRecord): void {
    // ⚠ Omitting root_volume_id must not clear the one we already hold.
    if (rec?.state) this.state = String(rec.state);
    if (rec?.root_volume_id) this.rootVolumeId = String(rec.root_volume_id);
    if (rec?.network) this.network = String(rec.network);
    if (Array.isArray(rec?.allow)) this.allow = rec.allow.map(String);
    if (Array.isArray(rec?.secrets)) this.secrets._names = rec.secrets.map(String);
    if (typeof rec?.ephemeral === "boolean") this.ephemeral = rec.ephemeral;
  }

  /**
   * Replace this machine's outbound policy (`POST /v1/machines/{id}/network`).
   * `allow` is the WHOLE new list — `setNetwork("locked")` with no list leaves
   * no outbound access at all. A running machine changes in place; a stopped
   * one gets it at its next start.
   *
   * A full replace, so it is retried on a dropped connection or a 5xx/429. If
   * it still fails, `sb.network` / `sb.allow` keep the OLD policy even though
   * the host may already have the new one (503 "secrets could not be
   * delivered", 409 "changed state"): send the same call again — it converges.
   */
  async setNetwork(network: "open" | "locked", allow: string[] = []): Promise<this> {
    checkNetworkArgs(network, allow);
    // ⚠ An Idempotency-Key only so the client may retry: the server ignores it
    // on this route, and re-sending a whole-list replace is harmless.
    this.applyMachine(
      await this.client.request<MachineRecord>(
        "POST",
        `/v1/machines/${seg(this.id)}/network`,
        { network, allow: [...allow] },
        { idempotencyKey: newIdempotencyKey() },
      ),
    );
    return this;
  }

  /**
   * Keep this machine when the free plan's daily time ends (`PATCH /v1/machines/{id}`).
   * It is then stopped instead of deleted, and {@link boot} starts it the next day. The free
   * plan keeps one machine: `QuotaExceededError` when another is kept already.
   *
   * ⚠ It does not stop {@link close}, or the end of an `await using` block, from deleting
   * the machine.
   */
  async keep(): Promise<this> {
    // Safe to send twice, so it is retried like a create.
    this.applyMachine(
      await this.client.request<MachineRecord>(
        "PATCH",
        `/v1/machines/${seg(this.id)}`,
        { ephemeral: false },
        { idempotencyKey: newIdempotencyKey() },
      ),
    );
    return this;
  }

  /**
   * Hosts this locked machine reached or was refused, newest first
   * (`GET /v1/machines/{id}/egress/activity`). `complete` is false when rows
   * may be missing — always so for an open or stopped machine.
   */
  async egress(opts: { action?: "allowed" | "blocked"; limit?: number } = {}): Promise<EgressLog> {
    const q = new URLSearchParams();
    if (opts.action) q.set("action", opts.action);
    if (opts.limit !== undefined) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return this.client.request<EgressLog>(
      "GET",
      `/v1/machines/${seg(this.id)}/egress/activity${qs ? `?${qs}` : ""}`,
    );
  }

  /** Re-read this machine (`GET /v1/machines/{id}`). */
  async refresh(): Promise<this> {
    this.applyMachine(
      await this.client.request<{ state?: string; root_volume_id?: string }>(
        "GET",
        `/v1/machines/${seg(this.id)}`,
      ),
    );
    return this;
  }

  /**
   * Power this machine off (`POST /v1/machines/{id}/stop`).
   *
   * Attaching or detaching a volume requires the machine to be stopped.
   */
  async stop(): Promise<this> {
    this.applyMachine(
      await this.client.request<{ state?: string }>("POST", `/v1/machines/${seg(this.id)}/stop`),
    );
    this.desktop["ready"] = false; // a new boot draws a new desktop: wait for it again
    return this;
  }

  /**
   * Power this machine on (`POST /v1/machines/{id}/start`).
   *
   * ⚠ This is not {@link start}. `start(script)` starts a command inside the
   * guest. `boot()` starts the machine itself, after {@link stop}.
   */
  async boot(): Promise<this> {
    this.applyMachine(
      await this.client.request<{ state?: string }>("POST", `/v1/machines/${seg(this.id)}/start`),
    );
    this.desktop["ready"] = false; // a new boot draws a new desktop: wait for it again
    return this;
  }

  /**
   * Poll `GET /v1/machines/{id}` until `state` is `running`.
   *
   * `timeoutMs` is required. {@link connect} does not wait, so a machine that
   * is still `pending`, `provisioning`, or `starting` makes the next
   * {@link run} throw {@link MachineNotRunningError} unless you wait here
   * first. Create already returns a running machine; this does not change that.
   *
   * A machine that is `stopped`, `stopping`, `error`, `destroyed`, or
   * `destroying` fails immediately. Waiting will not start it. Call
   * {@link boot} to power a stopped machine on.
   *
   * Rejects with {@link MachineTimeout} when the deadline passes first.
   */
  async wait(timeoutMs: number, opts: { pollIntervalMs?: number } = {}): Promise<this> {
    if (typeof timeoutMs !== "number" || !Number.isFinite(timeoutMs)) {
      throw new SistemoError("wait() requires a deadline in milliseconds");
    }
    const poll = opts.pollIntervalMs ?? 1000;
    const deadline = monotonicMs() + Math.max(0, timeoutMs);
    for (;;) {
      // Refresh before sleeping. A machine that is already running must not
      // pay a poll interval, and a stopped one must not sit until the deadline.
      await this.refresh();
      if (this.state === "running") return this;
      if (WAIT_FAIL.has(this.state)) {
        throw new SistemoError(
          `machine ${this.id} is ${this.state} — waiting will not start it`,
        );
      }
      const remaining = deadline - monotonicMs();
      if (remaining <= 0) {
        throw new MachineTimeout(`machine ${this.id} is still ${this.state} after ${timeoutMs}ms`);
      }
      await sleep(Math.min(poll, remaining));
    }
  }

  /**
   * Snapshot this machine's root volume (`POST /v1/machines/{id}/snapshots`).
   *
   * The answer can come while the snapshot is still `creating`. With
   * `{ wait: true }` this resolves once it is `ready` to restore or to create a
   * machine from. It rejects with {@link SistemoError} when the snapshot failed,
   * or is not ready after `timeoutMs` (60 000); the message names the snapshot,
   * which still exists.
   */
  async createSnapshot(name: string, opts: { wait?: boolean; timeoutMs?: number } = {}): Promise<Snapshot> {
    let snap = await this.client.request<Snapshot>("POST", `/v1/machines/${seg(this.id)}/snapshots`, { name });
    const timeoutMs = opts.timeoutMs ?? 60_000;
    const deadline = monotonicMs() + timeoutMs;
    while (opts.wait && snap.state !== "ready") {
      if (snap.state !== "creating") throw new SistemoError(`snapshot ${snap.id} is ${snap.state}, not ready`);
      const remaining = deadline - monotonicMs();
      if (remaining <= 0) throw new SistemoError(`snapshot ${snap.id} is still being created after ${timeoutMs}ms`);
      await sleep(Math.min(250, remaining));
      snap = await this.client.getSnapshot(snap.id);
    }
    return snap;
  }

  /** List this machine's snapshots. Same paging contract as {@link Client.listSnapshots}. */
  async listSnapshots(opts?: { cursor?: string; limit?: number }): Promise<{
    snapshots: Snapshot[];
    nextCursor: string | null;
  }> {
    const out = await this.client.request<{ snapshots?: Snapshot[] | null; next_cursor?: string | null }>(
      "GET",
      withQuery(`/v1/machines/${seg(this.id)}/snapshots`, opts),
    );
    return { snapshots: out.snapshots ?? [], nextCursor: out.next_cursor ?? null };
  }

  /** Roll back to a snapshot (`POST /v1/snapshots/{id}/restore`). */
  restoreSnapshot(snapshotId: string): Promise<Snapshot> {
    return this.client.restoreSnapshot(snapshotId);
  }

  /** Delete a snapshot (`DELETE /v1/snapshots/{id}`). */
  deleteSnapshot(snapshotId: string): Promise<{ status: string }> {
    return this.client.deleteSnapshot(snapshotId);
  }
}

// ── Async exec ────────────────────────────────────────────────────────

/** States that mean nothing further will happen. */
const TERMINAL = new Set(["succeeded", "failed", "cancelled", "expired", "lost"]);
/** Terminal states where we already know what the command did. An output
 * 404 after one of these is empty bytes, not a rewrite to `lost`. */
const KNOWN_OUTCOME = new Set(["succeeded", "failed", "cancelled", "expired"]);

/** One page of a job's output. */
interface OutputPage {
  next_offset?: number;
  /** Base64. */
  data?: string;
  eof?: boolean;
}

interface JobRecord {
  exec_id?: string;
  machine_id?: string;
  state?: string;
  exit_code?: number | null;
  stdout_bytes?: number;
  stderr_bytes?: number;
  truncated?: boolean;
  oom_killed?: boolean;
  started_at?: string | null;
  finished_at?: string | null;
}

/**
 * `wait()`/`stream()` gave up waiting.
 *
 * ⚠ The job is **still running** — this is your client's patience running out,
 * not the command's. The handle stays valid; poll it again later.
 */
export class JobTimeout extends SistemoError {}

// Every error reports its own class in `e.name` (and so in logs and stack
// traces): a RateLimitError used to say "APIError", because only the base class
// set a name. Set on each prototype from a literal string, never from
// `new.target.name`, so a bundler that minifies class names cannot change it.
for (const [name, cls] of Object.entries({
  SistemoError, InvalidArgumentError, APIError, AuthError, QuotaExceededError,
  InsufficientBalanceError, NotFoundError, RateLimitError, GoneError,
  AsyncExecUnsupportedError, ExecStartUnconfirmed, TooManyExecsError,
  ProcessLimitError, DiskFullError, OutOfMemoryError, MachineNotRunningError,
  PublicPreviewRequiresPaymentError, PublicPreviewUnavailableError, PreviewLimitError,
  DesktopNotRunningError, NoDesktopError, DesktopTakenOverError, DesktopActionError, DailyLimitError,
  MachineTimeout, JobTimeout,
  FileNotFoundError, FileExistsError, IsADirectoryError, NotADirectoryError, FileTooLargeError,
  PreconditionFailedError, FileIntegrityError, FileEncodingError, FileChangedError, TransferError, TransferCancelled,
})) {
  Object.defineProperty(cls.prototype, "name", { value: name, writable: true, configurable: true });
}

/**
 * A handle on a command running inside a sandbox.
 *
 * The handle outlives the process that created it, so a crashed client can
 * reconnect with `sb.job(execId)` or list what is running with `sb.jobs()`.
 */
export class Job {
  id = "";
  machineId = "";
  state = "";
  requestId?: string;
  /**
   * ⚠ `null` until known, and null FOREVER when `state` is `"lost"`. Never
   * coerce this to 0 — a zero here reads as "the command succeeded".
   */
  exitCode: number | null = null;
  stdoutBytes = 0;
  stderrBytes = 0;
  truncated = false;
  /** The machine ran out of memory and the kernel killed this command (usually exit 137). */
  oomKilled = false;
  startedAt: string | null = null;
  finishedAt: string | null = null;

  constructor(
    private readonly client: Client,
    private readonly sandboxId: string,
    rec: JobRecord,
  ) {
    this.requestId = client.lastRequestId;
    this.apply(rec);
  }

  private apply(rec: JobRecord): this {
    this.id = rec.exec_id ?? "";
    this.machineId = rec.machine_id ?? "";
    this.state = rec.state ?? "";
    this.exitCode = rec.exit_code ?? null;
    this.stdoutBytes = rec.stdout_bytes ?? 0;
    this.stderrBytes = rec.stderr_bytes ?? 0;
    this.truncated = rec.truncated ?? false;
    this.oomKilled = rec.oom_killed ?? false;
    this.startedAt = rec.started_at ?? null;
    this.finishedAt = rec.finished_at ?? null;
    return this;
  }

  /** Whether the job reached a terminal state. */
  get done(): boolean {
    return TERMINAL.has(this.state);
  }

  /**
   * `true` only for a command that finished and exited 0.
   *
   * ⚠ A `lost` job is never ok, because we cannot say that it worked — and a
   * property that guessed would be worse than no property.
   */
  get ok(): boolean {
    return this.state === "succeeded" && this.exitCode === 0;
  }

  /**
   * The machine could not account for this job.
   *
   * ⚠ Not the same as failed. `failed` means it ran and returned non-zero;
   * `lost` means we can say neither that it ran nor that it did not.
   */
  get lost(): boolean {
    return this.state === "lost";
  }

  private markLost(): this {
    this.state = "lost";
    this.exitCode = null;
    return this;
  }

  /** Re-read the job's state from the API. */
  async refresh(): Promise<this> {
    try {
      return this.apply(
        await this.client.request<JobRecord>(
          "GET",
          `/v1/machines/${seg(this.sandboxId)}/execs/${seg(this.id)}`,
        ),
      );
    } catch (e) {
      if (jobUnaccountable(e)) return this.markLost();
      throw e;
    }
  }

  /**
   * Resolve once the job reaches a terminal state.
   *
   * The waiting happens **client-side**: each poll is a fast request, so no
   * proxy between you and the API is ever holding a long connection.
   *
   * Rejects with {@link JobTimeout} if `timeoutMs` elapses first — ⚠ which does
   * not stop the job. Call {@link cancel} if that is what you meant.
   */
  async wait(opts: { timeoutMs?: number; pollIntervalMs?: number } = {}): Promise<this> {
    const poll = opts.pollIntervalMs ?? 1000;
    const deadline = opts.timeoutMs === undefined ? undefined : monotonicMs() + opts.timeoutMs;
    // Recheck after 100 ms, then 200, 400 … up to `poll` (the steady rate for a
    // long job). A fixed 1 s interval made a 20 ms command cost about a second.
    let delay = Math.min(FIRST_RECHECK_MS, poll);
    for (;;) {
      if (this.done) return this;
      if (deadline !== undefined && monotonicMs() >= deadline) {
        throw new JobTimeout(
          `job ${this.id} is still ${this.state} after ${opts.timeoutMs}ms ` +
            `(it is still running; poll it again or cancel it)`,
        );
      }
      // Refresh BEFORE sleeping. POST /execs returns running immediately, so a
      // hello-world `sb.run("echo hi")` would otherwise wait a full poll
      // interval for a command that finished in milliseconds.
      await this.refresh();
      if (this.done) return this;
      if (deadline === undefined) {
        await sleep(delay);
      } else {
        const remaining = deadline - monotonicMs();
        if (remaining <= 0) {
          throw new JobTimeout(
            `job ${this.id} is still ${this.state} after ${opts.timeoutMs}ms ` +
              `(it is still running; poll it again or cancel it)`,
          );
        }
        await sleep(Math.min(delay, remaining));
      }
      delay = Math.min(delay * 2, poll);
    }
  }

  /**
   * Stop the job: SIGTERM, a short grace period, then SIGKILL.
   *
   * Cancelling a job that already finished is a no-op, so a retried cancel is
   * safe.
   */
  async cancel(): Promise<this> {
    try {
      return this.apply(
        await this.client.request<JobRecord>(
          "DELETE",
          `/v1/machines/${seg(this.sandboxId)}/execs/${seg(this.id)}`,
        ),
      );
    } catch (e) {
      if (jobUnaccountable(e)) return this.markLost();
      throw e;
    }
  }

  /** One page of output, or null when the machine no longer has the job. */
  private async page(which: string, offset: number, limit = OUTPUT_PAGE): Promise<OutputPage | null> {
    try {
      return await this.client.request<OutputPage>(
        "GET",
        `/v1/machines/${seg(this.sandboxId)}/execs/${seg(this.id)}/output` +
          `?stream=${which}&offset=${offset}&limit=${limit}`,
      );
    } catch (e) {
      if (!jobUnaccountable(e)) throw e;
      if (!KNOWN_OUTCOME.has(this.state)) this.markLost();
      return null;
    }
  }

  /**
   * @internal Give each stream's output to its callback as it appears, until both
   * end. Resolves to the whole text of the streams that had one. Both are read in
   * turn, so a quiet one never holds back the other.
   */
  async follow(
    callbacks: { stdout?: (text: string) => unknown; stderr?: (text: string) => unknown },
  ): Promise<{ stdout?: string; stderr?: string }> {
    const text: { stdout?: string; stderr?: string } = {};
    const open = (["stdout", "stderr"] as const).flatMap((name) => {
      const call = callbacks[name];
      if (!call) return [];
      text[name] = "";
      return [{ name, call, offset: 0, decoder: new TextDecoder("utf-8"), ended: false }];
    });
    let delay = FIRST_RECHECK_MS;
    while (open.some((s) => !s.ended)) {
      let quiet = true;
      for (const s of open) {
        if (s.ended) continue;
        const page = await this.page(s.name, s.offset);
        const data = page?.data ? base64ToBytes(page.data) : new Uint8Array(0);
        // ⚠ An empty page ends a stream only with eof (see streamBytes).
        s.ended = !page || (data.length === 0 && page.eof === true);
        s.offset = page?.next_offset ?? s.offset;
        const piece = s.decoder.decode(data, { stream: !s.ended });
        if (!piece) continue;
        quiet = false;
        text[s.name] += piece;
        try {
          await s.call(piece);
        } catch (e) {
          // Nobody has a handle on this command: do not leave it running.
          await this.cancel().catch(() => {}); // the callback's own error is the one to see
          throw e;
        }
      }
      delay = quiet ? Math.min(delay * 2, 500) : FIRST_RECHECK_MS;
      if (quiet && open.some((s) => !s.ended)) await sleep(delay);
    }
    return text;
  }

  /**
   * Yield raw output bytes as they are produced, until the job ends.
   *
   * ⚠ Chunks split on BYTE boundaries and one can end mid-character. Use
   * {@link stream} unless you actually want bytes.
   */
  async *streamBytes(
    opts: { stream?: "stdout" | "stderr"; pollIntervalMs?: number; timeoutMs?: number; limit?: number } = {},
  ): AsyncGenerator<Uint8Array> {
    const which = opts.stream ?? "stdout";
    const poll = opts.pollIntervalMs ?? 500;
    const limit = opts.limit ?? OUTPUT_PAGE;
    const deadline = opts.timeoutMs === undefined ? undefined : monotonicMs() + opts.timeoutMs;
    let offset = 0;
    for (;;) {
      const page = await this.page(which, offset, limit);
      if (!page) return;
      offset = page.next_offset ?? offset;
      const data = page.data ? base64ToBytes(page.data) : new Uint8Array(0);
      if (data.length > 0) {
        yield data;
        // ⚠ Loop straight back without sleeping. A producer faster than the
        // poll interval would otherwise be read at one page per interval,
        // turning a 30-second build log into minutes of trickle for no reason.
        continue;
      }
      // ⚠ Stop on eof, NEVER on an empty page. An empty page from a running job
      // means "nothing new yet"; treating it as the end truncates the output of
      // every job that pauses to think.
      if (page.eof) return;
      if (deadline !== undefined && monotonicMs() >= deadline) {
        throw new JobTimeout(`job ${this.id} produced no further output within ${opts.timeoutMs}ms`);
      }
      await sleep(poll);
    }
  }

  /**
   * Yield output as text as it is produced.
   *
   * ⚠ Decoding is INCREMENTAL (`TextDecoder` with `stream: true`). A page can
   * end in the middle of a multi-byte character, and decoding each page on its
   * own would corrupt every character that straddles a boundary — which, with
   * large pages, is rare enough to survive testing and common enough to
   * corrupt real logs.
   */
  async *stream(
    opts: { stream?: "stdout" | "stderr"; pollIntervalMs?: number; timeoutMs?: number } = {},
  ): AsyncGenerator<string> {
    const decoder = new TextDecoder("utf-8");
    for await (const chunk of this.streamBytes(opts)) {
      const text = decoder.decode(chunk, { stream: true });
      if (text) yield text;
    }
    // Flush whatever partial sequence is left, so a truncated final character
    // surfaces as U+FFFD rather than silently disappearing.
    const tail = decoder.decode();
    if (tail) yield tail;
  }

  /** Read everything written to a stream so far, without waiting. */
  async output(which: "stdout" | "stderr" = "stdout"): Promise<Uint8Array> {
    const parts: Uint8Array[] = [];
    let offset = 0;
    for (;;) {
      const page = await this.page(which, offset);
      if (!page) break;
      const data = page.data ? base64ToBytes(page.data) : new Uint8Array(0);
      if (data.length > 0) parts.push(data);
      const next = page.next_offset ?? offset;
      if (data.length === 0 || next <= offset) break;
      offset = next;
    }
    const total = parts.reduce((n, p) => n + p.length, 0);
    const out = new Uint8Array(total);
    let at = 0;
    for (const p of parts) {
      out.set(p, at);
      at += p.length;
    }
    return out;
  }

  /** {@link output} decoded as text. */
  async logs(which: "stdout" | "stderr" = "stdout"): Promise<string> {
    return new TextDecoder("utf-8").decode(await this.output(which));
  }
}

/**
 * Decode base64 without assuming a runtime.
 *
 * ⚠ `atob` produces a string of char codes, not bytes — mapping through
 * charCodeAt is what keeps binary output intact. Buffer is preferred where it
 * exists because it skips that round trip entirely.
 */
function base64ToBytes(b64: string): Uint8Array {
  const g = globalThis as { Buffer?: { from(s: string, enc: string): Uint8Array }; atob?: (s: string) => string };
  if (typeof g.Buffer !== "undefined") return new Uint8Array(g.Buffer.from(b64, "base64"));
  if (typeof g.atob === "function") {
    const bin = g.atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }
  throw new SistemoError("no base64 decoder available in this runtime");
}
