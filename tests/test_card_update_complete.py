# -*- coding: utf-8 -*-
"""Conclusão da troca de cartão: adota a nova assinatura, limpa a antiga, idempotente."""

from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.addons.mail.tests.common import MailCase

from .common import FakeAsaas, WellhubCase

ADMIN_SUBJECT = "trocou o cartão"
ALERT_SUBJECT = "precisa de conferência"


class TestCardUpdateComplete(WellhubCase, MailCase):

    def setUp(self):
        super().setUp()
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "card_update_token": "tok_abc",
                "card_update_token_expiry": fields.Datetime.now() + timedelta(days=7),
                "card_update_pending": True,
                "card_update_checkout_id": "chk_1",
                "card_update_checkout_url": "https://asaas/c/chk_1",
                "card_update_checkout_expires_at": fields.Datetime.now()
                + timedelta(hours=1),
                "card_update_old_subscription_id": "sub_old",
                "card_update_old_payment_id": "pay_a",
                "card_update_started_at": fields.Datetime.now(),
                "asaas_subscription_remote_status": "ACTIVE",
            }
        )

    def _pay(self, pid, status, sub, due_days_ago=3):
        return {
            "id": pid,
            "customer": "cus_1",
            "subscription": sub,
            "status": status,
            "value": 78.9,
            "dueDate": fields.Date.to_string(self.days_ago(due_days_ago)),
            "invoiceUrl": "https://asaas/i/%s" % pid,
        }

    def _fake(self, old_status="OVERDUE", old_payments=None, new_payments=None, extra=None):
        old_payments = (
            old_payments
            if old_payments is not None
            else [self._pay("pay_a", old_status, "sub_old")]
        )
        new_payments = (
            new_payments
            if new_payments is not None
            else [self._pay("pay_n1", "CONFIRMED", "sub_new", 0)]
        )
        by_sub = {"sub_old": old_payments, "sub_new": new_payments}
        unfiltered = []
        # Conferido no cleanup: um AssertionError aqui seria engolido pelo ``except``.
        self.addCleanup(lambda: self.assertEqual(unfiltered, []))

        def payments(params, _body):
            sub = (params or {}).get("subscription")
            if not sub:
                unfiltered.append(params)
                raise UserError("payments_list sem filtro de assinatura")
            return {"data": by_sub.get(sub, []), "hasMore": False}

        routes = {
            # Prova de que a assinatura nova é do Wellhub (C2).
            ("GET", "/v3/subscriptions/sub_new"): self._sub_new(),
            ("PUT", "/v3/subscriptions/sub_new"): {"id": "sub_new"},
            ("GET", "/v3/payments/pay_a"): self._pay("pay_a", old_status, "sub_old"),
            ("GET", "/v3/payments"): payments,
            ("DELETE", "/v3/payments/pay_a"): {"deleted": True, "id": "pay_a"},
            ("POST", "/v3/payments/pay_n1/refund"): {"id": "pay_n1", "status": "REFUNDED"},
            ("DELETE", "/v3/subscriptions/sub_old"): {"deleted": True, "id": "sub_old"},
        }
        routes.update(extra or {})
        return self.patch_asaas(FakeAsaas(routes))

    def _sub_new(self, **extra):
        data = {
            "id": "sub_new",
            "customer": "cus_1",
            "status": "ACTIVE",
            # Fato (f) do anexo: o Asaas não copia externalReference; checkoutSession é a prova.
            "externalReference": None,
            "checkoutSession": "chk_1",
        }
        data.update(extra)
        return data

    @staticmethod
    def _mutations(fake):
        return [(m, p) for (m, p, _params, _body) in fake.calls if m != "GET"]

    def _admin_mails(self):
        return self._new_mails.filtered(lambda m: ADMIN_SUBJECT in (m.subject or ""))

    def _alert_mails(self):
        return self._new_mails.filtered(lambda m: ALERT_SUBJECT in (m.subject or ""))

    def _assert_swap_state_cleared(self):
        c = self.collab
        self.assertFalse(c.card_update_pending)
        self.assertFalse(c.card_update_token)
        self.assertFalse(c.card_update_token_expiry)
        self.assertFalse(c.card_update_checkout_id)
        self.assertFalse(c.card_update_checkout_url)
        self.assertFalse(c.card_update_checkout_expires_at)
        self.assertFalse(c.card_update_old_subscription_id)
        self.assertFalse(c.card_update_old_payment_id)
        self.assertFalse(c.card_update_started_at)

    def test_happy_path_puts_subscription_external_reference(self):
        fake = self._fake()
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        put = [c for c in fake.calls if c[:2] == ("PUT", "/v3/subscriptions/sub_new")][0]
        self.assertEqual(put[3]["externalReference"], "afr_wh_sub_%s" % self.collab.id)

    def test_happy_path_order(self):
        fake = self._fake()
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self.assertEqual(
            self._mutations(fake),
            [
                ("PUT", "/v3/subscriptions/sub_new"),
                ("DELETE", "/v3/payments/pay_a"),
                ("DELETE", "/v3/subscriptions/sub_old"),
            ],
        )
        self.assertEqual(self.collab.asaas_subscription_id, "sub_new")
        self.assertIn("sub_old", self.collab._retired_subscription_ids())
        self.assertFalse(self.collab.asaas_subscription_remote_status)
        self._assert_swap_state_cleared()
        mails = self._admin_mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("sub_new", mails.body_html)
        self.assertIn("sub_old", mails.body_html)
        self.assertIn("pay_a", mails.body_html)
        # A nova cobrança paga foi espelhada pela sincronização.
        self.assertIn("pay_n1", self.collab.payment_ids.mapped("asaas_payment_id"))
        self.assertFalse(self.collab.is_delinquent)
        notes = self.collab.message_ids.filtered(
            lambda m: "Colaborador trocou o cartão" in (m.body or "")
        )
        self.assertEqual(len(notes), 1)
        self.assertIn("sub_new", notes.body)

    def test_swap_excludes_deleted_old_payment_but_keeps_paid_history(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(3))
        self.make_payment("pay_paid", "RECEIVED", self.days_ago(40))
        self._fake()
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        status = {p.asaas_payment_id: p.status for p in self.collab.payment_ids}
        self.assertEqual(status["pay_a"], "EXCLUDED")
        self.assertEqual(status["pay_paid"], "RECEIVED")

    def test_swap_excludes_old_payment_already_gone_in_asaas(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(3))
        removed = dict(self._pay("pay_a", "OVERDUE", "sub_old"), deleted=True)
        self._fake(extra={("GET", "/v3/payments/pay_a"): removed})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        status = {p.asaas_payment_id: p.status for p in self.collab.payment_ids}
        self.assertEqual(status["pay_a"], "EXCLUDED")

    def test_swap_excludes_old_open_payments_after_subscription_removed(self):
        self.make_payment("pay_a", "OVERDUE", self.days_ago(3))
        self.make_payment("pay_future", "PENDING", self.days_ago(-20))
        self.make_payment("pay_late", "OVERDUE", self.days_ago(10))
        self.make_payment("pay_paid", "RECEIVED", self.days_ago(40))
        self.make_payment("pay_conf", "CONFIRMED", self.days_ago(70))
        self._fake()
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        status = {p.asaas_payment_id: p.status for p in self.collab.payment_ids}
        self.assertEqual(status["pay_future"], "EXCLUDED")
        self.assertEqual(status["pay_late"], "EXCLUDED")
        self.assertEqual(status["pay_paid"], "RECEIVED")
        self.assertEqual(status["pay_conf"], "CONFIRMED")

    def test_swap_keeps_old_open_payments_when_subscription_delete_fails(self):
        self.make_payment("pay_future", "PENDING", self.days_ago(-20))

        def fail(_params, _body):
            raise UserError("Erro Asaas (400): não foi possível remover")

        self._fake(extra={("DELETE", "/v3/subscriptions/sub_old"): fail})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        status = {p.asaas_payment_id: p.status for p in self.collab.payment_ids}
        self.assertEqual(status["pay_future"], "PENDING")

    def test_idempotent_second_call(self):
        fake = self._fake()
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
            n_calls = len(fake.calls)
            self.collab._card_update_complete("sub_new")
        self.assertEqual(len(fake.calls), n_calls)
        self.assertEqual(len(self._admin_mails()), 1)

    def test_old_paid_meanwhile_refunds_new(self):
        fake = self._fake(old_status="CONFIRMED")
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        mutations = self._mutations(fake)
        self.assertIn(("POST", "/v3/payments/pay_n1/refund"), mutations)
        self.assertNotIn(("DELETE", "/v3/payments/pay_a"), mutations)
        self.assertIn(("DELETE", "/v3/subscriptions/sub_old"), mutations)
        self.assertEqual(self.collab.asaas_subscription_id, "sub_new")
        self.assertIn("estorno", self._admin_mails().body_html)

    def test_refund_skips_deleted_and_unpaid_new_payments(self):
        new = [
            dict(self._pay("pay_n0", "CONFIRMED", "sub_new", 0), deleted=True),
            self._pay("pay_n2", "PENDING", "sub_new", -30),
            self._pay("pay_n1", "RECEIVED", "sub_new", 0),
        ]
        fake = self._fake(old_status="RECEIVED", new_payments=new)
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        refunds = [c for c in self._mutations(fake) if c[0] == "POST"]
        self.assertEqual(refunds, [("POST", "/v3/payments/pay_n1/refund")])

    def test_refund_target_not_found_is_reported(self):
        fake = self._fake(old_status="CONFIRMED", new_payments=[])
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self.assertFalse([c for c in self._mutations(fake) if c[0] == "POST"])
        body = self._admin_mails().body_html
        self.assertIn("estorno não localizado", body)
        self._assert_swap_state_cleared()

    def test_old_payment_already_deleted(self):
        removed = dict(self._pay("pay_a", "OVERDUE", "sub_old"), deleted=True)
        fake = self._fake(extra={("GET", "/v3/payments/pay_a"): removed})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        mutations = self._mutations(fake)
        self.assertNotIn(("DELETE", "/v3/payments/pay_a"), mutations)
        self.assertFalse([c for c in mutations if c[0] == "POST"])
        self.assertIn(("DELETE", "/v3/subscriptions/sub_old"), mutations)

    def test_old_payment_not_found(self):
        fake = self._fake(extra={("GET", "/v3/payments/pay_a"): FakeAsaas.NOT_FOUND})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        mutations = self._mutations(fake)
        self.assertNotIn(("DELETE", "/v3/payments/pay_a"), mutations)
        self.assertIn(("DELETE", "/v3/subscriptions/sub_old"), mutations)

    def test_old_payment_other_status_left_untouched(self):
        for status in ("AWAITING_RISK_ANALYSIS", "REFUNDED"):
            with self.subTest(status=status):
                self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
                    {
                        "card_update_pending": True,
                        "card_update_checkout_id": "chk_1",
                        "card_update_old_subscription_id": "sub_old",
                        "card_update_old_payment_id": "pay_a",
                        "asaas_subscription_id": "sub_old",
                        "asaas_retired_subscription_ids": False,
                    }
                )
                with self.mock_mail_gateway():
                    fake = self._fake(old_status=status)
                    self.collab._card_update_complete("sub_new")
                    mutations = self._mutations(fake)
                    self.assertNotIn(("DELETE", "/v3/payments/pay_a"), mutations)
                    self.assertFalse([c for c in mutations if c[0] == "POST"])
                    self.assertIn(("DELETE", "/v3/subscriptions/sub_old"), mutations)
                    body = self._admin_mails().body_html
                    self.assertIn("concluir manualmente", body)
                    self.assertIn(status, body)

    def test_pending_old_payment_is_deleted(self):
        fake = self._fake(old_status="PENDING")
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self.assertIn(("DELETE", "/v3/payments/pay_a"), self._mutations(fake))

    def test_second_overdue_left_untouched(self):
        old = [
            self._pay("pay_a", "OVERDUE", "sub_old", 40),
            self._pay("pay_b", "OVERDUE", "sub_old", 10),
        ]
        fake = self._fake(old_payments=old)
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        mutations = self._mutations(fake)
        self.assertNotIn(("DELETE", "/v3/payments/pay_b"), mutations)
        self.assertIn(("DELETE", "/v3/subscriptions/sub_old"), mutations)
        self.assertIn("pay_b", self._admin_mails().body_html)

    def test_delete_failure_does_not_undo(self):
        def fail(_params, _body):
            raise UserError("Erro Asaas (400): não foi possível remover")

        self._fake(extra={("DELETE", "/v3/subscriptions/sub_old"): fail})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self.assertEqual(self.collab.asaas_subscription_id, "sub_new")
        self.assertIn("sub_old", self.collab._retired_subscription_ids())
        self._assert_swap_state_cleared()
        self.assertIn("concluir manualmente", self._admin_mails().body_html)

    def test_not_pending_does_nothing(self):
        self.collab.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"card_update_pending": False}
        )
        fake = self.patch_asaas(FakeAsaas())
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.collab.asaas_subscription_id, "sub_old")
        self.assertFalse(self._admin_mails())

    def test_same_or_retired_subscription_is_ignored(self):
        fake = self.patch_asaas(FakeAsaas())
        self.collab._retire_subscription("sub_older")
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_old")
            self.collab._card_update_complete("sub_older")
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.collab.asaas_subscription_id, "sub_old")
        self.assertTrue(self.collab.card_update_pending)
        self.assertFalse(self._admin_mails())

    # ---- prova de que a assinatura nova é do Wellhub (C2) ----

    def _assert_not_completed(self, fake):
        self.assertEqual(self._mutations(fake), [])
        c = self.collab
        self.assertEqual(c.asaas_subscription_id, "sub_old")
        self.assertNotIn("sub_old", c._retired_subscription_ids())
        self.assertTrue(c.card_update_pending)
        self.assertEqual(c.card_update_old_subscription_id, "sub_old")
        self.assertEqual(c.card_update_old_payment_id, "pay_a")
        self.assertEqual(c.card_update_token, "tok_abc")
        self.assertEqual(c.asaas_subscription_remote_status, "ACTIVE")
        self.assertFalse(self._admin_mails())
        mails = self._alert_mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("não foi possível confirmar", mails.body_html)
        self.assertIn("sub_new", mails.body_html)
        self.assertIn("conferir no Asaas", mails.body_html)
        self.assertNotIn("já é a vigente", mails.body_html)
        notes = self.collab.message_ids.filtered(
            # Sem assunto: a nota do chatter, não o mail.mail do aviso enfileirado.
            lambda m: "não foi possível confirmar" in (m.body or "") and not m.subject
        )
        self.assertEqual(len(notes), 1)

    def test_ownership_get_failure_does_not_complete(self):
        def boom(_params, _body):
            raise UserError("Erro Asaas (503): indisponível")

        fake = self._fake(extra={("GET", "/v3/subscriptions/sub_new"): boom})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)

    def test_ownership_not_found_does_not_complete(self):
        fake = self._fake(extra={("GET", "/v3/subscriptions/sub_new"): FakeAsaas.NOT_FOUND})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)

    def test_ownership_deleted_subscription_does_not_complete(self):
        fake = self._fake(
            extra={("GET", "/v3/subscriptions/sub_new"): self._sub_new(deleted=True)}
        )
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)

    def test_ownership_totalpass_subscription_does_not_complete(self):
        tp = self._sub_new(
            externalReference="afr_tp_sub_9",
            description="[Assinatura recorrente TotalPass] Colaborador Teste",
            checkoutSession="chk_tp",
        )
        fake = self._fake(extra={("GET", "/v3/subscriptions/sub_new"): tp})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)

    def test_ownership_without_checkout_session_does_not_complete(self):
        """Marcas antigas (ref/descrição Wellhub) não bastam: só o checkoutSession prova."""
        sub = self._sub_new(
            checkoutSession=None,
            externalReference="afr_wh_sub_%s" % self.collab.id,
            description="[Assinatura recorrente Wellhub] Colaborador Teste",
        )
        fake = self._fake(extra={("GET", "/v3/subscriptions/sub_new"): sub})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)

    def test_ownership_other_checkout_session_does_not_complete(self):
        fake = self._fake(
            extra={
                ("GET", "/v3/subscriptions/sub_new"): self._sub_new(
                    checkoutSession="chk_signup"
                )
            }
        )
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new", checkout_id="chk_other")
        self._assert_not_completed(fake)

    def test_ownership_other_customer_does_not_complete(self):
        fake = self._fake(
            extra={("GET", "/v3/subscriptions/sub_new"): self._sub_new(customer="cus_other")}
        )
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)

    def test_ownership_passed_checkout_id_completes(self):
        """Checkout de troca antigo (I1): a assinatura dele aponta para ele, não para o atual."""
        self._fake(
            extra={
                ("GET", "/v3/subscriptions/sub_new"): self._sub_new(
                    checkoutSession="chk_stale"
                )
            }
        )
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new", checkout_id="chk_stale")
        self.assertEqual(self.collab.asaas_subscription_id, "sub_new")
        self._assert_swap_state_cleared()
        self.assertEqual(len(self._admin_mails()), 1)
        self.assertFalse(self._alert_mails())

    def test_ownership_doubt_alert_is_not_repeated(self):
        """Reenvios do Asaas (CHECKOUT_PAID + PAYMENT_CONFIRMED) não repetem o aviso."""
        fake = self._fake(extra={("GET", "/v3/subscriptions/sub_new"): FakeAsaas.NOT_FOUND})
        with self.mock_mail_gateway():
            self.collab._card_update_complete("sub_new", checkout_id="chk_1")
            self.collab._card_update_complete("sub_new", checkout_id="chk_1")
            self.collab._card_update_complete("sub_new")
        self._assert_not_completed(fake)
