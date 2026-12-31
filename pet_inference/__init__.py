"""One photo in, one Voxel Pet v1 design out. No disk or account writes."""
import base64
from http.client import HTTPException
from io import BytesIO
import json
import os
import time
from urllib import request

from PIL import Image, ImageOps

from .appearance import PROMPT, fit
from .regions import region_prompt, refine_regions

__all__ = ["infer_pet"]


def _thumbnail(data: bytes, *, required_size: tuple[int, int] | None = None) -> Image.Image:
    if not isinstance(data, bytes) or not 0 < len(data) <= 20 * 1024 * 1024:
        raise ValueError("invalid_image")
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if required_size is not None and image.size != required_size:
                raise ValueError("invalid_image")
            if image.width * image.height > 25_000_000 or getattr(image, "n_frames", 1) != 1:
                raise ValueError("invalid_image")
            if required_size is None:
                image.thumbnail((800, 800))
            ImageOps.exif_transpose(image, in_place=True)
            # Do not reveal RGB values hidden by transparent pixels.
            if image.has_transparency_data:
                layer = image.convert("RGBA")
                rgb = Image.new("RGB", image.size, "white")
                rgb.paste(layer, mask=layer.getchannel("A"))
            else:
                rgb = image.convert("RGB")
            rgb.info.clear()
            return rgb
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, EOFError, OverflowError):
        raise ValueError("invalid_image") from None


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _describe(image: Image.Image, prompt: str = PROMPT) -> dict:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    content = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
        {"type": "text", "text": prompt},
    ]
    payload = {
        "model": "qwen4-35b",
        "messages": [{"role": "user", "content": content}],
        "temperature": 0, "max_tokens": 768 if prompt == PROMPT else 320, "stream": False,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"reasoning_effort": "off"},
    }
    # Do not forward user photos to HTTP proxies or redirects.
    base = os.environ.get("PET_QWEN_BASE_URL", "http://127.0.0.1:8796/v1").rstrip("/")
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
    try:
        req = request.Request(base + "/chat/completions", data=json.dumps(payload).encode(),
                              headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=45 if prompt == PROMPT else 15) as response:
            body = response.read(128 * 1024)
    except (OSError, ValueError, HTTPException):
        raise RuntimeError("pet_model_unavailable") from None
    try:
        choice = json.loads(body)["choices"][0]
        if choice["finish_reason"] != "stop":
            raise ValueError
        return json.loads(choice["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        raise RuntimeError("invalid_pet_response") from None


def infer_pet(image_bytes: bytes) -> dict:
    """Reject malformed photos or non-single pets with ValueError.

    Transport and model failures raise RuntimeError, without image data in logs.
    """
    start = time.monotonic()
    image = _thumbnail(image_bytes)
    traits = _describe(image)
    design = fit(image, traits)
    prompt = region_prompt(design, traits)
    if prompt and time.monotonic() - start < 45:
        try:
            regions = _describe(image, prompt)
        except RuntimeError:
            # The optional local check must never discard a usable design.
            return design
        refine_regions(image, design, regions)
    return design
