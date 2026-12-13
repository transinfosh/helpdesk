import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from helpdesk.setup.remote_intake import SERVICE_USER

TOKEN_FIELDS = (
    "intake_token_hash",
    "intake_token_prefix",
    "intake_token_created_on",
    "intake_token_generation",
)


class HDProject(Document):
    @staticmethod
    def default_list_data():
        columns = [
            {
                "label": _("Project Name"),
                "key": "title",
                "type": "Data",
                "width": "16rem",
            },
            {
                "label": _("Customer"),
                "key": "customer",
                "type": "Link",
                "width": "14rem",
            },
            {"label": _("Enabled"), "key": "enabled", "type": "Check", "width": "7rem"},
            {
                "label": _("Default"),
                "key": "is_default",
                "type": "Check",
                "width": "7rem",
            },
            {
                "label": _("Last Modified"),
                "key": "modified",
                "type": "Datetime",
                "width": "9rem",
            },
        ]
        return {"columns": columns, "rows": [column["key"] for column in columns]}

    def before_insert(self):
        self.protect_intake_token()

    def validate(self):
        self.protect_intake_token()
        self.validate_project_settings()

    def protect_intake_token(self):
        if self.flags.get("_updating_intake_token") is True:
            return
        previous = self.get_doc_before_save()
        for field in TOKEN_FIELDS:
            self.set(field, previous.get(field) if previous else None)
        self.intake_token_generation = cint(self.intake_token_generation)

    def validate_project_settings(self):
        self.title = (self.title or "").strip()
        if not self.title:
            frappe.throw(_("Enter a project name."))
        if not self.is_new() and self.has_value_changed("customer"):
            frappe.throw(_("The project customer cannot be changed."))
        default = cint(self.is_default)
        if default and not cint(self.enabled):
            frappe.throw(_("A default project must be enabled."))
        frappe.db.get_value("HD Customer", self.customer, "name", for_update=True)
        title_column = (
            "lower(title)" if frappe.db.db_type == "postgres" else "normalized_title"
        )
        if frappe.db.sql(
            f"""select name from `tabHD Project`
            where customer = %s and {title_column} = lower(%s) and name != %s
            for update""",
            (self.customer, self.title, self.name),
        ):
            frappe.throw(_("This customer already has a project with that name."))
        if default:
            frappe.db.set_value(
                "HD Project",
                {"customer": self.customer, "is_default": 1, "name": ["!=", self.name]},
                "is_default",
                0,
            )

    def show_unique_validation_message(self, error):
        # PostgreSQL snapshots can predate the transaction that held the customer lock.
        key = (
            error.diag.constraint_name
            if frappe.db.db_type == "postgres"
            else str(error.args[-1]).rsplit("'", 2)[-2]
        )
        if key == "hd_project_customer_title":
            frappe.throw(
                _("This customer already has a project with that name."),
                frappe.UniqueValidationError,
            )
        if key == "hd_project_customer_default":
            frappe.throw(
                _("The default project changed. Reload and try again."),
                frappe.UniqueValidationError,
            )
        super().show_unique_validation_message(error)


def permission_query(user=None):
    if (user or frappe.session.user) == SERVICE_USER:
        project = frappe.flags.remote_intake_project
        return f"`tabHD Project`.name = {frappe.db.escape(project)}" if project else "1=0"
    return ""


def has_permission(doc, user=None, ptype=None):
    return (user or frappe.session.user) != SERVICE_USER or (
        doc.name == frappe.flags.remote_intake_project
        and doc.customer == frappe.flags.remote_intake_customer
    )


def on_doctype_update():
    if frappe.db.db_type == "postgres":
        frappe.db.sql_ddl(
            'CREATE UNIQUE INDEX IF NOT EXISTS hd_project_customer_title ON "tabHD Project" (customer, lower(title))'
        )
        frappe.db.sql_ddl(
            'CREATE UNIQUE INDEX IF NOT EXISTS hd_project_customer_default ON "tabHD Project" (customer) WHERE is_default = 1'
        )
        frappe.db.sql_ddl(
            """CREATE UNIQUE INDEX IF NOT EXISTS hd_project_intake_token
            ON "tabHD Project" (intake_token_hash)
            WHERE intake_token_hash IS NOT NULL AND intake_token_hash != ''"""
        )
    else:
        frappe.db.sql_ddl(
            """ALTER TABLE `tabHD Project`
            ADD COLUMN IF NOT EXISTS normalized_title varchar(140) COLLATE utf8mb4_bin
                GENERATED ALWAYS AS (lower(title)) STORED,
            ADD COLUMN IF NOT EXISTS default_customer varchar(140)
                GENERATED ALWAYS AS (CASE WHEN is_default = 1 THEN customer END) STORED,
            ADD UNIQUE INDEX IF NOT EXISTS hd_project_customer_title (customer, normalized_title),
            ADD UNIQUE INDEX IF NOT EXISTS hd_project_customer_default (default_customer),
            ADD UNIQUE INDEX IF NOT EXISTS hd_project_intake_token (intake_token_hash)"""
        )
