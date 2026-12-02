import frappe
from frappe.query_builder.functions import Max

DOCTYPES = [
    "HD Preset Filter Item",
    "HD Team Item",
    "HD Team Member",
    "HD Ticket",
    "HD Ticket Custom Field Item",
]
MODULE = "Helpdesk"
SEQ_SUFFIX = "_id_seq"


def execute():
    modify_table()
    create_sequence()


def modify_table():
    for doctype in DOCTYPES:
        if not frappe.db.table_exists(doctype):
            continue
        if frappe.db.db_type == "postgres":
            frappe.db.change_column_type(doctype, "name", "BIGINT", use_cast=True)
        else:
            frappe.db.change_column_type(doctype, "name", "BIGINT(20)")
        frappe.reload_doc(MODULE, "DocType", doctype)


def create_sequence():
    for doctype in DOCTYPES:
        if not frappe.db.table_exists(doctype):
            continue
        sequence_name = frappe.scrub(doctype + SEQ_SUFFIX)
        frappe.db.sql_ddl(f"DROP SEQUENCE IF EXISTS {sequence_name}")
        start_value = sequence_start(doctype)
        frappe.db.create_sequence(
            doctype, check_not_exists=False, start_value=start_value
        )


def sequence_start(doctype: str):
    table = frappe.qb.DocType(doctype)
    last_id = frappe.qb.from_(table).select(Max(table.name)).run(pluck=True)[0]
    return int(last_id or 0) + 1
