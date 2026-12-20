---
name: daraja-go-live
description: "Takes a working Safaricom Daraja sandbox integration to production: choosing a Paybill, Till or Pochi la Biashara and what each costs, the documents Safaricom asks for, the Daraja portal Go Live flow, getting B2C and B2B enabled, production keys, passkey and certificate, switching DARAJA_ENV to production, and a first payment with real money. Every process fact is dated and sourced, and anything unconfirmed is marked. Use when preparing to go live, applying for a Paybill or Till for M-Pesa API use, or when production calls fail after sandbox worked."
license: MIT
metadata:
  kit-version: "0.1.6"
  daraja-api: "v1; C2B v2; B2C v3"
---

# Going live on Daraja

Safaricom changes its process and prices without notice, and few of them are published where they can be checked. So:

- Every fact about Safaricom's process below says when it was checked and where it came from: see [sources.md](sources.md).
- **Unconfirmed** means only third-party guides say it, or they disagree. Tell the user to confirm it with Safaricom before relying on it. Do not state it as fact, and do not fill gaps with guesses.
- When the user has newer information from Safaricom, theirs wins.

Before going live, review the integration with `daraja-payment-design` (state machine, ledger, reconciliation). This skill covers the Safaricom side.

## 1. Choose the account: Paybill, Till or Pochi

| | Paybill | Till (Buy Goods) | Pochi la Biashara |
|---|---|---|---|
| Customer enters | business number + account number | till number | phone number |
| Fits | invoices, accounts, many customers | shop counter, one-off sales | sole traders without a registered business |
| Daraja go-live | yes [S1] | yes, using the **store (head-office) number**, not the till number. Unconfirmed [S2] | Unconfirmed: no source shows Pochi as a Daraja production shortcode [S5] |
| Cost | Unconfirmed: about KES 1,800 to set up and KES 100 a month [S1]; per-payment tariff bands up to KES 108 [S4] | Unconfirmed: no monthly fee, merchant pays about 0.5–0.55% capped at KES 200 [S1][S4] | Unconfirmed: promotional customer tariff ran 1 Aug – 31 Oct 2026; rates after that unknown [S5] |

Rules that hold regardless of price:
- A **personal** Paybill or Till can't be used for API integration. Unconfirmed [S3].
- Paying *out* to customers (B2C) needs a shortcode able to disburse funds. A collections-only Till cannot pay out. Unconfirmed [S2]. Use `daraja-b2c`.

Prices change and promotions end: send the user to Safaricom's current tariff for their account type rather than quoting a number as final.

## 2. Documents

Sources disagree on the exact list [S3][S6], so treat it as a starting checklist, not the final word:

```
- [ ] Signed application form (Paybill or Till), and the signed tariff guide for a Paybill
- [ ] ID or passport of each administrator/director
- [ ] KRA PIN certificate
- [ ] Business registration certificate or permit; for a company, certificate of incorporation, CR12 and board resolution
- [ ] Bank letter or cancelled cheque for the settlement account
- [ ] M-Pesa Business Administrator (org-portal admin) form
- [ ] A Safaricom line registered to the applicant, to manage the account
```

All Unconfirmed [S3][S6]. Applications go through the M-Pesa for Business portal, by email, or at a Safaricom shop [S3][S6]. Reported processing time: 24–72 hours once documents are complete. Unconfirmed [S3][S6].

## 3. Enable API products on the production shortcode

Steps as reported by third parties; the screens may have changed. Unconfirmed [S1][S2]:

1. The org-portal (`org.ke.m-pesa.com`) must have a **Business Administrator or Business Manager** user. Daraja asks for this username (case-sensitive) and sends a one-time code to that person's Safaricom line [S2].
2. On `developer.safaricom.co.ke`, open **Go Live**, enter the shortcode, organisation name and that username, and confirm the OTP [S1][S2].
3. Choose the products the app needs (M-Pesa Express, C2B, Transaction Status and so on). Calling a product the production app doesn't have fails even with a valid token.
4. Wait for approval. Reported times range from 24 hours to 10 working days. Unconfirmed [S1][S2].

## 4. B2C and B2B

B2C and B2B are not enabled by the Go Live flow alone. Safaricom enables them separately on request, reportedly via `apisupport@safaricom.co.ke`. Unconfirmed [S2]. Before asking:
- an **API operator (initiator)** exists on the org portal with the roles the APIs need (B2C, Transaction Status, Account Balance, Reversal);
- the shortcode can disburse (section 1);
- the account is funded: B2C pays out of the utility account (see `daraja-b2b` BusinessPayToBulk to top it up).

Other products reported as needing a separate request: C2B external validation, Pull Transactions, Ratiba, Bill Manager. Unconfirmed [S2].

## 5. Production credentials and the certificate

Four things change from the sandbox [S1]:

| | Sandbox | Production |
|---|---|---|
| Base URL | `https://sandbox.safaricom.co.ke` | `https://api.safaricom.co.ke` [S7] |
| Consumer key and secret | sandbox app | production app, new values |
| M-Pesa Express passkey | public test passkey | unique to your shortcode, sent by Safaricom |
| Shortcode | `174379` / `600xxx` | your own |

And for initiator APIs:
- Regenerate the **SecurityCredential** with the **production** certificate from the Daraja portal and the production initiator password (`daraja-credentials-security`). A sandbox-certificate credential fails with `2001` or `8006` in production.
- Keep production secrets in a secret manager, separate from sandbox. Never log or commit them.
- Register C2B URLs once on the production shortcode, and only on your own domain with public HTTPS and a valid certificate: no tunnels. Re-registering in production needs Safaricom to delete the old URLs first (`500.003.1001`).

## 6. Switch `DARAJA_ENV`

With this kit's `mpesa` CLI and MCP server [S7]:

```dotenv
DARAJA_ENV=production
DARAJA_CONSUMER_KEY=...          # production app
DARAJA_CONSUMER_SECRET=...
DARAJA_SHORTCODE=...             # your own
# Money-moving tools refuse in production until this is set:
DARAJA_ALLOW_LIVE_MONEY_MOVEMENT=true
```

Leave `DARAJA_ALLOW_LIVE_MONEY_MOVEMENT` unset for a read-only first day if only status and balance checks are needed. Then run `mpesa_check_credentials` (or the token check in `daraja-auth`): a token proves the keys, not the products.

## 7. First payment with real money

1. Charge yourself the smallest amount the product accepts (for example KES 1 by STK Push to your own `2547XXXXXXXX` line).
2. `ResponseCode "0"` only means accepted. Wait for the callback, or run STK Query, and confirm `ResultCode 0`.
3. Find the receipt number on the org-portal statement and check the amount matches your record.
4. For B2C, pay a small amount to your own line, wait for the Result callback, and confirm with Transaction Status. If the outcome is unknown, query; **never resend**.
5. Only then switch on real traffic, with monitoring of pending age and result codes (`daraja-payment-design`).

If production fails where the sandbox worked, start with `daraja-troubleshooting`: the usual causes are a product not enabled, sandbox keys or passkey, a sandbox-certificate SecurityCredential, or a callback URL that isn't public HTTPS.
