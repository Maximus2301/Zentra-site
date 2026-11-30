"""
Meta Instagram Graph API Publisher for Personal Brand Engine.
Supports all 4 formats:
- Status / Quote Cards (single image container)
- Static Single-Image Posts (single image container)
- Multi-Slide Authority Carousels (2-10 child containers -> CAROUSEL container -> publish)
- Kinetic 9:16 Reels (REELS video container + optional cover_url -> status polling -> publish)
Plus optional first/pinned comment dispatch (`item.pinned_comment`).
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from ..hitl.queue_manager import QueuedItem
from .credentials import InstagramCredentials, PublishResult
from .media_host import MediaHostingUnavailableError, resolve_public_media_urls

logger = logging.getLogger("personal_brand.publishers.instagram")

DEFAULT_GRAPH_VERSION = os.getenv("INSTAGRAM_GRAPH_VERSION", "v21.0")
GRAPH_BASE_URL = f"https://graph.facebook.com/{DEFAULT_GRAPH_VERSION}"


class InstagramAPIError(RuntimeError):
    """Raised when Meta Graph API returns an error payload."""


class InstagramPublisher:
    """Publishes QueuedItem assets via Meta Instagram Graph API."""

    def __init__(
        self,
        credentials: InstagramCredentials,
        graph_base_url: str = GRAPH_BASE_URL,
        session: Optional[requests.Session] = None,
        poll_interval_sec: float = 3.0,
        max_poll_attempts: int = 20,
    ):
        self.creds = credentials
        self.base_url = graph_base_url.rstrip("/")
        self.http = session or requests.Session()
        self.poll_interval_sec = poll_interval_sec
        self.max_poll_attempts = max_poll_attempts

    def _post(self, path: str, data: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        payload = dict(data)
        payload["access_token"] = self.creds.access_token
        resp = self.http.post(f"{self.base_url}/{path.lstrip('/')}", data=payload, timeout=timeout)
        body = self._parse_json(resp)
        if resp.status_code >= 400 or "error" in body:
            err = body.get("error", {})
            msg = err.get("message") if isinstance(err, dict) else resp.text
            raise InstagramAPIError(f"Graph API POST {path} failed ({resp.status_code}): {msg}")
        return body

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None, timeout: float = 20.0) -> Dict[str, Any]:
        q = dict(params or {})
        q["access_token"] = self.creds.access_token
        resp = self.http.get(f"{self.base_url}/{path.lstrip('/')}", params=q, timeout=timeout)
        body = self._parse_json(resp)
        if resp.status_code >= 400 or "error" in body:
            err = body.get("error", {})
            msg = err.get("message") if isinstance(err, dict) else resp.text
            raise InstagramAPIError(f"Graph API GET {path} failed ({resp.status_code}): {msg}")
        return body

    @staticmethod
    def _parse_json(resp: requests.Response) -> Dict[str, Any]:
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {"raw_text": resp.text}

    def verify_credentials(self) -> Tuple[bool, Dict[str, Any]]:
        """Verifies Instagram Business Account ID and token validity."""
        if not self.creds.is_configured:
            return False, {"error": "Missing Instagram access token or business account ID."}
        try:
            info = self._get(
                f"{self.creds.business_account_id}",
                params={"fields": "id,username,name"},
            )
            return True, info
        except Exception as e:
            return False, {"error": str(e)}

    def _wait_for_container(self, container_id: str) -> str:
        """Polls container processing status until FINISHED or raises on ERROR/timeout."""
        last_status = "UNKNOWN"
        for attempt in range(self.max_poll_attempts):
            info = self._get(container_id, params={"fields": "status_code,status"})
            status_code = str(info.get("status_code") or "FINISHED").upper()
            last_status = status_code
            if status_code in ("FINISHED", "PUBLISHED"):
                return status_code
            if status_code in ("ERROR", "EXPIRED"):
                raise InstagramAPIError(
                    f"Container {container_id} failed with status={status_code}: {info.get('status', '')}"
                )
            if attempt < self.max_poll_attempts - 1:
                time.sleep(self.poll_interval_sec)
        raise InstagramAPIError(
            f"Timed out waiting for container {container_id} (last status: {last_status})."
        )

    def _create_image_container(
        self,
        image_url: str,
        caption: str = "",
        is_carousel_item: bool = False,
    ) -> str:
        data: Dict[str, Any] = {"image_url": image_url}
        if is_carousel_item:
            data["is_carousel_item"] = "true"
        elif caption:
            data["caption"] = caption[:2200]
        res = self._post(f"{self.creds.business_account_id}/media", data)
        cid = res.get("id")
        if not cid:
            raise InstagramAPIError(f"No container ID returned for image: {res}")
        return str(cid)

    def _create_carousel_container(self, child_ids: List[str], caption: str) -> str:
        res = self._post(
            f"{self.creds.business_account_id}/media",
            {
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
                "caption": caption[:2200],
            },
        )
        cid = res.get("id")
        if not cid:
            raise InstagramAPIError(f"No container ID returned for carousel: {res}")
        return str(cid)

    def _create_reel_container(
        self,
        video_url: str,
        caption: str,
        cover_url: Optional[str] = None,
    ) -> str:
        data: Dict[str, Any] = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption[:2200],
            "share_to_feed": "true",
        }
        if cover_url:
            data["cover_url"] = cover_url
        res = self._post(f"{self.creds.business_account_id}/media", data, timeout=45.0)
        cid = res.get("id")
        if not cid:
            raise InstagramAPIError(f"No container ID returned for reel: {res}")
        return str(cid)

    def _publish_container(self, container_id: str) -> str:
        res = self._post(
            f"{self.creds.business_account_id}/media_publish",
            {"creation_id": container_id},
        )
        media_id = res.get("id")
        if not media_id:
            raise InstagramAPIError(f"media_publish returned no media ID: {res}")
        return str(media_id)

    def _try_get_permalink(self, media_id: str) -> Optional[str]:
        try:
            info = self._get(media_id, params={"fields": "permalink"})
            return info.get("permalink")
        except Exception:
            return None

    def _try_post_comment(self, media_id: str, comment_text: str) -> Optional[str]:
        if not comment_text or not comment_text.strip():
            return None
        try:
            res = self._post(f"{media_id}/comments", {"message": comment_text.strip()[:2200]})
            return res.get("id")
        except Exception as e:
            logger.warning(f"Optional pinned comment failed for media {media_id}: {e}")
            return None

    def publish_item(
        self,
        item: QueuedItem,
        public_media_urls: Optional[List[str]] = None,
        public_base_url: Optional[str] = None,
        post_pinned_comment: bool = True,
        dry_run: bool = False,
    ) -> PublishResult:
        """
        Publishes a QueuedItem (status, static, carousel, or reel) to Instagram.
        """
        if not self.creds.is_configured:
            return PublishResult(
                platform="instagram",
                status="skipped" if dry_run else "error",
                dry_run=dry_run,
                error="Instagram credentials not configured (need access_token and business_account_id).",
            )

        fmt = (item.format_type or "carousel").lower()
        caption = (item.caption or "").strip()

        if dry_run:
            media_count = 1 if fmt == "reel" else len(item.slide_paths)
            return PublishResult(
                platform="instagram",
                status="dry_run",
                dry_run=True,
                details={
                    "format": fmt,
                    "media_count": media_count,
                    "business_account_id": self.creds.business_account_id,
                    "caption_length": len(caption),
                },
            )

        try:
            if fmt == "reel":
                if public_media_urls:
                    video_url = public_media_urls[0]
                    cover_url = public_media_urls[1] if len(public_media_urls) > 1 else None
                else:
                    if not item.video_path:
                        raise FileNotFoundError("Reel item has no video_path.")
                    video_url = resolve_public_media_urls([item.video_path], base_url=public_base_url)[0]
                    cover_url = None
                    if item.slide_paths:
                        try:
                            cover_url = resolve_public_media_urls(
                                [item.slide_paths[0]], base_url=public_base_url
                            )[0]
                        except Exception:
                            cover_url = None

                container_id = self._create_reel_container(video_url, caption, cover_url=cover_url)
                self._wait_for_container(container_id)
                media_id = self._publish_container(container_id)

            else:
                image_urls = (
                    list(public_media_urls)
                    if public_media_urls
                    else resolve_public_media_urls(item.slide_paths, base_url=public_base_url)
                )
                if not image_urls:
                    raise ValueError("No slide images found to publish.")

                if len(image_urls) == 1:
                    container_id = self._create_image_container(image_urls[0], caption=caption)
                    self._wait_for_container(container_id)
                    media_id = self._publish_container(container_id)
                else:
                    child_ids: List[str] = []
                    for img_url in image_urls[:10]:
                        cid = self._create_image_container(img_url, is_carousel_item=True)
                        self._wait_for_container(cid)
                        child_ids.append(cid)
                    container_id = self._create_carousel_container(child_ids, caption=caption)
                    self._wait_for_container(container_id)
                    media_id = self._publish_container(container_id)

            permalink = self._try_get_permalink(media_id)
            comment_id = (
                self._try_post_comment(media_id, item.pinned_comment or "")
                if post_pinned_comment and item.pinned_comment
                else None
            )
            logger.info(f"Published {fmt} to Instagram (media_id={media_id})")
            return PublishResult(
                platform="instagram",
                status="published",
                post_id=media_id,
                container_id=container_id,
                permalink=permalink,
                details={
                    "format": fmt,
                    "pinned_comment_id": comment_id,
                },
            )
        except MediaHostingUnavailableError as e:
            return PublishResult(
                platform="instagram",
                status="error",
                error=str(e),
            )
        except Exception as e:
            logger.error(f"Instagram publish failed for {item.id}: {e}")
            return PublishResult(
                platform="instagram",
                status="error",
                error=str(e),
            )
