"""Metadata forensic analysis: document Info dictionary and XMP packet."""
from __future__ import annotations

import difflib
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, make_diff
from app.models.schema import Difference

ANALYZER = "metadata"

STANDARD_INFO_KEYS = (
    "Title",
    "Author",
    "Subject",
    "Keywords",
    "Creator",
    "Producer",
    "CreationDate",
    "ModDate",
    "Trapped",
)
_MINOR_INFO_KEYS = {"Title", "Subject", "Author"}
_DATE_INFO_KEYS = {"CreationDate", "ModDate"}
_MINOR_XMP_KEYS = {"dc:title", "dc:creator", "dc:description", "dc:subject", "pdf:Keywords"}

_FITZ_INFO_MAP = {
    "title": "Title",
    "author": "Author",
    "subject": "Subject",
    "keywords": "Keywords",
    "creator": "Creator",
    "producer": "Producer",
    "creationDate": "CreationDate",
    "modDate": "ModDate",
    "trapped": "Trapped",
}

RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XML_NS = "http://www.w3.org/XML/1998/namespace"
_RDF = "{" + RDF_NS + "}"
_XML = "{" + XML_NS + "}"

KNOWN_NAMESPACES = {
    "http://purl.org/dc/elements/1.1/": "dc",
    "http://ns.adobe.com/xap/1.0/": "xmp",
    "http://ns.adobe.com/xap/1.0/mm/": "xmpMM",
    "http://ns.adobe.com/xap/1.0/rights/": "xmpRights",
    "http://ns.adobe.com/xap/1.0/sType/ResourceEvent#": "stEvt",
    "http://ns.adobe.com/xap/1.0/sType/ResourceRef#": "stRef",
    "http://ns.adobe.com/xap/1.0/t/pg/": "xmpTPg",
    "http://ns.adobe.com/xap/1.0/g/img/": "xmpGImg",
    "http://ns.adobe.com/pdf/1.3/": "pdf",
    "http://ns.adobe.com/pdfx/1.3/": "pdfx",
    "http://www.aiim.org/pdfa/ns/id/": "pdfaid",
    "http://www.aiim.org/pdfua/ns/id/": "pdfuaid",
    "http://www.npes.org/pdfx/ns/id/": "pdfxid",
    "http://ns.adobe.com/photoshop/1.0/": "photoshop",
    "http://ns.adobe.com/tiff/1.0/": "tiff",
    "http://ns.adobe.com/exif/1.0/": "exif",
    "http://ns.adobe.com/illustrator/1.0/": "illustrator",
    "http://www.aiim.org/pdfa/ns/extension/": "pdfaExtension",
    "http://www.aiim.org/pdfa/ns/schema#": "pdfaSchema",
    "http://www.aiim.org/pdfa/ns/property#": "pdfaProperty",
    "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/": "Iptc4xmpCore",
    "adobe:ns:meta/": "x",
    RDF_NS: "rdf",
    XML_NS: "xml",
}

# Info key <-> XMP property used for Info/XMP consistency checks
_INFO_XMP_PAIRS = (
    ("Title", "dc:title"),
    ("Author", "dc:creator"),
    ("Subject", "dc:description"),
    ("Keywords", "pdf:Keywords"),
    ("Creator", "xmp:CreatorTool"),
    ("Producer", "pdf:Producer"),
    ("CreationDate", "xmp:CreateDate"),
    ("ModDate", "xmp:ModifyDate"),
)

_PDF_DATE_RE = re.compile(
    r"^(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?\s*(?:([Zz+\-])\s*(\d{2})?'?\s*(\d{2})?'?)?"
)
_MAX_RAW_DIFF_LINES = 400


# --------------------------------------------------------------------------- value helpers


def _to_text(value: Any) -> Any:
    """Convert pikepdf / fitz objects into plain JSON-friendly Python values."""
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.decode("latin-1", errors="replace")
    if isinstance(value, (list, tuple)):
        return [_to_text(v) for v in value]
    try:
        s = str(value)
    except Exception:  # noqa: BLE001
        return repr(value)
    return s


def parse_pdf_date(value: Any) -> datetime | None:
    """Parse a PDF date string (D:YYYYMMDDHHmmSSOHH'mm') or an ISO-8601 string."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    if not s.startswith("D:") and ("-" in s[:10] or "T" in s):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            pass
    m = _PDF_DATE_RE.match(s)
    if not m:
        return None
    try:
        year = int(m.group(1))
        month = int(m.group(2) or 1)
        day = int(m.group(3) or 1)
        hour = int(m.group(4) or 0)
        minute = int(m.group(5) or 0)
        second = int(m.group(6) or 0)
        sign = m.group(7)
        tz = None
        if sign:
            if sign in "Zz":
                tz = timezone.utc
            else:
                off = timedelta(hours=int(m.group(8) or 0), minutes=int(m.group(9) or 0))
                tz = timezone(off if sign == "+" else -off)
        return datetime(year, month, day, hour, minute, min(second, 59), tzinfo=tz)
    except (ValueError, OverflowError):
        return None


def _dates_equal(a: datetime, b: datetime) -> bool:
    if (a.tzinfo is None) != (b.tzinfo is None):
        a, b = a.replace(tzinfo=None), b.replace(tzinfo=None)
    try:
        return abs((a - b).total_seconds()) <= 1.0
    except Exception:  # noqa: BLE001
        return False


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        value = value.get("x-default") or next(iter(value.values()), "")
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(v) for v in value)
    return re.sub(r"\s+", " ", str(value)).strip()


# --------------------------------------------------------------------------- Info dict


def read_info(doc) -> dict[str, Any]:
    out: dict[str, Any] = {}
    pike = getattr(doc, "pike", None)
    got_pike = False
    if pike is not None:
        try:
            docinfo = pike.docinfo
            for key in list(docinfo.keys()):
                try:
                    out[str(key).lstrip("/")] = _to_text(docinfo[key])
                except Exception:  # noqa: BLE001
                    out[str(key).lstrip("/")] = "<unreadable>"
            got_pike = True
        except Exception:  # noqa: BLE001
            got_pike = False
    if not got_pike:
        fz = getattr(doc, "fitz", None)
        if fz is not None:
            try:
                meta = fz.metadata or {}
                for k, v in meta.items():
                    if k in _FITZ_INFO_MAP and v not in (None, ""):
                        out[_FITZ_INFO_MAP[k]] = _to_text(v)
            except Exception:  # noqa: BLE001
                pass
    return out


# --------------------------------------------------------------------------- XMP


def read_xmp_raw(doc) -> str | None:
    pike = getattr(doc, "pike", None)
    if pike is not None:
        try:
            md = pike.Root.get("/Metadata")
            if md is not None:
                data = md.read_bytes()
                return data.decode("utf-8", errors="replace").lstrip("\ufeff")
        except Exception:  # noqa: BLE001
            pass
    fz = getattr(doc, "fitz", None)
    if fz is not None:
        try:
            xml = fz.get_xml_metadata()
            if xml:
                return str(xml).lstrip("\ufeff")
        except Exception:  # noqa: BLE001
            pass
    return None


class _XmpFlattener:
    def __init__(self, prefixes: dict[str, str]):
        self.prefixes = dict(KNOWN_NAMESPACES)
        for uri, prefix in prefixes.items():
            self.prefixes.setdefault(uri, prefix or "ns")
        self.out: dict[str, Any] = {}

    def qname(self, tag: str) -> str:
        if tag.startswith("{"):
            uri, _, local = tag[1:].partition("}")
            prefix = self.prefixes.get(uri)
            if prefix is None:
                prefix = f"ns{len(self.prefixes)}"
                self.prefixes[uri] = prefix
            return f"{prefix}:{local}"
        return tag

    @staticmethod
    def _is_meta_attr(name: str) -> bool:
        return name.startswith(_RDF) or name.startswith(_XML)

    def flatten(self, root: ET.Element) -> dict[str, Any]:
        descriptions = list(root.iter(_RDF + "Description"))
        # only top-level descriptions (children of rdf:RDF)
        rdf_nodes = list(root.iter(_RDF + "RDF"))
        if rdf_nodes:
            descriptions = [d for r in rdf_nodes for d in r.findall(_RDF + "Description")]
        for desc in descriptions:
            self._description(desc, "")
        return self.out

    def _description(self, desc: ET.Element, prefix: str) -> None:
        for name, value in desc.attrib.items():
            if self._is_meta_attr(name):
                continue
            self._put(prefix + self.qname(name), value.strip())
        for child in desc:
            self._property(child, prefix + self.qname(child.tag))

    def _put(self, key: str, value: Any) -> None:
        if key in self.out and self.out[key] != value:
            i = 2
            while f"{key}#{i}" in self.out:
                i += 1
            key = f"{key}#{i}"
        self.out[key] = value

    def _property(self, elem: ET.Element, key: str) -> None:
        resource = elem.get(_RDF + "resource")
        if resource is not None:
            self._put(key, resource)
            return
        for name, value in elem.attrib.items():
            if not self._is_meta_attr(name):
                self._put(f"{key}/{self.qname(name)}", value.strip())
        children = list(elem)
        text = (elem.text or "").strip()
        if not children:
            if text or not any(not self._is_meta_attr(n) for n in elem.attrib):
                self._put(key, text)
            return
        if elem.get(_RDF + "parseType") == "Resource":
            for child in children:
                self._property(child, f"{key}/{self.qname(child.tag)}")
            return
        for child in children:
            if child.tag in (_RDF + "Seq", _RDF + "Bag", _RDF + "Alt"):
                self._container(child, key)
            elif child.tag == _RDF + "Description":
                self._description(child, key + "/")
            else:
                self._property(child, f"{key}/{self.qname(child.tag)}")

    def _container(self, cont: ET.Element, key: str) -> None:
        items = cont.findall(_RDF + "li")
        simple = all(len(li) == 0 and li.get(_RDF + "parseType") != "Resource" for li in items)
        if simple:
            if cont.tag == _RDF + "Alt":
                langs = {li.get(_XML + "lang", f"#{i}"): (li.text or "").strip() for i, li in enumerate(items)}
                if len(langs) == 1:
                    self._put(key, next(iter(langs.values())))
                else:
                    self._put(key, langs)
            else:
                self._put(key, [(li.text or "").strip() for li in items])
            return
        for i, li in enumerate(items, start=1):
            self._property(li, f"{key}[{i}]")


def flatten_xmp(xml_text: str | None) -> dict[str, Any] | None:
    """Flatten an XMP packet into {"prefix:prop[/sub...]": value}. None if unparsable."""
    if not xml_text:
        return None
    text = xml_text.strip().lstrip("\ufeff")
    # strip xpacket processing instructions which may confuse some parsers
    text = re.sub(r"<\?xpacket[^>]*\?>", "", text).strip()
    if not text:
        return None
    try:
        import io

        prefixes: dict[str, str] = {}
        for event, item in ET.iterparse(io.StringIO(text), events=("start-ns",)):
            if event == "start-ns":
                prefix, uri = item
                prefixes.setdefault(uri, prefix)
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    return _XmpFlattener(prefixes).flatten(root)


def read_xmp_flat(doc, raw: str | None) -> dict[str, Any]:
    flat = flatten_xmp(raw) or {}
    pike = getattr(doc, "pike", None)
    if pike is not None:
        try:
            meta = pike.open_metadata()
            for qkey, value in meta.items():
                key = qkey
                if qkey.startswith("{"):
                    uri, _, local = qkey[1:].partition("}")
                    key = f"{KNOWN_NAMESPACES.get(uri, uri)}:{local}"
                if key not in flat and not any(k.startswith(key + "/") or k.startswith(key + "[") for k in flat):
                    flat[key] = _to_text(sorted(value) if isinstance(value, set) else value)
        except Exception:  # noqa: BLE001
            pass
    return flat


# --------------------------------------------------------------------------- analyzer


class MetadataAnalyzer(BaseAnalyzer):
    name = ANALYZER

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        info_b = info_c = None
        xmp_b = xmp_c = None
        try:
            info_b, info_c = read_info(ctx.baseline), read_info(ctx.candidate)
            diffs.extend(self._info_diffs(ctx, info_b, info_c))
        except Exception as exc:  # noqa: BLE001
            ctx.warnings.append(f"metadata: Info dictionary comparison failed: {exc}")
        try:
            raw_b, raw_c = read_xmp_raw(ctx.baseline), read_xmp_raw(ctx.candidate)
            xmp_b = read_xmp_flat(ctx.baseline, raw_b) if raw_b else {}
            xmp_c = read_xmp_flat(ctx.candidate, raw_c) if raw_c else {}
            diffs.extend(self._xmp_diffs(ctx, raw_b, raw_c, xmp_b, xmp_c))
        except Exception as exc:  # noqa: BLE001
            ctx.warnings.append(f"metadata: XMP comparison failed: {exc}")
        try:
            if info_b is not None and info_c is not None and xmp_b is not None and xmp_c is not None:
                diffs.extend(self._consistency(ctx, info_b, info_c, xmp_b, xmp_c))
        except Exception as exc:  # noqa: BLE001
            ctx.warnings.append(f"metadata: Info/XMP consistency check failed: {exc}")
        return diffs

    # ---- Info ---------------------------------------------------------------
    def _info_diffs(self, ctx: AnalyzerContext, b: dict[str, Any], c: dict[str, Any]) -> list[Difference]:
        out: list[Difference] = []
        keys = [k for k in STANDARD_INFO_KEYS if k in b or k in c]
        keys += sorted(k for k in set(b) | set(c) if k not in STANDARD_INFO_KEYS)
        for key in keys:
            vb, vc = b.get(key), c.get(key)
            if vb == vc:
                continue
            details: dict[str, Any] = {"standard_key": key in STANDARD_INFO_KEYS}
            if key in _DATE_INFO_KEYS:
                db, dc = parse_pdf_date(vb), parse_pdf_date(vc)
                details["before_iso"] = db.isoformat() if db else None
                details["after_iso"] = dc.isoformat() if dc else None
                if db and dc:
                    try:
                        details["delta_seconds"] = (dc - db).total_seconds()
                    except TypeError:
                        details["delta_seconds"] = (dc.replace(tzinfo=None) - db.replace(tzinfo=None)).total_seconds()
                    if _dates_equal(db, dc):
                        # same instant, different textual representation
                        details["same_instant"] = True
            change = "added" if vb is None else "removed" if vc is None else "modified"
            severity = "minor" if key in _MINOR_INFO_KEYS else "info"
            kind = "Custom Info key" if key not in STANDARD_INFO_KEYS else "Info"
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="metadata",
                    change_type=change,
                    severity=severity,
                    title=f"{kind} /{key} {change}",
                    description=self._describe(f"/Info/{key}", vb, vc),
                    before=vb,
                    after=vc,
                    details=details,
                    b_path=f"/Info/{key}",
                    c_path=f"/Info/{key}",
                )
            )
        return out

    @staticmethod
    def _describe(path: str, vb: Any, vc: Any) -> str:
        def short(v: Any) -> str:
            s = str(v)
            return s if len(s) <= 120 else s[:117] + "..."

        if vb is None:
            return f"{path} added with value {short(vc)!r}."
        if vc is None:
            return f"{path} removed (was {short(vb)!r})."
        return f"{path} changed from {short(vb)!r} to {short(vc)!r}."

    # ---- XMP ----------------------------------------------------------------
    def _xmp_diffs(
        self,
        ctx: AnalyzerContext,
        raw_b: str | None,
        raw_c: str | None,
        flat_b: dict[str, Any],
        flat_c: dict[str, Any],
    ) -> list[Difference]:
        out: list[Difference] = []
        if not raw_b and not raw_c:
            return out
        if bool(raw_b) != bool(raw_c):
            added = bool(raw_c)
            flat = flat_c if added else flat_b
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="metadata",
                    change_type="added" if added else "removed",
                    severity="info",
                    title="XMP metadata packet " + ("added" if added else "removed"),
                    description=f"Only the {'candidate' if added else 'baseline'} carries an XMP packet "
                    f"({len(flat)} properties).",
                    before=None if added else _cap_dict(flat_b),
                    after=_cap_dict(flat_c) if added else None,
                    details={"property_count": len(flat), "raw_length": len(raw_c or raw_b or "")},
                    b_path=None if added else "xmp",
                    c_path="xmp" if added else None,
                )
            )
            return out
        if raw_b == raw_c:
            return out
        for key in sorted(set(flat_b) | set(flat_c)):
            vb, vc = flat_b.get(key), flat_c.get(key)
            if vb == vc:
                continue
            change = "added" if key not in flat_b else "removed" if key not in flat_c else "modified"
            details: dict[str, Any] = {}
            if key.endswith(("Date", "date")):
                db, dc = parse_pdf_date(vb), parse_pdf_date(vc)
                if db and dc:
                    try:
                        details["delta_seconds"] = (dc - db).total_seconds()
                    except TypeError:
                        details["delta_seconds"] = (dc.replace(tzinfo=None) - db.replace(tzinfo=None)).total_seconds()
            base_key = key.split("/")[0].split("[")[0].split("#")[0]
            out.append(
                make_diff(
                    ctx,
                    analyzer=ANALYZER,
                    category="metadata",
                    change_type=change,
                    severity="minor" if base_key in _MINOR_XMP_KEYS else "info",
                    title=f"XMP {key} {change}",
                    description=self._describe(f"xmp:{key}", vb if key in flat_b else None, vc if key in flat_c else None),
                    before=vb,
                    after=vc,
                    details=details,
                    b_path=f"xmp:{key}",
                    c_path=f"xmp:{key}",
                )
            )
        diff_lines = list(
            difflib.unified_diff(
                (raw_b or "").splitlines(),
                (raw_c or "").splitlines(),
                fromfile="baseline.xmp",
                tofile="candidate.xmp",
                lineterm="",
                n=2,
            )
        )
        truncated = len(diff_lines) > _MAX_RAW_DIFF_LINES
        out.append(
            make_diff(
                ctx,
                analyzer=ANALYZER,
                category="metadata",
                change_type="modified",
                severity="info",
                title="XMP metadata packet changed",
                description=f"Raw XMP packet differs ({len(diff_lines)} unified-diff lines).",
                details={
                    "unified_diff": "\n".join(diff_lines[:_MAX_RAW_DIFF_LINES])
                    + ("\n... (truncated)" if truncated else ""),
                    "truncated": truncated,
                    "baseline_length": len(raw_b or ""),
                    "candidate_length": len(raw_c or ""),
                },
                b_path="xmp",
                c_path="xmp",
            )
        )
        return out

    # ---- Info vs XMP consistency ---------------------------------------------
    def _consistency(
        self,
        ctx: AnalyzerContext,
        info_b: dict[str, Any],
        info_c: dict[str, Any],
        xmp_b: dict[str, Any],
        xmp_c: dict[str, Any],
    ) -> list[Difference]:
        mb = _mismatches(info_b, xmp_b)
        mc = _mismatches(info_c, xmp_c)
        out: list[Difference] = []
        for side, mism, other in (("baseline", mb, mc), ("candidate", mc, mb)):
            for info_key, (iv, xv, xkey) in mism.items():
                if info_key in other:
                    continue  # same inconsistency on both sides: not a difference
                is_b = side == "baseline"
                out.append(
                    make_diff(
                        ctx,
                        analyzer=ANALYZER,
                        category="metadata",
                        change_type="anomaly",
                        severity="minor",
                        title=f"Info /{info_key} disagrees with XMP {xkey}",
                        description=f"In the {side}, /Info/{info_key} = {str(iv)[:80]!r} but XMP {xkey} = "
                        f"{str(xv)[:80]!r}. Tools that edit only one of the two stores leave this trace.",
                        before=iv,
                        after=xv,
                        details={"side": side, "info_key": info_key, "xmp_key": xkey},
                        b_path=f"/Info/{info_key}" if is_b else None,
                        c_path=f"/Info/{info_key}" if not is_b else None,
                    )
                )
        return out


def _mismatches(info: dict[str, Any], xmp: dict[str, Any]) -> dict[str, tuple[Any, Any, str]]:
    found: dict[str, tuple[Any, Any, str]] = {}
    for info_key, xkey in _INFO_XMP_PAIRS:
        if info_key not in info or xkey not in xmp:
            continue
        iv, xv = info[info_key], xmp[xkey]
        if info_key in _DATE_INFO_KEYS:
            di, dx = parse_pdf_date(iv), parse_pdf_date(xv)
            if di is None or dx is None or _dates_equal(di, dx):
                continue
        elif _norm_text(iv) == _norm_text(xv):
            continue
        found[info_key] = (iv, xv, xkey)
    return found


def _cap_dict(d: dict[str, Any], limit: int = 200) -> dict[str, Any]:
    if len(d) <= limit:
        return d
    items = list(d.items())[:limit]
    capped = dict(items)
    capped["..."] = f"{len(d) - limit} more properties"
    return capped
