"""Container-level forensic analysis.

Compares the physical PDF container of two documents: file size and hash,
header / catalog version, linearization, encryption and permissions,
incremental-update history (revisions appended after the original save),
trailer document IDs, page count and per-page geometry.  It also emits the
"structure" differences for every page that the alignment marks as inserted
or deleted.
"""
from __future__ import annotations

import re
from typing import Any

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, make_diff
from app.models.schema import Difference

ANALYZER = "container"

_HEADER_RE = re.compile(rb"%PDF-(\d+\.\d+)")
_STARTXREF_RE = re.compile(rb"startxref\s+(\d+)")
_XREF_TABLE_RE = re.compile(rb"(?:^|[\r\n])xref[ \t]*[\r\n]")
_XREF_STREAM_RE = re.compile(rb"/Type\s*/XRef\b")
_PREV_RE = re.compile(rb"/Prev\s+\d+")
_EOF_RE = re.compile(rb"%%EOF")

_PERMISSION_FLAGS = (
    "accessibility",
    "extract",
    "modify_annotation",
    "modify_assembly",
    "modify_form",
    "modify_other",
    "print_lowres",
    "print_highres",
)


# --------------------------------------------------------------------------- helpers


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:  # noqa: BLE001 - forensic code must never raise on odd files
        return default


def _round_box(values: Any, nd: int = 2) -> list[float] | None:
    try:
        return [round(float(v), nd) for v in list(values)[:4]]
    except Exception:  # noqa: BLE001
        return None


def _header_version(raw: bytes) -> str | None:
    m = _HEADER_RE.search(raw[:1024])
    return m.group(1).decode("ascii") if m else None


def _catalog_version(doc) -> str | None:
    pike = getattr(doc, "pike", None)
    if pike is None:
        return None
    try:
        v = pike.Root.get("/Version")
        if v is None:
            return None
        return str(v).lstrip("/")
    except Exception:  # noqa: BLE001
        return None


def _is_linearized(doc) -> bool | None:
    pike = getattr(doc, "pike", None)
    if pike is not None:
        val = _safe(lambda: bool(pike.is_linearized))
        if val is not None:
            return val
    fz = getattr(doc, "fitz", None)
    if fz is not None:
        val = _safe(lambda: bool(fz.is_fast_webaccess))
        if val is not None:
            return val
    raw = getattr(doc, "raw", b"") or b""
    return b"/Linearized" in raw[:4096] if raw else None


def _encryption_info(doc) -> dict[str, Any]:
    info: dict[str, Any] = {"encrypted": False}
    fz = getattr(doc, "fitz", None)
    pike = getattr(doc, "pike", None)
    di = getattr(doc, "info", None)
    if di is not None:
        info["encrypted"] = bool(getattr(di, "encrypted", False))
    if fz is not None:
        meta = _safe(lambda: fz.metadata, {}) or {}
        method = meta.get("encryption")
        if method:
            info["method"] = str(method)
            info["encrypted"] = True
        perm = _safe(lambda: int(fz.permissions))
        if perm is not None:
            info["fitz_permissions"] = perm
        if _safe(lambda: bool(fz.is_encrypted), False):
            info["encrypted"] = True
    if pike is not None:
        if _safe(lambda: bool(pike.is_encrypted), False):
            info["encrypted"] = True
            enc = _safe(lambda: pike.encryption)
            if enc is not None:
                for attr, key in (("R", "revision"), ("V", "version"), ("P", "P"), ("bits", "bits")):
                    val = _safe(lambda a=attr: getattr(enc, a))
                    if val is not None:
                        info[key] = int(val) if isinstance(val, (int, float)) else str(val)
                for attr in ("stream_method", "string_method", "file_method"):
                    val = _safe(lambda a=attr: getattr(enc, a))
                    if val is not None:
                        info[attr] = str(getattr(val, "name", val))
        allow = _safe(lambda: pike.allow)
        if allow is not None:
            perms = {}
            for flag in _PERMISSION_FLAGS:
                val = _safe(lambda f=flag: getattr(allow, f))
                if val is not None:
                    perms[flag] = bool(val)
            if perms:
                info["permissions"] = perms
    return info


def _revision_info(doc, linearized: bool | None) -> dict[str, Any]:
    raw: bytes = getattr(doc, "raw", b"") or b""
    out: dict[str, Any] = {}
    if not raw:
        return out
    eof_positions = [m.start() for m in _EOF_RE.finditer(raw)]
    startxrefs = _STARTXREF_RE.findall(raw)
    out["eof_markers"] = len(eof_positions)
    out["startxref_count"] = len(startxrefs)
    out["xref_tables"] = len(_XREF_TABLE_RE.findall(raw))
    out["xref_streams"] = len(_XREF_STREAM_RE.findall(raw))
    out["prev_links"] = len(_PREV_RE.findall(raw))
    sections = max(len(startxrefs), len(eof_positions), 1)
    if linearized and sections > 1:
        sections -= 1  # first-page xref section of a linearized file is not an update
    out["revisions"] = sections
    out["incremental_updates"] = max(0, sections - 1)
    if eof_positions:
        tail = raw[eof_positions[-1] + 5 :]
        out["trailing_bytes"] = len(tail.strip(b"\r\n\t \x00"))
    else:
        out["trailing_bytes"] = 0
        out["missing_eof"] = True
    fz = getattr(doc, "fitz", None)
    if fz is not None:
        vc = _safe(lambda: int(fz.version_count))
        if vc is not None:
            out["mupdf_version_count"] = vc
        xl = _safe(lambda: int(fz.xref_length()))
        if xl is not None:
            out["object_count"] = xl
    return out


def _trailer_ids(doc) -> tuple[str | None, str | None]:
    pike = getattr(doc, "pike", None)
    if pike is None:
        return None, None
    try:
        ids = pike.trailer.get("/ID")
        if ids is None or len(ids) < 2:
            return None, None
        return bytes(ids[0]).hex(), bytes(ids[1]).hex()
    except Exception:  # noqa: BLE001
        return None, None


def _page_infos(doc) -> list[Any]:
    di = getattr(doc, "info", None)
    pages = list(getattr(di, "pages", None) or [])
    return pages


def _page_geom(doc, page0: int) -> dict[str, Any] | None:
    """Geometry of a page in display space, from PageInfo or PyMuPDF directly."""
    pages = _page_infos(doc)
    if 0 <= page0 < len(pages):
        p = pages[page0]
        return {
            "width": round(float(p.width), 2),
            "height": round(float(p.height), 2),
            "rotation": int(p.rotation) % 360,
            "mediabox": _round_box(p.mediabox),
            "cropbox": _round_box(p.cropbox),
        }
    fz = getattr(doc, "fitz", None)
    if fz is None:
        return None
    try:
        pg = fz[page0]
        return {
            "width": round(float(pg.rect.width), 2),
            "height": round(float(pg.rect.height), 2),
            "rotation": int(pg.rotation) % 360,
            "mediabox": _round_box(pg.mediabox),
            "cropbox": _round_box(pg.cropbox),
        }
    except Exception:  # noqa: BLE001
        return None


def _full_page_bbox(geom: dict[str, Any] | None) -> tuple[float, float, float, float] | None:
    if not geom:
        return None
    return (0.0, 0.0, float(geom["width"]), float(geom["height"]))


def _orientation(geom: dict[str, Any]) -> str:
    if abs(geom["width"] - geom["height"]) < 0.5:
        return "square"
    return "landscape" if geom["width"] > geom["height"] else "portrait"


def _page_summary(doc, page0: int) -> dict[str, Any]:
    out: dict[str, Any] = {"page": page0 + 1}
    fz = getattr(doc, "fitz", None)
    if fz is None:
        return out
    try:
        pg = fz[page0]
        text = pg.get_text("text") or ""
        words = text.split()
        out["word_count"] = len(words)
        excerpt = " ".join(words)
        out["text_excerpt"] = excerpt[:400] + ("..." if len(excerpt) > 400 else "")
        out["image_count"] = len(_safe(lambda: pg.get_images(full=False), []) or [])
    except Exception:  # noqa: BLE001
        pass
    pages = _page_infos(doc)
    if 0 <= page0 < len(pages):
        out["is_scanned"] = bool(getattr(pages[page0], "is_scanned", False))
    return out


# --------------------------------------------------------------------------- analyzer


class ContainerAnalyzer(BaseAnalyzer):
    name = ANALYZER

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        for section in (
            self._file_identity,
            self._versions,
            self._linearization,
            self._encryption,
            self._revisions,
            self._document_ids,
            self._page_count,
            self._page_geometry,
            self._inserted_deleted_pages,
        ):
            try:
                diffs.extend(section(ctx))
            except Exception as exc:  # noqa: BLE001
                ctx.warnings.append(f"container: {section.__name__.lstrip('_')} check failed: {exc}")
        return diffs

    # ---- file identity -------------------------------------------------------
    def _file_identity(self, ctx: AnalyzerContext) -> list[Difference]:
        b, c = ctx.baseline.info, ctx.candidate.info
        out: list[Difference] = []
        if b.size_bytes != c.size_bytes:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="info",
                    title="File size changed",
                    description=f"File size changed from {b.size_bytes:,} to {c.size_bytes:,} bytes "
                    f"({c.size_bytes - b.size_bytes:+,} bytes).",
                    before=b.size_bytes,
                    after=c.size_bytes,
                    details={"delta_bytes": c.size_bytes - b.size_bytes},
                    b_path="file/size",
                    c_path="file/size",
                )
            )
        if b.sha256 != c.sha256:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="info",
                    title="File SHA-256 differs",
                    description="The files are not byte-identical.",
                    before=b.sha256,
                    after=c.sha256,
                    b_path="file/sha256",
                    c_path="file/sha256",
                )
            )
        return out

    # ---- versions ------------------------------------------------------------
    def _versions(self, ctx: AnalyzerContext) -> list[Difference]:
        out: list[Difference] = []
        hb = _header_version(ctx.baseline.raw or b"") or ctx.baseline.info.pdf_version
        hc = _header_version(ctx.candidate.raw or b"") or ctx.candidate.info.pdf_version
        if hb != hc:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="minor",
                    title="PDF header version changed",
                    description=f"Header version %PDF-{hb} became %PDF-{hc}.",
                    before=hb,
                    after=hc,
                    b_path="header/version",
                    c_path="header/version",
                )
            )
        cb, cc = _catalog_version(ctx.baseline), _catalog_version(ctx.candidate)
        if cb != cc:
            change = "added" if cb is None else "removed" if cc is None else "modified"
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type=change,
                    severity="minor",
                    title="Catalog /Version changed",
                    description="The document catalog /Version entry (which overrides the header version) differs.",
                    before=cb,
                    after=cc,
                    b_path="/Root/Version",
                    c_path="/Root/Version",
                )
            )
        return out

    # ---- linearization -------------------------------------------------------
    def _linearization(self, ctx: AnalyzerContext) -> list[Difference]:
        lb, lc = _is_linearized(ctx.baseline), _is_linearized(ctx.candidate)
        if lb is None or lc is None or lb == lc:
            return []
        return [
            make_diff(
                ctx,
                analyzer=ANALYZER,
                category="container",
                change_type="modified",
                severity="info",
                title="Linearization (fast web view) changed",
                description="Linearized files are typically re-written by an optimizer; a change suggests the "
                "file was re-saved by a different tool.",
                before=lb,
                after=lc,
                b_path="linearized",
                c_path="linearized",
            )
        ]

    # ---- encryption ----------------------------------------------------------
    def _encryption(self, ctx: AnalyzerContext) -> list[Difference]:
        eb, ec = _encryption_info(ctx.baseline), _encryption_info(ctx.candidate)
        out: list[Difference] = []
        if eb.get("encrypted") != ec.get("encrypted"):
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="added" if ec.get("encrypted") else "removed",
                    severity="major",
                    title="Encryption " + ("added" if ec.get("encrypted") else "removed"),
                    description="One document is encrypted and the other is not.",
                    before=eb,
                    after=ec,
                    b_path="/Encrypt",
                    c_path="/Encrypt",
                )
            )
            return out
        method_keys = ("method", "revision", "version", "bits", "stream_method", "string_method", "file_method")
        mb = {k: eb.get(k) for k in method_keys if k in eb or k in ec}
        mc = {k: ec.get(k) for k in method_keys if k in eb or k in ec}
        if mb != mc:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="minor",
                    title="Encryption method changed",
                    before=mb,
                    after=mc,
                    details={"changed": sorted(k for k in mb if mb.get(k) != mc.get(k))},
                    b_path="/Encrypt",
                    c_path="/Encrypt",
                )
            )
        pb, pc = eb.get("permissions"), ec.get("permissions")
        fb, fc = eb.get("fitz_permissions"), ec.get("fitz_permissions")
        if (pb is not None and pc is not None and pb != pc) or (
            (pb is None or pc is None) and fb is not None and fc is not None and fb != fc
        ):
            changed = sorted(k for k in set(pb or {}) | set(pc or {}) if (pb or {}).get(k) != (pc or {}).get(k))
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="major",
                    title="Document permissions changed",
                    description="Permissions changed: " + (", ".join(changed) if changed else "permission bits differ"),
                    before=pb if pb is not None else fb,
                    after=pc if pc is not None else fc,
                    details={"changed": changed, "fitz_permissions": {"before": fb, "after": fc}},
                    b_path="/Encrypt/P",
                    c_path="/Encrypt/P",
                )
            )
        return out

    # ---- incremental updates -------------------------------------------------
    def _revisions(self, ctx: AnalyzerContext) -> list[Difference]:
        rb = _revision_info(ctx.baseline, _is_linearized(ctx.baseline))
        rc = _revision_info(ctx.candidate, _is_linearized(ctx.candidate))
        out: list[Difference] = []
        if not rb or not rc:
            return out
        nb, nc = rb.get("revisions", 1), rc.get("revisions", 1)
        if nb != nc:
            if nc > nb:
                desc = (
                    f"The candidate contains {nc - nb} more revision(s) than the baseline "
                    f"({nb} -> {nc}); content was appended through incremental updates."
                )
            else:
                desc = f"Revision count decreased from {nb} to {nc}; the file was rewritten or flattened."
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="major",
                    title="Incremental update (revision) count changed",
                    description=desc,
                    before=nb,
                    after=nc,
                    details={"baseline": rb, "candidate": rc},
                    b_path="trailer/revisions",
                    c_path="trailer/revisions",
                )
            )
        for side, info, other in (("baseline", rb, rc), ("candidate", rc, rb)):
            tb = int(info.get("trailing_bytes", 0) or 0)
            if tb > 0 and tb != int(other.get("trailing_bytes", 0) or 0):
                is_b = side == "baseline"
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="container",
                        change_type="anomaly",
                        severity="major",
                        title="Data after final %%EOF marker",
                        description=f"The {side} has {tb} non-whitespace byte(s) after its last %%EOF marker "
                        "(hidden payload or truncated update).",
                        before=rb.get("trailing_bytes"),
                        after=rc.get("trailing_bytes"),
                        details={"side": side},
                        b_path="trailer/%%EOF" if is_b else None,
                        c_path="trailer/%%EOF" if not is_b else None,
                    )
                )
            if info.get("missing_eof") and not other.get("missing_eof"):
                is_b = side == "baseline"
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="container",
                        change_type="anomaly",
                        severity="minor",
                        title="Missing %%EOF marker",
                        description=f"The {side} file has no %%EOF marker (truncated or malformed file).",
                        details={"side": side},
                        b_path="trailer/%%EOF" if is_b else None,
                        c_path="trailer/%%EOF" if not is_b else None,
                    )
                )
        return out

    # ---- trailer /ID ---------------------------------------------------------
    def _document_ids(self, ctx: AnalyzerContext) -> list[Difference]:
        b0, b1 = _trailer_ids(ctx.baseline)
        c0, c1 = _trailer_ids(ctx.candidate)
        out: list[Difference] = []
        if b0 is None and c0 is None:
            return out
        if b0 != c0:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified" if b0 and c0 else ("added" if c0 else "removed"),
                    severity="minor",
                    title="Permanent document ID differs",
                    description="The first trailer /ID element differs: the files were not derived from the same "
                    "original document (or the ID was regenerated).",
                    before=b0,
                    after=c0,
                    b_path="/ID[0]",
                    c_path="/ID[0]",
                )
            )
        elif b1 != c1:
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="container",
                    change_type="modified",
                    severity="info",
                    title="Document instance ID changed",
                    description="Same permanent /ID but a different instance /ID: the candidate is a re-saved "
                    "revision of the same original document.",
                    before=b1,
                    after=c1,
                    b_path="/ID[1]",
                    c_path="/ID[1]",
                )
            )
        return out

    # ---- page count ----------------------------------------------------------
    def _page_count(self, ctx: AnalyzerContext) -> list[Difference]:
        nb, nc = ctx.baseline.info.page_count, ctx.candidate.info.page_count
        if nb == nc:
            return []
        inserted = sum(1 for r in ctx.alignment if r.kind == "inserted")
        deleted = sum(1 for r in ctx.alignment if r.kind == "deleted")
        return [
            make_diff(
                ctx,
                analyzer=ANALYZER,
                category="container",
                change_type="modified",
                severity="major",
                title="Page count changed",
                description=f"Page count changed from {nb} to {nc} ({inserted} inserted, {deleted} deleted).",
                before=nb,
                after=nc,
                details={"inserted_pages": inserted, "deleted_pages": deleted},
                b_path="/Pages/Count",
                c_path="/Pages/Count",
            )
        ]

    # ---- per-page geometry ---------------------------------------------------
    def _page_geometry(self, ctx: AnalyzerContext) -> list[Difference]:
        out: list[Difference] = []
        for b0, c0, _row in ctx.matched_pairs():
            gb, gc = _page_geom(ctx.baseline, b0), _page_geom(ctx.candidate, c0)
            if not gb or not gc:
                continue
            common = dict(
                b_page0=b0,
                c_page0=c0,
                b_bbox=_full_page_bbox(gb),
                c_bbox=_full_page_bbox(gc),
            )
            label = f"page {b0 + 1} -> {c0 + 1}" if b0 != c0 else f"page {b0 + 1}"
            size_changed = abs(gb["width"] - gc["width"]) > 0.5 or abs(gb["height"] - gc["height"]) > 0.5
            if size_changed and gb["rotation"] != gc["rotation"]:
                # a pure rotation change swaps the displayed width/height; that is already reported above
                swapped_only = abs(gb["width"] - gc["height"]) <= 0.5 and abs(gb["height"] - gc["width"]) <= 0.5
                size_changed = not (swapped_only and (gb["rotation"] - gc["rotation"]) % 180 == 90)
            if gb["rotation"] != gc["rotation"]:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="container",
                        change_type="modified",
                        severity="major",
                        title="Page rotation changed",
                        description=f"Rotation of {label} changed from {gb['rotation']} to {gc['rotation']} degrees.",
                        before=gb["rotation"],
                        after=gc["rotation"],
                        b_path=f"page/{b0 + 1}/Rotate",
                        c_path=f"page/{c0 + 1}/Rotate",
                        **common,
                    )
                )
            if _orientation(gb) != _orientation(gc) and gb["rotation"] == gc["rotation"]:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="container",
                        change_type="modified",
                        severity="major",
                        title="Page orientation changed",
                        description=f"Orientation of {label} changed from {_orientation(gb)} to {_orientation(gc)}.",
                        before=_orientation(gb),
                        after=_orientation(gc),
                        b_path=f"page/{b0 + 1}/orientation",
                        c_path=f"page/{c0 + 1}/orientation",
                        **common,
                    )
                )
            if size_changed:
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="container",
                        change_type="modified",
                        severity="major",
                        title="Page size changed",
                        description=f"Displayed size of {label} changed from {gb['width']}x{gb['height']} to "
                        f"{gc['width']}x{gc['height']} pt.",
                        before=[gb["width"], gb["height"]],
                        after=[gc["width"], gc["height"]],
                        b_path=f"page/{b0 + 1}/size",
                        c_path=f"page/{c0 + 1}/size",
                        **common,
                    )
                )
            for box in ("mediabox", "cropbox"):
                vb, vc = gb.get(box), gc.get(box)
                if vb is None or vc is None:
                    continue
                if any(abs(x - y) > 0.5 for x, y in zip(vb, vc)):
                    out.append(
                        make_diff(
                            ctx,
                            analyzer=ANALYZER,
                            category="container",
                            change_type="modified",
                            severity="minor",
                            title=f"Page {'MediaBox' if box == 'mediabox' else 'CropBox'} changed",
                            description=f"{box} of {label} changed from {vb} to {vc}.",
                            before=vb,
                            after=vc,
                            b_path=f"page/{b0 + 1}/{'MediaBox' if box == 'mediabox' else 'CropBox'}",
                            c_path=f"page/{c0 + 1}/{'MediaBox' if box == 'mediabox' else 'CropBox'}",
                            **common,
                        )
                    )
        return out

    # ---- inserted / deleted pages ---------------------------------------------
    def _inserted_deleted_pages(self, ctx: AnalyzerContext) -> list[Difference]:
        out: list[Difference] = []
        for row in ctx.alignment:
            if row.kind == "inserted" and row.candidate_page is not None:
                c0 = row.candidate_page
                summary = _page_summary(ctx.candidate, c0)
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="structure",
                        change_type="added",
                        severity="critical",
                        title="Page inserted",
                        description=f"Candidate page {c0 + 1} has no counterpart in the baseline."
                        + (f" It contains {summary.get('word_count', 0)} words." if "word_count" in summary else ""),
                        after=summary.get("text_excerpt"),
                        details=summary,
                        c_page0=c0,
                        c_bbox=_full_page_bbox(_page_geom(ctx.candidate, c0)),
                        c_path=f"page/{c0 + 1}",
                    )
                )
            elif row.kind == "deleted" and row.baseline_page is not None:
                b0 = row.baseline_page
                summary = _page_summary(ctx.baseline, b0)
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="structure",
                        change_type="removed",
                        severity="critical",
                        title="Page deleted",
                        description=f"Baseline page {b0 + 1} is missing from the candidate."
                        + (f" It contained {summary.get('word_count', 0)} words." if "word_count" in summary else ""),
                        before=summary.get("text_excerpt"),
                        details=summary,
                        b_page0=b0,
                        b_bbox=_full_page_bbox(_page_geom(ctx.baseline, b0)),
                        b_path=f"page/{b0 + 1}",
                    )
                )
        return out
