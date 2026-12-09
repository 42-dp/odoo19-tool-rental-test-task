from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError


class ToolRentalReturnWizard(models.TransientModel):
    _name = "tool.rental.return.wizard"
    _description = "Return Rental with Late Fee"

    order_id = fields.Many2one("tool.rental.order", required=True, readonly=True)
    actual_return_date = fields.Date(required=True, default=fields.Date.context_today)
    overdue_days = fields.Integer(compute="_compute_overdue_days")
    currency_id = fields.Many2one(related="order_id.currency_id", readonly=True)
    penalty_amount = fields.Monetary(compute="_compute_overdue_days", currency_field="currency_id")

    @api.depends("actual_return_date", "order_id.planned_return_date", "order_id.line_ids.price_per_day")
    def _compute_overdue_days(self):
        for wizard in self:
            overdue_days = (
                max(0, (wizard.actual_return_date - wizard.order_id.planned_return_date).days)
                if wizard.actual_return_date and wizard.order_id.planned_return_date
                else 0
            )
            wizard.overdue_days = overdue_days
            if overdue_days > 0:
                tool_lines = wizard.order_id.line_ids.filtered(
                    lambda line: line.line_type == "tool" and line.item_id
                )
                wizard.penalty_amount = sum(
                    wizard.order_id.currency_id.round(line.price_per_day * 1.5) * overdue_days
                    for line in tool_lines
                )
            else:
                wizard.penalty_amount = 0.0

    def action_apply(self):
        self.ensure_one()
        order = self.order_id
        # The order_id is readonly only in the view; RPC callers can submit any ID.
        # Check the current user's module role and record rule before locks or sudo().
        order._check_rental_access("write")
        # Serialize duplicate/concurrent submissions so the late fee and return
        # transition can only be applied once per contract.
        order._lock_workflow_rows()
        if order.state != "paid":
            raise UserError(_("Only paid contracts can be returned."))
        if self.actual_return_date < order.date_issue:
            raise UserError(_("Actual return date cannot be before issue date."))
        if self.actual_return_date > fields.Date.context_today(self):
            raise UserError(_("Actual return date cannot be in the future."))
        overdue_days = max(0, (self.actual_return_date - order.planned_return_date).days)
        if overdue_days:
            tool_lines = order.line_ids.filtered(lambda line: line.line_type == "tool" and line.item_id)
            penalty_commands = [
                Command.create({
                    "line_type": "penalty",
                    "description": _("Late return fee: %(tool)s", tool=line.item_id.name),
                    "days": overdue_days,
                    "price_per_day": order.currency_id.round(line.price_per_day * 1.5),
                })
                for line in tool_lines
            ]
            if penalty_commands:
                # Elevate only after validating the paid order and computing all per-tool penalties.
                order.sudo().with_context(tool_rental_return_wizard=True).write({
                    "line_ids": penalty_commands,
                })
        # Elevate only after validating that the user can return this paid contract and computing its late fee.
        order.sudo().with_context(tool_rental_return_wizard=True).write({
            "actual_return_date": self.actual_return_date,
            "state": "returned",
        })
        return {"type": "ir.actions.act_window_close"}
