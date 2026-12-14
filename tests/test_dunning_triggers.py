# -*- coding: utf-8 -*-
"""Disparos automáticos do e-mail de regularização (webhook e cron), atrás do parâmetro."""

from unittest.mock import patch

from odoo import fields

from .common import WellhubCase

ICP_KEY = "afr_wellhub.dunning_auto_send"
CRON_XMLID = "afr_wellhub.ir_cron_sync_asaas_payments"


class TestDunningTriggers(WellhubCase):

    def _enable(self, value="true"):
        self.env["ir.config_parameter"].sudo().set_param(ICP_KEY, value)

    def _payment_dict(self, pid="pay_1", sub="sub_old"):
        return {
            "id": pid,
            "customer": "cus_1",
            "subscription": sub,
            "status": "OVERDUE",
            "value": 78.9,
            "dueDate": fields.Date.to_string(self.days_ago(3)),
            "billingType": "CREDIT_CARD",
        }

    def _webhook(self, event, payment=None):
        """Roda o handler do webhook com ``_trigger`` e ``_dunning_send`` espionados."""
        Cron = type(self.env["ir.cron"])
        Collab = self.registry["wellhub.collaborator"]
        with patch.object(Cron, "_trigger") as trigger, patch.object(
            Collab, "_dunning_send"
        ) as send:
            self.env["wellhub.collaborator"]._webhook_process_payment(
                payment or self._payment_dict(), event
            )
        return trigger, send

    def test_webhook_overdue_triggers_when_enabled(self):
        self._enable()
        trigger, send = self._webhook("PAYMENT_OVERDUE")
        self.assertEqual(trigger.call_count, 1)
        send.assert_not_called()

    def test_webhook_capture_refused_triggers_when_enabled(self):
        self._enable()
        trigger, send = self._webhook("PAYMENT_CREDIT_CARD_CAPTURE_REFUSED")
        self.assertEqual(trigger.call_count, 1)
        send.assert_not_called()

    def test_webhook_disabled_no_trigger(self):
        trigger, send = self._webhook("PAYMENT_OVERDUE")
        trigger.assert_not_called()
        send.assert_not_called()

    def test_webhook_explicit_false_no_trigger(self):
        self._enable("False")
        trigger, _send = self._webhook("PAYMENT_OVERDUE")
        trigger.assert_not_called()

    def test_webhook_other_event_no_trigger(self):
        self._enable()
        trigger, send = self._webhook("PAYMENT_CONFIRMED")
        trigger.assert_not_called()
        send.assert_not_called()

    def test_webhook_retired_subscription_no_trigger(self):
        self._enable()
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_retired_subscription_ids": "sub_gone"}
        )
        trigger, send = self._webhook(
            "PAYMENT_OVERDUE", self._payment_dict("pay_old", sub="sub_gone")
        )
        trigger.assert_not_called()
        send.assert_not_called()

    def test_webhook_payment_without_subscription_no_trigger(self):
        self._enable()
        payment = self._payment_dict("pay_loose", sub="")
        trigger, _send = self._webhook("PAYMENT_OVERDUE", payment)
        trigger.assert_not_called()

    def test_webhook_unknown_collaborator_no_trigger(self):
        self._enable()
        payment = self._payment_dict("pay_x", sub="sub_unknown")
        payment["customer"] = "cus_unknown"
        trigger, _send = self._webhook("PAYMENT_OVERDUE", payment)
        trigger.assert_not_called()

    def test_webhook_event_defaults_to_none(self):
        self._enable()
        Cron = type(self.env["ir.cron"])
        with patch.object(Cron, "_trigger") as trigger:
            self.env["wellhub.collaborator"]._webhook_process_payment(
                self._payment_dict()
            )
        trigger.assert_not_called()

    def _make_delinquent_pair(self):
        other = self.env["wellhub.collaborator"].with_context(
            afr_wellhub_skip_asaas_sync=True
        ).create(
            {
                "name": "Colaborador Em Dia",
                "email": "emdia@example.com",
                "phone": "98999990001",
                "cpf_cnpj": "11144477735",
                "wellhub_subscription_enrolled": True,
                "billing_type": "CREDIT_CARD",
                "subscription_value": 78.9,
                "asaas_customer_id": "cus_2",
                "asaas_subscription_id": "sub_2",
            }
        )
        self.make_payment("pay_late", "OVERDUE", self.days_ago(3))
        self.assertTrue(self.collab.is_delinquent)
        self.assertFalse(other.is_delinquent)
        return other

    def _run_cron(self, send_side_effect=None):
        Collab = self.registry["wellhub.collaborator"]
        sent = []

        def fake_send(rec, force=False):
            sent.append(rec.id)
            if send_side_effect:
                send_side_effect(rec)
            return "single"

        with patch.object(
            Collab, "_sync_payments_from_asaas_impl", lambda rec: None
        ), patch.object(Collab, "_dunning_send", fake_send), patch.object(
            Collab, "_cron_commit"
        ) as commit:
            self.env["wellhub.collaborator"].cron_update_asaas_payment_statuses()
        return sent, commit

    def test_cron_triggers_for_delinquent_only(self):
        self._enable()
        other = self._make_delinquent_pair()
        sent, _commit = self._run_cron()
        self.assertIn(self.collab.id, sent)
        self.assertNotIn(other.id, sent)
        self.assertEqual(sent.count(self.collab.id), 1)

    def test_cron_disabled_sends_nothing(self):
        self._make_delinquent_pair()
        sent, _commit = self._run_cron()
        self.assertEqual(sent, [])

    def test_cron_failure_isolated_and_commits_per_collaborator(self):
        self._enable()
        other = self._make_delinquent_pair()
        # Torna o segundo também inadimplente.
        self.env["wellhub.asaas.payment"].create(
            {
                "asaas_payment_id": "pay_late_2",
                "collaborator_id": other.id,
                "asaas_customer_id": "cus_2",
                "asaas_subscription_id": "sub_2",
                "status": "OVERDUE",
                "value": 78.9,
                "due_date": self.days_ago(2),
            }
        )
        self.assertTrue(other.is_delinquent)
        first_id = min(self.collab.id, other.id)

        def boom_on_first(rec):
            if rec.id == first_id:
                raise ValueError("boom")

        sent, commit = self._run_cron(send_side_effect=boom_on_first)
        self.assertIn(self.collab.id, sent)
        self.assertIn(other.id, sent)
        # Uma falha não impede o commit nem o envio dos demais.
        self.assertGreaterEqual(commit.call_count, 2)
