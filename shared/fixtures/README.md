# Shared fixtures

Language-neutral test cases for the rules every M-Pesa Daraja client in this repo must follow. The Python package (`mcp-server/tests/test_fixtures.py`) and the Node library (`node/packages/mpesa-daraja/test/fixtures.test.ts`) both run them, so the two can't drift apart.

| File | Covers |
|---|---|
| `phones.json` | Phone normalisation to `2547XXXXXXXX` |
| `amounts.json` | Whole-shilling amounts and minimums |
| `stk_password.json` | STK password and EAT timestamps |
| `result_codes.json` | Every known error and result code, with its meaning |
| `validation.json` | Request-body validation, including Daraja's spellings (`RecieverIdentifierType`, `Occassion`) |
| `callbacks.json` | Callback parsing and correlation IDs |
| `guardrails.json` | Read-only mode, the live-money lock, the recipient allowlist, the approval threshold, idempotency |
| `idempotency.json` | One send per idempotency key (the `SENDING` reservation), which errors are UNKNOWN rather than FAILED, failures before sending, and callbacks that arrive before the reply is saved |
| `budgets.json` | Daily and monthly payout budgets in EAT, what counts as spent, approval to go over, duplicates never checked |
| `history.json` | Listing past requests (filters, newest first, `SENDING` shown as `UNKNOWN`) and phone masking (`2547****4149`) |
| `scenarios.json` | Simulator outcomes, magic phones and how a scenario is picked (header, scenario file, phone) |
| `callback_ips.json` | The `DARAJA_CALLBACK_IPS` source allowlist, CIDRs, IPv4-mapped IPv6, and when `X-Forwarded-For` counts |
| `verify.json` | `DARAJA_VERIFY_ABOVE`: when a successful STK callback needs a matching stored amount and an STK Query before `SUCCESS`, and when a C2B callback needs a matching Transaction Status answer |
| `untrusted.json` | Wrapping and cleaning customer-controlled fields (`BillRefNumber`, `AccountReference`, payer names, `TransactionDesc`, `Remarks`) in tool output |
| `reconcile.json` | Matching Pull Transactions rows to stored results by receipt: the three mismatch lists, duplicate receipts, malformed rows, multiple pages |

Each file starts with a `_doc` line describing how to read its cases. To change a rule, change the fixture first, then make both libraries pass.
