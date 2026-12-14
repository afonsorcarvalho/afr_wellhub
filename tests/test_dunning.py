# -*- coding: utf-8 -*-
"""E-mail de regularização: avaliação (relê o Asaas) e envio sem duplicar."""

from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.addons.mail.tests.common import MailCase

from .common import FakeAsaas, WellhubCase


class TestDunning(WellhubCase, MailCase):

    def _pay_dict(
        self, pid, due_days_ago, status="OVERDUE", sub="sub_old", billing_type="CREDIT_CARD"
    ):
        return {
            "id": pid,
            "customer": "cus_1",
            "subscription": sub,
            "status": status,
            "value": 78.9,
            "dueDate": fields.Date.to_string(self.days_ago(due_days_ago)),
            "invoiceUrl": "https://asaas/i/%s" % pid.split("_")[-1],
            "billingType": billing_type,
        }

    def _fake(self, payments, remote=None):
        remote = remote or {"status": "ACTIVE"}
        return self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): remote,
                    ("GET", "/v3/payments"): {"data": payments, "hasMore": False},
                }
            )
        )

    def _bodies(self, mails=None):
        mails = self._new_mails if mails is None else mails
        return {m.email_to: m.body_html for m in mails}

    def test_single_sends_both_paths(self):
        self._fake([self._pay_dict("pay_1", 3)])
        with self.mock_mail_gateway():
            state = self.collab._dunning_send()
        self.assertEqual(state, "single")
        self.assertEqual(len(self._new_mails), 1)
        mail = self._new_mails
        self.assertEqual(mail.email_to, "colab@example.com")
        self.assertIn("https://asaas/i/1", mail.body_html)
        self.assertIn("/afr_wellhub/cartao?token=", mail.body_html)
        self.assertTrue(self.collab.card_update_token)
        self.assertIn(self.collab.card_update_token, mail.body_html)
        delta = self.collab.card_update_token_expiry - fields.Datetime.now()
        self.assertAlmostEqual(delta.total_seconds(), 7 * 86400, delta=60)
        payment = self.env["wellhub.asaas.payment"].search(
            [("asaas_payment_id", "=", "pay_1")]
        )
        self.assertTrue(payment.dunning_email_sent_at)
        self.assertEqual(self.collab.asaas_subscription_remote_status, "ACTIVE")

    def test_auto_second_call_does_not_resend(self):
        self._fake([self._pay_dict("pay_1", 3)])
        with self.mock_mail_gateway():
            self.assertEqual(self.collab._dunning_send(), "single")
            self.assertEqual(self.collab._dunning_send(), "already_sent")
        self.assertEqual(len(self._new_mails), 1)

    def test_force_resend_regenerates_token(self):
        self._fake([self._pay_dict("pay_1", 3)])
        with self.mock_mail_gateway():
            self.collab._dunning_send()
            first = self.collab.card_update_token
            self.assertEqual(self.collab._dunning_send(force=True), "single")
        self.assertEqual(len(self._new_mails), 2)
        self.assertTrue(self.collab.card_update_token)
        self.assertNotEqual(self.collab.card_update_token, first)

    def test_new_overdue_after_first_send_is_sent_again(self):
        """Só o que já foi avisado conta: uma cobrança nova em aberto dispara novo envio."""
        fake = self._fake([self._pay_dict("pay_1", 40)])
        with self.mock_mail_gateway():
            self.assertEqual(self.collab._dunning_send(), "single")
            # A 1ª foi paga; surge outra em atraso.
            fake.routes[("GET", "/v3/payments")] = {
                "data": [self._pay_dict("pay_2", 2)],
                "hasMore": False,
            }
            self.assertEqual(self.collab._dunning_send(), "single")
        self.assertEqual(len(self._new_mails), 2)

    def test_multiple_hides_card_swap_and_alerts_admin(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "afr_wellhub.admin_notification_email", "adm@example.com"
        )
        self._fake([self._pay_dict("pay_1", 40), self._pay_dict("pay_2", 5)])
        with self.mock_mail_gateway():
            state = self.collab._dunning_send()
            again = self.collab._dunning_send()
        self.assertEqual(state, "multiple")
        self.assertEqual(again, "already_sent")
        self.assertEqual(len(self._new_mails), 2)
        bodies = self._bodies()
        self.assertEqual(set(bodies), {"colab@example.com", "adm@example.com"})
        colab_body = bodies["colab@example.com"]
        self.assertNotIn("/afr_wellhub/cartao", colab_body)
        self.assertIn("https://asaas/i/1", colab_body)
        self.assertIn("https://asaas/i/2", colab_body)
        self.assertIn("mais de uma mensalidade em aberto", colab_body)
        self.assertFalse(self.collab.card_update_token)
        self.assertIn("pay_1", bodies["adm@example.com"])
        self.assertIn("pay_2", bodies["adm@example.com"])

    def test_multiple_clears_previous_token(self):
        self.collab.card_update_token = "velho"
        self._fake([self._pay_dict("pay_1", 40), self._pay_dict("pay_2", 5)])
        with self.mock_mail_gateway():
            self.collab._dunning_send()
        self.assertFalse(self.collab.card_update_token)

    def test_mail_lists_only_evaluated_payments(self):
        """Cobrança local que o Asaas já não considera em aberto não vai no e-mail."""
        stale = self.make_payment("pay_stale", "OVERDUE", self.days_ago(60))
        stale.invoice_url = "https://asaas/i/stale"
        self._fake([self._pay_dict("pay_1", 3)])
        with self.mock_mail_gateway():
            state = self.collab._dunning_send()
        self.assertEqual(state, "single")
        self.assertEqual(len(self._new_mails), 1)
        body = self._new_mails.body_html
        self.assertNotIn("https://asaas/i/stale", body)
        self.assertIn("https://asaas/i/1", body)
        self.assertEqual(body.count("Pagar a fatura"), 1)
        self.assertIn("/afr_wellhub/cartao?token=", body)
        self.assertNotIn("mais de uma mensalidade em aberto", body)

    def test_inactive_sends_nothing(self):
        self.make_payment("pay_1", "OVERDUE", self.days_ago(3))
        self.assertTrue(self.collab.is_delinquent)
        self._fake([], remote={"deleted": True, "status": "INACTIVE"})
        with self.mock_mail_gateway():
            state = self.collab._dunning_send()
        self.assertEqual(state, "inactive")
        self.assertEqual(len(self._new_mails), 0)
        self.assertEqual(self.collab.asaas_subscription_remote_status, "DELETED")
        self.assertIs(self.collab.is_delinquent, False)

    def test_none_sends_nothing(self):
        self._fake([])
        with self.mock_mail_gateway():
            self.assertEqual(self.collab._dunning_send(force=True), "none")
        self.assertEqual(len(self._new_mails), 0)

    def test_button_none_raises(self):
        self._fake([])
        with self.mock_mail_gateway():
            with self.assertRaises(UserError):
                self.collab.action_send_dunning_email()
        self.assertEqual(len(self._new_mails), 0)

    def test_button_inactive_raises(self):
        self._fake([], remote={"status": "INACTIVE"})
        with self.mock_mail_gateway():
            with self.assertRaises(UserError):
                self.collab.action_send_dunning_email()
        self.assertEqual(len(self._new_mails), 0)

    def test_button_sends_and_notifies(self):
        self._fake([self._pay_dict("pay_1", 3)])
        with self.mock_mail_gateway():
            action = self.collab.action_send_dunning_email()
        self.assertEqual(action["tag"], "display_notification")
        self.assertEqual(len(self._new_mails), 1)

    def test_asaas_error_propagates_and_writes_nothing(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_remote_status": "ACTIVE"}
        )
        fake = self.patch_asaas(
            FakeAsaas({("GET", "/v3/subscriptions/sub_old"): self._boom})
        )
        with self.mock_mail_gateway():
            with self.assertRaises(UserError):
                self.collab._dunning_send()
        self.assertEqual(len(self._new_mails), 0)
        self.assertEqual(self.collab.asaas_subscription_remote_status, "ACTIVE")
        self.assertFalse(self.collab.card_update_token)
        self.assertEqual(len(fake.calls), 1)

    @staticmethod
    def _boom(params, body):
        raise UserError("Erro Asaas (503): indisponível")

    def test_card_update_url(self):
        self.collab.card_update_token = "abc"
        self.assertEqual(
            self.collab._card_update_url(),
            "%s/afr_wellhub/cartao?token=abc" % self.collab.get_base_url(),
        )

    def test_admin_template_goes_to_configured_address_without_forcing_send(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "afr_wellhub.admin_notification_email", "adm@example.com"
        )
        with self.mock_mail_gateway():
            self.collab._send_checkout_paid_admin_notification()
        self.assertEqual(len(self._new_mails), 1)
        self.assertEqual(self._new_mails.email_to, "adm@example.com")
        self.assertEqual(self._new_mails.state, "outgoing")

    # ---- cobrança em aberto que não é de cartão (I6) ----

    def test_boleto_overdue_is_not_card_and_sends_nothing(self):
        self._fake([self._pay_dict("pay_1", 3, billing_type="BOLETO")])
        with self.mock_mail_gateway():
            self.assertEqual(self.collab._dunning_send(), "not_card")
            self.assertEqual(self.collab._dunning_send(force=True), "not_card")
        self.assertEqual(len(self._new_mails), 0)
        self.assertFalse(self.collab.card_update_token)

    def test_button_not_card_raises(self):
        self._fake([self._pay_dict("pay_1", 3, billing_type="BOLETO")])
        with self.mock_mail_gateway():
            with self.assertRaises(UserError) as cm:
                self.collab.action_send_dunning_email()
        self.assertIn("não é de cartão de crédito", str(cm.exception))
        self.assertEqual(len(self._new_mails), 0)

    def test_non_card_ignored_next_to_card(self):
        self._fake(
            [
                self._pay_dict("pay_1", 40, billing_type="PIX"),
                self._pay_dict("pay_2", 3),
            ]
        )
        result = self.collab._dunning_evaluate()
        self.assertEqual(result["state"], "single")
        self.assertEqual(result["payments"].mapped("asaas_payment_id"), ["pay_2"])
