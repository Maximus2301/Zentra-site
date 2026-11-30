"""
LinkedIn REST Posts API Publisher for Personal Brand Engine.
Supports direct local-file uploads (no public URL required):
- Status / Static single image (`POST /rest/images` -> `POST /rest/posts`)
- Carousel as native swipeable LinkedIn PDF Document (`carousel_as_pdf=True`, built via Pillow)
  or Multi-Image post (`carousel_as_pdf=False`)
- Kinetic 9:16 Reel Video (`POST /rest/videos` chunked upload -> finalize -> `POST /rest/posts`)
- Text-only commentary fallback
"""
from __future__ import annotations

import io
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image
import requests

from ..hitl.queue_manager import QueuedItem
from .credentials import LinkedInCredentials, PublishResult

logger = logging.getLogger("personal_brand.publishers.linkedin")

LINKEDIN_API_BASE = "https://api.linkedin.com"
DEFAULT_LINKEDIN_VERSION = os.getenv("LINKEDIN_API_VERSION", "202411")


class LinkedInAPIError(RuntimeError):
    """Raised when LinkedIn API returns an error response."""


def build_carousel_pdf_bytes(slide_paths: List[Path]) -> bytes:
    """Combines rendered carousel PNG slides into a single in-memory multi-page PDF."""
    pages: List[Image.Image] = []
    for p in slide_paths:
        if not p.exists():
            continue
        with Image.open(p) as im:
            pages.append(im.convert("RGB"))
    if not pages:
        raise FileNotFoundError("No valid carousel slide images found to build PDF.")

    buf = io.BytesIO()
    first, rest = pages[0], pages[1:]
    first.save(buf, format="PDF", save_all=True, append_images=rest, resolution=150.0)
    for pg in pages:
        pg.close()
    return buf.getvalue()


class LinkedInPublisher:
    """Publishes QueuedItem assets directly via LinkedIn REST Posts API."""

    def __init__(
        self,
        credentials: LinkedInCredentials,
        api_base: str = LINKEDIN_API_BASE,
        api_version: str = DEFAULT_LINKEDIN_VERSION,
        session: Optional[requests.Session] = None,
    ):
        self.creds = credentials
        self.api_base = api_base.rstrip("/")
        self.api_version = api_version
        self.http = session or requests.Session()

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {self.creds.access_token}",
            "LinkedIn-Version": self.api_version,
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    @staticmethod
    def _raise_for_error(resp: requests.Response, context: str) -> None:
        if resp.status_code >= 400:
            raise LinkedInAPIError(f"LinkedIn {context} failed ({resp.status_code}): {resp.text[:400]}")

    @staticmethod
    def _format_commentary(item: QueuedItem) -> str:
        parts = [(item.caption or "").strip()]
        if item.aeo_direct_answer and item.aeo_direct_answer not in parts[0]:
            # Keep LinkedIn commentary crisp and readable within 3000 chars
            pass
        text = "\n\n".join(p for p in parts if p)
        return text[:3000]

    def resolve_profile(self) -> Tuple[bool, Dict[str, Any]]:
        """
        Validates token against `/v2/userinfo` (or `/v2/me` fallback) and resolves
        person URN (`urn:li:person:...`) + display name.
        """
        if not self.creds.access_token.strip():
            return False, {"error": "Missing LinkedIn access token."}

        hdrs = {"Authorization": f"Bearer {self.creds.access_token}"}
        try:
            r = self.http.get(f"{self.api_base}/v2/userinfo", headers=hdrs, timeout=15.0)
            if r.status_code < 400:
                info = r.json()
                sub = info.get("sub")
                urn = f"urn:li:person:{sub}" if sub else self.creds.author_urn
                return True, {
                    "author_urn": urn,
                    "name": info.get("name") or info.get("given_name") or "",
                    "raw": info,
                }
        except Exception as e:
            logger.debug(f"/v2/userinfo check failed, trying /v2/me: {e}")

        try:
            r = self.http.get(f"{self.api_base}/v2/me", headers=hdrs, timeout=15.0)
            self._raise_for_error(r, "GET /v2/me")
            info = r.json()
            pid = info.get("id")
            urn = f"urn:li:person:{pid}" if pid else self.creds.author_urn
            name = " ".join(
                p for p in (info.get("localizedFirstName", ""), info.get("localizedLastName", "")) if p
            )
            return True, {"author_urn": urn, "name": name, "raw": info}
        except Exception as e:
            return False, {"error": str(e)}

    def verify_credentials(self) -> Tuple[bool, Dict[str, Any]]:
        """Checks token validity and author URN configuration."""
        if not self.creds.is_configured:
            return False, {"error": "Missing LinkedIn access token or author URN."}
        ok, info = self.resolve_profile()
        if not ok:
            return False, info
        return True, {
            "author_urn": self.creds.author_urn or info.get("author_urn"),
            "name": info.get("name") or self.creds.profile_name,
        }

    def _upload_image(self, image_path: Path) -> str:
        init_resp = self.http.post(
            f"{self.api_base}/rest/images?action=initializeUpload",
            headers=self._headers(),
            json={"initializeUploadRequest": {"owner": self.creds.author_urn}},
            timeout=20.0,
        )
        self._raise_for_error(init_resp, "initialize image upload")
        val = init_resp.json().get("value", {})
        upload_url = val.get("uploadUrl")
        image_urn = val.get("image")
        if not upload_url or not image_urn:
            raise LinkedInAPIError(f"Invalid image initializeUpload response: {init_resp.text}")

        data = image_path.read_bytes()
        put_resp = self.http.put(
            upload_url,
            data=data,
            headers={
                "Authorization": f"Bearer {self.creds.access_token}",
                "Content-Type": "application/octet-stream",
            },
            timeout=45.0,
        )
        self._raise_for_error(put_resp, f"upload image {image_path.name}")
        return str(image_urn)

    def _upload_document_pdf(self, pdf_bytes: bytes) -> str:
        init_resp = self.http.post(
            f"{self.api_base}/rest/documents?action=initializeUpload",
            headers=self._headers(),
            json={"initializeUploadRequest": {"owner": self.creds.author_urn}},
            timeout=20.0,
        )
        self._raise_for_error(init_resp, "initialize document upload")
        val = init_resp.json().get("value", {})
        upload_url = val.get("uploadUrl")
        doc_urn = val.get("document")
        if not upload_url or not doc_urn:
            raise LinkedInAPIError(f"Invalid document initializeUpload response: {init_resp.text}")

        put_resp = self.http.put(
            upload_url,
            data=pdf_bytes,
            headers={
                "Authorization": f"Bearer {self.creds.access_token}",
                "Content-Type": "application/pdf",
            },
            timeout=60.0,
        )
        self._raise_for_error(put_resp, "upload carousel PDF")
        return str(doc_urn)

    def _upload_video(self, video_path: Path) -> str:
        video_bytes = video_path.read_bytes()
        init_resp = self.http.post(
            f"{self.api_base}/rest/videos?action=initializeUpload",
            headers=self._headers(),
            json={
                "initializeUploadRequest": {
                    "owner": self.creds.author_urn,
                    "fileSizeBytes": len(video_bytes),
                    "uploadCaptions": False,
                    "uploadThumbnail": False,
                }
            },
            timeout=30.0,
        )
        self._raise_for_error(init_resp, "initialize video upload")
        val = init_resp.json().get("value", {})
        video_urn = val.get("video")
        upload_token = val.get("uploadToken", "")
        instructions = val.get("uploadInstructions") or []
        if not video_urn or not instructions:
            raise LinkedInAPIError(f"Invalid video initializeUpload response: {init_resp.text}")

        etags: List[str] = []
        for part in instructions:
            url = part["uploadUrl"]
            start = int(part.get("firstByte", 0))
            end = int(part.get("lastByte", len(video_bytes) - 1))
            chunk = video_bytes[start : end + 1]
            put_resp = self.http.put(
                url,
                data=chunk,
                headers={"Content-Type": "application/octet-stream"},
                timeout=90.0,
            )
            self._raise_for_error(put_resp, "upload video chunk")
            etag = put_resp.headers.get("ETag") or put_resp.headers.get("etag") or ""
            etags.append(etag.strip('"'))

        fin_resp = self.http.post(
            f"{self.api_base}/rest/videos?action=finalizeUpload",
            headers=self._headers(),
            json={
                "finalizeUploadRequest": {
                    "video": video_urn,
                    "uploadToken": upload_token,
                    "uploadedPartIds": etags,
                }
            },
            timeout=30.0,
        )
        self._raise_for_error(fin_resp, "finalize video upload")
        return str(video_urn)

    def _create_post(self, commentary: str, content: Optional[Dict[str, Any]] = None) -> str:
        payload: Dict[str, Any] = {
            "author": self.creds.author_urn,
            "commentary": commentary[:3000],
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if content:
            payload["content"] = content

        resp = self.http.post(
            f"{self.api_base}/rest/posts",
            headers=self._headers(),
            json=payload,
            timeout=30.0,
        )
        self._raise_for_error(resp, "create post")
        post_urn = resp.headers.get("x-restli-id") or resp.headers.get("X-RestLi-Id") or ""
        if not post_urn:
            try:
                post_urn = str(resp.json().get("id") or "")
            except Exception:
                post_urn = ""
        return post_urn

    def publish_item(
        self,
        item: QueuedItem,
        carousel_as_pdf: bool = True,
        dry_run: bool = False,
    ) -> PublishResult:
        """
        Publishes a QueuedItem to LinkedIn.
        Carousels default to native LinkedIn PDF Document carousels (`carousel_as_pdf=True`).
        """
        if not self.creds.is_configured:
            return PublishResult(
                platform="linkedin",
                status="skipped" if dry_run else "error",
                dry_run=dry_run,
                error="LinkedIn credentials not configured (need access_token and author_urn).",
            )

        fmt = (item.format_type or "carousel").lower()
        commentary = self._format_commentary(item)
        slide_paths = [Path(p) for p in item.slide_paths if Path(p).exists()]

        if dry_run:
            return PublishResult(
                platform="linkedin",
                status="dry_run",
                dry_run=True,
                details={
                    "format": fmt,
                    "carousel_as_pdf": carousel_as_pdf and fmt == "carousel",
                    "author_urn": self.creds.author_urn,
                    "media_files": 1 if fmt == "reel" else len(slide_paths),
                    "commentary_length": len(commentary),
                },
            )

        try:
            content: Optional[Dict[str, Any]] = None
            media_mode = "text"

            if fmt == "reel" and item.video_path and Path(item.video_path).exists():
                video_urn = self._upload_video(Path(item.video_path))
                content = {
                    "media": {
                        "id": video_urn,
                        "title": (item.topic or "Reel")[:100],
                    }
                }
                media_mode = "video"

            elif fmt == "carousel" and len(slide_paths) > 1:
                if carousel_as_pdf:
                    pdf_bytes = build_carousel_pdf_bytes(slide_paths)
                    doc_urn = self._upload_document_pdf(pdf_bytes)
                    content = {
                        "media": {
                            "id": doc_urn,
                            "title": (item.meta.get("deck_title") or item.topic or "Carousel")[:100],
                        }
                    }
                    media_mode = "document_pdf"
                else:
                    images_payload = []
                    for sp in slide_paths[:20]:
                        img_urn = self._upload_image(sp)
                        images_payload.append({"id": img_urn})
                    content = {"multiImage": {"images": images_payload}}
                    media_mode = "multi_image"

            elif slide_paths:
                img_urn = self._upload_image(slide_paths[0])
                media_obj: Dict[str, Any] = {"id": img_urn}
                if item.alt_text:
                    media_obj["altText"] = item.alt_text[:300]
                content = {"media": media_obj}
                media_mode = "single_image"

            post_urn = self._create_post(commentary, content=content)
            permalink = f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else None
            logger.info(f"Published {fmt} ({media_mode}) to LinkedIn (urn={post_urn})")
            return PublishResult(
                platform="linkedin",
                status="published",
                post_id=post_urn or None,
                permalink=permalink,
                details={"format": fmt, "media_mode": media_mode},
            )
        except Exception as e:
            logger.error(f"LinkedIn publish failed for {item.id}: {e}")
            return PublishResult(
                platform="linkedin",
                status="error",
                error=str(e),
            )
