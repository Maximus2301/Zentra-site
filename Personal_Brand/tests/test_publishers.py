"""
Unit tests for Personal_Brand/publishers (Instagram Graph API, LinkedIn Posts API,
signed media URL hosting, multi-tenant credential isolation, and dispatcher).
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from Personal_Brand.hitl.queue_manager import PostStatus, QueueManager, QueuedItem
from Personal_Brand.publishers import (
    BrandCredentials,
    InstagramCredentials,
    InstagramPublisher,
    LinkedInCredentials,
    LinkedInPublisher,
    build_carousel_pdf_bytes,
    create_signed_media_url,
    load_brand_credentials,
    mask_secret,
    normalize_targets,
    publish_item,
    save_brand_credentials,
    verify_signed_media_request,
)


def _make_png(path: Path, color=(20, 120, 220)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (64, 80), color=color)
    img.save(path, "PNG")
    return path


def _mock_response(status_code: int = 200, json_data=None, headers=None, text: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text or (json.dumps(json_data) if json_data is not None else "")
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


class TestCredentialsIsolation(unittest.TestCase):
    def test_tenant_isolation_blocks_env_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "tenant_1"
            bdir.mkdir()
            import os

            old_tok = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
            old_id = os.environ.get("INSTAGRAM_BUSINESS_ACCOUNT_ID")
            os.environ["INSTAGRAM_ACCESS_TOKEN"] = "HOST_SECRET_TOKEN"
            os.environ["INSTAGRAM_BUSINESS_ACCOUNT_ID"] = "999999"
            try:
                isolated = load_brand_credentials(brand_dir=bdir, allow_env_fallback=False)
                self.assertFalse(isolated.instagram.is_configured)

                admin_creds = load_brand_credentials(brand_dir=bdir, allow_env_fallback=True)
                self.assertTrue(admin_creds.instagram.is_configured)
                self.assertEqual(admin_creds.instagram.business_account_id, "999999")
            finally:
                if old_tok is None:
                    os.environ.pop("INSTAGRAM_ACCESS_TOKEN", None)
                else:
                    os.environ["INSTAGRAM_ACCESS_TOKEN"] = old_tok
                if old_id is None:
                    os.environ.pop("INSTAGRAM_BUSINESS_ACCOUNT_ID", None)
                else:
                    os.environ["INSTAGRAM_BUSINESS_ACCOUNT_ID"] = old_id

    def test_save_and_mask_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "brand"
            creds = BrandCredentials(
                instagram=InstagramCredentials(
                    access_token="IGAA_LONG_SECRET_TOKEN_1234",
                    business_account_id="178414000000",
                    username="creator",
                ),
                linkedin=LinkedInCredentials(
                    access_token="AQV_LINKEDIN_TOKEN_9876",
                    author_urn="urn:li:person:abc123",
                    profile_name="Test Creator",
                ),
            )
            saved = save_brand_credentials(creds, brand_dir=bdir)
            self.assertTrue(saved.exists())
            loaded = load_brand_credentials(brand_dir=bdir, allow_env_fallback=False)
            self.assertEqual(loaded.instagram.username, "creator")
            self.assertEqual(loaded.linkedin.author_urn, "urn:li:person:abc123")
            self.assertEqual(mask_secret("IGAA_LONG_SECRET_TOKEN_1234"), "IGAA...1234")


class TestSignedMediaHost(unittest.TestCase):
    def test_signed_url_roundtrip_and_security_guards(self):
        import os
        from urllib.parse import parse_qs, urlparse
        from Personal_Brand.config.settings import PROJECT_ROOT

        test_out = PROJECT_ROOT / "output" / "_test_media_host"
        img_path = _make_png(test_out / "slide_1.png")
        old_secret = os.environ.get("MEDIA_SIGNING_SECRET")
        os.environ["MEDIA_SIGNING_SECRET"] = "unit-test-signing-secret"
        try:
            url = create_signed_media_url(img_path, base_url="https://example.run.app", ttl_seconds=60)
            self.assertIsNotNone(url)
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            resolved = verify_signed_media_request(qs["path"][0], int(qs["exp"][0]), qs["sig"][0])
            self.assertEqual(resolved, img_path.resolve())

            # Tampered signature rejected
            self.assertIsNone(verify_signed_media_request(qs["path"][0], int(qs["exp"][0]), "deadbeef"))
            # Expired timestamp rejected
            self.assertIsNone(verify_signed_media_request(qs["path"][0], 1, qs["sig"][0]))
            # Non-output path rejected even if signed
            self.assertIsNone(verify_signed_media_request("config/brand_profile.json", int(qs["exp"][0]), qs["sig"][0]))
        finally:
            if old_secret is None:
                os.environ.pop("MEDIA_SIGNING_SECRET", None)
            else:
                os.environ["MEDIA_SIGNING_SECRET"] = old_secret
            img_path.unlink(missing_ok=True)
            if test_out.exists():
                test_out.rmdir()


class TestInstagramPublisher(unittest.TestCase):
    def setUp(self):
        self.creds = InstagramCredentials(
            access_token="IG_TEST_TOKEN",
            business_account_id="178414111111",
            username="testbrand",
        )

    def test_publish_carousel_and_pinned_comment(self):
        session = MagicMock()
        session.post.side_effect = [
            _mock_response(200, {"id": "child_1"}),
            _mock_response(200, {"id": "child_2"}),
            _mock_response(200, {"id": "carousel_parent"}),
            _mock_response(200, {"id": "media_pub_999"}),
            _mock_response(200, {"id": "comment_777"}),
        ]
        session.get.side_effect = [
            _mock_response(200, {"status_code": "FINISHED"}),
            _mock_response(200, {"status_code": "FINISHED"}),
            _mock_response(200, {"status_code": "FINISHED"}),
            _mock_response(200, {"permalink": "https://www.instagram.com/p/XYZ123/"}),
        ]

        item = QueuedItem(
            id="carousel_1_test",
            topic="API Design",
            pillar="architecture",
            format_type="carousel",
            slide_paths=["s1.png", "s2.png"],
            caption="Great carousel caption",
            pinned_comment="Save this for later!",
        )
        pub = InstagramPublisher(self.creds, session=session, poll_interval_sec=0.0)
        res = pub.publish_item(
            item,
            public_media_urls=["https://cdn.example.com/s1.png", "https://cdn.example.com/s2.png"],
        )
        self.assertEqual(res.status, "published")
        self.assertEqual(res.post_id, "media_pub_999")
        self.assertEqual(res.permalink, "https://www.instagram.com/p/XYZ123/")
        self.assertEqual(res.details["pinned_comment_id"], "comment_777")
        self.assertEqual(session.post.call_count, 5)

    def test_publish_reel(self):
        session = MagicMock()
        session.post.side_effect = [
            _mock_response(200, {"id": "reel_container_1"}),
            _mock_response(200, {"id": "reel_media_42"}),
        ]
        session.get.side_effect = [
            _mock_response(200, {"status_code": "IN_PROGRESS"}),
            _mock_response(200, {"status_code": "FINISHED"}),
            _mock_response(200, {"permalink": "https://www.instagram.com/reel/REEL42/"}),
        ]
        item = QueuedItem(
            id="reel_1_test",
            topic="Focus Habits",
            pillar="habits",
            format_type="reel",
            video_path="reel.mp4",
            slide_paths=["reel_cover.png"],
            caption="Reel caption",
        )
        pub = InstagramPublisher(self.creds, session=session, poll_interval_sec=0.0)
        res = pub.publish_item(
            item,
            public_media_urls=["https://cdn.example.com/reel.mp4", "https://cdn.example.com/cover.png"],
        )
        self.assertEqual(res.status, "published")
        self.assertEqual(res.post_id, "reel_media_42")
        self.assertEqual(res.permalink, "https://www.instagram.com/reel/REEL42/")


class TestLinkedInPublisher(unittest.TestCase):
    def setUp(self):
        self.creds = LinkedInCredentials(
            access_token="LI_TEST_TOKEN",
            author_urn="urn:li:person:test123",
        )

    def test_build_carousel_pdf_and_publish_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            s1 = _make_png(Path(tmp) / "slide_1.png", (10, 20, 30))
            s2 = _make_png(Path(tmp) / "slide_2.png", (40, 50, 60))
            pdf_bytes = build_carousel_pdf_bytes([s1, s2])
            self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

            session = MagicMock()
            session.post.side_effect = [
                _mock_response(200, {"value": {"uploadUrl": "https://upload.li/doc", "document": "urn:li:document:1"}}),
                _mock_response(201, {}, headers={"x-restli-id": "urn:li:share:555"}),
            ]
            session.put.return_value = _mock_response(201)

            item = QueuedItem(
                id="carousel_li_1",
                topic="System Architecture",
                pillar="tech",
                format_type="carousel",
                slide_paths=[str(s1), str(s2)],
                caption="Carousel commentary for LinkedIn",
            )
            pub = LinkedInPublisher(self.creds, session=session)
            res = pub.publish_item(item, carousel_as_pdf=True)
            self.assertEqual(res.status, "published")
            self.assertEqual(res.post_id, "urn:li:share:555")
            self.assertEqual(res.details["media_mode"], "document_pdf")

    def test_publish_reel_chunked_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "reel.mp4"
            vid.write_bytes(b"0123456789ABCDEF")
            session = MagicMock()
            session.post.side_effect = [
                _mock_response(
                    200,
                    {
                        "value": {
                            "video": "urn:li:video:99",
                            "uploadToken": "tok-1",
                            "uploadInstructions": [
                                {"uploadUrl": "https://upload.li/part1", "firstByte": 0, "lastByte": 15}
                            ],
                        }
                    },
                ),
                _mock_response(200, {}),
                _mock_response(201, {}, headers={"x-restli-id": "urn:li:ugcPost:888"}),
            ]
            session.put.return_value = _mock_response(200, headers={"ETag": '"etag-1"'})

            item = QueuedItem(
                id="reel_li_1",
                topic="Video Tips",
                pillar="growth",
                format_type="reel",
                video_path=str(vid),
                caption="Watch this reel",
            )
            pub = LinkedInPublisher(self.creds, session=session)
            res = pub.publish_item(item)
            self.assertEqual(res.status, "published")
            self.assertEqual(res.post_id, "urn:li:ugcPost:888")
            self.assertEqual(res.details["media_mode"], "video")


class TestDispatcherAndQueueUpdate(unittest.TestCase):
    def test_normalize_targets(self):
        self.assertEqual(normalize_targets("all"), ["instagram", "linkedin"])
        self.assertEqual(normalize_targets("ig, linkedin"), ["instagram", "linkedin"])

    def test_dispatcher_updates_queue_to_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "output"
            qm = QueueManager(base_output_dir=out_dir)
            s1 = _make_png(out_dir / "post" / "slide_1.png")
            item = QueuedItem(
                id="static_disp_1",
                topic="Test",
                pillar="p1",
                format_type="static",
                status=PostStatus.APPROVED,
                slide_paths=[str(s1)],
                caption="Caption",
            )
            qm.enqueue(item)

            # Dry run does not mark PUBLISHED
            creds = BrandCredentials(
                instagram=InstagramCredentials(access_token="tok", business_account_id="123"),
                linkedin=LinkedInCredentials(access_token="litok", author_urn="urn:li:person:1"),
            )
            dry_res = publish_item(
                item,
                targets="all",
                credentials=creds,
                queue_manager=qm,
                dry_run=True,
            )
            self.assertEqual(len(dry_res), 2)
            self.assertTrue(all(r.status == "dry_run" for r in dry_res))
            self.assertEqual(qm.get(item.id).status, PostStatus.APPROVED)

            # Live publish transitions queue item to PUBLISHED and records history
            mock_res = [
                MagicMock(
                    platform="instagram",
                    status="published",
                    dry_run=False,
                    post_id="ig_999",
                    model_dump=lambda: {"platform": "instagram", "status": "published", "post_id": "ig_999"},
                )
            ]
            with patch("Personal_Brand.publishers.dispatcher.InstagramPublisher") as MockIG:
                MockIG.return_value.publish_item.return_value = mock_res[0]
                live_res = publish_item(
                    item,
                    targets="instagram",
                    credentials=creds,
                    queue_manager=qm,
                    dry_run=False,
                )
            self.assertEqual(live_res[0].status, "published")
            updated = qm.get(item.id)
            self.assertEqual(updated.status, PostStatus.PUBLISHED)
            self.assertEqual(len(updated.meta.get("publish_results", [])), 1)


class TestBotAndWebhookIntegration(unittest.TestCase):
    def test_bot_app_registers_connect_and_webhook_signed_media(self):
        import asyncio
        import os
        from fastapi import HTTPException
        from Personal_Brand.config.settings import PROJECT_ROOT
        from Personal_Brand.hitl.onboarding_bot import create_bot_app
        from Personal_Brand.webhook_server import serve_signed_media
        from urllib.parse import parse_qs, urlparse

        os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN")
        app = create_bot_app()
        cmd_names = set()
        for group_handlers in app.handlers.values():
            for h in group_handlers:
                if hasattr(h, "commands"):
                    cmd_names.update(h.commands)
        self.assertIn("connect", cmd_names)

        test_out = PROJECT_ROOT / "output" / "_test_webhook_media"
        img_path = _make_png(test_out / "card.png")
        old_secret = os.environ.get("MEDIA_SIGNING_SECRET")
        os.environ["MEDIA_SIGNING_SECRET"] = "webhook-test-secret"
        try:
            url = create_signed_media_url(img_path, base_url="https://example.run.app", ttl_seconds=60)
            qs = parse_qs(urlparse(url).query)
            resp = asyncio.run(serve_signed_media(path=qs["path"][0], exp=int(qs["exp"][0]), sig=qs["sig"][0]))
            self.assertEqual(Path(resp.path), img_path.resolve())

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(serve_signed_media(path=qs["path"][0], exp=int(qs["exp"][0]), sig="bad"))
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            if old_secret is None:
                os.environ.pop("MEDIA_SIGNING_SECRET", None)
            else:
                os.environ["MEDIA_SIGNING_SECRET"] = old_secret
            img_path.unlink(missing_ok=True)
            if test_out.exists():
                test_out.rmdir()


if __name__ == "__main__":
    unittest.main()
