from odoo import api, fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    rental_order_ids = fields.One2many(
        "tool.rental.order",
        "partner_id",
        string="Rentals",
        groups="tool_rental.group_tool_rental_user",
    )
    rental_order_count = fields.Integer(
        compute="_compute_rental_order_count",
        groups="tool_rental.group_tool_rental_user",
    )

    @api.depends("rental_order_ids")
    def _compute_rental_order_count(self):
        grouped_counts = self.env["tool.rental.order"]._read_group(
            [("partner_id", "in", self.ids)], ["partner_id"], ["__count"]
        )
        count_by_partner = {
            partner.id: count for partner, count in grouped_counts if partner
        }
        for partner in self:
            partner.rental_order_count = count_by_partner.get(partner.id, 0)

    def action_view_rental_orders(self):
        self.ensure_one()
        action = self.env.ref("tool_rental.action_tool_rental_orders").read()[0]
        action["domain"] = [("partner_id", "=", self.id)]
        action["context"] = {"default_partner_id": self.id}
        return action
