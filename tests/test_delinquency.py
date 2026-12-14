# -*- coding: utf-8 -*-
from .common import FakeAsaas, WellhubCase


class TestDelinquency(WellhubCase):

    def test_overdue_of_other_subscription_ignored(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10), sub="sub_older")
        self.make_payment("pay_b", "CONFIRMED", self.days_ago(40))
        self.assertIs(self.collab.is_delinquent, False)
        self.assertIs(self.collab.wellhub_subscription_active, True)

    def test_overdue_of_current_subscription_counts(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(3))
        self.assertIs(self.collab.is_delinquent, True)

    def test_standalone_payment_counts(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(3), sub="")
        self.assertIs(self.collab.is_delinquent, True)

    def test_remote_not_active_clears_delinquency(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(3))
        self.assertIs(self.collab.is_delinquent, True)
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_remote_status": "DELETED"}
        )
        self.assertIs(self.collab.is_delinquent, False)
        self.assertIs(self.collab.wellhub_subscription_active, False)

    def test_received_in_cash_counts_as_paid(self):
        self.make_payment("pay_a", "RECEIVED_IN_CASH", self.days_ago(3))
        self.assertIs(self.collab.wellhub_subscription_active, True)

    def test_webhook_does_not_readopt_retired_subscription(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": "sub_new"}
        )
        self.collab._retire_subscription("sub_old")
        self.assertEqual(self.collab._retired_subscription_ids(), {"sub_old"})
        fake = self.patch_asaas(FakeAsaas())
        self.env["wellhub.collaborator"]._webhook_process_payment(
            {
                "id": "pay_x",
                "subscription": "sub_old",
                "customer": "cus_1",
                "status": "OVERDUE",
                "value": 78.9,
                "dueDate": "2026-12-01",
            }
        )
        self.assertEqual(self.collab.asaas_subscription_id, "sub_new")
        mirrored = self.env["wellhub.asaas.payment"].search(
            [("asaas_payment_id", "=", "pay_x")]
        )
        self.assertEqual(mirrored.collaborator_id, self.collab)
        self.assertEqual(fake.calls, [])

    def test_paid_on_retired_subscription_keeps_active_after_refund(self):
        """Troca com cobrança dupla: a antiga foi paga e a 1ª da nova, estornada."""
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": "sub_new"}
        )
        self.collab._retire_subscription("sub_old")
        self.make_payment("pay_a", "CONFIRMED", self.days_ago(3), sub="sub_old")
        self.make_payment("pay_n1", "REFUNDED", self.today(), sub="sub_new")
        self.assertIs(self.collab.wellhub_subscription_active, True)
        self.assertIs(self.collab.is_delinquent, False)

    def test_old_paid_on_retired_subscription_does_not_count(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": "sub_new"}
        )
        self.collab._retire_subscription("sub_old")
        self.make_payment("pay_a", "CONFIRMED", self.days_ago(40), sub="sub_old")
        self.assertIs(self.collab.wellhub_subscription_active, False)

    def test_paid_on_unrelated_subscription_does_not_count(self):
        self.make_payment("pay_a", "CONFIRMED", self.days_ago(3), sub="sub_other")
        self.assertIs(self.collab.wellhub_subscription_active, False)
