import hashlib
import hmac
import json
import uuid
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields
from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestToolRentalPaymentWebhook(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.secret = "test-webhook-secret"

    def setUp(self):
        super().setUp()
        # The live HTTP request uses a separate cursor; persist only these disposable fixtures
        # through a regular cursor, since Odoo's test cursor intentionally forbids commit().
        with self.registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            env["ir.config_parameter"].sudo().set_param("tool_rental.webhook_secret", self.secret)
            partner = env["res.partner"].create({"name": "Webhook Customer"})
            item = env["tool.rental.item"].create({
                "name": "Webhook Saw",
                "inventory_number": "SAW-WEBHOOK-" + uuid.uuid4().hex,
                "daily_rate": 25,
                "currency_id": env.company.currency_id.id,
            })
            order = env["tool.rental.order"].create({
                "partner_id": partner.id,
                "date_issue": fields.Date.today(),
                "planned_return_date": fields.Date.today() + timedelta(days=2),
                "line_ids": [(0, 0, {
                    "line_type": "tool", "item_id": item.id, "description": item.name,
                    "days": 2, "price_per_day": 25,
                })],
            })
            order.action_rent()
            order_id = order.id
            self.transaction_id = "tx_test_%s" % order.id
            cursor.commit()
        self.order = self.env["tool.rental.order"].browse(order_id)

    def _payload(self):
        return json.dumps({
            "order_ref": self.order.name,
            "amount": 50.0,
            "currency": self.order.currency_id.name,
            "status": "success",
            "transaction_id": self.transaction_id,
        }, separators=(",", ":")).encode()

    def _signature(self):
        return hmac.new(self.secret.encode(), self._payload(), hashlib.sha256).hexdigest()

    def _send(self, signature):
        return self.url_open(
            "/tool_rental/webhook/payment",
            data=self._payload(),
            headers={"Content-Type": "application/json", "X-Signature": signature},
            method="POST",
        )

    def test_valid_signature_marks_contract_paid(self):
        response = self._send(self._signature())
        self.assertEqual(response.status_code, 200)
        duplicate = self._send(self._signature())
        self.assertEqual(duplicate.status_code, 200)
        self.order.invalidate_recordset(["state"])
        self.assertEqual(self.order.state, "paid")
        self.assertEqual(self.env["tool.rental.payment"].search_count([
            ("transaction_id", "=", self.transaction_id),
        ]), 1)

    def test_invalid_signature_is_rejected_without_payment(self):
        response = self._send("0" * 64)
        self.assertEqual(response.status_code, 401)
        self.order.invalidate_recordset(["state"])
        self.assertEqual(self.order.state, "rented")
