# n8n-nodes-daraja-mpesa

n8n community nodes for Safaricom M-Pesa Daraja, built on the [`mpesa-daraja`](https://www.npmjs.com/package/mpesa-daraja) Node library. The library is bundled in, so the package has no runtime dependencies, and CI runs n8n's community-package scan on every change.

- **M-Pesa Daraja**: STK Push, STK Push and Wait, STK Query, Get Result, B2C, B2B (Paybill, Till, KRA tax), Transaction Status, Account Balance, Reverse Transaction.
- **M-Pesa Trigger**: starts a workflow when Daraja posts a callback, and replies to Daraja straight away.

Install in n8n: **Settings → Community Nodes → Install** → `n8n-nodes-daraja-mpesa`.

## Setup

1. Add an **M-Pesa Daraja API** credential: environment, consumer key and secret, shortcode, passkey (STK), and initiator name and security credential (payouts, status, balance, reversal). **Test** fetches a token to check the key and secret.
2. Add an **M-Pesa Trigger** to a workflow and activate it. Copy its **Production URL**.
3. In each **M-Pesa Daraja** node, paste that URL into **Callback URL**. It must be public HTTPS.

## Rules that come with it

- **ACCEPTED is not paid.** STK Push returns `ACCEPTED`. Only the trigger's `SUCCESS`, STK Query or Transaction Status confirm a payment. STK Push and Wait waits for the final result.
- **Idempotency.** Give each charge or payout an **Idempotency Key**, such as the order ID. Running the node again with the same key returns the stored request instead of charging or paying twice. If a payout's outcome is `UNKNOWN`, check it with Get Result or Transaction Status before you decide anything.
- **Guardrails** on the credential: production is refused until **Allow Live Money Movement** is on; **Read Only**; **Allowed Recipients**; **Daily Budget** and **Monthly Budget** (whole shillings of B2C, B2B and tax payouts per EAT day and month; the **Get Spend** operation shows what is left); and every payout (B2C, B2B, reversal) needs **Approved** set to true, for example from a Wait or approval step. Never let an AI agent set it. Approval is required because of the crash limit below: it puts a human between a lost reservation and a second payment. With an [idempotency store](#idempotency-store) set, a node can turn on **Use Approval Threshold**, and then only payouts above the credential's **Approval Threshold (KES)** need it.
- A trigger result with status `UNKNOWN` came from a queue timeout.

## Use as an AI Agent tool

**M-Pesa Daraja** can be attached to an n8n **AI Agent** node as a tool (the trigger cannot). The agent fills the fields from the conversation. Keep these out of its hands:

- **Approved**: set it from a human approval step or fix it to false. An agent that can set it can pay anyone.
- **Use Approval Threshold**: leave it off, or fix it yourself. An agent that can set it can skip approval up to the threshold.
- **Idempotency Key**: map it from your order or invoice ID, not from the agent, so a retry reuses the same key.
- Report `ACCEPTED` to users as "sent", not "paid". Only Get Result, STK Query or Transaction Status confirms the outcome.

On older self-hosted n8n versions, set `N8N_COMMUNITY_PACKAGES_ALLOW_TOOL_USAGE=true` to offer community nodes as tools.

## Idempotency store

Optional, for payouts that may run in parallel or must survive a crash. On the **M-Pesa Daraja API** credential, set **Idempotency Store URL** and **Idempotency Store Token** to the HTTPS REST URL and token of a Redis REST API that takes a JSON command array (for example, an Upstash database). Every M-Pesa Daraja node using that credential then uses the store.

**Upgrading from 0.2.0:** the store had its own credential there. Copy its URL and token into the M-Pesa Daraja API credential. Until you do, nodes that had it attached refuse to run and send nothing. The store now applies to every node using that credential, so use the same store as before. Keys already claimed there stay claimed; in a different or empty store, a payout that was already sent can be sent again. If your nodes used different stores, give them separate M-Pesa Daraja API credentials.

If you relied on the approval threshold, also turn on **Use Approval Threshold** in each node that should use it. It is off by default, so every payout needs **Approved** until you do.

Before each send, the node claims `mpesa:<environment>:<shortcode>:<idempotency key>#<attempt>` with `SET ... NX`. Only one execution can win a claim, so parallel executions and a rerun after a crash cannot send the same key twice; the loser returns `UNKNOWN` and sends nothing (check the status, then reuse the same key). A FAILED payout re-sent with the same key claims the next attempt. If the store cannot be reached, nothing is sent. Claim keys never expire: keep them, since they are the record of what was sent.

To let small payouts run without **Approved**, set **Approval Threshold (KES)** on the M-Pesa credential and turn on **Use Approval Threshold** in the node: payouts above it still need **Approved**. An empty threshold means every payout still needs it. Without a store the threshold is ignored.

The store only claims keys. Results, the ledger and budgets stay in static data, so the budget limit below still applies.

## Limits

Sent requests and callback results live in the workflow's static data. That store protects a key within one execution and across executions that run one after another. Without an [idempotency store](#idempotency-store), it does not protect against:

- **Parallel executions.** Each execution works on its own copy of static data, so two executions running at the same time with the same idempotency key can both send, and the one that finishes last overwrites the other's record.
- **Crashes.** n8n saves static data only when an execution ends. If n8n stops mid-execution, the reservation is lost and a rerun can send again. Check the payout's status (Transaction Status) before rerunning.
- **Manual test runs.** n8n saves static data only for an active workflow's executions, so manual runs start empty every time.
- **Old callback results.** Only the latest 500 are kept.
- **Budgets** (with or without an idempotency store). Spend is counted from the same static data, so parallel executions can each spend the full budget.

Without a store, send payouts one at a time per workflow (for example, in production, set the workflow to run executions one by one). For concurrent or high-volume payouts, use the Node library with a database-backed store.

The trigger's URL ends in `/callback`, so it is accepted as a C2B Validation or Confirmation URL (Daraja rejects URLs containing words such as `mpesa` or `safaricom`). Your n8n host name must avoid those words too.

## Development

```bash
cd node && npm install && npm run build && npm test
```

`npm run lint:n8n -w n8n-nodes-daraja-mpesa` lints the TypeScript source with n8n's rules, which n8n's own scan does only after publishing.

To run n8n's scan of the built package locally, pack the package and scan the unpacked copy, as CI does (the scanner reads `npm pack --json`, whose output npm 12 changed, so use npm 10 or 11):

```bash
cd node && npm pack -w n8n-nodes-daraja-mpesa --pack-destination /tmp/n8n-scan
tar xzf /tmp/n8n-scan/*.tgz -C /tmp/n8n-scan
(cd /tmp/n8n-scan/package && "$OLDPWD/node_modules/.bin/scan-community-package" .)
```
