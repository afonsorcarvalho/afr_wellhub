# -*- coding: utf-8 -*-
"""Colaborador Wellhub: cadastro local; assinatura ativa dispara assinatura recorrente no Asaas."""

import json
import logging
import math
import secrets
import threading
import time
from datetime import timedelta

from markupsafe import Markup

import odoo
from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .asaas_api import AsaasRateLimited
from .wellhub_asaas_payment import ASAAS_PAYMENT_STATUSES_PAID as _ASAAS_PAYMENT_STATUSES_PAID

_logger = logging.getLogger(__name__)

# Eventos do webhook que agendam o envio automático do e-mail de regularização.
_DUNNING_TRIGGER_EVENTS = frozenset(
    {"PAYMENT_CREDIT_CARD_CAPTURE_REFUSED", "PAYMENT_OVERDUE"}
)


class WellhubCollaborator(models.Model):
    _name = "wellhub.collaborator"
    _inherit = ["mail.thread"]
    _description = "Colaborador Wellhub"

    name = fields.Char(string="Nome", required=True)
    email = fields.Char(string="E-mail", required=True)
    phone = fields.Char(string="Telefone", required=True)
    cpf_cnpj = fields.Char(
        string="CPF/CNPJ",
        required=True,
        help="Obrigatório para cadastro do cliente no Asaas (API exige cpfCnpj).",
    )
    # Endereço — exigido pelo Asaas Checkout (POST /v3/checkouts) em customerData.address,
    # addressNumber, postalCode e province. Mantido opcional no modelo para compatibilidade
    # com colaboradores antigos cadastrados via backend; validado como obrigatório só no
    # fluxo do portal (controllers/portal_wellhub.py).
    street = fields.Char(string="Logradouro")
    street_number = fields.Char(string="Número")
    postal_code = fields.Char(string="CEP")
    city = fields.Char(string="Cidade")
    state_uf = fields.Selection(
        selection=[
            ("AC", "Acre"), ("AL", "Alagoas"), ("AP", "Amapá"), ("AM", "Amazonas"),
            ("BA", "Bahia"), ("CE", "Ceará"), ("DF", "Distrito Federal"),
            ("ES", "Espírito Santo"), ("GO", "Goiás"), ("MA", "Maranhão"),
            ("MT", "Mato Grosso"), ("MS", "Mato Grosso do Sul"), ("MG", "Minas Gerais"),
            ("PA", "Pará"), ("PB", "Paraíba"), ("PR", "Paraná"), ("PE", "Pernambuco"),
            ("PI", "Piauí"), ("RJ", "Rio de Janeiro"), ("RN", "Rio Grande do Norte"),
            ("RS", "Rio Grande do Sul"), ("RO", "Rondônia"), ("RR", "Roraima"),
            ("SC", "Santa Catarina"), ("SP", "São Paulo"), ("SE", "Sergipe"),
            ("TO", "Tocantins"),
        ],
        string="UF",
    )
    company_id = fields.Many2one(
        "res.company",
        string="Empresa",
        required=True,
        default=lambda self: self.env.company,
        index=True,
    )
    active = fields.Boolean(default=True)

    # Inscrição via website: aguarda clique no link do e-mail antes de criar assinatura Asaas.
    signup_pending = fields.Boolean(
        string="Inscrição aguardando confirmação por e-mail",
        default=False,
        help="Quando verdadeiro, o colaborador preencheu o formulário público mas ainda não ativou o link enviado ao e-mail.",
    )
    signup_token = fields.Char(
        string="Token de ativação",
        copy=False,
        index=True,
        groups="afr_wellhub.group_afr_wellhub_manager",
        help="Exibido apenas enquanto a confirmação por e-mail está pendente; apagado após o uso.",
    )
    signup_token_expiry = fields.Datetime(
        string="Validade do token de inscrição",
        copy=False,
        groups="afr_wellhub.group_afr_wellhub_manager",
        help="Preenchido enquanto a inscrição aguarda confirmação; limpo após o uso do link.",
    )
    signup_email_confirmed_at = fields.Datetime(
        string="Inscrição confirmada por e-mail em",
        readonly=True,
        copy=False,
        groups="afr_wellhub.group_afr_wellhub_manager",
        help="Data/hora em que o colaborador abriu o link de ativação enviado ao e-mail. "
        "O token é removido após a confirmação por segurança.",
    )
    signup_mail_activation_url = fields.Char(
        string="URL de ativação (e-mail)",
        compute="_compute_signup_mail_activation_url",
        help="Montada para o template de e-mail (web.base.url + token).",
    )
    portal_inscription = fields.Boolean(
        string="Inscrição pelo portal",
        default=False,
        copy=False,
        help="Marcado quando o cadastro veio do formulário público de inscrição. "
        "Usado para enviar groupName «Wellhub» ao criar/atualizar o cliente no Asaas "
        "(campo groupName na API; documentação: CustomerSaveRequestDTO).",
    )

    wellhub_subscription_enrolled = fields.Boolean(
        string="Contrato assinatura Asaas (recorrência)",
        default=False,
        help="Quando ativo, o Odoo cria cliente e Assinatura no Asaas (POST /v3/subscriptions) "
        "e passam a ser geradas cobranças. O campo «Assinatura Wellhub ativa» abaixo só fica "
        "verdadeiro quando houver cobrança da assinatura paga (status RECEIVED ou CONFIRMED na API) "
        "e não houver inadimplência pela regra definida no código.",
    )
    wellhub_subscription_active = fields.Boolean(
        string="Assinatura Wellhub ativa",
        compute="_compute_wellhub_subscription_status",
        store=True,
        readonly=True,
        help="Verdadeiro quando o contrato Asaas está ativo, há pelo menos uma cobrança da "
        "assinatura paga no Asaas (RECEIVED ou CONFIRMED) e não há cobrança em atraso "
        "(OVERDUE ou PENDING vencida). Atualizado ao sincronizar cobranças (cron ou manual).",
    )
    wellhub_external_id = fields.Char(
        string="ID externo Wellhub",
        help="Reservado para integração futura com a API Wellhub.",
    )
    wellhub_last_sync = fields.Datetime(
        string="Última sync Wellhub",
        readonly=True,
    )

    asaas_customer_id = fields.Char(string="Cliente Asaas", readonly=True)
    asaas_subscription_id = fields.Char(string="Assinatura Asaas", readonly=True)
    asaas_subscription_remote_status = fields.Char(
        string="Status remoto da assinatura",
        readonly=True,
        copy=False,
        help="Último status visto no Asaas para a assinatura atual: ACTIVE, INACTIVE, EXPIRED, "
        "DELETED ou NOT_FOUND. Vazio = ainda não consultado (não afeta a adimplência).",
    )
    card_update_token = fields.Char(
        string="Token de troca de cartão",
        copy=False,
        index=True,
        groups="afr_wellhub.group_afr_wellhub_manager",
        help="Gerado ao enviar o e-mail de regularização; abre a página de troca de cartão.",
    )
    card_update_token_expiry = fields.Datetime(
        string="Validade do token de troca de cartão",
        copy=False,
        groups="afr_wellhub.group_afr_wellhub_manager",
    )
    card_update_pending = fields.Boolean(
        string="Troca de cartão em andamento",
        readonly=True,
        copy=False,
        help="Ligado quando o colaborador clica em 'Trocar meu cartão' e permanece até a troca "
        "ser concluída ou descartada.",
    )
    card_update_checkout_id = fields.Char(
        string="Checkout de troca (id)", readonly=True, copy=False, index=True
    )
    card_update_checkout_url = fields.Char(
        string="URL do checkout de troca", readonly=True, copy=False
    )
    card_update_checkout_expires_at = fields.Datetime(
        string="Checkout de troca expira em", readonly=True, copy=False
    )
    card_update_old_subscription_id = fields.Char(
        string="Assinatura anterior (troca de cartão)", readonly=True, copy=False
    )
    card_update_old_payment_id = fields.Char(
        string="Cobrança em aberto na troca de cartão", readonly=True, copy=False
    )
    card_update_started_at = fields.Datetime(
        string="Troca de cartão iniciada em", readonly=True, copy=False
    )
    asaas_retired_subscription_ids = fields.Char(
        string="Assinaturas aposentadas",
        readonly=True,
        copy=False,
        help="Ids (sub_...) de assinaturas antigas deste colaborador substituídas por outra, "
        "separados por espaço. O webhook não as readota como assinatura atual.",
    )

    asaas_checkout_id = fields.Char(string="Checkout Asaas (id)", readonly=True)
    asaas_checkout_url = fields.Char(string="URL do checkout Asaas", readonly=True)
    asaas_checkout_status = fields.Selection(
        selection=[
            ("CREATED", "Criado"),
            ("PAID", "Pago"),
            ("EXPIRED", "Expirado"),
            ("CANCELED", "Cancelado"),
        ],
        string="Status do checkout Asaas",
        readonly=True,
    )
    asaas_checkout_expires_at = fields.Datetime(
        string="Checkout Asaas expira em",
        readonly=True,
    )

    subscription_value = fields.Float(
        string="Valor da assinatura (base)",
        help="Valor base do plano. Com repasse do pacote e-mail/SMS, esse valor é somado à taxa "
        "do pacote antes de calcular o gross-up do cartão (o % do cartão incide sobre o total). "
        "Com repasse da taxa do cartão e forma cartão: o alvo líquido após taxa fixa + % do Asaas "
        "é (base + pacote notif. se ativo). Se vazio, usa o padrão nas configurações.",
    )
    pass_asaas_notification_email_sms_fee = fields.Boolean(
        string="Repassar pacote e-mail/SMS (Asaas)",
        default=False,
        help="O Asaas cobra taxas por notificações de cobrança; na página pública de preços consta "
        "R$ 0,99 pelo pacote de e-mail e SMS utilizado a cada transação paga (valores podem variar — "
        "veja Minha conta > Taxas). Se ativo, esse valor (configurável em Ajustes) é somado à base "
        "da assinatura antes do cálculo da taxa percentual do cartão, para compensação ao cliente. "
        "Referência: https://docs.asaas.com/docs/notificacoes e https://www.asaas.com/precos-e-taxas",
    )
    pass_credit_card_fee_to_customer = fields.Boolean(
        string="Repassar taxa do cartão ao cliente",
        default=True,
        help="Se ativo e a forma de pagamento for cartão de crédito, o valor enviado ao Asaas "
        "compensa taxa fixa + percentual (Ajustes), conforme https://www.asaas.com/precos-e-taxas . "
        "O cálculo usa (base + pacote e-mail/SMS, se repasse de notif. ativo) como alvo antes do % . "
        "Ajuste percentuais se sua conta usar taxa promocional (ex.: 1,99%).",
    )
    asaas_net_before_card_preview = fields.Float(
        string="Base + pacote e-mail/SMS",
        compute="_compute_asaas_charge_value_preview",
        digits=(16, 2),
        help="Soma do valor base com o pacote de notificações, antes da taxa fixa e % do cartão.",
    )
    asaas_charge_value_preview = fields.Float(
        string="Valor final da cobrança no Asaas (prévia)",
        compute="_compute_asaas_charge_value_preview",
        digits=(16, 2),
        help="Valor que seria enviado ao criar a assinatura (inclui repasses de notif. e cartão, se ativos).",
    )
    billing_type = fields.Selection(
        selection=[
            ("UNDEFINED", "Indefinido"),
            ("BOLETO", "Boleto"),
            ("CREDIT_CARD", "Cartão de crédito"),
            ("PIX", "Pix"),
        ],
        string="Forma de pagamento (Asaas)",
        help="Para assinatura recorrente, use Pix, Boleto ou Cartão. "
        "Indefinido não pode ser usado com contrato de assinatura Asaas ativo. "
        "Se vazio, usa o padrão nas configurações.",
    )
    subscription_cycle = fields.Selection(
        selection=[
            ("WEEKLY", "Semanal"),
            ("BIWEEKLY", "Quinzenal"),
            ("MONTHLY", "Mensal"),
            ("BIMONTHLY", "Bimestral"),
            ("QUARTERLY", "Trimestral"),
            ("SEMIANNUALLY", "Semestral"),
            ("YEARLY", "Anual"),
        ],
        string="Periodicidade",
        help="Se vazio, usa o padrão nas configurações.",
    )
    next_due_date = fields.Date(
        string="Primeiro vencimento",
        help="Usado na criação da assinatura no Asaas (nextDueDate). Se vazio, usa a data de hoje.",
    )

    # Desconto, juros e multa na assinatura (POST /v3/subscriptions — documentação Asaas).
    asaas_discount_type = fields.Selection(
        selection=[
            ("none", "Sem desconto"),
            ("PERCENTAGE", "Percentual sobre a cobrança"),
            ("FIXED", "Valor fixo (R$)"),
        ],
        string="Tipo de desconto (Asaas)",
        default="none",
    )
    asaas_discount_value = fields.Float(
        string="Valor do desconto",
        help="Percentual ou valor em R$, conforme o tipo. Só enviado ao Asaas se o tipo estiver definido.",
    )
    asaas_discount_due_date_limit_days = fields.Integer(
        string="Desconto: dias antes do vencimento",
        default=0,
        help="0 = até o vencimento; 1 = até um dia antes (campo dueDateLimitDays da API).",
    )
    asaas_interest_monthly_percent = fields.Float(
        string="Juros ao mês (%)",
        help="Percentual de juros ao mês sobre o valor da cobrança após o vencimento (API: interest.value).",
    )
    asaas_fine_type = fields.Selection(
        selection=[
            ("none", "Sem multa"),
            ("PERCENTAGE", "Percentual sobre a cobrança"),
            ("FIXED", "Valor fixo (R$)"),
        ],
        string="Tipo de multa (Asaas)",
        default="none",
    )
    asaas_fine_value = fields.Float(
        string="Valor da multa",
        help="Percentual ou valor fixo conforme o tipo de multa.",
    )

    payment_ids = fields.One2many(
        "wellhub.asaas.payment",
        "collaborator_id",
        string="Cobranças Asaas",
    )
    payment_count = fields.Integer(compute="_compute_payment_count")

    # Inadimplência: contrato Asaas ativo e (OVERDUE OU PENDING com vencimento anterior a hoje).
    is_delinquent = fields.Boolean(
        string="Inadimplente",
        compute="_compute_wellhub_subscription_status",
        store=True,
        help="Contrato assinatura Asaas ativo e cobrança em atraso conforme regra no código.",
    )
    is_adimplente_active = fields.Boolean(
        string="Adimplente (assinatura ativa)",
        compute="_compute_wellhub_subscription_status",
        store=True,
        help="Igual a «Assinatura Wellhub ativa»: cobrança paga e sem atraso na regra atual.",
    )

    @api.depends(
        "wellhub_subscription_enrolled",
        "asaas_subscription_id",
        "asaas_subscription_remote_status",
        "payment_ids.status",
        "payment_ids.due_date",
        "payment_ids.asaas_subscription_id",
        "asaas_retired_subscription_ids",
    )
    def _compute_wellhub_subscription_status(self):
        today = fields.Date.context_today(self)
        retired_paid_since = today - timedelta(days=31)
        for rec in self:
            delinquent = False
            has_paid = False
            sub_id = (rec.asaas_subscription_id or "").strip()
            remote = (rec.asaas_subscription_remote_status or "").strip().upper()
            remote_inactive = bool(remote) and remote != "ACTIVE"
            if rec.wellhub_subscription_enrolled and sub_id and not remote_inactive:
                # Só contam cobranças da assinatura atual (ou avulsas, sem assinatura):
                # atraso de assinatura antiga, já substituída, não torna o colaborador inadimplente.
                current = rec.payment_ids.filtered(
                    lambda p: not (p.asaas_subscription_id or "").strip()
                    or (p.asaas_subscription_id or "").strip() == sub_id
                )
                for pay in current:
                    st = (pay.status or "").upper()
                    if st == "OVERDUE":
                        delinquent = True
                        break
                    if st == "PENDING" and pay.due_date and pay.due_date < today:
                        delinquent = True
                        break
                if not delinquent:
                    for pay in current:
                        if (pay.asaas_subscription_id or "").strip() != sub_id:
                            continue
                        if (pay.status or "").upper() in _ASAAS_PAYMENT_STATUSES_PAID:
                            has_paid = True
                            break
                if not delinquent and not has_paid:
                    # Troca com cobrança dupla: a 1ª da nova foi estornada e o mês está pago
                    # na assinatura aposentada. Vale por um ciclo (31 dias do vencimento).
                    retired = rec._retired_subscription_ids()
                    has_paid = any(
                        (pay.asaas_subscription_id or "").strip() in retired
                        and (pay.status or "").upper() in _ASAAS_PAYMENT_STATUSES_PAID
                        and pay.due_date
                        and pay.due_date >= retired_paid_since
                        for pay in rec.payment_ids
                    )
            active = (
                rec.wellhub_subscription_enrolled
                and bool(sub_id)
                and not remote_inactive
                and has_paid
                and not delinquent
            )
            rec.is_delinquent = delinquent
            rec.wellhub_subscription_active = active
            rec.is_adimplente_active = active

    def _retired_subscription_ids(self):
        """Ids de assinaturas Asaas aposentadas deste colaborador (conjunto de ``sub_...``)."""
        self.ensure_one()
        return set((self.asaas_retired_subscription_ids or "").split())

    def _retire_subscription(self, sub_id):
        """Marca ``sub_id`` como aposentada (idempotente); não chama o Asaas."""
        self.ensure_one()
        sub_id = (sub_id or "").strip()
        if not sub_id:
            return
        retired = self._retired_subscription_ids()
        if sub_id in retired:
            return
        retired.add(sub_id)
        self.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_retired_subscription_ids": " ".join(sorted(retired))}
        )

    @api.depends("payment_ids")
    def _compute_payment_count(self):
        for rec in self:
            rec.payment_count = len(rec.payment_ids)

    @api.depends("signup_token")
    def _compute_signup_mail_activation_url(self):
        base = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("web.base.url", "")
            or ""
        ).rstrip("/")
        for rec in self:
            if rec.signup_token and base:
                rec.signup_mail_activation_url = (
                    f"{base}/afr_wellhub/inscricao/ativar?token={rec.signup_token}"
                )
            else:
                rec.signup_mail_activation_url = ""

    @api.constrains("signup_pending", "wellhub_subscription_enrolled")
    def _check_signup_pending_vs_subscription(self):
        for rec in self:
            if rec.signup_pending and rec.wellhub_subscription_enrolled:
                raise ValidationError(
                    _(
                        "Não é possível ter inscrição pendente e contrato de assinatura Asaas ao mesmo tempo."
                    )
                )

    @api.depends(
        "subscription_value",
        "billing_type",
        "pass_credit_card_fee_to_customer",
        "pass_asaas_notification_email_sms_fee",
    )
    def _compute_asaas_charge_value_preview(self):
        api = self.env["afr.wellhub.asaas.api"]
        for rec in self:
            try:
                rec.asaas_net_before_card_preview = round(
                    float(api.subscription_net_before_card_fee_for_asaas(rec)),
                    2,
                )
                rec.asaas_charge_value_preview = api.subscription_value_for_asaas(rec)
            except Exception:
                rec.asaas_net_before_card_preview = 0.0
                rec.asaas_charge_value_preview = 0.0

    @api.constrains("email")
    def _check_email(self):
        for rec in self:
            if rec.email and "@" not in rec.email:
                raise ValidationError(_("Informe um e-mail válido."))

    def _asaas_external_reference(self):
        self.ensure_one()
        return f"afr_wh_{self.id}"

    def _asaas_subscription_external_reference(self):
        """Referência externa só da assinatura (distinta do cliente) para o Asaas."""
        self.ensure_one()
        return f"afr_wh_sub_{self.id}"

    def _get_effective_billing_type(self):
        """Forma de pagamento efetiva (campo do colaborador ou padrão nas configurações)."""
        self.ensure_one()
        if self.billing_type:
            return self.billing_type
        return (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("afr_wellhub.default_billing_type", "PIX")
            or "PIX"
        )

    def _asaas_subscription_discount_interest_fine_payload(self):
        """Monta discount, interest e fine para o JSON da assinatura Asaas (somente se preenchidos)."""
        self.ensure_one()
        extra = {}
        dtype = self.asaas_discount_type or "none"
        if dtype in ("PERCENTAGE", "FIXED") and (self.asaas_discount_value or 0) > 0:
            extra["discount"] = {
                "type": dtype,
                "value": float(self.asaas_discount_value),
                "dueDateLimitDays": int(self.asaas_discount_due_date_limit_days or 0),
            }
        if (self.asaas_interest_monthly_percent or 0) > 0:
            extra["interest"] = {
                "value": float(self.asaas_interest_monthly_percent),
            }
        ftype = self.asaas_fine_type or "none"
        if ftype in ("PERCENTAGE", "FIXED") and (self.asaas_fine_value or 0) > 0:
            extra["fine"] = {
                "type": ftype,
                "value": float(self.asaas_fine_value),
            }
        return extra

    @api.constrains(
        "asaas_discount_type",
        "asaas_discount_value",
        "asaas_fine_type",
        "asaas_fine_value",
        "asaas_interest_monthly_percent",
    )
    def _check_asaas_discount_interest_fine(self):
        for rec in self:
            dtype = rec.asaas_discount_type or "none"
            if dtype in ("PERCENTAGE", "FIXED"):
                if not rec.asaas_discount_value or rec.asaas_discount_value <= 0:
                    raise ValidationError(
                        _("Com tipo de desconto definido, informe um valor de desconto positivo.")
                    )
            elif dtype == "none" and (rec.asaas_discount_value or 0) > 0:
                raise ValidationError(
                    _("Para usar desconto, selecione o tipo (percentual ou valor fixo).")
                )
            ftype = rec.asaas_fine_type or "none"
            if ftype in ("PERCENTAGE", "FIXED"):
                if not rec.asaas_fine_value or rec.asaas_fine_value <= 0:
                    raise ValidationError(
                        _("Com tipo de multa definido, informe um valor de multa positivo.")
                    )
            elif ftype == "none" and (rec.asaas_fine_value or 0) > 0:
                raise ValidationError(
                    _("Para usar multa, selecione o tipo (percentual ou valor fixo).")
                )
            if (rec.asaas_interest_monthly_percent or 0) < 0:
                raise ValidationError(_("Juros ao mês não pode ser negativo."))

    @api.constrains("asaas_subscription_id")
    def _check_asaas_subscription_id_format(self):
        """Garante que o id armazenado seja de assinatura (sub_), não de cobrança avulsa (pay_)."""
        for rec in self:
            sid = (rec.asaas_subscription_id or "").strip()
            if sid and not sid.startswith("sub_"):
                raise ValidationError(
                    _(
                        "O campo 'Assinatura Asaas' deve conter o id de uma assinatura "
                        "(prefixo sub_). Valores como pay_ indicam cobrança avulsa e não "
                        "devem ser gravados aqui."
                    )
                )

    @api.constrains("wellhub_subscription_enrolled", "billing_type")
    def _check_billing_for_recurring_subscription(self):
        for rec in self:
            if not rec.wellhub_subscription_enrolled:
                continue
            billing = rec._get_effective_billing_type()
            if billing == "UNDEFINED":
                raise ValidationError(
                    _(
                        "Para criar assinatura recorrente no Asaas, defina a forma de pagamento "
                        "como Pix, Boleto ou Cartão (no colaborador ou nas configurações padrão). "
                        "O valor 'Indefinido' não é permitido com contrato de assinatura Asaas ativo."
                    )
                )

    @api.model
    def default_get(self, fields_list):
        """Preenche desconto, juros e multa a partir do bloco Assinaturas (padrão) em Ajustes."""
        res = super().default_get(fields_list)
        defs = self._get_assinaturas_default_discount_interest_fine()
        for fname, val in defs.items():
            if fname in fields_list:
                res[fname] = val
        return res

    def write(self, vals):
        res = super().write(vals)
        if "wellhub_subscription_enrolled" in vals and not vals["wellhub_subscription_enrolled"]:
            # Desinscrito: troca de cartão em andamento e link do e-mail deixam de valer.
            swapping = self.filtered(
                lambda r: r.card_update_pending
                or r.card_update_token
                or r.card_update_old_subscription_id
            )
            if swapping:
                swapping._card_update_reset(clear_token=True)
        if self.env.context.get("afr_wellhub_skip_asaas_sync"):
            return res
        if any(
            k in vals
            for k in (
                "wellhub_subscription_enrolled",
                "name",
                "email",
                "phone",
                "cpf_cnpj",
                "subscription_value",
                "billing_type",
                "subscription_cycle",
                "next_due_date",
                "pass_credit_card_fee_to_customer",
                "pass_asaas_notification_email_sms_fee",
                "asaas_discount_type",
                "asaas_discount_value",
                "asaas_discount_due_date_limit_days",
                "asaas_interest_monthly_percent",
                "asaas_fine_type",
                "asaas_fine_value",
            )
        ):
            self._sync_asaas_subscription_state()
        return res

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if not self.env.context.get("afr_wellhub_skip_asaas_sync"):
            records._sync_asaas_subscription_state()
        return records

    def _sync_asaas_subscription_state(self):
        """Ativação: cria cliente + (checkout se portal, senão assinatura direto). Desativação: remove assinatura no Asaas."""
        api = self.env["afr.wellhub.asaas.api"]
        for rec in self:
            if not rec.id:
                continue
            if rec.wellhub_subscription_enrolled:
                if rec.asaas_subscription_id:
                    continue
                if rec.portal_inscription:
                    # Fluxo portal: subscription nasce no webhook CHECKOUT_PAID; aqui só
                    # garantimos customer e checkout válido.
                    try:
                        customer_id = api.customer_ensure(rec)
                        rec.with_context(afr_wellhub_skip_asaas_sync=True).write(
                            {"asaas_customer_id": customer_id}
                        )
                        rec._ensure_active_checkout()
                    except UserError:
                        raise
                    except Exception as e:
                        raise UserError(
                            _("Não foi possível criar o checkout no Asaas: %s") % str(e)
                        ) from e
                    continue
                try:
                    customer_id = api.customer_ensure(rec)
                    sub = api.subscription_create(rec, customer_id)
                    sub_id = sub.get("id") or ""
                    rec.with_context(afr_wellhub_skip_asaas_sync=True).write(
                        {
                            "asaas_customer_id": customer_id,
                            "asaas_subscription_id": sub_id,
                        }
                    )
                except UserError:
                    raise
                except Exception as e:
                    raise UserError(
                        _("Não foi possível criar a assinatura no Asaas: %s") % str(e)
                    ) from e
            else:
                if rec.asaas_subscription_id:
                    try:
                        api.subscription_delete(rec.asaas_subscription_id)
                    except UserError as e:
                        raise UserError(
                            _(
                                "Não foi possível cancelar a assinatura no Asaas. "
                                "Verifique a configuração ou o painel Asaas. Detalhes: %s"
                            )
                            % e
                        ) from e
                    rec.with_context(afr_wellhub_skip_asaas_sync=True).write(
                        {"asaas_subscription_id": False}
                    )

    def _ensure_active_checkout(self):
        """Retorna URL do checkout vigente; reusa se ainda válido (CREATED + não expirado), senão cria novo.

        Garante `asaas_customer_id` populado localmente antes da criação do checkout — sem isso,
        as ações de backend ("Sincronizar cobranças Asaas") e o handler do webhook não conseguem
        relacionar pagamentos do Asaas ao colaborador (faltam tanto customer quanto subscription
        no model local).

        Documentação: https://docs.asaas.com/docs/checkout-com-assinatura-recorrente
        """
        self.ensure_one()
        now = fields.Datetime.from_string(fields.Datetime.now())
        cached_url = (self.asaas_checkout_url or "").strip()
        cached_ok = cached_url.startswith(("http://", "https://"))
        if (
            self.asaas_checkout_id
            and cached_ok
            and self.asaas_checkout_status == "CREATED"
            and self.asaas_checkout_expires_at
            and self.asaas_checkout_expires_at > now
        ):
            return cached_url

        api = self.env["afr.wellhub.asaas.api"]
        # Garante customer Asaas dedupado (POST /v3/customers ou GET por externalReference/CPF)
        # antes do checkout, e o passa via campo `customer` no payload — sem isso o Checkout
        # cria customer novo a cada chamada via customerData (Asaas painel acumula dezenas de
        # registros idênticos do mesmo CPF/email).
        if not self.asaas_customer_id:
            customer_id = api.customer_ensure(self)
            if customer_id:
                self.with_context(afr_wellhub_skip_asaas_sync=True).write(
                    {"asaas_customer_id": customer_id}
                )
        response = api.checkout_create(self, customer_id=self.asaas_customer_id or None)
        checkout_id = (response.get("id") or "").strip()
        checkout_url = api.checkout_extract_url(response)
        if not checkout_id or not checkout_url:
            _logger.warning(
                "Asaas checkout: resposta sem id ou url. response=%s",
                json.dumps(response)[:500] if isinstance(response, dict) else str(response)[:500],
            )
            raise UserError(
                _("Resposta inesperada do Asaas ao criar checkout (id ou URL ausente).")
            )
        minutes = api._checkout_minutes_to_expire()
        expires_at = now + timedelta(minutes=minutes)
        self.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "asaas_checkout_id": checkout_id,
                "asaas_checkout_url": checkout_url,
                "asaas_checkout_status": "CREATED",
                "asaas_checkout_expires_at": fields.Datetime.to_string(expires_at),
            }
        )
        return checkout_url

    def _ensure_card_update_checkout(self):
        """Cria o checkout de troca de cartão e devolve a URL.

        O valor vem da assinatura atual no Asaas (não é recalculado pelas configurações) e o
        vencimento da nova assinatura é hoje. Não toca ``asaas_checkout_*`` nem ``signup_*``.
        """
        self.ensure_one()
        if not self.card_update_pending:
            # A troca foi descartada (abandono/bloqueio/conclusão) antes de a thread rodar.
            return False
        now = fields.Datetime.from_string(fields.Datetime.now())
        cached_url = (self.card_update_checkout_url or "").strip()
        if (
            self.card_update_checkout_id
            and cached_url.startswith(("http://", "https://"))
            and self.card_update_checkout_expires_at
            and self.card_update_checkout_expires_at > now
        ):
            return cached_url

        api = self.env["afr.wellhub.asaas.api"]
        sub = api.subscription_get(self.asaas_subscription_id) or {}
        value = float(sub.get("value") or 0)
        skip = self.with_context(afr_wellhub_skip_asaas_sync=True)
        skip.write({"next_due_date": fields.Date.context_today(self)})
        response = api.checkout_create(
            self,
            customer_id=self.asaas_customer_id or None,
            value=value,
            external_reference=api._checkout_card_update_external_reference(self),
        )
        checkout_id = (response.get("id") or "").strip()
        checkout_url = api.checkout_extract_url(response)
        if not checkout_id or not checkout_url:
            _logger.warning(
                "Asaas checkout de troca: resposta sem id ou url. response=%s",
                json.dumps(response)[:500] if isinstance(response, dict) else str(response)[:500],
            )
            raise UserError(
                _("Resposta inesperada do Asaas ao criar checkout (id ou URL ausente).")
            )
        # Conta a validade a partir da resposta: o POST pode levar 45-60 s.
        created_at = fields.Datetime.from_string(fields.Datetime.now())
        expires_at = created_at + timedelta(minutes=api._checkout_minutes_to_expire())
        skip.write(
            {
                "card_update_checkout_id": checkout_id,
                "card_update_checkout_url": checkout_url,
                "card_update_checkout_expires_at": fields.Datetime.to_string(expires_at),
            }
        )
        return checkout_url

    def _asaas_reconcile_throttle(self):
        """Pausa (s) entre GETs individuais do collect; ICP ``afr_wellhub.reconcile_throttle_seconds``."""
        raw = self.env["ir.config_parameter"].sudo().get_param(
            "afr_wellhub.reconcile_throttle_seconds", "0.5"
        )
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 0.5
        if not math.isfinite(value):
            return 0.5
        return max(value, 0.0)

    def _asaas_reconcile_max_single_gets(self):
        """Teto de GETs individuais por execução; ICP ``afr_wellhub.reconcile_max_single_gets``."""
        raw = self.env["ir.config_parameter"].sudo().get_param(
            "afr_wellhub.reconcile_max_single_gets", "300"
        )
        try:
            return max(int(raw), 0)
        except (TypeError, ValueError):
            return 300

    def _asaas_reconcile_collect(self):
        """Compara Odoo x Asaas (SOMENTE GET; não altera nada no Odoo nem no Asaas).

        Opera sobre o recordset ou, se vazio, sobre todos os colaboradores com assinatura.
        Devolve uma linha por colaborador (ver chaves abaixo).

        Usa listagens em massa (assinaturas com removidas + cobranças OVERDUE/PENDING), cujo
        número de requisições depende do tamanho da conta Asaas (100 itens por página), não do
        escopo. GET individual só para o resíduo: assinatura ausente da listagem (confirmação) e
        cobrança local em aberto que não está em aberto no Asaas — com pausa entre eles, teto
        por execução e parada total no primeiro HTTP 429. Consultar uma a uma estourava o
        limite do Asaas (429 bloqueia a conta por minutos).
        """
        api = self.env["afr.wellhub.asaas.api"]
        recs = self or self.search([("asaas_subscription_id", "!=", False)])
        scope = [
            (rec, (rec.asaas_subscription_id or "").strip())
            for rec in recs
            if (rec.asaas_subscription_id or "").strip()
        ]
        if not scope:
            return []

        def error_row(rec, sub_id, exc):
            # Falha transitória (rede, 429, 5xx, teto): linha de erro, nunca aplicável.
            return {
                "collaborator_id": rec.id,
                "name": rec.name,
                "local_subscription_id": sub_id,
                "remote_status": None,
                "payment_diffs": [],
                "divergent": False,
                "error": str(exc),
            }

        # As listagens cobrem a conta Asaas inteira (TotalPass, rifa etc. também): só os ids
        # são casados com os registros locais; nada mais delas é usado.
        try:
            remote_subs = api.subscriptions_list_all(include_deleted=True)
            remote_open = {}
            for status in ("OVERDUE", "PENDING"):
                remote_open.update(api.payments_list_by_status(status))
        except Exception as exc:
            # Sem a listagem completa, "ausente" não significa NOT_FOUND: tudo vira erro.
            _logger.warning("Reconcile: falha na listagem em massa do Asaas: %s", exc)
            return [error_row(rec, sub_id, exc) for rec, sub_id in scope]

        throttle = self._asaas_reconcile_throttle()
        max_single = self._asaas_reconcile_max_single_gets()
        single_calls = [0]

        def single_get(fetch):
            """GET individual com teto e pausa entre chamadas."""
            if single_calls[0] >= max_single:
                raise UserError(
                    _("limite de consultas individuais atingido; rode de novo")
                )
            if single_calls[0] and throttle:
                time.sleep(throttle)
            single_calls[0] += 1
            return fetch()

        def fetch_payment(payment_id):
            data = api._request("GET", f"/v3/payments/{payment_id}", allow_404=True)
            if data is None:
                return "ABSENT"
            if data.get("deleted"):
                # Cobrança removida mantém o status anterior: checar deleted antes de status.
                return "DELETED"
            return (data.get("status") or "").upper()

        rows = []
        for idx, (rec, sub_id) in enumerate(scope):
            try:
                remote_status = remote_subs.get(sub_id)
                if remote_status is None:
                    # Ausência na listagem não basta para NOT_FOUND: confirma individualmente.
                    remote_status = single_get(
                        lambda: api.subscription_fetch_status(sub_id)
                    )
                diffs = []
                for pay in rec.payment_ids.filtered(
                    lambda p: (p.status or "").upper() in ("OVERDUE", "PENDING")
                ):
                    local = (pay.status or "").upper()
                    pid = pay.asaas_payment_id
                    if pid in remote_open:
                        remote = remote_open[pid]
                    else:
                        remote = single_get(lambda: fetch_payment(pid))
                    if remote != local:
                        diffs.append(
                            {
                                "payment_id": pid,
                                "local_status": local,
                                "remote_status": remote,
                            }
                        )
            except AsaasRateLimited as exc:
                # Conta bloqueada: nenhuma requisição a mais; este e os restantes viram erro.
                _logger.warning(
                    "Reconcile: Asaas 429 no colaborador %s; interrompendo consultas: %s",
                    rec.id,
                    exc,
                )
                rows.extend(error_row(r, s, exc) for r, s in scope[idx:])
                return rows
            except Exception as exc:
                _logger.warning(
                    "Reconcile: não foi possível consultar o colaborador %s: %s", rec.id, exc
                )
                rows.append(error_row(rec, sub_id, exc))
                continue
            rows.append(
                {
                    "collaborator_id": rec.id,
                    "name": rec.name,
                    "local_subscription_id": sub_id,
                    "remote_status": remote_status,
                    "payment_diffs": diffs,
                    "divergent": remote_status != "ACTIVE" or bool(diffs),
                }
            )
        return rows

    @api.model
    def _asaas_reconcile_apply(self, rows):
        """Aplica as linhas divergentes: grava o status remoto e ressincroniza cobranças.

        Não chama POST/PUT/DELETE no Asaas (a sincronização só faz GET).
        """
        for row in rows or []:
            # Linha com erro ou sem status remoto real nunca é aplicada: um valor transitório
            # em asaas_subscription_remote_status zeraria a inadimplência.
            if row.get("error") or not row.get("divergent") or not row.get("remote_status"):
                continue
            rec = self.browse(row.get("collaborator_id")).exists()
            if not rec:
                continue
            if (row.get("local_subscription_id") or "").strip() != (
                rec.asaas_subscription_id or ""
            ).strip():
                # Assinatura mudou (ex.: troca de cartão) depois da coleta: snapshot velho.
                _logger.warning(
                    "Reconcile: linha do colaborador %s ignorada; assinatura coletada %s, "
                    "atual %s.",
                    rec.id,
                    row.get("local_subscription_id") or "—",
                    rec.asaas_subscription_id or "—",
                )
                continue
            rec = rec.with_context(afr_wellhub_skip_asaas_sync=True)
            rec.write({"asaas_subscription_remote_status": row.get("remote_status")})
            try:
                with self.env.cr.savepoint():
                    rec._sync_payments_from_asaas_impl()
            except Exception as exc:
                _logger.warning(
                    "Reconcile: sync de cobranças falhou para colaborador %s: %s",
                    rec.id,
                    exc,
                )
                rec.message_post(
                    body=_(
                        "Conferência com Asaas: status remoto gravado (%(st)s), mas a "
                        "sincronização das cobranças falhou: %(err)s"
                    )
                    % {"st": row.get("remote_status"), "err": exc}
                )

    def _sync_payments_from_asaas_impl(self):
        """Atualiza espelhos e status das cobranças via GET /v3/payments (sem UI)."""
        api = self.env["afr.wellhub.asaas.api"]
        Payment = self.env["wellhub.asaas.payment"]
        for rec in self:
            if not rec.asaas_customer_id and not rec.asaas_subscription_id:
                raise UserError(
                    _("Não há cliente ou assinatura Asaas vinculada a este colaborador.")
                )
            seen_ids = set()
            offset = 0
            while True:
                data = api.payments_list(
                    customer_id=rec.asaas_customer_id or None,
                    subscription_id=rec.asaas_subscription_id or None,
                    offset=offset,
                    limit=100,
                )
                chunk = data.get("data") or []
                for item in chunk:
                    # Cliente com mesmo CPF pode ter assinatura do outro programa
                    # (Wellhub/TotalPass) na mesma conta Asaas: ignora cobranças alheias.
                    item_sub = (item.get("subscription") or "").strip()
                    if item_sub and (
                        (rec.asaas_subscription_id and item_sub != rec.asaas_subscription_id)
                        or (
                            not rec.asaas_subscription_id
                            and not self._asaas_subscription_is_ours(item_sub)
                        )
                    ):
                        continue
                    pid = item.get("id")
                    if pid is not None:
                        seen_ids.add(str(pid))
                    Payment.upsert_from_asaas_payment_dict(item, rec)
                if not data.get("hasMore"):
                    break
                offset += len(chunk)
                if not chunk:
                    break
            Payment.mark_absent_from_sync_as_excluded(
                rec, seen_ids, subscription_id=rec.asaas_subscription_id or None
            )
            # Backfill do vínculo de assinatura no colaborador. O Checkout cria a subscription
            # no Asaas, mas sem o webhook CHECKOUT_PAID/PAYMENT_* o campo asaas_subscription_id
            # local fica vazio — e o cálculo de «Assinatura ativa»/adimplência depende dele. As
            # cobranças espelhadas trazem o `subscription`; adota o da cobrança mais recente
            # (payment_ids vem ordenado por due_date desc, id desc) quando o colaborador ainda
            # não tem assinatura vinculada. Idempotente; não altera vínculo já existente.
            if not rec.asaas_subscription_id:
                latest_sub = next(
                    (
                        p.asaas_subscription_id.strip()
                        for p in rec.payment_ids
                        if (p.asaas_subscription_id or "").strip()
                    ),
                    "",
                )
                if latest_sub:
                    rec.with_context(afr_wellhub_skip_asaas_sync=True).write(
                        {"asaas_subscription_id": latest_sub}
                    )
            # Atualiza campos armazenados «Assinatura Wellhub ativa» / adimplência após o espelho.
            rec._compute_wellhub_subscription_status()

    def action_sync_payments_from_asaas(self):
        """Sincroniza cobranças via GET /v3/payments (cliente ou assinatura)."""
        self._sync_payments_from_asaas_impl()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Asaas"),
                "message": _("Cobranças sincronizadas."),
                "type": "success",
                "sticky": False,
            },
        }

    @api.model
    def _dunning_auto_enabled(self):
        """True se o envio automático do e-mail de regularização está ligado nos ajustes."""
        value = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("afr_wellhub.dunning_auto_send", "False")
        )
        return value in ("1", "true", "True")

    @api.model
    def _webhook_process_payment(self, payment, event=None):
        """Localiza colaborador pelo customer/subscription/checkout Asaas e atualiza wellhub.asaas.payment.

        Com ``event`` de cobrança em atraso/recusada na assinatura atual e o envio automático
        ligado, só agenda o cron horário: o envio (Asaas + e-mail) nunca roda dentro do webhook.

        A ordem de fallback (subscription → customer → checkoutSession) protege contra
        divergência: no fluxo via Checkout o customer criado pelo Asaas pode não bater com
        qualquer customer pré-existente que tivéssemos localmente (Checkout não dedupa).
        """
        if not isinstance(payment, dict):
            return
        subscription_id = (payment.get("subscription") or "").strip()
        customer_id = (payment.get("customer") or "").strip()
        checkout_session_id = (payment.get("checkoutSession") or "").strip()
        Collab = self.sudo()
        collab = Collab.browse()
        # Cobrança da assinatura nova de uma troca de cartão em andamento: antes de qualquer
        # fallback, para que a nova assinatura nunca seja adotada por "descoberta" enquanto
        # não está paga (cartão recusado mantém a antiga).
        if checkout_session_id:
            swap_collab = Collab.search(
                [
                    ("card_update_pending", "=", True),
                    ("card_update_checkout_id", "=", checkout_session_id),
                ],
                limit=1,
            )
            if swap_collab:
                swap_collab._webhook_process_card_update_payment(payment)
                return
        if subscription_id:
            collab = Collab.search(
                [("asaas_subscription_id", "=", subscription_id)], limit=1
            )
        # Mesma conta Asaas atende Wellhub e TotalPass e cada webhook recebe todos os
        # eventos. checkoutSession é exclusivo de cada módulo: se veio e não é nosso, a
        # cobrança é do outro programa. Só sem checkoutSession cai no fallback por customer
        # (cliente com mesmo CPF pode estar nos dois programas), confirmando a assinatura.
        if not collab and checkout_session_id:
            collab = Collab.search(
                [("asaas_checkout_id", "=", checkout_session_id)], limit=1
            )
        elif not collab and customer_id:
            collab = Collab.search(
                [("asaas_customer_id", "=", customer_id)], limit=1
            )
            # Assinatura aposentada do colaborador encontrado é nossa por definição: dispensa
            # o GET no Asaas.
            if (
                collab
                and subscription_id
                and subscription_id not in collab._retired_subscription_ids()
                and not self._asaas_subscription_is_ours(subscription_id)
            ):
                collab = Collab.browse()
        if not collab:
            _logger.warning(
                "Asaas webhook payment: colaborador não encontrado "
                "(payment_id=%s, sub=%s, customer=%s, checkout=%s).",
                payment.get("id"), subscription_id or "—",
                customer_id or "—", checkout_session_id or "—",
            )
            return
        # Garante asaas_customer_id e asaas_subscription_id locais alinhados ao payload.
        updates = {}
        if customer_id and customer_id != (collab.asaas_customer_id or ""):
            updates["asaas_customer_id"] = customer_id
        if subscription_id and subscription_id in collab._retired_subscription_ids():
            # Cobrança de assinatura aposentada: só espelha; não readota a assinatura.
            if updates:
                collab.with_context(afr_wellhub_skip_asaas_sync=True).write(updates)
            self.env["wellhub.asaas.payment"].sudo().upsert_from_asaas_payment_dict(
                payment, collab
            )
            collab._compute_wellhub_subscription_status()
            return
        # Troca de cartão pendente e cobrança de outra assinatura (sem checkoutSession): é a
        # nova da troca. Nunca adota por "descoberta"; só conclui a troca se estiver paga.
        if (
            collab.card_update_pending
            and subscription_id
            and subscription_id != (collab.asaas_subscription_id or "")
        ):
            if updates:
                collab.with_context(afr_wellhub_skip_asaas_sync=True).write(updates)
            collab._webhook_process_card_update_payment(payment)
            return
        # Quando a subscription_id é descoberta agora (não havia antes), aplica metadata
        # local (description, juros, multa, notifyCustomer) na subscription Asaas via PUT —
        # o Checkout não propaga esses campos na criação automática da subscription, e nem
        # sempre o evento CHECKOUT_PAID dispara antes do PAYMENT_*.
        subscription_just_discovered = bool(
            subscription_id and subscription_id != (collab.asaas_subscription_id or "")
        )
        if subscription_just_discovered:
            updates["asaas_subscription_id"] = subscription_id
        if updates:
            collab.with_context(afr_wellhub_skip_asaas_sync=True).write(updates)
        if subscription_just_discovered:
            try:
                self.env["afr.wellhub.asaas.api"].subscription_apply_local_metadata(
                    collab, subscription_id
                )
            except Exception:
                _logger.exception(
                    "Wellhub webhook payment: falha ao aplicar metadados em %s "
                    "(collaborator id=%s).", subscription_id, collab.id,
                )
        self.env["wellhub.asaas.payment"].sudo().upsert_from_asaas_payment_dict(
            payment, collab
        )
        collab._compute_wellhub_subscription_status()
        if (
            event in _DUNNING_TRIGGER_EVENTS
            and subscription_id
            and subscription_id == (collab.asaas_subscription_id or "")
            and self._dunning_auto_enabled()
        ):
            try:
                with self.env.cr.savepoint():
                    self.env.ref(
                        "afr_wellhub.ir_cron_sync_asaas_payments"
                    ).sudo()._trigger()
            except Exception:
                _logger.exception(
                    "Wellhub webhook payment: falha ao agendar o cron (collaborator id=%s).",
                    collab.id,
                )

    def _card_update_reset(self, clear_token=False):
        """Descarta a troca de cartão em andamento (abandono: nada muda no Asaas).

        Mantém ``card_update_token``/``card_update_token_expiry`` salvo ``clear_token``: o
        link do e-mail continua válido e o próximo clique reavalia do zero.
        """
        vals = {
            "card_update_pending": False,
            "card_update_checkout_id": False,
            "card_update_checkout_url": False,
            "card_update_checkout_expires_at": False,
            "card_update_started_at": False,
            "card_update_old_subscription_id": False,
            "card_update_old_payment_id": False,
        }
        if clear_token:
            vals.update({"card_update_token": False, "card_update_token_expiry": False})
        self.with_context(afr_wellhub_skip_asaas_sync=True).write(vals)

    def _webhook_process_card_update_checkout(self, checkout, event):
        """Evento do checkout de troca de cartão atual (``card_update_checkout_id``).

        ``CHECKOUT_PAID`` conclui a troca com a assinatura criada por este checkout;
        expirado/cancelado é abandono (spec §5, nada muda): descarta a troca inteira e o
        próximo clique no link reavalia do zero. Não mexe em ``asaas_checkout_*`` nem
        ``signup_*``.
        """
        self.ensure_one()
        if event in ("CHECKOUT_EXPIRED", "CHECKOUT_CANCELED"):
            self._card_update_reset()
            return
        if event != "CHECKOUT_PAID" or not self.card_update_pending:
            return
        sub_obj = checkout.get("subscription")
        sub_id = ""
        if isinstance(sub_obj, dict):
            sub_id = (sub_obj.get("id") or "").strip()
        if not sub_id:
            old = (self.card_update_old_subscription_id or self.asaas_subscription_id or "")
            exclude = self._retired_subscription_ids() | ({old.strip()} - {""})
            api = self.env["afr.wellhub.asaas.api"]
            customer = (checkout.get("customer") or "").strip() or self.asaas_customer_id
            sub_id = api.subscription_find_by_external_reference(
                self._asaas_subscription_external_reference(), exclude_ids=exclude
            ) or ""
            if not sub_id:
                # O mesmo customer pode ter assinatura TotalPass: só aceita a do Wellhub.
                sub_id = (
                    api.subscription_find_latest_for_customer(customer, exclude_ids=exclude)
                    or ""
                )
                if sub_id and not self._asaas_subscription_is_ours(sub_id):
                    sub_id = ""
        if not sub_id:
            # A cobrança paga da nova assinatura (PAYMENT_CONFIRMED) também conclui a troca.
            _logger.warning(
                "Asaas webhook checkout: troca de cartão paga sem assinatura nova localizada "
                "(checkout=%s, collaborator id=%s).",
                checkout.get("id"),
                self.id,
            )
            return
        self._card_update_complete(sub_id, checkout_id=(checkout.get("id") or "").strip() or None)

    def _webhook_process_stale_card_update_paid(self, checkout):
        """``CHECKOUT_PAID`` de um checkout de troca deste colaborador que não é o atual.

        Com troca pendente ele é a troca (o colaborador pagou um link anterior): conclui com a
        assinatura dele. Sem troca pendente é um pagamento a mais (outro checkout já concluiu
        a troca): não muda nada e avisa o administrador para conferir/estornar.
        """
        self.ensure_one()
        checkout_id = (checkout.get("id") or "").strip()
        if self.card_update_pending:
            self._webhook_process_card_update_checkout(checkout, "CHECKOUT_PAID")
            return
        sub_obj = checkout.get("subscription")
        sub_id = (sub_obj.get("id") or "").strip() if isinstance(sub_obj, dict) else ""
        if sub_id and sub_id == (self.asaas_subscription_id or "").strip():
            # Reenvio do CHECKOUT_PAID do checkout que concluiu a troca.
            _logger.info(
                "Asaas webhook checkout: troca %s já concluída (collaborator id=%s); ignorado.",
                checkout_id,
                self.id,
            )
            return
        note = str(
            _(
                "Checkout de troca antigo %s foi pago depois de outro — possível cobrança "
                "dupla, conferir/estornar no Asaas."
            )
            % checkout_id
        )
        summary = [note]
        if sub_id:
            summary.append(str(_("Assinatura criada por esse checkout: %s") % sub_id))
        summary.append(
            str(_("Assinatura vigente: %s") % (self.asaas_subscription_id or "—"))
        )
        _logger.warning(
            "Asaas webhook checkout: checkout de troca %s pago sem troca pendente "
            "(collaborator id=%s, sub=%s).",
            checkout_id,
            self.id,
            sub_id or "—",
        )
        self._card_update_alert("paid-stale:%s" % (checkout_id or sub_id), summary)

    def _card_update_alert(self, key, summary):
        """Aviso de troca que precisa de conferência manual: nota no chatter + e-mail interno.

        Uma vez por ``key``: o Asaas reenvia webhooks (e ``CHECKOUT_PAID`` e
        ``PAYMENT_CONFIRMED`` chegam os dois), e cada reenvio não deve gerar outro aviso.
        """
        self.ensure_one()
        marker = str(_("Referência do aviso: %s") % key)
        already = self.env["mail.message"].sudo().search_count(
            [
                ("model", "=", self._name),
                ("res_id", "=", self.id),
                ("message_type", "!=", "email_outgoing"),
                ("body", "ilike", marker),
            ],
            limit=1,
        )
        if already:
            _logger.info(
                "Wellhub troca de cartão: aviso %s já registrado (collaborator id=%s).",
                key,
                self.id,
            )
            return
        lines = [str(line) for line in summary] + [marker]
        self.message_post(body=Markup("<br/>").join(lines))
        self._send_admin_template(
            "afr_wellhub.mail_template_wellhub_card_update_alert_admin",
            ctx={"summary_lines": lines},
        )

    def _webhook_process_card_update_payment(self, payment):
        """Cobrança gerada pelo checkout de troca: espelha e, se paga, conclui a troca.

        Não grava ``asaas_subscription_id``: quem adota a nova assinatura é só
        ``_card_update_complete``.
        """
        self.ensure_one()
        subscription_id = (payment.get("subscription") or "").strip()
        self.env["wellhub.asaas.payment"].sudo().upsert_from_asaas_payment_dict(
            payment, self
        )
        status = (payment.get("status") or "").strip().upper()
        if subscription_id and status in _ASAAS_PAYMENT_STATUSES_PAID:
            self._card_update_complete(
                subscription_id,
                checkout_id=(payment.get("checkoutSession") or "").strip() or None,
            )
        self._compute_wellhub_subscription_status()

    @api.model
    def _asaas_subscription_is_ours(self, subscription_id):
        """True se a assinatura Asaas pertence ao Wellhub (externalReference ``afr_wh_*`` ou
        description «[Assinatura recorrente Wellhub]»). Pertencendo a outro programa
        (Wellhub/TotalPass) devolve False. Em dúvida (sem marcas / falha de API) devolve True
        para manter o comportamento anterior.
        """
        try:
            sub = self.env["afr.wellhub.asaas.api"]._request(
                "GET", f"/v3/subscriptions/{subscription_id}"
            )
        except Exception:
            _logger.warning(
                "Wellhub webhook: não foi possível consultar assinatura %s.", subscription_id
            )
            return True
        ext_ref = (sub.get("externalReference") or "").strip()
        description = sub.get("description") or ""
        if ext_ref.startswith("afr_wh_") or "Wellhub" in description:
            return True
        if ext_ref.startswith("afr_") or "[Assinatura recorrente" in description:
            return False
        return True

    @api.model
    def _webhook_process_checkout(self, checkout, event):
        """Atualiza status do checkout local e, em CHECKOUT_PAID, vincula asaas_subscription_id.

        Localiza o colaborador por `externalReference` (`afr_wh_co_{id}` ou, troca de cartão,
        `afr_wh_cc_{id}`); fallback por `asaas_checkout_id`/`card_update_checkout_id` igual a
        `checkout.id`. O checkout de troca atual segue para `_webhook_process_card_update_checkout`. Quando o evento for `CHECKOUT_PAID`, tenta extrair
        `subscription.id` do payload e, se ausente, faz GET /v3/subscriptions filtrando pela
        externalReference da assinatura (`afr_wh_sub_{id}`).
        """
        if not isinstance(checkout, dict):
            return
        checkout_id = (checkout.get("id") or "").strip()
        if not checkout_id:
            return
        ext_ref = (checkout.get("externalReference") or "").strip()
        collab = self.browse()
        is_swap_ref = ext_ref.startswith("afr_wh_cc_")
        if ext_ref.startswith("afr_wh_co_") or is_swap_ref:
            try:
                collab_id = int(ext_ref.split("_")[-1])
            except (TypeError, ValueError):
                collab_id = 0
            if collab_id:
                collab = self.sudo().browse(collab_id).exists()
        if not collab:
            collab = self.sudo().search(
                [
                    "|",
                    ("asaas_checkout_id", "=", checkout_id),
                    ("card_update_checkout_id", "=", checkout_id),
                ],
                limit=1,
            )
        if not collab:
            _logger.warning(
                "Asaas webhook checkout: colaborador não encontrado. event=%s checkout_id=%s ext_ref=%s",
                event,
                checkout_id,
                ext_ref or "—",
            )
            return

        # Checkout de troca de cartão: caminho próprio, nunca toca o estado da inscrição.
        if checkout_id == (collab.card_update_checkout_id or ""):
            collab._webhook_process_card_update_checkout(checkout, event)
            return
        if is_swap_ref:
            if event == "CHECKOUT_PAID":
                collab._webhook_process_stale_card_update_paid(checkout)
                return
            _logger.warning(
                "Asaas webhook checkout: checkout de troca %s não é o atual de collaborator "
                "id=%s (atual=%s); ignorado. event=%s",
                checkout_id,
                collab.id,
                collab.card_update_checkout_id or "—",
                event,
            )
            return

        status_map = {
            "CHECKOUT_CREATED": "CREATED",
            "CHECKOUT_PAID": "PAID",
            "CHECKOUT_EXPIRED": "EXPIRED",
            "CHECKOUT_CANCELED": "CANCELED",
        }
        new_status = status_map.get(event)
        if not new_status:
            return

        vals = {
            "asaas_checkout_status": new_status,
            "asaas_checkout_id": collab.asaas_checkout_id or checkout_id,
        }
        # Asaas inclui o id do customer no payload de checkout (campo `customer`); ele é
        # autoritativo — o customer que de fato foi vinculado à subscription gerada pelo
        # Checkout. Pode divergir de qualquer asaas_customer_id local antigo (cenário em
        # que customer_ensure prévio criou um customer diferente do que o Checkout usou).
        checkout_customer_id = (checkout.get("customer") or "").strip()
        if checkout_customer_id and checkout_customer_id != (collab.asaas_customer_id or ""):
            vals["asaas_customer_id"] = checkout_customer_id
        sub_id_to_update = ""
        if event == "CHECKOUT_PAID":
            sub_id_to_update = collab.asaas_subscription_id or ""
            if not sub_id_to_update:
                sub_obj = checkout.get("subscription")
                sub_id = ""
                if isinstance(sub_obj, dict):
                    sub_id = (sub_obj.get("id") or "").strip()
                if not sub_id:
                    api = self.env["afr.wellhub.asaas.api"]
                    # Buscar usando o customer do payload do checkout (autoritativo), não o
                    # asaas_customer_id local (que pode ser de um customer obsoleto criado
                    # antes pelo fluxo legado).
                    customer_for_lookup = checkout_customer_id or collab.asaas_customer_id
                    sub_id = (
                        api.subscription_find_by_external_reference(
                            collab._asaas_subscription_external_reference()
                        )
                        or api.subscription_find_latest_for_customer(customer_for_lookup)
                        or ""
                    )
                if sub_id:
                    vals["asaas_subscription_id"] = sub_id
                    sub_id_to_update = sub_id
            vals.update(
                {
                    "signup_token": False,
                    "signup_token_expiry": False,
                }
            )
        already_paid = collab.asaas_checkout_status == "PAID"
        collab.with_context(afr_wellhub_skip_asaas_sync=True).write(vals)
        # Aviso interno do primeiro pagamento (checkout da inscrição). Só na transição para
        # PAID: o Asaas reenvia webhooks e não queremos e-mail duplicado.
        if event == "CHECKOUT_PAID" and not already_paid:
            collab._send_checkout_paid_admin_notification()
        # PUT /v3/subscriptions/{id} para aplicar description + discount/interest/fine que
        # o Checkout não propaga ao criar a subscription automática. Idempotente; falhas são
        # logadas mas não bloqueiam o webhook (assinatura já existe no Asaas).
        if event == "CHECKOUT_PAID" and sub_id_to_update:
            try:
                self.env["afr.wellhub.asaas.api"].subscription_apply_local_metadata(
                    collab, sub_id_to_update
                )
            except Exception:
                _logger.exception(
                    "Wellhub webhook: falha ao atualizar metadados da subscription %s "
                    "(collaborator id=%s).",
                    sub_id_to_update,
                    collab.id,
                )

    def _send_admin_template(self, xmlid, ctx=None):
        """Envia um template de aviso interno para cada colaborador do recordset.

        Usa ``afr_wellhub.admin_notification_email`` como destinatário quando preenchido (senão
        vale o ``email_to`` do template). Enfileira (``force_send=False``): o ``mail.mail`` entra
        no mesmo commit da transação chamadora. Falha é registrada e nunca levantada.
        """
        template = self.env.ref(xmlid, raise_if_not_found=False)
        if not template:
            _logger.warning("Template %s não encontrado.", xmlid)
            return
        email_to = (
            self.env["ir.config_parameter"].sudo().get_param(
                "afr_wellhub.admin_notification_email", ""
            )
            or ""
        ).strip()
        email_values = {"email_to": email_to} if email_to else None
        template = template.sudo().with_context(**(ctx or {}))
        for rec in self:
            try:
                with self.env.cr.savepoint():
                    template.send_mail(
                        rec.id, force_send=False, email_values=email_values
                    )
            except Exception:
                _logger.exception(
                    "Wellhub: falha ao enviar o template %s (collaborator id=%s).",
                    xmlid,
                    rec.id,
                )

    def _send_checkout_paid_admin_notification(self):
        """Envia aviso interno de pagamento do checkout de inscrição. Falha não bloqueia webhook."""
        self._send_admin_template(
            "afr_wellhub.mail_template_wellhub_checkout_paid_admin"
        )

    # ------------------------------------------------------------------
    # E-mail de regularização (cobrança em aberto)
    # ------------------------------------------------------------------

    def _dunning_open_payment_records(self):
        """Cobranças em aberto da assinatura atual, só no espelho local, por vencimento.

        Com ``dunning_payment_ids`` no contexto (definido por ``_dunning_send``), restringe a esse
        conjunto: o e-mail lista exatamente o que a última leitura do Asaas considerou em aberto.
        """
        self.ensure_one()
        sub_id = (self.asaas_subscription_id or "").strip()
        if not sub_id:
            return self.env["wellhub.asaas.payment"]
        today = fields.Date.context_today(self)
        records = self.payment_ids.filtered(
            lambda p: (p.asaas_subscription_id or "").strip() == sub_id
            and (
                (p.status or "").upper() == "OVERDUE"
                or (
                    (p.status or "").upper() == "PENDING"
                    and p.due_date
                    and p.due_date <= today
                )
            )
        )
        only_ids = self.env.context.get("dunning_payment_ids")
        if only_ids is not None:
            records = records.filtered(lambda p: p.id in only_ids)
        return records.sorted(lambda p: (p.due_date or fields.Date.today(), p.id))

    def _card_update_url(self):
        self.ensure_one()
        return "%s/afr_wellhub/cartao?token=%s" % (
            self.get_base_url(),
            self.card_update_token or "",
        )

    def _dunning_evaluate(self):
        """Guarda do e-mail de regularização: relê o Asaas e espelha o que está em aberto.

        Grava ``asaas_subscription_remote_status`` e faz upsert das cobranças em aberto. Erro de
        transporte/5xx do Asaas propaga (``UserError``) sem gravar nada.

        Só cobranças de cartão de crédito contam: a troca de cartão não resolve boleto/Pix.
        Havendo só cobranças em aberto de outro meio, o estado é ``not_card``.

        :return: ``{"state": "inactive"|"none"|"not_card"|"single"|"multiple",
            "payments": recordset}`` (``payments`` só com as de cartão)
        """
        self.ensure_one()
        Payment = self.env["wellhub.asaas.payment"]
        sub_id = (self.asaas_subscription_id or "").strip()
        if not sub_id:
            return {"state": "inactive", "payments": Payment}
        api = self.env["afr.wellhub.asaas.api"]
        remote = api.subscription_fetch_status(sub_id)
        open_items = api.subscription_open_payments(sub_id) if remote == "ACTIVE" else []
        self.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {"asaas_subscription_remote_status": remote}
        )
        if remote != "ACTIVE":
            return {"state": "inactive", "payments": Payment}
        payments = Payment
        non_card = 0
        for item in open_items:
            record = Payment.upsert_from_asaas_payment_dict(item, self)
            if (item.get("billingType") or "").strip().upper() != "CREDIT_CARD":
                non_card += 1
                continue
            payments |= record
        payments = payments.sorted(lambda p: (p.due_date or fields.Date.today(), p.id))
        count = len(payments)
        if count == 0:
            state = "not_card" if non_card else "none"
        else:
            state = "single" if count == 1 else "multiple"
        return {"state": state, "payments": payments}

    def _dunning_send(self, force=False):
        """Avalia no Asaas e envia o e-mail de regularização, no máximo uma vez por cobrança.

        :return: o ``state`` de ``_dunning_evaluate`` ou ``"already_sent"``.
        """
        self.ensure_one()
        result = self._dunning_evaluate()
        state, payments = result["state"], result["payments"]
        if state in ("inactive", "none", "not_card"):
            return state
        if not force and all(p.dunning_email_sent_at for p in payments):
            return "already_sent"
        template = self.env.ref("afr_wellhub.mail_template_wellhub_dunning")
        collab_sudo = self.sudo()
        if state == "single":
            collab_sudo.with_context(afr_wellhub_skip_asaas_sync=True).write(
                {
                    "card_update_token": secrets.token_urlsafe(32),
                    "card_update_token_expiry": fields.Datetime.now()
                    + timedelta(days=7),
                }
            )
        else:
            # Com 2+ em aberto a troca de cartão não é oferecida: invalida link antigo.
            collab_sudo.with_context(afr_wellhub_skip_asaas_sync=True).write(
                {"card_update_token": False, "card_update_token_expiry": False}
            )
        template.sudo().with_context(
            dunning_payment_ids=payments.ids
        ).send_mail(self.id, force_send=False)
        if state == "multiple":
            collab_sudo._send_admin_template(
                "afr_wellhub.mail_template_wellhub_dunning_admin",
                ctx={"dunning_payment_ids": payments.ids},
            )
        payments.sudo().write({"dunning_email_sent_at": fields.Datetime.now()})
        return state

    def action_send_dunning_email(self):
        """Botão do gestor: reavalia no Asaas e reenvia o e-mail (token novo)."""
        self.ensure_one()
        state = self._dunning_send(force=True)
        if state == "inactive":
            raise UserError(
                _("A assinatura não está ativa no Asaas. Rode «Conferir com Asaas».")
            )
        if state == "none":
            raise UserError(_("Não há mensalidade em aberto no Asaas."))
        if state == "not_card":
            raise UserError(
                _(
                    "A cobrança em aberto não é de cartão de crédito; "
                    "a troca de cartão não se aplica."
                )
            )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Asaas"),
                "message": _("E-mail de regularização enviado."),
                "type": "success",
                "sticky": False,
            },
        }

    def action_sync_wellhub_api(self):
        """Placeholder para integração futura com API Wellhub (sem documentação no escopo atual)."""
        self.ensure_one()
        raise UserError(
            _(
                "Integração com a API Wellhub ainda não está implementada. "
                "Use o campo 'Contrato assinatura Asaas (recorrência)' até haver especificação da API."
            )
        )

    def unlink(self):
        api = self.env["afr.wellhub.asaas.api"]
        for rec in self:
            if rec.asaas_subscription_id:
                try:
                    api.subscription_delete(rec.asaas_subscription_id)
                except UserError:
                    # Permite excluir no Odoo mesmo se a API falhar; operador trata no Asaas.
                    pass
        return super().unlink()

    @api.model
    def cron_update_asaas_payment_statuses(self):
        """Ação programada: atualiza status e dados das cobranças Asaas (GET /v3/payments)."""
        candidates = self.search(
            [
                "|",
                ("asaas_customer_id", "!=", False),
                ("asaas_subscription_id", "!=", False),
            ]
        )
        auto_dunning = self._dunning_auto_enabled()
        for rec in candidates:
            try:
                rec._sync_payments_from_asaas_impl()
            except UserError:
                _logger.warning(
                    "Cron Asaas: atualização de cobranças ignorada para colaborador id=%s",
                    rec.id,
                )
            if auto_dunning and rec.is_delinquent:
                # Savepoint: a falha de um colaborador (e-mail + marca) não desfaz nem bloqueia
                # os demais; o commit por colaborador preserva os envios já marcados.
                try:
                    with self.env.cr.savepoint():
                        rec._dunning_send()
                except Exception:
                    _logger.exception(
                        "Cron Asaas: falha no e-mail de regularização do colaborador id=%s",
                        rec.id,
                    )
                self._cron_commit()

    @api.model
    def _cron_commit(self):
        """Commit por colaborador no cron (isolado para os testes darem patch)."""
        self.env.cr.commit()

    @api.model
    def _portal_valid_billing_types(self):
        return frozenset({"UNDEFINED", "BOLETO", "CREDIT_CARD", "PIX"})

    @api.model
    def _portal_valid_cycles(self):
        return frozenset(
            {
                "WEEKLY",
                "BIWEEKLY",
                "MONTHLY",
                "BIMONTHLY",
                "QUARTERLY",
                "SEMIANNUALLY",
                "YEARLY",
            }
        )

    @api.model
    def _portal_bool_param(self, key, default=True):
        """Lê parâmetro sim/não usado nos padrões de inscrição pelo portal."""
        raw = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(key, "true" if default else "false")
            or ""
        ).lower()
        return raw in ("1", "true", "yes", "on")

    @api.model
    def _get_assinaturas_default_discount_interest_fine(self):
        """Padrões do bloco Assinaturas (Ajustes) para desconto, juros e multa na API Asaas."""
        icp = self.env["ir.config_parameter"].sudo()
        return {
            "asaas_discount_type": icp.get_param(
                "afr_wellhub.default_asaas_discount_type", "none"
            )
            or "none",
            "asaas_discount_value": float(
                icp.get_param("afr_wellhub.default_asaas_discount_value", "0") or 0
            ),
            "asaas_discount_due_date_limit_days": int(
                float(
                    icp.get_param(
                        "afr_wellhub.default_asaas_discount_due_date_limit_days", "0"
                    )
                    or 0
                )
            ),
            "asaas_interest_monthly_percent": float(
                icp.get_param("afr_wellhub.default_asaas_interest_monthly_percent", "0")
                or 0
            ),
            "asaas_fine_type": icp.get_param("afr_wellhub.default_asaas_fine_type", "none")
            or "none",
            "asaas_fine_value": float(
                icp.get_param("afr_wellhub.default_asaas_fine_value", "0") or 0
            ),
        }

    @api.model
    def _merge_portal_discount_interest_fine_icp(self):
        """Portal: herda Assinaturas (padrão) quando tipo/juros/multa estão em 'Igual ao padrão'."""
        base = self._get_assinaturas_default_discount_interest_fine()
        icp = self.env["ir.config_parameter"].sudo()
        out = dict(base)

        pdt = (icp.get_param("afr_wellhub.portal_asaas_discount_type", "inherit") or "inherit").strip()
        if pdt == "inherit":
            pass
        elif pdt == "none":
            out["asaas_discount_type"] = "none"
            out["asaas_discount_value"] = 0.0
            out["asaas_discount_due_date_limit_days"] = 0
        else:
            out["asaas_discount_type"] = pdt
            out["asaas_discount_value"] = float(
                icp.get_param("afr_wellhub.portal_asaas_discount_value", "0") or 0
            )
            out["asaas_discount_due_date_limit_days"] = int(
                float(
                    icp.get_param(
                        "afr_wellhub.portal_asaas_discount_due_date_limit_days", "0"
                    )
                    or 0
                )
            )

        interest_mode = (
            icp.get_param("afr_wellhub.portal_asaas_interest_mode", "inherit") or "inherit"
        ).strip()
        if interest_mode == "inherit":
            out["asaas_interest_monthly_percent"] = base["asaas_interest_monthly_percent"]
        else:
            out["asaas_interest_monthly_percent"] = float(
                icp.get_param("afr_wellhub.portal_asaas_interest_monthly_percent", "0") or 0
            )

        pft = (icp.get_param("afr_wellhub.portal_asaas_fine_type", "inherit") or "inherit").strip()
        if pft == "inherit":
            pass
        elif pft == "none":
            out["asaas_fine_type"] = "none"
            out["asaas_fine_value"] = 0.0
        else:
            out["asaas_fine_type"] = pft
            out["asaas_fine_value"] = float(
                icp.get_param("afr_wellhub.portal_asaas_fine_value", "0") or 0
            )

        return out

    @api.model
    def _get_portal_subscription_config(self):
        """Padrões de assinatura para inscrição via portal (Ajustes > Wellhub / Asaas).

        Valor: usa ``portal_default_subscription_value`` se > 0; senão o padrão geral
        ``default_subscription_value``. Forma de pagamento e periodicidade vazias no portal
        significam usar o mesmo comportamento do colaborador (campo vazio → padrão geral).
        Desconto, juros e multa: bloco Portal sobrescreve o bloco Assinaturas (padrão) quando
        não estiver em \"Igual ao padrão\".
        """
        icp = self.env["ir.config_parameter"].sudo()
        portal_sv = float(icp.get_param("afr_wellhub.portal_default_subscription_value", "0") or 0)
        global_sv = float(icp.get_param("afr_wellhub.default_subscription_value", "0") or 0)
        subscription_value = portal_sv if portal_sv > 0 else global_sv

        p_bill = (icp.get_param("afr_wellhub.portal_default_billing_type", "") or "").strip()
        billing_type = p_bill if p_bill in self._portal_valid_billing_types() else False

        p_cycle = (icp.get_param("afr_wellhub.portal_default_cycle", "") or "").strip()
        subscription_cycle = p_cycle if p_cycle in self._portal_valid_cycles() else False

        fin = self._merge_portal_discount_interest_fine_icp()
        return {
            "subscription_value": subscription_value,
            "billing_type": billing_type,
            "subscription_cycle": subscription_cycle,
            "pass_asaas_notification_email_sms_fee": self._portal_bool_param(
                "afr_wellhub.portal_pass_notification_email_sms_fee",
                default=True,
            ),
            "pass_credit_card_fee_to_customer": self._portal_bool_param(
                "afr_wellhub.portal_pass_credit_card_fee_to_customer",
                default=True,
            ),
            **fin,
        }

    @api.model
    def _prepare_portal_signup_collaborator_vals(self):
        """Campos de assinatura aplicados ao criar/atualizar cadastro pelo formulário público."""
        cfg = self._get_portal_subscription_config()
        out = {
            "pass_asaas_notification_email_sms_fee": cfg[
                "pass_asaas_notification_email_sms_fee"
            ],
            "pass_credit_card_fee_to_customer": cfg["pass_credit_card_fee_to_customer"],
        }
        if cfg["subscription_value"] > 0:
            out["subscription_value"] = cfg["subscription_value"]
        if cfg["billing_type"]:
            out["billing_type"] = cfg["billing_type"]
        if cfg["subscription_cycle"]:
            out["subscription_cycle"] = cfg["subscription_cycle"]
        out.update(
            {
                "asaas_discount_type": cfg["asaas_discount_type"],
                "asaas_discount_value": cfg["asaas_discount_value"],
                "asaas_discount_due_date_limit_days": cfg[
                    "asaas_discount_due_date_limit_days"
                ],
                "asaas_interest_monthly_percent": cfg["asaas_interest_monthly_percent"],
                "asaas_fine_type": cfg["asaas_fine_type"],
                "asaas_fine_value": cfg["asaas_fine_value"],
            }
        )
        return out

    def action_resend_signup_confirmation_email(self):
        """Reenvia o e-mail com o link de ativação (inscrição pelo portal).

        Renova token e validade (48 h), como no reenvio automático do formulário público.
        """
        self.ensure_one()
        if self.wellhub_subscription_enrolled:
            raise UserError(
                _(
                    "Não é possível reenviar o e-mail: o contrato de assinatura Asaas já foi ativado."
                )
            )
        if not self.signup_pending:
            raise UserError(
                _(
                    "Não há inscrição aguardando confirmação por e-mail. "
                    "Este reenvio aplica-se apenas a colaboradores com inscrição pendente."
                )
            )
        vals = {
            "signup_token": self._portal_new_signup_token(),
            "signup_token_expiry": self._portal_signup_token_expiry_string(),
        }
        self.with_context(afr_wellhub_skip_asaas_sync=True).write(vals)
        template = self.env.ref(
            "afr_wellhub.mail_template_wellhub_signup_activation",
            raise_if_not_found=False,
        )
        if not template:
            raise UserError(
                _("Template de e-mail de ativação não encontrado. Atualize o módulo afr_wellhub.")
            )
        template.send_mail(self.id, force_send=True)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Wellhub"),
                "message": _("E-mail de confirmação reenviado para %s.") % (self.email or ""),
                "type": "success",
                "sticky": False,
            },
        }

    def _spawn_async_checkout(self, card_update=False):
        """Cria checkout Asaas em thread background; usado para liberar o handler HTTP de imediato.

        A criação do checkout chama 1-2 endpoints Asaas (customer_ensure + POST /v3/checkouts)
        que podem levar 30-60s no sandbox e estourar o `proxy_read_timeout` do nginx (504).
        Rodar em thread permite renderizar uma página de spinner ao usuário e fazer polling
        via auto-refresh até `asaas_checkout_url` ficar pronto. A thread usa cursor próprio
        (Registry(db).cursor()) para isolar transações; commit/rollback explícitos.

        A thread espera ~1.5s antes de ler para reduzir colisão "could not serialize access due
        to concurrent update" com o COMMIT do handler HTTP, e ainda assim tenta novamente
        em caso de erro de serialização (Postgres SQLSTATE 40001).

        Com ``card_update=True`` a thread cria o checkout de troca de cartão
        (``_ensure_card_update_checkout``) em vez do checkout de inscrição.
        """
        self.ensure_one()
        db = self.env.cr.dbname
        cid = self.id

        def runner():
            time.sleep(1.5)
            registry = odoo.modules.registry.Registry(db)
            max_attempts = 3
            backoff = 1.0
            for attempt in range(1, max_attempts + 1):
                with registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    try:
                        collab = env["wellhub.collaborator"].browse(cid)
                        if card_update:
                            collab._ensure_card_update_checkout()
                        else:
                            collab._ensure_active_checkout()
                        cr.commit()
                        return
                    except Exception as e:
                        cr.rollback()
                        msg = str(e)
                        is_serialize_conflict = (
                            "could not serialize access" in msg
                            or "concurrent update" in msg
                            or getattr(e, "pgcode", "") == "40001"
                        )
                        if is_serialize_conflict and attempt < max_attempts:
                            _logger.info(
                                "Wellhub: conflito de serialização ao criar checkout "
                                "(collaborator id=%s, tentativa %s/%s). Aguardando %.1fs.",
                                cid, attempt, max_attempts, backoff,
                            )
                            time.sleep(backoff)
                            backoff *= 2
                            continue
                        _logger.exception(
                            "Wellhub: criação async de checkout falhou (collaborator id=%s).",
                            cid,
                        )
                        return

        threading.Thread(target=runner, daemon=True).start()

    # Timeout (segundos) tolerado entre o clique no /ativar e a página de checkout ficar pronta.
    # Acima disso, o usuário recebe orientação para tentar de novo em vez de spinner eterno.
    _CHECKOUT_ASYNC_TIMEOUT_SECONDS = 90

    def action_portal_activate_subscription(self):
        """Ativa assinatura Wellhub após confirmação do e-mail.

        Retorna tupla `(status, payload)`:
          - `("ready", url)` — checkout pronto, controller faz redirect 303 para `url`.
          - `("pending", elapsed_seconds)` — checkout em criação, controller renderiza spinner.
          - `("failed", message)` — criação async falhou ou estourou timeout, controller exibe
            mensagem com orientação para reenviar.

        Idempotência: re-cliques antes do pagamento reusam URL cached ou aguardam thread em
        andamento. Token e `signup_pending` permanecem até o webhook `CHECKOUT_PAID`.
        """
        self.ensure_one()
        if self.asaas_subscription_id:
            raise UserError(_("Esta inscrição já foi confirmada ou não é válida."))
        if not self.signup_token:
            raise UserError(_("Esta inscrição já foi confirmada ou não é válida."))

        if self.wellhub_subscription_enrolled:
            return self._portal_check_or_retry_checkout()

        now = fields.Datetime.from_string(fields.Datetime.now())
        if self.signup_token_expiry:
            exp = fields.Datetime.from_string(self.signup_token_expiry)
            if now > exp:
                raise UserError(
                    _("O link de ativação expirou. Solicite uma nova inscrição ou contate o suporte.")
                )

        cfg = self._get_portal_subscription_config()
        if cfg["subscription_value"] <= 0:
            raise UserError(
                _(
                    "Configure o valor da assinatura para o portal ou o valor padrão geral "
                    "em Ajustes (Wellhub / Asaas) antes de permitir ativações pelo portal."
                )
            )
        # billing_type forçado a CREDIT_CARD no fluxo do portal porque o checkout Asaas
        # é criado com billingTypes=["CREDIT_CARD"]. Necessário para que o gross-up de taxa
        # do cartão em `subscription_value_for_asaas` seja aplicado (alinha valor cobrado e
        # absorção da taxa). Se um dia o checkout passar a aceitar mais meios, ajustar aqui.
        vals = {
            "signup_pending": False,
            "signup_email_confirmed_at": fields.Datetime.now(),
            "portal_inscription": True,
            "wellhub_subscription_enrolled": True,
            "subscription_value": cfg["subscription_value"],
            "billing_type": "CREDIT_CARD",
            "subscription_cycle": cfg["subscription_cycle"] or False,
            "next_due_date": fields.Date.context_today(self),
            "pass_asaas_notification_email_sms_fee": cfg["pass_asaas_notification_email_sms_fee"],
            "pass_credit_card_fee_to_customer": cfg["pass_credit_card_fee_to_customer"],
            "asaas_discount_type": cfg["asaas_discount_type"],
            "asaas_discount_value": cfg["asaas_discount_value"],
            "asaas_discount_due_date_limit_days": cfg["asaas_discount_due_date_limit_days"],
            "asaas_interest_monthly_percent": cfg["asaas_interest_monthly_percent"],
            "asaas_fine_type": cfg["asaas_fine_type"],
            "asaas_fine_value": cfg["asaas_fine_value"],
        }
        # afr_wellhub_skip_asaas_sync evita que o write-hook bloqueie chamando Asaas síncrono —
        # a criação do checkout acontece via _spawn_async_checkout em thread background.
        self.with_context(afr_wellhub_skip_asaas_sync=True).write(vals)
        # Commit antes do spawn: a thread async usa cursor próprio (outra conexão Postgres) e
        # leria snapshot anterior ao write deste handler, causando "could not serialize access
        # due to concurrent update" quando tentasse atualizar asaas_checkout_*. Commit aqui
        # garante visibilidade entre cursors antes do trabalho assíncrono começar.
        self.env.cr.commit()
        self._spawn_async_checkout()
        return ("pending", 0)

    def _portal_check_or_retry_checkout(self):
        """Re-click após enrollment. Retorna ('ready', url) | ('pending', elapsed) | ('failed', msg)."""
        self.ensure_one()
        cached_url = (self.asaas_checkout_url or "").strip()
        if (
            cached_url.startswith(("http://", "https://"))
            and self.asaas_checkout_status == "CREATED"
        ):
            now = fields.Datetime.from_string(fields.Datetime.now())
            if (
                self.asaas_checkout_expires_at
                and self.asaas_checkout_expires_at > now
            ):
                return ("ready", cached_url)
        started = self.signup_email_confirmed_at
        if started:
            elapsed = (
                fields.Datetime.from_string(fields.Datetime.now())
                - fields.Datetime.from_string(fields.Datetime.to_string(started))
            ).total_seconds()
        else:
            elapsed = 0
        if elapsed >= self._CHECKOUT_ASYNC_TIMEOUT_SECONDS:
            # Timeout: relança thread async (caso o spawn anterior tenha morrido) e dá ao
            # usuário a opção de tentar via reenviar.
            self._spawn_async_checkout()
            return (
                "failed",
                _(
                    "A criação do link de pagamento demorou mais que o esperado. "
                    "Aguarde alguns instantes e atualize a página ou solicite um novo link."
                ),
            )
        return ("pending", int(elapsed))

    def _card_update_contact(self):
        """Contato da empresa para mensagens de bloqueio; vazio se não houver."""
        company = self.company_id.sudo()
        return " ".join(p for p in (company.email, company.phone) if p)

    def _card_update_msg_already_paid(self):
        return _("Sua mensalidade já está em dia. Não precisa fazer nada.")

    def _card_update_blocked_message(self, state):
        contact = self._card_update_contact()
        if state == "none":
            return self._card_update_msg_already_paid()
        if state == "not_card":
            if contact:
                return _(
                    "Sua mensalidade em aberto não é de cartão de crédito. "
                    "Para regularizar, fale com a empresa: %s."
                ) % contact
            return _(
                "Sua mensalidade em aberto não é de cartão de crédito. "
                "Para regularizar, fale com a empresa."
            )
        if state == "multiple":
            if contact:
                return _(
                    "Há mais de uma mensalidade em aberto. Para trocar o cartão, "
                    "fale com a empresa: %s."
                ) % contact
            return _(
                "Há mais de uma mensalidade em aberto. Para trocar o cartão, fale com a empresa."
            )
        if contact:
            return _("Sua assinatura não está ativa. Fale com a empresa: %s.") % contact
        return _("Sua assinatura não está ativa. Fale com a empresa.")

    def _portal_commit_and_spawn_card_update(self):
        """Commit + thread do checkout de troca (isolado para os testes darem patch).

        O commit antes do spawn pelo mesmo motivo de ``action_portal_activate_subscription``:
        a thread usa outro cursor e precisa enxergar os campos gravados.
        """
        self.ensure_one()
        self.env.cr.commit()
        self._spawn_async_checkout(card_update=True)

    def action_portal_card_update(self):
        """Página de troca de cartão (link do e-mail de regularização).

        Retorna ``(status, payload)``: ``("ready", url)``, ``("pending", elapsed)``,
        ``("failed", msg)`` ou ``("blocked", msg)``. Expiração do token levanta ``UserError``.

        Os passos 1-3 são só locais: o spinner recarrega a rota a cada 2 s e cada chamada ao
        Asaas pode levar 45-60 s. A única chamada ao Asaas é a avaliação do clique novo.
        """
        self.ensure_one()
        now = fields.Datetime.from_string(fields.Datetime.now())
        expiry = self.card_update_token_expiry
        if not self.card_update_token or not expiry or now > fields.Datetime.from_string(
            fields.Datetime.to_string(expiry)
        ):
            raise UserError(_("Este link expirou. Peça um novo à empresa."))

        if self.card_update_pending:
            cached_url = (self.card_update_checkout_url or "").strip()
            if cached_url.startswith(("http://", "https://")):
                if (
                    self.card_update_checkout_expires_at
                    and self.card_update_checkout_expires_at > now
                ):
                    return ("ready", cached_url)
                # Checkout pronto mas vencido: trata como clique novo (reavalia abaixo).
            elif self.card_update_started_at:
                started = self.card_update_started_at
                elapsed = (
                    now - fields.Datetime.from_string(fields.Datetime.to_string(started))
                ).total_seconds()
                if elapsed >= self._CHECKOUT_ASYNC_TIMEOUT_SECONDS:
                    self._spawn_async_checkout(card_update=True)
                    return (
                        "failed",
                        _(
                            "A criação do link de pagamento demorou mais que o esperado. "
                            "Atualize a página em alguns instantes."
                        ),
                    )
                return ("pending", int(elapsed))
            # Pendente sem URL e sem início registrado: estado órfão, trata como clique novo.

        try:
            result = self._dunning_evaluate()
        except UserError as e:
            _logger.warning(
                "Wellhub troca de cartão: falha ao avaliar colaborador id=%s: %s", self.id, e
            )
            return (
                "failed",
                _(
                    "Não foi possível verificar sua mensalidade agora. "
                    "Tente de novo em alguns minutos."
                ),
            )
        if result["state"] != "single":
            if self.card_update_pending:
                # A reavaliação não permite mais a troca: descarta a pendente.
                self._card_update_reset()
            return ("blocked", self._card_update_blocked_message(result["state"]))

        self.with_context(afr_wellhub_skip_asaas_sync=True).write(
            {
                "card_update_pending": True,
                "card_update_old_subscription_id": self.asaas_subscription_id,
                "card_update_old_payment_id": result["payments"].asaas_payment_id,
                "card_update_started_at": fields.Datetime.now(),
                "card_update_checkout_id": False,
                "card_update_checkout_url": False,
                "card_update_checkout_expires_at": False,
            }
        )
        self._portal_commit_and_spawn_card_update()
        return ("pending", 0)

    # ------------------------------------------------------------------
    # Conclusão da troca de cartão
    # ------------------------------------------------------------------

    def _card_update_find_refund_target(self, new_subscription_id):
        """Id da 1ª cobrança paga (e não removida) da assinatura nova, ou ``""``."""
        api_asaas = self.env["afr.wellhub.asaas.api"]
        offset = 0
        while True:
            data = api_asaas.payments_list(
                subscription_id=new_subscription_id, offset=offset
            ) or {}
            items = data.get("data") or []
            for item in items:
                if item.get("deleted"):
                    continue
                if (item.get("status") or "").upper() in _ASAAS_PAYMENT_STATUSES_PAID:
                    return str(item.get("id") or "")
            if not data.get("hasMore") or not items:
                return ""
            offset += len(items)

    def _card_update_subscription_is_proven_ours(self, subscription_id, checkout_id=None):
        """Prova positiva de que ``subscription_id`` nasceu do checkout de troca deste colaborador.

        O Asaas grava na assinatura criada pelo Checkout o ``checkoutSession`` de origem (anexo
        f; não copia ``externalReference``). Exige ``checkoutSession`` igual a ``checkout_id``
        (o checkout que disparou a conclusão) ou ao ``card_update_checkout_id`` atual, assinatura
        não removida e, quando os dois lados são conhecidos, o mesmo customer. Falha de API,
        404 ou dúvida → False (ao contrário de ``_asaas_subscription_is_ours``, que em dúvida
        aceita): a troca cancela assinatura e estorna cobrança, e a conta Asaas é compartilhada
        com o TotalPass.
        """
        self.ensure_one()
        try:
            sub = self.env["afr.wellhub.asaas.api"]._request(
                "GET", f"/v3/subscriptions/{subscription_id}", allow_404=True
            )
        except Exception as exc:
            _logger.warning(
                "Wellhub troca de cartão: não foi possível consultar a assinatura %s "
                "(collaborator id=%s): %s",
                subscription_id,
                self.id,
                exc,
            )
            return False
        if not isinstance(sub, dict) or sub.get("deleted"):
            return False
        allowed = {
            (checkout_id or "").strip(),
            (self.card_update_checkout_id or "").strip(),
        } - {""}
        session = (sub.get("checkoutSession") or "").strip()
        if not session or session not in allowed:
            return False
        remote_customer = (sub.get("customer") or "").strip()
        local_customer = (self.asaas_customer_id or "").strip()
        if remote_customer and local_customer and remote_customer != local_customer:
            return False
        return True

    def _card_update_exclude_local_payment(self, asaas_payment_id):
        """Marca EXCLUDED o espelho local de uma cobrança da assinatura antiga removida no Asaas.

        A sincronização da assinatura nova não varre mais cobranças de assinaturas
        aposentadas, então a troca marca explicitamente a que ela mesma apagou. Nunca
        rebaixa cobrança paga.
        """
        pay = self.env["wellhub.asaas.payment"].search(
            [
                ("collaborator_id", "=", self.id),
                ("asaas_payment_id", "=", asaas_payment_id),
            ],
            limit=1,
        )
        if pay and (pay.status or "").upper() not in _ASAAS_PAYMENT_STATUSES_PAID:
            pay.write({"status": "EXCLUDED"})

    def _card_update_exclude_open_payments(self, subscription_id):
        """Marca EXCLUDED os espelhos OVERDUE/PENDING de uma assinatura removida no Asaas."""
        self.env["wellhub.asaas.payment"].search(
            [
                ("collaborator_id", "=", self.id),
                ("asaas_subscription_id", "=", subscription_id),
                ("status", "in", ("OVERDUE", "PENDING")),
            ]
        ).write({"status": "EXCLUDED"})

    def _card_update_complete(self, new_subscription_id, checkout_id=None):
        """Conclui a troca de cartão depois que o checkout de troca foi pago (spec §5).

        Idempotente: sem troca pendente não faz nada (o Asaas reenvia webhooks, e
        ``CHECKOUT_PAID`` e ``PAYMENT_CONFIRMED`` da nova assinatura chegam os dois). A nova
        assinatura vira a vigente no passo 1, que nunca é desfeito; falhas nos passos
        seguintes vão para o resumo enviado ao administrador, para conclusão manual.
        """
        self.ensure_one()
        if not self.card_update_pending:
            return
        # Dois webhooks podem chegar juntos: serializa pela linha e relê o estado.
        self.env.cr.execute(
            "SELECT id FROM wellhub_collaborator WHERE id = %s FOR UPDATE", [self.id]
        )
        self.invalidate_recordset()
        if not self.card_update_pending:
            return
        new = (new_subscription_id or "").strip()
        old = (self.card_update_old_subscription_id or "").strip()
        old_payment_id = (self.card_update_old_payment_id or "").strip()
        if not new or new == old or new in self._retired_subscription_ids():
            _logger.warning(
                "Wellhub troca de cartão: assinatura %r ignorada (antiga=%s, collaborator id=%s).",
                new_subscription_id,
                old or "—",
                self.id,
            )
            return

        if not self._card_update_subscription_is_proven_ours(new, checkout_id=checkout_id):
            note = _(
                "Troca de cartão não concluída automaticamente: não foi possível confirmar "
                "que a assinatura %s é do Wellhub — conferir no Asaas."
            ) % new
            _logger.warning(
                "Wellhub troca de cartão: assinatura %s sem prova de ser do Wellhub "
                "(collaborator id=%s); troca não concluída.",
                new,
                self.id,
            )
            summary = [
                str(note),
                str(_("Assinatura antiga (mantida): %s") % (old or "—")),
                str(_("Cobrança que motivou a troca: %s") % (old_payment_id or "—")),
            ]
            if checkout_id or self.card_update_checkout_id:
                summary.append(
                    str(
                        _("Checkout de troca: %s")
                        % (checkout_id or self.card_update_checkout_id)
                    )
                )
            # Por assinatura: CHECKOUT_PAID e PAYMENT_CONFIRMED (com ou sem checkout id)
            # chegam para a mesma assinatura nova.
            self._card_update_alert("unproven:%s" % new, summary)
            return

        api_asaas = self.env["afr.wellhub.asaas.api"]
        collab = self.with_context(afr_wellhub_skip_asaas_sync=True)
        manual = _("concluir manualmente no painel do Asaas: %s")
        summary = [
            _("Assinatura nova (vigente): %s") % new,
            _("Assinatura antiga: %s") % (old or "—"),
        ]

        # 1. Adota a nova assinatura (nunca desfeito).
        collab.write(
            {"asaas_subscription_id": new, "asaas_subscription_remote_status": False}
        )
        if old:
            collab._retire_subscription(old)
        try:
            api_asaas.subscription_apply_local_metadata(self, new)
        except Exception as exc:
            _logger.exception(
                "Wellhub troca de cartão: falha ao aplicar metadados em %s (collaborator id=%s).",
                new,
                self.id,
            )
            summary.append(
                _("Não foi possível atualizar descrição/juros/multa da assinatura nova (%s).")
                % exc
            )

        # 2. Cobrança antiga que motivou a troca: apaga se em aberto; estorna a nova se já paga.
        if not old_payment_id:
            summary.append(_("Nenhuma cobrança antiga registrada na troca."))
        else:
            try:
                remote = api_asaas._request(
                    "GET", f"/v3/payments/{old_payment_id}", allow_404=True
                )
                # Cobrança removida volta 200 com ``deleted`` e o status antigo: checar antes.
                if remote is None or remote.get("deleted"):
                    self._card_update_exclude_local_payment(old_payment_id)
                    summary.append(
                        _("Cobrança antiga %s já não existe no Asaas: nada a apagar nem estornar.")
                        % old_payment_id
                    )
                elif (remote.get("status") or "").upper() in _ASAAS_PAYMENT_STATUSES_PAID:
                    refund_id = self._card_update_find_refund_target(new)
                    if refund_id:
                        api_asaas.payment_refund(refund_id)
                        summary.append(
                            _(
                                "A cobrança antiga %(old)s já estava paga: estorno da "
                                "cobrança %(new)s da assinatura nova solicitado."
                            )
                            % {"old": old_payment_id, "new": refund_id}
                        )
                    else:
                        summary.append(
                            _(
                                "A cobrança antiga %s já estava paga, mas a cobrança paga da "
                                "assinatura nova não foi encontrada: estorno não localizado — "
                                "concluir manualmente no painel do Asaas."
                            )
                            % old_payment_id
                        )
                elif (remote.get("status") or "").upper() in ("OVERDUE", "PENDING"):
                    # PENDING apaga independente do vencimento: a troca começou nesta
                    # cobrança e ela ainda não foi cobrada.
                    api_asaas.payment_delete(old_payment_id)
                    self._card_update_exclude_local_payment(old_payment_id)
                    summary.append(
                        _("Cobrança em aberto %s da assinatura antiga removida.")
                        % old_payment_id
                    )
                else:
                    # Status intermediário (ex.: AWAITING_RISK_ANALYSIS, REFUNDED): não mexe.
                    summary.append(
                        manual
                        % (_("cobrança antiga %(id)s em status %(st)s")
                           % {"id": old_payment_id, "st": remote.get("status") or "—"})
                    )
            except Exception as exc:
                _logger.exception(
                    "Wellhub troca de cartão: falha ao tratar a cobrança %s (collaborator id=%s).",
                    old_payment_id,
                    self.id,
                )
                summary.append(
                    manual
                    % (_("tratar a cobrança antiga %(id)s (%(err)s)")
                       % {"id": old_payment_id, "err": exc})
                )

        if old:
            # 3. Outras cobranças em aberto da antiga: não são tocadas, só avisadas.
            try:
                extra = [
                    str(item.get("id"))
                    for item in api_asaas.subscription_open_payments(old)
                    if str(item.get("id") or "") != old_payment_id
                ]
                if extra:
                    summary.append(
                        _(
                            "Outras cobranças em aberto na assinatura antiga, não alteradas: %s"
                        )
                        % ", ".join(extra)
                    )
            except Exception as exc:
                _logger.exception(
                    "Wellhub troca de cartão: falha ao listar cobranças de %s (collaborator id=%s).",
                    old,
                    self.id,
                )
                summary.append(
                    manual
                    % (_("conferir cobranças em aberto da assinatura %(sub)s (%(err)s)")
                       % {"sub": old, "err": exc})
                )

            # 4. Cancela a assinatura antiga.
            try:
                api_asaas.subscription_delete(old)
                summary.append(_("Assinatura antiga %s cancelada.") % old)
            except Exception as exc:
                _logger.exception(
                    "Wellhub troca de cartão: falha ao cancelar %s (collaborator id=%s).",
                    old,
                    self.id,
                )
                summary.append(
                    manual
                    % (_("cancelar a assinatura %(sub)s (%(err)s)") % {"sub": old, "err": exc})
                )
            else:
                # O Asaas remove as cobranças pendentes junto com a assinatura: o espelho local
                # das em aberto (nunca as pagas) acompanha.
                self._card_update_exclude_open_payments(old)

        # 5. Sincroniza as cobranças (o colaborador deve sair de inadimplente).
        try:
            # Savepoint: a sincronização grava espelhos; erro de banco não pode abortar o resto.
            with self.env.cr.savepoint():
                self._sync_payments_from_asaas_impl()
        except Exception as exc:
            _logger.exception(
                "Wellhub troca de cartão: falha ao sincronizar cobranças (collaborator id=%s).",
                self.id,
            )
            summary.append(_("Não foi possível sincronizar as cobranças (%s).") % exc)

        # 6. Limpa o estado da troca e o token.
        collab.write(
            {
                "card_update_pending": False,
                "card_update_checkout_id": False,
                "card_update_checkout_url": False,
                "card_update_checkout_expires_at": False,
                "card_update_old_subscription_id": False,
                "card_update_old_payment_id": False,
                "card_update_started_at": False,
                "card_update_token": False,
                "card_update_token_expiry": False,
            }
        )

        # 7-8. Chatter e aviso ao administrador.
        summary = [str(line) for line in summary]
        self.message_post(
            body=Markup("<p>%s</p>") % _("Colaborador trocou o cartão.")
            + Markup("<br/>").join(summary)
        )
        self._send_admin_template(
            "afr_wellhub.mail_template_wellhub_card_update_admin",
            ctx={"summary_lines": summary},
        )

    @api.model
    def _portal_signup_token_expiry_string(self):
        """Retorna data/hora de expiração do token (48 h após agora, horário servidor)."""
        now = fields.Datetime.from_string(fields.Datetime.now())
        return fields.Datetime.to_string(now + timedelta(hours=48))

    @api.model
    def _portal_new_signup_token(self):
        """Gera token seguro para o link de ativação enviado por e-mail."""
        return secrets.token_urlsafe(32)
