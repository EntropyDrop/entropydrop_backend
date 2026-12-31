# Stripe Checkout for digital purchases

Credit Packs, Pro passes, extensions and Plus-to-Max upgrades use hosted Checkout in
`mode=payment`. EntropyDrop calculates the USD price and manages the fixed term and
31-day credit grants. There is no recurring Stripe Subscription or separate invoice charge.
Physical fulfillment has its own payment and inventory checks.

## Setup

1. Install `requirements.txt` in the API and worker environments. The REST client pins
   `2026-12-16.endive` and the Stripe Python SDK verifies the original webhook body.
   Use the same API version for the event destination. [Stripe API versions](https://docs.stripe.com/api/versioning)
2. Back up the database and check `alembic current`. From `f4b813c659ad`, run
   `alembic upgrade e5748c37bd21` before starting either service. For earlier databases
   follow the [shipping migration sequence](../README.md#production-notes) first.
   This revision widens Stripe IDs and credit ledger fields and adds nullable alert times.
   It is compatible with the previous application during a rolling deployment. Keep the
   wider schema if reverting the application. Downgrade refuses to truncate references
   or discard unresolved paid observations.
3. Use a separate database and Redis for sandbox tests. Inject the same sandbox
   `STRIPE_SECRET_KEY` into the API and worker, and the matching destination's
   `STRIPE_WEBHOOK_SECRET` into the API. The hosted redirect requires no frontend secret.
   Keep credentials, raw events and hosted links out of logs and source control.
4. Send [snapshot events](https://docs.stripe.com/webhooks) to one HTTPS endpoint at
   `/api/webhooks/stripe`. The `/skin/api` alias shares the same event ledger.
   For local testing use `stripe listen --forward-to http://localhost:8000/api/webhooks/stripe`
   with the CLI listener's signing secret. Subscribe to the following events.

| Purpose | Event types |
| --- | --- |
| Checkout | `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `checkout.session.expired` |
| Refunds | `charge.refunded`, `refund.created`, `refund.updated`, `refund.failed`, `charge.refund.updated` |
| Disputes | `charge.dispute.created`, `charge.dispute.updated`, `charge.dispute.closed` |
| Paid invoices | `invoice.paid` |

## Optional features

| Setting | Default | Effect on new digital sessions |
| --- | --- | --- |
| `STRIPE_DIGITAL_TAX_BEHAVIOR` | `disabled` | `exclusive` adds the calculated tax to the quoted price. `inclusive` keeps the quoted total and records the included tax. |
| `STRIPE_CREDITS_TAX_CODE` | empty | Stripe product tax code for Credit Packs |
| `STRIPE_PRO_TAX_CODE` | empty | Stripe product tax code for Pro passes and upgrades |
| `STRIPE_INVOICE_CREATION_ENABLED` | `false` | Request a paid invoice from the same one-time Checkout Session |
| `STRIPE_REQUIRE_TOS_CONSENT` | `false` | Require the configured Stripe terms acknowledgment |

New Credit Pack and Pro sessions use `billing_address_collection=auto` when
automatic tax is disabled. Stripe can still request address fields when needed.
Taxed digital sessions keep `required`. Existing sessions and retries keep their
original options. Physical orders retain their billing, shipping and phone requirements.

Set the business location, applicable registrations and both product tax codes in the
correct environment before enabling tax. Confirm tax treatment separately for each
product. The API refuses a taxable purchase with a missing or malformed code. Taxed
sessions collect the current billing address without passing an existing Customer's
saved shipping address. This can create an additional Stripe Customer when an invoice
is needed. The internal user ID owns the order. [Stripe Tax setup](https://docs.stripe.com/tax/set-up) · [Checkout address rules](https://docs.stripe.com/tax/checkout/page)

Check invoice fees and customer email settings before enabling invoices.
`invoice.paid` links a verified paid invoice to an existing cash order. It never grants
Credits, changes a membership or initiates a charge. The signed-in owner can check
payment status to retrieve the current Stripe invoice link. The PDF receipt includes
the invoice ID. The database and PDF omit the hosted link. For an invoice correction
after a refund, match any credit note to the existing refund before acting.
[Paid invoices](https://docs.stripe.com/receipts) · [Credit notes](https://docs.stripe.com/invoicing/integration/programmatic-credit-notes)

## Verify the payment, independently of the ID prefix

Store path-safe, opaque references verbatim up to 255 ASCII letters, digits, underscores
or hyphens. The browser and API reject whitespace, separators and excessive length.
A charge can have a different prefix for a wallet and for a card. Always retrieve the
original Checkout Session with `payment_intent.latest_charge` expanded and verify the
object types, matching references, owner and quote. Require a successful USD payment
and a fully captured, paid charge. The expected gross amount must match the requested,
received and captured amounts. A conflicting refund or dispute reference must never
update another order. Keep composed credit sources and idempotency keys intact.

Stripe can deliver [events out of order](https://docs.stripe.com/webhooks#event-ordering).
WeChat Pay can report `charge.refunded` while a `pyr_` refund is still pending.
Verify [individual refunds](https://docs.stripe.com/refunds) for that charge before
changing paid benefits. An unexpanded Charge requires a separate lookup. Missing,
truncated or inconsistent evidence leaves the event retryable. Only successful
refund amounts count toward a full reversal. A failed attempt must release its
temporary hold without clearing any independent dispute or settled partial refund.

## Retry and reconciliation

The browser sends a fresh `Idempotency-Key` for each new purchase and retains it for
the same quote across interrupted requests and page reloads. Keys are scoped to the
authenticated user. Legacy clients without a key receive a new purchase per POST.
The backend stores a hash of the key, a fingerprint of the request, the original quote
and a separate Stripe idempotency key based on the internal purchase ID.

- Replaying an open session retrieves the current URL from Stripe. A completed session
  goes to payment confirmation. A return through the cancel URL alone does not close a session.
- `checkout_pending` means creation is still being verified. Retry the same key.
  `checkout_conflict` means the request parameters differ. `checkout_closed` requires
  a new explicit purchase. `quote_changed` requires reviewing the current price and grant.
- Creation retries use the stored request for up to six hours. The worker continues
  to reconcile already-bound sessions while new sales are paused. A late charge
  after recorded failure or expiration goes to [manual review](../README.md#digital-checkout-reviews).
- Signed events are deduplicated by mode, account scope and event ID. A delivery
  that arrives during processing receives HTTP 503. After a two-minute interruption
  another delivery can reclaim it. Order and session checks independently prevent a
  second grant if a process exits after the business transaction commits.

When an invoice, refund or dispute arrives before its order, the endpoint records
`awaiting_order` and returns HTTP 503 for redelivery. Check Stripe delivery history
and the matching purchase, then resend the original event if automatic retries have ended.
Use a read-only query to find unresolved events.

```sql
SELECT livemode, account, event_id, event_type, object_id, state, attempts, updated_at
FROM stripe_webhook_events
WHERE state IN ('retry', 'awaiting_order', 'processing')
ORDER BY updated_at;
```

## Paid but unfulfilled

The first signed paid Checkout event or authenticated paid lookup for the tracked buyer
and session sets `paid_observed_at` before attempting fulfillment. The payment alert job
runs every minute, separately from provider retries. Once a purchase has been paid for
five minutes without fulfillment or a verified reversal, it records one in-app notification
per configured administrator and emits a `digital_payment_overdue` error with counts.
The notification and `alert_sent_at` commit together. Configure `ADMIN_EMAILS` on the
worker as well as the API. When no admin user matches, the monitor and log remain available.

Open the notification or `/monitor#digital-checkouts`. Pending purchases continue to
retry. Only manually flagged purchases expose a review action. Check the original
Stripe payment, the quote and any refund or dispute before retrying. Never ask the
buyer to pay again. Verified resolution removes the purchase from the overdue list.
Check the worker health separately, since it runs both reconciliation and alerts.

## Hosted sandbox payment test

Use a local checkout of this repository, the development dependencies, the
[Stripe CLI](https://docs.stripe.com/stripe-cli) and a sandbox secret key in
`STRIPE_TEST_SECRET_KEY` or the local ignored `.env` file. Run each command in its
own process and open its one-time local URL in a browser on the same machine.

```sh
.venv/bin/python scripts/stripe_sandbox.py credits --method card
.venv/bin/python scripts/stripe_sandbox.py pro --method wechat_pay
.venv/bin/python scripts/stripe_sandbox.py credits --method wechat_pay --first return
.venv/bin/python scripts/stripe_sandbox.py pro --method card --first worker
.venv/bin/python scripts/stripe_sandbox.py credits --method card --refunds
.venv/bin/python scripts/stripe_sandbox.py pro --method wechat_pay --refunds
```

Use the [Stripe test card](https://docs.stripe.com/testing) for the first purchase.
For [WeChat Pay](https://docs.stripe.com/payments/wechat-pay/accept-a-payment?payment-ui=checkout),
choose Simulate scan and authorize the QR code on Stripe's test page. Use synthetic data only.
All runs use the site's automatic methods. Select the method in Checkout. The optional
`--method` checks the final Charge without changing the request sent to Stripe.
Repeat with other available methods when supported by the test account,
currency, device and region. A method listed in the Dashboard may be unavailable for
a particular Checkout. Record the actual payment method from each successful run.

The script refuses live keys and isolates the API in memory with test users, SQLite
and fake Redis. It starts a local Stripe CLI listener, creates one real hosted sandbox
session through the application, and verifies that the unpaid session grants nothing.
A passing run requires both the browser return and a signed paid event, plus duplicate
delivery across both API prefixes, confirmation replay, a single grant, the correct
term and a verified receipt. An abandoned open session is expired during cleanup.
Keep local URLs and raw events private. Retain only the printed summary without IDs.
Creating or expiring a session alone cannot pass this check.

The default accepts either arrival order. With `--first return`, the listener holds
the signed paid event in memory until the return handler has granted the purchase.
With `--first worker`, the runner advances the isolated reconciliation sweep's clock
by two minutes and verifies the grant before either HTTP handler runs. Both scenarios
still require Stripe's signed delivery, the browser return and replay checks.

Use `--refunds` for a sandbox payment that supports partial refunds. After the paid
receipt passes, the runner pauses simulated sales and refunds USD 1, then the
remaining balance of this run's own purchase. It checks each request twice with its
original key, replays signed notifications, verifies cumulative refund amounts and
checks a single grant. The runner accepts no existing payment ID. Keep it running
through both stages. Each stage allows 900 seconds by default for asynchronous
settlement. A Charge notification alone cannot complete the test. The default
payment run never requests a refund.

## Additional sandbox acceptance checks

1. Confirm the site and both services point to the sandbox. Enable only the digital
   payment flag in its isolated Redis. Leave production settings unchanged and keep physical sales closed.
2. Buy a USD 5 pack and a 31-day Plus pass. Confirm one cash order and one grant of
   50 and 100 Credits respectively. Check same-tier renewal and the prorated upgrade.
   Simulate a lost create response. Replay the same request and redeliver the signed
   event. Confirm the order count and balance are unchanged.
3. Test zero tax, tax added and tax included. Compare Checkout, captured USD amount,
   order history, refund amount and receipt. Verify that an invoice notification before
   fulfillment retries and a later delivery adds the invoice link only for the owner.
4. Verify delayed success, failed payments, expiration, disputes and partial and full
   refunds. Pause new sales and confirm that paid orders still reconcile. Leave the
   sandbox gate closed after testing.

Offline tests in `tests/test_stripe_digital_sales.py`, `tests/test_stripe_references.py`
and `tests/test_sandbox_runner.py` use simulated data and cannot certify a hosted payment. Run `tests/test_postgres_review.py` only
with a disposable `REVIEW_POSTGRES_URL` for migration and concurrent request tests.
