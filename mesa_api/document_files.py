"""Extract document text and character offsets from supported uploads."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from pathlib import PurePath
from typing import BinaryIO
from xml.etree import ElementTree
from zipfile import ZipFile

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from pypdf import PdfReader

from mesa_storage.document_locations import DocumentLocations

MAX_FILE_BYTES = 50_000_000
MAX_DOCUMENT_BYTES = 5_000_000
_FILENAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class DocumentFileError(ValueError):
    """Malformed, unsupported, encrypted, or empty document."""


class DocumentTextTooLargeError(DocumentFileError):
    """The extracted text exceeded the document admission limit."""


def _pdf(
    file: BinaryIO, stats: dict[str, int] | None = None
) -> Iterator[tuple[str, int, str | None]]:
    reader = PdfReader(file)
    if reader.is_encrypted:
        raise DocumentFileError("Encrypted PDFs are not supported.")
    total_pages = len(reader.pages)
    empty_pages = 0
    for number, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            yield text, number, None
        else:
            empty_pages += 1
    if stats is not None:
        stats["page_count"] = total_pages
        stats["empty_page_count"] = empty_pages


def _word_blocks(blocks: Iterator[Paragraph | Table]) -> Iterator[str]:
    for block in blocks:
        if isinstance(block, Paragraph):
            yield block.text
        else:
            for row in block.rows:
                yield "\t".join(
                    "\n".join(_word_blocks(cell.iter_inner_content()))
                    for cell in row.cells
                )


def _xlsx(file: BinaryIO) -> Iterator[tuple[str, int, str | None]]:
    workbook = load_workbook(file, read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in workbook.worksheets:
            # Exporters can leave incorrect dimensions in the worksheet.
            sheet.reset_dimensions()
            headers: tuple[object, ...] | None = None
            for number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                if not any(value is not None for value in values):
                    continue
                if headers is None:
                    headers = values
                    continue
                pairs = (
                    f"{headers[i] if i < len(headers) and headers[i] is not None else f'Column {i + 1}'}: {value}"
                    for i, value in enumerate(values)
                    if value is not None
                )
                yield "\n".join(pairs), number, sheet.title
    finally:
        workbook.close()


def _detect_csv_delimiter(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            if "," in line:
                return ","
            if ";" in line:
                return ";"
            if "\t" in line:
                return "\t"
            return ","
    return ","


def _csv(file: BinaryIO, sheet_name: str) -> Iterator[tuple[str, int, str | None]]:
    raw = file.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise DocumentFileError("The CSV file exceeds 50 MB.")
    raw = raw.removeprefix(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    delimiter = _detect_csv_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    headers: list[str] | None = None
    for number, values in enumerate(reader, start=1):
        if not any(cell.strip() for cell in values):
            continue
        if headers is None:
            headers = [cell.strip() for cell in values]
            continue
        pairs = (
            f"{headers[i] if i < len(headers) and headers[i] else f'Column {i + 1}'}: {cell.strip()}"
            for i, cell in enumerate(values)
            if cell.strip()
        )
        yield "\n".join(pairs), number, sheet_name


class _UdfTreeBuilder(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise DocumentFileError("Document type declarations are not supported in UDF.")


def _udf(file: BinaryIO) -> str:
    with ZipFile(file) as archive:
        entry = archive.getinfo("content.xml")
        if entry.file_size > MAX_FILE_BYTES:
            raise DocumentFileError("The UDF content.xml entry is too large.")
        with archive.open(entry) as content:
            parser = ElementTree.XMLParser(target=_UdfTreeBuilder())
            root = ElementTree.parse(content, parser=parser).getroot()
    if root.tag != "template":
        raise DocumentFileError("The UDF content.xml does not contain a template.")
    return root.findtext("content", "")


def _extract_segments(
    segments: Iterator[tuple[str, int, str | None]],
) -> tuple[str, DocumentLocations]:
    parts: list[str] = []
    locations: DocumentLocations = []
    bytes_used = 0
    end = 0
    for text, number, sheet in segments:
        if parts:
            previous_end, previous_number, previous_sheet = locations[-1]
            separator = "\n\n" if sheet is None or sheet != previous_sheet else "\n"
            parts.append(separator)
            locations[-1] = (
                previous_end + len(separator),
                previous_number,
                previous_sheet,
            )
            end += len(separator)
            bytes_used += len(separator)
        bytes_used += len(text.encode("utf-8"))
        if bytes_used > MAX_DOCUMENT_BYTES:
            raise DocumentTextTooLargeError()
        parts.append(text)
        end += len(text)
        locations.append((end, number, sheet))
    return "".join(parts), locations


def sanitize_upload_filename(filename: str) -> str:
    """Validate and extract only the safe basename of an uploaded filename."""
    if not filename or _FILENAME_CONTROL_RE.search(filename):
        raise DocumentFileError("Invalid file name.")
    # Normalize both POSIX and Windows separators; never trust directory segments.
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not basename or basename in {".", ".."}:
        raise DocumentFileError("Invalid file name.")
    return basename


_sanitize_upload_filename = sanitize_upload_filename


def extract_document_file_with_metadata(
    file: BinaryIO, filename: str
) -> tuple[str, DocumentLocations, dict[str, int]]:
    """Extract text, locations, and file-level metadata (e.g. PDF page counts)."""
    safe_name = _sanitize_upload_filename(filename)
    extension = PurePath(safe_name).suffix.lower()
    if extension not in {".pdf", ".docx", ".udf", ".xlsx", ".csv", ".txt", ".md"}:
        raise DocumentFileError(
            "Supported files are PDF, DOCX, UDF, XLSX, CSV, TXT, and MD."
        )
    try:
        if extension in {".docx", ".xlsx", ".udf"}:
            signature = file.read(8)
            file.seek(0)
            # Password-protected OOXML packages are wrapped in OLE containers.
            if signature == bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1"):
                raise DocumentFileError("Encrypted Office files are not supported.")
            with ZipFile(file) as archive:
                entries = archive.infolist()
                if any(entry.flag_bits & 1 for entry in entries):
                    raise DocumentFileError("Encrypted files are not supported.")
                # Parsers load decompressed XML into memory; bound it before parsing.
                if sum(entry.file_size for entry in entries) > MAX_FILE_BYTES:
                    raise DocumentFileError("The file expands to more than 50 MB.")
        if extension == ".pdf":
            pdf_stats: dict[str, int] = {}
            text, locations = _extract_segments(_pdf(file, pdf_stats))
            if not text:
                total_pages = pdf_stats.get("page_count", 0)
                if total_pages > 0:
                    raise DocumentFileError(
                        f"The PDF has no extractable text layer "
                        f"(all {total_pages} page(s) are empty; it may be scanned)."
                    )
                raise DocumentFileError(
                    "The PDF has no extractable text layer (0 pages)."
                )
            return text, locations, pdf_stats
        if extension == ".xlsx":
            text, locations = _extract_segments(_xlsx(file))
            if not text:
                raise DocumentFileError("The spreadsheet contains no data rows.")
            return text, locations, {}
        if extension == ".csv":
            sheet_name = PurePath(safe_name).stem or "csv"
            text, locations = _extract_segments(_csv(file, sheet_name))
            if not text:
                raise DocumentFileError("The CSV file contains no data rows.")
            return text, locations, {}
        if extension == ".docx":
            parts: list[str] = []
            size = 0
            for part in _word_blocks(Document(file).iter_inner_content()):
                size += len(part.encode("utf-8")) + bool(parts)
                if size > MAX_DOCUMENT_BYTES:
                    raise DocumentTextTooLargeError()
                parts.append(part)
            text = "\n".join(parts)
        elif extension == ".udf":
            text = _udf(file)
        else:
            raw = file.read(MAX_DOCUMENT_BYTES + 4).removeprefix(b"\xef\xbb\xbf")
            if len(raw) > MAX_DOCUMENT_BYTES:
                raise DocumentTextTooLargeError()
            text = raw.decode("utf-8")
    except DocumentFileError:
        raise
    except UnicodeDecodeError as exc:
        raise DocumentFileError("The file contains invalid text encoding.") from exc
    except Exception as exc:
        raise DocumentFileError(
            f"The {extension[1:].upper()} file could not be read."
        ) from exc
    if not text.strip():
        raise DocumentFileError("The file contains no text.")
    if len(text.encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise DocumentTextTooLargeError()
    return text, [], {}


def extract_document_file(
    file: BinaryIO, filename: str
) -> tuple[str, DocumentLocations]:
    """Extract text and file coordinates without modifying the input stream."""
    text, locations, _meta = extract_document_file_with_metadata(file, filename)
    return text, locations
