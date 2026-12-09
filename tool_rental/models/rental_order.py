from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from markupsafe import Markup, escape


def _lock_issue_item_rows(cr, item_ids):
    """Lock and update inventory rows so stale REPEATABLE READ snapshots fail."""
    if not item_ids:
        return []
    cr.execute(
        "SELECT id FROM tool_rental_item WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
        [sorted(set(item_ids))],
    )
    locked_item_ids = [row[0] for row in cr.fetchall()]
    if locked_item_ids:
        cr.execute(
            "UPDATE tool_rental_item "
            "SET issue_lock_version = issue_lock_version + 1 "
            "WHERE id = ANY(%s)",
            [locked_item_ids],
        )
    return locked_item_ids


class ToolRentalOrder(models.Model):
    _name = "tool.rental.order"
    _description = "Tool Rental Contract"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "date_issue desc, id desc"

    name = fields.Char(default="New", required=True, copy=False, index=True, tracking=True)
    partner_id = fields.Many2one("res.partner", required=True, tracking=True, index=True)
    user_id = fields.Many2one(
        "res.users", string="Responsible", required=True, default=lambda self: self.env.user,
        tracking=True, index=True,
    )
    date_issue = fields.Date(required=True, default=fields.Date.context_today, tracking=True)
    planned_return_date = fields.Date(required=True, tracking=True)
    actual_return_date = fields.Date(tracking=True)
    line_ids = fields.One2many("tool.rental.order.line", "order_id", copy=True)
    amount_total = fields.Monetary(
        compute="_compute_amount_total", store=True, currency_field="currency_id", tracking=True
    )
    currency_id = fields.Many2one(
        "res.currency", required=True, default=lambda self: self.env.company.currency_id
    )
    line_revision = fields.Integer(default=0, copy=False, readonly=True)
    state = fields.Selection(
        [("draft", "Draft"), ("rented", "Rented"), ("paid", "Paid"),
         ("returned", "Returned"), ("cancelled", "Cancelled")],
        required=True, default="draft", tracking=True, index=True, group_expand=True,
    )
    is_overdue = fields.Boolean(compute="_compute_is_overdue", store=True, index=True)
    payment_ids = fields.One2many(
        "tool.rental.payment",
        "order_id",
        string="Payments",
        readonly=True,
        groups="tool_rental.group_tool_rental_manager",
    )

    _rental_name_unique = models.Constraint(
        "unique(name)", "Rental reference must be unique."
    )

    def _lock_workflow_rows(self):
        """Serialize state and line operations per contract and refresh cached values."""
        if not self:
            return
        order_ids = sorted(self.ids)
        self.flush_recordset()
        line_model = self.env["tool.rental.order.line"]
        line_fields = [
            "order_id", "order_state", "line_type", "item_id", "description", "days",
            "price_per_day", "currency_id", "subtotal",
        ]
        self.env.cr.execute(
            "SELECT id FROM tool_rental_order_line WHERE order_id = ANY(%s) ORDER BY id",
            [order_ids],
        )
        cached_line_ids = [row[0] for row in self.env.cr.fetchall()]
        cached_lines = line_model.browse(cached_line_ids)
        cached_lines.flush_recordset(line_fields)
        self.env.cr.execute(
            "SELECT id FROM tool_rental_order WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
            [order_ids],
        )
        self.invalidate_recordset([
            "state", "line_ids", "partner_id", "user_id", "date_issue",
            "planned_return_date", "actual_return_date", "currency_id", "is_overdue", "line_revision",
        ], flush=False)
        # Invalidating the One2many only refreshes its IDs, not fields already cached
        # on those child records. Refresh them too before workflow decisions read lines.
        self.env.cr.execute(
            "SELECT id FROM tool_rental_order_line WHERE order_id = ANY(%s) ORDER BY id",
            [order_ids],
        )
        line_ids = [row[0] for row in self.env.cr.fetchall()]
        line_model.browse(line_ids).invalidate_recordset([
            *line_fields,
        ], flush=False)

    def _touch_line_revision(self):
        order_ids = sorted(self.ids)
        if not order_ids:
            return
        # A child-line write must bump the parent row version too. Under PostgreSQL
        # REPEATABLE READ, this makes a stale concurrent FOR UPDATE retry its transaction.
        self.env.cr.execute(
            "UPDATE tool_rental_order SET line_revision = line_revision + 1 WHERE id = ANY(%s)",
            [order_ids],
        )
        self.env["tool.rental.order"].invalidate_model(["line_revision"])

    def _check_rental_access(self, operation):
        if not self.env.su and not self.env.user.has_group("tool_rental.group_tool_rental_user"):
            raise AccessError(_("Only rental users or managers can operate on contracts."))
        self.check_access(operation)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("state", "draft") != "draft":
                raise UserError(_("Rental contracts must be created in draft state."))
            if vals.get("actual_return_date"):
                raise UserError(_("Actual return date can only be set by the Return wizard."))
            vals["name"] = self.env["ir.sequence"].next_by_code("tool.rental.order")
            if not vals["name"]:
                raise UserError(_("Rental contract sequence is not configured."))
        return super().create(vals_list)

    def write(self, vals):
        serialized_fields = {
            "state", "line_ids", "partner_id", "user_id", "date_issue",
            "planned_return_date", "actual_return_date", "currency_id", "is_overdue",
        }
        if serialized_fields.intersection(vals):
            self._lock_workflow_rows()
        if "name" in vals and any(order.name != vals["name"] for order in self):
            raise UserError(_("Rental contract number cannot be changed."))
        if "amount_total" in vals:
            raise UserError(_("Contract total is computed from its lines."))
        if "is_overdue" in vals and not (
            self.env.su and self.env.context.get("tool_rental_overdue_cron")
        ):
            raise UserError(_("Overdue status is managed by the scheduled action."))
        if "actual_return_date" in vals and not (
            self.env.su
            and self.env.context.get("tool_rental_return_wizard")
            and set(vals).issubset({"actual_return_date", "state"})
            and all(order.state == "paid" for order in self)
        ):
            raise UserError(_("Actual return date can only be set by the Return wizard."))

        protected_fields = {
            "partner_id", "user_id", "date_issue", "planned_return_date", "currency_id",
        }
        if protected_fields.intersection(vals) and any(order.state != "draft" for order in self):
            raise UserError(_("Contract details cannot be changed after issue."))

        if "line_ids" in vals:
            for order in self:
                if order.state == "draft":
                    continue
                if not (self.env.su and self.env.context.get("tool_rental_return_wizard")
                        and order.state == "paid" and set(vals) == {"line_ids"}):
                    raise UserError(_("Rental lines can be changed only in draft contracts."))
        target_state = vals.get("state")
        if target_state:
            allowed = {
                "draft": {"rented", "cancelled"},
                "rented": {"paid"},
                "paid": {"returned"},
                "returned": set(),
                "cancelled": set(),
            }
            for order in self:
                if target_state == order.state:
                    continue
                if target_state not in allowed.get(order.state, set()):
                    raise UserError(_("Invalid rental status transition: %(old)s → %(new)s", old=order.state, new=target_state))
                if target_state == "rented" and not (
                    self.env.su and self.env.context.get("tool_rental_rent_action")
                ):
                    raise UserError(_("Use the Issue action to rent tools."))
                if target_state == "paid" and not (
                    self.env.su and self.env.context.get("tool_rental_verified_payment")
                ):
                    raise UserError(_("A contract can be marked paid only by a verified payment webhook."))
                if target_state == "returned" and not (
                    self.env.su and self.env.context.get("tool_rental_return_wizard")
                ):
                    raise UserError(_("Use the Return wizard to complete a return."))
                if target_state == "cancelled" and not (
                    self.env.su and self.env.context.get("tool_rental_manager_cancel")
                ):
                    raise UserError(_("Only rental managers can cancel contracts."))
        result = super().write(vals)
        if target_state in ("returned", "cancelled"):
            feedback = _("Rental returned.") if target_state == "returned" else _("Rental cancelled.")
            self._close_overdue_activities(feedback)
        return result

    def copy(self, default=None):
        self.ensure_one()
        default = dict(default or {})
        # Duplicated contracts are new drafts. Tool lines are copied, while
        # return dates and generated late-penalty lines belong to the source.
        default.update({
            "state": "draft",
            "actual_return_date": False,
            "line_ids": [Command.create({
                "line_type": "tool",
                "item_id": line.item_id.id,
                "description": line.description,
                "days": line.days,
                "price_per_day": line.price_per_day,
            }) for line in self.line_ids if line.line_type == "tool"],
        })
        return super().copy(default)

    def _close_overdue_activities(self, feedback):
        overdue_type = self.env.ref("tool_rental.mail_activity_type_overdue_rental")
        for order in self:
            overdue_activities = order.sudo().activity_ids.filtered(
                lambda activity, activity_type=overdue_type: activity.activity_type_id == activity_type
            )
            if overdue_activities:
                overdue_activities.action_feedback(feedback=feedback)

    @api.depends("line_ids.subtotal")
    def _compute_amount_total(self):
        for order in self:
            order.amount_total = sum(order.line_ids.mapped("subtotal"))

    @api.depends("planned_return_date", "state")
    def _compute_is_overdue(self):
        today = fields.Date.context_today(self)
        for order in self:
            order.is_overdue = order.state in ("rented", "paid") and bool(
                order.planned_return_date and order.planned_return_date < today
            )

    @api.constrains("date_issue", "planned_return_date", "actual_return_date")
    def _check_dates(self):
        for order in self:
            if order.date_issue and order.planned_return_date and order.planned_return_date < order.date_issue:
                raise ValidationError(_("Planned return date cannot be before issue date."))
            if order.date_issue and order.actual_return_date and order.actual_return_date < order.date_issue:
                raise ValidationError(_("Actual return date cannot be before issue date."))

    @api.constrains("currency_id", "line_ids")
    def _check_item_currency(self):
        for order in self:
            mismatched = order.line_ids.filtered(
                lambda line, order_currency=order.currency_id: line.line_type == "tool"
                and line.item_id
                and line.item_id.currency_id != order_currency
            )
            if mismatched:
                raise ValidationError(_(
                    "Every rented tool must use the contract currency (%s).",
                    order.currency_id.name,
                ))

    def action_rent(self):
        if not self.env.su and not self.env.user.has_group("tool_rental.group_tool_rental_user"):
            raise AccessError(_("Only rental users or managers can issue contracts."))
        # Public object methods can be invoked directly over RPC; explicitly apply
        # both model ACLs and record rules before locking or elevating privileges.
        self.check_access("write")
        # Lock the parent before reading lines; line edits use the same lock.
        self._lock_workflow_rows()
        for order in self:
            if order.state != "draft":
                raise UserError(_("Only draft contracts can be issued."))
            if not order.line_ids.filtered(lambda line: line.item_id and line.line_type == "tool"):
                raise UserError(_("Add at least one tool before issuing the contract."))
        item_ids = sorted(set(self.mapped("line_ids.item_id").ids))
        item_owners = {}
        for line in self.env["tool.rental.order.line"].search([
            ("order_id", "in", self.ids), ("line_type", "=", "tool"), ("item_id", "!=", False),
        ]):
            previous_owner = item_owners.setdefault(line.item_id.id, line.order_id.id)
            if previous_owner != line.order_id.id:
                raise UserError(_("The same tool cannot be issued by two selected contracts."))
        if item_ids:
            # Updating the item row is essential under REPEATABLE READ: row locks
            # alone do not refresh a waiting transaction's snapshot. The update
            # makes concurrent issuers serialize or receive a retryable failure.
            _lock_issue_item_rows(self.env.cr, item_ids)
            self.env["tool.rental.item"].invalidate_model(["issue_lock_version", "active"])
            inactive_items = self.env["tool.rental.item"].sudo().browse(item_ids).filtered(
                lambda item: not item.active
            )
            if inactive_items:
                raise UserError(_(
                    "Archived tools cannot be issued: %s",
                    ", ".join(inactive_items.mapped("name")),
                ))
        # Record rules hide other users' lines; availability must be checked globally.
        occupied = self.env["tool.rental.order.line"].sudo().search([
            ("item_id", "in", item_ids), ("order_id.state", "in", ("rented", "paid")),
            ("order_id", "not in", self.ids),
        ])
        if occupied:
            names = ", ".join(occupied.mapped("item_id.name"))
            raise UserError(_("These tools are already rented: %s", names))
        # Elevate only the final transition after validating draft status and locking/checking every item.
        self.sudo().with_context(tool_rental_rent_action=True).write({"state": "rented"})
        return True

    def action_open_return_wizard(self):
        self.ensure_one()
        self._check_rental_access("write")
        if self.state != "paid":
            raise UserError(_("Only paid contracts can be returned."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Return Rental"),
            "res_model": "tool.rental.return.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_order_id": self.id},
        }

    def action_cancel(self):
        if not self.env.su and not self.env.user.has_group("tool_rental.group_tool_rental_manager"):
            raise AccessError(_("Only rental managers can cancel contracts."))
        self.check_access("write")
        self._lock_workflow_rows()
        for order in self:
            if order.state != "draft":
                raise UserError(_("Only draft contracts can be cancelled."))
        self.sudo().with_context(tool_rental_manager_cancel=True).write({"state": "cancelled"})
        return True

    def unlink(self):
        self._lock_workflow_rows()
        if any(order.state != "draft" for order in self):
            raise UserError(_("Only draft contracts can be deleted."))
        return super().unlink()

    @api.model
    def _cron_mark_overdue(self):
        today = fields.Date.context_today(self)
        overdue_type = self.env.ref("tool_rental.mail_activity_type_overdue_rental")
        notified_groups = self.env["mail.activity"].sudo()._read_group(
            [("res_model", "=", self._name), ("activity_type_id", "=", overdue_type.id)],
            ["res_id"],
            [],
        )
        notified_ids = [res_id for res_id, in notified_groups if res_id]
        orders = self.sudo().search([
            ("planned_return_date", "<", today),
            ("state", "in", ("rented", "paid")),
            "|",
            ("is_overdue", "=", False),
            ("id", "not in", notified_ids),
        ])
        if not orders:
            return True
        orders._lock_workflow_rows()
        orders = orders.filtered(lambda order: order.state in ("rented", "paid"))
        to_mark = orders.filtered(lambda order: not order.is_overdue)
        if to_mark:
            to_mark.with_context(tool_rental_overdue_cron=True).write({"is_overdue": True})
        for order in orders:
            existing_activity = order.activity_ids.filtered(
                lambda activity, activity_type=overdue_type: activity.activity_type_id == activity_type
            )
            if not existing_activity:
                order.activity_schedule(
                    "tool_rental.mail_activity_type_overdue_rental",
                    user_id=order.user_id.id,
                    note=_("Contract %s was due on %s.", order.name, order.planned_return_date),
                )
        return True


class ToolRentalOrderLine(models.Model):
    _name = "tool.rental.order.line"
    _description = "Tool Rental Contract Line"

    order_id = fields.Many2one("tool.rental.order", required=True, ondelete="cascade", index=True)
    order_state = fields.Selection(related="order_id.state", store=True, readonly=True, index=True)
    line_type = fields.Selection([("tool", "Tool"), ("penalty", "Late penalty")], default="tool", required=True)
    item_id = fields.Many2one("tool.rental.item", ondelete="restrict", index=True)
    description = fields.Char(required=True)
    days = fields.Integer(default=1, required=True)
    price_per_day = fields.Monetary(required=True, currency_field="currency_id")
    currency_id = fields.Many2one(related="order_id.currency_id", store=True, readonly=True)
    subtotal = fields.Monetary(compute="_compute_subtotal", store=True, currency_field="currency_id")

    def init(self):
        super().init()
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS tool_rental_order_line_active_item_uniq "
            "ON tool_rental_order_line (item_id) "
            "WHERE line_type = 'tool' AND order_state IN ('rented', 'paid')"
        )

    def _history_value(self, field_name):
        self.ensure_one()
        if field_name == "item_id":
            return self.item_id.display_name if self.item_id else _("No tool")
        return str(self[field_name])

    def _post_history_message(self, title, details):
        self.ensure_one()
        self.order_id.message_post(body=Markup("<p><strong>%s</strong> %s</p>") % (
            escape(title), escape(details),
        ))

    def _history_summary(self):
        self.ensure_one()
        if self.line_type == "penalty":
            return _(
                "Penalty: %(description)s; days: %(days)s; daily rate: %(rate)s",
                description=self.description,
                days=self.days,
                rate=self.price_per_day,
            )
        return _(
            "Tool: %(tool)s; description: %(description)s; days: %(days)s; daily rate: %(rate)s",
            tool=self._history_value("item_id"),
            description=self.description,
            days=self.days,
            rate=self.price_per_day,
        )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("line_type", "tool") != "tool" or not vals.get("item_id"):
                continue
            item = self.env["tool.rental.item"].sudo().browse(vals["item_id"])
            if item.exists() and not item.active:
                raise ValidationError(_("Archived tools cannot be added to a rental contract."))
            if "description" not in vals:
                vals["description"] = item.name
            if "price_per_day" not in vals:
                vals["price_per_day"] = item.daily_rate
        order_ids = sorted({vals["order_id"] for vals in vals_list if vals.get("order_id")})
        orders = self.env["tool.rental.order"].browse(order_ids)
        orders._lock_workflow_rows()
        for vals in vals_list:
            order = self.env["tool.rental.order"].browse(vals.get("order_id"))
            is_return_wizard_penalty = (
                order.state == "paid"
                and vals.get("line_type") == "penalty"
                and self.env.su
                and self.env.context.get("tool_rental_return_wizard")
            )
            if vals.get("line_type", "tool") == "penalty" and not is_return_wizard_penalty:
                raise UserError(_("Penalty lines can only be added by the Return wizard."))
            if order.state == "draft":
                continue
            if not is_return_wizard_penalty:
                raise UserError(_("Rental lines can be added only to draft contracts."))
        lines = super().create(vals_list)
        lines.mapped("order_id").sudo()._touch_line_revision()
        for line in lines:
            line._post_history_message(_("Rental line added."), line._history_summary())
        return lines

    def write(self, vals):
        vals = dict(vals)
        order_ids = set(self.mapped("order_id").ids)
        if vals.get("order_id"):
            order_ids.add(vals["order_id"])
        orders = self.env["tool.rental.order"].browse(sorted(order_ids))
        orders._lock_workflow_rows()
        self.invalidate_recordset(["order_id", "item_id", "line_type"])
        if vals.get("item_id"):
            item = self.env["tool.rental.item"].sudo().browse(vals["item_id"])
            if item.exists() and not item.active:
                raise ValidationError(_("Archived tools cannot be added to a rental contract."))
            if "description" not in vals or "price_per_day" not in vals:
                changed_lines = self.filtered(lambda line: line.item_id.id != vals["item_id"])
                if changed_lines and len(changed_lines) < len(self):
                    return (self - changed_lines).write(vals) and changed_lines.write(vals)
                if changed_lines:
                    # Match the UI onchange for RPC/import writes when the caller
                    # did not supply custom description or agreed rate values.
                    vals.setdefault("description", item.name)
                    vals.setdefault("price_per_day", item.daily_rate)
        tracked_fields = ("item_id", "description", "days", "price_per_day")
        old_values = {
            line.id: {field_name: line._history_value(field_name) for field_name in tracked_fields}
            for line in self
        }
        if vals.get("line_type") == "penalty":
            raise UserError(_("Penalty lines can only be added by the Return wizard."))
        if any(line.order_id.state != "draft" for line in self):
            raise UserError(_("Rental lines can be changed only in draft contracts."))
        if vals.get("order_id") and orders.filtered(lambda order: order.id == vals["order_id"]).state != "draft":
            raise UserError(_("Rental lines can be moved only between draft contracts."))
        result = super().write(vals)
        orders.sudo()._touch_line_revision()
        field_labels = {
            "item_id": _("Tool"),
            "description": _("Description"),
            "days": _("Days"),
            "price_per_day": _("Price Per Day"),
        }
        for line in self:
            changes = []
            for field_name in tracked_fields:
                old_value = old_values[line.id][field_name]
                new_value = line._history_value(field_name)
                if old_value != new_value:
                    changes.append(_(
                        "%(field)s: %(old)s → %(new)s",
                        field=field_labels[field_name], old=old_value, new=new_value,
                    ))
            if changes:
                line._post_history_message(_("Rental line updated."), "; ".join(changes))
        return result

    def unlink(self):
        order_ids = self.mapped("order_id").ids
        orders = self.env["tool.rental.order"].sudo().browse(order_ids)
        orders._lock_workflow_rows()
        self.invalidate_recordset(["order_id"])
        if any(line.order_id.state != "draft" for line in self):
            raise UserError(_("Rental lines can be deleted only from draft contracts."))
        removed_lines = [(line.order_id, line._history_summary()) for line in self]
        result = super().unlink()
        orders._touch_line_revision()
        for order, details in removed_lines:
            order.message_post(body=Markup("<p><strong>%s</strong> %s</p>") % (
                escape(_("Rental line removed.")), escape(details),
            ))
        return result

    @api.depends("days", "price_per_day")
    def _compute_subtotal(self):
        for line in self:
            line.subtotal = line.days * line.price_per_day

    @api.constrains("days", "price_per_day", "line_type", "item_id")
    def _check_line(self):
        for line in self:
            if line.days <= 0 or line.price_per_day < 0:
                raise ValidationError(_("Days must be positive and rate cannot be negative."))
            if line.line_type == "tool" and not line.item_id:
                raise ValidationError(_("A tool line must select an item."))
            if line.line_type == "penalty" and line.item_id:
                raise ValidationError(_("A penalty line cannot reference an item."))

    @api.constrains("order_id", "item_id", "line_type")
    def _check_duplicate_tool(self):
        for line in self.filtered(lambda rec: rec.item_id and rec.line_type == "tool"):
            duplicate = self.search_count([
                ("id", "!=", line.id), ("order_id", "=", line.order_id.id),
                ("item_id", "=", line.item_id.id), ("line_type", "=", "tool"),
            ])
            if duplicate:
                raise ValidationError(_("A tool can appear only once on a rental contract."))

    @api.constrains("order_id", "item_id", "line_type")
    def _check_item_currency(self):
        for line in self.filtered(lambda rec: rec.line_type == "tool" and rec.item_id):
            if line.item_id.currency_id != line.order_id.currency_id:
                raise ValidationError(_(
                    "Tool %(tool)s uses %(item_currency)s, but the contract uses %(order_currency)s.",
                    tool=line.item_id.display_name,
                    item_currency=line.item_id.currency_id.name,
                    order_currency=line.order_id.currency_id.name,
                ))

    @api.onchange("item_id")
    def _onchange_item_id(self):
        for line in self:
            if line.item_id:
                line.description = line.item_id.name
                line.price_per_day = line.item_id.daily_rate

