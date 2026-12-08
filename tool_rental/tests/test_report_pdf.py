from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase


class TestToolRentalPdfReport(TransactionCase):
    def test_delivery_act_generates_real_pdf(self):
        partner = self.env["res.partner"].create({"name": "PDF Test Customer"})
        item = self.env["tool.rental.item"].create({
            "name": "PDF Test Tool",
            "inventory_number": "PDF-TEST-001",
            "daily_rate": 25,
        })
        today = fields.Date.today()
        order = self.env["tool.rental.order"].create({
            "partner_id": partner.id,
            "date_issue": today,
            "planned_return_date": today + timedelta(days=1),
            "line_ids": [(0, 0, {
                "line_type": "tool",
                "item_id": item.id,
                "description": item.name,
                "days": 1,
                "price_per_day": item.daily_rate,
            })],
        })
        report = self.env.ref("tool_rental.action_report_tool_rental_delivery")
        with self.allow_pdf_render():
            pdf, content_type = self.env["ir.actions.report"].with_context(
                force_report_rendering=True
            )._render_qweb_pdf(report.report_name, res_ids=[order.id])
        self.assertEqual(content_type, "pdf")
        self.assertTrue(pdf.startswith(b"%PDF"), repr(pdf[:32]))
