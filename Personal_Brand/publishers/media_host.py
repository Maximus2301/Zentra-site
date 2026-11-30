"""
Secure Public Media URL Resolver for Instagram Graph API publishing.
Meta Graph API requires publicly reachable HTTPS URLs for `image_url` and `video_url`.
Supports:
1. Pre-hosted HTTPS URLs passed directly.
2. HMAC-SHA256 time-limited signed URLs served via Cloud Run (`PUBLIC_BASE_URL` + `/media/signed`).
3. Optional GCS V4 signed URLs when `GCS_MEMORY_BUCKET` & `GCS_SIGNED_URLS=true` are configured.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlencode

from ..config.settings import PROJECT_ROOT

logger = logging.getLogger("personal_brand.publishers.media_host")


class MediaHostingUnavailableError(RuntimeError):
    """Raised when local media cannot be exposed via a public HTTPS URL."""


def get_media_signing_secret() -> str:
    return (
        os.getenv("MEDIA_SIGNING_SECRET")
        or os.getenv("TELEGRAM_WEBHOOK_SECRET")
        or os.getenv("ADMIN_API_KEY")
        or ""
    ).strip()


def get_public_base_url() -> str:
    return (os.getenv("PUBLIC_BASE_URL") or os.getenv("CLOUD_RUN_URL") or "").strip().rstrip("/")


def _is_allowed_media_path(rel_path: str) -> bool:
    """Restricts signed media serving strictly to generated output or tenant output files."""
    normalized = rel_path.lstrip("/")
    if normalized.startswith("output/"):
        return True
    if normalized.startswith("tenants/") and "/output/" in normalized:
        return True
    return False


def _sign_payload(rel_path: str, exp: int, secret: str) -> str:
    msg = f"{rel_path}:{exp}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_signed_media_request(rel_path: str, exp: int, sig: str) -> Optional[Path]:
    """
    Verifies HMAC signature, expiry, and path containment for `/media/signed`.
    Returns resolved Path if valid and existing, else None.
    """
    secret = get_media_signing_secret()
    if not secret or not rel_path or not sig:
        return None
    if int(time.time()) > int(exp):
        return None

    clean_rel = rel_path.replace("\\", "/").lstrip("/")
    if not _is_allowed_media_path(clean_rel):
        return None

    expected = _sign_payload(clean_rel, int(exp), secret)
    if not hmac.compare_digest(expected, sig):
        return None

    root_resolved = PROJECT_ROOT.resolve()
    candidate = (root_resolved / clean_rel).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None

    if not candidate.is_file():
        return None
    return candidate


def create_signed_media_url(
    local_path: Path,
    base_url: Optional[str] = None,
    ttl_seconds: int = 3600,
) -> Optional[str]:
    """
    Builds an HMAC-signed HTTPS URL served by `webhook_server.py`'s `/media/signed` endpoint.
    Syncs the file to GCS first if `cloud_memory` is enabled so any Cloud Run instance can serve it.
    """
    resolved_base = (base_url or get_public_base_url()).strip().rstrip("/")
    secret = get_media_signing_secret()
    if not resolved_base or not secret:
        return None

    root_resolved = PROJECT_ROOT.resolve()
    try:
        rel_path = local_path.resolve().relative_to(root_resolved).as_posix()
    except ValueError:
        return None

    if not _is_allowed_media_path(rel_path):
        return None

    try:
        from ..core import cloud_memory

        cloud_memory.sync_file(local_path)
    except Exception:
        pass

    exp = int(time.time()) + ttl_seconds
    sig = _sign_payload(rel_path, exp, secret)
    qs = urlencode({"path": rel_path, "exp": exp, "sig": sig})
    return f"{resolved_base}/media/signed?{qs}"


def create_gcs_signed_url(local_path: Path, ttl_seconds: int = 3600) -> Optional[str]:
    """Generates a GCS V4 signed URL if `GCS_MEMORY_BUCKET` and `GCS_SIGNED_URLS=true` are set."""
    if os.getenv("GCS_SIGNED_URLS", "false").lower() != "true":
        return None
    bucket_name = (os.getenv("GCS_MEMORY_BUCKET") or "").strip()
    if not bucket_name:
        return None
    try:
        from ..core import cloud_memory

        if not cloud_memory.sync_file(local_path):
            return None
        from google.cloud import storage

        rel = local_path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
        blob = storage.Client().bucket(bucket_name).blob(f"{cloud_memory.STATE_PREFIX}{rel}")
        return blob.generate_signed_url(version="v4", expiration=timedelta(seconds=ttl_seconds), method="GET")
    except Exception as e:
        logger.warning(f"GCS signed URL generation failed: {e}")
        return None


def resolve_public_media_urls(
    paths_or_urls: List[str],
    base_url: Optional[str] = None,
    ttl_seconds: int = 3600,
) -> List[str]:
    """
    Resolves local paths or HTTPS URLs into publicly accessible HTTPS URLs for Meta Graph API.
    Raises MediaHostingUnavailableError if a local path cannot be mapped to a public URL.
    """
    resolved: List[str] = []
    for raw in paths_or_urls:
        if not raw:
            continue
        if raw.startswith("https://") or raw.startswith("http://"):
            resolved.append(raw)
            continue

        p = Path(raw)
        if not p.exists():
            raise FileNotFoundError(f"Media file not found: {raw}")

        url = create_signed_media_url(p, base_url=base_url, ttl_seconds=ttl_seconds)
        if not url:
            url = create_gcs_signed_url(p, ttl_seconds=ttl_seconds)
        if not url:
            raise MediaHostingUnavailableError(
                "Instagram Graph API requires public HTTPS media URLs. "
                "Set PUBLIC_BASE_URL (and MEDIA_SIGNING_SECRET or TELEGRAM_WEBHOOK_SECRET) "
                "or pass pre-hosted HTTPS URLs."
            )
        resolved.append(url)
    return resolved
