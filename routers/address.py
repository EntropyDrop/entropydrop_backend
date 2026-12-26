from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List
from account_deletion import ensure_user_writable
from database import get_db
import models
import schemas
import auth
from shipping_address_rules import ADDRESS_FIELDS, ShippingAddressError, validate_address

router = APIRouter(prefix="/api/addresses", tags=["address"])


def _lock_writable_user(db: Session, user_id: str) -> models.User:
    user = db.query(models.User).filter_by(id=user_id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    ensure_user_writable(user)
    return user


@router.get("", response_model=List[schemas.ShippingAddressResponse])
def get_addresses(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Get all shipping addresses for the user"""
    addresses = (
        db.query(models.ShippingAddress)
        .filter(models.ShippingAddress.user_id == current_user.id)
        .order_by(
            models.ShippingAddress.is_default.desc().nullslast(),
            models.ShippingAddress.created_at.desc(),
        )
        .all()
    )
    return addresses


@router.post("", response_model=schemas.ShippingAddressResponse)
def create_address(
    req: schemas.ShippingAddressCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Create new shipping address"""
    _lock_writable_user(db, current_user.id)

    # Limit to 10 addresses (checked under the locked user row)
    count = (
        db.query(models.ShippingAddress)
        .filter(models.ShippingAddress.user_id == current_user.id)
        .count()
    )
    if count >= 10:
        raise HTTPException(status_code=400, detail="Maximum of 10 shipping addresses can be stored")

    try:
        normalized = validate_address(req.model_dump())
    except ShippingAddressError as exc:
        raise HTTPException(status_code=422, detail=exc.detail)

    is_default = bool(req.is_default)
    # If set as default, unset other default addresses first
    if is_default:
        db.query(models.ShippingAddress).filter(
            models.ShippingAddress.user_id == current_user.id,
            models.ShippingAddress.is_default == True,
        ).update({"is_default": False}, synchronize_session=False)

    address = models.ShippingAddress(
        user_id=current_user.id,
        **normalized,
        is_default=is_default,
    )
    db.add(address)
    db.commit()
    db.refresh(address)
    return address


@router.put("/{id}", response_model=schemas.ShippingAddressResponse)
def update_address(
    id: str,
    req: schemas.ShippingAddressUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Update shipping address"""
    _lock_writable_user(db, current_user.id)

    address = (
        db.query(models.ShippingAddress)
        .filter(
            models.ShippingAddress.id == id,
            models.ShippingAddress.user_id == current_user.id,
        )
        .with_for_update()
        .populate_existing()
        .first()
    )

    if not address:
        raise HTTPException(status_code=404, detail="Address not found")

    # Validate the merged address; a country-only update can change required
    # fields. Do this before changing defaults or writing any address data.
    update_data = req.model_dump(exclude_unset=True)
    if "is_default" in update_data and update_data["is_default"] is None:
        raise HTTPException(status_code=422, detail="is_default cannot be null")
    merged = {key: getattr(address, key) for key in ADDRESS_FIELDS}
    merged.update({key: value for key, value in update_data.items() if key in ADDRESS_FIELDS})
    try:
        normalized = validate_address(merged)
    except ShippingAddressError as exc:
        raise HTTPException(status_code=422, detail=exc.detail)
    update_data.update(normalized)

    # If updated to default, unset other default addresses first
    if req.is_default:
        db.query(models.ShippingAddress).filter(
            models.ShippingAddress.user_id == current_user.id,
            models.ShippingAddress.id != id,
            models.ShippingAddress.is_default == True,
        ).update({"is_default": False}, synchronize_session=False)

    # Update fields
    for key, value in update_data.items():
        setattr(address, key, value)

    db.commit()
    db.refresh(address)
    return address


@router.delete("/{id}")
def delete_address(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Delete shipping address"""
    _lock_writable_user(db, current_user.id)

    address = (
        db.query(models.ShippingAddress)
        .filter(
            models.ShippingAddress.id == id,
            models.ShippingAddress.user_id == current_user.id,
        )
        .with_for_update()
        .populate_existing()
        .first()
    )

    if not address:
        raise HTTPException(status_code=404, detail="Address not found")

    db.delete(address)
    db.commit()
    return {"message": "Address deleted"}
