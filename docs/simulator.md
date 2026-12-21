# The M-Pesa simulator

Try every API with no Safaricom account, no keys and no tunnel. The simulator copies Daraja's paths and payloads, keeps a small world of customers and shortcodes, and posts callbacks to any URL, `http://localhost` included. Every result is labelled `SIMULATED`. No real money moves.

It shows how your code handles Daraja's responses. It does not prove how the real sandbox or production will behave, so test there before going live.

## Start it (Python)

```bash
uvx mpesa-daraja-mcp mock     # or `mpesa mock` if installed
```

In another terminal:

```bash
export DARAJA_ENV=simulator
export DARAJA_CALLBACK_BASE_URL=http://localhost:8787   # any local URL
mpesa pay stk 254712345678 1
```

The result shows `SUCCESS`, a receipt, and `note  SIMULATED: local simulator, no real money moved`.

You don't need keys: any consumer key works, and shortcode `174379` with its sandbox passkey is the default.

| `mpesa mock` option | Default | |
|---|---|---|
| `--host` | `127.0.0.1` | Other addresses let other machines use it, including as a relay that POSTs to any URL. Keep the default |
| `--port` | `8790` | If you change it, set `DARAJA_SIMULATOR_URL=http://127.0.0.1:<port>` |
| `--token-ttl` | `3599` | Seconds each OAuth token lasts. Small values test token refresh |
| `--scenarios` | none | Scenario file, see below |

## With an agent (MCP server)

Keep `mpesa mock` running and give the MCP server these settings in your client config:

```
DARAJA_ENV=simulator
DARAJA_CALLBACK_LISTEN=127.0.0.1:8787
DARAJA_CALLBACK_BASE_URL=http://127.0.0.1:8787
```

The built-in receiver gets the callbacks, so `mpesa_stk_push_and_wait` and the other `wait` options work. Every tool result carries `simulated: true`. The guardrails (`DARAJA_READ_ONLY`, approval threshold, allowed recipients) still apply.

## The world

- Customers start with KES 10,000 and shortcodes with KES 1,000,000. Money moves between them: an STK payment takes from the customer, B2C pays the customer, a reversal moves money back.
- Receipts use Safaricom's format.
- Tokens expire after `--token-ttl` seconds.
- State lives in memory. Restarting `mpesa mock` resets it.

## Choosing an outcome

These phone numbers pick an outcome. Any other number pays.

| Phone | Outcome | Name |
|---|---|---|
| `254700001032` | `1032` cancelled by the customer | `cancelled` |
| `254700001037` | `1037` phone unreachable | `unreachable` |
| `254700002001` | `2001` wrong PIN | `wrong_pin` |
| `254700000001` | `1` insufficient funds | `insufficient_funds` |
| `254700000002` | Paid, callback sent twice | `duplicate_callback` |
| `254700000003` | Paid, no callback (use STK Query) | `no_callback` |
| `254700000004` | Queue timeout (B2C and other async APIs) | `queue_timeout` |

A scenario file overrides them per phone, with an optional delay in seconds:

```json
{"rules": [{"phone": "254712345678", "outcome": "cancelled", "delay": 5}]}
```

```bash
mpesa mock --scenarios scenarios.json
```

Phones must be `2547…`. Unknown outcomes or keys stop the simulator with the rule number. The first matching rule wins.

Tests can also send the header `X-Daraja-Sim-Scenario: <name>` (case-sensitive). The order is header, then file rule, then magic phone, then success. Python and Node share these rules in [shared/fixtures/scenarios.json](../shared/fixtures/scenarios.json).

## Checking your own receiver

`mpesa learn check <C1|K3|P2|C3> --url http://localhost:<port>` posts simulated callbacks to your receiver and reads back what it recorded through `GET /records/<id>`. The routes it expects are in [the receiver contract](../skills/daraja-teach-me/lessons.md#the-receiver-contract-for-mpesa-learn-check). For P2 it starts its own simulator and prints the URL; any B2C your app sends there during the check counts as a resend.

## Node, in process

The Node library runs the same world inside your process, with no server: `new Daraja({ env: "simulator", ... })`. See [the Node README](../node/packages/mpesa-daraja/README.md#simulator).

## Moving to the sandbox

Create a Daraja sandbox app ([chapter 7](07-sandbox-setup.md)), run `mpesa init` with its keys, and set `DARAJA_ENV=sandbox`. Sandbox callbacks need a public HTTPS URL, so start a tunnel (`mpesa dev`).
