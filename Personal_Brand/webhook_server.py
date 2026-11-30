"""
FastAPI Serverless Webhook Server for Personal Brand Agent on Google Cloud Run.
Hardened with fail-closed Telegram secret token verification, constant-time admin
endpoint protection, and sanitized health checks.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
import requests
from telegram import Update

# Ensure workspace root is in path
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Personal_Brand.config.settings import TELEGRAM_BOT_TOKEN
from Personal_Brand.core import cloud_memory
from Personal_Brand.core.tenant_store import PLAN_CATALOG, get_plan_spec, tenant_store
from Personal_Brand.hitl.onboarding_bot import create_bot_app
from Personal_Brand.publishers.media_host import verify_signed_media_request

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("personal_brand.webhook_server")

TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "")
BILLING_WEBHOOK_SECRET = os.getenv("BILLING_WEBHOOK_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
BOT_PUBLIC_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "BrandCraftAIBot").lstrip("@")
BRANDCRAFT_HTML_PATH = ROOT / "brandcraft" / "index.html"
IS_CLOUD_RUN = bool(os.getenv("K_SERVICE"))
REQUIRE_WEBHOOK_SECRET = (
    os.getenv("WEBHOOK_REQUIRE_SECRET", "true" if IS_CLOUD_RUN else "false").lower() == "true"
)

ptb_app = create_bot_app()


def _verify_admin_key(x_admin_key: Optional[str]) -> None:
    """Rejects unauthenticated calls to admin management endpoints."""
    if not ADMIN_API_KEY:
        raise HTTPException(
            status_code=403,
            detail="Admin endpoints disabled (ADMIN_API_KEY not configured).",
        )
    if not x_admin_key or not hmac.compare_digest(x_admin_key, ADMIN_API_KEY):
        raise HTTPException(status_code=403, detail="Invalid admin key.")


def _verify_billing_auth(x_admin_key: Optional[str], x_billing_secret: Optional[str]) -> None:
    """Accepts either valid ADMIN_API_KEY or BILLING_WEBHOOK_SECRET in constant time."""
    if BILLING_WEBHOOK_SECRET and x_billing_secret and hmac.compare_digest(x_billing_secret, BILLING_WEBHOOK_SECRET):
        return
    if ADMIN_API_KEY and x_admin_key and hmac.compare_digest(x_admin_key, ADMIN_API_KEY):
        return
    raise HTTPException(status_code=403, detail="Unauthorized billing call.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initializes and manages python-telegram-bot application lifecycle."""
    logger.info("⚡ Waking up Personal Brand Webhook container...")
    cloud_memory.restore_all()
    await ptb_app.initialize()
    await ptb_app.start()
    yield
    logger.info("💤 Shutting down PTB application...")
    await ptb_app.stop()
    await ptb_app.shutdown()


app = FastAPI(
    title="Personal Brand Agent — Cloud Run Serverless Webhook",
    description="Multi-tenant hardened Telegram webhook service.",
    version="2.0.0",
    lifespan=lifespan,
)


@app.get("/")
async def root_endpoint(request: Request):
    """Serves BrandCraft landing page when accessed via `brandcraft.*` host, else sanitized health JSON."""
    host = (request.headers.get("host") or "").lower()
    if host.startswith("brandcraft.") and BRANDCRAFT_HTML_PATH.is_file():
        return HTMLResponse(content=BRANDCRAFT_HTML_PATH.read_text(encoding="utf-8"))
    return {
        "status": "healthy",
        "service": "personal-brand-agent",
        "version": "2.0.0",
    }


@app.get("/brandcraft")
@app.get("/brandcraft/")
async def brandcraft_landing():
    """Serves the BrandCraft AI landing page."""
    if not BRANDCRAFT_HTML_PATH.is_file():
        raise HTTPException(status_code=404, detail="Landing page not found.")
    return HTMLResponse(content=BRANDCRAFT_HTML_PATH.read_text(encoding="utf-8"))


@app.get("/health")
async def health_check():
    """Sanitized health check endpoint (exposes zero tenant/creator PII)."""
    return {
        "status": "healthy",
        "service": "personal-brand-agent",
        "version": "2.0.0",
    }


@app.post("/webhook/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(None),
):
    """
    Main webhook receiver: validates Telegram secret token in constant time,
    deserializes Update, and dispatches to tenant-isolated bot handlers.
    """
    if REQUIRE_WEBHOOK_SECRET and not TELEGRAM_WEBHOOK_SECRET:
        logger.error("TELEGRAM_WEBHOOK_SECRET is required in production but missing.")
        raise HTTPException(status_code=503, detail="Webhook secret not configured.")

    if TELEGRAM_WEBHOOK_SECRET:
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, TELEGRAM_WEBHOOK_SECRET
        ):
            logger.warning("Rejected webhook call with invalid secret token.")
            raise HTTPException(status_code=403, detail="Invalid Telegram secret token.")

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    update = Update.de_json(data, ptb_app.bot)
    if not update:
        raise HTTPException(status_code=400, detail="Could not parse Telegram Update.")

    await ptb_app.process_update(update)
    return {"status": "ok"}


@app.get("/media/signed")
async def serve_signed_media(
    path: str = Query(..., description="Relative media path inside output or tenant output"),
    exp: int = Query(..., description="Unix expiry timestamp"),
    sig: str = Query(..., description="HMAC-SHA256 hex signature"),
):
    """Serves HMAC-signed, time-limited generated media files for Meta Graph API ingestion."""
    resolved = verify_signed_media_request(path, exp, sig)
    if resolved is None:
        raise HTTPException(status_code=403, detail="Invalid or expired signed media URL.")
    return FileResponse(path=str(resolved))


@app.post("/api/set-webhook")
async def set_telegram_webhook(
    webhook_url: str = Query(..., description="Full Cloud Run public HTTPS URL including /webhook/telegram"),
    secret_token: Optional[str] = Query(None, description="Optional secret token for verification"),
    x_admin_key: Optional[str] = Header(None),
):
    """Admin-only endpoint to configure Telegram webhook destination."""
    _verify_admin_key(x_admin_key)

    token = TELEGRAM_BOT_TOKEN
    if not token:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN not configured.")

    secret = secret_token or TELEGRAM_WEBHOOK_SECRET
    params = {"url": webhook_url, "drop_pending_updates": False}
    if secret:
        params["secret_token"] = secret

    res = requests.post(f"https://api.telegram.org/bot{token}/setWebhook", json=params, timeout=10)
    return {"telegram_response": res.json(), "configured_url": webhook_url}


@app.post("/api/delete-webhook")
async def delete_telegram_webhook(x_admin_key: Optional[str] = Header(None)):
    """Admin-only endpoint to remove webhook."""
    _verify_admin_key(x_admin_key)
    token = TELEGRAM_BOT_TOKEN
    res = requests.post(f"https://api.telegram.org/bot{token}/deleteWebhook", timeout=10)
    return res.json()


@app.post("/api/billing/issue-key")
async def billing_issue_key(
    plan: str = Query("creator", description="Plan tier: trial, creator, pro, agency"),
    duration_days: Optional[int] = Query(None, description="Override validity in days"),
    created_by: str = Query("web_checkout", description="Issuer identifier"),
    x_admin_key: Optional[str] = Header(None),
    x_billing_secret: Optional[str] = Header(None),
):
    """Issues a single-use tiered activation key and 1-tap Telegram deep-link after web payment."""
    _verify_billing_auth(x_admin_key, x_billing_secret)
    clean_plan = plan.strip().lower()
    if clean_plan not in PLAN_CATALOG:
        raise HTTPException(status_code=400, detail=f"Unknown plan '{plan}'.")
    spec = get_plan_spec(clean_plan)
    days = int(duration_days if duration_days is not None else spec["duration_days"])
    code = tenant_store.generate_license_key(created_by=created_by, plan=clean_plan, duration_days=days)
    return {
        "code": code,
        "plan": clean_plan,
        "max_brands": spec["max_brands"],
        "daily_limit": spec["daily_limit"],
        "duration_days": days,
        "activate_url": f"https://t.me/{BOT_PUBLIC_USERNAME}?start={code}",
    }


@app.post("/api/billing/razorpay-webhook")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: Optional[str] = Header(None),
):
    """Handles verified Razorpay payment/subscription webhooks and activates subscribers automatically."""
    if not RAZORPAY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="RAZORPAY_WEBHOOK_SECRET not configured.")
    raw_body = await request.body()
    expected_sig = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not x_razorpay_signature or not hmac.compare_digest(x_razorpay_signature, expected_sig):
        raise HTTPException(status_code=403, detail="Invalid Razorpay signature.")

    try:
        event_data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    event_name = event_data.get("event", "")
    if event_name not in ("payment.captured", "subscription.charged", "order.paid"):
        return {"status": "ignored", "event": event_name}

    payload = event_data.get("payload", {})
    entity = (
        (payload.get("payment") or {}).get("entity")
        or (payload.get("subscription") or {}).get("entity")
        or {}
    )
    notes = entity.get("notes") or {}
    tg_uid = str(notes.get("telegram_user_id") or "").strip()
    plan = str(notes.get("plan") or "creator").strip().lower()
    if plan not in PLAN_CATALOG:
        plan = "creator"
    spec = get_plan_spec(plan)

    if tg_uid:
        tenant_store.approve_user(
            tg_uid,
            plan=plan,
            max_brands=spec["max_brands"],
            daily_limit=spec["daily_limit"],
            duration_days=spec["duration_days"],
        )
        return {"status": "activated", "telegram_user_id": tg_uid, "plan": plan}

    code = tenant_store.generate_license_key(created_by="razorpay", plan=plan)
    return {
        "status": "key_issued",
        "code": code,
        "plan": plan,
        "activate_url": f"https://t.me/{BOT_PUBLIC_USERNAME}?start={code}",
    }
