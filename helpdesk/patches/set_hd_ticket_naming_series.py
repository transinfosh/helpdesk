import frappe
from frappe.query_builder.functions import Function, Max
from pypika.functions import Cast


def execute():
    alter_hd_ticket_name_column()

    max_id = get_largest_hd_ticket_id()

    if not max_id:
        return

    update_series_counter(max_id)


def alter_hd_ticket_name_column():
    current_type = frappe.db.get_column_type("HD Ticket", "name").lower()
    if not current_type.startswith(("varchar", "character varying")):
        frappe.db.change_column_type("HD Ticket", "name", "VARCHAR(140)")


def get_largest_hd_ticket_id():
    ticket = frappe.qb.DocType("HD Ticket")
    if frappe.db.db_type == "postgres":
        # Only numeric ticket names contribute to the naming series.
        number = Function("SUBSTRING", ticket.name, r"^[0-9]+$")
        ticket_id = Cast(number, "BIGINT")
    else:
        ticket_id = Cast(ticket.name, "UNSIGNED")
    return frappe.qb.from_(ticket).select(Max(ticket_id)).run(pluck=True)[0]


def update_series_counter(max_id):
    series = frappe.qb.DocType("Series")
    current = (
        frappe.qb.from_(series)
        .select(series.current)
        .where(series.name == "")
        .for_update()
        .run(pluck=True)
    )
    if not current:
        frappe.qb.into(series).columns(series.name, series.current).insert(
            "", max_id
        ).run()
    elif current[0] is None or max_id > current[0]:
        frappe.qb.update(series).set(series.current, max_id).where(
            series.name == ""
        ).run()
