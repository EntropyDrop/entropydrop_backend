import asyncio
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form, Query
from typing import List, Optional, Literal
from sqlalchemy.orm import Session
import uuid
from database import get_db
import models
import schemas
import auth
from s3_utils import get_cdn_url, generate_presigned_url_get, get_s3_url
import backend_utils
import licenses
from media_validation import validate_image
from config import settings

router = APIRouter(prefix="/api", tags=["collections"])

@router.get("/licenses/preview")
def preview_skin_license(
    operation: Literal["generate", "save"],
    parent: Optional[str] = None,
    source_rights: Optional[Literal["original", "external"]] = None,
    is_public: bool = True,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    parent_log = None
    if parent:
        parent_log = db.query(models.GenerationLog).filter(
            models.GenerationLog.id == parent,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.withdrawal.is_(None),
            models.GenerationLog.status == "success",
        ).first()
        if not parent_log:
            raise HTTPException(status_code=404, detail="Parent skin not found")
        if not parent_log.is_public and parent_log.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Permission denied")
    return licenses.license_preview(current_user, operation, parent_log, source_rights, is_public)


def visible_logs(viewer_id=None, public_only=False):
    from sqlalchemy import or_
    log = models.GenerationLog
    return (
        log.is_deleted == False,
        log.status == "success",
        log.withdrawal.is_(None),
        log.is_public == True if public_only or not viewer_id else
        or_(log.is_public == True, log.user_id == viewer_id),
    )


def visible_items(db, collection_id, viewer_id=None, public_only=False):
    return db.query(models.CollectionItem).join(
        models.GenerationLog, models.CollectionItem.log_id == models.GenerationLog.id
    ).filter(
        models.CollectionItem.collection_id == collection_id,
        *visible_logs(viewer_id, public_only),
    )


def resolve_item_urls(item, col_is_public, db, viewer_id=None):
    # Only database-owned resources can authorize storage URLs. Never sign or
    # echo client-supplied URL/preview fields, including legacy unbound items.
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == item.log_id,
        *visible_logs(viewer_id, public_only=col_is_public),
    ).first() if item.log_id else None
    if not log:
        return {}
    return {"id": log.id, "result": log.result_url, "url": log.result_url, "is_public": log.is_public}


@router.get("/collections", response_model=schemas.PaginatedCollections)
async def get_collections(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    is_public: Optional[bool] = None,
    show_original_creation: bool = True,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    virtual_collections = []

    if page == 1 and show_original_creation:
        # 1. Calculate Virtual Collection Counts
        # Liked Items
        liked_count = db.query(models.GenerationLog).join(
            models.UserLike, models.GenerationLog.id == models.UserLike.log_id
        ).filter(
            models.UserLike.user_id == current_user.id,
            *visible_logs(current_user.id),
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ).count()

        # Public Creations
        pub_count = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == True,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ).count()

        # Private Creations
        priv_count = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == False,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ).count()


        # Fetch Previews (first 3 items for each)
        def get_log_previews(query):
            logs = query.order_by(models.GenerationLog.created_at.desc()).limit(3).all()
            return [{"id": l.id, "data": {"result": l.result_url}} for l in logs]

        liked_previews = get_log_previews(db.query(models.GenerationLog).join(
            models.UserLike, models.GenerationLog.id == models.UserLike.log_id
        ).filter(
            models.UserLike.user_id == current_user.id,
            *visible_logs(current_user.id),
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ))

        pub_previews = get_log_previews(db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == True,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ))

        priv_previews = get_log_previews(db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == False,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ))

        virtual_collections = [
            {
                "id": "liked",
                "name": "My Likes",
                "user_id": current_user.id,
                "is_public": False,
                "item_count": liked_count,
                "original_creation": True,
                "previews": liked_previews
            },
            {
                "id": "creations_public",
                "name": "My Creations (Public)",
                "user_id": current_user.id,
                "is_public": True,
                "item_count": pub_count,
                "original_creation": True,
                "previews": pub_previews
            },
            {
                "id": "creations_private",
                "name": "My Creations (Private)",
                "user_id": current_user.id,
                "is_public": False,
                "item_count": priv_count,
                "original_creation": True,
                "previews": priv_previews
            }
        ]

    query = db.query(models.Collection).filter(models.Collection.user_id == current_user.id)
    if is_public is not None:
        query = query.filter(models.Collection.is_public == is_public)
    
    total_custom = query.count()
    skip = (page - 1) * page_size
    collections = query.offset(skip).limit(page_size).all()
    
    results = []

    # Count items and build list
    for col in collections:
        count = visible_items(db, col.id, current_user.id if current_user else None, col.is_public).count()
        previews_items = visible_items(
            db, col.id, current_user.id if current_user else None, col.is_public
        ).order_by(models.CollectionItem.created_at.desc()).limit(3).all()
        
        previews = []
        for i in previews_items:
            item_data = resolve_item_urls(i, col.is_public, db, current_user.id if current_user else None)
            previews.append({"id": i.id, "data": item_data})
        
        results.append({
            "id": col.id,
            "name": col.name,
            "user_id": col.user_id,
            "is_public": col.is_public,
            "item_count": count,
            "original_creation": False,
            "previews": previews
        })
        
    return backend_utils.paginate_response(results, total_custom, page, page_size, original_items=virtual_collections)

@router.post("/collections", response_model=schemas.CollectionResponse)
async def create_collection(req: schemas.CollectionCreate, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Create new collection"""
    if req.is_public is None:
        raise HTTPException(status_code=422, detail="is_public must be a boolean")
    is_public = bool(req.is_public)

    # Collection Count Limit Check
    count = db.query(models.Collection).filter(
        models.Collection.user_id == current_user.id,
        models.Collection.is_public == is_public
    ).count()
    
    if is_public:
        if count >= 100:
             raise HTTPException(status_code=400, detail="Public collection limit reached (100 collections)")
    else:
        if not current_user.is_pro_active:
             raise HTTPException(status_code=403, detail="Free users have no private collection quota, please subscribe to Pro")
        if count >= 200:
             raise HTTPException(status_code=400, detail="Private collection limit reached (200 collections)")

    col = models.Collection(
        name=req.name,
        user_id=current_user.id,
        is_public=is_public
    )
    db.add(col)
    db.commit()
    db.refresh(col)

    return {
        "id": col.id,
        "name": col.name,
        "user_id": col.user_id,
        "is_public": col.is_public,
        "item_count": 0,
        "original_creation": False
    }

@router.delete("/collections/{id}")
async def delete_collection(id: str, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Delete collection"""
    col = db.query(models.Collection).filter(models.Collection.id == id, models.Collection.user_id == current_user.id).first()
    if not col:
        raise HTTPException(status_code=404, detail="Collection not found")

    
    # Delete associated items
    db.query(models.CollectionItem).filter(models.CollectionItem.collection_id == id).delete()
    db.delete(col)
    db.commit()
    return {"message": "Collection deleted"}

@router.put("/collections/{id}")
async def update_collection(id: str, req: schemas.CollectionCreate, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Update collection name"""
    col = db.query(models.Collection).filter(models.Collection.id == id, models.Collection.user_id == current_user.id).first()
    if not col:
        raise HTTPException(status_code=404, detail="Collection not found")

    col.name = req.name
        
    db.commit()
    db.refresh(col)
    return {
        "id": col.id,
        "name": col.name,
        "is_public": col.is_public
    }

@router.get("/collections/items", response_model=schemas.PaginatedCollectionItems)
async def get_collection_items(
    collection_id: str, 
    user_id: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    name: Optional[str] = None,
    mode: Optional[str] = None,
    db: Session = Depends(get_db), 
    current_user: models.User = Depends(auth.get_current_user)
):
    """Get all items in the collection"""
    if collection_id in ["liked", "creations_public", "creations_private"]:
        # For private virtual collections, always use authenticated user's ID
        if collection_id in ["liked", "creations_private"]:
            if not current_user:
                raise HTTPException(status_code=403, detail="Permission denied")
            target_id = current_user.id
        else:
            if not user_id or not user_id.strip():
                raise HTTPException(status_code=422, detail="user_id is required for public creations")
            target_id = user_id

        skip = (page - 1) * page_size
        if collection_id == "liked":
            query = db.query(models.GenerationLog).join(
                models.UserLike, models.GenerationLog.id == models.UserLike.log_id
            ).filter(
                models.UserLike.user_id == target_id,
                *visible_logs(current_user.id),
                models.GenerationLog.is_deleted == False,
                models.GenerationLog.status == "success"
            )
        elif collection_id == "creations_public":
            query = db.query(models.GenerationLog).filter(
                models.GenerationLog.user_id == target_id,
                models.GenerationLog.is_public == True,
                models.GenerationLog.is_deleted == False,
                models.GenerationLog.status == "success"
            )
        else:
            query = db.query(models.GenerationLog).filter(
                models.GenerationLog.user_id == target_id,
                models.GenerationLog.is_public == False,
                models.GenerationLog.is_deleted == False,
                models.GenerationLog.status == "success"
            )
 
        if name:
            safe_name = name.replace("%", "\\%").replace("_", "\\_")
            query = query.filter(models.GenerationLog.name.ilike(f"%{safe_name}%"))
        if mode:
            query = query.filter(models.GenerationLog.mode == mode)


        total = query.count()
        logs = query.order_by(models.GenerationLog.created_at.desc()).offset(skip).limit(page_size).all()

        processed_items = []
        for log in logs:
            item_data = {}
            item_data["result"] = log.result_url
            item_data["is_public"] = log.is_public

            processed_items.append({
                "id": str(log.id),
                "collection_id": collection_id,
                "name": log.name or (log.prompt[:100] if log.prompt else "Untitled"),
                "type": log.mode or "unknown",
                "log_id": log.id,
                "data": item_data
            })

        return backend_utils.paginate_response(processed_items, total, page, page_size)
    col: Optional[models.Collection] = db.query(models.Collection).filter(models.Collection.id == collection_id).first()
    if not col:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    if not col.is_public:
        if not current_user or col.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Permission denied")
            
    skip = (page - 1) * page_size
    query = visible_items(db, collection_id, current_user.id, col.is_public)
 
    if name:
        safe_name = name.replace("%", "\\%").replace("_", "\\_")
        query = query.filter(models.GenerationLog.name.ilike(f"%{safe_name}%"))
    if mode:
        query = query.filter(models.GenerationLog.mode == mode)
    total = query.count()
    items = query.order_by(models.CollectionItem.created_at.desc()).offset(skip).limit(page_size).all()


    processed_items = []
    for item in items:
        item_data = resolve_item_urls(item, col.is_public, db, current_user.id)
        item_name = "Untitled"
        item_type = item.type # Fallback
        if item.log_id:
            log = db.query(models.GenerationLog).filter(models.GenerationLog.id == item.log_id).first()
            if log:
                item_name = log.name or (log.prompt[:100] if log.prompt else "Untitled")
                item_type = log.mode or item.type

        processed_item = {
            "id": item.id,
            "collection_id": item.collection_id,
            "name": item_name,
            "type": item_type,
            "log_id": item.log_id,
            "data": item_data
        }
                
        processed_items.append(processed_item)

    return backend_utils.paginate_response(processed_items, total, page, page_size)

@router.post("/collections/items", response_model=schemas.CollectionItemResponse)
async def add_item_to_collection(item: schemas.CollectionItemCreate, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Add item to collection"""
    col = db.query(models.Collection).filter(models.Collection.id == item.collection_id, models.Collection.user_id == current_user.id).first()
    if not col:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    # File Count Limit Check & Pro Validation
    if not col.is_public:
        if not current_user.is_pro_active:
             raise HTTPException(status_code=403, detail="Free users have no private file quota")
        # Check Total Private Files Limit
        total_private_files = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == False,
            models.GenerationLog.is_deleted == False
        ).count()

        if total_private_files >= 2000:
             raise HTTPException(status_code=400, detail="Total private assets limit reached (2000 items)")

    item_count = db.query(models.CollectionItem).filter(models.CollectionItem.collection_id == item.collection_id).count()
    if item_count >= 200:
        raise HTTPException(status_code=400, detail="Collection item limit reached (200 items)")

    if not item.log_id:
        raise HTTPException(status_code=400, detail="A valid skin log_id is required")
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == item.log_id,
        *visible_logs(current_user.id),
    ).first()
    if not log:
        raise HTTPException(status_code=403, detail="Skin not found or permission denied")
    if col.is_public and not log.is_public:
        raise HTTPException(status_code=400, detail="Private images cannot be added to public collections")
    if log.user_id == current_user.id and not log.name:
        log.name = item.name

    new_item = models.CollectionItem(
        collection_id=item.collection_id,
        type=item.type,
        log_id=item.log_id,
        data={"id": log.id}
    )
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return {
        "id": new_item.id,
        "collection_id": new_item.collection_id,
        "name": item.name[:100] if item.name else "Untitled",
        "type": new_item.type,
        "log_id": new_item.log_id,
        "data": resolve_item_urls(new_item, col.is_public, db, current_user.id)
    }

@router.delete("/collections/items/{id}")
async def remove_item_from_collection(id: str, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Remove item from collection"""
    item = db.query(models.CollectionItem).filter(models.CollectionItem.id == id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
        
    col = db.query(models.Collection).filter(models.Collection.id == item.collection_id, models.Collection.user_id == current_user.id).first()
    if not col:
        raise HTTPException(status_code=403, detail="Permission denied")
        
    db.delete(item)
    db.commit()
    return {"message": "Item removed"}

@router.post("/collections/items/{id}/move")
async def move_item(
    id: str, 
    req: schemas.ItemMoveRequest, 
    db: Session = Depends(get_db), 
    current_user: models.User = Depends(auth.get_current_user)
):
    """Move item to another collection"""
    item = db.query(models.CollectionItem).filter(models.CollectionItem.id == id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
        
    # Verify current collection ownership
    current_col = db.query(models.Collection).filter(models.Collection.id == item.collection_id, models.Collection.user_id == current_user.id).first()
    if not current_col:
        raise HTTPException(status_code=403, detail="Permission denied")
        
    # Verify target collection ownership
    target_col = db.query(models.Collection).filter(models.Collection.id == req.target_collection_id, models.Collection.user_id == current_user.id).first()
    if not target_col:
        raise HTTPException(status_code=404, detail="Target collection not found")
        
    # Collection visibility does not change the linked skin's visibility.
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == item.log_id,
        *visible_logs(current_user.id),
    ).first() if item.log_id else None
    if not log:
        raise HTTPException(status_code=403, detail="Skin not found or permission denied")
    if not log.is_public and target_col.is_public:
        raise HTTPException(status_code=400, detail="Private images can only be moved to private collections")
            
    item.collection_id = req.target_collection_id
    db.commit()
    return {"message": "Item moved successfully"}

@router.post("/collections/{id}/upload", response_model=schemas.CollectionItemResponse)
async def upload_item_to_collection(
    id: str,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    mode: str = Form("human_upload"), # 'human_edit', 'human_upload'.
    parent: Optional[str] = Form(None), # parent log_id
    license_consent: bool = Form(False),
    requested_license: Optional[str] = Form(None),
    source_rights: Optional[Literal["original", "external"]] = Form(None),
    public_license_consent: Optional[bool] = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    if mode != "human_upload" and mode != "human_edit":
        raise HTTPException(status_code=400, detail="Invalid mode")
    """Upload image to collection and create generation log"""
    if not id in ["creations_public", "creations_private"]:
        raise HTTPException(status_code=400, detail="Custom collections do not support manual uploads")
    is_public = (id == "creations_public")
    if not parent and not license_consent:
        raise HTTPException(status_code=400, detail="You must confirm your right to upload and, for public sharing, grant CC BY-NC 4.0")
    # Older clients used one combined upload/public-sharing confirmation.
    # An explicit public-sharing decision from newer clients takes precedence.
    has_public_consent = license_consent if public_license_consent is None else public_license_consent
    if is_public and not has_public_consent:
        raise HTTPException(status_code=400, detail="Public sharing requires consent to CC BY-NC 4.0")

    if not is_public:
        if not current_user.is_pro_active:
             raise HTTPException(status_code=403, detail="Free users have no private quota, please subscribe to Pro")
        # Check total private
        total_private_files = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == False,
            models.GenerationLog.is_deleted == False
        ).count()

        if total_private_files >= 2000:
             raise HTTPException(status_code=400, detail="Total private assets limit reached (2000 items)")
        
    parent_log = None
    if parent:
        parent_log = db.query(models.GenerationLog).filter(
            models.GenerationLog.id == parent,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.withdrawal.is_(None),
            models.GenerationLog.status == "success",
        ).first()
        if not parent_log:
            raise HTTPException(status_code=404, detail="Parent skin not found")
        if not parent_log.is_public and parent_log.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Permission denied")
    if parent and id == "creations_public":
        if not parent_log.is_public:
            raise HTTPException(status_code=400, detail="Private models cannot be saved as public")
            
    file_content = await file.read()
    if len(file_content) > 512 * 1024:
        raise HTTPException(status_code=400, detail="File too large (Max 512KB)")

    content_type, _ = await asyncio.to_thread(validate_image, file_content, skin=True)

    # Resolve the same policy as the preview before creating storage objects.
    try:
        license_code = licenses.saved_license(
            current_user,
            parent_log=parent_log,
            requested_license=requested_license,
            is_upload=(mode == "human_upload"),
            source_rights=source_rights,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    s3id = uuid.uuid4().hex
    filename = f"collections/{s3id}.png"
    
    bucket = settings.AWS_BUCKET_NAME if is_public else settings.AWS_PRIVATE_BUCKET_NAME
    
    upload_args = {
        "Bucket": bucket,
        "Key": filename,
        "Body": file_content,
        "ContentType": content_type
    }
    
    if is_public:
        upload_args["ACL"] = 'public-read'
        
    from s3_utils import s3_client
    s3_client.put_object(**upload_args)
    
    # Create GenerationLog
    log = models.GenerationLog(
        prompt='',
        name=(name or (file.filename if file.filename else f"Upload {s3id[:8]}"))[:100],
        mode=mode,
        source=None,
        result=filename,
        user_id=current_user.id,
        is_public=is_public,
        parent=parent,
        status="success",
        license=license_code,
        public_license=licenses.public_license_for(license_code, is_public, consent=has_public_consent),
        license_version=licenses.LICENSE_VERSION,
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    
    from s3_utils import get_cdn_url, generate_presigned_url_get
    if is_public:
        result_url = get_cdn_url(filename, bucket=bucket)
    else:
        result_url = generate_presigned_url_get(filename, bucket=bucket)
        
    return {
        "id": log.id,
        "collection_id": id,
        "name": log.name,
        "type": "image",
        "log_id": log.id,
        "data": {"result": result_url, "is_public": log.is_public}
    }


@router.get("/logs/{log_id}/collections", response_model=List[str])
async def get_log_collections(log_id: str, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Get list of collection IDs that the log belongs to"""
    items = db.query(models.CollectionItem).join(
        models.Collection, models.CollectionItem.collection_id == models.Collection.id
    ).filter(
        models.CollectionItem.log_id == log_id,
        models.Collection.user_id == current_user.id
    ).all()
    return [item.collection_id for item in items]

@router.post("/logs/{log_id}/collections")
async def update_log_collections(log_id: str, collection_ids: List[str], db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Update collections the log belongs to"""
    raw_log = db.query(models.GenerationLog).filter(models.GenerationLog.id == log_id).first()
    if not raw_log:
        raise HTTPException(status_code=404, detail="Log not found")

    # Permission check: must be owner or public
    if raw_log.user_id != current_user.id and not raw_log.is_public:
        raise HTTPException(status_code=403, detail="Permission denied")

    # Enforce visible_logs invariants (non-deleted, non-withdrawn, completed).
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == log_id,
        *visible_logs(current_user.id),
    ).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")

    # Get current collection ownership
    current_items = db.query(models.CollectionItem).join(
        models.Collection, models.CollectionItem.collection_id == models.Collection.id
    ).filter(
        models.CollectionItem.log_id == log_id,
        models.Collection.user_id == current_user.id
    ).all()
    
    current_col_ids = {item.collection_id for item in current_items}
    target_col_ids = set(collection_ids)
    
    # Items to add — validate strictly against collections owned by current_user
    to_add = target_col_ids - current_col_ids
    owned_targets = (
        db.query(models.Collection)
        .filter(
            models.Collection.id.in_(to_add),
            models.Collection.user_id == current_user.id,
        )
        .all()
        if to_add
        else []
    )
    owned_by_id = {col.id: col for col in owned_targets}

    validated_targets = []
    for col_id in to_add:
        col = owned_by_id.get(col_id)
        if not col:
            continue
        if not col.is_public and not current_user.is_pro_active:
            raise HTTPException(status_code=403, detail="Free users have no private file quota")
        if col.is_public and not log.is_public:
            raise HTTPException(status_code=400, detail="Private images cannot be added to public collections")
        existing_count = (
            db.query(models.CollectionItem)
            .filter(models.CollectionItem.collection_id == col.id)
            .count()
        )
        if existing_count >= 200:
            raise HTTPException(status_code=400, detail=f"Collection '{col.name}' item limit reached (200 items)")
        validated_targets.append(col)

    # Items to remove
    to_remove = [item for item in current_items if item.collection_id not in target_col_ids]
    for item in to_remove:
        db.delete(item)

    for col in validated_targets:
        new_item = models.CollectionItem(
            collection_id=col.id,
            type="image",
            log_id=log_id,
            data={"id": log_id}
        )
        db.add(new_item)
        
    db.commit()
    return {"message": "Collections updated"}

@router.get("/logs/{log_id}/public_collections", response_model=schemas.PaginatedCollections)
async def get_log_public_collections(
    log_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(auth.get_current_user_optional)
):
    """Get all public collections containing the specified log"""
    if not db.query(models.GenerationLog).filter(
        models.GenerationLog.id == log_id, *visible_logs(public_only=True)
    ).first():
        raise HTTPException(status_code=404, detail="Skin not found")
    skip = (page - 1) * page_size
    query = db.query(models.Collection).join(
        models.CollectionItem, models.Collection.id == models.CollectionItem.collection_id
    ).filter(
        models.CollectionItem.log_id == log_id,
        models.Collection.is_public == True
    )
    total = query.count()
    collections = query.order_by(models.Collection.created_at.desc()).offset(skip).limit(page_size).all()
    
    results = []
    for col in collections:
        count = visible_items(db, col.id, current_user.id if current_user else None, col.is_public).count()
        user = db.query(models.User).filter(models.User.id == col.user_id).first()
        previews_items = visible_items(
            db, col.id, current_user.id if current_user else None, col.is_public
        ).order_by(models.CollectionItem.created_at.desc()).limit(3).all()
        
        previews = []
        for i in previews_items:
            item_data = resolve_item_urls(i, col.is_public, db, current_user.id if current_user else None)
            previews.append({"id": i.id, "data": item_data})
        
        results.append({
            "id": col.id,
            "name": col.name,
            "user_id": col.user_id,
            "is_public": col.is_public,
            "item_count": count,
            "username": (user.public_username if user else None) or "Unknown",
            "original_creation": False,
            "previews": previews
        })
        
    return backend_utils.paginate_response(results, total, page, page_size, original_items=[])

@router.get("/users/{user_id}/collections", response_model=schemas.PaginatedCollections)
async def get_user_public_collections(
    user_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(auth.get_current_user_optional)
):
    """Get user's public collections"""

    pub_count = db.query(models.GenerationLog).filter(
        models.GenerationLog.user_id == user_id,
        models.GenerationLog.is_public == True,
        models.GenerationLog.is_deleted == False,
        models.GenerationLog.status == "success"
    ).count()


    # Fetch Previews for Virtual
    pub_previews = []
    if page == 1:
        logs = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == user_id,
            models.GenerationLog.is_public == True,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.status == "success"
        ).order_by(models.GenerationLog.created_at.desc()).limit(3).all()
        pub_previews = [{"id": l.id, "data": {"result": l.result_url}} for l in logs]

    virtual_collections = [
        {
            "id": "creations_public",
            "name": "My Creations (Public)",
            "user_id": user_id,
            "is_public": True,
            "item_count": pub_count,
            "original_creation": True,
            "previews": pub_previews
        }
    ]
 
    skip = (page - 1) * page_size
    query = db.query(models.Collection).filter(
        models.Collection.user_id == user_id,
        models.Collection.is_public == True
    )
    total_custom = query.count()
    collections = query.order_by(models.Collection.created_at.desc()).offset(skip).limit(page_size).all()
    
    results = []
        
    for col in collections:
        count = visible_items(db, col.id, current_user.id if current_user else None, col.is_public).count()
        previews_items = visible_items(
            db, col.id, current_user.id if current_user else None, col.is_public
        ).order_by(models.CollectionItem.created_at.desc()).limit(3).all()
        
        previews = []
        for i in previews_items:
            item_data = resolve_item_urls(i, col.is_public, db, current_user.id if current_user else None)
            previews.append({"id": i.id, "data": item_data})
        
        results.append({
            "id": col.id,
            "name": col.name,
            "user_id": col.user_id,
            "is_public": col.is_public,
            "item_count": count,
            "original_creation": False,
            "previews": previews
        })
        
    return backend_utils.paginate_response(results, total_custom, page, page_size, original_items=virtual_collections if page == 1 else [])
