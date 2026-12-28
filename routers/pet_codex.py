"""Temporary, per-install sprite transfers from Pets to a Codex desktop client."""
import hashlib
from io import BytesIO
import re
import secrets
from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from PIL import Image
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

import auth
from backend_utils import redis_conn
from database import get_db
from http_middleware import PET_CODEX_REQUEST_BODY_LIMIT_BYTES as MAX_BYTES
from licenses import LICENSE_CC_BY_NC_4
from models import Pet, User
from rate_limit import limiter

router = APIRouter()
TTL_SECONDS = 600
MAX_TRANSFERS = 64
# Leading occupied cells per row, plus a separate neutral pose at (row 0, col 6).
ATLAS_LAYOUTS = {
    (1536, 2288): (6, 8, 8, 4, 5, 8, 6, 6, 6, 8, 8),  # V2
    (1536, 3536): (4,) * 9 + (8, 8) + (4,) * 6,  # V3, including six extra travel directions
}
NO_STORE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
# Bound full-resolution decoder/encoder allocations even during concurrent uploads.
_encoders = BoundedSemaphore(2)

# Atomically cap active transfers across all workers. The index contains only
# opaque digests and expires too. A preview followed by an install needs two GETs.
STORE_TRANSFER = """
local now = redis.call('TIME')
local ms = now[1] * 1000 + math.floor(now[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ms)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
if not redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[2], 'NX') then return 0 end
redis.call('ZADD', KEYS[1], ms + ARGV[2] * 1000, KEYS[2])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""


def _validate_cells(alpha: Image.Image, columns_used: tuple[int, ...]):
    for row, count in enumerate(columns_used):
        for column in range(8):
            x, y = column * 192, row * 208
            cell = alpha.crop((x, y, x + 192, y + 208))
            visible = 192 * 208 - cell.histogram()[0]
            used = column < count or (row == 0 and column == 6)  # neutral gaze
            if (used and not 50 <= visible <= 192 * 208 * .95) or (not used and visible):
                raise HTTPException(422, "invalid_codex_atlas")


def _webp(data: bytes) -> bytes:
    try:
        with Image.open(BytesIO(data), formats=["PNG"]) as incoming:
            layout = ATLAS_LAYOUTS.get(incoming.size)
            if (layout is None or incoming.mode != "RGBA"
                    or incoming.get_format_mimetype() != "image/png"):
                raise HTTPException(422, "invalid_codex_atlas")
            incoming.verify()
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            image.load()
            alpha = image.getchannel("A")
            _validate_cells(alpha, layout)
            # No reference photos, PNG metadata, or RGB payload in transparent pixels.
            image.info.clear()
            image.paste((0, 0, 0, 0), mask=alpha.point([255] + [0] * 255))
            result = BytesIO()
            image.save(result, format="WEBP", lossless=True, method=2, exact=True)
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, EOFError, OverflowError) as exc:
        raise HTTPException(422, "invalid_codex_atlas") from exc
    if result.tell() > MAX_BYTES:
        raise HTTPException(413, "codex_atlas_too_large")
    return result.getvalue()


def _current_pet(db: Session, pet_id: str):
    row = db.query(Pet.id, Pet.user_id, Pet.revision, Pet.is_public, Pet.public_license).join(
        User, Pet.user_id == User.id,
    ).filter(Pet.id == pet_id, User.deletion_frozen_at.is_(None)).first()
    if row is None:
        raise HTTPException(404, "pet_unavailable", headers=NO_STORE)
    return row


def _key(pet, token: str) -> str:
    # Re-read this state for every GET so an edit, withdrawal or owner change
    # invalidates the URL. Don't put the actual bearer token in Redis keys.
    # The cache key schema stays at v2 for both atlas sizes so in-flight links keep working.
    state = f"{pet.id}:{pet.user_id}:{pet.revision}:{pet.is_public}:{pet.public_license}:{token}"
    return "{pet-codex}:v2:" + hashlib.sha256(state.encode()).hexdigest()


async def _png_body(request: Request) -> bytes:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "image/png":
        raise HTTPException(415, "invalid_codex_atlas")
    data = await request.body()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "codex_atlas_too_large")
    return data


@router.post("/{pet_id}/codex", status_code=201)
@limiter.limit("6/minute; 30/hour", override_defaults=False)
def prepare_codex_pet(request: Request, pet_id: str, revision: int = Query(ge=1, le=2147483647),
                      data: bytes = Depends(_png_body), db: Session = Depends(get_db),
                      viewer: User | None = Depends(auth.get_current_user_optional)):
    pet = _current_pet(db, pet_id)
    if viewer is None or viewer.id != pet.user_id:
        if not pet.is_public:
            raise HTTPException(404, "pet_unavailable")
        if pet.public_license != LICENSE_CC_BY_NC_4:
            raise HTTPException(403, "pet_remix_forbidden")
    if revision != pet.revision:
        raise HTTPException(409, "pet_changed")
    if not _encoders.acquire(blocking=False):
        raise HTTPException(503, "codex_unavailable")
    try:
        webp = _webp(data)
    finally:
        _encoders.release()
    token = secrets.token_hex(16)
    try:
        saved = redis_conn.eval(STORE_TRANSFER, 2, "{pet-codex}:active", _key(pet, token),
                                MAX_TRANSFERS, TTL_SECONDS, webp)
    except RedisError as exc:
        raise HTTPException(503, "codex_unavailable") from exc
    if saved != 1:
        raise HTTPException(429, "codex_unavailable")
    return {"token": token, "expires_in": TTL_SECONDS}


@router.get("/{pet_id}/codex/{token}.webp", response_class=Response,
            responses={200: {"content": {"image/webp": {}}}})
@limiter.limit("30/minute; 240/hour", override_defaults=False)
def codex_image(request: Request, pet_id: str, token: str, db: Session = Depends(get_db)):
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise HTTPException(404, "pet_unavailable", headers=NO_STORE)
    pet = _current_pet(db, pet_id)
    try:
        webp = redis_conn.get(_key(pet, token))
    except RedisError as exc:
        raise HTTPException(503, "codex_unavailable", headers=NO_STORE) from exc
    if not webp:
        raise HTTPException(404, "pet_unavailable", headers=NO_STORE)
    return Response(webp, media_type="image/webp", headers=NO_STORE)
