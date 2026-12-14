# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.exceptions import UserError

from .common import FakeAsaas, WellhubCase


class TestReconcile(WellhubCase):

    def setUp(self):
        super().setUp()
        # Sem espera entre GETs residuais nos testes.
        self.env["ir.config_parameter"].sudo().set_param(
            "afr_wellhub.reconcile_throttle_seconds", "0"
        )

    def _collect(self):
        return self.collab._asaas_reconcile_collect()

    @staticmethod
    def _pages(items, page_size=100):
        """Callable de rota paginada: fatia ``items`` por ``offset``/``limit``."""

        def route(params, body):
            params = params or {}
            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or page_size)
            limit = min(limit, page_size)
            chunk = items[offset:offset + limit]
            return {
                "data": chunk,
                "hasMore": offset + limit < len(items),
                "totalCount": len(items),
            }

        return route

    def _bulk(self, subs=(), overdue=(), pending=(), page_size=100, extra=None):
        """Rotas das listagens em massa usadas pelo collect."""
        subs_route = self._pages(list(subs), page_size)
        by_status = {
            "OVERDUE": self._pages(list(overdue), page_size),
            "PENDING": self._pages(list(pending), page_size),
        }

        def subs_listing(params, body):
            self.assertEqual((params or {}).get("includeDeleted"), "true")
            return subs_route(params, body)

        def payments_listing(params, body):
            params = params or {}
            if params.get("subscription"):
                # Ressincronização do apply (payments_list por assinatura).
                return {"data": [], "hasMore": False}
            status = params.get("status")
            self.assertIn(status, by_status, "listagem de cobranças sem filtro de status")
            return by_status[status](params, body)

        routes = {
            ("GET", "/v3/subscriptions"): subs_listing,
            ("GET", "/v3/payments"): payments_listing,
        }
        routes.update(extra or {})
        return FakeAsaas(routes)

    def _single_gets(self, fake):
        return [c for c in fake.calls if c[1].startswith("/v3/payments/")]

    def test_collect_flags_deleted_subscription(self):
        """Removida só aparece com includeDeleted: vem deleted=true/INACTIVE -> DELETED."""
        fake = self.patch_asaas(
            self._bulk(subs=[{"id": "sub_old", "deleted": True, "status": "INACTIVE"}])
        )
        rows = self._collect()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["collaborator_id"], self.collab.id)
        self.assertEqual(row["local_subscription_id"], "sub_old")
        self.assertEqual(row["remote_status"], "DELETED")
        self.assertTrue(row["divergent"])
        self.assertNotIn("error", row)
        self.assertTrue(fake.calls)
        self.assertTrue(all(c[0] == "GET" for c in fake.calls))
        self.assertFalse(
            [c for c in fake.calls if c[1].startswith("/v3/subscriptions/")],
            "não deve consultar a assinatura individualmente",
        )

    def test_collect_subscription_absent_from_listing_is_not_found(self):
        """Ausente da listagem e 404 no GET de confirmação -> NOT_FOUND."""
        fake = self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_other", "status": "ACTIVE"}],
                extra={("GET", "/v3/subscriptions/sub_old"): FakeAsaas.NOT_FOUND},
            )
        )
        row = self._collect()[0]
        self.assertEqual(row["remote_status"], "NOT_FOUND")
        self.assertTrue(row["divergent"])
        self.assertEqual(
            len([c for c in fake.calls if c[1] == "/v3/subscriptions/sub_old"]), 1
        )

    def test_collect_subscription_absent_from_listing_confirmed_active(self):
        """Ausência na listagem não basta: o GET individual diz ACTIVE -> não divergente."""
        self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_other", "status": "ACTIVE"}],
                extra={
                    ("GET", "/v3/subscriptions/sub_old"): {"id": "sub_old", "status": "ACTIVE"},
                },
            )
        )
        row = self._collect()[0]
        self.assertNotIn("error", row)
        self.assertEqual(row["remote_status"], "ACTIVE")
        self.assertFalse(row["divergent"])

    def test_collect_empty_listing_body_yields_error_rows(self):
        """HTTP 200 com corpo ``{}`` na listagem de assinaturas: tudo erro, nada divergente."""
        other = self._second_collab()
        fake = self._bulk()
        fake.routes[("GET", "/v3/subscriptions")] = {}
        self.patch_asaas(fake)
        rows = (self.collab | other)._asaas_reconcile_collect()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertTrue(row.get("error"))
            self.assertFalse(row["divergent"])

    def _pay(self, collab, pid, status="OVERDUE"):
        return self.env["wellhub.asaas.payment"].create(
            {
                "asaas_payment_id": pid,
                "collaborator_id": collab.id,
                "asaas_customer_id": collab.asaas_customer_id,
                "asaas_subscription_id": collab.asaas_subscription_id,
                "status": status,
                "value": 78.9,
                "due_date": self.days_ago(10),
            }
        )

    def _rate_limited(self, params, body):
        from odoo.addons.afr_wellhub.models.asaas_api import AsaasRateLimited

        raise AsaasRateLimited("Erro Asaas (429): acesso temporariamente bloqueado")

    def test_collect_stops_all_requests_on_429(self):
        a = self._second_collab("a")
        b = self._second_collab("b")
        self._pay(a, "pay_a")
        self._pay(b, "pay_b")
        fake = self.patch_asaas(
            self._bulk(
                subs=[
                    {"id": "sub_old", "status": "ACTIVE"},
                    {"id": "sub_twoa", "status": "ACTIVE"},
                    {"id": "sub_twob", "status": "ACTIVE"},
                ],
                extra={
                    ("GET", "/v3/payments/pay_a"): self._rate_limited,
                    ("GET", "/v3/payments/pay_b"): {"id": "pay_b", "status": "RECEIVED"},
                },
            )
        )
        rows = (self.collab | a | b)._asaas_reconcile_collect()
        by_id = {r["collaborator_id"]: r for r in rows}
        self.assertEqual(set(by_id), {self.collab.id, a.id, b.id})
        first = by_id[self.collab.id]
        self.assertNotIn("error", first)
        self.assertEqual(first["remote_status"], "ACTIVE")
        for rec in (a, b):
            self.assertIn("429", by_id[rec.id]["error"])
            self.assertFalse(by_id[rec.id]["divergent"])
        self.assertEqual(fake.calls[-1][1], "/v3/payments/pay_a")
        self.assertFalse([c for c in fake.calls if c[1] == "/v3/payments/pay_b"])

    def test_collect_caps_single_gets(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "afr_wellhub.reconcile_max_single_gets", "1"
        )
        a = self._second_collab("a")
        b = self._second_collab("b")
        self._pay(a, "pay_a")
        fake = self.patch_asaas(
            self._bulk(
                subs=[
                    {"id": "sub_old", "status": "ACTIVE"},
                    {"id": "sub_twob", "status": "ACTIVE"},
                ],
                extra={
                    # sub_twoa ausente da listagem: o GET de confirmação gasta a cota.
                    ("GET", "/v3/subscriptions/sub_twoa"): {"id": "sub_twoa", "status": "ACTIVE"},
                },
            )
        )
        self.make_payment("pay_c", "OVERDUE", self.days_ago(10))
        rows = (a | self.collab | b)._asaas_reconcile_collect()
        by_id = {r["collaborator_id"]: r for r in rows}
        # a: confirmação usou a única consulta; o residual pay_a já estoura a cota.
        self.assertIn("limite de consultas individuais atingido", by_id[a.id]["error"])
        self.assertIn("limite de consultas individuais atingido", by_id[self.collab.id]["error"])
        self.assertFalse(by_id[a.id]["divergent"])
        # b não precisa de consulta individual: segue normal.
        self.assertNotIn("error", by_id[b.id])
        self.assertFalse(by_id[b.id]["divergent"])
        self.assertEqual(self._single_gets(fake), [])
        self.assertEqual(
            len([c for c in fake.calls if c[1].startswith("/v3/subscriptions/")]), 1
        )

    def test_collect_throttle_rejects_non_finite(self):
        icp = self.env["ir.config_parameter"].sudo()
        for raw in ("inf", "nan", "-inf", "abc"):
            icp.set_param("afr_wellhub.reconcile_throttle_seconds", raw)
            self.assertEqual(self.collab._asaas_reconcile_throttle(), 0.5, raw)
        icp.set_param("afr_wellhub.reconcile_throttle_seconds", "-1")
        self.assertEqual(self.collab._asaas_reconcile_throttle(), 0.0)

    def test_collect_flags_absent_payment(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        fake = self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                extra={("GET", "/v3/payments/pay_a"): FakeAsaas.NOT_FOUND},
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
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                # Removida: a listagem a ignora mesmo com status OVERDUE -> cai no residual.
                overdue=[{"id": "pay_a", "status": "OVERDUE", "deleted": True}],
                extra={
                    ("GET", "/v3/payments/pay_a"): {
                        "id": "pay_a", "status": "OVERDUE", "deleted": True,
                    },
                },
            )
        )
        diffs = self._collect()[0]["payment_diffs"]
        self.assertEqual(diffs[0]["remote_status"], "DELETED")

    def test_collect_payment_in_open_list_needs_no_single_get(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        fake = self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                overdue=[{"id": "pay_a", "status": "OVERDUE"}],
            )
        )
        row = self._collect()[0]
        self.assertEqual(row["payment_diffs"], [])
        self.assertFalse(row["divergent"])
        self.assertEqual(self._single_gets(fake), [])

    def test_collect_pending_local_found_overdue_remote(self):
        self.make_payment("pay_a", "PENDING", self.today())
        fake = self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                overdue=[{"id": "pay_a", "status": "OVERDUE"}],
            )
        )
        row = self._collect()[0]
        self.assertEqual(
            row["payment_diffs"],
            [{"payment_id": "pay_a", "local_status": "PENDING", "remote_status": "OVERDUE"}],
        )
        self.assertEqual(self._single_gets(fake), [])

    def test_collect_residue_payment_single_get_received(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        fake = self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                extra={("GET", "/v3/payments/pay_a"): {"id": "pay_a", "status": "RECEIVED"}},
            )
        )
        row = self._collect()[0]
        self.assertEqual(
            row["payment_diffs"],
            [{"payment_id": "pay_a", "local_status": "OVERDUE", "remote_status": "RECEIVED"}],
        )
        self.assertTrue(row["divergent"])
        self.assertEqual(len(self._single_gets(fake)), 1)

    def test_collect_residue_throttle_sleeps_between_calls(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "afr_wellhub.reconcile_throttle_seconds", "0.25"
        )
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.make_payment("pay_b", "OVERDUE", self.days_ago(5))
        self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                extra={
                    ("GET", "/v3/payments/pay_a"): {"id": "pay_a", "status": "RECEIVED"},
                    ("GET", "/v3/payments/pay_b"): {"id": "pay_b", "status": "RECEIVED"},
                },
            )
        )
        with patch(
            "odoo.addons.afr_wellhub.models.wellhub_collaborator.time.sleep"
        ) as sleep:
            self._collect()
        # Duas cobranças residuais: uma pausa, entre elas (não antes da primeira).
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(sleep.call_args.args, (0.25,))

    def test_collect_residue_throttle_default(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "afr_wellhub.reconcile_throttle_seconds", False
        )
        self.assertEqual(self.collab._asaas_reconcile_throttle(), 0.5)

    def test_collect_consumes_all_pages(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        subs = [{"id": "sub_x%d" % i, "status": "ACTIVE"} for i in range(2)]
        subs.append({"id": "sub_old", "status": "ACTIVE"})
        overdue = [
            {"id": "pay_x", "status": "OVERDUE"},
            {"id": "pay_y", "status": "OVERDUE"},
            {"id": "pay_a", "status": "OVERDUE"},
        ]
        fake = self.patch_asaas(
            self._bulk(subs=subs, overdue=overdue, page_size=2)
        )
        row = self._collect()[0]
        self.assertEqual(row["remote_status"], "ACTIVE")
        self.assertEqual(row["payment_diffs"], [])
        sub_pages = [c for c in fake.calls if c[1] == "/v3/subscriptions"]
        self.assertEqual([c[2]["offset"] for c in sub_pages], [0, 2])
        overdue_pages = [
            c for c in fake.calls
            if c[1] == "/v3/payments" and c[2].get("status") == "OVERDUE"
        ]
        self.assertEqual([c[2]["offset"] for c in overdue_pages], [0, 2])
        self.assertEqual(self._single_gets(fake), [])

    def test_collect_request_count_independent_of_scope_size(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        others = self.env["wellhub.collaborator"]
        for i in range(4):
            others |= self._second_collab(suffix=str(i))
        subs = [{"id": "sub_old", "status": "ACTIVE"}] + [
            {"id": o.asaas_subscription_id, "status": "ACTIVE"} for o in others
        ]
        overdue = [{"id": "pay_a", "status": "OVERDUE"}]

        fake_one = self.patch_asaas(self._bulk(subs=subs, overdue=overdue))
        rows_one = self.collab._asaas_reconcile_collect()
        fake_many = self.patch_asaas(self._bulk(subs=subs, overdue=overdue))
        rows_many = (self.collab | others)._asaas_reconcile_collect()
        self.assertEqual(len(rows_one), 1)
        self.assertEqual(len(rows_many), 5)
        self.assertFalse(any(r["divergent"] for r in rows_many))
        self.assertEqual(len(fake_one.calls), len(fake_many.calls))

    def test_collect_clean_row_not_divergent(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                overdue=[{"id": "pay_a", "status": "OVERDUE"}],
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
            self._bulk(subs=[{"id": "sub_old", "deleted": True, "status": "INACTIVE"}])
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

    def _second_collab(self, suffix=""):
        return self.env["wellhub.collaborator"].with_context(
            afr_wellhub_skip_asaas_sync=True
        ).create(
            {
                "name": "Colaborador Dois%s" % suffix,
                "email": "dois%s@example.com" % suffix,
                "phone": "98999990001",
                "cpf_cnpj": "11144477735",
                "wellhub_subscription_enrolled": True,
                "billing_type": "CREDIT_CARD",
                "subscription_value": 78.9,
                "asaas_customer_id": "cus_2%s" % suffix,
                "asaas_subscription_id": "sub_two%s" % suffix,
            }
        )

    def _boom(self, params, body):
        raise UserError("Erro Asaas (503): indisponível")

    def _bulk_boom(self, **kw):
        """Listagem de assinaturas falha (ex.: 429): nenhuma linha pode virar NOT_FOUND."""
        fake = self._bulk(**kw)
        fake.routes[("GET", "/v3/subscriptions")] = self._boom
        return fake

    def test_collect_bulk_failure_yields_error_rows_only(self):
        other = self._second_collab()
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(self._bulk_boom())
        rows = (self.collab | other)._asaas_reconcile_collect()
        by_id = {r["collaborator_id"]: r for r in rows}
        self.assertEqual(set(by_id), {self.collab.id, other.id})
        for row in rows:
            self.assertIn("503", row["error"])
            self.assertFalse(row["divergent"])
            self.assertIsNone(row["remote_status"])
            self.assertEqual(row["payment_diffs"], [])
        self.assertEqual(by_id[other.id]["local_subscription_id"], "sub_two")
        fake = self.patch_asaas(FakeAsaas())
        self.env["wellhub.collaborator"]._asaas_reconcile_apply(rows)
        self.assertFalse(self.collab.asaas_subscription_remote_status)
        self.assertFalse(other.asaas_subscription_remote_status)
        self.assertEqual(fake.calls, [])

    def test_collect_payments_bulk_failure_yields_error_rows_only(self):
        fake = self._bulk(subs=[{"id": "sub_old", "status": "ACTIVE"}])
        fake.routes[("GET", "/v3/payments")] = self._boom
        self.patch_asaas(fake)
        row = self._collect()[0]
        self.assertIn("503", row["error"])
        self.assertFalse(row["divergent"])

    def test_collect_isolates_per_collaborator_errors(self):
        """Falha no GET residual de um colaborador não contamina o outro."""
        other = self._second_collab()
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(
            self._bulk(
                subs=[
                    {"id": "sub_old", "status": "ACTIVE"},
                    {"id": "sub_two", "status": "ACTIVE"},
                ],
                extra={("GET", "/v3/payments/pay_a"): self._boom},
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
        self.assertFalse(good["divergent"])

    def test_collect_isolates_payment_get_error(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(10))
        self.patch_asaas(
            self._bulk(
                subs=[{"id": "sub_old", "status": "ACTIVE"}],
                extra={("GET", "/v3/payments/pay_a"): self._boom},
            )
        )
        row = self._collect()[0]
        self.assertTrue(row["error"])
        self.assertFalse(row["divergent"])

    def test_apply_skips_error_rows(self):
        self.patch_asaas(self._bulk_boom())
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
        self.patch_asaas(self._bulk_boom())
        vals = self.env["wellhub.asaas.reconcile.wizard"].default_get(["report_html"])
        self.assertIn("Não foi possível consultar", vals["report_html"])
