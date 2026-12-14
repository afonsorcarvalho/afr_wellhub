# -*- coding: utf-8 -*-
from odoo.exceptions import UserError

from .common import FakeAsaas, WellhubCase


class TestReconcile(WellhubCase):

    def _collect(self):
        return self.collab._asaas_reconcile_collect()

    def test_collect_flags_deleted_subscription(self):
        fake = self.patch_asaas(
            FakeAsaas({("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "deleted": True}})
        )
        rows = self._collect()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["collaborator_id"], self.collab.id)
        self.assertEqual(row["local_subscription_id"], "sub_old")
        self.assertEqual(row["remote_status"], "DELETED")
        self.assertTrue(row["divergent"])
        self.assertTrue(fake.calls)
        self.assertTrue(all(c[0] == "GET" for c in fake.calls))

    def test_collect_flags_absent_payment(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        fake = self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "status": "ACTIVE"},
                    ("GET", "/v3/payments/pay_a"): FakeAsaas.NOT_FOUND,
                }
            )
        )
        row = self._collect()[0]
        self.assertEqual(row["remote_status"], "ACTIVE")
        self.assertEqual(
            row["payment_diffs"],
            [{"payment_id": "pay_a", "local_status": "OVERDUE", "remote_status": "ABSENT"}],
        )
        self.assertTrue(row["divergent"])
        self.assertTrue(all(c[0] == "GET" for c in fake.calls))

    def test_collect_flags_deleted_payment_despite_old_status(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "status": "ACTIVE"},
                    ("GET", "/v3/payments/pay_a"): {
                        "id": "pay_a", "status": "OVERDUE", "deleted": True,
                    },
                }
            )
        )
        diffs = self._collect()[0]["payment_diffs"]
        self.assertEqual(diffs[0]["remote_status"], "DELETED")

    def test_collect_clean_row_not_divergent(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "status": "ACTIVE"},
                    ("GET", "/v3/payments/pay_a"): {"id": "pay_a", "status": "OVERDUE"},
                }
            )
        )
        row = self._collect()[0]
        self.assertEqual(row["payment_diffs"], [])
        self.assertFalse(row["divergent"])

    def test_apply_marks_remote_status_and_clears_delinquency(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.collab.invalidate_recordset()
        self.assertTrue(self.collab.is_delinquent)
        fake = self.patch_asaas(
            FakeAsaas({("GET", "/v3/payments"): {"data": [], "hasMore": False}})
        )
        rows = [
            {
                "collaborator_id": self.collab.id,
                "name": self.collab.name,
                "local_subscription_id": "sub_old",
                "remote_status": "DELETED",
                "payment_diffs": [],
                "divergent": True,
            }
        ]
        self.env["wellhub.collaborator"]._asaas_reconcile_apply(rows)
        self.assertEqual(self.collab.asaas_subscription_remote_status, "DELETED")
        self.assertFalse(self.collab.is_delinquent)
        self.assertTrue(all(c[0] == "GET" for c in fake.calls))

    def test_apply_ignores_non_divergent_rows(self):
        fake = self.patch_asaas(FakeAsaas())
        rows = [
            {
                "collaborator_id": self.collab.id,
                "name": self.collab.name,
                "local_subscription_id": "sub_old",
                "remote_status": "ACTIVE",
                "payment_diffs": [],
                "divergent": False,
            }
        ]
        self.env["wellhub.collaborator"]._asaas_reconcile_apply(rows)
        self.assertFalse(self.collab.asaas_subscription_remote_status)
        self.assertEqual(fake.calls, [])

    def test_apply_skips_row_of_swapped_subscription(self):
        """Linha coletada antes de uma troca de cartão: o snapshot é de outra assinatura."""
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_id": "sub_new"}
        )
        fake = self.patch_asaas(FakeAsaas())
        rows = [
            {
                "collaborator_id": self.collab.id,
                "name": self.collab.name,
                "local_subscription_id": "sub_old",
                "remote_status": "DELETED",
                "payment_diffs": [],
                "divergent": True,
            }
        ]
        self.env["wellhub.collaborator"]._asaas_reconcile_apply(rows)
        self.assertFalse(self.collab.asaas_subscription_remote_status)
        self.assertEqual(fake.calls, [])

    def test_wizard_builds_report_and_applies(self):
        fake = self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "deleted": True},
                    ("GET", "/v3/payments"): {"data": [], "hasMore": False},
                }
            )
        )
        wiz = self.env["wellhub.asaas.reconcile.wizard"].create(
            self.env["wellhub.asaas.reconcile.wizard"].default_get(
                ["report_html", "rows_json", "divergent_count"]
            )
        )
        self.assertGreaterEqual(wiz.divergent_count, 1)
        self.assertIn("DELETED", wiz.report_html)
        action = wiz.action_apply()
        self.assertEqual(action["tag"], "display_notification")
        self.assertEqual(self.collab.asaas_subscription_remote_status, "DELETED")
        self.assertTrue(all(c[0] == "GET" for c in fake.calls))

    def _second_collab(self):
        return self.env["wellhub.collaborator"].with_context(
            afr_wellhub_skip_asaas_sync=True
        ).create(
            {
                "name": "Colaborador Dois",
                "email": "dois@example.com",
                "phone": "98999990001",
                "cpf_cnpj": "11144477735",
                "wellhub_subscription_enrolled": True,
                "billing_type": "CREDIT_CARD",
                "subscription_value": 78.9,
                "asaas_customer_id": "cus_2",
                "asaas_subscription_id": "sub_two",
            }
        )

    def _boom(self, params, body):
        raise UserError("Erro Asaas (503): indisponível")

    def test_collect_isolates_per_collaborator_errors(self):
        other = self._second_collab()
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): self._boom,
                    ("GET", "/v3/subscriptions/sub_two"): {"id": "sub_two", "status": "ACTIVE"},
                }
            )
        )
        rows = (self.collab | other)._asaas_reconcile_collect()
        by_id = {r["collaborator_id"]: r for r in rows}
        self.assertEqual(set(by_id), {self.collab.id, other.id})
        bad = by_id[self.collab.id]
        self.assertIn("503", bad["error"])
        self.assertFalse(bad["divergent"])
        self.assertIsNone(bad["remote_status"])
        good = by_id[other.id]
        self.assertNotIn("error", good)
        self.assertEqual(good["remote_status"], "ACTIVE")

    def test_collect_isolates_payment_get_error(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "status": "ACTIVE"},
                    ("GET", "/v3/payments/pay_a"): self._boom,
                }
            )
        )
        row = self._collect()[0]
        self.assertTrue(row["error"])
        self.assertFalse(row["divergent"])

    def test_apply_skips_error_rows(self):
        self.patch_asaas(
            FakeAsaas({("GET", "/v3/subscriptions/sub_old"): self._boom})
        )
        rows = self._collect()
        self.assertTrue(rows[0]["error"])
        fake = self.patch_asaas(FakeAsaas())
        self.env["wellhub.collaborator"]._asaas_reconcile_apply(rows)
        # Mesmo uma linha forjada como divergente, mas com erro, não grava nada.
        forged = dict(rows[0], divergent=True, remote_status="ERROR")
        self.env["wellhub.collaborator"]._asaas_reconcile_apply([forged])
        self.assertFalse(self.collab.asaas_subscription_remote_status)
        self.assertEqual(fake.calls, [])

    def test_wizard_shows_error_rows(self):
        self.patch_asaas(
            FakeAsaas({("GET", "/v3/subscriptions/sub_old"): self._boom})
        )
        vals = self.env["wellhub.asaas.reconcile.wizard"].default_get(["report_html"])
        self.assertIn("Não foi possível consultar", vals["report_html"])
