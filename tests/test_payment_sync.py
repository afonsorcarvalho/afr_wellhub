# -*- coding: utf-8 -*-
"""Varredura de ausentes da sincronização: só as cobranças da assinatura listada."""

from .common import FakeAsaas, WellhubCase


class TestPaymentSyncAbsentSweep(WellhubCase):

    def _listing(self, items):
        calls = []

        def payments(params, _body):
            calls.append(params)
            return {"data": items, "hasMore": False}

        fake = self.patch_asaas(FakeAsaas({("GET", "/v3/payments"): payments}))
        return fake, calls

    def _status(self, pid):
        return self.env["wellhub.asaas.payment"].search(
            [("asaas_payment_id", "=", pid)]
        ).status

    def test_subscription_scoped_sweep_spares_retired_subscription(self):
        collab = self.collab
        collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": "sub_new"}
        )
        collab._retire_subscription("sub_old")
        self.make_payment("pay_old_paid", "RECEIVED", self.days_ago(40), sub="sub_old")
        self.make_payment("pay_older_paid", "CONFIRMED", self.days_ago(70), sub="sub_older")
        self.make_payment("pay_new_gone", "PENDING", self.days_ago(-5), sub="sub_new")
        self.make_payment("pay_new_blank", "PENDING", self.days_ago(-6), sub="")
        self._listing(
            [
                {
                    "id": "pay_new_seen",
                    "customer": "cus_1",
                    "subscription": "sub_new",
                    "status": "CONFIRMED",
                    "value": 78.9,
                    "dueDate": str(self.days_ago(0)),
                }
            ]
        )
        collab._sync_payments_from_asaas_impl()
        self.assertEqual(self._status("pay_old_paid"), "RECEIVED")
        self.assertEqual(self._status("pay_older_paid"), "CONFIRMED")
        self.assertEqual(self._status("pay_new_gone"), "EXCLUDED")
        self.assertEqual(self._status("pay_new_blank"), "EXCLUDED")
        self.assertEqual(self._status("pay_new_seen"), "CONFIRMED")

    def test_subscription_scoped_sweep_spares_paid_blank_subscription_payments(self):
        collab = self.collab
        collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": "sub_new"}
        )
        self.make_payment("pay_blank_rec", "RECEIVED", self.days_ago(40), sub="")
        self.make_payment("pay_blank_conf", "CONFIRMED", self.days_ago(41), sub="")
        self.make_payment("pay_blank_cash", "RECEIVED_IN_CASH", self.days_ago(42), sub="")
        self.make_payment("pay_blank_pend", "PENDING", self.days_ago(-5), sub="")
        self.make_payment("pay_blank_over", "OVERDUE", self.days_ago(5), sub="")
        self._listing([])
        collab._sync_payments_from_asaas_impl()
        self.assertEqual(self._status("pay_blank_rec"), "RECEIVED")
        self.assertEqual(self._status("pay_blank_conf"), "CONFIRMED")
        self.assertEqual(self._status("pay_blank_cash"), "RECEIVED_IN_CASH")
        self.assertEqual(self._status("pay_blank_pend"), "EXCLUDED")
        self.assertEqual(self._status("pay_blank_over"), "EXCLUDED")

    def test_customer_scoped_sweep_keeps_current_behavior(self):
        collab = self.collab
        collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": False}
        )
        self.make_payment("pay_gone", "PENDING", self.days_ago(-5), sub="sub_x")
        self._listing([])
        collab._sync_payments_from_asaas_impl()
        self.assertEqual(self._status("pay_gone"), "EXCLUDED")
