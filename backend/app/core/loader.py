"""PDF loading / inspection.

Every document is opened from an in-memory copy of its bytes (both PyMuPDF and
pikepdf), so no file handle stays open on the upload -- important on Windows
where open handles prevent job directories from being deleted.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

try:  # PyMuPDF >= 1.24.3 exposes "pymupdf"; "fitz" is the legacy alias.
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

from app.models.schema import DocumentInfo, PageInfo

if TYPE_CHECKING:  # pragma: no cover
    import pikepdf

log = logging.getLogger(__name__)

#: MuPDF is not thread-safe; short operations performed from request threads
#: (e.g. /api/inspect) are serialized with this lock.
FITZ_LOCK = threading.RLock()

_HEADER_RE = re.compile(rb"%PDF-(\d+\.\d+)")


class PasswordRequiredError(Exception):
    """The PDF is encrypted and no (or a wrong) password was supplied."""

    def __init__(self, filename: str, message: str | None = None):
        self.filename = filename
        super().__init__(message or f"Password required to open '{filename}'")


class InvalidPdfError(Exception):
    """The file is not a readable PDF."""


@dataclass(eq=False)
class LoadedDocument:
    doc_id: str
    filename: str
    path: Path
    raw: bytes
    fitz: "fitz.Document"
    pike: "pikepdf.Pdf | None"
    password: Optional[str]
    info: DocumentInfo
    #: Free-form per-document cache shared by core modules (e.g. alignment
    #: fingerprints) so work is not repeated across comparisons of one job.
    cache: dict[str, Any] = field(default_factory=dict, repr=False)

    def close(self) -> None:
        try:
            if self.pike is not None:
                self.pike.close()
        except Exception:  # pragma: no cover - best effort
            pass
        try:
            if self.fitz is not None and not self.fitz.is_closed:
                self.fitz.close()
        except Exception:  # pragma: no cover
            pass
        self.cache.clear()

    def __enter__(self) -> "LoadedDocument":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def header_version(raw: bytes) -> str | None:
    """PDF version from the file header (``%PDF-1.7`` -> "1.7"); spec allows junk before it."""
    m = _HEADER_RE.search(raw[:1024])
    return m.group(1).decode("ascii") if m else None


def looks_like_pdf(raw: bytes) -> bool:
    return b"%PDF-" in raw[:1024]


def _open_fitz(raw: bytes) -> "fitz.Document":
    try:
        doc = fitz.open(stream=raw, filetype="pdf")
    except Exception as exc:
        raise InvalidPdfError(f"Cannot parse PDF: {exc}") from exc
    return doc


def inspect_bytes(raw: bytes, password: str | None = None) -> dict:
    """Same as :func:`inspect_pdf` but on in-memory bytes."""
    result: dict[str, Any] = {
        "encrypted": False,
        "needs_password": False,
        "page_count": None,
        "pdf_version": header_version(raw),
        "valid": False,
        "error": None,
    }
    if not looks_like_pdf(raw):
        result["error"] = "Not a PDF file (missing %PDF- header)"
        return result
    with FITZ_LOCK:
        try:
            doc = _open_fitz(raw)
        except InvalidPdfError as exc:
            result["error"] = str(exc)
            return result
        try:
            encrypted = bool(doc.needs_pass) or bool(doc.metadata and doc.metadata.get("encryption"))
            result["encrypted"] = encrypted
            if doc.needs_pass:
                ok = bool(password) and doc.authenticate(password) > 0
                if not ok:
                    result["needs_password"] = True
                    result["valid"] = True  # a valid, but locked, PDF
                    if password:
                        result["error"] = "Incorrect password"
                    return result
            result["page_count"] = doc.page_count
            if doc.page_count <= 0:
                result["error"] = "PDF has no pages"
                return result
            result["valid"] = True
            return result
        except Exception as exc:  # pragma: no cover - defensive
            result["error"] = f"Cannot read PDF: {exc}"
            return result
        finally:
            doc.close()


def inspect_pdf(path: Path, password: str | None = None) -> dict:
    """Quick inspection used by the upload UI.

    Returns ``{"encrypted", "needs_password", "page_count", "pdf_version", "valid", "error"}``.
    ``needs_password`` is True when the file is encrypted with a user password and
    no password / a wrong password was supplied.
    """
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        return {
            "encrypted": False,
            "needs_password": False,
            "page_count": None,
            "pdf_version": None,
            "valid": False,
            "error": f"Cannot read file: {exc}",
        }
    return inspect_bytes(raw, password)


def _rect_list(r: Any) -> list[float]:
    return [round(float(v), 3) for v in (r.x0, r.y0, r.x1, r.y1)]


def _page_info(page: "fitz.Page") -> PageInfo:
    rect = page.rect  # display space (rotation applied)
    try:
        text_chars = len("".join(page.get_text("text").split()))
    except Exception:
        text_chars = 0
    try:
        image_count = len(page.get_images(full=False))
    except Exception:
        image_count = 0

    # Scanned heuristic: (almost) no extractable text and one image covering
    # >= 60 % of the page.  get_image_info() bboxes are in unrotated,
    # cropbox-relative coordinates, so compare against the unrotated page box.
    is_scanned = False
    if text_chars < 25:
        try:
            unrot = fitz.Rect(0, 0, page.cropbox.width, page.cropbox.height)
            page_area = max(unrot.get_area(), 1e-6)
            best = 0.0
            for info in page.get_image_info():
                r = fitz.Rect(info.get("bbox", (0, 0, 0, 0))) & unrot
                if r.is_valid and not r.is_empty:
                    best = max(best, r.get_area() / page_area)
            is_scanned = best >= 0.60
        except Exception:
            is_scanned = False

    return PageInfo(
        index=page.number,
        width=round(float(rect.width), 3),
        height=round(float(rect.height), 3),
        rotation=int(page.rotation or 0),
        mediabox=_rect_list(page.mediabox),
        cropbox=_rect_list(page.cropbox),
        is_scanned=is_scanned,
        text_chars=text_chars,
        image_count=image_count,
    )


def load_document(
    doc_id: str,
    path: Path,
    filename: str,
    password: str | None = None,
    is_baseline: bool = False,
) -> LoadedDocument:
    """Load a PDF with PyMuPDF (+ pikepdf when possible) and compute DocumentInfo.

    Raises :class:`PasswordRequiredError` when the document is encrypted and the
    password is missing or wrong, :class:`InvalidPdfError` when it is unreadable.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InvalidPdfError(f"Cannot read '{filename}': {exc}") from exc
    if not looks_like_pdf(raw):
        raise InvalidPdfError(f"'{filename}' is not a PDF file (missing %PDF- header)")

    doc = _open_fitz(raw)
    try:
        encrypted = bool(doc.needs_pass) or bool(doc.metadata and doc.metadata.get("encryption"))
        if doc.needs_pass:
            if not password or doc.authenticate(password) <= 0:
                raise PasswordRequiredError(
                    filename, f"'{filename}' is encrypted: " + ("incorrect password" if password else "password required")
                )
        if doc.page_count <= 0:
            raise InvalidPdfError(f"'{filename}' has no pages")
        pages = [_page_info(p) for p in doc]
    except Exception:
        doc.close()
        raise

    pike = None
    try:
        import pikepdf

        pike = pikepdf.open(io.BytesIO(raw), password=password or "")
    except Exception as exc:  # pikepdf is optional for a given file (malformed / odd crypt)
        log.warning("pikepdf could not open %s: %s", filename, exc)
        pike = None

    info = DocumentInfo(
        doc_id=doc_id,
        filename=filename,
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        page_count=doc.page_count,
        pdf_version=header_version(raw),
        encrypted=encrypted,
        is_baseline=is_baseline,
        pages=pages,
    )
    return LoadedDocument(
        doc_id=doc_id,
        filename=filename,
        path=path,
        raw=raw,
        fitz=doc,
        pike=pike,
        password=password,
        info=info,
    )
