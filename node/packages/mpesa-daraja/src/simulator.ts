/**
 * In-process M-Pesa simulator: the same world and scenarios as mpesa_mcp/simulator.py, with no server.
 * Browser-safe: no node: imports. `simulatorFetch` stands in for fetch; callbacks go to `deliver`, not HTTP.
 * No real money moves. Never logs payloads or credentials.
 */

import { validate } from "./validation.ts";

type Json = Record<string, any>;

// Safaricom publishes this sandbox Lipa na M-Pesa value on the Daraja portal; it is not a secret.
const PUBLIC_SANDBOX_LNM_VALUE = "bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919";
export const SANDBOX_PASSKEY = PUBLIC_SANDBOX_LNM_VALUE;
export const STARTING_WALLET = 10_000;
export const STARTING_FLOAT = 1_000_000;
export const SCENARIO_HEADER = "X-Daraja-Sim-Scenario";
const PROCESSING = "PROCESSING";
const MAX_BODY_BYTES = 1_000_000;
const OK_DESC = "The service request is processed successfully.";
const SHORT: [number, string] = [1, "The balance is insufficient for the transaction."];

/** name -> [STK ResultCode, ResultDesc, callbacks posted]. Mirrors shared/fixtures/scenarios.json. */
export const OUTCOMES: Record<string, [number | null, string | null, number]> = {
  success: [0, OK_DESC, 1],
  cancelled: [1032, "Request cancelled by user", 1],
  unreachable: [1037, "DS timeout user cannot be reached", 1],
  wrong_pin: [2001, "The initiator information is invalid.", 1],
  insufficient_funds: [...SHORT, 1],
  duplicate_callback: [0, OK_DESC, 2],
  no_callback: [0, OK_DESC, 0],
  queue_timeout: [null, null, 0], // async APIs only; they post the timeout body once
};
export const MAGIC_PHONES: Record<string, string> = {
  "254700001032": "cancelled", "254700001037": "unreachable", "254700002001": "wrong_pin",
  "254700000001": "insufficient_funds", "254700000002": "duplicate_callback",
  "254700000003": "no_callback", "254700000004": "queue_timeout",
};

/** A Daraja-shaped error; HTTP_STATUS maps its code to a status. */
export class SimError extends Error {
  override name = "SimError";
  readonly code: string;
  readonly body: Json;
  constructor(code: string, message: string) {
    super(message);
    this.code = code;
    this.body = { requestId: hex(20), errorCode: code, errorMessage: message };
  }
}

// "" is a bad consumer key (Daraja replies 400 with an empty body).
export const HTTP_STATUS: Record<string, number> = { "": 400, "400.002.02": 400, "404.001.03": 401, "404.001.01": 404, "500.001.1001": 500 };

const bad = (message: string) => new SimError("400.002.02", `Bad Request - ${message}`);
const has = (o: Json, k: string) => Object.hasOwn(o, k);
const own = (table: Json, k: string) => Object.hasOwn(table, k);
const hex = (n: number) => Array.from(crypto.getRandomValues(new Uint8Array(Math.ceil(n / 2))),
  (b) => b.toString(16).padStart(2, "0")).join("").slice(0, n);
const uuid = () => crypto.randomUUID();
const money = (n: number) => n.toFixed(2);

export interface Rule { phone: string; outcome: string; delay?: number | null }

/** Validate a scenario file's parsed JSON; throws naming the bad rule. */
export function parseScenarios(data: unknown): Rule[] {
  const d = data as Json;
  if (!d || typeof d !== "object" || Array.isArray(d) || Object.keys(d).join() !== "rules" || !Array.isArray(d.rules)) {
    throw new Error('scenario file must be {"rules": [...]}');
  }
  d.rules.forEach((rule: any, i: number) => {
    const keys = rule && typeof rule === "object" && !Array.isArray(rule) ? Object.keys(rule) : [];
    const ok = has(rule ?? {}, "phone") && has(rule ?? {}, "outcome") && keys.every((k) => ["phone", "outcome", "delay"].includes(k))
      && typeof rule.phone === "string" && /^254[17]\d{8}$/.test(rule.phone) && typeof rule.outcome === "string"
      && own(OUTCOMES, rule.outcome)
      && (rule.delay == null || (typeof rule.delay === "number" && Number.isFinite(rule.delay) && rule.delay >= 0));
    if (!ok) {
      throw new Error(`rule ${i} is invalid: needs phone 2547XXXXXXXX, outcome one of ${Object.keys(OUTCOMES).join(", ")}, optional delay >= 0`);
    }
  });
  return d.rules;
}

/** EAT (UTC+3) parts of a ms timestamp. */
function eat(ms: number) {
  const t = new Date(ms + 3 * 3600_000);
  const p = (n: number) => String(n).padStart(2, "0");
  return { y: String(t.getUTCFullYear()), mo: p(t.getUTCMonth() + 1), d: p(t.getUTCDate()),
    h: p(t.getUTCHours()), mi: p(t.getUTCMinutes()), s: p(t.getUTCSeconds()) };
}
const stamp = (ms: number) => { const e = eat(ms); return e.y + e.mo + e.d + e.h + e.mi + e.s; };

/** An amount validation already accepted as whole ("100", 100 or "100.0"). */
function whole(value: unknown): number {
  const n = typeof value === "number" ? value : typeof value === "string" && value.trim() ? Number(value) : NaN;
  if (!Number.isFinite(n)) throw bad(`Amount is not numeric: ${JSON.stringify(value)}`);
  return Math.trunc(n);
}

// Required fields for paths shared validation does not cover.
const SIM_REQUIRED: Record<string, string[]> = {
  pull: ["ShortCode", "StartDate", "EndDate", "OffSetValue"],
  b2b_express: ["primaryShortCode", "receiverShortCode", "amount", "paymentRef", "callbackUrl", "partnerName", "RequestRefID"],
  optin: ["shortcode", "email", "officialContact", "sendReminders", "callbackurl"],
  "single-invoicing": ["externalReference", "billedFullName", "billedPhoneNumber", "billedPeriod", "invoiceName",
    "dueDate", "accountReference", "amount"],
  "cancel-single-invoice": ["externalReference"],
};

function need(api: string, body: Json): void {
  for (const f of SIM_REQUIRED[api]) {
    if (body[f] === undefined || body[f] === null || body[f] === "") throw bad(`Missing required field ${f}`);
    if (typeof body[f] === "object") throw bad(`${f} must be a single value`);
  }
}

/** Daraja's rules, except callbacks may be any URL here (they never leave the process). */
function check(api: string, body: Json): void {
  let found: string[];
  try {
    found = validate(api, body);
  } catch {
    throw bad("A field has a value of the wrong type");
  }
  const problems = found.filter((p) => !p.split(" ", 1)[0].endsWith("URL"));
  if (problems.length) throw bad(problems.join("; "));
}

/** A 1x1 PNG: real QR rendering is out of scope; it decodes and saves like Daraja's. */
export const QR_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";

interface Txn { from: string; to: string; amount: number; time: number; reversed: boolean; reversal: boolean; c2b?: boolean; bill_ref?: string }
type Settled = [url: string, payload: Json];

export class World {
  readonly tokenTtl: number;
  readonly clock: () => number;
  readonly scenarios: Rule[];
  // No prototype: party IDs come from request text, so "__proto__" must stay an ordinary key.
  customers: Record<string, { balance: number }> = Object.create(null);
  shortcodes: Record<string, { passkey: string | null; balance: number }> =
    Object.assign(Object.create(null), { "174379": { passkey: SANDBOX_PASSKEY, balance: STARTING_FLOAT } });
  tokens = new Map<string, number>();
  receipts = new Set<string>();
  stk = new Map<string, Json>();
  txns = new Map<string, Txn>();
  byOcid = new Map<string, string>();
  jobs = new Map<string, Json>();
  c2bUrls = new Map<string, string>();
  invoices = new Set<string>();

  /** tokenTtl in seconds; clock returns ms. */
  constructor(o: { tokenTtl?: number; clock?: () => number; scenarios?: Rule[] } = {}) {
    this.tokenTtl = o.tokenTtl ?? 3599;
    this.clock = o.clock ?? Date.now;
    this.scenarios = o.scenarios ?? [];
  }

  // ---------------------------------------------------------------- auth
  issueToken(authorization: string | null): Json {
    let key = "", secret = "";
    try {
      [key, secret = ""] = atob((authorization ?? "").replace(/^Basic /, "")).split(/:(.*)/s);
    } catch { /* not base64: rejected below */ }
    if (!key || !secret) throw new SimError("", "");
    const now = this.clock();
    for (const [t, exp] of this.tokens) if (exp <= now) this.tokens.delete(t);
    const token = hex(32);
    this.tokens.set(token, now + this.tokenTtl * 1000);
    return { access_token: token, expires_in: String(this.tokenTtl) };
  }

  checkToken(authorization: string | null): void {
    const expiry = this.tokens.get((authorization ?? "").replace(/^Bearer /, ""));
    if (expiry === undefined || this.clock() >= expiry) throw new SimError("404.001.03", "Invalid Access Token");
  }

  // ---------------------------------------------------------------- world
  customer(phone: string) { return (this.customers[phone] ??= { balance: STARTING_WALLET }); }
  shortcode(code: string) { return (this.shortcodes[code] ??= { passkey: null, balance: STARTING_FLOAT }); }
  account(party: string) { return party.length === 12 && party.startsWith("254") ? this.customer(party) : this.shortcode(party); }

  /** Move money; undefined when the payer is short. */
  transfer(src: string, dst: string, amount: number, ocid?: string, reversal = false): string | undefined {
    const payer = this.account(src);
    if (payer.balance < amount) return undefined;
    payer.balance -= amount;
    this.account(dst).balance += amount;
    const receipt = this.newReceipt();
    this.txns.set(receipt, { from: src, to: dst, amount, time: this.clock(), reversed: false, reversal });
    if (ocid) this.byOcid.set(ocid, receipt);
    return receipt;
  }

  newReceipt(): string {
    const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
    for (;;) {
      const r = Array.from(crypto.getRandomValues(new Uint8Array(10)), (b, i) => chars[b % (i ? 36 : 26)]).join("");
      if (!this.receipts.has(r)) { this.receipts.add(r); return r; }
    }
  }

  private eatNow(): string { return stamp(this.clock()); }
  private eatDisplay(): string { const e = eat(this.clock()); return `${e.d}.${e.mo}.${e.y} ${e.h}:${e.mi}:${e.s}`; }

  /** Outcome and callback delay (seconds): header, then scenario file rule, then magic phone, then success. */
  pick(phone: string, header?: string | null): [string, number | null] {
    if (header != null) {
      if (!own(OUTCOMES, header)) throw bad(`Unknown scenario ${header}`);
      return [header, null];
    }
    const rule = this.scenarios.find((r) => r.phone === phone);
    if (rule) return [rule.outcome, rule.delay ?? null];
    return [own(MAGIC_PHONES, phone) ? MAGIC_PHONES[phone] : "success", null];
  }

  /** pick() for APIs with no QueueTimeOutURL (STK, Ratiba, B2B Express). */
  private pickSync(phone: string, header?: string | null): [string, number | null] {
    const picked = this.pick(phone, header);
    if (picked[0] === "queue_timeout") throw bad("Scenario queue_timeout applies only to APIs with a QueueTimeOutURL");
    return picked;
  }

  // ---------------------------------------------------------------- STK
  stkPush(body: Json, scenario?: string | null): Json {
    check("stk", body);
    const code = String(body.BusinessShortCode);
    const sc = own(this.shortcodes, code) ? this.shortcodes[code] : undefined;
    if (!sc?.passkey) throw bad(`Invalid BusinessShortCode ${code}`);
    if (body.Password !== btoa(code + sc.passkey + String(body.Timestamp))) throw bad("Invalid Password");
    const [outcome, delay] = this.pickSync(String(body.PhoneNumber), scenario);
    const e = eat(this.clock());
    const checkout = `ws_CO_${e.d}${e.mo}${e.y}${e.h}${e.mi}${e.s}${hex(9)}`;
    const merchant = `${hex(5)}-${hex(8)}-1`;
    this.stk.set(checkout, { merchant, status: PROCESSING, amount: whole(body.Amount), phone: String(body.PhoneNumber),
      shortcode: code, outcome, delay });
    const msg = "Success. Request accepted for processing";
    return { MerchantRequestID: merchant, CheckoutRequestID: checkout, ResponseCode: "0", ResponseDescription: msg, CustomerMessage: msg };
  }

  /** Decide the outcome once (moving money) and return the callback payload. */
  settleStk(checkout: string): Json {
    const req = this.stk.get(checkout)!;
    if (req.callback) return req.callback; // settled already: never move money twice
    const cb: Json = { MerchantRequestID: req.merchant, CheckoutRequestID: checkout };
    const [code, desc] = OUTCOMES[req.outcome];
    let receipt: string | undefined;
    if (code !== 0) Object.assign(req, { status: String(code), desc });
    else if (this.customer(req.phone).balance >= req.amount && (receipt = this.transfer(req.phone, req.shortcode, req.amount))) {
      Object.assign(req, { status: "0", desc: OK_DESC, receipt });
      cb.CallbackMetadata = { Item: [
        { Name: "Amount", Value: req.amount },
        { Name: "MpesaReceiptNumber", Value: receipt },
        { Name: "TransactionDate", Value: Number(this.eatNow()) },
        { Name: "PhoneNumber", Value: Number(req.phone) },
      ] };
    } else Object.assign(req, { status: "1", desc: SHORT[1] });
    Object.assign(cb, { ResultCode: Number(req.status), ResultDesc: req.desc });
    req.callback = { Body: { stkCallback: cb } };
    return req.callback;
  }

  stkQuery(body: Json): Json {
    const req = this.stk.get(String(body.CheckoutRequestID));
    if (!req) throw bad("Invalid CheckoutRequestID");
    if (req.status === PROCESSING) throw new SimError("500.001.1001", "The transaction is being processed");
    return { ResponseCode: "0", ResponseDescription: "The service request has been accepted successsfully",
      MerchantRequestID: req.merchant, CheckoutRequestID: body.CheckoutRequestID, ResultCode: req.status, ResultDesc: req.desc };
  }

  // ---------------------------------------------------------------- async Result APIs
  /** B2C, B2Pochi, B2B, tax, reversal, balance, status: accept now, Result later. */
  asyncRequest(api: string, body: Json, scenario?: string | null): Json {
    check(api, body);
    const phone = api === "b2c" || api === "b2pochi" ? String(body.PartyB) : "";
    const [outcome, delay] = this.pick(phone, scenario);
    const ocid = String(body.OriginatorConversationID || uuid());
    const conv = `AG_${this.eatNow().slice(0, 8)}_${hex(20)}`;
    this.jobs.set(conv, { api, body, outcome, delay, ocid });
    return { ConversationID: conv, OriginatorConversationID: ocid, ResponseCode: "0",
      ResponseDescription: "Accept the service request successfully." };
  }

  /** Decide once (moving money); returns [callback URL, payload]. Repeats reuse it. */
  settleAsync(conv: string): Settled {
    const job = this.jobs.get(conv)!;
    job.callback ??= this.settleJob(conv, job);
    return job.callback;
  }

  private settleJob(conv: string, job: Json): Settled {
    const { body, outcome } = job;
    const res: Json = { ResultType: 0, OriginatorConversationID: job.ocid, ConversationID: conv };
    if (outcome === "queue_timeout") { // moves nothing; caller must query before any retry
      Object.assign(res, { ResultType: 1, ResultCode: 1019, ResultDesc: "Transaction expired before being processed.", TransactionID: "" });
      return [body.QueueTimeOutURL, { Result: res }];
    }
    let [code, desc]: [number | string, string] = [OUTCOMES[outcome][0]!, OUTCOMES[outcome][1]!];
    let receipt: string | undefined;
    let params: [string, unknown][] = [];
    if (code === 0) [code, desc, receipt, params] = this.run(job.api, body, job.ocid);
    Object.assign(res, { ResultCode: code, ResultDesc: desc, TransactionID: receipt ?? (code === 0 ? this.newReceipt() : "") });
    if (params.length) res.ResultParameters = { ResultParameter: params.map(([Key, Value]) => ({ Key, Value })) };
    return [body.ResultURL, { Result: res }];
  }

  private pay(src: string, dst: string, amount: number, ocid: string, reversal = false): [string | undefined, number, string] {
    const receipt = this.transfer(src, dst, amount, ocid, reversal);
    return receipt ? [receipt, 0, OK_DESC] : [undefined, ...SHORT];
  }

  private run(api: string, body: Json, ocid: string): [number | string, string, string | undefined, [string, unknown][]] {
    if (api === "b2c" || api === "b2pochi") {
      const phone = String(body.PartyB), amount = whole(body.Amount);
      const [receipt, code, desc] = this.pay(String(body.PartyA), phone, amount, ocid);
      return [code, desc, receipt, receipt ? [
        ["TransactionAmount", amount], ["TransactionReceipt", receipt],
        ["ReceiverPartyPublicName", `${phone} - Simulated Customer`], ["TransactionCompletedDateTime", this.eatDisplay()],
        ["B2CUtilityAccountAvailableFunds", this.shortcode(String(body.PartyA)).balance]] : []];
    }
    if (api === "b2b" || api === "tax") {
      const dst = String(body.PartyB), amount = whole(body.Amount);
      const [receipt, code, desc] = this.pay(String(body.PartyA), dst, amount, ocid);
      return [code, desc, receipt, receipt ? [
        ["Amount", amount], ["TransCompletedTime", this.eatNow()],
        ["ReceiverPartyPublicName", `${dst} - Simulated Business`], ["BillReferenceNumber", body.AccountReference ?? ""]] : []];
    }
    if (api === "reversal") {
      const txn = this.txns.get(String(body.TransactionID));
      if (!txn || txn.reversed || txn.reversal) return ["R000002", "The OriginalTransactionID is invalid.", undefined, []];
      const [receipt, code, desc] = this.pay(txn.to, txn.from, txn.amount, ocid, true);
      if (receipt) txn.reversed = true;
      return [code, desc, receipt, receipt ? [
        ["Amount", txn.amount], ["OriginalTransactionID", body.TransactionID], ["TransCompletedTime", this.eatNow()],
        ["CreditPartyPublicName", txn.from], ["DebitPartyPublicName", txn.to]] : []];
    }
    if (api === "balance") {
      const bal = money(this.shortcode(String(body.PartyA)).balance);
      const accounts = ([["Working Account", "0.00"], ["Utility Account", bal], ["Charges Paid Account", "0.00"]] as const)
        .map(([n, a]) => `${n}|KES|${a}|${a}|0.00|0.00`).join("&");
      return [0, OK_DESC, undefined, [["AccountBalance", accounts], ["BOCompletedTime", this.eatNow()]]];
    }
    // status
    const receipt = String(body.TransactionID ?? "") || this.byOcid.get(String(body.OriginalConversationID));
    const txn = receipt ? this.txns.get(receipt) : undefined;
    if (!txn) return [25, "Invalid request parameters: transaction not found.", undefined, []];
    const done = Number(stamp(txn.time));
    return [0, OK_DESC, receipt, [
      ["ReceiptNo", receipt], ["Amount", txn.amount], ["DebitPartyName", txn.from], ["CreditPartyName", txn.to],
      ["TransactionStatus", txn.reversed ? "Reversed" : "Completed"], ["FinalisedTime", done], ["InitiatedTime", done]]];
  }

  // ---------------------------------------------------------------- C2B and pull
  c2bRegister(body: Json): Json {
    check("c2b_register", body);
    this.c2bUrls.set(String(body.ShortCode), body.ConfirmationURL);
    return { OriginatorCoversationID: hex(32), ResponseCode: "0", ResponseDescription: "Success" };
  }

  /** Pay the shortcode from the customer; returns the reply and the Confirmation to deliver, if registered. */
  c2bSimulate(body: Json): [Json, Settled | undefined] {
    check("c2b_simulate", body);
    const code = String(body.ShortCode), phone = String(body.Msisdn), amount = whole(body.Amount);
    const receipt = this.transfer(phone, code, amount);
    if (!receipt) throw bad(SHORT[1]);
    Object.assign(this.txns.get(receipt)!, { bill_ref: body.BillRefNumber || "", c2b: true });
    const url = this.c2bUrls.get(code);
    const confirm: Settled | undefined = url === undefined ? undefined : [url, {
      TransactionType: body.CommandID === "CustomerPayBillOnline" ? "Pay Bill" : "Buy Goods",
      TransID: receipt, TransTime: this.eatNow(), TransAmount: money(amount), BusinessShortCode: code,
      BillRefNumber: body.BillRefNumber || "", InvoiceNumber: "", OrgAccountBalance: money(this.shortcode(code).balance),
      ThirdPartyTransID: "", MSISDN: phone, FirstName: "Simulated" }];
    return [{ OriginatorCoversationID: hex(32), ResponseCode: "0", ResponseDescription: "Accept the service request successfully." }, confirm];
  }

  pull(body: Json): Json {
    need("pull", body);
    const parse = (v: unknown) => {
      const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(String(v));
      const t = m ? Date.parse(`${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:${m[6]}+03:00`) : NaN;
      if (Number.isNaN(t)) throw bad("StartDate and EndDate must be 'YYYY-MM-DD HH:MM:SS'");
      return t;
    };
    const start = parse(body.StartDate), end = parse(body.EndDate), code = String(body.ShortCode);
    const offset = Number(body.OffSetValue || 0);
    if (!Number.isInteger(offset)) throw bad("OffSetValue must be a whole number");
    const rows = [...this.txns].filter(([, t]) => t.c2b && t.to === code && start <= t.time && t.time <= end).map(([r, t]) => {
      const e = eat(t.time);
      return { transactionId: r, trxDate: `${e.y}-${e.mo}-${e.d}T${e.h}:${e.mi}:${e.s}+03:00`, msisdn: Number(t.from),
        sender: "MPESA", transactiontype: "c2b-pay-bill-debit", billreference: t.bill_ref, amount: money(t.amount),
        organizationname: "Simulated" };
    });
    return { ResponseRefID: hex(32), ResponseCode: "1000", ResponseMessage: "Success", Response: [rows.slice(offset, offset + 1000)] };
  }

  // ---------------------------------------------------------------- QR, Ratiba, B2B Express, Bill Manager
  qr(body: Json): Json {
    check("qr", body);
    return { ResponseCode: "00", RequestID: hex(32), ResponseDescription: OK_DESC, QRCode: QR_PNG };
  }

  /** Accept a standing order; returns the reply and [outcome, delay, callback builder]. */
  ratiba(body: Json, scenario?: string | null): [Json, [string, number | null, () => Json]] {
    check("ratiba", body);
    const [outcome, delay] = this.pickSync(String(body.PartyA), scenario);
    const ref = hex(32);
    const [code, desc] = OUTCOMES[outcome];
    const callback = () => ({
      responseHeader: { responseRefID: ref, requestRefID: hex(32), responseCode: String(code), responseDescription: desc },
      responseBody: { responseData: [{ name: "TransactionID", value: code === 0 ? this.newReceipt() : "" }, { name: "responseRefID", value: ref }] },
    });
    const accepted = "Request accepted for processing";
    return [{ ResponseHeader: { responseRefID: ref, responseCode: "200", responseDescription: accepted },
      ResponseBody: { responseDescription: accepted, responseCode: "200" } }, [outcome, delay, callback]];
  }

  b2bExpress(body: Json, scenario?: string | null): [Json, [string, number | null, () => Json]] {
    need("b2b_express", body);
    const [outcome, delay] = this.pickSync("", scenario);
    const amount = whole(body.amount);
    let settled: Json | undefined;
    const callback = () => {
      if (settled) return settled; // never move money twice
      let [code, desc]: [number, string] = [OUTCOMES[outcome][0]!, OUTCOMES[outcome][1]!];
      let receipt: string | undefined;
      if (code === 0) [receipt, code, desc] = this.pay(String(body.primaryShortCode), String(body.receiverShortCode), amount, String(body.RequestRefID));
      return (settled = { resultCode: String(code), resultDesc: desc, amount, requestId: body.RequestRefID, resultType: "0",
        conversationID: hex(32), transactionId: receipt ?? "", status: code === 0 ? "SUCCESS" : "FAILED" });
    };
    return [{ code: "0", status: "USSD Initiated Successfully" }, [outcome, delay, callback]];
  }

  billManager(action: string, body: Json): Json {
    need(action, body);
    const ok = { rescode: "200", resmsg: "Success" };
    if (action === "optin") return { ...ok, app_key: hex(16) };
    if (action === "single-invoicing") whole(body.amount);
    const ref = String(body.externalReference);
    if (action === "single-invoicing") {
      this.invoices.add(ref);
      return { ...ok, Status_Message: "Invoice sent successfully" };
    }
    if (!this.invoices.delete(ref)) return { rescode: "400", resmsg: `Invoice ${ref} not found` };
    return { ...ok, Status_Message: "Invoice cancelled successfully" };
  }
}

const ASYNC_PATHS: Record<string, string> = {
  "/mpesa/b2c/v3/paymentrequest": "b2c", "/mpesa/b2pochi/v1/paymentrequest": "b2pochi",
  "/mpesa/b2b/v1/paymentrequest": "b2b", "/mpesa/b2b/v1/remittax": "tax",
  "/mpesa/reversal/v1/request": "reversal", "/mpesa/accountbalance/v1/query": "balance",
  "/mpesa/transactionstatus/v1/query": "status",
};

/** Receives each simulated callback; `timeout` is true for a QueueTimeOutURL post. */
export type Deliver = (payload: Json, options: { timeout?: boolean }) => unknown;

/**
 * A fetch that answers Daraja paths from `world` and, after the delay, calls `deliver` with each callback
 * (as many times as the scenario posts; 0 still settles). callbackDelayMs defaults to 2000.
 */
export function simulatorFetch(world: World, deliver: Deliver, options: { callbackDelayMs?: number } = {}): typeof fetch {
  const defaultMs = options.callbackDelayMs ?? 2000;

  const later = (delay: number | null, count: number, settle: () => Settled | Json, timeout = () => false) => {
    const timer = setTimeout(async () => {
      try {
        const out = settle();
        const payload = Array.isArray(out) ? out[1] : out;
        for (let i = 0; i < count; i++) await deliver(payload, { timeout: timeout() });
      } catch { /* a failing receiver must not crash the timer; never log the payload */ }
    }, delay === null ? defaultMs : delay * 1000);
    (timer as { unref?: () => void }).unref?.();
  };

  const route = (path: string, body: Json, scenario: string | null): Json => {
    const w = world;
    if (path === "/mpesa/stkpush/v1/processrequest") {
      const reply = w.stkPush(body, scenario);
      const req = w.stk.get(reply.CheckoutRequestID)!;
      later(req.delay, OUTCOMES[req.outcome][2], () => w.settleStk(reply.CheckoutRequestID));
      return reply;
    }
    if (path === "/mpesa/stkpushquery/v1/query") return w.stkQuery(body);
    if (own(ASYNC_PATHS, path)) {
      const reply = w.asyncRequest(ASYNC_PATHS[path], body, scenario);
      const job = w.jobs.get(reply.ConversationID)!;
      const queued = job.outcome === "queue_timeout";
      later(job.delay, queued ? 1 : OUTCOMES[job.outcome][2], () => w.settleAsync(reply.ConversationID), () => queued);
      return reply;
    }
    if (path === "/mpesa/c2b/v2/registerurl") return w.c2bRegister(body);
    if (path === "/mpesa/c2b/v2/simulate") {
      const [reply, confirm] = w.c2bSimulate(body);
      if (confirm) later(null, 1, () => confirm);
      return reply;
    }
    if (path === "/pulltransactions/v1/query") return w.pull(body);
    if (path === "/mpesa/qrcode/v1/generate") return w.qr(body);
    if (path === "/standingorder/v1/createStandingOrderExternal" || path === "/v1/ussdpush/get-msisdn") {
      const [reply, [outcome, delay, callback]] = path.startsWith("/standing") ? w.ratiba(body, scenario) : w.b2bExpress(body, scenario);
      later(delay, OUTCOMES[outcome][2], callback);
      return reply;
    }
    if (path.startsWith("/v1/billmanager-invoice/")) {
      const action = path.slice(path.lastIndexOf("/") + 1);
      if (["optin", "single-invoicing", "cancel-single-invoice"].includes(action)) return w.billManager(action, body);
    }
    throw new SimError("404.001.01", `Not simulated: ${path}`);
  };

  const reply = (status: number, body?: Json) =>
    new Response(body ? JSON.stringify(body) : "", { status, headers: { "Content-Type": "application/json" } });

  return (async (input: string | URL | Request, init: RequestInit = {}) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    const headers = new Headers(init.headers);
    const method = (init.method ?? "GET").toUpperCase();
    try {
      if (method === "GET") {
        if (url.pathname === "/oauth/v1/generate") return reply(200, world.issueToken(headers.get("Authorization")));
        return reply(404, { errorCode: "404.001.01", errorMessage: `Not simulated yet: ${url.pathname}` });
      }
      world.checkToken(headers.get("Authorization"));
      const text = typeof init.body === "string" ? init.body : init.body == null ? "" : null;
      if (text === null) throw bad("Body must be a JSON string");
      if (new TextEncoder().encode(text).length > MAX_BODY_BYTES) throw bad("Body too large");
      let body: unknown;
      try { body = JSON.parse(text || "{}"); } catch { throw bad("Invalid JSON"); }
      if (!body || typeof body !== "object" || Array.isArray(body)) throw bad("Body must be a JSON object");
      return reply(200, route(url.pathname, body as Json, headers.get(SCENARIO_HEADER)));
    } catch (exc) {
      if (!(exc instanceof SimError)) throw exc;
      return reply(own(HTTP_STATUS, exc.code) ? HTTP_STATUS[exc.code] : 400, exc.code ? exc.body : undefined);
    }
  }) as typeof fetch;
}
