"""
Unit tests for the zero-jargon, button-first onboarding and 1-tap access flow.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from Personal_Brand.core.tenant_store import TenantStore
import Personal_Brand.hitl.onboarding_bot as bot_mod


def _fake_update(uid: str = "900001", text: str = "", callback_data: str | None = None):
    upd = MagicMock()
    upd.effective_user.id = int(uid)
    upd.effective_user.username = "priya_fit"
    upd.effective_user.first_name = "Priya"
    upd.effective_user.last_name = "Sharma"
    upd.effective_chat.id = int(uid)

    msg = MagicMock()
    msg.text = text
    msg.photo = []
    msg.voice = None
    msg.audio = None
    msg.reply_html = AsyncMock()
    status_mock = MagicMock()
    status_mock.delete = AsyncMock()
    msg.reply_html.return_value = status_mock

    if callback_data is not None:
        cb = MagicMock()
        cb.data = callback_data
        cb.answer = AsyncMock()
        cb.message = msg
        upd.callback_query = cb
        upd.message = None
    else:
        upd.callback_query = None
        upd.message = msg
    return upd


def _fake_context(args=None):
    ctx = MagicMock()
    ctx.args = args or []
    ctx.user_data = {}
    ctx.bot.send_message = AsyncMock()
    return ctx


class TestZeroJargonOnboarding(unittest.TestCase):
    def test_auto_build_brand_blueprint_fallback(self):
        with patch.object(bot_mod, "call_structured_llm", side_effect=RuntimeError("no key")):
            bp = bot_mod._auto_build_brand_blueprint("I am a fitness coach helping busy moms", "Priya")
        self.assertTrue(bp.genre)
        self.assertTrue(bp.primary_audience)
        self.assertTrue(bp.tagline)
        self.assertIn("Priya", bp.bio)
        self.assertEqual(len(bp.pillars), 3)

    def test_unregistered_1tap_access_and_key_redemption(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = TenantStore(db_path=tmp_path / "db.sqlite", tenants_root=tmp_path / "tenants")
            key = store.generate_license_key(created_by="admin", duration_days=30)

            with patch.object(bot_mod, "tenant_store", store), patch.object(bot_mod, "TELEGRAM_CHAT_ID", ""):
                # Unregistered /start shows 1-tap welcome buttons
                upd_start = _fake_update(uid="777001", text="/start")
                ctx = _fake_context()
                asyncio.run(bot_mod.cmd_start(upd_start, ctx))
                upd_start.message.reply_html.assert_awaited_once()
                markup = upd_start.message.reply_html.call_args.kwargs["reply_markup"]
                callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
                self.assertIn("access:trial", callbacks)
                self.assertIn("action:plan_public", callbacks)
                self.assertIn("access:enter_key", callbacks)

                # 1-tap request registers user without typing /register <id>
                upd_req = _fake_update(uid="777001", callback_data="access:request")
                asyncio.run(bot_mod.handle_callbacks(upd_req, ctx))
                user = store.get_user("777001")
                self.assertIsNotNone(user)
                self.assertEqual(user["status"], "pending_approval")

                # Direct key paste activates immediately
                upd_key = _fake_update(uid="777001", text=key)
                res_state = asyncio.run(bot_mod.access_enter_key_submit(upd_key, ctx))
                self.assertEqual(res_state, bot_mod.ConversationHandler.END)
                active, _ = store.is_active_subscriber("777001")
                self.assertTrue(active)

    def test_button_first_5_step_onboarding_completes_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = TenantStore(db_path=tmp_path / "db.sqlite", tenants_root=tmp_path / "tenants")
            store.approve_user("888002", plan="pilot", max_brands=3, daily_limit=15, duration_days=30)

            with (
                patch.object(bot_mod, "tenant_store", store),
                patch.object(bot_mod, "call_structured_llm", side_effect=RuntimeError("offline")),
            ):
                ctx = _fake_context()
                # Step 1: start -> tap "Use Priya Sharma"
                s1 = asyncio.run(bot_mod.onboarding_start(_fake_update("888002", callback_data="action:start_setup"), ctx))
                self.assertEqual(s1, bot_mod.STATE_NAME)

                s2 = asyncio.run(bot_mod.onboarding_name(_fake_update("888002", callback_data="onb:use_tg_name"), ctx))
                self.assertEqual(s2, bot_mod.STATE_HANDLE)

                # Step 2: skip handle
                s3 = asyncio.run(bot_mod.onboarding_handle(_fake_update("888002", callback_data="onb:skip_handle"), ctx))
                self.assertEqual(s3, bot_mod.STATE_AVATAR)

                # Step 3: skip photo
                s4 = asyncio.run(bot_mod.onboarding_avatar(_fake_update("888002", callback_data="onb:skip_avatar"), ctx))
                self.assertEqual(s4, bot_mod.STATE_TOPIC_MAGIC)

                # Step 4: 1 plain sentence
                s5 = asyncio.run(
                    bot_mod.onboarding_topic_magic(
                        _fake_update("888002", text="I help busy moms stay fit in 15 minutes a day"),
                        ctx,
                    )
                )
                self.assertEqual(s5, bot_mod.STATE_GOAL)

                # Step 5a: pick goal button -> Step 5b: pick vibe button
                s6 = asyncio.run(bot_mod.onboarding_goal(_fake_update("888002", callback_data="onb_goal:saves_and_shares"), ctx))
                self.assertEqual(s6, bot_mod.STATE_VOICE_STYLE)

                end = asyncio.run(bot_mod.onboarding_voice_style(_fake_update("888002", callback_data="onb_vibe:warm"), ctx))
                self.assertEqual(end, bot_mod.ConversationHandler.END)

                brand = store.get_brand_settings("888002", "default")
                self.assertTrue(brand.is_configured)
                self.assertEqual(brand.name, "Priya Sharma")
                self.assertEqual(brand.virality_strategy.get("primary_goal"), "saves_and_shares")
                self.assertEqual(brand.voice.get("archetype"), bot_mod.VIBE_PRESETS["warm"]["archetype"])
                self.assertEqual(len(brand.pillars), 3)


if __name__ == "__main__":
    unittest.main()
