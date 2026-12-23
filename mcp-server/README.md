<div align="center">

<img src="https://raw.githubusercontent.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/main/docs/diagrams/banner.svg" alt="M-Pesa Daraja Agent Kit: Agent Skills and an MCP server for Safaricom's Daraja API. You ask your agent to charge a phone number; the customer gets an M-Pesa PIN prompt; the agent reports SUCCESS with the receipt number." width="100%">

# mpesa-daraja

> Renamed from `mpesa-daraja-mcp` in 0.1.5. The old package name still installs this one.

**An open-source MCP server and `mpesa` CLI that let AI agents call Safaricom's M-Pesa Daraja API safely. Part of the [M-Pesa Daraja Agent Kit](https://agent-kit.gichogumacharia.tech/).**

</div>

<!-- mcp-name: io.github.Mr-Macharia/mpesa-daraja-mcp -->

An [MCP](https://modelcontextprotocol.io) server that exposes Safaricom's Daraja APIs as tools, so an agent (Claude Code, Codex, Cursor, Gemini CLI, any MCP client) can collect payments, check whether they went through, and operate M-Pesa from a chat. It starts in the **sandbox**, and nothing live happens until you switch it on.

It pairs with the [Agent Skills](https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/tree/main/skills) in the same kit: the skills teach an agent *how* to integrate M-Pesa, and this server lets it *call* Daraja. You can use either on its own.

## Who it's for

- **Developers** building payment integrations: ask your agent to run a request against the sandbox and read the real response.
- **Learners** finding out how the Daraja API works: send real requests to a safe test environment and see what comes back.
- **Businesses and teams** that want an AI agent to handle payments: collecting them, checking whether they went through, and reconciling them.

## Install

**Let your agent do it.** Paste this into Claude Code, Codex, Cursor, Gemini CLI or any coding agent:

```text
Add the M-Pesa Daraja MCP server to yourself, named "mpesa", with the command: uvx mpesa-daraja-mcp
It needs no keys in your config. If uv is missing, tell me how to install it first.
Don't ask me for my Daraja keys. Tell me to run `uvx mpesa-daraja-mcp init` in my own terminal,
which saves them privately, then to restart you.
After I restart you, call mpesa_check_credentials and tell me if everything works.
```

**Or do it yourself.** You need [uv](https://docs.astral.sh/uv/). The wizard asks for your [Daraja](https://developer.safaricom.co.ke/) keys (secrets are typed hidden), checks them live with Safaricom, saves them to a file only you can read, and registers the server with Claude Code, Codex, Gemini CLI or Cursor:

```bash
uvx mpesa-daraja-mcp init
```

Then restart your agent and ask: *"Check my M-Pesa credentials, then send a KES 1 STK push to 0712345678 and tell me when it's paid."* The full Agent Kit, with the skills and more examples, is in the [main README](https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp#readme).

## Tools

| Tool | Daraja API | Moves money |
|---|---|---|
| `mpesa_explain_code` | — offline error/result code lookup | |
| `mpesa_normalize_phone` | — offline `07…` → `2547…` | |
| `mpesa_generate_stk_password` | — offline Password + EAT Timestamp | |
| `mpesa_parse_callback` | — offline parse of any callback payload | |
| `mpesa_setup_status` | — offline: what's configured and missing per toolset (no values) | |
| `mpesa_check_credentials` | OAuth token (never returned) | |
| `mpesa_get_result` | Final status by idempotency key or any Daraja ID (from captured callbacks; STK falls back to STK Query) | |
| `mpesa_list_requests` | Past requests from the store, newest first, filtered by status, kind and time, each with its latest result (phones masked) | |
| `mpesa_list_approvals` | The append-only approval log: every payout guard decision (refused, approved, auto-approved, over-budget) with key, client name, summary and time (phones masked) | |
| `mpesa_spend` | Budgeted payouts from the store per EAT day, month and kind, plus what is left of daily/monthly budgets | |
| `mpesa_stk_push_and_wait` | M-Pesa Express: push, then wait for callback / poll query; returns SUCCESS, FAILED or UNKNOWN | ✅ |
| `mpesa_stk_push` / `mpesa_stk_query` | M-Pesa Express, fire-and-forget / status | ✅ / |
| `mpesa_c2b_register_urls` / `mpesa_c2b_simulate` | C2B v2 (simulate = sandbox only) | |
| `mpesa_pull_transactions` / `mpesa_reconcile` | Pull Transactions query / read-only reconciliation against local receipts | |
| `mpesa_b2c_payment` | B2C v3, B2Pochi | ✅ |
| `mpesa_b2b_payment` | BusinessPayBill, BusinessBuyGoods, BusinessPayToBulk (B2C top-up), PayTaxToKRA | ✅ |
| `mpesa_b2b_express_checkout` | B2B USSD push | ✅ |
| `mpesa_transaction_status` / `mpesa_account_balance` | Status / Balance (async result) | |
| `mpesa_reverse_transaction` | Reversal | ✅ |
| `mpesa_generate_dynamic_qr` | Dynamic QR, saved as a PNG file (path returned, not the image) | |
| `mpesa_ratiba_create_standing_order` | M-Pesa Ratiba | ✅ |
| `mpesa_bill_manager_optin` / `mpesa_bill_manager_send_invoice` / `mpesa_bill_manager_cancel_invoice` | Bill Manager | |

Tool annotations mark money-moving tools as `destructiveHint`, so MCP clients ask for approval.

## Resources and prompts

Clients that support MCP resources and prompts get these too. They read the local store only, never call Daraja, and stay available with `DARAJA_READ_ONLY=true`.

| Resource | Same data as |
|---|---|
| `mpesa://codes/{code}` | `mpesa_explain_code` |
| `mpesa://requests/{id}` | `mpesa_get_result` with `refresh=false` |
| `mpesa://requests?status=…` | `mpesa_list_requests` (`status` optional) |

Prompts: `reconcile-today` checks today's `UNKNOWN` and `ACCEPTED` requests one by one, and `diagnose-payment` (argument `ref`: a receipt or ID) explains a payment and gives the next step.

## Safety

- Defaults to the **sandbox**.
- In production, money-moving tools refuse to run unless `DARAJA_ALLOW_LIVE_MONEY_MOVEMENT=true`.
- Optional guardrails, all off until set:
  - `DARAJA_READ_ONLY=true` hides every tool that moves money or writes. Use it for support bots, reconciliation and learning.
  - `DARAJA_APPROVAL_THRESHOLD=5000`: B2C, B2B, tax and reversals above KES 5,000 pause for a yes/no in the chat (MCP elicitation). Clients that can't show the prompt get a refusal, and nothing is sent. Collections (STK, B2B Express, Ratiba) never prompt, because the payer enters their own PIN.
  - `DARAJA_ALLOWED_RECIPIENTS=0712345678,600000`: payouts may go only to these phones and shortcodes.
  - For a B2C refund, pass `refund_of` with the original M-Pesa receipt; it appears in the approval prompt and the remarks.
- Callback URLs must be HTTPS; C2B URLs with `mpesa`/`safaricom` in them are rejected up front.
- Tokens and secrets are never returned in tool output.
- Responses with `ResponseCode "0"` are tagged `_note: ACCEPTED for processing only`, so the agent does not report them as completed payments.
- **Idempotent money tools.** Each request is stored under an idempotency key. Repeating the key returns the stored request (`duplicate: true`) instead of paying again.
  - Only a definitively FAILED request is re-sent.
  - ACCEPTED or UNKNOWN requests (queue timeouts, network errors after connecting, gateway 5xx errors with no Daraja `errorCode`) are never re-sent until their result is known.
  - The key is reserved before the request is sent, so two calls racing on the same key, or a crash between sending and saving, still send only once.
  - B2C, B2B and B2B Express require an explicit `idempotency_key`, e.g. `refund-order-1042`. Reversal, tax and Ratiba derive one from the transaction ID, the PRN and phone + name respectively. For STK the key is optional.

## Configuration

| Variable | Required | Notes |
|---|---|---|
| `DARAJA_ENV` | | `sandbox` (default), `production`, or `simulator` (run `mpesa mock`) |
| `DARAJA_SIMULATOR_URL` | | Simulator URL when `DARAJA_ENV=simulator` (default `http://127.0.0.1:8790`) |
| `DARAJA_CONSUMER_KEY`, `DARAJA_CONSUMER_SECRET` | ✅ | From your Daraja app |
| `DARAJA_SHORTCODE` | most tools | Paybill / store number (`174379` in sandbox) |
| `DARAJA_PASSKEY` | STK | Lipa na M-Pesa passkey |
| `DARAJA_INITIATOR_NAME` | B2C/B2B/status/balance/reversal | API operator username |
| `DARAJA_SECURITY_CREDENTIAL` | same | Pre-encrypted credential, **or** set the next two |
| `DARAJA_INITIATOR_PASSWORD` + `DARAJA_CERT_PATH` | | Server encrypts the password with the cert at startup |
| `DARAJA_CALLBACK_BASE_URL` | | e.g. `https://abc.ngrok-free.app`; tools append `/mpesa/stk/callback`, `/mpesa/b2c/result`, … |
| `DARAJA_ALLOW_LIVE_MONEY_MOVEMENT` | | `true` to allow production charges/payouts |
| `DARAJA_CALLBACK_LISTEN` | | e.g. `127.0.0.1:8787`: starts the built-in callback receiver |
| `DARAJA_CALLBACK_TOKEN` | with receiver | 16+ random characters. Callback URLs become `<base>/cb/<token>/…` |
| `DARAJA_CALLBACK_IPS` | no | Comma-separated IPs or CIDR ranges allowed to post callbacks; others get 403 and nothing is stored. Use the ranges Safaricom gives you. `X-Forwarded-For` counts only from a loopback or private peer (your proxy), last entry only. Ignored by the simulator |
| `DARAJA_VERIFY_ABOVE` | no | Whole KES. A successful STK callback at or above it stays `ACCEPTED` until STK Query confirms it and its amount matches the amount sent; a mismatch becomes `UNKNOWN` with a `verification` note. The check runs when you read the result (`mpesa_get_result`, `mpesa_stk_query`, `mpesa_stk_push_and_wait`). A successful C2B callback at or above it stays `ACCEPTED` until `mpesa_get_result` sends a Transaction Status query and its answer (on the ResultURL) shows the receipt `Completed` with the same receipt and amount; anything else becomes `UNKNOWN`. Off when empty |
| `DARAJA_STATE_DB` | | SQLite file for requests and results (default `~/.mpesa-mcp/state.db`) |
| `DARAJA_TOOLSETS` | | Comma list of `stk,c2b,payouts,ops,qr,ratiba,billmanager` (`core` is always on). Default: all |
| `DARAJA_READ_ONLY` | | `true` hides every tool that moves money or writes |
| `DARAJA_APPROVAL_THRESHOLD` | | Payouts above this many shillings need a yes in the chat |
| `DARAJA_DAILY_BUDGET` | | Most shillings B2C, B2B and tax payouts may spend per EAT day; going over needs a yes in the chat |
| `DARAJA_MONTHLY_BUDGET` | | The same per EAT calendar month; `mpesa spend` shows the totals |
| `DARAJA_ALLOWED_RECIPIENTS` | | Comma list of phones/shortcodes that payouts may go to |
| `DARAJA_OUTPUT_DIR` | | Where QR PNGs are saved (default `~/.mpesa-mcp/qr`) |
| `DARAJA_FORWARD_URL` | | Your app's endpoint. Each callback is POSTed on to it, signed. See [forwarding](https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/blob/main/docs/forwarding.md) |
| `DARAJA_FORWARD_SECRET` | with forwarding | 16+ random characters, used for the `X-Mpesa-Signature` HMAC |
| `DARAJA_MCP_TOKEN` | HTTP mode | 32+ random characters; clients send `Authorization: Bearer <token>` |
| `DARAJA_MCP_TOKENS` | HTTP mode, instead of `DARAJA_MCP_TOKEN` | One token per client: `name:scope:token,…`, scope `read` (no money tools) or `pay` |
| `DARAJA_MCP_HOST`, `DARAJA_MCP_PORT` | | HTTP mode bind address and port (default `127.0.0.1:8000`) |

## Commands and configuration files

Install once with `uv tool install mpesa-daraja-mcp` to get the `mpesa` command (or prefix any command with `uvx mpesa-daraja-mcp` instead of `mpesa`):

```bash
mpesa init                 # guided: keys (hidden input), live check, save, register with your agents
mpesa status               # what's configured (masked), the guardrails, and a live key check
mpesa dev                  # callback receiver + tunnel (cloudflared or ngrok) + a live log of callbacks
mpesa serve [--http]       # the MCP server: stdio for local agents, HTTP for remote ones
mpesa up --domain pay.example.com   # self-host with Docker and automatic HTTPS
mpesa pay stk 0712345678 10 --ref order-42     # waits for the PIN and shows the outcome
mpesa pay b2c 0712345678 500 --key refund-42 --refund-of NLJ7RT61SV [--wait]
mpesa check NLJ7RT61SV --wait   # Transaction Status by receipt, OriginatorConversationID or key
mpesa result <id>   ·   mpesa balance --wait   ·   mpesa explain 1032
mpesa history --since 7d [--status FAILED] [--csv > history.csv]   # phones masked unless --full
mpesa history --approvals [--json|--csv]                          # every payout guard decision
mpesa spend [--csv]                                               # payout totals and budget left
mpesa reconcile --since today [--until …] [--json|--csv]          # compare Pull Transactions to local store
mpesa mock [--port 8790] [--scenarios file.json]                  # local M-Pesa simulator (no account needed)
mpesa learn check C1 --url http://localhost:8000                  # check a local receiver against a lesson
mpesa skills install       # copy the Agent Skills into Claude Code, Codex, Cursor, …
mpesa upgrade
```

Every data command takes `--json`, and `mpesa --verbose …` logs each HTTP request to Daraja. A failed STK Push shows the `--key` to retry it with. Payments use the same guardrails as the MCP tools, and approvals are asked in the terminal. `uvx mpesa-daraja-mcp` with no arguments is the MCP server on stdio, which is what your agent runs.

The server needs no flags or environment variables in your agent's config. Settings are read in this order, highest first:

1. **Environment variables**, e.g. from the client's `env` block.
2. **A project `.env`** in the folder the agent starts the server in, or the file named by `DARAJA_DOTENV`. Only `DARAJA_*` lines are read.
3. **The user config file** that `setup` writes: `~/.config/mpesa-daraja-mcp/config.env` (Windows: `%APPDATA%\mpesa-daraja-mcp\config.env`; override the folder with `DARAJA_CONFIG_DIR`). It is readable only by you.

The server starts even when unconfigured. Tools then explain what's missing, and `mpesa_setup_status` lists the gaps for each toolset without revealing any values.

To register by hand: `claude mcp add --scope user mpesa -- uvx mpesa-daraja-mcp`. Every other agent is covered in [docs/clients.md](https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/blob/main/docs/clients.md). The `mpesa-daraja` and `mpesa-mcp` commands are aliases.

## Remote access (HTTP mode)

`mpesa serve --http` serves MCP at `/mcp` and Daraja callbacks at `/cb/<token>/…` on one port, for n8n, cloud agents and teammates. It needs `DARAJA_MCP_TOKEN`, or `DARAJA_MCP_TOKENS` for one named token per client, and starts read-only with every payout needing approval unless you say otherwise. Docker, HTTPS and n8n guides: https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/blob/main/docs/self-hosting.md

## Results and callbacks

Every money or async tool returns one shape:

```json
{"status": "ACCEPTED | SUCCESS | FAILED | UNKNOWN", "message": "...", "idempotency_key": "...",
 "duplicate": false, "ids": {"checkout_request_id": "..."}, "receipt": "...", "result_code": "...",
 "explanation": "...", "raw": {}}
```

To let the agent see final results, enable the **built-in receiver**:

```bash
export DARAJA_CALLBACK_LISTEN=127.0.0.1:8787
export DARAJA_CALLBACK_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(24))")
ngrok http 8787                        # sandbox; use a reverse proxy with TLS in production
export DARAJA_CALLBACK_BASE_URL=https://<tunnel-host>
```

Callbacks are stored in `DARAJA_STATE_DB`:
- `mpesa_get_result(id)` reads them.
- `mpesa_stk_push_and_wait` returns the final outcome in one call.
- Queue-timeout callbacks are recorded as UNKNOWN.
- C2B validation requests are always accepted. Use your own receiver if you need to reject payments.

Without the receiver, `mpesa_stk_push_and_wait` still works through STK Query. For other APIs, paste a received payload into `mpesa_parse_callback`.

## Load only the tools you need

Every tool the server offers takes up space in your agent's context, even when it's never called. Set `DARAJA_TOOLSETS` to the groups you use, and the agent sees only those tools. The basic tools (`core`) are always on; leave the setting unset to load everything.

| Setting | You get | Good for |
|---|---|---|
| unset (default) | all 28 tools | exploring everything |
| `stk` | the basic tools plus the 3 STK Push tools | a shop that only takes STK payments |
| `stk,payouts` | the above, plus B2C, B2B and B2B Express | a platform that collects and pays out |
| `stk,c2b,ops` | STK, C2B, then transaction status, balance and reversal | reconciliation and support |

The groups are `stk`, `c2b`, `payouts`, `ops`, `qr`, `ratiba` and `billmanager`.

## Use from LangChain, the OpenAI Agents SDK, Agno, Google ADK, CrewAI or your own agent

The same tools and guardrails work without a server: `from mpesa_mcp.agent import mpesa_tools`, or the adapters in `mpesa_mcp.integrations` (`pip install "mpesa-daraja-mcp[langchain]"`, or `[openai-agents]`, `[agno]`, `[google-adk]`, `[crewai]`). See [docs/agent-frameworks.md](https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/blob/main/docs/agent-frameworks.md).

## Development

```bash
pip install -e ".[dev]"
pytest
```
Tests use `respx` to mock Daraja. Nothing hits the network.

## License

[MIT](https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/blob/main/LICENSE) © 2026 Gichogu Macharia. An independent open-source project, not affiliated with or endorsed by Safaricom PLC. M-Pesa and Daraja are trademarks of Safaricom PLC.
