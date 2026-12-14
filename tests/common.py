# -*- coding: utf-8 -*-
"""Base de testes do afr_wellhub: roteador falso da API Asaas e caso base com colaborador."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase


class FakeAsaas:
    """Substitui ``afr.wellhub.asaas.api._request``.

    ``routes`` mapeia ``(METHOD, path)`` para um dict ou um callable
    ``(params, json_body) -> dict``. Rota ausente é registrada em ``unrouted`` e levanta
    ``UserError`` (nunca ``AssertionError``: o código tem ``except Exception`` que a engoliria;
    por isso ``WellhubCase.patch_asaas`` confere ``unrouted`` no cleanup).
    """

    # Sentinela: simula HTTP 404 do Asaas.
    NOT_FOUND = object()

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []
        self.unrouted = []

    def __call__(self, method, path, params=None, json_body=None, allow_404=False):
        self.calls.append((method, path, params, json_body))
        key = (method, path)
        if key not in self.routes:
            self.unrouted.append(key)
            raise UserError("FakeAsaas: rota sem resposta configurada: %s %s" % key)
        route = self.routes[key]
        if route is self.NOT_FOUND:
            if allow_404:
                return None
            raise UserError("Erro Asaas (404): não encontrado (%s %s)" % key)
        if callable(route):
            return route(params, json_body)
        return route


class WellhubCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.collab = cls.env["wellhub.collaborator"].with_context(
            afr_wellhub_skip_asaas_sync=True
        ).create(
            {
                "name": "Colaborador Teste",
                "email": "colab@example.com",
                "phone": "98999990000",
                "cpf_cnpj": "52998224725",
                "wellhub_subscription_enrolled": True,
                "portal_inscription": True,
                "billing_type": "CREDIT_CARD",
                "subscription_value": 78.9,
                "asaas_customer_id": "cus_1",
                "asaas_subscription_id": "sub_old",
            }
        )

    def make_payment(self, pid, status, due, sub="sub_old"):
        """Cria um espelho de cobrança do ``cls.collab``."""
        return self.env["wellhub.asaas.payment"].create(
            {
                "asaas_payment_id": pid,
                "collaborator_id": self.collab.id,
                "asaas_customer_id": "cus_1",
                "asaas_subscription_id": sub,
                "status": status,
                "value": 78.9,
                "due_date": due,
            }
        )

    def patch_asaas(self, fake):
        """Aplica ``fake`` no lugar de ``_request`` até o fim do teste e exige zero rotas faltantes."""
        api_cls = self.registry["afr.wellhub.asaas.api"]
        patcher = patch.object(api_cls, "_request", new=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(fake.unrouted, []))
        return fake

    def today(self):
        return fields.Date.context_today(self.collab)

    def days_ago(self, n):
        return self.today() - timedelta(days=n)
