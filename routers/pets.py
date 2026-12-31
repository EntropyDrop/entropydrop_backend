"""Account-owned pet designs, publication, and licensed re-edits."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Annotated, Literal
import unicodedata

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased

import auth
import licenses
from config import settings
from database import get_db
from models import Pet, PetLike, PetPhotoJob, PetReferenceImage, User
from routers import pet_codex


def private_response(request: Request, response: Response):
    # Even discovery can include viewer-specific likes and ownership.
    response.headers["Cache-Control"] = "private, no-store"
    # This shared dependency also covers photo submissions, before charging
    # or enqueueing. Keep reads available for old saves and outstanding jobs.
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        minimum = settings.PET_MIN_CLIENT_VERSION
        version = request.headers.get("X-Pet-Client", "1")
        if minimum > 1 and (not re.fullmatch(r"[1-9][0-9]{0,3}", version) or int(version) < minimum):
            raise HTTPException(409, "pet_client_upgrade_required", headers={
                "Cache-Control": "private, no-store", "X-Pet-Min-Client": str(minimum),
            })


router = APIRouter(prefix="/api/pets", tags=["pets"], dependencies=[Depends(private_response)])
router.include_router(pet_codex.router)
SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "data/pet-v1.json").read_text())
Species = Literal["dog", "cat"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
Revision = Annotated[int, Field(ge=1, le=2147483647)]
COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def validate_config(species: Species, config: dict):
    """Accept the canonical engine output, never photos, HTML, URLs or arbitrary extra fields."""
    invalid = HTTPException(422, "invalid_pet")
    schema = SCHEMA[species]
    fields = {*schema["options"], *schema["colors"], "bodyScale", "legScale"}
    # Earlier v1 cats omit some or all face controls. Preserve their payloads
    # exactly and validate every supplied field, including explicit nulls.
    required = fields - {"face", "head", "cheeks", "nose"} if species == "cat" else fields
    optional_colors = schema.get("optionalColors", ())
    optional_options = schema.get("optionalOptions", {})
    allowed = fields | set(optional_colors) | set(optional_options)
    if species == "dog":
        allowed.update(("marks", "markingMap"))
    if not required <= config.keys() <= allowed:
        raise invalid
    for key, values in (schema["options"] | optional_options).items():
        if key in config and config[key] not in values:
            raise invalid
    for key in (*schema["colors"], *optional_colors):
        if key not in config:
            continue
        value = config[key]
        if species == "cat" and (key, value) in (("eyes", "odd"), ("nose", "auto")):
            continue
        if not isinstance(value, str) or not COLOR.fullmatch(value):
            raise invalid
    for key, low, high in (("bodyScale", 70, 145), ("legScale", 55, 155)):
        value = config[key]
        if type(value) is not int or not low <= value <= high or value % 5:
            raise invalid
    if "marks" in config:
        marks = config["marks"]
        if not isinstance(marks, dict) or any(
            key not in schema["marks"] or not isinstance(value, str) or not COLOR.fullmatch(value)
            for key, value in marks.items()
        ):
            raise invalid
    if "markingMap" in config:
        grid = config["markingMap"]
        sizes = schema["grids"][config["muzzle"]]
        if not isinstance(grid, dict) or "face" not in grid or grid.keys() - sizes.keys():
            raise invalid
        for key, rows in grid.items():
            w, h = sizes[key]
            if not isinstance(rows, list) or len(rows) != h or any(
                not isinstance(row, str) or len(row) != w or set(row) - set(schema["pixels"])
                for row in rows
            ):
                raise invalid


class PetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("name", check_fields=False)
    @classmethod
    def clean_name(cls, name):
        if name is not None and any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") or
                                    (unicodedata.category(c) == "Cf" and c != "\u200d") for c in name):
            raise ValueError("Invalid pet name")
        return name


class NewPet(PetInput):
    name: Name
    species: Species
    schema_version: Literal[1]
    config: dict
    is_public: bool = True
    parent_id: Annotated[str, StringConstraints(min_length=1, max_length=16)] | None = None
    photo_job_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class PetChanges(PetInput):
    revision: Revision
    name: Name | None = Field(default=None, validation_alias=AliasChoices("name", "title"))
    config: dict | None = None
    schema_version: Literal[1] | None = None
    is_public: bool | None = None


class PrimaryChoice(PetInput):
    revision: Revision
    primary: bool


class Like(PetInput):
    liked: bool


def usage(db, user_id):
    total = db.query(func.count(Pet.id)).filter(Pet.user_id == user_id).scalar()
    return {"total": total, "limit": settings.PET_LIMIT}


def lock_owner(db, user_id):
    # Serialize quotas on a stable row, including two simultaneous first creations.
    owner = db.query(User).filter(User.id == user_id, User.deletion_frozen_at.is_(None)).with_for_update().populate_existing().first()
    if not owner:
        raise HTTPException(403, "account_unavailable")
    return owner


def owned(db, user_id, pet_id, revision):
    pet = db.query(Pet).filter_by(id=pet_id, user_id=user_id).with_for_update().populate_existing().first()
    if not pet:
        raise HTTPException(404, "pet_unavailable")
    if pet.revision != revision:
        raise HTTPException(409, "pet_changed")
    return pet


def utc_timestamp(value):
    # SQLite can return stored UTC timestamps without their timezone.
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def describe(pet, user, viewer_id, likes, liked, parent_id):
    return {
        "id": pet.id, "name": pet.name, "species": pet.species, "config": pet.config,
        "schema_version": pet.schema_version, "revision": pet.revision,
        "is_public": pet.is_public, "is_mine": pet.user_id == viewer_id,
        "is_primary": pet.user_id == viewer_id and pet.is_public and pet.is_primary,
        "source_type": pet.source_type, "parent_id": parent_id, "license": licenses.license_payload(pet),
        "creator_id": user.id, "creator": user.public_username, "likes": likes, "liked": bool(liked),
        "updated_at": utc_timestamp(pet.updated_at), "published_at": utc_timestamp(pet.published_at),
    }


# Aggregate the number of votes from the unique relation so unlikes and account deletion
# cannot leave a stale counter. A list page uses a single query for all previews.
like_count = select(func.count(PetLike.user_id)).where(PetLike.pet_id == Pet.id).correlate(Pet).scalar_subquery()


def cards(db, viewer_id):
    liked = select(PetLike.pet_id).where(PetLike.pet_id == Pet.id, PetLike.user_id == viewer_id).exists()
    # Retain a derivative's snapshot if the source disappears, but never
    # expose the ID of another user's private, frozen or deleted source.
    source = aliased(Pet)
    creator = aliased(User)
    parent_id = select(source.id).join(creator, creator.id == source.user_id).where(
        source.id == Pet.parent_id, creator.deletion_frozen_at.is_(None),
        or_(source.is_public.is_(True), source.user_id == viewer_id),
    ).correlate(Pet).scalar_subquery()
    return db.query(Pet, User, like_count, liked, parent_id).join(User, User.id == Pet.user_id).filter(
        User.deletion_frozen_at.is_(None)
    )


@router.get("")
def list_pets(
    scope: Literal["discover", "mine", "liked"] = "discover",
    owner_id: str | None = Query(None, min_length=1, max_length=16, pattern=r"^[A-Za-z0-9_-]+$"),
    species: Species | None = None,
    order: Literal["recent", "popular"] = "recent",
    q: str = Query("", max_length=64),
    page: int = Query(1, ge=1, le=100000),
    page_size: int = Query(12, ge=1, le=36),
    db: Session = Depends(get_db),
    viewer: User | None = Depends(auth.get_current_user_optional),
):
    uid = viewer.id if viewer else None
    if owner_id is not None and scope != "discover":
        raise HTTPException(422, "invalid_pet_scope")
    if scope != "discover" and not uid:
        raise HTTPException(401, "login_required")
    query = cards(db, uid)
    owner = None
    if scope == "mine":
        query = query.filter(Pet.user_id == uid)
    else:
        query = query.filter(Pet.is_public.is_(True))
        if owner_id is not None:
            # The heading must also identify a public profile with zero matching pets.
            owner = db.query(User).filter(User.id == owner_id, User.deletion_frozen_at.is_(None)).first()
            if owner is None:
                raise HTTPException(404, "pet_unavailable")
            query = query.filter(Pet.user_id == owner_id)
        if scope == "liked":
            query = query.filter(Pet.id.in_(select(PetLike.pet_id).where(PetLike.user_id == uid)))
    if species:
        query = query.filter(Pet.species == species)
    if term := q.strip():
        query = query.filter(or_(Pet.name.icontains(term, autoescape=True),
                                and_(User.profile_setup_completed.is_(True), User.username.icontains(term, autoescape=True))))
    total = query.with_entities(func.count(Pet.id)).scalar()
    if order == "popular":
        query = query.order_by(like_count.desc())
    date = Pet.updated_at if scope == "mine" else Pet.published_at
    page = min(page, max(1, (total + page_size - 1) // page_size))
    rows = query.order_by(date.desc(), Pet.id.desc()).offset((page - 1) * page_size).limit(page_size)
    result = {"items": [describe(p, u, uid, count, liked, parent) for p, u, count, liked, parent in rows],
              "total": total, "page": page, "page_size": page_size,
              "primary": primary_summary(db, uid) if scope == "mine" else None,
              "usage": usage(db, uid) if scope == "mine" else None}
    if owner is not None:
        result["owner"] = {"id": owner.id, "username": owner.public_username}
    return result


def primary_summary(db, uid):
    # Independent of species filters and pagination in My Pets.
    row = db.query(Pet.id, Pet.name).filter_by(user_id=uid, is_primary=True, is_public=True).first()
    return {"id": row.id, "name": row.name} if row else None


@router.get("/primary")
def get_primary(db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    pet = db.query(Pet).join(User, User.id == Pet.user_id).filter(
        Pet.user_id == user.id, Pet.is_primary.is_(True), Pet.is_public.is_(True), User.deletion_frozen_at.is_(None)
    ).one_or_none()
    return {"owner_id": user.id, "pet": None if not pet else {
        "id": pet.id, "name": pet.name, "species": pet.species, "schema_version": pet.schema_version,
        "config": pet.config, "revision": pet.revision, "is_public": pet.is_public,
    }}


@router.put("/{pet_id}/primary")
def set_primary(pet_id: str, data: PrimaryChoice, db: Session = Depends(get_db),
                user: User = Depends(auth.get_current_user)):
    owner = lock_owner(db, user.id)
    pet = owned(db, owner.id, pet_id, data.revision)
    if data.primary and not pet.is_public:
        raise HTTPException(403, "private_pet")
    # Clear the old selection first within the same transaction. A delayed
    # deselect for a different pet cannot clear the owner's current choice.
    if data.primary and not pet.is_primary:
        db.query(Pet).filter_by(user_id=owner.id, is_primary=True).update({Pet.is_primary: False})
    pet.is_primary = data.primary
    db.flush()
    result = {"is_primary": pet.is_primary, "primary": primary_summary(db, owner.id)}
    db.commit()
    return result


def visible_pet(pet_id, uid):
    return and_(Pet.id == pet_id, or_(Pet.is_public.is_(True), Pet.user_id == uid))


@router.get("/{pet_id}")
def get_pet(pet_id: str, db: Session = Depends(get_db), viewer: User | None = Depends(auth.get_current_user_optional)):
    uid = viewer.id if viewer else None
    # The photo belongs to the saved pet. A copy can share its job ID without inheriting the image.
    has_reference = select(PetReferenceImage.pet_id).where(PetReferenceImage.pet_id == Pet.id).exists()
    row = cards(db, uid).add_columns(has_reference).filter(visible_pet(pet_id, uid)).first()
    if not row:
        raise HTTPException(404, "pet_unavailable")
    pet, user, count, liked, parent, has_photo = row
    result = describe(pet, user, uid, count, liked, parent)
    if pet.source_type == "image-to-pet" and has_photo:
        result["has_reference"] = True
    return result


@router.get("/{pet_id}/reference", response_class=Response,
            responses={200: {"content": {"image/jpeg": {}}}})
def get_reference(pet_id: str, db: Session = Depends(get_db), viewer: User | None = Depends(auth.get_current_user_optional)):
    uid = viewer.id if viewer else None
    row = db.query(PetReferenceImage.jpeg).join(Pet, Pet.id == PetReferenceImage.pet_id).join(
        User, Pet.user_id == User.id
    ).filter(visible_pet(pet_id, uid), Pet.source_type == "image-to-pet", User.deletion_frozen_at.is_(None)).first()
    if not row:
        raise HTTPException(404, "pet_unavailable", headers={"Cache-Control": "private, no-store"})
    return Response(row.jpeg, media_type="image/jpeg", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


def require_save_access(owner: User, is_public: bool):
    # Check the refreshed owner under lock. Expiry never publishes an existing pet.
    if not is_public and not owner.is_pro_active:
        raise HTTPException(403, "pet_private_pro_required")


def require_create_access(db, owner: User, is_public: bool):
    require_save_access(owner, is_public)
    if usage(db, owner.id)["total"] >= settings.PET_LIMIT:
        raise HTTPException(409, "pet_limit")


def creation_license(db, owner, data):
    if data.photo_job_id is not None:
        from pet_photo import photo_license_for_save
        return photo_license_for_save(db, owner, data.photo_job_id, data.species)
    if data.parent_id is not None:
        # Taking the same lock as PATCH serializes a remix with withdrawal.
        parent = db.query(Pet).join(User, User.id == Pet.user_id).filter(
            Pet.id == data.parent_id, User.deletion_frozen_at.is_(None),
            or_(Pet.is_public.is_(True), Pet.user_id == owner.id),
        ).with_for_update(of=Pet).populate_existing().first()
        if not parent:
            raise HTTPException(404, "pet_unavailable")
        if parent.user_id != owner.id and parent.public_license != licenses.LICENSE_CC_BY_NC_4:
            raise HTTPException(403, "pet_remix_forbidden")
        if parent.species != data.species:
            raise HTTPException(422, "invalid_pet")
        return licenses.source_license(owner, parent)
    return licenses.LICENSE_ORIGINAL


def insert_pet(db, owner: User, data: NewPet, code: str, *, pet_id: str | None = None):
    """Insert an authorized design under the owner lock. The caller commits the transaction."""
    now = datetime.now(timezone.utc)
    # Older clients saved publicly without asking about reuse. Only an
    # explicit publication records the separate public license.
    publish = data.is_public and "is_public" in data.model_fields_set
    pet = Pet(
        id=pet_id, user_id=owner.id, name=data.name, species=data.species, config=data.config,
        is_public=data.is_public, published_at=now if data.is_public else None,
        source_type="image-to-pet" if data.photo_job_id else "human-edited",
        parent_id=data.parent_id, photo_job_id=data.photo_job_id,
        license=code, public_license=licenses.public_license_for(code, publish, consent=publish),
        license_version=licenses.LICENSE_VERSION, license_granted_at=now,
    )
    db.add(pet)
    db.flush()
    return pet


@router.post("", status_code=201)
def create_pet(data: NewPet, db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    if data.photo_job_id is not None and data.parent_id is not None:
        raise HTTPException(422, "invalid_pet")
    validate_config(data.species, data.config)
    owner = lock_owner(db, user.id)
    require_create_access(db, owner, data.is_public)
    pet = insert_pet(db, owner, data, creation_license(db, owner, data))
    result = describe(pet, owner, owner.id, 0, False, data.parent_id)
    db.commit()
    return result


@router.patch("/{pet_id}")
def update_pet(pet_id: str, data: PetChanges, db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    if ((data.config is None) != (data.schema_version is None)
            or (data.config is None and data.name is None and data.is_public is None)
            or ("is_public" in data.model_fields_set and data.is_public is None)):
        raise HTTPException(422, "invalid_pet")
    owner = lock_owner(db, user.id)
    pet = owned(db, owner.id, pet_id, data.revision)
    require_save_access(owner, pet.is_public if data.is_public is None else data.is_public)
    if data.config is not None:
        validate_config(pet.species, data.config)
        pet.config = data.config
    if data.name is not None:
        pet.name = data.name
    pet.updated_at = datetime.now(timezone.utc)
    if data.is_public is not None:
        pet.is_public = data.is_public
        pet.public_license = licenses.public_license_for(pet.license, pet.is_public, consent=pet.is_public)
        if not pet.is_public:
            pet.is_primary = False
        elif pet.published_at is None:
            # Re-publishing cannot move a design to the front of discovery.
            pet.published_at = pet.updated_at
    pet.revision += 1
    db.flush()
    result = get_pet(pet.id, db, owner)
    db.commit()
    return result


@router.delete("/{pet_id}", status_code=204)
def delete_pet(pet_id: str, revision: Revision, db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    pet = owned(db, user.id, pet_id, revision)
    db.query(PetLike).filter_by(pet_id=pet.id).delete(synchronize_session=False)
    # SQLite can run without foreign-key actions. Keep private history consistent there too.
    if pet.photo_job_id:
        db.query(PetReferenceImage).filter_by(pet_id=pet.id).delete(synchronize_session=False)
        db.query(PetPhotoJob).filter_by(saved_pet_id=pet.id).update({PetPhotoJob.saved_pet_id: None})
    db.delete(pet)
    db.commit()


@router.put("/{pet_id}/like")
def set_like(pet_id: str, data: Like, db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    # Lock the same pet as edits and deletion. PUT is safe to repeat on a lost response.
    pet = db.query(Pet).join(User, User.id == Pet.user_id).filter(
        Pet.id == pet_id, Pet.is_public.is_(True), User.deletion_frozen_at.is_(None)
    ).with_for_update(of=Pet).first()
    if not pet:
        raise HTTPException(404, "pet_unavailable")
    if pet.user_id == user.id:
        raise HTTPException(403, "own_pet")
    vote = db.get(PetLike, (pet.id, user.id))
    if data.liked and vote is None:
        db.add(PetLike(pet_id=pet.id, user_id=user.id))
    elif not data.liked and vote is not None:
        db.delete(vote)
    db.flush()
    count = db.query(PetLike).filter_by(pet_id=pet.id).count()
    db.commit()
    return {"liked": data.liked, "likes": count}
