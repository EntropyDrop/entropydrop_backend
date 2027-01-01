# Voxel Pet storage and discovery

The account API owns visibility, editing permissions, likes and quotas. The web workshop owns the rendering engine and the editable file format. A pet is independent of a skin generation job, a collection, or a purchase.

## Storage

- `pets` stores the editable design, owner, revision, visibility, provenance and license snapshot. The design accepts only the versioned fields below. Photos, image URLs, binary meshes and HTML have no place in the design payload. Previews render locally.
- **My Pets** includes the owner's private and public designs. **Discover** shows all public pets, including the signed-in viewer's own designs. Only confirmed display names appear. Frozen accounts are omitted. Only the owner may open private designs.
- Every save resulting in a private design requires active Pro membership, including manual and photo designs, copies, remixes, visibility switches, renames and edits. The API checks the current plan under the owner lock. Returning 403 `pet_private_pro_required` preserves the design, revision and primary selection. Expiration leaves private records hidden. Owners may still view, delete or explicitly publish them. The original license stays in effect. Free accounts can generate pets with the public save preference.
- `PET_LIMIT=30` covers cats and dogs, public and private, together. Copies count as new pets. Creation locks the user row before counting, even for the first pet. The slot limit does not block updates or deletions. Private updates still require Pro. Deleting a pet frees one slot and removes its likes.
- `pet_likes` has one primary key per pet and viewer. Likes do not consume save slots.

## Space companion

Only an owner's public pet can be their primary profile and Space companion. A partial unique index on `pets.user_id` for `is_primary` and an owner row lock protect concurrent switches. Selection leaves the design revision, publication date and quota unchanged. Deleting or making the selected record private clears the choice in the same transaction. Publishing it again leaves that choice empty.

The signed-in Space client reads the current design on entry and on window focus. Only the owner sees the companion. Session data stays out of public results and multiplayer messages. Neither the Space world database nor replicated entities receive the pet. Validate the returned owner against the active player before rendering.

## API

Both `/api/pets` and the legacy `/skin/api/pets` base are registered. Saved design mutations use the account bearer token. The server assigns ownership, source type and licenses. Unsupported fields return 422.

| Method and path | Contract |
| --- | --- |
| GET /api/pets | `scope=discover\|mine\|liked`, optional `species=dog\|cat`, `order=recent\|popular`, `q`, `page`, `page_size` (12 by default, at most 36). Only mine includes unfiltered `usage` (`total` and `limit`) and the selected companion summary. Other viewers never see the selection. Recent sorts by first publication for public works and edit time for the owner. |
| GET /api/pets/primary | Authentication required. Returns `owner_id` and a minimal `pet` with id, name, species, config, schema_version, revision and `is_public: true`, or null. |
| PUT /api/pets/{id}/primary | Owner only. Send `primary` (boolean) and the current revision. Selecting a private pet returns 403 `private_pet`. Returns `is_primary` and the selected `primary` summary or null. A stale deselect can only affect its target. |
| POST /api/pets/text-jobs | Submits one cat or dog description for automatic saving. See [text generation](#text-generation) for consent, retention and polling. |
| GET /api/pets/{id} | Returns one visible design. Original text pets with saved generation details include `prompt` and `has_reference`. Never cache across accounts. |
| GET /api/pets/{id}/reference | Returns the processed upload for an accessible original photo pet. Returns 404 for text pets, copies, missing photos or hidden pets. |
| POST /api/pets/{id}/codex?revision=N | Submit a rendered V2 or V3 atlas as raw `image/png`. Returns 201 with `token` and `expires_in` (600 seconds). |
| GET /api/pets/{id}/codex/{token}.webp | Reads the install image with a temporary bearer URL. Returns 200 `image/webp` directly or 404 when expired or revoked. |
| POST /api/pets | Send `name`, `species`, `schema_version: 1`, the complete `config` and an explicit boolean `is_public`. See below for source fields. Creates a design at revision 1. |
| PATCH /api/pets/{id} | Send `revision` and one or more of `name` (alias `title`), `is_public`, or `config` together with `schema_version`. A private draft has no `published_at` until its first publication. Later edits and republishing preserve that date. |
| DELETE /api/pets/{id}?revision=N | Permanently removes the pet and likes. Returns 204. |
| PUT /api/pets/{id}/like | Send a boolean liked state. Repeated requests are idempotent. Only another user's public pet can be liked. |

For a creator's public page, use `GET /api/pets?owner_id={userId}` with the case-sensitive site ID provided in each pet's `creator_id`. The default `discover` scope accepts this filter. It limits results and counts to that creator's public pets, even when the creator is signed in. The response includes `owner` with `id` and the confirmed `username` (or null), including on empty pages. A missing or frozen account returns 404 `pet_unavailable`. Combining the filter with `mine` or `liked` returns 422.

On 409, inspect detail. For `pet_changed`, reopen the latest revision or save a new copy with its source ID. For `pet_limit`, delete an existing pet before creating another. The client must not retry stale updates by silently taking the latest revision.

### Codex desktop transfers

Render the saved design in the browser. The owner may export their own pet. Other visitors, including guests, may export a public design with an explicit CC BY-NC 4.0 grant. Keep attribution in the installation description. The export does not change the pet, consume a save slot or grant access to the reference photo. A stale revision returns 409 `pet_changed`.

POST a static RGBA PNG of at most 2 MiB. The API selects the layout from the image dimensions. Each cell measures 192 × 208 pixels. Rows and columns start at zero.

| Layout | Dimensions | Animation frames | Occupied cells including gaze |
| --- | --- | --- | --- |
| V2 | 1536 × 2288 | Rows 0–8 use the first 6, 8, 8, 4, 5, 8, 6, 6 and 6 cells respectively. | 74 |
| V3 | 1536 × 3536 | Rows 0–8 and 11–16 use the first four cells each. The final six rows add vertical and diagonal travel. | 77 |

Both layouts use row 0, column 6 for neutral gaze and all of rows 9 and 10 for the 16 directional gaze poses. Unused cells must be transparent. The API checks layout and occupancy, strips metadata, clears RGB in transparent pixels and encodes a lossless WebP. It cannot verify that client-supplied artwork matches the saved design. Every export gets a fresh 128-bit token. A transfer never replaces another visitor's image.

Use a direct HTTPS URL to the image endpoint. For V2, pass the URL as the encoded `imageUrl` in `codex://pets/install` with `name` and `spriteVersionNumber=2`. The [desktop install link](https://learn.chatgpt.com/docs/app/commands#pets) accepts only sprite versions 1 and 2. For V3, use the WebP with a local `pet.json` manifest containing `spriteVersionNumber: 3`. An [installation request in a new chat](https://learn.chatgpt.com/docs/app/commands#chats) can carry both the temporary URL and the manifest for the user to review and send.

Preview and confirmation can each request the same URL without browser cookies. Anyone holding this URL can read that image until expiry. Share the regular pet page instead. Each read checks the current owner, revision, visibility, public grant and account freeze state. Changes cannot remove a copy already installed.

Redis stores the encoded transfers with a ten-minute TTL, capped at 64 concurrent images of at most 2 MiB each. It uses the API's existing Redis service. Expiration does not control external backups or proxy logs. Keep transfer paths out of upstream access logs and caches. No database migration is required. The Nginx and app body-size exceptions apply only to the upload path. A saturated transfer cache returns 429. Redis outages or busy encoders return 503. A wrong media type returns 415, invalid atlases return 422 and oversized images return 413.

### Sources, publication and re-editing

List items, details and save responses include `source_type`, `parent_id` and the same `license` object as skins. Its fields are `code`, `public_license`, `version`, `granted_at` and `commercial_licensee_user_id`. The creator's rights are fixed when a record is created. Editing it in place preserves its provenance and rights.

- New manual designs default to `original-work`. Manual designs and re-edits have `source_type: "human-edited"`. The server determines the license automatically.
- For a new copy, supply `parent_id` of a pet of the same species. Owners inherit their source's rights and may copy their own private work. Reusing another creator's work requires a public source with a CC BY-NC 4.0 grant. Copies inherit that grant even if the original creator holds a commercial license. A missing or inaccessible source returns 404 `pet_unavailable`, a public source without a grant returns 403 `pet_remix_forbidden`, and a species mismatch returns 422 `invalid_pet`.
- For a generated result, supply `photo_job_id` instead of `parent_id`. The server checks the receipt against the owner and species, takes the original job license and records `image-to-pet` or `text-to-pet` according to the stored receipt. The job ID stays private. Combining the two IDs returns 422.
- Explicit `is_public: true` confirms the public CC BY-NC 4.0 grant. Existing clients omitting visibility on POST retain public visibility without granting reuse. An edit omitting visibility preserves the existing grant. For a legacy public work without a grant, the owner can explicitly confirm publication to allow re-edits.
- The workshop explains that saving publicly authorizes EntropyDrop to use the public design for model training. The CC license for other users only covers the design. Neither a CC license nor visibility alone establishes training permission.
- Setting `is_public: false` removes the current public grant and hides the pet from discovery and liked lists. The pet retains its likes and other users' previous copies keep their license snapshots. The API reports `parent_id: null` whenever the source has been deleted or is inaccessible to the viewer.

### Optional cat controls in schema version 1

Older imports may omit any of these fields. The account API fills missing face controls with their historical defaults on read and save. Region colors and calico orientation remain optional. A supplied field must have a valid string value. Explicit nulls return 422.

| Field | Accepted values |
| --- | --- |
| `face` | `classic`, `ragdoll` |
| `head` | `narrow`, `standard`, `wide` |
| `cheeks` | `auto`, `slim`, `round`, `full` |
| `nose` | `auto` or a six-digit hexadecimal color such as `#e4959c` |
| `bellyColor` | Six-digit hex color for the bib and underside of tabby and spotted cats |
| `pawColor` | Six-digit hex color for tabby paws |
| `backColor` | Six-digit hex ground color behind the dark patches of a tuxedo cat |
| `muzzleColor` | Six-digit hex color for the whisker pads and lower jaw of a tabby, spotted or tuxedo cat |
| `cheekColor` | Six-digit hex color for the adjacent facial fur of a tabby, spotted or tuxedo cat, including the eye surround on a tuxedo cat |
| `calicoFace` | `flipped` swaps the two colored patches of a calico face, crown and ears while preserving the white blaze and body markings |

The workshop renders saved cats without `face` using `classic`, including earlier Ragdolls. The new Ragdoll preset sets `face` to `ragdoll`. Face shape is independent of head width and coat pattern.

Cat `eyes` still accepts `odd` or a six-digit hexadecimal color. Dog designs still require `head` and a hexadecimal `nose` color.

### Optional dog controls in schema version 1

| Field | Accepted values |
| --- | --- |
| `faceStyle` | `hound` for a level muzzle with a flush nose, `bulldog` for a shaded brow and low, square jowls, or `chihuahua` for a block-shaped head and short muzzle |
| `earStyle` | `butterfly` for outward-facing feathered ears, `drop` for tapered hanging ears, `pointed` for upright tips, or `button` for small folded ears |
| `headHeight` | `tall` raises the crown independently of head width |
| `bodyLength` | `long` increases the distance between shoulders and hips without changing leg length |

Keep the standard `head`, `muzzle` and `ears` fields. Omit an override to
restore the shape defined by those fields. As with cat colors, null and
unknown values are invalid.

### Rollout order for optional fields

All pet records use one canonical configuration. An omitted cat region uses the original
mask. For a custom region, use `#RRGGBB`. Update the receipt processor and
API validation first, then readers and the workshop, then the photo worker.
An older strict validator rejects results with unknown keys. If generation
is rolled back, keep the new readers and validators for designs already saved.

The client write protocol is separate from the stored `schema_version: 1`.
Send `X-Pet-Client: 3` on pet writes, including photo jobs and Codex exports.
Even before the global minimum changes, replacing the configuration of a
design with the new proportion, face, ear or calico controls requires v3.
After publishing and checking the site, set `PET_MIN_CLIENT_VERSION=3` on
the API. The default of 1 allows a staged rollout. An obsolete writer gets
409 `pet_client_upgrade_required` before saving, charging or enqueueing.
Reload the workshop before submitting again. Reads, existing receipts and
the legacy `/skin/api/pets` path remain supported. For a rollback, lower the
minimum only if the replacement writer also preserves the optional fields.

## Migration and maintenance

### Canonical configuration backfill

Use the current API image after all writers support the current fields. Back up both tables first. The migration keeps the stable `schema_version` envelope at 1, which Space and the workshop share. It validates every saved pet and each non-null photo result against the same allowlist. It fills omitted cat fields with `face=classic`, `head=standard`, `cheeks=auto` and `nose=auto`. Explicit values win. A dog without an optional shape override already uses the current representation. Inferring a new shape from its breed alone could change a custom design.

The editable pet and the original photo result remain independent. Only changed JSON columns are written. Reference images, ownership, revision numbers, timestamps, visibility and license fields stay untouched. The dry run reports only counts.

```python
from database import engine
from pet_config_migration import migrate_pet_configs

with engine.begin() as connection:
    preview = migrate_pet_configs(connection)
print(preview)
```

Resolve any invalid rows before applying. Pass `apply=True` in a fresh transaction to rescan and apply. If either source contains invalid data, the migration returns the counts and writes nothing. On PostgreSQL the transaction takes an exclusive table lock on both tables with `NOWAIT`. Ordinary reads continue. Retry from a new transaction if another writer holds a conflicting lock. After commit, repeat the dry run and verify `invalid`, `pets_pending` and `results_pending` are zero. No table definition changes are needed.

### Table history and validation

Alembic `b926d31ce7a4` follows `13e82c5a70bf` (pet tables) and `a731ef3d509c` (primary selection). It preserves existing designs and visibility, clears any private primary selection and labels legacy designs `human-edited` with `unknown` rights and no public grant. Downgrading this migration loses provenance and license snapshots. Downgrading `a731ef3d509c` removes selections and downgrading `13e82c5a70bf` drops both tables.

The allowlist in `data/pet-v1.json` is generated by `node scripts/export-pet-schema.mjs` in the frontend. Review a diff before adopting an additive change. Incompatible changes require a new version and a reader or migration for existing records.

Run `python -m pytest tests/test_pets.py tests/test_pet_config_migration.py tests/test_pet_photo.py tests/test_pet_codex.py` for the API checks. Set `PET_FRONTEND_TEST_DIR` to a local frontend checkout with installed site dependencies and Chrome to run `python -m pytest tests/test_pet_browser.py`. The latter creates an isolated service and two ephemeral test users. Run `test_pet_quota_and_revision_races` from `tests/test_postgres_review.py` with a disposable PostgreSQL instance for real row locking.

## Text generation

The pet generator uses the same mode picker as the skin generator. Photo to Pet
is the default. A signed-in user can select Text to Pet when enabled, choose one
cat or dog and enter up to 300 characters. It uses the photo service's visibility,
license, quota, 5-credit charge, Pro priority and idempotent settlement rules.
The public license covers the saved design. The form explains who can see the
prompt before submission. DS sends the description to its local Qwen4-35B endpoint and
validates a single editable design. There is no image generation step for a text pet.

- `POST /api/pets/text-jobs` accepts a UUID `request_id`, `species` (`cat` or
  `dog`), `prompt`, `is_public`, `public_license_consent` (required true for a
  public save) and optional `retain_generation_details`. Files, duplicate fields
  and unknown options are rejected. The new site sends the retention option
  as true. Omitting it preserves the design-only behavior of older clients.
  No prompts or images are reconstructed for old pets.
- The 202 receipt and `GET /api/pets/photo-jobs/{request_id}` use the same
  account-scoped request ID across modes. Replays keep the original decision.
  Switching mode or species under that ID returns 409. The receipt and
  `GET /api/pets/photo-jobs` history label text jobs with `mode=text` and
  `species`. History includes `text_enabled=true` only when enabled.
  Use `GET /api/pets/photo-jobs/queue-status?mode=text` for this queue.
- Only an original text pet's `GET /api/pets/{id}` detail can include the
  retained user `prompt`. It uses `Cache-Control: private, no-store`. Guests
  can read public pets, and only the owner can read private pets. A frozen
  owner, deleted pet or unauthorized viewer gets 404. Copies and remixes do
  not inherit the prompt. It follows the original's visibility and cascades
  on deletion. Signed-in owners can recover their prompt after a reload.
  Existing image-backed text pets can still show their stored prompt.
  All text pets omit `has_reference` and return 404 on `/reference`.
- The JSON RQ task carries only the job ID. The DS worker reads the species
  and prompt once with `GETDEL` on the dedicated memory-only Redis. Queue
  TTL is 900 seconds and execution timeout is 75 seconds. Qwen4 receives text
  only at a loopback endpoint. Sampling coordinates are ignored. A cat bow
  maps to `bowtie` with the requested color. Photo processing is independent.
- When requested, a separate original prompt key lasts up to 990 seconds.
  Settlement commits the editable v1 design, optional `pet_text_prompts`
  row and receipt together. The absence of an image has no effect on success.
  A missing or invalid requested prompt, rejected input, species mismatch,
  expiry or failed inference triggers one refund under the receipt lock.
  Duplicate submissions and status reads reuse the same receipt. Transient
  read or database failures can retry before expiry. Staged keys are cleared
  after settlement and expire independently. Keep prompts out of receipts,
  history, listings, analytics, browser storage, logs, object storage and
  RQ results. Never persist the model template.
- Before deploying this backend, even with `PET_TEXT_ENABLED=false`, migrate
  `9ac0b43d7e61` → `ebd4c1a79302` → `ced7b691ce05` → `2ac416ce75b0`.
  These revisions add text provenance, a default-off retention flag and
  historical prompt field, then the prompt-only table. Leave old records in
  place. Deploy compatible settlement before the API and site. Pause new
  submissions and drain the queue before changing worker versions. Use the
  flag to roll back access and keep the schema with existing data.

Run `python -m pytest tests/test_pet_text.py tests/test_pet_photo.py` and
`python scripts/check_pet_photo.py --offline --text` for the combined browser
check with Chrome and the sibling frontend. Use a disposable PostgreSQL database
for `tests/test_postgres_review.py -k text_pet`. Follow the [DS deployment
guide](../scripts/pet_text_ds/README.md) for model checks, release and rollback.

## Photo generation

Migration `7e20c67bd05e` stores processed photos in `pet_reference_images`
keyed by pet ID. Reference visibility follows the pet at read time for every
stored photo, including those saved before this change. No additional migration
or backfill is needed. Receipts created without retention contain no recoverable
photo. Deploy the client that submits `public_license_consent` before enforcing
it on the API. On rollback drain pending jobs and leave the table in place.
Downgrading `7e20c67bd05e` deletes stored photos.

### Production preparation

Keep `PET_PHOTO_ENABLED` unset or `false` in the API and background service during
preparation. The default is off outside non-strict `ENVIRONMENT=development`.
ECS tasks always use the managed queue and singleton rules, even if an older
task definition omits `ENVIRONMENT`. Enable the feature explicitly on ECS.
No photo Redis connection, photo routes or receipt sweep are needed in this state.
The standard pet library remains independent.

Set `PET_PHOTO_REDIS_URL` in each service through its existing secret configuration.
Point the API, background service and worker to the same dedicated Redis instance
and database. The worker can reach it through a private tunnel. Use a direct
internal Redis URL in the API and background service. Loopback, the primary
`REDIS_URL` host and port, and a separate logical database on the same server
are unsuitable for photo storage. Keep Redis 7+ snapshot saves and AOF disabled.
The API reads `CONFIG GET save appendonly` before a new charge. If either value is
unsafe or cannot be verified, submissions and queue status return 503. The rest
of the account API, history and receipt processing remain available.

At release, start the worker, then explicitly set `PET_PHOTO_ENABLED=true` on
the singleton background service and then on the API. Ensure all API and background
instances support automatic saving and the authenticated queue status call succeeds
before releasing a frontend built with
`VITE_PET_PHOTO_ENABLED=true`. To pause, disable new submissions on the API
first. Keep the worker and background service enabled until pending and processing
receipts have settled, then disable the background switch.

### Local development

Use the Vite development server and a development account API. Set
`PET_PHOTO_ENABLED=false` to disable generation locally. The development
queue defaults to loopback port 16379. Keep its tunnel separate from production.

1. On the GPU host, use an isolated Python environment under `~/llms/pet-photo-dev/.venv`.
   Copy only `pet_photo_worker.py`, `pet_inference/` and `data/pet-v1.json` into
   `~/llms/pet-photo-dev/`. The worker needs Pillow, RQ and redis-py. Install the
   matching backend versions, or use the development worker's local offline copy.
   No account service settings or database credentials are needed.
2. Check available GPU memory and start the local model with
   `systemctl --user start qwen4-35b`. Wait for `curl -fsS http://127.0.0.1:8796/health`.
3. On the API Mac, run `bash scripts/dev_pet_photo.sh <ssh-destination>` after reboot
   or logout. This starts local Redis on loopback port 16379 with persistence disabled,
   verifies the SSH reverse tunnel reaches that exact instance, and starts the dedicated
   worker on the GPU host. It does not start the model or enable boot services.
   Check the worker with `journalctl --user -u pet-photo-dev` on the GPU host.
4. When all jobs have finished, stop the GPU worker with
   `systemctl --user stop pet-photo-dev`. Remove the temporary Mac services with
   `launchctl remove local.entropydrop.pet-photo-tunnel` and
   `launchctl remove local.entropydrop.pet-photo-redis`. Stop the model separately
   only if no other client needs it.

### Requests and receipts

The signed-in generator submits a multipart POST to `/api/pets/photo-jobs` with a
client-generated UUID `request_id`, `file`, `auto_save=true`, `retain_reference=true`,
and explicit booleans `is_public` and `public_license_consent`. The whole HTTP body
must fit in 512 KiB. As in skin generation, the browser fits a JPEG, PNG or WebP
on a white 768 × 768 canvas, preserving the aspect ratio and centering the photo.
It sends a JPEG of at most 480 KiB. The API accepts only single-frame JPEG, PNG
or WebP images of exactly 768 × 768 pixels. Invalid images return 422
`invalid_image` before any charge or queue operation. The API strips metadata
and places a temporary PNG in the dedicated Redis instance.
The RQ payload contains a receipt ID. The worker consumes the thumbnail with GETDEL.
Unclaimed worker inputs expire in 15 minutes. The reference flag defaults to false
for existing clients and requires automatic saving. When requested, a separate
sanitized JPEG is staged in memory until settlement (up to 990 seconds). The server
commits the reference only with the successful design. Failures discard the copy.
No camera file, image URL or reference data is included in the job result.

`GET /api/pets/{id}` includes `has_reference: true` only when the viewer can see
the photo. The image endpoint `GET /api/pets/{id}/reference` checks access again
before returning the JPEG with `Cache-Control: private, no-store`. Anyone,
including signed-out visitors, can view a public pet's reference image. Only
the owner can view a private pet's image. Changing the pet's visibility takes
effect on the next request. Missing or inaccessible images and frozen accounts
return 404. The photo belongs to the original saved pet and never transfers
to a copy or remix. Deleting the pet or account deletes the stored image via
the pet foreign key.

With `auto_save=true`, a successful job creates one design in My Pets. A public
choice also publishes the design to Discover with the CC BY-NC 4.0 grant described
above. A new public auto-save requires `public_license_consent=true`. The
client explains that the saved reference image will also be public and asks
permission for EntropyDrop to use both the public design and its published
reference image for model training. CC BY-NC 4.0 only covers the design.
Private pets, private images and personal generation histories are excluded.
Deleted designs and their images are excluded from new training runs.
Missing or declined consent returns
400 `pet_public_consent_required` before any charge or queue operation.
Retries preserve the original choices.
The API rejects missing visibility with 422 `invalid_pet` and a full library
with 409 `pet_limit` before charging. Private generation requires active Pro and
otherwise returns 403 `pet_private_pro_required`. The name combines the species and
the last four characters of the new pet ID. Job receipts stay private.

Omitting `auto_save` or setting it to false preserves the preview-only workflow.
In that case `is_public` is an optional preference for a later manual save. The
owner can change that choice on `POST /api/pets` using the receipt `id` as
`photo_job_id`. A retry always keeps the original request's saving and visibility
choices. Reading history or retrying an old UUID cannot publish a previous preview.

The server records the license on submission, `cc-by-nc-4.0` for Free and
`entropydrop-commercial-1.0` for Pro. Later plan changes and retries keep that license.
Each account may have one outstanding pet job, or two with Pro. RQ reads
`high_queue_image_to_pet` before `queue_image_to_pet`. Waiting jobs can gain
priority on a plan upgrade. The owner polls GET `/api/pets/photo-jobs/{request_id}`.
The response includes `status`, `queue_position` (number ahead), a license snapshot,
and a single `result` with `species` and `config` on completion. Requests with the
same account and UUID share one job and one five-credit debit. The API checks
available credits after Space holds. Failed jobs are refunded exactly once.
The singleton background service reconciles unfinished receipts even after the tab closes.
In local development the API lifespan task performs this work instead.
The API and background service lock the receipt and owner before saving. The pet
and completed receipt commit together. If the quota fills, Pro expires for a
private request or the account is frozen, settlement fails and refunds the charge
with `pet_limit`, `pet_private_pro_required` or `account_unavailable` respectively.
The service never changes a private request to public. Submission, status and
history return the original `is_public` and the automatically saved `saved_pet_id`.
The ID is null for previews, unfinished or failed jobs, and after deletion.
Use the pet endpoint for the current design and visibility after edits.

Deleting an auto-saved photo or text pet removes its design from generation
history and clears the receipt's result together with the original pet, prompt
and reference image. Status checks and repeated submissions with the same UUID
return the original completed receipt with `deleted: true`, `saved_pet_id: null`
and `result: null`. Clear pending UI state on this response. The original debit
stands and the receipt cannot create another copy. Existing copies remain
independent. Deleting a copy leaves the original and its history intact.
Preview-only photo receipts remain available for manual saves.

Failed receipts include `error` and `credits_refunded`. Show the refund confirmation
only when the flag is true. The worker and both settlement paths use these codes.

| Photo error | Meaning and guidance |
| --- | --- |
| `no_clear_cat_or_dog` | The model returned `other`. Ask for a clear photo of a real cat or dog. This result cannot distinguish a blurry photo from another animal, a drawing, a toy or a screen. |
| `multiple_pets` | The model returned `multiple`. Ask the user to crop the photo to one cat or dog. |
| `not_a_single_pet` | Older workers and unrecognized species provide no finer reason. Ask for a clear photo of just one cat or dog. |
| `invalid_image` | The image could not be decoded. Ask for a valid JPEG, PNG or WebP. Invalid uploads rejected before charging have no refund. |
| `generation_failed` | The model, queue or result processing failed. Suggest retrying later. |

For an existing deployment, update the web client, API and background service before
switching the worker to the new codes. Older settlement code discards the finer reasons.
No schema change or backfill is needed.

Authenticated `GET /api/pets/photo-jobs/queue-status` returns an uncached snapshot of the pet queue.
`queued_count` counts jobs waiting ahead of a new submission (only priority jobs for active Pro,
both queues for everyone else). It excludes running jobs. `estimated_minutes` estimates time
through completion, rounded up from average worker time per finished job (including failures)
times the number ahead plus the new job, divided by the number of live workers.
It is `null` when no jobs are waiting or timing data is unavailable. An unavailable queue
or missing worker returns 503.

GET `/api/pets/photo-jobs` returns the signed-in account's 12 most recent completed
designs in `items`, sorted by `created_at` and then `id`, both descending. Each entry
contains the receipt `id`, UTC `created_at`, `is_public`, `saved_pet_id`, `license.code`, `result.species` and
`result.config`. The private, uncached history skips deleted, refunded and invalid results.
Opening a previous result neither contacts the generation queue nor costs credits.

Run `python scripts/check_pet_photo.py --offline` with the sibling frontend and Chrome
to exercise generation with a simulated queue and an isolated SQLite database.
It checks Free public and Pro private saves in both lists before any edits,
then updates the same pets from history and checks a failed generation refund.
For an opt-in live test set `PET_TEST_CAT` and `PET_TEST_DOG` to absolute paths to
approved development photos, then run `python scripts/check_pet_photo.py` with the
development worker.
For offline checks run `python -m pytest tests/test_pet_photo.py pet_inference/test_inference.py`.
