from decimal import Decimal
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, field_validator
from typing import Annotated, Optional, List, Literal
from datetime import datetime

class GoogleAuthRequest(BaseModel):
    token: str

class UpdateUsernameRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=100)

class UpdateProfileRequest(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    avatar_source: Literal["default", "google"]
    google_picture: Optional[str] = Field(None, min_length=1, max_length=500)
    model_config = ConfigDict(extra="forbid")

class UpdateMinecraftSkinRequest(BaseModel):
    skin_url: Optional[str] = Field(None, min_length=1, max_length=500)
    skin_type: Optional[str] = Field("strong", max_length=20)
    model_config = ConfigDict(extra="forbid")

class PublicUserProfile(BaseModel):
    id: str
    username: Optional[str] = None
    picture: Optional[str] = None
    skin_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class UserResponse(BaseModel):
    id: str
    email: str
    username: Optional[str] = None
    picture: Optional[str] = None
    google_id: Optional[str] = None
    google_name: Optional[str] = None
    confirmed_google_picture: Optional[str] = None
    avatar_source: Literal["default", "google"] = "default"
    profile_setup_completed: bool = True
    skin_url: Optional[str] = None
    skin_type: Optional[str] = "strong"
    
    # Priority fields
    terms_agreed: Optional[bool] = False
    is_pro: bool = False
    is_admin: bool = False
    pro_expires_at: Optional[datetime] = None
    pro_level: str = "free"
    pro_credit_next_grant_at: Optional[datetime] = None
    pro_credit_grants_remaining: int = 0
    credits: int = 0
    next_monthly_login_at: Optional[datetime] = None
    next_monthly_login_days: int = 0
    
    # Quota fields
    text_to_skin_enabled: Optional[bool] = True
    image_to_skin_enabled: Optional[bool] = True
    image_edit_to_skin_enabled: Optional[bool] = True
    payment_enabled: Optional[bool] = False
    
    model_config = ConfigDict(from_attributes=True)

class TokenResponse(BaseModel):
    access_token: str
    token_type: str
    expires_in_seconds: int
    user: UserResponse


class AccessTokenResponse(BaseModel):
    access_token: str
    token_type: str
    expires_in_seconds: int

class CollectionCreate(BaseModel):
    name: str = Field(..., max_length=100)
    is_public: bool = True

class CollectionResponse(BaseModel):
    id: str
    name: str
    user_id: str
    is_public: bool
    item_count: Optional[int] = 0
    username: Optional[str] = None
    original_creation: Optional[bool] = False
    previews: Optional[List[dict]] = []

    model_config = ConfigDict(from_attributes=True)


class CollectionItemCreate(BaseModel):
    collection_id: str
    name: str = Field(..., max_length=100)
    type: str
    log_id: Optional[str] = None
    data: dict

class ItemMoveRequest(BaseModel):
    target_collection_id: str

class CollectionItemResponse(BaseModel):
    id: str
    collection_id: str
    name: str
    type: str
    log_id: Optional[str] = None
    data: dict

    model_config = ConfigDict(from_attributes=True)

class PaginatedCollectionItems(BaseModel):
    items: list[CollectionItemResponse]
    total: int
    page: int
    page_size: int
    total_pages: int

class PaginatedCollections(BaseModel):
    items: list[CollectionResponse]
    original_items: list[CollectionResponse] = []
    total: int
    page: int
    page_size: int
    total_pages: int

class LogNameUpdateRequest(BaseModel):
    name: str = Field(..., max_length=100)

class ShippingAddressBase(BaseModel):
    # Empty is retained only for reading historical addresses and order snapshots.
    recipient_name: str = Field("", max_length=300)
    country: str = Field(..., max_length=100)
    phone: str = Field(..., max_length=50)
    zip_code: str = Field(..., max_length=20)
    state: str = Field(..., max_length=100)
    city: str = Field(..., max_length=100)
    detail_address: str = Field(..., max_length=1000)
    is_default: Optional[bool] = False

class ShippingAddressCreate(ShippingAddressBase):
    is_default: bool = False

class ShippingAddressUpdate(BaseModel):
    recipient_name: Optional[str] = Field(None, max_length=300)
    country: Optional[str] = Field(None, max_length=100)
    phone: Optional[str] = Field(None, max_length=50)
    zip_code: Optional[str] = Field(None, max_length=20)
    state: Optional[str] = Field(None, max_length=100)
    city: Optional[str] = Field(None, max_length=100)
    detail_address: Optional[str] = Field(None, max_length=1000)
    is_default: Optional[bool] = None

    @field_validator("is_default")
    @classmethod
    def reject_null_is_default(cls, value: Optional[bool]) -> bool:
        if value is None:
            raise ValueError("is_default cannot be null")
        return value

class ShippingAddressResponse(ShippingAddressBase):
    id: str
    user_id: str

    model_config = ConfigDict(from_attributes=True)

from datetime import datetime

class OrderBase(BaseModel):
    checkout_mode: Literal["cart", "buy_now"] = "cart"
    shipping_source: Literal["address_book"] = "address_book"
    address_id: Optional[str] = None
    order_type: str = Field("print", max_length=20) # 'print', 'subscription'
    model_config = ConfigDict(protected_namespaces=())

class OrderCreate(OrderBase):
    order_type: Literal["print"] = "print"
    payment_method: Literal["usd", "credits"] = "usd"
    expected_shipping_fee: Optional[Decimal] = Field(None, ge=0, le=Decimal("999999.99"), max_digits=8, decimal_places=2, allow_inf_nan=False)
    global_discount_version: Optional[int] = Field(None, ge=0, strict=True)
    sticker_language: Literal["en", "zh-hans"] = "en"
    quantity: int = Field(1, ge=1, le=10, strict=True)
    log_id: Optional[str] = None # Used for direct link/Pro ordering
    model_type: Optional[str] = Field("PLA+sticker", max_length=100) # Default for direct links

class KitMaterial(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    quantity: int = Field(ge=1, le=1000, strict=True)
    description: Optional[str] = Field(None, max_length=1000)

class KitSpecifications(BaseModel):
    product_name: str = Field(min_length=1, max_length=200)
    dimensions: str = Field(min_length=1, max_length=200)
    materials: List[KitMaterial] = Field(min_length=1, max_length=100)
    assembly_note: str = Field(min_length=1, max_length=2000)

class ModelStockResponse(BaseModel):
    discounted_price: float
    global_discount_bps: int = 0
    global_discount_version: int = 0
    model_type: str
    available: bool
    stock: int
    price: float
    credits_price: Optional[int] = None
    shipping_fee: float
    kit_specifications: Optional[KitSpecifications] = None

class StickerLabels(BaseModel):
    publisher: str
    user_id: str
    source: str

class OrderStickerSnapshot(BaseModel):
    schema_version: Literal[1] = 1
    origin: Literal["order", "legacy_backfill"]
    brand: str
    model_name: str
    skin_id: str
    skin_name: str
    publisher_id: str
    publisher_name: str
    source_url: str
    source_is_public: Optional[bool] = None
    labels: StickerLabels
    missing_fields: List[str] = []

class OrderItemResponse(BaseModel):
    sticker_snapshot: Optional[OrderStickerSnapshot] = None
    kit_specifications_snapshot: Optional[KitSpecifications] = None
    kit_specifications_current: Optional[KitSpecifications] = None
    refer_log_id: Optional[str] = None
    id: str
    order_id: str
    skin_url: Optional[str] = None
    model_type: str
    price: float
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, protected_namespaces=())

class OrderResponse(OrderBase):
    payment_method: str = "usd"
    credits_charged: int = 0
    credits_refunded: bool = False
    global_discount_bps: int = 0
    global_discount_amount: float = 0
    discount_amount: float = 0
    id: str
    user_id: str
    status: str
    price: float
    shipping_fee: float
    total_price: float
    created_at: datetime
    paid_at: Optional[datetime] = None
    items: List[OrderItemResponse] = []
    address: Optional[ShippingAddressResponse] = None
    stripe_checkout_session_id: Optional[str] = None
    stripe_payment_intent_id: Optional[str] = None
    goods_status: Optional[str] = None
    figure_review_status: Optional[str] = None
    figure_review_reason: Optional[str] = None
    figure_reviewed_at: Optional[datetime] = None
    refund_status: Optional[str] = None
    shipping_carrier: Optional[str] = None
    tracking_number: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

class PayRequest(BaseModel):
    session_id: Optional[str] = None

class OrderCheckoutRequest(BaseModel):
    return_url: HttpUrl

class SubscriptionCreateRequest(BaseModel):
    tier: Literal["pro_plus", "pro_max"]
    duration_days: Literal[31, 93, 372] = 31
    action: Literal["purchase", "upgrade"] = "purchase"
    return_url: Optional[str] = None
    expected_amount_cents: Optional[int] = Field(default=None, ge=1)
    expected_credits: Optional[int] = Field(default=None, ge=0)

class CreditPurchaseOrder(BaseModel):
    id: str
    order_type: Literal["credits"] = "credits"
    status: str
    credits: int
    created_at: datetime
    paid_at: Optional[datetime] = None
    total_price: Optional[float] = None
    stripe_checkout_session_id: str
    stripe_payment_intent_id: Optional[str] = None

class DigitalPaymentStatus(BaseModel):
    order_id: str
    status: Literal["paid", "refund_pending", "partially_refunded", "refunded"]
    dispute: Optional[Literal["open", "lost"]] = None
    total_cents: int
    refunded_cents: int
    pending_cents: int
    checked_at: datetime
    stripe_payment_intent_id: str


class PaginatedOrders(BaseModel):
    items: List[OrderResponse | CreditPurchaseOrder]
    total: int
    page: int
    page_size: int
    total_pages: int


class FeedbackCreate(BaseModel):
    is_good: bool


# Figure Forum schemas
class ForumPostCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=10000)
    category: Literal["discussions", "showcase"] = "discussions"
    body_type: Optional[str] = Field(None, max_length=50)
    multi_color_type: Optional[str] = Field(None, max_length=50)
    image: Optional[str] = Field(None, max_length=500)

class ForumPostUpdate(BaseModel):
    category: Optional[Literal["discussions", "showcase"]] = None
    title: Optional[str] = Field(None, min_length=1, max_length=100)

class PrintSettings(BaseModel):
    printer: str = ""
    layerHeight: str = ""
    infill: str = ""
    printTime: str = ""
    material: str = ""

class ForumCommentCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)
    parent_id: Optional[str] = None

class ForumCommentResponse(BaseModel):
    id: str
    canReply: bool = True
    author: str
    avatarUrl: Optional[str] = None
    skinUrl: Optional[str] = None
    isPro: bool = False
    content: str
    createdAt: str
    replies: List["ForumCommentResponse"] = []

    model_config = ConfigDict(from_attributes=True)

class ForumPostResponse(BaseModel):
    id: str
    title: str
    content: str
    category: str
    image: Optional[str] = None
    tags: List[str] = []
    author: str
    authorAvatar: Optional[str] = None
    authorSkinUrl: Optional[str] = None
    isPro: bool = False
    role: Optional[str] = None
    likes: int = 0
    views: int = 0
    isLiked: bool = False
    printSettings: PrintSettings
    comments: List[ForumCommentResponse] = []
    commentsCount: int = 0
    createdAt: str
    bodyType: Optional[str] = None
    multiColorType: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

class ForumNotificationResponse(BaseModel):
    id: str
    type: str # 'like', 'comment', 'reply'
    senderName: str
    senderAvatar: Optional[str] = None
    senderSkinUrl: Optional[str] = None
    postId: Optional[str] = None
    postTitle: Optional[str] = None
    orderId: Optional[str] = None
    message: Optional[str] = None
    actionUrl: Optional[str] = None
    isRead: bool = False
    createdAt: str

    model_config = ConfigDict(from_attributes=True)

class ForumPostsPaginatedResponse(BaseModel):
    posts: List[ForumPostResponse]
    total: int
    page: int
    page_size: int

class ForumCommentsPaginatedResponse(BaseModel):
    comments: List[ForumCommentResponse]
    total: int
    page: int
    page_size: int

class ForumNotificationsPaginatedResponse(BaseModel):
    notifications: List[ForumNotificationResponse]
    total: int
    page: int
    page_size: int
    unread_count: int


class ForumVideoCreate(BaseModel):
    youtube_url: str = Field(..., min_length=1)


class ForumVideoResponse(BaseModel):
    id: str
    youtubeId: str

    model_config = ConfigDict(from_attributes=True)
