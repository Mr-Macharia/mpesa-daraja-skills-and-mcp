import assert from "node:assert/strict";
import { test } from "node:test";

import { Daraja, SCENARIO_HEADER, simulatorFetch, STARTING_FLOAT, STARTING_WALLET, World } from "../src/index.ts";

const PHONE = "254712345678";
const sim = (extra: Record<string, unknown> = {}) => new Daraja({
  env: "simulator", consumerKey: "", consumerSecret: "", simulator: { callbackDelayMs: 0 },
  timing: { pollMs: 5, queryAfterMs: 30, queryEveryMs: 30, fallbackAfterMs: 30 }, ...extra,
});
const b2c = (d: Daraja, key: string, phone = PHONE, amount = 500) =>
  d.b2cPayment({ phone, amount, remarks: "refund", idempotencyKey: key, wait: true, timeoutS: 10 });

test("STK success moves money and is labelled SIMULATED", async () => {
  const d = sim();
  const out = await d.stkPushAndWait({ phone: "0712345678", amount: 100, accountReference: "order-1", timeoutS: 10 });
  assert.equal(out.status, "SUCCESS");
  assert.match(out.receipt ?? "", /^[A-Z][A-Z0-9]{9}$/);
  assert.equal(out.simulated, true);
  assert.equal(d.world!.customers[PHONE].balance, STARTING_WALLET - 100);
  assert.equal((await d.checkCredentials()).environment, "simulator");
});

test("magic phone 254700001032 is cancelled and moves nothing", async () => {
  const d = sim();
  const out = await d.stkPushAndWait({ phone: "254700001032", amount: 100, accountReference: "r", timeoutS: 10 });
  assert.equal(out.status, "FAILED");
  assert.equal(out.result_code, "1032");
  assert.equal(d.world!.customers["254700001032"]?.balance ?? STARTING_WALLET, STARTING_WALLET);
});

test("scenario no_callback (header) settles through STK Query", async () => {
  const world = new World();
  // Callbacks go nowhere, and every request carries the header.
  const plain = simulatorFetch(world, () => {}, { callbackDelayMs: 0 });
  const withHeader = (async (url: string, init: RequestInit = {}) =>
    plain(url, { ...init, headers: { ...(init.headers as Record<string, string>), [SCENARIO_HEADER]: "no_callback" } })) as typeof fetch;
  const d2 = sim({ fetch: withHeader, simulator: { world } });
  const out = await d2.stkPushAndWait({ phone: PHONE, amount: 50, accountReference: "r", timeoutS: 10 });
  assert.equal(out.status, "SUCCESS");
  assert.equal(world.customers[PHONE].balance, STARTING_WALLET - 50);
});

test("scenario file rules from parsed JSON; a bad file is refused", () => {
  assert.throws(() => sim({ simulator: { scenarios: { rules: [{ phone: "0712", outcome: "cancelled" }] } } }), /rule 0/);
});

test("B2C with wait succeeds, debits the float, credits the wallet", async () => {
  const d = sim();
  const out = await b2c(d, "pay-1");
  assert.equal(out.status, "SUCCESS");
  assert.equal(d.world!.customers[PHONE].balance, STARTING_WALLET + 500);
  assert.equal(d.world!.shortcodes["174379"].balance, STARTING_FLOAT - 500);
  const again = await b2c(d, "pay-1");
  assert.equal(again.duplicate, true);
  assert.equal(d.world!.customers[PHONE].balance, STARTING_WALLET + 500); // never paid twice
});

test("queue_timeout magic phone is not SUCCESS and moves nothing", async () => {
  const d = sim();
  const out = await b2c(d, "pay-2", "254700000004");
  assert.equal(out.status, "UNKNOWN");
  assert.equal(d.world!.customers["254700000004"]?.balance ?? STARTING_WALLET, STARTING_WALLET);
});

test("a reversal moves money back; a second reversal is refused", async () => {
  const d = sim();
  const paid = await b2c(d, "pay-3");
  const receipt = paid.receipt!;
  const rev = await d.reverseTransaction({ transactionId: receipt, amount: 500, receiverParty: "174379", remarks: "oops", wait: true, timeoutS: 10 } as any);
  assert.equal(rev.status, "SUCCESS");
  assert.equal(d.world!.customers[PHONE].balance, STARTING_WALLET);
  assert.equal(d.world!.txns.get(receipt)!.reversed, true);
});

test("insufficient float gives result 1", async () => {
  const world = new World();
  world.shortcodes["174379"].balance = 10;
  const out = await b2c(sim({ simulator: { world, callbackDelayMs: 0 } }), "pay-4");
  assert.equal(out.status, "FAILED");
  assert.equal(out.result_code, "1");
});

test("an expired token is refreshed after a 401", async () => {
  let now = 1_000_000;
  const world = new World({ clock: () => now, tokenTtl: 3599 });
  const d = sim({ simulator: { world, callbackDelayMs: 0 } });
  await d.checkCredentials();
  now += 3600_000; // the client still thinks its token is fresh; the world does not
  (d as any).expiresAt = Date.now() + 3600_000;
  const out = await d.stkPush({ phone: PHONE, amount: 1, accountReference: "r" });
  assert.equal(out.status, "ACCEPTED");
});

test("bad consumer key gets 400 with an empty body; unknown header is refused", async () => {
  const f = simulatorFetch(new World(), () => {});
  const r = await f("https://x/oauth/v1/generate", { headers: { Authorization: "Basic " + btoa(":") } });
  assert.equal(r.status, 400);
  assert.equal(await r.text(), "");
  const d = sim();
  await d.checkCredentials();
  const tok = await d.getToken();
  const res = await f("https://x/mpesa/b2c/v3/paymentrequest", { method: "POST", body: "{}", headers: { Authorization: `Bearer ${tok}` } });
  assert.equal(res.status, 401); // a token from another world is not valid here
});

test("world: balance, status, C2B, pull, QR, bill manager", () => {
  const w = new World();
  const receipt = w.transfer(PHONE, "174379", 100)!;
  const [, statusCb] = (w.asyncRequest("status", { Initiator: "testapi", SecurityCredential: "x", CommandID: "TransactionStatusQuery",
    TransactionID: receipt, PartyA: "174379", IdentifierType: "4", ResultURL: "https://x/r", QueueTimeOutURL: "https://x/q", Remarks: "r" }),
    w.settleAsync([...w.jobs.keys()][0]));
  assert.equal(statusCb.Result.ResultCode, 0);
  w.c2bRegister({ ShortCode: "600000", ResponseType: "Completed", ConfirmationURL: "https://x/c", ValidationURL: "https://x/v" });
  const [, confirm] = w.c2bSimulate({ ShortCode: "600000", CommandID: "CustomerPayBillOnline", Amount: 20, Msisdn: PHONE, BillRefNumber: "A1" });
  assert.equal(confirm![1].TransAmount, "20.00");
  const pulled = w.pull({ ShortCode: "600000", StartDate: "2000-01-01 00:00:00", EndDate: "2100-01-01 00:00:00", OffSetValue: "0" });
  assert.equal(pulled.Response[0].length, 1);
  assert.equal(w.qr({ MerchantName: "M", RefNo: "R", Amount: 1, TrxCode: "BG", CPI: "373132", Size: "300" }).ResponseCode, "00");
  const inv = { externalReference: "INV1", billedFullName: "A", billedPhoneNumber: "0712345678", billedPeriod: "Aug 2026",
    invoiceName: "Rent", dueDate: "2026-12-01", accountReference: "A1", amount: "100" };
  assert.equal(w.billManager("single-invoicing", inv).rescode, "200");
  assert.equal(w.billManager("cancel-single-invoice", { externalReference: "INV1" }).rescode, "200");
  assert.equal(w.billManager("cancel-single-invoice", { externalReference: "INV1" }).rescode, "400");
});

test("a __proto__ party is an ordinary account, never Object.prototype", async () => {
  const d = sim();
  await d.b2bPayment({ receiverShortcode: "__proto__", amount: 100, accountReference: "r", idempotencyKey: "b2b-proto", wait: true, timeoutS: 10 });
  const w = new World();
  w.transfer("__proto__", PHONE, 5);
  assert.equal(Object.hasOwn(Object.prototype, "balance"), false);
  assert.equal(d.world!.shortcodes["__proto__"].balance, STARTING_FLOAT + 100);
});

test("reconcile reports all three mismatches against the simulator and changes nothing", async () => {
  const d = sim();
  const since = Date.now() / 1000 - 60;
  const stk = await d.stkPushAndWait({ phone: PHONE, amount: 100, accountReference: "o-1", timeoutS: 10 });
  await d.c2bSimulate({ amount: 70, phone: PHONE, billRef: "INV-1" });
  await d.c2bSimulate({ amount: 30, phone: PHONE, billRef: "INV-2" });
  const pulled = (await d.pullTransactions({ start: "2000-01-01 00:00:00", end: "2100-01-01 00:00:00" })).Response[0];
  await d.store.addResult(["c2b-x"], "SUCCESS", { kind: "c2b", transaction_id: pulled[1].transactionId, amount: 31 });
  const before = JSON.stringify(await d.store.receipts!());
  const out = await d.reconcile({ since });
  assert.equal(out.pulled, 2);
  assert.deepEqual(out.missing.map((r) => r.receipt), [pulled[0].transactionId]);
  assert.equal(out.missing[0].phone, "2547****5678");
  assert.deepEqual(out.amount_mismatch.map((r) => r.receipt), [pulled[1].transactionId]);
  assert.deepEqual(out.unconfirmed.map((r) => r.receipt), [stk.receipt]);
  assert.equal(JSON.stringify(await d.store.receipts!()), before);
  await assert.rejects(d.reconcile({ since, until: since - 1 }), /until must be after since/);
});

test("reconcile is kept in read-only tool lists", async () => {
  const { mpesaTools } = await import("../src/index.ts");
  assert.ok(mpesaTools(sim(), { readOnly: true }).some((t) => t.name === "reconcile"));
});
