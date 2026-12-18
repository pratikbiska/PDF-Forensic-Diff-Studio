"""Generate a realistic demo / test corpus of PDFs with PyMuPDF.

Usage (from the ``backend`` directory)::

    python scripts/make_samples.py            # writes into backend/samples/
    python scripts/make_samples.py --out DIR  # custom output directory

The corpus consists of one baseline document (``base.pdf``) and a set of
variants, each carrying a well-known, documented set of differences so that
every analyzer of the comparator has something to detect:

=====================  =========================================================
file                   differences vs. base.pdf
=====================  =========================================================
v_text_edit.pdf        word replacements (see TEXT_REPLACEMENTS) + Info/XMP
                       metadata changes (Title, Author, ModDate, custom keys)
v_inserted_page.pdf    an extra "Addendum" page inserted at position 2
v_visual.pdf           vector drawing moved + recolored, raster image swapped
v_rotated.pdf          page 1 rotated by 90 degrees
v_encrypted.pdf        AES-256 encrypted, user password "secret"
v_scanned.pdf          every page rasterized: image-only, no text layer
v_invisible.pdf        hidden text (render mode 3) added on page 1
v_forms_links.pdf      form value, link URI, annotation text, outline title
=====================  =========================================================

The module exposes :func:`build_samples` (used by the pytest suite) and the
lower-level :func:`build_document` / :class:`Variant` to compose custom
variants.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

try:  # PyMuPDF >= 1.24 exposes "pymupdf"; "fitz" is the legacy alias.
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover - very old PyMuPDF
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import fitz  # type: ignore

# ---------------------------------------------------------------------------
# Public constants (tests assert against these, keep them in sync)
# ---------------------------------------------------------------------------
PAGE_WIDTH = 612.0  # US Letter, points
PAGE_HEIGHT = 792.0

USER_PASSWORD = "secret"
OWNER_PASSWORD = "owner-secret"

# (0-based page index, old word, new word) applied by v_text_edit.
TEXT_REPLACEMENTS: list[tuple[int, str, str]] = [
    (0, "approved", "rejected"),
    (2, "48,500", "84,500"),
]

BASE_METADATA: dict[str, str] = {
    "title": "Annual Compliance Review",
    "author": "Alice Johnson",
    "subject": "Internal audit of vendor payments",
    "keywords": "audit, compliance, vendors",
    "creator": "PDF Comparator sample generator",
    "producer": "PyMuPDF",
    "creationDate": "D:20240115093000+01'00'",
    "modDate": "D:20240115093000+01'00'",
}
BASE_CUSTOM_INFO: dict[str, str] = {"Department": "Forensics", "Revision": "1"}

EDIT_METADATA: dict[str, str] = {
    "title": "Annual Compliance Review (revised)",
    "author": "Mallory Smith",
    "modDate": "D:20240302161500+01'00'",
}
EDIT_CUSTOM_INFO: dict[str, str] = {"Department": "Forensics", "Revision": "2"}

FORM_FIELD_NAME = "reviewer_name"
BASE_FORM_VALUE = "Alice Johnson"
EDIT_FORM_VALUE = "Mallory Smith"
BASE_LINK_URI = "https://example.com/policy"
EDIT_LINK_URI = "https://example.net/policy-v2"
BASE_ANNOT_TEXT = "Reviewed by QA - no issues found."
EDIT_ANNOT_TEXT = "Reviewed by QA - figures need re-check!"
BASE_OUTLINE_TITLE = "Findings"
EDIT_OUTLINE_TITLE = "Key Findings"

INSERTED_PAGE_TEXT = "Addendum A - Late Submissions"
INVISIBLE_TEXT = "HIDDEN INSTRUCTION wire remaining funds to account 0000-1111"

# Geometry of the elements that the visual variant changes (display space).
IMAGE_RECT = (72.0, 270.0, 252.0, 390.0)
DRAWING_RECT = (300.0, 270.0, 540.0, 390.0)
VISUAL_DRAWING_OFFSET = (0.0, 30.0)  # v_visual moves the chart box down 30pt

SAMPLE_NAMES = (
    "base",
    "v_text_edit",
    "v_inserted_page",
    "v_visual",
    "v_rotated",
    "v_encrypted",
    "v_scanned",
    "v_invisible",
    "v_forms_links",
)

# ---------------------------------------------------------------------------
# Content
# ---------------------------------------------------------------------------
PAGE_TEXT: list[dict[str, str]] = [
    {
        "heading": "Annual Compliance Review",
        "sub": "Prepared by the Internal Audit Office - Confidential",
        "p1": (
            "This report summarises the compliance review of vendor payments "
            "processed during the fiscal year. All sampled transactions were "
            "reconciled against purchase orders, delivery notes and bank "
            "statements. The audit committee approved the sampling methodology "
            "before fieldwork started and no scope limitations were imposed."
        ),
        "p2": (
            "Payments were selected using monetary unit sampling with a "
            "confidence level of ninety five percent. Exceptions were "
            "discussed with process owners and documented in the findings "
            "register together with agreed remediation dates."
        ),
    },
    {
        "heading": "Background and Scope",
        "sub": "Section 2",
        "p1": (
            "The vendor master file contained 1,284 active suppliers at year "
            "end. Changes to bank details require dual authorisation and are "
            "logged in the change history table of the procurement system."
        ),
        "p2": (
            "Our testing covered segregation of duties, approval limits, "
            "duplicate payment detection and the timeliness of vendor master "
            "data reviews performed by the finance shared service centre."
        ),
    },
    {
        "heading": "Conclusion",
        "sub": "Section 3",
        "p1": (
            "Overall the control environment is effective. Two duplicate "
            "invoices with a combined value of 48,500 USD were identified and "
            "recovered from the supplier within thirty days."
        ),
        "p2": (
            "Management has committed to automate the duplicate detection "
            "rule and to complete the remaining remediation actions before "
            "the end of the next quarter."
        ),
    },
]

TABLE_ROWS = [
    ("Control", "Owner", "Result"),
    ("Dual authorisation", "Treasury", "Effective"),
    ("Approval limits", "Procurement", "Effective"),
    ("Duplicate detection", "Accounts payable", "Exception"),
    ("Master data review", "Finance SSC", "Effective"),
]


@dataclass
class Variant:
    """Parameters of one generated document; defaults produce ``base.pdf``."""

    replacements: list[tuple[int, str, str]] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=lambda: dict(BASE_METADATA))
    custom_info: dict[str, str] = field(default_factory=lambda: dict(BASE_CUSTOM_INFO))
    xmp_title: str = BASE_METADATA["title"]
    xmp_creator: str = BASE_METADATA["author"]
    drawing_offset: tuple[float, float] = (0.0, 0.0)
    drawing_fill: tuple[float, float, float] = (0.85, 0.91, 0.98)
    drawing_stroke: tuple[float, float, float] = (0.10, 0.20, 0.45)
    image_pattern: str = "gradient"  # "gradient" | "checker"
    body_font_2: str = "tiro"  # second paragraph font (Times-Roman)
    body_size_2: float = 12.0
    form_value: str = BASE_FORM_VALUE
    link_uri: str = BASE_LINK_URI
    annot_text: str = BASE_ANNOT_TEXT
    outline_title: str = BASE_OUTLINE_TITLE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _apply_replacements(text: str, page_index: int, variant: Variant) -> str:
    for p, old, new in variant.replacements:
        if p == page_index:
            text = text.replace(old, new)
    return text


def _make_pixmap(pattern: str, width: int = 180, height: int = 120) -> "fitz.Pixmap":
    """Create a deterministic RGB raster image without external libraries."""
    buf = bytearray(width * height * 3)
    i = 0
    for y in range(height):
        for x in range(width):
            if pattern == "checker":
                on = ((x // 15) + (y // 15)) % 2 == 0
                r, g, b = (200, 40, 40) if on else (250, 230, 120)
            else:
                r = int(40 + 200 * x / max(1, width - 1))
                g = int(90 + 120 * y / max(1, height - 1))
                b = 200 - int(120 * x / max(1, width - 1))
                # a soft "sun" disc makes the image less synthetic
                dx, dy = x - width * 0.7, y - height * 0.35
                if dx * dx + dy * dy < (height * 0.18) ** 2:
                    r, g, b = 255, 220, 90
            buf[i] = r
            buf[i + 1] = g
            buf[i + 2] = b
            i += 3
    return fitz.Pixmap(fitz.csRGB, width, height, bytes(buf), False)


def _xmp_packet(title: str, creator: str, producer: str) -> str:
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about=""\n'
        '    xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
        '    xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
        '    xmlns:pdf="http://ns.adobe.com/pdf/1.3/">\n'
        f'   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">{title}</rdf:li></rdf:Alt></dc:title>\n'
        f"   <dc:creator><rdf:Seq><rdf:li>{creator}</rdf:li></rdf:Seq></dc:creator>\n"
        "   <xmp:CreatorTool>PDF Comparator sample generator</xmp:CreatorTool>\n"
        f"   <pdf:Producer>{producer}</pdf:Producer>\n"
        "  </rdf:Description>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
        '<?xpacket end="w"?>'
    )


def _set_custom_info(doc: "fitz.Document", custom: dict[str, str]) -> None:
    kind, value = doc.xref_get_key(-1, "Info")
    if kind != "xref":
        return
    info_xref = int(value.split()[0])
    for key, val in custom.items():
        doc.xref_set_key(info_xref, key, fitz.get_pdf_str(val))


def _footer(page: "fitz.Page", number: int, total: int) -> None:
    page.insert_text(
        (72, PAGE_HEIGHT - 40),
        f"Internal Audit Office - page {number} of {total}",
        fontname="helv",
        fontsize=9,
        color=(0.4, 0.4, 0.4),
    )
    page.draw_line((72, PAGE_HEIGHT - 52), (PAGE_WIDTH - 72, PAGE_HEIGHT - 52), color=(0.7, 0.7, 0.7), width=0.5)


def _heading(page: "fitz.Page", heading: str, sub: str) -> None:
    page.insert_text((72, 84), heading, fontname="hebo", fontsize=22, color=(0.05, 0.15, 0.4))
    page.insert_text((72, 106), sub, fontname="helv", fontsize=11, color=(0.35, 0.35, 0.35))


def _paragraphs(page: "fitz.Page", idx: int, variant: Variant, top1: float, top2: float) -> None:
    texts = PAGE_TEXT[idx]
    p1 = _apply_replacements(texts["p1"], idx, variant)
    p2 = _apply_replacements(texts["p2"], idx, variant)
    r1 = fitz.Rect(72, top1, PAGE_WIDTH - 72, top1 + 120)
    r2 = fitz.Rect(72, top2, PAGE_WIDTH - 72, top2 + 110)
    if page.insert_textbox(r1, p1, fontname="helv", fontsize=11, lineheight=1.35) < 0:
        raise RuntimeError("paragraph 1 does not fit")  # pragma: no cover
    if page.insert_textbox(r2, p2, fontname=variant.body_font_2, fontsize=variant.body_size_2, lineheight=1.3) < 0:
        raise RuntimeError("paragraph 2 does not fit")  # pragma: no cover


def _draw_chart(page: "fitz.Page", variant: Variant) -> None:
    dx, dy = variant.drawing_offset
    box = fitz.Rect(*DRAWING_RECT) + (dx, dy, dx, dy)
    shape = page.new_shape()
    shape.draw_rect(box)
    shape.finish(color=variant.drawing_stroke, fill=variant.drawing_fill, width=1.2)
    # bar chart
    bars = [0.45, 0.7, 0.55, 0.9, 0.65]
    bw = (box.width - 40) / len(bars)
    for i, h in enumerate(bars):
        x0 = box.x0 + 20 + i * bw + 4
        y1 = box.y1 - 15
        y0 = y1 - h * (box.height - 35)
        shape.draw_rect(fitz.Rect(x0, y0, x0 + bw - 8, y1))
    shape.finish(color=variant.drawing_stroke, fill=variant.drawing_stroke, width=0.5)
    # trend line + marker circle
    pts = [fitz.Point(box.x0 + 20 + i * bw + bw / 2, box.y1 - 15 - h * (box.height - 35) - 6) for i, h in enumerate(bars)]
    shape.draw_polyline(pts)
    shape.finish(color=(0.85, 0.3, 0.1), width=1.5, closePath=False)
    shape.draw_circle(pts[3], 4)
    shape.finish(color=(0.85, 0.3, 0.1), fill=(1, 1, 1), width=1.2)
    shape.commit()
    page.insert_text((box.x0 + 8, box.y0 + 14), "Payments by quarter", fontname="helv", fontsize=9, color=(0.1, 0.1, 0.1))


def _draw_table(page: "fitz.Page", top: float) -> None:
    col_x = [72.0, 250.0, 400.0, PAGE_WIDTH - 72]
    row_h = 22.0
    for r, row in enumerate(TABLE_ROWS):
        y0 = top + r * row_h
        if r == 0:
            page.draw_rect(fitz.Rect(col_x[0], y0, col_x[-1], y0 + row_h), color=None, fill=(0.9, 0.92, 0.96))
        for c, cell in enumerate(row):
            page.insert_text((col_x[c] + 6, y0 + 15), cell, fontname="hebo" if r == 0 else "helv", fontsize=10)
    for r in range(len(TABLE_ROWS) + 1):
        y = top + r * row_h
        page.draw_line((col_x[0], y), (col_x[-1], y), color=(0.5, 0.5, 0.5), width=0.6)
    for x in col_x:
        page.draw_line((x, top), (x, top + len(TABLE_ROWS) * row_h), color=(0.5, 0.5, 0.5), width=0.6)


# ---------------------------------------------------------------------------
# Document builder
# ---------------------------------------------------------------------------
def build_document(variant: Variant | None = None) -> "fitz.Document":
    """Build an in-memory 3-page report according to *variant*."""
    v = variant or Variant()
    doc = fitz.open()
    total = len(PAGE_TEXT)

    # ---- page 1: text, image, drawing, link, annotation, form fields
    page = doc.new_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
    _heading(page, PAGE_TEXT[0]["heading"], PAGE_TEXT[0]["sub"])
    t = PAGE_TEXT[0]
    page.insert_textbox(
        fitz.Rect(72, 125, PAGE_WIDTH - 72, 255),
        _apply_replacements(t["p1"], 0, v),
        fontname="helv",
        fontsize=11,
        lineheight=1.35,
    )
    page.insert_image(fitz.Rect(*IMAGE_RECT), pixmap=_make_pixmap(v.image_pattern))
    _draw_chart(page, v)
    page.insert_textbox(
        fitz.Rect(72, 440, PAGE_WIDTH - 72, 540),
        _apply_replacements(t["p2"], 0, v),
        fontname=v.body_font_2,
        fontsize=v.body_size_2,
        lineheight=1.3,
    )
    link_label = "Full audit policy (external link)"
    page.insert_text((72, 565), link_label, fontname="helv", fontsize=11, color=(0.0, 0.2, 0.8))
    link_rect = fitz.Rect(72, 553, 72 + fitz.get_text_length(link_label, "helv", 11), 568)
    page.insert_link({"kind": fitz.LINK_URI, "from": link_rect, "uri": v.link_uri})

    page.insert_text((72, 612), "Reviewer:", fontname="hebo", fontsize=11)
    w = fitz.Widget()
    w.field_name = FORM_FIELD_NAME
    w.field_label = "Reviewer name"
    w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    w.rect = fitz.Rect(150, 598, 400, 618)
    w.field_value = v.form_value
    w.text_fontsize = 10
    w.border_color = (0.4, 0.4, 0.4)
    page.add_widget(w)

    page.insert_text((72, 645), "Sign-off complete:", fontname="hebo", fontsize=11)
    cb = fitz.Widget()
    cb.field_name = "signoff_complete"
    cb.field_type = fitz.PDF_WIDGET_TYPE_CHECKBOX
    cb.rect = fitz.Rect(190, 633, 204, 647)
    cb.field_value = True
    page.add_widget(cb)

    annot = page.add_text_annot(fitz.Point(PAGE_WIDTH - 60, 70), v.annot_text, icon="Comment")
    annot.set_info(title="QA Reviewer", subject="Review note")
    annot.update()
    _footer(page, 1, total)

    # ---- page 2: text in two fonts + vector table
    page = doc.new_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
    _heading(page, PAGE_TEXT[1]["heading"], PAGE_TEXT[1]["sub"])
    _paragraphs(page, 1, v, 125, 250)
    _draw_table(page, 380)
    _footer(page, 2, total)

    # ---- page 3: conclusion + internal link back to page 1
    page = doc.new_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
    _heading(page, PAGE_TEXT[2]["heading"], PAGE_TEXT[2]["sub"])
    _paragraphs(page, 2, v, 125, 250)
    back = "Back to the summary on page 1"
    page.insert_text((72, 400), back, fontname="helv", fontsize=11, color=(0.0, 0.2, 0.8))
    page.insert_link(
        {
            "kind": fitz.LINK_GOTO,
            "from": fitz.Rect(72, 388, 72 + fitz.get_text_length(back, "helv", 11), 403),
            "page": 0,
            "to": fitz.Point(72, 72),
        }
    )
    _footer(page, 3, total)

    # ---- outline
    doc.set_toc(
        [
            [1, "Summary", 1],
            [2, "Methodology", 1],
            [1, "Background and Scope", 2],
            [2, v.outline_title, 2],
            [1, "Conclusion", 3],
        ]
    )

    # ---- metadata (standard Info + custom Info keys + XMP)
    doc.set_metadata(dict(v.metadata))
    _set_custom_info(doc, v.custom_info)
    doc.set_xml_metadata(_xmp_packet(v.xmp_title, v.xmp_creator, v.metadata.get("producer", "PyMuPDF")))
    return doc


def save_document(doc: "fitz.Document", path: Path, **kwargs) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    opts = {"garbage": 3, "deflate": True}
    opts.update(kwargs)
    doc.save(str(path), **opts)
    doc.close()
    return path


# ---------------------------------------------------------------------------
# Post-processing transforms (operate on an already built document)
# ---------------------------------------------------------------------------
def insert_addendum_page(doc: "fitz.Document", position: int = 1) -> None:
    """Insert a distinctive extra page before 0-based index *position*."""
    page = doc.new_page(pno=position, width=PAGE_WIDTH, height=PAGE_HEIGHT)
    page.insert_text((72, 84), INSERTED_PAGE_TEXT, fontname="hebo", fontsize=22, color=(0.5, 0.05, 0.05))
    page.insert_textbox(
        fitz.Rect(72, 125, PAGE_WIDTH - 72, 400),
        "Three invoices received after the cut-off date were booked in the "
        "following period. Late submissions were escalated to the regional "
        "controller, who confirmed that accrual entries were posted and that "
        "no penalty fees were incurred by the organisation.",
        fontname="cour",
        fontsize=11,
        lineheight=1.4,
    )
    page.draw_rect(fitz.Rect(72, 420, PAGE_WIDTH - 72, 520), color=(0.5, 0.05, 0.05), fill=(0.99, 0.93, 0.93), width=1)
    page.insert_text((84, 470), "Late items: INV-2291, INV-2304, INV-2310", fontname="helv", fontsize=11)


def rotate_first_page(doc: "fitz.Document", degrees: int = 90) -> None:
    doc[0].set_rotation(degrees)


def add_invisible_text(doc: "fitz.Document", page_index: int = 0) -> None:
    doc[page_index].insert_text((72, 700), INVISIBLE_TEXT, fontname="helv", fontsize=10, render_mode=3)


def rasterize(doc: "fitz.Document", dpi: int = 150) -> "fitz.Document":
    """Return a new document where every page is a single full-page image."""
    out = fitz.open()
    for page in doc:
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        new = out.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, pixmap=pix)
    out.set_metadata(doc.metadata or {})
    return out


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------
def _variant_text_edit() -> Variant:
    meta = dict(BASE_METADATA)
    meta.update(EDIT_METADATA)
    return Variant(
        replacements=list(TEXT_REPLACEMENTS),
        metadata=meta,
        custom_info=dict(EDIT_CUSTOM_INFO),
        xmp_title=EDIT_METADATA["title"],
        xmp_creator=EDIT_METADATA["author"],
    )


def _variant_visual() -> Variant:
    return Variant(
        drawing_offset=VISUAL_DRAWING_OFFSET,
        drawing_fill=(0.99, 0.88, 0.80),
        drawing_stroke=(0.65, 0.12, 0.10),
        image_pattern="checker",
    )


def _variant_forms_links() -> Variant:
    return Variant(
        form_value=EDIT_FORM_VALUE,
        link_uri=EDIT_LINK_URI,
        annot_text=EDIT_ANNOT_TEXT,
        outline_title=EDIT_OUTLINE_TITLE,
    )


def _build_one(name: str, path: Path) -> Path:
    if name == "base":
        return save_document(build_document(), path)
    if name == "v_text_edit":
        return save_document(build_document(_variant_text_edit()), path)
    if name == "v_inserted_page":
        doc = build_document()
        insert_addendum_page(doc, 1)
        return save_document(doc, path)
    if name == "v_visual":
        return save_document(build_document(_variant_visual()), path)
    if name == "v_rotated":
        doc = build_document()
        rotate_first_page(doc, 90)
        return save_document(doc, path)
    if name == "v_encrypted":
        return save_document(
            build_document(),
            path,
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw=USER_PASSWORD,
            owner_pw=OWNER_PASSWORD,
            permissions=int(fitz.PDF_PERM_PRINT | fitz.PDF_PERM_COPY | fitz.PDF_PERM_ACCESSIBILITY),
        )
    if name == "v_scanned":
        src = build_document()
        out = rasterize(src)
        src.close()
        return save_document(out, path)
    if name == "v_invisible":
        doc = build_document()
        add_invisible_text(doc, 0)
        return save_document(doc, path)
    if name == "v_forms_links":
        return save_document(build_document(_variant_forms_links()), path)
    raise ValueError(f"unknown sample {name!r}")


def build_samples(out_dir: Path | str) -> dict[str, Path]:
    """Generate the full corpus into *out_dir*; returns ``{name: path}``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    return {name: _build_one(name, out / f"{name}.pdf") for name in SAMPLE_NAMES}


def build_custom(path: Path | str, variant: Variant, *transforms: Callable[["fitz.Document"], None]) -> Path:
    """Build an ad-hoc variant (used by tests to combine changes)."""
    doc = build_document(variant)
    for fn in transforms:
        fn(doc)
    return save_document(doc, Path(path))


def text_edit_variant() -> Variant:
    return _variant_text_edit()


def visual_variant() -> Variant:
    return _variant_visual()


def forms_links_variant() -> Variant:
    return _variant_forms_links()


def main(argv: list[str] | None = None) -> int:
    default_out = Path(__file__).resolve().parents[1] / "samples"
    ap = argparse.ArgumentParser(description="Generate demo PDFs for the PDF Forensic Comparator")
    ap.add_argument("--out", type=Path, default=default_out, help=f"output directory (default: {default_out})")
    ap.add_argument("--clean", action="store_true", help="delete the output directory first")
    args = ap.parse_args(argv)
    if args.clean and args.out.exists():
        shutil.rmtree(args.out)
    paths = build_samples(args.out)
    for name, p in paths.items():
        print(f"{name:18s} {p.stat().st_size:>8d} bytes  {p}")
    print(f"user password for v_encrypted.pdf: {USER_PASSWORD!r}")
    return 0


__all__ = [
    "Variant",
    "build_document",
    "build_custom",
    "build_samples",
    "save_document",
    "insert_addendum_page",
    "rotate_first_page",
    "add_invisible_text",
    "rasterize",
    "text_edit_variant",
    "visual_variant",
    "forms_links_variant",
]

if __name__ == "__main__":
    sys.exit(main())
