"""Offline regression tests for the S3 asset stage of a frontend release."""

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

from scripts import frontend_assets as assets


class FrontendAssetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.font = "fonts/receipt.ttf"
        self.subset = "fonts/fusion-pixel/ui-abc.woff2"
        self.bundle = "space/offline/assets/main.js"
        self.remote = {}
        for key in ("index.html", "space/app/index.html", "space/offline/index.html",
                    self.font, self.subset, self.bundle, "images/logo.png", "robots.txt"):
            path = self.root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            if path.suffix != ".html":
                self.remote[key] = {
                    "ContentLength": 7,
                    "ETag": f'"{hashlib.md5(b"fixture").hexdigest()}"',
                    **assets.frontend_headers(key),
                }

        def head(Bucket, Key):
            if Key not in self.remote:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return self.remote[Key]

        client = patch.object(assets.boto3, "client")
        self.s3 = client.start().return_value
        self.addCleanup(client.stop)
        self.s3.head_object.side_effect = head

    def sync(self):
        assets.sync_frontend_resources("frontend", "us-east-2", self.root)

    def test_rebuild_skips_unchanged_assets_and_leaves_html_to_publisher(self):
        (self.root / self.font).touch()
        self.sync()
        self.assertCountEqual(
            [call.kwargs["Key"] for call in self.s3.head_object.call_args_list], self.remote,
        )
        self.s3.upload_file.assert_not_called()
        self.s3.delete_objects.assert_not_called()

    def test_only_missing_changed_or_misconfigured_objects_are_uploaded(self):
        (self.root / self.font).write_bytes(b"changed")  # Same length as the original.
        del self.remote[self.subset]
        self.remote["images/logo.png"]["CacheControl"] = "no-store"
        self.remote[self.bundle]["ContentType"] = "application/octet-stream"
        self.sync()
        uploads = {c.args[2]: c.kwargs["ExtraArgs"] for c in self.s3.upload_file.call_args_list}
        self.assertEqual(set(uploads), {self.font, self.subset, self.bundle, "images/logo.png"})
        self.assertEqual(uploads[self.font]["ContentType"], "font/ttf")
        self.assertEqual(uploads[self.subset]["ContentType"], "font/woff2")
        self.assertEqual(uploads[self.bundle]["ContentType"], "text/javascript")
        self.assertEqual(uploads[self.subset]["CacheControl"], assets.LONG_CACHE_CONTROL)
        self.assertEqual(uploads["images/logo.png"]["CacheControl"], assets.REVALIDATING_STATIC_CACHE_CONTROL)

    def test_multipart_etag_matches_cli_upload(self):
        part = b"x" * (8 * 1024 * 1024)
        (self.root / self.bundle).write_bytes(part + b"last")
        digest = hashlib.md5(hashlib.md5(part).digest() + hashlib.md5(b"last").digest())
        self.remote[self.bundle].update(ETag=f'"{digest.hexdigest()}-2"', ContentLength=len(part) + 4)
        self.sync()
        self.s3.upload_file.assert_not_called()

    def test_cli_preview_is_read_only_even_for_an_empty_bucket(self):
        self.remote.clear()
        with patch.object(sys, "argv", ["frontend_assets.py", str(self.root), "--bucket", "frontend"]):
            assets.main()
        self.s3.head_object.assert_called()
        self.s3.upload_file.assert_not_called()

    def test_lookup_errors_stop_publication(self):
        self.s3.head_object.side_effect = ClientError({"Error": {"Code": "403"}}, "HeadObject")
        with self.assertRaises(ClientError):
            self.sync()
        self.s3.upload_file.assert_not_called()

    def test_worker_failure_reaches_caller_before_html_publication(self):
        del self.remote[self.font]
        self.s3.upload_file.side_effect = RuntimeError("upload failed")
        with self.assertRaisesRegex(RuntimeError, "upload failed"):
            self.sync()
