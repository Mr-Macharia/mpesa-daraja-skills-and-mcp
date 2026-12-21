# Lessons

Each lesson: the idea, a real recorded response to read, what to look at in it, and a check question. Nothing is run: the learner is in a chat app. The same lessons with hands-on sandbox steps are in `daraja-teach-me`, for learners using a coding agent. Each lesson links to its page on the website.

## F. Foundations

### F1 What Daraja is
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/f1
**Idea.** Daraja is Safaricom's web API for M-Pesa. Your server sends HTTPS requests; M-Pesa does the money movement; the result comes back later to a URL you host. A business is identified by its **shortcode** (Paybill or Till number).

```
your server ──request──▶ Daraja ──▶ M-Pesa ──▶ customer's phone
     ▲                                              │
     └────────────── callback (result) ◀────────────┘
```

**Read this real response.** None recorded for this lesson; teach from the idea.
**Check.** "Where does the final result of a payment arrive?" (At your callback URL, later; not in the first response.)

### F2 Sandbox app and keys
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/f2
**Idea.** The sandbox is a test copy of Daraja with fake money. You create an app on developer.safaricom.co.ke and get a **consumer key** and **consumer secret**. The sandbox shortcode `174379` and its **passkey** are published on the portal for STK Push tests.

**Read this real response.** None recorded: keys are secret, so there is nothing to show. Walk through the portal steps in words. Never ask the learner to paste a key here.
**Check.** "Why must the consumer secret never go into git?" (Anyone with it can call Daraja as you.)

### F3 Tokens
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/f3
**Idea.** Every call needs a bearer **token**. You get one by sending the key and secret to the OAuth endpoint; it lasts about an hour. Good code caches it and fetches a new one on a 401.

**Read this real response.** None recorded: a token response contains a secret. Explain that a 400 or 401 from the token endpoint means wrong keys or the wrong environment.
**Check.** "What should your code do when a call returns 401?" (Get a new token once, retry once.)

### F4 Accepted is not paid
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/f4
**Idea.** Daraja answers in two steps. The first response, with `ResponseCode "0"`, only means "request accepted". The customer may still cancel, or not answer. The real outcome is the `ResultCode` in the callback (or a status query). `ResultCode 0` means success.

```
request ─▶ ResponseCode "0"   = accepted (nothing paid yet)
       ... customer enters PIN / cancels / ignores ...
callback ─▶ ResultCode 0      = paid
            ResultCode 1032   = cancelled
            ResultCode 1037   = no answer
```

**Read this real response.** [responses.md, F4 Accepted is not paid](responses.md#f4-accepted-is-not-paid)
**Check.** "Your code marks an order paid when `ResponseCode` is `"0"`. What goes wrong?" (Orders get marked paid when the customer cancelled.)

## C. Collecting money

### C1 STK Push
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/c1
**Idea.** STK Push (M-Pesa Express) sends a PIN prompt to the customer's phone. You send the phone, amount, shortcode, an account reference (your order number) and a **password**: base64 of shortcode + passkey + timestamp, the timestamp in EAT.

**Read this real response.** [responses.md, C1 STK Push](responses.md#c1-stk-push)
**Read it.** `CheckoutRequestID` (the handle for this payment), then `ResultCode` and `MpesaReceiptNumber` in the callback.
**Check.** "Why whole shillings only?" (Daraja rejects fractions.) Note: sandbox may reject very small amounts with code 2.

### C2 STK Query
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/c2
**Idea.** If the callback is late or lost, ask Daraja directly with the `CheckoutRequestID`.

**Read this real response.** [responses.md, C2 STK Query](responses.md#c2-stk-query)
**Read it.** The cancelled callback's `ResultCode` 1032, and the table of outcomes a query can report once final.
**Check.** "When would your app call STK Query on its own?" (For payments still pending after a couple of minutes.)

### C3 Paybill and Till (C2B)
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/c3
**Idea.** Here the customer starts the payment from their phone menu. You register a **confirmation URL** (and optionally a **validation URL**) for your shortcode, and M-Pesa calls it on each payment. The customer types an account number; you match it to an invoice.

**Read this real response.** [responses.md, C3 Paybill and Till (C2B)](responses.md#c3-paybill-and-till-c2b)
**Check.** "A payment arrives with an account number you don't know. What do you do?" (Store it as unmatched and resolve it; never drop it.)

### C4 Dynamic QR
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/c4
**Idea.** A QR code that encodes your till and an amount; the customer scans it in the M-Pesa app.
**Read this real response.** None recorded for this lesson; teach from the idea.
**Check.** "How do you learn that the QR was paid?" (The same way as C2B: the confirmation, or a status query.)

## K. Callbacks

### K1 What a callback is
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/k1
**Idea.** A callback is an HTTPS POST that Daraja sends to your URL with the result. The URL must be public HTTPS. Your handler replies fast with `{"ResultCode": 0, "ResultDesc": "Accepted"}` and does slow work later.

**Read this real response.** [responses.md, K1 What a callback is](responses.md#k1-what-a-callback-is)
**Read it.** `ResultCode`, `MpesaReceiptNumber`, `Amount`, `CheckoutRequestID`.
**Check.** "Why reply before sending the customer an email?" (A slow reply times out, and Daraja retries.)

### K2 A local receiver with a tunnel
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/k2
**Idea.** Your laptop isn't public, so a **tunnel** gives it a temporary public HTTPS URL that forwards to a local port.

**Read this real response.** None recorded. To try it hands-on, the learner needs a coding agent and `daraja-teach-me`.
**Check.** "What changes when you deploy?" (The callback URL becomes your own HTTPS domain.)

### K3 Duplicates and idempotency
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/k3
**Idea.** The same callback can arrive twice. Processing it twice credits the order twice. Make the receipt unique in your database so the second copy changes nothing. **Idempotency** means doing a thing twice has the same effect as once.

**Read this real response.** [responses.md, K3 Duplicates and idempotency](responses.md#k3-duplicates-and-idempotency)
**Check.** "Which column gets a UNIQUE constraint?" (The M-Pesa receipt, and the `CheckoutRequestID`.)

## P. Paying out

### P1 B2C
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/p1
**Idea.** B2C sends money from a business to a phone. It needs an **initiator** (an API user) and a **SecurityCredential**: the initiator password encrypted with Safaricom's certificate. Results come to a `ResultURL`.

**Read this real response.** [responses.md, P1 B2C](responses.md#p1-b2c)
**Read it.** `ConversationID`, `OriginatorConversationID` and `TransactionID` in the `Result`.
**Check.** "Why is B2C more dangerous than STK Push?" (Money leaves your account; a mistake pays someone.)

### P2 Timeouts and unknown outcomes
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/p2
**Idea.** Sometimes you send a payout and get no answer. The money may or may not have moved. **Never resend.** Query Transaction Status first. Reusing the same **idempotency key** makes a retry safe with the MCP server.

```
send ─▶ no answer ─▶ UNKNOWN ─▶ Transaction Status ─▶ paid? stop : now safe to retry
                       ✗ resend (could pay twice)
```

**Read this real response.** [responses.md, P2 Timeouts and unknown outcomes](responses.md#p2-timeouts-and-unknown-outcomes)
**Check.** "The network dropped after you sent a KES 5,000 B2C. Your colleague wants to click Send again. What do you say?"

### P3 B2B
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/p3
**Idea.** Business to business: paying a Paybill or Till, or topping up your own B2C account. Daraja's field is spelled `RecieverIdentifierType`; keep that spelling.
**Read this real response.** [responses.md, P3 B2B](responses.md#p3-b2b)
**Check.** "Why not fix the spelling of `RecieverIdentifierType`?" (Daraja rejects the corrected name.)

## O. Operations

### O1 Transaction Status
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/o1
**Idea.** Ask M-Pesa what happened to a transaction, by receipt or originator ID. The answer comes to your `ResultURL`.
**Read this real response.** None recorded for this lesson; teach from the idea.
**Check.** "Which states in your system should trigger this query?" (Accepted or timed out for too long.)

### O2 Reversal
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/o2
**Idea.** Pulls a whole customer payment back. No partial amounts; for those, refund with B2C.
**Read this real response.** [responses.md, O2 Reversal](responses.md#o2-reversal)
**Check.** "A customer paid KES 1,000 and wants KES 300 back. Reversal or B2C?" (B2C.)

### O3 Account Balance
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/o3
**Idea.** Your shortcode's balance, delivered to your `ResultURL`.
**Read this real response.** [responses.md, O3 Account Balance](responses.md#o3-account-balance)
**Check.** "How does the balance help reconciliation?" (The day's change should equal the day's ledger total.)

## D. Payment design
Tutorial: https://agent-kit.gichogumacharia.tech/tutorials/d1

Teach from `daraja-payment-design`; these lessons are the guided tour.

- **D1 The state machine**: initiated → accepted → confirmed / failed / timed_out. Check: "Which signal is allowed to move a payment to confirmed?"
- **D2 The ledger**: integer shillings, unique receipts, raw events, never edit money in place. Have them sketch the `payments` table. Check: "How do you record a refund?"
- **D3 Reconciliation**: daily match against Safaricom's records into matched, orphan at Safaricom, orphan in ledger, mismatch. Check: "Money arrived with no order. Which bucket?"
- **D4 Going live**: summarise the go-live path (account type, documents, Go Live on the portal, B2C enabled separately, production keys and certificate, `DARAJA_ENV=production`, a small real payment confirmed by callback). Say process facts change and the `daraja-go-live` skill in the kit has dated sources; Check: "What's the one real-money test before launch?"
