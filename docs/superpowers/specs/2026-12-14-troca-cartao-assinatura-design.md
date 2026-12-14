# Troca de cartão da assinatura (Wellhub e TotalPass) — design

Data: 2026-12-14 · Módulos: `afr_wellhub` (primeiro) e `afr_totalpass` (porte do mesmo código)

## Intenção

O cartão de um colaborador expirou e a mensalidade da assinatura Asaas ficou vencida. Hoje não há
como o colaborador trocar o cartão: a assinatura continua tentando cobrar o cartão morto e ele fica
inadimplente. Queremos que o próprio colaborador resolva, sem que dados de cartão passem pelo
nosso servidor.

## Decisões do user

1. **Abordagem:** nova assinatura pelo Checkout hospedado do Asaas (o mesmo da inscrição).
   Rejeitadas: (B) formulário de cartão próprio + endpoint de troca de cartão do Asaas — dados de
   cartão passariam pelo Odoo (segurança/PCI); (C) só o link da fatura vencida — pagar a fatura
   não troca o cartão da assinatura, o mês seguinte falha de novo.
2. **Como o colaborador recebe o link:** (1) e-mail automático quando o Asaas avisa recusa/atraso
   **e** (2) botão no backend "Enviar e-mail de regularização".
3. **O e-mail explica dois caminhos:**
   - cartão está ok (falha pontual) → link da **fatura vencida** (`invoiceUrl` do Asaas); a
     assinatura continua a mesma;
   - cartão com problema (expirado, bloqueado, trocado) → link de **troca de cartão** (nova
     assinatura via Checkout).
4. **Mais de uma mensalidade vencida:** a troca de cartão **não é oferecida**; o caso vai para o
   administrador resolver manualmente.
5. **Estoque atual (24 colaboradores vencidos no erp2 em 2026-12-14: 17 com 1, 7 com 2+):** o
   e-mail vai para **todos** no primeiro ciclo após o deploy — mas só depois da reconciliação (§0).
6. **Cobrança dupla** (fatura antiga paga enquanto o checkout de troca estava aberto): **estorno
   automático** da 1ª cobrança da assinatura nova; a troca de cartão é mantida.
7. **Juros/multa e dia de vencimento:** aceito que a troca cobre só o valor do plano (sem juros/multa
   da fatura vencida) e que o vencimento passe a ser o dia da troca.
8. **Sincronização Odoo × Asaas:** o user suspeita de assinaturas canceladas no Asaas e ainda ativas
   no Odoo. Nenhum e-mail sai com base só no espelho local (§0).

## Objetivos / não-objetivos / anti-objetivos

- Objetivo: colaborador com 1 mensalidade vencida regulariza sozinho, pagando-a e passando as
  próximas para o cartão novo.
- Não-objetivo: renegociar dívida de vários meses; trocar cartão de quem está em dia (pode vir
  depois; ver "Deixado ao builder").
- Anti-objetivos (falha mesmo funcionando): cobrar o mesmo mês duas vezes; cancelar a assinatura
  antiga antes de a nova estar paga; colaborador continuar marcado inadimplente depois de pagar;
  dado de cartão tocar o Odoo; e-mail repetido a cada webhook do Asaas.

## Restrições e fatos do código atual

- `afr_wellhub` e `afr_totalpass` são cópias quase idênticas (`*.collaborator`,
  `afr.*.asaas.api`, `*.asaas.payment`, controllers `portal_*` e `asaas_webhook`). Implementar no
  Wellhub e portar, trocando prefixos (`wellhub`/`totalpass`, `afr_wh_`/`afr_tp_`, rotas
  `/afr_wellhub/`/`/afr_totalpass/`). O TotalPass tem correções que o Wellhub ainda não tem
  (bairro em `province`, `externalReference` da assinatura no PUT pós-pagamento, ViaCEP no servidor,
  `public_base_url`); não são pré-requisito desta feature, mas o builder não deve regredi-las no porte.
- Os dois módulos usam a **mesma conta Asaas**; cada webhook recebe eventos dos dois. A guarda atual
  distingue por `checkoutSession` e por `_asaas_subscription_is_ours` (externalReference
  `afr_wh_*`/`afr_tp_*` ou descrição).
- `_webhook_process_checkout` em `CHECKOUT_PAID` só grava `asaas_subscription_id` se o colaborador
  **não** tiver uma → na troca manteria a antiga. Precisa saber que o checkout é de troca.
- `_webhook_process_payment` já sobrescreve `asaas_subscription_id` quando chega pagamento de
  assinatura nova localizado por `checkoutSession` = `asaas_checkout_id`.
- `_compute_*_subscription_status` marca inadimplente se **qualquer** cobrança do colaborador está
  `OVERDUE` (ou `PENDING` vencida), sem filtrar pela assinatura atual.
- O webhook já aceita `PAYMENT_CREDIT_CARD_CAPTURE_REFUSED` e `PAYMENT_OVERDUE` (cartão), mas o
  evento não chega a `_webhook_process_payment` (só o dict `payment`).
- Checkout: link expira (`_checkout_minutes_to_expire`); fluxo de ativação já usa thread assíncrona
  + página "preparando pagamento" (`_spawn_async_checkout`, `/inscricao/ativar`).
- Asaas Checkout não aceita callbacks `localhost` (ver `afr_totalpass.public_base_url`).
- O webhook não alcança ambientes locais: testes locais simulam o handler no shell.

## Design

### 0. Reconciliação com o Asaas (pré-requisito de qualquer e-mail)

- **Relatório de reconciliação** (ação no backend + executável no shell, só leitura no Asaas): para
  cada colaborador com `asaas_subscription_id`, compara com o Asaas: status da assinatura
  (`ACTIVE`/`INACTIVE`/`EXPIRED`/removida/404) e status de cada cobrança em aberto
  (`OVERDUE`/`PENDING` no Odoo × status atual no Asaas, incluindo removidas). Lista as
  divergências; não altera nada por padrão.
- **Aplicar correções** (passo separado, explícito): atualizar espelhos de cobrança; colaborador cuja
  assinatura não está ativa no Asaas fica marcado (ex.: assinatura encerrada) e **sai** do fluxo de
  regularização e do cálculo de inadimplente. Não recria nem cancela nada no Asaas.
- **Guarda no envio:** imediatamente antes de cada e-mail (automático, cron ou botão), relê no Asaas
  a assinatura e a(s) cobrança(s) vencida(s); só envia se a assinatura estiver `ACTIVE` e a cobrança
  ainda `OVERDUE` (ou recusada). Isso protege o envio em massa do estoque.
- **Deploy:** rodar o relatório no erp2 e mostrar ao user **antes** de ativar o envio do estoque
  (feature flag / parâmetro "envio automático ativo", desligado no deploy, ligado após o OK).

### 1. Estado novo

No colaborador:
- `card_update_token` (Char, único, indexado) + `card_update_token_expiry` (Datetime, 7 dias).
- `card_update_old_subscription_id` (Char): assinatura a cancelar quando a troca for paga.
- `card_update_pending` (Boolean) ou equivalente para marcar que o checkout vigente é de troca.

Na cobrança espelhada (`*.asaas.payment`):
- `dunning_email_sent_at` (Datetime): e-mail de regularização já enviado para esta cobrança.

### 2. Disparo do e-mail de regularização

- **Automático:** no webhook de pagamento, quando o evento for `PAYMENT_CREDIT_CARD_CAPTURE_REFUSED`
  ou `PAYMENT_OVERDUE` de uma cobrança da assinatura atual do colaborador, e
  `dunning_email_sent_at` vazio → envia e marca. O evento precisa ser repassado ao handler.
  O cron horário de sincronização também deve disparar para cobranças que ficaram `OVERDUE` sem
  webhook (mesma regra de "uma vez por cobrança").
- **Manual:** botão no formulário do colaborador "Enviar e-mail de regularização" (gestor), visível
  quando inadimplente; reenvia sempre (gera token novo).

### 3. Conteúdo do e-mail (pt-BR, linguagem leiga)

- Assunto do tipo "Sua mensalidade Wellhub está em aberto".
- Bloco 1 — "Seu cartão está ok?": botão **Pagar a fatura** → `invoiceUrl` da cobrança vencida.
  Explica que a assinatura continua igual.
- Bloco 2 — "Seu cartão expirou, foi bloqueado ou trocado?": botão **Trocar meu cartão** →
  `/{modulo}/cartao?token=…`. Explica que o pagamento da fatura em aberto acontece no cartão novo
  e que as próximas mensalidades passam a cair nele.
- **Com mais de uma cobrança vencida:** o bloco 2 não aparece; no lugar, orientação para falar com
  a empresa (contato da empresa). Bloco 1 lista as faturas vencidas com o link de cada uma.
  O administrador recebe aviso (mesmo destinatário configurável do aviso de pagamento).

### 4. Página de troca `/{modulo}/cartao?token=…`

- Token inválido/expirado → página de erro no visual do portal com orientação de contato.
- Revalida a regra no clique: exatamente 1 cobrança vencida da assinatura atual e assinatura ativa;
  se não (já pagou a fatura, ou passou a ter 2+), mostra a situação em vez de criar checkout.
- Cria checkout de troca (assíncrono, reaproveitando a página "preparando pagamento" e o redirect
  303), marcando o checkout como de troca e guardando `card_update_old_subscription_id`.
  `externalReference` do checkout distingue troca de inscrição sem quebrar o parse atual do id
  (hoje `afr_tp_co_{id}` / `afr_wh_co_{id}` com `int(split("_")[-1])`).
- Valor da nova assinatura: o mesmo da assinatura atual do colaborador (não o padrão atual das
  configurações). Primeira cobrança imediata = paga o mês vencido.

### 5. Conclusão da troca (`CHECKOUT_PAID` de um checkout de troca)

Ordem obrigatória, idempotente (o Asaas reenvia webhooks):
1. Localiza a assinatura nova e grava como `asaas_subscription_id`; aplica metadados (descrição,
   `externalReference`, juros/multa) como no fluxo de inscrição.
2. Remove a cobrança vencida da assinatura antiga no Asaas (`DELETE /v3/payments/{id}`) — o mês
   foi pago na nova.
3. Cancela a assinatura antiga (`DELETE /v3/subscriptions/{old}`).
4. Sincroniza cobranças; o colaborador deve sair de inadimplente.
5. Limpa token/estado de troca; avisa o administrador ("trocou o cartão").
Falha nos passos 2–3 não desfaz o 1: registra no chatter e avisa o administrador para concluir
manualmente (a assinatura nova já está paga e é a vigente).

**Se no passo 2 a cobrança antiga já estiver paga** (o colaborador pagou pela fatura ou o Asaas
conseguiu cobrar enquanto o checkout estava aberto): estorna automaticamente a 1ª cobrança da
assinatura nova (`POST /v3/payments/{id}/refund`), mantém a nova como vigente, cancela a antiga e
avisa o administrador. **Se surgiu uma 2ª vencida na antiga** nesse intervalo: conclui a troca,
deixa a cobrança extra intocada e avisa o administrador.
Abandono do checkout: nada muda; a assinatura antiga segue como estava.

### 6. Inadimplência

Garantir que cobrança de assinatura cancelada/removida não mantenha o colaborador inadimplente
(o compute hoje olha todas as cobranças). Preferência: considerar só cobranças da assinatura
atual + avulsas ainda em aberto; o builder decide a regra exata desde que satisfaça os
anti-objetivos.

## Verificações no sandbox (antes de fechar o código)

- `DELETE /v3/payments/{id}` em cobrança `OVERDUE` de assinatura funciona; e o que acontece com as
  cobranças ao deletar a assinatura.
- Se o Checkout de assinatura recorrente aceita `externalReference` com sufixo de troca e o devolve
  no `CHECKOUT_PAID`.
- Estorno de cobrança de cartão confirmada (`POST /v3/payments/{id}/refund`) — já funcionou no
  sandbox em 2026-12-14 (3 cobranças de diagnóstico estornadas).
- Status devolvido pelo Asaas para assinatura deletada/inativa e para cobrança removida (para o §0).
- Como simular cobrança de cartão vencida/recusada no sandbox (pode exigir criar assinatura com
  `nextDueDate` passado ou usar o simulador do Asaas). Cartão `5184 0197 4037 3151` passou a ser
  recusado no sandbox em 2026-12-14; `5162 3062 1937 8829` aprova.

## Deixado ao builder

Casos com 2+ vencidas: sem ferramenta nova — o administrador acerta as faturas extras no painel do
Asaas; quando sobrar uma, a troca passa a ser oferecida e o botão envia o e-mail (decisão minha,
não contestada). Nomes exatos de campos/rotas, layout das páginas (seguir o visual atual de cada portal), estrutura
dos templates de e-mail (podem ser `noupdate`; atenção ao upgrade), testes automatizados, e se a
troca para quem está em dia (sem cobrança vencida) entra agora como extensão barata.

## Entrega

Wellhub primeiro (problema real em produção no erp2), validação completa no sandbox local, depois
porte para o TotalPass. No erp2: deploy com envio automático desligado → relatório de reconciliação
→ user revisa → aplicar correções → ligar envio (estoque recebe e-mail no próximo ciclo). Deploy no erp2 segue o procedimento de cada módulo (backup, `git pull`,
`-u`, restart do `odoo18-web-1`).

## Anexo — Resultados no sandbox (2026-12-14)

- (a) `POST /v3/subscriptions` com `nextDueDate` no passado → 400 `invalid_nextDueDate` ("Não é permitido data de
  vencimento inferior a hoje"). Não dá para fabricar cobrança `OVERDUE` na hora; criar com vencimento hoje gera
  `PENDING`. O sandbox tem cobranças `OVERDUE` antigas (assinatura de teste `sub_p4wdig9uwt50vme5`).
- (b) `DELETE /v3/payments/{id}` numa cobrança `OVERDUE` → 200 `{"deleted": true, "id": ...}`. Reversível com
  `POST /v3/payments/{id}/restore` (usado para desfazer a sonda).
- (c) `DELETE /v3/subscriptions/{id}` remove junto as cobranças `PENDING` da assinatura (passam a `deleted: true`)
  e `GET /v3/payments?subscription=` deixa de listá-las. Não testado com cobrança `OVERDUE` (não deu para
  fabricar uma); por isso o passo 2 do §5 continua apagando a vencida explicitamente.
- (d) `GET /v3/subscriptions/{id}` de assinatura deletada → 200, `status: "INACTIVE"`, `deleted: true`.
  Id inexistente → 404 com corpo vazio.
- (e) `GET /v3/payments/{id}` de cobrança removida → 200, `deleted: true`, **mas `status` continua o anterior**
  (ex.: `OVERDUE`). Todo código que lê cobrança remota deve checar `deleted` antes de `status`.
  Id inexistente → 404.
- Extra: `GET /v3/payments` sem `subscription`/`customer` lista a conta inteira — nunca chamar `payments_list`
  com os dois filtros vazios.
- (f) Assinatura criada pelo Checkout traz `checkoutSession` = id do checkout que a criou, e **todas** as cobranças dela
  trazem o mesmo `checkoutSession`. O Asaas **não** copia `externalReference` do bloco `subscription` do checkout
  (assinatura Wellhub de maio: `externalReference: null`); a descrição só existe por causa do PUT pós-pagamento.
  Prova de dono da assinatura nova na troca = `checkoutSession` da assinatura igual ao checkout de troca.

### Ponta a ponta no sandbox (2026-12-14, `odoo-teste`)

- Conferência: apontou o colaborador cuja assinatura local (`sub_mitzyoctwmr89qsx`) já estava deletada no Asaas
  (remoto `DELETED`, cobrança `PENDING` local → `DELETED` remoto). Aplicar gravou o status e zerou a inadimplência.
- Troca: assinatura de teste com 1 cobrança `OVERDUE` → e-mail com os dois caminhos → user pagou o checkout de troca.
  Resultado: assinatura nova `ACTIVE` com `checkoutSession` = checkout de troca (prova de dono ok); PUT pós-pagamento
  gravou `externalReference: afr_wh_sub_{id}` e a descrição; vencida antiga apagada; assinatura antiga deletada;
  sem estorno (correto: só uma cobrança paga); colaborador adimplente; aviso ao admin enfileirado; chatter registrado.
- `CHECKOUT_PAID` simulado no endpoint HTTP real com payload mínimo `{"checkout": {"id": ...}}` (o webhook não alcança
  localhost). `GET /v3/checkouts/{id}` não devolve o checkout, então não deu para ver se o Asaas ecoa
  `externalReference` `afr_wh_cc_`; a localização caiu no `card_update_checkout_id`, como previsto.
- Achado: a varredura de ausentes marcava `EXCLUDED` as cobranças **pagas** de assinaturas aposentadas (bug latente do
  main, rotineiro com a troca). Corrigido: varredura restrita à assinatura atual, pagas nunca varridas, e a troca
  exclui explicitamente as abertas da assinatura antiga após apagá-la.
