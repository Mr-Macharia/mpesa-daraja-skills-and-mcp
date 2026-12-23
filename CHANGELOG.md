# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- Two processes opening a new state database, or upgrading an old one, at the same moment (for example, the MCP server and the CLI) could fail with `database is locked` or `duplicate column name`. The second one now waits. Nothing was sent when this happened.
- `mpesa` commands no longer print a traceback when Daraja or the local simulator can't be reached. They say what could not be reached and, when it is certain, that the request was not sent.
- Waiting for an STK Push no longer stops when a status check hits a network error after Daraja accepted the push. It keeps asking until the timeout.
- The key check no longer says `credentials rejected` when it could not reach Daraja. It names the URL, and suggests `mpesa mock` for the simulator.
- Waiting for an STK Push (Python, Node and n8n) also continues when a status check gets HTTP 429 or a 5xx reply. In Node and n8n, a network error during a status check no longer ends the wait either.
- A payment whose connection was refused, or whose host name could not be found, is now stored as `FAILED` instead of `UNKNOWN` (Python, Node and n8n), because nothing was sent. The same key can be used again. A connection lost after opening, or a connection timeout, is still `UNKNOWN`.
- The error for a payment connection lost partway now names the URL. It still says to query before retrying.
- `DARAJA_SIMULATOR_URL` is checked when it is read. A malformed URL, or one with a username, password, query or fragment, gives a clear error that does not repeat the URL.

### Changed

- The Node library no longer follows HTTP redirects on Daraja POST requests. A redirected payment is stored as `UNKNOWN`.

## [n8n-nodes-daraja-mpesa 0.2.1] - 2026-12-23

An npm-only release. The Python package stays at `0.1.7`.

### Changed

- The idempotency store's URL and token are now fields on the **M-Pesa Daraja API** credential, because n8n allows one credential per node. **Breaking:** if you attached the separate **M-Pesa Idempotency Store (Redis REST)** credential from `0.2.0`, copy its URL and token across. Until then those nodes refuse to run and send nothing. The store now applies to every node using that credential, so read the package README's upgrade note first. The package no longer exports `MpesaIdempotencyRedis`.
- **Approval Threshold (KES)** now applies only in nodes that turn on the new **Use Approval Threshold** field. **Breaking:** it is off by default, so every payout needs **Approved** until you turn it on.

### Fixed

- The package's source now passes n8n's community-package scan, which `0.2.0` failed after publishing. CI runs the same source check on every pull request.

## [0.1.7] - 2026-12-21

### Added

- **Local M-Pesa simulator (no Safaricom account needed):** `DARAJA_ENV=simulator`, `mpesa mock`, and the Node in-process simulator (`mpesa-daraja/simulator`). Covers OAuth with expiring tokens, STK Push/Query, B2C, B2B, KRA tax, reversal, balance, status, C2B, Pull Transactions, QR, Ratiba and Bill Manager, with localhost callbacks, magic phones, scenario files, `X-Daraja-Sim-Scenario` headers, and `SIMULATED` labels on every result. Guide in [docs/simulator.md](docs/simulator.md).
- **Atomic idempotency reservation:** `reserve()` claims an idempotency key in a `SENDING` state before any request leaves the process (Python SQLite `BEGIN IMMEDIATE`, Node `Store.reserve`, n8n `StaticDataStore`), so concurrent calls and crashes between send and save never pay twice. Gateway 5xx errors without a Daraja `errorCode` are stored as `UNKNOWN`, never `FAILED`.
- **Payout budgets and spend reporting:** `DARAJA_DAILY_BUDGET` and `DARAJA_MONTHLY_BUDGET` (checked atomically at reservation in EAT, requiring human approval to go over), `mpesa spend`, `mpesa_spend`, Node `spend()`, and n8n **Get Spend**.
- **Request history and append-only approval log:** `mpesa history` (`--status`, `--kind`, `--since`, `--json`, `--csv`, masked phones unless `--full`), `mpesa history --approvals`, `mpesa_list_requests`, `mpesa_list_approvals`, and Node `listRequests()` / `listApprovals()`. SQLite triggers enforce that approval-log rows cannot be updated or deleted.
- **Wait for async results:** `--wait` and `wait=true` on B2C, B2B, reversal, account balance, and the new `mpesa check <receipt|id>` (Transaction Status) command, with automatic Transaction Status fallback for payouts and reversals.
- **Callback hardening:**
  - Untrusted payer-controlled fields (`BillRefNumber`, `AccountReference`, payer names, `TransactionDesc`, `Remarks`) are cleaned of control/bidi characters and wrapped in an `untrusted` block in tool output while stored raw.
  - `DARAJA_CALLBACK_IPS` (Python and Node `callbackIps`): optional IP/CIDR allowlist for incoming callbacks; non-matching sources get 403.
  - `DARAJA_VERIFY_ABOVE` (Python and Node `verifyAbove`): holds large STK and C2B success callbacks as `ACCEPTED` until STK Query or Transaction Status confirms the receipt and amount; mismatches become `UNKNOWN` and are flagged.
- **Per-client tokens in HTTP mode:** `DARAJA_MCP_TOKENS` gives each client its own named token scoped `read` (money and write tools hidden) or `pay`. Each payment record stores the client's name, shown in `mpesa history` and `mpesa_list_requests`. `DARAJA_MCP_TOKEN` keeps working as one client named `default`.
- **MCP resources and prompts:** `mpesa://codes/{code}`, `mpesa://requests/{id}`, `mpesa://requests?status=…`, and prompts `reconcile-today` and `diagnose-payment` (all read-only and available in read-only mode).
- **Reconciliation with Pull Transactions:** `mpesa reconcile --since --until` (`--json`, `--csv`), read-only `mpesa_reconcile`, and Node `reconcile()`, reporting missing, unconfirmed, and amount-mismatch receipts without modifying stored records.
- **New skills and checked exercises:**
  - `daraja-tutor` (chat-only tutor for the Gemini app and Claude.ai) with `mpesa skills export` and Antigravity CLI support in `mpesa init` / `mpesa skills install`.
  - `daraja-go-live` with dated, sourced facts on account types, documents, production products, B2C approval and first real payment.
  - `mpesa learn check <lesson>` (C1, K3, P2, C3) runs simulator scenarios against a learner's local receiver with hints naming the broken rule.
  - `license`, `metadata` (`kit-version`, `daraja-api`), and `allowed-tools` on read-only skills, plus skill-selection evals in CI.
- **Plain function-calling examples:** framework-free Anthropic Messages, OpenAI Chat Completions, and Node `mpesaTools` snippets in [docs/agent-frameworks.md](docs/agent-frameworks.md).
- **n8n external idempotency store and AI Agent tool mode:** `n8n-nodes-daraja-mpesa` (`0.2.0`) bundles `mpesa-daraja` with zero runtime dependencies, sets `usableAsTool: true`, runs `@n8n/scan-community-package` in CI, and adds an optional **M-Pesa Idempotency Store (Redis REST)** credential (`SET NX` before send).
- **Author metadata and citation:** Gichogu Macharia attribution across packages, website links, and `CITATION.cff`.

### Changed

- **Node `mpesa-daraja` (`0.2.0`):** **Breaking** for custom `Store` implementations, which must now implement `reserve()` (and `spent()` / `ledger()` when budgets are configured).
- **n8n (`0.2.0`):** the M-Pesa Trigger's webhook path is now `callback` instead of `mpesa`, so its Production URL works as a C2B Validation or Confirmation URL. **Breaking:** update any callback URL ending in `/mpesa` that you pasted into M-Pesa Daraja nodes or registered for C2B.
- **n8n (`0.2.0`):** without an external idempotency store attached, every payout (B2C, B2B, reversal) requires the node's **Approved** field regardless of amount, because n8n saves static data only when an execution ends. With the optional Redis REST idempotency store attached, the credential's **Approval Threshold (KES)** applies. **Breaking:** workflows without an external store need an approval step that sets Approved.

### Documented

- n8n: the static data store's limits (parallel executions, crashes, manual runs, the 500-result cap), now covered by tests.

## [0.1.6] - 2026-10-29

### Added

- `mpesa` with no command, in a terminal, opens a launcher: the icon, what is configured (environment, keys, callbacks, guardrails; no secrets) and an arrow-key menu of commands. Without a terminal it still prints the help.
- `mpesa pay stk` shows the payment as a live screen: sent, accepted by Daraja (marked "accepted is not paid"), waiting for the PIN with a timer, then the result and receipt. `--json` and non-terminal output are unchanged.
- `mpesa dev` is a live dashboard: the public URL, a callback log with success/failed/unknown totals, and the latest callback in full.
- `mpesa init` in a terminal is a styled wizard with a progress rail (Keys, Check, Save, Agents, Done) and hidden secret prompts.
- One look across the CLI and installers: the site's orange (`#e85d04`), the plugin icon drawn in the terminal, and rounded panels.

### Changed

- The one-line installers show the icon, quiet uv output (shown only on failure) and offer to run `mpesa init` (skip with `MPESA_NO_INIT=1`; never asked in CI).
- New dependency: `questionary` (arrow-key menus and prompts).

## [0.1.5] - 2026-10-29

### Added

- Guardrails: `DARAJA_READ_ONLY`, `DARAJA_APPROVAL_THRESHOLD` (payouts above it ask for approval in the chat via MCP elicitation) and `DARAJA_ALLOWED_RECIPIENTS`. B2C takes `refund_of` for refunds.
- HTTP mode: `mpesa serve --http` with a required bearer token (`DARAJA_MCP_TOKEN`), callbacks on the same port, and cautious hosted defaults. `Dockerfile`, `docker-compose.yml` with a Caddy HTTPS profile, and guides for self-hosting and n8n.
- Callback forwarding: `DARAJA_FORWARD_URL` and `DARAJA_FORWARD_SECRET` POST each callback on to your app with an HMAC signature, retried in the background.
- `daraja-payment-design` skill: the payment state machine, an append-only double-entry ledger schema, confirmation handling, reversals versus refunds, daily reconciliation, failure tests and a go-live checklist. Its `check_integration.py` scans a codebase for paid-on-`ResponseCode`, float amounts, non-unique receipts, slow callback handlers, hardcoded secrets and HTTP callback URLs.
- Use-case recipe skills: `daraja-checkout`, `daraja-payouts`, `daraja-paybill-collections`, `daraja-recurring-billing` and `daraja-agent-storefront` (with `sales_log.py` for agent-only sellers). Each works out what it can, then asks at most three questions.
- `daraja-teach-me` skill: a sandbox-only tutor with a learning roadmap by category, lessons that each end in a sandbox call and a check question, and a build-your-own-gateway track. It refuses production credentials.
- `mpesa_mcp.agent`: the server's tools and guardrails as plain Python tools for any agent framework, with an `approve` callback for payouts above the threshold. Adapters for LangChain, the OpenAI Agents SDK, Agno, Google ADK and CrewAI (extras `[langchain]`, `[openai-agents]`, `[agno]`, `[google-adk]`, `[crewai]`, or `[frameworks]` for all five).
- `shared/fixtures/`: language-neutral cases for phones, amounts, STK passwords, result codes, validation, callbacks and guardrails. The Python and Node packages both run them.
- The Node library **`mpesa-daraja`** (npm, 0.1.0): STK Push and Query, C2B, B2C, B2B, tax, status, balance, reversal and callbacks, with the same validation, idempotency and guardrails as the MCP server, agent tools (`mpesaTools`) and Vercel AI SDK tools (`mpesa-daraja/ai`). No runtime dependencies.
- n8n community nodes **`n8n-nodes-daraja-mpesa`** (npm, 0.1.0): an M-Pesa Daraja action node (STK Push and wait, query, Get Result, B2C, B2B, tax, status, balance, reversal) and an M-Pesa Trigger for callbacks, with the same idempotency and guardrails.
- The `mpesa` CLI: `init`, `status`, `dev`, `serve`, `up`, `pay stk|b2c|b2b|reverse`, `result`, `balance`, `explain`, `skills install`, `upgrade`, with `--json` output.

### Changed

- `mpesa --verbose` shows the HTTP requests to Daraja; they are hidden by default. A failed STK Push shows the `--key` to retry with.
- New `mpesa` CLI, installed by the `mpesa-daraja-mcp` package (`mpesa-daraja` on PyPI belongs to another project). `uvx mpesa-daraja-mcp` still starts the server. `setup` is now `init` (the old name still works).
- One-line installers: `install.sh` (macOS, Linux) and `install.ps1` (Windows) install uv if needed, then `uv tool install mpesa-daraja-mcp`.
- The receiver's log no longer shows the callback path token.

## [0.1.4] - 2026-10-25

### Added

- The Claude Code plugin now bundles the MCP server, so `/plugin install mpesa-daraja-skills --marketplace Mr-Macharia/mpesa-daraja-skills-and-mcp` gives you the skills and the tools in one step.
- CI validates every skill against the Agent Skills spec (`skills-ref validate`).
- `server.json` documents every environment variable the server reads, including `DARAJA_INITIATOR_PASSWORD`, `DARAJA_CERT_PATH`, `DARAJA_STATE_DB` and `DARAJA_OUTPUT_DIR`.
- Tests for every tool, and checks that every tool declares all four hints, every env var is documented, and `plugin.json` lists every skill.

### Changed

- Every tool now declares all four MCP hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`). `mpesa_bill_manager_cancel_invoice` is now marked destructive.

## [0.1.3] - 2026-10-21

### Changed

- The PyPI project page (`mcp-server/README.md`) now matches the main README: banner, who it's for, a copy-paste install prompt for agents, and a plain-language explanation of `DARAJA_TOOLSETS`.

## [0.1.2] - 2026-10-21

### Changed

- Environment variables are now named `DARAJA_*` (e.g. `DARAJA_ENV`, `DARAJA_CONSUMER_KEY`), since they configure the Daraja API. Rename `MPESA_*` keys in your `.env` or `config.env` to `DARAJA_*`.

## [0.1.1] - 2026-10-20

### Changed

- New README for the public launch: quick start, per-agent commands, supported-API table, FAQ. PyPI now shows it.
- Removed the pre-release "run from GitHub" notes, and corrected the tool count to 24.
- CI uses `actions/checkout@v5` and `actions/setup-python@v6`.

## [0.1.0] - 2026-10-20

First public release.

### Added

- **Skills:** 15 Agent Skills covering every major Daraja API:
  - a router skill;
  - auth, STK Push, C2B (with Pull Transactions) and B2C (with Pochi la Biashara);
  - B2B (with top-up and B2B Express Checkout) and tax remittance;
  - Transaction Status, Reversal and Account Balance;
  - Dynamic QR, Ratiba and Bill Manager;
  - callbacks, sandbox setup and go-live, credentials and security, troubleshooting.
- **Skills are self-contained.** Each one bundles the scripts it runs, so it installs on its own with `npx skills add` or as a single upload.
- **MCP server:** `mpesa-daraja-mcp`, with 24 `mpesa_*` tools:
  - `mpesa_stk_push_and_wait` returns the final outcome of a payment in one call;
  - `mpesa_get_result` reads final results;
  - an optional built-in callback receiver backed by SQLite.
- **Money safety:**
  - Uses the sandbox by default.
  - Production money movement requires `MPESA_ALLOW_LIVE_MONEY_MOVEMENT=true`.
  - Money tools are idempotent: a repeated idempotency key never pays twice.
  - Requests are validated before sending.
- **`MPESA_TOOLSETS`** loads only the tool groups you need. STK alone uses about 2,100 schema tokens instead of 6,300.
- **Distribution:**
  - PyPI package for `uvx mpesa-daraja-mcp`;
  - an MCP Registry entry (`server.json`);
  - a Claude Code plugin marketplace;
  - setup guides for Codex, Gemini CLI, Cursor, VS Code/Copilot and other MCP clients.
- **`mpesa-daraja-mcp setup`:** a guided setup.
  - Prompts for the Daraja keys, with hidden input for secrets.
  - Checks them live and saves them to a private config file (mode 600).
  - Offers to register the server with each agent it finds: Claude Code, Codex, Gemini CLI, Cursor.
- **`mpesa-daraja-mcp status`:** shows the configuration with values masked, and re-tests the keys.
- **Config files,** so `mcp add` needs no keys in the command. The server reads, highest priority first:
  1. environment variables;
  2. a project `.env` (`MPESA_*` lines only), or the file named by `MPESA_DOTENV`;
  3. the user config file.
- **`mpesa_setup_status` tool:** tells the agent what is missing for each toolset, and how the user can fix it, without revealing values.
- **Clear errors:**
  - The server starts even when unconfigured, and missing-key errors point to `setup` and the config file path.
  - Rejected keys get a plain explanation instead of a bare `HTTP 400`.
  - `mpesa_stk_query` keeps Safaricom's reply while a payment is processing, and answers from recorded results (including a callback's receipt) when it has them.

[Unreleased]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.7...HEAD
[0.1.7]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.6...v0.1.7
[0.1.6]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/releases/tag/v0.1.0
