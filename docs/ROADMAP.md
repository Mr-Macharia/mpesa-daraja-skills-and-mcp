# Roadmap: 0.1.7

0.1.5 and 0.1.6 have shipped (see [CHANGELOG.md](../CHANGELOG.md)). 0.1.7 makes money paths safe under concurrency, adds the simulator, and adds spending budgets.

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
- invoices and reconciliation.

The full backlog lives in the maintainer's local ideas notes.
