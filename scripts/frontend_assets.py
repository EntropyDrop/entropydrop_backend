"""Compare and upload a frontend build's non-HTML S3 assets before publishing HTML."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import mimetypes
from pathlib import Path
import time

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError


LONG_CACHE_CONTROL = "public, max-age=31536000, immutable"
REVALIDATING_STATIC_CACHE_CONTROL = (
    "public, max-age=604800, stale-while-revalidate=2592000"
)
REVALIDATING_ICON_CACHE_CONTROL = (
    "public, max-age=86400, stale-while-revalidate=604800"
)
NO_CACHE_CONTROL = "no-cache, no-store, must-revalidate"
FRONTEND_CACHE_PREFIXES = {
    "assets/": LONG_CACHE_CONTROL,
    "space/app/assets/": LONG_CACHE_CONTROL,
    "space/offline/assets/": LONG_CACHE_CONTROL,
    "fonts/": LONG_CACHE_CONTROL,
    "images/": REVALIDATING_STATIC_CACHE_CONTROL,
    "articles/images/": REVALIDATING_STATIC_CACHE_CONTROL,
    "fbx/": REVALIDATING_STATIC_CACHE_CONTROL,
    "videos/": REVALIDATING_STATIC_CACHE_CONTROL,
}
FRONTEND_PART_SIZE = 8 * 1024 * 1024
FRONTEND_CHECK_WORKERS = 24


def check_frontend_dist(dist_dir):
    for entry in ("index.html", "space/app/index.html", "space/offline/index.html"):
        if not (Path(dist_dir) / entry).is_file():
            raise RuntimeError(f"Frontend build is missing {entry}.")


def frontend_headers(key):
    cache = next(
        (value for prefix, value in FRONTEND_CACHE_PREFIXES.items() if key.startswith(prefix)),
        NO_CACHE_CONTROL,
    )
    if key == "favicon.png":
        cache = REVALIDATING_ICON_CACHE_CONTROL
    # Keep important browser types consistent across Python / OS MIME databases.
    content_type = {
        ".js": "text/javascript", ".mjs": "text/javascript", ".md": "text/markdown",
        ".wasm": "application/wasm", ".webmanifest": "application/manifest+json",
        ".woff2": "font/woff2", ".ttf": "font/ttf", ".webp": "image/webp",
    }.get(Path(key).suffix) or mimetypes.guess_type(key)[0] or "binary/octet-stream"
    return {"CacheControl": cache, "ContentType": content_type}


def frontend_etag(path, multipart):
    """Match existing SSE-S3 uploads, including AWS CLI's 8 MiB multipart files."""
    digest = hashlib.md5(usedforsecurity=False)
    parts = 0
    with path.open("rb") as source:
        while chunk := source.read(FRONTEND_PART_SIZE):
            if multipart:
                chunk = hashlib.md5(chunk, usedforsecurity=False).digest()
                parts += 1
            digest.update(chunk)
    return digest.hexdigest() + (f"-{parts}" if multipart else "")


def sync_frontend_resources(bucket_name, region, dist_dir, *, preview=False):
    """Check only this build's keys. Never list or delete previous releases."""
    root = Path(dist_dir)
    files = {
        p.relative_to(root).as_posix(): p
        for p in root.rglob("*")
        if p.is_file() and p.suffix != ".html"
    }
    s3 = boto3.client("s3", region_name=region, config=Config(
        max_pool_connections=FRONTEND_CHECK_WORKERS, connect_timeout=5,
        retries={"mode": "standard", "max_attempts": 4},
    ))

    def needs_upload(key):
        try:
            head = s3.head_object(Bucket=bucket_name, Key=key)
        except ClientError as error:
            if error.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return True
            raise
        path = files[key]
        if head["ContentLength"] != path.stat().st_size:
            return True
        if any(head.get(k) != v for k, v in frontend_headers(key).items()):
            return True
        # An unrecognized ETag or different part layout safely triggers upload.
        etag = head["ETag"].strip('"')
        return etag != frontend_etag(path, multipart="-" in etag)

    start = time.monotonic()
    print(f"[*] Checking {len(files)} resources in s3://{bucket_name} ...")
    with ThreadPoolExecutor(max_workers=FRONTEND_CHECK_WORKERS) as pool:
        changed = [key for key, upload in zip(files, pool.map(needs_upload, files)) if upload]
    size = sum(files[key].stat().st_size for key in changed)
    fonts = {key for key in files if key.startswith("fonts/")}
    print(f"[*] Checked in {time.monotonic() - start:.1f}s. "
          f"Upload {len(changed)}/{len(files)} resources ({size:,} bytes), "
          f"including {len(fonts.intersection(changed))}/{len(fonts)} under fonts/.")
    if preview:
        for key in sorted(changed):
            print(f"  {key}")
        return
    if not changed:
        return

    transfer = TransferConfig(
        multipart_threshold=FRONTEND_PART_SIZE,
        multipart_chunksize=FRONTEND_PART_SIZE,
        use_threads=False,  # Concurrency is bounded across files below.
    )

    def upload(key):
        s3.upload_file(
            str(files[key]), bucket_name, key, ExtraArgs=frontend_headers(key), Config=transfer,
        )
        print(f"[✓] Uploaded {key}")

    with ThreadPoolExecutor(max_workers=10) as pool:
        # Surface upload errors before any HTML can reference a missing resource.
        list(pool.map(upload, changed))


def main():
    parser = argparse.ArgumentParser(description="Preview frontend asset changes without writing to S3.")
    parser.add_argument("dist", type=Path, help="Existing frontend build directory")
    parser.add_argument("--bucket", required=True, help="Frontend S3 bucket name")
    parser.add_argument("--region", help="AWS region (defaults to the configured region)")
    args = parser.parse_args()
    check_frontend_dist(args.dist)
    sync_frontend_resources(args.bucket, args.region, args.dist, preview=True)


if __name__ == "__main__":
    main()
