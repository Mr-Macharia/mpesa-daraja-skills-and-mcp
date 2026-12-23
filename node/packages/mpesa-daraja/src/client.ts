/**
 * Daraja client with token caching, a 401 refresh-and-retry, local validation,
 * idempotency per key and payout guardrails. Ported from mpesa_mcp/server.py.
 */

import { randomUUID } from "node:crypto";
import type { BlockList } from "node:net";

import { callbackSource, callbackSourceAllowed, CallbackSourceError, parseCallbackIps } from "./callbackips.ts";
import { explainCode } from "./codes.ts";
import {
  type Approver, BudgetExceededError, budgets, type Guardrails, GuardrailError, guardMoney, guardPayout, periodStarts,
} from "./guardrails.ts";
import {
  basicAuthHeader, c2bVerdict, correlationIds, maskPhone, normalizePhone, type Parsed, parseCallback, parseVerifyAbove, pullRows, reconcile, stkPassword, stkVerdict, whole,
  timestamp, wrapUntrusted, validateAmount,
} from "./helpers.ts";
import { parseScenarios, SANDBOX_PASSKEY, simulatorFetch, World } from "./simulator.ts";
import { type ApprovalFilter, MemoryStore, OPEN_STATUSES, type RequestFilter, type RequestRecord, type Status, type Store } from "./store.ts";
import { type Api, validate } from "./validation.ts";

/** What callers see: SENDING (stored only) reads as UNKNOWN. */
export type Reported = Exclude<Status, "SENDING">;

/** Mark an error raised before the payment request reached Daraja, so its key can be retried. */
function notSent<E>(exc: E): E {
  if (exc && typeof exc === "object") (exc as { notSent?: boolean }).notSent = true;
  return exc;
}

/** No full answer from fetch: could not connect, reply cut off, or AbortSignal.timeout. Any other TypeError is a bug. */
const isNetworkError = (exc: unknown) => (exc as Error)?.name === "TimeoutError" ||
  (exc instanceof TypeError && /^(fetch failed|terminated)$/.test(exc.message));

/** fetch's cause codes for a connection that never opened: no request bytes left. */
const NEVER_CONNECTED = ["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN"];

export const BASE_URLS = {
  sandbox: "https://sandbox.safaricom.co.ke",
  production: "https://api.safaricom.co.ke",
  simulator: "https://simulator.invalid", // in-process: never leaves the process
} as const;

export type Env = keyof typeof BASE_URLS;

// Missing simulator settings default to its own shortcode, passkey and initiator, as in mpesa_mcp/client.py.
// The callback base is a placeholder: simulated callbacks go straight to handleCallback.
const SIMULATOR_DEFAULTS: Partial<DarajaOptions> = { consumerKey: "simulator", consumerSecret: "simulator",
  shortcode: "174379", passkey: SANDBOX_PASSKEY, initiatorName: "testapi", securityCredential: "simulator",
  callbackBaseUrl: "https://simulator.invalid/hooks" };

// Refresh a minute before expiry so in-flight requests never carry a dead token.
const TOKEN_SAFETY_MARGIN_MS = 60_000;
// The PIN prompt lives ~60s; queries start after 20s because Daraja answers "still processing" before that.
const STK_WAIT_DEFAULT_S = 90;
const STK_WAIT_MAX_S = 300;
// Transaction Status `TransactionStatus` values that settle the original request.
const STATUS_SETTLED: Record<string, Status> = { Completed: "SUCCESS", Failed: "FAILED", Declined: "FAILED",
  Cancelled: "FAILED", Expired: "FAILED" };
// Querying the original receipt of a reversal: only "Reversed" proves the reversal went through.
const REVERSAL_BY_RECEIPT_SETTLED: Record<string, Status> = { Reversed: "SUCCESS" };

/** wait: true waits up to timeoutS (10-300, default 90) for the Result callback instead of returning ACCEPTED. */
export interface WaitArgs { wait?: boolean; timeoutS?: number }

export interface DarajaOptions extends Partial<Guardrails> {
  consumerKey: string;
  consumerSecret: string;
  shortcode?: string;
  passkey?: string;
  initiatorName?: string;
  /** The initiator password encrypted with Safaricom's certificate; see securityCredential(). */
  securityCredential?: string;
  /** Public HTTPS base for callbacks, e.g. https://example.com/hooks. */
  callbackBaseUrl?: string;
  /** Only accept callbacks from these IPs or CIDR ranges (DARAJA_CALLBACK_IPS); ignored in the simulator. */
  callbackIps?: string;
  /**
   * Whole KES (DARAJA_VERIFY_ABOVE): a successful STK callback at or above it stays ACCEPTED until STK Query
   * confirms it and its amount matches the amount sent; a mismatch becomes UNKNOWN with a `verification` block.
   * A successful C2B callback at or above it stays ACCEPTED until getResult's Transaction Status query (answer fed
   * to handleCallback) shows it Completed with the same receipt and amount; anything else becomes UNKNOWN.
   */
  verifyAbove?: number | string;
  store?: Store;
  fetch?: typeof fetch;
  timeoutMs?: number;
  /** env "simulator" only: share a World, preload parsed scenario-file JSON, or change the callback delay (default 2000). */
  simulator?: { world?: World; scenarios?: unknown; callbackDelayMs?: number };
  /** STK wait pacing in milliseconds; defaults suit real Daraja. */
  timing?: { pollMs?: number; queryAfterMs?: number; queryEveryMs?: number; fallbackAfterMs?: number; maxWaitMs?: number };
}

/** Daraja answered with an HTTP error: the request was rejected, not processed. */
/** The `verification` block stored on an STK result checked under verifyAbove. */
interface Verification { status: "pending" | "confirmed" | "mismatch"; reason: string | null; threshold: number;
  stored_amount: unknown; callback_amount: unknown }

function verification(verdict: ReturnType<typeof stkVerdict>, threshold: number, storedAmount: unknown, callbackAmount: unknown) {
  const status: Verification["status"] = verdict.status === "SUCCESS" ? "confirmed" : verdict.status === "ACCEPTED" ? "pending" : "mismatch";
  return { status, reason: verdict.reason, threshold, stored_amount: storedAmount ?? null, callback_amount: callbackAmount ?? null };
}

/** A bug, not an expected Daraja, network or configuration failure: rethrown, as Python lets anything outside
 * EXPECTED_ERRORS through. fetch reports network failures as TypeError("fetch failed"). */
function programmerError(err: unknown): boolean {
  if (!(err instanceof Error)) return true;
  if (err instanceof TypeError) return !/fetch failed/i.test(err.message);
  return err instanceof ReferenceError || err instanceof RangeError || err instanceof SyntaxError;
}

/** Extra correlation ID for C2B rows held under verifyAbove. Status Results are indexed under the receipt too
 * (Result.TransactionID), never under this, so it only ever holds C2B rows and verdicts. Same as Python. */
const c2bAlias = (receipt: unknown) => `c2b:${String(receipt)}`;

/** The `verification` block stored on a C2B result checked under verifyAbove. */
function c2bVerification(verdict: ReturnType<typeof c2bVerdict>, threshold: number, parsed: Parsed,
  queryIds: string[] = [], answer: { receipt?: unknown; amount?: unknown } = {}) {
  const status = verdict.status === "SUCCESS" ? "confirmed" : verdict.status === "ACCEPTED" ? "pending" : "mismatch";
  return { status, reason: verdict.reason, threshold, callback_amount: whole(parsed.amount) ?? null,
    receipt: parsed.transaction_id ?? null, query_ids: queryIds, query_receipt: answer.receipt ?? null,
    query_amount: whole(answer.amount) ?? null };
}

/** True when a stored result is an STK success still waiting for its STK Query check. */
function pendingVerification(found: { status: Status; parsed: Parsed }): boolean {
  return found.status === "ACCEPTED" && (found.parsed.verification as Verification | undefined)?.status === "pending";
}

const MAX_PULL_PAGES = 1000;

export class DarajaError extends Error {
  override name = "DarajaError";
  readonly status: number;
  readonly body: unknown;
  constructor(status: number, body: unknown) {
    const b = (body && typeof body === "object" ? body : {}) as Record<string, any>;
    const code = b.errorCode as string | undefined;
    const msg = b.errorMessage ?? (typeof body === "string" ? body : "");
    super(`Daraja HTTP ${status}: ${[code, msg, code ? explainCode(code) : ""].filter(Boolean).join(" ")}`.trim());
    this.status = status;
    this.body = body;
  }
}

/** One result shape for every money-moving or asynchronous call. */
export interface Outcome {
  status: Reported;
  /** Plain-language next step. ACCEPTED is never "paid". */
  message: string;
  idempotency_key?: string;
  duplicate: boolean;
  ids: Record<string, string>;
  receipt?: string;
  result_code?: string;
  explanation?: string;
  raw?: Record<string, any>;
  /** true when env is "simulator": no real money moved. */
  simulated?: true;
}

export type TransactionType = "CustomerPayBillOnline" | "CustomerBuyGoodsOnline";

export interface StkPushArgs {
  phone: string;
  amount: number;
  accountReference: string;
  description?: string;
  transactionType?: TransactionType;
  /** The Till for Buy Goods; defaults to the shortcode. */
  partyB?: string;
  callbackUrl?: string;
  /** e.g. the order ID: repeating it never sends a second prompt. */
  idempotencyKey?: string;
}

export interface B2cArgs extends WaitArgs {
  phone: string;
  amount: number;
  remarks: string;
  idempotencyKey: string;
  command?: "BusinessPayment" | "SalaryPayment" | "PromotionPayment" | "BusinessPayToPochi";
  occasion?: string;
  partyA?: string;
  resultUrl?: string;
  timeoutUrl?: string;
  /** The original M-Pesa receipt when this is a refund. */
  refundOf?: string;
}

export interface B2bArgs extends WaitArgs {
  receiverShortcode: string;
  amount: number;
  accountReference: string;
  command?: "BusinessPayBill" | "BusinessBuyGoods" | "BusinessPayToBulk" | "PayTaxToKRA";
  /** Required except for PayTaxToKRA, where the PRN (accountReference) is the key. */
  idempotencyKey?: string;
  remarks?: string;
  requesterPhone?: string;
  partyA?: string;
  resultUrl?: string;
  timeoutUrl?: string;
}

const ID_FIELDS: Record<string, string> = {
  MerchantRequestID: "merchant_request_id",
  CheckoutRequestID: "checkout_request_id",
  ConversationID: "conversation_id",
  OriginatorConversationID: "originator_conversation_id",
  OriginatorCoversationID: "originator_conversation_id", // Daraja's C2B spelling
};

const VALIDATE_AS: Record<string, Api> = {
  "/mpesa/stkpush/v1/processrequest": "stk",
  "/mpesa/stkpushquery/v1/query": "stk_query",
  "/mpesa/c2b/v2/registerurl": "c2b_register",
  "/mpesa/c2b/v2/simulate": "c2b_simulate",
  "/mpesa/b2c/v3/paymentrequest": "b2c",
  "/mpesa/b2pochi/v1/paymentrequest": "b2pochi",
  "/mpesa/b2b/v1/paymentrequest": "b2b",
  "/mpesa/b2b/v1/remittax": "tax",
  "/mpesa/transactionstatus/v1/query": "status",
  "/mpesa/accountbalance/v1/query": "balance",
  "/mpesa/reversal/v1/request": "reversal",
};

function idsFrom(resp: unknown): Record<string, string> {
  if (!resp || typeof resp !== "object") return {};
  const r = resp as Record<string, any>;
  const ids: Record<string, string> = {};
  for (const [key, name] of Object.entries(ID_FIELDS)) if (r[key]) ids[name] = String(r[key]);
  return ids;
}

function ackStatus(resp: unknown): Reported {
  if (!resp || typeof resp !== "object") return "FAILED";
  const r = resp as Record<string, any>;
  return String(r.ResponseCode ?? "") === "0" || String(r.code ?? "") === "0" ? "ACCEPTED" : "FAILED";
}

function message(status: Reported, kind: string, ref: string): string {
  switch (status) {
    case "ACCEPTED":
      return `Accepted for processing only - NOT yet completed. Check getResult('${ref}'); if no callback arrives, ` +
        `use ${kind === "stk" ? "stkQuery" : "transactionStatus"}.`;
    case "SUCCESS":
      return "Completed successfully.";
    case "UNKNOWN":
      return `Outcome unknown (timeout). Do not resend: check getResult('${ref}') or transactionStatus first.`;
    default:
      return "Failed. Safe to retry with the same idempotency key once the cause is fixed.";
  }
}

function outcome(key: string | undefined, kind: string, status: Reported, ids: Record<string, string>, raw: unknown,
  duplicate = false, parsed?: Parsed): Outcome {
  const ref = key ?? Object.values(ids)[0] ?? "";
  const code = parsed?.result_code;
  const ver = parsed?.verification as Record<string, any> | undefined;
  const baseMsg = status === "UNKNOWN" && ver?.status === "mismatch"
    ? `Not trusted (${ver.reason}): callback verification failed. Do not resend or deliver; ` +
      "check the receipt in the M-Pesa portal or with transactionStatus."
    : message(status, kind, ref);
  const out: Outcome = {
    status,
    message: (duplicate ? `Duplicate suppressed: this idempotency key was already sent (${status}). ` : "") + baseMsg,
    duplicate,
    ids,
    raw: raw && typeof raw === "object" ? (raw as Record<string, any>) : { response: raw },
  };
  if (key) out.idempotency_key = key;
  const receipt = parsed?.receipt ?? parsed?.transaction_id;
  if (receipt) out.receipt = String(receipt);
  if (code !== undefined && code !== null) out.result_code = String(code);
  if (parsed?.explanation) out.explanation = String(parsed.explanation);
  return out;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export class Daraja {
  readonly env: Env;
  /** The simulated world when env is "simulator". */
  readonly world?: World;
  readonly baseUrl: string;
  readonly store: Store;
  private readonly opts: DarajaOptions;
  private readonly guardrails: Guardrails;
  private readonly http: typeof fetch;
  private readonly callbackIps?: BlockList;
  private readonly verifyAbove?: number;
  private token?: string;
  private expiresAt = 0;
  private refreshing?: Promise<string>;

  constructor(options: DarajaOptions) {
    const env = options.env ?? "sandbox";
    if (!Object.hasOwn(BASE_URLS, env)) throw new Error(`env must be 'sandbox', 'production' or 'simulator', got '${env}'`);
    if (env === "simulator") {
      const given = Object.fromEntries(Object.entries(options).filter(([, v]) => v !== undefined && v !== ""));
      options = { ...SIMULATOR_DEFAULTS, ...given } as DarajaOptions;
    }
    if (!options.consumerKey || !options.consumerSecret) throw new Error("consumerKey and consumerSecret are required");
    this.env = env;
    this.baseUrl = BASE_URLS[env];
    this.opts = { ...options, callbackBaseUrl: options.callbackBaseUrl?.replace(/\/+$/, "") };
    this.guardrails = { ...options, env };
    this.store = options.store ?? new MemoryStore();
    if (env !== "simulator") this.callbackIps = parseCallbackIps(options.callbackIps); // the simulator posts from inside
    this.verifyAbove = parseVerifyAbove(options.verifyAbove);
    // A custom store without spent() would skip the budget check without saying so.
    if (budgets(this.guardrails) && !this.store.spent) throw new Error("dailyBudget/monthlyBudget need a store with spent() and budget checks in reserve()");
    if (env === "simulator") {
      const sim = options.simulator ?? {};
      this.world = sim.world ?? new World({ scenarios: sim.scenarios === undefined ? undefined : parseScenarios(sim.scenarios) });
      this.http = options.fetch ?? simulatorFetch(this.world, (p, o) => this.handleCallback(p, o), sim);
    } else {
      this.http = options.fetch ?? fetch;
    }
  }

  private label(): { simulated?: true } {
    return this.env === "simulator" ? { simulated: true } : {};
  }

  private outcome(...args: Parameters<typeof outcome>): Outcome {
    return { ...outcome(...args), ...this.label() };
  }

  /** Build from DARAJA_* environment variables (the same names as the MCP server). */
  static fromEnv(env: Record<string, string | undefined> = process.env, overrides: Partial<DarajaOptions> = {}): Daraja {
    const get = (n: string) => env[n]?.trim() || undefined;
    const kes = (n: string) => {
      const v = get(n);
      if (v && !/^\d+$/.test(v)) throw new Error(`${n} must be whole shillings, got '${v}'`);
      return v ? Number(v) : undefined;
    };
    return new Daraja({
      env: (get("DARAJA_ENV")?.toLowerCase() ?? "sandbox") as Env,
      consumerKey: get("DARAJA_CONSUMER_KEY") ?? "",
      consumerSecret: get("DARAJA_CONSUMER_SECRET") ?? "",
      shortcode: get("DARAJA_SHORTCODE"),
      passkey: get("DARAJA_PASSKEY"),
      initiatorName: get("DARAJA_INITIATOR_NAME"),
      securityCredential: get("DARAJA_SECURITY_CREDENTIAL"),
      callbackBaseUrl: get("DARAJA_CALLBACK_BASE_URL"),
      callbackIps: get("DARAJA_CALLBACK_IPS"),
      verifyAbove: get("DARAJA_VERIFY_ABOVE"),
      allowLiveMoneyMovement: get("DARAJA_ALLOW_LIVE_MONEY_MOVEMENT") === "true",
      readOnly: ["1", "true", "yes"].includes(get("DARAJA_READ_ONLY")?.toLowerCase() ?? ""),
      approvalThreshold: kes("DARAJA_APPROVAL_THRESHOLD"),
      dailyBudget: kes("DARAJA_DAILY_BUDGET"),
      monthlyBudget: kes("DARAJA_MONTHLY_BUDGET"),
      allowedRecipients: get("DARAJA_ALLOWED_RECIPIENTS")?.split(","),
      ...overrides,
    });
  }

  // ---------------------------------------------------------------- HTTP

  private async request(url: string, init: RequestInit): Promise<{ status: number; body: any }> {
    const resp = await this.http(url, { ...init, signal: AbortSignal.timeout(this.opts.timeoutMs ?? 30_000) });
    const text = await resp.text();
    try {
      return { status: resp.status, body: JSON.parse(text) };
    } catch {
      return { status: resp.status, body: { errorMessage: text.slice(0, 500) } };
    }
  }

  /** A cached OAuth token, refreshed before expiry. Never log it. */
  async getToken(force = false): Promise<string> {
    if (!force && this.token && Date.now() < this.expiresAt - TOKEN_SAFETY_MARGIN_MS) return this.token;
    this.refreshing ??= (async () => {
      const { status, body } = await this.request(`${this.baseUrl}/oauth/v1/generate?grant_type=client_credentials`, {
        headers: { Authorization: basicAuthHeader(this.opts.consumerKey, this.opts.consumerSecret) },
      });
      if (status !== 200 || !body?.access_token) {
        // Daraja answers bad keys with an empty body; say what that almost always means.
        const hint = (status === 400 || status === 401) && !body?.errorCode
          ? { errorMessage: `Daraja rejected the Consumer Key/Secret for the ${this.env} environment. Check both values ` +
            "(no spaces) and that they come from an app in the same environment." }
          : body;
        throw new DarajaError(status, hint);
      }
      this.token = String(body.access_token);
      this.expiresAt = Date.now() + Number(body.expires_in ?? 3599) * 1000;
      return this.token;
    })().finally(() => { this.refreshing = undefined; });
    return this.refreshing;
  }

  /** POST to a Daraja path. Validates known request bodies first; retries once on 401 with a new token. */
  async post(path: string, payload: Record<string, any>): Promise<any> {
    const api = VALIDATE_AS[path];
    if (api) {
      const problems = validate(api, payload);
      if (problems.length) throw notSent(new Error("Request failed local validation (nothing was sent): " + problems.join("; ")));
    }
    for (const attempt of [0, 1]) {
      // No token: the payment request was not sent (or Daraja answered it 401, unprocessed).
      const token = await this.getToken(attempt === 1).catch((exc) => { throw notSent(exc); });
      const { status, body } = await this.request(`${this.baseUrl}${path}`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        redirect: "error", // a followed redirect could be refused after Daraja had the request
      }).catch((exc) => { throw NEVER_CONNECTED.includes(exc?.cause?.code) ? notSent(exc) : exc; });
      if (status === 401 && attempt === 0) continue;
      if (status >= 400) throw new DarajaError(status, body);
      return body;
    }
  }

  // ---------------------------------------------------------------- shared

  private require(...names: (keyof DarajaOptions)[]): void {
    const missing = names.filter((n) => !this.opts[n]);
    if (missing.length) {
      const env = missing.map((n) => "DARAJA_" + String(n).replace(/[A-Z]/g, (c) => "_" + c).toUpperCase());
      throw new Error(`Missing configuration: ${missing.join(", ")} (${env.join(", ")})`);
    }
  }

  private callback(explicit: string | undefined, path: string): string {
    const url = explicit ?? (this.opts.callbackBaseUrl ? this.opts.callbackBaseUrl + path : undefined);
    if (!url) throw new Error("Pass a callback URL or set callbackBaseUrl (DARAJA_CALLBACK_BASE_URL)");
    if (!url.startsWith("https://")) throw new Error(`Daraja callback URLs must be public HTTPS, got '${url}'`);
    return url;
  }

  private initiator(): [string, string] {
    this.require("initiatorName", "securityCredential");
    return [this.opts.initiatorName!, this.opts.securityCredential!];
  }

  private stkAuth() {
    this.require("shortcode", "passkey");
    const ts = timestamp();
    return { BusinessShortCode: this.opts.shortcode!, Password: stkPassword(this.opts.shortcode!, this.opts.passkey!, ts), Timestamp: ts };
  }

  private async recordOutcome(rec: RequestRecord, duplicate: boolean): Promise<Outcome> {
    const found = await this.store.latestResult([rec.key, ...rec.ids]);
    const { _ids, ...response } = rec.response;
    const ids = (_ids as Record<string, string>) ?? idsFrom(rec.response);
    const status: Reported = rec.status === "SENDING" ? "UNKNOWN" : rec.status; // sent, reply never saved (crash)
    return this.outcome(rec.key, rec.kind, status, ids, found?.parsed ?? response, duplicate, found?.parsed);
  }

  /**
   * Send at most once per idempotency key (FAILED requests may be re-sent). The key is reserved (SENDING)
   * before the request leaves, so racing calls and a crash between send and save never send twice.
   */
  private async sendOnce(kind: string, key: string, send: () => Promise<any>, extraIds: Record<string, string> = {},
    ledger: { amount?: number; recipient?: string | null; overBudgetOk?: boolean | readonly ("daily" | "monthly")[] } = {}): Promise<Outcome> {
    let previous: RequestRecord | undefined;
    try {
      previous = await this.store.reserve(key, kind, { ...ledger, budgets: budgets(this.guardrails) });
    } catch (exc) {
      // Another payout used the budget after guardPayout checked it.
      if (exc instanceof BudgetExceededError) throw new GuardrailError(`${exc.message} Nothing was sent.`);
      throw exc;
    }
    if (previous) return this.recordOutcome(previous, true);
    const extra = Object.values(extraIds);
    let resp: any;
    try {
      resp = await send();
    } catch (exc) {
      if ((exc as { notSent?: boolean })?.notSent) {
        // Nothing reached Daraja: release the key so it can be sent once the cause is fixed.
        await this.store.saveRequest({ key, kind, status: "FAILED", response: { error: String(exc), _ids: extraIds }, ids: extra });
        throw exc;
      }
      if (exc instanceof DarajaError) {
        const b = exc.body as Record<string, any> | undefined;
        if (exc.status >= 500 && !(b && typeof b === "object" && typeof b.errorCode === "string")) {
          // A gateway error with no Daraja errorCode: the request may still have been processed.
          await this.store.saveRequest({ key, kind, status: "UNKNOWN", response: { error: String(exc), body: exc.body }, ids: extra });
          throw new Error(`Gateway error HTTP ${exc.status}, outcome UNKNOWN for '${key}': check before retrying`);
        }
        await this.store.saveRequest({ key, kind, status: "FAILED", response: { error: exc.body, _ids: extraIds }, ids: extra });
        throw exc;
      }
      // No answer: it may or may not have been processed.
      await this.store.saveRequest({ key, kind, status: "UNKNOWN", response: { error: String(exc) }, ids: extra });
      throw new Error(`Network error from ${this.baseUrl}, outcome UNKNOWN for '${key}': check before retrying (${exc})`);
    }
    const ids = { ...idsFrom(resp), ...extraIds };
    const status = ackStatus(resp);
    await this.store.saveRequest({ key, kind, status, response: { ...resp, _ids: ids }, ids: Object.values(ids) });
    return this.outcome(key, kind, status, ids, resp);
  }

  // ---------------------------------------------------------------- auth, results

  /** Verify the consumer key and secret by fetching a token. Never returns the token. */
  async checkCredentials(): Promise<{ ok: true; environment: string; token_expires_in_s: number }> {
    await this.getToken(true);
    return { ok: true, environment: this.env, token_expires_in_s: Math.max(0, Math.floor((this.expiresAt - Date.now()) / 1000)) };
  }

  /**
   * Feed a callback body from your webhook route. Stores the result and moves the matching request
   * to SUCCESS or FAILED. Reply to Daraja with `ack` straight away. Pass timeout: true for QueueTimeOutURL posts.
   * With callbackIps set, pass sourceIp (the socket address) and forwardedFor (the X-Forwarded-For header):
   * other sources throw CallbackSourceError (reply 403) and nothing is stored.
   */
  async handleCallback(payload: Record<string, any>,
    options: { timeout?: boolean; sourceIp?: string; forwardedFor?: string | null } = {}) {
    if (!callbackSourceAllowed(this.callbackIps, options.sourceIp, options.forwardedFor)) {
      throw new CallbackSourceError(`Callback refused from ${callbackSource(options.sourceIp, options.forwardedFor) ?? "an unknown address"}`);
    }
    const parsed = parseCallback(payload);
    let status: Status = parsed.success ? "SUCCESS" : "FAILED";
    if (options.timeout) {
      status = "UNKNOWN"; // outcome not known: query before retrying
      parsed.note = "Queue timeout: outcome unknown - run transactionStatus before any retry.";
    } else if (status === "SUCCESS" && parsed.kind === "stk" && this.verifyAbove !== undefined) {
      // A replayed STK callback must not overwrite a confirmed or flagged verification row.
      const cid = parsed.checkout_request_id ? String(parsed.checkout_request_id) : "";
      const existing = cid ? await this.store.latestResult([cid]) : undefined;
      const verStatus = (existing?.parsed.verification as Record<string, any> | undefined)?.status;
      if (existing && (verStatus === "confirmed" || verStatus === "mismatch")) {
        return { status: existing.status, parsed: existing.parsed, ack: { ResultCode: 0, ResultDesc: "Accepted" } };
      }
      status = await this.verifyStk(parsed, this.verifyAbove);
    } else if (status === "SUCCESS" && parsed.kind === "c2b" && this.verifyAbove !== undefined) {
      // A replayed C2B callback must not reopen a held, confirmed, or flagged verification row.
      const existing = parsed.transaction_id ? await this.store.latestResult([c2bAlias(parsed.transaction_id)]) : undefined;
      if (existing) {
        return { status: existing.status, parsed: existing.parsed, ack: { ResultCode: 0, ResultDesc: "Accepted" } };
      }
      // The raw TransAmount: the parser turns a missing amount into 0, which would skip the check.
      const verdict = c2bVerdict(this.verifyAbove, payload.TransAmount, parsed.transaction_id);
      if (verdict.reason !== "not_required") {
        status = verdict.status;
        parsed.verification = c2bVerification(verdict, this.verifyAbove, parsed);
      }
    }
    const ids = correlationIds(parsed);
    if (parsed.kind === "c2b" && parsed.verification && parsed.transaction_id) ids.push(c2bAlias(parsed.transaction_id));
    await this.store.addResult(ids, status, parsed);
    return { status, parsed, ack: { ResultCode: 0, ResultDesc: "Accepted" } };
  }

  /** Status for a successful STK callback under verifyAbove, without any network call. */
  private async verifyStk(parsed: Parsed, threshold: number): Promise<Status> {
    const rec = await this.store.getRequest(String(parsed.checkout_request_id ?? ""));
    const stored = rec?.amount ?? null;
    const verdict = stkVerdict(threshold, parsed.amount, stored);
    if (verdict.reason === "not_required") return "SUCCESS";
    parsed.verification = verification(verdict, threshold, stored, parsed.amount);
    if (verdict.status === "UNKNOWN") {
      console.warn(`STK callback ${String(parsed.checkout_request_id)} flagged (${verdict.reason}): callback amount ${parsed.amount}, ` +
        `sent ${stored}, phone ${maskPhone(parsed.phone as string | undefined)}`);
      parsed.note = "Not trusted: the callback did not match the request we sent. Do not resend or deliver; " +
        "check the receipt in the M-Pesa portal or with transactionStatus.";
    }
    return verdict.status;
  }

  /** Final status of a request by idempotency key or any Daraja ID. Queries Daraja for open STK requests when refresh is true. */
  async getResult(id: string, refresh = true): Promise<Outcome> {
    let rec = await this.store.getRequest(id);
    if (rec) {
      const found = await this.store.latestResult([rec.key, ...rec.ids]);
      if (rec.kind === "stk" && OPEN_STATUSES.includes(rec.status) && refresh && (!found || pendingVerification(found))) {
        const checkout = (rec.response._ids ?? idsFrom(rec.response)).checkout_request_id;
        if (checkout) {
          await this.stkQueryOnce(checkout);
          rec = (await this.store.getRequest(id)) ?? rec;
        }
      }
      return this.recordOutcome(rec, false);
    }
    const c2b = await this.store.latestResult([c2bAlias(id)]);
    if (c2b) return this.c2bOutcome(id, c2b, refresh);
    const found = await this.store.latestResult([id]);
    if (found) {
      const out = this.outcome(undefined, found.parsed.kind, found.status as Reported /* results are never SENDING */, { id }, found.parsed, false, found.parsed);
      if (await this.unmatchedLargeResult(found.parsed)) {
        out.status = "UNKNOWN";
        out.message = "Not trusted (verifyAbove): a large Result for this receipt answers no request this client sent. " +
          "Do not deliver; check the receipt in the M-Pesa portal.";
      }
      return out;
    }
    return { ...this.label(), status: "UNKNOWN", duplicate: false, ids: { id },
      message: "No request or callback with this ID in this store. If it was sent elsewhere, use stkQuery or transactionStatus." };
  }

  /** A Result at or above verifyAbove whose IDs match no request we sent: anyone who can post to the callback
   * URL could have forged it, so a lookup by receipt must not report it as paid. A matched request with a stored
   * amount must also agree with the Result's Amount. Same as Python. */
  private async unmatchedLargeResult(parsed: Parsed): Promise<boolean> {
    const amount = whole(((parsed.parameters ?? {}) as Record<string, unknown>).Amount);
    if (this.verifyAbove === undefined || parsed.kind !== "result" || (amount !== undefined && amount < this.verifyAbove)) return false; // no Amount: must match a request
    for (const i of [parsed.originator_conversation_id, parsed.conversation_id]) {
      const rec = i ? await this.store.getRequest(String(i)) : undefined;
      if (rec && (rec.amount == null || (amount !== undefined && whole(rec.amount) === amount))) return false;
    }
    return true;
  }

  /** A C2B payment held under verifyAbove, confirmed lazily by Transaction Status. Only a Result found by our
   * own query's IDs counts: Results found by the receipt could be forged. */
  private async c2bOutcome(id: string, found: { status: Status; parsed: Parsed }, refresh: boolean): Promise<Outcome> {
    if (refresh && pendingVerification(found)) {
      const parsed = found.parsed;
      const ver = parsed.verification as Record<string, any>;
      const ids = [id, c2bAlias(id)];
      if (!ver.query_ids?.length) {
        let q: Outcome | undefined;
        try {
          q = await this.transactionStatus({ transactionId: id });
        } catch (err) {
          if (programmerError(err)) throw err; // same boundary as Python's EXPECTED_ERRORS
          console.warn(`C2B ${id}: Transaction Status not sent: ${(err as Error).message}`);
        }
        if (q?.status === "ACCEPTED" && Object.keys(q.ids).length) {
          await this.store.addResult(ids, "ACCEPTED", { ...parsed, verification: { ...ver, query_ids: Object.values(q.ids) } });
        } else if (q) console.warn(`C2B ${id}: Transaction Status not accepted (${q.status})`);
      } else {
        const answer = await this.store.latestResult(ver.query_ids);
        if (answer) {
          const params = (answer.parsed.parameters ?? {}) as Record<string, unknown>;
          const query = { result_code: answer.status === "UNKNOWN" ? "timeout" : answer.parsed.result_code,
            transaction_status: params.TransactionStatus, receipt: params.ReceiptNo, amount: params.Amount };
          const verdict = c2bVerdict(ver.threshold, parsed.amount, id, query);
          const final: Parsed = { ...parsed, verification: c2bVerification(verdict, ver.threshold, parsed, ver.query_ids, query) };
          if (verdict.status === "UNKNOWN") {
            console.warn(`C2B ${id} flagged (${verdict.reason}): callback amount ${parsed.amount}, status says ${query.receipt} ` +
              `${query.amount}, phone ${maskPhone(parsed.msisdn as string | undefined)}`);
            final.note = "Not trusted: Transaction Status did not confirm this payment. Do not deliver; check the receipt in the M-Pesa portal.";
          }
          await this.store.addResult(ids, verdict.status, final);
        }
      }
      found = (await this.store.latestResult([c2bAlias(id)])) ?? found;
    }
    const out = this.outcome(undefined, "c2b", found.status as Reported, { id }, found.parsed, false, found.parsed);
    const ver = (found.parsed.verification ?? {}) as Record<string, any>;
    if (found.status === "ACCEPTED" && ver.status === "pending") {
      out.message = "Large C2B payment (verifyAbove): Transaction Status is confirming it. NOT yet confirmed - do not deliver. " +
        `Check again with getResult('${id}'). The query's answer must reach handleCallback (callbackBaseUrl).`;
    } else if (found.status === "UNKNOWN" && ver.status === "mismatch") {
      out.message = `Not trusted (${ver.reason}): Transaction Status did not confirm this C2B payment. Do not deliver; ` +
        "check the receipt in the M-Pesa portal.";
    }
    return out;
  }

  /**
   * Stored requests newest first, each with its latest result. Phones are masked unless full is true.
   * Needs a store with listRequests (MemoryStore has it).
   */
  async listRequests(filter: RequestFilter = {}, full = false) {
    if (!this.store.listRequests) throw new Error("This store has no listRequests; add it to use history.");
    const rows = await this.store.listRequests(filter);
    return Promise.all(rows.map(async (r) => {
      const found = await this.store.latestResult([r.key, ...r.ids]);
      const p: Record<string, any> = found?.parsed ?? {};
      return {
        key: r.key, kind: r.kind, status: r.status, attempts: r.attempts ?? 1, created_at: r.createdAt, updated_at: r.updatedAt, ids: r.ids,
        phone: full ? p.phone ?? null : maskPhone(p.phone),
        amount: p.amount ?? null,
        result: found ? { status: found.status, result_code: p.result_code ?? null, result_desc: p.result_desc ?? null,
          receipt: p.receipt ?? p.transaction_id ?? null } : null,
      };
    }));
  }

  /**
   * The append-only approval log, newest first: every payout guard decision. Phones inside the summary are
   * masked unless full is true. Needs a store with listApprovals (MemoryStore has it).
   */
  async listApprovals(filter: ApprovalFilter = {}, full = false) {
    if (!this.store.listApprovals) throw new Error("This store has no listApprovals; add it to use the approval log.");
    for (const name of ["since", "until"] as const) {
      const v = filter[name];
      if (v !== undefined && (typeof v !== "number" || !Number.isFinite(v))) throw new Error(`${name} must be Unix seconds, got ${JSON.stringify(v)}`);
    }
    const rows = await this.store.listApprovals(filter);
    return rows.map((a) => ({
      id: a.id, key: a.key, client: a.client, decision: a.decision, created_at: a.createdAt,
      summary: full ? a.summary : a.summary.replace(/\b254[17]\d{8}\b/g, (m) => maskPhone(m) ?? ""),
    }));
  }

  /**
   * Payouts counted as spent (B2C, B2B, tax; not FAILED), totalled per EAT day, month and kind, plus what is
   * left of the budgets. since inclusive, until exclusive (Unix seconds). fee sums only fees Daraja reported.
   */
  async spend(filter: { since?: number; until?: number; kind?: string } = {}) {
    if (!this.store.ledger || !this.store.spent) throw new Error("This store has no ledger/spent; add them to use spend.");
    for (const name of ["since", "until"] as const) {
      const v = filter[name];
      if (v !== undefined && (typeof v !== "number" || !Number.isFinite(v))) throw new Error(`${name} must be Unix seconds, got ${JSON.stringify(v)}`);
    }
    if (filter.since !== undefined && filter.until !== undefined && filter.until <= filter.since) throw new Error("until must be after since");
    type Total = Record<string, string | number>;
    const groups: Record<"days" | "months" | "kinds", Map<string, Total>> = { days: new Map(), months: new Map(), kinds: new Map() };
    for (const r of await this.store.ledger(filter)) {
      const day = new Date(periodStarts(r.createdAt).daily * 1000 + 3 * 3600_000).toISOString().slice(0, 10);
      for (const [g, label, name] of [["days", "date", day], ["months", "month", day.slice(0, 7)], ["kinds", "kind", r.kind]] as const) {
        let t = groups[g].get(name);
        if (!t) groups[g].set(name, t = { [label]: name, amount: 0, fee: 0, count: 0, unknown_fee_count: 0 });
        (t.amount as number) += r.amount;
        (t.count as number) += 1;
        if (r.fee === null) (t.unknown_fee_count as number) += 1;
        else (t.fee as number) += r.fee;
      }
    }
    const spent = await this.store.spent();
    const limits = budgets(this.guardrails) ?? {};
    return {
      since: filter.since ?? null, until: filter.until ?? null,
      days: [...groups.days.values()], months: [...groups.months.values()], kinds: [...groups.kinds.values()],
      budgets: Object.fromEntries(Object.entries(limits).map(([p, limit]) =>
        [p, { limit, spent: spent[p as "daily"], remaining: Math.max(limit - spent[p as "daily"], 0) }])),
    };
  }

  // ---------------------------------------------------------------- STK Push

  private async stkQueryOnce(checkoutRequestId: string): Promise<[Parsed | undefined, any]> {
    let resp: any;
    try {
      resp = await this.post("/mpesa/stkpushquery/v1/query", { ...this.stkAuth(), CheckoutRequestID: checkoutRequestId });
    } catch (exc) {
      if (exc instanceof DarajaError && (exc.body as any)?.errorCode === "500.001.1001") return [undefined, exc.body]; // still processing
      throw exc;
    }
    if (!resp || typeof resp !== "object" || !("ResultCode" in resp)) return [undefined, resp];
    const code = String(resp.ResultCode);
    const parsed: Parsed = { kind: "stk", source: "stk_query", success: code === "0", result_code: code,
      result_desc: resp.ResultDesc ?? null, checkout_request_id: checkoutRequestId,
      merchant_request_id: resp.MerchantRequestID ?? null, explanation: explainCode(code) };
    let status: Status = code === "0" ? "SUCCESS" : "FAILED";
    const known = await this.store.latestResult([checkoutRequestId]);
    if (known && pendingVerification(known)) { // a large STK callback waiting for this answer (verifyAbove)
      const ver = known.parsed.verification as Verification;
      const verdict = stkVerdict(ver.threshold, ver.callback_amount, ver.stored_amount, code);
      status = verdict.status;
      const merged: Parsed = { ...known.parsed, success: status === "SUCCESS",
        verification: verification(verdict, ver.threshold, ver.stored_amount, ver.callback_amount),
        query: { result_code: code, result_desc: resp.ResultDesc ?? null } };
      if (status === "UNKNOWN") {
        console.warn(`STK callback ${checkoutRequestId} flagged (query_disagrees): STK Query returned ${code}`);
        merged.note = "Not trusted: STK Query does not confirm this callback. Do not resend or deliver; " +
          "check the receipt in the M-Pesa portal or with transactionStatus.";
      }
      await this.store.addResult(correlationIds(merged), status, merged);
      return [merged, resp];
    }
    await this.store.addResult(correlationIds(parsed), status, parsed);
    return [parsed, resp];
  }

  /** Send an STK Push PIN prompt. Returns ACCEPTED straight away; that is not paid. */
  async stkPush(a: StkPushArgs): Promise<Outcome> {
    guardMoney(this.guardrails);
    const msisdn = normalizePhone(a.phone);
    const key = a.idempotencyKey ?? `stk:${randomUUID()}`;
    const body = {
      ...this.stkAuth(),
      TransactionType: a.transactionType ?? "CustomerPayBillOnline",
      Amount: validateAmount(a.amount),
      PartyA: msisdn,
      PartyB: a.partyB ?? this.opts.shortcode,
      PhoneNumber: msisdn,
      CallBackURL: this.callback(a.callbackUrl, "/mpesa/stk/callback"),
      AccountReference: a.accountReference.slice(0, 12),
      TransactionDesc: (a.description ?? "Payment").slice(0, 13),
    };
    // The amount is kept for verifyAbove; stk is not budgeted.
    return this.sendOnce("stk", key, () => this.post("/mpesa/stkpush/v1/processrequest", body), {}, { amount: body.Amount });
  }

  /** STK Push, then wait for SUCCESS / FAILED / UNKNOWN using callbacks (handleCallback) or STK Query. */
  async stkPushAndWait(a: Omit<StkPushArgs, "callbackUrl"> & { timeoutS?: number }): Promise<Outcome> {
    const sent = await this.stkPush(a);
    const checkout = sent.ids.checkout_request_id;
    if (sent.status !== "ACCEPTED" || !checkout) return sent;
    const t = { pollMs: 2000, queryAfterMs: 20_000, queryEveryMs: 15_000, ...this.opts.timing };
    const started = Date.now();
    const deadline = started + Math.min(Math.max(a.timeoutS ?? STK_WAIT_DEFAULT_S, 10), STK_WAIT_MAX_S) * 1000;
    let nextQuery = started + t.queryAfterMs;
    while (Date.now() < deadline) {
      const found = await this.store.latestResult([checkout]);
      if (found && !pendingVerification(found)) break;
      if (Date.now() >= nextQuery) {
        try {
          if ((await this.stkQueryOnce(checkout))[0]) break;
        } catch (exc) {
          // The push was accepted: a network blip or a busy Daraja must not end the wait.
          if (exc instanceof DarajaError ? exc.status !== 429 && exc.status < 500 : !isNetworkError(exc)) throw exc;
          console.warn(`STK Query for ${checkout} failed, will ask again: ${exc}`);
        }
        nextQuery = Date.now() + t.queryEveryMs;
      }
      await sleep(t.pollMs);
    }
    let rec = await this.store.getRequest(sent.idempotency_key ?? checkout);
    if (rec && rec.status === "ACCEPTED" && !(await this.store.latestResult([checkout]))) {
      await this.store.saveRequest({ ...rec, status: "UNKNOWN" });
      rec = await this.store.getRequest(rec.key);
    }
    return rec ? this.recordOutcome(rec, sent.duplicate) : sent;
  }

  private requireReceiver(...explicitUrls: (string | undefined)[]) {
    if (!this.opts.callbackBaseUrl || explicitUrls.some(Boolean)) {
      throw new Error("wait: true needs callbacks fed to handleCallback: set callbackBaseUrl (DARAJA_CALLBACK_BASE_URL, " +
        "or run `mpesa dev`) and don't pass resultUrl/timeoutUrl.");
    }
  }

  /**
   * Wait for the Result callback of an ACCEPTED request; never resends it. With queryStatus, one
   * Transaction Status query by OriginatorConversationID runs after timing.fallbackAfterMs (30s).
   * At the deadline the request becomes UNKNOWN, never FAILED.
   */
  async waitFor(sent: Outcome, timeoutS = STK_WAIT_DEFAULT_S, queryStatus = false): Promise<Outcome> {
    let rec = sent.idempotency_key ? await this.store.getRequest(sent.idempotency_key) : undefined;
    if (sent.status !== "ACCEPTED" || !rec) return sent;
    const t = { pollMs: 2000, fallbackAfterMs: 30_000, maxWaitMs: STK_WAIT_MAX_S * 1000, ...this.opts.timing };
    const ids = [rec.key, ...rec.ids];
    const ocid = (rec.response._ids ?? {}).originator_conversation_id as string | undefined;
    // Query by OCID; a reversal without one queries its original receipt instead.
    const query = ocid ? { originalConversationId: ocid }
      : rec.kind === "reversal" ? { transactionId: rec.key.replace(/^reversal:/, "") } : undefined;
    const settled = ocid ? STATUS_SETTLED : REVERSAL_BY_RECEIPT_SETTLED;
    const started = Date.now();
    const deadline = started + Math.min(Math.max(timeoutS, 10) * 1000, t.maxWaitMs);
    let fallbackAt = queryStatus && query ? started + t.fallbackAfterMs : undefined;
    let statusIds: string[] = [];
    while (Date.now() < deadline) {
      if (await this.store.latestResult(ids)) break;
      if (fallbackAt !== undefined && Date.now() >= fallbackAt) {
        fallbackAt = undefined;
        try {
          const q = await this.transactionStatus(query!);
          if (q.status === "ACCEPTED") statusIds = [...Object.values(q.ids), q.idempotency_key ?? ""].filter(Boolean);
        } catch { /* the query failing leaves the payout open; it ends UNKNOWN */ }
      }
      if (statusIds.length) {
        const found = await this.store.latestResult(statusIds);
        const verdict = found && statusVerdict(found.parsed, settled);
        if (verdict) {
          await this.store.addResult(rec.ids, verdict[0], verdict[1]); // the current attempt's IDs, never the bare key
          break;
        }
      }
      await sleep(t.pollMs);
    }
    rec = (await this.store.getRequest(rec.key)) ?? rec;
    const timedOut = rec.status === "ACCEPTED" && !(await this.store.latestResult(ids));
    if (timedOut) {
      await this.store.saveRequest({ ...rec, status: "UNKNOWN" });
      rec = (await this.store.getRequest(rec.key)) ?? rec;
    }
    const out = await this.recordOutcome(rec, sent.duplicate);
    return timedOut ? { ...out, message: `No callback yet. ${out.message}` } : out;
  }

  /** Final status of an STK Push. ACCEPTED means Safaricom is still processing it. */
  async stkQuery(checkoutRequestId: string): Promise<Outcome> {
    const ids = { checkout_request_id: checkoutRequestId };
    const known = await this.store.latestResult([checkoutRequestId]);
    if (known && (known.status === "SUCCESS" || known.status === "FAILED")) {
      return this.outcome(undefined, "stk", known.status, ids, known.parsed, false, known.parsed);
    }
    const [parsed, reply] = await this.stkQueryOnce(checkoutRequestId);
    if (parsed) {
      const status = (await this.store.latestResult([checkoutRequestId]))?.status ?? (parsed.success ? "SUCCESS" : "FAILED");
      return this.outcome(undefined, "stk", status as Reported, ids, parsed, false, parsed); // UNKNOWN when a verification failed
    }
    return { ...this.label(), status: "ACCEPTED", duplicate: false, ids, raw: reply && typeof reply === "object" ? reply : { response: reply },
      message: `Safaricom says: ${reply?.errorMessage ?? "not final yet"}. Ask again in about 15 seconds.` };
  }

  // ---------------------------------------------------------------- C2B

  /** Register C2B Confirmation and Validation URLs. In production this is effectively one-time. */
  async c2bRegisterUrls(a: { confirmationUrl: string; validationUrl: string; responseType?: "Completed" | "Cancelled"; shortcode?: string }) {
    for (const url of [a.confirmationUrl, a.validationUrl]) this.callback(url, "");
    return this.post("/mpesa/c2b/v2/registerurl", {
      ShortCode: a.shortcode ?? this.opts.shortcode, ResponseType: a.responseType ?? "Completed",
      ConfirmationURL: a.confirmationUrl, ValidationURL: a.validationUrl,
    });
  }

  /** Simulate a customer C2B payment. Sandbox only. */
  async c2bSimulate(a: { amount: number; phone?: string; billRef?: string; command?: TransactionType; shortcode?: string }) {
    if (this.env === "production") throw new GuardrailError("c2bSimulate only works in the sandbox or simulator");
    const command = a.command ?? "CustomerPayBillOnline";
    return this.post("/mpesa/c2b/v2/simulate", {
      ShortCode: a.shortcode ?? this.opts.shortcode, CommandID: command, Amount: validateAmount(a.amount),
      Msisdn: normalizePhone(a.phone ?? "254708374149"),
      BillRefNumber: command === "CustomerPayBillOnline" ? (a.billRef ?? "TEST") : null,
    });
  }

  /** C2B transactions for a window ('YYYY-MM-DD HH:MM:SS', EAT) via Pull Transactions; one page from offset. */
  async pullTransactions(a: { start: string; end: string; offset?: number; shortcode?: string }) {
    return this.post("/pulltransactions/v1/query", {
      ShortCode: a.shortcode ?? this.opts.shortcode, StartDate: a.start, EndDate: a.end, OffSetValue: String(a.offset ?? 0),
    });
  }

  /**
   * Pull every page of C2B transactions for [since, until) (Unix seconds; until defaults to now) and match them by
   * receipt to stored results. Reports missing, unconfirmed and amount_mismatch; never changes a record.
   * Phones are masked unless full is true. Needs a store with receipts (MemoryStore has it).
   */
  async reconcile(a: { since: number; until?: number; shortcode?: string; full?: boolean }) {
    if (!this.store.receipts) throw new Error("This store has no receipts; add it to use reconcile.");
    const until = a.until ?? Date.now() / 1000;
    for (const [name, v] of [["since", a.since], ["until", until]] as const) {
      if (typeof v !== "number" || !Number.isFinite(v)) throw new Error(`${name} must be Unix seconds, got ${JSON.stringify(v)}`);
    }
    if (until <= a.since) throw new Error("until must be after since");
    const fmt = (t: number) => timestamp(new Date(t * 1000)).replace(/^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$/, "$1-$2-$3 $4:$5:$6");
    const shortcode = a.shortcode ?? this.opts.shortcode;
    const start = fmt(Math.floor(a.since)), end = fmt(Math.ceil(until));  // Pull takes whole seconds
    const rows: unknown[] = [];
    for (let pages = 0; ; pages++) {
      if (pages >= MAX_PULL_PAGES) throw new Error(`Pull Transactions returned more than ${MAX_PULL_PAGES} pages; use a shorter range`);
      const reply = await this.pullTransactions({ start, end, offset: rows.length, shortcode });
      const page = pullRows(reply?.Response);
      if (!page.length) break;
      rows.push(...page);
    }
    const out = reconcile(rows, await this.store.receipts({ since: a.since, until: a.until }));
    if (!a.full) for (const m of out.missing) m.phone = maskPhone(m.phone as string | number | null);
    return wrapUntrusted({ since: start, until: end, shortcode, ...out });
  }

  // ---------------------------------------------------------------- payouts

  /** Pay a customer wallet (or Pochi la Biashara). Repeating idempotencyKey never pays twice. */
  async b2cPayment(a: B2cArgs): Promise<Outcome> {
    guardMoney(this.guardrails);
    if (a.wait) this.requireReceiver(a.resultUrl, a.timeoutUrl);
    if (!a.idempotencyKey) throw new Error("idempotencyKey is required for B2C (e.g. 'refund-order-1042')");
    const msisdn = normalizePhone(a.phone);
    const what = a.refundOf ? `Refund of ${a.refundOf}` : "Payout";
    // Validated before any guard, so the budget sums and records a number (a string like "600" would not count).
    const amount = validateAmount(a.amount, 10);
    const over = await guardPayout(this.guardrails, this.store, a.idempotencyKey, amount, msisdn,
      `${what}: KES ${amount.toLocaleString("en-KE")} to ${msisdn}`, "b2c");
    const [name, cred] = this.initiator();
    const command = a.command ?? "BusinessPayment";
    const path = command === "BusinessPayToPochi" ? "/mpesa/b2pochi/v1/paymentrequest" : "/mpesa/b2c/v3/paymentrequest";
    const ocid = randomUUID(); // fresh per attempt: Daraja rejects a reused ID even after a failure
    const body = {
      OriginatorConversationID: ocid,
      InitiatorName: name,
      SecurityCredential: cred,
      CommandID: command,
      Amount: amount,
      PartyA: a.partyA ?? this.opts.shortcode,
      PartyB: msisdn,
      Remarks: (a.refundOf ? `Refund ${a.refundOf} ${a.remarks}` : a.remarks).slice(0, 100) || "Payment",
      QueueTimeOutURL: this.callback(a.timeoutUrl, "/mpesa/b2c/timeout"),
      ResultURL: this.callback(a.resultUrl, "/mpesa/b2c/result"),
      Occassion: (a.occasion ?? "").slice(0, 100), // Daraja's spelling
    };
    const sent = await this.sendOnce("b2c", a.idempotencyKey, () => this.post(path, body), { originator_conversation_id: ocid },
      { amount, recipient: msisdn, overBudgetOk: over });
    return a.wait ? this.waitFor(sent, a.timeoutS, true) : sent;
  }

  /** Pay a business: Paybill, Till, B2C utility top-up, or KRA tax (receiver 572572, accountReference = PRN). */
  async b2bPayment(a: B2bArgs): Promise<Outcome> {
    const command = a.command ?? "BusinessPayBill";
    let path = "/mpesa/b2b/v1/paymentrequest";
    let receiver = a.receiverShortcode;
    let key = a.idempotencyKey;
    if (command === "PayTaxToKRA") {
      [path, receiver] = ["/mpesa/b2b/v1/remittax", "572572"];
      key ??= `tax:${a.accountReference}`;
    } else if (!key) {
      throw new Error("idempotencyKey is required for B2B payments (e.g. 'supplier-inv-778')");
    }
    guardMoney(this.guardrails);
    if (a.wait) this.requireReceiver(a.resultUrl, a.timeoutUrl);
    const kind = command === "PayTaxToKRA" ? "tax" : "b2b";
    const amount = validateAmount(a.amount); // before any guard, as in b2cPayment
    const over = await guardPayout(this.guardrails, this.store, key, amount, receiver,
      `Payment: KES ${amount.toLocaleString("en-KE")} to ${receiver} (${a.accountReference})`, kind);
    const [name, cred] = this.initiator();
    const body: Record<string, any> = {
      Initiator: name,
      SecurityCredential: cred,
      CommandID: command,
      SenderIdentifierType: "4",
      RecieverIdentifierType: command === "BusinessBuyGoods" ? "2" : "4", // Daraja's spelling
      Amount: amount,
      PartyA: a.partyA ?? this.opts.shortcode,
      PartyB: receiver,
      AccountReference: a.accountReference,
      Remarks: (a.remarks ?? "Payment").slice(0, 100),
      QueueTimeOutURL: this.callback(a.timeoutUrl, "/mpesa/b2b/timeout"),
      ResultURL: this.callback(a.resultUrl, "/mpesa/b2b/result"),
    };
    if (a.requesterPhone) body.Requester = normalizePhone(a.requesterPhone);
    const sent = await this.sendOnce(kind, key, () => this.post(path, body), {},
      { amount, recipient: receiver, overBudgetOk: over });
    return a.wait ? this.waitFor(sent, a.timeoutS, true) : sent;
  }

  // ---------------------------------------------------------------- ops

  private async queued(kind: string, path: string, body: Record<string, any>, w: WaitArgs = {}): Promise<Outcome> {
    const resp = await this.post(path, body);
    const key = `${kind}:${randomUUID()}`;
    const ids = idsFrom(resp);
    const status = ackStatus(resp);
    await this.store.saveRequest({ key, kind, status, response: { ...resp, _ids: ids }, ids: Object.values(ids) });
    const sent = this.outcome(key, kind, status, ids, resp);
    return w.wait ? this.waitFor(sent, w.timeoutS) : sent;
  }

  /** Ask M-Pesa for the final state of a transaction. The answer arrives on the ResultURL. */
  async transactionStatus(a: { transactionId?: string; originalConversationId?: string; identifierType?: "1" | "2" | "4";
    partyA?: string; resultUrl?: string; timeoutUrl?: string } & WaitArgs): Promise<Outcome> {
    if (!a.transactionId && !a.originalConversationId) throw new Error("Provide transactionId or originalConversationId");
    if (a.wait) this.requireReceiver(a.resultUrl, a.timeoutUrl);
    const [name, cred] = this.initiator();
    return this.queued("status", "/mpesa/transactionstatus/v1/query", {
      Initiator: name, SecurityCredential: cred, CommandID: "TransactionStatusQuery",
      TransactionID: a.transactionId ?? "", OriginalConversationID: a.originalConversationId ?? "",
      PartyA: a.partyA ?? this.opts.shortcode, IdentifierType: a.identifierType ?? "4",
      ResultURL: this.callback(a.resultUrl, "/mpesa/status/result"),
      QueueTimeOutURL: this.callback(a.timeoutUrl, "/mpesa/status/timeout"),
      Remarks: "Status check", Occasion: "",
    }, a);
  }

  /** Request shortcode balances. Parsed balances arrive via handleCallback, then getResult. */
  async accountBalance(a: { partyA?: string; resultUrl?: string; timeoutUrl?: string } & WaitArgs = {}): Promise<Outcome> {
    if (a.wait) this.requireReceiver(a.resultUrl, a.timeoutUrl);
    const [name, cred] = this.initiator();
    return this.queued("balance", "/mpesa/accountbalance/v1/query", {
      Initiator: name, SecurityCredential: cred, CommandID: "AccountBalance",
      PartyA: a.partyA ?? this.opts.shortcode, IdentifierType: "4", Remarks: "Balance check",
      ResultURL: this.callback(a.resultUrl, "/mpesa/balance/result"),
      QueueTimeOutURL: this.callback(a.timeoutUrl, "/mpesa/balance/timeout"),
    }, a);
  }

  /** Reverse a whole C2B payment. One reversal per transactionId: repeats return the stored request. */
  async reverseTransaction(a: { transactionId: string; amount: number; remarks: string; receiverShortcode?: string;
    resultUrl?: string; timeoutUrl?: string } & WaitArgs): Promise<Outcome> {
    guardMoney(this.guardrails);
    if (a.wait) this.requireReceiver(a.resultUrl, a.timeoutUrl);
    const key = `reversal:${a.transactionId}`;
    await guardPayout(this.guardrails, this.store, key, a.amount, null,
      `Reversal of ${a.transactionId}: KES ${a.amount.toLocaleString("en-KE")}`);
    const [name, cred] = this.initiator();
    const body = {
      Initiator: name, SecurityCredential: cred, CommandID: "TransactionReversal",
      TransactionID: a.transactionId, Amount: validateAmount(a.amount),
      ReceiverParty: a.receiverShortcode ?? this.opts.shortcode, RecieverIdentifierType: "11",
      ResultURL: this.callback(a.resultUrl, "/mpesa/reversal/result"),
      QueueTimeOutURL: this.callback(a.timeoutUrl, "/mpesa/reversal/timeout"),
      Remarks: a.remarks.slice(0, 100),
    };
    const sent = await this.sendOnce("reversal", key, () => this.post("/mpesa/reversal/v1/request", body));
    return a.wait ? this.waitFor(sent, a.timeoutS, true) : sent;
  }
}

/** Map a Transaction Status Result onto the original request, or undefined if it doesn't settle it. */
export function statusVerdict(parsed: Parsed, settled: Record<string, Status> = STATUS_SETTLED): [Status, Parsed] | undefined {
  if (!parsed.success) return undefined; // the query itself failed (e.g. not found yet)
  const params = (parsed.parameters ?? {}) as Record<string, any>;
  const name = String(params.TransactionStatus ?? "");
  if (!Object.hasOwn(settled, name)) return undefined; // own keys only: "constructor" is not a status
  const status = settled[name];
  return [status, { ...parsed, receipt: params.ReceiptNo ?? parsed.transaction_id,
    note: `From Transaction Status: ${params.TransactionStatus}` }];
}

export type { Approver };
