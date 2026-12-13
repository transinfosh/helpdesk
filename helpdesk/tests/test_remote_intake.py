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
from frappe.tests import IntegrationTestCase
from frappe.tests.utils import change_settings
from openpyxl import Workbook
from pypdf import PdfWriter
from redis.exceptions import ConnectionError as RedisConnectionError
from werkzeug.wrappers import Request

from helpdesk.api import feedback_attachment as policy
from helpdesk.api import remote_intake
from helpdesk.api.doc import get_list_data
from helpdesk.test_utils import (
    create_customer,
    make_contact,
    make_feedback_screenshot,
    make_remote_intake_agent,
    unique_email,
    unique_name,
)


class TestRemoteIntake(IntegrationTestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, "Administrator")
        frappe.set_user("Administrator")
        self.agent = make_remote_intake_agent()
        self.customer = create_customer(unique_name("Remote Customer")).name
        self.reporter = unique_email("reporter")
        request = patch.object(
            frappe.local,
            "request",
            Request.from_values(headers={"Authorization": "token key:secret"}),
            create=True,
        )
        request.start()
        self.addCleanup(request.stop)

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
            ("report.pdf", pdf.getvalue()), ("notes.docx", word.getvalue()), ("log.txt", b"checked"),
            ("table.xlsx", spreadsheet.getvalue()), ("data.csv", b"invoice,total\nA,10"),
        ]

        frappe.set_user(self.agent)
        uploads = [
            frappe.get_doc(
                {"doctype": "File", "file_name": name, "content": data, "is_private": 1}
            ).insert()
            for name, data in files
        ]
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            ticket = remote_intake.submit_ticket(
                "Attachments",
                "",
                self.customer,
                {"email": self.reporter},
                str(uuid4()),
                attachments=[upload.name for upload in uploads],
            )
        for upload in uploads:
            upload.reload()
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
            with self.subTest(name=name):
                frappe.set_user(self.agent)
                upload = frappe.get_doc(
                    {
                        "doctype": "File",
                        "file_name": name,
                        "content": data,
                        "is_private": 1,
                    }
                ).insert()
                with (
                    patch.dict(
                        frappe.conf,
                        helpdesk_remote_intake_customers={self.agent: self.customer},
                    ),
                    self.assertRaises(frappe.ValidationError),
                ):
                    remote_intake.submit_ticket(
                        "Invalid",
                        "",
                        self.customer,
                        {"email": self.reporter},
                        str(uuid4()),
                        attachments=[upload.name],
                    )
                self.assertFalse(upload.reload().attached_to_name)

    def test_unbound_agent_cannot_use_remote_intake(self):
        frappe.set_user(self.agent)
        with self.assertRaises(frappe.PermissionError):
            remote_intake.get_intake_metadata()

    def test_bound_agent_cannot_use_another_customer_or_a_session_cookie(self):
        frappe.set_user(self.agent)
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            self.assertEqual(
                remote_intake.get_intake_metadata()["customer_name"], self.customer
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_intake_metadata("Another customer")
            with (
                patch.object(
                    frappe.local,
                    "request",
                    Request.from_values(
                        headers={
                            "Authorization": "token key:secret",
                            "Cookie": "sid=desk",
                        }
                    ),
                ),
                self.assertRaises(frappe.PermissionError),
            ):
                remote_intake.get_intake_metadata()

    def test_attachment_only_submission_is_retryable_and_scoped(self):
        other_agent = make_remote_intake_agent()
        with patch.dict(
            frappe.conf,
            helpdesk_remote_intake_customers={
                self.agent: self.customer,
                other_agent: self.customer,
            },
        ):
            frappe.set_user(self.agent)
            file = make_feedback_screenshot()
            submission = {
                "subject": "Screenshot only",
                "description": "",
                "customer_name": self.customer,
                "reporter": {"email": self.reporter, "full_name": "Remote Reporter"},
                "submission_id": str(uuid4()),
                "attachments": [file],
            }
            first = remote_intake.submit_ticket(**submission)
            retry = remote_intake.submit_ticket(**submission)
            self.assertEqual(retry["name"], first["name"])
            self.assertEqual(
                frappe.db.get_value(
                    "File", file, ["attached_to_doctype", "attached_to_name"]
                ),
                ("HD Ticket", str(first["name"])),
            )
            frappe.set_user(other_agent)
            self.assertEqual(
                remote_intake.list_my_tickets(self.customer, self.reporter), []
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_ticket_detail(
                    str(first["name"]), self.customer, self.reporter
                )

            frappe.set_user(self.agent)
            self.assertEqual(
                [
                    ticket.name
                    for ticket in remote_intake.list_my_tickets(
                        self.customer, self.reporter
                    )
                ],
                [first["name"]],
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_ticket_detail(
                    str(first["name"]), self.customer, "someone@example.net"
                )

    def test_rich_description_resolves_only_this_submissions_verified_images(self):
        token = str(uuid4())
        with (
            patch.dict(
                frappe.conf,
                helpdesk_remote_intake_customers={self.agent: self.customer},
            ),
            self.set_user(self.agent),
        ):
            file_name = make_feedback_screenshot()
            url = frappe.db.get_value("File", file_name, "file_url")
            document = (
                frappe.get_doc(
                    {
                        "doctype": "File",
                        "file_name": unique_name("feedback-note") + ".txt",
                        "is_private": 1,
                        "content": b"Note",
                    }
                )
                .insert()
                .name
            )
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
                self.customer,
                {"email": self.reporter},
                str(uuid4()),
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
                remote_intake.get_ticket_detail(
                    str(name), self.customer, self.reporter
                )["description"],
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
        with (
            patch.dict(
                frappe.conf,
                helpdesk_remote_intake_customers={self.agent: self.customer},
            ),
            self.set_user(self.agent),
        ):
            file_name = make_feedback_screenshot()
            with self.assertRaises(frappe.ValidationError):
                remote_intake.submit_ticket(
                    "Unreferenced",
                    "",
                    self.customer,
                    {"email": self.reporter},
                    str(uuid4()),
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ), self.set_user(self.agent):
            ticket = remote_intake.submit_ticket(
                "Markdown report", description, self.customer, {"email": self.reporter},
                str(uuid4()), project="<em>Project</em>",
            )
            detail = remote_intake.get_ticket_detail(str(ticket["name"]), self.customer, self.reporter)
        stored = BeautifulSoup(frappe.db.get_value("HD Ticket", ticket["name"], "description"), "html.parser")
        self.assertEqual(stored.h1.get_text(), "Export issue")
        self.assertEqual(stored.strong.get_text(), "Expected")
        self.assertEqual(stored.em.get_text(), "actual")
        self.assertEqual(len(stored.select("ul li")), 2)
        self.assertEqual(stored.blockquote.get_text(strip=True), "Reported result")
        self.assertEqual(stored.select_one("pre code").get_text().strip(), "<sample>")
        self.assertEqual([a["href"] for a in stored.select("a[href]")], ["https://example.org/guide"])
        self.assertFalse(stored.select("img, script, [onclick], [onerror]"))
        self.assertNotIn("discard_me", stored.get_text())
        self.assertIn("<em>Project</em>", detail["description"])
        self.assertNotIn("<h1>", detail["description"])

    def test_console_diagnostics_are_redacted_and_html_escaped(self):
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            ticket = remote_intake.submit_ticket(
                "Console diagnostics",
                "Reported a problem",
                self.customer,
                {"email": self.reporter},
                str(uuid4()),
                diagnostics={
                    "errors": ["Script error 42"],
                    "console_errors": [
                        "<img> https://example.net/desk#private user@example.net\nstack frame",
                    ],
                    "console_warnings": ["token key:secret", "second", "third", "too many"],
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            ticket = remote_intake.submit_ticket(
                "Readback",
                "Opening &lt;content&gt;",
                self.customer,
                {"email": self.reporter, "full_name": "Remote Reporter"},
                str(uuid4()),
            )
            name = str(ticket["name"])
            frappe.set_user("Administrator")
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
            frappe.set_user(self.agent)
            detail = remote_intake.get_ticket_detail(name, self.customer, self.reporter)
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            ticket = remote_intake.submit_ticket(
                "Synthetic reporter",
                "",
                self.customer,
                {"email": "", "username": "employee-a", "full_name": "Employee A"},
                str(UUID(int=2)),
            )
            self.assertEqual(
                remote_intake.get_ticket_detail(
                    str(ticket["name"]), self.customer, reporter_username="employee-a"
                )["name"],
                ticket["name"],
            )
            self.assertEqual(
                remote_intake.list_my_tickets(
                    self.customer, reporter_username="employee-b"
                ),
                [],
            )

    def test_list_query_count_is_constant_as_the_page_grows(self):
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            for index in range(5):
                remote_intake.submit_ticket(
                    f"Feedback {index}",
                    "",
                    self.customer,
                    {"email": self.reporter, "full_name": "Remote Reporter"},
                    str(uuid4()),
                )

            counts = []
            for limit in (1, 5):
                with patch.object(frappe.local.db, "sql", wraps=frappe.db.sql) as sql:
                    rows = remote_intake.list_my_tickets(
                        self.customer, self.reporter, limit=limit
                    )
                self.assertEqual(len(rows), limit)
                counts.append(sql.call_count)
            self.assertEqual(counts[0], counts[1])
            print(f"Remote intake list SQL (1 vs 5 rows, active Agent): {counts}")

    def submit_as_reporter(self, email):
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            return remote_intake.submit_ticket(
                "Reporter contact", "", self.customer, {"email": email}, str(uuid4())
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
        reporter = make_remote_intake_agent()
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
        admin_email = frappe.db.get_value("User", "Administrator", "email")
        frappe.db.set_value("User", "Administrator", "email", email)
        with self.assertRaises(frappe.ValidationError):
            self.submit_as_reporter(email)
        frappe.db.set_value("User", "Administrator", "email", admin_email)
        frappe.db.set_value("Contact", reporter["contact"], "user", "Administrator")
        with self.assertRaises(frappe.ValidationError):
            self.submit_as_reporter(email)
        self.assertFalse(frappe.db.exists("HD Ticket", {"raised_by": email}))

    def test_ticket_portal_link_falls_back_without_creating_a_user(self):
        name = self.submit_as_reporter(self.reporter)
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            link = remote_intake.create_ticket_portal_link(
                name, self.customer, self.reporter
            )
        self.assertEqual(link, {"path": f"/help/my-tickets/{name}", "sso": False})
        self.assertFalse(frappe.db.exists("User", self.reporter))

    def test_ticket_portal_link_requires_customer_enrollment_and_ticket_scope(self):
        reporter = make_contact()
        ticket = self.submit_as_reporter(reporter["user"])
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            self.assertFalse(
                remote_intake.create_ticket_portal_link(
                    ticket, self.customer, reporter["user"]
                )["sso"]
            )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.create_ticket_portal_link(
                    ticket, self.customer, self.reporter
                )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.create_ticket_portal_link(
                    ticket, "Other Customer", reporter["user"]
                )

    def test_ticket_portal_link_only_grants_ordinary_website_accounts(self):
        reporter, ticket = self.make_portal_reporter()
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user("Administrator")
            frappe.get_doc("User", reporter).add_roles("Agent")
            frappe.set_user(self.agent)
            self.assertEqual(
                remote_intake.create_ticket_portal_link(
                    ticket, self.customer, reporter
                ),
                {"path": f"/helpdesk/tickets/{ticket}", "sso": False},
            )
            frappe.db.set_value("User", reporter, "enabled", 0)
            with self.assertRaises(frappe.ValidationError):
                remote_intake.create_ticket_portal_link(ticket, self.customer, reporter)
            frappe.db.set_value("User", reporter, "enabled", 1)
            frappe.db.set_value("User", "Administrator", "email", reporter)
            with self.assertRaises(frappe.ValidationError):
                remote_intake.create_ticket_portal_link(ticket, self.customer, reporter)

    def test_ticket_portal_link_reuses_matching_session_and_rejects_replay(self):
        reporter, ticket = self.make_portal_reporter()
        token = self.issue_portal_token(reporter, ticket)
        frappe.set_user(reporter)
        sid = frappe.session.sid
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            self.assertEqual(
                self.redeem_portal_token(token, self.agent).status_code, 409
            )
        self.assertEqual(frappe.session.user, self.agent)
        self.assertEqual(self.redeem_portal_token(token, reporter).status_code, 403)

    def test_ticket_portal_link_checks_fresh_membership_account_and_ticket(self):
        reporter, ticket = self.make_portal_reporter()
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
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
        frappe.set_user(self.agent)
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            link = remote_intake.create_ticket_portal_link(
                ticket, self.customer, reporter
            )
        self.assertTrue(link["sso"])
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            for email in (reporter.name, other_email):
                remote_intake.submit_ticket(
                    "Contact attribution",
                    "",
                    self.customer,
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            ticket = remote_intake.submit_ticket(
                "Existing contact",
                "",
                self.customer,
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            ticket = remote_intake.submit_ticket(
                "Recreated contact",
                "",
                self.customer,
                {"email": reporter["user"]},
                str(uuid4()),
            )
        contact = frappe.db.get_value("HD Ticket", ticket["name"], "contact")
        self.assertEqual(
            frappe.db.get_value("Contact", contact, "user"), reporter["user"]
        )

    def test_standalone_validation_preserves_the_stored_submission_key(self):
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            ticket = remote_intake.submit_ticket(
                "Standalone validation",
                "",
                self.customer,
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

    def test_bound_inactive_agent_cannot_use_remote_intake(self):
        agent = frappe.db.get_value("HD Agent", {"user": self.agent}, "name")
        frappe.db.set_value("HD Agent", agent, "is_active", 0)
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_intake_metadata()

    def project(self, title, customer=None, **fields):
        return frappe.get_doc({
            "doctype": "HD Project", "customer": customer or self.customer,
            "title": title, **fields,
        }).insert()

    def test_managed_project_scope_and_ticket_history(self):
        first = self.project(" Alpha ", is_default=1)
        self.project("Unset flag", is_default="0", enabled="0")
        self.assertTrue(first.reload().is_default)
        second = self.project("Beta", is_default=1)
        self.assertEqual(first.reload().title, "Alpha")
        self.assertFalse(first.is_default)
        foreign = self.project("Alpha", create_customer(unique_name("Other")).name)
        for title, fields in (("ALPHA", {}), ("   ", {}), ("Invalid", {"enabled": "0", "is_default": "1"})):
            with self.assertRaises(frappe.ValidationError):
                self.project(title, **fields)
        foreign.customer = self.customer
        with self.assertRaises(frappe.ValidationError):
            foreign.save()
        with self.set_user(self.agent):
            self.assertTrue(frappe.has_permission("HD Project", "read", doc=foreign.reload()))
            with patch.dict(frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}):
                self.assertFalse(frappe.has_permission("HD Project", "read", doc=foreign))
                self.assertFalse(frappe.has_permission("HD Project", "write", doc=first))
                self.assertNotIn(foreign.name, frappe.get_list("HD Project", pluck="name", limit=0))
                options = remote_intake.get_intake_metadata()["projects"]
                self.assertEqual([p.name for p in options], [second.name, first.name])
                args = ("Project feedback", "Body", self.customer, {"email": self.reporter}, str(uuid4()))
                for values in ({"project_id": foreign.name}, {"project_id": "unknown"},
                               {"project_id": first.name, "project": "old"}):
                    with self.assertRaises(frappe.ValidationError):
                        remote_intake.submit_ticket(*args, **values)
                name = remote_intake.submit_ticket(*args, project_id=first.name)["name"]
                ticket = frappe.get_doc("HD Ticket", name)
                self.assertEqual(ticket.project, first.name)
                with self.set_user("Administrator"):
                    first.enabled = 0
                    first.save()
                self.assertEqual(remote_intake.submit_ticket(*args, project_id=first.name)["name"], name)
                with self.assertRaises(frappe.ValidationError):
                    remote_intake.submit_ticket(*args[:-1], str(uuid4()), project_id=first.name)
                ticket.subject = "Edited after disabling the project"
                ticket.save()
                with change_settings("HD Settings", {"skip_email_workflow": 1}):
                    communication = ticket.reply_via_agent("Update on the disabled project")
                self.assertEqual(frappe.db.get_value("Communication", communication, "reference_name"), str(name))
                detail = remote_intake.get_ticket_detail(name, self.customer, self.reporter)
                self.assertEqual((detail.project, detail.project_title), (first.name, "Alpha"))
                ticket.customer = foreign.customer
                with self.assertRaises(frappe.ValidationError):
                    ticket.save()

    def test_project_maintenance_roles(self):
        agent = frappe.get_doc("User", self.agent)
        with self.set_user(agent.name), self.assertRaises(frappe.PermissionError):
            self.project("Unauthorized")
        for role in ("Agent Manager", "System Manager"):
            agent.add_roles(role)
            with self.set_user(agent.name):
                project = self.project(role)
                project.title += " updated"
                project.save()
                project.delete()
            agent.remove_roles(role)
        customer_user = frappe.get_doc({
            "doctype": "User", "email": unique_email("project-customer"),
            "first_name": "Customer", "send_welcome_email": 0,
        }).insert()
        customer_user.add_roles("HD Customer")
        project = self.project("Internal")
        with self.set_user(customer_user.name):
            self.assertFalse(frappe.has_permission("HD Project", "read", doc=project))
            with self.assertRaises(frappe.PermissionError):
                frappe.get_list("HD Project", pluck="name")

    def test_project_metadata_query_count(self):
        self.project("First")
        counts = []
        for length in (1, 5):
            if length == 5:
                for index in range(4):
                    self.project(f"Project {index}")
            with self.set_user(self.agent), patch.dict(
                frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
            ), patch.object(frappe.local.db, "sql", wraps=frappe.db.sql) as sql:
                result = remote_intake.get_intake_metadata()
            self.assertEqual(len(result["projects"]), length)
            counts.append(sum("tabHD Project" in str(call.args[0]) for call in sql.call_args_list))
        self.assertEqual(counts, [1, 1])

    def test_ticket_columns_show_project_titles_in_one_query(self):
        projects = [self.project(f"Column {i}") for i in range(5)]
        with self.set_user(self.agent), patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            ids = [
                remote_intake.submit_ticket(
                    "Column test", "", self.customer, {"email": self.reporter},
                    str(uuid4()), project_id=project.name,
                )["name"]
                for project in projects
            ]
            counts = []
            for size in (1, 5):
                with patch.object(frappe.local.db, "sql", wraps=frappe.db.sql) as sql:
                    rows = get_list_data(
                        "HD Ticket", filters=[["project", "in", [p.name for p in projects[:size]]]],
                        columns=[{"label": "Project", "key": "project", "type": "Link"}],
                    )["data"]
                self.assertEqual({str(row.name) for row in rows}, {str(i) for i in ids[:size]})
                self.assertEqual({r.project_title for r in rows}, {p.title for p in projects[:size]})
                counts.append(sum("tabHD Project" in str(call.args[0]) for call in sql.call_args_list))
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
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            choices = remote_intake.get_intake_metadata()["ticket_types"]
        self.assertIn(active.name, choices)
        self.assertNotIn(disabled.name, choices)

    def test_ticket_endpoints_require_customer_name(self):
        with patch.dict(
            frappe.conf, helpdesk_remote_intake_customers={self.agent: self.customer}
        ):
            frappe.set_user(self.agent)
            with self.assertRaises(frappe.PermissionError):
                remote_intake.submit_ticket(
                    "No customer", "", "", {"email": self.reporter}, str(uuid4())
                )
            with self.assertRaises(frappe.PermissionError):
                remote_intake.list_my_tickets("", self.reporter)
            with self.assertRaises(frappe.PermissionError):
                remote_intake.get_ticket_detail("1", "", self.reporter)
