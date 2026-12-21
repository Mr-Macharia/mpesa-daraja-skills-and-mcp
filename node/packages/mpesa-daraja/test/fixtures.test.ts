// The shared fixtures in shared/fixtures/: the Python package runs the same cases.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, mock, test } from "node:test";

import {
  callbackSourceAllowed, parseCallbackIps, correlationIds, explainCode, guardMoney, guardPayout, maskPhone, MemoryStore, normalizePhone, parseCallback, RESULT_CODES,
  parseVerifyAbove, c2bVerdict, pullRows, reconcile, stkPassword, stkVerdict, timestamp, validate, validateAmount, wrapUntrusted,
} from "../src/index.ts";
import { MAGIC_PHONES, OUTCOMES, parseScenarios, SANDBOX_PASSKEY, STARTING_WALLET, World } from "../src/simulator.ts";

const load = (name: string) => JSON.parse(readFileSync(new URL(`../../../../shared/fixtures/${name}`, import.meta.url), "utf8"));

describe("phones", () => {
  const data = load("phones.json");
  for (const c of data.valid) test(c.input, () => assert.equal(normalizePhone(c.input), c.msisdn));
  for (const raw of data.invalid) test(`invalid ${JSON.stringify(raw)}`, () => assert.throws(() => normalizePhone(raw)));
});

describe("amounts", () => {
  for (const c of load("amounts.json").cases) {
    test(`${JSON.stringify(c.amount)} >= ${c.minimum}`, () => {
      if (c.error) assert.throws(() => validateAmount(c.amount, c.minimum));
      else assert.equal(validateAmount(c.amount, c.minimum), c.ok);
    });
  }
});

test("STK password and timestamp", () => {
  const data = load("stk_password.json");
  for (const c of data.passwords) assert.equal(stkPassword(c.shortcode, c.passkey, c.timestamp), c.password);
  for (const c of data.timestamps) assert.equal(timestamp(new Date(c.utc)), c.eat);
});

test("result codes", () => {
  const data = load("result_codes.json");
  assert.deepEqual({ ...RESULT_CODES }, data.codes);
  assert.equal(explainCode("no-such-code"), data.unknown);
});

describe("validation", () => {
  for (const c of load("validation.json").cases) {
    test(c.name, () => {
      const errors = validate(c.api, c.body);
      assert.equal(errors.length, c.errors, JSON.stringify(errors));
      for (const text of c.contains) assert.ok(errors.some((e) => e.includes(text)), `${text} in ${JSON.stringify(errors)}`);
    });
  }
});

describe("callbacks", () => {
  const data = load("callbacks.json");
  for (const c of data.cases) {
    test(c.name, () => {
      const parsed = parseCallback(c.payload);
      assert.deepEqual(parsed, c.parsed);
      assert.deepEqual(correlationIds(parsed), c.correlation_ids);
    });
  }
  for (const p of data.unrecognised) test(`unrecognised ${JSON.stringify(p)}`, () => assert.throws(() => parseCallback(p)));
});

describe("guardrails", () => {
  for (const c of load("guardrails.json").cases) {
    test(c.name, async () => {
      const store = new MemoryStore();
      if (c.previous_status) await store.saveRequest({ key: "key-1", kind: "b2c", status: c.previous_status, response: {}, ids: [] });
      const answer = ({ yes: true, no: false } as Record<string, boolean>)[c.approver];
      const g = {
        env: c.env, allowLiveMoneyMovement: c.allow_live, readOnly: c.read_only,
        approvalThreshold: c.threshold ?? undefined, allowedRecipients: c.allowlist ?? undefined,
        approve: answer === undefined ? undefined : () => answer, dailyBudget: c.daily_budget,
      };
      try {
        guardMoney(g);
        await guardPayout(g, store, "key-1", c.amount, c.recipient, "Payout", c.daily_budget ? "b2c" : undefined);
        const previous = await store.getRequest("key-1");
        assert.equal(previous && previous.status !== "FAILED" ? "duplicate" : "send", c.expect);
      } catch (exc) {
        if (exc instanceof assert.AssertionError) throw exc;
        assert.equal(c.expect, "refuse", String(exc));
        assert.ok(String(exc).includes(c.contains), String(exc));
      }
      const log = await store.listApprovals();
      assert.deepEqual(log.map((e) => e.decision), c.decision ? [c.decision] : []);
      assert.ok(log.every((e) => e.key === "key-1" && e.summary.startsWith("Payout")));
    });
  }
});

describe("budgets", () => {
  beforeEach(() => mock.timers.enable({ apis: ["Date"] }));
  afterEach(() => mock.timers.reset());
  for (const c of load("budgets.json").cases) {
    test(c.name, async () => {
      const store = new MemoryStore();
      const at = (iso: string) => mock.timers.setTime(Date.parse(iso));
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
      try {
        const previous = await store.reserve("key-1", c.kind, { amount: c.amount, budgets, overBudgetOk: c.approved });
        assert.equal(previous ? "duplicate" : "send", c.expect);
      } catch (exc) {
        if (exc instanceof assert.AssertionError) throw exc;
        assert.equal(c.expect, "refuse", String(exc));
        assert.ok(String(exc).includes(c.contains), String(exc));
      }
    });
  }
});

describe("history", () => {
  const data = load("history.json");
  const seeded = async () => {
    const store = new MemoryStore();
    for (const r of data.requests) {
      mock.timers.setTime(r.created_at * 1000);
      if (r.status === "SENDING") await store.reserve(r.key, r.kind);
      else await store.saveRequest({ key: r.key, kind: r.kind, status: r.status, response: {}, ids: [] });
    }
    return store;
  };
  beforeEach(() => mock.timers.enable({ apis: ["Date"] }));
  afterEach(() => mock.timers.reset());
  for (const c of data.cases) {
    test(c.name, async () => {
      const rows = await (await seeded()).listRequests(c.filter);
      assert.deepEqual(rows.map((r) => r.key), c.keys);
      for (const r of rows) assert.equal(r.status, data.reported_status[r.key]);
    });
  }
  for (const bad of data.invalid_filters) {
    test(`invalid ${JSON.stringify(bad)}`, async () => assert.rejects((await seeded()).listRequests(bad)));
  }
  for (const c of data.masking) test(`mask ${JSON.stringify(c.input)}`, () => assert.equal(maskPhone(c.input), c.masked));
});

describe("scenarios", () => {
  const data = load("scenarios.json");
  test("outcome table and magic phones match", () => {
    assert.deepEqual(Object.keys(OUTCOMES).sort(), Object.keys(data.outcomes).sort());
    for (const [name, c] of Object.entries<any>(data.outcomes)) {
      assert.deepEqual(OUTCOMES[name], [c.result_code, c.result_desc, c.callbacks], name);
    }
    assert.deepEqual(MAGIC_PHONES, data.magic_phones);
  });
  for (const c of data.selection) {
    test(`selection: ${c.name}`, () => {
      let picked;
      try {
        picked = new World({ scenarios: parseScenarios({ rules: c.rules ?? [] }) }).pick(c.phone, c.header);
      } catch (exc: any) {
        assert.ok(c.error, `unexpected error ${exc.message}`);
        assert.ok((exc.body?.errorMessage ?? exc.message).includes(c.error), exc.message);
        return;
      }
      assert.equal(c.error, undefined);
      assert.deepEqual(picked, [c.outcome, c.delay]);
    });
  }
  for (const [name, c] of Object.entries<any>(data.outcomes)) {
    if (c.result_code === null) continue;
    test(`STK outcome moves money only when expected: ${name}`, () => {
      const w = new World();
      const ts = timestamp();
      const body = { BusinessShortCode: "174379", Password: stkPassword("174379", SANDBOX_PASSKEY, ts), Timestamp: ts,
        TransactionType: "CustomerPayBillOnline", Amount: 100, PartyA: "254712345678", PartyB: "174379",
        PhoneNumber: "254712345678", CallBackURL: "https://x.test/cb", AccountReference: "ref", TransactionDesc: "d" };
      const checkout = w.stkPush(body, name).CheckoutRequestID;
      const cb = w.settleStk(checkout).Body.stkCallback;
      assert.deepEqual([cb.ResultCode, cb.ResultDesc], [c.result_code, c.result_desc]);
      assert.equal("CallbackMetadata" in cb, c.moves_money);
      w.settleStk(checkout); // settling twice never moves money twice
      assert.equal(STARTING_WALLET - w.customer("254712345678").balance, c.moves_money ? 100 : 0);
    });
  }
});

describe("untrusted", () => {
  for (const c of load("untrusted.json").cases) test(c.name, () => assert.deepEqual(wrapUntrusted(c.input), c.expected));
});

describe("callback IPs", () => {
  const data = load("callback_ips.json");
  for (const c of data.cases) {
    test(c.name, () => assert.equal(callbackSourceAllowed(parseCallbackIps(c.allowlist), c.peer, c.forwarded_for), c.allowed));
  }
  for (const bad of data.invalid) test(`invalid ${bad}`, () => assert.throws(() => parseCallbackIps(bad), /DARAJA_CALLBACK_IPS/));
});

describe("verify above", () => {
  const data = load("verify.json");
  for (const c of data.cases) {
    test(c.name, () => assert.deepEqual(stkVerdict(c.threshold, c.callback_amount, c.stored_amount, c.query_code), { status: c.status, reason: c.reason }));
  }
  for (const c of data.c2b_cases) {
    test(`c2b ${c.name}`, () => assert.deepEqual(c2bVerdict(c.threshold, c.callback_amount, c.callback_receipt, c.query), { status: c.status, reason: c.reason }));
  }
  for (const [text, want] of Object.entries(data.valid)) test(`valid '${text}'`, () => assert.equal(parseVerifyAbove(text), want ?? undefined));
  for (const bad of data.invalid) test(`invalid ${bad}`, () => assert.throws(() => parseVerifyAbove(bad), /DARAJA_VERIFY_ABOVE/));
});

describe("reconcile", () => {
  for (const c of load("reconcile.json").cases) {
    test(c.name, () => {
      const out = reconcile(c.pull_pages.flatMap((p: unknown) => pullRows(p)), c.records);
      const e = c.expected;
      assert.equal(out.pulled, e.pulled);
      assert.equal(out.recorded, e.recorded);
      for (const k of ["missing", "unconfirmed", "amount_mismatch"] as const) assert.deepEqual(out[k].map((r) => r.receipt), e[k], k);
      assert.equal(out.skipped.length, e.skipped);
      for (const r of out.skipped) assert.deepEqual(Object.keys(r).sort(), ["index", "reason", "receipt"]);
    });
  }
});
