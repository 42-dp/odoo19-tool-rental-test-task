from odoo import fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    rental_order_ids = fields.One2many("tool.rental.order", "partner_id", string="Rentals")
    rental_order_count = fields.Integer(compute="_compute_rental_order_count")

    def _compute_rental_order_count(self):
        counts = self.env["tool.rental.order"].read_group(
            [("partner_id", "in", self.ids)], ["partner_id"], ["partner_id"]
        )
        count_by_partner = {row["partner_id"][0]: row["partner_id_count"] for row in counts if row.get("partner_id")}
        for partner in self:
            partner.rental_order_count = count_by_partner.get(partner.id, 0)

    def action_view_rental_orders(self):
        self.ensure_one()
        action = self.env.ref("tool_rental.action_tool_rental_orders").read()[0]
        action["domain"] = [("partner_id", "=", self.id)]
        action["context"] = {"default_partner_id": self.id}
        return action
