"""Attachment validation (signature, size, integrity, encryption, active content, malware)
and text extraction (PDF text layer -> OCR fallback, DOCX, legacy DOC)."""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from app.config import Settings
from app.integrations.ocr_scan import MalwareScanner, OCREngine
from app.logging_setup import get_logger

log = get_logger("documents")

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ALLOWED_EXT = {"pdf", "doc", "docx"}


@dataclass
class ValidationResult:
    detected_type: str  # pdf | docx | doc | unknown
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    page_count: int | None = None
    malware_scan: str = "NOT_SCANNED"


@dataclass
class ExtractionResult:
    text: str
    source: str  # TEXT | OCR | NONE
    quality: str  # GOOD | LOW | NONE
    warnings: list[str] = field(default_factory=list)


def detect_type(data: bytes) -> str:
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if "word/document.xml" in z.namelist():
                    return "docx"
        except zipfile.BadZipFile:
            return "corrupt_zip"
        return "zip"
    if data[:8] == OLE_MAGIC:
        if "EncryptedPackage".encode("utf-16-le") in data:
            return "encrypted_office"
        if "WordDocument".encode("utf-16-le") in data:
            return "doc"
        return "ole"
    return "unknown"


def file_extension(filename: str) -> str:
    name = Path(filename.replace("\\", "/")).name
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def validate_attachment(filename: str, data: bytes, settings: Settings, scanner: MalwareScanner) -> ValidationResult:
    ext = file_extension(filename)
    dtype = detect_type(data)
    res = ValidationResult(detected_type=dtype if dtype in ALLOWED_EXT else "unknown", valid=False)

    if len(data) == 0:
        res.errors.append("EMPTY_FILE")
        return res
    if len(data) > settings.max_attachment_mb * 1024 * 1024:
        res.errors.append(f"FILE_TOO_LARGE (> {settings.max_attachment_mb:g} MB)")
        return res
    if dtype == "encrypted_office":
        res.errors.append("PASSWORD_PROTECTED")
        return res
    if ext not in ALLOWED_EXT:
        res.errors.append(f"UNSUPPORTED_FILE_TYPE (.{ext or 'none'}); accepted: PDF, DOC, DOCX")
        return res
    if dtype not in ALLOWED_EXT:
        res.errors.append("CORRUPT_OR_UNRECOGNISED_FILE" if dtype in {"corrupt_zip", "zip", "ole"}
                          else "FILE_SIGNATURE_MISMATCH (content is not a real PDF/DOC/DOCX)")
        return res
    if ext != dtype:
        res.errors.append(f"EXTENSION_MISMATCH (.{ext} file contains {dtype.upper()} data)")
        return res

    # --- malware scan
    res.malware_scan = scanner.scan(data)
    if res.malware_scan == "INFECTED":
        res.errors.append("MALWARE_DETECTED")
        return res
    if res.malware_scan in {"ERROR", "NOT_SCANNED"} and settings.require_malware_scan:
        res.errors.append(f"MALWARE_SCAN_REQUIRED_BUT_{res.malware_scan}")
        return res

    if dtype == "pdf":
        _validate_pdf(data, settings, res)
    elif dtype == "docx":
        _validate_docx(data, res)
    elif dtype == "doc":
        if re.search(rb"_VBA_PROJECT|M\x00a\x00c\x00r\x00o\x00s", data):
            res.errors.append("MACROS_NOT_ALLOWED")
    res.valid = not res.errors
    return res


def _validate_pdf(data: bytes, settings: Settings, res: ValidationResult) -> None:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError
    if re.search(rb"/(JavaScript|JS|Launch)\b", data):
        res.errors.append("ACTIVE_CONTENT_NOT_ALLOWED (PDF contains JavaScript/Launch actions)")
        return
    if b"/EmbeddedFile" in data:
        res.warnings.append("PDF contains embedded files (ignored)")
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception:
                ok = 0
            if not ok:
                res.errors.append("PASSWORD_PROTECTED")
                return
        res.page_count = len(reader.pages)
    except (PdfReadError, ValueError, KeyError, TypeError, OSError) as e:
        res.errors.append(f"CORRUPT_PDF ({type(e).__name__})")
        return
    except Exception as e:  # pypdf raises many types on malformed input
        res.errors.append(f"CORRUPT_PDF ({type(e).__name__})")
        return
    if res.page_count == 0:
        res.errors.append("CORRUPT_PDF (no pages)")
    elif res.page_count > settings.max_pdf_pages:
        res.errors.append(f"TOO_MANY_PAGES ({res.page_count} > {settings.max_pdf_pages})")


def _validate_docx(data: bytes, res: ValidationResult) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            total = sum(i.file_size for i in z.infolist())
            if total > 60 * 1024 * 1024:
                res.errors.append("ARCHIVE_TOO_LARGE_WHEN_EXPANDED")
                return
            if any(n.lower().endswith("vbaproject.bin") for n in names):
                res.errors.append("MACROS_NOT_ALLOWED")
                return
            if z.testzip() is not None:
                res.errors.append("CORRUPT_DOCX")
                return
        import docx
        docx.Document(io.BytesIO(data))
    except Exception as e:
        res.errors.append(f"CORRUPT_DOCX ({type(e).__name__})")


# ------------------------------------------------------------------------ extraction
def _meaningful_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def extract_text(dtype: str, data: bytes, settings: Settings, ocr: OCREngine) -> ExtractionResult:
    if dtype == "pdf":
        return _extract_pdf(data, settings, ocr)
    if dtype == "docx":
        return _extract_docx(data, settings)
    if dtype == "doc":
        return _extract_doc(data, settings)
    return ExtractionResult("", "NONE", "NONE", ["unsupported type"])


def _quality(text: str, settings: Settings) -> str:
    n = _meaningful_chars(text)
    if n >= settings.min_text_chars:
        return "GOOD"
    return "LOW" if n >= 40 else "NONE"


def _extract_pdf(data: bytes, settings: Settings, ocr: OCREngine) -> ExtractionResult:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        reader.decrypt("")
    pages = []
    for i, page in enumerate(reader.pages[: settings.max_pdf_pages]):
        try:
            pages.append(page.extract_text() or "")
        except Exception as e:
            pages.append("")
            log.warning("Text extraction failed on page %d: %s", i + 1, type(e).__name__)
    text = "\n".join(f"[page {i + 1}]\n{t}" for i, t in enumerate(pages))
    body_only = "\n".join(pages)
    if _meaningful_chars(body_only) >= settings.min_text_chars:
        return ExtractionResult(text, "TEXT", "GOOD")
    # Scanned / image-only PDF -> OCR fallback
    log.info("PDF has little/no text layer (%d chars); trying OCR (%s)", _meaningful_chars(body_only), ocr.name)
    ocr_text = ocr.pdf_to_text(data, settings.max_pdf_pages)
    if ocr_text and _meaningful_chars(ocr_text) > _meaningful_chars(body_only):
        q = _quality(ocr_text, settings)
        return ExtractionResult(ocr_text, "OCR", q, ["Text obtained by OCR; minor recognition errors possible"])
    q = _quality(body_only, settings)
    warn = ["PDF appears to be scanned/image-only and OCR is unavailable" if ocr.name == "none"
            else "OCR produced no usable text"]
    return ExtractionResult(text if q != "NONE" else "", "TEXT" if q != "NONE" else "NONE", q, warn)


def _extract_docx(data: bytes, settings: Settings) -> ExtractionResult:
    import docx
    d = docx.Document(io.BytesIO(data))
    parts = [p.text for p in d.paragraphs]
    for table in d.tables:
        for row in table.rows:
            cells = []
            for c in row.cells:
                if c.text not in cells:
                    cells.append(c.text)
            parts.append(" | ".join(cells))
    for section in d.sections:
        for p in section.header.paragraphs:
            parts.insert(0, p.text)
    text = "\n".join(p for p in parts if p is not None)
    return ExtractionResult(text, "TEXT", _quality(text, settings))


def _extract_doc(data: bytes, settings: Settings) -> ExtractionResult:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    antiword = shutil.which("antiword")
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "input.doc"
        src.write_bytes(data)
        try:
            if antiword:
                r = subprocess.run([antiword, str(src)], capture_output=True, timeout=60)
                if r.returncode == 0:
                    t = r.stdout.decode("utf-8", "replace")
                    return ExtractionResult(t, "TEXT", _quality(t, settings))
            if soffice:
                subprocess.run([soffice, "--headless", "--convert-to", "txt:Text", "--outdir", d, str(src)],
                               capture_output=True, timeout=120)
                out = Path(d) / "input.txt"
                if out.exists():
                    t = out.read_text(encoding="utf-8", errors="replace")
                    return ExtractionResult(t, "TEXT", _quality(t, settings))
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("DOC converter failed: %s", e)
    # Fallback: recover UTF-16 text runs from the binary (best effort)
    runs = re.findall(rb"(?:[\x20-\x7e]\x00){4,}", data)
    t = "\n".join(r.decode("utf-16-le", "ignore") for r in runs)
    q = _quality(t, settings)
    return ExtractionResult(t, "TEXT", "LOW" if q == "GOOD" else q,
                            ["Legacy .doc parsed with best-effort fallback; install LibreOffice or antiword for accuracy"])


RESUME_MARKERS = ["experience", "education", "skills", "projects", "employment", "work history", "curriculum vitae",
                  "resume", "qualification", "certification", "summary", "profile"]


def resume_likelihood(text: str, filename: str) -> float:
    t = text.lower()
    hits = sum(1 for m in RESUME_MARKERS if m in t)
    score = min(1.0, hits / 5)
    fn = filename.lower()
    if hits >= 2 and any(k in fn for k in ("resume", "cv", "curriculum")):
        score += 0.3
    if any(k in fn for k in ("cover", "letter", "invoice", "statement", "receipt")):
        score -= 0.3
    return round(max(0.0, min(1.0, score)), 2)
