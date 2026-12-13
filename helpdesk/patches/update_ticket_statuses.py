import frappe

from helpdesk.setup.install import add_default_status


def execute():
    add_default_status()

    if frappe.db.get_single_value("HD Settings", "auto_update_status"):
        frappe.db.set_single_value("HD Settings", "update_status_to", "Replied")

    frappe.db.set_single_value("HD Settings", "default_ticket_status", "Open")
    frappe.db.set_single_value("HD Settings", "ticket_reopen_status", "Open")
    if frappe.db.get_single_value("HD Settings", "auto_close_tickets"):
        frappe.db.set_single_value("HD Settings", "auto_close_status", "Replied")

    for doctype in (
        "HD Pause Service Level Agreement On Status",
        "HD Service Level Agreement Fulfilled On Status",
    ):
        if frappe.db.table_exists(doctype):
            frappe.db.delete(doctype)
