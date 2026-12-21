/**
 * Where sent requests (for idempotency) and received callbacks (results) are kept.
 *
 * MemoryStore is fine for tests and single-process scripts. In production, implement
 * Store on your database so a restart never forgets what was already paid.
 */

import { type Budgets, checkBudgets, counts, type Period, spentIn } from "./guardrails.ts";
import type { Parsed, ReconcileRecord } from "./helpers.ts";

/**
 * reserve() writes SENDING before a request leaves the process; the reply moves it on. Only FAILED may be
 * re-sent under the same idempotency key: ACCEPTED, UNKNOWN and SENDING (a crash between send and save)
 * might still complete. Callers never see SENDING: it reads as UNKNOWN.
 */
export type Status = "ACCEPTED" | "SUCCESS" | "FAILED" | "UNKNOWN" | "SENDING";
export const OPEN_STATUSES: readonly Status[] = ["ACCEPTED", "UNKNOWN", "SENDING"];

/** Statuses a saved reply may overwrite. */
export const WAITING: readonly Status[] = ["SENDING", "ACCEPTED"];

export interface RequestRecord {
  key: string;
  kind: string;
  status: Status;
  response: Record<string, any>;
  ids: string[];
  /** Sends under this key: 1, plus one per FAILED re-send. Set by the store. */
  attempts?: number;
  /** Ledger: whole shillings, the payee, and the fee when Daraja reports one (nothing sets it yet). */
  amount?: number | null;
  recipient?: string | null;
  fee?: number | null;
  /** Unix seconds, set by the store. A FAILED key re-sent moves it to the new attempt's time. */
  createdAt?: number;
  updatedAt?: number;
}

/** listRequests filter. since is inclusive, until exclusive (Unix seconds). status UNKNOWN also matches SENDING. */
export interface RequestFilter {
  status?: string;
  kind?: string;
  since?: number;
  until?: number;
  limit?: number;
}

/** Payout guard decisions in the append-only approval log. over-budget: a human approved going over a budget. */
export type ApprovalDecision = "refused" | "approved" | "auto-approved" | "over-budget";
export const DECISIONS: readonly ApprovalDecision[] = ["refused", "approved", "auto-approved", "over-budget"];

export interface ApprovalRecord {
  /** Insertion order, set by the store. */
  id: number;
  key: string;
  /** The remote client's name; null outside the MCP server. */
  client: string | null;
  /** The text shown to the human (or the payout summary when no prompt was needed). */
  summary: string;
  decision: ApprovalDecision;
  /** Unix seconds, set by the store. */
  createdAt: number;
}

/** listApprovals filter. since inclusive, until exclusive (Unix seconds). */
export interface ApprovalFilter { since?: number; until?: number; key?: string; limit?: number }

export interface LedgerRow { kind: string; amount: number; fee: number | null; createdAt: number }

/** Budgeted payouts that count as spent, oldest first. since inclusive, until exclusive (Unix seconds). */
export function ledgerRows(records: Iterable<RequestRecord>, f: { since?: number; until?: number; kind?: string } = {}): LedgerRow[] {
  return [...records]
    .filter((r) => counts(r) && (f.kind === undefined || r.kind === f.kind) && (f.since === undefined || r.createdAt! >= f.since)
      && (f.until === undefined || r.createdAt! < f.until))
    .sort((a, b) => a.createdAt! - b.createdAt!)
    .map((r) => ({ kind: r.kind, amount: r.amount!, fee: r.fee ?? null, createdAt: r.createdAt! }));
}

export interface ReserveOptions {
  amount?: number | null;
  recipient?: string | null;
  /** Limits in KES. A send that would go over throws BudgetExceededError, unless covered by overBudgetOk. */
  budgets?: Budgets;
  overBudgetOk?: boolean | readonly Period[];
}

const LISTED = ["ACCEPTED", "SUCCESS", "FAILED", "UNKNOWN"];

/** Shared filter checks, so every Store rejects the same input. Returns the upper-cased status. */
export function checkFilter(filter: RequestFilter): string | undefined {
  const status = filter.status?.toUpperCase();
  if (status !== undefined && !LISTED.includes(status)) {
    throw new Error(`Unknown status ${JSON.stringify(filter.status)}; use ACCEPTED, SUCCESS, FAILED or UNKNOWN`);
  }
  const limit = filter.limit ?? 100;
  if (!Number.isInteger(limit) || limit < 1 || limit > 1000) throw new Error("limit must be between 1 and 1000");
  return status;
}

export interface Store {
  /** By idempotency key, or by any Daraja ID saved with the request. */
  getRequest(keyOrId: string): Promise<RequestRecord | undefined>;
  /**
   * Claim a key for one send, atomically: a new key is stored as SENDING, a FAILED key is re-armed to
   * SENDING with its earlier attempt's IDs unlinked (so their results and late callbacks never settle the
   * new attempt), and both return undefined (the caller may send). Any other key returns its record unchanged.
   * With opts.budgets, a new or FAILED key that would go over throws BudgetExceededError in the same atomic
   * step (use checkBudgets); duplicates are never checked. Stores that support budgets also implement spent.
   */
  reserve(key: string, kind: string, opts?: ReserveOptions): Promise<RequestRecord | undefined>;
  saveRequest(record: RequestRecord): Promise<void>;
  /** Record a result and move any matching open request to its final status. */
  addResult(correlationIds: string[], status: Status, parsed: Parsed): Promise<void>;
  /** The most recent result stored under any of these IDs. */
  latestResult(ids: string[]): Promise<{ status: Status; parsed: Parsed } | undefined>;
  /** Latest C2B or STK result per receipt received in [since, until). Daraja.reconcile needs it. */
  receipts?(filter?: { since?: number; until?: number }): Promise<ReconcileRecord[]>;
  /** Requests newest first, SENDING reported as UNKNOWN. Optional: Daraja.listRequests needs it. */
  listRequests?(filter: RequestFilter): Promise<RequestRecord[]>;
  /** Budgeted spend in the current EAT day and month. Required when budgets are set. */
  spent?(now?: number): Promise<Record<Period, number>>;
  /** Budgeted payouts that count as spent. Daraja.spend needs it. */
  ledger?(filter?: { since?: number; until?: number; kind?: string }): Promise<LedgerRow[]>;
  /** Append one approval-log entry. Never update or delete entries. guardPayout writes when present. */
  addApproval?(entry: { key: string; client: string | null; summary: string; decision: ApprovalDecision }): Promise<void>;
  /** Approval-log entries newest first. Daraja.listApprovals needs it. */
  listApprovals?(filter: ApprovalFilter): Promise<ApprovalRecord[]>;
}

/** Latest result per receipt (C2B transaction_id, STK receipt), in the order given (oldest first). */
export function receiptsOf(results: Iterable<{ status: Status; parsed: Parsed }>): ReconcileRecord[] {
  const latest = new Map<string, ReconcileRecord>();
  for (const { status, parsed } of results) {
    const receipt = parsed.kind === "c2b" ? parsed.transaction_id : parsed.kind === "stk" ? parsed.receipt : undefined;
    if (!receipt) continue;
    latest.delete(String(receipt));
    latest.set(String(receipt), { receipt: String(receipt), status, amount: parsed.amount });
  }
  return [...latest.values()];
}

export class MemoryStore implements Store {
  private requests = new Map<string, RequestRecord>();
  private index = new Map<string, string>();
  private results: { id: string; status: Status; parsed: Parsed; at: number }[] = [];
  private approvals: ApprovalRecord[] = [];

  async getRequest(keyOrId: string) {
    const rec = this.requests.get(keyOrId) ?? this.requests.get(this.index.get(keyOrId) ?? "");
    return rec && structuredClone(rec);
  }

  async reserve(key: string, kind: string, opts: ReserveOptions = {}) {
    // No await between the check and the write, so this is atomic on one event loop.
    const prev = this.requests.get(key);
    if (prev && prev.status !== "FAILED") return structuredClone(prev);
    const now = Date.now() / 1000;
    checkBudgets(this.requests.values(), kind, opts, now);
    for (const id of prev?.ids ?? []) if (this.index.get(id) === key) this.index.delete(id);
    // A re-sent FAILED key spends today's budget: createdAt moves to now, and earlier response/_ids are cleared.
    this.requests.set(key, { key, kind, status: "SENDING", response: {}, ids: [],
      amount: opts.amount ?? null, recipient: opts.recipient ?? null,
      attempts: (prev?.attempts ?? 0) + 1, createdAt: now, updatedAt: now });
    return undefined;
  }

  async spent(now = Date.now() / 1000) {
    return spentIn(this.requests.values(), now);
  }

  async ledger(filter: { since?: number; until?: number; kind?: string } = {}) {
    return ledgerRows(this.requests.values(), filter);
  }

  async saveRequest(record: RequestRecord) {
    const prev = this.requests.get(record.key);
    const ids = [...new Set([...(prev?.ids ?? []), ...record.ids.filter(Boolean)])];
    // Only a request still waiting takes the new status: a callback that arrived first keeps its result.
    const status = prev && !WAITING.includes(prev.status) ? prev.status : record.status;
    const now = Date.now() / 1000;
    this.requests.set(record.key, structuredClone({ ...record, status, ids, attempts: prev?.attempts ?? record.attempts ?? 1,
      amount: record.amount ?? prev?.amount ?? null, recipient: record.recipient ?? prev?.recipient ?? null,
      fee: record.fee ?? prev?.fee ?? null, createdAt: prev?.createdAt ?? now, updatedAt: now }));
    // A callback that arrived before this reply was saved could not find the request then.
    // Only this reply's IDs: an earlier attempt's result must not settle a re-sent key.
    const early = await this.latestResult(record.ids.filter(Boolean));
    const saved = this.requests.get(record.key)!;
    if (early && OPEN_STATUSES.includes(saved.status)) saved.status = early.status;
    for (const id of ids) this.index.set(id, record.key);
  }

  async addResult(correlationIds: string[], status: Status, parsed: Parsed) {
    for (const id of new Set(correlationIds.filter(Boolean))) {
      this.results.push({ id, status, parsed: structuredClone(parsed), at: Date.now() / 1000 });
      const rec = this.requests.get(this.index.get(id) ?? "");
      if (rec && OPEN_STATUSES.includes(rec.status)) rec.status = status;
    }
  }

  async latestResult(ids: string[]) {
    const wanted = new Set(ids.filter(Boolean));
    for (let i = this.results.length - 1; i >= 0; i--) {
      const r = this.results[i];
      if (wanted.has(r.id)) return { status: r.status, parsed: structuredClone(r.parsed) };
    }
    return undefined;
  }

  async receipts(filter: { since?: number; until?: number } = {}) {
    return receiptsOf(this.results.filter((r) => (filter.since === undefined || r.at >= filter.since)
      && (filter.until === undefined || r.at < filter.until)));
  }

  async listRequests(filter: RequestFilter = {}) {
    const status = checkFilter(filter);
    const { kind, since, until, limit = 100 } = filter;
    return [...this.requests.values()]
      .filter((r) => !status || r.status === status || (status === "UNKNOWN" && r.status === "SENDING"))
      .filter((r) => (kind === undefined || r.kind === kind) && (since === undefined || r.createdAt! >= since)
        && (until === undefined || r.createdAt! < until))
      .reverse() // Map keeps insertion order; a stable sort then breaks createdAt ties newest first
      .sort((a, b) => b.createdAt! - a.createdAt!)
      .slice(0, limit)
      .map((r) => structuredClone({ ...r, status: r.status === "SENDING" ? "UNKNOWN" : r.status }));
  }

  async addApproval(entry: { key: string; client: string | null; summary: string; decision: ApprovalDecision }) {
    if (!DECISIONS.includes(entry.decision)) throw new Error(`Unknown decision ${JSON.stringify(entry.decision)}`);
    const { key, client, summary, decision } = entry;
    this.approvals.push({ id: this.approvals.length + 1, key, client, summary, decision, createdAt: Date.now() / 1000 });
  }

  async listApprovals(filter: ApprovalFilter = {}) {
    const { since, until, key, limit = 100 } = filter;
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000) throw new Error("limit must be between 1 and 1000");
    return this.approvals
      .filter((a) => (key === undefined || a.key === key) && (since === undefined || a.createdAt >= since)
        && (until === undefined || a.createdAt < until))
      .reverse()
      .slice(0, limit)
      .map((a) => ({ ...a }));
  }
}
