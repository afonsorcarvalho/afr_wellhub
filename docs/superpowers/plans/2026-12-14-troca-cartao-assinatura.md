# Troca de cartão da assinatura (Wellhub) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Colaborador Wellhub com 1 mensalidade vencida recebe e-mail com dois caminhos (pagar a fatura / trocar o cartão) e troca o cartão criando uma assinatura nova pelo Checkout do Asaas, sem dado de cartão no Odoo.

**Architecture:** Tudo no addon `afr_wellhub` (repo próprio, `main`). Lógica no model `wellhub.collaborator` (métodos `_dunning_*`, `_card_update_*`, `_asaas_reconcile_*`), helpers HTTP no AbstractModel `afr.wellhub.asaas.api`, rota pública nova em `controllers/portal_wellhub.py`, e-mails como `mail.template`. Nenhum e-mail sai sem reler o Asaas (guarda). O envio automático fica atrás de um parâmetro, desligado por padrão.

**Tech Stack:** Odoo 18 (Python 3, QWeb, `mail.template`), API Asaas v3 via `requests`, testes `odoo.tests.TransactionCase` + `unittest.mock`.

**Spec:** `docs/superpowers/specs/2026-12-14-troca-cartao-assinatura-design.md` (commit `19cc245`). Ler antes de qualquer task.

**Fora deste plano:** porte para `afr_totalpass` (plano próprio depois da validação no sandbox) e deploy no erp2 (exige aprovação do user comando a comando).

## Global Constraints

- Cópia de UI e e-mail em pt-BR (vocabulário brasileiro); código, identificadores e commits em inglês.
- Nunca imprimir nem commitar chave Asaas. A chave do erp2 é de PRODUÇÃO: não usar.
- Todo `write` interno em `wellhub.collaborator` que não deva chamar o Asaas usa `with_context(afr_wellhub_skip_asaas_sync=True)` (o `write()` override dispara `_sync_asaas_subscription_state`).
- Prefixos: externalReference de checkout de inscrição `afr_wh_co_{id}` (inalterado), de checkout de troca `afr_wh_cc_{id}`, de assinatura `afr_wh_sub_{id}` (a nova assinatura reusa o mesmo).
- Token de troca: `secrets.token_urlsafe(32)`, validade **7 dias**.
- Parâmetro do envio automático: `afr_wellhub.dunning_auto_send`, padrão desligado (`"False"`).
- Destinatário dos avisos internos: parâmetro `afr_wellhub.admin_notification_email`; vazio → `email_to` do template (hoje `afonso@jgma.com.br`).
- Cobrança "em aberto" = status `OVERDUE`, ou `PENDING` com `dueDate <= hoje`, **da assinatura atual**.
- Status Asaas considerados pagos: `RECEIVED`, `CONFIRMED`, `RECEIVED_IN_CASH` (a Task 1 adiciona `RECEIVED_IN_CASH` a `_ASAAS_PAYMENT_STATUSES_PAID`; todo o código usa essa constante).
- E-mails de regularização e avisos internos com `force_send=False`: o `mail.mail` e a marca `dunning_email_sent_at` entram juntos no commit ou no rollback. Nunca enviar antes do commit, senão um rollback reenvia.
- Bump de versão do manifest: `18.0.1.16.0`.

## Comandos

Os comandos rodam em `/home/afonso/docker/odoo18_teste`. Testes rodam num banco próprio, `afr_wellhub_test`; não usar `odoo-teste`.

```bash
# 1ª vez (cria o banco e instala):
docker compose exec -T web odoo -c /etc/odoo/odoo.conf -d afr_wellhub_test -i afr_wellhub \
  --test-enable --test-tags /afr_wellhub --stop-after-init --no-http 2>&1 | tail -40
# demais vezes:
docker compose exec -T web odoo -c /etc/odoo/odoo.conf -d afr_wellhub_test -u afr_wellhub \
  --test-enable --test-tags /afr_wellhub --stop-after-init --no-http 2>&1 | tail -40
```
Passou = a saída mostra `0 failed, 0 error(s)` e nenhum `ERROR`/`FAIL`. Uma classe só: `--test-tags /afr_wellhub:TestClassName`.

Commits: `git -C /home/afonso/docker/odoo18_teste/addons/afr_wellhub ...`, sem push. Rodapé obrigatório: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Webhook de cobrança da assinatura antiga depois da troca:** a cobrança antiga não pode trazer a assinatura antiga de volta como vigente (`subscription_just_discovered` em `_webhook_process_payment` faria isso hoje). Teste na Task 1.
2. **Asaas reenvia `CHECKOUT_PAID` e também manda `PAYMENT_CONFIRMED` da nova:** a conclusão roda uma vez só, sem segundo DELETE nem segundo estorno. Teste na Task 7.
3. **Colaborador abandona o checkout de troca e o Asaas consegue cobrar o cartão antigo:** nada muda. Um novo clique no link mostra "já está em dia" e não cria checkout. Se o checkout de troca ainda estiver aberto, o link continua apontando para ele (para não chamar o Asaas no reload), e um pagamento nele cai no estorno automático da Task 7. Testes nas Tasks 6 e 7.
4. **Link clicado duas vezes ou depois de 7 dias:** o segundo clique reaproveita o checkout vigente; depois de 7 dias, mostra a página de erro. Teste na Task 6.
5. **Evento do TotalPass na mesma conta:** checkout `afr_tp_cc_*` ou cobrança de assinatura `afr_tp_*` não pode casar com colaborador Wellhub. Teste na Task 8.

---

### Task 0 (controlador, sem subagente): fatos do Asaas no sandbox

As Tasks 2, 3, 7 e 8 dependem destes fatos. O controlador roda os passos com um script no shell do `odoo-teste` contra o **sandbox**, sem pagamento do user.

- [ ] **Step 1:** configurar o sandbox em `odoo-teste` (o mesmo do Step 4 da Task 9; pode ser feito aqui uma vez só):
  - gravar `afr_wellhub.asaas_api_key` com pipe de `addons/afr_totalpass/asaas_api_key.key`, sem imprimir;
  - `afr_wellhub.asaas_environment=sandbox`.
- [ ] **Step 2:** via API, criar um customer de teste e uma assinatura `CREDIT_CARD` com `nextDueDate` passado. Se a API exigir, usar o cartão `5162 3062 1937 8829` (12/30, 123); se não for possível gerar `OVERDUE` com cartão, usar `BOLETO` com vencimento passado, porque os endpoints de pagamento e assinatura são os mesmos. Anotar:
  - (a) o status da cobrança gerada;
  - (b) a resposta de `DELETE /v3/payments/{id}` numa cobrança `OVERDUE`/`PENDING`;
  - (c) depois de `DELETE /v3/subscriptions/{id}`, o que `GET /v3/payments?subscription=` devolve (cobranças removidas? `deleted: true`?);
  - (d) a resposta de `GET /v3/subscriptions/{id}` para a assinatura deletada (`deleted: true` ou 404);
  - (e) a resposta de `GET /v3/payments/{id}` para uma cobrança removida.
- [ ] **Step 3:** registrar (a)–(e) no anexo "Resultados no sandbox" do spec e commitar (`docs: sandbox facts for card swap`).
- [ ] **Step 4:** se algum fato contradisser este plano, corrigir o plano antes da Task 1. O caso típico: deletar a assinatura já remove as cobranças em aberto, e aí o passo 2 da Task 7 vira só a verificação do estorno.

### Task 1: Base de testes, inadimplência só da assinatura atual, assinaturas aposentadas

**Files:**
- Create: `tests/__init__.py`, `tests/common.py`, `tests/test_delinquency.py`
- Modify: `models/wellhub_collaborator.py` (`_inherit`, campos, `_compute_wellhub_subscription_status`, `_webhook_process_payment`), `views/wellhub_collaborator_views.xml` (chatter)

**Interfaces:**
- Produces (`tests/common.py`):
  - `class FakeAsaas`: roteador para patch de `afr.wellhub.asaas.api._request`. `routes: dict[tuple[str, str], object]` com chave `(METHOD, path)`; o valor é um dict ou um callable `(params, json_body) -> dict`; `calls: list[tuple[method, path, params, json_body]]`; rota ausente → registra em `fake.unrouted` e levanta `UserError` (nunca `AssertionError`). `WellhubCase.patch_asaas` registra no cleanup um `assertEqual(fake.unrouted, [])`: o código tem vários `except Exception` que engoliriam a falha. Para simular 404: o valor `FakeAsaas.NOT_FOUND` faz `_request` levantar `UserError("Erro Asaas (404): ...")` ou, com `allow_404=True`, devolver `None`. Assinatura do fake: `__call__(self, method, path, params=None, json_body=None, allow_404=False)`.
  - `class WellhubCase(TransactionCase)`: `setUpClass` cria `cls.collab` (skip-sync; CPF `52998224725`, e-mail `colab@example.com`, `wellhub_subscription_enrolled=True`, `portal_inscription=True`, `billing_type="CREDIT_CARD"`, `subscription_value=78.9`, `asaas_customer_id="cus_1"`, `asaas_subscription_id="sub_old"`). Helpers: `self.make_payment(pid, status, due, sub="sub_old") -> wellhub.asaas.payment`; `self.patch_asaas(fake) ` (patch.object na classe do model `afr.wellhub.asaas.api`, método `_request`, desfeito no cleanup).
- Produces (model): campos `asaas_subscription_remote_status` (Char, último status visto no Asaas: `ACTIVE`/`INACTIVE`/`EXPIRED`/`DELETED`/`NOT_FOUND`) e `asaas_retired_subscription_ids` (Char, ids separados por espaço); métodos `_retired_subscription_ids() -> set[str]` e `_retire_subscription(sub_id: str) -> None`. `_ASAAS_PAYMENT_STATUSES_PAID` passa a incluir `RECEIVED_IN_CASH`.
- `_inherit = ["mail.thread"]` em `wellhub.collaborator` (decisão do plano: o spec pede "registrar no chatter"); chatter no form (`<chatter/>` no Odoo 18).

- [ ] **Step 1: Escrever testes que falham** em `tests/test_delinquency.py` (`class TestDelinquency(WellhubCase)`):
  - `test_overdue_of_other_subscription_ignored`: `make_payment("pay_a","OVERDUE", hoje-10, sub="sub_older")` + `make_payment("pay_b","CONFIRMED", hoje-40)` → `collab.is_delinquent is False`, `collab.wellhub_subscription_active is True`.
  - `test_overdue_of_current_subscription_counts`: `make_payment("pay_a","OVERDUE", hoje-3)` → `is_delinquent is True`.
  - `test_standalone_payment_counts`: payment com `sub=""` e `OVERDUE` → `is_delinquent is True`.
  - `test_remote_not_active_clears_delinquency`: OVERDUE da atual + `asaas_subscription_remote_status="DELETED"` → `is_delinquent is False` e `wellhub_subscription_active is False`.
  - `test_webhook_does_not_readopt_retired_subscription`: `collab.asaas_subscription_id="sub_new"`, `_retire_subscription("sub_old")`; chamar `_webhook_process_payment({"id":"pay_x","subscription":"sub_old","customer":"cus_1","status":"OVERDUE","value":78.9,"dueDate":"2026-12-01"})` com FakeAsaas vazio → `collab.asaas_subscription_id == "sub_new"`, payment `pay_x` espelhado, `fake.calls == []`.
- [ ] **Step 2: Rodar** `--test-tags /afr_wellhub:TestDelinquency` → FAIL (campos/métodos inexistentes).
- [ ] **Step 3: Implementar**:
  - No compute, só contam para inadimplência as cobranças com `asaas_subscription_id` vazio ou igual ao atual. Se `asaas_subscription_remote_status` estiver preenchido e for diferente de `ACTIVE`, então `delinquent=False` e `active=False`. Adicionar o campo ao `@api.depends`.
  - Em `_webhook_process_payment`: no ramo de fallback por customer, uma assinatura que está em `_retired_subscription_ids()` do colaborador encontrado é nossa por definição. Nesse caso, pular a chamada `_asaas_subscription_is_ours` (sem GET no Asaas). Depois, se `subscription_id` está entre as aposentadas, fazer só o upsert e o recompute, sem alterar `asaas_subscription_id` e sem chamar `subscription_apply_local_metadata`.
- [ ] **Step 4: Rodar** a mesma classe → PASS. Rodar a suíte toda (`/afr_wellhub`) → PASS.
- [ ] **Step 5: Commit** `feat(asaas): scope delinquency to current subscription and retire old ones`

### Task 2: Helpers da API Asaas

**Files:**
- Modify: `models/asaas_api.py`, `models/res_config_settings.py`, `views/res_config_settings_views.xml`
- Test: `tests/test_asaas_api.py`

**Interfaces:**
- Consumes: `FakeAsaas`, `WellhubCase` (Task 1).
- Produces (`afr.wellhub.asaas.api`):
  - `_request(method, path, params=None, json_body=None, allow_404=False)`: com `allow_404=True`, HTTP 404 devolve `None` em vez de levantar erro.
  - `payment_delete(payment_id) -> dict` → `DELETE /v3/payments/{id}`.
  - `payment_refund(payment_id) -> dict` → `POST /v3/payments/{id}/refund`, sem corpo (estorno total).
  - `subscription_fetch_status(subscription_id) -> str`. Devolve `"NOT_FOUND"` em 404 e `"DELETED"` se `deleted` for true; nos outros casos, `status` em maiúsculas.
  - `subscription_open_payments(subscription_id) -> list[dict]`: `GET /v3/payments?subscription=` paginado. Filtra pela regra de "em aberto" de Global Constraints, por `dueDate` crescente, e ignora os itens com `deleted: true`.
  - `subscription_find_by_external_reference(external_ref, exclude_ids=())` e `subscription_find_latest_for_customer(customer_id, exclude_ids=())`: pulam os ids de `exclude_ids`.
  - `_checkout_card_update_external_reference(collaborator) -> str` → `afr_wh_cc_{id}`.
  - `checkout_create(collaborator, customer_id=None, value=None, external_reference=None)`. Se `value` vier, é usado no item em vez de `subscription_value_for_asaas`. Se `external_reference` vier, substitui `afr_wh_co_{id}`.
  - `_checkout_callback_urls()` passa a usar `afr_wellhub.public_base_url` quando preenchido; senão, `web.base.url`. Porte direto do `afr_totalpass/models/asaas_api.py`: o Asaas recusa callback `localhost`, e sem isso não há E2E local.
- Settings: campo `wellhub_public_base_url` (`config_parameter="afr_wellhub.public_base_url"`), com label que comece por "Wellhub:" para evitar o aviso de label duplicada com o TotalPass.

- [ ] **Step 1: Testes que falham** (`class TestAsaasApi(WellhubCase)`), com o fake registrando as chamadas:
  - `test_payment_delete_and_refund_paths`: `calls` contém `("DELETE","/v3/payments/pay_1",…)` e `("POST","/v3/payments/pay_2/refund",…)`.
  - `test_fetch_status_variants`: `{"status":"active"}`→`"ACTIVE"`, `{"deleted":True,"status":"ACTIVE"}`→`"DELETED"`, `NOT_FOUND`→`"NOT_FOUND"`.
  - `test_open_payments_rule`: dados com OVERDUE, PENDING ontem, PENDING hoje, PENDING amanhã, CONFIRMED e OVERDUE `deleted` → devolve exatamente os 3 primeiros, ordenados por `dueDate`.
  - `test_find_by_ext_ref_excludes`: a lista traz `sub_old`, `sub_new`; com `exclude_ids={"sub_old"}` → `"sub_new"`.
  - `test_checkout_create_overrides`: `value=82.5, external_reference="afr_wh_cc_7"` → no `json_body` do POST `/v3/checkouts`, `items[0]["value"] == 82.5` e `externalReference == "afr_wh_cc_7"`.
  - `test_callback_urls_use_public_base_url`: ICP `afr_wellhub.public_base_url="https://erp2.jgma.com.br"` → `successUrl` começa com ele.
- [ ] **Step 2: Rodar** `/afr_wellhub:TestAsaasApi` → FAIL.
- [ ] **Step 3: Implementar** as assinaturas acima.
- [ ] **Step 4: Rodar** a suíte → PASS.
- [ ] **Step 5: Commit** `feat(asaas): add payment delete/refund, subscription status and checkout overrides`

### Task 3: Relatório de reconciliação Odoo × Asaas

**Files:**
- Create: `wizards/__init__.py`, `wizards/asaas_reconcile_wizard.py`, `views/asaas_reconcile_wizard_views.xml`
- Modify: `__init__.py`, `__manifest__.py` (data), `security/ir.model.access.csv`, `views/menus.xml`, `models/wellhub_collaborator.py`
- Test: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: `subscription_fetch_status`, `_request(..., allow_404=True)` (Task 2).
- Produces:
  - `wellhub.collaborator._asaas_reconcile_collect() -> list[dict]`, sobre o recordset, ou sobre todos com `asaas_subscription_id` se vazio. Faz **só GET**. Cada dict tem:
    - `collaborator_id`, `name`, `local_subscription_id`, `remote_status` (de `subscription_fetch_status`);
    - `payment_diffs: list[dict(payment_id, local_status, remote_status)]`, para cada cobrança local `OVERDUE`/`PENDING`. O `remote_status` vem de `GET /v3/payments/{id}` com `allow_404=True`; `deleted` vira `"DELETED"` e 404 vira `"ABSENT"`. Só entram as que divergem;
    - `divergent: bool` = `remote_status != "ACTIVE"` ou há `payment_diffs`.
  - `wellhub.collaborator._asaas_reconcile_apply(rows: list[dict]) -> None`, só para as linhas `divergent`:
    - grava `asaas_subscription_remote_status`;
    - roda `_sync_payments_from_asaas_impl()` dentro de try (falha → `_logger.warning` + `message_post`).
    - Não chama POST/PUT/DELETE no Asaas.
  - TransientModel `wellhub.asaas.reconcile.wizard`:
    - campos `report_html` (Html, readonly), `rows_json` (Text) e `divergent_count` (Integer);
    - `default_get` roda o collect e monta uma tabela HTML (colaborador, assinatura, status remoto, cobranças divergentes);
    - botão `action_apply()`: chama `_asaas_reconcile_apply` e devolve notificação com a quantidade aplicada.
  - Menu "Conferir com Asaas" no menu de configuração do Wellhub, grupo manager. Pelo shell: `env['wellhub.collaborator'].search([])._asaas_reconcile_collect()`.

- [ ] **Step 1: Testes que falham** (`class TestReconcile(WellhubCase)`):
  - `test_collect_flags_deleted_subscription`: GET sub `{"deleted":True}` → linha `remote_status="DELETED"`, `divergent=True`; `fake.calls` só GET.
  - `test_collect_flags_absent_payment`: sub ACTIVE e OVERDUE local `pay_a`, com GET `pay_a` → `NOT_FOUND` → `payment_diffs == [{"payment_id":"pay_a","local_status":"OVERDUE","remote_status":"ABSENT"}]`.
  - `test_collect_clean_row_not_divergent`: sub ACTIVE, cobrança remota igual → `divergent=False`.
  - `test_apply_marks_remote_status_and_clears_delinquency`: OVERDUE local + linha DELETED → depois do apply, `asaas_subscription_remote_status=="DELETED"`, `is_delinquent is False`, nenhuma chamada não-GET no fake (a rota de `GET /v3/payments` devolve lista vazia).
- [ ] **Step 2: Rodar** `/afr_wellhub:TestReconcile` → FAIL.
- [ ] **Step 3: Implementar.** No apply, a sincronização de colaborador com assinatura `DELETED`/`NOT_FOUND` pode falhar no Asaas; tratar com try.
- [ ] **Step 4: Rodar** a suíte → PASS. Upgrade em `afr_wellhub_test` sem erro de view.
- [ ] **Step 5: Commit** `feat(asaas): read-only Odoo x Asaas reconciliation report with explicit apply`

### Task 4: Avaliação e e-mail de regularização

**Files:**
- Modify: `models/wellhub_collaborator.py`, `models/wellhub_asaas_payment.py`, `data/mail_template_data.xml`, `views/wellhub_collaborator_views.xml`, `models/res_config_settings.py`, `views/res_config_settings_views.xml`
- Test: `tests/test_dunning.py`

**Interfaces:**
- Consumes: `subscription_fetch_status`, `subscription_open_payments` (Task 2); `upsert_from_asaas_payment_dict` (existente).
- Produces:
  - `wellhub.asaas.payment.dunning_email_sent_at` (Datetime).
  - Colaborador: `card_update_token` (Char, index, copy=False), `card_update_token_expiry` (Datetime).
  - `_dunning_evaluate() -> dict(state: str, payments: recordset)`. É a guarda: relê o Asaas, grava `asaas_subscription_remote_status` e faz upsert das cobranças em aberto no espelho. `state`:
    - `"inactive"`: remoto != ACTIVE;
    - `"none"`: 0 em aberto;
    - `"single"`: 1 em aberto;
    - `"multiple"`: 2+ em aberto.
    - `payments` = os registros locais correspondentes.
  - `_dunning_open_payment_records() -> recordset`: só local, sem Asaas. Cobranças da assinatura atual em aberto, por `due_date`. Usado no template.
  - `_card_update_url() -> str`: `{get_base_url()}/afr_wellhub/cartao?token={card_update_token}`.
  - `_dunning_send(force=False) -> str`. Devolve o `state`, ou `"already_sent"`:
    - avalia;
    - `inactive`/`none` → não envia;
    - sem `force`, se todas as `payments` já têm `dunning_email_sent_at` → `"already_sent"`;
    - `single` → token novo (7 dias) e template `mail_template_wellhub_dunning`;
    - `multiple` → o mesmo template, sem token, e mais `mail_template_wellhub_dunning_admin`;
    - marca `dunning_email_sent_at=now` nas `payments`.
  - Todos os envios desta feature usam `send_mail(..., force_send=False)`.
  - `_send_admin_template(xmlid: str, ctx: dict | None = None) -> None`: envia com `email_values={"email_to": <param>}` quando `afr_wellhub.admin_notification_email` estiver preenchido. Falha → `_logger.exception`, sem levantar erro. `_send_checkout_paid_admin_notification` passa a usá-lo.
  - Botão `action_send_dunning_email()` (manager, visível quando `is_delinquent`): `_dunning_send(force=True)`.
    - `inactive` → `UserError("A assinatura não está ativa no Asaas. Rode «Conferir com Asaas».")`;
    - `none` → `UserError("Não há mensalidade em aberto no Asaas.")`;
    - sucesso → notificação.
  - Settings: `wellhub_admin_notification_email` (`afr_wellhub.admin_notification_email`).
- Cópia do template `mail_template_wellhub_dunning` (assunto e blocos fixos do spec §3). Iterar `object._dunning_open_payment_records()`:
  - Assunto: `Sua mensalidade Wellhub está em aberto`.
  - Bloco 1, título `Seu cartão está ok?`: texto `Se foi só um problema pontual, pague a fatura em aberto. Sua assinatura continua a mesma.`; um botão `Pagar a fatura` por cobrança (`invoice_url`, vencimento, valor).
  - Bloco 2, só quando houver 1 cobrança em aberto, título `Seu cartão expirou, foi bloqueado ou foi trocado?`: texto `Cadastre o cartão novo. A fatura em aberto é paga nele e as próximas mensalidades passam a ser cobradas nele.`; botão `Trocar meu cartão` → `object._card_update_url()`; rodapé `Link válido por 7 dias.`
  - Com 2+ cobranças, no lugar do bloco 2: `Você tem mais de uma mensalidade em aberto. Para trocar o cartão, fale com a empresa:` + `object.company_id.email` / `object.company_id.phone`.
- `mail_template_wellhub_dunning_admin`: assunto `Wellhub: {{ object.name }} tem mais de uma mensalidade em aberto`; lista as cobranças e traz o link do colaborador no Odoo, como no template de pagamento.
- Os templates ficam no bloco `noupdate="1"` existente. Registros novos são criados no upgrade mesmo assim.

- [ ] **Step 1: Testes que falham** (`class TestDunning(WellhubCase, MailCase)`, de `odoo.addons.mail.tests.common`; envio dentro de `with self.mock_mail_gateway():`, checagem em `self._new_mails`):
  - `test_single_sends_both_paths`: remoto ACTIVE e 1 OVERDUE (`invoiceUrl` `https://asaas/i/1`) → retorna `"single"`. 1 e-mail para `colab@example.com`, com `https://asaas/i/1` e `/afr_wellhub/cartao?token=` no corpo. `card_update_token` preenchido, expiração ≈ agora+7d (±1 min), `dunning_email_sent_at` preenchido.
  - `test_auto_second_call_does_not_resend`: duas chamadas de `_dunning_send()` → a 2ª retorna `"already_sent"`, total de 1 e-mail.
  - `test_force_resend_regenerates_token`: depois do 1º envio, `_dunning_send(force=True)` → 2º e-mail, token diferente.
  - `test_multiple_hides_card_swap_and_alerts_admin`: 2 OVERDUE → `"multiple"`. O e-mail ao colaborador não contém `/afr_wellhub/cartao` e contém as 2 `invoiceUrl`. 1 e-mail ao admin; com o ICP `afr_wellhub.admin_notification_email="adm@example.com"`, vai para esse endereço.
  - `test_inactive_sends_nothing`: remoto DELETED → `"inactive"`, 0 e-mails, `is_delinquent is False`.
  - `test_button_none_raises`: remoto ACTIVE e 0 em aberto → `action_send_dunning_email` levanta `UserError`.
- [ ] **Step 2: Rodar** `/afr_wellhub:TestDunning` → FAIL.
- [ ] **Step 3: Implementar.**
- [ ] **Step 4: Rodar** a suíte → PASS.
- [ ] **Step 5: Commit** `feat(asaas): dunning email with pay-invoice and swap-card paths`

### Task 5: Disparos automáticos (webhook e cron) atrás do parâmetro

**Files:**
- Modify: `controllers/asaas_webhook.py`, `models/wellhub_collaborator.py`, `models/res_config_settings.py`, `views/res_config_settings_views.xml`
- Test: `tests/test_dunning_triggers.py`

**Interfaces:**
- Consumes: `_dunning_send` (Task 4).
- Produces:
  - `_webhook_process_payment(payment, event=None)`: o controller passa o `event`.
  - `_dunning_auto_enabled() -> bool` (model-level): ICP `afr_wellhub.dunning_auto_send` em `("1","true","True")`.
  - No webhook: depois do upsert, se `event in {"PAYMENT_CREDIT_CARD_CAPTURE_REFUSED","PAYMENT_OVERDUE"}`, a cobrança é da assinatura atual e `_dunning_auto_enabled()` → `self.env.ref("afr_wellhub.ir_cron_sync_asaas_payments")._trigger()`. Não envia dentro do request do webhook: o envio sai do cron, sem chamada ao Asaas nem e-mail no request. O webhook sempre responde 200.
  - `cron_update_asaas_payment_statuses`: depois de sincronizar cada colaborador, se estiver habilitado e `rec.is_delinquent` → `rec._dunning_send()` em try. Em seguida, `self.env.cr.commit()` por colaborador, isolado num método `_cron_commit()` para os testes darem patch. Assim uma falha adiante não desfaz os envios já marcados.
  - Settings: `wellhub_dunning_auto_send` (Boolean, `afr_wellhub.dunning_auto_send`), label `Wellhub: enviar e-mail de regularização automaticamente`.
- [ ] **Step 1: Testes que falham** (mockar `_dunning_send` com `patch.object` na classe do model para contar chamadas):
  - `test_webhook_overdue_triggers_when_enabled`: ICP true, evento `PAYMENT_OVERDUE` da `sub_old` → `_trigger` do cron chamado 1 vez (patch em `type(self.env['ir.cron'])._trigger`), `_dunning_send` não chamado no request.
  - `test_webhook_disabled_no_trigger`: ICP ausente → `_trigger` não chamado.
  - `test_webhook_other_event_no_trigger`: `PAYMENT_CONFIRMED` → não chamado.
  - `test_webhook_retired_subscription_no_trigger`: evento OVERDUE de assinatura aposentada → não chamado.
  - `test_cron_triggers_for_delinquent_only`: 2 colaboradores, só um inadimplente (`_sync_payments_from_asaas_impl` mockado sem efeito) → 1 chamada.
- [ ] **Step 2: Rodar** → FAIL.
- [ ] **Step 3: Implementar.**
- [ ] **Step 4: Rodar** a suíte → PASS.
- [ ] **Step 5: Commit** `feat(asaas): trigger dunning email from webhook and cron behind a flag`

### Task 6: Página de troca e criação do checkout de troca

**Files:**
- Modify: `models/wellhub_collaborator.py`, `controllers/portal_wellhub.py`, `views/portal_wellhub_templates.xml`
- Test: `tests/test_card_update_start.py`

**Interfaces:**
- Consumes: `_dunning_evaluate` (Task 4); `checkout_create(..., value=, external_reference=)`, `_checkout_card_update_external_reference`, `subscription_get` (Task 2).
- Produces:
  - Campos no colaborador: `card_update_pending` (Boolean), `card_update_checkout_id` (Char, index), `card_update_checkout_url` (Char), `card_update_checkout_expires_at` (Datetime), `card_update_old_subscription_id` (Char), `card_update_old_payment_id` (Char), `card_update_started_at` (Datetime).
  - `action_portal_card_update() -> tuple[str, object]`:
    - A ordem importa: o spinner recarrega a rota a cada 2 s, e no erp2 cada chamada ao Asaas pode levar de 45 a 60 s. Os passos 1–3 são **só locais**, sem chamada ao Asaas.
    1. Token expirado → `UserError("Este link expirou. Peça um novo à empresa.")`.
    2. `card_update_pending` e checkout pronto (url http(s), `expires_at > now`) → `("ready", url)`.
    3. `card_update_pending`, sem url e `started_at` com menos de `_CHECKOUT_ASYNC_TIMEOUT_SECONDS` (90) → `("pending", elapsed)`. Passou de 90 s sem url → `("failed", "A criação do link de pagamento demorou mais que o esperado. Atualize a página em alguns instantes.")`, relançando a thread.
    4. Sem troca em andamento (clique novo), avalia (`_dunning_evaluate`, a única chamada ao Asaas). Se não for `single`, devolve `("blocked", msg)`:
      - `none` → `"Sua mensalidade já está em dia. Não precisa fazer nada."`;
      - `multiple` → `"Há mais de uma mensalidade em aberto. Para trocar o cartão, fale com a empresa: {email} {telefone}."`;
      - `inactive` → `"Sua assinatura não está ativa. Fale com a empresa: {email} {telefone}."`.
    5. Se for `single`:
      - grava `card_update_pending=True`, `old_subscription_id=asaas_subscription_id`, `old_payment_id=<asaas_payment_id da cobrança única>`, `started_at=now`, e zera checkout id/url;
      - chama `_portal_commit_and_spawn_card_update()`;
      - devolve `("pending", 0)`.
  - `_portal_commit_and_spawn_card_update() -> None`: `self.env.cr.commit()` + `_spawn_async_checkout(card_update=True)`. Isolado para os testes darem patch, porque `TransactionCase` não permite commit.
  - `_spawn_async_checkout(card_update=False)`: com `card_update=True`, a thread chama `_ensure_card_update_checkout()`.
  - `_ensure_card_update_checkout() -> str`:
    - `value = float(subscription_get(asaas_subscription_id)["value"])`, o valor da assinatura atual, que **não** se recalcula pelas configurações;
    - grava `next_due_date=hoje` com skip-sync;
    - `checkout_create(self, customer_id=asaas_customer_id, value=value, external_reference=_checkout_card_update_external_reference(self))`;
    - grava `card_update_checkout_id/url/expires_at` e devolve a url.
    - Não toca `asaas_checkout_*` nem `signup_*`.
  - Rota `GET /afr_wellhub/cartao` (`auth="public"`, `website=True`, `token=`): busca por `card_update_token`. Token ausente ou desconhecido → `portal_wellhub_ativar_result` com `ok=False` e `"Link inválido. Peça um novo à empresa."`. Para `ready`/`failed`/`pending`, o mesmo tratamento de `wellhub_inscricao_ativar` (303 `local=False`, headers no-store). `blocked` → `ativar_result`, com `ok=True` para `none` e `ok=False` nos demais.
  - Template `portal_wellhub_preparando_checkout`: troca a URL de reload fixa por uma variável `reload_url`, com `wellhub_inscricao_ativar` passando `/afr_wellhub/inscricao/ativar?token=...` (o comportamento atual não muda). Neutralizar o texto "Estamos confirmando seu cadastro…" para "Estamos preparando seu pagamento com o processador de pagamento." (vale para os dois fluxos).
- [ ] **Step 1: Testes que falham** (`class TestCardUpdateStart(WellhubCase)`, patch de `_portal_commit_and_spawn_card_update`):
  - `test_single_starts_pending_and_spawns`: 1 OVERDUE `pay_a` → `("pending", 0)`, spawn chamado 1 vez, `card_update_old_subscription_id=="sub_old"`, `card_update_old_payment_id=="pay_a"`.
  - `test_expired_token_raises`: expiração no passado → `UserError`.
  - `test_already_paid_blocked` (Review Focus 3): remoto sem cobranças em aberto → `("blocked", msg)` com "em dia", spawn não chamado.
  - `test_multiple_blocked`: 2 em aberto → `blocked`, msg com "mais de uma".
  - `test_second_click_reuses_ready_checkout` (Review Focus 4): estado pendente com url e expiração futura → `("ready", url)`, sem novo spawn, `fake.calls == []`.
  - `test_pending_reload_makes_no_asaas_call`: pendente sem url e `started_at` há 10 s → `("pending", ~10)`, `fake.calls == []`.
  - `test_ensure_checkout_uses_remote_value_and_cc_ref`: `GET /v3/subscriptions/sub_old` → `{"value": 82.5, "status":"ACTIVE"}`, e `POST /v3/checkouts` → `{"id":"chk_cc","link":"https://sandbox.asaas.com/c/x"}`. No `json_body`: `items[0]["value"]==82.5`, `externalReference==f"afr_wh_cc_{id}"`, `subscription.nextDueDate==hoje`. Grava `card_update_checkout_id=="chk_cc"` e `asaas_checkout_id` fica inalterado.
  - `HttpCase` `test_route_invalid_token`: `GET /afr_wellhub/cartao?token=nope` → 200 com "Link inválido".
- [ ] **Step 2: Rodar** → FAIL.
- [ ] **Step 3: Implementar.**
- [ ] **Step 4: Rodar** a suíte → PASS (inclui o `HttpCase`).
- [ ] **Step 5: Commit** `feat(portal): card update page creating a swap checkout`

### Task 7: Conclusão da troca (idempotente)

**Files:**
- Modify: `models/wellhub_collaborator.py`, `data/mail_template_data.xml`
- Test: `tests/test_card_update_complete.py`

**Interfaces:**
- Consumes: `payment_delete`, `payment_refund`, `subscription_delete`, `payments_list`, `payment_get` (Task 2); `_retire_subscription` (Task 1); `_send_admin_template` (Task 4).
- Produces: `_card_update_complete(new_subscription_id: str) -> None`, idempotente.
  - Se `not card_update_pending` → retorna sem chamar o Asaas. Cobre o reenvio do webhook e `CHECKOUT_PAID` + `PAYMENT_CONFIRMED`.
  - Para `new == old`, ou `new` em aposentadas: log de warning e retorno.
  - A ordem segue o spec §5:
    1. grava `asaas_subscription_id=new`, `_retire_subscription(old)`, zera `asaas_subscription_remote_status`, e aplica `subscription_apply_local_metadata(new)` em try;
    2. `payment_get(old_payment_id)` (sandbox, anexo do spec: cobrança removida volta 200 com `deleted: true` e o status antigo — checar `deleted` **antes** do status; `deleted` → nada a apagar nem estornar):
       - status em aberto → `payment_delete`;
       - status pago → estorna a 1ª cobrança paga da nova (`payments_list(subscription_id=new)`, a primeira com status pago) via `payment_refund` e anota "estorno";
    3. demais cobranças em aberto da antiga (`subscription_open_payments(old)` menos `old_payment_id`) **não são tocadas** e entram no aviso ao admin;
    4. `subscription_delete(old)`;
    5. `_sync_payments_from_asaas_impl()` em try;
    6. zera `card_update_*` e o token;
    7. `message_post` com o resumo;
    8. `_send_admin_template("afr_wellhub.mail_template_wellhub_card_update_admin", ctx={"summary_lines": [...]})`.
  - Falha (UserError) nos passos 2–4 → anota no resumo ("concluir manualmente no painel do Asaas: …") e segue. O passo 1 nunca é desfeito.
- `mail_template_wellhub_card_update_admin`: assunto `Wellhub: {{ object.name }} trocou o cartão`. Corpo com as linhas de `ctx.get('summary_lines')` e link para o colaborador.
- [ ] **Step 1: Testes que falham** (`class TestCardUpdateComplete(WellhubCase, MailCase)`; estado inicial pendente com `old_subscription_id="sub_old"`, `old_payment_id="pay_a"`):
  - `test_happy_path_order`: `pay_a` OVERDUE. Calls de mutação na ordem: `PUT /v3/subscriptions/sub_new`, `DELETE /v3/payments/pay_a`, `DELETE /v3/subscriptions/sub_old`. Depois: `asaas_subscription_id=="sub_new"`, `"sub_old" in _retired_subscription_ids()`, `card_update_pending is False`, `card_update_token is False`, 1 e-mail ao admin.
  - `test_idempotent_second_call` (Review Focus 2): chamar 2× → a 2ª não adiciona nada a `fake.calls`, e há 1 e-mail ao admin no total.
  - `test_old_paid_meanwhile_refunds_new`: `pay_a` CONFIRMED e a nova com `pay_n1` CONFIRMED → `POST /v3/payments/pay_n1/refund` chamado, `DELETE /v3/payments/pay_a` **não** chamado, assinatura antiga deletada, resumo menciona "estorno".
  - `test_second_overdue_left_untouched`: aberto na antiga `pay_a` + `pay_b` → `DELETE /v3/payments/pay_b` não chamado, resumo ao admin cita `pay_b`.
  - `test_delete_failure_does_not_undo`: DELETE da assinatura antiga → 400 (o fake levanta `UserError`) → `asaas_subscription_id=="sub_new"`, estado de troca zerado, resumo com "concluir manualmente".
- [ ] **Step 2: Rodar** → FAIL.
- [ ] **Step 3: Implementar.**
- [ ] **Step 4: Rodar** a suíte → PASS.
- [ ] **Step 5: Commit** `feat(asaas): complete card swap idempotently with refund on double charge`

### Task 8: Ligação nos webhooks (checkout e cobrança)

**Files:**
- Modify: `models/wellhub_collaborator.py` (`_webhook_process_checkout`, `_webhook_process_payment`)
- Test: `tests/test_card_update_webhooks.py`

**Interfaces:**
- Consumes: `_card_update_complete` (Task 7); `subscription_find_by_external_reference(..., exclude_ids=)`, `subscription_find_latest_for_customer(..., exclude_ids=)` (Task 2).
- Produces:
  - `_webhook_process_checkout`:
    - aceita `afr_wh_co_` e `afr_wh_cc_` no parse do id;
    - o fallback de busca usa `asaas_checkout_id = id` **ou** `card_update_checkout_id = id`.
    - Se `checkout_id == collab.card_update_checkout_id` (checkout de troca):
      - `CHECKOUT_PAID` → descobre a assinatura nova (`checkout["subscription"]["id"]`, senão por ext ref e depois latest-for-customer, ambos com `exclude_ids = aposentadas ∪ {old}`) e chama `_card_update_complete(sub)`;
      - `CHECKOUT_EXPIRED`/`CHECKOUT_CANCELED` → zera `card_update_checkout_id/url/expires_at` e `card_update_started_at`, para que o próximo clique crie um checkout novo; `card_update_pending` continua;
      - nunca toca `asaas_checkout_status`, `signup_*` nem chama `_send_checkout_paid_admin_notification`.
  - `_webhook_process_payment`:
    - se `checkoutSession` casa com `card_update_checkout_id`, faz upsert da cobrança;
    - se o status é pago e há `subscription` → `_card_update_complete(subscription)`;
    - **sem** adotar a assinatura nova enquanto não está paga (cartão recusado mantém a antiga).
    - A busca por `asaas_checkout_id` continua como está.
- [ ] **Step 1: Testes que falham**:
  - `test_checkout_paid_swap_calls_complete`: `_card_update_complete` mockado. Payload `{"id":"chk_cc","externalReference":f"afr_wh_cc_{id}","subscription":{"id":"sub_new"},"customer":"cus_1"}` + `CHECKOUT_PAID` → chamado com `"sub_new"`. `asaas_checkout_status` inalterado e nenhum e-mail de "pagou a assinatura".
  - `test_checkout_paid_swap_lookup_excludes_old`: sem `subscription` no payload; GET por ext ref devolve `[sub_old, sub_new]` → completa com `"sub_new"`.
  - `test_checkout_expired_swap_resets_url`: `CHECKOUT_EXPIRED` → url/id/started zerados, `card_update_pending` continua True.
  - `test_payment_new_sub_pending_not_adopted`: `PAYMENT_CREATED` PENDING com `checkoutSession="chk_cc"`, `subscription="sub_new"` → `asaas_subscription_id=="sub_old"`, complete não chamado.
  - `test_payment_new_sub_confirmed_completes`: CONFIRMED → complete chamado com `"sub_new"`.
  - `test_totalpass_swap_checkout_ignored` (Review Focus 5): ext ref `afr_tp_cc_{id}` e id desconhecido → nenhum colaborador alterado, complete não chamado.
  - Regressão: `test_signup_checkout_paid_unchanged`: checkout `afr_wh_co_` de inscrição ainda grava `asaas_subscription_id` e manda o aviso de pagamento.
- [ ] **Step 2: Rodar** → FAIL.
- [ ] **Step 3: Implementar.**
- [ ] **Step 4: Rodar** a suíte toda → PASS.
- [ ] **Step 5: Commit** `feat(asaas): route swap checkout and payments to card update completion`

### Task 9: Fechamento, upgrade local e validação no sandbox

**Files:**
- Modify: `__manifest__.py` (versão `18.0.1.16.0`), `TODO.md`, `docs/superpowers/specs/2026-12-14-troca-cartao-assinatura-design.md` (anexo "Resultados no sandbox")

Esta task tem passos que precisam do user. O controlador desta execução faz esses passos com ele; o subagente faz só os passos 1–3.

- [ ] **Step 1:** bump da versão; suíte completa em `afr_wellhub_test` → `0 failed, 0 error(s)`.
- [ ] **Step 2:** upgrade em `odoo-teste` (`-u afr_wellhub --stop-after-init --no-http`) + `docker compose restart web`. `curl` em `http://localhost:8099/afr_wellhub/inscricao` e em `http://localhost:8099/afr_wellhub/cartao?token=x` → 200.
- [ ] **Step 3: Commit** `chore: bump afr_wellhub to 18.0.1.16.0`.
- [ ] **Step 4 (controlador): completar o sandbox em `odoo-teste`.** A chave e o ambiente já vêm da Task 0. Faltam:
  - `afr_wellhub.public_base_url=https://erp2.jgma.com.br`;
  - `afr_wellhub.admin_notification_email` = e-mail do user.
- [ ] **Step 5:** reservado; os fatos da API já saíram na Task 0.
- [ ] **Step 6 (user paga):**
  1. Inscrição de teste pelo portal; o user paga o checkout.
  2. Simular o `CHECKOUT_PAID` no shell, como já foi feito no TotalPass.
  3. Forçar 1 cobrança vencida (assinatura de teste com vencimento passado vinculada ao colaborador).
  4. Rodar o relatório de conferência, depois `action_send_dunning_email`, e conferir o e-mail.
  5. Abrir o link de troca; o user paga o checkout de troca.
  6. Simular o `CHECKOUT_PAID` de troca.
  7. Conferir no Asaas: assinatura nova ACTIVE com `externalReference afr_wh_sub_{id}`, cobrança antiga removida, assinatura antiga deletada.
  8. Conferir no Odoo: colaborador fora de inadimplente e aviso ao admin recebido.
  9. Anotar no anexo se o Checkout devolveu `externalReference afr_wh_cc_…` no payload.
- [ ] **Step 7: Commit** do anexo do spec + `TODO.md` (`docs: sandbox results for card swap`).

---

## Depois deste plano

- Porte para `afr_totalpass`, num plano próprio: mesmas tasks com prefixos `afr_tp_`/`totalpass`, sem regredir bairro/`province`, `externalReference` no PUT e ViaCEP.
- Deploy no erp2, sempre com aprovação do user comando a comando:
  1. backup;
  2. `git pull`, `-u` e restart, com `dunning_auto_send` desligado;
  3. relatório de conferência mostrado ao user;
  4. aplicar as correções;
  5. ligar o envio automático.
