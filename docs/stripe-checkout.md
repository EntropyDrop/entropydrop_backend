# Stripe Checkout for digital purchases

Credit Packs, Pro passes, extensions and Plus-to-Max upgrades use hosted Checkout in
`mode=payment`. EntropyDrop calculates the USD price and manages the fixed term and
31-day credit grants. There is no recurring Stripe Subscription or separate invoice charge.
Physical fulfillment has its own payment and inventory checks.

## Setup

1. Install `requirements.txt` in the API and worker environments. The REST client pins
   `2026-12-16.endive` and the Stripe Python SDK verifies the original webhook body.
   Use the same API version for the event destination. [Stripe API versions](https://docs.stripe.com/api/versioning)
2. Check `alembic current`. From `c6f30da84279`, run `alembic upgrade f4b813c659ad`
   before starting either service. For earlier databases follow the
   [shipping migration sequence](../README.md#production-notes) first. This revision adds nullable
   columns and a separate event table. Downgrading removes the new audit and deduplication
   records. Back up the database first.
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

## Sandbox acceptance checks

1. Confirm the site and both services point to the sandbox. Enable only the digital
   payment flag in its isolated Redis. Keep production and physical sales closed.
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

Local regression coverage lives in `tests/test_stripe_digital_sales.py`. It intercepts
Stripe requests before network delivery. Run `tests/test_postgres_review.py` only
with a disposable `REVIEW_POSTGRES_URL` for migration and concurrent request tests.
