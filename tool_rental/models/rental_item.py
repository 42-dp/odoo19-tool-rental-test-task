from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ToolRentalItem(models.Model):
    _name = "tool.rental.item"
    _description = "Rental Tool"
    _order = "name, id"

    name = fields.Char(required=True, index=True)
    inventory_number = fields.Char(required=True, index=True, copy=False)
    daily_rate = fields.Monetary(required=True, currency_field="currency_id")
    currency_id = fields.Many2one(
        "res.currency", required=True, default=lambda self: self.env.company.currency_id
    )
    active = fields.Boolean(default=True)
    available = fields.Boolean(compute="_compute_available", search="_search_available")
    rental_line_ids = fields.One2many("tool.rental.order.line", "item_id")

    _inventory_number_unique = models.Constraint(
        "unique(inventory_number)", "Inventory number must be unique."
    )
    _daily_rate_nonnegative = models.Constraint(
        "check(daily_rate >= 0)", "Daily rate cannot be negative."
    )

    @api.depends("rental_line_ids.order_id.state")
    def _compute_available(self):
        rental_lines = self.env["tool.rental.order.line"].sudo()
        for item in self:
            item.available = not rental_lines.search_count(
                [("item_id", "=", item.id), ("order_id.state", "in", ("rented", "paid"))]
            )

    def _search_available(self, operator, value):
        if operator not in ("=", "!="):
            return []
        want_available = bool(value) if operator == "=" else not bool(value)
        occupied = self.env["tool.rental.order.line"].sudo().search(
            [("order_id.state", "in", ("rented", "paid"))]
        ).mapped("item_id").ids
        domain = [("id", "not in" if want_available else "in", occupied)]
        return domain

    @api.constrains("currency_id")
    def _check_currency_not_changed_incompatible_with_history(self):
        for item in self:
            # Rental lines are restricted by record rules, so inspect the history globally.
            mismatched_lines = self.env["tool.rental.order.line"].sudo().search([
                ("item_id", "=", item.id),
                ("order_id.currency_id", "!=", item.currency_id.id),
            ])
            if mismatched_lines:
                raise ValidationError(_(
                    "Tool currency cannot be changed because existing rental contracts use another currency."
                ))

