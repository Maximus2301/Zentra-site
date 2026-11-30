"""
Unit tests for tiered plans, 7-day free trial, Telegram Stars (`XTR`) billing,
deep-link `/start <KEY|trial|plan_*>`, Razorpay/admin billing webhooks, and BrandCraft landing routes.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from Personal_Brand.core.tenant_store import PLAN_CATALOG, TenantStore
import Personal_Brand.hitl.onboarding_bot as bot_mod
import Personal_Brand.webhook_server as srv_mod


def _fake_msg(uid: str = "600001", text: str = ""):
    upd = MagicMock()
    upd.effective_user.id = int(uid)
    upd.effective_user.username = "founder_demo"
    upd.effective_user.first_name = "Aarav"
    upd.effective_user.last_name = "Mehta"
    upd.effective_chat.id = int(uid)
    upd.callback_query = None
    upd.message = MagicMock()
    upd.message.text = text
    upd.message.reply_html = AsyncMock()
    return upd


class TestTieredPlansAndTrial(unittest.TestCase):
    def test_one_time_free_trial_and_tiered_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            store = TenantStore(db_path=tp / "db.sqlite", tenants_root=tp / "tenants")

            ok, msg = store.start_free_trial("5001", telegram_username="u1")
            self.assertTrue(ok)
            q = store.get_quota_status("5001")
            self.assertEqual(q["plan"], "trial")
            self.assertEqual(q["daily_limit"], PLAN_CATALOG["trial"]["daily_limit"])
            self.assertEqual(q["max_brands"], PLAN_CATALOG["trial"]["max_brands"])

            # Expire manually and ensure second trial is blocked
            with store._connect() as conn:
                conn.execute("UPDATE users SET status = 'expired' WHERE telegram_user_id = '5001'")
            ok2, _ = store.start_free_trial("5001", telegram_username="u1")
            self.assertFalse(ok2)

            # Tiered key redemption upgrades limits
            code = store.generate_license_key(created_by="admin", plan="creator")
            self.assertTrue(code.startswith("CREATOR-"))
            red_ok, _ = store.redeem_license_key(code, "5001")
            self.assertTrue(red_ok)
            q2 = store.get_quota_status("5001")
            self.assertEqual(q2["plan"], "creator")
            self.assertEqual(q2["daily_limit"], 5)
            self.assertEqual(q2["max_brands"], 1)


class TestBotStarsAndDeepLinks(unittest.TestCase):
    def test_start_deeplink_key_and_stars_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            store = TenantStore(db_path=tp / "db.sqlite", tenants_root=tp / "tenants")
            code = store.generate_license_key(created_by="admin", plan="pro")

            with patch.object(bot_mod, "tenant_store", store):
                # Deep link `/start PRO-XXXX-XXXX` activates immediately
                ctx = MagicMock()
                ctx.args = [code]
                ctx.bot.send_invoice = AsyncMock()
                upd = _fake_msg("611001", text=f"/start {code}")
                asyncio.run(bot_mod.cmd_start(upd, ctx))
                active, _ = store.is_active_subscriber("611001")
                self.assertTrue(active)
                self.assertEqual(store.get_quota_status("611001")["plan"], "pro")

                # Deep link `/start plan_agency` triggers XTR invoice
                ctx2 = MagicMock()
                ctx2.args = ["plan_agency"]
                ctx2.bot.send_invoice = AsyncMock()
                upd2 = _fake_msg("611002", text="/start plan_agency")
                asyncio.run(bot_mod.cmd_start(upd2, ctx2))
                ctx2.bot.send_invoice.assert_awaited_once()
                inv_kwargs = ctx2.bot.send_invoice.call_args.kwargs
                self.assertEqual(inv_kwargs["currency"], "XTR")
                self.assertEqual(inv_kwargs["provider_token"], "")
                self.assertEqual(inv_kwargs["payload"], "sub:agency:611002")

                # Pre-checkout validation & successful payment activation
                pre_upd = MagicMock()
                pre_upd.pre_checkout_query.invoice_payload = "sub:agency:611002"
                pre_upd.pre_checkout_query.answer = AsyncMock()
                asyncio.run(bot_mod.handle_pre_checkout(pre_upd, ctx2))
                pre_upd.pre_checkout_query.answer.assert_awaited_with(ok=True)

                pay_upd = _fake_msg("611002")
                pay_upd.message.successful_payment.invoice_payload = "sub:agency:611002"
                asyncio.run(bot_mod.handle_successful_payment(pay_upd, ctx2))
                q_ag = store.get_quota_status("611002")
                self.assertEqual(q_ag["plan"], "agency")
                self.assertEqual(q_ag["max_brands"], 10)
                self.assertEqual(q_ag["daily_limit"], 40)


class TestWebhookBillingAndLanding(unittest.TestCase):
    def test_billing_endpoints_and_brandcraft_landing(self):
        from fastapi import HTTPException

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            store = TenantStore(db_path=tp / "db.sqlite", tenants_root=tp / "tenants")

            with (
                patch.object(srv_mod, "tenant_store", store),
                patch.object(srv_mod, "ADMIN_API_KEY", "test-admin-key"),
                patch.object(srv_mod, "RAZORPAY_WEBHOOK_SECRET", "rzp-secret-123"),
            ):
                # Landing page route works
                html_resp = asyncio.run(srv_mod.brandcraft_landing())
                self.assertIn(b"BrandCraft AI", html_resp.body)

                # Host-based brandcraft subdomain routing on `/`
                fake_req = MagicMock()
                fake_req.headers = {"host": "brandcraft.zentraai.in"}
                host_resp = asyncio.run(srv_mod.root_endpoint(fake_req))
                self.assertIn(b"@BrandCraftAIBot", host_resp.body)

                # Unauthorized billing key issue rejected
                with self.assertRaises(HTTPException) as exc:
                    asyncio.run(srv_mod.billing_issue_key(plan="creator", x_admin_key="wrong"))
                self.assertEqual(exc.exception.status_code, 403)

                # Authorized issue-key returns deep link
                issued = asyncio.run(
                    srv_mod.billing_issue_key(
                        plan="creator",
                        duration_days=30,
                        created_by="test",
                        x_admin_key="test-admin-key",
                        x_billing_secret=None,
                    )
                )
                self.assertTrue(issued["code"].startswith("CREATOR-"))
                self.assertIn(issued["code"], issued["activate_url"])

                # Razorpay webhook signature verification & activation
                body = json.dumps(
                    {
                        "event": "payment.captured",
                        "payload": {
                            "payment": {
                                "entity": {
                                    "notes": {"telegram_user_id": "622001", "plan": "pro"}
                                }
                            }
                        },
                    }
                ).encode("utf-8")
                sig = hmac.new(b"rzp-secret-123", body, hashlib.sha256).hexdigest()

                rzp_req = MagicMock()
                rzp_req.body = AsyncMock(return_value=body)
                rzp_req.json = AsyncMock(return_value=json.loads(body))
                res = asyncio.run(srv_mod.razorpay_webhook(rzp_req, x_razorpay_signature=sig))
                self.assertEqual(res["status"], "activated")
                self.assertEqual(store.get_quota_status("622001")["plan"], "pro")


if __name__ == "__main__":
    unittest.main()
