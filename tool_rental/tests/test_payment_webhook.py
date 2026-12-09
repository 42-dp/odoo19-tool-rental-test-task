import hashlib
import hmac
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import timedelta
from decimal import Decimal

import requests
from odoo import SUPERUSER_ID, api, fields
from odoo.tests import HttpCase, tagged
from ..controllers.payment_webhook import _currency_amounts_equal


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
            config_parameters = env["ir.config_parameter"].sudo()
            self.previous_webhook_secret = config_parameters.get_param(
                "tool_rental.webhook_secret", default=None
            )
            log_model = env["tool.rental.webhook.log"].sudo()
            self.webhook_log_id_before = log_model.search([], order="id desc", limit=1).id or 0
            config_parameters.set_param("tool_rental.webhook_secret", self.secret)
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
            self.webhook_fixture = {
                "order_id": order.id,
                "item_id": item.id,
                "partner_id": partner.id,
            }
            self.transaction_id = "tx_test_%s" % order.id
            cursor.commit()
        self.order = self.env["tool.rental.order"].browse(order_id)
        self.addCleanup(self._cleanup_committed_fixtures)

    def _cleanup_committed_fixtures(self):
        with self.registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            env["tool.rental.webhook.log"].sudo().search([
                ("id", ">", self.webhook_log_id_before),
            ]).unlink()
            env["tool.rental.payment"].sudo().search([
                ("order_id", "=", self.webhook_fixture["order_id"]),
            ]).unlink()
            cursor.execute(
                "UPDATE tool_rental_order SET state = 'draft' WHERE id = %s",
                [self.webhook_fixture["order_id"]],
            )
            order = env["tool.rental.order"].browse(self.webhook_fixture["order_id"])
            order.invalidate_recordset(["state"])
            order.unlink()
            env["tool.rental.item"].browse(self.webhook_fixture["item_id"]).unlink()
            env["res.partner"].browse(self.webhook_fixture["partner_id"]).unlink()

            config_parameters = env["ir.config_parameter"].sudo()
            if self.previous_webhook_secret is None:
                config_parameters.search([
                    ("key", "=", "tool_rental.webhook_secret"),
                ]).unlink()
            else:
                config_parameters.set_param(
                    "tool_rental.webhook_secret", self.previous_webhook_secret
                )
            cursor.commit()

    def _payload(self, **overrides):
        payload = {
            "order_ref": self.order.name,
            "amount": 50.0,
            "currency": self.order.currency_id.name,
            "status": "success",
            "transaction_id": self.transaction_id,
        }
        payload.update(overrides)
        return json.dumps(payload, separators=(",", ":")).encode()

    def _signature(self, **overrides):
        return hmac.new(self.secret.encode(), self._payload(**overrides), hashlib.sha256).hexdigest()

    def _send(self, signature, **overrides):
        return self._send_raw(self._payload(**overrides), signature)

    def _send_raw(self, body, signature):
        return self.url_open(
            "/tool_rental/webhook/payment",
            data=body,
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
        self.order.invalidate_recordset(["message_ids"])
        self.assertTrue(self.order.message_ids.filtered(
            lambda message: self.transaction_id in message.body
        ))

    def test_invalid_signature_is_rejected_without_payment(self):
        response = self._send("0" * 64)
        non_ascii_signature = self._send("é")
        self.assertEqual([response.status_code, non_ascii_signature.status_code], [401, 401])
        log_model = self.env["tool.rental.webhook.log"].sudo()
        log_model.invalidate_model()
        self.assertGreaterEqual(log_model.search_count([
            ("transaction_id", "=", self.transaction_id),
            ("result", "=", "invalid_signature"),
        ]), 2)
        self.order.invalidate_recordset(["state"])
        self.assertEqual(self.order.state, "rented")


    def test_different_payment_cannot_pay_already_paid_contract(self):
        first = self._send(self._signature())
        self.assertEqual(first.status_code, 200)
        second_transaction = "second-%s" % self.order.id
        response = self._send(
            self._signature(transaction_id=second_transaction),
            transaction_id=second_transaction,
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.env["tool.rental.payment"].search_count([
            ("order_id", "=", self.order.id),
        ]), 1)

    def test_concurrent_payments_for_one_contract_create_one_payment(self):
        bodies = [
            self._payload(transaction_id="parallel-a-%s" % self.order.id),
            self._payload(transaction_id="parallel-b-%s" % self.order.id),
        ]
        barrier = Barrier(len(bodies))

        def send(body):
            signature = hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
            barrier.wait(timeout=10)
            with requests.Session() as session:
                response = session.post(
                    self.base_url() + "/tool_rental/webhook/payment",
                    data=body,
                    headers={"Content-Type": "application/json", "X-Signature": signature},
                    cookies=self.opener.cookies,
                    timeout=30,
                )
            return response.status_code

        with self.allow_requests(all_requests=True), ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(send, bodies))

        self.assertCountEqual(statuses, [200, 422])
        self.assertEqual(self.env["tool.rental.payment"].search_count([
            ("order_id", "=", self.order.id),
        ]), 1)

    def test_concurrent_delivery_of_same_transaction_is_idempotent(self):
        transaction_id = "same-parallel-%s" % self.order.id
        body = self._payload(transaction_id=transaction_id)
        signature = hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        barrier = Barrier(2)

        def send():
            barrier.wait(timeout=10)
            with requests.Session() as session:
                response = session.post(
                    self.base_url() + "/tool_rental/webhook/payment",
                    data=body,
                    headers={"Content-Type": "application/json", "X-Signature": signature},
                    cookies=self.opener.cookies,
                    timeout=30,
                )
            return response.status_code

        with self.allow_requests(all_requests=True), ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(lambda _index: send(), range(2)))

        self.assertEqual(statuses, [200, 200])
        self.assertEqual(self.env["tool.rental.payment"].sudo().search_count([
            ("transaction_id", "=", transaction_id),
        ]), 1)

    def test_reused_transaction_id_with_changed_amount_is_rejected(self):
        first = self._send(self._signature())
        self.assertEqual(first.status_code, 200)
        conflicting = self._send(self._signature(amount=51.0), amount=51.0)
        self.assertEqual(conflicting.status_code, 422)
        self.assertEqual(self.env["tool.rental.payment"].search_count([
            ("transaction_id", "=", self.transaction_id),
        ]), 1)

    def test_overlong_transaction_id_is_rejected_not_truncated(self):
        long_transaction_id = "x" * 256
        response = self._send(
            self._signature(transaction_id=long_transaction_id),
            transaction_id=long_transaction_id,
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(self.env["tool.rental.payment"].search([
            ("transaction_id", "=", long_transaction_id[:255]),
        ]))
        log_model = self.env["tool.rental.webhook.log"].sudo()
        log_model.invalidate_model()
        raw_id_log = log_model.search([
            ("transaction_id_raw", "=", long_transaction_id),
        ], limit=1)
        self.assertTrue(raw_id_log)
        self.assertFalse(raw_id_log.transaction_id)

    def test_large_webhook_amounts_are_compared_without_float_conversion(self):
        currency = self.order.currency_id
        self.assertFalse(_currency_amounts_equal(
            Decimal("999999999999999.98"),
            Decimal("999999999999999.97"),
            currency,
        ))
        self.assertTrue(_currency_amounts_equal(
            Decimal("50.000"), Decimal("50.00"), currency
        ))

    def test_webhook_amount_must_match_currency_precision(self):
        base_body = self._payload()
        excessive_precision_body = base_body.replace(b'"amount":50.0', b'"amount":50.001')
        excessive_precision_signature = hmac.new(
            self.secret.encode(), excessive_precision_body, hashlib.sha256
        ).hexdigest()
        excessive_precision = self._send_raw(
            excessive_precision_body, excessive_precision_signature
        )
        self.assertEqual(excessive_precision.status_code, 422)
        self.assertEqual(self.env["tool.rental.payment"].sudo().search_count([
            ("order_id", "=", self.order.id),
        ]), 0)

        trailing_zero_body = base_body.replace(b'"amount":50.0', b'"amount":50.000')
        trailing_zero_signature = hmac.new(
            self.secret.encode(), trailing_zero_body, hashlib.sha256
        ).hexdigest()
        trailing_zero = self._send_raw(trailing_zero_body, trailing_zero_signature)
        self.assertEqual(trailing_zero.status_code, 200)

    def test_high_precision_json_amount_is_not_collapsed_by_float(self):
        # 50.000000000000001 collapses to 50.0 if decoded via Python float.
        body = self._payload().replace(b'"amount":50.0', b'"amount":50.000000000000001')
        signature = hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        response = self._send_raw(body, signature)
        self.assertEqual(response.status_code, 422)
        self.order.invalidate_recordset(["state"])
        self.assertEqual(self.order.state, "rented")

    def test_nul_bytes_and_huge_transaction_id_are_logged_safely(self):
        log_model = self.env["tool.rental.webhook.log"].sudo()
        last_log_id = log_model.search([], order="id desc", limit=1).id or 0

        nul_body = self._payload(transaction_id="tx\x00bad", order_ref="RENT\x00BAD")
        unsigned_nul = self._send_raw(nul_body, "0" * 64)
        self.assertEqual(unsigned_nul.status_code, 401)

        signed_nul_sig = hmac.new(self.secret.encode(), nul_body, hashlib.sha256).hexdigest()
        signed_nul = self._send_raw(nul_body, signed_nul_sig)
        self.assertEqual(signed_nul.status_code, 422)

        huge_tx = "y" * 5000
        huge_body = self._payload(transaction_id=huge_tx)
        unsigned_huge = self._send_raw(huge_body, "0" * 64)
        self.assertEqual(unsigned_huge.status_code, 401)

        log_model.invalidate_model()
        new_logs = log_model.search([("id", ">", last_log_id)], order="id asc")
        self.assertEqual(len(new_logs), 3)
        self.assertEqual(new_logs[0].transaction_id, "tx\ufffdbad")
        self.assertEqual(new_logs[0].order_ref, "RENT\ufffdBAD")
        self.assertEqual(new_logs[2].transaction_id_raw, "y" * 1024)
        self.assertFalse(new_logs[2].transaction_id)

    def test_not_found_amount_currency_and_malformed_requests_are_logged(self):
        log_model = self.env["tool.rental.webhook.log"].sudo()
        last_log_id = log_model.search([], order="id desc", limit=1).id or 0

        unknown_id = "unknown-%s" % self.order.id
        unknown = self._send(
            self._signature(order_ref="RENT/UNKNOWN", transaction_id=unknown_id),
            order_ref="RENT/UNKNOWN",
            transaction_id=unknown_id,
        )
        wrong_amount_id = "wrong-amount-%s" % self.order.id
        wrong_amount = self._send(
            self._signature(amount=49.0, transaction_id=wrong_amount_id),
            amount=49.0,
            transaction_id=wrong_amount_id,
        )
        wrong_currency_id = "wrong-currency-%s" % self.order.id
        wrong_currency = self._send(
            self._signature(currency="XXX", transaction_id=wrong_currency_id),
            currency="XXX",
            transaction_id=wrong_currency_id,
        )
        malformed_body = b'{"order_ref":'
        malformed_signature = hmac.new(self.secret.encode(), malformed_body, hashlib.sha256).hexdigest()
        malformed = self._send_raw(malformed_body, malformed_signature)
        deeply_nested_body = b"[" * 10_000 + b"]" * 10_000
        deeply_nested = self._send_raw(deeply_nested_body, "")

        self.assertEqual([unknown.status_code, wrong_amount.status_code,
                          wrong_currency.status_code, malformed.status_code,
                          deeply_nested.status_code], [404, 422, 422, 422, 401])
        log_model.invalidate_model()
        new_logs = log_model.search([("id", ">", last_log_id)])
        self.assertEqual(len(new_logs), 5)
        self.assertEqual(set(new_logs.mapped("http_status")), {401, 404, 422})
        self.assertEqual(self.env["tool.rental.payment"].sudo().search_count([
            ("order_id", "=", self.order.id),
        ]), 0)
        self.order.invalidate_recordset(["state"])
        self.assertEqual(self.order.state, "rented")
