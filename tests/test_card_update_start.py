# -*- coding: utf-8 -*-
"""Página de troca de cartão: início da troca e criação do checkout de troca."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import HttpCase

from .common import FakeAsaas, WellhubCase


class TestCardUpdateStart(WellhubCase):

    def setUp(self):
        super().setUp()
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "card_update_token": "tok_abc",
                "card_update_token_expiry": fields.Datetime.now() + timedelta(days=7),
            }
        )
        coll_cls = self.registry["wellhub.collaborator"]
        patcher = patch.object(coll_cls, "_portal_commit_and_spawn_card_update")
        self.spawn = patcher.start()
        self.addCleanup(patcher.stop)

    def _pay_dict(self, pid, due_days_ago=3, status="OVERDUE", billing_type="CREDIT_CARD"):
        return {
            "id": pid,
            "customer": "cus_1",
            "subscription": "sub_old",
            "status": status,
            "value": 78.9,
            "dueDate": fields.Date.to_string(self.days_ago(due_days_ago)),
            "invoiceUrl": "https://asaas/i/%s" % pid.split("_")[-1],
            "billingType": billing_type,
        }

    def _fake_open(self, payments):
        return self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"status": "ACTIVE"},
                    ("GET", "/v3/payments"): {"data": payments, "hasMore": False},
                }
            )
        )

    def test_single_starts_pending_and_spawns(self):
        self._fake_open([self._pay_dict("pay_a")])
        result = self.collab.action_portal_card_update()
        self.assertEqual(result, ("pending", 0))
        self.assertEqual(self.spawn.call_count, 1)
        c = self.collab
        self.assertTrue(c.card_update_pending)
        self.assertEqual(c.card_update_old_subscription_id, "sub_old")
        self.assertEqual(c.card_update_old_payment_id, "pay_a")
        self.assertTrue(c.card_update_started_at)
        self.assertFalse(c.card_update_checkout_url)

    def test_expired_token_raises(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"card_update_token_expiry": fields.Datetime.now() - timedelta(minutes=1)}
        )
        fake = self.patch_asaas(FakeAsaas())
        with self.assertRaises(UserError):
            self.collab.action_portal_card_update()
        self.assertEqual(fake.calls, [])
        self.spawn.assert_not_called()

    def test_already_paid_blocked(self):
        self._fake_open([])
        status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "blocked")
        self.assertIn("em dia", msg)
        self.spawn.assert_not_called()
        self.assertFalse(self.collab.card_update_pending)

    def test_multiple_blocked(self):
        self._fake_open([self._pay_dict("pay_a", 40), self._pay_dict("pay_b", 5)])
        status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "blocked")
        self.assertIn("mais de uma", msg)
        self.spawn.assert_not_called()

    def test_inactive_blocked_mentions_company_contact(self):
        self.collab.company_id.write({"email": "empresa@example.com", "phone": "9833334444"})
        self.patch_asaas(
            FakeAsaas({("GET", "/v3/subscriptions/sub_old"): {"status": "INACTIVE"}})
        )
        status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "blocked")
        self.assertIn("não está ativa", msg)
        self.assertIn("empresa@example.com", msg)
        self.assertIn("9833334444", msg)

    def test_blocked_without_company_contact_is_graceful(self):
        self.collab.company_id.write({"email": False, "phone": False})
        self._fake_open([self._pay_dict("pay_a", 40), self._pay_dict("pay_b", 5)])
        status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "blocked")
        self.assertNotIn("False", msg)
        self.assertNotIn("None", msg)

    def test_asaas_failure_is_generic_and_leaves_nothing_pending(self):
        # rota ausente => FakeAsaas levanta UserError; aqui a rota é registrada de propósito.
        def boom(params, body):
            raise UserError("Asaas 502 detalhe técnico")

        self.patch_asaas(FakeAsaas({("GET", "/v3/subscriptions/sub_old"): boom}))
        status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "failed")
        self.assertIn("Não foi possível verificar sua mensalidade agora", msg)
        self.assertNotIn("detalhe técnico", msg)
        self.assertFalse(self.collab.card_update_pending)
        self.spawn.assert_not_called()

    def test_second_click_reuses_ready_checkout(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "card_update_pending": True,
                "card_update_started_at": fields.Datetime.now(),
                "card_update_checkout_id": "chk_cc",
                "card_update_checkout_url": "https://sandbox.asaas.com/c/x",
                "card_update_checkout_expires_at": fields.Datetime.now()
                + timedelta(hours=1),
            }
        )
        fake = self.patch_asaas(FakeAsaas())
        self.assertEqual(
            self.collab.action_portal_card_update(),
            ("ready", "https://sandbox.asaas.com/c/x"),
        )
        self.spawn.assert_not_called()
        self.assertEqual(fake.calls, [])

    def test_pending_reload_makes_no_asaas_call(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "card_update_pending": True,
                "card_update_started_at": fields.Datetime.now() - timedelta(seconds=10),
            }
        )
        fake = self.patch_asaas(FakeAsaas())
        status, elapsed = self.collab.action_portal_card_update()
        self.assertEqual(status, "pending")
        self.assertAlmostEqual(elapsed, 10, delta=3)
        self.assertEqual(fake.calls, [])
        self.spawn.assert_not_called()

    def test_pending_over_timeout_fails_and_respawns_without_asaas_call(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "card_update_pending": True,
                "card_update_started_at": fields.Datetime.now() - timedelta(seconds=120),
            }
        )
        fake = self.patch_asaas(FakeAsaas())
        with patch.object(
            self.registry["wellhub.collaborator"], "_spawn_async_checkout"
        ) as spawn:
            status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "failed")
        self.assertIn("demorou mais que o esperado", msg)
        spawn.assert_called_once_with(card_update=True)
        self.assertEqual(fake.calls, [])

    # ---- abandono / estado órfão (C1) ----

    def _pending_state(self, **extra):
        vals = {
            "card_update_pending": True,
            "card_update_old_subscription_id": "sub_old",
            "card_update_old_payment_id": "pay_a",
            "card_update_started_at": fields.Datetime.now() - timedelta(minutes=30),
            "card_update_checkout_id": "chk_cc",
            "card_update_checkout_url": "https://sandbox.asaas.com/c/x",
            "card_update_checkout_expires_at": fields.Datetime.now() + timedelta(hours=1),
        }
        vals.update(extra)
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(vals)

    def test_click_after_expired_webhook_starts_new_swap(self):
        self._pending_state()
        self._fake_open([self._pay_dict("pay_a")])
        self.env["wellhub.collaborator"]._webhook_process_checkout(
            {
                "id": "chk_cc",
                "externalReference": "afr_wh_cc_%s" % self.collab.id,
                "customer": "cus_1",
            },
            "CHECKOUT_EXPIRED",
        )
        self.assertEqual(self.collab.action_portal_card_update(), ("pending", 0))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertTrue(self.collab.card_update_pending)
        self.assertTrue(self.collab.card_update_started_at)
        self.assertFalse(self.collab.card_update_checkout_id)

    def test_orphan_pending_without_url_nor_start_is_fresh_click(self):
        self._pending_state(
            card_update_started_at=False,
            card_update_checkout_id=False,
            card_update_checkout_url=False,
            card_update_checkout_expires_at=False,
        )
        fake = self._fake_open([self._pay_dict("pay_a")])
        self.assertEqual(self.collab.action_portal_card_update(), ("pending", 0))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertTrue(fake.calls)
        self.assertTrue(self.collab.card_update_started_at)

    def test_blocked_reevaluation_clears_pending_swap(self):
        # Checkout vencido: reavalia; a fatura já foi paga => bloqueia e descarta a troca.
        self._pending_state(
            card_update_checkout_expires_at=fields.Datetime.now() - timedelta(minutes=1)
        )
        self._fake_open([])
        status, _msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "blocked")
        c = self.collab
        self.assertFalse(c.card_update_pending)
        self.assertFalse(c.card_update_checkout_id)
        self.assertFalse(c.card_update_checkout_url)
        self.assertFalse(c.card_update_checkout_expires_at)
        self.assertFalse(c.card_update_started_at)
        self.assertFalse(c.card_update_old_subscription_id)
        self.assertFalse(c.card_update_old_payment_id)
        self.assertEqual(c.card_update_token, "tok_abc")
        self.spawn.assert_not_called()

    # ---- cobrança em aberto que não é de cartão (I6) ----

    def test_non_card_open_payment_blocked(self):
        self.collab.company_id.write({"email": "empresa@example.com", "phone": False})
        self._fake_open([self._pay_dict("pay_a", billing_type="BOLETO")])
        status, msg = self.collab.action_portal_card_update()
        self.assertEqual(status, "blocked")
        self.assertIn("fale com a empresa", msg)
        self.assertIn("empresa@example.com", msg)
        self.assertNotIn("não está ativa", msg)
        self.assertNotIn("em dia", msg)
        self.assertFalse(self.collab.card_update_pending)
        self.spawn.assert_not_called()

    def test_non_card_does_not_make_multiple(self):
        self._fake_open(
            [self._pay_dict("pay_a"), self._pay_dict("pay_b", 10, billing_type="PIX")]
        )
        self.assertEqual(self.collab.action_portal_card_update(), ("pending", 0))
        self.assertEqual(self.collab.card_update_old_payment_id, "pay_a")

    # ---- desinscrição (M2) ----

    def test_unenroll_clears_swap_state(self):
        self._pending_state()
        self.patch_asaas(
            FakeAsaas({("DELETE", "/v3/subscriptions/sub_old"): {"deleted": True}})
        )
        self.collab.write({"wellhub_subscription_enrolled": False})
        c = self.collab
        self.assertFalse(c.card_update_pending)
        self.assertFalse(c.card_update_checkout_id)
        self.assertFalse(c.card_update_old_subscription_id)
        self.assertFalse(c.card_update_old_payment_id)
        self.assertFalse(c.card_update_started_at)
        self.assertFalse(c.card_update_token)

    def test_unenroll_with_skip_context_clears_swap_state(self):
        self._pending_state()
        self.patch_asaas(FakeAsaas())
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"wellhub_subscription_enrolled": False}
        )
        self.assertFalse(self.collab.card_update_pending)
        self.assertFalse(self.collab.card_update_old_payment_id)

    # ---- thread do checkout de troca ----

    def test_ensure_checkout_noop_when_not_pending(self):
        fake = self.patch_asaas(FakeAsaas())
        self.assertFalse(self.collab.card_update_pending)
        self.collab._ensure_card_update_checkout()
        self.assertEqual(fake.calls, [])
        self.assertFalse(self.collab.card_update_checkout_id)

    def test_ensure_checkout_expiry_counts_from_after_create(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"card_update_pending": True}
        )
        base = fields.Datetime.now()
        offset = [timedelta(0)]

        def post(_params, _body):
            # A chamada ao Asaas demora: o relógio anda 50 s durante o POST.
            offset[0] = timedelta(seconds=50)
            return {"id": "chk_cc", "link": "https://sandbox.asaas.com/c/x"}

        self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"value": 78.9, "status": "ACTIVE"},
                    ("POST", "/v3/checkouts"): post,
                }
            )
        )
        minutes = self.env["afr.wellhub.asaas.api"]._checkout_minutes_to_expire()
        with patch.object(
            fields.Datetime, "now", new=lambda *a, **k: base + offset[0]
        ):
            self.collab._ensure_card_update_checkout()
        self.assertEqual(
            self.collab.card_update_checkout_expires_at,
            base + timedelta(seconds=50) + timedelta(minutes=minutes),
        )

    def test_ensure_checkout_uses_remote_value_and_cc_ref(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"card_update_pending": True}
        )
        old_checkout = self.collab.asaas_checkout_id
        fake = self.patch_asaas(
            FakeAsaas(
                {
                    ("GET", "/v3/subscriptions/sub_old"): {"value": 82.5, "status": "ACTIVE"},
                    ("POST", "/v3/checkouts"): {
                        "id": "chk_cc",
                        "link": "https://sandbox.asaas.com/c/x",
                    },
                }
            )
        )
        url = self.collab._ensure_card_update_checkout()
        self.assertEqual(url, "https://sandbox.asaas.com/c/x")
        post = [c for c in fake.calls if c[0] == "POST"][0]
        body = post[3]
        self.assertEqual(body["items"][0]["value"], 82.5)
        self.assertEqual(body["externalReference"], "afr_wh_cc_%s" % self.collab.id)
        self.assertEqual(
            body["subscription"]["nextDueDate"], fields.Date.to_string(self.today())
        )
        self.assertEqual(body["customer"], "cus_1")
        c = self.collab
        self.assertEqual(c.card_update_checkout_id, "chk_cc")
        self.assertEqual(c.card_update_checkout_url, "https://sandbox.asaas.com/c/x")
        self.assertTrue(c.card_update_checkout_expires_at)
        self.assertEqual(c.asaas_checkout_id, old_checkout)
        self.assertEqual(c.next_due_date, self.today())


@tagged("post_install", "-at_install")
class TestCardUpdateRoute(HttpCase):

    def test_route_invalid_token(self):
        res = self.url_open("/afr_wellhub/cartao?token=nope")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Link inválido", res.text)

    def test_route_missing_token(self):
        res = self.url_open("/afr_wellhub/cartao")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Link inválido", res.text)

    def _collab(self, **extra):
        vals = {
            "name": "Colab Rota",
            "email": "rota@example.com",
            "phone": "98999990001",
            "cpf_cnpj": "52998224725",
            "wellhub_subscription_enrolled": True,
            "asaas_subscription_id": "sub_old",
            "card_update_token": "tok_route",
            "card_update_token_expiry": fields.Datetime.now() + timedelta(days=7),
        }
        vals.update(extra)
        return self.env["wellhub.collaborator"].with_context(
            afr_wellhub_skip_asaas_sync=True
        ).create(vals)

    def test_route_expired_token(self):
        self._collab(card_update_token_expiry=fields.Datetime.now() - timedelta(days=1))
        res = self.url_open("/afr_wellhub/cartao?token=tok_route")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Este link expirou", res.text)

    def test_route_pending_renders_spinner_with_cartao_reload(self):
        self._collab(
            card_update_pending=True,
            card_update_started_at=fields.Datetime.now(),
        )
        res = self.url_open("/afr_wellhub/cartao?token=tok_route")
        self.assertEqual(res.status_code, 200)
        self.assertIn("/afr_wellhub/cartao?token=tok_route", res.text)
        self.assertIn("preparando seu pagamento", res.text)
        self.assertIn("no-store", res.headers.get("Cache-Control", ""))

    def test_route_ready_redirects_to_checkout(self):
        self._collab(
            card_update_pending=True,
            card_update_checkout_id="chk_cc",
            card_update_checkout_url="https://sandbox.asaas.com/c/x",
            card_update_checkout_expires_at=fields.Datetime.now() + timedelta(hours=1),
        )
        res = self.url_open("/afr_wellhub/cartao?token=tok_route", allow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["Location"], "https://sandbox.asaas.com/c/x")

    def test_route_blocked_already_paid(self):
        self._collab()
        api_cls = self.registry["afr.wellhub.asaas.api"]
        fake = FakeAsaas(
            {
                ("GET", "/v3/subscriptions/sub_old"): {"status": "ACTIVE"},
                ("GET", "/v3/payments"): {"data": [], "hasMore": False},
            }
        )
        with patch.object(api_cls, "_request", new=fake):
            res = self.url_open("/afr_wellhub/cartao?token=tok_route")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(fake.unrouted, [])
        self.assertIn("em dia", res.text)
        self.assertNotIn("Próximos passos", res.text)
