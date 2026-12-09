import hashlib
import hmac
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from psycopg2.errors import UniqueViolation

from odoo import _, http
from odoo.http import request


def _sanitize_log_text(value, max_length=255):
    if not isinstance(value, str) or not value:
        return False
    cleaned = value.replace("\x00", "\ufffd")
    if max_length is not None and len(cleaned) > max_length:
        return False
    return cleaned


def _amount_has_currency_precision(amount, currency):
    quantum = Decimal(1).scaleb(-currency.decimal_places)
    try:
        return amount.quantize(quantum) == amount
    except InvalidOperation:
        return False


def _currency_amounts_equal(left, right, currency):
    rounding = Decimal(str(currency.rounding))
    left_rounded = (left / rounding).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * rounding
    right_rounded = (right / rounding).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * rounding
    return left_rounded == right_rounded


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
            payload = json.loads(raw_body, parse_float=Decimal)
            if not isinstance(payload, dict):
                payload = {}
        except (ValueError, UnicodeDecodeError, RecursionError, InvalidOperation):
            payload = {}
        transaction_id = payload.get("transaction_id")
        order_ref = payload.get("order_ref")
        raw_transaction_id = (
            transaction_id.replace("\x00", "\ufffd")[:1024]
            if isinstance(transaction_id, str) and transaction_id
            else False
        )

        def respond(status, result, detail=None):
            # The endpoint is public by design; sudo is limited to recording the audit log and processing
            # a payment only after its raw-body HMAC has been verified.
            request.env["tool.rental.webhook.log"].sudo().create({
                "transaction_id": _sanitize_log_text(transaction_id, max_length=255),
                "transaction_id_raw": raw_transaction_id,
                "order_ref": _sanitize_log_text(order_ref, max_length=255),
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
        if (
            not re.fullmatch(r"[0-9a-fA-F]{64}", signature)
            or not expected
            or not hmac.compare_digest(signature.lower(), expected)
        ):
            return respond(401, "invalid_signature")

        currency_code = payload.get("currency")
        status_value = payload.get("status")
        if (
            not isinstance(transaction_id, str)
            or not transaction_id
            or len(transaction_id) > 255
            or "\x00" in transaction_id
            or not isinstance(order_ref, str)
            or not order_ref
            or len(order_ref) > 255
            or "\x00" in order_ref
            or not isinstance(currency_code, str)
            or len(currency_code) != 3
            or "\x00" in currency_code
            or not isinstance(status_value, str)
            or not status_value
            or "\x00" in status_value
            or "amount" not in payload
        ):
            return respond(422, "invalid_payload")

        raw_amount = payload["amount"]
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, Decimal, str)):
            return respond(422, "invalid_amount")
        try:
            incoming_amount = (
                raw_amount if isinstance(raw_amount, Decimal) else Decimal(raw_amount)
            )
        except (InvalidOperation, ValueError, TypeError):
            return respond(422, "invalid_amount")
        if not incoming_amount.is_finite() or incoming_amount < 0 or incoming_amount > Decimal("999999999999999.99"):
            return respond(422, "invalid_amount")

        payments = request.env["tool.rental.payment"].sudo()
        # Serialize deliveries with the same external transaction id before resolving or mutating records.
        request.env.cr.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [transaction_id],
        )

        def existing_transaction_response(payment):
            if not payment:
                return None
            same_payload = (
                payment.order_id.name == order_ref
                and payment.currency_id.name == payload["currency"]
                and _amount_has_currency_precision(incoming_amount, payment.currency_id)
                and _currency_amounts_equal(
                    incoming_amount, Decimal(str(payment.amount)), payment.currency_id
                )
                and payload["status"] == "success"
            )
            return respond(200, "duplicate") if same_payload else respond(422, "transaction_id_conflict")

        duplicate_response = existing_transaction_response(
            payments.search([("transaction_id", "=", transaction_id)], limit=1)
        )
        if duplicate_response:
            return duplicate_response
        order = request.env["tool.rental.order"].sudo().search([("name", "=", order_ref)], limit=1)
        if not order:
            return respond(404, "order_not_found")
        if order.currency_id.name != payload["currency"]:
            return respond(422, "amount_or_currency_mismatch")
        if (
            not _amount_has_currency_precision(incoming_amount, order.currency_id)
            or not _currency_amounts_equal(
                incoming_amount, Decimal(str(order.amount_total)), order.currency_id
            )
        ):
            return respond(422, "amount_or_currency_mismatch")
        if payload["status"] != "success":
            return respond(200, "payment_not_successful")

        # Different transactions for the same order must serialize before checking the payable state.
        request.env.cr.execute("SELECT id FROM tool_rental_order WHERE id = %s FOR UPDATE", [order.id])
        order.invalidate_recordset(["state", "amount_total", "currency_id"])
        duplicate_response = existing_transaction_response(
            payments.search([("transaction_id", "=", transaction_id)], limit=1)
        )
        if duplicate_response:
            return duplicate_response
        if order.state != "rented":
            return respond(422, "order_not_payable")

        try:
            with request.env.cr.savepoint():
                payments.create({
                    "transaction_id": transaction_id,
                    "order_id": order.id,
                    "amount": incoming_amount,
                    "currency_id": order.currency_id.id,
                })
        except UniqueViolation:
            # A concurrent delivery may win the unique transaction_id insert.
            payment = payments.search([("transaction_id", "=", transaction_id)], limit=1)
            duplicate_response = existing_transaction_response(payment)
            if duplicate_response:
                return duplicate_response
            raise
        order.with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        order.message_post(body=_("Payment received via webhook (transaction %s).") % transaction_id)
        return respond(200, "paid")
