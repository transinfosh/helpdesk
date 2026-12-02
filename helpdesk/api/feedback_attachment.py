"""Feedback attachment policy, also enforced by the independently deployed peer."""

import re
import struct
import zlib
from copy import copy
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import frappe
from frappe import _
from frappe.core.api.file import get_max_file_size
from frappe.utils.pdf import pdf_contains_js
from lxml import etree
from olefile import DEFECT_INCORRECT, OleFileIO
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError

FILE_LIMIT = 5
FILE_BYTES = 10 * 1024 * 1024
PACKAGE_BYTES = 64 * 1024 * 1024
TOTAL_FILE_BYTES = 20 * 1024 * 1024
IMAGE_FORMAT = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}
MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "pdf": "application/pdf",
    "doc": "application/msword",
    "xls": "application/vnd.ms-excel",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "txt": "text/plain",
    "log": "text/plain",
    "csv": "text/csv",
}
ACTIVE_TEXT = re.compile(
    r"^\s*(?:#!|%PDF-|<\?xml|<!doctype\s+html|<!--|<(?:svg|html|script|head|body|iframe)\b|"
    r"@echo\s+off\b|(?:import|export)\s+[\w{*]|(?:const|var|let)\s+[\w$]+\s*=|"
    r"(?:async\s+)?function\s*[\w$]*\s*\()",
    re.IGNORECASE,
)
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
OFFICE_PART = {
    "docx": ("word/document.xml", "document"),
    "xlsx": ("xl/workbook.xml", "workbook"),
}


def validate_attachment(filename: str, data: bytes, mime: str = "") -> str:
    ext = PurePosixPath(filename).suffix[1:].lower()
    allowed = frappe.get_system_settings("allowed_file_extensions")
    if ext not in MIME or (allowed and ext.upper() not in allowed.splitlines()):
        frappe.throw(_("This feedback attachment type is not allowed."))
    if (
        not 0
        < len(data)
        <= min(FILE_BYTES, get_max_file_size(), get_max_file_size("HD Ticket"))
    ):
        frappe.throw(
            _("The feedback attachment exceeds the file size limit or is empty.")
        )
    if mime not in ("", "application/octet-stream", MIME[ext]) and not (
        ext == "csv" and mime == "text/plain"
    ):
        frappe.throw(_("The attachment type does not match its contents."))
    try:
        if ext in IMAGE_FORMAT:
            with Image.open(BytesIO(data), formats=[IMAGE_FORMAT[ext]]) as image:
                if image.width * image.height > 25_000_000:
                    frappe.throw(_("The screenshot dimensions are too large."))
                image.load()
        elif ext == "pdf":
            if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
                raise ValueError
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted or not len(reader.pages) or pdf_contains_js(data):
                raise ValueError
        elif ext in OFFICE_PART:
            validate_package(ext, data)
        elif ext in ("doc", "xls"):
            validate_compound(ext, data)
        else:
            text = data.decode("utf-8-sig")
            if CONTROL.search(text) or ACTIVE_TEXT.match(text):
                raise ValueError
    except (
        ValueError,
        OSError,
        SyntaxError,
        KeyError,
        IndexError,
        RecursionError,
        struct.error,
        EOFError,
        PyPdfError,
        BadZipFile,
        zlib.error,
        Image.DecompressionBombError,
    ):
        frappe.throw(_("The attachment type does not match its contents."))
    return MIME[ext]


def _read_member(
    archive: ZipFile, item: ZipInfo, remaining: int, content: BytesIO | None
) -> int:
    # ZipExtFile clips output to ZipInfo.file_size. Allow one extra byte so
    # an understated directory entry cannot hide additional decompressed data.
    probe = copy(item)
    probe.file_size += 1
    limit = min(remaining, item.file_size)
    actual = 0
    with archive.open(probe) as stream:
        while chunk := stream.read(min(64 * 1024, limit - actual + 1)):
            actual += len(chunk)
            if actual > limit:
                raise ValueError
            if content is not None:
                content.write(chunk)
    if actual != item.file_size:
        raise ValueError
    return actual


def validate_package(ext: str, data: bytes) -> None:
    if not data.startswith(b"PK\x03\x04"):
        raise ValueError
    part, root_name = OFFICE_PART[ext]
    with ZipFile(BytesIO(data)) as archive:
        members = archive.infolist()
        names = {item.filename.casefold() for item in members}
        if (
            len(members) > 2048
            or len(names) != len(members)
            or sum(item.file_size for item in members) > PACKAGE_BYTES
        ):
            raise ValueError
        required = {
            name: BytesIO() for name in ("[Content_Types].xml", "_rels/.rels", part)
        }
        remaining = PACKAGE_BYTES
        for item in members:
            name = item.filename.lower()
            if (
                item.flag_bits & 0x61  # encrypted, patched, or strongly encrypted
                or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or name.startswith("/")
                or "\\" in name
                or ".." in name.split("/")
                or "vbaproject" in name
                or "macrosheets/" in name
                or "/embeddings/" in name
            ):
                raise ValueError
            remaining -= _read_member(
                archive, item, remaining, required.get(item.filename)
            )
        parser = etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False
        )
        manifest = etree.fromstring(required["[Content_Types].xml"].getvalue(), parser)
        if (
            manifest.tag
            != "{http://schemas.openxmlformats.org/package/2006/content-types}Types"
        ):
            raise ValueError
        expected = MIME[ext] + ".main+xml"
        declarations = []
        for item in manifest:
            kind = item.get("ContentType", "")
            if any(marker in kind.lower() for marker in ("macro", "vba", "oleobject")):
                raise ValueError
            if item.get("PartName") == "/" + part:
                declarations.append(kind)
        if declarations != [expected]:
            raise ValueError
        rels = etree.fromstring(required["_rels/.rels"].getvalue(), parser)
        if (
            rels.tag
            != "{http://schemas.openxmlformats.org/package/2006/relationships}Relationships"
        ):
            raise ValueError
        targets = [
            rel.get("Target", "").lstrip("/")
            for rel in rels
            if rel.get("Type")
            in (
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
                "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
            )
            and rel.get("TargetMode") != "External"
        ]
        if targets != [part]:
            raise ValueError
        main = etree.fromstring(required[part].getvalue(), parser)
        namespace = "wordprocessingml" if ext == "docx" else "spreadsheetml"
        if main.tag not in (
            f"{{http://schemas.openxmlformats.org/{namespace}/2006/main}}{root_name}",
            f"{{http://purl.oclc.org/ooxml/{namespace}/main}}{root_name}",
        ):
            raise ValueError


def validate_compound(ext: str, data: bytes) -> None:
    with OleFileIO(BytesIO(data), raise_defects=DEFECT_INCORRECT) as document:
        components = {
            name.casefold() for path in document.listdir(storages=True) for name in path
        }
        if components.intersection(
            {
                "vba",
                "macros",
                "_vba_project",
                "_vba_project_cur",
                "encryptedpackage",
                "encryptioninfo",
                "objectpool",
            }
        ):
            raise ValueError
        if ext == "doc":
            fib = document.openstream("WordDocument").read(32)
            if (
                len(fib) != 32
                or fib[:2] != b"\xec\xa5"
                or int.from_bytes(fib[10:12], "little") & 0x8100
            ):
                raise ValueError
            table = (
                "1Table" if int.from_bytes(fib[10:12], "little") & 0x0200 else "0Table"
            )
            if not document.exists(table) or not document.get_size(table):
                raise ValueError
        else:
            book = document.openstream(
                "Workbook" if document.exists("Workbook") else "Book"
            ).read()
            if len(book) < 8 or book[:2] not in (b"\x09\x08", b"\x09\x04", b"\x09\x02"):
                raise ValueError
            if int.from_bytes(book[6:8], "little") != 0x0005:  # workbook globals BOF
                raise ValueError
            offset = 0
            while offset < len(book):
                tag, size = struct.unpack_from("<HH", book, offset)
                offset += 4
                if offset + size > len(book) or tag == 0x2F:
                    raise ValueError
                if tag == 0x85 and size >= 6 and book[offset + 5] in (1, 6):
                    raise ValueError
                if tag == 0x0A:
                    return
                offset += size
            raise ValueError
