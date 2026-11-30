"""
Unified Multi-Platform Publishing Dispatcher for Personal Brand Engine.
Resolves per-brand credentials (with strict tenant isolation), dispatches to
Instagram Graph API and/or LinkedIn REST Posts API, records results in
`QueuedItem.meta["publish_results"]`, and transitions `PostStatus.PUBLISHED`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Iterable, List, Optional

from ..hitl.queue_manager import PostStatus, QueueManager, QueuedItem
from .credentials import BrandCredentials, PublishResult, load_brand_credentials
from .instagram_publisher import InstagramPublisher
from .linkedin_publisher import LinkedInPublisher

logger = logging.getLogger("personal_brand.publishers.dispatcher")

VALID_TARGETS = ("instagram", "linkedin")


def normalize_targets(targets: Iterable[str] | str) -> List[str]:
    if isinstance(targets, str):
        raw = [t.strip().lower() for t in targets.split(",") if t.strip()]
    else:
        raw = [str(t).strip().lower() for t in targets if str(t).strip()]

    out: List[str] = []
    for t in raw:
        if t in ("all", "both"):
            for vt in VALID_TARGETS:
                if vt not in out:
                    out.append(vt)
        elif t in ("ig", "instagram"):
            if "instagram" not in out:
                out.append("instagram")
        elif t in ("li", "linkedin"):
            if "linkedin" not in out:
                out.append("linkedin")
    return out


def publish_item(
    item: QueuedItem,
    targets: Iterable[str] | str = ("instagram",),
    brand_dir: Optional[Path] = None,
    allow_env_fallback: bool = False,
    credentials: Optional[BrandCredentials] = None,
    queue_manager: Optional[QueueManager] = None,
    public_media_urls: Optional[List[str]] = None,
    public_base_url: Optional[str] = None,
    post_pinned_comment: bool = True,
    carousel_as_pdf: bool = True,
    dry_run: bool = False,
) -> List[PublishResult]:
    """
    Publishes a QueuedItem to one or more platforms and updates queue state on live success.
    """
    resolved_targets = normalize_targets(targets)
    if not resolved_targets:
        return [
            PublishResult(
                platform="none",
                status="error",
                error="No valid publish target specified (use instagram, linkedin, or all).",
            )
        ]

    creds = credentials or load_brand_credentials(
        brand_dir=brand_dir,
        allow_env_fallback=allow_env_fallback,
    )

    results: List[PublishResult] = []
    for target in resolved_targets:
        if target == "instagram":
            pub = InstagramPublisher(creds.instagram)
            res = pub.publish_item(
                item=item,
                public_media_urls=public_media_urls,
                public_base_url=public_base_url,
                post_pinned_comment=post_pinned_comment,
                dry_run=dry_run,
            )
            results.append(res)
        elif target == "linkedin":
            pub_li = LinkedInPublisher(creds.linkedin)
            res = pub_li.publish_item(
                item=item,
                carousel_as_pdf=carousel_as_pdf,
                dry_run=dry_run,
            )
            results.append(res)

    any_live_success = any(r.status == "published" and not r.dry_run for r in results)
    if queue_manager is not None and not dry_run:
        stored = queue_manager.get(item.id) or item
        history = list((stored.meta or {}).get("publish_results", []))
        now = datetime.now(timezone.utc).isoformat()
        for r in results:
            entry = r.model_dump()
            entry["timestamp"] = now
            history.append(entry)
        stored.meta["publish_results"] = history
        if any_live_success:
            stored.status = PostStatus.PUBLISHED
        stored.updated_at = now
        queue_manager.enqueue(stored)

    return results
