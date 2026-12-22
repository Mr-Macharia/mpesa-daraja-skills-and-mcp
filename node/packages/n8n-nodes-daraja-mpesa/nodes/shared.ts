/**
 * Pieces both nodes share: a Daraja client from the credential, and a Store kept in the
 * workflow's static data so idempotency keys and callback results outlive one execution.
 */

import type { IDataObject, IHttpRequestOptions } from "n8n-workflow";
import type { Daraja, Parsed, RequestRecord, ReserveOptions, Status, Store } from "mpesa-daraja";

// mpesa-daraja is ESM and n8n loads nodes with require(), so it is imported dynamically.
export const lib = () => import("mpesa-daraja");

const OPEN: Status[] = ["ACCEPTED", "UNKNOWN", "SENDING"];
const WAITING: Status[] = ["SENDING", "ACCEPTED"];
const MAX_RESULTS = 500;

interface Data {
  requests: Record<string, RequestRecord>;
  index: Record<string, string>;
  results: { id: string; status: Status; parsed: Parsed }[];
}

/**
 * n8n saves static data only for production (active-workflow) executions, at the end of each
 * execution. Manual test runs start empty every time.
 */
export class StaticDataStore implements Store {
  private d: Data;
  /**
   * claim(key) claims a key outside n8n (the optional Redis store) and returns false when another
   * execution already holds it. Without it, keys are claimed in this execution's static data only.
   */
  constructor(staticData: IDataObject, private claim?: (key: string) => Promise<boolean>) {
    staticData.mpesa ??= { requests: {}, index: {}, results: [] };
    this.d = staticData.mpesa as unknown as Data;
  }

  async getRequest(keyOrId: string) {
    const rec = this.d.requests[keyOrId] ?? this.d.requests[this.d.index[keyOrId] ?? ""];
    return rec && structuredClone(rec);
  }

  /**
   * Claim a key for one send (same rules as MemoryStore). Without claim it is safe within one execution
   * only: parallel executions each hold their own copy of static data, and n8n saves static data only when
   * an execution ends, so a crash mid-execution loses the reservation (README Limits). With claim, each
   * attempt (key#1, key#2 after a FAILED re-send) is claimed outside n8n before the send; a lost claim
   * returns UNKNOWN so nothing is sent, and a claim error is thrown so nothing is sent.
   */
  async reserve(key: string, kind: string, opts: ReserveOptions = {}): Promise<RequestRecord | undefined> {
    const { checkBudgets } = await lib(); // loaded before the check: no await between check and write
    let prev = this.d.requests[key];
    if (prev && prev.status !== "FAILED") return structuredClone(prev);
    if (this.claim) {
      checkBudgets(Object.values(this.d.requests), kind, opts, Date.now() / 1000); // refuse before claiming
      const attempt = (prev?.attempts ?? 0) + 1;
      if (!(await this.claim(`${key}#${attempt}`))) return { key, kind, status: "UNKNOWN", response: {}, ids: [] };
      prev = this.d.requests[key]; // another item in this execution may have reserved it during the await
      if (prev && prev.status !== "FAILED") return structuredClone(prev);
    }
    const now = Date.now() / 1000;
    checkBudgets(Object.values(this.d.requests), kind, opts, now);
    for (const id of prev?.ids ?? []) if (this.d.index[id] === key) delete this.d.index[id];
    this.d.requests[key] = { key, kind, status: "SENDING", response: {}, ids: [],
      amount: opts.amount ?? null, recipient: opts.recipient ?? null, attempts: (prev?.attempts ?? 0) + 1, createdAt: now };
    return undefined;
  }

  /** Spend from saved executions counts; parallel executions hold separate copies and miss each other (README Limits). */
  async spent(now = Date.now() / 1000) {
    return (await lib()).spentIn(Object.values(this.d.requests), now);
  }

  async ledger(filter: { since?: number; until?: number; kind?: string } = {}) {
    return (await lib()).ledgerRows(Object.values(this.d.requests), filter);
  }

  async saveRequest(record: RequestRecord) {
    const prev = this.d.requests[record.key];
    const ids = [...new Set([...(prev?.ids ?? []), ...record.ids.filter(Boolean)])];
    // Only a request still waiting takes the new status: a callback that arrived first keeps its result.
    const status = prev && !WAITING.includes(prev.status) ? prev.status : record.status;
    this.d.requests[record.key] = structuredClone({ ...record, status, ids, attempts: prev?.attempts ?? record.attempts ?? 1,
      amount: record.amount ?? prev?.amount ?? null, recipient: record.recipient ?? prev?.recipient ?? null,
      fee: record.fee ?? prev?.fee ?? null, createdAt: prev?.createdAt ?? Date.now() / 1000 });
    // A callback that arrived before this reply was saved could not find the request then.
    // Only this reply's IDs: an earlier attempt's result must not settle a re-sent key.
    const early = await this.latestResult(record.ids.filter(Boolean));
    const saved = this.d.requests[record.key];
    if (early && OPEN.includes(saved.status)) saved.status = early.status;
    for (const id of ids) this.d.index[id] = record.key;
  }

  async addResult(correlationIds: string[], status: Status, parsed: Parsed) {
    for (const id of new Set(correlationIds.filter(Boolean))) {
      this.d.results.push({ id, status, parsed: structuredClone(parsed) });
      const rec = this.d.requests[this.d.index[id] ?? ""];
      if (rec && OPEN.includes(rec.status)) rec.status = status;
    }
    this.d.results.splice(0, Math.max(0, this.d.results.length - MAX_RESULTS));
  }

  async latestResult(ids: string[]) {
    const wanted = new Set(ids.filter(Boolean));
    for (let i = this.d.results.length - 1; i >= 0; i--) {
      const r = this.d.results[i];
      if (wanted.has(r.id)) return { status: r.status, parsed: structuredClone(r.parsed) };
    }
    return undefined;
  }
}

/** Claims key in the Redis REST store with SET NX. Errors name the store, never the token. */
export function redisClaim(http: (o: IHttpRequestOptions) => Promise<any>, creds: IDataObject, prefix: string) {
  const text = (v: unknown) => (typeof v === "string" ? v.trim() : "");
  const url = text(creds.idempotencyStoreUrl);
  const token = text(creds.idempotencyStoreToken);
  if (!url.startsWith("https://")) throw new Error("Idempotency store REST URL must start with https://. Nothing was sent.");
  if (!token) throw new Error("Idempotency store token is missing. Nothing was sent.");
  return async (key: string) => {
    const res: any = await http({ method: "POST", url, json: true, headers: { Authorization: `Bearer ${token}` },
      body: ["SET", `${prefix}${key}`, "1", "NX"] })
      .catch((exc?: { httpCode?: string; statusCode?: number }) => ({ failed: true, code: exc?.httpCode ?? exc?.statusCode }));
    if (res?.failed) throw new Error(`Idempotency store error${res.code ? ` (HTTP ${res.code})` : ""}: could not claim '${key}'. Nothing was sent.`);
    if (res?.result === "OK") return true;
    if (res && "result" in res && res.result === null) return false;
    throw new Error(`Idempotency store error: unexpected reply claiming '${key}'. Nothing was sent.`);
  };
}

/** useThreshold: only with an idempotency store, so a crash or parallel run cannot pay twice, and only where the node opts in. */
export async function client(creds: IDataObject, store: Store, approved = false, useThreshold = false): Promise<Daraja> {
  const { Daraja } = await lib();
  const text = (k: string) => (typeof creds[k] === "string" && (creds[k] as string).trim()) || undefined;
  const kes = (k: string, label: string) => {
    const v = text(k);
    if (v !== undefined && !/^[0-9]+$/.test(v)) throw new Error(`${label} must be whole shillings, got '${v}'`);
    return v === undefined ? undefined : Number(v);
  };
  return new Daraja({
    env: creds.environment === "production" ? "production" : "sandbox",
    consumerKey: text("consumerKey") ?? "",
    consumerSecret: text("consumerSecret") ?? "",
    shortcode: text("shortcode"),
    passkey: text("passkey"),
    initiatorName: text("initiatorName"),
    securityCredential: text("securityCredential"),
    allowLiveMoneyMovement: creds.allowLiveMoneyMovement === true,
    readOnly: creds.readOnly === true,
    // Otherwise every payout needs Approved. Without a store that is because static data is saved only when an execution
    // ends, so a crash after a send loses the reservation and an automatic rerun could pay twice.
    approvalThreshold: useThreshold ? kes("approvalThreshold", "Approval Threshold") ?? 0 : 0,
    allowedRecipients: text("allowedRecipients")?.split(","),
    // Over budget is approved the same way, by the Approved field.
    dailyBudget: kes("dailyBudget", "Daily Budget"),
    monthlyBudget: kes("monthlyBudget", "Monthly Budget"),
    // n8n has no prompt mid-run: approval comes from the node's Approved field, e.g. after a Wait/approval step.
    approve: () => approved,
    store,
  });
}
