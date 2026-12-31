import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from database import get_db
from media_validation import public_media_key
from s3_utils import get_s3_url
from config import allowed_web_origins, settings
import models
import schemas
import auth
from datetime import datetime, date, timezone
from account_growth import AccountActivity, observe_activity
from signup_stats import record_signup
import backend_utils
from backend_utils import is_text_to_skin_enabled, is_image_to_skin_enabled, is_image_edit_to_skin_enabled, is_payment_enabled
from rate_limit import limiter, get_authenticated_or_remote_address

router = APIRouter(tags=["auth"])


def _validate_session_request_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    if origin not in set(allowed_web_origins()):
        raise HTTPException(status_code=403, detail={"code": "SESSION_ORIGIN_REJECTED"})


def _cookie_path_for_request(request: Request) -> str:
    if request.url.path.startswith("/skin"):
        return "/skin/api/auth"
    return "/api/auth"


@router.get("/api/auth/config")
def login_configuration(response: Response):
    """Public browser configuration shared by the main site and Space."""
    response.headers["Cache-Control"] = "no-store"
    return {"google_client_id": settings.GOOGLE_CLIENT_ID}


def _my_profile(user: models.User, response: Response, db: Session | None = None):
    response.headers["Cache-Control"] = "private, no-store"
    next_monthly_at, next_monthly_days = (
        backend_utils.get_next_monthly_login_info(db, user) if db else (None, 0)
    )
    return {
        "id": user.id,
        "email": user.email,
        "username": user.username,
        "picture": user.picture,
        "google_id": user.google_id,
        "google_name": user.google_name,
        "confirmed_google_picture": user.confirmed_google_picture,
        "avatar_source": user.avatar_source,
        "profile_setup_completed": user.profile_setup_completed,
        "is_pro": user.is_pro,
        "is_admin": user.is_admin,
        "pro_expires_at": user.pro_expires_at,
        "pro_credit_next_grant_at": user.pro_credit_next_grant_at,
        "pro_credit_grants_remaining": int(user.pro_credit_grants_remaining or 0),
        "terms_agreed": user.terms_agreed,
        "text_to_skin_enabled": is_text_to_skin_enabled(),
        "image_to_skin_enabled": is_image_to_skin_enabled(),
        "image_edit_to_skin_enabled": is_image_edit_to_skin_enabled(),
        "payment_enabled": is_payment_enabled(),
        "pro_level": user.pro_level,
        "credits": user.credits,
        "next_monthly_login_at": next_monthly_at,
        "next_monthly_login_days": next_monthly_days,
        "skin_url": user.skin_url,
        "skin_type": user.skin_type or "strong"
    }


@router.post("/api/auth/google", response_model=schemas.TokenResponse)
@limiter.limit("10/minute; 100/hour", override_defaults=False)
def google_login(
    req: schemas.GoogleAuthRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    _validate_session_request_origin(request)
    # Verify Google token...
    id_info = auth.verify_google_token(req.token)
    email = id_info.get("email")
    google_id = id_info.get("sub")
    name = (id_info.get("name") or "").strip()[:100] or None
    picture = id_info.get("picture")
    email_verified = id_info.get("email_verified")
    
    if not email:
        raise HTTPException(status_code=400, detail="Google token does not contain email")

    if email_verified is not True and str(email_verified).lower() != "true":
        raise HTTPException(status_code=400, detail="Google email is not verified")

    email = email.strip().lower()
    if not google_id:
        raise HTTPException(status_code=400, detail="Google token does not contain subject")
        
    user = db.query(models.User).filter(func.lower(models.User.email) == email).with_for_update().first()
    if not user:
        user = models.User(
            email=email, google_name=name, picture=picture, google_id=google_id,
            priority_points=0, terms_agreed=False, profile_setup_completed=False,
        )
        db.add(user)
        db.flush()  # Resolve uniqueness and the actual creation time before counting.
        record_signup(db, user, request)
        db.commit()
        db.refresh(user)
    else:
        from account_deletion import ensure_user_writable
        ensure_user_writable(user)
        if user.google_id and user.google_id != google_id:
            raise HTTPException(status_code=403, detail="Google account does not match this user")
        user.google_id = google_id
        user.google_name = name or user.google_name
        user.picture = picture or user.picture
        db.commit()
        db.refresh(user)
        
    session, raw_session_token = auth.create_auth_session(db, user.id)
    auth.set_auth_session_cookie(
        response,
        raw_session_token,
        session.expires_at,
        path=_cookie_path_for_request(request),
    )
    access_token = auth.create_access_token(data={"sub": user.id}, session_id=session.id)
    backend_utils.award_daily_login_credits(db, user)
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in_seconds": auth.ACCESS_TOKEN_EXPIRE_SECONDS,
        "user": _my_profile(user, response, db),
    }


@router.post("/api/auth/refresh", response_model=schemas.AccessTokenResponse)
@limiter.limit(
    "30/minute; 300/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def refresh_login_session(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    _validate_session_request_origin(request)
    raw_session_token = request.cookies.get(settings.AUTH_SESSION_COOKIE_NAME)
    try:
        session = auth.refresh_auth_session(db, raw_session_token)
    except HTTPException as error:
        failed = JSONResponse(status_code=error.status_code, content={"detail": error.detail})
        # A cookie scoped to the other route alias is absent from this request.
        # Never erase it before the browser can try that alias.
        if raw_session_token:
            auth.clear_auth_session_cookie(failed, path=_cookie_path_for_request(request))
        return failed

    user = db.query(models.User).filter(models.User.id == session.user_id).first()
    if user is None or user.is_deletion_frozen:
        from account_deletion import USER_FROZEN_DETAIL
        from datetime import datetime, timezone
        session.revoked_at = datetime.now(timezone.utc)
        db.commit()
        failed = JSONResponse(
            status_code=403 if (user and user.is_deletion_frozen) else 401,
            content={"detail": USER_FROZEN_DETAIL if (user and user.is_deletion_frozen) else {"code": "SESSION_INVALID"}},
        )
        if raw_session_token:
            auth.clear_auth_session_cookie(failed, path=_cookie_path_for_request(request))
        return failed

    auth.set_auth_session_cookie(
        response,
        raw_session_token or "",
        session.expires_at,
        path=_cookie_path_for_request(request),
    )
    return {
        "access_token": auth.create_access_token(
            data={"sub": session.user_id},
            session_id=session.id,
        ),
        "token_type": "bearer",
        "expires_in_seconds": auth.ACCESS_TOKEN_EXPIRE_SECONDS,
    }


@router.post("/api/auth/logout")
@limiter.limit(
    "30/minute; 300/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
def logout_session(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    _validate_session_request_origin(request)
    auth.revoke_auth_session(
        db,
        request.cookies.get(settings.AUTH_SESSION_COOKIE_NAME),
    )
    auth.clear_auth_session_cookie(response)
    response.headers["Clear-Site-Data"] = '"cookies", "storage", "cache"'
    return {"status": "ok"}

@router.get("/api/users/{user_id}/profile", response_model=schemas.PublicUserProfile)
def get_public_profile(
    user_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Basic collection-owner identity, available only to signed-in visitors."""
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return schemas.PublicUserProfile(
        id=user.id, username=user.public_username, picture=user.public_picture, skin_url=user.skin_url,
    )


@router.get("/api/users/me", response_model=schemas.UserResponse)
def get_my_profile(
    response: Response,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    return _my_profile(current_user, response, db)


@router.post("/api/users/me/activity", status_code=204)
@limiter.limit("15/minute; 100/hour", key_func=get_authenticated_or_remote_address)
def account_activity(
    activity: AccountActivity,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.authenticated_account),
):
    _validate_session_request_origin(request)
    if request.headers.get("dnt") != "1" and request.headers.get("sec-gpc") != "1":
        observe_activity(db, current_user, activity, datetime.now(timezone.utc))
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@router.post("/api/users/agree_terms", response_model=schemas.UserResponse)
def agree_terms(response: Response, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    current_user.terms_agreed = True
    db.commit()
    return _my_profile(current_user, response, db)


@router.post("/api/users/me/profile", response_model=schemas.UserResponse)
def update_profile(
    req: schemas.UpdateProfileRequest,
    response: Response,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    db.refresh(current_user, with_for_update=True)
    picture = None
    if req.avatar_source == "google":
        if req.google_picture is not None and req.google_picture != current_user.picture:
            raise HTTPException(status_code=409, detail={"code": "GOOGLE_AVATAR_CHANGED"})
        picture = req.google_picture or current_user.confirmed_google_picture
        if not picture:
            code = "GOOGLE_AVATAR_CONFIRMATION_REQUIRED" if current_user.picture else "GOOGLE_AVATAR_UNAVAILABLE"
            raise HTTPException(status_code=400, detail={"code": code})
    current_user.username = req.username
    current_user.avatar_source = req.avatar_source
    current_user.confirmed_google_picture = picture
    current_user.profile_setup_completed = True
    db.commit()
    return _my_profile(current_user, response, db)


@router.post("/api/users/me/username", response_model=schemas.UserResponse)
def update_username(
    req: schemas.UpdateUsernameRequest,
    response: Response,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    current_user.username = req.username
    db.commit()
    return _my_profile(current_user, response, db)

@router.post("/api/users/me/minecraft_skin", response_model=schemas.UserResponse)
def update_minecraft_skin(
    req: schemas.UpdateMinecraftSkinRequest,
    response: Response,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    if req.skin_url:
        path = public_media_key(req.skin_url, allow_key=True)
        if not path:
            raise HTTPException(404, "Skin not found")
        canonical = get_s3_url(path, is_public=True)
        candidates = {path, canonical, req.skin_url}

        # Resolve EntropyDrop skins so ownership and visibility are enforced
        # server-side even if a client bypasses the MCModal UI.
        log = db.query(models.GenerationLog).filter(
            (
                models.GenerationLog.result.in_(candidates) |
                models.GenerationLog.edited_result.in_(candidates) |
                models.GenerationLog.image_to_skin_edited_result.in_(candidates)
            ),
            models.GenerationLog.is_deleted.is_(False),
            models.GenerationLog.withdrawal.is_(None),
        ).with_for_update().first()

        if not log:
            raise HTTPException(
                status_code=404,
                detail="Skin not found"
            )

        if log.user_id != current_user.id:
            raise HTTPException(
                status_code=403,
                detail="Only the skin creator can set this skin as their character"
            )

        if not log.is_public:
            raise HTTPException(
                status_code=400,
                detail="Cannot set a private skin as character"
            )

    current_user.skin_url = canonical if req.skin_url else None
    if req.skin_type is not None:
        current_user.skin_type = "slim" if req.skin_type.lower() in ["slim", "alex"] else "strong"
    db.commit()
    return _my_profile(current_user, response, db)

@router.get("/api/users/me/credits/history")
def get_my_credit_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    direction: Literal["all", "income", "expense"] = "all",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    skip = (page - 1) * page_size
    query = db.query(models.CreditLog).filter(
        models.CreditLog.user_id == current_user.id
    )
    if direction == "income":
        query = query.filter(models.CreditLog.amount > 0)
    elif direction == "expense":
        query = query.filter(models.CreditLog.amount < 0)
    total = query.count()
    logs = query.order_by(models.CreditLog.created_at.desc(), models.CreditLog.id.desc()).offset(skip).limit(page_size).all()

    # Reuse the campaign URL saved on the recipient's notification for each gift.
    gift_log_ids = [log.id for log in logs if log.action == "system_gift"]
    gift_action_urls = {}
    if gift_log_ids:
        notifications = db.query(models.ForumNotification.post_id, models.ForumNotification.action_url).filter(
            models.ForumNotification.user_id == current_user.id,
            models.ForumNotification.type == "system_gift",
            models.ForumNotification.post_id.in_(gift_log_ids),
            models.ForumNotification.action_url.isnot(None),
        ).all()
        gift_action_urls = {notification.post_id: notification.action_url for notification in notifications}
    
    results = []
    for log in logs:
        results.append({
            "id": log.id,
            "amount": log.amount,
            "action": log.action,
            "source": log.source,
            "actionUrl": gift_action_urls.get(log.id),
            "timestamp": log.created_at.replace(tzinfo=None).isoformat() + "Z"
        })
        
    return backend_utils.paginate_response(results, total, page, page_size)
