// Runs the built nodes (dist/) with a fake n8n context and a fake Daraja behind globalThis.fetch.
import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import { beforeEach, test } from "node:test";

const require = createRequire(import.meta.url);
const { MpesaDaraja, MpesaDarajaTrigger, MpesaDarajaApi } = require("../dist/index.js");

const CREDS = { environment: "sandbox", consumerKey: "k", consumerSecret: "s", shortcode: "174379", passkey: "pk",
  initiatorName: "api", securityCredential: "cred", allowLiveMoneyMovement: false, readOnly: false,
  allowedRecipients: "" };
const URL = "https://n8n.example.com/webhook/abc/callback";

let calls;
let routes;
beforeEach(() => {
  calls = [];
  routes = {
    "/oauth/v1/generate": () => ({ access_token: "t", expires_in: "3599" }),
    "/mpesa/stkpush/v1/processrequest": () => ({ ResponseCode: "0", MerchantRequestID: "m-1", CheckoutRequestID: "ws_CO_1" }),
    "/mpesa/b2c/v3/paymentrequest": (b) => ({ ResponseCode: "0", ConversationID: "AG_1", OriginatorConversationID: b.OriginatorConversationID }),
  };
  globalThis.fetch = async (url, init) => {
    const path = new globalThis.URL(url).pathname;
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ path, body });
    return new Response(JSON.stringify(routes[path](body)), { status: 200 });
  };
});

function ctx({ params, creds = CREDS, staticData = {}, items = 1, body, query = {}, redis, oldRedis, http }) {
  return {
    staticData,
    getCredentials: async () => ({ ...creds, ...redis }),
    helpers: { httpRequest: http },
    getWorkflowStaticData: () => staticData,
    getInputData: () => Array.from({ length: items }, () => ({ json: {} })),
    getNodeParameter: (name, _i, fallback) => (name in params ? params[name] : fallback),
    getNode: () => ({ name: "M-Pesa Daraja", type: "mpesaDaraja", typeVersion: 1, parameters: {},
      credentials: oldRedis ? { mpesaIdempotencyRedis: { id: "1", name: "Redis" } } : undefined }),
    continueOnFail: () => params.continueOnFail === true,
    getBodyData: () => body,
    getQueryData: () => query,
  };
}

const run = (c) => new MpesaDaraja().execute.call(c);
const stk = { operation: "stkPush", phone: "0712345678", amount: 10, accountReference: "order-1", description: "Test",
  idempotencyKey: "order-1", callbackUrl: URL };
const b2c = { operation: "b2c", phone: "0712345678", amount: 500, remarks: "Refund", idempotencyKey: "r-1", callbackUrl: URL, approved: true };

test("package metadata points n8n at the built files", () => {
  const pkg = require("../package.json");
  assert.ok(pkg.keywords.includes("n8n-community-node-package"));
  for (const f of [...pkg.n8n.nodes, ...pkg.n8n.credentials]) require(`../${f}`);
  assert.equal(new MpesaDarajaApi().name, new MpesaDaraja().description.credentials[0].name);
});

test("the action node is usable as an AI Agent tool; the trigger is not", () => {
  assert.equal(new MpesaDaraja().description.usableAsTool, true);
  assert.equal(new MpesaDarajaTrigger().description.usableAsTool, undefined);
});

test("the built package has no runtime dependencies and runs without mpesa-daraja installed", async () => {
  const pkg = require("../package.json");
  assert.equal(pkg.dependencies, undefined);
  // Copy dist/ where only n8n-workflow (the peer n8n provides) can be resolved.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "n8n-mpesa-"));
  fs.cpSync(new globalThis.URL("../dist", import.meta.url), path.join(dir, "dist"), { recursive: true });
  fs.mkdirSync(path.join(dir, "node_modules"));
  fs.symlinkSync(path.dirname(require.resolve("n8n-workflow/package.json")), path.join(dir, "node_modules", "n8n-workflow"));
  try {
    const { MpesaDaraja: Isolated } = createRequire(path.join(dir, "x.js"))("./dist/index.js");
    const [[item]] = await new Isolated().execute.call(ctx({ params: stk }));
    assert.equal(item.json.status, "ACCEPTED");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("STK push returns ACCEPTED, not paid, and sends the callback URL", async () => {
  const [[item]] = await run(ctx({ params: stk }));
  assert.equal(item.json.status, "ACCEPTED");
  const sent = calls.find((c) => c.path.includes("stkpush")).body;
  assert.equal(sent.CallBackURL, URL);
  assert.equal(sent.PhoneNumber, "254712345678");
});

test("the same idempotency key never sends a second prompt across executions", async () => {
  const staticData = {};
  await run(ctx({ params: stk, staticData }));
  const [[again]] = await run(ctx({ params: stk, staticData }));
  assert.equal(again.json.duplicate, true);
  assert.equal(calls.filter((c) => c.path.includes("stkpush")).length, 1);
});

test("the trigger acknowledges, stores the result and outputs it; Get Result then sees SUCCESS", async () => {
  const staticData = {};
  await run(ctx({ params: stk, staticData }));
  const body = { Body: { stkCallback: { MerchantRequestID: "m-1", CheckoutRequestID: "ws_CO_1", ResultCode: 0,
    ResultDesc: "ok", CallbackMetadata: { Item: [{ Name: "Amount", Value: 10 }, { Name: "MpesaReceiptNumber", Value: "NLJ7RT61SV" }] } } } };
  const res = await new MpesaDarajaTrigger().webhook.call(ctx({ params: {}, staticData, body }));
  assert.deepEqual(res.webhookResponse, { ResultCode: 0, ResultDesc: "Accepted" });
  assert.equal(res.workflowData[0][0].json.status, "SUCCESS");
  const [[got]] = await run(ctx({ params: { operation: "getResult", id: "order-1" }, staticData }));
  assert.equal(got.json.status, "SUCCESS");
  assert.equal(got.json.receipt, "NLJ7RT61SV");
});

test("a queue-timeout callback is UNKNOWN; Only Successful skips it but still acknowledges", async () => {
  const body = { Result: { ResultType: 0, ResultCode: 1, ResultDesc: "x", OriginatorConversationID: "o", ConversationID: "AG_9", TransactionID: "T" } };
  const res = await new MpesaDarajaTrigger().webhook.call(ctx({ params: {}, body, query: { timeout: "1" } }));
  assert.equal(res.workflowData[0][0].json.status, "UNKNOWN");
  const skipped = await new MpesaDarajaTrigger().webhook.call(ctx({ params: { onlySuccess: true }, body }));
  assert.equal(skipped.workflowData, undefined);
  assert.deepEqual(skipped.webhookResponse, { ResultCode: 0, ResultDesc: "Accepted" });
});

test("a body that is not a Daraja callback starts nothing", async () => {
  const res = await new MpesaDarajaTrigger().webhook.call(ctx({ params: {}, body: { hello: "world" } }));
  assert.equal(res.workflowData, undefined);
});

test("B2C sends the trigger URL as ResultURL and a timeout URL", async () => {
  const [[item]] = await run(ctx({ params: b2c }));
  assert.equal(item.json.status, "ACCEPTED");
  const sent = calls.find((c) => c.path.includes("b2c")).body;
  assert.equal(sent.ResultURL, URL);
  assert.equal(sent.QueueTimeOutURL, `${URL}?timeout=1`);
  assert.equal(sent.Occassion, "");
});

test("every payout needs Approved, whatever the amount", async () => {
  await assert.rejects(run(ctx({ params: { ...b2c, amount: 10, approved: false } })), /not approved.*approval step/s);
  assert.equal(calls.some((c) => c.path.includes("b2c")), false);
  const [[item]] = await run(ctx({ params: b2c }));
  assert.equal(item.json.status, "ACCEPTED");
});

test("allowlist, read-only and the production lock refuse before anything is sent", async () => {
  await assert.rejects(run(ctx({ params: b2c, creds: { ...CREDS, allowedRecipients: "0799999999" } })), /ALLOWED_RECIPIENTS/);
  await assert.rejects(run(ctx({ params: stk, creds: { ...CREDS, readOnly: true } })), /read-only/);
  await assert.rejects(run(ctx({ params: stk, creds: { ...CREDS, environment: "production" } })), /real money/);
  assert.equal(calls.length, 0);
});

test("errors become items with Continue On Fail, and money errors say not to blindly retry", async () => {
  const [[item]] = await run(ctx({ params: { ...stk, callbackUrl: "http://insecure", continueOnFail: true } }));
  assert.match(item.json.error, /HTTPS/);
  assert.match(item.json.error, /same idempotency key/);
});

test("the static data store reserves a key once", async () => {
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  const store = new StaticDataStore({});
  const [a, b] = await Promise.all([store.reserve("k", "b2c"), store.reserve("k", "b2c")]);
  assert.equal(a, undefined);
  assert.equal(b.status, "SENDING");
  await store.saveRequest({ key: "k", kind: "b2c", status: "FAILED", response: {}, ids: [] });
  assert.equal(await store.reserve("k", "b2c"), undefined); // FAILED is re-armed
});

test("the static data store keeps a callback that arrived before the reply", async () => {
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  const store = new StaticDataStore({});
  await store.reserve("k", "b2c");
  await store.addResult(["AG_1"], "SUCCESS", { kind: "b2c" });
  await store.saveRequest({ key: "k", kind: "b2c", status: "ACCEPTED", response: {}, ids: ["AG_1"] });
  assert.equal((await store.getRequest("k")).status, "SUCCESS");
});

test("the trigger's URL passes Daraja's C2B URL rules", async () => {
  const { validate } = await import("mpesa-daraja");
  const [hook] = new MpesaDarajaTrigger().description.webhooks;
  const url = `https://n8n.example.com/webhook/4f1c2e9a-7b3d-4c8e-9a0f-1d2e3f4a5b6c/${hook.path}`;
  const errors = validate("c2b_register", { ShortCode: "600000", ResponseType: "Completed", ConfirmationURL: url, ValidationURL: url });
  assert.deepEqual(errors.filter((e) => /C2B URLs/.test(e)), []);
  // The check itself still fires for the old path.
  const old = validate("c2b_register", { ConfirmationURL: url.replace(/callback$/, "mpesa") });
  assert.ok(old.some((e) => /C2B URLs/.test(e)));
});

// The next three pin known limits of the static data store (README "Limits"). If one fails,
// the store's guarantees changed: update the README with it.
test("limit: parallel executions with separate static data copies both send", async () => {
  const saved = {};
  const a = structuredClone(saved);
  const b = structuredClone(saved);
  await Promise.all([run(ctx({ params: b2c, staticData: a })), run(ctx({ params: b2c, staticData: b }))]);
  assert.equal(calls.filter((c) => c.path.includes("b2c")).length, 2);
});

test("limit: a reservation from an execution that never saved is lost", async () => {
  const saved = {};
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  await new StaticDataStore(structuredClone(saved)).reserve("r-1", "b2c"); // crash: this copy is discarded
  await run(ctx({ params: b2c, staticData: structuredClone(saved) }));
  assert.equal(calls.filter((c) => c.path.includes("b2c")).length, 1);
});

test("limit: only the latest 500 callback results are kept", async () => {
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  const staticData = {};
  const store = new StaticDataStore(staticData);
  for (let i = 0; i < 501; i++) await store.addResult([`id-${i}`], "SUCCESS", { kind: "b2c" });
  assert.equal(staticData.mpesa.results.length, 500);
  assert.equal(await store.latestResult(["id-0"]), undefined);
  assert.equal((await store.latestResult(["id-500"])).status, "SUCCESS");
});

test("the static data store passes shared/fixtures/budgets.json", async () => {
  const { readFileSync } = await import("node:fs");
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  const { cases } = JSON.parse(readFileSync(new globalThis.URL("../../../../shared/fixtures/budgets.json", import.meta.url), "utf8"));
  const realNow = Date.now;
  try {
    for (const c of cases) {
      const store = new StaticDataStore({});
      const at = (iso) => { Date.now = () => Date.parse(iso); };
      for (const [i, r] of c.existing.entries()) {
        at(r.at);
        const key = r.key ?? `old-${i}`;
        await store.reserve(key, r.kind, { amount: r.amount });
        if (r.status !== "SENDING") await store.saveRequest({ key, kind: r.kind, status: r.status, response: {}, ids: [] });
      }
      if (c.previous_status) {
        await store.reserve("key-1", c.kind, { amount: 0 });
        await store.saveRequest({ key: "key-1", kind: c.kind, status: c.previous_status, response: {}, ids: [] });
      }
      at(c.at);
      const budgets = { daily: c.daily ?? undefined, monthly: c.monthly ?? undefined };
      let got;
      try {
        got = (await store.reserve("key-1", c.kind, { amount: c.amount, budgets, overBudgetOk: c.approved })) ? "duplicate" : "send";
      } catch (exc) {
        assert.ok(String(exc).includes(c.contains), `${c.name}: ${exc}`);
        got = "refuse";
      }
      assert.equal(got, c.expect, c.name);
    }
  } finally {
    Date.now = realNow;
  }
});

test("budgets: over budget needs Approved, and Get Spend reports what is left", async () => {
  const staticData = {};
  const creds = { ...CREDS, dailyBudget: "800" };
  await run(ctx({ params: b2c, creds, staticData }));
  await assert.rejects(run(ctx({ params: { ...b2c, idempotencyKey: "r-2", approved: false }, creds, staticData })), /not approved/);
  await run(ctx({ params: { ...b2c, idempotencyKey: "r-3" }, creds, staticData })); // approved: goes over
  assert.equal(calls.filter((c) => c.path.includes("b2c")).length, 2);
  const [[item]] = await run(ctx({ params: { operation: "spend" }, creds, staticData }));
  assert.deepEqual(item.json.budgets.daily, { limit: 800, spent: 1000, remaining: 0 });
  await assert.rejects(run(ctx({ params: { operation: "spend" }, creds: { ...CREDS, dailyBudget: "lots" } })), /whole shillings/);
});

// ---- Optional Redis idempotency store (feature 23)

/** A fake Redis REST endpoint shared by several executions: SET NX on one Set of keys. */
function fakeRedis() {
  const keys = new Set();
  const sent = [];
  const http = async (o) => {
    sent.push(o);
    const [, key] = o.body;
    if (keys.has(key)) return { result: null };
    keys.add(key);
    return { result: "OK" };
  };
  return { keys, sent, http };
}
const REDIS = { idempotencyStoreUrl: "https://redis.example.com", idempotencyStoreToken: "secret-token" };

test("store claim: two executions with separate static data send once", async () => {
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  const keys = new Set();
  const claim = async (k) => (keys.has(k) ? false : (keys.add(k), true));
  const [a, b] = await Promise.all([new StaticDataStore({}, claim).reserve("k", "b2c"), new StaticDataStore({}, claim).reserve("k", "b2c")]);
  assert.equal([a, b].filter((r) => r === undefined).length, 1);
  assert.equal([a, b].find(Boolean).status, "UNKNOWN");
});

test("store claim: a FAILED re-send claims key#2; a claim error sends nothing", async () => {
  const { StaticDataStore } = require("../dist/nodes/shared.js");
  const claimed = [];
  const store = new StaticDataStore({}, async (k) => (claimed.push(k), true));
  await store.reserve("k", "b2c");
  await store.saveRequest({ key: "k", kind: "b2c", status: "FAILED", response: {}, ids: [] });
  assert.equal(await store.reserve("k", "b2c"), undefined);
  assert.deepEqual(claimed, ["k#1", "k#2"]);
  const broken = new StaticDataStore({}, async () => { throw new Error("down"); });
  await assert.rejects(broken.reserve("x", "b2c"), /down/);
  assert.equal(await broken.getRequest("x"), undefined);
});

test("redis store: parallel executions send once, and a lost-static-data rerun sends nothing", async () => {
  const r = fakeRedis();
  const opts = { params: b2c, redis: REDIS, http: r.http };
  const results = await Promise.all([run(ctx({ ...opts, staticData: {} })), run(ctx({ ...opts, staticData: {} }))]);
  assert.equal(calls.filter((c) => c.path.includes("b2c")).length, 1);
  assert.ok(results.some(([[i]]) => i.json.duplicate === true && i.json.status === "UNKNOWN"));
  const [[rerun]] = await run(ctx({ ...opts, staticData: {} })); // crash: static data never saved
  assert.equal(rerun.json.status, "UNKNOWN");
  assert.equal(calls.filter((c) => c.path.includes("b2c")).length, 1);
  assert.deepEqual(r.sent[0].body, ["SET", "mpesa:sandbox:174379:r-1#1", "1", "NX"]);
  assert.equal(r.sent[0].headers.Authorization, "Bearer secret-token");
  assert.equal(r.sent[0].url, REDIS.idempotencyStoreUrl);
});

test("redis store: an HTTP error or http:// URL refuses the send without echoing the token", async () => {
  const http = async () => { throw Object.assign(new Error("Bearer secret-token rejected"), { httpCode: "401" }); };
  const [[item]] = await run(ctx({ params: { ...b2c, continueOnFail: true }, redis: REDIS, http }));
  assert.match(item.json.error, /Idempotency store error \(HTTP 401\)/);
  assert.doesNotMatch(item.json.error, /secret-token/);
  await assert.rejects(run(ctx({ params: b2c, redis: { ...REDIS, idempotencyStoreUrl: "http://redis.example.com" }, http })), /https:\/\//);
  assert.equal(calls.some((c) => c.path.includes("b2c")), false);
});

test("redis store: half-set fields, or the separate 0.2.0 credential, refuse the send", async () => {
  const { http, sent } = fakeRedis();
  await assert.rejects(run(ctx({ params: b2c, redis: { ...REDIS, idempotencyStoreToken: "" }, http })), /token is missing/);
  await assert.rejects(run(ctx({ params: b2c, redis: { ...REDIS, idempotencyStoreUrl: "" }, http })), /https:\/\//);
  await assert.rejects(run(ctx({ params: b2c, oldRedis: true, http })), /store moved.*Nothing was sent/);
  assert.equal(calls.length + sent.length, 0);
  const [[ok]] = await run(ctx({ params: b2c, redis: REDIS, oldRedis: true, http })); // moved, old reference still saved
  assert.equal(ok.json.status, "ACCEPTED");
  assert.deepEqual(sent.map((o) => o.body), [["SET", "mpesa:sandbox:174379:r-1#1", "1", "NX"]]);
});

test("n8n finds the icon file from every built node and credential", () => {
  const pkg = require("../package.json");
  for (const f of [...pkg.n8n.nodes, ...pkg.n8n.credentials]) {
    const [cls] = Object.values(require(`../${f}`));
    const { icon } = new cls().description ?? new cls();
    assert.ok(fs.existsSync(path.join(path.dirname(require.resolve(`../${f}`)), icon.replace("file:", ""))), `${f}: ${icon}`);
  }
});

test("approval threshold applies only with a store set and the node opted in", async () => {
  const creds = { ...CREDS, approvalThreshold: "1000" };
  const small = { ...b2c, amount: 10, approved: false, useApprovalThreshold: true };
  await assert.rejects(run(ctx({ params: small, creds })), /Every payout needs/);
  const r = fakeRedis();
  // Another node on the same credential, with the field off or missing, still needs Approved for every payout.
  for (const useApprovalThreshold of [false, undefined, "true"]) {
    await assert.rejects(run(ctx({ params: { ...small, useApprovalThreshold }, creds, redis: REDIS, http: r.http })), /Every payout needs/);
  }
  assert.equal(calls.some((c) => c.path.includes("b2c")) || r.sent.length > 0, false);
  const [[ok]] = await run(ctx({ params: small, creds, redis: REDIS, http: r.http }));
  assert.equal(ok.json.status, "ACCEPTED");
  await assert.rejects(run(ctx({ params: { ...small, amount: 5000, idempotencyKey: "r-2" }, creds, redis: REDIS, http: r.http })),
    /above the Approval Threshold/);
  await assert.rejects(run(ctx({ params: { ...small, idempotencyKey: "r-3" }, redis: REDIS, http: r.http })), /not approved/);
});
