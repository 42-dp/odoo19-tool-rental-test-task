from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    tool_rental_webhook_secret = fields.Char(
        string="Tool Rental Payment Webhook Secret",
        config_parameter="tool_rental.webhook_secret",
        groups="base.group_system",
    )
