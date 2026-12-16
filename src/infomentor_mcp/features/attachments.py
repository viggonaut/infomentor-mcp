"""Bounded in-memory PDF/DOCX text extraction; no file writes or external resources."""

from __future__ import annotations

import hashlib
import logging
from io import BytesIO
from pathlib import PurePath, PurePosixPath
from zipfile import ZipFile

import httpx
from defusedxml import ElementTree
from pypdf import PdfReader

from infomentor_mcp.errors import AuthenticationExpiredError
from infomentor_mcp.features.image_text import IMAGE_SUFFIXES, ImageOCR, raster_image
from infomentor_mcp.hub.transport import HUB_ORIGIN, HubTransport
from infomentor_mcp.models import ALLOWED_ATTACHMENT_MODULES, Attachment, CalendarEntry, NewsItem

# Parser diagnostics can contain document fragments; never log school content.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
VML = "{urn:schemas-microsoft-com:vml}"


class AttachmentReader:
    """Download and extract news attachments within per-file and per-batch limits.

    One reader is one batch with bounded file count and total text. Readers may share a
    cache of read files, keyed by attachment ID, so each file is downloaded at most once.
    """

    MAX_FILE_BYTES = 10 * 1024 * 1024
    MAX_ATTACHMENTS = 10
    MAX_TEXT_CHARS = 20_000
    MAX_TOTAL_TEXT_CHARS = 60_000

    def __init__(
        self, transport: HubTransport, cache: dict[str, Attachment] | None = None,
        *, ocr: ImageOCR | None = None, allow_pdf: bool = True,
        max_attachments: int | None = None, max_total_text_chars: int | None = None,
    ) -> None:
        self.transport = transport
        self.cache = {} if cache is None else cache
        self.included: set[str] = set()
        self.max_attachments = (
            self.MAX_ATTACHMENTS if max_attachments is None else max_attachments
        )
        self.remaining = (
            self.MAX_TOTAL_TEXT_CHARS
            if max_total_text_chars is None
            else max_total_text_chars
        )
        self.ocr = ocr
        self.allow_pdf = allow_pdf

    def enrich(
        self, items: list[NewsItem] | list[CalendarEntry], *, module_type: str = "NewsItem",
    ) -> None:
        """Replace available attachments of the currently selected pupil's items with text."""
        if module_type not in ALLOWED_ATTACHMENT_MODULES:
            raise ValueError("Unsupported attachment module type")
        for item in items:
            for index, attachment in enumerate(item.attachments):
                if attachment.status != "available":
                    continue
                if self.remaining <= 0:
                    result = attachment.model_copy(update={"status": "limit_reached"})
                else:
                    if attachment.id in self.cache:
                        result = self.cache[attachment.id].model_copy(
                            deep=True, update={"name": attachment.name},
                        )
                    elif (
                        attachment.id not in self.included
                        and len(self.included) >= self.max_attachments
                    ):
                        result = attachment.model_copy(update={"status": "limit_reached"})
                    else:
                        self.included.add(attachment.id)
                        result = self.read(item.id, attachment, module_type=module_type)
                        self.cache[attachment.id] = result.model_copy(deep=True)
                if result.text:
                    result.truncated |= len(result.text) > self.remaining
                    result.text = result.text[:self.remaining]
                    self.remaining -= len(result.text)
                item.attachments[index] = result

    def read(
        self, connection_id: str, attachment: Attachment, *, module_type: str = "NewsItem",
    ) -> Attachment:
        if module_type not in ALLOWED_ATTACHMENT_MODULES:
            raise ValueError("Unsupported attachment module type")
        result = attachment.model_copy(deep=True)
        extension = PurePath(result.name or "").suffix.lower()
        supported = {".docx"} | IMAGE_SUFFIXES
        if self.allow_pdf:
            supported.add(".pdf")
        if extension not in supported:
            result.status = "unsupported_type"
            return result
        # Construct the URL from rediscovered IDs, never accept a caller-supplied URL.
        path = f"/Resources/Resource/Download/{result.id}"
        try:
            with self.transport.client.stream(
                "GET", HUB_ORIGIN + path,
                params={"api": "IM2", "ModuleType": module_type, "ConnectionId": connection_id},
            ) as response:
                if response.status_code == 401 or response.is_redirect:
                    raise AuthenticationExpiredError("Attachment request requires authentication.")
                response.raise_for_status()
                if int(response.headers.get("content-length", "0")) > self.MAX_FILE_BYTES:
                    result.status = "too_large"
                    return result
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) > self.MAX_FILE_BYTES:
                        result.status = "too_large"
                        return result
            result.content_sha256 = hashlib.sha256(content).hexdigest()
            return self.extract(result, bytes(content), ocr=self.ocr)
        except (httpx.HTTPError, ValueError):
            result.status = "fetch_failed"
            return result

    @classmethod
    def extract(
        cls, attachment: Attachment, content: bytes, *, ocr: ImageOCR | None = None,
    ) -> Attachment:
        result = attachment.model_copy(deep=True)
        try:
            extension = PurePath(result.name or "").suffix.lower()
            if extension == ".pdf" and content.startswith(b"%PDF-"):
                pdf = PdfReader(BytesIO(content), strict=True)
                if pdf.is_encrypted:
                    result.status = "encrypted"
                    return result
                parts = []
                length = 0
                for page in pdf.pages[:50]:
                    text = page.extract_text() or ""
                    parts.append(text)
                    length += len(text)
                    if length > cls.MAX_TEXT_CHARS:
                        break
                text = "\n\n".join(parts).strip()
                result.truncated = len(pdf.pages) > len(parts)
                result.status = "extracted" if text else "ocr_required"
            elif extension == ".docx" and content.startswith(b"PK"):
                with ZipFile(BytesIO(content)) as archive:
                    entries = archive.infolist()
                    if len(entries) > 500 or sum(e.file_size for e in entries) > 40 * 1024 * 1024:
                        result.status = "too_large"
                        return result
                    xml = archive.getinfo("word/document.xml")
                    if xml.file_size > cls.MAX_FILE_BYTES:
                        result.status = "too_large"
                        return result
                    text, images_unread = cls._docx(archive, xml, ocr)
                result.status = "ocr_required" if images_unread else (
                    "extracted" if text else "no_text"
                )
            elif extension in IMAGE_SUFFIXES and raster_image(content):
                text = (ocr(content) if ocr else None) or ""
                result.status = "extracted" if text else "ocr_required"
            else:
                result.status = "invalid_format"
                return result
            result.truncated |= len(text) > cls.MAX_TEXT_CHARS
            result.text = text[:cls.MAX_TEXT_CHARS] or None
        except Exception:
            # Parser errors may include document text or internal archive names.
            result.status = "extraction_failed"
        return result

    @classmethod
    def _docx(cls, archive, xml, ocr: ImageOCR | None) -> tuple[str, bool]:
        root = ElementTree.fromstring(archive.read(xml))
        paragraphs = [
            "".join(node.text or "" for node in paragraph.iter(WORD + "t"))
            for paragraph in root.iter(WORD + "p")
        ]
        images = {
            node.get(REL + "embed") for node in root.iter(DRAWING + "blip")
        } | {node.get(REL + "id") for node in root.iter(VML + "imagedata")}
        if not images:
            return "\n".join(paragraphs).strip(), False
        rels = "word/_rels/document.xml.rels"
        if ocr is None or rels not in archive.namelist():
            return "\n".join(paragraphs).strip(), True

        relationships = ElementTree.fromstring(archive.read(rels))
        unread = False
        by_id = {node.get("Id"): node for node in relationships}
        for ref in sorted(images, key=lambda value: value or ""):
            relationship = by_id.get(ref)
            if not ref or relationship is None or relationship.get("TargetMode") == "External":
                unread = True
                continue
            target = relationship.get("Target", "")
            path = PurePosixPath(target.removeprefix("/") if target.startswith("/") else (
                "word/" + target
            ))
            if (
                path.parts[:2] != ("word", "media") or len(path.parts) != 3
                or path.suffix.lower() not in IMAGE_SUFFIXES or str(path) not in archive.namelist()
            ):
                unread = True
                continue
            entry = archive.getinfo(str(path))
            data = archive.read(entry) if entry.file_size <= cls.MAX_FILE_BYTES else b""
            text = ocr(data) if raster_image(data) else None
            if text:
                paragraphs.append(text[:cls.MAX_TEXT_CHARS + 1])
            else:
                unread = True
        return "\n".join(paragraphs).strip(), unread
