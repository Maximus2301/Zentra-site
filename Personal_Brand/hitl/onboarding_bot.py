"""
Multi-Tenant, Multi-Account Telegram Personal Brand Studio.
Security & SaaS Pilot Features:
- Strict tenant isolation keyed by immutable Telegram User ID (`update.effective_user.id`)
- Subscription gating (`/register <user_id>`, `/activate <key>`, admin `/gen_key`, 1-tap approval)
- Multi-Instagram-Account switcher (`/brands` -> create & switch between multiple brand personas)
- Per-tenant daily generation rate limiting
- All 4 Instagram formats (Status, Static Graphic/Photo Overlay, Carousel, 9:16 Kinetic Reel)
- SEO + AEO + Meta Reach optimization (`/bio_seo`, 5-axis Critic, AEO export)
- Grounded zero-cost Q&A advisor (`/ask` & `[Answer as Question]`)
"""
from __future__ import annotations

import html
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LabeledPrice,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from ..config.settings import (
    BrandSettings,
    OUTPUT_DIR,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
)
from ..core import cloud_memory
from ..core.assistant import answer_user_query
from ..core.ideator import generate_content_overview, load_angle_from_cache
from ..core.llm_client import LLMNotConfiguredError, call_structured_llm
from ..core.pipeline import build_and_render_post
from ..core.search_intel import optimize_instagram_bio
from ..core.tenant_store import PLAN_CATALOG, get_plan_spec, tenant_store
from ..core.voice_processor import extract_voice_dna, transcribe_voice_note
from ..publishers import (
    InstagramCredentials,
    InstagramPublisher,
    LinkedInCredentials,
    LinkedInPublisher,
    load_brand_credentials,
    mask_secret,
    publish_item,
    save_brand_credentials,
)
from .queue_manager import PostStatus, QueueManager, QueuedItem
from .telegram_gate import format_review_card_text

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("personal_brand.bot")

# Onboarding Conversation States (zero-jargon, button-first flow)
(
    STATE_NAME,
    STATE_HANDLE,
    STATE_AVATAR,
    STATE_TOPIC_MAGIC,
    STATE_GOAL,
    STATE_VOICE_STYLE,
) = range(6)

# Granular Edit & Brand Creation States
(
    EDIT_NAME,
    EDIT_AVATAR,
    EDIT_AUDIENCE,
    EDIT_BIO,
    EDIT_VOICE,
    EDIT_PILLARS,
    EDIT_VIRALITY,
    EDIT_SOCIALS,
    EDIT_ACCENT,
    EDIT_CAPTION,
    ADD_BRAND,
    CONNECT_IG,
    CONNECT_LI,
) = range(10, 23)

ASK_MODE = 30
ENTER_ACCESS_KEY = 31


class AutoBrandBlueprint(BaseModel):
    genre: str = Field(..., description="Short 2-4 word niche label, e.g. 'Fitness Coaching'")
    primary_audience: str = Field(..., description="Who they help in plain English, under 12 words")
    tagline: str = Field(..., description="Short punchy 4-8 word tagline")
    bio: str = Field(..., description="Clear 1-2 sentence social bio under 140 chars")
    pillars: List[str] = Field(..., description="Exactly 3 concise content pillar names")


VIBE_PRESETS = {
    "bold": {
        "label": "Bold & Direct",
        "archetype": "Bold Contrarian Creator",
        "cadence": "Short punchy sentences, strong hooks, zero fluff",
        "perspective": "Direct first-person mentor",
        "attributes": ["bold", "direct", "high-conviction", "action-oriented"],
    },
    "warm": {
        "label": "Warm & Friendly",
        "archetype": "Relatable Guide & Storyteller",
        "cadence": "Conversational, encouraging, easy-to-read everyday language",
        "perspective": "Warm peer-to-peer guide",
        "attributes": ["warm", "empathetic", "relatable", "encouraging"],
    },
    "expert": {
        "label": "Calm Expert",
        "archetype": "Trusted Subject-Matter Authority",
        "cadence": "Clear, structured, evidence-led explanations without jargon",
        "perspective": "Calm authoritative educator",
        "attributes": ["clear", "trustworthy", "educational", "calm"],
    },
    "punchy": {
        "label": "Short & Punchy",
        "archetype": "Fast-Paced Tactical Creator",
        "cadence": "Crisp 1-line takeaways, checklists, and practical frameworks",
        "perspective": "Practical builder sharing takeaways",
        "attributes": ["crisp", "tactical", "fast-paced", "practical"],
    },
}


def _auto_build_brand_blueprint(description: str, name: str) -> AutoBrandBlueprint:
    """Derives niche, audience, tagline, bio, and 3 content pillars from one plain sentence."""
    clean = (description or "").strip()
    try:
        return call_structured_llm(
            prompt=(
                f"Creator Name: {name}\n"
                f"What they do (plain words): {clean}\n\n"
                "Generate a clean, non-jargon social brand blueprint with genre, primary_audience, "
                "tagline, bio (<=140 chars), and 3 concise content pillars."
            ),
            system_instruction="You turn a creator's 1-sentence description into a clear, approachable personal brand profile.",
            response_schema=AutoBrandBlueprint,
            temperature=0.5,
        )
    except Exception:
        short_niche = clean[:40].strip(" .") or "Personal Growth & Insights"
        return AutoBrandBlueprint(
            genre=short_niche,
            primary_audience=f"People who want simple, practical guidance on {short_niche.lower()}",
            tagline=f"Simple insights on {short_niche}",
            bio=f"{name} — sharing clear, practical tips on {short_niche[:70]}.",
            pillars=[
                f"{short_niche[:24]} Basics",
                "Common Mistakes & Myths",
                "Step-by-Step Tips",
            ],
        )

THOUGHTS_CACHE_DIR = OUTPUT_DIR / "thoughts_cache"
THOUGHTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ── Tenant Context & Subscription Gate Helpers ────────────────────────────────

def _get_uid(update: Update) -> str:
    """Returns Telegram's guaranteed immutable numeric user ID (or chat ID fallback)."""
    if update.effective_user:
        return str(update.effective_user.id)
    if update.effective_chat:
        return str(update.effective_chat.id)
    return "anonymous"


def _tenant_ctx(update: Update) -> Tuple[str, str, BrandSettings, Path, QueueManager]:
    """Resolves isolated (tenant_id, brand_slug, BrandSettings, brand_dir, QueueManager)."""
    uid = _get_uid(update)
    slug = tenant_store.get_active_brand_slug(uid)
    brand_dir = tenant_store.get_brand_dir(uid, slug)
    brand_settings = tenant_store.get_brand_settings(uid, slug)
    qm = QueueManager(base_output_dir=brand_dir / "output")
    return uid, slug, brand_settings, brand_dir, qm


async def _require_active_subscriber(update: Update) -> bool:
    """Blocks unsubscribed users with a 1-tap, zero-jargon welcome & access gate."""
    uid = _get_uid(update)
    active, status = tenant_store.is_active_subscriber(uid)
    if active:
        return True

    target = update.callback_query.message if update.callback_query else update.message
    if not target:
        return False

    if status == "pending_approval":
        msg = (
            f"⏳ <b>Almost In! Waiting for Approval</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Your request has been sent. You'll receive a message right here as soon as your free trial is unlocked!\n\n"
            f"<i>Already received an invite code? Tap below:</i>"
        )
        kb = [[InlineKeyboardButton("🔑 Enter Invite Code", callback_data="access:enter_key")]]
    elif status in ("suspended", "expired"):
        msg = (
            f"🔒 <b>Plan {html.escape(status.title())}</b>\n"
            f"Renew instantly with Telegram Stars or enter a license code:"
        )
        kb = [
            [InlineKeyboardButton("⭐ Subscribe / Renew with Stars", callback_data="action:plan_public")],
            [InlineKeyboardButton("🔑 Enter Renewal Code", callback_data="access:enter_key")],
        ]
    else:
        msg = (
            f"👋 <b>Welcome to BrandCraft AI!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Turn any <b>10-second voice note</b> or <b>1-line thought</b> into ready-to-post "
            f"<b>Instagram Carousels, Reels &amp; LinkedIn posts</b>.\n\n"
            f"<i>No design skills or complicated setup needed.</i>\n\n"
            f"👇 <b>Tap a button below to start:</b>"
        )
        kb = [
            [InlineKeyboardButton("🎁 Start 7-Day Free Trial (Instant)", callback_data="access:trial")],
            [InlineKeyboardButton("⭐ Subscribe Now (Telegram Stars)", callback_data="action:plan_public")],
            [InlineKeyboardButton("🔑 I Have an Invite Code", callback_data="access:enter_key")],
            [InlineKeyboardButton("❓ How It Works (10s)", callback_data="access:how")],
        ]
    await target.reply_html(msg, reply_markup=InlineKeyboardMarkup(kb))
    return False


async def _consume_quota_or_notify(update: Update, message) -> bool:
    """Enforces daily per-tenant rate limit to protect shared API quotas."""
    uid = _get_uid(update)
    ok, used, limit = tenant_store.check_and_consume_quota(uid)
    if not ok:
        await message.reply_html(
            f"⏱️ <b>Daily Quota Reached ({used}/{limit} posts today)</b>\n"
            f"Your quota resets automatically at 00:00 UTC — or upgrade anytime for higher daily limits:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⭐ Upgrade Plan", callback_data="action:plan")]
            ]),
        )
        return False
    return True


def _save_thought_cache(
    tenant_id: str,
    thought: str,
    photo_path: Optional[str] = None,
    audio_path: Optional[str] = None,
) -> str:
    uid = uuid.uuid4().hex[:8]
    payload = {
        "uid": uid,
        "tenant_id": str(tenant_id),
        "thought": thought,
        "photo_path": photo_path,
        "audio_path": audio_path,
    }
    cache_path = THOUGHTS_CACHE_DIR / f"{uid}.json"
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    cloud_memory.sync_file(cache_path)
    return uid


def _load_thought_cache(uid: str, expected_tenant_id: str) -> Optional[dict]:
    safe_uid = "".join(c for c in uid if c.isalnum())
    path = THOUGHTS_CACHE_DIR / f"{safe_uid}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("tenant_id") != str(expected_tenant_id):
        return None
    return data


def _process_avatar_image(source_path: Path, dest_path: Path) -> bool:
    """Crops and saves image into a circular 400x400 brand avatar PNG."""
    try:
        img = Image.open(source_path).convert("RGBA")
        w, h = img.size
        min_dim = min(w, h)
        left = (w - min_dim) // 2
        top = (h - min_dim) // 2
        img = img.crop((left, top, left + min_dim, top + min_dim))
        img = img.resize((400, 400), Image.Resampling.LANCZOS)

        mask = Image.new("L", (400, 400), 0)
        draw = ImageDraw.Draw(mask)
        draw.ellipse((0, 0, 400, 400), fill=255)

        circle_img = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
        circle_img.paste(img, (0, 0), mask=mask)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        circle_img.save(dest_path, "PNG")
        cloud_memory.sync_file(dest_path)
        return True
    except Exception as e:
        logger.error(f"Error processing avatar image: {e}")
        return False


def _get_edit_keyboard() -> InlineKeyboardMarkup:
    keyboard = [
        [
            InlineKeyboardButton("✏️ Name & Handle", callback_data="edit_start:name"),
            InlineKeyboardButton("📸 Update Photo", callback_data="edit_start:avatar"),
        ],
        [
            InlineKeyboardButton("🎯 Genre & Audience", callback_data="edit_start:audience"),
            InlineKeyboardButton("📝 Tagline & Bio", callback_data="edit_start:bio"),
        ],
        [
            InlineKeyboardButton("🎙️ Voice DNA", callback_data="edit_start:voice"),
            InlineKeyboardButton("🏛️ Edit Pillars", callback_data="edit_start:pillars"),
        ],
        [
            InlineKeyboardButton("🔥 Virality Goal", callback_data="edit_start:virality"),
            InlineKeyboardButton("🌐 Edit Socials", callback_data="edit_start:socials"),
        ],
        [
            InlineKeyboardButton("🎨 Change Theme", callback_data="action:theme"),
            InlineKeyboardButton("🔍 Optimize Bio SEO", callback_data="action:bio_seo"),
        ],
        [
            InlineKeyboardButton("🏷️ Switch Brand", callback_data="action:brands"),
            InlineKeyboardButton("🔗 Connect & Publish", callback_data="action:connect"),
        ],
        [InlineKeyboardButton("🚀 Content Roadmap", callback_data="action:overview")],
    ]
    return InlineKeyboardMarkup(keyboard)


async def _dispatch_item_to_chat(message, item: QueuedItem) -> None:
    """Sends rendered video/image/album + interactive review card."""
    if item.format_type == "reel" and item.video_path and Path(item.video_path).exists():
        with open(item.video_path, "rb") as vf:
            await message.reply_video(
                video=vf,
                caption=f"🎬 <b>{html.escape(item.topic)}</b>\n\n<i>Audio vibe: {html.escape(item.meta.get('audio_vibe', 'Minimal beat'))}</i>",
                parse_mode="HTML",
                supports_streaming=True,
            )
    else:
        rendered_paths = [Path(p) for p in item.slide_paths if Path(p).exists()]
        if len(rendered_paths) == 1:
            with open(rendered_paths[0], "rb") as ph:
                await message.reply_photo(photo=ph)
        elif len(rendered_paths) > 1:
            media_group = []
            handles = []
            for p in rendered_paths[:10]:
                fh = open(p, "rb")
                handles.append(fh)
                media_group.append(InputMediaPhoto(media=fh))
            try:
                await message.reply_media_group(media=media_group)
            finally:
                for fh in handles:
                    fh.close()

    review_text = format_review_card_text(item)
    card_keyboard = [
        [InlineKeyboardButton("🚀 Approve & Queue", callback_data=f"approve:{item.id}")],
        [
            InlineKeyboardButton("🔄 Alternate Hook", callback_data=f"regen:{item.id}"),
            InlineKeyboardButton("✏️ Edit Caption", callback_data=f"edit_cap:{item.id}"),
        ],
        [InlineKeyboardButton("❌ Reject", callback_data=f"reject:{item.id}")],
    ]
    await message.reply_html(review_text, reply_markup=InlineKeyboardMarkup(card_keyboard))


def _format_llm_error_message(err: Exception) -> str:
    return (
        "⚠️ <b>AI Provider Temporarily Unavailable</b>\n\n"
        f"<code>{html.escape(str(err)[:300])}</code>"
    )


# ── Subscription, Licensing & Multi-Brand Commands ────────────────────────────

async def _notify_admin_of_request(context: ContextTypes.DEFAULT_TYPE, uid: str, custom_id: str, tg_user: str) -> None:
    if not TELEGRAM_CHAT_ID:
        return
    try:
        admin_msg = (
            f"🆕 <b>NEW PILOT SUBSCRIPTION REQUEST</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"• User ID: <code>{html.escape(custom_id)}</code>\n"
            f"• Telegram ID: <code>{html.escape(uid)}</code>\n"
            f"• Username: @{html.escape(tg_user or 'none')}"
        )
        kb = [[
            InlineKeyboardButton("✅ Approve 30d Pilot", callback_data=f"admin_approve:{uid}"),
            InlineKeyboardButton("❌ Deny", callback_data=f"admin_deny:{uid}"),
        ]]
        await context.bot.send_message(
            chat_id=TELEGRAM_CHAT_ID,
            text=admin_msg,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )
    except Exception as e:
        logger.warning(f"Could not notify admin of registration: {e}")


async def access_enter_key_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts simple 1-step invite code entry without requiring /activate command."""
    query = update.callback_query
    await query.answer()
    await query.message.reply_html(
        "🔑 <b>Paste Your Invite Code</b>\n"
        "Just send your code right here (example: <code>PILOT-A1B2-C3D4</code>).\n\n"
        "<i>Tap /cancel anytime to go back.</i>"
    )
    return ENTER_ACCESS_KEY


async def access_enter_key_submit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Redeems an invite/license key pasted directly by a new user."""
    uid = _get_uid(update)
    tg_user = update.effective_user.username if update.effective_user else ""
    code = (update.message.text or "").strip()
    ok, msg = tenant_store.redeem_license_key(code, uid, telegram_username=tg_user or "")
    if ok:
        await update.message.reply_html(
            f"🎉 <b>You're In!</b>\n{html.escape(msg)}\n\n"
            f"Tap below for a quick <b>45-second setup</b> so posts match your voice:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]
            ]),
        )
        return ConversationHandler.END

    await update.message.reply_html(
        f"❌ {html.escape(msg)}\n\nPlease double-check and paste your code again (or tap /cancel):",
    )
    return ENTER_ACCESS_KEY


async def cmd_register(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allows a new user to create a User ID linked to their Telegram ID for pilot approval."""
    uid = _get_uid(update)
    tg_user = update.effective_user.username if update.effective_user else ""
    first_name = update.effective_user.first_name if update.effective_user else "creator"
    desired_id = " ".join(context.args).strip() if getattr(context, "args", None) else ""

    if not desired_id:
        base = (tg_user or first_name or "user").lower()
        clean_base = "".join(c if c.isalnum() else "_" for c in base).strip("_")[:16] or "user"
        desired_id = f"{clean_base}_{uid[-4:]}"

    ok, result = tenant_store.register_pending_user(uid, desired_id, telegram_username=tg_user or "")
    if not ok:
        await update.message.reply_html(f"⚠️ {html.escape(result)}")
        return

    active, _ = tenant_store.is_active_subscriber(uid)
    if active:
        await update.message.reply_html(f"✅ {html.escape(result)}")
        return

    await update.message.reply_html(
        f"✅ <b>Access Request Sent!</b>\n"
        f"• Your ID: <code>{html.escape(result)}</code>\n\n"
        f"⏳ You'll get a message right here as soon as you're approved!",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 Have an Invite Code?", callback_data="access:enter_key")]
        ]),
    )
    await _notify_admin_of_request(context, uid, result, tg_user or "")


async def cmd_activate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Activates a subscriber account with a single-use license key."""
    uid = _get_uid(update)
    tg_user = update.effective_user.username if update.effective_user else ""
    code = " ".join(context.args).strip() if getattr(context, "args", None) else ""
    if not code:
        await update.message.reply_html("🔑 Paste your code after /activate, e.g. <code>/activate PILOT-XXXX-XXXX</code>")
        return

    ok, msg = tenant_store.redeem_license_key(code, uid, telegram_username=tg_user or "")
    if ok:
        await update.message.reply_html(
            f"🎉 <b>You're In!</b>\n{html.escape(msg)}\n\nTap below for your quick <b>45-second setup</b>:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]
            ]),
        )
    else:
        await update.message.reply_html(f"❌ {html.escape(msg)}")


async def cmd_gen_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only command to mint single-use tiered activation keys (`/gen_key [plan] [days]`)."""
    uid = _get_uid(update)
    if not tenant_store.is_admin(uid):
        await update.message.reply_html("🔒 Admin access only.")
        return

    plan = "pro"
    days: Optional[int] = None
    for arg in (getattr(context, "args", None) or []):
        low = arg.strip().lower()
        if low in PLAN_CATALOG:
            plan = low
        else:
            try:
                days = max(1, min(365, int(low)))
            except ValueError:
                pass

    spec = get_plan_spec(plan)
    resolved_days = days if days is not None else int(spec["duration_days"])
    code = tenant_store.generate_license_key(created_by=uid, plan=plan, duration_days=resolved_days)
    bot_user = os.getenv("TELEGRAM_BOT_USERNAME", "BrandCraftAIBot").lstrip("@")
    deep_link = f"https://t.me/{bot_user}?start={code}"
    await update.message.reply_html(
        f"🎟️ <b>New {html.escape(spec['label'])} Key ({resolved_days} days)</b>\n"
        f"• Limits: {spec['max_brands']} brand(s), {spec['daily_limit']} posts/day\n"
        f"• Code: <code>{code}</code>\n\n"
        f"<b>1-Tap Activate Link:</b>\n{html.escape(deep_link)}\n"
        f"<i>Or run:</i> <code>/activate {code}</code>"
    )


async def _send_stars_invoice(chat_id: str | int, tier: str, bot) -> None:
    """Dispatches a Telegram Stars (`XTR`) invoice for a 30-day subscription tier."""
    clean_tier = (tier or "creator").strip().lower()
    if clean_tier not in ("creator", "pro", "agency"):
        clean_tier = "creator"
    spec = get_plan_spec(clean_tier)
    stars = int(spec["stars"])
    await bot.send_invoice(
        chat_id=chat_id,
        title=f"BrandCraft AI — {spec['label']} (30 Days)",
        description=(
            f"Unlock {spec['max_brands']} brand(s), {spec['daily_limit']} AI posts/day "
            f"(Carousels, Reels, Static & Status Cards) + Instagram & LinkedIn auto-publishing."
        ),
        payload=f"sub:{clean_tier}:{chat_id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(f"{spec['label']} Monthly Access", stars)],
    )


async def cmd_plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays subscription status, remaining daily quota, and Telegram Stars / Web upgrade options."""
    uid = _get_uid(update)
    q = tenant_store.get_quota_status(uid)
    target = update.callback_query.message if update.callback_query else update.message
    days_text = f"{q['days_left']} day(s) left" if q["days_left"] is not None else "No expiry"

    text = (
        f"💎 <b>YOUR PLAN &amp; LIMITS</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Plan:</b> {html.escape(str(q['label']))} (<code>{html.escape(str(q['status']))}</code>)\n"
        f"• <b>Posts Today:</b> {q['daily_used']} / {q['daily_limit']} (<i>{q['remaining_today']} left</i>)\n"
        f"• <b>Brands:</b> {q['brands_used']} / {q['max_brands']}\n"
        f"• <b>Validity:</b> {html.escape(days_text)}\n\n"
        f"<b>Upgrade anytime (30 days):</b>\n"
        f"• <b>Creator</b> — 1 brand, 5 posts/day (⭐ 850 Stars or ₹499 / $12)\n"
        f"• <b>Pro</b> — 3 brands, 15 posts/day (⭐ 1,699 Stars or ₹1,299 / $24)\n"
        f"• <b>Agency</b> — 10 brands, 40 posts/day (⭐ 3,999 Stars or ₹3,999 / $59)"
    )
    kb = [
        [InlineKeyboardButton("⭐ Subscribe Creator — 850 Stars", callback_data="buy_stars:creator")],
        [InlineKeyboardButton("⭐ Subscribe Pro — 1,699 Stars", callback_data="buy_stars:pro")],
        [InlineKeyboardButton("⭐ Subscribe Agency — 3,999 Stars", callback_data="buy_stars:agency")],
        [InlineKeyboardButton("🌐 Web Checkout (UPI / Card)", url="https://zentraai.in/brandcraft/#pricing")],
        [InlineKeyboardButton("🔑 Enter License Key", callback_data="access:enter_key")],
    ]
    await target.reply_html(text, reply_markup=InlineKeyboardMarkup(kb))


async def handle_pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Validates Telegram Stars checkout payload before Stars are deducted."""
    query = update.pre_checkout_query
    payload = (query.invoice_payload or "").strip()
    parts = payload.split(":")
    if len(parts) == 3 and parts[0] == "sub" and parts[1] in ("creator", "pro", "agency"):
        await query.answer(ok=True)
    else:
        await query.answer(ok=False, error_message="Invalid subscription plan payload.")


async def handle_successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Activates or extends the subscriber's paid tier immediately after Telegram Stars payment."""
    sp = update.message.successful_payment
    uid = _get_uid(update)
    payload = (sp.invoice_payload or "").strip()
    parts = payload.split(":")
    tier = parts[1] if len(parts) >= 2 and parts[1] in ("creator", "pro", "agency") else "creator"
    spec = get_plan_spec(tier)

    tenant_store.approve_user(
        uid,
        plan=tier,
        max_brands=spec["max_brands"],
        daily_limit=spec["daily_limit"],
        duration_days=spec["duration_days"],
    )
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    if brand_settings.is_configured:
        kb = [[InlineKeyboardButton("✨ Make a New Post", callback_data="action:overview")]]
        next_line = "Your studio is unlocked — send any thought or voice note anytime!"
    else:
        kb = [[InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]]
        next_line = "Tap below for your quick 45-second setup!"

    await update.message.reply_html(
        f"🎉 <b>Payment Confirmed! Welcome to {html.escape(spec['label'])}!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Brands:</b> Up to {spec['max_brands']}\n"
        f"• <b>Daily Limit:</b> {spec['daily_limit']} posts/day (30 days)\n\n"
        f"{next_line}",
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def cmd_brands(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lists all Instagram brands owned by this subscriber and lets them switch or add one."""
    if not await _require_active_subscriber(update):
        return

    uid, active_slug, _, _, _ = _tenant_ctx(update)
    brands = tenant_store.list_brands(uid)
    user = tenant_store.get_user(uid) or {}
    max_b = user.get("max_brands", 3)

    lines = [
        f"🏷️ <b>YOUR INSTAGRAM BRANDS ({len(brands)}/{max_b})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
    ]
    keyboard = []
    for b in brands:
        slug = b["brand_slug"]
        is_active = slug == active_slug
        marker = "🟢 " if is_active else "⚪ "
        handle_str = f" ({html.escape(b['ig_handle'])})" if b.get("ig_handle") else ""
        lines.append(f"{marker}<b>{html.escape(b['display_name'])}</b>{handle_str}")
        if not is_active:
            keyboard.append([
                InlineKeyboardButton(
                    f"Switch → {b['display_name']}",
                    callback_data=f"switch_brand:{slug}",
                )
            ])

    keyboard.append([InlineKeyboardButton("➕ Add New Instagram Brand", callback_data="edit_start:add_brand")])
    keyboard.append([InlineKeyboardButton("👤 View Active Persona", callback_data="action:profile")])

    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_html("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))


# ── Core Commands ─────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = _get_uid(update)
    tg_user = update.effective_user.username if update.effective_user else ""
    start_arg = (context.args[0].strip() if getattr(context, "args", None) else "")

    if start_arg:
        low_arg = start_arg.lower()
        if low_arg == "trial":
            ok, msg = tenant_store.start_free_trial(uid, telegram_username=tg_user or "")
            if ok:
                await update.message.reply_html(
                    f"🎁 <b>{html.escape(msg)}</b>\n\nTap below for your <b>45-second setup</b>:",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]
                    ]),
                )
                return
            await update.message.reply_html(f"ℹ️ {html.escape(msg)}")
            await cmd_plan(update, context)
            return

        if low_arg in ("plan_creator", "plan_pro", "plan_agency"):
            tier = low_arg.split("_", 1)[1]
            await _send_stars_invoice(uid, tier, context.bot)
            return

        if "-" in start_arg:
            ok, msg = tenant_store.redeem_license_key(start_arg, uid, telegram_username=tg_user or "")
            if ok:
                await update.message.reply_html(
                    f"🎉 <b>You're In!</b>\n{html.escape(msg)}\n\nTap below for your quick <b>45-second setup</b>:",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]
                    ]),
                )
                return
            await update.message.reply_html(f"❌ {html.escape(msg)}")

    if not await _require_active_subscriber(update):
        return

    uid, slug, brand_settings, _, _ = _tenant_ctx(update)
    user = tenant_store.get_user(uid) or {}

    if not brand_settings.is_configured:
        text = (
            f"👋 <b>Welcome to BrandCraft AI!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Let's set up your profile in <b>45 seconds</b> so every post sounds just like you.\n\n"
            f"<i>No tech skills needed — just answer 5 quick questions or tap buttons!</i>\n\n"
            f"👇 <b>Tap below to begin:</b>"
        )
        keyboard = [
            [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")],
            [
                InlineKeyboardButton("💎 Plan & Limits", callback_data="action:plan"),
                InlineKeyboardButton("💬 Ask a Question", callback_data="action:ask"),
            ],
            [InlineKeyboardButton("📖 How It Works", callback_data="action:help")],
        ]
    else:
        genre = brand_settings.creator.get("genre") or "General"
        audience = brand_settings.target_audience.get("primary_audience") or "Not specified"
        text = (
            f"👑 <b>Personal Brand Engine</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🟢 <b>Active Brand:</b> {html.escape(brand_settings.name)} (<code>{html.escape(brand_settings.handle)}</code>)\n"
            f"🎭 <b>Genre:</b> {html.escape(genre)}\n"
            f"👥 <b>Audience:</b> {html.escape(audience[:80])}\n"
            f"🎨 <b>Theme:</b> <code>{html.escape(str(brand_settings.theme.get('active_preset')))}</code>\n\n"
            f"<b>Create anytime:</b> Send a <b>text idea</b>, <b>voice note</b>, or <b>photo</b> right here!"
        )
        keyboard = [
            [
                InlineKeyboardButton("🎯 Viral Roadmap", callback_data="action:overview"),
                InlineKeyboardButton("👤 Brand Persona", callback_data="action:profile"),
            ],
            [
                InlineKeyboardButton("🏷️ Switch / Add Brand", callback_data="action:brands"),
                InlineKeyboardButton("💬 Ask AI Advisor", callback_data="action:ask"),
            ],
            [
                InlineKeyboardButton("🎨 Switch Theme", callback_data="action:theme"),
                InlineKeyboardButton("🔗 Connect & Publish", callback_data="action:connect"),
            ],
            [
                InlineKeyboardButton("💎 Plan & Limits", callback_data="action:plan"),
                InlineKeyboardButton("📖 Help & Guide", callback_data="action:help"),
            ],
        ]

    await update.message.reply_html(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return

    text = (
        f"📖 <b>BRANDCRAFT AI — COMMAND GUIDE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"<b>Core Commands:</b>\n"
        f"• <b>/start</b> — Home dashboard &amp; active brand status.\n"
        f"• <b>/plan</b> — Check daily quota, plan expiry &amp; upgrade.\n"
        f"• <b>/brands</b> — Create &amp; switch between multiple brands.\n"
        f"• <b>/setup</b> — 45-second Brand Persona &amp; Voice wizard.\n"
        f"• <b>/overview</b> (or <b>/ideas</b>) — Generate 4 customized angles (Status, Static, Carousel, Reel).\n"
        f"• <b>/profile</b> — View &amp; edit Persona DNA, Audience, Pillars &amp; Goal.\n"
        f"• <b>/bio_seo</b> — Optimize Instagram Display Name &amp; Bio for search.\n"
        f"• <b>/connect</b> — Connect Instagram &amp; LinkedIn for 1-tap auto-publishing.\n"
        f"• <b>/theme</b> — Choose from 6 visual presets or custom accent hex.\n"
        f"• <b>/ask [question]</b> — Ask anything about this tool or social growth.\n\n"
        f"<b>Create On-Demand:</b>\n"
        f"Send any <b>text idea</b>, <b>voice note</b>, or <b>photo</b> anytime!"
    )
    keyboard = [
        [
            InlineKeyboardButton("🎯 Viral Roadmap", callback_data="action:overview"),
            InlineKeyboardButton("🏷️ Switch Brand", callback_data="action:brands"),
        ],
        [
            InlineKeyboardButton("💬 Ask AI Advisor", callback_data="action:ask"),
            InlineKeyboardButton("⚙️ Run Setup", callback_data="action:start_setup"),
        ],
    ]
    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_html(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_connect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows per-brand Instagram & LinkedIn connection status and setup actions."""
    if not await _require_active_subscriber(update):
        return

    uid, slug, _, brand_dir, _ = _tenant_ctx(update)
    allow_env = tenant_store.is_admin(uid) and slug == "default"
    creds = load_brand_credentials(brand_dir=brand_dir, allow_env_fallback=allow_env)

    ig_status = (
        f"🟢 Connected (ID: <code>{html.escape(creds.instagram.business_account_id)}</code>"
        + (f" • @{html.escape(creds.instagram.username)}" if creds.instagram.username else "")
        + f" • Token: <code>{html.escape(mask_secret(creds.instagram.access_token))}</code>)"
        if creds.instagram.is_configured
        else "⚪ Not connected"
    )
    li_status = (
        f"🟢 Connected (URN: <code>{html.escape(creds.linkedin.author_urn)}</code>"
        + (f" • {html.escape(creds.linkedin.profile_name)}" if creds.linkedin.profile_name else "")
        + f" • Token: <code>{html.escape(mask_secret(creds.linkedin.access_token))}</code>)"
        if creds.linkedin.is_configured
        else "⚪ Not connected"
    )

    text = (
        f"🔗 <b>AUTO-PUBLISH CONNECTIONS</b> (<code>{html.escape(slug)}</code>)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>💡 Optional: You do NOT need to connect anything to create posts — you can always save images/videos straight from Telegram and post manually.</i>\n\n"
        f"📷 <b>Instagram Auto-Post:</b>\n{ig_status}\n\n"
        f"💼 <b>LinkedIn Auto-Post:</b>\n{li_status}\n\n"
        f"<i>Tap below to connect for 1-tap auto-publishing:</i>"
    )
    keyboard = [
        [
            InlineKeyboardButton("📷 Connect Instagram", callback_data="edit_start:connect_ig"),
            InlineKeyboardButton("💼 Connect LinkedIn", callback_data="edit_start:connect_li"),
        ],
        [
            InlineKeyboardButton("🔍 Test Connections", callback_data="connect_test"),
            InlineKeyboardButton("❓ Where to get keys?", callback_data="connect_help"),
        ],
    ]
    disc_row = []
    if creds.instagram.is_configured:
        disc_row.append(InlineKeyboardButton("🔌 Disconnect IG", callback_data="disconnect:instagram"))
    if creds.linkedin.is_configured:
        disc_row.append(InlineKeyboardButton("🔌 Disconnect LI", callback_data="disconnect:linkedin"))
    if disc_row:
        keyboard.append(disc_row)
    keyboard.append([InlineKeyboardButton("👤 Back to Profile", callback_data="action:profile")])

    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_html(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return

    uid, slug, brand_settings, brand_dir, _ = _tenant_ctx(update)
    target = update.callback_query.message if update.callback_query else update.message

    if not brand_settings.is_configured:
        keyboard = [[InlineKeyboardButton("🚀 Start Onboarding Wizard", callback_data="action:start_setup")]]
        await target.reply_html(
            f"⚠️ <i>Brand workspace '<code>{html.escape(slug)}</code>' is not configured yet. Tap below to run /setup!</i>",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    creator = brand_settings.creator
    audience = brand_settings.target_audience
    voice = brand_settings.voice
    virality = brand_settings.virality_strategy
    socials = creator.get("socials", {})
    social_text = "\n".join(
        f"  • {html.escape(k.capitalize())}: <code>{html.escape(str(v))}</code>" for k, v in socials.items()
    ) or "  • <i>None</i>"
    pillars_text = "\n".join(
        f"  • {html.escape(str(p.get('name')))}" for p in (brand_settings.pillars or [])
    ) or "  • <i>None</i>"

    card = (
        f"👤 <b>BRAND PERSONA DNA</b> (<code>{html.escape(slug)}</code>)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏷️ <b>Identity:</b> {html.escape(str(creator.get('name')))} (<code>{html.escape(str(creator.get('handle')))}</code>)\n"
        f"🎭 <b>Genre / Niche:</b> {html.escape(str(creator.get('genre') or 'Not set'))}\n"
        f"👥 <b>Target Audience:</b> {html.escape(str(audience.get('primary_audience') or 'Not set'))}\n"
        f"📌 <b>Tagline:</b> {html.escape(str(creator.get('tagline') or 'Not set'))}\n"
        f"📝 <b>Bio:</b> {html.escape(str(creator.get('bio') or 'Not set'))}\n\n"
        f"🎙️ <b>Voice DNA:</b>\n"
        f"• Archetype: {html.escape(str(voice.get('archetype') or 'Dynamic'))}\n"
        f"• Cadence: <i>{html.escape(str(voice.get('cadence') or voice.get('writing_style') or 'Direct'))}</i>\n"
        f"• Perspective: {html.escape(str(voice.get('perspective') or 'First-person'))}\n\n"
        f"🔥 <b>Virality Goal:</b> <code>{html.escape(str(virality.get('primary_goal', 'saves_and_shares')))}</code>\n"
        f"🏛️ <b>Pillars:</b>\n{pillars_text}\n\n"
        f"🌐 <b>Socials:</b>\n{social_text}\n"
        f"🎨 <b>Theme:</b> <code>{html.escape(str(brand_settings.theme.get('active_preset')))}</code>\n\n"
        f"<i>Tap below to edit any field:</i>"
    )

    rel_av = creator.get("avatar_path") or "assets/avatar.png"
    avatar_path = Path(rel_av) if Path(rel_av).is_absolute() else (brand_dir / rel_av)
    if avatar_path.exists():
        with open(avatar_path, "rb") as photo:
            await target.reply_photo(photo=photo, caption=card[:1024], parse_mode="HTML", reply_markup=_get_edit_keyboard())
    else:
        await target.reply_html(card, reply_markup=_get_edit_keyboard())


async def cmd_overview(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return

    uid, slug, brand_settings, _, _ = _tenant_ctx(update)
    target = update.callback_query.message if update.callback_query else update.message
    if not brand_settings.is_configured:
        await target.reply_html(
            "⚠️ Please configure this brand first via /setup so ideas match your niche and audience.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🚀 Start Setup", callback_data="action:start_setup")]]),
        )
        return

    if not await _consume_quota_or_notify(update, target):
        return

    msg = await target.reply_html("🧠 <i>Brainstorming SEO/AEO viral angles across Status, Static, Carousel &amp; Reels...</i>")
    try:
        roadmap = generate_content_overview(brand_settings, tenant_id=uid, brand_slug=slug)
    except LLMNotConfiguredError as e:
        await msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
        return
    except Exception as e:
        logger.exception("Overview ideation failed")
        await msg.edit_text(f"⚠️ Ideation failed: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")
        return

    text_parts = [
        f"📋 <b>CUSTOM VIRAL ROADMAP</b>\n"
        f"<i>{html.escape(roadmap.creator_handle)} • {html.escape(str(brand_settings.creator.get('genre') or 'Personal Brand'))}</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
    ]
    format_emojis = {"status": "💬", "static": "🖼️", "carousel": "📑", "reel": "🎬"}
    keyboard = []
    for angle in roadmap.angles:
        emo = format_emojis.get(angle.format, "⚡")
        kw_html = f" • 🔍 <code>{html.escape(angle.primary_search_keyword)}</code>" if angle.primary_search_keyword else ""
        text_parts.append(
            f"<b>#{angle.id}. {emo} {html.escape(angle.format_label)}</b>\n"
            f"🏷️ <i>{html.escape(angle.pillar)}</i>{kw_html}\n"
            f"⚡ <b>Hook:</b> \"{html.escape(angle.hook)}\"\n"
            f"📖 <b>Angle:</b> {html.escape(angle.angle_summary)}\n"
            f"🔥 <b>Why it works:</b> {html.escape(angle.why_it_works)}\n"
        )
        keyboard.append([
            InlineKeyboardButton(
                f"{emo} Generate {angle.format.upper()} #{angle.id}",
                callback_data=f"gen_angle:{angle.uid}",
            )
        ])

    keyboard.append([
        InlineKeyboardButton("🔄 Fresh Angles", callback_data="action:overview"),
        InlineKeyboardButton("👤 Edit Persona", callback_data="action:profile"),
    ])
    await msg.edit_text("\n".join(text_parts), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_theme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return

    _, _, brand_settings, _, _ = _tenant_ctx(update)
    curr = brand_settings.theme.get("active_preset", "clean_minimal")
    custom_acc = brand_settings.theme.get("custom_accent", "")
    text = (
        f"🎨 <b>SELECT YOUR VISUAL BRAND THEME</b>\n"
        f"Current: <code>{html.escape(str(curr))}</code>"
        + (f" (Accent: <code>{html.escape(str(custom_acc))}</code>)" if custom_acc else "")
        + "\n\n"
        "• <b>Clean Minimal:</b> Crisp white &amp; royal blue\n"
        "• <b>Warm Creator:</b> Cream &amp; terracotta\n"
        "• <b>Bold Viral:</b> High-contrast black &amp; yellow\n"
        "• <b>Dark Terminal:</b> Charcoal &amp; emerald/sky\n"
        "• <b>Editorial Luxury:</b> Obsidian &amp; amber gold\n"
        "• <b>Clinical Serene:</b> Trustworthy teal &amp; navy"
    )
    keyboard = [
        [
            InlineKeyboardButton("🤍 Clean Minimal", callback_data="set_theme:clean_minimal"),
            InlineKeyboardButton("🧡 Warm Creator", callback_data="set_theme:warm_creator"),
        ],
        [
            InlineKeyboardButton("⚡ Bold Viral", callback_data="set_theme:bold_viral"),
            InlineKeyboardButton("🌙 Dark Terminal", callback_data="set_theme:dark_terminal"),
        ],
        [
            InlineKeyboardButton("✨ Editorial Luxury", callback_data="set_theme:editorial_luxury"),
            InlineKeyboardButton("🩺 Clinical Serene", callback_data="set_theme:clinical_serene"),
        ],
        [
            InlineKeyboardButton("🎯 Custom Accent Hex", callback_data="edit_start:accent"),
            InlineKeyboardButton("👤 Profile", callback_data="action:profile"),
        ],
    ]
    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_html(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_connect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows per-brand Instagram & LinkedIn connection status and setup actions."""
    if not await _require_active_subscriber(update):
        return

    uid, slug, _, brand_dir, _ = _tenant_ctx(update)
    allow_env = tenant_store.is_admin(uid) and slug == "default"
    creds = load_brand_credentials(brand_dir=brand_dir, allow_env_fallback=allow_env)

    ig_status = (
        f"🟢 Connected (ID: <code>{html.escape(creds.instagram.business_account_id)}</code>"
        + (f" • @{html.escape(creds.instagram.username)}" if creds.instagram.username else "")
        + f" • Token: <code>{html.escape(mask_secret(creds.instagram.access_token))}</code>)"
        if creds.instagram.is_configured
        else "⚪ Not connected"
    )
    li_status = (
        f"🟢 Connected (URN: <code>{html.escape(creds.linkedin.author_urn)}</code>"
        + (f" • {html.escape(creds.linkedin.profile_name)}" if creds.linkedin.profile_name else "")
        + f" • Token: <code>{html.escape(mask_secret(creds.linkedin.access_token))}</code>)"
        if creds.linkedin.is_configured
        else "⚪ Not connected"
    )

    text = (
        f"🔗 <b>AUTO-PUBLISH CONNECTIONS</b> (<code>{html.escape(slug)}</code>)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>💡 Optional: You do NOT need to connect anything to create posts — you can always save images/videos straight from Telegram and post manually.</i>\n\n"
        f"📷 <b>Instagram Auto-Post:</b>\n{ig_status}\n\n"
        f"💼 <b>LinkedIn Auto-Post:</b>\n{li_status}\n\n"
        f"<i>Tap below to connect for 1-tap auto-publishing:</i>"
    )
    keyboard = [
        [
            InlineKeyboardButton("📷 Connect Instagram", callback_data="edit_start:connect_ig"),
            InlineKeyboardButton("💼 Connect LinkedIn", callback_data="edit_start:connect_li"),
        ],
        [
            InlineKeyboardButton("🔍 Test Connections", callback_data="connect_test"),
            InlineKeyboardButton("❓ Where to get keys?", callback_data="connect_help"),
        ],
    ]
    disc_row = []
    if creds.instagram.is_configured:
        disc_row.append(InlineKeyboardButton("🔌 Disconnect IG", callback_data="disconnect:instagram"))
    if creds.linkedin.is_configured:
        disc_row.append(InlineKeyboardButton("🔌 Disconnect LI", callback_data="disconnect:linkedin"))
    if disc_row:
        keyboard.append(disc_row)
    keyboard.append([InlineKeyboardButton("👤 Back to Profile", callback_data="action:profile")])

    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_html(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_bio_seo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return

    _, _, brand_settings, _, _ = _tenant_ctx(update)
    target = update.callback_query.message if update.callback_query else update.message
    if not brand_settings.is_configured:
        await target.reply_html("⚠️ Please run /setup first so I know your niche and audience.")
        return

    msg = await target.reply_html("🔍 <i>Optimizing your Instagram Display Name &amp; Bio for Search...</i>")
    try:
        opt = optimize_instagram_bio(brand_settings)
        kws = ", ".join(f"<code>{html.escape(k)}</code>" for k in opt.primary_search_keywords)
        text = (
            f"🔍 <b>INSTAGRAM BIO &amp; SEARCH SEO</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏷️ <b>Searchable Display Name</b> <i>(highest search weight!)</i>:\n"
            f"<code>{html.escape(opt.optimized_display_name)}</code>\n\n"
            f"📝 <b>Search-Rich Bio (&lt;=150 chars):</b>\n"
            f"<blockquote>{html.escape(opt.optimized_bio)}</blockquote>\n\n"
            f"🎯 <b>Target Rank Keywords:</b>\n{kws}\n\n"
            f"💡 <i>{html.escape(opt.why_this_ranks)}</i>"
        )
        await msg.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👤 Back to Profile", callback_data="action:profile")]]),
        )
    except LLMNotConfiguredError as e:
        await msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"⚠️ Bio SEO failed: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")


# ── Zero-Jargon Interactive Onboarding Wizard (Per-Tenant & Per-Brand) ────────

async def _send_handle_prompt(target_msg, name: str) -> int:
    clean_guess = "".join(c for c in name.lower() if c.isalnum()) or "creator"
    await target_msg.reply_html(
        f"✔ Nice to meet you, <b>{html.escape(name)}</b>!\n\n"
        f"📱 <b>Step 2 of 5 — Your Instagram Handle (Optional)</b>\n"
        f"Type your Instagram @username (example: <code>@{html.escape(clean_guess)}</code>)\n"
        f"<i>Don't have one handy? Just tap Skip below!</i>",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⏭️ Skip for Now", callback_data="onb:skip_handle")]
        ]),
    )
    return STATE_HANDLE


async def _send_avatar_prompt(target_msg, handle: str) -> int:
    label = f"<code>{html.escape(handle)}</code>" if handle else "<i>Skipped for now</i>"
    await target_msg.reply_html(
        f"✔ Handle: {label}\n\n"
        f"📸 <b>Step 3 of 5 — Your Profile Photo (Optional)</b>\n"
        f"Send a selfie or logo so your posts show your face at the top.\n"
        f"<i>Or tap Skip below!</i>",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⏭️ Skip Photo", callback_data="onb:skip_avatar")]
        ]),
    )
    return STATE_AVATAR


async def _send_topic_magic_prompt(target_msg) -> int:
    await target_msg.reply_html(
        f"💡 <b>Step 4 of 5 — What Do You Do?</b>\n"
        f"Tell me in <b>1 simple sentence</b> (or send a quick voice note!) what you do and who you help.\n\n"
        f"<i>Examples:</i>\n"
        f"• <i>\"I'm a fitness coach helping busy moms\"</i>\n"
        f"• <i>\"I'm an eye doctor sharing simple eye care tips\"</i>\n"
        f"• <i>\"I help small business owners save taxes\"</i>\n\n"
        f"<i>✨ I'll automatically write your bio &amp; content topics from this!</i>"
    )
    return STATE_TOPIC_MAGIC


async def _send_goal_prompt(target_msg, bp: AutoBrandBlueprint) -> int:
    pillars_preview = " • ".join(html.escape(p) for p in bp.pillars[:3])
    await target_msg.reply_html(
        f"✨ <b>Got it! Here's what I prepared for you:</b>\n"
        f"• <b>Topic:</b> {html.escape(bp.genre)}\n"
        f"• <b>Audience:</b> {html.escape(bp.primary_audience)}\n"
        f"• <b>3 Content Pillars:</b> {pillars_preview}\n\n"
        f"🎯 <b>Step 5 of 5 — What's your #1 goal right now?</b>\n"
        f"<i>Just tap one button:</i>",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📈 Grow Followers & Reach", callback_data="onb_goal:viral_reach")],
            [InlineKeyboardButton("💾 Get Saves & Shares", callback_data="onb_goal:saves_and_shares")],
            [InlineKeyboardButton("📩 Get Clients / DM Leads", callback_data="onb_goal:dm_leads")],
            [InlineKeyboardButton("💬 Spark Comments", callback_data="onb_goal:comments_and_debate")],
        ]),
    )
    return STATE_GOAL


async def _send_voice_vibe_prompt(target_msg) -> int:
    await target_msg.reply_html(
        f"🎙️ <b>Last Tap — How Should Your Posts Sound?</b>\n"
        f"Tap a style below <b>OR</b> send a 10-second voice note talking naturally:",
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔥 Bold & Direct", callback_data="onb_vibe:bold"),
                InlineKeyboardButton("😊 Warm & Friendly", callback_data="onb_vibe:warm"),
            ],
            [
                InlineKeyboardButton("🎓 Calm Expert", callback_data="onb_vibe:expert"),
                InlineKeyboardButton("⚡ Short & Punchy", callback_data="onb_vibe:punchy"),
            ],
        ]),
    )
    return STATE_VOICE_STYLE


async def _finalize_onboarding(target_msg, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    uid, slug, brand_settings, _, _ = _tenant_ctx(update)
    name = context.user_data.get("onboarding_name", "Creator")
    handle = context.user_data.get("onboarding_handle") or f"@{''.join(c for c in name.lower() if c.isalnum()) or 'creator'}"
    socials = {"instagram": handle} if context.user_data.get("onboarding_handle") else {}

    brand_settings.update_creator(
        name=name,
        handle=handle,
        avatar_path=context.user_data.get("onboarding_avatar", ""),
        genre=context.user_data.get("onboarding_genre", ""),
        tagline=context.user_data.get("onboarding_tagline", ""),
        bio=context.user_data.get("onboarding_bio", ""),
        socials=socials,
    )
    brand_settings.update_audience(primary_audience=context.user_data.get("onboarding_audience", ""))
    voice_dna = context.user_data.get("onboarding_voice_dna", {})
    brand_settings.update_voice(
        archetype=voice_dna.get("archetype", "Authentic Domain Creator"),
        tone_attributes=voice_dna.get("extracted_attributes", []),
        writing_style=context.user_data.get("onboarding_voice_style", "Authentic and clear"),
        cadence=voice_dna.get("cadence", "Conversational and engaging"),
        perspective=voice_dna.get("perspective", "First-person authentic voice"),
        sample_transcript=voice_dna.get("voice_sample_transcript", ""),
        vocabulary={
            "encouraged": voice_dna.get("encouraged_words", []),
            "forbidden": voice_dna.get("forbidden_words", []),
        },
    )
    brand_settings.update_pillars(context.user_data.get("onboarding_pillars", []))
    brand_settings.update_virality(primary_goal=context.user_data.get("onboarding_goal", "saves_and_shares"))
    tenant_store.sync_brand_metadata(uid, slug, name, handle)

    card = (
        f"🎉 <b>ALL SET! YOUR STUDIO IS READY!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Name:</b> {html.escape(name)} (<code>{html.escape(handle)}</code>)\n"
        f"• <b>Niche:</b> {html.escape(str(brand_settings.creator.get('genre')))}\n"
        f"• <b>Style:</b> {html.escape(str(brand_settings.voice.get('archetype')))}\n\n"
        f"💡 <b>How to create posts anytime:</b>\n"
        f"Just type ANY random thought or send a voice note right here — I'll turn it into Carousels, Reels &amp; Posts!\n\n"
        f"👇 <b>Or tap below to generate your first post right now:</b>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✨ Make My First Post Now!", callback_data="action:overview")],
        [
            InlineKeyboardButton("✏️ Edit Details", callback_data="action:profile"),
            InlineKeyboardButton("🔗 Auto-Publish (Optional)", callback_data="action:connect"),
        ],
    ])
    await target_msg.reply_html(card, reply_markup=kb)
    return ConversationHandler.END


async def onboarding_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return ConversationHandler.END

    tg_name = ""
    if update.effective_user:
        tg_name = " ".join(
            p for p in (update.effective_user.first_name or "", update.effective_user.last_name or "") if p
        ).strip()

    text = (
        f"🚀 <b>QUICK 45-SECOND SETUP (Step 1 of 5)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>What name should appear on your posts?</b>\n"
        f"<i>Just type your name or business name (e.g. Priya Sharma)</i>"
    )
    kb = (
        InlineKeyboardMarkup([[InlineKeyboardButton(f"✨ Use \"{tg_name}\"", callback_data="onb:use_tg_name")]])
        if tg_name
        else None
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_html(text, reply_markup=kb)
    else:
        await update.message.reply_html(text, reply_markup=kb)
    return STATE_NAME


async def onboarding_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        u = update.effective_user
        name = " ".join(p for p in (u.first_name or "", u.last_name or "") if p).strip() or "Creator"
        target_msg = update.callback_query.message
    else:
        name = (update.message.text or "").strip()
        if not name:
            await update.message.reply_html("⚠️ Just type any name (for example: <code>Priya Sharma</code>):")
            return STATE_NAME
        target_msg = update.message

    context.user_data["onboarding_name"] = name
    return await _send_handle_prompt(target_msg, name)


async def onboarding_handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        handle = ""
        target_msg = update.callback_query.message
    else:
        raw = (update.message.text or "").strip()
        if raw.lower() == "skip":
            handle = ""
        else:
            handle = raw.split()[0]
            if not handle.startswith("@"):
                handle = f"@{handle}"
        target_msg = update.message

    context.user_data["onboarding_handle"] = handle
    return await _send_avatar_prompt(target_msg, handle)


async def onboarding_avatar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, _, brand_dir, _ = _tenant_ctx(update)
    if update.callback_query:
        await update.callback_query.answer()
        context.user_data["onboarding_avatar"] = ""
        return await _send_topic_magic_prompt(update.callback_query.message)

    if update.message.text and update.message.text.lower().strip() == "skip":
        context.user_data["onboarding_avatar"] = ""
    else:
        if not update.message.photo:
            await update.message.reply_html(
                "📸 Send a photo from your gallery, or tap <b>Skip Photo</b> below:",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏭️ Skip Photo", callback_data="onb:skip_avatar")]]),
            )
            return STATE_AVATAR
        photo = update.message.photo[-1]
        file = await photo.get_file()
        temp_path = brand_dir / "assets" / "temp_avatar.jpg"
        await file.download_to_drive(temp_path)
        avatar_dest = brand_dir / "assets" / "avatar.png"
        success = _process_avatar_image(temp_path, avatar_dest)
        temp_path.unlink(missing_ok=True)
        if not success:
            await update.message.reply_html(
                "⚠️ Couldn't read that photo. Try another one or tap <b>Skip Photo</b>:",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏭️ Skip Photo", callback_data="onb:skip_avatar")]]),
            )
            return STATE_AVATAR
        context.user_data["onboarding_avatar"] = str(avatar_dest)

    return await _send_topic_magic_prompt(update.message)


async def onboarding_topic_magic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, _, brand_dir, _ = _tenant_ctx(update)
    if update.message.voice or update.message.audio:
        voice_obj = update.message.voice or update.message.audio
        file = await voice_obj.get_file()
        temp_audio = brand_dir / "assets" / "temp_topic.oga"
        await file.download_to_drive(temp_audio)
        status_msg = await update.message.reply_html("🎧 <i>Listening &amp; building your brand profile...</i>")
        try:
            description = transcribe_voice_note(temp_audio)
        except Exception:
            description = "Helpful tips and insights for my audience"
        finally:
            temp_audio.unlink(missing_ok=True)
    else:
        description = (update.message.text or "").strip()
        status_msg = await update.message.reply_html("✨ <i>Building your bio &amp; content pillars automatically...</i>")

    name = context.user_data.get("onboarding_name", "Creator")
    bp = _auto_build_brand_blueprint(description, name)
    context.user_data["onboarding_genre"] = bp.genre
    context.user_data["onboarding_audience"] = bp.primary_audience
    context.user_data["onboarding_tagline"] = bp.tagline
    context.user_data["onboarding_bio"] = bp.bio
    pillar_names = [p.strip() for p in bp.pillars if p.strip()][:3] or ["Core Insights", "Common Myths", "Actionable Tips"]
    context.user_data["onboarding_pillars"] = [
        {"id": f"pillar_{i+1}", "name": p, "weight": round(1.0 / len(pillar_names), 2)}
        for i, p in enumerate(pillar_names)
    ]
    await status_msg.delete()
    return await _send_goal_prompt(update.message, bp)


async def onboarding_goal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        goal = update.callback_query.data.split(":", 1)[1]
        target_msg = update.callback_query.message
    else:
        g = (update.message.text or "").lower()
        if "reach" in g or "grow" in g or "follow" in g:
            goal = "viral_reach"
        elif "lead" in g or "client" in g or "dm" in g:
            goal = "dm_leads"
        elif "comment" in g or "debate" in g:
            goal = "comments_and_debate"
        else:
            goal = "saves_and_shares"
        target_msg = update.message

    context.user_data["onboarding_goal"] = goal
    return await _send_voice_vibe_prompt(target_msg)


async def onboarding_voice_style(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, _, brand_dir, _ = _tenant_ctx(update)
    if update.callback_query:
        await update.callback_query.answer()
        vibe_key = update.callback_query.data.split(":", 1)[1]
        preset = VIBE_PRESETS.get(vibe_key, VIBE_PRESETS["warm"])
        context.user_data["onboarding_voice_dna"] = {
            "archetype": preset["archetype"],
            "cadence": preset["cadence"],
            "perspective": preset["perspective"],
            "extracted_attributes": preset["attributes"],
        }
        context.user_data["onboarding_voice_style"] = preset["cadence"]
        return await _finalize_onboarding(update.callback_query.message, update, context)

    if update.message.voice or update.message.audio:
        voice_obj = update.message.voice or update.message.audio
        file = await voice_obj.get_file()
        temp_audio = brand_dir / "assets" / "temp_voice.oga"
        await file.download_to_drive(temp_audio)
        status_msg = await update.message.reply_html("🎧 <i>Learning your natural speaking style...</i>")
        try:
            transcript = transcribe_voice_note(temp_audio)
            dna = extract_voice_dna(transcript)
            context.user_data["onboarding_voice_dna"] = dna
            context.user_data["onboarding_voice_style"] = dna["cadence"]
            await status_msg.delete()
        except Exception as e:
            logger.error(f"Voice transcription error: {e}")
            context.user_data["onboarding_voice_dna"] = {"archetype": "Authentic Creator", "cadence": "Conversational"}
            context.user_data["onboarding_voice_style"] = "Natural, authentic, engaging"
            await status_msg.delete()
        finally:
            temp_audio.unlink(missing_ok=True)
    else:
        voice_desc = (update.message.text or "").strip()
        dna = extract_voice_dna(voice_desc)
        context.user_data["onboarding_voice_dna"] = dna
        context.user_data["onboarding_voice_style"] = voice_desc

    return await _finalize_onboarding(update.message, update, context)


async def onboarding_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_html("❌ Cancelled.")
    return ConversationHandler.END


# ── Granular Edit & Brand Creation Conversations ──────────────────────────────

async def edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    action, param = query.data.split(":", 1)

    if action == "edit_cap":
        context.user_data["editing_caption_item_id"] = param
        await query.message.reply_html("✏️ <b>Send the new Instagram caption text:</b>")
        return EDIT_CAPTION

    prompts = {
        "name": ("✏️ <b>Send new Name and Handle:</b>\n<i>Format: Name | @handle</i>", EDIT_NAME),
        "avatar": ("📸 <b>Send a new Headshot / Photo:</b>", EDIT_AVATAR),
        "audience": ("🎯 <b>Send Genre &amp; Target Audience:</b>\n<i>Format: Genre | Target Audience</i>", EDIT_AUDIENCE),
        "bio": ("📝 <b>Send new Tagline and Bio:</b>\n<i>Format: Tagline | Bio</i>", EDIT_BIO),
        "voice": ("🎙️ <b>Send a voice note or paragraph to re-calibrate Voice DNA:</b>", EDIT_VOICE),
        "pillars": ("🏛️ <b>Send new Content Pillars (comma-separated):</b>", EDIT_PILLARS),
        "virality": ("🔥 <b>Send Virality Goal &amp; CTA Style:</b>\n<i>Format: goal | CTA or DM keyword</i>", EDIT_VIRALITY),
        "socials": ("🌐 <b>Send updated Social Handles:</b>", EDIT_SOCIALS),
        "accent": ("🎨 <b>Send a custom hex accent color:</b>\n<i>Example: #EC4899 (or 'clear')</i>", EDIT_ACCENT),
        "add_brand": ("🏷️ <b>Add New Instagram Brand</b>\n<i>Format: Brand Name | @ig_handle</i>\n<i>Example: FitWithPriya | @fitwithpriya</i>", ADD_BRAND),
        "connect_ig": (
            "📷 <b>Connect Instagram Graph API</b>\n"
            "<i>Send:</i> <code>IG_BUSINESS_ACCOUNT_ID | LONG_LIVED_ACCESS_TOKEN</code>\n"
            "<i>Tip: Find your IG Business ID in Meta Business Suite / Graph Explorer.</i>",
            CONNECT_IG,
        ),
        "connect_li": (
            "💼 <b>Connect LinkedIn Posts API</b>\n"
            "<i>Send:</i> <code>LINKEDIN_ACCESS_TOKEN</code>\n"
            "<i>(Or</i> <code>LINKEDIN_ACCESS_TOKEN | urn:li:organization:...</code> <i>for a Company Page)</i>",
            CONNECT_LI,
        ),
    }
    if param in prompts:
        msg, state = prompts[param]
        await query.message.reply_html(msg)
        return state
    return ConversationHandler.END


async def edit_handle_add_brand(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = _get_uid(update)
    raw = update.message.text.strip()
    if "|" in raw:
        bname, handle = [p.strip() for p in raw.split("|", 1)]
    else:
        bname, handle = raw, ""
    if handle and not handle.startswith("@"):
        handle = f"@{handle}"

    ok, slug, msg = tenant_store.create_brand(uid, bname, handle)
    if not ok:
        await update.message.reply_html(f"⚠️ {html.escape(msg)}")
        return ConversationHandler.END

    await update.message.reply_html(
        f"✅ <b>{html.escape(msg)}</b>\n\nTap /setup to configure this brand's Genre, Audience &amp; Voice DNA!",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🚀 Run Setup for New Brand", callback_data="action:start_setup")]]),
    )
    return ConversationHandler.END


async def edit_handle_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid, slug, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    if "|" in raw:
        name, handle = [p.strip() for p in raw.split("|", 1)]
    else:
        parts = raw.split()
        name = parts[0]
        handle = parts[1] if len(parts) > 1 else f"@{name.lower()}"
    if not handle.startswith("@"):
        handle = f"@{handle}"
    brand_settings.update_creator(name=name, handle=handle)
    tenant_store.sync_brand_metadata(uid, slug, name, handle)
    await update.message.reply_html(
        f"✔ Identity updated: <b>{html.escape(name)}</b> (<code>{html.escape(handle)}</code>)",
        reply_markup=_get_edit_keyboard(),
    )
    return ConversationHandler.END


async def edit_handle_avatar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, brand_dir, _ = _tenant_ctx(update)
    if not update.message.photo:
        await update.message.reply_html("⚠️ Please upload a photo.")
        return EDIT_AVATAR
    photo = update.message.photo[-1]
    file = await photo.get_file()
    temp_path = brand_dir / "assets" / "temp_avatar.jpg"
    await file.download_to_drive(temp_path)
    avatar_dest = brand_dir / "assets" / "avatar.png"
    success = _process_avatar_image(temp_path, avatar_dest)
    temp_path.unlink(missing_ok=True)
    if success:
        brand_settings.update_creator(avatar_path=str(avatar_dest))
        await update.message.reply_html("✔ <b>Headshot updated!</b>", reply_markup=_get_edit_keyboard())
        return ConversationHandler.END
    await update.message.reply_html("⚠️ Could not process image.")
    return EDIT_AVATAR


async def edit_handle_audience(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    if "|" in raw:
        genre, audience = [p.strip() for p in raw.split("|", 1)]
    else:
        genre, audience = raw, brand_settings.target_audience.get("primary_audience", "")
    brand_settings.update_creator(genre=genre)
    if audience:
        brand_settings.update_audience(primary_audience=audience)
    await update.message.reply_html(
        f"✔ Updated Genre: <b>{html.escape(genre)}</b>",
        reply_markup=_get_edit_keyboard(),
    )
    return ConversationHandler.END


async def edit_handle_bio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    if "|" in raw:
        tagline, bio = [p.strip() for p in raw.split("|", 1)]
    else:
        tagline, bio = raw, raw
    brand_settings.update_creator(tagline=tagline, bio=bio)
    await update.message.reply_html("✔ Tagline &amp; Bio updated.", reply_markup=_get_edit_keyboard())
    return ConversationHandler.END


async def edit_handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, brand_dir, _ = _tenant_ctx(update)
    if update.message.voice or update.message.audio:
        voice_obj = update.message.voice or update.message.audio
        file = await voice_obj.get_file()
        temp_audio = brand_dir / "assets" / "temp_voice.oga"
        await file.download_to_drive(temp_audio)
        status_msg = await update.message.reply_html("🎧 <i>Transcribing &amp; extracting Voice DNA...</i>")
        try:
            transcript = transcribe_voice_note(temp_audio)
            dna = extract_voice_dna(transcript)
            brand_settings.update_voice(
                archetype=dna.get("archetype", brand_settings.voice.get("archetype", "Creator")),
                tone_attributes=dna.get("extracted_attributes", []),
                writing_style=dna["cadence"],
                cadence=dna["cadence"],
                perspective=dna["perspective"],
                sample_transcript=transcript,
            )
            await status_msg.edit_text(f"✔ <b>Voice DNA Updated!</b>", parse_mode="HTML")
        finally:
            temp_audio.unlink(missing_ok=True)
    else:
        text = update.message.text.strip()
        dna = extract_voice_dna(text)
        brand_settings.update_voice(
            archetype=dna.get("archetype", brand_settings.voice.get("archetype", "Creator")),
            tone_attributes=dna.get("extracted_attributes", []),
            writing_style=text,
            cadence=dna["cadence"],
            perspective=dna["perspective"],
            sample_transcript=text,
        )
        await update.message.reply_html("✔ Voice DNA updated.")
    await update.message.reply_html("Profile saved.", reply_markup=_get_edit_keyboard())
    return ConversationHandler.END


async def edit_handle_pillars(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    pillar_names = [p.strip() for p in raw.split(",") if p.strip()]
    pillars_data = [
        {"id": f"pillar_{i+1}", "name": name, "weight": round(1.0 / len(pillar_names), 2)}
        for i, name in enumerate(pillar_names)
    ]
    brand_settings.update_pillars(pillars_data)
    await update.message.reply_html("✔ Pillars updated.", reply_markup=_get_edit_keyboard())
    return ConversationHandler.END


async def edit_handle_virality(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    if "|" in raw:
        goal, cta = [p.strip() for p in raw.split("|", 1)]
        brand_settings.update_virality(primary_goal=goal, cta_style=cta)
    else:
        brand_settings.update_virality(primary_goal=raw)
    await update.message.reply_html("✔ Virality &amp; Engagement goal updated.", reply_markup=_get_edit_keyboard())
    return ConversationHandler.END


async def edit_handle_socials(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    socials = {}
    for part in raw.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            socials[k.strip().lower()] = v.strip()
    brand_settings.update_socials(**socials)
    await update.message.reply_html("✔ Socials updated.", reply_markup=_get_edit_keyboard())
    return ConversationHandler.END


async def edit_handle_accent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, brand_settings, _, _ = _tenant_ctx(update)
    raw = update.message.text.strip()
    curr = brand_settings.theme.get("active_preset", "clean_minimal")
    if raw.lower() == "clear":
        brand_settings.update_theme(curr, custom_accent="")
        await update.message.reply_html("✔ Custom accent cleared.", reply_markup=_get_edit_keyboard())
    else:
        if not raw.startswith("#"):
            raw = f"#{raw}"
        brand_settings.update_theme(curr, custom_accent=raw)
        await update.message.reply_html(f"✔ Custom accent set to <code>{html.escape(raw)}</code>.", reply_markup=_get_edit_keyboard())
    return ConversationHandler.END


async def edit_handle_caption(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, _, _, _, qm = _tenant_ctx(update)
    item_id = context.user_data.pop("editing_caption_item_id", None)
    new_caption = update.message.text.strip()
    if not item_id:
        await update.message.reply_html("⚠️ No active post found.")
        return ConversationHandler.END

    updated = qm.update_caption(item_id, new_caption)
    if not updated:
        await update.message.reply_html("⚠️ Post not found in your active brand workspace.")
        return ConversationHandler.END

    keyboard = [
        [InlineKeyboardButton("🚀 Approve & Queue", callback_data=f"approve:{updated.id}")],
        [
            InlineKeyboardButton("🔄 Alternate Hook", callback_data=f"regen:{updated.id}"),
            InlineKeyboardButton("✏️ Edit Caption", callback_data=f"edit_cap:{updated.id}"),
        ],
    ]
    await update.message.reply_html(
        f"✅ <b>Caption Updated!</b>\n<blockquote>{html.escape(updated.caption[:600])}</blockquote>",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return ConversationHandler.END


async def edit_handle_connect_ig(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid, slug, _, brand_dir, _ = _tenant_ctx(update)
    raw = (update.message.text or "").strip()
    if "|" not in raw:
        await update.message.reply_html(
            "⚠️ Please use format: <code>IG_BUSINESS_ACCOUNT_ID | ACCESS_TOKEN</code>\n(or /cancel)"
        )
        return CONNECT_IG

    ig_id, token = [p.strip() for p in raw.split("|", 1)]
    if not ig_id or not token:
        await update.message.reply_html("⚠️ Both Account ID and Access Token are required.")
        return CONNECT_IG

    allow_env = tenant_store.is_admin(uid) and slug == "default"
    creds = load_brand_credentials(brand_dir=brand_dir, allow_env_fallback=allow_env)
    ig_creds = InstagramCredentials(access_token=token, business_account_id=ig_id)
    ok, info = InstagramPublisher(ig_creds).verify_credentials()
    if ok:
        ig_creds.username = str(info.get("username") or "")
    creds.instagram = ig_creds
    save_brand_credentials(creds, brand_dir=brand_dir)

    status_note = (
        f"🟢 Verified as <b>@{html.escape(ig_creds.username)}</b>!"
        if ok and ig_creds.username
        else ("🟢 Token verified!" if ok else f"⚠️ Saved, but verification returned: <code>{html.escape(str(info.get('error', ''))[:160])}</code>")
    )
    await update.message.reply_html(
        f"📷 <b>Instagram Credentials Saved</b>\n"
        f"• Business ID: <code>{html.escape(ig_id)}</code>\n"
        f"• Token: <code>{html.escape(mask_secret(token))}</code>\n"
        f"• Status: {status_note}",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Connections", callback_data="action:connect")]]),
    )
    return ConversationHandler.END


async def edit_handle_connect_li(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid, slug, _, brand_dir, _ = _tenant_ctx(update)
    raw = (update.message.text or "").strip()
    if "|" in raw:
        token, author_urn = [p.strip() for p in raw.split("|", 1)]
    else:
        token, author_urn = raw, ""

    if not token:
        await update.message.reply_html("⚠️ LinkedIn Access Token is required (or /cancel).")
        return CONNECT_LI

    li_creds = LinkedInCredentials(access_token=token, author_urn=author_urn)
    pub = LinkedInPublisher(li_creds)
    ok, info = pub.resolve_profile()
    if ok and not author_urn and info.get("author_urn"):
        li_creds.author_urn = str(info["author_urn"])
    if ok and info.get("name"):
        li_creds.profile_name = str(info["name"])

    if not li_creds.author_urn:
        await update.message.reply_html(
            "⚠️ Could not auto-detect your LinkedIn Author URN from that token.\n"
            "Send: <code>ACCESS_TOKEN | urn:li:person:YOUR_ID</code> (or <code>urn:li:organization:ORG_ID</code>)."
        )
        return CONNECT_LI

    allow_env = tenant_store.is_admin(uid) and slug == "default"
    creds = load_brand_credentials(brand_dir=brand_dir, allow_env_fallback=allow_env)
    creds.linkedin = li_creds
    save_brand_credentials(creds, brand_dir=brand_dir)

    await update.message.reply_html(
        f"💼 <b>LinkedIn Credentials Saved</b>\n"
        f"• Author URN: <code>{html.escape(li_creds.author_urn)}</code>\n"
        f"• Profile: {html.escape(li_creds.profile_name or 'Connected')}\n"
        f"• Token: <code>{html.escape(mask_secret(token))}</code>",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Connections", callback_data="action:connect")]]),
    )
    return ConversationHandler.END


# ── Free-form Thought, Voice Note & Photo Content Creator ─────────────────────

async def handle_freeform_thought(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return

    uid, slug, brand_settings, brand_dir, _ = _tenant_ctx(update)
    uploads_dir = brand_dir / "output" / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    photo_path_str: Optional[str] = None
    audio_path_str: Optional[str] = None

    if update.message.photo:
        if not brand_settings.is_configured:
            await update.message.reply_html("⚠️ Please run /setup first before creating photo posts.")
            return
        photo = update.message.photo[-1]
        file = await photo.get_file()
        dest = uploads_dir / f"photo_{int(time.time())}.jpg"
        await file.download_to_drive(dest)
        cloud_memory.sync_file(dest)
        photo_path_str = str(dest)
        thought = (update.message.caption or "").strip() or "Visual story & key insight from this moment"
        t_uid = _save_thought_cache(uid, thought, photo_path=photo_path_str)
        keyboard = [
            [
                InlineKeyboardButton("🖼️ Create Static Photo Post", callback_data=f"gen_fmt:static:{t_uid}"),
                InlineKeyboardButton("🎬 Create 9:16 Reel", callback_data=f"gen_fmt:reel:{t_uid}"),
            ],
            [InlineKeyboardButton("🧠 Brainstorm 4 Viral Angles", callback_data=f"brainstorm:{t_uid}")],
        ]
        await update.message.reply_html(
            f"📸 <b>Photo Received!</b>\n<i>Context: \"{html.escape(thought[:120])}\"</i>",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    if update.message.voice or update.message.audio:
        status_msg = await update.message.reply_html("🎧 <i>Transcribing your voice note...</i>")
        voice_obj = update.message.voice or update.message.audio
        file = await voice_obj.get_file()
        dest_audio = uploads_dir / f"voice_{int(time.time())}.oga"
        await file.download_to_drive(dest_audio)
        try:
            thought = transcribe_voice_note(dest_audio)
            audio_path_str = str(dest_audio)
        except Exception as e:
            await status_msg.edit_text(f"⚠️ Voice transcription error: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")
            return
    else:
        thought = (update.message.text or "").strip()
        if not thought or thought.startswith("/"):
            return
        status_msg = await update.message.reply_html("💡 <i>Preparing your options...</i>")

    t_uid = _save_thought_cache(uid, thought, audio_path=audio_path_str)
    if not brand_settings.is_configured:
        keyboard = [
            [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")],
            [InlineKeyboardButton("💬 Answer as Question", callback_data=f"ask_uid:{t_uid}")],
        ]
    else:
        keyboard = [
            [
                InlineKeyboardButton("💬 Status Card", callback_data=f"gen_fmt:status:{t_uid}"),
                InlineKeyboardButton("🖼️ Static Post", callback_data=f"gen_fmt:static:{t_uid}"),
            ],
            [
                InlineKeyboardButton("📑 Carousel (5-7 Slides)", callback_data=f"gen_fmt:carousel:{t_uid}"),
                InlineKeyboardButton("🎬 Kinetic Reel (MP4)", callback_data=f"gen_fmt:reel:{t_uid}"),
            ],
            [InlineKeyboardButton("🧠 Brainstorm 4 Viral Angles First", callback_data=f"brainstorm:{t_uid}")],
            [InlineKeyboardButton("💬 Answer as Question", callback_data=f"ask_uid:{t_uid}")],
        ]

    await status_msg.edit_text(
        f"🧠 <b>INPUT CAPTURED</b> (<code>{html.escape(slug)}</code>)\n"
        f"<blockquote>\"{html.escape(thought[:240])}\"</blockquote>\n\n"
        f"<b>Choose an action:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ── Interactive Q&A Advisor (/ask) ────────────────────────────────────────────

async def _reply_with_qa_answer(
    target_message,
    question: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    in_ask_mode: bool = True,
) -> None:
    _, _, brand_settings, _, qm = _tenant_ctx(update)
    status_msg = await target_message.reply_html("💬 <i>Thinking...</i>")
    history = context.user_data.setdefault("qa_history", [])
    try:
        answer = answer_user_query(question, brand=brand_settings, history=history, queue_manager=qm)
        history.append({"role": "user", "content": question})
        history.append({"role": "assistant", "content": answer})
        context.user_data["qa_history"] = history[-8:]

        kb = (
            [[InlineKeyboardButton("✅ Exit Q&A Mode", callback_data="qa:exit")]]
            if in_ask_mode
            else [[InlineKeyboardButton("💬 Ask Follow-up", callback_data="action:ask")]]
        )
        safe_ans = html.escape(answer[:3800])
        await status_msg.edit_text(
            f"💡 <b>AI Advisor</b>\n━━━━━━━━━━━━━━━━━━━━\n{safe_ans}",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )
    except LLMNotConfiguredError as e:
        await status_msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
    except Exception as e:
        logger.exception("Q&A failed")
        await status_msg.edit_text(f"⚠️ Error: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")


async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_html(
            "💬 <b>Q&amp;A Mode Active</b>\n"
            "Ask any question about this tool, your Brand Persona, or Instagram SEO/reach.\n"
            "<i>Type or send a voice note (type /done to exit).</i>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Exit Q&A Mode", callback_data="qa:exit")]]),
        )
        return ASK_MODE

    inline_q = " ".join(context.args).strip() if getattr(context, "args", None) else ""
    if inline_q:
        await _reply_with_qa_answer(update.message, inline_q, update, context, in_ask_mode=True)
        return ASK_MODE

    await update.message.reply_html(
        "💬 <b>Q&amp;A Mode Active</b>\n"
        "Ask me anything about this Personal Brand tool, your active workspace, or Instagram growth!\n"
        "<i>Type or send a voice note (type /done to exit).</i>",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Exit Q&A Mode", callback_data="qa:exit")]]),
    )
    return ASK_MODE


async def handle_ask_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_active_subscriber(update):
        return ConversationHandler.END

    _, _, _, brand_dir, _ = _tenant_ctx(update)
    if update.message.voice or update.message.audio:
        voice_obj = update.message.voice or update.message.audio
        file = await voice_obj.get_file()
        dest_audio = brand_dir / "output" / f"ask_voice_{int(time.time())}.oga"
        await file.download_to_drive(dest_audio)
        try:
            question = transcribe_voice_note(dest_audio)
        finally:
            dest_audio.unlink(missing_ok=True)
    else:
        question = (update.message.text or "").strip()

    if not question:
        return ASK_MODE

    await _reply_with_qa_answer(update.message, question, update, context, in_ask_mode=True)
    return ASK_MODE


async def ask_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = "✅ <b>Exited Q&amp;A Mode.</b> Send any idea, voice note, or photo anytime to create content!"
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_html(msg)
    elif update.message:
        await update.message.reply_html(msg)
    return ConversationHandler.END


# ── Interactive Callback Router ───────────────────────────────────────────────

async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    caller_uid = _get_uid(update)

    # Public 1-tap onboarding/access & billing callbacks (available before activation)
    if data == "access:trial":
        tg_user = update.effective_user.username if update.effective_user else ""
        ok, msg = tenant_store.start_free_trial(caller_uid, telegram_username=tg_user or "")
        if ok:
            await query.message.reply_html(
                f"🎁 <b>{html.escape(msg)}</b>\n\nTap below for your quick <b>45-second setup</b>:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]
                ]),
            )
        else:
            await query.message.reply_html(
                f"ℹ️ {html.escape(msg)}\n\nYou can subscribe anytime with Telegram Stars or enter a license key:"
            )
            await cmd_plan(update, context)
        return

    if data == "action:plan_public":
        await cmd_plan(update, context)
        return

    if data.startswith("buy_stars:"):
        tier = data.split(":", 1)[1]
        await _send_stars_invoice(caller_uid, tier, context.bot)
        return

    if data == "access:request":
        tg_user = update.effective_user.username if update.effective_user else ""
        first_name = update.effective_user.first_name if update.effective_user else "creator"
        base = (tg_user or first_name or "user").lower()
        clean_base = "".join(c if c.isalnum() else "_" for c in base).strip("_")[:16] or "user"
        auto_id = f"{clean_base}_{caller_uid[-4:]}"
        ok, result = tenant_store.register_pending_user(caller_uid, auto_id, telegram_username=tg_user or "")
        if not ok:
            auto_id = f"user_{caller_uid[-6:]}"
            ok, result = tenant_store.register_pending_user(caller_uid, auto_id, telegram_username=tg_user or "")
        active, _ = tenant_store.is_active_subscriber(caller_uid)
        if active:
            await query.message.reply_html(
                "✅ Your account is already active!",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]]),
            )
            return
        await query.message.reply_html(
            f"✅ <b>Access Request Sent!</b>\n\n"
            f"⏳ You'll receive a message right here as soon as your free trial is unlocked.\n"
            f"<i>Got an invite code instead? Tap below:</i>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Enter Invite Code", callback_data="access:enter_key")]]),
        )
        await _notify_admin_of_request(context, caller_uid, result if ok else auto_id, tg_user or "")
        return

    if data == "access:how":
        await query.message.reply_html(
            "✨ <b>How BrandCraft AI Works (3 Easy Steps)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ <b>45-Second Setup:</b> Tell us your name &amp; what you do in 1 sentence.\n"
            "2️⃣ <b>Send Any Thought or Voice Note:</b> We turn it into ready-to-post Instagram Carousels, Reels &amp; LinkedIn posts.\n"
            "3️⃣ <b>Tap Approve:</b> Save &amp; post anywhere, or auto-publish in 1 tap.\n\n"
            "👇 <b>Ready to try it?</b>",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎁 Start 7-Day Free Trial (Instant)", callback_data="access:trial")],
                [InlineKeyboardButton("⭐ Subscribe Now (Telegram Stars)", callback_data="action:plan_public")],
                [InlineKeyboardButton("🔑 I Have an Invite Code", callback_data="access:enter_key")],
            ]),
        )
        return

    # Admin-only subscriber approval callbacks
    if data.startswith("admin_approve:") or data.startswith("admin_deny:"):
        if not tenant_store.is_admin(caller_uid):
            await query.message.reply_html("🔒 Admin privileges required.")
            return
        action, target_uid = data.split(":", 1)
        if action == "admin_approve":
            tenant_store.approve_user(target_uid, plan="pilot", max_brands=3, daily_limit=15, duration_days=30)
            await query.edit_message_text(f"{query.message.text}\n\n✅ <b>APPROVED (30d Pilot)</b>", parse_mode="HTML")
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        "🎉 <b>You're Approved! Welcome to BrandCraft AI!</b>\n\n"
                        "Tap below for a quick <b>45-second setup</b> and make your first post:"
                    ),
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🚀 Start 45-Second Setup", callback_data="action:start_setup")]
                    ]),
                )
            except Exception:
                pass
        else:
            tenant_store.suspend_user(target_uid)
            await query.edit_message_text(f"{query.message.text}\n\n❌ <b>DENIED</b>", parse_mode="HTML")
        return

    if not await _require_active_subscriber(update):
        return

    uid, slug, brand_settings, brand_dir, qm = _tenant_ctx(update)

    if data == "action:overview":
        await cmd_overview(update, context)
    elif data == "action:profile":
        await cmd_profile(update, context)
    elif data == "action:theme":
        await cmd_theme(update, context)
    elif data == "action:bio_seo":
        await cmd_bio_seo(update, context)
    elif data == "action:brands":
        await cmd_brands(update, context)
    elif data == "action:connect":
        await cmd_connect(update, context)
    elif data == "action:plan":
        await cmd_plan(update, context)
    elif data == "connect_help":
        await query.message.reply_html(
            "❓ <b>How Auto-Publish Keys Work (Optional)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Remember: You can skip this completely and just save images/videos to post manually!</i>\n\n"
            "<b>To enable 1-tap Instagram auto-posting:</b>\n"
            "1. Make sure your Instagram is a <b>Business/Creator</b> account linked to a Facebook Page.\n"
            "2. Get your <b>Instagram Business Account ID</b> &amp; <b>Access Token</b> from Meta Business Suite / Graph Explorer.\n\n"
            "<b>To enable 1-tap LinkedIn auto-posting:</b>\n"
            "1. Paste your LinkedIn OAuth Access Token (with <code>w_member_social</code> permission) — we auto-detect your profile!",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Back to Connections", callback_data="action:connect")]]),
        )
    elif data == "action:help":
        await cmd_help(update, context)

    elif data == "connect_test":
        allow_env = tenant_store.is_admin(uid) and slug == "default"
        creds = load_brand_credentials(brand_dir=brand_dir, allow_env_fallback=allow_env)
        lines = [f"🔍 <b>CONNECTION DIAGNOSTICS</b> (<code>{html.escape(slug)}</code>)\n━━━━━━━━━━━━━━━━━━━━"]
        if creds.instagram.is_configured:
            ok, info = InstagramPublisher(creds.instagram).verify_credentials()
            lines.append(
                f"📷 <b>Instagram:</b> {'🟢 OK (@' + html.escape(str(info.get('username') or creds.instagram.username or 'verified')) + ')' if ok else '🔴 ' + html.escape(str(info.get('error', 'Error'))[:140])}"
            )
        else:
            lines.append("📷 <b>Instagram:</b> ⚪ Not configured")

        if creds.linkedin.is_configured:
            ok, info = LinkedInPublisher(creds.linkedin).verify_credentials()
            lines.append(
                f"💼 <b>LinkedIn:</b> {'🟢 OK (' + html.escape(str(info.get('name') or creds.linkedin.author_urn)) + ')' if ok else '🔴 ' + html.escape(str(info.get('error', 'Error'))[:140])}"
            )
        else:
            lines.append("💼 <b>LinkedIn:</b> ⚪ Not configured")
        await query.message.reply_html("\n".join(lines))

    elif data.startswith("disconnect:"):
        platform = data.split(":", 1)[1]
        allow_env = tenant_store.is_admin(uid) and slug == "default"
        creds = load_brand_credentials(brand_dir=brand_dir, allow_env_fallback=allow_env)
        if platform == "instagram":
            creds.instagram = InstagramCredentials()
        elif platform == "linkedin":
            creds.linkedin = LinkedInCredentials()
        save_brand_credentials(creds, brand_dir=brand_dir)
        await query.message.reply_html(f"🔌 Disconnected <b>{html.escape(platform.capitalize())}</b> for <code>{html.escape(slug)}</code>.")
        await cmd_connect(update, context)

    elif data.startswith("switch_brand:"):
        target_slug = data.split(":", 1)[1]
        ok, msg = tenant_store.switch_brand(uid, target_slug)
        await query.message.reply_html(f"{'🟢' if ok else '⚠️'} {html.escape(msg)}")
        if ok:
            await cmd_profile(update, context)

    elif data.startswith("ask_uid:"):
        t_uid = data.split(":", 1)[1]
        cached = _load_thought_cache(t_uid, expected_tenant_id=uid)
        if not cached:
            await query.message.reply_html("⚠️ Input expired or unauthorized.")
            return
        await _reply_with_qa_answer(query.message, cached["thought"], update, context, in_ask_mode=False)

    elif data.startswith("set_theme:"):
        preset = data.split(":", 1)[1]
        brand_settings.update_theme(preset)
        await query.message.reply_html(
            f"🎨 Visual theme updated to: <b>{html.escape(preset)}</b> 🟢",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎯 Viral Roadmap", callback_data="action:overview")]]),
        )

    elif data.startswith("brainstorm:"):
        t_uid = data.split(":", 1)[1]
        cached = _load_thought_cache(t_uid, expected_tenant_id=uid)
        if not cached:
            await query.message.reply_html("⚠️ Input expired or unauthorized.")
            return
        if not await _consume_quota_or_notify(update, query.message):
            return
        msg = await query.message.reply_html("🧠 <i>Generating 4 tailored viral angles...</i>")
        try:
            roadmap = generate_content_overview(
                brand_settings, seed_thought=cached["thought"], tenant_id=uid, brand_slug=slug
            )
        except LLMNotConfiguredError as e:
            await msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
            return
        except Exception as e:
            await msg.edit_text(f"⚠️ Brainstorm failed: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")
            return

        format_emojis = {"status": "💬", "static": "🖼️", "carousel": "📑", "reel": "🎬"}
        parts = [f"🧠 <b>4 VIRAL ANGLES FOR YOUR IDEA:</b>\n<i>\"{html.escape(cached['thought'][:120])}\"</i>\n━━━━━━━━━━━━━━━━━━━━\n"]
        kb = []
        for angle in roadmap.angles:
            emo = format_emojis.get(angle.format, "⚡")
            parts.append(
                f"<b>#{angle.id}. {emo} {html.escape(angle.format_label)}</b>\n"
                f"⚡ <b>Hook:</b> \"{html.escape(angle.hook)}\"\n"
                f"📖 {html.escape(angle.angle_summary)}\n"
            )
            kb.append([
                InlineKeyboardButton(
                    f"{emo} Generate {angle.format.upper()} #{angle.id}",
                    callback_data=f"gen_angle:{angle.uid}",
                )
            ])
        await msg.edit_text("\n".join(parts), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("gen_angle:"):
        a_uid = data.split(":", 1)[1]
        angle = load_angle_from_cache(a_uid, expected_tenant_id=uid)
        if not angle:
            await query.message.reply_html("⚠️ Angle expired or unauthorized. Tap /overview to refresh.")
            return
        if not await _consume_quota_or_notify(update, query.message):
            return
        status_msg = await query.message.reply_html(
            f"🚀 <i>Creating customized <b>{html.escape(angle.format.upper())}</b> for '{html.escape(angle.topic)}'...</i>"
        )
        try:
            item = build_and_render_post(
                topic=angle.topic,
                format_type=angle.format,
                pillar_id=angle.pillar,
                brand=brand_settings,
                hook_override=angle.hook,
                angle_summary=angle.angle_summary,
                primary_search_keyword=angle.primary_search_keyword,
                aeo_question=angle.aeo_question,
                queue_manager=qm,
                output_root=brand_dir / "output",
                tenant_id=uid,
                brand_slug=slug,
            )
            await status_msg.delete()
            await _dispatch_item_to_chat(query.message, item)
        except LLMNotConfiguredError as e:
            await status_msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
        except Exception as e:
            logger.exception("Angle generation failed")
            await status_msg.edit_text(f"⚠️ Generation failed: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")

    elif data.startswith("gen_fmt:"):
        _, fmt, t_uid = data.split(":", 2)
        cached = _load_thought_cache(t_uid, expected_tenant_id=uid)
        if not cached:
            await query.message.reply_html("⚠️ Input expired or unauthorized.")
            return
        if not await _consume_quota_or_notify(update, query.message):
            return
        status_msg = await query.message.reply_html(
            f"🚀 <i>Crafting personalized <b>{html.escape(fmt.upper())}</b> post...</i>"
        )
        try:
            photo_p = Path(cached["photo_path"]) if cached.get("photo_path") else None
            audio_p = Path(cached["audio_path"]) if cached.get("audio_path") else None
            item = build_and_render_post(
                topic=cached["thought"],
                format_type=fmt,
                brand=brand_settings,
                photo_path=photo_p,
                user_audio_path=audio_p if fmt == "reel" else None,
                queue_manager=qm,
                output_root=brand_dir / "output",
                tenant_id=uid,
                brand_slug=slug,
            )
            await status_msg.delete()
            await _dispatch_item_to_chat(query.message, item)
        except LLMNotConfiguredError as e:
            await status_msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
        except Exception as e:
            logger.exception("Direct format generation failed")
            await status_msg.edit_text(f"⚠️ Generation failed: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")

    elif data.startswith("approve:"):
        item_id = data.split(":", 1)[1]
        if not qm.get(item_id):
            await query.message.reply_html("⚠️ Post not found in your active brand workspace.")
            return
        qm.update_status(item_id, PostStatus.APPROVED)
        pub_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📷 Publish Instagram", callback_data=f"publish:instagram:{item_id}"),
                InlineKeyboardButton("💼 Publish LinkedIn", callback_data=f"publish:linkedin:{item_id}"),
            ],
            [
                InlineKeyboardButton("🚀 Publish Both", callback_data=f"publish:all:{item_id}"),
                InlineKeyboardButton("🔗 Connections", callback_data="action:connect"),
            ],
        ])
        await query.edit_message_text(
            f"{html.escape(query.message.text or '')}\n\n✅ <b>APPROVED &amp; QUEUED</b> 🟢\n<i>Tap below to publish live:</i>",
            parse_mode="HTML",
            reply_markup=pub_kb,
        )

    elif data.startswith("publish:"):
        _, target_platform, item_id = data.split(":", 2)
        item = qm.get(item_id)
        if not item:
            await query.message.reply_html("⚠️ Post not found in your active brand workspace.")
            return
        allow_env = tenant_store.is_admin(uid) and slug == "default"
        status_msg = await query.message.reply_html(
            f"🚀 <i>Publishing to <b>{html.escape(target_platform.upper())}</b>...</i>"
        )
        results = publish_item(
            item=item,
            targets=target_platform,
            brand_dir=brand_dir,
            allow_env_fallback=allow_env,
            queue_manager=qm,
        )
        lines = ["🌐 <b>PUBLISHING REPORT</b>\n━━━━━━━━━━━━━━━━━━━━"]
        for res in results:
            if res.status == "published":
                link_part = f"\n   🔗 {html.escape(res.permalink)}" if res.permalink else ""
                lines.append(
                    f"✅ <b>{html.escape(res.platform.capitalize())}:</b> Published (<code>{html.escape(res.post_id or 'ok')}</code>){link_part}"
                )
            else:
                lines.append(
                    f"⚠️ <b>{html.escape(res.platform.capitalize())}:</b> {html.escape(res.error or res.status)}"
                )
        if any(r.status != "published" for r in results):
            lines.append("\n<i>Tip: Use /connect to configure or verify your platform credentials.</i>")
        await status_msg.edit_text("\n".join(lines), parse_mode="HTML")

    elif data.startswith("reject:"):
        item_id = data.split(":", 1)[1]
        if not qm.get(item_id):
            await query.message.reply_html("⚠️ Post not found in your active brand workspace.")
            return
        qm.update_status(item_id, PostStatus.REJECTED)
        await query.edit_message_text(f"{html.escape(query.message.text or '')}\n\n❌ <b>POST REJECTED</b>", parse_mode="HTML")

    elif data.startswith("regen:"):
        item_id = data.split(":", 1)[1]
        old_item = qm.get(item_id)
        if not old_item:
            await query.message.reply_html("⚠️ Original post not found in your active brand workspace.")
            return
        if not await _consume_quota_or_notify(update, query.message):
            return
        qm.update_status(item_id, PostStatus.REGENERATING)
        status_msg = await query.message.reply_html(
            f"🔄 <i>Rewriting a sharper hook &amp; regenerating {html.escape(old_item.format_type.upper())}...</i>"
        )
        try:
            meta = old_item.meta or {}
            photo_p = Path(meta["photo_path"]) if meta.get("photo_path") else None
            audio_p = Path(meta["user_audio_path"]) if meta.get("user_audio_path") else None
            new_item = build_and_render_post(
                topic=old_item.topic,
                format_type=old_item.format_type,
                pillar_id=old_item.pillar,
                brand=brand_settings,
                hook_override=meta.get("hook_override"),
                angle_summary=meta.get("angle_summary"),
                primary_search_keyword=old_item.primary_search_keyword or meta.get("primary_search_keyword"),
                aeo_question=old_item.aeo_question or meta.get("aeo_question"),
                photo_path=photo_p,
                user_audio_path=audio_p,
                alternate_hook=True,
                queue_manager=qm,
                output_root=brand_dir / "output",
                tenant_id=uid,
                brand_slug=slug,
            )
            await status_msg.delete()
            await _dispatch_item_to_chat(query.message, new_item)
        except LLMNotConfiguredError as e:
            await status_msg.edit_text(_format_llm_error_message(e), parse_mode="HTML")
        except Exception as e:
            logger.exception("Hook regeneration failed")
            await status_msg.edit_text(f"⚠️ Regeneration failed: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")


async def post_init_setup(app):
    """Registers native commands in Telegram UI so the [/] button pops up the menu."""
    commands = [
        BotCommand("start", "🏠 Home dashboard & active brand"),
        BotCommand("plan", "💎 View plan, daily quota & upgrade"),
        BotCommand("brands", "🏷️ Create & switch Instagram brands"),
        BotCommand("setup", "🚀 Onboarding (niche, audience, voice, pillars)"),
        BotCommand("overview", "🎯 4-format viral content roadmap"),
        BotCommand("profile", "👤 View & edit active Brand Persona"),
        BotCommand("bio_seo", "🔍 Optimize Instagram Display Name & Bio SEO"),
        BotCommand("connect", "🔗 Connect Instagram & LinkedIn for publishing"),
        BotCommand("theme", "🎨 Switch visual theme (6 presets + accent)"),
        BotCommand("ask", "💬 Ask AI advisor about tool or brand strategy"),
        BotCommand("register", "🆔 Register User ID for pilot access"),
        BotCommand("activate", "🔑 Redeem pilot license key"),
        BotCommand("help", "📖 Command guide"),
    ]
    try:
        await app.bot.set_my_commands(commands)
    except Exception as e:
        logger.warning(f"Could not register Telegram commands: {e}")


def create_bot_app():
    """Builds and wires the multi-tenant Telegram Application."""
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(post_init_setup).build()

    access_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(access_enter_key_start, pattern="^access:enter_key$"),
        ],
        states={
            ENTER_ACCESS_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, access_enter_key_submit)],
        },
        fallbacks=[CommandHandler("cancel", onboarding_cancel)],
        per_message=False,
    )

    onboarding_conv = ConversationHandler(
        entry_points=[
            CommandHandler("setup", onboarding_start),
            CallbackQueryHandler(onboarding_start, pattern="^action:start_setup$"),
        ],
        states={
            STATE_NAME: [
                CallbackQueryHandler(onboarding_name, pattern="^onb:use_tg_name$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, onboarding_name),
            ],
            STATE_HANDLE: [
                CallbackQueryHandler(onboarding_handle, pattern="^onb:skip_handle$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, onboarding_handle),
            ],
            STATE_AVATAR: [
                CallbackQueryHandler(onboarding_avatar, pattern="^onb:skip_avatar$"),
                MessageHandler(filters.PHOTO | (filters.TEXT & ~filters.COMMAND), onboarding_avatar),
            ],
            STATE_TOPIC_MAGIC: [
                MessageHandler(filters.VOICE | filters.AUDIO, onboarding_topic_magic),
                MessageHandler(filters.TEXT & ~filters.COMMAND, onboarding_topic_magic),
            ],
            STATE_GOAL: [
                CallbackQueryHandler(onboarding_goal, pattern="^onb_goal:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, onboarding_goal),
            ],
            STATE_VOICE_STYLE: [
                CallbackQueryHandler(onboarding_voice_style, pattern="^onb_vibe:"),
                MessageHandler(filters.VOICE | filters.AUDIO, onboarding_voice_style),
                MessageHandler(filters.TEXT & ~filters.COMMAND, onboarding_voice_style),
            ],
        },
        fallbacks=[CommandHandler("cancel", onboarding_cancel)],
        per_message=False,
    )

    edit_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(edit_start, pattern="^(edit_start|edit_cap):")],
        states={
            EDIT_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_name)],
            EDIT_AVATAR: [MessageHandler(filters.PHOTO, edit_handle_avatar)],
            EDIT_AUDIENCE: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_audience)],
            EDIT_BIO: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_bio)],
            EDIT_VOICE: [
                MessageHandler(filters.VOICE | filters.AUDIO, edit_handle_voice),
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_voice),
            ],
            EDIT_PILLARS: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_pillars)],
            EDIT_VIRALITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_virality)],
            EDIT_SOCIALS: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_socials)],
            EDIT_ACCENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_accent)],
            EDIT_CAPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_caption)],
            ADD_BRAND: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_add_brand)],
            CONNECT_IG: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_connect_ig)],
            CONNECT_LI: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_handle_connect_li)],
        },
        fallbacks=[CommandHandler("cancel", onboarding_cancel)],
        per_message=False,
    )

    ask_conv = ConversationHandler(
        entry_points=[
            CommandHandler("ask", cmd_ask),
            CallbackQueryHandler(cmd_ask, pattern="^action:ask$"),
        ],
        states={
            ASK_MODE: [
                MessageHandler(filters.VOICE | filters.AUDIO, handle_ask_message),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ask_message),
                CallbackQueryHandler(ask_done, pattern="^qa:exit$"),
            ],
        },
        fallbacks=[
            CommandHandler("done", ask_done),
            CommandHandler("cancel", ask_done),
            CallbackQueryHandler(ask_done, pattern="^qa:exit$"),
        ],
        per_message=False,
    )

    app.add_handler(access_conv)
    app.add_handler(onboarding_conv)
    app.add_handler(edit_conv)
    app.add_handler(ask_conv)
    app.add_handler(PreCheckoutQueryHandler(handle_pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, handle_successful_payment))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("plan", cmd_plan))
    app.add_handler(CommandHandler("register", cmd_register))
    app.add_handler(CommandHandler("activate", cmd_activate))
    app.add_handler(CommandHandler("gen_key", cmd_gen_key))
    app.add_handler(CommandHandler("brands", cmd_brands))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("profile", cmd_profile))
    app.add_handler(CommandHandler("overview", cmd_overview))
    app.add_handler(CommandHandler("ideas", cmd_overview))
    app.add_handler(CommandHandler("bio_seo", cmd_bio_seo))
    app.add_handler(CommandHandler("connect", cmd_connect))
    app.add_handler(CommandHandler("theme", cmd_theme))
    app.add_handler(CallbackQueryHandler(handle_callbacks))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_freeform_thought))
    app.add_handler(MessageHandler(filters.PHOTO, handle_freeform_thought))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_freeform_thought))

    return app


if __name__ == "__main__":
    print("🤖 Starting Multi-Tenant Personal Brand Telegram Bot...")
    app = create_bot_app()
    app.run_polling()
