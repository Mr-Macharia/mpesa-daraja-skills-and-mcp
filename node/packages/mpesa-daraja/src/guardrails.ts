/**
 * Checks before money moves. Same order and rules as the MCP server; both pass
 * shared/fixtures/guardrails.json.
 */

import { normalizePhone } from "./helpers.ts";
import type { ApprovalDecision, RequestRecord, ReserveOptions, Status, Store } from "./store.ts";

/** Asked for payouts above approvalThreshold, with a one-line summary. Return true to send. */
export type Approver = (summary: string) => boolean | Promise<boolean>;

export interface Guardrails {
  env: "sandbox" | "production" | "simulator";
  /** Production charges and payouts are refused unless this is true. */
  allowLiveMoneyMovement?: boolean;
  /** Refuse every call that moves money. */
  readOnly?: boolean;
  /** Payouts above this many shillings need `approve` to return true. */
  approvalThreshold?: number;
  /** Payouts may only go to these phones (any format) or shortcodes. */
  allowedRecipients?: string[];
  /** B2C, B2B and tax payouts per EAT day / month, in whole shillings (DARAJA_DAILY_BUDGET / DARAJA_MONTHLY_BUDGET). */
  dailyBudget?: number;
  monthlyBudget?: number;
  approve?: Approver;
}

/** The configured budgets, validated as whole shillings. */
export function budgets(g: Guardrails): Budgets | undefined {
  const out: Budgets = {};
  for (const [p, name, v] of [["daily", "dailyBudget", g.dailyBudget], ["monthly", "monthlyBudget", g.monthlyBudget]] as const) {
    if (v === undefined || v === null) continue;
    if (!Number.isInteger(v) || v < 0) throw new GuardrailError(`${name} must be whole shillings, got ${JSON.stringify(v)}`);
    out[p] = v;
  }
  return Object.keys(out).length ? out : undefined;
}

/** A guardrail refused the request. Nothing was sent. */
export class GuardrailError extends Error {
  override name = "GuardrailError";
}

// Money leaving the business that counts toward the daily/monthly budgets. Reversals, collections and
// Bill Manager never count. FAILED releases its amount. Same rules as mpesa_mcp/store.py.
export const BUDGET_KINDS: readonly string[] = ["b2c", "b2b", "tax"];
export const SPENDING: readonly Status[] = ["SENDING", "ACCEPTED", "UNKNOWN", "SUCCESS"];
const EAT_S = 3 * 3600;

export type Period = "daily" | "monthly";
export type Budgets = Partial<Record<Period, number>>;

/** A payout would go over DARAJA_DAILY_BUDGET or DARAJA_MONTHLY_BUDGET. Nothing was sent. */
export class BudgetExceededError extends GuardrailError {
  override name = "BudgetExceededError";
  readonly period: Period;
  readonly limit: number;
  readonly spent: number;
  readonly amount: number;
  constructor(period: Period, limit: number, spent: number, amount: number) {
    const kes = (n: number) => n.toLocaleString("en-KE");
    super(`KES ${kes(amount)} would take ${period === "daily" ? "today's" : "this month's"} spend to KES ${kes(spent + amount)}, ` +
      `over ${period === "daily" ? "DARAJA_DAILY_BUDGET" : "DARAJA_MONTHLY_BUDGET"} (KES ${kes(limit)}).`);
    [this.period, this.limit, this.spent, this.amount] = [period, limit, spent, amount];
  }
}

/** Start of the current EAT day and month, as Unix seconds. */
export function periodStarts(now: number): Record<Period, number> {
  const d = new Date((now + EAT_S) * 1000);
  const day = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()) / 1000 - EAT_S;
  const month = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1) / 1000 - EAT_S;
  return { daily: day, monthly: month };
}

/** Whether a stored request counts toward the budgets. */
export const counts = (r: RequestRecord) => BUDGET_KINDS.includes(r.kind) && SPENDING.includes(r.status) && typeof r.amount === "number";

/** Budgeted spend in the EAT day and month containing now. Helper for Store implementations. */
export function spentIn(records: Iterable<RequestRecord>, now: number): Record<Period, number> {
  const starts = periodStarts(now);
  const out = { daily: 0, monthly: 0 };
  for (const r of records) {
    if (!counts(r)) continue;
    for (const p of ["daily", "monthly"] as const) if (r.createdAt! >= starts[p]) out[p] += r.amount!;
  }
  return out;
}

/** Throw BudgetExceededError if amount would take any budget over. Helper for Store implementations. */
export function checkBudgets(records: Iterable<RequestRecord>, kind: string, opts: ReserveOptions, now: number): void {
  const { amount, budgets, overBudgetOk } = opts;
  if (!budgets || amount == null || !BUDGET_KINDS.includes(kind)) return;
  if (!Number.isInteger(amount)) throw new GuardrailError(`Budgeted amount must be whole shillings, got ${JSON.stringify(amount)}`);
  const approved = overBudgetOk === true ? new Set<Period>(["daily", "monthly"])
    : new Set<Period>(Array.isArray(overBudgetOk) ? overBudgetOk : []);
  const spent = spentIn(records, now);
  for (const p of ["daily", "monthly"] as const) {
    const limit = budgets[p];
    if (limit != null && !approved.has(p) && spent[p] + amount > limit) throw new BudgetExceededError(p, limit, spent[p], amount);
  }
}


export function guardMoney(g: Guardrails): void {
  if (g.readOnly) throw new GuardrailError("Refusing to move money: this client runs read-only (DARAJA_READ_ONLY=true).");
  if (g.env === "production" && !g.allowLiveMoneyMovement) {
    throw new GuardrailError(
      "Refusing to move real money: set allowLiveMoneyMovement (DARAJA_ALLOW_LIVE_MONEY_MOVEMENT=true) " +
        "to enable production payouts and charges.",
    );
  }
}

function allowed(list: string[] | undefined): Set<string> | undefined {
  if (!list?.length) return undefined;
  // Phones in any accepted format compare as 2547XXXXXXXX; shortcodes compare as written.
  return new Set(list.map((e) => e.trim()).filter(Boolean).map((e) => (e.length >= 9 ? normalizePhone(e) : e)));
}

async function ask(g: Guardrails, needs: string, instead: string): Promise<void> {
  if (!g.approve) throw new GuardrailError(`${needs} No approve callback was given, so nothing was sent. ${instead}, or pass approve.`);
  if (!(await g.approve(`${needs} Send it?`))) throw new GuardrailError("Payout not approved. Nothing was sent.");
}

/**
 * Allowlist, approval-threshold and budget checks for money leaving the business. A key that was already
 * sent (and did not fail) skips them all: the stored request is returned without paying again.
 * Returns the budget periods a human approved going over (pass it to reserve as overBudgetOk).
 */
export async function guardPayout(
  g: Guardrails, store: Store, key: string, amount: number, recipient: string | null, summary: string, kind?: string,
): Promise<Period[]> {
  const previous = await store.getRequest(key);
  if (previous && previous.status !== "FAILED") return [];
  // Every decision below adds exactly one approval-log entry (when the store keeps one).
  const log = async (decision: ApprovalDecision, text: string) => { await store.addApproval?.({ key, client: null, summary: text, decision }); };
  const list = allowed(g.allowedRecipients);
  if (list && recipient !== null && !list.has(recipient)) {
    await log("refused", summary);
    throw new GuardrailError(`Refusing to pay ${recipient}: not in DARAJA_ALLOWED_RECIPIENTS. Nothing was sent.`);
  }
  let decision: ApprovalDecision = "auto-approved";
  let shown = summary;
  let approvedPeriods: Period[] = [];
  try {
    const threshold = g.approvalThreshold;
    if (threshold !== undefined && threshold !== null && amount > threshold) {
      shown = `${summary} is above DARAJA_APPROVAL_THRESHOLD (KES ${threshold.toLocaleString("en-KE")}) and needs approval.`;
      await ask(g, shown, "Raise the threshold");
      decision = "approved";
    }
    const limits = budgets(g);
    if (limits && kind !== undefined && BUDGET_KINDS.includes(kind)) {
      if (!store.spent) throw new GuardrailError("Budgets are set but this store has no spent(); nothing was sent.");
      const spent = await store.spent();
      const overPeriods = (["daily", "monthly"] as const).filter((p) => limits[p] !== undefined && spent[p] + amount > limits[p]!);
      if (overPeriods.length) {
        // One prompt names every budget it would exceed; the approval covers only those periods.
        const over = overPeriods.map((p) => new BudgetExceededError(p, limits[p]!, spent[p], amount).message);
        shown = `${summary}: ${over.join(" ")}`;
        await ask(g, shown, "Raise the budget");
        decision = "over-budget";
        approvedPeriods = [...overPeriods];
      }
    }
  } catch (exc) {
    if (exc instanceof GuardrailError) await log("refused", shown);
    throw exc;
  }
  await log(decision, shown);
  return approvedPeriods;
}
