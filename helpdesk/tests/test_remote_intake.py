from copy import copy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4
from zipfile import ZipFile

import frappe
from bs4 import BeautifulSoup
from docx import Document as WordDocument
from frappe.client import get, save
from frappe.tests import IntegrationTestCase
from frappe.tests.utils import change_settings
from openpyxl import Workbook
from pypdf import PdfWriter
from redis.exceptions import ConnectionError as RedisConnectionError
from werkzeug.wrappers import Request

from helpdesk.api import feedback_attachment as policy
from helpdesk.api import remote_intake
from helpdesk.api.doc import get_list_data
from helpdesk.setup.remote_intake import SERVICE_PERMISSIONS, SERVICE_ROLE, SERVICE_USER
from helpdesk.test_utils import (
    create_agent,
    create_customer,
    feedback_screenshot,
    make_agent_manager,
    make_contact,
    make_hd_project,
    remote_intake_request,
    stage_feedback_upload,
    unique_email,
    unique_name,
)


class TestRemoteIntake(IntegrationTestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, "Administrator")
        frappe.set_user("Administrator")
        self.agent = create_agent(unique_email("feedback-agent")).name
        self.customer = create_customer(unique_name("Remote Customer")).name
        self.reporter = unique_email("reporter")
        self.project = make_hd_project(self.customer, "Remote project")
        self.token = remote_intake.generate_project_intake_token(self.project.name)[
            "token"
        ]

    def test_compound_attachment_streams(self):
        # Tiny CFB containers with a Word FIB/table or an xlwt workbook.
        # Negative fixtures add an inert VBA storage or EncryptionInfo stream.
        fixture = Path(__file__).with_name("fixtures") / "feedback_compound.zip"
        with ZipFile(fixture) as samples:
            for ext, mime in (
                ("doc", "application/msword"),
                ("xls", "application/vnd.ms-excel"),
            ):
                valid = f"plain.{ext}"
                self.assertEqual(
                    policy.validate_attachment(valid, samples.read(valid)), mime
                )
                for marker in ("macro", "encrypted"):
                    name = f"{marker}.{ext}"
                    with (
                        self.subTest(name=name),
                        self.assertRaises(frappe.ValidationError),
                    ):
                        policy.validate_attachment(name, samples.read(name))

    def test_package_checks_actual_member_sizes(self):
        word = BytesIO()
        WordDocument().save(word)
        with ZipFile(word) as archive:
            members = archive.infolist()
        # Simulate a disagreeing directory entry without constructing a malformed ZIP.
        entry = next(item for item in members if item.filename == "word/document.xml")
        for difference in (-1, 1):
            changed = copy(entry)
            changed.file_size += difference
            directory = [changed if member is entry else member for member in members]
            with (
                self.subTest(difference=difference),
                patch.object(ZipFile, "infolist", return_value=directory),
                self.assertRaises(frappe.ValidationError),
            ):
                policy.validate_attachment("case.docx", word.getvalue())
        actual = sum(member.file_size for member in members)
        with patch.object(policy, "PACKAGE_BYTES", actual):
            self.assertEqual(
                policy.validate_attachment("case.docx", word.getvalue()),
                policy.MIME["docx"],
            )
        with (
            patch.object(policy, "PACKAGE_BYTES", actual - 1),
            self.assertRaises(frappe.ValidationError),
        ):
            policy.validate_attachment("case.docx", word.getvalue())

    def test_package_rejects_traversal_and_embedded_members(self):
        for name in ("../outside.txt", "word/embeddings/marker.txt"):
            word = BytesIO()
            WordDocument().save(word)
            with ZipFile(word, "a") as archive:
                archive.writestr(name, b"inert marker")
            with self.subTest(name=name), self.assertRaises(frappe.ValidationError):
                policy.validate_attachment("case.docx", word.getvalue())

    def test_pdf_rejects_javascript_action(self):
        output = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.add_js("")
        writer.write(output)
        with self.assertRaises(frappe.ValidationError):
            policy.validate_attachment("case.pdf", output.getvalue())

    def test_attachment_honors_site_extension_and_size_limits(self):
        with patch.object(
            frappe.local,
            "system_settings",
            {"allowed_file_extensions": "TXT", "max_file_size": 1},
            create=True,
        ):
            self.assertEqual(
                policy.validate_attachment("case.txt", b"x" * (1024 * 1024)),
                "text/plain",
            )
            for name, data in (
                ("case.log", b"x"),
                ("case.txt", b"x" * (1024 * 1024 + 1)),
            ):
                with self.subTest(name=name), self.assertRaises(frappe.ValidationError):
                    policy.validate_attachment(name, data)

    def test_office_attachments(self):
        pdf = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(pdf)
        word = BytesIO()
        WordDocument().save(word)
        spreadsheet = BytesIO()
        Workbook().save(spreadsheet)
        files = [
            ("report.pdf", pdf.getvalue()),
            ("notes.docx", word.getvalue()),
            ("log.txt", b"checked"),
            ("table.xlsx", spreadsheet.getvalue()),
            ("data.csv", b"invoice,total\nA,10"),
        ]

        submission = str(uuid4())
        uploads = [
            stage_feedback_upload(self.token, submission, name, data)["name"]
            for name, data in files
        ]
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Attachments",
                "",
                {"email": self.reporter},
                submission,
                attachments=uploads,
            )
        for name in uploads:
            upload = frappe.get_doc("File", name)
            self.assertEqual(
                (
                    upload.is_private,
                    upload.attached_to_doctype,
                    upload.attached_to_name,
                ),
                (1, "HD Ticket", str(ticket["name"])),
            )

    def test_rejects_unsafe_attachment_types(self):
        word = BytesIO()
        WordDocument().save(word)
        with ZipFile(word, "a") as archive:
            archive.writestr("word/vbaProject.bin", b"fixture marker")
        encrypted = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.encrypt("test")
        writer.write(encrypted)
        for name, data in (
            ("encrypted.pdf", encrypted.getvalue()),
            ("macro.docx", word.getvalue()),
            ("drawing.svg", b"<svg/>"),
            ("page.html", b"<html>"),
            ("book.xlsx", b"fake"),
            ("note.txt", b"<script>"),
            ("note.log", b"bad\x00log"),
        ):
            with self.subTest(name=name), self.assertRaises(frappe.ValidationError):
                stage_feedback_upload(self.token, str(uuid4()), name, data)

    def test_regular_agent_cannot_use_remote_intake(self):
        with self.set_user(self.agent), self.assertRaises(frappe.PermissionError):
            remote_intake.get_intake_metadata()

    def test_token_requires_a_clean_session_and_an_exact_rpc_route(self):
        for options in (
            {"path": "/api/method/ping"},
            {"path": "/api/v1/method/helpdesk.api.remote_intake.get_intake_metadata"},
            {"method": "POST"},
            {"query_string": {"cmd": "ping"}},
            {"headers": {"Cookie": "sid=desk-session"}},
            {"headers": {"Authorization": "token key:secret"}},
            {"headers": {"Frappe-Authorization-Source": "HD Project"}},
            {
                "method": "POST",
                "endpoint": "submit_ticket",
                "data": {"sid": "desk-session"},
            },
            {"user": self.agent},
        ):
            with (
                self.subTest(options=options),
                self.assertRaises(frappe.AuthenticationError),
                remote_intake_request(self.token, **options),
            ):
                self.fail("Intake request must be confined to its route and session")
        overrides = frappe.get_hooks("override_whitelisted_methods")
        with (
            patch.dict(
                overrides,
                {"helpdesk.api.remote_intake.get_intake_metadata": ["frappe.ping"]},
            ),
            self.assertRaises(frappe.AuthenticationError),
            remote_intake_request(self.token),
        ):
            self.fail("An overridden RPC must reject the intake token")
        with remote_intake_request(self.token, query_string={"limit": "10"}):
            self.assertEqual(frappe.session.user, SERVICE_USER)
            self.assertEqual(frappe.form_dict.limit, "10")
            self.assertEqual(
                remote_intake.get_intake_metadata()["customer_name"], self.customer
            )

    def test_attachment_only_submission_is_retryable_and_scoped(self):
        sibling = make_hd_project(self.customer, "Sibling project")
        sibling_token = remote_intake.generate_project_intake_token(sibling.name)[
            "token"
        ]
        submission_id = str(uuid4())
        upload = stage_feedback_upload(
            self.token, submission_id, "feedback.png", feedback_screenshot()
        )
        submission = {
            "subject": "Screenshot only",
            "description": "",
            "reporter": {"email": self.reporter, "full_name": "Remote Reporter"},
            "submission_id": submission_id,
            "attachments": [upload["name"]],
        }
        with remote_intake_request(sibling_token):
            with self.assertRaises(frappe.ValidationError):
                remote_intake.submit_ticket(**submission)
            sibling_ticket = remote_intake.submit_ticket(
                **{**submission, "attachments": []}
            )
        with remote_intake_request(self.token):
            with self.assertRaises(frappe.ValidationError):
                remote_intake.submit_ticket(
                    **{**submission, "submission_id": str(uuid4())}
                )
            first = remote_intake.submit_ticket(**submission)
            stored = frappe.db.get_value(
                "HD Ticket",
                first["name"],
                [
                    "remote_intake_project",
                    "remote_submission_key",
                    "customer",
                    "raised_by",
                    "owner",
                    "utm_source",
                ],
                as_dict=True,
            )
            self.assertEqual(stored.remote_intake_project, self.project.name)
            self.assertTrue(stored.remote_submission_key)
            self.assertEqual(stored.customer, self.customer)
            self.assertEqual(stored.raised_by, self.reporter)
            self.assertEqual(stored.owner, SERVICE_USER)
            self.assertEqual(stored.utm_source, "remote-desk-widget")
            retry = remote_intake.submit_ticket(**submission)
            self.assertEqual(retry["name"], first["name"])
            self.assertNotEqual(sibling_ticket["name"], first["name"])
            self.assertEqual(
                frappe.db.get_value(
                    "File",
                    upload["name"],
                    ["owner", "is_private", "attached_to_doctype", "attached_to_name"],
                ),
                (SERVICE_USER, 1, "HD Ticket", str(first["name"])),
            )
            self.assertEqual(
                [row.name for row in remote_intake.list_my_tickets(self.reporter)],
                [first["name"]],
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_ticket_detail(
                    str(first["name"]), "someone@example.net"
                )
        with remote_intake_request(sibling_token):
            self.assertEqual(
                [row.name for row in remote_intake.list_my_tickets(self.reporter)],
                [sibling_ticket["name"]],
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_ticket_detail(str(first["name"]), self.reporter)

    def test_rich_description_resolves_only_this_submissions_verified_images(self):
        token = str(uuid4())
        submission = str(uuid4())
        screenshot = stage_feedback_upload(
            self.token, submission, "feedback.png", feedback_screenshot()
        )
        document = stage_feedback_upload(
            self.token, submission, "feedback.txt", b"Note"
        )["name"]
        file_name, url = screenshot["name"], screenshot["file_url"]
        with remote_intake_request(self.token):
            # The lock order is sorted; use the opposite order on the wire.
            files = sorted([file_name, document], reverse=True)
            tokens = [token if name == file_name else None for name in files]
            description = (
                f'<p><s>Before</s><img src="attachment:{token}" alt="A &amp; B"></p>'
                f'<img src="{url}"><img src="https://example.org/extra.png">'
                '<img src="data:image/png;base64,unused"><script>discard_me</script>'
            )
            ticket = remote_intake.submit_ticket(
                "Inline screenshot",
                description,
                {"email": self.reporter},
                submission,
                attachments=files,
                description_format="html",
                attachment_tokens=tokens,
            )
            name = ticket["name"]
            html = frappe.db.get_value("HD Ticket", name, "description")
            opening = frappe.db.get_value(
                "Communication",
                {"reference_doctype": "HD Ticket", "reference_name": name},
                "content",
            )
            self.assertEqual(
                remote_intake.get_ticket_detail(str(name), self.reporter)[
                    "description"
                ],
                "Before",
            )
        for content in (html, opening):
            with self.subTest(content=content):
                soup = BeautifulSoup(content, "html.parser")
                self.assertEqual([img.get("src") for img in soup.select("img")], [url])
                self.assertEqual(soup.img["alt"], "A & B")
                self.assertEqual(soup.s.get_text(), "Before")
                self.assertNotIn("discard_me", content)
        self.assertEqual(
            frappe.db.get_value("File", file_name, "attached_to_name"), str(name)
        )

    def test_rich_description_rejects_unused_image_manifest(self):
        submission = str(uuid4())
        file_name = stage_feedback_upload(
            self.token, submission, "feedback.png", feedback_screenshot()
        )["name"]
        with remote_intake_request(self.token):
            with self.assertRaises(frappe.ValidationError):
                remote_intake.submit_ticket(
                    "Unreferenced",
                    "",
                    {"email": self.reporter},
                    submission,
                    attachments=[file_name],
                    description_format="html",
                    attachment_tokens=[str(uuid4())],
                )
            self.assertFalse(frappe.db.get_value("File", file_name, "attached_to_name"))

    def test_ticket_stores_restricted_markdown_and_returns_plain_text(self):
        description = (
            "# Export issue\n\n**Expected** and *actual*\n\n- First\n- Second\n\n"
            "> Reported result\n\n```\n<sample>\n```\n\n[Guide](https://example.org/guide)\n\n"
            '<a href="javascript:void(0)" onclick="unused">Invalid link</a>\n\n'
            '<img src="/hidden" onerror="unused"><script>discard_me</script>'
        )
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Markdown report",
                description,
                {"email": self.reporter},
                str(uuid4()),
                source_site="<em>Source site</em>",
            )
            detail = remote_intake.get_ticket_detail(str(ticket["name"]), self.reporter)
        stored = BeautifulSoup(
            frappe.db.get_value("HD Ticket", ticket["name"], "description"),
            "html.parser",
        )
        self.assertEqual(stored.h1.get_text(), "Export issue")
        self.assertEqual(stored.strong.get_text(), "Expected")
        self.assertEqual(stored.em.get_text(), "actual")
        self.assertEqual(len(stored.select("ul li")), 2)
        self.assertEqual(stored.blockquote.get_text(strip=True), "Reported result")
        self.assertEqual(stored.select_one("pre code").get_text().strip(), "<sample>")
        self.assertEqual(
            [a["href"] for a in stored.select("a[href]")], ["https://example.org/guide"]
        )
        self.assertFalse(stored.select("img, script, [onclick], [onerror]"))
        self.assertNotIn("discard_me", stored.get_text())
        self.assertIn("<em>Source site</em>", detail["description"])
        self.assertNotIn("<h1>", detail["description"])

    def test_console_diagnostics_are_redacted_and_html_escaped(self):
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Console diagnostics",
                "Reported a problem",
                {"email": self.reporter},
                str(uuid4()),
                diagnostics={
                    "errors": ["Script error 42"],
                    "console_errors": [
                        "<img> https://example.net/desk#private user@example.net\nstack frame",
                    ],
                    "console_warnings": [
                        "token key:secret",
                        "second",
                        "third",
                        "too many",
                    ],
                },
            )
        frappe.set_user("Administrator")
        description = frappe.get_doc("HD Ticket", ticket["name"]).description
        self.assertIn("Script error 42", description)
        self.assertIn("&lt;img&gt; https://example.net/desk [redacted]", description)
        self.assertIn("second", description)
        self.assertNotIn("<img>", description)
        self.assertNotIn("private", description)
        self.assertNotIn("stack frame", description)
        self.assertNotIn("key:secret", description)
        self.assertNotIn("too many", description)

    def test_detail_includes_reporter_and_customer_replies_only(self):
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Readback",
                "Opening &lt;content&gt;",
                {"email": self.reporter, "full_name": "Remote Reporter"},
                str(uuid4()),
            )
            name = str(ticket["name"])
            with self.set_user("Administrator"):
                document = frappe.get_doc("HD Ticket", name)
                document.add_comment("Comment", "Private agent note")
                for content, recipients, communication_type in (
                    ("Public reply", self.reporter, "Communication"),
                    ("Private copy", "colleague@example.org", "Communication"),
                    ("Automated alert", self.reporter, "Automated Message"),
                ):
                    frappe.get_doc(
                        {
                            "doctype": "Communication",
                            "communication_type": communication_type,
                            "sent_or_received": "Sent",
                            "sender": "agent@example.com",
                            "recipients": recipients,
                            "reference_doctype": "HD Ticket",
                            "reference_name": name,
                            "subject": "Reply",
                            "content": content,
                        }
                    ).insert()
            detail = remote_intake.get_ticket_detail(name, self.reporter)
            self.assertEqual(detail["description"], "Opening <content>")
            self.assertEqual(
                [row["content"] for row in detail["communications"]],
                ["Opening <content>", "Public reply"],
            )
            self.assertEqual(
                set(detail["communications"][-1]),
                {"creation", "content", "direction", "author"},
            )

    def test_missing_email_uses_the_same_identity_for_submit_and_read(self):
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Synthetic reporter",
                "",
                {"email": "", "username": "employee-a", "full_name": "Employee A"},
                str(UUID(int=2)),
            )
            self.assertEqual(
                remote_intake.get_ticket_detail(
                    str(ticket["name"]), reporter_username="employee-a"
                )["name"],
                ticket["name"],
            )
            self.assertEqual(
                remote_intake.list_my_tickets(reporter_username="employee-b"),
                [],
            )

    def test_list_query_count_is_constant_as_the_page_grows(self):
        with remote_intake_request(self.token):
            for index in range(5):
                remote_intake.submit_ticket(
                    f"Feedback {index}",
                    "",
                    {"email": self.reporter, "full_name": "Remote Reporter"},
                    str(uuid4()),
                )

            counts = []
            for limit in (1, 5):
                with patch.object(frappe.local.db, "sql", wraps=frappe.db.sql) as sql:
                    rows = remote_intake.list_my_tickets(self.reporter, limit=limit)
                self.assertEqual(len(rows), limit)
                counts.append(sql.call_count)
            self.assertEqual(counts[0], counts[1])
            print(f"Remote intake list SQL (1 vs 5 rows, HD Remote Intake): {counts}")

    def submit_as_reporter(self, email):
        with remote_intake_request(self.token):
            return remote_intake.submit_ticket(
                "Reporter contact", "", {"email": email}, str(uuid4())
            )["name"]

    def test_repeat_internal_reporter_with_distinct_login_and_email(self):
        # Use a fresh address on this transaction's Administrator fixture.
        frappe.db.set_value("User", "Administrator", "email", self.reporter)
        for _ in range(2):
            ticket = self.submit_as_reporter(self.reporter)
            raised_by, contact = frappe.db.get_value(
                "HD Ticket", ticket, ["raised_by", "contact"]
            )
            self.assertEqual(raised_by, self.reporter)
            self.assertFalse(contact)
        self.assertFalse(frappe.db.exists("Contact", {"email_id": self.reporter}))

        # An existing primary-email contact is auto-linked by Contact.validate.
        contact = frappe.get_doc(
            {
                "doctype": "Contact",
                "first_name": "Internal Reporter",
                "email_ids": [{"email_id": self.reporter, "is_primary": 1}],
            }
        ).insert()
        self.assertEqual(contact.user, "Administrator")
        for linked_user in ("Administrator", None):
            frappe.db.set_value("Contact", contact.name, "user", linked_user)
            for _ in range(2):
                ticket = self.submit_as_reporter(self.reporter)
                self.assertEqual(
                    frappe.db.get_value("HD Ticket", ticket, "contact"), contact.name
                )
            self.assertEqual(
                frappe.db.get_value("Contact", contact.name, "user"), linked_user
            )

    def test_repeat_internal_reporter_with_email_login(self):
        reporter = create_agent(unique_email("internal-reporter")).name
        contact = frappe.db.get_value("Contact", {"email_id": reporter}, "name")
        for _ in range(2):
            ticket = self.submit_as_reporter(reporter)
            raised_by, ticket_contact = frappe.db.get_value(
                "HD Ticket", ticket, ["raised_by", "contact"]
            )
            self.assertEqual(raised_by, reporter)
            self.assertEqual(ticket_contact or None, contact)

    def test_rejects_disabled_ambiguous_and_mismatched_reporters(self):
        reporter = make_contact("reporter-identity")
        email = reporter["user"]
        frappe.db.set_value("User", email, "enabled", 0)
        with self.assertRaises(frappe.ValidationError):
            self.submit_as_reporter(email)
        frappe.db.set_value("User", email, "enabled", 1)
        real_get_values = frappe.db.get_values

        def ambiguous_users(doctype, filters=None, *args, **kwargs):
            if doctype == "User" and filters == {"email": email}:
                return [
                    frappe._dict(name=email, enabled=1, user_type="Website User"),
                    frappe._dict(name="Administrator", enabled=1, user_type="System User"),
                ]
            return real_get_values(doctype, filters, *args, **kwargs)

        with (
            patch.object(frappe.db, "get_values", side_effect=ambiguous_users),
            self.assertRaises(frappe.ValidationError),
        ):
            self.submit_as_reporter(email)
        frappe.db.set_value("Contact", reporter["contact"], "user", "Administrator")
        with self.assertRaises(frappe.ValidationError):
            self.submit_as_reporter(email)
        self.assertFalse(frappe.db.exists("HD Ticket", {"raised_by": email}))

    def test_ticket_portal_link_falls_back_without_creating_a_user(self):
        name = self.submit_as_reporter(self.reporter)
        with remote_intake_request(self.token):
            link = remote_intake.create_ticket_portal_link(name, self.reporter)
        self.assertEqual(link, {"path": f"/help/my-tickets/{name}"})
        self.assertFalse(frappe.db.exists("User", self.reporter))

    def test_ticket_portal_link_requires_customer_enrollment_and_ticket_scope(self):
        reporter = make_contact()
        ticket = self.submit_as_reporter(reporter["user"])
        with remote_intake_request(self.token):
            self.assertEqual(
                remote_intake.create_ticket_portal_link(ticket, reporter["user"]),
                {"path": f"/help/my-tickets/{ticket}"},
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.create_ticket_portal_link(ticket, self.reporter)

    def test_ticket_portal_link_only_grants_ordinary_website_accounts(self):
        reporter, ticket = self.make_portal_reporter()
        frappe.get_doc("User", reporter).add_roles("Agent")
        with remote_intake_request(self.token):
            self.assertEqual(
                remote_intake.create_ticket_portal_link(ticket, reporter),
                {"path": f"/helpdesk/tickets/{ticket}"},
            )
            frappe.db.set_value("User", reporter, "enabled", 0)
            with self.assertRaises(frappe.ValidationError):
                remote_intake.create_ticket_portal_link(ticket, reporter)
            frappe.db.set_value("User", reporter, "enabled", 1)
            real_get_values = frappe.db.get_values

            def ambiguous_users(doctype, filters=None, *args, **kwargs):
                if doctype == "User" and filters == {"email": reporter}:
                    return [
                        frappe._dict(name=reporter, enabled=1, user_type="Website User"),
                        frappe._dict(name="Administrator", enabled=1, user_type="System User"),
                    ]
                return real_get_values(doctype, filters, *args, **kwargs)

            with (
                patch.object(frappe.db, "get_values", side_effect=ambiguous_users),
                self.assertRaises(frappe.ValidationError),
            ):
                remote_intake.create_ticket_portal_link(ticket, reporter)

    def test_ticket_portal_link_reuses_matching_session_and_rejects_replay(self):
        reporter, ticket = self.make_portal_reporter()
        token = self.issue_portal_token(reporter, ticket)
        frappe.set_user(reporter)
        sid = frappe.session.sid
        first = self.redeem_portal_token(token, reporter)
        self.assertEqual(first.status_code, 303)
        self.assertEqual(first.location, f"/help/my-tickets/{ticket}")
        self.assertEqual(frappe.session.sid, sid)
        second = self.redeem_portal_token(token, reporter)
        self.assertEqual(second.status_code, 403)
        for response in (first, second):
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Pragma"], "no-cache")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")

    def test_ticket_portal_link_preserves_different_session_and_cannot_be_used_over_get(
        self,
    ):
        reporter, ticket = self.make_portal_reporter()
        token = self.issue_portal_token(reporter, ticket)
        rejected = self.redeem_portal_token(token, "Guest", method="GET")
        self.assertEqual(rejected.status_code, 405)
        self.assertEqual(rejected.headers["Allow"], "POST")
        self.assertEqual(self.redeem_portal_token(token, self.agent).status_code, 409)
        self.assertEqual(frappe.session.user, self.agent)
        self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)

    def test_ticket_portal_link_checks_fresh_membership_account_and_ticket(self):
        reporter, ticket = self.make_portal_reporter()
        with remote_intake_request(self.token):
            token = self.issue_portal_token(reporter, ticket)
            member = frappe.db.get_value(
                "HD Customer Member", {"parent": self.customer}
            )
            frappe.db.set_value("HD Customer Member", member, "is_manager", 1)
            self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)
            frappe.db.set_value("HD Customer Member", member, "is_manager", 0)

            token = self.issue_portal_token(reporter, ticket)
            frappe.set_user("Administrator")
            frappe.get_doc("User", reporter).add_roles("Agent")
            self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)
            frappe.set_user("Administrator")
            frappe.get_doc("User", reporter).remove_roles("Agent")

            token = self.issue_portal_token(reporter, ticket)
            frappe.db.set_value("HD Ticket", ticket, "owner", "Administrator")
            self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)

    def test_ticket_portal_link_handles_expiry_redis_errors_and_rate_limit(self):
        reporter, ticket = self.make_portal_reporter()
        token = self.issue_portal_token(reporter, ticket)
        digest = sha256(token.encode()).hexdigest()
        key = frappe.cache.make_key(f"helpdesk:ticket-portal:{digest}")
        self.assertIn(frappe.cache.ttl(key), range(1, 61))
        frappe.cache.pexpire(key, 0)
        self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)

        token = self.issue_portal_token(reporter, ticket)
        with patch.object(frappe.cache, "getdel", side_effect=RedisConnectionError):
            self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)

        ip = str(uuid4())
        for _ in range(20):
            self.redeem_portal_token("", "Guest", ip=ip)
        response = self.redeem_portal_token(token, "Guest", ip=ip)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertNotIn(token, response.get_data(as_text=True))

    def make_portal_reporter(self):
        reporter = make_contact()
        customer = frappe.get_doc("HD Customer", self.customer)
        customer.add_contact(reporter["contact"])
        customer.save()
        return reporter["user"], self.submit_as_reporter(reporter["user"])

    def issue_portal_token(self, reporter, ticket):
        with remote_intake_request(self.token):
            link = remote_intake.create_ticket_portal_link(ticket, reporter)
        path, token = link["path"].split("#")
        self.assertEqual(
            path, "/api/method/helpdesk.api.remote_intake.ticket_portal_login"
        )
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
        return token

    def redeem_portal_token(self, token, user, method="POST", ip=None):
        frappe.set_user(user)
        previous_request = frappe.local.request
        previous_headers = frappe.local.response_headers
        frappe.local.request = Request.from_values(
            method=method,
            data={"token": token},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        frappe.local.response_headers = {}
        frappe.local.form_dict.token = token
        try:
            with patch.object(frappe.local, "request_ip", ip or str(uuid4())):
                return remote_intake.redeem_ticket_portal_link()
        finally:
            frappe.local.request = previous_request
            frappe.local.response_headers = previous_headers

    def test_links_existing_website_user_without_opening_a_portal_account(self):
        reporter = frappe.get_doc(
            {
                "doctype": "User",
                "email": self.reporter,
                "first_name": "Website Reporter",
                "send_welcome_email": 0,
            }
        ).insert()
        other_email = unique_email("feedback-contact-only")
        with remote_intake_request(self.token):
            for email in (reporter.name, other_email):
                remote_intake.submit_ticket(
                    "Contact attribution",
                    "",
                    {"email": email, "full_name": "Remote Reporter"},
                    str(uuid4()),
                )
        frappe.set_user("Administrator")
        self.assertEqual(
            frappe.db.get_value("Contact", {"email_id": reporter.name}, "user"),
            reporter.name,
        )
        self.assertTrue(frappe.db.exists("Contact", {"email_id": other_email}))
        self.assertFalse(frappe.db.exists("User", other_email))

    def test_links_existing_unlinked_contact_to_website_user(self):
        reporter = make_contact("unlinked-reporter")
        frappe.db.set_value("Contact", reporter["contact"], "user", None)
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Existing contact",
                "",
                {"email": reporter["user"]},
                str(uuid4()),
            )
        self.assertEqual(
            frappe.db.get_value("HD Ticket", ticket["name"], "contact"),
            reporter["contact"],
        )
        self.assertEqual(
            frappe.db.get_value("Contact", reporter["contact"], "user"),
            reporter["user"],
        )

    def test_recreates_deleted_contact_for_website_user(self):
        reporter = make_contact("deleted-contact-reporter")
        frappe.delete_doc("Contact", reporter["contact"])
        self.assertFalse(frappe.db.exists("Contact", {"email_id": reporter["user"]}))
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Recreated contact",
                "",
                {"email": reporter["user"]},
                str(uuid4()),
            )
        contact = frappe.db.get_value("HD Ticket", ticket["name"], "contact")
        self.assertEqual(
            frappe.db.get_value("Contact", contact, "user"), reporter["user"]
        )

    def test_standalone_validation_preserves_the_stored_submission_key(self):
        with remote_intake_request(self.token):
            ticket = remote_intake.submit_ticket(
                "Standalone validation",
                "",
                {"email": self.reporter},
                str(uuid4()),
            )
        doc = frappe.get_doc("HD Ticket", ticket["name"])
        key = doc.remote_submission_key
        self.assertTrue(key)
        self.assertIsNone(doc.get_doc_before_save())
        doc.remote_submission_key = "changed"
        doc.run_method("before_validate")
        doc.validate()
        self.assertEqual(doc.remote_submission_key, key)

    def test_disabled_or_repurposed_service_account_cannot_authenticate(self):
        self.assertEqual(
            set(frappe.permissions.get_roles(SERVICE_USER, with_standard=False)),
            {SERVICE_ROLE},
        )
        self.assertFalse(frappe.db.exists("HD Agent", {"user": SERVICE_USER}))
        with self.assertRaises(frappe.ValidationError):
            frappe.get_doc("User", self.agent).add_roles(SERVICE_ROLE)
        try:
            frappe.db.set_value("User", SERVICE_USER, "enabled", 0)
            with (
                self.assertRaises(frappe.AuthenticationError),
                remote_intake_request(self.token),
            ):
                self.fail("Disabled service account authenticated")
        finally:
            frappe.db.set_value("User", SERVICE_USER, "enabled", 1)
        service_user = frappe.get_doc("User", SERVICE_USER)
        service_user.add_roles("Agent")
        try:
            with (
                self.assertRaises(frappe.AuthenticationError),
                remote_intake_request(self.token),
            ):
                self.fail("Service account with an extra role authenticated")
        finally:
            service_user.remove_roles("Agent")

    def test_service_role_has_only_the_intake_permissions(self):
        from frappe.permissions import rights

        rows = frappe.db.get_all(
            "Custom DocPerm",
            filters={"role": SERVICE_ROLE},
            fields=["parent", "permlevel", "if_owner", *rights],
        )
        expected = {
            (doctype, 0, 0, right)
            for doctype, permissions in SERVICE_PERMISSIONS.items()
            for right in permissions
        }
        self.assertEqual(
            {
                (row.parent, row.permlevel, row.if_owner, right)
                for row in rows
                for right in rights
                if row[right]
            },
            expected,
        )

    def test_project_token_rotation_revocation_and_grant_invalidation(self):
        reporter, ticket = self.make_portal_reporter()
        old_grant = self.issue_portal_token(reporter, ticket)
        old_generation = self.project.reload().intake_token_generation
        self.project.reload()
        with self.set_user(self.agent), self.assertRaises(frappe.PermissionError):
            remote_intake.generate_project_intake_token(self.project.name)
        with self.set_user(self.agent), self.assertRaises(frappe.PermissionError):
            remote_intake.revoke_project_intake_token(self.project.name)
        with self.set_user(make_agent_manager()):
            result = remote_intake.generate_project_intake_token(self.project.name)
            self.assertIsNone(
                get("HD Project", self.project.name).get("intake_token_hash")
            )
        self.assertEqual(frappe.local.response_headers["Cache-Control"], "no-store")
        self.assertRegex(result["token"], r"^hdt_[A-Za-z0-9_-]{43}$")
        self.assertEqual(
            self.project.reload().intake_token_hash,
            sha256(result["token"].encode()).hexdigest(),
        )
        self.assertEqual(self.project.intake_token_generation, old_generation + 1)
        with (
            self.assertRaises(frappe.AuthenticationError),
            remote_intake_request(self.token),
        ):
            self.fail("Rotated token authenticated")
        self.assertEqual(self.redeem_portal_token(old_grant, reporter).status_code, 403)
        self.token = result["token"]
        grant = self.issue_portal_token(reporter, ticket)
        frappe.set_user("Administrator")
        remote_intake.revoke_project_intake_token(self.project.name)
        self.project.reload()
        self.assertIsNone(self.project.intake_token_hash)
        self.assertIsNone(self.project.intake_token_prefix)
        self.assertIsNone(self.project.intake_token_created_on)
        self.assertEqual(self.project.intake_token_generation, old_generation + 2)
        self.assertEqual(self.redeem_portal_token(grant, reporter).status_code, 403)
        with (
            self.assertRaises(frappe.AuthenticationError),
            remote_intake_request(self.token),
        ):
            self.fail("Revoked token authenticated")

    def test_project_credentials_are_protected_from_ordinary_saves(self):
        fields = {
            "intake_token_hash": "0" * 64,
            "intake_token_prefix": "untrusted",
            "intake_token_created_on": "2000-01-01 00:00:00",
            "intake_token_generation": 500,
        }
        with self.set_user(make_agent_manager()):
            new = make_hd_project(self.customer, "Credentials on insert", **fields)
            self.assertEqual(new.intake_token_generation, 0)
            self.assertFalse(new.intake_token_hash)
            self.assertFalse(new.intake_token_prefix)
            self.assertFalse(new.intake_token_created_on)
            project = self.project.reload()
            updated = save(
                {**get("HD Project", project.name), **fields, "title": "Edited"}
            )
            self.assertEqual(updated["title"], "Edited")
            self.assertIsNone(updated.get("intake_token_hash"))
        stored = self.project.reload()
        self.assertEqual(
            stored.intake_token_hash, sha256(self.token.encode()).hexdigest()
        )
        self.assertEqual(stored.intake_token_prefix, self.token[:12])
        self.assertEqual(stored.intake_token_generation, 1)

    def test_disabled_project_rejects_generation_and_intake(self):
        project = self.project.reload()
        project.enabled = 0
        project.save()
        with self.assertRaises(frappe.ValidationError):
            remote_intake.generate_project_intake_token(project.name)
        with (
            self.assertRaises(frappe.AuthenticationError),
            remote_intake_request(self.token),
        ):
            self.fail("Disabled project authenticated")

    def test_managed_project_scope_and_ticket_history(self):
        first = make_hd_project(self.customer, " Alpha ", is_default=1)
        make_hd_project(self.customer, "Unset flag", is_default="0", enabled="0")
        self.assertTrue(first.reload().is_default)
        second = make_hd_project(self.customer, "Beta", is_default=1)
        self.assertEqual(first.reload().title, "Alpha")
        self.assertFalse(first.is_default)
        foreign = make_hd_project(create_customer(unique_name("Other")).name, "Alpha")
        for title, fields in (
            ("ALPHA", {}),
            ("   ", {}),
            ("Invalid", {"enabled": "0", "is_default": "1"}),
        ):
            with self.assertRaises(frappe.ValidationError):
                make_hd_project(self.customer, title, **fields)
        foreign.customer = self.customer
        with self.assertRaises(frappe.ValidationError):
            foreign.save()
        with self.set_user(self.agent):
            self.assertTrue(
                frappe.has_permission("HD Project", "read", doc=foreign.reload())
            )

        token = remote_intake.generate_project_intake_token(first.name)["token"]
        second_token = remote_intake.generate_project_intake_token(second.name)["token"]
        with remote_intake_request(token):
            self.assertFalse(frappe.has_permission("HD Project", "read", doc=foreign))
            self.assertFalse(frappe.has_permission("HD Project", "write", doc=first))
            self.assertEqual(
                frappe.get_list("HD Project", pluck="name", limit=0), [first.name]
            )
            self.assertEqual(
                remote_intake.get_intake_metadata()["projects"],
                [{"name": first.name, "title": "Alpha", "is_default": 1}],
            )
            args = ("Project feedback", "Body", {"email": self.reporter}, str(uuid4()))
            for project in (foreign.name, second.name, "unknown", ""):
                with self.assertRaises(frappe.PermissionError):
                    remote_intake.submit_ticket(*args, project_id=project)
            name = remote_intake.submit_ticket(*args, project_id=first.name)["name"]
        ticket = frappe.get_doc("HD Ticket", name)
        self.assertEqual(ticket.project, first.name)
        ticket.project = second.name
        ticket.remote_intake_project = second.name
        ticket.save()
        self.assertEqual(ticket.reload().remote_intake_project, first.name)
        with (
            remote_intake_request(second_token),
            self.assertRaises(frappe.PermissionError),
        ):
            remote_intake.get_ticket_detail(str(name), self.reporter)
        with remote_intake_request(token):
            self.assertEqual(
                remote_intake.get_ticket_detail(str(name), self.reporter).name, name
            )

        first.reload().update({"enabled": 0})
        first.save()
        ticket.project = first.name
        with self.assertRaises(frappe.ValidationError):
            ticket.save()
        ticket.reload()
        second.reload().update({"enabled": 0, "is_default": 0})
        second.save()
        ticket.subject = "Edited after disabling the project"
        ticket.save()
        with change_settings("HD Settings", {"skip_email_workflow": 1}):
            communication = ticket.reply_via_agent("Update on the disabled project")
        self.assertEqual(
            frappe.db.get_value("Communication", communication, "reference_name"),
            str(name),
        )
        ticket.customer = foreign.customer
        with self.assertRaises(frappe.ValidationError):
            ticket.save()

    def test_project_maintenance_roles(self):
        agent = frappe.get_doc("User", self.agent)
        with self.set_user(agent.name), self.assertRaises(frappe.PermissionError):
            make_hd_project(self.customer, "Unauthorized")
        for role in ("Agent Manager", "System Manager"):
            agent.add_roles(role)
            with self.set_user(agent.name):
                project = make_hd_project(self.customer, role)
                project.title += " updated"
                project.save()
                project.delete()
            agent.remove_roles(role)
        customer_user = frappe.get_doc(
            {
                "doctype": "User",
                "email": unique_email("project-customer"),
                "first_name": "Customer",
                "send_welcome_email": 0,
            }
        ).insert()
        customer_user.add_roles("HD Customer")
        project = make_hd_project(self.customer, "Internal")
        with self.set_user(customer_user.name):
            self.assertFalse(frappe.has_permission("HD Project", "read", doc=project))
            with self.assertRaises(frappe.PermissionError):
                frappe.get_list("HD Project", pluck="name")

    def test_project_metadata_query_count(self):
        counts = []
        for length in (1, 5):
            if length == 5:
                for index in range(4):
                    make_hd_project(self.customer, f"Project {index}")
            with (
                remote_intake_request(self.token),
                patch.object(frappe.local.db, "sql", wraps=frappe.db.sql) as sql,
            ):
                result = remote_intake.get_intake_metadata()
            expected = {"name": self.project.name, "title": self.project.title}
            self.assertEqual(result["bound_project"], expected)
            self.assertEqual(result["projects"], [{**expected, "is_default": 1}])
            counts.append(
                sum("tabHD Project" in str(call.args[0]) for call in sql.call_args_list)
            )
        self.assertEqual(counts[0], counts[1])
        print(f"Intake metadata SQL on HD Project (1 vs 5 sibling projects): {counts}")

    def test_ticket_columns_show_project_titles_in_one_query(self):
        projects = [make_hd_project(self.customer, f"Column {i}") for i in range(5)]
        ids = []
        for project in projects:
            token = remote_intake.generate_project_intake_token(project.name)["token"]
            with remote_intake_request(token):
                summary = remote_intake.submit_ticket(
                    "Column test",
                    "",
                    {"email": self.reporter},
                    str(uuid4()),
                )
                ids.append(summary["name"])
        with self.set_user(self.agent):
            counts = []
            for size in (1, 5):
                with patch.object(frappe.local.db, "sql", wraps=frappe.db.sql) as sql:
                    rows = get_list_data(
                        "HD Ticket",
                        filters=[["project", "in", [p.name for p in projects[:size]]]],
                        columns=[
                            {"label": "Project", "key": "project", "type": "Link"}
                        ],
                    )["data"]
                self.assertEqual(
                    {str(row.name) for row in rows}, {str(i) for i in ids[:size]}
                )
                self.assertEqual(
                    {r.project_title for r in rows}, {p.title for p in projects[:size]}
                )
                counts.append(
                    sum(
                        "tabHD Project" in str(call.args[0])
                        for call in sql.call_args_list
                    )
                )
            self.assertEqual(counts, [1, 1])

    def test_metadata_includes_enabled_ticket_types_only(self):
        active = frappe.get_doc(
            {"doctype": "HD Ticket Type", "name": unique_name("Enabled type")}
        ).insert()
        disabled = frappe.get_doc(
            {
                "doctype": "HD Ticket Type",
                "name": unique_name("Disabled type"),
                "disabled": 1,
            }
        ).insert()
        with remote_intake_request(self.token):
            choices = remote_intake.get_intake_metadata()["ticket_types"]
        self.assertIn(active.name, choices)
        self.assertNotIn(disabled.name, choices)

    def test_ticket_endpoints_require_token_context(self):
        with self.set_user(self.agent):
            with self.assertRaises(frappe.PermissionError):
                remote_intake.submit_ticket(
                    "No token", "", {"email": self.reporter}, str(uuid4())
                )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.list_my_tickets(self.reporter)
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_ticket_detail("1", self.reporter)
