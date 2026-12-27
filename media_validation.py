"""Shared image contracts for generation, skins, collections and forum images."""
from io import BytesIO
import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from PIL import Image

from config import settings
from s3_utils import get_cdn_url

IMAGE_TYPES = {"PNG": ("image/png", "png"), "JPEG": ("image/jpeg", "jpg"), "WEBP": ("image/webp", "webp")}
GENERATION_IMAGE_SIZE = (768, 768)
FORUM_KEY = re.compile(r"forum/(?:temp|active)/[a-zA-Z0-9]+\.(?:png|jpe?g|webp|gif)")


def validate_image(data: bytes, *, skin: bool) -> tuple[str, str]:
    """Check headers and decode every pixel before publishing the original bytes."""
    formats = ("PNG",) if skin else tuple(IMAGE_TYPES)
    size = (64, 64) if skin else GENERATION_IMAGE_SIZE
    try:
        with Image.open(BytesIO(data), formats=formats) as image:
            if image.size != size:
                detail = "Invalid dimensions (Must be 64x64)" if skin else f"File size must be {size[0]}x{size[1]}"
                raise HTTPException(400, detail)
            detected = image.format
            image.verify()
        with Image.open(BytesIO(data), formats=(detected,)) as image:
            if getattr(image, "n_frames", 1) != 1:
                raise HTTPException(400, "Animated images are not supported")
            image.load()
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, EOFError, OverflowError) as exc:
        raise HTTPException(400, "Invalid image file") from exc
    return IMAGE_TYPES[detected]


def public_media_key(value: str, *, allow_key: bool = False) -> str | None:
    """Accept only object paths or exact configured public HTTPS origins."""
    if not value or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    bucket = settings.AWS_BUCKET_NAME.lower()
    region = settings.AWS_REGION.lower()
    domains = {f"{bucket}.s3.amazonaws.com", f"{bucket}.s3.{region}.amazonaws.com"}
    if settings.AWS_CDN_DOMAIN:
        domains.add(settings.AWS_CDN_DOMAIN.strip().lower())
    if url.query or url.fragment:
        return None
    if url.scheme == "https" and url.netloc.lower() in domains:
        key = url.path.removeprefix("/")
    elif url.scheme == "https" and url.netloc.lower() in {"s3.amazonaws.com", f"s3.{region}.amazonaws.com"}:
        prefix = f"/{bucket}/"
        if not url.path.startswith(prefix):
            return None
        key = url.path[len(prefix):]
    elif allow_key and not url.scheme and not url.netloc:
        key = value
    else:
        return None
    if not re.fullmatch(r"[a-zA-Z0-9_./-]+", key) or any(p in ("", ".", "..") for p in key.split("/")):
        return None
    return key


def forum_image_url(value: str) -> str:
    key = public_media_key(value)
    if not key or not FORUM_KEY.fullmatch(key):
        raise HTTPException(400, "External images are not allowed. / 不允许使用外部图片。")
    return get_cdn_url(key)
