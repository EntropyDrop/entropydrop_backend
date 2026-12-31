# EntropyDrop Backend

FastAPI backend for EntropyDrop skin generation, collections, orders, subscriptions, and the public ledger API.

## Registration, retention and digital sales

Run `alembic upgrade head` before rolling out the API. Revision `71c40895f3ae`
adds only `account_growth`, with one optional row per account. Older services
can run alongside it. Keep the table if rolling back the API to preserve data.

The website sends `POST /api/users/me/activity` when a signed-in account is
visible, at most once per UTC day. Only a fixed channel label is accepted, for
example `{"source":"youtube"}`. The first observation on the registration day
wins across tabs and sessions. Later activity can only mark returns on UTC days
1 and 7. No campaign text, tracking cookie, full URL or visit history is stored.
The account service skips administrators and requests bearing DNT or Global
Privacy Control. Account deletion removes the observation.

Administrators can read `GET /api/monitor/growth-stats?days=30`. The window
includes today in UTC and accepts 1 through 365 days. Counts exclude administrators.

- Divide `generated` and `paid_signups` by `signups` to measure new accounts that
  completed a skin or photo-pet generation or paid for a digital order so far.
  Channels lacking a registration-day observation remain `unattributed`.
- Divide `d1_retained` and `d7_retained` by the corresponding eligible count.
  Eligibility requires an observation on registration day and a fully elapsed
  return day. Display an unavailable value when the denominator is zero.
- Sales cover all accounts with paid USD Credit Pack and Pro orders in the
  selected period, including repeat buyers. Each checkout counts once.
  `gross_cents` includes tax. `refund_cents` includes successful refunds against
  those orders as of the report, independent of refund date. Pending and failed
  refunds do not reduce the amount. When `unknown_refund_orders` is positive,
  known refunds are a lower bound. Disputes are counted separately. Provider
  fees, unsettled purchases and physical orders are outside this report.

## Campaign notification links

Apply migration `d6a28f7c913e` with `alembic upgrade head` before deploying this
API version. The seven-day active-user gift endpoint accepts an optional
`action_url` (HTTP/HTTPS), stored on each notification and returned as `actionUrl`
by the notification list and credit history APIs. Both the mailbox and transaction
history display the same destination button. Existing notifications and gifts
without a URL continue to work without an action button.

## Local Development

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pip check
cp .env.example .env
```

The service and its Docker image use Python 3.12. Development requirements include
the production requirements. Keep the environment outside the Docker build context.
Run database migrations before starting the updated API and worker.

Start local infrastructure:

```bash
docker compose up -d db redis
alembic upgrade head
```

Run the API and singleton background worker in separate terminals:

```bash
uvicorn main:app --reload --port 8000
python background_service.py
```

The API is mounted under `/skin`; for example:

```text
http://localhost:8000/skin/api/health
```

To connect the account API to a separate Space service, configure
`SPACE_SERVICE_URL` on the account API and `SPACE_STANDALONE=true` on the Space API.
Keep machine-specific deployment scripts and credentials in the ignored `deploy/`
and `.local/` directories.

## Pets

See [Codex desktop transfers](docs/pets.md#codex-desktop-transfers) for the V2 and V3 sprite layouts, upload limits, access checks and temporary WebP links.

## Frontend assets

Preview changes for an existing frontend build with read-only S3 access.

```bash
.venv/bin/python scripts/frontend_assets.py ../entropydrop_frontend/dist --bucket "$AWS_FRONTEND_BUCKET_NAME" --region "$AWS_REGION"
```

The local release script calls `scripts.frontend_assets.sync_frontend_resources(bucket_name, region, dist_dir)`
before publishing HTML. It checks each non-HTML file's size, ETag, Content-Type
and Cache-Control. Unchanged fonts and bundles are skipped even if the build
updated their timestamps. Missing files and unmatched ETags are uploaded.
An unexpected lookup or upload error stops the release before HTML publication.
Old assets stay available to tabs running the previous version.

## Production Notes

- Revision `e6b93f1a0c25` added `users.figure_print_terms_version` and
  `users.figure_print_terms_accepted_at` (acceptance of the former standalone 3D
  printing terms, version 1.0). The `/api/users/me/figure_print_terms` endpoints
  were removed and revision `c5e8a17d3b92` drops both columns. The per-user
  acceptance records are deleted and cannot be restored by the downgrade.
- Revision `a3d58e1f7c94` resets `users.terms_agreed` for every user. The 3D
  printing download terms are now Section 18 of the Terms of Service, so users
  see the Terms of Service confirmation again at their next sign-in. The reset is
  irreversible. Run migrations, then deploy the API and the frontend together.
- Revision `d4b81f92a3c7` switches the entire payment, subscription, refund, and public ledger stack from PayPal to Stripe and retires creator referral promo codes and creator payouts.
- Keep real credentials in your deployment secret manager or local `.env` files.
- Do not commit `.env`, `.env.prod`, private keys, virtualenvs, coverage output, or deployment scripts with environment-specific details.
- Run additive migrations before starting new API versions. For the address book removal, start at revision `7e20c67bd05e`, back up the database, then roll out the new background and API tasks. Drain all previous tasks before running `alembic upgrade c6f30da84279`. It drops the saved addresses and the obsolete order fields. Check the existing order snapshots first. For a rollback to the previous services, downgrade the schema to `7e20c67bd05e` first. Downgrade restores empty structures, and only a backup can restore saved addresses.
- Print checkout reserves stock for 30 minutes. An uncertain confirmation keeps its stock hold until Stripe reconciliation; do not manually release those holds. The background worker reconciles payments every minute. Paid orders without available stock enter fulfillment review with goods_status set to awaiting_stock. Approval allocates every item in one transaction. Rejection refunds the order without adding unallocated stock.
- Stripe Checkout collects shipping details for physical orders only. Pending carts need no address.
- Skin visibility is chosen at creation and cannot be changed afterward.
  There are no public-to-private or private-to-public conversion endpoints.
- Public skin deletion requires `AWS_CLOUDFRONT_DISTRIBUTION_ID` when
  `AWS_CDN_DOMAIN` is set, plus CloudFront CreateInvalidation/GetInvalidation
  permissions. S3 or CDN failures return a retryable 503 and retain a manifest.
  The background worker retries every 30 seconds, and success is reported only
  after CloudFront reports completion. Previously downloaded/browser-cached
  copies cannot be recalled. Legacy external asset URLs require storage
  migration before withdrawal.
## One-time payments, Pro passes and receipts

- [Stripe Checkout setup and verification](docs/stripe-checkout.md) covers migration `e5748c37bd21`, opaque references, signed events, overdue payment alerts, hosted sandbox tests, optional Stripe Tax and paid invoices. Deploy the migration before the API and background worker. Keep the payment flags closed while preparing an environment.
- New payments require an explicit `config:payment_enabled` value of `1` in Redis. Missing, malformed or unreadable flags keep checkout closed. New print orders and payments for existing unpaid print orders also require `config:figure_orders_enabled` to be `1`. The flags are independent. Deploying the code does not set either flag. Clients use `GET /api/orders/payment/status` with caching disabled.
- Credit Packs and 31-, 93- or 372-day Pro passes are one-time USD purchases. Pro renewals are manual. Renewing the same tier early preserves the grant schedule. The new term starts at the previous expiry.
- A new Free account earns 10 Credits on sign-in. The next reward requires 31 full days since the later of the last Free grant and the last Pro expiry. The first eligible sign-in grants a single reward even after a long absence. Pro grants of 100 or 300 Credits continue automatically every 31 days while subscribed.
- For Plus-to-Max upgrades, use the server quote. Each Plus order retains its original term and price difference. Multiply each difference by the fraction of its term still unused, sum the results and round once to USD cents. An annual pass with 93 days left costs USD 29 to upgrade. A prepaid 31-day extension adds USD 12. If the total is below USD 2, purchasing a new Max pass upgrades the remaining days at no extra cost.
- New pass orders record term boundaries and the Plus upgrade difference in `pro_grant_snapshot`. Existing passes use their recorded product and renewal sequence. Unattributed time such as a manual grant keeps the previous remaining-time price curve. No backfill is required.
- Upgrades keep the original expiration. If a scheduled Plus grant posts during checkout, a verified payment adds the quoted partial-cycle bonus and the 200-Credit difference for each verified elapsed cycle. The order snapshot records the full immediate grant for reconciliation. A changed expiry, an unexpected schedule or missing grant evidence still requires review.
- Creating a Checkout Session grants no benefits. The return flow and verified Stripe webhooks confirm the existing session. Keep the worker available for reconciliation. Pausing new purchases still allows confirmation and fulfillment of payments already made. A pause does not expire Checkout Sessions previously issued by Stripe.
- Revision 8ac4fd62310e stores digital purchase intents and immediate Pro credit obligations. The background service checks due intents every minute, including when new sales are paused. If creation returned no ID, it may retry the exact request with its original key for up to six hours while sales are enabled. Creation parameters are cleared when the session is bound or the attempt leaves automatic recovery.
- Administrators can inspect unresolved payments with GET /api/monitor/digital-checkouts. The default state is manual_review. Query state=pending or state=creating to inspect work in progress. Match the purchase and session IDs against the provider before resolving a changed quote, conflicting amount, refund or dispute. Historical payments without a local intent still need the original return path, webhook or manual reconciliation.
- Subscription audits compare immediate grants and all supplements against the order snapshot. Same-tier extensions schedule future credits. Historical orders with uncertain entitlement require manual review. Only a confirmed positive shortfall allows compensation.
- For an existing digital purchase, `GET /api/orders/{id}/payment-status` verifies ownership and reads the associated Stripe payment, refunds and dispute status before receipt download. Do not treat an unavailable or inconsistent response as proof of payment. This read-only check cannot issue a refund, reverse credits or change Pro access. Review those actions separately when handling refunds and disputes.
- Exercise the payment gates, return path and receipt checks with `tests/test_monitor.py`, `tests/test_order_checkout.py` and `tests/test_digital_payment_status.py`. Run PostgreSQL concurrency checks only against disposable databases selected by `REVIEW_POSTGRES_URL`.

### Digital checkout reviews

Revision `0ea1bc4689df` adds the operator history to each purchase. A signed
digital checkout event triggers a fresh Stripe session lookup with
`payment_intent.latest_charge` expanded. Only a recorded review or a completed
outcome is acknowledged. Lookup failures remain retryable. Browser confirmation
continues to report HTTP 409 when review is required.

Use **Monitor → Digital checkout reviews** or
`POST /api/monitor/digital-checkouts/{purchase_id}/resolve`. Each decision needs
an admin account and a short `note` containing a case reference. Omit payment
details and personal data. Supply `session_id` when recovering a missing binding.

| Action | Required evidence | Result |
| --- | --- | --- |
| `retry` | Matching purchase and settled Stripe charge, no refund or active or lost dispute | Run the original fulfillment checks. A changed quote stays under review. |
| `close` | Closed unpaid session, confirmed full refund or lost dispute | Record the terminal state without granting anything or initiating a refund. |
| `no_session` | Creation outcome unknown, no session bound and the operator independently confirmed no payment in Stripe | Record the negative lookup. A late paid event reopens the case for review. |

Partial refunds and unresolved disputes remain under review. A decision records
the operator ID, timestamp, reason, session ID, action and note. Refresh the list
after a conflict. The API rejects stale decisions and never accepts a manual amount.

### Public image handling

Generation accepts a single 768 × 768 PNG, JPEG or WebP. Collection uploads
require a single 64 × 64 PNG. The backend verifies and decodes images before
storing them, deriving the file extension and content type from the image.
Character selections resolve to an owned, public, active asset. Forum covers and
inline images must use the configured public HTTPS CDN or bucket and the
`forum/temp/` or `forum/active/` prefix.

## Generation monitoring

Admins open `/monitor` to see queue and worker counts and generation volumes by UTC day and hour.
When photo generation is enabled, `GET /api/monitor/stats` includes the dedicated pet queues and a separate `gen_pet` count alongside the existing skin counts. If pet Redis is unreachable, `pet_queue_available` is false and the live counts cover only skins. Database history remains available.

`GET /api/monitor/unfinished` lists queued, running and unacknowledged failed tasks together. Use `kind=skin` or `kind=pet` to filter before pagination. The response includes both counts. Pet receipts expose masked account details, status, timing, error and credit information. Photos and designs stay private.

Admins can use `POST /api/monitor/pet-failures/clear` with a single `job_id` or the list's `snapshot_time` as `through` to dismiss failures that were refunded or cost zero credits. This hides them from Monitor while keeping receipts and credit history intact. Individual and bulk generation deletion only affects skins.

## Model credit pricing

In `/monitor`, every model has **Free** and **Pro** prices plus independent
**Pro only** and **Maintenance** switches. When Pro only is enabled, generation
shows only the Pro option, regardless of the Free price. Otherwise it shows one
entry when prices match and two entries with the same model name when they differ.
Combined text/image-edit models show only Pro when either model is Pro-only;
otherwise they use their total Free and Pro prices for this comparison.
Both switches apply to the entire model, including its standard-price option.
Each model also has a nonnegative integer **Display priority** (default `0`).
Higher priorities appear earlier in the generation dropdown; ties keep the original
catalog order. Pro and Free options stay together, with Pro first. Combined
text/image-edit options follow their auxiliary model's priority. Save in Monitor
and reopen the generation page to load the new order.
The selector defaults to the first available option; split models list Pro first.
Free users can choose standard pricing when the model is not Pro-only; active Pro
users automatically use the matching Pro option. Deploy the backend before the
frontend. No database migration is required for this pricing change, and existing
prices and switches remain until an administrator saves them.

`POST /skin/api/monitor/model_prices` accepts `credits` (the existing Pro price)
and `free_credits`, alongside `model_name`, `is_pro` (Pro-only access), and
`under_maintenance`. Prices are stored in Redis as `config:model_price:<model>`
and `config:model_free_price:<model>`. An unset Free price falls back to the
existing price; older clients that omit `free_credits` preserve any override.
The same endpoint accepts optional `display_priority`, stored in Redis as
`config:model_display_priority:<model>` and returned by both Monitor endpoints.
Omitting it preserves the existing priority; `0` resets it to the default.
The model lists and option arrays from `/skin/api/models` use this ordering.
`GET /skin/api/models` exposes `image_to_skin_options`, `text_to_skin_options`,
and `image_edit_to_skin_options` with unique option IDs, the real `model_version`,
an `aux_model_version` for combined models, and `pricing_tier` (`standard` or `pro`)
when prices differ or Pro-only access is enabled. Send those model versions and the selected pricing tier
to the quote and generation endpoints. Pro pricing requires an active, unexpired
subscription. Standard pricing also requires Pro when either model's Pro-only
switch is enabled. Maintenance on either model blocks both options.
The frontend never sends an option ID as the real model version. Clients without
`pricing_tier` retain membership-based pricing; explicit tiers from already-open
tabs remain valid when prices become equal. Refunds use the amount recorded when
the task was submitted.

## Tests

```bash
python -m pytest
```

The PostgreSQL regressions create and drop random databases on a disposable
PostgreSQL server. The configured role needs CREATEDB and pg_trgm permissions:

```bash
REVIEW_POSTGRES_URL=postgresql://postgres:password@localhost:5432/review python -m pytest -q tests/test_postgres_review.py
python tests/verify_nginx_limits.py
```

The second command uses an ephemeral Docker Nginx container and an isolated
test upstream to verify the 512 KiB / 9 MiB / 17 MiB request boundaries.


### Agent browser authorization

`/space/api/v2/agent-authorizations` implements a device-style pairing flow:
`POST /requests` starts a ten-minute request; the signed-in user reviews it with
`POST /inspect` and submits `POST /decision`; the agent polls `POST /token` with
its private `device_code`. All bodies are JSON. Consent uses the normal browser
Bearer login token. An API key cannot approve another agent.

Run `alembic upgrade head` before deploying this version (migration
`d9a7e3b10462`). Set `SPACE_AGENT_VERIFICATION_URI` to the public main-site
`/space/authorize` page; only HTTPS or loopback HTTP URLs are accepted. The URI
is server configuration, never supplied by an agent. Deploy the matching frontend
route and Space discovery/docs together. Existing manual key creation still works.

Pairing codes are stored as hashes, expire after ten minutes and are rate limited.
The key is minted at redemption under the existing per-user quota lock. A retry
with the same device code returns the same key until the request expires; revoking
that key prevents further redemption. This preserves the existing long-lived,
revocable full-Space key contract. Expired request rows are pruned on new requests.

### Figure kit review and refunds

Figure orders paid through Stripe Checkout enter human review. Administrators listed in `ADMIN_EMAILS` can use `/figure/manage` and the protected `/api/figure/orders` endpoints to approve, reject with a reason, produce, ship with carrier/tracking (synced to the Stripe PaymentIntent), and complete orders. Rejection applies to the entire paid order and requests a full Stripe refund. The decision and customer mailbox notification commit before the payment call; only a verified `succeeded` refund marks the order refunded. Refunds preserve the same idempotency key across retries and restore known consumed stock once.

Keep `background_service.py` running for payment and refund reconciliation. Pending refunds are checked at five-minute intervals; administrators can also sync them manually. Partial/multiple refunds, mismatched amounts, and unknown results older than six hours require manual Stripe reconciliation. Failed refund IDs are queried rather than issuing a second refund blindly.

### CUTE-7cm kit price

Migration `b8d62a4f901c` updates the `Cute DIY Kit` print SKU to US$40 for new purchases. Stock and existing order/item price snapshots are preserved. The frontend reads the live price from `/api/orders/model-stock?order_type=print`. A schema downgrade does not revert operational pricing.


### Figure kit specifications

Apply `alembic upgrade head` before enabling the updated order API. Migration
`c7a31d902ef4` adds `model_sales_limits.kit_specifications` (the current English
product name, dimensions, material quantities/descriptions and assembly note)
and `order_items.kit_specifications_snapshot`. It seeds the CUTE-7cm catalog
without changing prices, inventory or historical orders.

The stock endpoint returns catalog specifications. Order creation validates the
server-side configuration against `schemas.KitSpecifications` and snapshots it
for every kit; client-supplied specifications cannot replace it. Updating a
product does not rewrite earlier order snapshots. User and administrator order
responses expose the saved snapshot. For historical items without a snapshot,
`kit_specifications_current` is a clearly identified current-catalog fallback.
Do not backfill current specifications as historical purchase terms.


### Order sticker snapshots and production sources

Migration `d2f81a604bc9` adds `order_items.sticker_snapshot`. New CUTE orders
save skin ID/name, publisher ID/username, canonical source URL, brand, model
label and the actual localized sticker labels. These values come from server
records; only `sticker_language` (`en` or `zh-hans`) is accepted from the client.
Each kit also keeps its own private PNG at `orders/{order_id}/{item_id}.png`.
The source skin row is locked during copying, coordinating with skin withdrawal;
a missing source or failed copy prevents order creation. Source withdrawal does
not remove order copies. Renaming/deleting the skin or publisher does not alter
saved sticker metadata. The order's `user_id` continues to identify the buyer.

The administrator-only endpoint
`GET /api/figure/orders/{order_id}/items/{item_id}/production-source` requires a
paid/fulfilled, approved order, a matching CUTE item, its private image key and
complete sticker snapshot. It signs the order copy on each request and returns
the saved sticker information without looking up the original skin or user.
The frontend preparation link contains only order/item IDs, so refreshing or
reopening it works after source deletion or signed URL expiry.

Legacy CUTE metadata is recovered from prior snapshots and remaining records,
marked `origin=legacy_backfill`. Names read from a current profile are recovery
values, not guaranteed historical names. Unrecoverable fields are enumerated in
`missing_fields`; production is blocked until those records are reviewed and
corrected from reliable evidence. This migration does not change prices, stock,
order totals or skin files. Apply migrations before enabling the new API.

After migration `6d2e1a4b97c8`, the CUTE-10cm DIY kit contains six white printed body parts, one long joint, four short joints and two pre-cut translucent sticker sheets (one spare). The finished figure measures approximately 10 × 6.7 × 4.1 cm. The kit ships without tools and uses no PTFE tubing. Existing orders retain their original specifications and sticker snapshots.

### DDP shipping with Stripe Checkout

Figure orders ship from Shanghai, China. One flat shipping fee covers each order, including credit redemptions. Customs clearance, import duties and taxes are included for every offered destination (Delivered Duty Paid).

`SUPPORTED_SHIPPING_COUNTRIES=*` (default) or blank offers the intersection of [Stripe Checkout shipping destinations](https://github.com/stripe/stripe-python/blob/master/stripe/params/checkout/_session_create_params.py) and local address rules. Confirm carrier coverage before enabling sales. Set a comma-separated subset such as `US,CA,GB,JP` to narrow delivery. Invalid settings block new physical Checkout sessions. When resuming an open session, the server expires and replaces it if the offered destinations have changed. Paid orders retain the scope of their original session.

The physical Checkout Session collects a shipping address and telephone number. After verifying the paid session and its charge, the webhook, return handler and reconciliation job use the same code to freeze the recipient, destination and phone in `orders.address_snapshot`. Only shipping information from the verified Checkout Session can supply the destination.

A missing or invalid destination leaves a paid order in `awaiting_address` and releases its inventory hold. Approval, production downloads, printing and shipping are blocked. Check Stripe for the issue and use the rejection and refund flow so the customer can place a corrected order. Do not edit the snapshot or substitute the account's current address.

Buy Now (`checkout_mode: buy_now`) creates a standalone direct order that never merges into shopping carts (`checkout_mode: cart`).


## Public financial ledger

`GET /api/public/ledger` and its `/api/open/ledger` and `/skin` aliases publish sanitized AWS Cost Explorer, Stripe, and bank ledger summaries without exposing customer names, emails, or individual payment identifiers. Legacy `paypal` entries are purged by migration `d4b81f92a3c7` and excluded from public projections. `by_currency` contains separate totals per currency; no currency conversion is performed. Responses use `Cache-Control: no-store`.

Verify with `python -m pytest -q tests/test_ledger.py tests/test_api_routes.py` in the isolated test environment.
