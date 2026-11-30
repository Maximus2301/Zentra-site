"""
Unified PublishResult models & multi-tenant per-brand credential store.
Credentials are stored in isolated `tenants/<uid>/brands/<slug>/credentials.json`
files (0600 permissions) so access tokens are never mixed across tenants or leaked
into persona exports.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from ..config.settings import (
    INSTAGRAM_ACCESS_TOKEN,
    INSTAGRAM_BUSINESS_ACCOUNT_ID,
    PROJECT_ROOT,
)

logger = logging.getLogger("personal_brand.publishers.credentials")


class PublishResult(BaseModel):
    """Structured result returned by every platform publisher."""

    platform: str
    status: str  # "published" | "dry_run" | "error" | "skipped"
    post_id: Optional[str] = None
    container_id: Optional[str] = None
    permalink: Optional[str] = None
    dry_run: bool = False
    error: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class InstagramCredentials(BaseModel):
    access_token: str = ""
    business_account_id: str = ""
    username: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token.strip() and self.business_account_id.strip())


class LinkedInCredentials(BaseModel):
    access_token: str = ""
    author_urn: str = ""
    profile_name: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token.strip() and self.author_urn.strip())


class BrandCredentials(BaseModel):
    instagram: InstagramCredentials = Field(default_factory=InstagramCredentials)
    linkedin: LinkedInCredentials = Field(default_factory=LinkedInCredentials)


def mask_secret(value: str, prefix: int = 4, suffix: int = 4) -> str:
    """Returns a safe masked representation of a secret token."""
    raw = (value or "").strip()
    if not raw:
        return "Not connected"
    if len(raw) <= prefix + suffix + 2:
        return "*" * len(raw)
    return f"{raw[:prefix]}...{raw[-suffix:]}"


def _credentials_path(brand_dir: Optional[Path] = None) -> Path:
    base = brand_dir or (PROJECT_ROOT / "config")
    return base / "credentials.json"


def load_brand_credentials(
    brand_dir: Optional[Path] = None,
    allow_env_fallback: bool = False,
) -> BrandCredentials:
    """
    Loads per-brand publishing credentials.
    `allow_env_fallback` should only be True for CLI or owner/admin default workspace
    so subscriber tenants never inherit host environment tokens.
    """
    creds = BrandCredentials()
    path = _credentials_path(brand_dir)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            creds = BrandCredentials.model_validate(data)
        except Exception as e:
            logger.warning(f"Failed to parse credentials at {path}: {e}")

    if allow_env_fallback:
        if not creds.instagram.is_configured:
            ig_tok = os.getenv("INSTAGRAM_ACCESS_TOKEN", "") or INSTAGRAM_ACCESS_TOKEN
            ig_id = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "") or INSTAGRAM_BUSINESS_ACCOUNT_ID
            if ig_tok and ig_id:
                creds.instagram = InstagramCredentials(
                    access_token=ig_tok,
                    business_account_id=ig_id,
                    username=os.getenv("INSTAGRAM_USERNAME", ""),
                )
        if not creds.linkedin.is_configured:
            li_tok = os.getenv("LINKEDIN_ACCESS_TOKEN", "")
            li_urn = os.getenv("LINKEDIN_AUTHOR_URN", "")
            if li_tok and li_urn:
                creds.linkedin = LinkedInCredentials(
                    access_token=li_tok,
                    author_urn=li_urn,
                    profile_name=os.getenv("LINKEDIN_PROFILE_NAME", ""),
                )

    return creds


def save_brand_credentials(creds: BrandCredentials, brand_dir: Optional[Path] = None) -> Path:
    """Persists per-brand publishing credentials with 0600 permissions and syncs to GCS."""
    path = _credentials_path(brand_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.model_dump_json(indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    try:
        from ..core import cloud_memory

        cloud_memory.sync_file(path)
    except Exception:
        pass
    return path
