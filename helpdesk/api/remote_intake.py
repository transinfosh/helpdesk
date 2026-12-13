"""Remote feedback endpoints for dedicated customer-site credentials."""

import hashlib
import json
import re
import secrets
from email.utils import getaddresses
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import frappe
import nh3
from bs4 import BeautifulSoup
from frappe import STANDARD_USERS, _
from frappe.rate_limiter import rate_limit
from frappe.twofactor import should_run_2fa
from frappe.utils import cint, md_to_html, now_datetime, validate_email_address
from redis.exceptions import RedisError
from werkzeug.utils import redirect
from werkzeug.wrappers import Response

from helpdesk.api.feedback_attachment import (
    FILE_BYTES,
    FILE_LIMIT,
    IMAGE_FORMAT,
    TOTAL_FILE_BYTES,
    validate_attachment,
)
from helpdesk.setup.remote_intake import (
    SERVICE_USER,
    ensure_remote_intake_identity,
    service_user_is_enabled,
)
from helpdesk.utils import CUSTOMER_PORTAL_ROOT

ORIGIN = "remote-desk-widget"
UPLOAD_TTL_SECONDS = 60 * 60
PORTAL_LANDING = "/api/method/helpdesk.api.remote_intake.ticket_portal_login"
PORTAL_CONSUME = "/api/method/helpdesk.api.remote_intake.redeem_ticket_portal_link"
PORTAL_TOKEN_PATTERN = r"[A-Za-z0-9_-]{43}"
PORTAL_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
}
INTERNAL_ROLES = {
    "Agent",
    "Agent Manager",
    "Administrator",
    "Desk User",
    "System Manager",
}
TICKET_FIELDS = (
    "name",
    "status",
    "subject",
    "ticket_type",
    "project",
    "creation",
    "modified",
)
# Keep these elements in sync with the Desk feedback preview.
MARKDOWN_TAGS = {
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
    "blockquote", "pre", "code", "em", "strong", "del", "b", "i", "a",
    "table", "thead", "tbody", "tr", "th", "td",
}
DIAGNOSTIC_FIELDS = ("url", "route", "doctype", "docname", "viewport", "user_agent")
CONSOLE_DIAGNOSTIC_LIMITS = {"console_errors": 5, "console_warnings": 3}
CONSOLE_ENTRY_LIMIT = 160
CONSOLE_LINE_BREAK = re.compile(r"[\r\n\u2028\u2029]")
CONSOLE_URL = re.compile(r"(?:[\w+.-]+://|(?<!\w)/)[^\s<>\"'`]+")
CONSOLE_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")
CONSOLE_SECRET = re.compile(
    r"\b(?:bearer|basic|token)\s+[\w.+/=:~-]+"
    r"|\b(?:api[-_ ]?(?:key|secret)|access[-_ ]?token|refresh[-_ ]?token|csrf[-_ ]?token"
    r"|password|passwd|secret|token|session[-_ ]?id|sid)[\"']?\s*[:=]\s*"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;<>\]}]+)"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+",
    re.IGNORECASE,
)


@frappe.whitelist(methods=["POST"])
def generate_project_intake_token(project_name: str) -> dict:
    project = frappe.get_doc("HD Project", project_name, for_update=True)
    project.check_permission("write")
    if not project.enabled:
        frappe.throw(_("Enable the project before generating an intake token."))
    ensure_remote_intake_identity()

    token = f"hdt_{secrets.token_urlsafe(32)}"
    _write_project_token(project, token)
    frappe.local.response_headers["Cache-Control"] = "no-store"
    return {
        "token": token,
        "prefix": project.intake_token_prefix,
        "created_on": project.intake_token_created_on,
        "project": project.name,
        "title": project.title,
        "customer": project.customer,
    }


@frappe.whitelist(methods=["POST"])
def revoke_project_intake_token(project_name: str) -> None:
    project = frappe.get_doc("HD Project", project_name, for_update=True)
    project.check_permission("write")
    _write_project_token(project, None)


def _write_project_token(project, token: str | None) -> None:
    project.flags._updating_intake_token = True
    project.flags.ignore_permlevel_for_fields = ["intake_token_hash"]
    project.intake_token_hash = (
        hashlib.sha256(token.encode()).hexdigest() if token else None
    )
    project.intake_token_prefix = token[:12] if token else None
    project.intake_token_created_on = now_datetime() if token else None
    project.intake_token_generation = cint(project.intake_token_generation) + 1
    project.save(ignore_version=True)


@frappe.whitelist(methods=["GET"])
def get_intake_metadata() -> dict:
    project, customer = _integration()
    title = frappe.get_doc("HD Project", project, check_permission="read").title
    return {
        "customer_name": customer,
        "bound_project": {"name": project, "title": title},
        "projects": [{"name": project, "title": title, "is_default": 1}],
        "ticket_types": frappe.get_list(
            "HD Ticket Type",
            filters={"disabled": 0},
            pluck="name",
            order_by="name asc",
            limit=0,
        ),
    }


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60)
def upload_attachment(submission_id: str) -> dict:
    project, _ = _integration()
    submission = _submission_uuid(submission_id)
    if frappe.request.form.getlist("submission_id") != [submission_id]:
        frappe.throw(_("Invalid feedback submission ID."))
    files = frappe.request.files.getlist("file")
    if len(files) != 1 or not files[0].filename:
        frappe.throw(_("Select one feedback attachment to upload."))
    upload = files[0]
    content = upload.stream.read(FILE_BYTES + 1)
    validate_attachment(upload.filename, content, upload.mimetype)
    file = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": upload.filename,
            "is_private": 1,
            "content": content,
        }
    ).insert()
    frappe.cache.set(
        _upload_cache_key(file.name),
        _digest(project, submission),
        ex=UPLOAD_TTL_SECONDS,
    )
    return {"name": file.name, "file_url": file.file_url}


@frappe.whitelist(methods=["POST"])
def submit_ticket(
    subject: str,
    description: str,
    reporter: dict,
    submission_id: str,
    ticket_type: str = "",
    attachments: list[str] | None = None,
    source_site: str = "",
    origin: dict | None = None,
    diagnostics: dict | None = None,
    description_format: str = "",
    attachment_tokens: list | None = None,
    project_id: str | None = None,
) -> dict:
    project, customer = _integration(for_update=True)
    frappe.has_permission("HD Ticket", "create", throw=True)
    if project_id is not None and project_id != project:
        frappe.throw(
            _("The intake token belongs to a different project."),
            frappe.PermissionError,
        )
    subject = subject.strip()
    if not subject or len(subject) > 140:
        frappe.throw(_("Enter a feedback subject of 140 characters or fewer."))
    if origin is not None and origin != {"utm_source": ORIGIN}:
        frappe.throw(_("Invalid feedback origin."))
    email = _reporter_email(project, reporter.get("email"), reporter.get("username"))
    submission = _submission_uuid(submission_id)
    key = _digest(project, customer, email, submission)

    scope = _scope(project, customer, email)
    scope["remote_submission_key"] = key
    if previous := _scoped_tickets(scope, TICKET_FIELDS, limit=1):
        return previous[0]

    if ticket_type and not frappe.get_list(
        "HD Ticket Type", filters={"name": ticket_type, "disabled": 0}, limit=1
    ):
        frappe.throw(_("Select an active ticket type."))
    files = _get_uploads(
        [] if attachments is None else attachments, project, submission
    )
    inline_images = None
    if description_format or attachment_tokens is not None:
        if description_format != "html":
            frappe.throw(_("Invalid feedback attachments."))
        inline_images = _inline_images(attachments or [], attachment_tokens, files)
    contact = _resolve_contact(email, _text(reporter.get("full_name"), 90))
    ticket = frappe.get_doc(
        {
            "doctype": "HD Ticket",
            "subject": subject,
            "description": _description(
                description, source_site, diagnostics or {}, inline_images
            ),
            "project": project,
            "ticket_type": ticket_type,
            "raised_by": email,
            "contact": contact,
            "customer": customer,
            "via_customer_portal": 1,
        }
    )
    ticket.flags.ticket_origin = {"utm_source": ORIGIN}
    ticket.flags.remote_submission_key = key
    ticket.flags.remote_uploads = files
    ticket.insert()
    return {field: ticket.get(field) for field in TICKET_FIELDS}


@frappe.whitelist(methods=["GET"])
def list_my_tickets(
    reporter_email: str = "",
    limit: int = 20,
    reporter_username: str = "",
) -> list[dict]:
    project, customer = _integration()
    email = _reporter_email(project, reporter_email, reporter_username)
    rows = _scoped_tickets(
        _scope(project, customer, email),
        TICKET_FIELDS,
        order_by="creation desc, name desc",
        limit=min(max(cint(limit), 1), 50),
    )
    return _hydrate_ticket_summaries(rows)


@frappe.whitelist(methods=["GET"])
def get_ticket_detail(
    ticket_name: str,
    reporter_email: str = "",
    reporter_username: str = "",
) -> dict:
    project, customer = _integration()
    email = _reporter_email(project, reporter_email, reporter_username)
    filters = {**_scope(project, customer, email), "name": ticket_name}
    rows = _scoped_tickets(filters, (*TICKET_FIELDS, "description"), limit=1)
    if not rows:
        frappe.throw(_("Feedback ticket is unavailable."), frappe.PermissionError)
    ticket = _hydrate_ticket_summaries(rows)[0]
    frappe.has_permission("HD Ticket", "read", doc=ticket.name, throw=True)
    ticket.description = _plain_text(ticket.description)
    ticket.communications = _customer_communications(ticket.name, email)
    return ticket


@frappe.whitelist(methods=["POST"])
def create_ticket_portal_link(
    ticket_name: str,
    reporter_email: str = "",
    reporter_username: str = "",
) -> dict:
    project, customer = _integration()
    reporter = _reporter_email(project, reporter_email, reporter_username)
    scope = {**_scope(project, customer, reporter), "name": ticket_name}
    if not re.fullmatch(r"[0-9]+", ticket_name) or not _scoped_tickets(
        scope, ("name",), limit=1
    ):
        frappe.throw(_("Feedback ticket is unavailable."), frappe.PermissionError)
    frappe.has_permission("HD Ticket", "read", doc=ticket_name, throw=True)

    account = _reporter_account(reporter)
    path = _customer_ticket_path(ticket_name)
    if not account:
        return {"path": path}
    roles = _stored_roles(account.name)
    if _internal_account(account, roles):
        return {"path": f"/helpdesk/tickets/{ticket_name}"}
    if not _portal_access(account, roles, customer, reporter, ticket_name):
        return {"path": path}

    token = secrets.token_urlsafe(32)
    payload = json.dumps(
        {
            "project": project,
            "customer": customer,
            "generation": frappe.flags.remote_intake_generation,
            "reporter": reporter,
            "user": account.name,
            "ticket": ticket_name,
        }
    )
    frappe.local.response_headers.update(PORTAL_HEADERS)
    try:
        stored = frappe.cache.set(_portal_cache_key(token), payload, ex=60, nx=True)
    except RedisError:
        stored = False
    if not stored:
        return {"path": path}
    return {"path": f"{PORTAL_LANDING}#{token}"}


@frappe.whitelist(allow_guest=True, methods=["GET"])
def ticket_portal_login() -> Response:
    from frappe.sessions import get_csrf_token

    frappe.local.response_headers.update(PORTAL_HEADERS)
    nonce = secrets.token_urlsafe(24)
    html = frappe.render_template(
        "templates/ticket_portal_login.html",
        {
            "title": _("Open Helpdesk ticket"),
            "message": _("Opening your Helpdesk ticket…"),
            "invalid": _(
                "This Helpdesk link is unavailable. Open a new link from My Feedback."
            ),
            "csrf_token": get_csrf_token() if frappe.session.user != "Guest" else "",
            "action": PORTAL_CONSUME,
            "nonce": nonce,
            "token_pattern": PORTAL_TOKEN_PATTERN,
        },
    )
    return Response(
        html,
        mimetype="text/html",
        headers={
            **PORTAL_HEADERS,
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            ),
        },
    )


@frappe.whitelist(
    allow_guest=True, methods=["POST", "GET", "HEAD", "PUT", "PATCH", "DELETE"]
)
def redeem_ticket_portal_link() -> Response:
    # The standard Frappe CSRF check runs before dispatch. The token itself is
    # accepted from the same-origin form only and removed from request diagnostics.
    request = frappe.request
    frappe.form_dict.pop("token", None)
    frappe.flags.disable_traceback = True
    frappe.local.response_headers.update(PORTAL_HEADERS)
    if request.method != "POST":
        response = _portal_error(405)
        response.headers["Allow"] = "POST"
        return response

    try:
        return _redeem_portal_post()
    except frappe.RateLimitExceededError:
        return _portal_error(
            429,
            _("Too many attempts. Wait a moment and open a new link from My Feedback."),
        )
    except (
        RedisError,
        ValueError,
        frappe.AuthenticationError,
        frappe.ValidationError,
        frappe.DoesNotExistError,
        frappe.PermissionError,
    ):
        return _portal_error()


@rate_limit(limit=20, seconds=60)
def _redeem_portal_post() -> Response:
    request = frappe.request
    if (
        request.headers.get("Sec-Fetch-Site") != "same-origin"
        or request.query_string
        or request.mimetype != "application/x-www-form-urlencoded"
        or request.authorization
        or request.headers.get("Frappe-Authorization-Source")
        or request.form.keys() - {"token", "csrf_token"}
        or len(request.form.getlist("token")) != 1
    ):
        return _portal_error()
    token = request.form.get("token", "")
    if not re.fullmatch(PORTAL_TOKEN_PATTERN, token):
        return _portal_error()
    raw = frappe.cache.getdel(_portal_cache_key(token))
    del token
    if raw is None:
        return _portal_error()

    grant = frappe._dict(json.loads(raw))
    if (
        not grant.project
        or grant.generation is None
        or not _project_credentials_match(
            grant.project, grant.customer, grant.generation
        )
        or not service_user_is_enabled()
        or not frappe.db.exists("HD Customer", grant.customer)
        or not frappe.db.exists(
            "HD Ticket",
            {
                **_scope(grant.project, grant.customer, grant.reporter),
                "name": grant.ticket,
            },
        )
        or not frappe.has_permission(
            "HD Ticket", "read", doc=grant.ticket, user=SERVICE_USER
        )
    ):
        return _portal_error()

    account = _reporter_account(grant.reporter, for_update=True)
    if not account or account.name != grant.user:
        return _portal_error()
    roles = _stored_roles(account.name)
    if _internal_account(account, roles) or not _portal_access(
        account, roles, grant.customer, grant.reporter, grant.ticket
    ):
        return _portal_error()

    if frappe.session.user not in {"Guest", grant.user}:
        return _portal_error(
            409,
            _(
                "Helpdesk is signed in to another account. Switch accounts or use a separate browser profile, then open a new link from My Feedback."
            ),
        )
    if frappe.session.user == "Guest":
        frappe.local.login_manager.login_as(grant.user)
    response = redirect(_customer_ticket_path(grant.ticket), code=303)
    response.headers.update(PORTAL_HEADERS)
    return response


def _portal_error(status: int = 403, message: str | None = None) -> Response:
    title = _("Helpdesk link unavailable")
    message = message or _(
        "This Helpdesk link is unavailable. Open a new link from My Feedback."
    )
    return Response(
        f'<!doctype html><html lang="{escape(frappe.local.lang)}"><meta charset="utf-8">'
        f"<title>{escape(title)}</title><h1>{escape(title)}</h1><p>{escape(message)}</p>",
        status=status,
        mimetype="text/html",
        headers=PORTAL_HEADERS,
    )


def _customer_ticket_path(ticket: str) -> str:
    return f"{CUSTOMER_PORTAL_ROOT}/my-tickets/{ticket}"


def _portal_cache_key(token: str) -> bytes:
    return frappe.cache.make_key(
        f"helpdesk:ticket-portal:{hashlib.sha256(token.encode()).hexdigest()}"
    )


def _internal_account(account, roles: list[str]) -> bool:
    return (
        account.name == "Administrator"
        or account.user_type == "System User"
        or bool(
            INTERNAL_ROLES.intersection(roles)
            or (
                roles
                and frappe.db.exists("Role", {"name": ("in", roles), "desk_access": 1})
            )
            or frappe.db.exists("HD Agent", {"user": account.name, "is_active": 1})
        )
    )


def _portal_access(
    account, roles: list[str], customer: str, reporter: str, ticket: str
) -> bool:
    if (
        account.name in STANDARD_USERS
        or account.user_type != "Website User"
        or account.name != reporter
        or reporter.endswith(".feedback")
        or "HD Customer" not in roles
        or "HD Customer Manager" in roles
        or should_run_2fa(account.name)
    ):
        return False
    contact = frappe.qb.DocType("Contact")
    member = frappe.qb.DocType("HD Customer Member")
    enrolled = (
        frappe.qb.from_(member)
        .join(contact)
        .on(contact.name == member.contact_name)
        .select(member.name)
        .where(
            (member.parent == customer)
            & (member.parenttype == "HD Customer")
            & (member.is_manager == 0)
            & (contact.user == account.name)
        )
        .limit(1)
        .run()
    )
    return bool(
        enrolled
        and frappe.has_permission("HD Ticket", "read", doc=ticket, user=account.name)
    )


def _hydrate_ticket_summaries(rows: list[dict]) -> list[dict]:
    if not rows:
        return rows
    project_ids = list({row.get("project") for row in rows if row.get("project")})
    project_titles = (
        {
            row.name: row.title
            for row in frappe.get_list(
                "HD Project",
                filters={"name": ["in", project_ids]},
                fields=["name", "title"],
                limit=0,
            )
        }
        if project_ids
        else {}
    )
    statuses = list({row.get("status") for row in rows if row.get("status")})
    status_colors = (
        {
            row.name: (row.color or "").strip().lower()
            for row in frappe.get_all(
                "HD Ticket Status",
                filters={"name": ["in", statuses]},
                fields=["name", "color"],
                limit=0,
            )
        }
        if statuses
        else {}
    )
    for row in rows:
        row["project_title"] = project_titles.get(row.get("project"), "")
        row["status_color"] = status_colors.get(row.get("status"), "")
    return rows


def _integration(*, for_update: bool = False) -> tuple[str, str]:
    project = frappe.flags.remote_intake_project
    customer = frappe.flags.remote_intake_customer
    if (
        frappe.session.user != SERVICE_USER
        or not project
        or (
            for_update
            and not _project_credentials_match(
                project, customer, frappe.flags.remote_intake_generation
            )
        )
    ):
        frappe.throw(
            _("You are not permitted to access remote feedback."),
            frappe.PermissionError,
        )
    frappe.has_permission("HD Customer", "read", doc=customer, throw=True)
    return project, customer


def _project_credentials_match(project: str, customer: str, generation: int) -> bool:
    row = frappe.db.get_value(
        "HD Project",
        project,
        ["customer", "enabled", "intake_token_generation", "intake_token_hash"],
        as_dict=True,
        for_update=True,
    )
    return bool(
        row
        and row.enabled
        and row.intake_token_hash
        and row.customer == customer
        and row.intake_token_generation == generation
    )


def _stored_roles(user: str) -> list[str]:
    return frappe.db.get_all(
        "Has Role", filters={"parenttype": "User", "parent": user}, pluck="role"
    )


def _scope(project: str, customer: str, email: str) -> dict:
    return {
        "owner": SERVICE_USER,
        "remote_intake_project": project,
        "customer": customer,
        "raised_by": email,
        "utm_source": ORIGIN,
        "remote_submission_key": ("is", "set"),
    }


def _scoped_tickets(
    filters: dict, fields: tuple[str, ...], *, limit: int, order_by: str | None = None
) -> list[dict]:
    frappe.has_permission("HD Ticket", "read", throw=True)
    # The authenticated project and reporter scope governs the summary's internal fields.
    return frappe.get_all(
        "HD Ticket", filters=filters, fields=fields, limit=limit, order_by=order_by
    )


def _reporter_email(
    project: str, raw_email: str | None, raw_username: str | None
) -> str:
    email = _text(raw_email, 140).lower()
    if (
        email
        and not email.endswith(".feedback")
        and validate_email_address(email) == email
    ):
        return email
    username = _text(raw_username, 140)
    if not username:
        frappe.throw(_("Reporter email or username is required."))
    return f"{_digest(project, username)[:32]}@{_digest(project)[:24]}.feedback"


def _reporter_account(email: str, *, for_update=False):
    accounts = frappe.db.get_values(
        "User",
        {"email": email},
        ["name", "enabled", "user_type"],
        as_dict=True,
        limit=2,
        for_update=for_update,
    )
    if len(accounts) > 1:
        frappe.throw(_("The reporter email matches multiple Helpdesk accounts."))
    account = accounts[0] if accounts else None
    if account and not account.enabled:
        frappe.throw(
            _("The reporter email is already used by an incompatible Helpdesk account.")
        )
    return account


def _resolve_contact(email: str, name: str) -> str | None:
    account = _reporter_account(email)
    if account and account.user_type not in ("Website User", "System User"):
        frappe.throw(
            _("The reporter email is already used by an incompatible Helpdesk account.")
        )
    contact_name = frappe.db.get_value(
        "Contact", {"email_id": email}, "name", order_by="creation asc, name asc"
    )
    if contact_name:
        contact = frappe.get_doc("Contact", contact_name, check_permission="read")
        if contact.user and (not account or contact.user != account.name):
            frappe.throw(
                _("The reporter email is already linked to another Helpdesk account.")
            )
        if account and account.user_type == "Website User" and not contact.user:
            contact.user = account.name
            contact.save()
        return contact.name

    # Contact.validate would link a new contact to this internal login by email.
    if account and account.user_type == "System User":
        return None

    contact = frappe.new_doc("Contact")
    contact.first_name = name or email.split("@", 1)[0]
    if account:
        contact.user = account.name
    contact.append("email_ids", {"email_id": email, "is_primary": 1})
    contact.insert()
    return contact.name


def _submission_uuid(submission_id: str) -> str:
    try:
        return str(UUID(submission_id))
    except ValueError:
        frappe.throw(_("Invalid feedback submission ID."))


def _upload_cache_key(name: str) -> bytes:
    return frappe.cache.make_key(f"helpdesk:remote-intake:upload:{name}")


def _get_uploads(names: list[str], project: str, submission: str) -> list:
    if (
        not isinstance(names, list)
        or len(names) > FILE_LIMIT
        or any(
            not isinstance(name, str) or not name or len(name) > 140 for name in names
        )
        or len(set(names)) != len(names)
    ):
        frappe.throw(_("Invalid feedback attachments."))
    uploads = []
    total = 0
    binding = _digest(project, submission).encode()
    for name in sorted(names):
        upload = frappe.get_doc("File", name, for_update=True, check_permission="write")
        if (
            upload.owner != SERVICE_USER
            or frappe.cache.get(_upload_cache_key(name)) != binding
            or upload.attached_to_doctype
            or upload.attached_to_name
            or not upload.is_private
            or upload.is_folder
            or not (upload.file_url or "").startswith("/private/files/")
            or not 0 < cint(upload.file_size) <= FILE_BYTES
        ):
            frappe.throw(_("Invalid feedback attachments."))
        upload.validate_file_path()
        upload.validate_file_url()
        if (
            Path(upload.file_url).suffix.lower()
            != Path(upload.file_name).suffix.lower()
        ):
            frappe.throw(_("Invalid feedback attachments."))
        with open(upload.get_full_path(), "rb") as attachment_file:
            data = attachment_file.read(FILE_BYTES + 1)
        total += len(data)
        if total > TOTAL_FILE_BYTES:
            frappe.throw(_("Feedback attachments must be 20 MiB or smaller in total."))
        validate_attachment(upload.file_name, data)
        uploads.append(upload)
    return uploads


def _inline_images(
    names: list[str], tokens: list | None, files: list
) -> dict[str, str]:
    if not isinstance(tokens, list) or len(tokens) != len(names):
        frappe.throw(_("Invalid feedback attachments."))
    by_name = {file.name: file for file in files}
    images = {}
    for name, token in zip(names, tokens, strict=True):
        file = by_name[name]
        is_image = Path(file.file_name).suffix.lower().lstrip(".") in IMAGE_FORMAT
        if not is_image and token is None:
            continue
        if (
            not is_image
            or not isinstance(token, str)
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", token)
            or f"attachment:{token}" in images
        ):
            frappe.throw(_("Invalid feedback attachments."))
        images[f"attachment:{token}"] = file.file_url
    return images


def _description(
    description: str,
    source_site: str,
    diagnostics: dict,
    inline_images: dict | None = None,
) -> str:
    if len(description) > 12000:
        frappe.throw(_("Feedback description must be 12,000 characters or shorter."))
    parts = []
    if description.strip() or inline_images:
        rich = inline_images is not None
        cleaned = nh3.clean(
            description if rich else md_to_html(description),
            tags=MARKDOWN_TAGS | {"img", "s"} if rich else MARKDOWN_TAGS,
            attributes={"a": {"href"}, "img": {"src", "alt"}}
            if rich
            else {"a": {"href"}},
            clean_content_tags={"script", "style"},
            url_schemes={"http", "https", "mailto", "attachment"}
            if rich
            else {"http", "https", "mailto"},
            url_relative="deny",
            set_tag_attribute_values={"a": {"target": "_blank"}},
            link_rel="noopener noreferrer",
        )
        if rich:
            fragment = BeautifulSoup(cleaned, "html.parser")
            used = set()
            for image in fragment.find_all("img"):
                src = image.get("src")
                if src in inline_images:
                    image["src"] = inline_images[src]
                    used.add(src)
                else:
                    image.decompose()
            if used != inline_images.keys():
                frappe.throw(_("Invalid feedback attachments."))
            for link in fragment.select("a[href]"):
                if link["href"].lower().startswith("attachment:"):
                    del link["href"]
            cleaned = str(fragment)
        parts.append(cleaned)
    if value := _text(source_site, 140):
        parts.append(f"<p><strong>{escape(_('Source site'))}</strong> {escape(value)}</p>")
    details = {
        field: "".join(
            char for char in _text(diagnostics.get(field), 320) if char.isprintable()
        )
        for field in DIAGNOSTIC_FIELDS
    }
    details["url"] = _diagnostic_url(details["url"])
    details["route"] = re.split(r"[?#]", details["route"], maxsplit=1)[0]
    lines = [value for value in details.values() if value]
    errors = diagnostics.get("errors")
    if isinstance(errors, list):
        lines.extend(
            error
            for error in errors[:5]
            if isinstance(error, str)
            and re.fullmatch(
                r"(?:Script error|Promise rejection)(?: [0-9]{1,7})?", error
            )
        )
    if lines:
        parts.append(f"<p><strong>{escape(_('Diagnostics'))}</strong></p>")
        parts.append("<pre>" + escape("\n".join(lines)) + "</pre>")
    for field, label in (
        ("console_errors", _("Recent Console Errors")),
        ("console_warnings", _("Recent Console Warnings")),
    ):
        if messages := _console_lines(diagnostics.get(field), CONSOLE_DIAGNOSTIC_LIMITS[field]):
            parts.append(f"<p><strong>{escape(label)}</strong></p>")
            parts.append("<pre>" + escape("\n".join(messages)) + "</pre>")
    return "".join(parts)


def _console_lines(value: object, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    lines = []
    for raw in value[:limit]:
        if not isinstance(raw, str):
            continue
        line = CONSOLE_LINE_BREAK.split(raw[:4000], maxsplit=1)[0]
        line = CONSOLE_URL.sub(
            lambda match: re.sub(r"(://)[^/]*@", r"\1", re.split(r"[?#]", match[0], maxsplit=1)[0]),
            line,
        )
        line = CONSOLE_SECRET.sub("[redacted]", line)
        line = CONSOLE_EMAIL.sub("[redacted]", line)
        line = "".join(char for char in line if char.isprintable()).strip()
        if line:
            lines.append(line[:CONSOLE_ENTRY_LIMIT])
    return lines


def _diagnostic_url(value: str) -> str:
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.scheme in ("http", "https") and url.hostname:
        return f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}{url.path}"
    return ""


def _customer_communications(ticket: str, email: str) -> list[dict]:
    rows = frappe.get_all(
        "Communication",
        filters={
            "reference_doctype": "HD Ticket",
            "reference_name": ticket,
            "communication_type": "Communication",
            "sent_or_received": ("in", ("Sent", "Received")),
        },
        fields=(
            "creation",
            "content",
            "sent_or_received",
            "sender",
            "sender_full_name",
            "recipients",
            "cc",
            "bcc",
            "communication_medium",
        ),
        order_by="creation desc, name desc",
        limit=100,
    )
    return [
        {
            "creation": row.creation,
            "content": _plain_text(row.content),
            "direction": row.sent_or_received,
            "author": (row.sender_full_name or "")
            if "@" not in (row.sender_full_name or "")
            else "",
        }
        for row in reversed(rows)
        if _visible_communication(row, email)
    ]


def _visible_communication(row: dict, email: str) -> bool:
    if row.sent_or_received == "Received":
        return email in _addresses(row.sender)
    recipients = _addresses(row.recipients, row.cc, row.bcc)
    return email in recipients or (
        not any((row.recipients, row.cc, row.bcc)) and not row.communication_medium
    )


def _addresses(*headers: str | None) -> set[str]:
    return {
        address.lower()
        for _, address in getaddresses([value for value in headers if value])
    }


def _plain_text(value: str | None) -> str:
    return BeautifulSoup(value or "", "html.parser").get_text("\n", strip=True)


def _text(value: str | None, maximum: int) -> str:
    return value.strip()[:maximum] if isinstance(value, str) else ""


def _digest(*values: str) -> str:
    return hashlib.sha256("\0".join(values).encode()).hexdigest()
