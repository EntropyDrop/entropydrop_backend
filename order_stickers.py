"""Immutable sticker text assembled from trusted order sources."""
from urllib.parse import quote
import models
import schemas


def sticker_snapshot(db, log, model_type, language="en", kit_specifications=None):
    if model_type != "Cute DIY Kit":
        return None
    model_name = kit_specifications.product_name.removesuffix(" DIY kit") if kit_specifications else "CUTE-7cm"
    publisher = db.query(models.User).filter_by(id=log.user_id).first() if log.user_id else None
    snapshot = schemas.OrderStickerSnapshot(
        origin="order", brand="EntropyDrop", model_name=model_name,
        skin_id=log.id, skin_name=log.name or (log.prompt or "")[:100] or "Untitled",
        publisher_id=log.user_id or "", publisher_name=(publisher.public_username if publisher else None) or "Unknown publisher",
        source_url=f"https://entropydrop.com/skin/?id={quote(log.id, safe='')}",
        source_is_public=log.is_public,
        labels=schemas.StickerLabels(publisher="发布者", user_id="用户 ID", source="皮肤") if language == "zh-hans"
            else schemas.StickerLabels(publisher="Published by", user_id="User ID", source="Skin"),
    ).model_dump(mode="json")
    return {**snapshot, "publisher_name_verified": True}


def visible_publisher_snapshot(db, snapshot):
    if not isinstance(snapshot, dict) or "publisher_name" not in snapshot:
        return snapshot
    if snapshot.get("publisher_name_verified") is True:
        return {key: value for key, value in snapshot.items() if key != "publisher_name_verified"}

    # Purchase-time labels recorded before confirmation could contain a Google name.
    publisher_id = snapshot.get("publisher_id")
    publisher = db.get(models.User, publisher_id) if publisher_id else None
    if publisher and not (publisher.google_id or publisher.picture):
        return snapshot
    public_name = publisher.public_username if publisher else None
    return {**snapshot, "publisher_name": public_name or "Unknown publisher"}
