from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase


class TestToolRentalCurrency(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env["res.partner"].create({"name": "Currency Test Customer"})

    def _other_currency(self):
        currency = self.env["res.currency"].with_context(active_test=False).search([
            ("id", "!=", self.env.company.currency_id.id),
        ], limit=1)
        self.assertTrue(currency)
        currency.active = True
        return currency

    def test_tool_currency_must_match_contract_currency(self):
        item = self.env["tool.rental.item"].create({
            "name": "Foreign Currency Tool",
            "inventory_number": "CURRENCY-ORDER-001",
            "daily_rate": 10,
            "currency_id": self._other_currency().id,
        })
        today = fields.Date.today()
        with self.assertRaises(ValidationError):
            self.env["tool.rental.order"].create({
                "partner_id": self.partner.id,
                "date_issue": today,
                "planned_return_date": today + timedelta(days=1),
                "line_ids": [(0, 0, {
                    "line_type": "tool",
                    "item_id": item.id,
                    "description": item.name,
                    "days": 1,
                    "price_per_day": 10,
                })],
            })

    def test_tool_currency_cannot_change_after_contract_creation(self):
        company_currency = self.env.company.currency_id
        item = self.env["tool.rental.item"].create({
            "name": "Historical Currency Tool",
            "inventory_number": "CURRENCY-HISTORY-001",
            "daily_rate": 15,
            "currency_id": company_currency.id,
        })
        today = fields.Date.today()
        self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "currency_id": company_currency.id,
            "date_issue": today,
            "planned_return_date": today + timedelta(days=1),
            "line_ids": [(0, 0, {
                "line_type": "tool",
                "item_id": item.id,
                "description": item.name,
                "days": 1,
                "price_per_day": 15,
            })],
        })
        with self.assertRaises(ValidationError):
            item.currency_id = self._other_currency()

    def test_currency_change_checks_contracts_hidden_by_record_rules(self):
        other_currency = self._other_currency()
        user_group = self.env.ref("tool_rental.group_tool_rental_user")
        owner = self.env["res.users"].create({"name": "Currency Owner", "login": "currency_owner"})
        editor = self.env["res.users"].create({"name": "Currency Editor", "login": "currency_editor"})
        user_group.write({"user_ids": [(4, owner.id), (4, editor.id)]})
        item = self.env["tool.rental.item"].create({
            "name": "Cross-User Currency Tool",
            "inventory_number": "CURRENCY-CROSS-USER-001",
            "daily_rate": 25,
            "currency_id": self.env.company.currency_id.id,
        })
        today = fields.Date.today()
        self.env["tool.rental.order"].with_user(owner).create({
            "partner_id": self.partner.id,
            "user_id": owner.id,
            "date_issue": today,
            "planned_return_date": today + timedelta(days=1),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": item.id, "description": item.name,
                "days": 1, "price_per_day": 25,
            })],
        })

        hidden_lines = self.env["tool.rental.order.line"].with_user(editor).search([
            ("item_id", "=", item.id),
        ])
        self.assertFalse(hidden_lines)
        with self.assertRaises(ValidationError):
            item.with_user(editor).write({"currency_id": other_currency.id})
        self.assertEqual(item.currency_id, self.env.company.currency_id)
