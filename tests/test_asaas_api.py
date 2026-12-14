# -*- coding: utf-8 -*-
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError

from .common import FakeAsaas, WellhubCase


class TestAsaasApi(WellhubCase):

    def setUp(self):
        super().setUp()
        self.api = self.env["afr.wellhub.asaas.api"]

    def test_payment_delete_and_refund_paths(self):
        fake = self.patch_asaas(
            FakeAsaas(
                {
                    ("DELETE", "/v3/payments/pay_1"): {"deleted": True, "id": "pay_1"},
                    ("POST", "/v3/payments/pay_2/refund"): {"id": "pay_2", "status": "REFUNDED"},
                }
            )
        )
        self.assertEqual(self.api.payment_delete("pay_1")["id"], "pay_1")
        self.assertEqual(self.api.payment_refund("pay_2")["status"], "REFUNDED")
        self.assertEqual(
            [(c[0], c[1]) for c in fake.calls],
            [("DELETE", "/v3/payments/pay_1"), ("POST", "/v3/payments/pay_2/refund")],
        )
        # Estorno total: sem corpo.
        self.assertIsNone(fake.calls[1][3])

    def test_fetch_status_variants(self):
        fake = self.patch_asaas(
            FakeAsaas({("GET", "/v3/subscriptions/sub_a"): {"status": "active"}})
        )
        self.assertEqual(self.api.subscription_fetch_status("sub_a"), "ACTIVE")
        fake.routes[("GET", "/v3/subscriptions/sub_a")] = {
            "deleted": True,
            "status": "ACTIVE",
        }
        self.assertEqual(self.api.subscription_fetch_status("sub_a"), "DELETED")
        fake.routes[("GET", "/v3/subscriptions/sub_a")] = FakeAsaas.NOT_FOUND
        self.assertEqual(self.api.subscription_fetch_status("sub_a"), "NOT_FOUND")

    def test_open_payments_rule(self):
        today = self.today()
        iso = lambda d: d.isoformat()  # noqa: E731
        items = [
            {"id": "p_future", "status": "PENDING", "dueDate": iso(self.days_ago(-1))},
            {"id": "p_confirmed", "status": "CONFIRMED", "dueDate": iso(self.days_ago(5))},
            {"id": "p_today", "status": "PENDING", "dueDate": iso(today)},
            {"id": "p_overdue_deleted", "status": "OVERDUE", "dueDate": iso(self.days_ago(9)),
             "deleted": True},
            {"id": "p_overdue", "status": "OVERDUE", "dueDate": iso(self.days_ago(20))},
            {"id": "p_yesterday", "status": "PENDING", "dueDate": iso(self.days_ago(1))},
        ]
        fake = self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/payments"): lambda params, body: {
                        "data": items,
                        "hasMore": False,
                    }
                }
            )
        )
        result = self.api.subscription_open_payments("sub_old")
        self.assertEqual(
            [p["id"] for p in result], ["p_overdue", "p_yesterday", "p_today"]
        )
        # Sempre filtra por assinatura (sem filtro o Asaas lista a conta inteira).
        for call in fake.calls:
            self.assertEqual(call[2].get("subscription"), "sub_old")

    def test_open_payments_paginates(self):
        def route(params, body):
            if params["offset"] == 0:
                return {
                    "data": [{"id": "a", "status": "OVERDUE", "dueDate": "2020-01-02"}],
                    "hasMore": True,
                }
            return {
                "data": [{"id": "b", "status": "OVERDUE", "dueDate": "2020-01-01"}],
                "hasMore": False,
            }

        self.patch_asaas(FakeAsaas({("GET", "/v3/payments"): route}))
        self.assertEqual(
            [p["id"] for p in self.api.subscription_open_payments("sub_old")], ["b", "a"]
        )

    def test_open_payments_requires_subscription(self):
        fake = self.patch_asaas(FakeAsaas())
        self.assertEqual(self.api.subscription_open_payments(""), [])
        self.assertEqual(fake.calls, [])

    def test_find_by_ext_ref_excludes(self):
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions"): {
                        "data": [{"id": "sub_old"}, {"id": "sub_new"}]
                    }
                }
            )
        )
        self.assertEqual(
            self.api.subscription_find_by_external_reference(
                "afr_wh_sub_1", exclude_ids={"sub_old"}
            ),
            "sub_new",
        )
        self.assertEqual(
            self.api.subscription_find_latest_for_customer(
                "cus_1", exclude_ids={"sub_old"}
            ),
            "sub_new",
        )
        self.assertEqual(
            self.api.subscription_find_by_external_reference("afr_wh_sub_1"), "sub_old"
        )

    def test_card_update_external_reference(self):
        self.assertEqual(
            self.api._checkout_card_update_external_reference(self.collab),
            "afr_wh_cc_%d" % self.collab.id,
        )

    def test_checkout_create_overrides(self):
        fake = self.patch_asaas(
            FakeAsaas({("POST", "/v3/checkouts"): {"id": "chk_1"}})
        )
        self.api.checkout_create(
            self.collab,
            customer_id="cus_1",
            value=82.5,
            external_reference="afr_wh_cc_7",
        )
        body = fake.calls[0][3]
        self.assertEqual(body["items"][0]["value"], 82.5)
        self.assertEqual(body["externalReference"], "afr_wh_cc_7")

    def test_checkout_create_defaults(self):
        fake = self.patch_asaas(
            FakeAsaas({("POST", "/v3/checkouts"): {"id": "chk_1"}})
        )
        self.api.checkout_create(self.collab, customer_id="cus_1")
        body = fake.calls[0][3]
        self.assertEqual(
            body["items"][0]["value"], self.api.subscription_value_for_asaas(self.collab)
        )
        self.assertEqual(body["externalReference"], "afr_wh_co_%d" % self.collab.id)

    def test_callback_urls_use_public_base_url(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("web.base.url", "http://localhost:8069")
        urls = self.api._checkout_callback_urls()
        self.assertTrue(urls["successUrl"].startswith("http://localhost:8069"))
        icp.set_param("afr_wellhub.public_base_url", "https://erp2.jgma.com.br/")
        urls = self.api._checkout_callback_urls()
        self.assertEqual(
            urls["successUrl"], "https://erp2.jgma.com.br/afr_wellhub/checkout/sucesso"
        )

    def _http_response(self, status, content=b""):
        resp = MagicMock()
        resp.status_code = status
        resp.content = content
        resp.text = content.decode() if content else ""
        resp.json.return_value = {}
        return resp

    def test_request_allow_404(self):
        target = "odoo.addons.afr_wellhub.models.asaas_api.requests.request"
        api_cls = self.registry["afr.wellhub.asaas.api"]
        key_patcher = patch.object(api_cls, "_api_key", return_value="dummy")
        key_patcher.start()
        self.addCleanup(key_patcher.stop)
        with patch(target, return_value=self._http_response(404)):
            self.assertIsNone(
                self.api._request("GET", "/v3/subscriptions/x", allow_404=True)
            )
            with self.assertRaises(UserError):
                self.api._request("GET", "/v3/subscriptions/x")
        # allow_404 não engole outros erros HTTP.
        with patch(target, return_value=self._http_response(500)):
            with self.assertRaises(UserError):
                self.api._request("GET", "/v3/subscriptions/x", allow_404=True)

    def test_request_429_raises_rate_limited(self):
        from odoo.addons.afr_wellhub.models.asaas_api import AsaasRateLimited

        target = "odoo.addons.afr_wellhub.models.asaas_api.requests.request"
        api_cls = self.registry["afr.wellhub.asaas.api"]
        key_patcher = patch.object(api_cls, "_api_key", return_value="dummy")
        key_patcher.start()
        self.addCleanup(key_patcher.stop)
        with patch(target, return_value=self._http_response(429, b"limite")):
            with self.assertRaises(AsaasRateLimited) as cm:
                self.api._request("GET", "/v3/payments/x", allow_404=True)
        self.assertIsInstance(cm.exception, UserError)
        self.assertIn("429", str(cm.exception))
        # Outros erros HTTP continuam UserError comum.
        with patch(target, return_value=self._http_response(500)):
            with self.assertRaises(UserError) as cm:
                self.api._request("GET", "/v3/payments/x")
        self.assertNotIsInstance(cm.exception, AsaasRateLimited)

    def test_list_all_rejects_malformed_page(self):
        for body in ({}, {"data": None}, {"data": "x"}, [], None):
            self.patch_asaas(FakeAsaas({("GET", "/v3/subscriptions"): body}))
            with self.assertRaises(UserError, msg=repr(body)):
                self.api.subscriptions_list_all()

    def test_list_all_rejects_short_total_count(self):
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions"): {
                        "data": [{"id": "sub_1", "status": "ACTIVE"}],
                        "hasMore": False,
                        "totalCount": 2,
                    }
                }
            )
        )
        with self.assertRaises(UserError):
            self.api.subscriptions_list_all()

    def test_list_all_accepts_matching_total_count(self):
        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/payments"): {
                        "data": [{"id": "pay_1", "status": "OVERDUE"}],
                        "hasMore": False,
                        "totalCount": 1,
                    }
                }
            )
        )
        self.assertEqual(self.api.payments_list_by_status("OVERDUE"), {"pay_1": "OVERDUE"})
