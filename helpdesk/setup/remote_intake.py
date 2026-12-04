import frappe
from frappe import _
from frappe.permissions import rights, setup_custom_perms

SERVICE_ROLE = "HD Remote Intake"
SERVICE_USER = "remote-intake@helpdesk.local"
SERVICE_PERMISSIONS = {
    "HD Ticket": ("create", "read", "write"),
    "HD Customer": ("read",),
    "HD Project": ("read", "select"),
    "HD Ticket Type": ("read",),
    "Communication": ("create",),
    "Contact": ("read", "create", "write"),
}


def service_user_is_enabled() -> bool:
    account = frappe.db.get_value(
        "User", SERVICE_USER, ["enabled", "user_type", "api_key"], as_dict=True
    )
    return bool(
        account
        and account.enabled
        and account.user_type == "System User"
        and not account.api_key
        and frappe.db.get_all(
            "Has Role",
            filters={"parenttype": "User", "parent": SERVICE_USER},
            pluck="role",
        )
        == [SERVICE_ROLE]
    )


def ensure_remote_intake_identity() -> None:
    if not frappe.db.exists("Role", SERVICE_ROLE):
        # Frappe derives System User from a desk-access role.
        frappe.get_doc(
            {"doctype": "Role", "role_name": SERVICE_ROLE, "desk_access": 1}
        ).insert()

    for doctype, permissions in SERVICE_PERMISSIONS.items():
        filters = {
            "parent": doctype,
            "role": SERVICE_ROLE,
            "permlevel": 0,
            "if_owner": 0,
        }
        # Custom DocPerm defaults read and export to enabled.
        grants = {right: int(right in permissions) for right in rights}
        existing = frappe.db.get_value(
            "Custom DocPerm", filters, ["name", *rights], as_dict=True
        )
        if not existing:
            setup_custom_perms(doctype)
            frappe.get_doc(
                {
                    "doctype": "Custom DocPerm",
                    "parenttype": "DocType",
                    "parentfield": "permissions",
                    **filters,
                    **grants,
                }
            ).insert()
        elif any(existing[right] != value for right, value in grants.items()):
            frappe.get_doc("Custom DocPerm", existing.name).update(grants).save()

    if not frappe.db.exists("User", SERVICE_USER):
        frappe.get_doc(
            {
                "doctype": "User",
                "email": SERVICE_USER,
                "first_name": "Helpdesk Remote Intake",
                "enabled": 1,
                "user_type": "System User",
                "send_welcome_email": 0,
                "roles": [{"role": SERVICE_ROLE}],
            }
        ).insert()
    if not service_user_is_enabled():
        frappe.throw(_("The Helpdesk remote intake service account is unavailable."))


def prevent_service_login(login_manager) -> None:
    if login_manager.user == SERVICE_USER:
        raise frappe.AuthenticationError


def validate_service_role(user, method=None) -> None:
    if user.name != SERVICE_USER and any(
        row.role == SERVICE_ROLE for row in user.roles
    ):
        frappe.throw(
            _("The HD Remote Intake role is reserved for the service account.")
        )
