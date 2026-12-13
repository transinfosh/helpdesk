import hashlib
import json
import re

import frappe
from frappe import _

from helpdesk.setup.remote_intake import SERVICE_USER, service_user_is_enabled

INTAKE_HEADER = "X-Helpdesk-Intake-Token"
INTAKE_RPC_PREFIX = "/api/method/helpdesk.api.remote_intake."
INTAKE_RPC_METHODS = {
    "get_intake_metadata": "GET",
    "upload_attachment": "POST",
    "submit_ticket": "POST",
    "list_my_tickets": "GET",
    "get_ticket_detail": "GET",
    "create_ticket_portal_link": "POST",
}

ALLOWED_PATHS = [
    "/api/method/ping",
    "/api/method/login",
    "/api/method/logout",
    "/api/method/frappe.core.doctype.user.user.sign_up",
    "/api/method/frappe.core.doctype.user.user.verify_password",
    "/api/method/frappe.core.doctype.user.user.test_password_strength",
    "/api/method/frappe.core.doctype.communication.email.mark_email_as_seen",
    "/api/method/frappe.realtime.get_user_info",
    "/api/method/frappe.realtime.can_subscribe_doc",
    "/api/method/frappe.realtime.can_subscribe_doctype",
    "/api/method/frappe.realtime.has_permission",
    "/api/method/frappe.integrations.oauth2.authorize",
    "/api/method/frappe.integrations.oauth2.approve",
    "/api/method/frappe.integrations.oauth2.get_token",
    "/api/method/frappe.www.login.login_via_google",
    "/api/method/frappe.www.login.login_via_github",
    "/api/method/frappe.www.login.login_via_facebook",
    "/api/method/frappe.www.login.login_via_frappe",
    "/api/method/frappe.www.login.login_via_office365",
    "/api/method/frappe.www.login.login_via_salesforce",
    "/api/method/frappe.www.login.login_via_fairlogin",
    "/api/method/frappe.www.login.login_via_keycloak",
    "/api/method/frappe.www.login.send_login_link",
    "/api/method/frappe.www.login.login_via_token",
    "/api/method/frappe.www.login.login_via_key",
    "/api/method/frappe.www.login.custom",
    "/api/method/frappe.integrations.oauth2_logins.login_via_frappe",
    "/api/method/frappe.integrations.oauth2_logins.login_via_office365",
    "/api/method/frappe.integrations.oauth2_logins.login_via_salesforce",
    "/api/method/frappe.integrations.oauth2_logins.login_via_fairlogin",
    "/api/method/frappe.core.api.user_invitation.get_pending_invitations",
    "api/method/frappe.core.api.user_invitation.get_pending_invitations",
    "/api/method/frappe.integrations.oauth2.openid_profile",
    "/api/method/frappe.website.doctype.web_page_view.web_page_view.make_view_log",
    "/api/method/upload_file",
    "/api/method/frappe.search.web_search",
    "/api/method/frappe.email.queue.unsubscribe",
    "/api/method/frappe.website.doctype.web_form.web_form.accept",
    "/api/method/frappe.core.doctype.user.user.test_password_strength",
    "/api/method/frappe.core.doctype.user.user.update_password",
    "/api/method/frappe.utils.telemetry.pulse.client.is_enabled",
    "/api/method/frappe.client.get_value",
    "/api/method/frappe.client.get_count",
    "/api/method/frappe.client.get",
    "/api/method/frappe.client.insert",
    "/api/method/frappe.client.set_value",
    "/api/method/frappe.client.delete",
    "/api/method/frappe.client.get_list",
    "/api/method/frappe.client.rename_doc",
    "/api/method/frappe.onboarding.get_onboarding_status",
    "/api/method/frappe.utils.print_format.download_pdf",
    "/api/method/frappe.desk.search.search_link",
    "/api/method/frappe.core.doctype.communication.email.make",
    "/api/method/frappe.core.doctype.user.user.reset_password",
    "/api/method/frappe.desk.form.load.getdoctype",
    "/api/method/run_doc_method",
    "/api/method/frappe.desk.reportview.export_query",
    "/api/v2/mcp",
    "/api/method/frappe.integrations.oauth2.register_client",
    "/api/method/frappe.integrations.oauth2.introspect_token",
    "/api/method/frappe.integrations.oauth2.revoke_token",
    # the Studio portal at /help
    "/api/method/frappe.studio.doctype.studio_page.studio_page.get_page",
    "/api/method/frappe.translate.get_boot_translations",
    "/api/method/frappe.core.api.file.get_max_file_size",
    "/api/method/frappe.desk.form.activity.get_activity_timeline",
    "/api/method/frappe.desk.form.activity.get_more_email_activities",
    "/api/method/frappe.desk.form.activity.get_more_milestone_activities",
    "/api/method/frappe.core.doctype.user.user.get_timezones",
    # Flow server callback; arrives as Guest and checks its own secret
    "/api/method/frappe.flow.daemon.callback.callback",
]

WILDCARD_PATHS = [
    "/api/method/frappe.integrations.oauth2_logins.custom",
]


def authenticate():
    if INTAKE_HEADER in frappe.request.headers:
        authenticate_remote_intake()
        return
    if frappe.session.user == SERVICE_USER:
        raise frappe.AuthenticationError
    if not frappe.conf.get("block_endpoints"):
        return

    if frappe.form_dict.cmd:
        path = f"/api/method/{frappe.form_dict.cmd}"
    else:
        path = as_v1_method_path(frappe.request.path)
    path = path.removesuffix("/")
    user_type = frappe.db.get_value("User", frappe.session.user, "user_type")

    if user_type == "System User":
        return

    if not path.startswith("/api/"):
        return

    if path.startswith("/helpdesk") or path.startswith("/api/method/helpdesk."):
        return
    if path.startswith("/telephony") or path.startswith("/api/method/telephony."):
        return

    for p in WILDCARD_PATHS:
        if path.startswith(p):
            return

    if is_server_script_path(path):
        return

    if is_custom_app_endpoint(path):
        return

    if path in ALLOWED_PATHS:
        return
    frappe.throw(
        _("Access not allowed for this URL: {0}").format(path), frappe.PermissionError
    )


def authenticate_remote_intake() -> None:
    from frappe.core.doctype.server_script.server_script_utils import (
        get_server_script_map,
    )

    request = frappe.request
    token = request.headers[INTAKE_HEADER]
    endpoint = request.path.removeprefix(INTAKE_RPC_PREFIX)
    cmd = request.path.removeprefix("/api/method/")
    if (
        frappe.session.user != "Guest"
        or "Authorization" in request.headers
        or "Frappe-Authorization-Source" in request.headers
        or any(sid != "Guest" for sid in request.cookies.getlist("sid"))
        or any(sid != "Guest" for sid in request.form.getlist("sid"))
        or frappe.form_dict.get("sid", "Guest") != "Guest"
        or frappe.form_dict.get("cmd", cmd) != cmd
        or not request.path.startswith(INTAKE_RPC_PREFIX)
        or INTAKE_RPC_METHODS.get(endpoint) != request.method
        or not re.fullmatch(r"hdt_[A-Za-z0-9_-]{43}", token)
        or frappe.override_whitelisted_method(cmd) != cmd
        or cmd in get_server_script_map().get("_api", {})
    ):
        raise frappe.AuthenticationError

    project = frappe.db.get_value(
        "HD Project",
        {"intake_token_hash": hashlib.sha256(token.encode()).hexdigest(), "enabled": 1},
        ["name", "customer", "intake_token_generation"],
        as_dict=True,
    )
    if (
        not project
        or not frappe.db.exists("HD Customer", project.customer)
        or not service_user_is_enabled()
    ):
        raise frappe.AuthenticationError

    form_dict = frappe.local.form_dict
    frappe.set_user(SERVICE_USER)
    frappe.local.form_dict = form_dict
    frappe.flags.remote_intake_project = project.name
    frappe.flags.remote_intake_customer = project.customer
    frappe.flags.remote_intake_generation = project.intake_token_generation


def as_v1_method_path(path: str) -> str:
    """Read /api/v1|v2/method/<m> as /api/method/<m>, so frappectl's v2 calls get the same rules."""
    for prefix in ("/api/v1/method/", "/api/v2/method/"):
        if path.startswith(prefix):
            return "/api/method/" + path.removeprefix(prefix)
    return path


def is_server_script_path(path):
    endpoint = path.split("/api/method/")[-1]
    if frappe.db.exists(
        "Server Script", {"script_type": "API", "api_method": endpoint, "disabled": 0}
    ):
        return True
    return False


def is_custom_app_endpoint(path):
    allowed_custom_endpoints = frappe.conf.get("allowed_custom_endpoints", [])

    if isinstance(allowed_custom_endpoints, str):
        try:
            parsed = json.loads(allowed_custom_endpoints)
            allowed_custom_endpoints = (
                parsed if isinstance(parsed, list) else [allowed_custom_endpoints]
            )
        except Exception:
            allowed_custom_endpoints = [allowed_custom_endpoints]

    for endpoint in allowed_custom_endpoints:  # noqa: SIM110
        if endpoint in path:
            return True
    return False
