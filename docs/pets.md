# Voxel Pet storage and discovery

The account API owns visibility, editing permissions, likes and quotas. The web workshop owns the rendering engine and the editable file format. A pet is independent of a skin generation job, a collection, or a purchase.

## Storage

- `pets` has one row per saved pet. It holds the stable ID, owner, name, immutable species, schema version, editable JSON, edit revision, visibility and timestamps. No photo, image URL, binary mesh, client HTML or unknown configuration keys are accepted. Generated previews are rendered locally. The asset service is not needed.
- Every account save appears immediately in discovery and has a stable publication date. Guests can read the design and the creator's confirmed display name. Frozen owners are omitted. Only the owner may rename, edit or delete a pet. The workshop explains publication before saving and keeps unfinished drafts on the device.
- `PET_LIMIT=30` covers cats and dogs together. Copies count as new pets. Creation locks the user row before counting, even for the first pet. An account at capacity can still edit and delete. Deleting a pet frees one slot and removes its likes.
- `pet_likes` has one primary key per pet and viewer. Likes do not consume save slots.

## Space companion

The optional **Follow me in Space** checkbox lives under **Manage**. A partial unique index on `pets.user_id` for `is_primary` and an owner row lock protect concurrent switches. Selection leaves the design revision, publication date and quota unchanged. Deleting the selected record clears the choice. No other pet is selected automatically.

The signed-in Space client reads the current design on entry and on window focus. Only the owner sees the companion. Session data stays out of public results and multiplayer messages. Neither the Space world database nor replicated entities receive the pet. Validate the returned owner against the active player before rendering.

## API

Both `/api/pets` and the legacy `/skin/api/pets` base are registered. Mutations use the ordinary account bearer token. Clients cannot set identities, attach photos or submit `is_public` on creation or update. Unsupported fields return 422.

| Method and path | Contract |
| --- | --- |
| GET /api/pets | `scope=discover\|mine\|liked`, optional `species=dog\|cat`, `order=recent\|popular`, `q`, `page`, `page_size` (12 by default, at most 36). Only mine includes unfiltered `usage` (`total` and `limit`) and the selected companion summary. Other viewers never see the selection. Recent sorts by first publication for public works and edit time for the owner. |
| GET /api/pets/primary | Authentication required. Returns `owner_id` and a minimal `pet` with id, name, species, config, schema_version and revision, or null. |
| PUT /api/pets/{id}/primary | Owner only. Send `primary` (boolean) and the current revision. Returns `is_primary` and the selected `primary` summary or null. A stale deselect can only affect its target. |
| GET /api/pets/{id} | Returns one visible design. Never cache across accounts. |
| POST /api/pets | Send name, species, schema_version 1 and the complete config. Creates a public record at revision 1 with a publication timestamp. |
| PATCH /api/pets/{id} | Send revision and a name, a config with schema_version, or both. Changes are immediately public. The first publication timestamp is stable. |
| DELETE /api/pets/{id}?revision=N | Permanently removes the pet and likes. Returns 204. |
| PUT /api/pets/{id}/like | Send a boolean liked state. Repeated requests are idempotent. Only another user's public pet can be liked. |

On 409, inspect detail. For `pet_changed`, reopen the latest revision or save a public copy. For `pet_limit`, delete an existing pet before creating another. The client must not retry stale updates by silently taking the latest revision.

### Cat face controls in schema version 1

Each of these cat fields is optional. The API preserves omitted fields, so earlier designs can still be saved and loaded without a migration. A supplied field must have a valid string value. Explicit nulls return 422.

| Field | Accepted values |
| --- | --- |
| `head` | `narrow`, `standard`, `wide` |
| `cheeks` | `auto`, `slim`, `round`, `full` |
| `nose` | `auto` or a six-digit hexadecimal color such as `#e4959c` |

Cat `eyes` still accepts `odd` or a six-digit hexadecimal color. Dog designs still require `head` and a hexadecimal `nose` color.

## Migration and maintenance

Upgrade through Alembic `13e82c5a70bf` (pet tables), then `a731ef3d509c` (primary pet selection) before enabling the API and web clients. Existing owners start without a primary pet. The public-only save policy uses the existing columns. Pair the account service with the workshop that explains public saves. Do not serve the previous private-save prompt against the new API. Leave both tables intact to preserve user designs. Downgrading `a731ef3d509c` removes the selection. Downgrading `13e82c5a70bf` drops both tables.

The allowlist in `data/pet-v1.json` is generated by `node scripts/export-pet-schema.mjs` in the frontend. Review a diff before adopting an additive change. Incompatible changes require a new version and a reader or migration for existing records.

Run `python -m pytest tests/test_pets.py` for the API checks. Set `PET_FRONTEND_TEST_DIR` to a local frontend checkout with installed site dependencies and Chrome to run `python -m pytest tests/test_pet_browser.py`. The latter creates an isolated service and two ephemeral test users. Run `test_pet_quota_and_revision_races` from `tests/test_postgres_review.py` with a disposable PostgreSQL instance for real row locking.
