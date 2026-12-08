from datetime import timedelta


def post_init_hook(env):
    """Advance sample contracts through the workflow after demo data is loaded."""
    def demo_record(xmlid):
        return env.ref("tool_rental.%s" % xmlid, raise_if_not_found=False)

    def issue(order):
        if order and order.state == "draft":
            order.action_rent()

    def mark_paid(order, transaction_id):
        if not order:
            return
        issue(order)
        if order.state != "rented":
            return
        payments = env["tool.rental.payment"].sudo()
        if not payments.search_count([("transaction_id", "=", transaction_id)]):
            payments.create({
                "transaction_id": transaction_id,
                "order_id": order.id,
                "amount": order.amount_total,
                "currency_id": order.currency_id.id,
            })
        order.sudo().with_context(tool_rental_verified_payment=True).write({"state": "paid"})
        order.message_post(body="Demo payment recorded (transaction %s)." % transaction_id)

    def return_order(order, actual_return_date, transaction_id):
        if not order:
            return
        mark_paid(order, transaction_id)
        if order.state != "paid":
            return
        wizard = env["tool.rental.return.wizard"].create({
            "order_id": order.id,
            "actual_return_date": actual_return_date,
        })
        wizard.action_apply()

    issue(demo_record("order_demo_rented"))
    mark_paid(demo_record("order_demo_paid"), "demo-payment-0003")

    on_time_return = demo_record("order_demo_returned")
    if on_time_return:
        return_order(on_time_return, on_time_return.planned_return_date, "demo-payment-0004")

    late_return = demo_record("order_demo_late_returned")
    if late_return:
        return_order(
            late_return,
            late_return.planned_return_date + timedelta(days=2),
            "demo-payment-0005",
        )

    cancelled = demo_record("order_demo_cancelled")
    if cancelled and cancelled.state == "draft":
        cancelled.with_user(env.ref("base.user_admin")).action_cancel()

    overdue = demo_record("order_demo_overdue")
    if overdue:
        issue(overdue)
        overdue_type = env.ref("tool_rental.mail_activity_type_overdue_rental")
        overdue_activities = overdue.activity_ids.filtered(
            lambda activity: activity.activity_type_id == overdue_type
        )
        if overdue.state in ("rented", "paid") and overdue.is_overdue and not overdue_activities:
            overdue.activity_schedule(
                "tool_rental.mail_activity_type_overdue_rental",
                user_id=overdue.user_id.id,
                note="Contract %s was due on %s." % (overdue.name, overdue.planned_return_date),
            )
