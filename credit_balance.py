"""All debits respect cloud Space holds while sharing the user's row lock."""
from account_deletion import ensure_user_writable


def available_balance(db, user):
    from models import SpaceCreditReservation
    held = db.query(SpaceCreditReservation).filter_by(user_id=user.id, state="reserved").count()
    return max(0, int(user.credits or 0) - held)


def lock_balance(db, user, *, allow_frozen: bool = False):
    # Refresh balance and deletion-freeze flag under row lock so in-flight writes
    # cannot race past a concurrent account freeze.
    db.refresh(user, attribute_names=["credits", "deletion_frozen_at"], with_for_update=True)
    if not allow_frozen:
        ensure_user_writable(user)
    return available_balance(db, user)
