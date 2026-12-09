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
    issue_lock_version = fields.Integer(default=0, copy=False, readonly=True)
    active = fields.Boolean(default=True)
    available = fields.Boolean(compute="_compute_available", search="_search_available")
    rental_line_ids = fields.One2many("tool.rental.order.line", "item_id")

    _inventory_number_unique = models.Constraint(
        "unique(inventory_number)", "Inventory number must be unique."
    )
    _daily_rate_nonnegative = models.Constraint(
        "check(daily_rate >= 0)", "Daily rate cannot be negative."
    )

    @api.depends("active", "rental_line_ids.order_id.state")
    def _compute_available(self):
        grouped_items = self.env["tool.rental.order.line"].sudo()._read_group(
            [
                ("item_id", "in", self.ids),
                ("order_id.state", "in", ("rented", "paid")),
                ("line_type", "=", "tool"),
            ],
            ["item_id"],
            ["__count"],
        )
        occupied_ids = {item.id for item, _count in grouped_items if item}
        for item in self:
            item.available = item.active and item.id not in occupied_ids

    def _search_available(self, operator, value):
        if operator not in ("=", "!="):
            return []
        want_available = bool(value) if operator == "=" else not bool(value)
        occupied = self.env["tool.rental.order.line"].sudo()._read_group(
            [("order_id.state", "in", ("rented", "paid")), ("line_type", "=", "tool")],
            ["item_id"],
            [],
        )
        occupied_ids = [item.id for item, in occupied if item]
        if want_available:
            return [("active", "=", True), ("id", "not in", occupied_ids)]
        return ["|", ("active", "=", False), ("id", "in", occupied_ids)]

    @api.constrains("active")
    def _check_not_archived_while_rented(self):
        archived = self.filtered(lambda rec: not rec.active)
        if not archived:
            return
        active_rentals = self.env["tool.rental.order.line"].sudo().search_count([
            ("item_id", "in", archived.ids),
            ("line_type", "=", "tool"),
            ("order_id.state", "in", ("rented", "paid")),
        ])
        if active_rentals:
            raise ValidationError(_("An actively rented tool cannot be archived."))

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

