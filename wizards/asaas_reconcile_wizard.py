# -*- coding: utf-8 -*-
import json

from markupsafe import Markup, escape

from odoo import _, api, fields, models


class WellhubAsaasReconcileWizard(models.TransientModel):
    _name = "wellhub.asaas.reconcile.wizard"
    _description = "Conferência Odoo x Asaas"

    report_html = fields.Html(string="Relatório", readonly=True, sanitize=False)
    rows_json = fields.Text(string="Linhas (JSON)")
    divergent_count = fields.Integer(string="Divergências", readonly=True)

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        # Somente leitura: o collect só faz GET.
        rows = self.env["wellhub.collaborator"].search([])._asaas_reconcile_collect()
        res["rows_json"] = json.dumps(rows)
        res["divergent_count"] = sum(1 for r in rows if r["divergent"])
        res["report_html"] = self._render_report(rows)
        return res

    @api.model
    def _render_report(self, rows):
        divergent = [r for r in rows if r["divergent"]]
        if not divergent:
            return Markup("<p>%s</p>") % _("Nenhuma divergência encontrada.")
        lines = []
        for r in divergent:
            diffs = (
                Markup("<br/>").join(
                    escape(
                        "%s: local %s, Asaas %s"
                        % (d["payment_id"], d["local_status"], d["remote_status"])
                    )
                    for d in r["payment_diffs"]
                )
                or Markup("-")
            )
            lines.append(
                Markup("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>")
                % (r["name"], r["local_subscription_id"], r["remote_status"], diffs)
            )
        return Markup(
            '<table class="table table-sm"><thead><tr><th>%s</th><th>%s</th><th>%s</th>'
            "<th>%s</th></tr></thead><tbody>%s</tbody></table>"
        ) % (
            _("Colaborador"),
            _("Assinatura"),
            _("Status no Asaas"),
            _("Cobranças divergentes"),
            Markup("").join(lines),
        )

    def action_apply(self):
        self.ensure_one()
        rows = json.loads(self.rows_json or "[]")
        applied = sum(1 for r in rows if r.get("divergent"))
        self.env["wellhub.collaborator"]._asaas_reconcile_apply(rows)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Conferência com Asaas"),
                "message": _("%s linha(s) divergente(s) aplicada(s).") % applied,
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
