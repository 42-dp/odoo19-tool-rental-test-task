from datetime import timedelta

from odoo import api, fields, models


class ToolRentalPayment(models.Model):
    _name = "tool.rental.payment"
    _description = "Processed Rental Payment"
    _order = "id desc"

    transaction_id = fields.Char(required=True, index=True)
    order_id = fields.Many2one("tool.rental.order", required=True, ondelete="restrict", index=True)
    amount = fields.Monetary(required=True, currency_field="currency_id")
    currency_id = fields.Many2one("res.currency", required=True)
    received_at = fields.Datetime(required=True, default=fields.Datetime.now)

    _transaction_id_unique = models.Constraint(
        "unique(transaction_id)", "Transaction ID must be unique."
    )


class ToolRentalWebhookLog(models.Model):
    _name = "tool.rental.webhook.log"
    _description = "Payment Webhook Request Log"
    _order = "received_at desc, id desc"

    received_at = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    transaction_id = fields.Char(index=True)
    transaction_id_raw = fields.Text(string="Raw Transaction ID")
    order_ref = fields.Char()
    result = fields.Char(required=True, index=True)
    http_status = fields.Integer(required=True)

    @api.model
    def _cron_cleanup_old_logs(self):
        cutoff = fields.Datetime.now() - timedelta(days=180)
        expired_logs = self.sudo().search([("received_at", "<", cutoff)])
        count = len(expired_logs)
        expired_logs.unlink()
        return count
