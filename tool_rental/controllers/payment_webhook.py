import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation

from odoo import _, http
from odoo.http import request


class ToolRentalPaymentWebhook(http.Controller):
    @http.route(
        "/tool_rental/webhook/payment",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def payment(self, **kwargs):
        raw_body = request.httprequest.get_data(cache=True)
        try:
            payload = json.loads(raw_body)
            if not isinstance(payload, dict):
                payload = {}
        except (ValueError, UnicodeDecodeError):
            payload = {}
        transaction_id = str(payload.get("transaction_id") or "")[:255]
        order_ref = str(payload.get("order_ref") or "")[:255]

        def respond(status, result, detail=None):
            # The endpoint is public by design; sudo is limited to recording the audit log and processing
            # a payment only after its raw-body HMAC has been verified.
            request.env["tool.rental.webhook.log"].sudo().create({
                "transaction_id": transaction_id or False,
                "order_ref": order_ref or False,
                "result": result,
                "http_status": status,
            })
            body = {"result": result}
            if detail:
                body["detail"] = detail
            return request.make_response(
                json.dumps(body),
                headers=[("Content-Type", "application/json")],
                status=status,
            )

        signature = request.httprequest.headers.get("X-Signature", "")
        secret = request.env["ir.config_parameter"].sudo().get_param("tool_rental.webhook_secret", "")
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest() if secret else ""
        if not signature or not expected or not hmac.compare_digest(signature.lower(), expected):
            return respond(401, "invalid_signature")

        required = ("order_ref", "amount", "currency", "status", "transaction_id")
        if any(not payload.get(key) for key in required):
            return respond(422, "invalid_payload")

        payments = request.env["tool.rental.payment"].sudo()
        if payments.search_count([("transaction_id", "=", transaction_id)]):
            return respond(200, "duplicate")
        order = request.env["tool.rental.order"].sudo().search([("name", "=", order_ref)], limit=1)
        if not order:
            return respond(404, "order_not_found")
        try:
            incoming_amount = Decimal(str(payload["amount"]))
        except (InvalidOperation, TypeError):
            return respond(422, "invalid_amount")
        if not incoming_amount.is_finite() or order.currency_id.name != str(payload["currency"]):
            return respond(422, "amount_or_currency_mismatch")
        if order.currency_id.compare_amounts(float(incoming_amount), order.amount_total) != 0:
            return respond(422, "amount_or_currency_mismatch")
        if payload["status"] != "success":
            return respond(200, "payment_not_successful")
        if order.state != "rented":
            return respond(422, "order_not_payable")

        try:
            with request.env.cr.savepoint():
                payments.create({
                    "transaction_id": transaction_id,
                    "order_id": order.id,
                    "amount": float(incoming_amount),
                    "currency_id": order.currency_id.id,
                })
        except Exception as error:
            # A concurrent delivery may win the unique transaction_id insert.
            if error.__class__.__name__ in ("UniqueViolation", "IntegrityError"):
                return respond(200, "duplicate")
            raise
        order.with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        order.message_post(body=_("Payment received via webhook (transaction %s).") % transaction_id)
        return respond(200, "paid")
