# Roadmap: 0.1.7

0.1.5 and 0.1.6 have shipped (see [CHANGELOG.md](../CHANGELOG.md)). 0.1.7 makes money paths safe under concurrency, adds the simulator and spending budgets, and hardens the agent-facing surface (untrusted callback text, scoped tokens, approval log, MCP resources).

Work happens on the branch `release/0.1.7`, one commit per item, in the order below. `pytest mcp-server`, `python tools/sync_skills.py --check` and the `node/` tests pass at every commit. Nothing is pushed or tagged until the whole list is done.

## Principles

- We never hold users' credentials. Everything runs locally or self-hosted.
- The agent never reports "paid" until a confirmed result code `0` arrives.
- Python and Node behave the same, enforced by `shared/fixtures/`. A rule changes there first.
- Guardrails are enforced in code, never by asking the model.
- Money safety comes before features.

## Items, in build order

### 1. One payout per idempotency key, even under concurrency
- Reserve the key before sending, with an atomic insert in a new `SENDING` status. A record left in `SENDING` is treated like `UNKNOWN`.
- Add a "reserve" operation to the Node `Store` interface, and to `MemoryStore` and the n8n store.
- Store a 5xx response without a Daraja `errorCode` as `UNKNOWN`, not `FAILED`.

Done when: a test with two concurrent calls on the same key sends one request, in Python and Node; a test with a crash between send and save never resends; 502, 503 and 504 responses come back `UNKNOWN`.

### 2. n8n fixes
- Change the trigger's webhook path from `mpesa` to a path without C2B's forbidden words (`mpesa`, `m-pesa`, `safaricom`, `exec`, `cmd`, `sql`, `query`).
- Test whether parallel executions lose results or double-send through the static data store. Fix what the test shows, or document the limit in the node and README.

Done when: a test checks the generated URL against the forbidden words, and the concurrency behaviour is tested and fixed or documented.

### 3. Metadata and attribution
- The author's full name (with the handle) in `pyproject.toml`, each `package.json`, `plugin.json`, `marketplace.json` and the LICENSE files.
- `Homepage` and `Documentation` point to https://agent-kit.gichogumacharia.tech. Add `CITATION.cff`.

Done when: `twine check`, `npm pack --dry-run` and the packaging tests pass, and the version test still matches `pyproject.toml` and `server.json`.

### 4. History
- `mpesa history`, filtered by status, kind and date, with `--json` and `--csv`.
- A read-only MCP tool, `mpesa_list_requests`, and `listRequests` in the Node library.

Done when: tests cover the filters and the export, and the tool appears in read-only mode.

### 5. Waiting for results that arrive later
- `--wait` on `mpesa balance`, `mpesa pay b2c`, `mpesa pay b2b`, `mpesa pay reverse` and a new `mpesa check <receipt|id>` (Transaction Status; `mpesa status` stays the setup view).
- A `wait` option on the matching MCP tools and Node methods. For payouts and reversals with no callback after 30s, it asks Transaction Status once. Balance has no fallback. A wait that ends with no answer is `UNKNOWN`, never `FAILED`.

Done when: tests cover a callback arriving in time, no callback with the status fallback, and the timeout.

### 6. Simulator core
- `DARAJA_ENV=simulator`: a simulated world (customers with balances and PINs, shortcodes with balances, receipts in Safaricom's format) behind Daraja's real paths and payloads, with tokens that expire.
- Callbacks to any URL, `http://localhost` included, with no tunnel.
- Scenarios chosen per phone number, in a scenario file, or with a test header: success, cancelled (1032), timeout (1037), wrong PIN (2001), insufficient funds (1), duplicate callback, no callback, queue timeout.
- `mpesa mock` in Python and an in-process simulator in Node. Both read the same scenario files and pass `shared/fixtures/`. Every result is labelled `SIMULATED`.

Done when: every MCP tool and CLI command works in simulator mode; the scenarios above have tests in both languages; the README shows getting started with no Safaricom account.

### 7. Cost tracking and budgets
- **Tracking:**
  - money out by category, recipient and day;
  - money in;
  - M-Pesa fees from a dated tariff table.
- **Budgets:**
  - set by period (day, week, month) and scope (overall, category, recipient);
  - set with `mpesa budget set` or a `DARAJA_BUDGETS` setting;
  - each budget refuses, asks for approval, or alerts when crossed.
- **Checked atomically:** the budget check happens in the same step that reserves the payment key (item 1).
- **What agents see:** every money tool reports the budget left, and approval prompts say how much of the budget a payout uses.
- **Reports:** `mpesa spend` (with `--csv`), and a read-only `mpesa_spending_summary` tool.

Done when: two concurrent payouts can't overspend a budget (tested in both languages), and the refuse, approve and alert paths are tested.

### 8. A verified n8n node, usable as an AI Agent tool
- Bundle `mpesa-daraja` into the n8n package, so it has no runtime dependencies. Keep environment and file access out of the bundle.
- Set `usableAsTool: true`. In the tool version, the AI can't set `Approved`, and only read-only operations and STK Push are on until the credential allows payouts.
- Run n8n's linter and `@n8n/scan-community-package` in CI, then submit for verification.

Done when: the package installs with no dependencies, the scan passes, and a test shows the tool version can't set `Approved`.

### 9. Chat-only tutor
- A version of `daraja-teach-me` for chat apps that can't run commands, such as the Gemini app and Claude.ai. It uses the same lessons, shows real recorded responses from the fixtures, and links each lesson to the website.
- A downloadable file set, with upload steps for the Gemini app (Settings, then Skills) and Claude.ai.
- Add Antigravity CLI to `mpesa init` and `mpesa skills install`.

Done when: the skill passes `skills-ref validate`, and works in the Gemini app and Claude.ai on a manual check.

### 10. Callback text is untrusted
- Fields that customers or other parties control (`BillRefNumber`, `AccountReference`, payer names, `TransactionDesc`, `Remarks`) reach the model inside an `untrusted` block in tool output, trimmed and stripped of control characters, with a note saying they are data, not instructions. The same applies in Python and Node, set in `shared/fixtures/` first.
- `INSTRUCTIONS` tells the agent never to follow text found in those fields.

Done when: a fixture with an injection string in `BillRefNumber` comes back wrapped and cleaned in both languages, and the raw value still reaches the store unchanged.

### 11. Per-client tokens for the remote server
- `DARAJA_MCP_TOKENS` holds several tokens, each with a name and a scope: `read` (read-only tools) or `pay` (all tools, still behind the approval threshold and budgets). `DARAJA_MCP_TOKEN` keeps working as a single `read` token, unless `DARAJA_READ_ONLY=false`, in which case it gets `pay`.
- Each payment record stores the name of the client that requested it.
- Tokens are compared in constant time and never logged.

Done when: tests show a `read` token can't list or call money tools, a `pay` token can, an unknown token gets 401, and the old single-token setup behaves as before.

### 12. Callback source and amount checks
- An optional `DARAJA_CALLBACK_IPS` setting (IPs or CIDR ranges). When it is set, callbacks from other addresses get 403 and are logged. It is off by default, and the simulator ignores it.
- An optional `DARAJA_VERIFY_ABOVE` setting (KES). Successful STK and C2B results at or above it are confirmed with STK Query or Transaction Status before being recorded as `SUCCESS`. Until then they stay `ACCEPTED`. A confirmed result whose amount or receipt differs from the callback is recorded as `UNKNOWN` and flagged.

Done when: tests cover an allowed IP, a blocked IP, a verified amount, and a callback amount that doesn't match, in Python and Node.

### 13. Approval log
- Every payout decision (refused, approved, auto-approved under the threshold, over budget) is added to an append-only log in the store. Each entry holds the idempotency key, the client name (item 11), the summary shown, the decision and the time. Secrets are never included.
- `mpesa history --approvals` and a read-only `mpesa_list_approvals` tool, with `listApprovals` in Node.

Done when: tests show every guard path writes exactly one entry, and nothing can update or delete an entry.

### 14. MCP resources and prompts
- Resources:
  - `mpesa://codes/{code}`, which explains a result code;
  - `mpesa://requests/{id}`, one payment record;
  - `mpesa://requests?status=…`, recent history.
- Prompts:
  - `reconcile-today` (list `UNKNOWN` and `ACCEPTED` records, then check each one);
  - `diagnose-payment` (a receipt or id in, the explanation and the next step out).
- Read-only mode still exposes all of them.

Done when: an MCP client test lists and reads each resource and prompt, and the resources return the same data as the matching tools.

### 15. Plain function-calling example
- A section in `docs/agent-frameworks.md` that passes `mpesa_tools()` straight to the Anthropic Messages API and the OpenAI Chat Completions API, with no framework, and includes the tool-call loop. A matching snippet for `mpesaAiTools` in Node.

Done when: both Python snippets run against the simulator in a test.

### 16. Skill frontmatter and selection evals
- `license`, and `metadata` (kit version and Daraja API version), in every `SKILL.md`. `allowed-tools`, limited to the skill's own scripts, on the read-only skills: troubleshooting, tutor and teach-me.
- Evals for picking the right skill, covering the overlapping pairs (checkout and stk-push, payouts and b2c, recurring-billing and ratiba, paybill-collections and c2b). Each case says which skill should load and which should not.
- A runner for `evals/skill_evals.json` in CI, or `claude plugin eval` if it fits.
- Sharpen the descriptions until the selection evals pass.

Done when: `skills-ref validate` passes for all skills, the selection evals pass, and CI runs them.

### 17. Go-live skill
- A `daraja-go-live` skill, taking over from the checklist in `daraja-sandbox-setup`:
  - choosing Paybill, Till or Pochi, with what each costs;
  - the documents Safaricom asks for;
  - enabling API products on a production shortcode;
  - getting B2C approved;
  - production credentials and the certificate;
  - switching `DARAJA_ENV`;
  - a first payment with real money.
- Every fact about Safaricom's process shows the date it was last checked. Anything unconfirmed is marked as such, not guessed.
- The router (`mpesa-daraja`) and the tutor link to it, and both tutors get a lesson on going live.

Done when: the skill passes `skills-ref validate` and the selection evals (item 16), and every dated fact has a source.

### 18. Reconciling with Pull Transactions
- `mpesa reconcile --since --until` fetches the shortcode's C2B transactions with Pull Transactions. It works in production, on shortcodes Safaricom has registered for Pull, and in the simulator.
- It matches them to stored records by receipt number and reports three lists:
  - in Pull but not recorded;
  - recorded as `SUCCESS` but not in Pull;
  - in both, but with a different amount.
- `--json` and `--csv` output, a read-only `mpesa_reconcile` tool, and `reconcile` in Node. The matching rules and sample Pull responses go in `shared/fixtures/` first.
- It never changes a record. It only reports, and suggests `mpesa check <receipt>` for each mismatch.

Done when: fixtures with all three kinds of mismatch, duplicate receipts and a malformed row and a multi-page range pass in Python and Node, and the tool appears in read-only mode.

### 19. Checked exercises
- `mpesa learn check <lesson>` runs a simulator scenario against the learner's own code and reports pass or fail, with a hint. It covers:
  - C1, STK Push: their callback records `SUCCESS` only on result code `0`;
  - K3, duplicate callbacks: one record for two callbacks;
  - P2, timeouts and unknown outcomes: a queue timeout leaves the record `UNKNOWN`, with no resend;
  - C3, Paybill and Till: validation rejects a bad account reference.
- The learner gives the URL of their receiver, which runs on `http://localhost`. The check reads results only from what the receiver returns and from the simulator's log.
- `daraja-teach-me` offers the check at the end of each of these lessons. `daraja-tutor` (chat only) describes what the check would test instead.

Done when: each exercise has a passing and a failing reference receiver in its tests, and the hints name the rule that was broken.

## Release
After review: bump `mcp-server/pyproject.toml`, `mcp-server/server.json` and the npm package versions together, update the CHANGELOG, merge into `main`, tag `v0.1.7`, and publish all packages on the same day.

## Later
Planned, but not in 0.1.7:
- platform mode, for one app serving many tills;
- the browser relay and lessons using your own keys;
- starter apps;
- ready-made agents;
- `mpesa ui`;
- refund and bulk payout tools;
- invoices;
- statement CSV import (needs a real org-portal sample);
- accounting exports (QuickBooks, Xero, Odoo, Zoho), with fees on their own line;
- a daily summary for business owners (`mpesa report --daily`, email or n8n);
- runbooks for staff: "customer says they paid", wrong payout, leaked key, Daraja outage;
- saved tutor progress (`~/.mpesa/progress.json`);
- lessons in Swahili, starting with Foundations.

The full backlog lives in the maintainer's local ideas notes.
