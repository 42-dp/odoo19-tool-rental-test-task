from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import time
from uuid import uuid4

import psycopg2
from psycopg2.errors import SerializationFailure, UniqueViolation
from odoo import SUPERUSER_ID, api, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase
from odoo.tools import config, mute_logger
from ..models.rental_order import _lock_issue_item_rows


class TestToolRental(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env["res.partner"].create({"name": "Rental Customer"})
        cls.item = cls.env["tool.rental.item"].create({
            "name": "Rotary Hammer",
            "inventory_number": "HAMMER-001",
            "daily_rate": 10,
            "currency_id": cls.env.company.currency_id.id,
        })

    def _make_order(self, suffix, days=2):
        today = fields.Date.today()
        order = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": today,
            "planned_return_date": today + timedelta(days=days),
            "line_ids": [(0, 0, {
                "line_type": "tool",
                "item_id": self.item.id,
                "description": "Rotary Hammer " + suffix,
                "days": days,
                "price_per_day": 10,
            })],
        })
        return order

    def _make_committed_issue_fixture(self):
        suffix = uuid4().hex
        with self.registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            partner = env["res.partner"].create({"name": "Concurrent Rental " + suffix})
            item = env["tool.rental.item"].create({
                "name": "Concurrent Tool " + suffix,
                "inventory_number": "CONCURRENT-" + suffix,
                "daily_rate": 10,
            })
            orders = env["tool.rental.order"]
            for _ in range(2):
                orders |= env["tool.rental.order"].create({
                    "partner_id": partner.id,
                    "date_issue": fields.Date.today(),
                    "planned_return_date": fields.Date.today() + timedelta(days=2),
                    "line_ids": [(0, 0, {
                        "line_type": "tool", "item_id": item.id, "days": 2,
                    })],
                })
            fixture = {
                "partner_id": partner.id,
                "item_id": item.id,
                "order_ids": orders.ids,
            }
            cursor.commit()

        def cleanup():
            with self.registry.cursor() as cursor:
                env = api.Environment(cursor, SUPERUSER_ID, {})
                cursor.execute(
                    "UPDATE tool_rental_order SET state = 'draft' WHERE id = ANY(%s)",
                    [fixture["order_ids"]],
                )
                env["tool.rental.order"].browse(fixture["order_ids"]).exists().unlink()
                env["tool.rental.item"].browse(fixture["item_id"]).exists().unlink()
                env["res.partner"].browse(fixture["partner_id"]).exists().unlink()
                cursor.commit()

        self.addCleanup(cleanup)
        return fixture

    def test_contract_total_is_computed(self):
        order = self._make_order("total")
        self.assertEqual(order.amount_total, 20)

    def test_contract_name_is_always_generated_by_sequence(self):
        order = self.env["tool.rental.order"].create({
            "name": "RENT/9999/9999",
            "partner_id": self.partner.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
        })

        self.assertNotEqual(order.name, "RENT/9999/9999")
        self.assertRegex(order.name, r"^RENT/\d{4}/\d{4,}$")

    def test_rental_line_create_update_and_delete_are_recorded_in_chatter(self):
        order = self._make_order("line-history")
        line = order.line_ids
        previous_message_ids = set(order.message_ids.ids)

        line.write({
            "description": "Chatter Drill Adjusted",
            "days": 4,
            "price_per_day": 15,
        })
        order.invalidate_recordset(["message_ids"])
        update_messages = order.message_ids.filtered(lambda message: message.id not in previous_message_ids)
        self.assertTrue(any(
            "Rotary Hammer line-history" in message.body
            and "Chatter Drill Adjusted" in message.body
            and "15" in message.body
            for message in update_messages
        ))

        previous_message_ids = set(order.message_ids.ids)
        line.unlink()
        order.invalidate_recordset(["message_ids"])
        removal_messages = order.message_ids.filtered(lambda message: message.id not in previous_message_ids)
        self.assertTrue(any("Chatter Drill Adjusted" in message.body for message in removal_messages))

    def test_copy_paid_contract_starts_as_draft_without_generated_penalties(self):
        source = self._make_order("copy-paid", days=2)
        source.write({
            "date_issue": fields.Date.today() - timedelta(days=5),
            "planned_return_date": fields.Date.today() - timedelta(days=2),
        })
        source.action_rent()
        source.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        wizard = self.env["tool.rental.return.wizard"].create({
            "order_id": source.id,
            "actual_return_date": source.planned_return_date + timedelta(days=1),
        })
        wizard.action_apply()
        self.assertTrue(source.actual_return_date)
        self.assertTrue(source.line_ids.filtered(lambda line: line.line_type == "penalty"))

        duplicate = source.copy()
        self.assertEqual(duplicate.state, "draft")
        self.assertFalse(duplicate.actual_return_date)
        self.assertNotEqual(duplicate.name, source.name)
        self.assertTrue(duplicate.line_ids)
        self.assertTrue(all(line.line_type == "tool" for line in duplicate.line_ids))

    def test_order_line_defaults_are_applied_server_side(self):
        order = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
        })
        line = self.env["tool.rental.order.line"].create({
            "order_id": order.id,
            "item_id": self.item.id,
            "days": 2,
        })
        self.assertEqual(line.description, self.item.name)
        self.assertEqual(line.price_per_day, self.item.daily_rate)

    def test_changing_tool_refreshes_line_description_and_rate_snapshot(self):
        replacement_item = self.env["tool.rental.item"].create({
            "name": "Replacement Circular Saw",
            "inventory_number": "REPLACEMENT-SAW",
            "daily_rate": 35,
        })
        order = self._make_order("tool-switch")
        line = order.line_ids

        line.write({"item_id": replacement_item.id})

        self.assertEqual(line.item_id, replacement_item)
        self.assertEqual(line.description, replacement_item.name)
        self.assertEqual(line.price_per_day, replacement_item.daily_rate)

    def test_changing_tool_preserves_explicit_custom_rate_and_description(self):
        replacement_item = self.env["tool.rental.item"].create({
            "name": "Catalog Saw",
            "inventory_number": "CATALOG-SAW-CUSTOM",
            "daily_rate": 40,
        })
        order = self._make_order("custom-switch")
        line = order.line_ids

        line.write({
            "item_id": replacement_item.id,
            "description": "Custom Agreed Rate",
            "price_per_day": 27,
        })

        self.assertEqual(line.item_id, replacement_item)
        self.assertEqual(line.description, "Custom Agreed Rate")
        self.assertEqual(line.price_per_day, 27)

    def test_archived_tool_restrictions_and_availability(self):
        tool = self.env["tool.rental.item"].create({
            "name": "Archivable Grinder",
            "inventory_number": "ARCHIVE-GRINDER-001",
            "daily_rate": 18,
        })
        self.assertTrue(tool.available)

        draft_order = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": tool.id, "days": 2,
            })],
        })
        tool.active = False
        self.assertFalse(tool.available)
        self.assertNotIn(tool, self.env["tool.rental.item"].search([("available", "=", True)]))
        self.assertIn(
            tool,
            self.env["tool.rental.item"].with_context(active_test=False).search([
                ("available", "=", False),
            ]),
        )
        with self.assertRaises(UserError):
            draft_order.action_rent()
        with self.assertRaises(ValidationError):
            self.env["tool.rental.order.line"].create({
                "order_id": draft_order.id,
                "item_id": tool.id,
                "days": 1,
            })

        tool.active = True
        draft_order.action_rent()
        with self.assertRaises(ValidationError):
            tool.active = False

        draft_order.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        self.env["tool.rental.return.wizard"].create({
            "order_id": draft_order.id,
            "actual_return_date": fields.Date.today(),
        }).action_apply()
        tool.active = False
        self.assertFalse(tool.available)

    def test_partner_rental_smart_button_count_and_domain(self):
        first = self._make_order("partner-button-one")
        self.assertEqual(self.partner.rental_order_count, 1)
        self._make_order("partner-button-two")
        self.assertEqual(self.partner.rental_order_count, 2)
        action = self.partner.action_view_rental_orders()
        self.assertEqual(action["domain"], [("partner_id", "=", self.partner.id)])
        self.assertEqual(action["context"]["default_partner_id"], self.partner.id)
        self.assertIn(first, self.partner.rental_order_ids)

    def test_internal_user_without_rental_role_can_read_partner(self):
        employee = self.env["res.users"].create({
            "name": "Regular Employee", "login": "regular_employee_partner_read",
        })
        [partner_data] = self.partner.with_user(employee).read(["name", "email"])
        self.assertEqual(partner_data["name"], self.partner.name)
        visible_fields = self.partner.with_user(employee).fields_get()
        self.assertNotIn("rental_order_count", visible_fields)
        self.assertNotIn("rental_order_ids", visible_fields)
        with self.assertRaises(AccessError):
            self.partner.with_user(employee).read(["rental_order_count"])

    def test_delivery_act_report_template_is_ready(self):
        order = self._make_order("report")
        action = self.env.ref("tool_rental.action_report_tool_rental_delivery")
        self.assertEqual(action.report_type, "qweb-pdf")
        html, _content_type = self.env["ir.actions.report"]._render_qweb_html(
            action.report_name, [order.id]
        )
        html_text = html.decode() if isinstance(html, bytes) else html
        self.assertIn("Tool Delivery Act", html_text)
        self.assertIn(self.item.inventory_number, html_text)

        uk_html, _content_type = self.env["ir.actions.report"].with_context(
            lang="uk_UA"
        )._render_qweb_html(action.report_name, [order.id])
        uk_html_text = uk_html.decode() if isinstance(uk_html, bytes) else uk_html
        self.assertIn("Акт видачі інструменту", uk_html_text)
        self.assertIn("Договір:", uk_html_text)
        self.assertIn("Клієнт:", uk_html_text)
        self.assertIn("Інвентарний номер", uk_html_text)
        self.assertIn("Разом", uk_html_text)

    def test_admin_is_rental_manager_by_default(self):
        admin = self.env.ref("base.user_admin")
        self.assertTrue(admin.has_group("tool_rental.group_tool_rental_manager"))
        self.assertEqual(admin.lang, "uk_UA")
        self.assertEqual(self.env.company.country_id.code, "UA")
        self.assertEqual(self.env.company.currency_id.name, "UAH")

    def test_tool_cannot_be_issued_twice(self):
        first = self._make_order("first")
        second = self._make_order("second")
        first.action_rent()
        with self.assertRaises(UserError):
            second.action_rent()

    def test_issue_requires_rental_user_or_manager_group(self):
        user_without_rental_role = self.env["res.users"].create({
            "name": "No Rental Role", "login": "no_rental_role",
        })
        order = self._make_order("issue-without-role")

        with self.assertRaises(AccessError):
            order.with_user(user_without_rental_role).action_rent()
        self.assertEqual(order.state, "draft")

    def test_issue_requires_write_access_to_the_contract(self):
        user = self.env["res.users"].create({
            "name": "Other Rental User", "login": "other_rental_user",
        })
        self.env.ref("tool_rental.group_tool_rental_user").write({
            "user_ids": [(4, user.id)],
        })
        another_users_order = self._make_order("issue-hidden-contract")

        with self.assertRaises(AccessError):
            another_users_order.with_user(user).action_rent()
        self.assertEqual(another_users_order.state, "draft")

    def test_concurrent_issue_retries_stale_repeatable_read_snapshot(self):
        fixture = self._make_committed_issue_fixture()
        connection_options = {
            "dbname": self.env.cr.dbname,
            "host": config["db_host"],
            "port": config["db_port"],
            "user": config["db_user"],
            "password": config["db_password"],
        }
        first = psycopg2.connect(**connection_options)
        second = psycopg2.connect(**connection_options)
        monitor = psycopg2.connect(**connection_options)
        monitor.autocommit = True
        first.set_session(isolation_level="REPEATABLE READ")
        second.set_session(isolation_level="REPEATABLE READ")
        backend_pid = second.get_backend_pid()

        try:
            order_a, order_b = fixture["order_ids"]
            # Both transactions read the item and active rentals before the race,
            # so they hold the same stale REPEATABLE READ snapshot.
            with first.cursor() as cursor:
                cursor.execute(
                    "SELECT issue_lock_version FROM tool_rental_item WHERE id = %s",
                    [fixture["item_id"]],
                )
                cursor.execute(
                    "SELECT state FROM tool_rental_order WHERE id = %s", [order_a]
                )
                cursor.execute("""
                    SELECT count(*) FROM tool_rental_order_line line
                    JOIN tool_rental_order rental ON rental.id = line.order_id
                    WHERE line.item_id = %s AND rental.state IN ('rented', 'paid')
                """, [fixture["item_id"]])
            with second.cursor() as cursor:
                cursor.execute(
                    "SELECT issue_lock_version FROM tool_rental_item WHERE id = %s",
                    [fixture["item_id"]],
                )
                cursor.execute(
                    "SELECT state FROM tool_rental_order WHERE id = %s", [order_b]
                )
                cursor.execute("""
                    SELECT count(*) FROM tool_rental_order_line line
                    JOIN tool_rental_order rental ON rental.id = line.order_id
                    WHERE line.item_id = %s AND rental.state IN ('rented', 'paid')
                """, [fixture["item_id"]])

            with first.cursor() as cursor:
                _lock_issue_item_rows(cursor, [fixture["item_id"]])
                cursor.execute(
                    "UPDATE tool_rental_order SET state = 'rented' WHERE id = %s",
                    [order_a],
                )

            def issue_second_from_stale_snapshot():
                try:
                    with second.cursor() as cursor:
                        _lock_issue_item_rows(cursor, [fixture["item_id"]])
                        cursor.execute(
                            "UPDATE tool_rental_order SET state = 'rented' WHERE id = %s",
                            [order_b],
                        )
                    second.commit()
                    return "issued"
                except SerializationFailure:
                    second.rollback()
                    return "retry"

            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(issue_second_from_stale_snapshot)
                deadline = time.monotonic() + 10
                saw_lock_wait = False
                with monitor.cursor() as cursor:
                    while time.monotonic() < deadline:
                        cursor.execute(
                            "SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid = %s",
                            [backend_pid],
                        )
                        activity = cursor.fetchone()
                        if activity == ("Lock", "transactionid"):
                            saw_lock_wait = True
                            break
                        time.sleep(0.02)
                self.assertTrue(saw_lock_wait, "Second transaction should wait on the locked tool row.")
                first.commit()
                self.assertEqual(future.result(timeout=10), "retry")

            with monitor.cursor() as cursor:
                cursor.execute("""
                    SELECT count(*) FROM tool_rental_order_line line
                    JOIN tool_rental_order rental ON rental.id = line.order_id
                    WHERE line.item_id = %s AND rental.state IN ('rented', 'paid')
                """, [fixture["item_id"]])
                self.assertEqual(cursor.fetchone()[0], 1)
        finally:
            first.rollback()
            second.rollback()
            first.close()
            second.close()
            monitor.close()

    def test_issue_refreshes_line_values_after_acquiring_contract_lock(self):
        today = fields.Date.today()
        available_item = self.env["tool.rental.item"].create({
            "name": "Available Drill",
            "inventory_number": "AVAILABLE-DRILL",
            "daily_rate": 10,
        })
        busy_item = self.env["tool.rental.item"].create({
            "name": "Already Rented Drill",
            "inventory_number": "BUSY-DRILL",
            "daily_rate": 20,
        })
        incumbent = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": today,
            "planned_return_date": today + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": busy_item.id,
                "description": busy_item.name, "days": 2, "price_per_day": 20,
            })],
        })
        incumbent.action_rent()
        target = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": today,
            "planned_return_date": today + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": available_item.id,
                "description": available_item.name, "days": 2, "price_per_day": 10,
            })],
        })
        line = target.line_ids
        self.assertEqual(line.item_id, available_item)

        # Simulate another transaction replacing the line after it was cached,
        # including the parent revision bump used to force RR snapshot retries.
        self.env.cr.execute(
            "UPDATE tool_rental_order_line SET item_id = %s WHERE id = %s",
            [busy_item.id, line.id],
        )
        self.env.cr.execute(
            "UPDATE tool_rental_order SET line_revision = line_revision + 1 WHERE id = %s",
            [target.id],
        )

        with self.assertRaises(UserError):
            target.action_rent()
        self.assertEqual(target.state, "draft")
        self.assertEqual(line.item_id, busy_item)

    def test_issue_rechecks_state_after_acquiring_contract_lock(self):
        target = self._make_order("concurrent-cancel")
        self.assertEqual(target.state, "draft")
        self.env.cr.execute(
            "UPDATE tool_rental_order SET state = 'cancelled' WHERE id = %s",
            [target.id],
        )

        with self.assertRaises(UserError):
            target.action_rent()
        self.assertEqual(target.state, "cancelled")

    def test_cron_handles_already_overdue_orders_once_and_closes_on_finish(self):
        today = fields.Date.today()
        overdue_order = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": today - timedelta(days=4),
            "planned_return_date": today - timedelta(days=1),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "description": self.item.name,
                "days": 3, "price_per_day": 10,
            })],
        })
        overdue_order.action_rent()
        self.assertTrue(overdue_order.is_overdue)
        overdue_order._cron_mark_overdue()
        overdue_type = self.env.ref("tool_rental.mail_activity_type_overdue_rental")
        overdue_activities = overdue_order.activity_ids.filtered(
            lambda activity: activity.activity_type_id == overdue_type
        )
        self.assertEqual(len(overdue_activities), 1)
        overdue_order.with_context(lang="uk_UA")._cron_mark_overdue()
        self.assertEqual(len(overdue_order.activity_ids.filtered(
            lambda activity: activity.activity_type_id == overdue_type
        )), 1)

        overdue_order.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        wizard = self.env["tool.rental.return.wizard"].create({
            "order_id": overdue_order.id,
            "actual_return_date": today,
        })
        wizard.action_apply()
        self.assertFalse(overdue_order.activity_ids.filtered(
            lambda activity: activity.activity_type_id == overdue_type
        ))

        cancelled_order = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "user_id": self.env.ref("base.user_admin").id,
            "date_issue": today - timedelta(days=4),
            "planned_return_date": today - timedelta(days=1),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "description": self.item.name,
                "days": 3, "price_per_day": 10,
            })],
        })
        cancelled_order.action_rent()
        cancelled_order._cron_mark_overdue()
        with self.assertRaises(UserError):
            cancelled_order.with_user(self.env.ref("base.user_admin")).action_cancel()
        self.assertEqual(cancelled_order.state, "rented")
        self.assertTrue(cancelled_order.activity_ids.filtered(
            lambda activity: activity.activity_type_id == overdue_type
        ))

    def test_different_users_cannot_issue_same_tool(self):
        user_group = self.env.ref("tool_rental.group_tool_rental_user")
        user_one = self.env["res.users"].create({
            "name": "Rental User One", "login": "rental_user_one",
        })
        user_two = self.env["res.users"].create({
            "name": "Rental User Two", "login": "rental_user_two",
        })
        user_group.write({"user_ids": [(4, user_one.id), (4, user_two.id)]})

        def make_user_order(user, suffix):
            return self.env["tool.rental.order"].with_user(user).create({
                "partner_id": self.partner.id,
                "user_id": user.id,
                "date_issue": fields.Date.today(),
                "planned_return_date": fields.Date.today() + timedelta(days=2),
                "line_ids": [(0, 0, {
                    "line_type": "tool",
                    "item_id": self.item.id,
                    "description": "Rotary Hammer " + suffix,
                    "days": 2,
                    "price_per_day": 10,
                })],
            })

        order_one = make_user_order(user_one, "one")
        order_two = make_user_order(user_two, "two")
        order_one.action_rent()

        visible_active_lines = self.env["tool.rental.order.line"].with_user(user_two).search([
            ("item_id", "=", self.item.id), ("order_id.state", "in", ("rented", "paid")),
        ])
        self.assertFalse(visible_active_lines)
        self.assertFalse(self.item.with_user(user_two).available)
        with self.assertRaises(UserError):
            order_two.action_rent()

    def test_rental_user_and_manager_permissions(self):
        user = self.env["res.users"].create({
            "name": "Rental Access User", "login": "rental_access_user",
        })
        self.env.ref("tool_rental.group_tool_rental_user").write({
            "user_ids": [(4, user.id)],
        })
        own_order = self.env["tool.rental.order"].with_user(user).create({
            "partner_id": self.partner.id,
            "user_id": user.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "days": 2,
            })],
        })
        other_order = self._make_order("hidden-from-rental-user")
        orders = self.env["tool.rental.order"].with_user(user).search([
            ("id", "in", [own_order.id, other_order.id]),
        ])
        self.assertEqual(orders.ids, [own_order.id])
        own_line = own_order.line_ids.with_user(user)
        own_line.unlink()
        self.assertFalse(own_line.exists())
        issued_line = self.env["tool.rental.order.line"].with_user(user).create({
            "order_id": own_order.id,
            "item_id": self.item.id,
            "days": 2,
        })
        own_order.with_user(user).action_rent()
        with self.assertRaises(UserError):
            issued_line.unlink()
        with self.assertRaises(UserError):
            own_order.action_cancel()
        with self.assertRaises(UserError):
            own_order.unlink()

        manager = self.env.ref("base.user_admin")
        with self.assertRaises(UserError):
            own_order.with_user(manager).action_cancel()
        with self.assertRaises(UserError):
            own_order.with_user(manager).unlink()
        self.assertEqual(own_order.state, "rented")
        draft_cancel_order = self._make_order("manager-cancel-draft")
        draft_cancel_order.with_user(manager).action_cancel()
        self.assertEqual(draft_cancel_order.state, "cancelled")
        draft_order = self._make_order("manager-delete-draft")
        draft_order.with_user(manager).unlink()
        self.assertFalse(draft_order.exists())
        self.assertIn(other_order.id, self.env["tool.rental.order"].with_user(manager).search([
            ("id", "=", other_order.id),
        ]).ids)

    def test_manager_in_both_groups_can_read_other_users_orders_and_lines(self):
        combined_user = self.env["res.users"].create({
            "name": "Combined Rental Manager", "login": "combined_rental_manager",
        })
        user_group = self.env.ref("tool_rental.group_tool_rental_user")
        manager_group = self.env.ref("tool_rental.group_tool_rental_manager")
        user_group.write({"user_ids": [(4, combined_user.id)]})
        manager_group.write({"user_ids": [(4, combined_user.id)]})
        another_responsible_order = self._make_order("combined-manager-visibility")

        visible_order = self.env["tool.rental.order"].with_user(combined_user).search([
            ("id", "=", another_responsible_order.id),
        ])
        visible_line = self.env["tool.rental.order.line"].with_user(combined_user).search([
            ("order_id", "=", another_responsible_order.id),
        ])
        self.assertEqual(visible_order, another_responsible_order)
        self.assertEqual(visible_line, another_responsible_order.line_ids)

    def test_direct_payment_and_return_of_hidden_order_are_rejected(self):
        user = self.env["res.users"].create({
            "name": "Payment and Return User", "login": "payment_return_user",
        })
        self.env.ref("tool_rental.group_tool_rental_user").write({
            "user_ids": [(4, user.id)],
        })
        own_order = self.env["tool.rental.order"].with_user(user).create({
            "partner_id": self.partner.id,
            "user_id": user.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "days": 2,
            })],
        })
        own_order.action_rent()
        with self.assertRaises(UserError):
            own_order.with_user(user).write({"state": "paid"})
        with self.assertRaises(UserError):
            own_order.sudo().write({"state": "paid"})
        self.assertEqual(own_order.state, "rented")

        hidden_item = self.env["tool.rental.item"].create({
            "name": "Hidden Customer Tool",
            "inventory_number": "HIDDEN-CUSTOMER-TOOL",
            "daily_rate": 10,
        })
        hidden_order = self.env["tool.rental.order"].create({
            "partner_id": self.partner.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": hidden_item.id, "days": 2,
            })],
        })
        hidden_order.action_rent()
        hidden_order.sudo().with_context(tool_rental_verified_payment=True).write({
            "state": "paid",
        })
        with self.assertRaises(AccessError):
            hidden_order.with_user(user).action_open_return_wizard()
        return_wizard = self.env["tool.rental.return.wizard"].with_user(user).create({
            "order_id": hidden_order.id,
            "actual_return_date": fields.Date.today(),
        })
        with self.assertRaises(AccessError):
            return_wizard.action_apply()
        hidden_order.invalidate_recordset(["state", "line_ids"])
        self.assertEqual(hidden_order.state, "paid")
        self.assertFalse(hidden_order.line_ids.filtered(lambda line: line.line_type == "penalty"))

    def test_penalty_line_cannot_be_created_or_selected_in_draft(self):
        user = self.env["res.users"].create({
            "name": "Draft Penalty User", "login": "draft_penalty_user",
        })
        self.env.ref("tool_rental.group_tool_rental_user").write({
            "user_ids": [(4, user.id)],
        })
        order = self.env["tool.rental.order"].with_user(user).create({
            "partner_id": self.partner.id,
            "user_id": user.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "days": 2,
            })],
        })
        line = order.line_ids
        penalty_values = {
            "line_type": "penalty",
            "description": "Manually added penalty",
            "days": 2,
            "price_per_day": 999,
        }
        with self.assertRaises(UserError):
            self.env["tool.rental.order.line"].with_user(user).create({
                "order_id": order.id,
                **penalty_values,
            })
        with self.assertRaises(UserError):
            line.with_user(user).write({"line_type": "penalty"})
        with self.assertRaises(UserError):
            self.env["tool.rental.order.line"].sudo().with_context(
                tool_rental_return_wizard=True
            ).create({"order_id": order.id, **penalty_values})
        self.assertEqual(order.amount_total, self.item.daily_rate * 2)

    def test_client_context_cannot_add_penalty_to_paid_contract(self):
        user = self.env["res.users"].create({
            "name": "Penalty Attack User", "login": "penalty_attack_user",
        })
        self.env.ref("tool_rental.group_tool_rental_user").write({
            "user_ids": [(4, user.id)],
        })
        order = self.env["tool.rental.order"].with_user(user).create({
            "partner_id": self.partner.id,
            "user_id": user.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "description": self.item.name,
                "days": 2, "price_per_day": 10,
            })],
        })
        order.action_rent()
        order.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        malicious_order = order.with_context(tool_rental_return_wizard=True)
        penalty_values = {
            "line_type": "penalty", "description": "Injected penalty", "days": 1,
            "price_per_day": 999,
        }
        with self.assertRaises(UserError):
            malicious_order.write({"line_ids": [(0, 0, penalty_values)]})
        with self.assertRaises(UserError):
            self.env["tool.rental.order.line"].with_user(user).with_context(
                tool_rental_return_wizard=True
            ).create({"order_id": order.id, **penalty_values})
        self.assertEqual(order.amount_total, 20)
        self.assertEqual(order.state, "paid")

    def test_paid_contract_business_fields_are_immutable(self):
        user = self.env["res.users"].create({
            "name": "Immutable Contract User", "login": "immutable_contract_user",
        })
        self.env.ref("tool_rental.group_tool_rental_user").write({
            "user_ids": [(4, user.id)],
        })
        replacement_partner = self.env["res.partner"].create({"name": "Replacement Customer"})
        order = self.env["tool.rental.order"].with_user(user).create({
            "partner_id": self.partner.id,
            "user_id": user.id,
            "date_issue": fields.Date.today(),
            "planned_return_date": fields.Date.today() + timedelta(days=2),
            "line_ids": [(0, 0, {
                "line_type": "tool", "item_id": self.item.id, "description": self.item.name,
                "days": 2, "price_per_day": 10,
            })],
        })
        order.action_rent()
        order.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        today = fields.Date.today()
        attempted_changes = [
            {"name": "RENT/CHANGED"},
            {"partner_id": replacement_partner.id},
            {"user_id": self.env.user.id},
            {"date_issue": today - timedelta(days=1)},
            {"planned_return_date": today + timedelta(days=5)},
            {"currency_id": self.env.ref("base.USD").id},
            {"actual_return_date": today},
        ]
        for values in attempted_changes:
            with self.subTest(values=values), self.assertRaises(UserError):
                order.with_user(user).with_context(tool_rental_return_wizard=True).write(values)
        self.assertEqual(order.state, "paid")
        self.assertEqual(order.partner_id, self.partner)
        self.assertEqual(order.amount_total, 20)

    def test_return_wizard_adds_late_penalty(self):
        order = self._make_order("late", days=2)
        order.write({
            "date_issue": fields.Date.today() - timedelta(days=5),
            "planned_return_date": fields.Date.today() - timedelta(days=2),
        })
        order.action_rent()
        order.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        # A later catalog price change must not alter this contract's agreed penalty rate.
        self.item.daily_rate = 100
        actual_date = order.planned_return_date + timedelta(days=2)
        future_wizard = self.env["tool.rental.return.wizard"].create({
            "order_id": order.id,
            "actual_return_date": fields.Date.today() + timedelta(days=1),
        })
        with self.assertRaises(UserError):
            future_wizard.action_apply()
        self.assertEqual(order.state, "paid")
        self.assertFalse(order.line_ids.filtered(lambda line: line.line_type == "penalty"))
        wizard = self.env["tool.rental.return.wizard"].create({
            "order_id": order.id,
            "actual_return_date": order.planned_return_date + timedelta(days=1),
        })
        self.assertEqual(wizard.overdue_days, 1)
        self.assertEqual(wizard.penalty_amount, 15)
        wizard.actual_return_date = actual_date
        self.assertEqual(wizard.overdue_days, 2)
        self.assertEqual(wizard.penalty_amount, 30)
        wizard.action_apply()
        penalties = order.line_ids.filtered(lambda line: line.line_type == "penalty")
        self.assertEqual(len(penalties), 1)
        self.assertEqual(penalties.days, 2)
        self.assertEqual(penalties.price_per_day, 15)
        self.assertEqual(order.amount_total, 50)
        self.assertEqual(order.state, "returned")
        with self.assertRaises(UserError):
            wizard.action_apply()
        self.assertEqual(len(order.line_ids.filtered(lambda line: line.line_type == "penalty")), 1)

    def test_database_partial_unique_index_prevents_double_active_tool_line(self):
        first = self._make_order("index-one")
        second = self._make_order("index-two")
        first.action_rent()
        with mute_logger("odoo.sql_db"), self.assertRaises(UniqueViolation), self.env.cr.savepoint():
            self.env.cr.execute(
                "UPDATE tool_rental_order_line SET order_state = 'rented' WHERE id = %s",
                [second.line_ids.id],
            )
