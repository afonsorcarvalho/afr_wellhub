# -*- coding: utf-8 -*-
"""Webhooks do Asaas ligados à troca de cartão (checkout de troca e cobranças da nova assinatura)."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.addons.mail.tests.common import MailCase

from .common import FakeAsaas, WellhubCase

PAID_SUBJECT = "pagou a assinatura"


class TestCardUpdateWebhooks(WellhubCase, MailCase):

    def setUp(self):
        super().setUp()
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "asaas_checkout_id": "chk_signup",
                "asaas_checkout_status": "PAID",
                "card_update_token": "tok_abc",
                "card_update_token_expiry": fields.Datetime.now() + timedelta(days=7),
                "card_update_pending": True,
                "card_update_checkout_id": "chk_cc",
                "card_update_checkout_url": "https://asaas/c/chk_cc",
                "card_update_checkout_expires_at": fields.Datetime.now()
                + timedelta(hours=1),
                "card_update_old_subscription_id": "sub_old",
                "card_update_old_payment_id": "pay_a",
                "card_update_started_at": fields.Datetime.now(),
            }
        )
        Collab = self.registry["wellhub.collaborator"]
        patcher = patch.object(Collab, "_card_update_complete", autospec=True)
        self.complete = patcher.start()
        self.addCleanup(patcher.stop)

    def _checkout(self, ext_ref=None, sub="sub_new", checkout_id="chk_cc"):
        data = {
            "id": checkout_id,
            "externalReference": ext_ref or "afr_wh_cc_%s" % self.collab.id,
            "customer": "cus_1",
        }
        if sub:
            data["subscription"] = {"id": sub}
        return data

    def _payment(self, status, sub="sub_new", checkout="chk_cc"):
        return {
            "id": "pay_n1",
            "customer": "cus_1",
            "subscription": sub,
            "checkoutSession": checkout,
            "status": status,
            "value": 78.9,
            "dueDate": fields.Date.to_string(self.today()),
            "billingType": "CREDIT_CARD",
        }

    def _paid_mails(self):
        return self._new_mails.filtered(lambda m: PAID_SUBJECT in (m.subject or ""))

    def _completed_with(self):
        return [c.args[1] for c in self.complete.call_args_list]

    # ---- checkout ----

    def test_checkout_paid_swap_calls_complete(self):
        self.patch_asaas(FakeAsaas())
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(), "CHECKOUT_PAID"
            )
        self.assertEqual(self._completed_with(), ["sub_new"])
        self.assertEqual(self._completed_checkout_ids(), ["chk_cc"])
        self.assertEqual(self.complete.call_args.args[0], self.collab)
        self.assertEqual(self.collab.asaas_checkout_status, "PAID")
        self.assertEqual(self.collab.asaas_checkout_id, "chk_signup")
        self.assertEqual(self.collab.asaas_subscription_id, "sub_old")
        self.assertFalse(self._paid_mails())

    def test_checkout_paid_swap_lookup_excludes_old(self):
        self.collab._retire_subscription("sub_ancient")
        seen = []

        def subs(params, _body):
            seen.append(params)
            return {"data": [{"id": "sub_ancient"}, {"id": "sub_old"}, {"id": "sub_new"}]}

        self.patch_asaas(FakeAsaas({("GET", "/v3/subscriptions"): subs}))
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(sub=None), "CHECKOUT_PAID"
            )
        self.assertEqual(self._completed_with(), ["sub_new"])
        self.assertEqual(
            seen[0].get("externalReference"), "afr_wh_sub_%s" % self.collab.id
        )

    def test_checkout_paid_swap_lookup_falls_back_to_customer(self):
        def subs(params, _body):
            if params.get("externalReference"):
                return {"data": [{"id": "sub_old"}]}
            self.assertEqual(params.get("customer"), "cus_1")
            return {"data": [{"id": "sub_old"}, {"id": "sub_new"}]}

        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions"): subs,
                    ("GET", "/v3/subscriptions/sub_new"): {
                        "id": "sub_new",
                        "externalReference": "afr_wh_sub_%s" % self.collab.id,
                    },
                }
            )
        )
        self.env["wellhub.collaborator"]._webhook_process_checkout(
            self._checkout(sub=None), "CHECKOUT_PAID"
        )
        self.assertEqual(self._completed_with(), ["sub_new"])

    def test_checkout_paid_swap_customer_fallback_skips_totalpass(self):
        def subs(params, _body):
            if params.get("externalReference"):
                return {"data": [{"id": "sub_old"}]}
            return {"data": [{"id": "sub_tp"}]}

        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions"): subs,
                    ("GET", "/v3/subscriptions/sub_tp"): {
                        "id": "sub_tp",
                        "externalReference": "afr_tp_sub_9",
                        "description": "[Assinatura recorrente TotalPass] X",
                    },
                }
            )
        )
        self.env["wellhub.collaborator"]._webhook_process_checkout(
            self._checkout(sub=None), "CHECKOUT_PAID"
        )
        self.complete.assert_not_called()
        self.assertTrue(self.collab.card_update_pending)

    def test_checkout_expired_swap_resets_url(self):
        self.patch_asaas(FakeAsaas())
        for event in ("CHECKOUT_EXPIRED", "CHECKOUT_CANCELED"):
            self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
                {
                    "card_update_checkout_id": "chk_cc",
                    "card_update_checkout_url": "https://asaas/c/chk_cc",
                    "card_update_started_at": fields.Datetime.now(),
                }
            )
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(), event
            )
            self.assertFalse(self.collab.card_update_checkout_id, event)
            self.assertFalse(self.collab.card_update_checkout_url, event)
            self.assertFalse(self.collab.card_update_checkout_expires_at, event)
            self.assertFalse(self.collab.card_update_started_at, event)
            # Abandono: a troca inteira é descartada (spec §5); o link do e-mail continua.
            self.assertFalse(self.collab.card_update_pending, event)
            self.assertFalse(self.collab.card_update_old_subscription_id, event)
            self.assertFalse(self.collab.card_update_old_payment_id, event)
            self.assertEqual(self.collab.card_update_token, "tok_abc", event)
            self.assertTrue(self.collab.card_update_token_expiry, event)
            self.assertEqual(self.collab.asaas_subscription_id, "sub_old", event)
            self.assertEqual(self.collab.asaas_checkout_status, "PAID", event)
            self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
                {"card_update_pending": True}
            )
        self.complete.assert_not_called()

    def _admin_swap_mails(self):
        return self._new_mails.filtered(
            lambda m: "precisa de conferência" in (m.subject or "")
        )

    def _completed_checkout_ids(self):
        return [c.kwargs.get("checkout_id") for c in self.complete.call_args_list]

    def test_checkout_stale_swap_expired_ignored(self):
        """Ref ``afr_wh_cc_`` de um checkout de troca antigo expirado: nada muda."""
        self.patch_asaas(FakeAsaas())
        for event in ("CHECKOUT_EXPIRED", "CHECKOUT_CANCELED", "CHECKOUT_CREATED"):
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(checkout_id="chk_cc_old"), event
            )
        self.assertTrue(self.collab.card_update_pending)
        self.assertEqual(self.collab.card_update_checkout_id, "chk_cc")
        self.assertEqual(self.collab.card_update_old_payment_id, "pay_a")
        self.assertEqual(self.collab.asaas_checkout_status, "PAID")
        self.assertEqual(self.collab.asaas_checkout_id, "chk_signup")
        self.complete.assert_not_called()

    def test_checkout_stale_swap_paid_while_pending_completes(self):
        """Checkout de troca antigo pago com troca pendente: é a troca; conclui com ele."""
        self.patch_asaas(FakeAsaas())
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(checkout_id="chk_cc_old", sub="sub_stale"), "CHECKOUT_PAID"
            )
        self.assertEqual(self._completed_with(), ["sub_stale"])
        self.assertEqual(self._completed_checkout_ids(), ["chk_cc_old"])
        self.assertEqual(self.complete.call_args.args[0], self.collab)
        self.assertEqual(self.collab.asaas_checkout_status, "PAID")
        self.assertEqual(self.collab.asaas_checkout_id, "chk_signup")
        self.assertFalse(self._paid_mails())

    def test_checkout_stale_swap_paid_without_pending_alerts_admin(self):
        """Checkout de troca antigo pago depois de outro já concluído: só avisa (cobrança dupla)."""
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "asaas_subscription_id": "sub_new",
                "card_update_pending": False,
                "card_update_checkout_id": False,
                "card_update_checkout_url": False,
                "card_update_old_subscription_id": False,
                "card_update_old_payment_id": False,
            }
        )
        self.patch_asaas(FakeAsaas())
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(checkout_id="chk_cc_old", sub="sub_stale"), "CHECKOUT_PAID"
            )
        self.complete.assert_not_called()
        self.assertEqual(self.collab.asaas_subscription_id, "sub_new")
        self.assertFalse(self.collab.card_update_pending)
        mails = self._admin_swap_mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("chk_cc_old", mails.body_html)
        self.assertIn("cobrança dupla", mails.body_html)
        notes = self.collab.message_ids.filtered(
            lambda m: "chk_cc_old" in (m.body or "") and not m.subject
        )
        self.assertEqual(len(notes), 1)
        self.assertFalse(self._paid_mails())
        # Reenvio do mesmo webhook: sem novo aviso nem nova nota.
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(checkout_id="chk_cc_old", sub="sub_stale"), "CHECKOUT_PAID"
            )
        self.assertFalse(self._admin_swap_mails())
        notes = self.collab.message_ids.filtered(
            lambda m: "chk_cc_old" in (m.body or "") and not m.subject
        )
        self.assertEqual(len(notes), 1)

    def test_checkout_completed_swap_resend_is_silent(self):
        """Reenvio do CHECKOUT_PAID da troca já concluída (assinatura dele é a vigente): nada."""
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "asaas_subscription_id": "sub_new",
                "card_update_pending": False,
                "card_update_checkout_id": False,
            }
        )
        self.patch_asaas(FakeAsaas())
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(), "CHECKOUT_PAID"
            )
        self.complete.assert_not_called()
        self.assertFalse(self._admin_swap_mails())

    def test_checkout_swap_found_by_checkout_id_without_ref(self):
        self.patch_asaas(FakeAsaas())
        data = self._checkout()
        data.pop("externalReference")
        self.env["wellhub.collaborator"]._webhook_process_checkout(data, "CHECKOUT_PAID")
        self.assertEqual(self._completed_with(), ["sub_new"])

    def test_totalpass_swap_checkout_ignored(self):
        self.patch_asaas(FakeAsaas())
        before = self.collab.read(
            ["asaas_checkout_status", "asaas_checkout_id", "card_update_checkout_id",
             "asaas_subscription_id", "asaas_customer_id"]
        )
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(
                    ext_ref="afr_tp_cc_%s" % self.collab.id, checkout_id="chk_tp"
                ),
                "CHECKOUT_PAID",
            )
            self.env["wellhub.collaborator"]._webhook_process_payment(
                self._payment("CONFIRMED", sub="sub_tp", checkout="chk_tp"),
                "PAYMENT_CONFIRMED",
            )
        self.collab.invalidate_recordset()
        self.assertEqual(self.collab.read(list(before[0].keys() - {"id"}))[0], before[0])
        self.complete.assert_not_called()
        self.assertFalse(
            self.env["wellhub.asaas.payment"].search([("asaas_payment_id", "=", "pay_n1")])
        )
        self.assertFalse(self._paid_mails())

    def test_signup_checkout_paid_unchanged(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "asaas_subscription_id": False,
                "asaas_checkout_status": "CREATED",
                "card_update_pending": False,
                "card_update_checkout_id": False,
            }
        )
        self.patch_asaas(
            FakeAsaas({("PUT", "/v3/subscriptions/sub_signup"): {"id": "sub_signup"}})
        )
        with self.mock_mail_gateway():
            self.env["wellhub.collaborator"]._webhook_process_checkout(
                self._checkout(
                    ext_ref="afr_wh_co_%s" % self.collab.id,
                    sub="sub_signup",
                    checkout_id="chk_signup",
                ),
                "CHECKOUT_PAID",
            )
        self.assertEqual(self.collab.asaas_subscription_id, "sub_signup")
        self.assertEqual(self.collab.asaas_checkout_status, "PAID")
        self.assertEqual(len(self._paid_mails()), 1)
        self.complete.assert_not_called()

    # ---- cobranças ----

    def test_payment_new_sub_pending_not_adopted(self):
        self.patch_asaas(FakeAsaas())
        self.env["wellhub.collaborator"]._webhook_process_payment(
            self._payment("PENDING"), "PAYMENT_CREATED"
        )
        self.assertEqual(self.collab.asaas_subscription_id, "sub_old")
        self.complete.assert_not_called()
        mirror = self.env["wellhub.asaas.payment"].search(
            [("asaas_payment_id", "=", "pay_n1")]
        )
        self.assertEqual(mirror.collaborator_id, self.collab)

    def test_payment_new_sub_refused_not_adopted(self):
        self.patch_asaas(FakeAsaas())
        self.env["wellhub.collaborator"]._webhook_process_payment(
            self._payment("PENDING"), "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED"
        )
        self.assertEqual(self.collab.asaas_subscription_id, "sub_old")
        self.complete.assert_not_called()

    def test_payment_new_sub_confirmed_completes(self):
        self.patch_asaas(FakeAsaas())
        self.env["wellhub.collaborator"]._webhook_process_payment(
            self._payment("CONFIRMED"), "PAYMENT_CONFIRMED"
        )
        self.assertEqual(self._completed_with(), ["sub_new"])
        self.assertEqual(self._completed_checkout_ids(), ["chk_cc"])
        self.assertTrue(
            self.env["wellhub.asaas.payment"].search([("asaas_payment_id", "=", "pay_n1")])
        )

    def _sub_is_ours_fake(self):
        return self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_new"): {
                        "id": "sub_new",
                        "externalReference": "afr_wh_sub_%s" % self.collab.id,
                    },
                }
            )
        )

    def test_payment_new_sub_pending_without_checkout_not_adopted(self):
        self._sub_is_ours_fake()
        for event in ("PAYMENT_CREATED", "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED"):
            self.env["wellhub.collaborator"]._webhook_process_payment(
                self._payment("PENDING", checkout=""), event
            )
            self.assertEqual(self.collab.asaas_subscription_id, "sub_old", event)
        self.complete.assert_not_called()
        mirror = self.env["wellhub.asaas.payment"].search(
            [("asaas_payment_id", "=", "pay_n1")]
        )
        self.assertEqual(mirror.collaborator_id, self.collab)

    def test_payment_new_sub_confirmed_without_checkout_completes(self):
        self._sub_is_ours_fake()
        self.env["wellhub.collaborator"]._webhook_process_payment(
            self._payment("CONFIRMED", checkout=""), "PAYMENT_CONFIRMED"
        )
        self.assertEqual(self._completed_with(), ["sub_new"])
        self.assertEqual(self._completed_checkout_ids(), [None])
        self.assertEqual(self.collab.asaas_subscription_id, "sub_old")
