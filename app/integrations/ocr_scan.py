"""OCR fallback for scanned PDFs and optional malware scanning (ClamAV)."""
from __future__ import annotations

import subprocess
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

from app.config import Settings
from app.integrations.llm import LLMClient
from app.logging_setup import get_logger

log = get_logger("ocr")


class OCREngine(ABC):
    name = "none"

    @abstractmethod
    def pdf_to_text(self, data: bytes, max_pages: int) -> str | None:
        """Return OCR text, or None when OCR is unavailable/failed."""


class NoOCR(OCREngine):
    name = "none"

    def pdf_to_text(self, data: bytes, max_pages: int) -> str | None:
        return None


class TesseractOCR(OCREngine):
    name = "tesseract"

    def __init__(self, cmd: str = ""):
        import pytesseract  # noqa: F401  (optional dependency, see requirements-ocr.txt)
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd

    def pdf_to_text(self, data: bytes, max_pages: int) -> str | None:
        import pypdfium2 as pdfium
        import pytesseract
        try:
            pdf = pdfium.PdfDocument(data)
            out = []
            for i in range(min(len(pdf), max_pages)):
                img = pdf[i].render(scale=2.5).to_pil()
                out.append(pytesseract.image_to_string(img))
            return "\n".join(out)
        except Exception as e:
            log.warning("Tesseract OCR failed: %s", e)
            return None


class GeminiOCR(OCREngine):
    name = "gemini"

    def __init__(self, llm: LLMClient):
        self.llm = llm

    def pdf_to_text(self, data: bytes, max_pages: int) -> str | None:
        return self.llm.ocr_pdf(data) if self.llm.active else None


def build_ocr(settings: Settings, llm: LLMClient) -> OCREngine:
    try:
        if settings.ocr_provider == "tesseract":
            return TesseractOCR(settings.tesseract_cmd)
        if settings.ocr_provider == "gemini":
            return GeminiOCR(llm)
    except ImportError:
        log.error("OCR_PROVIDER=%s but its packages are missing (pip install -r requirements-ocr.txt). "
                  "Scanned PDFs will be marked unreadable.", settings.ocr_provider)
    return NoOCR()


# ------------------------------------------------------------------------ malware scanning
class MalwareScanner:
    name = "none"

    def scan(self, data: bytes) -> str:
        """Return CLEAN, INFECTED, ERROR or NOT_SCANNED."""
        return "NOT_SCANNED"


class ClamAVScanner(MalwareScanner):
    name = "clamav"

    def __init__(self, path: str):
        self.path = path

    def scan(self, data: bytes) -> str:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "upload.bin"
            f.write_bytes(data)
            try:
                r = subprocess.run([self.path, "--no-summary", str(f)], capture_output=True, timeout=120)
            except (OSError, subprocess.TimeoutExpired) as e:
                log.error("ClamAV scan failed to run: %s", e)
                return "ERROR"
        return {0: "CLEAN", 1: "INFECTED"}.get(r.returncode, "ERROR")


def build_scanner(settings: Settings) -> MalwareScanner:
    if settings.malware_scanner == "clamav":
        return ClamAVScanner(settings.clamscan_path)
    return MalwareScanner()
