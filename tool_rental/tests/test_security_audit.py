from datetime import timedelta

from odoo.exceptions import AccessError
from odoo import fields
from odoo.tests import TransactionCase


class TestToolRentalAuditAccess(TransactionCase):
    def test_webhook_log_retention_removes_only_expired_records(self):
        log_model = self.env["tool.rental.webhook.log"].sudo()
        expired = log_model.create({
            "transaction_id": "expired-log-test",
            "result": "invalid_signature",
            "http_status": 401,
            "received_at": fields.Datetime.now() - timedelta(days=181),
        })
        recent = log_model.create({
            "transaction_id": "recent-log-test",
            "result": "paid",
            "http_status": 200,
        })

        log_model._cron_cleanup_old_logs()

        self.assertFalse(expired.exists())
        self.assertTrue(recent.exists())

    def test_manager_can_read_but_cannot_mutate_payment_audit_records(self):
        manager = self.env["res.users"].create({
            "name": "Audit Manager",
            "login": "audit_manager_test",
        })
        self.env.ref("tool_rental.group_tool_rental_manager").write({
            "user_ids": [(4, manager.id)],
        })
        partner = self.env["res.partner"].create({"name": "Audit Customer"})
        order = self.env["tool.rental.order"].create({
            "partner_id": partner.id,
            "date_issue": "2026-01-01",
            "planned_return_date": "2026-01-02",
        })
        payment = self.env["tool.rental.payment"].sudo().create({
            "transaction_id": "audit-tx-%s" % order.id,
            "order_id": order.id,
            "amount": 0,
            "currency_id": order.currency_id.id,
        })
        log = self.env["tool.rental.webhook.log"].sudo().create({
            "transaction_id": payment.transaction_id,
            "order_ref": order.name,
            "result": "paid",
            "http_status": 200,
        })

        self.assertTrue(self.env["tool.rental.payment"].with_user(manager).search([("id", "=", payment.id)]))
        self.assertTrue(self.env["tool.rental.webhook.log"].with_user(manager).search([("id", "=", log.id)]))
        with self.assertRaises(AccessError):
            self.env["tool.rental.payment"].with_user(manager).create({
                "transaction_id": "unauthorized-tx",
                "order_id": order.id,
                "amount": 0,
                "currency_id": order.currency_id.id,
            })
        with self.assertRaises(AccessError):
            payment.with_user(manager).write({"amount": 999})
        with self.assertRaises(AccessError):
            payment.with_user(manager).unlink()
        with self.assertRaises(AccessError):
            log.with_user(manager).write({"result": "tampered"})
        with self.assertRaises(AccessError):
            log.with_user(manager).unlink()
